"""Cheap local capture signals for the menu and the visible Workbench.

This is a bounded sample, never an audit. No event identifiers, source names,
titles, host names or other source material leave this module.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

from context_collectors.ai_chat.web_capture import WEB_HOSTS
from context_hub.dream_runner import is_capture_privacy_paused

from .workbench_capture_recovery import capture_conditions

_RECENT = 48 * 3_600_000
_HOSTS = frozenset(host for hosts in WEB_HOSTS.values() for host in hosts)
_BLOCKED = {"accessibility_denied", "registration_failed", "center_unavailable"}


def _title_signal(db: sqlite3.Connection, end: int) -> str | None:
    """Use only the newest timestamp for a denial, and suppress ambiguous ties."""
    rows = db.execute(
        """WITH recent AS MATERIALIZED (
              SELECT t_start, CASE WHEN length(CAST(event_json AS BLOB))<=65536
                  THEN CASE WHEN json_valid(event_json) THEN event_json END END AS doc
              FROM raw_events WHERE deleted=0 AND source='window' AND kind='window_focus'
              AND t_start>=? AND t_start<? AND created_at<?
              AND (valid_until IS NULL OR (typeof(valid_until)='integer' AND valid_until>?))
              ORDER BY t_start DESC LIMIT 65
           )
           SELECT t_start, json_type(doc,'$.context'),
             CASE WHEN json_type(doc,'$.context.window_title')='text' THEN
               length(trim(json_extract(doc,'$.context.window_title'),char(9,10,13,32)))>0
             END, json_type(doc,'$.context.accessibility_trusted'),
             json_extract(doc,'$.context.window_title_status')
           FROM recent ORDER BY t_start DESC""",
        (end - _RECENT, end, end, end),
    ).fetchall()
    if not rows:
        return None
    latest = rows[0][0]
    # Never infer a transition from all-empty samples, malformed documents
    # or a run that may have been cut off in the middle of a tied group.
    if len(rows) == 65 and rows[-1][0] == latest:
        return None
    newest = [r for r in rows if r[0] == latest]
    if any(r[1] != "object" or r[2] for r in newest):
        return None
    if all(r[3] == "false" or r[4] in ("permission_denied", "access_revoked") for r in newest):
        return "blocked"
    # A readable title at the same timestamp takes priority over blanks.
    for i, (at, context, present, trust, status) in enumerate(rows):
        if context != "object" or (
            present is None
            and trust != "false"
            and status not in ("permission_denied", "access_revoked")
        ):
            break
        if present:
            if i >= 10 and rows[9][0] > at:
                return "review"
            break
    return None


def _web_setup(db: sqlite3.Connection, end: int) -> bool:
    """An optional pairing hint. Site visits alone cannot demonstrate chat activity."""
    domains = db.execute(
        """SELECT CASE WHEN length(CAST(event_json AS BLOB))<=65536
                    THEN CASE WHEN json_valid(event_json)
                    THEN json_extract(event_json,'$.context.domain') END END
           FROM raw_events WHERE deleted=0 AND source='browser' AND kind='page_visit'
           AND t_start>=? AND t_start<? AND created_at<?
           AND (valid_until IS NULL OR (typeof(valid_until)='integer' AND valid_until>?))
           ORDER BY t_start DESC LIMIT 512""",
        (end - _RECENT, end, end, end),
    )
    return any(isinstance(host, str) and host.lower() in _HOSTS for (host,) in domains)


def _recent_sync_issue(plugin: dict, end: int) -> bool:
    last = plugin.get("last_run")
    if plugin.get("enabled") is not True or not isinstance(last, dict):
        return False
    at = last.get("at_ms")
    if type(at) is not int or not end - _RECENT <= at <= end:
        return False
    installed = plugin.get("installed_at_ms") or 0
    if type(installed) is not int or installed > at:
        return False
    if last.get("ok") is False:
        # Keep a single transient failure on the detail page only.
        failures = last.get("consecutive_failures")
        return type(failures) is int and failures >= 2
    scan = last.get("capture_health")
    if not isinstance(scan, dict):
        return False
    first, complete = scan.get("first_incomplete_ms"), scan.get("last_complete_ms", 0)
    return type(first) is int and type(complete) is int and 0 <= complete < first <= at


def summary(path: Path, end: int, plugins: list[dict]) -> dict[str, int | bool]:
    empty = {"as_of_ms": end, "paused": True, "blocked": 0, "review": 0, "setup": 0}
    if is_capture_privacy_paused(path.parent, read_only=True):
        return empty
    conditions = capture_conditions(path.parent, plugins, end)
    if "unavailable" in (conditions["web"], conditions["window"]):
        raise ValueError("Capture configuration unavailable")
    blocked = sum(item["state"] in _BLOCKED for item in conditions["notifications"])
    review = sum(_recent_sync_issue(plugin, end) for plugin in plugins)
    setup = 0
    deadline = time.monotonic() + 0.6
    with closing(
        sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.15)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1_000)
        db.execute("BEGIN")
        if conditions["window"] == "enabled":
            signal = _title_signal(db, end)
            blocked += signal == "blocked"
            review += signal == "review"
        if conditions["web"] == "unpaired" and conditions["browser"] == "enabled":
            setup = int(_web_setup(db, end))
    if is_capture_privacy_paused(path.parent, read_only=True):
        return empty
    return {"as_of_ms": end, "paused": False, "blocked": blocked, "review": review, "setup": setup}
