"""Offline browser evidence tests. All visits, sites and profiles are synthetic."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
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
from context_hub.browser_evidence import browser_evidence
from context_hub.delivery import external_delivery
from context_hub.models import PrivacyRuleIn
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
    assert _sync(store, collector).created == 0
    rows = store.list_raw(sources=["browser"], agent=False)
    # Legacy domain restrictions are exclusions for page visits, search and bookmarks alike.
    assert not rows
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


def test_no_bookmark_change_grant_after_restriction(tmp_path: Path) -> None:
    src = _source(tmp_path)
    store = HubStore(tmp_path / "hub")
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
    for children in ([{"id": "1", "type": "url", "url": _PAGE, "name": "Secret"}], []):
        src.bookmarks_path.write_text(json.dumps({
            "roots": {"bar": {"type": "folder", "name": "Toolbar", "children": children}}
        }))
        assert _sync(store, collector).created == 1
        if children:
            store.update_raw_privacy(store.list_raw(agent=False)[0]["id"], "local_only")
    assert len(store.list_raw(agent=False)) == 2
    assert not store.list_raw(agent=True)


@pytest.mark.parametrize("mode", ["withdraw", "restrict", "reopen_parent", "rebuild_policy", "keep"])
def test_bookmark_delta_requires_live_original_after_ingest_and_rebuild(tmp_path, mode):
    src = _source(tmp_path)
    store = HubStore(tmp_path / "hub")
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
    for children in ([], [{"id": "1", "type": "url", "url": _PAGE, "name": "Sample"}]):
        src.bookmarks_path.write_text(json.dumps({
            "roots": {"bar": {"type": "folder", "name": "Toolbar", "children": children}}
        }))
        assert _sync(store, collector).created == len(children) * 2
    rows = {r["kind"]: r for r in store.list_raw(agent=True)}
    assert set(rows) == {"bookmark", "bookmark_change"}
    parent = rows["bookmark"]["id"]
    child = rows["bookmark_change"]["id"]
    if mode == "withdraw":
        store.delete_raw(parent)
    elif mode in {"restrict", "reopen_parent"}:
        store.update_raw_privacy(parent, "local_only")
        if mode == "reopen_parent":
            store.update_raw_privacy(parent, "shareable")
            assert [r["id"] for r in store.list_raw(agent=True)] == [parent]
    if mode in {"withdraw", "restrict"}:
        assert not store.list_raw(agent=True)
        assert store.get_raw(child, agent=False)["privacy"]["locked"]
    copy = HubStore(tmp_path / "copy")
    shutil.copytree(store.raw_log.root, copy.raw_log.root, dirs_exist_ok=True)
    if mode == "rebuild_policy":
        copy.upsert_privacy_rule(PrivacyRuleIn(
            scope="domain", match_value="docs.example.org", default_tier="local_only", priority=10
        ))
    copy.rebuild_from_l0()
    expected = {"keep": {parent, child}, "reopen_parent": {parent}}.get(mode, set())
    assert {r["id"] for r in copy.list_raw(agent=True)} == expected
    assert copy.get_raw(child, agent=False)["privacy"]["locked"]


@pytest.mark.parametrize("change", ["device", "profile", "unchanged"])
def test_bookmark_revisions_recheck_observations_before_rebuild(tmp_path, monkeypatch, change):
    from context_collectors.runtime import StandaloneCheckpointStore

    monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", "fixture-a")
    monkeypatch.setenv("RAW_MEMORY_LOCAL_DEVICE_ALIASES", "fixture-a,fixture-b")
    store = HubStore(tmp_path / "hub")
    cfg = store.data_dir / "browser_config.json"
    original = _source(tmp_path / "first")
    src, checkpoints = original, HubCheckpointStore(store)

    def sync(title=None):
        nodes = [{"type": "url", "id": "1", "name": title, "url": _PAGE}] if title else []
        src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": nodes}}}))
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        result = collector.sync(DirectHubSink(store), checkpoints)
        assert not result.skipped_errors

    sync()
    sync("Original")
    browser.save_browser_config(cfg, {"sync_bookmarks": False})
    sync()
    browser.save_browser_config(cfg, {"sync_bookmarks": True})
    sync()
    rows = {r["kind"]: r["id"] for r in store.list_raw(agent=True)}
    parent = rows.pop("bookmark")
    assert set(rows) == {"bookmark_change", "bookmark_reconcile"}
    old = set(rows.values())

    if change == "device":
        monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", "fixture-b")
    elif change == "profile":
        # A new checkpoint database can reuse legacy unscoped IDs for a different profile.
        src = _source(tmp_path / "second")
        checkpoints = StandaloneCheckpointStore(tmp_path / "other.sqlite3")
        sync()
    sync("Revised")
    current, = {r["id"] for r in store.list_raw(agent=False)} - old - {parent}

    def check(hub, latest, prior):
        visible = {parent, latest} | (prior if change == "unchanged" else set())
        assert {r["id"] for r in hub.list_raw(agent=True)} == visible
        assert {r["id"] for r in hub.list_raw(agent=False)} == {parent, latest} | prior
        for rid in prior - visible:
            privacy = hub.get_raw(rid, agent=False)["privacy"]
            assert privacy["tier"] == "local_only" and privacy["locked"]
        with external_delivery():
            assert all(r["kind"] == "bookmark" for r in hub.list_raw(agent=True))

    check(store, current, old)
    store.rebuild_from_l0()
    check(store, current, old)
    # Returning to the first identity cannot reopen receipts locked on the first switch.
    monkeypatch.setenv("CONTEXT_HUB_DEVICE_ID", "fixture-a")
    src, checkpoints = original, HubCheckpointStore(store)
    sync("Restored")
    restored, = {r["id"] for r in store.list_raw(agent=False)} - old - {parent, current}
    check(store, restored, old | {current})
    with closing(HubStore(tmp_path / "copy")) as copy:
        shutil.copytree(store.raw_log.root, copy.raw_log.root, dirs_exist_ok=True)
        copy.rebuild_from_l0()
        check(copy, restored, old | {current})
    store.close()


def test_bookmark_differences_preserve_snapshots_and_local_observations(tmp_path: Path) -> None:
    src = _source(tmp_path)
    hub = tmp_path / "hub"
    store = HubStore(hub)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    base = {"id": "1", "type": "url", "url": _PAGE, "name": "First sample"}
    new = {"id": "2", "type": "url", "url": _PAGE + "-second", "name": "Second sample"}

    def write(nodes):
        src.bookmarks_path.write_text(json.dumps({
            "roots": {"bar": {"type": "folder", "name": "Toolbar", "children": nodes}}
        }))
        return _sync(store, collector)

    def changes():
        return [r for r in store.list_raw(sources=["browser"], agent=False) if r["kind"] == "bookmark_change"]

    assert write([base]).created == 1 and not changes()
    assert write([base]).events_emitted == 0
    assert write([base, new]).events_emitted == 2
    assert write([base, {**new, "name": "Rename"}]).events_emitted == 2
    moved = {"name": "Reference", "type": "folder", "children": [{**new, "name": "Rename"}]}
    assert write([base, moved]).events_emitted == 2
    assert _sync(store, collector).events_emitted == 0
    active = [r for r in store.list_raw(agent=False) if r["kind"] == "bookmark" and r["content"]["title"] == "Rename"]
    assert len(active) == 1
    assert active[0]["context"]["folder"] == "Toolbar / Reference"
    # Native snapshots cannot establish an action at the time of the change.
    for broken in ("{", "{}", '{"roots":{"bar":{}}}', '{"roots":{"bar":{"children":[null]}}}'):
        src.bookmarks_path.write_text(broken)
        assert _sync(store, collector).skipped_errors == 1
        assert len(changes()) == 3
    assert write([base]).events_emitted == 1
    assert write([base]).events_emitted == 0
    assert {c["context"]["bookmark_change"] for c in changes()} == {"added", "edited", "moved", "removed"}
    assert len(changes()) == 4
    for row in changes():
        assert row["privacy"]["tier"] == "shareable" and row["privacy"]["locked"]
        assert row["privacy"]["device_bound"] is True
        assert row["actor"] == "unknown" and row["context"]["time_source"] == "snapshot_diff"
        assert not row["content"].get("url") and not row["content"].get("text")
        assert browser_evidence(row)["bookmark_ref"] == browser_evidence(active[0])["bookmark_ref"]
    assert sum(r["kind"] == "bookmark_change" for r in store.list_raw(agent=True)) == 4
    with external_delivery():
        assert not any(r["kind"] == "bookmark_change" for r in store.list_raw(agent=True))
    client = TestClient(create_workbench_app(hub))
    url = "/api/channels/source/browser/events?kind=bookmark_change"
    linked = client.get(url).json()["items"]
    assert len(linked) == 4 and all(r["title"] == "Rename" for r in linked)
    objects = "/api/channels/browser/objects"
    current, = client.get(objects, params={"state": "bookmarked"}).json()["items"]
    assert current["title"] == "First sample" and current["last_action"] is None
    assert current["relationship"]["bookmarked"]["evidence"] == "snapshot"
    assert current["relationship"]["saved"]["value"] is None
    removed, = client.get(objects, params={"action": "removed"}).json()["items"]
    assert removed["title"] == "Rename"
    assert removed["relationship"]["bookmarked"]["value"] is False
    assert removed["last_action"]["evidence"] == "snapshot_diff"
    store.delete_raw(active[0]["id"])
    assert "Rename" not in json.dumps(client.get(url).json()["items"])
    assert "Rename" not in json.dumps(client.get(objects).json()["items"])


def test_bookmark_pause_or_policy_change_never_creates_a_fake_removal(tmp_path: Path) -> None:
    src = _source(tmp_path)
    hub = tmp_path / "hub"
    store = HubStore(hub)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    cfg = hub / "browser_config.json"
    leaf = {"id": "1", "type": "url", "url": _PAGE, "name": "Example"}

    def write(nodes):
        src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": nodes}}}))
        return _sync(store, collector)

    assert write([leaf]).created == 1
    src.bookmarks_path.write_text(json.dumps({"roots": {"different": {"children": []}}}))
    assert _sync(store, collector).events_emitted == 0
    write([leaf])
    browser.save_browser_config(cfg, {"blocked_domains": ["example.org"]})
    assert write([leaf]).events_emitted == 0
    browser.save_browser_config(cfg, {"blocked_domains": []})
    write([leaf])
    browser.save_browser_config(cfg, {"sync_bookmarks": False})
    assert write([]).events_emitted == 0
    browser.save_browser_config(cfg, {"sync_bookmarks": True})
    assert write([]).events_emitted == 1
    assert not any(r["kind"] == "bookmark_change" for r in store.list_raw(agent=False))
    state, = [r for r in store.list_raw(agent=False) if r["kind"] == "bookmark_reconcile"]
    assert state["actor"] == "unknown" and state["context"]["bookmark_state"] == "absent"
    assert state["privacy"]["tier"] == "shareable" and state["privacy"]["device_bound"] is True
    assert any(r["kind"] == "bookmark_reconcile" for r in store.list_raw(agent=True))
    with external_delivery():
        assert not any(r["kind"] == "bookmark_reconcile" for r in store.list_raw(agent=True))
    with TestClient(create_workbench_app(hub, enable_plugin_scheduler=False)) as client:
        objects = "/api/channels/browser/objects"
        assert not client.get(objects, params={"state": "bookmarked"}).json()["items"]
        old, = client.get(objects).json()["items"]
        assert old["last_action"] is None
        assert old["relationship"]["bookmarked"]["evidence"] == "snapshot_resume"
        assert old["title"] == "Example"
        assert write([]).events_emitted == 0
        write([leaf])
        restored, = client.get(objects, params={"state": "bookmarked"}).json()["items"]
        assert restored["title"] == "Example"


def test_watch_bookmark_bootstrap_prioritizes_changes_and_resumes_without_plaintext(tmp_path: Path) -> None:
    src = _source(tmp_path)
    store = HubStore(tmp_path / "data")

    def tick(limit=2):
        # Recreate the collector every time, as after a service restart.
        return _sync(store, browser.BrowserHistoryCollector(
            data_dir=store.data_dir, sources=[src], bookmark_import_limit=limit,
        ))

    def write(items):
        src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": items}}}))

    def leaf(i):
        return {"type": "url", "id": str(i), "url": f"{_PAGE}-{i}", "name": f"Fixture {i}",
                "date_added": str(13414000000000000 + i*1000000)}

    write([leaf(i) for i in range(9)])
    boot = tick()
    assert boot.events_emitted == boot.created == 2
    assert boot.profiles[0]["status"] == "backlog"
    assert boot.profiles[0]["bookmarks_pending"] == 7
    saved = json.dumps(HubCheckpointStore(store).get_all("browser"))
    assert "Fixture" not in saved and _PAGE not in saved
    assert {e["content"]["title"] for e in store.list_raw(agent=False)} == {"Fixture 7", "Fixture 8"}

    # Change one still-pending bookmark, remove another, add one, reorder the rest.
    write([leaf(9), leaf(8), leaf(7), {**leaf(6), "name": "Edited"}, *[leaf(i) for i in (0, 3, 2, 1, 4)]])
    next_page = tick()
    assert next_page.created == 7  # Two new snapshots, three changes, two backfilled.
    assert next_page.profiles[0]["bookmarks_pending"] == 3
    raws = store.list_raw(agent=False)
    assert {r["context"]["bookmark_change"] for r in raws if r["kind"] == "bookmark_change"} == {
        "added", "removed", "edited",
    }
    assert {r["content"]["title"] for r in raws if r["kind"] == "bookmark"} == {
        "Edited", "Fixture 3", "Fixture 4", "Fixture 7", "Fixture 8", "Fixture 9",
    }
    src.bookmarks_path.write_text("{")
    assert tick().skipped_errors == 1
    write([leaf(9), leaf(8), leaf(7), {**leaf(6), "name": "Edited"}, *[leaf(i) for i in range(5)]])
    # A one-shot sync can finish a watch import even after a broken file.
    assert tick(None).created == 3
    assert tick().events_emitted == 0
    assert {r["content"]["title"] for r in store.list_raw(agent=False) if r["kind"] == "bookmark"} == {
        "Edited", *(f"Fixture {i}" for i in (0, 1, 2, 3, 4, 7, 8, 9)),
    }


def test_watch_snapshot_import_budget_is_shared_across_profiles(tmp_path: Path) -> None:
    from context_collectors.cli import _build_collectors

    hub = tmp_path / "store"
    store = HubStore(hub)
    bg, = _build_collectors("browser", background=True, data_dir=hub)
    sync, = _build_collectors("browser", data_dir=hub)
    assert bg.bookmark_import_limit == 96 and sync.bookmark_import_limit is None
    sources = [_source(tmp_path / name) for name in ("one", "two")]
    for src in sources:
        items = [{"type": "url", "id": str(j), "name": "Test", "url": f"{_PAGE}-{j}"} for j in range(5)]
        src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": items}}}))
    bg = browser.BrowserHistoryCollector(sources=sources, data_dir=hub, bookmark_import_limit=2)
    for pending in (8, 6, 4, 2, 0):
        report = _sync(store, bg)
        assert report.created == report.events_emitted == 2
        assert sum(p.get("bookmarks_pending", 0) for p in report.profiles) == pending
    assert _sync(store, bg).events_emitted == 0
    assert len(store.list_raw(agent=False)) == 10


def test_pending_bookmark_page_retries_only_after_durable_delivery(tmp_path: Path) -> None:
    src = _source(tmp_path)
    hub = HubStore(tmp_path / "store")
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub.data_dir, bookmark_import_limit=2)
    cp = HubCheckpointStore(hub)
    src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": [
        {"type": "url", "id": str(i), "name": "Test", "url": f"{_PAGE}-{i}"} for i in range(5)
    ]}}}))
    assert _sync(hub, collector).created == 2

    class PartialSink(DirectHubSink):
        def emit_batch(self, collector, events):
            assert len(events) == 2
            return super().emit_batch(collector, events[:1])

    key = next(k for k in cp.get_all(collector.name) if k.startswith("browser_bookmarks:"))
    before = cp.get(collector.name, key)
    failure = collector.sync(PartialSink(hub), cp)
    assert failure.skipped_errors == 1
    assert cp.get(collector.name, key) == before
    recovered = _sync(hub, collector)
    assert recovered.created == recovered.existing == 1
    assert _sync(hub, collector).created == 1
    assert _sync(hub, collector).events_emitted == 0
    assert len(hub.list_raw(agent=False)) == 5


@pytest.mark.parametrize("suffix", [
    "/token/PRIVATE_ROUTE", "/authToken%252FPRIVATE_ROUTE",
    "/%74oken//PRIVATE_ROUTE", "/path;session_id=PRIVATE_ROUTE",
    "?clientSecret=PRIVATE_ROUTE", "?ref=PRIVATE_ROUTE", "?r=%2Ftoken%2FPRIVATE_ROUTE",
    "#token=PRIVATE_ROUTE",
])
def test_history_credentials_never_reach_the_spool_log_or_refetch(tmp_path: Path, suffix: str) -> None:
    src = _source(tmp_path)
    hub = tmp_path / "hub"
    store = HubStore(hub)
    url = _PAGE + suffix
    _insert(src, [url], int(time.time() * 1000))
    src.bookmarks_path.write_text(json.dumps({"roots": {"bar": {"children": [
        {"id": "101", "type": "url", "url": url, "name": "Item " + url},
    ]}}}))
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    events = []

    class Sink(DirectHubSink):
        def emit_batch(self, collector, batch, **kwargs):
            events.extend(e.model_dump() for e in batch)
            return super().emit_batch(collector, batch, **kwargs)

    report = collector.sync(Sink(store), HubCheckpointStore(store))
    assert report.created == 2
    assert {ev["kind"] for ev in events} == {"bookmark", "page_visit"}
    assert "PRIVATE_ROUTE" not in json.dumps(events)
    for agent in (True, False):
        assert "PRIVATE_ROUTE" not in json.dumps(store.list_raw(agent=agent))
        assert store.list_raw(q="PRIVATE_ROUTE", agent=agent) == []
    assert all(b"PRIVATE_ROUTE" not in path.read_bytes() for path in (hub / "raw").rglob("*.jsonl"))
    if "ref=" not in suffix:
        assert browser.enrich_public_page_visit(
            url, policy={}, dns_resolver=lambda _: pytest.fail("credential sent to DNS"),
        ) is None
    store.close()


def test_reused_ids_detected_after_malformed_last_visit_time(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    _insert(src, [_PAGE, _PAGE + "/bad"], now - 100_000)
    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.execute("UPDATE visits SET visit_time='malformed' WHERE id=2")
        conn.commit()
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    first = _sync(store, collector)
    assert first.created == 1 and first.profiles[0]["invalid_times"] == 1

    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript("DELETE FROM urls; DELETE FROM visits;")
    _insert(src, [_PAGE], now)
    second = _sync(store, collector)
    assert second.created == 1 and second.updated == 0
    assert second.profiles[0]["visit_ids_reused"] is True
    assert {r["t_start"] for r in store.list_raw(sources=["browser"], limit=20)} == {now - 100_000, now}
    assert _sync(store, collector).events_emitted == 0


def test_empty_history_between_syncs_resets_cursor_for_older_synced_visit(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    _insert(src, [f"{_PAGE}/{i}" for i in range(3)], now)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    assert _sync(store, collector).created == 3

    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript("DELETE FROM urls; DELETE FROM visits;")
    assert _sync(store, collector).events_emitted == 0

    _insert(src, [f"{_PAGE}/0"], now - 60_000)
    resumed = _sync(store, collector)
    assert resumed.created == 1 and resumed.updated == 0
    rows = store.list_raw(sources=["browser"], limit=20)
    assert len(rows) == 4
    assert {r["t_start"] for r in rows} == {now, now - 60_000}
    assert _sync(store, collector).events_emitted == 0


def test_reused_ids_detected_when_highest_remaining_id_is_older_synced_visit(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    _insert(src, [f"{_PAGE}/{i}" for i in range(3)], now - 100_000)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub)
    assert _sync(store, collector).created == 3

    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript("DELETE FROM urls; DELETE FROM visits;")
    _insert(src, [_PAGE + "/new"], now, first_id=1)
    _insert(src, [_PAGE + "/older"], now - 120_000, first_id=2)
    report = _sync(store, collector)
    assert report.created == 2 and report.updated == 0
    assert report.profiles[0]["visit_ids_reused"] is True
    rows = store.list_raw(sources=["browser"], limit=20)
    assert len(rows) == 5
    assert any(r["content"]["url_norm"].endswith("/new") for r in rows)
    assert any(r["content"]["url_norm"].endswith("/older") for r in rows)
    assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize(("engine", "count"), [("chromium", 3), ("firefox", 3), ("safari", 37)])
def test_backdated_history_restart_below_retained_tail(tmp_path: Path, engine: str, count: int) -> None:
    src = _source(tmp_path / "profile", engine)
    _, _, pages, visits, _, _ = _ENGINES[engine]
    now = int(time.time()) * 1000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        # The 32 latest IDs are well above the low IDs reused on restart.
        _insert(src, [f"{_PAGE}/{i}" for i in range(4)], now)
        _insert(src, ["about:blank"] * 64, now, first_id=100)
        assert _sync(store, collector).created == 4
        victim = next(row for row in store.list_raw() if row["context"]["visit_id"] == 4)
        store.delete_raw(victim["id"])
        with closing(sqlite3.connect(src.db_path)) as conn:
            conn.executescript(f"DELETE FROM {pages} WHERE id>=100; DELETE FROM {visits} WHERE id>=100;")
        # Losing the entire tail is not by itself proof of a reset.
        expiry = _sync(store, collector)
        assert expiry.events_emitted == expiry.profiles[0]["rows_scanned"] == 0
        assert len(store.list_raw()) == 3

        with closing(sqlite3.connect(src.db_path)) as conn:
            conn.executescript(f"DELETE FROM {pages}; DELETE FROM {visits};")
        _insert(src, [f"{_PAGE}/{i}" for i in range(count)], now - 60_000)
        recovered = _sync(store, collector)
        assert recovered.created == count and recovered.updated == 0
        assert recovered.profiles[0]["rows_scanned"] == count
        assert recovered.profiles[0]["visit_ids_reused"] is True
        assert len(store.list_raw(limit=100)) == 3 + count
        assert _sync(store, collector).events_emitted == 0


def test_consecutive_tail_reuse_does_not_replay_surviving_visits(tmp_path: Path) -> None:
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        _insert(src, [f"{_PAGE}/{i}" for i in range(5)], now)
        assert _sync(store, collector).created == 5
        original = {row["context"]["visit_id"]: row["id"] for row in store.list_raw()}
        store.delete_raw(original[1])
        store.update_raw_privacy(original[2], "local_only")
        for vid in (5, 4):
            with closing(sqlite3.connect(src.db_path)) as conn:
                conn.executescript(f"DELETE FROM urls WHERE id>={vid}; DELETE FROM visits WHERE id>={vid};")
            _insert(src, [f"{_PAGE}/{vid - 1}"], now - vid * 60_000, first_id=vid)
            recovered = _sync(store, collector)
            assert recovered.created == recovered.profiles[0]["rows_scanned"] == 1
            assert recovered.updated == 0
            assert all(row["context"]["visit_id"] > 2 for row in store.list_raw(agent=True))
        assert len(store.list_raw()) == 6
        assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize(("start", "end"), [(69, 69), (69, 100), (1, 69)])
def test_reuse_at_first_tail_anchor_does_not_replay_unwitnessed_prefix(tmp_path: Path, start: int, end: int) -> None:
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        # Numeric positions include filtered visits. Keep real events in both
        # the retained head and the gap between the two checkpoint windows.
        original = ["about:blank"] * 100
        for vid in (1, 33, 68, 69):
            original[vid - 1] = f"{_PAGE}/{vid}"
        _insert(src, original, now)
        assert _sync(store, collector).created == 4
        active = {row["context"]["visit_id"]: row["id"] for row in store.list_raw()}
        store.delete_raw(active[33])
        store.update_raw_privacy(active[68], "local_only")
        with closing(sqlite3.connect(src.db_path)) as conn:
            conn.executescript(f"DELETE FROM urls WHERE id>={start}; DELETE FROM visits WHERE id>={start};")
        _insert(src, original[start - 1:end], now - 60_000, first_id=start)
        report = _sync(store, collector)
        assert report.profiles[0]["rows_scanned"] == end - start + 1
        assert report.created == (4 if start == 1 else 1)
        assert report.updated == 0
        if start == 69:
            rows = store.list_raw()
            assert sorted(row["context"]["visit_id"] for row in rows) == [1, 68, 69, 69]
            assert next(row for row in rows if row["id"] == active[68])["privacy"]["tier"] == "local_only"
            assert all(row["context"]["visit_id"] != 68 for row in store.list_raw(agent=True))
        assert _sync(store, collector).events_emitted == 0


def test_partial_multipage_policy_change_retains_checkpoint_and_prevents_duplicates_after_reset(tmp_path: Path) -> None:
    hub = tmp_path / "hub"
    store = HubStore(hub)
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    _insert(src, [f"{_PAGE}/{i}" for i in range(5)], now - 100_000)
    assert _sync(store, browser.BrowserHistoryCollector(sources=[src], data_dir=hub)).created == 5

    with closing(sqlite3.connect(src.db_path)) as conn:
        conn.executescript("DELETE FROM urls; DELETE FROM visits;")
    _insert(src, [_PAGE + "/a"], now - 20_000, first_id=1)
    _insert(src, [_PAGE + "/b"], now - 10_000, first_id=2)
    cfg = hub / "browser_config.json"
    browser.save_browser_config(cfg, {"enrich_public_bodies": True})
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=hub, max_events_per_source=1)
    calls = 0

    def fetch(url: str, *, policy: dict[str, Any]) -> dict[str, Any] | None:
        nonlocal calls
        calls += 1
        if calls == 2:
            browser.save_browser_config(cfg, {"enrich_public_bodies": False})
        return None

    collector._article_fetcher = fetch
    interrupted = _sync(store, collector)
    assert interrupted.created == 1
    assert interrupted.profiles[0]["status"] == "policy_changed"

    _insert(src, [_PAGE + "/c"], now, first_id=3)
    resumed = _sync(store, browser.BrowserHistoryCollector(sources=[src], data_dir=hub, max_events_per_source=1))
    assert resumed.created == 2 and resumed.existing == 0 and resumed.updated == 0
    assert resumed.total_events == 2
    assert len(store.list_raw(sources=["browser"], limit=20)) == 8


def test_history_short_ack_does_not_move_cursor_or_count_delivery(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "db")
    src = _source(tmp_path / "profile")
    _insert(src, [_PAGE, _PAGE + "/second"], int(time.time()) * 1000)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)

    class Short(DirectHubSink):
        def emit_batch(self, collector, events):
            return {"ok": True, "created": True, "existing": 1}

    cp = HubCheckpointStore(store)
    report = collector.sync(Short(store), cp)
    assert report.status == "degraded" and report.total_events == report.events_emitted == 0
    assert not cp.get(collector.name, src.source_key)
    assert _sync(store, collector).created == 2
    assert _sync(store, collector).events_emitted == 0
    store.close()


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("cap", [1, 50])
def test_repeated_search_visits_are_equivalent_across_page_sizes(tmp_path, engine, cap):
    src = _source(tmp_path, engine)
    store = HubStore(tmp_path / "hub")
    at = int(time.time()) * 1000 - 60_000
    url = "https://www.google.com/search?q=sample+query"
    _insert(src, [url] * 3, at)
    _insert(src, [url], at + 5000, first_id=4)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir, max_events_per_source=cap)
    first = _sync(store, collector)
    assert first.created == 4 and first.updated == 0
    again = _sync(store, collector)
    assert again.created == again.updated == 0
    events = store.list_raw()
    assert {e["context"]["visit_id"] for e in events} == {1, 2, 3, 4}
    assert {e["kind"] for e in events} == {"search_query"}
    assert len({e["provenance"]["source_id"] for e in events}) == 4
    store.close()


@pytest.mark.parametrize("generation", ["", "replacement-generation"])
@pytest.mark.parametrize("withdrawn", [False, True])
def test_daily_search_upgrade_preserves_owner_controls(tmp_path, withdrawn, generation):
    src = _source(tmp_path)
    store = HubStore(tmp_path / "hub")
    at = (int(time.time()) // 86_400 - 1) * 86_400_000 + 43_200_000
    url = "https://www.google.com/search?q=paper+kite"
    _insert(src, [url], at)
    _insert(src, [url], at + 20_000, first_id=2)
    _insert(src, [url], at, first_id=3)
    collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
    events, _, _ = collector._read_chromium(src, at - 1, policy=collector._load_policy())
    old = events[0].model_copy(deep=True)
    key = f"google:paper kite:{at // 86_400_000}"
    old.provenance.source_id = hashlib.sha256(
        f"search:{src.browser}:{src.profile}:{key}".encode()
    ).hexdigest()[:24]
    old.context.pop("visit_id")
    old.context.pop("profile_ref")
    if generation:
        old.provenance.source_id = browser._scoped_id(old.provenance.source_id, generation)
        store.set_collector_checkpoint("browser", src.source_key, cursor={"generation": generation})
    store.ingest_event(old)
    raw_id = store.list_raw()[0]["id"]
    if withdrawn:
        store.delete_raw(raw_id)
    else:
        store.update_raw_privacy(raw_id, "local_only")
    rep = _sync(store, collector)
    assert rep.status == "ok" and not store.list_raw(agent=True)
    if withdrawn:
        assert not store.list_raw() and rep.created == 0
    else:
        assert rep.created == 2
        assert {e["context"]["visit_id"] for e in store.list_raw()} == {1, 2, 3}
        assert {e["t_start"] for e in store.list_raw()} == {at, at + 20_000}
        assert all(e["privacy"]["tier"] == "local_only" for e in store.list_raw())
    store.close()


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("reuse", [False, True])
def test_atomic_history_replacement_respects_withdrawn_middle(tmp_path: Path, engine: str, reuse: bool) -> None:
    src = _source(tmp_path / "profile", engine)
    _, _, pages, visits, _, _ = _ENGINES[engine]
    now = int(time.time()) * 1000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        urls = ["about:blank"] * 100
        urls[49] = "https://www.google.com/search?q=synthetic+withdrawn"
        urls[50] = _PAGE + "/restricted"
        _insert(src, urls, now)
        assert _sync(store, collector).created == 2
        active = {row["context"]["visit_id"]: row["id"] for row in store.list_raw()}
        store.delete_raw(active[50])
        store.update_raw_privacy(active[51], "local_only")
        # A compacted copy can have a new inode and a shorter tail without
        # changing any visit that remains in the middle of the ID range.
        replacement = tmp_path / "compacted"
        with closing(sqlite3.connect(src.db_path)) as old, closing(sqlite3.connect(replacement)) as new:
            old.backup(new)
            new.executescript(f"DELETE FROM {pages} WHERE id>=69; DELETE FROM {visits} WHERE id>=69;")
        replacement.replace(src.db_path)
        if reuse:
            _insert(src, [_PAGE + "/new"], now - 60_000, first_id=69)
        report = _sync(store, collector)
        assert report.profiles[0]["database_replaced"]
        assert report.profiles[0]["rows_scanned"] == report.created == int(reuse)
        assert bool(report.profiles[0].get("visit_ids_reused")) == reuse
        rows = store.list_raw()
        assert len(rows) == 1 + int(reuse)
        assert next(row for row in rows if row["id"] == active[51])["privacy"]["tier"] == "local_only"
        assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize("engine", _ENGINES)
@pytest.mark.parametrize("explicit", [False, True])
def test_incremental_history_outage_and_explicit_cutoff(tmp_path: Path, engine: str, explicit: bool) -> None:
    src = _source(tmp_path / "profile", engine)
    today = int(time.time()) * 1000
    day = 86_400_000
    with closing(HubStore(tmp_path / "hub")) as store:
        _insert(src, [_PAGE], today - 20 * day)
        first = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir, since_days=30)
        assert _sync(store, first).created == 1
        # A new ID can tie the last acknowledged timestamp. A recent row
        # must never advance the cursor past the earlier unseen IDs.
        _insert(src, [_PAGE + "/tie"], today - 20 * day, first_id=2)
        _insert(src, [_PAGE + "/early"], today - 17 * day, first_id=3)
        _insert(src, [_PAGE + "/recent"], today - day, first_id=4)
        args = {"since_days": 14} if explicit else {}
        collector = browser.BrowserHistoryCollector(
            sources=[src], data_dir=store.data_dir, max_events_per_source=1, **args
        )
        assert _sync(store, collector).created == (1 if explicit else 3)
        expected = {1, 4} if explicit else {1, 2, 3, 4}
        assert {row["context"]["visit_id"] for row in store.list_raw()} == expected
        assert _sync(store, collector).events_emitted == 0


@pytest.mark.parametrize(("initial", "restart"), [(101, 1), (1, 50)])
def test_reused_id_run_longer_than_checkpoint_tail(tmp_path: Path, initial: int, restart: int) -> None:
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        _insert(src, ["about:blank"] * 100, now - 60_000, first_id=initial)
        assert _sync(store, collector).profiles[0]["rows_scanned"] == 100
        with closing(sqlite3.connect(src.db_path)) as db:
            db.executescript(f"DELETE FROM urls WHERE id>={restart}; DELETE FROM visits WHERE id>={restart};")
        _insert(src, [_PAGE] + ["about:blank"] * 48 + [_PAGE + "/last"], now, first_id=restart)
        recovered = _sync(store, collector)
        assert recovered.profiles[0]["rows_scanned"] == 50
        assert {e["context"]["visit_id"] for e in store.list_raw()} == {restart, restart + 49}
        assert _sync(store, collector).events_emitted == 0


def test_reused_old_tail_keeps_high_watermark_for_remaining_history(tmp_path: Path) -> None:
    src = _source(tmp_path / "profile")
    today = int(time.time()) * 1000
    day = 86_400_000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        _insert(src, ["about:blank"] * 49 + [_PAGE] + ["about:blank"] * 50, today - day)
        assert _sync(store, collector).created == 1
        store.delete_raw(store.list_raw()[0]["id"])
        with closing(sqlite3.connect(src.db_path)) as db:
            db.executescript("DELETE FROM urls WHERE id>=70; DELETE FROM visits WHERE id>=70;")
        _insert(src, [_PAGE + "/late"], today - 10 * day, first_id=70)
        assert _sync(store, collector).created == 1
        with closing(sqlite3.connect(src.db_path)) as db:
            db.executescript("DELETE FROM urls WHERE id>=69; DELETE FROM visits WHERE id>=69;")
        assert _sync(store, collector).events_emitted == 0
        assert len(store.list_raw()) == 1


def test_legacy_replacement_keeps_native_time_floor_after_empty_page(tmp_path: Path) -> None:
    src = _source(tmp_path / "profile")
    now = int(time.time()) * 1000
    with closing(HubStore(tmp_path / "hub")) as store:
        collector = browser.BrowserHistoryCollector(sources=[src], data_dir=store.data_dir)
        _insert(src, [_PAGE, _PAGE + "/last"], now)
        assert _sync(store, collector).created == 2
        cursor = store.get_collector_checkpoint("browser", src.source_key)["cursor"]
        high = cursor["last_visit_raw"]
        cursor.pop("positions")
        store.set_collector_checkpoint("browser", src.source_key, inode=src.db_path.stat().st_ino, cursor=cursor)
        replacement = _source(tmp_path / "compacted")
        _insert(replacement, [_PAGE], now)
        _insert(replacement, [_PAGE + "/older"], now - 60_000, first_id=2)
        replacement.db_path.replace(src.db_path)
        assert _sync(store, collector).events_emitted == 0
        assert store.get_collector_checkpoint("browser", src.source_key)["cursor"]["last_visit_raw"] == high
        _insert(src, [_PAGE + "/new"], now + 1000, first_id=3)
        assert _sync(store, collector).events_emitted == 1


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("entry", ["cli", "workbench"])
def test_default_browser_sync_catches_up_but_requested_days_remain_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, explicit: bool,
) -> None:
    from context_collectors.cli import _build_collectors

    src = _source(tmp_path / "profile")
    monkeypatch.setattr(browser, "discover_browser_sources", lambda _: [src])
    root = tmp_path / "hub"
    now = int(time.time()) * 1000
    day = 86_400_000
    _insert(src, [_PAGE], now - 20 * day)
    with closing(HubStore(root)) as store:
        assert _sync(store, browser.BrowserHistoryCollector(data_dir=root, since_days=30)).created == 1
    _insert(src, [_PAGE + "/earlier"], now - 17 * day, first_id=2)
    _insert(src, [_PAGE + "/recent"], now - day, first_id=3)
    options = {"since_days": 14} if explicit else {}
    if entry == "cli":
        collector, = _build_collectors("browser", data_dir=root, **options)
        with closing(HubStore(root)) as store:
            created = _sync(store, collector).created
    else:
        client = TestClient(create_workbench_app(root, enable_plugin_scheduler=False))
        result = client.post("/api/channels/sync", json={"collector": "browser", **options})
        assert result.is_success
        created = result.json()["report"]["created"]
    assert created == (1 if explicit else 2)
