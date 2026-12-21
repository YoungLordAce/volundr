"""FastAPI server & REST/SSE API for the Völundr Web UI."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import inspect
import json
import os
from pathlib import Path
import queue
import re
import shutil
import tempfile
from typing import Any
import uuid

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src import __version__
from src.archive_handler import ArchiveError, inspect_archive, is_archive
from src.config_loader import (
    ConfigError,
    get_active_env_overrides,
    save_advanced_settings,
    save_basic_settings,
)
from src.constants import PATCH_EXTENSIONS
from src.converter import ConversionError
from src.keys_manager import get_key_slot_statuses, import_key_files
from src.library_forge import CustomForgeOptions, OriginalFilePolicy
from src.mod_sync import (
    BUILTIN_MOD_REPOS,
    ModSyncError,
    default_mods_dir,
    fetch_repo_tree,
    match_repo_mods,
    parse_github_repo_spec,
    presets_for_system,
    scan_owned_games,
    sync_selected_mods,
)
from src.patcher import PatchError, inspect_patch_file, patch_and_route, suggest_patched_output_name
from src.router import RoutingError
from src.web.auth import is_auth_enabled, require_web_auth
from src.web.state import CustomForgeConflictError, WebForgeRuntime, _ModScanCache

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _compute_static_asset_tag() -> str:
    """Compute a version + content-hash cache-busting tag for static Web UI assets."""
    h = hashlib.sha256()
    for name in ("app.js", "style.css", "logo.svg"):
        p = STATIC_DIR / name
        if p.is_file():
            h.update(name.encode("utf-8"))
            h.update(p.read_bytes())
    return f"{__version__}-{h.hexdigest()[:8]}"


class _CacheAwareStaticFiles(StaticFiles):
    """Prevent stale JS/CSS across container upgrades while allowing immutable `?v=` caching."""

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        qs = (scope.get("query_string") or b"").decode("latin-1", errors="ignore")
        if "v=" in qs:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache"
        return response
_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_upload_filename(raw_name: str | None) -> str:
    leaf = Path((raw_name or "upload.bin").replace("\\", "/")).name
    cleaned = _UNSAFE_FILENAME_RE.sub("_", leaf).strip(" .")
    return cleaned or "upload.bin"


def _resolve_library_subpath(library_root: Path, rel_subpath: str) -> Path:
    root_resolved = library_root.expanduser().resolve()
    cleaned = rel_subpath.replace("\\", "/").strip("/")
    if not cleaned:
        return root_resolved
    candidate = (root_resolved / cleaned).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise HTTPException(status_code=400, detail="Path escapes library_root.")
    return candidate


class BasicSettingsPayload(BaseModel):
    watch_dir: str | None = None
    library_root: str | None = None
    post_process_action: str | None = None
    general: dict[str, int | float | bool | str] | None = None
    conversion: dict[str, int | float | bool | str] | None = None


class ForgeUploadedPayload(BaseModel):
    filenames: list[str]


class CustomForgeOptionsPayload(BaseModel):
    original_policy: str = "backup"
    backup_root: str | None = None
    include_subfolders: bool = True
    preserve_filenames: bool = True
    process_archives: bool = True
    process_dlc_updates: bool = False
    merge_psx_multidisc: bool = False
    generate_m3u: bool = False
    merge_switch_bundles: bool = False
    organize_subfolders: bool = False
    systems_filter: list[str] = []


class CustomForgeScanPayload(BaseModel):
    target_dir: str | None = None
    options: CustomForgeOptionsPayload = CustomForgeOptionsPayload()


class CustomForgeStartPayload(BaseModel):
    item_ids: list[str]
    options: CustomForgeOptionsPayload = CustomForgeOptionsPayload()
    confirm_delete: bool = False


def _payload_to_cf_options(p: CustomForgeOptionsPayload) -> CustomForgeOptions:
    try:
        policy = OriginalFilePolicy(p.original_policy.strip().lower())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid original_policy: {p.original_policy!r}") from exc
    raw_b = (p.backup_root or "").strip()
    return CustomForgeOptions(
        original_policy=policy,
        backup_root=Path(raw_b) if raw_b else None,
        include_subfolders=p.include_subfolders,
        preserve_filenames=p.preserve_filenames,
        process_archives=p.process_archives,
        process_dlc_updates=p.process_dlc_updates,
        merge_psx_multidisc=p.merge_psx_multidisc,
        generate_m3u=p.generate_m3u,
        merge_switch_bundles=p.merge_switch_bundles,
        organize_subfolders=p.organize_subfolders,
        systems_filter=tuple(p.systems_filter),
    )


class AdvancedSettingsPayload(BaseModel):
    general: dict[str, int | float | bool | str] = {}
    conversion: dict[str, int | float | bool | str] = {}


class ModScanPayload(BaseModel):
    system_id: str = "switch"
    repo: str | None = None
    dest_dir: str | None = None


class ModSyncPayload(BaseModel):
    title_ids: list[str] = []
    layout: str = "readable"
    skip_ultrawide: bool = False
    force: bool = False


def create_app(config_path: str | Path, *, auto_watch: bool = False) -> FastAPI:
    """Create and configure the Völundr FastAPI application."""
    runtime = WebForgeRuntime(Path(config_path), auto_watch=auto_watch)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        runtime.startup()
        try:
            yield
        finally:
            runtime.shutdown()

    app_kwargs: dict[str, Any] = {
        "title": "Völundr — Automatic ROM Forge",
        "version": __version__,
        "lifespan": _lifespan,
    }
    if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
        app_kwargs["telemetry"] = {
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
        }
    app = FastAPI(**app_kwargs)
    app.state.runtime = runtime

    auth_dep = [Depends(require_web_auth)]

    asset_tag = _compute_static_asset_tag()

    if STATIC_DIR.is_dir():
        app.mount("/static", _CacheAwareStaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------
    # Frontend Shell & Healthcheck
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse, dependencies=auth_dep)
    def index():
        index_html = STATIC_DIR / "index.html"
        if not index_html.is_file():
            raise HTTPException(status_code=500, detail="Web UI assets missing.")
        html = index_html.read_text(encoding="utf-8")
        for asset in ("/static/style.css", "/static/app.js", "/static/logo.svg"):
            html = html.replace(f'"{asset}"', f'"{asset}?v={asset_tag}"')
        return HTMLResponse(
            content=html,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
            },
        )

    @app.get("/api/health")
    def health():
        return {
            "ok": True,
            "version": __version__,
            "state": runtime.current_status_badge(),
        }

    # ------------------------------------------------------------------
    # Status, SSE Live Stream, Watch & Scan Controls
    # ------------------------------------------------------------------
    @app.get("/api/status", dependencies=auth_dep)
    def get_status():
        snap = runtime.snapshot()
        snap["version"] = __version__
        snap["auth_enabled"] = is_auth_enabled()
        return snap

    @app.get("/api/events", dependencies=auth_dep)
    def sse_events():
        sub_queue = runtime.subscribe()

        def _gen():
            try:
                # Immediately push initial state frame
                init_state = {
                    "state": runtime.current_status_badge(),
                    "watching": runtime.snapshot()["watching"],
                    "scanning": runtime.snapshot()["scanning"],
                    "active_job": runtime.snapshot()["active_job"],
                    "last_error": runtime.snapshot()["last_error"],
                }
                yield f"event: state\ndata: {json.dumps(init_state)}\n\n"
                while True:
                    try:
                        msg = sub_queue.get(timeout=15.0)
                    except queue.Empty:
                        yield ": ping\n\n"
                        continue
                    if msg.get("event") == "shutdown":
                        break
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
            finally:
                runtime.unsubscribe(sub_queue)

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/watch/start", dependencies=auth_dep)
    def start_watch():
        try:
            started = runtime.start_watching()
        except CustomForgeConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"started": started, "state": runtime.current_status_badge()}

    @app.post("/api/watch/pause", dependencies=auth_dep)
    def pause_watch():
        paused = runtime.pause_watching()
        return {"paused": paused, "state": runtime.current_status_badge()}

    @app.post("/api/scan", dependencies=auth_dep)
    def trigger_scan(dry_run: bool = False):
        try:
            started = runtime.trigger_scan_async(dry_run=dry_run)
        except CustomForgeConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"started": started, "state": runtime.current_status_badge()}

    @app.post("/api/summary/reset", dependencies=auth_dep)
    def reset_session_summary():
        return {"session_summary": runtime.reset_session_summary()}

    @app.post("/api/logs/clear", dependencies=auth_dep)
    def clear_logs():
        runtime.clear_logs()
        return {"cleared": True}

    # ------------------------------------------------------------------
    # Custom Forge (In-Place Library Forging)
    # ------------------------------------------------------------------
    @app.get("/api/custom-forge/status", dependencies=auth_dep)
    def custom_forge_status():
        return runtime.custom_forge_snapshot()

    @app.get("/api/custom-forge/browse", dependencies=auth_dep)
    def custom_forge_browse(path: str = Query(default="")):
        cfg = runtime.config
        target = Path(path).expanduser() if path.strip() else cfg.paths.library_root
        try:
            resolved = target.resolve()
        except OSError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not resolved.exists() or not resolved.is_dir():
            raise HTTPException(status_code=404, detail=f"Directory not found: {resolved}")
        dirs: list[dict[str, str]] = []
        try:
            for entry in sorted(resolved.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir() and not entry.name.startswith("."):
                    dirs.append({"name": entry.name, "path": str(entry)})
        except OSError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        parent_str = str(resolved.parent) if resolved.parent != resolved else ""
        try:
            free_bytes = shutil.disk_usage(resolved).free
        except OSError:
            free_bytes = 0
        return {
            "path": str(resolved),
            "parent": parent_str,
            "free_bytes": free_bytes,
            "dirs": dirs,
        }

    @app.post("/api/custom-forge/scan", dependencies=auth_dep)
    def custom_forge_scan(payload: CustomForgeScanPayload):
        cfg = runtime.config
        target = Path(payload.target_dir).expanduser() if (payload.target_dir and payload.target_dir.strip()) else cfg.paths.library_root
        if not target.exists() or not target.is_dir():
            raise HTTPException(status_code=400, detail=f"Target folder does not exist: {target}")
        opts = _payload_to_cf_options(payload.options)
        try:
            started = runtime.start_custom_forge_scan_async(target, opts)
        except CustomForgeConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"started": started, "phase": "scanning"}

    @app.post("/api/custom-forge/replan", dependencies=auth_dep)
    def custom_forge_replan(payload: CustomForgeOptionsPayload):
        opts = _payload_to_cf_options(payload)
        try:
            return runtime.replan_custom_forge(opts)
        except CustomForgeConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/custom-forge/start", dependencies=auth_dep)
    def custom_forge_start(payload: CustomForgeStartPayload):
        opts = _payload_to_cf_options(payload.options)
        if opts.original_policy == OriginalFilePolicy.DELETE and not payload.confirm_delete:
            raise HTTPException(
                status_code=400,
                detail="Explicit `confirm_delete: true` is required when `original_policy` is `delete`.",
            )
        try:
            started = runtime.start_custom_forge_run_async(payload.item_ids, opts)
        except CustomForgeConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"started": started, "phase": "forging"}

    @app.post("/api/custom-forge/cancel", dependencies=auth_dep)
    def custom_forge_cancel():
        runtime.cancel_custom_forge()
        return {"cancelled": True}

    # ------------------------------------------------------------------
    # Drag-and-Drop ROM Upload -> watch_dir (atomic write + immediate forge)
    # ------------------------------------------------------------------
    @app.post("/api/upload", dependencies=auth_dep)
    async def upload_roms(
        files: list[UploadFile] = File(...),
        auto_forge: bool = Query(default=True),
    ):
        if not files:
            raise HTTPException(status_code=400, detail="No files provided.")
        cfg = runtime.config
        watch_dir = cfg.paths.watch_dir
        watch_dir.mkdir(parents=True, exist_ok=True)

        saved: list[dict[str, Any]] = []
        saved_paths: list[Path] = []
        for uf in files:
            safe_name = _sanitize_upload_filename(uf.filename)
            dest = watch_dir / safe_name
            # Avoid silently clobbering an existing file still waiting in drop/
            if dest.exists():
                stem, suffix = dest.stem, dest.suffix
                dest = watch_dir / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"

            tmp_path = watch_dir / f"~syncthing~upload_{uuid.uuid4().hex[:8]}.tmp"
            total_bytes = 0
            try:
                with tmp_path.open("wb") as out:
                    while True:
                        chunk = await uf.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        total_bytes += len(chunk)
                os.replace(tmp_path, dest)
            except OSError as exc:
                tmp_path.unlink(missing_ok=True)
                raise HTTPException(status_code=500, detail=f"Upload failed for {safe_name}: {exc}") from exc
            finally:
                await uf.close()

            saved.append({"filename": dest.name, "bytes": total_bytes})
            saved_paths.append(dest)
            runtime.log(f"Uploaded `{dest.name}` ({total_bytes / 1048576:.2f} MiB) into drop folder.")

        forging_started = False
        if auto_forge and saved_paths:
            forging_started = runtime.forge_uploaded_files_async(saved_paths)

        return {"uploaded": saved, "forging_started": forging_started}

    @app.post("/api/upload/stream", dependencies=auth_dep)
    async def upload_rom_stream(
        request: Request,
        filename: str = Query(..., min_length=1),
        auto_forge: bool = Query(default=False),
    ):
        """
        Stream a single ROM directly from the HTTP body into `watch_dir` via a Syncthing-safe
        temp file + atomic `os.replace()`, bypassing Starlette's `/tmp` multipart spool so large
        uploads never consume Docker container image space (`docker.img`).
        """
        cfg = runtime.config
        watch_dir = cfg.paths.watch_dir
        watch_dir.mkdir(parents=True, exist_ok=True)

        safe_name = _sanitize_upload_filename(filename)
        dest = watch_dir / safe_name
        if dest.exists():
            stem, suffix = dest.stem, dest.suffix
            dest = watch_dir / f"{stem}_{uuid.uuid4().hex[:6]}{suffix}"

        tmp_path = watch_dir / f"~syncthing~upload_{uuid.uuid4().hex[:8]}.tmp"
        total_bytes = 0
        try:
            with tmp_path.open("wb") as out:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    out.write(chunk)
                    total_bytes += len(chunk)
            os.replace(tmp_path, dest)
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(status_code=500, detail=f"Upload failed for {safe_name}: {exc}") from exc

        runtime.log(f"Uploaded `{dest.name}` ({total_bytes / 1048576:.2f} MiB) into drop folder.")
        forging_started = False
        if auto_forge:
            forging_started = runtime.forge_uploaded_files_async([dest])

        return {
            "uploaded": [{"filename": dest.name, "bytes": total_bytes}],
            "filename": dest.name,
            "bytes": total_bytes,
            "forging_started": forging_started,
        }

    @app.post("/api/upload/forge", dependencies=auth_dep)
    def forge_uploaded_batch(payload: ForgeUploadedPayload):
        """Trigger immediate batch forging for files already streamed into `watch_dir`."""
        cfg = runtime.config
        watch_root = cfg.paths.watch_dir.expanduser().resolve()
        targets: list[Path] = []
        for raw_name in payload.filenames:
            safe_name = _sanitize_upload_filename(raw_name)
            cand = (watch_root / safe_name).resolve()
            if not cand.is_relative_to(watch_root):
                raise HTTPException(status_code=400, detail="Filename escapes watch_dir.")
            if cand.exists():
                targets.append(cand)
        if not targets:
            return {"forging_started": False, "count": 0}
        try:
            started = runtime.forge_uploaded_files_async(targets)
        except CustomForgeConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"forging_started": started, "count": len(targets)}

    # ------------------------------------------------------------------
    # Tools & Keys (Doctor + Key/TSV Uploader)
    # ------------------------------------------------------------------
    @app.get("/api/doctor", dependencies=auth_dep)
    def run_doctor_api():
        import main as cli_main

        cfg = runtime.config
        checks = cli_main.collect_doctor_checks(cfg)
        slots = get_key_slot_statuses(cfg)
        return {
            "checks": [
                {"category": c, "item": i, "status": s, "detail": d}
                for c, i, s, d in checks
            ],
            "key_slots": [
                {
                    "slot_id": k.slot_id,
                    "console": k.console,
                    "file_hint": k.file_hint,
                    "installed": k.installed,
                    "detail": k.detail,
                    "benefit": k.benefit,
                    "state": k.state,
                    "badge_text": k.badge_text,
                }
                for k in slots
            ],
        }

    @app.post("/api/keys/upload", dependencies=auth_dep)
    async def upload_keys(files: list[UploadFile] = File(...)):
        if not files:
            raise HTTPException(status_code=400, detail="No key or .tsv files provided.")
        cfg = runtime.config
        with tempfile.TemporaryDirectory(prefix="volundr_webkeys_") as tmp:
            tmp_dir = Path(tmp)
            staged: list[Path] = []
            for uf in files:
                safe_name = _sanitize_upload_filename(uf.filename)
                target = tmp_dir / safe_name
                with target.open("wb") as out:
                    while True:
                        chunk = await uf.read(512 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                await uf.close()
                staged.append(target)

            result = import_key_files(
                staged,
                cfg.paths.project_root,
                seven_zip_bin=cfg.binaries.seven_zip,
            )

        retried_held = 0
        if result.imported:
            labels = ", ".join(item.label for item in result.imported)
            runtime.log(f"🔑 Imported keys via Web UI: {labels}", level="success")
            try:
                cfg = runtime.reload_config(restart_watcher_if_running=False)
            except ConfigError:
                pass
            retried_held = runtime.retry_held_missing_keys()

        slots = get_key_slot_statuses(cfg)
        return {
            "imported": [
                {"label": i.label, "source": i.source_name, "dest": str(i.dest_path)}
                for i in result.imported
            ],
            "skipped": [{"file": f, "reason": r} for f, r in result.skipped],
            "errors": [{"file": f, "error": e} for f, e in result.errors],
            "retried_held": retried_held,
            "key_slots": [
                {
                    "slot_id": k.slot_id,
                    "console": k.console,
                    "file_hint": k.file_hint,
                    "installed": k.installed,
                    "detail": k.detail,
                    "benefit": k.benefit,
                    "state": k.state,
                    "badge_text": k.badge_text,
                }
                for k in slots
            ],
        }

    @app.post("/api/held-keys/retry", dependencies=auth_dep)
    def retry_held_keys():
        retried = runtime.retry_held_missing_keys()
        return {"retried": retried}

    @app.post("/api/held-keys/dismiss", dependencies=auth_dep)
    def dismiss_held_keys():
        dismissed = runtime.dismiss_held_missing_keys()
        return {"dismissed": dismissed}

    @app.post("/api/held-downgrades/confirm", dependencies=auth_dep)
    def confirm_held_downgrades():
        confirmed = runtime.confirm_held_downgrades()
        return {"confirmed": confirmed}

    @app.post("/api/held-downgrades/dismiss", dependencies=auth_dep)
    def dismiss_held_downgrades():
        dismissed = runtime.dismiss_held_downgrades()
        return {"dismissed": dismissed}

    # ------------------------------------------------------------------
    # Settings & Advanced Settings (with VOLUNDR_* env-lock metadata)
    # ------------------------------------------------------------------
    @app.get("/api/settings", dependencies=auth_dep)
    def get_settings():
        cfg = runtime.config
        g = cfg.general
        c = cfg.conversion
        return {
            "config_path": str(cfg.config_path),
            "platform_key": cfg.platform_key,
            "env_locked": get_active_env_overrides(),
            "basic": {
                "watch_dir": str(cfg.paths.watch_dir),
                "library_root": cfg.paths.raw_library_root,
                "post_process_action": g.post_process_action.value,
            },
            "general": {
                "stability_poll_seconds": g.stability_poll_seconds,
                "stability_checks_required": g.stability_checks_required,
                "min_free_staging_gb": g.min_free_staging_gb,
                "auto_register_builtin_systems": g.auto_register_builtin_systems,
            },
            "conversion": {
                "psx_multidisc_pbp": c.psx_multidisc_pbp,
                "psx_pbp_compression_level": c.psx_pbp_compression_level,
                "psp_to_chd": c.psp_to_chd,
                "psp_hunk_size": c.psp_hunk_size,
                "generate_m3u": c.generate_m3u,
                "multidisc_subdir": c.multidisc_subdir,
                "rvz_compression": c.rvz_compression,
                "rvz_compression_level": c.rvz_compression_level,
                "rvz_block_size": c.rvz_block_size,
                "switch_merge_format": c.switch_merge_format,
                "decompress_nsz": c.decompress_nsz,
                "rename_3ds_to_cci": c.rename_3ds_to_cci,
                "cia_games_to_cci": c.cia_games_to_cci,
                "cia_subdir": c.cia_subdir,
                "wiiu_to_wua": c.wiiu_to_wua,
                "vita_repack_zip": c.vita_repack_zip,
                "vita_addons_subdir": c.vita_addons_subdir,
                "xbox360_format": c.xbox360_format,
                "xbox360_strip_system_update": c.xbox360_strip_system_update,
                "xbox360_filter_tu_by_media_id": c.xbox360_filter_tu_by_media_id,
                "ps3_format": c.ps3_format,
                "ps3_decrypt_backend": c.ps3_decrypt_backend,
                "deinterleave_smd": c.deinterleave_smd,
                "strip_pce_header": c.strip_pce_header,
            },
        }

    @app.post("/api/settings", dependencies=auth_dep)
    def update_basic_settings(payload: BasicSettingsPayload):
        cfg = runtime.config
        try:
            if (
                payload.watch_dir is not None
                or payload.library_root is not None
                or payload.post_process_action is not None
            ):
                save_basic_settings(
                    cfg.config_path,
                    cfg.platform_key,
                    watch_dir=payload.watch_dir,
                    library_root=payload.library_root,
                    post_process_action=payload.post_process_action,
                )
            if payload.general is not None or payload.conversion is not None:
                save_advanced_settings(
                    cfg.config_path,
                    general_updates=payload.general or {},
                    conversion_updates=payload.conversion or {},
                )
            runtime.reload_config(restart_watcher_if_running=True)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return get_settings()

    @app.post("/api/settings/advanced", dependencies=auth_dep)
    def update_advanced_settings(payload: AdvancedSettingsPayload):
        cfg = runtime.config
        try:
            save_advanced_settings(
                cfg.config_path,
                general_updates=payload.general,
                conversion_updates=payload.conversion,
            )
            runtime.reload_config(restart_watcher_if_running=True)
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return get_settings()

    # ------------------------------------------------------------------
    # Sandboxed Library Browser & ROM Patcher
    # ------------------------------------------------------------------
    @app.get("/api/library/browse", dependencies=auth_dep)
    def browse_library(subpath: str = Query(default="")):
        cfg = runtime.config
        lib_root = cfg.paths.library_root.expanduser().resolve()
        target = _resolve_library_subpath(lib_root, subpath)
        if not target.is_dir():
            return {"root": str(lib_root), "subpath": "", "parent": None, "entries": []}

        rel_cur = "" if target == lib_root else target.relative_to(lib_root).as_posix()
        parent = None if not rel_cur else (
            "" if "/" not in rel_cur else rel_cur.rsplit("/", 1)[0]
        )

        entries: list[dict[str, Any]] = []
        try:
            children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Could not read directory: {exc}") from exc

        for child in children:
            if child.name.startswith((".", "~syncthing~")):
                continue
            rel = child.relative_to(lib_root).as_posix()
            if child.is_dir():
                entries.append({"name": child.name, "relpath": rel, "is_dir": True, "size": 0})
            elif child.is_file():
                try:
                    sz = child.stat().st_size
                except OSError:
                    sz = 0
                entries.append({"name": child.name, "relpath": rel, "is_dir": False, "size": sz})

        return {"root": str(lib_root), "subpath": rel_cur, "parent": parent, "entries": entries}

    @app.post("/api/patch/inspect", dependencies=auth_dep)
    async def inspect_patch_api(patch_file: UploadFile = File(...)):
        cfg = runtime.config
        with tempfile.TemporaryDirectory(prefix="volundr_patchinsp_") as tmp:
            tmp_path = Path(tmp) / _sanitize_upload_filename(patch_file.filename)
            with tmp_path.open("wb") as out:
                while True:
                    chunk = await patch_file.read(512 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            await patch_file.close()

            if is_archive(tmp_path):
                try:
                    insp = inspect_archive(tmp_path, cfg)
                except ArchiveError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                patch_entries = [
                    e.path for e in insp.file_entries if e.suffix.lower() in PATCH_EXTENSIONS
                ]
                if not patch_entries:
                    raise HTTPException(status_code=400, detail="No supported patch files found inside archive.")
                return {
                    "is_archive": True,
                    "filename": tmp_path.name,
                    "patch_entries": patch_entries,
                    "format": "ARCHIVE",
                    "description": f"{len(patch_entries)} patch file(s) inside archive",
                }

            try:
                info = inspect_patch_file(tmp_path)
            except PatchError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return {
                "is_archive": False,
                "filename": tmp_path.name,
                "patch_entries": [],
                "format": info.format.value,
                "source_crc32": f"{info.source_crc32:08X}" if info.source_crc32 is not None else None,
                "target_crc32": f"{info.target_crc32:08X}" if info.target_crc32 is not None else None,
                "description": info.description,
                "requires_xdelta3": info.requires_xdelta3,
            }

    @app.post("/api/patch/apply", dependencies=auth_dep)
    async def apply_patch_api(
        patch_file: UploadFile = File(...),
        rom_file: UploadFile | None = File(default=None),
        library_rom_relpath: str = Form(default=""),
        output_name: str = Form(default=""),
        append_patched_tag: bool = Form(default=False),
        inner_patch_entry: str = Form(default=""),
        ignore_checksum: bool = Form(default=False),
    ):
        cfg = runtime.config
        if rom_file is None and not library_rom_relpath.strip():
            raise HTTPException(status_code=400, detail="Upload a base ROM or choose one from your library.")

        with tempfile.TemporaryDirectory(prefix="volundr_webpatch_") as tmp:
            tmp_dir = Path(tmp)
            staged_patch = tmp_dir / _sanitize_upload_filename(patch_file.filename)
            with staged_patch.open("wb") as out:
                while True:
                    chunk = await patch_file.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
            await patch_file.close()

            if rom_file is not None:
                rom_path = tmp_dir / _sanitize_upload_filename(rom_file.filename)
                with rom_path.open("wb") as out:
                    while True:
                        chunk = await rom_file.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                await rom_file.close()
            else:
                rom_path = _resolve_library_subpath(cfg.paths.library_root, library_rom_relpath)
                if not rom_path.is_file():
                    raise HTTPException(status_code=404, detail=f"Library ROM not found: {library_rom_relpath}")

            logs: list[str] = []

            def _log_cb(msg: str) -> None:
                logs.append(msg)
                runtime.log(f"[Patcher] {msg}")

            try:
                res = patch_and_route(
                    rom_path,
                    staged_patch,
                    cfg,
                    output_name=output_name.strip() or None,
                    append_patched_tag=append_patched_tag,
                    inner_patch_entry=inner_patch_entry.strip() or None,
                    route_to_library=True,
                    ignore_checksum=ignore_checksum,
                    on_log=_log_cb,
                )
            except (PatchError, ArchiveError, ConversionError, RoutingError) as exc:
                runtime.log(f"✖ [Patcher] {exc}", level="error")
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            return {
                "ok": True,
                "format": res.patch_format.value,
                "summary": res.summary,
                "suggested_name": suggest_patched_output_name(rom_path, append_patched_tag=append_patched_tag),
                "target_crc32": f"{res.target_crc32:08X}" if res.target_crc32 is not None else None,
                "outputs": [str(p) for p in res.output_paths],
                "logs": logs,
            }

    # ------------------------------------------------------------------
    # Multi-System Community Mod Sync
    # ------------------------------------------------------------------
    @app.get("/api/mods/presets", dependencies=auth_dep)
    def get_mod_presets():
        cfg = runtime.config
        grouped: dict[str, list[dict[str, Any]]] = {"switch": [], "3ds": []}
        for preset in BUILTIN_MOD_REPOS:
            grouped.setdefault(preset.system_id, []).append({
                "slug": preset.slug,
                "label": preset.label,
                "description": preset.description,
                "branch": preset.branch,
            })
        return {
            "presets": grouped,
            "default_dest": {
                "switch": str(default_mods_dir(cfg, "switch")),
                "3ds": str(default_mods_dir(cfg, "3ds")),
            },
        }

    @app.post("/api/mods/scan", dependencies=auth_dep)
    def scan_mods_api(payload: ModScanPayload):
        cfg = runtime.config
        sys_id = payload.system_id.strip().lower()
        if sys_id not in ("switch", "3ds"):
            raise HTTPException(status_code=400, detail="system_id must be 'switch' or '3ds'.")
        try:
            if payload.repo and payload.repo.strip():
                preset = parse_github_repo_spec(payload.repo.strip(), system_id=sys_id)
            else:
                sys_presets = presets_for_system(sys_id)
                if not sys_presets:
                    raise ModSyncError(f"No default preset for {sys_id}.")
                preset = sys_presets[0]

            target_dir = (
                Path(payload.dest_dir).expanduser().resolve()
                if payload.dest_dir and payload.dest_dir.strip()
                else default_mods_dir(cfg, sys_id)
            )
            cache_dir = cfg.paths.project_root / ".cache" / "mod_sync"
            owned = scan_owned_games(sys_id, cfg)
            branch, blobs, used_cache = fetch_repo_tree(preset, cache_dir)
            matches = match_repo_mods(owned, blobs, preset, branch, target_dir)
        except ModSyncError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        runtime.set_mod_scan_cache(
            _ModScanCache(
                system_id=sys_id,
                preset=preset,
                target_dir=target_dir,
                branch=branch,
                matches=list(matches),
            )
        )
        runtime.log(
            f"[Mod Sync] Scanned {len(owned)} owned {sys_id} game(s) against {preset.slug}@{branch}: "
            f"{len(matches)} match(es)."
        )
        return {
            "system_id": sys_id,
            "repo": preset.slug,
            "branch": branch,
            "used_cache": used_cache,
            "target_dir": str(target_dir),
            "owned_count": len(owned),
            "matches": [
                {
                    "title_id": m.owned_game.title_id,
                    "display_name": m.owned_game.display_name,
                    "status": m.status,
                    "pack_summary": m.pack_summary,
                    "blob_count": len(m.blobs),
                }
                for m in matches
            ],
        }

    @app.post("/api/mods/sync", dependencies=auth_dep)
    def sync_mods_api(payload: ModSyncPayload):
        cache = runtime.get_mod_scan_cache()
        if cache is None:
            raise HTTPException(status_code=400, detail="Run Scan Owned Games first before syncing.")

        wanted = {tid.strip().upper() for tid in payload.title_ids if tid.strip()}
        if wanted:
            selected = [m for m in cache.matches if m.owned_game.title_id.upper() in wanted]
        elif payload.force:
            selected = list(cache.matches)
        else:
            selected = [m for m in cache.matches if m.status in ("new", "update")]

        if not selected:
            return {"synced": [], "skipped": [], "failed": [], "destination_dir": str(cache.target_dir)}

        logs: list[str] = []

        def _log_cb(msg: str) -> None:
            logs.append(msg)
            runtime.log(f"[Mod Sync] {msg}")

        try:
            res = sync_selected_mods(
                selected,
                cache.preset,
                cache.target_dir,
                runtime.config,
                layout=payload.layout if payload.layout in ("readable", "titleid") else "readable",
                skip_ultrawide=payload.skip_ultrawide,
                on_log=_log_cb,
            )
        except ModSyncError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return {
            "synced": list(res.synced_games),
            "skipped": list(res.skipped_games),
            "failed": [{"game": g, "error": e} for g, e in res.failed_games],
            "destination_dir": str(res.destination_dir),
            "logs": logs,
        }

    return app


def launch_web(
    config_path: Path,
    *,
    host: str = "0.0.0.0",
    port: int = 8787,
    auto_watch: bool = False,
) -> int:
    """Start the Uvicorn server hosting the Völundr Web UI."""
    import uvicorn

    app = create_app(config_path, auto_watch=auto_watch)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0
