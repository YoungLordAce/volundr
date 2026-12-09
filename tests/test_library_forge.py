"""Unit tests for Custom Forge (`src/library_forge.py`) and `RoutingOutcome` size telemetry."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile

from src.config_loader import load_config
from src.constants import is_library_ignored_dir, is_library_ignored_file
from src.library_forge import (
    CustomForgeOptions,
    OriginalFilePolicy,
    estimate_disk_space,
    execute_custom_forge,
    replan_items,
    scan_library,
)
from src.models import ConversionArtifact
from src.router import ingest_target

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


def _make_valid_gba_rom(title: str = "TESTGAME") -> bytes:
    rom = bytearray(0x200)
    rom[0xA0:0xAC] = title.encode("ascii")[:12].ljust(12, b"\x00")
    rom[0xB2] = 0x96
    chk = 0
    for b in rom[0xA0:0xBD]:
        chk = (chk - b) & 0xFF
    rom[0xBD] = (chk - 0x19) & 0xFF
    return bytes(rom)


def _make_valid_smd_rom() -> bytes:
    """Create a minimal interleaved Sega Genesis `.smd` ROM (512-byte header + 16 KiB block)."""
    header = bytearray(512)
    header[8] = 0xAA
    header[9] = 0xBB
    header[10] = 0x06
    linear = bytearray(16384)
    linear[0x100:0x110] = b"SEGA GENESIS    "
    # Interleave: odd bytes first half (8192), even bytes second half (8192)
    odd = linear[1::2]
    even = linear[0::2]
    return bytes(header) + bytes(odd) + bytes(even)


class TestLibraryForge(unittest.TestCase):
    def _make_config(self, root: Path):
        cfg = load_config(EXAMPLE_CONFIG, apply_env=False)
        lib = root / "library"
        lib.mkdir(parents=True, exist_ok=True)
        paths = replace(
            cfg.paths,
            project_root=root,
            watch_dir=root / "drop",
            staging_dir=root / ".staging",
            processed_dir=root / "processed",
            quarantine_dir=root / "quarantine",
            library_root=lib,
        )
        return replace(cfg, paths=paths)

    def test_library_ignore_rules(self) -> None:
        self.assertTrue(is_library_ignored_dir(Path("media")))
        self.assertTrue(is_library_ignored_dir(Path("saves")))
        self.assertTrue(is_library_ignored_dir(Path("custom_forge_backups")))
        self.assertTrue(is_library_ignored_dir(Path(".git")))
        self.assertFalse(is_library_ignored_dir(Path("ps2")))

        self.assertTrue(is_library_ignored_file(Path("game.srm")))
        self.assertTrue(is_library_ignored_file(Path("game.sav")))
        self.assertTrue(is_library_ignored_file(Path("gamelist.xml")))
        self.assertTrue(is_library_ignored_file(Path("game.m3u")))
        self.assertTrue(is_library_ignored_file(Path(".nomedia")))
        self.assertFalse(is_library_ignored_file(Path("Silent Hill 2 (USA).iso")))

    def test_scan_skips_ignored_dirs_and_flags_multi_rom_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root)
            lib = cfg.paths.library_root

            # Ignored media/saves + metadata files
            (lib / "media").mkdir()
            (lib / "media" / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (lib / "saves").mkdir()
            (lib / "saves" / "game.srm").write_bytes(b"\x00" * 64)
            (lib / "gamelist.xml").write_text("<gameList/>", encoding="utf-8")

            # Actionable .smd -> .md in genesis/
            gen_dir = lib / "genesis"
            gen_dir.mkdir()
            (gen_dir / "Sonic (USA).smd").write_bytes(_make_valid_smd_rom())

            # Multi-ROM archive (2 GBA ROMs) -> must be skipped for safety
            gba_dir = lib / "gba"
            gba_dir.mkdir()
            multi_zip = gba_dir / "TwoGames.zip"
            with zipfile.ZipFile(multi_zip, "w") as zf:
                zf.writestr("GameA.gba", _make_valid_gba_rom("GAMEA"))
                zf.writestr("GameB.gba", _make_valid_gba_rom("GAMEB"))

            # Single-game archive -> actionable when process_archives=True
            single_zip = gba_dir / "Metroid (USA).zip"
            with zipfile.ZipFile(single_zip, "w") as zf:
                zf.writestr("Metroid (USA).gba", _make_valid_gba_rom("METROID"))

            # Already-forged Vita3K .zip (contains <TitleID>/sce_sys/param.sfo) -> must be optimal!
            vita_dir = lib / "psvita"
            vita_dir.mkdir()
            vita_zip = vita_dir / "Borderlands 2 [PCSE00383] [v01.00].zip"
            with zipfile.ZipFile(vita_zip, "w") as zf:
                zf.writestr("PCSE00383/sce_sys/param.sfo", b"\x00PSF" + b"\x00" * 32)
                zf.writestr("PCSE00383/eboot.bin", b"SCE\x00" + b"\x00" * 32)

            # Switch Mods/exefs folder with mod zips -> must be pruned / ignored!
            sw_mods = lib / "switch" / "Mods" / "exefs"
            sw_mods.mkdir(parents=True)
            with zipfile.ZipFile(sw_mods / "stable-60fps-v2.zip", "w") as zf:
                zf.writestr("exefs/1234.pchtxt", b"@nsobid-1234\n")

            scan = scan_library(lib, cfg, CustomForgeOptions())
            by_name = {it.display_name: it for it in scan.items}

            self.assertNotIn("cover.png", by_name)
            self.assertNotIn("game.srm", by_name)
            self.assertNotIn("gamelist.xml", by_name)
            self.assertNotIn("stable-60fps-v2.zip", by_name)

            self.assertEqual(by_name["Borderlands 2 [PCSE00383] [v01.00].zip"].status, "optimal")
            self.assertEqual(by_name["Sonic (USA).smd"].status, "actionable")
            self.assertEqual(by_name["Sonic (USA).smd"].planned_output_names, ("Sonic (USA).md",))
            self.assertEqual(by_name["TwoGames.zip"].status, "skipped")
            self.assertIn("multiple ROMs", by_name["TwoGames.zip"].skip_reason)
            self.assertEqual(by_name["Metroid (USA).zip"].status, "actionable")

            # In-memory replan with process_archives=False disables single_zip without disk re-walk
            replanned = replan_items(scan, cfg, CustomForgeOptions(process_archives=False))
            rp_map = {it.display_name: it for it in replanned.items}
            self.assertEqual(rp_map["Metroid (USA).zip"].status, "skipped")
            self.assertEqual(rp_map["Sonic (USA).smd"].status, "actionable")

    def test_execute_backup_delete_keep_and_manifest_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root)
            lib = cfg.paths.library_root
            gen_dir = lib / "genesis"
            gen_dir.mkdir()
            smd_file = gen_dir / "Streets of Rage [Custom Tag].smd"
            smd_file.write_bytes(_make_valid_smd_rom())

            # 1. BACKUP policy preserves original filename stem & writes manifest.json
            opts_backup = CustomForgeOptions(original_policy=OriginalFilePolicy.BACKUP, preserve_filenames=True)
            scan = scan_library(lib, cfg, opts_backup)
            actionable = [it for it in scan.items if it.status == "actionable"]
            self.assertEqual(len(actionable), 1)

            res = execute_custom_forge(actionable, lib, cfg, opts_backup)
            self.assertEqual(res.forged_count, 1)
            self.assertEqual(res.failed_count, 0)
            self.assertTrue((gen_dir / "Streets of Rage [Custom Tag].md").is_file())
            self.assertFalse(smd_file.exists())
            self.assertIsNotNone(res.backup_dir)
            self.assertIsNotNone(res.manifest_path)
            self.assertTrue(res.manifest_path.is_file())
            manifest = json.loads(res.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["entries"]), 1)
            self.assertTrue((res.backup_dir / "genesis" / "Streets of Rage [Custom Tag].smd").is_file())

            # 2. DELETE policy removes original immediately after verified commit
            smd2 = gen_dir / "Altered Beast.smd"
            smd2.write_bytes(_make_valid_smd_rom())
            opts_del = CustomForgeOptions(original_policy=OriginalFilePolicy.DELETE)
            scan2 = scan_library(lib, cfg, opts_del)
            act2 = [it for it in scan2.items if it.display_name == "Altered Beast.smd"]
            res2 = execute_custom_forge(act2, lib, cfg, opts_del)
            self.assertEqual(res2.forged_count, 1)
            self.assertTrue((gen_dir / "Altered Beast.md").is_file())
            self.assertFalse(smd2.exists())
            self.assertIsNone(res2.backup_dir)

            # 3. KEEP policy leaves original alongside for distinct filename
            smd3 = gen_dir / "Golden Axe.smd"
            smd3.write_bytes(_make_valid_smd_rom())
            opts_keep = CustomForgeOptions(original_policy=OriginalFilePolicy.KEEP)
            scan3 = scan_library(lib, cfg, opts_keep)
            act3 = [it for it in scan3.items if it.display_name == "Golden Axe.smd"]
            res3 = execute_custom_forge(act3, lib, cfg, opts_keep)
            self.assertEqual(res3.forged_count, 1)
            self.assertTrue((gen_dir / "Golden Axe.md").is_file())
            self.assertTrue(smd3.exists())

    def test_same_filename_transform_backs_up_under_keep_and_error_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root)
            lib = cfg.paths.library_root
            pce_dir = lib / "pcengine"
            pce_dir.mkdir()
            # 512-byte headered .pce ROM (8192 + 512 bytes) with strip_pce_header=True -> same filename `.pce`
            pce_file = pce_dir / "Bonk.pce"
            pce_file.write_bytes(b"\x00" * 512 + b"\x42" * 8192)
            cfg = replace(cfg, conversion=replace(cfg.conversion, strip_pce_header=True))

            opts_keep = CustomForgeOptions(original_policy=OriginalFilePolicy.KEEP)
            scan = scan_library(lib, cfg, opts_keep)
            act = [it for it in scan.items if it.display_name == "Bonk.pce"]
            self.assertEqual(len(act), 1)
            self.assertTrue(act[0].same_filename_transform)

            res = execute_custom_forge(act, lib, cfg, opts_keep)
            self.assertEqual(res.forged_count, 1)
            self.assertEqual(pce_file.stat().st_size, 8192)
            # Same-filename transform under KEEP routes original to backup folder instead of .orig clutter
            self.assertIsNotNone(res.backup_dir)
            self.assertTrue((res.backup_dir / "pcengine" / "Bonk.pce").is_file())
            self.assertFalse((pce_dir / "Bonk.pce.orig").exists())

            # Cancellation test
            cancel_evt = threading.Event()
            cancel_evt.set()
            res_cancel = execute_custom_forge(act, lib, cfg, opts_keep, cancel_event=cancel_evt)
            self.assertTrue(res_cancel.cancelled)
            self.assertEqual(res_cancel.cancelled_count, 1)
            self.assertEqual(res_cancel.forged_count, 0)

    def test_disk_space_warning_and_routing_outcome_size_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root)
            lib = cfg.paths.library_root
            drop = cfg.paths.watch_dir
            drop.mkdir(parents=True, exist_ok=True)
            rom = drop / "Test.gba"
            rom.write_bytes(_make_valid_gba_rom("TELEMETRY"))

            outcome = ingest_target(rom, cfg, dry_run=False, keep_source=True)
            self.assertEqual(len(outcome.routed_files), 1)
            self.assertEqual(outcome.source_bytes, rom.stat().st_size)
            self.assertEqual(outcome.output_bytes, outcome.routed_files[0].stat().st_size)

            # Tight space warning test
            from collections import namedtuple
            _Usage = namedtuple("usage", ["total", "used", "free"])
            gen_dir = lib / "genesis"
            gen_dir.mkdir(parents=True, exist_ok=True)
            (gen_dir / "Game.smd").write_bytes(_make_valid_smd_rom())
            scan = scan_library(lib, cfg, CustomForgeOptions())
            act = [it for it in scan.items if it.status == "actionable"]
            with patch("src.library_forge.shutil.disk_usage", return_value=_Usage(1000, 999, 1)):
                est = estimate_disk_space(act, lib, cfg, CustomForgeOptions())
            self.assertFalse(est.space_ok)
            self.assertIsNotNone(est.warning_message)


if __name__ == "__main__":
    unittest.main()
