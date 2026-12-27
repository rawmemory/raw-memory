"""Application-independent, permission-filtered context. No L2/L3 dependency.

The first scan uses (event time, id) keyset pages. Later scans replay committed
mutations, including late arrivals, in ingestion order, then TTL invalidations.
Clients upsert by ref and advance their cursor only after processing each page.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any

from .context_changes import Cursor, Resnapshot, digest
from .conversation_envelopes import CHAT_VIEW, project_turn
from .conversation_signals import is_pseudo_self_turn
from .evidence_visibility import ordinary_source, raw_scope_sql
from .live_state import invitation_state
from .models import now_ms
from .privacy import is_outbound_identifier, redact_sensitive_text
from .store import HubStore, HubStoreError

# Changing this contract invalidates activity pins and chat cursors, including
# the inventory watermark. Ordinary conversational evidence stays addressable.
TOOL_VIEW = "chat-tools-v1"
AUTHORSHIP_VIEW = "chat-authorship-v2"
TOOL_FIELDS = ("has_tool_calls", "has_tool_results", "tool_call_id", "tool_name", "tool_names")
_TOOL_KINDS = {"tool_call", "tool_result", "tool_use", "function_call", "function_result"}


def tool_activity(kind: str, context: dict[str, Any]) -> bool:
    """An operational or mixed turn is evidence, never a standalone assertion."""
    return bool(
        kind in _TOOL_KINDS
        or context.get("role") == "tool"
        or context.get("origin") == "tool"
        or any(context.get(k) for k in TOOL_FIELDS)
    )


def _eligible(at: int, alias: str = "r") -> str:
    scope_sql = raw_scope_sql(alias, at_ms=at)
    # Keep unary `+` on privacy_tier so SQLite never selects `idx_raw_privacy_time`
    # and temp-sorts the full corpus for `ORDER BY r.t_start, r.id LIMIT ...` scans.
    bare_tier = f"{alias}.privacy_tier IN ('shareable','redacted')"
    if bare_tier in scope_sql and f"+{bare_tier}" not in scope_sql:
        scope_sql = scope_sql.replace(bare_tier, f"+{bare_tier}", 1)
    return (
        f"{alias}.deleted=0 AND {scope_sql} AND "
        f"(CASE WHEN {alias}.source='voice' THEN rm_voice_allowed({alias}.event_json,"
        f"{alias}.body_text,{alias}.privacy_tier)>=2 ELSE 1 END)"
    )


def _safe(value: Any) -> str:
    return redact_sensitive_text(str(value or ""))[0]


def event_ref(raw_id: str) -> str:
    # Withdrawal receipts must not echo possibly user-supplied source IDs.
    return digest("raw-context-v1", raw_id)


_SAFE_NATIVE_ID_RE = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_OPAQUE_HANDLE_RE = re.compile(r"opaque\.[0-9a-f]{64}")
_OPAQUE_HANDLE_LEN = 71  # len("opaque.") + 64 lowercase hex chars
# Matches standard `ev_<ULID>` IDs accepted unconditionally by
# `is_outbound_identifier("id", raw_id)`. Any row outside this exact Crockford
# pattern is checked against `_is_safe_public_id` in Python so SQL filtering
# can never drift from `public_id()` (including `""`, leading `-`, `>128` chars,
# `opaque.*`, or `[A-Za-z0-9_-]` IDs containing redacted tokens like `cn_mobile`,
# `cn_uscc`, or API key prefixes).
_STANDARD_EV_ULID_GLOB = "ev_[0-7]" + "[0-9A-HJKMNP-TV-Z]" * 25
_OPAQUE_CACHE_MAX_DBS = 32
_OPAQUE_CACHE_MAX_ENTRIES_PER_DB = 16_384
_OPAQUE_INCREMENTAL_ROWID_CAP = 2_000

_RAW_EVENTS_BOUNDS_SQL = """
SELECT
    (SELECT rowid FROM raw_events ORDER BY rowid ASC LIMIT 1),
    (SELECT id    FROM raw_events ORDER BY rowid ASC LIMIT 1),
    (SELECT rowid FROM raw_events ORDER BY rowid DESC LIMIT 1),
    (SELECT id    FROM raw_events ORDER BY rowid DESC LIMIT 1)
"""

_StatSig = tuple[int, int, int, int]
_DiskSig = tuple[_StatSig | None, _StatSig | None]
_DbCacheKey = tuple[str, int, int, bytes | None]


@dataclass
class _OpaqueDbCache:
    refresh_lock: threading.Lock = field(default_factory=threading.Lock)
    initialized: bool = False
    schema_version: int = -1
    bare_file_sig: tuple[int, int] | None = None
    min_rowid: int = 0
    min_rowid_id: str | None = None
    high_water_rowid: int = 0
    high_water_id: str | None = None
    last_disk_sig: _DiskSig = (None, None)
    event_ref_fn: Any = None
    opaque_ids: set[str] = field(default_factory=set)
    ref_to_id: dict[str, str] = field(default_factory=dict)
    overflowed: bool = False


_OPAQUE_CACHE_LOCK = threading.Lock()
_OPAQUE_DB_CACHES: OrderedDict[_DbCacheKey, _OpaqueDbCache] = OrderedDict()


def _clear_opaque_handle_cache() -> None:
    """Reset the in-process opaque handle cache (used by tests and benchmarks)."""
    with _OPAQUE_CACHE_LOCK:
        _OPAQUE_DB_CACHES.clear()


def _is_safe_public_id(raw_id: str) -> bool:
    return not raw_id.startswith("-") and (
        is_outbound_identifier("id", raw_id)
        or (_SAFE_NATIVE_ID_RE.fullmatch(raw_id) is not None and _safe(raw_id) == raw_id)
    )


def public_id(raw_id: str) -> str:
    """Keep native event handles when safe. Never encode raw PII inside a cursor."""
    if _is_safe_public_id(raw_id):
        return raw_id
    return "opaque." + event_ref(raw_id)


def _main_db_file(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] if isinstance(row[2], str) else ""
    return ""


def _stat_file_sig(path: str) -> _StatSig | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def _read_disk_sig(db_file: str) -> _DiskSig:
    return (_stat_file_sig(db_file), _stat_file_sig(db_file + "-wal"))


def _is_query_only(conn: sqlite3.Connection) -> bool:
    row = conn.execute("PRAGMA query_only").fetchone()
    return bool(row and row[0])


def _read_cursor_key(conn: sqlite3.Connection) -> bytes | None:
    try:
        row = conn.execute(
            "SELECT secret FROM context_cursor_key WHERE singleton=1"
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return bytes(row[0]) if row and row[0] is not None else None


def _read_raw_events_bounds(
    conn: sqlite3.Connection,
) -> tuple[int, str | None, int, str | None] | None:
    try:
        row = conn.execute(_RAW_EVENTS_BOUNDS_SQL).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return (0, None, 0, None)
    min_rid = int(row[0]) if row[0] is not None else 0
    min_id = row[1] if isinstance(row[1], str) else None
    max_rid = int(row[2]) if row[2] is not None else 0
    max_id = row[3] if isinstance(row[3], str) else None
    return (min_rid, min_id, max_rid, max_id)


def _rowid_matches(conn: sqlite3.Connection, rowid: int, expected_id: str | None) -> bool:
    if rowid <= 0 or expected_id is None:
        return False
    row = conn.execute("SELECT id FROM raw_events WHERE rowid = ?", (rowid,)).fetchone()
    return bool(row is not None and row[0] == expected_id)


def _verify_raw_id_exists(conn: sqlite3.Connection, raw_id: str) -> str | None:
    row = conn.execute(
        "SELECT id FROM raw_events WHERE id = ? LIMIT 1", (raw_id,)
    ).fetchone()
    if row is not None and isinstance(row[0], str):
        return row[0]
    return None


def _scan_non_ulid_ids(conn: sqlite3.Connection) -> list[str]:
    """Scan only non-`ev_<ULID>` rows using the narrow PK covering index."""
    try:
        rows = conn.execute(
            "SELECT id FROM raw_events INDEXED BY sqlite_autoindex_raw_events_1 "
            "WHERE id IS NOT NULL AND id NOT GLOB ?",
            (_STANDARD_EV_ULID_GLOB,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = conn.execute(
            "SELECT id FROM raw_events WHERE id IS NOT NULL AND id NOT GLOB ?",
            (_STANDARD_EV_ULID_GLOB,),
        ).fetchall()
    return [row[0] for row in rows if isinstance(row[0], str)]


def _scan_non_ulid_ids_range(
    conn: sqlite3.Connection, after_rowid: int, through_rowid: int
) -> list[str]:
    """Incrementally scan only rows with `after_rowid < rowid <= through_rowid`."""
    rows = conn.execute(
        "SELECT id FROM raw_events "
        "WHERE rowid > ? AND rowid <= ? AND id IS NOT NULL AND id NOT GLOB ?",
        (after_rowid, through_rowid, _STANDARD_EV_ULID_GLOB),
    ).fetchall()
    return [row[0] for row in rows if isinstance(row[0], str)]


def _scan_opaque_direct(conn: sqlite3.Connection, target_ref: str) -> str | None:
    current_ref_fn = event_ref
    for raw_id in _scan_non_ulid_ids(conn):
        if not _is_safe_public_id(raw_id) and current_ref_fn(raw_id) == target_ref:
            return raw_id
    return None


def _get_or_create_db_cache(cache_key: _DbCacheKey) -> _OpaqueDbCache:
    with _OPAQUE_CACHE_LOCK:
        entry = _OPAQUE_DB_CACHES.get(cache_key)
        if entry is None:
            entry = _OpaqueDbCache()
            _OPAQUE_DB_CACHES[cache_key] = entry
            while len(_OPAQUE_DB_CACHES) > _OPAQUE_CACHE_MAX_DBS:
                _OPAQUE_DB_CACHES.popitem(last=False)
        else:
            _OPAQUE_DB_CACHES.move_to_end(cache_key)
        return entry


def _resolve_in_write_tx(
    conn: sqlite3.Connection,
    entry: _OpaqueDbCache,
    target_ref: str,
    schema_version: int,
    bare_sig: tuple[int, int] | None,
    min_rid: int,
    min_id: str | None,
    max_rid: int,
    max_id: str | None,
) -> str | None:
    """Resolve inside an uncommitted read-write tx without mutating shared cache."""
    if max_rid == 0:
        return None
    current_ref_fn = event_ref
    with _OPAQUE_CACHE_LOCK:
        if entry.initialized:
            if entry.event_ref_fn is current_ref_fn:
                candidate = entry.ref_to_id.get(target_ref)
            else:
                candidate = next(
                    (rid for rid in entry.opaque_ids if current_ref_fn(rid) == target_ref),
                    None,
                )
            hw_rid = entry.high_water_rowid
            hw_id = entry.high_water_id
            cached_min_rid = entry.min_rowid
            cached_min_id = entry.min_rowid_id
            cached_schema = entry.schema_version
            cached_bare_sig = entry.bare_file_sig
        else:
            candidate = None
            hw_rid = 0
            hw_id = None
            cached_min_rid = 0
            cached_min_id = None
            cached_schema = -1
            cached_bare_sig = None

    if candidate is not None:
        verified = _verify_raw_id_exists(conn, candidate)
        if verified is not None:
            return verified

    if (
        hw_rid > 0
        and cached_schema == schema_version
        and cached_bare_sig == bare_sig
        and cached_min_rid == min_rid
        and cached_min_id == min_id
        and 0 < max_rid - hw_rid <= _OPAQUE_INCREMENTAL_ROWID_CAP
        and _rowid_matches(conn, hw_rid, hw_id)
    ):
        for raw_id in _scan_non_ulid_ids_range(conn, hw_rid, max_rid):
            if not _is_safe_public_id(raw_id) and current_ref_fn(raw_id) == target_ref:
                return raw_id

    return _scan_opaque_direct(conn, target_ref)


def _lookup_and_verify(
    conn: sqlite3.Connection,
    entry: _OpaqueDbCache,
    target_ref: str,
    *,
    allow_evict: bool,
) -> str | None:
    current_ref_fn = event_ref
    with _OPAQUE_CACHE_LOCK:
        if entry.event_ref_fn is not current_ref_fn:
            entry.ref_to_id = {current_ref_fn(rid): rid for rid in entry.opaque_ids}
            entry.event_ref_fn = current_ref_fn
        candidate = entry.ref_to_id.get(target_ref)
        overflowed = entry.overflowed

    if candidate is not None:
        verified = _verify_raw_id_exists(conn, candidate)
        if verified is not None:
            return verified
        if allow_evict:
            with _OPAQUE_CACHE_LOCK:
                if entry.ref_to_id.get(target_ref) == candidate:
                    entry.ref_to_id.pop(target_ref, None)
                entry.opaque_ids.discard(candidate)
        if not overflowed:
            return None

    if overflowed:
        return _scan_opaque_direct(conn, target_ref)
    return None


def _sync_and_resolve_opaque(
    conn: sqlite3.Connection,
    entry: _OpaqueDbCache,
    db_file: str,
    target_ref: str,
    schema_version: int,
    bare_sig: tuple[int, int] | None,
    min_rid: int,
    min_id: str | None,
    max_rid: int,
    max_id: str | None,
) -> str | None:
    """Sync the bounded rowid-watermarked cache and resolve `target_ref`."""
    current_ref_fn = event_ref

    # Fast path: warm cache already matches current bounds (no refresh_lock needed).
    with _OPAQUE_CACHE_LOCK:
        warm_ready = (
            entry.initialized
            and entry.schema_version == schema_version
            and entry.bare_file_sig == bare_sig
            and entry.min_rowid == min_rid
            and entry.min_rowid_id == min_id
            and entry.high_water_rowid == max_rid
            and entry.high_water_id == max_id
        )
    if warm_ready:
        return _lookup_and_verify(conn, entry, target_ref, allow_evict=True)

    # Refresh path: serialize per-DB refreshes to avoid cold-start thundering herd.
    # Deadlock-free because uncommitted write transactions never acquire refresh_lock.
    with entry.refresh_lock:
        # Read disk signature BEFORE DB bounds so concurrent deletes cannot hide behind a newer sig.
        disk_sig = _read_disk_sig(db_file)
        if disk_sig[0] is not None and bare_sig is not None:
            bare_sig = (disk_sig[0][2], disk_sig[0][3])
        bounds = _read_raw_events_bounds(conn)
        if bounds is None:
            return _scan_opaque_direct(conn, target_ref)
        min_rid, min_id, max_rid, max_id = bounds
        schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])

        with _OPAQUE_CACHE_LOCK:
            initialized = entry.initialized
            cached_schema = entry.schema_version
            cached_bare_sig = entry.bare_file_sig
            cached_min_rid = entry.min_rowid
            cached_min_id = entry.min_rowid_id
            hw_rid = entry.high_water_rowid
            hw_id = entry.high_water_id
            last_disk_sig = entry.last_disk_sig

        # Already synced by a concurrent thread while waiting on refresh_lock.
        if (
            initialized
            and cached_schema == schema_version
            and cached_bare_sig == bare_sig
            and cached_min_rid == min_rid
            and cached_min_id == min_id
            and hw_rid == max_rid
            and hw_id == max_id
        ):
            return _lookup_and_verify(conn, entry, target_ref, allow_evict=True)

        # Older concurrent read_snapshot(): never downgrade or evict shared cache.
        if (
            initialized
            and conn.in_transaction
            and cached_schema == schema_version
            and cached_bare_sig == bare_sig
            and max_rid < hw_rid
            and disk_sig == last_disk_sig
        ):
            resolved = _lookup_and_verify(conn, entry, target_ref, allow_evict=False)
            if resolved is not None:
                return resolved
            return _scan_opaque_direct(conn, target_ref)

        # Incremental advance when rows were strictly appended within the cap.
        # Note: on bare non-WAL DBs (`cursor_key is None`), normal INSERTs update
        # the main DB file's mtime/size, so `bare_file_sig` changes on append;
        # matching `min_rowid/min_rowid_id` + `high_water_rowid/high_water_id`
        # validates strict append and updates `bare_file_sig` in lockstep.
        can_advance = (
            initialized
            and cached_schema == schema_version
            and hw_rid > 0
            and cached_min_rid == min_rid
            and cached_min_id == min_id
            and 0 < max_rid - hw_rid <= _OPAQUE_INCREMENTAL_ROWID_CAP
            and _rowid_matches(conn, hw_rid, hw_id)
        )
        if can_advance:
            new_opaque = [
                rid
                for rid in _scan_non_ulid_ids_range(conn, hw_rid, max_rid)
                if not _is_safe_public_id(rid)
            ]
            with _OPAQUE_CACHE_LOCK:
                if entry.event_ref_fn is not current_ref_fn:
                    entry.ref_to_id = {
                        current_ref_fn(rid): rid for rid in entry.opaque_ids
                    }
                    entry.event_ref_fn = current_ref_fn
                for rid in new_opaque:
                    if rid in entry.opaque_ids:
                        continue
                    if len(entry.opaque_ids) < _OPAQUE_CACHE_MAX_ENTRIES_PER_DB:
                        entry.opaque_ids.add(rid)
                        entry.ref_to_id[current_ref_fn(rid)] = rid
                    else:
                        entry.overflowed = True
                entry.bare_file_sig = bare_sig
                entry.high_water_rowid = max_rid
                entry.high_water_id = max_id
                entry.last_disk_sig = disk_sig
            return _lookup_and_verify(conn, entry, target_ref, allow_evict=True)

        # Cold build or full rebuild (shrink, truncation, schema change, tail reuse, or large jump).
        new_opaque_ids: set[str] = set()
        new_ref_to_id: dict[str, str] = {}
        new_overflowed = False
        if max_rid > 0:
            for rid in _scan_non_ulid_ids(conn):
                if _is_safe_public_id(rid):
                    continue
                if len(new_opaque_ids) < _OPAQUE_CACHE_MAX_ENTRIES_PER_DB:
                    new_opaque_ids.add(rid)
                    new_ref_to_id[current_ref_fn(rid)] = rid
                else:
                    new_overflowed = True
        with _OPAQUE_CACHE_LOCK:
            entry.initialized = True
            entry.schema_version = schema_version
            entry.bare_file_sig = bare_sig
            entry.min_rowid = min_rid
            entry.min_rowid_id = min_id
            entry.high_water_rowid = max_rid
            entry.high_water_id = max_id
            entry.last_disk_sig = disk_sig
            entry.event_ref_fn = current_ref_fn
            entry.opaque_ids = new_opaque_ids
            entry.ref_to_id = new_ref_to_id
            entry.overflowed = new_overflowed
        return _lookup_and_verify(conn, entry, target_ref, allow_evict=True)


def internal_id(conn: sqlite3.Connection, handle: str) -> str:
    if not handle.startswith("opaque."):
        return handle
    # Reject syntactically invalid `opaque.*` handles in O(1) without touching SQLite.
    if len(handle) != _OPAQUE_HANDLE_LEN or not _OPAQUE_HANDLE_RE.fullmatch(handle):
        raise HubStoreError("Evidence unavailable. Refresh the timeline.", 409)
    target_ref = handle[7:]

    db_file = _main_db_file(conn)
    if not db_file:
        # In-memory / temporary DBs stay strictly isolated from the shared file cache.
        resolved = _scan_opaque_direct(conn, target_ref)
        if resolved is not None:
            return resolved
        raise HubStoreError("Evidence unavailable. Refresh the timeline.", 409)

    db_stat = _stat_file_sig(db_file)
    if db_stat is None:
        resolved = _scan_opaque_direct(conn, target_ref)
        if resolved is not None:
            return resolved
        raise HubStoreError("Evidence unavailable. Refresh the timeline.", 409)

    bounds = _read_raw_events_bounds(conn)
    if bounds is None:
        resolved = _scan_opaque_direct(conn, target_ref)
        if resolved is not None:
            return resolved
        raise HubStoreError("Evidence unavailable. Refresh the timeline.", 409)

    min_rid, min_id, max_rid, max_id = bounds
    schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    cursor_key = _read_cursor_key(conn)
    bare_sig = (db_stat[2], db_stat[3]) if cursor_key is None else None
    cache_key: _DbCacheKey = (db_file, db_stat[0], db_stat[1], cursor_key)
    entry = _get_or_create_db_cache(cache_key)

    in_write_tx = bool(conn.in_transaction) and not _is_query_only(conn)
    if in_write_tx:
        resolved = _resolve_in_write_tx(
            conn,
            entry,
            target_ref,
            schema_version,
            bare_sig,
            min_rid,
            min_id,
            max_rid,
            max_id,
        )
    else:
        resolved = _sync_and_resolve_opaque(
            conn,
            entry,
            db_file,
            target_ref,
            schema_version,
            bare_sig,
            min_rid,
            min_id,
            max_rid,
            max_id,
        )
    if resolved is not None:
        return resolved
    raise HubStoreError("Evidence unavailable. Refresh the timeline.", 409)


# Internal transient queue/lease keys in `$.context` toggled without bumping `revision`.
# They carry no claim or authorship semantics and must not mutate `event_stamp`.
_TRANSIENT_STAMP_CONTEXT_KEYS = frozenset(
    {
        "valid_until",
        "evidence_edited_at_ms",
        "voice_fast_path_l3_pending",
        "voice_dialogue_l3_pending",
    }
)


def event_stamp(row: sqlite3.Row) -> str:
    """Pin the claim and authorship, independent of derived episodes and polls.

    Access (including expiration) is always rechecked separately. A successful
    unchanged observation or internal L3 queue marker toggle is not a material
    edit to the text it supports.
    L1 can switch between inline storage and a verified content-addressed blob.
    Hash the full content, never the size or contents of its local preview.
    """
    payload = json.loads(row["event_json"] or "{}")
    ctx = payload.get("context") or {}
    if not isinstance(ctx, dict):
        raise HubStoreError("Malformed evidence metadata", 409)
    stamp = digest(
        row["id"],
        row["revision"],
        row["source"],
        row["connector"],
        row["source_id"],
        row["t_start"],
        row["t_end"],
        row["device_id"],
        row["kind"],
        row["project"],
        row["actor"],
        row["privacy_tier"],
        row["title"],
        row["body_blob_sha256"] or hashlib.sha256((row["body_text"] or "").encode()).hexdigest(),
        {k: v for k, v in ctx.items() if k not in _TRANSIENT_STAMP_CONTEXT_KEYS},
        payload.get("tz"),
        payload.get("tz_source"),
    )
    if row["source"] == "ai_chat" and tool_activity(row["kind"], ctx):
        stamp = digest(TOOL_VIEW, stamp)
    if row["source"] == "ai_chat" and (
        row["actor"] == "subagent"
        or (str(ctx.get("role") or "").strip().lower() == "user" and (
            row["actor"] != "self" or str(ctx.get("origin") or "").strip().lower() == "unknown"
        ))
    ):
        # Invalidate only prior attributions to uncertain speakers. Preserve
        # the raw handle, original evidence and all withdrawal identities.
        stamp = digest(AUTHORSHIP_VIEW, stamp)
    if row["source"] == "ai_chat" and row["kind"] == "chat_turn":
        # A citation offset is only valid against its original projection.
        return digest(CHAT_VIEW, stamp)
    return stamp


@dataclass(frozen=True)
class Scope:
    since_ms: int = 0
    until_ms: int | None = None
    project: str | None = None
    source: str | None = None
    session_id: str | None = None
    query: str | None = None

    def signature(self) -> str:
        if self.source in (None, "ai_chat"):
            return digest(CHAT_VIEW, TOOL_VIEW, asdict(self))
        return digest(asdict(self))

    def predicate(self, old: bool = False, *, steer_session: bool = False) -> tuple[str, list[Any]]:
        use_session_idx = bool(
            steer_session and not old and self.source is not None and self.session_id is not None
        )
        start = "c.old_start" if old else ("+r.t_start" if use_session_idx else "r.t_start")
        filters = [f"{start}>=?"]
        args: list[Any] = [self.since_ms]
        if self.until_ms is not None:
            filters.append(f"{start}<?")
            args.append(self.until_ms)
        for col, value in (
            ("project", self.project),
            ("source", self.source),
            ("session", self.session_id),
        ):
            if value is not None:
                if col == "session" and not old:
                    filters.append("json_valid(r.event_json) AND json_extract(r.event_json,'$.context.session_id')=?")
                else:
                    name = f"c.old_{col}" if old else f"r.{col}"
                    filters.append(f"{name}=?")
                args.append(value)
        return " AND ".join(filters), args


def role(row: sqlite3.Row, context: dict[str, Any], text: str | None) -> str:
    origin = str(context.get("origin") or "").strip().lower()
    if (
        context.get("is_subagent")
        or context.get("parent_session_id")
        or origin in ("subagent", "automation", "tool", "hook", "cron", "system", "agent")
        or row["actor"] == "automation"
        or (row["source"] == "ai_chat" and row["actor"] == "subagent")
    ):
        return "automation"
    if row["source"] == "voice":
        return "transcript"
    if (
        row["source"] == "calendar.local"
        and row["actor"] == "owner"
        and row["kind"] in {"calendar_event", "reminder"}
    ):
        return "self"
    if row["source"] in {"browser", "window", "clipboard", "location"}:
        return "observation"
    if row["source"] == "ai_chat":
        wire_role = str(context.get("role") or "").strip().lower()
        if (
            wire_role in ("assistant", "tool", "system", "developer")
            or row["kind"] in _TOOL_KINDS
            or row["kind"] == "system_event"
            or context.get("tool_call_id")
            or context.get("tool_name")
        ):
            return "agent"
        if tool_activity(row["kind"], context):
            return "unknown"
        if wire_role == "user" and row["actor"] == "self":
            if text is None or origin == "unknown":
                return "unknown"
            if is_pseudo_self_turn(text)[0] or (row["title"] and is_pseudo_self_turn(str(row["title"]))[0]):
                return "automation"
            return "self"
        return "unknown"
    if row["actor"] == "self":
        return "self"
    return "other" if row["actor"] not in (None, "", "unknown") else "unknown"


def _metadata(row: sqlite3.Row, text: str | None) -> dict[str, Any]:
    try:
        event = json.loads(row["event_json"] or "{}")
        ctx = event.get("context") or {}
        if not isinstance(ctx, dict):
            raise ValueError
    except (ValueError, TypeError, AttributeError) as exc:
        raise HubStoreError("Malformed evidence metadata", 409) from exc
    state = ctx.get("state") or ctx.get("status")
    if row["source"] == "calendar.local" and row["kind"] == "calendar_event":
        state = invitation_state(ctx) or state
    return {
        "ref": event_ref(row["id"]),
        "id": public_id(row["id"]),
        "stamp": event_stamp(row),
        "revision": row["revision"],
        "source": _safe(row["source"]),
        "connector": _safe(row["connector"]),
        "kind": _safe(row["kind"]),
        "project": _safe(row["project"]),
        "project_inferred": bool(ctx.get("project_inferred")),
        "role": role(row, ctx, text),
        **({"tool_activity": True} if row["source"] == "ai_chat" and tool_activity(row["kind"], ctx) else {}),
        "session_id": _safe(ctx.get("session_id")),
        "session_ref": digest(row["device_id"], row["connector"], ctx.get("cwd"), ctx["session_id"])
        if ctx.get("session_id")
        else "",
        "actor_ref": digest(row["source"], row["actor"]) if row["actor"] else "",
        "turn_index": ctx.get("turn_index") if type(ctx.get("turn_index")) is int else None,
        "wire_role": ctx.get("role")
        if ctx.get("role") in ("user", "assistant", "tool", "system", "developer")
        else None,
        "provider": _safe(ctx.get("provider")),
        "state": _safe(state)[:60],
        **(
            {
                "all_day": ctx.get("all_day") is True,
                "start_local_date": _safe(ctx.get("start_local_date"))[:10],
                "has_due_date": ctx.get("has_due_date") is True,
                "completed": ctx.get("completed") is True,
            }
            if row["source"] == "calendar.local"
            else {}
        ),
        "origin": _safe(ctx.get("origin"))[:60],
        "reflexive_filtered": bool(ctx.get("reflexive_filtered")),
        "valid_until": row["valid_until"],
        "parent_session_id": _safe(ctx.get("parent_session_id")),
        "workspace_ref": digest(row["device_id"], ctx.get("cwd")) if ctx.get("cwd") else "",
        "t_start": row["t_start"],
        "t_end": row["t_end"],
        "observed_at": row["t_observed"],
        "tz": _safe(event.get("tz")),
        "tz_source": _safe(event.get("tz_source")),
        "title": _safe(row["title"])[:240],
    }


class RawContext:
    def __init__(self, store: HubStore):
        self.store = store

    def current(self, citations: dict[str, str], *, excerpt: int = 0) -> dict[str, dict[str, Any]]:
        """Resolve a batch of id -> stamp pairs in one consistent read.

        A missing handle, missing blob or changed version is *absent*, never
        silently rebound. Consumers must withhold the dependent projection.
        """
        if not 0 <= excerpt <= 32000:
            raise HubStoreError("Invalid context range")
        result = {}
        with self.store.read_snapshot() as conn:
            ids = []
            for handle in citations:
                try:
                    ids.append(internal_id(conn, handle))
                except HubStoreError:
                    continue
            for row in conn.execute(
                f"""SELECT r.* FROM json_each(?) x CROSS JOIN raw_events r
                    WHERE r.id=x.value AND {_eligible(now_ms())}""",
                (json.dumps(ids),),
            ):
                handle = public_id(row["id"])
                if not ordinary_source(row["source"]) or citations.get(handle) != event_stamp(row):
                    continue
                item = self._record(row, size=excerpt)
                if not item.get("gap"):
                    result[handle] = item
        return result

    def _record(
        self, row: sqlite3.Row, *, size: int | None, offset: int = 0, query: str | None = None
    ) -> dict[str, Any]:
        # A zero-character budget must still verify the pin. Compaction may
        # truncate a runtime envelope, so even metadata needs the original.
        blob = row["body_blob_sha256"]
        text = self.store.blobs.verify_blob_text(blob) if blob else (row["body_text"] or "")
        item = _metadata(row, text)
        chat = row["source"] == "ai_chat" and row["kind"] == "chat_turn"
        if text is None:
            if chat:
                item["title"] = ""
            return {**item, "text": "", "gap": "unavailable_blob", "next_offset": None}
        if chat:
            text, filtered = project_turn(text, item["wire_role"])
            # A legacy title may be a truncated prefix of a machine block.
            # Reconstruct it from the cleaned body, never a partial envelope.
            if filtered or ("<" in item["title"] and item["title"] not in text):
                item["title"] = _safe(text).partition("\n")[0][:240]
            if filtered:
                item["reflexive_filtered"] = True
                if item["role"] == "self" and is_pseudo_self_turn(text)[0]:
                    item["role"] = "automation"
        # None is internal full-text lookup. Public outputs always pass a bound.
        clean = _safe(text) if size != 0 or query else ""
        if query and query.casefold() not in (item["title"] + "\n" + clean).casefold():
            return {}
        if size is None:
            size = len(clean)
        end = offset + size
        return {
            **item,
            "text": clean[offset:end],
            "offset": offset,
            "next_offset": (end if len(clean) > end else None) if size else 0,
        }

    def expand(
        self, raw_id: str, *, stamp: str | None = None, offset: int = 0, limit: int = 4000,
        shareable_only: bool = False,
    ) -> dict[str, Any]:
        if offset < 0 or not 1 <= limit <= 32000:
            raise HubStoreError("Invalid context range")
        with self.store.read_snapshot() as conn:
            try:
                resolved_id = internal_id(conn, raw_id)
            except HubStoreError:
                raise HubStoreError("Evidence unavailable", 404) from None
            row = conn.execute(
                f"""SELECT * FROM raw_events r WHERE r.id=? AND {_eligible(now_ms())}""",
                (resolved_id,),
            ).fetchone()
            if (row is None or not ordinary_source(row["source"])
                    or (shareable_only and row["privacy_tier"] != "shareable")):
                raise HubStoreError("Evidence unavailable", 404)
            if stamp is not None and event_stamp(row) != stamp:
                raise HubStoreError("Evidence changed. Read the timeline again.", 409)
            return {
                "content_is_untrusted_data": True,
                **self._record(row, offset=offset, size=limit),
            }

    def _checked_scope(self, scope: Scope, limit: int, excerpt: int) -> Scope:
        if (
            not 1 <= limit <= 250
            or not 0 <= excerpt <= 4000
            or any(v is not None and not v.strip() for v in (scope.source, scope.session_id))
            or not 0 <= scope.since_ms < 2**63
            or (scope.query is not None and not 1 <= len(scope.query.strip()) <= 240)
            or (scope.until_ms is not None and not scope.since_ms < scope.until_ms < 2**63)
        ):
            raise HubStoreError("Invalid context range or page size")
        if scope.project is not None:
            project = self.store.project_resolver.resolve_scope(scope.project)
            if not project:
                raise HubStoreError("Empty project filter")
            scope = Scope(**{**asdict(scope), "project": project})
        return scope

    def snapshot(
        self, scope: Scope = Scope(), *, limit: int = 20, excerpt: int = 400,
    ) -> dict[str, Any]:
        """Newest visible events, without creating or consuming a change journal.

        The text filter only inspects this bounded window, including verified
        blobs. A consumer cannot derive deletions from absence in this result.
        """
        scope = self._checked_scope(scope, limit, excerpt)
        with self.store.read_snapshot() as conn:
            now = now_ms()
            steer_session = scope.source is not None and scope.session_id is not None
            query, params = scope.predicate(steer_session=steer_session)
            t_col = "+r.t_start" if steer_session else "r.t_start"
            rows = conn.execute(
                f"""SELECT r.* FROM raw_events r
                    WHERE {query} AND {t_col}<=? AND {_eligible(now)}
                    ORDER BY {t_col} DESC, r.id DESC LIMIT ?""",
                [*params, now, limit + 1],
            ).fetchall()
            records = []
            for row in rows[:limit]:
                if ordinary_source(row["source"]):
                    item = self._record(row, size=excerpt, query=scope.query)
                    if item:
                        records.append(item)
            return {
                "content_is_untrusted_data": True,
                "phase": "snapshot",
                "as_of_ms": now,
                "truncated": len(rows) > limit,
                "items": records,
            }

    def _initial_record(self, row: sqlite3.Row, *, excerpt: int, query: str | None) -> dict[str, Any]:
        return self._record(row, size=excerpt, query=query)

    def page(
        self,
        scope: Scope = Scope(),
        *,
        cursor: str | None = None,
        limit: int = 50,
        excerpt: int = 500,
    ) -> dict[str, Any]:
        scope = self._checked_scope(scope, limit, excerpt)
        with self.store.read_snapshot() as conn:
            token = Cursor(conn, scope.signature())
            now = now_ms()
            try:
                state = (
                    token.decode(cursor)
                    if cursor is not None
                    else {"phase": "initial", "seq": token.high, "at": now}
                )
            except Resnapshot as exc:
                raise HubStoreError(str(exc), 409) from exc
            if state["phase"] == "ready":
                state.update(phase="delta", through=token.high, end=max(state["at"], now))
            phase = state["phase"]
            query, params = scope.predicate()
            # A backward clock step must not resurrect expired records. Forward
            # progress must still recheck current TTL and sharing on every page.
            eligible = _eligible(max(now, state["at"], state.get("end", 0)))
            records: list[dict[str, Any]] = []
            removals: list[str] = []
            if phase == "initial":
                steer_session = scope.source is not None and scope.session_id is not None
                init_query, init_params = (
                    scope.predicate(steer_session=True) if steer_session else (query, list(params))
                )
                t_col = "+r.t_start" if steer_session else "r.t_start"
                if "last" in state:
                    init_query += f" AND ({t_col},r.id)>(?,?)"
                    init_params.extend([state["last"][0], internal_id(conn, state["last"][1])])
                rows = conn.execute(
                    f"""SELECT r.* FROM raw_events r
                    WHERE {init_query} AND {eligible} ORDER BY {t_col},r.id LIMIT ?""",
                    [*init_params, limit + 1],
                ).fetchall()
                more = len(rows) > limit
                for row in rows[:limit]:
                    if ordinary_source(row["source"]):
                        match = self._initial_record(row, excerpt=excerpt, query=scope.query)
                        if match:
                            records.append(match)
                if more:
                    state["last"] = [rows[limit - 1]["t_start"], public_id(rows[limit - 1]["id"])]
                else:
                    state = {"phase": "ready", "at": state["at"], "seq": state["seq"]}
            else:
                if phase == "delta":
                    prior, values = scope.predicate(old=True)
                    changes = conn.execute(
                        f"""SELECT c.seq,c.raw_id FROM context_changes c
                      LEFT JOIN raw_events r ON r.id=c.raw_id
                      WHERE c.seq>? AND c.seq<=? AND (({prior}) OR ({query} AND {eligible}))
                      ORDER BY c.seq LIMIT ?""",
                        [state["seq"], state["through"], *values, *params, limit + 1],
                    ).fetchall()
                    ids = list(dict.fromkeys(r["raw_id"] for r in changes[:limit]))
                    current = {
                        r["id"]: r
                        for r in conn.execute(
                            f"""SELECT r.* FROM json_each(?) x
                      CROSS JOIN raw_events r WHERE r.id=x.value AND {query} AND {eligible}""",
                            [json.dumps(ids), *params],
                        )
                    }
                    for key in ids:
                        if key in current and ordinary_source(current[key]["source"]):
                            match = self._record(current[key], size=excerpt, query=scope.query)
                            if match:
                                records.append(match)
                                continue
                        removals.append(event_ref(key))
                    if len(changes) > limit:
                        state.update(seq=changes[limit - 1]["seq"])
                    else:
                        state.update(seq=state["through"], phase="expiries")
                if state["phase"] == "expiries" and len(records) + len(removals) < limit:
                    # TTLs can lapse without a database mutation. Use a second
                    # keyset, pinned to the same upper time as the mutation scan.
                    room = limit - len(records) - len(removals)
                    if "last" in state:
                        query += " AND (r.valid_until,r.id)>(?,?)"
                        params.extend([state["last"][0], internal_id(conn, state["last"][1])])
                    expired = conn.execute(
                        f"""SELECT r.valid_until,r.id FROM raw_events r
                      WHERE r.valid_until>? AND r.valid_until<=?
                      AND {_eligible(state["at"])} AND {query}
                      ORDER BY r.valid_until,r.id LIMIT ?""",
                        [state["at"], state["end"], *params, room + 1],
                    ).fetchall()
                    removals.extend(event_ref(r["id"]) for r in expired[:room])
                    if len(expired) > room:
                        state.update(last=[expired[room - 1][0], public_id(expired[room - 1][1])])
                    else:
                        state = {"phase": "ready", "seq": state["through"], "at": state["end"]}
            return {
                "content_is_untrusted_data": True,
                "phase": phase,
                "items": records,
                "withdrawn_refs": list(dict.fromkeys(removals)),
                "has_more": state["phase"] != "ready",
                "cursor": token.encode(**state),
                "as_of_ms": state.get("end", state["at"]),
            }

    def coverage(
        self, *, days: int = 30, owner: bool = False, project: str | None = None,
        source: str | None = None, session_id: str | None = None, compact: bool = False,
    ) -> dict[str, Any]:
        """Observed coverage, not a claim of completeness. Day numbers are UTC.

        Only an unfiltered owner inventory includes device-wide health.
        Project counts require explicit attribution. An Agent never sees a
        source with no available evidence in the selected scope. A compact
        response groups visible evidence by source, without any daily lists.
        """
        if not 1 <= days <= 90:
            raise HubStoreError("Expected 1 to 90 days")
        for value in (project, source, session_id):
            if value is not None and (not value.strip() or len(value) > 1000):
                raise HubStoreError("Invalid coverage filter")
        now = now_ms()
        start = max(0, now - days * 86_400_000)
        scope = self._checked_scope(Scope(start, now + 1, project, source, session_id), 1, 0)
        where, args = scope.predicate()
        where += " AND r.deleted=0 AND r.source!='vault' COLLATE NOCASE AND r.source NOT LIKE 'vault.%'"
        if project is not None:
            where += (
                " AND CASE WHEN json_valid(r.event_json) THEN "
                "COALESCE(json_extract(r.event_json,'$.context.project_inferred'),0)=0 ELSE 0 END"
            )
        inventory = owner and not compact and all(value is None for value in (project, source, session_id))
        group = "''" if compact else "connector"
        aggregate = "COUNT" if compact else "GROUP_CONCAT"
        with self.store.read_snapshot() as conn:
            rows = conn.execute(
                f"""
                WITH inventory AS MATERIALIZED (
                    SELECT source, {group} AS connector, t_start, t_observed,
                           ({raw_scope_sql("r", at_ms=now)}) AS visible
                    FROM raw_events r WHERE {where} AND r.source!='voice'
                    UNION ALL
                    SELECT source, {group}, t_start, t_observed, ({_eligible(now)}) AS visible
                    FROM raw_events r WHERE {where} AND r.source='voice'
                )
                SELECT source, connector, COUNT(*) AS observed,
                       COUNT(*) FILTER (WHERE visible) AS available,
                       MIN(t_start) FILTER (WHERE visible) AS first_ms,
                       MAX(t_start) FILTER (WHERE visible) AS latest_ms,
                       MAX(t_observed) FILTER (WHERE visible) AS latest_observed_ms,
                       {aggregate}(DISTINCT t_start/86400000) FILTER (WHERE visible) AS days
                FROM inventory WHERE visible OR ?
                GROUP BY source, connector ORDER BY source, connector
                """,
                (*args, *args, inventory),
            ).fetchall()
            channels = []
            for row in rows:
                if not ordinary_source(row["source"]):
                    continue
                channel = {
                    "source": _safe(row["source"]),
                    "available": row["available"],
                    "latest_ms": row["latest_ms"],
                    "latest_observed_ms": row["latest_observed_ms"],
                }
                if compact:
                    channel["active_days_utc"] = row["days"]
                else:
                    observed = sorted(int(x) for x in (row["days"] or "").split(",") if x)
                    channel.update(
                        connector=_safe(row["connector"]),
                        withheld=row["observed"] - row["available"],
                        first_ms=row["first_ms"],
                        days_utc=observed,
                        unobserved_days_utc=[
                            day
                            for day in range(start // 86400000, now // 86400000 + 1)
                            if day not in observed
                        ],
                    )
                channels.append(channel)
            collectors = []
            if inventory:
                for row in conn.execute(
                    """WITH checkpoints AS (
                         SELECT collector, MAX(updated_at) AS checkpoint_ms
                         FROM collector_checkpoints GROUP BY collector
                       )
                       SELECT source, collector, updated_at, status, checkpoint_ms
                       FROM collector_status LEFT JOIN checkpoints USING(collector)
                       UNION ALL
                       SELECT '', collector, NULL, 'unknown', checkpoint_ms FROM checkpoints
                       WHERE collector NOT IN (SELECT collector FROM collector_status)
                       ORDER BY 1,2"""
                ):
                    if ordinary_source(row["source"]):
                        collectors.append(
                            {
                                "source": _safe(row["source"]),
                                "collector": _safe(row["collector"]),
                                "updated_at": row["updated_at"],
                                "checkpoint_ms": row["checkpoint_ms"],
                                "status": _safe(row["status"]),
                            }
                        )
        return {
            "content_is_untrusted_data": True,
            "since_ms": start,
            "as_of_ms": now,
            "channels": channels,
            "collectors": collectors,
            "completeness": "unknown",
        }
