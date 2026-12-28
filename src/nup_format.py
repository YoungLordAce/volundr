"""Pure-Python NUP v1 (`NUP\\x01`) & plaintext `.nsp` reader, verifier, packer, and merger.

Implements the open clean-room NUP v1 specification (`a55uka/nup`) for unencrypted
Nintendo Switch / Switch 2 game dumps (Base + Updates + DLC) with zero external
binary dependencies:
  - Uses Python 3.14+ stdlib `compression.zstd`, falling back to `zstandard` on
    Python 3.11-3.13, or raw uncompressed extents (`codec=0`) if neither is present.
  - Zero-recompression fast path when merging `.nup` + `.nup`: existing compressed
    or raw blob extents are stream-copied verbatim and deduplicated by `(sha256, size)`.
  - Pure-Python plaintext `.nsp` reader (`PFS0` -> unencrypted `NCA3` -> `PFS0` ExeFS
    & `IVFC`/RomFS) so plaintext Switch 2 DLC/Update/Base `.nsp` files merge directly
    into `.nup` containers alongside `.nup` dumps.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import struct
from typing import BinaryIO
import unicodedata

# ------------------------------------------------------------------------------
# NUP v1 Binary Constants (`a55uka/nup` SPEC.md)
# ------------------------------------------------------------------------------
NUP_MAGIC = b"NUP\x01"
NUP_TOC_MAGIC = b"TOC\x01"
NUP_HEADER_SIZE = 0x80
NUP_HEADER_VERSION = 1
NUP_TOC_HEADER_SIZE = 0x30
NUP_PACKAGE_SIZE = 0x40
NUP_DIR_SIZE = 0x18
NUP_FILE_SIZE = 0x50
NUP_NO_DIR = 0xFFFFFFFF

NUP_KIND_BASE = 0
NUP_KIND_UPDATE = 1
NUP_KIND_ADDON = 2
NUP_KIND_ADDON_UPDATE = 3
NUP_KIND_SYSTEM = 4

NUP_FLAG_STANDALONE_UPDATE = 0x01

NUP_CODEC_RAW = 0
NUP_CODEC_ZSTD = 1

_SUPERBLOCK_STRUCT = struct.Struct("<4sHHQQ32sQQII16s32s")
_TOC_HEADER_STRUCT = struct.Struct("<4sIQQQQQ")
_PACKAGE_STRUCT = struct.Struct("<QIIIIBBHIQI20s")
_DIR_STRUCT = struct.Struct("<IIIIQ")
_FILE_STRUCT = struct.Struct("<IIQQQ32sBBH12s")

_COPY_CHUNK = 1024 * 1024  # 1 MiB streaming buffer

# Horizon OS 64-bit Application / Patch / AOC TitleID mask
_HORIZON_FAMILY_MASK = 0xFFFFFFFFFFFFE000


class NupError(RuntimeError):
    """Raised when a `.nup`, plaintext `.nsp`, or Switch 2 dump is malformed or unreadable."""


# ------------------------------------------------------------------------------
# Optional Zstd Adapter (Python 3.14+ stdlib `compression.zstd` -> `zstandard`)
# ------------------------------------------------------------------------------
def _zstd_compress(data: bytes, level: int = 3) -> bytes | None:
    """Compress `data` with Zstandard if available; return `None` if unavailable or `level <= 0`."""
    if level <= 0 or not data:
        return None
    try:
        from compression import zstd as _stdlib_zstd  # type: ignore[import-not-found]

        return _stdlib_zstd.compress(data, level=level)
    except ImportError:
        pass
    try:
        import zstandard as _py_zstd  # type: ignore[import-not-found]

        cctx = _py_zstd.ZstdCompressor(level=level)
        return cctx.compress(data)
    except ImportError:
        return None


def _zstd_decompress(data: bytes) -> bytes:
    """Decompress a Zstandard frame using stdlib `compression.zstd` or `zstandard`."""
    try:
        from compression import zstd as _stdlib_zstd  # type: ignore[import-not-found]

        return _stdlib_zstd.decompress(data)
    except ImportError:
        pass
    try:
        import zstandard as _py_zstd  # type: ignore[import-not-found]

        dctx = _py_zstd.ZstdDecompressor()
        return dctx.decompress(data)
    except ImportError as exc:
        raise NupError(
            "Decompressing Zstd `.nup` extents requires Python 3.14+ or the `zstandard` package."
        ) from exc


def has_zstd_support() -> bool:
    """Return True if either Python 3.14+ `compression.zstd` or `zstandard` is importable."""
    try:
        from compression import zstd as _  # type: ignore[import-not-found]

        return True
    except ImportError:
        pass
    try:
        import zstandard as _  # type: ignore[import-not-found]

        return True
    except ImportError:
        return False


# ------------------------------------------------------------------------------
# NUP Inspection Dataclasses
# ------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class NupPackageInfo:
    """Summary of a single `NupPackage` record inside a `.nup` container."""

    title_id: str  # 16-char uppercase hex (e.g. "0400A3A01EE4C000")
    family_id: str  # 16-char uppercase hex aligned to 0xFFFFFFFFFFFFE000
    version: int
    kind: int  # 0=base, 1=update, 2=addon
    flags: int
    root_dir: int
    exefs_dir: int
    romfs_dir: int
    meta_offset: int = 0
    meta_size: int = 0

    @property
    def is_base(self) -> bool:
        return self.kind == NUP_KIND_BASE

    @property
    def is_update(self) -> bool:
        return self.kind == NUP_KIND_UPDATE

    @property
    def is_addon(self) -> bool:
        return self.kind in (NUP_KIND_ADDON, NUP_KIND_ADDON_UPDATE)

    @property
    def is_standalone_update(self) -> bool:
        return bool(self.flags & NUP_FLAG_STANDALONE_UPDATE)


@dataclass(frozen=True, slots=True)
class NupInspection:
    """Parsed and verified metadata for a `.nup` container."""

    packages: tuple[NupPackageInfo, ...]
    dir_count: int
    file_count: int
    toc_offset: int
    toc_size: int
    blob_offset: int
    file_size: int
    uuid_hex: str
    toc_verified: bool

    @property
    def title_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        for p in self.packages:
            if p.title_id not in seen:
                seen.append(p.title_id)
        return tuple(seen)

    @property
    def family_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        for p in self.packages:
            if p.family_id not in seen:
                seen.append(p.family_id)
        return tuple(seen)

    @property
    def has_base(self) -> bool:
        return any(p.is_base for p in self.packages)

    @property
    def has_update(self) -> bool:
        return any(p.is_update for p in self.packages)

    @property
    def has_addon(self) -> bool:
        return any(p.is_addon for p in self.packages)

    @property
    def highest_update_version(self) -> int:
        return max((p.version for p in self.packages if p.is_update), default=0)

    @property
    def highest_version(self) -> int:
        return max((p.version for p in self.packages), default=0)

    @property
    def platform(self) -> str:
        """Return `'switch2'` if any package carries a `04...` Switch 2 TitleID, else `'switch'`."""
        if any(p.title_id.startswith("04") for p in self.packages):
            return "switch2"
        return "switch"


# ------------------------------------------------------------------------------
# NUP v1 Reader & Verifier
# ------------------------------------------------------------------------------
def inspect_nup_stream(
    fh: BinaryIO,
    *,
    actual_file_size: int | None = None,
    verify_toc_hash: bool = True,
) -> NupInspection:
    """Parse and validate a `NUP\\x01` superblock + TOC from a seekable binary stream."""
    try:
        fh.seek(0)
        sb = fh.read(NUP_HEADER_SIZE)
    except OSError as exc:
        raise NupError(f"Failed reading NUP superblock: {exc}") from exc

    if len(sb) < NUP_HEADER_SIZE:
        raise NupError("Truncated NUP superblock (< 0x80 bytes).")

    (
        magic,
        header_size,
        header_version,
        toc_offset,
        toc_size,
        toc_sha256,
        blob_offset,
        file_size,
        sb_pkg_count,
        sb_flags,
        uuid_bytes,
        _reserved,
    ) = _SUPERBLOCK_STRUCT.unpack(sb)

    if magic != NUP_MAGIC:
        raise NupError(f"Invalid NUP magic: {magic!r} (expected {NUP_MAGIC!r}).")
    if header_size != NUP_HEADER_SIZE or header_version != NUP_HEADER_VERSION:
        raise NupError(
            f"Unsupported NUP header_size={header_size:#x}, header_version={header_version}."
        )
    if sb_flags != 0:
        raise NupError(f"Unsupported NUP v1 superblock flags: {sb_flags:#x}.")
    if sb_pkg_count < 1:
        raise NupError("Invalid NUP container: package_count must be >= 1.")
    if toc_offset < NUP_HEADER_SIZE or toc_size < NUP_TOC_HEADER_SIZE:
        raise NupError(f"Invalid NUP TOC bounds (offset={toc_offset:#x}, size={toc_size:#x}).")
    if toc_size > 256 * 1024 * 1024:
        raise NupError(f"Refusing to read abnormally large NUP TOC ({toc_size} bytes).")
    if actual_file_size is not None and actual_file_size < toc_offset + toc_size:
        raise NupError(
            f"Truncated NUP file: actual {actual_file_size} B < TOC end {toc_offset + toc_size} B."
        )

    try:
        fh.seek(toc_offset)
        toc_bytes = fh.read(toc_size)
    except OSError as exc:
        raise NupError(f"Failed reading NUP TOC: {exc}") from exc

    if len(toc_bytes) < toc_size:
        raise NupError(f"Truncated NUP TOC: expected {toc_size} B, got {len(toc_bytes)} B.")

    toc_verified = False
    if verify_toc_hash:
        actual_hash = hashlib.sha256(toc_bytes).digest()
        if actual_hash != toc_sha256:
            raise NupError("NUP TOC SHA-256 verification failed (corrupted container).")
        toc_verified = True

    (
        toc_magic,
        toc_pkg_count,
        dir_count,
        file_count,
        str_pool_off,
        str_pool_size,
        _toc_reserved,
    ) = _TOC_HEADER_STRUCT.unpack_from(toc_bytes, 0)

    if toc_magic != NUP_TOC_MAGIC:
        raise NupError(f"Invalid NUP TOC magic: {toc_magic!r}.")
    if toc_pkg_count != sb_pkg_count:
        raise NupError(
            f"NUP package_count mismatch: superblock={sb_pkg_count}, TOC={toc_pkg_count}."
        )

    pkg_table_end = NUP_TOC_HEADER_SIZE + toc_pkg_count * NUP_PACKAGE_SIZE
    if pkg_table_end > toc_size:
        raise NupError("NUP package table extends beyond TOC bounds.")
    if str_pool_off + str_pool_size > toc_size:
        raise NupError("NUP string pool extends beyond TOC bounds.")

    packages: list[NupPackageInfo] = []
    for idx in range(toc_pkg_count):
        off = NUP_TOC_HEADER_SIZE + idx * NUP_PACKAGE_SIZE
        (
            tid_int,
            root_dir,
            exefs_dir,
            romfs_dir,
            version,
            kind,
            flags,
            _r1,
            _r2,
            _meta_off,
            _meta_sz,
            _r3,
        ) = _PACKAGE_STRUCT.unpack_from(toc_bytes, off)
        tid_hex = f"{tid_int:016X}"
        fam_hex = f"{tid_int & _HORIZON_FAMILY_MASK:016X}"
        packages.append(
            NupPackageInfo(
                title_id=tid_hex,
                family_id=fam_hex,
                version=version,
                kind=kind,
                flags=flags,
                root_dir=root_dir,
                exefs_dir=exefs_dir,
                romfs_dir=romfs_dir,
                meta_offset=_meta_off,
                meta_size=_meta_sz,
            )
        )

    return NupInspection(
        packages=tuple(packages),
        dir_count=dir_count,
        file_count=file_count,
        toc_offset=toc_offset,
        toc_size=toc_size,
        blob_offset=blob_offset,
        file_size=file_size,
        uuid_hex=uuid_bytes.hex(),
        toc_verified=toc_verified,
    )


def inspect_nup_file(file_path: Path, *, verify_toc_hash: bool = True) -> NupInspection:
    """Open and inspect a `.nup` file on disk."""
    try:
        file_size = file_path.stat().st_size
        with file_path.open("rb") as fh:
            return inspect_nup_stream(
                fh,
                actual_file_size=file_size,
                verify_toc_hash=verify_toc_hash,
            )
    except NupError:
        raise
    except OSError as exc:
        raise NupError(f"Cannot open `{file_path}`: {exc}") from exc


# ------------------------------------------------------------------------------
# Internal Tree & Extent Representation for Merging / Packing
# ------------------------------------------------------------------------------
@dataclass(slots=True)
class _FileSource:
    """Reference to a single file's content (either a pre-existing `.nup` extent, file slice, or bytes)."""

    uncompressed_size: int
    sha256: bytes | None = None
    # Mode 1: Copy existing compressed/raw extent from a source `.nup` (zero recompression!)
    nup_path: Path | None = None
    extent_offset: int = 0
    extent_size: int = 0
    codec: int = NUP_CODEC_RAW
    # Mode 2: Slice from an uncompressed file on disk (loose file or plaintext `.nsp` RomFS/ExeFS)
    raw_path: Path | None = None
    raw_offset: int = 0
    # Mode 3: In-memory bytes
    raw_bytes: bytes | None = None


@dataclass(slots=True)
class _DirNode:
    """In-memory directory tree node used when building or merging NUP packages."""

    name: str
    subdirs: dict[str, _DirNode]
    files: dict[str, _FileSource]


@dataclass(slots=True)
class _PackageSpec:
    """Logical package record + its virtual ExeFS/RomFS directory trees."""

    title_id: int
    version: int
    kind: int
    flags: int
    root: _DirNode
    has_exefs: bool = False
    has_romfs: bool = False
    meta_bytes: bytes = b""


def _make_dir(name: str = "") -> _DirNode:
    return _DirNode(name=name, subdirs={}, files={})


def _insert_file(root: _DirNode, rel_parts: tuple[str, ...], src: _FileSource) -> None:
    cur = root
    for part in rel_parts[:-1]:
        norm = unicodedata.normalize("NFC", part)
        nxt = cur.subdirs.get(norm)
        if nxt is None:
            nxt = _make_dir(norm)
            cur.subdirs[norm] = nxt
        cur = nxt
    fname = unicodedata.normalize("NFC", rel_parts[-1])
    cur.files[fname] = src


def _read_nup_packages(nup_path: Path) -> list[_PackageSpec]:
    """Read all package trees and zero-recompression extent references from `nup_path`."""
    file_size = nup_path.stat().st_size
    with nup_path.open("rb") as fh:
        info = inspect_nup_stream(fh, actual_file_size=file_size, verify_toc_hash=True)
        fh.seek(info.toc_offset)
        toc_bytes = fh.read(info.toc_size)

    _, pkg_count, dir_count, file_count, str_pool_off, str_pool_size, _ = (
        _TOC_HEADER_STRUCT.unpack_from(toc_bytes, 0)
    )

    dirs_off = NUP_TOC_HEADER_SIZE + pkg_count * NUP_PACKAGE_SIZE
    files_off = dirs_off + dir_count * NUP_DIR_SIZE
    children_off = files_off + file_count * NUP_FILE_SIZE
    str_pool = toc_bytes[str_pool_off : str_pool_off + str_pool_size]

    def _read_str(off: int, length: int) -> str:
        if off + length > len(str_pool):
            raise NupError(f"String pool slice out of bounds ({off}+{length} > {len(str_pool)}).")
        return str_pool[off : off + length].decode("utf-8", errors="replace")

    dirs_raw: list[tuple[str, int, int]] = []
    for i in range(dir_count):
        n_off, n_len, first_ch, ch_cnt, _ = _DIR_STRUCT.unpack_from(
            toc_bytes, dirs_off + i * NUP_DIR_SIZE
        )
        dirs_raw.append((_read_str(n_off, n_len), first_ch, ch_cnt))

    files_raw: list[tuple[str, _FileSource]] = []
    for i in range(file_count):
        (
            n_off,
            n_len,
            uncomp_sz,
            ext_off,
            ext_sz,
            sha_bytes,
            codec,
            _cflags,
            _r2,
            _r3,
        ) = _FILE_STRUCT.unpack_from(toc_bytes, files_off + i * NUP_FILE_SIZE)
        files_raw.append(
            (
                _read_str(n_off, n_len),
                _FileSource(
                    uncompressed_size=uncomp_sz,
                    sha256=sha_bytes,
                    nup_path=nup_path,
                    extent_offset=ext_off,
                    extent_size=ext_sz,
                    codec=codec,
                ),
            )
        )

    child_bytes_len = str_pool_off - children_off
    child_count_total = max(0, child_bytes_len // 4)
    children_arr = (
        struct.unpack_from(f"<{child_count_total}I", toc_bytes, children_off)
        if child_count_total > 0
        else ()
    )

    def _build_dir(dir_idx: int) -> _DirNode:
        if dir_idx >= dir_count:
            raise NupError(f"Invalid NUP dir index {dir_idx} (dir_count={dir_count}).")
        name, first_ch, ch_cnt = dirs_raw[dir_idx]
        node = _make_dir(name)
        for slot in range(first_ch, first_ch + ch_cnt):
            if slot >= len(children_arr):
                raise NupError(f"NUP children[] index {slot} out of bounds.")
            cid = children_arr[slot]
            if cid < dir_count:
                sub = _build_dir(cid)
                node.subdirs[sub.name] = sub
            else:
                fidx = cid - dir_count
                if fidx >= file_count:
                    raise NupError(f"Invalid NUP file index {fidx} (file_count={file_count}).")
                fname, fsrc = files_raw[fidx]
                node.files[fname] = fsrc
        return node

    specs: list[_PackageSpec] = []
    with nup_path.open("rb") as fh_meta:
        for pkg in info.packages:
            root_node = _build_dir(pkg.root_dir)
            if pkg.exefs_dir != NUP_NO_DIR and "exefs" not in root_node.subdirs:
                exefs_sub = _build_dir(pkg.exefs_dir)
                exefs_sub.name = "exefs"
                root_node.subdirs["exefs"] = exefs_sub
            if pkg.romfs_dir != NUP_NO_DIR and "romfs" not in root_node.subdirs:
                romfs_sub = _build_dir(pkg.romfs_dir)
                romfs_sub.name = "romfs"
                root_node.subdirs["romfs"] = romfs_sub
            meta_bytes = b""
            if pkg.meta_offset > 0 and pkg.meta_size > 0 and pkg.meta_offset + pkg.meta_size <= file_size:
                fh_meta.seek(pkg.meta_offset)
                meta_bytes = fh_meta.read(pkg.meta_size)
            specs.append(
                _PackageSpec(
                    title_id=int(pkg.title_id, 16),
                    version=pkg.version,
                    kind=pkg.kind,
                    flags=pkg.flags,
                    root=root_node,
                    has_exefs=(pkg.exefs_dir != NUP_NO_DIR) or ("exefs" in root_node.subdirs),
                    has_romfs=(pkg.romfs_dir != NUP_NO_DIR) or ("romfs" in root_node.subdirs),
                    meta_bytes=meta_bytes,
                )
            )
    return specs


# ------------------------------------------------------------------------------
# Plaintext `.nsp` (PFS0 + Unencrypted `NCA3`) Reader
# ------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class PlaintextNspInspection:
    """Inspection result for a `.nsp` container checking whether its NCAs are unencrypted plaintext."""

    is_plaintext: bool
    title_ids: tuple[str, ...]
    family_ids: tuple[str, ...]
    version: int
    kind: int  # NUP_KIND_BASE / NUP_KIND_UPDATE / NUP_KIND_ADDON
    nca_count: int


def _parse_pfs0_at(
    fh: BinaryIO,
    pfs0_offset: int,
    max_end: int,
) -> tuple[int, list[tuple[str, int, int]]] | None:
    """Parse a `PFS0` table starting at `pfs0_offset`. Returns `(data_start, [(name, rel_off, size)])`."""
    if pfs0_offset < 0 or pfs0_offset + 16 > max_end:
        return None
    fh.seek(pfs0_offset)
    hdr = fh.read(16)
    if len(hdr) < 16 or hdr[:4] != b"PFS0":
        return None
    num_files = int.from_bytes(hdr[4:8], "little")
    str_size = int.from_bytes(hdr[8:12], "little")
    if num_files <= 0 or num_files > 16384 or str_size <= 0 or str_size > 4 * 1024 * 1024:
        return None
    entry_len = num_files * 24
    if pfs0_offset + 16 + entry_len + str_size > max_end:
        return None
    ent_bytes = fh.read(entry_len)
    str_bytes = fh.read(str_size)
    if len(ent_bytes) < entry_len or len(str_bytes) < str_size:
        return None
    data_start = pfs0_offset + 16 + entry_len + str_size
    entries: list[tuple[str, int, int]] = []
    for i in range(num_files):
        base = i * 24
        rel_off = int.from_bytes(ent_bytes[base : base + 8], "little")
        sz = int.from_bytes(ent_bytes[base + 8 : base + 16], "little")
        s_off = int.from_bytes(ent_bytes[base + 16 : base + 20], "little")
        if s_off >= str_size:
            continue
        nul = str_bytes.find(b"\x00", s_off)
        name = str_bytes[s_off : (nul if nul != -1 else str_size)].decode("utf-8", errors="ignore").strip()
        if name:
            entries.append((name, rel_off, sz))
    return data_start, entries


def _walk_romfs_into_dir(
    fh: BinaryIO,
    nsp_path: Path,
    romfs_base: int,
    romfs_end: int,
    target_dir: _DirNode,
) -> int:
    """Walk an unencrypted Horizon OS RomFS at `romfs_base` and populate `target_dir`."""
    if romfs_base + 0x50 > romfs_end:
        return 0
    fh.seek(romfs_base)
    rhdr = fh.read(0x50)
    if len(rhdr) < 0x50:
        return 0
    hdr_sz = int.from_bytes(rhdr[0x00:0x08], "little")
    if hdr_sz < 0x50:
        return 0
    dir_meta_off = int.from_bytes(rhdr[0x18:0x20], "little")
    dir_meta_sz = int.from_bytes(rhdr[0x20:0x28], "little")
    file_meta_off = int.from_bytes(rhdr[0x38:0x40], "little")
    file_meta_sz = int.from_bytes(rhdr[0x40:0x48], "little")
    file_data_off = int.from_bytes(rhdr[0x48:0x50], "little")

    if (
        romfs_base + dir_meta_off + dir_meta_sz > romfs_end
        or romfs_base + file_meta_off + file_meta_sz > romfs_end
        or dir_meta_sz < 0x18
    ):
        return 0

    fh.seek(romfs_base + dir_meta_off)
    dir_meta = fh.read(dir_meta_sz)
    fh.seek(romfs_base + file_meta_off)
    file_meta = fh.read(file_meta_sz)

    added = 0
    _INVALID = 0xFFFFFFFF

    def _visit_dir(d_off: int, cur_node: _DirNode, depth: int = 0) -> None:
        nonlocal added
        if depth > 64 or d_off == _INVALID or d_off + 0x18 > len(dir_meta):
            return
        _parent, _sibling, first_child_dir, first_file, _hash_next, _name_len = struct.unpack_from(
            "<6I", dir_meta, d_off
        )

        # Visit files in this directory
        f_off = first_file
        file_guard = 0
        while f_off != _INVALID and f_off + 0x20 <= len(file_meta) and file_guard < 100_000:
            file_guard += 1
            _f_parent, f_sibling, f_data_off, f_data_sz, _f_hash, f_name_len = struct.unpack_from(
                "<IIQQII", file_meta, f_off
            )
            name_end = f_off + 0x20 + f_name_len
            if name_end <= len(file_meta):
                fname = unicodedata.normalize(
                    "NFC",
                    file_meta[f_off + 0x20 : name_end].decode("utf-8", errors="replace"),
                )
                abs_off = romfs_base + file_data_off + f_data_off
                if fname and abs_off + f_data_sz <= romfs_end:
                    cur_node.files[fname] = _FileSource(
                        uncompressed_size=f_data_sz,
                        raw_path=nsp_path,
                        raw_offset=abs_off,
                    )
                    added += 1
            if f_sibling == f_off:
                break
            f_off = f_sibling

        # Visit child directories
        c_off = first_child_dir
        dir_guard = 0
        while c_off != _INVALID and c_off + 0x18 <= len(dir_meta) and dir_guard < 100_000:
            dir_guard += 1
            _cp, c_sibling, _cf, _cfile, _ch, c_name_len = struct.unpack_from(
                "<6I", dir_meta, c_off
            )
            name_end = c_off + 0x18 + c_name_len
            if name_end <= len(dir_meta):
                dname = unicodedata.normalize(
                    "NFC",
                    dir_meta[c_off + 0x18 : name_end].decode("utf-8", errors="replace"),
                )
                if dname:
                    sub = cur_node.subdirs.get(dname)
                    if sub is None:
                        sub = _make_dir(dname)
                        cur_node.subdirs[dname] = sub
                    _visit_dir(c_off, sub, depth + 1)
            if c_sibling == c_off:
                break
            c_off = c_sibling

    _visit_dir(0, target_dir)
    return added


def _locate_nca_section_pfs0_offset(fs_hdr: bytes, sec_start: int, sec_end: int, fh: BinaryIO) -> int | None:
    """Resolve the `PFS0` byte offset inside an unencrypted NCA PFS0 section."""
    # HierarchicalSha256 header begins at fs_hdr[0x08:]:
    # +0x00: master_hash(32), +0x20: block_size(4), +0x24: layer_count(4),
    # +0x28: region[0] (off u64, sz u64), +0x38: region[1] (PFS0 off u64, sz u64)
    if len(fs_hdr) >= 0x50:
        layer_count = int.from_bytes(fs_hdr[0x2C:0x30], "little")
        if layer_count >= 2:
            pfs0_rel = int.from_bytes(fs_hdr[0x40:0x48], "little")
            cand = sec_start + pfs0_rel
            if cand + 16 <= sec_end:
                fh.seek(cand)
                if fh.read(4) == b"PFS0":
                    return cand
    # Fallback: direct PFS0 at section start
    if sec_start + 16 <= sec_end:
        fh.seek(sec_start)
        if fh.read(4) == b"PFS0":
            return sec_start
    return None


def _locate_nca_section_romfs_offset(fs_hdr: bytes, sec_start: int, sec_end: int, fh: BinaryIO) -> int | None:
    """Resolve the RomFS byte offset inside an unencrypted NCA IVFC/RomFS section."""
    # IVFC header begins at fs_hdr[0x08:]:
    # +0x00: "IVFC", +0x04: version(4), +0x08: master_hash_sz(4), +0x0C: max_levels(4),
    # +0x10: levels[6] (each 24B: logical_offset u64, hash_data_size u64, block_sz_log2 u32, pad u32)
    # Level 5 (index 5) is the RomFS data level -> offset = 0x08 + 0x10 + 5*24 = 0x90
    if len(fs_hdr) >= 0xA8 and fs_hdr[0x08:0x0C] == b"IVFC":
        romfs_rel = int.from_bytes(fs_hdr[0x90:0x98], "little")
        cand = sec_start + romfs_rel
        if cand + 0x50 <= sec_end:
            return cand
    # Direct RomFS fallback
    if sec_start + 0x50 <= sec_end:
        fh.seek(sec_start)
        if int.from_bytes(fh.read(8), "little") == 0x50:
            return sec_start
    return None


def inspect_plaintext_nsp(nsp_path: Path) -> PlaintextNspInspection:
    """
    Inspect a `.nsp` file to determine if it contains unencrypted plaintext `NCA3` archives
    (as produced by *NSP Box* / Switch 2 dumpers) and extract its TitleID, version, and kind.
    """
    try:
        file_size = nsp_path.stat().st_size
        with nsp_path.open("rb") as fh:
            parsed = _parse_pfs0_at(fh, 0, file_size)
            if parsed is None:
                return PlaintextNspInspection(False, (), (), 0, NUP_KIND_BASE, 0)
            data_start, entries = parsed

            nca_entries = [
                (name, rel_off, sz)
                for name, rel_off, sz in entries
                if name.lower().endswith(".nca") and sz >= 0xC00
            ]
            if not nca_entries:
                return PlaintextNspInspection(False, (), (), 0, NUP_KIND_BASE, 0)

            tids: list[str] = []
            fams: list[str] = []
            version = 0
            kind = NUP_KIND_BASE
            saw_plaintext = False
            saw_encrypted = False

            for _name, rel_off, sz in nca_entries:
                nca_abs = data_start + rel_off
                if nca_abs + 0xC00 > file_size:
                    continue
                fh.seek(nca_abs + 0x200)
                hdr = fh.read(0x200)
                if len(hdr) < 0x200 or hdr[0:4] != b"NCA3":
                    saw_encrypted = True
                    continue
                saw_plaintext = True
                ctype = hdr[0x05]
                prog_id = int.from_bytes(hdr[0x10:0x18], "little")
                tid_hex = f"{prog_id:016X}"
                fam_hex = f"{prog_id & _HORIZON_FAMILY_MASK:016X}"
                if tid_hex not in tids:
                    tids.append(tid_hex)
                if fam_hex not in fams:
                    fams.append(fam_hex)

                if ctype == 0x04:  # Data / DLC NCA
                    kind = NUP_KIND_ADDON
                elif ctype == 0x01:  # Meta / CNMT NCA — authoritative version + kind
                    fh.seek(nca_abs + 0x240)
                    sec_tbl = fh.read(0x40)
                    fh.seek(nca_abs + 0x400)
                    fs_hdr0 = fh.read(0x200)
                    m_start = int.from_bytes(sec_tbl[0:4], "little") * 0x200
                    m_end = int.from_bytes(sec_tbl[4:8], "little") * 0x200
                    if m_end > m_start and nca_abs + m_end <= file_size:
                        pfs0_off = _locate_nca_section_pfs0_offset(
                            fs_hdr0, nca_abs + m_start, nca_abs + m_end, fh
                        )
                        if pfs0_off is not None:
                            inner = _parse_pfs0_at(fh, pfs0_off, nca_abs + m_end)
                            if inner is not None:
                                i_data, i_entries = inner
                                for iname, irel, isz in i_entries:
                                    if iname.lower().endswith(".cnmt") and isz >= 0x20:
                                        fh.seek(i_data + irel)
                                        cnmt = fh.read(0x20)
                                        if len(cnmt) >= 0x20:
                                            cnmt_tid = int.from_bytes(cnmt[0x00:0x08], "little")
                                            cnmt_ver = int.from_bytes(cnmt[0x08:0x0C], "little")
                                            cnmt_type = cnmt[0x0C]
                                            ctid_hex = f"{cnmt_tid:016X}"
                                            cfam_hex = f"{cnmt_tid & _HORIZON_FAMILY_MASK:016X}"
                                            if ctid_hex not in tids:
                                                tids.insert(0, ctid_hex)
                                            if cfam_hex not in fams:
                                                fams.insert(0, cfam_hex)
                                            version = max(version, cnmt_ver)
                                            if cnmt_type == 0x80:
                                                kind = NUP_KIND_BASE
                                            elif cnmt_type == 0x81:
                                                kind = NUP_KIND_UPDATE
                                            elif cnmt_type == 0x82:
                                                kind = NUP_KIND_ADDON

            return PlaintextNspInspection(
                is_plaintext=(saw_plaintext and not saw_encrypted),
                title_ids=tuple(tids),
                family_ids=tuple(fams),
                version=version,
                kind=kind,
                nca_count=len(nca_entries),
            )
    except OSError:
        return PlaintextNspInspection(False, (), (), 0, NUP_KIND_BASE, 0)


def _read_plaintext_nsp_packages(nsp_path: Path) -> list[_PackageSpec]:
    """Read an unencrypted plaintext `.nsp` (Game, Update, or DLC) into a `_PackageSpec`."""
    insp = inspect_plaintext_nsp(nsp_path)
    if not insp.is_plaintext or not insp.title_ids:
        raise NupError(
            f"`{nsp_path.name}` is not an unencrypted plaintext `.nsp` (encrypted Switch 2 NCAs "
            "cannot be unpacked without keys)."
        )

    file_size = nsp_path.stat().st_size
    root = _make_dir("")
    exefs_dir = _make_dir("exefs")
    romfs_dir = _make_dir("romfs")

    with nsp_path.open("rb") as fh:
        parsed = _parse_pfs0_at(fh, 0, file_size)
        if parsed is None:
            raise NupError(f"Invalid PFS0 header in `{nsp_path.name}`.")
        data_start, entries = parsed

        for name, rel_off, sz in entries:
            if not name.lower().endswith(".nca") or sz < 0xC00:
                continue
            nca_abs = data_start + rel_off
            if nca_abs + 0xC00 > file_size:
                continue
            fh.seek(nca_abs + 0x200)
            hdr = fh.read(0x200)
            if len(hdr) < 0x200 or hdr[0:4] != b"NCA3":
                continue
            ctype = hdr[0x05]
            if ctype not in (0x00, 0x04, 0x05):  # Program, Data (DLC), PublicData
                continue

            fh.seek(nca_abs + 0x240)
            sec_tbl = fh.read(0x40)
            for s_idx in range(4):
                m_start = int.from_bytes(sec_tbl[s_idx * 16 : s_idx * 16 + 4], "little") * 0x200
                m_end = int.from_bytes(sec_tbl[s_idx * 16 + 4 : s_idx * 16 + 8], "little") * 0x200
                if m_end <= m_start or nca_abs + m_end > file_size:
                    continue
                fh.seek(nca_abs + 0x400 + s_idx * 0x200)
                fs_hdr = fh.read(0x200)
                if len(fs_hdr) < 0x200:
                    continue
                fs_type = fs_hdr[2]
                if fs_type == 1 and ctype == 0x00:  # PFS0 -> ExeFS
                    pfs0_off = _locate_nca_section_pfs0_offset(
                        fs_hdr, nca_abs + m_start, nca_abs + m_end, fh
                    )
                    if pfs0_off is not None:
                        inner = _parse_pfs0_at(fh, pfs0_off, nca_abs + m_end)
                        if inner is not None:
                            i_data, i_entries = inner
                            for ename, erel, esz in i_entries:
                                norm_e = unicodedata.normalize("NFC", ename)
                                exefs_dir.files[norm_e] = _FileSource(
                                    uncompressed_size=esz,
                                    raw_path=nsp_path,
                                    raw_offset=i_data + erel,
                                )
                elif fs_type == 0:  # RomFS
                    romfs_off = _locate_nca_section_romfs_offset(
                        fs_hdr, nca_abs + m_start, nca_abs + m_end, fh
                    )
                    if romfs_off is not None:
                        _walk_romfs_into_dir(
                            fh,
                            nsp_path,
                            romfs_off,
                            nca_abs + m_end,
                            romfs_dir,
                        )

    has_exefs = bool(exefs_dir.files or exefs_dir.subdirs)
    has_romfs = bool(romfs_dir.files or romfs_dir.subdirs)
    if has_exefs:
        root.subdirs["exefs"] = exefs_dir
    if has_romfs:
        root.subdirs["romfs"] = romfs_dir

    if not has_exefs and not has_romfs:
        raise NupError(f"Plaintext `.nsp` `{nsp_path.name}` contained no extractable ExeFS or RomFS files.")

    tid_int = int(insp.title_ids[0], 16)
    flags = NUP_FLAG_STANDALONE_UPDATE if insp.kind == NUP_KIND_UPDATE else 0
    return [
        _PackageSpec(
            title_id=tid_int,
            version=insp.version,
            kind=insp.kind,
            flags=flags,
            root=root,
            has_exefs=has_exefs,
            has_romfs=has_romfs,
        )
    ]


# ------------------------------------------------------------------------------
# Extracted Switch 2 Folder (`main.npdm` + `exefs/` + `romfs/`) Reader
# ------------------------------------------------------------------------------
def inspect_main_npdm(npdm_path: Path) -> str | None:
    """
    Parse a Horizon OS `main.npdm` (`META` magic at `0x00`, `aci0_offset` at `0x70`,
    `ACI0` magic + `uint64_le program_id` at `aci0 + 0x10`) and return 16-hex TitleID or `None`.
    """
    try:
        data = npdm_path.read_bytes()
    except OSError:
        return None
    if len(data) < 0x80 or data[:4] != b"META":
        return None
    aci0_off = int.from_bytes(data[0x70:0x74], "little")
    if aci0_off + 0x18 > len(data) or data[aci0_off : aci0_off + 4] != b"ACI0":
        return None
    prog_id = int.from_bytes(data[aci0_off + 0x10 : aci0_off + 0x18], "little")
    tid = f"{prog_id:016X}"
    return tid if tid.startswith(("01", "04")) else None


def _populate_dir_from_fs(fs_dir: Path, target_node: _DirNode) -> int:
    count = 0
    for child in sorted(fs_dir.rglob("*")):
        if not child.is_file():
            continue
        rel = child.relative_to(fs_dir).parts
        if not rel:
            continue
        _insert_file(
            target_node,
            rel,
            _FileSource(
                uncompressed_size=child.stat().st_size,
                raw_path=child,
                raw_offset=0,
            ),
        )
        count += 1
    return count


def _read_folder_packages(folder_path: Path) -> list[_PackageSpec]:
    """Read an extracted Switch 2 dump folder (`exefs/` + `romfs/`, or `base/` + `updates/` + `dlc/`)."""
    specs: list[_PackageSpec] = []

    def _pack_one_dir(sub_dir: Path, kind: int, version: int = 0, fallback_tid: int = 0) -> _PackageSpec | None:
        exefs_fs = next((p for p in sub_dir.iterdir() if p.is_dir() and p.name.lower() == "exefs"), None)
        romfs_fs = next((p for p in sub_dir.iterdir() if p.is_dir() and p.name.lower() == "romfs"), None)
        if exefs_fs is None and romfs_fs is None:
            return None
        tid_int = fallback_tid
        if exefs_fs is not None:
            npdm = next((p for p in exefs_fs.iterdir() if p.is_file() and p.name.lower() == "main.npdm"), None)
            if npdm is not None:
                parsed_tid = inspect_main_npdm(npdm)
                if parsed_tid:
                    tid_int = int(parsed_tid, 16)
        if tid_int == 0:
            raise NupError(f"Cannot determine TitleID for extracted Switch 2 folder `{sub_dir}`.")

        root = _make_dir("")
        has_exefs = False
        has_romfs = False
        if exefs_fs is not None:
            e_node = _make_dir("exefs")
            if _populate_dir_from_fs(exefs_fs, e_node) > 0:
                root.subdirs["exefs"] = e_node
                has_exefs = True
        if romfs_fs is not None:
            r_node = _make_dir("romfs")
            if _populate_dir_from_fs(romfs_fs, r_node) > 0:
                root.subdirs["romfs"] = r_node
                has_romfs = True
        if not has_exefs and not has_romfs:
            return None
        flags = NUP_FLAG_STANDALONE_UPDATE if kind == NUP_KIND_UPDATE else 0
        return _PackageSpec(
            title_id=tid_int,
            version=version,
            kind=kind,
            flags=flags,
            root=root,
            has_exefs=has_exefs,
            has_romfs=has_romfs,
        )

    # 1. Structured `a55uka/nup` layout: `base/`, `updates/<ver>/`, `dlc/<tid>/`
    base_dir = next((p for p in folder_path.iterdir() if p.is_dir() and p.name.lower() == "base"), None)
    updates_dir = next((p for p in folder_path.iterdir() if p.is_dir() and p.name.lower() == "updates"), None)
    dlc_dir = next((p for p in folder_path.iterdir() if p.is_dir() and p.name.lower() == "dlc"), None)

    if base_dir is not None or updates_dir is not None or dlc_dir is not None:
        base_tid = 0
        if base_dir is not None:
            spec = _pack_one_dir(base_dir, NUP_KIND_BASE, version=0)
            if spec is not None:
                base_tid = spec.title_id
                specs.append(spec)
        if updates_dir is not None:
            for ver_dir in sorted(p for p in updates_dir.iterdir() if p.is_dir()):
                ver_num = int(ver_dir.name) if ver_dir.name.isdigit() else 0
                spec = _pack_one_dir(ver_dir, NUP_KIND_UPDATE, version=ver_num, fallback_tid=base_tid)
                if spec is not None:
                    specs.append(spec)
        if dlc_dir is not None:
            for tid_dir in sorted(p for p in dlc_dir.iterdir() if p.is_dir()):
                try:
                    dlc_tid = int(tid_dir.name, 16)
                except ValueError:
                    dlc_tid = 0
                spec = _pack_one_dir(tid_dir, NUP_KIND_ADDON, version=0, fallback_tid=dlc_tid)
                if spec is not None:
                    specs.append(spec)
        if specs:
            return specs

    # 2. Direct single-game folder containing `exefs/` and/or `romfs/`
    direct = _pack_one_dir(folder_path, NUP_KIND_BASE, version=0)
    if direct is not None:
        return [direct]

    raise NupError(f"No `exefs/` or `romfs/` dump structure found in `{folder_path}`.")


# ------------------------------------------------------------------------------
# NUP v1 Writer & Merger (`merge_to_nup`)
# ------------------------------------------------------------------------------
def _align16(val: int) -> int:
    return (val + 15) & ~15


def _compute_nup_uuid(packages: list[_PackageSpec]) -> bytes:
    h = hashlib.sha256()
    for pkg in packages:
        h.update(struct.pack("<QIB", pkg.title_id, pkg.version, pkg.kind))
    return h.digest()[:16]


def _write_nup_packages(
    packages: list[_PackageSpec],
    out_path: Path,
    *,
    compression_level: int = 3,
) -> NupInspection:
    """
    Serialize `packages` into a spec-compliant `NUP\\x01` container at `out_path`.

    Uses a 2-pass layout:
      1. Flatten directory/file trees (sorted bytewise UTF-8) and build TOC sizes to determine
         the exact 16-byte aligned `blob_offset`.
      2. Stream blob extents directly into `out_path` starting at `blob_offset` (stream-copying
         existing `.nup` extents with zero recompression and deduplicating identical extents by
         `(sha256, uncompressed_size)`), then write the finalized Superblock + TOC with SHA-256.
    """
    if not packages:
        raise NupError("Cannot write an empty NUP container (0 packages).")

    has_base = any(p.kind == NUP_KIND_BASE for p in packages)
    for p in packages:
        if p.kind == NUP_KIND_UPDATE:
            if has_base:
                p.flags &= ~NUP_FLAG_STANDALONE_UPDATE
            else:
                p.flags |= NUP_FLAG_STANDALONE_UPDATE

    # Deterministic ordering: BASE -> UPDATE (ascending version) -> ADDON (ascending title_id, version)
    packages.sort(key=lambda p: (p.kind, p.title_id, p.version))

    # Flatten dirs, files, children[], and string_pool
    dirs_meta: list[tuple[int, int, int, int]] = []  # (name_off, name_len, first_child, child_count)
    files_meta: list[tuple[int, int, _FileSource]] = []  # (name_off, name_len, FileSource)
    children_links: list[list[tuple[bytes, bool, int]]] = []  # per dir: [(utf8_name, is_dir, idx)]

    str_pool = bytearray()
    str_cache: dict[bytes, tuple[int, int]] = {}

    def _intern_str(s: str) -> tuple[int, int]:
        raw = unicodedata.normalize("NFC", s).encode("utf-8")
        hit = str_cache.get(raw)
        if hit is not None:
            return hit
        off = len(str_pool)
        str_pool.extend(raw)
        pair = (off, len(raw))
        str_cache[raw] = pair
        return pair

    def _flatten_dir(node: _DirNode) -> int:
        dir_idx = len(dirs_meta)
        n_off, n_len = _intern_str(node.name)
        dirs_meta.append((n_off, n_len, 0, 0))
        # Pre-allocate slot in lockstep with `dirs_meta` so `children_links[dir_idx]`
        # ALWAYS matches `dirs_meta[dir_idx]` regardless of recursive depth!
        children_links.append([])
        entries: list[tuple[bytes, bool, int]] = []

        for dname, sub in node.subdirs.items():
            sub_idx = _flatten_dir(sub)
            entries.append((unicodedata.normalize("NFC", dname).encode("utf-8"), True, sub_idx))

        for fname, fsrc in node.files.items():
            f_idx = len(files_meta)
            fn_off, fn_len = _intern_str(fname)
            files_meta.append((fn_off, fn_len, fsrc))
            entries.append((unicodedata.normalize("NFC", fname).encode("utf-8"), False, f_idx))

        # Bytewise UTF-8 lexicographic sort required by NUP v1 SPEC.md
        entries.sort(key=lambda item: item[0])
        children_links[dir_idx] = entries
        return dir_idx

    pkg_dir_indices: list[tuple[int, int, int]] = []  # (root_dir, exefs_dir, romfs_dir)
    for pkg in packages:
        root_idx = _flatten_dir(pkg.root)
        # Locate direct `exefs` and `romfs` child dir indices
        exefs_idx = NUP_NO_DIR
        romfs_idx = NUP_NO_DIR
        for utf8_name, is_dir, idx in children_links[root_idx]:
            if is_dir and utf8_name == b"exefs":
                exefs_idx = idx
            elif is_dir and utf8_name == b"romfs":
                romfs_idx = idx
        pkg_dir_indices.append((root_idx, exefs_idx, romfs_idx))

    dir_count = len(dirs_meta)
    file_count = len(files_meta)

    children_flat: list[int] = []
    final_dirs_meta: list[tuple[int, int, int, int]] = []
    for d_idx, (n_off, n_len, _, _) in enumerate(dirs_meta):
        first_ch = len(children_flat)
        ch_list = children_links[d_idx]
        for _utf8_name, is_dir, target_idx in ch_list:
            children_flat.append(target_idx if is_dir else (dir_count + target_idx))
        final_dirs_meta.append((n_off, n_len, first_ch, len(ch_list)))

    # Compute exact TOC size & 16-byte aligned blob_offset
    pkg_table_bytes = len(packages) * NUP_PACKAGE_SIZE
    dir_table_bytes = dir_count * NUP_DIR_SIZE
    file_table_bytes = file_count * NUP_FILE_SIZE
    children_bytes_len = len(children_flat) * 4
    str_pool_off = (
        NUP_TOC_HEADER_SIZE + pkg_table_bytes + dir_table_bytes + file_table_bytes + children_bytes_len
    )
    toc_size = str_pool_off + len(str_pool)
    toc_offset = NUP_HEADER_SIZE
    blob_offset = _align16(toc_offset + toc_size)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Extent deduplication table: `(sha256, uncompressed_size) -> (extent_offset, extent_size, codec)`
    dedup_extents: dict[tuple[bytes, int], tuple[int, int, int]] = {}
    # Resolved file records ready for TOC serialization
    resolved_files: list[tuple[int, int, int, int, int, bytes, int]] = []

    open_handles: dict[Path, BinaryIO] = {}
    try:
        def _get_handle(p: Path) -> BinaryIO:
            fh = open_handles.get(p)
            if fh is None:
                fh = p.open("rb")
                open_handles[p] = fh
            return fh

        with out_path.open("wb") as fout:
            # Reserve space for Superblock + TOC + alignment padding
            fout.seek(blob_offset)

            for fn_off, fn_len, fsrc in files_meta:
                # 1. Fast zero-recompression path for existing `.nup` extents
                if fsrc.nup_path is not None and fsrc.sha256 is not None:
                    dedup_key = (fsrc.sha256, fsrc.uncompressed_size)
                    existing = dedup_extents.get(dedup_key)
                    if existing is not None:
                        e_off, e_sz, e_codec = existing
                    else:
                        cur_pos = _align16(fout.tell())
                        if cur_pos > fout.tell():
                            fout.write(b"\x00" * (cur_pos - fout.tell()))
                        e_off = cur_pos
                        src_fh = _get_handle(fsrc.nup_path)
                        src_fh.seek(fsrc.extent_offset)
                        rem = fsrc.extent_size
                        while rem > 0:
                            chunk = src_fh.read(min(_COPY_CHUNK, rem))
                            if not chunk:
                                raise NupError(
                                    f"Unexpected EOF copying extent from `{fsrc.nup_path.name}`."
                                )
                            fout.write(chunk)
                            rem -= len(chunk)
                        e_sz = fsrc.extent_size
                        e_codec = fsrc.codec
                        dedup_extents[dedup_key] = (e_off, e_sz, e_codec)
                    resolved_files.append(
                        (fn_off, fn_len, fsrc.uncompressed_size, e_off, e_sz, fsrc.sha256, e_codec)
                    )
                    continue

                # 2. Raw file / plaintext `.nsp` slice / in-memory bytes -> SHA-256 + optional Zstd
                if fsrc.raw_bytes is not None:
                    raw_data = fsrc.raw_bytes
                elif fsrc.raw_path is not None:
                    src_fh = _get_handle(fsrc.raw_path)
                    src_fh.seek(fsrc.raw_offset)
                    raw_data = src_fh.read(fsrc.uncompressed_size)
                    if len(raw_data) != fsrc.uncompressed_size:
                        raise NupError(
                            f"Unexpected EOF reading `{fsrc.raw_path.name}` "
                            f"(expected {fsrc.uncompressed_size} B, got {len(raw_data)} B)."
                        )
                else:
                    raw_data = b""

                sha_bytes = hashlib.sha256(raw_data).digest()
                dedup_key = (sha_bytes, len(raw_data))
                existing = dedup_extents.get(dedup_key)
                if existing is not None:
                    e_off, e_sz, e_codec = existing
                else:
                    cur_pos = _align16(fout.tell())
                    if cur_pos > fout.tell():
                        fout.write(b"\x00" * (cur_pos - fout.tell()))
                    e_off = cur_pos
                    comp = _zstd_compress(raw_data, level=compression_level)
                    if comp is not None and len(comp) < len(raw_data):
                        fout.write(comp)
                        e_sz = len(comp)
                        e_codec = NUP_CODEC_ZSTD
                    else:
                        fout.write(raw_data)
                        e_sz = len(raw_data)
                        e_codec = NUP_CODEC_RAW
                    dedup_extents[dedup_key] = (e_off, e_sz, e_codec)

                resolved_files.append(
                    (fn_off, fn_len, len(raw_data), e_off, e_sz, sha_bytes, e_codec)
                )

            # Write optional per-package TLV metadata blocks (title, publisher, version, icon)
            pkg_meta_spans: list[tuple[int, int]] = []
            for pkg in packages:
                if pkg.meta_bytes:
                    cur_pos = _align16(fout.tell())
                    if cur_pos > fout.tell():
                        fout.write(b"\x00" * (cur_pos - fout.tell()))
                    fout.write(pkg.meta_bytes)
                    pkg_meta_spans.append((cur_pos, len(pkg.meta_bytes)))
                else:
                    pkg_meta_spans.append((0, 0))

            total_file_size = fout.tell()

            # Build TOC buffer
            toc_buf = bytearray(toc_size)
            _TOC_HEADER_STRUCT.pack_into(
                toc_buf,
                0,
                NUP_TOC_MAGIC,
                len(packages),
                dir_count,
                file_count,
                str_pool_off,
                len(str_pool),
                0,
            )
            cursor = NUP_TOC_HEADER_SIZE
            for pkg, (r_idx, e_idx, rm_idx), (m_off, m_sz) in zip(packages, pkg_dir_indices, pkg_meta_spans):
                _PACKAGE_STRUCT.pack_into(
                    toc_buf,
                    cursor,
                    pkg.title_id,
                    r_idx,
                    e_idx,
                    rm_idx,
                    pkg.version,
                    pkg.kind,
                    pkg.flags,
                    0,
                    0,
                    m_off,
                    m_sz,
                    b"\x00" * 20,
                )
                cursor += NUP_PACKAGE_SIZE

            for n_off, n_len, first_ch, ch_cnt in final_dirs_meta:
                _DIR_STRUCT.pack_into(toc_buf, cursor, n_off, n_len, first_ch, ch_cnt, 0)
                cursor += NUP_DIR_SIZE

            for fn_off, fn_len, uncomp_sz, e_off, e_sz, sha_b, codec in resolved_files:
                _FILE_STRUCT.pack_into(
                    toc_buf,
                    cursor,
                    fn_off,
                    fn_len,
                    uncomp_sz,
                    e_off,
                    e_sz,
                    sha_b,
                    codec,
                    0,
                    0,
                    b"\x00" * 12,
                )
                cursor += NUP_FILE_SIZE

            if children_flat:
                struct.pack_into(f"<{len(children_flat)}I", toc_buf, cursor, *children_flat)
                cursor += children_bytes_len

            toc_buf[str_pool_off : str_pool_off + len(str_pool)] = str_pool

            toc_sha256 = hashlib.sha256(toc_buf).digest()
            uuid_bytes = _compute_nup_uuid(packages)
            sb_bytes = _SUPERBLOCK_STRUCT.pack(
                NUP_MAGIC,
                NUP_HEADER_SIZE,
                NUP_HEADER_VERSION,
                toc_offset,
                toc_size,
                toc_sha256,
                blob_offset,
                total_file_size,
                len(packages),
                0,
                uuid_bytes,
                b"\x00" * 32,
            )

            fout.seek(0)
            fout.write(sb_bytes)
            fout.write(toc_buf)
            if blob_offset > toc_offset + toc_size:
                fout.write(b"\x00" * (blob_offset - (toc_offset + toc_size)))
            fout.flush()
    except Exception:
        out_path.unlink(missing_ok=True)
        raise
    finally:
        for fh in open_handles.values():
            try:
                fh.close()
            except OSError:
                pass

    return inspect_nup_file(out_path, verify_toc_hash=True)


def merge_to_nup(
    sources: list[Path],
    out_path: Path,
    *,
    compression_level: int = 3,
    strip_existing_updates_from_first: bool = False,
) -> NupInspection:
    """
    Merge any combination of `.nup` containers, plaintext `.nsp` packages, and extracted
    Switch 2 dump folders into a single verified `NUP\\x01` container at `out_path`.

    Package deduplication rules:
      - At most one Base (`kind=0`) package (preferring the first Base encountered).
      - Keeps the highest Update (`kind=1`) version across all sources; when
        `strip_existing_updates_from_first=True` (confirmed update downgrade), drops any
        existing Update records from `sources[0]` (the NAS donor) so the incoming older
        Update replaces it cleanly while preserving Base + all DLCs.
      - Keeps all distinct Add-on/DLC (`kind=2`) TitleIDs, keeping the highest version
        if the same DLC TitleID appears more than once.
    """
    if not sources:
        raise NupError("`merge_to_nup` requires at least one source path.")

    base_pkg: _PackageSpec | None = None
    best_update: _PackageSpec | None = None
    addons_by_tid: dict[int, _PackageSpec] = {}

    for idx, src in enumerate(sources):
        if src.is_dir():
            pkgs = _read_folder_packages(src)
        elif src.suffix.lower() == ".nup":
            pkgs = _read_nup_packages(src)
        elif src.suffix.lower() == ".nsp":
            pkgs = _read_plaintext_nsp_packages(src)
        else:
            raise NupError(
                f"Unsupported source format for NUP merge: `{src.name}` "
                "(supported: `.nup`, plaintext `.nsp`, or extracted `exefs/`+`romfs/` folder)."
            )

        for pkg in pkgs:
            if pkg.kind == NUP_KIND_BASE:
                if base_pkg is None:
                    base_pkg = pkg
            elif pkg.kind == NUP_KIND_UPDATE:
                if idx == 0 and strip_existing_updates_from_first:
                    continue
                if best_update is None or pkg.version >= best_update.version:
                    best_update = pkg
            else:
                prev = addons_by_tid.get(pkg.title_id)
                if prev is None or pkg.version >= prev.version:
                    addons_by_tid[pkg.title_id] = pkg

    merged_pkgs: list[_PackageSpec] = []
    if base_pkg is not None:
        merged_pkgs.append(base_pkg)
    if best_update is not None:
        merged_pkgs.append(best_update)
    for tid in sorted(addons_by_tid):
        merged_pkgs.append(addons_by_tid[tid])

    if not merged_pkgs:
        raise NupError("No valid packages found across NUP merge sources.")

    return _write_nup_packages(merged_pkgs, out_path, compression_level=compression_level)
