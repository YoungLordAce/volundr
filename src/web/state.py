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
from src.models import PipelineConfig, RoutingOutcome
from src.router import execute_ingestion_batch, group_ingestion_batches
from src.watcher import PipelineWatcher, scan_watch_dir_once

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

        self.log("Configuration reloaded cleanly.")
        self._broadcast_state()

        if was_watching and restart_watcher_if_running:
            self.start_watching()
        return fresh

    def current_status_badge(self) -> str:
        with self._lock:
            if self._last_error:
                return "error"
            if self._busy_job or self._scan_in_progress:
                return "forging"
            if self._watching:
                return "watching"
            return "paused"

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._config
            return {
                "state": self.current_status_badge(),
                "watching": self._watching,
                "scanning": self._scan_in_progress,
                "active_job": self._busy_job,
                "last_error": self._last_error,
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
            }
        self._emit("state", data)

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
        row = summarize_outcome(outcome)
        self._finalize_active_row(row)
        if outcome.keys_installed:
            self.log(f"🔑 Installed keys: {', '.join(outcome.keys_installed)}", level="success")
            try:
                self.reload_config(restart_watcher_if_running=False)
            except ConfigError:
                pass
        elif outcome.routed_files:
            names = ", ".join(p.name for p in outcome.routed_files[:3])
            self.log(f"✔ Forged {row['source']} -> {names}", level="success")
        elif outcome.quarantined_files:
            self.log(f"⚠ Quarantined {row['source']}: {row['detail']}", level="warn")
        elif outcome.action_required:
            self.log(f"⚠ Action Needed for {row['source']}: {row['detail']}", level="warn")
        for notice in outcome.user_notices:
            self.log(f"ℹ Tip: {notice}", level="info")
        for err in outcome.item_errors:
            self.log(f"✖ Item error: {err}", level="error")

    def _on_error(self, path: Path, exc: Exception) -> None:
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
                    try:
                        outcome = execute_ingestion_batch(b_kind, batch, active_cfg, dry_run=False)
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
                self._broadcast_state()

        t = threading.Thread(target=_worker, name="volundr-web-upload-forge", daemon=True)
        t.start()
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
