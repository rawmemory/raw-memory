"""CLI for Context Hub v2 Channel Collectors (`doctor`, `sync`, `watch`, `import-chat`, `import-im`, `service`, `readiness`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from context_hub.atomic_io import ensure_valid_tempdir
from context_hub.diagnostics_log import (
    DiagnosticsLogger,
    make_signature,
    scrub_diagnostic_text,
    scrub_secrets_only,
)
from context_hub.mcp_server import default_data_dir
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

from .ai_chat import AIChatCollector, parse_export_file
from .audio import (
    AudioCollector,
    GoogleDriveAudioTransport,
    WebDAVAudioTransport,
    build_audio_soak_report,
    discover_audio_paths,
    ensure_sensevoice_models,
    probe_cloud_endpoints,
)
from .browser import BrowserHistoryCollector
from .capture_conversations import PROVIDERS
from .chat import (
    ChatInboxCollector,
    _decode_chat_bytes,
    default_chat_inbox_dir,
    load_chat_allowlist,
    parse_chat_export_file,
    parse_pasted_chat_text,
)
from .clipcontext import ClipContextCollector
from .registry import list_channel_specs
from .runtime import (
    CheckpointBackend,
    Collector,
    DirectHubSink,
    HttpHubSink,
    HubCheckpointStore,
    HubSink,
    StandaloneCheckpointStore,
    is_loopback_url,
    is_privacy_paused,
    open_loopback_aware,
    run_collector,
    watch_collectors,
)
from .service import (
    DEFAULT_WATCH_COLLECTORS,
    build_readiness_report,
    install_macos_services,
    macos_services_status,
    rotate_dream_logs,
    uninstall_macos_services,
)
from .window import WindowFocusCollector

SINGLE_COLLECTOR_NAMES = (
    "ai_chat",
    "clipcontext",
    "audio",
    "browser",
    "window",
    "chat",
)
ALL_COLLECTOR_CHOICES = ("all", *SINGLE_COLLECTOR_NAMES)


def _parse_collector_selection(selected: str) -> list[str]:
    """Parse `'all'`, a single collector name, or a comma-separated list like `'ai_chat,browser,clipcontext,window'`."""
    raw = [tok.strip() for tok in str(selected or "all").split(",") if tok.strip()]
    if not raw or "all" in raw:
        return list(SINGLE_COLLECTOR_NAMES)
    out: list[str] = []
    for tok in raw:
        if tok not in SINGLE_COLLECTOR_NAMES:
            raise ValueError(
                f"Unknown collector: {tok!r} (valid: {', '.join(ALL_COLLECTOR_CHOICES)})"
            )
        if tok not in out:
            out.append(tok)
    return out


_CURATION_LOG_MAX_BYTES = 4 * 1024 * 1024
LOW_DISK_WARN_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB
LOW_DISK_PAUSE_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB
_LOW_DISK_WARN_COOLDOWN_SECONDS = 900.0
_WATCH_HOOK_ERROR_COOLDOWN_SECONDS = 300.0
_DREAM_LOG_ROTATE_INTERVAL_SECONDS = 300.0
_SEMANTIC_BACKFILL_INTERVAL_SECONDS = 150.0
_SEMANTIC_BACKFILL_DEFAULT_LIMIT = 32
_SEMANTIC_BACKFILL_DEFAULT_BUDGET_S = 4.5
_SEMANTIC_BACKFILL_PURGE_INTERVAL_SECONDS = 900.0


def _existing_ancestor(path: Path) -> Path:
    cur = Path(path).expanduser()
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return cur


def check_disk_space(
    data_dir: Path,
    *,
    warn_bytes: int = LOW_DISK_WARN_BYTES,
    pause_bytes: int = LOW_DISK_PAUSE_BYTES,
    usage_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Inspect free disk space on the filesystem backing `data_dir`.

    Returns a structured status dict with `level` in `{"ok", "warn", "critical", "unknown"}`
    and `pause_backfill=True` whenever free space drops below `pause_bytes` (`1 GiB` default).
    """
    probe_fn = usage_fn or shutil.disk_usage
    target = _existing_ancestor(data_dir)
    try:
        usage = probe_fn(target)
        free_bytes = int(usage.free)
        total_bytes = int(usage.total)
    except OSError:
        return {
            "ok": False,
            "level": "unknown",
            "free_bytes": None,
            "total_bytes": None,
            "free_gib": None,
            "warn_bytes": int(warn_bytes),
            "pause_bytes": int(pause_bytes),
            "pause_backfill": False,
        }
    if free_bytes < pause_bytes:
        level = "critical"
        pause_backfill = True
    elif free_bytes < warn_bytes:
        level = "warn"
        pause_backfill = False
    else:
        level = "ok"
        pause_backfill = False
    return {
        "ok": True,
        "level": level,
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "free_gib": round(free_bytes / (1024**3), 2),
        "warn_bytes": int(warn_bytes),
        "pause_bytes": int(pause_bytes),
        "pause_backfill": pause_backfill,
    }


class _DiskSpaceGuard:
    """Throttled low-disk monitor & backpressure guard for `raw-collectors watch`."""

    def __init__(
        self,
        data_dir: Path,
        *,
        warn_bytes: int = LOW_DISK_WARN_BYTES,
        pause_bytes: int = LOW_DISK_PAUSE_BYTES,
        cooldown_seconds: float = _LOW_DISK_WARN_COOLDOWN_SECONDS,
        stream: Any = None,
        usage_fn: Callable[[Path], Any] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir).expanduser()
        self._warn_bytes = max(0, int(warn_bytes))
        self._pause_bytes = max(0, int(pause_bytes))
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._stream = stream
        self._usage_fn = usage_fn
        self._diag = DiagnosticsLogger(self._data_dir, component="collectors")
        self._last_level: str = "ok"
        self._last_warn_mono: float | None = None
        self._suppressed: int = 0

    def check(self) -> dict[str, Any]:
        status = check_disk_space(
            self._data_dir,
            warn_bytes=self._warn_bytes,
            pause_bytes=self._pause_bytes,
            usage_fn=self._usage_fn,
        )
        level = str(status.get("level") or "unknown")
        target = self._stream if self._stream is not None else sys.stderr
        now_mono = time.monotonic()

        if level == "ok":
            if self._last_level in {"warn", "critical"}:
                ts_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                free_gib = float(status.get("free_gib") or 0.0)
                with contextlib.suppress(OSError):
                    print(
                        f"{ts_iso} [watch] Disk space recovered ({free_gib:.2f} GiB free); "
                        "background backfill active.",
                        file=target,
                        flush=True,
                    )
                self._last_level = "ok"
                self._last_warn_mono = None
                self._suppressed = 0
            return status

        if level not in {"warn", "critical"}:
            return status

        free_gib = float(status.get("free_gib") or 0.0)
        threshold_gib = (
            self._pause_bytes / (1024**3)
            if level == "critical"
            else self._warn_bytes / (1024**3)
        )
        level_changed = level != self._last_level
        cooldown_elapsed = (
            self._last_warn_mono is None
            or (now_mono - self._last_warn_mono) >= self._cooldown_seconds
        )
        if not (level_changed or cooldown_elapsed):
            self._suppressed += 1
            return status

        ts_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        suppressed = self._suppressed
        self._last_level = level
        self._last_warn_mono = now_mono
        self._suppressed = 0
        sup_note = f" [suppressed={suppressed}]" if suppressed > 0 else ""

        if level == "critical":
            detail = (
                f"CRITICAL low disk space ({free_gib:.2f} GiB free < {threshold_gib:.2f} GiB): "
                "pausing background backfill to protect SQLite WAL"
            )
        else:
            detail = f"WARNING low disk space ({free_gib:.2f} GiB free < {threshold_gib:.2f} GiB)"

        with contextlib.suppress(OSError):
            print(f"{ts_iso} [watch] {detail}{sup_note}", file=target, flush=True)
        with contextlib.suppress(Exception):
            sig = make_signature("disk_space", level)
            self._diag.emit_deduped(
                sig,
                "low_disk_space",
                cooldown_seconds=max(1.0, self._cooldown_seconds),
                severity="error" if level == "critical" else "warn",
                signature=sig,
                detail=detail,
                extra={
                    "level": level,
                    "free_bytes": status.get("free_bytes"),
                    "free_gib": free_gib,
                    "pause_backfill": bool(status.get("pause_backfill")),
                },
            )
        return status


def make_watch_hook_error_logger(
    data_dir: Path | None = None,
    *,
    stream: Any = None,
    cooldown_seconds: float = _WATCH_HOOK_ERROR_COOLDOWN_SECONDS,
) -> Callable[[str, BaseException], None]:
    """Create a throttled, sanitized logger for isolated `watch` `_on_tick` hook failures."""
    diag = DiagnosticsLogger(data_dir, component="collectors") if data_dir is not None else None
    cooldown = max(0.0, float(cooldown_seconds))
    state: dict[tuple[str, str], dict[str, Any]] = {}

    def _log(hook_name: str, exc: BaseException) -> None:
        with contextlib.suppress(Exception):
            exc_type = type(exc).__name__
            key = (str(hook_name), exc_type)
            now_mono = time.monotonic()
            rec = state.get(key)
            if rec is not None and (now_mono - float(rec["last_mono"])) < cooldown:
                rec["suppressed"] = int(rec["suppressed"]) + 1
                return
            suppressed = int(rec["suppressed"]) if rec is not None else 0
            state[key] = {"last_mono": now_mono, "suppressed": 0}
            detail = scrub_diagnostic_text(f"{exc_type}: {exc}", max_len=240)
            ts_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            sup_note = f" [suppressed={suppressed}]" if suppressed > 0 else ""
            target = stream if stream is not None else sys.stderr
            print(
                f"{ts_iso} [watch] hook '{hook_name}' isolated error: {detail}{sup_note}",
                file=target,
                flush=True,
            )
            if diag is not None:
                sig = make_signature("watch_hook", hook_name, exc_type)
                diag.emit_deduped(
                    sig,
                    "watch_hook_error",
                    cooldown_seconds=max(1.0, cooldown),
                    severity="error",
                    signature=sig,
                    detail=detail,
                    extra={"hook": hook_name, "error_type": exc_type},
                )

    return _log


class _BackgroundCurationDispatcher:
    """Non-blocking background spawner for Voice Fast-Path and Slow-Track AutoDream catch-up.

    Runs at most one detached child process at a time so `raw-collectors watch` ticks
    stay fast and never block channel syncs.
    """

    def __init__(
        self,
        store: HubStore,
        *,
        voice_due_fn: Callable[[HubStore], bool] | None = None,
        dream_due_fn: Callable[[HubStore], bool] | None = None,
        popen_fn: Callable[..., Any] | None = None,
        dream_check_interval_seconds: float = 300.0,
    ) -> None:
        self._store = store
        self._voice_due_fn = voice_due_fn
        self._dream_due_fn = dream_due_fn
        self._popen_fn = popen_fn or subprocess.Popen
        self._dream_check_interval_seconds = max(0.0, float(dream_check_interval_seconds))
        self._proc: Any = None
        self._active_kind: str | None = None
        self._next_dream_check_mono: float = 0.0
        self._next_dream_log_rotate_mono: float = 0.0

    def _maybe_rotate_dream_logs(self) -> list[str]:
        now_mono = time.monotonic()
        if now_mono < self._next_dream_log_rotate_mono:
            return []
        self._next_dream_log_rotate_mono = now_mono + self._dream_check_interval_seconds
        return rotate_dream_logs(self._store.data_dir)

    def _reap_if_done(self) -> bool:
        """Return True if a background curation process is still actively running."""
        if self._proc is None:
            return False
        if self._proc.poll() is None:
            return True
        self._proc = None
        self._active_kind = None
        return False

    def _open_log(self, filename: str) -> Any:
        logs_dir = self._store.data_dir / "logs"
        if logs_dir.is_symlink():
            raise OSError("Refusing symlink logs directory")
        logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_path = logs_dir / filename
        if log_path.is_symlink():
            raise OSError(f"Refusing symlink log file: {filename}")
        should_rotate = False
        with contextlib.suppress(OSError):
            should_rotate = log_path.exists() and log_path.stat().st_size > _CURATION_LOG_MAX_BYTES
        if should_rotate:
            prev = log_path.with_suffix(log_path.suffix + ".1")
            if prev.is_symlink():
                raise OSError(f"Refusing symlink backup log file: {prev.name}")
            with contextlib.suppress(OSError):
                os.replace(log_path, prev)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(log_path), flags, 0o600)
        try:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            return os.fdopen(fd, "a", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise

    def _spawn(self, kind: str, extra_args: list[str], log_name: str) -> str | None:
        from context_hub.dream_runner import _extended_search_path, _resolve_raw_memory_argv

        base_argv = _resolve_raw_memory_argv(self._store.data_dir)
        argv = [*base_argv, "--data-dir", str(self._store.data_dir), *extra_args]
        tmpdir = ensure_valid_tempdir()
        env = {
            **os.environ,
            "PATH": _extended_search_path(),
            "TMPDIR": tmpdir,
            "CONTEXT_HUB_DATA_DIR": str(self._store.data_dir),
        }
        try:
            fh = self._open_log(log_name)
        except OSError as exc:
            print(f"[watch] failed to open log for {kind}: {exc}", file=sys.stderr)
            return None
        try:
            proc = self._popen_fn(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=fh,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            print(f"[watch] failed to spawn {kind}: {exc}", file=sys.stderr)
            return None
        finally:
            with contextlib.suppress(OSError):
                fh.close()
        self._proc = proc
        self._active_kind = kind
        return kind

    def maybe_dispatch(self) -> str | None:
        with contextlib.suppress(Exception):
            self._maybe_rotate_dream_logs()
        if self._reap_if_done():
            return None

        voice_fn = self._voice_due_fn
        if voice_fn is None:
            from context_hub.voice_fast_path import has_due_voice_fast_path

            voice_fn = has_due_voice_fast_path

        try:
            if voice_fn(self._store):
                return self._spawn("voice_fast_path", ["dream", "voice-fast", "--json"], "voice_fast_path.log")
        except Exception as exc:
            print(f"[watch] voice fast-path check error: {exc}", file=sys.stderr)

        now_mono = time.monotonic()
        if now_mono < self._next_dream_check_mono:
            return None
        self._next_dream_check_mono = now_mono + self._dream_check_interval_seconds

        dream_fn = self._dream_due_fn
        if dream_fn is None:
            from context_hub.dream_runner import is_scheduled_dream_retry_due

            dream_fn = is_scheduled_dream_retry_due

        try:
            if dream_fn(self._store):
                return self._spawn(
                    "dream_retry",
                    ["dream", "run", "--trigger", "scheduled", "--if-due"],
                    "dream.catchup.log",
                )
        except Exception as exc:
            print(f"[watch] scheduled dream retry check error: {exc}", file=sys.stderr)
        return None

    def close(self) -> None:
        self._reap_if_done()


class _RelationsBackfillTicker:
    """Bounded background maintenance step that drains historical cross-channel relations.

    Runs inside `raw-collectors watch` ticks only while `relation_backfill_state.completed == 0`,
    caching `completed == 1` in-memory to avoid any recurring DB traffic once caught up.
    Strictly yields on `agent_pause`, `privacy_pause`, `read_only`, and SQLite lock contention.
    """

    def __init__(
        self,
        store: HubStore,
        *,
        limit: int = 400,
        time_budget_s: float = 0.4,
        backfill_fn: Callable[..., dict[str, Any]] | None = None,
        pause_check: Callable[[], bool] | None = None,
    ) -> None:
        self._store = store
        self._limit = max(1, int(limit))
        self._time_budget_s = max(0.05, float(time_budget_s))
        self._backfill_fn = backfill_fn
        self._pause_check = pause_check
        self._completed_cached = False

    def _is_paused(self) -> bool:
        if self._pause_check is not None:
            try:
                return bool(self._pause_check())
            except Exception:
                return True
        try:
            from context_hub.agent_pause import paused as agent_paused

            data_dir = self._store.data_dir
            return bool(agent_paused(data_dir) or is_privacy_paused(data_dir))
        except Exception:
            return True

    def _read_completed_state(self) -> bool | None:
        """Fast read-only check of `relation_backfill_state.completed`; returns None when SQLite is locked."""
        try:
            with self._store._tx(False) as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='relation_backfill_state' LIMIT 1"
                ).fetchone()
                if has_tbl is None:
                    return False
                row = conn.execute(
                    "SELECT completed FROM relation_backfill_state WHERE id = 1"
                ).fetchone()
                return bool(row is not None and int(row["completed"] or 0) == 1)
        except sqlite3.OperationalError:
            return None

    def maybe_step(self) -> dict[str, Any]:
        if self._completed_cached:
            return {"ok": True, "skipped": "completed", "completed": True, "processed": 0}
        if getattr(self._store, "read_only", False):
            return {"ok": False, "skipped": "read_only", "completed": False, "processed": 0}
        if self._is_paused():
            return {"ok": True, "skipped": "paused", "completed": False, "processed": 0}

        completed_state = self._read_completed_state()
        if completed_state is True:
            self._completed_cached = True
            return {"ok": True, "skipped": "completed", "completed": True, "processed": 0}
        if completed_state is None:
            return {"ok": False, "skipped": "locked", "completed": False, "processed": 0}

        bf_fn = self._backfill_fn
        if bf_fn is None:
            from context_hub.relations import backfill_relations_incremental

            bf_fn = backfill_relations_incremental

        try:
            res = bf_fn(self._store, limit=self._limit, time_budget_s=self._time_budget_s)
        except sqlite3.OperationalError:
            return {"ok": False, "skipped": "locked", "completed": False, "processed": 0}
        except Exception:
            return {"ok": False, "skipped": "error", "completed": False, "processed": 0}

        if isinstance(res, dict) and res.get("ok") and res.get("completed"):
            self._completed_cached = True
        return res if isinstance(res, dict) else {"ok": False, "skipped": "invalid_result", "completed": False, "processed": 0}


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


def _env_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(low, min(high, val))


class _SemanticBackfillStepper:
    """Bounded, strictly offline semantic vector backfill stepper for `raw-collectors watch`.

    Cures semantic index starvation across `memory`, `episode`, and `raw` without contending
    with `relations_backfill` or triggering network model downloads:
    - Silently skips when local ONNX runtime or cached model files are unavailable.
    - Respects `agent_pause`, `privacy_pause`, active `dream.lock` / `voice_fast_path.lock`,
      `read_only`, SQLite lock contention, and cooldown intervals (150s default).
    - Bounded per step (`limit=32`, `time_budget_s=4.5`, configurable via env) and gated
      by `_DiskSpaceGuard` (`< 1 GiB` pause) inside `watch:_on_tick`.
    - Alternates `episode` and `raw` ordering across ticks for fair-share progress and runs
      full ineligible/stale vector purges on a periodic cadence (`900s` default) while
      shift-left write mutations continue purging synchronously.
    """

    def __init__(
        self,
        store: HubStore,
        *,
        limit: int | None = None,
        time_budget_s: float | None = None,
        interval_seconds: float | None = None,
        purge_interval_seconds: float | None = None,
        ready_check: Callable[[], bool] | None = None,
        index_fn: Callable[..., dict[str, Any]] | None = None,
        pause_check: Callable[[], bool] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self._store = store
        self._limit = (
            max(1, min(128, int(limit)))
            if limit is not None
            else _env_int(
                "RAW_MEMORY_SEMANTIC_BACKFILL_LIMIT",
                _SEMANTIC_BACKFILL_DEFAULT_LIMIT,
                low=1,
                high=128,
            )
        )
        self._time_budget_s = (
            max(0.1, min(10.0, float(time_budget_s)))
            if time_budget_s is not None
            else _env_float(
                "RAW_MEMORY_SEMANTIC_BACKFILL_BUDGET_S",
                _SEMANTIC_BACKFILL_DEFAULT_BUDGET_S,
                low=0.1,
                high=10.0,
            )
        )
        self._interval_seconds = (
            max(0.0, float(interval_seconds))
            if interval_seconds is not None
            else _env_float(
                "RAW_MEMORY_SEMANTIC_BACKFILL_INTERVAL_SECONDS",
                _SEMANTIC_BACKFILL_INTERVAL_SECONDS,
                low=15.0,
                high=3600.0,
            )
        )
        self._purge_interval_seconds = (
            max(0.0, float(purge_interval_seconds))
            if purge_interval_seconds is not None
            else _env_float(
                "RAW_MEMORY_SEMANTIC_BACKFILL_PURGE_INTERVAL_SECONDS",
                _SEMANTIC_BACKFILL_PURGE_INTERVAL_SECONDS,
                low=0.0,
                high=86400.0,
            )
        )
        self._ready_check = ready_check
        self._index_fn = index_fn
        self._pause_check = pause_check
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._next_run_mono: float = 0.0
        self._next_purge_mono: float = 0.0
        self._tick_count: int = 0

    def _is_paused(self) -> bool:
        if self._pause_check is not None:
            try:
                return bool(self._pause_check())
            except Exception:
                return True
        try:
            from context_hub.agent_pause import paused as agent_paused
            from context_hub.dream_runner import (
                DREAM_LOCK_FILENAME,
                VOICE_FAST_PATH_LOCK_FILENAME,
                is_lock_file_active,
            )

            data_dir = self._store.data_dir
            if agent_paused(data_dir) or is_privacy_paused(data_dir):
                return True
            if is_lock_file_active(data_dir / DREAM_LOCK_FILENAME):
                return True
            return bool(is_lock_file_active(data_dir / VOICE_FAST_PATH_LOCK_FILENAME))
        except Exception:
            return True

    def _is_model_ready(self) -> bool:
        if self._ready_check is not None:
            return bool(self._ready_check())
        from context_hub.store import is_local_semantic_model_ready

        return is_local_semantic_model_ready()

    def maybe_step(self) -> dict[str, Any]:
        if (os.environ.get("RAW_MEMORY_SEMANTIC_BACKFILL_DISABLED") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            return {"ok": True, "skipped": "disabled", "total_indexed": 0}
        if getattr(self._store, "read_only", False):
            return {"ok": False, "skipped": "read_only", "total_indexed": 0}

        now_mono = float(self._monotonic_fn())
        if now_mono < self._next_run_mono:
            return {"ok": True, "skipped": "cooldown", "total_indexed": 0}
        if self._is_paused():
            return {"ok": True, "skipped": "paused", "total_indexed": 0}

        if not self._is_model_ready():
            self._next_run_mono = now_mono + self._interval_seconds
            return {"ok": True, "skipped": "model_not_ready", "total_indexed": 0}

        self._next_run_mono = now_mono + self._interval_seconds
        fn = self._index_fn or self._store.index_semantic_incremental
        kinds = (
            ("memory", "episode", "raw")
            if (self._tick_count % 2 == 0)
            else ("memory", "raw", "episode")
        )
        run_purge = now_mono >= self._next_purge_mono
        try:
            res = fn(
                kinds=kinds,
                limit=self._limit,
                time_budget_s=self._time_budget_s,
                agent=True,
                cleanup_stale_models=run_purge,
                purge_ineligible=run_purge,
                offline_only=True,
            )
        except sqlite3.OperationalError:
            return {"ok": False, "skipped": "locked", "total_indexed": 0}
        self._tick_count += 1
        if run_purge:
            self._next_purge_mono = now_mono + self._purge_interval_seconds
        if isinstance(res, dict):
            return res
        return {"ok": False, "skipped": "invalid_result", "total_indexed": 0}


def _build_collectors(
    selected: str,
    *,
    asr_mode: str = "auto",
    since_days: float | None = None,
    max_files_per_provider: int | None = None,
    data_dir: Path | None = None,
    workbench_url: str | None = None,
    background: bool = False,
) -> list[Collector]:
    names = _parse_collector_selection(selected)
    mapping: dict[str, Collector] = {
        "ai_chat": AIChatCollector(
            max_files_per_provider=max_files_per_provider,
            since_days=since_days,
            data_dir=data_dir,
        ),
        "clipcontext": ClipContextCollector(workbench_url=workbench_url),
        "audio": AudioCollector(asr_mode=asr_mode, data_dir=data_dir),
        "browser": BrowserHistoryCollector(
            since_days=since_days,
            bookmark_import_limit=96 if background else None,
            data_dir=data_dir,
        ),
        "window": WindowFocusCollector(),
        "chat": ChatInboxCollector(data_dir=data_dir),
    }
    return [mapping[name] for name in names]


def _resolve_workbench_proposal_endpoint(workbench_url: str | None = None) -> str | None:
    """Return a validated loopback `/api/v2/vault/api-key/propose` URL, or `None`."""
    raw = (
        workbench_url
        or os.environ.get("RAW_MEMORY_WORKBENCH_URL")
        or os.environ.get("CONTEXT_HUB_WORKBENCH_URL")
        or ""
    ).strip().rstrip("/")
    if not raw or not is_loopback_url(raw):
        return None
    return f"{raw}/api/v2/vault/api-key/propose"


def _make_workbench_secret_detector_hook(
    workbench_url: str | None = None,
    *,
    timeout_seconds: float = 2.0,
) -> Callable[[list[dict[str, str]], dict[str, Any]], None] | None:
    """Build a fail-safe RAM-only `HubStore` secret hook forwarding proposals to loopback Workbench."""
    endpoint = _resolve_workbench_proposal_endpoint(workbench_url)
    if endpoint is None:
        return None

    def _on_hub_secret_detected(
        candidates: list[dict[str, str]],
        event_meta: dict[str, Any],
    ) -> None:
        if not candidates:
            return
        meta = event_meta if isinstance(event_meta, dict) else {}
        t_start = meta.get("t_start")
        t_obs = meta.get("t_observed")
        try:
            eff_ts = (
                int(t_start)
                if t_start is not None and int(t_start) > 0
                else (int(t_obs) if t_obs is not None and int(t_obs) > 0 else now_ms())
            )
        except (TypeError, ValueError):
            eff_ts = now_ms()
        src_url = str(meta.get("source_url") or "").strip() or None
        src_app = str(meta.get("source_app") or meta.get("source") or "").strip() or None
        win_title = str(meta.get("source_window_title") or "").strip() or None
        concealed = bool(meta.get("concealed", False))
        vault_blind_copy = bool(meta.get("vault_blind_copy", False))
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            secret_val = str(cand.get("value") or "")
            key_tag = str(cand.get("tag") or "").strip() or None
            if not secret_val:
                continue
            payload: dict[str, Any] = {
                "secret": secret_val,
                "key_type": key_tag,
                "source_url": src_url,
                "source_app": src_app,
                "source_window_title": win_title,
                "copied_at_ms": eff_ts,
                "concealed": concealed,
                "vault_blind_copy": vault_blind_copy,
            }
            try:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                req = urllib.request.Request(
                    endpoint,
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with open_loopback_aware(req, timeout=timeout_seconds) as resp:
                    resp.read(4096)
            except Exception:  # noqa: BLE001
                # Fail-safe & zero-plaintext guarantee: never break ingest, never spool to disk,
                # and never log plaintext secrets when Workbench is down or busy.
                pass
            finally:
                payload["secret"] = ""
                payload.clear()
                secret_val = ""

    return _on_hub_secret_detected


def _build_sink_and_checkpoints(args: argparse.Namespace) -> tuple[HubSink, CheckpointBackend]:
    data_dir = Path(args.data_dir).expanduser() if args.data_dir else default_data_dir()
    if args.hub_url:
        token = args.token
        if not token:
            tok_file = data_dir / "owner.token"
            if tok_file.is_file():
                token = tok_file.read_text(encoding="ascii").strip()
        sink: HubSink = HttpHubSink(
            args.hub_url,
            owner_token=token,
            spool_dir=data_dir / "spool",
        )
        checkpoints: CheckpointBackend = StandaloneCheckpointStore(
            data_dir / "collector_checkpoints.sqlite3"
        )
        return sink, checkpoints
    store = HubStore(data_dir)
    secret_hook = _make_workbench_secret_detector_hook(getattr(args, "workbench_url", None))
    if secret_hook is not None:
        store.set_secret_detector_hook(secret_hook)
    return DirectHubSink(store), HubCheckpointStore(store)


def make_watch_tick_logger(
    data_dir: Path,
    *,
    stream: Any = None,
    heartbeat_seconds: float = 900.0,
    slow_ms: float = 2000.0,
) -> Any:
    """Create an AI-First watch tick callback that avoids noisy identical heartbeats.

    - Writes high-density scrubbed errors/slow ticks to `<data_dir>/logs/ai_diagnostics.jsonl`
      with repeat cooldowns so persistent environment errors (e.g. missing Full Disk Access)
      preserve full detail without spamming disk.
    - Prints timestamped stderr lines only on first tick, new activity, state/error changes,
      or periodic heartbeat intervals.
    """
    out_stream = stream if stream is not None else sys.stderr
    diag = DiagnosticsLogger(data_dir, component="collectors")
    state: dict[str, Any] = {
        "last_sig": None,
        "last_printed_mono": 0.0,
        "suppressed_ticks": 0,
    }

    def _on_tick(tick_reports: list[Any]) -> None:
        now_mono = time.monotonic()
        ts_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        parts: list[str] = []
        sig_parts: list[tuple[Any, ...]] = []
        has_activity = False

        verbose = diag.is_verbose()
        fmt_err = (lambda s, n: scrub_secrets_only(s, max_len=n)) if verbose else (lambda s, n: scrub_diagnostic_text(s, max_len=n))

        for r in tick_reports:
            raw_errs = (getattr(r, "errors", None) or [])[:5]
            scrubbed_errs = [fmt_err(e, 520 if verbose else 420) for e in raw_errs]
            first_err = scrubbed_errs[0] if scrubbed_errs else fmt_err(getattr(r, "message", ""), 400 if verbose else 320)
            sig_err = scrub_diagnostic_text(raw_errs[0] if raw_errs else getattr(r, "message", ""), max_len=100)
            err_frames = getattr(r, "error_frames", None) or []
            dur = int(getattr(r, "duration_ms", 0) or 0)
            created = int(getattr(r, "created", 0) or 0)
            revoked = int(getattr(r, "revoked", 0) or 0)
            spooled = int(getattr(r, "spooled", 0) or 0)
            drained = int(getattr(r, "spool_drained", 0) or 0)
            skipped_err = int(getattr(r, "skipped_errors", 0) or 0)
            status = str(getattr(r, "status", "ok") or "ok")
            collector_name = str(getattr(r, "collector", "unknown") or "unknown")
            source_name = str(getattr(r, "source", collector_name) or collector_name)

            if created > 0 or revoked > 0 or drained > 0:
                has_activity = True

            if status in {"error", "degraded"} or skipped_err > 0 or spooled > 0:
                err_sig = make_signature(collector_name, status, sig_err)
                diag.emit_deduped(
                    err_sig,
                    "collector_error" if status == "error" else "collector_warn",
                    cooldown_seconds=heartbeat_seconds,
                    severity="error" if status == "error" else "warn",
                    signature=err_sig,
                    detail=first_err or f"status={status} skipped_errors={skipped_err} spooled={spooled}",
                    dur_ms=float(dur),
                    extra={
                        "collector": collector_name,
                        "source": source_name,
                        "status": status,
                        "created": created,
                        "skipped_errors": skipped_err,
                        "spooled": spooled,
                        "errors": scrubbed_errs[:3],
                        "frames": err_frames[:16] if err_frames else None,
                    },
                )
            elif dur >= slow_ms:
                slow_sig = make_signature(collector_name, "slow")
                diag.emit_deduped(
                    slow_sig,
                    "collector_slow",
                    cooldown_seconds=300.0,
                    severity="warn",
                    signature=slow_sig,
                    detail=f"collector sync exceeded {int(slow_ms)}ms",
                    dur_ms=float(dur),
                    extra={
                        "collector": collector_name,
                        "source": source_name,
                        "created": created,
                        "scanned": int(getattr(r, "sources_scanned", 0) or 0),
                    },
                )

            err_note = f',err0="{first_err[:120]}"' if (skipped_err > 0 or status == "error") and first_err else ""
            parts.append(f"{collector_name}:{status}(+{created},err={skipped_err},spool={spooled},{dur}ms{err_note})")
            sig_parts.append((collector_name, status, skipped_err, spooled, first_err[:80]))

        cur_sig = tuple(sig_parts)
        should_print = (
            state["last_sig"] is None
            or has_activity
            or cur_sig != state["last_sig"]
            or (now_mono - state["last_printed_mono"]) >= heartbeat_seconds
        )
        if not should_print:
            state["suppressed_ticks"] += 1
            return

        suppressed = int(state["suppressed_ticks"])
        state["last_sig"] = cur_sig
        state["last_printed_mono"] = now_mono
        state["suppressed_ticks"] = 0
        suffix = f" [suppressed_idle={suppressed}]" if suppressed > 0 else ""
        print(f"{ts_iso} [watch] {' | '.join(parts)}{suffix}", file=out_stream, flush=True)

    return _on_tick


_MOBILE_ERROR_CODE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,47}$")


def _safe_mobile_error_code(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    token = value.strip()
    if not token or not _MOBILE_ERROR_CODE_RE.fullmatch(token):
        return None
    if scrub_secrets_only(token, max_len=64) != token:
        return None
    return token


def _safe_mobile_http_status(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
        return value
    return None


def _sanitize_mobile_sync_error(mobile: dict[str, Any]) -> tuple[str, int | None]:
    """Extract sanitized `(error_code, http_status)` metadata; never emit paths, secrets, or content."""
    err = _safe_mobile_error_code(mobile.get("error"))
    status = _safe_mobile_http_status(mobile.get("status"))
    if err is not None or status is not None:
        return (err or "unknown", status)
    tasks = mobile.get("tasks")
    if isinstance(tasks, dict) and tasks.get("ok") is False:
        t_err = _safe_mobile_error_code(tasks.get("error"))
        t_status = _safe_mobile_http_status(tasks.get("status"))
        return (t_err or "tasks_failed", t_status)
    feedback = mobile.get("feedback")
    if isinstance(feedback, dict) and feedback.get("ok") is False:
        f_err = _safe_mobile_error_code(feedback.get("error"))
        f_status = _safe_mobile_http_status(feedback.get("status"))
        return (f_err or "feedback_failed", f_status)
    return ("unknown", None)


def make_mobile_sync_tick_logger(
    data_dir: Path | None = None,
    *,
    stream: Any = None,
    summary_every: int = 30,
    diagnostics_cooldown_seconds: float = 900.0,
) -> Callable[[dict[str, Any] | None], None]:
    """Create a throttled, sanitized logger for per-tick mobile sync results.

    - Logs the first failure immediately with sanitized `error` / `status` metadata.
    - Suppresses identical consecutive failures, emitting a periodic summary every
      `summary_every` ticks (default 30) or immediately when the error code/status changes.
    - Logs a single recovery line when mobile sync succeeds again after failing, and stays
      silent on normal healthy ticks.
    - Never logs file paths, exception messages, private content, or secrets.
    """
    period = max(1, int(summary_every))
    diag = DiagnosticsLogger(data_dir, component="collectors") if data_dir is not None else None
    state: dict[str, Any] = {
        "last_sig": None,
        "consecutive_failures": 0,
        "suppressed": 0,
    }

    def _format_meta(err: str, status: int | None) -> str:
        return f"error={err}, status={status}" if status is not None else f"error={err}"

    def _record(mobile: dict[str, Any] | None) -> None:
        target = stream if stream is not None else sys.stderr
        if mobile is None:
            state["last_sig"] = None
            state["consecutive_failures"] = 0
            state["suppressed"] = 0
            return
        if not isinstance(mobile, dict):
            return

        if mobile.get("ok") is True:
            if mobile.get("skipped"):
                return
            if state["consecutive_failures"] > 0:
                ts_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                prev_err, prev_status = state["last_sig"] or ("unknown", None)
                total_failed = int(state["consecutive_failures"])
                suppressed = int(state["suppressed"])
                prev_meta = (
                    f"last_error={prev_err}, last_status={prev_status}"
                    if prev_status is not None
                    else f"last_error={prev_err}"
                )
                sup_note = f", suppressed={suppressed}" if suppressed > 0 else ""
                print(
                    f"{ts_iso} [watch] Mobile sync recovered after {total_failed} failed tick(s) "
                    f"({prev_meta}{sup_note}).",
                    file=target,
                    flush=True,
                )
                state["last_sig"] = None
                state["consecutive_failures"] = 0
                state["suppressed"] = 0
            return

        err, status = _sanitize_mobile_sync_error(mobile)
        sig = (err, status)
        prev_sig = state["last_sig"]
        state["consecutive_failures"] = int(state["consecutive_failures"]) + 1

        if diag is not None:
            diag_sig = make_signature("mobile_sync", err, "" if status is None else str(status))
            diag.emit_deduped(
                diag_sig,
                "mobile_sync_error",
                cooldown_seconds=diagnostics_cooldown_seconds,
                severity="warn",
                signature=diag_sig,
                detail=f"Mobile sync incomplete ({_format_meta(err, status)})",
                extra={"error": err, "status": status},
            )

        is_first = prev_sig is None
        changed = prev_sig is not None and sig != prev_sig
        suppressed = int(state["suppressed"])
        periodic_due = not is_first and not changed and (suppressed + 1) >= period

        if not (is_first or changed or periodic_due):
            state["suppressed"] = suppressed + 1
            return

        ts_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        consecutive = int(state["consecutive_failures"])
        state["last_sig"] = sig
        state["suppressed"] = 0

        extra_parts: list[str] = [_format_meta(err, status)]
        if changed and suppressed > 0:
            extra_parts.append(f"prev_suppressed={suppressed}")
        elif periodic_due:
            extra_parts.append(f"consecutive={consecutive}")
            if suppressed > 0:
                extra_parts.append(f"suppressed={suppressed}")
        meta = ", ".join(extra_parts)
        print(
            f"{ts_iso} [watch] Mobile sync incomplete ({meta}). "
            "Check mobile settings and file availability.",
            file=target,
            flush=True,
        )

    return _record


def main(argv: list[str] | None = None) -> int:
    ensure_valid_tempdir()
    parser = argparse.ArgumentParser(
        prog="context-collectors",
        description="Context Hub v2 resilient multi-channel core collectors",
    )
    parser.add_argument(
        "--data-dir",
        help="Context Hub data directory (default: ~/.local/share/context-hub-v2 or CONTEXT_HUB_DATA_DIR)",
    )
    parser.add_argument(
        "--hub-url",
        help="Push over HTTP to a running Hub (e.g. http://127.0.0.1:8741) with offline spooling; omit for direct local SQLite mode",
    )
    parser.add_argument(
        "--workbench-url",
        default=None,
        help="Loopback Workbench URL (e.g. http://127.0.0.1:8765) for in-memory Vault API key proposals",
    )
    parser.add_argument("--token", help="Owner bearer token when using --hub-url")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("channels", help="List all built-in Raw Memory core channel slots")

    audit_p = sub.add_parser("audit", help="Compare tracked local evidence with its index, returning counts only")
    audit_p.add_argument("--collector", choices=("browser", "ai_chat", "voice", "clipboard"), required=True)
    audit_p.add_argument("--days", type=int, default=7)
    audit_p.add_argument("--settle-minutes", type=int, default=10)
    audit_p.add_argument("--provider", choices=PROVIDERS, help="One local ai_chat provider (default: codex)")

    integrity_p = sub.add_parser("integrity", help="Audit one source, its local ledger and index without syncing",
                                 allow_abbrev=False)
    repair_p = sub.add_parser("repair-fts", help="Preview or confirm a targeted local search index repair",
                              allow_abbrev=False)
    for option in (integrity_p, repair_p):
        option.add_argument("--source", required=True)
        option.add_argument("--connector", required=True)
        option.add_argument("--since-ms", required=True, type=int)
        option.add_argument("--through-ms", required=True, type=int)
    repair_p.add_argument("--confirm", help="Digest of a previously reviewed preview for the same local data")
    integrity_p.add_argument("--reference", type=Path, help="Independent capture-reference-v1 file")

    doc_p = sub.add_parser("doctor", help="Inspect local core channel availability & health without mutating state")
    doc_p.add_argument(
        "--collector",
        default="all",
        help="Collector name, comma-separated list (e.g. ai_chat,browser,clipcontext,window), or 'all'",
    )
    doc_p.add_argument(
        "--since-days",
        type=float,
        default=None,
        help="Only count/select AI chat or browser records modified within the last N days",
    )
    doc_p.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Optional per-provider file cap for AI chat discovery (default: unlimited)",
    )

    sync_p = sub.add_parser("sync", help="Run one incremental checkpointed sync pass")
    sync_p.add_argument(
        "--collector",
        default="all",
        help="Collector name, comma-separated list (e.g. ai_chat,browser,clipcontext,window), or 'all'",
    )
    sync_p.add_argument("--asr-mode", default="auto", choices=("auto", "sensevoice", "existing_only"))
    sync_p.add_argument(
        "--since-days",
        type=float,
        default=None,
        help="Only sync AI chat or browser records modified within the last N days",
    )
    sync_p.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Optional per-provider file cap for AI chat sync (default: unlimited)",
    )

    watch_p = sub.add_parser("watch", help="Run resilient continuous background collector loop")
    watch_p.add_argument(
        "--collector",
        default="all",
        help="Collector name, comma-separated list (e.g. ai_chat,browser,clipcontext,window), or 'all'",
    )
    watch_p.add_argument("--asr-mode", default="auto", choices=("auto", "sensevoice", "existing_only"))
    watch_p.add_argument("--interval", type=float, default=30.0, help="Polling interval in seconds")
    watch_p.add_argument("--max-ticks", type=int, default=None, help="Optional tick limit for testing")
    watch_p.add_argument(
        "--since-days",
        type=float,
        default=None,
        help="Only watch AI chat files modified within the last N days",
    )
    watch_p.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Optional per-provider file cap for AI chat watch (default: unlimited)",
    )

    asr_download = sub.add_parser(
        "download-asr-models",
        help="Download local offline SenseVoice-Small (int8) + Silero-VAD ONNX models into user cache",
    )

    asr_download.add_argument(
        "--speaker-model", action="store_true", help="Add pinned 3D-Speaker for anonymous local turns"
    )

    sub.add_parser(
        "probe-cloud",
        help="Test live reachability & latency of Apple CloudKit, Nutstore WebDAV, and Google Drive (proxy vs direct)",
    )

    soak_p = sub.add_parser(
        "audio-soak-report",
        help="Audit live CloudKit Mac companion status, SHA-256 integrity, compression ratio, sequence gaps, and delivery latency",
    )
    soak_p.add_argument("--hours", type=float, default=72.0, help="Lookback soak window in hours (default 72)")
    soak_p.add_argument("--no-probe", action="store_true", help="Skip live HTTP cloud endpoint probing")

    wd_p = sub.add_parser(
        "pull-webdav",
        help="Incrementally pull .ctxaudio.zip packets from WebDAV (e.g. Nutstore or NAS) into inbox/audio",
    )
    wd_p.add_argument("--url", required=True, help="WebDAV folder URL")
    wd_p.add_argument("--username", required=True)
    wd_p.add_argument("--password", required=True)
    wd_p.add_argument("--use-proxy", action="store_true")

    gd_p = sub.add_parser(
        "pull-gdrive",
        help="Incrementally pull .ctxaudio.zip packets from Google Drive (via system proxy if set) into inbox/audio",
    )
    gd_p.add_argument("--folder-id", required=True, help="Google Drive folder ID")
    gd_p.add_argument("--access-token", required=True, help="Google OAuth access token")

    check_p = sub.add_parser(
        "check-chat", help="Inspect a selected chat file and compare with a compatible local Hub, counts only",
    )
    check_p.add_argument("file", type=Path)

    imp_p = sub.add_parser(
        "import-chat",
        help="Import AI web JSON/ZIP (ChatGPT, Claude, DeepSeek, Gemini) and local Agent transcripts",
    )
    imp_p.add_argument(
        "--source",
        required=True,
        choices=(
            "chatgpt",
            "claude-web",
            "deepseek-web",
            "gemini-web",
            "gemini",
            "codex",
            "claude",
            "deepseek",
            "antigravity",
            "antigravity_cli",
            "atif",
            "opencode",
            "acp",
            "transcript",
            "generic",
            "auto",
        ),
    )
    imp_p.add_argument("--project", help="Explicit canonical project slug override")
    imp_p.add_argument("files", nargs="+", type=Path)

    im_p = sub.add_parser(
        "import-im",
        help="Import chat archives for manually connected device agents (JSON/JSONL/CSV/TXT/HTML/ZIP)",
    )
    im_p.add_argument("--platform", default="auto", help="Optional platform namespace hint (default: auto)")
    im_p.add_argument("--allowlist", type=Path, default=None, help="Optional chat_allowlist.json path")
    im_p.add_argument("--project", default=None, help="Optional explicit project slug")
    im_p.add_argument("files", nargs="+", type=Path)

    paste_p = sub.add_parser(
        "paste-chat",
        help="Import a copied chat thread for connected device agents from --text, --file, or stdin",
    )
    paste_p.add_argument("--session-name", default=None, help="Optional chat/group title override")
    paste_p.add_argument("--project", default=None, help="Optional project slug")
    paste_p.add_argument("--allowlist", type=Path, default=None, help="Optional chat_allowlist.json path")
    paste_p.add_argument("--text", default=None, help="Direct pasted chat text (otherwise reads --file or stdin)")
    paste_p.add_argument("--file", type=Path, default=None, help="Optional UTF-8 text file containing copied messages")

    svc_p = sub.add_parser(
        "service",
        help="Manage macOS LaunchAgents for always-on Workbench (:8765) and core background collectors",
    )
    svc_p.add_argument("action", choices=("install", "uninstall", "status"))
    svc_p.add_argument(
        "--collectors",
        default=DEFAULT_WATCH_COLLECTORS,
        help=f"Comma-separated core collectors for background watch (default: {DEFAULT_WATCH_COLLECTORS})",
    )
    svc_p.add_argument("--interval", type=float, default=60.0, help="Watch polling interval in seconds")
    svc_p.add_argument("--port", type=int, default=8765, help="Local Workbench HTTP port")
    svc_p.add_argument("--no-load", action="store_true", help="Write/remove plist files without calling launchctl")

    ready_p = sub.add_parser(
        "readiness",
        help="Emit full core channel, installed connector plugin, Hub inventory, and service readiness report",
    )
    ready_p.add_argument("--port", type=int, default=8765, help="Local Workbench HTTP port to probe")

    args = parser.parse_args(argv)
    resolved_data_dir = Path(args.data_dir).expanduser() if args.data_dir else default_data_dir()

    if args.command == "channels":
        print(json.dumps({"channels": list_channel_specs()}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "check-chat":
        from .ai_chat.coverage import check_file

        if args.hub_url or args.workbench_url or args.token:
            print(json.dumps({"status": "local_only"}))
            return 1
        try:
            result = check_file(resolved_data_dir, args.file)
        except (ValueError, RecursionError, OverflowError):
            print(json.dumps({"status": "invalid_file"}))
            return 1
        except (OSError, HubStoreError, sqlite3.Error, KeyError, TypeError):
            print(json.dumps({"status": "unavailable"}))
            return 1
        print(json.dumps(result, sort_keys=True))
        return 0

    if args.command == "repair-fts":
        from .capture_chain_repair import repair

        if args.hub_url or args.workbench_url or args.token:
            result = {"status": "local_only"}
        else:
            result = repair(resolved_data_dir, source=args.source, connector=args.connector, since_ms=args.since_ms,
                            through_ms=args.through_ms, confirm=args.confirm)
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in {"clean", "preview", "repaired"} else 2

    if args.command == "integrity":
        from .capture_integrity import run

        return run(args, resolved_data_dir)

    if args.command == "audit":
        from .capture_audit import compare_capture

        try:
            result = compare_capture(
                resolved_data_dir, args.collector, days=args.days, settle_minutes=args.settle_minutes,
                provider=args.provider,
            )
        except ValueError as exc:
            parser.error(str(exc))
        print(json.dumps(result, sort_keys=True))
        return 0 if result["status"] in {"compared", "partial"} else 1

    if args.command == "service":
        if args.action == "install":
            _parse_collector_selection(args.collectors)
            out = install_macos_services(
                data_dir=resolved_data_dir,
                collectors=args.collectors,
                interval=args.interval,
                workbench_port=args.port,
                load=not args.no_load,
            )
        elif args.action == "uninstall":
            out = uninstall_macos_services(unload=not args.no_load)
        else:
            out = macos_services_status(workbench_port=args.port)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.command == "readiness":
        rep = build_readiness_report(data_dir=resolved_data_dir, workbench_port=args.port)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0

    if args.command == "download-asr-models":
        status = ensure_sensevoice_models(speaker_model=args.speaker_model)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    if args.command == "probe-cloud":
        print(json.dumps({"endpoints": probe_cloud_endpoints()}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "audio-soak-report":
        rep = build_audio_soak_report(
            since_hours=args.hours,
            probe_cloud=not args.no_probe,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["healthy"] else 1

    if args.command == "doctor":
        cols = _build_collectors(
            args.collector,
            since_days=args.since_days,
            max_files_per_provider=args.max_files,
            data_dir=resolved_data_dir,
        )
        out = {"collectors": [c.doctor() for c in cols]}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    sink, checkpoints = _build_sink_and_checkpoints(args)

    if args.command == "pull-webdav":
        inbox = discover_audio_paths().inbox_dir
        assert inbox is not None
        transport = WebDAVAudioTransport(
            args.url,
            username=args.username,
            password=args.password,
            use_system_proxy=args.use_proxy,
        )
        rep = transport.pull_to_inbox(inbox, checkpoints)
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        return 1 if rep.errors else 0

    if args.command == "pull-gdrive":
        inbox = discover_audio_paths().inbox_dir
        assert inbox is not None
        transport = GoogleDriveAudioTransport(args.access_token, args.folder_id)
        rep = transport.pull_to_inbox(inbox, checkpoints)
        print(json.dumps(rep.to_dict(), ensure_ascii=False, indent=2))
        return 1 if rep.errors else 0

    if args.command == "sync":
        cols = _build_collectors(
            args.collector,
            asr_mode=args.asr_mode,
            since_days=args.since_days,
            max_files_per_provider=args.max_files,
            data_dir=resolved_data_dir,
            workbench_url=args.workbench_url,
        )
        reports = [run_collector(c, sink, checkpoints, data_dir=resolved_data_dir).to_dict() for c in cols]
        print(json.dumps({"reports": reports}, ensure_ascii=False, indent=2))
        return 0

    if args.command == "watch":
        cols = _build_collectors(
            args.collector,
            background=True,
            asr_mode=args.asr_mode,
            since_days=args.since_days,
            max_files_per_provider=args.max_files,
            data_dir=resolved_data_dir,
            workbench_url=args.workbench_url,
        )
        log_tick = make_watch_tick_logger(resolved_data_dir, stream=sys.stderr)
        log_mobile_sync = make_mobile_sync_tick_logger(resolved_data_dir, stream=sys.stderr)
        log_hook_error = make_watch_hook_error_logger(resolved_data_dir, stream=sys.stderr)
        disk_guard = _DiskSpaceGuard(resolved_data_dir, stream=sys.stderr)
        curation_dispatcher = (
            _BackgroundCurationDispatcher(sink.store)
            if isinstance(sink, DirectHubSink) and args.max_ticks is None
            else None
        )
        relations_backfill = (
            _RelationsBackfillTicker(sink.store, limit=400, time_budget_s=0.4)
            if isinstance(sink, DirectHubSink)
            else None
        )
        semantic_backfill = (
            _SemanticBackfillStepper(sink.store)
            if isinstance(sink, DirectHubSink)
            else None
        )
        dream_log_rotate_state: dict[str, float] = {"next_mono": 0.0}

        def _on_tick(reports: list[Any]) -> None:
            try:
                log_tick(reports)
            except Exception as exc:  # noqa: BLE001
                log_hook_error("tick_logger", exc)
            disk_status: dict[str, Any] = {"pause_backfill": False, "level": "ok"}
            try:
                disk_status = disk_guard.check()
            except Exception as exc:  # noqa: BLE001
                log_hook_error("disk_space_guard", exc)
            if isinstance(sink, DirectHubSink):
                try:
                    from context_hub.mobile_sync import sync_if_enabled

                    mobile_report = sync_if_enabled(sink.store)
                except Exception as exc:  # noqa: BLE001
                    mobile_report = {"ok": False, "error": type(exc).__name__}
                try:
                    log_mobile_sync(mobile_report)
                except Exception as exc:  # noqa: BLE001
                    log_hook_error("mobile_sync_logger", exc)
                if not disk_status.get("pause_backfill"):
                    rel_locked = False
                    if relations_backfill is not None:
                        try:
                            rel_res = relations_backfill.maybe_step()
                            rel_locked = bool(
                                isinstance(rel_res, dict) and rel_res.get("skipped") == "locked"
                            )
                        except Exception as exc:  # noqa: BLE001
                            log_hook_error("relations_backfill", exc)
                    if semantic_backfill is not None and not rel_locked:
                        try:
                            semantic_backfill.maybe_step()
                        except Exception as exc:  # noqa: BLE001
                            log_hook_error("semantic_backfill", exc)
                if curation_dispatcher is not None:
                    try:
                        curation_dispatcher.maybe_dispatch()
                    except Exception as exc:  # noqa: BLE001
                        log_hook_error("curation_dispatcher", exc)
            if curation_dispatcher is None:
                now_mono = time.monotonic()
                if now_mono >= dream_log_rotate_state["next_mono"]:
                    dream_log_rotate_state["next_mono"] = (
                        now_mono + _DREAM_LOG_ROTATE_INTERVAL_SECONDS
                    )
                    try:
                        rotate_dream_logs(resolved_data_dir)
                    except Exception as exc:  # noqa: BLE001
                        log_hook_error("dream_log_rotation", exc)

        try:
            watch_collectors(
                cols,
                sink,
                checkpoints,
                interval_seconds=args.interval,
                max_ticks=args.max_ticks,
                on_tick=_on_tick,
                pause_check=lambda: is_privacy_paused(resolved_data_dir),
                data_dir=resolved_data_dir,
            )
        finally:
            if curation_dispatcher is not None:
                curation_dispatcher.close()
        return 0

    if args.command == "import-chat":
        from collections import Counter

        from .ai_chat.web_capture import save_turns

        counts = ("created", "updated", "existing", "spooled", "deleted_skipped", "aligned", "conflicts")
        totals = dict.fromkeys(("files", "events", "errors", *counts), 0)
        warnings: Counter[str] = Counter()
        for path in args.files:
            try:
                diagnostics: dict[str, int] = {}
                events = parse_export_file(path, args.source, project=args.project, diagnostics=diagnostics)
                warnings.update(diagnostics)
                if (
                    not isinstance(sink, DirectHubSink)
                    and any(e.context.get("provider") == "antigravity-cli" for e in events)
                ):
                    raise ValueError("Standalone CLI transcripts require the local data store. Omit --hub-url.")
                archive = bool(events) and events[0].context.get("capture_method") == "archive"
                if archive:
                    if not isinstance(sink, DirectHubSink):
                        raise ValueError("Web AI archives require the local data store. Omit --hub-url.")
                    res = save_turns(sink.store, events)
                else:
                    res = sink.emit_batch(f"import-{args.source}", events)
                totals["files"] += 1
                totals["events"] += len(events)
                for key in counts:
                    totals[key] += res.get(key, 0)
            except (OSError, ValueError, HubStoreError) as exc:
                totals["errors"] += 1
                print(f"[import-chat] skipped {path}: {exc}", file=sys.stderr)
        print(json.dumps({**totals, "warnings": warnings}, ensure_ascii=False, indent=2))
        return 1 if totals["errors"] or totals["conflicts"] else 0

    if args.command == "import-im":
        al_path = args.allowlist or (default_chat_inbox_dir(resolved_data_dir) / "chat_allowlist.json")
        allowlist = load_chat_allowlist(al_path)
        totals = {"files": 0, "events": 0, "created": 0, "existing": 0, "spooled": 0, "errors": 0}
        for path in args.files:
            try:
                events = parse_chat_export_file(
                    path,
                    platform_hint=args.platform,
                    manual_import=True,
                    allowlist=allowlist,
                    project=args.project,
                )
                res = sink.emit_batch("import-im", events)
                totals["files"] += 1
                totals["events"] += len(events)
                totals["created"] += res.get("created", 0)
                totals["existing"] += res.get("existing", 0)
                totals["spooled"] += res.get("spooled", 0)
            except (OSError, ValueError, KeyError) as exc:
                totals["errors"] += 1
                print(f"[import-im] skipped {path}: {exc}", file=sys.stderr)
        print(json.dumps(totals, ensure_ascii=False, indent=2))
        return 1 if totals["errors"] else 0

    if args.command == "paste-chat":
        al_path = args.allowlist or (default_chat_inbox_dir(resolved_data_dir) / "chat_allowlist.json")
        allowlist = load_chat_allowlist(al_path)
        if allowlist.get("config_error"):
            print(json.dumps({"status": "settings_unavailable", "created": 0}))
            return 1
        if args.text is not None:
            raw_text = args.text
        elif args.file is not None:
            raw_text = _decode_chat_bytes(args.file.read_bytes())
        else:
            raw_text = sys.stdin.read()
        events = parse_pasted_chat_text(
            raw_text,
            session_name=args.session_name,
            manual_import=True,
            allowlist=allowlist,
            project=args.project,
        )
        res = sink.emit_batch("paste-chat", events) if events else {"created": 0, "existing": 0, "spooled": 0}
        print(
            json.dumps(
                {
                    "parsed": len(events),
                    "created": res.get("created", 0),
                    "existing": res.get("existing", 0),
                    "spooled": res.get("spooled", 0),
                    "privacy_default": "shareable",
                    "device_bound": True,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
