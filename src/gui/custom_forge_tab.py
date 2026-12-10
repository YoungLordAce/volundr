"""Dedicated Custom Forge (In-Place Library Forging) tab for the Völundr Desktop GUI."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import threading
from typing import Callable

from PySide6.QtCore import QObject, QSettings, Qt, QUrl, Signal
from PySide6.QtGui import QBrush, QColor, QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.library_forge import (
    CustomForgeItem,
    CustomForgeItemResult,
    CustomForgeOptions,
    CustomForgeRunResult,
    CustomForgeScanResult,
    OriginalFilePolicy,
    estimate_disk_space,
    execute_custom_forge,
    format_bytes_human,
    replan_items,
    scan_library,
)
from src.models import PipelineConfig


class _CustomForgeSignals(QObject):
    """Thread-safe signal bridge for background scan and forge threads."""

    scan_progress = Signal(dict)
    scan_done = Signal(object)       # CustomForgeScanResult
    scan_failed = Signal(str)
    forge_progress = Signal(dict)
    item_updated = Signal(object)    # CustomForgeItemResult
    forge_done = Signal(object)      # CustomForgeRunResult
    forge_failed = Signal(str)
    log_line = Signal(str)


class CustomForgeTab(QWidget):
    """Interactive in-place ROM library forging tab with grouped preview, space checks, and Forge Summary."""

    busy_changed = Signal(bool)
    log_event = Signal(str)

    def __init__(
        self,
        config: PipelineConfig,
        *,
        settings: QSettings | None = None,
        can_start_check: Callable[[], str | None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self._settings = settings
        self._can_start_check = can_start_check

        self._scan_result: CustomForgeScanResult | None = None
        self._last_run_result: CustomForgeRunResult | None = None
        self._item_nodes: dict[str, QTreeWidgetItem] = {}
        self._failed_only_filter = False
        self._populating_tree = False

        self._scanning = False
        self._forging = False
        self._cancel_event = threading.Event()

        self._signals = _CustomForgeSignals(self)
        self._signals.scan_progress.connect(self._on_scan_progress)
        self._signals.scan_done.connect(self._on_scan_done)
        self._signals.scan_failed.connect(self._on_scan_failed)
        self._signals.forge_progress.connect(self._on_forge_progress)
        self._signals.item_updated.connect(self._on_item_updated)
        self._signals.forge_done.connect(self._on_forge_done)
        self._signals.forge_failed.connect(self._on_forge_failed)
        self._signals.log_line.connect(self.log_event.emit)

        self._build_ui()
        self._load_preferences()
        self._refresh_backup_free_label()

    def set_config(self, config: PipelineConfig) -> None:
        prev_lib = str(self.config.paths.library_root)
        self.config = config
        if not self._edit_target.text().strip() or self._edit_target.text().strip() == prev_lib:
            self._edit_target.setText(str(config.paths.library_root))
        if not self._edit_backup.text().strip():
            self._edit_backup.setPlaceholderText(str(config.paths.processed_dir / "custom_forge_backups"))
        self._refresh_backup_free_label()
        if self._scan_result is not None and not self._forging and not self._scanning:
            self._replan_now()

    def is_busy(self) -> bool:
        return self._scanning or self._forging

    def cancel_active(self) -> None:
        if self._scanning or self._forging:
            self._cancel_event.set()

    # --------------------------------------------------------------------------
    # UI Construction
    # --------------------------------------------------------------------------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        # 1. Target & Scan Bar
        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        top_row.addWidget(QLabel("Target Folder:"))
        self._edit_target = QLineEdit(str(self.config.paths.library_root))
        self._edit_target.setPlaceholderText("Choose your ROM library folder...")
        top_row.addWidget(self._edit_target, stretch=1)

        self._btn_browse_target = QPushButton("Browse...")
        self._btn_browse_target.clicked.connect(self._browse_target)
        top_row.addWidget(self._btn_browse_target)

        self._chk_recursive = QCheckBox("Include subfolders")
        self._chk_recursive.setChecked(True)
        top_row.addWidget(self._chk_recursive)

        self._btn_scan = QPushButton("Scan Library")
        self._btn_scan.setObjectName("PrimaryBtn")
        self._btn_scan.clicked.connect(self._on_scan_clicked)
        top_row.addWidget(self._btn_scan)

        self._btn_cancel_scan = QPushButton("Cancel Scan")
        self._btn_cancel_scan.setVisible(False)
        self._btn_cancel_scan.clicked.connect(self.cancel_active)
        top_row.addWidget(self._btn_cancel_scan)
        layout.addLayout(top_row)

        # 2a. Summary & Selection Bar
        sum_row = QHBoxLayout()
        sum_row.setSpacing(6)
        self._lbl_summary = QLabel("Point at any ROM folder and click Scan Library to preview in-place conversions.")
        self._lbl_summary.setStyleSheet("color: #cbd5eb; font-weight: 600;")
        sum_row.addWidget(self._lbl_summary, stretch=1)

        self._btn_sel_all = QPushButton("Select All")
        self._btn_sel_all.setObjectName("CompactBtn")
        self._btn_sel_all.clicked.connect(lambda: self._set_all_checked(True))
        sum_row.addWidget(self._btn_sel_all)

        self._btn_sel_none = QPushButton("Deselect All")
        self._btn_sel_none.setObjectName("CompactBtn")
        self._btn_sel_none.clicked.connect(lambda: self._set_all_checked(False))
        sum_row.addWidget(self._btn_sel_none)
        layout.addLayout(sum_row)

        # 2b. Filter Controls Bar (spacious search box + dropdowns)
        flt_row = QHBoxLayout()
        flt_row.setSpacing(8)
        self._edit_search = QLineEdit()
        self._edit_search.setPlaceholderText("Filter ROMs by name or folder...")
        self._edit_search.setMinimumWidth(180)
        self._edit_search.setClearButtonEnabled(True)
        self._edit_search.textChanged.connect(self._rebuild_tree)
        flt_row.addWidget(self._edit_search, stretch=1)

        self._combo_sys_filter = QComboBox()
        self._combo_sys_filter.addItem("All Systems", "")
        self._combo_sys_filter.currentIndexChanged.connect(self._rebuild_tree)
        flt_row.addWidget(self._combo_sys_filter)

        self._combo_group_by = QComboBox()
        self._combo_group_by.addItem("Group: Folder", "folder")
        self._combo_group_by.addItem("Group: System", "system")
        self._combo_group_by.currentIndexChanged.connect(self._rebuild_tree)
        flt_row.addWidget(self._combo_group_by)

        self._chk_show_all = QCheckBox("Show optimal/skipped")
        self._chk_show_all.toggled.connect(self._rebuild_tree)
        flt_row.addWidget(self._chk_show_all)
        layout.addLayout(flt_row)

        # 3. Grouped Preview Tree
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["Source", "Folder", "System", "Planned Action", "Size", "Status"])
        self._tree.setAlternatingRowColors(True)
        self._tree.setRootIsDecorated(True)
        self._tree.itemChanged.connect(self._on_tree_item_changed)
        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self._tree.setColumnWidth(0, 260)
        layout.addWidget(self._tree, stretch=1)

        # 4. Collapsible Custom Forge Options
        opts_box = QGroupBox("Custom Forge Options (In-Place Safe Defaults)")
        opts_box.setCheckable(True)
        opts_box.setChecked(True)
        opts_inner = QWidget()
        opts_v = QVBoxLayout(opts_inner)
        opts_v.setContentsMargins(6, 6, 6, 6)
        opts_v.setSpacing(6)

        pol_row = QHBoxLayout()
        pol_row.setSpacing(6)
        pol_row.addWidget(QLabel("Original Files:"))
        self._combo_policy = QComboBox()
        self._combo_policy.addItem("Move to dated backup folder (safest)", OriginalFilePolicy.BACKUP.value)
        self._combo_policy.addItem("Delete after verified forge (saves space)", OriginalFilePolicy.DELETE.value)
        self._combo_policy.addItem("Keep alongside", OriginalFilePolicy.KEEP.value)
        self._combo_policy.currentIndexChanged.connect(self._on_options_changed)
        pol_row.addWidget(self._combo_policy)

        pol_row.addWidget(QLabel("Backup Folder:"))
        self._edit_backup = QLineEdit()
        self._edit_backup.setPlaceholderText(str(self.config.paths.processed_dir / "custom_forge_backups"))
        self._edit_backup.editingFinished.connect(self._on_backup_dir_changed)
        pol_row.addWidget(self._edit_backup, stretch=1)

        self._btn_browse_backup = QPushButton("Browse...")
        self._btn_browse_backup.clicked.connect(self._browse_backup)
        pol_row.addWidget(self._btn_browse_backup)

        self._lbl_backup_free = QLabel("")
        self._lbl_backup_free.setStyleSheet("color: #94a3b8; font-size: 12px;")
        pol_row.addWidget(self._lbl_backup_free)
        opts_v.addLayout(pol_row)

        grid = QGridLayout()
        grid.setSpacing(6)
        self._chk_preserve_names = QCheckBox("Preserve original filenames")
        self._chk_preserve_names.setChecked(True)
        self._chk_process_archives = QCheckBox("Extract && forge archives (.zip/.7z/.rar)")
        self._chk_process_archives.setChecked(True)
        self._chk_dlc_updates = QCheckBox("Process DLC && updates")
        self._chk_merge_psx = QCheckBox("Merge same-folder PS1 multi-disc → .pbp")
        self._chk_gen_m3u = QCheckBox("Generate .m3u for multi-disc games")
        self._chk_merge_switch = QCheckBox("Merge same-folder Switch Base + Update + DLC")
        self._chk_org_subfolders = QCheckBox("Organize into subfolders (_discs/, _updates_dlc/, etc.)")

        toggles = [
            self._chk_preserve_names,
            self._chk_process_archives,
            self._chk_dlc_updates,
            self._chk_merge_psx,
            self._chk_gen_m3u,
            self._chk_merge_switch,
            self._chk_org_subfolders,
        ]
        for idx, chk in enumerate(toggles):
            chk.toggled.connect(self._on_options_changed)
            grid.addWidget(chk, idx // 3, idx % 3)
        opts_v.addLayout(grid)

        box_l = QVBoxLayout(opts_box)
        box_l.setContentsMargins(6, 6, 6, 6)
        box_l.addWidget(opts_inner)
        opts_box.toggled.connect(opts_inner.setVisible)
        layout.addWidget(opts_box)

        # 5. Disk Space Warning Banner
        self._lbl_space_warn = QLabel("")
        self._lbl_space_warn.setWordWrap(True)
        self._lbl_space_warn.setVisible(False)
        self._lbl_space_warn.setStyleSheet(
            "background: #422006; color: #fde68a; border: 1px solid #d97706; "
            "border-radius: 6px; padding: 6px 10px; font-weight: 500;"
        )
        layout.addWidget(self._lbl_space_warn)

        # 6. Post-Run Forge Summary Card (hidden until a run completes)
        self._summary_card = QFrame()
        self._summary_card.setVisible(False)
        self._summary_card.setStyleSheet(
            "QFrame { background: #132238; border: 1px solid #2b4c7e; border-radius: 8px; padding: 8px; }"
        )
        sc_layout = QHBoxLayout(self._summary_card)
        sc_layout.setContentsMargins(10, 8, 10, 8)
        sc_layout.setSpacing(10)
        self._lbl_summary_card = QLabel("")
        self._lbl_summary_card.setWordWrap(True)
        self._lbl_summary_card.setStyleSheet("color: #e2e8f0; border: none;")
        sc_layout.addWidget(self._lbl_summary_card, stretch=1)

        self._btn_open_backup = QPushButton("Open Backup Folder")
        self._btn_open_backup.setObjectName("CompactBtn")
        self._btn_open_backup.setVisible(False)
        self._btn_open_backup.clicked.connect(self._open_last_backup_folder)
        sc_layout.addWidget(self._btn_open_backup)

        self._btn_filter_failed = QPushButton("Filter Failed")
        self._btn_filter_failed.setObjectName("CompactBtn")
        self._btn_filter_failed.setCheckable(True)
        self._btn_filter_failed.setVisible(False)
        self._btn_filter_failed.toggled.connect(self._on_toggle_failed_filter)
        sc_layout.addWidget(self._btn_filter_failed)
        layout.addWidget(self._summary_card)

        # 7. Execution Footer (Progress Bar + Start / Cancel)
        foot_row = QHBoxLayout()
        foot_row.setSpacing(8)
        prog_col = QVBoxLayout()
        prog_col.setSpacing(2)
        self._progress_bar = QProgressBar()
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setValue(0)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setFixedHeight(10)
        prog_col.addWidget(self._progress_bar)

        self._lbl_progress = QLabel("Ready.")
        self._lbl_progress.setStyleSheet("color: #94a3b8; font-size: 12px;")
        prog_col.addWidget(self._lbl_progress)
        foot_row.addLayout(prog_col, stretch=1)

        self._btn_start = QPushButton("Start Forge")
        self._btn_start.setObjectName("PrimaryBtn")
        self._btn_start.setEnabled(False)
        self._btn_start.clicked.connect(self._on_start_clicked)
        foot_row.addWidget(self._btn_start)

        self._btn_cancel_forge = QPushButton("Cancel")
        self._btn_cancel_forge.setObjectName("DangerBtn")
        self._btn_cancel_forge.setVisible(False)
        self._btn_cancel_forge.clicked.connect(self.cancel_active)
        foot_row.addWidget(self._btn_cancel_forge)
        layout.addLayout(foot_row)

    # --------------------------------------------------------------------------
    # Preferences & Options Helpers
    # --------------------------------------------------------------------------
    def _load_preferences(self) -> None:
        if self._settings is None:
            return
        last_target = str(self._settings.value("custom_forge/target_dir", "") or "").strip()
        if last_target:
            self._edit_target.setText(last_target)
        last_backup = str(self._settings.value("custom_forge/backup_dir", "") or "").strip()
        if last_backup:
            self._edit_backup.setText(last_backup)
        pol = str(self._settings.value("custom_forge/original_policy", "backup") or "backup")
        idx = self._combo_policy.findData(pol)
        if idx >= 0:
            self._combo_policy.setCurrentIndex(idx)

    def _save_preferences(self) -> None:
        if self._settings is None:
            return
        self._settings.setValue("custom_forge/target_dir", self._edit_target.text().strip())
        self._settings.setValue("custom_forge/backup_dir", self._edit_backup.text().strip())
        self._settings.setValue("custom_forge/original_policy", str(self._combo_policy.currentData() or "backup"))

    def current_options(self) -> CustomForgeOptions:
        raw_backup = self._edit_backup.text().strip()
        return CustomForgeOptions(
            original_policy=OriginalFilePolicy(str(self._combo_policy.currentData() or "backup")),
            backup_root=Path(raw_backup) if raw_backup else None,
            include_subfolders=self._chk_recursive.isChecked(),
            preserve_filenames=self._chk_preserve_names.isChecked(),
            process_archives=self._chk_process_archives.isChecked(),
            process_dlc_updates=self._chk_dlc_updates.isChecked(),
            merge_psx_multidisc=self._chk_merge_psx.isChecked(),
            generate_m3u=self._chk_gen_m3u.isChecked(),
            merge_switch_bundles=self._chk_merge_switch.isChecked(),
            organize_subfolders=self._chk_org_subfolders.isChecked(),
        )

    def _refresh_backup_free_label(self) -> None:
        raw = self._edit_backup.text().strip()
        anchor = Path(raw).expanduser() if raw else (self.config.paths.processed_dir / "custom_forge_backups")
        cur = anchor
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        try:
            free = shutil.disk_usage(cur).free
            self._lbl_backup_free.setText(f"{format_bytes_human(free)} free")
        except OSError:
            self._lbl_backup_free.setText("")

    def _browse_target(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select ROM Library Folder", self._edit_target.text().strip() or str(self.config.paths.library_root))
        if chosen:
            self._edit_target.setText(chosen)
            self._save_preferences()

    def _browse_backup(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Select Backup Folder", self._edit_backup.text().strip() or str(self.config.paths.processed_dir))
        if chosen:
            self._edit_backup.setText(chosen)
            self._save_preferences()
            self._on_backup_dir_changed()

    def _on_backup_dir_changed(self) -> None:
        self._refresh_backup_free_label()
        self._on_options_changed()

    def _on_options_changed(self) -> None:
        self._save_preferences()
        if self._scan_result is not None and not self._scanning and not self._forging:
            self._replan_now()

    def _replan_now(self) -> None:
        if self._scan_result is None:
            return
        self._scan_result = replan_items(self._scan_result, self.config, self.current_options())
        self._populate_system_filter()
        self._rebuild_tree()
        self._update_space_and_buttons()

    # --------------------------------------------------------------------------
    # Scan Workflow
    # --------------------------------------------------------------------------
    def _on_scan_clicked(self) -> None:
        if self._scanning or self._forging:
            return
        target_str = self._edit_target.text().strip()
        if not target_str:
            QMessageBox.warning(self, "Missing Target Folder", "Please select a target ROM folder to scan.")
            return
        self._save_preferences()
        self._cancel_event.clear()
        self._scanning = True
        self._failed_only_filter = False
        self._btn_filter_failed.setChecked(False)
        self._summary_card.setVisible(False)
        self._btn_scan.setEnabled(False)
        self._btn_cancel_scan.setVisible(True)
        self._btn_start.setEnabled(False)
        self._lbl_progress.setText("Scanning library...")
        self._progress_bar.setRange(0, 0)  # Indeterminate while walking

        opts = self.current_options()
        cfg = self.config

        def _worker() -> None:
            try:
                res = scan_library(
                    target_str,
                    cfg,
                    opts,
                    on_progress=lambda p: self._signals.scan_progress.emit(p),
                    cancel_event=self._cancel_event,
                )
                self._signals.scan_done.emit(res)
            except Exception as exc:
                self._signals.scan_failed.emit(str(exc))

        threading.Thread(target=_worker, name="volundr-custom-forge-scan", daemon=True).start()

    def _on_scan_progress(self, payload: dict) -> None:
        files_n = payload.get("files_scanned", 0)
        cur_f = payload.get("current_file", "")
        self._lbl_progress.setText(f"Scanning... {files_n} file(s) inspected ({cur_f})")

    def _on_scan_done(self, scan: CustomForgeScanResult) -> None:
        self._scanning = False
        self._scan_result = scan
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setValue(0)
        self._btn_scan.setEnabled(True)
        self._btn_cancel_scan.setVisible(False)
        self._populate_system_filter()
        self._rebuild_tree()
        self._update_space_and_buttons()
        self._lbl_progress.setText(
            "Scan cancelled." if scan.cancelled else f"Scan complete — {scan.actionable_count} item(s) ready to forge."
        )

    def _on_scan_failed(self, err: str) -> None:
        self._scanning = False
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setValue(0)
        self._btn_scan.setEnabled(True)
        self._btn_cancel_scan.setVisible(False)
        self._lbl_progress.setText(f"Scan failed: {err}")
        QMessageBox.critical(self, "Custom Forge Scan Failed", err)

    # --------------------------------------------------------------------------
    # Grouped Preview Tree
    # --------------------------------------------------------------------------
    def _populate_system_filter(self) -> None:
        cur = str(self._combo_sys_filter.currentData() or "")
        self._combo_sys_filter.blockSignals(True)
        self._combo_sys_filter.clear()
        self._combo_sys_filter.addItem("All Systems", "")
        if self._scan_result is not None:
            for sid in self._scan_result.systems_present:
                self._combo_sys_filter.addItem(sid.upper(), sid)
        idx = self._combo_sys_filter.findData(cur)
        if idx >= 0:
            self._combo_sys_filter.setCurrentIndex(idx)
        self._combo_sys_filter.blockSignals(False)

    def _rebuild_tree(self) -> None:
        self._populating_tree = True
        try:
            self._tree.clear()
            self._item_nodes.clear()
            if self._scan_result is None:
                return

            scan = self._scan_result
            self._lbl_summary.setText(
                f"{scan.actionable_count} to forge • {scan.optimal_count} already optimal • {scan.skipped_count} skipped"
            )

            search_q = self._edit_search.text().strip().lower()
            sys_flt = str(self._combo_sys_filter.currentData() or "").lower()
            group_by = str(self._combo_group_by.currentData() or "folder")
            show_all = self._chk_show_all.isChecked()
            failed_ids = {
                r.item_id
                for r in (self._last_run_result.item_results if self._last_run_result else ())
                if r.status == "failed"
            }

            groups: dict[str, list[CustomForgeItem]] = {}
            for it in scan.items:
                if self._failed_only_filter and it.item_id not in failed_ids:
                    continue
                if not show_all and not self._failed_only_filter and it.status != "actionable":
                    continue
                if sys_flt and (it.system_id or "").lower() != sys_flt:
                    continue
                if search_q and search_q not in it.display_name.lower() and search_q not in it.rel_folder.lower():
                    continue
                gkey = (it.system_id or "Unknown").upper() if group_by == "system" else it.rel_folder
                groups.setdefault(gkey, []).append(it)

            for gkey in sorted(groups.keys(), key=str.lower):
                children = groups[gkey]
                g_node = QTreeWidgetItem(self._tree, [f"{gkey} ({len(children)})", "", "", "", "", ""])
                g_node.setFlags(g_node.flags() | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsAutoTristate)
                actionable_in_group = sum(1 for c in children if c.status == "actionable")
                g_node.setCheckState(
                    0,
                    Qt.CheckState.Checked if actionable_in_group == len(children) and len(children) > 0
                    else (Qt.CheckState.PartiallyChecked if actionable_in_group > 0 else Qt.CheckState.Unchecked),
                )
                for it in children:
                    action_col = it.planned_action if it.status != "skipped" else it.skip_reason
                    status_label = "Queued" if it.status == "actionable" else it.status.capitalize()
                    c_node = QTreeWidgetItem(
                        g_node,
                        [
                            it.display_name,
                            it.rel_folder,
                            (it.system_id or "—").upper(),
                            action_col,
                            format_bytes_human(it.source_size_bytes),
                            status_label,
                        ],
                    )
                    c_node.setData(0, Qt.ItemDataRole.UserRole, it.item_id)
                    if it.status == "actionable":
                        c_node.setFlags(c_node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                        c_node.setCheckState(0, Qt.CheckState.Checked)
                        c_node.setForeground(5, QBrush(QColor("#60a5fa")))
                    elif it.status == "optimal":
                        c_node.setForeground(5, QBrush(QColor("#4ade80")))
                    else:
                        c_node.setForeground(5, QBrush(QColor("#94a3b8")))
                    self._item_nodes[it.item_id] = c_node
                g_node.setExpanded(True)
        finally:
            self._populating_tree = False
        self._update_space_and_buttons()

    def _on_tree_item_changed(self, _item: QTreeWidgetItem, _col: int) -> None:
        if self._populating_tree:
            return
        self._update_space_and_buttons()

    def _set_all_checked(self, checked: bool) -> None:
        self._populating_tree = True
        try:
            state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            for node in self._item_nodes.values():
                if node.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    node.setCheckState(0, state)
        finally:
            self._populating_tree = False
        self._update_space_and_buttons()

    def selected_items(self) -> list[CustomForgeItem]:
        if self._scan_result is None:
            return []
        by_id = {it.item_id: it for it in self._scan_result.items}
        chosen: list[CustomForgeItem] = []
        for item_id, node in self._item_nodes.items():
            if (node.flags() & Qt.ItemFlag.ItemIsUserCheckable) and node.checkState(0) == Qt.CheckState.Checked:
                it = by_id.get(item_id)
                if it is not None and it.status == "actionable":
                    chosen.append(it)
        return chosen

    def _update_space_and_buttons(self) -> None:
        sel = self.selected_items()
        if self._scan_result is None:
            self._lbl_space_warn.setVisible(False)
            self._btn_start.setEnabled(False)
            return

        est = estimate_disk_space(sel, self._scan_result.root_dir, self.config, self.current_options())
        if not est.space_ok and est.warning_message:
            self._lbl_space_warn.setText(f"⚠ Disk Space Warning: {est.warning_message}")
            self._lbl_space_warn.setVisible(True)
        else:
            self._lbl_space_warn.setVisible(False)

        self._btn_start.setEnabled(bool(sel) and not self._scanning and not self._forging)
        self._btn_start.setText(f"Start Forge ({len(sel)})" if sel else "Start Forge")

    # --------------------------------------------------------------------------
    # Execution & Post-Run Forge Summary
    # --------------------------------------------------------------------------
    def _on_start_clicked(self) -> None:
        if self._scanning or self._forging or self._scan_result is None:
            return
        if self._can_start_check is not None:
            block_reason = self._can_start_check()
            if block_reason:
                QMessageBox.warning(self, "Forge Busy", block_reason)
                return

        sel = self.selected_items()
        if not sel:
            return

        opts = self.current_options()
        if opts.original_policy == OriginalFilePolicy.DELETE:
            reply = QMessageBox.warning(
                self,
                "Confirm Permanent Deletion",
                f"You selected 'Delete after verified forge' for {len(sel)} ROM(s).\n\n"
                "Each original file will be permanently deleted immediately after its forged "
                "replacement is verified in-place.\n\nProceed?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return

        self._cancel_event.clear()
        self._forging = True
        self._summary_card.setVisible(False)
        self._btn_scan.setEnabled(False)
        self._btn_start.setEnabled(False)
        self._btn_cancel_forge.setVisible(True)
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setValue(0)
        self.busy_changed.emit(True)

        root_dir = self._scan_result.root_dir
        cfg = self.config

        def _forge_worker() -> None:
            try:
                res = execute_custom_forge(
                    sel,
                    root_dir,
                    cfg,
                    opts,
                    on_progress=lambda p: self._signals.forge_progress.emit(p),
                    on_item_update=lambda r: self._signals.item_updated.emit(r),
                    on_log=lambda m: self._signals.log_line.emit(f"[Custom Forge] {m}"),
                    cancel_event=self._cancel_event,
                )
                self._signals.forge_done.emit(res)
            except Exception as exc:
                self._signals.forge_failed.emit(str(exc))

        threading.Thread(target=_forge_worker, name="volundr-custom-forge-run", daemon=True).start()

    def _on_forge_progress(self, payload: dict) -> None:
        pct = float(payload.get("overall_percent") or 0.0)
        self._progress_bar.setValue(int(min(1000, max(0, pct * 10))))
        cur_idx = int(payload.get("current_index") or 0)
        tot_items = int(payload.get("total_items") or 0)
        done_b = int(payload.get("bytes_done") or 0)
        tot_b = int(payload.get("bytes_total") or 0)
        saved_b = int(payload.get("bytes_saved") or 0)
        cur_lbl = str(payload.get("current_label") or "")
        tool_det = str(payload.get("tool_detail") or "")
        tool_part = f" ({tool_det})" if tool_det else ""
        saved_part = f" · Saved {format_bytes_human(saved_b)}" if saved_b > 0 else ""
        self._lbl_progress.setText(
            f"{cur_idx}/{tot_items} ROMs · {format_bytes_human(done_b)} / {format_bytes_human(tot_b)} · "
            f"Forging {cur_lbl}{tool_part}{saved_part}"
        )

    def _on_item_updated(self, res: CustomForgeItemResult) -> None:
        node = self._item_nodes.get(res.item_id)
        if node is None:
            return
        if res.status == "forged":
            saved_str = f" (-{format_bytes_human(res.bytes_saved)})" if res.bytes_saved > 0 else ""
            node.setText(5, f"Done{saved_str}")
            node.setForeground(5, QBrush(QColor("#4ade80")))
        elif res.status == "failed":
            node.setText(5, "Failed")
            node.setToolTip(5, res.error)
            node.setForeground(5, QBrush(QColor("#f87171")))
        elif res.status == "cancelled":
            node.setText(5, "Cancelled")
            node.setForeground(5, QBrush(QColor("#fbbf24")))

    def _on_forge_done(self, result: CustomForgeRunResult) -> None:
        self._forging = False
        self._last_run_result = result
        self._btn_scan.setEnabled(True)
        self._btn_cancel_forge.setVisible(False)
        self._progress_bar.setValue(1000 if not result.cancelled else self._progress_bar.value())
        self.busy_changed.emit(False)
        self._render_summary_card(result)
        self._update_space_and_buttons()

    def _on_forge_failed(self, err: str) -> None:
        self._forging = False
        self._btn_scan.setEnabled(True)
        self._btn_cancel_forge.setVisible(False)
        self._lbl_progress.setText(f"Custom Forge error: {err}")
        self.busy_changed.emit(False)
        QMessageBox.critical(self, "Custom Forge Error", err)

    def _render_summary_card(self, res: CustomForgeRunResult) -> None:
        if res.cancelled:
            badge = "Cancelled"
        elif res.failed_count > 0:
            badge = "Completed with Errors"
        else:
            badge = "Forge Complete"

        sys_str = " · ".join(f"{k.upper()}: {v}" for k, v in sorted(res.per_system_counts.items()))
        size_line = (
            f"{format_bytes_human(res.total_source_bytes)} → {format_bytes_human(res.total_output_bytes)} · "
            f"Saved {format_bytes_human(res.total_bytes_saved)} ({res.percent_saved:.0f}%)"
        )
        parts = [
            f"<b>{badge}</b> — {res.forged_count} forged, {res.failed_count} failed, {res.cancelled_count} cancelled ({res.duration_seconds:.1f}s)",
            size_line,
        ]
        if sys_str:
            parts.append(f"Systems: {sys_str}")
        if res.aborted_reason:
            parts.append(f"<span style='color:#fbbf24;'>{res.aborted_reason}</span>")

        self._lbl_summary_card.setText("<br>".join(parts))
        self._btn_open_backup.setVisible(res.backup_dir is not None and res.backup_dir.is_dir())
        self._btn_filter_failed.setVisible(res.failed_count > 0)
        self._summary_card.setVisible(True)

    def _open_last_backup_folder(self) -> None:
        if self._last_run_result and self._last_run_result.backup_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._last_run_result.backup_dir)))

    def _on_toggle_failed_filter(self, checked: bool) -> None:
        self._failed_only_filter = checked
        self._rebuild_tree()
