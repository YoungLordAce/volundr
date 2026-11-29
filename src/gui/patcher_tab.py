"""Dedicated PySide6 ROM Patcher tab for Völundr (IPS, BPS, UPS, PPF, xdelta3)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
import threading

from PySide6.QtCore import QObject, QSettings, Signal
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from src.archive_handler import is_archive
from src.models import PipelineConfig
from src.patcher import (
    PatchChecksumError,
    PatchError,
    PatchInspection,
    PatchResult,
    inspect_patch_file,
    list_archive_patch_entries,
    patch_and_route,
    suggest_patched_output_name,
    verify_rom_against_patch,
)


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


_TRAILING_PATCHED_RE = re.compile(r"\s*\(patched\)\s*$", re.IGNORECASE)


def _read_bool_setting(settings: QSettings, key: str, default: bool) -> bool:
    val = settings.value(key, default)
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(val, (int, float)):
        return bool(val)
    return default


class _FileDropLineEdit(QLineEdit):
    """QLineEdit accepting drag-and-drop of a single local file from Explorer/Files."""

    file_dropped = Signal(str)

    def __init__(self, placeholder: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setPlaceholderText(placeholder)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802 (Qt override)
        if event.mimeData().hasUrls():
            urls = event.mimeData().urls()
            if urls and urls[0].isLocalFile():
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802 (Qt override)
        urls = event.mimeData().urls()
        if urls and urls[0].isLocalFile():
            local_path = urls[0].toLocalFile()
            self.setText(local_path)
            self.file_dropped.emit(local_path)
            event.acceptProposedAction()


class _PatcherSignals(QObject):
    inspection_ready = Signal(int, object, list, object, str)
    # (seq, PatchInspection | None, inner_entries: list[str], crc_ok: bool | None, status_html: str)
    log_line = Signal(str)
    patch_done = Signal(object)   # PatchResult
    patch_failed = Signal(str, bool)  # (error_message, is_checksum_error)


class PatcherTab(QWidget):
    """Non-destructive ROM Patcher tab with live CRC32 verification and Forge-to-Library routing."""

    outcome_received = Signal(object)  # RoutingOutcome emitted when forged into library
    log_event = Signal(str)            # Optional summary line for Forge & Activity log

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
        self._inspect_seq = 0
        self._user_edited_name = False

        self._signals = _PatcherSignals(self)
        self._signals.inspection_ready.connect(self._on_inspection_ready)
        self._signals.log_line.connect(self._append_log)
        self._signals.patch_done.connect(self._on_patch_done)
        self._signals.patch_failed.connect(self._on_patch_failed)

        self._build_ui()
        self._sync_destination_controls()

    def set_config(self, config: PipelineConfig) -> None:
        """Refresh active `PipelineConfig` (e.g. after Settings save or Setup Wizard)."""
        self.config = config
        self._schedule_inspection()

    # --------------------------------------------------------------------------
    # UI Construction
    # --------------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        # 1. Input Files Group
        src_group = QGroupBox("Select Base ROM && Patch File (Drag && Drop Supported)")
        src_form = QFormLayout(src_group)
        src_form.setSpacing(9)

        rom_row = QHBoxLayout()
        self._edit_rom = _FileDropLineEdit(
            "Drop or browse a base ROM (.nes/.sfc/.gba/.nds/.iso/.bin, .zip/.7z/.rar, or library .chd/.rvz)"
        )
        self._edit_rom.textChanged.connect(self._on_inputs_changed)
        btn_rom = QPushButton("Browse...")
        btn_rom.clicked.connect(self._browse_rom)
        rom_row.addWidget(self._edit_rom, stretch=1)
        rom_row.addWidget(btn_rom)
        src_form.addRow("Base ROM:", rom_row)

        patch_row = QHBoxLayout()
        self._edit_patch = _FileDropLineEdit(
            "Drop or browse a patch (.ips, .bps, .ups, .ppf, .xdelta, .vcdiff, or .zip/.7z/.rar)"
        )
        self._edit_patch.textChanged.connect(self._on_inputs_changed)
        btn_patch = QPushButton("Browse...")
        btn_patch.clicked.connect(self._browse_patch)
        patch_row.addWidget(self._edit_patch, stretch=1)
        patch_row.addWidget(btn_patch)
        src_form.addRow("Patch File:", patch_row)

        # Inner archive patch selector (visible only when a patch archive contains 2+ patches)
        self._lbl_inner_patch = QLabel("Patch in Archive:")
        self._combo_inner_patch = QComboBox()
        self._combo_inner_patch.currentIndexChanged.connect(self._on_inner_patch_changed)
        src_form.addRow(self._lbl_inner_patch, self._combo_inner_patch)
        self._lbl_inner_patch.setVisible(False)
        self._combo_inner_patch.setVisible(False)

        layout.addWidget(src_group)

        # Live Patch & Checksum Inspector strip
        self._lbl_inspect = QLabel(
            "Select a Base ROM and Patch file above — Völundr will detect the patch format "
            "(IPS, BPS, UPS, PPF, or xdelta3) and verify CRC32 checksums automatically."
        )
        self._lbl_inspect.setObjectName("InfoStrip")
        self._lbl_inspect.setWordWrap(True)
        layout.addWidget(self._lbl_inspect)

        # 2. Output & Forging Destination Group
        out_group = QGroupBox("Output && Destination")
        out_form = QFormLayout(out_group)
        out_form.setSpacing(8)

        name_row = QHBoxLayout()
        name_row.setSpacing(10)
        self._edit_output_name = QLineEdit()
        self._edit_output_name.setPlaceholderText("Auto-filled from base ROM name (editable)")
        self._edit_output_name.textEdited.connect(self._on_output_name_edited)
        name_row.addWidget(self._edit_output_name, stretch=1)

        self._chk_append_patched = QCheckBox('Append "(Patched)"')
        self._chk_append_patched.setToolTip(
            'Append " (Patched)" to keep the patched copy separate from the original; '
            'leave unchecked to replace atomically in-place without rescraping'
        )
        self._chk_append_patched.setChecked(
            _read_bool_setting(self._settings, "patcher/append_patched_tag", False)
        )
        self._chk_append_patched.toggled.connect(self._on_append_patched_toggled)
        name_row.addWidget(self._chk_append_patched)
        out_form.addRow("Output Name:", name_row)

        dest_box = QVBoxLayout()
        dest_box.setSpacing(6)
        self._radio_forge = QRadioButton("Forge && Route to Library (convert to optimal format && sort automatically)")
        self._radio_forge.setChecked(True)
        self._radio_forge.toggled.connect(self._sync_destination_controls)
        dest_box.addWidget(self._radio_forge)

        save_row = QHBoxLayout()
        self._radio_save = QRadioButton("Save Patched ROM to Folder:")
        self._radio_save.toggled.connect(self._sync_destination_controls)
        self._edit_output_dir = QLineEdit()
        self._edit_output_dir.setPlaceholderText("Select destination folder...")
        self._btn_browse_out = QPushButton("Browse...")
        self._btn_browse_out.clicked.connect(self._browse_output_dir)
        save_row.addWidget(self._radio_save)
        save_row.addWidget(self._edit_output_dir, stretch=1)
        save_row.addWidget(self._btn_browse_out)
        dest_box.addLayout(save_row)

        out_form.addRow("Destination:", dest_box)

        self._chk_ignore_crc = QCheckBox("Ignore source/target checksum mismatch (force apply)")
        out_form.addRow("", self._chk_ignore_crc)
        layout.addWidget(out_group)

        # 3. Action bar & progress
        act_row = QHBoxLayout()
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 100)
        self._progress_bar.setValue(0)
        self._progress_bar.setVisible(False)
        act_row.addWidget(self._progress_bar, stretch=1)

        self._lbl_action_status = QLabel("")
        self._lbl_action_status.setStyleSheet("color: #8b95ad;")
        act_row.addWidget(self._lbl_action_status)
        act_row.addStretch(1)

        self._btn_clear = QPushButton("Clear")
        self._btn_clear.clicked.connect(self._clear_form)
        act_row.addWidget(self._btn_clear)

        self._btn_apply = QPushButton("Forge Patched ROM")
        self._btn_apply.setObjectName("PrimaryBtn")
        self._btn_apply.clicked.connect(self.start_patching)
        act_row.addWidget(self._btn_apply)
        layout.addLayout(act_row)

        # 4. Patcher Event Log
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(1000)
        self._log_view.setPlaceholderText(
            "Select a Base ROM and a Patch file (or drag & drop them above) to begin."
        )
        layout.addWidget(self._log_view, stretch=1)

    # --------------------------------------------------------------------------
    # File Browsing & Form Sync
    # --------------------------------------------------------------------------
    def _browse_rom(self) -> None:
        start = (
            str(self.config.paths.library_root)
            if self.config.paths.library_root.is_dir()
            else str(self.config.paths.watch_dir)
        )
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select Base ROM (Raw, Archive, .chd, or .rvz)",
            start,
            "All Supported ROMs (*.zip *.7z *.rar *.chd *.rvz *.iso *.bin *.cue *.nes *.sfc *.smc *.gba *.gb *.gbc *.nds *.n64 *.z64 *.v64 *.3ds *.cci *.md *.gen *.sms *.gg *.pce *.cso *.gcm *.wbfs);;All Files (*)",
        )
        if chosen:
            self._edit_rom.setText(chosen)

    def _browse_patch(self) -> None:
        start = str(self.config.paths.watch_dir) if self.config.paths.watch_dir.is_dir() else str(Path.home())
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select Patch File or Patch Archive",
            start,
            "ROM Patches & Archives (*.ips *.bps *.ups *.ppf *.xdelta *.xdelta3 *.vcdiff *.zip *.7z *.rar);;All Files (*)",
        )
        if chosen:
            self._edit_patch.setText(chosen)

    def _browse_output_dir(self) -> None:
        start = self._edit_output_dir.text().strip() or str(self.config.paths.project_root)
        chosen = QFileDialog.getExistingDirectory(self, "Select Output Folder for Patched ROM", start)
        if chosen:
            self._edit_output_dir.setText(chosen)

    def _sync_destination_controls(self) -> None:
        save_mode = self._radio_save.isChecked()
        self._edit_output_dir.setEnabled(save_mode and not self._busy)
        self._btn_browse_out.setEnabled(save_mode and not self._busy)
        self._btn_apply.setText("Save Patched ROM" if save_mode else "Forge Patched ROM")

    def _on_output_name_edited(self, text: str) -> None:
        self._user_edited_name = bool(text.strip())

    def _on_append_patched_toggled(self, checked: bool) -> None:
        self._settings.setValue("patcher/append_patched_tag", checked)
        self._settings.sync()
        if not self._user_edited_name:
            self._refresh_suggested_name()
            return
        current = self._edit_output_name.text().strip()
        if not current:
            return
        if checked:
            if not _TRAILING_PATCHED_RE.search(current):
                self._edit_output_name.setText(f"{current} (Patched)")
        else:
            stripped = _TRAILING_PATCHED_RE.sub("", current).strip()
            if stripped:
                self._edit_output_name.setText(stripped)

    def _on_inputs_changed(self) -> None:
        self._refresh_suggested_name()
        self._schedule_inspection()

    def _on_inner_patch_changed(self) -> None:
        self._refresh_suggested_name()

    def _selected_inner_patch(self) -> str | None:
        if not self._combo_inner_patch.isVisible() or self._combo_inner_patch.count() == 0:
            return None
        val = self._combo_inner_patch.currentData()
        return str(val) if val else None

    def _refresh_suggested_name(self) -> None:
        if self._user_edited_name:
            return
        rom_txt = self._edit_rom.text().strip()
        if not rom_txt:
            self._edit_output_name.clear()
            return
        suggested = suggest_patched_output_name(
            Path(rom_txt),
            append_patched_tag=self._chk_append_patched.isChecked(),
        )
        self._edit_output_name.setText(suggested)

    def _clear_form(self) -> None:
        if self._busy:
            return
        self._user_edited_name = False
        self._edit_rom.clear()
        self._edit_patch.clear()
        self._edit_output_name.clear()
        self._combo_inner_patch.clear()
        self._lbl_inner_patch.setVisible(False)
        self._combo_inner_patch.setVisible(False)
        self._chk_ignore_crc.setChecked(False)
        self._lbl_action_status.setText("")
        self._lbl_inspect.setText(
            "Select a Base ROM and Patch file above — Völundr will detect the patch format "
            "(IPS, BPS, UPS, PPF, or xdelta3) and verify CRC32 checksums automatically."
        )
        self._log_view.clear()

    # --------------------------------------------------------------------------
    # Live Background Patch & CRC32 Inspection
    # --------------------------------------------------------------------------
    def _schedule_inspection(self) -> None:
        patch_txt = self._edit_patch.text().strip()
        rom_txt = self._edit_rom.text().strip()
        self._inspect_seq += 1
        seq = self._inspect_seq

        if not patch_txt:
            self._lbl_inner_patch.setVisible(False)
            self._combo_inner_patch.setVisible(False)
            self._lbl_inspect.setText(
                "Select a Base ROM and Patch file above — Völundr will detect the patch format "
                "(IPS, BPS, UPS, PPF, or xdelta3) and verify CRC32 checksums automatically."
            )
            return

        patch_path = Path(patch_txt)
        rom_path = Path(rom_txt) if rom_txt else None
        if not patch_path.is_file():
            self._lbl_inspect.setText("<span style='color:#fbbf24;'>Patch file path does not exist yet.</span>")
            return

        cfg_snap = self.config
        self._lbl_inspect.setText("Inspecting patch & verifying checksum...")

        def _worker() -> None:
            inner_entries: list[str] = []
            info: PatchInspection | None = None
            crc_ok: bool | None = None
            try:
                if is_archive(patch_path):
                    inner_entries = list_archive_patch_entries(patch_path, cfg_snap)
                    if not inner_entries:
                        html = f"<span style='color:#f87171;'>No supported patch files (.ips/.bps/.ups/.ppf/.xdelta) found inside {patch_path.name}.</span>"
                    elif len(inner_entries) == 1:
                        html = f"<b>Patch Archive:</b> {patch_path.name} → <b>{Path(inner_entries[0]).name}</b> (will extract &amp; verify in staging)"
                    else:
                        html = f"<b>Multi-Patch Archive:</b> Found {len(inner_entries)} patches inside {patch_path.name} — choose which variant to apply above."
                else:
                    info = inspect_patch_file(patch_path)
                    parts = [f"<b>Format:</b> {info.format.value}"]
                    if info.target_size is not None:
                        parts.append(f"<b>Target Size:</b> {info.target_size / 1048576:.2f} MiB")
                    if info.description:
                        parts.append(f"<b>Info:</b> {info.description[:120]}")

                    if info.requires_xdelta3 and cfg_snap.binaries.xdelta3 is None:
                        parts.append(
                            "<span style='color:#fbbf24;'>⚠ xdelta3 not installed — open Settings → Run Setup Wizard... to install it</span>"
                        )
                    elif rom_path is not None and rom_path.is_file():
                        crc_ok, crc_msg = verify_rom_against_patch(rom_path, info)
                        if crc_ok is True:
                            parts.append(f"<span style='color:#4ade80;'>{crc_msg}</span>")
                        elif crc_ok is False:
                            parts.append(f"<span style='color:#fbbf24;'>⚠ {crc_msg}</span>")
                        else:
                            parts.append(f"<span style='color:#9aa5be;'>{crc_msg}</span>")
                    html = " &nbsp;&nbsp;|&nbsp;&nbsp; ".join(parts)
            except Exception as exc:
                html = f"<span style='color:#f87171;'>Could not inspect patch: {exc}</span>"

            self._signals.inspection_ready.emit(seq, info, inner_entries, crc_ok, html)

        threading.Thread(target=_worker, name="volundr-patch-inspect", daemon=True).start()

    def _on_inspection_ready(
        self,
        seq: int,
        _info: PatchInspection | None,
        inner_entries: list[str],
        _crc_ok: bool | None,
        status_html: str,
    ) -> None:
        if seq != self._inspect_seq:
            return  # Stale result from an earlier edit
        self._lbl_inspect.setText(status_html)

        if len(inner_entries) > 1:
            self._combo_inner_patch.blockSignals(True)
            self._combo_inner_patch.clear()
            for entry in inner_entries:
                self._combo_inner_patch.addItem(entry, entry)
            self._combo_inner_patch.blockSignals(False)
            self._lbl_inner_patch.setVisible(True)
            self._combo_inner_patch.setVisible(True)
            self._refresh_suggested_name()
        else:
            self._lbl_inner_patch.setVisible(False)
            self._combo_inner_patch.setVisible(False)

    # --------------------------------------------------------------------------
    # Apply Patch Execution
    # --------------------------------------------------------------------------
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._edit_rom.setEnabled(not busy)
        self._edit_patch.setEnabled(not busy)
        self._combo_inner_patch.setEnabled(not busy)
        self._edit_output_name.setEnabled(not busy)
        self._chk_append_patched.setEnabled(not busy)
        self._radio_forge.setEnabled(not busy)
        self._radio_save.setEnabled(not busy)
        self._chk_ignore_crc.setEnabled(not busy)
        self._btn_clear.setEnabled(not busy)
        self._btn_apply.setEnabled(not busy)
        self._sync_destination_controls()
        if busy:
            self._progress_bar.setRange(0, 0)
            self._progress_bar.setVisible(True)
        else:
            self._progress_bar.setRange(0, 100)
            self._progress_bar.setValue(100)
            self._progress_bar.setVisible(False)

    def _append_log(self, msg: str) -> None:
        self._log_view.appendPlainText(f"[{_now_hms()}] {msg}")
        cursor = self._log_view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self._log_view.setTextCursor(cursor)

    def start_patching(self) -> None:
        if self._busy:
            return
        rom_txt = self._edit_rom.text().strip()
        patch_txt = self._edit_patch.text().strip()
        if not rom_txt or not Path(rom_txt).is_file():
            QMessageBox.warning(self, "Base ROM Required", "Please select a valid Base ROM file first.")
            return
        if not patch_txt or not Path(patch_txt).is_file():
            QMessageBox.warning(self, "Patch File Required", "Please select a valid Patch file first.")
            return

        route_to_library = self._radio_forge.isChecked()
        out_dir: Path | None = None
        if not route_to_library:
            out_dir_txt = self._edit_output_dir.text().strip()
            if not out_dir_txt:
                QMessageBox.warning(
                    self,
                    "Output Folder Required",
                    "Please choose a destination folder (or switch to Forge & Route to Library).",
                )
                return
            out_dir = Path(out_dir_txt)

        out_name = self._edit_output_name.text().strip() or None
        append_patched = self._chk_append_patched.isChecked()
        inner_entry = self._selected_inner_patch()
        ignore_crc = self._chk_ignore_crc.isChecked()
        cfg_snap = self.config

        self._set_busy(True)
        self._lbl_action_status.setText("Patching ROM...")
        self._lbl_action_status.setStyleSheet("color: #7dd3fc;")
        self._append_log(f"Starting patch job: `{Path(rom_txt).name}` + `{Path(patch_txt).name}`")

        def _worker() -> None:
            try:
                result = patch_and_route(
                    Path(rom_txt),
                    Path(patch_txt),
                    cfg_snap,
                    output_name=out_name,
                    append_patched_tag=append_patched,
                    inner_patch_entry=inner_entry,
                    route_to_library=route_to_library,
                    output_dir=out_dir,
                    ignore_checksum=ignore_crc,
                    on_log=lambda m: self._signals.log_line.emit(m),
                )
                self._signals.patch_done.emit(result)
            except PatchChecksumError as exc:
                self._signals.patch_failed.emit(str(exc), True)
            except (PatchError, Exception) as exc:
                self._signals.patch_failed.emit(str(exc), False)

        threading.Thread(target=_worker, name="volundr-rom-patcher", daemon=True).start()

    def _on_patch_done(self, result: PatchResult) -> None:
        self._set_busy(False)
        self._lbl_action_status.setText("Done ✓")
        self._lbl_action_status.setStyleSheet("color: #4ade80; font-weight: 600;")
        if result.routing_outcome is not None:
            self.outcome_received.emit(result.routing_outcome)
        else:
            self.log_event.emit(f"Patched ROM: {result.summary}")

    def _on_patch_failed(self, error_msg: str, is_checksum: bool) -> None:
        self._set_busy(False)
        self._lbl_action_status.setText("Failed")
        self._lbl_action_status.setStyleSheet("color: #f87171; font-weight: 600;")
        self._append_log(f"✖ ERROR: {error_msg}")
        title = "Checksum Mismatch" if is_checksum else "ROM Patching Failed"
        QMessageBox.warning(self, title, error_msg)
