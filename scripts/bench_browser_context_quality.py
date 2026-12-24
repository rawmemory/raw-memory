"""Measure browser content queries when the newest entries are history noise.

    uv run python scripts/bench_browser_context_quality.py --sizes 1000 10000 --samples 20

Each temporary database starts with 20% MV3 events. Then 72% placeholders
and 8% meaningful history titles arrive together, newer than all MV3 events.
Fixture inserts bypass transport and L0 for scale. The last reclassification
check uses real ingestion and withdrawal. No network or personal data needed.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
import time
from contextlib import closing
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

from bench_browser_context_query import PAGE, live_bytes, measure, seed, timed

from context_hub.browser_context import list_objects
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore

HOST = urlsplit(PAGE).hostname
PLACEHOLDERS = ("请稍候...", "请稍候...", "请稍候...", "Loading...", "请稍候…", "")


def visit(index: int, page: int, at: int, title: str, *, tier: str = "local_only") -> RawEventIn:
    # The history collector repeats the title and URL in the text field.
    # This is metadata even when the recorded duration is long.
    url = f"https://{HOST}/history/{page}"
    dwell = (0, 320, 14_000)[index % 3]
    return RawEventIn(
        id=f"ev_H{index:025d}", source="browser", kind="page_visit", actor="self", device_id="synthetic",
        t_start=at, t_end=at + dwell, t_observed=at + dwell,
        context=dict(capture_method="history", engine="chromium", profile_ref="fixture", page_ref=f"hist-{page}",
                     visit_id=index + 1, content_source="metadata_only", domain=HOST, dwell_ms=dwell,
                     duration_source="visit_duration" if dwell else "unknown"),
        content=dict(title=title, url=url, url_norm=url, text=f"{title}\n{url}"),
        provenance=dict(connector="read-for-agent/fixture", source_id=f"history-{index}", locator=url),
        privacy=dict(tier=tier),
    )


def seed_history(conn, count, titles, start):
    def rows():
        for i in range(count):
            # Real titles use the same word as an otherwise empty loading page.
            label = f"Loading terrain maps {i:08d}" if i < titles else PLACEHOLDERS[(i - titles) % len(PLACEHOLDERS)]
            ev = visit(i, i, start + i * 20_000, label, tier="shareable")
            yield (ev.id, ev.provenance.source_id, ev.t_start, ev.t_end, ev.t_observed, label, ev.content["text"],
                   ev.provenance.locator, ev.model_dump_json(exclude_none=True), ev.t_end, ev.t_end)

    with conn:
        conn.execute("BEGIN")
        conn.executemany(
            """INSERT INTO raw_events
            (id, source, connector, source_id, kind, t_start, t_end, t_observed, actor, device_id,
             privacy_tier, title, body_text, locator, event_json, created_at, updated_at)
            VALUES (?, 'browser', 'read-for-agent/fixture', ?, 'page_visit', ?, ?, ?, 'self', 'synthetic',
                    'shareable', ?, ?, ?, ?, ?, ?)""",
            rows(),
        )


def walk(conn, expected, kind, **filters):
    """Check completeness and uniqueness across page boundaries, including tied scores."""
    seen = set()
    cursor = None
    while True:
        page = list_objects(conn, limit=30, cursor=cursor, **filters)
        assert page["items"]
        for item in page["items"]:
            assert item["type"] == kind and item["id"] not in seen
            if kind == "page":
                assert item["quality"]["level"] == "title_only" and item["title"].startswith("Loading terrain maps ")
            seen.add(item["id"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(seen) == expected
    return seen


def run(store, conn, size, samples):
    posts, visits, titles = size // 20, size * 4 // 5, size * 2 // 25
    start = now_ms() - (visits + 2) * 20_000
    seed(conn, range(posts), start - posts * 10_000)
    recent = partial(list_objects, conn, limit=30)
    initial, initial_ms = timed(recent)
    baseline = measure(conn, recent, samples)
    seed_history(conn, visits, titles, start)
    before = live_bytes(conn)
    mixed, catch_up_ms = timed(recent)
    growth = live_bytes(conn) - before
    assert mixed["items"] == initial["items"], "New metadata displaced valid posts on the first page"
    assert mixed["next_cursor"] == initial["next_cursor"]
    expected = dict(total_objects=visits + posts, content_objects=posts, title_only_objects=titles,
                    hidden_objects=visits - titles, eligible_actions=2 * posts, linked_actions=2 * posts,
                    views=2 * posts, merged_views=posts)
    assert expected.items() <= mixed["quality"].items(), mixed["quality"]
    assert conn.execute("SELECT count(*) FROM raw_events WHERE deleted=0").fetchone()[0] == size
    placeholders = recent(q="请稍候")["items"]
    assert not placeholders
    assert not recent(q=f"/history/{visits - 1}")["items"]
    assert recent(q="  ")["items"] == initial["items"]
    current = walk(conn, posts, "post")
    assert current == walk(conn, posts, "post", sort="attention")
    matched_titles = walk(conn, titles, "page", q="Loading")
    assert current.isdisjoint(matched_titles)
    jobs = dict(recent=recent, second_page=partial(recent, cursor=mixed["next_cursor"]),
                domain=partial(recent, domain=HOST), attention=partial(recent, sort="attention"),
                title=partial(recent, q="Loading terrain maps 00000000"))
    for fn in jobs.values():
        assert fn()["items"]
    hot = {name: measure(conn, fn, samples) for name, fn in jobs.items()}
    assert not baseline["changed_rows"] and not any(x["changed_rows"] for x in hot.values())

    # Explicitly inspect the shareable rows first: the empty discovery result
    # must follow from the quality policy, not from all history being private.
    assert len(store.list_raw(agent=True, sources=["browser"], limit=30)) == 30
    timings = []
    cpu = time.process_time_ns()
    for _ in range(samples):
        hits, took = timed(partial(store.list_raw, agent=True, limit=30))
        assert not hits
        timings.append(took)
    timings.sort()
    scan = dict(p50_ms=timings[len(timings) // 2], p95_ms=timings[(95 * samples - 1) // 100],
                mean_cpu_ms=round((time.process_time_ns() - cpu) / samples / 1e6, 3))

    # Same scoped history page as a placeholder. A later title should make
    # it searchable until that specific piece of evidence is withdrawn.
    probe = visit(visits, visits - 1, start + visits * 20_000, "Topographic survey")
    store.ingest_event(probe)
    promoted = recent(q=probe.content["title"])
    item, = promoted["items"]
    assert item["quality"]["level"] == "title_only"
    assert promoted["quality"]["total_objects"] == expected["total_objects"]
    assert promoted["quality"]["title_only_objects"] == titles + 1
    assert promoted["quality"]["hidden_objects"] == visits - titles - 1
    store.delete_raw(probe.id)
    restored, withdrawal_ms = timed(recent)
    assert restored == mixed and not recent(q=probe.content["title"])["items"]
    verified = dict(posts_on_first_page=sum(it["type"] == "post" for it in mixed["items"]),
                    placeholder_hits=len(placeholders), posts_paged=len(current), titles_paged=len(matched_titles),
                    withdrawal_restored=restored == mixed)
    return dict(events=size, samples=samples, sqlite=sqlite3.sqlite_version, quality=mixed["quality"], verified=verified,
                mv3_first_ms=initial_ms, mv3_recent=baseline, history_catch_up_ms=catch_up_ms,
                history_index_growth_bytes=growth, mixed=hot, agent_empty_scan=scan,
                withdrawal_refresh_ms=withdrawal_ms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000])
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if args.samples < 1 or any(n < 1000 or n % 100 for n in args.sizes):
        parser.error("Use positive samples and sizes of at least 1000 events divisible by 100.")
    for size in args.sizes:
        with (
            tempfile.TemporaryDirectory(prefix="browser-quality-") as root,
            closing(HubStore(Path(root))) as store,
            closing(sqlite3.connect(store.db_path, isolation_level=None)) as conn,
        ):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            print(json.dumps(run(store, conn, size, args.samples)), flush=True)


if __name__ == "__main__":
    main()
