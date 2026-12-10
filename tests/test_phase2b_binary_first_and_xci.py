"""Unit and integration tests for Phase 2B: Binary-First Pipeline & Switch `.xci` HFS0/NCA."""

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

from src.binary_headers import GBA_NINTENDO_LOGO_PREFIX
from src.config_loader import load_config
from src.identifier import (
    AMBIGUOUS_DISC_EXTENSIONS,
    UNAMBIGUOUS_EXTENSION_MAP,
    identify_directory,
    identify_single_file,
)
from src.models import DetectionMethod
from src.mod_sync import scan_owned_games
from src.switch_bundler import (
    SwitchContentRole,
    _extract_switch_tids_with_source,
    _probe_switch_file_cached,
    extract_title_ids_from_xci,
    probe_switch_source,
)
from tests.test_binary_headers import _build_minimal_iso, _build_sfo, _pack_ciso_or_ziso
from tests.test_switch_bundler import _build_minimal_pfs0_with_tik

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.example.toml"


def _build_hfs0(entries: list[tuple[str, bytes]]) -> bytes:
    """Build a binary-accurate Switch `HFS0` partition table + payload."""
    str_table = bytearray()
    str_offsets: list[int] = []
    for name, _payload in entries:
        str_offsets.append(len(str_table))
        str_table.extend(name.encode("ascii") + b"\x00")
    while len(str_table) % 16 != 0:
        str_table.append(0)

    entry_table = bytearray()
    data_blob = bytearray()
    for idx, (_name, payload) in enumerate(entries):
        rel_off = len(data_blob)
        entry = bytearray(64)
        struct.pack_into("<Q", entry, 0, rel_off)
        struct.pack_into("<Q", entry, 8, len(payload))
        struct.pack_into("<I", entry, 16, str_offsets[idx])
        entry_table.extend(entry)
        data_blob.extend(payload)

    hdr = struct.pack("<4sIII", b"HFS0", len(entries), len(str_table), 0)
    return hdr + bytes(entry_table) + bytes(str_table) + bytes(data_blob)


def _build_xci(
    secure_entries: list[tuple[str, bytes]],
    *,
    headerless: bool = False,
    update_padding_bytes: int = 0,
) -> bytes:
    """Build a synthetic `.xci` with optional large `update` partition before `secure`."""
    secure_hfs0 = _build_hfs0(secure_entries)
    root_entries: list[tuple[str, bytes]] = []
    if update_padding_bytes > 0:
        root_entries.append(("update", b"\x00" * update_padding_bytes))
    root_entries.append(("normal", b"\x00" * 64))
    root_entries.append(("secure", secure_hfs0))
    root_hfs0 = _build_hfs0(root_entries)

    hfs0_offset = 0x1000 if not headerless else 0xF00
    head_pos = 0x00 if headerless else 0x100
    buf = bytearray(hfs0_offset)
    buf[head_pos : head_pos + 4] = b"HEAD"
    struct.pack_into("<Q", buf, head_pos + 0x30, hfs0_offset)
    return bytes(buf) + root_hfs0


def _encrypt_nca_xts_sector(plain: bytes, header_key: bytes, sector_index: int) -> bytes:
    """Encrypt a 512-byte NCA header sector using Nintendo AES-128-XTS (big-endian sector tweak)."""
    try:
        from Crypto.Cipher import AES  # type: ignore[import-not-found]
    except ImportError:
        from Cryptodome.Cipher import AES  # type: ignore[import-not-found]

    assert len(plain) == 0x200 and len(header_key) == 32
    aes_data = AES.new(header_key[:16], AES.MODE_ECB)
    aes_tweak = AES.new(header_key[16:32], AES.MODE_ECB)

    tweak = bytearray(aes_tweak.encrypt(sector_index.to_bytes(16, "big")))
    out = bytearray(0x200)
    for off in range(0, 0x200, 16):
        xored = bytes(plain[off + i] ^ tweak[i] for i in range(16))
        enc = aes_data.encrypt(xored)
        for i in range(16):
            out[off + i] = enc[i] ^ tweak[i]
        carry = 0
        for i in range(16):
            b = tweak[i]
            tweak[i] = ((b << 1) | carry) & 0xFF
            carry = (b >> 7) & 1
        if carry:
            tweak[0] ^= 0x87
    return bytes(out)


def _build_encrypted_cnmt_nca(
    program_id: int,
    header_key: bytes,
    *,
    magic: bytes = b"NCA3",
    content_type: int = 1,
) -> bytes:
    """Build a minimal 0x400-byte encrypted Switch NCA with Sector 1 encrypted via Nintendo XTS."""
    sec0 = b"\xAA" * 0x200
    sec1_plain = bytearray(0x200)
    sec1_plain[0x00:0x04] = magic
    sec1_plain[0x04] = 1  # GameCard distribution
    sec1_plain[0x05] = content_type  # 0=Program, 1=Meta(CNMT), 2=Control, 3=Manual
    struct.pack_into("<Q", sec1_plain, 0x10, program_id)  # Offset 0x210 in NCA
    sec1_enc = _encrypt_nca_xts_sector(bytes(sec1_plain), header_key, sector_index=1)
    return sec0 + sec1_enc


class Phase2BSwitchXciTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.base_config = load_config(CONFIG_PATH)

    def _isolated_cfg(self, root: Path, *, keys_path: Path | None = None):
        lib = root / "library"
        lib.mkdir(parents=True, exist_ok=True)
        return replace(
            self.base_config,
            paths=replace(self.base_config.paths, library_root=lib, raw_library_root=str(lib)),
            binaries=replace(self.base_config.binaries, squirrel=root / "fake_squirrel.exe", squirrel_keys=keys_path),
        )

    def test_xci_hfs0_seeks_past_large_update_partition_for_tik_and_cnmt_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # 1. Standard XCI with 1 MiB `update` partition before `secure`, untagged filename!
            xml_payload = b'<?xml version="1.0"?><ContentMeta><Id>0x0100f2c0115b6000</Id></ContentMeta>'
            xci_tik_xml = d / "Tears of the Kingdom (USA).xci"
            xci_tik_xml.write_bytes(
                _build_xci(
                    [
                        ("0100f2c0115b68000000000000000000.tik", b"\x00" * 32),
                        ("abcdef.cnmt.xml", xml_payload),
                    ],
                    update_padding_bytes=1024 * 1024,
                )
            )

            tids, from_binary = _extract_switch_tids_with_source(xci_tik_xml)
            self.assertTrue(from_binary)
            self.assertEqual(tids, ("0100F2C0115B6800", "0100F2C0115B6000"))

            # 2. Pre-trimmed GameCard headerless (`HEAD` at 0x00)
            xci_headerless = d / "HeaderlessCart.xci"
            xci_headerless.write_bytes(
                _build_xci(
                    [("01007ef00011e0000000000000000001.tik", b"\x00" * 16)],
                    headerless=True,
                )
            )
            self.assertEqual(extract_title_ids_from_xci(xci_headerless), ("01007EF00011E000",))

    def test_xci_key_assisted_nca_xts_fallback_and_mod_sync_unification(self) -> None:
        try:
            from Crypto.Cipher import AES  # noqa: F401
        except ImportError:
            try:
                from Cryptodome.Cipher import AES  # noqa: F401
            except ImportError:
                self.skipTest("Requires pycryptodome")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            header_key = bytes.fromhex(
                "0123456789ABCDEF0123456789ABCDEF"
                "FEDCBA9876543210FEDCBA9876543210"
            )
            keys_file = root / "prod.keys"
            keys_file.write_text(f"header_key = {header_key.hex()}\n", encoding="utf-8")

            # Pure 1:1 retail cartridge `.xci`: NO `.tik`, NO `.xml`, untagged filename!
            nca_bytes = _build_encrypted_cnmt_nca(0x01007EF00011E000, header_key, magic=b"NCA3")
            cart_xci = root / "library" / "switch" / "Breath of the Wild (USA).xci"
            cart_xci.parent.mkdir(parents=True, exist_ok=True)
            cart_xci.write_bytes(
                _build_xci(
                    [("deadbeef0123456789abcdef01234567.cnmt.nca", nca_bytes)],
                    update_padding_bytes=512 * 1024,
                )
            )

            # Without keys -> empty
            self.assertEqual(extract_title_ids_from_xci(cart_xci, keys_path=None), ())
            # With prod.keys -> exact ProgramId decrypted from Sector 1!
            self.assertEqual(
                extract_title_ids_from_xci(cart_xci, keys_path=keys_file),
                ("01007EF00011E000",),
            )

            # End-to-end through probe_switch_source & mod_sync.scan_owned_games
            cfg = self._isolated_cfg(root, keys_path=keys_file)
            info = probe_switch_source(cart_xci, cfg)
            self.assertIsNotNone(info)
            assert info is not None
            self.assertEqual(info.primary_family_id, "01007EF00011E000")
            self.assertEqual(info.roles, frozenset({SwitchContentRole.BASE}))

            owned = scan_owned_games("switch", cfg)
            self.assertEqual(len(owned), 1)
            self.assertEqual(owned[0].title_id, "01007EF00011E000")

    def test_probe_switch_source_peeks_zip_and_7z_nsp_and_xci_headers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = self._isolated_cfg(root)
            _probe_switch_file_cached.cache_clear()

            # 1. Untagged `.xci` inside `.zip`
            xci_bytes = _build_xci([("0100606026f120000000000000000000.tik", b"\x00" * 16)])
            xci_zip = root / "Untagged Cartridge.zip"
            with zipfile.ZipFile(xci_zip, "w") as zf:
                zf.writestr("Untagged Cartridge.xci", xci_bytes)

            info_zip = probe_switch_source(xci_zip, cfg)
            self.assertIsNotNone(info_zip)
            assert info_zip is not None
            self.assertEqual(info_zip.primary_family_id, "0100606026F12000")
            self.assertTrue(info_zip.has_base)

            # 2. Untagged `.nsp` and `.xci` inside `.7z` via `stream_stdout_slice`
            seven_zip = cfg.binaries.seven_zip
            if seven_zip is not None and seven_zip.is_file():
                nsp_raw = root / "MysteryUpdate.nsp"
                nsp_raw.write_bytes(_build_minimal_pfs0_with_tik("0100606026F128000000000000000000"))
                arc_7z = root / "MysteryUpdate.7z"
                subprocess.run(
                    [str(seven_zip), "a", "-y", str(arc_7z), str(nsp_raw)],
                    check=True,
                    capture_output=True,
                )
                info_7z = probe_switch_source(arc_7z, cfg)
                self.assertIsNotNone(info_7z)
                assert info_7z is not None
                self.assertEqual(info_7z.primary_family_id, "0100606026F12000")
                self.assertEqual(info_7z.roles, frozenset({SwitchContentRole.UPDATE}))
                self.assertTrue(info_7z.is_addon_only)

            # 3. Deterministic mocked `stream_stdout_slice` check for `.rar` XCI header peeking
            fake_rar = root / "UntaggedSceneRelease.rar"
            fake_rar.write_bytes(b"Rar!\x1a\x07\x00" + b"\x00" * 64)
            fake_7z = root / "fake_7z.exe"
            fake_7z.write_bytes(b"MZ")
            cfg_mock = replace(cfg, binaries=replace(cfg.binaries, seven_zip=fake_7z))

            from src.models import ArchiveEntry

            def _fake_stream(_cmd, dest_path: Path, max_bytes: int) -> None:
                dest_path.write_bytes(xci_bytes[:max_bytes])

            with (
                patch(
                    "src.switch_bundler.list_archive_entries",
                    return_value=(ArchiveEntry(path="SceneCart.xci", size=len(xci_bytes)),),
                ),
                patch("src.switch_bundler.stream_stdout_slice", side_effect=_fake_stream),
            ):
                info_rar = probe_switch_source(fake_rar, cfg_mock)
            self.assertIsNotNone(info_rar)
            assert info_rar is not None
            self.assertEqual(info_rar.primary_family_id, "0100606026F12000")
            self.assertTrue(info_rar.has_base)

    def test_deluxe_and_hybrid_xci_discover_base_tid_past_many_dlc_ncas_and_addon_tiks(self) -> None:
        try:
            from Crypto.Cipher import AES  # noqa: F401
        except ImportError:
            try:
                from Cryptodome.Cipher import AES  # noqa: F401
            except ImportError:
                self.skipTest("Requires pycryptodome")

        from src.switch_bundler import switch_package_sort_key

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            header_key = bytes.fromhex(
                "0123456789ABCDEF0123456789ABCDEF"
                "FEDCBA9876543210FEDCBA9876543210"
            )
            keys_file = root / "prod.keys"
            keys_file.write_text(f"header_key = {header_key.hex()}\n", encoding="utf-8")

            base_tid = 0x010027901C89C000
            upd_tid = 0x010027901C89C800
            base_prog_nca = _build_encrypted_cnmt_nca(base_tid, header_key) + (b"\x00" * 0x3C00)
            upd_meta_nca = _build_encrypted_cnmt_nca(upd_tid, header_key)
            # 10 tiny DLC/Update `.nca`s (no `.cnmt.nca` suffix — standard retail GameCard layout)
            small_addon_ncas = [
                (f"000000000000000000000000000000{i:02x}.nca", _build_encrypted_cnmt_nca(0x010027901C89D001 + (i % 3), header_key))
                for i in range(10)
            ]

            # 1. Pure retail Deluxe `.xci` with 10+ tiny DLC/Update NCAs + large Base Program NCA
            deluxe_xci = root / "DeluxeCart.xci"
            deluxe_xci.write_bytes(
                _build_xci(
                    [
                        *small_addon_ncas,
                        ("11111111111111111111111111111111.nca", upd_meta_nca),
                        ("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.nca", base_prog_nca),
                    ],
                    update_padding_bytes=256 * 1024,
                )
            )
            tids_deluxe = extract_title_ids_from_xci(deluxe_xci, keys_path=keys_file)
            self.assertIn("010027901C89C000", tids_deluxe)

            # 2. Hybrid/custom `.xci` with `.tik` entries ONLY for Update/DLC + ticketless Base `.nca`
            hybrid_xci = root / "HybridDeluxe.xci"
            hybrid_xci.write_bytes(
                _build_xci(
                    [
                        ("010027901c89c8000000000000000000.tik", b"\x00" * 32),
                        ("010027901c89d0010000000000000000.tik", b"\x00" * 32),
                        ("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.nca", base_prog_nca),
                    ],
                )
            )
            tids_hybrid = extract_title_ids_from_xci(hybrid_xci, keys_path=keys_file)
            self.assertIn("010027901C89C000", tids_hybrid)
            self.assertIn("010027901C89C800", tids_hybrid)
            # Even though Update TID appeared before Base TID, sort key must rank Base (0) first!
            self.assertEqual(switch_package_sort_key(hybrid_xci, keys_path=keys_file)[0], 0)

            # 3. Compressed `.xcz` with tiny `.nca` DLCs + large `.ncz` Base Program NCA
            deluxe_xcz = root / "DeluxeCart.xcz"
            deluxe_xcz.write_bytes(
                _build_xci(
                    [
                        *small_addon_ncas,
                        ("cccccccccccccccccccccccccccccccc.ncz", base_prog_nca),
                    ],
                )
            )
            tids_xcz = extract_title_ids_from_xci(deluxe_xcz, keys_path=keys_file)
            self.assertIn("010027901C89C000", tids_xcz)

            # 4. Externally-merged `.nsp` (`PFS0`) variants:
            #    (a) Addon-only `.tik` + ticketless Base `.nca`
            #    (b) Ticketless `.cnmt.xml` positioned beyond the first 128 KiB
            #    (c) Pure ticketless merged `.nsp` (10 tiny DLC NCAs + large Base NCA)
            from src.switch_bundler import extract_title_ids_from_pfs0

            def _build_pfs0(entries: list[tuple[str, bytes]]) -> bytes:
                str_table = bytearray()
                str_offsets: list[int] = []
                for name, _payload in entries:
                    str_offsets.append(len(str_table))
                    str_table.extend(name.encode("ascii") + b"\x00")
                while len(str_table) % 16 != 0:
                    str_table.append(0)
                entry_table = bytearray()
                data_blob = bytearray()
                for idx, (_name, payload) in enumerate(entries):
                    rel_off = len(data_blob)
                    entry = bytearray(24)
                    struct.pack_into("<Q", entry, 0, rel_off)
                    struct.pack_into("<Q", entry, 8, len(payload))
                    struct.pack_into("<I", entry, 16, str_offsets[idx])
                    entry_table.extend(entry)
                    data_blob.extend(payload)
                hdr = struct.pack("<4sIII", b"PFS0", len(entries), len(str_table), 0)
                return hdr + bytes(entry_table) + bytes(str_table) + bytes(data_blob)

            hybrid_nsp = root / "ExternallyMergedHybrid.nsp"
            hybrid_nsp.write_bytes(
                _build_pfs0(
                    [
                        ("010027901c89c8000000000000000000.tik", b"\x00" * 32),
                        ("010027901c89d0010000000000000000.tik", b"\x00" * 32),
                        ("dddddddddddddddddddddddddddddddd.nca", base_prog_nca),
                    ]
                )
            )
            tids_hybrid_nsp = extract_title_ids_from_pfs0(hybrid_nsp, keys_path=keys_file)
            self.assertIn("010027901C89C000", tids_hybrid_nsp)
            self.assertIn("010027901C89C800", tids_hybrid_nsp)

            late_xml_nsp = root / "LateXmlMerged.nsp"
            late_xml_nsp.write_bytes(
                _build_pfs0(
                    [
                        ("big_padding.bin", b"\x00" * (200 * 1024)),
                        ("base.cnmt.xml", b"<ContentMeta><Id>0x010027901c89c000</Id></ContentMeta>"),
                    ]
                )
            )
            self.assertEqual(extract_title_ids_from_pfs0(late_xml_nsp), ("010027901C89C000",))

            ticketless_nsp = root / "TicketlessMerged.nsp"
            ticketless_nsp.write_bytes(
                _build_pfs0(
                    [
                        *small_addon_ncas,
                        ("eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee.nca", base_prog_nca),
                    ]
                )
            )
            self.assertIn("010027901C89C000", extract_title_ids_from_pfs0(ticketless_nsp, keys_path=keys_file))


class Phase2BBinaryFirstIdentificationTests(unittest.TestCase):
    def test_extension_map_migration_cso_zso_cxi_cfa(self) -> None:
        self.assertNotIn(".cso", UNAMBIGUOUS_EXTENSION_MAP)
        self.assertIn(".cso", AMBIGUOUS_DISC_EXTENSIONS)
        self.assertIn(".zso", AMBIGUOUS_DISC_EXTENSIONS)
        self.assertEqual(UNAMBIGUOUS_EXTENSION_MAP.get(".cxi"), "3ds")
        self.assertEqual(UNAMBIGUOUS_EXTENSION_MAP.get(".cfa"), "3ds")

    def test_tier1_overrides_extensions_and_quarantines_corrupt_or_mismatched_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # 1. HTML error page saved as `.gba` or `.nsp` -> quarantined immediately!
            html_gba = d / "Pokemon Emerald.gba"
            html_gba.write_bytes(b"<!DOCTYPE html><html><body>Cloudflare 403</body></html>")
            r_html_gba = identify_single_file(html_gba)
            self.assertIsNone(r_html_gba.system_id)
            self.assertEqual(r_html_gba.method, DetectionMethod.UNIDENTIFIED)
            self.assertIn("HTML", r_html_gba.reason)

            html_nsp = d / "Mario [0100000000010000].nsp"
            html_nsp.write_bytes(b"  <html><title>Quota Exceeded</title></html>")
            r_html_nsp = identify_single_file(html_nsp)
            self.assertIsNone(r_html_nsp.system_id)
            self.assertEqual(r_html_nsp.method, DetectionMethod.UNIDENTIFIED)

            # 2. DOOM IWAD `.wad` -> quarantined instead of routed to Wii!
            doom_wad = d / "DOOM2.wad"
            doom_wad.write_bytes(b"IWAD" + struct.pack("<II", 2306, 0x10000) + b"\x00" * 32)
            r_doom = identify_single_file(doom_wad)
            self.assertIsNone(r_doom.system_id)
            self.assertIn("DOOM", r_doom.reason)

            # 3. Valid Wii `.wad` -> identified at Tier 1 (`BINARY_MAGIC`)
            wii_wad = d / "HomebrewChannel.wad"
            wii_wad.write_bytes(struct.pack(">I", 0x20) + b"Is\x00\x00" + b"\x00" * 32)
            r_wii_wad = identify_single_file(wii_wad)
            self.assertEqual(r_wii_wad.system_id, "wii")
            self.assertEqual(r_wii_wad.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(r_wii_wad.confidence, "high")

            # 4. iNES binary header inside a misnamed `.nds` -> Tier 1 WINS (`nes`)!
            misnamed = d / "SuperMarioBros.nds"
            misnamed.write_bytes(b"NES\x1a\x02\x01\x01\x00" + b"\x00" * 32)
            r_mis = identify_single_file(misnamed)
            self.assertEqual(r_mis.system_id, "nes")
            self.assertEqual(r_mis.method, DetectionMethod.BINARY_MAGIC)

            # 5. Bogus `.3ds` lacking NCSD/NCCH -> quarantined (strict magic!)
            bogus_3ds = d / "CorruptGame.3ds"
            bogus_3ds.write_bytes(b"\x00" * 0x400)
            r_bogus = identify_single_file(bogus_3ds)
            self.assertIsNone(r_bogus.system_id)
            self.assertEqual(r_bogus.method, DetectionMethod.UNIDENTIFIED)

            # 6. Truncated `.wua` archive preview slice -> allowed as Tier-4 medium confidence
            wua_preview = d / "BreathOfTheWild.wua"
            wua_preview.write_bytes(b"\x00" * 1024)
            r_wua_prev = identify_single_file(wua_preview, logical_size=4_000_000_000)
            self.assertEqual(r_wua_prev.system_id, "wiiu")
            self.assertEqual(r_wua_prev.method, DetectionMethod.UNAMBIGUOUS_EXTENSION)
            self.assertEqual(r_wua_prev.confidence, "medium")
            # Whereas a complete bogus `.wua` (actual_size == logical_size) fails strict verification!
            r_wua_full = identify_single_file(wua_preview)
            self.assertIsNone(r_wua_full.system_id)

            # 7. Non-strict headerless `.gba` (not HTML) -> Tier-4 fallback with `confidence="medium"`
            homebrew_gba = d / "HomebrewDemo.gba"
            homebrew_gba.write_bytes(b"\xEA\x00\x00\x00" + b"\x11" * 256)
            r_hb = identify_single_file(homebrew_gba)
            self.assertEqual(r_hb.system_id, "gba")
            self.assertEqual(r_hb.method, DetectionMethod.UNAMBIGUOUS_EXTENSION)
            self.assertEqual(r_hb.confidence, "medium")

    def test_extensionless_and_bin_cartridge_identification_with_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # 1. GBA ROM named `download.bin` -> Tier 1 identifies `gba` + title & serial!
            gba = bytearray(0x200)
            gba[0x04:0x24] = GBA_NINTENDO_LOGO_PREFIX
            gba[0xA0:0xAC] = b"METROID4USA\x00"
            gba[0xAC:0xB0] = b"AMTE"
            gba[0xB0:0xB2] = b"01"
            gba[0xB2] = 0x96
            gba[0xBD] = (-(sum(gba[0xA0:0xBD]) + 0x19)) & 0xFF
            p_gba = d / "download.bin"
            p_gba.write_bytes(bytes(gba))

            res_gba = identify_single_file(p_gba)
            self.assertEqual(res_gba.system_id, "gba")
            self.assertEqual(res_gba.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res_gba.internal_title, "METROID4USA")
            self.assertEqual(res_gba.product_serial, "AMTE")

            # 2. Standalone 3DS `.cxi` (NCCH) -> `3ds` + encryption flag + serial
            cxi = bytearray(0x200)
            cxi[0x100:0x104] = b"NCCH"
            struct.pack_into("<Q", cxi, 0x108, 0x0004000000164800)
            cxi[0x150:0x15A] = b"CTR-P-BNDA"
            cxi[0x18D] = 0x02
            cxi[0x18F] = 0x00  # Encrypted
            p_cxi = d / "PokemonSun.cxi"
            p_cxi.write_bytes(bytes(cxi))

            res_cxi = identify_single_file(p_cxi)
            self.assertEqual(res_cxi.system_id, "3ds")
            self.assertEqual(res_cxi.method, DetectionMethod.BINARY_MAGIC)
            self.assertTrue(res_cxi.is_encrypted_3ds)
            self.assertEqual(res_cxi.product_serial, "CTR-P-BNDA")

    def test_cso_and_zso_binary_disambiguation_ps2_vs_psp_with_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # 1. PS2 `.cso` -> MUST route to `ps2` (NOT `psp`!) with serial & media type
            ps2_iso = _build_minimal_iso(
                sys_ident=b"PLAYSTATION",
                root_files={b"SYSTEM.CNF": b"BOOT2 = cdrom0:\\SLUS_203.12;1\r\nVER = 1.00\r\n"},
            )
            ps2_cso_path = d / "FinalFantasyX.cso"
            ps2_cso_path.write_bytes(
                _pack_ciso_or_ziso(ps2_iso, magic=b"CISO", reported_total_bytes=2_000_000_000)
            )
            res_ps2 = identify_single_file(ps2_cso_path)
            self.assertEqual(res_ps2.system_id, "ps2")
            self.assertEqual(res_ps2.method, DetectionMethod.BINARY_MAGIC)
            self.assertEqual(res_ps2.disc_media_type, "dvd")
            self.assertEqual(res_ps2.product_serial, "SLUS-20312")

            # 2. PSP `.zso` -> routes to `psp` with SFO title, serial, disc numbers
            psp_sfo = _build_sfo({
                "TITLE": "Crisis Core - Final Fantasy VII",
                "DISC_ID": "ULUS10336",
                "DISC_NUMBER": 1,
                "DISC_TOTAL": 1,
            })
            psp_iso = _build_minimal_iso(
                sys_ident=b"PSP GAME",
                subdir=(b"PSP_GAME", {b"PARAM.SFO": psp_sfo}),
            )
            psp_zso_path = d / "CrisisCore.zso"
            psp_zso_path.write_bytes(
                _pack_ciso_or_ziso(psp_iso, magic=b"ZISO", reported_total_bytes=1_000_000_000)
            )
            res_psp = identify_single_file(psp_zso_path)
            self.assertEqual(res_psp.system_id, "psp")
            self.assertEqual(res_psp.internal_title, "Crisis Core - Final Fantasy VII")
            self.assertEqual(res_psp.product_serial, "ULUS10336")
            self.assertEqual(res_psp.binary_disc_number, 1)
            self.assertEqual(res_psp.binary_disc_total, 1)

            # 3. Corrupt `.cso` -> quarantined instead of blindly routed to `psp`!
            bad_cso = d / "Corrupt.cso"
            bad_cso.write_bytes(b"CISO" + b"\x00" * 64)
            res_bad = identify_single_file(bad_cso)
            self.assertIsNone(res_bad.system_id)
            self.assertEqual(res_bad.method, DetectionMethod.UNIDENTIFIED)

    def test_optical_internal_metadata_attached_across_gc_saturn_dc_psx_pbp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # 1. GameCube `.gcz` (disc 2, internal title + serial)
            dhead = bytearray(0x80)
            dhead[0x00:0x06] = b"GALE01"
            dhead[0x06] = 1  # Disc 2
            dhead[0x1C:0x20] = b"\xc2\x33\x9f\x3d"
            dhead[0x20:0x36] = b"Super Smash Bros Melee"
            comp_blk = zlib.compress(bytes(dhead))
            gcz_hdr = struct.pack("<IIQQII", 0xB10BC001, 0, len(comp_blk), 1_459_978_240, 16384, 1)
            gcz_path = d / "Melee.gcz"
            gcz_path.write_bytes(gcz_hdr + struct.pack("<Q", 0) + struct.pack("<I", 0) + comp_blk)

            res_gc = identify_single_file(gcz_path)
            self.assertEqual(res_gc.system_id, "gc")
            self.assertEqual(res_gc.internal_title, "Super Smash Bros Melee")
            self.assertEqual(res_gc.product_serial, "GALE01")
            self.assertEqual(res_gc.binary_disc_number, 2)

            # 2. Saturn `.cue` + `.bin` -> attaches Saturn IP.BIN title, serial, CD-2/4
            sat_dir = d / "sat"
            sat_dir.mkdir()
            sat_sec0 = bytearray(2352)
            sat_sec0[0:12] = b"\x00" + b"\xff" * 10 + b"\x00"
            sat_sec0[15] = 1
            sat_sec0[16 : 16 + 16] = b"SEGA SEGASATURN "
            sat_sec0[16 + 0x20 : 16 + 0x2A] = b"MK-81070  "
            sat_sec0[16 + 0x38 : 16 + 0x40] = b"CD-2/4  "
            sat_sec0[16 + 0x60 : 16 + 0x72] = b"PANZER DRAGOON SAGA"[:18]
            (sat_dir / "track01.bin").write_bytes(bytes(sat_sec0))
            sat_cue = sat_dir / "game.cue"
            sat_cue.write_text('FILE "track01.bin" BINARY\n  TRACK 01 MODE1/2352\n    INDEX 01 00:00:00\n', encoding="utf-8")

            res_sat = identify_single_file(sat_cue)
            self.assertEqual(res_sat.system_id, "saturn")
            self.assertEqual(res_sat.product_serial, "MK-81070")
            self.assertEqual(res_sat.binary_disc_number, 2)
            self.assertEqual(res_sat.binary_disc_total, 4)
            self.assertEqual(res_sat.internal_title, "PANZER DRAGOON SAG")

            # 3. Dreamcast `.gdi` -> attaches IP.BIN title, serial, GD-ROM1/2
            dc_dir = d / "dc"
            dc_dir.mkdir()
            dc_sec0 = bytearray(2048)
            dc_sec0[0x00:0x10] = b"SEGA SEGAKATANA "
            dc_sec0[0x28:0x34] = b"GD-ROM1/2   "
            dc_sec0[0x40:0x4A] = b"MK-51000  "
            dc_sec0[0x80:0x8F] = b"SONIC ADVENTURE"
            (dc_dir / "track03.bin").write_bytes(bytes(dc_sec0))
            dc_gdi = dc_dir / "game.gdi"
            dc_gdi.write_text('1\n3 45000 4 2048 "track03.bin" 0\n', encoding="utf-8")

            res_dc = identify_single_file(dc_gdi)
            self.assertEqual(res_dc.system_id, "dreamcast")
            self.assertEqual(res_dc.internal_title, "SONIC ADVENTURE")
            self.assertEqual(res_dc.product_serial, "MK-51000")
            self.assertEqual(res_dc.binary_disc_number, 1)
            self.assertEqual(res_dc.binary_disc_total, 2)

            # 4. PS1 `.pbp` -> attaches embedded PARAM.SFO title, serial, disc numbers
            sfo = _build_sfo({
                "TITLE": "Final Fantasy VII",
                "DISC_ID": "SCUS94163",
                "DISC_NUMBER": 2,
                "DISC_TOTAL": 3,
            })
            sfo_off = 40
            psar_off = sfo_off + len(sfo)
            pbp_hdr = struct.pack(
                "<4sI8I",
                b"\x00PBP",
                0x00010000,
                sfo_off,
                psar_off,
                psar_off,
                psar_off,
                psar_off,
                psar_off,
                psar_off,
                psar_off,
            )
            pbp_path = d / "EBOOT.PBP"
            pbp_path.write_bytes(pbp_hdr + sfo + b"PSISOIMG0000" + b"\x00" * 32)

            res_pbp = identify_single_file(pbp_path)
            self.assertEqual(res_pbp.system_id, "psx")
            self.assertEqual(res_pbp.internal_title, "Final Fantasy VII")
            self.assertEqual(res_pbp.product_serial, "SCUS94163")
            self.assertEqual(res_pbp.binary_disc_number, 2)
            self.assertEqual(res_pbp.binary_disc_total, 3)

            # 5. Directory with HTML-corrupt `.nsp` + valid `.nsp` does NOT bundle the corrupt HTML file
            sw_dir = d / "sw_mix"
            sw_dir.mkdir()
            (sw_dir / "Game [0100AAA000000000].nsp").write_bytes(b"<!DOCTYPE html><html>err</html>")
            (sw_dir / "Game [0100AAA000000800].nsp").write_bytes(
                _build_minimal_pfs0_with_tik("0100AAA0000008000000000000000000")
            )
            sw_items = identify_directory(sw_dir)
            self.assertEqual(len(sw_items), 2)
            by_name = {i.primary_file.name: i for i in sw_items}
            self.assertIsNone(by_name["Game [0100AAA000000000].nsp"].system_id)
            self.assertEqual(by_name["Game [0100AAA000000800].nsp"].system_id, "switch")


if __name__ == "__main__":
    unittest.main()
