"""Unit tests for Xbox 360 identification, pure-Python XDVDFS extraction, and routing."""

from __future__ import annotations

from dataclasses import replace as dataclass_replace
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from src.config_loader import ConfigError, load_config
from src.converter import convert_identified_item, plan_conversion
from src.identifier import identify_directory, identify_single_file
from src.router import ingest_target
from src.stfs import (
    CONTENT_TYPE_DLC,
    CONTENT_TYPE_INSTALLER_TU,
    STFS_BLOCK_SIZE,
    extract_stfs,
    inspect_stfs,
)
from src.xdvdfs import (
    ATTR_DIRECTORY,
    XBEH_MAGIC,
    XDVDFS_MAGIC,
    XDVDFS_SECTOR_SIZE,
    XDVDFS_VOLUME_DESCRIPTOR_OFFSET,
    XEX2_MAGIC,
    XdvdfsError,
    extract_xdvdfs,
    inspect_xdvdfs,
    inspect_xex_file,
)


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _pack_dir_table(entries: list[tuple[str, int, int, int]]) -> bytes:
    """Build a valid XDVDFS directory BST from `(name, sector, size, attrs)` tuples."""
    if not entries:
        return b""
    # Build a simple right-skewed chain of nodes (valid BST traversal)
    encoded_nodes: list[bytes] = []
    offsets_dw: list[int] = []
    cur_byte = 0
    for name, sector, size, attrs in entries:
        name_b = name.encode("latin-1")
        node_len = 14 + len(name_b)
        pad = (4 - (node_len % 4)) % 4
        offsets_dw.append(cur_byte // 4)
        encoded_nodes.append(struct.pack("<HHIIBB", 0, 0, sector, size, attrs, len(name_b)) + name_b + (b"\x00" * pad))
        cur_byte += node_len + pad

    buf = bytearray()
    for idx, raw in enumerate(encoded_nodes):
        node = bytearray(raw)
        if idx + 1 < len(encoded_nodes):
            struct.pack_into("<H", node, 2, offsets_dw[idx + 1])
        buf.extend(node)
    return bytes(buf)


def _write_synthetic_xiso(
    iso_path: Path,
    *,
    partition_offset: int = 0,
    include_xex: bool = True,
    include_xbe: bool = False,
    include_system_update: bool = True,
    include_pvd_vol: str | None = None,
    evil_entry_name: str | None = None,
) -> None:
    """Create a compact synthetic XDVDFS ISO image with real directory tables and file payloads."""
    # Sectors relative to partition_offset:
    #   32: Volume descriptor
    #   33: Root directory table
    #   34: default.xex / default.xbe payload
    #   35: data/ subdir table
    #   36: data/level.bin payload
    #   37: $SystemUpdate/ subdir table
    #   38: $SystemUpdate/su.bin payload
    data_payload = b"LEVEL_DATA_PAYLOAD_1234567890"
    su_payload = b"SYSTEM_UPDATE_DUMMY"
    xex_payload = XEX2_MAGIC + b"\x00\x00\x00\x01" + b"SONIC_UNLEASHED_TEST"
    xbe_payload = XBEH_MAGIC + b"\x00\x00\x00\x01" + b"ORIGINAL_XBOX_TEST"

    data_dir_table = _pack_dir_table([("level.bin", 36, len(data_payload), 0x20)])
    su_dir_table = _pack_dir_table([("su.bin", 38, len(su_payload), 0x20)])

    root_entries: list[tuple[str, int, int, int]] = []
    if evil_entry_name is not None:
        root_entries.append((evil_entry_name, 36, len(data_payload), 0x20))
    if include_xex:
        root_entries.append(("default.xex", 34, len(xex_payload), 0x20))
    elif include_xbe:
        root_entries.append(("default.xbe", 34, len(xbe_payload), 0x20))
    root_entries.append(("data", 35, len(data_dir_table), ATTR_DIRECTORY))
    if include_system_update:
        root_entries.append(("$SystemUpdate", 37, len(su_dir_table), ATTR_DIRECTORY))

    root_table = _pack_dir_table(root_entries)

    total_size = partition_offset + 39 * XDVDFS_SECTOR_SIZE
    with iso_path.open("wb") as fh:
        fh.truncate(total_size)

        if include_pvd_vol:
            fh.seek(16 * XDVDFS_SECTOR_SIZE)
            pvd = bytearray(XDVDFS_SECTOR_SIZE)
            pvd[0:6] = b"\x01CD001"
            pvd[6] = 1
            vol_bytes = include_pvd_vol.encode("ascii").ljust(32, b" ")[:32]
            pvd[40:72] = vol_bytes
            fh.write(pvd)

        # Volume descriptor at partition_offset + 0x10000
        vd = bytearray(XDVDFS_SECTOR_SIZE)
        vd[0:20] = XDVDFS_MAGIC
        struct.pack_into("<II", vd, 20, 33, len(root_table))
        vd[XDVDFS_SECTOR_SIZE - 20 : XDVDFS_SECTOR_SIZE] = XDVDFS_MAGIC
        fh.seek(partition_offset + XDVDFS_VOLUME_DESCRIPTOR_OFFSET)
        fh.write(vd)

        # Sector 33: Root dir
        fh.seek(partition_offset + 33 * XDVDFS_SECTOR_SIZE)
        fh.write(root_table)

        # Sector 34: executable
        fh.seek(partition_offset + 34 * XDVDFS_SECTOR_SIZE)
        fh.write(xex_payload if include_xex else xbe_payload)

        # Sector 35: data/ dir
        fh.seek(partition_offset + 35 * XDVDFS_SECTOR_SIZE)
        fh.write(data_dir_table)

        # Sector 36: data/level.bin
        fh.seek(partition_offset + 36 * XDVDFS_SECTOR_SIZE)
        fh.write(data_payload)

        # Sector 37: $SystemUpdate/ dir
        fh.seek(partition_offset + 37 * XDVDFS_SECTOR_SIZE)
        fh.write(su_dir_table)

        # Sector 38: $SystemUpdate/su.bin
        fh.seek(partition_offset + 38 * XDVDFS_SECTOR_SIZE)
        fh.write(su_payload)


class Xbox360Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_cfg = load_config(PROJECT_ROOT / "config.example.toml", apply_env=False)

    def _cfg_in_tmp(self, tmp: Path, *, xbox360_format: str = "iso", strip_update: bool = True):
        (tmp / "library").mkdir(parents=True, exist_ok=True)
        paths = dataclass_replace(
            self.base_cfg.paths,
            watch_dir=tmp / "drop",
            staging_dir=tmp / ".staging",
            processed_dir=tmp / "processed",
            quarantine_dir=tmp / "quarantine",
            library_root=tmp / "library",
        )
        conv = dataclass_replace(
            self.base_cfg.conversion,
            xbox360_format=xbox360_format,
            xbox360_strip_system_update=strip_update,
        )
        return dataclass_replace(self.base_cfg, paths=paths, conversion=conv)

    def test_xiso_disambiguates_xbox360_vs_original_xbox(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            x360_iso = root / "Sonic Unleashed.iso"
            og_iso = root / "Halo Combat Evolved.iso"
            _write_synthetic_xiso(x360_iso, include_xex=True, include_xbe=False)
            _write_synthetic_xiso(og_iso, include_xex=False, include_xbe=True)

            info_360 = inspect_xdvdfs(x360_iso)
            self.assertIsNotNone(info_360)
            self.assertEqual(info_360.layout_kind, "xiso")
            self.assertTrue(info_360.has_default_xex)
            self.assertTrue(info_360.default_xex_valid)

            res_360 = identify_single_file(x360_iso)
            self.assertEqual(res_360.system_id, "xbox360")

            res_og = identify_single_file(og_iso)
            self.assertEqual(res_og.system_id, "xbox")

    def test_xgd2_pvd_fast_preview_identifies_xbox360(self) -> None:
        """Even a truncated archive preview (< 1 MiB) with XGD2DVD_NTSC PVD identifies as xbox360."""
        with tempfile.TemporaryDirectory() as td:
            preview_iso = Path(td) / "Sonic Unleashed (axekin.com).iso"
            pvd = bytearray(XDVDFS_SECTOR_SIZE)
            pvd[0:6] = b"\x01CD001"
            pvd[6] = 1
            pvd[40:72] = b"XGD2DVD_NTSC".ljust(32, b" ")
            with preview_iso.open("wb") as fh:
                fh.truncate(64 * XDVDFS_SECTOR_SIZE)
                fh.seek(16 * XDVDFS_SECTOR_SIZE)
                fh.write(pvd)

            res = identify_single_file(preview_iso, logical_size=7_835_492_352)
            self.assertEqual(res.system_id, "xbox360")
            self.assertIn("XGD2DVD_NTSC", res.reason)

    def test_extract_xdvdfs_strips_or_keeps_system_update(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            iso_path = root / "Sonic Unleashed.iso"
            _write_synthetic_xiso(iso_path, include_xex=True, include_system_update=True)

            out_stripped = root / "out_stripped"
            res1 = extract_xdvdfs(iso_path, out_stripped, strip_system_update=True)
            self.assertTrue(res1.skipped_system_update)
            self.assertTrue(res1.has_default_xex)
            self.assertEqual(res1.files_extracted, 2)
            self.assertTrue((out_stripped / "default.xex").is_file())
            self.assertEqual((out_stripped / "data" / "level.bin").read_bytes(), b"LEVEL_DATA_PAYLOAD_1234567890")
            self.assertFalse((out_stripped / "$SystemUpdate").exists())

            out_full = root / "out_full"
            res2 = extract_xdvdfs(iso_path, out_full, strip_system_update=False)
            self.assertFalse(res2.skipped_system_update)
            self.assertEqual(res2.files_extracted, 3)
            self.assertTrue((out_full / "$SystemUpdate" / "su.bin").is_file())

    def test_extract_xdvdfs_blocks_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            iso_path = root / "malicious.iso"
            _write_synthetic_xiso(iso_path, include_xex=True, evil_entry_name="../escape.bin")
            with self.assertRaises(XdvdfsError):
                extract_xdvdfs(iso_path, root / "out")

    def test_xbox360_strategy_iso_and_xex_modes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            iso_path = tmp / "Sonic Unleashed.iso"
            _write_synthetic_xiso(iso_path, include_xex=True, include_system_update=True)
            ident = identify_single_file(iso_path)
            self.assertEqual(ident.system_id, "xbox360")

            # Mode 1: iso (passthrough)
            cfg_iso = self._cfg_in_tmp(tmp, xbox360_format="iso")
            plan_iso = plan_conversion(ident, tmp / "job1", cfg_iso)
            self.assertFalse(plan_iso.artifact.converted)
            self.assertFalse(plan_iso.artifact.is_directory)
            self.assertIn("Route .iso as-is", plan_iso.action_description)

            # Mode 2: xex (extract folder)
            cfg_xex = self._cfg_in_tmp(tmp, xbox360_format="xex", strip_update=True)
            plan_xex = plan_conversion(ident, tmp / "job2", cfg_xex)
            self.assertTrue(plan_xex.artifact.converted)
            self.assertTrue(plan_xex.artifact.is_directory)
            self.assertIn("Extract XDVDFS -> XEX folder", plan_xex.action_description)

            art = convert_identified_item(ident, tmp / "job2", cfg_xex)
            self.assertTrue(art.is_directory)
            out_dir = art.output_files[0]
            self.assertTrue((out_dir / "default.xex").is_file())
            self.assertTrue((out_dir / "data" / "level.bin").is_file())
            self.assertFalse((out_dir / "$SystemUpdate").exists())

    def test_unpacked_xex_folder_identification_and_routing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            game_dir = tmp / "drop" / "Sonic Unleashed"
            (game_dir / "assets").mkdir(parents=True)
            (game_dir / "$SystemUpdate").mkdir(parents=True)
            (game_dir / "default.xex").write_bytes(XEX2_MAGIC + b"\x00" * 64)
            (game_dir / "assets" / "pack.zip").write_bytes(b"PK\x03\x04fake_game_asset")
            (game_dir / "$SystemUpdate" / "upd.bin").write_bytes(b"upd")

            found = identify_directory(game_dir)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].system_id, "xbox360")
            self.assertEqual(found[0].primary_file.name, "default.xex")

            cfg = self._cfg_in_tmp(tmp, xbox360_format="iso", strip_update=True)
            outcome = ingest_target(game_dir, cfg, keep_source=True)
            self.assertEqual(len(outcome.routed_files), 1)
            routed_dir = outcome.routed_files[0]
            self.assertTrue((routed_dir / "default.xex").is_file())
            self.assertTrue((routed_dir / "assets" / "pack.zip").is_file())
            self.assertFalse((routed_dir / "$SystemUpdate").exists())

    def test_quarantine_reasons_populated_on_unidentified_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            mystery = tmp / "drop" / "mystery.iso"
            mystery.parent.mkdir(parents=True, exist_ok=True)
            mystery.write_bytes(b"\x00" * 4096)

            cfg = self._cfg_in_tmp(tmp)
            outcome = ingest_target(mystery, cfg, keep_source=True)
            self.assertEqual(len(outcome.quarantined_files), 1)
            self.assertTrue(outcome.quarantine_reasons)
            self.assertIn("No known console binary signature matched", outcome.quarantine_reasons[0])

    def test_config_env_override_and_validation_for_xbox360_format(self) -> None:
        with patch.dict(os.environ, {"VOLUNDR_XBOX360_FORMAT": "xex", "VOLUNDR_XBOX360_STRIP_SYSTEM_UPDATE": "false"}):
            cfg = load_config(PROJECT_ROOT / "config.example.toml", apply_env=True)
            self.assertEqual(cfg.conversion.xbox360_format, "xex")
            self.assertFalse(cfg.conversion.xbox360_strip_system_update)

        with patch.dict(os.environ, {"VOLUNDR_XBOX360_FORMAT": "invalid_fmt"}):
            with self.assertRaises(ConfigError):
                load_config(PROJECT_ROOT / "config.example.toml", apply_env=True)

    @staticmethod
    def _write_synthetic_stfs(
        stfs_path: Path,
        *,
        content_type: int = CONTENT_TYPE_INSTALLER_TU,
        title_id: int = 0x53450812,
        media_id: int = 0x4BED0DDE,
        display_name: str = "Sonic Unleashed Title Update #2",
        payload_name: str = "default.xexp",
        payload_bytes: bytes = XEX2_MAGIC + b"PATCH_PAYLOAD_DATA",
    ) -> None:
        """Build a minimal valid read-only STFS `LIVE` package with 1 file table block + 1 data block."""
        header_size = 0xAD0E
        first_block_off = 0xB000  # L0 hash table at 0xB000, data block 0 at 0xC000, data block 1 at 0xD000
        buf = bytearray(0xE000)
        buf[0:4] = b"LIVE"
        struct.pack_into(">I", buf, 0x340, header_size)
        struct.pack_into(">I", buf, 0x344, content_type)
        struct.pack_into(">I", buf, 0x354, media_id)
        struct.pack_into(">I", buf, 0x360, title_id)

        # STFS Volume Descriptor at 0x379 (36 bytes)
        buf[0x379] = 0x24  # struct size
        buf[0x37B] = 0x01  # read-only format (1 hash block per level)
        struct.pack_into("<H", buf, 0x37C, 1)  # file_table_block_count = 1
        buf[0x37E:0x381] = (0).to_bytes(3, "little")  # file_table_block_num = 0
        struct.pack_into(">I", buf, 0x395, 2)  # total_allocated_blocks = 2

        enc_name = display_name.encode("utf-16-be")[:128]
        buf[0x411 : 0x411 + len(enc_name)] = enc_name

        # File table entry at data block 0 (offset 0xC000)
        ft_off = first_block_off + STFS_BLOCK_SIZE
        name_b = payload_name.encode("latin-1")
        buf[ft_off : ft_off + len(name_b)] = name_b
        buf[ft_off + 0x28] = 0x40 | len(name_b)  # consecutive=1, is_dir=0
        buf[ft_off + 0x29 : ft_off + 0x2C] = (1).to_bytes(3, "little")  # valid_blocks
        buf[ft_off + 0x2C : ft_off + 0x2F] = (1).to_bytes(3, "little")  # alloc_blocks
        buf[ft_off + 0x2F : ft_off + 0x32] = (1).to_bytes(3, "little")  # starting_block = 1
        struct.pack_into(">H", buf, ft_off + 0x32, 0xFFFF)  # root dir
        struct.pack_into(">I", buf, ft_off + 0x34, len(payload_bytes))

        # File payload at data block 1 (offset 0xD000)
        data_off = first_block_off + 2 * STFS_BLOCK_SIZE
        buf[data_off : data_off + len(payload_bytes)] = payload_bytes

        stfs_path.write_bytes(buf)

    def test_stfs_title_update_and_dlc_iso_vs_xex_routing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drop_dir = tmp / "drop"
            drop_dir.mkdir(parents=True)
            tu_file = drop_dir / "TU_19KA20I_0000004000000.00000000000G1"
            dlc_file = drop_dir / "45410812_DLC_PACK"
            self._write_synthetic_stfs(tu_file, content_type=CONTENT_TYPE_INSTALLER_TU)
            self._write_synthetic_stfs(
                dlc_file,
                content_type=CONTENT_TYPE_DLC,
                media_id=0,
                display_name="Sonic Unleashed Apotos Adventure Pack",
                payload_name="dlc.bin",
            )

            info = inspect_stfs(tu_file)
            self.assertIsNotNone(info)
            self.assertEqual(info.category, "title_update")
            self.assertEqual(info.title_id, "53450812")
            self.assertEqual(info.media_id, "4BED0DDE")

            ident_tu = identify_single_file(tu_file)
            self.assertEqual(ident_tu.system_id, "xbox360")
            self.assertEqual(ident_tu.xbox360_stfs_category, "title_update")
            self.assertEqual(ident_tu.xbox360_media_id, "4BED0DDE")

            # XEX mode: Title Update extracts to xbox360/_updates_dlc/<Title> [MediaID]/default.xexp
            cfg_xex = self._cfg_in_tmp(tmp, xbox360_format="xex")
            out_xex = ingest_target(tu_file, cfg_xex, keep_source=True)
            self.assertEqual(len(out_xex.routed_files), 1)
            routed_tu_dir = out_xex.routed_files[0]
            self.assertEqual(routed_tu_dir.parent.name, "_updates_dlc")
            self.assertIn("4BED0DDE", routed_tu_dir.name)
            self.assertEqual((routed_tu_dir / "default.xexp").read_bytes(), XEX2_MAGIC + b"PATCH_PAYLOAD_DATA")

            # ISO mode: Title Update routes raw STFS file intact to xbox360/_updates_dlc/
            cfg_iso = self._cfg_in_tmp(tmp, xbox360_format="iso")
            out_iso = ingest_target(tu_file, cfg_iso, keep_source=True)
            self.assertEqual(len(out_iso.routed_files), 1)
            self.assertEqual(out_iso.routed_files[0].parent.name, "_updates_dlc")
            self.assertEqual(out_iso.routed_files[0].name, tu_file.name)

            # DLC routes raw STFS file intact to xbox360/_updates_dlc/ in both modes
            out_dlc = ingest_target(dlc_file, cfg_xex, keep_source=True)
            self.assertEqual(len(out_dlc.routed_files), 1)
            self.assertEqual(out_dlc.routed_files[0].parent.name, "_updates_dlc")
            self.assertEqual(out_dlc.routed_files[0].name, dlc_file.name)

    @staticmethod
    def _write_synthetic_xex2(xex_path: Path, *, title_id: int, media_id: int) -> None:
        buf = bytearray(128)
        buf[0:4] = XEX2_MAGIC
        struct.pack_into(">I", buf, 20, 1)  # 1 optional header
        struct.pack_into(">II", buf, 24, 0x00040006, 64)  # Execution Info at offset 64
        struct.pack_into(">IIII", buf, 64, media_id, 3, 0, title_id)
        xex_path.write_bytes(buf)

    def test_tu_media_id_filtering_against_library_xex_game(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tu_folder = tmp / "drop" / "TU_Pack"
            tu_folder.mkdir(parents=True)
            self._write_synthetic_stfs(
                tu_folder / "TU_4BED0DDE",
                title_id=0x53450812,
                media_id=0x4BED0DDE,
            )
            self._write_synthetic_stfs(
                tu_folder / "TU_77A0CF1B",
                title_id=0x53450812,
                media_id=0x77A0CF1B,
            )

            # 1. No base game in library yet -> keeps BOTH TUs even with filtering enabled
            cfg_filter = self._cfg_in_tmp(tmp, xbox360_format="xex")
            out_no_base = ingest_target(tu_folder, cfg_filter, keep_source=True)
            self.assertEqual(len(out_no_base.routed_files), 2)

            # 2. Place Sonic Unleashed (MediaID 77A0CF1B) in library/xbox360/
            lib_game = tmp / "library" / "xbox360" / "Sonic Unleashed"
            lib_game.mkdir(parents=True)
            self._write_synthetic_xex2(lib_game / "default.xex", title_id=0x53450812, media_id=0x77A0CF1B)
            xex_info = inspect_xex_file(lib_game / "default.xex")
            self.assertIsNotNone(xex_info)
            self.assertEqual(xex_info.title_id, "53450812")
            self.assertEqual(xex_info.media_id, "77A0CF1B")

            # Clean _updates_dlc before re-running
            for p in (tmp / "library" / "xbox360" / "_updates_dlc").iterdir():
                if p.is_dir():
                    import shutil
                    shutil.rmtree(p)

            # With filtering enabled -> only 77A0CF1B is routed; 4BED0DDE is skipped with notice
            out_filtered = ingest_target(tu_folder, cfg_filter, keep_source=True)
            self.assertEqual(len(out_filtered.routed_files), 1)
            self.assertIn("77A0CF1B", out_filtered.routed_files[0].name)
            self.assertTrue(any("4BED0DDE" in n and "77A0CF1B" in n for n in out_filtered.user_notices))

            # With filtering disabled -> both are routed
            cfg_nofilter = dataclass_replace(
                cfg_filter,
                conversion=dataclass_replace(cfg_filter.conversion, xbox360_filter_tu_by_media_id=False),
            )
            out_all = ingest_target(tu_folder, cfg_nofilter, keep_source=True)
            self.assertEqual(len(out_all.routed_files), 2)


if __name__ == "__main__":
    unittest.main()
