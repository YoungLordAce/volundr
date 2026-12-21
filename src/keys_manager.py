"""
Console Key & License Database Manager for Völundr (GUI-free, pure Python).

Völundr NEVER bundles or downloads copyrighted console keys or license databases.
Instead, this module makes importing a user's own legally dumped files effortless:
  - Classifies & validates Switch (`prod.keys` / `keys.txt`), Nintendo 3DS
    (`aes_keys.txt`, `boot9.bin`, `seeddb.bin`), and PS Vita (`PSV_*.tsv`) files
  - Safely extracts recognized keys/TSVs from `.zip` bundles (with Zip-Slip checks)
  - Copies each file into its exact `tools/` destination (auto-syncing `prod.keys` -> `keys.txt`)
  - Scans standard local emulator folders (Eden, Citron, Sudachi, Yuzu, Ryujinx,
    Azahar, Citra, Lime3DS) for one-click auto-detection
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import zipfile

from src.archive_handler import ArchiveEntry, ArchiveError, list_archive_entries, validate_safe_entries
from src.constants import PS3_DKEY_EXTENSIONS, is_ignored_metadata_file, is_ignored_metadata_name
from src.models import PipelineConfig
from src.ps3_decrypt import is_valid_dkey_file, read_dkey_file
from src.runner import run_capture

# Canonical destinations inside `<project_root>/tools/`
SWITCH_KEYS_RELPATH = Path("tools/nscb/ztools/prod.keys")
SWITCH_KEYS_TXT_RELPATH = Path("tools/nscb/ztools/keys.txt")
CTR_AES_KEYS_RELPATH = Path("tools/3ds/aes_keys.txt")
CTR_BOOT9_RELPATH = Path("tools/3ds/boot9.bin")
CTR_SEEDDB_RELPATH = Path("tools/3ds/seeddb.bin")
PSVITA_TOOLS_RELDIR = Path("tools/psvita")
PS3_DKEYS_RELDIR = Path("tools/ps3/dkeys")

_SWITCH_KEY_LINE_RE = re.compile(r"^\s*[a-z0-9_]+\s*=\s*[0-9a-fA-F]{16,}\s*$", re.MULTILINE)
_CTR_KEY_LINE_RE = re.compile(r"^\s*(?:slot0x[0-9a-fA-F]{2}Key[XYN]?|common\d+|generator)\s*=", re.MULTILINE | re.IGNORECASE)
_PSV_TSV_NAME_RE = re.compile(r"^psv(?:_[a-z0-9]+)?\.tsv$", re.IGNORECASE)

KEY_KIND_SWITCH = "switch_keys"
KEY_KIND_CTR_KEYS = "ctr_keys"
KEY_KIND_CTR_SEEDDB = "ctr_seeddb"
KEY_KIND_PSVITA_TSV = "psvita_tsv"
KEY_KIND_PS3_DKEY = "ps3_dkey"


@dataclass(frozen=True, slots=True)
class ClassifiedKeyFile:
    """Result of identifying a candidate key or `.tsv` license file."""

    kind: str            # KEY_KIND_*
    source_path: Path
    dest_relpath: Path   # Relative to `project_root`
    label: str           # Human-readable label (e.g. "Switch prod.keys")


@dataclass(frozen=True, slots=True)
class ImportedKeyItem:
    """Record of a single successfully imported key or `.tsv` file."""

    kind: str
    source_name: str
    dest_path: Path
    label: str
    synced_extra: Path | None = None


@dataclass(frozen=True, slots=True)
class KeyImportResult:
    """Aggregate result of `import_key_files()`."""

    imported: tuple[ImportedKeyItem, ...] = ()
    skipped: tuple[tuple[str, str], ...] = ()   # (filename, reason)
    errors: tuple[tuple[str, str], ...] = ()    # (filename, error)


@dataclass(frozen=True, slots=True)
class DetectedEmulatorKey:
    """A key file discovered inside an existing local emulator installation."""

    emulator: str
    classified: ClassifiedKeyFile


@dataclass(frozen=True, slots=True)
class KeySlotStatus:
    """Plain-English readiness summary for one console key / license slot."""

    slot_id: str
    console: str
    file_hint: str
    installed: bool
    detail: str
    benefit: str
    file_filter: str
    state: str = "missing"      # "ready" | "partial" | "optional" | "missing"
    badge_text: str = "Missing"


PSVITA_CORE_TSVS: tuple[str, ...] = ("PSV_GAMES.tsv", "PSV_UPDATES.tsv", "PSV_DLCS.tsv")


# ------------------------------------------------------------------------------
# Classification & Validation
# ------------------------------------------------------------------------------
def _looks_like_switch_keys(file_path: Path) -> bool:
    try:
        raw = file_path.read_bytes()[:65536]
    except OSError:
        return False
    if b"\x00" in raw:
        return False
    text = raw.decode("utf-8", errors="ignore")
    # Distinguish from 3DS aes_keys.txt (which uses slot0x..KeyX/Y/N)
    if _CTR_KEY_LINE_RE.search(text) and "master_key_" not in text.lower():
        return False
    return len(_SWITCH_KEY_LINE_RE.findall(text)) >= 2


def _looks_like_ctr_aes_keys(file_path: Path) -> bool:
    try:
        raw = file_path.read_bytes()[:65536]
    except OSError:
        return False
    if b"\x00" in raw:
        return False
    text = raw.decode("utf-8", errors="ignore")
    return bool(_CTR_KEY_LINE_RE.search(text))


def _looks_like_boot9(file_path: Path) -> bool:
    try:
        size = file_path.stat().st_size
    except OSError:
        return False
    return size in (32768, 65536)


def _looks_like_seeddb(file_path: Path) -> bool:
    try:
        size = file_path.stat().st_size
        if size < 48 or (size - 16) % 32 != 0:
            return False
        with file_path.open("rb") as fh:
            hdr = fh.read(16)
        count = int.from_bytes(hdr[:4], "little")
        return 1 <= count <= (size - 16) // 32
    except OSError:
        return False


def _looks_like_psvita_tsv(file_path: Path) -> bool:
    try:
        with file_path.open("rb") as fh:
            first_line = fh.readline(4096)
    except OSError:
        return False
    if b"\t" not in first_line:
        return False
    header = first_line.decode("utf-8", errors="ignore").lower()
    return ("zrif" in header and ("title id" in header or "content id" in header)) or (
        _PSV_TSV_NAME_RE.match(file_path.name) is not None and "title id" in header
    )


def _looks_like_ps3_nopaystation_tsv(file_path: Path) -> bool:
    """Detect a NoPayStation PS3 `.tsv` (PSN `.pkg`/RAP table, not PS3 Redump disc `.dkey`s)."""
    if file_path.suffix.lower() != ".tsv":
        return False
    try:
        with file_path.open("rb") as fh:
            first_line = fh.readline(4096)
    except OSError:
        return False
    if b"\t" not in first_line:
        return False
    header = first_line.decode("utf-8", errors="ignore").lower()
    return "rap" in header and "zrif" not in header and ("title id" in header or "content id" in header)


def classify_key_or_tsv_file(file_path: Path) -> ClassifiedKeyFile | None:
    """
    Inspect `file_path` (filename + lightweight content validation) and return a
    `ClassifiedKeyFile` if it is a recognized Switch/3DS key or PS Vita `.tsv` license DB.
    Returns `None` for ROMs and unrelated files.
    """
    if not file_path.is_file():
        return None

    name_low = file_path.name.lower()
    if is_ignored_metadata_file(file_path):
        return None

    # 1. Nintendo Switch (`prod.keys` or NSCB `keys.txt`)
    if name_low in ("prod.keys", "keys.txt") and _looks_like_switch_keys(file_path):
        return ClassifiedKeyFile(
            kind=KEY_KIND_SWITCH,
            source_path=file_path,
            dest_relpath=SWITCH_KEYS_RELPATH,
            label="Nintendo Switch Keys (prod.keys)",
        )

    # 2. Nintendo 3DS (`boot9.bin` or `aes_keys.txt`)
    if name_low == "boot9.bin" and _looks_like_boot9(file_path):
        return ClassifiedKeyFile(
            kind=KEY_KIND_CTR_KEYS,
            source_path=file_path,
            dest_relpath=CTR_BOOT9_RELPATH,
            label="Nintendo 3DS Keys (boot9.bin)",
        )
    if name_low == "aes_keys.txt" and _looks_like_ctr_aes_keys(file_path):
        return ClassifiedKeyFile(
            kind=KEY_KIND_CTR_KEYS,
            source_path=file_path,
            dest_relpath=CTR_AES_KEYS_RELPATH,
            label="Nintendo 3DS Keys (aes_keys.txt)",
        )

    # 3. Nintendo 3DS eShop 9.6+ SeedCrypto (`seeddb.bin`)
    if name_low == "seeddb.bin" and _looks_like_seeddb(file_path):
        return ClassifiedKeyFile(
            kind=KEY_KIND_CTR_SEEDDB,
            source_path=file_path,
            dest_relpath=CTR_SEEDDB_RELPATH,
            label="Nintendo 3DS eShop Seeds (seeddb.bin)",
        )

    # 4. PS Vita NoPayStation `.tsv` license databases
    if file_path.suffix.lower() == ".tsv" and _looks_like_psvita_tsv(file_path):
        dest_name = file_path.name
        return ClassifiedKeyFile(
            kind=KEY_KIND_PSVITA_TSV,
            source_path=file_path,
            dest_relpath=PSVITA_TOOLS_RELDIR / dest_name,
            label=f"PS Vita License DB ({dest_name})",
        )

    # 5. PlayStation 3 Redump `.dkey` / `.key` disc keys (16 raw bytes or 32 hex chars) or `dkeys.txt` index
    if file_path.suffix.lower() in PS3_DKEY_EXTENSIONS and is_valid_dkey_file(file_path):
        dest_name = file_path.name
        return ClassifiedKeyFile(
            kind=KEY_KIND_PS3_DKEY,
            source_path=file_path,
            dest_relpath=PS3_DKEYS_RELDIR / dest_name,
            label=f"PS3 Disc Key ({dest_name})",
        )
    if name_low == "dkeys.txt" and _looks_like_ps3_dkeys_index(file_path):
        return ClassifiedKeyFile(
            kind=KEY_KIND_PS3_DKEY,
            source_path=file_path,
            dest_relpath=PS3_DKEYS_RELDIR / "dkeys.txt",
            label="PS3 Disc Keys Index (dkeys.txt)",
        )

    return None


_PS3_DKEY_HEX_LINE_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{32})(?![0-9a-fA-F])")


def _looks_like_ps3_dkeys_index(file_path: Path) -> bool:
    try:
        raw = file_path.read_bytes()[:65536]
    except OSError:
        return False
    if b"\x00" in raw:
        return False
    text = raw.decode("utf-8", errors="ignore")
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if _PS3_DKEY_HEX_LINE_RE.search(s):
            return True
    return False


def _parse_dkey_bytes(raw: bytes) -> str | None:
    """Decode raw 16-byte binary or 32-hex-char ASCII PS3 disc key bytes into 32 uppercase hex chars."""
    if len(raw) == 16:
        return raw.hex().upper()
    if len(raw) <= 512:
        try:
            text = raw.decode("utf-8", errors="strict").strip()
        except UnicodeDecodeError:
            return None
        compact = re.sub(r"[^0-9a-fA-F]", "", text)
        if len(compact) == 32 and len(text) <= 64:
            return compact.upper()
    return None


def _count_dkeys_index_entries(index_path: Path) -> int:
    if not index_path.is_file():
        return 0
    count = 0
    try:
        with index_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                s = line.strip()
                if s and not s.startswith("#") and _PS3_DKEY_HEX_LINE_RE.search(s):
                    count += 1
    except OSError:
        return 0
    return count


def _merge_ps3_keys_into_index(entries: dict[str, str], index_path: Path) -> int:
    """Merge `{stem: HEX32}` PS3 keys into `tools/ps3/dkeys/dkeys.txt` atomically. Returns total unique keys."""
    existing: dict[str, str] = {}
    if index_path.is_file():
        try:
            for line in index_path.read_text(encoding="utf-8", errors="replace").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                m = _PS3_DKEY_HEX_LINE_RE.search(s)
                if not m:
                    continue
                key_hex = m.group(1).upper()
                label = s[: m.start()].strip(" \t=:|,-") or key_hex
                existing[label] = key_hex
        except OSError:
            pass
    existing.update(entries)
    index_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = index_path.with_name(f".{index_path.name}.volundr.tmp")
    body = "".join(f"{name}\t{hex_key}\n" for name, hex_key in sorted(existing.items(), key=lambda kv: kv[0].lower()))
    try:
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, index_path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return len(existing)


_KEY_BUNDLE_ARCHIVE_EXTS: frozenset[str] = frozenset({".zip", ".7z", ".rar"})


def _find_seven_zip_bin(project_root: Path | None = None) -> Path | None:
    """
    Locate bundled `tools/7z/7zz` (or `7z`), a system `7zz`/`7z`/`7za` binary on PATH,
    or standard Windows 7-Zip installation directories (`C:\\Program Files\\7-Zip\\7z.exe`, etc.).
    """
    roots: list[Path] = []
    if project_root is not None:
        roots.append(project_root.resolve())
    repo_root = Path(__file__).resolve().parent.parent
    if repo_root not in roots:
        roots.append(repo_root)
    for root in roots:
        for rel in (
            "tools/7z/7zz.exe",
            "tools/7z/7zz",
            "tools/7z/7z.exe",
            "tools/7z/7z",
            "tools/7z/7za.exe",
            "tools/7z/7za",
        ):
            cand = root / rel
            if cand.is_file():
                return cand
    for name in ("7zz", "7z", "7za"):
        found = shutil.which(name)
        if found:
            return Path(found)

    # Standard Windows 7-Zip install locations (7-Zip's Windows installer does not add to PATH)
    win_dirs: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        val = os.environ.get(env_key)
        if val:
            win_dirs.append(Path(val) / "7-Zip")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        win_dirs.append(Path(local_app) / "Programs" / "7-Zip")
    if os.name == "nt":
        win_dirs.extend([Path(r"C:\Program Files\7-Zip"), Path(r"C:\Program Files (x86)\7-Zip")])

    seen_dirs: set[Path] = set()
    for d in win_dirs:
        if d in seen_dirs:
            continue
        seen_dirs.add(d)
        for exe_name in ("7zz.exe", "7z.exe", "7za.exe"):
            cand = d / exe_name
            if cand.is_file():
                return cand
    return None


def _are_key_only_archive_entries(entries: list[tuple[str, int]]) -> bool:
    """Return True if `(path, size)` archive file entries look solely like console key/TSV files."""
    if not entries:
        return False

    recognized_names = {"prod.keys", "keys.txt", "boot9.bin", "aes_keys.txt", "seeddb.bin", "dkeys.txt"}
    # Bulk Redump PS3 Keys `.zip`/`.7z`/`.rar` packs contain thousands of 16-byte `.key`/`.dkey` files
    all_ps3_keys = all(
        PurePosixPath(path).name.lower().endswith((".dkey", ".key", ".txt", ".md", ".url", ".nfo"))
        and size <= 512
        for path, size in entries
    ) and any(
        PurePosixPath(path).name.lower().endswith((".dkey", ".key"))
        for path, _size in entries
    )
    if all_ps3_keys and len(entries) <= 25000:
        return True

    if len(entries) > 25:
        return False

    found_key_like = False
    for path, _size in entries:
        leaf = PurePosixPath(path).name.lower()
        if leaf in recognized_names or leaf.endswith((".tsv", ".dkey", ".key")):
            found_key_like = True
        elif leaf.endswith((".txt", ".md", ".url", ".nfo")):
            continue  # Readme/notes alongside keys are fine
        else:
            return False
    return found_key_like


def _is_key_only_zip(zip_path: Path) -> bool:
    """
    Return True if `zip_path` is a `.zip` archive whose meaningful entries look solely
    like recognized console key/TSV filenames (so dropping e.g. `3ds_keys.zip` into `drop/`
    auto-installs keys without ever intercepting a ROM `.zip`).
    """
    if not zip_path.is_file() or zip_path.suffix.lower() != ".zip":
        return False
    try:
        if zip_path.stat().st_size > 32 * 1024 * 1024:
            return False  # Key/TSV bundles are tiny; never peek multi-GB ROM zips here
        with zipfile.ZipFile(zip_path, "r") as zf:
            entries = [
                (info.filename, info.file_size)
                for info in zf.infolist()
                if not info.is_dir()
                and not is_ignored_metadata_name(PurePosixPath(info.filename).name)
                and not info.filename.startswith("__MACOSX/")
            ]
    except (OSError, zipfile.BadZipFile):
        return False

    return _are_key_only_archive_entries(entries)


def _is_key_only_7z_or_rar(archive_path: Path, seven_zip_bin: Path | None = None) -> bool:
    """Return True if a small `.7z`/`.rar` archive contains solely console key/TSV files."""
    if not archive_path.is_file() or archive_path.suffix.lower() not in (".7z", ".rar"):
        return False
    try:
        if archive_path.stat().st_size > 32 * 1024 * 1024:
            return False
    except OSError:
        return False
    sz_bin = seven_zip_bin or _find_seven_zip_bin()
    if sz_bin is None:
        return False
    try:
        raw_entries = list_archive_entries(archive_path, sz_bin)
    except ArchiveError:
        return False
    entries = [
        (e.path, e.size)
        for e in raw_entries
        if not e.is_dir
        and not is_ignored_metadata_name(PurePosixPath(e.path).name)
        and not e.path.startswith("__MACOSX/")
    ]
    return _are_key_only_archive_entries(entries)


def is_recognized_key_or_tsv_drop(path: Path, seven_zip_bin: Path | None = None) -> bool:
    """
    Fast check used by `router.py` / `watcher.py` to detect when a user drops a console key,
    `.tsv` license DB, or small key-only `.zip`/`.7z`/`.rar` bundle directly into `drop/`.
    """
    if not path.is_file():
        return False
    if classify_key_or_tsv_file(path) is not None:
        return True
    ext = path.suffix.lower()
    if ext == ".zip":
        return _is_key_only_zip(path)
    if ext in (".7z", ".rar"):
        return _is_key_only_7z_or_rar(path, seven_zip_bin=seven_zip_bin)
    return False


# ------------------------------------------------------------------------------
# Safe Importer (Loose Files + `.zip` Bundles)
# ------------------------------------------------------------------------------
def _atomic_copy_key_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.volundr.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def _install_classified(classified: ClassifiedKeyFile, project_root: Path) -> ImportedKeyItem:
    dest_path = (project_root / classified.dest_relpath).resolve()
    _atomic_copy_key_file(classified.source_path, dest_path)

    synced_extra: Path | None = None
    if classified.kind == KEY_KIND_SWITCH:
        keys_txt = (project_root / SWITCH_KEYS_TXT_RELPATH).resolve()
        if keys_txt != dest_path:
            _atomic_copy_key_file(classified.source_path, keys_txt)
            synced_extra = keys_txt

    return ImportedKeyItem(
        kind=classified.kind,
        source_name=classified.source_path.name,
        dest_path=dest_path,
        label=classified.label,
        synced_extra=synced_extra,
    )


def _extract_safe_zip_for_keys(zip_path: Path, extract_dir: Path) -> list[Path]:
    extracted: list[Path] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        entries = tuple(
            ArchiveEntry(
                path=info.filename.replace("\\", "/"),
                size=info.file_size,
                is_dir=info.is_dir(),
            )
            for info in zf.infolist()
            if info.filename.strip("/")
        )
        validate_safe_entries(entries, extract_dir)
        for info in zf.infolist():
            if info.is_dir():
                continue
            norm = info.filename.replace("\\", "/").strip("/")
            if not norm or norm.startswith("__MACOSX/"):
                continue
            parts = tuple(
                re.sub(r'[<>:"|?*]', "_", p).rstrip(" .") or "_"
                for p in PurePosixPath(norm).parts
            )
            out_path = extract_dir / Path(*parts)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as fin, out_path.open("wb") as fout:
                shutil.copyfileobj(fin, fout, length=262144)
            extracted.append(out_path)
    return extracted


def _extract_safe_7z_for_keys(archive_path: Path, extract_dir: Path, seven_zip_bin: Path) -> list[Path]:
    entries = list_archive_entries(archive_path, seven_zip_bin)
    validate_safe_entries(entries, extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(seven_zip_bin),
        "x",
        "-y",
        "-sccUTF-8",
        f"-o{extract_dir}",
        str(archive_path),
    ]
    proc = run_capture(cmd, timeout=180.0)
    if proc.returncode != 0:
        detail = ((proc.stderr if isinstance(proc.stderr, str) else "") or (proc.stdout if isinstance(proc.stdout, str) else "")).strip()
        raise ArchiveError(f"`7z x` failed on `{archive_path.name}` (exit {proc.returncode}): {detail}")
    return [
        f for f in sorted(extract_dir.rglob("*"))
        if f.is_file()
        and not is_ignored_metadata_file(f)
        and "__MACOSX" not in f.relative_to(extract_dir).parts
    ]


def import_key_files(
    paths: list[Path],
    project_root: Path,
    *,
    seven_zip_bin: Path | None = None,
) -> KeyImportResult:
    """
    Validate and import any mix of loose key/TSV files and `.zip`/`.7z`/`.rar` bundles into
    `<project_root>/tools/`, auto-syncing `prod.keys` -> `keys.txt` for Switch and consolidating
    bulk Redump PS3 `.dkey`/`.key` packs into `tools/ps3/dkeys/dkeys.txt`.
    """
    root = project_root.resolve()
    imported: list[ImportedKeyItem] = []
    skipped: list[tuple[str, str]] = []
    errors: list[tuple[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="volundr_keyimport_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        candidates: list[tuple[Path, str]] = []  # (path_on_disk, display_source_name)

        for arc_idx, raw_p in enumerate(paths):
            p = raw_p.expanduser().resolve()
            if not p.is_file():
                errors.append((raw_p.name, "File does not exist"))
                continue
            ext = p.suffix.lower()
            if ext == ".zip":
                # Fast path: bulk Redump PS3 Keys `.zip` (e.g. 4,460 `.key`/`.dkey` files) ->
                # consolidate directly in memory into `tools/ps3/dkeys/dkeys.txt` in one atomic write!
                bulk_ps3_keys: dict[str, str] = {}
                try:
                    with zipfile.ZipFile(p, "r") as zf:
                        infos = [
                            info for info in zf.infolist()
                            if not info.is_dir()
                            and not info.filename.startswith("__MACOSX/")
                            and not is_ignored_metadata_name(PurePosixPath(info.filename).name)
                        ]
                        key_infos = [
                            info for info in infos
                            if PurePosixPath(info.filename).suffix.lower() in PS3_DKEY_EXTENSIONS
                            and info.file_size <= 512
                        ]
                        if len(key_infos) >= 10:
                            for info in key_infos:
                                key_hex = _parse_dkey_bytes(zf.read(info))
                                if key_hex:
                                    stem = PurePosixPath(info.filename).stem.strip()
                                    if stem:
                                        bulk_ps3_keys[stem] = key_hex
                except (zipfile.BadZipFile, OSError) as exc:
                    errors.append((p.name, f"Could not read zip: {exc}"))
                    continue

                if bulk_ps3_keys:
                    try:
                        dkeys_txt = (root / PS3_DKEYS_RELDIR / "dkeys.txt").resolve()
                        _merge_ps3_keys_into_index(bulk_ps3_keys, dkeys_txt)
                        imported.append(
                            ImportedKeyItem(
                                kind=KEY_KIND_PS3_DKEY,
                                source_name=p.name,
                                dest_path=dkeys_txt,
                                label=f"PS3 Redump Disc Keys ({len(bulk_ps3_keys):,} keys -> dkeys.txt)",
                            )
                        )
                    except OSError as exc:
                        errors.append((p.name, f"Failed writing PS3 dkeys.txt: {exc}"))
                    continue

                sub = tmp_root / f"arc_{arc_idx}"
                sub.mkdir(parents=True, exist_ok=True)
                try:
                    extracted = _extract_safe_zip_for_keys(p, sub)
                except (ArchiveError, zipfile.BadZipFile, OSError) as exc:
                    errors.append((p.name, f"Could not read zip: {exc}"))
                    continue
                found_any = False
                for inner in extracted:
                    if classify_key_or_tsv_file(inner) is not None:
                        candidates.append((inner, f"{p.name}/{inner.name}"))
                        found_any = True
                if not found_any:
                    skipped.append((p.name, "No recognized console key, PSV_*.tsv, or PS3 .dkey/.key files found inside archive"))
            elif ext in (".7z", ".rar"):
                sz_bin = seven_zip_bin or _find_seven_zip_bin(root)
                if sz_bin is None:
                    errors.append((p.name, f"7z binary not found; cannot extract `{ext}` key bundle"))
                    continue
                sub = tmp_root / f"arc_{arc_idx}"
                try:
                    extracted = _extract_safe_7z_for_keys(p, sub, sz_bin)
                except (ArchiveError, OSError) as exc:
                    errors.append((p.name, f"Could not read {ext} archive: {exc}"))
                    continue

                key_files = [
                    f for f in extracted
                    if f.suffix.lower() in PS3_DKEY_EXTENSIONS
                    and f.stat().st_size <= 512
                ]
                bulk_ps3_keys = {}
                if len(key_files) >= 10:
                    for kf in key_files:
                        try:
                            key_hex = _parse_dkey_bytes(kf.read_bytes())
                        except OSError:
                            key_hex = None
                        if key_hex:
                            stem = kf.stem.strip()
                            if stem:
                                bulk_ps3_keys[stem] = key_hex

                found_any = False
                if bulk_ps3_keys:
                    try:
                        dkeys_txt = (root / PS3_DKEYS_RELDIR / "dkeys.txt").resolve()
                        _merge_ps3_keys_into_index(bulk_ps3_keys, dkeys_txt)
                        imported.append(
                            ImportedKeyItem(
                                kind=KEY_KIND_PS3_DKEY,
                                source_name=p.name,
                                dest_path=dkeys_txt,
                                label=f"PS3 Redump Disc Keys ({len(bulk_ps3_keys):,} keys -> dkeys.txt)",
                            )
                        )
                        found_any = True
                    except OSError as exc:
                        errors.append((p.name, f"Failed writing PS3 dkeys.txt: {exc}"))

                key_file_set = set(key_files) if bulk_ps3_keys else set()
                for inner in extracted:
                    if inner in key_file_set:
                        continue
                    if classify_key_or_tsv_file(inner) is not None:
                        candidates.append((inner, f"{p.name}/{inner.name}"))
                        found_any = True
                if not found_any:
                    skipped.append((p.name, f"No recognized console key, PSV_*.tsv, or PS3 .dkey/.key files found inside {ext} archive"))
            else:
                candidates.append((p, p.name))

        # Bulk loose `.dkey`/`.key` consolidation (e.g. user extracted a Redump pack and selected all files)
        loose_ps3_cands = [
            (cand_path, display_name)
            for cand_path, display_name in candidates
            if cand_path.suffix.lower() in PS3_DKEY_EXTENSIONS and is_valid_dkey_file(cand_path)
        ]
        bulk_loose_set: set[Path] = set()
        if len(loose_ps3_cands) >= 10:
            bulk_loose_keys: dict[str, str] = {}
            for cand_path, _ in loose_ps3_cands:
                key_hex = read_dkey_file(cand_path)
                if key_hex:
                    stem = cand_path.stem.strip()
                    if stem:
                        bulk_loose_keys[stem] = key_hex
                        bulk_loose_set.add(cand_path)
            if bulk_loose_keys:
                try:
                    dkeys_txt = (root / PS3_DKEYS_RELDIR / "dkeys.txt").resolve()
                    _merge_ps3_keys_into_index(bulk_loose_keys, dkeys_txt)
                    imported.append(
                        ImportedKeyItem(
                            kind=KEY_KIND_PS3_DKEY,
                            source_name=f"{len(bulk_loose_keys):,} .dkey/.key files",
                            dest_path=dkeys_txt,
                            label=f"PS3 Redump Disc Keys ({len(bulk_loose_keys):,} keys -> dkeys.txt)",
                        )
                    )
                except OSError as exc:
                    errors.append(("dkeys.txt", f"Failed writing PS3 dkeys.txt: {exc}"))
                    bulk_loose_set.clear()

        for cand_path, display_name in candidates:
            if cand_path in bulk_loose_set:
                continue
            classified = classify_key_or_tsv_file(cand_path)
            if classified is None:
                if _looks_like_ps3_nopaystation_tsv(cand_path):
                    skipped.append((
                        display_name,
                        "PS3 NoPayStation .tsv (PSN RAP database) is not used for PS3 Redump ISO decryption — import Redump PS3 Disc Keys (.dkey/.key/.zip/.7z/.rar or dkeys.txt) instead.",
                    ))
                else:
                    skipped.append((
                        display_name,
                        "Not a recognized key or license file (expected prod.keys, aes_keys.txt, boot9.bin, seeddb.bin, PSV_*.tsv, or PS3 .dkey/.key/dkeys.txt)",
                    ))
                continue
            try:
                item = _install_classified(classified, root)
                imported.append(
                    ImportedKeyItem(
                        kind=item.kind,
                        source_name=display_name,
                        dest_path=item.dest_path,
                        label=item.label,
                        synced_extra=item.synced_extra,
                    )
                )
            except OSError as exc:
                errors.append((display_name, f"Failed writing to tools/: {exc}"))

    return KeyImportResult(
        imported=tuple(imported),
        skipped=tuple(skipped),
        errors=tuple(errors),
    )


# ------------------------------------------------------------------------------
# One-Click Local Emulator Key Auto-Detection
# ------------------------------------------------------------------------------
def _default_emulator_search_roots() -> list[tuple[str, Path]]:
    """Return standard read-only local emulator key/sysdata folders for Windows & Linux (native + Flatpak)."""
    home = Path.home()
    appdata_env = os.environ.get("APPDATA")
    appdata = Path(appdata_env) if appdata_env else (home / "AppData" / "Roaming")
    xdg_data = Path(os.environ.get("XDG_DATA_HOME", str(home / ".local" / "share")))
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config")))
    flatpak_root = home / ".var" / "app"

    return [
        # Switch emulators (Windows + native Linux + Flatpak)
        ("Switch (~/.switch)", home / ".switch"),
        ("Eden", appdata / "eden" / "keys"),
        ("Citron", appdata / "citron" / "keys"),
        ("Sudachi", appdata / "sudachi" / "keys"),
        ("Yuzu", appdata / "yuzu" / "keys"),
        ("Ryujinx", appdata / "Ryujinx" / "system"),
        ("Eden (Linux)", xdg_data / "eden" / "keys"),
        ("Citron (Linux)", xdg_data / "citron" / "keys"),
        ("Sudachi (Linux)", xdg_data / "sudachi" / "keys"),
        ("Yuzu (Linux)", xdg_data / "yuzu" / "keys"),
        ("Ryujinx (Linux)", xdg_config / "Ryujinx" / "system"),
        ("Eden (Flatpak)", flatpak_root / "dev.eden_emu.eden" / "data" / "eden" / "keys"),
        ("Citron (Flatpak)", flatpak_root / "org.citron_emu.citron" / "data" / "citron" / "keys"),
        ("Sudachi (Flatpak)", flatpak_root / "org.sudachi_emu.sudachi" / "data" / "sudachi" / "keys"),
        ("Yuzu (Flatpak)", flatpak_root / "org.yuzu_emu.yuzu" / "data" / "yuzu" / "keys"),
        ("Ryujinx (Flatpak)", flatpak_root / "org.ryujinx.Ryujinx" / "config" / "Ryujinx" / "system"),
        (
            "Ryujinx / GreemDev (Flatpak)",
            flatpak_root / "io.github.ryubing.Ryujinx" / "config" / "Ryujinx" / "system",
        ),
        # 3DS emulators (Windows + native Linux + Flatpak)
        ("Azahar", appdata / "Azahar" / "sysdata"),
        ("Citra", appdata / "Citra" / "sysdata"),
        ("Lime3DS", appdata / "Lime3DS" / "sysdata"),
        ("3DS (~/.3ds)", home / ".3ds"),
        ("Azahar (Linux)", xdg_data / "azahar-emu" / "sysdata"),
        ("Citra (Linux)", xdg_data / "citra-emu" / "sysdata"),
        ("Lime3DS (Linux)", xdg_data / "lime3ds-emu" / "sysdata"),
        ("Azahar (Flatpak)", flatpak_root / "org.azahar_emu.Azahar" / "data" / "azahar-emu" / "sysdata"),
        ("Citra (Flatpak)", flatpak_root / "org.citra_emu.citra" / "data" / "citra-emu" / "sysdata"),
        ("Lime3DS (Flatpak)", flatpak_root / "io.github.lime3ds.Lime3DS" / "data" / "lime3ds-emu" / "sysdata"),
    ]


def detect_emulator_keys(
    project_root: Path,
    *,
    search_roots: list[tuple[str, Path]] | None = None,
    include_already_installed: bool = False,
) -> list[DetectedEmulatorKey]:
    """
    Scan standard local emulator directories for valid Switch `prod.keys` and 3DS
    `aes_keys.txt` / `boot9.bin` / `seeddb.bin` files that can be imported into `tools/`.
    """
    root = project_root.resolve()
    roots = search_roots if search_roots is not None else _default_emulator_search_roots()

    already_have_kinds: set[str] = set()
    if not include_already_installed:
        if (root / SWITCH_KEYS_RELPATH).is_file() or (root / SWITCH_KEYS_TXT_RELPATH).is_file():
            already_have_kinds.add(KEY_KIND_SWITCH)
        if (root / CTR_AES_KEYS_RELPATH).is_file() or (root / CTR_BOOT9_RELPATH).is_file():
            already_have_kinds.add(KEY_KIND_CTR_KEYS)
        if (root / CTR_SEEDDB_RELPATH).is_file():
            already_have_kinds.add(KEY_KIND_CTR_SEEDDB)

    found_kinds: set[str] = set(already_have_kinds)
    detected: list[DetectedEmulatorKey] = []
    candidate_names = ("prod.keys", "boot9.bin", "aes_keys.txt", "seeddb.bin")

    for emu_name, folder in roots:
        if not folder.is_dir():
            continue
        for fname in candidate_names:
            cand = folder / fname
            if not cand.is_file():
                continue
            classified = classify_key_or_tsv_file(cand)
            if classified is None or classified.kind in found_kinds:
                continue
            found_kinds.add(classified.kind)
            detected.append(DetectedEmulatorKey(emulator=emu_name, classified=classified))

    return detected


# ------------------------------------------------------------------------------
# Plain-English Slot Status Summary
# ------------------------------------------------------------------------------
def get_key_slot_statuses(config: PipelineConfig) -> tuple[KeySlotStatus, ...]:
    """Return user-friendly status entries for the 4 optional console key/TSV slots."""
    root = config.paths.project_root

    sw_path = config.binaries.squirrel_keys
    ctr_path = config.binaries.ctr_keys
    seed_path = config.binaries.ctr_seeddb

    # Evaluate 3DS key completeness (`boot9.bin` has all slots; partial `aes_keys.txt` lacks eShop `.cia` keys)
    from src.ctr_decrypt import CtrDecryptionError, _resolve_boot9_path, load_ctr_keys

    boot9_path = _resolve_boot9_path(config)
    if boot9_path is not None:
        ctr_state = "ready"
        ctr_badge = "Ready ✓"
        ctr_detail = f"Ready ({boot9_path.name})"
        ctr_installed = True
    elif ctr_path is not None and ctr_path.is_file():
        ctr_installed = True
        try:
            loaded_ctr = load_ctr_keys(ctr_path)
            if loaded_ctr.can_decrypt_cia_tickets:
                ctr_state = "ready"
                ctr_badge = "Ready ✓"
                ctr_detail = f"Ready ({ctr_path.name})"
            else:
                ctr_state = "partial"
                ctr_badge = "Partial (.3ds only)"
                ctr_detail = f"{ctr_path.name} lacks eShop .cia keys — import boot9.bin instead"
        except CtrDecryptionError:
            ctr_state = "partial"
            ctr_badge = "Partial"
            ctr_detail = f"Unrecognized format in {ctr_path.name} — import boot9.bin instead"
    else:
        ctr_state = "optional"
        ctr_badge = "Optional"
        ctr_detail = "Not imported yet"
        ctr_installed = False
    vita_dir = root / PSVITA_TOOLS_RELDIR
    tsv_files = sorted(vita_dir.glob("*.tsv")) if vita_dir.is_dir() else []
    tsv_lower_map = {p.name.lower(): p.name for p in tsv_files}

    found_core = [tsv_lower_map[name.lower()] for name in PSVITA_CORE_TSVS if name.lower() in tsv_lower_map]
    missing_core = [name for name in PSVITA_CORE_TSVS if name.lower() not in tsv_lower_map]

    if len(found_core) == len(PSVITA_CORE_TSVS):
        vita_state = "ready"
        vita_badge = "Ready ✓"
        vita_detail = f"All 3 core TSVs ({', '.join(found_core)})"
        vita_installed = True
    elif found_core or tsv_files:
        vita_state = "partial"
        vita_badge = f"Partial ({len(found_core)}/3)" if found_core else "Partial"
        present_names = ", ".join(p.name for p in tsv_files)
        miss_note = f" — missing {', '.join(missing_core)}" if missing_core else ""
        vita_detail = f"Found {present_names}{miss_note}"
        vita_installed = True
    else:
        vita_state = "optional"
        vita_badge = "Optional"
        vita_detail = "Not imported yet"
        vita_installed = False

    ps3_dkeys_dir = root / PS3_DKEYS_RELDIR
    ps3_dkey_files = (
        [p for p in ps3_dkeys_dir.iterdir() if p.is_file() and p.suffix.lower() in PS3_DKEY_EXTENSIONS]
        if ps3_dkeys_dir.is_dir()
        else []
    )
    ps3_idx_paths = (root / "tools" / "ps3" / "dkeys.txt", ps3_dkeys_dir / "dkeys.txt")
    ps3_index_count = sum(_count_dkeys_index_entries(p) for p in ps3_idx_paths if p.is_file())
    ps3_index_exists = any(p.is_file() for p in ps3_idx_paths)
    ps3_key_count = len(ps3_dkey_files)
    total_ps3_keys = ps3_key_count + ps3_index_count
    if ps3_key_count > 0 or ps3_index_exists:
        ps3_installed = True
        ps3_state = "ready"
        if total_ps3_keys > 0:
            ps3_badge = f"Ready ({total_ps3_keys:,} {'key' if total_ps3_keys == 1 else 'keys'}) ✓"
            if ps3_key_count > 0 and ps3_index_count > 0:
                ps3_detail = f"{ps3_key_count:,} key file(s) + {ps3_index_count:,} keys in dkeys.txt"
            elif ps3_index_count > 0:
                ps3_detail = f"{ps3_index_count:,} Redump disc keys in tools/ps3/dkeys/dkeys.txt"
            else:
                ps3_detail = f"{ps3_key_count:,} key file(s) installed in tools/ps3/dkeys/"
        else:
            ps3_badge = "Ready (dkeys.txt) ✓"
            ps3_detail = "Consolidated dkeys.txt key index installed"
    else:
        ps3_installed = False
        ps3_state = "optional"
        ps3_badge = "Optional"
        ps3_detail = "Not imported yet (drop Redump PS3 Keys .zip/.7z/.rar, .dkey/.key files, or dkeys.txt)"

    return (
        KeySlotStatus(
            slot_id=KEY_KIND_SWITCH,
            console="Nintendo Switch",
            file_hint="prod.keys",
            installed=sw_path is not None,
            detail=f"Ready ({sw_path.name})" if sw_path else "Not imported yet",
            benefit="Merges Base Game + Updates + DLC into one clean .xci when dropped together.",
            file_filter="Switch Keys (prod.keys keys.txt *.zip *.7z *.rar);;All Files (*)",
            state="ready" if sw_path is not None else "missing",
            badge_text="Ready ✓" if sw_path is not None else "Missing",
        ),
        KeySlotStatus(
            slot_id=KEY_KIND_CTR_KEYS,
            console="Nintendo 3DS",
            file_hint="boot9.bin (recommended)",
            installed=ctr_installed,
            detail=ctr_detail,
            benefit="Decrypts encrypted .3ds & eShop .cia games (boot9.bin covers all keys; decrypted .3ds/.cci work without keys).",
            file_filter="3DS Keys (boot9.bin aes_keys.txt *.zip *.7z *.rar);;All Files (*)",
            state=ctr_state,
            badge_text=ctr_badge,
        ),
        KeySlotStatus(
            slot_id=KEY_KIND_CTR_SEEDDB,
            console="Nintendo 3DS (Newer eShop)",
            file_hint="seeddb.bin",
            installed=seed_path is not None,
            detail=f"Ready ({seed_path.name})" if seed_path else "Not imported yet",
            benefit="Only needed for newer (9.6+) encrypted eShop .cia games to convert to .cci.",
            file_filter="3DS SeedDB (seeddb.bin *.zip *.7z *.rar);;All Files (*)",
            state="ready" if seed_path is not None else "optional",
            badge_text="Ready ✓" if seed_path is not None else "Optional",
        ),
        KeySlotStatus(
            slot_id=KEY_KIND_PSVITA_TSV,
            console="PlayStation Vita",
            file_hint="PSV_GAMES / UPDATES / DLCS .tsv",
            installed=vita_installed,
            detail=vita_detail,
            benefit="Only needed for raw .pkg files without work.bin (.vpk & NoNpDrm .zip work without .tsv).",
            file_filter="PS Vita License DB (*.tsv *.zip *.7z *.rar);;All Files (*)",
            state=vita_state,
            badge_text=vita_badge,
        ),
        KeySlotStatus(
            slot_id=KEY_KIND_PS3_DKEY,
            console="PlayStation 3",
            file_hint="*.dkey / *.key / Redump Keys .zip/.7z/.rar",
            installed=ps3_installed,
            detail=ps3_detail,
            benefit="Decrypts encrypted Redump PS3 .iso images into emulator-ready .iso, JB folder, or .chd (decrypted ISOs & JB folders work without keys).",
            file_filter="PS3 Disc Keys (*.dkey *.key dkeys.txt *.zip *.7z *.rar);;All Files (*)",
            state=ps3_state,
            badge_text=ps3_badge,
        ),
    )
