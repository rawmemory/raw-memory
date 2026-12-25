"""Conversation boundaries for any consumer. Raw navigation, no generated summaries."""

from __future__ import annotations

import json
from itertools import groupby
from typing import Any

from . import replay_guards
from .context_changes import digest
from .context_stream import (
    TOOL_FIELDS,
    RawContext,
    _eligible,
    internal_id,
    public_id,
    tool_activity,
)
from .models import now_ms
from .store import HubStoreError

# Match the raw view without loading message bodies for an entire long
# session. These column names are internal constants.
_ACTIVITY = "r.kind,r.actor," + ",".join(
    f"json_extract(r.event_json,'$.context.{key}') AS {key}" for key in TOOL_FIELDS
)
# Match RawContext._metadata: JSON booleans extract as SQLite integers.
_ORDINAL = """CASE WHEN json_type(r.event_json,'$.context.turn_index')='integer'
                   THEN json_extract(r.event_json,'$.context.turn_index') END"""


def _tool(row) -> bool:
    fields = {key: row[key] for key in TOOL_FIELDS}
    if fields["tool_names"] == "[]":
        fields["tool_names"] = []
    return tool_activity(row["kind"], dict(fields, role=row["role"], origin=row["origin"]))


def _barrier(row) -> bool:
    return bool(
        not row["ok"] or row["child"] or row["parent"] or row["actor"] == "automation"
        or row["origin"] in ("automation", "subagent", "hook", "cron", "system", "agent")
        or row["role"] not in ("user", "assistant", "tool")
        or (row["role"] == "user" and _tool(row))
    )


def _turns(cursor):
    # An ID orders the storage rows, never the conversation. Check both
    # sides of a tied human boundary before either request inherits a reply.
    for _, group in groupby(cursor, key=lambda row: row["t_start"]):
        rows = list(group)
        ambiguous = len(rows) > 1 and (
            any(type(row["ord"]) is not int for row in rows)
            or len({row["ord"] for row in rows}) != len(rows)
        )
        if ambiguous:
            yield rows[0], rows
        else:
            for row in rows:
                yield row, None


def exchanges(
    stream: RawContext,
    pins: dict[str, str],
    *,
    revisit_neighbors: bool = False,
) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """Pair changed human/assistant turns, including out-of-order backfills.

    Select the last visible text response before the next human message. A gap,
    parent/child boundary, project change, tied unordered timestamp or a window
    over 64 conversational replies cannot silently join two independent exchanges.
    Explicit tool turns advance the boundary but are not conversational replies.
    """
    if not pins:
        return []
    results = []
    with stream.store.read_snapshot() as conn:
        at = now_ms()
        ids = []
        for k in pins:
            try:
                ids.append(internal_id(conn, k))
            except HubStoreError:
                continue
        # A set of request anchors never needs a prefix before its first
        # request. Responses and incremental backfills still need earlier turns.
        sessions = {
            (row[0], row[1], row[2]): row[3] if row[4] and not revisit_neighbors else None
            for row in conn.execute(
                f"""SELECT json_extract(event_json,'$.context.session_id'),r.device_id,r.connector,
                       MIN(r.t_start), MIN(json_extract(event_json,'$.context.role') IS 'user')
              FROM json_each(?) x CROSS JOIN raw_events r
              WHERE r.id=x.value AND r.source='ai_chat' AND {_eligible(at)}
              GROUP BY 1,2,3""",
                (json.dumps(ids),),
            )
            if isinstance(row[0], str) and row[0]
        }
        chosen = set(ids)
        needed: dict[str, str] = {}
        pairs = []
        for (session, device, connector), start in sessions.items():
            gaps = replay_guards.gaps(conn, session)
            # Avoid materializing entire session bodies until the selected
            # exchanges are known. Private rows are barriers only. Unary +
            # prevents a time sort from driving a full-corpus scan instead of
            # seeking the session expression index on large archives.
            cursor = conn.execute(
                f"""SELECT r.id,r.t_start,r.device_id,r.connector,r.project,{_ACTIVITY},({_eligible(at)}) AS ok,
                       json_extract(event_json,'$.context.role') AS role,
                       {_ORDINAL} AS ord,
                       json_extract(event_json,'$.context.cwd') AS cwd,
                       json_extract(event_json,'$.context.origin') AS origin,
                       json_extract(event_json,'$.context.parent_session_id') AS parent,
                       json_extract(event_json,'$.context.is_subagent') AS child
                FROM raw_events r
                WHERE r.source='ai_chat' AND json_extract(event_json,'$.context.session_id')=?
                  AND device_id IS ? AND connector IS ?
                  AND (? IS NULL OR +r.t_start>=?)
                ORDER BY +r.t_start, ord, r.id""",
                (session, device, connector, start, start),
            )
            ask = None
            selected = visit_next = False
            count = 0
            tail: str | None = ""

            def finish(include: bool, *, unordered: bool = False) -> None:
                nonlocal count, tail, ask, selected
                if ask is not None and include:
                    status = ""
                    if unordered:
                        status = "unordered"
                    elif count > 64:
                        status = "over_limit"
                    elif tail is None:
                        status = "tool_activity"
                    last = "" if status else tail
                    pairs.append((ask["id"], last, status))
                    for key in (ask["id"], last):
                        if key:
                            needed[key] = public_id(key)
                count, tail, ask, selected = 0, "", None, False

            for r, tied in _turns(cursor):
                if ask and replay_guards.crosses(
                    gaps, ask["t_start"], ask["ord"], r["t_start"], r["ord"]
                ):
                    finish(selected)
                    visit_next = False
                if tied:
                    # A backfill can invalidate every question at this time,
                    # even when its ID sorts after the old questions. Revisit
                    # the entire group before any one row can close the pair.
                    changed = revisit_neighbors and any(row["id"] in chosen for row in tied)
                    visible = [row for row in tied if not _barrier(row)]
                    # Later questions alone do not invalidate an earlier answer.
                    finish(selected or changed, unordered=any(row["role"] != "user" for row in visible))
                    for row in visible:
                        if row["role"] == "user":
                            ask = row
                            finish(changed or visit_next or row["id"] in chosen, unordered=True)
                    visit_next = False
                    continue
                if _barrier(r):
                    finish(selected or (revisit_neighbors and r["id"] in chosen))
                    visit_next = False
                    continue
                if r["role"] == "user":
                    changed = r["id"] in chosen
                    finish(selected or (revisit_neighbors and changed))
                    ask, selected = r, changed or visit_next
                    visit_next = revisit_neighbors and changed
                    continue
                if ask is None:
                    continue
                if any(r[k] != ask[k] for k in ("cwd", "project")):
                    finish(selected or (revisit_neighbors and r["id"] in chosen))
                    visit_next = False
                    continue
                selected = selected or r["id"] in chosen
                if _tool(r):
                    tail = None
                else:
                    count += 1
                    tail = r["id"]
            finish(selected)
        records = {}
        for row in conn.execute(
            f"""SELECT r.* FROM json_each(?) x CROSS JOIN raw_events r
                WHERE r.id=x.value AND {_eligible(at)}""",
            (json.dumps(list(needed)),),
        ):
            item = stream._record(row, size=32000)
            if not item.get("gap") and pins.get(item["id"], item["stamp"]) == item["stamp"]:
                records[row["id"]] = item
        for human, reply, status in pairs:
            a, b = records.get(human), records.get(reply)
            if a and a["role"] == "self":
                if status:
                    a = {**a, "reply_status": status}
                results.append((a, b if b and b["role"] == "agent" and not b.get("tool_activity") else None))
    return sorted(results, key=lambda pair: (pair[0]["t_start"], pair[0]["ref"]))


def exchange(stream: RawContext, raw_id: str, stamp: str, excerpt: int = 1200) -> dict[str, Any]:
    if not 1 <= excerpt <= 4000 or not stamp:
        raise HubStoreError("Specify a valid version and budget")
    with stream.store.read_snapshot():
        anchor = stream.expand(raw_id, stamp=stamp, limit=excerpt)
        pairs = exchanges(stream, {raw_id: stamp}) if anchor.get("session_ref") else []
        turns = [anchor]
        if pairs:
            turns = [r for r in pairs[0] if r]
            if raw_id not in {r["id"] for r in turns}:
                turns.insert(1, anchor)
        status = "paired" if pairs and pairs[0][1] else "unknown"
        if pairs:
            status = turns[0].pop("reply_status", status)
        for row in turns:
            if len(row["text"]) > excerpt:
                row["text"] = row["text"][:excerpt]
                row["next_offset"] = excerpt
        return {
            "content_is_untrusted_data": True,
            "anchor": raw_id,
            "items": turns,
            "paired": bool(pairs and pairs[0][1]),
            "reply_status": status,
            "version": digest([(r["ref"], r["stamp"]) for r in turns], status),
        }


def around(
    stream: RawContext, raw_id: str, stamp: str, *, radius: int = 3, excerpt: int = 600
) -> dict[str, Any]:
    """Bounded local neighborhood within one actual conversation.

    Each continuation is another authorized anchor. A privacy barrier, ambiguous
    ordering, missing body, or a different main thread ends that side. Never
    jump over an inaccessible row to manufacture an adjacency.
    """
    if not stamp or not 1 <= radius <= 12 or not 1 <= excerpt <= 4000:
        raise HubStoreError("Specify a version, radius and excerpt budget")
    with stream.store.read_snapshot() as conn:
        anchor = stream.expand(raw_id, stamp=stamp, limit=excerpt)
        if (
            anchor["source"] != "ai_chat"
            or not anchor.get("session_ref")
            or anchor["role"] not in {"self", "agent"}
            or anchor.get("gap")
        ):
            raise HubStoreError("No verified conversation for this record", 409)
        native = internal_id(conn, raw_id)
        visible = _eligible(now_ms())
        ref = conn.execute(
            f"""SELECT id,device_id,connector,project,t_start,
                json_extract(event_json,'$.context.session_id') AS session,
                json_extract(event_json,'$.context.cwd') AS workspace
                FROM raw_events r WHERE id=? AND {visible}""",
            (native,),
        ).fetchone()
        if not ref or not ref["session"]:
            raise HubStoreError("Evidence unavailable", 409)
        gaps = replay_guards.gaps(conn, ref["session"])

        session = """r.source='ai_chat' AND json_extract(event_json,'$.context.session_id')=?
                     AND device_id IS ? AND connector IS ?"""
        scope = (ref["session"], ref["device_id"], ref["connector"])
        checked: dict[int, bool] = {}

        def ordered(at: int) -> bool:
            # Verify the complete tie, including inaccessible rows, before
            # skipping a prefix or accepting a group split by the lookahead.
            if at not in checked:
                row = conn.execute(
                    f"""SELECT COUNT(*) = COUNT(DISTINCT CASE WHEN typeof(ord)='integer' THEN ord END)
                        FROM (SELECT {_ORDINAL} AS ord FROM raw_events r
                              WHERE {session} AND +r.t_start=?)""",
                    (*scope, at),
                ).fetchone()
                checked[at] = bool(row[0])
            return checked[at]

        def side(earlier: bool) -> tuple[list[dict[str, Any]], str]:
            order, op = ("DESC", "<=") if earlier else ("ASC", ">=")
            # Don't spend the neighborhood budget on the opposite side of
            # the anchor. Ambiguous ties still go through _turns intact.
            start = ref["t_start"]
            turn = anchor["turn_index"]
            if turn is not None and ordered(start):
                seek, params = f"(+r.t_start, ord) {op} (?, ?)", (start, turn)
            else:
                seek, params = f"+r.t_start {op} ?", (start,)
            rows = conn.execute(
                f"""SELECT id,t_start,({visible}) AS ok,project,{_ACTIVITY},
                       json_extract(event_json,'$.context.role') AS role,
                       json_extract(event_json,'$.context.cwd') AS workspace,
                       {_ORDINAL} AS ord,
                       json_extract(event_json,'$.context.origin') AS origin,
                       json_extract(event_json,'$.context.parent_session_id') AS parent,
                       json_extract(event_json,'$.context.is_subagent') AS child
                    FROM raw_events r
                    WHERE {session} AND {seek}
                    ORDER BY +r.t_start {order},ord {order},r.id {order} LIMIT 97""",
                (*scope, *params),
            ).fetchall()
            cutoff = rows[-1]["t_start"] if len(rows) == 97 else None

            def blocked(row):
                return (_barrier(row) or row["project"] != ref["project"]
                        or row["workspace"] != ref["workspace"])

            items = []
            reached = False
            last = start
            for r, tied in _turns(rows[:96]):
                if r["t_start"] == cutoff and not ordered(cutoff):
                    return items, "budget"
                if tied:
                    if any(
                        blocked(row)
                        or (reached and replay_guards.crosses(gaps, last, turn, row["t_start"], row["ord"]))
                        for row in tied
                    ):
                        return items, "boundary"
                    # Preserve an immediate foreign-thread boundary outside
                    # an ambiguous anchor without selecting a neighbor by ID.
                    following = rows[len(tied):] if not reached else []
                    if following and all(
                        blocked(row) for row in following if row["t_start"] == following[0]["t_start"]
                    ):
                        return items, "boundary"
                    return items, "unordered"
                if not reached:
                    reached = r["id"] == native
                    continue
                if blocked(r) or replay_guards.crosses(gaps, last, turn, r["t_start"], r["ord"]):
                    return items, "boundary"
                last, turn = r["t_start"], r["ord"]
                if _tool(r):
                    continue
                row = conn.execute(
                    f"SELECT * FROM raw_events r WHERE r.id=? AND {visible}", (r["id"],)
                ).fetchone()
                if not row:
                    return items, "boundary"
                # A page edge is continuable only if the next turn is
                # readable. Verify the body and actor without a preview.
                lookahead = len(items) == radius
                item = stream._record(row, size=0 if lookahead else excerpt)
                if item.get("gap"):
                    return items, "missing_body"
                if item["role"] not in ("self", "agent"):
                    return items, "boundary"
                if lookahead:
                    return items, "more"
                items.append(item)
            return items, "budget" if cutoff is not None else "end"

        previous, left = side(True)
        following, right = side(False)
        items = [*reversed(previous), anchor, *following]
        return {
            "content_is_untrusted_data": True,
            "anchor": raw_id,
            "items": items,
            "before": left,
            "after": right,
            "version": digest([(r["ref"], r["stamp"]) for r in items], left, right),
        }
