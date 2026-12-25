"""Decode a single user-selected, text-only capture of a visible chat.

This is an untrusted import. It cannot prove that an earlier browser visit
was captured, identify the owner, or claim an absolute position in a thread.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStoreError

from .archive import VISIBLE_SCHEMA
from .archive_turns import ArchiveError
from .web_capture import WEB_HOSTS, WebObservation, web_events

_MAX_TURNS = 500
_MAX_CHARS = 1_000_000
_HEADER = {"schema", "host", "provider", "session", "title", "observed_at", "turns"}
_TURN = {"id", "role", "text", "pair", "rendered_key", "rendered_index", "at", "attachments", "truncated"}
_RESERVED = {
    "new", "new_chat", "history", "login", "settings", "search", "project", "home", "workbench",
    "share", "shared", "public", "temp", "temporary", "incognito", "anonymous", "private", "guest",
    "discover", "start", "undefined", "null",
}


def visible_turns(data: dict[str, Any]) -> tuple[list[RawEventIn], Counter]:
    try:
        return _parse(data)
    except (HubStoreError, ValueError, TypeError, OverflowError, KeyError):
        raise ArchiveError("invalid_visible_chat") from None


def _parse(data: dict[str, Any]) -> tuple[list[RawEventIn], Counter]:
    if set(data) != _HEADER or data["schema"] != VISIBLE_SCHEMA:
        raise ArchiveError("invalid_header")
    sid, at, rows = data["session"], data["observed_at"], data["turns"]
    if (
        data["host"] not in WEB_HOSTS.get(data["provider"], set())
        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,160}", sid)
        or sid.lower() in _RESERVED
        or type(at) is not int or not 100_000_000_000 <= at <= now_ms() + 300_000
        or not isinstance(rows, list) or not 1 <= len(rows) <= _MAX_TURNS
    ):
        raise ArchiveError("invalid_source")
    header = {k: data[k] for k in ("host", "provider", "session", "title", "observed_at")}
    seen = set()
    counts: Counter = Counter()
    warnings = Counter(visible_page_only=1)
    events = []
    characters = 0
    position = -1
    absolute = isinstance(rows[0], dict) and "rendered_index" in rows[0]
    rendered = set()
    for i, row in enumerate(rows):
        if (
            not isinstance(row, dict) or row.keys() - _TURN or None in row.values()
            or not isinstance(row["text"], str) or "\x00" in row["text"]
        ):
            raise ArchiveError("invalid_turn")
        characters += len(row["text"])
        index = row.get("rendered_index", i)
        if (
            characters > _MAX_CHARS or type(index) is not int or index <= position
            or absolute != ("rendered_index" in row)
            or sum(k in row for k in ("id", "pair", "rendered_index", "rendered_key")) > 1
        ):
            raise ArchiveError("invalid_sequence")
        if "rendered_key" in row:
            # A question and its answer can share a round. Two simultaneous
            # bodies for the same speaker in one round are ambiguous.
            slot = row["role"], row["rendered_key"]
            if slot in rendered:
                raise ArchiveError("duplicate_row")
            rendered.add(slot)
        position = index
        turn = {**row, "index": index}
        if "at" in row:
            turn["time_source"] = "dom"
        else:
            warnings["observed_only"] += 1
        # Reuse the browser's validation, redaction and provider-specific keys.
        # Assign occurrences after cleaning so repeated equal text remains distinct.
        web = WebObservation.model_validate({**header, "incomplete": True, "turns": [turn]})
        observed = web_events(web)
        if not observed:
            warnings["empty_or_filtered"] += 1
            continue
        event = observed[0]
        ctx = event.context
        occurrence_key = (ctx["role"], event.content["source_hash"])
        occurrence = counts[occurrence_key]
        counts[occurrence_key] += 1
        if occurrence:
            web.turns[0].occurrence = occurrence
            event = web_events(web)[0]
            ctx = event.context
        if event.provenance.source_id in seen:
            raise ArchiveError("duplicate_turn")
        seen.add(event.provenance.source_id)
        if ctx["role"] == "user":
            event.actor = "unknown"
        ctx.update(capture_method="archive", manual_snapshot=True, branch_status="unknown", origin="unknown")
        ctx.pop("signal_hints", None)
        ctx.pop("history", None)
        ctx.pop("first_observed_ms", None)
        if ctx.get("truncated"):
            warnings["truncated_turn"] += 1
        events.append(event)
    if not events:
        raise ArchiveError("archive_no_visible_turns")
    return events, warnings
