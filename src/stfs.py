"""Pure-Python, zero-dependency Xbox 360 STFS (`LIVE` / `PIRS` / `CON `) reader and extractor.

Supports:
  - Binary header inspection (`LIVE`, `PIRS`, `CON `) extracting Content Type, Title ID,
    Media ID, Display Name, and STFS volume metadata.
  - Classifying Xbox 360 STFS packages:
      * Title Updates (`0x000B0000` — Installer / TU containing `default.xexp`)
      * Marketplace DLC (`0x00000002`)
      * Xbox Live Arcade (`0x000D0000`)
      * Games on Demand (`0x00007000`)
  - Pure-Python STFS filesystem extraction (both consecutive and hash-chained block
    allocation, read-only `LIVE`/`PIRS` and read-write `CON ` hash table layouts)
    with Zip-Slip path safety.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import struct
from typing import BinaryIO


STFS_MAGICS: frozenset[bytes] = frozenset({b"LIVE", b"PIRS", b"CON "})
STFS_BLOCK_SIZE: int = 0x1000  # 4096 bytes
STFS_ENTRIES_PER_HASH_TABLE: int = 170  # 0xAA
STFS_BLOCKS_PER_L1_TABLE: int = STFS_ENTRIES_PER_HASH_TABLE * STFS_ENTRIES_PER_HASH_TABLE  # 28900

# Xbox 360 STFS Content Type constants (at header offset `0x344`, uint32 big-endian)
CONTENT_TYPE_DLC: int = 0x00000002
CONTENT_TYPE_GOD: int = 0x00007000
CONTENT_TYPE_INSTALLER_TU: int = 0x000B0000
CONTENT_TYPE_ARCADE: int = 0x000D0000
CONTENT_TYPE_COMMUNITY_GAME: int = 0x02000000

CONTENT_TYPE_NAMES: dict[int, str] = {
    CONTENT_TYPE_DLC: "dlc",
    CONTENT_TYPE_GOD: "god",
    CONTENT_TYPE_INSTALLER_TU: "title_update",
    CONTENT_TYPE_ARCADE: "xbla",
    CONTENT_TYPE_COMMUNITY_GAME: "indie",
}

_WIN_INVALID_CHARS: frozenset[str] = frozenset('<>:"|?*')


class StfsError(RuntimeError):
    """Raised when an STFS container is malformed, truncated, or unsafe to extract."""


@dataclass(frozen=True, slots=True)
class StfsInfo:
    """Header metadata parsed from an Xbox 360 STFS (`LIVE`/`PIRS`/`CON `) container."""

    magic: str  # "LIVE", "PIRS", or "CON "
    content_type: int
    category: str  # "title_update", "dlc", "xbla", "god", "other"
    title_id: str  # 8 uppercase hex chars (e.g. "53450812")
    media_id: str  # 8 uppercase hex chars (e.g. "4BED0DDE")
    display_name: str | None
    title_name: str | None
    header_size: int
    first_block_offset: int
    read_only_format: bool
    file_table_block_count: int
    file_table_block_num: int
    total_allocated_blocks: int


@dataclass(frozen=True, slots=True)
class StfsFileEntry:
    """Single file or directory entry inside an STFS file table."""

    index: int
    name: str
    is_dir: bool
    is_consecutive: bool
    valid_blocks: int
    starting_block: int
    path_indicator: int  # 0xFFFF = root directory
    file_size: int


@dataclass(frozen=True, slots=True)
class StfsExtractResult:
    """Summary returned after extracting an STFS package into a target folder."""

    dest_dir: Path
    files_extracted: int
    bytes_extracted: int
    extracted_paths: tuple[Path, ...]


def _decode_utf16be_field(raw: bytes) -> str | None:
    if not raw:
        return None
    text = raw.decode("utf-16-be", errors="ignore").split("\x00", 1)[0].strip()
    return text or None


def _sanitize_name(name: str) -> str:
    if not name or name in (".", ".."):
        raise StfsError(f"Unsafe STFS entry name: {name!r}")
    if "/" in name or "\\" in name or "\x00" in name:
        raise StfsError(f"Path separator or NUL byte in STFS entry name: {name!r}")
    if os.name == "nt":
        cleaned = "".join("_" if (ch in _WIN_INVALID_CHARS or ord(ch) < 32) else ch for ch in name)
        cleaned = cleaned.rstrip(" .")
        if not cleaned or cleaned in (".", ".."):
            raise StfsError(f"Unsafe Windows STFS entry name: {name!r}")
        return cleaned
    return name


def inspect_stfs_stream(fh: BinaryIO, file_size: int) -> StfsInfo | None:
    """Parse Xbox 360 STFS header metadata from an open binary stream.

    Returns `None` if the stream does not begin with a valid STFS magic (`LIVE`/`PIRS`/`CON `)
    and plausible STFS volume descriptor (`0x24` byte descriptor at `0x379`).
    """
    if file_size < 0x1000:
        return None
    fh.seek(0)
    hdr = fh.read(min(file_size, 0x1800))
    if len(hdr) < 0x400:
        return None
    magic_bytes = hdr[0:4]
    if magic_bytes not in STFS_MAGICS:
        return None

    # Validate STFS Volume Descriptor size (`0x24` at offset `0x379`)
    vd_size = hdr[0x379]
    if vd_size != 0x24:
        return None

    header_size = struct.unpack_from(">I", hdr, 0x340)[0]
    content_type = struct.unpack_from(">I", hdr, 0x344)[0]
    media_id_int = struct.unpack_from(">I", hdr, 0x354)[0]
    title_id_int = struct.unpack_from(">I", hdr, 0x360)[0]

    # Sanity check header_size (typically 0x971A for CON, 0xAD0E+ for LIVE/PIRS)
    if header_size < 0x1000 or header_size > 0x100000:
        return None

    first_block_offset = (header_size + 0xFFF) & ~0xFFF

    block_sep = hdr[0x37B]
    read_only_format = bool(block_sep & 0x01)
    file_table_block_count = struct.unpack_from("<H", hdr, 0x37C)[0]
    file_table_block_num = int.from_bytes(hdr[0x37E:0x381], "little")
    total_allocated_blocks = struct.unpack_from(">I", hdr, 0x395)[0]

    display_name = _decode_utf16be_field(hdr[0x411:0x491]) if len(hdr) >= 0x491 else None
    title_name = _decode_utf16be_field(hdr[0x1691:0x1711]) if len(hdr) >= 0x1711 else None

    category = CONTENT_TYPE_NAMES.get(content_type, "other")

    return StfsInfo(
        magic=magic_bytes.decode("ascii"),
        content_type=content_type,
        category=category,
        title_id=f"{title_id_int:08X}",
        media_id=f"{media_id_int:08X}",
        display_name=display_name,
        title_name=title_name,
        header_size=header_size,
        first_block_offset=first_block_offset,
        read_only_format=read_only_format,
        file_table_block_count=file_table_block_count,
        file_table_block_num=file_table_block_num,
        total_allocated_blocks=total_allocated_blocks,
    )


def inspect_stfs(path: Path) -> StfsInfo | None:
    """Inspect a file on disk for an Xbox 360 STFS (`LIVE`/`PIRS`/`CON `) header."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            return inspect_stfs_stream(fh, size)
    except OSError:
        return None


def _table_spacing_blocks(info: StfsInfo) -> int:
    return 1 if info.read_only_format else 2


def _backing_data_block_offset(info: StfsInfo, data_block: int) -> int:
    """Convert a logical STFS data block index to its byte offset inside the container."""
    spacing = _table_spacing_blocks(info)
    # Every 170 data blocks are preceded by an L0 hash table; L1 tables begin at block 170,
    # and the L2 table begins at block 28,900 (170 * 170).
    l0_tables = (data_block // STFS_ENTRIES_PER_HASH_TABLE) + 1
    backing = data_block + l0_tables * spacing
    if data_block >= STFS_ENTRIES_PER_HASH_TABLE:
        l1_tables = (data_block // STFS_BLOCKS_PER_L1_TABLE) + 1
        backing += l1_tables * spacing
    if data_block >= STFS_BLOCKS_PER_L1_TABLE:
        backing += spacing
    return info.first_block_offset + backing * STFS_BLOCK_SIZE


def _l0_hash_table_offset(info: StfsInfo, data_block: int) -> int:
    """Return the byte offset of the L0 hash table block governing `data_block`."""
    spacing = _table_spacing_blocks(info)
    l0_index = data_block // STFS_ENTRIES_PER_HASH_TABLE
    backing = l0_index * (STFS_ENTRIES_PER_HASH_TABLE + spacing)
    if data_block >= STFS_ENTRIES_PER_HASH_TABLE:
        l1_tables = (data_block // STFS_BLOCKS_PER_L1_TABLE) + 1
        backing += l1_tables * spacing
    if data_block >= STFS_BLOCKS_PER_L1_TABLE:
        backing += spacing
    return info.first_block_offset + backing * STFS_BLOCK_SIZE


def _next_chained_block(fh: BinaryIO, file_size: int, info: StfsInfo, cur_block: int) -> int:
    """Read the next block index from `cur_block`'s 24-byte L0 hash table entry."""
    table_off = _l0_hash_table_offset(info, cur_block)
    entry_idx = cur_block % STFS_ENTRIES_PER_HASH_TABLE
    entry_off = table_off + entry_idx * 24
    if entry_off + 24 > file_size:
        raise StfsError(f"STFS L0 hash entry for block {cur_block} extends past EOF.")
    fh.seek(entry_off + 21)
    nxt = int.from_bytes(fh.read(3), "big")
    return nxt


def _read_block_chain(
    fh: BinaryIO,
    file_size: int,
    info: StfsInfo,
    start_block: int,
    block_count: int,
    *,
    consecutive: bool,
) -> list[int]:
    """Resolve the sequence of logical STFS data block numbers for a file or file table."""
    if block_count <= 0:
        return []
    if consecutive:
        return [start_block + i for i in range(block_count)]

    blocks: list[int] = []
    visited: set[int] = set()
    cur = start_block
    for _ in range(block_count):
        if cur == 0xFFFFFF or cur in visited:
            break
        visited.add(cur)
        blocks.append(cur)
        if len(blocks) == block_count:
            break
        cur = _next_chained_block(fh, file_size, info, cur)
    return blocks


def _read_file_table(fh: BinaryIO, file_size: int, info: StfsInfo) -> list[StfsFileEntry]:
    """Parse all 64-byte directory/file entries from the STFS file table."""
    ft_blocks = _read_block_chain(
        fh,
        file_size,
        info,
        info.file_table_block_num,
        info.file_table_block_count,
        consecutive=False,
    )
    entries: list[StfsFileEntry] = []
    entry_index = 0

    for blk in ft_blocks:
        off = _backing_data_block_offset(info, blk)
        if off + STFS_BLOCK_SIZE > file_size:
            raise StfsError(f"STFS file table block {blk} extends past EOF.")
        fh.seek(off)
        raw_blk = fh.read(STFS_BLOCK_SIZE)
        for slot in range(0, STFS_BLOCK_SIZE, 64):
            rec = raw_blk[slot : slot + 64]
            flags_len = rec[0x28]
            name_len = flags_len & 0x3F
            if name_len == 0 or rec[0] == 0:
                entry_index += 1
                continue
            name = rec[0 : min(name_len, 40)].decode("latin-1", errors="replace").rstrip("\x00")
            is_consecutive = bool(flags_len & 0x40)
            is_dir = bool(flags_len & 0x80)
            valid_blocks = int.from_bytes(rec[0x29:0x2C], "little")
            starting_block = int.from_bytes(rec[0x2F:0x32], "little")
            path_indicator = struct.unpack_from(">H", rec, 0x32)[0]
            fsize = struct.unpack_from(">I", rec, 0x34)[0]
            entries.append(
                StfsFileEntry(
                    index=entry_index,
                    name=name,
                    is_dir=is_dir,
                    is_consecutive=is_consecutive,
                    valid_blocks=valid_blocks,
                    starting_block=starting_block,
                    path_indicator=path_indicator,
                    file_size=fsize,
                )
            )
            entry_index += 1

    return entries


def extract_stfs(stfs_path: Path, dest_dir: Path) -> StfsExtractResult:
    """Extract all files from an Xbox 360 STFS (`LIVE`/`PIRS`/`CON `) package into `dest_dir`."""
    try:
        file_size = stfs_path.stat().st_size
    except OSError as exc:
        raise StfsError(f"Cannot stat STFS package `{stfs_path}`: {exc}") from exc

    with stfs_path.open("rb") as fh:
        info = inspect_stfs_stream(fh, file_size)
        if info is None:
            raise StfsError(f"Not a valid Xbox 360 STFS container: `{stfs_path.name}`.")

        entries = _read_file_table(fh, file_size, info)
        by_index = {e.index: e for e in entries}

        def _rel_parts(entry: StfsFileEntry) -> list[str]:
            parts: list[str] = [_sanitize_name(entry.name)]
            seen: set[int] = {entry.index}
            parent_idx = entry.path_indicator
            while parent_idx != 0xFFFF:
                if parent_idx in seen or parent_idx not in by_index:
                    raise StfsError(f"Invalid or cyclic STFS parent index {parent_idx} for `{entry.name}`.")
                seen.add(parent_idx)
                parent_entry = by_index[parent_idx]
                parts.append(_sanitize_name(parent_entry.name))
                parent_idx = parent_entry.path_indicator
            parts.reverse()
            return parts

        dest_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = dest_dir.resolve()

        extracted_paths: list[Path] = []
        bytes_extracted = 0

        for entry in entries:
            parts = _rel_parts(entry)
            target = dest_dir.joinpath(*parts)
            resolved_target = target.resolve()
            if not resolved_target.is_relative_to(resolved_root):
                raise StfsError(f"Unsafe STFS extraction path escaped root: {parts!r}")

            if entry.is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            needed_blocks = (entry.file_size + STFS_BLOCK_SIZE - 1) // STFS_BLOCK_SIZE if entry.file_size > 0 else 0
            blk_count = max(entry.valid_blocks, needed_blocks)
            blocks = _read_block_chain(
                fh,
                file_size,
                info,
                entry.starting_block,
                blk_count,
                consecutive=entry.is_consecutive,
            )

            remaining = entry.file_size
            with target.open("wb") as out_fh:
                for blk in blocks:
                    if remaining <= 0:
                        break
                    off = _backing_data_block_offset(info, blk)
                    to_read = min(STFS_BLOCK_SIZE, remaining)
                    if off + to_read > file_size:
                        raise StfsError(f"STFS file `{entry.name}` block {blk} extends past EOF.")
                    fh.seek(off)
                    chunk = fh.read(to_read)
                    if len(chunk) != to_read:
                        raise StfsError(f"Truncated read extracting STFS file `{entry.name}`.")
                    out_fh.write(chunk)
                    remaining -= len(chunk)
                    bytes_extracted += len(chunk)

            if remaining > 0:
                raise StfsError(
                    f"Incomplete STFS block chain for `{entry.name}` ({remaining} bytes missing)."
                )
            extracted_paths.append(target)

    return StfsExtractResult(
        dest_dir=dest_dir,
        files_extracted=len(extracted_paths),
        bytes_extracted=bytes_extracted,
        extracted_paths=tuple(extracted_paths),
    )
