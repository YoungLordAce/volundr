"""Unit tests for PlayStation 3 Redump `.iso` encryption detection, `.dkey` resolution, and decryption."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from Crypto.Cipher import AES

from src.config_loader import load_config
from src.converter import convert_identified_item, plan_conversion
from src.identifier import identify_single_file
from src.keys_manager import (
    KEY_KIND_PS3_DKEY,
    classify_key_or_tsv_file,
    get_key_slot_statuses,
    import_key_files,
    is_recognized_key_or_tsv_drop,
)
from src.ps3_decrypt import (
    Ps3KeyMismatchError,
    PurePythonPs3DecBackend,
    RedrrxPs3DecBackend,
    SECTOR_SIZE,
    TonyP7Ps3DecBackend,
    decrypt_ps3_iso,
    extract_ps3_iso_to_jb_folder,
    find_ps3_dkey,
    is_ps3_iso_encrypted,
    parse_dkey_bytes,
    parse_ps3_encrypted_regions,
    verify_decrypted_ps3_iso,
)
from src.router import _derive_user_notices, route_converted_artifact
from src.watcher import find_claiming_descriptor_in_dir

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_CONFIG = PROJECT_ROOT / "config.example.toml"

TEST_DKEY_HEX = "0123456789ABCDEF0123456789ABCDEF"
WRONG_DKEY_HEX = "FEDCBA9876543210FEDCBA9876543210"


def _make_iso_dir_record(name: bytes, extent_lba: int, data_len: int, *, is_dir: bool) -> bytes:
    """Build one minimal ISO9660 directory record."""
    rec_len = 33 + len(name)
    if rec_len % 2 == 1:
        rec_len += 1
    rec = bytearray(rec_len)
    rec[0] = rec_len
    rec[2:6] = struct.pack("<I", extent_lba)
    rec[6:10] = struct.pack(">I", extent_lba)
    rec[10:14] = struct.pack("<I", data_len)
    rec[14:18] = struct.pack(">I", data_len)
    rec[25] = 0x02 if is_dir else 0x00
    rec[32] = len(name)
    rec[33 : 33 + len(name)] = name
    return bytes(rec)


def _make_minimal_sfo(title: str, title_id: str) -> bytes:
    """Build a minimal valid Sony PARAM.SFO binary."""
    entries = [
        ("TITLE", title.encode("utf-8") + b"\x00"),
        ("TITLE_ID", title_id.encode("utf-8") + b"\x00"),
    ]
    key_table = bytearray()
    data_table = bytearray()
    index_entries = bytearray()
    for key, val in entries:
        key_off = len(key_table)
        key_table.extend(key.encode("ascii") + b"\x00")
        data_off = len(data_table)
        padded_len = ((len(val) + 3) // 4) * 4
        data_table.extend(val.ljust(padded_len, b"\x00"))
        index_entries.extend(
            struct.pack("<HHIII", key_off, 0x0204, len(val), padded_len, data_off)
        )
    key_table_offset = 20 + len(index_entries)
    while (key_table_offset + len(key_table)) % 4 != 0:
        key_table.append(0)
    data_table_offset = key_table_offset + len(key_table)
    header = struct.pack("<4sIIII", b"\x00PSF", 0x00000101, key_table_offset, data_table_offset, len(entries))
    return header + bytes(index_entries) + bytes(key_table) + bytes(data_table)


def _build_synthetic_ps3_iso(
    dest_path: Path,
    *,
    encrypted: bool = True,
    dkey_hex: str = TEST_DKEY_HEX,
    title: str = "Test PS3 Game",
    title_id: str = "BLUS30123",
    keep_region_table_when_plain: bool = False,
) -> Path:
    """
    Create a compact (36-sector / 72 KiB) synthetic PS3 ISO9660 image with:
      - Sector 0: PS3 region table (plain 0..24, encrypted 25..31, plain 32..35)
      - Sector 16: ISO9660 PVD (`\\x01CD001`, System ID `PLAYSTATION`)
      - Sector 18: Root directory (`PS3_DISC.SFB`, `PS3_GAME/`)
      - Sector 19: `PS3_GAME/` directory (`PARAM.SFO`, `LICDIR/`, `USRDIR/`)
      - Sector 20: `PS3_GAME/LICDIR/` directory (`LIC.DAT` at LBA 26)
      - Sector 21: `PS3_GAME/USRDIR/` directory (`EBOOT.BIN` at LBA 28)
      - Sector 22: `PS3_GAME/PARAM.SFO` (unencrypted)
      - Sector 26: `LIC.DAT` (`PS3LICDA...`, inside encrypted region 25..31)
      - Sector 28: `EBOOT.BIN` (`SCE\\x00...`, inside encrypted region 25..31)
    """
    total_sectors = 36
    img = bytearray(total_sectors * SECTOR_SIZE)

    def _put_sector(lba: int, data: bytes) -> None:
        start = lba * SECTOR_SIZE
        img[start : start + len(data)] = data

    # Sector 0: PS3 region table (2 plain regions -> 1 encrypted gap: 25..31)
    if encrypted or keep_region_table_when_plain:
        sec0 = bytearray(SECTOR_SIZE)
        struct.pack_into(">II", sec0, 0, 2, 0)
        struct.pack_into(">II", sec0, 8, 0, 24)
        struct.pack_into(">II", sec0, 16, 32, 35)
        _put_sector(0, bytes(sec0))

    # Build directory tables
    sfo_bytes = _make_minimal_sfo(title, title_id)
    lic_bytes = b"PS3LICDA" + b"\x00\x01\x02\x03" + b"LIC_PAYLOAD" * 8
    eboot_bytes = b"SCE\x00" + b"\x00\x00\x00\x02" + b"EBOOT_PAYLOAD" * 8

    root_dir = (
        _make_iso_dir_record(b"\x00", 18, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"\x01", 18, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"PS3_DISC.SFB;1", 23, 32, is_dir=False)
        + _make_iso_dir_record(b"PS3_GAME", 19, SECTOR_SIZE, is_dir=True)
    )
    ps3_game_dir = (
        _make_iso_dir_record(b"\x00", 19, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"\x01", 18, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"PARAM.SFO;1", 22, len(sfo_bytes), is_dir=False)
        + _make_iso_dir_record(b"LICDIR", 20, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"USRDIR", 21, SECTOR_SIZE, is_dir=True)
    )
    lic_dir = (
        _make_iso_dir_record(b"\x00", 20, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"\x01", 19, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"LIC.DAT;1", 26, len(lic_bytes), is_dir=False)
    )
    usr_dir = (
        _make_iso_dir_record(b"\x00", 21, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"\x01", 19, SECTOR_SIZE, is_dir=True)
        + _make_iso_dir_record(b"EBOOT.BIN;1", 28, len(eboot_bytes), is_dir=False)
    )

    # Sector 16: ISO9660 PVD
    pvd = bytearray(SECTOR_SIZE)
    pvd[0:6] = b"\x01CD001"
    pvd[6] = 1
    pvd[8:40] = b"PLAYSTATION".ljust(32, b" ")
    pvd[40:72] = b"PS3VOLUME".ljust(32, b" ")
    pvd[156:190] = _make_iso_dir_record(b"\x00", 18, len(root_dir), is_dir=True)[:34]
    _put_sector(16, bytes(pvd))

    _put_sector(18, root_dir)
    _put_sector(19, ps3_game_dir)
    _put_sector(20, lic_dir)
    _put_sector(21, usr_dir)
    _put_sector(22, sfo_bytes)
    _put_sector(23, b".SFB" + b"\x00" * 28)
    _put_sector(26, lic_bytes)
    _put_sector(28, eboot_bytes)

    if encrypted:
        key_bytes = bytes.fromhex(dkey_hex)
        for sec_idx in range(25, 32):
            off = sec_idx * SECTOR_SIZE
            iv = struct.pack(">QQ", 0, sec_idx)
            cipher = AES.new(key_bytes, AES.MODE_CBC, iv)
            img[off : off + SECTOR_SIZE] = cipher.encrypt(bytes(img[off : off + SECTOR_SIZE]))

    dest_path.write_bytes(bytes(img))
    return dest_path


class TestPs3Decrypt(unittest.TestCase):
    def _make_config(self, root: Path, *, ps3_format: str = "iso", ps3_backend: str = "python", ps3dec_bin: Path | None = None):
        cfg = load_config(EXAMPLE_CONFIG, apply_env=False)
        lib_dir = root / "library"
        lib_dir.mkdir(parents=True, exist_ok=True)
        paths = replace(
            cfg.paths,
            project_root=root,
            watch_dir=root / "drop",
            staging_dir=root / ".staging",
            processed_dir=root / "processed",
            quarantine_dir=root / "quarantine",
            library_root=lib_dir,
        )
        bins = replace(cfg.binaries, ps3dec=ps3dec_bin)
        conv = replace(cfg.conversion, ps3_format=ps3_format, ps3_decrypt_backend=ps3_backend)
        return replace(cfg, paths=paths, binaries=bins, conversion=conv)

    def test_region_table_and_encryption_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            enc_iso = _build_synthetic_ps3_iso(root / "enc.iso", encrypted=True)
            plain_iso = _build_synthetic_ps3_iso(root / "plain.iso", encrypted=False)
            plain_with_tbl = _build_synthetic_ps3_iso(
                root / "plain_tbl.iso", encrypted=False, keep_region_table_when_plain=True
            )

            sec0 = enc_iso.read_bytes()[:SECTOR_SIZE]
            self.assertEqual(parse_ps3_encrypted_regions(sec0, 36), [(25, 31)])
            self.assertTrue(is_ps3_iso_encrypted(enc_iso))
            self.assertFalse(is_ps3_iso_encrypted(plain_iso))
            # Already-decrypted ISO that still has a sector-0 table must NOT be flagged encrypted
            self.assertFalse(is_ps3_iso_encrypted(plain_with_tbl))

    def test_pure_python_decryption_and_wrong_key_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root, ps3_backend="python")
            enc_iso = _build_synthetic_ps3_iso(root / "game_enc.iso", encrypted=True, dkey_hex=TEST_DKEY_HEX)
            expected_plain = _build_synthetic_ps3_iso(
                root / "game_expected.iso", encrypted=False, keep_region_table_when_plain=True
            )

            # Successful decryption
            dec_iso = root / "game_dec.iso"
            progress_msgs: list[str] = []
            backend_name = decrypt_ps3_iso(
                enc_iso, dec_iso, TEST_DKEY_HEX, cfg, on_progress=progress_msgs.append
            )
            self.assertEqual(backend_name, "python")
            self.assertTrue(verify_decrypted_ps3_iso(enc_iso, dec_iso))
            self.assertFalse(is_ps3_iso_encrypted(dec_iso))
            self.assertEqual(dec_iso.read_bytes(), expected_plain.read_bytes())
            self.assertTrue(any("100%" in m for m in progress_msgs))

            # Wrong key must raise Ps3KeyMismatchError and delete output
            bad_iso = root / "game_bad.iso"
            with self.assertRaises(Ps3KeyMismatchError):
                decrypt_ps3_iso(enc_iso, bad_iso, WRONG_DKEY_HEX, cfg)
            self.assertFalse(bad_iso.exists())

    def test_tonyp7_and_redrrx_backend_invocations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_exe = root / "PS3Dec.exe"
            fake_exe.write_bytes(b"MZ")
            cfg = self._make_config(root, ps3_backend="tonyp7", ps3dec_bin=fake_exe)
            src_iso = root / "Game.iso"
            src_iso.write_bytes(b"\x00" * 4096)
            dest_iso = root / "out" / "Game.iso"

            captured_cmds: list[list[str]] = []

            def _fake_stream(cmd, **_kwargs):
                captured_cmds.append(list(cmd))
                if "--output-dir" in cmd:
                    out_dir = Path(cmd[cmd.index("--output-dir") + 1])
                    (out_dir / "Game_decrypted.iso").write_bytes(b"DECRYPTED")
                else:
                    Path(cmd[-1]).write_bytes(b"DECRYPTED")
                return ()

            with patch("src.ps3_decrypt.run_streaming", side_effect=_fake_stream):
                TonyP7Ps3DecBackend().decrypt_iso(src_iso, dest_iso, TEST_DKEY_HEX, cfg)
                self.assertEqual(
                    captured_cmds[-1],
                    [str(fake_exe), "d", "key", TEST_DKEY_HEX, str(src_iso), str(dest_iso)],
                )
                self.assertTrue(dest_iso.is_file())

                dest_iso2 = root / "out2" / "Game.iso"
                RedrrxPs3DecBackend().decrypt_iso(src_iso, dest_iso2, TEST_DKEY_HEX, cfg)
                cmd_rs = captured_cmds[-1]
                self.assertEqual(cmd_rs[0], str(fake_exe))
                self.assertIn("--iso", cmd_rs)
                self.assertIn("--dk", cmd_rs)
                self.assertIn(TEST_DKEY_HEX, cmd_rs)
                self.assertIn("--output-dir", cmd_rs)
                self.assertTrue(dest_iso2.is_file())
                self.assertEqual(dest_iso2.read_bytes(), b"DECRYPTED")

    def test_dkey_parsing_discovery_and_keys_manager(self) -> None:
        self.assertEqual(parse_dkey_bytes(TEST_DKEY_HEX.lower().encode("ascii") + b"\r\n"), TEST_DKEY_HEX)
        self.assertEqual(parse_dkey_bytes(bytes.fromhex(TEST_DKEY_HEX)), TEST_DKEY_HEX)
        self.assertIsNone(parse_dkey_bytes(b"not-a-valid-key"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._make_config(root)
            iso_path = root / "drop" / "My Game (USA).iso"
            iso_path.parent.mkdir(parents=True, exist_ok=True)
            iso_path.write_bytes(b"\x00" * 64)

            # 1. tools/ps3/dkeys/<SERIAL>.dkey
            dkeys_dir = root / "tools" / "ps3" / "dkeys"
            dkeys_dir.mkdir(parents=True, exist_ok=True)
            serial_dkey = dkeys_dir / "BLUS30123.dkey"
            serial_dkey.write_text(TEST_DKEY_HEX + "\n", encoding="utf-8")
            found_key, found_src = find_ps3_dkey(iso_path, cfg, serial="BLUS-30123")
            self.assertEqual(found_key, TEST_DKEY_HEX)
            self.assertEqual(Path(found_src), serial_dkey)

            # 2. Sibling .dkey takes precedence over tools/ps3/dkeys
            sib_dkey = iso_path.with_suffix(".dkey")
            sib_dkey.write_bytes(bytes.fromhex(WRONG_DKEY_HEX))
            found_key2, found_src2 = find_ps3_dkey(iso_path, cfg, serial="BLUS30123")
            self.assertEqual(found_key2, WRONG_DKEY_HEX)
            self.assertEqual(Path(found_src2), sib_dkey)

            # 3. Watcher companion redirect claims sibling .dkey under .iso
            self.assertEqual(find_claiming_descriptor_in_dir(sib_dkey, iso_path.parent), iso_path.resolve())

            # 4. Standalone .dkey recognized by keys_manager and imported to tools/ps3/dkeys/
            standalone_dkey = root / "incoming" / "BCES00510.dkey"
            standalone_dkey.parent.mkdir(parents=True, exist_ok=True)
            standalone_dkey.write_text(TEST_DKEY_HEX, encoding="utf-8")
            classified = classify_key_or_tsv_file(standalone_dkey)
            self.assertIsNotNone(classified)
            self.assertEqual(classified.kind, KEY_KIND_PS3_DKEY)
            self.assertTrue(is_recognized_key_or_tsv_drop(standalone_dkey))

            imp = import_key_files([standalone_dkey], root)
            self.assertEqual(len(imp.imported), 1)
            self.assertTrue((root / "tools" / "ps3" / "dkeys" / "BCES00510.dkey").is_file())

            slots = {s.slot_id: s for s in get_key_slot_statuses(cfg)}
            self.assertIn(KEY_KIND_PS3_DKEY, slots)
            self.assertEqual(slots[KEY_KIND_PS3_DKEY].state, "ready")

    def test_end_to_end_strategy_and_missing_key_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drop = root / "drop"
            drop.mkdir(parents=True, exist_ok=True)
            enc_iso = _build_synthetic_ps3_iso(drop / "Demon's Souls (USA).iso", encrypted=True)

            # Case 1: Missing .dkey -> routes to ps3/_encrypted/ with action_required=True
            cfg_no_key = self._make_config(root, ps3_format="iso", ps3_backend="python")
            ident = identify_single_file(enc_iso)
            self.assertEqual(ident.system_id, "ps3")
            self.assertTrue(ident.is_encrypted_ps3)
            self.assertEqual(ident.product_serial, "BLUS30123")

            job_dir = root / ".staging" / "job1"
            plan = plan_conversion(ident, job_dir, cfg_no_key)
            self.assertTrue(plan.artifact.is_ps3_encrypted)
            art = convert_identified_item(ident, job_dir, cfg_no_key)
            self.assertTrue(art.is_ps3_encrypted)

            routed, _ = route_converted_artifact(art, cfg_no_key.paths.library_root, cfg_no_key)
            self.assertEqual(len(routed), 1)
            self.assertEqual(routed[0].parent.name, "_encrypted")
            self.assertTrue((routed[0].parent / "WHAT IS THIS FOLDER.txt").is_file())
            notices, action_req = _derive_user_notices(routed, cfg_no_key)
            self.assertTrue(action_req)
            self.assertTrue(any(".dkey" in n for n in notices))

            # Case 2: Sibling .dkey present -> decrypts cleanly to .iso
            sib_dkey = enc_iso.with_suffix(".dkey")
            sib_dkey.write_text(TEST_DKEY_HEX, encoding="utf-8")
            ident_with_key = identify_single_file(enc_iso)
            self.assertEqual(ident_with_key.ps3_dkey_file, sib_dkey.resolve())

            job_dir2 = root / ".staging" / "job2"
            art_iso = convert_identified_item(ident_with_key, job_dir2, cfg_no_key)
            self.assertTrue(art_iso.converted)
            self.assertFalse(art_iso.is_ps3_encrypted)
            self.assertEqual(art_iso.output_files[0].suffix.lower(), ".iso")
            self.assertFalse(is_ps3_iso_encrypted(art_iso.output_files[0]))

            # Case 3: ps3_format = "jb" -> decrypts and extracts PS3_GAME/ folder
            cfg_jb = self._make_config(root, ps3_format="jb", ps3_backend="python")
            job_dir3 = root / ".staging" / "job3"
            art_jb = convert_identified_item(ident_with_key, job_dir3, cfg_jb)
            self.assertTrue(art_jb.is_directory)
            jb_root = art_jb.output_files[0]
            self.assertTrue((jb_root / "PS3_GAME" / "PARAM.SFO").is_file())
            self.assertTrue((jb_root / "PS3_GAME" / "LICDIR" / "LIC.DAT").read_bytes().startswith(b"PS3LICDA"))
            self.assertTrue((jb_root / "PS3_GAME" / "USRDIR" / "EBOOT.BIN").read_bytes().startswith(b"SCE\x00"))


if __name__ == "__main__":
    unittest.main()
