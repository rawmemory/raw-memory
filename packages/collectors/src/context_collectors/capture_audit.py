"""Offline upstream comparison. No collector sync, sink, Hub initialization or fetch.

This compares source identities and normalized fingerprints. An unmatched identity is a
lead for investigation, not proof that a collector lost data. In particular the
owner may have excluded it or enabled the channel part way through the window.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import Event
from typing import Any

from .ai_chat import AIChatCollector
from .ai_chat.parsers import parse_codex_file
from .browser import BrowserHistoryCollector, _chromium_page_id, _db_freshness_signature, _scope_events, _scoped_id
from .registry import is_builtin_module_enabled
from .runtime import default_device_id, is_privacy_paused

DAY = 86_400_000
MAX_VISITS = 50_000
_BUCKETS = ("eligible", "matched", "deleted", "time_only", "unmatched")


class _Blocked(Exception):
    """Drop all counts if the owner pauses mid-comparison."""


_stop: ContextVar[Event | None] = ContextVar("source_comparison_stop", default=None)


@contextmanager
def stop_comparison_on(event: Event) -> Iterator[None]:
    """Bind cancellation to just this local comparison, never to a shared worker."""
    token = _stop.set(event)
    try:
        yield
    finally:
        _stop.reset(token)


def _check(root: Path, source: str) -> None:
    stop = _stop.get()
    if stop is not None and stop.is_set():
        raise _Blocked
    if is_privacy_paused(root) or not is_builtin_module_enabled(root, source):
        raise _Blocked


def _has_symlink(path: Path, suffixes: tuple[str, ...] = ("",)) -> bool:
    return any(Path(f"{path}{suffix}").is_symlink() for suffix in suffixes)


def _counts() -> Counter:
    return Counter({name: 0 for name in _BUCKETS})


def _record(counts: Counter, deleted: int | None, time_only: bool) -> str:
    result = (
        ("deleted" if deleted else "matched")
        if deleted is not None else ("time_only" if time_only else "unmatched")
    )
    counts["eligible"] += 1
    counts[result] += 1
    return result


def _position(db: sqlite3.Connection, channel: str, key: str) -> sqlite3.Row | None:
    return db.execute(
        """SELECT inode,file_size,mtime_ns,byte_offset,cursor_json FROM collector_checkpoints
           WHERE collector=? AND source_key=?""", (channel, key),
    ).fetchone()


def _same_file(item: tuple[int, int, int, Path]) -> bool:
    mtime, inode, size, path = item
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(st.st_mode) and (mtime, inode, size) == (st.st_mtime_ns, st.st_ino, st.st_size)


def _inspect_file(item: tuple[int, int, int, Path], start: int, end: int) -> list | str:
    state: dict[str, Any] = {}
    try:
        if not _same_file(item):
            return "changed_during_read"
        turns = parse_codex_file(item[3], state_out=state)
        if not _same_file(item):
            return "changed_during_read"
        if state.get("next_offset") != item[2]:
            return "incomplete_read"
        from .capture_conversations import fact

        facts = []
        missing_clock = 0
        for turn in turns:
            if turn.provenance.connector != "chat-history/codex" or turn.kind != "chat_turn":
                return "read_errors"
            if turn.t_start <= 0:
                missing_clock += 1
            elif start <= turn.t_start <= end:
                facts.append(fact(turn))
        return [state.get("malformed", 0), facts, 0, missing_clock]
    except FileNotFoundError:
        return "changed_during_read"
    except Exception:
        # A parser exception can contain a path or verbatim source text.
        return "read_errors"


def _parallel(jobs: list) -> bool:
    return (
        os.name == "posix" and (os.cpu_count() or 1) >= 4 and len(jobs) >= 24
        and sum(job[2] for job in jobs) >= 32 * 1024**2
    )


def _receipts(root: Path, jobs: list, start: int, end: int):
    if _parallel(jobs):
        from .capture_rollouts import ordered

        yield from ordered(root, jobs, start, end)
        return
    # A single compressed file can expand to a very long serial parse.
    # Give a cancellable owner request one supervised reader in this case,
    # without making small archives or low-core machines run in parallel.
    if os.name == "posix" and _stop.get() is not None and any(
        size >= 4 * 1024**2 or path.suffix in {".zst", ".zstd"} for _, _, size, path in jobs
    ):
        from .capture_rollouts import ordered

        yield from ordered(root, jobs, start, end, single=True)
        return
    for item in jobs:
        _check(root, "ai_chat")
        yield _inspect_file(item, start, end)


def _visits(ctx: dict, stamp: int) -> list[dict]:
    visits = ctx.get("visits")
    if isinstance(visits, list) and visits:
        return visits
    return [{"visit_id": ctx.get("visit_id"), "t_start": stamp, "dwell_ms": ctx.get("dwell_ms")}]


def _visit_signature(ctx: dict, kind: str) -> tuple | None:
    """Compare the original route and sanitized search evidence, without retaining query text."""
    page = ctx.get("page_ref")
    term = ctx.get("search_query") if kind == "search_query" else None
    origin = ctx.get("search_source") if kind == "search_query" else None
    if any(value is not None and (not isinstance(value, str) or not value) for value in (page, term, origin)):
        return None
    return page, hashlib.sha256(term.casefold().encode()).digest() if term else None, origin


def _matches_receipt(
    entry: tuple | None, profile: str, native: int, signature: tuple | None, *, daily: bool = False
) -> bool:
    # Missing fields on old receipts are allowed only with a matching source
    # ID. A day bucket alone cannot prove any particular visit.
    if not entry or signature is None:
        return False
    old_profile, _, old_native, old_signature = entry
    if old_profile not in (None, profile) or old_native not in (None, native):
        return False
    if daily and old_native is None:
        return False
    return all(old is None or old == new for old, new in zip(old_signature, signature, strict=True))


def _indexed_visits(db: sqlite3.Connection, start: int, end: int) -> tuple[dict, dict, set]:
    """Only accept the current device and the matching native history connector.

    A visit number can repeat across profiles, and telemetry can share its timestamp.
    Legacy records without a profile may still carry a profile-scoped source ID.
    """
    ids, anchors, times = {}, {}, set()
    # A grouped event can start just before the comparison window.
    for row in db.execute(
        """SELECT connector,source_id,kind,t_start,deleted,json_extract(event_json,'$.context')
           FROM raw_events WHERE source='browser' AND kind IN ('page_visit','search_query')
           AND device_id=? AND t_start BETWEEN ? AND ?""", (default_device_id(), start - 120_000, end),
    ):
        connector, sid, kind, stamp, deleted, raw = row
        if raw is None and deleted:
            # Tombstones keep the device and scoped source ID but no body or context.
            ids[connector, sid, kind, stamp] = (None, deleted, None, (None, None, None))
            continue
        if not isinstance(raw, str):
            continue
        try:
            ctx = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(ctx, dict) or ctx.get("capture_method") not in ("history", None):
            continue
        profile = ctx.get("profile_ref")
        if profile is not None and (not isinstance(profile, str) or not profile):
            continue
        native = ctx.get("visit_id")
        if native is not None and type(native) is not int:
            continue
        signature = _visit_signature(ctx, kind)
        if signature is None:
            continue
        ids[connector, sid, kind, stamp] = (profile, deleted, native, signature)
        for visit in _visits(ctx, stamp):
            if not isinstance(visit, dict) or type(visit.get("t_start")) is not int:
                continue
            at = visit["t_start"]
            times.add((connector, profile, kind, at))
            if profile and type(visit.get("visit_id")) is int:
                key = (connector, profile, kind, visit["visit_id"], at, signature)
                if key not in anchors or not deleted:
                    anchors[key] = deleted
    return ids, anchors, times


def _browser(root: Path, db: sqlite3.Connection, start: int, end: int, days: int) -> dict:
    collector = BrowserHistoryCollector(
        data_dir=root, include_bookmarks=False, max_events_per_source=MAX_VISITS, since_days=days
    )
    policy = collector._load_policy()
    if policy.get("config_error"):
        raise _Blocked
    sources = collector._sources()
    stats = Counter(
        profiles=len(sources), compared=0, distinct_visits=0, fully_matched_visits=0, any_matched_visits=0,
        search_url=0, search_keyword_search_terms=0, search_content_annotations=0,
    )
    by_kind = {"page_visit": _counts(), "search_query": _counts()}
    origins = {name: _counts() for name in ("url", "keyword_search_terms", "content_annotations")}
    counts = _counts()
    ids, anchors, times = _indexed_visits(db, start, end)
    readers = {name: getattr(collector, "_read_" + name) for name in ("safari", "chromium", "firefox")}
    for src in sources:
        cp = _position(db, collector.name, src.source_key)
        if cp is None:
            stats["untracked"] += 1
            continue
        _check(root, collector.name)
        if collector._load_policy() != policy:
            raise _Blocked
        if _has_symlink(src.db_path, ("", "-wal", "-shm")):
            stats["read_errors"] += 1
            continue
        meta: dict[str, Any] = {}
        try:
            cursor = json.loads(cp["cursor_json"] or "{}")
            label = f"{src.browser}:{src.profile}" if src.engine != "safari" else "safari"
            owner = _position(db, collector.name, f"browser_profile_owner:{label}")
            ref = json.loads(owner["cursor_json"] or "{}").get("profile_ref") if owner else None
            namespace = (src.profile_ref if ref and ref != src.profile_ref else "") + (cursor.get("generation") or "")
            before = _db_freshness_signature(src.db_path)
            events, _, more = readers[src.engine](src, start - 1, policy=policy, meta=meta)
            if (
                before is None
                or _has_symlink(src.db_path, ("", "-wal", "-shm"))
                or before != _db_freshness_signature(src.db_path)
            ):
                stats["changed_during_read"] += 1
                continue
            if meta.get("wal_copy_failed"):
                stats["incomplete_read"] += 1
                continue
        except Exception:
            stats["read_errors"] += 1
            continue
        stats["compared"] += 1
        stats["backlog"] += int(bool(cursor.get("has_more")))
        stats["truncated"] += int(more)
        for key in ("rows_scanned", "grouped_visits", "filtered_short", "invalid_times"):
            stats[key] += meta.get(key, 0)
        # One navigation can yield both a search annotation and a page.
        # Keep per-kind evidence and distinct visit denominators separate.
        visit_status = {}
        matched_visits = set()
        for event in events:
            # Keep the original canonical value only in memory. Sanitization
            # can remove query parameters used to derive legacy source IDs.
            canonical = event.content.get("url_norm")
            # Compare the same sanitized search term that enters the archive.
            if event.kind == "search_query" or namespace:
                _scope_events([event], namespace)
            sid = event.provenance.source_id
            signature = _visit_signature(event.context, event.kind)
            for visit in _visits(event.context, event.t_start):
                stamp = visit["t_start"]
                if not start <= stamp <= end:
                    continue
                connector = event.provenance.connector
                key = (connector, src.profile_ref, event.kind, visit["visit_id"], stamp, signature)
                deleted = anchors.get(key)
                # Historical rows may lack profile/visit metadata. A grouped
                # parent's ID cannot prove the other visits were persisted.
                own_id = sid
                if stamp != event.t_start or visit["visit_id"] != event.context.get("visit_id"):
                    own_id = None
                    if src.engine == "chromium" and event.kind == "page_visit" and canonical:
                        own_id = _scoped_id(_chromium_page_id(src, visit["visit_id"], canonical), namespace)
                if deleted is None and own_id is not None:
                    entry = ids.get((connector, own_id, event.kind, stamp))
                    if _matches_receipt(entry, src.profile_ref, visit["visit_id"], signature):
                        deleted = entry[1]
                    elif event.kind == "search_query":
                        old = ids.get((connector, sid.partition(":v")[0], event.kind, stamp))
                        if _matches_receipt(old, src.profile_ref, visit["visit_id"], signature, daily=True):
                            deleted = old[1]
                weak = any((connector, p, event.kind, stamp) in times for p in (None, src.profile_ref))
                result = _record(counts, deleted, weak)
                if event.kind == "search_query":
                    origin = event.context.get("search_source")
                    if origin not in origins:
                        raise ValueError("Unknown search evidence source")
                    stats[f"search_{origin}"] += 1
                    origins[origin]["eligible"] += 1
                    origins[origin][result] += 1
                by_kind[event.kind]["eligible"] += 1
                by_kind[event.kind][result] += 1
                native = (visit["visit_id"], stamp)
                if result == "matched":
                    matched_visits.add(native)
                visit_status[native] = visit_status.get(native, True) and result == "matched"
                if result == "unmatched" and (visit.get("dwell_ms") or 0) >= 30_000:
                    stats["long_unmatched"] += 1
        stats["distinct_visits"] += len(visit_status)
        stats["any_matched_visits"] += len(matched_visits)
        stats["fully_matched_visits"] += sum(visit_status.values())
    if collector._load_policy() != policy:
        raise _Blocked
    return {
        "unit": "visit_evidence", "counts": dict(counts), "sources": dict(stats),
        "by_kind": by_kind, "by_search_source": origins,
    }


def compare_capture(
    root: Path, source: str, *, days: int = 7, settle_minutes: int = 10, provider: str | None = None,
) -> dict:
    """Return only fixed aggregate metrics. Never print exceptions, paths, IDs or content."""
    from functools import partial

    from .capture_conversations import PROVIDERS, compare
    from .capture_receipts import clipboard, voice

    if provider is not None and (source != "ai_chat" or provider not in PROVIDERS):
        raise ValueError("Choose one supported local provider with ai_chat")
    readers = {
        "browser": _browser, "clipboard": clipboard, "voice": voice,
        "ai_chat": partial(compare, provider=provider or "codex", factory=AIChatCollector),
    }
    if source not in readers or not 1 <= days <= 90 or not 0 <= settle_minutes < days * 1440:
        raise ValueError("Use browser, ai_chat, clipboard or voice, a 1-90 day window and a shorter settling interval")
    now = time.time_ns() // 1_000_000
    start, end = now - days * DAY, now - settle_minutes * 60_000
    report = {"collector": source, "since_ms": start, "through_ms": end}
    try:
        _check(root, source)
        path = root / "hub.sqlite3"
        if _has_symlink(path, ("", "-wal", "-shm")) or not path.is_file():
            return {**report, "status": "archive_unavailable"}
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            if stop := _stop.get():
                db.set_progress_handler(stop.is_set, 4096)
            db.execute("PRAGMA query_only=ON")
            if source != "ai_chat":  # Chat releases its snapshot before long transcript reads.
                db.execute("BEGIN")
            result = readers[source](root, db, start, end, days)
        _check(root, source)
    except _Blocked:
        return {**report, "status": "disabled_or_paused"}
    except Exception:
        return {**report, "status": "comparison_failed"}
    stats = result["sources"]
    if not stats.get("compared"):
        status = "no_comparable_source"
    elif any(stats.get(key) for key in (
        "changed_during_read", "read_errors", "incomplete_read", "pending_or_changed",
        "truncated", "backlog", "malformed_lines", "invalid_times", "untracked", "legacy", "duplicate",
        "missing_asset_signature", "pending_bodies", "identity_conflicts", "fidelity_gaps", "order_gaps",
    )):
        status = "partial"
    else:
        status = "compared"
    return {**report, "status": status, **result}
