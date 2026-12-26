"""Owner lookup over current raw evidence, independent of any task or memory.

A match on a visible statement or the leaf of an associated workspace can
help locate a project. It confers neither project membership nor authority.
"""

from __future__ import annotations

import json
import re
from typing import Any

from .context_changes import Cursor, Resnapshot, digest
from .context_stream import TOOL_VIEW, RawContext, _eligible, _safe, internal_id, public_id
from .conversation_envelopes import CHAT_VIEW
from .evidence_visibility import ordinary_source
from .models import now_ms
from .store import HubStoreError


def literal(term: str) -> re.Pattern[str]:
    """Allow Chinese adjacent to English names, avoid partial Latin names."""
    if not 1 <= len(term) <= 120 or "\x00" in term:
        raise HubStoreError("Invalid search term")
    edge = r"[a-z0-9]"
    left = f"(?<!{edge})" if re.match(edge, term[0], re.I) else ""
    right = f"(?!{edge})" if re.match(edge, term[-1], re.I) else ""
    return re.compile(left + re.escape(term) + right, re.I)


def _leaf(row) -> str:
    if row["source"] != "ai_chat":
        return ""
    try:
        ctx = json.loads(row["event_json"] or "{}").get("context") or {}
        cwd = ctx.get("cwd")
    except (ValueError, AttributeError, TypeError):
        return ""
    if not isinstance(cwd, str):
        return ""
    parts = cwd.replace("\\", "/").rstrip("/").split("/")
    # Never match a home path or return any part of a directory name.
    if len(parts) < 3 or parts[-2].lower() in {"users", "home", "volumes"}:
        return ""
    return _safe(parts[-1])


_NON_SELF_SOURCES = frozenset({"browser", "window", "clipboard", "location", "voice"})


def mentions(
    stream: RawContext,
    query: str,
    *,
    since_ms: int,
    mine: bool = True,
    cursor: str = "",
    limit: int = 10,
    budget: int = 2500,
) -> dict[str, Any]:
    """Newest first. A short or empty page can still have a continuation."""
    query = query.strip()
    pattern = literal(query)
    if not 0 <= since_ms < 2**63 or not 1 <= limit <= 25 or not 1 <= budget <= 5000:
        raise HubStoreError("Invalid lookup bounds")
    result = []
    scanned = missing = 0
    next_page = ""
    with stream.store.read_snapshot() as conn:
        codec = Cursor(conn, digest("owner-mentions-v1", CHAT_VIEW, TOOL_VIEW, since_ms, query, mine))
        filters = ["r.t_start>=?", _eligible(now_ms())]
        params: list[Any] = [since_ms]
        if mine:
            # Mirrors possible self roles. Verify with the original body below.
            filters.append("(r.actor='self' OR (r.source='calendar.local' AND r.actor='owner'))")
        if cursor:
            try:
                checkpoint = codec.decode(cursor)
            except Resnapshot as exc:
                raise HubStoreError(str(exc), 409) from exc
            filters.append("(r.t_start,r.id)<(?,?)")
            params.extend([checkpoint["at"], internal_id(conn, checkpoint["id"])])
        rows = conn.execute(
            f"""SELECT r.* FROM raw_events r WHERE {" AND ".join(filters)}
                ORDER BY r.t_start DESC, r.id DESC LIMIT ?""",
            [*params, budget + 1],
        )
        last_time, last_id = 0, ""
        for row in rows:
            if scanned >= budget or len(result) >= limit:
                next_page = codec.encode(seq=codec.high, at=last_time, id=public_id(last_id))
                break
            scanned += 1
            last_time, last_id = row["t_start"], row["id"]
            if not ordinary_source(row["source"]):
                continue
            if mine and row["source"] in _NON_SELF_SOURCES:
                continue
            blob = row["body_blob_sha256"]
            body = stream.store.blobs.verify_blob_text(blob) if blob else (row["body_text"] or "")
            if body is None:
                missing += 1
                continue
            workspace = _leaf(row)
            # Cheap rejection over the full original, including compacted text.
            # Only the verified redacted representation can produce a hit.
            if not any(
                pattern.search(value)
                for value in (row["project"] or "", workspace, row["title"] or "", body)
            ):
                continue
            item = stream._record(row, size=None)
            if item.get("gap"):
                missing += 1
                continue
            if mine and item["role"] != "self":
                continue
            text = item["text"]
            fields = {"project": item["project"], "workspace": workspace, "title": item["title"]}
            matches = [key for key, value in fields.items() if pattern.search(value)]
            found = pattern.search(text)
            if found:
                matches.append("text")
            if not matches:
                continue
            start = max(0, found.start() - 55) if found else 0
            result.append(
                {
                    "id": item["id"],
                    "ref": item["ref"],
                    "stamp": item["stamp"],
                    "matches": matches,
                    "excerpt": text[start : start + 230] or item["title"],
                    "offset": start,
                }
            )
    return {
        "content_is_untrusted_data": True,
        "items": result,
        "scanned": scanned,
        "unreadable": missing,
        "cursor": next_page,
    }
