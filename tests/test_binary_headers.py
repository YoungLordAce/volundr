"""Synthetic byte-level unit tests for `src/binary_headers.py` (Phase 2A)."""

from __future__ import annotations

import io
import struct
import tempfile
import unittest
from pathlib import Path
import zlib

from src.binary_headers import (
    BinaryHeaderMatch,
    CisoSectorReader,
    CorruptDownload,
    GBA_NINTENDO_LOGO_PREFIX,
    NINTENDO_LOGO_BYTES,
    crc16_modbus,
    lz4_decompress_block,
    parse_dreamcast_metadata,
    parse_gc_wii_metadata,
    parse_pbp_metadata,
    parse_psp_sfo_metadata,
    parse_saturn_metadata,
    parse_sfo_bytes,
    parse_system_cnf_metadata,
    sniff_3ds,
    sniff_binary_header,
    sniff_ciso_or_ziso,
    sniff_corrupt_or_html,
    sniff_gba,
    sniff_n64,
    sniff_nds,
    sniff_nes_or_fds,
    sniff_snes,
    sniff_wii_wad,
    sniff_wiiu_single_file,
)


def _build_sfo(entries: dict[str, str | int]) -> bytes:
    """Build a valid Sony `\\x00PSF` v1.1 `PARAM.SFO` binary table."""
    keys = list(entries.keys())
    key_table = bytearray()
    key_offsets: list[int] = []
    for k in keys:
        key_offsets.append(len(key_table))
        key_table.extend(k.encode("utf-8") + b"\x00")
    while len(key_table) % 4 != 0:
        key_table.append(0)

    data_table = bytearray()
    index_entries = bytearray()
    for idx, k in enumerate(keys):
        val = entries[k]
        data_rel = len(data_table)
        if isinstance(val, int):
            fmt = 0x0404
            raw = struct.pack("<I", val)
            max_len = 4
            data_table.extend(raw)
            param_len = 4
        else:
            fmt = 0x0204
            raw = val.encode("utf-8") + b"\x00"
            param_len = len(raw)
            max_len = (param_len + 3) & ~3
            data_table.extend(raw.ljust(max_len, b"\x00"))
        index_entries.extend(
            struct.pack("<HHIII", key_offsets[idx], fmt, param_len, max_len, data_rel)
        )

    key_table_off = 20 + len(index_entries)
    data_table_off = key_table_off + len(key_table)
    header = struct.pack("<4sIIII", b"\x00PSF", 0x00000101, key_table_off, data_table_off, len(keys))
    return header + bytes(index_entries) + bytes(key_table) + bytes(data_table)


def _make_iso9660_record(name: bytes, extent_lba: int, data_len: int, is_dir: bool = False) -> bytes:
    """Construct a single ISO9660 directory record."""
    flags = 0x02 if is_dir else 0x00
    name_len = len(name)
    rec_len = 33 + name_len + (1 if name_len % 2 == 0 else 0)
    rec = bytearray(rec_len)
    rec[0] = rec_len
    struct.pack_into("<I", rec, 2, extent_lba)
    struct.pack_into(">I", rec, 6, extent_lba)
    struct.pack_into("<I", rec, 10, data_len)
    struct.pack_into(">I", rec, 14, data_len)
    rec[25] = flags
    rec[32] = name_len
    rec[33 : 33 + name_len] = name
    return bytes(rec)


def _build_minimal_iso(
    *,
    sys_ident: bytes,
    root_files: dict[bytes, bytes] | None = None,
    subdir: tuple[bytes, dict[bytes, bytes]] | None = None,
    pvd_lba: int = 16,
    total_sectors: int = 32,
) -> bytes:
    """Build a synthetic 2048-byte/sector cooked ISO9660 disc image in memory."""
    sectors: dict[int, bytes] = {}
    next_lba = pvd_lba + 2  # leave pvd_lba for PVD, pvd_lba+1 for root dir

    root_dir = bytearray()
    root_dir.extend(_make_iso9660_record(b"\x00", pvd_lba + 1, 2048, is_dir=True))
    root_dir.extend(_make_iso9660_record(b"\x01", pvd_lba + 1, 2048, is_dir=True))

    if root_files:
        for fname, payload in root_files.items():
            file_lba = next_lba
            n_secs = max(1, (len(payload) + 2047) // 2048)
            for i in range(n_secs):
                chunk = payload[i * 2048 : (i + 1) * 2048].ljust(2048, b"\x00")
                sectors[file_lba + i] = chunk
            next_lba += n_secs
            root_dir.extend(_make_iso9660_record(fname + b";1", file_lba, len(payload), is_dir=False))

    if subdir is not None:
        dir_name, sub_files = subdir
        sub_dir_lba = next_lba
        next_lba += 1
        sub_dir = bytearray()
        sub_dir.extend(_make_iso9660_record(b"\x00", sub_dir_lba, 2048, is_dir=True))
        sub_dir.extend(_make_iso9660_record(b"\x01", pvd_lba + 1, 2048, is_dir=True))
        for fname, payload in sub_files.items():
            file_lba = next_lba
            n_secs = max(1, (len(payload) + 2047) // 2048)
            for i in range(n_secs):
                chunk = payload[i * 2048 : (i + 1) * 2048].ljust(2048, b"\x00")
                sectors[file_lba + i] = chunk
            next_lba += n_secs
            sub_dir.extend(_make_iso9660_record(fname + b";1", file_lba, len(payload), is_dir=False))
        sectors[sub_dir_lba] = bytes(sub_dir).ljust(2048, b"\x00")
        root_dir.extend(_make_iso9660_record(dir_name, sub_dir_lba, len(sub_dir), is_dir=True))

    sectors[pvd_lba + 1] = bytes(root_dir).ljust(2048, b"\x00")

    pvd = bytearray(2048)
    pvd[0:6] = b"\x01CD001"
    pvd[6] = 1
    pvd[8 : 8 + len(sys_ident)] = sys_ident[:32]
    root_rec = _make_iso9660_record(b"\x00", pvd_lba + 1, len(root_dir), is_dir=True)
    pvd[156 : 156 + len(root_rec)] = root_rec
    sectors[pvd_lba] = bytes(pvd)

    n_total = max(total_sectors, next_lba)
    out = bytearray(n_total * 2048)
    for lba, sec in sectors.items():
        out[lba * 2048 : (lba + 1) * 2048] = sec
    return bytes(out)


def _lz4_compress_literal_only(data: bytes) -> bytes:
    """Encode a valid raw LZ4 block using pure literals (plus optional simple RLE for runs of zeros)."""
    # Use a simple literal-only LZ4 block — 100% valid raw LZ4 block format!
    n = len(data)
    out = bytearray()
    if n < 15:
        out.append(n << 4)
    else:
        out.append(15 << 4)
        rem = n - 15
        while rem >= 255:
            out.append(255)
            rem -= 255
        out.append(rem)
    out.extend(data)
    return bytes(out)


def _pack_ciso_or_ziso(
    iso_bytes: bytes,
    *,
    magic: bytes = b"CISO",
    plain_sectors: set[int] | None = None,
    index_shift: int = 0,
    reported_total_bytes: int | None = None,
) -> bytes:
    """Pack a cooked 2048-byte/sector ISO into a valid CISO v1 (raw deflate) or ZISO (raw LZ4) image."""
    block_size = 2048
    total_blocks = (len(iso_bytes) + block_size - 1) // block_size
    total_bytes = reported_total_bytes if reported_total_bytes is not None else len(iso_bytes)
    plain_set = plain_sectors or set()

    header_size = 0x18
    index_bytes_len = (total_blocks + 1) * 4
    align = 1 << index_shift
    data_start = ((header_size + index_bytes_len + align - 1) // align) * align

    body = bytearray(data_start - (header_size + index_bytes_len))
    entries: list[int] = []

    for blk in range(total_blocks):
        sec = iso_bytes[blk * block_size : (blk + 1) * block_size].ljust(block_size, b"\x00")
        cur_off = header_size + index_bytes_len + len(body)
        assert cur_off % align == 0
        shifted = cur_off >> index_shift

        if blk in plain_set:
            entries.append(shifted | 0x80000000)
            payload = sec
        elif magic == b"CISO":
            entries.append(shifted)
            co = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
            payload = co.compress(sec) + co.flush()
        else:
            entries.append(shifted)
            payload = _lz4_compress_literal_only(sec)

        body.extend(payload)
        rem = (header_size + index_bytes_len + len(body)) % align
        if rem:
            body.extend(b"\x00" * (align - rem))

    end_off = header_size + index_bytes_len + len(body)
    entries.append(end_off >> index_shift)

    hdr = struct.pack("<4sIQIBBH", magic, header_size, total_bytes, block_size, 1, index_shift, 0)
    idx_table = struct.pack(f"<{len(entries)}I", *entries)
    return hdr + idx_table + bytes(body)


def _build_gba_header(title: bytes = b"POKEMON EMER", serial: bytes = b"BPEE", maker: bytes = b"01") -> bytes:
    buf = bytearray(0xC0)
    buf[0x04:0x24] = GBA_NINTENDO_LOGO_PREFIX
    buf[0xA0 : 0xA0 + len(title)] = title[:12]
    buf[0xAC : 0xAC + len(serial)] = serial[:4]
    buf[0xB0 : 0xB0 + len(maker)] = maker[:2]
    buf[0xB2] = 0x96
    buf[0xBD] = (-(sum(buf[0xA0:0xBD]) + 0x19)) & 0xFF
    return bytes(buf)


def _build_nds_header(
    title: bytes = b"NEW MARIO",
    serial: bytes = b"A2DE",
    unitcode: int = 0x00,
) -> bytes:
    buf = bytearray(0x200)
    buf[0x00 : len(title)] = title[:12]
    buf[0x0C : 0x0C + len(serial)] = serial[:4]
    buf[0x12] = unitcode
    buf[0xC0 : 0xC0 + len(NINTENDO_LOGO_BYTES)] = NINTENDO_LOGO_BYTES
    logo_crc = crc16_modbus(buf[0xC0:0x15C])
    struct.pack_into("<H", buf, 0x15C, logo_crc)
    hdr_crc = crc16_modbus(bytes(buf[0x000:0x15E]))
    struct.pack_into("<H", buf, 0x15E, hdr_crc)
    return bytes(buf)


def _build_snes_rom(
    *,
    header_offset: int = 0x7FC0,
    copier_header: bool = False,
    title: bytes = b"SUPER MARIO WORLD    ",
    map_mode: int = 0x20,
    rom_type: int = 0x02,
    rom_size_code: int = 0x09,
    ram_size_code: int = 0x01,
    country: int = 0x01,
    checksum: int = 0xA0DA,
    reset_vec: int = 0x8000,
) -> bytes:
    body_size = max(header_offset + 0x40, 0x80000)  # 512 KiB minimum (or larger for ExHiROM)
    # Round body_size up to a multiple of 1024 so copier_header makes file_size % 1024 == 512
    body_size = ((body_size + 1023) // 1024) * 1024
    buf = bytearray(body_size)
    off = header_offset
    buf[off : off + 21] = title[:21].ljust(21, b" ")
    buf[off + 0x15] = map_mode
    buf[off + 0x16] = rom_type
    buf[off + 0x17] = rom_size_code
    buf[off + 0x18] = ram_size_code
    buf[off + 0x19] = country
    struct.pack_into("<H", buf, off + 0x1C, checksum ^ 0xFFFF)
    struct.pack_into("<H", buf, off + 0x1E, checksum)
    struct.pack_into("<H", buf, off + 0x3C, reset_vec)
    if copier_header:
        return (b"\x00" * 0x200) + bytes(buf)
    return bytes(buf)


def _build_minimal_cia(title_id: int = 0x0004000000055D00) -> bytes:
    """Build a minimal valid 3DS `.cia` header + RSA-2048 SHA256 TMD + 1 content chunk."""
    header_size = 0x2020
    cert_size = 0x40
    tik_size = 0x40
    sig_block_len = 0x140  # sig_type 0x010004 (RSA-2048 SHA256)
    body_len = 0x9C4 + 0x30
    tmd_size = sig_block_len + body_len
    content_size = 0x400

    cia_hdr = bytearray(header_size)
    struct.pack_into("<I", cia_hdr, 0x00, header_size)
    struct.pack_into("<I", cia_hdr, 0x08, cert_size)
    struct.pack_into("<I", cia_hdr, 0x0C, tik_size)
    struct.pack_into("<I", cia_hdr, 0x10, tmd_size)
    struct.pack_into("<Q", cia_hdr, 0x18, content_size)

    def _align64(n: int) -> int:
        return (n + 0x3F) & ~0x3F

    tmd = bytearray(tmd_size)
    struct.pack_into(">I", tmd, 0, 0x010004)
    struct.pack_into(">Q", tmd, sig_block_len + 0x4C, title_id)
    struct.pack_into(">H", tmd, sig_block_len + 0x9E, 1)  # 1 content chunk
    rec_off = sig_block_len + 0x9C4
    struct.pack_into(">I", tmd, rec_off + 0, 1)           # content_id
    struct.pack_into(">H", tmd, rec_off + 4, 0)           # cindex = 0
    struct.pack_into(">H", tmd, rec_off + 6, 0x0000)      # decrypted
    struct.pack_into(">Q", tmd, rec_off + 8, content_size)

    out = bytearray()
    out.extend(cia_hdr)
    out.extend(b"\x00" * (_align64(header_size) - header_size))
    out.extend(b"\x00" * _align64(cert_size))
    out.extend(b"\x00" * _align64(tik_size))
    out.extend(tmd)
    out.extend(b"\x00" * (_align64(tmd_size) - tmd_size))
    out.extend(b"\x00" * content_size)
    return bytes(out)


class TestCorruptAndHtmlRejection(unittest.TestCase):
    """Tests for `sniff_corrupt_or_html` and HTML/XML/JSON rejection in `sniff_binary_header`."""

    def test_html_doctype_and_bom_rejected(self) -> None:
        html = b"\xef\xbb\xbf  \r\n<!DOCTYPE html><html><body>503 Service Unavailable</body></html>"
        res = sniff_corrupt_or_html(html, ext=".gba")
        self.assertIsInstance(res, CorruptDownload)
        assert isinstance(res, CorruptDownload)
        self.assertEqual(res.detected_kind, "html")
        self.assertEqual(res.reason, "File appears to be an HTML/web error page, not a binary ROM")

    def test_html_tag_without_doctype_rejected(self) -> None:
        res = sniff_corrupt_or_html(b"\n\t<html lang='en'><head><title>Cloudflare</title></head></html>", ext=".nsp")
        self.assertIsInstance(res, CorruptDownload)
        assert isinstance(res, CorruptDownload)
        self.assertEqual(res.detected_kind, "html")

    def test_xml_rejected_for_non_xml_extensions_only(self) -> None:
        xml = b'<?xml version="1.0" encoding="UTF-8"?><Error><Code>AccessDenied</Code></Error>'
        rejected = sniff_corrupt_or_html(xml, ext=".iso")
        self.assertIsInstance(rejected, CorruptDownload)
        assert isinstance(rejected, CorruptDownload)
        self.assertEqual(rejected.detected_kind, "xml")

        allowed = sniff_corrupt_or_html(xml, ext=".xml")
        self.assertIsNone(allowed)

    def test_json_error_response_rejected(self) -> None:
        res = sniff_corrupt_or_html(b'  { "error" : "Daily download quota exceeded" }', ext=".gba")
        self.assertIsInstance(res, CorruptDownload)
        assert isinstance(res, CorruptDownload)
        self.assertEqual(res.detected_kind, "json_error")

    def test_sniff_binary_header_quarantines_html_saved_as_gba(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_gba = Path(tmp) / "Pokemon Emerald.gba"
            fake_gba.write_bytes(b"<!doctype html><html><body>Quota exceeded</body></html>")
            res = sniff_binary_header(fake_gba)
            self.assertIsInstance(res, CorruptDownload)


class TestCartridgeAndPackageSniffers(unittest.TestCase):
    """Tests for NES/FDS, N64, GBA, NDS, SNES, Wii WAD, Wii U, and 3DS binary sniffers."""

    def test_nes_ines_nes2_unif_and_fds(self) -> None:
        # iNES 1.0 (mapper 4, battery)
        ines = b"NES\x1a\x08\x10\x42\x00" + b"\x00" * 8
        m_ines = sniff_nes_or_fds(ines)
        self.assertIsNotNone(m_ines)
        assert m_ines is not None
        self.assertEqual(m_ines.system_id, "nes")
        self.assertEqual(m_ines.extra_flags["format"], "ines")
        self.assertEqual(m_ines.extra_flags["mapper"], 4)
        self.assertTrue(m_ines.extra_flags["has_battery"])

        # NES 2.0 (mapper 0x123 = 291)
        nes2 = bytearray(16)
        nes2[0:4] = b"NES\x1a"
        nes2[6] = 0x30  # low nibble 3
        nes2[7] = 0x28  # mid nibble 2 + NES 2.0 marker (0x08)
        nes2[8] = 0x01  # high nibble 1
        m_nes2 = sniff_nes_or_fds(bytes(nes2))
        self.assertIsNotNone(m_nes2)
        assert m_nes2 is not None
        self.assertEqual(m_nes2.extra_flags["format"], "nes2")
        self.assertEqual(m_nes2.extra_flags["mapper"], 0x123)

        # UNIF
        unif = b"UNIF" + struct.pack("<I", 7) + b"\x00" * 24
        m_unif = sniff_nes_or_fds(unif)
        self.assertIsNotNone(m_unif)
        assert m_unif is not None
        self.assertEqual(m_unif.system_id, "nes")
        self.assertEqual(m_unif.extra_flags["format"], "unif")

        # Headered FDS
        fds_hdr = b"FDS\x1a\x02" + b"\x00" * 11 + b"\x01*NINTENDO-HVC*" + b"\x00" * 16
        m_fds = sniff_nes_or_fds(fds_hdr)
        self.assertIsNotNone(m_fds)
        assert m_fds is not None
        self.assertEqual(m_fds.system_id, "nes")
        self.assertEqual(m_fds.extra_flags["disk_sides"], 2)

        # Headerless FDS
        fds_raw = b"\x01*NINTENDO-HVC*\x01" + b"ZLD " + b"\x00" * 32
        m_fds_raw = sniff_nes_or_fds(fds_raw)
        self.assertIsNotNone(m_fds_raw)
        assert m_fds_raw is not None
        self.assertEqual(m_fds_raw.system_id, "nes")
        self.assertEqual(m_fds_raw.extra_flags["format"], "fds_headerless")

    def test_n64_all_three_endian_layouts(self) -> None:
        z64 = bytearray(0x40)
        z64[0:4] = b"\x80\x37\x12\x40"
        z64[0x20:0x34] = b"SUPER MARIO 64      "
        z64[0x3B:0x3F] = b"NSME"

        # v64: 16-bit byte-swapped
        v64 = bytearray(z64)
        for i in range(0, len(v64), 2):
            v64[i], v64[i + 1] = v64[i + 1], v64[i]

        # n64: 32-bit little-endian word-reversed
        n64 = bytearray(z64)
        for i in range(0, len(n64), 4):
            n64[i : i + 4] = n64[i : i + 4][::-1]

        for raw, expected_order in ((bytes(z64), "z64"), (bytes(v64), "v64"), (bytes(n64), "n64")):
            match = sniff_n64(raw)
            self.assertIsNotNone(match, f"Failed for {expected_order}")
            assert match is not None
            self.assertEqual(match.system_id, "n64")
            self.assertEqual(match.internal_title, "SUPER MARIO 64")
            self.assertEqual(match.product_serial, "NSME")
            self.assertEqual(match.extra_flags["byte_order"], expected_order)

    def test_gba_valid_and_corrupt_checksum(self) -> None:
        valid = _build_gba_header(b"POKEMON EMER", b"BPEE", b"01")
        m = sniff_gba(valid)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.system_id, "gba")
        self.assertEqual(m.internal_title, "POKEMON EMER")
        self.assertEqual(m.product_serial, "BPEE")

        # Corrupt header complement byte at 0xBD
        bad_chk = bytearray(valid)
        bad_chk[0xBD] ^= 0x01
        self.assertIsNone(sniff_gba(bytes(bad_chk)))

        # Corrupt fixed byte 0xB2 != 0x96
        bad_fixed = bytearray(valid)
        bad_fixed[0xB2] = 0x00
        self.assertIsNone(sniff_gba(bytes(bad_fixed)))

    def test_nds_and_dsi_crc16_validation(self) -> None:
        nds = _build_nds_header(b"MARIOKARTDS", b"AMCE", unitcode=0x00)
        m = sniff_nds(nds)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.system_id, "nds")
        self.assertEqual(m.internal_title, "MARIOKARTDS")
        self.assertEqual(m.product_serial, "AMCE")
        self.assertFalse(m.extra_flags["is_dsi"])
        self.assertTrue(m.extra_flags["logo_bytes_verified"])

        dsi = _build_nds_header(b"POKEMON B", b"IRBO", unitcode=0x02)
        m_dsi = sniff_nds(dsi)
        self.assertIsNotNone(m_dsi)
        assert m_dsi is not None
        self.assertTrue(m_dsi.extra_flags["is_dsi"])

        # Corrupt header CRC16 -> rejected
        bad = bytearray(nds)
        bad[0x15E] ^= 0xFF
        self.assertIsNone(sniff_nds(bytes(bad)))

    def test_snes_lorom_hirom_exhirom_and_copier_header(self) -> None:
        # LoROM without copier header
        lorom = _build_snes_rom(header_offset=0x7FC0, copier_header=False, title=b"SUPER MARIO WORLD", map_mode=0x20)
        m_lo = sniff_snes(io.BytesIO(lorom), len(lorom))
        self.assertIsNotNone(m_lo)
        assert m_lo is not None
        self.assertEqual(m_lo.system_id, "snes")
        self.assertEqual(m_lo.internal_title, "SUPER MARIO WORLD")
        self.assertEqual(m_lo.extra_flags["mapping"], "LoROM")
        self.assertFalse(m_lo.extra_flags["has_copier_header"])

        # HiROM with 512-byte SMC copier header
        hirom = _build_snes_rom(
            header_offset=0xFFC0,
            copier_header=True,
            title=b"CHRONO TRIGGER",
            map_mode=0x31,
            rom_size_code=0x0C,
        )
        m_hi = sniff_snes(io.BytesIO(hirom), len(hirom))
        self.assertIsNotNone(m_hi)
        assert m_hi is not None
        self.assertEqual(m_hi.system_id, "snes")
        self.assertEqual(m_hi.internal_title, "CHRONO TRIGGER")
        self.assertEqual(m_hi.extra_flags["mapping"], "HiROM")
        self.assertTrue(m_hi.extra_flags["has_copier_header"])
        self.assertEqual(m_hi.extra_flags["header_offset"], 0x101C0)

        # ExHiROM (0x40FFC0)
        exhi = _build_snes_rom(
            header_offset=0x40FFC0,
            copier_header=False,
            title=b"TALES OF PHANTASIA",
            map_mode=0x35,
            rom_size_code=0x0D,
        )
        m_ex = sniff_snes(io.BytesIO(exhi), len(exhi))
        self.assertIsNotNone(m_ex)
        assert m_ex is not None
        self.assertEqual(m_ex.extra_flags["mapping"], "ExHiROM")

        # Invalid checksum complement -> rejected
        bad = bytearray(lorom)
        bad[0x7FC0 + 0x1C] ^= 0x01
        self.assertIsNone(sniff_snes(io.BytesIO(bytes(bad)), len(bad)))

        # Invalid reset vector (< 0x8000) -> rejected
        bad_vec = _build_snes_rom(header_offset=0x7FC0, reset_vec=0x1234)
        self.assertIsNone(sniff_snes(io.BytesIO(bad_vec), len(bad_vec)))

    def test_wii_wad_vs_doom_iwad_and_pwad(self) -> None:
        for wad_type in (b"Is\x00\x00", b"ib\x00\x00", b"Bk\x00\x00"):
            hdr = struct.pack(">I", 0x20) + wad_type + b"\x00" * 24
            m = sniff_wii_wad(hdr)
            self.assertIsNotNone(m)
            assert m is not None
            self.assertEqual(m.system_id, "wii")

        doom_iwad = b"IWAD" + struct.pack("<II", 2306, 0x00100000) + b"\x00" * 20
        doom_pwad = b"PWAD" + struct.pack("<II", 12, 0x00001000) + b"\x00" * 20
        self.assertIsNone(sniff_wii_wad(doom_iwad))
        self.assertIsNone(sniff_wii_wad(doom_pwad))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "DOOM2.wad"
            p.write_bytes(doom_iwad)
            res = sniff_binary_header(p)
            self.assertIsInstance(res, CorruptDownload)
            assert isinstance(res, CorruptDownload)
            self.assertEqual(res.detected_kind, "doom_wad")

    def test_wiiu_single_file_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            cases = [
                ("game.wux", b"WUX0\x2e\xd0\x99\x10" + b"\x00" * 32, "wux", None),
                ("homebrew.wuhb", b"WUHB" + b"\x00" * 32, "wuhb", None),
                ("zelda.wud", b"WUP-P-ALZE" + b"\x00" * 32, "wud", "WUP-P-ALZE"),
                ("bundle.wua", b"\x00" * 140 + b"\x16\x9f\x52\xd6", "wua", None),
            ]
            for name, payload, fmt, expected_serial in cases:
                p = d / name
                p.write_bytes(payload)
                m = sniff_binary_header(p)
                self.assertIsInstance(m, BinaryHeaderMatch, f"Failed for {name}")
                assert isinstance(m, BinaryHeaderMatch)
                self.assertEqual(m.system_id, "wiiu")
                self.assertEqual(m.extra_flags["format"], fmt)
                self.assertEqual(m.product_serial, expected_serial)

    def test_3ds_ncsd_ncch_3dsx_cia_and_strict_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)

            # 1. NCSD (.3ds) with Partition 0 NCCH at 0x4000 (0x20 media units)
            ncsd_buf = bytearray(0x4200)
            ncsd_buf[0x100:0x104] = b"NCSD"
            struct.pack_into("<Q", ncsd_buf, 0x108, 0x0004000000055D00)
            struct.pack_into("<I", ncsd_buf, 0x120, 0x20)  # Partition 0 offset = 0x4000
            struct.pack_into("<I", ncsd_buf, 0x124, 0x10)
            ncsd_buf[0x4100:0x4104] = b"NCCH"
            struct.pack_into("<Q", ncsd_buf, 0x4108, 0x0004000000055D00)
            ncsd_buf[0x4150:0x415A] = b"CTR-P-AREE"
            ncsd_buf[0x418F] = 0x04  # NoCrypto (decrypted)
            p_ncsd = d / "game.3ds"
            p_ncsd.write_bytes(bytes(ncsd_buf))
            m_ncsd = sniff_binary_header(p_ncsd)
            self.assertIsInstance(m_ncsd, BinaryHeaderMatch)
            assert isinstance(m_ncsd, BinaryHeaderMatch)
            self.assertEqual(m_ncsd.system_id, "3ds")
            self.assertEqual(m_ncsd.extra_flags["title_id"], "0004000000055d00")
            self.assertEqual(m_ncsd.product_serial, "CTR-P-AREE")
            self.assertFalse(m_ncsd.extra_flags["is_encrypted"])

            # 2. Standalone NCCH executable (.cxi) & data-only (.cfa)
            cxi = bytearray(0x200)
            cxi[0x100:0x104] = b"NCCH"
            struct.pack_into("<Q", cxi, 0x108, 0x0004000000164800)
            cxi[0x150:0x15A] = b"CTR-P-BNDA"
            cxi[0x18D] = 0x02  # Executable -> CXI
            cxi[0x18F] = 0x00  # Encrypted
            p_cxi = d / "game.cxi"
            p_cxi.write_bytes(bytes(cxi))
            m_cxi = sniff_binary_header(p_cxi)
            self.assertIsInstance(m_cxi, BinaryHeaderMatch)
            assert isinstance(m_cxi, BinaryHeaderMatch)
            self.assertEqual(m_cxi.system_id, "3ds")
            self.assertEqual(m_cxi.extra_flags["format"], "cxi")
            self.assertEqual(m_cxi.extra_flags["title_id"], "0004000000164800")
            self.assertTrue(m_cxi.extra_flags["is_encrypted"])

            cfa = bytearray(cxi)
            cfa[0x18D] = 0x01  # Data-only -> CFA
            cfa[0x18F] = 0x04  # Decrypted
            m_cfa = sniff_3ds(io.BytesIO(bytes(cfa)), bytes(cfa))
            self.assertIsNotNone(m_cfa)
            assert m_cfa is not None
            self.assertEqual(m_cfa.extra_flags["format"], "cfa")
            self.assertFalse(m_cfa.extra_flags["is_encrypted"])

            # 3. 3DSX homebrew
            p_3dsx = d / "hb.3dsx"
            p_3dsx.write_bytes(b"3DSX" + b"\x00" * 0x40)
            m_3dsx = sniff_binary_header(p_3dsx)
            self.assertIsInstance(m_3dsx, BinaryHeaderMatch)
            assert isinstance(m_3dsx, BinaryHeaderMatch)
            self.assertEqual(m_3dsx.system_id, "3ds")
            self.assertEqual(m_3dsx.extra_flags["format"], "3dsx")

            # 4. Valid CIA
            p_cia = d / "game.cia"
            p_cia.write_bytes(_build_minimal_cia(0x0004000000055D00))
            m_cia = sniff_binary_header(p_cia)
            self.assertIsInstance(m_cia, BinaryHeaderMatch)
            assert isinstance(m_cia, BinaryHeaderMatch)
            self.assertEqual(m_cia.system_id, "3ds")
            self.assertEqual(m_cia.extra_flags["format"], "cia")
            self.assertEqual(m_cia.extra_flags["title_id"], "0004000000055d00")

            # 5. Bogus `.3ds` lacking NCSD/NCCH -> must NOT match 3DS
            p_bogus = d / "corrupt.3ds"
            p_bogus.write_bytes(b"\x00" * 0x400)
            self.assertIsNone(sniff_binary_header(p_bogus))


class TestCisoAndZisoSectorReader(unittest.TestCase):
    """Tests for `CisoSectorReader`, pure-Python LZ4 decompression, and PS2 vs PSP CSO/ZSO sniffing."""

    def test_lz4_decompress_block_literals_and_overlapping_match(self) -> None:
        # 4 literals "ABCD" + match offset=2, len=6 -> "ABCDCDCDCD"
        stream = bytes([
            (4 << 4) | 2,  # 4 literals, match_len = 2 + 4 = 6
            *b"ABCD",
            0x02, 0x00,    # offset = 2
        ])
        self.assertEqual(lz4_decompress_block(stream), b"ABCDCDCDCD")

    def test_ciso_distinguishes_ps2_boot2_from_psp_game(self) -> None:
        ps2_iso = _build_minimal_iso(
            sys_ident=b"PLAYSTATION",
            root_files={b"SYSTEM.CNF": b"BOOT2 = cdrom0:\\SLUS_203.12;1\r\nVER = 1.00\r\n"},
        )
        ps2_cso = _pack_ciso_or_ziso(
            ps2_iso,
            magic=b"CISO",
            reported_total_bytes=1_200_000_000,
        )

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
        # Mix uncompressed (top-bit set on Sector 16) + raw-deflate blocks!
        psp_cso = _pack_ciso_or_ziso(psp_iso, magic=b"CISO", plain_sectors={16})

        m_ps2 = sniff_ciso_or_ziso(io.BytesIO(ps2_cso), ps2_cso[:0x200])
        self.assertIsNotNone(m_ps2)
        assert m_ps2 is not None
        self.assertEqual(m_ps2.system_id, "ps2")
        self.assertEqual(m_ps2.product_serial, "SLUS-20312")
        self.assertEqual(m_ps2.extra_flags["disc_media_type"], "dvd")

        m_psp = sniff_ciso_or_ziso(io.BytesIO(psp_cso), psp_cso[:0x200])
        self.assertIsNotNone(m_psp)
        assert m_psp is not None
        self.assertEqual(m_psp.system_id, "psp")
        self.assertEqual(m_psp.internal_title, "Crisis Core - Final Fantasy VII")
        self.assertEqual(m_psp.product_serial, "ULUS10336")
        self.assertEqual(m_psp.disc_number, 1)
        self.assertEqual(m_psp.disc_total, 1)

    def test_ziso_lz4_with_index_shift_alignment(self) -> None:
        ps2_iso = _build_minimal_iso(
            sys_ident=b"PLAYSTATION",
            root_files={b"SYSTEM.CNF": b"BOOT2 = cdrom0:\\SLPM_650.51;1\r\n"},
        )
        ps2_zso = _pack_ciso_or_ziso(
            ps2_iso,
            magic=b"ZISO",
            index_shift=2,  # 4-byte aligned blocks with trailing zero padding!
            reported_total_bytes=600_000_000,
        )
        m = sniff_ciso_or_ziso(io.BytesIO(ps2_zso), ps2_zso[:0x200])
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.system_id, "ps2")
        self.assertEqual(m.product_serial, "SLPM-65051")
        self.assertEqual(m.extra_flags["format"], "ziso")
        self.assertEqual(m.extra_flags["disc_media_type"], "cd")

    def test_dolphin_ciso_rejected_by_ciso_sector_reader(self) -> None:
        # Dolphin CISO: magic "CISO", u32 block_size = 0x200000 at 0x04, 0/1 block map at 0x08..0x8000
        dolphin = bytearray(0x8040)
        dolphin[0:4] = b"CISO"
        struct.pack_into("<I", dolphin, 4, 0x200000)
        dolphin[8:0x100] = b"\x01" * 0xF8
        dolphin[0x801C:0x8020] = b"\xc2\x33\x9f\x3d"  # GC magic
        with self.assertRaises(ValueError):
            CisoSectorReader(io.BytesIO(bytes(dolphin)))
        self.assertIsNone(sniff_ciso_or_ziso(io.BytesIO(bytes(dolphin)), bytes(dolphin[:0x200])))


class TestOpticalMetadataParsers(unittest.TestCase):
    """Tests for GC/Wii, Saturn, Dreamcast, SYSTEM.CNF, PBP, and PSP_GAME/PARAM.SFO parsers."""

    def test_gc_wii_metadata_single_and_multidisc(self) -> None:
        dhead = bytearray(0x60)
        dhead[0x00:0x06] = b"GALE01"
        dhead[0x06] = 0  # Disc 1
        dhead[0x20:0x37] = b"Super Smash Bros. Melee"

        meta_single = parse_gc_wii_metadata(bytes(dhead))
        self.assertEqual(meta_single.product_serial, "GALE01")
        self.assertEqual(meta_single.internal_title, "Super Smash Bros. Melee")
        self.assertIsNone(meta_single.disc_number)

        meta_d1 = parse_gc_wii_metadata(bytes(dhead), is_multidisc=True)
        self.assertEqual(meta_d1.disc_number, 1)

        dhead[0x06] = 1  # Disc 2
        meta_d2 = parse_gc_wii_metadata(bytes(dhead))
        self.assertEqual(meta_d2.disc_number, 2)

    def test_saturn_ip_bin_metadata(self) -> None:
        sec0 = bytearray(0x100)
        sec0[0x00:0x10] = b"SEGA SEGASATURN "
        sec0[0x20:0x2A] = b"MK-81009  "
        sec0[0x38:0x40] = b"CD-2/3  "
        sec0[0x60:0x73] = b"PANZER DRAGOON SAGA"
        meta = parse_saturn_metadata(bytes(sec0))
        self.assertEqual(meta.product_serial, "MK-81009")
        self.assertEqual(meta.disc_number, 2)
        self.assertEqual(meta.disc_total, 3)
        self.assertEqual(meta.internal_title, "PANZER DRAGOON SAGA")

    def test_dreamcast_ip_bin_metadata_both_offsets(self) -> None:
        # Hardware IP.BIN offset (0x25: "GD-ROM1/3")
        sec0_hw = bytearray(0x100)
        sec0_hw[0x00:0x10] = b"SEGA SEGAKATANA "
        sec0_hw[0x20:0x30] = b"7B43 GD-ROM1/3  "
        sec0_hw[0x40:0x4A] = b"MK-51059  "
        sec0_hw[0x80:0x87] = b"SHENMUE"
        m_hw = parse_dreamcast_metadata(bytes(sec0_hw))
        self.assertEqual(m_hw.product_serial, "MK-51059")
        self.assertEqual(m_hw.disc_number, 1)
        self.assertEqual(m_hw.disc_total, 3)
        self.assertEqual(m_hw.internal_title, "SHENMUE")

        # Offset 0x28..0x34 placement
        sec0_alt = bytearray(0x100)
        sec0_alt[0x28:0x31] = b"GD-ROM2/2"
        sec0_alt[0x40:0x4A] = b"T-1210N   "
        sec0_alt[0x80:0x8F] = b"SKIES OF ARCADIA"[:15]
        m_alt = parse_dreamcast_metadata(bytes(sec0_alt))
        self.assertEqual(m_alt.product_serial, "T-1210N")
        self.assertEqual(m_alt.disc_number, 2)
        self.assertEqual(m_alt.disc_total, 2)

    def test_system_cnf_ps1_and_ps2_serials(self) -> None:
        m_ps1 = parse_system_cnf_metadata(b"BOOT = cdrom:\\SLUS_005.94;1\r\nTCB = 4\r\n")
        self.assertEqual(m_ps1.product_serial, "SLUS-00594")

        m_ps2 = parse_system_cnf_metadata(b"BOOT2 = cdrom0:\\SCES_502.94;1\r\nVER = 1.01\r\n")
        self.assertEqual(m_ps2.product_serial, "SCES-50294")

    def test_pbp_and_psp_param_sfo_metadata(self) -> None:
        sfo = _build_sfo({
            "TITLE": "Final Fantasy VII",
            "DISC_ID": "SCUS94163",
            "DISC_NUMBER": 2,
            "DISC_TOTAL": 3,
        })
        self.assertEqual(parse_sfo_bytes(sfo)["TITLE"], "Final Fantasy VII")

        m_sfo = parse_psp_sfo_metadata(sfo)
        self.assertEqual(m_sfo.internal_title, "Final Fantasy VII")
        self.assertEqual(m_sfo.product_serial, "SCUS94163")
        self.assertEqual(m_sfo.disc_number, 2)
        self.assertEqual(m_sfo.disc_total, 3)

        # Wrap PARAM.SFO inside a Sony `.pbp` EBOOT header (offset 0x28 -> 40)
        sfo_off = 40
        icon0_off = sfo_off + len(sfo)
        pbp_hdr = struct.pack("<4sI8I", b"\x00PBP", 0x00010000, sfo_off, icon0_off, icon0_off, icon0_off, icon0_off, icon0_off, icon0_off, icon0_off)
        pbp_bytes = pbp_hdr + sfo + b"PSISOIMG0000"

        for src in (pbp_bytes, io.BytesIO(pbp_bytes)):
            m_pbp = parse_pbp_metadata(src)
            self.assertEqual(m_pbp.internal_title, "Final Fantasy VII")
            self.assertEqual(m_pbp.product_serial, "SCUS94163")
            self.assertEqual(m_pbp.disc_number, 2)
            self.assertEqual(m_pbp.disc_total, 3)


if __name__ == "__main__":
    unittest.main()
