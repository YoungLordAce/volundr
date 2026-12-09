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

from src.archive_handler import ArchiveEntry, ArchiveError, validate_safe_entries
from src.constants import PS3_DKEY_EXTENSIONS, is_ignored_metadata_file, is_ignored_metadata_name
from src.models import PipelineConfig
from src.ps3_decrypt import is_valid_dkey_file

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

    # 5. PlayStation 3 Redump `.dkey` disc keys (16 raw bytes or 32 hex chars)
    if file_path.suffix.lower() == ".dkey" and is_valid_dkey_file(file_path):
        dest_name = file_path.name
        return ClassifiedKeyFile(
            kind=KEY_KIND_PS3_DKEY,
            source_path=file_path,
            dest_relpath=PS3_DKEYS_RELDIR / dest_name,
            label=f"PS3 Disc Key ({dest_name})",
        )

    return None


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
            file_infos = [
                info for info in zf.infolist()
                if not info.is_dir()
                and not is_ignored_metadata_name(PurePosixPath(info.filename).name)
                and not info.filename.startswith("__MACOSX/")
            ]
    except (OSError, zipfile.BadZipFile):
        return False

    if not file_infos or len(file_infos) > 25:
        return False

    recognized_names = {"prod.keys", "keys.txt", "boot9.bin", "aes_keys.txt", "seeddb.bin"}
    found_key_like = False
    for info in file_infos:
        leaf = PurePosixPath(info.filename).name.lower()
        if leaf in recognized_names or leaf.endswith((".tsv", ".dkey")):
            found_key_like = True
        elif leaf.endswith((".txt", ".md", ".url", ".nfo")):
            continue  # Readme/notes alongside keys are fine
        else:
            return False
    return found_key_like


def is_recognized_key_or_tsv_drop(path: Path) -> bool:
    """
    Fast check used by `router.py` / `watcher.py` to detect when a user drops a console key,
    `.tsv` license DB, or small key-only `.zip` bundle directly into `drop/`.
    """
    if not path.is_file():
        return False
    if classify_key_or_tsv_file(path) is not None:
        return True
    if path.suffix.lower() == ".zip":
        return _is_key_only_zip(path)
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


def import_key_files(paths: list[Path], project_root: Path) -> KeyImportResult:
    """
    Validate and import any mix of loose key/TSV files and `.zip` bundles into
    `<project_root>/tools/`, auto-syncing `prod.keys` -> `keys.txt` for Switch.
    """
    root = project_root.resolve()
    imported: list[ImportedKeyItem] = []
    skipped: list[tuple[str, str]] = []
    errors: list[tuple[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="volundr_keyimport_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        candidates: list[tuple[Path, str]] = []  # (path_on_disk, display_source_name)

        for raw_p in paths:
            p = raw_p.expanduser().resolve()
            if not p.is_file():
                errors.append((raw_p.name, "File does not exist"))
                continue
            if p.suffix.lower() == ".zip":
                sub = tmp_root / f"arc_{len(candidates)}"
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
                    skipped.append((p.name, "No recognized key or PSV_*.tsv files found inside zip"))
            else:
                candidates.append((p, p.name))

        for cand_path, display_name in candidates:
            classified = classify_key_or_tsv_file(cand_path)
            if classified is None:
                skipped.append((
                    display_name,
                    "Not a recognized key or PS Vita .tsv file (expected prod.keys, aes_keys.txt, boot9.bin, seeddb.bin, or PSV_*.tsv)",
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
    ps3_index_exists = (root / "tools" / "ps3" / "dkeys.txt").is_file() or (ps3_dkeys_dir / "dkeys.txt").is_file()
    ps3_key_count = len(ps3_dkey_files)
    if ps3_key_count > 0 or ps3_index_exists:
        ps3_installed = True
        ps3_state = "ready"
        if ps3_key_count > 0 and ps3_index_exists:
            ps3_badge = f"Ready ({ps3_key_count} keys + index) ✓"
            ps3_detail = f"{ps3_key_count} .dkey file(s) + dkeys.txt in tools/ps3/dkeys/"
        elif ps3_key_count > 0:
            ps3_badge = f"Ready ({ps3_key_count} {'key' if ps3_key_count == 1 else 'keys'}) ✓"
            ps3_detail = f"{ps3_key_count} .dkey file(s) installed in tools/ps3/dkeys/"
        else:
            ps3_badge = "Ready (dkeys.txt) ✓"
            ps3_detail = "Consolidated dkeys.txt key index installed"
    else:
        ps3_installed = False
        ps3_state = "optional"
        ps3_badge = "Optional"
        ps3_detail = "Not imported yet (drop .dkey files alongside ISOs or import here)"

    return (
        KeySlotStatus(
            slot_id=KEY_KIND_SWITCH,
            console="Nintendo Switch",
            file_hint="prod.keys",
            installed=sw_path is not None,
            detail=f"Ready ({sw_path.name})" if sw_path else "Not imported yet",
            benefit="Merges Base Game + Updates + DLC into one clean .xci when dropped together.",
            file_filter="Switch Keys (prod.keys keys.txt *.zip);;All Files (*)",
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
            file_filter="3DS Keys (boot9.bin aes_keys.txt *.zip);;All Files (*)",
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
            file_filter="3DS SeedDB (seeddb.bin *.zip);;All Files (*)",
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
            file_filter="PS Vita License DB (*.tsv *.zip);;All Files (*)",
            state=vita_state,
            badge_text=vita_badge,
        ),
        KeySlotStatus(
            slot_id=KEY_KIND_PS3_DKEY,
            console="PlayStation 3",
            file_hint="*.dkey (Redump disc keys)",
            installed=ps3_installed,
            detail=ps3_detail,
            benefit="Decrypts encrypted Redump PS3 .iso images into emulator-ready .iso, JB folder, or .chd (decrypted ISOs & JB folders work without keys).",
            file_filter="PS3 Disc Keys (*.dkey *.zip);;All Files (*)",
            state=ps3_state,
            badge_text=ps3_badge,
        ),
    )
