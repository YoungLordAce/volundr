"""Archive inspection ('Peek Before Extracting'), Arcade trap prevention, and staging extraction."""

from __future__ import annotations

import bz2
import functools
import gzip
import lzma
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from typing import BinaryIO
import uuid
import zipfile
from pathlib import Path, PurePosixPath

from src.arcade_db import classify_arcade_archive
from src.config_loader import check_seven_zip_supports_rar
from src.constants import SINGLE_STREAM_ARCHIVE_EXTENSIONS, SUPPORTED_ARCHIVE_EXTENSIONS
from src.models import ArchiveEntry, ArchiveInspection, PipelineConfig
from src.runner import run_capture, stream_stdout_slice

_TRACK_NUM_RE = re.compile(r"\btrack\s*0*(\d+)\b", re.IGNORECASE)
_SECONDARY_TRACK_EXTS: frozenset[str] = frozenset({".bin", ".raw", ".wav", ".ape", ".ogg"})
_PREVIEW_DESCRIPTOR_MAX_BYTES = 256 * 1024
_CUE_PREVIEW_FILE_RE = re.compile(r"""^\s*FILE\s+(?:"([^"]+)"|'([^']+)'|(\S+))\s+(\S+)""", re.IGNORECASE)
_CUE_PREVIEW_TRACK_RE = re.compile(r"^\s*TRACK\s+(\d+)\s+(\S+)", re.IGNORECASE)


class ArchiveError(RuntimeError):
    """Raised when an archive cannot be listed, validated, or extracted."""


class InsufficientStagingSpaceError(ArchiveError):
    """Raised when local staging disk lacks space to safely extract and convert an archive."""


_STAGING_LOCK_GUARD = threading.Lock()
_ACTIVE_STAGING_LOCKS: set[Path] = set()


class StagingLock:
    """Cross-platform non-blocking advisory lock protecting active `.staging/` jobs from stale-purge."""

    def __init__(self, lock_path: Path, fd: int) -> None:
        self.path = lock_path.resolve()
        self._fd: int | None = fd
        with _STAGING_LOCK_GUARD:
            _ACTIVE_STAGING_LOCKS.add(self.path)

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        with _STAGING_LOCK_GUARD:
            _ACTIVE_STAGING_LOCKS.discard(self.path)
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def acquire_staging_lock(lock_path: Path) -> StagingLock | None:
    """Acquire an exclusive non-blocking lock on `lock_path`; return `None` if unavailable."""
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(lock_path, flags, 0o600)
    except OSError:
        return None

    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"1")
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None

    return StagingLock(lock_path, fd)


def is_staging_lock_held(lock_path: Path) -> bool:
    """Return True if `lock_path` is actively held by this process or another live OS process."""
    try:
        resolved = lock_path.resolve()
    except OSError:
        return False

    with _STAGING_LOCK_GUARD:
        if resolved in _ACTIVE_STAGING_LOCKS:
            return True

    if not lock_path.is_file():
        return False

    fd: int | None = None
    try:
        fd = os.open(lock_path, os.O_RDWR)
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class StagingJobDir:
    """Context manager that allocates an isolated `.staging/<prefix><uuid>` directory and purges it on exit."""

    def __init__(
        self,
        config: PipelineConfig,
        prefix: str = "job_",
        create: bool = False,
    ) -> None:
        self.path = config.paths.staging_dir / f"{prefix}{uuid.uuid4().hex[:12]}"
        self._create = create
        self._lock: StagingLock | None = None

    def __enter__(self) -> Path:
        self._lock = acquire_staging_lock(self.path.parent / f".lock_{self.path.name}")
        if self._create:
            self.path.mkdir(parents=True, exist_ok=True)
        return self.path

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            shutil.rmtree(self.path, ignore_errors=True)
        finally:
            if self._lock is not None:
                self._lock.release()
                self._lock = None


_PART_RAR_RE = re.compile(r"^(?P<base>.+)\.part(?P<digits>\d+)\.rar$", re.IGNORECASE)
_SPLIT_NUM_ARCHIVE_RE = re.compile(r"^(?P<base>.+\.(?:7z|zip|rar))\.(?P<digits>\d{3})$", re.IGNORECASE)
_LEGACY_RAR_VOL_RE = re.compile(r"^(?P<base>.+)\.r(?P<digits>\d{2})$", re.IGNORECASE)
_STRIP_INNER_ROM_EXTS: frozenset[str] = frozenset({
    ".bin", ".img", ".iso", ".raw", ".mdf", ".cue", ".gdi", ".chd", ".rvz", ".gcz", ".ciso", ".cso", ".zso", ".cdi",
    ".wbfs", ".pbp", ".gba", ".nds", ".3ds", ".cci", ".cia", ".nes", ".fds", ".sfc", ".smc", ".n64", ".z64", ".v64",
    ".nsp", ".xci", ".nsz", ".xcz", ".wua", ".wux", ".wud", ".vpk", ".pkg",
    ".gb", ".sgb", ".gbc", ".cgb", ".vb", ".vboy",
    ".md", ".gen", ".smd", ".32x", ".sms", ".gg", ".sg",
    ".pce", ".sgx", ".ngp", ".ngc", ".ws", ".wsc",
    ".a26", ".a52", ".a78", ".lnx", ".lyx", ".j64", ".jag", ".col", ".mx1", ".mx2", ".vec",
})


def classify_multipart_archive(path: Path) -> tuple[Path, list[Path]] | None:
    """
    Detect multi-volume split archives and return `(primary_volume, sorted_existing_volumes)`:
      - Modern RAR: `Game.part01.rar` / `Game.part1.rar` (primary) + `Game.part02.rar`+ (secondary)
      - Legacy RAR: `Game.rar` (primary) + `Game.r00`..`Game.r99` (secondary)
      - Split 7z/ZIP/RAR: `Game.7z.001` / `Game.zip.001` (primary) + `.002`..`.099` (secondary)

    Returns `None` for single-volume standalone archives or non-archive files.
    """
    name = path.name
    parent = path.parent

    def _iter_sibling_files() -> list[Path]:
        if not parent.is_dir():
            return []
        try:
            return [p for p in parent.iterdir() if p.is_file()]
        except OSError:
            return []

    # 1. Modern RAR (`*.part01.rar`, `*.part1.rar`, `*.part02.rar`, ...)
    m_part = _PART_RAR_RE.match(name)
    if m_part:
        base = m_part.group("base")
        digits = m_part.group("digits")
        base_low = base.lower()
        found: list[tuple[int, Path]] = []
        primary: Path | None = None
        for sib in _iter_sibling_files():
            sm = _PART_RAR_RE.match(sib.name)
            if sm and sm.group("base").lower() == base_low:
                num = int(sm.group("digits"))
                res_sib = sib.resolve()
                found.append((num, res_sib))
                if num == 1:
                    primary = res_sib
        found.sort(key=lambda item: (item[0], item[1].name.lower()))
        if primary is None:
            pad = max(1, len(digits))
            primary = (parent / f"{base}.part{'1'.zfill(pad)}.rar").resolve()
        return primary, [p for _, p in found]

    # 2. Split 7z / ZIP / RAR (`*.7z.001`, `*.zip.001`, `*.rar.001`, `.002`...)
    m_split = _SPLIT_NUM_ARCHIVE_RE.match(name)
    if m_split:
        base = m_split.group("base")
        base_low = base.lower()
        found = []
        primary = None
        for sib in _iter_sibling_files():
            sm = _SPLIT_NUM_ARCHIVE_RE.match(sib.name)
            if sm and sm.group("base").lower() == base_low:
                num = int(sm.group("digits"))
                res_sib = sib.resolve()
                found.append((num, res_sib))
                if num == 1:
                    primary = res_sib
        found.sort(key=lambda item: (item[0], item[1].name.lower()))
        if primary is None:
            primary = (parent / f"{base}.001").resolve()
        return primary, [p for _, p in found]

    # 3. Legacy split RAR (`*.rar` + `*.r00`..`*.r99`)
    m_leg = _LEGACY_RAR_VOL_RE.match(name)
    if m_leg:
        base = m_leg.group("base")
        base_low = base.lower()
        primary = None
        r_vols: list[tuple[int, Path]] = []
        for sib in _iter_sibling_files():
            if sib.suffix.lower() == ".rar" and sib.stem.lower() == base_low and not _PART_RAR_RE.match(sib.name):
                primary = sib.resolve()
            else:
                lm = _LEGACY_RAR_VOL_RE.match(sib.name)
                if lm and lm.group("base").lower() == base_low:
                    r_vols.append((int(lm.group("digits")), sib.resolve()))
        r_vols.sort(key=lambda item: (item[0], item[1].name.lower()))
        if primary is None:
            primary = (parent / f"{base}.rar").resolve()
            parts = [p for _, p in r_vols]
        else:
            parts = [primary, *[p for _, p in r_vols]]
        return primary, parts

    if path.suffix.lower() == ".rar":
        base_low = path.stem.lower()
        r_vols = []
        for sib in _iter_sibling_files():
            lm = _LEGACY_RAR_VOL_RE.match(sib.name)
            if lm and lm.group("base").lower() == base_low:
                r_vols.append((int(lm.group("digits")), sib.resolve()))
        if r_vols:
            r_vols.sort(key=lambda item: (item[0], item[1].name.lower()))
            res_self = path.resolve()
            return res_self, [res_self, *[p for _, p in r_vols]]

    return None


def is_secondary_multipart_volume(path: Path) -> bool:
    """Return True if `path` is a non-primary volume of a split archive (`.part02.rar`, `.r00`, `.7z.002`)."""
    name = path.name
    m_part = _PART_RAR_RE.match(name)
    if m_part:
        return int(m_part.group("digits")) >= 2
    m_split = _SPLIT_NUM_ARCHIVE_RE.match(name)
    if m_split:
        return int(m_split.group("digits")) >= 2
    if _LEGACY_RAR_VOL_RE.match(name):
        return True
    return False


def has_contiguous_multipart_volumes(parts: list[Path]) -> bool:
    """
    Return True if `parts` (from `classify_multipart_archive`) contains at least 2 volumes
    with no missing gaps in the volume sequence (e.g. `part1` + `part3` missing `part2` -> False).
    """
    if len(parts) < 2:
        return False
    first_name = parts[0].name
    if _PART_RAR_RE.match(first_name):
        nums = [int(m.group("digits")) for p in parts if (m := _PART_RAR_RE.match(p.name))]
        return len(nums) == len(parts) and nums == list(range(1, len(nums) + 1))
    if _SPLIT_NUM_ARCHIVE_RE.match(first_name):
        nums = [int(m.group("digits")) for p in parts if (m := _SPLIT_NUM_ARCHIVE_RE.match(p.name))]
        return len(nums) == len(parts) and nums == list(range(1, len(nums) + 1))
    if parts[0].suffix.lower() == ".rar":
        r_nums = [int(m.group("digits")) for p in parts[1:] if (m := _LEGACY_RAR_VOL_RE.match(p.name))]
        return len(r_nums) == len(parts) - 1 and r_nums == list(range(0, len(r_nums)))
    return True


def strip_archive_suffixes(filename: str) -> str:
    """
    Strip multi-volume and single-stream archive suffixes to recover the clean outer title stem:
      - `'Game (USA).part01.rar'` -> `'Game (USA)'`
      - `'Game (USA).7z.001'`     -> `'Game (USA)'`
      - `'Game (USA).bin.ecm'`    -> `'Game (USA)'`
      - `'Game (USA).iso.gz'`     -> `'Game (USA)'`
    """
    m_part = _PART_RAR_RE.match(filename)
    if m_part:
        return m_part.group("base")
    m_split = _SPLIT_NUM_ARCHIVE_RE.match(filename)
    if m_split:
        inner_base = m_split.group("base")
        return Path(inner_base).stem
    p = Path(filename)
    ext = p.suffix.lower()
    if ext in SINGLE_STREAM_ARCHIVE_EXTENSIONS:
        inner = Path(p.stem)
        if inner.suffix.lower() in _STRIP_INNER_ROM_EXTS:
            return inner.stem
        return p.stem
    if ext in SUPPORTED_ARCHIVE_EXTENSIONS:
        return p.stem
    return p.stem


def is_archive(path: Path) -> bool:
    """
    Return True if `path` is a supported archive container (`.zip`, `.7z`, `.rar`,
    single-stream `.gz`/`.xz`/`.bz2`/`.zst`/`.ecm`, or split primary `.7z.001`/`.zip.001`/`.rar.001`).
    """
    if path.suffix.lower() in SUPPORTED_ARCHIVE_EXTENSIONS:
        return True
    m_split = _SPLIT_NUM_ARCHIVE_RE.match(path.name)
    return bool(m_split and int(m_split.group("digits")) == 1)


def _single_stream_inner_name(archive_path: Path) -> str:
    """Return the decompressed filename for a single-stream `.ecm`/`.gz`/`.xz`/`.bz2`/`.zst` file."""
    ext = archive_path.suffix.lower()
    stem = archive_path.stem
    if ext == ".ecm":
        if Path(stem).suffix:
            return stem
        return f"{stem}.bin"
    return stem or f"{archive_path.name}.out"


# ---------------------------------------------------------------------------
# Pure-Python Neill Corlett un-ECM (Mode 1 & Mode 2 XA EDC/ECC reconstruction)
# ---------------------------------------------------------------------------
_ECM_CD_SYNC: bytes = b"\x00\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x00"


def _init_ecm_tables() -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    edc_lut: list[int] = [0] * 256
    ecc_f_lut: list[int] = [0] * 256
    ecc_b_lut: list[int] = [0] * 256
    for i in range(256):
        j = (i << 1) ^ (0x11D if (i & 0x80) else 0)
        ecc_f_lut[i] = j
        ecc_b_lut[i ^ j] = i
        edc = i
        for _ in range(8):
            edc = (edc >> 1) ^ (0xD8018001 if (edc & 1) else 0)
        edc_lut[i] = edc
    return tuple(edc_lut), tuple(ecc_f_lut), tuple(ecc_b_lut)


_ECM_EDC_LUT, _ECM_ECC_F_LUT, _ECM_ECC_B_LUT = _init_ecm_tables()


def _ecm_edc_update(edc: int, data: bytes | bytearray | memoryview) -> int:
    lut = _ECM_EDC_LUT
    for b in data:
        edc = ((edc >> 8) ^ lut[(edc ^ b) & 0xFF]) & 0xFFFFFFFF
    return edc


def _ecm_ecc_writepq(
    address: bytes,
    data: memoryview,
    major_count: int,
    minor_count: int,
    major_mult: int,
    minor_inc: int,
    dest: bytearray,
    dest_offset: int,
) -> None:
    size = major_count * minor_count
    f_lut = _ECM_ECC_F_LUT
    b_lut = _ECM_ECC_B_LUT
    for major in range(major_count):
        index = (major >> 1) * major_mult + (major & 1)
        ecc_a = 0
        ecc_b = 0
        for _ in range(minor_count):
            temp = address[index] if index < 4 else data[index - 4]
            index += minor_inc
            if index >= size:
                index -= size
            ecc_a ^= temp
            ecc_b ^= temp
            ecc_a = f_lut[ecc_a]
        ecc_a = b_lut[f_lut[ecc_a] ^ ecc_b]
        dest[dest_offset + major] = ecc_a
        dest[dest_offset + major + major_count] = ecc_a ^ ecc_b


def _ecm_eccedc_generate(sector: bytearray, sector_type: int) -> None:
    """Reconstruct CD-ROM EDC and Reed-Solomon P/Q ECC parity bytes in-place inside `sector`."""
    view = memoryview(sector)
    if sector_type == 1:
        edc = _ecm_edc_update(0, view[0x000:0x810])
        sector[0x810:0x814] = edc.to_bytes(4, "little")
        sector[0x814:0x81C] = b"\x00\x00\x00\x00\x00\x00\x00\x00"
        addr = bytes(sector[0x00C:0x010])
        _ecm_ecc_writepq(addr, view[0x010:0x81C], 86, 24, 2, 86, sector, 0x81C)
        _ecm_ecc_writepq(addr, view[0x010:0x8C8], 52, 43, 86, 88, sector, 0x8C8)
    elif sector_type == 2:
        sector[0x010:0x014] = sector[0x014:0x018]
        edc = _ecm_edc_update(0, view[0x010:0x818])
        sector[0x818:0x81C] = edc.to_bytes(4, "little")
        zero_addr = b"\x00\x00\x00\x00"
        _ecm_ecc_writepq(zero_addr, view[0x010:0x81C], 86, 24, 2, 86, sector, 0x81C)
        _ecm_ecc_writepq(zero_addr, view[0x010:0x8C8], 52, 43, 86, 88, sector, 0x8C8)
    elif sector_type == 3:
        sector[0x010:0x014] = sector[0x014:0x018]
        edc = _ecm_edc_update(0, view[0x010:0x92C])
        sector[0x92C:0x930] = edc.to_bytes(4, "little")


def _read_exact(fh: BinaryIO, length: int, context: str) -> bytes:
    buf = fh.read(length)
    if len(buf) != length:
        raise ArchiveError(f"Unexpected EOF in ECM stream while reading {context}")
    return buf


def unecm_stream(
    src_fh: BinaryIO,
    dst_fh: BinaryIO,
    *,
    max_output_bytes: int | None = None,
) -> int:
    """
    Pure-Python Neill Corlett un-ECM decoder reconstructing Mode 1 (2352B) and Mode 2 XA
    Form 1 / Form 2 (2336B) CD-ROM sectors with full EDC and Reed-Solomon P/Q ECC verification.

    When `max_output_bytes` is set (header preview mode), stops cleanly once that many output
    bytes have been written without requiring the trailing full-stream EDC footer.
    """
    magic = src_fh.read(4)
    if magic != b"ECM\x00":
        raise ArchiveError(f"Invalid ECM header magic: {magic!r}")

    running_edc = 0
    written = 0
    sector = bytearray(2352)
    sector[0x000:0x00C] = _ECM_CD_SYNC

    def _emit(chunk: bytes | bytearray | memoryview) -> bool:
        nonlocal running_edc, written
        if max_output_bytes is not None:
            rem = max_output_bytes - written
            if rem <= 0:
                return True
            if len(chunk) > rem:
                chunk = chunk[:rem]
            dst_fh.write(chunk)
            written += len(chunk)
            return written >= max_output_bytes
        dst_fh.write(chunk)
        running_edc = _ecm_edc_update(running_edc, chunk)
        written += len(chunk)
        return False

    while True:
        first_b = src_fh.read(1)
        if not first_b:
            raise ArchiveError("Unexpected EOF in ECM stream before end-of-stream marker")
        c = first_b[0]
        sec_type = c & 0x03
        num = (c >> 2) & 0x1F
        bits = 5
        while c & 0x80:
            nxt = src_fh.read(1)
            if not nxt:
                raise ArchiveError("Unexpected EOF in ECM variable-length chunk header")
            c = nxt[0]
            num |= (c & 0x7F) << bits
            bits += 7
            if bits > 40:
                raise ArchiveError("Corrupt ECM chunk header (overflow)")

        if num == 0xFFFFFFFF:
            footer = _read_exact(src_fh, 4, "final EDC footer")
            if max_output_bytes is None:
                expected_edc = int.from_bytes(footer, "little")
                if running_edc != expected_edc:
                    raise ArchiveError(
                        f"ECM stream EDC checksum mismatch: expected 0x{expected_edc:08X}, "
                        f"computed 0x{running_edc:08X}"
                    )
            return written

        count = num + 1
        if sec_type == 0:
            rem = count
            while rem > 0:
                take = min(rem, 65536)
                chunk = _read_exact(src_fh, take, "literal bytes")
                rem -= take
                if _emit(chunk):
                    return written
        elif sec_type == 1:
            for _ in range(count):
                sector[0x00C:0x00F] = _read_exact(src_fh, 3, "Mode 1 MSF address")
                sector[0x00F] = 0x01
                sector[0x010:0x810] = _read_exact(src_fh, 2048, "Mode 1 user data")
                _ecm_eccedc_generate(sector, 1)
                if _emit(sector):
                    return written
        elif sec_type == 2:
            for _ in range(count):
                sector[0x014:0x818] = _read_exact(src_fh, 2052, "Mode 2 Form 1 sector")
                _ecm_eccedc_generate(sector, 2)
                if _emit(memoryview(sector)[0x010:0x930]):
                    return written
        else:  # sec_type == 3
            for _ in range(count):
                sector[0x014:0x92C] = _read_exact(src_fh, 2328, "Mode 2 Form 2 sector")
                _ecm_eccedc_generate(sector, 3)
                if _emit(memoryview(sector)[0x010:0x930]):
                    return written


def _open_zstd_reader(archive_path: Path):
    """Return a binary context-manager reader for `.zst` via Python 3.14 `compression.zstd` or `zstandard`."""
    try:
        from compression import zstd as _stdlib_zstd  # type: ignore[import-not-found]

        return _stdlib_zstd.open(archive_path, "rb")
    except ImportError:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]

        fh = archive_path.open("rb")
        dctx = zstandard.ZstdDecompressor()
        reader = dctx.stream_reader(fh, closefd=True)
        return reader
    except ImportError:
        return None


def _decompress_single_stream(
    archive_path: Path,
    out_path: Path,
    seven_zip_bin: Path | None,
    *,
    limit_bytes: int | None = None,
) -> int:
    """Decompress a single-stream `.ecm`, `.gz`, `.xz`, `.bz2`, or `.zst` file into `out_path`."""
    ext = archive_path.suffix.lower()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if ext == ".ecm":
        with archive_path.open("rb") as src_fh, out_path.open("wb") as dst_fh:
            return unecm_stream(src_fh, dst_fh, max_output_bytes=limit_bytes)

    def _copy_stream(src_fh: BinaryIO) -> int:
        written = 0
        with out_path.open("wb") as dst_fh:
            while True:
                want = 262144 if limit_bytes is None else min(262144, limit_bytes - written)
                if want <= 0:
                    break
                chunk = src_fh.read(want)
                if not chunk:
                    break
                dst_fh.write(chunk)
                written += len(chunk)
        return written

    try:
        if ext == ".gz":
            with gzip.open(archive_path, "rb") as src_fh:
                return _copy_stream(src_fh)
        if ext == ".xz":
            with lzma.open(archive_path, "rb") as src_fh:
                return _copy_stream(src_fh)
        if ext == ".bz2":
            with bz2.open(archive_path, "rb") as src_fh:
                return _copy_stream(src_fh)
        if ext == ".zst":
            zst_reader = _open_zstd_reader(archive_path)
            if zst_reader is not None:
                with zst_reader as src_fh:
                    return _copy_stream(src_fh)
            if seven_zip_bin is not None:
                if limit_bytes is not None:
                    cmd = [str(seven_zip_bin), "e", "-so", "-y", str(archive_path)]
                    stream_stdout_slice(cmd, out_path, limit_bytes)
                    return out_path.stat().st_size if out_path.is_file() else 0
                cmd = [str(seven_zip_bin), "e", "-y", f"-o{out_path.parent}", str(archive_path)]
                proc = run_capture(cmd, timeout=None)
                if proc.returncode != 0:
                    detail = ((proc.stderr or proc.stdout) if isinstance(proc.stderr, str) else "").strip()
                    raise ArchiveError(f"`7z e` failed on `{archive_path.name}`: {detail}")
                return out_path.stat().st_size if out_path.is_file() else 0
            raise ArchiveError(
                f"Cannot decompress `{archive_path.name}`: requires Python 3.14 `compression.zstd`, `zstandard`, or `7z`."
            )
    except ArchiveError:
        raise
    except Exception as exc:
        raise ArchiveError(f"Failed decompressing `{archive_path.name}`: {exc}") from exc

    raise ArchiveError(f"Unsupported single-stream format: {ext}")


def _normalize_internal_path(raw_path: str) -> str:
    return raw_path.replace("\\", "/").lstrip("/")


def _list_zip_stdlib(archive_path: Path) -> tuple[ArchiveEntry, ...]:
    """Fast zero-subprocess central directory inspection for `.zip` archives."""
    entries: list[ArchiveEntry] = []
    with zipfile.ZipFile(archive_path, "r") as zf:
        for info in zf.infolist():
            norm = _normalize_internal_path(info.filename).rstrip("/")
            if not norm:
                continue
            entries.append(
                ArchiveEntry(
                    path=norm,
                    size=int(info.file_size),
                    is_dir=info.is_dir(),
                    crc32=None if info.is_dir() else (int(info.CRC) & 0xFFFFFFFF),
                )
            )
    return tuple(entries)


def _parse_7z_slt_output(stdout: str) -> tuple[ArchiveEntry, ...]:
    """Parse `7z l -slt` technical block output into `ArchiveEntry` items."""
    entries: list[ArchiveEntry] = []
    in_entries_section = False
    current: dict[str, str] = {}

    def _flush_block(block: dict[str, str]) -> None:
        raw_path = block.get("Path", "").strip()
        if not raw_path:
            return
        norm = _normalize_internal_path(raw_path).rstrip("/")
        if not norm:
            return
        folder_flag = block.get("Folder", "").strip()
        attrs = block.get("Attributes", "").strip()
        is_dir = folder_flag == "+" or attrs.upper().startswith("D")
        size_str = block.get("Size", "0").strip()
        try:
            size = int(size_str) if size_str else 0
        except ValueError:
            size = 0
        crc_str = block.get("CRC", "").strip()
        crc32: int | None = None
        if crc_str and not is_dir:
            try:
                crc32 = int(crc_str, 16) & 0xFFFFFFFF
            except ValueError:
                crc32 = None
        entries.append(ArchiveEntry(path=norm, size=size, is_dir=is_dir, crc32=crc32))

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("----------"):
            in_entries_section = True
            current = {}
            continue
        if not in_entries_section:
            continue
        if not line:
            if current:
                _flush_block(current)
                current = {}
            continue
        if " = " in raw_line:
            key, val = raw_line.split(" = ", 1)
            current[key.strip()] = val.strip()

    if current:
        _flush_block(current)

    return tuple(entries)


def _raise_7z_error(
    subcommand: str,
    archive_path: Path,
    seven_zip_bin: Path,
    returncode: int,
    detail: str,
) -> None:
    """Raise an informative `ArchiveError` when `7z` exits non-zero (detecting missing RAR codecs)."""
    if archive_path.suffix.lower() == ".rar" and "Cannot open the file as archive" in detail:
        if not check_seven_zip_supports_rar(seven_zip_bin):
            raise ArchiveError(
                f"`7z {subcommand}` failed on `{archive_path.name}` (exit {returncode}): {detail}\n"
                f"Root cause: `{seven_zip_bin}` lacks RAR decompression support.\n"
                "On Linux distributions like Fedora and Debian, the distribution `7zip` package is compiled "
                "without proprietary RAR codecs due to non-free licensing restrictions.\n"
                "Fix: Download official standalone `7zz` from https://www.7-zip.org/download.html "
                "and place it in `tools/7z/7zz` (or on your PATH) to enable .rar extraction."
            )
    raise ArchiveError(
        f"`7z {subcommand}` failed on `{archive_path.name}` (exit {returncode}): {detail}"
    )


def _list_via_7z(archive_path: Path, seven_zip_bin: Path | None) -> tuple[ArchiveEntry, ...]:
    """List archive metadata via `7z l -slt -sccUTF-8` without extracting."""
    if seven_zip_bin is None:
        raise ArchiveError(
            f"Cannot inspect `{archive_path.name}`: `7z` binary not found. "
            "Install 7-Zip / p7zip or configure `[binaries]` in config.toml."
        )

    cmd = [str(seven_zip_bin), "l", "-slt", "-sccUTF-8", str(archive_path)]
    try:
        proc = run_capture(cmd, timeout=120.0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ArchiveError(f"Failed invoking 7z on `{archive_path.name}`: {exc}") from exc

    stdout = proc.stdout if isinstance(proc.stdout, str) else ""
    stderr = proc.stderr if isinstance(proc.stderr, str) else ""
    if proc.returncode != 0:
        detail = (stderr or stdout).strip()
        _raise_7z_error("l", archive_path, seven_zip_bin, proc.returncode, detail)

    return _parse_7z_slt_output(stdout)


@functools.lru_cache(maxsize=1024)
def _list_archive_entries_cached(
    resolved_path: Path,
    mtime_ns: int,
    size: int,
    seven_zip_bin: Path | None,
) -> tuple[ArchiveEntry, ...]:
    """Bounded cache (`maxsize=1024`) for archive listing keyed on `(path, mtime_ns, size, seven_zip_bin)`."""
    _ = (mtime_ns, size)
    ext = resolved_path.suffix.lower()
    if ext == ".zip":
        try:
            return _list_zip_stdlib(resolved_path)
        except (zipfile.BadZipFile, NotImplementedError, OSError):
            if seven_zip_bin is not None:
                return _list_via_7z(resolved_path, seven_zip_bin)
            raise ArchiveError(f"Corrupt or unsupported `.zip` archive: {resolved_path.name}")

    if ext in (".7z", ".rar") or _SPLIT_NUM_ARCHIVE_RE.match(resolved_path.name):
        return _list_via_7z(resolved_path, seven_zip_bin)

    if ext == ".ecm":
        try:
            with resolved_path.open("rb") as fh:
                magic = fh.read(4)
        except OSError as exc:
            raise ArchiveError(f"Failed reading `{resolved_path.name}`: {exc}") from exc
        if magic != b"ECM\x00":
            raise ArchiveError(f"Invalid ECM archive `{resolved_path.name}` (missing `ECM\\0` magic)")
        return (ArchiveEntry(path=_single_stream_inner_name(resolved_path), size=max(size, 1), is_dir=False),)

    if ext in (".gz", ".xz", ".bz2", ".zst"):
        est_size = max(size, 1)
        if ext == ".gz" and size >= 18:
            try:
                with resolved_path.open("rb") as fh:
                    fh.seek(-4, os.SEEK_END)
                    isize = int.from_bytes(fh.read(4), "little")
                    if isize > est_size:
                        est_size = isize
            except OSError:
                pass
        return (ArchiveEntry(path=_single_stream_inner_name(resolved_path), size=est_size, is_dir=False),)

    raise ArchiveError(f"Unsupported archive format: {resolved_path.suffix}")


def list_archive_entries(
    archive_path: Path,
    seven_zip_bin: Path | None,
) -> tuple[ArchiveEntry, ...]:
    """Peek inside `.zip`, `.7z`, or `.rar` and return its internal file entries."""
    try:
        st = archive_path.stat()
    except OSError as exc:
        raise ArchiveError(f"Archive does not exist: {archive_path}") from exc
    if not archive_path.is_file():
        raise ArchiveError(f"Archive does not exist: {archive_path}")

    return _list_archive_entries_cached(
        archive_path.resolve(),
        st.st_mtime_ns,
        st.st_size,
        seven_zip_bin,
    )


def inspect_archive(archive_path: Path, config: PipelineConfig) -> ArchiveInspection:
    """
    Step 1 & 2 of `archive_handler`:
      1. Peek at internal file list in memory without extracting to disk.
      2. Run the Arcade CRC32 DB & 5-way FBNeo classifier (`cps1/2/3`, `neogeo`, `fbneo`).
    """
    entries = list_archive_entries(archive_path, config.binaries.seven_zip)
    total_bytes = sum(e.size for e in entries if not e.is_dir)

    if archive_path.suffix.lower() in SINGLE_STREAM_ARCHIVE_EXTENSIONS:
        is_arcade, arcade_sys, canonical_name, method, reason = (
            False,
            None,
            None,
            None,
            "Single-stream compressed image",
        )
    else:
        is_arcade, arcade_sys, canonical_name, method, reason = classify_arcade_archive(
            strip_archive_suffixes(archive_path.name),
            entries,
        )

    return ArchiveInspection(
        archive_path=archive_path,
        entries=entries,
        total_uncompressed_bytes=total_bytes,
        is_arcade=is_arcade,
        arcade_system_id=arcade_sys,
        detection_method=method,
        reason=reason,
        canonical_arcade_name=canonical_name,
    )


_WIN_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_WIN_ILLEGAL_PART_CHARS_RE = re.compile(r'[<>:"|?*]')


def _safe_host_rel_parts(posix_parts: tuple[str, ...], platform_key: str) -> tuple[str, ...]:
    """Sanitize path components for local host extraction (e.g. `:` in game titles on Windows)."""
    if platform_key != "windows":
        return posix_parts
    return tuple(_WIN_ILLEGAL_PART_CHARS_RE.sub("_", part).rstrip(" .") or "_" for part in posix_parts)


def validate_safe_entries(entries: tuple[ArchiveEntry, ...], dest_dir: Path) -> None:
    """Guard against Zip-Slip / path traversal attacks (`../../`, drive prefixes) before extraction."""
    resolved_root = dest_dir.resolve()
    for entry in entries:
        posix_parts = PurePosixPath(entry.path).parts
        if (
            not posix_parts
            or ".." in posix_parts
            or entry.path.startswith(("/", "\\"))
            or _WIN_DRIVE_PREFIX_RE.match(posix_parts[0])
        ):
            raise ArchiveError(f"Unsafe path traversal entry inside archive: {entry.path!r}")
        sanitized_parts = _safe_host_rel_parts(posix_parts, "windows" if os.name == "nt" else "linux")
        candidate = (resolved_root / Path(*sanitized_parts)).resolve()
        if not candidate.is_relative_to(resolved_root):
            raise ArchiveError(f"Archive entry escapes staging directory: {entry.path!r}")


def check_staging_space(required_uncompressed_bytes: int, config: PipelineConfig) -> None:
    """Verify `.staging` has enough free disk space for both extraction and conversion."""
    config.paths.staging_dir.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(config.paths.staging_dir)
    min_floor_bytes = int(config.general.min_free_staging_gb * (1024**3))
    # 2x accounts for simultaneous extracted raw ISO + compressed CHD/RVZ output
    estimated_peak_bytes = int(required_uncompressed_bytes * 2.0)
    required_bytes = max(min_floor_bytes, estimated_peak_bytes)

    if usage.free < required_bytes:
        free_gib = usage.free / (1024**3)
        req_gib = required_bytes / (1024**3)
        raise InsufficientStagingSpaceError(
            f"Insufficient free space in staging ({config.paths.staging_dir}): "
            f"{free_gib:.2f} GiB available, {req_gib:.2f} GiB required."
        )


def extract_archive_to_staging(
    inspection: ArchiveInspection,
    config: PipelineConfig,
    job_id: str | None = None,
    *,
    target_dir: Path | None = None,
) -> Path:
    """
    Step 3 of `archive_handler`:
    Extract a non-arcade archive into `.staging/<job_uuid>/` (or `target_dir` if provided)
    and return the extraction directory.
    """
    if inspection.is_arcade:
        raise ArchiveError(
            f"Refusing to extract Arcade archive `{inspection.archive_path.name}` "
            f"(detected as `{inspection.arcade_system_id}`). Pass raw archive directly to router."
        )

    active_job_id = job_id or uuid.uuid4().hex[:12]
    job_dir = target_dir if target_dir is not None else (config.paths.staging_dir / active_job_id)

    validate_safe_entries(inspection.entries, job_dir)
    check_staging_space(inspection.total_uncompressed_bytes, config)

    job_dir.mkdir(parents=True, exist_ok=True)

    seven_zip = config.binaries.seven_zip
    ext = inspection.archive_path.suffix.lower()

    try:
        if ext in SINGLE_STREAM_ARCHIVE_EXTENSIONS:
            inner_name = _single_stream_inner_name(inspection.archive_path)
            safe_parts = _safe_host_rel_parts(PurePosixPath(inner_name).parts, config.platform_key)
            target_path = job_dir / Path(*safe_parts)
            _decompress_single_stream(inspection.archive_path, target_path, seven_zip, limit_bytes=None)
        elif seven_zip is not None:
            cmd = [
                str(seven_zip),
                "x",
                "-y",
                "-sccUTF-8",
                f"-o{job_dir}",
                str(inspection.archive_path),
            ]
            proc = run_capture(cmd, timeout=None)
            stdout = proc.stdout if isinstance(proc.stdout, str) else ""
            stderr = proc.stderr if isinstance(proc.stderr, str) else ""
            if proc.returncode != 0:
                detail = (stderr or stdout).strip()
                _raise_7z_error("x", inspection.archive_path, seven_zip, proc.returncode, detail)
        elif ext == ".zip":
            with zipfile.ZipFile(inspection.archive_path, "r") as zf:
                for info in zf.infolist():
                    norm = _normalize_internal_path(info.filename).rstrip("/")
                    if not norm:
                        continue
                    safe_parts = _safe_host_rel_parts(
                        PurePosixPath(norm).parts, config.platform_key
                    )
                    target_path = job_dir / Path(*safe_parts)
                    if info.is_dir():
                        target_path.mkdir(parents=True, exist_ok=True)
                    else:
                        target_path.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src_f, target_path.open("wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
        else:
            raise ArchiveError(
                f"`7z` binary is required to extract `{inspection.archive_path.name}`."
            )
    except Exception:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise

    return job_dir


def repack_arcade_rar_to_zip(
    rar_path: Path,
    output_zip: Path,
    config: PipelineConfig,
    work_dir: Path,
) -> Path:
    """
    Extract an Arcade `.rar` romset safely into an isolated subfolder under `work_dir`
    and repackage its untouched ROM chip files into a bootable `.zip` at `output_zip`.

    FBNeo and MAME cannot load `.rar` archives natively, so repacking `.rar` -> `.zip`
    preserves every chip byte-for-byte while making the archive directly playable.
    """
    seven_zip = config.binaries.seven_zip
    if seven_zip is None:
        raise ArchiveError(
            f"`7z` binary is required to repack Arcade `.rar` archive `{rar_path.name}` into `.zip`."
        )

    entries = list_archive_entries(rar_path, seven_zip)
    total_bytes = sum(e.size for e in entries if not e.is_dir)
    extract_dir = work_dir / f"_arcade_repack_{uuid.uuid4().hex[:8]}"

    validate_safe_entries(entries, extract_dir)
    check_staging_space(total_bytes, config)

    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        cmd = [
            str(seven_zip),
            "x",
            "-y",
            "-sccUTF-8",
            f"-o{extract_dir}",
            str(rar_path),
        ]
        proc = run_capture(cmd, timeout=None)
        stdout = proc.stdout if isinstance(proc.stdout, str) else ""
        stderr = proc.stderr if isinstance(proc.stderr, str) else ""
        if proc.returncode != 0:
            detail = (stderr or stdout).strip()
            _raise_7z_error("x", rar_path, seven_zip, proc.returncode, detail)

        extracted_files = sorted(
            (p for p in extract_dir.rglob("*") if p.is_file()),
            key=lambda p: p.relative_to(extract_dir).as_posix().lower(),
        )
        if not extracted_files:
            raise ArchiveError(f"Arcade `.rar` archive `{rar_path.name}` extracted zero files.")

        # If all files sit inside a single top-level wrapper folder (e.g. `Metal Slug/201-p1.p1`),
        # flatten that wrapper so FBNeo/MAME sees chip files at the root of `<shortname>.zip`.
        rel_paths = [p.relative_to(extract_dir) for p in extracted_files]
        top_dirs = {rp.parts[0] for rp in rel_paths if len(rp.parts) > 1}
        has_root_files = any(len(rp.parts) == 1 for rp in rel_paths)
        strip_wrapper = (not has_root_files) and len(top_dirs) == 1

        output_zip.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for src_file, rp in zip(extracted_files, rel_paths):
                arc_rel = Path(*rp.parts[1:]) if strip_wrapper else rp
                zf.write(src_file, arcname=arc_rel.as_posix())
    except Exception:
        output_zip.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)

    return output_zip


def _parse_descriptor_track_roles(
    descriptor_paths: list[Path],
) -> tuple[set[str], set[str], set[int], set[int]]:
    """
    Inspect extracted `.cue`/`.gdi` descriptors to classify referenced track files into
    `(data_names_lower, audio_names_lower, data_track_nums, audio_track_nums)`.

    Any file containing at least one non-AUDIO track (`MODE1/*`, `MODE2/*`, or `.gdi` `type == 4`)
    is guaranteed to be classified as data so multi-track PCE-CD Track 02 and Dreamcast Track 03
    always receive a full header preview stream instead of a 0-byte placeholder.
    """
    data_names: set[str] = set()
    audio_names: set[str] = set()
    data_nums: set[int] = set()
    audio_nums: set[int] = set()

    for desc in descriptor_paths:
        ext = desc.suffix.lower()
        try:
            lines = desc.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue

        if ext == ".cue":
            current_file: str | None = None
            file_modes: dict[str, list[tuple[int, bool]]] = {}
            for line in lines:
                fm = _CUE_PREVIEW_FILE_RE.match(line)
                if fm:
                    raw = fm.group(1) or fm.group(2) or fm.group(3)
                    if raw:
                        current_file = raw.replace("\\", "/").rsplit("/", 1)[-1].lower()
                        file_modes.setdefault(current_file, [])
                    continue
                if current_file is None:
                    continue
                tm = _CUE_PREVIEW_TRACK_RE.match(line)
                if tm:
                    tnum = int(tm.group(1))
                    is_audio = tm.group(2).upper().startswith("AUDIO")
                    file_modes[current_file].append((tnum, is_audio))
            for fname_low, track_list in file_modes.items():
                if not track_list:
                    data_names.add(fname_low)
                    continue
                has_data = any(not is_aud for _, is_aud in track_list)
                if has_data:
                    data_names.add(fname_low)
                else:
                    audio_names.add(fname_low)
                for tnum, is_aud in track_list:
                    if is_aud:
                        audio_nums.add(tnum)
                    else:
                        data_nums.add(tnum)
        elif ext == ".gdi":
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
                    tnum = int(parts[0])
                except ValueError:
                    continue
                track_type = parts[2].strip()
                fname_low = parts[4].replace("\\", "/").rsplit("/", 1)[-1].lower()
                if track_type == "4":
                    data_names.add(fname_low)
                    data_nums.add(tnum)
                elif track_type == "0":
                    audio_names.add(fname_low)
                    audio_nums.add(tnum)

    # Data always wins if a filename or track number appears in both sets
    audio_names -= data_names
    audio_nums -= data_nums
    return data_names, audio_names, data_nums, audio_nums


def _should_touch_only_in_preview(
    entry: ArchiveEntry,
    is_wiiu_tree: bool,
    has_multitrack_cd_track01: bool,
    is_vita_tree: bool = False,
    *,
    confirmed_data_names: set[str] | None = None,
    confirmed_audio_names: set[str] | None = None,
    confirmed_data_nums: set[int] | None = None,
    confirmed_audio_nums: set[int] | None = None,
) -> bool:
    """
    Return True if `entry` only needs a 0-byte placeholder in header-preview staging:
      - In Wii U Loadiine/NUS trees, only `meta.xml` and `title.tmd` are parsed.
      - In PS Vita NoNpDrm/MaiDump trees, only `sce_sys/param.sfo` is parsed.
      - In multi-track CD/GD-ROM sets, only tracks confirmed as `AUDIO` by the extracted
        `.cue`/`.gdi` descriptor are touched as 0-byte placeholders; all data tracks
        (including PCE-CD Track 02 and Dreamcast Track 03) receive a real preview stream.
    """
    entry_name_lower = PurePosixPath(entry.path).name.lower()
    if is_wiiu_tree and entry_name_lower not in ("meta.xml", "title.tmd"):
        return True
    if is_vita_tree and entry_name_lower != "param.sfo":
        return True

    has_descriptor_roles = bool(
        confirmed_data_names or confirmed_audio_names or confirmed_data_nums or confirmed_audio_nums
    )
    if has_descriptor_roles and entry.suffix in _SECONDARY_TRACK_EXTS:
        fname_low = entry.filename.lower()
        if confirmed_data_names and fname_low in confirmed_data_names:
            return False
        if confirmed_audio_names and fname_low in confirmed_audio_names:
            return True
        # Fallback for desynced watermark track names using track number from descriptor
        m = _TRACK_NUM_RE.search(entry.filename)
        if m:
            tnum = int(m.group(1))
            if confirmed_data_nums and tnum in confirmed_data_nums:
                return False
            if confirmed_audio_nums and tnum in confirmed_audio_nums:
                return True
        return False

    if not has_descriptor_roles and has_multitrack_cd_track01 and entry.suffix in _SECONDARY_TRACK_EXTS:
        m = _TRACK_NUM_RE.search(entry.filename)
        if m and int(m.group(1)) >= 2:
            return True
    return False


def extract_header_preview_to_staging(
    inspection: ArchiveInspection,
    config: PipelineConfig,
    preview_limit_bytes: int = 16 * 1024 * 1024,
    target_dir: Path | None = None,
) -> tuple[Path, dict[Path, int]]:
    """
    Create a fast, lightweight header preview in `.staging/_inspect_<uuid>/` (or `target_dir`):
      - Small `.cue`/`.gdi` descriptor files (`<= 256 KiB`) are extracted first and inspected
        to identify every data track (`MODE1`/`MODE2` or `.gdi` `type == 4`) vs `AUDIO` track.
      - Multi-GB disc/ROM images and every CD/GD-ROM data track stream ONLY the first
        `preview_limit_bytes` (default 16 MiB), preserving true uncompressed sizes in `logical_sizes`.
      - Confirmed CD `AUDIO` tracks and non-metadata Wii U/Vita tree files are created as
        0-byte placeholders so `7z` is never spawned 50+ times on Redbook CD-DA archives.
    """
    validate_safe_entries(inspection.entries, config.paths.staging_dir)
    preview_dir = (
        target_dir
        if target_dir is not None
        else (config.paths.staging_dir / f"_inspect_{uuid.uuid4().hex[:10]}")
    )
    preview_dir.mkdir(parents=True, exist_ok=True)
    logical_sizes: dict[Path, int] = {}

    ext = inspection.archive_path.suffix.lower()
    seven_zip = config.binaries.seven_zip
    file_entries = inspection.file_entries

    is_wiiu_tree = any(
        PurePosixPath(e.path).name.lower() in ("meta.xml", "title.tmd")
        or PurePosixPath(e.path).suffix.lower() == ".rpx"
        for e in file_entries
    )
    is_vita_tree = any(
        PurePosixPath(e.path).name.lower() == "param.sfo"
        and len(PurePosixPath(e.path).parts) >= 2
        and PurePosixPath(e.path).parts[-2].lower() in ("sce_sys", "ps3_game")
        for e in file_entries
    )
    has_cd_descriptor = any(e.suffix in (".cue", ".gdi") for e in file_entries)
    has_track01 = any(
        e.suffix in _SECONDARY_TRACK_EXTS
        and (m := _TRACK_NUM_RE.search(e.filename)) is not None
        and int(m.group(1)) == 1
        for e in file_entries
    )
    has_multitrack_cd_track01 = has_cd_descriptor and has_track01

    descriptor_entries = [
        e for e in file_entries
        if e.suffix in (".cue", ".gdi") and e.size <= _PREVIEW_DESCRIPTOR_MAX_BYTES
    ]
    descriptor_entry_paths = {e.path for e in descriptor_entries}
    remaining_entries = [e for e in file_entries if e.path not in descriptor_entry_paths]

    def _dest_for(entry: ArchiveEntry) -> Path:
        out_path = preview_dir / Path(
            *_safe_host_rel_parts(PurePosixPath(entry.path).parts, config.platform_key)
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        return out_path

    try:
        if ext in SINGLE_STREAM_ARCHIVE_EXTENSIONS:
            entry = file_entries[0] if file_entries else ArchiveEntry(
                path=_single_stream_inner_name(inspection.archive_path),
                size=max(inspection.total_uncompressed_bytes, 1),
                is_dir=False,
            )
            out_path = _dest_for(entry)
            written = _decompress_single_stream(
                inspection.archive_path,
                out_path,
                seven_zip,
                limit_bytes=preview_limit_bytes,
            )
            logical_sizes[out_path.resolve()] = max(entry.size, written)
            return preview_dir, logical_sizes

        if ext == ".zip":
            try:
                with zipfile.ZipFile(inspection.archive_path, "r") as zf:
                    extracted_descs: list[Path] = []
                    for entry in descriptor_entries:
                        out_path = _dest_for(entry)
                        with zf.open(entry.path, "r") as src, out_path.open("wb") as dst:
                            dst.write(src.read(_PREVIEW_DESCRIPTOR_MAX_BYTES))
                        logical_sizes[out_path.resolve()] = entry.size
                        extracted_descs.append(out_path)

                    data_names, audio_names, data_nums, audio_nums = _parse_descriptor_track_roles(
                        extracted_descs
                    )

                    for entry in remaining_entries:
                        out_path = _dest_for(entry)
                        if _should_touch_only_in_preview(
                            entry,
                            is_wiiu_tree,
                            has_multitrack_cd_track01,
                            is_vita_tree,
                            confirmed_data_names=data_names,
                            confirmed_audio_names=audio_names,
                            confirmed_data_nums=data_nums,
                            confirmed_audio_nums=audio_nums,
                        ):
                            out_path.touch()
                            logical_sizes[out_path.resolve()] = entry.size
                            continue
                        with zf.open(entry.path, "r") as src, out_path.open("wb") as dst:
                            remaining = preview_limit_bytes
                            while remaining > 0:
                                chunk = src.read(min(262144, remaining))
                                if not chunk:
                                    break
                                dst.write(chunk)
                                remaining -= len(chunk)
                        logical_sizes[out_path.resolve()] = entry.size
                return preview_dir, logical_sizes
            except (zipfile.BadZipFile, NotImplementedError):
                pass  # Fall through to 7z stream below

        if seven_zip is None:
            raise ArchiveError(
                f"`7z` is required to stream headers from `{inspection.archive_path.name}`."
            )

        def _stream_7z_entry(entry: ArchiveEntry, out_path: Path, limit_bytes: int) -> None:
            internal_arg = entry.path.replace("/", "\\") if config.platform_key == "windows" else entry.path
            cmd = [
                str(seven_zip),
                "e",
                "-so",
                "-spd",
                "-y",
                "-sccUTF-8",
                str(inspection.archive_path),
                internal_arg,
            ]
            stream_stdout_slice(cmd, out_path, limit_bytes)

        extracted_descs = []
        for entry in descriptor_entries:
            out_path = _dest_for(entry)
            _stream_7z_entry(entry, out_path, _PREVIEW_DESCRIPTOR_MAX_BYTES)
            logical_sizes[out_path.resolve()] = entry.size
            extracted_descs.append(out_path)

        data_names, audio_names, data_nums, audio_nums = _parse_descriptor_track_roles(extracted_descs)

        for entry in remaining_entries:
            out_path = _dest_for(entry)
            if _should_touch_only_in_preview(
                entry,
                is_wiiu_tree,
                has_multitrack_cd_track01,
                is_vita_tree,
                confirmed_data_names=data_names,
                confirmed_audio_names=audio_names,
                confirmed_data_nums=data_nums,
                confirmed_audio_nums=audio_nums,
            ):
                out_path.touch()
                logical_sizes[out_path.resolve()] = entry.size
                continue
            _stream_7z_entry(entry, out_path, preview_limit_bytes)
            logical_sizes[out_path.resolve()] = entry.size

        return preview_dir, logical_sizes
    except Exception:
        shutil.rmtree(preview_dir, ignore_errors=True)
        raise
