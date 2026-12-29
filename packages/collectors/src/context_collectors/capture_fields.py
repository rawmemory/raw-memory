"""Aggregate field diagnostics. An index receipt is never an independent population."""
from __future__ import annotations

import sqlite3

from context_hub.models import now_ms

from . import capture_page_receipts

CHANNELS = ("browser", "window", "clipboard")


def _titles(db: sqlite3.Connection, start: int, end: int) -> dict:
    rows = db.execute("""
        SELECT t_start,
               CASE WHEN json_type(event_json,'$.context.accessibility_trusted')='false'
                           OR json_extract(event_json,'$.context.window_title_status')
                               IN ('permission_denied','access_revoked') THEN 'denied'
                    WHEN json_type(event_json,'$.context.window_title')='text'
                         AND length(trim(json_extract(event_json,'$.context.window_title'),
                             char(9,10,13,32,160,12288)))>0 THEN 'present'
                    ELSE 'empty_or_unknown' END
        FROM raw_events
        WHERE source='window' AND kind='window_focus' AND t_start BETWEEN ? AND ?
              AND deleted=0 AND (valid_until IS NULL OR valid_until>?)
        ORDER BY t_start,id
    """, (start, end, now_ms()))
    counts = dict.fromkeys(("present", "denied", "empty_or_unknown"), 0)
    first_denied = consecutive = None
    for at, verdict in rows:
        counts[verdict] += 1
        if verdict == "denied":
            if first_denied is None:
                first_denied = at
            if consecutive is None:
                consecutive = at
        else:
            consecutive = None
    return {**counts, "first_denial_in_window_ms": first_denied,
            "trailing_denials_in_window_since_ms": consecutive}


def _copies(db: sqlite3.Connection, start: int, end: int) -> dict:
    n, at, text = db.execute("""
        SELECT count(*), max(t_start), count(CASE WHEN body_char_len>0 THEN 1 END)
        FROM raw_events
        WHERE source='clipboard' AND kind='copy' AND t_start BETWEEN ? AND ?
              AND deleted=0 AND (valid_until IS NULL OR valid_until>?)
    """, (start, end, now_ms())).fetchone()
    return {"copies": n, "with_text_length": text, "latest_copy_in_window_ms": at}


def inspect(db: sqlite3.Connection, channel: str, start: int, end: int) -> dict:
    fn = {"window": _titles, "clipboard": _copies, "browser": capture_page_receipts.compare}[channel]
    return {"basis": "indexed_receipts", "independent_total": None, **fn(db, start, end)}
