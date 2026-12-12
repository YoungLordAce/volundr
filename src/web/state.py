"""Thread-safe background watcher, activity ledger, and SSE event hub for Völundr Web UI."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import queue
import threading
from typing import Any

from src.config_loader import (
    ConfigError,
    ensure_local_directories,
    load_config,
)
from src.keys_manager import is_recognized_key_or_tsv_drop
from src.library_forge import (
    CustomForgeOptions,
    CustomForgeScanResult,
    OriginalFilePolicy,
    execute_custom_forge,
    replan_items,
    run_result_to_dict,
    scan_library,
    scan_result_to_dict,
)
from src.models import PipelineConfig, RoutingOutcome
from src.router import execute_ingestion_batch, group_ingestion_batches
from src.runner import ToolProgressUpdate, capture_stream_progress
from src.watcher import PipelineWatcher, scan_watch_dir_once


class CustomForgeConflictError(RuntimeError):
    """Raised when an operation conflicts with an active Custom Forge or Drop Scan job (HTTP 409)."""

MAX_LOG_ENTRIES = 2000
MAX_ACTIVITY_ROWS = 200
MAX_SUBSCRIBER_QUEUE = 256


def _now_hms() -> str:
    return datetime.now().strftime("%H:%M:%S")


def classify_log_level(message: str) -> str:
    """Classify a pipeline log line for Web UI color-coding (mirrors `src/gui/app.py`)."""
    low = message.lower()
    if any(tok in message for tok in ("✖", "[ERROR]", "ERROR:")) or "failed" in low:
        return "error"
    if any(tok in message for tok in ("⚠", "Quarantined", "Action Needed", "PARTIAL")):
        return "warn"
    if any(tok in message for tok in ("✔", "🔑", "Forged ", "Installed ")):
        return "success"
    return "info"


def summarize_outcome(outcome: RoutingOutcome) -> dict[str, Any]:
    """Convert a `RoutingOutcome` into a clean UI activity row."""
    src_name = outcome.source_path.name
    if outcome.additional_sources:
        src_name = f"{src_name} (+{len(outcome.additional_sources)})"

    if outcome.keys_installed:
        status = "KEYS"
        detail = ", ".join(outcome.keys_installed)
    elif outcome.missing_keys and not outcome.routed_files and not outcome.quarantined_files:
        status = "NEEDS KEY"
        needed = ", ".join(dict.fromkeys(mk.required_files for mk in outcome.missing_keys))
        detail = f"Missing: {needed}"
    elif outcome.downgrade_prompts and not outcome.routed_files and not outcome.quarantined_files:
        status = "DOWNGRADE?"
        dp0 = outcome.downgrade_prompts[0]
        detail = f"Older Switch update v{dp0.incoming_version} < installed v{dp0.nas_version}"
    elif outcome.routed_files and outcome.item_errors:
        status = "PARTIAL"
        detail = f"{len(outcome.routed_files)} forged, {len(outcome.item_errors)} error(s)"
    elif outcome.routed_files:
        status = "FORGED"
        names = [p.name for p in outcome.routed_files[:2]]
        extra = f" (+{len(outcome.routed_files) - 2} more)" if len(outcome.routed_files) > 2 else ""
        detail = ", ".join(names) + extra
    elif outcome.action_required:
        status = "ACTION NEEDED"
        detail = outcome.user_notices[0] if outcome.user_notices else (outcome.post_action_taken or "Action required")
    elif outcome.quarantined_files:
        status = "QUARANTINED"
        if outcome.quarantine_reasons:
            detail = "; ".join(outcome.quarantine_reasons[:2])
        else:
            detail = ", ".join(p.name for p in outcome.quarantined_files[:2])
    elif outcome.item_errors:
        status = "ERROR"
        detail = outcome.item_errors[0]
    elif outcome.post_action_taken and "deferred" in outcome.post_action_taken.lower():
        status = "DEFERRED"
        detail = outcome.post_action_taken
    else:
        status = "SKIPPED"
        detail = outcome.post_action_taken or "No action needed"

    return {
        "time": _now_hms(),
        "source": src_name,
        "status": status,
        "detail": detail,
        "notices": list(outcome.user_notices),
        "errors": list(outcome.item_errors),
    }


@dataclass
class _ModScanCache:
    system_id: str
    preset: Any
    target_dir: Path
    branch: str
    matches: list[Any] = field(default_factory=list)


class WebForgeRuntime:
    """Manages Völundr's live watcher, one-shot scans, activity rows, and SSE subscribers."""

    def __init__(self, config_path: Path, *, auto_watch: bool = False) -> None:
        self.config_path = Path(config_path).expanduser().resolve()
        self._auto_watch = auto_watch

        self._lock = threading.RLock()
        self._config: PipelineConfig = load_config(self.config_path)
        ensure_local_directories(self._config)

        self._watcher: PipelineWatcher | None = None
        self._watching: bool = False
        self._busy_job: str | None = None
        self._last_error: str | None = None
        self._scan_in_progress: bool = False

        self._logs: deque[dict[str, str]] = deque(maxlen=MAX_LOG_ENTRIES)
        self._activity: deque[dict[str, Any]] = deque(maxlen=MAX_ACTIVITY_ROWS)
        self._active_row_id: int | None = None
        self._next_row_id: int = 1

        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._mod_cache: _ModScanCache | None = None

        # Retrofitted Forge & Activity progress + Session Summary
        self._forge_progress: dict[str, Any] | None = None
        self._session_forged: int = 0
        self._session_quarantined: int = 0
        self._session_action_needed: int = 0
        self._session_errors: int = 0
        self._session_source_bytes: int = 0
        self._session_output_bytes: int = 0
        self._held_missing_keys: dict[str, dict[str, Any]] = {}
        self._held_downgrades: dict[str, dict[str, Any]] = {}
        self._allow_downgrade_upload_paths: set[Path] = set()

        # Custom Forge runtime state
        self._custom_forge_active: bool = False
        self._custom_forge_phase: str = "idle"  # "idle" | "scanning" | "forging"
        self._resume_watch_after_custom_forge: bool = False
        self._custom_forge_cancel = threading.Event()
        self._custom_forge_scan: CustomForgeScanResult | None = None
        self._custom_forge_progress: dict[str, Any] | None = None
        self._custom_forge_last_result: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def startup(self) -> None:
        self.log(f"Völundr Web UI initialized (config: {self.config_path})")
        if self._auto_watch:
            try:
                self.start_watching()
            except Exception as exc:
                self._set_error(f"Auto Forge failed to start: {exc}")

    def shutdown(self) -> None:
        self._custom_forge_cancel.set()
        self.pause_watching()
        with self._lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
        for q in subs:
            try:
                q.put_nowait({"event": "shutdown", "data": {}})
            except queue.Full:
                pass

    # ------------------------------------------------------------------
    # State & Config Accessors
    # ------------------------------------------------------------------
    @property
    def config(self) -> PipelineConfig:
        with self._lock:
            return self._config

    def reload_config(self, *, restart_watcher_if_running: bool = True) -> PipelineConfig:
        was_watching = False
        with self._lock:
            was_watching = self._watching
        if was_watching and restart_watcher_if_running:
            self.pause_watching()

        fresh = load_config(self.config_path)
        ensure_local_directories(fresh)
        with self._lock:
            self._config = fresh
            self._last_error = None
            if not restart_watcher_if_running and self._watcher is not None:
                self._watcher.update_config(fresh)

        self.log("Configuration reloaded cleanly.")
        self._broadcast_state()

        if was_watching and restart_watcher_if_running:
            self.start_watching()
        return fresh

    def current_status_badge(self) -> str:
        with self._lock:
            if self._last_error:
                return "error"
            if self._busy_job or self._scan_in_progress or self._custom_forge_active:
                return "forging"
            if self._watching:
                return "watching"
            return "paused"

    def _session_summary_dict(self) -> dict[str, Any]:
        saved = max(0, self._session_source_bytes - self._session_output_bytes)
        pct = ((saved / self._session_source_bytes) * 100.0) if self._session_source_bytes > 0 else 0.0
        return {
            "forged_count": self._session_forged,
            "quarantined_count": self._session_quarantined,
            "action_needed_count": self._session_action_needed,
            "error_count": self._session_errors,
            "source_bytes": self._session_source_bytes,
            "output_bytes": self._session_output_bytes,
            "bytes_saved": saved,
            "percent_saved": round(pct, 1),
        }

    def reset_session_summary(self) -> dict[str, Any]:
        with self._lock:
            self._session_forged = 0
            self._session_quarantined = 0
            self._session_action_needed = 0
            self._session_errors = 0
            self._session_source_bytes = 0
            self._session_output_bytes = 0
            summary = self._session_summary_dict()
        self._broadcast_state()
        return summary

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._config
            return {
                "state": self.current_status_badge(),
                "watching": self._watching,
                "scanning": self._scan_in_progress,
                "active_job": self._busy_job,
                "last_error": self._last_error,
                "custom_forge_locked": self._custom_forge_active,
                "forge_progress": self._forge_progress,
                "session_summary": self._session_summary_dict(),
                "held_missing_keys": list(self._held_missing_keys.values()),
                "held_downgrades": list(self._held_downgrades.values()),
                "config_path": str(cfg.config_path),
                "platform_key": cfg.platform_key,
                "paths": {
                    "watch_dir": str(cfg.paths.watch_dir),
                    "library_root": str(cfg.paths.library_root),
                    "staging_dir": str(cfg.paths.staging_dir),
                    "processed_dir": str(cfg.paths.processed_dir),
                    "quarantine_dir": str(cfg.paths.quarantine_dir),
                },
                "activity": list(self._activity),
                "logs": list(self._logs)[-250:],
            }

    # ------------------------------------------------------------------
    # SSE Pub/Sub
    # ------------------------------------------------------------------
    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=MAX_SUBSCRIBER_QUEUE)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _emit(self, event: str, data: dict[str, Any]) -> None:
        payload = {"event": event, "data": data}
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(payload)
                except queue.Empty:
                    pass

    def _broadcast_state(self) -> None:
        with self._lock:
            data = {
                "state": self.current_status_badge(),
                "watching": self._watching,
                "scanning": self._scan_in_progress,
                "active_job": self._busy_job,
                "last_error": self._last_error,
                "custom_forge_locked": self._custom_forge_active,
                "forge_progress": self._forge_progress,
                "session_summary": self._session_summary_dict(),
            }
        self._emit("state", data)

    def _on_forge_progress(self, payload: dict[str, Any]) -> None:
        active = bool(payload.get("active"))
        with self._lock:
            self._forge_progress = dict(payload) if active else None
        self._emit("forge_progress", payload)

    def log(self, message: str, *, level: str | None = None) -> None:
        entry = {
            "time": _now_hms(),
            "level": level or classify_log_level(message),
            "message": message,
        }
        with self._lock:
            self._logs.append(entry)
        self._emit("log", entry)

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()
        self._emit("logs_cleared", {})

    def _set_error(self, message: str) -> None:
        with self._lock:
            self._last_error = message
        self.log(f"✖ {message}", level="error")
        self._broadcast_state()

    # ------------------------------------------------------------------
    # Activity Ledger Helpers
    # ------------------------------------------------------------------
    def _on_job_start(self, source_label: str, detail: str) -> None:
        with self._lock:
            self._busy_job = f"{source_label} — {detail}"
            row_id = self._next_row_id
            self._next_row_id += 1
            self._active_row_id = row_id
            row = {
                "id": row_id,
                "time": _now_hms(),
                "source": source_label,
                "status": "FORGING...",
                "detail": detail,
                "notices": [],
                "errors": [],
            }
            self._activity.appendleft(row)
        self._emit("activity", row)
        self._broadcast_state()

    def _finalize_active_row(self, finished_row: dict[str, Any]) -> None:
        with self._lock:
            self._busy_job = None
            target_id = self._active_row_id
            self._active_row_id = None
            updated = False
            if target_id is not None:
                for idx, existing in enumerate(self._activity):
                    if existing.get("id") == target_id:
                        finished_row["id"] = target_id
                        self._activity[idx] = finished_row
                        updated = True
                        break
            if not updated:
                finished_row["id"] = self._next_row_id
                self._next_row_id += 1
                self._activity.appendleft(finished_row)
        self._emit("activity_update" if updated else "activity", finished_row)
        self._broadcast_state()

    def _on_outcome(self, outcome: RoutingOutcome) -> None:
        src_key = str(outcome.source_path)
        with self._lock:
            if outcome.routed_files:
                self._session_forged += len(outcome.routed_files)
                self._session_source_bytes += outcome.source_bytes
                self._session_output_bytes += outcome.output_bytes
                self._held_missing_keys.pop(src_key, None)
                self._held_downgrades.pop(src_key, None)
            if outcome.quarantined_files:
                self._session_quarantined += len(outcome.quarantined_files)
                self._held_missing_keys.pop(src_key, None)
                self._held_downgrades.pop(src_key, None)
            if outcome.downgrade_prompts and not outcome.routed_files and not outcome.quarantined_files:
                self._held_downgrades[src_key] = {
                    "source_path": src_key,
                    "source_name": outcome.source_path.name,
                    "prompts": [
                        {
                            "family_id": dp.family_id,
                            "incoming_version": dp.incoming_version,
                            "nas_version": dp.nas_version,
                            "nas_donor_name": dp.nas_donor_name,
                            "reason": dp.reason,
                        }
                        for dp in outcome.downgrade_prompts
                    ],
                }
            if outcome.missing_keys and not outcome.routed_files and not outcome.quarantined_files:
                self._held_missing_keys[src_key] = {
                    "source_path": src_key,
                    "source_name": outcome.source_path.name,
                    "requirements": [
                        {
                            "key_kind": mk.key_kind,
                            "console": mk.console,
                            "required_files": mk.required_files,
                            "reason": mk.reason,
                            "item_name": mk.item_name or outcome.source_path.name,
                        }
                        for mk in outcome.missing_keys
                    ],
                }
            if outcome.action_required:
                self._session_action_needed += 1
            if outcome.item_errors:
                self._session_errors += len(outcome.item_errors)
        row = summarize_outcome(outcome)
        self._finalize_active_row(row)
        if outcome.keys_installed:
            self.log(f"🔑 Installed keys: {', '.join(outcome.keys_installed)}", level="success")
            try:
                self.reload_config(restart_watcher_if_running=False)
            except ConfigError:
                pass
            self.retry_held_missing_keys()
        elif outcome.missing_keys and not outcome.routed_files and not outcome.quarantined_files:
            for mk in outcome.missing_keys:
                self.log(f"⏸ Held {row['source']}: {mk.reason}", level="warn")
            self._broadcast_state()
        elif outcome.downgrade_prompts and not outcome.routed_files and not outcome.quarantined_files:
            for dp in outcome.downgrade_prompts:
                self.log(f"⏸ Held {row['source']}: {dp.reason}", level="warn")
            self._broadcast_state()
        elif outcome.routed_files:
            names = ", ".join(p.name for p in outcome.routed_files[:3])
            self.log(f"✔ Forged {row['source']} -> {names}", level="success")
        elif outcome.quarantined_files:
            self.log(f"⚠ Quarantined {row['source']}: {row['detail']}", level="warn")
        elif outcome.action_required:
            self.log(f"⚠ Action Needed for {row['source']}: {row['detail']}", level="warn")
        for notice in outcome.user_notices:
            if not (outcome.missing_keys and not outcome.routed_files and not outcome.quarantined_files):
                self.log(f"ℹ Tip: {notice}", level="info")
        for err in outcome.item_errors:
            self.log(f"✖ Item error: {err}", level="error")

    def retry_held_missing_keys(self) -> int:
        """Retry forging any ROMs currently held for missing keys/licenses."""
        with self._lock:
            held_entries = list(self._held_missing_keys.values())
            self._held_missing_keys.clear()
            watcher = self._watcher if self._watching else None
        self._broadcast_state()
        requeued = 0
        if watcher is not None:
            requeued = watcher.retry_held_batches()
        if requeued > 0:
            return requeued
        existing = [Path(e["source_path"]) for e in held_entries if Path(e["source_path"]).exists()]
        if existing:
            self.forge_uploaded_files_async(existing)
            return len(existing)
        return 0

    def dismiss_held_missing_keys(self) -> int:
        """Dismiss the Missing Key banner while leaving held files untouched in `drop/`."""
        with self._lock:
            count = len(self._held_missing_keys)
            paths = {Path(k) for k in self._held_missing_keys}
            self._held_missing_keys.clear()
            watcher = self._watcher
        if watcher is not None and paths:
            watcher.dismiss_held_batches(paths)
        self._broadcast_state()
        return count

    def confirm_held_downgrades(self) -> int:
        """Confirm downgrading all currently held older Switch updates."""
        with self._lock:
            held_entries = list(self._held_downgrades.values())
            self._held_downgrades.clear()
            watcher = self._watcher if self._watching else None
        self._broadcast_state()
        requeued = 0
        if watcher is not None:
            requeued = watcher.confirm_downgrade_batches()
        if requeued > 0:
            return requeued
        existing = [Path(e["source_path"]) for e in held_entries if Path(e["source_path"]).exists()]
        if existing:
            with self._lock:
                for p in existing:
                    self._allow_downgrade_upload_paths.add(p.resolve())
            self.forge_uploaded_files_async(existing)
            return len(existing)
        return 0

    def dismiss_held_downgrades(self) -> int:
        """Dismiss held Switch downgrade prompts while keeping existing NAS versions."""
        with self._lock:
            count = len(self._held_downgrades)
            paths = {Path(k).resolve() for k in self._held_downgrades}
            self._held_downgrades.clear()
            watcher = self._watcher
        if watcher is not None and paths:
            watcher.dismiss_downgrade_batches(paths)
        self._broadcast_state()
        return count

    def _on_error(self, path: Path, exc: Exception) -> None:
        with self._lock:
            self._session_errors += 1
        row = {
            "time": _now_hms(),
            "source": path.name,
            "status": "ERROR",
            "detail": str(exc),
            "notices": [],
            "errors": [str(exc)],
        }
        self._finalize_active_row(row)
        self.log(f"✖ ERROR ({path.name}): {exc}", level="error")

    # ------------------------------------------------------------------
    # Watcher & One-Shot Scan Controls
    # ------------------------------------------------------------------
    def start_watching(self) -> bool:
        with self._lock:
            if self._custom_forge_active:
                raise CustomForgeConflictError("Auto Forge cannot start while Custom Forge is running.")
            if self._watching and self._watcher is not None:
                return False
            cfg = load_config(self.config_path)
            ensure_local_directories(cfg)
            self._config = cfg
            self._last_error = None
            watcher = PipelineWatcher(
                cfg,
                on_event_log=lambda msg: self.log(msg),
                on_outcome=self._on_outcome,
                on_error=self._on_error,
                on_job_start=self._on_job_start,
                on_progress=self._on_forge_progress,
            )
            watcher.start_background(scan_existing=True)
            self._watcher = watcher
            self._watching = True
        self.log(f"Auto Forge started — watching {cfg.paths.watch_dir}")
        self._broadcast_state()
        return True

    def pause_watching(self) -> bool:
        with self._lock:
            watcher = self._watcher
            self._watcher = None
            was_watching = self._watching
            self._watching = False
            self._busy_job = None
        if watcher is not None:
            watcher.stop(timeout=15.0)
        if was_watching:
            self.log("Auto Forge paused.")
            self._broadcast_state()
        return was_watching

    def trigger_scan_async(self, *, dry_run: bool = False) -> bool:
        with self._lock:
            if self._custom_forge_active:
                raise CustomForgeConflictError("Forge Now cannot start while Custom Forge is running.")
            if self._scan_in_progress:
                return False
            self._scan_in_progress = True
            cfg = self._config
        self._broadcast_state()

        def _worker() -> None:
            try:
                self.log(f"Forge Now scan started ({'dry-run' if dry_run else 'live'})...")
                outcomes, errors = scan_watch_dir_once(
                    cfg,
                    dry_run=dry_run,
                    verify_stability=True,
                    on_outcome=self._on_outcome,
                    on_error=self._on_error,
                    on_job_start=self._on_job_start,
                    on_progress=self._on_forge_progress,
                    hold_on_missing_key=not dry_run,
                    hold_on_switch_downgrade=not dry_run,
                )
                self.log(
                    f"Forge Now complete: {len(outcomes)} item(s) processed, {errors} error(s).",
                    level="warn" if errors else "success",
                )
            except Exception as exc:
                self._set_error(f"Forge Now failed: {exc}")
            finally:
                with self._lock:
                    self._scan_in_progress = False
                    self._busy_job = None
                    self._forge_progress = None
                self._emit("forge_progress", {"active": False})
                self._broadcast_state()

        t = threading.Thread(target=_worker, name="volundr-web-scan", daemon=True)
        t.start()
        return True

    def forge_uploaded_files_async(self, paths: list[Path]) -> bool:
        """
        Immediately forge freshly uploaded files when Auto Forge is paused (mirrors
        Desktop GUI drag-and-drop). When Auto Forge is already running, `PipelineWatcher`
        picks up the atomically-renamed files in `watch_dir` automatically.
        """
        if not paths:
            return False
        with self._lock:
            if self._custom_forge_active:
                raise CustomForgeConflictError("Upload forging is paused while Custom Forge is running.")
            if self._watching:
                return True
            if self._scan_in_progress:
                return False
            self._scan_in_progress = True
            cfg = self._config
        self._broadcast_state()

        def _worker() -> None:
            active_cfg = cfg
            try:
                key_files = [p for p in paths if p.is_file() and is_recognized_key_or_tsv_drop(p)]
                rom_files = [p for p in paths if p not in key_files and p.exists()]
                batches: list[tuple[str, list[Path]]] = [("single", [kp]) for kp in key_files]
                batches.extend(group_ingestion_batches(rom_files, active_cfg))
                total = len(batches)
                for idx, (b_kind, batch) in enumerate(batches, start=1):
                    src_label = (
                        f"{batch[0].name} (+{len(batch) - 1})"
                        if len(batch) > 1
                        else batch[0].name
                    )
                    detail = (
                        f"({idx}/{total}) Forging uploaded file..."
                        if total > 1
                        else "Forging uploaded file..."
                    )
                    self._on_job_start(src_label, detail)
                    self._on_forge_progress({
                        "active": True,
                        "mode": "upload",
                        "current_index": idx,
                        "total_items": total,
                        "current_label": src_label,
                        "tool_detail": "Forging...",
                        "tool_percent": None,
                        "overall_percent": ((idx - 1) / max(1, total)) * 100.0,
                    })

                    def _on_up_tick(upd: ToolProgressUpdate, _i=idx, _t=total, _lbl=src_label) -> None:
                        tdet = f"{upd.tool_label} {upd.percent:.0f}%" if upd.percent is not None else upd.tool_label
                        self._on_forge_progress({
                            "active": True,
                            "mode": "upload",
                            "current_index": _i,
                            "total_items": _t,
                            "current_label": _lbl,
                            "tool_detail": tdet,
                            "tool_percent": upd.percent,
                            "overall_percent": (((_i - 1) + ((upd.percent or 0.0) / 100.0)) / max(1, _t)) * 100.0,
                        })

                    try:
                        with self._lock:
                            allow_dg = any(p.resolve() in self._allow_downgrade_upload_paths for p in batch)
                            if allow_dg:
                                for p in batch:
                                    self._allow_downgrade_upload_paths.discard(p.resolve())
                        with capture_stream_progress(_on_up_tick):
                            outcome = execute_ingestion_batch(
                                b_kind,
                                batch,
                                active_cfg,
                                dry_run=False,
                                hold_on_missing_key=True,
                                hold_on_switch_downgrade=not allow_dg,
                                allow_switch_downgrade=allow_dg,
                            )
                        if outcome.keys_installed:
                            try:
                                active_cfg = load_config(
                                    active_cfg.config_path,
                                    platform_override=active_cfg.platform_key,
                                )
                            except ConfigError:
                                pass
                        self._on_outcome(outcome)
                    except Exception as exc:
                        self._on_error(batch[0], exc)
            except Exception as exc:
                self._set_error(f"Upload forge failed: {exc}")
            finally:
                with self._lock:
                    self._scan_in_progress = False
                    self._busy_job = None
                    self._forge_progress = None
                self._emit("forge_progress", {"active": False})
                self._broadcast_state()

        t = threading.Thread(target=_worker, name="volundr-web-upload-forge", daemon=True)
        t.start()
        return True

    # ------------------------------------------------------------------
    # Custom Forge (In-Place Library Forging)
    # ------------------------------------------------------------------
    def custom_forge_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self._custom_forge_active,
                "phase": self._custom_forge_phase,
                "scan": scan_result_to_dict(self._custom_forge_scan) if self._custom_forge_scan else None,
                "progress": self._custom_forge_progress,
                "last_result": self._custom_forge_last_result,
                "default_target": str(self._config.paths.library_root),
                "default_backup": str(self._config.paths.processed_dir / "custom_forge_backups"),
            }

    def start_custom_forge_scan_async(
        self,
        target_dir: Path,
        options: CustomForgeOptions,
    ) -> bool:
        with self._lock:
            if self._custom_forge_phase != "idle":
                raise CustomForgeConflictError(f"Custom Forge is already {self._custom_forge_phase}.")
            self._custom_forge_phase = "scanning"
            self._custom_forge_cancel.clear()
            self._custom_forge_progress = {"phase": "scanning", "files_scanned": 0}
            cfg = self._config

        def _worker() -> None:
            try:
                res = scan_library(
                    target_dir,
                    cfg,
                    options,
                    on_progress=lambda p: self._emit("custom_forge_scan_progress", p),
                    cancel_event=self._custom_forge_cancel,
                )
                with self._lock:
                    self._custom_forge_scan = res
                    self._custom_forge_phase = "idle"
                    self._custom_forge_progress = None
                self._emit("custom_forge_scan_done", scan_result_to_dict(res))
            except Exception as exc:
                with self._lock:
                    self._custom_forge_phase = "idle"
                    self._custom_forge_progress = None
                self.log(f"✖ Custom Forge scan failed: {exc}", level="error")
                self._emit("custom_forge_scan_done", {"error": str(exc)})

        threading.Thread(target=_worker, name="volundr-web-cf-scan", daemon=True).start()
        return True

    def replan_custom_forge(self, options: CustomForgeOptions) -> dict[str, Any]:
        with self._lock:
            if self._custom_forge_scan is None:
                raise ValueError("No Custom Forge scan cached yet — run a scan first.")
            if self._custom_forge_phase != "idle":
                raise CustomForgeConflictError(f"Cannot replan while Custom Forge is {self._custom_forge_phase}.")
            updated = replan_items(self._custom_forge_scan, self._config, options)
            self._custom_forge_scan = updated
            return scan_result_to_dict(updated)

    def start_custom_forge_run_async(
        self,
        item_ids: list[str],
        options: CustomForgeOptions,
    ) -> bool:
        with self._lock:
            if self._custom_forge_phase != "idle":
                raise CustomForgeConflictError(f"Custom Forge is already {self._custom_forge_phase}.")
            if self._scan_in_progress or self._busy_job is not None:
                raise CustomForgeConflictError("Cannot start Custom Forge while a drop-folder scan/job is active.")
            if self._custom_forge_scan is None:
                raise ValueError("No Custom Forge scan cached yet — run a scan first.")
            by_id = {it.item_id: it for it in self._custom_forge_scan.items}
            selected = [by_id[iid] for iid in item_ids if iid in by_id and by_id[iid].status == "actionable"]
            if not selected:
                raise ValueError("No actionable items selected to forge.")
            root_dir = self._custom_forge_scan.root_dir
            cfg = self._config
            self._custom_forge_active = True
            self._custom_forge_phase = "forging"
            self._custom_forge_cancel.clear()
            self._custom_forge_progress = {"active": True, "overall_percent": 0.0}
            was_watching = self._watching
            self._resume_watch_after_custom_forge = was_watching

        if was_watching:
            self.pause_watching()
        self._broadcast_state()

        def _worker() -> None:
            try:
                res = execute_custom_forge(
                    selected,
                    root_dir,
                    cfg,
                    options,
                    on_progress=self._on_cf_progress,
                    on_item_update=lambda r: self._emit("custom_forge_item", {
                        "item_id": r.item_id,
                        "display_name": r.display_name,
                        "status": r.status,
                        "bytes_saved": r.bytes_saved,
                        "message": r.message,
                        "error": r.error,
                    }),
                    on_log=lambda m: self.log(f"[Custom Forge] {m}"),
                    cancel_event=self._custom_forge_cancel,
                )
                res_dict = run_result_to_dict(res)
                with self._lock:
                    self._custom_forge_last_result = res_dict
                self._emit("custom_forge_done", res_dict)
            except Exception as exc:
                self.log(f"✖ Custom Forge failed: {exc}", level="error")
                self._emit("custom_forge_done", {"error": str(exc)})
            finally:
                resume_watch = False
                with self._lock:
                    self._custom_forge_active = False
                    self._custom_forge_phase = "idle"
                    self._custom_forge_progress = None
                    resume_watch = self._resume_watch_after_custom_forge
                    self._resume_watch_after_custom_forge = False
                self._broadcast_state()
                if resume_watch:
                    try:
                        self.start_watching()
                    except Exception:
                        pass

        threading.Thread(target=_worker, name="volundr-web-cf-run", daemon=True).start()
        return True

    def _on_cf_progress(self, payload: dict[str, Any]) -> None:
        with self._lock:
            self._custom_forge_progress = dict(payload)
        self._emit("custom_forge_progress", payload)

    def cancel_custom_forge(self) -> bool:
        self._custom_forge_cancel.set()
        return True

    # ------------------------------------------------------------------
    # Mod Sync Cache
    # ------------------------------------------------------------------
    def set_mod_scan_cache(self, cache: _ModScanCache) -> None:
        with self._lock:
            self._mod_cache = cache

    def get_mod_scan_cache(self) -> _ModScanCache | None:
        with self._lock:
            return self._mod_cache
