"""Application-independent, permission-filtered context. No L2/L3 dependency.

The first scan uses (event time, id) keyset pages. Later scans replay committed
mutations, including late arrivals, in ingestion order, then TTL invalidations.
Clients upsert by ref and advance their cursor only after processing each page.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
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


def public_id(raw_id: str) -> str:
    """Keep native event handles when safe. Never encode raw PII inside a cursor."""
    if not raw_id.startswith("-") and (is_outbound_identifier("id", raw_id) or (
        re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", raw_id) and _safe(raw_id) == raw_id
    )):
        return raw_id
    return "opaque." + event_ref(raw_id)


def internal_id(conn: sqlite3.Connection, handle: str) -> str:
    if not handle.startswith("opaque."):
        return handle
    # Only legacy/custom IDs require this scan. Even a forged handle still has
    # to pass the caller's current access check.
    if re.fullmatch(r"opaque\.[0-9a-f]{64}", handle):
        conn.create_function("rm_event_ref", 1, event_ref, deterministic=True)
        row = conn.execute(
            "SELECT id FROM raw_events WHERE rm_event_ref(id)=?", (handle[7:],)
        ).fetchone()
        if row:
            return row[0]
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
