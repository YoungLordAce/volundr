"""
Custom Forge — In-Place Library Forging Engine for Völundr (GUI-free, pure Python).

Three-stage architecture shared by CLI (`main.py custom-forge`), Desktop GUI (`CustomForgeTab`),
and Web UI (`/api/custom-forge/*`):
  1. `scan_library()`         — Read-only walk & zero-extraction preview of an existing ROM library.
  2. `replan_items()`         — Instant in-memory preview refresh when options are toggled.
  3. `estimate_disk_space()`  — Same-volume vs. cross-volume pre-flight space check.
  4. `execute_custom_forge()` — Stage, convert, atomic commit in-place, backup/delete/keep originals,
                                incremental `manifest.json` rollback ledger, and Forge Summary.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Callable
import uuid

from src.archive_handler import (
    ArchiveError,
    StagingJobDir,
    classify_multipart_archive,
    extract_archive_to_staging,
    extract_header_preview_to_staging,
    inspect_archive,
    is_archive,
    is_secondary_multipart_volume,
    strip_archive_suffixes,
)
from src.config_loader import try_mount_smb_if_needed
from src.constants import (
    CD_SUBCHANNEL_EXTENSIONS,
    PS3_DKEY_EXTENSIONS,
    is_ignored_metadata_file,
    is_ignored_sidecar_file,
    is_library_ignored_dir,
    is_library_ignored_file,
    resolve_platform_hint_for_path,
)
from src.converter import (
    ConversionError,
    convert_identified_item,
    merge_psx_multidisc_pbp,
    plan_conversion,
)
from src.identifier import (
    _find_pkg_license_companions,
    find_cue_sidecar_companions,
    find_ps3_dkey_companions,
    find_structured_game_roots,
    find_wbfs_split_companions,
    identify_directory,
    identify_single_file,
    parse_ccd_companions,
    parse_cue_tracks,
    parse_gdi_tracks,
    parse_mds_companions,
    parse_multidisc_info,
    sanitize_rom_stem,
)
from src.models import (
    ArchiveInspection,
    ConversionArtifact,
    IdentificationResult,
    PipelineConfig,
)
from src.router import (
    RoutingError,
    atomic_copy_directory_to_destination,
    atomic_copy_to_destination,
    update_m3u_playlist,
)
from src.runner import ToolProgressUpdate, capture_stream_progress
from src.switch_bundler import SwitchContentRole, probe_switch_source


class OriginalFilePolicy(StrEnum):
    """How original files are handled after their forged replacement is verified in-place."""

    BACKUP = "backup"  # Move originals to <backup_root>/<YYYY-MM-DD_HHMMSS>_<job_id>/<rel_path>
    DELETE = "delete"  # Delete originals immediately after verified atomic commit
    KEEP = "keep"      # Keep originals alongside (same-filename transforms fall back to backup)


@dataclass(frozen=True, slots=True)
class CustomForgeOptions:
    """Per-run Custom Forge options (safe 'Leave It As You Found It' defaults)."""

    original_policy: OriginalFilePolicy = OriginalFilePolicy.BACKUP
    backup_root: Path | None = None          # Defaults to <processed_dir>/custom_forge_backups
    include_subfolders: bool = True
    preserve_filenames: bool = True          # Keep exact original stem
    process_archives: bool = True            # Extract & forge non-arcade .zip/.7z/.rar
    process_dlc_updates: bool = False        # Opt-in: 3DS CIA updates/DLC, Vita gp/ac, X360 TU/DLC, Switch updates/DLC
    merge_psx_multidisc: bool = False        # Opt-in: merge same-folder multi-disc PS1 -> .pbp
    generate_m3u: bool = False               # Opt-in: create .m3u for multi-disc optical games
    merge_switch_bundles: bool = False       # Opt-in: merge same-folder Switch Base + Update + DLC
    organize_subfolders: bool = False        # Opt-in: allow _discs/, _updates_dlc/, _cia_install/, subchannels/
    systems_filter: tuple[str, ...] = ()     # Empty = all systems


@dataclass(frozen=True, slots=True)
class CustomForgeItem:
    """One logical ROM / disc set / structured game folder discovered during Custom Forge scan."""

    item_id: str
    primary_path: Path
    companion_paths: tuple[Path, ...]
    parent_dir: Path
    rel_folder: str
    display_name: str
    system_id: str | None
    source_size_bytes: int
    is_archive: bool = False
    is_directory: bool = False
    is_addon: bool = False
    identification: IdentificationResult | None = None
    archive_inspection: ArchiveInspection | None = None
    status: str = "skipped"                  # "actionable" | "optimal" | "skipped"
    planned_action: str = ""
    planned_output_names: tuple[str, ...] = ()
    estimated_output_bytes: int = 0
    skip_reason: str = ""
    merge_peer_ids: tuple[str, ...] = ()
    same_filename_transform: bool = False
    merge_kind: str = ""                     # "" | "psx_pbp" | "switch_bundle"
    merge_base_title: str = ""
    member_items: tuple[CustomForgeItem, ...] = ()


@dataclass(frozen=True, slots=True)
class DiskSpaceEstimate:
    """Pre-flight disk space check across staging, target library, and backup volumes."""

    selected_count: int
    selected_source_bytes: int
    estimated_output_bytes: int
    peak_single_item_bytes: int
    staging_free_bytes: int
    target_free_bytes: int
    backup_free_bytes: int
    backup_same_volume: bool
    estimated_backup_bytes_needed: int
    space_ok: bool
    warning_message: str | None = None


@dataclass(frozen=True, slots=True)
class CustomForgeScanResult:
    """Output of `scan_library()` or `replan_items()`."""

    root_dir: Path
    scanned_at: str
    options: CustomForgeOptions
    raw_items: tuple[CustomForgeItem, ...]
    items: tuple[CustomForgeItem, ...]
    disk_space: DiskSpaceEstimate
    actionable_count: int = 0
    optimal_count: int = 0
    skipped_count: int = 0
    systems_present: tuple[str, ...] = ()
    cancelled: bool = False


@dataclass(frozen=True, slots=True)
class CustomForgeItemResult:
    """Per-item execution record inside `CustomForgeRunResult`."""

    item_id: str
    display_name: str
    system_id: str | None
    status: str  # "forged" | "failed" | "cancelled" | "skipped"
    source_bytes: int
    output_bytes: int
    bytes_saved: int
    output_paths: tuple[Path, ...] = ()
    backup_paths: tuple[Path, ...] = ()
    message: str = ""
    error: str = ""


@dataclass(frozen=True, slots=True)
class CustomForgeRunResult:
    """Comprehensive post-run Forge Summary ledger for Custom Forge."""

    job_id: str
    root_dir: Path
    started_at: str
    finished_at: str
    duration_seconds: float
    original_policy: OriginalFilePolicy
    backup_dir: Path | None
    manifest_path: Path | None
    forged_count: int
    failed_count: int
    cancelled_count: int
    total_source_bytes: int
    total_output_bytes: int
    total_bytes_saved: int
    percent_saved: float
    per_system_counts: dict[str, int] = field(default_factory=dict)
    failed_items: tuple[tuple[str, str], ...] = ()
    item_results: tuple[CustomForgeItemResult, ...] = ()
    aborted_reason: str | None = None
    cancelled: bool = False


# Already-optimal standalone ROM/disc formats that can skip deep scanning unless participating in an opt-in merge
_FAST_OPTIMAL_EXTENSIONS: frozenset[str] = frozenset({".chd", ".rvz", ".wua", ".pbp"})

# Rough output-size compression ratio multipliers for pre-flight space estimation
_ESTIMATED_RATIO_BY_EXT: dict[str, float] = {
    ".chd": 0.58,
    ".rvz": 0.62,
    ".pbp": 0.65,
    ".wua": 0.72,
    ".cci": 0.92,
    ".xci": 0.98,
    ".nsp": 0.98,
    ".iso": 1.00,
    ".zip": 0.90,
}


def format_bytes_human(num_bytes: int | float) -> str:
    """Format byte counts concisely (e.g. `1.42 GB`, `640 MB`, `12.5 KB`)."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}" if val >= 100 else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def _make_item_id(primary_path: Path, root_dir: Path) -> str:
    try:
        key = primary_path.resolve().relative_to(root_dir.resolve()).as_posix()
    except (OSError, ValueError):
        key = str(primary_path)
    return hashlib.sha1(key.encode("utf-8", errors="replace")).hexdigest()[:12]


def _path_size_bytes(path: Path) -> int:
    try:
        if path.is_file():
            return path.stat().st_size
        if path.is_dir():
            total = 0
            for root, _dirs, files in os.walk(path):
                for fname in files:
                    try:
                        total += (Path(root) / fname).stat().st_size
                    except OSError:
                        pass
            return total
    except OSError:
        pass
    return 0


def _effective_backup_root(config: PipelineConfig, options: CustomForgeOptions) -> Path:
    if options.backup_root is not None:
        return Path(options.backup_root).expanduser().resolve()
    return (config.paths.processed_dir / "custom_forge_backups").resolve()


def _nearest_existing_dir(path: Path) -> Path:
    cur = path
    while not cur.exists() and cur != cur.parent:
        cur = cur.parent
    return cur if cur.is_dir() else cur.parent


def _is_addon_identification(ident: IdentificationResult | None) -> bool:
    if ident is None:
        return False
    if ident.system_id == "3ds" and ident.is_installable_cia and ident.cia_category in ("update", "dlc", "system"):
        return True
    if ident.system_id == "psvita" and ident.vita_category in ("gp", "ac"):
        return True
    if ident.system_id == "xbox360" and ident.xbox360_stfs_category in ("title_update", "dlc"):
        return True
    if ident.system_id == "switch":
        try:
            info = probe_switch_source(ident.primary_file, None)
            if info.primary_role in (SwitchContentRole.UPDATE, SwitchContentRole.DLC):
                return True
        except Exception:
            pass
    return False


def _estimate_output_bytes(source_bytes: int, planned_outputs: tuple[str, ...]) -> int:
    if not planned_outputs or source_bytes <= 0:
        return source_bytes
    ext = Path(planned_outputs[0]).suffix.lower()
    ratio = _ESTIMATED_RATIO_BY_EXT.get(ext, 0.90)
    return max(1, int(source_bytes * ratio))


def _build_ephemeral_config(config: PipelineConfig, options: CustomForgeOptions) -> PipelineConfig:
    """Create a per-run in-memory `PipelineConfig` reflecting `CustomForgeOptions` without touching `config.toml`."""
    conv = replace(
        config.conversion,
        psx_multidisc_pbp=options.merge_psx_multidisc,
        generate_m3u=options.generate_m3u,
    )
    return replace(config, conversion=conv)


def _count_archive_roms(inspection: ArchiveInspection) -> tuple[int, list[str]]:
    """
    Count independent logical ROM entries inside a non-arcade archive.
    Returns `(rom_count, significant_entry_names)`:
      - Single multi-track game (1 `.cue` + N `.bin`/`.wav` or 1 `.gdi` + N tracks) counts as 1.
      - Structured folder (PS3 `PS3_GAME/PARAM.SFO`, Wii U `code/`+`meta/`, Vita `sce_sys/param.sfo`) counts as 1.
      - Archive containing 2+ independent ROMs (e.g. `Game A.gba` + `Game B.gba`) returns count > 1.
    """
    files = [
        e for e in inspection.file_entries
        if not is_ignored_metadata_file(Path(e.filename))
        and not e.path.startswith("__MACOSX/")
    ]
    if not files:
        return 0, []

    lower_paths = [e.path.lower() for e in files]
    # Structured single-game trees inside an archive
    if any(p.endswith("ps3_game/param.sfo") or p.endswith("sce_sys/param.sfo") or p.endswith("meta/meta.xml") or p.endswith("default.xex") for p in lower_paths):
        return 1, [files[0].path]

    # Single optical descriptor set (1 .cue / .gdi / .ccd / .mds + companion tracks)
    cues = [e for e in files if e.suffix == ".cue"]
    gdis = [e for e in files if e.suffix == ".gdi"]
    ccds = [e for e in files if e.suffix == ".ccd"]
    mdss = [e for e in files if e.suffix == ".mds"]
    if len(cues) == 1 or len(gdis) == 1 or len(ccds) == 1 or len(mdss) == 1:
        return 1, [(cues or gdis or ccds or mdss)[0].path]
    if len(cues) > 1 or len(gdis) > 1:
        return max(len(cues), len(gdis)), [e.path for e in (cues or gdis)]

    # Filter out sidecars, subchannels, and license companions (.rap, .dkey, .key, work.bin)
    sig_files = [
        e for e in files
        if e.suffix not in CD_SUBCHANNEL_EXTENSIONS
        and e.suffix not in PS3_DKEY_EXTENSIONS
        and e.suffix not in (".rap", ".txt", ".nfo", ".diz", ".md", ".jpg", ".jpeg", ".png", ".pdf", ".xml", ".sfv", ".md5", ".sha1", ".url", ".htm", ".html")
        and e.filename.lower() != "work.bin"
    ]
    if not sig_files:
        return 0, []

    # Split WBFS (`.wbfs` + `.wbf1..9`) is a single game
    wbfs_files = [e for e in sig_files if e.suffix == ".wbfs"]
    if len(wbfs_files) == 1 and all(e.suffix == ".wbfs" or e.suffix.startswith(".wbf") for e in sig_files):
        return 1, [wbfs_files[0].path]

    return len(sig_files), [e.path for e in sig_files]


def _is_optimal_vita3k_zip(archive_path: Path, inspection: ArchiveInspection) -> bool:
    """
    Return True if `archive_path` is already a clean Vita3K-installable NoNpDrm `.zip`
    (contains `sce_sys/param.sfo` and no raw `.pkg` installer inside).
    """
    if archive_path.suffix.lower() != ".zip":
        return False
    lower_paths = [e.path.lower() for e in inspection.file_entries if not e.path.startswith("__MACOSX/")]
    if not lower_paths:
        return False
    if any(p.endswith(".pkg") for p in lower_paths):
        return False
    return any(p == "sce_sys/param.sfo" or p.endswith("/sce_sys/param.sfo") for p in lower_paths)


def _inspect_single_game_archive(
    archive_path: Path,
    inspection: ArchiveInspection,
    config: PipelineConfig,
    platform_hint: str | None,
) -> IdentificationResult | None:
    """Identify a single-game archive via zero-extraction entry inspection + header preview."""
    files = [
        e for e in inspection.file_entries
        if not e.path.startswith("__MACOSX/")
        and e.suffix not in (".txt", ".nfo", ".diz", ".md", ".jpg", ".jpeg", ".png", ".pdf", ".xml", ".sfv", ".md5", ".sha1", ".url", ".htm", ".html", ".sub", ".sbi", ".lsd", ".rap", ".dkey", ".key")
        and e.filename.lower() != "work.bin"
    ]
    if not files:
        return None

    # Try preview extraction into a tiny temp dir for binary magic sniffing
    with StagingJobDir(config, prefix="_cf_peek_", create=True) as peek_dir:
        try:
            preview_dir, logical_sizes = extract_header_preview_to_staging(
                inspection,
                config,
                preview_limit_bytes=512 * 1024,
                target_dir=peek_dir,
            )
            found = identify_directory(
                preview_dir,
                logical_sizes=logical_sizes,
                platform_hint=platform_hint,
                chdman_bin=config.binaries.chdman,
            )
            if found and found[0].is_identified:
                return replace(found[0], primary_file=archive_path)
        except Exception:
            pass

    return None


# ------------------------------------------------------------------------------
# Stage 1 — Read-Only Library Scan
# ------------------------------------------------------------------------------
def scan_library(
    root_dir: Path | str,
    config: PipelineConfig,
    options: CustomForgeOptions | None = None,
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> CustomForgeScanResult:
    """
    Walk `root_dir` read-only, skip emulator metadata/saves/media, group optical companions
    and structured game folders, inspect archives without full extraction, and run `replan_items()`.
    """
    opts = options or CustomForgeOptions()
    target_root = Path(root_dir).expanduser()
    if str(root_dir).strip().lower().startswith("smb://"):
        mounted, err = try_mount_smb_if_needed(
            replace(config.paths, raw_library_root=str(root_dir), library_root=target_root),
            config.platform_key,
        )
        if err:
            raise RoutingError(f"Could not mount SMB library path: {err}")
        target_root = mounted

    target_root = target_root.resolve()
    if not target_root.exists() or not target_root.is_dir():
        raise FileNotFoundError(f"Custom Forge target folder does not exist or is not a directory: {target_root}")

    scanned_at = datetime.now(timezone.utc).isoformat()
    raw_items: list[CustomForgeItem] = []
    cancelled = False

    # Pre-pass: detect structured game directories (Wii U, PS3 JB, Xbox 360 XEX, PS Vita)
    structured_roots = find_structured_game_roots(target_root) if opts.include_subfolders else set()
    # Also check if target_root itself has immediate structured children
    if not opts.include_subfolders:
        structured_roots = {
            p.resolve() for p in find_structured_game_roots(target_root)
            if p.resolve().parent == target_root
        }
    structured_resolved = {p.resolve() for p in structured_roots}

    dirs_to_scan: list[Path] = []
    if opts.include_subfolders:
        for cur_root, dirnames, _filenames in os.walk(target_root):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            cur_path = Path(cur_root).resolve()
            if cur_path in structured_resolved:
                dirnames[:] = []
                continue
            # Prune ignored directories and structured game roots (handled atomically below)
            kept: list[str] = []
            for dname in sorted(dirnames, key=str.lower):
                child = (cur_path / dname).resolve()
                if is_library_ignored_dir(child):
                    continue
                if child in structured_resolved:
                    continue
                kept.append(dname)
            dirnames[:] = kept
            dirs_to_scan.append(cur_path)
    else:
        dirs_to_scan.append(target_root)

    # Emit structured game roots first
    for s_root in sorted(structured_resolved, key=lambda p: str(p).lower()):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        if any(is_library_ignored_dir(part_p) for part_p in s_root.parents if part_p != target_root and part_p.is_relative_to(target_root)):
            continue
        ident_list = identify_directory(s_root, chdman_bin=config.binaries.chdman)
        ident = ident_list[0] if ident_list else None
        rel_folder = (
            s_root.parent.relative_to(target_root).as_posix()
            if s_root.parent != target_root and s_root.parent.is_relative_to(target_root)
            else "."
        )
        raw_items.append(
            CustomForgeItem(
                item_id=_make_item_id(s_root, target_root),
                primary_path=s_root,
                companion_paths=(),
                parent_dir=s_root.parent,
                rel_folder=rel_folder,
                display_name=f"{s_root.name}/",
                system_id=ident.system_id if ident else None,
                source_size_bytes=_path_size_bytes(s_root),
                is_archive=False,
                is_directory=True,
                is_addon=_is_addon_identification(ident),
                identification=ident,
            )
        )

    files_scanned = 0
    for cur_dir in dirs_to_scan:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        try:
            dir_files = sorted(
                (p.resolve() for p in cur_dir.iterdir() if p.is_file()),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            continue

        rel_folder = (
            cur_dir.relative_to(target_root).as_posix()
            if cur_dir != target_root
            else "."
        )
        platform_hint = resolve_platform_hint_for_path(
            cur_dir / "_hint_", target_root, config.systems
        )

        # Claim companions first so tracks/split parts/licenses aren't listed as standalone ROMs
        claimed: set[Path] = set()
        companion_map: dict[Path, tuple[Path, ...]] = {}

        # Pass 1: descriptors & multi-volume primaries
        for f in dir_files:
            if is_library_ignored_file(f):
                claimed.add(f)
                continue
            ext = f.suffix.lower()
            if is_secondary_multipart_volume(f):
                claimed.add(f)
                continue
            if ext == ".cue":
                tracks = tuple(p.resolve() for p in parse_cue_tracks(f) if p.is_file())
                sidecars = tuple(p.resolve() for p in find_cue_sidecar_companions(f, tracks) if p.is_file())
                comps = tuple(dict.fromkeys((*tracks, *sidecars)))
                companion_map[f] = comps
                claimed.update(comps)
            elif ext == ".gdi":
                tracks = tuple(p.resolve() for p in parse_gdi_tracks(f) if p.is_file())
                companion_map[f] = tracks
                claimed.update(tracks)
            elif ext == ".ccd":
                comps = tuple(p.resolve() for p in parse_ccd_companions(f) if p.is_file())
                companion_map[f] = comps
                claimed.update(comps)
            elif ext == ".mds":
                comps = tuple(p.resolve() for p in parse_mds_companions(f) if p.is_file())
                companion_map[f] = comps
                claimed.update(comps)
            elif ext == ".wbfs":
                comps = tuple(p.resolve() for p in find_wbfs_split_companions(f) if p.is_file())
                companion_map[f] = comps
                claimed.update(comps)
            elif ext == ".pkg":
                comps = tuple(p.resolve() for p in _find_pkg_license_companions(f) if p.is_file())
                companion_map[f] = comps
                claimed.update(comps)
            elif ext == ".iso":
                comps = tuple(p.resolve() for p in find_ps3_dkey_companions(f) if p.is_file())
                if comps:
                    companion_map[f] = comps
                    claimed.update(comps)
            else:
                mp = classify_multipart_archive(f)
                if mp is not None:
                    prim, all_parts = mp
                    if prim == f:
                        others = tuple(p.resolve() for p in all_parts if p.resolve() != f)
                        companion_map[f] = others
                        claimed.update(others)

        # Pass 2: inspect unclaimed primary files
        for f in dir_files:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            if f in claimed:
                continue
            files_scanned += 1
            if on_progress is not None and (files_scanned == 1 or files_scanned % 10 == 0):
                try:
                    on_progress({
                        "phase": "scanning",
                        "files_scanned": files_scanned,
                        "items_found": len(raw_items),
                        "current_folder": rel_folder,
                        "current_file": f.name,
                    })
                except Exception:
                    pass

            comps = companion_map.get(f, ())
            total_sz = _path_size_bytes(f) + sum(_path_size_bytes(c) for c in comps)
            ext = f.suffix.lower()

            # Archive handling (zero-extraction peek)
            if is_archive(f):
                try:
                    insp = inspect_archive(f, config)
                except (ArchiveError, Exception) as exc:
                    raw_items.append(
                        CustomForgeItem(
                            item_id=_make_item_id(f, target_root),
                            primary_path=f,
                            companion_paths=comps,
                            parent_dir=cur_dir,
                            rel_folder=rel_folder,
                            display_name=f.name,
                            system_id=None,
                            source_size_bytes=total_sz,
                            is_archive=True,
                            status="skipped",
                            skip_reason=f"Archive inspection failed: {exc}",
                        )
                    )
                    continue

                if insp.is_arcade:
                    raw_items.append(
                        CustomForgeItem(
                            item_id=_make_item_id(f, target_root),
                            primary_path=f,
                            companion_paths=comps,
                            parent_dir=cur_dir,
                            rel_folder=rel_folder,
                            display_name=f.name,
                            system_id=insp.arcade_system_id,
                            source_size_bytes=total_sz,
                            is_archive=True,
                            archive_inspection=insp,
                            status="optimal",
                            planned_action="Arcade set (passthrough)",
                        )
                    )
                    continue

                if _is_optimal_vita3k_zip(f, insp):
                    raw_items.append(
                        CustomForgeItem(
                            item_id=_make_item_id(f, target_root),
                            primary_path=f,
                            companion_paths=comps,
                            parent_dir=cur_dir,
                            rel_folder=rel_folder,
                            display_name=f.name,
                            system_id="psvita",
                            source_size_bytes=total_sz,
                            is_archive=True,
                            archive_inspection=insp,
                            status="optimal",
                            planned_action="Already optimal (Vita3K .zip)",
                        )
                    )
                    continue

                rom_count, _sig = _count_archive_roms(insp)
                if rom_count > 1:
                    raw_items.append(
                        CustomForgeItem(
                            item_id=_make_item_id(f, target_root),
                            primary_path=f,
                            companion_paths=comps,
                            parent_dir=cur_dir,
                            rel_folder=rel_folder,
                            display_name=f.name,
                            system_id=platform_hint,
                            source_size_bytes=total_sz,
                            is_archive=True,
                            archive_inspection=insp,
                            status="skipped",
                            skip_reason=f"Archive contains multiple ROMs ({rom_count}) — skipped for safety",
                        )
                    )
                    continue

                ident = _inspect_single_game_archive(f, insp, config, platform_hint)
                raw_items.append(
                    CustomForgeItem(
                        item_id=_make_item_id(f, target_root),
                        primary_path=f,
                        companion_paths=comps,
                        parent_dir=cur_dir,
                        rel_folder=rel_folder,
                        display_name=f.name,
                        system_id=ident.system_id if ident else None,
                        source_size_bytes=total_sz,
                        is_archive=True,
                        is_addon=_is_addon_identification(ident),
                        identification=ident,
                        archive_inspection=insp,
                    )
                )
                continue

            # Fast-skip already-optimal standalone formats (unless folder hint or PS1 multi-disc)
            if ext in _FAST_OPTIMAL_EXTENSIONS:
                ident = None
                sys_id = platform_hint
                if sys_id is None:
                    try:
                        ident = identify_single_file(f, platform_hint=platform_hint, chdman_bin=config.binaries.chdman)
                        sys_id = ident.system_id
                    except Exception:
                        ident = None
                else:
                    ident = IdentificationResult(
                        system_id=sys_id,
                        method=identify_single_file(f, platform_hint=platform_hint).method if ext == ".pbp" else identify_single_file(f, platform_hint=platform_hint, chdman_bin=None).method,
                        confidence="high",
                        reason=f"Already optimal `{ext}` in `{rel_folder}`",
                        primary_file=f,
                        companion_files=comps,
                    )
                raw_items.append(
                    CustomForgeItem(
                        item_id=_make_item_id(f, target_root),
                        primary_path=f,
                        companion_paths=comps,
                        parent_dir=cur_dir,
                        rel_folder=rel_folder,
                        display_name=f.name,
                        system_id=sys_id,
                        source_size_bytes=total_sz,
                        identification=ident,
                    )
                )
                continue

            # Standard loose ROM / disc image identification
            try:
                ident = identify_single_file(
                    f,
                    platform_hint=platform_hint,
                    chdman_bin=config.binaries.chdman,
                )
                if comps and not ident.companion_files:
                    ident = replace(ident, companion_files=comps)
            except Exception as exc:
                raw_items.append(
                    CustomForgeItem(
                        item_id=_make_item_id(f, target_root),
                        primary_path=f,
                        companion_paths=comps,
                        parent_dir=cur_dir,
                        rel_folder=rel_folder,
                        display_name=f.name,
                        system_id=None,
                        source_size_bytes=total_sz,
                        status="skipped",
                        skip_reason=f"Identification failed: {exc}",
                    )
                )
                continue

            raw_items.append(
                CustomForgeItem(
                    item_id=_make_item_id(f, target_root),
                    primary_path=f,
                    companion_paths=ident.companion_files or comps,
                    parent_dir=cur_dir,
                    rel_folder=rel_folder,
                    display_name=f.name,
                    system_id=ident.system_id,
                    source_size_bytes=total_sz,
                    is_addon=_is_addon_identification(ident),
                    identification=ident,
                )
            )

    base_scan = CustomForgeScanResult(
        root_dir=target_root,
        scanned_at=scanned_at,
        options=opts,
        raw_items=tuple(raw_items),
        items=(),
        disk_space=DiskSpaceEstimate(0, 0, 0, 0, 0, 0, 0, True, 0, True, None),
        cancelled=cancelled,
    )
    return replan_items(base_scan, config, opts)


# ------------------------------------------------------------------------------
# Stage 2 — Instant In-Memory Replanning
# ------------------------------------------------------------------------------
def replan_items(
    scan_result: CustomForgeScanResult,
    config: PipelineConfig,
    options: CustomForgeOptions,
) -> CustomForgeScanResult:
    """
    Re-evaluate `scan_result.raw_items` purely in memory against updated `options`
    and recompute `DiskSpaceEstimate` without re-walking disk.
    """
    eph_cfg = _build_ephemeral_config(config, options)
    sys_filter = {s.strip().lower() for s in options.systems_filter if s.strip()}
    dummy_job = config.paths.staging_dir / "_cf_plan_"

    # Step A: group opt-in same-folder merges (PS1 multi-disc -> .pbp, Switch Base+Update+DLC)
    grouped_item_ids: set[str] = set()
    planned: list[CustomForgeItem] = []

    if options.merge_psx_multidisc:
        psx_buckets: dict[tuple[Path, str], list[tuple[int, CustomForgeItem]]] = {}
        for item in scan_result.raw_items:
            if item.system_id != "psx" or item.is_directory:
                continue
            if item.is_archive and not options.process_archives:
                continue
            if item.skip_reason:
                continue
            stem_for_disc = (
                strip_archive_suffixes(item.primary_path.name)
                if item.is_archive
                else item.primary_path.stem
            )
            parsed = parse_multidisc_info(stem_for_disc)
            if parsed is None:
                continue
            base_title, disc_num = parsed
            psx_buckets.setdefault((item.parent_dir, base_title.lower()), []).append((disc_num, item))

        for (pdir, _key), entries in psx_buckets.items():
            if len(entries) < 2:
                continue
            entries.sort(key=lambda pair: (pair[0], pair[1].display_name.lower()))
            members = tuple(pair[1] for pair in entries)
            first = members[0]
            base_title = parse_multidisc_info(
                strip_archive_suffixes(first.primary_path.name) if first.is_archive else first.primary_path.stem
            )[0]  # type: ignore[index]
            out_name = f"{base_title}.pbp"
            total_sz = sum(m.source_size_bytes for m in members)
            for m in members:
                grouped_item_ids.add(m.item_id)
            planned.append(
                CustomForgeItem(
                    item_id=f"psxpbp_{first.item_id}",
                    primary_path=first.primary_path,
                    companion_paths=tuple(
                        p for m in members for p in (m.primary_path, *m.companion_paths)
                        if p != first.primary_path
                    ),
                    parent_dir=pdir,
                    rel_folder=first.rel_folder,
                    display_name=f"{base_title} ({len(members)} discs)",
                    system_id="psx",
                    source_size_bytes=total_sz,
                    status="actionable",
                    planned_action=f"Merge {len(members)} PS1 discs -> {out_name}",
                    planned_output_names=(out_name,),
                    estimated_output_bytes=_estimate_output_bytes(total_sz, (out_name,)),
                    merge_peer_ids=tuple(m.item_id for m in members),
                    merge_kind="psx_pbp",
                    merge_base_title=base_title,
                    member_items=members,
                )
            )

    if options.merge_switch_bundles:
        sw_buckets: dict[tuple[Path, str], list[CustomForgeItem]] = {}
        for item in scan_result.raw_items:
            if item.item_id in grouped_item_ids or item.system_id != "switch" or item.is_directory:
                continue
            if item.is_archive and not options.process_archives:
                continue
            if item.skip_reason:
                continue
            try:
                info = probe_switch_source(item.primary_file if hasattr(item, "primary_file") else item.primary_path, config)
            except Exception:
                continue
            if info.base_title_id:
                sw_buckets.setdefault((item.parent_dir, info.base_title_id), []).append(item)

        for (pdir, base_tid), members_list in sw_buckets.items():
            if len(members_list) < 2:
                continue
            members = tuple(members_list)
            first = members[0]
            ext_out = f".{config.conversion.switch_merge_format}"
            stem = strip_archive_suffixes(first.primary_path.name) if first.is_archive else first.primary_path.stem
            out_name = f"{stem}{ext_out}"
            total_sz = sum(m.source_size_bytes for m in members)
            for m in members:
                grouped_item_ids.add(m.item_id)
            planned.append(
                CustomForgeItem(
                    item_id=f"swmerge_{first.item_id}",
                    primary_path=first.primary_path,
                    companion_paths=tuple(
                        p for m in members for p in (m.primary_path, *m.companion_paths)
                        if p != first.primary_path
                    ),
                    parent_dir=pdir,
                    rel_folder=first.rel_folder,
                    display_name=f"{stem} ({len(members)} Switch files)",
                    system_id="switch",
                    source_size_bytes=total_sz,
                    status="actionable",
                    planned_action=f"Merge {len(members)} Switch files -> {out_name}",
                    planned_output_names=(out_name,),
                    estimated_output_bytes=_estimate_output_bytes(total_sz, (out_name,)),
                    merge_peer_ids=tuple(m.item_id for m in members),
                    merge_kind="switch_bundle",
                    merge_base_title=stem,
                    member_items=members,
                )
            )

    # Step B: evaluate all remaining individual items
    for item in scan_result.raw_items:
        if item.item_id in grouped_item_ids:
            continue

        # Preserve hard scan-time skips (multi-ROM archive, inspection error) or arcade passthrough
        if item.skip_reason:
            planned.append(replace(item, status="skipped"))
            continue
        if item.archive_inspection is not None and item.archive_inspection.is_arcade:
            planned.append(replace(item, status="optimal", planned_action="Arcade set (passthrough)"))
            continue
        if item.archive_inspection is not None and _is_optimal_vita3k_zip(item.primary_path, item.archive_inspection):
            planned.append(replace(item, status="optimal", planned_action="Already optimal (Vita3K .zip)"))
            continue

        if item.is_archive and not options.process_archives:
            planned.append(
                replace(item, status="skipped", skip_reason="Archive processing disabled", planned_action="")
            )
            continue

        if item.is_addon and not options.process_dlc_updates:
            planned.append(
                replace(item, status="skipped", skip_reason="DLC/Update processing disabled", planned_action="")
            )
            continue

        if item.system_id is None or item.identification is None or item.system_id not in eph_cfg.systems:
            planned.append(
                replace(
                    item,
                    status="skipped",
                    skip_reason=item.skip_reason or "Unrecognized file — left untouched",
                    planned_action="",
                )
            )
            continue

        # Plan conversion via shared Strategy engine
        try:
            cplan = plan_conversion(
                item.identification,
                dummy_job,
                eph_cfg,
                from_archive=item.is_archive,
                archive_ext=item.primary_path.suffix.lower() if item.is_archive else "",
            )
        except Exception as exc:
            planned.append(
                replace(item, status="skipped", skip_reason=f"Cannot plan conversion: {exc}", planned_action="")
            )
            continue

        art = cplan.artifact
        # Determine planned output filename(s) honoring `preserve_filenames`
        orig_stem = (
            strip_archive_suffixes(item.primary_path.name)
            if item.is_archive
            else item.primary_path.stem
        )
        planned_names: list[str] = []
        for idx, out_f in enumerate(art.output_files):
            if idx == 0 and options.preserve_filenames and not art.is_directory:
                planned_names.append(f"{orig_stem}{out_f.suffix}")
            elif idx == 0 and options.preserve_filenames and art.is_directory:
                planned_names.append(f"{orig_stem}/")
            else:
                planned_names.append(f"{out_f.name}/" if art.is_directory else out_f.name)
        planned_tuple = tuple(planned_names)

        # Check if this item actually transforms vs is already optimal in-place
        transforms = bool(art.converted) or item.is_archive
        if not transforms and planned_tuple:
            # e.g., .3ds -> .cci rename
            if planned_tuple[0].lower() != item.primary_path.name.lower():
                transforms = True

        # PS3 encrypted ISO without `.dkey` should be flagged skipped in Custom Forge (don't move to _encrypted unexpectedly)
        if art.is_ps3_encrypted:
            planned.append(
                replace(
                    item,
                    status="skipped",
                    skip_reason="Encrypted PS3 ISO — missing matching .dkey",
                    planned_action="",
                )
            )
            continue

        if not transforms:
            planned.append(
                replace(
                    item,
                    status="optimal",
                    planned_action=f"Already optimal ({item.primary_path.suffix.lower() or 'folder'})",
                    planned_output_names=(item.display_name,),
                    estimated_output_bytes=item.source_size_bytes,
                )
            )
            continue

        same_name = bool(
            not item.is_directory
            and planned_tuple
            and planned_tuple[0].rstrip("/").lower() == item.primary_path.name.lower()
        )
        out_label = ", ".join(planned_tuple) if planned_tuple else art.summary
        action_text = f"-> {out_label}" if out_label else cplan.action_description
        if item.is_archive:
            action_text = f"Extract & forge -> {out_label}"
        elif same_name:
            action_text = f"Transform in-place -> {out_label}"

        planned.append(
            replace(
                item,
                status="actionable",
                planned_action=action_text,
                planned_output_names=planned_tuple,
                estimated_output_bytes=_estimate_output_bytes(item.source_size_bytes, planned_tuple),
                same_filename_transform=same_name,
            )
        )

    # Apply systems_filter (if non-empty)
    if sys_filter:
        planned = [
            it for it in planned
            if it.system_id is not None and it.system_id.lower() in sys_filter
        ]

    # Sort deterministically by folder then display_name
    planned.sort(key=lambda it: (it.rel_folder.lower(), it.display_name.lower()))

    actionable_items = [it for it in planned if it.status == "actionable"]
    optimal_count = sum(1 for it in planned if it.status == "optimal")
    skipped_count = sum(1 for it in planned if it.status == "skipped")
    systems_present = tuple(sorted({it.system_id for it in planned if it.system_id}))

    space = estimate_disk_space(actionable_items, scan_result.root_dir, config, options)
    return CustomForgeScanResult(
        root_dir=scan_result.root_dir,
        scanned_at=scan_result.scanned_at,
        options=options,
        raw_items=scan_result.raw_items,
        items=tuple(planned),
        disk_space=space,
        actionable_count=len(actionable_items),
        optimal_count=optimal_count,
        skipped_count=skipped_count,
        systems_present=systems_present,
        cancelled=scan_result.cancelled,
    )


# ------------------------------------------------------------------------------
# Pre-Flight Disk Space Estimator
# ------------------------------------------------------------------------------
def estimate_disk_space(
    selected_items: list[CustomForgeItem] | tuple[CustomForgeItem, ...],
    root_dir: Path,
    config: PipelineConfig,
    options: CustomForgeOptions,
) -> DiskSpaceEstimate:
    """
    Compute pre-flight disk space requirements across `.staging/`, `root_dir`, and `backup_root`,
    detecting same-volume vs. cross-volume backup moves via `os.stat().st_dev`.
    """
    sel = list(selected_items)
    sel_src = sum(it.source_size_bytes for it in sel)
    sel_out = sum(it.estimated_output_bytes for it in sel)
    peak_item = max((it.source_size_bytes for it in sel), default=0)

    staging_anchor = _nearest_existing_dir(config.paths.staging_dir)
    target_anchor = _nearest_existing_dir(root_dir)
    backup_root = _effective_backup_root(config, options)
    backup_anchor = _nearest_existing_dir(backup_root)

    try:
        staging_free = shutil.disk_usage(staging_anchor).free
    except OSError:
        staging_free = 0
    try:
        target_free = shutil.disk_usage(target_anchor).free
    except OSError:
        target_free = 0
    try:
        backup_free = shutil.disk_usage(backup_anchor).free
    except OSError:
        backup_free = 0

    try:
        backup_same_vol = os.stat(target_anchor).st_dev == os.stat(backup_anchor).st_dev
    except OSError:
        backup_same_vol = False

    min_staging_buf = int(config.general.min_free_staging_gb * (1024 ** 3))
    staging_needed = max(min_staging_buf, int(peak_item * 1.25))

    same_name_bytes = sum(it.source_size_bytes for it in sel if it.same_filename_transform)
    warnings: list[str] = []

    if options.original_policy == OriginalFilePolicy.BACKUP:
        if backup_same_vol:
            est_backup_needed = 0
            target_needed = sel_out + peak_item
        else:
            est_backup_needed = sel_src
            target_needed = sel_out
            if backup_free < est_backup_needed:
                warnings.append(
                    f"Backup drive has {format_bytes_human(backup_free)} free, but cross-volume backup needs ~{format_bytes_human(est_backup_needed)}."
                )
    elif options.original_policy == OriginalFilePolicy.DELETE:
        est_backup_needed = 0
        target_needed = peak_item
    else:  # KEEP
        est_backup_needed = 0 if backup_same_vol else same_name_bytes
        target_needed = sel_out + (same_name_bytes if backup_same_vol else 0)
        if not backup_same_vol and backup_free < est_backup_needed:
            warnings.append(
                f"Backup drive needs ~{format_bytes_human(est_backup_needed)} for same-filename originals ({format_bytes_human(backup_free)} free)."
            )

    if sel and staging_free < staging_needed:
        warnings.append(
            f"Staging drive has {format_bytes_human(staging_free)} free (recommended >= {format_bytes_human(staging_needed)})."
        )
    if sel and target_free < target_needed:
        warnings.append(
            f"Library drive has {format_bytes_human(target_free)} free, but selected items need ~{format_bytes_human(target_needed)}."
        )

    space_ok = len(warnings) == 0
    return DiskSpaceEstimate(
        selected_count=len(sel),
        selected_source_bytes=sel_src,
        estimated_output_bytes=sel_out,
        peak_single_item_bytes=peak_item,
        staging_free_bytes=staging_free,
        target_free_bytes=target_free,
        backup_free_bytes=backup_free,
        backup_same_volume=backup_same_vol,
        estimated_backup_bytes_needed=est_backup_needed,
        space_ok=space_ok,
        warning_message=" ".join(warnings) if warnings else None,
    )


# ------------------------------------------------------------------------------
# Stage 3 — Atomic In-Place Execution & Manifest Ledger
# ------------------------------------------------------------------------------
def _move_or_copy_to_backup(src: Path, backup_dest: Path, *, delete_src: bool) -> Path:
    """Move (or copy when `delete_src=False`) `src` file/dir into `backup_dest` safely across volumes."""
    backup_dest.parent.mkdir(parents=True, exist_ok=True)
    if backup_dest.exists():
        if backup_dest.is_dir():
            shutil.rmtree(backup_dest, ignore_errors=True)
        else:
            backup_dest.unlink(missing_ok=True)

    if delete_src:
        try:
            os.replace(src, backup_dest)
            return backup_dest
        except OSError:
            pass

    if src.is_dir():
        copied = atomic_copy_directory_to_destination(src, backup_dest.parent, dest_name=backup_dest.name)
        if delete_src:
            shutil.rmtree(src)
        return copied

    copied = atomic_copy_to_destination(src, backup_dest.parent, dest_name=backup_dest.name, overwrite_policy="allow")
    if delete_src:
        src.unlink()
    return copied


def _write_manifest_atomic(manifest_path: Path, payload: dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_name(f"~syncthing~{manifest_path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, manifest_path)


def _delete_original_path(path: Path) -> None:
    if not path.exists():
        return
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def execute_custom_forge(
    selected_items: list[CustomForgeItem] | tuple[CustomForgeItem, ...],
    root_dir: Path,
    config: PipelineConfig,
    options: CustomForgeOptions,
    *,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    on_item_update: Callable[[CustomForgeItemResult], None] | None = None,
    on_log: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> CustomForgeRunResult:
    """
    Execute in-place Custom Forge over `selected_items`:
      - Per-ROM pre-flight space guard
      - Stage & convert inside `StagingJobDir` with `capture_stream_progress`
      - Atomic commit back into `item.parent_dir` (preserving original filenames by default)
      - Original-file policy (`backup` with dated folder + incremental `manifest.json`, `delete`, or `keep`)
      - Per-item error isolation & clean cancellation
    """
    t0 = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    job_id = uuid.uuid4().hex[:6]
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    backup_root = _effective_backup_root(config, options)
    candidate_backup_dir = backup_root / f"{stamp}_{job_id}"
    manifest_path = candidate_backup_dir / "manifest.json"
    backup_created = False
    manifest_entries: list[dict[str, Any]] = []

    eph_cfg = _build_ephemeral_config(config, options)
    items = list(selected_items)
    total_items = len(items)
    bytes_total = sum(it.source_size_bytes for it in items)
    bytes_done = 0

    forged_count = 0
    failed_count = 0
    cancelled_count = 0
    total_src_forged = 0
    total_out_forged = 0
    per_system_counts: dict[str, int] = {}
    failed_items: list[tuple[str, str]] = []
    item_results: list[CustomForgeItemResult] = []
    aborted_reason: str | None = None
    was_cancelled = False

    def _log(msg: str) -> None:
        if on_log is not None:
            try:
                on_log(msg)
            except Exception:
                pass

    def _emit_progress(
        *,
        active: bool,
        cur_idx: int,
        cur_label: str,
        cur_done_bytes: float,
        tool_detail: str = "",
        tool_percent: float | None = None,
    ) -> None:
        if on_progress is None:
            return
        if bytes_total > 0:
            overall = min(100.0, max(0.0, (cur_done_bytes / bytes_total) * 100.0))
        elif total_items > 0:
            overall = min(100.0, max(0.0, (cur_idx / total_items) * 100.0))
        else:
            overall = 100.0
        try:
            on_progress({
                "active": active,
                "mode": "custom_forge",
                "current_index": cur_idx,
                "total_items": total_items,
                "bytes_done": int(cur_done_bytes),
                "bytes_total": bytes_total,
                "bytes_saved": max(0, total_src_forged - total_out_forged),
                "current_label": cur_label,
                "tool_detail": tool_detail,
                "tool_percent": tool_percent,
                "overall_percent": overall,
            })
        except Exception:
            pass

    for idx, item in enumerate(items, start=1):
        if cancel_event is not None and cancel_event.is_set():
            was_cancelled = True
            cancelled_count += 1
            res = CustomForgeItemResult(
                item_id=item.item_id,
                display_name=item.display_name,
                system_id=item.system_id,
                status="cancelled",
                source_bytes=item.source_size_bytes,
                output_bytes=0,
                bytes_saved=0,
                message="Cancelled",
            )
            item_results.append(res)
            if on_item_update:
                on_item_update(res)
            continue

        # Per-ROM mid-run space guard
        min_buf = int(config.general.min_free_staging_gb * (1024 ** 3))
        try:
            staging_free = shutil.disk_usage(_nearest_existing_dir(config.paths.staging_dir)).free
        except OSError:
            staging_free = 0
        req_staging = max(min_buf, int(item.source_size_bytes * 1.25))
        if staging_free < req_staging:
            aborted_reason = (
                f"Low staging disk space before `{item.display_name}`: "
                f"{format_bytes_human(staging_free)} free, need >= {format_bytes_human(req_staging)}."
            )
            _log(f"[ABORT] {aborted_reason}")
            was_cancelled = True
            cancelled_count += 1
            res = CustomForgeItemResult(
                item_id=item.item_id,
                display_name=item.display_name,
                system_id=item.system_id,
                status="cancelled",
                source_bytes=item.source_size_bytes,
                output_bytes=0,
                bytes_saved=0,
                error=aborted_reason,
            )
            item_results.append(res)
            if on_item_update:
                on_item_update(res)
            # Cancel remaining items cleanly
            for rem in items[idx:]:
                cancelled_count += 1
                rem_res = CustomForgeItemResult(
                    item_id=rem.item_id,
                    display_name=rem.display_name,
                    system_id=rem.system_id,
                    status="cancelled",
                    source_bytes=rem.source_size_bytes,
                    output_bytes=0,
                    bytes_saved=0,
                    message="Skipped (aborted due to low disk space)",
                )
                item_results.append(rem_res)
                if on_item_update:
                    on_item_update(rem_res)
            break

        _emit_progress(
            active=True,
            cur_idx=idx,
            cur_label=item.display_name,
            cur_done_bytes=float(bytes_done),
            tool_detail="Staging...",
            tool_percent=None,
        )
        _log(f"[{idx}/{total_items}] Forging `{item.display_name}`...")

        def _on_tool_tick(upd: ToolProgressUpdate) -> None:
            detail = f"{upd.tool_label} {upd.percent:.0f}%" if upd.percent is not None else upd.tool_label
            partial = (item.source_size_bytes * (upd.percent / 100.0)) if upd.percent is not None else 0.0
            _emit_progress(
                active=True,
                cur_idx=idx,
                cur_label=item.display_name,
                cur_done_bytes=float(bytes_done) + partial,
                tool_detail=detail,
                tool_percent=upd.percent,
            )

        try:
            with StagingJobDir(eph_cfg, prefix="cf_", create=True) as job_dir:
                with capture_stream_progress(_on_tool_tick):
                    artifact = _convert_custom_forge_item(item, job_dir, eph_cfg, options)

                # Determine in-place destination directory
                dest_dir = item.parent_dir
                if options.organize_subfolders:
                    if artifact.system_id == "3ds" and artifact.is_installable_cia and eph_cfg.conversion.cia_subdir:
                        dest_dir = item.parent_dir / eph_cfg.conversion.cia_subdir
                    elif artifact.system_id == "psvita" and artifact.is_vita_addon and eph_cfg.conversion.vita_addons_subdir:
                        dest_dir = item.parent_dir / eph_cfg.conversion.vita_addons_subdir
                    elif artifact.system_id == "xbox360" and artifact.is_xbox360_addon:
                        dest_dir = item.parent_dir / "_updates_dlc"

                orig_stem = (
                    item.merge_base_title
                    if item.merge_base_title
                    else (
                        strip_archive_suffixes(item.primary_path.name)
                        if item.is_archive
                        else item.primary_path.stem
                    )
                )

                # Build target destination paths
                commit_pairs: list[tuple[Path, Path]] = []
                for out_idx, out_f in enumerate(artifact.output_files):
                    if out_idx == 0 and options.preserve_filenames:
                        final_name = orig_stem if (out_f.is_dir() or artifact.is_directory) else f"{orig_stem}{out_f.suffix}"
                    else:
                        final_name = sanitize_rom_stem(out_f.name) if (out_f.is_dir() or artifact.is_directory) else f"{sanitize_rom_stem(out_f.stem)}{out_f.suffix}"
                    commit_pairs.append((out_f, dest_dir / final_name))

                all_originals = list(dict.fromkeys([item.primary_path, *item.companion_paths]))
                orig_resolved_set = {p.resolve() for p in all_originals}
                is_same_target = any(dst.resolve() in orig_resolved_set for _src, dst in commit_pairs)

                backup_paths: list[Path] = []
                committed_paths: list[Path] = []
                rel_base = Path(item.rel_folder) if item.rel_folder not in ("", ".") else Path()

                if is_same_target:
                    # Case B: Same-filename transform (e.g. encrypted .3ds -> decrypted .3ds, encrypted PS3 .iso -> decrypted .iso)
                    if options.original_policy in (OriginalFilePolicy.BACKUP, OriginalFilePolicy.KEEP):
                        for orig_p in all_originals:
                            if not orig_p.exists():
                                continue
                            b_dest = candidate_backup_dir / rel_base / orig_p.name
                            backed = _move_or_copy_to_backup(orig_p, b_dest, delete_src=False)
                            backup_paths.append(backed)
                            backup_created = True
                    # Atomically swap outputs in-place
                    for src_out, dst_out in commit_pairs:
                        if src_out.is_dir() or artifact.is_directory:
                            committed_paths.append(
                                atomic_copy_directory_to_destination(src_out, dst_out.parent, dest_name=dst_out.name)
                            )
                        else:
                            committed_paths.append(
                                atomic_copy_to_destination(src_out, dst_out.parent, dest_name=dst_out.name, overwrite_policy="allow")
                            )
                    # Remove any non-swapped companion files under BACKUP/DELETE
                    committed_resolved = {p.resolve() for p in committed_paths}
                    if options.original_policy in (OriginalFilePolicy.BACKUP, OriginalFilePolicy.DELETE):
                        for orig_p in all_originals:
                            if orig_p.resolve() not in committed_resolved and orig_p.exists():
                                _delete_original_path(orig_p)
                else:
                    # Case A: Distinct output path (e.g. Game.iso -> Game.chd)
                    for src_out, dst_out in commit_pairs:
                        if src_out.is_dir() or artifact.is_directory:
                            committed_paths.append(
                                atomic_copy_directory_to_destination(src_out, dst_out.parent, dest_name=dst_out.name)
                            )
                        else:
                            committed_paths.append(
                                atomic_copy_to_destination(src_out, dst_out.parent, dest_name=dst_out.name, overwrite_policy="allow")
                            )

                    # Verify committed outputs exist & are non-empty before touching originals
                    for cp in committed_paths:
                        if not cp.exists() or _path_size_bytes(cp) <= 0:
                            raise RoutingError(f"Committed output missing or empty: {cp}")

                    if options.original_policy == OriginalFilePolicy.BACKUP:
                        for orig_p in all_originals:
                            if not orig_p.exists():
                                continue
                            b_dest = candidate_backup_dir / rel_base / orig_p.name
                            backed = _move_or_copy_to_backup(orig_p, b_dest, delete_src=True)
                            backup_paths.append(backed)
                            backup_created = True
                    elif options.original_policy == OriginalFilePolicy.DELETE:
                        for orig_p in all_originals:
                            _delete_original_path(orig_p)

                # Optional .m3u generation when opted in
                if options.generate_m3u and committed_paths and not artifact.is_directory:
                    parsed_md = parse_multidisc_info(committed_paths[0].stem)
                    if parsed_md is not None:
                        update_m3u_playlist(
                            item.parent_dir,
                            eph_cfg.conversion.multidisc_subdir if options.organize_subfolders else "",
                            parsed_md[0],
                        )

                out_bytes = sum(_path_size_bytes(cp) for cp in committed_paths)
                saved = max(0, item.source_size_bytes - out_bytes)
                forged_count += 1
                total_src_forged += item.source_size_bytes
                total_out_forged += out_bytes
                if item.system_id:
                    per_system_counts[item.system_id] = per_system_counts.get(item.system_id, 0) + 1

                if backup_paths:
                    manifest_entries.append({
                        "item_id": item.item_id,
                        "display_name": item.display_name,
                        "system_id": item.system_id,
                        "original_rels": [
                            p.relative_to(root_dir).as_posix() if p.is_relative_to(root_dir) else str(p)
                            for p in all_originals
                        ],
                        "backup_rels": [
                            bp.relative_to(candidate_backup_dir).as_posix() for bp in backup_paths
                        ],
                        "output_rels": [
                            cp.relative_to(root_dir).as_posix() if cp.is_relative_to(root_dir) else str(cp)
                            for cp in committed_paths
                        ],
                        "source_bytes": item.source_size_bytes,
                        "output_bytes": out_bytes,
                    })
                    _write_manifest_atomic(
                        manifest_path,
                        {
                            "job_id": job_id,
                            "timestamp": started_at,
                            "root_dir": str(root_dir),
                            "original_policy": options.original_policy.value,
                            "entries": manifest_entries,
                        },
                    )

                note = (
                    f"Forged -> {', '.join(p.name for p in committed_paths)}"
                    + (f" (saved {format_bytes_human(saved)})" if saved > 0 else "")
                    + (" [original backed up: same filename]" if is_same_target and options.original_policy == OriginalFilePolicy.KEEP else "")
                )
                res = CustomForgeItemResult(
                    item_id=item.item_id,
                    display_name=item.display_name,
                    system_id=item.system_id,
                    status="forged",
                    source_bytes=item.source_size_bytes,
                    output_bytes=out_bytes,
                    bytes_saved=saved,
                    output_paths=tuple(committed_paths),
                    backup_paths=tuple(backup_paths),
                    message=note,
                )
                item_results.append(res)
                if on_item_update:
                    on_item_update(res)
                _log(f"  [OK] {item.display_name}: {note}")

        except Exception as exc:
            failed_count += 1
            err_msg = str(exc)
            failed_items.append((item.display_name, err_msg))
            res = CustomForgeItemResult(
                item_id=item.item_id,
                display_name=item.display_name,
                system_id=item.system_id,
                status="failed",
                source_bytes=item.source_size_bytes,
                output_bytes=0,
                bytes_saved=0,
                error=err_msg,
            )
            item_results.append(res)
            if on_item_update:
                on_item_update(res)
            _log(f"  [FAIL] {item.display_name}: {err_msg}")
        finally:
            bytes_done += item.source_size_bytes
            _emit_progress(
                active=(idx < total_items and not was_cancelled),
                cur_idx=idx,
                cur_label=item.display_name,
                cur_done_bytes=float(bytes_done),
                tool_detail="Done",
                tool_percent=100.0,
            )

    duration = max(0.0, time.monotonic() - t0)
    finished_at = datetime.now(timezone.utc).isoformat()
    total_saved = max(0, total_src_forged - total_out_forged)
    pct_saved = ((total_saved / total_src_forged) * 100.0) if total_src_forged > 0 else 0.0

    return CustomForgeRunResult(
        job_id=job_id,
        root_dir=root_dir,
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=duration,
        original_policy=options.original_policy,
        backup_dir=candidate_backup_dir if backup_created else None,
        manifest_path=manifest_path if backup_created else None,
        forged_count=forged_count,
        failed_count=failed_count,
        cancelled_count=cancelled_count,
        total_source_bytes=total_src_forged,
        total_output_bytes=total_out_forged,
        total_bytes_saved=total_saved,
        percent_saved=pct_saved,
        per_system_counts=per_system_counts,
        failed_items=tuple(failed_items),
        item_results=tuple(item_results),
        aborted_reason=aborted_reason,
        cancelled=was_cancelled,
    )


def _convert_custom_forge_item(
    item: CustomForgeItem,
    job_dir: Path,
    config: PipelineConfig,
    options: CustomForgeOptions,
) -> ConversionArtifact:
    """Dispatch one `CustomForgeItem` to the existing Völundr conversion pipeline inside `job_dir`."""
    # Opt-in PS1 multi-disc -> .pbp merge
    if item.merge_kind == "psx_pbp" and item.member_items:
        disc_entries: list[tuple[int, IdentificationResult]] = []
        for idx, member in enumerate(item.member_items, start=1):
            ident = member.identification
            if member.is_archive and member.archive_inspection is not None:
                ext_dir = extract_archive_to_staging(
                    member.archive_inspection, config, target_dir=job_dir / f"arc_{idx}"
                )
                found = identify_directory(ext_dir, chdman_bin=config.binaries.chdman)
                if not found:
                    raise ConversionError(f"No PS1 disc found inside `{member.display_name}`")
                ident = found[0]
            if ident is None:
                raise ConversionError(f"Missing identification for PS1 disc `{member.display_name}`")
            parsed = parse_multidisc_info(
                strip_archive_suffixes(member.primary_path.name) if member.is_archive else member.primary_path.stem
            )
            disc_num = parsed[1] if parsed else idx
            disc_entries.append((disc_num, ident))
        return merge_psx_multidisc_pbp(disc_entries, item.merge_base_title, job_dir, config)

    # Opt-in Switch Base+Update+DLC same-folder merge
    if item.merge_kind == "switch_bundle" and item.member_items:
        sw_files: list[Path] = []
        for idx, member in enumerate(item.member_items, start=1):
            if member.is_archive and member.archive_inspection is not None:
                ext_dir = extract_archive_to_staging(
                    member.archive_inspection, config, target_dir=job_dir / f"sw_{idx}"
                )
                for found in identify_directory(ext_dir, chdman_bin=config.binaries.chdman):
                    sw_files.append(found.primary_file)
            else:
                sw_files.append(member.primary_path)
        if len(sw_files) < 2:
            raise ConversionError("Need at least 2 Switch files to merge.")
        sw_ident = IdentificationResult(
            system_id="switch",
            method=item.member_items[0].identification.method if item.member_items[0].identification else identify_single_file(sw_files[0]).method,
            confidence="high",
            reason="Custom Forge same-folder Switch bundle",
            primary_file=sw_files[0],
            companion_files=tuple(sw_files[1:]),
            is_multifile_switch=True,
        )
        return convert_identified_item(sw_ident, job_dir, config)

    # Archive extraction -> re-identify -> convert
    if item.is_archive:
        insp = item.archive_inspection or inspect_archive(item.primary_path, config)
        ext_dir = extract_archive_to_staging(insp, config, target_dir=job_dir / "extracted")
        idents = identify_directory(ext_dir, chdman_bin=config.binaries.chdman)
        if not idents:
            raise ConversionError(f"No recognizable ROM found after extracting `{item.display_name}`.")
        inner_ident = idents[0]
        if options.preserve_filenames:
            inner_ident = replace(inner_ident, canonical_stem=strip_archive_suffixes(item.primary_path.name))
        return convert_identified_item(inner_ident, job_dir, config)

    # Standard loose ROM / structured game folder
    ident = item.identification
    if ident is None:
        raise ConversionError(f"Item `{item.display_name}` has no identification result.")
    if options.preserve_filenames and not item.is_directory:
        ident = replace(ident, canonical_stem=item.primary_path.stem)
    return convert_identified_item(ident, job_dir, config)


# ------------------------------------------------------------------------------
# JSON Serialization Helpers (Web UI & Persistence)
# ------------------------------------------------------------------------------
def disk_space_to_dict(est: DiskSpaceEstimate) -> dict[str, Any]:
    return {
        "selected_count": est.selected_count,
        "selected_source_bytes": est.selected_source_bytes,
        "estimated_output_bytes": est.estimated_output_bytes,
        "peak_single_item_bytes": est.peak_single_item_bytes,
        "staging_free_bytes": est.staging_free_bytes,
        "target_free_bytes": est.target_free_bytes,
        "backup_free_bytes": est.backup_free_bytes,
        "backup_same_volume": est.backup_same_volume,
        "estimated_backup_bytes_needed": est.estimated_backup_bytes_needed,
        "space_ok": est.space_ok,
        "warning_message": est.warning_message,
    }


def scan_result_to_dict(scan: CustomForgeScanResult) -> dict[str, Any]:
    return {
        "root_dir": str(scan.root_dir),
        "scanned_at": scan.scanned_at,
        "cancelled": scan.cancelled,
        "actionable_count": scan.actionable_count,
        "optimal_count": scan.optimal_count,
        "skipped_count": scan.skipped_count,
        "systems_present": list(scan.systems_present),
        "options": {
            "original_policy": scan.options.original_policy.value,
            "backup_root": str(scan.options.backup_root) if scan.options.backup_root else "",
            "include_subfolders": scan.options.include_subfolders,
            "preserve_filenames": scan.options.preserve_filenames,
            "process_archives": scan.options.process_archives,
            "process_dlc_updates": scan.options.process_dlc_updates,
            "merge_psx_multidisc": scan.options.merge_psx_multidisc,
            "generate_m3u": scan.options.generate_m3u,
            "merge_switch_bundles": scan.options.merge_switch_bundles,
            "organize_subfolders": scan.options.organize_subfolders,
            "systems_filter": list(scan.options.systems_filter),
        },
        "disk_space": disk_space_to_dict(scan.disk_space),
        "items": [
            {
                "item_id": it.item_id,
                "display_name": it.display_name,
                "rel_folder": it.rel_folder,
                "system_id": it.system_id or "",
                "source_size_bytes": it.source_size_bytes,
                "estimated_output_bytes": it.estimated_output_bytes,
                "status": it.status,
                "planned_action": it.planned_action,
                "planned_output_names": list(it.planned_output_names),
                "skip_reason": it.skip_reason,
                "same_filename_transform": it.same_filename_transform,
                "is_archive": it.is_archive,
                "is_directory": it.is_directory,
            }
            for it in scan.items
        ],
    }


def run_result_to_dict(res: CustomForgeRunResult) -> dict[str, Any]:
    return {
        "job_id": res.job_id,
        "root_dir": str(res.root_dir),
        "started_at": res.started_at,
        "finished_at": res.finished_at,
        "duration_seconds": round(res.duration_seconds, 2),
        "original_policy": res.original_policy.value,
        "backup_dir": str(res.backup_dir) if res.backup_dir else None,
        "manifest_path": str(res.manifest_path) if res.manifest_path else None,
        "forged_count": res.forged_count,
        "failed_count": res.failed_count,
        "cancelled_count": res.cancelled_count,
        "total_source_bytes": res.total_source_bytes,
        "total_output_bytes": res.total_output_bytes,
        "total_bytes_saved": res.total_bytes_saved,
        "percent_saved": round(res.percent_saved, 1),
        "per_system_counts": dict(res.per_system_counts),
        "failed_items": [{"name": n, "error": e} for n, e in res.failed_items],
        "aborted_reason": res.aborted_reason,
        "cancelled": res.cancelled,
    }
