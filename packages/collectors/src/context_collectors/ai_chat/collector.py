"""Incremental auto-discovering AI Chat Collector across macOS local Agent stores."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any

from context_hub.atomic_io import atomic_write_json
from context_hub.cloud_files import is_placeholder, safe_directory
from context_hub.models import RawEventIn
from context_hub.store import HubStoreError

from ..runtime import (
    CheckpointBackend,
    HttpHubSink,
    HubSink,
    SyncReport,
    read_incremental_jsonl,
)
from .local_stores import TranscriptSnapshot, read_replica, read_session_db, replica_session
from .parsers import (
    parse_antigravity_records,
    parse_claude_code_records,
    parse_codex_file,
    parse_cursor_db,
    parse_deepseek_records,
    parse_gemini_session_file,
    parse_opencode_db,
    parse_workbuddy_or_qclaw_records,
    sqlite_chat_progress,
    standalone_brain,
)

_CODEX_SESSION_UUID_RE = re.compile(r"([0-9a-fA-F-]{36})\.jsonl(?:\.zstd?)?$")
_CAPTURE_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    HTTPException,
    sqlite3.Error,
    HubStoreError,
)

DEFAULT_MAX_CYCLE_SECONDS: float = 20.0
DEFAULT_MAX_BYTES_PER_CYCLE: int = 64 * 1024 * 1024  # 64 MiB
DEFAULT_MAX_FILES_PER_CYCLE: int | None = None
DEFAULT_CHECKPOINT_GC_INTERVAL_SECONDS: float = 86_400.0  # once per 24h
DEFAULT_CHECKPOINT_GC_MIN_AGE_DAYS: float = 7.0
DEFAULT_CHECKPOINT_GC_BATCH_SIZE: int = 2000
_CHECKPOINT_GC_DELETE_CHUNK_SIZE: int = 200
_CODEX_IDLE_COMPACT_AGE_SECONDS: float = 3600.0  # 1 hour unchanged => idle/completed
_CODEX_DEDUP_RETENTION_MS: int = 10_000  # 2x 5s cross-wire dedup window
_CODEX_ACTIVE_MAX_SEEN_TURNS: int = 256
_CODEX_IDLE_MAX_SEEN_TURNS: int = 32
_CODEX_ACTIVE_MAX_TOOL_CALLS: int = 128
_CODEX_IDLE_MAX_TOOL_CALLS: int = 32
_CODEX_GC_COMPACT_MIN_BYTES: int = 16 * 1024  # 16 KiB
_CODEX_GC_COMPACT_BATCH_SIZE: int = 200
_CHECKPOINT_GC_MARKER_FILENAME = "ai_chat_checkpoint_gc.json"
_UNSET: Any = object()


def _parse_env_float(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name)
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned in {"", "none", "unlimited", "off"}:
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return default
    if not math.isfinite(val) or val < 0:
        return default
    return val


def _parse_env_int(name: str, default: int | None) -> int | None:
    raw = os.environ.get(name)
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned in {"", "none", "unlimited", "off"}:
        return None
    try:
        val = int(cleaned)
    except ValueError:
        return default
    if val < 0:
        return default
    return val


def _validate_cycle_budget(
    max_cycle_seconds: float | None,
    max_bytes_per_cycle: int | None,
    max_files_per_cycle: int | None,
) -> tuple[float | None, int | None, int | None]:
    if max_cycle_seconds is not None:
        if (
            isinstance(max_cycle_seconds, bool)
            or not math.isfinite(float(max_cycle_seconds))
            or float(max_cycle_seconds) < 0
        ):
            raise ValueError("max_cycle_seconds must be >= 0 or None")
        max_cycle_seconds = float(max_cycle_seconds)
    if max_bytes_per_cycle is not None:
        if isinstance(max_bytes_per_cycle, bool) or int(max_bytes_per_cycle) < 0:
            raise ValueError("max_bytes_per_cycle must be >= 0 or None")
        max_bytes_per_cycle = int(max_bytes_per_cycle)
    if max_files_per_cycle is not None:
        if isinstance(max_files_per_cycle, bool) or int(max_files_per_cycle) < 0:
            raise ValueError("max_files_per_cycle must be >= 0 or None")
        max_files_per_cycle = int(max_files_per_cycle)
    return max_cycle_seconds, max_bytes_per_cycle, max_files_per_cycle


@dataclass
class _CycleBudget:
    """Bounded per-cycle work budget that always guarantees >=1 unit of forward progress."""

    max_seconds: float | None
    max_bytes: int | None
    max_files: int | None
    started_mono: float = field(default_factory=lambda: time.monotonic())
    work_units: int = 0
    bytes_processed: int = 0
    deferred: int = 0

    def exhausted(self) -> bool:
        """Return True once any configured cap is reached after >=1 unit of progress."""
        if self.work_units <= 0:
            return False
        if self.max_files is not None and self.work_units >= self.max_files:
            return True
        return self.mid_file_exhausted()

    def mid_file_exhausted(self) -> bool:
        """Check time/byte caps between batches of a single giant JSONL file."""
        if self.max_bytes is not None and self.bytes_processed >= self.max_bytes:
            return True
        return bool(
            self.max_seconds is not None
            and (time.monotonic() - self.started_mono) >= self.max_seconds
        )

    def record_bytes(self, bytes_read: int) -> None:
        if bytes_read > 0:
            self.bytes_processed += bytes_read

    def record_file_done(self) -> None:
        self.work_units += 1


@dataclass
class AIChatSyncReport(SyncReport):
    """Per-source counts contain neither session identifiers nor conversation text."""

    provider_counts: dict[str, int] = field(default_factory=dict)
    gaps: dict[str, dict[str, int]] = field(default_factory=dict)
    budget_deferred: int = 0
    bytes_processed: int = 0
    legacy_checkpoints_upgraded: int = 0
    orphaned_checkpoints_pruned: int = 0

    def gap(self, provider: str, reason: str, count: int = 1) -> None:
        if count > 0:
            counts = self.gaps.setdefault(provider, {})
            counts[reason] = counts.get(reason, 0) + count

    def to_dict(self) -> dict[str, Any]:
        return {
            **super().to_dict(),
            "provider_counts": self.provider_counts,
            "gaps": self.gaps,
            "budget_deferred": self.budget_deferred,
            "bytes_processed": self.bytes_processed,
            "legacy_checkpoints_upgraded": self.legacy_checkpoints_upgraded,
            "orphaned_checkpoints_pruned": self.orphaned_checkpoints_pruned,
            "has_gaps": bool(self.gaps or self.skipped_errors or self.spooled or self.status != "ok"),
        }


def _compact_codex_state(
    state: dict[str, Any],
    *,
    is_compressed: bool = False,
    file_mtime_ns: int = 0,
    now_ns: int | None = None,
) -> dict[str, Any]:
    """Bound Codex `seen_turns` and `tool_calls_by_id` in persisted checkpoints without breaking dedup."""
    compacted = dict(state)
    if is_compressed:
        # Compressed `.zst`/`.zstd` archives always re-parse from byte 0; incremental dedup caches are unused.
        if isinstance(compacted.get("seen_turns"), dict):
            compacted["seen_turns"] = {}
        if isinstance(compacted.get("tool_calls_by_id"), dict):
            compacted["tool_calls_by_id"] = {}
        return compacted

    eff_now_ns = time.time_ns() if now_ns is None else int(now_ns)
    is_idle = file_mtime_ns > 0 and (eff_now_ns - int(file_mtime_ns)) >= int(
        _CODEX_IDLE_COMPACT_AGE_SECONDS * 1_000_000_000
    )
    max_seen = _CODEX_IDLE_MAX_SEEN_TURNS if is_idle else _CODEX_ACTIVE_MAX_SEEN_TURNS
    max_tools = _CODEX_IDLE_MAX_TOOL_CALLS if is_idle else _CODEX_ACTIVE_MAX_TOOL_CALLS

    raw_seen = compacted.get("seen_turns")
    if isinstance(raw_seen, dict):
        cleaned_seen: dict[str, int] = {
            str(k): int(v)
            for k, v in raw_seen.items()
            if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        raw_last_ts = compacted.get("last_ts_ms")
        latest_ts_ms: int | None = (
            int(raw_last_ts)
            if isinstance(raw_last_ts, (int, float))
            and not isinstance(raw_last_ts, bool)
            and int(raw_last_ts) >= 0
            else None
        )
        for ts in cleaned_seen.values():
            if ts >= 0 and (latest_ts_ms is None or ts > latest_ts_ms):
                latest_ts_ms = ts
        if latest_ts_ms is not None:
            cutoff_ts_ms = latest_ts_ms - _CODEX_DEDUP_RETENTION_MS
            cleaned_seen = {
                k: ts for k, ts in cleaned_seen.items() if ts < 0 or ts >= cutoff_ts_ms
            }
        if len(cleaned_seen) > max_seen:
            # Prioritize recent timed turns over untimed `-1` sentinels while keeping newest entries.
            timed_items = [(k, ts) for k, ts in cleaned_seen.items() if ts >= 0]
            untimed_items = [(k, ts) for k, ts in cleaned_seen.items() if ts < 0]
            kept_timed = timed_items[-max_seen:]
            remaining_slots = max(0, max_seen - len(kept_timed))
            kept_untimed = untimed_items[-remaining_slots:] if remaining_slots > 0 else []
            keep_keys = {k for k, _ in kept_timed} | {k for k, _ in kept_untimed}
            cleaned_seen = {k: ts for k, ts in cleaned_seen.items() if k in keep_keys}
        compacted["seen_turns"] = cleaned_seen

    raw_tools = compacted.get("tool_calls_by_id")
    if isinstance(raw_tools, dict):
        cleaned_tools = {
            str(k): str(v)
            for k, v in raw_tools.items()
            if isinstance(k, str) and isinstance(v, str)
        }
        if len(cleaned_tools) > max_tools:
            keep_tool_items = list(cleaned_tools.items())[-max_tools:]
            cleaned_tools = dict(keep_tool_items)
        compacted["tool_calls_by_id"] = cleaned_tools

    return compacted


def _boundary(path: Path, *, inode: int, offset: int) -> str:
    """Check the session header and the committed tail, with bounded I/O on append."""
    if offset <= 0:
        return ""
    size = min(4096, offset)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_ino != inode or st.st_size < offset:
            raise OSError("transcript changed during read")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    with fh:
        head = fh.read(size)
        fh.seek(offset - size)
        tail = fh.read(size)
    if len(head) != size or len(tail) != size:
        raise OSError("incomplete transcript read")
    return hashlib.sha256(head + tail).hexdigest()


def _start_read(path: Path, expected_inode: int | None) -> tuple[os.stat_result, str]:
    before = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or is_placeholder(path, before) or (
        expected_inode is not None and before.st_ino != expected_inode
    ):
        raise OSError("transcript changed since discovery")
    return before, _boundary(path, inode=before.st_ino, offset=before.st_size)


def _verified_boundary_stat(
    path: Path, before: os.stat_result, original: str, *, offset: int
) -> tuple[str, os.stat_result]:
    """Never pair earlier parser state with the tail of a replacement transcript."""
    boundary = _boundary(path, inode=before.st_ino, offset=offset)
    after = path.stat(follow_symlinks=False)
    # Live writers can append during parsing. Verify the original boundary,
    # even when the committed offset is short of EOF (partial line or page).
    at_original_end = (
        boundary
        if before.st_size == offset
        else _boundary(path, inode=before.st_ino, offset=before.st_size)
    )
    if (
        after.st_ino != before.st_ino
        or after.st_size < max(before.st_size, offset)
        or (after.st_size == before.st_size and after.st_mtime_ns != before.st_mtime_ns)
        or original != at_original_end
    ):
        raise OSError("transcript changed during parse")
    return boundary, after


def _verified_boundary(
    path: Path, before: os.stat_result, original: str, *, offset: int
) -> str:
    boundary, _ = _verified_boundary_stat(path, before, original, offset=offset)
    return boundary


def _resume_jsonl(cp: dict[str, Any] | None, path: Path, inode: int, size: int) -> bool:
    """A growing file can have been rewritten in place since the last scan."""
    if not cp or cp.get("inode") != inode:
        return False
    cursor = cp.get("cursor") or {}
    offset = int(cp.get("byte_offset") or 0)
    if not 0 < offset <= size or (cursor.get("malformed") and not cursor.get("budget_paused")):
        return False
    if offset == size and cp.get("mtime_ns") != path.stat().st_mtime_ns:
        return False
    return cursor.get("boundary") == _boundary(path, inode=inode, offset=offset)


def _can_resume_turns(provider: str, state: Any) -> bool:
    """A legacy offset can land between a private request and its answer."""
    if provider not in {"antigravity", "antigravity_cli", "codex", "claude"}:
        return True
    if not isinstance(state, dict):
        return False
    if provider == "claude":
        pending = state.get("handoff_sessions")
        return isinstance(pending, list) and all(isinstance(s, str) and s for s in pending)
    return type(state.get("handoff_turn")) is bool


def _report_jsonl_gaps(report: AIChatSyncReport, provider: str, cp: dict[str, Any] | None) -> None:
    if not cp:
        return
    cursor = cp.get("cursor")
    malformed = int(
        (cursor.get("malformed") if isinstance(cursor, dict) else cp.get("malformed")) or 0
    )
    report.skipped_errors += malformed
    report.gap(provider, "malformed_records", malformed)
    if int(cp.get("byte_offset") or 0) < int(cp.get("file_size") or 0):
        report.gap(provider, "pending_tail")


@dataclass
class AIChatPaths:
    antigravity_brain: Path | None = None
    antigravity_extra_brains: tuple[Path, ...] = ()
    antigravity_session_roots: tuple[Path, ...] = ()
    codex_sessions: Path | None = None
    codex_archived: Path | None = None
    claude_projects: Path | None = None
    cursor_global_db: Path | None = None
    cursor_workspaces: Path | None = None
    opencode_db: Path | None = None
    gemini_cli_dir: Path | None = None
    workbuddy_dir: Path | None = None
    qclaw_dir: Path | None = None
    deepseek_dir: Path | None = None
    enabled_providers: set[str] = field(
        default_factory=lambda: {
            "antigravity",
            "antigravity_cli",
            "codex",
            "claude",
            "cursor",
            "opencode",
            "gemini_cli",
            "workbuddy",
            "qclaw",
            "deepseek",
            "grok-bot",
            "zcode",
            "qwen-work",
        }
    )
    # These providers are disabled until a transcript path is explicitly selected.
    grok_bot_dir: Path | None = None
    zcode_db: Path | None = None
    qwen_work_db: Path | None = None
    antigravity_cli_brain: Path | None = None


def discover_default_paths(home: Path | None = None) -> AIChatPaths:
    h = (home or Path.home()).expanduser()
    cursor_user = h / "Library" / "Application Support" / "Cursor" / "User"

    def _env_or(env_key: str, default: Path) -> Path:
        val = os.environ.get(env_key)
        return Path(val).expanduser() if val else default

    def _opt_in(key: str) -> Path | None:
        value = os.environ.get(key, "").strip()
        if not value:
            return None
        if value.startswith("~/"):
            return h / value[2:]
        path = Path(value)
        return path if path.is_absolute() else None

    antigravity_env = os.environ.get("CONTEXT_ANTIGRAVITY_BRAIN_DIR")
    antigravity_brain = (
        Path(antigravity_env).expanduser()
        if antigravity_env
        else (h / ".gemini" / "antigravity" / "brain")
    )
    extra_brains_env = os.environ.get("CONTEXT_ANTIGRAVITY_EXTRA_BRAIN_DIRS", "").strip()
    antigravity_extra_brains = tuple(
        Path(part.strip()).expanduser()
        for part in extra_brains_env.split(os.pathsep)
        if part.strip()
    )
    session_roots_raw = os.environ.get("CONTEXT_ANTIGRAVITY_SESSION_ROOTS")
    if session_roots_raw is not None:
        antigravity_session_roots = tuple(
            Path(part.strip()).expanduser()
            for part in session_roots_raw.split(os.pathsep)
            if part.strip()
        )
    elif antigravity_env:
        antigravity_session_roots = ()
    else:
        antigravity_session_roots = (
            h / "Library" / "Application Support" / "orca" / "agy-sessions",
            h / ".config" / "orca" / "agy-sessions",
        )
    codex_sessions_env = os.environ.get("CONTEXT_CODEX_SESSIONS_DIR")
    codex_sessions = (
        Path(codex_sessions_env).expanduser()
        if codex_sessions_env
        else (h / ".codex" / "sessions")
    )
    codex_archived_default = codex_sessions.parent / "archived_sessions"

    if antigravity_env:
        if antigravity_brain.name == "brain" and antigravity_brain.parent.name == "antigravity":
            gemini_cli_default = antigravity_brain.parent.parent / "tmp"
        else:
            gemini_cli_default = antigravity_brain.parent / "gemini_tmp"
    else:
        gemini_cli_default = h / ".gemini" / "tmp"

    # An existing explicit directory scope must not acquire a sibling archive.
    cli_brain: Path | None = h / ".gemini" / "antigravity-cli" / "brain"
    scoped = any(k in os.environ for k in (
        "CONTEXT_ANTIGRAVITY_BRAIN_DIR", "CONTEXT_ANTIGRAVITY_EXTRA_BRAIN_DIRS",
        "CONTEXT_ANTIGRAVITY_SESSION_ROOTS",
    ))
    if scoped:
        # Explicitly selecting the standalone archive must not relabel its
        # contents as desktop user input. Only use a path chosen by the owner.
        cli_brain = next((
            p for p in (antigravity_brain, *antigravity_extra_brains) if standalone_brain(p)
        ), None)
    return AIChatPaths(
        antigravity_brain=antigravity_brain,
        antigravity_cli_brain=cli_brain,
        antigravity_extra_brains=antigravity_extra_brains,
        antigravity_session_roots=antigravity_session_roots,
        codex_sessions=codex_sessions,
        codex_archived=_env_or("CONTEXT_CODEX_ARCHIVED_SESSIONS_DIR", codex_archived_default),
        claude_projects=_env_or("CONTEXT_CLAUDE_PROJECTS_DIR", h / ".claude" / "projects"),
        cursor_global_db=_env_or(
            "CONTEXT_CURSOR_GLOBAL_DB", cursor_user / "globalStorage" / "state.vscdb"
        ),
        cursor_workspaces=_env_or(
            "CONTEXT_CURSOR_WORKSPACES_DIR", cursor_user / "workspaceStorage"
        ),
        opencode_db=_env_or(
            "CONTEXT_OPENCODE_DB", h / ".local" / "share" / "opencode" / "opencode.db"
        ),
        gemini_cli_dir=_env_or("CONTEXT_GEMINI_CLI_DIR", gemini_cli_default),
        workbuddy_dir=_env_or("CONTEXT_WORKBUDDY_DIR", h / ".workbuddy"),
        qclaw_dir=_env_or("CONTEXT_QCLAW_DIR", h / ".qclaw" / "agents"),
        deepseek_dir=_env_or("CONTEXT_DEEPSEEK_DIR", h / ".deepseek" / "sessions"),
        grok_bot_dir=_opt_in("CONTEXT_GROK_BOT_DIR"),
        zcode_db=_opt_in("CONTEXT_ZCODE_DB"),
        qwen_work_db=_opt_in("CONTEXT_QWEN_WORK_DB"),
    )


class AIChatCollector:
    """Incrementally syncs local AI coding & chat transcripts into Context Hub v2."""

    name = "ai_chat"
    source = "ai_chat"

    def __init__(
        self,
        paths: AIChatPaths | None = None,
        *,
        max_files_per_provider: int | None = None,
        since_days: float | None = None,
        max_cycle_seconds: float | None = _UNSET,
        max_bytes_per_cycle: int | None = _UNSET,
        max_files_per_cycle: int | None = _UNSET,
        data_dir: Path | None = None,
        checkpoint_gc_interval_seconds: float = DEFAULT_CHECKPOINT_GC_INTERVAL_SECONDS,
        checkpoint_gc_min_age_days: float = DEFAULT_CHECKPOINT_GC_MIN_AGE_DAYS,
        checkpoint_gc_batch_size: int = DEFAULT_CHECKPOINT_GC_BATCH_SIZE,
    ):
        if max_files_per_provider is not None and max_files_per_provider < 0:
            raise ValueError("max_files_per_provider must be >= 0 or None")
        if since_days is not None and since_days < 0:
            raise ValueError("since_days must be >= 0 or None")
        resolved_seconds = (
            _parse_env_float("CONTEXT_AI_CHAT_MAX_CYCLE_SECONDS", DEFAULT_MAX_CYCLE_SECONDS)
            if max_cycle_seconds is _UNSET
            else max_cycle_seconds
        )
        resolved_bytes = (
            _parse_env_int("CONTEXT_AI_CHAT_MAX_BYTES_PER_CYCLE", DEFAULT_MAX_BYTES_PER_CYCLE)
            if max_bytes_per_cycle is _UNSET
            else max_bytes_per_cycle
        )
        resolved_files = (
            _parse_env_int("CONTEXT_AI_CHAT_MAX_FILES_PER_CYCLE", DEFAULT_MAX_FILES_PER_CYCLE)
            if max_files_per_cycle is _UNSET
            else max_files_per_cycle
        )
        self.max_cycle_seconds, self.max_bytes_per_cycle, self.max_files_per_cycle = (
            _validate_cycle_budget(resolved_seconds, resolved_bytes, resolved_files)
        )
        self.paths = paths or discover_default_paths()
        self.max_files_per_provider = max_files_per_provider
        self.since_days = since_days
        self.data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        self.checkpoint_gc_interval_seconds = max(0.0, float(checkpoint_gc_interval_seconds))
        self.checkpoint_gc_min_age_days = max(0.0, float(checkpoint_gc_min_age_days))
        self.checkpoint_gc_batch_size = max(1, int(checkpoint_gc_batch_size))
        self._last_gc_at_ms: int | None = None

    def _cutoff_ns(self) -> int | None:
        if self.since_days is None:
            return None
        return time.time_ns() - int(self.since_days * 86_400 * 1_000_000_000)

    @staticmethod
    def _db_freshness(db_path: Path) -> tuple[int, int, int, int, int, int] | None:
        st = os.stat(db_path, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("symlinked or non-regular SQLite store rejected")
        wal_ino = 0
        wal_size = 0
        wal_mtime_ns = 0
        for suffix in ("-wal", "-shm", "-journal"):
            side_path = Path(f"{db_path}{suffix}")
            try:
                sst = os.stat(side_path, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            if not stat.S_ISREG(sst.st_mode):
                raise OSError(f"symlinked or non-regular SQLite sidecar rejected: {suffix}")
            if suffix == "-wal" and sst.st_size > 0:
                wal_ino = sst.st_ino
                wal_size = sst.st_size
                wal_mtime_ns = sst.st_mtime_ns
        return st.st_ino, st.st_size, st.st_mtime_ns, wal_ino, wal_size, wal_mtime_ns

    @staticmethod
    def _stat_matches_checkpoint(
        cp: dict[str, Any] | None,
        *,
        inode: int,
        file_size: int,
        mtime_ns: int,
        require_full_offset: bool = False,
        wal_ino: int | None = None,
        wal_size: int | None = None,
        wal_mtime_ns: int | None = None,
    ) -> bool:
        if not cp:
            return False
        if (
            int(cp.get("inode") or 0) != inode
            or int(cp.get("file_size") or 0) != file_size
            or int(cp.get("mtime_ns") or 0) != mtime_ns
        ):
            return False
        if require_full_offset and int(cp.get("byte_offset") or 0) != file_size:
            return False
        if wal_size is not None and wal_mtime_ns is not None:
            cursor = cp.get("cursor") or {}
            if (
                int(cursor.get("wal_size") or 0) != wal_size
                or int(cursor.get("wal_mtime_ns") or 0) != wal_mtime_ns
            ):
                return False
            if wal_ino is not None and int(cursor.get("wal_ino") or 0) != wal_ino:
                return False
        return True

    def _db_within_since_days(self, db_path: Path) -> bool:
        cutoff_ns = self._cutoff_ns()
        if cutoff_ns is None:
            return True
        try:
            fresh = self._db_freshness(db_path)
        except OSError:
            return False
        if fresh is None:
            return True
        _ino, _sz, mtime_ns, _wino, _wsz, wal_mtime_ns = fresh
        return max(mtime_ns, wal_mtime_ns) >= cutoff_ns

    def _iter_antigravity_brain_roots(self) -> list[Path]:
        # User-configured top-level roots may be symlinks (follow_symlinks=True), while all
        # discovered child entries under session roots must be real directories (follow_symlinks=False).
        candidates: list[tuple[Path, bool]] = []
        if self.paths.antigravity_brain:
            candidates.append((self.paths.antigravity_brain, True))
        for extra in self.paths.antigravity_extra_brains:
            candidates.append((extra, True))
        for sroot in self.paths.antigravity_session_roots:
            if not sroot or not sroot.is_dir():
                continue
            try:
                with os.scandir(sroot) as it:
                    children = sorted(
                        (e for e in it if e.is_dir(follow_symlinks=False)),
                        key=lambda e: e.name,
                    )
            except OSError:
                continue
            for entry in children:
                try:
                    brain_dir = Path(entry.path) / "brain"
                    st_b = os.stat(brain_dir, follow_symlinks=False)
                    if stat.S_ISDIR(st_b.st_mode):
                        candidates.append((brain_dir, False))
                except OSError:
                    continue

        roots: list[Path] = []
        seen_dirs: set[tuple[int, int]] = set()
        # Desktop readers can trust human attribution. A shared directory or
        # a top-level alias must not bypass the standalone archive's policy.
        cli = self.paths.antigravity_cli_brain
        if cli is not None:
            try:
                if cli.resolve(strict=True) == cli:
                    st_cli = cli.stat(follow_symlinks=False)
                    seen_dirs.add((st_cli.st_dev, st_cli.st_ino))
            except (OSError, RuntimeError):
                pass
        for root, follow_root_link in candidates:
            try:
                if standalone_brain(root) or standalone_brain(root.resolve(strict=True)):
                    continue
                st_r = os.stat(root, follow_symlinks=follow_root_link)
            except (OSError, RuntimeError):
                continue
            if not stat.S_ISDIR(st_r.st_mode):
                continue
            key = (st_r.st_dev, st_r.st_ino)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            roots.append(root)
        return roots

    def _scan_antigravity_entries(
        self, *, cli: bool = False,
    ) -> tuple[list[tuple[int, int, int, str, Path]], int]:
        if cli:
            target_root = self.paths.antigravity_cli_brain
            if target_root is None or "antigravity_cli" not in self.paths.enabled_providers:
                return [], 0
            try:
                if not target_root.is_dir() or target_root.resolve(strict=True) != target_root:
                    return [], 0
            except (OSError, RuntimeError):
                return [], 0
            roots = [target_root]
        else:
            roots = self._iter_antigravity_brain_roots()
        if not roots:
            return [], 0
        entries: list[tuple[int, int, int, str, Path]] = []
        seen_files: set[tuple[int, int]] = set()
        for root in roots:
            try:
                with os.scandir(root) as it:
                    conv_dirs = sorted(
                        (e for e in it if e.is_dir(follow_symlinks=False)),
                        key=lambda e: e.name,
                    )
            except OSError:
                continue
            for conv_entry in conv_dirs:
                sys_gen_dir = os.path.join(conv_entry.path, ".system_generated")
                logs_dir = os.path.join(sys_gen_dir, "logs")
                if os.path.islink(sys_gen_dir) or os.path.islink(logs_dir):
                    continue
                target = os.path.join(logs_dir, "transcript.jsonl")
                try:
                    st = os.stat(target, follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode) or (cli and st.st_nlink != 1):
                    continue
                fkey = (st.st_dev, st.st_ino)
                if fkey in seen_files:
                    continue
                seen_files.add(fkey)
                entries.append(
                    (st.st_mtime_ns, st.st_ino, st.st_size, conv_entry.name, Path(target))
                )
        total = len(entries)
        entries.sort(key=lambda item: item[0], reverse=True)
        cutoff_ns = self._cutoff_ns()
        if cutoff_ns is not None:
            entries = [item for item in entries if item[0] >= cutoff_ns]
        if self.max_files_per_provider is not None:
            entries = entries[: self.max_files_per_provider]
        return entries, total

    def _discover_antigravity_files(self) -> tuple[list[tuple[str, Path]], int]:
        entries, total = self._scan_antigravity_entries()
        return [(conv_id, p) for _, _, _, conv_id, p in entries], total

    def _list_antigravity_files(self) -> list[tuple[str, Path]]:
        files, _ = self._discover_antigravity_files()
        return files

    def _scan_suffix_entries(
        self, root: Path | None, suffixes: tuple[str, ...]
    ) -> tuple[list[tuple[int, int, int, Path]], int]:
        if not root or not root.is_dir():
            return [], 0
        entries: list[tuple[int, int, int, Path]] = []
        stack: list[str] = [str(root)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.name.endswith(suffixes) and entry.is_file(follow_symlinks=False):
                                st = entry.stat(follow_symlinks=False)
                                entries.append((st.st_mtime_ns, st.st_ino, st.st_size, Path(entry.path)))
                        except OSError:
                            continue
            except OSError:
                continue
        total = len(entries)
        entries.sort(key=lambda item: item[0], reverse=True)
        cutoff_ns = self._cutoff_ns()
        if cutoff_ns is not None:
            entries = [item for item in entries if item[0] >= cutoff_ns]
        if self.max_files_per_provider is not None:
            entries = entries[: self.max_files_per_provider]
        return entries, total

    def _discover_glob_files(
        self, root: Path | None, patterns: tuple[str, ...]
    ) -> tuple[list[Path], int]:
        if patterns and all(pat.startswith("**/*.") for pat in patterns):
            suffixes = tuple(pat[4:] for pat in patterns)
            entries, total = self._scan_suffix_entries(root, suffixes)
            return [p for _, _, _, p in entries], total
        if not root or not root.is_dir():
            return [], 0
        seen: set[Path] = set()
        glob_entries: list[tuple[int, Path]] = []
        for pat in patterns:
            for p in root.glob(pat):
                if p in seen or not p.is_file() or p.is_symlink():
                    continue
                seen.add(p)
                try:
                    mtime_ns = p.stat().st_mtime_ns
                except OSError:
                    continue
                glob_entries.append((mtime_ns, p))
        total = len(glob_entries)
        glob_entries.sort(key=lambda item: item[0], reverse=True)
        cutoff_ns = self._cutoff_ns()
        if cutoff_ns is not None:
            glob_entries = [item for item in glob_entries if item[0] >= cutoff_ns]
        if self.max_files_per_provider is not None:
            glob_entries = glob_entries[: self.max_files_per_provider]
        return [p for _, p in glob_entries], total

    def _list_glob_files(self, root: Path | None, patterns: tuple[str, ...]) -> list[Path]:
        files, _ = self._discover_glob_files(root, patterns)
        return files

    def _archived_codex(self, path: Path) -> bool:
        archive = self.paths.codex_archived
        active = self.paths.codex_sessions
        return bool(archive and path.is_relative_to(archive) and not (active and path.is_relative_to(active)))

    def _scan_codex_entries(self) -> tuple[list[tuple[int, int, int, Path]], int, int]:
        """Discover Codex rollouts across both active `sessions` and `archived_sessions`.

        Deduplicates overlapping session UUIDs (preferring active sessions, then newest mtime)
        so archiving a rollout never collides or duplicates turns.
        """
        suffixes = (".jsonl", ".jsonl.zst", ".jsonl.zstd")
        raw_active = self._scan_suffix_entries_unfiltered(self.paths.codex_sessions, suffixes)
        raw_archived = self._scan_suffix_entries_unfiltered(self.paths.codex_archived, suffixes)

        by_key: dict[str, tuple[int, int, int, Path, bool]] = {}
        for is_archived, batch in ((False, raw_active), (True, raw_archived)):
            for mtime_ns, st_ino, st_size, path in batch:
                m = _CODEX_SESSION_UUID_RE.search(path.name)
                dedup_key = f"uuid:{m.group(1).lower()}" if m else f"path:{path}"
                prev = by_key.get(dedup_key)
                if prev is None:
                    by_key[dedup_key] = (mtime_ns, st_ino, st_size, path, is_archived)
                elif prev[4] and not is_archived:
                    # Active session supersedes archived copy
                    by_key[dedup_key] = (mtime_ns, st_ino, st_size, path, is_archived)
                elif prev[4] == is_archived and mtime_ns > prev[0]:
                    by_key[dedup_key] = (mtime_ns, st_ino, st_size, path, is_archived)

        merged = list(by_key.values())
        total = len(merged)
        archived_total = sum(1 for item in merged if item[4])
        merged.sort(key=lambda item: item[0], reverse=True)
        cutoff_ns = self._cutoff_ns()
        if cutoff_ns is not None:
            merged = [item for item in merged if item[0] >= cutoff_ns]
        if self.max_files_per_provider is not None:
            merged = merged[: self.max_files_per_provider]
        return [(m, i, s, p) for m, i, s, p, _ in merged], total, archived_total

    def _scan_suffix_entries_unfiltered(
        self, root: Path | None, suffixes: tuple[str, ...]
    ) -> list[tuple[int, int, int, Path]]:
        if not root or not safe_directory(root):
            return []
        entries: list[tuple[int, int, int, Path]] = []
        stack: list[str] = [str(root)]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.name.endswith(suffixes) and entry.is_file(follow_symlinks=False):
                                st = entry.stat(follow_symlinks=False)
                                entries.append((st.st_mtime_ns, st.st_ino, st.st_size, Path(entry.path)))
                        except OSError:
                            continue
            except OSError:
                continue
        return entries

    def _scan_gemini_cli_entries(self) -> tuple[list[tuple[int, int, int, Path]], int]:
        """Discover local Gemini CLI `chats/session-*.json` files under `~/.gemini/tmp`."""
        root = self.paths.gemini_cli_dir
        if not root or not root.is_dir():
            return [], 0
        entries: list[tuple[int, int, int, Path]] = []
        stack: list[tuple[str, int]] = [(str(root), 0)]
        while stack:
            cur, depth = stack.pop()
            if depth > 4:
                continue
            cur_name = os.path.basename(cur)
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((entry.path, depth + 1))
                            elif (
                                cur_name == "chats"
                                and entry.name.startswith("session-")
                                and entry.name.endswith(".json")
                                and entry.is_file(follow_symlinks=False)
                            ):
                                st = entry.stat(follow_symlinks=False)
                                entries.append((st.st_mtime_ns, st.st_ino, st.st_size, Path(entry.path)))
                        except OSError:
                            continue
            except OSError:
                continue
        total = len(entries)
        entries.sort(key=lambda item: item[0], reverse=True)
        cutoff_ns = self._cutoff_ns()
        if cutoff_ns is not None:
            entries = [item for item in entries if item[0] >= cutoff_ns]
        if self.max_files_per_provider is not None:
            entries = entries[: self.max_files_per_provider]
        return entries, total

    def _opt_in_stores(self) -> dict[str, Path]:
        paths = {
            "grok-bot": self.paths.grok_bot_dir,
            "zcode": self.paths.zcode_db,
            "qwen-work": self.paths.qwen_work_db,
        }
        return {k: p for k, p in paths.items() if p and k in self.paths.enabled_providers}

    def _store_files(self, provider: str, root: Path) -> tuple[list[Path], int]:
        if root.is_symlink():
            raise ValueError("symlinked store")
        if provider != "grok-bot":
            if not root.is_file():
                raise ValueError("missing database")
            cutoff = self._cutoff_ns()
            fresh = self._db_freshness(root)
            if fresh is None:
                raise OSError("unknown WAL state")
            eligible = cutoff is None or max(fresh[2], fresh[5]) >= cutoff
            return ([root] if eligible and self.max_files_per_provider != 0 else []), 1
        # No traversal outside the selected directory or reads of other blobs.
        files = [
            p for p in root.iterdir()
            if replica_session(p) and not p.is_symlink() and p.is_file()
        ]
        cutoff = self._cutoff_ns()
        dated = sorted(((p.stat().st_mtime_ns, p) for p in files), reverse=True)
        selected = [p for ts, p in dated if cutoff is None or ts >= cutoff]
        return selected[: self.max_files_per_provider], len(files)

    def doctor(self) -> dict[str, Any]:
        checks: dict[str, Any] = {}
        p = self.paths
        ag, ag_total = self._discover_antigravity_files()
        ag_roots = self._iter_antigravity_brain_roots()
        extra_ag_roots = [
            str(r) for r in ag_roots if not p.antigravity_brain or r != p.antigravity_brain
        ]
        ag_check: dict[str, Any] = {
            "path": str(p.antigravity_brain) if p.antigravity_brain else None,
            "available": ag_total > 0,
            "files": len(ag),
            "total_files": ag_total,
        }
        if extra_ag_roots:
            ag_check["extra_paths"] = extra_ag_roots
        checks["antigravity"] = ag_check
        if p.antigravity_cli_brain is not None and "antigravity_cli" in p.enabled_providers:
            cli, cli_total = self._scan_antigravity_entries(cli=True)
            checks["antigravity_cli"] = {
                "available": cli_total > 0, "files": len(cli),
                "total_files": cli_total, "device_bound": True,
            }
        codex_entries, codex_total, codex_archived_total = self._scan_codex_entries()
        checks["codex"] = {
            "path": str(p.codex_sessions) if p.codex_sessions else None,
            "archived_path": str(p.codex_archived) if p.codex_archived else None,
            "available": codex_total > 0,
            "files": len(codex_entries),
            "total_files": codex_total,
            "archived_files": codex_archived_total,
        }
        claude, claude_total = self._discover_glob_files(p.claude_projects, ("**/*.jsonl",))
        checks["claude"] = {
            "path": str(p.claude_projects) if p.claude_projects else None,
            "available": claude_total > 0,
            "files": len(claude),
            "total_files": claude_total,
        }
        cursor_avail = bool(p.cursor_global_db and p.cursor_global_db.is_file())
        checks["cursor"] = {
            "path": str(p.cursor_global_db) if p.cursor_global_db else None,
            "available": cursor_avail,
        }
        if cursor_avail and self.since_days is not None and p.cursor_global_db is not None:
            checks["cursor"]["within_since_days"] = self._db_within_since_days(p.cursor_global_db)
        opencode_avail = bool(p.opencode_db and p.opencode_db.is_file())
        checks["opencode"] = {
            "path": str(p.opencode_db) if p.opencode_db else None,
            "available": opencode_avail,
        }
        if opencode_avail and self.since_days is not None and p.opencode_db is not None:
            checks["opencode"]["within_since_days"] = self._db_within_since_days(p.opencode_db)
        wb, wb_total = self._discover_glob_files(p.workbuddy_dir, ("**/*.jsonl",))
        checks["workbuddy"] = {
            "path": str(p.workbuddy_dir) if p.workbuddy_dir else None,
            "available": wb_total > 0,
            "files": len(wb),
            "total_files": wb_total,
        }
        qc, qc_total = self._discover_glob_files(p.qclaw_dir, ("**/*.jsonl",))
        checks["qclaw"] = {
            "path": str(p.qclaw_dir) if p.qclaw_dir else None,
            "available": qc_total > 0,
            "files": len(qc),
            "total_files": qc_total,
        }
        ds, ds_total = self._discover_glob_files(p.deepseek_dir, ("**/*.jsonl",))
        checks["deepseek"] = {
            "path": str(p.deepseek_dir) if p.deepseek_dir else None,
            "available": ds_total > 0,
            "files": len(ds),
            "total_files": ds_total,
        }
        gem_entries, gem_total = self._scan_gemini_cli_entries()
        checks["gemini_cli"] = {
            "path": str(p.gemini_cli_dir) if p.gemini_cli_dir else None,
            "available": gem_total > 0,
            "files": len(gem_entries),
            "total_files": gem_total,
        }
        for provider, root in self._opt_in_stores().items():
            try:
                selected, total = self._store_files(provider, root)
                checks[provider] = {
                    "available": total > 0, "files": len(selected), "total_files": total,
                }
            except (OSError, ValueError):
                checks[provider] = {"available": False, "error": "unreadable_store"}
        return {
            "collector": self.name,
            "filters": {
                "since_days": self.since_days,
                "max_files_per_provider": self.max_files_per_provider,
            },
            "budget": {
                "max_cycle_seconds": self.max_cycle_seconds,
                "max_bytes_per_cycle": self.max_bytes_per_cycle,
                "max_files_per_cycle": self.max_files_per_cycle,
            },
            "providers": checks,
        }

    def _emit(self, sink: HubSink, events: list[RawEventIn], report: SyncReport) -> None:
        if not events:
            return
        res = sink.emit_batch(self.name, events)
        report.record_batch(res, len(events))

    @staticmethod
    def _stat_from_checkpoint(cp: dict[str, Any]) -> dict[str, Any]:
        cursor = cp.get("cursor")
        has_boundary = isinstance(cursor, dict) and "boundary" in cursor
        malformed = int((cursor.get("malformed") if isinstance(cursor, dict) else 0) or 0)
        has_revisions = isinstance(cursor.get("revisions"), dict) if isinstance(cursor, dict) else False
        return {
            "source_key": str(cp.get("source_key") or ""),
            "device_id": str(cp.get("device_id") or ""),
            "inode": int(cp.get("inode") or 0),
            "file_size": int(cp.get("file_size") or 0),
            "mtime_ns": int(cp.get("mtime_ns") or 0),
            "byte_offset": int(cp.get("byte_offset") or 0),
            "content_sha256": str(cp.get("content_sha256") or ""),
            "updated_at": int(cp.get("updated_at") or 0),
            "has_boundary": has_boundary,
            "malformed": malformed,
            "has_revisions": has_revisions,
        }

    def _upgrade_legacy_boundary(
        self,
        *,
        path: Path,
        source_key: str,
        cp: dict[str, Any],
        checkpoints: CheckpointBackend,
        cp_cache: dict[str, dict[str, Any]] | None,
        cp_stats: dict[str, dict[str, Any]] | None = None,
        inode: int,
        file_size: int,
        mtime_ns: int,
        is_compressed: bool = False,
    ) -> dict[str, Any] | None:
        """Non-destructively attach a live boundary hash to an unchanged pre-96ca15f checkpoint.

        Avoids nuking verified historical checkpoints from byte 0 (which caused mass
        re-ingestion of historical tool calls and watch-loop starvation) while preserving
        100% of live rewrite-detection integrity on any subsequent write.
        """
        before, boundary = _start_read(path, inode)
        if (
            before.st_ino != inode
            or before.st_size != file_size
            or before.st_mtime_ns != mtime_ns
        ):
            return None
        after = path.stat(follow_symlinks=False)
        if (
            after.st_ino != inode
            or after.st_size != file_size
            or after.st_mtime_ns != mtime_ns
        ):
            return None
        raw_cursor = cp.get("cursor")
        new_cursor: dict[str, Any] = dict(raw_cursor) if isinstance(raw_cursor, dict) else {}
        if source_key.startswith("codex:") and isinstance(new_cursor.get("state"), dict):
            new_cursor["state"] = _compact_codex_state(
                new_cursor["state"],
                is_compressed=is_compressed,
                file_mtime_ns=mtime_ns,
            )
        new_cursor["boundary"] = boundary
        saved_offset = file_size if not is_compressed else int(cp.get("byte_offset") or file_size)
        saved_cp = checkpoints.put(
            self.name,
            source_key,
            device_id=str(cp.get("device_id") or ""),
            inode=inode,
            file_size=file_size,
            mtime_ns=mtime_ns,
            byte_offset=saved_offset,
            content_sha256=str(cp.get("content_sha256") or ""),
            cursor=new_cursor,
        )
        if cp_cache is not None:
            cp_cache[source_key] = saved_cp
        if cp_stats is not None:
            cp_stats[source_key] = self._stat_from_checkpoint(saved_cp)
        return saved_cp

    def _sync_incremental_jsonl(
        self,
        *,
        provider: str,
        path: Path,
        source_key: str,
        parse_fn: Any,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: AIChatSyncReport,
        provider_counts: dict[str, int],
        cp_cache: dict[str, dict[str, Any]] | None = None,
        cp_stats: dict[str, dict[str, Any]] | None = None,
        stat_tuple: tuple[int, int, int] | None = None,
        budget: _CycleBudget | None = None,
    ) -> None:
        stat_cp = cp_stats.get(source_key) if cp_stats is not None else None
        if cp_stats is not None:
            has_boundary = bool(stat_cp and stat_cp.get("has_boundary"))
            cp_for_stat: dict[str, Any] | None = stat_cp
            cp: dict[str, Any] | None = None
            cursor: Any = None
        else:
            cp = cp_cache.get(source_key) if cp_cache is not None else checkpoints.get(self.name, source_key)
            cursor = (cp or {}).get("cursor")
            has_boundary = isinstance(cursor, dict) and "boundary" in cursor
            cp_for_stat = cp
        stat_matched = False
        if stat_tuple is not None:
            st_mtime_ns, st_ino, st_size = stat_tuple
            stat_matched = self._stat_matches_checkpoint(
                cp_for_stat,
                inode=st_ino,
                file_size=st_size,
                mtime_ns=st_mtime_ns,
                require_full_offset=True,
            )
            if has_boundary and stat_matched:
                report.sources_scanned += 1
                report.sources_unchanged += 1
                _report_jsonl_gaps(report, provider, cp_for_stat)
                return
        if budget is not None and budget.exhausted():
            budget.deferred += 1
            return
        report.sources_scanned += 1
        try:
            if cp_stats is not None:
                cp = checkpoints.get(self.name, source_key) if stat_cp is not None else None
                cursor = (cp or {}).get("cursor")
                has_boundary = isinstance(cursor, dict) and "boundary" in cursor
                if stat_tuple is not None and has_boundary and stat_matched and self._stat_matches_checkpoint(
                    cp,
                    inode=stat_tuple[1],
                    file_size=stat_tuple[2],
                    mtime_ns=stat_tuple[0],
                    require_full_offset=True,
                ):
                    if cp is not None:
                        cp_stats[source_key] = self._stat_from_checkpoint(cp)
                    report.sources_unchanged += 1
                    _report_jsonl_gaps(report, provider, cp)
                    return
            if stat_tuple is not None and cp is not None and not has_boundary and stat_matched:
                st_mtime_ns, st_ino, st_size = stat_tuple
                upgraded = self._upgrade_legacy_boundary(
                    path=path,
                    source_key=source_key,
                    cp=cp,
                    checkpoints=checkpoints,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    inode=st_ino,
                    file_size=st_size,
                    mtime_ns=st_mtime_ns,
                    is_compressed=False,
                )
                if upgraded is not None:
                    if budget is not None:
                        budget.record_bytes(min(8192, st_size))
                        budget.record_file_done()
                    report.legacy_checkpoints_upgraded += 1
                    report.sources_unchanged += 1
                    _report_jsonl_gaps(report, provider, upgraded)
                    return
            if not has_boundary:
                cp = None
            elif cp and not _can_resume_turns(provider, cursor.get("state")):
                # Reconstruct once when a pre-filter log changes.
                cp = None
            before, original = _start_read(path, stat_tuple[1] if stat_tuple is not None else None)
            if not _resume_jsonl(cp, path, before.st_ino, before.st_size):
                cp = None
            resumed_cursor = (cp or {}).get("cursor") or {}
            # A pre-visibility checkpoint may end just after a private prompt.
            # Only rescan changed, verified logs. Rebuild the guard without
            # re-emitting acknowledged rows, including across a budget pause.
            acknowledged = 0
            if cp and provider in ("antigravity", "antigravity_cli"):
                acknowledged = int(resumed_cursor.get("visibility_through_line") or 0)
                if resumed_cursor["state"].get("visibility_checked") is not True:
                    acknowledged = int(resumed_cursor.get("line_no"))
                    cp = None
            malformed = (
                int(resumed_cursor.get("malformed") or 0)
                if isinstance(resumed_cursor, dict) and resumed_cursor.get("budget_paused")
                else 0
            )
            while True:
                prev_offset = int((cp or {}).get("byte_offset") or 0)
                batch = read_incremental_jsonl(path, cp)
                malformed += batch.skipped_errors
                if batch.unchanged:
                    if budget is not None:
                        budget.record_file_done()
                    report.sources_unchanged += 1
                    return
                prev_state = {} if batch.rotated else ((cp or {}).get("cursor") or {}).get("state") or {}
                records = batch.records
                if acknowledged and records and records[0][0] <= acknowledged:
                    split = next((i for i, (n, _) in enumerate(records) if n > acknowledged), len(records))
                    _, prev_state = parse_fn(records[:split], prev_state)
                    records = records[split:]
                events, next_state = parse_fn(records, prev_state)
                malformed += int(next_state.pop("malformed", 0))
                boundary, after = _verified_boundary_stat(path, before, original, offset=batch.next_offset)
                self._emit(sink, events, report)
                provider_counts[provider] = provider_counts.get(provider, 0) + len(events)
                saved_size = after.st_size if batch.next_offset > batch.file_size else batch.file_size
                saved_mtime = after.st_mtime_ns if batch.next_offset > batch.file_size else batch.mtime_ns
                if budget is not None:
                    start_off = 0 if (batch.rotated or prev_offset > batch.next_offset) else prev_offset
                    budget.record_bytes(max(0, batch.next_offset - start_off))
                has_more_batches = (
                    (len(batch.records) >= 5000 or batch.batch_limit_reached)
                    and batch.next_offset < saved_size
                    and batch.next_offset > prev_offset
                )
                pause_mid_file = bool(has_more_batches and budget is not None and budget.mid_file_exhausted())
                next_cursor: dict[str, Any] = {
                    "line_no": batch.next_line_no,
                    "state": next_state,
                    "boundary": boundary,
                    "malformed": malformed,
                }
                if pause_mid_file:
                    next_cursor["budget_paused"] = True
                if batch.next_line_no < acknowledged:
                    next_cursor["visibility_through_line"] = acknowledged
                cp = checkpoints.put(
                    self.name,
                    source_key,
                    inode=batch.inode,
                    file_size=saved_size,
                    mtime_ns=saved_mtime,
                    byte_offset=batch.next_offset,
                    cursor=next_cursor,
                )
                if cp_cache is not None:
                    cp_cache[source_key] = cp
                if cp_stats is not None:
                    cp_stats[source_key] = self._stat_from_checkpoint(cp)
                if pause_mid_file:
                    if budget is not None:
                        budget.record_file_done()
                        budget.deferred += 1
                    return
                # Continue draining within this pass if the file exceeded the per-batch line cap
                if not has_more_batches:
                    if budget is not None:
                        budget.record_file_done()
                    _report_jsonl_gaps(report, provider, cp)
                    return
                before, original = _start_read(path, batch.inode)
                if boundary != _boundary(path, inode=batch.inode, offset=batch.next_offset):
                    raise OSError("transcript changed between batches")
        except _CAPTURE_ERRORS as exc:
            if budget is not None:
                budget.record_file_done()
            report.skipped_errors += 1
            report.gap(provider, "read_or_delivery_error")
            report.errors.append(f"{provider}: {type(exc).__name__}")

    def _sync_codex_file(
        self,
        *,
        path: Path,
        stat_tuple: tuple[int, int, int],
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: AIChatSyncReport,
        provider_counts: dict[str, int],
        cp_cache: dict[str, dict[str, Any]] | None = None,
        cp_stats: dict[str, dict[str, Any]] | None = None,
        budget: _CycleBudget | None = None,
    ) -> None:
        mtime_ns, st_ino, st_size = stat_tuple
        source_key = f"codex:{path}"
        stat_cp = cp_stats.get(source_key) if cp_stats is not None else None
        if cp_stats is not None:
            has_boundary = bool(stat_cp and stat_cp.get("has_boundary"))
            cp_for_stat: dict[str, Any] | None = stat_cp
            cp: dict[str, Any] | None = None
            cursor: Any = None
        else:
            cp = cp_cache.get(source_key) if cp_cache is not None else checkpoints.get(self.name, source_key)
            cursor = (cp or {}).get("cursor")
            has_boundary = isinstance(cursor, dict) and "boundary" in cursor
            cp_for_stat = cp
        is_compressed = path.suffix in {".zst", ".zstd"}
        stat_matched = self._stat_matches_checkpoint(
            cp_for_stat,
            inode=st_ino,
            file_size=st_size,
            mtime_ns=mtime_ns,
            require_full_offset=not is_compressed,
        )
        if has_boundary and stat_matched:
            report.sources_scanned += 1
            report.sources_unchanged += 1
            _report_jsonl_gaps(report, "codex", cp_for_stat)
            return
        if budget is not None and budget.exhausted():
            budget.deferred += 1
            return
        report.sources_scanned += 1
        try:
            if not safe_directory(path.parent):
                raise OSError("Transcript parent changed after discovery")
            if cp_stats is not None:
                cp = checkpoints.get(self.name, source_key) if stat_cp is not None else None
                cursor = (cp or {}).get("cursor")
                has_boundary = isinstance(cursor, dict) and "boundary" in cursor
                if has_boundary and stat_matched and self._stat_matches_checkpoint(
                    cp,
                    inode=st_ino,
                    file_size=st_size,
                    mtime_ns=mtime_ns,
                    require_full_offset=not is_compressed,
                ):
                    if cp is not None:
                        cp_stats[source_key] = self._stat_from_checkpoint(cp)
                    report.sources_unchanged += 1
                    _report_jsonl_gaps(report, "codex", cp)
                    return
            if cp is not None and not has_boundary and stat_matched:
                upgraded = self._upgrade_legacy_boundary(
                    path=path,
                    source_key=source_key,
                    cp=cp,
                    checkpoints=checkpoints,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    inode=st_ino,
                    file_size=st_size,
                    mtime_ns=mtime_ns,
                    is_compressed=is_compressed,
                )
                if upgraded is not None:
                    if budget is not None:
                        budget.record_bytes(min(8192, st_size))
                        budget.record_file_done()
                    report.legacy_checkpoints_upgraded += 1
                    report.sources_unchanged += 1
                    _report_jsonl_gaps(report, "codex", upgraded)
                    return
            if not has_boundary:
                cp = None
            prev_cursor = (cp or {}).get("cursor") or {}
            prev_state = prev_cursor.get("state") if isinstance(prev_cursor, dict) else None
            cp_offset = int((cp or {}).get("byte_offset") or 0)
            before, original = _start_read(path, st_ino)
            can_resume = (
                not is_compressed
                and _resume_jsonl(cp, path, before.st_ino, before.st_size)
                and isinstance(prev_state, dict)
                and prev_state.get("format_version") == 1
                and _can_resume_turns("codex", prev_state)
                and not prev_state.get("closed_tail")
            )
            # An old state contains no private-session guard. The verified
            # prefix supplies that state, never another delivery.
            acknowledged = 0
            if can_resume and type(prev_state.get("private_session")) is not bool:
                acknowledged = int(prev_state.get("line_no"))
                can_resume = False
            start_offset = cp_offset if can_resume else 0
            next_state: dict[str, Any] = {}
            events = parse_codex_file(
                path,
                byte_offset=start_offset,
                state=prev_state if can_resume else None,
                state_out=next_state,
                allow_complete_tail=self._archived_codex(path),
            )
            if acknowledged:
                events = [e for e in events if e.context["source_order"] > acknowledged]
            raw_next_offset = next_state.get("next_offset")
            saved_offset = (
                raw_next_offset
                if isinstance(raw_next_offset, int)
                and not isinstance(raw_next_offset, bool)
                and raw_next_offset >= 0
                else st_size
            )
            malformed = next_state.pop("malformed", 0)
            next_state.pop("next_offset", None)
            boundary, after = _verified_boundary_stat(path, before, original, offset=saved_offset)
            self._emit(sink, events, report)
            provider_counts["codex"] = provider_counts.get("codex", 0) + len(events)
            saved_size = after.st_size if saved_offset > before.st_size else before.st_size
            saved_mtime = after.st_mtime_ns if saved_offset > before.st_size else before.st_mtime_ns
            compacted_state = _compact_codex_state(
                next_state,
                is_compressed=is_compressed,
                file_mtime_ns=saved_mtime,
            )
            saved_cp = checkpoints.put(
                self.name,
                source_key,
                inode=before.st_ino,
                file_size=saved_size,
                mtime_ns=saved_mtime,
                byte_offset=saved_offset,
                cursor={"state": compacted_state, "boundary": boundary, "malformed": malformed},
            )
            if budget is not None:
                bytes_read = st_size if is_compressed else max(0, saved_offset - start_offset)
                budget.record_bytes(bytes_read)
                budget.record_file_done()
            _report_jsonl_gaps(report, "codex", saved_cp)
            report.gap("codex", "unrecognized_messages", next_state.get("unrecognized_messages", 0))
            if cp_cache is not None:
                cp_cache[source_key] = saved_cp
            if cp_stats is not None:
                cp_stats[source_key] = self._stat_from_checkpoint(saved_cp)
        except _CAPTURE_ERRORS as exc:
            if budget is not None:
                budget.record_file_done()
            report.skipped_errors += 1
            report.gap("codex", "read_or_delivery_error")
            report.errors.append(f"codex: {type(exc).__name__}")

    def _sync_sqlite_db(
        self,
        *,
        provider: str,
        db_path: Path,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: AIChatSyncReport,
        provider_counts: dict[str, int],
        cp_cache: dict[str, dict[str, Any]] | None = None,
        cp_stats: dict[str, dict[str, Any]] | None = None,
        budget: _CycleBudget | None = None,
    ) -> None:
        source_key = f"{provider}:{db_path}"
        if cp_stats is not None:
            cp = checkpoints.get(self.name, source_key) if source_key in cp_stats else None
        else:
            cp = cp_cache.get(source_key) if cp_cache is not None else checkpoints.get(self.name, source_key)
        scanned = False
        try:
            fresh = self._db_freshness(db_path)
            cursor = (cp or {}).get("cursor") or {}
            # Older cursors only proved that a message ID had appeared.
            # Revisit the snapshot once to recover previously frozen replies.
            if cursor.get("reader_version") != 2:
                cursor = {}
            previous = cursor.get("progress") or {}
            if fresh is not None and "progress" in cursor and self._stat_matches_checkpoint(
                cp,
                inode=fresh[0],
                file_size=fresh[1],
                mtime_ns=fresh[2],
                wal_ino=fresh[3],
                wal_size=fresh[4],
                wal_mtime_ns=fresh[5],
            ):
                report.sources_scanned += 1
                report.sources_unchanged += 1
                report.gap(provider, "pending_bodies", previous.get("pending_bodies", 0))
                return
            if budget is not None and budget.exhausted():
                budget.deferred += 1
                return
            report.sources_scanned += 1
            scanned = True
            if fresh and cp and cp.get("inode") not in (0, fresh[0]):
                previous, cursor = {}, {}
            with sqlite_chat_progress(previous) as progress:
                if provider == "cursor":
                    events, counts = parse_cursor_db(
                        db_path,
                        workspaces_dir=self.paths.cursor_workspaces,
                        seen_header_counts=cursor.get("composer_counts") or {},
                    )
                    logical: dict[str, Any] = {"composer_counts": counts}
                else:
                    events, next_ts = parse_opencode_db(
                        db_path, after_time_created=int(cursor.get("max_time_created") or 0)
                    )
                    logical = {"max_time_created": next_ts}
            report.gap(provider, "pending_bodies", progress.get("pending_bodies", 0))
            self._emit(sink, events, report)
            provider_counts[provider] = provider_counts.get(provider, 0) + len(events)
            inode, size, mtime_ns, wal_ino, wal_size, wal_mtime_ns = fresh or (0, 0, 0, -1, -1, -1)
            saved_cp = checkpoints.put(
                self.name,
                source_key,
                inode=inode,
                file_size=size,
                mtime_ns=mtime_ns,
                cursor={
                    **logical,
                    "reader_version": 2,
                    "progress": progress,
                    "wal_ino": wal_ino,
                    "wal_size": wal_size,
                    "wal_mtime_ns": wal_mtime_ns,
                },
            )
            if cp_cache is not None:
                cp_cache[source_key] = saved_cp
            if cp_stats is not None:
                cp_stats[source_key] = self._stat_from_checkpoint(saved_cp)
            if budget is not None:
                budget.record_bytes(max(0, size) + max(0, wal_size))
                budget.record_file_done()
        except Exception as exc:  # noqa: BLE001
            if budget is not None:
                budget.record_file_done()
            if not scanned:
                report.sources_scanned += 1
            report.skipped_errors += 1
            report.gap(provider, "read_or_delivery_error")
            report.errors.append(f"{provider}: {type(exc).__name__}")

    def _sync_gemini_cli_file(
        self,
        *,
        path: Path,
        stat_tuple: tuple[int, int, int],
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: AIChatSyncReport,
        provider_counts: dict[str, int],
        cp_cache: dict[str, dict[str, Any]] | None = None,
        cp_stats: dict[str, dict[str, Any]] | None = None,
        budget: _CycleBudget | None = None,
    ) -> None:
        mtime_ns, st_ino, st_size = stat_tuple
        source_key = f"gemini_cli:{path}"
        stat_cp = cp_stats.get(source_key) if cp_stats is not None else None
        if cp_stats is not None:
            has_revisions = bool(stat_cp and stat_cp.get("has_revisions"))
            cp_for_stat: dict[str, Any] | None = stat_cp
            cp: dict[str, Any] | None = None
            revisions: Any = None
        else:
            cp = cp_cache.get(source_key) if cp_cache is not None else checkpoints.get(self.name, source_key)
            revisions = ((cp or {}).get("cursor") or {}).get("revisions")
            has_revisions = isinstance(revisions, dict)
            cp_for_stat = cp
        if has_revisions and self._stat_matches_checkpoint(
            cp_for_stat, inode=st_ino, file_size=st_size, mtime_ns=mtime_ns
        ):
            report.sources_scanned += 1
            report.sources_unchanged += 1
            return
        if budget is not None and budget.exhausted():
            budget.deferred += 1
            return
        report.sources_scanned += 1
        try:
            if cp_stats is not None:
                cp = checkpoints.get(self.name, source_key) if stat_cp is not None else None
                revisions = ((cp or {}).get("cursor") or {}).get("revisions")
            # A JSON snapshot can replace a partial answer in place
            # without adding a message or changing its native ID.
            snapshot, _ = parse_gemini_session_file(path)
            previous = revisions if isinstance(revisions, dict) else {}
            current: dict[str, str] = {}
            events = []
            for ev in snapshot:
                key, digest = ev.provenance.source_id, ev.content["source_hash"]
                if key in current:
                    if current[key] != digest:
                        raise ValueError("ambiguous transcript revision")
                    continue
                current[key] = digest
                if previous.get(key) != digest:
                    events.append(ev)
            self._emit(sink, events, report)
            provider_counts["gemini_cli"] = provider_counts.get("gemini_cli", 0) + len(events)
            saved_cp = checkpoints.put(
                self.name,
                source_key,
                inode=st_ino,
                file_size=st_size,
                mtime_ns=mtime_ns,
                byte_offset=st_size,
                cursor={"revisions": current},
            )
            if cp_cache is not None:
                cp_cache[source_key] = saved_cp
            if cp_stats is not None:
                cp_stats[source_key] = self._stat_from_checkpoint(saved_cp)
            if budget is not None:
                budget.record_bytes(st_size)
                budget.record_file_done()
        except _CAPTURE_ERRORS as exc:
            if budget is not None:
                budget.record_file_done()
            report.skipped_errors += 1
            report.gap("gemini_cli", "read_or_delivery_error")
            report.errors.append(f"gemini_cli: {type(exc).__name__}")

    def _sync_store(
        self,
        provider: str,
        path: Path,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: AIChatSyncReport,
        *,
        cp_cache: dict[str, dict[str, Any]] | None = None,
        cp_stats: dict[str, dict[str, Any]] | None = None,
        budget: _CycleBudget | None = None,
    ) -> None:
        # A replica's filename contains a reversible account identifier.
        source_key = provider + ":" + hashlib.sha256(os.fsencode(path)).hexdigest()
        if cp_stats is not None:
            cp = checkpoints.get(self.name, source_key) if source_key in cp_stats else None
        else:
            cp = cp_cache.get(source_key) if cp_cache is not None else checkpoints.get(self.name, source_key)
        cursor = (cp or {}).get("cursor") or {}
        try:
            if provider == "grok-bot":
                st = path.stat(follow_symlinks=False)
                fresh = (st.st_ino, st.st_size, st.st_mtime_ns, 0, 0, 0)
            else:
                fresh = self._db_freshness(path)
                if fresh is None:
                    raise OSError("unknown WAL state")
        except (*_CAPTURE_ERRORS, RecursionError):
            report.sources_scanned += 1
            raise
        ino, size, mtime, wino, wsize, wmtime = fresh
        reader_version = 2 if provider == "grok-bot" else 1
        if cursor.get("reader_version") == reader_version and self._stat_matches_checkpoint(
            cp, inode=ino, file_size=size, mtime_ns=mtime,
            wal_ino=wino, wal_size=wsize, wal_mtime_ns=wmtime,
        ):
            report.sources_scanned += 1
            report.sources_unchanged += 1
        else:
            if budget is not None and budget.exhausted():
                budget.deferred += 1
                return
            report.sources_scanned += 1
            snapshot = TranscriptSnapshot(provider, set(cursor.get("revisions", ())))
            if provider == "grok-bot":
                read_replica(path, snapshot)
            else:
                read_session_db(path, snapshot)
            for start in range(0, len(snapshot.events), 100):
                self._emit(sink, snapshot.events[start:start + 100], report)
            counts = report.provider_counts
            counts[provider] = counts.get(provider, 0) + len(snapshot.events)
            cursor = {
                "reader_version": reader_version,
                "revisions": sorted(snapshot.current),
                "gaps": {k: v for k, v in snapshot.gaps.items() if v},
                "wal_ino": wino, "wal_size": wsize, "wal_mtime_ns": wmtime,
            }
            saved_cp = checkpoints.put(
                self.name, source_key, inode=ino, file_size=size, mtime_ns=mtime, cursor=cursor,
            )
            if cp_cache is not None:
                cp_cache[source_key] = saved_cp
            if cp_stats is not None:
                cp_stats[source_key] = self._stat_from_checkpoint(saved_cp)
            if budget is not None:
                budget.record_bytes(max(0, size) + max(0, wsize))
                budget.record_file_done()
        for reason, count in cursor.get("gaps", {}).items():
            report.gap(provider, reason, count)
            if reason == "malformed_records":
                report.skipped_errors += count

    def _checkpoint_scope(self, source_key: str) -> tuple[Path, Path] | None:
        """Restrict metadata probes to currently enabled, configured source directories."""
        provider, _, raw = source_key.partition(":")
        if provider not in self.paths.enabled_providers or not raw or "\x00" in raw:
            return None
        path = Path(raw)
        if not path.is_absolute() or ".." in path.parts or path.name.endswith(".icloud"):
            return None
        p = self.paths
        # Hashed opt-in stores are never interpreted as paths. SQLite cursors
        # use WAL progress, not a complete JSONL byte offset.
        roots = {
            "antigravity": (p.antigravity_brain, *p.antigravity_extra_brains, *p.antigravity_session_roots),
            "antigravity_cli": (p.antigravity_cli_brain,),
            "codex": (p.codex_sessions, p.codex_archived),
            "claude": (p.claude_projects,),
            "workbuddy": (p.workbuddy_dir,),
            "qclaw": (p.qclaw_dir,),
            "deepseek": (p.deepseek_dir,),
            "gemini_cli": (p.gemini_cli_dir,),
        }
        for root in roots.get(provider, ()):
            if root is not None and root in path.parents:
                return root, path
        return None

    @staticmethod
    def _is_path_definitively_missing(root: Path, path: Path) -> bool:
        """Never resolve links, materialize cloud files or guess through a missing root."""
        if path.parts[:2] == ("/", "Volumes") and (
            len(path.parts) < 4 or not os.path.ismount(Path("/Volumes") / path.parts[2])
        ):
            return False
        for part in (*reversed(path.parents), path):
            try:
                info = os.lstat(part)
            except FileNotFoundError:
                if root not in part.parents:
                    return False
                # Older iCloud Drive stores only a hidden sidecar for an evicted file.
                try:
                    os.lstat(part.with_name(f".{part.name}.icloud"))
                except FileNotFoundError:
                    return True
                except OSError:
                    return False
                return False
            except OSError:
                return False
            if not stat.S_ISDIR(info.st_mode) or is_placeholder(part, info):
                return False
        return False

    def _resolve_gc_marker_path(self, checkpoints: CheckpointBackend) -> Path | None:
        base_dir = self.data_dir
        if base_dir is None:
            store = getattr(checkpoints, "store", None)
            if store is not None:
                if getattr(store, "read_only", False) or getattr(store, "in_memory", False):
                    return None
                base_dir = getattr(store, "data_dir", None)
        if base_dir is None:
            db_path = getattr(checkpoints, "db_path", None)
            if isinstance(db_path, Path):
                base_dir = db_path.parent
        if base_dir is None:
            return None
        base = Path(base_dir)
        if not safe_directory(base) or is_placeholder(base, os.lstat(base)):
            return None
        return base / _CHECKPOINT_GC_MARKER_FILENAME

    @staticmethod
    def _read_gc_marker_ms(marker_path: Path) -> int | None:
        try:
            st = os.lstat(marker_path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(st.st_mode) or is_placeholder(marker_path, st) or st.st_size > 1024:
            raise OSError("unsafe_checkpoint_marker")
        fd = os.open(marker_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(st, os.fstat(fd)):
                raise OSError("changed_checkpoint_marker")
            payload = json.loads(stream.read(1025))
        if not isinstance(payload, dict):
            return None
        raw_ts = payload.get("last_gc_at_ms")
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)):
            return None
        ts_int = int(raw_ts)
        return ts_int if ts_int > 0 else None

    @staticmethod
    def _write_gc_marker_ms(marker_path: Path, ts_ms: int, pruned: int) -> None:
        if marker_path.is_symlink():
            return
        with contextlib.suppress(OSError):
            atomic_write_json(
                marker_path,
                {"last_gc_at_ms": int(ts_ms), "last_pruned": int(pruned)},
                mode=0o600,
            )

    def _compact_bloated_codex_checkpoints(
        self,
        checkpoints: CheckpointBackend,
        *,
        now_ns: int,
        max_rows: int = _CODEX_GC_COMPACT_BATCH_SIZE,
    ) -> int:
        """Self-heal pre-existing oversized `codex:` checkpoint rows in bounded batches."""
        store = getattr(checkpoints, "store", None)
        db_path = getattr(checkpoints, "db_path", None)
        if store is not None and getattr(store, "read_only", False):
            return 0
        bloated_keys: list[str] = []
        sql = (
            "SELECT source_key FROM collector_checkpoints "
            "WHERE collector=? AND source_key LIKE 'codex:%' AND length(cursor_json) > ? "
            "ORDER BY length(cursor_json) DESC LIMIT ?"
        )
        try:
            if store is not None and hasattr(store, "_tx"):
                with store._tx(False) as conn:
                    rows = conn.execute(
                        sql, (self.name, _CODEX_GC_COMPACT_MIN_BYTES, max(1, int(max_rows)))
                    ).fetchall()
                    bloated_keys = [str(r[0]) for r in rows if r and r[0]]
            elif isinstance(db_path, Path) and db_path.is_file():
                conn = sqlite3.connect(str(db_path), timeout=5.0)
                try:
                    rows = conn.execute(
                        sql, (self.name, _CODEX_GC_COMPACT_MIN_BYTES, max(1, int(max_rows)))
                    ).fetchall()
                    bloated_keys = [str(r[0]) for r in rows if r and r[0]]
                finally:
                    conn.close()
        except (OSError, sqlite3.Error, HubStoreError):
            return 0

        compacted_count = 0
        for source_key in bloated_keys:
            try:
                cp = checkpoints.get(self.name, source_key)
                if not isinstance(cp, dict):
                    continue
                cursor = cp.get("cursor")
                if not isinstance(cursor, dict) or not isinstance(cursor.get("state"), dict):
                    continue
                scope = self._checkpoint_scope(source_key)
                if scope is None or cp.get("byte_offset") != cp.get("file_size"):
                    continue
                is_compressed = scope[1].suffix in {".zst", ".zstd"}
                old_state = cursor["state"]
                new_state = _compact_codex_state(
                    old_state,
                    is_compressed=is_compressed,
                    file_mtime_ns=int(cp.get("mtime_ns") or 0),
                    now_ns=now_ns,
                )
                if new_state == old_state:
                    continue
                new_cursor = {**cursor, "state": new_state}
                old_len = len(json.dumps(cursor, ensure_ascii=False))
                new_len = len(json.dumps(new_cursor, ensure_ascii=False))
                if new_len >= old_len:
                    continue
                checkpoints.put(
                    self.name,
                    source_key,
                    device_id=str(cp.get("device_id") or ""),
                    inode=int(cp.get("inode") or 0),
                    file_size=int(cp.get("file_size") or 0),
                    mtime_ns=int(cp.get("mtime_ns") or 0),
                    byte_offset=int(cp.get("byte_offset") or 0),
                    content_sha256=str(cp.get("content_sha256") or ""),
                    cursor=new_cursor,
                )
                compacted_count += 1
            except (OSError, sqlite3.Error, HubStoreError, ValueError):
                break
        return compacted_count

    def _maybe_gc_orphaned_checkpoints(
        self,
        checkpoints: CheckpointBackend,
        checkpoint_rows: dict[str, dict[str, Any]] | None,
        *,
        active_source_keys: set[str],
        now_epoch_ms: int | None = None,
    ) -> int:
        """Periodically prune old (`>7d`) orphaned `ai_chat` checkpoints whose files no longer exist.

        Runs at most once per `checkpoint_gc_interval_seconds` (default 24h) tracked by an
        atomic marker file + in-memory timestamp, bounded to `checkpoint_gc_batch_size` rows
        per run (deleted in short SQLite sub-batches), using read-only `os.lstat` checks so
        active, recent, hashed, or unreadable files are never pruned. Also compacts pre-existing
        bloated Codex checkpoints in bounded batches.
        """
        if not checkpoint_rows or not self.paths.enabled_providers:
            return 0
        delete_many = getattr(checkpoints, "delete_many", None)
        if not callable(delete_many):
            return 0
        store = getattr(checkpoints, "store", None)
        if store is not None and getattr(store, "read_only", False):
            return 0

        now_ms_val = int(now_epoch_ms if now_epoch_ms is not None else time.time() * 1000)
        interval_ms = int(self.checkpoint_gc_interval_seconds * 1000)
        if self._last_gc_at_ms is not None and (now_ms_val - self._last_gc_at_ms) < interval_ms:
            return 0

        marker_path = self._resolve_gc_marker_path(checkpoints)
        if marker_path is None:
            return 0
        marker_ts = self._read_gc_marker_ms(marker_path)
        if marker_ts is not None and 0 <= (now_ms_val - marker_ts) < interval_ms:
            self._last_gc_at_ms = marker_ts
            return 0

        min_age_ms = int(self.checkpoint_gc_min_age_days * 86_400 * 1000)
        candidates: list[tuple[int, str, Path, Path]] = []
        for source_key, row in checkpoint_rows.items():
            if source_key in active_source_keys:
                continue
            raw_updated = row.get("updated_at")
            if isinstance(raw_updated, bool) or not isinstance(raw_updated, (int, float)):
                continue
            updated_at = int(raw_updated)
            if updated_at <= 0 or (now_ms_val - updated_at) <= min_age_ms:
                continue
            if row.get("malformed") or row.get("byte_offset") != row.get("file_size"):
                continue
            scope = self._checkpoint_scope(source_key)
            if scope is not None:
                candidates.append((updated_at, source_key, *scope))

        # Prune oldest stale checkpoints first under a bounded probe + delete budget.
        candidates.sort(key=lambda item: (item[0], item[1]))
        max_probes = max(10_000, self.checkpoint_gc_batch_size * 10)
        to_delete: dict[str, int] = {}
        for updated_at, source_key, root, file_path in candidates[:max_probes]:
            if len(to_delete) >= self.checkpoint_gc_batch_size:
                break
            if self._is_path_definitively_missing(root, file_path):
                to_delete[source_key] = updated_at

        deleted = 0
        if to_delete:
            keys = list(to_delete)
            for idx in range(0, len(to_delete), _CHECKPOINT_GC_DELETE_CHUNK_SIZE):
                sub_batch = {key: to_delete[key] for key in keys[idx : idx + _CHECKPOINT_GC_DELETE_CHUNK_SIZE]}
                try:
                    count = int(delete_many(self.name, sub_batch))
                    deleted += count
                except (OSError, sqlite3.Error, HubStoreError):
                    return deleted
                if count == len(sub_batch):
                    for key in sub_batch:
                        checkpoint_rows.pop(key, None)

        with contextlib.suppress(Exception):
            self._compact_bloated_codex_checkpoints(
                checkpoints,
                now_ns=now_ms_val * 1_000_000,
            )

        self._last_gc_at_ms = now_ms_val
        self._write_gc_marker_ms(marker_path, now_ms_val, deleted)
        return deleted

    def sync(
        self,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        *,
        max_cycle_seconds: float | None = _UNSET,
        max_bytes_per_cycle: int | None = _UNSET,
        max_files_per_cycle: int | None = _UNSET,
    ) -> AIChatSyncReport:
        eff_seconds, eff_bytes, eff_files = _validate_cycle_budget(
            self.max_cycle_seconds if max_cycle_seconds is _UNSET else max_cycle_seconds,
            self.max_bytes_per_cycle if max_bytes_per_cycle is _UNSET else max_bytes_per_cycle,
            self.max_files_per_cycle if max_files_per_cycle is _UNSET else max_files_per_cycle,
        )
        budget = _CycleBudget(
            max_seconds=eff_seconds,
            max_bytes=eff_bytes,
            max_files=eff_files,
        )
        report = AIChatSyncReport(collector=self.name, source=self.source)
        enabled = self.paths.enabled_providers
        provider_counts = report.provider_counts
        get_all_stats = getattr(checkpoints, "get_all_stats", None)
        cp_stats: dict[str, dict[str, Any]] | None = None
        cp_cache: dict[str, dict[str, Any]] | None = None
        if callable(get_all_stats):
            cp_stats = dict(get_all_stats(self.name))
        else:
            get_all = getattr(checkpoints, "get_all", None)
            if callable(get_all):
                cp_cache = dict(get_all(self.name))

        # Build a global newest-first work queue across all enabled providers so
        # recent/active sessions are always captured on tick 1 even during large backfills.
        work_queue: list[tuple[int, int, str, tuple[Any, ...]]] = []

        # 1. Antigravity (true incremental JSONL tailing)
        for rank, provider in ((0, "antigravity"), (1, "antigravity_cli")):
            if provider not in enabled:
                continue
            cli = provider == "antigravity_cli"
            ag_entries, _ = self._scan_antigravity_entries(cli=cli)
            if cli and ag_entries and isinstance(sink, HttpHubSink):
                # Do not put device-bound history in a queue that could later be
                # drained by another process against a different Hub.
                report.gap(provider, "local_store_required", len(ag_entries))
                continue
            for mtime_ns, st_ino, st_size, conv_id, path in ag_entries:
                work_queue.append(
                    (mtime_ns, rank, str(path), ("antigravity", provider, cli, conv_id, path, (mtime_ns, st_ino, st_size)))
                )

        # 2. Codex (incremental byte-offset tailing for `.jsonl`, full parse for `.zst`/`.zstd`, active + archived)
        if "codex" in enabled:
            codex_entries, _, _ = self._scan_codex_entries()
            for mtime_ns, st_ino, st_size, path in codex_entries:
                work_queue.append(
                    (mtime_ns, 2, str(path), ("codex", path, (mtime_ns, st_ino, st_size)))
                )

        # 3. Claude Code (true incremental JSONL tailing)
        if "claude" in enabled:
            claude_entries, _ = self._scan_suffix_entries(self.paths.claude_projects, (".jsonl",))
            for mtime_ns, st_ino, st_size, path in claude_entries:
                work_queue.append(
                    (mtime_ns, 3, str(path), ("claude", path, (mtime_ns, st_ino, st_size)))
                )

        # 4. WorkBuddy & QClaw (true incremental JSONL tailing)
        for rank, prov, root in (
            (4, "workbuddy", self.paths.workbuddy_dir),
            (5, "qclaw", self.paths.qclaw_dir),
        ):
            if prov not in enabled:
                continue
            prov_entries, _ = self._scan_suffix_entries(root, (".jsonl",))
            for mtime_ns, st_ino, st_size, path in prov_entries:
                work_queue.append(
                    (mtime_ns, rank, str(path), ("wb_qclaw", prov, path, (mtime_ns, st_ino, st_size)))
                )

        # 5. DeepSeek Harness (true incremental JSONL tailing)
        if "deepseek" in enabled:
            ds_entries, _ = self._scan_suffix_entries(self.paths.deepseek_dir, (".jsonl",))
            for mtime_ns, st_ino, st_size, path in ds_entries:
                work_queue.append(
                    (mtime_ns, 6, str(path), ("deepseek", path, (mtime_ns, st_ino, st_size)))
                )

        # 6–7. SQLite stores. Save the logical cursor only after delivery and
        # never mark an unreadable WAL as unchanged.
        for rank, provider, db_path in (
            (7, "cursor", self.paths.cursor_global_db),
            (8, "opencode", self.paths.opencode_db),
        ):
            if provider not in enabled or not db_path:
                continue
            try:
                is_sym = stat.S_ISLNK(os.stat(db_path, follow_symlinks=False).st_mode)
            except FileNotFoundError:
                continue
            except OSError:
                is_sym = False
            if is_sym:
                report.sources_scanned += 1
                report.skipped_errors += 1
                report.gap(provider, "read_or_delivery_error")
                report.errors.append(f"{provider}: SymlinkRejected")
                continue
            if not db_path.is_file() or not self._db_within_since_days(db_path):
                continue
            try:
                fresh = self._db_freshness(db_path)
            except OSError as exc:
                report.sources_scanned += 1
                report.skipped_errors += 1
                report.gap(provider, "read_or_delivery_error")
                report.errors.append(f"{provider}: {type(exc).__name__}")
                continue
            sort_mtime = max(fresh[2], fresh[5]) if fresh is not None else time.time_ns()
            work_queue.append((sort_mtime, rank, str(db_path), ("sqlite_db", provider, db_path)))

        # 8. Gemini CLI local session JSONs (`~/.gemini/tmp/**/chats/session-*.json`)
        if "gemini_cli" in enabled:
            gem_entries, _ = self._scan_gemini_cli_entries()
            for mtime_ns, st_ino, st_size, path in gem_entries:
                work_queue.append(
                    (mtime_ns, 9, str(path), ("gemini_cli", path, (mtime_ns, st_ino, st_size)))
                )

        # 9. Explicit desktop stores use stable message IDs and revision fingerprints.
        for offset, (provider, root) in enumerate(self._opt_in_stores().items()):
            try:
                files, total = self._store_files(provider, root)
                if not total:
                    report.gap(provider, "no_transcript_replicas")
            except (OSError, ValueError) as exc:
                report.skipped_errors += 1
                report.gap(provider, "unreadable_store")
                report.errors.append(f"{provider}: {type(exc).__name__}")
                continue
            for path in files:
                try:
                    if provider == "grok-bot":
                        sort_mtime = path.stat(follow_symlinks=False).st_mtime_ns
                    else:
                        st_fresh = self._db_freshness(path)
                        sort_mtime = max(st_fresh[2], st_fresh[5]) if st_fresh is not None else time.time_ns()
                except OSError:
                    sort_mtime = time.time_ns()
                work_queue.append((sort_mtime, 10 + offset, str(path), ("opt_in_store", provider, path)))

        # Process globally newest-first (`mtime DESC`) with deterministic tie-breaking.
        work_queue.sort(key=lambda item: (-item[0], item[1], item[2]))
        active_source_keys: set[str] = set()
        for _mtime_ns, _rank, _key, item in work_queue:
            kind = item[0]
            if kind == "antigravity":
                active_source_keys.add(f"{item[1]}:{item[4]}")
            elif kind == "codex":
                active_source_keys.add(f"codex:{item[1]}")
            elif kind == "claude":
                active_source_keys.add(f"claude:{item[1]}")
            elif kind == "wb_qclaw":
                active_source_keys.add(f"{item[1]}:{item[2]}")
            elif kind == "deepseek":
                active_source_keys.add(f"deepseek:{item[1]}")
            elif kind == "sqlite_db":
                active_source_keys.add(f"{item[1]}:{item[2]}")
            elif kind == "gemini_cli":
                active_source_keys.add(f"gemini_cli:{item[1]}")

        for idx, (_mtime_ns, _rank, _key, item) in enumerate(work_queue):
            if cp_cache is None and cp_stats is None and budget.exhausted():
                budget.deferred += len(work_queue) - idx
                break
            kind = item[0]
            if kind == "antigravity":
                _, provider, cli, conv_id, path, stat_tuple = item
                self._sync_incremental_jsonl(
                    provider=provider,
                    path=path,
                    source_key=f"{provider}:{path}",
                    parse_fn=lambda recs, st, cid=conv_id, p=path, standalone=cli: parse_antigravity_records(
                        recs, conversation_id=cid, path=p, state=st, cli=standalone,
                    ),
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    stat_tuple=stat_tuple,
                    budget=budget,
                )
            elif kind == "codex":
                _, path, stat_tuple = item
                self._sync_codex_file(
                    path=path,
                    stat_tuple=stat_tuple,
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    budget=budget,
                )
            elif kind == "claude":
                _, path, stat_tuple = item
                self._sync_incremental_jsonl(
                    provider="claude",
                    path=path,
                    source_key=f"claude:{path}",
                    parse_fn=lambda recs, st, p=path: parse_claude_code_records(
                        recs, path=p, state=st
                    ),
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    stat_tuple=stat_tuple,
                    budget=budget,
                )
            elif kind == "wb_qclaw":
                _, prov, path, stat_tuple = item
                self._sync_incremental_jsonl(
                    provider=prov,
                    path=path,
                    source_key=f"{prov}:{path}",
                    parse_fn=lambda recs, st, pr=prov, p=path: parse_workbuddy_or_qclaw_records(
                        pr, recs, path=p, state=st
                    ),
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    stat_tuple=stat_tuple,
                    budget=budget,
                )
            elif kind == "deepseek":
                _, path, stat_tuple = item
                self._sync_incremental_jsonl(
                    provider="deepseek",
                    path=path,
                    source_key=f"deepseek:{path}",
                    parse_fn=lambda recs, st, p=path: parse_deepseek_records(
                        recs, path=p, state=st
                    ),
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    stat_tuple=stat_tuple,
                    budget=budget,
                )
            elif kind == "sqlite_db":
                _, provider, db_path = item
                self._sync_sqlite_db(
                    provider=provider,
                    db_path=db_path,
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    budget=budget,
                )
            elif kind == "gemini_cli":
                _, path, stat_tuple = item
                self._sync_gemini_cli_file(
                    path=path,
                    stat_tuple=stat_tuple,
                    sink=sink,
                    checkpoints=checkpoints,
                    report=report,
                    provider_counts=provider_counts,
                    cp_cache=cp_cache,
                    cp_stats=cp_stats,
                    budget=budget,
                )
            elif kind == "opt_in_store":
                _, provider, path = item
                try:
                    self._sync_store(
                        provider,
                        path,
                        sink,
                        checkpoints,
                        report,
                        cp_cache=cp_cache,
                        cp_stats=cp_stats,
                        budget=budget,
                    )
                except (*_CAPTURE_ERRORS, RecursionError) as exc:
                    budget.record_file_done()
                    report.skipped_errors += 1
                    report.gap(provider, "read_or_delivery_error")
                    report.errors.append(f"{provider}: {type(exc).__name__}")

        try:
            report.orphaned_checkpoints_pruned = self._maybe_gc_orphaned_checkpoints(
                checkpoints,
                cp_stats if cp_stats is not None else cp_cache,
                active_source_keys=active_source_keys,
            )
        except _CAPTURE_ERRORS:
            report.orphaned_checkpoints_pruned = 0

        report.budget_deferred = budget.deferred
        report.bytes_processed = budget.bytes_processed
        if report.skipped_errors:
            report.status = "degraded"
        summary = ", ".join(f"{k}:{v}" for k, v in sorted(provider_counts.items())) or "no new turns"
        watermark_parts = [
            f"scanned={report.sources_scanned}",
            f"unchanged={report.sources_unchanged}",
        ]
        if report.budget_deferred:
            watermark_parts.append(f"deferred={report.budget_deferred}")
        if report.legacy_checkpoints_upgraded:
            watermark_parts.append(f"upgraded={report.legacy_checkpoints_upgraded}")
        if report.orphaned_checkpoints_pruned:
            watermark_parts.append(f"pruned_checkpoints={report.orphaned_checkpoints_pruned}")
        report.watermark = ",".join(watermark_parts)
        report.message = f"AI chat sync ({summary}); skipped_errors={report.skipped_errors}"
        if report.budget_deferred:
            report.message += f"; budget_deferred={report.budget_deferred}"
        if report.gaps:
            report.message += "; gaps=" + ",".join(
                f"{provider}.{reason}:{count}"
                for provider, reasons in sorted(report.gaps.items())
                for reason, count in sorted(reasons.items())
            )
        return report
