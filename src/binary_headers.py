"""Pure-Python, zero-subprocess Tier-1 binary header sniffers, CISO/ZISO sector reader, and optical metadata parsers."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import struct
from pathlib import Path
from typing import Any, BinaryIO, Protocol
import zlib

from src.ctr_decrypt import inspect_cia_header


# Full 156-byte Huffman/LZ-compressed Nintendo boot logo shared by GBA (`0x04..0xA0`)
# and NDS (`0xC0..0x15C`). Its CRC-16/MODBUS checksum is `0xCF56`.
NINTENDO_LOGO_BYTES: bytes = bytes.fromhex(
    "24FFAE51699AA2213D84820A84E409AD"
    "11248B98C0817F21A352BE199309CE20"
    "10464A4AF82731EC58C7E83382E3CEBF"
    "85F4DF94CE4B09C194568AC01372A7FC"
    "9F844D73A3CA9A615897A327FC039876"
    "231DC7610304AE56BF38840040A70EFD"
    "FF52FE036F9530F197FBC08560D68025"
    "A963BE03014E38E2F9A234FFBB3E0344"
    "780090CB88113A9465C07C6387F03CAF"
    "D625E48B380AAC7221D4F807"
)
GBA_NINTENDO_LOGO_PREFIX: bytes = NINTENDO_LOGO_BYTES[:32]

# Official 48-byte Nintendo scrolling boot logo at `0x104..0x134` in Game Boy / Game Boy Color ROMs
GB_NINTENDO_LOGO_BYTES: bytes = bytes.fromhex(
    "CEED6666CC0D000B03730083000C000D"
    "0008111F8889000EDCCC6EE6DDDDD999"
    "BBBB67636E0EECCCDDDC999FBBB9333E"
)
_CD_SYNC_MAGIC: bytes = b"\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00"

# Recognized Nintendo 3DS extensions (including standalone NCCH `.cxi` / `.cfa`)
RECOGNIZED_3DS_EXTENSIONS: frozenset[str] = frozenset({
    ".3ds", ".cci", ".zcci", ".cxi", ".cfa", ".3dsx", ".cia",
})

# Formats that MUST carry valid binary headers and cannot be trusted by extension alone
STRICT_MAGIC_EXTENSIONS: frozenset[str] = frozenset({
    ".wad", ".3ds", ".cci", ".cxi", ".cfa", ".3dsx", ".cia",
    ".wux", ".wuhb", ".wua", ".wud",
})

_ZARCHIVE_FOOTER_MAGIC: bytes = b"\x16\x9f\x52\xd6"
_WII_WAD_TYPES: frozenset[bytes] = frozenset({b"Is\x00\x00", b"ib\x00\x00", b"Bk\x00\x00"})
_DOOM_WAD_MAGICS: frozenset[bytes] = frozenset({b"IWAD", b"PWAD"})
_VALID_CISO_BLOCK_SIZES: frozenset[int] = frozenset({2048, 4096, 8192, 16384, 32768, 65536})
_MAX_SNES_ROM_BYTES: int = 32 * 1024 * 1024 + 512

_HTML_PREFIX_RE = re.compile(rb"^(?:<!doctype\s+html\b|<html(?=[\s>/]))", re.IGNORECASE)
_XML_PREFIX_RE = re.compile(rb"^<\?xml\b", re.IGNORECASE)
_JSON_ERROR_RE = re.compile(rb'^\{\s*"error"\s*:', re.IGNORECASE)

_BOOT2_VALUE_RE = re.compile(rb"\bBOOT2\s*=\s*([^\r\n]+)", re.IGNORECASE)
_BOOT1_VALUE_RE = re.compile(rb"\bBOOT\s*=\s*([^\r\n]+)", re.IGNORECASE)
_PS_SERIAL_RE = re.compile(r"([A-Z]{4})[_\-\s]?(\d{3})\.?(\d{2})", re.IGNORECASE)
_SATURN_DISC_RE = re.compile(r"CD-\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_DC_DISC_RE = re.compile(r"GD-ROM\s*(\d+)\s*/\s*(\d+)", re.IGNORECASE)
_PRINTABLE_SERIAL_RE = re.compile(r"^[A-Z0-9][A-Z0-9\-_]{2,15}$")


@dataclass(frozen=True, slots=True)
class BinaryHeaderMatch:
    """Result of deterministic Tier-1 binary header/signature verification."""

    system_id: str
    reason: str
    internal_title: str | None = None
    product_serial: str | None = None
    disc_number: int | None = None
    disc_total: int | None = None
    extra_flags: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CorruptDownload:
    """Indicates a file is an HTML/web error response or non-ROM file rather than a valid ROM."""

    reason: str
    detected_kind: str = "html"


@dataclass(frozen=True, slots=True)
class OpticalMetadata:
    """Internal title, product serial, and disc numbers parsed from optical disc headers/SFO."""

    internal_title: str | None = None
    product_serial: str | None = None
    disc_number: int | None = None
    disc_total: int | None = None


class _SectorReadable(Protocol):
    """Minimal duck-typed sector reader contract shared by `SectorReader` and `CisoSectorReader`."""

    has_iso9660_pvd: bool
    pvd_lba: int
    logical_file_size: int

    def read_sector(self, lba: int) -> bytes: ...
    def read_logical_bytes(self, start_lba: int, byte_length: int) -> bytes: ...


# ---------------------------------------------------------------------------
# Internal text & checksum helpers
# ---------------------------------------------------------------------------


def _clean_ascii_field(raw: bytes, *, allow_sjis: bool = False) -> str | None:
    """Decode a fixed-width ROM header string field, stripping NUL padding and excess whitespace."""
    if not raw:
        return None
    trimmed = raw.split(b"\x00", 1)[0]
    if not trimmed:
        return None
    if allow_sjis:
        try:
            text = trimmed.decode("shift_jis")
        except UnicodeDecodeError:
            text = trimmed.decode("latin-1", errors="ignore")
    else:
        text = trimmed.decode("ascii", errors="ignore")
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned or None


def _clean_serial_field(raw: bytes) -> str | None:
    """Decode and validate an ASCII product serial / game code from a binary header."""
    text = _clean_ascii_field(raw)
    if not text:
        return None
    upper = text.upper()
    if _PRINTABLE_SERIAL_RE.fullmatch(upper):
        return upper
    return None


def crc16_modbus(data: bytes) -> int:
    """Compute CRC-16/MODBUS (poly `0xA001`, init `0xFFFF`, no final XOR) used by Nintendo DS headers."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def lz4_decompress_block(src: bytes, max_output: int = 65536) -> bytes:
    """
    Pure-Python raw LZ4 block decompressor (zero external dependencies) for `.zso` / CSO v2 sectors.

    Raises `ValueError` on truncated or malformed LZ4 streams.
    """
    out = bytearray()
    pos = 0
    src_len = len(src)

    while pos < src_len:
        token = src[pos]
        pos += 1

        lit_len = token >> 4
        if lit_len == 15:
            while True:
                if pos >= src_len:
                    raise ValueError("Truncated LZ4 literal length")
                extra = src[pos]
                pos += 1
                lit_len += extra
                if extra != 255:
                    break

        if pos + lit_len > src_len:
            raise ValueError("Truncated LZ4 literal payload")
        if len(out) + lit_len > max_output:
            raise ValueError("LZ4 block exceeds max_output limit")
        out.extend(src[pos : pos + lit_len])
        pos += lit_len

        if pos >= src_len or len(out) >= max_output:
            break

        if pos + 2 > src_len:
            raise ValueError("Truncated LZ4 match offset")
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(out):
            raise ValueError(f"Invalid LZ4 match offset {offset} at output len {len(out)}")

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if pos >= src_len:
                    raise ValueError("Truncated LZ4 match length")
                extra = src[pos]
                pos += 1
                match_len += extra
                if extra != 255:
                    break

        if len(out) + match_len > max_output:
            raise ValueError("LZ4 match exceeds max_output limit")

        # Handle overlapping RLE-style copies cleanly
        match_start = len(out) - offset
        if offset >= match_len:
            out.extend(out[match_start : match_start + match_len])
        else:
            for i in range(match_len):
                out.append(out[match_start + i])

        if len(out) >= max_output:
            break

    return bytes(out)


# ---------------------------------------------------------------------------
# 1. Corrupt / Web-Wrapper Rejection
# ---------------------------------------------------------------------------


def sniff_corrupt_or_html(head: bytes, ext: str = "") -> CorruptDownload | None:
    """
    Detect HTML error pages, unexpected XML documents, or JSON error responses masquerading as ROMs.

    Checks leading non-whitespace bytes (ignoring optional UTF-8 BOM) for:
      - `<!doctype html` / `<html`
      - `<?xml` (unless `ext.lower() == ".xml"`)
      - `{"error"` JSON error payloads
    """
    if not head:
        return None

    trimmed = head
    if trimmed.startswith(b"\xef\xbb\xbf"):
        trimmed = trimmed[3:]
    trimmed = trimmed.lstrip(b" \t\r\n")
    if not trimmed:
        return None

    if _HTML_PREFIX_RE.match(trimmed):
        return CorruptDownload(
            reason="File appears to be an HTML/web error page, not a binary ROM",
            detected_kind="html",
        )

    if ext.lower() != ".xml" and _XML_PREFIX_RE.match(trimmed):
        return CorruptDownload(
            reason="File appears to be an XML/web error document, not a binary ROM",
            detected_kind="xml",
        )

    if _JSON_ERROR_RE.match(trimmed):
        return CorruptDownload(
            reason="File appears to be a JSON API error response, not a binary ROM",
            detected_kind="json_error",
        )

    return None


# ---------------------------------------------------------------------------
# 2. Cartridge & Package Binary Signatures
# ---------------------------------------------------------------------------


def sniff_nes_or_fds(head: bytes) -> BinaryHeaderMatch | None:
    """Identify NES (iNES / NES 2.0 / UNIF) and Famicom Disk System (headered / headerless) ROMs."""
    if len(head) >= 16 and head[:4] == b"NES\x1a":
        flags6 = head[6]
        flags7 = head[7]
        is_nes2 = (flags7 & 0x0C) == 0x08
        mapper = (flags6 >> 4) | (flags7 & 0xF0)
        if is_nes2:
            mapper |= (head[8] & 0x0F) << 8
        fmt = "NES 2.0" if is_nes2 else "iNES"
        return BinaryHeaderMatch(
            system_id="nes",
            reason=f"{fmt} binary header (`NES\\x1a`, mapper {mapper})",
            extra_flags={
                "format": "nes2" if is_nes2 else "ines",
                "mapper": mapper,
                "has_trainer": bool(flags6 & 0x04),
                "has_battery": bool(flags6 & 0x02),
            },
        )

    if len(head) >= 32 and head[:4] == b"UNIF":
        revision = int.from_bytes(head[4:8], "little")
        return BinaryHeaderMatch(
            system_id="nes",
            reason=f"NES UNIF binary header (`UNIF` rev {revision})",
            extra_flags={"format": "unif", "revision": revision},
        )

    if len(head) >= 16 and head[:4] == b"FDS\x1a":
        sides = head[4]
        serial = _clean_serial_field(head[0x20:0x24]) if len(head) >= 0x24 else None
        return BinaryHeaderMatch(
            system_id="nes",
            reason=f"Famicom Disk System headered image (`FDS\\x1a`, {sides} side(s))",
            product_serial=serial,
            extra_flags={"format": "fds_headered", "disk_sides": sides},
        )

    if len(head) >= 15 and head[:15] == b"\x01*NINTENDO-HVC*":
        serial = _clean_serial_field(head[0x10:0x14]) if len(head) >= 0x14 else None
        return BinaryHeaderMatch(
            system_id="nes",
            reason="Famicom Disk System headerless disk image (`*NINTENDO-HVC*`)",
            product_serial=serial,
            extra_flags={"format": "fds_headerless"},
        )

    return None


def _deswap_n64_header(head64: bytes) -> tuple[bytes, str] | None:
    """De-swap the first 64 bytes of an N64 ROM into canonical big-endian `.z64` byte order."""
    if len(head64) < 4:
        return None
    magic = head64[:4]
    if magic == b"\x80\x37\x12\x40":
        return head64[:64], "z64"
    if magic == b"\x37\x80\x40\x12":
        buf = bytearray(head64[:64])
        for i in range(0, len(buf) - 1, 2):
            buf[i], buf[i + 1] = buf[i + 1], buf[i]
        return bytes(buf), "v64"
    if magic == b"\x40\x12\x37\x80":
        buf = bytearray(head64[:64])
        for i in range(0, len(buf) - 3, 4):
            buf[i : i + 4] = buf[i : i + 4][::-1]
        return bytes(buf), "n64"
    return None


def sniff_n64(head: bytes) -> BinaryHeaderMatch | None:
    """Identify Nintendo 64 ROMs across `.z64` (BE), `.v64` (byteswapped), and `.n64` (LE) layouts."""
    deswapped = _deswap_n64_header(head)
    if deswapped is None:
        return None
    canonical, byte_order = deswapped
    title: str | None = None
    serial: str | None = None
    if len(canonical) >= 0x3F:
        title = _clean_ascii_field(canonical[0x20:0x34], allow_sjis=True)
        serial = _clean_serial_field(canonical[0x3B:0x3F])
    return BinaryHeaderMatch(
        system_id="n64",
        reason=f"Nintendo 64 binary header (`{byte_order}` byte order)",
        internal_title=title,
        product_serial=serial,
        extra_flags={"byte_order": byte_order},
    )


def sniff_gba(head: bytes) -> BinaryHeaderMatch | None:
    """
    Identify Game Boy Advance ROMs via Nintendo boot logo prefix (`0x04..0x24`),
    fixed byte `0xB2 == 0x96`, and 8-bit header complement checksum at `0xBD`.
    """
    if len(head) < 0xC0:
        return None
    if head[0x04:0x24] != GBA_NINTENDO_LOGO_PREFIX:
        return None
    if head[0xB2] != 0x96:
        return None

    expected_chk = (-(sum(head[0xA0:0xBD]) + 0x19)) & 0xFF
    if head[0xBD] != expected_chk:
        return None

    title = _clean_ascii_field(head[0xA0:0xAC])
    serial = _clean_serial_field(head[0xAC:0xB0])
    maker = _clean_ascii_field(head[0xB0:0xB2])
    return BinaryHeaderMatch(
        system_id="gba",
        reason=f"GBA Nintendo logo + valid header complement checksum (`0x{expected_chk:02X}`)",
        internal_title=title,
        product_serial=serial,
        extra_flags={"maker_code": maker} if maker else {},
    )


def sniff_nds(head: bytes) -> BinaryHeaderMatch | None:
    """
    Identify Nintendo DS / DSi ROMs (`.nds`, `.dsi`, `.srl`) via Nintendo logo CRC-16 (`0xCF56` at
    `0x15C..0x15E`) and full header CRC-16 (`0x000..0x15E == u16_le(0x15E)`).
    """
    if len(head) < 0x160:
        return None
    logo_crc_field = int.from_bytes(head[0x15C:0x15E], "little")
    if logo_crc_field != 0xCF56:
        return None

    hdr_crc_field = int.from_bytes(head[0x15E:0x160], "little")
    calc_hdr_crc = crc16_modbus(head[0x000:0x15E])
    if calc_hdr_crc != hdr_crc_field:
        return None

    title = _clean_ascii_field(head[0x00:0x0C])
    serial = _clean_serial_field(head[0x0C:0x10])
    unitcode = head[0x12]
    logo_bytes_valid = crc16_modbus(head[0xC0:0x15C]) == 0xCF56
    platform_label = "DSi" if unitcode in (0x02, 0x03) else "NDS"
    return BinaryHeaderMatch(
        system_id="nds",
        reason=f"{platform_label} header verified (logo CRC16 `0xCF56`, header CRC16 `0x{hdr_crc_field:04X}`)",
        internal_title=title,
        product_serial=serial,
        extra_flags={
            "unitcode": unitcode,
            "is_dsi": unitcode in (0x02, 0x03),
            "logo_bytes_verified": logo_bytes_valid,
        },
    )


def _is_valid_snes_title(raw_title: bytes) -> tuple[bool, str | None]:
    """Validate a 21-byte SNES internal title (ASCII `0x20..0x7E` or JIS half-width Katakana `0xA1..0xDF`)."""
    if len(raw_title) != 21:
        return False, None
    # Allow trailing NUL padding, but no embedded control bytes before trailing NULs
    stripped_nuls = raw_title.rstrip(b"\x00")
    if not stripped_nuls:
        return False, None

    non_space = 0
    for b in stripped_nuls:
        if 0x20 <= b <= 0x7E:
            if b != 0x20:
                non_space += 1
        elif 0xA1 <= b <= 0xDF:
            non_space += 1
        else:
            return False, None

    if non_space < 2:
        return False, None
    return True, _clean_ascii_field(stripped_nuls, allow_sjis=True)


def sniff_snes(fh: BinaryIO, file_size: int) -> BinaryHeaderMatch | None:
    """
    Identify Super Nintendo (SNES / SFC) ROMs by scoring internal cartridge headers at
    LoROM (`0x7FC0`), HiROM (`0xFFC0`), and ExHiROM (`0x40FFC0`), accounting for an optional
    512-byte SMC copier header (`file_size % 1024 == 512`).
    """
    if file_size < 0x8000 or file_size > _MAX_SNES_ROM_BYTES:
        return None

    copier_off = 0x200 if (file_size % 1024 == 512) else 0
    rom_body_size = file_size - copier_off

    candidates: tuple[tuple[int, str, tuple[int, ...]], ...] = (
        (0x7FC0, "LoROM", (0x00, 0x02, 0x03)),
        (0xFFC0, "HiROM", (0x01, 0x05)),
        (0x40FFC0, "ExHiROM", (0x05,)),
    )

    best: tuple[int, str, str | None, int] | None = None
    for base_off, mapping, expected_low_nibbles in candidates:
        abs_off = base_off + copier_off
        if abs_off + 0x40 > file_size:
            continue
        try:
            fh.seek(abs_off)
            blk = fh.read(0x40)
        except OSError:
            continue
        if len(blk) < 0x40:
            continue

        complement = int.from_bytes(blk[0x1C:0x1E], "little")
        checksum = int.from_bytes(blk[0x1E:0x20], "little")
        if (complement ^ checksum) != 0xFFFF:
            continue

        reset_vec = int.from_bytes(blk[0x3C:0x3E], "little")
        if reset_vec < 0x8000 or reset_vec == 0xFFFF:
            continue

        rom_size_code = blk[0x17]
        ram_size_code = blk[0x18]
        if not (0x05 <= rom_size_code <= 0x0F):
            continue
        if not (0x00 <= ram_size_code <= 0x0C):
            continue

        title_ok, title = _is_valid_snes_title(blk[0x00:0x15])
        if not title_ok:
            continue

        map_mode = blk[0x15]
        rom_type = blk[0x16]
        country = blk[0x19]

        score = 0
        if (map_mode & 0xE0) == 0x20:
            score += 3
        if (map_mode & 0x0F) in expected_low_nibbles:
            score += 3
        if country <= 0x14:
            score += 1
        if 0 < checksum < 0xFFFF:
            score += 1
        if rom_type <= 0x36 or rom_type in (0xF3, 0xF5, 0xF6, 0xF9):
            score += 1
        declared_bytes = (1 << rom_size_code) * 1024
        if rom_body_size <= declared_bytes and rom_body_size >= declared_bytes // 2:
            score += 2

        if score < 5:
            continue
        if best is None or score > best[0]:
            best = (score, mapping, title, abs_off)

    if best is None:
        return None

    score, mapping, title, abs_off = best
    copier_note = " + 512B copier header" if copier_off else ""
    return BinaryHeaderMatch(
        system_id="snes",
        reason=f"SNES {mapping} internal header at `0x{abs_off:X}` (score {score}{copier_note})",
        internal_title=title,
        extra_flags={
            "mapping": mapping,
            "has_copier_header": bool(copier_off),
            "header_offset": abs_off,
            "score": score,
        },
    )


def sniff_wii_wad(head: bytes) -> BinaryHeaderMatch | None:
    """
    Identify Nintendo Wii `.wad` packages (`u32_be(0x00) == 0x20` and type magic
    `Is\\x00\\x00`, `ib\\x00\\x00`, or `Bk\\x00\\x00`), rejecting DOOM `IWAD`/`PWAD`.
    """
    if len(head) < 0x20:
        return None
    if head[:4] in _DOOM_WAD_MAGICS:
        return None
    hdr_size = int.from_bytes(head[0x00:0x04], "big")
    wad_type = head[0x04:0x08]
    if hdr_size != 0x20 or wad_type not in _WII_WAD_TYPES:
        return None

    type_label = wad_type[:2].decode("ascii")
    return BinaryHeaderMatch(
        system_id="wii",
        reason=f"Nintendo Wii WAD package header (`0x20`, type `{type_label}`)",
        extra_flags={"format": "wad", "wad_type": type_label},
    )


def sniff_wiiu_single_file(
    fh: BinaryIO,
    head: bytes,
    file_size: int,
) -> BinaryHeaderMatch | None:
    """Identify single-file Nintendo Wii U images (`.wux`, `.wuhb`, `.wud`, and ZArchive `.wua`)."""
    if len(head) >= 4 and head[:4] == b"WUX0":
        return BinaryHeaderMatch(
            system_id="wiiu",
            reason="Wii U compressed disc image (`WUX0` magic)",
            extra_flags={"format": "wux"},
        )

    if len(head) >= 4 and head[:4] == b"WUHB":
        return BinaryHeaderMatch(
            system_id="wiiu",
            reason="Wii U Homebrew Bundle (`WUHB` magic)",
            extra_flags={"format": "wuhb"},
        )

    if len(head) >= 6 and head[:6] in (b"WUP-P-", b"WUP-U-"):
        serial = _clean_serial_field(head[:10]) if len(head) >= 10 else None
        return BinaryHeaderMatch(
            system_id="wiiu",
            reason=f"Wii U raw disc image (`{head[:6].decode('ascii')}` header)",
            product_serial=serial,
            extra_flags={"format": "wud"},
        )

    if file_size >= 4:
        try:
            fh.seek(file_size - 4)
            tail = fh.read(4)
        except OSError:
            tail = b""
        if tail == _ZARCHIVE_FOOTER_MAGIC:
            return BinaryHeaderMatch(
                system_id="wiiu",
                reason="Wii U ZArchive `.wua` footer magic (`0x169F52D6`)",
                extra_flags={"format": "wua"},
            )

    return None


def sniff_3ds(
    fh: BinaryIO,
    head: bytes,
    *,
    file_path: Path | None = None,
) -> BinaryHeaderMatch | None:
    """
    Strictly validate Nintendo 3DS binary containers:
      - `NCSD` at `0x100` (`.3ds`, `.cci`)
      - `NCCH` at `0x100` (`.cxi`, `.cfa`, standalone `.cci`)
      - `3DSX` at `0x00` (`.3dsx` homebrew)
      - Valid `.cia` header + TMD signature block
    """
    if len(head) >= 0x20 and head[:4] == b"3DSX":
        return BinaryHeaderMatch(
            system_id="3ds",
            reason="Nintendo 3DS homebrew executable (`3DSX` magic)",
            extra_flags={"format": "3dsx"},
        )

    if len(head) >= 0x190 and head[0x100:0x104] == b"NCSD":
        tid_int = int.from_bytes(head[0x108:0x110], "little")
        tid_hex = f"{tid_int:016x}"
        product_code: str | None = None
        is_encrypted = False
        is_zerokey = False

        part0_mu = int.from_bytes(head[0x120:0x124], "little")
        part_offsets: list[int] = [part0_mu * 0x200] if part0_mu > 0 else []
        for idx in range(1, 8):
            off_mu = int.from_bytes(head[0x120 + idx * 8 : 0x124 + idx * 8], "little")
            sz_mu = int.from_bytes(head[0x124 + idx * 8 : 0x128 + idx * 8], "little")
            if sz_mu > 0 and off_mu > 0 and (off_mu * 0x200) not in part_offsets:
                part_offsets.append(off_mu * 0x200)

        all_zerokey = True
        for p_idx, part_off in enumerate(part_offsets):
            try:
                fh.seek(part_off)
                ncch = fh.read(0x200)
            except OSError:
                continue
            if len(ncch) < 0x190 or ncch[0x100:0x104] != b"NCCH":
                continue
            if p_idx == 0:
                product_code = _clean_serial_field(ncch[0x150:0x160])
            flags7 = ncch[0x18F]
            if flags7 & 0x04:  # NoCrypto
                continue
            is_encrypted = True
            pid = int.from_bytes(ncch[0x108:0x110], "little")
            if not ((flags7 & 0x01) and (pid & (0x10 << 32)) == 0):
                all_zerokey = False
        if is_encrypted:
            is_zerokey = all_zerokey

        return BinaryHeaderMatch(
            system_id="3ds",
            reason=f"Nintendo 3DS NCSD container (`NCSD` at `0x100`, TitleID `{tid_hex}`)",
            product_serial=product_code or tid_hex,
            extra_flags={
                "format": "ncsd",
                "title_id": tid_hex,
                "product_code": product_code,
                "is_encrypted": is_encrypted,
                "is_zerokey": is_zerokey,
            },
        )

    if len(head) >= 0x190 and head[0x100:0x104] == b"NCCH":
        tid_int = int.from_bytes(head[0x108:0x110], "little")
        tid_hex = f"{tid_int:016x}"
        product_code = _clean_serial_field(head[0x150:0x160])
        flags5 = head[0x18D]
        flags7 = head[0x18F]
        is_executable = bool(flags5 & 0x02)
        is_encrypted = not bool(flags7 & 0x04)
        is_zerokey = bool(is_encrypted and (flags7 & 0x01) and (tid_int & (0x10 << 32)) == 0)
        ncch_kind = "cxi" if is_executable else "cfa"
        return BinaryHeaderMatch(
            system_id="3ds",
            reason=f"Nintendo 3DS standalone NCCH ({ncch_kind.upper()}, TitleID `{tid_hex}`)",
            product_serial=product_code or tid_hex,
            extra_flags={
                "format": ncch_kind,
                "title_id": tid_hex,
                "product_code": product_code,
                "is_encrypted": is_encrypted,
                "is_zerokey": is_zerokey,
            },
        )

    # Valid CIA header (fast pre-filter on header_size / tmd_size before full TMD inspection)
    if file_path is not None and len(head) >= 0x20:
        header_size = int.from_bytes(head[0x00:0x04], "little")
        tmd_size = int.from_bytes(head[0x10:0x14], "little")
        if 0x20 <= header_size <= 0x10000 and tmd_size >= 0x1E0:
            cia_info = inspect_cia_header(file_path)
            if cia_info is not None:
                return BinaryHeaderMatch(
                    system_id="3ds",
                    reason=cia_info.detail,
                    product_serial=cia_info.title_id,
                    extra_flags={
                        "format": "cia",
                        "title_id": cia_info.title_id,
                        "cia_category": cia_info.category,
                        "is_installable_cia": True,
                        "is_convertible_game": cia_info.is_convertible_game,
                    },
                )

    return None


def sniff_gb_gbc(head: bytes) -> BinaryHeaderMatch | None:
    """
    Identify Game Boy (`gb`) and Game Boy Color (`gbc`) ROMs via the 48-byte Nintendo boot logo
    at `0x104..0x134`, 8-bit header complement checksum at `0x14D`, and CGB flag at `0x143`.
    """
    if len(head) < 0x150:
        return None
    if head[0x104:0x134] != GB_NINTENDO_LOGO_BYTES:
        return None

    chk = 0
    for b in head[0x134:0x14D]:
        chk = (chk - b - 1) & 0xFF
    if head[0x14D] != chk:
        return None

    cgb_flag = head[0x143]
    is_gbc = cgb_flag in (0x80, 0xC0)
    sys_id = "gbc" if is_gbc else "gb"
    title_raw = head[0x134:0x143] if is_gbc else head[0x134:0x144]
    title = _clean_ascii_field(title_raw)
    label = (
        "Game Boy Color (CGB-only)"
        if cgb_flag == 0xC0
        else ("Game Boy Color (CGB-enhanced)" if cgb_flag == 0x80 else "Game Boy")
    )
    return BinaryHeaderMatch(
        system_id=sys_id,
        reason=f"{label} Nintendo logo + valid header checksum (`0x{chk:02X}`, CGB=`0x{cgb_flag:02X}`)",
        internal_title=title,
        extra_flags={"cgb_flag": cgb_flag},
    )


def deinterleave_smd_block(block: bytes) -> bytes:
    """Deinterleave a single 16 KiB (`0x4000`) Super Magic Drive `.smd` block into linear `.md` order."""
    if len(block) != 16384:
        raise ValueError(f"Expected 16384-byte SMD block, got {len(block)}")
    out = bytearray(16384)
    out[0::2] = block[8192:]
    out[1::2] = block[:8192]
    return bytes(out)


def is_smd_interleaved_header(head: bytes, file_size: int) -> bool:
    """Return True if `head` + `file_size` match a 512-byte Super Magic Drive `.smd` header."""
    if file_size < 512 + 16384 or (file_size - 512) % 16384 != 0:
        return False
    if len(head) < 16:
        return False
    return head[8] == 0xAA and head[9] == 0xBB and head[10] in (0x06, 0x07)


def _extract_sega_md_title_serial(linear_hdr: bytes) -> tuple[str | None, str | None]:
    """Extract overseas/domestic title and product serial from a linear Genesis/32X header."""
    title = None
    serial = None
    if len(linear_hdr) >= 0x180:
        title = (
            _clean_ascii_field(linear_hdr[0x150:0x180], allow_sjis=True)
            or _clean_ascii_field(linear_hdr[0x120:0x150], allow_sjis=True)
        )
    if len(linear_hdr) >= 0x18E:
        raw_ser = _clean_ascii_field(linear_hdr[0x180:0x18E])
        if raw_ser:
            # Normalize e.g. `GM 00001009-00` -> `GM-00001009-00`
            compact = re.sub(r"\s+", "-", raw_ser.strip().upper())
            if _PRINTABLE_SERIAL_RE.fullmatch(compact):
                serial = compact
    return title, serial


def sniff_genesis_or_32x(
    fh: BinaryIO,
    head: bytes,
    file_size: int,
    *,
    ext: str = "",
) -> BinaryHeaderMatch | None:
    """
    Identify Sega Genesis / Mega Drive (`genesis`, linear `.md`/`.gen` or interleaved `.smd`)
    and Sega 32X (`sega32x`, `SEGA 32X` at `0x100` or `MARS CHECK MODE` at `0x3C0`).

    Carefully excludes Sega CD optical disc images (`.iso`, CD sync headers, `SEGADISCSYSTEM`,
    `SEGABOOTDISC`, `SEGADATADISC`, and images containing an ISO9660 PVD).
    """
    if ext == ".iso" or file_size > 32 * 1024 * 1024 + 512:
        return None
    if len(head) >= 12 and head[:12] == _CD_SYNC_MAGIC:
        return None
    cd_prefixes = (
        b"SEGADISCSYSTEM",
        b"SEGABOOTDISC",
        b"SEGADATADISC",
        b"SEGA SEGASATURN",
        b"SEGA SEGAKATANA",
    )
    if head[:16].startswith(cd_prefixes) or head[0x10:0x20].startswith(cd_prefixes):
        return None

    # Exclude raw/cooked CD images with an ISO9660 PVD at Sector 16
    if file_size >= 0x9400:
        for pvd_off in (0x8000, 0x9310, 0x9318):
            try:
                fh.seek(pvd_off)
                if fh.read(6) == b"\x01CD001":
                    return None
            except OSError:
                break

    # 1. Sega 32X (`SEGA 32X` at 0x100 or `MARS CHECK MODE` at 0x3C0)
    has_32x_100 = len(head) >= 0x110 and b"SEGA 32X" in head[0x100:0x110]
    has_mars_3c0 = len(head) >= 0x3D0 and b"MARS CHECK MODE" in head[0x3C0:0x3D4]
    if has_32x_100 or has_mars_3c0:
        title, serial = _extract_sega_md_title_serial(head)
        marker = "`SEGA 32X` + `MARS CHECK MODE`" if (has_32x_100 and has_mars_3c0) else (
            "`SEGA 32X` at `0x100`" if has_32x_100 else "`MARS CHECK MODE` at `0x3C0`"
        )
        return BinaryHeaderMatch(
            system_id="sega32x",
            reason=f"Sega 32X cartridge header ({marker})",
            internal_title=title,
            product_serial=serial,
            extra_flags={"format": "32x"},
        )

    # 2. Linear Sega Genesis / Mega Drive (`SEGA MEGA DRIVE` / `SEGA GENESIS` at 0x100)
    if len(head) >= 0x110:
        hdr_sig = head[0x100:0x110]
        if (
            hdr_sig.startswith((b"SEGA MEGA DRIVE", b"SEGA GENESIS", b"SEGA EVERDRIVE", b"SEGA SSF", b"SEGA MEGAWIFI"))
            or (
                hdr_sig.startswith(b"SEGA ")
                and not hdr_sig.startswith((b"SEGA 32X", b"SEGA PICO", b"SEGA SEGASATURN", b"SEGA SEGAKATANA"))
                and file_size >= 0x200
            )
        ):
            title, serial = _extract_sega_md_title_serial(head)
            sig_label = _clean_ascii_field(hdr_sig) or "SEGA"
            return BinaryHeaderMatch(
                system_id="genesis",
                reason=f"Sega Genesis / Mega Drive header (`{sig_label}` at `0x100`)",
                internal_title=title,
                product_serial=serial,
                extra_flags={"format": "md", "is_smd_interleaved": False},
            )

    # 3. Super Magic Drive interleaved `.smd` (`0xAA 0xBB` at 0x08 + 512B header + 16 KiB blocks)
    if is_smd_interleaved_header(head, file_size):
        title: str | None = None
        serial: str | None = None
        is_32x_smd = False
        try:
            fh.seek(512)
            blk0 = fh.read(16384)
            if len(blk0) == 16384:
                linear0 = deinterleave_smd_block(blk0)
                title, serial = _extract_sega_md_title_serial(linear0)
                if b"SEGA 32X" in linear0[0x100:0x110] or b"MARS CHECK MODE" in linear0[0x3C0:0x3D4]:
                    is_32x_smd = True
        except OSError:
            pass
        sys_id = "sega32x" if is_32x_smd else "genesis"
        return BinaryHeaderMatch(
            system_id=sys_id,
            reason="Sega Super Magic Drive interleaved `.smd` header (`0xAA 0xBB` at `0x08`)",
            internal_title=title,
            product_serial=serial,
            extra_flags={"format": "smd", "is_smd_interleaved": True},
        )

    return None


def sniff_sms_or_gg(
    fh: BinaryIO,
    file_size: int,
    *,
    ext: str = "",
) -> BinaryHeaderMatch | None:
    """
    Identify Sega Master System (`sms`) and Game Gear (`gamegear`) ROMs via `"TMR SEGA"` at
    `0x7FF0`, `0x3FF0`, or `0x1FF0` (+ optional 512-byte copier header) and region nibble at `+0x0F`.
    """
    if file_size < 0x2000 or file_size > 4 * 1024 * 1024 + 512:
        return None

    copier_off = 0x200 if (file_size % 1024 == 512) else 0
    for base_off in (0x7FF0, 0x3FF0, 0x1FF0):
        abs_off = base_off + copier_off
        if abs_off + 16 > file_size:
            continue
        try:
            fh.seek(abs_off)
            blk = fh.read(16)
        except OSError:
            continue
        if len(blk) < 16 or blk[:8] != b"TMR SEGA":
            continue

        region = (blk[0x0F] >> 4) & 0x0F
        if region in (5, 6, 7):
            sys_id = "gamegear"
            sys_label = "Sega Game Gear"
        elif region in (3, 4):
            sys_id = "sms"
            sys_label = "Sega Master System"
        elif ext == ".gg":
            sys_id = "gamegear"
            sys_label = "Sega Game Gear"
        else:
            sys_id = "sms"
            sys_label = "Sega Master System"

        return BinaryHeaderMatch(
            system_id=sys_id,
            reason=f"{sys_label} header (`TMR SEGA` at `0x{abs_off:X}`, region nibble `{region}`)",
            extra_flags={"region_nibble": region, "has_copier_header": bool(copier_off)},
        )

    return None


def sniff_ngp_ngpc(head: bytes, *, ext: str = "") -> BinaryHeaderMatch | None:
    """
    Identify SNK Neo Geo Pocket (`ngp`) and Neo Geo Pocket Color (`ngpc`) ROMs via
    `"COPYRIGHT BY SNK"` / `" LICENSED BY SNK"` at `0x00` and color mode byte at `0x23`
    (`0x00` = NGP monochrome, `0x10` = NGPC color). Disambiguates `.ngc` from GameCube!
    """
    if len(head) < 0x30:
        return None
    if head[:16] not in (b"COPYRIGHT BY SNK", b" LICENSED BY SNK"):
        return None

    mode_byte = head[0x23]
    if mode_byte == 0x10:
        sys_id = "ngpc"
        label = "Neo Geo Pocket Color"
    elif mode_byte == 0x00:
        sys_id = "ngp"
        label = "Neo Geo Pocket"
    else:
        sys_id = "ngpc" if ext == ".ngc" else "ngp"
        label = "Neo Geo Pocket Color" if sys_id == "ngpc" else "Neo Geo Pocket"

    title = _clean_ascii_field(head[0x24:0x30])
    return BinaryHeaderMatch(
        system_id=sys_id,
        reason=f"{label} SNK header (`0x23 = 0x{mode_byte:02X}`)",
        internal_title=title,
        extra_flags={"color_mode": mode_byte},
    )


def sniff_atari7800(head: bytes) -> BinaryHeaderMatch | None:
    """Identify Atari 7800 `.a78` ROMs via `"ATARI7800"` magic at `0x01..0x0A`."""
    if len(head) < 0x80 or head[1:10] != b"ATARI7800":
        return None
    title = _clean_ascii_field(head[0x11:0x31])
    return BinaryHeaderMatch(
        system_id="atari7800",
        reason=f"Atari 7800 `.a78` header (`ATARI7800` at `0x01`, ver {head[0]})",
        internal_title=title,
        extra_flags={"header_version": head[0]},
    )


def sniff_lynx(head: bytes) -> BinaryHeaderMatch | None:
    """Identify Atari Lynx `.lnx` ROMs via `"LYNX"` magic at `0x00..0x04` (64-byte header)."""
    if len(head) < 64 or head[:4] != b"LYNX":
        return None
    ver = int.from_bytes(head[8:10], "little")
    if ver not in (1, 2):
        return None
    title = _clean_ascii_field(head[10:42])
    return BinaryHeaderMatch(
        system_id="lynx",
        reason=f"Atari Lynx `.lnx` header (`LYNX`, ver {ver})",
        internal_title=title,
        extra_flags={"header_version": ver},
    )


def sniff_jaguar(head: bytes, file_size: int) -> BinaryHeaderMatch | None:
    """
    Identify Atari Jaguar ROMs via Alpine/JagServer `"JAGR"` header at `0x00` or
    standard Jaguar cartridge boot header at `0x0400` (ROM width + 68k entry in `0x00800000..0x00DFFFFF`).
    """
    if file_size > 16 * 1024 * 1024:
        return None
    if len(head) >= 16 and head[:4] == b"JAGR":
        return BinaryHeaderMatch(
            system_id="jaguar",
            reason="Atari Jaguar `.jag` binary header (`JAGR`)",
            extra_flags={"format": "jag"},
        )
    if len(head) >= 0x40C and file_size >= 0x2000:
        width_field = head[0x400:0x404]
        start_addr = int.from_bytes(head[0x404:0x408], "big")
        boot_flags = int.from_bytes(head[0x408:0x40C], "big")
        if (
            width_field in (b"\x04\x04\x04\x04", b"\x02\x02\x02\x02", b"\x00\x00\x00\x04", b"\x04\x04\x04\x00")
            and 0x00800000 <= start_addr < 0x00E00000
            and boot_flags < 0x00100000
        ):
            return BinaryHeaderMatch(
                system_id="jaguar",
                reason=f"Atari Jaguar cartridge boot header at `0x0400` (entry `0x{start_addr:08X}`)",
                extra_flags={"format": "j64", "entry_addr": start_addr},
            )
    return None


def sniff_vectrex(head: bytes) -> BinaryHeaderMatch | None:
    """Identify GCE / MB Vectrex ROMs via `"g GCE "` magic at `0x00..0x06`."""
    if len(head) < 16 or head[:6] != b"g GCE ":
        return None
    year = _clean_ascii_field(head[6:10])
    return BinaryHeaderMatch(
        system_id="vectrex",
        reason=f"Vectrex binary header (`g GCE ` at `0x00`{f', {year}' if year else ''})",
        extra_flags={"copyright_year": year} if year else {},
    )


def sniff_virtualboy(
    fh: BinaryIO,
    file_size: int,
    *,
    ext: str = "",
) -> BinaryHeaderMatch | None:
    """
    Identify Nintendo Virtual Boy ROMs via the 32-byte footer info block at `EOF - 0x220..EOF - 0x200`
    (20B title, 5B zero reserved, 2B maker code, 4B game code) and V810 reset vector at `EOF - 0x10`.
    """
    if file_size < 0x400 or file_size > 16 * 1024 * 1024:
        return None
    is_pow2 = (file_size & (file_size - 1)) == 0
    if not is_pow2 and not (ext in (".vb", ".vboy") and file_size % 0x400 == 0):
        return None

    try:
        fh.seek(file_size - 0x220)
        tail = fh.read(0x220)
    except OSError:
        return None
    if len(tail) < 0x220:
        return None

    info = tail[:0x20]
    reset_vec = tail[0x210:0x220]
    # Bytes 20..25 are reserved NULs in all licensed & standard Virtual Boy headers
    if info[20:25] != b"\x00\x00\x00\x00\x00":
        return None
    maker_raw = info[25:27]
    code_raw = info[27:31]
    if not all((0x30 <= b <= 0x39 or 0x41 <= b <= 0x5A) for b in maker_raw):
        return None
    if not all((0x30 <= b <= 0x39 or 0x41 <= b <= 0x5A) for b in code_raw):
        return None
    # Non-`.vb` files require a retail `'V'`-prefixed game code to eliminate false positives
    if ext not in (".vb", ".vboy") and code_raw[0:1] != b"V":
        return None

    # Validate printable title and active V810 reset vector at `EOF - 0x10`
    title_raw = info[:20]
    if any(b < 0x20 and b != 0x00 for b in title_raw):
        return None
    title = _clean_ascii_field(title_raw, allow_sjis=True)
    if not title or len(title) < 2:
        return None

    rv_word = int.from_bytes(reset_vec[:2], "little")
    if rv_word in (0x0000, 0xFFFF):
        return None

    serial = code_raw.decode("ascii")
    return BinaryHeaderMatch(
        system_id="virtualboy",
        reason=f"Virtual Boy footer header at `EOF-0x220` (`{serial}`, reset `0x{rv_word:04X}`)",
        internal_title=title,
        product_serial=serial,
        extra_flags={"maker_code": maker_raw.decode("ascii"), "rom_version": info[31]},
    )


def sniff_wonderswan(
    fh: BinaryIO,
    file_size: int,
    *,
    ext: str = "",
) -> BinaryHeaderMatch | None:
    """
    Identify Bandai WonderSwan (`wonderswan`) and WonderSwan Color (`wonderswancolor`) ROMs via
    the 16-byte footer at `EOF - 16` (`0xEA` far jump at `EOF - 16`, color flag at `EOF - 9`,
    ROM size code at `EOF - 6`, and 16-bit ROM byte-sum checksum at `EOF - 2`).
    """
    if file_size < 0x10000 or file_size > 16 * 1024 * 1024 or (file_size % 0x10000) != 0:
        return None

    try:
        fh.seek(file_size - 16)
        footer = fh.read(16)
    except OSError:
        return None
    if len(footer) != 16:
        return None

    if footer[0] != 0xEA:
        return None
    color_flag = footer[7]   # EOF - 9: 0x00 = WS mono, 0x01 = WSC color
    rom_size_code = footer[10]  # EOF - 6: 0x01..0x09
    rtc_flag = footer[13]       # EOF - 3: 0x00 or 0x01
    if color_flag not in (0x00, 0x01):
        return None
    if not (0x01 <= rom_size_code <= 0x09):
        return None
    if rtc_flag not in (0x00, 0x01):
        return None

    expected_chk = int.from_bytes(footer[14:16], "little")
    checksum_verified = False
    try:
        fh.seek(0)
        total = 0
        rem = file_size - 2
        while rem > 0:
            chunk = fh.read(min(65536, rem))
            if not chunk:
                break
            total = (total + sum(chunk)) & 0xFFFF
            rem -= len(chunk)
        checksum_verified = (rem == 0 and total == expected_chk)
    except OSError:
        checksum_verified = False

    # Outside `.ws`/`.wsc`, require exact 16-bit checksum verification to guarantee zero false positives
    if not checksum_verified and ext not in (".ws", ".wsc"):
        return None

    sys_id = "wonderswancolor" if color_flag == 0x01 else "wonderswan"
    label = "WonderSwan Color" if color_flag == 0x01 else "WonderSwan"
    chk_note = f", checksum `0x{expected_chk:04X}` verified" if checksum_verified else ""
    return BinaryHeaderMatch(
        system_id=sys_id,
        reason=f"{label} footer (`0xEA` at `EOF-16`, color=`0x{color_flag:02X}`{chk_note})",
        extra_flags={"color_flag": color_flag, "checksum_verified": checksum_verified},
    )


def sniff_msx(
    head: bytes,
    file_size: int,
    *,
    ext: str = "",
) -> BinaryHeaderMatch | None:
    """
    Identify MSX cartridge ROMs via `"AB"` magic at `0x00`, active init/entry vector in
    `0x4000..0xBFFF`, 6 reserved zero bytes at `0x0A..0x10`, and 8 KiB ROM alignment.
    """
    if len(head) < 16 or head[:2] != b"AB":
        return None
    if file_size < 0x2000 or file_size > 4 * 1024 * 1024 or (file_size % 0x2000) != 0:
        return None
    if head[10:16] != b"\x00\x00\x00\x00\x00\x00":
        return None

    addrs = [
        int.from_bytes(head[2:4], "little"),
        int.from_bytes(head[4:6], "little"),
        int.from_bytes(head[6:8], "little"),
        int.from_bytes(head[8:10], "little"),
    ]
    non_zero = [a for a in addrs if a != 0]
    if not non_zero:
        return None
    if not any(0x4000 <= a <= 0xBFFF for a in non_zero):
        return None
    if any(a < 0x4000 for a in non_zero):
        return None

    return BinaryHeaderMatch(
        system_id="msx",
        reason=f"MSX cartridge header (`AB`, init `0x{addrs[0]:04X}`)",
        extra_flags={"init_addr": addrs[0]},
    )


def sniff_colecovision(
    head: bytes,
    file_size: int,
    *,
    ext: str = "",
) -> BinaryHeaderMatch | None:
    """
    Identify ColecoVision cartridge ROMs via `0xAA 0x55` / `0x55 0xAA` header at `0x00`
    and start vector at `0x0A..0x0C` in cartridge space (`>= 0x8000`).
    """
    if len(head) < 0x24 or head[:2] not in (b"\xaa\x55", b"\x55\xaa"):
        return None
    if file_size < 0x1000 or file_size > 512 * 1024:
        return None

    start_addr = int.from_bytes(head[0x0A:0x0C], "little")
    if start_addr < 0x8000:
        return None

    # For non-`.col` files, require either the standard `/`-delimited title block (for `AA 55`)
    # or 4 KiB cartridge alignment + Z80 RST/JP/RET vector byte at `0x1C`
    if ext != ".col":
        has_slash_title = (
            head[:2] == b"\xaa\x55"
            and len(head) >= 0x40
            and b"/" in head[0x24:0x60]
        )
        has_z80_align = (file_size % 0x1000 == 0) and (head[0x1C] in (0xC3, 0xC9, 0x00, 0xED, 0xF3))
        if not (has_slash_title or has_z80_align):
            return None

    title: str | None = None
    if head[:2] == b"\xaa\x55" and len(head) >= 0x40:
        raw_t = head[0x24:0x50].split(b"/", 1)[0]
        cand = _clean_ascii_field(raw_t)
        if cand and len(cand) >= 2:
            title = cand

    magic_hex = head[:2].hex().upper()
    return BinaryHeaderMatch(
        system_id="colecovision",
        reason=f"ColecoVision cartridge header (`0x{magic_hex}`, start `0x{start_addr:04X}`)",
        internal_title=title,
        extra_flags={"start_addr": start_addr},
    )


# ---------------------------------------------------------------------------
# 3. Compressed ISO (`CISO` / `ZISO`) Sector Reader & Sniffer
# ---------------------------------------------------------------------------


class CisoSectorReader:
    """
    Pure-Python random-access ISO9660 sector reader for PSP/PS2 `CISO` (`.cso`/`.ciso`, raw deflate)
    and `ZISO` (`.zso`, raw LZ4 block) containers.

    Duck-types `SectorReader` (`read_sector`, `read_logical_bytes`, `read_raw`, `has_iso9660_pvd`,
    `pvd_lba`, `sector_size`, `data_offset`, `logical_file_size`) so ISO9660 inspection works
    identically on compressed `.cso`/`.zso` files and raw `.iso` files.
    """

    def __init__(self, fh: BinaryIO) -> None:
        self.fh = fh
        self.fh.seek(0, 2)
        self.actual_file_size = self.fh.tell()

        self.fh.seek(0)
        hdr = self.fh.read(0x18)
        if len(hdr) < 0x18:
            raise ValueError("File shorter than 24-byte CISO/ZISO header")

        magic, header_size, total_bytes, block_size, version, index_shift = struct.unpack(
            "<4sIQIBB", hdr[:0x16]
        )
        if magic not in (b"CISO", b"ZISO"):
            raise ValueError(f"Unsupported magic {magic!r}")
        # Reject Dolphin 0x8000-header CISO (whose u32 at 0x04 is block_size >= 0x8000
        # and whose bytes at 0x10..0x14 are 0/1 block-map entries, not 2048).
        if header_size not in (0, 0x18):
            raise ValueError(f"Unexpected CISO/ZISO header_size 0x{header_size:X}")
        if block_size not in _VALID_CISO_BLOCK_SIZES:
            raise ValueError(f"Unsupported CISO/ZISO block_size {block_size}")
        if total_bytes <= 0:
            raise ValueError("CISO/ZISO total_bytes must be positive")

        total_blocks = (total_bytes + block_size - 1) // block_size
        if total_blocks <= 0 or total_blocks > 10_000_000:
            raise ValueError(f"Implausible CISO/ZISO total_blocks {total_blocks}")

        self.magic: bytes = magic
        self.index_offset: int = header_size if header_size >= 0x18 else 0x18
        self.logical_file_size: int = total_bytes
        self.block_size: int = block_size
        self.version: int = version
        self.index_shift: int = index_shift
        self.total_blocks: int = total_blocks
        self.sector_size: int = 2048
        self.data_offset: int = 0
        self._block_cache: dict[int, bytes] = {}

        self.has_iso9660_pvd, self.pvd_lba = self._detect_pvd()

    def _read_block(self, block_idx: int) -> bytes:
        if block_idx < 0 or block_idx >= self.total_blocks:
            return b""
        cached = self._block_cache.get(block_idx)
        if cached is not None:
            return cached

        idx_pos = self.index_offset + block_idx * 4
        if idx_pos + 8 > self.actual_file_size:
            return b""
        self.fh.seek(idx_pos)
        idx_raw = self.fh.read(8)
        if len(idx_raw) < 8:
            return b""

        entry0, entry1 = struct.unpack("<II", idx_raw)
        top_bit = bool(entry0 & 0x80000000)
        start_pos = (entry0 & 0x7FFFFFFF) << self.index_shift
        end_pos = (entry1 & 0x7FFFFFFF) << self.index_shift

        if end_pos < start_pos or start_pos >= self.actual_file_size:
            return b""
        # Allow reading up to EOF when a file is slightly padded or aligned
        read_len = min(end_pos - start_pos, self.actual_file_size - start_pos)
        if read_len <= 0:
            return b""

        self.fh.seek(start_pos)
        raw_block = self.fh.read(read_len)
        if not raw_block:
            return b""

        try:
            if self.magic == b"ZISO":
                if top_bit:
                    data = raw_block[: self.block_size]
                else:
                    data = lz4_decompress_block(raw_block, max_output=self.block_size)
            elif self.version == 2:
                # CSO v2: top_bit=1 -> LZ4; top_bit=0 & len >= block_size -> raw; else raw deflate
                if top_bit:
                    data = lz4_decompress_block(raw_block, max_output=self.block_size)
                elif len(raw_block) >= self.block_size:
                    data = raw_block[: self.block_size]
                else:
                    data = zlib.decompress(raw_block, -15)
            else:
                # Standard CSO v1: top_bit=1 -> uncompressed; top_bit=0 -> raw deflate (-15)
                if top_bit:
                    data = raw_block[: self.block_size]
                else:
                    data = zlib.decompress(raw_block, -15)
        except (zlib.error, ValueError):
            return b""

        if len(self._block_cache) >= 64:
            self._block_cache.clear()
        self._block_cache[block_idx] = data
        return data

    def read_sector(self, lba: int) -> bytes:
        """Read a logical 2048-byte ISO9660 sector by LBA."""
        if lba < 0:
            return b""
        sectors_per_block = self.block_size // 2048
        block_idx = lba // sectors_per_block
        sub_idx = lba % sectors_per_block
        block = self._read_block(block_idx)
        if not block:
            return b""
        start = sub_idx * 2048
        return block[start : start + 2048]

    def read_logical_bytes(self, start_lba: int, byte_length: int) -> bytes:
        """Read `byte_length` contiguous logical bytes starting at `start_lba`."""
        chunks: list[bytes] = []
        remaining = byte_length
        lba = start_lba
        while remaining > 0:
            sec = self.read_sector(lba)
            if not sec:
                break
            take = min(len(sec), remaining)
            chunks.append(sec[:take])
            remaining -= take
            lba += 1
        return b"".join(chunks)

    def read_raw(self, offset: int, length: int) -> bytes:
        """Read `length` uncompressed bytes starting at logical byte `offset`."""
        if offset < 0 or length <= 0:
            return b""
        start_lba = offset // 2048
        in_sec_off = offset % 2048
        raw = self.read_logical_bytes(start_lba, in_sec_off + length)
        return raw[in_sec_off : in_sec_off + length]

    def _detect_pvd(self) -> tuple[bool, int]:
        for lba in range(16, 32):
            sec = self.read_sector(lba)
            if len(sec) >= 6 and sec[:6] == b"\x01CD001":
                return True, lba
        return False, 16

    def unpack_to_stream(self, dst_fh: BinaryIO) -> int:
        """Stream all decompressed logical ISO blocks sequentially into `dst_fh`, returning bytes written."""
        written = 0
        remaining = self.logical_file_size
        zero_block = b"\x00" * self.block_size
        for block_idx in range(self.total_blocks):
            if remaining <= 0:
                break
            block = self._read_block(block_idx)
            # Evict immediately so multi-GB sequential unpacks keep O(1) memory
            self._block_cache.pop(block_idx, None)
            if not block:
                block = zero_block
            elif len(block) < self.block_size:
                block = block + (b"\x00" * (self.block_size - len(block)))
            take = min(len(block), remaining)
            dst_fh.write(block[:take])
            written += take
            remaining -= take
        return written


def _parse_iso9660_dir_records(dir_bytes: bytes) -> dict[str, tuple[int, int, int]]:
    """Parse ISO9660 directory records into `{UPPER_NAME: (extent_lba, data_length, file_flags)}`."""
    entries: dict[str, tuple[int, int, int]] = {}
    pos = 0
    total = len(dir_bytes)
    while pos < total:
        rec_len = dir_bytes[pos]
        if rec_len == 0:
            next_sector = ((pos // 2048) + 1) * 2048
            if next_sector <= pos:
                break
            pos = next_sector
            continue
        if pos + rec_len > total or rec_len < 34:
            break
        rec = dir_bytes[pos : pos + rec_len]
        extent_lba = int.from_bytes(rec[2:6], "little")
        data_len = int.from_bytes(rec[10:14], "little")
        flags = rec[25]
        name_len = rec[32]
        raw_name = rec[33 : 33 + name_len]
        if raw_name not in (b"\x00", b"\x01"):
            name = raw_name.decode("latin-1", errors="ignore").split(";", 1)[0].strip().upper()
            if name:
                entries[name] = (extent_lba, data_len, flags)
        pos += rec_len
    return entries


def read_iso9660_file(
    reader: _SectorReadable,
    path_parts: tuple[str, ...],
    *,
    max_bytes: int = 131072,
) -> bytes | None:
    """Walk ISO9660 directories on `reader` and read the requested file path (e.g. `('PSP_GAME', 'PARAM.SFO')`)."""
    if not reader.has_iso9660_pvd or not path_parts:
        return None
    pvd = reader.read_sector(reader.pvd_lba)
    if len(pvd) < 190 or pvd[:6] != b"\x01CD001":
        return None

    root_rec = pvd[156:190]
    cur_lba = int.from_bytes(root_rec[2:6], "little")
    cur_len = min(int.from_bytes(root_rec[10:14], "little"), 262144)

    for idx, part in enumerate(path_parts):
        dir_bytes = reader.read_logical_bytes(cur_lba, cur_len)
        entries = _parse_iso9660_dir_records(dir_bytes)
        entry = entries.get(part.upper())
        if entry is None:
            return None
        extent_lba, data_len, flags = entry
        is_last = idx == len(path_parts) - 1
        if is_last:
            return reader.read_logical_bytes(extent_lba, min(data_len, max_bytes))
        if not (flags & 0x02):
            return None
        cur_lba = extent_lba
        cur_len = min(data_len, 262144)

    return None


def sniff_ciso_or_ziso(fh: BinaryIO, head: bytes) -> BinaryHeaderMatch | None:
    """
    Inspect PSP/PS2 `CISO` (`.cso`/`.ciso`) and `ZISO` (`.zso`) compressed ISO containers by
    inflating ISO9660 Sector 16 + root directory / `SYSTEM.CNF` / `PSP_GAME/PARAM.SFO`.
    """
    if len(head) < 0x18 or head[:4] not in (b"CISO", b"ZISO"):
        return None
    try:
        reader = CisoSectorReader(fh)
    except (ValueError, OSError):
        return None

    fmt_name = reader.magic.decode("ascii")
    if not reader.has_iso9660_pvd:
        return None

    pvd = reader.read_sector(reader.pvd_lba)
    if len(pvd) < 2048 or pvd[:6] != b"\x01CD001":
        return None

    sys_ident = pvd[8:40].decode("latin-1", errors="ignore").strip().upper()
    root_rec = pvd[156:190]
    root_lba = int.from_bytes(root_rec[2:6], "little")
    root_len = min(int.from_bytes(root_rec[10:14], "little"), 262144)
    root_entries = _parse_iso9660_dir_records(reader.read_logical_bytes(root_lba, root_len))

    # 1. PSP (`PSP GAME` system identifier or `PSP_GAME` directory / `UMD_DATA.BIN`)
    if "PSP GAME" in sys_ident or "PSP_GAME" in root_entries or "UMD_DATA.BIN" in root_entries:
        sfo_bytes = read_iso9660_file(reader, ("PSP_GAME", "PARAM.SFO"))
        meta = parse_psp_sfo_metadata(sfo_bytes) if sfo_bytes else OpticalMetadata()
        return BinaryHeaderMatch(
            system_id="psp",
            reason=f"{fmt_name} Sector {reader.pvd_lba} ISO9660 inspection -> PSP (`PSP_GAME`)",
            internal_title=meta.internal_title,
            product_serial=meta.product_serial,
            disc_number=meta.disc_number,
            disc_total=meta.disc_total,
            extra_flags={"format": fmt_name.lower(), "disc_media_type": "dvd"},
        )

    # 2. PS2 / PS1 via `SYSTEM.CNF`
    if "SYSTEM.CNF" in root_entries:
        cnf_lba, cnf_len, _ = root_entries["SYSTEM.CNF"]
        cnf_bytes = reader.read_logical_bytes(cnf_lba, min(cnf_len, 16384))
        meta = parse_system_cnf_metadata(cnf_bytes)
        if _BOOT2_VALUE_RE.search(cnf_bytes):
            has_udf = False
            for lba in range(16, 25):
                sec = reader.read_sector(lba)
                if len(sec) >= 6 and sec[1:6] in (b"NSR02", b"NSR03", b"BEA01"):
                    has_udf = True
                    break
            media = "dvd" if (has_udf or reader.logical_file_size >= 750 * 1024 * 1024) else "cd"
            return BinaryHeaderMatch(
                system_id="ps2",
                reason=f"{fmt_name} Sector {reader.pvd_lba} ISO9660 `SYSTEM.CNF` (`BOOT2` -> ps2)",
                internal_title=meta.internal_title,
                product_serial=meta.product_serial,
                extra_flags={"format": fmt_name.lower(), "disc_media_type": media},
            )
        if _BOOT1_VALUE_RE.search(cnf_bytes):
            return BinaryHeaderMatch(
                system_id="psx",
                reason=f"{fmt_name} Sector {reader.pvd_lba} ISO9660 `SYSTEM.CNF` (`BOOT` -> psx)",
                internal_title=meta.internal_title,
                product_serial=meta.product_serial,
                extra_flags={"format": fmt_name.lower(), "disc_media_type": "cd"},
            )

    # 3. Fallback on PlayStation PVD System Identifier
    if "PLAYSTATION" in sys_ident:
        is_ps2 = reader.logical_file_size >= 750 * 1024 * 1024
        return BinaryHeaderMatch(
            system_id="ps2" if is_ps2 else "psx",
            reason=f"{fmt_name} ISO9660 PVD `PLAYSTATION` ({'PS2 DVD' if is_ps2 else 'PS1 CD'})",
            extra_flags={"format": fmt_name.lower(), "disc_media_type": "dvd" if is_ps2 else "cd"},
        )

    return None


# ---------------------------------------------------------------------------
# 4. Optical Internal Metadata Parsers
# ---------------------------------------------------------------------------


def parse_sfo_bytes(data: bytes) -> dict[str, str | int]:
    """
    Parse a Sony `PARAM.SFO` (`\\x00PSF` v1.1) binary table into `{key: value}`.

    Supports UTF-8 special (`0x0004`), UTF-8 null-terminated (`0x0204`), and `uint32_le` (`0x0404`).
    """
    if len(data) < 20 or data[:4] != b"\x00PSF":
        return {}
    key_table_off = int.from_bytes(data[8:12], "little")
    data_table_off = int.from_bytes(data[12:16], "little")
    num_entries = int.from_bytes(data[16:20], "little")
    if num_entries <= 0 or num_entries > 512:
        return {}

    parsed: dict[str, str | int] = {}
    for i in range(num_entries):
        entry_off = 20 + i * 16
        if entry_off + 16 > len(data):
            break
        key_rel = int.from_bytes(data[entry_off : entry_off + 2], "little")
        param_fmt = int.from_bytes(data[entry_off + 2 : entry_off + 4], "little")
        param_len = int.from_bytes(data[entry_off + 4 : entry_off + 8], "little")
        data_rel = int.from_bytes(data[entry_off + 12 : entry_off + 16], "little")

        k_start = key_table_off + key_rel
        if k_start >= len(data):
            continue
        k_end = data.find(b"\x00", k_start)
        if k_end == -1:
            k_end = len(data)
        key = data[k_start:k_end].decode("utf-8", errors="ignore").strip()
        if not key:
            continue

        v_start = data_table_off + data_rel
        v_end = min(v_start + param_len, len(data))
        if v_start >= len(data) or v_end < v_start:
            continue
        raw_val = data[v_start:v_end]

        if param_fmt in (0x0004, 0x0204):
            val_str = raw_val.rstrip(b"\x00").decode("utf-8", errors="ignore").strip()
            parsed[key] = val_str
        elif param_fmt == 0x0404 and len(raw_val) >= 4:
            parsed[key] = int.from_bytes(raw_val[:4], "little")

    return parsed


def parse_gc_wii_metadata(dhead: bytes, *, is_multidisc: bool = False) -> OpticalMetadata:
    """
    Parse GameCube / Wii disc header metadata (`dhead[0x00..0x60]`):
      - `product_serial`: `dhead[0x00:0x06]` (e.g., `GALE01`, `RMGE01`)
      - `disc_number`: `dhead[0x06] + 1` when `dhead[0x06] > 0` or `is_multidisc` is True
      - `internal_title`: `dhead[0x20:0x60]`
    """
    if len(dhead) < 0x20:
        return OpticalMetadata()
    serial = _clean_serial_field(dhead[0x00:0x06])
    raw_disc = dhead[0x06]
    disc_number: int | None = (raw_disc + 1) if (raw_disc > 0 or is_multidisc) else None
    title = _clean_ascii_field(dhead[0x20:0x60], allow_sjis=True) if len(dhead) >= 0x60 else None
    return OpticalMetadata(
        internal_title=title,
        product_serial=serial,
        disc_number=disc_number,
    )


def parse_saturn_metadata(sec0: bytes) -> OpticalMetadata:
    """
    Parse Sega Saturn `IP.BIN` (Sector 0) metadata:
      - `product_serial`: `sec0[0x20:0x2A]`
      - `disc_number` / `disc_total`: `CD-x/y` at `sec0[0x38:0x40]`
      - `internal_title`: `sec0[0x60:0xD0]`
    """
    if len(sec0) < 0x60:
        return OpticalMetadata()
    serial = _clean_serial_field(sec0[0x20:0x2A])
    disc_num: int | None = None
    disc_tot: int | None = None
    dev_info = sec0[0x38:0x40].decode("ascii", errors="ignore")
    m = _SATURN_DISC_RE.search(dev_info)
    if m:
        disc_num = int(m.group(1))
        disc_tot = int(m.group(2))
    title = _clean_ascii_field(sec0[0x60:0xD0], allow_sjis=True) if len(sec0) >= 0x70 else None
    return OpticalMetadata(
        internal_title=title,
        product_serial=serial,
        disc_number=disc_num,
        disc_total=disc_tot,
    )


def parse_dreamcast_metadata(sec0: bytes) -> OpticalMetadata:
    """
    Parse Sega Dreamcast `IP.BIN` (Sector 0) metadata:
      - `disc_number` / `disc_total`: `GD-ROMx/y` in `sec0[0x20:0x38]` (covers both `0x25..0x30` hardware layout and `0x28..0x34`)
      - `product_serial`: `sec0[0x40:0x4A]`
      - `internal_title`: `sec0[0x80:0x100]`
    """
    if len(sec0) < 0x80:
        return OpticalMetadata()
    disc_num: int | None = None
    disc_tot: int | None = None
    dev_info = sec0[0x20:0x38].decode("ascii", errors="ignore")
    m = _DC_DISC_RE.search(dev_info)
    if m:
        disc_num = int(m.group(1))
        disc_tot = int(m.group(2))
    serial = _clean_serial_field(sec0[0x40:0x4A])
    title = _clean_ascii_field(sec0[0x80:0x100], allow_sjis=True) if len(sec0) >= 0x90 else None
    return OpticalMetadata(
        internal_title=title,
        product_serial=serial,
        disc_number=disc_num,
        disc_total=disc_tot,
    )


def parse_system_cnf_metadata(cnf_bytes: bytes) -> OpticalMetadata:
    """
    Extract normalized PlayStation product serial (e.g. `SLUS-00594`, `SLPM-65051`)
    from PS1/PS2 `SYSTEM.CNF` `BOOT` / `BOOT2` directives.
    """
    if not cnf_bytes:
        return OpticalMetadata()
    match = _BOOT2_VALUE_RE.search(cnf_bytes) or _BOOT1_VALUE_RE.search(cnf_bytes)
    if not match:
        return OpticalMetadata()
    boot_val = match.group(1).decode("latin-1", errors="ignore")
    serial_match = _PS_SERIAL_RE.search(boot_val)
    if not serial_match:
        return OpticalMetadata()
    prefix, part1, part2 = serial_match.groups()
    return OpticalMetadata(product_serial=f"{prefix.upper()}-{part1}{part2}")


def parse_psp_sfo_metadata(sfo_bytes: bytes) -> OpticalMetadata:
    """
    Extract `TITLE`, `DISC_ID`, `DISC_NUMBER`, and `DISC_TOTAL` from a PSP/PS1 `PARAM.SFO`.
    """
    fields = parse_sfo_bytes(sfo_bytes)
    if not fields:
        return OpticalMetadata()

    raw_title = str(fields.get("TITLE") or "").strip()
    title = re.sub(r"[\r\n\t]+", " ", raw_title)
    title = re.sub(r"\s{2,}", " ", title).strip() or None

    raw_serial = str(fields.get("DISC_ID") or fields.get("TITLE_ID") or "").strip().upper()
    serial = raw_serial if _PRINTABLE_SERIAL_RE.fullmatch(raw_serial) else None

    disc_num_val = fields.get("DISC_NUMBER")
    disc_tot_val = fields.get("DISC_TOTAL")
    disc_num = disc_num_val if isinstance(disc_num_val, int) and disc_num_val >= 1 else None
    disc_tot = disc_tot_val if isinstance(disc_tot_val, int) and disc_tot_val >= 1 else None

    return OpticalMetadata(
        internal_title=title,
        product_serial=serial,
        disc_number=disc_num,
        disc_total=disc_tot,
    )


def parse_pbp_metadata(source: bytes | BinaryIO) -> OpticalMetadata:
    """
    Extract embedded `PARAM.SFO` (`TITLE`, `DISC_ID`, `DISC_NUMBER`, `DISC_TOTAL`)
    from a Sony `.pbp` EBOOT (`u32_le(0x08)` points to `PARAM.SFO`).
    """
    if isinstance(source, (bytes, bytearray, memoryview)):
        buf = bytes(source)
        if len(buf) < 40 or buf[:4] != b"\x00PBP":
            return OpticalMetadata()
        sfo_off = int.from_bytes(buf[0x08:0x0C], "little")
        icon0_off = int.from_bytes(buf[0x0C:0x10], "little")
        if sfo_off < 40 or sfo_off >= len(buf):
            return OpticalMetadata()
        sfo_end = icon0_off if icon0_off > sfo_off else min(len(buf), sfo_off + 65536)
        sfo_bytes = buf[sfo_off : min(len(buf), sfo_end)]
        return parse_psp_sfo_metadata(sfo_bytes)

    try:
        source.seek(0)
        hdr = source.read(40)
        if len(hdr) < 40 or hdr[:4] != b"\x00PBP":
            return OpticalMetadata()
        sfo_off = int.from_bytes(hdr[0x08:0x0C], "little")
        icon0_off = int.from_bytes(hdr[0x0C:0x10], "little")
        if sfo_off < 40:
            return OpticalMetadata()
        sfo_len = (icon0_off - sfo_off) if icon0_off > sfo_off else 65536
        sfo_len = min(max(sfo_len, 0), 262144)
        if sfo_len < 20:
            return OpticalMetadata()
        source.seek(sfo_off)
        sfo_bytes = source.read(sfo_len)
    except OSError:
        return OpticalMetadata()
    return parse_psp_sfo_metadata(sfo_bytes)


# ---------------------------------------------------------------------------
# 5. Unified Tier-1 Dispatcher
# ---------------------------------------------------------------------------


def sniff_binary_header(
    file_path: Path,
    *,
    ext: str | None = None,
) -> BinaryHeaderMatch | CorruptDownload | None:
    """
    Run deterministic Tier-1 binary verification on `file_path` independent of its filename extension.

    Returns:
      - `CorruptDownload` when the file is an HTML/XML/JSON error response or non-ROM DOOM WAD.
      - `BinaryHeaderMatch` when a deterministic console signature or checksum matches.
      - `None` when no cartridge/package/CISO signature applies (caller continues to optical/lower tiers).
    """
    actual_ext = ext if ext is not None else file_path.suffix.lower()
    try:
        file_size = file_path.stat().st_size
    except OSError:
        return None
    if file_size <= 0:
        return None

    try:
        with file_path.open("rb") as fh:
            head = fh.read(0x420)
            if not head:
                return None

            # 1. Immediately reject HTML / XML / JSON error pages
            corrupt = sniff_corrupt_or_html(head, ext=actual_ext)
            if corrupt is not None:
                return corrupt

            # 2. Reject DOOM IWAD/PWAD archives so they never fall back to Wii `.wad`
            if len(head) >= 4 and head[:4] in _DOOM_WAD_MAGICS:
                wad_kind = head[:4].decode("ascii")
                return CorruptDownload(
                    reason=f"File is a DOOM `{wad_kind}` data archive, not a Nintendo Wii WAD",
                    detected_kind="doom_wad",
                )

            # 3. Deterministic magic & checksum sniffers
            for result in (
                sniff_nes_or_fds(head),
                sniff_n64(head),
                sniff_gba(head),
                sniff_nds(head),
                sniff_gb_gbc(head),
                sniff_wii_wad(head),
                sniff_wiiu_single_file(fh, head, file_size),
                sniff_3ds(fh, head, file_path=file_path),
                sniff_ciso_or_ziso(fh, head),
                sniff_ngp_ngpc(head, ext=actual_ext),
                sniff_atari7800(head),
                sniff_lynx(head),
                sniff_vectrex(head),
                sniff_genesis_or_32x(fh, head, file_size, ext=actual_ext),
                sniff_sms_or_gg(fh, file_size, ext=actual_ext),
                sniff_jaguar(head, file_size),
            ):
                if result is not None:
                    return result

            # 4. Footer-based & scored cartridge sniffers (run after explicit magic checks)
            for result in (
                sniff_virtualboy(fh, file_size, ext=actual_ext),
                sniff_wonderswan(fh, file_size, ext=actual_ext),
                sniff_snes(fh, file_size),
                sniff_msx(head, file_size, ext=actual_ext),
                sniff_colecovision(head, file_size, ext=actual_ext),
            ):
                if result is not None:
                    return result
    except OSError:
        return None

    return None
