"""Pure-Python, zero-dependency XDVDFS (Xbox / Xbox 360) reader and extractor.

Supports:
  - Xbox 360 XGD2 ISOs (`partition_offset = 0x0FD90000`, magic at `0x0FDA0000`)
  - Xbox 360 XGD3 ISOs (`partition_offset = 0x02080000`, magic at `0x02090000`)
  - Stripped XISO images (`partition_offset = 0x00000000`, magic at `0x00010000`)
  - Original Xbox Redump XGD1 ISOs (`partition_offset = 0x18300000`, magic at `0x18310000`)

Also provides `default.xex` (`XEX2`) vs `default.xbe` (`XBEH`) root inspection so
stripped XISO images at `0x10000` can be deterministically classified as `xbox360`
vs `xbox`, and full streaming extraction to XEX folder format for Xbox 360 games
(used by UnleashedRecomp / XenonRecomp Android & PC ports, RGH/Aurora, and Xenia).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import struct
from typing import BinaryIO, Callable


XDVDFS_MAGIC: bytes = b"MICROSOFT*XBOX*MEDIA"
XDVDFS_SECTOR_SIZE: int = 2048
XDVDFS_VOLUME_DESCRIPTOR_SECTOR: int = 32
XDVDFS_VOLUME_DESCRIPTOR_OFFSET: int = XDVDFS_VOLUME_DESCRIPTOR_SECTOR * XDVDFS_SECTOR_SIZE  # 0x10000

XEX2_MAGIC: bytes = b"XEX2"
XBEH_MAGIC: bytes = b"XBEH"

ATTR_DIRECTORY: int = 0x10

# Known XDVDFS partition base offsets (in bytes from start of ISO)
XISO_PARTITION_OFFSET: int = 0x00000000
XGD3_PARTITION_OFFSET: int = 0x02080000
XGD2_PARTITION_OFFSET: int = 0x0FD90000
XGD1_REDUMP_PARTITION_OFFSET: int = 0x18300000

XDVDFS_PARTITION_LAYOUTS: tuple[tuple[int, str], ...] = (
    (XISO_PARTITION_OFFSET, "xiso"),
    (XGD3_PARTITION_OFFSET, "xgd3"),
    (XGD2_PARTITION_OFFSET, "xgd2"),
    (XGD1_REDUMP_PARTITION_OFFSET, "redump_xbox"),
)

_MAX_DIR_TABLE_BYTES: int = 16 * 1024 * 1024  # 16 MiB safety cap per directory table
_MAX_TREE_DEPTH: int = 64
_STREAM_CHUNK_BYTES: int = 1024 * 1024  # 1 MiB copy buffer
_WIN_INVALID_CHARS: frozenset[str] = frozenset('<>:"|?*')
_XEX2_OPT_EXECUTION_INFO: int = 0x00040006
_XEX2_HEADER_READ_LIMIT: int = 65536


@dataclass(frozen=True, slots=True)
class XexExecutionInfo:
    """Title ID and Media ID parsed from an Xbox 360 `XEX2` executable header."""

    title_id: str  # 8 uppercase hex chars (e.g. "53450812")
    media_id: str  # 8 uppercase hex chars (e.g. "77A0CF1B")
    version: int = 0


def parse_xex2_execution_info(raw: bytes) -> XexExecutionInfo | None:
    """Extract `(title_id, media_id)` from the leading bytes of an Xbox 360 `XEX2` file."""
    if len(raw) < 24 or raw[0:4] != XEX2_MAGIC:
        return None
    opt_count = struct.unpack_from(">I", raw, 20)[0]
    if opt_count == 0 or opt_count > 256:
        return None
    table_end = 24 + opt_count * 8
    if table_end > len(raw):
        return None
    for idx in range(opt_count):
        opt_id, opt_val = struct.unpack_from(">II", raw, 24 + idx * 8)
        if opt_id == _XEX2_OPT_EXECUTION_INFO:
            if opt_val + 16 > len(raw):
                return None
            media_id_int, version_int, _base_ver, title_id_int = struct.unpack_from(">IIII", raw, opt_val)
            if title_id_int == 0:
                return None
            return XexExecutionInfo(
                title_id=f"{title_id_int:08X}",
                media_id=f"{media_id_int:08X}",
                version=version_int,
            )
    return None


def inspect_xex_file(xex_path: Path) -> XexExecutionInfo | None:
    """Read `TitleID` and `MediaID` from an unpacked `default.xex` file on disk."""
    try:
        with xex_path.open("rb") as fh:
            head = fh.read(_XEX2_HEADER_READ_LIMIT)
        return parse_xex2_execution_info(head)
    except OSError:
        return None


def inspect_xdvdfs_xex_info(iso_path: Path) -> XexExecutionInfo | None:
    """Locate `default.xex` inside an XDVDFS ISO (XGD2/XGD3/XISO) and parse its `TitleID` + `MediaID`."""
    try:
        file_size = iso_path.stat().st_size
        with iso_path.open("rb") as fh:
            for part_off, _layout in XDVDFS_PARTITION_LAYOUTS:
                vd = _read_volume_descriptor(fh, file_size, part_off)
                if vd is None:
                    continue
                root_sector, root_size = vd
                if not (0 < root_size <= _MAX_DIR_TABLE_BYTES):
                    return None
                root_byte_off = part_off + root_sector * XDVDFS_SECTOR_SIZE
                if root_byte_off + root_size > file_size:
                    return None
                fh.seek(root_byte_off)
                table = fh.read(root_size)
                if len(table) != root_size:
                    return None
                for entry in _parse_directory_table(table):
                    if not entry.is_dir and entry.name.lower() == "default.xex":
                        entry_off = part_off + entry.sector * XDVDFS_SECTOR_SIZE
                        read_len = min(entry.size, _XEX2_HEADER_READ_LIMIT)
                        if read_len < 24 or entry_off + read_len > file_size:
                            return None
                        fh.seek(entry_off)
                        return parse_xex2_execution_info(fh.read(read_len))
                return None
    except OSError:
        return None
    return None


class XdvdfsError(RuntimeError):
    """Raised when an XDVDFS image is invalid, truncated, or unsafe to extract."""


@dataclass(frozen=True, slots=True)
class XdvdfsEntry:
    """Single file or directory entry inside an XDVDFS partition."""

    name: str
    rel_path: str
    sector: int
    size: int
    attributes: int

    @property
    def is_dir(self) -> bool:
        return bool(self.attributes & ATTR_DIRECTORY)


@dataclass(frozen=True, slots=True)
class XdvdfsInfo:
    """Header & root-directory inspection summary for an XDVDFS disc image."""

    partition_offset: int
    layout_kind: str  # "xiso", "xgd3", "xgd2", "redump_xbox"
    root_dir_sector: int
    root_dir_size: int
    has_default_xex: bool = False
    has_default_xbe: bool = False
    default_xex_valid: bool = False
    default_xbe_valid: bool = False
    root_readable: bool = False


@dataclass(frozen=True, slots=True)
class XdvdfsExtractResult:
    """Summary returned after extracting an XDVDFS partition into a target folder."""

    dest_dir: Path
    layout_kind: str
    files_extracted: int
    bytes_extracted: int
    skipped_system_update: bool
    has_default_xex: bool


def _sanitize_entry_name(name: str) -> str:
    """Validate an XDVDFS filename component against traversal and invalid characters."""
    if not name or name in (".", ".."):
        raise XdvdfsError(f"Unsafe XDVDFS entry name: {name!r}")
    if "/" in name or "\\" in name or "\x00" in name:
        raise XdvdfsError(f"Path separator or NUL byte in XDVDFS entry name: {name!r}")
    if os.name == "nt":
        # Replace any Windows-illegal filename characters cleanly while preserving valid names
        cleaned = "".join("_" if (ch in _WIN_INVALID_CHARS or ord(ch) < 32) else ch for ch in name)
        cleaned = cleaned.rstrip(" .")
        if not cleaned or cleaned in (".", ".."):
            raise XdvdfsError(f"Unsafe Windows XDVDFS entry name: {name!r}")
        return cleaned
    return name


def _parse_directory_table(table: bytes, parent_rel: str = "") -> list[XdvdfsEntry]:
    """Iteratively traverse an XDVDFS directory binary search tree (BST)."""
    if not table or len(table) < 14:
        return []

    entries: list[XdvdfsEntry] = []
    visited_offsets: set[int] = set()
    stack: list[int] = [0]

    while stack:
        off = stack.pop()
        if off in visited_offsets:
            continue
        if off < 0 or off + 14 > len(table):
            continue
        visited_offsets.add(off)

        left_dw, right_dw, sector, size, attrs, name_len = struct.unpack_from("<HHIIBB", table, off)
        # Unused / sentinel padding node
        if left_dw == 0xFFFF and right_dw == 0xFFFF and name_len == 0xFF:
            continue

        if right_dw not in (0, 0xFFFF):
            right_off = right_dw * 4
            if right_off < len(table) and right_off not in visited_offsets:
                stack.append(right_off)
        if left_dw not in (0, 0xFFFF):
            left_off = left_dw * 4
            if left_off < len(table) and left_off not in visited_offsets:
                stack.append(left_off)

        if name_len == 0 or off + 14 + name_len > len(table):
            continue

        raw_name = table[off + 14 : off + 14 + name_len]
        name = raw_name.decode("latin-1", errors="replace")
        rel_path = f"{parent_rel}/{name}" if parent_rel else name
        entries.append(
            XdvdfsEntry(
                name=name,
                rel_path=rel_path,
                sector=sector,
                size=size,
                attributes=attrs,
            )
        )

    return entries


def _read_volume_descriptor(
    fh: BinaryIO,
    file_size: int,
    partition_offset: int,
) -> tuple[int, int] | None:
    """Return `(root_dir_sector, root_dir_size)` if `XDVDFS_MAGIC` matches at `partition_offset + 0x10000`."""
    vd_off = partition_offset + XDVDFS_VOLUME_DESCRIPTOR_OFFSET
    if file_size < vd_off + 28:
        return None
    fh.seek(vd_off)
    hdr = fh.read(28)
    if len(hdr) < 28 or hdr[:20] != XDVDFS_MAGIC:
        return None
    root_sector, root_size = struct.unpack_from("<II", hdr, 20)
    return root_sector, root_size


def inspect_xdvdfs_stream(fh: BinaryIO, file_size: int) -> XdvdfsInfo | None:
    """Inspect an open binary stream for any known XDVDFS partition layout.

    Gracefully handles truncated archive previews: if the volume descriptor matches
    but the root directory lies past `file_size`, returns `XdvdfsInfo` with
    `root_readable=False`.
    """
    for part_off, layout_kind in XDVDFS_PARTITION_LAYOUTS:
        vd = _read_volume_descriptor(fh, file_size, part_off)
        if vd is None:
            continue
        root_sector, root_size = vd

        has_xex = False
        has_xbe = False
        xex_valid = False
        xbe_valid = False
        root_readable = False

        if 0 < root_size <= _MAX_DIR_TABLE_BYTES:
            root_byte_off = part_off + root_sector * XDVDFS_SECTOR_SIZE
            if root_byte_off + root_size <= file_size:
                fh.seek(root_byte_off)
                table = fh.read(root_size)
                if len(table) == root_size:
                    root_readable = True
                    for entry in _parse_directory_table(table):
                        if entry.is_dir:
                            continue
                        low = entry.name.lower()
                        if low == "default.xex":
                            has_xex = True
                            entry_off = part_off + entry.sector * XDVDFS_SECTOR_SIZE
                            if entry.size >= 4 and entry_off + 4 <= file_size:
                                fh.seek(entry_off)
                                xex_valid = fh.read(4) == XEX2_MAGIC
                        elif low == "default.xbe":
                            has_xbe = True
                            entry_off = part_off + entry.sector * XDVDFS_SECTOR_SIZE
                            if entry.size >= 4 and entry_off + 4 <= file_size:
                                fh.seek(entry_off)
                                xbe_valid = fh.read(4) == XBEH_MAGIC

        return XdvdfsInfo(
            partition_offset=part_off,
            layout_kind=layout_kind,
            root_dir_sector=root_sector,
            root_dir_size=root_size,
            has_default_xex=has_xex,
            has_default_xbe=has_xbe,
            default_xex_valid=xex_valid,
            default_xbe_valid=xbe_valid,
            root_readable=root_readable,
        )

    return None


def inspect_xdvdfs(iso_path: Path) -> XdvdfsInfo | None:
    """Inspect a disc image file on disk for an XDVDFS partition."""
    try:
        file_size = iso_path.stat().st_size
        with iso_path.open("rb") as fh:
            return inspect_xdvdfs_stream(fh, file_size)
    except OSError:
        return None


def extract_xdvdfs(
    iso_path: Path,
    dest_dir: Path,
    *,
    strip_system_update: bool = True,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> XdvdfsExtractResult:
    """Extract all files from an XDVDFS ISO (XGD2, XGD3, XISO) into `dest_dir`.

    - Streams file payloads in 1 MiB chunks (low memory footprint on 7-8 GiB ISOs).
    - Enforces path traversal protection against `dest_dir`.
    - Optionally skips the top-level `$SystemUpdate` directory when `strip_system_update=True`.
    """
    try:
        file_size = iso_path.stat().st_size
    except OSError as exc:
        raise XdvdfsError(f"Cannot stat ISO `{iso_path}`: {exc}") from exc

    with iso_path.open("rb") as fh:
        info = inspect_xdvdfs_stream(fh, file_size)
        if info is None:
            raise XdvdfsError(f"No valid XDVDFS partition found in `{iso_path.name}`.")
        if not info.root_readable:
            raise XdvdfsError(
                f"XDVDFS root directory in `{iso_path.name}` (sector {info.root_dir_sector}, "
                f"size {info.root_dir_size}) is unreadable or truncated."
            )

        dest_dir.mkdir(parents=True, exist_ok=True)
        resolved_root = dest_dir.resolve()

        part_off = info.partition_offset
        visited_dirs: set[tuple[int, int]] = set()
        files_to_extract: list[tuple[XdvdfsEntry, Path]] = []
        skipped_update = False
        has_default_xex = info.has_default_xex

        def _walk_dir(dir_sector: int, dir_size: int, out_parent: Path, rel_prefix: str, depth: int) -> None:
            nonlocal skipped_update
            if depth > _MAX_TREE_DEPTH:
                raise XdvdfsError(f"XDVDFS directory nesting exceeded {_MAX_TREE_DEPTH} levels.")
            if dir_size == 0:
                return
            if dir_size > _MAX_DIR_TABLE_BYTES:
                raise XdvdfsError(f"XDVDFS directory table too large ({dir_size} bytes).")
            key = (dir_sector, dir_size)
            if key in visited_dirs:
                return
            visited_dirs.add(key)

            byte_off = part_off + dir_sector * XDVDFS_SECTOR_SIZE
            if byte_off + dir_size > file_size:
                raise XdvdfsError(
                    f"XDVDFS directory `{rel_prefix or '/'}` extends past end of ISO "
                    f"({byte_off + dir_size} > {file_size})."
                )
            fh.seek(byte_off)
            table = fh.read(dir_size)
            if len(table) != dir_size:
                raise XdvdfsError(f"Truncated read on XDVDFS directory `{rel_prefix or '/'}`.")

            for entry in _parse_directory_table(table, rel_prefix):
                safe_name = _sanitize_entry_name(entry.name)
                if depth == 0 and strip_system_update and safe_name.lower() == "$systemupdate":
                    skipped_update = True
                    continue

                target_path = out_parent / safe_name
                resolved_target = target_path.resolve()
                if not resolved_target.is_relative_to(resolved_root):
                    raise XdvdfsError(f"Unsafe XDVDFS extraction path escaped root: {entry.rel_path!r}")

                if entry.is_dir:
                    target_path.mkdir(parents=True, exist_ok=True)
                    _walk_dir(entry.sector, entry.size, target_path, entry.rel_path, depth + 1)
                else:
                    files_to_extract.append((entry, target_path))

        _walk_dir(info.root_dir_sector, info.root_dir_size, dest_dir, "", 0)

        # Sort by sector order for sequential disk reads (much faster on large ISOs)
        files_to_extract.sort(key=lambda pair: pair[0].sector)

        bytes_extracted = 0
        total_files = len(files_to_extract)
        for idx, (entry, target_path) in enumerate(files_to_extract, start=1):
            src_off = part_off + entry.sector * XDVDFS_SECTOR_SIZE
            if src_off + entry.size > file_size:
                raise XdvdfsError(
                    f"XDVDFS file `{entry.rel_path}` extends past end of ISO "
                    f"({src_off + entry.size} > {file_size})."
                )
            target_path.parent.mkdir(parents=True, exist_ok=True)
            fh.seek(src_off)
            remaining = entry.size
            with target_path.open("wb") as out_fh:
                while remaining > 0:
                    chunk = fh.read(min(_STREAM_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise XdvdfsError(f"Unexpected EOF extracting `{entry.rel_path}`.")
                    out_fh.write(chunk)
                    remaining -= len(chunk)
                    bytes_extracted += len(chunk)
            if progress_cb is not None:
                progress_cb(idx, total_files, entry.rel_path)

    return XdvdfsExtractResult(
        dest_dir=dest_dir,
        layout_kind=info.layout_kind,
        files_extracted=total_files,
        bytes_extracted=bytes_extracted,
        skipped_system_update=skipped_update,
        has_default_xex=has_default_xex,
    )
