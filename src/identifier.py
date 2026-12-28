"""Console identification via unambiguous extensions, descriptor parsing, and binary magic sniffing."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import functools
import re
import shlex
import struct
from pathlib import Path
import subprocess
import tempfile
from typing import BinaryIO
import xml.etree.ElementTree as ET
import zipfile
import zlib

from src.archive_handler import is_archive, is_secondary_multipart_volume
from src.binary_headers import (
    BinaryHeaderMatch,
    CorruptDownload,
    OpticalMetadata,
    STRICT_MAGIC_EXTENSIONS,
    parse_dreamcast_metadata,
    parse_gc_wii_metadata,
    parse_pbp_metadata,
    parse_psp_sfo_metadata,
    parse_saturn_metadata,
    parse_sfo_bytes,
    parse_system_cnf_metadata,
    read_iso9660_file,
    sniff_binary_header,
    sniff_corrupt_or_html,
)
from src.constants import (
    IGNORED_SIDECAR_EXTENSIONS,
    PS3_DKEY_EXTENSIONS,
    is_ignored_metadata_file,
    is_ignored_sidecar_file,
)
from src.ctr_decrypt import inspect_3ds_header, inspect_cia_header
from src.models import DetectionMethod, IdentificationResult
from src.ps3_decrypt import is_ps3_iso_encrypted, is_valid_dkey_file
from src.runner import run_capture
from src.nup_format import (
    NUP_MAGIC,
    NupError,
    inspect_nup_file,
    inspect_plaintext_nsp,
)
from src.switch_bundler import (
    classify_switch_title_id,
    extract_switch_title_ids_from_file,
    extract_title_ids_from_name,
    extract_title_ids_from_pfs0_bytes,
    is_switch2_title_id,
    switch_package_sort_key,
)
from src.stfs import STFS_MAGICS, inspect_stfs
from src.xdvdfs import XEX2_MAGIC, inspect_xdvdfs_stream

# Unambiguous single-system file extensions (Tier-4 fallback when Tier-1 magic is absent)
UNAMBIGUOUS_EXTENSION_MAP: dict[str, str] = {
    # Nintendo handhelds
    ".gb": "gb",
    ".sgb": "gb",
    ".gbc": "gbc",
    ".cgb": "gbc",
    ".vb": "virtualboy",
    ".vboy": "virtualboy",
    ".gba": "gba",
    ".agb": "gba",
    ".nds": "nds",
    ".dsi": "nds",
    ".ids": "nds",
    ".srl": "nds",
    ".3ds": "3ds",
    ".cci": "3ds",
    ".zcci": "3ds",
    ".cxi": "3ds",
    ".cfa": "3ds",
    ".3dsx": "3ds",
    ".cia": "3ds",
    # Nintendo consoles
    ".nes": "nes",
    ".fds": "nes",
    ".unf": "nes",
    ".unif": "nes",
    ".sfc": "snes",
    ".smc": "snes",
    ".fig": "snes",
    ".swc": "snes",
    ".n64": "n64",
    ".z64": "n64",
    ".v64": "n64",
    ".ndd": "n64",
    ".gcm": "gc",
    ".wbfs": "wii",
    ".wad": "wii",
    # Nintendo Wii U
    ".wua": "wiiu",
    ".wux": "wiiu",
    ".wud": "wiiu",
    ".wuhb": "wiiu",
    # Nintendo Switch & Switch 2
    ".nsp": "switch",
    ".xci": "switch",
    ".nsz": "switch",
    ".xcz": "switch",
    ".nup": "switch2",
    # Sega cartridges & handhelds
    ".md": "genesis",
    ".gen": "genesis",
    ".smd": "genesis",
    ".32x": "sega32x",
    ".sms": "sms",
    ".gg": "gamegear",
    ".sg": "sg1000",
    # NEC / SNK / Bandai handhelds & cartridges
    ".pce": "pcengine",
    ".sgx": "pcengine",
    ".ngp": "ngp",
    ".ngc": "ngpc",
    ".ws": "wonderswan",
    ".wsc": "wonderswancolor",
    # Atari / Classic consoles & home computers
    ".a26": "atari2600",
    ".a52": "atari5200",
    ".a78": "atari7800",
    ".lnx": "lynx",
    ".lyx": "lynx",
    ".j64": "jaguar",
    ".jag": "jaguar",
    ".col": "colecovision",
    ".mx1": "msx",
    ".mx2": "msx",
    ".vec": "vectrex",
    # Sony PS Vita
    ".vpk": "psvita",
    ".dpt": "psvita",
    # Sega Dreamcast descriptor
    ".gdi": "dreamcast",
}

SWITCH_EXTENSIONS: frozenset[str] = frozenset({".nsp", ".xci", ".nsz", ".xcz", ".nup"})
COMPRESSED_SWITCH_EXTENSIONS: frozenset[str] = frozenset({".nsz", ".xcz"})

# Extensions requiring binary magic / header inspection
AMBIGUOUS_DISC_EXTENSIONS: frozenset[str] = frozenset({
    ".iso", ".bin", ".img", ".mdf", ".raw", ".ciso", ".cso", ".zso",
    ".rvz", ".wia", ".gcz", ".pbp", ".chd", ".pkg", ".cdi",
})

# Binary Magic Constants
GC_MAGIC = b"\xc2\x33\x9f\x3d"     # Offset 0x1C (GameCube)
WII_MAGIC = b"\x5d\x1c\x9e\xa3"    # Offset 0x18 (Wii)
CD_SYNC_PATTERN = b"\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00"

_BOOT2_RE = re.compile(rb"\bBOOT2\s*=", re.IGNORECASE)
_BOOT1_RE = re.compile(rb"\bBOOT\s*=", re.IGNORECASE)
_CUE_FILE_RE = re.compile(r"""^\s*FILE\s+(?:"([^"]+)"|'([^']+)'|(\S+))\s+(\S+)""", re.IGNORECASE)
_CUE_TRACK_RE = re.compile(r"^\s*TRACK\s+(\d+)\s+(\S+)", re.IGNORECASE)
_CUE_INDEX_RE = re.compile(r"^\s*INDEX\s+(\d+)\s+(\d+):(\d+):(\d+)", re.IGNORECASE)
_CHD_META_TRACK_RE = re.compile(r"\bTRACK:(\d+)\b", re.IGNORECASE)
_CHD_META_TYPE_RE = re.compile(r"\bTYPE:(\S+)", re.IGNORECASE)
_CHD_META_FRAMES_RE = re.compile(r"\bFRAMES:(\d+)\b", re.IGNORECASE)
_CHD_META_PREGAP_RE = re.compile(r"\bPREGAP:(\d+)\b", re.IGNORECASE)
_CHD_META_PGTYPE_RE = re.compile(r"\bPGTYPE:(\S+)", re.IGNORECASE)

# ROM-site domain watermarks, e.g. `(axekin.com)`, `[romsfun.co]`, `- www.site.cc -`, `by ROMsHub`,
# or leading `axekin.com Gear Solid`
_PROMO_TLD_PATTERN = (
    r"(?:com|net|org|co|cc|ru|gg|io|me|info|xyz|to|is|ws|pw|de|fr|es|it|nl|pl|br|uk|us|ca|jp|kr|cn|in|"
    r"tv|vg|li|la|st|sh|rip|fun|games|roms|site|online|download|zone|club|land|world|top|pro|space|"
    r"link|click|work|live)"
)
_PROMO_TAG_RE = re.compile(
    rf"[\s_]*[\(\[]\s*(?:https?://)?(?:www\.)?[a-z0-9\-]{{3,}}\.{_PROMO_TLD_PATTERN}\b[^\)\]]*[\)\]]",
    re.IGNORECASE,
)
_LEADING_DOMAIN_RE = re.compile(
    rf"^(?:https?://)?(?:www\.)?[a-z0-9\-]{{3,}}\.{_PROMO_TLD_PATTERN}\b(?:/[^\s]*)?[\s_\-]*",
    re.IGNORECASE,
)
_TRAILING_DOMAIN_RE = re.compile(
    rf"[\s_]*[-–—|_]+\s*(?:https?://)?(?:www\.)?[a-z0-9\-]{{3,}}\.{_PROMO_TLD_PATTERN}\b(?:/[^\s]*)?(?:[\s_]*[-–—|_]+)?\s*$",
    re.IGNORECASE,
)
_TRAILING_BY_SITE_RE = re.compile(
    rf"(?:[\s_]*[-–—|_]+[\s_]*|[\s_]+)by\s+"
    rf"(?:(?:https?://)?(?:www\.)?[a-z0-9\-]{{3,}}\.{_PROMO_TLD_PATTERN}\b(?:/[^\s]*)?"
    rf"|(?:romshub|romsfun|romspedia|romsmania|coolrom|coolroms|vimm(?:'s\s+lair)?|myrient|"
    rf"cdromance|wowroms|emuparadise|retrostic|emulatorgames|romsgames|gamulator|hexrom|"
    rf"edgeemu|romulation|nicoblog|ziperto|nsw2u|nxbrew|axekin)\b)\s*$",
    re.IGNORECASE,
)
_STAGING_DIR_NAME_RE = re.compile(
    r"^(?:job_|_inspect_|src_|_preview|patched$|\.staging$)",
    re.IGNORECASE,
)
_TAG_SPLIT_RE = re.compile(r"\s*[\(\[]")


def _strip_promo_watermarks(text: str) -> str:
    """Strip bracketed/parenthesized domain tags and trailing unbracketed site watermarks."""
    cleaned = _PROMO_TAG_RE.sub("", text)
    while True:
        updated = _TRAILING_BY_SITE_RE.sub("", cleaned)
        updated = _TRAILING_DOMAIN_RE.sub("", updated)
        if updated == cleaned:
            break
        cleaned = updated
    return re.sub(r"\s{2,}", " ", cleaned).strip(" -_")


def _split_title_and_tags(stem: str) -> tuple[str, str]:
    """Split `'Metal Gear Solid (Europe) (Disc 1)'` -> `('Metal Gear Solid', '(Europe) (Disc 1)')`."""
    m = _TAG_SPLIT_RE.search(stem)
    if not m:
        return stem.strip(), ""
    return stem[: m.start()].strip(), stem[m.start() :].strip()


def sanitize_rom_stem(raw_stem: str, companion_paths: tuple[Path, ...] = ()) -> str:
    """
    Clean ROM-site promo watermarks and repair domain-clobbered `.cue` stems:
      - `'Gran Turismo (axekin.com)'` -> `'Gran Turismo'`
      - `'Castlevania (romsfun.co) - www.site.cc -'` -> `'Castlevania'`
      - `'axekin.com Gear Solid (Europe) (Disc 1)'` + companion `'Metal Gear Solid (axekin.com) (Disc 1).bin'`
        -> `'Metal Gear Solid (Europe) (Disc 1)'`
    """
    cleaned = _strip_promo_watermarks(raw_stem)

    lead_match = _LEADING_DOMAIN_RE.match(cleaned)
    if lead_match:
        remainder = cleaned[lead_match.end() :].strip()
        rem_title, rem_tags = _split_title_and_tags(remainder)

        donor_candidates: list[str] = [c.stem for c in companion_paths]
        if companion_paths:
            parent_name = companion_paths[0].parent.name
            if parent_name and not _STAGING_DIR_NAME_RE.match(parent_name):
                donor_candidates.append(parent_name)

        reconstructed: str | None = None
        for raw_donor in donor_candidates:
            if _STAGING_DIR_NAME_RE.match(raw_donor):
                continue
            donor_clean = _strip_promo_watermarks(raw_donor)
            if _LEADING_DOMAIN_RE.match(donor_clean):
                continue
            donor_title, _ = _split_title_and_tags(donor_clean)
            if not donor_title:
                continue
            if rem_title and donor_title.lower().endswith(rem_title.lower()):
                reconstructed = f"{donor_title} {rem_tags}".strip()
                break
            if reconstructed is None:
                reconstructed = f"{donor_title} {rem_tags}".strip()

        if reconstructed:
            cleaned = reconstructed
        elif remainder:
            cleaned = remainder

    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned or raw_stem


_DISC_WORD_TO_NUM: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
}
_DISC_LETTER_TO_NUM: dict[str, int] = {
    "a": 1,
    "b": 2,
    "c": 3,
    "d": 4,
    "e": 5,
    "f": 6,
    "g": 7,
    "h": 8,
}

_DISC_LABEL_PAT = r"(?:disc|disk|cd|dvd|gd|side)"
_DISC_VAL_PAT = r"(?:[\s\-_]*0*(\d+)|[\s\-_]+(one|two|three|four|five|six|seven|eight)|[\s\-_]+([a-h]))"
_DISC_OF_PAT = r"(?:\s*of\s*(?:\d+|one|two|three|four|five|six|seven|eight|[a-h]))?"

# Matches `(Disc 1)`, `(Disk 02)`, `(Disc A)`, `(Side B)`, `(DVD 1)`, `(GD 2)`, `(Disc One)`,
# `[CD 1]`, `- Disc 1 of 4`, `CD-1`, etc.
_MULTIDISC_TOKEN_RE = re.compile(
    rf"[\s\-_]*(?:"
    rf"\(\s*{_DISC_LABEL_PAT}{_DISC_VAL_PAT}{_DISC_OF_PAT}\s*\)"
    rf"|\[\s*{_DISC_LABEL_PAT}{_DISC_VAL_PAT}{_DISC_OF_PAT}\s*\]"
    rf"|(?:^|[\s\-_]){_DISC_LABEL_PAT}{_DISC_VAL_PAT}{_DISC_OF_PAT}(?=$|[\s\-_\(\[])"
    rf")",
    re.IGNORECASE,
)

# Standalone folder-name disc token (e.g. `CD1`, `Disc 2`, `Side B`, `DVD 1`, `Disc One`)
_STANDALONE_DISC_FOLDER_RE = re.compile(
    rf"^\s*[\(\[]?\s*{_DISC_LABEL_PAT}{_DISC_VAL_PAT}{_DISC_OF_PAT}\s*[\)\]]?\s*$",
    re.IGNORECASE,
)

# Disc-specific parenthetical subtitles stripped from `base_title` for `.pbp`/`.m3u` grouping
# while preserved on individual `_discs/` `.chd`/`.rvz` filenames.
_DISC_SPECIFIC_TAG_RE = re.compile(
    r"[\s_]*[\(\[]\s*(?:"
    r"leon|claire|"
    r"arcade\s+mode|simulation\s+mode|"
    r"arcade\s+disc|evolution\s+disc|"
    r"gdi(?:\s+disc)?|nod(?:\s+disc)?|"
    r"allies|soviet|allied\s+disc|soviet\s+disc|"
    r"install\s+disc|play\s+disc|bonus\s+disc|special\s+disc|game\s+disc|data\s+disc|movie\s+disc"
    r")\s*[\)\]]",
    re.IGNORECASE,
)


def _decode_disc_number(
    num_str: str | None,
    word_str: str | None,
    letter_str: str | None,
) -> int | None:
    if num_str:
        val = int(num_str)
        return val if val > 0 else None
    if word_str:
        return _DISC_WORD_TO_NUM.get(word_str.lower())
    if letter_str:
        return _DISC_LETTER_TO_NUM.get(letter_str.lower())
    return None


def parse_disc_token_only(folder_or_token: str) -> int | None:
    """Return disc number if `folder_or_token` is a standalone disc marker (`CD1`, `Disc 2`, `Side B`)."""
    m = _STANDALONE_DISC_FOLDER_RE.match(folder_or_token)
    if not m:
        return None
    return _decode_disc_number(m.group(1), m.group(2), m.group(3))


def extract_folder_disc_number(file_path: Path, stop_dir: Path | None = None) -> int | None:
    """Walk parent directories of `file_path` (stopping at `stop_dir`/staging) for a `CD1`/`Disc 2` folder."""
    stop_resolved = stop_dir.resolve() if stop_dir is not None else None
    cur = file_path.parent
    for _ in range(4):
        if stop_resolved is not None:
            try:
                if cur.resolve() == stop_resolved:
                    break
            except OSError:
                pass
        name = cur.name
        if not name or _STAGING_DIR_NAME_RE.match(name):
            break
        num = parse_disc_token_only(name)
        if num is not None:
            return num
        if cur.parent == cur:
            break
        cur = cur.parent
    return None


def parse_multidisc_info(stem: str) -> tuple[str, int] | None:
    """
    If `stem` contains a multi-disc marker (`(Disc 1)`, `(Disc A)`, `(Side B)`, `(DVD 2)`,
    `(GD 1)`, `(Disc One)`, `CD2`, etc.), return `(clean_base_title, disc_number)`.
    Strips known disc-specific subtitle tags (`(Leon)`, `(Claire)`, `(Arcade Disc)`, etc.)
    when computing `clean_base_title`. Otherwise return `None`.
    """
    match = _MULTIDISC_TOKEN_RE.search(stem)
    if not match:
        return None

    disc_num = (
        _decode_disc_number(match.group(1), match.group(2), match.group(3))
        or _decode_disc_number(match.group(4), match.group(5), match.group(6))
        or _decode_disc_number(match.group(7), match.group(8), match.group(9))
    )
    if disc_num is None:
        return None

    # Strip the matched disc token while preserving surrounding region/revision tags
    cleaned = (stem[: match.start()] + " " + stem[match.end() :]).strip()
    cleaned = _DISC_SPECIFIC_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -_")
    if not cleaned:
        return None
    return cleaned, disc_num


class TruncatedPreviewError(RuntimeError):
    """Raised when an archive preview slice is shorter than a required high-LBA seek."""


class SectorReader:
    """
    Abstraction over cooked 2048-byte `.iso` images and raw 2352/2336-byte `.bin` tracks.

    Automatically detects sector size and user-data payload offset so callers can
    read logical 2048-byte sectors by LBA regardless of Mode 1 vs Mode 2 XA framing.
    Supports an optional `base_byte_offset` for sniffing tracks embedded inside a
    single-`.bin` multi-track image.
    """

    def __init__(
        self,
        fh: BinaryIO,
        actual_file_size: int,
        logical_file_size: int,
        base_byte_offset: int = 0,
    ) -> None:
        self.fh = fh
        self.actual_file_size = actual_file_size
        self.logical_file_size = logical_file_size
        self.base_byte_offset = max(0, base_byte_offset)
        self.sector_size, self.data_offset, self.has_iso9660_pvd, self.pvd_lba = self._detect_geometry()

    def _read_at(self, offset: int, length: int) -> bytes:
        if offset < 0:
            return b""
        if offset >= self.actual_file_size:
            if self.logical_file_size > self.actual_file_size and offset < self.logical_file_size:
                raise TruncatedPreviewError(
                    f"Seek offset {offset} exceeds preview buffer ({self.actual_file_size} bytes)"
                )
            return b""
        self.fh.seek(offset)
        return self.fh.read(length)

    def _detect_geometry(self) -> tuple[int, int, bool, int]:
        # 1. Check Sectors 16..31 for ISO9660 Primary Volume Descriptor (`\x01CD001`)
        candidates = (
            (2048, 0),   # Standard cooked .iso (0x8000)
            (2352, 24),  # Raw CD Mode 2 XA Form 1 .bin (0x9318 — PS1 / PS2 CD)
            (2352, 16),  # Raw CD Mode 1 .bin (0x9310 — Saturn / Sega CD / Dreamcast)
            (2448, 24),  # CHD raw CD frame (2352B sector + 96B subchannel, Mode 2 XA)
            (2448, 16),  # CHD raw CD frame (2352B sector + 96B subchannel, Mode 1)
            (2448, 0),   # CHD cooked Mode 1 CD frame (2048B data + padding + 96B subchannel)
            (2336, 8),   # Sectorless-sync Mode 2 .bin
        )
        # Fast pass on Sector 16; if a Boot Record (`\x00CD001`) or other descriptor sits at 16,
        # immediately scan Sectors 17..31 for the Primary Volume Descriptor (`\x01CD001`).
        for sec_size, data_off in candidates:
            pvd_pos = self.base_byte_offset + 16 * sec_size + data_off
            sig = self._read_at(pvd_pos, 6)
            if sig == b"\x01CD001":
                return sec_size, data_off, True, 16
            if len(sig) == 6 and sig[1:6] == b"CD001":
                for lba in range(17, 32):
                    pos = self.base_byte_offset + lba * sec_size + data_off
                    if self._read_at(pos, 6) == b"\x01CD001":
                        return sec_size, data_off, True, lba

        # Secondary scan across Sectors 17..31 in case Sector 16 was empty/non-standard
        for sec_size, data_off in candidates:
            for lba in range(17, 32):
                pos = self.base_byte_offset + lba * sec_size + data_off
                if self._read_at(pos, 6) == b"\x01CD001":
                    return sec_size, data_off, True, lba

        # 2. Check Sector 0 for raw 2352-byte CD sync header even if non-ISO9660
        head = self._read_at(self.base_byte_offset, 16)
        if len(head) == 16 and head[:12] == CD_SYNC_PATTERN:
            mode = head[15]
            return 2352, (24 if mode == 2 else 16), False, 16

        return 2048, 0, False, 16

    def read_raw(self, offset: int, length: int) -> bytes:
        return self._read_at(self.base_byte_offset + offset, length)

    def read_sector(self, lba: int) -> bytes:
        pos = self.base_byte_offset + lba * self.sector_size + self.data_offset
        return self._read_at(pos, 2048)

    def read_logical_bytes(self, start_lba: int, byte_length: int) -> bytes:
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


def _shares_meaningful_title_words(stem_a: str, stem_b: str) -> bool:
    """Return True if two ROM stems share at least one >=3-char title word (ignoring tags/domains)."""
    clean_a, _ = _split_title_and_tags(sanitize_rom_stem(stem_a))
    clean_b, _ = _split_title_and_tags(sanitize_rom_stem(stem_b))
    words_a = {w for w in re.findall(r"[a-z0-9]{3,}", clean_a.lower())}
    words_b = {w for w in re.findall(r"[a-z0-9]{3,}", clean_b.lower())}
    return bool(words_a & words_b)


def _find_case_insensitive_file(directory: Path, target_name: str) -> Path | None:
    """
    Resolve track filename inside `directory`:
      1. Exact file match (`directory / clean_name`).
      2. Case-insensitive match (for Linux compatibility when cues use Windows casing).
      3. Sanitized stem match (recovering from ROM-site watermark scripts, tag reordering, and double spaces).
      4. Track-number + title-sharing match (e.g. `(Track 01)` in both stems).
    """
    clean_name = target_name.replace("\\", "/").rsplit("/", 1)[-1]
    direct = directory / clean_name
    if direct.is_file():
        return direct
    lower_goal = clean_name.lower()
    try:
        children = [p for p in directory.iterdir() if p.is_file()]
    except OSError:
        return None

    # Pass 1: Case-insensitive match
    for child in children:
        if child.name.lower() == lower_goal:
            return child

    # Pass 2: Sanitized stem match (removes promo tags like (axekin.com), collapses spaces)
    target_path = Path(clean_name)
    target_ext = target_path.suffix.lower()
    clean_target_stem = sanitize_rom_stem(target_path.stem).lower()
    for child in children:
        if child.suffix.lower() == target_ext:
            if sanitize_rom_stem(child.stem).lower() == clean_target_stem:
                return child

    # Pass 3: Track number + title match
    track_m = re.search(r"\btrack\s*0*(\d+)\b", clean_name, re.IGNORECASE)
    if track_m:
        target_track_num = int(track_m.group(1))
        for child in children:
            if child.suffix.lower() == target_ext:
                child_track_m = re.search(r"\btrack\s*0*(\d+)\b", child.name, re.IGNORECASE)
                if child_track_m and int(child_track_m.group(1)) == target_track_num:
                    if _shares_meaningful_title_words(target_path.stem, child.stem):
                        return child

    return None


@dataclass(frozen=True, slots=True)
class CueTrack:
    """Structured track descriptor parsed from a `.cue` or `.gdi` disc sheet."""

    path: Path
    track_num: int
    mode: str
    index01_lba: int
    byte_offset: int

    @property
    def is_audio(self) -> bool:
        """True if this track is a Redbook CD-DA audio track rather than a data track."""
        return self.mode.upper().startswith("AUDIO")


def _sector_size_from_cue_mode(mode: str) -> int:
    m = re.search(r"/(\d+)$", mode.strip())
    if m:
        val = int(m.group(1))
        if val > 0:
            return val
    return 2352


def parse_cue_sheet(cue_path: Path) -> list[CueTrack]:
    """
    Parse a `.cue` sheet into structured `CueTrack` entries preserving track number,
    mode (`MODE1/2352`, `MODE2/2352`, `AUDIO`, etc.), `INDEX 01` LBA, and byte offset
    within the track's backing `.bin`/`.img` file.

    Includes automatic recovery for single-track and multi-track `.cue` files whose internal
    `FILE` names were desynced from actual `.bin` filenames on disk.
    """
    try:
        text = cue_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []

    # Each block: [raw_name, resolved_path_or_none, list_of_track_dicts]
    file_blocks: list[list] = []
    current_block: list | None = None
    current_track: dict | None = None

    for line in text.splitlines():
        file_m = _CUE_FILE_RE.match(line)
        if file_m:
            raw_name = file_m.group(1) or file_m.group(2) or file_m.group(3)
            if not raw_name:
                continue
            resolved = _find_case_insensitive_file(cue_path.parent, raw_name)
            current_block = [raw_name, resolved, []]
            file_blocks.append(current_block)
            current_track = None
            continue

        if current_block is None:
            continue

        trk_m = _CUE_TRACK_RE.match(line)
        if trk_m:
            current_track = {
                "track_num": int(trk_m.group(1)),
                "mode": trk_m.group(2).upper(),
                "index01_lba": None,
                "first_index_lba": None,
            }
            current_block[2].append(current_track)
            continue

        idx_m = _CUE_INDEX_RE.match(line)
        if idx_m and current_track is not None:
            idx_num = int(idx_m.group(1))
            mm, ss, ff = int(idx_m.group(2)), int(idx_m.group(3)), int(idx_m.group(4))
            lba = (mm * 60 + ss) * 75 + ff
            if current_track["first_index_lba"] is None:
                current_track["first_index_lba"] = lba
            if idx_num == 1:
                current_track["index01_lba"] = lba

    # Fallback 1: Desynced single-FILE `.cue` sheets
    if len(file_blocks) == 1 and file_blocks[0][1] is None:
        cue_dir = cue_path.parent
        recovered: Path | None = None
        # 1. Exact stem match (`<cue_stem>.bin` / `.img` / `.raw`)
        for track_ext in (".bin", ".img", ".raw"):
            same_stem = _find_case_insensitive_file(cue_dir, f"{cue_path.stem}{track_ext}")
            if same_stem is not None:
                recovered = same_stem
                break

        # 2. Sole binary track in the same folder -> resolve unconditionally even if names differ
        if recovered is None:
            try:
                bin_siblings = [
                    p for p in cue_dir.iterdir()
                    if p.is_file() and p.suffix.lower() in (".bin", ".img", ".raw")
                ]
            except OSError:
                bin_siblings = []
            if len(bin_siblings) == 1:
                recovered = bin_siblings[0]

        if recovered is not None:
            file_blocks[0][1] = recovered

    # Fallback 2: Desynced multi-track `.cue` sheets where count matches available binary tracks
    if file_blocks and any(b[1] is None for b in file_blocks):
        cue_dir = cue_path.parent
        try:
            bin_siblings = [
                p for p in cue_dir.iterdir()
                if p.is_file() and p.suffix.lower() in (".bin", ".img", ".raw", ".iso")
            ]
        except OSError:
            bin_siblings = []

        if len(bin_siblings) == len(file_blocks):
            if all(_shares_meaningful_title_words(cue_path.stem, b.stem) for b in bin_siblings):
                def _track_sort_key(p: Path) -> tuple[int, str]:
                    m = re.search(r"\btrack\s*0*(\d+)\b", p.name, re.IGNORECASE)
                    if m:
                        return (int(m.group(1)), p.name.lower())
                    return (9999, p.name.lower())

                sorted_bins = sorted(bin_siblings, key=_track_sort_key)
                for blk, bin_path in zip(file_blocks, sorted_bins):
                    blk[1] = bin_path

    cue_tracks: list[CueTrack] = []
    fallback_track_num = 1
    for _raw_name, resolved_path, trk_specs in file_blocks:
        if resolved_path is None:
            fallback_track_num += max(1, len(trk_specs))
            continue
        if not trk_specs:
            cue_tracks.append(
                CueTrack(
                    path=resolved_path,
                    track_num=fallback_track_num,
                    mode="MODE1/2352",
                    index01_lba=0,
                    byte_offset=0,
                )
            )
            fallback_track_num += 1
            continue

        # Determine file's sector size from its tracks (mixed-mode single-BIN tracks share 2352B)
        first_spec = trk_specs[0]
        base_lba = (
            first_spec["first_index_lba"]
            if first_spec["first_index_lba"] is not None
            else (first_spec["index01_lba"] or 0)
        )
        # If first track starts at 00:00:00 (standard), `lba_delta == index01_lba`.
        # If a standalone track file starts at an absolute disc timestamp without INDEX 00,
        # subtracting `base_lba` keeps byte_offset relative to the file start.
        file_sector_size = _sector_size_from_cue_mode(first_spec["mode"])
        for spec in trk_specs:
            idx01 = spec["index01_lba"] if spec["index01_lba"] is not None else (spec["first_index_lba"] or 0)
            sec_size = _sector_size_from_cue_mode(spec["mode"]) if len(trk_specs) == 1 else file_sector_size
            lba_delta = max(0, idx01 - base_lba)
            cue_tracks.append(
                CueTrack(
                    path=resolved_path,
                    track_num=spec["track_num"],
                    mode=spec["mode"],
                    index01_lba=idx01,
                    byte_offset=lba_delta * sec_size,
                )
            )
            fallback_track_num = max(fallback_track_num + 1, spec["track_num"] + 1)

    return cue_tracks


def parse_cue_tracks(cue_path: Path) -> list[Path]:
    """
    Parse `FILE "..."` directives from a `.cue` sheet and return existing track paths in order.

    Includes automatic recovery for single-track and multi-track `.cue` files whose internal `FILE`
    names were desynced from actual `.bin` filenames on disk by ROM-site watermark scripts.
    """
    tracks: list[Path] = []
    seen: set[Path] = set()
    for trk in parse_cue_sheet(cue_path):
        if trk.path not in seen:
            seen.add(trk.path)
            tracks.append(trk.path)
    return tracks


def parse_gdi_sheet(gdi_path: Path) -> list[CueTrack]:
    """
    Parse a Sega Dreamcast `.gdi` descriptor into structured `CueTrack` entries.

    `.gdi` format: `<track_num> <lba> <type> <sector_size> <filename> <offset>`
    where `type == "4"` denotes a data track and `type == "0"` denotes an audio track.
    """
    tracks: list[CueTrack] = []
    try:
        lines = gdi_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return tracks

    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line or (idx == 0 and line.isdigit()):
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            parts = line.split()
        if len(parts) < 5:
            continue
        try:
            track_num = int(parts[0])
            lba = int(parts[1])
            track_type = parts[2].strip()
            sector_size = int(parts[3])
            byte_offset = int(parts[5]) if len(parts) >= 6 else 0
        except ValueError:
            continue
        track_name = parts[4]
        resolved = _find_case_insensitive_file(gdi_path.parent, track_name)
        if resolved is None:
            continue
        mode = f"MODE1/{sector_size}" if track_type == "4" else "AUDIO"
        tracks.append(
            CueTrack(
                path=resolved,
                track_num=track_num,
                mode=mode,
                index01_lba=lba,
                byte_offset=max(0, byte_offset),
            )
        )
    return tracks


def parse_gdi_tracks(gdi_path: Path) -> list[Path]:
    """Parse track filenames from a Sega Dreamcast `.gdi` descriptor."""
    tracks: list[Path] = []
    seen: set[Path] = set()
    for trk in parse_gdi_sheet(gdi_path):
        if trk.path not in seen:
            seen.add(trk.path)
            tracks.append(trk.path)
    return tracks


def parse_mds_companions(mds_path: Path) -> list[Path]:
    """
    Resolve companion `.mdf` image file(s) for an Alcohol 120% `.mds` descriptor.
    Returns `[mdf_path]` (plus any split `.md0`/`.md1` parts if present), or `[]` if missing.
    """
    parent = mds_path.parent
    mdf = _find_case_insensitive_file(parent, f"{mds_path.stem}.mdf")
    if mdf is None:
        try:
            mdf_siblings = [p for p in parent.iterdir() if p.is_file() and p.suffix.lower() == ".mdf"]
        except OSError:
            mdf_siblings = []
        if len(mdf_siblings) == 1:
            mdf = mdf_siblings[0]
    if mdf is None:
        return []
    companions: list[Path] = [mdf.resolve()]
    for idx in range(10):
        part = _find_case_insensitive_file(parent, f"{mdf.stem}.md{idx}")
        if part is not None:
            companions.append(part.resolve())
    return list(dict.fromkeys(companions))


def parse_ccd_companions(ccd_path: Path) -> list[Path]:
    """
    Resolve companion `.img` data image and optional `.sub`/`.sbi`/`.lsd` sidecars
    for a CloneCD `.ccd` descriptor. Returns `[img_path, ...]` or `[]` if `.img` is missing.
    """
    parent = ccd_path.parent
    img = _find_case_insensitive_file(parent, f"{ccd_path.stem}.img")
    if img is None:
        try:
            img_siblings = [p for p in parent.iterdir() if p.is_file() and p.suffix.lower() == ".img"]
        except OSError:
            img_siblings = []
        if len(img_siblings) == 1:
            img = img_siblings[0]
    if img is None:
        return []

    companions: list[Path] = [img.resolve()]
    for ext in (".sub", ".sbi", ".lsd"):
        for base_stem in (ccd_path.stem, img.stem):
            sidecar = _find_case_insensitive_file(parent, f"{base_stem}{ext}")
            if sidecar is not None:
                companions.append(sidecar.resolve())
    return list(dict.fromkeys(companions))


def find_wbfs_split_companions(wbfs_path: Path) -> tuple[Path, ...]:
    """Locate FAT32-split `.wbf1`..`.wbf9` companion parts next to a Wii `.wbfs` file."""
    parent = wbfs_path.parent
    if not parent.is_dir():
        return ()
    found: list[Path] = []
    for idx in range(1, 10):
        part = _find_case_insensitive_file(parent, f"{wbfs_path.stem}.wbf{idx}")
        if part is not None and part.resolve() != wbfs_path.resolve():
            found.append(part.resolve())
        else:
            break
    return tuple(dict.fromkeys(found))


def find_cue_sidecar_companions(
    cue_path: Path,
    track_paths: tuple[Path, ...] = (),
) -> tuple[Path, ...]:
    """Find `.sbi`, `.lsd`, `.sub`, and `.ccd` sidecars paired with a `.cue` sheet."""
    parent_dir = cue_path.resolve().parent
    sbi_in_dir = (
        [f.resolve() for f in parent_dir.iterdir() if f.is_file() and f.suffix.lower() in (".sbi", ".lsd")]
        if parent_dir.is_dir()
        else []
    )
    candidates: list[Path] = []
    for side_ext in (".sbi", ".lsd", ".sub", ".ccd"):
        c_cue = _find_case_insensitive_file(parent_dir, f"{cue_path.stem}{side_ext}")
        if c_cue is not None:
            candidates.append(c_cue.resolve())
        for t in track_paths:
            c_trk = _find_case_insensitive_file(t.resolve().parent, f"{t.stem}{side_ext}")
            if c_trk is not None:
                candidates.append(c_trk.resolve())
    candidates.extend(sbi_in_dir)
    cue_res = cue_path.resolve()
    return tuple(dict.fromkeys(p for p in candidates if p.is_file() and p != cue_res))


def _check_3ds_encryption(file_path: Path) -> tuple[bool, str]:
    """
    Inspect Nintendo 3DS NCSD/NCCH binary header to check if the image is still encrypted.

    Returns `(is_encrypted, detail_reason)`.
    """
    is_enc, _, detail = inspect_3ds_header(file_path)
    return is_enc, detail


def _sniff_rvz_or_wia(fh: BinaryIO) -> tuple[str | None, str, OpticalMetadata]:
    """Identify already-compressed Dolphin `.rvz` / `.wia` files (`gc` vs `wii`)."""
    fh.seek(0)
    header = fh.read(0xD8)
    if len(header) < 0x78 or header[:4] not in (b"RVZ\x01", b"WIA\x01"):
        return None, "", OpticalMetadata()
    fmt = header[:3].decode("ascii")
    # `wia_disc_t` begins at 0x48: uint32_be disc_type (1 = GC, 2 = Wii), dhead[128] at 0x58
    disc_type = int.from_bytes(header[0x48:0x4C], "big")
    dhead = header[0x58:0xD8]
    meta = parse_gc_wii_metadata(dhead)
    if dhead[0x18:0x1C] == WII_MAGIC or disc_type == 2:
        return "wii", f"{fmt} container header (`disc_type=Wii`)", meta
    if dhead[0x1C:0x20] == GC_MAGIC or disc_type == 1:
        return "gc", f"{fmt} container header (`disc_type=GameCube`)", meta
    return None, "", OpticalMetadata()


def _sniff_gcz(fh: BinaryIO) -> tuple[str | None, str, OpticalMetadata]:
    """
    Identify Dolphin `.gcz` compressed GameCube/Wii disc images.

    Dolphin `GCZHeader` (`0x20` bytes, little-endian):
      - `0x00`: u32 magic (`0xB10BC001`)
      - `0x04`: u32 sub_type (`0=GC`, `1=Wii`)
      - `0x08`: u64 compressed_data_size
      - `0x10`: u64 data_size
      - `0x18`: u32 block_size
      - `0x1C`: u32 num_blocks
      - `0x20`: u64 offsets[num_blocks] (bit 63 = uncompressed; lower 63 bits = offset from data_start)
    """
    fh.seek(0)
    hdr = fh.read(0x20)
    if len(hdr) < 0x20:
        return None, "", OpticalMetadata()
    magic, sub_type, comp_data_size, data_size, block_size, num_blocks = struct.unpack(
        "<IIQQII", hdr
    )
    if magic != 0xB10BC001 or block_size == 0 or num_blocks == 0 or num_blocks > 10_000_000:
        return None, "", OpticalMetadata()

    dhead = b""
    off_bytes = fh.read(16 if num_blocks >= 2 else 8)
    if len(off_bytes) >= 8:
        raw_off0 = int.from_bytes(off_bytes[0:8], "little")
        is_uncompressed = bool(raw_off0 & (1 << 63))
        off0 = raw_off0 & ((1 << 63) - 1)
        data_start = 0x20 + num_blocks * 8 + num_blocks * 4
        try:
            fh.seek(data_start + off0)
            if is_uncompressed:
                dhead = fh.read(0x60)
            else:
                if num_blocks >= 2 and len(off_bytes) >= 16:
                    raw_off1 = int.from_bytes(off_bytes[8:16], "little")
                    off1 = raw_off1 & ((1 << 63) - 1)
                    comp_len = off1 - off0 if off1 > off0 else min(block_size + 1024, 65536)
                else:
                    comp_len = comp_data_size - off0 if comp_data_size > off0 else min(block_size + 1024, 65536)
                read_len = max(0x60, min(comp_len, 65536))
                comp_chunk = fh.read(read_len)
                if comp_chunk:
                    dhead = zlib.decompressobj().decompress(comp_chunk, 0x60)
        except (OSError, zlib.error):
            dhead = b""

    meta = parse_gc_wii_metadata(dhead)
    if len(dhead) >= 0x1C and dhead[0x18:0x1C] == WII_MAGIC:
        return "wii", "Dolphin GCZ container (Wii magic `0x5D1C9EA3` in block 0)", meta
    if len(dhead) >= 0x20 and dhead[0x1C:0x20] == GC_MAGIC:
        return "gc", "Dolphin GCZ container (GameCube magic `0xC2339F3D` in block 0)", meta

    if sub_type == 1 or data_size > 1_600_000_000:
        return "wii", f"Dolphin GCZ container header (`sub_type={sub_type}`, {data_size / (1024**3):.2f} GiB -> wii)", meta
    return "gc", f"Dolphin GCZ container header (`sub_type={sub_type}`, {data_size / (1024**3):.2f} GiB -> gc)", meta


def _sniff_ciso(fh: BinaryIO) -> tuple[str | None, str, OpticalMetadata]:
    """Identify Dolphin GameCube/Wii CISO containers (`0x8000` header)."""
    fh.seek(0)
    head = fh.read(0x8060)
    if len(head) < 32 or head[:4] != b"CISO":
        return None, "", OpticalMetadata()
    if len(head) >= 0x8020:
        dhead = head[0x8000:0x8060]
        meta = parse_gc_wii_metadata(dhead)
        if head[0x8018:0x801C] == WII_MAGIC:
            return "wii", "CISO container with Wii magic `0x5D1C9EA3` at `0x8018`", meta
        if head[0x801C:0x8020] == GC_MAGIC:
            return "gc", "CISO container with GameCube magic `0xC2339F3D` at `0x801C`", meta
    return None, "", OpticalMetadata()


def _sniff_pbp(fh: BinaryIO) -> tuple[str | None, str, OpticalMetadata]:
    """Disambiguate Sony `.pbp` EBOOTs between PS1 Classics (`psx`) and native PSP (`psp`)."""
    fh.seek(0)
    head = fh.read(40)
    if len(head) < 40 or head[:4] != b"\x00PBP":
        return None, "", OpticalMetadata()
    meta = parse_pbp_metadata(fh)
    psar_offset = int.from_bytes(head[36:40], "little")
    if psar_offset > 0:
        fh.seek(psar_offset)
        psar_sig = fh.read(16)
        if psar_sig.startswith((b"PSISOIMG0000", b"PSTITLEIMG0000")):
            return "psx", f"Sony PBP EBOOT containing PS1 `{psar_sig[:12].decode('ascii', 'ignore')}`", meta
    return "psp", "Sony PBP native PSP EBOOT", meta


def _parse_iso9660_root_entries(dir_bytes: bytes) -> dict[str, tuple[int, int, int]]:
    """
    Parse ISO9660 directory records into `{UPPER_NAME: (extent_lba, data_length, file_flags)}`.
    """
    entries: dict[str, tuple[int, int, int]] = {}
    pos = 0
    total = len(dir_bytes)
    while pos < total:
        rec_len = dir_bytes[pos]
        if rec_len == 0:
            # Directory records do not cross 2048-byte sector boundaries; advance to next sector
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


def _extract_psp_iso_metadata(
    reader: SectorReader,
    root_entries: dict[str, tuple[int, int, int]],
) -> OpticalMetadata:
    """Extract PSP `PARAM.SFO` (or fallback `UMD_DATA.BIN` serial) from an ISO9660 reader."""
    try:
        sfo_bytes = read_iso9660_file(reader, ("PSP_GAME", "PARAM.SFO"))
    except TruncatedPreviewError:
        sfo_bytes = None
    meta = parse_psp_sfo_metadata(sfo_bytes) if sfo_bytes else OpticalMetadata()
    if meta.product_serial is None and "UMD_DATA.BIN" in root_entries:
        umd_lba, umd_len, _ = root_entries["UMD_DATA.BIN"]
        if umd_lba > 0 and umd_len > 0:
            try:
                umd_bytes = reader.read_logical_bytes(umd_lba, min(umd_len, 64))
            except TruncatedPreviewError:
                umd_bytes = b""
            raw_id = umd_bytes.split(b"|", 1)[0].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip().upper()
            if re.fullmatch(r"[A-Z]{4}-[0-9]{5}", raw_id):
                return OpticalMetadata(
                    internal_title=meta.internal_title,
                    product_serial=raw_id,
                    disc_number=meta.disc_number,
                    disc_total=meta.disc_total,
                )
    return meta


def _inspect_iso9660(
    reader: SectorReader,
    effective_size: int,
    via_cue: bool,
    file_suffix: str,
) -> tuple[str | None, DetectionMethod, str, str | None, OpticalMetadata]:
    """
    Inspect ISO9660 Primary Volume Descriptor, Root Directory, and `SYSTEM.CNF`
    to accurately distinguish `psp`, `ps2`, and `psx`.

    Returns `(system_id, method, reason, disc_media_type, optical_metadata)`.
    """
    pvd = reader.read_sector(reader.pvd_lba)
    if len(pvd) < 2048 or pvd[:6] != b"\x01CD001":
        return None, DetectionMethod.UNIDENTIFIED, "", None, OpticalMetadata()

    sys_ident = pvd[8:40].decode("latin-1", errors="ignore").strip().upper()
    vol_ident = pvd[40:72].decode("latin-1", errors="ignore").strip()

    # 1. Parse Root Directory Record (PVD offset 156..190)
    root_rec = pvd[156:190]
    root_lba = int.from_bytes(root_rec[2:6], "little")
    root_len = min(int.from_bytes(root_rec[10:14], "little"), 65536)

    root_entries: dict[str, tuple[int, int, int]] = {}
    if root_lba > 0 and root_len > 0:
        try:
            root_bytes = reader.read_logical_bytes(root_lba, root_len)
            root_entries = _parse_iso9660_root_entries(root_bytes)
        except TruncatedPreviewError:
            root_entries = {}

    # 2. PS3 Check (`PS3_DISC.SFB` or `PS3_GAME` in ISO9660 root)
    if "PS3_DISC.SFB" in root_entries or "PS3_GAME" in root_entries:
        try:
            ps3_sfo = read_iso9660_file(reader, ("PS3_GAME", "PARAM.SFO"))
        except TruncatedPreviewError:
            ps3_sfo = None
        meta = parse_psp_sfo_metadata(ps3_sfo) if ps3_sfo else OpticalMetadata()
        return (
            "ps3",
            DetectionMethod.ISO9660_INSPECTION,
            "ISO9660 root directory contains PlayStation 3 structure (`PS3_DISC.SFB` / `PS3_GAME`)",
            "dvd",
            meta,
        )

    # 2b. Neo Geo CD Check (`NEO-GEO` system ID or `IPL.TXT` + `ABS.TXT`/`CPY.TXT`/`BIB.TXT`)
    if (
        "NEO-GEO" in sys_ident
        or (
            "IPL.TXT" in root_entries
            and any(k in root_entries for k in ("ABS.TXT", "CPY.TXT", "BIB.TXT"))
        )
    ):
        return (
            "neogeocd",
            DetectionMethod.ISO9660_INSPECTION,
            (
                f"Neo Geo CD ISO9660 (`{sys_ident}` / `IPL.TXT`)"
                if "NEO-GEO" in sys_ident
                else "Neo Geo CD ISO9660 root directory (`IPL.TXT` + `ABS.TXT`/`CPY.TXT`)"
            ),
            "cd",
            OpticalMetadata(),
        )

    # 2c. Xbox 360 XGD2/XGD3 DVD-Video partition PVD (`XGD2DVD_NTSC`, `XGD2DVD_PAL`, etc.)
    if vol_ident.upper().startswith("XGD2DVD"):
        return (
            "xbox360",
            DetectionMethod.ISO9660_INSPECTION,
            f"Xbox 360 XGD2/XGD3 DVD-Video partition (ISO9660 PVD Vol='{vol_ident}')",
            "dvd",
            OpticalMetadata(),
        )

    # 2d. PSP Check via PVD System Identifier or Root Directory
    if "PSP GAME" in sys_ident:
        meta = _extract_psp_iso_metadata(reader, root_entries)
        return (
            "psp",
            DetectionMethod.ISO9660_INSPECTION,
            f"ISO9660 PVD System Identifier = '{sys_ident}' (Vol='{vol_ident}')",
            "dvd",
            meta,
        )

    if "PSP_GAME" in root_entries or "UMD_DATA.BIN" in root_entries:
        meta = _extract_psp_iso_metadata(reader, root_entries)
        return (
            "psp",
            DetectionMethod.ISO9660_INSPECTION,
            "ISO9660 root directory contains PSP structure (`PSP_GAME` / `UMD_DATA.BIN`)",
            "dvd",
            meta,
        )

    avail_after_base = max(0, reader.actual_file_size - reader.base_byte_offset)
    max_sec = min(64, avail_after_base // reader.sector_size)
    initial_window = b"".join(reader.read_sector(s) for s in range(17, max(17, max_sec)))
    has_udf = any(sig in initial_window for sig in (b"NSR02", b"NSR03", b"BEA01"))

    # 3. Inspect `SYSTEM.CNF` if present in root directory
    if "SYSTEM.CNF" in root_entries:
        cnf_lba, cnf_len, _ = root_entries["SYSTEM.CNF"]
        if cnf_lba > 0 and cnf_len > 0:
            system_cnf_bytes = reader.read_logical_bytes(cnf_lba, min(cnf_len, 4096))
            meta = parse_system_cnf_metadata(system_cnf_bytes)
            if _BOOT2_RE.search(system_cnf_bytes):
                is_cd = effective_size < 750 * 1024 * 1024 and (
                    via_cue or reader.sector_size == 2352 or not has_udf
                )
                media = "cd" if is_cd else "dvd"
                return (
                    "ps2",
                    DetectionMethod.ISO9660_INSPECTION,
                    f"ISO9660 `SYSTEM.CNF` contains `BOOT2` (PS2 {media.upper()}, {effective_size / (1024**2):.0f} MiB)",
                    media,
                    meta,
                )
            if _BOOT1_RE.search(system_cnf_bytes):
                return (
                    "psx",
                    DetectionMethod.ISO9660_INSPECTION,
                    "ISO9660 `SYSTEM.CNF` contains `BOOT` (without `BOOT2` -> PlayStation 1)",
                    "cd",
                    meta,
                )

    # Fallback scan of buffered initial sectors (17..64) if directory record was non-standard
    if b"PSP_GAME" in initial_window:
        meta = _extract_psp_iso_metadata(reader, root_entries)
        return (
            "psp",
            DetectionMethod.ISO9660_INSPECTION,
            "Found `PSP_GAME` directory record in initial ISO9660 sectors",
            "dvd",
            meta,
        )

    if _BOOT2_RE.search(initial_window):
        is_cd = effective_size < 750 * 1024 * 1024 and (
            via_cue or reader.sector_size == 2352 or not has_udf
        )
        media = "cd" if is_cd else "dvd"
        return (
            "ps2",
            DetectionMethod.ISO9660_INSPECTION,
            f"ISO9660 `SYSTEM.CNF` contains `BOOT2` (PS2 {media.upper()}, {effective_size / (1024**2):.0f} MiB)",
            media,
            parse_system_cnf_metadata(initial_window),
        )

    if _BOOT1_RE.search(initial_window):
        return (
            "psx",
            DetectionMethod.ISO9660_INSPECTION,
            "ISO9660 `SYSTEM.CNF` contains `BOOT` (without `BOOT2` -> PlayStation 1)",
            "cd",
            parse_system_cnf_metadata(initial_window),
        )

    # 4. PlayStation PVD + UDF / Size / Structure Fallbacks (Spec Section 4C)
    sec4 = reader.read_sector(4)
    has_sony_license = b"Sony Computer Entertainment" in sec4 or b"Licensed  by" in sec4
    if "PLAYSTATION" in sys_ident or has_sony_license:
        if (file_suffix == ".iso" and effective_size > 800 * 1024 * 1024) or has_udf:
            return (
                "ps2",
                DetectionMethod.ISO9660_INSPECTION,
                f"ISO9660 PVD='PLAYSTATION' + DVD size/UDF ({effective_size / (1024**2):.0f} MiB) -> ps2",
                "dvd",
                OpticalMetadata(),
            )
        if via_cue or reader.sector_size == 2352 or file_suffix in (".bin", ".img", ".iso"):
            return (
                "psx",
                DetectionMethod.ISO9660_INSPECTION,
                f"ISO9660 PVD='PLAYSTATION' CD image ({effective_size / (1024**2):.0f} MiB) -> psx",
                "cd",
                OpticalMetadata(),
            )

    return None, DetectionMethod.UNIDENTIFIED, "", None, OpticalMetadata()


def _read_chd_v5_metadata(fh: BinaryIO, meta_offset: int) -> list[tuple[bytes, bytes]]:
    """Walk the uncompressed CHD v5 metadata linked list starting at `meta_offset`."""
    entries: list[tuple[bytes, bytes]] = []
    visited: set[int] = set()
    offset = meta_offset
    while offset > 0 and offset not in visited and len(entries) < 256:
        visited.add(offset)
        try:
            fh.seek(offset)
            mhdr = fh.read(16)
        except OSError:
            break
        if len(mhdr) < 16:
            break
        tag = mhdr[0:4]
        length = int.from_bytes(mhdr[5:8], "big")
        next_offset = int.from_bytes(mhdr[8:16], "big")
        if length > 65536:
            break
        payload = fh.read(length) if length > 0 else b""
        entries.append((tag, payload))
        offset = next_offset
    return entries


def _compute_chd_data_track_offsets(
    meta_entries: list[tuple[bytes, bytes]],
    unit_bytes: int,
) -> list[int]:
    """
    Parse `CHT2`/`CHTR`/`CHCD` CHD metadata tracks and return candidate byte offsets
    (`-isb`) for the first non-AUDIO data track (accounting for CHD 4-frame track alignment).
    """
    parsed_tracks: list[tuple[int, str, int, int, str]] = []
    for tag, payload in meta_entries:
        if tag not in (b"CHT2", b"CHTR", b"CHCD"):
            continue
        text = payload.decode("ascii", errors="ignore").strip("\x00 \r\n")
        m_trk = _CHD_META_TRACK_RE.search(text)
        m_type = _CHD_META_TYPE_RE.search(text)
        m_frames = _CHD_META_FRAMES_RE.search(text)
        if not (m_trk and m_type and m_frames):
            continue
        m_pregap = _CHD_META_PREGAP_RE.search(text)
        m_pgtype = _CHD_META_PGTYPE_RE.search(text)
        parsed_tracks.append(
            (
                int(m_trk.group(1)),
                m_type.group(1).upper(),
                int(m_frames.group(1)),
                int(m_pregap.group(1)) if m_pregap else 0,
                m_pgtype.group(1).upper() if m_pgtype else "",
            )
        )

    if not parsed_tracks:
        return [0]

    parsed_tracks.sort(key=lambda t: t[0])
    frame_size = unit_bytes or 2448
    audio_frames_aligned = 0
    offsets: list[int] = []

    for _tnum, ttype, frames, pregap, pgtype in parsed_tracks:
        if ttype == "AUDIO":
            audio_frames_aligned += ((frames + 3) // 4) * 4
            continue
        base_off = audio_frames_aligned * frame_size
        offsets.append(base_off)
        if pregap > 0 and pgtype.startswith("V"):
            pregap_off = (audio_frames_aligned + pregap) * frame_size
            if pregap_off not in offsets:
                offsets.append(pregap_off)
        break

    if not offsets:
        return [0]
    return offsets


def _sniff_chd(
    chd_path: Path,
    chdman_bin: Path | None,
) -> tuple[str | None, DetectionMethod, str, str | None, OpticalMetadata]:
    """
    Inspect a pre-compressed `.chd` container:
      1. Read CHD v5 header (`MComprHD`) and walk uncompressed metadata linked list in pure Python:
         - `CHGD` immediately identifies Dreamcast GD-ROM (even without `chdman`!).
         - `CHT2`/`CHTR`/`CHCD` computes exact `-isb` byte offset of the first non-AUDIO track.
      2. If `chdman` is available, extract 4 MiB starting at `data_start_byte` via
         `chdman extractraw -isb <offset> -ib 4194304` and pass to `_sniff_disc_image_with_meta()`.
    """
    meta_entries: list[tuple[bytes, bytes]] = []
    unit_bytes = 2448
    try:
        with chd_path.open("rb") as fh:
            hdr = fh.read(64)
            if len(hdr) < 64 or hdr[:8] != b"MComprHD":
                return None, DetectionMethod.UNIDENTIFIED, "Invalid CHD header signature", None, OpticalMetadata()
            version = int.from_bytes(hdr[12:16], "big")
            logical_bytes = int.from_bytes(hdr[32:40], "big") if version == 5 else chd_path.stat().st_size
            if version == 5:
                meta_offset = int.from_bytes(hdr[48:56], "big")
                unit_bytes = int.from_bytes(hdr[60:64], "big") or 2448
                if meta_offset > 0:
                    meta_entries = _read_chd_v5_metadata(fh, meta_offset)
    except OSError:
        return None, DetectionMethod.UNIDENTIFIED, "", None, OpticalMetadata()

    # Pure-Python GD-ROM detection (works even without `chdman` installed!)
    if any(tag == b"CHGD" for tag, _ in meta_entries):
        return (
            "dreamcast",
            DetectionMethod.BINARY_MAGIC,
            "CHD v5 GD-ROM metadata tag (`CHGD`)",
            "cd",
            OpticalMetadata(),
        )

    if chdman_bin is None or not chdman_bin.is_file():
        return (
            None,
            DetectionMethod.UNIDENTIFIED,
            "`chdman` binary required to inspect internal sectors of `.chd` files",
            None,
            OpticalMetadata(),
        )

    candidate_offsets = _compute_chd_data_track_offsets(meta_entries, unit_bytes)
    if 0 not in candidate_offsets:
        candidate_offsets.append(0)

    with tempfile.TemporaryDirectory() as tmp:
        raw_slice = Path(tmp) / "chd_header_slice.bin"
        for data_start_byte in candidate_offsets:
            if data_start_byte >= logical_bytes:
                continue
            slice_bytes = min(logical_bytes - data_start_byte, 4 * 1024 * 1024)
            if slice_bytes <= 0:
                continue
            cmd = [
                str(chdman_bin),
                "extractraw",
                "-i",
                str(chd_path),
                "-o",
                str(raw_slice),
            ]
            if data_start_byte > 0:
                cmd.extend(["-isb", str(data_start_byte)])
            cmd.extend(["-ib", str(slice_bytes), "-f"])
            try:
                proc = run_capture(cmd, timeout=30.0)
            except (OSError, subprocess.TimeoutExpired):
                return None, DetectionMethod.UNIDENTIFIED, "Timed out running `chdman extractraw`", None, OpticalMetadata()

            if proc.returncode != 0 or not raw_slice.is_file():
                continue

            sys_id, method, reason, media, opt_meta = _sniff_disc_image_with_meta(
                raw_slice, logical_size=logical_bytes
            )
            if sys_id:
                return sys_id, method, f"Inside `.chd`: {reason}", media, opt_meta

    return (
        None,
        DetectionMethod.UNIDENTIFIED,
        f"Unrecognized disc payload inside `{chd_path.name}`",
        None,
        OpticalMetadata(),
    )


def _sniff_disc_image_with_meta(
    track_path: Path,
    logical_size: int | None = None,
    via_cue: bool = False,
    chdman_bin: Path | None = None,
    base_byte_offset: int = 0,
) -> tuple[str | None, DetectionMethod, str, str | None, OpticalMetadata]:
    """
    Binary magic-byte and ISO9660 volume sniffer for optical disc images and disc containers,
    also returning parsed `OpticalMetadata` (internal title, serial, disc number/total).
    """
    ext = track_path.suffix.lower()
    try:
        actual_size = track_path.stat().st_size
    except OSError:
        return None, DetectionMethod.UNIDENTIFIED, f"Unable to stat `{track_path.name}`", None, OpticalMetadata()
    if actual_size <= 0:
        return None, DetectionMethod.UNIDENTIFIED, f"Empty file `{track_path.name}`", None, OpticalMetadata()

    effective_size = logical_size if logical_size is not None else actual_size

    with track_path.open("rb") as fh:
        magic8 = fh.read(8) if base_byte_offset == 0 else b""

        # Container-specific headers detected by binary magic regardless of filename extension
        if base_byte_offset == 0 and (ext == ".chd" or magic8 == b"MComprHD"):
            pass  # Handled below once file handle is closed (so chdman can open on Windows)
        else:
            if base_byte_offset == 0 and (ext in (".rvz", ".wia") or magic8[:4] in (b"RVZ\x01", b"WIA\x01")):
                sys_id, reason, meta = _sniff_rvz_or_wia(fh)
                if sys_id:
                    return sys_id, DetectionMethod.BINARY_MAGIC, reason, "dvd", meta

            if base_byte_offset == 0 and (ext == ".gcz" or magic8[:4] == b"\x01\xc0\x0b\xb1"):
                sys_id, reason, meta = _sniff_gcz(fh)
                if sys_id:
                    return sys_id, DetectionMethod.BINARY_MAGIC, reason, "dvd", meta

            if base_byte_offset == 0 and (ext == ".ciso" or magic8[:4] == b"CISO"):
                sys_id, reason, meta = _sniff_ciso(fh)
                if sys_id:
                    return sys_id, DetectionMethod.BINARY_MAGIC, reason, "dvd", meta

            if base_byte_offset == 0 and (ext == ".pbp" or magic8[:4] == b"\x00PBP"):
                sys_id, reason, meta = _sniff_pbp(fh)
                if sys_id:
                    return sys_id, DetectionMethod.BINARY_MAGIC, reason, "cd", meta

            reader = SectorReader(fh, actual_size, effective_size, base_byte_offset=base_byte_offset)
            raw0 = reader.read_raw(0, 0x60)
            sec0 = reader.read_sector(0)

            # 1. Wii WBFS or Raw Disc Magic (`0x5D1C9EA3` at offset 0x18)
            if raw0[:4] == b"WBFS":
                wbfs_dhead = reader.read_raw(0x200, 0x60)
                wbfs_meta = (
                    parse_gc_wii_metadata(wbfs_dhead)
                    if len(wbfs_dhead) >= 0x20 and wbfs_dhead[0x18:0x1C] == WII_MAGIC
                    else OpticalMetadata()
                )
                return "wii", DetectionMethod.BINARY_MAGIC, "WBFS header magic at offset `0x00`", "dvd", wbfs_meta
            if len(raw0) >= 0x1C and raw0[0x18:0x1C] == WII_MAGIC:
                return (
                    "wii",
                    DetectionMethod.BINARY_MAGIC,
                    "Wii magic `0x5D1C9EA3` at offset `0x18`",
                    "dvd",
                    parse_gc_wii_metadata(raw0),
                )

            # 2. GameCube Raw Disc Magic (`0xC2339F3D` at offset 0x1C)
            if len(raw0) >= 0x20 and raw0[0x1C:0x20] == GC_MAGIC:
                return (
                    "gc",
                    DetectionMethod.BINARY_MAGIC,
                    "GameCube magic `0xC2339F3D` at offset `0x1C`",
                    "dvd",
                    parse_gc_wii_metadata(raw0),
                )

            # 3. Sega Saturn / Dreamcast / Sega CD at offset 0x00 or 0x10
            header_slices = (raw0[:32], raw0[0x10:0x30], sec0[:32])
            if any(s.startswith(b"SEGA SEGASATURN") for s in header_slices):
                if sec0.startswith(b"SEGA SEGASATURN"):
                    sat_buf = sec0
                elif raw0[0x10:0x30].startswith(b"SEGA SEGASATURN"):
                    sat_buf = reader.read_raw(0x10, 0xE0)
                else:
                    sat_buf = reader.read_raw(0, 0xE0)
                return (
                    "saturn",
                    DetectionMethod.BINARY_MAGIC,
                    "ASCII magic `'SEGA SEGASATURN'` in sector 0",
                    "cd",
                    parse_saturn_metadata(sat_buf),
                )
            if any(s.startswith(b"SEGA SEGAKATANA") for s in header_slices):
                if sec0.startswith(b"SEGA SEGAKATANA"):
                    dc_buf = sec0
                elif raw0[0x10:0x30].startswith(b"SEGA SEGAKATANA"):
                    dc_buf = reader.read_raw(0x10, 0x100)
                else:
                    dc_buf = reader.read_raw(0, 0x100)
                return (
                    "dreamcast",
                    DetectionMethod.BINARY_MAGIC,
                    "ASCII magic `'SEGA SEGAKATANA'` in sector 0",
                    "cd",
                    parse_dreamcast_metadata(dc_buf),
                )
            is_cd_context = via_cue or reader.sector_size != 2048 or reader.has_iso9660_pvd or ext == ".iso"
            if any(s.startswith((b"SEGADISCSYSTEM", b"SEGABOOTDISC", b"SEGADATADISC")) for s in header_slices) or (
                is_cd_context
                and len(sec0) >= 0x110
                and sec0[0x100:0x110] in (b"SEGA MEGA DRIVE ", b"SEGA GENESIS    ")
            ):
                return (
                    "segacd",
                    DetectionMethod.BINARY_MAGIC,
                    "ASCII magic `'SEGADISCSYSTEM'` / `'SEGABOOTDISC'` / `'SEGADATADISC'` in sector 0",
                    "cd",
                    OpticalMetadata(),
                )

            # 4. PC Engine CD / TurboGrafx-CD IPL signature in Sector 0 or Sector 1
            sec1 = reader.read_sector(1)
            if b"PC Engine CD-ROM SYSTEM" in sec0 or b"PC Engine CD-ROM SYSTEM" in sec1:
                return (
                    "pcenginecd",
                    DetectionMethod.BINARY_MAGIC,
                    "NEC IPL signature `'PC Engine CD-ROM SYSTEM'` in boot sector",
                    "cd",
                    OpticalMetadata(),
                )

            # 4b. 3DO Opera FS Volume Header (`\x01ZZZZZ\x01` at Sector 0 offset 0x00)
            if any(s.startswith(b"\x01ZZZZZ\x01") for s in header_slices):
                opera_buf = sec0 if sec0.startswith(b"\x01ZZZZZ\x01") else (
                    reader.read_raw(0x10, 0x60) if raw0[0x10:0x30].startswith(b"\x01ZZZZZ\x01") else raw0
                )
                vol_label = (
                    opera_buf[0x28:0x48].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                    if len(opera_buf) >= 0x48
                    else ""
                )
                opera_title = vol_label if (vol_label and vol_label.lower() != "cd-rom") else None
                return (
                    "3do",
                    DetectionMethod.BINARY_MAGIC,
                    "3DO Opera FS header (`\\x01ZZZZZ\\x01`) in sector 0",
                    "cd",
                    OpticalMetadata(internal_title=opera_title),
                )

            # 4c. PlayStation 3 optical disc header (`PlayStation3` at Sector 0/1)
            if b"PlayStation3" in sec0[:64] or b"PlayStation3" in sec1[:64] or b"PlayStation3" in raw0[:64]:
                ps3_meta = OpticalMetadata()
                if reader.has_iso9660_pvd:
                    try:
                        ps3_sfo = read_iso9660_file(reader, ("PS3_GAME", "PARAM.SFO"))
                    except TruncatedPreviewError:
                        ps3_sfo = None
                    if ps3_sfo:
                        ps3_meta = parse_psp_sfo_metadata(ps3_sfo)
                return (
                    "ps3",
                    DetectionMethod.BINARY_MAGIC,
                    "PlayStation 3 optical disc signature (`PlayStation3`)",
                    "dvd",
                    ps3_meta,
                )

            # 4d. Xbox & Xbox 360 XDVDFS (`MICROSOFT*XBOX*MEDIA` at XISO `0x10000`, XGD3 `0x02090000`,
            #     XGD2 `0x0FDA0000`, or Original Xbox Redump `0x18310000`)
            if base_byte_offset == 0:
                xdvdfs = inspect_xdvdfs_stream(fh, actual_size)
                if xdvdfs is not None:
                    if xdvdfs.layout_kind == "xgd2":
                        return (
                            "xbox360",
                            DetectionMethod.BINARY_MAGIC,
                            "Xbox 360 `XGD2 XDVDFS at 0x0FDA0000` (`MICROSOFT*XBOX*MEDIA`)",
                            "dvd",
                            OpticalMetadata(),
                        )
                    if xdvdfs.layout_kind == "xgd3":
                        return (
                            "xbox360",
                            DetectionMethod.BINARY_MAGIC,
                            "Xbox 360 `XGD3 XDVDFS at 0x02090000` (`MICROSOFT*XBOX*MEDIA`)",
                            "dvd",
                            OpticalMetadata(),
                        )
                    if xdvdfs.layout_kind == "redump_xbox":
                        return (
                            "xbox",
                            DetectionMethod.BINARY_MAGIC,
                            "Original Xbox `Redump XDVDFS at 0x18310000` (`MICROSOFT*XBOX*MEDIA`)",
                            "dvd",
                            OpticalMetadata(),
                        )
                    # Stripped XISO at `0x10000`: disambiguate Xbox 360 (`default.xex`) vs Original Xbox (`default.xbe`)
                    if xdvdfs.has_default_xex or xdvdfs.default_xex_valid:
                        return (
                            "xbox360",
                            DetectionMethod.BINARY_MAGIC,
                            "Xbox 360 `XISO XDVDFS at 0x10000` (`MICROSOFT*XBOX*MEDIA` + `default.xex`)",
                            "dvd",
                            OpticalMetadata(),
                        )
                    return (
                        "xbox",
                        DetectionMethod.BINARY_MAGIC,
                        "Original Xbox `XISO XDVDFS at 0x10000` (`MICROSOFT*XBOX*MEDIA`)",
                        "dvd",
                        OpticalMetadata(),
                    )

            # 4e. Philips CD-i CD-RTOS Volume Descriptor (`\x01CD-I ` at Sector 16)
            for cdi_sec_sz, cdi_data_off in (
                (2352, 24),
                (2352, 16),
                (2048, 0),
                (2448, 24),
                (2448, 16),
                (2448, 0),
                (2336, 8),
            ):
                cdi_pos = base_byte_offset + 16 * cdi_sec_sz + cdi_data_off
                if cdi_pos + 72 <= actual_size:
                    fh.seek(cdi_pos)
                    cdi_hdr = fh.read(72)
                    if len(cdi_hdr) >= 6 and cdi_hdr[:6] == b"\x01CD-I ":
                        cdi_vol = cdi_hdr[40:72].split(b"\x00", 1)[0].decode("latin-1", errors="ignore").strip()
                        return (
                            "cdi",
                            DetectionMethod.BINARY_MAGIC,
                            f"Philips CD-i CD-RTOS Volume Descriptor (`\\x01CD-I ` at Sector 16)",
                            "cd",
                            OpticalMetadata(internal_title=cdi_vol or None),
                        )

            # 5. PSP vs PS1 vs PS2 vs PS3 vs Neo Geo CD via ISO9660 PVD & `SYSTEM.CNF`
            if reader.has_iso9660_pvd:
                sys_id, method, reason, media, iso_meta = _inspect_iso9660(
                    reader,
                    effective_size=effective_size,
                    via_cue=via_cue,
                    file_suffix=ext,
                )
                if sys_id is not None:
                    return sys_id, method, reason, media, iso_meta

            # 6. Sega Dreamcast DiscJuggler `.cdi` (footer `0x80000004..0x80000006` and/or `SEGA SEGAKATANA` scan)
            if base_byte_offset == 0:
                cdi_ver: int | None = None
                if actual_size >= 8:
                    fh.seek(actual_size - 8)
                    cdi_tail = fh.read(8)
                    if len(cdi_tail) == 8:
                        cand_ver = int.from_bytes(cdi_tail[:4], "little")
                        if cand_ver in (0x80000004, 0x80000005, 0x80000006):
                            cdi_ver = cand_ver
                if cdi_ver is not None or ext == ".cdi":
                    scan_limit = min(actual_size, 4 * 1024 * 1024)
                    fh.seek(0)
                    scanned = 0
                    overlap = b""
                    while scanned < scan_limit:
                        chunk = fh.read(min(262144, scan_limit - scanned))
                        if not chunk:
                            break
                        window = overlap + chunk
                        hit_idx = window.find(b"SEGA SEGAKATANA")
                        if hit_idx != -1:
                            dc_slice = window[hit_idx : hit_idx + 0x100]
                            if len(dc_slice) < 0x100:
                                dc_slice += fh.read(0x100 - len(dc_slice))
                            return (
                                "dreamcast",
                                DetectionMethod.BINARY_MAGIC,
                                "Dreamcast DiscJuggler `.cdi` (`SEGA SEGAKATANA` IP.BIN)",
                                "cd",
                                parse_dreamcast_metadata(dc_slice),
                            )
                        overlap = chunk[-32:]
                        scanned += len(chunk)
                    if cdi_ver is not None:
                        return (
                            "dreamcast",
                            DetectionMethod.BINARY_MAGIC,
                            f"Dreamcast DiscJuggler `.cdi` footer (`0x{cdi_ver:08X}`)",
                            "cd",
                            OpticalMetadata(),
                        )

            return (
                None,
                DetectionMethod.UNIDENTIFIED,
                f"No known console binary signature matched `{track_path.name}`",
                None,
                OpticalMetadata(),
            )

    return _sniff_chd(track_path, chdman_bin)


def sniff_disc_image(
    track_path: Path,
    logical_size: int | None = None,
    via_cue: bool = False,
    chdman_bin: Path | None = None,
    base_byte_offset: int = 0,
) -> tuple[str | None, DetectionMethod, str, str | None]:
    """
    Binary magic-byte and ISO9660 volume sniffer for ambiguous disc images.

    Returns `(system_id, detection_method, reason, disc_media_type)`.
    """
    sys_id, method, reason, media, _meta = _sniff_disc_image_with_meta(
        track_path,
        logical_size=logical_size,
        via_cue=via_cue,
        chdman_bin=chdman_bin,
        base_byte_offset=base_byte_offset,
    )
    return sys_id, method, reason, media


def _prioritize_data_tracks(tracks: list[CueTrack], *, is_gdi: bool = False) -> list[CueTrack]:
    """Return non-audio data tracks ordered for fastest accurate optical header detection."""
    data_tracks = [t for t in tracks if not t.is_audio]
    if not data_tracks:
        return list(tracks)
    if is_gdi and len(tracks) >= 3:
        # Dreamcast GD-ROM: prioritize High-Density Track 3 before low-density Track 1
        return sorted(data_tracks, key=lambda t: (0 if t.track_num == 3 else 1, t.track_num))
    return data_tracks


def _sniff_descriptor_data_tracks(
    tracks: list[CueTrack],
    *,
    is_gdi: bool,
    logical_size: int | None,
    logical_sizes: dict[Path, int] | None,
) -> tuple[str | None, str, str | None, Path, OpticalMetadata]:
    """Iterate prioritized non-audio data tracks until `_sniff_disc_image_with_meta` matches."""
    ordered = _prioritize_data_tracks(tracks, is_gdi=is_gdi)
    last_reason = ""
    last_path = ordered[0].path

    for trk in ordered:
        trk_size = (logical_sizes or {}).get(trk.path.resolve(), logical_size)
        offsets_to_try = [trk.byte_offset]
        if trk.byte_offset > 0:
            offsets_to_try.append(0)
        for off in offsets_to_try:
            try:
                sys_id, _, reason, media, opt_meta = _sniff_disc_image_with_meta(
                    trk.path,
                    logical_size=trk_size,
                    via_cue=True,
                    base_byte_offset=off,
                )
            except TruncatedPreviewError:
                continue
            last_reason = reason
            last_path = trk.path
            if sys_id is not None:
                return sys_id, reason, media, trk.path, opt_meta

    return None, last_reason, None, last_path, OpticalMetadata()


def _sniff_switch_container(
    file_path: Path,
    ext: str,
    platform_hint: str | None = None,
) -> IdentificationResult | None:
    """Detect Nintendo Switch / Switch 2 `NUP\\x01` (`.nup`), `PFS0` (`.nsp`/`.nsz`), and `HEAD`+`HFS0` (`.xci`/`.xcz`) headers."""
    try:
        with file_path.open("rb") as fh:
            head = fh.read(0x200)
            if len(head) >= 4 and head[:4] == NUP_MAGIC:
                try:
                    nup_info = inspect_nup_file(file_path, verify_toc_hash=False)
                    sys_id = "switch2" if (nup_info.platform == "switch2" or platform_hint == "switch2") else "switch"
                    tid_note = f" [{nup_info.title_ids[0]}]" if nup_info.title_ids else ""
                    return IdentificationResult(
                        system_id=sys_id,
                        method=DetectionMethod.BINARY_MAGIC,
                        confidence="high",
                        reason=f"{'Switch 2' if sys_id == 'switch2' else 'Switch'} `NUP\\x01` container ({len(nup_info.packages)} package(s){tid_note})",
                        primary_file=file_path,
                        product_serial=nup_info.title_ids[0] if nup_info.title_ids else None,
                    )
                except NupError:
                    name_tids = extract_title_ids_from_name(file_path.name)
                    sys_id = (
                        "switch"
                        if (name_tids and not any(is_switch2_title_id(t) for t in name_tids) and platform_hint != "switch2")
                        else "switch2"
                    )
                    tid_note = f" [{name_tids[0]}]" if name_tids else ""
                    return IdentificationResult(
                        system_id=sys_id,
                        method=DetectionMethod.BINARY_MAGIC,
                        confidence="high",
                        reason=f"{'Switch 2' if sys_id == 'switch2' else 'Switch'} `NUP\\x01` header{tid_note}",
                        primary_file=file_path,
                        product_serial=name_tids[0] if name_tids else None,
                    )

            if len(head) >= 16 and head[:4] == b"PFS0":
                num_files = int.from_bytes(head[4:8], "little")
                str_table_size = int.from_bytes(head[8:12], "little")
                if 0 < num_files <= 4096 and 0 < str_table_size <= 262144:
                    fh.seek(0)
                    pfs0_tids = extract_title_ids_from_pfs0_bytes(fh.read(131072))
                    if not pfs0_tids and ext == ".nsp":
                        pt_info = inspect_plaintext_nsp(file_path)
                        if pt_info.title_ids:
                            pfs0_tids = pt_info.title_ids
                    if not pfs0_tids:
                        pfs0_tids = extract_title_ids_from_name(file_path.name)
                    is_sw2 = platform_hint == "switch2" or any(is_switch2_title_id(t) for t in pfs0_tids)
                    sys_id = "switch2" if is_sw2 else "switch"
                    is_comp = ext in COMPRESSED_SWITCH_EXTENSIONS
                    tid_note = f" [{pfs0_tids[0]}]" if pfs0_tids else ""
                    return IdentificationResult(
                        system_id=sys_id,
                        method=DetectionMethod.BINARY_MAGIC,
                        confidence="high",
                        reason=f"{'Switch 2' if is_sw2 else 'Switch'} `PFS0` container header ({num_files} entries{tid_note})",
                        primary_file=file_path,
                        is_compressed_switch=is_comp,
                        product_serial=pfs0_tids[0] if pfs0_tids else None,
                    )

            head_pos: int | None = None
            if len(head) >= 0x138 and head[0x100:0x104] == b"HEAD":
                head_pos = 0x100
            elif ext in (".xci", ".xcz") and len(head) >= 0x38 and head[0x00:0x04] == b"HEAD":
                head_pos = 0x00

            if head_pos is not None:
                hfs0_off = int.from_bytes(head[head_pos + 0x30 : head_pos + 0x38], "little")
                if hfs0_off >= 0x20:
                    fh.seek(hfs0_off)
                    hfs_magic = fh.read(4)
                    if hfs_magic != b"HFS0" and head_pos == 0 and hfs0_off >= 0x100:
                        fh.seek(hfs0_off - 0x100)
                        hfs_magic = fh.read(4)
                    if hfs_magic == b"HFS0":
                        is_comp = ext in COMPRESSED_SWITCH_EXTENSIONS
                        tids = extract_switch_title_ids_from_file(file_path)
                        is_sw2 = platform_hint == "switch2" or any(is_switch2_title_id(t) for t in tids)
                        sys_id = "switch2" if is_sw2 else "switch"
                        tid_note = f" [{tids[0]}]" if tids else ""
                        return IdentificationResult(
                            system_id=sys_id,
                            method=DetectionMethod.BINARY_MAGIC,
                            confidence="high",
                            reason=f"{'Switch 2' if is_sw2 else 'Switch'} GameCard `HEAD` + `HFS0` header{tid_note}",
                            primary_file=file_path,
                            is_compressed_switch=is_comp,
                            product_serial=tids[0] if tids else None,
                        )
    except OSError:
        pass
    return None


def _build_binary_header_result(file_path: Path, match: BinaryHeaderMatch) -> IdentificationResult:
    """Convert a Tier-1 `BinaryHeaderMatch` into a full `IdentificationResult`."""
    flags = match.extra_flags
    fmt = str(flags.get("format") or "")
    is_enc_3ds = False
    is_zk_3ds = False
    is_cia = False
    cia_tid: str | None = None
    cia_cat: str | None = None

    if match.system_id == "3ds":
        if fmt == "cia":
            is_cia = True
            cia_tid = flags.get("title_id")
            cia_cat = flags.get("cia_category")
        elif fmt in ("ncsd", "cxi", "cfa"):
            is_enc_3ds = bool(flags.get("is_encrypted", False))
            is_zk_3ds = bool(flags.get("is_zerokey", False))

    return IdentificationResult(
        system_id=match.system_id,
        method=DetectionMethod.BINARY_MAGIC,
        confidence="high",
        reason=match.reason,
        primary_file=file_path,
        disc_media_type=flags.get("disc_media_type"),
        is_encrypted_3ds=is_enc_3ds,
        is_zerokey_3ds=is_zk_3ds,
        is_installable_cia=is_cia,
        cia_title_id=cia_tid,
        cia_category=cia_cat,
        internal_title=match.internal_title,
        product_serial=match.product_serial,
        binary_disc_number=match.disc_number,
        binary_disc_total=match.disc_total,
    )


_HINT_CD_SYSTEMS: frozenset[str] = frozenset({
    "psx", "saturn", "dreamcast", "segacd", "pcenginecd", "neogeocd", "3do", "cdi",
})
_HINT_DVD_SYSTEMS: frozenset[str] = frozenset({"psp", "gc", "wii"})


def _media_type_for_platform_hint(
    system_id: str,
    *,
    via_cue: bool = False,
    file_size: int = 0,
) -> str | None:
    if system_id in _HINT_CD_SYSTEMS:
        return "cd"
    if system_id == "ps2":
        if via_cue or (0 < file_size < 750 * 1024 * 1024):
            return "cd"
        return "dvd"
    if system_id in _HINT_DVD_SYSTEMS:
        return "dvd"
    return None


def identify_single_file(
    file_path: Path,
    logical_size: int | None = None,
    chdman_bin: Path | None = None,
    project_root: Path | None = None,
    logical_sizes: dict[Path, int] | None = None,
    platform_hint: str | None = None,
) -> IdentificationResult:
    """
    Identify a standalone file using strict 4-tier binary-first precedence:
      1. Descriptor sheets (`.gdi`, `.cue`, `.ccd`, `.mds`) -> sniff non-audio data tracks via Tier 1.
      2. Tier 1 binary verification (`binary_headers`, Sony `.pkg`, Switch `PFS0`/`HEAD`,
         and optical `sniff_disc_image`) on ALL non-descriptor files regardless of extension.
         Corrupt HTML/XML/JSON error pages and DOOM WADs are immediately quarantined.
      3. Tier 3 `platform_hint` (`drop/<platform>/` ROMarr bucket context) when Tier 1 is
         inconclusive on ambiguous/headerless images (never overrides Tier 1 or corrupt checks).
      4. Tier 4 `UNAMBIGUOUS_EXTENSION_MAP` fallback (`confidence="medium"`) ONLY for formats
         lacking universal magic headers when binary corruption checks pass.
    """
    ext = file_path.suffix.lower()

    # 1. `.gdi` Dreamcast descriptor
    if ext == ".gdi":
        gdi_tracks = parse_gdi_sheet(file_path)
        if not gdi_tracks:
            return IdentificationResult(
                system_id=None,
                method=DetectionMethod.UNIDENTIFIED,
                confidence="low",
                reason=f"`.gdi` sheet `{file_path.name}` references no existing track files",
                primary_file=file_path,
            )
        unique_paths = tuple(dict.fromkeys(t.path for t in gdi_tracks))
        sys_id, reason, media, matched_path, opt_meta = _sniff_descriptor_data_tracks(
            gdi_tracks,
            is_gdi=True,
            logical_size=logical_size,
            logical_sizes=logical_sizes,
        )
        final_sys = sys_id or "dreamcast"
        final_reason = (
            f"Via `{file_path.name}` -> `{matched_path.name}`: {reason}"
            if sys_id
            else f"Sega Dreamcast `.gdi` descriptor ({len(unique_paths)} track files grouped)"
        )
        return IdentificationResult(
            system_id=final_sys,
            method=DetectionMethod.DESCRIPTOR_TRACK_SNIFF,
            confidence="high",
            reason=final_reason,
            primary_file=file_path,
            companion_files=unique_paths,
            disc_media_type=media or "cd",
            internal_title=opt_meta.internal_title,
            product_serial=opt_meta.product_serial,
            binary_disc_number=opt_meta.disc_number,
            binary_disc_total=opt_meta.disc_total,
        )

    # 2. `.cue` CD descriptor -> iterate non-audio data tracks and sniff binary headers!
    if ext == ".cue":
        cue_tracks = parse_cue_sheet(file_path)
        if not cue_tracks:
            return IdentificationResult(
                system_id=None,
                method=DetectionMethod.UNIDENTIFIED,
                confidence="low",
                reason=f"`.cue` sheet `{file_path.name}` references no existing track files",
                primary_file=file_path,
            )
        unique_paths = tuple(dict.fromkeys(t.path for t in cue_tracks))
        sys_id, reason, media, matched_path, opt_meta = _sniff_descriptor_data_tracks(
            cue_tracks,
            is_gdi=False,
            logical_size=logical_size,
            logical_sizes=logical_sizes,
        )

        # Also find and claim companion .sbi / .lsd / .sub / .ccd subchannel files
        extra_companions = find_cue_sidecar_companions(file_path, unique_paths)
        all_companions = tuple(dict.fromkeys((*unique_paths, *extra_companions)))

        if sys_id is None and platform_hint:
            return IdentificationResult(
                system_id=platform_hint,
                method=DetectionMethod.PLATFORM_BUCKET_HINT,
                confidence="medium",
                reason=(
                    f"Platform bucket hint `drop/{platform_hint}/` for `{file_path.name}` "
                    f"-> `{matched_path.name}` ({reason})"
                ),
                primary_file=file_path,
                companion_files=all_companions,
                disc_media_type=_media_type_for_platform_hint(platform_hint, via_cue=True) or "cd",
                internal_title=opt_meta.internal_title,
                product_serial=opt_meta.product_serial,
                binary_disc_number=opt_meta.disc_number,
                binary_disc_total=opt_meta.disc_total,
            )

        return IdentificationResult(
            system_id=sys_id,
            method=DetectionMethod.DESCRIPTOR_TRACK_SNIFF if sys_id else DetectionMethod.UNIDENTIFIED,
            confidence="high" if sys_id else "low",
            reason=f"Via `{file_path.name}` -> `{matched_path.name}`: {reason}",
            primary_file=file_path,
            companion_files=all_companions,
            disc_media_type=media or "cd",
            internal_title=opt_meta.internal_title,
            product_serial=opt_meta.product_serial,
            binary_disc_number=opt_meta.disc_number,
            binary_disc_total=opt_meta.disc_total,
        )

    # 2b. `.ccd` CloneCD descriptor (claims `.img` + optional `.sub`/`.sbi`/`.lsd`)
    if ext == ".ccd":
        ccd_companions = parse_ccd_companions(file_path)
        if not ccd_companions:
            return IdentificationResult(
                system_id=None,
                method=DetectionMethod.UNIDENTIFIED,
                confidence="low",
                reason=f"`.ccd` descriptor `{file_path.name}` references no existing `.img` track",
                primary_file=file_path,
            )
        img_path = ccd_companions[0]
        img_size = (logical_sizes or {}).get(img_path.resolve(), logical_size)
        sys_id, _, reason, media, opt_meta = _sniff_disc_image_with_meta(
            img_path,
            logical_size=img_size,
            via_cue=True,
        )
        if sys_id is None and platform_hint:
            return IdentificationResult(
                system_id=platform_hint,
                method=DetectionMethod.PLATFORM_BUCKET_HINT,
                confidence="medium",
                reason=f"Platform bucket hint `drop/{platform_hint}/` for `{file_path.name}` -> `{img_path.name}`",
                primary_file=file_path,
                companion_files=tuple(ccd_companions),
                disc_media_type=_media_type_for_platform_hint(platform_hint, via_cue=True) or "cd",
                internal_title=opt_meta.internal_title,
                product_serial=opt_meta.product_serial,
                binary_disc_number=opt_meta.disc_number,
                binary_disc_total=opt_meta.disc_total,
            )
        return IdentificationResult(
            system_id=sys_id,
            method=DetectionMethod.DESCRIPTOR_TRACK_SNIFF if sys_id else DetectionMethod.UNIDENTIFIED,
            confidence="high" if sys_id else "low",
            reason=f"Via `{file_path.name}` -> `{img_path.name}`: {reason}",
            primary_file=file_path,
            companion_files=tuple(ccd_companions),
            disc_media_type=media or "cd",
            internal_title=opt_meta.internal_title,
            product_serial=opt_meta.product_serial,
            binary_disc_number=opt_meta.disc_number,
            binary_disc_total=opt_meta.disc_total,
        )

    # 2c. `.mds` Alcohol 120% descriptor (claims `.mdf` + optional split `.md0`..)
    if ext == ".mds":
        mds_companions = parse_mds_companions(file_path)
        if not mds_companions:
            return IdentificationResult(
                system_id=None,
                method=DetectionMethod.UNIDENTIFIED,
                confidence="low",
                reason=f"`.mds` descriptor `{file_path.name}` references no existing `.mdf` image",
                primary_file=file_path,
            )
        mdf_path = mds_companions[0]
        mdf_size = (logical_sizes or {}).get(mdf_path.resolve(), logical_size)
        sys_id, _, reason, media, opt_meta = _sniff_disc_image_with_meta(
            mdf_path,
            logical_size=mdf_size,
            via_cue=True,
        )
        if sys_id is None and platform_hint:
            try:
                eff_sz = mdf_size if mdf_size is not None else mdf_path.stat().st_size
            except OSError:
                eff_sz = 0
            return IdentificationResult(
                system_id=platform_hint,
                method=DetectionMethod.PLATFORM_BUCKET_HINT,
                confidence="medium",
                reason=f"Platform bucket hint `drop/{platform_hint}/` for `{file_path.name}` -> `{mdf_path.name}`",
                primary_file=file_path,
                companion_files=tuple(mds_companions),
                disc_media_type=_media_type_for_platform_hint(platform_hint, via_cue=True, file_size=eff_sz) or "cd",
                internal_title=opt_meta.internal_title,
                product_serial=opt_meta.product_serial,
                binary_disc_number=opt_meta.disc_number,
                binary_disc_total=opt_meta.disc_total,
            )
        return IdentificationResult(
            system_id=sys_id,
            method=DetectionMethod.DESCRIPTOR_TRACK_SNIFF if sys_id else DetectionMethod.UNIDENTIFIED,
            confidence="high" if sys_id else "low",
            reason=f"Via `{file_path.name}` -> `{mdf_path.name}`: {reason}",
            primary_file=file_path,
            companion_files=tuple(mds_companions),
            disc_media_type=media or "cd",
            internal_title=opt_meta.internal_title,
            product_serial=opt_meta.product_serial,
            binary_disc_number=opt_meta.disc_number,
            binary_disc_total=opt_meta.disc_total,
        )

    # 3. Tier 1 — Deterministic Binary Header & Corruption Verification (ALL non-descriptor files!)
    bin_hit = sniff_binary_header(file_path, ext=ext)
    if isinstance(bin_hit, CorruptDownload):
        return IdentificationResult(
            system_id=None,
            method=DetectionMethod.UNIDENTIFIED,
            confidence="low",
            reason=bin_hit.reason,
            primary_file=file_path,
        )
    if isinstance(bin_hit, BinaryHeaderMatch):
        return _build_binary_header_result(file_path, bin_hit)

    # 3b. Tier 1 — Sony `.pkg` package (`\x7fPKG`: PS Vita `pkg_type == 2` or PS3 `pkg_type == 1`)
    try:
        with file_path.open("rb") as _fh:
            _lead4 = _fh.read(4)
    except OSError:
        _lead4 = b""

    if ext == ".pkg" or _lead4 == b"\x7fPKG":
        pkg_info = _inspect_sony_pkg_header(file_path, project_root=project_root)
        if pkg_info is not None:
            v_tid, v_ver, v_cat, v_title, v_cid, v_zrif, pkg_reason = pkg_info
            companions = _find_pkg_license_companions(file_path)
            return IdentificationResult(
                system_id="psvita",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason=pkg_reason,
                primary_file=file_path,
                companion_files=companions,
                vita_title_id=v_tid,
                vita_app_version=v_ver,
                vita_category=v_cat,
                vita_clean_title=v_title,
                vita_content_id=v_cid,
                vita_zrif=v_zrif,
                internal_title=v_title,
                product_serial=v_tid,
            )
        ps3_pkg = _inspect_ps3_pkg_header(file_path)
        if ps3_pkg is not None:
            p3_tid, p3_title, p3_cid, p3_reason = ps3_pkg
            rap_companions = _find_ps3_rap_companions(file_path, p3_cid)
            return IdentificationResult(
                system_id="ps3",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason=p3_reason,
                primary_file=file_path,
                companion_files=rap_companions,
                internal_title=p3_title,
                product_serial=p3_tid,
            )

    # 3c. Tier 1 — Xbox 360 STFS container (`LIVE` / `PIRS` / `CON `: Title Updates, DLC, XBLA, GOD)
    if _lead4 in STFS_MAGICS:
        stfs_info = inspect_stfs(file_path)
        if stfs_info is not None:
            cat_label = {
                "title_update": "Title Update",
                "dlc": "DLC",
                "xbla": "XBLA",
                "god": "GOD",
            }.get(stfs_info.category, "STFS Package")
            title_note = f" `{stfs_info.display_name}`" if stfs_info.display_name else ""
            mid_note = f" MediaID={stfs_info.media_id}" if stfs_info.media_id != "00000000" else ""
            return IdentificationResult(
                system_id="xbox360",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason=(
                    f"Xbox 360 STFS `{stfs_info.magic}` {cat_label}{title_note} "
                    f"[TitleID={stfs_info.title_id}{mid_note}]"
                ),
                primary_file=file_path,
                xbox360_stfs_category=stfs_info.category,
                xbox360_media_id=stfs_info.media_id if stfs_info.media_id != "00000000" else None,
                internal_title=stfs_info.display_name or stfs_info.title_name,
                product_serial=stfs_info.title_id,
            )
        if ext == ".pkg":
            return IdentificationResult(
                system_id=None,
                method=DetectionMethod.UNIDENTIFIED,
                confidence="low",
                reason=f"`.pkg` file `{file_path.name}` is not a recognized PS Vita or PS3 package",
                primary_file=file_path,
            )

    # 3c. Tier 1 — Nintendo Switch container binary magic (`PFS0` / `HEAD`+`HFS0`)
    sw_hit = _sniff_switch_container(file_path, ext, platform_hint=platform_hint)
    if sw_hit is not None:
        return sw_hit

    # 3d. Tier 1 — Optical Disc & Container Sniffing (runs regardless of extension!)
    try:
        disc_sys, disc_method, disc_reason, disc_media, disc_meta = _sniff_disc_image_with_meta(
            file_path,
            logical_size=logical_size,
            chdman_bin=chdman_bin,
        )
    except TruncatedPreviewError:
        if ext in AMBIGUOUS_DISC_EXTENSIONS:
            raise
        disc_sys, disc_method, disc_reason, disc_media, disc_meta = (
            None,
            DetectionMethod.UNIDENTIFIED,
            "",
            None,
            OpticalMetadata(),
        )
    if disc_sys is not None:
        wbfs_companions = find_wbfs_split_companions(file_path) if ext == ".wbfs" else ()
        ps3_encrypted = False
        ps3_dkey_file: Path | None = None
        companions = wbfs_companions
        final_reason = disc_reason
        if disc_sys == "ps3" and ext == ".iso":
            try:
                is_truncated_preview = (
                    logical_size is not None and file_path.stat().st_size < logical_size
                )
            except OSError:
                is_truncated_preview = False
            if not is_truncated_preview:
                ps3_encrypted = is_ps3_iso_encrypted(file_path)
            dkey_companions = find_ps3_dkey_companions(file_path, disc_meta.product_serial)
            if dkey_companions:
                companions = (*companions, *dkey_companions)
                ps3_dkey_file = dkey_companions[0]
            if ps3_encrypted:
                final_reason = f"{disc_reason} (encrypted Redump ISO)"
        return IdentificationResult(
            system_id=disc_sys,
            method=disc_method,
            confidence="high",
            reason=final_reason,
            primary_file=file_path,
            companion_files=companions,
            disc_media_type=disc_media,
            is_encrypted_ps3=ps3_encrypted,
            ps3_dkey_file=ps3_dkey_file,
            internal_title=disc_meta.internal_title,
            product_serial=disc_meta.product_serial,
            binary_disc_number=disc_meta.disc_number,
            binary_disc_total=disc_meta.disc_total,
        )

    if ext in AMBIGUOUS_DISC_EXTENSIONS:
        if platform_hint:
            try:
                eff_sz = logical_size if logical_size is not None else file_path.stat().st_size
            except OSError:
                eff_sz = 0
            if eff_sz > 0:
                return IdentificationResult(
                    system_id=platform_hint,
                    method=DetectionMethod.PLATFORM_BUCKET_HINT,
                    confidence="medium",
                    reason=f"Platform bucket hint `drop/{platform_hint}/` ({disc_reason})",
                    primary_file=file_path,
                    disc_media_type=disc_media or _media_type_for_platform_hint(platform_hint, file_size=eff_sz),
                )
        return IdentificationResult(
            system_id=None,
            method=DetectionMethod.UNIDENTIFIED,
            confidence="low",
            reason=disc_reason,
            primary_file=file_path,
            disc_media_type=disc_media,
        )

    # 4. Tier 4 — Extension Fallback (ONLY when Tier 1 found no magic & file passed corruption checks)
    if ext in UNAMBIGUOUS_EXTENSION_MAP:
        try:
            actual_size = file_path.stat().st_size
        except OSError:
            actual_size = 0
        is_truncated_preview = logical_size is not None and actual_size < logical_size

        # Formats with mandatory binary magic MUST NOT fall back to extension alone
        if ext in STRICT_MAGIC_EXTENSIONS:
            if ext == ".wua" and is_truncated_preview:
                return IdentificationResult(
                    system_id="wiiu",
                    method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
                    confidence="medium",
                    reason="Wii U `.wua` archive preview slice (ZArchive footer beyond preview window)",
                    primary_file=file_path,
                )
            return IdentificationResult(
                system_id=None,
                method=DetectionMethod.UNIDENTIFIED,
                confidence="low",
                reason=f"File `{file_path.name}` has `{ext}` extension but failed Tier-1 binary header verification",
                primary_file=file_path,
            )

        sys_id = UNAMBIGUOUS_EXTENSION_MAP[ext]
        if ext in SWITCH_EXTENSIONS:
            name_tids = extract_title_ids_from_name(file_path.name)
            if platform_hint == "switch2" or any(is_switch2_title_id(t) for t in name_tids):
                sys_id = "switch2"
            elif ext == ".nup" and name_tids and not any(is_switch2_title_id(t) for t in name_tids):
                sys_id = "switch"
        is_comp_sw = ext in COMPRESSED_SWITCH_EXTENSIONS
        wbfs_companions = find_wbfs_split_companions(file_path) if ext == ".wbfs" else ()
        vita_tid: str | None = None
        vita_ver: str | None = None
        vita_cat: str | None = None
        vita_title: str | None = None
        confidence = "medium"
        reason = f"Extension fallback `{ext}` -> {sys_id}"

        if is_comp_sw:
            reason = f"Compressed Switch package `{ext}` (requires decompression for Eden)"
        elif ext == ".vpk":
            vita_tid, vita_ver, vita_cat, vita_title = _inspect_vpk_package(file_path)
            if vita_tid:
                confidence = "high"
                ver_tag = f" v{vita_ver}" if vita_ver else ""
                title_tag = f" `{vita_title}`" if vita_title else ""
                reason = f"PS Vita `.vpk` package{title_tag} [{vita_tid}{ver_tag}]"
        elif ext == ".dpt":
            vita_tid, vita_title = _inspect_vita_dpt_file(file_path)
            if vita_tid:
                confidence = "high"
                reason = f"Cocoon FE `.dpt` Vita tag `{vita_title or file_path.stem}` [{vita_tid}]"

        return IdentificationResult(
            system_id=sys_id,
            method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
            confidence=confidence,
            reason=reason,
            primary_file=file_path,
            companion_files=wbfs_companions,
            is_compressed_switch=is_comp_sw,
            vita_title_id=vita_tid,
            vita_app_version=vita_ver,
            vita_category=vita_cat,
            vita_clean_title=vita_title,
            internal_title=vita_title,
            product_serial=vita_tid,
        )

    if platform_hint:
        try:
            eff_sz = logical_size if logical_size is not None else file_path.stat().st_size
        except OSError:
            eff_sz = 0
        if eff_sz > 0:
            return IdentificationResult(
                system_id=platform_hint,
                method=DetectionMethod.PLATFORM_BUCKET_HINT,
                confidence="medium",
                reason=f"Platform bucket hint `drop/{platform_hint}/` (unrecognized extension `{ext or '(none)'}`)",
                primary_file=file_path,
                disc_media_type=_media_type_for_platform_hint(platform_hint, file_size=eff_sz),
            )

    return IdentificationResult(
        system_id=None,
        method=DetectionMethod.UNIDENTIFIED,
        confidence="low",
        reason=f"Unrecognized file extension `{ext or '(none)'}`",
        primary_file=file_path,
    )


_WIIU_NUS_ROOT_FILES: frozenset[str] = frozenset({
    "title.tmd", "title.tik", "title.cert", "title.fst",
})


def _sanitize_wiiu_title(raw_title: str) -> str:
    """Normalize a Wii U `meta.xml` title string into a clean cross-platform filename."""
    cleaned = raw_title.replace(":", " -")
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = re.sub(r'[<>:"/\\|?*]', "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" .-_")


def _parse_wiiu_meta_xml(meta_xml: Path) -> tuple[str | None, int | None, str | None]:
    """Extract `(title_id_hex, title_version, clean_title)` from Wii U `meta/meta.xml`."""
    if not meta_xml.is_file():
        return None, None, None
    try:
        root = ET.parse(meta_xml).getroot()
    except Exception:
        return None, None, None

    tid_text = (root.findtext("title_id") or "").strip().upper()
    title_id = tid_text if re.fullmatch(r"[0-9A-F]{16}", tid_text) else None

    ver_text = (root.findtext("title_version") or "").strip()
    title_ver: int | None = int(ver_text) if ver_text.isdigit() else None

    raw_name = (
        root.findtext("longname_en")
        or root.findtext("shortname_en")
        or root.findtext("longname_ja")
        or ""
    ).strip()
    clean_title = _sanitize_wiiu_title(raw_name) if raw_name else None
    return title_id, title_ver, clean_title or None


def _parse_wiiu_tmd_header(tmd_path: Path) -> tuple[str | None, int | None]:
    """Read Title ID and Title Version from a big-endian Wii U `title.tmd` binary header."""
    try:
        data = tmd_path.read_bytes()
        if len(data) < 0x1DE:
            return None, None
        title_id = data[0x18C:0x194].hex().upper()
        title_ver = int.from_bytes(data[0x1DC:0x1DE], "big")
        return title_id, title_ver
    except OSError:
        return None, None


def _is_wiiu_encrypted_nus_blob(file_path: Path, title_root: Path) -> bool:
    """Return True for encrypted WUP/NUS files sitting at `title_root` alongside Loadiine data."""
    if file_path.parent != title_root:
        return False
    return file_path.suffix.lower() in (".app", ".h3") or file_path.name.lower() in _WIIU_NUS_ROOT_FILES


_VITA_TITLE_ID_RE = re.compile(r"\b(PCS[A-I]\d{5}|VLJM\d{5}|VLJS\d{5}|VLAS\d{5}|VCAS\d{5}|VCJS\d{5})\b", re.IGNORECASE)


def _extract_vita_sfo_metadata(
    sfo_bytes: bytes,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Extract `(title_id, app_version, category, clean_title)` from a PS Vita `sce_sys/param.sfo`.
    """
    fields = parse_sfo_bytes(sfo_bytes)
    if not fields:
        return None, None, None, None

    raw_tid = str(fields.get("TITLE_ID", "")).strip().upper()
    title_id = raw_tid if re.fullmatch(r"[A-Z]{4}\d{5}", raw_tid) else None

    raw_ver = str(fields.get("APP_VER") or fields.get("VERSION") or "").strip()
    app_ver = raw_ver if raw_ver else None

    raw_cat = str(fields.get("CATEGORY", "")).strip().lower()
    category = raw_cat if raw_cat else None

    raw_title = str(fields.get("TITLE") or fields.get("STITLE") or "").strip()
    clean_title = _sanitize_wiiu_title(raw_title) if raw_title else None

    return title_id, app_ver, category, clean_title or None


def _inspect_vpk_package(
    file_path: Path,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Peek inside a `.vpk` (ZIP archive) for `sce_sys/param.sfo` metadata."""
    try:
        if not file_path.is_file() or not zipfile.is_zipfile(file_path):
            return None, None, None, None
        with zipfile.ZipFile(file_path, "r") as zf:
            for name in zf.namelist():
                norm = name.replace("\\", "/").lstrip("/")
                if norm.lower() == "sce_sys/param.sfo" or norm.lower().endswith("/sce_sys/param.sfo"):
                    sfo_bytes = zf.read(name)
                    return _extract_vita_sfo_metadata(sfo_bytes)
    except Exception:
        pass
    return None, None, None, None


_VITA_DPT_TAG_RE = re.compile(r"\[\s*vita_game_id\s*\]\s*([A-Z]{4}\d{5})", re.IGNORECASE)


def _inspect_vita_dpt_file(file_path: Path) -> tuple[str | None, str | None]:
    """Inspect a Cocoon FE `.dpt` tag file (`[vita_game_id] PCSE00120`) for its Title ID."""
    try:
        text = file_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None, None
    m = _VITA_DPT_TAG_RE.search(text) or _VITA_TITLE_ID_RE.search(text)
    tid = m.group(1).upper() if m else None
    clean_title = sanitize_rom_stem(file_path.stem) or None
    return tid, clean_title


def _find_pkg_license_companions(pkg_path: Path) -> tuple[Path, ...]:
    """Find any companion `work.bin` or `.zrif` license files next to a Sony `.pkg`."""
    parent = pkg_path.resolve().parent
    if not parent.is_dir():
        return ()
    candidates = [
        parent / "work.bin",
        pkg_path.with_suffix(".zrif"),
        parent / f"{pkg_path.name}.zrif",
        parent / "zrif.txt",
    ]
    found: list[Path] = []
    for c in candidates:
        if c.is_file() and c.resolve() != pkg_path.resolve():
            found.append(c.resolve())
    return tuple(dict.fromkeys(found))


_ZRIF_DICT: bytes = zlib.decompress(
    base64.b64decode(
        b"eNpjYBgFo2AU0AsYAIElGt8MRJiDCAsw3xhEmIAIU4N4AwNdRxcXZ3+/EJCAkW6Ac7C7ARwYgviuQAaIdoPSzlDaBUo7QmknIM3ACIZM78+u7kx3VWYEAGJ9HV0="
    )
)


def decode_zrif_to_work_bin(zrif: str) -> bytes:
    """Decompress a NoPayStation `zRIF` base64 string into a 512-byte Sony RIF (`work.bin`)."""
    raw = base64.b64decode(zrif.strip().encode("ascii"))
    decomp = zlib.decompressobj(wbits=10, zdict=_ZRIF_DICT)
    return decomp.decompress(raw) + decomp.flush()


def encode_work_bin_to_zrif(rif_bytes: bytes) -> str:
    """Compress a 512-byte Sony RIF (`work.bin`) into a NoPayStation `zRIF` base64 string."""
    comp = zlib.compressobj(level=9, wbits=10, memLevel=8, zdict=_ZRIF_DICT)
    compressed = comp.compress(rif_bytes) + comp.flush()
    if len(compressed) % 3 != 0:
        compressed += b"\x00" * (3 - (len(compressed) % 3))
    return base64.b64encode(compressed).decode("ascii")


@functools.lru_cache(maxsize=16)
def _parse_vita_tsv_file(
    tsv_path_str: str,
    mtime_ns: int,
    file_size: int,
) -> tuple[dict[str, tuple[str, str]], dict[str, tuple[str, str]]]:
    """
    Parse a NoPayStation TSV (`PSV_GAMES.tsv`, `PSV_DLCS.tsv`) into:
      - `by_content_id`: `{CONTENT_ID_UPPER: (zrif, official_name)}`
      - `by_title_id`:   `{TITLE_ID_UPPER: (zrif, official_name)}`
    """
    _ = (mtime_ns, file_size)
    by_cid: dict[str, tuple[str, str]] = {}
    by_tid: dict[str, tuple[str, str]] = {}
    tsv_path = Path(tsv_path_str)
    try:
        lines = tsv_path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return by_cid, by_tid

    if not lines:
        return by_cid, by_tid

    headers = [h.strip().lower() for h in lines[0].split("\t")]
    tid_idx = headers.index("title id") if "title id" in headers else 0
    name_idx = headers.index("name") if "name" in headers else 2
    zrif_idx = headers.index("zrif") if "zrif" in headers else -1
    cid_idx = headers.index("content id") if "content id" in headers else -1
    is_dlc_tsv = "dlc" in tsv_path.stem.lower()

    req_cols = [c for c in (tid_idx, name_idx, zrif_idx, cid_idx) if c >= 0]
    max_col = max(req_cols) if req_cols else 0
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) <= max_col:
            continue
        tid = cols[tid_idx].strip().upper() if tid_idx >= 0 else ""
        name = cols[name_idx].strip() if name_idx >= 0 else ""
        zrif = cols[zrif_idx].strip() if zrif_idx >= 0 else ""
        cid = cols[cid_idx].strip().upper() if cid_idx >= 0 else ""

        valid_zrif = zrif if (zrif and zrif.upper() not in ("MISSING", "NOT REQUIRED", "N/A")) else ""
        if cid:
            if cid not in by_cid or (valid_zrif and not by_cid[cid][0]):
                by_cid[cid] = (valid_zrif, name)
        # Only index `by_tid` for Base Game TSVs (`PSV_GAMES.tsv`) so DLC TitleIDs don't shadow Base game zRIFs
        if tid and not is_dlc_tsv:
            if tid not in by_tid or (valid_zrif and not by_tid[tid][0]):
                by_tid[tid] = (valid_zrif, name)

    return by_cid, by_tid


def lookup_vita_tsv_zrif(
    content_id: str | None,
    title_id: str | None,
    extra_dirs: tuple[Path, ...] = (),
    project_root: Path | None = None,
) -> tuple[str | None, str | None, str | None]:
    """
    Look up `(zrif, official_title, tsv_filename)` for a PS Vita `content_id` or `title_id`
    across `tools/psvita/*.tsv` (`PSV_GAMES.tsv`, `PSV_DLCS.tsv`, `PSV_UPDATES.tsv`).
    """
    base_root = project_root if project_root is not None else Path(__file__).resolve().parent.parent
    default_psvita_dir = base_root / "tools" / "psvita"
    search_dirs: list[Path] = []
    for d in (*extra_dirs, default_psvita_dir):
        if d.is_dir() and d not in search_dirs:
            search_dirs.append(d)

    cid_key = content_id.strip().upper() if content_id else ""
    tid_key = title_id.strip().upper() if title_id else ""
    fallback_title: str | None = None

    loaded_tables: list[tuple[str, dict[str, tuple[str, str]], dict[str, tuple[str, str]]]] = []
    for folder in search_dirs:
        try:
            # Prioritize `PSV_GAMES.tsv` first, then `PSV_DLCS.tsv`, then `PSV_UPDATES.tsv`
            tsv_files = sorted(
                (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".tsv"),
                key=lambda p: (0 if "game" in p.stem.lower() else (1 if "dlc" in p.stem.lower() else 2), p.name.lower()),
            )
        except OSError:
            continue
        for tsv_p in tsv_files:
            try:
                st = tsv_p.stat()
            except OSError:
                continue
            by_cid, by_tid = _parse_vita_tsv_file(str(tsv_p.resolve()), st.st_mtime_ns, st.st_size)
            loaded_tables.append((tsv_p.name, by_cid, by_tid))

    # Pass 1: Exact Content ID match (`EP1063-PCSB00408_00-DRAGONSCROWN0001`) across all TSVs
    if cid_key:
        for tsv_name, by_cid, _ in loaded_tables:
            if cid_key in by_cid:
                zrif, name = by_cid[cid_key]
                if zrif:
                    return zrif, (name or None), tsv_name
                if name and not fallback_title:
                    fallback_title = name

    # Pass 2: Title ID match (`PCSB00408`) across non-DLC TSVs (`PSV_GAMES.tsv`)
    if tid_key:
        for tsv_name, _, by_tid in loaded_tables:
            if tid_key in by_tid:
                zrif, name = by_tid[tid_key]
                if zrif:
                    return zrif, (name or None), tsv_name
                if name and not fallback_title:
                    fallback_title = name

    return None, fallback_title, None


def _inspect_sony_pkg_header(
    file_path: Path,
    project_root: Path | None = None,
) -> tuple[str | None, str | None, str | None, str | None, str | None, str | None, str] | None:
    """
    Inspect a Sony `.pkg` file for magic `\\x7fPKG` at offset `0x00`, PS Vita Content ID
    at offset `0x30..0x54` (e.g. `UP0000-PCSE00120_00-PERSONA4GOLDEN00`), any embedded
    plaintext `\\x00PSF` (`param.sfo`) table inside the first 64 KiB header, and any matching
    `zRIF` license in `tools/psvita/*.tsv`.
    """
    try:
        with file_path.open("rb") as fh:
            head = fh.read(65536)
    except OSError:
        return None

    if len(head) < 0x54 or head[:4] != b"\x7fPKG":
        return None

    content_id = head[0x30:0x54].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    m = _VITA_TITLE_ID_RE.search(content_id) or _VITA_TITLE_ID_RE.search(file_path.stem)
    has_work_bin = bool(_find_pkg_license_companions(file_path))

    # Also check for an embedded `\x00PSF` (`param.sfo`) table in the PKG header
    sfo_tid: str | None = None
    sfo_ver: str | None = None
    sfo_cat: str | None = None
    sfo_title: str | None = None
    psf_off = head.find(b"\x00PSF")
    if psf_off != -1:
        sfo_tid, sfo_ver, sfo_cat, sfo_title = _extract_vita_sfo_metadata(head[psf_off:])

    # Offset 0x06..0x08 big-endian pkg_type: 0x0002 = PSP/PS Vita
    pkg_type = int.from_bytes(head[0x06:0x08], "big")
    if m is None and sfo_tid is None and not (pkg_type == 2 and has_work_bin):
        return None

    title_id = sfo_tid or (m.group(1).upper() if m else None)
    clean_stem = sanitize_rom_stem(file_path.stem)

    # Fallback filename heuristics if the PKG header did not embed a plaintext SFO table
    if not sfo_cat:
        upd_m = re.search(r"[\(\[]\s*(?:update|patch)\s*v?(\d+(?:\.\d+)?)?\s*[\)\]]", clean_stem, re.IGNORECASE)
        if upd_m:
            sfo_cat = "gp"
            if upd_m.group(1) and not sfo_ver:
                sfo_ver = upd_m.group(1)
        elif re.search(r"[\(\[]\s*dlc\b", clean_stem, re.IGNORECASE):
            sfo_cat = "ac"

    # Look up zRIF & official title from `tools/psvita/*.tsv` (e.g. `PSV_GAMES.tsv`) for non-update packages
    tsv_zrif: str | None = None
    tsv_title: str | None = None
    tsv_source: str | None = None
    if sfo_cat != "gp":
        tsv_zrif, tsv_raw_title, tsv_source = lookup_vita_tsv_zrif(
            content_id or None,
            title_id,
            extra_dirs=(file_path.resolve().parent,),
            project_root=project_root,
        )
        if tsv_raw_title:
            tsv_title = _sanitize_wiiu_title(tsv_raw_title)

    # Strip trailing TitleID or [UPDATE ...] bracket from fallback stem so we don't duplicate it
    if title_id:
        clean_stem = re.sub(rf"[\s_\-]*[\(\[]{re.escape(title_id)}[\)\]]", "", clean_stem, flags=re.IGNORECASE).strip()
    clean_stem = re.sub(r"[\s_\-]*[\(\[]\s*(?:update|patch)\b[^\)\]]*[\)\]]", "", clean_stem, flags=re.IGNORECASE).strip()

    clean_title = sfo_title or tsv_title or clean_stem or (f"Vita_{title_id}" if title_id else None)
    cat_labels = {"gd": "Base Game", "gp": f"Update v{sfo_ver}" if sfo_ver else "Update", "ac": "DLC"}
    cat_note = f", {cat_labels[sfo_cat]}" if sfo_cat in cat_labels else ""
    cid_note = f"Content ID `{content_id}`" if content_id else f"Title ID `{title_id}`"
    if has_work_bin:
        lic_note = " + license sidecar"
    elif tsv_zrif and tsv_source:
        lic_note = f" + zRIF from `{tsv_source}`"
    else:
        lic_note = ""
    return (
        title_id,
        sfo_ver,
        sfo_cat,
        clean_title,
        content_id or None,
        tsv_zrif,
        f"Sony PS Vita `.pkg` ({cid_note}{cat_note}{lic_note})",
    )


def _detect_psvita_trees(
    root_resolved: Path,
    all_files: list[Path],
    claimed: set[Path],
    project_root: Path | None = None,
) -> list[IdentificationResult]:
    """
    Pass 0c: Detect unpacked PS Vita NoNpDrm / MaiDump / Vitamin folders (`sce_sys/param.sfo`)
    and Sony `.pkg` packages (+ companion `work.bin`/`.zrif`).
    """
    results: list[IdentificationResult] = []

    # 1. Detect `sce_sys/param.sfo` package trees
    sfo_files = [
        f for f in all_files
        if f not in claimed
        and f.name.lower() == "param.sfo"
        and f.parent.name.lower() == "sce_sys"
    ]
    if sfo_files:
        # Sort shallowest package roots first
        sfo_files.sort(key=lambda p: (len(p.parts), str(p).lower()))
        grouped_by_tid: dict[str, list[tuple[Path, Path, str | None, str | None, str | None, str | None]]] = {}

        for sfo_path in sfo_files:
            pkg_root = sfo_path.parent.parent
            try:
                sfo_bytes = sfo_path.read_bytes()
            except OSError:
                sfo_bytes = b""
            tid, app_ver, category, clean_title = _extract_vita_sfo_metadata(sfo_bytes)
            # Fallback to parent folder name if `param.sfo` was a 0-byte placeholder or lacked TITLE_ID
            if not tid:
                m_dir = _VITA_TITLE_ID_RE.search(pkg_root.name) or _VITA_TITLE_ID_RE.search(str(pkg_root))
                if m_dir:
                    tid = m_dir.group(1).upper()
            group_key = tid or str(pkg_root).lower()
            grouped_by_tid.setdefault(group_key, []).append(
                (sfo_path, pkg_root, tid, app_ver, category, clean_title)
            )

        for _gkey, entries in grouped_by_tid.items():
            # Prioritize Base game (`gd`) as primary entry when Base + Patch (`gp`) + DLC (`ac`) coexist
            entries.sort(key=lambda item: (0 if item[4] == "gd" else (1 if item[4] == "gp" else 2), str(item[0]).lower()))
            primary_sfo, primary_root, primary_tid, primary_ver, primary_cat, primary_title = entries[0]

            #Pick highest version if an update (`gp`) is bundled alongside Base (`gd`)
            best_ver = primary_ver
            for _, _, _, e_ver, e_cat, _ in entries:
                if e_cat == "gp" and e_ver:
                    best_ver = e_ver

            pkg_roots = [e[1] for e in entries]
            pkg_root_set = set(pkg_roots)
            tree_files: list[Path] = []
            for f in all_files:
                if f in claimed:
                    continue
                if any(f.is_relative_to(r) for r in pkg_roots):
                    claimed.add(f)
                    # Strip OS metadata junk anywhere in tree and ROM-site watermark sidecars at package root
                    if is_ignored_metadata_file(f) or (
                        f.parent in pkg_root_set and f.suffix.lower() in IGNORED_SIDECAR_EXTENSIONS
                    ):
                        continue
                    tree_files.append(f)

            # Also claim any non-ROM sidecars / OS metadata sitting outside `pkg_roots` so they aren't quarantined
            for f in all_files:
                if f not in claimed and (
                    f.suffix.lower() in IGNORED_SIDECAR_EXTENSIONS
                    or is_ignored_metadata_file(f)
                ):
                    claimed.add(f)

            if not primary_title:
                for _, r_dir, _, _, _, t_cand in entries:
                    if t_cand:
                        primary_title = t_cand
                        break
                    if (
                        r_dir != root_resolved
                        and not re.match(r"^(?:job_|_inspect_|src_|app$|patch$|addcont$)", r_dir.name, re.IGNORECASE)
                        and not _VITA_TITLE_ID_RE.fullmatch(r_dir.name)
                    ):
                        primary_title = sanitize_rom_stem(r_dir.name)
                        break

            cat_labels = {
                "gd": "Base Game",
                "gp": "Update/Patch",
                "ac": "DLC",
            }
            if len(entries) > 1:
                pkg_summary = f"{len(entries)} Vita packages (Base/Update/DLC)"
            else:
                pkg_summary = f"Vita {cat_labels.get(primary_cat or '', 'NoNpDrm')} folder"
            tid_note = f" [{primary_tid}]" if primary_tid else ""
            ver_note = f" v{best_ver}" if best_ver else ""
            title_note = f" `{primary_title}`" if primary_title else ""

            results.append(
                IdentificationResult(
                    system_id="psvita",
                    method=DetectionMethod.BINARY_MAGIC if primary_tid else DetectionMethod.UNAMBIGUOUS_EXTENSION,
                    confidence="high",
                    reason=f"PS Vita `sce_sys/param.sfo` ({pkg_summary}{title_note}{tid_note}{ver_note}, {len(tree_files)} files)",
                    primary_file=primary_sfo,
                    companion_files=tuple(f for f in tree_files if f != primary_sfo),
                    vita_title_id=primary_tid,
                    vita_app_version=best_ver,
                    vita_category=primary_cat if len(entries) == 1 else "bundle",
                    vita_clean_title=primary_title,
                )
            )

    # 2. Detect `.pkg` files and claim their companion `work.bin` / `.zrif` before Pass 3
    pkg_files = [f for f in all_files if f not in claimed and f.suffix.lower() == ".pkg"]
    for pkg_path in pkg_files:
        pkg_res = identify_single_file(pkg_path, project_root=project_root)
        if pkg_res.system_id == "psvita":
            claimed.add(pkg_path)
            for comp in pkg_res.companion_files:
                claimed.add(comp.resolve())
            results.append(pkg_res)

    return results


_PS3_TITLE_ID_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:BL|BC|NP)[A-Z]{2}\d{5}|[A-Z]{4}\d{5})(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def find_ps3_dkey_companions(iso_path: Path, product_serial: str | None = None) -> tuple[Path, ...]:
    """Find any companion `.dkey` / `.key` disc key file next to a PlayStation 3 `.iso`."""
    parent = iso_path.resolve().parent
    if not parent.is_dir():
        return ()
    candidates: list[Path] = []
    stem = iso_path.stem
    for suffix in (".dkey", ".key"):
        hit = _find_case_insensitive_file(parent, f"{stem}{suffix}")
        if hit is not None and is_valid_dkey_file(hit):
            candidates.append(hit.resolve())
    if product_serial:
        serial_clean = product_serial.strip()
        serial_compact = re.sub(r"[^A-Za-z0-9]", "", serial_clean)
        for ser in dict.fromkeys((serial_clean, serial_compact)):
            if not ser:
                continue
            for suffix in (".dkey", ".key"):
                hit = _find_case_insensitive_file(parent, f"{ser}{suffix}")
                if hit is not None and is_valid_dkey_file(hit):
                    candidates.append(hit.resolve())

    # Fallback for extracted single-game archives where the `.dkey` filename differs slightly
    if not candidates:
        try:
            dir_files = [e for e in parent.iterdir() if e.is_file()]
            isos = [e for e in dir_files if e.suffix.lower() == ".iso"]
            dkeys = [e for e in dir_files if e.suffix.lower() in PS3_DKEY_EXTENSIONS and is_valid_dkey_file(e)]
            if len(isos) == 1 and len(dkeys) == 1:
                candidates.append(dkeys[0].resolve())
        except OSError:
            pass

    iso_res = iso_path.resolve()
    return tuple(dict.fromkeys(c for c in candidates if c.is_file() and c != iso_res))


def _find_ps3_rap_companions(pkg_path: Path, content_id: str | None = None) -> tuple[Path, ...]:
    """Find any companion `.rap` license file next to a PlayStation 3 `.pkg`."""
    parent = pkg_path.resolve().parent
    if not parent.is_dir():
        return ()
    candidates: list[Path] = []
    if content_id:
        rap_cid = _find_case_insensitive_file(parent, f"{content_id}.rap")
        if rap_cid is not None:
            candidates.append(rap_cid.resolve())
    rap_stem = _find_case_insensitive_file(parent, f"{pkg_path.stem}.rap")
    if rap_stem is not None:
        candidates.append(rap_stem.resolve())
    pkg_res = pkg_path.resolve()
    return tuple(dict.fromkeys(c for c in candidates if c.is_file() and c != pkg_res))


def _inspect_ps3_pkg_header(
    file_path: Path,
) -> tuple[str | None, str | None, str | None, str] | None:
    """
    Inspect a PlayStation 3 `.pkg` file (`\\x7fPKG` magic at `0x00` and big-endian `pkg_type == 1`
    at `0x06..0x08`). Returns `(title_id, clean_title, content_id, reason)` or `None`.
    """
    try:
        with file_path.open("rb") as fh:
            head = fh.read(65536)
    except OSError:
        return None

    if len(head) < 0x54 or head[:4] != b"\x7fPKG":
        return None

    pkg_type = int.from_bytes(head[0x06:0x08], "big")
    if pkg_type != 1:
        return None

    content_id = head[0x30:0x54].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    m = _PS3_TITLE_ID_RE.search(content_id) or _PS3_TITLE_ID_RE.search(file_path.stem)

    sfo_tid: str | None = None
    sfo_title: str | None = None
    psf_off = head.find(b"\x00PSF")
    if psf_off != -1:
        sfo_fields = parse_sfo_bytes(head[psf_off:])
        raw_tid = str(sfo_fields.get("TITLE_ID", "")).strip().upper()
        if re.fullmatch(r"[A-Z]{4}\d{5}", raw_tid):
            sfo_tid = raw_tid
        raw_t = str(sfo_fields.get("TITLE", "")).strip()
        if raw_t:
            sfo_title = _sanitize_wiiu_title(raw_t)

    title_id = sfo_tid or (m.group(1).upper() if m else None)
    cid_note = f"Content ID `{content_id}`" if content_id else (f"Title ID `{title_id}`" if title_id else "pkg_type=1")
    return (
        title_id,
        sfo_title,
        content_id or None,
        f"Sony PlayStation 3 `.pkg` (`\\x7fPKG`, pkg_type=1, {cid_note})",
    )


def _detect_ps3_jb_trees(
    root_resolved: Path,
    all_files: list[Path],
    claimed: set[Path],
) -> list[IdentificationResult]:
    """Pass 0d: Detect unpacked PlayStation 3 Jailbreak folder trees (`PS3_GAME/PARAM.SFO`)."""
    results: list[IdentificationResult] = []
    sfo_files = [
        f for f in all_files
        if f not in claimed
        and f.name.lower() == "param.sfo"
        and f.parent.name.lower() == "ps3_game"
    ]
    if not sfo_files:
        return results

    sfo_files.sort(key=lambda p: (len(p.parts), str(p).lower()))
    for sfo_path in sfo_files:
        if sfo_path in claimed:
            continue
        ps3_game_dir = sfo_path.parent
        # Standard layout: `<GameRoot>/PS3_GAME/PARAM.SFO` (+ optional `PS3_DISC.SFB` / `PS3_UPDATE/`)
        # If user dropped `PS3_GAME/` directly as `root_resolved`, keep `ps3_game_dir` as root.
        game_root = ps3_game_dir.parent if ps3_game_dir != root_resolved else ps3_game_dir

        try:
            sfo_bytes = sfo_path.read_bytes()
        except OSError:
            sfo_bytes = b""
        sfo_fields = parse_sfo_bytes(sfo_bytes)
        raw_tid = str(sfo_fields.get("TITLE_ID", "")).strip().upper()
        title_id = raw_tid if re.fullmatch(r"[A-Z]{4}\d{5}", raw_tid) else None
        raw_title = str(sfo_fields.get("TITLE", "")).strip()
        clean_title = _sanitize_wiiu_title(raw_title) if raw_title else None

        tree_files: list[Path] = []
        for f in all_files:
            if f in claimed:
                continue
            if f.is_relative_to(game_root):
                claimed.add(f)
                if is_ignored_metadata_file(f) or (
                    f.parent == game_root and is_ignored_sidecar_file(f)
                ):
                    continue
                tree_files.append(f)

        tid_note = f" [{title_id}]" if title_id else ""
        title_note = f" `{clean_title}`" if clean_title else ""
        results.append(
            IdentificationResult(
                system_id="ps3",
                method=DetectionMethod.BINARY_MAGIC if (title_id or clean_title) else DetectionMethod.UNAMBIGUOUS_EXTENSION,
                confidence="high",
                reason=f"PlayStation 3 JB folder (`PS3_GAME/PARAM.SFO`{title_note}{tid_note}, {len(tree_files)} files)",
                primary_file=sfo_path,
                companion_files=tuple(f for f in tree_files if f != sfo_path),
                internal_title=clean_title,
                product_serial=title_id,
            )
        )
    return results


def _has_xex2_magic(path: Path) -> bool:
    """Return True if `path` starts with the 4-byte Xbox 360 `XEX2` executable header."""
    try:
        with path.open("rb") as fh:
            return fh.read(4) == XEX2_MAGIC
    except OSError:
        return False


def _detect_xbox360_xex_trees(
    root_resolved: Path,
    all_files: list[Path],
    claimed: set[Path],
) -> list[IdentificationResult]:
    """Pass 0e: Detect unpacked Xbox 360 XEX folder trees (`default.xex` with `XEX2` magic)."""
    results: list[IdentificationResult] = []
    xex_files = [
        f for f in all_files
        if f not in claimed
        and f.name.lower() == "default.xex"
        and _has_xex2_magic(f)
    ]
    if not xex_files:
        return results

    xex_files.sort(key=lambda p: (len(p.parts), str(p).lower()))
    for xex_path in xex_files:
        if xex_path in claimed:
            continue
        game_root = xex_path.parent
        tree_files: list[Path] = []
        for f in all_files:
            if f in claimed:
                continue
            if f.is_relative_to(game_root):
                claimed.add(f)
                if is_ignored_metadata_file(f) or (
                    f.parent == game_root and is_ignored_sidecar_file(f)
                ):
                    continue
                tree_files.append(f)

        results.append(
            IdentificationResult(
                system_id="xbox360",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason=f"Xbox 360 XEX folder (`default.xex` `XEX2`, {len(tree_files)} files)",
                primary_file=xex_path,
                companion_files=tuple(f for f in tree_files if f != xex_path),
            )
        )
    return results


def _detect_wiiu_loadiine_trees(
    root_resolved: Path,
    candidate_dirs: list[Path],
    all_files: list[Path],
    claimed: set[Path],
) -> list[IdentificationResult]:
    """Pass 0a: Detect unpacked Wii U Loadiine/Cemu folders (`code/*.rpx` + optional `content/` + `meta/`)."""
    results: list[IdentificationResult] = []
    for cand_dir in candidate_dirs:
        code_dir = cand_dir / "code"
        if not code_dir.is_dir():
            continue
        rpx_files = sorted(
            f.resolve() for f in code_dir.iterdir()
            if f.is_file() and f.suffix.lower() == ".rpx" and f.resolve() not in claimed
        )
        if not rpx_files:
            continue

        tree_files = [f for f in all_files if f.is_relative_to(cand_dir)]
        claimed.update(tree_files)
        decrypted_files = [f for f in tree_files if not _is_wiiu_encrypted_nus_blob(f, cand_dir)]
        skipped_nus_count = len(tree_files) - len(decrypted_files)

        tid, tver, xml_title = _parse_wiiu_meta_xml(cand_dir / "meta" / "meta.xml")
        if xml_title:
            clean_title = xml_title
        elif cand_dir != root_resolved and not re.match(r"^(?:job_|_inspect_|src_)", cand_dir.name):
            clean_title = sanitize_rom_stem(cand_dir.name)
        else:
            clean_title = None

        extra_note = (
            f"; skipped {skipped_nus_count} duplicate encrypted WUP/NUS files"
            if skipped_nus_count > 0
            else ""
        )
        results.append(
            IdentificationResult(
                system_id="wiiu",
                method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
                confidence="high",
                reason=(
                    f"Wii U Loadiine title folder (`{rpx_files[0].name}`, "
                    f"{len(decrypted_files)} files{extra_note})"
                ),
                primary_file=rpx_files[0],
                companion_files=tuple(f for f in decrypted_files if f != rpx_files[0]),
                wiiu_title_id=tid,
                wiiu_title_version=tver,
                wiiu_clean_title=clean_title,
            )
        )
    return results


def _detect_wiiu_encrypted_nus_trees(
    root_resolved: Path,
    candidate_dirs: list[Path],
    all_files: list[Path],
    claimed: set[Path],
) -> list[IdentificationResult]:
    """Pass 0b: Detect encrypted-only Wii U WUP/NUS folders (`title.tmd` + `title.tik`/`*.app`)."""
    results: list[IdentificationResult] = []
    for cand_dir in candidate_dirs:
        tmd_candidates = [
            f for f in all_files
            if f.parent == cand_dir and f.name.lower() == "title.tmd" and f not in claimed
        ]
        if not tmd_candidates:
            continue
        dir_files = [f for f in all_files if f.is_relative_to(cand_dir) and f not in claimed]
        has_wup_payload = any(
            f.parent == cand_dir and (f.suffix.lower() == ".app" or f.name.lower() == "title.tik")
            for f in dir_files
        )
        if not has_wup_payload:
            continue

        tmd_path = tmd_candidates[0]
        claimed.update(dir_files)
        tid, tver = _parse_wiiu_tmd_header(tmd_path)
        fallback_name = (
            sanitize_rom_stem(cand_dir.name)
            if cand_dir != root_resolved and not re.match(r"^(?:job_|_inspect_|src_)", cand_dir.name)
            else (f"WiiU_{tid}" if tid else None)
        )
        results.append(
            IdentificationResult(
                system_id="wiiu",
                method=DetectionMethod.BINARY_MAGIC,
                confidence="high",
                reason=f"Encrypted Wii U WUP/NUS package (`{tmd_path.name}`, {len(dir_files)} files)",
                primary_file=tmd_path,
                companion_files=tuple(f for f in dir_files if f != tmd_path),
                is_encrypted_wiiu=True,
                wiiu_title_id=tid,
                wiiu_title_version=tver,
                wiiu_clean_title=fallback_name,
            )
        )
    return results


def _detect_switch_family_bundles(
    all_files: list[Path],
    claimed: set[Path],
    platform_hint: str | None = None,
) -> list[IdentificationResult]:
    """Pass 1: Group multi-file Nintendo Switch / Switch 2 bundles by TitleID family (or parent folder if untagged)."""
    results: list[IdentificationResult] = []
    switch_files = [p for p in all_files if p.suffix.lower() in SWITCH_EXTENSIONS and p not in claimed]
    switch_groups: dict[tuple[str, str], list[Path]] = {}
    for sw_path in switch_files:
        try:
            with sw_path.open("rb") as _fh:
                _head64 = _fh.read(64)
            if sniff_corrupt_or_html(_head64, ext=sw_path.suffix.lower()) is not None:
                continue  # Leave corrupt HTML/web error pages for Pass 3 quarantine
        except OSError:
            pass
        tids = extract_switch_title_ids_from_file(sw_path)
        if tids:
            fam_id, _ = classify_switch_title_id(tids[0])
            group_key = ("tid", fam_id)
        else:
            group_key = ("dir", str(sw_path.parent).lower())
        switch_groups.setdefault(group_key, []).append(sw_path)

    for (key_kind, key_val), group in switch_groups.items():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=switch_package_sort_key)
        has_compressed = any(p.suffix.lower() in COMPRESSED_SWITCH_EXTENSIONS for p in ordered)
        has_nup = any(p.suffix.lower() == ".nup" for p in ordered)
        is_sw2 = (
            platform_hint == "switch2"
            or (key_kind == "tid" and is_switch2_title_id(key_val))
            or has_nup
        )
        primary = ordered[0]
        companions = tuple(ordered[1:])
        claimed.update(ordered)
        fam_label = f" [{key_val}]" if key_kind == "tid" else ""
        if is_sw2:
            results.append(
                IdentificationResult(
                    system_id="switch2",
                    method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
                    confidence="high",
                    reason=(
                        f"Multi-file Switch 2 bundle{fam_label} ({len(ordered)} files: Base/Update/DLC) "
                        "ready for single `.nup` merge"
                    ),
                    primary_file=primary,
                    companion_files=companions,
                    is_compressed_switch=has_compressed,
                    is_multifile_switch=True,
                )
            )
        else:
            results.append(
                IdentificationResult(
                    system_id="switch",
                    method=DetectionMethod.UNAMBIGUOUS_EXTENSION,
                    confidence="high",
                    reason=(
                        f"Multi-file Switch bundle{fam_label} ({len(ordered)} files: Base/Update/DLC) "
                        "ready for single `.xci` merge via squirrel"
                    ),
                    primary_file=primary,
                    companion_files=companions,
                    is_compressed_switch=has_compressed,
                    is_multifile_switch=True,
                )
            )
    return results


def _detect_disc_descriptors(
    all_files: list[Path],
    claimed: set[Path],
    sizes: dict[Path, int],
    platform_hint: str | None = None,
) -> list[IdentificationResult]:
    """Pass 2: Process `.gdi`/`.cue` first, then unclaimed `.ccd`/`.mds`, claiming companion tracks/sidecars."""
    results: list[IdentificationResult] = []
    primary_descs = [p for p in all_files if p.suffix.lower() in (".gdi", ".cue") and p not in claimed]
    for desc_path in primary_descs:
        tracks = parse_gdi_tracks(desc_path) if desc_path.suffix.lower() == ".gdi" else parse_cue_tracks(desc_path)
        track01_size = sizes.get(tracks[0].resolve()) if tracks else None
        res = identify_single_file(
            desc_path,
            logical_size=track01_size,
            logical_sizes=sizes,
            platform_hint=platform_hint,
        )
        claimed.add(desc_path)
        for trk in res.companion_files:
            claimed.add(trk.resolve())
        results.append(res)

    secondary_descs = [p for p in all_files if p.suffix.lower() in (".ccd", ".mds") and p not in claimed]
    for desc_path in secondary_descs:
        comps = parse_ccd_companions(desc_path) if desc_path.suffix.lower() == ".ccd" else parse_mds_companions(desc_path)
        if not comps:
            continue  # Leave orphan `.ccd`/`.mds` without backing `.img`/`.mdf` to be ignored as sidecar
        main_size = sizes.get(comps[0].resolve())
        res = identify_single_file(
            desc_path,
            logical_size=main_size,
            logical_sizes=sizes,
            platform_hint=platform_hint,
        )
        claimed.add(desc_path)
        for comp in res.companion_files:
            claimed.add(comp.resolve())
        results.append(res)
    return results


def _detect_standalone_files(
    all_files: list[Path],
    claimed: set[Path],
    sizes: dict[Path, int],
    chdman_bin: Path | None,
    project_root: Path | None = None,
    platform_hint: str | None = None,
) -> list[IdentificationResult]:
    """Pass 3: Identify remaining standalone files, skipping harmless sidecars (`.wbfs` before `.wbf1`..`.wbf9`)."""
    results: list[IdentificationResult] = []
    ordered_files = sorted(
        all_files,
        key=lambda p: (0 if p.suffix.lower() in (".wbfs", ".pkg") else 1, str(p).lower()),
    )
    for file_path in ordered_files:
        if file_path in claimed:
            continue
        if (
            is_ignored_sidecar_file(file_path)
            or is_ignored_metadata_file(file_path)
        ):
            continue
        res = identify_single_file(
            file_path,
            logical_size=sizes.get(file_path),
            chdman_bin=chdman_bin,
            project_root=project_root,
            platform_hint=platform_hint,
        )
        claimed.add(file_path)
        for comp in res.companion_files:
            claimed.add(comp.resolve())
        results.append(res)
    return results


def find_structured_game_roots(root_dir: Path) -> set[Path]:
    """
    Locate unpacked single-game directory roots inside `root_dir` whose internal files
    (including game assets with archive extensions like PS Vita `data/settings.zip`,
    Wii U `content/*.gz`, or PS3 `USRDIR/*.zip`) must NEVER be unpacked as nested ROM
    archives or excluded from the game tree:
      - PS Vita trees (`<pkg_root>/sce_sys/param.sfo`)
      - PlayStation 3 JB trees (`<game_root>/PS3_GAME/PARAM.SFO`)
      - Wii U Loadiine trees (`<game_root>/code/*.rpx`)
      - Wii U encrypted WUP/NUS trees (`<game_root>/title.tmd` + `title.tik` / `*.app`)
    """
    root_resolved = root_dir.resolve()
    game_roots: set[Path] = set()
    tmd_dirs: list[Path] = []

    try:
        entries = list(root_resolved.rglob("*"))
    except OSError:
        return game_roots

    for p in entries:
        if not p.is_file():
            continue
        name_low = p.name.lower()
        parent_low = p.parent.name.lower()

        if name_low == "param.sfo" and parent_low == "sce_sys":
            game_roots.add(p.parent.parent.resolve())
        elif name_low == "param.sfo" and parent_low == "ps3_game":
            ps3_dir = p.parent.resolve()
            game_roots.add(ps3_dir.parent.resolve() if ps3_dir != root_resolved else ps3_dir)
        elif name_low == "default.xex" and _has_xex2_magic(p):
            game_roots.add(p.parent.resolve())
        elif p.suffix.lower() == ".rpx" and parent_low == "code":
            game_roots.add(p.parent.parent.resolve())
        elif name_low == "title.tmd":
            tmd_dirs.append(p.parent.resolve())

    for d in tmd_dirs:
        if d in game_roots:
            continue
        try:
            if any(
                f.is_file() and (f.name.lower() == "title.tik" or f.suffix.lower() == ".app")
                for f in d.iterdir()
            ):
                game_roots.add(d)
        except OSError:
            continue

    return game_roots


def identify_directory(
    directory: Path,
    logical_sizes: dict[Path, int] | None = None,
    chdman_bin: Path | None = None,
    project_root: Path | None = None,
    platform_hint: str | None = None,
) -> list[IdentificationResult]:
    """
    Identify all logical game units inside an extracted staging directory or dropped folder:
      - Pass 0a/0b: Wii U Loadiine `{code, content, meta}` or encrypted WUP/NUS trees.
      - Pass 0c: PS Vita `sce_sys/param.sfo` trees & `.pkg` packages.
      - Pass 1: Multi-file Switch bundles (Base + Update + DLC) grouped by TitleID family.
      - Pass 2: `.gdi`, `.cue`, `.ccd`, and `.mds` descriptors grouped with all referenced tracks/sidecars.
      - Pass 3: Standalone ROMs/disc images (skipping harmless sidecar files; `.wbfs` claims `.wbf1`..`.wbf9`).
    """
    sizes = logical_sizes or {}
    root_resolved = directory.resolve()
    structured_roots = find_structured_game_roots(root_resolved)

    def _in_structured_tree(resolved_path: Path) -> bool:
        return any(resolved_path.is_relative_to(r) for r in structured_roots)

    all_files: list[Path] = []
    for p in directory.rglob("*"):
        if not p.is_file() or is_ignored_metadata_file(p):
            continue
        rp = p.resolve()
        if not _in_structured_tree(rp) and (is_archive(p) or is_secondary_multipart_volume(p)):
            continue
        all_files.append(rp)
    all_files.sort(key=lambda p: str(p).lower())

    claimed: set[Path] = set()
    candidate_dirs = sorted(
        {root_resolved, *(p.parent for p in all_files)},
        key=lambda d: (len(d.parts), str(d).lower()),
    )

    results: list[IdentificationResult] = []
    results.extend(_detect_wiiu_loadiine_trees(root_resolved, candidate_dirs, all_files, claimed))
    results.extend(_detect_wiiu_encrypted_nus_trees(root_resolved, candidate_dirs, all_files, claimed))
    results.extend(_detect_psvita_trees(root_resolved, all_files, claimed, project_root=project_root))
    results.extend(_detect_ps3_jb_trees(root_resolved, all_files, claimed))
    results.extend(_detect_xbox360_xex_trees(root_resolved, all_files, claimed))
    results.extend(_detect_switch_family_bundles(all_files, claimed, platform_hint=platform_hint))
    results.extend(_detect_disc_descriptors(all_files, claimed, sizes, platform_hint=platform_hint))
    results.extend(
        _detect_standalone_files(
            all_files,
            claimed,
            sizes,
            chdman_bin,
            project_root=project_root,
            platform_hint=platform_hint,
        )
    )
    return results
