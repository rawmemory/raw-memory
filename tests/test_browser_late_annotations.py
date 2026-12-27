"""An annotation may follow a newly delivered local page, never a prior edition."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import pytest
from test_browser_history_integrity import _PAGE, _insert, _source, _sync

from context_collectors import browser, capture_coverage
from context_collectors.registry import set_builtin_module_config
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.models import PrivacyRuleIn
from context_hub.store import HubStore


@pytest.fixture
def history(tmp_path, monkeypatch):
    src = _source(tmp_path / "profile")
    monkeypatch.setattr(browser, "discover_browser_sources", lambda _: [src])
    monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", "test-device")
    _insert(src, [_PAGE], time.time_ns() // 1_000_000 - 5_000)
    with closing(sqlite3.connect(src.db_path)) as db, closing(HubStore(tmp_path / "hub")) as store:
        db.executescript("""
            PRAGMA journal_mode=WAL;
            ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 0;
            ALTER TABLE visits ADD COLUMN originator_cache_guid TEXT DEFAULT '';
            ALTER TABLE visits ADD COLUMN transition INTEGER DEFAULT 0;
            CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
            CREATE TABLE keyword_search_terms(url_id INTEGER PRIMARY KEY, term TEXT);
        """)

        def tick(**kwargs):
            collector = browser.BrowserHistoryCollector(data_dir=store.data_dir, **kwargs)
            report = _sync(store, collector)
            assert report.status == "ok" and not report.skipped_errors
            return report

        yield src, db, store, tick


def _mark(db):
    db.executescript("INSERT INTO content_annotations VALUES(1,'glacier journal')")


def _saved(src, store):
    return store.get_collector_checkpoint("browser", src.source_key)


@pytest.mark.parametrize("dwell", [0, 20_000_000])
def test_late_native_annotation_after_page_is_independent_local_evidence_once(history, dwell, monkeypatch):
    src, db, store, tick = history
    db.executescript(f"UPDATE visits SET visit_duration={dwell}")
    assert tick().created == 1
    page, = store.list_raw(agent=False)
    cursor = _saved(src, store)["cursor"]
    assert set(cursor["pending_annotations"]) == {"1"}
    assert all(text not in json.dumps(cursor) for text in (_PAGE, "Observed", "test-device", page["id"]))
    db.executescript("UPDATE visits SET visit_duration=20000000")
    assert not tick().events_emitted
    assert _saved(src, store)["cursor"]["pending_annotations"] == cursor["pending_annotations"]
    _mark(db)
    queries = []
    read = browser._snapshot_sqlite_run

    def traced(path, fn, **kwargs):
        def query(conn):
            conn.set_trace_callback(queries.append)
            return fn(conn)
        return read(path, query, **kwargs)

    with monkeypatch.context() as check:
        check.setattr(browser, "_snapshot_sqlite_run", traced)
        report = tick()
    assert report.created == report.events_emitted == 1 and not report.updated
    assert report.profiles[0]["rows_scanned"] == 0
    assert sum("WHERE v.id IN (1)" in q for q in queries) == 1
    assert not any("ORDER BY v.id ASC" in q and "v.id > 1" not in q for q in queries)
    assert "pending_annotations" not in _saved(src, store)["cursor"]
    results = {r["kind"]: r for r in store.list_raw(agent=False)}
    assert results["page_visit"] == page
    search = results["search_query"]
    assert search["context"]["search_source"] == "content_annotations"
    assert search["context"]["search_query"] == "glacier journal"
    assert search["context"]["visit_id"] == 1 and search["t_start"] == page["t_start"]
    assert search["privacy"]["tier"] == "shareable"
    assert search["privacy"]["locked"] and search["privacy"]["device_bound"]
    report = capture_coverage.report(
        store.data_dir, ["browser"], compare=True, since_ms=page["t_start"],
        through_ms=time.time_ns() // 1_000_000,
    )
    assert report["status"] == "observed_match"
    assert report["channels"][0]["counts"]["matched"] == 2
    db.executescript("UPDATE content_annotations SET search_terms='another term'")
    assert not tick().events_emitted


@pytest.mark.parametrize("change", [
    "delete", "restricted", "expired", "local_rule", "rule_roundtrip", "pause", "pause_roundtrip",
    "module", "module_roundtrip", "exclude", "search_off", "search_roundtrip", "new_device",
    "clock", "synced", "title", "url", "transition", "visit_count", "keyword", "invalid_config",
    "revision_failed", "revision_invalid", "unknown_table", "bad_parent", "late_rule", "late_pause",
])
def test_uncertain_annotation_never_replays_or_edits_page(history, change, monkeypatch):
    src, db, store, tick = history
    assert tick().created == 1
    page, = store.list_raw(agent=False)
    before = _saved(src, store)
    assert before["cursor"]["pending_annotations"]
    _mark(db)
    config = store.data_dir / "browser_config.json"
    pause = store.data_dir / "privacy_pause.json"

    def rule():
        return store.upsert_privacy_rule(PrivacyRuleIn(
            scope="domain", match_value="example.org", default_tier="local_only", priority=1,
        ))

    if change == "delete":
        store.delete_raw(page["id"])
    elif change == "restricted":
        store.update_raw_privacy(page["id"], "local_only")
    elif change == "expired":
        with closing(sqlite3.connect(store.db_path)) as hub, hub:
            hub.execute("UPDATE raw_events SET valid_until=1")
    elif change == "local_rule":
        rule()
    elif change == "rule_roundtrip":
        store.delete_privacy_rule(rule()["id"])
    elif change in ("pause", "pause_roundtrip"):
        pause.write_text('{"paused":true}')
        if change == "pause_roundtrip":
            pause.write_text('{"paused_until_ms":0,"updated_at_ms":42}')
    elif change in ("module", "module_roundtrip"):
        set_builtin_module_config(store.data_dir, "browser", enabled=False)
        if change == "module_roundtrip":
            set_builtin_module_config(store.data_dir, "browser", enabled=True)
    elif change == "exclude":
        config.write_text('{"blocked_domains":["example.org"]}')
    elif change in ("search_off", "search_roundtrip"):
        config.write_text('{"sync_search_queries":false}')
        if change == "search_roundtrip":
            config.write_text('{"sync_search_queries":true}')
    elif change == "new_device":
        monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", "test-device-2")
    elif change == "clock":
        later = time.time() + 121
        monkeypatch.setattr(time, "time", lambda: later)
    elif change == "invalid_config":
        pause.write_text("{}")
    elif change in ("revision_failed", "revision_invalid"):
        def failed():
            if change == "revision_invalid":
                return False
            raise sqlite3.OperationalError("simulated read error")
        monkeypatch.setattr(store, "privacy_rules_revision", failed)
    elif change == "bad_parent":
        before["cursor"]["pending_annotations"]["1"][2] = "a" * 64
        store.set_collector_checkpoint("browser", src.source_key, inode=before["inode"], cursor=before["cursor"])
    elif change in ("late_rule", "late_pause"):
        emit = browser.LateVisits.emit

        def race(*args):
            if change == "late_pause":
                pause.write_text('{"paused":true}')
            else:
                store.delete_privacy_rule(rule()["id"])
            return emit(*args)

        monkeypatch.setattr(browser.LateVisits, "emit", race)
    else:
        db.executescript({
            "synced": "UPDATE visits SET originator_cache_guid='foreign'",
            "title": "UPDATE urls SET title='Different'",
            "url": "UPDATE urls SET url=url||'#other'",
            "transition": "UPDATE visits SET transition=1",
            "visit_count": "UPDATE urls SET visit_count=visit_count+1",
            "keyword": "INSERT INTO keyword_search_terms VALUES(1,'glacier journal')",
            "unknown_table": "DROP TABLE content_annotations",
        }[change])
    original = store.list_raw(agent=False)
    assert not tick().events_emitted
    assert store.list_raw(agent=False) == original
    assert "pending_annotations" not in _saved(src, store)["cursor"]


def test_new_native_generation_cannot_claim_an_old_page(history):
    src, db, store, tick = history
    tick()
    original, = store.list_raw(agent=False)
    assert _saved(src, store)["cursor"]["pending_annotations"]
    db.executescript("UPDATE visits SET visit_time=visit_time+1000000")
    _mark(db)
    report = tick()
    # ID reuse follows normal fresh ingestion, not a retry of the prior page.
    assert report.profiles[0]["visit_ids_reused"] and report.created == 2 and not report.updated
    assert "pending_annotations" not in _saved(src, store)["cursor"]
    rows = store.list_raw(agent=False)
    assert original in rows and len(rows) == 3
    assert all(r["t_start"] == original["t_start"] + 1000 for r in rows if r != original)


def test_existing_delivery_cannot_authorize_a_new_candidate(history):
    src, db, store, tick = history
    # A crash can leave a completed Hub delivery and no collector checkpoint.
    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = reader._read_chromium(src, 0, policy=reader._load_policy())
    assert store.ingest_batch(events)["created"] == 1
    assert not tick().created
    assert "pending_annotations" not in _saved(src, store)["cursor"]
    _mark(db)
    assert not tick().events_emitted


def test_copied_archive_is_not_the_same_database(history, tmp_path):
    src, db, store, tick = history
    tick()
    assert _saved(src, store)["cursor"]["pending_annotations"]
    copy = tmp_path / "restored"
    copy.mkdir()
    with closing(sqlite3.connect(store.db_path)) as live, closing(sqlite3.connect(copy / "hub.sqlite3")) as clone:
        live.backup(clone)
    _mark(db)
    with closing(HubStore(copy)) as restored:
        assert not _sync(restored, browser.BrowserHistoryCollector(data_dir=copy)).events_emitted
        assert "pending_annotations" not in _saved(src, restored)["cursor"]
    assert tick().created == 1


@pytest.mark.parametrize("previous", ["search", "deleted", "restricted", "day", "withdrawn_day", "rebuild"])
def test_stale_annotation_receipt_cannot_revive_a_search(history, previous):
    src, db, store, tick = history
    tick()
    saved = _saved(src, store)
    _mark(db)
    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    events, _, _ = reader._read_chromium(src, 0, policy=reader._load_policy())
    search, = (event for event in events if event.kind == "search_query")
    if previous in ("day", "withdrawn_day"):
        search.provenance.source_id = search.provenance.source_id.partition(":v")[0]
        search.t_start -= 1_000
    raw_id = store.ingest_event(search)["event"]["id"]
    if previous in ("deleted", "withdrawn_day", "rebuild"):
        store.delete_raw(raw_id)
    if previous == "restricted":
        store.update_raw_privacy(raw_id, "local_only")
    if previous == "rebuild":
        store.rebuild_from_l0()
    store.set_collector_checkpoint("browser", src.source_key, inode=saved["inode"], cursor=saved["cursor"])
    existing = store.list_raw(agent=False)
    assert not tick().events_emitted
    assert store.list_raw(agent=False) == existing


@pytest.mark.parametrize("initial", ["grouped", "restricted", "search_off", "ambiguous", "keyword", "old", "synced"])
def test_only_new_single_pages_without_search_are_candidates(history, initial):
    src, db, store, tick = history
    if initial == "search_off":
        tick(include_searches=False)
    elif initial == "restricted":
        store.upsert_privacy_rule(PrivacyRuleIn(
            scope="domain", match_value="example.org", default_tier="local_only", priority=1,
        ))
        tick()
    else:
        db.executescript({
            "grouped": "INSERT INTO visits(id,url,visit_time) SELECT 2,1,visit_time+1000 FROM visits",
            "ambiguous": "DROP TABLE content_annotations; CREATE TABLE content_annotations(visit_id INTEGER,search_terms TEXT)",
            "keyword": "INSERT INTO keyword_search_terms VALUES(1,'glacier journal')",
            "old": "UPDATE visits SET visit_time=visit_time-121000000",
            "synced": "UPDATE visits SET originator_cache_guid='foreign'",
        }[initial])
        tick()
    assert "pending_annotations" not in _saved(src, store)["cursor"]
    _mark(db)
    assert not tick().events_emitted


def test_annotations_share_the_existing_limit_and_cannot_be_sent_to_another_sink(history):
    src, db, store, tick = history
    with db:
        for i in range(2, 42):
            db.execute("INSERT INTO urls VALUES(?, ?, 'Observed', 1)", (i, f"{_PAGE}/{i}"))
            db.execute("INSERT INTO visits(id,url,visit_time) SELECT ?,?,visit_time+? FROM visits WHERE id=1",
                       (i, i, i * 1000))
        db.execute("UPDATE urls SET title='' WHERE id <= 4")
    tick()
    before = _saved(src, store)["cursor"]
    assert len(before["pending_visits"]) == 4
    assert len(before["pending_annotations"]) == 28
    db.executescript("INSERT INTO content_annotations SELECT id,'glacier journal' FROM visits")

    class Forwarder(DirectHubSink):
        def emit_batch(self, name, events):
            pytest.fail("Nonlocal sinks cannot receive late annotations")

    reader = browser.BrowserHistoryCollector(data_dir=store.data_dir)
    assert not reader.sync(Forwarder(store), HubCheckpointStore(store)).events_emitted
    after = _saved(src, store)["cursor"]
    assert "pending_annotations" not in after and "pending_visits" not in after
