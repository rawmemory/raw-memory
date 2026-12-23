"""Offline browser evidence tests. All visits, sites and profiles are synthetic."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_collectors import browser, web_reader
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_eval import workbench_channels_vault
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

_ENGINES = {
    "chromium": ("chrome", "History", "urls", "visits", "url", "visit_time"),
    "safari": ("safari", "History.db", "history_items", "history_visits", "history_item", "visit_time"),
    "firefox": ("firefox", "places.sqlite", "moz_places", "moz_historyvisits", "place_id", "visit_date"),
}
_ORIGIN = {"Origin": "http://127.0.0.1:8765"}
_PAGE = "https://docs.example.org/page"


def _source(root: Path, engine: str = "chromium") -> browser.BrowserProfileSource:
    root.mkdir(parents=True, exist_ok=True)
    name, filename, pages, visits, page_id, stamp = _ENGINES[engine]
    db = root / filename
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(
            f"""
            CREATE TABLE {pages}(id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER);
            CREATE TABLE {visits}(id INTEGER PRIMARY KEY, {page_id} INTEGER, {stamp} NUMERIC, title TEXT);
            """
        )
    return browser.BrowserProfileSource(name, engine, "Default", db, root / "Bookmarks")


def _insert(src: browser.BrowserProfileSource, urls: list[str], at: int, first_id: int = 1) -> None:
    _, _, pages, visits, _, _ = _ENGINES[src.engine]
    stamp = {
        "chromium": (at + 11_644_473_600_000) * 1000,
        "firefox": at * 1000,
        "safari": at / 1000 - 978_307_200,
    }[src.engine]
    with closing(sqlite3.connect(src.db_path)) as conn:
        for i, url in enumerate(urls, first_id):
            conn.execute(f"INSERT INTO {pages} VALUES(?, ?, 'Observed', 1)", (i, url))
            conn.execute(f"INSERT INTO {visits} VALUES(?, ?, ?, 'Observed')", (i, i, stamp))
        conn.commit()


def _sync(store: HubStore, collector: browser.BrowserHistoryCollector) -> browser.BrowserSyncReport:
    return collector.sync(DirectHubSink(store), HubCheckpointStore(store))


@pytest.mark.parametrize("engine", _ENGINES)
def test_history_pages_ties_filters_and_late_arrivals(tmp_path: Path, engine: str) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path, engine)
    now = int(time.time()) * 1000
    _insert(src, [f"{_PAGE}/{i}" for i in range(6)] + ["https://login.example.org/auth"], now)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub, max_events_per_source=1)
    report = _sync(store, collector)
    assert report.created == 4
    assert report.to_dict()["profiles"][0]["status"] == "backlog"
    assert _sync(store, collector).created == 2
    assert _sync(store, collector).profiles[0]["status"] == "unchanged"
    _insert(src, [f"{_PAGE}/late"], now - 90_000, first_id=8)
    assert _sync(store, collector).created == 1
    assert _sync(store, collector).events_emitted == 0
    rows = store.list_raw(sources=["browser"], limit=50)
    assert {r["context"]["visit_id"] for r in rows} == {1, 2, 3, 4, 5, 6, 8}
    for row in rows:
        ctx = row["context"]
        assert ctx["engine"] == engine
        assert ctx["profile_ref"] == src.profile_ref
        assert ctx["capture_method"] == "history"
        assert ctx["duration_source"] == "unknown"
        assert ctx["content_source"] == "metadata_only"
        assert not ctx.get("content_observed_at_ms")
        assert "active_ms" not in ctx
        assert row["t_end"] == row["t_start"]
        assert row["t_start"] == (now - 90_000 if ctx["visit_id"] == 8 else now)


def test_profile_collision_legacy_owner_and_partial_failure(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    first, second = _source(tmp_path / "A"), _source(tmp_path / "B")
    now = int(time.time()) * 1000
    for src in (first, second):
        _insert(src, [_PAGE], now)
    collector = browser.BrowserHistoryCollector(sources=[first], data_dir=hub)
    assert _sync(store, collector).created == 1
    legacy = hashlib.sha256(f"chrome:Default:1:{_PAGE}".encode()).hexdigest()[:24]
    assert store.list_raw(sources=["browser"])[0]["provenance"]["source_id"] == legacy
    missing = browser.BrowserProfileSource("firefox", "firefox", "Default", tmp_path / "missing")
    collector = browser.BrowserHistoryCollector(sources=[second, missing, first], data_dir=hub)
    report = _sync(store, collector)
    assert report.created == 1 and report.updated == 0
    assert [item["status"] for item in report.profiles] == ["caught_up", "unreadable", "unchanged"]
    assert str(tmp_path) not in json.dumps(report.profiles)
    assert {r["context"]["profile_ref"] for r in store.list_raw()} == {first.profile_ref, second.profile_ref}
    assert _sync(store, collector).events_emitted == 0


def test_chromium_navigation_groups_keep_individual_visit_evidence(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    now = int(time.time()) * 1000
    _insert(src, [_PAGE, _PAGE, _PAGE + "#/a", _PAGE + "#/b", _PAGE, _PAGE], now)
    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript(
            """
            ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 10000000;
            ALTER TABLE visits ADD COLUMN originator_cache_guid TEXT;
            UPDATE visits SET originator_cache_guid='remote-profile' WHERE id=6;
            UPDATE visits SET visit_time=visit_time+30000000 WHERE id>1;
            """
        )
    report = _sync(store, browser.BrowserHistoryCollector(sources=[src], data_dir=hub))
    assert report.profiles[0]["rows_scanned"] == 6 and report.created == 5
    rows = {r["context"]["visit_id"]: r for r in store.list_raw()}
    assert set(rows) == {1, 3, 4, 5, 6}
    assert rows[1]["context"]["visits"] == [
        {"visit_id": 1, "t_start": now, "dwell_ms": 10000},
        {"visit_id": 2, "t_start": now + 30000, "dwell_ms": 10000},
    ]
    assert rows[1]["t_end"] == now + 10000
    assert rows[1]["context"]["duration_source"] == "visit_duration"
    assert rows[6]["context"]["synced_visit"] is True
    assert "remote-profile" not in json.dumps(rows)
    assert rows[3]["context"]["refetch_blocked"] is True
    assert rows[3]["context"]["page_ref"] != rows[4]["context"]["page_ref"]
    assert rows[1]["context"]["page_ref"] == rows[5]["context"]["page_ref"]


@pytest.mark.parametrize("malformed", ['{"blocked_domains":', '{"blocked_domains":"docs.example.org"}',
                                       '{"enrich_public_bodies":"false"}', '{"min_dwell_ms":"invalid"}'])
def test_invalid_policy_pauses_history_and_refetch(tmp_path: Path, malformed: str) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    _insert(src, [_PAGE], int(time.time()) * 1000)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    config = hub / "browser_config.json"
    config.write_text(malformed)
    report = _sync(store, collector)
    assert report.status == "degraded" and report.events_emitted == 0
    assert not collector.doctor()["available"]
    assert list(hub.glob("browser_config.json.corrupt-*"))
    assert browser.enrich_public_page_visit(
        _PAGE, policy=browser.load_browser_config(config), dns_resolver=lambda _: pytest.fail("unexpected DNS")
    ) is None
    assert store.get_collector_checkpoint("browser", src.source_key) is None
    browser.save_browser_config(config, {"disabled_browsers": ["CHROME"]})
    assert _sync(store, collector).sources_scanned == 0
    browser.save_browser_config(config, {})
    assert _sync(store, collector).created == 1


def test_history_search_annotations_and_bookmarks_use_original_host_policy(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    urls = [
        "https://WWW.GOOGLE.COM./search?q=blocked",
        "https://www.private.example.org/topic",
        "https://user:pass@docs.example.org/page",
        "https://[invalid",
        "https://docs.example.org/oauth?code=blocked",
    ]
    _insert(src, urls, int(time.time()) * 1000)
    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE keyword_search_terms(url_id INTEGER, term TEXT);
            INSERT INTO keyword_search_terms SELECT id, 'fixture query' FROM urls;
            """
        )
    src.bookmarks_path.write_text(json.dumps({"roots": {"other": {"children": [
        {"name": "Fixture", "type": "url", "url": url} for url in urls
    ]}}}))
    browser.save_browser_config(hub / "browser_config.json", {
        "blocked_domains": [".google.com."], "local_only_domains": ["www.private.example.org"],
    })
    assert _sync(store, collector).created == 3
    rows = store.list_raw(sources=["browser"], agent=False)
    assert {r["kind"] for r in rows} == {"search_query", "bookmark", "page_visit"}
    assert all(r["privacy"]["tier"] == "local_only" for r in rows)
    assert all(r["context"]["profile_ref"] == src.profile_ref for r in rows)
    assert not store.list_raw(sources=["browser"], agent=True)
    # A long-lived collector must notice both opt-outs.
    browser.save_browser_config(hub / "browser_config.json", {"sync_bookmarks": False, "sync_search_queries": False})
    _insert(src, ["https://www.google.com/search?q=another"], int(time.time()) * 1000, first_id=6)
    src.bookmarks_path.write_text(json.dumps({"roots": {"other": {"children": [
        {"name": "Hidden", "type": "url", "url": _PAGE}
    ]}}}))
    assert _sync(store, collector).events_emitted == 0


class _Response(io.BytesIO):
    def __init__(self, data: bytes, media: str, location: str | None = None):
        super().__init__(data)
        self.status = 302 if location else 200
        self.headers = {"Content-Type": media, "Location": location}


class _Offline:
    def __init__(self, routes: dict[str, _Response]):
        self.routes = routes
        self.requests: list[str] = []

    def open(self, req: Any, timeout: float) -> _Response:
        self.requests.append(req.full_url)
        return self.routes[req.full_url]


def _dns(host: str) -> list[str]:
    assert host == "docs.example.org"
    return ["93.184.216.34"]


@pytest.mark.parametrize("media", ["text/html", "text/plain", "text/markdown"])
def test_bounded_article_records_partial_content(media: str) -> None:
    data = b"<article><p>" + b"Fixture text " * 20 + b"</p></article>" if media == "text/html" else b"Fixture text " * 20
    opener = _Offline({_PAGE: _Response(data, media)})
    article = web_reader.fetch_public_article(_PAGE, opener=opener, dns_resolver=_dns, max_bytes=180)
    assert article and article["truncated"] is True
    large = web_reader.extract_native_markdown("Fixture text " * 4000)
    assert large and large["truncated"] is True
    assert len(large["markdown"]) <= 40000


def test_public_refetch_distinguishes_original_visit_and_redirect(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    _insert(src, [_PAGE, _PAGE + "/out", _PAGE + "#/fragment"], int(time.time()) * 1000 - 10000)
    browser.save_browser_config(hub / "browser_config.json", {"enrich_public_bodies": True})
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    opener = _Offline({
        _PAGE: _Response(b"", "text/html", _PAGE + "/new"),
        _PAGE + "/new": _Response(b"# New Title\n\nA public article obtained at a much later time." * 800, "text/markdown"),
        _PAGE + "/out": _Response(b"", "text/html", "https://other.example.org/another"),
    })

    def fetch(url: str, *, policy: dict[str, Any]) -> dict[str, Any] | None:
        return browser.enrich_public_page_visit(url, policy=policy, opener=opener, dns_resolver=_dns)

    collector._article_fetcher = fetch
    assert _sync(store, collector).markdown_events == 1
    assert opener.requests == [_PAGE + "/out", _PAGE, _PAGE + "/new"]
    rows = {r["context"]["visit_id"]: r for r in store.list_raw()}
    ctx = rows[1]["context"]
    assert rows[1]["content"]["title"] == "Observed"
    assert ctx["content_source"] == "public_refetch"
    assert ctx["content_source_url"] == _PAGE + "/new"
    assert ctx["content_redirected"] and ctx["truncated"]
    assert ctx["content_observed_at_ms"] > rows[1]["t_start"]
    assert all(rows[idx]["context"]["content_source"] == "metadata_only" for idx in (2, 3))


@pytest.mark.parametrize("race", ["delete", "block", "private"])
def test_manual_refetch_revalidates_in_flight_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: str) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    _insert(src, [_PAGE, "http://docs.example.org/insecure", _PAGE + "?token=fixture"], int(time.time()) * 1000)
    assert _sync(store, browser.BrowserHistoryCollector(sources=[src], data_dir=hub)).created == 3
    rows = {r["context"]["visit_id"]: r for r in store.list_raw()}
    calls = []

    def fetch(url: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(url)
        if race == "delete":
            store.delete_raw(rows[1]["id"])
        elif race == "private":
            store.update_raw_privacy(rows[1]["id"], "local_only")
        else:
            browser.save_browser_config(hub / "browser_config.json", {"blocked_domains": ["example.org"]})
        return {"markdown": "Untrusted replacement text from a later public response."}

    monkeypatch.setattr(workbench_channels_vault, "enrich_public_page_visit", fetch)
    client = TestClient(create_workbench_app(hub))
    for i in (2, 3, 1):
        res = client.post("/api/channels/browser/enrich", json={"raw_id": rows[i]["id"]}, headers=_ORIGIN)
        assert res.status_code == 200 and res.json()["enriched"] == 0
    assert calls == [_PAGE]
    remaining = store.list_raw()
    assert len(remaining) == (2 if race == "delete" else 3)
    assert all(r["context"]["content_source"] == "metadata_only" for r in remaining)


def test_custom_database_paths_and_duplicate_aliases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONTEXT_BROWSER_PATHS", raising=False)
    files = [_source(tmp_path / engine, engine).db_path for engine in _ENGINES]
    alias = tmp_path / "alias"
    alias.symlink_to(files[-1].parent, target_is_directory=True)
    sources = browser.discover_browser_sources(tmp_path, extra_paths=[*files, files[0].parent, alias])
    assert sorted(s.engine for s in sources) == sorted(_ENGINES)


@pytest.mark.parametrize("replace_file", [False, True])
def test_reused_ids_after_history_reset_preserve_previous_visits(tmp_path: Path, replace_file: bool) -> None:
    hub = tmp_path / "hub"
    src = _source(tmp_path / "profile")
    store = HubStore(hub)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    now = int(time.time()) * 1000
    _insert(src, [_PAGE], now - 100_000)
    assert _sync(store, collector).created == 1
    if replace_file:
        replacement = _source(tmp_path / "replacement")
        _insert(replacement, [_PAGE], now)
        replacement.db_path.replace(src.db_path)
    else:
        with closing(sqlite3.connect(src.db_path)) as conn:
            conn.executescript("DELETE FROM urls; DELETE FROM visits;")
        _insert(src, [_PAGE], now)
    report = _sync(store, collector)
    assert report.created == 1 and report.updated == 0
    assert report.profiles[0]["visit_ids_reused"] is True
    assert {row["t_start"] for row in store.list_raw()} == {now, now - 100_000}
    assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize("engine", _ENGINES)
def test_search_url_metadata_is_not_lost_to_serp_filter(tmp_path: Path, engine: str) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path / engine, engine)
    _insert(src, [f"https://www.google.com/search?q=fixture{i}" for i in range(5)], int(time.time()) * 1000)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub, max_events_per_source=1)
    assert _sync(store, collector).created == 4
    assert _sync(store, collector).created == 1
    rows = store.list_raw()
    assert {row["kind"] for row in rows} == {"search_query"}
    assert all(row["context"]["search_source"] == "url" for row in rows)
    assert all(row["context"]["content_source"] == "metadata_only" for row in rows)


def test_invalid_visit_time_is_counted_without_blocking_later_rows(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    _insert(src, [_PAGE, _PAGE + "/valid"], int(time.time()) * 1000)
    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.execute("UPDATE visits SET visit_time='malformed' WHERE id=1")
        conn.commit()
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    report = _sync(store, collector)
    assert report.created == 1
    assert report.to_dict()["has_gaps"] is True
    assert report.profiles[0]["invalid_times"] == 1
    assert store.list_raw()[0]["context"]["visit_id"] == 2
    assert _sync(store, collector).events_emitted == 0


def test_empty_database_does_not_report_lookback_as_observed_time(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    assert not _sync(store, collector).watermark
    assert not _sync(store, collector).watermark
    now = int(time.time()) * 1000
    _insert(src, [_PAGE], now)
    assert _sync(store, collector).watermark == str(now)
    assert _sync(store, collector).watermark == str(now)


@pytest.mark.parametrize(("threshold", "expected"), [(5000, 1), (0, 0)])
def test_short_visit_filter_receipt_and_zero_override(tmp_path: Path, threshold: int, expected: int) -> None:
    src = _source(tmp_path / "profile")
    now = int(time.time() * 1000) - 1000
    _insert(src, [_PAGE, _PAGE + "/other"], now)
    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.execute("ALTER TABLE visits ADD COLUMN visit_duration INTEGER DEFAULT 0")
        conn.execute("UPDATE visits SET visit_duration=1000000 WHERE id=1")
        conn.commit()
    root = tmp_path / "hub"
    store = HubStore(root)
    collector = browser.BrowserHistoryCollector(sources=[src], min_dwell_ms=threshold, data_dir=root)
    report = _sync(store, collector)
    profile, = report.to_dict()["profiles"]
    assert profile["filtered_short"] == expected
    assert profile["rows_scanned"] == 2
    assert len(store.list_raw()) == 2 - expected
