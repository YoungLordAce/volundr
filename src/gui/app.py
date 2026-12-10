"""PySide6 (Qt 6) desktop application & system tray controller for Völundr."""

from __future__ import annotations

from datetime import datetime
import html
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from src import __version__
from src.config_loader import (
    ConfigError,
    MissingConfigError,
    check_watch_library_overlap,
    ensure_local_directories,
    load_config,
    resolve_library_root,
    resolve_local_path,
    save_basic_settings,
)
from src.gui.custom_forge_tab import CustomForgeTab
from src.gui.dialogs import AdvancedSettingsDialog, MissingKeyDialog, SwitchDowngradeDialog, UpdateDialog
from src.gui.keys_panel import KeysManagerDialog
from src.gui.mod_sync_tab import ModSyncTab
from src.gui.patcher_tab import PatcherTab
from src.gui.setup_wizard import SetupWizardDialog
from src.gui.theme import (
    DARK_STYLESHEET,
    FlowLayout,
    StatusIndicator,
    build_app_icon,
    fit_window_to_screen,
)
from src.gui.updater import UpdateCheckResult, check_for_updates
from src.library_forge import format_bytes_human
from src.models import PipelineConfig, PostProcessAction, RoutingOutcome
from src.router import execute_ingestion_batch
from src.runner import ToolProgressUpdate, capture_stream_progress, terminate_active_subprocesses
from src.shortcuts import create_volundr_shortcuts
from src.watcher import (
    PipelineWatcher,
    expand_dropped_paths,
    find_claiming_descriptor_in_dir,
    scan_watch_dir_once,
)

MAX_LOG_BLOCKS = 2000
MAX_RESULT_ROWS = 200


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


class _GuiSignals(QObject):
    """Thread-safe signal bridge from background watcher/worker threads into the Qt UI thread."""

    event_logged = Signal(str, str)       # (timestamp, message)
    job_started = Signal(str, str)        # (source_label, detail)
    outcome_received = Signal(object)     # RoutingOutcome
    error_received = Signal(str, str)     # (item_name, error_text)
    doctor_finished = Signal(list)        # list[(category, check, status, detail)]
    scan_finished = Signal(int, int)      # (outcomes_count, error_count)
    drop_batch_finished = Signal()
    watcher_stopped = Signal()
    update_checked = Signal(object)       # UpdateCheckResult
    progress_updated = Signal(dict)       # live Forge & Activity progress payload


class _ForgeDropTab(QWidget):
    """Forge & Activity tab container that accepts dragged ROMs, archives, and folders."""

    files_dropped = Signal(list)  # list[Path]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

        self._drop_overlay = QFrame(self)
        self._drop_overlay.setObjectName("ForgeDropOverlay")
        self._drop_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._drop_overlay.setStyleSheet(
            "QFrame#ForgeDropOverlay {"
            "  background-color: rgba(20, 30, 48, 220);"
            "  border: 2px dashed #3b82f6;"
            "  border-radius: 8px;"
            "}"
        )
        overlay_layout = QVBoxLayout(self._drop_overlay)
        overlay_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        overlay_title = QLabel("Drop ROMs, Archives, or Folders to Forge")
        overlay_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        overlay_title.setStyleSheet(
            "color: #f4f7ff; font-size: 18px; font-weight: 700; background: transparent; border: none;"
        )
        overlay_sub = QLabel(
            "Files dropped from outside your drop/ folder will be forged directly into your library "
            "while keeping the originals untouched."
        )
        overlay_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        overlay_sub.setWordWrap(True)
        overlay_sub.setStyleSheet(
            "color: #93c5fd; font-size: 13px; background: transparent; border: none;"
        )
        overlay_layout.addWidget(overlay_title)
        overlay_layout.addWidget(overlay_sub)
        self._drop_overlay.hide()

    def _set_overlay_visible(self, visible: bool) -> None:
        if visible:
            self._drop_overlay.setGeometry(self.rect().adjusted(6, 6, -6, -6))
            self._drop_overlay.raise_()
            self._drop_overlay.show()
        else:
            self._drop_overlay.hide()

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self._drop_overlay.isVisible():
            self._drop_overlay.setGeometry(self.rect().adjusted(6, 6, -6, -6))

    @staticmethod
    def _extract_local_paths(event: QDragEnterEvent | QDragMoveEvent | QDropEvent) -> list[Path]:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return []
        return [Path(u.toLocalFile()) for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if self._extract_local_paths(event):
            event.acceptProposedAction()
            self._set_overlay_visible(True)
            return
        event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if self._extract_local_paths(event):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:  # noqa: N802
        self._set_overlay_visible(False)
        event.accept()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self._set_overlay_visible(False)
        paths = self._extract_local_paths(event)
        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


def _normalize_dropped_paths(raw_paths: list[Path]) -> list[Path]:
    """Deduplicate dropped paths and collapse companion tracks/parts onto their primary descriptor."""
    resolved_existing: list[Path] = []
    seen_raw: set[Path] = set()
    for p in raw_paths:
        try:
            rp = p.expanduser().resolve()
        except OSError:
            continue
        if rp.exists() and rp not in seen_raw:
            seen_raw.add(rp)
            resolved_existing.append(rp)

    normalized: list[Path] = []
    seen_final: set[Path] = set()
    for rp in resolved_existing:
        target = rp
        if rp.is_file():
            claimer = find_claiming_descriptor_in_dir(rp, rp.parent)
            if claimer is not None and claimer.exists():
                target = claimer.resolve()
        if target not in seen_final:
            seen_final.add(target)
            normalized.append(target)
    return normalized


class VolundrMainWindow(QMainWindow):
    """Main desktop window + system tray host for Völundr."""

    def __init__(
        self,
        config: PipelineConfig,
        *,
        auto_watch: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._watcher: PipelineWatcher | None = None
        self._watching = False
        self._scanning = False
        self._drop_forging = False
        self._drop_queue: queue.Queue[list[Path]] = queue.Queue()
        self._drop_worker_thread: threading.Thread | None = None
        self._drop_worker_lock = threading.Lock()
        self._quitting = False
        self._tray_hint_shown = False
        self._custom_forge_busy = False
        self._resume_watch_after_custom_forge = False
        self._missing_key_dialog: MissingKeyDialog | None = None
        self._switch_downgrade_dialog: SwitchDowngradeDialog | None = None
        self._allow_downgrade_drop_paths: set[Path] = set()
        self._session_forged = 0
        self._session_quarantined = 0
        self._session_errors = 0
        self._session_source_bytes = 0
        self._session_output_bytes = 0

        self._signals = _GuiSignals(self)
        self._signals.event_logged.connect(self._on_event_logged)
        self._signals.job_started.connect(self._on_job_started)
        self._signals.outcome_received.connect(self._on_outcome_received)
        self._signals.error_received.connect(self._on_error_received)
        self._signals.doctor_finished.connect(self._on_doctor_finished)
        self._signals.scan_finished.connect(self._on_scan_finished)
        self._signals.drop_batch_finished.connect(self._on_drop_batch_finished)
        self._signals.watcher_stopped.connect(self._on_watcher_stopped)
        self._signals.update_checked.connect(self._on_background_update_checked)
        self._signals.progress_updated.connect(self._on_forge_progress_updated)

        self._copy_log_reset_timer = QTimer(self)
        self._copy_log_reset_timer.setSingleShot(True)
        self._copy_log_reset_timer.timeout.connect(self._reset_copy_log_button)

        self._ui_settings = QSettings("Volundr", "VolundrGUI")

        self._icon_app = build_app_icon(watching=None)
        self._icon_watching = build_app_icon(watching=True)
        self._icon_paused = build_app_icon(watching=False)

        self.setWindowTitle(f"Völundr v{__version__} — Automatic ROM Forge")
        self.setWindowIcon(self._icon_app)
        fit_window_to_screen(self, 1080, 780, min_w=780, min_h=540)

        self._build_ui()
        self._setup_tray()
        self._load_ui_preferences()
        self._populate_settings_from_config()
        self._refresh_info_strip()
        self._refresh_state_ui()

        # Kick off non-blocking Doctor diagnostics right away
        self.refresh_doctor()

        # Default watcher state is Paused unless user enabled auto-watch in Settings or passed --autowatch
        should_watch = self._chk_auto_watch.isChecked() if auto_watch is None else auto_watch
        if should_watch:
            self.start_watching()

        if self._chk_auto_update_check.isChecked():
            self._check_updates_silently()

    # --------------------------------------------------------------------------
    # UI Construction
    # --------------------------------------------------------------------------
    def _build_ui(self) -> None:
        central = QWidget(self)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # Top header bar
        header = QFrame()
        header.setObjectName("HeaderBar")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 12, 16, 12)
        header_layout.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setSpacing(1)
        title_lbl = QLabel("Völundr")
        title_lbl.setObjectName("AppTitle")
        ver_lbl = QLabel(f"v{__version__}  •  Automatic ROM Forge")
        ver_lbl.setObjectName("AppVersion")
        title_col.addWidget(title_lbl)
        title_col.addWidget(ver_lbl)
        header_layout.addLayout(title_col)

        divider = QFrame()
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFixedHeight(26)
        divider.setStyleSheet("color: #2f384d; background-color: #2f384d; max-width: 1px;")
        header_layout.addWidget(divider, 0, Qt.AlignmentFlag.AlignVCenter)

        self._status_indicator = StatusIndicator(self)
        header_layout.addWidget(self._status_indicator, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_update_pill = QPushButton("Update Available")
        self._btn_update_pill.setObjectName("CompactBtn")
        self._btn_update_pill.setStyleSheet(
            "background-color: #1e3a8a; color: #93c5fd; border: 1px solid #3b82f6; "
            "border-radius: 10px; padding: 4px 10px; font-weight: 600; font-size: 12px;"
        )
        self._btn_update_pill.setVisible(False)
        self._btn_update_pill.clicked.connect(self.open_update_dialog)
        header_layout.addWidget(self._btn_update_pill)
        header_layout.addStretch(1)

        self._btn_toggle_watch = QPushButton("Auto Forge")
        self._btn_toggle_watch.setObjectName("PrimaryBtn")
        self._btn_toggle_watch.setToolTip("Continuously monitor the drop folder and forge incoming ROMs automatically")
        self._btn_toggle_watch.clicked.connect(self.toggle_watching)
        header_layout.addWidget(self._btn_toggle_watch)

        self._btn_scan = QPushButton("Forge Now")
        self._btn_scan.setToolTip("Run a one-shot pass over everything currently in the drop folder")
        self._btn_scan.clicked.connect(self.trigger_scan_once)
        header_layout.addWidget(self._btn_scan)

        btn_drop = QPushButton("Open Drop")
        btn_drop.clicked.connect(self.open_drop_folder)
        header_layout.addWidget(btn_drop)

        btn_lib = QPushButton("Open Library")
        btn_lib.clicked.connect(self.open_library_folder)
        header_layout.addWidget(btn_lib)

        root_layout.addWidget(header)

        # Tabs container
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(14, 12, 14, 14)
        body_layout.setSpacing(10)

        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_watch_tab(), "Forge && Activity")
        self._custom_forge_tab = CustomForgeTab(
            self.config,
            settings=self._ui_settings,
            can_start_check=self._check_custom_forge_can_start,
            parent=self,
        )
        self._custom_forge_tab.busy_changed.connect(self._on_custom_forge_busy_changed)
        self._custom_forge_tab.log_event.connect(self._append_log)
        self._tabs.addTab(self._custom_forge_tab, "Custom Forge")
        self._patcher_tab = PatcherTab(self.config, settings=self._ui_settings, parent=self)
        self._patcher_tab.outcome_received.connect(self._on_outcome_received)
        self._patcher_tab.log_event.connect(self._append_log)
        self._tabs.addTab(self._patcher_tab, "ROM Patcher")
        self._mod_sync_tab = ModSyncTab(self.config, settings=self._ui_settings, parent=self)
        self._mod_sync_tab.log_event.connect(self._append_log)
        self._tabs.addTab(self._mod_sync_tab, "Mod Sync")
        self._tabs.addTab(self._build_doctor_tab(), "Tools && Keys")
        self._tabs.addTab(self._build_settings_tab(), "Settings")
        body_layout.addWidget(self._tabs)

        root_layout.addWidget(body, stretch=1)
        self.setCentralWidget(central)

    def _build_watch_tab(self) -> QWidget:
        tab = _ForgeDropTab(self)
        tab.files_dropped.connect(self.handle_dropped_paths)
        self._watch_tab = tab
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self._info_strip = QLabel("")
        self._info_strip.setObjectName("InfoStrip")
        self._info_strip.setWordWrap(True)
        layout.addWidget(self._info_strip)

        # Retrofitted live Forge & Activity progress bar (hidden when idle)
        self._forge_progress_wrap = QWidget()
        self._forge_progress_wrap.setVisible(False)
        fp_layout = QVBoxLayout(self._forge_progress_wrap)
        fp_layout.setContentsMargins(0, 0, 0, 0)
        fp_layout.setSpacing(3)
        self._forge_progress_bar = QProgressBar()
        self._forge_progress_bar.setRange(0, 1000)
        self._forge_progress_bar.setValue(0)
        self._forge_progress_bar.setTextVisible(False)
        self._forge_progress_bar.setFixedHeight(8)
        fp_layout.addWidget(self._forge_progress_bar)
        self._forge_progress_label = QLabel("")
        self._forge_progress_label.setStyleSheet("color: #93c5fd; font-size: 12px;")
        fp_layout.addWidget(self._forge_progress_label)
        layout.addWidget(self._forge_progress_wrap)

        # Compact Session Forge Summary strip
        sess_row = QHBoxLayout()
        sess_row.setSpacing(8)
        self._lbl_session_summary = QLabel("Session: 0 forged · 0 quarantined · 0 errors")
        self._lbl_session_summary.setStyleSheet("color: #94a3b8; font-size: 12px;")
        sess_row.addWidget(self._lbl_session_summary, stretch=1)
        btn_reset_sess = QPushButton("Reset")
        btn_reset_sess.setObjectName("CompactBtn")
        btn_reset_sess.clicked.connect(self._reset_session_summary)
        sess_row.addWidget(btn_reset_sess)
        layout.addLayout(sess_row)

        splitter = QSplitter(Qt.Orientation.Vertical)

        # Upper pane: Recent processed items table
        results_box = QWidget()
        res_layout = QVBoxLayout(results_box)
        res_layout.setContentsMargins(0, 0, 0, 0)
        res_layout.setSpacing(4)
        res_top = QHBoxLayout()
        res_hdr = QLabel("Recent Activity")
        res_hdr.setStyleSheet("font-weight: 600; color: #cbd5eb;")
        res_top.addWidget(res_hdr)
        res_top.addStretch(1)
        drop_hint = QLabel("Tip: Drag & drop ROMs, archives, or folders anywhere here to forge")
        drop_hint.setStyleSheet("color: #7c879f; font-size: 12px;")
        res_top.addWidget(drop_hint)
        res_layout.addLayout(res_top)

        self._results_table = QTableWidget(0, 4)
        self._results_table.setAcceptDrops(False)
        self._results_table.viewport().setAcceptDrops(False)
        self._results_table.setHorizontalHeaderLabels(["Time", "Source", "Status", "Destination / Details"])
        self._results_table.setAlternatingRowColors(True)
        self._results_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._results_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._results_table.verticalHeader().setVisible(False)
        hdr = self._results_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self._results_table.setColumnWidth(1, 260)
        res_layout.addWidget(self._results_table)
        splitter.addWidget(results_box)

        # Lower pane: Live event log
        log_box = QWidget()
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(0, 6, 0, 0)
        log_layout.setSpacing(4)

        log_top = QHBoxLayout()
        log_top.setSpacing(6)
        log_hdr = QLabel("Live Event Log")
        log_hdr.setStyleSheet("font-weight: 600; color: #cbd5eb;")
        log_top.addWidget(log_hdr)
        log_top.addStretch(1)
        self._btn_copy_log = QPushButton("Copy Log")
        self._btn_copy_log.setObjectName("CompactBtn")
        self._btn_copy_log.setToolTip("Copy the live event log to your clipboard for issue reports")
        self._btn_copy_log.clicked.connect(self._copy_log)
        log_top.addWidget(self._btn_copy_log)
        btn_clear_log = QPushButton("Clear Log")
        btn_clear_log.setObjectName("CompactBtn")
        btn_clear_log.clicked.connect(self._clear_log)
        log_top.addWidget(btn_clear_log)
        log_layout.addLayout(log_top)

        self._log_view = QPlainTextEdit()
        self._log_view.setAcceptDrops(False)
        self._log_view.viewport().setAcceptDrops(False)
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(MAX_LOG_BLOCKS)
        self._log_view.setPlaceholderText(
            "The anvil is quiet — drag & drop ROMs or folders here, or place them in ./drop and click Auto Forge / Forge Now."
        )
        log_layout.addWidget(self._log_view)
        splitter.addWidget(log_box)

        splitter.setSizes([240, 220])
        layout.addWidget(splitter, stretch=1)
        return tab

    def _build_doctor_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        top_bar = QHBoxLayout()
        self._doctor_summary = QLabel("Checking tools, keys, and storage...")
        self._doctor_summary.setStyleSheet("color: #b7c2d9;")
        top_bar.addWidget(self._doctor_summary)
        top_bar.addStretch(1)

        self._btn_import_keys = QPushButton("Import Keys && .tsv...")
        self._btn_import_keys.setObjectName("PrimaryBtn")
        self._btn_import_keys.setToolTip(
            "Import Switch prod.keys, 3DS aes_keys.txt/boot9.bin/seeddb.bin, or PS Vita PSV_*.tsv files (or auto-detect from emulators)"
        )
        self._btn_import_keys.clicked.connect(self.open_keys_manager)
        top_bar.addWidget(self._btn_import_keys)

        btn_open_tools = QPushButton("Open tools/ Folder")
        btn_open_tools.clicked.connect(self.open_tools_folder)
        top_bar.addWidget(btn_open_tools)

        self._btn_refresh_doctor = QPushButton("Refresh Status")
        self._btn_refresh_doctor.clicked.connect(self.refresh_doctor)
        top_bar.addWidget(self._btn_refresh_doctor)
        layout.addLayout(top_bar)

        self._doctor_table = QTableWidget(0, 4)
        self._doctor_table.setHorizontalHeaderLabels(["Category", "Check", "Status", "Details"])
        self._doctor_table.setAlternatingRowColors(True)
        self._doctor_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._doctor_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._doctor_table.verticalHeader().setVisible(False)
        dh = self._doctor_table.horizontalHeader()
        dh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        dh.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        dh.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        dh.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._doctor_table, stretch=1)
        return tab

    def _build_settings_tab(self) -> QWidget:
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(10)

        scroll = QScrollArea()
        scroll.setObjectName("TransparentScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        inner = QWidget()
        inner.setStyleSheet("background-color: transparent;")
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(0, 0, 6, 0)
        layout.setSpacing(12)

        # Core pipeline settings (persisted to config.toml)
        cfg_group = QGroupBox(f"Pipeline Configuration ({self.config.config_path.name})")
        form = QFormLayout(cfg_group)
        form.setSpacing(10)

        watch_row = QHBoxLayout()
        self._edit_watch_dir = QLineEdit()
        self._edit_watch_dir.textChanged.connect(self._update_settings_overlap_warning)
        btn_browse_watch = QPushButton("Browse...")
        btn_browse_watch.clicked.connect(self._browse_watch_dir)
        watch_row.addWidget(self._edit_watch_dir, stretch=1)
        watch_row.addWidget(btn_browse_watch)
        form.addRow("Watch Folder (watch_dir):", watch_row)

        lib_row = QHBoxLayout()
        self._edit_library_root = QLineEdit()
        self._edit_library_root.textChanged.connect(self._update_settings_overlap_warning)
        btn_browse_lib = QPushButton("Browse...")
        btn_browse_lib.clicked.connect(self._browse_library_root)
        lib_row.addWidget(self._edit_library_root, stretch=1)
        lib_row.addWidget(btn_browse_lib)
        form.addRow(f"ROM Library ({self.config.platform_key} library_root):", lib_row)

        self._lbl_overlap_warning = QLabel("")
        self._lbl_overlap_warning.setWordWrap(True)
        self._lbl_overlap_warning.setStyleSheet(
            "color: #fbbf24; background-color: #2d2312; border: 1px solid #92400e; "
            "border-radius: 6px; padding: 6px 10px; font-size: 12px;"
        )
        self._lbl_overlap_warning.setVisible(False)
        form.addRow("", self._lbl_overlap_warning)

        self._combo_post_action = QComboBox()
        self._combo_post_action.addItem("move — Move originals to processed/ (recommended)", "move")
        self._combo_post_action.addItem("delete — Delete originals after verified arrival", "delete")
        form.addRow("Post-Process Action:", self._combo_post_action)

        layout.addWidget(cfg_group)

        # Desktop / Tray behavior (persisted via QSettings)
        ui_group = QGroupBox("Desktop && System Tray")
        ui_layout = QVBoxLayout(ui_group)
        self._chk_auto_watch = QCheckBox("Start Auto Forge automatically when Völundr launches")
        self._chk_min_to_tray = QCheckBox("Hide to system tray when closing the window")
        self._chk_notifications = QCheckBox("Show desktop notifications when ROMs finish or are quarantined")
        self._chk_auto_update_check = QCheckBox("Check GitHub for Völundr updates on startup")
        self._chk_auto_watch.toggled.connect(self._save_ui_preferences)
        self._chk_min_to_tray.toggled.connect(self._save_ui_preferences)
        self._chk_notifications.toggled.connect(self._save_ui_preferences)
        self._chk_auto_update_check.toggled.connect(self._save_ui_preferences)
        ui_layout.addWidget(self._chk_auto_watch)
        ui_layout.addWidget(self._chk_min_to_tray)
        ui_layout.addWidget(self._chk_notifications)
        ui_layout.addWidget(self._chk_auto_update_check)
        layout.addWidget(ui_group)

        # Maintenance & Setup shortcuts (wraps automatically on narrower displays)
        maint_group = QGroupBox("Setup && Maintenance")
        maint_row = FlowLayout(maint_group, spacing=8)

        btn_wizard = QPushButton("Run Setup Wizard...")
        btn_wizard.clicked.connect(lambda: self.open_setup_wizard(is_first_run=False))
        maint_row.addWidget(btn_wizard)

        btn_advanced = QPushButton("Advanced Settings...")
        btn_advanced.clicked.connect(self.open_advanced_settings)
        maint_row.addWidget(btn_advanced)

        btn_updates = QPushButton("Check for Updates")
        btn_updates.clicked.connect(self.open_update_dialog)
        maint_row.addWidget(btn_updates)

        btn_open_cfg = QPushButton("Open config.toml")
        btn_open_cfg.clicked.connect(self._open_config_file)
        maint_row.addWidget(btn_open_cfg)

        if sys.platform == "win32" or sys.platform.startswith("linux"):
            self._btn_create_shortcut = QPushButton("Create Desktop Shortcut")
            self._btn_create_shortcut.setToolTip(
                "Create branded Völundr shortcuts on your Desktop and Start Menu using docs/assets/volundr.ico"
                if sys.platform == "win32"
                else "Create branded Völundr Application Menu and Desktop (.desktop) launchers using docs/assets/logo.svg"
            )
            self._btn_create_shortcut.clicked.connect(self._create_desktop_shortcuts)
            maint_row.addWidget(self._btn_create_shortcut)

        layout.addWidget(maint_group)
        layout.addStretch(1)
        scroll.setWidget(inner)
        outer.addWidget(scroll, stretch=1)

        # Save bar (always pinned cleanly at the bottom)
        save_row = QHBoxLayout()
        self._lbl_settings_status = QLabel("")
        self._lbl_settings_status.setStyleSheet("color: #8b95ad;")
        save_row.addWidget(self._lbl_settings_status)
        save_row.addStretch(1)

        btn_save = QPushButton("Save && Apply")
        btn_save.setObjectName("PrimaryBtn")
        btn_save.clicked.connect(self._save_settings)
        save_row.addWidget(btn_save)
        outer.addLayout(save_row)

        return tab

    # --------------------------------------------------------------------------
    # System Tray
    # --------------------------------------------------------------------------
    def _setup_tray(self) -> None:
        self._tray: QSystemTrayIcon | None = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        tray = QSystemTrayIcon(self._icon_paused, self)
        tray.setToolTip(f"Völundr v{__version__} — Paused")

        menu = QMenu(self)
        self._act_show_hide = QAction("Show / Hide Völundr", self)
        self._act_show_hide.triggered.connect(self._toggle_window_visibility)
        menu.addAction(self._act_show_hide)

        self._act_tray_watch = QAction("Auto Forge", self)
        self._act_tray_watch.triggered.connect(self.toggle_watching)
        menu.addAction(self._act_tray_watch)

        self._act_tray_scan = QAction("Forge Drop Folder Now", self)
        self._act_tray_scan.triggered.connect(self.trigger_scan_once)
        menu.addAction(self._act_tray_scan)

        menu.addSeparator()

        act_drop = QAction("Open Drop Folder", self)
        act_drop.triggered.connect(self.open_drop_folder)
        menu.addAction(act_drop)

        act_lib = QAction("Open Library Folder", self)
        act_lib.triggered.connect(self.open_library_folder)
        menu.addAction(act_lib)

        act_updates = QAction("Check for Updates...", self)
        act_updates.triggered.connect(self.open_update_dialog)
        menu.addAction(act_updates)

        menu.addSeparator()

        act_quit = QAction("Quit Völundr", self)
        act_quit.triggered.connect(self.quit_application)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_and_raise()

    def _toggle_window_visibility(self) -> None:
        if self.isVisible() and not self.isMinimized():
            self.hide()
        else:
            self.show_and_raise()

    def show_and_raise(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _notify(self, title: str, body: str, *, warning: bool = False) -> None:
        if self._tray is None or not self._chk_notifications.isChecked():
            return
        icon = (
            QSystemTrayIcon.MessageIcon.Warning
            if warning
            else QSystemTrayIcon.MessageIcon.Information
        )
        self._tray.showMessage(title, body, icon, 5000)

    # --------------------------------------------------------------------------
    # Watcher & One-Shot Scan Control
    # --------------------------------------------------------------------------
    def toggle_watching(self) -> None:
        if self._watching:
            self.stop_watching()
        else:
            self.start_watching()

    def start_watching(self) -> None:
        if self._watching or self._scanning or self._custom_forge_busy:
            return
        overlap_err = check_watch_library_overlap(
            self.config.paths.watch_dir, self.config.paths.library_root
        )
        if overlap_err:
            QMessageBox.critical(self, "Invalid Folder Configuration", overlap_err)
            return
        ensure_local_directories(self.config)
        watcher = PipelineWatcher(
            self.config,
            on_event_log=lambda msg: self._signals.event_logged.emit(_now_hms(), msg),
            on_outcome=lambda outcome: self._signals.outcome_received.emit(outcome),
            on_error=lambda path, exc: self._signals.error_received.emit(path.name, str(exc)),
            on_job_start=lambda src, det: self._signals.job_started.emit(src, det),
            on_progress=lambda p: self._signals.progress_updated.emit(p),
        )
        watcher.start_background(scan_existing=True)
        self._watcher = watcher
        self._watching = True
        self._append_log(
            f"Watch mode started — monitoring `{self.config.paths.watch_dir}` -> `{self.config.paths.library_root}`"
        )
        self._refresh_state_ui()

    def stop_watching(self) -> None:
        watcher = self._watcher
        if watcher is None:
            self._watching = False
            self._refresh_state_ui()
            return
        self._watcher = None
        self._watching = False
        self._btn_toggle_watch.setEnabled(False)
        self._btn_toggle_watch.setText("Stopping...")
        self._append_log("Stopping watcher cleanly (waiting for any active job)...")

        def _stop_worker() -> None:
            try:
                watcher.stop(timeout=15.0)
            finally:
                self._signals.watcher_stopped.emit()

        threading.Thread(target=_stop_worker, name="volundr-gui-stop", daemon=True).start()

    def _on_watcher_stopped(self) -> None:
        self._clear_dangling_in_progress_rows()
        self._append_log("Watcher paused.")
        self._refresh_state_ui()

    def trigger_scan_once(self) -> None:
        if self._scanning or self._custom_forge_busy:
            return
        if self._watching:
            self._append_log("Watcher is already active — newly dropped files are processed automatically.")
            return
        overlap_err = check_watch_library_overlap(
            self.config.paths.watch_dir, self.config.paths.library_root
        )
        if overlap_err:
            QMessageBox.critical(self, "Invalid Folder Configuration", overlap_err)
            return
        self._scanning = True
        self._refresh_state_ui()
        self._append_log(f"Starting one-shot scan of `{self.config.paths.watch_dir}`...")

        def _scan_worker() -> None:
            try:
                outcomes, errs = scan_watch_dir_once(
                    self.config,
                    dry_run=False,
                    verify_stability=True,
                    on_outcome=lambda o: self._signals.outcome_received.emit(o),
                    on_error=lambda p, e: self._signals.error_received.emit(p.name, str(e)),
                    on_job_start=lambda src, det: self._signals.job_started.emit(src, det),
                    on_progress=lambda p: self._signals.progress_updated.emit(p),
                    hold_on_missing_key=True,
                    hold_on_switch_downgrade=True,
                )
                self._signals.scan_finished.emit(len(outcomes), errs)
            except Exception as exc:
                self._signals.error_received.emit("scan", str(exc))
                self._signals.scan_finished.emit(0, 1)

        threading.Thread(target=_scan_worker, name="volundr-gui-scan", daemon=True).start()

    def _on_scan_finished(self, count: int, errors: int) -> None:
        self._scanning = False
        self._forge_progress_wrap.setVisible(False)
        self._clear_dangling_in_progress_rows()
        if count == 0 and errors == 0:
            self._append_log("One-shot scan complete: no actionable ROMs found in drop folder.")
        else:
            self._append_log(f"One-shot scan complete: {count} item(s) processed, {errors} error(s).")
        self._refresh_state_ui()

    def handle_dropped_paths(self, raw_paths: list[Path]) -> None:
        """Accept ROM files, archives, or folders dragged onto Forge & Activity and forge them."""
        if self._custom_forge_busy:
            self._append_log("Ignored drag-and-drop while Custom Forge is running.")
            return
        normalized = _normalize_dropped_paths(raw_paths)
        if not normalized:
            return

        watch_root = self.config.paths.watch_dir.resolve()
        direct_items: list[Path] = []
        watcher_items: list[Path] = []
        for p in normalized:
            in_watch = False
            try:
                in_watch = p.is_relative_to(watch_root)
            except OSError:
                in_watch = False
            if in_watch and self._watching and self._watcher is not None:
                watcher_items.append(p)
            else:
                direct_items.append(p)

        for wp in watcher_items:
            if self._watcher is not None:
                self._watcher.register_candidate(wp)
        if watcher_items and not direct_items:
            self._append_log(
                f"Queued {len(watcher_items)} item(s) already in drop/ via active Auto Forge watcher."
            )
            return

        if not direct_items:
            return

        names_preview = ", ".join(p.name for p in direct_items[:3])
        if len(direct_items) > 3:
            names_preview += f" (+{len(direct_items) - 3} more)"
        outside_count = 0
        for p in direct_items:
            try:
                if not p.is_relative_to(watch_root):
                    outside_count += 1
            except OSError:
                outside_count += 1
        keep_note = " (originals outside drop/ kept intact)" if outside_count > 0 else ""
        self._append_log(f"Dropped {len(direct_items)} item(s) to forge: {names_preview}{keep_note}")

        self._drop_queue.put(direct_items)
        self._drop_forging = True
        self._refresh_state_ui()
        self._ensure_drop_worker_running()

    def _ensure_drop_worker_running(self) -> None:
        with self._drop_worker_lock:
            if self._drop_worker_thread is not None and self._drop_worker_thread.is_alive():
                return
            t = threading.Thread(
                target=self._drop_forge_worker_loop,
                name="volundr-gui-drop-forge",
                daemon=True,
            )
            self._drop_worker_thread = t
            t.start()

    def _drop_forge_worker_loop(self) -> None:
        while not self._quitting:
            try:
                dropped_paths = self._drop_queue.get_nowait()
            except queue.Empty:
                break

            try:
                active_cfg = self.config
                ensure_local_directories(active_cfg)
                watch_root = active_cfg.paths.watch_dir.resolve()

                batches = expand_dropped_paths(dropped_paths, active_cfg)
                if not batches:
                    names = ", ".join(p.name for p in dropped_paths[:3])
                    self._signals.event_logged.emit(
                        _now_hms(),
                        f"• No actionable ROMs found in dropped item(s): {names}",
                    )
                    continue

                if len(batches) > len(dropped_paths) or any(p.is_dir() for p in dropped_paths):
                    if len(batches) > 1:
                        self._signals.event_logged.emit(
                            _now_hms(),
                            f"Expanded dropped folder(s) into {len(batches)} game job(s).",
                        )

                total_jobs = len(batches)
                for idx, (batch_kind, batch, platform_hint) in enumerate(batches, start=1):
                    if self._quitting:
                        break
                    existing = [p for p in batch if p.exists()]
                    if not existing:
                        continue

                    all_inside_watch = True
                    for p in existing:
                        try:
                            if not p.resolve().is_relative_to(watch_root):
                                all_inside_watch = False
                                break
                        except OSError:
                            all_inside_watch = False
                            break
                    keep_source = not all_inside_watch

                    src_label = (
                        f"{existing[0].name} (+{len(existing) - 1})"
                        if len(existing) > 1
                        else existing[0].name
                    )
                    if batch_kind == "switch" and len(existing) > 1:
                        label = f"Switch bundle ({len(existing)} items): " + " + ".join(p.name for p in existing)
                    elif batch_kind == "multidisc" and len(existing) > 1:
                        label = f"multi-disc bundle ({len(existing)} items): " + " + ".join(p.name for p in existing)
                    else:
                        label = existing[0].name

                    progress_tag = f"({idx}/{total_jobs}) " if total_jobs > 1 else ""
                    hint_tag = f" [{platform_hint}]" if platform_hint else ""
                    self._signals.job_started.emit(
                        src_label,
                        f"{progress_tag}Forging in progress{hint_tag}...",
                    )
                    self._signals.event_logged.emit(
                        _now_hms(),
                        f"Forging dropped job {progress_tag}{label}{hint_tag}",
                    )

                    try:
                        def _on_drop_tick(upd: ToolProgressUpdate, _idx=idx, _tot=total_jobs, _lbl=src_label) -> None:
                            det = f"{upd.tool_label} {upd.percent:.0f}%" if upd.percent is not None else upd.tool_label
                            self._signals.progress_updated.emit({
                                "active": True,
                                "mode": "drop",
                                "current_index": _idx,
                                "total_items": _tot,
                                "current_label": _lbl,
                                "tool_detail": det,
                                "tool_percent": upd.percent,
                                "overall_percent": (((_idx - 1) + ((upd.percent or 0.0) / 100.0)) / max(1, _tot)) * 100.0,
                            })

                        self._signals.progress_updated.emit({
                            "active": True,
                            "mode": "drop",
                            "current_index": idx,
                            "total_items": total_jobs,
                            "current_label": src_label,
                            "tool_detail": "Forging...",
                            "tool_percent": None,
                            "overall_percent": ((idx - 1) / max(1, total_jobs)) * 100.0,
                        })
                        allow_dg = any(p.resolve() in self._allow_downgrade_drop_paths for p in existing)
                        if allow_dg:
                            for p in existing:
                                self._allow_downgrade_drop_paths.discard(p.resolve())
                        with capture_stream_progress(_on_drop_tick):
                            outcome = execute_ingestion_batch(
                                batch_kind,
                                existing,
                                active_cfg,
                                dry_run=False,
                                keep_source=keep_source,
                                platform_hint=platform_hint,
                                hold_on_missing_key=True,
                                hold_on_switch_downgrade=not allow_dg,
                                allow_switch_downgrade=allow_dg,
                            )
                        if outcome.keys_installed:
                            try:
                                active_cfg = load_config(
                                    active_cfg.config_path,
                                    platform_override=active_cfg.platform_key,
                                )
                            except ConfigError:
                                pass
                        self._signals.outcome_received.emit(outcome)
                    except Exception as exc:
                        self._signals.error_received.emit(existing[0].name, str(exc))
            finally:
                self._drop_queue.task_done()

        self._signals.drop_batch_finished.emit()

    def _on_drop_batch_finished(self) -> None:
        self._clear_dangling_in_progress_rows()
        if self._drop_queue.empty():
            self._drop_forging = False
            self._forge_progress_wrap.setVisible(False)
            self._refresh_state_ui()
        else:
            self._ensure_drop_worker_running()

    # --------------------------------------------------------------------------
    # Signal Slots & Live Feed Rendering
    # --------------------------------------------------------------------------
    def _append_log(self, message: str, ts: str | None = None) -> None:
        stamp = ts or _now_hms()
        stripped = message.lstrip()
        if stripped.startswith("ℹ"):
            color = "#7dd3fc"
        elif stripped.startswith("⚠"):
            color = "#fbbf24"
        elif stripped.startswith("✖"):
            color = "#f87171"
        elif stripped.startswith(("✔", "🔑")):
            color = "#4ade80"
        else:
            color = "#d6deee"
        safe_msg = html.escape(message).replace("\n", "<br>")
        self._log_view.appendHtml(
            f"<span style='color:#7c879f;'>[{stamp}]</span> "
            f"<span style='color:{color};'>{safe_msg}</span>"
        )

    def _copy_log(self) -> None:
        text = self._log_view.toPlainText().strip()
        if not text:
            self._btn_copy_log.setText("Log Empty")
            self._copy_log_reset_timer.start(1500)
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)
        self._btn_copy_log.setText("Copied ✓")
        self._copy_log_reset_timer.start(1800)

    def _reset_copy_log_button(self) -> None:
        self._btn_copy_log.setText("Copy Log")

    def _clear_log(self) -> None:
        self._log_view.clear()

    def _on_event_logged(self, ts: str, msg: str) -> None:
        self._append_log(msg, ts=ts)

    def _find_in_progress_row(self) -> int:
        for row in range(self._results_table.rowCount()):
            status_item = self._results_table.item(row, 2)
            if status_item is not None and bool(status_item.data(Qt.ItemDataRole.UserRole)):
                return row
        return -1

    def _clear_dangling_in_progress_rows(self) -> None:
        for row in range(self._results_table.rowCount() - 1, -1, -1):
            status_item = self._results_table.item(row, 2)
            if status_item is not None and bool(status_item.data(Qt.ItemDataRole.UserRole)):
                self._results_table.removeRow(row)

    def _set_row_cells(
        self,
        row: int,
        source_label: str,
        status_label: str,
        detail: str,
        color_hex: str,
        *,
        in_progress: bool = False,
    ) -> None:
        vals = (_now_hms(), source_label, status_label, detail)
        for col, text in enumerate(vals):
            item = QTableWidgetItem(text)
            if col == 2:
                item.setForeground(QColor(color_hex))
                item.setData(Qt.ItemDataRole.UserRole, in_progress)
            self._results_table.setItem(row, col, item)

    def _add_result_row(
        self,
        source_label: str,
        status_label: str,
        detail: str,
        color_hex: str,
        *,
        in_progress: bool = False,
    ) -> None:
        if not in_progress:
            active_row = self._find_in_progress_row()
            if active_row >= 0:
                self._set_row_cells(
                    active_row,
                    source_label,
                    status_label,
                    detail,
                    color_hex,
                    in_progress=False,
                )
                return

        self._results_table.insertRow(0)
        self._set_row_cells(0, source_label, status_label, detail, color_hex, in_progress=in_progress)
        while self._results_table.rowCount() > MAX_RESULT_ROWS:
            self._results_table.removeRow(self._results_table.rowCount() - 1)

    def _on_job_started(self, source_label: str, detail: str) -> None:
        self._clear_dangling_in_progress_rows()
        self._add_result_row(source_label, "FORGING...", detail, "#60a5fa", in_progress=True)

    def _on_outcome_received(self, outcome: RoutingOutcome) -> None:
        if outcome.routed_files:
            self._session_forged += len(outcome.routed_files)
            self._session_source_bytes += outcome.source_bytes
            self._session_output_bytes += outcome.output_bytes
        if outcome.quarantined_files:
            self._session_quarantined += len(outcome.quarantined_files)
        if outcome.item_errors:
            self._session_errors += len(outcome.item_errors)
        self._refresh_session_summary()

        src_label = outcome.source_path.name
        if outcome.additional_sources:
            src_label = f"{src_label} (+{len(outcome.additional_sources)})"

        if outcome.keys_installed:
            detail = ", ".join(outcome.keys_installed)
            self._add_result_row(src_label, "KEYS INSTALLED", detail, "#4ade80")
            self._append_log(f"🔑 Installed key/license from drop/: {detail}")
            for note in outcome.user_notices:
                self._append_log(f"ℹ {note}")
            self._notify("Völundr — Keys Installed", f"{src_label} installed into tools/")
            if self._missing_key_dialog is not None and self._missing_key_dialog.isVisible():
                self._missing_key_dialog.clear_held_items()
                self._missing_key_dialog.hide()
            try:
                self._reload_config_and_apply(f"Keys auto-installed at {_now_hms()} ✓")
            except ConfigError:
                self.refresh_doctor()
        elif outcome.missing_keys and not outcome.routed_files and not outcome.quarantined_files:
            needed = ", ".join(dict.fromkeys(mk.required_files for mk in outcome.missing_keys))
            self._add_result_row(src_label, "NEEDS KEY", f"Missing: {needed}", "#fbbf24")
            for mk in outcome.missing_keys:
                self._append_log(f"⏸ Held {src_label}: {mk.reason}")
            self._notify("Völundr — Missing Key", f"{src_label}\nNeeds: {needed}", warning=True)
            self._show_missing_key_prompt(outcome.source_path, outcome.missing_keys)
        elif outcome.downgrade_prompts and not outcome.routed_files and not outcome.quarantined_files:
            dp0 = outcome.downgrade_prompts[0]
            detail = f"Older Switch update v{dp0.incoming_version} < installed v{dp0.nas_version}"
            self._add_result_row(src_label, "DOWNGRADE?", detail, "#fbbf24")
            for dp in outcome.downgrade_prompts:
                self._append_log(f"⏸ Held {src_label}: {dp.reason}")
            self._notify("Völundr — Older Switch Update", f"{src_label}\n{detail}", warning=True)
            self._show_switch_downgrade_prompt(outcome.source_path, outcome.downgrade_prompts)
        elif outcome.routed_files and outcome.item_errors:
            dest_names = ", ".join(str(p) for p in outcome.routed_files)
            err_summary = f"{len(outcome.routed_files)} forged, {len(outcome.item_errors)} error(s): {outcome.item_errors[0]}"
            self._add_result_row(src_label, "PARTIAL", err_summary, "#fbbf24")
            self._append_log(f"✔ Forged {src_label} -> {dest_names}")
            for err in outcome.item_errors:
                self._append_log(f"✖ ERROR ({src_label}): {err}")
            for note in outcome.user_notices:
                self._append_log(f"ℹ Tip: {note}")
            self._notify("Völundr — Partial Forge", err_summary, warning=True)
        elif outcome.quarantined_files:
            if outcome.quarantine_reasons:
                detail = "; ".join(outcome.quarantine_reasons)
            else:
                detail = ", ".join(p.name for p in outcome.quarantined_files)
            self._add_result_row(src_label, "QUARANTINED", detail, "#fbbf24")
            self._append_log(f"⚠ Quarantined {src_label}: {detail}")
            for err in outcome.item_errors:
                self._append_log(f"✖ ERROR ({src_label}): {err}")
            self._notify("Völundr — Quarantined", f"{src_label}\n{detail}", warning=True)
        elif outcome.routed_files:
            dest_names = ", ".join(str(p) for p in outcome.routed_files)
            if outcome.action_required and outcome.user_notices:
                self._add_result_row(src_label, "ACTION NEEDED", outcome.user_notices[0], "#fbbf24")
                self._append_log(f"✔ Forged {src_label} -> {dest_names}")
                for note in outcome.user_notices:
                    self._append_log(f"⚠ Action Needed: {note}")
                self._notify("Völundr — Action Needed", f"{src_label}\n{outcome.user_notices[0]}", warning=True)
            else:
                self._add_result_row(src_label, "FORGED", dest_names, "#4ade80")
                self._append_log(f"✔ Forged {src_label} -> {dest_names}")
                for note in outcome.user_notices:
                    self._append_log(f"ℹ Tip: {note}")
                self._notify("Völundr — ROM Forged", f"{outcome.routed_files[0].name}")
        else:
            status_tag = "DEFERRED" if "deferred" in outcome.post_action_taken.lower() else "SKIPPED"
            self._add_result_row(src_label, status_tag, outcome.post_action_taken, "#38bdf8")
            self._append_log(f"• {src_label}: {outcome.post_action_taken}")

    def _on_error_received(self, item_name: str, error_text: str) -> None:
        self._session_errors += 1
        self._refresh_session_summary()
        self._add_result_row(item_name, "ERROR", error_text, "#f87171")
        self._append_log(f"✖ ERROR ({item_name}): {error_text}")
        self._notify("Völundr — Error", f"{item_name}: {error_text}", warning=True)

    def _show_missing_key_prompt(self, source_path: Path, missing_keys: tuple) -> None:
        """Show or update the non-blocking Missing Key dialog so the user can drop the key and retry."""
        if self._missing_key_dialog is None:
            dlg = MissingKeyDialog(self.config.paths.project_root, parent=self)
            dlg.keys_imported.connect(self._on_missing_key_imported)
            dlg.retry_requested.connect(self._on_missing_key_retry)
            dlg.dismiss_requested.connect(self._on_missing_key_dismiss)
            self._missing_key_dialog = dlg
        self._missing_key_dialog.set_project_root(self.config.paths.project_root)
        self._missing_key_dialog.add_held_item(source_path, missing_keys)
        self._missing_key_dialog.show()
        self._missing_key_dialog.raise_()
        self._missing_key_dialog.activateWindow()

    def _on_missing_key_imported(self, imported_labels: list) -> None:
        try:
            reloaded = load_config(self.config.config_path, platform_override=self.config.platform_key)
            self.config = reloaded
            self._custom_forge_tab.set_config(self.config)
            self._patcher_tab.set_config(self.config)
            self._mod_sync_tab.set_config(self.config)
            if self._watcher is not None:
                self._watcher.update_config(self.config)
            summary = ", ".join(str(x) for x in imported_labels) if imported_labels else "console key/license"
            self._append_log(f"🔑 Imported {summary} — retrying held ROM(s)...")
            self.refresh_doctor()
        except ConfigError as exc:
            self._append_log(f"⚠ Config reload after key import failed: {exc}")

    def _on_missing_key_retry(self, held_paths: list) -> None:
        existing = [p for p in held_paths if isinstance(p, Path) and p.exists()]
        requeued = 0
        if self._watching and self._watcher is not None:
            requeued = self._watcher.retry_held_batches()
        if requeued == 0 and existing:
            self.handle_dropped_paths(existing)

    def _on_missing_key_dismiss(self, held_paths: list) -> None:
        if self._watcher is not None:
            paths_set = {p for p in held_paths if isinstance(p, Path)}
            self._watcher.dismiss_held_batches(paths_set or None)

    def _show_switch_downgrade_prompt(self, source_path: Path, prompts: tuple) -> None:
        """Show or update the non-blocking Older Switch Update dialog."""
        if self._switch_downgrade_dialog is None:
            dlg = SwitchDowngradeDialog(parent=self)
            dlg.downgrade_confirmed.connect(self._on_switch_downgrade_confirmed)
            dlg.dismiss_requested.connect(self._on_switch_downgrade_dismissed)
            self._switch_downgrade_dialog = dlg
        self._switch_downgrade_dialog.add_held_item(source_path, prompts)
        self._switch_downgrade_dialog.show()
        self._switch_downgrade_dialog.raise_()
        self._switch_downgrade_dialog.activateWindow()

    def _on_switch_downgrade_confirmed(self, held_paths: list) -> None:
        existing = [p for p in held_paths if isinstance(p, Path) and p.exists()]
        self._append_log(f"Confirmed Switch downgrade for {len(existing)} item(s) — stripping & re-merging...")
        requeued = 0
        if self._watching and self._watcher is not None:
            requeued = self._watcher.confirm_downgrade_batches({p.resolve() for p in existing} or None)
        if requeued == 0 and existing:
            for p in existing:
                self._allow_downgrade_drop_paths.add(p.resolve())
            self.handle_dropped_paths(existing)

    def _on_switch_downgrade_dismissed(self, held_paths: list) -> None:
        if self._watcher is not None:
            paths_set = {p.resolve() for p in held_paths if isinstance(p, Path)}
            self._watcher.dismiss_downgrade_batches(paths_set or None)
        self._append_log("Skipped older Switch update — keeping existing library version.")

    # --------------------------------------------------------------------------
    # Doctor Diagnostics Tab
    # --------------------------------------------------------------------------
    def refresh_doctor(self) -> None:
        self._btn_refresh_doctor.setEnabled(False)
        self._doctor_summary.setText("Running read-only diagnostics...")
        cfg_path = self.config.config_path
        platform_key = self.config.platform_key
        fallback_cfg = self.config

        def _doctor_worker() -> None:
            from main import collect_doctor_checks

            try:
                try:
                    fresh_cfg = load_config(cfg_path, platform_override=platform_key)
                except ConfigError:
                    fresh_cfg = fallback_cfg
                checks = collect_doctor_checks(fresh_cfg)
            except Exception as exc:
                checks = [("Runtime", "Diagnostics", "FAIL", str(exc))]
            self._signals.doctor_finished.emit(checks)

        threading.Thread(target=_doctor_worker, name="volundr-gui-doctor", daemon=True).start()

    def _on_doctor_finished(self, checks: list[tuple[str, str, str, str]]) -> None:
        self._doctor_table.setRowCount(0)
        ok_n = warn_n = fail_n = 0
        color_map = {"OK": "#4ade80", "WARN": "#fbbf24", "FAIL": "#f87171"}

        for cat, chk, status, detail in checks:
            if status == "OK":
                ok_n += 1
            elif status == "WARN":
                warn_n += 1
            else:
                fail_n += 1

            row = self._doctor_table.rowCount()
            self._doctor_table.insertRow(row)
            for col, text in enumerate((cat, chk, status, detail)):
                item = QTableWidgetItem(text)
                if col == 2:
                    item.setForeground(QColor(color_map.get(status, "#e6ebf5")))
                self._doctor_table.setItem(row, col, item)

        self._doctor_summary.setText(
            f"Profile: {self.config.platform_key}  •  {ok_n} OK  •  {warn_n} WARN  •  {fail_n} FAIL"
        )
        self._btn_refresh_doctor.setEnabled(True)

    # --------------------------------------------------------------------------
    # Settings Tab, QSettings Persistence & Dialogs
    # --------------------------------------------------------------------------
    @staticmethod
    def _read_bool_setting(settings: QSettings, key: str, default: bool) -> bool:
        raw = settings.value(key, default)
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(raw)

    def _load_ui_preferences(self) -> None:
        self._chk_auto_watch.blockSignals(True)
        self._chk_min_to_tray.blockSignals(True)
        self._chk_notifications.blockSignals(True)
        self._chk_auto_update_check.blockSignals(True)
        try:
            self._chk_auto_watch.setChecked(
                self._read_bool_setting(self._ui_settings, "ui/auto_watch_on_launch", False)
            )
            if self._tray is not None:
                self._chk_min_to_tray.setText("Hide to system tray when closing the window")
                self._chk_min_to_tray.setToolTip("")
                self._chk_min_to_tray.setEnabled(True)
                self._chk_min_to_tray.setChecked(
                    self._read_bool_setting(self._ui_settings, "ui/minimize_to_tray", True)
                )
            else:
                self._chk_min_to_tray.setText(
                    "Hide to system tray when closing the window (unavailable on this desktop — closing exits cleanly)"
                )
                self._chk_min_to_tray.setToolTip(
                    "No system tray was detected on this desktop environment "
                    "(for example, GNOME without an AppIndicator extension). "
                    "Closing the window will exit Völundr cleanly."
                )
                self._chk_min_to_tray.setChecked(False)
                self._chk_min_to_tray.setEnabled(False)
            self._chk_notifications.setChecked(
                self._read_bool_setting(self._ui_settings, "ui/notifications", True)
            )
            self._chk_auto_update_check.setChecked(
                self._read_bool_setting(self._ui_settings, "ui/check_updates_on_start", True)
            )
        finally:
            self._chk_auto_watch.blockSignals(False)
            self._chk_min_to_tray.blockSignals(False)
            self._chk_notifications.blockSignals(False)
            self._chk_auto_update_check.blockSignals(False)

    def _save_ui_preferences(self) -> None:
        self._ui_settings.setValue("ui/auto_watch_on_launch", self._chk_auto_watch.isChecked())
        if self._tray is not None and self._chk_min_to_tray.isEnabled():
            self._ui_settings.setValue("ui/minimize_to_tray", self._chk_min_to_tray.isChecked())
        self._ui_settings.setValue("ui/notifications", self._chk_notifications.isChecked())
        self._ui_settings.setValue(
            "ui/check_updates_on_start", self._chk_auto_update_check.isChecked()
        )
        self._ui_settings.sync()

    def _populate_settings_from_config(self) -> None:
        self._edit_watch_dir.setText(str(self.config.paths.watch_dir))
        self._edit_library_root.setText(self.config.paths.raw_library_root)
        idx = self._combo_post_action.findData(self.config.general.post_process_action.value)
        if idx >= 0:
            self._combo_post_action.setCurrentIndex(idx)
        self._update_settings_overlap_warning()

    def _update_settings_overlap_warning(self) -> None:
        watch_val = self._edit_watch_dir.text().strip()
        lib_val = self._edit_library_root.text().strip()
        if not watch_val or not lib_val:
            self._lbl_overlap_warning.setVisible(False)
            return
        try:
            w_path = resolve_local_path(watch_val, self.config.paths.project_root)
            l_path = resolve_library_root(lib_val, self.config.paths.project_root, self.config.platform_key)
            overlap_err = check_watch_library_overlap(w_path, l_path)
        except ConfigError:
            overlap_err = None
        if overlap_err:
            self._lbl_overlap_warning.setText(f"⚠ {overlap_err}")
            self._lbl_overlap_warning.setVisible(True)
        else:
            self._lbl_overlap_warning.setVisible(False)

    def _reload_config_and_apply(self, status_note: str) -> None:
        reloaded = load_config(self.config.config_path, platform_override=self.config.platform_key)
        was_watching = self._watching
        if was_watching and self._watcher is not None:
            self._watcher.stop(timeout=10.0)
            self._watcher = None
            self._watching = False

        self.config = reloaded
        ensure_local_directories(self.config)
        self._custom_forge_tab.set_config(self.config)
        self._patcher_tab.set_config(self.config)
        self._mod_sync_tab.set_config(self.config)
        self._populate_settings_from_config()
        self._refresh_info_strip()
        self._lbl_settings_status.setText(status_note)
        self._lbl_settings_status.setStyleSheet("color: #4ade80;")
        self._append_log("Configuration reloaded from config.toml.")
        self.refresh_doctor()

        if was_watching:
            self.start_watching()
        else:
            self._refresh_state_ui()

    def open_setup_wizard(self, *, is_first_run: bool = False) -> None:
        dlg = SetupWizardDialog(self.config.config_path, is_first_run=is_first_run, parent=self)
        result = dlg.exec()
        self._ui_settings.setValue("ui/setup_wizard_seen", True)
        self._ui_settings.sync()
        if result == SetupWizardDialog.DialogCode.Accepted:
            try:
                self._reload_config_and_apply(f"Setup wizard completed at {_now_hms()} ✓")
            except ConfigError as exc:
                QMessageBox.critical(self, "Configuration Error", str(exc))

    def open_keys_manager(self) -> None:
        dlg = KeysManagerDialog(
            self.config.config_path,
            platform_key=self.config.platform_key,
            parent=self,
        )
        changed = False

        def _mark_changed() -> None:
            nonlocal changed
            changed = True

        dlg.keys_changed.connect(_mark_changed)
        dlg.exec()
        if changed:
            try:
                self._reload_config_and_apply(f"Console keys & licenses updated at {_now_hms()} ✓")
            except ConfigError:
                self.refresh_doctor()

    def maybe_show_first_run_wizard(self) -> None:
        """Open the Setup Wizard once on the user's very first GUI launch."""
        if not self._read_bool_setting(self._ui_settings, "ui/setup_wizard_seen", False):
            self.open_setup_wizard(is_first_run=True)

    def open_advanced_settings(self) -> None:
        dlg = AdvancedSettingsDialog(self.config, parent=self)
        if dlg.exec() == AdvancedSettingsDialog.DialogCode.Accepted:
            try:
                self._reload_config_and_apply(f"Advanced settings saved at {_now_hms()} ✓")
            except ConfigError as exc:
                QMessageBox.critical(self, "Configuration Error", str(exc))

    def _check_updates_silently(self) -> None:
        def _worker() -> None:
            res = check_for_updates()
            self._signals.update_checked.emit(res)

        threading.Thread(target=_worker, name="volundr-bg-update-check", daemon=True).start()

    def _on_background_update_checked(self, res: UpdateCheckResult) -> None:
        if res.update_available:
            self._btn_update_pill.setText(f"Update v{res.latest_version} Available")
            self._btn_update_pill.setVisible(True)
            self._append_log(
                f"New Völundr release available: v{res.latest_version} (current: v{res.current_version})"
            )

    def open_update_dialog(self) -> None:
        self.show_and_raise()
        dlg = UpdateDialog(self.config.paths.project_root, parent=self)
        dlg.restart_requested.connect(self._restart_application)
        dlg.exec()

    def _restart_application(self) -> None:
        """Spawn a fresh GUI instance and cleanly exit this process."""
        main_py = self.config.paths.project_root / "main.py"
        cmd = [sys.executable, str(main_py), "--config", str(self.config.config_path), "gui"]
        if self._custom_forge_tab.is_busy():
            reply = QMessageBox.question(
                self,
                "Custom Forge Running",
                "Custom Forge is still running. Cancel it and quit Völundr?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._custom_forge_tab.cancel_active()

        self._quitting = True
        self._shutdown_cleanup()
        subprocess.Popen(cmd, cwd=str(self.config.paths.project_root))
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _browse_watch_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Watch Folder (drop)", self._edit_watch_dir.text() or str(self.config.paths.project_root)
        )
        if chosen:
            self._edit_watch_dir.setText(chosen)

    def _browse_library_root(self) -> None:
        start = str(self.config.paths.library_root) if self.config.paths.library_root.is_dir() else str(self.config.paths.project_root)
        chosen = QFileDialog.getExistingDirectory(self, "Select ROM Library Root Folder", start)
        if chosen:
            self._edit_library_root.setText(chosen)

    def _save_settings(self) -> None:
        watch_val = self._edit_watch_dir.text().strip()
        lib_val = self._edit_library_root.text().strip()
        action_val = str(self._combo_post_action.currentData() or PostProcessAction.MOVE.value)
        self._save_ui_preferences()

        try:
            save_basic_settings(
                self.config.config_path,
                self.config.platform_key,
                watch_dir=watch_val,
                library_root=lib_val,
                post_process_action=action_val,
            )
            self._reload_config_and_apply(f"Saved at {_now_hms()} ✓")
        except ConfigError as exc:
            QMessageBox.critical(self, "Invalid Settings", str(exc))

    def _open_local_path(self, path: Path) -> None:
        if not path.exists():
            QMessageBox.warning(self, "Path Not Found", f"Directory does not exist yet:\n{path}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def open_drop_folder(self) -> None:
        ensure_local_directories(self.config)
        self._open_local_path(self.config.paths.watch_dir)

    def open_library_folder(self) -> None:
        self._open_local_path(self.config.paths.library_root)

    def open_tools_folder(self) -> None:
        tools_dir = self.config.paths.project_root / "tools"
        tools_dir.mkdir(parents=True, exist_ok=True)
        self._open_local_path(tools_dir)

    def _open_config_file(self) -> None:
        self._open_local_path(self.config.config_path)

    def _create_desktop_shortcuts(self) -> None:
        try:
            created = create_volundr_shortcuts(
                self.config.paths.project_root,
                desktop=True,
                start_menu=True,
                local_folder=(sys.platform == "win32"),
            )
            self._lbl_settings_status.setText(f"Created {len(created)} Völundr shortcut(s) ✓")
            self._lbl_settings_status.setStyleSheet("color: #4ade80;")
            if created:
                self._append_log("✔ Created branded desktop shortcut(s): " + ", ".join(str(p) for p in created))
        except Exception as exc:
            QMessageBox.warning(self, "Shortcut Creation Failed", str(exc))

    def _check_custom_forge_can_start(self) -> str | None:
        if self._scanning or self._drop_forging:
            return "Wait for the active Forge Now / drag-and-drop job to finish before starting Custom Forge."
        return None

    def _on_custom_forge_busy_changed(self, active: bool) -> None:
        self._custom_forge_busy = active
        if active:
            self._resume_watch_after_custom_forge = self._watching
            if self._watching:
                self.stop_watching()
            self._append_log("Auto Forge & drop scanning paused while Custom Forge is running.")
        else:
            if self._resume_watch_after_custom_forge:
                self._resume_watch_after_custom_forge = False
                self.start_watching()
        self._refresh_info_strip()
        self._refresh_state_ui()

    def _on_forge_progress_updated(self, payload: dict) -> None:
        active = bool(payload.get("active"))
        if not active:
            self._forge_progress_wrap.setVisible(False)
            self._forge_progress_bar.setRange(0, 1000)
            self._forge_progress_bar.setValue(0)
            return
        self._forge_progress_wrap.setVisible(True)
        pct = payload.get("overall_percent")
        if pct is None:
            self._forge_progress_bar.setRange(0, 0)
        else:
            self._forge_progress_bar.setRange(0, 1000)
            self._forge_progress_bar.setValue(int(min(1000, max(0, float(pct) * 10))))
        cur_idx = int(payload.get("current_index") or 1)
        tot_items = int(payload.get("total_items") or 1)
        lbl = str(payload.get("current_label") or "")
        det = str(payload.get("tool_detail") or "")
        det_part = f" ({det})" if det else ""
        self._forge_progress_label.setText(f"[{cur_idx}/{tot_items}] {lbl}{det_part}")

    def _reset_session_summary(self) -> None:
        self._session_forged = 0
        self._session_quarantined = 0
        self._session_errors = 0
        self._session_source_bytes = 0
        self._session_output_bytes = 0
        self._refresh_session_summary()

    def _refresh_session_summary(self) -> None:
        saved = max(0, self._session_source_bytes - self._session_output_bytes)
        if self._session_source_bytes > 0:
            pct = (saved / self._session_source_bytes) * 100.0
            size_part = (
                f" · {format_bytes_human(self._session_source_bytes)} → "
                f"{format_bytes_human(self._session_output_bytes)} · "
                f"Saved {format_bytes_human(saved)} ({pct:.0f}%)"
            )
        else:
            size_part = ""
        self._lbl_session_summary.setText(
            f"Session: {self._session_forged} forged{size_part} · "
            f"{self._session_quarantined} quarantined · {self._session_errors} errors"
        )

    def _refresh_info_strip(self) -> None:
        if self._custom_forge_busy:
            self._info_strip.setText(
                "<span style='color:#fbbf24;'><b>Auto Forge &amp; drop scanning are paused while Custom Forge is running.</b></span>"
            )
            return
        self._info_strip.setText(
            f"<b>Drop Folder:</b> {self.config.paths.watch_dir} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Library:</b> {self.config.paths.library_root} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Post-Action:</b> {self.config.general.post_process_action.value}"
        )

    def _refresh_state_ui(self) -> None:
        if self._custom_forge_busy:
            self._status_indicator.set_state("scanning")
            self._btn_toggle_watch.setEnabled(False)
            self._btn_scan.setEnabled(False)
            icon = self._icon_watching
            tooltip = f"Völundr v{__version__} — Custom Forge running..."
        elif self._scanning or (self._drop_forging and not self._watching):
            self._status_indicator.set_state("scanning")
            self._btn_toggle_watch.setEnabled(False)
            self._btn_scan.setEnabled(False)
            icon = self._icon_watching
            tooltip = (
                f"Völundr v{__version__} — Forging dropped ROMs..."
                if self._drop_forging and not self._scanning
                else f"Völundr v{__version__} — Forging drop folder..."
            )
        elif self._watching:
            self._status_indicator.set_state("watching")
            self._btn_toggle_watch.setEnabled(True)
            self._btn_toggle_watch.setText("Pause Forge")
            self._btn_toggle_watch.setToolTip("Pause automatic monitoring of the drop folder")
            self._btn_toggle_watch.setObjectName("DangerBtn")
            self._btn_scan.setEnabled(False)
            icon = self._icon_watching
            tooltip = f"Völundr v{__version__} — Auto-Forging {self.config.paths.watch_dir.name}/"
        else:
            self._status_indicator.set_state("paused")
            self._btn_toggle_watch.setEnabled(True)
            self._btn_toggle_watch.setText("Auto Forge")
            self._btn_toggle_watch.setToolTip("Continuously monitor the drop folder and forge incoming ROMs automatically")
            self._btn_toggle_watch.setObjectName("PrimaryBtn")
            self._btn_scan.setEnabled(True)
            icon = self._icon_paused
            tooltip = f"Völundr v{__version__} — Paused"

        # Force Qt to re-evaluate objectName stylesheet change
        self._btn_toggle_watch.style().unpolish(self._btn_toggle_watch)
        self._btn_toggle_watch.style().polish(self._btn_toggle_watch)

        # Keep clean Völundr shield on the window/taskbar; show live status dot in system tray
        self.setWindowIcon(self._icon_app)
        if self._tray is not None:
            self._tray.setIcon(icon)
            self._tray.setToolTip(tooltip)
            self._act_tray_watch.setText("Pause Forge" if self._watching else "Auto Forge")
            self._act_tray_watch.setEnabled(not self._custom_forge_busy)
            self._act_tray_scan.setEnabled(not self._watching and not self._scanning and not self._custom_forge_busy)

    # --------------------------------------------------------------------------
    # Close-to-Tray & Clean Shutdown
    # --------------------------------------------------------------------------
    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 (Qt override)
        self._save_ui_preferences()
        if (
            not self._quitting
            and self._tray is not None
            and self._chk_min_to_tray.isChecked()
        ):
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray.showMessage(
                    "Völundr minimized to tray",
                    "Völundr is tending the forge in the system tray. Right-click the icon to quit.",
                    QSystemTrayIcon.MessageIcon.Information,
                    4000,
                )
            return

        if self._custom_forge_tab.is_busy():
            reply = QMessageBox.question(
                self,
                "Custom Forge Running",
                "Custom Forge is still running. Cancel it and quit Völundr?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._custom_forge_tab.cancel_active()

        self._quitting = True
        self._shutdown_cleanup()
        event.accept()
        # Because `setQuitOnLastWindowClosed(False)` is active for tray support, explicitly
        # exit the Qt event loop whenever the window actually closes so terminals never hang!
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def _shutdown_cleanup(self) -> None:
        self._save_ui_preferences()
        if self._watcher is not None:
            try:
                self._watcher.stop(timeout=5.0)
            except Exception:
                pass
            self._watcher = None
        terminate_active_subprocesses()
        if self._tray is not None:
            self._tray.hide()
            self._tray.deleteLater()
            self._tray = None

    def quit_application(self) -> None:
        if self._custom_forge_tab.is_busy():
            reply = QMessageBox.question(
                self,
                "Custom Forge Running",
                "Custom Forge is still running. Cancel it and quit Völundr?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._custom_forge_tab.cancel_active()

        self._quitting = True
        self._shutdown_cleanup()
        self.hide()
        app = QApplication.instance()
        if app is not None:
            app.quit()


def _set_windows_app_user_model_id() -> None:
    """
    Assign a dedicated Windows AppUserModelID BEFORE `QApplication` initializes so Windows
    displays the Völundr shield icon on the taskbar instead of grouping under Python's icon.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("YoungLordAce.Volundr.GUI.1")
    except Exception:
        pass


def _bootstrap_missing_config_via_wizard(config_path: Path) -> PipelineConfig | None:
    """Launch the full graphical Setup Wizard if a new user opens the GUI without `config.toml`."""
    example_path = config_path.with_name("config.example.toml")
    if not example_path.is_file():
        QMessageBox.critical(
            None,
            "Völundr — Missing Configuration",
            f"Configuration file not found:\n{config_path}\n\n"
            "Run `python setup_volundr.py` or copy `config.example.toml` to `config.toml`.",
        )
        return None

    dlg = SetupWizardDialog(config_path, is_first_run=True)
    if dlg.exec() != SetupWizardDialog.DialogCode.Accepted or not config_path.is_file():
        return None

    settings = QSettings("Volundr", "VolundrGUI")
    settings.setValue("ui/setup_wizard_seen", True)
    settings.sync()
    return load_config(config_path)


def run_gui_app(
    config_path: Path,
    *,
    start_minimized: bool = False,
    auto_watch: bool | None = None,
) -> int:
    """Create the `QApplication`, load config, and start the Qt event loop."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    _set_windows_app_user_model_id()

    app = QApplication.instance()
    if app is None:
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
        app = QApplication(sys.argv[:1])
    app.setApplicationName("Völundr")
    app.setApplicationVersion(__version__)
    if sys.platform.startswith("linux"):
        app.setDesktopFileName("volundr")
    app.setWindowIcon(build_app_icon(watching=None))
    app.setQuitOnLastWindowClosed(False)
    app.setStyleSheet(DARK_STYLESHEET)

    try:
        config = load_config(config_path)
    except MissingConfigError:
        config = _bootstrap_missing_config_via_wizard(config_path)
        if config is None:
            return 2
    except ConfigError as exc:
        QMessageBox.critical(None, "Völundr — Configuration Error", str(exc))
        return 2

    window = VolundrMainWindow(config, auto_watch=auto_watch)

    # Allow Ctrl+C in a launching terminal to exit the Qt event loop cleanly on Windows & Linux
    def _handle_sigint(_signum: int, _frame) -> None:
        QTimer.singleShot(0, window.quit_application)

    try:
        signal.signal(signal.SIGINT, _handle_sigint)
    except (ValueError, OSError):
        pass
    sig_timer = QTimer()
    sig_timer.setInterval(250)
    sig_timer.timeout.connect(lambda: None)
    sig_timer.start()

    if start_minimized and QSystemTrayIcon.isSystemTrayAvailable():
        window.hide()
    else:
        window.show()
        QTimer.singleShot(150, window.maybe_show_first_run_wizard)

    try:
        return int(app.exec())
    finally:
        sig_timer.stop()
