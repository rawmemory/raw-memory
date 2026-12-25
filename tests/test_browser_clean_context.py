"""Separating navigations, search-only titles, content and deliberate signals."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.browser_quality import is_placeholder, preview
from context_hub.models import now_ms
from context_hub.store import HubStore

PATH = "/api/channels/browser/objects"
RAW = "/api/channels/source/browser/events"
START = now_ms() - 180_000


def visit(n, title="请稍候...", *, ms=0, page=None, body=None):
    page = page or str(n)
    url = f"https://journal.example.org/page/{page}"
    at = START + n * 20_000
    return {
        "source": "browser", "kind": "page_visit", "actor": "self", "t_start": at, "t_end": at + ms,
        "context": {"capture_method": "history", "engine": "chromium", "profile_ref": "synthetic",
                    "page_ref": "h" + page, "visit_id": n, "dwell_ms": ms,
                    "duration_source": "visit_duration" if ms else "unknown",
                    "content_source": "metadata_only" if body is None else "public_refetch"},
        "content": {"title": title, "url": url, "url_norm": url,
                    "text": title + "\n" + url if body is None else body},
        "privacy": {"tier": "shareable"},
        "provenance": {"connector": "read-for-agent/synthetic", "source_id": f"history-{n}", "locator": url},
    }


@pytest.mark.parametrize("value", [
    "", "   ", "请稍候...", "请稍候…", " 正在加载 ... ", "請稍候！", "Please wait...", "Loading…",
    "\ufeffLOADING.\u200b..", "Redirecting...", "Just a moment…", "about:blank", "https://journal.example.org",
])
def test_status_only(value):
    assert is_placeholder(value)
    assert preview("page_visit", {}, {"title": value, "text": value}) == ("", "")


@pytest.mark.parametrize("value", ["Loading states explained", "请稍候的设计", "Waiting for rain", "新标签页快捷键"])
def test_titles_are_not_substring_blacklisted(value):
    assert not is_placeholder(value)
    assert preview("object_view", {}, {"title": value, "text": value}) == (value, "")


def test_real_body_and_selection_survive_ambiguous_titles():
    assert preview("page_visit", {}, {"text": "请稍候...\nhttps://journal.example.org"}) == ("", "")
    assert preview("page_read", {}, {"title": "Loading...", "text": "# Loading..."}) == ("", "")
    assert preview("object_view", {}, {"title": "Loading...", "text": "Loading... Loading..."}) == ("", "")
    assert preview("object_view", {}, {"title": "Loading...", "text": "Loading... Article body"}) == ("", "Article body")
    url = "https://journal.example.org"
    assert preview("excerpt", {}, {"title": "请稍候... · 划词摘录", "text": url}) == ("", url)


def test_three_placeholder_visits_are_raw_only_even_when_history_says_14_seconds(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        store.ingest_batch([visit(1), visit(2, ms=320), visit(3, ms=14_000)])
        before = list(store.raw_log.iter_events())
        assert len(before) == 3
        for params in ({}, {"q": "请稍候"}, {"q": "journal"}, {"sort": "attention"}):
            response = client.get(PATH, params=params).json()
            assert not response["items"] and not response["next_cursor"]
            assert response["quality"]["hidden_objects"] == 3
            assert response["quality"]["content_objects"] == 0
        raw = client.get(RAW).json()["items"]
        assert len(raw) == 3 and all(r["title"] == "请稍候..." for r in raw)
        assert list(store.raw_log.iter_events()) == before


def test_late_snapshot_does_not_inherit_placeholder_duration_or_return_after_withdrawal(tmp_path: Path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        store.ingest_batch([visit(1, page="stable", ms=14_000), visit(2, "Loading...", body="Actual notes", page="stable"),
                            visit(3, "Redirecting...", page="stable", ms=5000)])
        item, = client.get(PATH).json()["items"]
        assert item["title"] == "Actual notes" and item["history_count"] == 1
        assert item["attention"]["visits"] == 1 and item["attention"]["history_ms"] == 0
        assert item["last_seen_ms"] == START + 40_000
        path = PATH + "/" + item["id"]
        history, = client.get(path).json()["history"]
        assert not history["title"] and history["text"] == "Actual notes"
        assert not client.get(PATH, params={"q": "Redirecting"}).json()["items"]
        store.delete_raw(item["content_evidence_id"])
        assert not client.get(PATH).json()["items"]
        assert client.get(path).status_code == 404
        assert len(client.get(RAW).json()["items"]) == 2


def test_title_only_is_searchable_after_body_with_stable_cursor_and_no_metadata_echo(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        store.ingest_batch([visit(1, "Field notes", body="Journal entry"), visit(2, "Field guide"),
                            visit(3, "Field tests"), visit(4, "Loading")])
        assert len(client.get(PATH).json()["items"]) == 1
        query = {"q": "field", "limit": 1}
        found = []
        while True:
            result = client.get(PATH, params=query).json()
            item, = result["items"]
            found.append((item["title"], item["text"], item["quality"]["level"]))
            if not result["next_cursor"]:
                break
            query["cursor"] = result["next_cursor"]
        assert found == [("Field notes", "Journal entry", "content"), ("Field tests", "", "title_only"),
                         ("Field guide", "", "title_only")]


def test_upgrade_pre_quality_projection_without_touching_raw_or_losing_new_events(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        store.ingest_batch([visit(1), visit(2, "Earlier", body="Real text")])
        before = list(store.raw_log.iter_events())
        with store._tx(True) as db:
            db.execute("CREATE TABLE browser_fact (raw_id TEXT PRIMARY KEY, meta TEXT)")
            db.execute("CREATE TABLE browser_object (oid TEXT PRIMARY KEY, summary TEXT)")
            db.execute("INSERT INTO browser_object VALUES('stub','old data')")
            db.execute("CREATE TABLE browser_dirty (id TEXT PRIMARY KEY)")
            db.execute("""CREATE TRIGGER browser_dirty_insert AFTER INSERT ON raw_events WHEN new.source='browser'
                           BEGIN INSERT OR IGNORE INTO browser_dirty(id) VALUES(new.id); END""")
        first = client.get(PATH).json()
        assert first["quality"]["total_objects"] == 2 and first["quality"]["hidden_objects"] == 1
        assert [r["title"] for r in first["items"]] == ["Earlier"]
        assert list(store.raw_log.iter_events()) == before
        store.ingest_event(visit(3, "Newer", body="Second article"))
        assert [r["title"] for r in client.get(PATH).json()["items"]] == ["Newer", "Earlier"]


@pytest.mark.parametrize("heading", ["A" * 240 + "long", "A" * 239 + " long", "文" * 1500])
def test_legacy_title_truncation_requires_matching_history_text(heading):
    import hashlib

    from context_hub.browser_discovery import signal

    title = heading[:240].strip()
    url = "https://journal.example.org/article"
    text = heading + "\n" + url
    content = {"title": title, "url_norm": url, "text": text}
    event = {"kind": "page_visit", "context": {}, "content": content}
    if len(text) > 1000:
        content.update(text=text[:512], summary=heading + " (journal.example.org)",
                       body_blob_sha256=hashlib.sha256(text.encode()).hexdigest(), body_char_len=len(text))
    assert preview("page_visit", {}, content) == (title, "")
    assert signal(event) == 1
    assert signal({**event, "kind": "page_read"}) == 2
    for ctx in ({"body_enriched": True}, {"content_source": "public_refetch"}):
        assert preview("page_visit", ctx, content)[1]
        assert signal({**event, "context": ctx}) == 2
    content["url_norm"] += "/other"
    assert preview("page_visit", {}, content)[1]
    assert signal(event) == 2
    if "body_blob_sha256" in content:
        content.update(url_norm=url, body_blob_sha256=hashlib.sha256((text + "!").encode()).hexdigest())
        assert preview("page_visit", {}, content)[1]
        assert signal(event) == 2


def test_v2_upgrade_regrades_stale_history_once_and_preserves_raw(tmp_path, monkeypatch):
    import sqlite3

    from context_hub import browser_context

    heading = "Long headline " * 25
    old = visit(1, heading[:240].strip())
    old["context"].pop("content_source")
    old["content"]["text"] = heading.strip() + "\n" + old["content"]["url_norm"]
    with closing(HubStore(tmp_path)) as store, closing(sqlite3.connect(store.db_path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        store.ingest_batch([old, visit(2, "Other title")])
        before = list(store.raw_log.iter_events())
        with monkeypatch.context() as patch:
            patch.setattr("context_hub.browser_quality.history_metadata_only",
                          lambda ctx, _: ctx.get("content_source") == "metadata_only")
            assert browser_context.list_objects(db)["quality"]["content_objects"] == 1
        db.execute("ALTER TABLE browser_quality_v3 RENAME TO browser_quality_v2")
        store.ingest_event(visit(3, "Long article", body="Real text"))
        first = browser_context.list_objects(db)
        assert [r["title"] for r in first["items"]] == ["Long article"]
        assert first["quality"]["title_only_objects"] == 2
        assert first["quality"]["content_objects"] == 1
        writes = db.total_changes
        assert browser_context.list_objects(db) == first
        assert browser_context.list_objects(db, q="headline")["items"][0]["quality"]["level"] == "title_only"
        assert db.total_changes == writes
        assert list(store.raw_log.iter_events())[:2] == before


def test_repeated_title_alone_does_not_supply_a_body():
    assert preview("page_read", {}, {"title": "Guide", "text": "# Guide Guide"}) == ("Guide", "")
    assert preview("page_read", {}, {"title": "Guide", "text": "Guide Guidebooks"})[1]
