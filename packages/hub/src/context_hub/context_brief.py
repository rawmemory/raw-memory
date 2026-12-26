"""Small, cited, read-only projections. No model, new memory, or dispatch."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time as time_mod
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import live_state
from .agent_catalog import is_vault_lookup
from .agent_pause import paused as paused
from .blob_store import BlobStore
from .context_stream import RawContext, _eligible, event_stamp, public_id
from .evidence_visibility import has_raw_blob_col, ordinary_source, raw_scope_sql
from .markdown_sync import estimate_text_tokens
from .models import now_ms
from .privacy import is_outbound_identifier, redact_sensitive_text
from .store import HubStore, HubStoreError
from .tokenizer import index_tokens
from .work_lifecycle import delivery_stage, normalize_work_lifecycle

MAX_BRIEF_ITEMS = 12
MAX_BRIEF_BROWSER_ITEMS = 4
TextPins = tuple[tuple[str, str], ...]
_DAY = 86_400_000
_CI = ("workflow_run", "ci_run")
_DELIVERY = ("issue", "pull_request", "pr", "work_item", "deployment", "release", "milestone", "task", *_CI)
_HEX64_RE = re.compile(r"[a-fA-F0-9]{64}")
_HEX32_RE = re.compile(r"[a-fA-F0-9]{32}")
_OPAQUE_ID_RE = re.compile(r"opaque\.[a-f0-9]{64}")
_BRIEF_ID_FIELDS = frozenset({
    "id", "evidence_id", "evidence_ids", "decision_id", "overlaps", "newer_id", "older_id", "src_id", "dst_id",
})
_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s]+")
_ASCII_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BRIEF_CACHE_TTL_MS = 5_000
_BRIEF_CACHE_MAX_ENTRIES = 16
_SUPERCEDE_FTS_UNFILTERED_CAP = 257


@dataclass(frozen=True)
class _BriefPinCacheEntry:
    fingerprint: tuple[Any, ...]
    as_of_ms: int
    mono_at: float
    expires_at_ms: int
    pins: frozenset[tuple[str, str]]


_BRIEF_PIN_CACHE_LOCK = threading.Lock()
_BRIEF_PIN_CACHE: OrderedDict[tuple[Any, ...], _BriefPinCacheEntry] = OrderedDict()


def _has_index(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (name,),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False


def _file_version_sig(
    path: Path,
    *,
    head_start: int = 0,
    head_len: int = 0,
    include_inode_mtime: bool = True,
    treat_empty_as_absent: bool = False,
) -> tuple[Any, ...] | None:
    try:
        st = path.stat()
        if treat_empty_as_absent and st.st_size == 0:
            return None
        head = b""
        if head_len > 0 and st.st_size >= head_start + head_len:
            with path.open("rb") as fh:
                fh.seek(head_start)
                head = fh.read(head_len)
        if include_inode_mtime:
            return (st.st_ino, st.st_size, st.st_mtime_ns, head)
        return (st.st_size, head)
    except OSError:
        return None


def _memory_dir_version_sig(data_dir: Path) -> tuple[Any, ...] | None:
    mem_dir = data_dir / "memory"
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return None
    parts: list[Any] = [
        _file_version_sig(mem_dir / "MEMORY.md"),
        _file_version_sig(mem_dir / ".raw-memory-manifest.json"),
    ]
    dec_dir = mem_dir / "decisions"
    if dec_dir.is_dir() and not dec_dir.is_symlink():
        try:
            st_dir = dec_dir.stat()
            entries = sorted(
                (p.name, p.stat().st_mtime_ns, p.stat().st_size)
                for p in dec_dir.iterdir()
                if p.is_file() and not p.is_symlink() and p.suffix == ".md"
            )
            parts.append((st_dir.st_mtime_ns, tuple(entries)))
        except OSError:
            parts.append(None)
    return tuple(parts)


def _brief_snapshot_fingerprint(store: HubStore, conn: sqlite3.Connection) -> tuple[Any, ...]:
    """Build a lightweight read-only version token that changes on any DB or config mutation."""
    sv = conn.execute("PRAGMA schema_version").fetchone()[0]
    dv = conn.execute("PRAGMA data_version").fetchone()[0]
    if store.in_memory:
        return ("mem", id(conn), sv, dv, conn.total_changes)
    db_path = Path(store.db_path)
    data_dir = Path(store.data_dir).expanduser()
    return (
        "file",
        sv,
        dv,
        conn.total_changes,
        # Bytes 24..44 cover the SQLite file change counter + schema cookie.
        _file_version_sig(db_path, head_start=24, head_len=20, include_inode_mtime=True),
        # An empty 0-byte `-wal` is recreated with a fresh inode/mtime across clean opens.
        _file_version_sig(
            Path(f"{db_path}-wal"),
            head_start=0,
            head_len=32,
            include_inode_mtime=True,
            treat_empty_as_absent=True,
        ),
        # WAL-index header bytes 0..48 change on every WAL commit (`iChange`, `mxFrame`, checksums);
        # omit inode/mtime because ephemeral `-shm` can be recreated across read-only opens.
        _file_version_sig(
            Path(f"{db_path}-shm"), head_start=0, head_len=48, include_inode_mtime=False
        ),
        _file_version_sig(data_dir / "entity_registry.json"),
        _file_version_sig(data_dir / "project_aliases.json"),
        _memory_dir_version_sig(data_dir),
    )


def _brief_cache_key(
    store: HubStore,
    scope: str | None,
    clamped_minutes: int,
    budget: int,
    q: str,
    cloud: bool,
    transport: bool,
    text_pins: TextPins,
) -> tuple[Any, ...]:
    store_key = f"mem:{id(store)}" if store.in_memory else str(Path(store.db_path).resolve())
    return (store_key, scope, clamped_minutes, budget, q, bool(cloud), bool(transport), text_pins)


def _extract_brief_pins(result: dict[str, Any]) -> frozenset[tuple[str, str]]:
    pins: set[tuple[str, str]] = set()
    for item in result.get("items") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("stamp"), str):
            pins.add((item["id"], item["stamp"]))
    for b in result.get("browser_context") or []:
        if isinstance(b, dict) and isinstance(b.get("evidence_id"), str) and isinstance(b.get("stamp"), str):
            pins.add((b["evidence_id"], b["stamp"]))
    return frozenset(pins)


def _store_brief_pins(
    key: tuple[Any, ...],
    fingerprint: tuple[Any, ...],
    as_of_ms: int,
    expires_at_ms: int,
    pins: frozenset[tuple[str, str]],
) -> None:
    entry = _BriefPinCacheEntry(
        fingerprint=fingerprint,
        as_of_ms=as_of_ms,
        mono_at=time_mod.monotonic(),
        expires_at_ms=expires_at_ms,
        pins=pins,
    )
    with _BRIEF_PIN_CACHE_LOCK:
        _BRIEF_PIN_CACHE[key] = entry
        _BRIEF_PIN_CACHE.move_to_end(key)
        while len(_BRIEF_PIN_CACHE) > _BRIEF_CACHE_MAX_ENTRIES:
            _BRIEF_PIN_CACHE.popitem(last=False)


def _lookup_brief_pins(
    key: tuple[Any, ...],
    fingerprint: tuple[Any, ...],
    now: int,
) -> frozenset[tuple[str, str]] | None:
    mono_now = time_mod.monotonic()
    with _BRIEF_PIN_CACHE_LOCK:
        entry = _BRIEF_PIN_CACHE.get(key)
        if entry is None:
            return None
        if (
            entry.fingerprint != fingerprint
            or now < entry.as_of_ms
            or now >= entry.expires_at_ms
            or (mono_now - entry.mono_at) >= (_BRIEF_CACHE_TTL_MS / 1000.0)
        ):
            _BRIEF_PIN_CACHE.pop(key, None)
            return None
        _BRIEF_PIN_CACHE.move_to_end(key)
        return entry.pins


def clear_brief_pin_cache() -> None:
    with _BRIEF_PIN_CACHE_LOCK:
        _BRIEF_PIN_CACHE.clear()


def compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _is_preserved_brief_identifier(field: str, value: str) -> bool:
    if field == "stamp":
        return _HEX64_RE.fullmatch(value) is not None
    if field == "object_id":
        return _HEX32_RE.fullmatch(value) is not None
    if field in _BRIEF_ID_FIELDS:
        return is_outbound_identifier(field, value) or _OPAQUE_ID_RE.fullmatch(value) is not None
    return False


def scrub_brief_payload(obj: Any, field: str = "") -> Any:
    """Scrub outbound PII/secrets/home paths from brief payloads without corrupting stamps or opaque IDs."""
    if isinstance(obj, str):
        if _is_preserved_brief_identifier(field, obj):
            return obj
        safe = _HOME_PATH_RE.sub("/<home>", obj)
        return redact_sensitive_text(safe)[0]
    if type(obj) is int and 13_000_000_000 <= obj < 20_000_000_000:
        return redact_sensitive_text(str(obj))[0]
    if isinstance(obj, list):
        return [scrub_brief_payload(item, field) for item in obj]
    if isinstance(obj, tuple):
        return tuple(scrub_brief_payload(item, field) for item in obj)
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            safe_k = redact_sensitive_text(_HOME_PATH_RE.sub("/<home>", str(k)))[0]
            out[safe_k] = scrub_brief_payload(v, str(k))
        return out
    return obj


def brief_text(result: dict[str, Any], *, text_pins: TextPins = ()) -> str:
    """Only the session-bound brief can resolve short text pins to structured citations."""
    if result.get("paused"):
        return "Context paused."
    items = result.get("items") or []
    rel = result.get("cross_channel_relations") or {}
    browser = result.get("browser_context") or []
    if result.get("truncated") and not items and not rel and not browser:
        return "Evidence exceeds this budget. Availability unknown. Increase max_tokens."
    rows = ["Evidence only. Availability unknown. Confirm actions."]
    for index, item in enumerate(items):
        flag = " [overlapping times]" if item.get("overlaps") else ""
        end = f" to {item['until']}" if item.get("until") else ""
        project = f" project={compact_json(item['project'])}" if item.get("project") else ""
        prefix, title = "", item["title"]
        if text_pins:
            ref, version = text_pins[index]
            prefix, title = f"id={ref} stamp={version} ", compact_json(title)
        rows.append(f"{prefix}{item['type']} {item['at']}{end}{flag}{project} {title}")
    for b_index, b_item in enumerate(browser):
        b_kind = str(b_item.get("signal_kind") or b_item.get("type") or "page")
        b_dom = f" {b_item['domain']}" if b_item.get("domain") else ""
        b_proj = f" project={compact_json(b_item['project'])}" if b_item.get("project") else ""
        prefix, b_title = "", str(b_item.get("title") or "")
        pin_idx = len(items) + b_index
        if text_pins and pin_idx < len(text_pins):
            ref, version = text_pins[pin_idx]
            prefix, b_title = f"id={ref} stamp={version} ", compact_json(b_title)
        rows.append(f"{prefix}browser:{b_kind}{b_dom}{b_proj} {b_title}")
    if isinstance(rel, dict):
        for wk in rel.get("work_items") or []:
            wk_key = str(wk.get("work_item_key") or "")
            stage = str(wk.get("latest_stage") or "linked")
            status = str(wk.get("effective_status") or "active")
            due = f" due={wk['due_at']}" if wk.get("due_at") else ""
            proj = f" project={compact_json(wk['project'])}" if wk.get("project") else ""
            title = f" {wk['latest_title']}" if wk.get("latest_title") else ""
            rows.append(f"relation work_item {wk_key} stage={stage} status={status}{due}{proj}{title}")
        for ts in rel.get("temporal_supersessions") or []:
            title = f" {ts['title']}" if ts.get("title") else ""
            rows.append(f"relation {ts.get('relation', 'supersedes')} {ts.get('older_id', '')}{title}")
        for ex in rel.get("executions") or []:
            sk = str(ex.get("session_key") or "")
            st = str(ex.get("latest_status") or "observed")
            stopped = f" stopped={ex['stopped_at']}" if ex.get("stopped_at") else ""
            nxt = f" next={ex['next_step']}" if ex.get("next_step") else ""
            rows.append(f"relation execution {sk} status={st}{stopped}{nxt}")
        for cl in rel.get("causal_links") or []:
            rows.append(
                f"relation causal {cl.get('src_id', '')} {cl.get('relation', '')} {cl.get('dst_id', '')}"
            )
        for person in rel.get("active_people") or []:
            roles = ",".join(str(r) for r in (person.get("roles") or []))
            role_part = f" roles={roles}" if roles else ""
            rows.append(f"relation person {person.get('display_name') or person.get('person_key', '')}{role_part}")
    return "\n".join(rows) if len(rows) > 1 else "No qualifying evidence in the selected window. Availability unknown."


def _clean(value: Any, size: int = 112) -> str:
    safe = re.sub(r"/(?:Users|home)/[^/\s]+", "/<home>", str(value or ""))
    text = " ".join(redact_sensitive_text(safe)[0].split())
    return text if len(text) <= size else text[:size - 1].rstrip() + "…"


def _iso(at: int, *, precise: bool = False) -> str:
    # Minute truncation can erase a real overlap or make a deadline look overdue.
    precision = "minutes"
    if precise and at % 60_000:
        precision = "milliseconds" if at % 1000 else "seconds"
    return datetime.fromtimestamp(at / 1000, UTC).astimezone().isoformat(timespec=precision)


def _day_rank(local_day, due, due_date, deadline, timezone) -> int | None:
    """Sort a declared calendar date by its local day boundary, never by task creation."""
    day = str(local_day or due or due_date or deadline or "").strip()
    if not local_day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return None
    try:
        zone = ZoneInfo(str(timezone)) if timezone else None
        start = datetime.combine(date.fromisoformat(day), time.min, tzinfo=zone)
        return int(start.timestamp() * 1000)
    except (ZoneInfoNotFoundError, ValueError, OverflowError, OSError):
        return None


def _matches_local_day(at: int, day: date, zone: Any) -> bool:
    if zone:
        return datetime.fromtimestamp(at / 1000, ZoneInfo(str(zone))).date() == day
    # Floating events can use any civil offset. Reject impossible dates
    # without assuming the source is in the host timezone.
    earliest = datetime.fromtimestamp(at / 1000 - 12 * 3600, UTC).date()
    latest = datetime.fromtimestamp(at / 1000 + 14 * 3600, UTC).date()
    return earliest <= day <= latest


def _agenda(row: sqlite3.Row, ctx: dict, now: int) -> tuple[int, dict] | None:
    """A validity lease is not the appointment time, and creation is not a due date."""
    disposition = live_state.invitation_state(ctx)
    if disposition in ("cancelled", "completed") or ctx.get("start_inferred"):
        return None
    start, end = row["t_start"], row["t_end"]
    if row["kind"] in ("reminder", "task"):
        if ctx.get("has_due_date") is False:
            return None
        declarations = [str(ctx[k]).strip() for k in ("due", "due_date", "deadline") if ctx.get(k)]
        if not declarations and ctx.get("has_due_date") is not True:
            return None
        due = end or (start if ctx.get("has_due_date") is True else 0)
        # A date-only deadline represents the whole civil day. Midnight
        # in a storage format is not an assertion that the task is overdue.
        try:
            day = str(ctx.get("due_local_date") or "").strip()
            key = ctx.get("timezone")
            timed = None
            for text in declarations:
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
                    if day and day != text:
                        return None
                    day = text
                else:
                    parsed = datetime.fromisoformat(text)
                    if parsed.tzinfo is None or abs(parsed.timestamp() * 1000 - due) >= 1000:
                        return None
                    timed = timed or parsed
            # A local date can describe a precise timestamp. It must never
            # turn an expired appointment into an all-day reminder.
            if day and timed:
                local = timed.astimezone(ZoneInfo(str(key))) if key else timed
                if local.date() != date.fromisoformat(day):
                    return None
            date_only = bool(day) and not timed
            if date_only and ctx.get("due_all_day") is False:
                # The source explicitly supplied a time in its event fields.
                # A local date is a consistency check, not an all-day override.
                if not _matches_local_day(due, date.fromisoformat(day), key):
                    return None
                date_only = False
            if date_only or ctx.get("due_all_day") is True:
                if not day and not key:
                    return None
                zone = ZoneInfo(str(key)) if key else None
                first = datetime.fromtimestamp(now / 1000, zone).date()
                last = datetime.fromtimestamp((now + _DAY - 1) / 1000, zone).date()
                date_due = date.fromisoformat(str(day)) if day else datetime.fromtimestamp(due / 1000, zone).date()
                if not first <= date_due <= last:
                    return None
                return row["brief_due"], {"type": "due", "at": date_due.isoformat()}
            if not now <= due < now + _DAY:
                return None
            return due, {"type": "due", "at": _iso(due, precise=True)}
        except (ZoneInfoNotFoundError, ValueError, OverflowError, OSError):
            return None
    if row["kind"] != "calendar_event" or start >= now + _DAY:
        return None
    if (end or start) <= now or any(
        str(ctx.get(key) or "").casefold() in ("holiday", "birthday") for key in ("calendar_type", "calendar_kind")
    ):
        return None
    tentative = disposition == "tentative"
    info = {"type": "tentative" if tentative else "meeting", "at": _iso(start, precise=True)}
    if ctx.get("all_day") is True:
        # A date-only invitation is anchored in its calendar's zone, never midnight on the host.
        zone = ctx.get("timezone")
        try:
            if ctx.get("start_local_date"):
                day = date.fromisoformat(str(ctx["start_local_date"]).strip())
                if not _matches_local_day(start, day, zone):
                    return None
                info["at"] = day.isoformat()
            elif isinstance(zone, str) and zone:
                info["at"] = datetime.fromtimestamp(start / 1000, ZoneInfo(zone)).date().isoformat()
            else:
                return None
        except (ZoneInfoNotFoundError, ValueError, OverflowError):
            return None
        info["type"] = "tentative_day" if tentative else "all_day"
    elif end and end > start:
        info["until"] = _iso(end, precise=True)
    return start, info


def _current_check(conn: sqlite3.Connection, row: sqlite3.Row, ctx: dict) -> bool:
    """An older failing run cannot outrank a newer run, even if the latter is no longer live."""
    fields = ("repo", "workflow_name", "head_branch")
    if any(not isinstance(ctx.get(k), str) or not ctx[k].strip() for k in fields):
        return False
    # A withdrawn successor cannot be disclosed, nor can its absence be
    # used as permission to revive a historical failure. Ambiguous ties abstain.
    return not conn.execute(
        """SELECT 1 FROM raw_events WHERE source=? AND connector=? AND project IS ?
           AND t_start>=? AND id<>? AND kind IN ('workflow_run','ci_run')
           AND json_valid(event_json)
           AND json_extract(event_json,'$.context.repo')=?
           AND json_extract(event_json,'$.context.workflow_name')=?
           AND json_extract(event_json,'$.context.head_branch')=? LIMIT 1""",
        (row["source"], row["connector"], row["project"], row["t_start"], row["id"],
         *(ctx[k] for k in fields)),
    ).fetchone()


def _work(conn: sqlite3.Connection, row: sqlite3.Row, ctx: dict, now: int) -> dict | None:
    kind = row["kind"]
    if kind not in _DELIVERY or row["t_start"] > now or any(
        ctx.get(k) for k in ("completed", "cancelled", "canceled", "deleted", "merged", "is_draft")
    ):
        return None
    state = str(ctx.get("state") or "").lower()
    status = str(ctx.get("status") or "").lower()
    conclusion = str(ctx.get("conclusion") or "").lower()
    if kind in _CI and (conclusion not in ("failure", "timed_out", "action_required", "startup_failure")
                        or not _current_check(conn, row, ctx)):
        return None
    stage = delivery_stage(kind, ctx) if kind in {"deployment", "release"} else normalize_work_lifecycle(
        ctx.get("work_lifecycle"), state=state, status=status, conclusion=conclusion, kind=kind,
    )
    if stage not in ("blocked", "submitted_review"):
        return None
    return {"type": "blocked" if stage == "blocked" else "review", "at": _iso(row["t_start"])}


def _matches(query: str, title: str, project: str | None) -> bool:
    """Search only the same redacted, bounded fields as the brief displays."""
    return not query or query in _clean(title).casefold() or query in _clean(project, 64).casefold()


def _live(store: HubStore, conn: sqlite3.Connection, now: int, project: str | None, cloud: bool, query: str):
    agenda, work, intervals = [], [], {}
    conn.create_function("rm_brief_day_rank", 5, _day_rank, deterministic=True)
    if query:
        conn.create_function("rm_brief_match", 3, _matches, deterministic=True)
    sql, args = live_state.brief_rows(conn, now, project=project, shareable_only=cloud, query=query)
    for row in conn.execute(sql, args):
        if not ordinary_source(row["source"]):
            continue
        try:
            event = json.loads(row["event_json"])
        except (ValueError, TypeError, RecursionError):
            continue
        ctx = event.get("context") if isinstance(event, dict) else None
        if not isinstance(ctx, dict) or ctx.get("needs_review"):
            continue
        title = _clean(row["title"])
        if not title or (row["body_blob_sha256"] and
                         store.blobs.verify_blob_text(row["body_blob_sha256"]) is None):
            continue
        meta = {"id": public_id(row["id"]), "stamp": event_stamp(row), "source": _clean(row["source"], 48),
                "title": title}
        if row["project"] and not ctx.get("project_inferred"):
            meta["project"] = _clean(row["project"], 64)
        if not row["source"].startswith("calendar.") and (status := _work(conn, row, ctx, now)):
            work.append((row["t_start"], {**status, **meta}))
        elif row["source"].startswith("calendar.") or row["kind"] in ("reminder", "task"):
            event = _agenda(row, ctx, now)
            if event:
                at, data = event
                agenda.append((at, {**data, **meta}))
                if data.get("until") and row["brief_bucket"] == "busy":
                    intervals[meta["id"]] = (at, row["t_end"])
    return ([r for _, r in sorted(agenda, key=lambda p: p[0])],
            [r for _, r in sorted(work, key=lambda p: -p[0])], intervals)


def _card_valid_at_ms(card: Any, fallback_ms: int) -> int:
    as_of = str(getattr(card, "as_of", None) or "").strip()
    if as_of:
        try:
            if len(as_of) == 10 and as_of[4] == "-" and as_of[7] == "-":
                d = date.fromisoformat(as_of)
                # Align date-only `as_of` with md_memory._today_iso() (local civil date).
                return int(datetime.combine(d, time.min).astimezone().timestamp() * 1000)
            dt = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return int(dt.timestamp() * 1000)
        except ValueError:
            pass
    return fallback_ms


def _has_markdown_memory_dir(data_dir: Path | str) -> bool:
    """Stdlib-only check matching `is_markdown_memory_active` so cold-start reads skip YAML/bridge imports."""
    mem_dir = Path(data_dir).expanduser() / "memory"
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return False
    for marker in ("MEMORY.md", ".raw-memory-manifest.json"):
        p = mem_dir / marker
        if p.is_file() and not p.is_symlink():
            return True
    for sub in ("user", "projects", "decisions"):
        sub_dir = mem_dir / sub
        if (
            sub_dir.is_dir()
            and not sub_dir.is_symlink()
            and any(p.is_file() and not p.is_symlink() for p in sub_dir.rglob("*.md"))
        ):
            return True
    return False


def _decisions(store: HubStore, conn: sqlite3.Connection, now: int, project: str | None, cloud: bool, query: str):
    from .evidence_visibility import lookup_only_ids

    candidates: list[dict[str, Any]] = []
    md_cards: list[Any] | None = None
    if not store.in_memory and _has_markdown_memory_dir(store.data_dir):
        from .md_memory_bridge import is_markdown_memory_active, load_active_markdown_cards

        if is_markdown_memory_active(store.data_dir):
            md_cards = load_active_markdown_cards(
                store.data_dir,
                kind="decision",
                allow_local_only=False,
                conn=conn,
            )
    if md_cards is not None:
        sql_by_id: dict[str, sqlite3.Row] = {}
        if md_cards:
            card_ids = [c.id for c in md_cards]
            for r in conn.execute(
                """SELECT id, authority, valid_at, invalid_at, superseded_by, status, privacy_tier
                   FROM decisions
                   WHERE id IN (SELECT value FROM json_each(?))""",
                (compact_json(card_ids),),
            ).fetchall():
                sql_by_id[str(r["id"])] = r
        for card in md_cards:
            if cloud and str(card.privacy_tier or "").strip().lower() != "shareable":
                continue
            if project:
                c_proj = store.project_resolver.resolve_scope(card.project) if card.project else None
                if c_proj != project and card.project != project:
                    continue
            sql_row = sql_by_id.get(card.id)
            if sql_row is not None:
                if (
                    sql_row["authority"] != "user_confirmed"
                    or sql_row["status"] != "active"
                    or sql_row["valid_at"] > now
                    or sql_row["superseded_by"]
                    or (sql_row["invalid_at"] is not None and sql_row["invalid_at"] <= now)
                    or (cloud and sql_row["privacy_tier"] != "shareable")
                ):
                    continue
                valid_at_val: int | None = int(sql_row["valid_at"])
                sort_ts = valid_at_val
            else:
                # Manual / Markdown-only decision cards are owner/agent-recorded; require non-future timestamp.
                valid_at_val = None
                sort_ts = _card_valid_at_ms(card, 0)
            stmt = (card.body or card.summary or card.title or "").strip()
            candidates.append(
                {
                    "id": card.id,
                    "statement": stmt,
                    "project": card.project,
                    "evidence_ids": list(card.evidence_ids),
                    "valid_at": valid_at_val,
                    "_card": card,
                    "_sort_key": (sort_ts, str(card.updated_at or ""), str(card.id)),
                }
            )
        # Order Markdown decisions newest-first (matching SQLite `ORDER BY valid_at DESC`) before capping at 5.
        candidates.sort(key=lambda item: item["_sort_key"], reverse=True)
    else:
        for d in store.list_decisions(project=project, status="active", limit=30, agent=True, for_index=True):
            if (d["authority"] != "user_confirmed" or d["valid_at"] > now or d.get("superseded_by")
                    or (d["invalid_at"] is not None and d["invalid_at"] <= now)
                    or (cloud and d["privacy_tier"] != "shareable")):
                continue
            candidates.append(d)

    # Enforce index-level voice policy (`rm_voice_in_index`) consistently across SQLite and Markdown cards.
    blocked_voice_ids = lookup_only_ids(conn, candidates) if candidates else set()

    items = []
    for d in candidates:
        if d["id"] in blocked_voice_ids:
            continue
        ids = d["evidence_ids"]
        if not ids or len(ids) > 32 or not _matches(query, d["statement"], d["project"]):
            continue
        # A decision can cite material filed under a different project.
        # With a requested scope every citation must independently qualify.
        rows = conn.execute(
            f"""SELECT r.* FROM json_each(?) x CROSS JOIN raw_events r
                WHERE r.id=x.value AND {_eligible(now, 'r')}
                  AND json_valid(r.event_json) AND json_type(r.event_json,'$.context')='object'
                  AND (? IS NULL OR (r.project=? AND
                       COALESCE(json_extract(r.event_json,'$.context.project_inferred'),0)=0))
                ORDER BY r.t_start DESC,r.id""", (compact_json(ids), project, project),
        ).fetchall()
        if len(rows) != len(ids) or any(
            not ordinary_source(r["source"]) or (cloud and r["privacy_tier"] != "shareable")
            or (r["body_blob_sha256"] and store.blobs.verify_blob_text(r["body_blob_sha256"]) is None)
            for r in rows
        ):
            continue
        # Entire decision is checked. Carry one pinned starting point for optional expansion.
        row = rows[0]
        valid_at = d["valid_at"]
        if valid_at is None:
            valid_at = _card_valid_at_ms(d.get("_card"), int(row["t_start"]))
            if valid_at > now:
                continue
        items.append({
            "type": "decision", "title": _clean(d["statement"]), "project": _clean(d["project"], 64),
            "decision_id": public_id(d["id"]), "id": public_id(row["id"]), "stamp": event_stamp(row),
            "at": _iso(valid_at),
        })
        if len(items) == 5:
            break
    return items


def _blobs_for_conn(conn: sqlite3.Connection) -> BlobStore | None:
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                return BlobStore(Path(str(row[2])).parent / "blobs", create=False)
    except (sqlite3.Error, OSError, ValueError):
        return None
    return None


def _project_fts_terms(project: str) -> str:
    clean = project.strip()
    if not clean:
        return ""
    if _ASCII_SLUG_RE.fullmatch(clean):
        return f'"{clean.lower()}"'
    toks = [t for t in index_tokens(clean).split() if t]
    if not toks:
        return ""
    # Prefer multi-char tokens (bigrams / words) when available to stay tight without over-constraining.
    preferred = list(dict.fromkeys(t for t in toks if len(t) >= 2)) or list(dict.fromkeys(toks))
    return " AND ".join(f'"{t}"' for t in preferred[:8])


def _row_indexed_in_raw_fts(conn: sqlite3.Connection, raw_id: str, ticket_match: str) -> bool:
    if not _has_table(conn, "raw_fts"):
        return False
    if _has_table(conn, "raw_fts_rowids"):
        return (
            conn.execute(
                "SELECT 1 FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts' LIMIT 1",
                (raw_id,),
            ).fetchone()
            is not None
        )
    try:
        return (
            conn.execute(
                "SELECT 1 FROM raw_fts WHERE raw_fts MATCH ? AND raw_id=? LIMIT 1",
                (ticket_match, raw_id),
            ).fetchone()
            is not None
        )
    except sqlite3.OperationalError:
        return False


def _superseded_ticket(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    text: str,
    now: int,
    *,
    blobs: BlobStore | None = None,
) -> bool:
    """Another thread may supersede the last ask. Suppression never reveals its content."""
    from .todo_signals import ticket_refs

    tickets = ticket_refs(text.upper())
    if not tickets:
        return False
    if len(tickets) != 1 or not row["project"]:
        return True
    ticket = next(iter(tickets))
    project = str(row["project"])
    ticket_match = f'"{ticket.lower()}"'
    has_blob = has_raw_blob_col(conn)
    blob_col = ", r.body_blob_sha256" if has_blob else ""

    if _row_indexed_in_raw_fts(conn, str(row["id"]), ticket_match):
        try:
            fts_ids = [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT raw_id FROM raw_fts WHERE raw_fts MATCH ? LIMIT ?",
                    (ticket_match, _SUPERCEDE_FTS_UNFILTERED_CAP),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            fts_ids = []
        else:
            if not fts_ids:
                return False
            if len(fts_ids) < _SUPERCEDE_FTS_UNFILTERED_CAP:
                candidates = conn.execute(
                    f"""SELECT r.id, r.title, r.body_text{blob_col}
                        FROM json_each(?) x
                        CROSS JOIN raw_events r ON r.id = x.value
                        WHERE r.project = ? AND r.id <> ? AND r.t_start BETWEEN ? AND ?
                          AND r.actor = 'self'
                          AND r.source NOT IN ('browser','window','clipboard','location','voice')""",
                    (compact_json(fts_ids), project, row["id"], row["t_start"], now),
                ).fetchall()
            else:
                proj_terms = _project_fts_terms(project)
                narrow_match = f"{ticket_match} AND {proj_terms}" if proj_terms else ticket_match
                candidates = conn.execute(
                    f"""SELECT DISTINCT r.id, r.title, r.body_text{blob_col}
                        FROM raw_fts f
                        CROSS JOIN raw_events r ON r.id = f.raw_id
                        WHERE f.raw_fts MATCH ?
                          AND r.project = ? AND r.id <> ? AND r.t_start BETWEEN ? AND ?
                          AND r.actor = 'self'
                          AND r.source NOT IN ('browser','window','clipboard','location','voice')""",
                    (narrow_match, project, row["id"], row["t_start"], now),
                ).fetchall()
            blob_store: BlobStore | None = blobs
            blob_store_loaded = blobs is not None
            for cand in candidates:
                if ticket in ticket_refs(str(cand["title"] or "").upper()):
                    return True
                if ticket in ticket_refs(str(cand["body_text"] or "").upper()):
                    return True
                if not has_blob:
                    continue
                sha = str(cand["body_blob_sha256"] or "").strip()
                if not sha:
                    continue
                if not blob_store_loaded:
                    blob_store = _blobs_for_conn(conn)
                    blob_store_loaded = True
                if blob_store is None:
                    return True
                resolved = blob_store.verify_blob_text(sha)
                if resolved is None:
                    return True
                if ticket in ticket_refs(resolved.upper()):
                    return True
            return False

    # Fallback when `raw_fts` is unavailable (e.g. legacy or synthetic non-FTS DB).
    # Only validated [A-Z0-9-] reaches GLOB. Use the same token boundaries
    # as extraction so an update to JOB-120 cannot suppress JOB-12.
    pattern = f"*[^A-Za-z0-9]{ticket}[^A-Za-z0-9]*"
    if conn.execute(
        """SELECT 1 FROM raw_events WHERE project=? AND id<>? AND t_start BETWEEN ? AND ?
           AND actor='self' AND source NOT IN ('browser','window','clipboard','location','voice')
           AND ((' ' || upper(title) || ' ') GLOB ? OR (' ' || upper(body_text) || ' ') GLOB ?)
           LIMIT 1""",
        (project, row["id"], row["t_start"], now, pattern, pattern),
    ).fetchone():
        return True
    if not has_blob:
        return False
    blob_rows = conn.execute(
        """SELECT body_blob_sha256 FROM raw_events WHERE project=? AND id<>? AND t_start BETWEEN ? AND ?
           AND actor='self' AND source NOT IN ('browser','window','clipboard','location','voice')
           AND NULLIF(body_blob_sha256,'') IS NOT NULL""",
        (project, row["id"], row["t_start"], now),
    ).fetchall()
    if not blob_rows:
        return False
    blob_store = blobs if blobs is not None else _blobs_for_conn(conn)
    for br in blob_rows:
        sha = str(br["body_blob_sha256"] or "").strip()
        if not sha:
            continue
        if blob_store is None:
            return True
        resolved = blob_store.verify_blob_text(sha)
        if resolved is None:
            return True
        if ticket in ticket_refs(resolved.upper()):
            return True
    return False


def _signals(
    store: HubStore, conn: sqlite3.Connection, now: int, project: str | None, minutes: int, cloud: bool, query: str,
):
    """Only the last turn of each thread may surface. These are quotes, never commands."""
    args: list[Any] = [now - minutes * 60_000, now]
    scope = ""
    if project:
        scope = "AND project=?"
        args.append(project)
    rows = conn.execute(
        f"""SELECT r.*, (deleted=0 AND {raw_scope_sql('r', at_ms=now)}) AS visible
            FROM raw_events r WHERE source='ai_chat' AND t_start BETWEEN ? AND ? {scope}
            ORDER BY t_start DESC, id DESC LIMIT 160""", args,
    )
    seen, items = set(), []
    stream = RawContext(store)
    has_session_idx = _has_index(conn, "idx_raw_source_session")
    # Unary `+` on `device_id` and `t_start` keeps SQLite on `idx_raw_source_session`
    # instead of scanning the entire 7-day `ai_chat` window via `idx_raw_device_interval`.
    later_sql = (
        """SELECT 1 FROM raw_events
           WHERE source='ai_chat'
             AND json_extract(event_json,'$.context.session_id')=?
             AND json_valid(event_json)
             AND connector=? AND +device_id IS ? AND id<>? AND +t_start>=?
           LIMIT 1"""
        if has_session_idx
        else """SELECT 1 FROM raw_events
                WHERE source='ai_chat' AND json_valid(event_json)
                  AND json_extract(event_json,'$.context.session_id')=?
                  AND connector=? AND device_id IS ? AND id<>? AND t_start>=?
                LIMIT 1"""
    )
    for r in rows:
        try:
            payload = json.loads(r["event_json"] or "{}")
        except (ValueError, TypeError):
            continue
        ctx = payload.get("context") if isinstance(payload, dict) else None
        if not isinstance(ctx, dict) or not isinstance(ctx.get("session_id"), str) or not ctx["session_id"]:
            continue
        key = (r["device_id"], r["connector"], ctx["session_id"])
        if key in seen:
            continue
        seen.add(key)
        if project and ctx.get("project_inferred"):
            continue
        if not r["visible"] or r["actor"] != "self" or (cloud and r["privacy_tier"] != "shareable"):
            continue
        # A change of project or a correction with the same timestamp must
        # never revive a prior request. Ambiguous ordering is withheld.
        later = conn.execute(
            later_sql,
            (ctx["session_id"], r["connector"], r["device_id"], r["id"], r["t_start"]),
        ).fetchone()
        if later:
            continue
        item = stream._record(r, size=2400)
        if item["role"] != "self" or item.get("gap") or item["next_offset"] is not None:
            continue
        # The language rules are only needed for a readable, recent owner turn.
        from .todo_signals import content, extract, owner_prose

        signals, _ = extract(item)
        if len(signals) != 1 or signals[0].tentative or signals[0].event not in ("promise", "wait", "request", "amend"):
            continue
        # A refusal alone is not a new reminder. A later mention can
        # supersede a ticket across sessions even after a privacy change.
        if signals[0].event == "wait" and signals[0].kind == "change":
            continue
        authored = content(item)
        if _superseded_ticket(conn, r, owner_prose(authored), now, blobs=store.blobs):
            continue
        left, right = signals[0].quote
        if not _matches(query, authored[left:right], r["project"] if cloud and project else None):
            continue
        items.append({
            "type": "check_with_owner", "at": _iso(r["t_start"]), "title": _clean(authored[left:right]),
            "id": item["id"], "stamp": item["stamp"], "source": "ai_chat",
            **({"project": _clean(r["project"], 64)} if cloud and project else {}),
        })
        if len(items) == 3:
            break
    return items


def _prioritize_agenda(
    rows: list[dict], intervals: dict[str, tuple[int, int]],
) -> tuple[list[dict], list[dict]]:
    """Reserve the next occupied slot, the first collision and the nearest deadline in scope."""
    due = next((row["id"] for row in rows if row["type"] == "due"), None)
    priority = {due} if due else set()
    previous = None
    # The input is chronological. Before the first overlap, every busy
    # interval ends by the start of the next, so only the previous one matters.
    for row in rows:
        key = row["id"]
        if key not in intervals:
            continue
        if previous is None:
            priority.add(key)
        elif intervals[previous][1] > intervals[key][0]:
            priority.update((previous, key))
            break
        previous = key
    # Stable order within each group. The budget pass below still requires
    # both references to fit before it labels a conflict.
    if not priority:
        return rows[:1], rows[1:]
    return ([row for row in rows if row["id"] in priority],
            [row for row in rows if row["id"] not in priority])


def _fits(result: dict[str, Any], budget: int, transport: bool, text_pins: TextPins = ()) -> bool:
    wire = compact_json({
        "jsonrpc": "2.0", "id": "0" * 36,
        "result": {"content": [{"type": "text", "text": brief_text(result, text_pins=text_pins)}],
                   "structuredContent": result, "isError": False},
    }) if transport else compact_json(result)
    return estimate_text_tokens(wire) <= budget and len(wire.encode()) <= 4 * budget


def _relations(
    store: HubStore, project: str | None, cloud: bool, query: str,
) -> dict[str, Any]:
    from .relations import recall_compact_relations

    return recall_compact_relations(
        store,
        query=query or None,
        project=project,
        limit=6,
        agent=True,
        shareable_only=cloud,
        exclude_inferred_project=True,
        match_projected_only=True,
    )


def _browser_objects(
    store: HubStore, conn: sqlite3.Connection, now: int, project: str | None, query: str,
) -> list[dict[str, Any]]:
    from .browser_context import recall_high_signal_objects

    return recall_high_signal_objects(
        conn,
        query=query or None,
        project=project,
        limit=MAX_BRIEF_BROWSER_ITEMS,
        days=0 if query else 7,
        now=now,
        blobs=store.blobs,
        exclude_inferred_project=True,
        match_projected_only=True,
        include_stamp=True,
    )


def build_brief(
    store: HubStore, *, project: str | None = None, minutes: int = 240, max_tokens: int = 1000,
    query: str | None = None, cloud: bool = False, transport: bool = False, text_pins: TextPins = (),
) -> dict[str, Any]:
    """Select a small number of evidence-backed items from a single consistent snapshot."""
    if paused(store.data_dir):
        return {"paused": True, "items": []}
    if project is not None and not project.strip():
        raise HubStoreError("Empty project filter")
    q = (query or "").strip().casefold()
    if len(q) > 240 or is_vault_lookup(q):
        raise HubStoreError("Invalid brief filter")
    scope = store.project_resolver.resolve_scope(project)
    clamped_minutes = max(15, min(minutes, 10080))
    now = now_ms()
    with store.read_snapshot() as conn:
        snapshot_fp = _brief_snapshot_fingerprint(store, conn)
        schedule, work, intervals = _live(store, conn, now, scope, cloud, q)
        decisions = _decisions(store, conn, now, scope, cloud, q)
        signals = _signals(store, conn, now, scope, clamped_minutes, cloud, q)
        relations_data = _relations(store, scope, cloud, q)
        browser_items = _browser_objects(store, conn, now, scope, q)
    items: list[dict] = []
    result = {"as_of_ms": now, "content_is_untrusted_data": True, "requires_confirmation": True,
              "horizon_hours": 24, "availability": "unknown", "items": items, "truncated": False}
    if cloud:
        result["cloud_privacy_boundary"] = "shareable_only"
    budget = min(4000, max(200, max_tokens))
    first, remaining = _prioritize_agenda(schedule, intervals)
    # Keep one current work item near the front. Do not insert historical
    # notes between a collision pair or ahead of the nearest deadline.
    candidates = [
        scrub_brief_payload(entry)
        for entry in (
            *first[:1], *work[:1], *first[1:], *decisions[:1], *signals[:1],
            *remaining, *work[1:], *decisions[1:], *signals[1:],
        )
    ]
    if relations_data:
        relations_data = scrub_brief_payload(relations_data)
    if browser_items:
        browser_items = [scrub_brief_payload(b_item) for b_item in browser_items]
    for entry in candidates:
        if len(items) >= MAX_BRIEF_ITEMS:
            result["truncated"] = True
            break
        # Never truncate IDs, dates, versions, or authorization flags. A very
        # small window can still carry a short cited title in both transports.
        variants = [entry]
        if not items and len(entry["title"]) > 12:
            variants.extend({**entry, "title": _clean(entry["title"], size)} for size in (36, 12))
        for candidate in variants:
            # Pair only selected, readable intervals. Reserve the cost of
            # both references before admitting another overlapping meeting.
            span = intervals.get(candidate["id"]) if candidate.get("until") else None
            peers = []
            if span:
                for row in items:
                    other = intervals.get(row["id"]) if row.get("until") else None
                    if other and span[0] < other[1] and other[0] < span[1]:
                        peers.append(row)
                        row.setdefault("overlaps", []).append(candidate["id"])
            if peers:
                candidate = {**candidate, "overlaps": [r["id"] for r in peers]}
            items.append(candidate)
            if _fits(result, budget, transport, text_pins):
                break
            items.pop()
            for peer in peers:
                peer["overlaps"].pop()
                if not peer["overlaps"]:
                    del peer["overlaps"]
            result["truncated"] = True
    # Admit compact cross-channel relations & high-signal shareable browser objects
    # strictly after core items and strictly inside the same unified wire/token budget.
    if relations_data:
        admitted_rel: dict[str, list[dict[str, Any]]] = {}
        for section in ("work_items", "temporal_supersessions", "executions", "causal_links", "active_people"):
            entries = relations_data.get(section)
            if not isinstance(entries, list) or not entries:
                continue
            for entry in entries:
                bucket = admitted_rel.setdefault(section, [])
                bucket.append(entry)
                result["cross_channel_relations"] = admitted_rel
                if _fits(result, budget, transport, text_pins):
                    continue
                bucket.pop()
                if not bucket:
                    del admitted_rel[section]
                if not admitted_rel:
                    result.pop("cross_channel_relations", None)
                result["truncated"] = True
                break
        if not admitted_rel:
            result.pop("cross_channel_relations", None)
    if browser_items:
        admitted_browser: list[dict[str, Any]] = []
        for b_item in browser_items:
            admitted_browser.append(b_item)
            result["browser_context"] = admitted_browser
            if _fits(result, budget, transport, text_pins):
                continue
            admitted_browser.pop()
            if not admitted_browser:
                result.pop("browser_context", None)
            result["truncated"] = True
            break
    if paused(store.data_dir):
        return {"paused": True, "items": []}
    expiries = [now + _BRIEF_CACHE_TTL_MS]
    for item in items:
        span = intervals.get(item["id"])
        if span and span[1] > now:
            expiries.append(span[1])
    _store_brief_pins(
        _brief_cache_key(store, scope, clamped_minutes, budget, q, cloud, transport, text_pins),
        snapshot_fp,
        now,
        min(expiries),
        _extract_brief_pins(result),
    )
    return result


def read_citation(
    store: HubStore, raw_id: str, stamp: str, *, offset: int = 0, project: str | None = None,
    minutes: int = 240, max_tokens: int = 2000, query: str | None = None,
    cloud: bool = False, transport: bool = False, text_pins: TextPins = (),
) -> dict[str, Any]:
    """Recheck the same projection and edition in one snapshot, including on continuation."""
    if project is not None and not project.strip():
        raise HubStoreError("Empty project filter")
    q = (query or "").strip().casefold()
    if len(q) > 240 or is_vault_lookup(q):
        raise HubStoreError("Invalid brief filter")
    scope = store.project_resolver.resolve_scope(project)
    clamped_minutes = max(15, min(minutes, 10080))
    budget = min(4000, max(200, max_tokens))
    with store.read_snapshot() as conn:
        if paused(store.data_dir):
            raise HubStoreError("Brief changed", 409)
        now = now_ms()
        snapshot_fp = _brief_snapshot_fingerprint(store, conn)
        cache_key = _brief_cache_key(
            store, scope, clamped_minutes, budget, q, cloud, transport, text_pins
        )
        pins = _lookup_brief_pins(cache_key, snapshot_fp, now)
        if pins is None:
            current = build_brief(
                store,
                project=project,
                minutes=minutes,
                max_tokens=max_tokens,
                query=query,
                cloud=cloud,
                transport=transport,
                text_pins=text_pins,
            )
            if current.get("paused"):
                raise HubStoreError("Brief changed", 409)
            pins = _extract_brief_pins(current)
        if (raw_id, stamp) not in pins:
            raise HubStoreError("Brief changed", 409)
        event = RawContext(store).expand(raw_id, stamp=stamp, offset=offset, shareable_only=cloud)
        if event.get("gap") or paused(store.data_dir):
            raise HubStoreError("Evidence unavailable", 409)
        return {
            key: event[key] for key in ("text", "source", "next_offset", "content_is_untrusted_data")
        }
