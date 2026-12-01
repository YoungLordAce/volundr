"""Unit & integration tests for Phase 4A: FBNeo CRC32 DB, canonical arcade renaming, and `.rar` repacking."""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib
from pathlib import Path

from scripts.build_fbneo_db import compile_fbneo_db, parse_dat_bytes, verify_database
from src.arcade_db import (
    DEFAULT_FBNEO_CRC_DB_PATH,
    _build_index_from_dict,
    classify_arcade_archive,
    load_fbneo_crc_db,
    match_fbneo_crc_db,
)
from src.archive_handler import (
    _list_zip_stdlib,
    _parse_7z_slt_output,
    inspect_archive,
    repack_arcade_rar_to_zip,
)
from src.config_loader import load_config
from src.converter import ArcadePassthroughStrategy, plan_conversion
from src.models import ArchiveEntry, DetectionMethod, IdentificationResult
from src.router import ingest_target, route_converted_artifact

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.example.toml"


def _forge_bytes_with_crc32(target_crc: int, prefix: bytes = b"VOLUNDR_CHIP_") -> bytes:
    """Return `prefix + 4 patch bytes` whose standard IEEE CRC32 equals `target_crc`."""
    poly = 0xEDB88320
    fwd = [0] * 256
    rev_idx = [0] * 256
    for i in range(256):
        c = i
        for _ in range(8):
            c = ((c >> 1) ^ poly) if (c & 1) else (c >> 1)
        fwd[i] = c
        rev_idx[c >> 24] = i

    cur = (zlib.crc32(prefix) ^ 0xFFFFFFFF) & 0xFFFFFFFF
    state = (target_crc ^ 0xFFFFFFFF) & 0xFFFFFFFF

    # Back-propagate 4 bytes: each step uniquely determines table index `idx = (prev ^ b) & 0xFF`
    indices = [0] * 4
    for pos in range(3, -1, -1):
        idx = rev_idx[state >> 24]
        indices[pos] = idx
        state = ((state ^ fwd[idx]) << 8) & 0xFFFFFFFF

    # Forward-propagate `cur` to recover each exact patch byte `b = idx ^ (cur & 0xFF)`
    patch_bytes = bytearray(4)
    for pos in range(4):
        b = (indices[pos] ^ (cur & 0xFF)) & 0xFF
        patch_bytes[pos] = b
        cur = ((cur >> 8) ^ fwd[(cur ^ b) & 0xFF]) & 0xFFFFFFFF

    out = prefix + bytes(patch_bytes)
    assert (zlib.crc32(out) & 0xFFFFFFFF) == (target_crc & 0xFFFFFFFF)
    return out


def _make_isolated_config(tmp: Path):
    base = load_config(CONFIG_PATH)
    paths = dataclass_replace(
        base.paths,
        watch_dir=tmp / "drop",
        staging_dir=tmp / ".staging",
        processed_dir=tmp / "processed",
        quarantine_dir=tmp / "quarantine",
        library_root=tmp / "library",
        raw_library_root=str(tmp / "library"),
    )
    return dataclass_replace(base, paths=paths)


class ArcadeCrcDbTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = load_config(CONFIG_PATH)

    def test_crc32_extracted_from_zip_and_7z_slt_zero_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zpath = Path(tmp) / "chips.zip"
            payload_a = b"arcade_program_rom_a"
            payload_b = b"arcade_graphics_rom_b"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("sub/", b"")
                zf.writestr("sub/prog.bin", payload_a)
                zf.writestr("gfx.rom", payload_b)

            entries = _list_zip_stdlib(zpath)
            by_path = {e.path: e for e in entries}
            self.assertIsNone(by_path["sub"].crc32)
            self.assertEqual(by_path["sub/prog.bin"].crc32, zlib.crc32(payload_a) & 0xFFFFFFFF)
            self.assertEqual(by_path["gfx.rom"].crc32, zlib.crc32(payload_b) & 0xFFFFFFFF)

        slt_sample = (
            "Listing archive: sample.7z\n"
            "----------\n"
            "Path = folder\n"
            "Folder = +\n"
            "Size = 0\n"
            "CRC = \n\n"
            "Path = sf2e_30g.11e\n"
            "Folder = -\n"
            "Size = 131072\n"
            "CRC = FE39EE33\n\n"
            "Path = sf2e_37g.11f\n"
            "Folder = -\n"
            "Size = 131072\n"
            "CRC = fb92cd74\n"
        )
        parsed = _parse_7z_slt_output(slt_sample)
        by_name = {e.path: e for e in parsed}
        self.assertIsNone(by_name["folder"].crc32)
        self.assertEqual(by_name["sf2e_30g.11e"].crc32, 0xFE39EE33)
        self.assertEqual(by_name["sf2e_37g.11f"].crc32, 0xFB92CD74)

    def test_bundled_fbneo_db_exists_and_passes_verify(self) -> None:
        self.assertTrue(DEFAULT_FBNEO_CRC_DB_PATH.is_file())
        self.assertEqual(verify_database(DEFAULT_FBNEO_CRC_DB_PATH), 0)

        db = load_fbneo_crc_db()
        self.assertIsNotNone(db)
        assert db is not None
        self.assertGreater(len(db.sets), 5000)
        self.assertIn("5a86cff2", db.bios_crcs)  # Neo Geo `000-lo.lo`
        self.assertIn("sf2", db.sets)
        self.assertIn("mvsc", db.sets)
        self.assertIn("sfiii3", db.sets)
        self.assertIn("mslug", db.sets)
        self.assertIn("neogeo", db.sets)
        self.assertIn("dinorex", db.sets)

    def test_match_bundled_db_renamed_watermarked_archives(self) -> None:
        db = load_fbneo_crc_db()
        assert db is not None

        # 1. Renamed CPS1 `sf2` (using real World Warrior program ROM CRCs from `sf2`)
        sf2_prog_crcs = ["fe39ee33", "fb92cd74", "69a0a301", "5e22db70"]
        entries_sf2 = [
            ArchiveEntry(path=f"rom_{i}.bin", size=131072, crc32=int(c, 16))
            for i, c in enumerate(sf2_prog_crcs)
        ]
        is_arc, sys_id, canon, method, _ = classify_arcade_archive(
            "Street Fighter II - World Warrior (CoolROM.com)", entries_sf2
        )
        self.assertTrue(is_arc)
        self.assertEqual(sys_id, "cps1")
        self.assertEqual(canon, "sf2")
        self.assertEqual(method, DetectionMethod.ARCADE_CRC_DB)

        # 2. Renamed Neo Geo `mslug` bundling shared Neo Geo BIOS chips (`000-lo.lo`, `sfix.sfix`)
        mslug_crcs = sorted(db.sets["mslug"][1])
        entries_mslug = [
            ArchiveEntry(path="000-lo.lo", size=131072, crc32=0x5A86CFF2),
            ArchiveEntry(path="sfix.sfix", size=131072, crc32=0xC2EA0CFD),
            ArchiveEntry(path="sp-s2.sp1", size=131072, crc32=0x9036D879),
            *[
                ArchiveEntry(path=f"201-c{i}.bin", size=524288, crc32=int(c, 16))
                for i, c in enumerate(mslug_crcs, 1)
            ],
        ]
        is_arc, sys_id, canon, method, _ = classify_arcade_archive(
            "Metal Slug (World) [romsfun.co]", entries_mslug
        )
        self.assertTrue(is_arc)
        self.assertEqual(sys_id, "neogeo")
        self.assertEqual(canon, "mslug")
        self.assertEqual(method, DetectionMethod.ARCADE_CRC_DB)

        # 3. Renamed Neo Geo BIOS-only archive -> matches `neogeo`
        entries_bios = [
            ArchiveEntry(path="000-lo.lo", size=131072, crc32=0x5A86CFF2),
            ArchiveEntry(path="sfix.sfix", size=131072, crc32=0xC2EA0CFD),
            ArchiveEntry(path="sp-s2.sp1", size=131072, crc32=0x9036D879),
        ]
        is_arc, sys_id, canon, method, _ = classify_arcade_archive(
            "Neo Geo MVS BIOS Pack (romsite.co)", entries_bios
        )
        self.assertTrue(is_arc)
        self.assertEqual(sys_id, "neogeo")
        self.assertEqual(canon, "neogeo")
        self.assertEqual(method, DetectionMethod.ARCADE_CRC_DB)

    def test_builder_and_matcher_parent_clone_split_nonmerged_merged(self) -> None:
        xml_doc = b"""<?xml version="1.0"?>
        <datafile>
          <game name="neogeo" isbios="yes" sourcefile="neogeo/d_neogeo.cpp">
            <rom name="sp-s2.sp1" size="131072" crc="11111111"/>
            <rom name="sfix.sfix" size="131072" crc="22222222"/>
          </game>
          <game name="sf2ce" sourcefile="capcom/d_cps1.cpp">
            <rom name="s92e_23a.8f" size="524288" crc="aaaa0001"/>
            <rom name="s92e_22a.7f" size="524288" crc="aaaa0002"/>
            <rom name="s92-1m.3a" size="524288" crc="bbbb0001"/>
            <rom name="s92-2m.4a" size="524288" crc="bbbb0002"/>
          </game>
          <game name="sf2ceua" cloneof="sf2ce" romof="sf2ce" sourcefile="capcom/d_cps1.cpp">
            <rom name="s92u_23a.8f" size="524288" crc="cccc0001"/>
            <rom name="s92u_22a.7f" size="524288" crc="cccc0002"/>
            <rom name="s92-1m.3a" size="524288" crc="bbbb0001" merge="s92-1m.3a"/>
            <rom name="s92-2m.4a" size="524288" crc="bbbb0002" merge="s92-2m.4a"/>
          </game>
        </datafile>
        """
        raw_sets = parse_dat_bytes(xml_doc)
        compiled = compile_fbneo_db(raw_sets, shared_threshold=10)
        idx = _build_index_from_dict(compiled)

        # 1. Non-merged parent (renamed)
        hit_parent = match_fbneo_crc_db(
            [
                ArchiveEntry("p1.bin", 524288, False, 0xAAAA0001),
                ArchiveEntry("p2.bin", 524288, False, 0xAAAA0002),
                ArchiveEntry("g1.bin", 524288, False, 0xBBBB0001),
                ArchiveEntry("g2.bin", 524288, False, 0xBBBB0002),
            ],
            archive_stem="Street Fighter II CE",
            db=idx,
        )
        self.assertIsNotNone(hit_parent)
        self.assertEqual(hit_parent[:2], ("cps1", "sf2ce"))

        # 2. Non-merged clone (renamed)
        hit_clone_nm = match_fbneo_crc_db(
            [
                ArchiveEntry("u1.bin", 524288, False, 0xCCCC0001),
                ArchiveEntry("u2.bin", 524288, False, 0xCCCC0002),
                ArchiveEntry("g1.bin", 524288, False, 0xBBBB0001),
                ArchiveEntry("g2.bin", 524288, False, 0xBBBB0002),
            ],
            archive_stem="Street Fighter II CE USA",
            db=idx,
        )
        self.assertIsNotNone(hit_clone_nm)
        self.assertEqual(hit_clone_nm[:2], ("cps1", "sf2ceua"))

        # 3. Split clone (only its own 2 unique ROMs)
        hit_clone_split = match_fbneo_crc_db(
            [
                ArchiveEntry("u1.bin", 524288, False, 0xCCCC0001),
                ArchiveEntry("u2.bin", 524288, False, 0xCCCC0002),
            ],
            archive_stem="SF2 CE USA Split",
            db=idx,
        )
        self.assertIsNotNone(hit_clone_split)
        self.assertEqual(hit_clone_split[:2], ("cps1", "sf2ceua"))

        # 4. Merged archive (contains parent + clone ROMs, renamed) -> picks parent `sf2ce`
        hit_merged = match_fbneo_crc_db(
            [
                ArchiveEntry("p1.bin", 524288, False, 0xAAAA0001),
                ArchiveEntry("p2.bin", 524288, False, 0xAAAA0002),
                ArchiveEntry("g1.bin", 524288, False, 0xBBBB0001),
                ArchiveEntry("g2.bin", 524288, False, 0xBBBB0002),
                ArchiveEntry("sf2ceua/u1.bin", 524288, False, 0xCCCC0001),
                ArchiveEntry("sf2ceua/u2.bin", 524288, False, 0xCCCC0002),
            ],
            archive_stem="SF2 CE Merged Set",
            db=idx,
        )
        self.assertIsNotNone(hit_merged)
        self.assertEqual(hit_merged[:2], ("cps1", "sf2ce"))

    def test_hardened_heuristics_block_multitrack_cd_and_prefix_collisions(self) -> None:
        # 1. Cue-less multi-track CD-ROM `.bin` zip MUST NOT classify as arcade
        cd_entries = [
            ArchiveEntry("Ridge Racer (USA) (Track 01).bin", 12 * 1024 * 1024, False, 0x12345678),
            ArchiveEntry("Ridge Racer (USA) (Track 02).bin", 18 * 1024 * 1024, False, 0x87654321),
            ArchiveEntry("Ridge Racer (USA) (Track 03).bin", 14 * 1024 * 1024, False, 0xDEADBEEF),
        ]
        is_arc, sys_id, canon, method, reason = classify_arcade_archive("Ridge Racer (USA)", cd_entries)
        self.assertFalse(is_arc)
        self.assertIsNone(sys_id)
        self.assertIn("multi-track CD-ROM", reason)

        # 2. `dinorex` and `sf2049` with unlisted synthetic chips MUST NOT leak into `cps1`
        synth_chips = [
            ArchiveEntry("rom01.ic1", 524288, False, 0x00000001),
            ArchiveEntry("rom02.ic2", 524288, False, 0x00000002),
            ArchiveEntry("rom03.ic3", 524288, False, 0x00000003),
        ]
        is_arc_dino, sys_dino, _, _, _ = classify_arcade_archive("dinorex", synth_chips)
        self.assertTrue(is_arc_dino)
        self.assertEqual(sys_dino, "fbneo")

        is_arc_sf2049, sys_sf2049, _, _, _ = classify_arcade_archive("sf2049", synth_chips)
        self.assertTrue(is_arc_sf2049)
        self.assertEqual(sys_sf2049, "fbneo")

        is_arc_kodx, sys_kodx, _, _, _ = classify_arcade_archive("kodak_game", synth_chips)
        self.assertTrue(is_arc_kodx)
        self.assertEqual(sys_kodx, "fbneo")

    def test_end_to_end_canonical_rename_and_watermark_strip_for_zip_and_7z(self) -> None:
        sf2_crcs = [0xFE39EE33, 0xFB92CD74, 0x69A0A301]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = _make_isolated_config(tmp)
            cfg.paths.watch_dir.mkdir(parents=True, exist_ok=True)
            cfg.paths.library_root.mkdir(parents=True, exist_ok=True)

            # 1. Renamed real `.zip` whose internal files have exact official `sf2` CRC32s
            renamed_sf2 = cfg.paths.watch_dir / "Street Fighter II - World Warrior (CoolROM.com).zip"
            with zipfile.ZipFile(renamed_sf2, "w") as zf:
                for idx_i, crc_val in enumerate(sf2_crcs):
                    zf.writestr(f"chip_{idx_i}.bin", _forge_bytes_with_crc32(crc_val, f"SF2_{idx_i}_".encode()))

            insp = inspect_archive(renamed_sf2, cfg)
            self.assertTrue(insp.is_arcade)
            self.assertEqual(insp.arcade_system_id, "cps1")
            self.assertEqual(insp.canonical_arcade_name, "sf2")
            self.assertEqual(insp.detection_method, DetectionMethod.ARCADE_CRC_DB)

            outcome = ingest_target(renamed_sf2, cfg, dry_run=False, keep_source=True)
            expected_dest = cfg.paths.library_root / "cps1" / "sf2.zip"
            self.assertEqual(outcome.routed_files, (expected_dest,))
            self.assertTrue(expected_dest.is_file())

            # 2. Unlisted romhack `.zip` with ROM-site watermark strips watermark while keeping stem
            hack_zip = cfg.paths.watch_dir / "MyNeoHack [romsfun.co].zip"
            with zipfile.ZipFile(hack_zip, "w") as zf:
                zf.writestr("999-p1.p1", b"CUSTOM_HACK_P1" * 64)
                zf.writestr("999-c1.c1", b"CUSTOM_HACK_C1" * 64)
                zf.writestr("999-m1.m1", b"CUSTOM_HACK_M1" * 64)

            insp_hack = inspect_archive(hack_zip, cfg)
            self.assertTrue(insp_hack.is_arcade)
            self.assertEqual(insp_hack.arcade_system_id, "neogeo")
            self.assertIsNone(insp_hack.canonical_arcade_name)

            outcome_hack = ingest_target(hack_zip, cfg, dry_run=False, keep_source=True)
            expected_hack = cfg.paths.library_root / "neogeo" / "MyNeoHack.zip"
            self.assertEqual(outcome_hack.routed_files, (expected_hack,))
            self.assertTrue(expected_hack.is_file())

            # 3. `.7z` canonical rename via ArcadePassthroughStrategy + route_converted_artifact
            fake_7z = cfg.paths.watch_dir / "Street Fighter II (romsmania.cc).7z"
            fake_7z.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"\x00" * 64)
            item_7z = IdentificationResult(
                system_id="cps1",
                method=DetectionMethod.ARCADE_CRC_DB,
                confidence="high",
                reason="CRC DB hit",
                primary_file=fake_7z,
                canonical_stem="sf2",
            )
            plan_7z = plan_conversion(item_7z, cfg.paths.staging_dir / "job_7z", cfg)
            self.assertIn("Rename to sf2.7z", plan_7z.action_description)
            routed_7z, _ = route_converted_artifact(plan_7z.artifact, cfg.paths.library_root, cfg, dry_run=False)
            self.assertEqual(routed_7z, [cfg.paths.library_root / "cps1" / "sf2.7z"])
            self.assertTrue((cfg.paths.library_root / "cps1" / "sf2.7z").is_file())

    def test_arcade_rar_repack_to_canonical_zip(self) -> None:
        db = load_fbneo_crc_db()
        assert db is not None
        mslug_crcs = [int(c, 16) for c in sorted(db.sets["mslug"][1])]
        chip_payloads = [
            (f"201-chip{i}.bin", _forge_bytes_with_crc32(crc_val, f"MSLUG_{i}_".encode()), crc_val)
            for i, crc_val in enumerate(mslug_crcs, 1)
        ]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = _make_isolated_config(tmp)
            cfg = dataclass_replace(
                cfg,
                binaries=dataclass_replace(cfg.binaries, seven_zip=Path("fake_7z.exe")),
            )
            cfg.paths.watch_dir.mkdir(parents=True, exist_ok=True)
            cfg.paths.library_root.mkdir(parents=True, exist_ok=True)

            rar_path = cfg.paths.watch_dir / "Metal Slug (World) (romsite.co).rar"
            rar_path.write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 32)

            slt_blocks = ["Listing archive: Metal Slug.rar", "----------"]
            for fname, payload, crc_val in chip_payloads:
                slt_blocks.append(
                    f"Path = Metal Slug/{fname}\nFolder = -\nSize = {len(payload)}\nCRC = {crc_val:08X}\n"
                )
            slt_stdout = "\n".join(slt_blocks)

            class _FakeProc:
                def __init__(self, stdout: str = "") -> None:
                    self.returncode = 0
                    self.stdout = stdout
                    self.stderr = ""

            def _fake_run_capture(cmd, **_kwargs):
                if len(cmd) >= 2 and cmd[1] == "l":
                    return _FakeProc(stdout=slt_stdout)
                # Simulate `7z x -o<extract_dir>` writing the chip files inside a wrapper dir
                out_arg = next(a for a in cmd if a.startswith("-o"))
                out_dir = Path(out_arg[2:]) / "Metal Slug"
                out_dir.mkdir(parents=True, exist_ok=True)
                for fname, payload, _ in chip_payloads:
                    (out_dir / fname).write_bytes(payload)
                return _FakeProc()

            with patch("src.archive_handler.run_capture", side_effect=_fake_run_capture):
                # Dry-run plan should propose repacking `.rar` -> `mslug.zip`
                dry_outcome = ingest_target(rar_path, cfg, dry_run=True, keep_source=True)
                self.assertEqual(dry_outcome.routed_files, (cfg.paths.library_root / "neogeo" / "mslug.zip",))

                # Live run should extract via 7z, flatten single wrapper dir, repack to `mslug.zip`, and route!
                live_outcome = ingest_target(rar_path, cfg, dry_run=False, keep_source=True)
                dest_zip = cfg.paths.library_root / "neogeo" / "mslug.zip"
                self.assertEqual(live_outcome.routed_files, (dest_zip,))
                self.assertTrue(dest_zip.is_file())

                with zipfile.ZipFile(dest_zip, "r") as zf:
                    expected_names = sorted(fname for fname, _, _ in chip_payloads)
                    self.assertEqual(sorted(zf.namelist()), expected_names)
                    for fname, payload, _ in chip_payloads:
                        self.assertEqual(zf.read(fname), payload)

    def test_nested_renamed_arcade_zip_preserves_canonical_name(self) -> None:
        sf2_crcs = [0xFE39EE33, 0xFB92CD74, 0x69A0A301]

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            cfg = _make_isolated_config(tmp)
            cfg.paths.watch_dir.mkdir(parents=True, exist_ok=True)
            cfg.paths.library_root.mkdir(parents=True, exist_ok=True)

            inner_zip = tmp / "Street Fighter II (axekin.com).zip"
            with zipfile.ZipFile(inner_zip, "w") as izf:
                for i, crc_val in enumerate(sf2_crcs):
                    izf.writestr(f"sf2_{i}.bin", _forge_bytes_with_crc32(crc_val, f"INNER_{i}_".encode()))

            outer_zip = cfg.paths.watch_dir / "Capcom_Pack.zip"
            with zipfile.ZipFile(outer_zip, "w") as ozf:
                ozf.write(inner_zip, arcname="Street Fighter II (axekin.com).zip")

            outcome = ingest_target(outer_zip, cfg, dry_run=False, keep_source=True)
            expected_dest = cfg.paths.library_root / "cps1" / "sf2.zip"
            self.assertEqual(outcome.routed_files, (expected_dest,))
            self.assertTrue(expected_dest.is_file())


if __name__ == "__main__":
    unittest.main()
