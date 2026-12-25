"""Synthetic Chromium WAL, with a first observation before URL metadata settles."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_browser_history_integrity import _PAGE, _insert, _source, _sync

from context_collectors import browser
from context_hub.store import HubStore


@pytest.fixture()
def history(tmp_path: Path):
    src = _source(tmp_path)
    _insert(src, [_PAGE], int(time.time() * 1000) - 1_000)
    hub = tmp_path / "hub"
    with closing(HubStore(hub)) as store, closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
            UPDATE urls SET title='';
        """)
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
        yield src, store, conn, collector


@pytest.mark.parametrize("settled", ["title", "annotation", "both", "duration"])
def test_undelivered_visit_settles_once(history, settled: str) -> None:
    src, store, conn, collector = history
    if settled == "duration":
        conn.executescript("ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 0")
        conn.executescript("UPDATE urls SET title='Observed'; UPDATE visits SET visit_duration=1000000;")
    assert _sync(store, collector).events_emitted == 0
    before = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
    assert before["last_visit_id"] == 1
    assert "docs.example.org" not in json.dumps(before)
    with conn:
        if settled in {"title", "both"}:
            conn.execute("UPDATE urls SET title='Observed'")
        if settled in {"annotation", "both"}:
            conn.execute("INSERT INTO content_annotations VALUES(1,'Observed query')")
        if settled == "duration":
            conn.execute("UPDATE visits SET visit_duration=6000000")
    assert _sync(store, collector).created == (2 if settled == "both" else 1)
    rows = store.list_raw(sources=["browser"])
    assert {row["context"]["visit_id"] for row in rows} == {1}
    if settled in {"annotation", "both"}:
        assert any(row["context"].get("search_source") == "content_annotations" for row in rows)
    after = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
    assert after["last_visit_raw"] == before["last_visit_raw"]
    conn.executescript("UPDATE urls SET title='Changed'; INSERT OR REPLACE INTO content_annotations VALUES(1,'Late');")
    assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize("previous", ["delivered", "deleted", "restricted", "search_only"])
def test_stale_checkpoint_cannot_replay(history, previous: str) -> None:
    src, store, conn, collector = history
    assert _sync(store, collector).events_emitted == 0
    saved = store.get_collector_checkpoint("browser", src.source_key)
    assert saved["cursor"]["pending_visits"]
    if previous == "search_only":
        conn.executescript("INSERT INTO content_annotations VALUES(1,'Original')")
    else:
        conn.executescript("UPDATE urls SET title='Original'")
    assert _sync(store, collector).created == 1
    original = store.list_raw(sources=["browser"])[0]
    if previous == "deleted":
        store.delete_raw(original["id"])
    if previous == "restricted":
        store.update_raw_privacy(original["id"], "local_only")
    # Simulate a crash after local ingest and before the checkpoint write.
    store.set_collector_checkpoint("browser", src.source_key, inode=saved["inode"], cursor=saved["cursor"])
    conn.executescript("UPDATE urls SET title='Modified'; INSERT OR REPLACE INTO content_annotations VALUES(1,'New')")
    assert _sync(store, collector).events_emitted == 0
    rows = store.list_raw(sources=["browser"])
    if previous == "deleted":
        assert not rows
    else:
        assert len(rows) == 1
        assert rows[0]["content"] == original["content"]
        if previous == "restricted":
            assert rows[0]["privacy"]["tier"] == "local_only"


@pytest.mark.parametrize("initial", [
    {"blocked_domains": ["example.org"]},
    {"local_only_domains": ["example.org"]},
    {"sync_search_queries": False},
    {"enrich_public_bodies": True},
])
def test_expanded_policy_does_not_recover_skipped_rows(history, initial: dict) -> None:
    src, store, conn, collector = history
    collector._config_path.write_text(json.dumps(initial))
    assert _sync(store, collector).events_emitted == 0
    collector._config_path.write_text("{}")
    conn.executescript("UPDATE urls SET title='Modified'; INSERT INTO content_annotations VALUES(1,'New')")
    assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize("change", [
    "url", "revisit", "sync_off", "policy_rewritten", "blocked", "restricted", "expired",
    "missing", "keyword_only", "manual_opt_in", "user_rule", "channel", "paused",
])
def test_pending_requires_same_visit_and_continuous_permission(history, change: str, monkeypatch) -> None:
    src, store, conn, collector = history
    if change == "manual_opt_in":
        collector._include_searches = False
    if change == "policy_rewritten":
        collector._config_path.write_text("{}")
    assert _sync(store, collector).events_emitted == 0
    assert store.get_collector_checkpoint("browser", src.source_key)["cursor"]["pending_visits"]
    if change == "url":
        conn.executescript("UPDATE urls SET url=url || '#substituted'")
    elif change == "revisit":
        conn.executescript("UPDATE urls SET visit_count=3")
    elif change == "sync_off":
        collector._config_path.write_text('{"sync_search_queries":false}')
    elif change == "policy_rewritten":
        collector._config_path.write_text('{"disabled_browsers":["chrome"]}')
        assert not _sync(store, collector).sources_scanned
        collector._config_path.write_text("{}")
    elif change == "blocked":
        collector._config_path.write_text('{"blocked_domains":["example.org"]}')
    elif change == "restricted":
        collector._config_path.write_text('{"local_only_domains":["example.org"]}')
    elif change == "expired":
        later = time.time() + 121
        monkeypatch.setattr(time, "time", lambda: later)
    elif change == "missing":
        conn.executescript("DELETE FROM visits")
    elif change == "manual_opt_in":
        collector._include_searches = True
    elif change == "user_rule":
        from context_hub.models import PrivacyRuleIn

        store.upsert_privacy_rule(PrivacyRuleIn(scope="domain", match_value="example.org",
                                               default_tier="local_only", priority=1))
    elif change == "channel":
        from context_collectors.registry import set_builtin_module_config

        set_builtin_module_config(store.data_dir, "browser", enabled=False)
    elif change == "paused":
        (store.data_dir / "privacy_pause.json").write_text('{"paused":true}')
    if change == "keyword_only":
        conn.executescript("""
            CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
            INSERT INTO keyword_search_terms VALUES(1,'Other visit');
        """)
    else:
        conn.executescript("UPDATE urls SET title='Modified'; INSERT INTO content_annotations VALUES(1,'New')")
    assert _sync(store, collector).events_emitted == 0
    assert not store.list_raw(sources=["browser"])


def test_pending_is_bounded_and_does_not_move_cursor(history) -> None:
    src, store, conn, collector = history
    now = int(time.time() * 1000) - 1_000
    _insert(src, [f"{_PAGE}/{i}" for i in range(40)], now, first_id=2)
    conn.executescript("UPDATE urls SET title=''")
    assert _sync(store, collector).events_emitted == 0
    cursor = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
    assert len(cursor["pending_visits"]) == 32
    assert all(len(value) == 64 for value in cursor["pending_visits"].values())
    assert "docs.example.org" not in json.dumps(cursor)
    conn.executescript("UPDATE urls SET title='Recovered'")
    _insert(src, [_PAGE + "/last"], now + 100, first_id=42)
    assert _sync(store, collector).created == 33
    end = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
    assert end["last_visit_id"] == 42
    assert "pending_visits" not in end


def test_small_pages_drain_retries(history) -> None:
    src, store, conn, collector = history
    collector.max_events_per_source = 1
    _insert(src, [f"{_PAGE}/{i}" for i in range(4)], int(time.time() * 1000), first_id=2)
    conn.executescript("UPDATE urls SET title=''")
    assert _sync(store, collector).events_emitted == 0
    conn.executescript("UPDATE urls SET title='Recovered'")
    assert _sync(store, collector).created == 4
    assert _sync(store, collector).created == 1
    assert _sync(store, collector).events_emitted == 0


def test_nonlocal_receipt_cannot_authorize_retry(history) -> None:
    from context_collectors.runtime import DirectHubSink, HubCheckpointStore

    class Forwarder(DirectHubSink):
        def emit_batch(self, collector, events):
            pytest.fail("An unverified sink must never receive a late visit")

    src, store, conn, collector = history
    assert _sync(store, collector).events_emitted == 0
    conn.executescript("UPDATE urls SET title='Observed'")
    assert collector.sync(Forwarder(store), HubCheckpointStore(store)).events_emitted == 0
    assert "pending_visits" not in store.get_collector_checkpoint("browser", src.source_key)["cursor"]


def test_grouped_visit_cannot_be_replayed_as_a_search(history) -> None:
    src, store, conn, collector = history
    _insert(src, [_PAGE], int(time.time() * 1000), first_id=2)
    conn.executescript("UPDATE urls SET title=''")
    assert _sync(store, collector).events_emitted == 0
    conn.executescript("UPDATE urls SET title='Original'")
    grouped, _, _ = collector._read_chromium(src, 0, policy=collector._load_policy())
    assert len(grouped) == 1 and len(grouped[0].context["visits"]) == 2
    store.ingest_event(grouped[0])
    conn.executescript("INSERT INTO content_annotations VALUES(2,'Later')")
    assert _sync(store, collector).events_emitted == 0
    assert len(store.list_raw(sources=["browser"])) == 1


def test_restricted_legacy_search_also_excludes_late_page(history) -> None:
    src, store, conn, collector = history
    assert _sync(store, collector).events_emitted == 0
    conn.executescript("UPDATE urls SET title='Recovered'; INSERT INTO content_annotations VALUES(1,'Query')")
    events, _, _ = collector._read_chromium(src, 0, policy=collector._load_policy())
    query = next(e for e in events if e.kind == "search_query")
    query.provenance.source_id = query.provenance.source_id.partition(":v")[0]
    query.t_start -= 5_000
    query.t_end = query.t_start
    store.ingest_event(query)
    store.update_raw_privacy(store.list_raw(sources=["browser"])[0]["id"], "local_only")
    assert _sync(store, collector).events_emitted == 0
