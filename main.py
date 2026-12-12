#!/usr/bin/env python3
"""Völundr — CLI Entry Point."""

from __future__ import annotations

import argparse
from dataclasses import replace as dataclass_replace
from datetime import datetime
import os
from pathlib import Path
import shutil
import signal
import sys
import threading

from src import __version__
from src.archive_handler import (
    ArchiveError,
    StagingJobDir,
    inspect_archive,
    is_archive,
    is_secondary_multipart_volume,
)
from src.config_loader import (
    ConfigError,
    check_seven_zip_supports_rar,
    ensure_local_directories,
    get_active_env_overrides,
    load_config,
    try_mount_smb_if_needed,
)
from src.constants import is_ignored_metadata_file, resolve_platform_hint_for_path
from src.converter import ConversionError, describe_planned_action, effective_rom_stem
from src.identifier import (
    TruncatedPreviewError,
    find_structured_game_roots,
    identify_directory,
    identify_single_file,
    sanitize_rom_stem,
)
from src.models import (
    ArchiveInspection,
    DetectionMethod,
    IdentificationResult,
    PipelineConfig,
    RoutingOutcome,
)
from src.router import (
    RoutingError,
    _enrich_identified_naming,
    _stage_and_identify_archive,
    execute_ingestion_batch,
    group_ingestion_batches,
    parse_multidisc_info,
)
from src.runner import clear_module_cache, has_module as _has_module
from src.watcher import PipelineWatcher, purge_stale_staging, scan_watch_dir_once

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.toml"


def resolve_default_config_path() -> Path:
    """Return `VOLUNDR_CONFIG` env path when set, otherwise `<project_root>/config.toml`."""
    env_cfg = os.environ.get("VOLUNDR_CONFIG", "").strip()
    if env_cfg:
        return Path(env_cfg).expanduser()
    return DEFAULT_CONFIG_PATH


def _probe_write_access(directory: Path) -> tuple[bool, str]:
    """Verify write + atomic rename capability using a Syncthing-ignored temp filename."""
    if not directory.exists():
        return False, "Directory does not exist or network share is unmounted"
    if not directory.is_dir():
        return False, "Path exists but is not a directory"

    probe_tmp = directory / "~syncthing~volundr_doctor_probe.tmp"
    probe_final = directory / "~syncthing~volundr_doctor_probe2.tmp"
    try:
        probe_tmp.write_bytes(b"volundr")
        probe_tmp.replace(probe_final)
        probe_final.unlink(missing_ok=True)
        return True, "Writable + atomic rename verified"
    except OSError as exc:
        probe_tmp.unlink(missing_ok=True)
        probe_final.unlink(missing_ok=True)
        return False, f"Write/rename failed: {exc}"


def collect_doctor_checks(config: PipelineConfig) -> list[tuple[str, str, str, str]]:
    """Run read-only environment, binary, storage, and library checks and return structured rows."""
    clear_module_cache()
    ensure_local_directories(config)

    # Attempt GNOME GVFS auto-mount if running on Linux with an smb:// URI
    resolved_lib_root, smb_note = try_mount_smb_if_needed(config.paths, config.platform_key)

    checks: list[tuple[str, str, str, str]] = []  # (Category, Item, Status, Detail)

    # 1. Runtime & Python packages
    py_ok = sys.version_info >= (3, 11)
    checks.append((
        "Runtime",
        "Python 3.11+",
        "OK" if py_ok else "FAIL",
        f"{sys.version.split()[0]} ({sys.executable})",
    ))
    env_overrides = get_active_env_overrides()
    if env_overrides:
        checks.append((
            "Runtime",
            "VOLUNDR_* Env Overrides",
            "OK",
            ", ".join(sorted(env_overrides.values())),
        ))
    for pkg in ("watchdog", "rich"):
        installed = _has_module(pkg)
        checks.append((
            "Python Deps",
            pkg,
            "OK" if installed else "WARN",
            "Installed" if installed else "Missing — run `pip install -r requirements.txt`",
        ))
    pycrypto_ok = _has_module("Crypto") or _has_module("Cryptodome")
    checks.append((
        "Python Deps",
        "pycryptodome",
        "OK" if pycrypto_ok else "WARN",
        "Installed" if pycrypto_ok else "Missing — required for 3DS auto-decryption (`pip install -r requirements.txt`)",
    ))
    pyctr_ok = _has_module("pyctr")
    checks.append((
        "Python Deps",
        "pyctr",
        "OK" if pyctr_ok else "WARN",
        "Installed" if pyctr_ok else "Missing — required for 3DS `boot9.bin` keys (`pip install -r requirements.txt`)",
    ))

    # 2. Local Paths & Staging Free Space
    for label, folder in (
        ("watch_dir", config.paths.watch_dir),
        ("staging_dir", config.paths.staging_dir),
        ("processed_dir", config.paths.processed_dir),
        ("quarantine_dir", config.paths.quarantine_dir),
    ):
        exists = folder.is_dir()
        checks.append((
            "Local Paths",
            label,
            "OK" if exists else "FAIL",
            str(folder),
        ))

    try:
        usage = shutil.disk_usage(config.paths.staging_dir)
        free_gib = usage.free / (1024**3)
        space_ok = free_gib >= config.general.min_free_staging_gb
        checks.append((
            "Storage",
            "Staging Free Space",
            "OK" if space_ok else "WARN",
            f"{free_gib:.1f} GiB free (min threshold: {config.general.min_free_staging_gb:.1f} GiB)",
        ))
    except OSError as exc:
        checks.append(("Storage", "Staging Free Space", "WARN", f"Could not query disk usage: {exc}"))

    # Docker-specific staging overlay check (detects staging_dir still inside container root / docker.img)
    if os.name != "nt" and Path("/.dockerenv").is_file():
        try:
            root_dev = os.stat("/").st_dev
            stg_dev = os.stat(config.paths.staging_dir).st_dev
            if root_dev == stg_dev:
                checks.append((
                    "Storage",
                    "Docker Staging Volume",
                    "WARN",
                    f"`{config.paths.staging_dir}` is on the container root filesystem (docker.img) — "
                    "bind-mount a host SSD/NVMe folder to `/staging`.",
                ))
            else:
                checks.append((
                    "Storage",
                    "Docker Staging Volume",
                    "OK",
                    f"`{config.paths.staging_dir}` is on a host-mounted volume (off docker.img)",
                ))
        except OSError:
            pass

    # 3. NAS Destination
    nas_ok, nas_detail = _probe_write_access(resolved_lib_root)
    if not nas_ok and smb_note:
        nas_detail = f"{nas_detail} ({smb_note})"
    checks.append((
        "NAS Target",
        f"library_root ({config.platform_key})",
        "OK" if nas_ok else "WARN",
        f"{resolved_lib_root} — {nas_detail}",
    ))

    if resolved_lib_root.is_dir():
        present = [
            cfg.folder
            for cfg in config.systems.values()
            if (resolved_lib_root / cfg.folder).is_dir()
        ]
        checks.append((
            "NAS Target",
            "System Folders",
            "OK",
            f"{len(present)}/{len(config.systems)} present ({', '.join(sorted(present)) or 'none yet'})",
        ))

    # 4. External CLI Binaries
    tool_specs = [
        ("7z (Archives)", config.binaries.seven_zip, "Required for .7z/.rar & fast peeking"),
        ("chdman (PS1/PS2/PSP/Sega)", config.binaries.chdman, "Required for .chd conversion"),
        ("psxpackager (PS1 Multi-Disc)", config.binaries.psxpackager, "Required for multi-disc PS1 .pbp merging"),
        ("DolphinTool (GC/Wii)", config.binaries.dolphin_tool, "Required for .rvz conversion"),
        ("squirrel (Switch NSCB)", config.binaries.squirrel, "Required for Switch XCI merge / NSZ"),
        ("Switch keys (prod.keys)", config.binaries.squirrel_keys, "Required for Switch merging — use Tools & Keys -> Import Keys & .tsv... (or drop prod.keys into drop/)"),
        ("3DS keys (aes_keys/boot9)", config.binaries.ctr_keys, "Optional: decrypts .3ds and converts eShop .cia -> .cci — import via Tools & Keys -> Import Keys & .tsv..."),
        ("3DS seeddb (eShop 9.6+)", config.binaries.ctr_seeddb, "Optional: unlocks newer (9.6+) eShop .cia -> .cci — import seeddb.bin via Tools & Keys -> Import Keys & .tsv..."),
        ("zarchive (Wii U .wua)", config.binaries.zarchive, "Optional: packs Wii U Loadiine folders into .wua"),
        ("cdecrypt (Wii U NUS)", config.binaries.cdecrypt, "Optional: required to decrypt encrypted Wii U WUP/NUS packages"),
        ("pkg2zip (PS Vita .pkg)", config.binaries.pkg2zip, "Optional: unpacks Sony .pkg + work.bin/zRIF into Vita3K .zip"),
        ("xdelta3 (ROM Patches)", config.binaries.xdelta3, "Optional: applies .xdelta / .vcdiff disc & NDS ROM patches (IPS/BPS/UPS/PPF work built-in)"),
        ("PS3Dec (PS3 Redump .iso)", config.binaries.ps3dec, "Optional: fast native PS3 Redump .iso decryptor (pure-Python pycryptodome fallback is built-in)"),
    ]
    for label, path_val, purpose in tool_specs:
        if path_val is not None:
            if label.startswith("7z"):
                if check_seven_zip_supports_rar(path_val):
                    checks.append(("Binaries", label, "OK", f"{path_val} (rar support: yes)"))
                else:
                    checks.append((
                        "Binaries",
                        label,
                        "WARN",
                        f"{path_val} — Lacks RAR support (Fedora distro build excludes unrar). .rar extraction will fail. Place official 7zz in tools/7z/7zz",
                    ))
            elif label.startswith("Switch keys") and path_val.name.lower() != "keys.txt":
                checks.append((
                    "Binaries",
                    label,
                    "OK",
                    f"{path_val} (auto-synced to keys.txt for squirrel)",
                ))
            else:
                checks.append(("Binaries", label, "OK", str(path_val)))
        else:
            checks.append(("Binaries", label, "WARN", f"Not found — {purpose}"))

    psvita_tsv_dir = config.paths.project_root / "tools" / "psvita"
    tsv_files = sorted(psvita_tsv_dir.glob("*.tsv")) if psvita_tsv_dir.is_dir() else []
    if tsv_files:
        checks.append((
            "Binaries",
            "PS Vita TSV DB (zRIF)",
            "OK",
            ", ".join(p.name for p in tsv_files),
        ))
    else:
        checks.append((
            "Binaries",
            "PS Vita TSV DB (zRIF)",
            "WARN",
            "Optional: place PSV_GAMES.tsv / PSV_DLCS.tsv in tools/psvita/ for automatic .pkg zRIF/work.bin license generation",
        ))

    ps3_dkeys_dir = config.paths.project_root / "tools" / "ps3" / "dkeys"
    dkey_files = (
        sorted(p for p in ps3_dkeys_dir.iterdir() if p.is_file() and p.suffix.lower() in (".dkey", ".key"))
        if ps3_dkeys_dir.is_dir()
        else []
    )
    ps3_idx = (config.paths.project_root / "tools" / "ps3" / "dkeys.txt").is_file() or (ps3_dkeys_dir / "dkeys.txt").is_file()
    if dkey_files or ps3_idx:
        detail = f"{len(dkey_files)} .dkey file(s)" + (" + dkeys.txt" if ps3_idx else "")
        checks.append(("Binaries", "PS3 Disc Keys (tools/ps3/dkeys/)", "OK", detail))
    else:
        checks.append((
            "Binaries",
            "PS3 Disc Keys (tools/ps3/dkeys/)",
            "WARN",
            "Optional: drop Redump .dkey files alongside PS3 .iso images or into tools/ps3/dkeys/",
        ))

    return checks


def run_doctor(config: PipelineConfig) -> int:
    """Run read-only environment, binary, storage, and NAS connectivity diagnostics."""
    checks = collect_doctor_checks(config)
    _render_doctor_report(config, checks)

    has_hard_fail = any(status == "FAIL" for _, _, status, _ in checks)
    return 1 if has_hard_fail else 0


def _render_doctor_report(
    config: PipelineConfig,
    checks: list[tuple[str, str, str, str]],
) -> None:
    """Render diagnostics with `rich` if installed, else clean plain text."""
    if _has_module("rich"):
        from rich.console import Console
        from rich.panel import Panel
        from rich.table import Table

        console = Console()
        console.print(
            Panel.fit(
                f"[bold cyan]Völundr v{__version__}[/bold cyan] — Environment & Config Diagnostics\n"
                f"[dim]Config:[/dim] {config.config_path}\n"
                f"[dim]Active Profile:[/dim] {config.platform_key} | "
                f"[dim]Post-Process Action:[/dim] {config.general.post_process_action.value}",
                border_style="cyan",
            )
        )

        table = Table(show_header=True, header_style="bold magenta", expand=True)
        table.add_column("Category", style="cyan", no_wrap=True)
        table.add_column("Check", style="white", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Details", overflow="fold")

        badge_map = {
            "OK": "[bold green]OK[/bold green]",
            "WARN": "[bold yellow]WARN[/bold yellow]",
            "FAIL": "[bold red]FAIL[/bold red]",
        }
        for category, item, status, detail in checks:
            table.add_row(category, item, badge_map.get(status, status), detail)

        console.print(table)
        return

    print(f"=== Völundr v{__version__} Diagnostics ===")
    print(f"Config: {config.config_path} (profile={config.platform_key}, post_action={config.general.post_process_action.value})")
    print("-" * 88)
    for category, item, status, detail in checks:
        print(f"[{status:<4}] {category:<12} | {item:<26} | {detail}")
    print("-" * 88)


# ------------------------------------------------------------------------------
# Phase 2: Archive & Binary Header Inspection (`inspect`)
# ------------------------------------------------------------------------------
def _describe_planned_action(
    res: IdentificationResult,
    config: PipelineConfig,
    from_archive: bool,
    archive_ext: str = "",
    psx_multidisc_peers: int = 1,
) -> str:
    """Summarize what Phase 3 (`converter` + `router`) will do with this item."""
    return describe_planned_action(
        res,
        config,
        from_archive,
        archive_ext=archive_ext,
        psx_multidisc_peers=psx_multidisc_peers,
    )


def _inspect_single_target(
    target: Path,
    config: PipelineConfig,
) -> tuple[ArchiveInspection | None, list[tuple[IdentificationResult, bool, str]]]:
    """
    Inspect an archive, standalone ROM/disc image, or folder without modifying user files.

    Returns `(archive_inspection_or_none, [(IdentificationResult, from_archive, archive_ext), ...])`.
    """
    platform_hint = resolve_platform_hint_for_path(
        target, config.paths.watch_dir, config.systems
    )
    if is_archive(target):
        arc_info = inspect_archive(target, config)
        if arc_info.is_arcade:
            arcade_res = IdentificationResult(
                system_id=arc_info.arcade_system_id,
                method=arc_info.detection_method or DetectionMethod.ARCADE_CHIP_HEURISTIC,
                confidence="high",
                reason=arc_info.reason,
                primary_file=target,
                canonical_stem=arc_info.canonical_arcade_name,
            )
            return arc_info, [(arcade_res, True, target.suffix.lower())]

        # Non-arcade archive: stream lightweight header preview into temp staging & clean up
        with StagingJobDir(config, prefix="_inspect_") as job_dir:
            base, id_results = _stage_and_identify_archive(
                arc_info,
                target,
                config,
                dry_run=True,
                job_dir=job_dir,
                platform_hint=platform_hint,
            )
            rebound: list[tuple[IdentificationResult, bool, str]] = []
            for r in id_results:
                rel_primary = Path(target.name) / r.primary_file.relative_to(base.resolve())
                rel_comp = tuple(
                    Path(target.name) / c.relative_to(base.resolve()) for c in r.companion_files
                )
                rebound.append((
                    dataclass_replace(
                        r,
                        primary_file=rel_primary,
                        companion_files=rel_comp,
                    ),
                    True,
                    target.suffix.lower(),
                ))
            return arc_info, rebound

    if target.is_dir():
        items: list[tuple[IdentificationResult, bool, str]] = []
        # 1. Inspect loose files/descriptors/bundles inside directory
        for r in _enrich_identified_naming(
            identify_directory(
                target,
                chdman_bin=config.binaries.chdman,
                project_root=config.paths.project_root,
                platform_hint=platform_hint,
            ),
            target,
            staging_root=target,
        ):
            items.append((r, False, ""))
        # 2. Also inspect any primary archives nested inside the directory (skipping game-internal assets)
        structured_roots = find_structured_game_roots(target)
        for child_arc in sorted(
            p for p in target.rglob("*")
            if p.is_file()
            and is_archive(p)
            and not is_secondary_multipart_volume(p)
            and not is_ignored_metadata_file(p)
            and not any(p.resolve().is_relative_to(r) for r in structured_roots)
        ):
            _, sub_items = _inspect_single_target(child_arc, config)
            items.extend(sub_items)
        return None, items

    # Standalone file
    single_res = identify_single_file(
        target,
        chdman_bin=config.binaries.chdman,
        project_root=config.paths.project_root,
        platform_hint=platform_hint,
    )
    enriched_single = _enrich_identified_naming([single_res], target)[0]
    return None, [(enriched_single, False, "")]


def run_inspect(targets: list[Path], config: PipelineConfig) -> int:
    """CLI handler for `python main.py inspect <paths...>`."""
    ensure_local_directories(config)
    use_rich = _has_module("rich")
    console = None
    if use_rich:
        from rich.console import Console
        from rich.panel import Panel
        from rich.table import Table

        console = Console()

    exit_code = 0
    for raw_target in targets:
        target = raw_target.expanduser().resolve()
        if not target.exists():
            msg = f"Target path not found: {target}"
            if console:
                console.print(f"[bold red][ERROR][/bold red] {msg}")
            else:
                print(f"[ERROR] {msg}", file=sys.stderr)
            exit_code = 1
            continue

        try:
            arc_info, items = _inspect_single_target(target, config)
        except ArchiveError as exc:
            if console:
                console.print(f"[bold red][ARCHIVE ERROR][/bold red] {exc}")
            else:
                print(f"[ARCHIVE ERROR] {exc}", file=sys.stderr)
            exit_code = 1
            continue

        psx_title_counts: dict[str, int] = {}
        for r_chk, _, _ in items:
            if r_chk.system_id == "psx":
                p_chk = parse_multidisc_info(effective_rom_stem(r_chk))
                if p_chk is not None:
                    k_chk = p_chk[0].lower()
                    psx_title_counts[k_chk] = psx_title_counts.get(k_chk, 0) + 1

        if console:
            header_lines = [f"[bold cyan]Inspecting:[/bold cyan] {target}"]
            if arc_info is not None:
                mib = arc_info.total_uncompressed_bytes / (1024**2)
                arcade_badge = (
                    f"[bold green]YES ({arc_info.arcade_system_id})[/bold green]"
                    if arc_info.is_arcade
                    else "[dim]No (Console/Disc Archive)[/dim]"
                )
                header_lines.append(
                    f"[dim]Archive Entries:[/dim] {len(arc_info.file_entries)} files "
                    f"({mib:.2f} MiB uncompressed) | [dim]Arcade Set:[/dim] {arcade_badge}"
                )
            console.print(Panel("\n".join(header_lines), border_style="cyan"))

            table = Table(show_header=True, header_style="bold magenta", expand=True)
            table.add_column("Primary Entry", style="white", overflow="fold")
            table.add_column("System ID", style="bold green", no_wrap=True)
            table.add_column("Method", style="cyan", no_wrap=True)
            table.add_column("Reason / Header Details", overflow="fold")
            table.add_column("Planned Pipeline Action", style="yellow", overflow="fold")

            if not items:
                table.add_row("(no ROMs found)", "[yellow]none[/yellow]", "-", "Empty or sidecar-only", "Ignore")
            for res, from_arc, arc_ext in items:
                sys_label = (
                    f"[bold green]{res.system_id}[/bold green]"
                    if res.system_id
                    else "[bold red]UNIDENTIFIED[/bold red]"
                )
                comp_note = f" (+{len(res.companion_files)} companion files)" if res.companion_files else ""
                peers = 1
                if res.system_id == "psx":
                    p_info = parse_multidisc_info(effective_rom_stem(res))
                    if p_info is not None:
                        peers = psx_title_counts.get(p_info[0].lower(), 1)
                action = _describe_planned_action(
                    res, config, from_arc, arc_ext, psx_multidisc_peers=peers
                )
                table.add_row(
                    f"{res.primary_file.name}{comp_note}",
                    sys_label,
                    res.method.value,
                    res.reason,
                    action,
                )
            console.print(table)
        else:
            print(f"=== Inspecting: {target} ===")
            for res, from_arc, arc_ext in items:
                peers = 1
                if res.system_id == "psx":
                    p_info = parse_multidisc_info(effective_rom_stem(res))
                    if p_info is not None:
                        peers = psx_title_counts.get(p_info[0].lower(), 1)
                action = _describe_planned_action(
                    res, config, from_arc, arc_ext, psx_multidisc_peers=peers
                )
                print(
                    f"  - {res.primary_file.name} -> system={res.system_id or 'UNIDENTIFIED'} "
                    f"[{res.method.value}] | {res.reason} | Action: {action}"
                )

    return exit_code


# ------------------------------------------------------------------------------
# Phase 3: Single-Item Conversion & Atomic NAS Routing (`process`)
# ------------------------------------------------------------------------------
def _render_routing_outcome(outcome: RoutingOutcome) -> None:
    is_deferred = outcome.post_action_taken.startswith(("deferred", "skipped"))
    if _has_module("rich"):
        from rich.console import Console
        from rich.markup import escape as rich_escape
        from rich.panel import Panel

        console = Console()
        mode_tag = "[bold yellow][DRY-RUN][/bold yellow] " if outcome.dry_run else ""
        if outcome.additional_sources:
            all_srcs = (outcome.source_path, *outcome.additional_sources)
            lines = [f"{mode_tag}[bold cyan]Source Bundle ({len(all_srcs)} items):[/bold cyan]"]
            for sp in all_srcs:
                lines.append(f"  [dim]•[/dim] {rich_escape(str(sp))}")
        else:
            lines = [f"{mode_tag}[bold cyan]Source:[/bold cyan] {rich_escape(str(outcome.source_path))}"]

        for ki in outcome.keys_installed:
            lines.append(f"  [bold green]🔑 Key/License Installed:[/bold green] {rich_escape(ki)}")
        for rf in outcome.routed_files:
            lines.append(f"  [bold green]✔ Forged:[/bold green] {rich_escape(str(rf))}")
        for sf in outcome.superseded_files:
            lines.append(f"  [bold cyan]↻ Replaced on NAS:[/bold cyan] {rich_escape(str(sf))}")
        for m3u in outcome.m3u_playlists:
            lines.append(f"  [bold magenta]♫ Playlist (.m3u):[/bold magenta] {rich_escape(str(m3u))}")
        for qf in outcome.quarantined_files:
            lines.append(f"  [bold yellow]⚠ Quarantined:[/bold yellow] {rich_escape(str(qf))}")
        for err in outcome.item_errors:
            lines.append(f"  [bold red]✖ Item Error:[/bold red] {rich_escape(err)}")
        for note in outcome.user_notices:
            tag = "[bold yellow]ℹ Action Needed:[/bold yellow]" if outcome.action_required else "[bold cyan]ℹ Tip:[/bold cyan]"
            lines.append(f"  {tag} {rich_escape(note)}")
        lines.append(f"  [dim]Post-Process:[/dim] {rich_escape(outcome.post_action_taken)}")
        border = "yellow" if (outcome.quarantined_files or outcome.item_errors or outcome.action_required or outcome.dry_run or is_deferred) else "green"
        console.print(Panel("\n".join(lines), border_style=border))
        return

    prefix = "[DRY-RUN] " if outcome.dry_run else ""
    print(f"=== {prefix}Processed: {outcome.source_path} ===")
    for sp in outcome.additional_sources:
        print(f"  [BUNDLE+]     {sp}")
    for ki in outcome.keys_installed:
        print(f"  [KEY/TSV]     {ki}")
    for rf in outcome.routed_files:
        print(f"  [FORGED]      {rf}")
    for sf in outcome.superseded_files:
        print(f"  [REPLACED]    {sf}")
    for m3u in outcome.m3u_playlists:
        print(f"  [PLAYLIST]    {m3u}")
    for qf in outcome.quarantined_files:
        print(f"  [QUARANTINED] {qf}")
    for err in outcome.item_errors:
        print(f"  [ITEM ERROR]  {err}")
    for note in outcome.user_notices:
        print(f"  [NOTE]        {note}")
    print(f"  [CLEANUP]     {outcome.post_action_taken}")


def run_process(
    targets: list[Path],
    config: PipelineConfig,
    dry_run: bool = False,
    keep_source: bool = False,
) -> int:
    """CLI handler for `python main.py process <paths...> [--dry-run] [--keep-source]`."""
    if not dry_run:
        purge_stale_staging(config)

    exit_code = 0
    console = None
    if _has_module("rich"):
        from rich.console import Console

        console = Console()

    batches = group_ingestion_batches(targets, config)
    for b_kind, batch in batches:
        try:
            outcome = execute_ingestion_batch(
                b_kind,
                batch,
                config,
                dry_run=dry_run,
                keep_source=keep_source,
            )
            _render_routing_outcome(outcome)
        except (ArchiveError, ConversionError, RoutingError) as exc:
            label = batch[0]
            if console:
                console.print(f"[bold red][INGEST ERROR][/bold red] {label}: {exc}")
            else:
                print(f"[INGEST ERROR] {label}: {exc}", file=sys.stderr)
            exit_code = 1

    return exit_code


# ------------------------------------------------------------------------------
# Phase 4: One-Shot Backlog Scan (`scan`) & Continuous Automated Watcher (`watch`)
# ------------------------------------------------------------------------------
def _timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def run_scan(
    config: PipelineConfig,
    dry_run: bool = False,
    verify_stability: bool = True,
) -> int:
    """CLI handler for `python main.py scan [--dry-run] [--no-wait]`."""
    console = None
    if _has_module("rich"):
        from rich.console import Console

        console = Console()

    def _on_error(path: Path, exc: Exception) -> None:
        if console:
            console.print(f"[bold red][{_timestamp()}] [ERROR][/bold red] {path.name}: {exc}")
        else:
            print(f"[{_timestamp()}] [ERROR] {path.name}: {exc}", file=sys.stderr)

    outcomes, error_count = scan_watch_dir_once(
        config,
        dry_run=dry_run,
        verify_stability=verify_stability,
        on_outcome=_render_routing_outcome,
        on_error=_on_error,
    )

    if not outcomes and error_count == 0:
        msg = f"No actionable ROMs or archives found in `{config.paths.watch_dir}`."
        if console:
            console.print(f"[dim]{msg}[/dim]")
        else:
            print(msg)
    elif outcomes or error_count > 0:
        from src.library_forge import format_bytes_human

        forged_n = sum(1 for o in outcomes if o.routed_files)
        quarantined_n = sum(len(o.quarantined_files) for o in outcomes)
        src_total = sum(o.source_bytes for o in outcomes if o.routed_files)
        out_total = sum(o.output_bytes for o in outcomes if o.routed_files)
        saved = max(0, src_total - out_total)
        pct = ((saved / src_total) * 100.0) if src_total > 0 else 0.0
        size_part = (
            f" · {format_bytes_human(src_total)} → {format_bytes_human(out_total)} "
            f"(Saved {format_bytes_human(saved)} / {pct:.0f}%)"
            if (src_total > 0 and not dry_run)
            else ""
        )
        summary_line = (
            f"Forge Summary: {forged_n} forged{size_part} · "
            f"{quarantined_n} quarantined · {error_count} error(s)"
        )
        if console:
            console.print(f"\n[bold cyan]{summary_line}[/bold cyan]")
        else:
            print(f"\n{summary_line}")

    return 1 if error_count > 0 else 0


def run_watch(config: PipelineConfig, scan_existing: bool = True) -> int:
    """CLI handler for `python main.py watch [--no-backlog]`."""
    console = None
    if _has_module("rich"):
        from rich.console import Console
        from rich.panel import Panel

        console = Console()
        poll_total = (
            config.general.stability_poll_seconds * config.general.stability_checks_required
        )
        console.print(
            Panel.fit(
                f"[bold cyan]Völundr v{__version__}[/bold cyan] — Automated Watch Mode Active\n"
                f"[dim]Watching:[/dim]     {config.paths.watch_dir}\n"
                f"[dim]NAS Library:[/dim]  {config.paths.library_root}\n"
                f"[dim]Post-Action:[/dim]  {config.general.post_process_action.value} "
                f"({config.paths.processed_dir})\n"
                f"[dim]Stability:[/dim]    {config.general.stability_checks_required}x "
                f"{config.general.stability_poll_seconds:.1f}s (~{poll_total:.0f}s + exclusive lock)\n"
                f"[dim]Press Ctrl+C to stop cleanly.[/dim]",
                border_style="cyan",
            )
        )
    else:
        print(f"=== Völundr v{__version__} Watch Mode ===")
        print(f"Watching: {config.paths.watch_dir} -> {config.paths.library_root}")
        print("Press Ctrl+C to stop.")

    def _log_event(msg: str) -> None:
        if console:
            from rich.markup import escape as rich_escape

            console.print(f"[dim][{_timestamp()}][/dim] [cyan]•[/cyan] {rich_escape(msg)}")
        else:
            print(f"[{_timestamp()}] {msg}")

    def _on_error(path: Path, exc: Exception) -> None:
        if console:
            from rich.markup import escape as rich_escape

            console.print(
                f"[dim][{_timestamp()}][/dim] [bold red]✖ {rich_escape(path.name)}:[/bold red] {rich_escape(str(exc))}"
            )
        else:
            print(f"[{_timestamp()}] [ERROR] {path.name}: {exc}", file=sys.stderr)

    watcher = PipelineWatcher(
        config,
        on_event_log=_log_event,
        on_outcome=_render_routing_outcome,
        on_error=_on_error,
    )

    shutdown_event = threading.Event()

    def _handle_signal(_signum: int, _frame) -> None:
        shutdown_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    watcher.start_background(scan_existing=scan_existing)
    try:
        while not shutdown_event.is_set():
            shutdown_event.wait(timeout=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        _log_event("Shutting down watcher & waiting for active job (if any) to finish...")
        watcher.stop(timeout=30.0)
        _log_event("Pipeline stopped cleanly.")

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="volundr",
        description="Völundr — Universal Automated ROM Ingestion Pipeline",
    )
    default_cfg = resolve_default_config_path()
    parser.add_argument(
        "-c",
        "--config",
        type=Path,
        default=default_cfg,
        help=f"Path to config.toml (default: {default_cfg}; or set VOLUNDR_CONFIG)",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"Völundr {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command")

    # Phase 1: doctor
    doc_parser = subparsers.add_parser(
        "doctor",
        help="Verify configuration, external CLI tools, staging space, and NAS connectivity",
    )
    doc_parser.add_argument(
        "--platform",
        choices=("windows", "linux"),
        default=None,
        help="Override detected OS profile to preview Windows vs Linux path resolution",
    )

    # Phase 2: inspect
    insp_parser = subparsers.add_parser(
        "inspect",
        help="Peek archives & sniff binary magic headers to test console detection (read-only)",
    )
    insp_parser.add_argument(
        "targets",
        nargs="+",
        type=Path,
        help="One or more archive files (.zip/.7z/.rar), ROM/disc files, or folders to inspect",
    )

    # Phase 3: process
    proc_parser = subparsers.add_parser(
        "process",
        help="Extract, convert, and atomically route file(s) or folder(s) to the NAS",
    )
    proc_parser.add_argument(
        "targets",
        nargs="+",
        type=Path,
        help="One or more archive files, ROM/disc files, or folders to ingest",
    )
    proc_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate extraction, conversion, and NAS destination paths without modifying files",
    )
    proc_parser.add_argument(
        "--keep-source",
        action="store_true",
        help="Leave original input file/folder in place after routing (overrides post_process_action)",
    )

    # Phase 4: scan & watch
    scan_parser = subparsers.add_parser(
        "scan",
        help="One-shot sequential ingestion pass over all items currently in watch_dir",
    )
    scan_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview what would be converted and routed without modifying any files",
    )
    scan_parser.add_argument(
        "--no-wait",
        action="store_true",
        help="Skip multi-poll stability delay if files in watch_dir are already complete",
    )

    watch_parser = subparsers.add_parser(
        "watch",
        help="Continuously monitor watch_dir and automatically ingest dropped ROMs/archives",
    )
    watch_parser.add_argument(
        "--no-backlog",
        action="store_true",
        help="Ignore files already sitting in watch_dir at startup (only process newly dropped items)",
    )

    # ROM Patcher (IPS, BPS, UPS, PPF, xdelta3)
    patch_parser = subparsers.add_parser(
        "patch",
        help="Apply a ROM patch (.ips/.bps/.ups/.ppf/.xdelta) non-destructively and forge/save the result",
    )
    patch_parser.add_argument(
        "rom",
        type=Path,
        help="Base ROM file (raw ROM, .zip/.7z/.rar archive, or library .chd/.rvz)",
    )
    patch_parser.add_argument(
        "patch_file",
        type=Path,
        help="Patch file (.ips/.bps/.ups/.ppf/.xdelta/.vcdiff) or archive containing patch file(s)",
    )
    patch_parser.add_argument(
        "--name",
        default=None,
        help="Custom output filename stem (default: base ROM filename)",
    )
    patch_parser.add_argument(
        "--append-patched-tag",
        action="store_true",
        help='Append " (Patched)" to the base ROM filename when --name is omitted',
    )
    patch_parser.add_argument(
        "--patch-entry",
        default=None,
        help="Specific inner patch filename when `patch_file` is an archive with multiple patches",
    )
    patch_parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Save the patched ROM into this directory instead of forging & routing to library_root",
    )
    patch_parser.add_argument(
        "--ignore-checksum",
        action="store_true",
        help="Apply patch even if source/target CRC32 does not match (force)",
    )

    # Custom Forge (In-Place Library Forging)
    cf_parser = subparsers.add_parser(
        "custom-forge",
        help="Scan an existing ROM library and forge selected items in-place (dry-run preview by default; pass --apply to execute)",
    )
    cf_parser.add_argument(
        "target",
        nargs="?",
        type=Path,
        default=None,
        help="Target ROM folder to scan (default: library_root from config.toml)",
    )
    cf_parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute the planned in-place conversions (omit for read-only dry-run preview)",
    )
    cf_parser.add_argument(
        "--originals",
        choices=("backup", "delete", "keep"),
        default="backup",
        help="Original file policy after verified forge: backup (default), delete, or keep",
    )
    cf_parser.add_argument(
        "--backup-dir",
        type=Path,
        default=None,
        help="Override backup folder root (default: <processed_dir>/custom_forge_backups)",
    )
    cf_parser.add_argument(
        "--systems",
        default=None,
        help="Comma-separated system IDs to include (e.g. ps2,gc,wii)",
    )
    cf_parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="Scan only the top-level target folder without descending into subfolders",
    )
    cf_parser.add_argument(
        "--clean-filenames",
        action="store_true",
        help="Opt out of preserving original filename stems (use Völundr sanitized naming)",
    )
    cf_parser.add_argument(
        "--no-archives",
        action="store_true",
        help="Skip .zip/.7z/.rar archives instead of extracting and forging single-game archives",
    )
    cf_parser.add_argument(
        "--include-dlc-updates",
        action="store_true",
        help="Opt in to processing DLC/update items (3DS CIA updates, Vita gp/ac, X360 TU/DLC, Switch updates)",
    )
    cf_parser.add_argument(
        "--merge-psx-pbp",
        action="store_true",
        help="Opt in to merging same-folder PS1 multi-disc sets into a single .pbp",
    )
    cf_parser.add_argument(
        "--generate-m3u",
        action="store_true",
        help="Opt in to generating .m3u playlists for multi-disc optical games",
    )
    cf_parser.add_argument(
        "--merge-switch",
        action="store_true",
        help="Opt in to merging same-folder Switch Base + Update + DLC bundles",
    )
    cf_parser.add_argument(
        "--organize-subfolders",
        action="store_true",
        help="Opt in to creating _discs/, _updates_dlc/, _cia_install/ subfolders",
    )
    cf_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip interactive confirmation prompt when using --originals delete",
    )

    # Multi-System Community Mod Sync (Switch & 3DS)
    mods_parser = subparsers.add_parser(
        "sync-mods",
        help="Scan owned Switch/3DS library Title IDs and sync matching community mods from GitHub",
    )
    mods_parser.add_argument(
        "--system",
        choices=("switch", "3ds"),
        default="switch",
        help="Target system library to scan (default: switch)",
    )
    mods_parser.add_argument(
        "--repo",
        default=None,
        help="GitHub repository (`owner/repo` or URL; defaults to system's primary preset)",
    )
    mods_parser.add_argument(
        "--dest",
        type=Path,
        default=None,
        help="Destination folder for extracted mods (default: <library_root>/<system>/_mods)",
    )
    mods_parser.add_argument(
        "--layout",
        choices=("readable", "titleid"),
        default="readable",
        help="Folder layout: `readable` (<Game> [<TitleID>]/<Mod>/) or `titleid` (<TitleID>/<Mod>/)",
    )
    mods_parser.add_argument(
        "--skip-ultrawide",
        action="store_true",
        help="Skip 21:9 / 32:9 ultrawide-only subfolders while keeping FPS/resolution/graphics mods",
    )
    mods_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download and re-extract even games already marked Up to Date",
    )
    mods_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview matched games and sync status without downloading or writing files",
    )

    # Desktop UI + System Tray (optional PySide6)
    gui_parser = subparsers.add_parser(
        "gui",
        help="Launch the Völundr desktop window and system tray app (requires PySide6)",
    )
    gui_parser.add_argument(
        "--minimized",
        action="store_true",
        help="Start hidden in the system tray (when a system tray is available)",
    )
    gui_watch_grp = gui_parser.add_mutually_exclusive_group()
    gui_watch_grp.add_argument(
        "--autowatch",
        action="store_true",
        help="Start Watch mode immediately on launch (overrides the saved GUI setting)",
    )
    gui_watch_grp.add_argument(
        "--no-autowatch",
        action="store_true",
        help="Open the window in Paused state (overrides the saved GUI setting)",
    )

    # Web UI (optional FastAPI + Uvicorn — default in Docker)
    web_parser = subparsers.add_parser(
        "web",
        help="Launch the Völundr Web UI server (requires requirements-web.txt)",
    )
    web_parser.add_argument(
        "--host",
        default=os.environ.get("VOLUNDR_HOST", "0.0.0.0"),
        help="Bind host interface (default: 0.0.0.0)",
    )
    web_parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("VOLUNDR_PORT", "8787") or "8787"),
        help="HTTP port to serve the Web UI on (default: 8787 or VOLUNDR_PORT)",
    )
    web_watch_grp = web_parser.add_mutually_exclusive_group()
    web_watch_grp.add_argument(
        "--autowatch",
        action="store_true",
        help="Start Auto Forge immediately when the Web UI launches",
    )
    web_watch_grp.add_argument(
        "--no-autowatch",
        action="store_true",
        help="Start the Web UI in Paused state (overrides VOLUNDR_AUTO_WATCH)",
    )

    return parser


def run_patch(
    rom_path: Path,
    patch_path: Path,
    config: PipelineConfig,
    *,
    output_name: str | None = None,
    append_patched_tag: bool = False,
    inner_patch_entry: str | None = None,
    output_dir: Path | None = None,
    ignore_checksum: bool = False,
) -> int:
    """CLI handler for `python main.py patch <rom> <patch> [--name ...] [--output ...]`."""
    from src.patcher import PatchError, patch_and_route

    route_to_library = output_dir is None
    try:
        res = patch_and_route(
            rom_path,
            patch_path,
            config,
            output_name=output_name,
            append_patched_tag=append_patched_tag,
            inner_patch_entry=inner_patch_entry,
            route_to_library=route_to_library,
            output_dir=output_dir,
            ignore_checksum=ignore_checksum,
            on_log=lambda msg: print(f"  {msg}"),
        )
    except (PatchError, ArchiveError, ConversionError, RoutingError) as exc:
        print(f"[PATCH ERROR] {exc}", file=sys.stderr)
        return 1

    if res.routing_outcome is not None:
        _render_routing_outcome(res.routing_outcome)
    else:
        print(f"[OK] {res.summary}")
    return 0


def run_sync_mods(
    config: PipelineConfig,
    *,
    system_id: str = "switch",
    repo: str | None = None,
    dest_dir: Path | None = None,
    layout: str = "readable",
    skip_ultrawide: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> int:
    """CLI handler for `python main.py sync-mods`."""
    from src.mod_sync import (
        ModSyncError,
        default_mods_dir,
        fetch_repo_tree,
        match_repo_mods,
        parse_github_repo_spec,
        presets_for_system,
        scan_owned_games,
        sync_selected_mods,
    )

    try:
        if repo:
            preset = parse_github_repo_spec(repo, system_id=system_id)
        else:
            sys_presets = presets_for_system(system_id)
            if not sys_presets:
                raise ModSyncError(f"No default mod repo preset configured for `{system_id}`.")
            preset = sys_presets[0]

        target_dir = dest_dir.expanduser().resolve() if dest_dir is not None else default_mods_dir(config, system_id)
        cache_dir = config.paths.project_root / ".cache" / "mod_sync"

        owned = scan_owned_games(system_id, config)
        branch, blobs, used_cache = fetch_repo_tree(preset, cache_dir)
        matches = match_repo_mods(owned, blobs, preset, branch, target_dir)
    except ModSyncError as exc:
        print(f"[MOD SYNC ERROR] {exc}", file=sys.stderr)
        return 1

    cache_tag = " (cached)" if used_cache else ""
    print(f"Repo: {preset.slug}@{branch}{cache_tag} | Owned {system_id}: {len(owned)} | Matched: {len(matches)}")
    for m in matches:
        print(f"  [{m.status.upper():10s}] {m.owned_game.display_name} [{m.owned_game.title_id}] — {m.pack_summary}")

    pending = matches if force else [m for m in matches if m.status in ("new", "update")]
    if dry_run or not pending:
        if dry_run:
            print(f"[DRY-RUN] Would sync {len(pending)} game(s) -> {target_dir}")
        else:
            print("[OK] All matched mods are already up to date.")
        return 0

    try:
        res = sync_selected_mods(
            pending,
            preset,
            target_dir,
            config,
            layout=layout,
            skip_ultrawide=skip_ultrawide,
            on_log=lambda msg: print(f"  {msg}"),
        )
    except ModSyncError as exc:
        print(f"[MOD SYNC ERROR] {exc}", file=sys.stderr)
        return 1

    print(
        f"[OK] Synced {len(res.synced_games)} game(s), skipped {len(res.skipped_games)}, "
        f"failed {len(res.failed_games)} -> {res.destination_dir}"
    )
    return 1 if res.failed_games else 0


def run_custom_forge(
    config: PipelineConfig,
    *,
    target: Path | None = None,
    apply_changes: bool = False,
    originals: str = "backup",
    backup_dir: Path | None = None,
    systems: str | None = None,
    recursive: bool = True,
    clean_filenames: bool = False,
    process_archives: bool = True,
    include_dlc_updates: bool = False,
    merge_psx_pbp: bool = False,
    generate_m3u: bool = False,
    merge_switch: bool = False,
    organize_subfolders: bool = False,
    assume_yes: bool = False,
) -> int:
    """CLI handler for `python main.py custom-forge [target] [--apply ...]`."""
    from src.library_forge import (
        CustomForgeOptions,
        OriginalFilePolicy,
        execute_custom_forge,
        format_bytes_human,
        scan_library,
    )

    root_dir = target if target is not None else config.paths.library_root
    sys_filter = tuple(s.strip().lower() for s in (systems or "").split(",") if s.strip())
    options = CustomForgeOptions(
        original_policy=OriginalFilePolicy(originals),
        backup_root=backup_dir,
        include_subfolders=recursive,
        preserve_filenames=not clean_filenames,
        process_archives=process_archives,
        process_dlc_updates=include_dlc_updates,
        merge_psx_multidisc=merge_psx_pbp,
        generate_m3u=generate_m3u,
        merge_switch_bundles=merge_switch,
        organize_subfolders=organize_subfolders,
        systems_filter=sys_filter,
    )

    try:
        scan = scan_library(root_dir, config, options)
    except Exception as exc:
        print(f"[CUSTOM FORGE ERROR] {exc}", file=sys.stderr)
        return 1

    actionable = [it for it in scan.items if it.status == "actionable"]
    use_rich = _has_module("rich")

    if use_rich:
        from rich.console import Console
        from rich.table import Table

        console = Console()
        table = Table(title=f"Custom Forge Preview — {scan.root_dir}", show_lines=False)
        table.add_column("Folder", style="dim")
        table.add_column("Source", style="cyan")
        table.add_column("System", style="magenta")
        table.add_column("Planned Action", style="green")
        table.add_column("Size", justify="right")
        for it in actionable[:200]:
            table.add_row(
                it.rel_folder,
                it.display_name,
                it.system_id or "?",
                it.planned_action,
                format_bytes_human(it.source_size_bytes),
            )
        if len(actionable) > 200:
            table.add_row("...", f"(+{len(actionable) - 200} more actionable items)", "", "", "")
        console.print(table)
        console.print(
            f"[bold]{scan.actionable_count}[/bold] to forge • "
            f"[green]{scan.optimal_count}[/green] already optimal • "
            f"[dim]{scan.skipped_count} skipped[/dim]  |  "
            f"Selected: {format_bytes_human(scan.disk_space.selected_source_bytes)} "
            f"→ est. {format_bytes_human(scan.disk_space.estimated_output_bytes)}"
        )
        if not scan.disk_space.space_ok and scan.disk_space.warning_message:
            console.print(f"[bold yellow]⚠ Disk Space Warning:[/bold yellow] {scan.disk_space.warning_message}")
    else:
        print(f"=== Custom Forge Preview: {scan.root_dir} ===")
        for it in actionable:
            print(
                f"  [{it.system_id or '?':8s}] {it.rel_folder}/{it.display_name} -> "
                f"{it.planned_action} ({format_bytes_human(it.source_size_bytes)})"
            )
        print(
            f"Summary: {scan.actionable_count} to forge, {scan.optimal_count} already optimal, "
            f"{scan.skipped_count} skipped."
        )
        if not scan.disk_space.space_ok and scan.disk_space.warning_message:
            print(f"[WARNING] {scan.disk_space.warning_message}")

    if not apply_changes:
        print("\n[DRY-RUN] Preview only. Pass `--apply` to forge these items in-place.")
        return 0

    if not actionable:
        print("Nothing to forge — all scanned items are already optimal or skipped.")
        return 0

    if options.original_policy == OriginalFilePolicy.DELETE and not assume_yes:
        ans = input(
            f"\nDelete {len(actionable)} original ROM(s) after verified conversion? [y/N]: "
        ).strip().lower()
        if ans not in ("y", "yes"):
            print("Cancelled.")
            return 0

    if use_rich:
        from rich.console import Console
        from rich.panel import Panel
        from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

        console = Console()
        with Progress(
            TextColumn("[bold cyan]{task.fields[label]}"),
            BarColumn(),
            TextColumn("{task.percentage:>5.1f}%"),
            TextColumn("[dim]{task.fields[detail]}"),
            TimeElapsedColumn(),
            console=console,
        ) as progress:
            task_id = progress.add_task(
                "custom_forge",
                total=max(1, scan.disk_space.selected_source_bytes),
                label="Forging...",
                detail="",
            )

            def _on_prog(p: dict[str, object]) -> None:
                done = int(p.get("bytes_done") or 0)
                cur_idx = int(p.get("current_index") or 0)
                tot_i = int(p.get("total_items") or len(actionable))
                lbl = f"{cur_idx}/{tot_i} {p.get('current_label', '')}"
                det = str(p.get("tool_detail") or "")
                progress.update(task_id, completed=done, label=lbl[:45], detail=det[:35])

            result = execute_custom_forge(actionable, scan.root_dir, config, options, on_progress=_on_prog)

        sys_chips = " · ".join(f"{k.upper()}: {v}" for k, v in sorted(result.per_system_counts.items()))
        lines = [
            f"[bold]Forged:[/bold] {result.forged_count}  |  [bold red]Failed:[/bold red] {result.failed_count}  |  [dim]Cancelled:[/dim] {result.cancelled_count}",
            f"[bold]Size:[/bold] {format_bytes_human(result.total_source_bytes)} → {format_bytes_human(result.total_output_bytes)}  ([bold green]Saved {format_bytes_human(result.total_bytes_saved)} / {result.percent_saved:.1f}%[/bold green])",
            f"[bold]Elapsed:[/bold] {result.duration_seconds:.1f}s",
        ]
        if sys_chips:
            lines.append(f"[bold]Systems:[/bold] {sys_chips}")
        if result.backup_dir is not None:
            lines.append(f"[bold]Backup:[/bold] {result.backup_dir}")
        if result.manifest_path is not None:
            lines.append(f"[bold]Manifest:[/bold] {result.manifest_path}")
        for fname, ferr in result.failed_items[:10]:
            lines.append(f"  [red]✖ {fname}:[/red] {ferr}")
        title = "Forge Complete" if result.failed_count == 0 and not result.cancelled else "Forge Summary"
        border = "green" if result.failed_count == 0 and not result.cancelled else "yellow"
        console.print(Panel("\n".join(lines), title=title, border_style=border))
    else:
        result = execute_custom_forge(
            actionable,
            scan.root_dir,
            config,
            options,
            on_log=lambda m: print(m),
        )
        print(
            f"\n=== Forge Summary ===\n"
            f"  Forged: {result.forged_count} | Failed: {result.failed_count} | Cancelled: {result.cancelled_count}\n"
            f"  Size:   {format_bytes_human(result.total_source_bytes)} -> {format_bytes_human(result.total_output_bytes)} "
            f"(Saved {format_bytes_human(result.total_bytes_saved)} / {result.percent_saved:.1f}%)\n"
            f"  Time:   {result.duration_seconds:.1f}s"
        )
        if result.backup_dir is not None:
            print(f"  Backup: {result.backup_dir}")

    return 1 if result.failed_count > 0 else 0


def run_gui(
    config_path: Path,
    *,
    start_minimized: bool = False,
    auto_watch: bool | None = None,
) -> int:
    """Lazy-import PySide6 and launch the desktop UI & system tray."""
    if not _has_module("PySide6"):
        print(
            "[GUI ERROR] PySide6 is not installed in this Python environment.\n"
            "Install optional desktop GUI dependencies with:\n"
            "  Windows: .\\.venv\\Scripts\\python.exe -m pip install -r requirements-gui.txt\n"
            "  Linux:   ./.venv/bin/pip install -r requirements-gui.txt",
            file=sys.stderr,
        )
        return 1

    from src.gui import launch_gui

    return launch_gui(
        config_path,
        start_minimized=start_minimized,
        auto_watch=auto_watch,
    )


def run_web(
    config_path: Path,
    *,
    host: str = "0.0.0.0",
    port: int = 8787,
    auto_watch: bool | None = None,
) -> int:
    """Lazy-import FastAPI/Uvicorn and launch the Völundr Web UI."""
    if not (_has_module("fastapi") and _has_module("uvicorn")):
        print(
            "[WEB ERROR] FastAPI / Uvicorn are not installed in this Python environment.\n"
            "Install optional Web UI dependencies with:\n"
            "  Windows: .\\.venv\\Scripts\\python.exe -m pip install -r requirements-web.txt\n"
            "  Linux:   ./.venv/bin/pip install -r requirements-web.txt",
            file=sys.stderr,
        )
        return 1

    if auto_watch is None:
        env_aw = os.environ.get("VOLUNDR_AUTO_WATCH", "").strip().lower()
        auto_watch = env_aw in ("1", "true", "yes", "on")

    from src.web import launch_web

    return launch_web(
        config_path,
        host=host,
        port=port,
        auto_watch=auto_watch,
    )


def main(argv: list[str] | None = None) -> int:
    # Ensure clean UTF-8 output on Windows consoles
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)

    command = args.command or "doctor"
    platform_override = getattr(args, "platform", None)

    if command == "gui":
        auto_watch_override: bool | None = None
        if args.autowatch:
            auto_watch_override = True
        elif args.no_autowatch:
            auto_watch_override = False
        return run_gui(
            args.config,
            start_minimized=args.minimized,
            auto_watch=auto_watch_override,
        )

    if command == "web":
        web_auto_watch: bool | None = None
        if args.autowatch:
            web_auto_watch = True
        elif args.no_autowatch:
            web_auto_watch = False
        return run_web(
            args.config,
            host=args.host,
            port=args.port,
            auto_watch=web_auto_watch,
        )

    try:
        config = load_config(args.config, platform_override=platform_override)
    except ConfigError as exc:
        print(f"[CONFIG ERROR] {exc}", file=sys.stderr)
        return 2

    if command == "doctor":
        return run_doctor(config)
    if command == "inspect":
        return run_inspect(args.targets, config)
    if command == "process":
        return run_process(
            args.targets,
            config,
            dry_run=args.dry_run,
            keep_source=args.keep_source,
        )
    if command == "scan":
        return run_scan(
            config,
            dry_run=args.dry_run,
            verify_stability=not args.no_wait,
        )
    if command == "watch":
        return run_watch(
            config,
            scan_existing=not args.no_backlog,
        )
    if command == "patch":
        return run_patch(
            args.rom,
            args.patch_file,
            config,
            output_name=args.name,
            append_patched_tag=args.append_patched_tag,
            inner_patch_entry=args.patch_entry,
            output_dir=args.output,
            ignore_checksum=args.ignore_checksum,
        )
    if command == "sync-mods":
        return run_sync_mods(
            config,
            system_id=args.system,
            repo=args.repo,
            dest_dir=args.dest,
            layout=args.layout,
            skip_ultrawide=args.skip_ultrawide,
            force=args.force,
            dry_run=args.dry_run,
        )
    if command == "custom-forge":
        return run_custom_forge(
            config,
            target=args.target,
            apply_changes=args.apply,
            originals=args.originals,
            backup_dir=args.backup_dir,
            systems=args.systems,
            recursive=not args.no_recursive,
            clean_filenames=args.clean_filenames,
            process_archives=not args.no_archives,
            include_dlc_updates=args.include_dlc_updates,
            merge_psx_pbp=args.merge_psx_pbp,
            generate_m3u=args.generate_m3u,
            merge_switch=args.merge_switch,
            organize_subfolders=args.organize_subfolders,
            assume_yes=args.yes,
        )

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
