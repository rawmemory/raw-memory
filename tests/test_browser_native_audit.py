"""Only synthetic on-disk browser histories and temporary local archives."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from test_browser_history_integrity import _PAGE, _insert, _source, _sync

from context_collectors import browser, capture_audit
from context_hub.store import HubStore


@pytest.fixture
def native(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = _source(tmp_path / "profile")
    monkeypatch.setattr(browser, "discover_browser_sources", lambda _: [src])
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(data_dir=store.data_dir)
        yield src, store, collector, int(time.time()) * 1000 - 3_600_000


@pytest.mark.parametrize("schema", [
    "CREATE TABLE content_annotations(other_id INTEGER, search_terms TEXT);",
    "CREATE TABLE keyword_search_terms(url_id INTEGER, normalized_term TEXT);",
])
def test_missing_optional_search_columns_do_not_lose_direct_evidence(native, schema):
    src, store, collector, at = native
    _insert(src, [_PAGE, "https://www.google.com/search?q=synthetic+term"], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript(schema)
    report = _sync(store, collector)
    assert report.created == 2 and report.skipped_errors == 0
    assert {e["kind"] for e in store.list_raw()} == {"page_visit", "search_query"}
    result = capture_audit.compare_capture(store.data_dir, "browser")
    assert result["counts"]["eligible"] == result["counts"]["matched"] == 2


@pytest.mark.parametrize("cap", [1, 100])
def test_ambiguous_annotations_never_duplicate_a_visit_or_invent_a_search(native, cap, monkeypatch):
    src, store, collector, at = native
    collector.max_events_per_source = cap
    monkeypatch.setattr(capture_audit, "MAX_VISITS", cap)
    _insert(src, [_PAGE, _PAGE + "/another"], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("""
            CREATE TABLE content_annotations(visit_id INTEGER, search_terms TEXT);
            INSERT INTO content_annotations VALUES(1,'first'),(1,'second'),(2,'specific');
        """)
    report = _sync(store, collector)
    assert report.profiles[0]["rows_scanned"] == 2
    assert {e["context"].get("search_query") for e in store.list_raw()} == {None, "specific"}
    assert report.created == 3
    result = capture_audit.compare_capture(store.data_dir, "browser")
    assert result["counts"]["matched"] == result["counts"]["eligible"] == 3
    assert result["sources"]["distinct_visits"] == 2


def test_expired_group_never_proves_a_current_receipt_or_weak_time_match(native):
    src, store, collector, at = native
    _insert(src, [_PAGE, _PAGE], at)
    _insert(src, [_PAGE + "/kept"], at + 150_000, first_id=3)
    events, _, _ = collector._read_chromium(src, 0, policy=collector._load_policy())
    assert len(events) == 2
    events[0].context["valid_until"] = int(time.time() * 1000) - 60_000
    for event in events:
        store.ingest_event(event)
    store.set_collector_checkpoint("browser", src.source_key)
    report = capture_audit.compare_capture(store.data_dir, "browser")
    assert report["counts"] == dict(eligible=3, matched=1, time_only=0, unmatched=2, deleted=0)
    assert report["sources"]["grouped_visits"] == 0
    assert report["sources"]["fully_matched_visits"] == 1


@pytest.mark.parametrize("malformed", ["search", "outside", "parent"])
def test_untrusted_group_membership_never_proves_another_visit(native, malformed):
    src, store, collector, at = native
    url = "https://www.google.com/search?q=synthetic" if malformed == "search" else _PAGE
    _insert(src, [url], at)
    child_t = at + (130_000 if malformed == "outside" else 10_000)
    _insert(src, [url], child_t, first_id=2)
    events, _, _ = collector._read_chromium(src, 0, policy=collector._load_policy(), group_visits=False)
    parent = events[0]
    parent.context["visits"] = [
        {"visit_id": 99 if malformed == "parent" else 1, "t_start": at, "dwell_ms": 0},
        {"visit_id": 2, "t_start": child_t, "dwell_ms": 0},
    ]
    store.ingest_event(parent)
    store.set_collector_checkpoint("browser", src.source_key)
    report = capture_audit.compare_capture(store.data_dir, "browser")
    assert report["counts"] == dict(eligible=2, matched=1, time_only=0, unmatched=1, deleted=0)
    assert report["sources"]["grouped_visits"] == 0
