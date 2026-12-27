"""A changing Chromium aggregate alone cannot promote an earlier short visit."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import pytest
from test_browser_history_integrity import _PAGE, _insert, _source, _sync

from context_collectors import browser, capture_audit
from context_hub.store import HubStore


@pytest.fixture
def short(tmp_path, monkeypatch):
    src = _source(tmp_path / "profile")
    monkeypatch.setattr(browser, "discover_browser_sources", lambda _: [src])
    _insert(src, [_PAGE], time.time_ns() // 1_000_000 - 3_000)
    with closing(sqlite3.connect(src.db_path)) as db, closing(HubStore(tmp_path / "hub")) as store:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 1000000;
            ALTER TABLE visits ADD COLUMN originator_cache_guid TEXT DEFAULT '';
            ALTER TABLE visits ADD COLUMN transition INTEGER DEFAULT 0;
        """)

        def tick(cap=100):
            collector = browser.BrowserHistoryCollector(data_dir=store.data_dir, max_events_per_source=cap)
            return _sync(store, collector)

        def revisit(visit):
            with db:
                db.execute("INSERT INTO visits(id,url,visit_time) SELECT ?,1,visit_time+? FROM visits WHERE id=1",
                           (visit, (visit - 1) * 1_000_000))
                db.execute("UPDATE urls SET visit_count=visit_count+1")

        yield src, db, store, tick, revisit


def _ids(store):
    return [
        visit["visit_id"] for row in store.list_raw(agent=False) if row["kind"] == "page_visit"
        for visit in row["context"].get("visits", [row["context"]])
    ]


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("cap", [1, 100])
def test_short_revisits_need_three_real_rows_and_survive_restart(short, split, cap):
    src, _, store, tick, revisit = short
    assert tick(cap).events_emitted == 0
    before = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
    assert "Observed" not in json.dumps(before) and _PAGE not in json.dumps(before)
    revisit(2)
    if split:
        assert tick(cap).events_emitted == 0
    revisit(3)
    assert not tick(cap).skipped_errors
    assert sorted(_ids(store)) == [1, 2, 3]
    assert tick(cap).events_emitted == 0
    cursor = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
    assert "pending_visits" not in cursor and cursor["last_visit_id"] == 3
    report = capture_audit.compare_capture(store.data_dir, "browser", settle_minutes=0)
    assert report["counts"]["eligible"] == report["counts"]["matched"] == 3


@pytest.mark.parametrize("change", [
    "count_only", "wrong_increment", "synced", "subframe", "older", "title", "url", "expired",
    "policy", "annotation", "no_title", "future",
])
def test_inconclusive_revisit_never_recovers_the_first_visit(short, change, monkeypatch):
    _, db, store, tick, revisit = short
    if change == "no_title":
        db.executescript("UPDATE urls SET title=''")
    assert tick().events_emitted == 0
    if change != "count_only":
        revisit(2)
    if change not in ("count_only", "wrong_increment"):
        revisit(3)
    mutations = {
        "synced": "UPDATE visits SET originator_cache_guid='synced' WHERE id=2",
        "subframe": "UPDATE visits SET transition=3 WHERE id=2",
        "older": "UPDATE visits SET visit_time=visit_time-3000000 WHERE id=2",
        "future": "UPDATE visits SET visit_time=visit_time+30000000 WHERE id=2",
        "title": "UPDATE urls SET title='Changed'",
        "url": "UPDATE urls SET url=url||'/another'",
        "no_title": "UPDATE urls SET title='Observed'",
        "annotation": "CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY,search_terms TEXT);"
                      "INSERT INTO content_annotations VALUES(1,'query')",
    }
    db.executescript("UPDATE urls SET visit_count=3;" + mutations.get(change, ""))
    if change == "expired":
        later = time.time() + 121
        monkeypatch.setattr(time, "time", lambda: later)
    if change == "policy":
        browser.save_browser_config(store.data_dir / "browser_config.json", {"sync_search_queries": False})
    assert not tick().skipped_errors
    assert all(r["context"].get("visit_id") != 1 for r in store.list_raw(agent=False))
    assert 1 not in _ids(store)


def test_replayed_checkpoint_cannot_restore_a_withdrawn_short_visit(short):
    src, _, store, tick, revisit = short
    assert tick().events_emitted == 0
    cp = store.get_collector_checkpoint("browser", src.source_key)
    revisit(2)
    revisit(3)
    tick()
    first = next(r for r in store.list_raw(agent=False) if r["context"]["visit_id"] == 1)
    store.delete_raw(first["id"])
    store.set_collector_checkpoint("browser", src.source_key, inode=cp["inode"], cursor=cp["cursor"])
    tick()
    assert sorted(_ids(store)) == [2, 3]
