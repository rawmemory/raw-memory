"""Selected-channel evidence for a closed time window. No sync, repair, unlock or export."""

from __future__ import annotations

import re
import sqlite3
import time
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

from context_hub.cloud_files import safe_directory

from . import capture_audit as audit
from . import capture_bookmarks, capture_codex_files, capture_fields, capture_messages
from .browser import load_browser_config
from .capture_browser_gaps import GAP_HINTS
from .capture_conversations import (
    _ALIASES,
    CONFLICT_FIELDS,
    INDEX_ONLY_BUCKETS,
    PROVIDERS,
    verify_index_only_counts,
)
from .registry import load_builtin_modules_config

_COMPARABLE = {
    "browser": "visit_evidence",
    "ai_chat": "chat_turn",
    "clipboard": "retained_clipboard_key",
    "voice": "inbox_transcript_receipt",
}
_INDEX = {"window": "window", "calendar": "calendar.local", "notes": "notes.obsidian", "github": "dev.github"}
# Explicit inventory-only exceptions for the reserved calendar prefix.
# Adding an installed plugin or a bundled source cannot extend this set.
_CALENDAR_PLUGIN_SOURCES = frozenset({"calendar.lark"})
CHANNELS = (*_COMPARABLE, *_INDEX, "im", "plugins")
_KINDS = {
    "ai_chat": ("chat_turn",),
    "browser": ("page_visit", "search_query", "bookmark", "bookmark_change", "page_activity",
                "page_read", "page_pin", "excerpt"),
    "window": ("window_focus",),
    "voice": ("transcript_segment",),
    "clipboard": ("copy",),
    "calendar": ("calendar_event", "reminder"),
    "notes": ("note",),
    "github": ("pull_request", "issue", "commit"),
    "im": ("message", "message_recall"),
}
_FIELDS = (
    "compared", *audit._INCOMPLETE, *CONFLICT_FIELDS, "grouped_visits", "long_unmatched", "subagent", "reused_steps",
    "profiles", "distinct_visits", "any_matched_visits", "fully_matched_visits", "filtered_short",
    "owner_unmatched", "subagent_unmatched", "fully_matched",
    "role_matched", "body_matched", "time_matched", "order_compared", "order_matched",
    "missing_inbox", "no_transcript", "legacy_without_text",
    "manifest_age_minutes", "chunks", "filtered", "retained", "files",
    *capture_codex_files.FIELDS,
    "unsafe_or_unavailable_database", "permission_denied", "sqlite_read_error", "snapshot_io_error",
    "unsupported_history", "compressed_replacement_candidates", *INDEX_ONLY_BUCKETS,
)


def _numbers(raw: dict, fields: tuple[str, ...]) -> dict[str, int]:
    if not isinstance(raw, dict):
        raise ValueError
    values = {k: raw[k] for k in fields if k in raw}
    if any(type(v) is not int or not 0 <= v < 2**53 for v in values.values()):
        raise ValueError
    return values


def _counts(raw: dict) -> dict[str, int]:
    counts = _numbers(raw, audit._BUCKETS)
    if counts["eligible"] != sum(counts[k] for k in audit._BUCKETS[1:]):
        raise ValueError
    return counts


def _history_review(raw: dict, counts: dict, hints: dict, origins: dict) -> dict:
    """Derived, fixed labels only. A current source comparison never authorizes replay."""
    legacy = _numbers(raw["legacy_day_by_current_source"], tuple(origins))
    searches = hints["search_query"]
    if (
        len(legacy) != len(origins)
        or sum(legacy.values()) != searches["legacy_day_with_page"]
        or any(legacy[k] > row["time_only"] + row["unmatched"] for k, row in origins.items())
    ):
        raise ValueError
    total = counts["time_only"] + counts["unmatched"]
    if not total:
        return {}
    review: dict = {"review_only": total, "automatic_replay": False}
    if searches["legacy_day_with_page"]:
        review["legacy_day_with_page"] = {
            "by_current_source": legacy,
            "observed": ["same_day_term", "page_at_visit"],
            "unproven": ["search_at_visit", "original_search_permission", "unchanged_capture_policy"],
        }
    if hints["page_visit"]["possible_short_revisit"]:
        review["possible_short_revisit"] = {"unproven": ["visit_count_at_capture"]}
    if searches["changed_search_source"]:
        review["changed_search_source"] = {"unproven": ["same_search_source"]}
    if counts["time_only"]:
        review["time_only"] = {"unproven": ["same_visit_receipt"]}
    return {"history_review": review}


def _projection(raw: dict, source: str, provider: str | None, start: int, end: int) -> dict:
    """Closed schema. Do not pass through paths, free text, identifiers or unknown keys."""
    if (raw.get("collector") != source or raw.get("since_ms") != start or raw.get("through_ms") != end):
        raise ValueError
    status = raw["status"]
    if status in ("archive_unavailable", "disabled_or_paused", "comparison_failed"):
        return {"status": status}
    if status not in ("compared", "partial", "no_comparable_source") or raw.get("provider") != provider:
        raise ValueError
    stats = _numbers(raw["sources"], _FIELDS)
    counts = _counts(raw["counts"])
    if bool(stats["compared"]) != (status != "no_comparable_source"):
        raise ValueError
    if not stats["compared"] and counts["eligible"]:
        raise ValueError
    matched = counts["matched"]
    extra = {}
    if source == "browser":
        kinds = {kind: _counts(raw["by_kind"][kind]) for kind in ("page_visit", "search_query")}
        if (any(sum(row[k] for row in kinds.values()) != counts[k] for k in audit._BUCKETS)
                or stats["compared"] > stats["profiles"]
                or stats["distinct_visits"] < max(row["eligible"] for row in kinds.values())
                or not max(row["matched"] for row in kinds.values()) <= stats["any_matched_visits"] <= matched
                or not stats["fully_matched_visits"] <= stats["any_matched_visits"]
                <= stats["distinct_visits"] <= counts["eligible"]):
            raise ValueError
        extra["by_kind"] = kinds
        hints = {kind: _numbers(raw["gap_hints"][kind], names) for kind, names in GAP_HINTS.items()}
        if any(len(hints[k]) != len(GAP_HINTS[k])
               or sum(hints[k].values()) != kinds[k]["time_only"] + kinds[k]["unmatched"] for k in kinds):
            raise ValueError
        extra["gap_hints"] = hints
        origins = {name: _counts(raw["by_search_source"][name])
                   for name in ("url", "keyword_search_terms", "content_annotations")}
        if any(sum(row[k] for row in origins.values()) != kinds["search_query"][k] for k in audit._BUCKETS):
            raise ValueError
        extra["by_search_source"] = origins
        extra.update(_history_review(raw, counts, hints, origins))
        if "bookmark_snapshot" in raw:
            current = _numbers(raw["bookmark_snapshot"], capture_bookmarks.FIELDS)
            if (len(current) != len(capture_bookmarks.FIELDS)
                    or sum(current[k] for k in capture_bookmarks.ITEMS) != current["items"]
                    or current["device_id_only"] > current["unverified"]
                    or not current["compared_profiles"] and current["items"]
                    or sum(current[k] for k in capture_bookmarks.FIELDS[:3]) > stats["profiles"]):
                raise ValueError
            # Checkpoint dates are observation times. Never count them as
            # original bookmark additions inside the requested visit window.
            extra["bookmark_snapshot"] = current
            if status == "compared" and (
                not current["compared_profiles"] or current["unavailable_profiles"] or current["changed_profiles"]
                or current["pending"] or current["missing"] or current["unverified"]
            ):
                status = "partial"
    if source == "ai_chat":
        verify_index_only_counts(stats)
        if provider == "codex" and "active_files" in stats and (
            stats["active_files"] + stats["archived_files"] != stats["files"]
            or stats["compressed_files"] > stats["files"]
            or stats.get("compressed_replacement_candidates", 0) != sum(stats.get(k, 0) for k in (
                "compressed_matching_cursors", "compressed_changed_cursors", "compressed_unverified_cursors",
            ))
        ):
            raise ValueError
        parts = [stats[k] for k in ("role_matched", "time_matched", "body_matched")]
        if (not sum(parts) - 2 * matched <= stats["fully_matched"] <= min(parts) <= max(parts) <= matched
                or stats["compared"] > stats["files"]
                or not stats["order_matched"] <= stats["order_compared"] <= matched):
            raise ValueError
    if source == "clipboard" and (stats["compared"] > stats["chunks"] or stats["retained"] != counts["eligible"]):
        raise ValueError
    if source == "voice" and stats["compared"] > stats["files"]:
        raise ValueError
    unit = ("archive_message_identity" if source == "im" else
            "codex_turn" if provider == "codex" else _COMPARABLE[source])
    if raw["unit"] != unit:
        raise ValueError
    remaining = counts["eligible"] - counts["deleted"]
    if status == "compared":
        if any(stats.get(k) for k in (*audit._INCOMPLETE, "no_transcript", "missing_inbox")):
            status = "partial"
        elif not remaining:
            status = "withdrawn_only" if counts["deleted"] else "no_eligible_evidence"
        elif (matched != remaining or stats.get("fully_matched", matched) != matched
              or stats.get("order_matched") != stats.get("order_compared")):
            status = "gaps"
        elif source == "ai_chat" and stats["order_compared"] != matched:
            status = "partial"
        else:
            status = "observed_match"
    # No global percentage. A window can be partial even with every *observed*
    # identity accounted for. Cloud receipts are undated and stay out entirely.
    return {"status": status, "unit": unit, "counts": counts,
            "nonwithdrawn_compared": remaining, "sources": stats, **extra}


def _check_selection(root: Path, source: str) -> None:
    audit._check(root, source)
    if load_builtin_modules_config(root, read_only=True)[1]:
        raise audit._Blocked
    if source == "browser" and load_browser_config(audit.default_browser_config_path(root), read_only=True).get(
        "config_error"
    ):
        raise audit._Blocked


def _has_tracking(
    db: sqlite3.Connection, channel: str, provider: str | None, *, bookmark_snapshot: bool = False,
) -> bool:
    """No initial discovery for a channel the owner has never collected."""
    collector, prefix = {
        "browser": ("browser", "browser"),
        "ai_chat": ("ai_chat", provider),
        "clipboard": ("clipcontext", "manifest"),
        "voice": ("audio", "inbox"),
    }[channel]
    if channel == "browser" and bookmark_snapshot and db.execute(
        "SELECT 1 FROM collector_checkpoints WHERE collector='browser' "
        "AND source_key GLOB 'browser_bookmarks:*' LIMIT 1"
    ).fetchone():
        return True
    return db.execute(
        "SELECT 1 FROM collector_checkpoints WHERE collector=? AND source_key GLOB ? LIMIT 1",
        (collector, f"{prefix}:*"),
    ).fetchone() is not None


def _inventory(db: sqlite3.Connection, channel: str, source: str, provider: str | None,
               start: int, end: int, daily: bool) -> dict:
    # Avoid inspecting event bodies, arbitrary connector names or user-provided metadata.
    where, args = "source=?", [source]
    if channel == "im":
        where, args = "(source='chat' OR source GLOB 'im.*' OR connector GLOB 'chat-for-agent/*')", []
    if provider:
        where += " AND kind='chat_turn' AND connector=?"
        args.append("chat-history/" + _ALIASES.get(provider, provider))
    buckets: dict[int, Counter] = {}
    by_kind = Counter()
    kinds = _KINDS.get(channel, ())
    columns = ",".join("?" for _ in kinds)
    group = f"CASE WHEN kind IN ({columns}) THEN kind ELSE 'other' END" if kinds else "'other'"
    now = time.time_ns() // 1_000_000
    for day, kind, total, active, withdrawn, expired in db.execute(
        f"""SELECT t_start / ?, {group}, COUNT(*),
                   SUM(deleted=0 AND (valid_until IS NULL OR valid_until>?)),
                   SUM(deleted=1), SUM(deleted=0 AND valid_until IS NOT NULL AND valid_until<=?)
              FROM raw_events WHERE t_start BETWEEN ? AND ? AND {where}
              GROUP BY 1,2 ORDER BY 1,2""",
        (audit.DAY, *kinds, now, now, start, end, *args),
    ):
        if (type(day) is not int or kind not in (*kinds, "other") or active + withdrawn + expired != total):
            raise ValueError
        if active:
            by_kind[kind] += active
        buckets.setdefault(day, Counter()).update(active=active, withdrawn=withdrawn, expired=expired)
    active_days = [day for day, bucket in buckets.items() if bucket["active"]]
    first, last = start // audit.DAY, end // audit.DAY
    # Empty UTC dates are a signal to investigate. They may be rest days.
    longest = max(b - a - 1 for a, b in zip([first - 1, *active_days], [*active_days, last + 1], strict=True))
    result = {"active": sum(by_kind.values()), "active_by_kind": dict(by_kind),
              "withdrawn": sum(b["withdrawn"] for b in buckets.values()),
              "expired": sum(b["expired"] for b in buckets.values()),
              "utc_days_with_active_events": len(active_days), "utc_days_in_window": last - first + 1,
              "longest_empty_run_utc_days": longest}
    if daily:
        result["nonempty_utc_dates"] = [{"day_start_ms": day * audit.DAY, **b} for day, b in buckets.items()]
    return result


def _selections(channels: Iterable[str], providers: Iterable[str], plugin_sources: Iterable[str]):
    channels, providers, plugins = (tuple(dict.fromkeys(items)) for items in (channels, providers, plugin_sources))
    if (not channels or not set(channels) <= set(CHANNELS) or not set(providers) <= set(PROVIDERS)
            or ("ai_chat" in channels) != bool(providers) or ("plugins" in channels) != bool(plugins)):
        raise ValueError
    for channel in channels:
        if channel == "ai_chat":
            for provider in providers:
                yield channel, channel, provider, None
        elif channel == "plugins":
            for slot, namespace in enumerate(plugins, 1):
                reserved = namespace.partition(".")[0] in {"vault", *_COMPARABLE, *_INDEX}
                if (len(namespace) > 100 or not re.fullmatch(r"[a-z][a-z0-9_]*(\.[a-z0-9_]+)*", namespace)
                        or (reserved and namespace not in _CALENDAR_PLUGIN_SOURCES)
                        or namespace in _INDEX.values()):
                    raise ValueError
                yield channel, namespace, None, slot
        else:
            yield channel, _INDEX.get(channel, channel), None, None


def report(root: Path, channels: Iterable[str], *, providers: Iterable[str] = (),
           plugin_sources: Iterable[str] = (), compare: bool = False, daily: bool = False,
           im_archive: Path | None = None, bookmark_snapshot: bool = False,
           since_ms: int, through_ms: int, fields: bool = False) -> dict:
    if (type(since_ms) is not int or type(through_ms) is not int
            or not 0 < since_ms <= through_ms <= time.time_ns() // 1_000_000
            or through_ms - since_ms > 90 * audit.DAY):
        raise ValueError
    selections = list(_selections(channels, providers, plugin_sources))
    if fields and not (compare and any(c in capture_fields.CHANNELS for c, *_ in selections)):
        raise ValueError
    if im_archive is not None and not (compare and any(channel == "im" for channel, *_ in selections)):
        raise ValueError
    if bookmark_snapshot and not (compare and any(channel == "browser" for channel, *_ in selections)):
        raise ValueError
    result = {"since_ms": since_ms, "through_ms": through_ms}
    rows = []
    try:
        if not safe_directory(root) or not audit._available_database(root / "hub.sqlite3"):
            return {**result, "status": "archive_unavailable"}
        for channel, source, provider, slot in selections:
            row = {"channel": channel}
            if provider:
                row["provider"] = provider
            if slot:
                row["slot"] = slot
            rows.append(row)
            try:
                _check_selection(root, source)
                opted_in = compare and channel in _COMPARABLE
                with audit._read_index(root) as db:
                    snapshot = _inventory(db, channel, source, provider, since_ms, through_ms, daily)
                    tracked = opted_in and _has_tracking(db, channel, provider, bookmark_snapshot=bookmark_snapshot)
                if tracked or (channel == "im" and im_archive is not None):
                    if channel == "im":
                        raw = capture_messages.compare(root, im_archive, since_ms, through_ms)
                    else:
                        raw = audit.compare_capture(
                            root, channel, provider=provider, since_ms=since_ms, through_ms=through_ms,
                            **({"bookmark_snapshot": True} if bookmark_snapshot and channel == "browser" else {}),
                        )
                        if not bookmark_snapshot:
                            raw.pop("bookmark_snapshot", None)
                    projection = _projection(raw, channel, provider, since_ms, through_ms)
                    if projection["status"] in ("disabled_or_paused", "archive_unavailable", "comparison_failed"):
                        row.update(projection)
                        continue
                    _check_selection(root, source)
                    with audit._read_index(root) as db:
                        if _inventory(db, channel, source, provider, since_ms, through_ms, daily) != snapshot:
                            row["status"] = "archive_changed"
                            continue
                    row.update(projection)
                elif opted_in:
                    row["status"] = "no_comparable_source"
                else:
                    row["status"] = "index_only"
                if fields and channel in capture_fields.CHANNELS:
                    _check_selection(root, source)
                    with audit._read_index(root) as db:
                        db.execute("BEGIN")
                        details = capture_fields.inspect(db, channel, since_ms, through_ms)
                        if _inventory(db, channel, source, provider, since_ms, through_ms, daily) != snapshot:
                            row["status"] = "archive_changed"
                            continue
                    _check_selection(root, source)
                    row["field_receipts"] = details
                row["indexed_events"] = snapshot
            except audit._Blocked:
                row["status"] = "disabled_or_paused"
            except Exception:
                row["status"] = "comparison_failed"
        # Discard earlier results if consent was withdrawn while another channel ran.
        for row, (_, source, _, _) in zip(rows, selections, strict=True):
            if row["status"] != "disabled_or_paused":
                _check_selection(root, source)
                if "bookmark_snapshot" in row and not load_browser_config(
                    audit.default_browser_config_path(root), read_only=True,
                ).get("sync_bookmarks"):
                    raise audit._Blocked
    except audit._Blocked:
        return {**result, "status": "disabled_or_paused"}
    except Exception:
        return {**result, "status": "comparison_failed"}

    statuses = {row["status"] for row in rows}
    if statuses == {"disabled_or_paused"}:
        return {**result, "status": "disabled_or_paused"}
    if not fields and statuses <= {"observed_match"}:
        status = "observed_match"
    elif statuses <= {"index_only"}:
        status = "index_only"
    elif statuses & {"comparison_failed", "archive_unavailable", "archive_changed", "disabled_or_paused"}:
        status = "unavailable"
    else:
        status = "review"
    return {**result, "status": status, "channels": rows}
