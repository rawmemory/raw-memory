"""Benchmark owner-side browser object queries in disposable SQLite databases.

    uv run python scripts/bench_browser_context_query.py --sizes 1000 10000 --samples 20

One JSON line per size. Fixture setup uses validated synthetic MV3 records inserted
directly into raw_events. Each post has two visits, two actions and short text.
Measurements exclude transport, L0 append and fixture setup. The first query
includes projection backfill. The OS page cache stays warm throughout.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import tempfile
import time
from contextlib import closing
from functools import partial
from pathlib import Path

from context_hub.browser_ingest import validate_capture
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore

PAGE = "https://query.example.org/stream"


def fixture(index, epoch):
    """Two visits per post. Every post was liked, half were subsequently unliked."""
    for repeat, reaction in enumerate(("like", "save" if index % 2 else "unlike")):
        visit = f"{index * 2 + repeat:032x}"
        parent = "mv3:" + visit
        start = epoch + index * 10_000 + repeat * 5_000
        common = dict(
            capture_method="mv3", engine="chromium", profile_ref="fixture", page_ref="stream",
            duration_source="foreground", visit_id=visit, parent_source_id=parent, curation_tier="raw",
            scroll_depth=0, item_type="post", item_ref=f"{index:016x}", object_source="permalink",
            item_url=f"https://query.example.org/posts/{index}",
        )
        for offset, suffix in enumerate(("object-1", "interaction-3")):
            n = index * 4 + repeat * 2 + offset
            ctx = dict(common, capture_seq=offset + 2, dwell_ms=1500 + offset * 1000)
            content = dict(title="", text="", url=PAGE, url_norm=PAGE)
            if offset:
                ctx.update(view_seq=1, reaction=reaction, reaction_evidence="ui_transition",
                           content_source="none", word_count=0)
            else:
                content.update(author="Offline", text=f"Observation {index:08d}")
                ctx.update(item_visible_ms=1500, content_source="dom", word_count=2, han_chars=0,
                           latin_words=2, content_observed_at_ms=start + 750, truncated=False)
            begin = start + offset * 1500
            end = start + 1500 + offset * 1000
            ev = validate_capture(RawEventIn(
                id=f"ev_{n:026d}", source="browser", actor="self", device_id="synthetic",
                kind="object_action" if offset else "object_view", t_start=begin, t_end=end, t_observed=end,
                context=ctx, content=content,
                provenance={"connector": "browser-mv3", "source_id": f"{parent}#{suffix}", "locator": PAGE},
            ))
            yield (ev.id, ev.provenance.source_id, ev.kind, begin, end, end, content["text"],
                   content["text"], PAGE, ev.model_dump_json(exclude_none=True), end, end)


def seed(conn, indexes, epoch):
    with conn:
        conn.execute("BEGIN")
        conn.executemany(
            """INSERT INTO raw_events
            (id, source, connector, source_id, kind, t_start, t_end, t_observed, actor, device_id,
             privacy_tier, title, body_text, locator, event_json, created_at, updated_at)
            VALUES (?, 'browser', 'browser-mv3', ?, ?, ?, ?, ?, 'self', 'synthetic', 'local_only',
                    ?, ?, ?, ?, ?, ?)""",
            (row for index in indexes for row in fixture(index, epoch)),
        )


def timed(fn):
    started = time.perf_counter_ns()
    result = fn()
    return result, round((time.perf_counter_ns() - started) / 1e6, 3)


def measure(conn, fn, samples):
    before = conn.total_changes
    start_cpu = time.process_time_ns()
    timings = sorted(timed(fn)[1] for _ in range(samples))
    cpu_ms = (time.process_time_ns() - start_cpu) / (samples * 1e6)
    # Count statements and estimate VM work in a separate untimed probe.
    statements = steps = 0

    def trace(_):
        nonlocal statements
        statements += 1

    def progress():
        nonlocal steps
        steps += 1000
        return 0

    conn.set_trace_callback(trace)
    conn.set_progress_handler(progress, 1000)
    try:
        fn()
    finally:
        conn.set_trace_callback(None)
        conn.set_progress_handler(None, 0)
    return dict(p50_ms=round(statistics.median(timings), 3),
                p95_ms=timings[math.ceil(samples * .95) - 1], mean_cpu_ms=round(cpu_ms, 3), statements=statements,
                approx_vm_steps=steps, changed_rows=conn.total_changes - before)


def live_bytes(conn):
    """SQLite allocated pages in use. WAL, freelist and temporary files excluded."""
    return conn.execute(
        "SELECT (page_count - freelist_count) * page_size FROM pragma_page_count, pragma_freelist_count, pragma_page_size"
    ).fetchone()[0]


def run(conn, size, samples):
    from context_hub.browser_context import list_objects, object_detail

    posts = size // 4
    epoch = now_ms() - (posts + 1) * 10_000
    seed(conn, range(posts), epoch)
    recent = partial(list_objects, conn, limit=30)
    before = live_bytes(conn)
    first, cold = timed(recent)
    growth = live_bytes(conn) - before
    items = first["items"]
    assert len(items) == 30 and first["next_cursor"]
    assert all(row["attention"]["visits"] == 2 and row["attention"]["visible_ms"] == 3000 for row in items)
    newest = items[0]["id"]
    detail = partial(object_detail, conn, newest)
    second = partial(recent, cursor=first["next_cursor"])
    liked = partial(recent, state="liked")
    ever = partial(recent, action="like")
    assert len(detail()["history"]) == 4
    # Verify that a full cursor walk produces each object exactly once.
    seen = set()
    page = first
    while True:
        ids = {row["id"] for row in page["items"]}
        assert ids and len(ids) == len(page["items"]) and not ids.intersection(seen)
        seen.update(ids)
        if not page["next_cursor"]:
            break
        page = recent(cursor=page["next_cursor"])
    assert len(seen) == posts
    liked_items = liked()["items"]
    assert len(liked_items) == 30
    assert all(r["relationship"]["liked"]["value"] is True and r["relationship"]["saved"]["value"] is True
               for r in liked_items)
    assert any(r["relationship"]["liked"]["value"] is False for r in ever()["items"])
    # The only match is in the oldest record, exercising the full search path.
    oldest = partial(recent, q="Observation 00000000")
    match, = oldest()["items"]
    assert match["relationship"]["liked"]["value"] is False
    jobs = dict(recent=recent, second_page=second, liked=liked, ever_liked=ever,
                attention=partial(recent, sort="attention"), detail=detail, rare_text=oldest)
    for fn in jobs.values():
        fn()  # warm statement compilation and the page cache for each operation
    hot = {name: measure(conn, fn, samples) for name, fn in jobs.items()}
    seed(conn, [posts], epoch)
    refreshed, incremental = timed(recent)
    assert refreshed["items"][1]["id"] == newest
    return dict(events=size, posts=posts, samples=samples, sqlite=sqlite3.sqlite_version,
                first_ms=cold, index_growth_bytes=growth, hot=hot, after_four_events_ms=incremental)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000])
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if args.samples <= 0 or any(s < 240 or s % 4 for s in args.sizes):
        parser.error("Use positive samples and sizes divisible by four, at least 240 events each.")
    for size in args.sizes:
        with (
            tempfile.TemporaryDirectory(prefix="browser-query-") as root,
            closing(HubStore(Path(root))) as store,
            closing(sqlite3.connect(store.db_path, isolation_level=None)) as conn,
        ):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            print(json.dumps(run(conn, size, args.samples)), flush=True)


if __name__ == "__main__":
    main()
