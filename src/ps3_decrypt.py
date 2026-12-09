"""PlayStation 3 Redump `.iso` encryption detection, `.dkey` resolution, and pluggable decryption."""

from __future__ import annotations

import functools
import os
from pathlib import Path
import re
import shutil
import struct
import tempfile
from typing import BinaryIO, Callable, Protocol

from src.binary_headers import _parse_iso9660_dir_records, read_iso9660_file
from src.constants import PS3_DKEY_EXTENSIONS
from src.models import PipelineConfig
from src.runner import emit_stream_progress, has_module, run_capture, run_streaming

SECTOR_SIZE = 2048
_DKEY_HEX_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_DKEY_LINE_HEX_RE = re.compile(r"\b([0-9a-fA-F]{32})\b")


class Ps3DecryptError(RuntimeError):
    """Raised when PS3 ISO decryption fails."""


class Ps3MissingKeyError(Ps3DecryptError):
    """Raised when an encrypted PS3 ISO has no matching `.dkey` disc key."""


class Ps3KeyMismatchError(Ps3DecryptError):
    """Raised when decrypted PS3 ISO fails plaintext header verification (wrong `.dkey`)."""


class _RawIso2048Reader:
    """Minimal 2048-byte ISO9660 sector reader compatible with `binary_headers.read_iso9660_file`."""

    def __init__(self, fh: BinaryIO) -> None:
        self._fh = fh
        self.pvd_lba = 16
        self.has_iso9660_pvd = False
        for lba in range(16, 32):
            sec = self.read_sector(lba)
            if len(sec) >= 6 and sec[:6] == b"\x01CD001":
                self.pvd_lba = lba
                self.has_iso9660_pvd = True
                break

    def read_sector(self, lba: int) -> bytes:
        self._fh.seek(lba * SECTOR_SIZE)
        return self._fh.read(SECTOR_SIZE)

    def read_logical_bytes(self, start_lba: int, length: int) -> bytes:
        if length <= 0:
            return b""
        self._fh.seek(start_lba * SECTOR_SIZE)
        return self._fh.read(length)


def parse_ps3_encrypted_regions(sector0: bytes, total_sectors: int) -> list[tuple[int, int]]:
    """
    Parse the PS3 Blu-ray sector-0 region table and return inclusive `(start_sector, end_sector)`
    ranges for **encrypted** regions.

    PS3 disc sector-0 format:
      - `0x0000..0x0004`: `num_plain_regions` (big-endian uint32)
      - `0x0004..0x0008`: reserved (`0x00000000`)
      - `0x0008+`: `num_plain_regions` pairs of `(start_sector, end_sector)` (big-endian uint32)
        describing alternating unencrypted regions. The gaps between consecutive unencrypted
        regions are encrypted with AES-128-CBC (IV = big-endian 16-byte sector index).
    """
    if len(sector0) < 16 or total_sectors <= 16:
        return []

    num_plain, reserved = struct.unpack(">II", sector0[:8])
    if num_plain == 0 or num_plain > 255 or reserved != 0:
        return []
    if 8 + num_plain * 8 > len(sector0):
        return []

    plain_regions: list[tuple[int, int]] = []
    prev_end = -1
    for idx in range(num_plain):
        off = 8 + idx * 8
        start_sec, end_sec = struct.unpack(">II", sector0[off : off + 8])
        if start_sec > end_sec or end_sec >= total_sectors:
            return []
        if idx == 0 and start_sec != 0:
            return []
        if idx > 0 and start_sec <= prev_end:
            return []
        plain_regions.append((start_sec, end_sec))
        prev_end = end_sec

    encrypted_regions: list[tuple[int, int]] = []
    for idx in range(len(plain_regions) - 1):
        enc_start = plain_regions[idx][1] + 1
        enc_end = plain_regions[idx + 1][0] - 1
        if enc_start <= enc_end:
            encrypted_regions.append((enc_start, enc_end))

    if len(plain_regions) == 1:
        last_plain_end = plain_regions[0][1]
        if last_plain_end + 1 < total_sectors:
            encrypted_regions.append((last_plain_end + 1, total_sectors - 1))

    return encrypted_regions


def _check_plaintext_ps3_markers(fh: BinaryIO) -> bool | None:
    """
    Inspect `PS3_GAME/LICDIR/LIC.DAT` (`PS3LICDA`) and `PS3_GAME/USRDIR/EBOOT.BIN` (`SCE\\x00`).
    Returns:
      - `True` if at least one marker is present and has valid plaintext magic (already decrypted)
      - `False` if at least one marker is present and does NOT match plaintext magic (encrypted)
      - `None` if neither file exists in the ISO9660 tree
    """
    reader = _RawIso2048Reader(fh)
    if not reader.has_iso9660_pvd:
        return None

    saw_any = False
    lic_data = read_iso9660_file(reader, ("PS3_GAME", "LICDIR", "LIC.DAT"), max_bytes=16)
    if lic_data is not None and len(lic_data) >= 8:
        saw_any = True
        if lic_data[:8] == b"PS3LICDA":
            return True

    eboot_data = read_iso9660_file(reader, ("PS3_GAME", "USRDIR", "EBOOT.BIN"), max_bytes=16)
    if eboot_data is not None and len(eboot_data) >= 4:
        saw_any = True
        if eboot_data[:4] == b"SCE\x00":
            return True

    return False if saw_any else None


def is_ps3_iso_encrypted(iso_path: Path) -> bool:
    """
    Return `True` if `iso_path` is an encrypted Redump PlayStation 3 `.iso` image.

    Checks sector-0 encryption region table and cross-verifies against unencrypted payload
    markers (`PS3_GAME/LICDIR/LIC.DAT` and `PS3_GAME/USRDIR/EBOOT.BIN`) so already-decrypted
    ISOs that still retain a sector-0 table are never double-decrypted.
    """
    try:
        file_size = iso_path.stat().st_size
    except OSError:
        return False
    if file_size < SECTOR_SIZE * 17:
        return False

    total_sectors = file_size // SECTOR_SIZE
    try:
        with iso_path.open("rb") as fh:
            sector0 = fh.read(SECTOR_SIZE)
            enc_regions = parse_ps3_encrypted_regions(sector0, total_sectors)
            if not enc_regions:
                return False
            marker_plain = _check_plaintext_ps3_markers(fh)
            if marker_plain is True:
                return False
            return True
    except OSError:
        return False


def verify_decrypted_ps3_iso(src_iso: Path, dest_iso: Path) -> bool:
    """
    Verify that `dest_iso` matches `src_iso` size and exposes valid plaintext PS3 markers
    (`LIC.DAT` starting with `PS3LICDA` or `EBOOT.BIN` starting with `SCE\\x00`).
    """
    try:
        if not dest_iso.is_file():
            return False
        src_size = src_iso.stat().st_size
        dest_size = dest_iso.stat().st_size
        if src_size <= 0 or dest_size != src_size:
            return False
        with dest_iso.open("rb") as fh:
            return _check_plaintext_ps3_markers(fh) is True
    except OSError:
        return False


# ------------------------------------------------------------------------------
# `.dkey` Key Parsing & Discovery
# ------------------------------------------------------------------------------
def parse_dkey_bytes(raw: bytes) -> str | None:
    """
    Parse a PS3 Redump disc key (either 16 raw binary bytes or 32 ASCII hex characters,
    with optional surrounding whitespace/newlines) and return an uppercase 32-char hex string.
    """
    if len(raw) == 16:
        return raw.hex().upper()
    if len(raw) > 512:
        return None
    try:
        text = raw.decode("utf-8", errors="strict").strip()
    except UnicodeDecodeError:
        return None
    if _DKEY_HEX_RE.fullmatch(text):
        return text.upper()
    return None


def read_dkey_file(path: Path) -> str | None:
    """Read and validate a `.dkey`/`.key` file, returning uppercase 32-char hex or `None`."""
    try:
        if not path.is_file() or path.stat().st_size > 512:
            return None
        return parse_dkey_bytes(path.read_bytes())
    except OSError:
        return None


def is_valid_dkey_file(path: Path) -> bool:
    """Return `True` if `path` contains a valid 16-byte / 32-hex-char PS3 disc key."""
    return read_dkey_file(path) is not None


def _normalize_serial_variants(serial: str | None) -> tuple[str, ...]:
    """Return normalized lookup variants for a PS3 disc serial (e.g. `BLUS30123`, `BLUS-30123`)."""
    if not serial:
        return ()
    cleaned = serial.strip().upper()
    if not cleaned:
        return ()
    compact = re.sub(r"[^A-Z0-9]", "", cleaned)
    variants: list[str] = []
    for cand in (cleaned, compact):
        if cand and cand not in variants:
            variants.append(cand)
    if len(compact) == 9 and compact[:4].isalpha() and compact[4:].isdigit():
        dashed = f"{compact[:4]}-{compact[4:]}"
        if dashed not in variants:
            variants.append(dashed)
    return tuple(variants)


def _lookup_dkey_in_index_file(index_path: Path, needles: tuple[str, ...]) -> str | None:
    """Search a consolidated `dkeys.txt` / TSV file for a matching title or serial key."""
    if not index_path.is_file() or not needles:
        return None
    low_needles = tuple(n.lower() for n in needles if n)
    try:
        text = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _DKEY_LINE_HEX_RE.search(stripped)
        if not match:
            continue
        low_line = stripped.lower()
        if any(n in low_line for n in low_needles):
            return match.group(1).upper()
    return None


def find_ps3_dkey(
    iso_path: Path,
    config: PipelineConfig,
    *,
    serial: str | None = None,
    sibling_dkey: Path | None = None,
) -> tuple[str | None, str | None]:
    """
    Locate a matching 32-hex-char PS3 `.dkey` for `iso_path`.

    Search order:
      1. Explicit `sibling_dkey` discovered alongside the ISO or inside the same archive.
      2. Sibling `<iso_stem>.dkey` / `<iso_stem>.key` in `iso_path.parent`.
      3. `<project_root>/tools/ps3/dkeys/` matching exact stem or disc serial (`BLUS30xxx.dkey`).
      4. Consolidated key index (`tools/ps3/dkeys.txt` or `tools/ps3/dkeys/dkeys.txt`).

    Returns `(dkey_hex, source_description)` or `(None, None)`.
    """
    # 1. Explicit sibling / archive-bundled dkey
    if sibling_dkey is not None and sibling_dkey.is_file():
        key_hex = read_dkey_file(sibling_dkey)
        if key_hex:
            return key_hex, str(sibling_dkey)

    stem_low = iso_path.stem.lower()
    serial_variants = _normalize_serial_variants(serial)

    # 2. Sibling `.dkey` / `.key` in the same directory
    try:
        parent = iso_path.parent
        if parent.is_dir():
            for entry in sorted(parent.iterdir(), key=lambda p: p.name.lower()):
                if not entry.is_file() or entry.suffix.lower() not in PS3_DKEY_EXTENSIONS:
                    continue
                if entry.stem.lower() == stem_low or entry.stem.upper() in serial_variants:
                    key_hex = read_dkey_file(entry)
                    if key_hex:
                        return key_hex, str(entry)
    except OSError:
        pass

    # 3. `tools/ps3/dkeys/` library
    dkeys_dir = config.paths.project_root / "tools" / "ps3" / "dkeys"
    if dkeys_dir.is_dir():
        try:
            by_stem: dict[str, Path] = {}
            for entry in dkeys_dir.iterdir():
                if entry.is_file() and entry.suffix.lower() in PS3_DKEY_EXTENSIONS:
                    by_stem[entry.stem.lower()] = entry

            # Exact ISO stem match
            hit = by_stem.get(stem_low)
            if hit is not None:
                key_hex = read_dkey_file(hit)
                if key_hex:
                    return key_hex, str(hit)

            # Disc serial match (e.g. `BLUS30123.dkey` or `BLUS-30123.dkey`)
            for variant in serial_variants:
                hit = by_stem.get(variant.lower())
                if hit is not None:
                    key_hex = read_dkey_file(hit)
                    if key_hex:
                        return key_hex, str(hit)
        except OSError:
            pass

    # 4. Consolidated key index (`tools/ps3/dkeys.txt` or `tools/ps3/dkeys/dkeys.txt`)
    needles = tuple([iso_path.stem, *serial_variants])
    for idx_file in (
        config.paths.project_root / "tools" / "ps3" / "dkeys.txt",
        dkeys_dir / "dkeys.txt",
    ):
        key_hex = _lookup_dkey_in_index_file(idx_file, needles)
        if key_hex:
            return key_hex, str(idx_file)

    return None, None


# ------------------------------------------------------------------------------
# Pluggable Decryption Backends
# ------------------------------------------------------------------------------
class Ps3DecryptBackend(Protocol):
    """Protocol for swappable PS3 ISO decryption backends."""

    name: str

    def is_available(self, config: PipelineConfig) -> bool: ...

    def decrypt_iso(
        self,
        src_iso: Path,
        dest_iso: Path,
        dkey_hex: str,
        config: PipelineConfig,
        *,
        on_progress: Callable[[str], None] | None = None,
    ) -> None: ...


class TonyP7Ps3DecBackend:
    """Primary native backend: `tonyp7/PS3Dec` (`PS3Dec d key <32_HEX_DKEY> <src_iso> <dest_iso>`)."""

    name = "tonyp7"

    def is_available(self, config: PipelineConfig) -> bool:
        exe = config.binaries.ps3dec
        return exe is not None and exe.is_file()

    def decrypt_iso(
        self,
        src_iso: Path,
        dest_iso: Path,
        dkey_hex: str,
        config: PipelineConfig,
        *,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        exe = config.binaries.ps3dec
        if exe is None or not exe.is_file():
            raise Ps3DecryptError("`PS3Dec` binary is not configured or not found.")
        dest_iso.parent.mkdir(parents=True, exist_ok=True)
        cmd = [str(exe), "d", "key", dkey_hex.upper(), str(src_iso), str(dest_iso)]
        if on_progress is not None:
            on_progress(f"PS3Dec (tonyp7): decrypting {src_iso.name}")
        run_streaming(
            cmd,
            status_label=f"PS3Dec: {src_iso.name}",
            error_cls=Ps3DecryptError,
        )


class RedrrxPs3DecBackend:
    """Drop-in swap backend for `Redrrx/ps3dec` (`ps3decrs`)."""

    name = "redrrx"

    def is_available(self, config: PipelineConfig) -> bool:
        exe = config.binaries.ps3dec
        return exe is not None and exe.is_file()

    def decrypt_iso(
        self,
        src_iso: Path,
        dest_iso: Path,
        dkey_hex: str,
        config: PipelineConfig,
        *,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        exe = config.binaries.ps3dec
        if exe is None or not exe.is_file():
            raise Ps3DecryptError("`ps3dec` binary is not configured or not found.")
        dest_iso.parent.mkdir(parents=True, exist_ok=True)
        threads = max(1, min(os.cpu_count() or 4, 8))
        with tempfile.TemporaryDirectory(prefix="ps3decrs_", dir=dest_iso.parent) as tmp_out:
            tmp_dir = Path(tmp_out)
            cmd = [
                str(exe),
                "--iso",
                str(src_iso),
                "--dk",
                dkey_hex.upper(),
                "--output-dir",
                str(tmp_dir),
                "--tc",
                str(threads),
            ]
            if on_progress is not None:
                on_progress(f"ps3decrs: decrypting {src_iso.name}")
            run_streaming(
                cmd,
                status_label=f"ps3decrs: {src_iso.name}",
                error_cls=Ps3DecryptError,
            )
            candidates = sorted(
                p
                for p in tmp_dir.iterdir()
                if p.is_file() and (p.name.lower().endswith("_decrypted.iso") or p.name.lower().endswith(".iso_decrypted") or p.suffix.lower() == ".iso")
            )
            if not candidates:
                raise Ps3DecryptError(f"`ps3decrs` exited cleanly but produced no decrypted ISO in {tmp_dir}")
            shutil.move(str(candidates[0]), str(dest_iso))


class PurePythonPs3DecBackend:
    """Built-in zero-external-binary fallback using `pycryptodome` AES-128-CBC."""

    name = "python"

    def is_available(self, config: PipelineConfig) -> bool:
        _ = config
        return has_module("Crypto")

    def decrypt_iso(
        self,
        src_iso: Path,
        dest_iso: Path,
        dkey_hex: str,
        config: PipelineConfig,
        *,
        on_progress: Callable[[str], None] | None = None,
    ) -> None:
        _ = config
        try:
            from Crypto.Cipher import AES
        except ImportError as exc:
            raise Ps3DecryptError(
                "Pure-Python PS3 decryption requires `pycryptodome` (`pip install pycryptodome`)."
            ) from exc

        key_bytes = bytes.fromhex(dkey_hex)
        file_size = src_iso.stat().st_size
        total_sectors = file_size // SECTOR_SIZE

        with src_iso.open("rb") as src_fh:
            sector0 = src_fh.read(SECTOR_SIZE)
            enc_regions = parse_ps3_encrypted_regions(sector0, total_sectors)
            if not enc_regions:
                raise Ps3DecryptError(f"Could not parse valid PS3 encryption regions from `{src_iso.name}`.")

            dest_iso.parent.mkdir(parents=True, exist_ok=True)
            src_fh.seek(0)
            region_idx = 0
            last_reported_pct = -1

            with dest_iso.open("wb") as dst_fh:
                sector_num = 0
                while sector_num < total_sectors:
                    # Advance region cursor if past current encrypted range
                    while region_idx < len(enc_regions) and sector_num > enc_regions[region_idx][1]:
                        region_idx += 1

                    if region_idx < len(enc_regions):
                        enc_start, enc_end = enc_regions[region_idx]
                    else:
                        enc_start, enc_end = total_sectors, total_sectors

                    if sector_num < enc_start:
                        # Copy contiguous unencrypted sectors in large chunks (4 MiB)
                        plain_count = min(enc_start - sector_num, 2048)
                        chunk = src_fh.read(plain_count * SECTOR_SIZE)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                        sector_num += len(chunk) // SECTOR_SIZE
                    else:
                        # Decrypt encrypted sectors one 2048-byte sector at a time (per-sector IV)
                        batch_count = min(enc_end - sector_num + 1, 512)
                        raw_batch = src_fh.read(batch_count * SECTOR_SIZE)
                        if not raw_batch:
                            break
                        actual_sectors = len(raw_batch) // SECTOR_SIZE
                        out_buf = bytearray(actual_sectors * SECTOR_SIZE)
                        for offset_idx in range(actual_sectors):
                            cur_sec = sector_num + offset_idx
                            iv = struct.pack(">QQ", 0, cur_sec)
                            cipher = AES.new(key_bytes, AES.MODE_CBC, iv)
                            s_off = offset_idx * SECTOR_SIZE
                            out_buf[s_off : s_off + SECTOR_SIZE] = cipher.decrypt(
                                raw_batch[s_off : s_off + SECTOR_SIZE]
                            )
                        dst_fh.write(out_buf)
                        sector_num += actual_sectors

                    if total_sectors > 0:
                        pct = int((sector_num * 100) / total_sectors)
                        if pct >= last_reported_pct + 5 or pct == 100:
                            last_reported_pct = pct
                            msg = f"PS3Decrypt (python): {pct}% complete"
                            emit_stream_progress("PS3Decrypt", msg, float(pct))
                            if on_progress is not None:
                                on_progress(msg)

                # Preserve any trailing sub-sector bytes if present
                trailing = src_fh.read()
                if trailing:
                    dst_fh.write(trailing)


@functools.lru_cache(maxsize=16)
def _detect_native_ps3dec_flavor(exe_str: str, mtime_ns: int) -> str:
    """Probe `PS3Dec --version` to distinguish `redrrx` (`ps3decrs`) from `tonyp7/PS3Dec`."""
    _ = mtime_ns
    try:
        proc = run_capture([exe_str, "--version"], timeout=5.0)
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
        if "ps3decrs" in combined or "redrrx" in combined or "--dk" in combined:
            return "redrrx"
    except Exception:
        pass
    return "tonyp7"


def select_ps3_decrypt_backend(config: PipelineConfig) -> Ps3DecryptBackend:
    """Resolve the active `Ps3DecryptBackend` according to `config.conversion.ps3_decrypt_backend`."""
    pref = (config.conversion.ps3_decrypt_backend or "auto").strip().lower()
    tonyp7 = TonyP7Ps3DecBackend()
    redrrx = RedrrxPs3DecBackend()
    py_backend = PurePythonPs3DecBackend()

    if pref == "python":
        if not py_backend.is_available(config):
            raise Ps3DecryptError("`ps3_decrypt_backend = 'python'` requires `pycryptodome`.")
        return py_backend

    if pref == "tonyp7":
        if not tonyp7.is_available(config):
            raise Ps3DecryptError("`ps3_decrypt_backend = 'tonyp7'` selected, but `PS3Dec` binary was not found.")
        return tonyp7

    if pref == "redrrx":
        if not redrrx.is_available(config):
            raise Ps3DecryptError("`ps3_decrypt_backend = 'redrrx'` selected, but `ps3dec` binary was not found.")
        return redrrx

    # Auto mode: prefer native binary when installed, else fall back to pure Python
    exe = config.binaries.ps3dec
    if exe is not None and exe.is_file():
        try:
            flavor = _detect_native_ps3dec_flavor(str(exe.resolve()), exe.stat().st_mtime_ns)
        except OSError:
            flavor = "tonyp7"
        return redrrx if flavor == "redrrx" else tonyp7

    if py_backend.is_available(config):
        return py_backend

    raise Ps3DecryptError(
        "No PS3 decryption backend available. Install `PS3Dec` into `tools/ps3/` or install `pycryptodome`."
    )


def decrypt_ps3_iso(
    src_iso: Path,
    dest_iso: Path,
    dkey_hex: str,
    config: PipelineConfig,
    *,
    on_progress: Callable[[str], None] | None = None,
) -> str:
    """
    Decrypt `src_iso` into `dest_iso` using the configured backend, verify plaintext PS3
    headers (`LIC.DAT` / `EBOOT.BIN`), and return the backend name used.
    """
    cleaned_key = dkey_hex.strip().upper()
    if not _DKEY_HEX_RE.fullmatch(cleaned_key):
        raise Ps3DecryptError(f"Invalid PS3 `.dkey` format (expected 32 hex characters): {dkey_hex!r}")

    backend = select_ps3_decrypt_backend(config)
    try:
        backend.decrypt_iso(src_iso, dest_iso, cleaned_key, config, on_progress=on_progress)
    except Exception:
        dest_iso.unlink(missing_ok=True)
        raise

    if not verify_decrypted_ps3_iso(src_iso, dest_iso):
        dest_iso.unlink(missing_ok=True)
        raise Ps3KeyMismatchError(
            f"Disc key mismatch for `{src_iso.name}`: decrypted output failed `LIC.DAT` / `EBOOT.BIN` verification."
        )

    return backend.name


# ------------------------------------------------------------------------------
# Pure-Python ISO9660 -> JB Folder Extraction (`ps3_format = "jb"`)
# ------------------------------------------------------------------------------
def extract_ps3_iso_to_jb_folder(iso_path: Path, dest_dir: Path) -> Path:
    """
    Extract a decrypted PS3 ISO9660 image into a clean JB folder (`<dest_dir>/PS3_GAME/...`).
    Pure Python — streams files directly in 1 MiB chunks without external binaries.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    with iso_path.open("rb") as fh:
        reader = _RawIso2048Reader(fh)
        if not reader.has_iso9660_pvd:
            raise Ps3DecryptError(f"Cannot extract JB folder: `{iso_path.name}` has no valid ISO9660 PVD.")

        pvd = reader.read_sector(reader.pvd_lba)
        root_rec = pvd[156:190]
        root_lba = int.from_bytes(root_rec[2:6], "little")
        root_len = int.from_bytes(root_rec[10:14], "little")

        def _extract_dir(dir_lba: int, dir_len: int, out_dir: Path) -> None:
            out_dir.mkdir(parents=True, exist_ok=True)
            dir_bytes = reader.read_logical_bytes(dir_lba, min(dir_len, 4 * 1024 * 1024))
            entries = _parse_iso9660_dir_records(dir_bytes)
            for name, (extent_lba, data_len, flags) in entries.items():
                if not name or name in (".", "..") or "/" in name or "\\" in name:
                    continue
                target = out_dir / name
                if flags & 0x02:
                    _extract_dir(extent_lba, data_len, target)
                else:
                    fh.seek(extent_lba * SECTOR_SIZE)
                    remaining = data_len
                    with target.open("wb") as out_fh:
                        while remaining > 0:
                            chunk = fh.read(min(1024 * 1024, remaining))
                            if not chunk:
                                break
                            out_fh.write(chunk)
                            remaining -= len(chunk)

        _extract_dir(root_lba, root_len, dest_dir)
    return dest_dir
