"""Unit & integration tests for v0.5.0 Phase 1: Switch safety, optical data-track seeking, GCZ/CHD, and patcher fixes."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import zlib

from src.archive_handler import extract_header_preview_to_staging, inspect_archive
from src.config_loader import load_config
from src.identifier import (
    identify_directory,
    identify_single_file,
    parse_cue_sheet,
    parse_cue_tracks,
    parse_gdi_sheet,
)
from src.models import DetectionMethod, PathSettings, PipelineConfig, PostProcessAction
from src.patcher import patch_and_route
from src.router import ingest_switch_bundle
from src.switch_bundler import (
    SwitchContentRole,
    _normalize_switch_title_key,
    find_nas_switch_family_files,
    has_explicit_addon_only_tag,
    probe_switch_source,
    switch_package_sort_key,
)
from tests.test_patcher import _build_bps_patch, _build_ups_patch
from tests.test_phase2 import _build_iso9660_dir_record, _build_iso9660_image
from tests.test_switch_bundler import _build_minimal_pfs0_with_tik

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


def _build_gcz(
    disc_head: bytes,
    *,
    sub_type: int,
    data_size: int,
    block_size: int = 16384,
    uncompressed: bool = False,
    truncate_data: bool = False,
) -> bytes:
    """Build a synthetic Dolphin `.gcz` container image."""
    block0_plain = disc_head.ljust(block_size, b"\x00")
    block0_payload = block0_plain if uncompressed else zlib.compress(block0_plain)
    num_blocks = 1
    hdr = struct.pack(
        "<IIQQII",
        0xB10BC001,
        sub_type,
        len(block0_payload),
        data_size,
        block_size,
        num_blocks,
    )
    raw_off0 = (1 << 63) if uncompressed else 0
    offsets = raw_off0.to_bytes(8, "little")
    hashes = (zlib.adler32(block0_payload) & 0xFFFFFFFF).to_bytes(4, "little")
    if truncate_data:
        return hdr + offsets + hashes
    return hdr + offsets + hashes + block0_payload


def _build_raw_cd_sector(mode: int, payload: bytes) -> bytes:
    """Build a 2352-byte raw CD sector with 12-byte sync header and Mode 1 or Mode 2 XA payload."""
    sec = bytearray(2352)
    sec[0:12] = b"\x00" + (b"\xff" * 10) + b"\x00"
    sec[15] = mode
    data_off = 24 if mode == 2 else 16
    sec[data_off : data_off + min(len(payload), 2048)] = payload[:2048]
    return bytes(sec)


def _build_pce_cd_data_track(num_sectors: int = 32) -> bytes:
    """Build a raw 2352B Mode 1 PC Engine CD data track with NEC IPL magic at Sector 1 offset 0x20."""
    out = bytearray()
    for lba in range(num_sectors):
        payload = bytearray(2048)
        if lba == 1:
            payload[0x20 : 0x20 + len(b"PC Engine CD-ROM SYSTEM")] = b"PC Engine CD-ROM SYSTEM"
        out.extend(_build_raw_cd_sector(1, bytes(payload)))
    return bytes(out)


def _build_chd_v5_with_metadata(meta_entries: list[tuple[bytes, bytes]], unit_bytes: int = 2448) -> bytes:
    """Build a minimal CHD v5 binary containing an uncompressed metadata linked list."""
    meta_offset = 128
    hdr = bytearray(128)
    hdr[0:8] = b"MComprHD"
    hdr[8:12] = (124).to_bytes(4, "big")
    hdr[12:16] = (5).to_bytes(4, "big")
    hdr[32:40] = (1024 * 1024).to_bytes(8, "big")  # logicalbytes
    hdr[48:56] = meta_offset.to_bytes(8, "big")
    hdr[56:60] = (unit_bytes * 8).to_bytes(4, "big")
    hdr[60:64] = unit_bytes.to_bytes(4, "big")

    blob = bytearray(hdr)
    cur_off = meta_offset
    for idx, (tag, payload) in enumerate(meta_entries):
        next_off = (cur_off + 16 + len(payload)) if idx + 1 < len(meta_entries) else 0
        mhdr = bytearray(16)
        mhdr[0:4] = tag[:4]
        mhdr[4] = 0x01
        mhdr[5:8] = len(payload).to_bytes(3, "big")
        mhdr[8:16] = next_off.to_bytes(8, "big")
        blob.extend(mhdr)
        blob.extend(payload)
        cur_off = next_off
    return bytes(blob)


class Phase1SafetyAndOpticalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(EXAMPLE_CONFIG)

    def _make_isolated_config(self, root: Path) -> PipelineConfig:
        drop = root / "drop"
        staging = root / ".staging"
        processed = root / "processed"
        quarantine = root / "quarantine"
        library = root / "library"
        for d in (drop, staging, processed, quarantine, library):
            d.mkdir(parents=True, exist_ok=True)
        paths = PathSettings(
            project_root=root,
            watch_dir=drop,
            staging_dir=staging,
            processed_dir=processed,
            quarantine_dir=quarantine,
            library_root=library,
            raw_library_root=str(library),
            auto_mount_smb=False,
        )
        return replace(
            self.base_config,
            paths=paths,
            general=replace(self.base_config.general, post_process_action=PostProcessAction.MOVE),
        )

    # ------------------------------------------------------------------
    # 1. Switch Bundler Cross-Game NAS Safety & TitleID Provenance
    # ------------------------------------------------------------------
    def test_switch_cross_game_nas_deletion_prevented_for_shared_franchise_prefix(self) -> None:
        """
        Dropping a Tears of the Kingdom update when Breath of the Wild is on the NAS must NEVER
        match Breath of the Wild or delete it from the NAS.
        """
        self.assertNotEqual(
            _normalize_switch_title_key("The Legend of Zelda - Breath of the Wild (USA)"),
            _normalize_switch_title_key("The Legend of Zelda - Tears of the Kingdom (USA)"),
        )
        self.assertNotEqual(
            _normalize_switch_title_key("Pokemon - Let's Go, Pikachu! (USA)"),
            _normalize_switch_title_key("Pokemon - Let's Go, Eevee! (USA)"),
        )
        # Bare 2-letter word `hr` must not truncate titles
        self.assertEqual(_normalize_switch_title_key("24 hr Racing (USA)"), "24 hr racing")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_isolated_config(Path(tmp))
            nas_switch = cfg.paths.library_root / "switch"
            nas_switch.mkdir(parents=True, exist_ok=True)
            drop = cfg.paths.watch_dir

            # Existing NAS game: Breath of the Wild (01007EF00011E000)
            botw_xci = nas_switch / "The Legend of Zelda - Breath of the Wild [01007EF00011E000].xci"
            botw_xci.write_bytes(b"BOTW_NAS_DONOR" * 128)

            # Incoming update for Tears of the Kingdom (0100F2C0115B6800 -> family 0100F2C0115B6000)
            totk_upd = drop / "The Legend of Zelda - Tears of the Kingdom [0100F2C0115B6800][v131072].nsp"
            totk_upd.write_bytes(_build_minimal_pfs0_with_tik("0100F2C0115B68000000000000000000"))

            # Direct NAS lookup must veto BOTW even if someone passes a matching title hint!
            donor, matches = find_nas_switch_family_files(
                nas_switch,
                "0100F2C0115B6000",
                cfg,
                game_title_hint="The Legend of Zelda - Breath of the Wild",
            )
            self.assertIsNone(donor)
            self.assertEqual(matches, [])

            # Full ingest must defer safely and leave BOTW completely untouched on NAS
            outcome = ingest_switch_bundle([totk_upd], cfg, dry_run=False)
            self.assertTrue(outcome.post_action_taken.startswith("deferred"))
            self.assertTrue(botw_xci.is_file())
            self.assertTrue(totk_upd.is_file())

    def test_switch_binary_tid_provenance_and_tightened_addon_keywords(self) -> None:
        # Bare English title words must NOT trigger add-on tags
        self.assertFalse(has_explicit_addon_only_tag("Patch Quest [0100ABCD00000000].nsp"))
        self.assertFalse(has_explicit_addon_only_tag("DLC Quest (USA).xci"))
        self.assertFalse(has_explicit_addon_only_tag("Update Island [0100BEEF00000000].nsp"))
        self.assertFalse(has_explicit_addon_only_tag("Fantasy Series - Patch Quest.xci"))

        # Explicit bracketed / parenthesized / delimiter-prefixed tags MUST still match
        self.assertTrue(has_explicit_addon_only_tag("Game [Update v1.2].nsp"))
        self.assertTrue(has_explicit_addon_only_tag("Game (DLC).nsp"))
        self.assertTrue(has_explicit_addon_only_tag("Game [3 DLCs].zip"))
        self.assertTrue(has_explicit_addon_only_tag("Game [Patch].nsp"))
        self.assertTrue(has_explicit_addon_only_tag("Game [UPD].nsp"))
        self.assertTrue(has_explicit_addon_only_tag("Game - Update v1.2.nsp"))
        self.assertTrue(has_explicit_addon_only_tag("Game_Update_v2.0.59001.nsp"))
        self.assertTrue(has_explicit_addon_only_tag("Game (1U+2D).xci"))

        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_isolated_config(Path(tmp))
            drop = cfg.paths.watch_dir

            # Base game whose title is "Patch Quest"
            patch_quest = drop / "Patch Quest [0100ABCD00000000].nsp"
            patch_quest.write_bytes(_build_minimal_pfs0_with_tik("0100ABCD000000000000000000000000"))
            info_pq = probe_switch_source(patch_quest, cfg)
            self.assertIsNotNone(info_pq)
            assert info_pq is not None
            self.assertTrue(info_pq.has_base)
            self.assertFalse(info_pq.is_addon_only)

            # Authoritative binary PFS0 BASE TID must NEVER be mutated to UPDATE/DLC by filename tag
            tricky_base = drop / "Odd Release [Patch] [0100111100000000].nsp"
            tricky_base.write_bytes(_build_minimal_pfs0_with_tik("01001111000000000000000000000000"))
            info_tricky = probe_switch_source(tricky_base, cfg)
            self.assertIsNotNone(info_tricky)
            assert info_tricky is not None
            self.assertEqual(info_tricky.roles, frozenset({SwitchContentRole.BASE}))
            self.assertEqual(switch_package_sort_key(tricky_base)[0], 0)  # BASE rank = 0

    # ------------------------------------------------------------------
    # 2. Dolphin `.gcz` Sniffer
    # ------------------------------------------------------------------
    def test_dolphin_gcz_sniffer_compressed_uncompressed_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            gc_head = bytearray(64)
            gc_head[0x1C:0x20] = b"\xc2\x33\x9f\x3d"
            gc_gcz = tdir / "Melee.gcz"
            gc_gcz.write_bytes(_build_gcz(bytes(gc_head), sub_type=0, data_size=1_459_978_240))
            res_gc = identify_single_file(gc_gcz)
            self.assertEqual(res_gc.system_id, "gc")
            self.assertEqual(res_gc.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res_gc.disc_media_type, "dvd")

            wii_head = bytearray(64)
            wii_head[0x18:0x1C] = b"\x5d\x1c\x9e\xa3"
            wii_gcz = tdir / "Galaxy.gcz"
            wii_gcz.write_bytes(_build_gcz(bytes(wii_head), sub_type=1, data_size=4_699_979_776))
            res_wii = identify_single_file(wii_gcz)
            self.assertEqual(res_wii.system_id, "wii")
            self.assertEqual(res_wii.method, DetectionMethod.BINARY_MAGIC)

            # Uncompressed block 0 (bit 63 set)
            uncomp_gc = tdir / "WindWaker.gcz"
            uncomp_gc.write_bytes(
                _build_gcz(bytes(gc_head), sub_type=0, data_size=1_459_978_240, uncompressed=True)
            )
            self.assertEqual(identify_single_file(uncomp_gc).system_id, "gc")

            # Truncated header-only preview fallback (`sub_type=1` / `data_size > 1.6 GB` -> wii)
            trunc_wii = tdir / "TruncWii.gcz"
            trunc_wii.write_bytes(
                _build_gcz(b"\x00" * 64, sub_type=1, data_size=4_699_979_776, truncate_data=True)
            )
            self.assertEqual(identify_single_file(trunc_wii).system_id, "wii")

    # ------------------------------------------------------------------
    # 3. Data-Track-Aware `.cue` / `.gdi`, Archive Preview & Desync Fallback
    # ------------------------------------------------------------------
    def test_pce_cd_multitrack_and_single_bin_cue_and_archive_preview(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # A. Multi-file Redump PCE-CD (Track 01 AUDIO, Track 02 MODE1/2352) inside a `.zip`
            pce_zip = root / "Rondo of Blood (Japan).zip"
            cue_text = (
                'FILE "Rondo (Track 01).bin" BINARY\n'
                "  TRACK 01 AUDIO\n"
                "    INDEX 01 00:00:00\n"
                'FILE "Rondo (Track 02).bin" BINARY\n'
                "  TRACK 02 MODE1/2352\n"
                "    INDEX 01 00:00:00\n"
                'FILE "Rondo (Track 03).bin" BINARY\n'
                "  TRACK 03 AUDIO\n"
                "    INDEX 01 00:00:00\n"
            )
            pce_data = _build_pce_cd_data_track(16)
            with zipfile.ZipFile(pce_zip, "w") as zf:
                zf.writestr("Rondo.cue", cue_text)
                zf.writestr("Rondo (Track 01).bin", b"\x11" * (2352 * 8))
                zf.writestr("Rondo (Track 02).bin", pce_data)
                zf.writestr("Rondo (Track 03).bin", b"\x22" * (2352 * 8))

            insp = inspect_archive(pce_zip, cfg)
            preview_dir, logical_sizes = extract_header_preview_to_staging(insp, cfg)
            # Track 01 & 03 (confirmed AUDIO) are 0-byte placeholders; Track 02 (MODE1 data) is streamed!
            self.assertEqual((preview_dir / "Rondo (Track 01).bin").stat().st_size, 0)
            self.assertGreater((preview_dir / "Rondo (Track 02).bin").stat().st_size, 0)
            self.assertEqual((preview_dir / "Rondo (Track 03).bin").stat().st_size, 0)

            results = identify_directory(preview_dir, logical_sizes=logical_sizes)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].system_id, "pcenginecd")
            self.assertEqual(results[0].method, DetectionMethod.DESCRIPTOR_TRACK_SNIFF)
            self.assertEqual(len(results[0].companion_files), 3)

            # B. Single-`.bin` multi-track PCE-CD (`TRACK 01 AUDIO` + `TRACK 02 MODE1/2352` at 00:00:10)
            single_dir = root / "single_bin_pce"
            single_dir.mkdir()
            audio_prefix = b"\x00" * (10 * 2352)
            (single_dir / "Game.bin").write_bytes(audio_prefix + pce_data)
            single_cue = single_dir / "Game.cue"
            single_cue.write_text(
                'FILE "Game.bin" BINARY\n'
                "  TRACK 01 AUDIO\n"
                "    INDEX 01 00:00:00\n"
                "  TRACK 02 MODE1/2352\n"
                "    INDEX 01 00:00:10\n",
                encoding="utf-8",
            )
            parsed = parse_cue_sheet(single_cue)
            self.assertEqual(len(parsed), 2)
            self.assertTrue(parsed[0].is_audio)
            self.assertFalse(parsed[1].is_audio)
            self.assertEqual(parsed[1].byte_offset, 10 * 2352)
            res_single = identify_single_file(single_cue)
            self.assertEqual(res_single.system_id, "pcenginecd")

            # C. Desynced single-FILE `.cue` resolves sole `.bin` unconditionally even with no shared words
            desync_dir = root / "desync_cue"
            desync_dir.mkdir()
            sole_bin = desync_dir / "SLUS-00892.bin"
            sole_bin.write_bytes(
                _build_iso9660_image(
                    sector_size=2352,
                    data_offset=24,
                    sys_ident="PLAYSTATION",
                    files={"SYSTEM.CNF;1": b"BOOT = cdrom:\\SLUS_008.92;1\r\n"},
                )
            )
            ff7_cue = desync_dir / "ff7.cue"
            ff7_cue.write_text(
                'FILE "totally_missing_name.bin" BINARY\n  TRACK 01 MODE2/2352\n    INDEX 01 00:00:00\n',
                encoding="utf-8",
            )
            self.assertEqual(parse_cue_tracks(ff7_cue), [sole_bin])
            self.assertEqual(identify_single_file(ff7_cue).system_id, "psx")

    def test_dreamcast_gdi_data_track_preview_and_broken_gdi_unidentified(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # Broken `.gdi` referencing zero existing tracks must return UNIDENTIFIED
            broken_gdi = root / "broken.gdi"
            broken_gdi.write_text("3\n1 0 4 2352 track01.bin 0\n2 450 0 2352 track02.raw 0\n", encoding="utf-8")
            res_broken = identify_single_file(broken_gdi)
            self.assertIsNone(res_broken.system_id)
            self.assertEqual(res_broken.method, DetectionMethod.UNIDENTIFIED)

            # Valid Dreamcast `.gdi` inside `.zip`: Track 1 & 3 are data (type=4), Track 2 is audio (type=0)
            dc_zip = root / "Crazy Taxi (USA).zip"
            gdi_text = (
                "3\n"
                "1 0 4 2352 track01.bin 0\n"
                "2 450 0 2352 track02.raw 0\n"
                "3 45000 4 2352 track03.bin 0\n"
            )
            track3_buf = _build_raw_cd_sector(1, b"SEGA SEGAKATANA ".ljust(2048, b" "))
            with zipfile.ZipFile(dc_zip, "w") as zf:
                zf.writestr("Crazy Taxi.gdi", gdi_text)
                zf.writestr("track01.bin", _build_raw_cd_sector(1, b"\x00" * 2048))
                zf.writestr("track02.raw", b"\x33" * (2352 * 4))
                zf.writestr("track03.bin", track3_buf)

            insp = inspect_archive(dc_zip, cfg)
            preview_dir, logical_sizes = extract_header_preview_to_staging(insp, cfg)
            self.assertGreater((preview_dir / "track01.bin").stat().st_size, 0)
            self.assertEqual((preview_dir / "track02.raw").stat().st_size, 0)
            self.assertGreater((preview_dir / "track03.bin").stat().st_size, 0)

            gdi_tracks = parse_gdi_sheet(preview_dir / "Crazy Taxi.gdi")
            self.assertEqual([t.is_audio for t in gdi_tracks], [False, True, False])

            results = identify_directory(preview_dir, logical_sizes=logical_sizes)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].system_id, "dreamcast")
            self.assertIn("track03.bin", results[0].reason)

    # ------------------------------------------------------------------
    # 4. CHD v5 Pure-Python `CHGD` & `-isb` Audio-Track Seeking
    # ------------------------------------------------------------------
    def test_chd_v5_pure_python_chgd_without_chdman(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            chd_path = Path(tmp) / "SonicAdventure.chd"
            chd_bytes = _build_chd_v5_with_metadata(
                [
                    (b"CHGD", b"TRACK:1 TYPE:MODE1_RAW SUBTYPE:NONE FRAMES:450 PAD:0 PREGAP:0\x00"),
                ]
            )
            chd_path.write_bytes(chd_bytes)

            # Must identify Dreamcast with chdman_bin=None!
            res = identify_single_file(chd_path, chdman_bin=None)
            self.assertEqual(res.system_id, "dreamcast")
            self.assertEqual(res.method, DetectionMethod.BINARY_MAGIC)
            self.assertIn("CHGD", res.reason)

    def test_chd_v5_mixed_mode_pce_cd_isb_seeking_with_real_chdman(self) -> None:
        chdman = self.base_config.binaries.chdman
        if chdman is None or not chdman.is_file():
            self.skipTest("chdman binary not available")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Track 01 AUDIO > 4 MiB with non-4-multiple frame count (1901 -> 4-frame aligned to 1904)
            t1_audio = tdir / "PCE (Track 01).bin"
            t2_data = tdir / "PCE (Track 02).bin"
            cue_file = tdir / "PCE.cue"
            chd_file = tdir / "PCE.chd"

            t1_audio.write_bytes(b"\x00" * (1901 * 2352))
            t2_data.write_bytes(_build_pce_cd_data_track(32))
            cue_file.write_text(
                'FILE "PCE (Track 01).bin" BINARY\n'
                "  TRACK 01 AUDIO\n"
                "    INDEX 01 00:00:00\n"
                'FILE "PCE (Track 02).bin" BINARY\n'
                "  TRACK 02 MODE1/2352\n"
                "    INDEX 01 00:00:00\n",
                encoding="utf-8",
            )
            subprocess.run(
                [str(chdman), "createcd", "-i", str(cue_file), "-o", str(chd_file), "-f"],
                check=True,
                capture_output=True,
            )

            res = identify_single_file(chd_file, chdman_bin=chdman)
            self.assertEqual(res.system_id, "pcenginecd")
            self.assertIn("Inside `.chd`", res.reason)

    # ------------------------------------------------------------------
    # 5. ISO9660 Sector 16..31 PVD, Sega CD & PS2 CD Hardening
    # ------------------------------------------------------------------
    def test_iso9660_boot_record_at_sector16_segacd_and_ps2_cd_iso(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)

            # A. ISO9660 with `\x00CD001` Boot Record at Sector 16 and `\x01CD001` PVD at Sector 17
            img = bytearray(32 * 2048)
            boot_rec = bytearray(2048)
            boot_rec[0:6] = b"\x00CD001"
            boot_rec[6] = 1
            img[16 * 2048 : 17 * 2048] = boot_rec

            root_lba = 20
            cnf_lba = 21
            cnf_bytes = b"BOOT = cdrom:\\SLUS_005.94;1\r\n"
            dir_stream = bytearray()
            dir_stream.extend(_build_iso9660_dir_record("\x00", root_lba, 2048, is_dir=True))
            dir_stream.extend(_build_iso9660_dir_record("\x01", root_lba, 2048, is_dir=True))
            dir_stream.extend(_build_iso9660_dir_record("SYSTEM.CNF;1", cnf_lba, len(cnf_bytes), is_dir=False))
            img[root_lba * 2048 : root_lba * 2048 + len(dir_stream)] = dir_stream
            img[cnf_lba * 2048 : cnf_lba * 2048 + len(cnf_bytes)] = cnf_bytes

            pvd = bytearray(2048)
            pvd[0:6] = b"\x01CD001"
            pvd[6] = 1
            pvd[8:40] = b"PLAYSTATION".ljust(32)
            root_rec = _build_iso9660_dir_record("\x00", root_lba, 2048, is_dir=True)
            pvd[156 : 156 + len(root_rec)] = root_rec
            img[17 * 2048 : 18 * 2048] = pvd

            boot_iso = tdir / "BootRecPS1.iso"
            boot_iso.write_bytes(img)
            self.assertEqual(identify_single_file(boot_iso).system_id, "psx")

            # B. Sega CD `SEGADATADISC` and `SEGA MEGA DRIVE ` at 0x100 on `.iso`
            scd_data = tdir / "SegaDataDisc.bin"
            buf_sd = bytearray(256)
            buf_sd[0x10:0x20] = b"SEGADATADISC    "
            scd_data.write_bytes(buf_sd)
            self.assertEqual(identify_single_file(scd_data).system_id, "segacd")

            scd_md = tdir / "SegaCDCooked.iso"
            buf_md = bytearray(2048)
            buf_md[0x100:0x110] = b"SEGA MEGA DRIVE "
            scd_md.write_bytes(buf_md)
            self.assertEqual(identify_single_file(scd_md).system_id, "segacd")

            # C. PS2 `< 750 MiB` 2048-byte `.iso` without UDF -> `"cd"`; with UDF `NSR02` -> `"dvd"`
            ps2_cd_iso = tdir / "Ico_CD.iso"
            ps2_cd_iso.write_bytes(
                _build_iso9660_image(
                    sector_size=2048,
                    data_offset=0,
                    sys_ident="PLAYSTATION",
                    files={"SYSTEM.CNF;1": b"BOOT2 = cdrom0:\\SCUS_971.13;1\r\n"},
                )
            )
            res_ps2_cd = identify_single_file(ps2_cd_iso, logical_size=550 * 1024 * 1024)
            self.assertEqual(res_ps2_cd.system_id, "ps2")
            self.assertEqual(res_ps2_cd.disc_media_type, "cd")

            ps2_udf_bytes = bytearray(ps2_cd_iso.read_bytes())
            # Place UDF NSR02 descriptor at Sector 19
            ps2_udf_bytes[19 * 2048 : 19 * 2048 + 6] = b"\x00NSR02"
            ps2_small_dvd = tdir / "SmallPS2DVD.iso"
            ps2_small_dvd.write_bytes(ps2_udf_bytes)
            res_ps2_dvd = identify_single_file(ps2_small_dvd, logical_size=550 * 1024 * 1024)
            self.assertEqual(res_ps2_dvd.system_id, "ps2")
            self.assertEqual(res_ps2_dvd.disc_media_type, "dvd")

    # ------------------------------------------------------------------
    # 6. Patcher Multi-Bin CD Track Selection & SNES Copier Headers
    # ------------------------------------------------------------------
    def test_patcher_multibin_cd_selects_data_track_copies_audio_and_rewrites_single_quoted_cue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            # Track 01 (DATA) is SMALLER than Track 02 (AUDIO) — old max() bug would patch Track 02!
            data_track = b"DATA_TRACK_ORIG_" + (b"\x11" * 1008)  # 1024 bytes
            data_patched = b"DATA_TRACK_HACK_" + (b"\x11" * 1008)
            audio_track = b"AUDIO_PCM_BYTES_" * 256  # 4096 bytes (4x larger!)

            rom_zip = root / "SOTN.zip"
            cue_content = (
                "FILE 'SOTN (Track 01).bin' BINARY\n"
                "  TRACK 01 MODE2/2352\n"
                "    INDEX 01 00:00:00\n"
                "FILE 'SOTN (Track 02).bin' BINARY\n"
                "  TRACK 02 AUDIO\n"
                "    INDEX 01 00:00:00\n"
            )
            with zipfile.ZipFile(rom_zip, "w") as zf:
                zf.writestr("SOTN.cue", cue_content)
                zf.writestr("SOTN (Track 01).bin", data_track)
                zf.writestr("SOTN (Track 02).bin", audio_track)

            bps_patch = root / "sotn_hack.bps"
            bps_patch.write_bytes(_build_bps_patch(data_track, data_patched))

            out_dir = root / "patched_out"
            res = patch_and_route(
                rom_zip,
                bps_patch,
                cfg,
                output_name="SOTN Hack",
                route_to_library=False,
                output_dir=out_dir,
            )

            patched_bin = out_dir / "SOTN Hack.bin"
            patched_cue = out_dir / "SOTN Hack.cue"
            copied_audio = out_dir / "SOTN (Track 02).bin"
            self.assertTrue(patched_bin.is_file())
            self.assertTrue(patched_cue.is_file())
            self.assertTrue(copied_audio.is_file())
            self.assertEqual(patched_bin.read_bytes(), data_patched)
            self.assertEqual(copied_audio.read_bytes(), audio_track)

            cue_out = patched_cue.read_text(encoding="utf-8")
            self.assertIn('FILE "SOTN Hack.bin" BINARY', cue_out)
            self.assertIn("FILE 'SOTN (Track 02).bin' BINARY", cue_out)
            self.assertEqual(len(res.output_paths), 3)

    def test_patcher_auto_strips_and_prepends_512_byte_snes_copier_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_isolated_config(root)

            unheadered_rom = b"\x22" * 2048
            target_unheadered = b"SNES_TRANSLATION" + (b"\x22" * (2048 - 16))

            # A. Headered `.smc` (512B copier header + 2048B) + BPS expecting unheadered ROM
            headered_smc = root / "Chrono.smc"
            headered_smc.write_bytes((b"\xAA" * 512) + unheadered_rom)
            bps_unhdr = root / "chrono.bps"
            bps_unhdr.write_bytes(_build_bps_patch(unheadered_rom, target_unheadered))

            logs_strip: list[str] = []
            out_dir_a = root / "out_strip"
            patch_and_route(
                headered_smc,
                bps_unhdr,
                cfg,
                output_name="Chrono Stripped",
                route_to_library=False,
                output_dir=out_dir_a,
                on_log=logs_strip.append,
            )
            self.assertEqual((out_dir_a / "Chrono Stripped.smc").read_bytes(), target_unheadered)
            self.assertTrue(any("auto-stripping" in line.lower() for line in logs_strip))

            # B. Headered `.smc` + UPS expecting unheadered ROM
            ups_unhdr = root / "chrono.ups"
            ups_unhdr.write_bytes(_build_ups_patch(unheadered_rom, target_unheadered))
            out_dir_ups = root / "out_ups"
            patch_and_route(
                headered_smc,
                ups_unhdr,
                cfg,
                output_name="Chrono UPS",
                route_to_library=False,
                output_dir=out_dir_ups,
            )
            self.assertEqual((out_dir_ups / "Chrono UPS.smc").read_bytes(), target_unheadered)

            # C. Unheadered `.sfc` + BPS expecting 512-byte zero-headered ROM
            unheadered_sfc = root / "EarthBound.sfc"
            unheadered_sfc.write_bytes(unheadered_rom)
            headered_src = (b"\x00" * 512) + unheadered_rom
            headered_tgt = (b"\x00" * 512) + target_unheadered
            bps_hdr = root / "eb_headered.bps"
            bps_hdr.write_bytes(_build_bps_patch(headered_src, headered_tgt))

            logs_prepend: list[str] = []
            out_dir_b = root / "out_prepend"
            patch_and_route(
                unheadered_sfc,
                bps_hdr,
                cfg,
                output_name="EarthBound Padded",
                route_to_library=False,
                output_dir=out_dir_b,
                on_log=logs_prepend.append,
            )
            self.assertEqual((out_dir_b / "EarthBound Padded.sfc").read_bytes(), headered_tgt)
            self.assertTrue(any("auto-prepending" in line.lower() for line in logs_prepend))


if __name__ == "__main__":
    unittest.main()
