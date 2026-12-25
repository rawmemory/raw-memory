"""Small, cited, read-only projections. No model, new memory, or dispatch."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import live_state
from .agent_catalog import is_vault_lookup
from .agent_pause import paused as paused
from .context_stream import RawContext, _eligible, event_stamp, public_id
from .evidence_visibility import ordinary_source, raw_scope_sql
from .markdown_sync import estimate_text_tokens
from .models import now_ms
from .privacy import redact_sensitive_text
from .store import HubStore, HubStoreError
from .work_lifecycle import delivery_stage, normalize_work_lifecycle

MAX_BRIEF_ITEMS = 12
TextPins = tuple[tuple[str, str], ...]
_DAY = 86_400_000
_CI = ("workflow_run", "ci_run")
_DELIVERY = ("issue", "pull_request", "pr", "work_item", "deployment", "release", "milestone", "task", *_CI)
_DECLINED = {"declined", "decline", "cancelled", "canceled", "removed", "deleted", "completed", "done"}


def compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def brief_text(result: dict[str, Any], *, text_pins: TextPins = ()) -> str:
    """Only the session-bound brief can resolve short text pins to structured citations."""
    if result.get("paused"):
        return "Context paused."
    if result.get("truncated") and not result["items"]:
        return "Evidence exceeds this budget. Availability unknown. Increase max_tokens."
    rows = ["Evidence only. Availability unknown. Confirm actions."]
    for index, item in enumerate(result["items"]):
        flag = " [overlapping times]" if item.get("overlaps") else ""
        end = f" to {item['until']}" if item.get("until") else ""
        project = f" project={compact_json(item['project'])}" if item.get("project") else ""
        prefix, title = "", item["title"]
        if text_pins:
            ref, version = text_pins[index]
            prefix, title = f"id={ref} stamp={version} ", compact_json(title)
        rows.append(f"{prefix}{item['type']} {item['at']}{end}{flag}{project} {title}")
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
    if any(str(ctx.get(k) or "").strip().lower() in _DECLINED
           for k in ("state", "status", "rsvp_status", "self_rsvp_status")):
        return None
    if ctx.get("completed") or ctx.get("cancelled") or ctx.get("deleted") or ctx.get("start_inferred"):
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
    tentative = any(
        str(ctx.get(k) or "").strip().lower() in (
            "tentative", "unconfirmed", "needsaction", "needs-action", "needs_action", "pending",
        )
        for k in ("state", "status", "rsvp_status", "self_rsvp_status")
    )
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


def _decisions(store: HubStore, conn: sqlite3.Connection, now: int, project: str | None, cloud: bool, query: str):
    items = []
    for d in store.list_decisions(project=project, status="active", limit=30, agent=True, for_index=True):
        if (d["authority"] != "user_confirmed" or d["valid_at"] > now or d.get("superseded_by")
                or (d["invalid_at"] is not None and d["invalid_at"] <= now)
                or (cloud and d["privacy_tier"] != "shareable")):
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
        items.append({
            "type": "decision", "title": _clean(d["statement"]), "project": _clean(d["project"], 64),
            "decision_id": public_id(d["id"]), "id": public_id(row["id"]), "stamp": event_stamp(row),
            "at": _iso(d["valid_at"]),
        })
        if len(items) == 5:
            break
    return items


def _superseded_ticket(conn: sqlite3.Connection, row: sqlite3.Row, text: str, now: int) -> bool:
    """Another thread may supersede the last ask. Suppression never reveals its content."""
    from .todo_signals import ticket_refs

    tickets = ticket_refs(text.upper())
    if not tickets:
        return False
    if len(tickets) != 1 or not row["project"]:
        return True
    # Only validated [A-Z0-9-] reaches GLOB. Use the same token boundaries
    # as extraction so an update to JOB-120 cannot suppress JOB-12.
    pattern = f"*[^A-Za-z0-9]{next(iter(tickets))}[^A-Za-z0-9]*"
    return bool(conn.execute(
        """SELECT 1 FROM raw_events WHERE project=? AND id<>? AND t_start BETWEEN ? AND ?
           AND actor='self' AND source NOT IN ('browser','window','clipboard','location','voice')
           AND ((' ' || upper(title) || ' ') GLOB ? OR (' ' || upper(body_text) || ' ') GLOB ?
                OR NULLIF(body_blob_sha256,'') IS NOT NULL)
           LIMIT 1""",
        (row["project"], row["id"], row["t_start"], now, pattern, pattern),
    ).fetchone())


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
            """SELECT 1 FROM raw_events
               WHERE source='ai_chat' AND json_valid(event_json)
                 AND json_extract(event_json,'$.context.session_id')=?
                 AND connector=? AND device_id IS ? AND id<>? AND t_start>=? LIMIT 1""",
            (ctx["session_id"], r["connector"], r["device_id"], r["id"], r["t_start"]),
        ).fetchone()
        if later:
            continue
        item = stream._record(r, size=2400)
        if item["role"] != "self" or item.get("gap") or item["next_offset"] is not None:
            continue
        # The language rules are only needed for a readable, recent owner turn.
        from .todo_signals import content, extract

        signals, _ = extract(item)
        if len(signals) != 1 or signals[0].tentative or signals[0].event not in ("promise", "wait", "request", "amend"):
            continue
        # A refusal alone is not a new reminder. A later mention can
        # supersede a ticket across sessions even after a privacy change.
        if signals[0].event == "wait" and signals[0].kind == "change":
            continue
        authored = content(item)
        if _superseded_ticket(conn, r, authored, now):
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
    now = now_ms()
    with store.read_snapshot() as conn:
        schedule, work, intervals = _live(store, conn, now, scope, cloud, q)
        decisions = _decisions(store, conn, now, scope, cloud, q)
        signals = _signals(store, conn, now, scope, max(15, min(minutes, 10080)), cloud, q)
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
        *first[:1], *work[:1], *first[1:], *decisions[:1], *signals[:1],
        *remaining, *work[1:], *decisions[1:], *signals[1:],
    ]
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
    if paused(store.data_dir):
        return {"paused": True, "items": []}
    return result


def read_citation(
    store: HubStore, raw_id: str, stamp: str, *, offset: int = 0, project: str | None = None,
    max_tokens: int = 2000, transport: bool = False, text_pins: TextPins = (),
) -> dict[str, Any]:
    """Recheck the same projection and edition in one snapshot, including on continuation."""
    with store.read_snapshot():
        current = build_brief(
            store, project=project, max_tokens=max_tokens, transport=transport, text_pins=text_pins,
        )
        if current.get("paused") or not any(
            item["id"] == raw_id and item["stamp"] == stamp for item in current["items"]
        ):
            raise HubStoreError("Brief changed", 409)
        event = RawContext(store).expand(raw_id, stamp=stamp, offset=offset)
        if event.get("gap") or paused(store.data_dir):
            raise HubStoreError("Evidence unavailable", 409)
        return {
            key: event[key] for key in ("text", "source", "next_offset", "content_is_untrusted_data")
        }
