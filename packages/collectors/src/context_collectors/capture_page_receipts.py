"""Local aggregate check of MV3 reading receipts against the same visit's page snapshot.

Reading progress is optional and includes feeds. Its dwell time is known, but
the actual extraction threshold and the user's per-visit settings are not.
Never use history visits, display URLs, titles or wall-clock proximity to fill
these gaps. A DOM snapshot is evidence of delivery, not proof of every word.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from context_hub.context_changes import digest
from context_hub.models import now_ms

OUTCOMES = (
    "withdrawn", "expired", "unverified", "page_empty", "preview", "dom_snapshot", "dom_truncated",
    "indirect", "no_page_under_10s", "no_page_10_to_30s", "no_page_30s_plus",
)
# A separate, overlapping breakdown only for verifiable foreground
# observations. Do not infer an upstream total or count a preview as a page.
LONG_OUTCOMES = ("page_empty", "preview", "dom_snapshot", "dom_truncated", "indirect")
_SCOPE = ("profile_ref", "visit_id", "page_ref", "tab_ref", "document_ref")
_DIRECT = ("dom", "native_document", "embedded_markdown")
_INDIRECT = ("alternate_markdown", "metadata", "json_ld")

# The latest projection contains one record per source_id. Check the peer even
# outside the requested window so an inconsistent start time is not a missing
# page. Only project metadata into Python, never the event or page contents.
_RECEIPTS = """
SELECT r.kind, r.source_id, r.deleted, r.valid_until, r.t_start, r.device_id,
       CASE WHEN r.deleted=0 AND (r.valid_until IS NULL OR r.valid_until>?1) AND json_valid(r.event_json)
            THEN json_extract(r.event_json, '$.context') END,
       p.kind, p.deleted, p.valid_until, p.t_start, p.device_id, p.body_char_len,
       CASE WHEN p.deleted=0 AND (p.valid_until IS NULL OR p.valid_until>?1) AND json_valid(p.event_json)
            THEN json_extract(p.event_json, '$.context') END
FROM raw_events r LEFT JOIN raw_events p ON p.source='browser' AND p.connector='browser-mv3'
 AND p.source_id=CASE WHEN r.kind='reading_progress' THEN substr(r.source_id,1,length(r.source_id)-8)
                      ELSE r.source_id || '#reading' END
WHERE r.source='browser' AND r.connector='browser-mv3' AND r.t_start BETWEEN ?2 AND ?3
 AND (r.kind='reading_progress' OR (r.kind='page_read' AND p.source_id IS NULL AND r.deleted=0))
"""


def _context(value: Any) -> dict:
    if not isinstance(value, str):
        return {}
    try:
        ctx = json.loads(value)
    except (ValueError, RecursionError):
        return {}
    return ctx if isinstance(ctx, dict) and ctx.get("capture_method") == "mv3" else {}


def _withdrawn(db: sqlite3.Connection, source_id: str) -> bool:
    # After an L0 rebuild an erased row can exist only as a receipt.
    key = digest("browser", "browser-mv3", source_id)
    return db.execute("SELECT 1 FROM replay_tombstones WHERE key=?", (key,)).fetchone() is not None


def _snapshot(ctx: dict, size: int) -> str:
    source = ctx.get("content_source")
    if not size:
        return "page_empty"
    if "capture_stage" in ctx:
        return "preview" if (ctx["capture_stage"] == "preview" and source == "dom"
                             and ctx.get("truncated") is True) else "unverified"
    if source in _INDIRECT:
        return "indirect"
    if source not in _DIRECT or type(ctx.get("truncated")) is not bool:
        return "unverified"
    return "dom_truncated" if ctx["truncated"] else "dom_snapshot"


def compare(db: sqlite3.Connection, start: int, end: int) -> dict[str, int]:
    """Count current index receipts with t_start in [start, end], in milliseconds.

    Caller applies the owner's pause and channel gates and supplies its read-only
    index snapshot. The first-level outcomes partition progress_visits. An
    independent, bounded article estimate is a lead, not a gate or denominator.
    Pages without progress include cases where progress was disabled.
    """
    counts = dict.fromkeys((*OUTCOMES, "progress_visits", "pages_without_progress",
                            "long_article_estimates", "long_estimates_without_page"), 0)
    counts.update(dict.fromkeys(("long_progress_visits", *(f"long_{k}" for k in LONG_OUTCOMES)), 0))
    now = now_ms()
    for (kind, sid, removed, expiry, at, device, raw,
         peer, deleted, until, peer_at, peer_device, size, other) in db.execute(_RECEIPTS, (now, start, end)):
        if kind == "page_read":
            if (expiry is None or expiry > now) and not (_withdrawn(db, sid) or _withdrawn(db, sid + "#reading")):
                counts["pages_without_progress"] += 1
            continue
        counts["progress_visits"] += 1
        ctx = _context(raw)
        dwell = ctx.get("dwell_ms")
        parent = sid.removesuffix("#reading")
        if removed or deleted or _withdrawn(db, sid) or _withdrawn(db, parent):
            outcome = "withdrawn"
        elif any(t is not None and t <= now for t in (expiry, until)):
            outcome = "expired"
        elif (sid != parent + "#reading" or ctx.get("parent_source_id") != parent
              or parent != f"mv3:{ctx.get('visit_id')}" or type(dwell) is not int or dwell < 0
              or ctx.get("duration_source") != "foreground"
              or any(not isinstance(ctx.get(k), str) or not ctx[k] for k in _SCOPE[:3])):
            outcome = "unverified"
        elif peer is None:
            outcome = ("no_page_under_10s" if dwell < 10_000 else
                       "no_page_10_to_30s" if dwell < 30_000 else "no_page_30s_plus")
        else:
            page = _context(other)
            if (peer != "page_read" or device != peer_device or at != peer_at
                    or any(ctx.get(k) != page.get(k) for k in _SCOPE)):
                outcome = "unverified"
            else:
                outcome = _snapshot(page, size)
        counts[outcome] += 1
        if outcome in ("withdrawn", "expired", "unverified"):
            continue
        if dwell < 30_000:
            continue
        counts["long_progress_visits"] += 1
        if outcome in LONG_OUTCOMES:
            counts[f"long_{outcome}"] += 1
        estimate = ctx.get("article_estimate")
        if isinstance(estimate, dict) and any(
            type(estimate.get(k)) is int and estimate[k] > 0 for k in ("han_chars", "latin_words")
        ):
            counts["long_article_estimates"] += 1
            counts["long_estimates_without_page"] += int(peer is None)
    return counts
