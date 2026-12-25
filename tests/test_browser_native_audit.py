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
@pytest.mark.parametrize(("declaration", "second"), [
    ("INTEGER", 1), ("PRIMARY KEY", "1"), ("TEXT PRIMARY KEY", "1.0"),
])
def test_ambiguous_annotations_never_duplicate_a_visit_or_invent_a_search(native, cap, declaration, second, monkeypatch):
    src, store, collector, at = native
    collector.max_events_per_source = cap
    monkeypatch.setattr(capture_audit, "MAX_VISITS", cap)
    _insert(src, [_PAGE, _PAGE + "/another"], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.execute(f"CREATE TABLE content_annotations(visit_id {declaration}, search_terms TEXT)")
        db.executemany("INSERT INTO content_annotations VALUES(?, ?)",
                       [(1, "first"), (second, "second"), (2, "specific"), ("2tail", "invalid")])
        db.commit()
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


@pytest.mark.parametrize(("source", "text"), [
    ("metadata", "A publisher description that contains well over forty characters."),
    ("empty", "A note added while saving an empty page."),
    ("dom", "Loading..."),
    ("dom", "# Heading"),
    ("dom", ""),
])
def test_markdown_label_does_not_prove_a_body(native, source, text):
    _, store, collector, at = native
    store.ingest_event({
        "source": "browser", "kind": "page_pin", "t_start": at, "t_end": at, "actor": "self",
        "content": {"title": "Heading", "text": text, "summary": "A fallback", "format": "markdown"},
        "context": {"content_source": source, "extractor": "dom_markdown"},
        "provenance": {"connector": "browser-mv3", "source_id": "synthetic-pin"},
    })
    assert collector.doctor()["markdown_coverage"] == dict(
        total_events=1, markdown_events=0, coverage_ratio=0.0, extractor_counts={},
    )


def test_markdown_coverage_counts_only_live_evidence_with_a_known_format(native):
    src, store, collector, at = native
    _insert(src, [_PAGE], at)
    assert _sync(store, collector).created == 1
    for i, context in enumerate([
        {"content_source": "dom", "extractor": "defuddle", "format": "markdown"},
        {"content_source": "dom", "extractor": "defuddle", "format": "markdown", "valid_until": at + 5000},
        {"content_source": "dom", "extractor": "defuddle", "format": "plain_text"},
        {},
        {"body_enriched": True, "extractor": "plain_text"},
        {"content_source": "metadata_only", "format": "markdown"},
        {"extractor": "readability_gfm"},
    ]):
        store.ingest_event({
            "source": "browser", "kind": "page_read", "t_start": at + i, "t_end": at + i, "actor": "self",
            "content": {"title": "Heading", "text": "# Heading\n\nA synthetic body longer than forty characters."},
            "context": context,
            "provenance": {"connector": "browser-mv3", "source_id": f"synthetic-{i}"},
        })
    assert capture_audit.compare_capture(store.data_dir, "browser")["counts"]["matched"] == 1
    assert collector.doctor()["markdown_coverage"] == dict(
        total_events=7, markdown_events=2, coverage_ratio=0.2857, extractor_counts={"defuddle": 1, "readability_gfm": 1},
    )


def test_history_receipt_and_stored_coverage_agree_on_placeholder_body(native):
    src, store, collector, at = native
    _insert(src, [_PAGE, _PAGE + "/real"], at)
    browser.save_browser_config(store.data_dir / "browser_config.json", {"enrich_public_bodies": True})

    def offline(url, **kwargs):
        return {"markdown": "Loading..." if url == _PAGE else "# A complete article\n\nIts body text."}

    collector._article_fetcher = offline
    report = _sync(store, collector)
    assert report.total_events == report.created == 2
    assert report.markdown_events == 1
    assert report.to_dict()["markdown_coverage"] == collector.doctor()["markdown_coverage"]
    original = next(row for row in store.list_raw() if row["context"]["visit_id"] == 1)
    assert original["context"]["content_source"] == "metadata_only"
    assert not original["context"].get("body_enriched")
    assert original["content"]["text"] == f"Observed\n{_PAGE}"
    assert original["content"]["summary"].startswith("Observed")


@pytest.mark.parametrize("issue", ["broken", "empty"])
def test_linked_wal_cannot_reuse_a_clean_checkpoint(native, issue):
    src, store, collector, at = native
    _insert(src, [_PAGE], at)
    assert _sync(store, collector).created == 1
    before = store.get_collector_checkpoint("browser", src.source_key)
    wal = Path(f"{src.db_path}-wal")
    target = src.db_path.with_name("other")
    if issue == "empty":
        target.touch()
    wal.symlink_to(target)
    report = _sync(store, collector)
    assert report.profiles[0]["status"] == "wal_unreadable"
    assert report.to_dict()["has_gaps"] and not report.events_emitted
    assert store.get_collector_checkpoint("browser", src.source_key) == before
    wal.unlink()
    assert _sync(store, collector).profiles[0]["status"] == "unchanged"


def test_ready_retries_survive_a_burst_of_unsettled_visits(native):
    src, store, collector, _ = native
    at = int(time.time() * 1000) - 1_000
    _insert(src, [f"{_PAGE}/{i}" for i in range(32)], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("UPDATE urls SET title=''")
        assert _sync(store, collector).created == 0
        _insert(src, [f"{_PAGE}/new/{i}" for i in range(5)], at + 250, first_id=33)
        db.executescript("UPDATE urls SET title=CASE WHEN id<=32 THEN 'Ready' ELSE '' END")
        assert _sync(store, collector).created == 32
        cursor = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
        assert cursor["last_visit_id"] == 37
        assert set(cursor["pending_visits"]) == {str(i) for i in range(33, 38)}
        db.executescript("UPDATE urls SET title='Ready'")
        assert _sync(store, collector).created == 5
        assert _sync(store, collector).events_emitted == 0


def test_retry_does_not_merge_with_a_new_visit_to_the_same_page(native):
    src, store, collector, _ = native
    at = int(time.time() * 1000) - 1_000
    _insert(src, [_PAGE], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("UPDATE urls SET title=''")
        assert _sync(store, collector).created == 0
        db.executescript("UPDATE urls SET title='Ready'")
    _insert(src, [_PAGE], at + 250, first_id=2)
    assert _sync(store, collector).created == 2
    assert {e["context"]["visit_id"] for e in store.list_raw()} == {1, 2}


@pytest.mark.parametrize(("declaration", "second"), [("INTEGER", 1), ("TEXT PRIMARY KEY", "1.0")])
def test_ambiguous_late_annotation_does_not_erase_other_pending_visits(native, declaration, second):
    src, store, collector, _ = native
    at = int(time.time() * 1000) - 1_000
    _insert(src, [f"{_PAGE}/{i}" for i in range(32)], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("UPDATE urls SET title=''")
        db.execute(f"CREATE TABLE content_annotations(visit_id {declaration}, search_terms TEXT)")
        assert _sync(store, collector).created == 0
        db.execute("UPDATE urls SET title='Ready'")
        db.executemany("INSERT INTO content_annotations VALUES(?, ?)", [(1, "first"), (second, "second")])
        db.commit()
    assert _sync(store, collector).created == 31
    assert {e["context"]["visit_id"] for e in store.list_raw(limit=40)} == set(range(2, 33))


def test_noncanonical_retry_id_is_not_an_alias_for_a_visit(native):
    src, store, collector, _ = native
    _insert(src, [_PAGE], int(time.time() * 1000) - 1_000)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("UPDATE urls SET title=''")
        assert _sync(store, collector).created == 0
        cp = store.get_collector_checkpoint("browser", src.source_key)
        cursor = cp["cursor"]
        cursor["pending_visits"] = {"01": cursor["pending_visits"]["1"]}
        store.set_collector_checkpoint("browser", src.source_key, inode=cp["inode"], cursor=cursor)
        db.executescript("UPDATE urls SET title='Ready'")
    assert not _sync(store, collector).events_emitted
    assert "pending_visits" not in store.get_collector_checkpoint("browser", src.source_key)["cursor"]


@pytest.mark.parametrize("protected", [None, "keyword", "annotation", "keyword_deleted", "annotation_deleted"])
def test_late_annotation_uses_current_identity_but_checks_both_daily_controls(native, protected):
    src, store, collector, _ = native
    at = int(time.time() * 1000) - 30_000
    _insert(src, [_PAGE], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("""
            UPDATE urls SET title='';
            CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
            CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
        """)
        assert _sync(store, collector).created == 0
        db.executescript("INSERT INTO content_annotations VALUES(1,'specific')")
        (old_retry,), _, _ = collector._read_chromium(src, 0, policy=collector._load_policy())
        db.executescript("INSERT INTO keyword_search_terms VALUES(1,'shared')")
    (current,), _, _ = collector._read_chromium(src, 0, policy=collector._load_policy())
    assert old_retry.provenance.source_id != current.provenance.source_id
    if protected:
        legacy = current if protected.startswith("keyword") else old_retry
        legacy.provenance.source_id = legacy.provenance.source_id.partition(":v")[0]
        legacy.t_start = legacy.t_end = at + 1_000
        prior = store.ingest_event(legacy)["event"]
        if protected.endswith("_deleted"):
            store.delete_raw(prior["id"])
        else:
            store.update_raw_privacy(prior["id"], "local_only")
        assert _sync(store, collector).events_emitted == 0
        return
    assert _sync(store, collector).created == 1
    row, = store.list_raw()
    assert row["context"]["search_source"] == "content_annotations"
    assert row["context"]["search_query"] == "specific"
    store.delete_raw(row["id"])
    report = capture_audit.compare_capture(store.data_dir, "browser", settle_minutes=0)
    assert report["by_kind"]["search_query"]["deleted"] == 1
    assert row["provenance"]["source_id"] == current.provenance.source_id


@pytest.mark.parametrize("value", ["Loading...", "# Existing", "正在加载页面", _PAGE, "  "])
def test_unusable_refetch_preserves_prior_body_and_metadata(value):
    content = {"title": "Existing", "text": "Earlier article", "url": _PAGE, "summary": "Earlier summary"}
    context = {"content_source": "public_refetch", "content_observed_at_ms": 100}
    before = (content.copy(), context.copy())
    assert not browser.attach_public_article(content, context, {"markdown": value})
    assert (content, context) == before


def test_waiting_short_visits_are_counted_only_when_first_scanned(native):
    src, store, collector, _ = native
    at = int(time.time() * 1000) - 10_000
    _insert(src, [_PAGE, _PAGE + "/second"], at)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 1000000;")
        first = _sync(store, collector).profiles[0]
        assert first["rows_scanned"] == first["filtered_short"] == 2
        db.executescript("""
            INSERT INTO urls VALUES(3,'https://example.org/article','Ready',1);
            INSERT INTO visits SELECT 3,3,visit_time+5000,'Ready',8000000 FROM visits WHERE id=1;
        """)
        second = _sync(store, collector).profiles[0]
        assert second["rows_scanned"] == second["events_emitted"] == 1
        assert second["filtered_short"] == 0
        db.executescript("UPDATE visits SET visit_duration=8000000 WHERE id<=2")
        third = _sync(store, collector).profiles[0]
        assert third["events_emitted"] == 2 and third["rows_scanned"] == third["filtered_short"] == 0


def test_audit_accepts_writer_groups_at_both_inclusive_limits(native):
    src, store, collector, at = native
    _insert(src, [_PAGE], at)
    _insert(src, [_PAGE] * 32, at + 120_000, first_id=2)
    _insert(src, [_PAGE], at + 240_001, first_id=34)
    assert _sync(store, collector).created == 3
    result = capture_audit.compare_capture(store.data_dir, "browser")
    assert result["counts"]["matched"] == result["sources"]["distinct_visits"] == 34
    assert result["sources"]["grouped_visits"] == 31
