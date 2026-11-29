"""Dedicated PySide6 Multi-System Mod Sync tab for Völundr (Switch & 3DS)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import threading

from PySide6.QtCore import QObject, QSettings, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.mod_sync import (
    SYSTEM_DISPLAY_NAMES,
    MatchedModPack,
    ModRepoPreset,
    ModSyncError,
    ModSyncResult,
    default_mods_dir,
    fetch_repo_tree,
    match_repo_mods,
    parse_github_repo_spec,
    presets_for_system,
    scan_owned_games,
    sync_selected_mods,
)
from src.models import PipelineConfig


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _fmt_bytes(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes / (1024 * 1024):.2f} MiB"


def _read_bool_setting(settings: QSettings, key: str, default: bool) -> bool:
    val = settings.value(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(val, (int, float)):
        return bool(val)
    return default


class _ModSyncSignals(QObject):
    scan_done = Signal(int, list, object, bool)  # (owned_count, list[MatchedModPack], ModRepoPreset, used_cache)
    scan_failed = Signal(str)
    log_line = Signal(str)
    sync_progress = Signal(int, int)             # (done, total)
    sync_done = Signal(object)                   # ModSyncResult
    sync_failed = Signal(str)


class ModSyncTab(QWidget):
    """Multi-system community Mod Sync tab (Switch & 3DS) with Eden/Azahar extraction."""

    log_event = Signal(str)

    def __init__(
        self,
        config: PipelineConfig,
        *,
        settings: QSettings | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._settings = settings or QSettings("Volundr", "VolundrGUI")
        self._busy = False
        self._custom_dest_edited = False
        self._matches: list[MatchedModPack] = []
        self._active_preset: ModRepoPreset | None = None

        self._signals = _ModSyncSignals(self)
        self._signals.scan_done.connect(self._on_scan_done)
        self._signals.scan_failed.connect(self._on_scan_failed)
        self._signals.log_line.connect(self._append_log)
        self._signals.sync_progress.connect(self._on_sync_progress)
        self._signals.sync_done.connect(self._on_sync_done)
        self._signals.sync_failed.connect(self._on_sync_failed)

        self._build_ui()
        self._populate_presets_for_current_system()
        self._load_destination_for_current_system()

    def set_config(self, config: PipelineConfig) -> None:
        """Refresh active `PipelineConfig` (e.g. after Settings save)."""
        self.config = config
        self._load_destination_for_current_system()

    # --------------------------------------------------------------------------
    # UI Construction
    # --------------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(7)

        # 1. System & Repository Source Group
        src_group = QGroupBox("System && Mod Repository")
        src_group.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        src_form = QFormLayout(src_group)
        src_form.setContentsMargins(10, 10, 10, 10)
        src_form.setSpacing(8)

        sys_row = QHBoxLayout()
        sys_row.setSpacing(10)
        self._combo_system = QComboBox()
        for sys_id, label in SYSTEM_DISPLAY_NAMES.items():
            self._combo_system.addItem(label, sys_id)
        self._combo_system.currentIndexChanged.connect(self._on_system_changed)
        sys_row.addWidget(self._combo_system)

        self._combo_preset = QComboBox()
        self._combo_preset.currentIndexChanged.connect(self._on_preset_changed)
        sys_row.addWidget(self._combo_preset, stretch=1)
        src_form.addRow("System / Preset:", sys_row)

        repo_row = QHBoxLayout()
        repo_row.setSpacing(8)
        self._edit_repo = QLineEdit()
        self._edit_repo.setPlaceholderText("owner/repo or https://github.com/owner/repo")
        repo_row.addWidget(self._edit_repo, stretch=1)

        self._btn_scan = QPushButton("Scan Library && Check Repo")
        self._btn_scan.setObjectName("PrimaryBtn")
        self._btn_scan.clicked.connect(self.start_scan)
        repo_row.addWidget(self._btn_scan)
        src_form.addRow("GitHub Repo:", repo_row)
        layout.addWidget(src_group)

        # 2. Summary & Quick Selection Bar
        self._lbl_summary = QLabel(
            "Click <b>Scan Library &amp; Check Repo</b> — Völundr will match only the games you own "
            "by Title ID without downloading unrelated mods."
        )
        self._lbl_summary.setObjectName("InfoStrip")
        self._lbl_summary.setWordWrap(True)
        layout.addWidget(self._lbl_summary)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(8)
        self._edit_filter = QLineEdit()
        self._edit_filter.setPlaceholderText("Filter matched games by title or Title ID...")
        self._edit_filter.textChanged.connect(self._apply_table_filter)
        filter_row.addWidget(self._edit_filter, stretch=1)

        self._btn_sel_pending = QPushButton("Select New / Updates")
        self._btn_sel_pending.setObjectName("CompactBtn")
        self._btn_sel_pending.clicked.connect(self._select_new_and_updates)
        filter_row.addWidget(self._btn_sel_pending)

        self._btn_sel_all = QPushButton("Select All")
        self._btn_sel_all.setObjectName("CompactBtn")
        self._btn_sel_all.clicked.connect(lambda: self._set_all_checked(True))
        filter_row.addWidget(self._btn_sel_all)

        self._btn_sel_none = QPushButton("Deselect All")
        self._btn_sel_none.setObjectName("CompactBtn")
        self._btn_sel_none.clicked.connect(lambda: self._set_all_checked(False))
        filter_row.addWidget(self._btn_sel_none)
        layout.addLayout(filter_row)

        # 3. Matched Mods Table
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(
            ["Sync", "Owned Game", "Title ID", "Repo Mod Pack", "Size", "Status"]
        )
        self._table.setAlternatingRowColors(True)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.verticalHeader().setVisible(False)
        hdr = self._table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self._table.setMinimumHeight(145)
        layout.addWidget(self._table, stretch=2)

        # 4. Destination & Extraction Options
        dest_group = QGroupBox("Destination && Extraction Options")
        dest_group.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        dest_form = QFormLayout(dest_group)
        dest_form.setContentsMargins(10, 10, 10, 10)
        dest_form.setSpacing(8)

        dest_row = QHBoxLayout()
        dest_row.setSpacing(8)
        self._edit_dest = QLineEdit()
        self._edit_dest.setToolTip(
            "Defaults to <library_root>/<system>/_mods; custom folders are remembered per system"
        )
        self._edit_dest.textEdited.connect(self._on_dest_edited)
        dest_row.addWidget(self._edit_dest, stretch=1)

        self._btn_browse_dest = QPushButton("Browse...")
        self._btn_browse_dest.clicked.connect(self._browse_dest)
        dest_row.addWidget(self._btn_browse_dest)

        self._btn_open_dest = QPushButton("Open")
        self._btn_open_dest.setToolTip("Open the current Sync Folder in Explorer / Files")
        self._btn_open_dest.clicked.connect(self._open_dest_folder)
        dest_row.addWidget(self._btn_open_dest)

        self._btn_reset_dest = QPushButton("Reset")
        self._btn_reset_dest.setToolTip("Reset Sync Folder back to default (<library_root>/<system>/_mods)")
        self._btn_reset_dest.clicked.connect(self._reset_default_destination)
        dest_row.addWidget(self._btn_reset_dest)
        dest_form.addRow("Sync Folder:", dest_row)

        opt_row = QHBoxLayout()
        opt_row.setSpacing(14)
        self._combo_layout = QComboBox()
        self._combo_layout.addItem("Readable: <Game> [<TitleID>]/<Mod>/  (Eden Android)", "readable")
        self._combo_layout.addItem("Direct: <TitleID>/<Mod>/  (Desktop load/ folder)", "titleid")
        saved_layout = str(self._settings.value("mod_sync/layout", "readable") or "readable")
        idx = self._combo_layout.findData(saved_layout)
        if idx >= 0:
            self._combo_layout.setCurrentIndex(idx)
        self._combo_layout.currentIndexChanged.connect(self._save_preferences)
        opt_row.addWidget(self._combo_layout, stretch=1)

        self._chk_skip_ultrawide = QCheckBox("Skip non-16:9 / ultrawide mods (21:9, 32:9, 16:10)")
        self._chk_skip_ultrawide.setToolTip(
            "Skip ultrawide and non-16:9 subfolders (21:9, 32:9, 20:9, 16:10, 2580x1080, 3440x1440, etc.) "
            "while keeping 16:9 resolution, FPS, and graphics mods"
        )
        self._chk_skip_ultrawide.setChecked(
            _read_bool_setting(self._settings, "mod_sync/skip_ultrawide", False)
        )
        self._chk_skip_ultrawide.toggled.connect(self._save_preferences)
        opt_row.addWidget(self._chk_skip_ultrawide)
        dest_form.addRow("Folder Layout:", opt_row)
        layout.addWidget(dest_group)

        # 5. Action Bar + Event Log
        act_row = QHBoxLayout()
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setVisible(False)
        act_row.addWidget(self._progress, stretch=1)

        self._lbl_status = QLabel("")
        self._lbl_status.setStyleSheet("color: #8b95ad;")
        act_row.addWidget(self._lbl_status)
        act_row.addStretch(1)

        self._btn_sync = QPushButton("Sync Selected Mods")
        self._btn_sync.setObjectName("PrimaryBtn")
        self._btn_sync.setEnabled(False)
        self._btn_sync.clicked.connect(self.start_sync)
        act_row.addWidget(self._btn_sync)
        layout.addLayout(act_row)

        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(1000)
        self._log_view.setMaximumHeight(92)
        self._log_view.setPlaceholderText(
            "Synced mods are extracted atomically into _mods/ (leaving any local handheld Mods folder untouched)."
        )
        layout.addWidget(self._log_view)

    # --------------------------------------------------------------------------
    # Controls & Preferences
    # --------------------------------------------------------------------------
    def _current_system(self) -> str:
        return str(self._combo_system.currentData() or "switch")

    def _current_layout(self) -> str:
        return str(self._combo_layout.currentData() or "readable")

    def _save_preferences(self) -> None:
        self._settings.setValue("mod_sync/layout", self._current_layout())
        self._settings.setValue("mod_sync/skip_ultrawide", self._chk_skip_ultrawide.isChecked())
        self._settings.sync()

    def _populate_presets_for_current_system(self) -> None:
        sys_id = self._current_system()
        self._combo_preset.blockSignals(True)
        self._combo_preset.clear()
        for preset in presets_for_system(sys_id):
            self._combo_preset.addItem(preset.label, preset.slug)
        self._combo_preset.addItem("Custom GitHub Repository...", "")
        self._combo_preset.blockSignals(False)
        self._on_preset_changed()
        self._chk_skip_ultrawide.setEnabled(sys_id == "switch" and not self._busy)

    def _on_system_changed(self) -> None:
        self._populate_presets_for_current_system()
        self._load_destination_for_current_system()
        self._matches = []
        self._table.setRowCount(0)
        self._btn_sync.setEnabled(False)

    def _on_preset_changed(self) -> None:
        slug = str(self._combo_preset.currentData() or "")
        if slug:
            self._edit_repo.setText(slug)

    def _dest_setting_key(self, sys_id: str | None = None) -> str:
        return f"mod_sync/dest_dir/{sys_id or self._current_system()}"

    def _is_using_default_dest(self) -> bool:
        current = self._edit_dest.text().strip()
        default = str(default_mods_dir(self.config, self._current_system()))
        if not current:
            return True
        return Path(current) == Path(default)

    def _sync_reset_button_state(self) -> None:
        self._btn_reset_dest.setEnabled(not self._busy and not self._is_using_default_dest())

    def _load_destination_for_current_system(self) -> None:
        saved = str(self._settings.value(self._dest_setting_key(), "") or "").strip()
        if saved:
            self._custom_dest_edited = True
            self._edit_dest.setText(saved)
        else:
            self._custom_dest_edited = False
            self._edit_dest.setText(str(default_mods_dir(self.config, self._current_system())))
        self._sync_reset_button_state()

    def _on_dest_edited(self, text: str) -> None:
        cleaned = text.strip()
        key = self._dest_setting_key()
        if not cleaned or self._is_using_default_dest():
            self._custom_dest_edited = False
            self._settings.remove(key)
        else:
            self._custom_dest_edited = True
            self._settings.setValue(key, cleaned)
        self._settings.sync()
        self._sync_reset_button_state()

    def _reset_default_destination(self) -> None:
        self._settings.remove(self._dest_setting_key())
        self._settings.sync()
        self._custom_dest_edited = False
        self._edit_dest.setText(str(default_mods_dir(self.config, self._current_system())))
        self._sync_reset_button_state()

    def _browse_dest(self) -> None:
        start = self._edit_dest.text().strip() or str(self.config.paths.library_root)
        chosen = QFileDialog.getExistingDirectory(self, "Select Mod Sync Destination Folder", start)
        if chosen:
            self._edit_dest.setText(chosen)
            self._on_dest_edited(chosen)

    def _open_dest_folder(self) -> None:
        dest = Path(self._edit_dest.text().strip() or str(default_mods_dir(self.config, self._current_system())))
        dest.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(dest)))

    def _set_busy(self, busy: bool, *, indeterminate: bool = True) -> None:
        self._busy = busy
        self._combo_system.setEnabled(not busy)
        self._combo_preset.setEnabled(not busy)
        self._edit_repo.setEnabled(not busy)
        self._btn_scan.setEnabled(not busy)
        self._edit_dest.setEnabled(not busy)
        self._btn_browse_dest.setEnabled(not busy)
        self._btn_open_dest.setEnabled(not busy)
        self._sync_reset_button_state()
        self._combo_layout.setEnabled(not busy)
        self._chk_skip_ultrawide.setEnabled(not busy and self._current_system() == "switch")
        self._btn_sync.setEnabled(not busy and bool(self._matches))
        if busy:
            self._progress.setRange(0, 0 if indeterminate else 100)
            self._progress.setVisible(True)
        else:
            self._progress.setVisible(False)

    def _append_log(self, msg: str) -> None:
        self._log_view.appendPlainText(f"[{_now_hms()}] {msg}")
        cursor = self._log_view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self._log_view.setTextCursor(cursor)

    # --------------------------------------------------------------------------
    # Table Population & Filtering
    # --------------------------------------------------------------------------
    def _populate_table(self, matches: list[MatchedModPack]) -> None:
        self._table.setRowCount(0)
        for idx, m in enumerate(matches):
            self._table.insertRow(idx)

            chk_item = QTableWidgetItem()
            chk_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk_item.setCheckState(
                Qt.CheckState.Checked if m.status in ("new", "update") else Qt.CheckState.Unchecked
            )
            chk_item.setData(Qt.ItemDataRole.UserRole, idx)
            self._table.setItem(idx, 0, chk_item)

            self._table.setItem(idx, 1, QTableWidgetItem(m.owned_game.display_name))
            tid_item = QTableWidgetItem(m.owned_game.title_id)
            tid_item.setForeground(QColor("#9aa5be"))
            self._table.setItem(idx, 2, tid_item)

            self._table.setItem(idx, 3, QTableWidgetItem(m.pack_summary))
            size_item = QTableWidgetItem(_fmt_bytes(m.total_bytes))
            size_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self._table.setItem(idx, 4, size_item)

            if m.status == "up_to_date":
                st_item = QTableWidgetItem("Up to Date ✓")
                st_item.setForeground(QColor("#4ade80"))
            elif m.status == "update":
                st_item = QTableWidgetItem("Update Available")
                st_item.setForeground(QColor("#fbbf24"))
            else:
                st_item = QTableWidgetItem("New")
                st_item.setForeground(QColor("#60a5fa"))
            self._table.setItem(idx, 5, st_item)

        self._apply_table_filter()

    def _apply_table_filter(self) -> None:
        needle = self._edit_filter.text().strip().lower()
        for row in range(self._table.rowCount()):
            if not needle:
                self._table.setRowHidden(row, False)
                continue
            title = (self._table.item(row, 1).text() if self._table.item(row, 1) else "").lower()
            tid = (self._table.item(row, 2).text() if self._table.item(row, 2) else "").lower()
            pack = (self._table.item(row, 3).text() if self._table.item(row, 3) else "").lower()
            self._table.setRowHidden(row, needle not in title and needle not in tid and needle not in pack)

    def _select_new_and_updates(self) -> None:
        for row in range(self._table.rowCount()):
            if self._table.isRowHidden(row):
                continue
            item = self._table.item(row, 0)
            if item is None:
                continue
            idx = int(item.data(Qt.ItemDataRole.UserRole))
            if 0 <= idx < len(self._matches):
                want = self._matches[idx].status in ("new", "update")
                item.setCheckState(Qt.CheckState.Checked if want else Qt.CheckState.Unchecked)

    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self._table.rowCount()):
            if self._table.isRowHidden(row):
                continue
            item = self._table.item(row, 0)
            if item is not None:
                item.setCheckState(state)

    def _selected_matches(self) -> list[MatchedModPack]:
        selected: list[MatchedModPack] = []
        for row in range(self._table.rowCount()):
            item = self._table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                idx = int(item.data(Qt.ItemDataRole.UserRole))
                if 0 <= idx < len(self._matches):
                    selected.append(self._matches[idx])
        return selected

    # --------------------------------------------------------------------------
    # Background Scan & Sync Workers
    # --------------------------------------------------------------------------
    def start_scan(self) -> None:
        if self._busy:
            return
        sys_id = self._current_system()
        raw_repo = self._edit_repo.text().strip()
        try:
            preset = parse_github_repo_spec(raw_repo, system_id=sys_id)
        except ModSyncError as exc:
            QMessageBox.warning(self, "Invalid Repository", str(exc))
            return

        dest_dir = Path(self._edit_dest.text().strip() or str(default_mods_dir(self.config, sys_id)))
        cfg_snap = self.config
        cache_dir = cfg_snap.paths.project_root / ".cache" / "mod_sync"

        self._set_busy(True, indeterminate=True)
        self._lbl_status.setText("Scanning library & querying GitHub...")
        self._lbl_status.setStyleSheet("color: #7dd3fc;")
        self._append_log(f"Scanning {SYSTEM_DISPLAY_NAMES.get(sys_id, sys_id)} library & indexing `{preset.slug}`...")

        def _worker() -> None:
            try:
                owned = scan_owned_games(sys_id, cfg_snap)
                branch, blobs, used_cache = fetch_repo_tree(preset, cache_dir)
                matches = match_repo_mods(owned, blobs, preset, branch, dest_dir)
                self._signals.scan_done.emit(len(owned), matches, preset, used_cache)
            except Exception as exc:
                self._signals.scan_failed.emit(str(exc))

        threading.Thread(target=_worker, name="volundr-mod-scan", daemon=True).start()

    def _on_scan_done(
        self,
        owned_count: int,
        matches: list[MatchedModPack],
        preset: ModRepoPreset,
        used_cache: bool,
    ) -> None:
        self._matches = matches
        self._active_preset = preset
        self._populate_table(matches)
        self._set_busy(False)

        n_new = sum(1 for m in matches if m.status == "new")
        n_upd = sum(1 for m in matches if m.status == "update")
        n_ok = sum(1 for m in matches if m.status == "up_to_date")
        cache_note = " (cached ETag)" if used_cache else ""

        self._lbl_summary.setText(
            f"<b>{preset.slug}</b>{cache_note} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Owned Games:</b> {owned_count} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Matched:</b> {len(matches)} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<span style='color:#60a5fa;'>New: {n_new}</span> &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<span style='color:#fbbf24;'>Updates: {n_upd}</span> &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<span style='color:#4ade80;'>Up to Date: {n_ok}</span>"
        )
        self._lbl_status.setText(f"Found {len(matches)} match(es)")
        self._lbl_status.setStyleSheet("color: #4ade80; font-weight: 600;")
        self._append_log(
            f"Matched {len(matches)} of {owned_count} owned game(s) in `{preset.slug}` "
            f"({n_new} new, {n_upd} updates, {n_ok} up to date)."
        )

    def _on_scan_failed(self, err: str) -> None:
        self._set_busy(False)
        self._lbl_status.setText("Scan failed")
        self._lbl_status.setStyleSheet("color: #f87171; font-weight: 600;")
        self._append_log(f"✖ Scan failed: {err}")
        QMessageBox.warning(self, "Mod Scan Failed", err)

    def start_sync(self) -> None:
        if self._busy or self._active_preset is None:
            return
        selected = self._selected_matches()
        if not selected:
            QMessageBox.information(self, "No Mods Selected", "Check at least one game in the table to sync.")
            return

        dest_dir = Path(self._edit_dest.text().strip() or str(default_mods_dir(self.config, self._current_system())))
        layout = self._current_layout()
        skip_uw = self._chk_skip_ultrawide.isChecked() and self._current_system() == "switch"
        preset = self._active_preset
        cfg_snap = self.config

        self._set_busy(True, indeterminate=False)
        self._progress.setRange(0, len(selected))
        self._progress.setValue(0)
        self._lbl_status.setText(f"Syncing 0/{len(selected)}...")
        self._lbl_status.setStyleSheet("color: #7dd3fc;")
        self._append_log(f"Syncing {len(selected)} game mod pack(s) -> `{dest_dir}` (layout={layout})...")

        def _worker() -> None:
            try:
                res = sync_selected_mods(
                    selected,
                    preset,
                    dest_dir,
                    cfg_snap,
                    layout=layout,
                    skip_ultrawide=skip_uw,
                    on_log=lambda line: self._signals.log_line.emit(line),
                    on_progress=lambda done, total: self._signals.sync_progress.emit(done, total),
                )
                self._signals.sync_done.emit(res)
            except Exception as exc:
                self._signals.sync_failed.emit(str(exc))

        threading.Thread(target=_worker, name="volundr-mod-sync", daemon=True).start()

    def _on_sync_progress(self, done: int, total: int) -> None:
        self._progress.setRange(0, max(total, 1))
        self._progress.setValue(done)
        self._lbl_status.setText(f"Syncing {done}/{total}...")

    def _on_sync_done(self, res: ModSyncResult) -> None:
        self._set_busy(False)
        summary = (
            f"Synced {len(res.synced_games)} game(s)"
            + (f", skipped {len(res.skipped_games)}" if res.skipped_games else "")
            + (f", {len(res.failed_games)} failed" if res.failed_games else "")
        )
        self._lbl_status.setText(f"Done ✓ ({summary})")
        self._lbl_status.setStyleSheet(
            "color: #fbbf24; font-weight: 600;" if res.failed_games else "color: #4ade80; font-weight: 600;"
        )
        self._append_log(f"✔ Mod Sync complete: {summary} -> `{res.destination_dir}`")
        self.log_event.emit(f"Mod Sync: {summary} -> {res.destination_dir}")

        # Refresh statuses in-place from updated manifest without another network call
        if self._active_preset is not None and self._matches:
            owned = [m.owned_game for m in self._matches]
            all_blobs = [b for m in self._matches for b in m.blobs]
            refreshed = match_repo_mods(
                owned,
                all_blobs,
                self._active_preset,
                self._matches[0].branch,
                res.destination_dir,
            )
            self._matches = refreshed
            self._populate_table(refreshed)

    def _on_sync_failed(self, err: str) -> None:
        self._set_busy(False)
        self._lbl_status.setText("Sync failed")
        self._lbl_status.setStyleSheet("color: #f87171; font-weight: 600;")
        self._append_log(f"✖ Mod Sync error: {err}")
        QMessageBox.warning(self, "Mod Sync Failed", err)
