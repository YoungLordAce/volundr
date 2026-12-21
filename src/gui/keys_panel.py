"""Reusable PySide6 Console Keys & License DB Manager widget and dialog."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.config_loader import ConfigError, detect_platform_key, load_config
from src.gui.theme import FlowLayout, fit_window_to_screen
from src.keys_manager import (
    KeyImportResult,
    KeySlotStatus,
    detect_emulator_keys,
    get_key_slot_statuses,
    import_key_files,
)
from src.runner import clear_module_cache


class _KeyDropZone(QFrame):
    """Drag-and-drop card accepting console keys, PS Vita `.tsv` files, or `.zip` bundles."""

    files_dropped = Signal(list)  # list[Path]

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setObjectName("KeyDropZone")
        self.setStyleSheet(
            "QFrame#KeyDropZone {"
            "  background-color: #121722;"
            "  border: 2px dashed #3b4b6b;"
            "  border-radius: 8px;"
            "}"
            "QFrame#KeyDropZone:hover {"
            "  border-color: #3b82f6;"
            "}"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(4)

        lbl_title = QLabel("Drag & Drop Keys, .tsv Files, or Key Archive Bundles Here")
        lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_title.setStyleSheet("font-weight: 600; color: #e6ebf5; font-size: 13px; border: none;")
        layout.addWidget(lbl_title)

        lbl_sub = QLabel(
            "Völundr automatically identifies prod.keys, aes_keys.txt, boot9.bin, seeddb.bin, "
            "PSV_*.tsv, and PS3 .dkey/.key/Redump Keys .zip/.7z/.rar bundles and places them into tools/ for you."
        )
        lbl_sub.setWordWrap(True)
        lbl_sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl_sub.setStyleSheet("color: #8b95ad; font-size: 12px; border: none;")
        layout.addWidget(lbl_sub)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            if any(u.isLocalFile() for u in event.mimeData().urls()):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()


class KeysImportPanel(QWidget):
    """
    Interactive, beginner-friendly Console Keys & License DB panel shared by
    Setup Wizard Step 4 and the Tools & Keys tab's Import Keys dialog.
    """

    keys_changed = Signal()

    def __init__(
        self,
        config_path: Path,
        *,
        platform_key: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config_path = config_path.resolve()
        self.project_root = self.config_path.parent
        self.platform_key = platform_key or detect_platform_key()
        self._seven_zip_bin: Path | None = None

        self._slot_widgets: dict[str, tuple[QLabel, QLabel]] = {}
        self._build_ui()
        self.refresh_statuses()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Action bar: 1-click Emulator Auto-Detect + Multi-file Import + Open tools/
        btn_row = FlowLayout(spacing=8)

        self._btn_autodetect = QPushButton("Auto-Detect from Emulators")
        self._btn_autodetect.setObjectName("PrimaryBtn")
        self._btn_autodetect.setToolTip(
            "Scan Eden, Citron, Sudachi, Yuzu, Ryujinx, Azahar, and Citra folders on this PC for existing keys"
        )
        self._btn_autodetect.clicked.connect(self._auto_detect_keys)
        btn_row.addWidget(self._btn_autodetect)

        self._btn_import = QPushButton("Import Files...")
        self._btn_import.setToolTip("Choose one or more key files, PSV_*.tsv files, or .zip/.7z/.rar bundles")
        self._btn_import.clicked.connect(self._browse_any_files)
        btn_row.addWidget(self._btn_import)

        btn_help = QPushButton("What are these?")
        btn_help.setToolTip("Plain-English guide on when each key or .tsv file is needed")
        btn_help.clicked.connect(self._show_keys_help)
        btn_row.addWidget(btn_help)

        btn_open_tools = QPushButton("Open tools/ Folder")
        btn_open_tools.clicked.connect(self._open_tools_folder)
        btn_row.addWidget(btn_open_tools)
        layout.addLayout(btn_row)

        # Drag-and-Drop Zone
        self._drop_zone = _KeyDropZone()
        self._drop_zone.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._drop_zone.files_dropped.connect(self._handle_import_paths)
        layout.addWidget(self._drop_zone)

        # Live Feedback Strip
        self._lbl_feedback = QLabel(
            "Tip: You can also drop prod.keys, aes_keys.txt, boot9.bin, seeddb.bin, PSV_*.tsv, "
            "or PS3 .dkey/.key/Redump Keys .zip straight into your drop/ folder anytime and Völundr will install them automatically."
        )
        self._lbl_feedback.setWordWrap(True)
        self._lbl_feedback.setStyleSheet("color: #9aa5be; font-size: 12px;")
        layout.addWidget(self._lbl_feedback)

        # 4-Row Console Key Checklist (scrollable so cards never clip on smaller / HiDPI screens)
        self._slots_scroll = QScrollArea()
        self._slots_scroll.setObjectName("TransparentScroll")
        self._slots_scroll.setWidgetResizable(True)
        self._slots_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._slots_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._slots_scroll.setMinimumHeight(140)

        slots_host = QWidget()
        slots_host.setStyleSheet("background-color: transparent;")
        self._slots_container = QVBoxLayout(slots_host)
        self._slots_container.setContentsMargins(0, 0, 6, 0)
        self._slots_container.setSpacing(6)
        self._slots_scroll.setWidget(slots_host)
        layout.addWidget(self._slots_scroll, stretch=1)

    def _clear_slot_rows(self) -> None:
        self._slot_widgets.clear()
        while self._slots_container.count():
            item = self._slots_container.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _load_active_statuses(self) -> tuple[KeySlotStatus, ...]:
        clear_module_cache()
        cfg_file = self.config_path if self.config_path.is_file() else (self.project_root / "config.example.toml")
        try:
            cfg = load_config(cfg_file, platform_override=self.platform_key)
        except ConfigError:
            cfg = load_config(self.project_root / "config.example.toml", platform_override=self.platform_key)
        self._seven_zip_bin = cfg.binaries.seven_zip
        return get_key_slot_statuses(cfg)

    def refresh_statuses(self) -> None:
        """Re-probe `tools/` and rebuild the live 4-row readiness checklist."""
        statuses = self._load_active_statuses()
        self._clear_slot_rows()

        for st in statuses:
            card = QFrame()
            card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            card.setStyleSheet(
                "QFrame { background-color: #161b26; border: 1px solid #283044; border-radius: 6px; }"
            )
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 8, 10, 8)
            row.setSpacing(10)

            badge = QLabel(st.badge_text)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setMinimumWidth(104)
            badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            if st.state == "ready":
                badge.setStyleSheet(
                    "background-color: #153224; color: #4ade80; border: 1px solid #1f5c3d; "
                    "border-radius: 4px; padding: 3px 6px; font-weight: 600; font-size: 11px;"
                )
            elif st.state == "partial":
                badge.setStyleSheet(
                    "background-color: #172a46; color: #60a5fa; border: 1px solid #254a7c; "
                    "border-radius: 4px; padding: 3px 6px; font-weight: 600; font-size: 11px;"
                )
            elif st.state == "optional":
                badge.setStyleSheet(
                    "background-color: #1d2332; color: #9aa5be; border: 1px solid #323c54; "
                    "border-radius: 4px; padding: 3px 6px; font-weight: 600; font-size: 11px;"
                )
            else:
                badge.setStyleSheet(
                    "background-color: #332714; color: #fbbf24; border: 1px solid #6b4e1e; "
                    "border-radius: 4px; padding: 3px 6px; font-weight: 600; font-size: 11px;"
                )
            row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)

            text_col = QVBoxLayout()
            text_col.setSpacing(2)
            title = QLabel(
                f"<b style='color:#f4f7ff;'>{st.console}</b> "
                f"<span style='color:#7dd3fc;'>({st.file_hint})</span>"
                f" &nbsp;<span style='color:#9aa5be;'>— {st.detail}</span>"
            )
            title.setWordWrap(True)
            title.setStyleSheet("border: none;")
            text_col.addWidget(title)

            desc = QLabel(st.benefit)
            desc.setWordWrap(True)
            desc.setStyleSheet("color: #9aa5be; font-size: 12px; border: none;")
            text_col.addWidget(desc)
            row.addLayout(text_col, stretch=1)

            btn_pick = QPushButton("Browse...")
            btn_pick.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            btn_pick.clicked.connect(lambda _c=False, flt=st.file_filter, con=st.console: self._browse_for_slot(con, flt))
            row.addWidget(btn_pick, 0, Qt.AlignmentFlag.AlignVCenter)

            self._slots_container.addWidget(card)
            self._slot_widgets[st.slot_id] = (badge, title)

        self._slots_container.addStretch(1)

    # --------------------------------------------------------------------------
    # Import Actions
    # --------------------------------------------------------------------------
    def _browse_any_files(self) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self,
            "Select Console Keys, PS Vita .tsv Files, or Key Archive Bundles",
            str(Path.home() / "Downloads") if (Path.home() / "Downloads").is_dir() else str(Path.home()),
            "Keys & Licenses (*.keys *.bin *.txt *.tsv *.dkey *.key *.zip *.7z *.rar);;All Files (*)",
        )
        if chosen:
            self._handle_import_paths([Path(c) for c in chosen])

    def _browse_for_slot(self, console_label: str, file_filter: str) -> None:
        chosen, _ = QFileDialog.getOpenFileNames(
            self,
            f"Select {console_label} Key / License File",
            str(Path.home() / "Downloads") if (Path.home() / "Downloads").is_dir() else str(Path.home()),
            file_filter,
        )
        if chosen:
            self._handle_import_paths([Path(c) for c in chosen])

    def _auto_detect_keys(self) -> None:
        detected = detect_emulator_keys(self.project_root)
        if not detected:
            self._lbl_feedback.setStyleSheet("color: #fbbf24; font-size: 12px;")
            self._lbl_feedback.setText(
                "No additional keys found in standard Eden / Azahar / Yuzu / Ryujinx / Citra folders "
                "(or all detectable keys are already installed). Use Import Files... or drag & drop above."
            )
            return

        paths = [d.classified.source_path for d in detected]
        sources_note = ", ".join(f"{d.classified.source_path.name} ({d.emulator})" for d in detected)
        res = import_key_files(paths, self.project_root, seven_zip_bin=self._seven_zip_bin)
        self._apply_import_result(res, prefix=f"Auto-detected from emulators: {sources_note}. ")

    def _handle_import_paths(self, paths: list[Path]) -> None:
        res = import_key_files(paths, self.project_root, seven_zip_bin=self._seven_zip_bin)
        self._apply_import_result(res)

    def _apply_import_result(self, res: KeyImportResult, *, prefix: str = "") -> None:
        self.refresh_statuses()

        if res.imported:
            names = ", ".join(it.label for it in res.imported)
            extra_warn = f" (skipped {len(res.skipped)} unrecognized)" if res.skipped else ""
            self._lbl_feedback.setStyleSheet("color: #4ade80; font-size: 12px; font-weight: 600;")
            self._lbl_feedback.setText(f"{prefix}✔ Imported: {names}{extra_warn}")
            self.keys_changed.emit()
        elif res.errors:
            detail = "; ".join(f"{n}: {e}" for n, e in res.errors)
            self._lbl_feedback.setStyleSheet("color: #f87171; font-size: 12px;")
            self._lbl_feedback.setText(f"✖ Import error: {detail}")
        elif res.skipped:
            detail = "; ".join(f"{n}: {r}" for n, r in res.skipped[:2])
            self._lbl_feedback.setStyleSheet("color: #fbbf24; font-size: 12px;")
            self._lbl_feedback.setText(f"⚠ {detail}")
            QMessageBox.information(
                self,
                "File Not Recognized",
                "None of the selected files matched a supported console key or license database:\n\n"
                "• Switch: prod.keys (or keys.txt)\n"
                "• 3DS: aes_keys.txt, boot9.bin, seeddb.bin\n"
                "• PS Vita: PSV_GAMES.tsv, PSV_UPDATES.tsv, PSV_DLCS.tsv\n"
                "• PS3: *.dkey, *.key, dkeys.txt, or a Redump PS3 Keys .zip/.7z/.rar pack\n"
                "• Or a .zip/.7z/.rar containing any of the above.",
            )

    def _show_keys_help(self) -> None:
        QMessageBox.information(
            self,
            "About Console Keys & License .tsv Files",
            "Most cartridge & disc systems (SNES, GBA, NDS, PS1, PS2, PSP, GameCube, Wii) "
            "need ZERO keys and work immediately.\n\n"
            "• Nintendo Switch (prod.keys): Dumped from your Switch via Lockpick_RCM. "
            "If you already run Eden/Ryujinx/Yuzu on this PC, click 'Auto-Detect from Emulators'.\n\n"
            "• Nintendo 3DS (aes_keys.txt / boot9.bin / seeddb.bin): Dumped from your 3DS via "
            "GodMode9. Decrypted .3ds/.cci games work WITHOUT keys; keys are only needed for "
            "encrypted dumps & eShop .cia games (seeddb.bin is only for newer 9.6+ eShop .cia games).\n\n"
            "• PlayStation Vita (PSV_GAMES / UPDATES / DLCS .tsv): Only needed for raw .pkg files "
            "that don't include a work.bin license. Standard .vpk and NoNpDrm .zip Vita dumps work "
            "without any .tsv files.\n\n"
            "• PlayStation 3 (*.dkey / *.key / Redump Keys .zip/.7z/.rar): Only needed for encrypted Redump "
            "PS3 .iso dumps. Drop individual .dkey/.key files, a consolidated dkeys.txt, or the full "
            "Redump PS3 Keys .zip/.7z/.rar pack directly here.",
        )

    def _open_tools_folder(self) -> None:
        tools_dir = self.project_root / "tools"
        tools_dir.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(tools_dir)))


class KeysManagerDialog(QDialog):
    """Modal dialog opened from Tools & Keys -> Import Keys & .tsv..."""

    keys_changed = Signal()

    def __init__(
        self,
        config_path: Path,
        *,
        platform_key: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Völundr — Import Console Keys & License .tsv Files")
        fit_window_to_screen(self, 780, 620, min_w=600, min_h=440)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 14)
        layout.setSpacing(12)

        intro = QLabel(
            "Völundr never downloads copyrighted console keys or license databases. "
            "Import your own files below and Völundr will validate and place them in the right "
            "tools/ subfolders automatically."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #cbd5eb;")
        layout.addWidget(intro)

        self.panel = KeysImportPanel(config_path, platform_key=platform_key, parent=self)
        self.panel.keys_changed.connect(self.keys_changed.emit)
        layout.addWidget(self.panel, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_done = QPushButton("Done")
        btn_done.setObjectName("PrimaryBtn")
        btn_done.clicked.connect(self.accept)
        btn_row.addWidget(btn_done)
        layout.addLayout(btn_row)
