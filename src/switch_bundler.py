"""Nintendo Switch TitleID family math, cross-archive sibling bundling, and NAS donor lookup."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum
import functools
import io
import os
from pathlib import Path
import re
import tempfile
from typing import BinaryIO
import zipfile

from src.archive_handler import (
    ArchiveError,
    is_archive,
    is_secondary_multipart_volume,
    list_archive_entries,
    strip_archive_suffixes,
)
from src.constants import (
    is_ignored_metadata_file as _is_ignored_metadata_file,
    is_ignored_metadata_name as _is_ignored_metadata_name,
    NON_ROM_SIDECAR_EXTENSIONS as _SWITCH_IGNORED_SIDECARS,
    is_syncthing_temp,
)
from src.models import PipelineConfig
from src.nup_format import (
    NUP_KIND_ADDON,
    NUP_KIND_ADDON_UPDATE,
    NUP_KIND_BASE,
    NUP_KIND_UPDATE,
    NupError,
    inspect_main_npdm,
    inspect_nup_file,
    inspect_nup_stream,
    inspect_plaintext_nsp,
)
from src.runner import stream_stdout_slice

SWITCH_PACKAGE_EXTENSIONS: frozenset[str] = frozenset({".nsp", ".xci", ".nsz", ".xcz", ".nup"})

# Horizon OS 64-bit Application / Patch / AOC TitleID masks (shared by Switch 1 `01...` & Switch 2 `04...`)
SWITCH_FAMILY_MASK = 0xFFFFFFFFFFFFE000
SWITCH_OFFSET_MASK = 0x0000000000001FFF

_BRACKET_TID_RE = re.compile(r"\[\s*((?:01|04)[0-9A-Fa-f]{14})\s*\]")
_ANY_TID_RE = re.compile(r"(?<![0-9A-Fa-f])((?:01|04)[0-9A-Fa-f]{14})(?![0-9A-Fa-f])")
_TIK_FILENAME_RE = re.compile(r"^((?:01|04)[0-9A-Fa-f]{14})[0-9A-Fa-f]{16}\.tik$", re.IGNORECASE)
_HFS0_TIK_ANY_RE = re.compile(r"((?:01|04)[0-9A-Fa-f]{14})[0-9A-Fa-f]{16}\.tik\b", re.IGNORECASE)
_PFS0_XML_TID_RE = re.compile(rb"(?i)<Id>\s*(?:0x)?((?:01|04)[0-9A-Fa-f]{14})\s*</Id>")
_HEADER_KEY_RE = re.compile(r"^\s*header_key\s*=\s*([0-9A-Fa-f]{64})\s*(?:#.*)?$")
_VERSION_TAG_RE = re.compile(r"[\[\(]\s*v(\d+)\s*[\]\)]", re.IGNORECASE)

# NSC_Builder content summary tag, e.g. `(1G+1U+5D)`, `(5D)`, `(1U+2D)`
_NSCB_CONTENT_TAG_RE = re.compile(
    r"\(\s*(?:(\d+)G)?(?:\s*\+?\s*(\d+)U)?(?:\s*\+?\s*(\d+)D)?\s*\)",
    re.IGNORECASE,
)
# Match ONLY bracketed/parenthesized add-on tags (`[Update v1.2]`, `(DLC)`, `[3 DLCs]`,
# `[Patch]`, `[UPD]`) or explicit delimiter-prefixed suffixes (`- Update v1.2`, `_Update_v2.0`,
# `- DLC`), never bare English title words in games like *Patch Quest* or *DLC Quest*.
_ADDON_KEYWORD_RE = re.compile(
    r"(?:"
    r"[\[\(]\s*(?:\d+\s*)?(?:DLCs?|UPD(?:ATE)?|PATCH)(?:(?:\s*[-–—_:]|\s+)[^\]\)]*)?\s*[\]\)]"
    r"|(?:\s+[-–—]\s+|_)(?:"
    r"(?:\d+\s*)?DLCs?(?:\s*[-–—_]?\s*(?:Pack\b|Unlocker\b|v?\d[\d.]*)|\s*(?:$|(?=\.[A-Za-z0-9]{2,5}$)|[\[\(_-]))"
    r"|(?:UPD(?:ATE)?|PATCH)(?:\s*[-–—_]?\s*v?\d[\d.]*|\s*(?:$|(?=\.[A-Za-z0-9]{2,5}$)|[\[\(_-]))"
    r")"
    r")",
    re.IGNORECASE,
)
_UPDATE_KEYWORD_RE = re.compile(
    r"(?:"
    r"[\[\(]\s*(?:UPD(?:ATE)?|PATCH)(?:(?:\s*[-–—_:]|\s+)[^\]\)]*)?\s*[\]\)]"
    r"|(?:\s+[-–—]\s+|_)(?:UPD(?:ATE)?|PATCH)(?:\s*[-–—_]?\s*v?\d[\d.]*|\s*(?:$|(?=\.[A-Za-z0-9]{2,5}$)|[\[\(_-]))"
    r")",
    re.IGNORECASE,
)
_BASE_KEYWORD_RE = re.compile(
    r"(?:[\[\(]\s*BASE(?:\s+GAME)?(?:\s*\+[^\]\)]*)?\s*[\]\)]|\bBASE\s+GAME\b)",
    re.IGNORECASE,
)
_MERGED_OR_BASE_CONTAINER_RE = re.compile(
    r"(?:"
    r"[\[\(]\s*(?:MERGED|AIO|ALL[\s\-]+IN[\s\-]+ONE)\s*[\]\)]"
    r"|\bBASE\s*\+\s*(?:UPD(?:ATE)?|DLC|PATCH)\b"
    r"|[\[\(]\s*BASE(?:\s+GAME)?(?:\s*\+[^\]\)]*)?\s*[\]\)]"
    r")",
    re.IGNORECASE,
)
_BASE_NEGATION_RE = re.compile(
    r"\b(?:requires?|needs?|without|no|missing)\s+base\s+game\b",
    re.IGNORECASE,
)


def _normalize_switch_title_key(raw_text: str) -> str:
    """
    Extract a normalized base-game title key for cross-matching untagged Switch archives
    (e.g. `'Sea of Stars (USA, Europe) (Rev 1)'` and `'Sea_of_Stars_Update_v2.0.59001'` -> `'sea of stars'`).

    Preserves No-Intro subtitles after `" - "` so franchise entries like
    *The Legend of Zelda - Breath of the Wild* and *Tears of the Kingdom* never collide.
    """
    text = raw_text.replace("_", " ")
    # Strip bracketed/parenthesized metadata tags (`(USA, Europe)`, `[0100...]`, `[Merged]`, etc.)
    text = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", text)
    # Strip only explicit trailing scene/version/add-on suffixes (never bare 2-letter words like `hr`)
    text = re.sub(
        r"(?:"
        r"\b(?:update|upd|patch|dlcs?)\s+v?\d+(?:\.\d+)*\b"
        r"|\bnsw[\s\-]+(?:venom|hr|duplex|bigbluebox|suplex|abstrakt|suxxors|lightforce|[a-z0-9]{2,16})\b"
        r"|\b(?:venom|duplex|bigbluebox|suplex)\b"
        r"|\bv\d+(?:\.\d+)+\b"
        r"|\b(?:update|upd|dlcs?|merged)\s*$"
        r").*$",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"[^a-z0-9]+", " ", text.lower())
    return re.sub(r"\s{2,}", " ", text).strip()


class SwitchContentRole(StrEnum):
    """Role of a Switch content package within its Horizon OS TitleID family."""

    BASE = "base"      # offset == 0x0000
    UPDATE = "update"  # offset == 0x0800
    DLC = "dlc"        # offset in 0x0001..0x1FFF (excluding 0x0800)


@dataclass(frozen=True, slots=True)
class SwitchSourceInfo:
    """Lightweight pre-extraction metadata for a Switch / Switch 2 ROM file, archive, or folder."""

    path: Path
    family_ids: tuple[str, ...]
    roles: frozenset[SwitchContentRole]
    title_ids: tuple[str, ...]
    package_count: int
    platform: str = "switch"  # "switch" (01...) or "switch2" (04... / .nup)

    @property
    def primary_family_id(self) -> str | None:
        """Return the shared 16-hex Base Family ID if unambiguous."""
        return self.family_ids[0] if len(self.family_ids) == 1 else None

    @property
    def is_switch2(self) -> bool:
        """True if this source belongs to Nintendo Switch 2 (`switch2`)."""
        return self.platform == "switch2"

    @property
    def has_base(self) -> bool:
        """True if this source contains a Base game (`0x0000` offset or NUP `kind == 0`)."""
        return SwitchContentRole.BASE in self.roles

    @property
    def is_addon_only(self) -> bool:
        """True if TitleIDs are known and contain ONLY Update(s) and/or DLC(s) (no Base game)."""
        return bool(self.family_ids) and not self.has_base


def is_switch2_title_id(raw_tid: str) -> bool:
    """Return True if `raw_tid` is a 16-hex Nintendo Switch 2 (Ounce) TitleID (`04...`)."""
    cleaned = raw_tid.strip().upper()
    return len(cleaned) == 16 and cleaned.startswith("04")


def classify_switch_title_id(raw_tid: str) -> tuple[str, SwitchContentRole]:
    """
    Classify a 16-character hex Switch (`01...`) or Switch 2 (`04...`) TitleID into `(family_base_id, role)`.

    Horizon OS allocates each game an `0x2000` (8192-ID) block aligned to `0xFFFFFFFFFFFFE000`:
      - `tid & 0x1FFF == 0x0000` -> `BASE`   (e.g. `01002E7016C46000` / `0400A3A01EE4C000`)
      - `tid & 0x1FFF == 0x0800` -> `UPDATE` (e.g. `01002E7016C46800` -> `01002E7016C46000`)
      - any other offset         -> `DLC`    (e.g. `0400A3A01EE4D001` -> `0400A3A01EE4C000`)
    """
    cleaned = raw_tid.strip().upper()
    if len(cleaned) != 16 or not cleaned.startswith(("01", "04")):
        raise ValueError(f"Invalid Switch TitleID: {raw_tid!r}")
    tid_int = int(cleaned, 16)
    family_id = f"{tid_int & SWITCH_FAMILY_MASK:016X}"
    offset = tid_int & SWITCH_OFFSET_MASK
    if offset == 0x0000:
        return family_id, SwitchContentRole.BASE
    if offset == 0x0800:
        return family_id, SwitchContentRole.UPDATE
    return family_id, SwitchContentRole.DLC


def has_explicit_addon_only_tag(filename: str) -> bool:
    """
    Return True if `filename` carries an NSC_Builder tag like `(5D)` or `(1U+2D)` with 0 `G`s,
    or explicit add-on keywords like `[DLC]`, `[3 DLCs]`, `[DLC - ...]`, `[Update]`, `[Patch]`,
    indicating an Update/DLC-only package/container lacking a Base game.

    Returns False for merged multi-content containers that explicitly include a Base game
    (e.g. `(1G+1U+3D)`, `[Base] [Update] [DLC]`, `[Merged]`, `[AIO]`, `Base+Update`).
    """
    has_zero_g_nscb = False
    for match in _NSCB_CONTENT_TAG_RE.finditer(filename):
        g_str, u_str, d_str = match.group(1), match.group(2), match.group(3)
        if not g_str and not u_str and not d_str:
            continue
        g_count = int(g_str) if g_str else 0
        u_count = int(u_str) if u_str else 0
        d_count = int(d_str) if d_str else 0
        if g_count > 0:
            return False
        if u_count > 0 or d_count > 0:
            has_zero_g_nscb = True
    if has_zero_g_nscb:
        return True
    if not _BASE_NEGATION_RE.search(filename) and _MERGED_OR_BASE_CONTAINER_RE.search(filename):
        return False
    return bool(_ADDON_KEYWORD_RE.search(filename))


def has_explicit_base_tag(filename: str) -> bool:
    """
    Return True if `filename` carries an explicit `[BASE]` / `(BASE)` / `[Base Game]` / `Base Game`
    or merged container marker (`[Merged]`, `[AIO]`, `Base+Update`) without an add-on-only tag
    or negation (`Requires Base Game`), overriding ROM-site filename typos where an Update TitleID
    (`...800`) was mistakenly written on a Base dump.
    """
    if has_explicit_addon_only_tag(filename) or _BASE_NEGATION_RE.search(filename):
        return False
    return bool(_BASE_KEYWORD_RE.search(filename) or _MERGED_OR_BASE_CONTAINER_RE.search(filename))


def extract_title_ids_from_name(text: str) -> tuple[str, ...]:
    """Extract normalized 16-hex Switch TitleIDs (`01..............`) from a filename."""
    found: list[str] = []
    for m in _BRACKET_TID_RE.finditer(text):
        tid = m.group(1).upper()
        if tid not in found:
            found.append(tid)
    if found:
        return tuple(found)

    for m in _ANY_TID_RE.finditer(text):
        tid = m.group(1).upper()
        if tid not in found:
            found.append(tid)
    return tuple(found)


def extract_title_ids_from_pfs0_bytes(header: bytes) -> tuple[str, ...]:
    """
    Extract TitleIDs from a `.nsp`/`.nsz` `PFS0` header by inspecting `<rights_id>.tik` string table
    entries and embedded `cnmt.xml` `<Id>` tags (pure Python, zero external subprocess calls).
    """
    if len(header) < 16 or header[:4] != b"PFS0":
        return ()

    num_files = int.from_bytes(header[4:8], "little")
    str_table_size = int.from_bytes(header[8:12], "little")
    if num_files <= 0 or num_files > 4096 or str_table_size <= 0 or str_table_size > 262144:
        return ()

    str_offset = 16 + (num_files * 24)
    found: list[str] = []

    # 1. Inspect PFS0 string table for `<rights_id>.tik` entries
    if str_offset < len(header):
        raw_table = header[str_offset : str_offset + str_table_size]
        for raw_entry in raw_table.split(b"\x00"):
            if not raw_entry:
                continue
            entry_name = raw_entry.decode("ascii", errors="ignore").strip()
            tik_match = _TIK_FILENAME_RE.match(entry_name)
            if tik_match:
                tid = tik_match.group(1).upper()
                if tid not in found:
                    found.append(tid)

    # 2. Inspect embedded `cnmt.xml` payload for `<Id>0x...</Id>` tags (common in ticketless NSPs)
    for m in _PFS0_XML_TID_RE.finditer(header):
        tid = m.group(1).decode("ascii", errors="ignore").upper()
        if tid.startswith(("01", "04")) and tid not in found:
            found.append(tid)

    return tuple(found)


@functools.lru_cache(maxsize=16)
def _load_switch_header_key_cached(
    resolved_path: Path,
    mtime_ns: int,
    size: int,
) -> bytes | None:
    """Parse `header_key` (32 bytes / 64 hex chars) from `prod.keys` or `keys.txt`."""
    _ = (mtime_ns, size)
    try:
        text = resolved_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in text.splitlines():
        m = _HEADER_KEY_RE.match(line)
        if m:
            try:
                return bytes.fromhex(m.group(1))
            except ValueError:
                return None
    return None


def _load_switch_header_key(keys_path: Path | None) -> bytes | None:
    """Return the 32-byte Switch `header_key` from `keys_path` if present and valid."""
    if keys_path is None:
        return None
    try:
        if not keys_path.is_file():
            return None
        st = keys_path.stat()
        return _load_switch_header_key_cached(keys_path.resolve(), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _decrypt_nca_xts_sector(
    sector_bytes: bytes,
    header_key: bytes,
    sector_index: int,
) -> bytes | None:
    """
    Decrypt a 512-byte (`0x200`) Switch NCA header sector using Nintendo AES-128-XTS
    (big-endian 16-byte sector number tweak input, IEEE 1619 GF(2^128) tweak multiplication).
    """
    if len(sector_bytes) != 0x200 or len(header_key) != 32:
        return None
    try:
        from Crypto.Cipher import AES  # type: ignore[import-not-found]
    except ImportError:
        try:
            from Cryptodome.Cipher import AES  # type: ignore[import-not-found]
        except ImportError:
            return None

    aes_data = AES.new(header_key[:16], AES.MODE_ECB)
    aes_tweak = AES.new(header_key[16:32], AES.MODE_ECB)

    tweak = bytearray(aes_tweak.encrypt(sector_index.to_bytes(16, "big")))
    out = bytearray(0x200)
    for off in range(0, 0x200, 16):
        xored = bytes(sector_bytes[off + i] ^ tweak[i] for i in range(16))
        dec = aes_data.decrypt(xored)
        for i in range(16):
            out[off + i] = dec[i] ^ tweak[i]
        # Multiply tweak by alpha in GF(2^128) (poly x^128 + x^7 + x^2 + x + 1 -> 0x87)
        carry = 0
        for i in range(16):
            b = tweak[i]
            tweak[i] = ((b << 1) | carry) & 0xFF
            carry = (b >> 7) & 1
        if carry:
            tweak[0] ^= 0x87
    return bytes(out)


def _parse_hfs0_entries(
    fh: BinaryIO,
    hfs0_offset: int,
    file_size: int | None = None,
) -> tuple[int, list[tuple[str, int, int]]] | None:
    """
    Parse a Switch `HFS0` partition table at `hfs0_offset`.

    Returns `(data_start_offset, [(entry_name, rel_offset, entry_size), ...])` or `None`.
    """
    if hfs0_offset < 0 or (file_size is not None and hfs0_offset + 16 > file_size):
        return None
    try:
        fh.seek(hfs0_offset)
        hdr = fh.read(16)
    except OSError:
        return None
    if len(hdr) < 16 or hdr[:4] != b"HFS0":
        return None

    num_files = int.from_bytes(hdr[4:8], "little")
    str_table_size = int.from_bytes(hdr[8:12], "little")
    if num_files <= 0 or num_files > 4096 or str_table_size <= 0 or str_table_size > 1_048_576:
        return None

    entry_table_len = num_files * 64
    if file_size is not None and hfs0_offset + 16 + entry_table_len + str_table_size > file_size:
        return None

    try:
        entry_table = fh.read(entry_table_len)
        str_table = fh.read(str_table_size)
    except OSError:
        return None
    if len(entry_table) < entry_table_len or len(str_table) < str_table_size:
        return None

    data_start = hfs0_offset + 16 + entry_table_len + str_table_size
    entries: list[tuple[str, int, int]] = []
    for i in range(num_files):
        base = i * 64
        rel_off = int.from_bytes(entry_table[base : base + 8], "little")
        entry_size = int.from_bytes(entry_table[base + 8 : base + 16], "little")
        str_off = int.from_bytes(entry_table[base + 16 : base + 20], "little")
        if str_off >= str_table_size:
            continue
        nul = str_table.find(b"\x00", str_off)
        raw_name = str_table[str_off : (nul if nul != -1 else str_table_size)]
        name = raw_name.decode("ascii", errors="ignore").strip()
        if name:
            entries.append((name, rel_off, entry_size))

    return data_start, entries


def _parse_pfs0_entries(
    fh: BinaryIO,
    file_size: int | None = None,
) -> tuple[int, list[tuple[str, int, int]]] | None:
    """
    Parse a Switch `.nsp`/`.nsz` `PFS0` partition table at offset 0.

    Returns `(data_start_offset, [(entry_name, rel_offset, entry_size), ...])` or `None`.
    """
    if file_size is not None and file_size < 16:
        return None
    try:
        fh.seek(0)
        hdr = fh.read(16)
    except OSError:
        return None
    if len(hdr) < 16 or hdr[:4] != b"PFS0":
        return None

    num_files = int.from_bytes(hdr[4:8], "little")
    str_table_size = int.from_bytes(hdr[8:12], "little")
    if num_files <= 0 or num_files > 4096 or str_table_size <= 0 or str_table_size > 1_048_576:
        return None

    entry_table_len = num_files * 24
    if file_size is not None and 16 + entry_table_len + str_table_size > file_size:
        return None

    try:
        entry_table = fh.read(entry_table_len)
        str_table = fh.read(str_table_size)
    except OSError:
        return None
    if len(entry_table) < entry_table_len or len(str_table) < str_table_size:
        return None

    data_start = 16 + entry_table_len + str_table_size
    entries: list[tuple[str, int, int]] = []
    for i in range(num_files):
        base = i * 24
        rel_off = int.from_bytes(entry_table[base : base + 8], "little")
        entry_size = int.from_bytes(entry_table[base + 8 : base + 16], "little")
        str_off = int.from_bytes(entry_table[base + 16 : base + 20], "little")
        if str_off >= str_table_size:
            continue
        nul = str_table.find(b"\x00", str_off)
        raw_name = str_table[str_off : (nul if nul != -1 else str_table_size)]
        name = raw_name.decode("ascii", errors="ignore").strip()
        if name:
            entries.append((name, rel_off, entry_size))

    return data_start, entries


def _scan_container_entries_for_tids(
    fh: BinaryIO,
    data_start: int,
    entries: list[tuple[str, int, int]],
    *,
    keys_path: Path | None = None,
    file_size: int | None = None,
) -> tuple[str, ...]:
    """
    Shared binary TitleID extractor for both Switch `HFS0` (`secure` inside `.xci`/`.xcz`)
    and `PFS0` (`.nsp`/`.nsz`):
      1. Scan string table for `<rights_id>.tik` entries.
      2. Seek directly to `.xml` entries anywhere in the container for `<Id>0x01...</Id>`.
      3. If no `BASE` TitleID was found yet and `prod.keys` (`header_key`) is available,
         decrypt Sector 1 (`0x200..0x400`) of `.cnmt.nca` and largest `.nca`/`.ncz` entries
         via Nintendo AES-128-XTS to read `uint64_le ProgramId` at `0x210`.
    """
    found: list[str] = []

    # 1. Scan entry names for `<16-hex-tid><16-hex>.tik`
    for name, _rel_off, _sz in entries:
        tik_match = _TIK_FILENAME_RE.match(name)
        if tik_match:
            tid = tik_match.group(1).upper()
            if tid not in found:
                found.append(tid)

    # 2. Seek directly to `cnmt.xml` / `.xml` entries anywhere in the container
    xml_scanned = 0
    for name, rel_off, sz in entries:
        if xml_scanned >= 64:
            break
        if not name.lower().endswith(".xml") or sz <= 0 or sz > 524288:
            continue
        xml_abs = data_start + rel_off
        if file_size is not None and xml_abs >= file_size:
            continue
        try:
            fh.seek(xml_abs)
            xml_bytes = fh.read(sz)
        except OSError:
            continue
        xml_scanned += 1
        for m in _PFS0_XML_TID_RE.finditer(xml_bytes):
            tid = m.group(1).decode("ascii", errors="ignore").upper()
            if tid.startswith(("01", "04")) and tid not in found:
                found.append(tid)

    def _has_base_tid(tids_list: list[str]) -> bool:
        return any(
            classify_switch_title_id(t)[1] == SwitchContentRole.BASE
            for t in tids_list
        )

    if found and _has_base_tid(found):
        return tuple(found)

    # 3. Plaintext NCA3 + Optional Key-Assisted NCA XTS Fallback (`header_key` in prod.keys)
    # Plaintext Switch 2 `.nsp` files store unencrypted `NCA3` headers directly at `0x200`
    # and require zero keys; encrypted Switch 1 NCAs fall back to `header_key` XTS decryption.
    header_key = _load_switch_header_key(keys_path)
    if True:
        def _scan_nca_entry(rel_off: int) -> tuple[str, int] | None:
            sec1_abs = data_start + rel_off + 0x200
            if file_size is not None and sec1_abs + 0x200 > file_size:
                return None
            try:
                fh.seek(sec1_abs)
                sec1 = fh.read(0x200)
            except OSError:
                return None
            if len(sec1) != 0x200:
                return None
            if sec1[0:4] in (b"NCA3", b"NCA2", b"NCA0"):
                dec = sec1
            elif header_key is not None:
                dec = _decrypt_nca_xts_sector(sec1, header_key, sector_index=1)
                if dec is None or dec[0:4] not in (b"NCA3", b"NCA2", b"NCA0"):
                    return None
            else:
                return None
            content_type = dec[0x05]
            prog_id = int.from_bytes(dec[0x10:0x18], "little")
            tid = f"{prog_id:016X}"
            return (tid, content_type) if tid.startswith(("01", "04")) else None

        cnmt_ncas = sorted(
            (
                (name, rel_off, sz)
                for name, rel_off, sz in entries
                if name.lower().endswith(".cnmt.nca") and sz >= 0x400
            ),
            key=lambda item: item[2],
        )
        for _name, rel_off, _sz in cnmt_ncas[:512]:
            res = _scan_nca_entry(rel_off)
            if res is not None:
                tid, ctype = res
                if ctype == 0x01 and tid not in found:
                    found.append(tid)

        if not _has_base_tid(found):
            # Retail GameCard `.xci`/`.xcz` containers often omit the `.cnmt.nca` suffix on
            # Meta NCAs (naming them `<hash>.nca`). Sort smallest-first so tiny Meta NCAs
            # (`ContentType == 0x01`, typically 1-16 KiB) are discovered immediately even in
            # Deluxe/Rev carts with many DLCs.
            # Include `.ncz` because `.xcz`/`.nsz` keep NCA headers (`0x000..0x4000`) uncompressed.
            other_ncas = sorted(
                (
                    (name, rel_off, sz)
                    for name, rel_off, sz in entries
                    if name.lower().endswith((".nca", ".ncz"))
                    and not name.lower().endswith(".cnmt.nca")
                    and sz >= 0x400
                ),
                key=lambda item: item[2],
            )
            non_meta_fallback: list[str] = []
            for _name, rel_off, _sz in other_ncas[:512]:
                res = _scan_nca_entry(rel_off)
                if res is None:
                    continue
                tid, ctype = res
                if ctype == 0x01:
                    if tid not in found:
                        found.append(tid)
                        if classify_switch_title_id(tid)[1] == SwitchContentRole.BASE:
                            break
                elif not found and tid not in non_meta_fallback:
                    non_meta_fallback.append(tid)

            # Only if the container had zero `.tik`, zero `.xml`, AND zero `ContentType == 0x01`
            # Meta NCAs (e.g. a stripped/synthetic stub), fall back to non-Meta NCA IDs.
            if not found and non_meta_fallback:
                found.extend(non_meta_fallback)

    return tuple(found)


def extract_title_ids_from_pfs0_stream(
    fh: BinaryIO,
    *,
    keys_path: Path | None = None,
    file_size: int | None = None,
) -> tuple[str, ...]:
    """
    Extract Switch TitleIDs from a seekable `.nsp`/`.nsz` `PFS0` stream, supporting
    `.tik` entries, `.xml` files at arbitrary offsets, and key-assisted NCA XTS headers.
    """
    parsed = _parse_pfs0_entries(fh, file_size=file_size)
    if parsed is not None:
        data_start, entries = parsed
        tids = _scan_container_entries_for_tids(
            fh,
            data_start,
            entries,
            keys_path=keys_path,
            file_size=file_size,
        )
        if tids:
            return tids

    # Fallback scan of initial 128 KiB for minimal/synthetic PFS0 stubs
    try:
        fh.seek(0)
        head = fh.read(131072)
    except OSError:
        return ()
    return extract_title_ids_from_pfs0_bytes(head)


def extract_title_ids_from_pfs0(
    file_path: Path,
    keys_path: Path | None = None,
) -> tuple[str, ...]:
    """Extract Switch TitleIDs from an `.nsp`/`.nsz` file via `PFS0` + optional NCA XTS."""
    try:
        file_size = file_path.stat().st_size
        if file_size <= 0:
            return ()
        with file_path.open("rb") as fh:
            return extract_title_ids_from_pfs0_stream(fh, keys_path=keys_path, file_size=file_size)
    except OSError:
        return ()


def extract_title_ids_from_xci_stream(
    fh: BinaryIO,
    *,
    keys_path: Path | None = None,
    file_size: int | None = None,
) -> tuple[str, ...]:
    """
    Extract Switch TitleIDs from a seekable `.xci`/`.xcz` binary stream:
      1. Verify `HEAD` at `0x100` (or `0x00` if pre-trimmed GameCard headerless) and read `hfs0_offset`.
      2. Parse root `HFS0` and seek directly to the `"secure"` partition (bypassing large `"update"` partitions).
      3. Extract TitleIDs from `<rights_id>.tik` entries, embedded `cnmt.xml` `<Id>` tags, and
         optional key-assisted `.cnmt.nca`/`.nca`/`.ncz` XTS headers.
    """
    try:
        fh.seek(0)
        hdr = fh.read(0x200)
    except OSError:
        return ()

    head_pos: int | None = None
    if len(hdr) >= 0x138 and hdr[0x100:0x104] == b"HEAD":
        head_pos = 0x100
    elif len(hdr) >= 0x38 and hdr[0x00:0x04] == b"HEAD":
        head_pos = 0x00

    found: list[str] = []
    if head_pos is not None:
        hfs0_offset = int.from_bytes(hdr[head_pos + 0x30 : head_pos + 0x38], "little")
        root_hfs0 = _parse_hfs0_entries(fh, hfs0_offset, file_size=file_size)
        if root_hfs0 is None and head_pos == 0 and hfs0_offset >= 0x100:
            root_hfs0 = _parse_hfs0_entries(fh, hfs0_offset - 0x100, file_size=file_size)

        if root_hfs0 is not None:
            root_data_start, root_entries = root_hfs0
            secure_entry = next(
                ((rel_off, sz) for name, rel_off, sz in root_entries if name.lower() == "secure"),
                None,
            )
            if secure_entry is not None:
                secure_abs = root_data_start + secure_entry[0]
                sec_hfs0 = _parse_hfs0_entries(fh, secure_abs, file_size=file_size)
                if sec_hfs0 is not None:
                    sec_data_start, sec_entries = sec_hfs0
                    sec_tids = _scan_container_entries_for_tids(
                        fh,
                        sec_data_start,
                        sec_entries,
                        keys_path=keys_path,
                        file_size=file_size,
                    )
                    if sec_tids:
                        return sec_tids

    # Fallback raw scan of initial 256 KiB for non-standard / headerless `.xci` stubs
    try:
        fh.seek(0)
        head_blob = fh.read(262144)
    except OSError:
        return ()

    for m in _PFS0_XML_TID_RE.finditer(head_blob):
        tid = m.group(1).decode("ascii", errors="ignore").upper()
        if tid.startswith(("01", "04")) and tid not in found:
            found.append(tid)
    if found:
        return tuple(found)

    text_ascii = head_blob.decode("ascii", errors="ignore")
    for m in _HFS0_TIK_ANY_RE.finditer(text_ascii):
        tid = m.group(1).upper()
        if tid not in found:
            found.append(tid)
    return tuple(found)


def extract_title_ids_from_xci(
    file_path: Path,
    keys_path: Path | None = None,
) -> tuple[str, ...]:
    """Extract Switch TitleIDs from an `.xci`/`.xcz` file via `HEAD` + `HFS0` + optional NCA XTS."""
    try:
        file_size = file_path.stat().st_size
        if file_size <= 0:
            return ()
        with file_path.open("rb") as fh:
            return extract_title_ids_from_xci_stream(fh, keys_path=keys_path, file_size=file_size)
    except OSError:
        return ()


@functools.lru_cache(maxsize=4096)
def _extract_switch_tids_with_source_cached(
    resolved_path: Path,
    mtime_ns: int,
    size: int,
    keys_path: Path | None = None,
) -> tuple[tuple[str, ...], bool]:
    """
    Bounded cache (`maxsize=4096`) returning `(title_ids, from_binary)` keyed on
    `(path, mtime_ns, size, keys_path)`. `from_binary=True` when extracted from binary
    `PFS0`/`HFS0`/`NCA` headers, and `False` when scraped from the filename.
    """
    ext = resolved_path.suffix.lower()
    if ext == ".nup" and size > 0:
        try:
            nup_info = inspect_nup_file(resolved_path, verify_toc_hash=False)
            if nup_info.title_ids:
                return nup_info.title_ids, True
        except NupError:
            pass
    elif ext in (".nsp", ".nsz") and size > 0:
        pfs0_tids = extract_title_ids_from_pfs0(resolved_path, keys_path=keys_path)
        if pfs0_tids:
            return pfs0_tids, True
    elif ext in (".xci", ".xcz") and size > 0:
        xci_tids = extract_title_ids_from_xci(resolved_path, keys_path=keys_path)
        if xci_tids:
            return xci_tids, True

    by_name = extract_title_ids_from_name(resolved_path.name)
    if by_name:
        return by_name, False

    return (), False


@functools.lru_cache(maxsize=4096)
def _extract_switch_tids_cached(
    resolved_path: Path,
    mtime_ns: int,
    size: int,
    keys_path: Path | None = None,
) -> tuple[str, ...]:
    """Bounded cache (`maxsize=4096`) for Switch TitleID extraction keyed on `(path, mtime_ns, size, keys_path)`."""
    tids, _ = _extract_switch_tids_with_source_cached(resolved_path, mtime_ns, size, keys_path)
    return tids


def _extract_switch_tids_with_source(
    file_path: Path,
    keys_path: Path | None = None,
) -> tuple[tuple[str, ...], bool]:
    """Return `(title_ids, from_binary)` for `file_path`."""
    resolved_keys = keys_path.resolve() if keys_path is not None and keys_path.is_file() else None
    try:
        st = file_path.stat()
        if file_path.is_file():
            return _extract_switch_tids_with_source_cached(
                file_path.resolve(), st.st_mtime_ns, st.st_size, resolved_keys
            )
    except OSError:
        pass

    by_name = extract_title_ids_from_name(file_path.name)
    if by_name:
        return by_name, False

    return (), False


def extract_switch_title_ids_from_file(
    file_path: Path,
    keys_path: Path | None = None,
) -> tuple[str, ...]:
    """Extract Switch TitleIDs from `file_path`'s `PFS0`/`HFS0`/`NCA` header or filename."""
    tids, _ = _extract_switch_tids_with_source(file_path, keys_path=keys_path)
    return tids


def parse_switch_version(name: str) -> int:
    """Extract numeric `[v1966080]` or `(v524288)` version tag from filename (0 if absent)."""
    m = _VERSION_TAG_RE.search(name)
    return int(m.group(1)) if m else 0


def extract_switch_version_from_source(path: Path, config: PipelineConfig) -> int:
    """
    Extract the highest numeric Switch / Switch 2 version tag (`[v...]` / `(v...)` or binary
    `.nup` / plaintext `.nsp` package version) from a package, archive, or directory.
    Returns 0 if no version is found.
    """
    if path.is_file():
        ext = path.suffix.lower()
        if ext == ".nup":
            try:
                nup_info = inspect_nup_file(path, verify_toc_hash=False)
                if nup_info.highest_update_version > 0:
                    return nup_info.highest_update_version
                if nup_info.highest_version > 0:
                    return nup_info.highest_version
            except NupError:
                pass
        elif ext == ".nsp":
            pt_info = inspect_plaintext_nsp(path)
            if pt_info.is_plaintext and pt_info.version > 0:
                return pt_info.version

    direct = parse_switch_version(path.name)
    if direct > 0:
        return direct

    if path.is_file() and is_archive(path):
        try:
            entries = list_archive_entries(path, config.binaries.seven_zip)
        except ArchiveError:
            return 0
        versions = [
            parse_switch_version(e.filename)
            for e in entries
            if not e.is_dir and e.suffix in SWITCH_PACKAGE_EXTENSIONS
        ]
        return max(versions, default=0)

    if path.is_dir():
        try:
            versions = [
                parse_switch_version(p.name)
                for p in path.rglob("*")
                if p.is_file() and p.suffix.lower() in SWITCH_PACKAGE_EXTENSIONS
            ]
        except OSError:
            return 0
        return max(versions, default=0)

    return 0


def is_redundant_switch_update(
    incoming_paths: list[Path],
    nas_donor: Path,
    config: PipelineConfig,
) -> tuple[bool, int, int]:
    """
    Return `(is_redundant, max_incoming_ver, nas_ver)` for an Update-only Switch batch.

    Conservative by design: only returns `True` when BOTH `nas_donor` carries a positive numeric
    version (`> 0`) AND every incoming update carries a positive numeric version with
    `max(incoming_versions) <= nas_ver`.
    """
    nas_ver = extract_switch_version_from_source(nas_donor, config)
    if nas_ver <= 0 or not incoming_paths:
        return False, 0, nas_ver

    incoming_vers = [extract_switch_version_from_source(p, config) for p in incoming_paths]
    if not incoming_vers or any(v <= 0 for v in incoming_vers):
        return False, max(incoming_vers, default=0), nas_ver

    max_inc = max(incoming_vers)
    return (max_inc <= nas_ver), max_inc, nas_ver


def _nup_kind_to_role(kind: int) -> SwitchContentRole:
    if kind == NUP_KIND_BASE:
        return SwitchContentRole.BASE
    if kind == NUP_KIND_UPDATE:
        return SwitchContentRole.UPDATE
    return SwitchContentRole.DLC


def switch_package_sort_key(
    file_path: Path,
    keys_path: Path | None = None,
) -> tuple[int, int, int, str]:
    """
    Deterministic sort key for `mlist.txt` / NUP merging so `BASE` always precedes `UPDATE`,
    which precedes `DLC`.
    """
    role_priority = {
        SwitchContentRole.BASE: 0,
        SwitchContentRole.UPDATE: 1,
        SwitchContentRole.DLC: 2,
    }
    ext = file_path.suffix.lower()
    if ext == ".nup" and file_path.is_file():
        try:
            nup_info = inspect_nup_file(file_path, verify_toc_hash=False)
            if nup_info.packages:
                best_role = min(
                    (_nup_kind_to_role(p.kind) for p in nup_info.packages),
                    key=lambda r: role_priority[r],
                )
                tid_int = int(nup_info.packages[0].title_id, 16)
                ver = nup_info.highest_update_version or nup_info.highest_version or parse_switch_version(file_path.name)
                return (role_priority[best_role], tid_int, ver, file_path.name.lower())
        except NupError:
            pass
    elif ext == ".nsp" and file_path.is_file():
        pt = inspect_plaintext_nsp(file_path)
        if pt.is_plaintext and pt.title_ids:
            role = _nup_kind_to_role(pt.kind)
            return (role_priority[role], int(pt.title_ids[0], 16), pt.version or parse_switch_version(file_path.name), file_path.name.lower())

    tids, from_binary = _extract_switch_tids_with_source(file_path, keys_path=keys_path)
    is_addon_tagged = has_explicit_addon_only_tag(file_path.name)
    is_base_tagged = has_explicit_base_tag(file_path.name)
    if tids:
        # When a container holds multiple TitleIDs (e.g. Base + Update + DLC `.xci`),
        # sort by its highest-priority content role (`BASE` < `UPDATE` < `DLC`).
        best_role = min(
            (classify_switch_title_id(t)[1] for t in tids),
            key=lambda r: role_priority[r],
        )
        best_tid = next(t for t in tids if classify_switch_title_id(t)[1] == best_role)
        role = best_role
        # Authoritative binary TitleIDs NEVER allow filename tags to mutate their role
        if not from_binary:
            if is_base_tagged:
                role = SwitchContentRole.BASE
            elif role == SwitchContentRole.BASE and is_addon_tagged:
                role = (
                    SwitchContentRole.UPDATE
                    if _UPDATE_KEYWORD_RE.search(file_path.name)
                    else SwitchContentRole.DLC
                )
        rank = role_priority[role]
        tid_int = int(best_tid, 16)
    else:
        if is_addon_tagged:
            role = (
                SwitchContentRole.UPDATE
                if _UPDATE_KEYWORD_RE.search(file_path.name)
                else SwitchContentRole.DLC
            )
        else:
            role = SwitchContentRole.BASE
        rank = role_priority[role]
        tid_int = 0

    return (rank, tid_int, parse_switch_version(file_path.name), file_path.name.lower())


def _summarize_tids(
    tids: list[str],
    names_for_tag_check: list[str],
    path: Path,
    pkg_count: int,
    *,
    from_binary: bool = False,
) -> SwitchSourceInfo:
    families: list[str] = []
    roles: set[SwitchContentRole] = set()
    unique_tids: list[str] = []
    addon_only_override = (
        has_explicit_addon_only_tag(path.name)
        or (
            bool(names_for_tag_check)
            and all(has_explicit_addon_only_tag(n) for n in names_for_tag_check if n)
        )
    )
    explicit_base_override = not addon_only_override and (
        has_explicit_base_tag(path.name)
        or any(has_explicit_base_tag(n) for n in names_for_tag_check if n)
    )

    for tid in tids:
        if tid not in unique_tids:
            unique_tids.append(tid)
        fam, role = classify_switch_title_id(tid)
        # Authoritative binary TitleIDs NEVER allow filename tags to mutate their role
        if not from_binary:
            if explicit_base_override and role != SwitchContentRole.BASE:
                role = SwitchContentRole.BASE
            elif role == SwitchContentRole.BASE and addon_only_override:
                role = (
                    SwitchContentRole.UPDATE
                    if _UPDATE_KEYWORD_RE.search(" ".join([path.name, *names_for_tag_check]))
                    else SwitchContentRole.DLC
                )
        if fam not in families:
            families.append(fam)
        roles.add(role)

    # When a Switch package or archive (e.g. No-Intro `.xci` inside `.7z`) carries no TitleID in
    # its filename/PFS0 header, infer its role from whether it carries an explicit add-on tag.
    if not roles:
        if addon_only_override:
            combined_names = " ".join([path.name, *names_for_tag_check])
            if _UPDATE_KEYWORD_RE.search(combined_names):
                roles.add(SwitchContentRole.UPDATE)
            else:
                roles.add(SwitchContentRole.DLC)
        else:
            roles.add(SwitchContentRole.BASE)

    platform = "switch2" if any(is_switch2_title_id(t) for t in unique_tids) else "switch"
    if path.suffix.lower() == ".nup" and not unique_tids:
        platform = "switch2"

    return SwitchSourceInfo(
        path=path,
        family_ids=tuple(families),
        roles=frozenset(roles),
        title_ids=tuple(unique_tids),
        package_count=pkg_count,
        platform=platform,
    )


@functools.lru_cache(maxsize=4096)
def _probe_switch_file_cached(
    resolved_path: Path,
    mtime_ns: int,
    size: int,
    seven_zip_bin: Path | None,
    keys_path: Path | None = None,
) -> SwitchSourceInfo | None:
    """
    Bounded cache (`maxsize=4096`) for probing a single Switch / Switch 2 package or archive,
    keyed on `(resolved_path, mtime_ns, size, seven_zip_bin, keys_path)`.
    """
    ext = resolved_path.suffix.lower()

    # 1a. Loose `.nup` container (authoritative NUP v1 TOC records)
    if ext == ".nup":
        try:
            nup_info = inspect_nup_file(resolved_path, verify_toc_hash=False)
            roles = frozenset(_nup_kind_to_role(p.kind) for p in nup_info.packages)
            return SwitchSourceInfo(
                path=resolved_path,
                family_ids=nup_info.family_ids,
                roles=roles,
                title_ids=nup_info.title_ids,
                package_count=len(nup_info.packages),
                platform=nup_info.platform,
            )
        except NupError:
            tids_tuple, from_binary = _extract_switch_tids_with_source_cached(
                resolved_path, mtime_ns, size, keys_path
            )
            return _summarize_tids(
                list(tids_tuple),
                [resolved_path.name],
                resolved_path,
                pkg_count=1,
                from_binary=from_binary,
            )

    # 1b. Loose Switch / Switch 2 package (`.nsp`, `.xci`, `.nsz`, `.xcz`)
    if ext in SWITCH_PACKAGE_EXTENSIONS:
        if ext == ".nsp" and size > 0:
            pt = inspect_plaintext_nsp(resolved_path)
            if pt.is_plaintext and pt.title_ids:
                plat = "switch2" if any(is_switch2_title_id(t) for t in pt.title_ids) else "switch"
                return SwitchSourceInfo(
                    path=resolved_path,
                    family_ids=pt.family_ids,
                    roles=frozenset({_nup_kind_to_role(pt.kind)}),
                    title_ids=pt.title_ids,
                    package_count=1,
                    platform=plat,
                )
        tids_tuple, from_binary = _extract_switch_tids_with_source_cached(
            resolved_path, mtime_ns, size, keys_path
        )
        return _summarize_tids(
            list(tids_tuple),
            [resolved_path.name],
            resolved_path,
            pkg_count=1,
            from_binary=from_binary,
        )

    # 2. Archive (`.zip`, `.7z`, `.rar`)
    if is_archive(resolved_path):
        # Let ArchiveError propagate out of the LRU cache so a transient incomplete
        # multi-volume archive (e.g. `.7z.001` before `.002` arrives) never poisons
        # the cache with `None` once the remaining volumes appear.
        entries = list_archive_entries(resolved_path, seven_zip_bin)

        actionable = [
            e for e in entries
            if not e.is_dir
            and not _is_ignored_metadata_name(e.filename)
            and e.suffix not in _SWITCH_IGNORED_SIDECARS
        ]
        if not actionable:
            return None
        if not all(e.suffix in SWITCH_PACKAGE_EXTENSIONS for e in actionable):
            return None

        tids: list[str] = []
        from_binary = False
        entry_names = [e.filename for e in actionable]
        for e in actionable:
            for tid in extract_title_ids_from_name(e.filename):
                tids.append(tid)

        if not tids:
            tids.extend(extract_title_ids_from_name(resolved_path.name))

        # Fast stdlib zip header peek to discover real internal TitleIDs (`.nup`, `.nsp` & `.xci`)
        zip_peeked = False
        nup_roles_override: set[SwitchContentRole] = set()
        nup_platform_override: str | None = None
        if ext == ".zip":
            try:
                with zipfile.ZipFile(resolved_path, "r") as zf:
                    zip_tids: list[str] = []
                    for e in actionable:
                        if e.suffix == ".nup":
                            with zf.open(e.path) as zef:
                                buf = zef.read(262144)
                                try:
                                    ni = inspect_nup_stream(io.BytesIO(buf), verify_toc_hash=False)
                                    zip_tids.extend(ni.title_ids)
                                    nup_roles_override.update(_nup_kind_to_role(p.kind) for p in ni.packages)
                                    if ni.platform == "switch2":
                                        nup_platform_override = "switch2"
                                except NupError:
                                    pass
                        elif e.suffix in (".nsp", ".nsz"):
                            with zf.open(e.path) as zef:
                                zip_tids.extend(extract_title_ids_from_pfs0_bytes(zef.read(131072)))
                        elif e.suffix in (".xci", ".xcz"):
                            with zf.open(e.path) as zef:
                                buf = zef.read(262144)
                                zip_tids.extend(
                                    extract_title_ids_from_xci_stream(
                                        io.BytesIO(buf),
                                        keys_path=keys_path,
                                        file_size=len(buf),
                                    )
                                )
                    zip_peeked = True
                    if zip_tids:
                        tids = zip_tids
                        from_binary = True
            except (zipfile.BadZipFile, KeyError, OSError, NotImplementedError):
                pass

        # Stream-only 7z header peek for `.7z`, `.rar`, or unsupported `.zip` compression methods
        if not zip_peeked and seven_zip_bin is not None and seven_zip_bin.is_file():
            streamed_tids: list[str] = []
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    hdr_path = Path(tmp_dir) / "switch_hdr.bin"
                    for e in actionable[:16]:
                        internal_arg = e.path.replace("/", "\\") if os.name == "nt" else e.path
                        cmd = [
                            str(seven_zip_bin),
                            "e",
                            "-so",
                            "-spd",
                            "-y",
                            "-sccUTF-8",
                            str(resolved_path),
                            internal_arg,
                        ]
                        limit = 131072 if e.suffix in (".nsp", ".nsz") else 262144
                        try:
                            stream_stdout_slice(cmd, hdr_path, limit)
                            hdr_bytes = hdr_path.read_bytes() if hdr_path.is_file() else b""
                        except OSError:
                            continue
                        if not hdr_bytes:
                            continue
                        if e.suffix == ".nup":
                            try:
                                ni = inspect_nup_stream(io.BytesIO(hdr_bytes), verify_toc_hash=False)
                                streamed_tids.extend(ni.title_ids)
                                nup_roles_override.update(_nup_kind_to_role(p.kind) for p in ni.packages)
                                if ni.platform == "switch2":
                                    nup_platform_override = "switch2"
                            except NupError:
                                pass
                        elif e.suffix in (".nsp", ".nsz"):
                            streamed_tids.extend(extract_title_ids_from_pfs0_bytes(hdr_bytes))
                        elif e.suffix in (".xci", ".xcz"):
                            streamed_tids.extend(
                                extract_title_ids_from_xci_stream(
                                    io.BytesIO(hdr_bytes),
                                    keys_path=keys_path,
                                    file_size=len(hdr_bytes),
                                )
                            )
            except OSError:
                pass
            if streamed_tids:
                tids = streamed_tids
                from_binary = True

        summary = _summarize_tids(
            tids,
            entry_names,
            resolved_path,
            pkg_count=len(actionable),
            from_binary=from_binary,
        )
        if nup_roles_override or nup_platform_override:
            return replace(
                summary,
                roles=frozenset(nup_roles_override) if nup_roles_override else summary.roles,
                platform=nup_platform_override or summary.platform,
            )
        return summary

    return None


def probe_switch_source(path: Path, config: PipelineConfig) -> SwitchSourceInfo | None:
    """
    Lightweight pre-extraction probe: if `path` is a Switch package, an archive containing only
    Switch packages (+ ignorable sidecars), or a folder of Switch packages/archives, return its
    `SwitchSourceInfo`; otherwise return `None`.
    """
    if not path.exists():
        return None

    # 1 & 2. Loose Switch package or Archive (cached by `(resolved_path, mtime_ns, size)`)
    if path.is_file():
        if is_secondary_multipart_volume(path):
            return None
        ext = path.suffix.lower()
        if ext not in SWITCH_PACKAGE_EXTENSIONS and not is_archive(path):
            return None
        try:
            st = path.stat()
            resolved = path.resolve()
        except OSError:
            return None
        sw_keys = config.binaries.squirrel_keys
        resolved_keys = sw_keys.resolve() if sw_keys is not None and sw_keys.is_file() else None
        try:
            info = _probe_switch_file_cached(
                resolved,
                st.st_mtime_ns,
                st.st_size,
                config.binaries.seven_zip,
                resolved_keys,
            )
        except ArchiveError:
            return None
        if info is not None and info.path != path:
            return replace(info, path=path)
        return info

    # 3. Directory (loose Switch/Switch 2 files, nested archives, or extracted `exefs/main.npdm`)
    if path.is_dir():
        # Check for extracted Switch 2 `exefs/main.npdm` dump folder first
        for npdm_cand in (path / "exefs" / "main.npdm", path / "base" / "exefs" / "main.npdm"):
            if npdm_cand.is_file():
                npdm_tid = inspect_main_npdm(npdm_cand)
                if npdm_tid and is_switch2_title_id(npdm_tid):
                    fam_id, _ = classify_switch_title_id(npdm_tid)
                    return SwitchSourceInfo(
                        path=path,
                        family_ids=(fam_id,),
                        roles=frozenset({SwitchContentRole.BASE}),
                        title_ids=(npdm_tid,),
                        package_count=1,
                        platform="switch2",
                    )

        try:
            children = sorted(p for p in path.rglob("*") if p.is_file())
        except OSError:
            return None

        sub_infos: list[SwitchSourceInfo] = []
        for child in children:
            if _is_ignored_metadata_file(child):
                continue
            if is_secondary_multipart_volume(child):
                continue
            ext = child.suffix.lower()
            if ext in _SWITCH_IGNORED_SIDECARS:
                continue
            if ext in SWITCH_PACKAGE_EXTENSIONS or is_archive(child):
                info = probe_switch_source(child, config)
                if info is None:
                    return None
                sub_infos.append(info)
            else:
                return None

        if not sub_infos:
            return None

        all_fams: list[str] = []
        all_roles: set[SwitchContentRole] = set()
        all_tids: list[str] = []
        total_pkgs = 0
        plat = "switch"
        for si in sub_infos:
            for f in si.family_ids:
                if f not in all_fams:
                    all_fams.append(f)
            all_roles.update(si.roles)
            for t in si.title_ids:
                if t not in all_tids:
                    all_tids.append(t)
            total_pkgs += si.package_count
            if si.platform == "switch2":
                plat = "switch2"

        return SwitchSourceInfo(
            path=path,
            family_ids=tuple(all_fams),
            roles=frozenset(all_roles),
            title_ids=tuple(all_tids),
            package_count=total_pkgs,
            platform=plat,
        )

    return None


def _source_group_sort_key(info: SwitchSourceInfo) -> tuple[int, str]:
    """Order sources within a Switch family group so BASE arrives first, then UPDATE, then DLC."""
    if SwitchContentRole.BASE in info.roles:
        rank = 0
    elif SwitchContentRole.UPDATE in info.roles:
        rank = 1
    elif SwitchContentRole.DLC in info.roles:
        rank = 2
    else:
        rank = 3
    return (rank, info.path.name.lower())


def group_candidates_with_switch_families(
    candidates: list[Path],
    config: PipelineConfig,
) -> list[list[Path]]:
    """
    Partition top-level candidates into execution batches, coalescing separate Switch archives,
    loose `.nsp`/`.xci` files, or folders that share the same Horizon OS `primary_family_id`.
    """
    from src.identifier import sanitize_rom_stem

    probed: dict[Path, SwitchSourceInfo | None] = {}
    family_buckets: dict[str, list[SwitchSourceInfo]] = {}

    for cand in candidates:
        resolved = cand.expanduser().resolve()
        info = probe_switch_source(resolved, config)
        probed[cand] = info
        if info is not None and info.primary_family_id is not None:
            family_buckets.setdefault(info.primary_family_id, []).append(info)

    # Secondary multi-family DLC/bonus association: e.g. a DLC archive containing both
    # game DLCs (`01005EA01C0FC000`) and a standalone Digital Art Book app (`010021301E9A4000`).
    # When exactly one of its family_ids matches an active family bucket in the same drop,
    # coalesce it into that family bucket so Base + Update + DLCs merge in one pass!
    for cand, info in list(probed.items()):
        if info is None or info.primary_family_id is not None or len(info.family_ids) <= 1:
            continue
        matching_fams = [f for f in info.family_ids if f in family_buckets]
        if len(matching_fams) == 1:
            target_fam = matching_fams[0]
            augmented = SwitchSourceInfo(
                path=info.path,
                family_ids=(target_fam,),
                roles=info.roles,
                title_ids=info.title_ids,
                package_count=info.package_count,
                platform=info.platform,
            )
            probed[cand] = augmented
            family_buckets[target_fam].append(augmented)

    # Secondary title-stem association: if a candidate is a valid Switch archive/file that lacked TitleIDs,
    # match it with an existing family bucket whose members share the same clean game stem!
    for cand, info in list(probed.items()):
        # Hard veto: NEVER title-match a candidate that already has known family_ids!
        if info is None or info.primary_family_id is not None or info.family_ids:
            continue
        raw_cand_name = cand.name if cand.is_dir() else strip_archive_suffixes(cand.name)
        cand_stem = sanitize_rom_stem(raw_cand_name).lower()
        cand_key = _normalize_switch_title_key(raw_cand_name)
        if not cand_stem and not cand_key:
            continue
        for fam_id, bucket_members in family_buckets.items():
            # Never cross-match Switch 1 (`01...`) and Switch 2 (`04...`) by title stem
            if bucket_members and bucket_members[0].platform != info.platform:
                continue
            matched = False
            for m in bucket_members:
                m_raw = m.path.name if m.path.is_dir() else strip_archive_suffixes(m.path.name)
                if sanitize_rom_stem(m_raw).lower() == cand_stem:
                    matched = True
                    break
                if cand_key and _normalize_switch_title_key(m_raw) == cand_key:
                    matched = True
                    break
            if matched:
                augmented = SwitchSourceInfo(
                    path=info.path,
                    family_ids=(fam_id,),
                    roles=info.roles or frozenset({SwitchContentRole.BASE}),
                    title_ids=info.title_ids or (fam_id,),
                    package_count=info.package_count,
                    platform=bucket_members[0].platform,
                )
                probed[cand] = augmented
                family_buckets[fam_id].append(augmented)
                break

    emitted_families: set[str] = set()
    batches: list[list[Path]] = []

    for cand in candidates:
        info = probed[cand]
        fam = info.primary_family_id if info is not None else None
        if fam is None:
            batches.append([cand])
            continue
        if fam in emitted_families:
            continue
        emitted_families.add(fam)
        sorted_members = sorted(family_buckets[fam], key=_source_group_sort_key)
        batches.append([m.path for m in sorted_members])

    return batches


@functools.lru_cache(maxsize=64)
def _find_nas_switch_family_files_cached(
    switch_dir: Path,
    dir_signature: tuple[tuple[str, int, int], ...],
    family_id: str,
    clean_hint: str | None,
    seven_zip_bin: Path | None,
    keys_path: Path | None = None,
) -> tuple[Path | None, tuple[Path, ...]]:
    """
    Bounded cache (`maxsize=64`) for NAS Switch family lookup keyed on directory entry
    `(name, mtime_ns, size)` tuples so 24/7 watch polling never re-opens unchanged NAS files.
    """
    from src.identifier import sanitize_rom_stem

    matching: list[Path] = []
    base_donors: list[tuple[Path, int]] = []

    norm_hint = _normalize_switch_title_key(clean_hint) if clean_hint else ""
    for fname, mtime_ns, size in dir_signature:
        entry = switch_dir / fname
        info = _probe_switch_file_cached(entry.resolve(), mtime_ns, size, seven_zip_bin, keys_path)
        # Hard veto: NEVER title-match a NAS file that has a known, different family_id!
        if info is not None and info.family_ids and family_id not in info.family_ids:
            continue
        is_fam_match = info is not None and family_id in info.family_ids
        entry_clean = sanitize_rom_stem(entry.stem).lower()
        is_title_match = clean_hint is not None and (
            entry_clean == clean_hint
            or (bool(norm_hint) and _normalize_switch_title_key(entry.stem) == norm_hint)
        )

        if not is_fam_match and not is_title_match:
            continue

        matching.append(entry)
        has_base_role = info.has_base if info is not None else (entry.suffix.lower() in (".xci", ".nsp"))
        if has_base_role:
            base_donors.append((entry, size))

    if not base_donors:
        return None, tuple(matching)

    # Prefer `.nup` / `.xci` (already merged container) -> highest version -> largest file size
    base_donors.sort(
        key=lambda item: (
            0 if item[0].suffix.lower() in (".nup", ".xci") else 1,
            -parse_switch_version(item[0].name),
            -item[1],
        )
    )
    return base_donors[0][0], tuple(matching)


def find_nas_switch_family_files(
    switch_dir: Path,
    family_id: str,
    config: PipelineConfig,
    game_title_hint: str | None = None,
) -> tuple[Path | None, list[Path]]:
    """
    Search top-level `switch_dir` on the NAS for existing files belonging to `family_id`.

    Returns `(best_base_donor_or_none, all_matching_family_files)`.
    Prefers an existing `.xci` containing `BASE` (so previously merged DLCs/updates carry forward
    when applying a newer update or extra DLC), falling back to a Base `.nsp`/`.nsz`/`.xcz`.
    """
    from src.identifier import sanitize_rom_stem

    if not switch_dir.is_dir():
        return None, []

    file_tuples: list[tuple[str, int, int]] = []
    try:
        with os.scandir(switch_dir) as it:
            for de in it:
                if is_syncthing_temp(de.name):
                    continue
                dot = de.name.rfind(".")
                ext = de.name[dot:].lower() if dot > 0 else ""
                if ext not in SWITCH_PACKAGE_EXTENSIONS:
                    continue
                try:
                    if not de.is_file():
                        continue
                    st = de.stat()
                except OSError:
                    continue
                file_tuples.append((de.name, st.st_mtime_ns, st.st_size))
    except OSError:
        return None, []

    dir_signature = tuple(sorted(file_tuples, key=lambda item: item[0].lower()))
    clean_hint = (
        sanitize_rom_stem(game_title_hint).lower()
        if game_title_hint is not None
        else None
    )
    sw_keys = config.binaries.squirrel_keys
    resolved_keys = sw_keys.resolve() if sw_keys is not None and sw_keys.is_file() else None
    donor, matching_tuple = _find_nas_switch_family_files_cached(
        switch_dir,
        dir_signature,
        family_id,
        clean_hint,
        config.binaries.seven_zip,
        resolved_keys,
    )
    return donor, list(matching_tuple)
