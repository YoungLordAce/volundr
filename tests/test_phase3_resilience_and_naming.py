"""Automated unit & integration tests for v0.5.0 Phase 3:
Source-agnostic resilience, outer-first naming, nested archives, multi-volume splits,
un-ECM, companion claiming, platform bucket hints, CSO/ZSO -> CHD, and overwrite guard.
"""

from __future__ import annotations

import bz2
from dataclasses import replace
import gzip
import io
import lzma
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib

from src.archive_handler import (
    ArchiveError,
    _ecm_eccedc_generate,
    _ecm_edc_update,
    classify_multipart_archive,
    is_archive,
    is_secondary_multipart_volume,
    unecm_stream,
)
from src.config_loader import load_config
from src.constants import resolve_platform_hint_for_path
from src.identifier import (
    extract_folder_disc_number,
    identify_directory,
    identify_single_file,
    parse_ccd_companions,
    parse_mds_companions,
    parse_multidisc_info,
    sanitize_rom_stem,
)
from src.models import DetectionMethod, IdentificationResult, PostProcessAction
from src.router import atomic_copy_to_destination, ingest_target, resolve_canonical_stem
from src.watcher import (
    discover_watch_candidates,
    find_claiming_descriptor_in_dir,
    probe_target_snapshot,
    scan_watch_dir_once,
)
from tests.test_binary_headers import (
    _build_gba_header,
    _build_minimal_iso,
    _build_sfo,
    _build_snes_rom,
    _pack_ciso_or_ziso,
)
from tests.test_phase2 import _build_iso9660_image


def _build_gba_rom(title: str = "POKEMON EMER", code: str = "BPEE", size: int = 0x4000) -> bytes:
    hdr = _build_gba_header(title=title.encode("ascii"), serial=code.encode("ascii"))
    return hdr + (b"\x00" * max(0, size - len(hdr)))


def _build_pbp_bytes(sfo_bytes: bytes, is_ps1: bool = True) -> bytes:
    """Build a minimal valid Sony `.pbp` EBOOT with embedded `PARAM.SFO` and PSAR header."""
    sfo_off = 0x28
    psar_off = sfo_off + len(sfo_bytes)
    offsets = [sfo_off, psar_off, psar_off, psar_off, psar_off, psar_off, psar_off, psar_off]
    hdr = b"\x00PBP" + struct.pack("<I", 0x00010000) + struct.pack("<8I", *offsets)
    psar = b"PSISOIMG0000" + (b"\x00" * 64) if is_ps1 else (b"\x00" * 64)
    return hdr + sfo_bytes + psar

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.example.toml"


def _make_isolated_config(base_config, root: Path, post_action: PostProcessAction = PostProcessAction.MOVE):
    drop = root / "drop"
    staging = root / ".staging"
    processed = root / "processed"
    quarantine = root / "quarantine"
    nas = root / "mock_nas_roms"
    for d in (drop, staging, processed, quarantine, nas):
        d.mkdir(parents=True, exist_ok=True)
    return replace(
        base_config,
        paths=replace(
            base_config.paths,
            watch_dir=drop,
            staging_dir=staging,
            processed_dir=processed,
            quarantine_dir=quarantine,
            library_root=nas,
            raw_library_root=str(nas),
        ),
        general=replace(
            base_config.general,
            post_process_action=post_action,
            stability_poll_seconds=0.03,
            stability_checks_required=1,
            min_free_staging_gb=0.01,
        ),
    )


def _encode_ecm_varint(sec_type: int, num: int) -> bytes:
    """Encode Neill Corlett ECM chunk header `(type, num)` into variable-length bytes."""
    out = bytearray()
    first = (sec_type & 0x03) | ((num & 0x1F) << 2)
    num >>= 5
    if num:
        first |= 0x80
    out.append(first)
    while num:
        b = num & 0x7F
        num >>= 7
        if num:
            b |= 0x80
        out.append(b)
    return bytes(out)


def _build_ecm_from_mode2_psx_image(raw_2352_image: bytes) -> tuple[bytes, bytes]:
    """
    Encode a raw 2352-byte Mode 2 XA Form 1 PS1 image into a valid ECM v1.0 stream,
    returning `(ecm_bytes, expected_reconstructed_image_bytes)`.
    """
    assert len(raw_2352_image) % 2352 == 0
    num_sectors = len(raw_2352_image) // 2352
    ecm = bytearray(b"ECM\x00")
    reconstructed = bytearray()

    for idx in range(num_sectors):
        orig = bytearray(raw_2352_image[idx * 2352 : (idx + 1) * 2352])
        # Build canonical Mode 2 XA Form 1 sector so EDC/ECC match ECM reconstruction exactly
        orig[0x000:0x00C] = b"\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00"
        orig[0x00F] = 0x02
        orig[0x014:0x018] = orig[0x010:0x014]
        _ecm_eccedc_generate(orig, 2)
        reconstructed.extend(orig)

        # Emit 16-byte sync+header as Type 0 literal, then 2052-byte Mode 2 Form 1 body as Type 2
        ecm.extend(_encode_ecm_varint(0, 15))  # count = 16
        ecm.extend(orig[0x000:0x010])
        ecm.extend(_encode_ecm_varint(2, 0))   # count = 1 sector
        ecm.extend(orig[0x014:0x818])

    # End-of-stream marker (`num = 0xFFFFFFFF`) + 4-byte LE EDC over full reconstructed image
    ecm.extend(_encode_ecm_varint(0, 0xFFFFFFFF))
    final_edc = _ecm_edc_update(0, reconstructed)
    ecm.extend(final_edc.to_bytes(4, "little"))
    return bytes(ecm), bytes(reconstructed)


class TestWatermarkSanitizerAndMultidisc(unittest.TestCase):
    def test_expanded_promo_tag_and_trailing_domain_stripping(self) -> None:
        self.assertEqual(
            sanitize_rom_stem("Castlevania - SOTN (USA) (romsfun.co)"),
            "Castlevania - SOTN (USA)",
        )
        self.assertEqual(
            sanitize_rom_stem("Final Fantasy VII [https://www.romspedia.cc/ps1] (Disc 1)"),
            "Final Fantasy VII (Disc 1)",
        )
        self.assertEqual(
            sanitize_rom_stem("Super Metroid (USA) [rom-download.ru] (myroms.fun) [cool.games]"),
            "Super Metroid (USA)",
        )
        self.assertEqual(
            sanitize_rom_stem("Chrono Trigger (USA) - www.romspedia.cc -"),
            "Chrono Trigger (USA)",
        )
        self.assertEqual(
            sanitize_rom_stem("EarthBound (USA) by ROMsHub"),
            "EarthBound (USA)",
        )
        # Version tags like `(v1.04)` must NEVER be mistaken for domain TLDs!
        self.assertEqual(
            sanitize_rom_stem("Pokemon Emerald (USA) (v1.04) (Rev 1)"),
            "Pokemon Emerald (USA) (v1.04) (Rev 1)",
        )

    def test_leading_domain_repair_ignores_staging_uuid_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging_job = Path(tmp) / "job_9f12ab34cd56"
            staging_job.mkdir()
            comp = staging_job / "romsfun.co Gear Solid (Europe).bin"
            # Neither companion stem nor staging folder `job_9f12ab34cd56` may leak!
            cleaned = sanitize_rom_stem("romsfun.co Gear Solid (Europe)", (comp,))
            self.assertNotIn("job_9f12ab", cleaned)
            self.assertEqual(cleaned, "Gear Solid (Europe)")

    def test_multidisc_letters_sides_words_dvd_gd_and_subtitles(self) -> None:
        self.assertEqual(parse_multidisc_info("Panzer Dragoon Saga (USA) (Disc A)"), ("Panzer Dragoon Saga (USA)", 1))
        self.assertEqual(parse_multidisc_info("Panzer Dragoon Saga (USA) (Disc B)"), ("Panzer Dragoon Saga (USA)", 2))
        self.assertEqual(parse_multidisc_info("Panzer Dragoon Saga (USA) (Disc D)"), ("Panzer Dragoon Saga (USA)", 4))
        self.assertEqual(parse_multidisc_info("Metroid (Japan) (Side A)"), ("Metroid (Japan)", 1))
        self.assertEqual(parse_multidisc_info("Metroid (Japan) (Side B)"), ("Metroid (Japan)", 2))
        self.assertEqual(parse_multidisc_info("Lost Odyssey (USA) (DVD 2)"), ("Lost Odyssey (USA)", 2))
        self.assertEqual(parse_multidisc_info("Shenmue (USA) (GD 1)"), ("Shenmue (USA)", 1))
        self.assertEqual(parse_multidisc_info("Lunar (USA) (Disc One)"), ("Lunar (USA)", 1))
        self.assertEqual(parse_multidisc_info("Lunar (USA) (Disc Four)"), ("Lunar (USA)", 4))

        # Disc-specific subtitles normalize to identical `base_title` for `.pbp`/`.m3u` grouping
        self.assertEqual(
            parse_multidisc_info("Resident Evil 2 (USA) (Disc 1) (Leon)"),
            ("Resident Evil 2 (USA)", 1),
        )
        self.assertEqual(
            parse_multidisc_info("Resident Evil 2 (USA) (Disc 2) (Claire)"),
            ("Resident Evil 2 (USA)", 2),
        )
        self.assertEqual(
            parse_multidisc_info("Rival Schools (USA) (Disc 1) (Arcade Disc)"),
            ("Rival Schools (USA)", 1),
        )
        self.assertEqual(
            parse_multidisc_info("Rival Schools (USA) (Disc 2) (Evolution Disc)"),
            ("Rival Schools (USA)", 2),
        )
        self.assertEqual(
            parse_multidisc_info("Gran Turismo 2 (USA) (Disc 1) (Arcade Mode)"),
            ("Gran Turismo 2 (USA)", 1),
        )
        self.assertEqual(
            parse_multidisc_info("Gran Turismo 2 (USA) (Disc 2) (Simulation Mode)"),
            ("Gran Turismo 2 (USA)", 2),
        )
        self.assertEqual(
            parse_multidisc_info("Command & Conquer (USA) (Disc 1) (GDI)"),
            ("Command & Conquer (USA)", 1),
        )
        self.assertEqual(
            parse_multidisc_info("Command & Conquer (USA) (Disc 2) (Nod)"),
            ("Command & Conquer (USA)", 2),
        )

        # False positives must remain None
        self.assertIsNone(parse_multidisc_info("Sonic CD (USA)"))
        self.assertIsNone(parse_multidisc_info("Sidearms (USA)"))
        self.assertIsNone(parse_multidisc_info("Metal Gear Solid (USA)"))

        # Folder-derived disc tokens
        self.assertEqual(extract_folder_disc_number(Path("/roms/Final Fantasy VII/CD1/game.cue")), 1)
        self.assertEqual(extract_folder_disc_number(Path("/roms/Final Fantasy VII/Disc 2/track.cue")), 2)
        self.assertEqual(extract_folder_disc_number(Path("/roms/Metroid/Side B/disk.fds")), 2)


class TestCompanionClaimingAndDescriptors(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(CONFIG_PATH)

    def test_ccd_mds_wbfs_and_cue_sidecar_claiming_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
            ps1_img = _build_iso9660_image(
                sector_size=2352,
                data_offset=24,
                sys_ident="PLAYSTATION",
                files={"SYSTEM.CNF;1": b"BOOT = cdrom:\\SLUS_005.94;1\r\n"},
                total_sectors=48,
            )

            # 1. CloneCD `.ccd` + `.img` + `.sub`
            ccd_dir = root / "ccd_case"
            ccd_dir.mkdir()
            ccd_f = ccd_dir / "Tekken 3 (USA).ccd"
            img_f = ccd_dir / "Tekken 3 (USA).img"
            sub_f = ccd_dir / "Tekken 3 (USA).sub"
            ccd_f.write_text("[CloneCD]\nVersion=3\n", encoding="utf-8")
            img_f.write_bytes(ps1_img)
            sub_f.write_bytes(b"\x00" * 1024)

            self.assertEqual(parse_ccd_companions(ccd_f), [img_f.resolve(), sub_f.resolve()])
            ccd_items = identify_directory(ccd_dir)
            self.assertEqual(len(ccd_items), 1)
            self.assertEqual(ccd_items[0].system_id, "psx")
            self.assertEqual(ccd_items[0].primary_file, ccd_f.resolve())
            self.assertIn(img_f.resolve(), ccd_items[0].companion_files)
            self.assertIn(sub_f.resolve(), ccd_items[0].companion_files)
            self.assertEqual(find_claiming_descriptor_in_dir(img_f, ccd_dir), ccd_f.resolve())
            self.assertEqual(find_claiming_descriptor_in_dir(sub_f, ccd_dir), ccd_f.resolve())

            # 2. Alcohol 120% `.mds` + `.mdf`
            mds_dir = root / "mds_case"
            mds_dir.mkdir()
            mds_f = mds_dir / "Ridge Racer (USA).mds"
            mdf_f = mds_dir / "Ridge Racer (USA).mdf"
            mds_f.write_bytes(b"MEDIA DESCRIPTOR" + b"\x00" * 64)
            mdf_f.write_bytes(ps1_img)

            self.assertEqual(parse_mds_companions(mds_f), [mdf_f.resolve()])
            mds_items = identify_directory(mds_dir)
            self.assertEqual(len(mds_items), 1)
            self.assertEqual(mds_items[0].system_id, "psx")
            self.assertEqual(mds_items[0].primary_file, mds_f.resolve())
            self.assertEqual(find_claiming_descriptor_in_dir(mdf_f, mds_dir), mds_f.resolve())

            # 3. Split Wii `.wbfs` + `.wbf1` + `.wbf2` (`.wbf1` sorts before `.wbfs` alphabetically!)
            wbfs_dir = root / "wbfs_case"
            wbfs_dir.mkdir()
            wbfs_f = wbfs_dir / "Super Mario Galaxy (USA).wbfs"
            wbf1_f = wbfs_dir / "Super Mario Galaxy (USA).wbf1"
            wbf2_f = wbfs_dir / "Super Mario Galaxy (USA).wbf2"
            wbuf = bytearray(0x400)
            wbuf[0:4] = b"WBFS"
            wbuf[0x200:0x206] = b"RMGE01"
            wbuf[0x218:0x21C] = b"\x5d\x1c\x9e\xa3"
            wbfs_f.write_bytes(bytes(wbuf))
            wbf1_f.write_bytes(b"\x00" * 1024)
            wbf2_f.write_bytes(b"\x00" * 1024)

            wbfs_items = identify_directory(wbfs_dir)
            self.assertEqual(len(wbfs_items), 1)
            self.assertEqual(wbfs_items[0].system_id, "wii")
            self.assertEqual(wbfs_items[0].companion_files, (wbf1_f.resolve(), wbf2_f.resolve()))
            self.assertEqual(find_claiming_descriptor_in_dir(wbf1_f, wbfs_dir), wbfs_f.resolve())

            # Watcher probe must fail if `.wbf1` has an active `.part` temp sibling!
            ready_ok, sig_ok = probe_target_snapshot(wbfs_f)
            self.assertTrue(ready_ok)
            self.assertEqual(sig_ok[0], 3)
            temp_marker = wbfs_dir / f"{wbf1_f.name}.part"
            temp_marker.write_bytes(b"downloading")
            ready_busy, _ = probe_target_snapshot(wbfs_f)
            self.assertFalse(ready_busy)
            temp_marker.unlink()

            # 4. Loose `.cue` + `.bin` + `.sbi` + `.sub` finalized together cleanly in drop/
            if cfg.binaries.chdman:
                drop = cfg.paths.watch_dir
                cue_d = drop / "Final Fantasy IX (Europe).cue"
                bin_d = drop / "Final Fantasy IX (Europe).bin"
                sbi_d = drop / "Final Fantasy IX (Europe).sbi"
                sub_d = drop / "Final Fantasy IX (Europe).sub"
                bin_d.write_bytes(ps1_img)
                cue_d.write_text(
                    'FILE "Final Fantasy IX (Europe).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
                    encoding="utf-8",
                )
                sbi_d.write_bytes(b"SBI\x00" * 16)
                sub_d.write_bytes(b"\x11" * 128)

                cands = discover_watch_candidates(drop, cfg)
                self.assertEqual(cands, [cue_d.resolve()])

                out = ingest_target(cue_d, cfg)
                self.assertEqual(out.quarantined_files, ())
                self.assertFalse(cue_d.exists())
                self.assertFalse(bin_d.exists())
                self.assertFalse(sbi_d.exists())
                self.assertFalse(sub_d.exists())
                self.assertTrue((cfg.paths.processed_dir / sbi_d.name).is_file())
                self.assertTrue((cfg.paths.processed_dir / sub_d.name).is_file())

                # 5. Live `.ccd`+`.img`+`.sub` and `.mds`+`.mdf` conversion to `.chd` & full companion cleanup!
                ccd_live = drop / "Tekken 3 (USA).ccd"
                img_live = drop / "Tekken 3 (USA).img"
                sub_live = drop / "Tekken 3 (USA).sub"
                ccd_live.write_text("[CloneCD]\nVersion=3\n", encoding="utf-8")
                img_live.write_bytes(ps1_img)
                sub_live.write_bytes(b"\x22" * 128)
                out_ccd = ingest_target(ccd_live, cfg)
                self.assertEqual(out_ccd.quarantined_files, ())
                self.assertTrue((cfg.paths.library_root / "psx" / "Tekken 3 (USA).chd").is_file())
                self.assertFalse(ccd_live.exists())
                self.assertFalse(img_live.exists())
                self.assertFalse(sub_live.exists())
                self.assertTrue((cfg.paths.processed_dir / sub_live.name).is_file())

                mds_live = drop / "Ridge Racer (USA).mds"
                mdf_live = drop / "Ridge Racer (USA).mdf"
                mds_live.write_bytes(b"MEDIA DESCRIPTOR" + b"\x00" * 64)
                mdf_live.write_bytes(ps1_img)
                out_mds = ingest_target(mds_live, cfg)
                self.assertEqual(out_mds.quarantined_files, ())
                self.assertTrue((cfg.paths.library_root / "psx" / "Ridge Racer (USA).chd").is_file())
                self.assertFalse(mds_live.exists())
                self.assertFalse(mdf_live.exists())
                self.assertTrue((cfg.paths.processed_dir / mdf_live.name).is_file())


class TestMultipartSingleStreamAndUnEcm(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(CONFIG_PATH)

    def test_classify_multipart_rar_legacy_rar_and_split_7z_watcher_locks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # 1. Modern RAR `.part01.rar` + `.part02.rar`
            p1 = d / "Game.part01.rar"
            p2 = d / "Game.part02.rar"
            p1.write_bytes(b"Rar!\x1a\x07\x00" + b"A" * 128)
            p2.write_bytes(b"B" * 128)
            self.assertEqual(classify_multipart_archive(p1), (p1.resolve(), [p1.resolve(), p2.resolve()]))
            self.assertEqual(classify_multipart_archive(p2), (p1.resolve(), [p1.resolve(), p2.resolve()]))
            self.assertFalse(is_secondary_multipart_volume(p1))
            self.assertTrue(is_secondary_multipart_volume(p2))
            self.assertEqual(find_claiming_descriptor_in_dir(p2, d), p1.resolve())
            self.assertEqual(discover_watch_candidates(d), [p1.resolve()])

            # Secondary part locked -> `probe_target_snapshot(p1)` MUST return False!
            fh = p2.open("ab")
            try:
                if sys.platform != "win32":
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                ready_locked, _ = probe_target_snapshot(p1)
                self.assertFalse(ready_locked)
            finally:
                fh.close()
            ready_unlocked, sig = probe_target_snapshot(p1)
            self.assertTrue(ready_unlocked)
            self.assertEqual(sig[0], 2)

            # 2. Legacy RAR `.rar` + `.r00` + `.r01` vs standalone `.rar`
            d2 = Path(tmp) / "legacy"
            d2.mkdir()
            solo = d2 / "Solo.rar"
            solo.write_bytes(b"Rar!" + b"0" * 64)
            self.assertIsNone(classify_multipart_archive(solo))

            leg_rar = d2 / "LegacyGame.rar"
            leg_r00 = d2 / "LegacyGame.r00"
            leg_r01 = d2 / "LegacyGame.r01"
            leg_rar.write_bytes(b"Rar!" + b"1" * 64)
            leg_r00.write_bytes(b"2" * 64)
            leg_r01.write_bytes(b"3" * 64)
            self.assertEqual(
                classify_multipart_archive(leg_r00),
                (leg_rar.resolve(), [leg_rar.resolve(), leg_r00.resolve(), leg_r01.resolve()]),
            )
            self.assertEqual(find_claiming_descriptor_in_dir(leg_r01, d2), leg_rar.resolve())

            # 3. Split `.7z.001` arriving AFTER `.7z.002` -> `.7z.002` is never queued alone!
            d3 = Path(tmp) / "split7z"
            d3.mkdir()
            s2 = d3 / "Chrono.7z.002"
            s2.write_bytes(b"Z" * 64)
            self.assertTrue(is_secondary_multipart_volume(s2))
            self.assertFalse(is_archive(s2))
            self.assertEqual(discover_watch_candidates(d3), [])
            s1 = d3 / "Chrono.7z.001"
            s1.write_bytes(b"7z\xbc\xaf\x27\x1c" + b"A" * 64)
            self.assertTrue(is_archive(s1))
            self.assertEqual(discover_watch_candidates(d3), [s1.resolve()])

    def test_real_split_7z_001_002_end_to_end_ingestion_and_cleanup(self) -> None:
        seven_zip = self.base_config.binaries.seven_zip
        if not seven_zip:
            self.skipTest("Requires 7z")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
            src_rom = root / "Metroid Fusion (USA).gba"
            src_rom.write_bytes(_build_gba_rom(title="METROID4", code="AMTJ", size=0x4000))

            split_base = cfg.paths.watch_dir / "Metroid Fusion (USA) (romsfun.co).7z"
            subprocess.run(
                [str(seven_zip), "a", "-mx=0", "-v4k", "-y", str(split_base), str(src_rom)],
                check=True,
                capture_output=True,
            )
            part1 = cfg.paths.watch_dir / "Metroid Fusion (USA) (romsfun.co).7z.001"
            part2 = cfg.paths.watch_dir / "Metroid Fusion (USA) (romsfun.co).7z.002"
            self.assertTrue(part1.is_file())
            self.assertTrue(part2.is_file())

            cands = discover_watch_candidates(cfg.paths.watch_dir, cfg)
            self.assertEqual(cands, [part1.resolve()])

            outcomes, errs = scan_watch_dir_once(cfg, dry_run=False, verify_stability=True)
            self.assertEqual(errs, 0)
            self.assertEqual(len(outcomes), 1)
            self.assertTrue((cfg.paths.library_root / "gba" / "Metroid Fusion (USA).gba").is_file())
            # ALL split parts must be finalized out of drop/ into processed/!
            self.assertFalse(part1.exists())
            self.assertFalse(part2.exists())
            self.assertTrue((cfg.paths.processed_dir / part1.name).is_file())
            self.assertTrue((cfg.paths.processed_dir / part2.name).is_file())

    def test_pure_python_unecm_roundtrip_corruption_check_and_chd_ingestion(self) -> None:
        ps1_img = _build_iso9660_image(
            sector_size=2352,
            data_offset=24,
            sys_ident="PLAYSTATION",
            files={"SYSTEM.CNF;1": b"BOOT = cdrom:\\SLUS_000.67;1\r\n"},
            total_sectors=48,
        )
        ecm_bytes, expected_bin = _build_ecm_from_mode2_psx_image(ps1_img)

        # 1. Exact bit-for-bit reconstruction of Mode 2 XA Form 1 image
        out_buf = io.BytesIO()
        written = unecm_stream(io.BytesIO(ecm_bytes), out_buf)
        self.assertEqual(written, len(expected_bin))
        self.assertEqual(out_buf.getvalue(), expected_bin)

        # 2. Corrupted EDC footer must raise ArchiveError
        corrupt_ecm = ecm_bytes[:-1] + bytes([ecm_bytes[-1] ^ 0xFF])
        with self.assertRaises(ArchiveError):
            unecm_stream(io.BytesIO(corrupt_ecm), io.BytesIO())

        # 3. Mode 1 (Type 1) & Mode 2 Form 2 (Type 3) reconstruction check
        m1_sec = bytearray(2352)
        m1_sec[0x000:0x00C] = b"\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00"
        m1_sec[0x00C:0x00F] = b"\x00\x02\x10"
        m1_sec[0x00F] = 0x01
        m1_sec[0x010:0x810] = bytes(i & 0xFF for i in range(2048))
        _ecm_eccedc_generate(m1_sec, 1)

        m2f2_sec = bytearray(2352)
        m2f2_sec[0x014:0x018] = b"\x01\x02\x20\x00"
        m2f2_sec[0x018:0x92C] = bytes((i * 3) & 0xFF for i in range(2324))
        _ecm_eccedc_generate(m2f2_sec, 3)

        mixed_expected = bytes(m1_sec) + bytes(m2f2_sec[0x010:0x930])
        mixed_ecm = (
            b"ECM\x00"
            + _encode_ecm_varint(1, 0) + bytes(m1_sec[0x00C:0x00F]) + bytes(m1_sec[0x010:0x810])
            + _encode_ecm_varint(3, 0) + bytes(m2f2_sec[0x014:0x92C])
            + _encode_ecm_varint(0, 0xFFFFFFFF)
            + _ecm_edc_update(0, mixed_expected).to_bytes(4, "little")
        )
        mixed_out = io.BytesIO()
        unecm_stream(io.BytesIO(mixed_ecm), mixed_out)
        self.assertEqual(mixed_out.getvalue(), mixed_expected)

        # 4. End-to-end `.bin.ecm` inside `.zip` alongside `.cue` -> un-ECMs in place -> `.chd`!
        chdman = self.base_config.binaries.chdman
        if chdman:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
                ecm_zip = cfg.paths.watch_dir / "Castlevania - SOTN (USA) (romsfun.co).zip"
                with zipfile.ZipFile(ecm_zip, "w") as zf:
                    zf.writestr("Castlevania - SOTN (USA).bin.ecm", ecm_bytes)
                    zf.writestr(
                        "Castlevania - SOTN (USA).cue",
                        'FILE "Castlevania - SOTN (USA).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
                    )
                out = ingest_target(ecm_zip, cfg)
                self.assertEqual(out.quarantined_files, ())
                self.assertTrue((cfg.paths.library_root / "psx" / "Castlevania - SOTN (USA).chd").is_file())

                # 5. Standalone loose `.bin.ecm` (no `.cue`, no `.zip`) -> un-ECM -> synth `.cue` -> `.chd`!
                solo_ecm = cfg.paths.watch_dir / "Silent Hill (USA) (romsfun.co).bin.ecm"
                solo_ecm.write_bytes(ecm_bytes)
                out_solo = ingest_target(solo_ecm, cfg)
                self.assertEqual(out_solo.quarantined_files, ())
                self.assertTrue((cfg.paths.library_root / "psx" / "Silent Hill (USA).chd").is_file())
                self.assertFalse(solo_ecm.exists())
                self.assertTrue((cfg.paths.processed_dir / solo_ecm.name).is_file())

    def test_single_stream_gz_xz_bz2_and_zst_ingestion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
            gba_bytes = _build_gba_rom(title="GOLDEN SUN", code="AGSE", size=0x4000)

            gz_p = cfg.paths.watch_dir / "Golden Sun (USA).gba.gz"
            gz_p.write_bytes(gzip.compress(gba_bytes))

            xz_p = cfg.paths.watch_dir / "Golden Sun 2 (USA).gba.xz"
            xz_p.write_bytes(lzma.compress(gba_bytes))

            bz2_p = cfg.paths.watch_dir / "Golden Sun 3 (USA).gba.bz2"
            bz2_p.write_bytes(bz2.compress(gba_bytes))

            for arc_p, expected_name in (
                (gz_p, "Golden Sun (USA).gba"),
                (xz_p, "Golden Sun 2 (USA).gba"),
                (bz2_p, "Golden Sun 3 (USA).gba"),
            ):
                out = ingest_target(arc_p, cfg)
                self.assertEqual(out.quarantined_files, ())
                self.assertTrue((cfg.paths.library_root / "gba" / expected_name).is_file())

            # Test `.zst` when Python 3.14 `compression.zstd` is available
            try:
                from compression import zstd as stdlib_zstd  # type: ignore[import-not-found]
            except ImportError:
                stdlib_zstd = None
            if stdlib_zstd is not None:
                zst_p = cfg.paths.watch_dir / "Golden Sun 4 (USA).gba.zst"
                zst_p.write_bytes(stdlib_zstd.compress(gba_bytes))
                out_zst = ingest_target(zst_p, cfg)
                self.assertEqual(out_zst.quarantined_files, ())
                self.assertTrue((cfg.paths.library_root / "gba" / "Golden Sun 4 (USA).gba").is_file())


class TestBoundedRecursiveArchivesAndPlatformHints(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(CONFIG_PATH)

    def test_nested_archive_depth2_and_inner_arcade_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
            gba_bytes = _build_gba_rom(title="MINISH CAP", code="BZME", size=0x4000)

            # Depth-2 nested `.zip` -> `.zip` -> `.zip` -> `.gba`
            lvl2_buf = io.BytesIO()
            with zipfile.ZipFile(lvl2_buf, "w") as z2:
                z2.writestr("The Legend of Zelda - The Minish Cap (USA).gba", gba_bytes)
            lvl1_buf = io.BytesIO()
            with zipfile.ZipFile(lvl1_buf, "w") as z1:
                z1.writestr("inner_layer.zip", lvl2_buf.getvalue())
            outer_zip = cfg.paths.watch_dir / "Zelda Release (romsfun.co).zip"
            with zipfile.ZipFile(outer_zip, "w") as z0:
                z0.writestr("scene_pack.zip", lvl1_buf.getvalue())

            # Dry-run AND live run must both succeed cleanly!
            dry_out = ingest_target(outer_zip, cfg, dry_run=True)
            self.assertEqual(dry_out.quarantined_files, ())
            self.assertEqual(len(dry_out.routed_files), 1)

            live_out = ingest_target(outer_zip, cfg)
            self.assertEqual(live_out.quarantined_files, ())
            self.assertTrue(
                (cfg.paths.library_root / "gba" / "The Legend of Zelda - The Minish Cap (USA).gba").is_file()
            )

            # Outer `.zip` containing an inner Arcade romset (`sfiii3.zip`) MUST NOT extract `sfiii3.zip`!
            arcade_inner = io.BytesIO()
            with zipfile.ZipFile(arcade_inner, "w") as za:
                za.writestr("10", b"\xaa" * 512)
                za.writestr("20", b"\xbb" * 512)
            arcade_pack = cfg.paths.watch_dir / "ArcadeBundle.zip"
            with zipfile.ZipFile(arcade_pack, "w") as zp:
                zp.writestr("sfiii3.zip", arcade_inner.getvalue())

            arc_out = ingest_target(arcade_pack, cfg)
            self.assertEqual(arc_out.quarantined_files, ())
            self.assertTrue((cfg.paths.library_root / "cps3" / "sfiii3.zip").is_file())

    def test_drop_platform_bucket_hint_tiebreaker_and_tier1_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
            cfg_no_chdman = replace(cfg, binaries=replace(cfg.binaries, chdman=None))

            # 1. Pre-compressed `.chd` inside `drop/psx/` when `chdman` is absent -> Tier-3 hint routes to `psx/`!
            psx_bucket = cfg_no_chdman.paths.watch_dir / "psx"
            psx_bucket.mkdir()
            fake_chd = psx_bucket / "MysteryGame (USA).chd"
            fake_chd.write_bytes(b"MComprHD" + (b"\x00" * 120))
            self.assertEqual(
                resolve_platform_hint_for_path(fake_chd, cfg_no_chdman.paths.watch_dir, cfg_no_chdman.systems),
                "psx",
            )
            res_hint = identify_single_file(fake_chd, chdman_bin=None, platform_hint="psx")
            self.assertEqual(res_hint.system_id, "psx")
            self.assertEqual(res_hint.method, DetectionMethod.PLATFORM_BUCKET_HINT)

            out_chd = ingest_target(fake_chd, cfg_no_chdman)
            self.assertEqual(out_chd.quarantined_files, ())
            self.assertTrue((cfg_no_chdman.paths.library_root / "psx" / "MysteryGame (USA).chd").is_file())

            # 2. Tier-1 binary magic MUST override wrong bucket (`drop/ps2/` containing real GameCube `.iso`)!
            ps2_bucket = cfg_no_chdman.paths.watch_dir / "ps2"
            ps2_bucket.mkdir()
            gc_in_ps2 = ps2_bucket / "Melee.iso"
            gc_buf = bytearray(0x100)
            gc_buf[0:6] = b"GALE01"
            gc_buf[0x1C:0x20] = b"\xc2\x33\x9f\x3d"
            gc_in_ps2.write_bytes(bytes(gc_buf))
            res_gc = identify_single_file(gc_in_ps2, platform_hint="ps2")
            self.assertEqual(res_gc.system_id, "gc")
            self.assertEqual(res_gc.method, DetectionMethod.BINARY_MAGIC)

            # 3. Corrupt HTML error page inside `drop/gba/` MUST still quarantine (never rescued by hint!)
            gba_bucket = cfg_no_chdman.paths.watch_dir / "gba"
            gba_bucket.mkdir()
            html_gba = gba_bucket / "Broken.gba"
            html_gba.write_bytes(b"<!DOCTYPE html><html><body>404 Not Found</body></html>")
            out_html = ingest_target(html_gba, cfg_no_chdman)
            self.assertEqual(len(out_html.quarantined_files), 1)
            self.assertEqual(out_html.routed_files, ())


class TestOuterFirstNamingCsoAndOverwriteGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(CONFIG_PATH)

    def test_outer_first_eboot_multidisc_folder_generic_fallback_and_multipack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)

            sfo_sotn = _build_sfo({
                "TITLE": "Castlevania: Symphony of the Night",
                "DISC_ID": "SLUS00067",
            })
            pbp_sotn = _build_pbp_bytes(sfo_bytes=sfo_sotn, is_ps1=True)

            # 1. Single-game archive with generic `SLUS00067/EBOOT.PBP` -> outer sanitized stem wins!
            arc_sotn = cfg.paths.watch_dir / "Castlevania - SOTN (romsfun.co).zip"
            with zipfile.ZipFile(arc_sotn, "w") as zf:
                zf.writestr("SLUS00067/EBOOT.PBP", pbp_sotn)
            out_sotn = ingest_target(arc_sotn, cfg)
            self.assertEqual(out_sotn.quarantined_files, ())
            self.assertTrue((cfg.paths.library_root / "psx" / "Castlevania - SOTN.pbp").is_file())

            # 2. Numeric outer archive `849201.zip` + generic `SLUS00067/EBOOT.PBP` -> binary `PARAM.SFO` title!
            arc_num = cfg.paths.watch_dir / "849201.zip"
            with zipfile.ZipFile(arc_num, "w") as zf:
                zf.writestr("SLUS00067/EBOOT.PBP", pbp_sotn)
            out_num = ingest_target(arc_num, cfg)
            self.assertEqual(out_num.quarantined_files, ())
            self.assertTrue(
                (cfg.paths.library_root / "psx" / "Castlevania - Symphony of the Night.pbp").is_file()
            )

            # 3. Multi-game pack with generic inner filenames -> preserves individuality via game subfolders!
            snes_a = _build_snes_rom(title=b"SUPER METROID        ", header_offset=0x7FC0, map_mode=0x20)
            snes_b = _build_snes_rom(title=b"EARTHBOUND           ", header_offset=0xFFC0, map_mode=0x21)
            pack_zip = cfg.paths.watch_dir / "SNES Classics Pack.zip"
            with zipfile.ZipFile(pack_zip, "w") as zf:
                zf.writestr("Super Metroid (USA)/game.sfc", snes_a)
                zf.writestr("EarthBound (USA)/rom.sfc", snes_b)
            out_pack = ingest_target(pack_zip, cfg)
            self.assertEqual(out_pack.quarantined_files, ())
            self.assertTrue((cfg.paths.library_root / "snes" / "Super Metroid (USA).sfc").is_file())
            self.assertTrue((cfg.paths.library_root / "snes" / "EarthBound (USA).sfc").is_file())

            # 4. Multi-disc archive with `CD1/game.cue` + `CD2/game.cue` -> outer stem + `(Disc 1)`/`(Disc 2)`!
            if cfg.binaries.chdman:
                cfg_m3u = replace(cfg, conversion=replace(cfg.conversion, psx_multidisc_pbp=False))
                ps1_d1 = _build_iso9660_image(
                    sector_size=2352,
                    data_offset=24,
                    sys_ident="PLAYSTATION",
                    files={"SYSTEM.CNF;1": b"BOOT = cdrom:\\SCUS_941.63;1\r\n"},
                    total_sectors=48,
                )
                ps1_d2 = _build_iso9660_image(
                    sector_size=2352,
                    data_offset=24,
                    sys_ident="PLAYSTATION",
                    files={"SYSTEM.CNF;1": b"BOOT = cdrom:\\SCUS_941.64;1\r\n"},
                    total_sectors=48,
                )
                ff7_zip = cfg_m3u.paths.watch_dir / "Final Fantasy VII (USA) (romsfun.co).zip"
                with zipfile.ZipFile(ff7_zip, "w") as zf:
                    zf.writestr("CD1/game.bin", ps1_d1)
                    zf.writestr("CD1/game.cue", 'FILE "game.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n')
                    zf.writestr("CD2/game.bin", ps1_d2)
                    zf.writestr("CD2/game.cue", 'FILE "game.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n')

                out_ff7 = ingest_target(ff7_zip, cfg_m3u)
                self.assertEqual(out_ff7.quarantined_files, ())
                psx_dir = cfg_m3u.paths.library_root / "psx"
                self.assertTrue((psx_dir / "_discs" / "Final Fantasy VII (USA) (Disc 1).chd").is_file())
                self.assertTrue((psx_dir / "_discs" / "Final Fantasy VII (USA) (Disc 2).chd").is_file())
                self.assertTrue((psx_dir / "Final Fantasy VII (USA).m3u").is_file())

                # 5. Multi-disc with disc-specific subtitles preserves `(Arcade Disc)`/`(Evolution Disc)`
                #    in `_discs/` while grouping both into a single `Rival Schools (USA).m3u`!
                rs_zip = cfg_m3u.paths.watch_dir / "Rival Schools (USA).zip"
                with zipfile.ZipFile(rs_zip, "w") as zf:
                    zf.writestr("Rival Schools (USA) (Disc 1) (Arcade Disc).bin", ps1_d1)
                    zf.writestr(
                        "Rival Schools (USA) (Disc 1) (Arcade Disc).cue",
                        'FILE "Rival Schools (USA) (Disc 1) (Arcade Disc).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
                    )
                    zf.writestr("Rival Schools (USA) (Disc 2) (Evolution Disc).bin", ps1_d2)
                    zf.writestr(
                        "Rival Schools (USA) (Disc 2) (Evolution Disc).cue",
                        'FILE "Rival Schools (USA) (Disc 2) (Evolution Disc).bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
                    )
                out_rs = ingest_target(rs_zip, cfg_m3u)
                self.assertEqual(out_rs.quarantined_files, ())
                self.assertTrue((psx_dir / "_discs" / "Rival Schools (USA) (Disc 1) (Arcade Disc).chd").is_file())
                self.assertTrue((psx_dir / "_discs" / "Rival Schools (USA) (Disc 2) (Evolution Disc).chd").is_file())
                rs_m3u = psx_dir / "Rival Schools (USA).m3u"
                self.assertTrue(rs_m3u.is_file())
                self.assertEqual(
                    rs_m3u.read_text(encoding="utf-8").splitlines(),
                    [
                        "_discs/Rival Schools (USA) (Disc 1) (Arcade Disc).chd",
                        "_discs/Rival Schools (USA) (Disc 2) (Evolution Disc).chd",
                    ],
                )

    def test_3ds_rename_uses_clean_stem_stripping_watermark(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)
            dec_3ds = cfg.paths.watch_dir / "Mario Kart 7 (USA) (romsfun.co).3ds"
            buf_dec = bytearray(0x4200)
            buf_dec[0x100:0x104] = b"NCSD"
            buf_dec[0x120:0x124] = (0x20).to_bytes(4, "little")
            buf_dec[0x4100:0x4104] = b"NCCH"
            buf_dec[0x418F] = 0x04
            dec_3ds.write_bytes(bytes(buf_dec))

            out = ingest_target(dec_3ds, cfg)
            self.assertEqual(out.quarantined_files, ())
            self.assertTrue((cfg.paths.library_root / "3ds" / "Mario Kart 7 (USA).cci").is_file())

    def test_psp_and_ps2_cso_zso_convert_to_chd(self) -> None:
        chdman = self.base_config.binaries.chdman
        if not chdman:
            self.skipTest("Requires chdman")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = _make_isolated_config(self.base_config, root, PostProcessAction.MOVE)

            # 1. PSP `.cso` -> decompressed in `.staging/` -> `chdman createdvd -hs 2048` -> `.chd`
            psp_sfo = _build_sfo({"TITLE": "Crisis Core", "DISC_ID": "ULUS10336"})
            psp_iso = _build_minimal_iso(
                sys_ident=b"PSP GAME",
                root_files={b"UMD_DATA.BIN": b"ULUS-10336|0001"},
                subdir=(b"PSP_GAME", {b"PARAM.SFO": psp_sfo}),
                total_sectors=64,
            )
            psp_cso = cfg.paths.watch_dir / "Crisis Core (USA) (romsfun.co).cso"
            psp_cso.write_bytes(_pack_ciso_or_ziso(psp_iso, magic=b"CISO"))

            out_psp = ingest_target(psp_cso, cfg)
            self.assertEqual(out_psp.quarantined_files, ())
            psp_chd = cfg.paths.library_root / "psp" / "Crisis Core (USA).chd"
            self.assertTrue(psp_chd.is_file())
            self.assertEqual(psp_chd.read_bytes()[:8], b"MComprHD")
            self.assertEqual(int.from_bytes(psp_chd.read_bytes()[56:60], "big"), 2048)

            # 2. PSP `.zso` (LZ4) -> `.chd`
            psp_zso = cfg.paths.watch_dir / "Lumines (USA).zso"
            psp_zso.write_bytes(_pack_ciso_or_ziso(psp_iso, magic=b"ZISO"))
            out_zso = ingest_target(psp_zso, cfg)
            self.assertEqual(out_zso.quarantined_files, ())
            self.assertTrue((cfg.paths.library_root / "psp" / "Lumines (USA).chd").is_file())

            # 3. PS2 `.cso` -> `.chd` in `ps2/` (NOT `psp/`!)
            ps2_iso = bytearray(
                _build_minimal_iso(
                    sys_ident=b"PLAYSTATION",
                    root_files={b"SYSTEM.CNF": b"BOOT2 = cdrom0:\\SLUS_203.12;1\r\nVER = 1.00\r\n"},
                    total_sectors=64,
                )
            )
            # Stamp UDF marker in sector 32 (unused sector) so PS2 is treated as DVD (`createdvd`)
            ps2_iso[32 * 2048 : 32 * 2048 + 12] = b"\x00BEA01\x01NSR02"
            ps2_cso = cfg.paths.watch_dir / "Final Fantasy X (USA).cso"
            ps2_cso.write_bytes(_pack_ciso_or_ziso(bytes(ps2_iso), magic=b"CISO"))
            out_ps2 = ingest_target(ps2_cso, cfg)
            self.assertEqual(out_ps2.quarantined_files, ())
            self.assertTrue((cfg.paths.library_root / "ps2" / "Final Fantasy X (USA).chd").is_file())
            self.assertEqual(list(cfg.paths.staging_dir.iterdir()), [])

    def test_overwrite_guard_disambiguates_generic_name_collision_by_serial(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dest_dir = Path(tmp) / "nas_psx"
            dest_dir.mkdir()
            src1 = Path(tmp) / "game1.chd"
            src2 = Path(tmp) / "game2.chd"
            src1.write_bytes(b"GAME_ONE_PAYLOAD" * 100)
            src2.write_bytes(b"GAME_TWO_DIFFERENT_SIZE" * 150)

            p1 = atomic_copy_to_destination(
                src1,
                dest_dir,
                dest_name="Game.chd",
                product_serial="SLUS-00111",
                from_generic_stem=True,
            )
            self.assertEqual(p1.name, "Game.chd")

            # Second unrelated game with generic stem & different size MUST disambiguate with serial!
            p2 = atomic_copy_to_destination(
                src2,
                dest_dir,
                dest_name="Game.chd",
                product_serial="SLUS-00594",
                from_generic_stem=True,
            )
            self.assertEqual(p2.name, "Game [SLUS-00594].chd")
            self.assertTrue(p1.is_file())
            self.assertTrue(p2.is_file())
            self.assertEqual(p1.stat().st_size, src1.stat().st_size)
            self.assertEqual(p2.stat().st_size, src2.stat().st_size)

            # Intentional upgrade policy replaces in-place as expected
            p3 = atomic_copy_to_destination(
                src2,
                dest_dir,
                dest_name="Game.chd",
                overwrite_policy="upgrade",
                product_serial="SLUS-00594",
                from_generic_stem=True,
            )
            self.assertEqual(p3.name, "Game.chd")
            self.assertEqual(p3.stat().st_size, src2.stat().st_size)

            # End-to-end via `ingest_target`: two unrelated generic `EBOOT.PBP` files with same
            # internal title & different serials/sizes must NOT overwrite each other on NAS!
            cfg = _make_isolated_config(self.base_config, Path(tmp) / "e2e_guard", PostProcessAction.MOVE)
            pbp_a = _build_pbp_bytes(
                _build_sfo({"TITLE": "Arcade Classics", "DISC_ID": "SLUS00101"}), is_ps1=True
            ) + (b"\xAA" * 64)
            pbp_b = _build_pbp_bytes(
                _build_sfo({"TITLE": "Arcade Classics", "DISC_ID": "SLUS00202"}), is_ps1=True
            ) + (b"\xBB" * 512)
            eb_a = cfg.paths.watch_dir / "EBOOT.PBP"
            eb_a.write_bytes(pbp_a)
            ingest_target(eb_a, cfg)
            eb_b = cfg.paths.watch_dir / "EBOOT.PBP"
            eb_b.write_bytes(pbp_b)
            ingest_target(eb_b, cfg)
            psx_dir = cfg.paths.library_root / "psx"
            self.assertTrue((psx_dir / "Arcade Classics.pbp").is_file())
            self.assertTrue((psx_dir / "Arcade Classics [SLUS00202].pbp").is_file())


if __name__ == "__main__":
    unittest.main()
