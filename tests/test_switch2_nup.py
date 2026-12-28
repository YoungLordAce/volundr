"""Unit tests for Nintendo Switch 2 (`switch2` -> `switch-2/`) NUP v1 & plaintext NSP support."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import struct
import tempfile
import unittest

from src.config_loader import load_config
from src.converter import convert_identified_item, describe_planned_action
from src.identifier import identify_single_file
from src.models import DetectionMethod
from src.nup_format import (
    NUP_KIND_ADDON,
    NUP_KIND_BASE,
    NUP_KIND_UPDATE,
    NUP_FLAG_STANDALONE_UPDATE,
    NUP_NO_DIR,
    NupError,
    _DirNode,
    _FileSource,
    _PackageSpec,
    _read_nup_packages,
    _write_nup_packages,
    inspect_nup_file,
    inspect_plaintext_nsp,
    merge_to_nup,
)
from src.router import ingest_switch_bundle, ingest_target
from src.switch_bundler import (
    SwitchContentRole,
    classify_switch_title_id,
    group_candidates_with_switch_families,
    is_switch2_title_id,
    probe_switch_source,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"


def _make_test_config(tmp_root: Path):
    cfg = load_config(EXAMPLE_CONFIG, platform_override="windows")
    drop = tmp_root / "drop"
    staging = tmp_root / ".staging"
    processed = tmp_root / "processed"
    quarantine = tmp_root / "quarantine"
    library = tmp_root / "library"
    for d in (drop, staging, processed, quarantine, library):
        d.mkdir(parents=True, exist_ok=True)
    new_paths = replace(
        cfg.paths,
        watch_dir=drop,
        staging_dir=staging,
        processed_dir=processed,
        quarantine_dir=quarantine,
        library_root=library,
        raw_library_root=str(library),
    )
    return replace(cfg, paths=new_paths)


def _build_synthetic_nup(
    out_path: Path,
    packages: list[tuple[int, int, int, dict[str, bytes], dict[str, bytes]]],
    *,
    compression_level: int = 3,
) -> None:
    """Build a real spec-compliant `NUP\\x01` file from `(tid, version, kind, exefs_map, romfs_map)`."""
    specs: list[_PackageSpec] = []
    for tid, ver, kind, exefs_map, romfs_map in packages:
        root = _DirNode(name="", subdirs={}, files={})
        if exefs_map:
            e_dir = _DirNode(
                name="exefs",
                subdirs={},
                files={
                    k: _FileSource(uncompressed_size=len(v), raw_bytes=v)
                    for k, v in exefs_map.items()
                },
            )
            root.subdirs["exefs"] = e_dir
        if romfs_map:
            r_dir = _DirNode(
                name="romfs",
                subdirs={},
                files={
                    k: _FileSource(uncompressed_size=len(v), raw_bytes=v)
                    for k, v in romfs_map.items()
                },
            )
            root.subdirs["romfs"] = r_dir
        specs.append(
            _PackageSpec(
                title_id=tid,
                version=ver,
                kind=kind,
                flags=NUP_FLAG_STANDALONE_UPDATE if kind == NUP_KIND_UPDATE else 0,
                root=root,
                has_exefs=bool(exefs_map),
                has_romfs=bool(romfs_map),
            )
        )
    _write_nup_packages(specs, out_path, compression_level=compression_level)


def _build_minimal_romfs(files: dict[str, bytes]) -> bytes:
    """Build a minimal valid Horizon OS RomFS image containing root-level `files`."""
    # Single root dir entry (0x18 bytes)
    file_names = sorted(files.keys())
    file_meta = bytearray()
    file_data = bytearray()
    offsets: list[int] = []

    for idx, fname in enumerate(file_names):
        offsets.append(len(file_meta))
        payload = files[fname]
        data_off = len(file_data)
        file_data.extend(payload)
        name_b = fname.encode("utf-8")
        next_sibling = 0xFFFFFFFF  # patched below
        entry = struct.pack(
            "<IIQQII",
            0,  # parent dir offset
            next_sibling,
            data_off,
            len(payload),
            0xFFFFFFFF,  # hash next
            len(name_b),
        ) + name_b
        # 4-byte align entry
        while len(entry) % 4 != 0:
            entry += b"\x00"
        file_meta.extend(entry)

    # Patch sibling pointers
    for idx in range(len(offsets) - 1):
        struct.pack_into("<I", file_meta, offsets[idx] + 4, offsets[idx + 1])

    first_file = offsets[0] if offsets else 0xFFFFFFFF
    dir_meta = struct.pack("<6I", 0, 0xFFFFFFFF, 0xFFFFFFFF, first_file, 0xFFFFFFFF, 0)

    hdr_sz = 0x50
    dir_hash_off = hdr_sz
    dir_hash_sz = 4
    dir_meta_off = dir_hash_off + dir_hash_sz
    dir_meta_sz = len(dir_meta)
    file_hash_off = dir_meta_off + dir_meta_sz
    file_hash_sz = 4
    file_meta_off = file_hash_off + file_hash_sz
    file_meta_sz = len(file_meta)
    file_data_off = file_meta_off + file_meta_sz

    header = struct.pack(
        "<10Q",
        hdr_sz,
        dir_hash_off,
        dir_hash_sz,
        dir_meta_off,
        dir_meta_sz,
        file_hash_off,
        file_hash_sz,
        file_meta_off,
        file_meta_sz,
        file_data_off,
    )
    return (
        header
        + struct.pack("<I", 0xFFFFFFFF)
        + dir_meta
        + struct.pack("<I", 0xFFFFFFFF)
        + bytes(file_meta)
        + bytes(file_data)
    )


def _build_pfs0(entries: list[tuple[str, bytes]]) -> bytes:
    str_table = bytearray()
    entry_table = bytearray()
    data_blob = bytearray()
    for name, payload in entries:
        s_off = len(str_table)
        str_table.extend(name.encode("utf-8") + b"\x00")
        entry_table.extend(struct.pack("<QQII", len(data_blob), len(payload), s_off, 0))
        data_blob.extend(payload)
    while len(str_table) % 16 != 0:
        str_table.append(0)
    hdr = struct.pack("<4sIII", b"PFS0", len(entries), len(str_table), 0)
    return hdr + bytes(entry_table) + bytes(str_table) + bytes(data_blob)


def _build_plaintext_dlc_nsp(
    out_path: Path,
    title_id: int,
    version: int,
    romfs_files: dict[str, bytes],
) -> None:
    """Build a synthetic unencrypted plaintext DLC `.nsp` (Meta NCA + Data NCA type 4)."""
    # 1. Meta NCA (`content_type=0x01`) with `.cnmt` (`cnmt_type=0x82` AddOnContent)
    cnmt_bytes = struct.pack("<QIBB18s", title_id, version, 0x82, 0, b"\x00" * 18)
    meta_pfs0 = _build_pfs0([(f"{title_id:016x}.cnmt", cnmt_bytes)])
    meta_sec_start = 0xC00
    meta_sec_len = ((len(meta_pfs0) + 0x1FF) // 0x200) * 0x200
    meta_nca = bytearray(meta_sec_start + meta_sec_len)
    meta_nca[0x200:0x204] = b"NCA3"
    meta_nca[0x205] = 0x01  # Meta
    struct.pack_into("<Q", meta_nca, 0x210, title_id)
    struct.pack_into("<II", meta_nca, 0x240, meta_sec_start // 0x200, (meta_sec_start + meta_sec_len) // 0x200)
    meta_nca[0x400 + 2] = 1  # PFS0
    meta_nca[meta_sec_start : meta_sec_start + len(meta_pfs0)] = meta_pfs0

    # 2. Data NCA (`content_type=0x04`) with direct RomFS at section 0
    romfs_blob = _build_minimal_romfs(romfs_files)
    data_sec_start = 0xC00
    data_sec_len = ((len(romfs_blob) + 0x1FF) // 0x200) * 0x200
    data_nca = bytearray(data_sec_start + data_sec_len)
    data_nca[0x200:0x204] = b"NCA3"
    data_nca[0x205] = 0x04  # Data / DLC
    struct.pack_into("<Q", data_nca, 0x210, title_id)
    struct.pack_into("<II", data_nca, 0x240, data_sec_start // 0x200, (data_sec_start + data_sec_len) // 0x200)
    data_nca[0x400 + 2] = 0  # RomFS
    data_nca[data_sec_start : data_sec_start + len(romfs_blob)] = romfs_blob

    nsp_bytes = _build_pfs0([
        ("meta.cnmt.nca", bytes(meta_nca)),
        ("dlc_data.nca", bytes(data_nca)),
    ])
    out_path.write_bytes(nsp_bytes)


class TestSwitch2NupSupport(unittest.TestCase):
    def test_title_id_math_and_platform_detection(self) -> None:
        self.assertTrue(is_switch2_title_id("0400A3A01EE4C000"))
        self.assertFalse(is_switch2_title_id("01002E7016C46000"))
        fam_base, role_base = classify_switch_title_id("0400A3A01EE4C000")
        fam_dlc, role_dlc = classify_switch_title_id("0400A3A01EE4D001")
        self.assertEqual(fam_base, "0400A3A01EE4C000")
        self.assertEqual(role_base, SwitchContentRole.BASE)
        self.assertEqual(fam_dlc, "0400A3A01EE4C000")
        self.assertEqual(role_dlc, SwitchContentRole.DLC)

    def test_nup_roundtrip_and_corruption_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            nup_path = Path(td) / "Game [0400A3A01EE4C000][v0].nup"
            _build_synthetic_nup(
                nup_path,
                [
                    (
                        0x0400A3A01EE4C000,
                        0,
                        NUP_KIND_BASE,
                        {"main": b"EXEFS_CODE" * 200, "main.npdm": b"META" + b"\x00" * 124},
                        {"data.bin": b"ROMFS_ASSETS" * 200},
                    )
                ],
            )
            info = inspect_nup_file(nup_path, verify_toc_hash=True)
            self.assertTrue(info.toc_verified)
            self.assertEqual(info.platform, "switch2")
            self.assertTrue(info.has_base)
            self.assertEqual(info.family_ids, ("0400A3A01EE4C000",))
            self.assertEqual(info.file_count, 3)

            # Corrupt a byte inside the TOC -> SHA-256 verification must fail
            corrupted = bytearray(nup_path.read_bytes())
            corrupted[0x85] ^= 0xFF
            bad_path = Path(td) / "corrupt.nup"
            bad_path.write_bytes(bytes(corrupted))
            with self.assertRaises(NupError):
                inspect_nup_file(bad_path, verify_toc_hash=True)

    def test_discord_user_pokopia_3file_merge_and_routing(self) -> None:
        """Exact scenario: Base .nup + Update .nup [v655360] + plaintext DLC .nsp [0400A3A01EE4D001]."""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_test_config(tmp)

            base_nup = cfg.paths.watch_dir / "Pokémon Pokopia [0400A3A01EE4C000][v0][v3.0.0][DLC].nup"
            upd_nup = cfg.paths.watch_dir / "Pokémon Pokopia [0400A3A01EE4C000][v655360].nup"
            dlc_nsp = cfg.paths.watch_dir / "Pokemon Pokopia [DLC][0400A3A01EE4D001].nsp"

            _build_synthetic_nup(
                base_nup,
                [
                    (0x0400A3A01EE4C000, 0, NUP_KIND_BASE, {"main": b"BASE_MAIN" * 100}, {"world.dat": b"W" * 512}),
                    (0x0400A3A01EE4C000, 196608, NUP_KIND_UPDATE, {"main": b"OLD_UPD" * 100}, {}),
                ],
            )
            _build_synthetic_nup(
                upd_nup,
                [
                    (0x0400A3A01EE4C000, 655360, NUP_KIND_UPDATE, {"main": b"NEW_UPD_655360" * 100}, {"patch.dat": b"P" * 512}),
                ],
            )
            _build_plaintext_dlc_nsp(
                dlc_nsp,
                title_id=0x0400A3A01EE4D001,
                version=0,
                romfs_files={"bonus_outfit.bin": b"DLC_OUTFIT_DATA" * 64},
            )

            # Plaintext NSP inspection works without keys
            pt = inspect_plaintext_nsp(dlc_nsp)
            self.assertTrue(pt.is_plaintext)
            self.assertEqual(pt.title_ids, ("0400A3A01EE4D001",))
            self.assertEqual(pt.kind, NUP_KIND_ADDON)

            # Family grouping coalesces all 3 files into ONE Switch 2 batch
            batches = group_candidates_with_switch_families([upd_nup, base_nup, dlc_nsp], cfg)
            self.assertEqual(len(batches), 1)
            self.assertEqual(len(batches[0]), 3)
            self.assertEqual(batches[0][0], base_nup.resolve())

            # Full ingestion merges all 3 into a single verified .nup in library_root/switch-2/
            outcome = ingest_switch_bundle(batches[0], cfg, keep_source=True)
            self.assertEqual(len(outcome.routed_files), 1)
            self.assertEqual(outcome.quarantined_files, ())
            routed = outcome.routed_files[0]
            self.assertEqual(routed.parent, cfg.paths.library_root / "switch-2")
            self.assertEqual(routed.suffix, ".nup")
            self.assertIn("[0400A3A01EE4C000]", routed.name)
            self.assertIn("[v655360]", routed.name)
            self.assertIn("[DLC]", routed.name)

            merged = inspect_nup_file(routed, verify_toc_hash=True)
            self.assertTrue(merged.toc_verified)
            self.assertTrue(merged.has_base)
            self.assertEqual(merged.highest_update_version, 655360)
            self.assertTrue(merged.has_addon)
            self.assertIn("0400A3A01EE4D001", merged.title_ids)
            # Standalone update flag must be cleared when Base is present
            base_rec = next(p for p in merged.packages if p.is_base)
            upd_rec = next(p for p in merged.packages if p.is_update)
            dlc_rec = next(p for p in merged.packages if p.is_addon)
            self.assertFalse(upd_rec.is_standalone_update)
            # Regression: exefs_dir / romfs_dir MUST point to valid directory indices (never NUP_NO_DIR)
            # so Switch 2 emulators (e.g. Banana) locate ExeFS code and RomFS assets cleanly!
            self.assertNotEqual(base_rec.exefs_dir, NUP_NO_DIR)
            self.assertNotEqual(base_rec.romfs_dir, NUP_NO_DIR)
            self.assertNotEqual(upd_rec.exefs_dir, NUP_NO_DIR)
            self.assertNotEqual(upd_rec.romfs_dir, NUP_NO_DIR)
            self.assertNotEqual(dlc_rec.romfs_dir, NUP_NO_DIR)
            # Full tree readback verification
            readback = _read_nup_packages(routed)
            rb_base = next(p for p in readback if p.kind == NUP_KIND_BASE)
            rb_upd = next(p for p in readback if p.kind == NUP_KIND_UPDATE)
            rb_dlc = next(p for p in readback if p.kind == NUP_KIND_ADDON)
            self.assertIn("main", rb_base.root.subdirs["exefs"].files)
            self.assertIn("world.dat", rb_base.root.subdirs["romfs"].files)
            self.assertIn("main", rb_upd.root.subdirs["exefs"].files)
            self.assertIn("patch.dat", rb_upd.root.subdirs["romfs"].files)
            self.assertIn("bonus_outfit.bin", rb_dlc.root.subdirs["romfs"].files)

    def test_orphan_update_deferred_then_nas_donor_upgraded_and_downgrade_guarded(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_test_config(tmp)

            # 1. Orphan Switch 2 Update .nup without Base -> deferred (NOT quarantined)
            upd1 = cfg.paths.watch_dir / "Star Game [0400111122220000][v65536].nup"
            _build_synthetic_nup(
                upd1,
                [(0x0400111122220000, 65536, NUP_KIND_UPDATE, {"main": b"UPD1" * 50}, {})],
            )
            defer_out = ingest_target(upd1, cfg, keep_source=True)
            self.assertEqual(defer_out.routed_files, ())
            self.assertEqual(defer_out.quarantined_files, ())
            self.assertIn("deferred", defer_out.post_action_taken.lower())

            # 2. Place Base + v131072 .nup into NAS switch-2/
            sw2_dir = cfg.paths.library_root / "switch-2"
            sw2_dir.mkdir(parents=True, exist_ok=True)
            nas_base = sw2_dir / "Star Game [0400111122220000][v131072].nup"
            _build_synthetic_nup(
                nas_base,
                [
                    (0x0400111122220000, 0, NUP_KIND_BASE, {"main": b"BASE" * 50}, {}),
                    (0x0400111122220000, 131072, NUP_KIND_UPDATE, {"main": b"UPD2" * 50}, {}),
                    (0x0400111122221001, 0, NUP_KIND_ADDON, {}, {"dlc.bin": b"DLC" * 20}),
                ],
            )

            # 3. Older v65536 update -> skipped by default (or held for downgrade confirmation)
            skip_out = ingest_target(upd1, cfg, keep_source=True)
            self.assertEqual(skip_out.routed_files, ())
            self.assertIn("skipped", skip_out.post_action_taken.lower())

            hold_out = ingest_target(upd1, cfg, keep_source=True, hold_on_switch_downgrade=True)
            self.assertEqual(len(hold_out.downgrade_prompts), 1)
            self.assertEqual(hold_out.downgrade_prompts[0].incoming_version, 65536)
            self.assertEqual(hold_out.downgrade_prompts[0].nas_version, 131072)

            # 4. Confirmed downgrade replaces v131072 with v65536 while preserving Base + DLC!
            dg_out = ingest_target(upd1, cfg, keep_source=True, allow_switch_downgrade=True)
            self.assertEqual(len(dg_out.routed_files), 1)
            dg_insp = inspect_nup_file(dg_out.routed_files[0], verify_toc_hash=True)
            self.assertTrue(dg_insp.has_base)
            self.assertEqual(dg_insp.highest_update_version, 65536)
            self.assertTrue(dg_insp.has_addon)
            self.assertIn(nas_base, dg_out.superseded_files)
            self.assertFalse(nas_base.exists())

    def test_encrypted_switch2_nsp_routes_to_switch2_without_squirrel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_test_config(tmp)
            # Encrypted Switch 2 NSP (PFS0 with random bytes where NCA3 magic would be)
            enc_nsp = cfg.paths.watch_dir / "Switch 2 Retail [0400999988880000].nsp"
            enc_nsp.write_bytes(_build_pfs0([("04009999888800000000000000000000.tik", b"\x00" * 64), ("enc.nca", b"\xAB" * 0x1000)]))

            res = identify_single_file(enc_nsp)
            self.assertEqual(res.system_id, "switch2")
            self.assertEqual(res.method, DetectionMethod.BINARY_MAGIC)

            plan_desc = describe_planned_action(res, cfg, from_archive=False)
            self.assertIn("switch-2", plan_desc)
            self.assertNotIn("squirrel", plan_desc.lower())

            out = ingest_target(enc_nsp, cfg, keep_source=True)
            self.assertEqual(len(out.routed_files), 1)
            self.assertEqual(out.routed_files[0].parent, cfg.paths.library_root / "switch-2")


if __name__ == "__main__":
    unittest.main()
