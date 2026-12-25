"""Small local review queue derived from a completed inventory and live evidence."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from .context_brief import _superseded_ticket, paused
from .context_exchange import exchanges
from .context_stream import RawContext, internal_id, tool_activity
from .models import now_ms
from .session_host import Unavailable
from .store import HubStoreError
from .todo_board import TodoBoard
from .todo_model import Board, Signal, Task
from .todo_projection import project_task
from .todo_routing import inventory_watermark
from .todo_signals import content, extract, with_response

_WINDOW = 72 * 3_600_000
_ORDER = {"decision": 0, "blocked": 1, "reported_delivery": 2}
_MAX_PINS = 320
_MAX_BATCHES = 10


def _candidates(board: Board, after: int, now: int, *, unclassified: bool = False) -> list[tuple[Task, Signal]]:
    pairs = []
    for task in board.tasks.values():
        if (
            not task.signals or task.manual or task.attempts or task.withheld or task.merged_into
            or task.unresolved or task.reviewed_slots or task.edited.model_dump(exclude_none=True)
            or any(s.mode != "rule" for s in task.signals)
        ):
            continue
        last = max(task.signals, key=lambda s: (s.at, s.ref, s.quote[0], s.mode))
        include = last.outcome == "response" if unclassified else last.outcome in _ORDER
        if include and len(last.related) == 1 and after <= last.at <= now:
            pairs.append((task, last))
    # One request can mention several deliverables. Task ids are regenerated
    # for temporary scans. Pick the same span in source order on every read.
    return sorted(pairs, key=lambda pair: (
        _ORDER.get(pair[1].outcome, 3), -pair[1].at, pair[1].ref, pair[1].quote[0], pair[1].slot,
    ))


def _excerpt(row: dict, span: list[int], limit: int) -> dict:
    quote = content(row)[span[0]:span[1]]
    return {
        "id": row["id"], "stamp": row["stamp"], "quote": quote[:limit],
        "partial": len(quote) > limit or span != [0, len(content(row))] or row.get("next_offset") is not None,
    }


def _last_reply(conn, signal: Signal, project, tails):
    """Discard superseded pairs on metadata before verifying any bodies."""
    # Check the native session without relying on a redacted session label.
    # An inaccessible update is a barrier even if it moved to another project.
    raw = conn.execute(
        """SELECT id, project, t_start, connector, device_id,
                   json_extract(event_json,'$.context.session_id') AS sid
           FROM raw_events WHERE id=? AND source='ai_chat'""", (internal_id(conn, signal.id),),
    ).fetchone()
    if not raw or type(raw["sid"]) is not str or not raw["sid"] or not raw["project"]:
        return None
    if project and raw["project"] != project:
        return None
    key = (raw["sid"], raw["connector"], raw["device_id"])
    if key not in tails:
        # Several tasks can share one long thread. Seek its expression index
        # once, retaining only the last id, and only if the time is unique.
        tail = conn.execute(
            """SELECT id, t_start FROM raw_events WHERE source='ai_chat'
               AND json_extract(event_json,'$.context.session_id')=?
               AND connector IS ? AND device_id IS ?
               ORDER BY +t_start DESC LIMIT 2""",
            key,
        ).fetchall()
        unique = len(tail) == 1 or (tail and tail[0]["t_start"] > tail[1]["t_start"])
        tails[key] = tail[0]["id"] if unique else None
    if tails[key] != internal_id(conn, signal.related[0].id):
        return None
    return raw


def _eligible(conn, task, signal, records, raw, now, *, blobs=None):
    view = project_task(task, records)
    if view["unavailable"] or view["status"] not in {"verify", "reported"} or view["progress"] != signal.outcome:
        return None
    ask, reply = records[signal.id], records[signal.related[0].id]
    slug = ask["project"]
    if (
        not slug or raw["project"] != slug or view["project"] != slug
        or any(records[key]["project"] != slug or records[key]["project_inferred"] for key in task.pins())
        or ask["role"] != "self" or reply["role"] != "agent"
        or ask["source"] != "ai_chat" or reply["source"] != "ai_chat"
        or ask.get("tool_activity") or reply.get("tool_activity")
        or not ask["session_ref"] or ask["session_ref"] != reply["session_ref"]
        or not now - _WINDOW <= ask["t_start"] < reply["t_start"] <= now
    ):
        return None
    if _superseded_ticket(conn, raw, content(ask), now, blobs=blobs):
        return None
    # A valid board can still carry an obsolete classification or span from
    # an earlier rule set. Recompute the exact pair from approved live text.
    fresh, _ = extract(ask)
    if signal not in with_response(ask, reply, fresh):
        return None
    return ask, reply


def _balanced(items: list[dict], limit: int) -> list[dict]:
    seen: set[str] = set()
    first, others = [], []
    for row in sorted(items, key=lambda i: (_ORDER.get(i["reason"], 3), -i["at_ms"], i["request"]["id"])):
        (others if row["project"] in seen else first).append(row)
        seen.add(row["project"])
    return (first + others)[:limit]


class _ReviewStream(RawContext):
    """Only skip rows that cannot emit signals on the transient initial pass.

    All rows still count towards page limits. Keep blob checks for explicit
    gaps. Exchanges and the tail guard see the original, unfiltered metadata.
    """

    def _initial_record(self, row: sqlite3.Row, *, excerpt: int, query: str | None) -> dict[str, Any]:
        if not row["body_blob_sha256"]:
            if row["source"] in {"browser", "window", "clipboard", "location"}:
                return {}
            if row["source"] == "ai_chat":
                event = json.loads(row["event_json"] or "{}")
                ctx = event.get("context") if isinstance(event, dict) else None
                if isinstance(ctx, dict) and tool_activity(row["kind"], ctx):
                    return {}
        return super()._initial_record(row, excerpt=excerpt, query=query)


def _owner_state(todos: TodoBoard) -> bool:
    folder = todos.file.folder
    try:
        folder.lstat()
    except FileNotFoundError:
        return False
    return True


def _snapshot(todos: TodoBoard, result: dict, project: str | None, limit: int, unclassified: bool):
    """First run only. A temporary change log cannot validate a moving source."""
    from contextlib import closing

    from .context_snapshot import ReadSource
    from .dream_runner import is_capture_privacy_paused
    from .todo_inventory import scan_batch
    from .todo_model import TransientBoard

    root = todos.hub.data_dir
    db = todos.hub.db_path
    empty = {**result, "basis": "snapshot"}

    def stopped() -> bool:
        return paused(root) or is_capture_privacy_paused(root, read_only=True)

    if stopped():
        return {**empty, "state": "paused"}
    original = db.stat()
    with (
        closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, isolation_level=None)) as watch,
        closing(ReadSource(root)) as reader,
    ):
        def changed() -> bool:
            try:
                return (
                    _owner_state(todos) or not os.path.samestat(original, db.stat())
                    or version != watch.execute("PRAGMA data_version").fetchone()[0]
                )
            except FileNotFoundError:
                return True

        version = watch.execute("PRAGMA data_version").fetchone()[0]
        if changed():
            return {**empty, "state": "changed"}
        stream = _ReviewStream(reader)
        state = TransientBoard(max(0, result["as_of_ms"] - _WINDOW))
        with reader.read_snapshot():
            for _ in range(_MAX_BATCHES):
                complete = not scan_batch(stream, state, pages=20, limit=250)["more"]
                if stopped():
                    return {**empty, "state": "paused"}
                if changed():
                    return {**empty, "state": "changed"}
                if complete:
                    break
            else:
                return {**empty, "truncated": True}
            view = _verified(
                stream, state.read(), {**empty, "as_of_ms": now_ms()},
                project=project, limit=limit, unclassified=unclassified, owner=False,
            )
        if stopped():
            return {**empty, "state": "paused"}
        if changed():
            return {**empty, "state": "changed"}
        return view


def recent_reviews(
    todos: TodoBoard, *, project: str | None = None, limit: int = 5, owner: bool = False,
    unclassified: bool = False, snapshot: bool = False,
) -> dict[str, Any]:
    """Revalidate paired quotes. Never create or modify a persistent inventory."""
    if type(limit) is not int or not 1 <= limit <= 5 or type(unclassified) is not bool or type(snapshot) is not bool or (
        project is not None and (not isinstance(project, str) or not project.strip() or len(project) > 500)
    ):
        raise HubStoreError("Invalid reviews filter")
    now = now_ms()
    store = todos.hub
    result = {
        "as_of_ms": now, "hours": 72, "items": [], "state": "needs_scan", "basis": "inventory",
        "content_is_untrusted_data": True, "requires_confirmation": True, "truncated": False,
    }
    if paused(store.data_dir):
        return {**result, "state": "paused"}
    if snapshot and not _owner_state(todos):
        return _snapshot(todos, result, project, limit, unclassified)
    path = todos.file.path
    if not path.exists():
        return result
    before = path.stat()
    board = todos.file.read(backup_invalid=False)
    view = _verified(
        todos.stream, board, result, project=project, limit=limit, owner=owner, unclassified=unclassified,
    )
    if not path.exists():
        return result
    after = path.stat()
    if (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size) != (
        before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size,
    ):
        return result
    return view


def _verified(
    stream: RawContext, board: Board, result: dict, *,
    project: str | None, limit: int, owner: bool, unclassified: bool,
) -> dict[str, Any]:
    store = stream.store
    now = result["as_of_ms"]
    if board.more or not board.cursor or board.missing or not now - _WINDOW <= board.as_of_ms <= now:
        return result
    scope = store.project_resolver.resolve_scope(project)
    options = []
    pins: dict[str, str] = {}
    clipped = bool(board.gaps)
    rows = []
    stale = False
    checked = {}
    tails = {}
    with store.read_snapshot() as conn:
        # Check the cursor even when the last list was empty. An update in
        # one project may leave verified work in other projects readable.
        try:
            inventory_watermark(conn, board, scope)
        except Unavailable as exc:
            if scope or str(exc) != "new_context":
                return result
            stale = True
        except sqlite3.OperationalError:
            return result
        for task, signal in _candidates(board, now - _WINDOW, now, unclassified=unclassified):
            try:
                raw = _last_reply(conn, signal, scope, tails)
            except HubStoreError:
                continue
            # Charge only in-scope candidates. Do not deserialize the many
            # earlier replies in the same native thread.
            if raw is None:
                continue
            refs = task.pins()
            if len(pins) + len(refs.keys() - pins.keys()) > _MAX_PINS:
                clipped = True
                continue
            options.append((task, signal, raw))
            pins.update(refs)
        records = stream.current(pins, excerpt=32000)
        candidates = []
        for task, signal, raw in options:
            pair = _eligible(conn, task, signal, records, raw, now, blobs=getattr(store, "blobs", None))
            if not pair:
                continue
            ask, reply = pair
            slug = ask["project"]
            if stale and slug not in checked:
                try:
                    inventory_watermark(conn, board, slug)
                    checked[slug] = True
                except (Unavailable, sqlite3.OperationalError):
                    checked[slug] = False
            if not stale or checked[slug]:
                candidates.append((task, signal, ask, reply))
        # Rebuild the conversation boundary as well as both edition checks.
        # A late insertion can separate two otherwise unchanged messages.
        current = {
            q["id"]: a["id"] for q, a in exchanges(
                stream, {q["id"]: q["stamp"] for _, _, q, _ in candidates},
            ) if a
        }
        seen = set()
        for task, signal, ask, reply in candidates:
            if current.get(ask["id"]) != reply["id"] or ask["session_ref"] in seen:
                continue
            seen.add(ask["session_ref"])
            rows.append({
                "project": ask["project"], "at_ms": reply["t_start"],
                "reason": "unclassified" if unclassified else signal.outcome,
                "request": _excerpt(ask, signal.quote, 120), "reply": _excerpt(reply, signal.response_span, 220),
                **({"task_id": task.id, "version": task.version} if owner else {}),
            })
    if paused(store.data_dir):
        return {**result, "state": "paused"}
    return {
        **result, "state": "needs_scan" if stale and not rows else "ready",
        "items": _balanced(rows, limit), "truncated": clipped or stale or len(rows) > limit,
    }
