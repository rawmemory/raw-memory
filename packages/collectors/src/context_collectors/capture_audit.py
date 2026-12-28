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

from context_hub.cloud_files import is_placeholder, safe_directory
from context_hub.dream_runner import is_capture_privacy_paused

from . import capture_bookmarks as bookmarks
from .ai_chat import AIChatCollector
from .ai_chat.parsers import parse_codex_file
from .browser import (
    BrowserHistoryCollector,
    BrowserProfileSource,
    _chromium_page_id,
    _db_freshness_signature,
    _scope_events,
    _scoped_id,
    _snapshot_sqlite_run,
    default_browser_config_path,
)
from .capture_browser_gaps import GAP_HINTS, BrowserEvidence, legacy_search_id
from .registry import builtin_modules_config_path, is_builtin_module_enabled
from .runtime import default_device_id

DAY = 86_400_000
MAX_VISITS = 2_000  # Per page, never a cap on the comparison window.
_BUCKETS = ("eligible", "matched", "deleted", "time_only", "unmatched")
_INCOMPLETE = (
    "changed_during_read", "read_errors", "incomplete_read", "pending_or_changed",
    "truncated", "backlog", "malformed_lines", "invalid_times", "untracked", "legacy", "duplicate",
    "missing_asset_signature", "pending_bodies", "identity_conflicts", "fidelity_gaps", "order_gaps",
    "previously_tracked_unseen", "unrecognized_messages", "indexed_only_turns",
    "compressed_changed_cursors", "compressed_unverified_cursors",
)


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


def _local(path: Path, *, optional: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return optional
    return stat.S_ISREG(info.st_mode) and not is_placeholder(path, info)


def _check(root: Path, source: str) -> None:
    stop = _stop.get()
    if stop is not None and stop.is_set():
        raise _Blocked
    if not _local(root / "privacy_pause.json", optional=True) or is_capture_privacy_paused(root, read_only=True):
        raise _Blocked
    if not _local(builtin_modules_config_path(root), optional=True) or not is_builtin_module_enabled(
        root, source, read_only=True,
    ):
        raise _Blocked
    if source == "browser" and not _local(default_browser_config_path(root), optional=True):
        raise _Blocked


def _available_database(path: Path) -> bool:
    return safe_directory(path.parent) and _local(path) and all(
        _local(Path(f"{path}{suffix}"), optional=True) for suffix in ("-wal", "-shm", "-journal")
    )


@contextmanager
def _read_index(root: Path) -> Iterator[sqlite3.Connection]:
    """Never create a Hub, migrate it or manufacture WAL sidecars on a closed database."""
    path = root / "hub.sqlite3"
    if not _available_database(path):
        raise FileNotFoundError
    wal = Path(f"{path}-wal")
    shared = Path(f"{path}-shm")
    journal = Path(f"{path}-journal")
    if journal.exists() or (wal.exists() and not shared.exists()):
        # An uncheckpointed WAL must never be silently ignored as immutable.
        raise OSError("No safe SQLite snapshot")
    closed = not wal.exists()
    before = path.lstat()
    uri = path.absolute().as_uri() + ("?mode=ro&immutable=1" if closed else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        if stop := _stop.get():
            db.set_progress_handler(stop.is_set, 4096)
        db.execute("PRAGMA query_only=ON")
        yield db
    after = path.lstat()
    if not os.path.samestat(before, after) or (closed and (
        wal.exists() or journal.exists() or before.st_mtime_ns != after.st_mtime_ns
        or before.st_size != after.st_size
    )):
        raise OSError("Index changed during comparison")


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


def _unseen(
    db: sqlite3.Connection, channel: str, prefix: str, keys: set[str], start: int,
    *, disabled_browsers: set[str] | None = None,
) -> set[str]:
    """Flag recent checkpoints absent from discovery. Never open a path from the index.

    A file could have been moved, intentionally removed or become inaccessible. Its
    modification time bounds this warning only, never the count of upstream events.
    """
    rows = db.execute(
        """SELECT source_key FROM collector_checkpoints
             WHERE collector=? AND source_key GLOB ? AND mtime_ns>=?""",
        (channel, prefix + ":*", start * 1_000_000),
    )
    return {key for (key,) in rows if key not in keys
            and not (disabled_browsers and key.split(":", 2)[1].casefold() in disabled_browsers)}


def _same_file(item: tuple[int, int, int, Path]) -> bool:
    mtime, inode, size, path = item
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    return (stat.S_ISREG(st.st_mode) and not is_placeholder(path, st)
            and (mtime, inode, size) == (st.st_mtime_ns, st.st_ino, st.st_size))


def _inspect_file(item: tuple[int, int, int, Path], start: int, end: int) -> list | str:
    state: dict[str, Any] = {}
    try:
        if not safe_directory(item[3].parent) or not _same_file(item):
            return "changed_during_read"
        echoes: dict[int, list[tuple[str, int, int]]] = {}
        # An enrolled job has already acknowledged the entire file, including
        # a complete final object in a closed archive without a newline.
        turns = parse_codex_file(item[3], state_out=state, receipt_echoes=echoes, allow_complete_tail=True)
        if not _same_file(item):
            return "changed_during_read"
        if state.get("next_offset") != item[2]:
            return "incomplete_read"
        from .capture_conversations import _key, fact

        facts = []
        missing_clock = 0
        uncertain = 0
        for turn in turns:
            if turn.provenance.connector != "chat-history/codex" or turn.kind != "chat_turn":
                return "read_errors"
            if turn.t_start <= 0:
                missing_clock += 1
            elif start <= turn.t_start <= end:
                uncertain += int(turn.actor == "unknown" and turn.context.get("role") == "user")
                entry = fact(turn)
                copies = echoes.get(entry[6])
                if copies and len(copies) <= 2 and all(start <= at <= end for _, at, _ in copies):
                    entry.append([[_key(turn.provenance.connector, sid), at, line] for sid, at, line in copies])
                facts.append(entry)
        return [state.get("malformed", 0), facts, 0, missing_clock, state.get("unrecognized_messages", 0), uncertain]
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


def _visits(ctx: dict, stamp: int, kind: str) -> list[dict]:
    """Only Chromium page receipts can establish a bounded group of navigations."""
    native = ctx.get("visit_id")
    visits = ctx.get("visits")
    parent = [{"visit_id": native, "t_start": stamp, "dwell_ms": ctx.get("dwell_ms")}]
    if (kind != "page_visit" or ctx.get("engine") != "chromium" or ctx.get("capture_method") != "history"
            or type(native) is not int or not isinstance(visits, list) or not 2 <= len(visits) <= 32):
        return parent
    previous = 0
    for visit in visits:
        if (not isinstance(visit, dict) or type(visit.get("visit_id")) is not int
                or type(visit.get("t_start")) is not int or visit["visit_id"] <= previous
                or not stamp <= visit["t_start"] <= stamp + 120_000):
            return parent
        previous = visit["visit_id"]
    if visits[0]["visit_id"] != native or visits[0]["t_start"] != stamp:
        return parent
    return visits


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


_VisitIndex = tuple[dict, dict, set, BrowserEvidence]


def _indexed_visits(db: sqlite3.Connection, start: int, end: int) -> _VisitIndex:
    """Only accept the current device and the matching native history connector.

    A visit number can repeat across profiles, and telemetry can share its timestamp.
    Legacy records without a profile may still carry a profile-scoped source ID.
    """
    ids, anchors, times = {}, {}, set()
    evidence = BrowserEvidence(db)
    # A grouped event can start just before the comparison window.
    for row in db.execute(
        """SELECT connector,source_id,kind,t_start,deleted,json_extract(event_json,'$.context')
           FROM raw_events WHERE source='browser' AND kind IN ('page_visit','search_query')
           AND device_id=? AND t_start BETWEEN ? AND ?
           AND (deleted=1 OR valid_until IS NULL OR valid_until>?)""",
        (default_device_id(), start - 120_000, end, time.time_ns() // 1_000_000),
    ):
        connector, sid, kind, stamp, deleted, raw = row
        if raw is None and deleted:
            # Tombstones keep the device and scoped source ID but no body or context.
            ids[connector, sid, kind, stamp] = (None, deleted, None, (None, None, None))
            evidence.remember(connector, sid, kind, None, None, stamp, deleted, (None, None, None))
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
        for visit in _visits(ctx, stamp, kind):
            if not isinstance(visit, dict) or type(visit.get("t_start")) is not int:
                continue
            at = visit["t_start"]
            evidence.remember(connector, sid, kind, profile, visit.get("visit_id"), at, deleted, signature)
            times.add((connector, profile, kind, at))
            if profile and type(visit.get("visit_id")) is int:
                key = (connector, profile, kind, visit["visit_id"], at, signature)
                if key not in anchors or not deleted:
                    # A grouped child is proved by the archived membership,
                    # independent of where the comparator splits pages.
                    anchors[key] = (deleted, native is not None and visit["visit_id"] != native)
    return ids, anchors, times, evidence


class _BrowserCounts:
    """Keep one profile's aggregates private until its last page is verified."""

    def __init__(self) -> None:
        self.stats = Counter(
            compared=0, distinct_visits=0, fully_matched_visits=0, any_matched_visits=0,
            grouped_visits=0, truncated=0, search_url=0, search_keyword_search_terms=0,
            search_content_annotations=0,
        )
        self.by_kind = {"page_visit": _counts(), "search_query": _counts()}
        self.gap_hints = {kind: Counter(dict.fromkeys(names, 0)) for kind, names in GAP_HINTS.items()}
        self.origins = {name: _counts() for name in ("url", "keyword_search_terms", "content_annotations")}
        self.legacy_by_source = Counter(dict.fromkeys(self.origins, 0))
        self.counts = _counts()

    def merge(self, other: _BrowserCounts) -> None:
        self.stats.update(other.stats)
        self.counts.update(other.counts)
        self.legacy_by_source.update(other.legacy_by_source)
        for kind, counts in other.by_kind.items():
            self.by_kind[kind].update(counts)
            self.gap_hints[kind].update(other.gap_hints[kind])
        for origin, counts in other.origins.items():
            self.origins[origin].update(counts)

    def add_page(
        self, src: BrowserProfileSource, events: list, namespace: str,
        index: _VisitIndex, start: int, end: int, minimum_ms: int,
    ) -> None:
        ids, anchors, times, evidence = index
        stats, counts, by_kind, origins = self.stats, self.counts, self.by_kind, self.origins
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
            daily = legacy_search_id(event)
            signature = _visit_signature(event.context, event.kind)
            for visit in _visits(event.context, event.t_start, event.kind):
                stamp = visit["t_start"]
                if not start <= stamp <= end:
                    continue
                connector = event.provenance.connector
                key = (connector, src.profile_ref, event.kind, visit["visit_id"], stamp, signature)
                deleted, grouped = anchors.get(key, (None, False))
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
                    elif daily:
                        old = ids.get((connector, daily, event.kind, stamp))
                        if _matches_receipt(old, src.profile_ref, visit["visit_id"], signature, daily=True):
                            deleted = old[1]
                    if deleted is None and evidence.withdrawn(connector, own_id, daily):
                        deleted = 1
                weak = any((connector, p, event.kind, stamp) in times for p in (None, src.profile_ref))
                result = _record(counts, deleted, weak)
                hint = None
                if result in ("time_only", "unmatched"):
                    hint = evidence.hint(event, src.profile_ref, visit, signature, minimum_ms)
                    self.gap_hints[event.kind][hint] += 1
                if event.kind == "search_query":
                    origin = event.context.get("search_source")
                    if origin not in origins:
                        raise ValueError("Unknown search evidence source")
                    if hint == "legacy_day_with_page":
                        # This is the source in today's history snapshot. It
                        # cannot establish what was visible on the first scan.
                        self.legacy_by_source[origin] += 1
                    stats[f"search_{origin}"] += 1
                    origins[origin]["eligible"] += 1
                    origins[origin][result] += 1
                by_kind[event.kind]["eligible"] += 1
                by_kind[event.kind][result] += 1
                native = (visit["visit_id"], stamp)
                if result == "matched":
                    matched_visits.add(native)
                    if grouped and event.kind == "page_visit":
                        stats["grouped_visits"] += 1
                visit_status[native] = visit_status.get(native, True) and result == "matched"
                if result == "unmatched" and (visit.get("dwell_ms") or 0) >= 30_000:
                    stats["long_unmatched"] += 1
        stats["distinct_visits"] += len(visit_status)
        stats["any_matched_visits"] += len(matched_visits)
        stats["fully_matched_visits"] += sum(visit_status.values())


def _compare_profile(
    root: Path, src: BrowserProfileSource, collector: BrowserHistoryCollector, policy: dict,
    namespace: str, index: _VisitIndex, start: int, end: int, pending: _BrowserCounts,
) -> str | None:
    before = _db_freshness_signature(src.db_path)
    if before is None:
        return "changed_during_read"
    copy_meta: dict[str, Any] = {}
    reader = {"safari": collector._read_safari, "firefox": collector._read_firefox,
              "chromium": collector._read_chromium}[src.engine]
    options = {"group_visits": False} if src.engine == "chromium" else {}

    def stale() -> bool:
        return (_has_symlink(src.db_path, ("", "-wal", "-shm"))
                or before != _db_freshness_signature(src.db_path))

    def check_access() -> None:
        _check(root, collector.name)
        if collector._load_policy() != policy:
            raise _Blocked

    def compare_pages(snapshot: sqlite3.Connection) -> str | None:
        if copy_meta.get("wal_copy_failed"):
            return "incomplete_read"
        if stop := _stop.get():
            snapshot.set_progress_handler(stop.is_set, 4096)
        after = 0
        while True:
            check_access()
            # Never paginate by timestamp. A native row can emit both kinds
            # of evidence, or be filtered without producing any event.
            meta: dict[str, Any] = {"last_visit_id": after, "fixed_snapshot": True}
            events, _, more = reader(src, start - 1, policy=policy, meta=meta, snapshot=snapshot, **options)
            check_access()
            if stale():
                return "changed_during_read"
            next_id = meta.get("last_visit_id")
            if (meta.get("wal_copy_failed") or meta.get("reset") or type(next_id) is not int
                    or (next_id <= after and (more or events or meta.get("rows_scanned")))):
                return "incomplete_read"
            for key in ("rows_scanned", "filtered_short", "invalid_times"):
                pending.stats[key] += meta.get(key, 0)
            pending.add_page(src, events, namespace, index, start, end, collector.min_dwell_ms)
            if not more:
                return None
            after = next_id

    failure = _snapshot_sqlite_run(src.db_path, compare_pages, meta=copy_meta)
    return "changed_during_read" if stale() else failure


def _browser(
    root: Path, db: sqlite3.Connection, start: int, end: int, days: int, *, bookmark_snapshot: bool = False,
) -> dict:
    collector = BrowserHistoryCollector(
        data_dir=root, include_bookmarks=False, max_events_per_source=MAX_VISITS, since_days=days,
        read_only_config=True,
    )
    policy = collector._load_policy()
    if policy.get("config_error"):
        raise _Blocked
    if bookmark_snapshot and not policy.get("sync_bookmarks"):
        raise _Blocked
    bookmark_counts = Counter(dict.fromkeys(bookmarks.FIELDS, 0))
    sources = collector._sources()
    totals = _BrowserCounts()
    stats = totals.stats
    stats["profiles"] = len(sources)
    if unseen := _unseen(
        db, collector.name, "browser", {src.source_key for src in sources}, start,
        disabled_browsers=set(policy.get("disabled_browsers") or []),
    ):
        stats["previously_tracked_unseen"] = len(unseen)
    index = _indexed_visits(db, start, end)
    for src in sources:
        cp = _position(db, collector.name, src.source_key)
        _check(root, collector.name)
        if collector._load_policy() != policy:
            raise _Blocked
        pending = _BrowserCounts()
        try:
            label = f"{src.browser}:{src.profile}" if src.engine != "safari" else "safari"
            owner = _position(db, collector.name, f"browser_profile_owner:{label}")
            ref = json.loads(owner["cursor_json"] or "{}").get("profile_ref") if owner else None
            scope = src.profile_ref if ref and ref != src.profile_ref else ""
            if bookmark_snapshot and src.engine == "chromium":
                location = src.bookmarks_path or src.db_path.with_name("Bookmarks")
                key = f"browser_bookmarks:{src.browser}:{src.profile}:{location}"
                if bookmark_cp := _position(db, collector.name, key):
                    bookmark_counts.update(bookmarks.snapshot(db, src, bookmark_cp, policy, scope))
                    _check(root, collector.name)
                elif src.bookmarks_path:
                    bookmark_counts["unavailable_profiles"] += 1
            # Current bookmark receipts are bound to their own checkpoint and
            # profile. A missing or damaged visit cursor is a separate gap.
            if cp is None:
                stats["untracked"] += 1
                continue
            if not _available_database(src.db_path):
                stats["read_errors"] += 1
                stats["unsafe_or_unavailable_database"] += 1
                continue
            cursor = json.loads(cp["cursor_json"] or "{}")
            namespace = scope + (cursor.get("generation") or "")
            failure = _compare_profile(root, src, collector, policy, namespace, index, start, end, pending)
        except _Blocked:
            raise
        except Exception as exc:
            _check(root, collector.name)
            stats["read_errors"] += 1
            if isinstance(exc, PermissionError):
                stats["permission_denied"] += 1
            elif isinstance(exc, sqlite3.Error):
                stats["sqlite_read_error"] += 1
            elif isinstance(exc, OSError):
                stats["snapshot_io_error"] += 1
            else:
                stats["unsupported_history"] += 1
            continue
        if failure:
            stats[failure] += 1
            continue
        stats["compared"] += 1
        stats["backlog"] += int(bool(cursor.get("has_more")))
        totals.merge(pending)
    if collector._load_policy() != policy:
        raise _Blocked
    return {
        "unit": "visit_evidence", "counts": dict(totals.counts), "sources": dict(stats),
        "by_kind": totals.by_kind, "by_search_source": totals.origins, "gap_hints": totals.gap_hints,
        "legacy_day_by_current_source": dict(totals.legacy_by_source),
        **({"bookmark_snapshot": dict(bookmark_counts)} if bookmark_snapshot else {}),
    }


def compare_capture(
    root: Path, source: str, *, days: int = 7, settle_minutes: int = 10, provider: str | None = None,
    since_ms: int | None = None, through_ms: int | None = None, bookmark_snapshot: bool = False,
) -> dict:
    """Return only fixed aggregate metrics. Never print exceptions, paths, IDs or content."""
    from functools import partial

    from .capture_conversations import PROVIDERS, compare
    from .capture_receipts import clipboard, voice

    if provider is not None and (source != "ai_chat" or provider not in PROVIDERS):
        raise ValueError("Choose one supported local provider with ai_chat")
    if bookmark_snapshot and source != "browser":
        raise ValueError("Bookmark snapshots require browser")
    readers = {
        "browser": partial(_browser, bookmark_snapshot=True) if bookmark_snapshot else _browser,
        "clipboard": clipboard, "voice": voice,
        "ai_chat": partial(compare, provider=provider or "codex", factory=AIChatCollector),
    }
    if source not in readers or not 1 <= days <= 90 or not 0 <= settle_minutes < days * 1440:
        raise ValueError("Use browser, ai_chat, clipboard or voice, a 1-90 day window and a shorter settling interval")
    now = time.time_ns() // 1_000_000
    start, end = now - days * DAY, now - settle_minutes * 60_000
    if since_ms is not None or through_ms is not None:
        if (type(since_ms) is not int or type(through_ms) is not int
                or not 0 < since_ms <= through_ms <= now or through_ms - since_ms > 90 * DAY):
            raise ValueError("Choose a closed comparison window of at most 90 days")
        start, end = since_ms, through_ms
        days = max(1, (now - start) // DAY + 1)
    report = {"collector": source, "since_ms": start, "through_ms": end}
    try:
        if not safe_directory(root):
            return {**report, "status": "archive_unavailable"}
        _check(root, source)
        path = root / "hub.sqlite3"
        if not _available_database(path):
            return {**report, "status": "archive_unavailable"}
        with _read_index(root) as db:
            if source != "ai_chat":  # Chat releases its snapshot before long transcript reads.
                db.execute("BEGIN")
            result = readers[source](root, db, start, end, days)
        _check(root, source)
    except _Blocked:
        return {**report, "status": "disabled_or_paused"}
    except Exception:
        # SQLite aborts its running statement before the next access check.
        if (stop := _stop.get()) is not None and stop.is_set():
            return {**report, "status": "disabled_or_paused"}
        return {**report, "status": "comparison_failed"}
    stats = result["sources"]
    if not stats.get("compared"):
        status = "no_comparable_source"
    elif any(stats.get(key) for key in _INCOMPLETE):
        status = "partial"
    else:
        status = "compared"
    return {**report, "status": status, **result}
