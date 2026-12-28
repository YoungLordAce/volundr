"""Secondary modal dialogs for Völundr GUI (Advanced Settings & One-Click Updater)."""

from __future__ import annotations

from pathlib import Path
import shutil
import threading

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from src.config_loader import ConfigError, save_advanced_settings
from src.gui.theme import fit_window_to_screen
from src.gui.updater import (
    UpdateApplyResult,
    UpdateCheckResult,
    check_for_updates,
    perform_update,
)
from src.keys_manager import import_key_files
from src.models import MissingKeyRequirement, PipelineConfig, SwitchDowngradePrompt


class AdvancedSettingsDialog(QDialog):
    """Modal dialog exposing `[general]` watcher/storage & `[conversion]` format options."""

    def __init__(self, config: PipelineConfig, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.config = config
        self.setWindowTitle("Völundr — Advanced Settings")
        fit_window_to_screen(self, 600, 640, min_w=460, min_h=400)
        self._build_ui()
        self._load_from_config()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(10)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(4, 4, 8, 4)
        layout.setSpacing(12)

        # 1. Watcher & Storage ([general])
        gen_group = QGroupBox("Watcher & Staging Storage ([general])")
        gen_form = QFormLayout(gen_group)
        gen_form.setSpacing(8)

        self._spin_poll_sec = QDoubleSpinBox()
        self._spin_poll_sec.setRange(0.2, 60.0)
        self._spin_poll_sec.setSingleStep(0.5)
        self._spin_poll_sec.setSuffix(" s")
        gen_form.addRow("Stability poll interval:", self._spin_poll_sec)

        self._spin_checks = QSpinBox()
        self._spin_checks.setRange(1, 20)
        gen_form.addRow("Stability checks required:", self._spin_checks)

        self._spin_min_gb = QDoubleSpinBox()
        self._spin_min_gb.setRange(0.0, 500.0)
        self._spin_min_gb.setSingleStep(1.0)
        self._spin_min_gb.setSuffix(" GiB")
        gen_form.addRow("Min free staging space:", self._spin_min_gb)

        self._chk_auto_builtin = QCheckBox("Auto-register all built-in console defaults (49 systems)")
        gen_form.addRow(self._chk_auto_builtin)
        layout.addWidget(gen_group)

        # 2. Optical & Multi-Disc ([conversion])
        disc_group = QGroupBox("PlayStation, Optical & Multi-Disc ([conversion])")
        disc_form = QFormLayout(disc_group)
        disc_form.setSpacing(8)

        self._chk_psx_pbp = QCheckBox("Merge multi-disc PS1 sets into single .pbp (via psxpackager)")
        disc_form.addRow(self._chk_psx_pbp)

        self._spin_pbp_lvl = QSpinBox()
        self._spin_pbp_lvl.setRange(0, 9)
        disc_form.addRow("PS1 .pbp compression level (0–9):", self._spin_pbp_lvl)

        self._chk_psp_chd = QCheckBox("Convert PSP .iso images to .chd (2 KiB hunk size)")
        disc_form.addRow(self._chk_psp_chd)

        self._chk_gen_m3u = QCheckBox("Generate .m3u playlists for non-PS1 multi-disc games")
        disc_form.addRow(self._chk_gen_m3u)

        self._edit_multidisc_dir = QLineEdit()
        disc_form.addRow("Multi-disc subfolder:", self._edit_multidisc_dir)
        layout.addWidget(disc_group)

        # 3. Nintendo Systems ([conversion])
        nin_group = QGroupBox("Nintendo Systems (GameCube / Wii / Switch / 3DS / Wii U)")
        nin_form = QFormLayout(nin_group)
        nin_form.setSpacing(8)

        self._combo_rvz_comp = QComboBox()
        for codec in ("zstd", "lzma2", "lzma", "bzip2", "none"):
            self._combo_rvz_comp.addItem(codec, codec)
        nin_form.addRow("GC / Wii .rvz compression:", self._combo_rvz_comp)

        self._spin_rvz_lvl = QSpinBox()
        self._spin_rvz_lvl.setRange(1, 22)
        nin_form.addRow("GC / Wii .rvz compression level:", self._spin_rvz_lvl)

        self._combo_switch_fmt = QComboBox()
        self._combo_switch_fmt.addItem("xci (recommended for merged Base+Update+DLC)", "xci")
        self._combo_switch_fmt.addItem("nsp", "nsp")
        nin_form.addRow("Switch merge format:", self._combo_switch_fmt)

        self._chk_decomp_nsz = QCheckBox("Decompress .nsz / .xcz to uncompressed .nsp / .xci")
        nin_form.addRow(self._chk_decomp_nsz)

        self._spin_switch2_nup_lvl = QSpinBox()
        self._spin_switch2_nup_lvl.setRange(0, 19)
        self._spin_switch2_nup_lvl.setToolTip(
            "Zstandard compression level for Nintendo Switch 2 .nup packing (0 = raw, 3 = default, 19 = max)"
        )
        nin_form.addRow("Switch 2 .nup compression level:", self._spin_switch2_nup_lvl)

        self._chk_3ds_cci = QCheckBox("Rename decrypted .3ds cartridge dumps to .cci (for Azahar)")
        nin_form.addRow(self._chk_3ds_cci)

        self._chk_cia_to_cci = QCheckBox("Convert Base Game 3DS .cia files to decrypted .cci (for Azahar / Cocoon)")
        nin_form.addRow(self._chk_cia_to_cci)

        self._edit_cia_dir = QLineEdit()
        nin_form.addRow("3DS .cia updates/DLC subfolder:", self._edit_cia_dir)

        self._chk_wiiu_wua = QCheckBox("Pack Wii U Loadiine folders to .wua (when zarchive is present)")
        nin_form.addRow(self._chk_wiiu_wua)
        layout.addWidget(nin_group)

        # 4. PlayStation Vita ([conversion])
        vita_group = QGroupBox("PlayStation Vita (Vita3K)")
        vita_form = QFormLayout(vita_group)
        vita_form.setSpacing(8)

        self._chk_vita_zip = QCheckBox("Repack Vita dumps & .pkg packages into Vita3K .zip + .dpt")
        vita_form.addRow(self._chk_vita_zip)

        self._edit_vita_addons = QLineEdit()
        vita_form.addRow("PS Vita updates/DLC subfolder:", self._edit_vita_addons)
        layout.addWidget(vita_group)

        # 5. Xbox 360 ([conversion])
        x360_group = QGroupBox("Xbox 360 (Xenia / Recomp / RGH)")
        x360_form = QFormLayout(x360_group)
        x360_form.setSpacing(8)

        self._combo_xbox360_fmt = QComboBox()
        self._combo_xbox360_fmt.addItem("ISO — Keep extracted .iso (Xenia)", "iso")
        self._combo_xbox360_fmt.addItem("XEX — Unpack to default.xex folder (Recomp / RGH / Xenia)", "xex")
        x360_form.addRow("Xbox 360 ISO output format:", self._combo_xbox360_fmt)

        self._chk_x360_strip_update = QCheckBox("Skip $SystemUpdate folder when extracting Xbox 360 XEX folders")
        x360_form.addRow(self._chk_x360_strip_update)

        self._chk_x360_filter_tu = QCheckBox(
            "Skip Xbox 360 Title Updates that don't match your library disc's Media ID"
        )
        x360_form.addRow(self._chk_x360_filter_tu)
        layout.addWidget(x360_group)

        # 5b. PlayStation 3 (RPCS3 / ARMSX3)
        ps3_group = QGroupBox("PlayStation 3 (RPCS3 / ARMSX3)")
        ps3_form = QFormLayout(ps3_group)
        ps3_form.setSpacing(8)

        self._combo_ps3_fmt = QComboBox()
        self._combo_ps3_fmt.addItem("Decrypted .iso (ARMSX3 / RPCS3)", "iso")
        self._combo_ps3_fmt.addItem("PS3_GAME JB Folder (RPCS3)", "jb")
        self._combo_ps3_fmt.addItem("Compressed .chd (ARMSX3 Mobile)", "chd")
        ps3_form.addRow("PS3 ISO output format:", self._combo_ps3_fmt)

        self._combo_ps3_backend = QComboBox()
        self._combo_ps3_backend.addItem("Auto (native PS3Dec -> built-in Python)", "auto")
        self._combo_ps3_backend.addItem("tonyp7/PS3Dec (native binary)", "tonyp7")
        self._combo_ps3_backend.addItem("Redrrx/ps3dec (ps3decrs)", "redrrx")
        self._combo_ps3_backend.addItem("Built-in Pure Python (pycryptodome)", "python")
        ps3_form.addRow("PS3 decryption backend:", self._combo_ps3_backend)
        layout.addWidget(ps3_group)

        # 6. Classic Cartridges ([conversion])
        cart_group = QGroupBox("Classic Cartridge Normalization ([conversion])")
        cart_form = QFormLayout(cart_group)
        cart_form.setSpacing(8)

        self._chk_deinterleave_smd = QCheckBox("Auto-deinterleave Sega Genesis .smd dumps to linear .md")
        cart_form.addRow(self._chk_deinterleave_smd)

        self._chk_strip_pce = QCheckBox("Strip 512-byte copier headers from PC Engine (.pce/.sgx) ROMs")
        cart_form.addRow(self._chk_strip_pce)
        layout.addWidget(cart_group)

        layout.addStretch(1)
        scroll.setWidget(inner)
        outer.addWidget(scroll, stretch=1)

        # Buttons
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("Save && Apply")
        btn_save.setObjectName("PrimaryBtn")
        btn_save.clicked.connect(self._on_save)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_save)
        outer.addLayout(btn_row)

    def _load_from_config(self) -> None:
        g = self.config.general
        c = self.config.conversion
        self._spin_poll_sec.setValue(g.stability_poll_seconds)
        self._spin_checks.setValue(g.stability_checks_required)
        self._spin_min_gb.setValue(g.min_free_staging_gb)
        self._chk_auto_builtin.setChecked(g.auto_register_builtin_systems)

        self._chk_psx_pbp.setChecked(c.psx_multidisc_pbp)
        self._spin_pbp_lvl.setValue(c.psx_pbp_compression_level)
        self._chk_psp_chd.setChecked(c.psp_to_chd)
        self._chk_gen_m3u.setChecked(c.generate_m3u)
        self._edit_multidisc_dir.setText(c.multidisc_subdir)

        rvz_idx = self._combo_rvz_comp.findData(c.rvz_compression)
        if rvz_idx >= 0:
            self._combo_rvz_comp.setCurrentIndex(rvz_idx)
        self._spin_rvz_lvl.setValue(c.rvz_compression_level)

        sw_idx = self._combo_switch_fmt.findData(c.switch_merge_format)
        if sw_idx >= 0:
            self._combo_switch_fmt.setCurrentIndex(sw_idx)
        self._chk_decomp_nsz.setChecked(c.decompress_nsz)
        self._spin_switch2_nup_lvl.setValue(c.switch2_nup_compression_level)
        self._chk_3ds_cci.setChecked(c.rename_3ds_to_cci)
        self._chk_cia_to_cci.setChecked(c.cia_games_to_cci)
        self._edit_cia_dir.setText(c.cia_subdir)
        self._chk_wiiu_wua.setChecked(c.wiiu_to_wua)

        self._chk_vita_zip.setChecked(c.vita_repack_zip)
        self._edit_vita_addons.setText(c.vita_addons_subdir)

        x360_idx = self._combo_xbox360_fmt.findData(c.xbox360_format)
        if x360_idx >= 0:
            self._combo_xbox360_fmt.setCurrentIndex(x360_idx)
        self._chk_x360_strip_update.setChecked(c.xbox360_strip_system_update)
        self._chk_x360_filter_tu.setChecked(c.xbox360_filter_tu_by_media_id)

        ps3_idx = self._combo_ps3_fmt.findData(c.ps3_format)
        if ps3_idx >= 0:
            self._combo_ps3_fmt.setCurrentIndex(ps3_idx)
        ps3_be_idx = self._combo_ps3_backend.findData(c.ps3_decrypt_backend)
        if ps3_be_idx >= 0:
            self._combo_ps3_backend.setCurrentIndex(ps3_be_idx)

        self._chk_deinterleave_smd.setChecked(c.deinterleave_smd)
        self._chk_strip_pce.setChecked(c.strip_pce_header)

    def _on_save(self) -> None:
        general_updates = {
            "stability_poll_seconds": float(self._spin_poll_sec.value()),
            "stability_checks_required": int(self._spin_checks.value()),
            "min_free_staging_gb": float(self._spin_min_gb.value()),
            "auto_register_builtin_systems": self._chk_auto_builtin.isChecked(),
        }
        conversion_updates = {
            "psx_multidisc_pbp": self._chk_psx_pbp.isChecked(),
            "psx_pbp_compression_level": int(self._spin_pbp_lvl.value()),
            "psp_to_chd": self._chk_psp_chd.isChecked(),
            "generate_m3u": self._chk_gen_m3u.isChecked(),
            "multidisc_subdir": self._edit_multidisc_dir.text().strip() or "_discs",
            "rvz_compression": str(self._combo_rvz_comp.currentData() or "zstd"),
            "rvz_compression_level": int(self._spin_rvz_lvl.value()),
            "switch_merge_format": str(self._combo_switch_fmt.currentData() or "xci"),
            "decompress_nsz": self._chk_decomp_nsz.isChecked(),
            "switch2_nup_compression_level": int(self._spin_switch2_nup_lvl.value()),
            "rename_3ds_to_cci": self._chk_3ds_cci.isChecked(),
            "cia_games_to_cci": self._chk_cia_to_cci.isChecked(),
            "cia_subdir": self._edit_cia_dir.text().strip() or "_cia_install",
            "wiiu_to_wua": self._chk_wiiu_wua.isChecked(),
            "vita_repack_zip": self._chk_vita_zip.isChecked(),
            "vita_addons_subdir": self._edit_vita_addons.text().strip() or "_updates_dlc",
            "xbox360_format": str(self._combo_xbox360_fmt.currentData() or "iso"),
            "xbox360_strip_system_update": self._chk_x360_strip_update.isChecked(),
            "xbox360_filter_tu_by_media_id": self._chk_x360_filter_tu.isChecked(),
            "ps3_format": str(self._combo_ps3_fmt.currentData() or "iso"),
            "ps3_decrypt_backend": str(self._combo_ps3_backend.currentData() or "auto"),
            "deinterleave_smd": self._chk_deinterleave_smd.isChecked(),
            "strip_pce_header": self._chk_strip_pce.isChecked(),
        }
        try:
            save_advanced_settings(
                self.config.config_path,
                general_updates=general_updates,
                conversion_updates=conversion_updates,
            )
        except ConfigError as exc:
            QMessageBox.critical(self, "Invalid Advanced Settings", str(exc))
            return
        self.accept()


class _UpdateSignals(QObject):
    check_done = Signal(object)   # UpdateCheckResult
    apply_done = Signal(object)   # UpdateApplyResult


class UpdateDialog(QDialog):
    """Modal dialog for checking GitHub Releases and running a one-click `git pull` update."""

    restart_requested = Signal()

    def __init__(self, project_root: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.project_root = project_root
        self._release_url = "https://github.com/YoungLordAce/volundr/releases"
        self._latest_version: str | None = None
        self._signals = _UpdateSignals(self)
        self._signals.check_done.connect(self._on_check_done)
        self._signals.apply_done.connect(self._on_apply_done)

        self.setWindowTitle("Völundr — Check for Updates")
        fit_window_to_screen(self, 580, 440, min_w=440, min_h=340)
        self._build_ui()
        self.start_check()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self._lbl_status = QLabel("Checking GitHub for the latest Völundr release...")
        self._lbl_status.setWordWrap(True)
        self._lbl_status.setStyleSheet("font-size: 14px; font-weight: 600;")
        layout.addWidget(self._lbl_status)

        self._notes_view = QTextBrowser()
        self._notes_view.setOpenExternalLinks(True)
        self._notes_view.setPlaceholderText("Release notes will appear here...")
        self._notes_view.document().setDefaultStyleSheet(
            "body { color: #dbe3f2; font-family: 'Segoe UI', 'Inter', sans-serif; font-size: 13px; }"
            "h1, h2, h3 { color: #f4f7ff; margin-top: 8px; margin-bottom: 4px; }"
            "ul, ol { margin-top: 2px; margin-bottom: 8px; }"
            "li { margin-bottom: 6px; line-height: 140%; }"
            "code, tt, pre { background-color: #1c2333; color: #7dd3fc; font-family: Consolas, 'Cascadia Mono', 'DejaVu Sans Mono', monospace; font-size: 13px; }"
            "a { color: #60a5fa; }"
            "strong, b { color: #f1f5f9; }"
        )
        layout.addWidget(self._notes_view, stretch=1)

        btn_row = QHBoxLayout()
        self._btn_open_web = QPushButton("Open on GitHub")
        self._btn_open_web.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(self._release_url))
        )
        btn_row.addWidget(self._btn_open_web)
        btn_row.addStretch(1)

        self._btn_update = QPushButton("Update")
        self._btn_update.setObjectName("PrimaryBtn")
        self._btn_update.setEnabled(False)
        self._btn_update.clicked.connect(self._start_apply_update)
        btn_row.addWidget(self._btn_update)

        self._btn_restart = QPushButton("Restart Völundr")
        self._btn_restart.setObjectName("PrimaryBtn")
        self._btn_restart.setVisible(False)
        self._btn_restart.clicked.connect(self._on_restart_clicked)
        btn_row.addWidget(self._btn_restart)

        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)

    def start_check(self) -> None:
        self._btn_update.setEnabled(False)
        self._lbl_status.setText("Checking GitHub for the latest Völundr release...")

        def _worker() -> None:
            res = check_for_updates()
            self._signals.check_done.emit(res)

        threading.Thread(target=_worker, name="volundr-update-check", daemon=True).start()

    def _on_check_done(self, res: UpdateCheckResult) -> None:
        self._release_url = res.release_url
        self._latest_version = res.latest_version or None
        if res.error:
            self._lbl_status.setText(f"Update check failed: {res.error}")
            self._notes_view.setPlainText(
                f"Current version: v{res.current_version}\n"
                f"Releases page:   {res.release_url}"
            )
            return

        if res.update_available:
            self._lbl_status.setText(
                f"Update available: v{res.latest_version}  (you are on v{res.current_version})"
            )
            if res.release_notes_is_html:
                self._notes_view.setHtml(
                    f"<h2>{res.release_title}</h2>{res.release_notes}"
                    if res.release_notes
                    else f"<h2>{res.release_title}</h2>"
                )
            else:
                notes_md = (
                    f"## {res.release_title}\n\n{res.release_notes}"
                    if res.release_notes
                    else f"## {res.release_title}"
                )
                self._notes_view.setMarkdown(notes_md)
            self._style_inline_code_fragments()
            self._btn_update.setEnabled(True)
        else:
            self._lbl_status.setText(
                f"You're up to date! (v{res.current_version} — latest release is v{res.latest_version})"
            )
            if res.release_notes_is_html:
                self._notes_view.setHtml(
                    res.release_notes or f"<p>Latest published release: <b>{res.release_title}</b></p>"
                )
            else:
                notes_md = res.release_notes or f"Latest published release: **{res.release_title}**"
                self._notes_view.setMarkdown(notes_md)
            self._style_inline_code_fragments()
            self._btn_update.setText("Update")
            self._btn_update.setEnabled(False)

    def _style_inline_code_fragments(self) -> None:
        """Restyle Qt Markdown/HTML fixed-pitch fragments from bitmap Courier to crisp Consolas pills."""
        doc = self._notes_view.document()
        code_font = QFont("Consolas", 9)
        code_font.setStyleHint(QFont.StyleHint.Monospace)
        code_fmt = QTextCharFormat()
        code_fmt.setFont(code_font)
        code_fmt.setForeground(QColor("#7dd3fc"))
        code_fmt.setBackground(QColor("#222b3d"))

        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                frag = it.fragment()
                if frag.isValid() and frag.charFormat().fontFixedPitch():
                    cursor.setPosition(frag.position())
                    cursor.setPosition(frag.position() + frag.length(), QTextCursor.MoveMode.KeepAnchor)
                    cursor.mergeCharFormat(code_fmt)
                it += 1
            block = block.next()
        cursor.endEditBlock()

    def _start_apply_update(self) -> None:
        self._btn_update.setEnabled(False)
        use_git = bool(shutil.which("git") and (self.project_root / ".git").exists())
        if use_git:
            self._lbl_status.setText("Updating via `git pull --ff-only` and refreshing dependencies...")
        else:
            ver_txt = f"v{self._latest_version}" if self._latest_version else "the latest release"
            self._lbl_status.setText(f"Downloading {ver_txt} from GitHub and refreshing dependencies...")

        target_ver = self._latest_version

        def _worker() -> None:
            res = perform_update(self.project_root, target_version=target_ver)
            self._signals.apply_done.emit(res)

        threading.Thread(target=_worker, name="volundr-update-apply", daemon=True).start()

    def _on_apply_done(self, res: UpdateApplyResult) -> None:
        if res.success:
            self._lbl_status.setText("Update complete ✓")
            self._notes_view.setPlainText(res.message)
            if res.needs_restart:
                self._btn_update.setVisible(False)
                self._btn_restart.setVisible(True)
        else:
            self._lbl_status.setText("Could not apply automatic update")
            self._notes_view.setPlainText(res.message)
            self._btn_update.setEnabled(True)

    def _on_restart_clicked(self) -> None:
        self.restart_requested.emit()
        self.accept()


class _KeyFileDropZone(QFrame):
    """Drag-and-drop frame inside `MissingKeyDialog` accepting console key, `.tsv`, `.dkey`, or `.zip` files."""

    files_dropped = Signal(list)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setObjectName("missingKeyDropZone")
        self._set_highlight(False)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 18, 16, 18)
        lay.setSpacing(4)
        self._lbl_title = QLabel("Drop required key / .tsv / .dkey file(s) here")
        self._lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_title.setStyleSheet("font-weight: 700; font-size: 13px; color: #e2e8f0; border: none;")
        self._lbl_sub = QLabel(
            "Supports PSV_GAMES.tsv, PSV_UPDATES.tsv, PSV_DLCS.tsv, boot9.bin, aes_keys.txt, "
            "seeddb.bin, prod.keys, *.dkey, *.key, dkeys.txt, or .zip/.7z/.rar bundles"
        )
        self._lbl_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._lbl_sub.setWordWrap(True)
        self._lbl_sub.setStyleSheet("font-size: 11px; color: #94a3b8; border: none;")
        lay.addWidget(self._lbl_title)
        lay.addWidget(self._lbl_sub)

    def _set_highlight(self, active: bool) -> None:
        if active:
            self.setStyleSheet(
                "QFrame#missingKeyDropZone { border: 2px dashed #38bdf8; border-radius: 8px; background: #1e293b; }"
            )
        else:
            self.setStyleSheet(
                "QFrame#missingKeyDropZone { border: 2px dashed #475569; border-radius: 8px; background: #0f172a; }"
            )

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self._set_highlight(True)
        else:
            event.ignore()

    def dragLeaveEvent(self, event) -> None:
        self._set_highlight(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_highlight(False)
        paths: list[Path] = []
        for url in event.mimeData().urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.exists():
                    paths.append(p)
        if paths:
            event.acceptProposedAction()
            self.files_dropped.emit(paths)


class MissingKeyDialog(QDialog):
    """
    Non-blocking dialog shown when one or more ROMs are held because a required console key
    or license database is missing. Lets the user drop/browse the key file and retry forging immediately.
    """

    keys_imported = Signal(list)   # list[str] of imported KEY_KIND_* values
    retry_requested = Signal(list)  # list[Path] of held source paths to retry
    dismiss_requested = Signal(list)  # list[Path] of held source paths dismissed

    def __init__(self, project_root: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._project_root = project_root
        self._held_items: dict[Path, tuple[MissingKeyRequirement, ...]] = {}

        self.setWindowTitle("Völundr — Missing Console Key Required")
        self.setModal(False)
        fit_window_to_screen(self, 620, 440, min_w=500, min_h=340)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        hdr = QLabel("⚠ ROM(s) Skipped — Required Console Key Missing")
        hdr.setStyleSheet("font-size: 15px; font-weight: 700; color: #fbbf24;")
        root.addWidget(hdr)

        sub = QLabel(
            "Völundr held these ROM(s) safely in your drop folder so it doesn't forge an unplayable output. "
            "Drop or browse for the required key/license file below to import it and retry forging automatically."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #cbd5e1;")
        root.addWidget(sub)

        self._items_view = QTextBrowser()
        self._items_view.setOpenExternalLinks(False)
        self._items_view.setMinimumHeight(110)
        self._items_view.setMaximumHeight(180)
        self._items_view.setStyleSheet(
            "QTextBrowser { background: #0f172a; border: 1px solid #334155; border-radius: 6px; padding: 8px; }"
        )
        root.addWidget(self._items_view)

        self._drop_zone = _KeyFileDropZone(self)
        self._drop_zone.files_dropped.connect(self._import_and_retry)
        root.addWidget(self._drop_zone)

        self._lbl_feedback = QLabel("")
        self._lbl_feedback.setWordWrap(True)
        self._lbl_feedback.setVisible(False)
        root.addWidget(self._lbl_feedback)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._btn_browse = QPushButton("Browse && Import Key...")
        self._btn_browse.clicked.connect(self._on_browse_clicked)
        self._btn_retry = QPushButton("Retry Forge")
        self._btn_retry.setProperty("accent", True)
        self._btn_retry.clicked.connect(self._on_retry_clicked)
        self._btn_dismiss = QPushButton("Dismiss")
        self._btn_dismiss.clicked.connect(self._on_dismiss_clicked)

        btn_row.addWidget(self._btn_browse)
        btn_row.addStretch(1)
        btn_row.addWidget(self._btn_retry)
        btn_row.addWidget(self._btn_dismiss)
        root.addLayout(btn_row)

    def set_project_root(self, project_root: Path) -> None:
        self._project_root = project_root

    def add_held_item(
        self,
        source_path: Path,
        missing_keys: tuple[MissingKeyRequirement, ...],
    ) -> None:
        """Add or update a held ROM and refresh the dialog contents."""
        self._held_items[source_path] = missing_keys
        self._lbl_feedback.setVisible(False)
        self._render_held_items()

    def clear_held_items(self) -> None:
        self._held_items.clear()
        self._render_held_items()

    def held_source_paths(self) -> list[Path]:
        return list(self._held_items.keys())

    def _render_held_items(self) -> None:
        import html as _html

        blocks: list[str] = []
        for src_path, reqs in self._held_items.items():
            src_esc = _html.escape(src_path.name)
            for req in reqs:
                cons_esc = _html.escape(req.console)
                files_esc = _html.escape(req.required_files)
                reason_esc = _html.escape(req.reason)
                blocks.append(
                    f"<p style='margin:0 0 8px 0;'>"
                    f"<b style='color:#fbbf24;'>[{cons_esc}]</b> "
                    f"<b style='color:#f8fafc;'>{src_esc}</b><br/>"
                    f"<span style='color:#94a3b8;'>Needs: </span>"
                    f"<code style='font-family:Consolas,monospace;color:#7dd3fc;'>{files_esc}</code><br/>"
                    f"<span style='color:#cbd5e1;font-size:11px;'>{reason_esc}</span>"
                    f"</p>"
                )
        self._items_view.setHtml("".join(blocks) if blocks else "<p style='color:#94a3b8;'>No held ROMs.</p>")

    def _on_browse_clicked(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Console Key, License .tsv, or PS3 Disc Key File(s)",
            str(Path.home()),
            "Keys & Licenses (*.keys *.txt *.bin *.tsv *.dkey *.key *.zip *.7z *.rar);;All Files (*.*)",
        )
        if files:
            self._import_and_retry([Path(f) for f in files])

    def _import_and_retry(self, paths: list[Path]) -> None:
        res = import_key_files(paths, self._project_root)
        if res.imported:
            labels = ", ".join(item.label for item in res.imported)
            self._lbl_feedback.setText(f"✓ Imported {labels} — retrying forge now...")
            self._lbl_feedback.setStyleSheet("color: #4ade80; font-weight: 600;")
            self._lbl_feedback.setVisible(True)
            imported_labels = [item.label for item in res.imported]
            held_paths = list(self._held_items.keys())
            self._held_items.clear()
            self.keys_imported.emit(imported_labels)
            self.retry_requested.emit(held_paths)
            self.hide()
            return

        detail_parts: list[str] = []
        for fname, reason in res.skipped:
            detail_parts.append(f"{fname}: {reason}")
        for fname, err in res.errors:
            detail_parts.append(f"{fname}: {err}")
        msg = "; ".join(detail_parts) if detail_parts else "No recognized console key or .tsv file found."
        self._lbl_feedback.setText(f"⚠ {msg}")
        self._lbl_feedback.setStyleSheet("color: #fbbf24;")
        self._lbl_feedback.setVisible(True)

    def _on_retry_clicked(self) -> None:
        held_paths = list(self._held_items.keys())
        self._held_items.clear()
        self.retry_requested.emit(held_paths)
        self.hide()

    def _on_dismiss_clicked(self) -> None:
        held_paths = list(self._held_items.keys())
        self._held_items.clear()
        self.dismiss_requested.emit(held_paths)
        self.hide()


class SwitchDowngradeDialog(QDialog):
    """
    Non-blocking dialog shown when an incoming Switch Update is strictly older than the
    version already merged in the library. Lets the user confirm a 2-step downgrade
    (strip existing update from donor while keeping Base + DLC, then merge older update)
    or skip and keep their existing version.
    """

    downgrade_confirmed = Signal(list)  # list[Path] of held source paths to downgrade
    dismiss_requested = Signal(list)    # list[Path] of held source paths skipped

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._held_items: dict[Path, tuple[SwitchDowngradePrompt, ...]] = {}

        self.setWindowTitle("Völundr — Older Switch Update Detected")
        self.setModal(False)
        fit_window_to_screen(self, 580, 340, min_w=460, min_h=260)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        hdr = QLabel("⚠ Older Switch Update Detected")
        hdr.setStyleSheet("font-size: 15px; font-weight: 700; color: #fbbf24;")
        root.addWidget(hdr)

        sub = QLabel(
            "This Switch update is older than the version already merged in your library. "
            "If you're intentionally downgrading (for mod or build compatibility), click "
            "<b>Downgrade Anyway</b> — Völundr will strip the newer update while keeping your "
            "Base game and DLCs intact, then merge the older update."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet("color: #cbd5e1;")
        root.addWidget(sub)

        self._items_view = QTextBrowser()
        self._items_view.setOpenExternalLinks(False)
        self._items_view.setMinimumHeight(100)
        self._items_view.setMaximumHeight(160)
        self._items_view.setStyleSheet(
            "QTextBrowser { background: #0f172a; border: 1px solid #334155; border-radius: 6px; padding: 8px; }"
        )
        root.addWidget(self._items_view)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        self._btn_downgrade = QPushButton("Downgrade Anyway")
        self._btn_downgrade.setProperty("accent", True)
        self._btn_downgrade.clicked.connect(self._on_downgrade_clicked)
        self._btn_skip = QPushButton("Skip (Keep Existing)")
        self._btn_skip.clicked.connect(self._on_skip_clicked)
        btn_row.addWidget(self._btn_downgrade)
        btn_row.addWidget(self._btn_skip)
        root.addLayout(btn_row)

    def add_held_item(
        self,
        source_path: Path,
        prompts: tuple[SwitchDowngradePrompt, ...],
    ) -> None:
        self._held_items[source_path] = prompts
        self._render_items()

    def clear_held_items(self) -> None:
        self._held_items.clear()
        self._render_items()

    def _render_items(self) -> None:
        import html as _html

        blocks: list[str] = []
        for src_path, prompts in self._held_items.items():
            src_esc = _html.escape(src_path.name)
            for dp in prompts:
                donor_esc = _html.escape(dp.nas_donor_name)
                blocks.append(
                    f"<p style='margin:0 0 8px 0;'>"
                    f"<b style='color:#fbbf24;'>[Switch]</b> "
                    f"<b style='color:#f8fafc;'>{src_esc}</b><br/>"
                    f"<span style='color:#94a3b8;'>Incoming: </span>"
                    f"<code style='font-family:Consolas,monospace;color:#7dd3fc;'>v{dp.incoming_version}</code>"
                    f"<span style='color:#94a3b8;'>  →  Installed: </span>"
                    f"<code style='font-family:Consolas,monospace;color:#fbbf24;'>v{dp.nas_version}</code><br/>"
                    f"<span style='color:#cbd5e1;font-size:11px;'>Library file: {donor_esc}</span>"
                    f"</p>"
                )
        self._items_view.setHtml("".join(blocks) if blocks else "<p style='color:#94a3b8;'>No pending downgrades.</p>")

    def _on_downgrade_clicked(self) -> None:
        held_paths = list(self._held_items.keys())
        self._held_items.clear()
        self.downgrade_confirmed.emit(held_paths)
        self.hide()

    def _on_skip_clicked(self) -> None:
        held_paths = list(self._held_items.keys())
        self._held_items.clear()
        self.dismiss_requested.emit(held_paths)
        self.hide()
