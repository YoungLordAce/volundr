"""Unit and headless offscreen Qt smoke tests for the Völundr PySide6 desktop GUI."""

from __future__ import annotations

from contextlib import redirect_stderr
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import main as cli_main
from src.config_loader import (
    ConfigError,
    load_config,
    resolve_local_path,
    save_advanced_settings,
    save_basic_settings,
)
from src.gui.updater import (
    UpdateApplyResult,
    apply_release_zip_to_directory,
    check_for_updates,
    clear_update_cache,
    is_newer_version,
    parse_releases_atom_xml,
    parse_semver,
    perform_git_update,
    perform_update,
)
from src.models import PostProcessAction, RoutingOutcome
from src.runner import _stdout_is_tty, has_module, run_streaming

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


class GuiAndSettingsTests(unittest.TestCase):
    def test_save_basic_settings_preserves_comments_and_validates_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.toml"
            cfg_file.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")

            save_basic_settings(
                cfg_file,
                "windows",
                watch_dir=r"D:\Incoming\ROMs",
                library_root=r"E:\Emulation\Library",
                post_process_action="delete",
            )

            raw_text = cfg_file.read_text(encoding="utf-8")
            # Existing comments must survive round-trip
            self.assertIn("QUICK START", raw_text)

            reloaded = load_config(cfg_file, platform_override="windows")
            self.assertEqual(reloaded.general.post_process_action, PostProcessAction.DELETE)
            self.assertEqual(reloaded.paths.watch_dir, resolve_local_path(r"D:\Incoming\ROMs", root))
            self.assertEqual(reloaded.paths.raw_library_root, r"E:\Emulation\Library")

            with self.assertRaises(ConfigError):
                save_basic_settings(cfg_file, "windows", post_process_action="invalid_mode")

    def test_save_advanced_settings_and_semver_updater_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.toml"
            cfg_file.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")

            save_advanced_settings(
                cfg_file,
                general_updates={
                    "stability_poll_seconds": 1.5,
                    "stability_checks_required": 4,
                    "min_free_staging_gb": 10.0,
                },
                conversion_updates={
                    "psx_pbp_compression_level": 7,
                    "switch_merge_format": "nsp",
                    "wiiu_to_wua": False,
                },
            )
            reloaded = load_config(cfg_file, platform_override="windows")
            self.assertAlmostEqual(reloaded.general.stability_poll_seconds, 1.5)
            self.assertEqual(reloaded.general.stability_checks_required, 4)
            self.assertAlmostEqual(reloaded.general.min_free_staging_gb, 10.0)
            self.assertEqual(reloaded.conversion.psx_pbp_compression_level, 7)
            self.assertEqual(reloaded.conversion.switch_merge_format, "nsp")
            self.assertFalse(reloaded.conversion.wiiu_to_wua)

            # Invalid value must fail validation and leave live config untouched
            with self.assertRaises(ConfigError):
                save_advanced_settings(cfg_file, conversion_updates={"psx_pbp_compression_level": 99})
            still_ok = load_config(cfg_file, platform_override="windows")
            self.assertEqual(still_ok.conversion.psx_pbp_compression_level, 7)

            # SemVer comparison & non-git update refusal
            self.assertEqual(parse_semver("v0.3.1"), (0, 3, 1))
            self.assertTrue(is_newer_version("v0.3.0", "0.2.0"))
            self.assertTrue(is_newer_version("1.0.0", "0.9.9"))
            self.assertFalse(is_newer_version("v0.2.0", "0.2.0"))
            self.assertFalse(is_newer_version("0.1.9", "0.2.0"))

            res = perform_git_update(root)
            self.assertFalse(res.success)
            self.assertIn(".git", res.message)

            # Verify no-Git ZIP release overlay updates code while protecting user data & rejecting Zip-Slip
            import zipfile

            install_dir = root / "zip_install"
            (install_dir / "src").mkdir(parents=True)
            (install_dir / "tools" / "3ds").mkdir(parents=True)
            (install_dir / "drop").mkdir(parents=True)
            (install_dir / "src" / "__init__.py").write_text('__version__ = "0.4.1"\n', encoding="utf-8")
            (install_dir / "config.toml").write_text("my_personal_config = true\n", encoding="utf-8")
            (install_dir / "tools" / "3ds" / "aes_keys.txt").write_text("KEEP_KEYS\n", encoding="utf-8")
            (install_dir / "drop" / "my_rom.zip").write_bytes(b"KEEP_ROM")
            (install_dir / "Volundr.lnk").write_bytes(b"KEEP_LNK")

            rel_zip = root / "volundr-v0.4.2.zip"
            with zipfile.ZipFile(rel_zip, "w") as zf:
                zf.writestr("volundr-0.4.2/src/__init__.py", '__version__ = "0.4.2"\n')
                zf.writestr("volundr-0.4.2/src/new_helper.py", "OK = True\n")
                # Even if a ZIP contained protected paths, updater must NEVER overwrite them
                zf.writestr("volundr-0.4.2/config.toml", "OVERWRITTEN")
                zf.writestr("volundr-0.4.2/tools/3ds/aes_keys.txt", "OVERWRITTEN")
                zf.writestr("volundr-0.4.2/drop/my_rom.zip", "OVERWRITTEN")
                zf.writestr("volundr-0.4.2/Volundr.lnk", "OVERWRITTEN")

            updated_n = apply_release_zip_to_directory(rel_zip, install_dir)
            self.assertEqual(updated_n, 2)
            self.assertIn("0.4.2", (install_dir / "src" / "__init__.py").read_text(encoding="utf-8"))
            self.assertTrue((install_dir / "src" / "new_helper.py").is_file())
            self.assertEqual((install_dir / "config.toml").read_text(encoding="utf-8"), "my_personal_config = true\n")
            self.assertEqual((install_dir / "tools" / "3ds" / "aes_keys.txt").read_text(encoding="utf-8"), "KEEP_KEYS\n")
            self.assertEqual((install_dir / "drop" / "my_rom.zip").read_bytes(), b"KEEP_ROM")
            self.assertEqual((install_dir / "Volundr.lnk").read_bytes(), b"KEEP_LNK")

            # Zip-Slip archive must be rejected cleanly
            bad_zip = root / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("volundr-0.4.2/../../escape.txt", "nope")
            with self.assertRaises(RuntimeError):
                apply_release_zip_to_directory(bad_zip, install_dir)

            # perform_update() without `.git` dispatches to perform_zip_update()
            fake_ok = UpdateApplyResult(success=True, message="zip ok", needs_restart=True)
            with patch("src.gui.updater.perform_zip_update", return_value=fake_ok) as mock_zip_upd:
                disp = perform_update(install_dir, target_version="0.4.2")
            self.assertTrue(disp.success)
            mock_zip_upd.assert_called_once_with(install_dir, target_version="0.4.2")

            # Verify GitHub Atom feed parsing & automatic HTTP 403 rate-limit fallback
            sample_atom = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <link rel="alternate" type="text/html" href="https://github.com/YoungLordAce/volundr/releases/tag/v0.3.0"/>
    <title>Völundr v0.3.0</title>
    <content type="html">&lt;h3&gt;Added&lt;/h3&gt;&lt;ul&gt;&lt;li&gt;Desktop GUI&lt;/li&gt;&lt;/ul&gt;</content>
  </entry>
</feed>"""
            parsed = parse_releases_atom_xml(sample_atom, current_version="0.2.0")
            self.assertIsNotNone(parsed)
            assert parsed is not None
            self.assertTrue(parsed.update_available)
            self.assertEqual(parsed.latest_version, "0.3.0")
            self.assertTrue(parsed.release_notes_is_html)
            self.assertIn("Desktop GUI", parsed.release_notes)

            import urllib.error

            clear_update_cache()
            try:
                rate_err = urllib.error.HTTPError(
                    "https://api.github.com/repos/YoungLordAce/volundr/releases/latest",
                    403,
                    "rate limit exceeded",
                    hdrs=None,
                    fp=None,
                )
                with (
                    patch("urllib.request.urlopen", side_effect=rate_err),
                    patch("src.gui.updater._check_via_atom_feed", return_value=parsed),
                ):
                    fallback_res = check_for_updates(current_version="0.2.0", bypass_cache=True)
                self.assertIsNone(fallback_res.error)
                self.assertTrue(fallback_res.update_available)
                self.assertEqual(fallback_res.latest_version, "0.3.0")
            finally:
                clear_update_cache()

    def test_cli_gui_command_prints_helpful_message_when_pyside6_missing(self) -> None:
        stderr_buf = io.StringIO()
        with patch("main._has_module", return_value=False), redirect_stderr(stderr_buf):
            rc = cli_main.main(["gui"])

        self.assertEqual(rc, 1)
        err_text = stderr_buf.getvalue()
        self.assertIn("PySide6", err_text)
        self.assertIn("requirements-gui.txt", err_text)

    def test_runner_handles_windowless_pythonw_none_stdout(self) -> None:
        """Under Windows `pythonw.exe`, `sys.stdout` is None; `run_streaming` must not crash on `.isatty()`."""
        import sys

        with patch.object(sys, "stdout", None):
            self.assertFalse(_stdout_is_tty())
            run_streaming([sys.executable, "-c", "print('ok')"], "pythonw smoke test")

    def test_linux_desktop_entry_shortcuts_and_launcher_script(self) -> None:
        """Verify Freedesktop `.desktop` shortcut generation and LF-only `start_volundr.sh`."""
        from src.shortcuts import create_linux_desktop_entry, create_volundr_shortcuts

        # Verify repo-root start_volundr.sh uses strict LF line endings for Linux execution
        launcher_sh = PROJECT_ROOT / "start_volundr.sh"
        self.assertTrue(launcher_sh.is_file())
        raw_sh = launcher_sh.read_bytes()
        self.assertNotIn(b"\r", raw_sh)
        self.assertTrue(raw_sh.startswith(b"#!/usr/bin/env bash\n"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "My Volundr"
            (root / ".venv" / "bin").mkdir(parents=True)
            (root / ".venv" / "bin" / "python").write_text("#!/bin/sh\n", encoding="utf-8")
            (root / "main.py").write_text("# entry\n", encoding="utf-8")
            (root / "docs" / "assets").mkdir(parents=True)
            (root / "docs" / "assets" / "logo.svg").write_text("<svg/>", encoding="utf-8")

            desktop_file = Path(tmp) / "out" / "volundr.desktop"
            written = create_linux_desktop_entry(root, desktop_file)
            self.assertEqual(written, desktop_file.resolve())
            raw_desktop = written.read_bytes()
            self.assertNotIn(b"\r", raw_desktop)
            text = raw_desktop.decode("utf-8")
            self.assertIn("[Desktop Entry]", text)
            self.assertIn("Name=Völundr", text)
            self.assertIn("StartupWMClass=volundr", text)
            self.assertIn("Categories=Game;Utility;", text)
            self.assertIn("logo.svg", text)
            self.assertIn('main.py" gui', text)

            # Simulate Linux shortcut creation with XDG_DATA_HOME and optional Desktop dir
            fake_home = Path(tmp) / "home"
            fake_home.mkdir()
            fake_xdg = Path(tmp) / "xdg_data"
            with (
                patch("src.shortcuts.sys.platform", "linux"),
                patch("src.shortcuts.Path.home", return_value=fake_home),
                patch.dict(os.environ, {"XDG_DATA_HOME": str(fake_xdg), "XDG_DESKTOP_DIR": ""}, clear=False),
            ):
                # Without ~/Desktop, only Application Menu entry is created
                created_no_desk = create_volundr_shortcuts(root, desktop=True, start_menu=True, local_folder=False)
                self.assertEqual(len(created_no_desk), 1)
                self.assertEqual(created_no_desk[0], (fake_xdg / "applications" / "volundr.desktop").resolve())

                # Once ~/Desktop exists, both Application Menu and Desktop entries are created
                (fake_home / "Desktop").mkdir()
                created_with_desk = create_volundr_shortcuts(root, desktop=True, start_menu=True, local_folder=False)
                self.assertEqual(len(created_with_desk), 2)
                self.assertIn((fake_home / "Desktop" / "Volundr.desktop").resolve(), created_with_desk)

    @unittest.skipUnless(has_module("PySide6"), "Requires optional PySide6")
    def test_pyside6_main_window_offscreen_smoke(self) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from src.gui.app import VolundrMainWindow
        from src.gui.dialogs import AdvancedSettingsDialog, UpdateDialog
        from src.gui.keys_panel import KeysManagerDialog
        from src.gui.setup_wizard import SetupWizardDialog, detect_tool_install_status
        from src.gui.theme import build_app_icon
        from src.gui.updater import UpdateCheckResult

        app = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.toml"
            cfg_file.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")
            lib_dir = root / "library"
            lib_dir.mkdir()
            save_basic_settings(
                cfg_file,
                "windows" if os.name == "nt" else "linux",
                watch_dir=str(root / "drop"),
                library_root=str(lib_dir),
                post_process_action="move",
            )
            cfg = load_config(cfg_file)

            icon_app = build_app_icon(watching=None)
            icon_on = build_app_icon(watching=True)
            icon_off = build_app_icon(watching=False)
            self.assertFalse(icon_app.isNull())
            self.assertFalse(icon_on.isNull())
            self.assertFalse(icon_off.isNull())
            self.assertGreaterEqual(len(icon_app.availableSizes()), 4)

            ini_file = root / "ui_prefs.ini"
            isolated_settings = QSettings(str(ini_file), QSettings.Format.IniFormat)

            # Patch background threads & isolate QSettings so tests never touch host prefs or network
            with (
                patch.object(VolundrMainWindow, "refresh_doctor", lambda self: None),
                patch.object(VolundrMainWindow, "_check_updates_silently", lambda self: None),
                patch("src.gui.app.QSettings", return_value=isolated_settings),
            ):
                # Default launch (`auto_watch=None`) must start Paused unless enabled in Settings
                win = VolundrMainWindow(cfg, auto_watch=None)
                try:
                    self.assertEqual(win._tabs.count(), 6)
                    self.assertEqual(win._tabs.tabText(1), "Custom Forge")
                    self.assertEqual(win._tabs.tabText(4), "Tools && Keys")
                    self.assertEqual(win._edit_library_root.text(), str(lib_dir))
                    self.assertFalse(win._watching)
                    self.assertFalse(win._chk_auto_watch.isChecked())
                    self.assertEqual(win._status_indicator.text(), "Paused")

                    # Verify Mod Sync tab defaults to Switch + `_mods` and persists custom folder per system
                    mt = win._mod_sync_tab
                    self.assertTrue(mt._edit_dest.text().endswith("_mods"))
                    self.assertFalse(mt._btn_reset_dest.isEnabled())
                    self.assertEqual(mt._edit_repo.text(), "Fl4sh9174/Switch-Emulator-Ultrawide-FPS-Mods")
                    self.assertFalse(mt._chk_skip_ultrawide.isChecked())
                    mt._chk_skip_ultrawide.setChecked(True)
                    self.assertTrue(
                        VolundrMainWindow._read_bool_setting(isolated_settings, "mod_sync/skip_ultrawide", False)
                    )
                    custom_sw_dest = str(root / "custom_eden_load")
                    mt._edit_dest.setText(custom_sw_dest)
                    mt._on_dest_edited(custom_sw_dest)
                    self.assertTrue(mt._btn_reset_dest.isEnabled())
                    mt._combo_system.setCurrentIndex(1)  # Nintendo 3DS keeps its own default `_mods`
                    self.assertEqual(mt._edit_repo.text(), "Reshiban/60FPS-AR-CHEATS-3DS")
                    self.assertIn("3ds", mt._edit_dest.text().lower())
                    self.assertFalse(mt._btn_reset_dest.isEnabled())
                    mt._combo_system.setCurrentIndex(0)  # Back to Switch restores saved custom path
                    self.assertEqual(mt._edit_dest.text(), custom_sw_dest)
                    self.assertTrue(mt._btn_reset_dest.isEnabled())
                    mt._reset_default_destination()
                    self.assertTrue(mt._edit_dest.text().endswith("_mods"))
                    self.assertFalse(mt._btn_reset_dest.isEnabled())

                    # Verify ROM Patcher tab constructs cleanly, toggles destination & (Patched) option
                    self.assertTrue(win._patcher_tab._radio_forge.isChecked())
                    self.assertFalse(win._patcher_tab._chk_append_patched.isChecked())
                    win._patcher_tab._edit_rom.setText(str(root / "Kingdom Hearts Final Mix.chd"))
                    self.assertEqual(
                        win._patcher_tab._edit_output_name.text(),
                        "Kingdom Hearts Final Mix",
                    )
                    win._patcher_tab._chk_append_patched.setChecked(True)
                    self.assertEqual(
                        win._patcher_tab._edit_output_name.text(),
                        "Kingdom Hearts Final Mix (Patched)",
                    )
                    self.assertTrue(
                        VolundrMainWindow._read_bool_setting(isolated_settings, "patcher/append_patched_tag", False)
                    )
                    win._patcher_tab._chk_append_patched.setChecked(False)
                    self.assertEqual(
                        win._patcher_tab._edit_output_name.text(),
                        "Kingdom Hearts Final Mix",
                    )
                    win._patcher_tab._radio_save.setChecked(True)
                    self.assertEqual(win._patcher_tab._btn_apply.text(), "Save Patched ROM")
                    win._patcher_tab._radio_forge.setChecked(True)
                    self.assertEqual(win._patcher_tab._btn_apply.text(), "Forge Patched ROM")

                    # Verify auto-watch & tray preferences persist cleanly across restarts
                    win._chk_auto_watch.setChecked(True)
                    self.assertTrue(
                        VolundrMainWindow._read_bool_setting(isolated_settings, "ui/auto_watch_on_launch", False)
                    )
                    if win._tray is not None:
                        win._chk_min_to_tray.setChecked(False)
                        self.assertFalse(
                            VolundrMainWindow._read_bool_setting(isolated_settings, "ui/minimize_to_tray", True)
                        )
                    else:
                        self.assertFalse(win._chk_min_to_tray.isEnabled())
                        self.assertFalse(win._chk_min_to_tray.isChecked())
                        self.assertIn("unavailable", win._chk_min_to_tray.text().lower())

                    # Deterministically verify tray-unavailable fallback without overwriting saved QSettings
                    isolated_settings.setValue("ui/minimize_to_tray", True)
                    isolated_settings.sync()
                    from PySide6.QtWidgets import QSystemTrayIcon

                    with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
                        no_tray_win = VolundrMainWindow(cfg, auto_watch=False)
                        try:
                            self.assertIsNone(no_tray_win._tray)
                            self.assertFalse(no_tray_win._chk_min_to_tray.isEnabled())
                            self.assertFalse(no_tray_win._chk_min_to_tray.isChecked())
                            self.assertIn("unavailable", no_tray_win._chk_min_to_tray.text().lower())
                            no_tray_win._save_ui_preferences()
                            self.assertTrue(
                                VolundrMainWindow._read_bool_setting(
                                    isolated_settings, "ui/minimize_to_tray", False
                                )
                            )
                        finally:
                            no_tray_win._quitting = True
                            no_tray_win._shutdown_cleanup()
                            no_tray_win.close()
                            app.processEvents()

                    # Verify outcome slot populates results table & activity log
                    outcome = RoutingOutcome(
                        source_path=root / "drop" / "Castlevania.zip",
                        routed_files=(lib_dir / "psx" / "Castlevania.chd",),
                        post_action_taken="moved source",
                    )
                    win._on_outcome_received(outcome)
                    self.assertEqual(win._results_table.rowCount(), 1)
                    self.assertEqual(win._results_table.item(0, 2).text(), "FORGED")

                    action_outcome = RoutingOutcome(
                        source_path=root / "drop" / "Game (eShop).cia",
                        routed_files=(lib_dir / "3ds" / "_cia_install" / "Game (eShop).cia",),
                        post_action_taken="moved source",
                        user_notices=("Not a bad dump! Add 3DS keys.",),
                        action_required=True,
                    )
                    win._on_outcome_received(action_outcome)
                    self.assertEqual(win._results_table.item(0, 2).text(), "ACTION NEEDED")
                    win._append_log("ℹ Tip: Vita3K reminder <test> & verify")
                    log_html = win._log_view.document().toHtml()
                    self.assertIn("#7dd3fc", log_html)
                    self.assertIn("#fbbf24", log_html)
                    self.assertIn("#4ade80", log_html)
                    self.assertIn("&lt;test&gt;", log_html)

                    # Verify Copy Log button copies plain log text & handles empty state cleanly
                    self.assertEqual(win._btn_copy_log.text(), "Copy Log")
                    win._copy_log()
                    self.assertEqual(win._btn_copy_log.text(), "Copied ✓")
                    self.assertIn("Vita3K reminder", QApplication.clipboard().text())
                    win._reset_copy_log_button()
                    self.assertEqual(win._btn_copy_log.text(), "Copy Log")
                    win._clear_log()
                    win._copy_log()
                    self.assertEqual(win._btn_copy_log.text(), "Log Empty")
                    win._reset_copy_log_button()

                    # Verify Forge & Activity tab accepts drag-and-drop & forges external ROMs without deleting originals
                    from src.gui.app import _normalize_dropped_paths

                    self.assertTrue(win._watch_tab.acceptDrops())
                    self.assertFalse(win._results_table.acceptDrops())
                    self.assertFalse(win._log_view.acceptDrops())

                    ext_dir = root / "downloads"
                    ext_dir.mkdir()
                    ext_nes = ext_dir / "Super Mario Bros.nes"
                    ext_nes.write_bytes(b"NES\x1a\x02\x01\x01\x00" + b"\x00" * 32)
                    # Companion track dragged alongside its `.cue` collapses to the `.cue`
                    cue_p = ext_dir / "Game.cue"
                    bin_p = ext_dir / "Game.bin"
                    bin_p.write_bytes(b"\x00" * 64)
                    cue_p.write_text('FILE "Game.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n', encoding="utf-8")
                    self.assertEqual(_normalize_dropped_paths([cue_p, bin_p]), [cue_p.resolve()])

                    win.handle_dropped_paths([ext_nes])
                    if win._drop_worker_thread is not None:
                        win._drop_worker_thread.join(timeout=10.0)
                    app.processEvents()
                    self.assertTrue((lib_dir / "nes" / "Super Mario Bros.nes").is_file())
                    # Original outside drop/ must remain untouched!
                    self.assertTrue(ext_nes.is_file())
                    self.assertEqual(win._results_table.item(0, 2).text(), "FORGED")

                    # Verify live FORGING... row updates in-place on completion without duplicating rows
                    rows_before = win._results_table.rowCount()
                    win._on_job_started("InProgressTest.nes", "Forging in progress...")
                    self.assertEqual(win._results_table.rowCount(), rows_before + 1)
                    self.assertEqual(win._results_table.item(0, 2).text(), "FORGING...")
                    win._on_outcome_received(
                        RoutingOutcome(
                            source_path=ext_dir / "InProgressTest.nes",
                            routed_files=(lib_dir / "nes" / "InProgressTest.nes",),
                            post_action_taken="kept source (--keep-source)",
                        )
                    )
                    self.assertEqual(win._results_table.rowCount(), rows_before + 1)
                    self.assertEqual(win._results_table.item(0, 2).text(), "FORGED")

                    # Verify dropping a multi-game `roms/` folder with `.nomedia` & `._*` expands into per-game rows
                    roms_pack = root / "roms"
                    (roms_pack / "nes").mkdir(parents=True)
                    (roms_pack / "nes" / ".nomedia").write_bytes(b"")
                    (roms_pack / "nes" / "._Contra.nes").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 32)
                    (roms_pack / "nes" / "gamelist.xml").write_text("<gameList/>", encoding="utf-8")
                    (roms_pack / "nes" / "Contra.nes").write_bytes(b"NES\x1a\x02\x01\x01\x00" + b"\x00" * 32)
                    (roms_pack / "nes" / "Mega Man.nes").write_bytes(b"NES\x1a\x02\x01\x01\x00" + b"\x00" * 32)
                    rows_before_pack = win._results_table.rowCount()
                    win.handle_dropped_paths([roms_pack])
                    if win._drop_worker_thread is not None:
                        win._drop_worker_thread.join(timeout=10.0)
                    app.processEvents()
                    self.assertTrue((lib_dir / "nes" / "Contra.nes").is_file())
                    self.assertTrue((lib_dir / "nes" / "Mega Man.nes").is_file())
                    self.assertTrue((roms_pack / "nes" / "Contra.nes").is_file())
                    # Each game in the dropped `roms/` folder gets its own Recent Activity row
                    self.assertEqual(win._results_table.rowCount(), rows_before_pack + 2)
                    self.assertEqual(win._results_table.item(0, 2).text(), "FORGED")
                    self.assertEqual(win._results_table.item(1, 2).text(), "FORGED")

                    # Verify Settings tab live overlap warning shows when watch_dir overlaps library_root
                    self.assertTrue(win._lbl_overlap_warning.isHidden())
                    win._edit_watch_dir.setText(str(lib_dir))
                    self.assertFalse(win._lbl_overlap_warning.isHidden())
                    self.assertIn("watch_dir", win._lbl_overlap_warning.text())
                    win._edit_watch_dir.setText(str(root / "drop"))
                    self.assertTrue(win._lbl_overlap_warning.isHidden())

                    # Verify KeysManagerDialog constructs with all 4 scrollable key/license slots
                    from PySide6.QtCore import QRect
                    from PySide6.QtWidgets import QScrollArea
                    from src.gui.theme import fit_window_to_screen

                    kdlg = KeysManagerDialog(cfg_file, platform_key=cfg.platform_key, parent=win)
                    self.assertEqual(len(kdlg.panel._slot_widgets), 5)
                    self.assertIsInstance(kdlg.panel._slots_scroll, QScrollArea)
                    kdlg.close()

                    # Verify CustomForgeTab, watcher lockout, and Forge & Activity progress + session summary
                    self.assertIsNotNone(win._custom_forge_tab)
                    self.assertTrue(win._custom_forge_tab.current_options().preserve_filenames)
                    win._on_forge_progress_updated({
                        "active": True,
                        "current_index": 1,
                        "total_items": 2,
                        "current_label": "Demo.iso",
                        "tool_detail": "chdman 50%",
                        "overall_percent": 25.0,
                    })
                    self.assertFalse(win._forge_progress_wrap.isHidden())
                    win._on_forge_progress_updated({"active": False})
                    self.assertTrue(win._forge_progress_wrap.isHidden())
                    win._on_custom_forge_busy_changed(True)
                    self.assertTrue(win._custom_forge_busy)
                    self.assertFalse(win._btn_toggle_watch.isEnabled())
                    self.assertFalse(win._btn_scan.isEnabled())
                    win._on_custom_forge_busy_changed(False)
                    self.assertFalse(win._custom_forge_busy)
                    self.assertTrue(win._btn_toggle_watch.isEnabled())
                    win._reset_session_summary()
                    self.assertIn("0 forged", win._lbl_session_summary.text())

                    # Verify fit_window_to_screen clamps window & minimum size on compact/HiDPI-scaled displays
                    class _TinyScreen:
                        def availableGeometry(self) -> QRect:  # noqa: N802
                            return QRect(0, 0, 1024, 600)

                    from PySide6.QtWidgets import QWidget

                    probe_win = QWidget()
                    with patch.object(probe_win, "screen", return_value=_TinyScreen()):
                        fit_window_to_screen(probe_win, 1080, 780, min_w=900, min_h=680)
                    self.assertLessEqual(probe_win.width(), int(1024 * 0.90))
                    self.assertLessEqual(probe_win.height(), int(600 * 0.90))
                    self.assertLessEqual(probe_win.minimumHeight(), int(600 * 0.90))
                    probe_win.close()

                    # Verify doctor slot renders OK/WARN/FAIL rows cleanly
                    win._on_doctor_finished([
                        ("Runtime", "Python 3.11+", "OK", "3.14"),
                        ("Binaries", "DolphinTool", "WARN", "Not found"),
                    ])
                    self.assertEqual(win._doctor_table.rowCount(), 2)
                    self.assertIn("1 OK", win._doctor_summary.text())

                    # Verify AdvancedSettingsDialog constructs & saves cleanly
                    adv = AdvancedSettingsDialog(cfg, parent=win)
                    adv._spin_pbp_lvl.setValue(8)
                    adv._on_save()
                    self.assertEqual(load_config(cfg_file).conversion.psx_pbp_compression_level, 8)

                    # Verify UpdateDialog renders Markdown and uses clean "Update" button label
                    with patch.object(UpdateDialog, "start_check", lambda self: None):
                        upd = UpdateDialog(root, parent=win)
                        upd._on_check_done(
                            UpdateCheckResult(
                                current_version="0.2.0",
                                latest_version="0.2.0",
                                update_available=False,
                                release_url="https://github.com/YoungLordAce/volundr/releases/tag/v0.2.0",
                                release_title="v0.2.0",
                                release_notes="### Added\n- **Guided Setup** (`setup_volundr.py`)",
                            )
                        )
                        self.assertEqual(upd._btn_update.text(), "Update")
                        self.assertFalse(upd._btn_update.isEnabled())
                        html = upd._notes_view.toHtml()
                        self.assertIn("Guided Setup", html)
                        self.assertNotIn("### Added", html)
                        upd.close()

                    # Verify SetupWizardDialog constructs, inspects tool status, and navigates cleanly
                    tool_map = detect_tool_install_status(root, cfg.platform_key)
                    self.assertIn("7z", tool_map)
                    self.assertIn("wiiu", tool_map)

                    # Verify Linux tool status detection recognizes `./tools/` binaries & marks `nsz`-only partial
                    lin_root = root / "lin_probe"
                    (lin_root / "tools" / "wiiu").mkdir(parents=True)
                    (lin_root / "tools" / "psvita").mkdir(parents=True)
                    (lin_root / "tools" / "dolphin").mkdir(parents=True)
                    (lin_root / ".venv" / "bin").mkdir(parents=True)
                    (lin_root / "tools" / "wiiu" / "zarchive").write_bytes(b"\x7fELF")
                    (lin_root / "tools" / "wiiu" / "cdecrypt").write_bytes(b"\x7fELF")
                    (lin_root / "tools" / "psvita" / "pkg2zip").write_bytes(b"\x7fELF")
                    (lin_root / "tools" / "dolphin" / "dolphin-tool").write_bytes(b"\x7fELF")
                    (lin_root / ".venv" / "bin" / "nsz").write_bytes(b"#!/bin/sh\n")
                    with patch("src.gui.setup_wizard.shutil.which", return_value=None):
                        lin_status = detect_tool_install_status(lin_root, "linux")
                    self.assertEqual(lin_status["wiiu"][0], "installed")
                    self.assertEqual(lin_status["psvita"][0], "installed")
                    self.assertEqual(lin_status["dolphin"][0], "installed")
                    self.assertEqual(lin_status["switch"], ("partial", "nsz only — no .xci merge"))
                    (lin_root / "tools" / "nscb" / "ztools").mkdir(parents=True)
                    (lin_root / "tools" / "nscb" / "ztools" / "squirrel").write_bytes(b"\x7fELF")
                    with patch("src.gui.setup_wizard.shutil.which", return_value=None):
                        lin_status2 = detect_tool_install_status(lin_root, "linux")
                    self.assertEqual(lin_status2["switch"], ("installed", "Installed (squirrel)"))
                    wiz = SetupWizardDialog(cfg_file, is_first_run=False, parent=win)
                    self.assertEqual(wiz._edit_library_root.text(), str(lib_dir))
                    self.assertEqual(wiz._stack.currentIndex(), 0)
                    wiz._go_next()
                    self.assertEqual(wiz._stack.currentIndex(), 1)
                    wiz._set_all_tool_checks(False)
                    wiz._chk_python_deps.setChecked(False)
                    self.assertEqual(wiz.selected_tool_ids(), [])
                    self.assertEqual(wiz._btn_next.text(), "Next")
                    # Clicking Next with nothing selected skips Step 3 straight to Step 4
                    wiz._go_next()
                    self.assertEqual(wiz._stack.currentIndex(), 3)
                    wiz._go_back()
                    self.assertEqual(wiz._stack.currentIndex(), 1)
                    wiz._set_all_tool_checks(True)
                    self.assertEqual(wiz._btn_next.text(), "Run Setup")
                    wiz.close()

                    if sys.platform == "win32":
                        from src.shortcuts import create_windows_shortcut
                        test_lnk = create_windows_shortcut(PROJECT_ROOT, root / "Volundr.lnk")
                        self.assertTrue(test_lnk.is_file())
                        self.assertGreater(test_lnk.stat().st_size, 100)
                finally:
                    win._quitting = True
                    win._shutdown_cleanup()
                    win.close()
                    app.processEvents()


if __name__ == "__main__":
    unittest.main()
