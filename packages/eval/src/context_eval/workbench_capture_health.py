"""Bounded, local-owner observations. No polling, source discovery or raw payloads."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Event
from typing import Any

from context_collectors.ai_chat.web_capture import WEB_HOSTS
from context_collectors.capture_conversations import PROVIDERS
from context_collectors.registry import list_channel_specs

from .plugin_manager import capture_counters
from .workbench_capture_intervals import HISTORY_DAYS, TITLE_THRESHOLD, CaptureIntervals
from .workbench_capture_recovery import capture_conditions

DAY = 86_400_000
# Fixed product concepts only. A connector may put arbitrary private strings in its kind.
_KINDS = frozenset(
    [
        "page_visit",
        "page_read",
        "reading_progress",
        "feed_view",
        "search_query",
        "bookmark",
        "notification_message",
        "visible_message",
        "transcript_segment",
        "window_focus",
        "calendar_event",
        "reminder",
        "task",
        "note",
        "commit",
        "issue",
        "pull_request",
        "workflow_run",
        "release",
        "chat_turn",
        "copy",
        "email",
        "message",
        "meeting_record",
        "cloud_doc",
        "wiki_node",
        "star",
        "agent_memory_quote",
        "link_follow",
        "excerpt",
        "feed_reaction",
        "moment_post",
        "article_read",
        "document",
    ]
)
_PROVIDERS = {key.replace("_", "-"): key for key in PROVIDERS}
_PROVIDERS.update({key: key for key in WEB_HOSTS})
_PROVIDERS.update({"gemini": "gemini_cli", "deepseek-harness": "deepseek"})


def _syncs(plugins: list[dict]) -> list[dict]:
    result = []
    for plugin in plugins:
        last = plugin.get("last_run") or {}
        times = {
            key: last[key]
            for key in ("at_ms", "first_failure_at_ms", "last_success_at_ms")
            if type(last.get(key)) is int and 0 < last[key] < 2**53
        }
        result.append(
            {
                "source": plugin["source_namespace"],
                "enabled": plugin.get("enabled") is True,
                "ok": last.get("ok") if type(last.get("ok")) is bool else None,
                **times,
                "scan": capture_counters(last.get("capture_health")),
            }
        )
    return result


def _web_activity(db: sqlite3.Connection, start: int, end: int, channels: list[dict]) -> list[dict]:
    """Compare two different signals, never a ratio. Never return domains or URLs."""
    turns = {
        r["provider"]: r["count_30d"]
        for r in channels
        if r["kind"] == "chat_turn" and r["provider"] in WEB_HOSTS
    }
    hosts = {hostname: provider for provider, names in WEB_HOSTS.items() for hostname in names}
    visits = dict.fromkeys(WEB_HOSTS, 0)
    for (domain,) in db.execute(
        """SELECT CASE WHEN json_valid(event_json) THEN json_extract(event_json,'$.context.domain') END
           FROM raw_events WHERE deleted=0 AND source='browser' AND kind='page_visit'
           AND t_start>=? AND t_start<? AND created_at<?""",
        (start, end, end),
    ):
        if isinstance(domain, str) and (provider := hosts.get(domain.lower())):
            visits[provider] += 1
    return [
        {"provider": key, "visits": n, "turns": turns.get(key, 0)}
        for key, n in visits.items()
        if n or key in turns
    ]


def _bookmark_devices(db: sqlite3.Connection, end: int) -> dict[str, Any] | None:
    """Compare two fields of one live receipt, never infer device ownership or coverage.

    Bookmarks may be years older than their first sync. This inventory has no
    start date. Bound JSON work independently of the rolling event chart.
    """
    limit = 20_000
    counts = {"checked": 0, "agree": 0, "different": 0, "unverified": 0}
    rows = db.execute(
        """WITH candidates AS MATERIALIZED (
               SELECT rowid AS pos FROM raw_events
               WHERE source='browser' AND kind='bookmark' AND deleted=0
                   AND created_at<? AND t_start<? AND (valid_until IS NULL OR valid_until>?)
               LIMIT ?
           )
           SELECT CASE
               WHEN length(CAST(event_json AS BLOB))>1048576 OR NOT json_valid(event_json)
                   THEN NULL
               WHEN json_type(event_json,'$.device_id')='text'
                   AND length(trim(json_extract(event_json,'$.device_id')))>0
                   AND typeof(device_id)='text' AND length(trim(device_id))>0
                   AND json_extract(event_json,'$.source')=source
                   AND json_extract(event_json,'$.kind')=kind
                   AND json_extract(event_json,'$.id')=id
                   AND json_extract(event_json,'$.provenance.connector')=connector
                   AND json_extract(event_json,'$.provenance.source_id')=source_id
                   AND json_extract(event_json,'$.t_start')=t_start
               THEN json_extract(event_json,'$.device_id')=device_id END
           FROM candidates CROSS JOIN raw_events AS r ON r.rowid=candidates.pos""",
        (end, end, end, limit + 1),
    )
    for (same,) in rows:
        if counts["checked"] == limit:
            return {"limit_exceeded": True}
        counts["checked"] += 1
        counts["unverified" if same is None else "agree" if same else "different"] += 1
    return counts if counts["checked"] else None


def _titles(
    db: sqlite3.Connection, start: int, end: int, intervals: CaptureIntervals
) -> dict[str, Any]:
    """A run starts at the first empty sample *after* the most recent good timestamp."""
    rows = db.execute(
        """WITH sample AS (
            SELECT t_start, valid_until, CASE WHEN json_valid(event_json) THEN event_json END AS doc
            FROM raw_events WHERE source='window' AND kind='window_focus' AND deleted=0
            AND t_start>=? AND t_start<? AND created_at<?
        )
        SELECT t_start,
            CASE WHEN json_type(doc,'$.context.window_title')='text'
                THEN length(trim(json_extract(doc,'$.context.window_title'),char(9,10,13,32)))>0
                ELSE 0 END AS readable,
            json_type(doc,'$.context.accessibility_trusted') AS permission, doc IS NULL,
            json_extract(doc,'$.context.window_title_status') AS status,
            valid_until IS NULL OR (typeof(valid_until)='integer' AND valid_until>?),
            json_type(doc,'$.context.window_title')='text'
        FROM sample ORDER BY t_start, readable DESC, permission, status""",
        (start, end, end, end),
    )
    good = missing = denied = malformed = 0
    last_good = first_blank = None
    trusted = None
    latest_permission = last_trust_ms = denied_since = last_failure = None
    for timestamp, present, permission, invalid, detail, active, has_title_field in rows:
        if invalid:
            malformed += 1
            continue
        if not present and detail in ("permission_denied", "access_revoked"):
            permission = "false"
        if active and (has_title_field or permission == "false"):
            intervals.title(timestamp, bool(present), permission == "false")
        # Do not turn an unordered tie with a readable title into a new denial.
        if not present and timestamp == last_good:
            continue
        last_failure = (
            detail
            if detail
            in (
                "permission_denied",
                "access_revoked",
                "window_unavailable",
                "title_unavailable",
                "empty",
                "pending",
            )
            else None
        )
        if permission in ("true", "false"):
            latest_permission = permission == "true"
            last_trust_ms = timestamp
            denied_since = None if latest_permission else (denied_since or timestamp)
        if present:
            # An older denial must not override later titles from a collector
            # that omits explicit permission telemetry.
            if permission != "true":
                latest_permission = last_trust_ms = denied_since = None
            last_failure = None
            good += 1
            last_good = timestamp
            first_blank = trusted = None
            missing = denied = 0
        else:
            first_blank = first_blank or timestamp
            missing += 1
            if permission in ("true", "false"):
                trusted = permission == "true"
                denied += int(not trusted)
    return {
        "present": good,
        "latest_permission": latest_permission,
        "last_trust_ms": last_trust_ms,
        "denied_since_ms": denied_since,
        "last_failure": last_failure,
        "last_good_ms": last_good,
        "empty_run": missing,
        "first_empty_ms": first_blank,
        "denied_in_run": denied,
        "last_trusted": trusted,
        "invalid_json": malformed,
    }


def _channels(
    db: sqlite3.Connection, start: int, end: int, sources: set[str], intervals: CaptureIntervals
) -> list[dict[str, Any]]:
    # Collect rowids from the partial time index and visit in physical order. Avoid
    # random reads of large payloads when multiple historical imports are interleaved.
    # Keep imported archives separate from evidence of a working browser connection.
    # Group expired samples separately to preserve chart totals without letting
    # them establish a historical baseline, a peer signal or a recovery.
    web_connectors = tuple("chat-history/" + name for name in WEB_HOSTS)
    marks = ",".join("?" for _ in web_connectors)
    buckets = db.execute(
        f"""WITH sample AS MATERIALIZED (
               SELECT rowid AS pos FROM raw_events WHERE deleted=0 AND t_start>=? AND t_start<?
               ORDER BY rowid
           ), events AS (
               SELECT source,kind,connector,t_start,created_at,valid_until,
                   CASE WHEN source='ai_chat' AND kind='chat_turn' AND connector IN ({marks})
                       THEN CASE WHEN json_valid(event_json)
                           THEN CASE WHEN json_extract(event_json,'$.context.capture_method')='web_dom'
                                    AND json_type(event_json,'$.context.history')='false'
                                THEN coalesce(json_extract(event_json,'$.context.observed_at_ms'),0)
                           END
                       END
                   END AS live_at
               FROM sample CROSS JOIN raw_events AS raw ON raw.rowid=sample.pos WHERE created_at<?
           )
           SELECT source, kind, CASE WHEN source='ai_chat' THEN connector ELSE '' END,
               CAST((t_start-?)/86400000 AS INTEGER),
               valid_until IS NULL OR (typeof(valid_until)='integer' AND valid_until>?),
               count(*), min(t_start), max(t_start), max(created_at), count(live_at),
               max(live_at) FILTER (WHERE typeof(live_at)='integer' AND live_at>=? AND live_at<?)
           FROM events GROUP BY 1,2,3,4,5""",
        (start, end, *web_connectors, end, start, end, start, end),
    )
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for bucket in buckets:
        source, kind, connector, index, active, count, first, latest, written, live, seen = bucket
        source = source if source in sources else "other"
        kind = kind if kind in _KINDS else "other"
        provider = ""
        if isinstance(connector, str) and connector.startswith("chat-history/"):
            provider = _PROVIDERS.get(connector.removeprefix("chat-history/"), "")
        key = source, kind, provider
        if key not in grouped:
            if len(grouped) >= 512:
                raise ValueError("Too many groups")
            grouped[key] = {
                "source": source,
                "kind": kind,
                "provider": provider,
                "days": [0] * HISTORY_DAYS,
                "last_event_ms": 0,
                "last_write_ms": 0,
            }
        if active:
            intervals.bucket(source, kind, index, first, latest, count)
        row = grouped[key]
        if provider in WEB_HOSTS and kind == "chat_turn":
            row["live_turns"] = row.get("live_turns", 0) + live
            if seen:
                row["last_live_ms"] = max(row.get("last_live_ms", 0), seen)
        row["days"][index] += count
        row["last_event_ms"] = max(row["last_event_ms"], latest)
        row["last_write_ms"] = max(row["last_write_ms"], written)
    result = list(grouped.values())
    active = {(row["source"], row["kind"]) for row in result if sum(row["days"][-2:])}
    peers = {
        "notification_message": "visible_message",
        "visible_message": "notification_message",
        "page_read": "page_visit",
    }
    for row in result:
        days = row["days"]
        row.update(count_30d=sum(days), count_7d=sum(days[-7:]), count_48h=sum(days[-2:]))
        row["status"] = "observed" if row["count_48h"] else "quiet"
        if row["kind"] == "window_focus" and row["source"] == "window":
            title = row["title"] = _titles(db, start, end, intervals)
            if title["empty_run"] >= TITLE_THRESHOLD:
                row["status"] = "title_gap" if title["last_good_ms"] else "no_title_baseline"
        # Inactivity by itself is never evidence of lost events. Compare only related streams.
        if (
            row["source"] != "other"
            and row["status"] == "quiet"
            and sum(n > 0 for n in days[:-2]) >= 3
            and (row["source"], peers.get(row["kind"])) in active
        ):
            row["status"] = "check_gap"
    return sorted(result, key=lambda r: (-r["count_30d"], r["source"], r["kind"], r["provider"]))


def snapshot(
    path: Path, end: int, *, plugins: list[dict] | None = None, stopped: Event | None = None
) -> dict[str, Any]:
    """Separate when an event happened from when a row was inserted, in one snapshot."""
    deadline = time.monotonic() + 20
    start = end - HISTORY_DAYS * DAY
    syncs = _syncs(plugins or [])
    sources = {s["source"] for s in list_channel_specs()} | {"notes.manual", "actions.local"}
    sources.update(row["source"] for row in syncs)

    def stop() -> int:
        return int(time.monotonic() >= deadline or bool(stopped and stopped.is_set()))

    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.set_progress_handler(stop, 10_000)
        db.execute("BEGIN")
        intervals = CaptureIntervals()
        channels = _channels(db, start, end, sources, intervals)
        written, older, future = db.execute(
            """SELECT count(*), count(*) FILTER (WHERE t_start<?), count(*) FILTER (WHERE t_start>=?)
               FROM raw_events WHERE deleted=0 AND created_at>=? AND created_at<?""",
            (start, end, end - 2 * DAY, end),
        ).fetchone()
        return {
            "as_of_ms": end,
            "channels": channels,
            **intervals.report(),
            "recovery": capture_conditions(path.parent, plugins or [], end),
            "syncs": syncs,
            "bookmark_devices": _bookmark_devices(db, end),
            "web": _web_activity(db, start, end, channels),
            "writes_48h": written,
            "older_than_30d": older,
            "future": future,
        }
