"""Scope exported message withdrawals to the same connector, source and conversation.

A notice may restrict a single matching message. It cannot grant access,
supply a Hub id to operate on, delete evidence or target a quoted message.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any


def is_archive(event: dict[str, Any]) -> bool:
    return str((event.get("provenance") or {}).get("connector", "")).startswith("chat-for-agent/")


def evidence_source(record: dict[str, Any] | sqlite3.Row) -> str:
    """Project only tagged imports. Older records and other connectors keep their source."""
    source = record["source"]
    try:
        locator = record["locator"]
    except (KeyError, IndexError):
        return source
    if not str(locator or "").startswith("chat-import://"):
        return source
    if isinstance(record, sqlite3.Row):
        try:
            record = json.loads(record["event_json"] or "{}")
        except (ValueError, TypeError, IndexError):
            return source
    if not isinstance(record, dict) or not isinstance(record.get("context"), dict) or not isinstance(
        record.get("provenance"), dict
    ):
        return source
    if (
        is_archive(record) and record["context"].get("platform_declared") is False
        and record.get("kind") in {"message", "message_recall"}
        and record["context"].get("platform") == str(source).removeprefix("im.")
    ):
        return "im.chat"
    return source


def agent_record(event: dict[str, Any]) -> dict[str, Any]:
    """Project a manual import only after native identity and permission checks.

    The owner can still use the original triple to revoke the record. An agent
    cites the Hub evidence ID, and must not mistake those keys for attribution.
    """
    source = evidence_source(event)
    if source == event["source"]:
        return event
    prov = dict(event["provenance"])
    prov.pop("source_id", None)
    if prov.get("connector") == f"chat-for-agent/{event['context']['platform']}":
        prov.pop("connector")
    return {**event, "source": source, "context": {**event["context"], "platform": "chat"}, "provenance": prov}


def _peer(conn: sqlite3.Connection, event: dict[str, Any], target: str) -> sqlite3.Row | None:
    ctx = event.get("context") or {}
    prov = event.get("provenance") or {}
    platform = ctx.get("platform")
    session = ctx.get("session_id")
    if not platform or not session or prov.get("connector") != f"chat-for-agent/{platform}":
        return None
    key = f"{platform}:{session}:{target}"
    row = conn.execute(
        """SELECT id,kind,t_start,privacy_tier,event_json FROM raw_events
           WHERE source=? AND connector=? AND source_id=? AND deleted=0""",
        (event["source"], prov["connector"], key),
    ).fetchone()
    if row:
        other = json.loads(row["event_json"]).get("context") or {}
        if other.get("session_id") == session and other.get("platform") == platform:
            return row
    return None


def withdrawn_target(conn: sqlite3.Connection, event: dict[str, Any]) -> str | None:
    if event["kind"] != "message_recall" or not is_archive(event):
        return None
    ctx = event.get("context") or {}
    target = ctx.get("recalled_source_id")
    if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", target):
        return None
    if event["provenance"]["source_id"] != f"{ctx.get('platform')}:{ctx.get('session_id')}:withdrawn:{target}":
        return None
    peer = _peer(conn, event, target)
    if (peer and peer["kind"] == "message" and peer["t_start"] <= event["t_start"]
            and peer["privacy_tier"] != "local_only"):
        return peer["id"]
    return None


def restricted(conn: sqlite3.Connection, event: dict[str, Any]) -> bool:
    if not is_archive(event):
        return False
    if event["kind"] == "message_recall":
        return True
    ctx = event.get("context") or {}
    if event["kind"] != "message" or ctx.get("id_kind") != "platform_id":
        return False
    prefix = f"{ctx.get('platform')}:{ctx.get('session_id')}:"
    target = event["provenance"]["source_id"].removeprefix(prefix)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,120}", target):
        return False
    peer = _peer(conn, event, "withdrawn:" + target)
    return bool(peer and peer["kind"] == "message_recall" and peer["t_start"] >= event["t_start"])
