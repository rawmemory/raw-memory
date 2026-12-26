"""Opt-in, read-only desktop transcript sources. No app bootstrap or cloud requests."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import chain, groupby
from pathlib import Path
from typing import Any

from context_hub.models import Privacy, RawEventIn, now_ms
from context_hub.privacy import redact_sensitive_text

from ..runtime import open_readonly_sqlite
from .parsers import make_chat_event, sanitize_turn_text
from .visibility import hidden_message, visible_sql

_IDENTIFIER = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,179}")
_REPLICA = re.compile(
    rb"sand\.client\.slice\.account\.([a-zA-Z0-9%._~-]+)\.transcript\.replicas\."
    rb"([a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12})"
)
_MAX_REPLICA = 8 * 1024 * 1024


def _identifier(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and _IDENTIFIER.fullmatch(raw) else None


def replica_session(path: Path) -> str | None:
    """Identify transcript replicas by filename *before* opening any files.

    Other blobs can include account settings. Keep only a one-way account namespace
    alongside the native agent ID so that two accounts never share a transcript.
    """
    if not re.fullmatch(r"[a-z2-7]{1,250}\.blob", path.name):
        return None
    key = path.stem.upper()
    try:
        raw = base64.b32decode(key + "=" * (-len(key) % 8))
    except ValueError:
        return None
    match = _REPLICA.fullmatch(raw)
    if not match or base64.b32encode(raw).decode().rstrip("=") != key:
        return None
    account = hashlib.sha256(match[1]).hexdigest()[:24]
    return f"{account}-{match[2].decode()}"


@dataclass
class TranscriptSnapshot:
    provider: str
    previous: set[str]
    events: list[RawEventIn] = field(default_factory=list)
    current: set[str] = field(default_factory=set)
    gaps: Counter[str] = field(default_factory=Counter)

    def add(
        self,
        *,
        sid: str,
        mid: str,
        role: str,
        text: str,
        timestamp: Any,
        order: int,
        title: str = "",
        parent: str | None = None,
        parent_session: str | None = None,
        attachments: int = 0,
        unlinked: bool = False,
    ) -> None:
        # The sources store milliseconds. Never substitute the file mtime for a
        # missing or invalid source timestamp, including during historical scans.
        if type(timestamp) is not int or not 10**11 <= timestamp <= now_ms() + 300_000:
            timestamp = None
            self.gaps["missing_time"] += 1
        # Snapshot records can be rewritten in place, including the last answer.
        # Track the current revision only, allowing A -> B -> A edits and retries.
        key = hashlib.sha256(
            json.dumps(
                [
                    sid,
                    mid,
                    role,
                    timestamp,
                    text,
                    title,
                    parent,
                    parent_session,
                    attachments,
                    unlinked,
                ]
            ).encode()
        ).hexdigest()
        if key in self.current:
            return
        self.current.add(key)
        if key in self.previous:
            return
        body, filtered = sanitize_turn_text(role, text)
        body = redact_sensitive_text(body)[0].strip()
        if not body:
            return
        ev = make_chat_event(
            provider=self.provider,
            session_id=f"local~{self.provider}~{sid}",
            message_id=mid,
            role=role,
            text=body,
            timestamp_ms=timestamp,
            order=order,
            turn_index=order,
            parent_message_id=parent,
            parent_session_id=f"local~{self.provider}~{parent_session}" if parent_session else None,
            reflexive_filtered=filtered,
            device_id=f"desktop-{self.provider}",
        )
        ev.context.update(
            capture_method="local_store",
            native_session_id=sid,
            message_id=mid,
            timestamp_status="recorded" if timestamp else "missing",
            identity_source="native",
            attachment_count=attachments,
            incomplete=bool(attachments) or unlinked,
        )
        if unlinked:
            # This is a bot output. Nothing here proves a human prompt.
            ev.context.update(prompt_missing=True, origin="unlinked")
        if title:
            ev.context["session_title"] = redact_sensitive_text(title[:300])[0]
        ev.privacy = Privacy(tier="shareable", device_bound=True)
        self.events.append(ev)


def read_replica(path: Path, snapshot: TranscriptSnapshot) -> None:
    """Read local transcript entries as documented by getagentseal/codeburn.

    A typed send-message is bot output in the request-based schema. Local
    tails can omit the originating prompt. Separate standalone output from
    human requests, explicitly automated requests and unrecognized variants.
    """
    sid = replica_session(path)
    if not sid or path.parent.is_symlink():
        raise ValueError("not a transcript replica")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_REPLICA:
            raise ValueError("unsupported replica")
        raw = f.read(_MAX_REPLICA + 1)
        if len(raw) != st.st_size or os.fstat(fd).st_mtime_ns != st.st_mtime_ns:
            raise ValueError("replica changed")
    data = json.loads(raw)
    value = data.get("value") if isinstance(data, dict) else None
    entries = value.get("entries") if isinstance(value, dict) else None
    if not isinstance(entries, list) or type(data.get("schemaVersion")) is not int:
        raise ValueError("invalid replica")
    # A short tail also cannot establish full coverage.
    snapshot.gaps["local_cache_only"] += 1
    if hidden_message(data) or hidden_message(value):
        return
    # An assistant row can arrive before its prompt. Skip the whole private
    # request, including outputs that would otherwise look like an orphan.
    restricted = {
        e["requestId"]
        for e in entries
        if isinstance(e, dict)
        and _identifier(e.get("requestId"))
        and (hidden_message(e) or hidden_message(e.get("message")))
    }
    requests = {
        e["requestId"]
        for e in entries
        if isinstance(e, dict)
        and e.get("kind") == "message"
        and e.get("role") == "user"
        and _identifier(e.get("requestId"))
        and _identifier(e.get("id"))
        and not any(e.get(k) for k in ("fromAgent", "toAgent", "wake", "isStreaming"))
    }
    # Some replicas mark only the initiating record as bot-to-bot. Respect
    # that exclusion across the entire request, not just the first bubble.
    automated = {
        e["requestId"]
        for e in entries
        if isinstance(e, dict)
        and _identifier(e.get("requestId"))
        and (e.get("fromAgent") or e.get("toAgent") or e.get("wake") or e.get("kind") == "event")
    }
    seen = set()
    for pos, item in enumerate(entries):
        if not isinstance(item, dict):
            snapshot.gaps["malformed_records"] += 1
            continue
        if (
            _identifier(item.get("requestId")) in restricted
            or hidden_message(item)
            or hidden_message(item.get("message"))
        ):
            continue
        kind = item.get("kind")
        if kind == "user-attachment":
            snapshot.gaps["attachments"] += 1
            continue
        if kind not in ("send-message", "message"):
            continue
        if item.get("fromAgent") or item.get("toAgent") or item.get("wake"):
            snapshot.gaps["automations_excluded"] += 1
            continue
        if item.get("isStreaming"):
            snapshot.gaps["pending_bodies"] += 1
            continue
        mid = _identifier(item.get("id"))
        msg = item.get("message") if kind == "send-message" else item
        if not mid or not isinstance(msg, dict) or mid in seen:
            snapshot.gaps["malformed_records"] += 1
            continue
        role = item.get("role", msg.get("role"))
        unlinked = False
        if kind == "send-message":
            if msg.get("type") != "text":
                snapshot.gaps["non_text_entries"] += 1
                continue
            request = _identifier(item.get("requestId"))
            if request in automated and request not in requests:
                snapshot.gaps["automations_excluded"] += 1
                continue
            if role is None and request in requests:
                role = "assistant"
            elif (
                role is None
                and request
                and re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", request)
            ):
                role = "assistant"
                unlinked = True
        if role not in ("user", "assistant") or msg.get("role", role) != role:
            snapshot.gaps["ambiguous_role"] += 1
            continue
        text = msg.get("content")
        if not isinstance(text, str) or not text.strip():
            snapshot.gaps["pending_bodies"] += 1
            continue
        seen.add(mid)
        if unlinked:
            snapshot.gaps["unlinked_outputs"] += 1
        seq = item.get("seq")
        snapshot.add(
            sid=sid,
            mid=mid,
            role=role,
            text=text,
            timestamp=item.get("timestampMs"),
            unlinked=unlinked,
            order=seq if type(seq) is int and 0 <= seq < 2**53 else pos,
        )


def _visible(
    role: Any,
    synthetic: Any,
    summary: Any,
    visibility: Any,
    semantics: Any,
    anchor: Any,
) -> bool:
    if role not in ("user", "assistant") or synthetic or summary is True:
        return False
    if visibility not in (None, "user-visible"):
        return False
    if role == "user" and anchor not in (None, "realUser"):
        return False
    if semantics is None:
        return True
    if not isinstance(semantics, dict) or any(
        semantics.get(key) != "visible" for key in ("uiVisibility", "transcriptVisibility")
    ):
        return False
    if role == "user":
        return semantics.get("origin") == "real_user" and semantics.get("kind") in (
            "user_prompt",
            "slash_command",
        )
    return semantics.get("kind") == "assistant_response"


def _db_rows(db: sqlite3.Connection) -> sqlite3.Cursor:
    """Use the public session/message/part schema and native sequence when present.

    ZCode's session-store rows and contracts document sequence, time_deleted,
    synthetic prompts and visibility. Older OpenCode-family tables omit sequence.
    All SQL fragments here are constants, never interpolated database values.
    Project only the required fields. Do not materialize tool arguments, hidden
    reasoning, file payloads, process data or system instructions in Python.
    """
    db.execute("PRAGMA trusted_schema=OFF")
    db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 16 * 1024 * 1024)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"session", "message", "part"} <= tables:
        raise ValueError("unsupported transcript schema")
    sc = {r[1] for r in db.execute("PRAGMA table_info(session)")}
    mc = {r[1] for r in db.execute("PRAGMA table_info(message)")}
    pc = {r[1] for r in db.execute("PRAGMA table_info(part)")}
    live = "s.time_deleted IS NULL" if "time_deleted" in sc else "1"
    parent = "s.parent_id" if "parent_id" in sc else "NULL"
    revert = "s.revert" if "revert" in sc else "NULL"
    ms = "m.sequence IS NULL, m.sequence," if "sequence" in mc else ""
    ps = "p.sequence IS NULL, p.sequence," if "sequence" in pc else ""
    for key in ("private", "is_private", "isPrivate", "is_temporary", "hidden", "is_hidden"):
        if key in sc:
            live += f" AND NOT COALESCE(s.{key}, 0)"
    return db.execute(
        f"""SELECT s.id AS sid, s.title, {parent} AS parent, {revert} AS revert,
                   m.id AS mid, m.time_created,
                   CASE WHEN json_valid(m.data) THEN
                       json_extract(m.data, '$.role', '$.synthetic', '$.summary', '$.visibility',
                                    '$.semantics', '$.anchor.origin', '$.time.created', '$.parentID')
                   END AS message,
                   p.id AS pid,
                   CASE WHEN NOT json_valid(p.data) THEN NULL
                        WHEN NOT ({visible_sql('p.data')}) THEN json_array('filtered',0,1,NULL)
                        ELSE
                       json_extract(p.data, '$.type', '$.synthetic', '$.ignored',
                           CASE WHEN json_extract(p.data,'$.type')='text'
                                AND NOT COALESCE(json_extract(p.data,'$.synthetic'),0)
                                AND NOT COALESCE(json_extract(p.data,'$.ignored'),0)
                                THEN '$.text' ELSE '$.type' END)
                   END AS part
              FROM session s JOIN message m ON m.session_id=s.id
              LEFT JOIN part p ON p.session_id=s.id AND p.message_id=m.id
             WHERE {live}
                   AND CASE WHEN json_valid(m.data) THEN {visible_sql('m.data')} ELSE 1 END
             ORDER BY s.id, {ms} m.time_created, m.rowid, {ps} p.time_created, p.id"""
    )


def read_session_db(path: Path, snapshot: TranscriptSnapshot) -> None:
    """Snapshot both relations together, including late parts of older messages."""
    if path.is_symlink() or any(
        Path(str(path) + s).is_symlink() for s in ("-wal", "-shm", "-journal")
    ):
        raise ValueError("unsupported database path")
    with open_readonly_sqlite(path) as db:
        for raw_sid, rows in groupby(_db_rows(db), key=lambda row: row["sid"]):
            sid = _identifier(raw_sid)
            if not sid:
                snapshot.gaps["malformed_records"] += 1
                continue
            groups = groupby(rows, key=lambda row: row["mid"])
            for idx, (raw_mid, parts) in enumerate(groups):
                first = next(parts)
                if first["revert"] not in (None, "", "null"):
                    snapshot.gaps["unresolved_branch"] += 1
                    continue
                try:
                    _read_message(snapshot, sid, raw_mid, idx, first, parts)
                except (ValueError, TypeError, RecursionError):
                    snapshot.gaps["malformed_records"] += 1


def _read_message(
    snapshot: TranscriptSnapshot,
    sid: str,
    raw_mid: str,
    idx: int,
    row: sqlite3.Row,
    rest: Iterator[sqlite3.Row],
) -> None:
    mid = _identifier(raw_mid)
    role, synthetic, summary, visibility, semantics, anchor, timestamp, parent = json.loads(
        row["message"]
    )
    if not mid or not role:
        raise ValueError("invalid message")
    if not _visible(role, synthetic, summary, visibility, semantics, anchor):
        return
    texts = []
    files = 0
    for item in chain((row,), rest):
        if item["pid"] is None:
            break
        kind, synthetic, ignored, text = json.loads(item["part"])
        if not kind:
            raise ValueError("invalid part")
        if ignored or synthetic:
            continue
        if kind == "text":
            if not isinstance(text, str):
                raise ValueError("invalid text")
            texts.append(text)
        elif kind == "file":
            files += 1
    snapshot.gaps["attachments"] += files
    text = "\n".join(texts).strip()
    if not text:
        if texts or row["pid"] is None:
            snapshot.gaps["pending_bodies"] += 1
        return
    snapshot.add(
        sid=sid,
        mid=mid,
        role=role,
        text=text,
        timestamp=timestamp if timestamp is not None else row["time_created"],
        title=row["title"] if isinstance(row["title"], str) else "",
        parent=_identifier(parent),
        parent_session=_identifier(row["parent"]),
        order=idx,
        attachments=files,
    )
