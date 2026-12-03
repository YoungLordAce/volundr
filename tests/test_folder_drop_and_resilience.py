"""Tests for metadata filtering, 0-byte quarantine, per-item resilience, path overlap guards, and folder drop expansion."""

from __future__ import annotations

from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from src.config_loader import (
    ConfigError,
    check_watch_library_overlap,
    load_config,
    save_basic_settings,
)
from src.constants import is_ignored_metadata_file, is_ignored_metadata_name
from src.converter import ConversionError, convert_identified_item
from src.identifier import find_structured_game_roots, identify_directory
from src.models import (
    ArchivePolicy,
    BinaryPaths,
    ConversionSettings,
    GeneralSettings,
    PathSettings,
    PipelineConfig,
    PostProcessAction,
    SystemConfig,
)
from src.router import (
    RoutingError,
    atomic_copy_to_destination,
    ingest_target,
    route_to_quarantine,
)
from src.watcher import PipelineWatcher, expand_dropped_paths, scan_watch_dir_once

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


def _make_config(
    root: Path,
    *,
    post_action: PostProcessAction = PostProcessAction.MOVE,
) -> PipelineConfig:
    drop = root / "drop"
    staging = root / ".staging"
    processed = root / "processed"
    quarantine = root / "quarantine"
    library = root / "library"
    for d in (drop, staging, processed, quarantine, library):
        d.mkdir(parents=True, exist_ok=True)

    return PipelineConfig(
        config_path=root / "config.toml",
        platform_key="windows",
        general=GeneralSettings(
            post_process_action=post_action,
            stability_poll_seconds=0.05,
            stability_checks_required=1,
            min_free_staging_gb=0.0,
        ),
        paths=PathSettings(
            project_root=root,
            watch_dir=drop,
            staging_dir=staging,
            processed_dir=processed,
            quarantine_dir=quarantine,
            library_root=library,
            raw_library_root=str(library),
        ),
        binaries=BinaryPaths(
            seven_zip=None,
            chdman=None,
            dolphin_tool=None,
            squirrel=None,
            squirrel_keys=None,
        ),
        conversion=ConversionSettings(),
        systems={
            "nes": SystemConfig("nes", "nes", ArchivePolicy.EXTRACT),
            "snes": SystemConfig("snes", "snes", ArchivePolicy.EXTRACT),
            "gba": SystemConfig("gba", "gba", ArchivePolicy.EXTRACT),
            "psx": SystemConfig("psx", "psx", ArchivePolicy.EXTRACT),
            "ps3": SystemConfig("ps3", "ps3", ArchivePolicy.EXTRACT),
            "psvita": SystemConfig("psvita", "psvita", ArchivePolicy.EXTRACT),
            "wiiu": SystemConfig("wiiu", "wiiu", ArchivePolicy.EXTRACT),
            "switch": SystemConfig("switch", "switch", ArchivePolicy.EXTRACT),
        },
    )


def _nes_bytes() -> bytes:
    return b"NES\x1a\x02\x01\x01\x00" + b"\x00" * 32


def _make_minimal_sfo(fields: dict[str, str]) -> bytes:
    """Build a valid Sony `\\x00PSF` (`param.sfo`) binary table for Vita/PS3 tests."""
    keys = sorted(fields.keys())
    key_blob = b""
    val_blob = b""
    entries: list[tuple[int, int, int, int, int]] = []
    for k in keys:
        k_off = len(key_blob)
        key_blob += k.encode("utf-8") + b"\x00"
        v_raw = fields[k].encode("utf-8") + b"\x00"
        v_padded = v_raw + (b"\x00" * ((4 - len(v_raw) % 4) % 4))
        v_off = len(val_blob)
        val_blob += v_padded
        entries.append((k_off, 0x0204, len(v_raw), len(v_padded), v_off))

    key_table_pad = (4 - (len(key_blob) % 4)) % 4
    key_blob += b"\x00" * key_table_pad
    key_table_start = 20 + 16 * len(entries)
    data_table_start = key_table_start + len(key_blob)

    header = struct.pack(
        "<4sIIII",
        b"\x00PSF",
        0x00000101,
        key_table_start,
        data_table_start,
        len(entries),
    )
    index = b"".join(struct.pack("<HHIII", *e) for e in entries)
    return header + index + key_blob + val_blob


class FolderDropAndResilienceTests(unittest.TestCase):
    def test_expanded_ignored_metadata_and_zero_byte_dotfiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)
            folder = root / "external_nes"
            folder.mkdir()

            # Valid NES ROM alongside every kind of OS/sync/frontend junk file
            (folder / "Super Mario Bros.nes").write_bytes(_nes_bytes())
            junk_files = [
                (".nomedia", b""),
                (".stignore", b"*.tmp\n"),
                (".stfolder", b""),
                (".gitignore", b"*\n"),
                ("gamelist.xml", b"<gameList/>"),
                ("systeminfo.txt", b"NES"),
                ("metadata.pegasus.txt", b"collection: NES"),
                ("._Super Mario Bros.nes", b"\x00\x05\x16\x07" + b"\x00" * 64),
                ("._FakeArchive.zip", b"\x00\x05\x16\x07" + b"\x00" * 64),
                (".random_zero_byte_marker", b""),
                ("boxart.webp", b"RIFF"),
                ("manual.pdf", b"%PDF-1.4"),
            ]
            for name, payload in junk_files:
                p = folder / name
                p.write_bytes(payload)

            self.assertTrue(is_ignored_metadata_name(".nomedia"))
            self.assertTrue(is_ignored_metadata_name("._Super Mario Bros.nes"))
            self.assertTrue(is_ignored_metadata_name("gamelist.xml"))
            self.assertTrue(is_ignored_metadata_file(folder / ".random_zero_byte_marker"))
            self.assertFalse(is_ignored_metadata_file(folder / "Super Mario Bros.nes"))

            identified = identify_directory(folder, project_root=root)
            self.assertEqual(len(identified), 1)
            self.assertEqual(identified[0].system_id, "nes")
            self.assertEqual(identified[0].primary_file.name, "Super Mario Bros.nes")

            outcome = ingest_target(folder, cfg, keep_source=True)
            self.assertEqual(outcome.quarantined_files, ())
            self.assertEqual(outcome.item_errors, ())
            self.assertEqual(len(outcome.routed_files), 1)
            self.assertTrue((cfg.paths.library_root / "nes" / "Super Mario Bros.nes").is_file())

    def test_zero_byte_quarantine_allowed_while_library_copy_stays_strict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)

            empty_bad = root / "corrupt_zero.rom"
            empty_bad.write_bytes(b"")

            # Strict library copy MUST still reject 0-byte outputs
            with self.assertRaises(RoutingError):
                atomic_copy_to_destination(empty_bad, cfg.paths.library_root / "nes")

            # Quarantine MUST safely accept 0-byte unidentified files without crashing
            q_path = route_to_quarantine(empty_bad, cfg)
            self.assertTrue(q_path.is_file())
            self.assertEqual(q_path.stat().st_size, 0)
            self.assertEqual(q_path.parent, cfg.paths.quarantine_dir)

    def test_per_item_error_isolation_in_folder_preserves_other_roms_and_blocks_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root, post_action=PostProcessAction.DELETE)
            pack_dir = cfg.paths.watch_dir / "MixedPack"
            pack_dir.mkdir()

            good1 = pack_dir / "Alpha.nes"
            bad_item = pack_dir / "Broken.nes"
            good2 = pack_dir / "Zeta.nes"
            for f in (good1, bad_item, good2):
                f.write_bytes(_nes_bytes())

            # Also add a corrupt nested `.zip` archive to verify nested-archive error isolation
            corrupt_zip = pack_dir / "CorruptNested.zip"
            corrupt_zip.write_bytes(b"NOT_A_VALID_ZIP_HEADER")

            real_convert = convert_identified_item

            def _flaky_convert(item, job_dir, config):
                if item.primary_file.name == "Broken.nes":
                    raise ConversionError("Simulated conversion failure on Broken.nes")
                return real_convert(item, job_dir, config)

            with patch("src.router.convert_identified_item", side_effect=_flaky_convert):
                outcome = ingest_target(pack_dir, cfg, keep_source=False)

            routed_names = sorted(p.name for p in outcome.routed_files)
            self.assertEqual(routed_names, ["Alpha.nes", "Zeta.nes"])
            self.assertTrue((cfg.paths.library_root / "nes" / "Alpha.nes").is_file())
            self.assertTrue((cfg.paths.library_root / "nes" / "Zeta.nes").is_file())
            self.assertGreaterEqual(len(outcome.item_errors), 1)
            self.assertTrue(any("Broken.nes" in err for err in outcome.item_errors))
            # DELETE must safely downgrade to MOVE when any item failed so user data is never lost
            self.assertTrue((cfg.paths.processed_dir / "MixedPack").is_dir())
            self.assertFalse(pack_dir.exists())

    def test_watch_dir_and_library_root_overlap_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_file = root / "config.toml"
            cfg_file.write_text(EXAMPLE_CONFIG.read_text(encoding="utf-8"), encoding="utf-8")

            drop = root / "drop"
            lib = root / "library"
            drop.mkdir()
            lib.mkdir()

            # Disjoint paths are valid
            self.assertIsNone(check_watch_library_overlap(drop, lib))
            save_basic_settings(
                cfg_file,
                "windows",
                watch_dir=str(drop),
                library_root=str(lib),
                post_process_action="move",
            )

            # 1. Identical watch_dir == library_root
            self.assertIsNotNone(check_watch_library_overlap(lib, lib))
            with self.assertRaises(ConfigError):
                save_basic_settings(cfg_file, "windows", watch_dir=str(lib), library_root=str(lib))

            # 2. library_root nested inside watch_dir
            nested_lib = drop / "roms"
            self.assertIsNotNone(check_watch_library_overlap(drop, nested_lib))
            with self.assertRaises(ConfigError):
                save_basic_settings(cfg_file, "windows", watch_dir=str(drop), library_root=str(nested_lib))

            # 3. watch_dir nested inside library_root
            nested_watch = lib / "drop"
            self.assertIsNotNone(check_watch_library_overlap(nested_watch, lib))
            with self.assertRaises(ConfigError):
                save_basic_settings(cfg_file, "windows", watch_dir=str(nested_watch), library_root=str(lib))

            # Original valid config.toml must remain intact after failed saves
            reloaded = load_config(cfg_file, platform_override="windows")
            self.assertEqual(reloaded.paths.watch_dir, drop.resolve())
            self.assertEqual(reloaded.paths.library_root, lib.resolve())

            # Programmatically constructed overlapping config is also blocked by watcher & scan
            bad_cfg = _make_config(root)
            bad_paths = PathSettings(
                project_root=bad_cfg.paths.project_root,
                watch_dir=lib,
                staging_dir=bad_cfg.paths.staging_dir,
                processed_dir=bad_cfg.paths.processed_dir,
                quarantine_dir=bad_cfg.paths.quarantine_dir,
                library_root=lib,
                raw_library_root=str(lib),
            )
            overlap_cfg = PipelineConfig(
                config_path=bad_cfg.config_path,
                platform_key=bad_cfg.platform_key,
                general=bad_cfg.general,
                paths=bad_paths,
                binaries=bad_cfg.binaries,
                conversion=bad_cfg.conversion,
                systems=bad_cfg.systems,
            )
            with self.assertRaises(ConfigError):
                scan_watch_dir_once(overlap_cfg, dry_run=True, verify_stability=False)
            with self.assertRaises(ConfigError):
                PipelineWatcher(overlap_cfg).start_background(scan_existing=False)

    def test_expand_dropped_paths_expands_platform_tree_and_keeps_single_game_folders_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)

            roms_dir = root / "roms"

            # 1. `roms/nes/` with 2 games + `.nomedia` + macOS AppleDouble junk
            nes_dir = roms_dir / "nes"
            nes_dir.mkdir(parents=True)
            (nes_dir / ".nomedia").write_bytes(b"")
            (nes_dir / "._Mario.nes").write_bytes(b"\x00\x05\x16\x07" + b"\x00" * 32)
            (nes_dir / "gamelist.xml").write_text("<gameList/>", encoding="utf-8")
            nes1 = nes_dir / "Mario.nes"
            nes2 = nes_dir / "Zelda.nes"
            nes1.write_bytes(_nes_bytes())
            nes2.write_bytes(_nes_bytes())

            # 2. `roms/psx/` with 1 single-disc cue/bin, 1 sibling 2-disc set, and 1 CD1/CD2 folder
            psx_dir = roms_dir / "psx"
            psx_dir.mkdir(parents=True)
            (psx_dir / ".nomedia").write_bytes(b"")
            sotn_bin = psx_dir / "Castlevania.bin"
            sotn_cue = psx_dir / "Castlevania.cue"
            sotn_bin.write_bytes(b"\x00" * 64)
            sotn_cue.write_text('FILE "Castlevania.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n', encoding="utf-8")

            ff7_d1_bin = psx_dir / "Final Fantasy VII (Disc 1).bin"
            ff7_d1_cue = psx_dir / "Final Fantasy VII (Disc 1).cue"
            ff7_d2_bin = psx_dir / "Final Fantasy VII (Disc 2).bin"
            ff7_d2_cue = psx_dir / "Final Fantasy VII (Disc 2).cue"
            for b, c in ((ff7_d1_bin, ff7_d1_cue), (ff7_d2_bin, ff7_d2_cue)):
                b.write_bytes(b"\x00" * 64)
                c.write_text(f'FILE "{b.name}" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n', encoding="utf-8")

            mgs_dir = psx_dir / "Metal Gear Solid"
            (mgs_dir / "CD1").mkdir(parents=True)
            (mgs_dir / "CD2").mkdir(parents=True)
            (mgs_dir / "CD1" / "disc.bin").write_bytes(b"\x00" * 64)
            (mgs_dir / "CD2" / "disc.bin").write_bytes(b"\x00" * 64)

            # 3. `roms/wiiu/Zelda BOTW` (Wii U Loadiine -> must stay atomic!)
            wiiu_game = roms_dir / "wiiu" / "Zelda BOTW"
            (wiiu_game / "code").mkdir(parents=True)
            (wiiu_game / "code" / "U-King.rpx").write_bytes(b"RPX" * 16)

            # 4. `roms/ps3/Demons Souls` (PS3 JB -> must stay atomic!)
            ps3_game = roms_dir / "ps3" / "Demons Souls"
            (ps3_game / "PS3_GAME").mkdir(parents=True)
            (ps3_game / "PS3_GAME" / "PARAM.SFO").write_bytes(b"\x00PSF" + b"\x00" * 32)

            # 5. `roms/psvita/P4G` (PS Vita NoNpDrm -> must stay atomic!)
            vita_game = roms_dir / "psvita" / "P4G"
            (vita_game / "sce_sys").mkdir(parents=True)
            (vita_game / "sce_sys" / "param.sfo").write_bytes(b"\x00PSF" + b"\x00" * 32)

            # 6. Empty junk-only folder -> produces 0 jobs
            empty_bucket = roms_dir / "snes"
            empty_bucket.mkdir(parents=True)
            (empty_bucket / ".nomedia").write_bytes(b"")

            batches = expand_dropped_paths([roms_dir], cfg)

            # Normalize to (kind, tuple(resolved paths), hint) for clear assertions
            normalized = [(kind, tuple(paths), hint) for kind, paths, hint in batches]

            self.assertIn(("single", (nes1.resolve(),), "nes"), normalized)
            self.assertIn(("single", (nes2.resolve(),), "nes"), normalized)
            self.assertIn(("single", (sotn_cue.resolve(),), "psx"), normalized)
            self.assertIn(
                ("multidisc", (ff7_d1_cue.resolve(), ff7_d2_cue.resolve()), "psx"),
                normalized,
            )
            self.assertIn(("single", (mgs_dir.resolve(),), "psx"), normalized)
            self.assertIn(("single", (wiiu_game.resolve(),), "wiiu"), normalized)
            self.assertIn(("single", (ps3_game.resolve(),), "ps3"), normalized)
            self.assertIn(("single", (vita_game.resolve(),), "psvita"), normalized)
            self.assertEqual(len(normalized), 8)

    def test_structured_game_trees_preserve_internal_zip_and_gz_assets_without_unpacking(self) -> None:
        """
        Regression test for PS Vita / Wii U / PS3 games containing internal `.zip`/`.gz`
        assets (e.g. NoNpDrm encrypted `patch/PCSB00061/data/settings.zip`):
          - Must NEVER invoke 7z or unpack game-internal `.zip`/`.gz` assets in staging
          - Must preserve those assets byte-for-byte in forged Vita3K `.zip`, Wii U, and PS3 outputs
          - Must also work when the Vita archive is nested inside an outer archive
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_config(root)

            vita_sfo = _make_minimal_sfo({
                "TITLE_ID": "PCSB00061",
                "TITLE": "Rayman Origins",
                "CATEGORY": "gp",
                "APP_VER": "01.01",
            })
            # Simulated NoNpDrm PFS-encrypted `settings.zip` (NOT a valid ZIP header!)
            encrypted_settings_zip = b"\xde\xad\xbe\xef" + b"\x55" * 128

            # Also build a real valid ZIP asset to confirm even valid ZIPs inside a game tree aren't unpacked
            inner_valid_zip_path = root / "_tmp_inner_asset.zip"
            with zipfile.ZipFile(inner_valid_zip_path, "w") as zf:
                zf.writestr("shaders/bloom.glsl", "void main(){}")
            valid_asset_zip_bytes = inner_valid_zip_path.read_bytes()
            inner_valid_zip_path.unlink()

            # 1. Direct PS Vita `.zip` archive containing `patch/PCSB00061/data/settings.zip`
            vita_arc = root / "Rayman Origins [PCSB00061] [Patch].zip"
            with zipfile.ZipFile(vita_arc, "w") as zf:
                zf.writestr("patch/PCSB00061/sce_sys/param.sfo", vita_sfo)
                zf.writestr("patch/PCSB00061/data/settings.zip", encrypted_settings_zip)
                zf.writestr("patch/PCSB00061/data/real_asset.zip", valid_asset_zip_bytes)

            # Dry-run (`inspect` preview path) must succeed without failing on `settings.zip`
            dry_out = ingest_target(vita_arc, cfg, dry_run=True, keep_source=True)
            self.assertEqual(dry_out.quarantined_files, ())
            self.assertEqual(dry_out.item_errors, ())
            self.assertEqual(len(dry_out.routed_files), 1)

            # Live run must repack Vita3K `.zip` with BOTH internal `.zip` assets preserved byte-for-byte
            live_out = ingest_target(vita_arc, cfg, dry_run=False, keep_source=True)
            self.assertEqual(live_out.quarantined_files, ())
            self.assertEqual(live_out.item_errors, ())
            repacked_zip = next(p for p in live_out.routed_files if p.suffix.lower() == ".zip")
            self.assertTrue(repacked_zip.is_file())
            with zipfile.ZipFile(repacked_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("PCSB00061/data/settings.zip", names)
                self.assertIn("PCSB00061/data/real_asset.zip", names)
                self.assertEqual(zf.read("PCSB00061/data/settings.zip"), encrypted_settings_zip)
                self.assertEqual(zf.read("PCSB00061/data/real_asset.zip"), valid_asset_zip_bytes)

            # 2. Nested archive (`Outer.zip` -> `Rayman.zip` -> `patch/PCSB00061/data/settings.zip`)
            nested_outer = root / "OuterBundle.zip"
            with zipfile.ZipFile(nested_outer, "w") as zf:
                zf.write(vita_arc, arcname="Rayman.zip")
            nested_out = ingest_target(nested_outer, cfg, dry_run=False, keep_source=True)
            self.assertEqual(nested_out.quarantined_files, ())
            self.assertEqual(nested_out.item_errors, ())
            self.assertTrue(any(p.suffix.lower() == ".zip" for p in nested_out.routed_files))

            # 3. Unpacked Wii U Loadiine folder with internal `.gz` & `.zip` game assets
            wiiu_dir = root / "Sample Wii U Game"
            (wiiu_dir / "code").mkdir(parents=True)
            (wiiu_dir / "content").mkdir(parents=True)
            (wiiu_dir / "code" / "Game.rpx").write_bytes(b"RPX_DATA" * 16)
            (wiiu_dir / "content" / "level.gz").write_bytes(b"NOT_REAL_GZIP_ASSET")
            (wiiu_dir / "content" / "pack.zip").write_bytes(encrypted_settings_zip)

            self.assertIn(wiiu_dir.resolve(), find_structured_game_roots(wiiu_dir))
            wiiu_out = ingest_target(wiiu_dir, cfg, dry_run=False, keep_source=True)
            self.assertEqual(wiiu_out.quarantined_files, ())
            self.assertEqual(wiiu_out.item_errors, ())
            routed_wiiu = cfg.paths.library_root / "wiiu" / "Sample Wii U Game"
            self.assertEqual((routed_wiiu / "content" / "level.gz").read_bytes(), b"NOT_REAL_GZIP_ASSET")
            self.assertEqual((routed_wiiu / "content" / "pack.zip").read_bytes(), encrypted_settings_zip)

            # 4. Unpacked PS3 JB folder with internal `.zip` game asset
            ps3_dir = root / "Sample PS3 Game"
            (ps3_dir / "PS3_GAME" / "USRDIR").mkdir(parents=True)
            (ps3_dir / "PS3_GAME" / "PARAM.SFO").write_bytes(
                _make_minimal_sfo({"TITLE_ID": "BLUS30443", "TITLE": "Demons Souls"})
            )
            (ps3_dir / "PS3_GAME" / "USRDIR" / "assets.zip").write_bytes(encrypted_settings_zip)

            ps3_out = ingest_target(ps3_dir, cfg, dry_run=False, keep_source=True)
            self.assertEqual(ps3_out.quarantined_files, ())
            self.assertEqual(ps3_out.item_errors, ())
            routed_ps3 = ps3_out.routed_files[0]
            self.assertEqual(
                (routed_ps3 / "PS3_GAME" / "USRDIR" / "assets.zip").read_bytes(),
                encrypted_settings_zip,
            )


if __name__ == "__main__":
    unittest.main()
