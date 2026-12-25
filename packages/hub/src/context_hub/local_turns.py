"""Resolve reused local transcript steps inside the Hub write transaction."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from . import replay_guards


def unbound_input(event: dict[str, Any]) -> bool:
    """Scripts and portable files cannot establish who typed a prompt or where."""
    return event.get("source") == "ai_chat" and (
        (event.get("provenance") or {}).get("connector") == "chat-history/antigravity-cli"
        or (event.get("context") or {}).get("manual_snapshot") is True
    )


def manual_retry_key(
    session: str, role: str, digest: str, *, missing_id: bool, manual_origin: bool = False
) -> str:
    """Withdrawal guard for a later snapshot with the opposite kind of identity.

    A partial render can lose an ID, or acquire one as the page finishes
    loading. Never use this guard to equate two different stable IDs.
    """
    kind = "missing" if missing_id else "identified"
    # The original key protects manual imports from every prior withdrawal.
    # Other channels check only withdrawals that originated in a manual file.
    scope = "manual-origin" if manual_origin else "manual"
    return f"{session}:{scope}~{kind}~{role}~{digest}"


def occurrence_id(key: str, stamp: int) -> str:
    return f"{key}:at-{stamp}"


def distinct_step(first: sqlite3.Row | None, event: dict[str, Any]) -> bool:
    """Require two positions in a user transcript before assigning a new identity."""
    if first is None or first["t_start"] <= 0 or first["t_start"] == event["t_start"]:
        return False
    old = json.loads(first["event_json"]).get("context") or {}
    ctx = event["context"]
    order = ctx.get("source_order")
    return (
        event["kind"] == "chat_turn" and ctx.get("role") == old.get("role") == "user"
        and bool(ctx.get("session_id")) and old.get("session_id") == ctx["session_id"]
        and type(order) is int and old.get("source_order") == order
        and event["provenance"]["source_id"] == f"{ctx['session_id']}:step-{order}"
        and type(old.get("turn_index")) is int and type(ctx.get("turn_index")) is int
        and old["turn_index"] != ctx["turn_index"]
    )


def resolve_step(
    conn: sqlite3.Connection, event: dict[str, Any], first: sqlite3.Row | None, expiry: int | None,
) -> tuple[sqlite3.Row | None, int | None]:
    """Keep the first archived identity. Resolve prior assignments before reading metadata.

    After compaction, an older collector may no longer include ordinals. A
    partial index may lack the primary. Neither should bypass the restrictions
    or tombstones of an already assigned secondary occurrence.
    """
    stamp = event["t_start"]
    prov = event["provenance"]
    key = prov["source_id"]
    if stamp <= 0 or not re.search(r":step-\d+$", key):
        return first, expiry
    if first is not None and (first["deleted"] or first["t_start"] == stamp):
        return first, expiry
    if first is None and replay_guards.deleted(conn, event):
        # Let the normal ingestion guard reject the original identity.
        return None, expiry
    other = occurrence_id(key, stamp)
    previous = conn.execute(
        "SELECT * FROM raw_events WHERE source='ai_chat' AND connector=? AND source_id=?",
        (prov["connector"], other),
    ).fetchone()
    if previous is None and not distinct_step(first, event) and not replay_guards.deleted(
        conn, {**event, "provenance": {**prov, "source_id": other}},
    ):
        return first, expiry

    # The same native-key withdrawal checks will run on this identity as well.
    prov["source_id"] = other
    event["privacy"].update(tier="local_only", locked=True)
    event["context"]["reused_step"] = True
    for row in (first, previous):
        if row is not None and (until := row["valid_until"]) is not None:
            expiry = min(expiry, until) if expiry is not None else until
    return previous, expiry
