"""
Non-destructive ROM Patching Engine for Völundr.

Supports:
  - Pure-Python (zero external binaries): IPS, IPS32, BPS (Beat), UPS, PPF (v1/v2/v3)
  - External `xdelta3` via `src/runner.py`: xdelta / xdelta3 / VCDIFF
  - Direct selection of archived ROMs/patches (`.zip`/`.7z`/`.rar`) and compressed
    library disc images (`.chd` via `chdman`, `.rvz` via `DolphinTool`)
  - Seamless routing through Völundr's `ingest_target(..., keep_source=True)` pipeline
    or atomic saving to a user-chosen output folder (original ROM & patch untouched).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from typing import Callable
import zlib

from src.archive_handler import (
    extract_archive_to_staging,
    inspect_archive,
    is_archive,
)
from src.constants import (
    is_ignored_metadata_file,
    IGNORED_SIDECAR_EXTENSIONS,
    PATCH_EXTENSIONS,
    is_ignored_sidecar_file,
)
from src.converter import sanitize_rom_stem
from src.identifier import parse_cue_sheet, parse_cue_tracks, parse_gdi_sheet
from src.models import PipelineConfig, RoutingOutcome
from src.router import StagingJobDir, ingest_target
from src.runner import SubprocessExecutionError, run_capture, run_streaming

_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB streaming chunks
_VCDIFF_MAGIC = b"\xd6\xc3\xc4\x00"
_PATCHED_TAG_RE = re.compile(r"\s*\(patched\)\s*$", re.IGNORECASE)


class PatchFormat(str, Enum):
    IPS = "IPS"
    IPS32 = "IPS32"
    BPS = "BPS"
    UPS = "UPS"
    PPF = "PPF"
    XDELTA = "xdelta3"


class PatchError(RuntimeError):
    """Raised when a patch file is invalid, unsupported, or fails to apply."""


class PatchChecksumError(PatchError):
    """Raised when source/target/patch CRC32 verification fails."""


@dataclass(frozen=True, slots=True)
class PatchInspection:
    """Read-only metadata extracted from a patch file header."""

    format: PatchFormat
    source_size: int | None = None
    target_size: int | None = None
    source_crc32: int | None = None
    target_crc32: int | None = None
    patch_crc32: int | None = None
    description: str = ""
    requires_xdelta3: bool = False


@dataclass(frozen=True, slots=True)
class PatchResult:
    """Outcome summary of an applied ROM patch (and optional Forge-to-Library routing)."""

    output_paths: tuple[Path, ...]
    patch_format: PatchFormat
    source_crc32: int | None = None
    target_crc32: int | None = None
    routing_outcome: RoutingOutcome | None = None
    summary: str = ""


# ------------------------------------------------------------------------------
# Streaming CRC32 & Patch Naming Helpers
# ------------------------------------------------------------------------------
def compute_file_crc32(file_path: Path, *, skip_bytes: int = 0) -> int:
    """Compute unsigned 32-bit CRC32 of `file_path` in 4 MiB chunks."""
    crc = 0
    with file_path.open("rb") as fh:
        if skip_bytes > 0:
            fh.seek(skip_bytes)
        while True:
            chunk = fh.read(_CHUNK_SIZE)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def suggest_patched_output_name(
    rom_path: Path,
    patch_path: Path | None = None,
    inner_patch_entry: str | None = None,
    *,
    append_patched_tag: bool = False,
) -> str:
    """
    Derive the default output stem from the Base ROM filename, optionally appending
    ` (Patched)` (default `False`, idempotent if already present).
    """
    del patch_path, inner_patch_entry
    rom_stem = sanitize_rom_stem(rom_path.stem) or "Patched ROM"
    if not append_patched_tag:
        return rom_stem
    if _PATCHED_TAG_RE.search(rom_stem):
        return rom_stem
    return f"{rom_stem} (Patched)"


# ------------------------------------------------------------------------------
# Patch Inspection & Archive Entry Discovery
# ------------------------------------------------------------------------------
def _read_vlq(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    """Decode Beat/UPS variable-length integer starting at `pos`."""
    data = 0
    shift = 1
    end = len(buf)
    while pos < end:
        x = buf[pos]
        pos += 1
        data += (x & 0x7F) * shift
        if x & 0x80:
            return data, pos
        shift <<= 7
        data += shift
    raise PatchError("Unexpected EOF while decoding variable-length integer in patch.")


def inspect_patch_file(patch_path: Path) -> PatchInspection:
    """Sniff binary magic headers of `patch_path` and extract format, sizes, and CRC32s."""
    if not patch_path.is_file():
        raise PatchError(f"Patch file does not exist: {patch_path}")

    file_size = patch_path.stat().st_size
    if file_size < 5:
        raise PatchError(f"Patch file is too small ({file_size} bytes): {patch_path.name}")

    with patch_path.open("rb") as fh:
        head = fh.read(min(file_size, 4096))
        tail = b""
        if file_size >= 12:
            fh.seek(file_size - 12)
            tail = fh.read(12)

    # 1. BPS1
    if head[:4] == b"BPS1":
        if file_size < 19:
            raise PatchError(f"Truncated BPS patch: {patch_path.name}")
        src_sz, pos = _read_vlq(head, 4)
        tgt_sz, pos = _read_vlq(head, pos)
        meta_sz, pos = _read_vlq(head, pos)
        desc = ""
        if meta_sz > 0 and pos + meta_sz <= len(head):
            desc = head[pos : pos + meta_sz].decode("utf-8", errors="replace").strip()
        src_crc = int.from_bytes(tail[0:4], "little")
        tgt_crc = int.from_bytes(tail[4:8], "little")
        patch_crc = int.from_bytes(tail[8:12], "little")
        return PatchInspection(
            format=PatchFormat.BPS,
            source_size=src_sz,
            target_size=tgt_sz,
            source_crc32=src_crc,
            target_crc32=tgt_crc,
            patch_crc32=patch_crc,
            description=desc,
        )

    # 2. UPS1
    if head[:4] == b"UPS1":
        if file_size < 18:
            raise PatchError(f"Truncated UPS patch: {patch_path.name}")
        src_sz, pos = _read_vlq(head, 4)
        tgt_sz, _ = _read_vlq(head, pos)
        src_crc = int.from_bytes(tail[0:4], "little")
        tgt_crc = int.from_bytes(tail[4:8], "little")
        patch_crc = int.from_bytes(tail[8:12], "little")
        return PatchInspection(
            format=PatchFormat.UPS,
            source_size=src_sz,
            target_size=tgt_sz,
            source_crc32=src_crc,
            target_crc32=tgt_crc,
            patch_crc32=patch_crc,
        )

    # 3. IPS / IPS32
    if head[:5] == b"PATCH":
        return PatchInspection(format=PatchFormat.IPS)
    if head[:5] == b"IPS32":
        return PatchInspection(format=PatchFormat.IPS32)

    # 4. PPF v1.0 / v2.0 / v3.0
    if head[:5] in (b"PPF10", b"PPF20", b"PPF30"):
        ver = head[3:5].decode("ascii", errors="replace")
        desc = head[6:56].decode("latin-1", errors="replace").strip("\x00 ") if len(head) >= 56 else ""
        src_sz = int.from_bytes(head[56:60], "little") if head[:5] == b"PPF20" and len(head) >= 60 else None
        return PatchInspection(
            format=PatchFormat.PPF,
            source_size=src_sz,
            description=f"PPF v{ver[0]}.{ver[1]}" + (f" — {desc}" if desc else ""),
        )

    # 5. VCDIFF / xdelta3
    if head[:4] == _VCDIFF_MAGIC or patch_path.suffix.lower() in (".xdelta", ".xdelta3", ".vcdiff"):
        return PatchInspection(
            format=PatchFormat.XDELTA,
            requires_xdelta3=True,
        )

    raise PatchError(
        f"Unrecognized patch format for `{patch_path.name}`. "
        "Supported formats: .ips, .bps, .ups, .ppf, .xdelta / .xdelta3 / .vcdiff."
    )


def list_archive_patch_entries(archive_path: Path, config: PipelineConfig) -> list[str]:
    """Return all patch filenames inside an archive (`.zip`/`.7z`/`.rar`) without extracting."""
    if not is_archive(archive_path):
        return []
    insp = inspect_archive(archive_path, config)
    matches = [
        e.path
        for e in insp.file_entries
        if Path(e.filename).suffix.lower() in PATCH_EXTENSIONS
    ]
    return sorted(matches)


def verify_rom_against_patch(
    rom_path: Path,
    patch_info: PatchInspection,
) -> tuple[bool | None, str]:
    """
    Compare `rom_path` against `patch_info`'s expected source CRC32 (when available).

    Returns `(matched_or_none, human_detail)`:
      - `(True, ...)`  -> Exact CRC32 match!
      - `(False, ...)` -> CRC32 mismatch (includes SNES 512-byte copier header hint if detected)
      - `(None, ...)`  -> Format has no source CRC32 header (IPS/PPF/xdelta) or ROM is compressed
    """
    if patch_info.source_crc32 is None:
        return None, f"{patch_info.format.value} does not embed a pre-check source CRC32 (verified during apply)"

    ext = rom_path.suffix.lower()
    if is_archive(rom_path) or ext in (".chd", ".rvz"):
        return (
            None,
            f"Expected source CRC32: {patch_info.source_crc32:08X} (will verify after unpacking `{ext}`)",
        )

    actual_crc = compute_file_crc32(rom_path)
    expected = patch_info.source_crc32
    if actual_crc == expected:
        return True, f"CRC32 Match ✓ ({actual_crc:08X})"

    # Check classic 512-byte SNES SMC copier header mismatch (both directions)
    rom_size = rom_path.stat().st_size
    if rom_size > 512 and (rom_size % 1024 == 512):
        unheadered_crc = compute_file_crc32(rom_path, skip_bytes=512)
        if unheadered_crc == expected:
            return (
                False,
                f"CRC32 Mismatch ({actual_crc:08X} != {expected:08X}) — "
                "ROM has a 512-byte copier header, while this patch expects an unheadered ROM "
                "(will auto-strip during BPS/UPS patching).",
            )
    elif rom_size > 0 and (rom_size % 1024 == 0):
        crc_padded = zlib.crc32(b"\x00" * 512)
        with rom_path.open("rb") as fh:
            while chunk := fh.read(_CHUNK_SIZE):
                crc_padded = zlib.crc32(chunk, crc_padded)
        if (crc_padded & 0xFFFFFFFF) == expected:
            return (
                False,
                f"CRC32 Mismatch ({actual_crc:08X} != {expected:08X}) — "
                "ROM is unheadered, while this patch expects a 512-byte copier header "
                "(will auto-prepend during BPS/UPS patching).",
            )

    return (
        False,
        f"CRC32 Mismatch (ROM: {actual_crc:08X} != Expected: {expected:08X}) — "
        "check ROM region/revision or enable 'Ignore checksum mismatch'",
    )


# ------------------------------------------------------------------------------
# Pure-Python Patch Algorithms (IPS / IPS32 / BPS / UPS / PPF)
# ------------------------------------------------------------------------------
def apply_ips(rom_data: bytes, patch_data: bytes) -> bytes:
    """Apply an IPS (`PATCH`) or IPS32 (`IPS32`) patch in pure Python."""
    if patch_data[:5] == b"PATCH":
        off_len = 3
        eof_marker = b"EOF"
    elif patch_data[:5] == b"IPS32":
        off_len = 4
        eof_marker = b"EEOF"
    else:
        raise PatchError("Invalid IPS header (expected `PATCH` or `IPS32`).")

    out = bytearray(rom_data)
    pos = 5
    plen = len(patch_data)

    while pos + off_len <= plen:
        marker = patch_data[pos : pos + off_len]
        pos += off_len
        if marker == eof_marker:
            # Optional 3-byte truncation target size after EOF
            if pos + 3 == plen:
                trunc_size = int.from_bytes(patch_data[pos : pos + 3], "big")
                if trunc_size < len(out):
                    del out[trunc_size:]
            return bytes(out)

        if pos + 2 > plen:
            raise PatchError("Truncated IPS hunk header.")
        offset = int.from_bytes(marker, "big")
        size = int.from_bytes(patch_data[pos : pos + 2], "big")
        pos += 2

        if size == 0:
            # RLE hunk: 2-byte count + 1-byte fill value
            if pos + 3 > plen:
                raise PatchError("Truncated IPS RLE hunk.")
            rle_count = int.from_bytes(patch_data[pos : pos + 2], "big")
            rle_val = patch_data[pos + 2]
            pos += 3
            end_off = offset + rle_count
            if end_off > len(out):
                out.extend(b"\x00" * (end_off - len(out)))
            out[offset:end_off] = bytes([rle_val]) * rle_count
        else:
            if pos + size > plen:
                raise PatchError("Truncated IPS payload hunk.")
            chunk = patch_data[pos : pos + size]
            pos += size
            end_off = offset + size
            if end_off > len(out):
                out.extend(b"\x00" * (end_off - len(out)))
            out[offset:end_off] = chunk

    raise PatchError("IPS patch ended without an EOF marker.")


def apply_bps(
    rom_data: bytes,
    patch_data: bytes,
    *,
    ignore_checksum: bool = False,
) -> bytes:
    """Apply a Beat `BPS1` patch with full source/target/patch CRC32 verification."""
    if len(patch_data) < 19 or patch_data[:4] != b"BPS1":
        raise PatchError("Invalid BPS patch header (expected `BPS1`).")

    exp_src_crc = int.from_bytes(patch_data[-12:-8], "little")
    exp_tgt_crc = int.from_bytes(patch_data[-8:-4], "little")
    exp_patch_crc = int.from_bytes(patch_data[-4:], "little")

    actual_patch_crc = zlib.crc32(patch_data[:-4]) & 0xFFFFFFFF
    if actual_patch_crc != exp_patch_crc and not ignore_checksum:
        raise PatchChecksumError(
            f"BPS patch file is corrupted (patch CRC32 {actual_patch_crc:08X} != {exp_patch_crc:08X})."
        )

    actual_src_crc = zlib.crc32(rom_data) & 0xFFFFFFFF
    if actual_src_crc != exp_src_crc and not ignore_checksum:
        raise PatchChecksumError(
            f"Source ROM CRC32 mismatch ({actual_src_crc:08X} != expected {exp_src_crc:08X}). "
            "Verify you selected the right ROM region/revision."
        )

    mv = memoryview(patch_data)
    src_size, pos = _read_vlq(mv, 4)
    tgt_size, pos = _read_vlq(mv, pos)
    meta_size, pos = _read_vlq(mv, pos)
    pos += meta_size

    end_actions = len(patch_data) - 12
    if pos > end_actions:
        raise PatchError("Corrupt BPS header metadata length.")

    target = bytearray(tgt_size)
    out_off = 0
    src_rel = 0
    tgt_rel = 0
    src_len = len(rom_data)

    while pos < end_actions:
        word, pos = _read_vlq(mv, pos)
        action = word & 3
        length = (word >> 2) + 1

        if out_off + length > tgt_size:
            raise PatchError("BPS action writes past declared target ROM size.")

        if action == 0:  # SourceRead
            avail = max(0, min(length, src_len - out_off))
            if avail > 0:
                target[out_off : out_off + avail] = rom_data[out_off : out_off + avail]
            out_off += length
        elif action == 1:  # TargetRead
            if pos + length > end_actions:
                raise PatchError("BPS TargetRead exceeds patch stream bounds.")
            target[out_off : out_off + length] = patch_data[pos : pos + length]
            pos += length
            out_off += length
        elif action == 2:  # SourceCopy
            delta_raw, pos = _read_vlq(mv, pos)
            src_rel += (-1 if (delta_raw & 1) else 1) * (delta_raw >> 1)
            if src_rel < 0 or src_rel + length > max(src_len, src_size):
                raise PatchError("BPS SourceCopy offset out of source bounds.")
            avail = max(0, min(length, src_len - src_rel))
            if avail > 0:
                target[out_off : out_off + avail] = rom_data[src_rel : src_rel + avail]
            src_rel += length
            out_off += length
        else:  # action == 3: TargetCopy (may overlap — copy sequentially!)
            delta_raw, pos = _read_vlq(mv, pos)
            tgt_rel += (-1 if (delta_raw & 1) else 1) * (delta_raw >> 1)
            if tgt_rel < 0 or tgt_rel >= tgt_size:
                raise PatchError("BPS TargetCopy offset out of target bounds.")
            if tgt_rel + length <= out_off:
                target[out_off : out_off + length] = target[tgt_rel : tgt_rel + length]
                tgt_rel += length
                out_off += length
            else:
                for _ in range(length):
                    target[out_off] = target[tgt_rel]
                    out_off += 1
                    tgt_rel += 1

    out_bytes = bytes(target)
    actual_tgt_crc = zlib.crc32(out_bytes) & 0xFFFFFFFF
    if actual_tgt_crc != exp_tgt_crc and not ignore_checksum:
        raise PatchChecksumError(
            f"Patched ROM CRC32 verification failed ({actual_tgt_crc:08X} != expected {exp_tgt_crc:08X})."
        )
    return out_bytes


def apply_ups(
    rom_data: bytes,
    patch_data: bytes,
    *,
    ignore_checksum: bool = False,
) -> bytes:
    """Apply a `UPS1` XOR-delta patch with full source/target/patch CRC32 verification."""
    if len(patch_data) < 18 or patch_data[:4] != b"UPS1":
        raise PatchError("Invalid UPS patch header (expected `UPS1`).")

    exp_src_crc = int.from_bytes(patch_data[-12:-8], "little")
    exp_tgt_crc = int.from_bytes(patch_data[-8:-4], "little")
    exp_patch_crc = int.from_bytes(patch_data[-4:], "little")

    actual_patch_crc = zlib.crc32(patch_data[:-4]) & 0xFFFFFFFF
    if actual_patch_crc != exp_patch_crc and not ignore_checksum:
        raise PatchChecksumError(
            f"UPS patch file is corrupted (patch CRC32 {actual_patch_crc:08X} != {exp_patch_crc:08X})."
        )

    actual_src_crc = zlib.crc32(rom_data) & 0xFFFFFFFF
    if actual_src_crc != exp_src_crc and not ignore_checksum:
        raise PatchChecksumError(
            f"Source ROM CRC32 mismatch ({actual_src_crc:08X} != expected {exp_src_crc:08X}). "
            "Verify you selected the right ROM region/revision."
        )

    mv = memoryview(patch_data)
    _src_size, pos = _read_vlq(mv, 4)
    tgt_size, pos = _read_vlq(mv, pos)
    end_actions = len(patch_data) - 12

    target = bytearray(tgt_size)
    copy_len = min(len(rom_data), tgt_size)
    target[:copy_len] = rom_data[:copy_len]

    out_off = 0
    while pos < end_actions:
        skip, pos = _read_vlq(mv, pos)
        out_off += skip
        while pos < end_actions:
            xor_byte = patch_data[pos]
            pos += 1
            if xor_byte == 0:
                out_off += 1
                break
            if out_off < tgt_size:
                target[out_off] ^= xor_byte
            out_off += 1

    out_bytes = bytes(target)
    actual_tgt_crc = zlib.crc32(out_bytes) & 0xFFFFFFFF
    if actual_tgt_crc != exp_tgt_crc and not ignore_checksum:
        raise PatchChecksumError(
            f"Patched ROM CRC32 verification failed ({actual_tgt_crc:08X} != expected {exp_tgt_crc:08X})."
        )
    return out_bytes


def apply_ppf(rom_path: Path, patch_path: Path, output_path: Path) -> None:
    """Stream-apply a PlayStation Patch Format (`PPF10`/`PPF20`/`PPF30`) patch with low RAM."""
    patch_bytes = patch_path.read_bytes()
    if len(patch_bytes) < 56 or patch_bytes[:5] not in (b"PPF10", b"PPF20", b"PPF30"):
        raise PatchError(f"Invalid PPF patch header: {patch_path.name}")

    magic = patch_bytes[:5]
    undo_flag = False
    end_limit = len(patch_bytes)

    # Trim optional `file_id.diz` footer used by PPF 2.0/3.0
    diz_marker = patch_bytes.rfind(b"@BEGIN_FILE_ID.DIZ")
    if diz_marker != -1:
        end_limit = diz_marker

    if magic == b"PPF10":
        pos = 56
        offset_width = 4
    elif magic == b"PPF20":
        if len(patch_bytes) < 1084:
            raise PatchError("Truncated PPF 2.0 header.")
        pos = 1084  # 56 + 4 (filelen) + 1024 (validation block)
        offset_width = 4
    else:  # PPF30
        if len(patch_bytes) < 60:
            raise PatchError("Truncated PPF 3.0 header.")
        block_check = patch_bytes[57]
        undo_flag = patch_bytes[58] == 1
        pos = 1084 if block_check == 1 else 60
        offset_width = 8

    # Stream-copy base ROM to output_path first, then patch in-place
    with rom_path.open("rb") as fin, output_path.open("wb") as fout:
        shutil.copyfileobj(fin, fout, length=_CHUNK_SIZE)

    with output_path.open("r+b") as fout:
        while pos < end_limit:
            if pos + offset_width + 1 > end_limit:
                break
            offset = int.from_bytes(patch_bytes[pos : pos + offset_width], "little")
            pos += offset_width
            count = patch_bytes[pos]
            pos += 1
            if pos + count > end_limit:
                raise PatchError("Truncated PPF patch data record.")
            payload = patch_bytes[pos : pos + count]
            pos += count
            if undo_flag:
                pos += count
            fout.seek(offset)
            fout.write(payload)


def apply_xdelta(
    rom_path: Path,
    patch_path: Path,
    output_path: Path,
    xdelta3_bin: Path,
    *,
    ignore_checksum: bool = False,
) -> None:
    """Apply an `.xdelta`/`.vcdiff` patch via `xdelta3` through `src/runner.py`."""
    cmd = [str(xdelta3_bin), "-d", "-f"]
    if ignore_checksum:
        cmd.append("-n")
    cmd.extend(["-s", str(rom_path), str(patch_path), str(output_path)])
    try:
        run_streaming(
            cmd,
            status_label=f"xdelta3: {patch_path.name} -> {output_path.name}",
            error_cls=PatchError,
        )
    except SubprocessExecutionError as exc:
        raise PatchError(str(exc)) from exc
    if not output_path.is_file() or output_path.stat().st_size == 0:
        raise PatchError(f"`xdelta3` produced no output file for `{patch_path.name}`.")


# ------------------------------------------------------------------------------
# Unpacking Helpers (Archives, .chd, .rvz)
# ------------------------------------------------------------------------------
def _pick_rom_file_from_dir(extract_dir: Path) -> Path:
    """
    Select the primary ROM/disc file extracted from a user-selected base ROM archive.

    If a `.cue` or `.gdi` descriptor is present, parses track modes and selects the first
    non-AUDIO data track (preventing multi-bin CD-DA audio tracks from being selected over
    the data track).
    """
    files = [
        p
        for p in sorted(extract_dir.rglob("*"))
        if p.is_file()
        and not is_ignored_metadata_file(p)
        and not is_ignored_sidecar_file(p)
        and p.suffix.lower() not in PATCH_EXTENSIONS
    ]
    if not files:
        raise PatchError("No ROM file found inside the selected base ROM archive.")

    # Prefer descriptor-identified first data track over blind largest-file heuristic
    cues = [p for p in files if p.suffix.lower() == ".cue"]
    for cue in cues:
        cue_tracks = parse_cue_sheet(cue)
        if cue_tracks:
            data_tracks = [t for t in cue_tracks if not t.is_audio]
            return (data_tracks[0] if data_tracks else cue_tracks[0]).path

    gdis = [p for p in files if p.suffix.lower() == ".gdi"]
    for gdi in gdis:
        gdi_tracks = parse_gdi_sheet(gdi)
        if gdi_tracks:
            data_tracks = [t for t in gdi_tracks if not t.is_audio]
            if data_tracks:
                if len(gdi_tracks) >= 3:
                    hd = [t for t in data_tracks if t.track_num == 3]
                    if hd:
                        return hd[0].path
                return data_tracks[0].path
            return gdi_tracks[0].path

    # Otherwise prefer `.bin`/`.iso`/`.img` over `.cue`, picking largest non-descriptor file
    bins = [p for p in files if p.suffix.lower() in (".bin", ".iso", ".img")]
    if bins:
        return max(bins, key=lambda p: p.stat().st_size)
    non_cue = [p for p in files if p.suffix.lower() != ".cue"]
    return max(non_cue or files, key=lambda p: p.stat().st_size)


def _unpack_chd_for_patching(
    chd_path: Path,
    work_dir: Path,
    config: PipelineConfig,
    log: Callable[[str], None],
) -> tuple[Path, Path | None]:
    """
    Unpack a library `.chd` into `work_dir`, returning `(patchable_disc_path, optional_cue_path)`.
    Detects CD vs DVD metadata automatically via `chdman info`.
    """
    chdman = config.binaries.chdman
    if chdman is None:
        raise PatchError("Unpacking a `.chd` base ROM requires `chdman` (install via Setup Wizard).")

    info_proc = run_capture([str(chdman), "info", "-i", str(chd_path)], timeout=30.0)
    info_out = (info_proc.stdout if isinstance(info_proc.stdout, str) else "") + "\n"
    is_cd = any(tag in info_out for tag in ("CHCD", "CHT2", "CHGT", "CHGD", "GD-ROM", "CD-ROM"))

    unpack_dir = work_dir / "_unpacked_chd"
    unpack_dir.mkdir(parents=True, exist_ok=True)
    stem = sanitize_rom_stem(chd_path.stem)

    if is_cd:
        out_cue = unpack_dir / f"{stem}.cue"
        out_bin = unpack_dir / f"{stem}.bin"
        log(f"Unpacking CD `.chd` via `chdman extractcd`: {chd_path.name}")
        run_streaming(
            [str(chdman), "extractcd", "-f", "-i", str(chd_path), "-o", str(out_cue), "-ob", str(out_bin)],
            status_label=f"chdman extractcd: {chd_path.name}",
            error_cls=PatchError,
        )
        if not out_bin.is_file():
            raise PatchError(f"`chdman extractcd` did not produce `{out_bin.name}`.")
        return out_bin, (out_cue if out_cue.is_file() else None)

    out_iso = unpack_dir / f"{stem}.iso"
    log(f"Unpacking DVD `.chd` via `chdman extractdvd`: {chd_path.name}")
    run_streaming(
        [str(chdman), "extractdvd", "-f", "-i", str(chd_path), "-o", str(out_iso)],
        status_label=f"chdman extractdvd: {chd_path.name}",
        error_cls=PatchError,
    )
    if not out_iso.is_file():
        raise PatchError(f"`chdman extractdvd` did not produce `{out_iso.name}`.")
    return out_iso, None


def _unpack_rvz_for_patching(
    rvz_path: Path,
    work_dir: Path,
    config: PipelineConfig,
    log: Callable[[str], None],
) -> Path:
    """Unpack a library `.rvz`/`.gcz`/`.wbfs` disc image to raw `.iso` via `DolphinTool`."""
    dolphin = config.binaries.dolphin_tool
    if dolphin is None:
        raise PatchError("Unpacking a `.rvz` base ROM requires `DolphinTool` (install via Setup Wizard).")

    unpack_dir = work_dir / "_unpacked_rvz"
    unpack_dir.mkdir(parents=True, exist_ok=True)
    out_iso = unpack_dir / f"{sanitize_rom_stem(rvz_path.stem)}.iso"
    log(f"Unpacking `{rvz_path.suffix}` via `DolphinTool convert -f iso`: {rvz_path.name}")
    run_streaming(
        [str(dolphin), "convert", "-i", str(rvz_path), "-o", str(out_iso), "-f", "iso"],
        status_label=f"DolphinTool unpack: {rvz_path.name}",
        error_cls=PatchError,
    )
    if not out_iso.is_file() or out_iso.stat().st_size == 0:
        raise PatchError(f"`DolphinTool` failed unpacking `{rvz_path.name}` to ISO.")
    return out_iso


_CUE_FILE_LINE_RE = re.compile(
    r"""^(\s*FILE\s+)(?:"([^"]+)"|'([^']+)'|(\S+))(\s+\S+.*)$""",
    re.IGNORECASE,
)


def _rewrite_cue_for_patched_bin(
    orig_cue: Path,
    dest_cue: Path,
    new_bin_filename: str,
    orig_bin_filename: str | None = None,
) -> None:
    """
    Copy a `.cue` descriptor rewriting ONLY the patched track's `FILE` directive to
    `new_bin_filename`, preserving all unpatched companion tracks and supporting
    double-quoted, single-quoted, and unquoted `FILE` syntax.
    """
    lines = orig_cue.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    target_low = orig_bin_filename.lower() if orig_bin_filename else None
    target_clean = sanitize_rom_stem(Path(orig_bin_filename).stem).lower() if orig_bin_filename else None

    file_line_indices: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        m = _CUE_FILE_LINE_RE.match(line.rstrip("\r\n"))
        if m:
            raw_ref = m.group(2) or m.group(3) or m.group(4) or ""
            ref_name = raw_ref.replace("\\", "/").rsplit("/", 1)[-1]
            file_line_indices.append((idx, ref_name))

    chosen_idx: int | None = None
    if target_low is not None:
        # 1. Exact case-insensitive filename match
        for idx, ref_name in file_line_indices:
            if ref_name.lower() == target_low:
                chosen_idx = idx
                break
        # 2. Sanitized stem match (for watermarked/desynced CUEs)
        if chosen_idx is None and target_clean:
            for idx, ref_name in file_line_indices:
                if sanitize_rom_stem(Path(ref_name).stem).lower() == target_clean:
                    chosen_idx = idx
                    break
    if chosen_idx is None and file_line_indices:
        chosen_idx = file_line_indices[0][0]

    if chosen_idx is not None:
        raw_line = lines[chosen_idx]
        line_ending = raw_line[len(raw_line.rstrip("\r\n")) :]
        m = _CUE_FILE_LINE_RE.match(raw_line.rstrip("\r\n"))
        if m:
            lines[chosen_idx] = f'{m.group(1)}"{new_bin_filename}"{m.group(5)}{line_ending}'

    dest_cue.write_text("".join(lines), encoding="utf-8")


def _link_or_copy_track(src: Path, dst: Path) -> None:
    """Hardlink (or copy across devices) an unpatched companion track into `patched/`."""
    if dst.exists():
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _normalize_snes_copier_header(
    rom_bytes: bytes,
    expected_src_crc: int | None,
    log: Callable[[str], None],
) -> bytes:
    """
    When applying a BPS/UPS patch with CRC32 verification enabled, automatically strip a
    512-byte SNES copier header (`len % 1024 == 512`) or prepend 512 zero bytes
    (`len % 1024 == 0`) in memory if doing so produces an exact match for `expected_src_crc`.
    """
    if expected_src_crc is None:
        return rom_bytes
    actual_crc = zlib.crc32(rom_bytes) & 0xFFFFFFFF
    if actual_crc == expected_src_crc:
        return rom_bytes

    if len(rom_bytes) > 512 and (len(rom_bytes) % 1024 == 512):
        stripped = rom_bytes[512:]
        if (zlib.crc32(stripped) & 0xFFFFFFFF) == expected_src_crc:
            log(
                f"Detected 512-byte SNES copier header (CRC {actual_crc:08X} -> {expected_src_crc:08X}); "
                "auto-stripping header in memory before patching."
            )
            return stripped
    elif len(rom_bytes) > 0 and (len(rom_bytes) % 1024 == 0):
        padded = (b"\x00" * 512) + rom_bytes
        if (zlib.crc32(padded) & 0xFFFFFFFF) == expected_src_crc:
            log(
                f"Patch expects a 512-byte SNES copier header (CRC {actual_crc:08X} -> {expected_src_crc:08X}); "
                "auto-prepending 512 zero bytes in memory before patching."
            )
            return padded

    return rom_bytes


# ------------------------------------------------------------------------------
# End-to-End Patch & Route Orchestrator
# ------------------------------------------------------------------------------
def patch_and_route(
    rom_path: Path,
    patch_path: Path,
    config: PipelineConfig,
    *,
    output_name: str | None = None,
    append_patched_tag: bool = False,
    inner_patch_entry: str | None = None,
    route_to_library: bool = True,
    output_dir: Path | None = None,
    ignore_checksum: bool = False,
    on_log: Callable[[str], None] | None = None,
) -> PatchResult:
    """
    Non-destructively apply `patch_path` to `rom_path` inside `.staging/`:
      - Extracts archived ROMs / archived patches automatically
      - Unpacks `.chd` / `.rvz` library ROMs transparently when selected
      - Verifies CRC32 checksums (for BPS/UPS)
      - Routes through `ingest_target(..., keep_source=True)` (when `route_to_library=True`)
        or writes atomically to `output_dir` (when `route_to_library=False`).
    Original `rom_path` and `patch_path` are NEVER modified or deleted.
    """
    log = on_log or (lambda _msg: None)
    src_rom = rom_path.expanduser().resolve()
    src_patch = patch_path.expanduser().resolve()

    if not src_rom.is_file():
        raise PatchError(f"Base ROM file does not exist: {src_rom}")
    if not src_patch.is_file():
        raise PatchError(f"Patch file does not exist: {src_patch}")
    if not route_to_library and output_dir is None:
        raise PatchError("An output folder must be selected when not routing to the library.")

    clean_name = sanitize_rom_stem(
        output_name.strip()
        if output_name and output_name.strip()
        else suggest_patched_output_name(src_rom, append_patched_tag=append_patched_tag)
    )
    if not clean_name:
        clean_name = suggest_patched_output_name(src_rom, append_patched_tag=append_patched_tag)

    with StagingJobDir(config) as job_dir:
        job_dir.mkdir(parents=True, exist_ok=True)

        # 1. Resolve patch file (extract from archive if needed)
        active_patch = src_patch
        if is_archive(src_patch):
            log(f"Extracting patch archive: {src_patch.name}")
            p_insp = inspect_archive(src_patch, config)
            p_stage = extract_archive_to_staging(p_insp, config, target_dir=job_dir / "_patch_arc")
            patch_candidates = [
                p for p in sorted(p_stage.rglob("*"))
                if p.is_file() and p.suffix.lower() in PATCH_EXTENSIONS
            ]
            if not patch_candidates:
                raise PatchError(f"No supported patch files found inside `{src_patch.name}`.")
            if inner_patch_entry:
                wanted_norm = inner_patch_entry.replace("\\", "/").lstrip("/").lower()
                matched = [
                    p for p in patch_candidates
                    if p.relative_to(p_stage).as_posix().lower() == wanted_norm
                    or p.name.lower() == PurePosixPath(wanted_norm).name
                ]
                if not matched:
                    raise PatchError(f"Selected patch `{inner_patch_entry}` was not found inside `{src_patch.name}`.")
                active_patch = matched[0]
            else:
                active_patch = patch_candidates[0]
            log(f"Selected patch: {active_patch.name}")

        patch_info = inspect_patch_file(active_patch)
        log(f"Detected patch format: {patch_info.format.value}" + (f" ({patch_info.description})" if patch_info.description else ""))

        if patch_info.requires_xdelta3 and config.binaries.xdelta3 is None:
            xdelta_bin = "xdelta3.exe" if config.platform_key == "windows" else "xdelta3"
            raise PatchError(
                "`xdelta3` is required for `.xdelta`/`.vcdiff` patches. "
                f"Install it via Settings -> Run Setup Wizard... (or place `{xdelta_bin}` in `tools/xdelta3/`)."
            )

        # 2. Resolve base ROM (extract archive, resolve `.cue` data track, or unpack .chd / .rvz)
        active_rom = src_rom
        companion_cue: Path | None = None
        if is_archive(src_rom):
            log(f"Extracting base ROM archive: {src_rom.name}")
            r_insp = inspect_archive(src_rom, config)
            r_stage = extract_archive_to_staging(r_insp, config, target_dir=job_dir / "_rom_arc")
            active_rom = _pick_rom_file_from_dir(r_stage)
            if active_rom.suffix.lower() in (".bin", ".img", ".raw"):
                cues = sorted(active_rom.parent.glob("*.cue"))
                if cues:
                    companion_cue = cues[0]
            log(f"Extracted base ROM: {active_rom.name}")
        elif src_rom.suffix.lower() == ".cue":
            cue_tracks = parse_cue_sheet(src_rom)
            if not cue_tracks:
                raise PatchError(f"`.cue` descriptor `{src_rom.name}` references no existing track files.")
            data_tracks = [t for t in cue_tracks if not t.is_audio]
            active_rom = (data_tracks[0] if data_tracks else cue_tracks[0]).path
            companion_cue = src_rom
            log(f"Selected data track from `{src_rom.name}`: {active_rom.name}")

        rom_ext_lower = active_rom.suffix.lower()
        if rom_ext_lower == ".chd":
            active_rom, companion_cue = _unpack_chd_for_patching(active_rom, job_dir, config, log)
        elif rom_ext_lower in (".rvz", ".gcz", ".wia", ".wbfs"):
            active_rom = _unpack_rvz_for_patching(active_rom, job_dir, config, log)

        # 3. Apply patch into `<job_dir>/patched/<clean_name><ext>`
        patched_dir = job_dir / "patched"
        patched_dir.mkdir(parents=True, exist_ok=True)
        out_ext = active_rom.suffix or ".rom"
        patched_rom = patched_dir / f"{clean_name}{out_ext}"

        log(f"Applying {patch_info.format.value} patch to `{active_rom.name}`...")
        if patch_info.format in (PatchFormat.IPS, PatchFormat.IPS32):
            out_bytes = apply_ips(active_rom.read_bytes(), active_patch.read_bytes())
            patched_rom.write_bytes(out_bytes)
        elif patch_info.format == PatchFormat.BPS:
            rom_bytes = active_rom.read_bytes()
            if not ignore_checksum:
                rom_bytes = _normalize_snes_copier_header(rom_bytes, patch_info.source_crc32, log)
            out_bytes = apply_bps(
                rom_bytes,
                active_patch.read_bytes(),
                ignore_checksum=ignore_checksum,
            )
            patched_rom.write_bytes(out_bytes)
        elif patch_info.format == PatchFormat.UPS:
            rom_bytes = active_rom.read_bytes()
            if not ignore_checksum:
                rom_bytes = _normalize_snes_copier_header(rom_bytes, patch_info.source_crc32, log)
            out_bytes = apply_ups(
                rom_bytes,
                active_patch.read_bytes(),
                ignore_checksum=ignore_checksum,
            )
            patched_rom.write_bytes(out_bytes)
        elif patch_info.format == PatchFormat.PPF:
            apply_ppf(active_rom, active_patch, patched_rom)
        elif patch_info.format == PatchFormat.XDELTA:
            assert config.binaries.xdelta3 is not None
            apply_xdelta(
                active_rom,
                active_patch,
                patched_rom,
                config.binaries.xdelta3,
                ignore_checksum=ignore_checksum,
            )
        else:
            raise PatchError(f"Unsupported patch format: {patch_info.format}")

        if not patched_rom.is_file() or patched_rom.stat().st_size == 0:
            raise PatchError("Patching produced an empty output file.")

        target_crc = compute_file_crc32(patched_rom)
        log(f"Patch applied ✓ (`{patched_rom.name}`, {patched_rom.stat().st_size / 1048576:.2f} MiB, CRC32 {target_crc:08X})")

        # If base was a CD `.cue`+`.bin` set, generate a matching `.cue` for the patched track
        # and copy/hardlink any unpatched companion audio/data tracks into `patched/`!
        ingest_entry = patched_rom
        extra_outputs: list[Path] = []
        if companion_cue is not None and patched_rom.suffix.lower() in (".bin", ".img", ".raw"):
            patched_cue = patched_dir / f"{clean_name}.cue"
            _rewrite_cue_for_patched_bin(
                companion_cue,
                patched_cue,
                patched_rom.name,
                orig_bin_filename=active_rom.name,
            )
            active_resolved = active_rom.resolve()
            for trk_path in parse_cue_tracks(companion_cue):
                if trk_path.resolve() == active_resolved:
                    continue
                dest_trk = patched_dir / trk_path.name
                _link_or_copy_track(trk_path, dest_trk)
                extra_outputs.append(dest_trk)
            ingest_entry = patched_cue
            extra_outputs.append(patched_cue)

        # 4. Route through Völundr's Forge pipeline OR save directly to output_dir
        if route_to_library:
            log(f"Forging & routing `{ingest_entry.name}` into library...")
            outcome = ingest_target(ingest_entry, config, dry_run=False, keep_source=True)
            if outcome.quarantined_files and not outcome.routed_files:
                raise PatchError(
                    f"Patched ROM was quarantined instead of routed: {outcome.quarantined_files[0].name}"
                )
            routed_list = outcome.routed_files
            summary = (
                f"Forged `{routed_list[0].name}` -> `{routed_list[0].parent}`"
                if routed_list
                else f"Patched `{patched_rom.name}`"
            )
            log(f"✔ {summary}")
            return PatchResult(
                output_paths=routed_list,
                patch_format=patch_info.format,
                source_crc32=patch_info.source_crc32,
                target_crc32=target_crc,
                routing_outcome=outcome,
                summary=summary,
            )

        assert output_dir is not None
        dest_root = output_dir.expanduser().resolve()
        dest_root.mkdir(parents=True, exist_ok=True)
        saved_paths: list[Path] = []
        for staged_file in [patched_rom, *extra_outputs]:
            dest_file = dest_root / staged_file.name
            tmp_file = dest_root / f"~syncthing~{staged_file.name}.tmp"
            try:
                with staged_file.open("rb") as fin, tmp_file.open("wb") as fout:
                    shutil.copyfileobj(fin, fout, length=_CHUNK_SIZE)
                os.replace(tmp_file, dest_file)
            except OSError as exc:
                tmp_file.unlink(missing_ok=True)
                raise PatchError(f"Failed saving `{dest_file}`: {exc}") from exc
            saved_paths.append(dest_file)

        summary = f"Saved `{saved_paths[0].name}` -> `{dest_root}`"
        log(f"✔ {summary}")
        return PatchResult(
            output_paths=tuple(saved_paths),
            patch_format=patch_info.format,
            source_crc32=patch_info.source_crc32,
            target_crc32=target_crc,
            routing_outcome=None,
            summary=summary,
        )
