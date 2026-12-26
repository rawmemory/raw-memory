"""A search-day receipt and page do not prove per-visit search collection or consent."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import pytest
from test_browser_history_integrity import _PAGE, _source, _sync
from test_capture_coverage import _audit

from context_collectors import browser, capture_audit, capture_coverage
from context_hub.store import HubStore

_DAY = 86_400_000
_TERM = "unit-private"
_ORIGINS = ("content_annotations", "keyword_search_terms", "url")


def _fixture(tmp_path, origin):
    home = tmp_path.resolve()
    _source(home / "Library/Application Support/Google/Chrome/Default")
    src, = browser.discover_browser_sources(home)
    with closing(sqlite3.connect(src.db_path)) as db:
        db.executescript("""
            CREATE TABLE content_annotations(visit_id INTEGER PRIMARY KEY, search_terms TEXT);
            CREATE TABLE keyword_search_terms(url_id INTEGER PRIMARY KEY, term TEXT);
            ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 20000000;
        """)
    now = time.time_ns() // 1_000_000
    noon = (now // _DAY - 1) * _DAY + _DAY // 2

    def add(index, *, dwell_ms=20_000):
        url = f"https://duckduckgo.com/?q={_TERM}" if origin == "url" else _PAGE
        stamp = (noon + index * 10_000 + 11_644_473_600_000) * 1000
        with closing(sqlite3.connect(src.db_path)) as db, db:
            db.execute("INSERT INTO urls VALUES(?,?,'Observed',1)", (index, url))
            db.execute("INSERT INTO visits VALUES(?,?,?,'Observed',?)", (index, index, stamp, dwell_ms * 1000))
            if origin == "content_annotations":
                db.execute("INSERT INTO content_annotations VALUES (?,?)", (index, _TERM))
            elif origin == "keyword_search_terms":
                db.execute("INSERT INTO keyword_search_terms VALUES (?,?)", (index, _TERM))

    return home, src, add


def _daily_writer(monkeypatch, *, change_source=False):
    # Reproduce the old per-batch day/term suppression at the collector boundary.
    seen = set()
    modern = browser._search_event

    def legacy(*args, **kwargs):
        event = modern(*args, **kwargs)
        if not event:
            return None
        daily = event.provenance.source_id.partition(":v")[0]
        if daily in seen:
            return None
        seen.add(daily)
        event.provenance.source_id = daily
        if change_source:
            event.context["search_source"] = "keyword_search_terms"
        return event

    monkeypatch.setattr(browser, "_search_event", legacy)


@pytest.mark.parametrize("origin", _ORIGINS)
@pytest.mark.parametrize("excluded_at_capture", [False, True])
def test_cli_distinguishes_current_source_but_never_infers_historical_permission(
    tmp_path, monkeypatch, origin, excluded_at_capture,
):
    home, src, add = _fixture(tmp_path, origin)
    add(1)
    if not excluded_at_capture:
        add(2)
    with closing(HubStore(home / "hub")) as store:
        config = store.data_dir / "browser_config.json"

        def tick(days=7):
            reader = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[src], since_days=days)
            return _sync(store, reader)

        with monkeypatch.context() as old:
            _daily_writer(old)
            assert tick().created == 2
        if excluded_at_capture:
            browser.save_browser_config(config, {"sync_search_queries": False})
            add(2)
            # A search URL is itself sensitive, so disabling searches also
            # filters that page. An ordinary page with annotations still exists.
            assert tick().created == int(origin != "url")
            browser.save_browser_config(config, {"sync_search_queries": True})
        for days in (7, 30, 90):
            assert not tick(days).events_emitted
        assert store.get_collector_checkpoint("browser", src.source_key)["cursor"]["last_visit_id"] == 2

    output = _audit(home, "--collector", "browser", "--compare", code=1)
    item, = output["channels"]
    assert item["status"] == "gaps" and output["status"] == "review"
    assert item["by_kind"]["search_query"]["matched"] == 1
    if excluded_at_capture and origin == "url":
        assert item["by_kind"]["page_visit"]["matched"] == 1
        assert item["gap_hints"]["search_query"]["legacy_day_with_page"] == 0
        assert item["history_review"] == {"review_only": 2, "automatic_replay": False}
        return
    assert item["by_kind"]["page_visit"]["matched"] == 2
    assert item["gap_hints"]["search_query"]["legacy_day_with_page"] == 1
    assert item["history_review"] == {
        "review_only": 1,
        "automatic_replay": False,
        "legacy_day_with_page": {
            "by_current_source": {key: int(key == origin) for key in _ORIGINS},
            "observed": ["same_day_term", "page_at_visit"],
            "unproven": ["search_at_visit", "original_search_permission", "unchanged_capture_policy"],
        },
    }
    assert _PAGE not in json.dumps(output)
    assert "history_review" not in _audit(home, "--collector", "browser")["channels"][0]


def test_time_only_is_not_a_second_missing_visit_or_replay_permission(tmp_path, monkeypatch):
    home, src, add = _fixture(tmp_path, "content_annotations")
    add(1)
    add(2)
    with closing(HubStore(home / "hub")) as store:
        with monkeypatch.context() as old:
            _daily_writer(old, change_source=True)
            reader = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[src])
            assert _sync(store, reader).created == 2
        daily, = [r for r in store.list_raw() if r["kind"] == "search_query"]
        old_id = daily["id"]
    row, = _audit(home, "--collector", "browser", "--compare")["channels"]
    assert row["counts"] == {"eligible": 4, "matched": 2, "deleted": 0, "time_only": 1, "unmatched": 1}
    review = row["history_review"]
    assert review["review_only"] == 2 and not review["automatic_replay"]
    assert review["time_only"]["unproven"] == ["same_visit_receipt"]
    assert review["changed_search_source"]["unproven"] == ["same_search_source"]
    with closing(HubStore(home / "hub")) as store:
        store.delete_raw(old_id)
        store.rebuild_from_l0()
    row, = _audit(home, "--collector", "browser", "--compare", code=0)["channels"]
    assert row["counts"]["deleted"] == 2
    assert "history_review" not in row


def test_later_counter_never_authorizes_replaying_an_earlier_short_visit(tmp_path):
    home, src, add = _fixture(tmp_path, None)
    add(1, dwell_ms=500)
    with closing(HubStore(home / "hub")) as store:
        reader = browser.BrowserHistoryCollector(data_dir=store.data_dir, sources=[src])
        assert not _sync(store, reader).created
        with closing(sqlite3.connect(src.db_path)) as db, db:
            db.execute("UPDATE urls SET visit_count=3 WHERE id=1")
        assert not _sync(store, reader).created
    row, = _audit(home, "--collector", "browser", "--compare")["channels"]
    assert row["history_review"] == {
        "review_only": 1, "automatic_replay": False,
        "possible_short_revisit": {"unproven": ["visit_count_at_capture"]},
    }


def test_history_review_labels_come_only_from_closed_projection(tmp_path, monkeypatch):
    home, src, add = _fixture(tmp_path, "content_annotations")
    add(1)
    add(2)
    monkeypatch.setattr(browser, "discover_browser_sources", lambda *_: [src])
    with closing(HubStore(home / "hub")) as store, monkeypatch.context() as old:
        _daily_writer(old)
        assert _sync(store, browser.BrowserHistoryCollector(data_dir=store.data_dir)).created == 2
    end = time.time_ns() // 1_000_000
    start = end - 3 * _DAY
    raw = capture_audit.compare_capture(home / "hub", "browser", since_ms=start, through_ms=end)
    raw["history_review"] = {"automatic_replay": True, "detail": _TERM}
    raw["legacy_day_by_current_source"][_TERM] = 123
    safe = capture_coverage._projection(raw, "browser", None, start, end)
    assert _TERM not in json.dumps(safe)
    assert safe["history_review"]["automatic_replay"] is False
    for spoof in (
        {"content_annotations": 1, "url": 1},  # Sum exceeds the ledger.
        {"content_annotations": 0, "url": 1},  # Wrong source despite a correct sum.
        {"content_annotations": True},         # Booleans cannot stand in for counts.
    ):
        raw["legacy_day_by_current_source"] = {**dict.fromkeys(_ORIGINS, 0), **spoof}
        with pytest.raises(ValueError):
            capture_coverage._projection(raw, "browser", None, start, end)


def test_reused_day_key_with_a_different_utc_date_is_unverified(tmp_path, monkeypatch):
    home, src, add = _fixture(tmp_path, "content_annotations")
    add(1)
    add(2)
    reader = browser.BrowserHistoryCollector(data_dir=home / "hub", sources=[src])
    with monkeypatch.context() as old:
        _daily_writer(old)
        events, _, _ = reader._read_chromium(src, 0, policy=reader._load_policy())
    with closing(HubStore(home / "hub")) as store:
        for event in events:
            if event.kind == "search_query":
                event.t_start -= _DAY
                event.t_end -= _DAY
            store.ingest_event(event)
        store.set_collector_checkpoint("browser", src.source_key)
    row, = _audit(home, "--collector", "browser", "--compare")["channels"]
    assert row["gap_hints"]["search_query"]["unverified"] == 2
    assert "legacy_day_with_page" not in row["history_review"]
