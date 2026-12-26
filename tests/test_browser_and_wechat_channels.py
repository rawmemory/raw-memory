"""End-to-end tests for Read for Agent (Browser) and Chat for Agent (WeChat) channels.

Strictly uses synthetic fixtures (zero personal data). Covers:
- Multi-browser discovery (Ego Lite / Chrome / Arc / Firefox / Safari), WAL freshness,
  paged backlog catch-up, search query extraction, Chromium bookmarks, transition filtering,
  visit coalescing, and domain privacy config.
- WeChat Issue #7 overlap-safe deduplication (`serverId` vs batch-local `localId`), WeFlow rich
  messages (quotes, voice transcripts, shared URL cross-channel anchor linking), ChatLab JSON &
  JSONL, WeChat copy-paste / merged-forward text, HTML, ZIP (with zip-slip guard), Clip-to-WeChat
  bridge, compliant macOS AX parser, and Workbench dual-port MV3 `/api/v2/*` + WeChat APIs.
"""

from __future__ import annotations

import base64
import io
import json
import platform
import sqlite3
import time
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from context_collectors.browser import (
    _CHROMIUM_EPOCH_OFFSET_MS,
    BrowserHistoryCollector,
    BrowserProfileSource,
    discover_browser_sources,
    extract_search_query,
    save_browser_config,
)
from context_collectors.chat import (
    ChatInboxCollector,
    looks_like_wechat_thread,
    parse_chat_export_file,
    parse_wechat_pasted_text,
    promote_wechat_clipboard_threads,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_eval.workbench import create_workbench_app
from context_hub.models import RawEventIn
from context_hub.store import HubStore


def _make_rich_chromium_db(path: Path, *, now_ms: int) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER);
        CREATE TABLE visits (
            id INTEGER PRIMARY KEY,
            url INTEGER,
            visit_time INTEGER,
            visit_duration INTEGER,
            transition INTEGER
        );
        CREATE TABLE keyword_search_terms (keyword_id INTEGER, url_id INTEGER, term TEXT, normalized_term TEXT);
        """
    )

    def _us(offset_sec: int) -> int:
        return (now_ms - offset_sec * 1000 + _CHROMIUM_EPOCH_OFFSET_MS) * 1000

    conn.executemany(
        "INSERT INTO urls(id, url, title, visit_count) VALUES (?, ?, ?, ?)",
        [
            (1, "https://www.google.com/search?q=sqlite+fts5+cjk+bm25", "sqlite fts5 cjk bm25 - Google Search", 1),
            (2, "https://github.com/rawmemory/context-instrumentality-project?utm_source=demo", "Raw Memory", 3),
            (3, "https://docs.python.org/3/library/sqlite3.html", "sqlite3 docs", 2),
            (4, "https://ads.tracker.example/frame", "Ad Frame", 1),
            (5, "https://internal.secret.test/hr", "Internal HR", 2),
            (6, "https://blocked.noise.test/feed", "Blocked Feed", 2),
        ],
    )
    conn.executemany(
        "INSERT INTO visits(id, url, visit_time, visit_duration, transition) VALUES (?, ?, ?, ?, ?)",
        [
            (10, 1, _us(300), 15_000_000, 5),          # Google search -> search_query event
            (11, 2, _us(240), 20_000_000, 0),          # GitHub visit #1
            (12, 2, _us(200), 25_000_000, 0),          # GitHub visit #2 within 2m -> coalesced (45s total!)
            (13, 3, _us(150), 35_000_000, 1),          # Python docs -> shareable
            (14, 4, _us(120), 60_000_000, 3),          # AUTO_SUBFRAME (3) -> dropped
            (15, 5, _us(90), 30_000_000, 0),           # user local_only domain -> local_only
            (16, 6, _us(60), 30_000_000, 0),           # user blocked domain -> dropped
        ],
    )
    conn.execute(
        "INSERT INTO keyword_search_terms(keyword_id, url_id, term, normalized_term) VALUES (1, 1, 'sqlite fts5 cjk bm25', 'sqlite fts5 cjk bm25')"
    )
    conn.commit()
    conn.close()


def _make_firefox_places_db(path: Path, *, now_ms: int) -> None:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER);
        CREATE TABLE moz_historyvisits (id INTEGER PRIMARY KEY, place_id INTEGER, visit_date INTEGER);
        """
    )
    conn.execute(
        "INSERT INTO moz_places(id, url, title, visit_count) VALUES (1, 'https://zen-browser.app/docs', 'Zen Browser Docs', 2)"
    )
    conn.execute(
        "INSERT INTO moz_historyvisits(id, place_id, visit_date) VALUES (1, 1, ?)",
        ((now_ms - 120_000) * 1000,),
    )
    conn.commit()
    conn.close()


def test_browser_multi_engine_discovery_wal_searches_bookmarks_and_config(tmp_path: Path) -> None:
    # 1. Verify multi-browser discovery including Ego Lite & Firefox/Zen
    fake_home = tmp_path / "home"
    ego_prof = fake_home / "Library/Application Support/Citro Labs/ego lite/Profile 2"
    ego_prof.mkdir(parents=True)
    now_ms = int(time.time() * 1000)
    ego_db = ego_prof / "History"
    _make_rich_chromium_db(ego_db, now_ms=now_ms)

    ego_bm = ego_prof / "Bookmarks"
    ego_bm.write_text(
        json.dumps(
            {
                "roots": {
                    "bookmark_bar": {
                        "name": "书签栏",
                        "type": "folder",
                        "children": [
                            {
                                "name": "AI Research",
                                "type": "folder",
                                "children": [
                                    {
                                        "guid": "bm-guid-1",
                                        "name": "Defuddle Repo",
                                        "type": "url",
                                        "url": "https://github.com/kepano/defuddle",
                                        "date_added": str((now_ms - 50_000 + _CHROMIUM_EPOCH_OFFSET_MS) * 1000),
                                    }
                                ],
                            }
                        ],
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    ff_prof = fake_home / "Library/Application Support/Firefox/Profiles/abc.default"
    ff_prof.mkdir(parents=True)
    _make_firefox_places_db(ff_prof / "places.sqlite", now_ms=now_ms)

    discovered = discover_browser_sources(home=fake_home)
    browsers = {(s.browser, s.profile, s.engine) for s in discovered}
    assert ("ego-lite", "Profile 2", "chromium") in browsers
    assert ("firefox", "abc.default", "firefox") in browsers
    assert extract_search_query("https://www.google.com/search?q=raw+memory") == ("google", "raw memory")

    # 2. Configure user blocked_domains & local_only_domains
    hub_dir = tmp_path / "hub"
    save_browser_config(
        hub_dir / "browser_config.json",
        {
            "blocked_domains": ["blocked.noise.test"],
            "local_only_domains": ["internal.secret.test"],
            "sync_bookmarks": True,
            "sync_search_queries": True,
            "min_dwell_ms": 5_000,
        },
    )

    store = HubStore(hub_dir)
    col = BrowserHistoryCollector(home=fake_home, data_dir=hub_dir, since_days=7.0)
    rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep.status == "ok"

    all_events = store.list_raw(sources=["browser"], agent=False, limit=50)
    kinds = {e["kind"] for e in all_events}
    assert {"page_visit", "search_query", "bookmark"} <= kinds

    # Coalesced GitHub visit summed dwell 20s + 25s = 45s -> auto_curated
    gh = next(e for e in all_events if e["kind"] == "page_visit" and "rawmemory" in e["content"]["url"])
    assert gh["context"]["dwell_ms"] == 45_000
    assert gh["context"]["curation_tier"] == "auto_curated"

    # Search query extracted
    sq = next(e for e in all_events if e["kind"] == "search_query")
    assert "sqlite fts5 cjk bm25" in sq["content"]["text"]

    # Bookmark preserved folder path
    bm = next(e for e in all_events if e["kind"] == "bookmark")
    assert "AI Research" in bm["context"]["folder"]

    # Exclude legacy domain restrictions at the same stage as blocked domains.
    urls_owner = {e["content"]["url"] for e in all_events}
    assert not any("blocked.noise.test" in u for u in urls_owner)
    assert not any("ads.tracker.example" in u for u in urls_owner)
    assert not any("internal.secret.test" in u for u in urls_owner)
    assert any("zen-browser.app" in u for u in urls_owner)

    agent_urls = {e["content"]["url"] for e in store.list_raw(sources=["browser"], agent=True, limit=50)}
    assert not any("internal.secret.test" in u for u in agent_urls)

    # 3. WAL freshness check: touching `-wal` triggers resync even if History DB mtime unchanged
    wal_file = Path(f"{ego_db}-wal")
    wal_file.write_bytes(b"simulated-wal-growth")
    # Insert one fresh visit directly and restore DB mtime to simulate WAL-only growth
    orig_stat = ego_db.stat()
    conn = sqlite3.connect(str(ego_db))
    conn.execute("INSERT INTO urls(id, url, title, visit_count) VALUES (7, 'https://example.org/fresh', 'Fresh Page', 1)")
    conn.execute(
        "INSERT INTO visits(id, url, visit_time, visit_duration, transition) VALUES (17, 7, ?, 12000000, 0)",
        ((now_ms + 5000 + _CHROMIUM_EPOCH_OFFSET_MS) * 1000,),
    )
    conn.commit()
    conn.close()
    # Keep file_size different or force WAL check; even if inode/size/mtime matched, WAL change invalidates skip
    assert orig_stat.st_ino > 0
    rep2 = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep2.created >= 1
    assert any(
        "example.org/fresh" in e["content"]["url"]
        for e in store.list_raw(sources=["browser"], agent=True, limit=50)
    )


def test_browser_paged_backlog_catchup(tmp_path: Path) -> None:
    db = tmp_path / "History"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER);
        CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER);
        """
    )
    now_ms = int(time.time() * 1000)
    for i in range(1, 13):
        conn.execute(
            "INSERT INTO urls(id, url, title, visit_count) VALUES (?, ?, ?, 1)",
            (i, f"https://docs.example.com/page-{i}", f"Page {i}"),
        )
        t_us = (now_ms - (20 - i) * 60_000 + _CHROMIUM_EPOCH_OFFSET_MS) * 1000
        conn.execute(
            "INSERT INTO visits(id, url, visit_time, visit_duration) VALUES (?, ?, ?, 20000000)",
            (100 + i, i, t_us),
        )
    conn.commit()
    conn.close()

    store = HubStore(tmp_path / "hub")
    # Small page size (2) -> 4 pages per sync (=8), then 2nd sync MUST NOT skip unchanged DB because has_more=True!
    col = BrowserHistoryCollector(
        sources=[BrowserProfileSource("chrome", "chromium", "Default", db)],
        since_days=7.0,
        max_events_per_source=2,
    )
    rep1 = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep1.created == 8
    rep2 = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep2.created == 4
    assert len(store.list_raw(sources=["browser"], agent=True, limit=50)) == 12


def test_wechat_issue7_overlapping_exports_rich_fields_and_cross_channel_link(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox" / "chat"
    inbox.mkdir(parents=True)

    # Batch 1: only batch-local sequential `localId` (1, 2) — NO serverId
    batch1 = inbox / "weflow_batch1.json"
    batch1.write_text(
        json.dumps(
            {
                "session": {"accountId": "888@chatroom", "name": "手表产品群", "isGroup": True},
                "messages": [
                    {
                        "localId": 1,
                        "createTime": 1764201000,
                        "senderName": "政哥",
                        "isSelf": False,
                        "content": "建议周五做手表端验收",
                    },
                    {
                        "localId": 2,
                        "createTime": 1764201100,
                        "senderName": "我",
                        "isSelf": True,
                        "content": "收到，我先看一下文档",
                        "linkCard": {
                            "title": "Raw Memory Architecture",
                            "url": "https://github.com/rawmemory/context-instrumentality-project?utm_source=wx",
                        },
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # Batch 2: OVERLAPPING export starting from message #2 (`localId` resets to 1!) + new message #3 with quote + voice transcript
    batch2 = inbox / "weflow_batch2.json"
    batch2.write_text(
        json.dumps(
            {
                "session": {"accountId": "888@chatroom", "name": "手表产品群", "isGroup": True},
                "messages": [
                    {
                        "localId": 1,  # overlaps batch1's localId=2!
                        "createTime": 1764201100,
                        "senderName": "我",
                        "isSelf": True,
                        "content": "收到，我先看一下文档",
                        "linkCard": {
                            "title": "Raw Memory Architecture",
                            "url": "https://github.com/rawmemory/context-instrumentality-project?utm_source=wx",
                        },
                    },
                    {
                        "localId": 2,  # NEW message -> MUST NOT collide with batch1's localId=2!
                        "createTime": 1764202000,
                        "senderName": "我",
                        "isSelf": True,
                        "referMsg": {"senderName": "政哥", "content": "建议周五做手表端验收"},
                        "content": "确认改到周一验收",
                    },
                    {
                        "localId": 3,
                        "createTime": 1764202100,
                        "senderName": "政哥",
                        "isSelf": False,
                        "type": "voice",
                        "content": "[语音]",
                        "transcript": "好的，那我周一上午十点拉齐测试包",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = HubStore(tmp_path / "hub")
    # Also seed a browser read of the same GitHub URL to verify cross-channel anchor join
    store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_read",
            t_start=1764201150000,
            actor="self",
            content={
                "title": "Raw Memory Repo",
                "url": "https://github.com/rawmemory/context-instrumentality-project",
                "text": "Architecture docs for Raw Memory.",
            },
            provenance={"connector": "browser-mv3", "source_id": "gh-readme-1"},
            privacy={"tier": "shareable"},
        )
    )

    # Four unique messages are available on the first authorized sync.
    col = ChatInboxCollector(inbox_dir=inbox)
    rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep.status == "ok"
    assert rep.created == 4
    assert rep.existing == 1  # Overlapping message cleanly deduplicated!

    owner_msgs = store.list_raw(sources=["wechat"], agent=False, limit=20)
    assert len(owner_msgs) == 4
    prior_ids = {m["id"] for m in store.list_raw(sources=["wechat"], agent=True, limit=20)}
    assert prior_ids == {m["id"] for m in owner_msgs}
    assert all(event["privacy"]["device_bound"] for event in owner_msgs)
    assert any("语音转写" in m["body_text"] and "十点拉齐测试包" in m["body_text"] for m in owner_msgs)
    assert any("回复「政哥: 建议周五做手表端验收」" in m["body_text"] for m in owner_msgs)
    assert all(m["context"]["import_batch_sha256"] and m["context"]["record_index"] >= 1 for m in owner_msgs)

    # Neither a stale grant nor project assignment may change the set accessible to an Agent.
    app = create_workbench_app(tmp_path / "hub")
    client = TestClient(app)
    r_allow = client.post(
        "/api/channels/chat/allowlist",
        json={"session_id": "888@chatroom", "allow": True, "project": "record-for-agent"},
    )
    assert r_allow.status_code == 410
    r_project = client.post(
        "/api/channels/chat/project",
        json={"session_ids": ["888@chatroom"], "source": "wechat", "project": "record-for-agent"},
    )
    assert r_project.status_code == 200
    assert r_project.json()["updated_messages"] == 4
    assert {m["id"] for m in store.list_raw(sources=["wechat"], agent=True, limit=20)} == prior_ids
    assert store.list_episodes(project="record-for-agent", agent=False)

    # Cross-channel anchor join: browser URL links directly to the WeChat shared-link message!
    rel = store.related(url="https://github.com/rawmemory/context-instrumentality-project", agent=False)
    assert any(it["source"] == "wechat" for it in rel["items"])

    # Withdrawal remains explicit and removes the messages from Agent retrieval.
    r_delete = client.delete("/api/channels/chat/session/888@chatroom?source=wechat")
    assert r_delete.status_code == 200
    assert r_delete.json()["deleted_messages"] == 4
    assert not store.list_raw(sources=["wechat"], agent=True, limit=20)


def test_wechat_chatlab_paste_html_zip_clipboard_bridge_and_ax(tmp_path: Path) -> None:
    # 1. ChatLab JSON + member resolution + type filtering
    cl_file = tmp_path / "chatlab_export.json"
    cl_file.write_text(
        json.dumps(
            {
                "chatlab": {"version": "1.0"},
                "meta": {"name": "架构评审群", "platform": "wechat", "type": "group", "groupId": "grp_arch"},
                "members": [
                    {"platformId": "wx_me", "accountName": "Alice", "isSelf": True},
                    {"platformId": "wx_bob", "groupNickname": "老王", "isSelf": False},
                ],
                "messages": [
                    {"sender": "wx_bob", "timestamp": 1764210000, "type": 0, "content": "建议采用 SQLite WAL + FTS5"},
                    {"sender": "wx_me", "timestamp": 1764210060, "type": 0, "content": "同意，并保留 L0 JSONL"},
                    {"sender": "wx_bob", "timestamp": 1764210090, "type": 5, "content": "[动画表情]"},
                    {"sender": "wx_bob", "timestamp": 1764210100, "type": 80, "content": "老王撤回了一条消息"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cl_events = parse_chat_export_file(cl_file)
    assert len(cl_events) == 2
    assert cl_events[0].actor == "老王"
    assert cl_events[1].actor == "self"
    assert all(e.privacy.tier == "shareable" and e.privacy.device_bound for e in cl_events)

    # 2. WeChat copy-paste & merged-forward text parser
    pasted = (
        "群聊「Context 补全核心群」的聊天记录\n"
        "—————  2026-11-25  —————\n"
        "政哥 2026/11/25 14:30\n"
        "建议先打通浏览器和微信两个通道\n\n"
        "我 2026/11/25 14:32\n"
        "「政哥：建议先打通浏览器和微信两个通道」\n"
        "- - - - - - - - - - - - - - -\n"
        "同意，参考 https://rawmemory.app/docs 并严格保持默认 local_only\n"
    )
    assert looks_like_wechat_thread(pasted) is True
    assert looks_like_wechat_thread("只是一句普通剪贴板文本") is False
    paste_events = parse_wechat_pasted_text(pasted)
    assert len(paste_events) == 2
    assert paste_events[0].context["session_name"] == "Context 补全核心群"
    assert paste_events[0].context["is_group"] is True
    assert paste_events[1].actor == "self"
    assert paste_events[1].content.get("url") == "https://rawmemory.app/docs"
    assert "回复「政哥：建议先打通浏览器和微信两个通道」" in paste_events[1].content["text"]

    # 3. ZIP archive bundle with zip-slip entry rejected
    zip_path = tmp_path / "bundle.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.json", '{"session": {"accountId": "evil"}, "messages": []}')
        zf.writestr("thread.txt", pasted)
        zf.writestr(
            "exported.html",
            "<html><head><title>HTML讨论组</title></head><body><div>[2026-11-26 10:00:00] 小李: 周四发版</div></body></html>",
        )
    zip_path.write_bytes(buf.getvalue())
    zip_events = parse_chat_export_file(zip_path)
    assert len(zip_events) == 3  # 2 from thread.txt + 1 from exported.html; ../evil.json skipped

    # 4. Clip-for-Agent -> WeChat opt-in bridge
    hub = HubStore(tmp_path / "hub_bridge")
    hub.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="copy",
            t_start=1764220000000,
            actor="self",
            content={"title": "微信复制对话", "text": pasted},
            context={"app_bundle": "com.tencent.xinWeChat"},
            provenance={"connector": "clipcontext", "source_id": "clip-wx-1"},
        )
    )
    bridge_res = promote_wechat_clipboard_threads(hub)
    assert bridge_res["clipboard_wechat_scanned"] == 1
    assert bridge_res["threads_matched"] == 1
    assert bridge_res["created"] == 2
    assert len(hub.list_raw(sources=["wechat"], agent=True)) == 2
    assert len(hub.list_raw(sources=["wechat"], agent=False)) == 2


def test_workbench_mv3_v2_bridge_and_wechat_endpoints(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_wb2"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # 1. MV3 extension direct v2 bridge on Workbench (:8765) + CORS header
    r_health = client.get(
        "/api/v2/health",
        headers={"Origin": "chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef"},
    )
    assert r_health.status_code == 200
    assert r_health.headers.get("access-control-allow-origin") == "chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef"

    r_batch = client.post(
        "/api/v2/events/batch",
        json={
            "events": [
                {
                    "source": "browser",
                    "kind": "page_read",
                    "t_start": 1764230000000,
                    "t_end": 1764230060000,
                    "actor": "self",
                    "content": {
                        "title": "Raw Memory MV3 Guide",
                        "url": "https://rawmemory.app/mv3",
                        "url_norm": "https://rawmemory.app/mv3",
                        "text": "Clean Defuddle Markdown extracted from browser extension.",
                    },
                    "context": {"dwell_ms": 60000, "scroll_depth": 0.9, "curation_tier": "auto_curated"},
                    "provenance": {"connector": "browser-mv3", "source_id": "https://rawmemory.app/mv3#s1"},
                }
            ]
        },
    )
    assert r_batch.status_code == 201
    assert r_batch.json()["created"] == 1

    r_rel = client.get("/api/v2/related?url=http://www.rawmemory.app/mv3/?utm_source=test")
    assert r_rel.status_code == 200
    assert len(r_rel.json()["items"]) == 1

    # Browser config & recent endpoints
    r_bcfg = client.post(
        "/api/channels/browser/config",
        json={"blocked_domains": ["ads.test"], "local_only_domains": ["hr.test"], "sync_bookmarks": True, "sync_search_queries": True, "min_dwell_ms": 5000},
    )
    assert r_bcfg.status_code == 200
    assert set(r_bcfg.json()["config"]["blocked_domains"]) == {"ads.test", "hr.test"}
    assert not r_bcfg.json()["config"].get("local_only_domains")
    r_brec = client.get("/api/channels/browser/recent?limit=10")
    assert r_brec.status_code == 200
    assert len(r_brec.json()["items"]) == 1

    # 2. WeChat paste -> preview -> delete endpoints
    r_paste = client.post(
        "/api/channels/chat/paste",
        json={
            "session_name": "测试项目群",
            "project": "raw-memory",
            "text": "张三 2026/11/27 18:00\n确认上线浏览器和微信通道\n\n我 2026/11/27 18:02\n没问题，马上验收",
        },
    )
    assert r_paste.status_code == 200
    sid = r_paste.json()["session_id"]
    assert r_paste.json()["created"] == 2
    assert "privacy_tier" not in r_paste.json()

    r_prev = client.get(f"/api/channels/chat/session/{sid}/messages")
    assert r_prev.status_code == 200
    assert len(r_prev.json()["items"]) == 2

    # Upload ZIP via base64
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("wx.txt", "李四 2026/11/27 19:00\nZIP 导入测试消息")
    r_zip = client.post(
        "/api/channels/chat/upload",
        json={"filename": "wechat_export.zip", "content_b64": base64.b64encode(buf.getvalue()).decode("ascii")},
    )
    assert r_zip.status_code == 200
    assert r_zip.json()["report"]["created"] == 1

    # Delete pasted session cleanly
    r_del = client.delete(f"/api/channels/chat/session/{sid}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted_messages"] == 2
    assert client.get(f"/api/channels/chat/session/{sid}/messages").json()["items"] == []


def test_wechat_native_export_formats_route_b(tmp_path: Path) -> None:
    """Synthetic fixture coverage for real-world WeFlow JSON/Arkme/TXT, wechat-archive-delta/v1, and CSV/JSONL/TXT."""
    # 1. Real WeFlow JSON (displayName, type='群聊', senderDisplayName, platformMessageId, quotedSender/quotedContent, location)
    weflow_json = tmp_path / "weflow_real_schema.json"
    weflow_json.write_text(
        json.dumps(
            {
                "format": "weflow-json",
                "account": {"wxid": "wxid_owner_demo"},
                "session": {"wxid": "999@chatroom", "displayName": "核心研发群", "type": "群聊"},
                "messages": [
                    {
                        "platformMessageId": "srv_1001",
                        "createTime": 1764240000,
                        "senderUsername": "wxid_partner",
                        "senderDisplayName": "陈工",
                        "content": "Vision OCR 已经切到纯内存处理",
                    },
                    {
                        "platformMessageId": "srv_1002",
                        "replyToMessageId": "srv_1001",
                        "createTime": 1764240060,
                        "senderUsername": "wxid_owner_demo",
                        "senderDisplayName": "我自己",
                        "quotedSender": "陈工",
                        "quotedContent": "Vision OCR 已经切到纯内存处理",
                        "content": "确认零落盘截图",
                    },
                    {
                        "platformMessageId": "srv_1003",
                        "createTime": 1764240120,
                        "senderUsername": "wxid_partner",
                        "senderDisplayName": "陈工",
                        "locationPoiname": "中关村软件园",
                        "locationLabel": "北京市海淀区",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    wf_evs = parse_chat_export_file(weflow_json)
    assert len(wf_evs) == 3
    assert wf_evs[0].context["session_name"] == "核心研发群"
    assert wf_evs[0].context["is_group"] is True
    assert wf_evs[0].actor == "陈工"
    assert wf_evs[1].actor == "self"
    assert wf_evs[1].context["reply_to_id"] == "srv_1001"
    assert wf_evs[1].content["text"] == "确认零落盘截图"
    assert wf_evs[0].content["text"] not in wf_evs[1].model_dump_json()
    assert "[位置] 中关村软件园" in wf_evs[2].content["text"]
    assert all(e.privacy.tier == "shareable" and e.privacy.device_bound for e in wf_evs)

    # 2. Arkme-JSON (senders[] -> senderID resolution)
    arkme_json = tmp_path / "arkme_schema.json"
    arkme_json.write_text(
        json.dumps(
            {
                "session": {"wxid": "wxid_dm_ark", "displayName": "Arkme对谈", "type": "私聊"},
                "senders": [
                    {"senderID": 1, "displayName": "林总", "isSelf": False},
                    {"senderID": 2, "displayName": "我", "isSelf": True},
                ],
                "messages": [
                    {"localId": 1, "createTime": 1764241000, "senderID": 1, "content": "下午三点对齐路线图"},
                    {"localId": 2, "createTime": 1764241060, "senderID": 2, "content": "好的，我准备测试报告"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ark_evs = parse_chat_export_file(arkme_json)
    assert len(ark_evs) == 2
    assert ark_evs[0].actor == "林总"
    assert ark_evs[1].actor == "self"

    # 3. WeFlow TXT (`YYYY-MM-DD HH:MM:SS 'Sender'\nBody`)
    wf_txt = tmp_path / "weflow_export.txt"
    wf_txt.write_text(
        "会话名称: 方案同步组\n"
        "2026-11-26 10:05:00 '王工'\n"
        "多浏览器 WAL 增量同步已验证通过\n\n"
        "2026-11-26 10:06:12 '我'\n"
        "继续补齐微信 Vision OCR\n",
        encoding="utf-8",
    )
    wf_txt_evs = parse_chat_export_file(wf_txt)
    assert len(wf_txt_evs) == 2
    assert wf_txt_evs[0].actor == "王工"
    assert wf_txt_evs[1].actor == "self"

    # 4. wechat-export-work JSONL / Chinese CSV / Bracketed multiline TXT
    work_jsonl = tmp_path / "session_demo.jsonl"
    work_jsonl.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "time": "2026-11-26 14:20:00",
                        "speaker": "赵博士",
                        "wxid": "wxid_zhao",
                        "server_id": "9001",
                        "content": "论文链接 https://arxiv.org/abs/2501.00001",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "time": "2026-11-26 14:21:00",
                        "speaker": "我",
                        "wxid": "wxid_me",
                        "server_id": "9002",
                        "content": "已加入稍后阅读",
                    },
                    ensure_ascii=False,
                ),
            ]
        ),
        encoding="utf-8",
    )
    wj_evs = parse_chat_export_file(work_jsonl)
    assert len(wj_evs) == 2
    assert wj_evs[0].actor == "赵博士"
    assert wj_evs[0].content.get("url") == "https://arxiv.org/abs/2501.00001"
    assert wj_evs[1].actor == "self"

    cn_csv = tmp_path / "cn_headers.csv"
    cn_csv.write_text(
        "时间,发送者,类型,内容\n"
        "2026-11-26 15:00:00,孙经理,文本,下周二做整体演示\n"
        "2026-11-26 15:01:00,我,文本,收到，准备两台 Mac 联调\n",
        encoding="utf-8-sig",
    )
    csv_evs = parse_chat_export_file(cn_csv)
    assert len(csv_evs) == 2
    assert csv_evs[0].actor == "孙经理"
    assert csv_evs[1].actor == "self"

    bracket_txt = tmp_path / "bracket_multiline.txt"
    bracket_txt.write_text(
        "[2026-11-26 16:10:00] 周工:\n第一行需求说明\n第二行补充细节\n\n"
        "[2026-11-26 16:11:00] 我:\n明白，已记录\n",
        encoding="utf-8",
    )
    btxt_evs = parse_chat_export_file(bracket_txt)
    assert len(btxt_evs) == 2
    assert "第一行需求说明\n第二行补充细节" in btxt_evs[0].content["text"]
    assert btxt_evs[1].actor == "self"

    # 5. wechat-archive-delta/v1 JSONL (skip binary & system types, keep utf-8 text)
    delta_jsonl = tmp_path / "delta_segment.jsonl"
    delta_jsonl.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "schema": "wechat-archive-delta/v1",
                        "op": "upsert",
                        "uid": "u1",
                        "payload": {
                            "session_username": "777@chatroom",
                            "sender_username": "wxid_peer1",
                            "local_id": 10,
                            "server_id": 88001,
                            "local_type": 1,
                            "create_time": 1764245000,
                            "message_content": {"encoding": "utf-8", "value": "归档增量同步测试消息"},
                        },
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "schema": "wechat-archive-delta/v1",
                        "op": "upsert",
                        "uid": "u2",
                        "payload": {
                            "session_username": "777@chatroom",
                            "sender_username": "wxid_peer1",
                            "local_id": 11,
                            "server_id": 88002,
                            "local_type": 3,
                            "create_time": 1764245010,
                            "message_content": {"encoding": "base64", "value": "AAAA"},
                        },
                    },
                    ensure_ascii=False,
                ),
            ]
        ),
        encoding="utf-8",
    )
    delta_evs = parse_chat_export_file(delta_jsonl)
    assert len(delta_evs) == 1
    assert delta_evs[0].context["session_id"] == "777@chatroom"
    assert delta_evs[0].context["is_group"] is True
    assert delta_evs[0].content["text"] == "归档增量同步测试消息"
    assert delta_evs[0].privacy.tier == "shareable" and delta_evs[0].privacy.device_bound


def test_chat_sibling_stem_dedup_focus_periodic_flush_and_launchd_service(tmp_path: Path) -> None:
    """Verify sibling-format dedup in ChatInboxCollector, periodic Focus flush, comma CLI & LaunchAgent plists."""
    import plistlib

    from context_collectors.cli import _parse_collector_selection
    from context_collectors.service import (
        COLLECTORS_LABEL,
        DREAM_LABEL,
        WORKBENCH_LABEL,
        build_readiness_report,
        install_macos_services,
        uninstall_macos_services,
    )
    from context_collectors.window import (
        WindowFocusCollector,
        WindowSample,
        coalesce_window_samples,
        is_blocked_window,
    )

    # 0. REC-135: macOS system overlay daemons are dropped without collateral false positives (e.g. Docker)
    assert is_blocked_window("UserNotificationCenter", "com.apple.UserNotificationCenter", "") is True
    assert is_blocked_window("ControlCenter", "com.apple.controlcenter", "") is True
    assert is_blocked_window("NotificationCenter", "com.apple.notificationcenterui", "") is True
    assert is_blocked_window("CoreServicesUIAgent", "com.apple.coreservices.uiagent", "") is True
    assert is_blocked_window("CoreAuthUI", "com.apple.LocalAuthentication.UIAgent", "") is True
    assert is_blocked_window("Dock", "com.apple.dock", "") is True
    assert is_blocked_window("Dock", "", "") is True
    assert is_blocked_window("Spotlight", "", "") is True
    assert is_blocked_window("WindowManager", "com.apple.WindowManager", "") is True
    assert is_blocked_window("Docker Desktop", "com.docker.docker", "Containers") is False
    assert is_blocked_window("Xcode", "com.apple.dt.Xcode", "AppState.swift") is False
    filtered = coalesce_window_samples(
        [
            WindowSample("UserNotificationCenter", "com.apple.UserNotificationCenter", "", 1_000_000, 1_300_000),
            WindowSample("Docker Desktop", "com.docker.docker", "Containers", 1_300_000, 1_360_000),
        ]
    )
    assert [s.app_name for s in filtered] == ["Docker Desktop"]

    # 1. Sibling-stem dedup: `.jsonl` wins over `.csv` and `.txt` for same stem; viewer `index.html` & `media/` skipped
    watch_dir = tmp_path / "wechat_exports"
    watch_dir.mkdir()
    (watch_dir / "media").mkdir()
    (watch_dir / "media" / "ignore.txt").write_text("2026-11-26 10:00:00 'A'\nnot chat", encoding="utf-8")
    (watch_dir / "index.html").write_text("<html><body>viewer shell</body></html>", encoding="utf-8")
    (watch_dir / "session_a.jsonl").write_text(
        json.dumps(
            {"time": "2026-11-26 10:00:00", "speaker": "张三", "server_id": "s1", "content": "只入库一次"}
        )
        + "\n",
        encoding="utf-8",
    )
    (watch_dir / "session_a.csv").write_text(
        "时间,发送者,类型,内容\n2026-11-26 10:00:00,张三,文本,只入库一次\n", encoding="utf-8"
    )
    (watch_dir / "session_a.txt").write_text(
        "[2026-11-26 10:00:00] 张三:\n只入库一次\n", encoding="utf-8"
    )
    (watch_dir / "session_b.txt").write_text(
        "[2026-11-26 10:05:00] 李四:\n另一个独立会话\n", encoding="utf-8"
    )

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "chat_allowlist.json").write_text(
        json.dumps({"watch_dirs": [str(watch_dir)], "allow_sessions": []}), encoding="utf-8"
    )
    store = HubStore(tmp_path / "hub")
    col = ChatInboxCollector(inbox_dir=inbox)
    discovered = col._discover_files()
    assert [p.name for p in discovered] == ["session_a.jsonl", "session_b.txt"]
    rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
    assert rep.created == 2
    assert len(store.list_raw(sources=["wechat"], agent=True)) == 2

    # 2. WindowFocusCollector periodic flush when staying in one window >= max_open_session_ms
    if platform.system() == "Darwin":
        ticks = iter(
            [
                WindowSample("Antigravity", "com.google.antigravity", "browser.py — raw-memory", 1_000_000, 1_000_000),
                WindowSample("Antigravity", "com.google.antigravity", "browser.py — raw-memory", 1_060_000, 1_060_000),
                WindowSample("Antigravity", "com.google.antigravity", "browser.py — raw-memory", 1_125_000, 1_125_000),
            ]
        )
        wcol = WindowFocusCollector(
            activitywatch_url="http://127.0.0.1:1",
            min_dwell_ms=10_000,
            max_open_session_ms=120_000,
            native_sampler=lambda: next(ticks),
            # The synthetic dwell sequence represents an unlocked session.
            screen_lock_checker=lambda: False,
        )
        cps = HubCheckpointStore(store)
        sink = DirectHubSink(store)
        r1 = run_collector(wcol, sink, cps)
        r2 = run_collector(wcol, sink, cps)
        r3 = run_collector(wcol, sink, cps)
        assert r1.created == 0 and r2.created == 0 and r3.created == 1
        win_evs = store.list_raw(sources=["window"], agent=True)
        assert len(win_evs) == 1
        assert win_evs[0]["context"]["dwell_ms"] == 125_000

    # 3. Multi-collector CLI parsing + LaunchAgent plist generation (dry-run without launchctl)
    assert _parse_collector_selection("browser,chat,window") == ["browser", "chat", "window"]
    assert _parse_collector_selection("all")[0] == "ai_chat"
    if platform.system() == "Darwin":
        from context_collectors.service import _is_under_macos_tcc_dir

        assert _is_under_macos_tcc_dir(Path.home() / "Downloads/project/.venv/bin/python3") is True
        assert _is_under_macos_tcc_dir(Path.home() / ".local/share/context-hub-v2/runtime/bin/python3") is False

    agents_dir = tmp_path / "LaunchAgents"
    inst = install_macos_services(
        data_dir=tmp_path / "hub",
        agents_dir=agents_dir,
        collectors="browser,window,chat",
        interval=45,
        workbench_port=18765,
        load=False,
    )
    expected_svc_count = 3
    assert len(inst["services"]) == expected_svc_count
    wb_plist = plistlib.loads((agents_dir / f"{WORKBENCH_LABEL}.plist").read_bytes())
    col_plist = plistlib.loads((agents_dir / f"{COLLECTORS_LABEL}.plist").read_bytes())
    dream_plist = plistlib.loads((agents_dir / f"{DREAM_LABEL}.plist").read_bytes())
    assert wb_plist["Label"] == WORKBENCH_LABEL
    assert wb_plist["ProgramArguments"][1] == "workbench"
    assert "--port" in wb_plist["ProgramArguments"] and "18765" in wb_plist["ProgramArguments"]
    assert col_plist["Label"] == COLLECTORS_LABEL
    assert "browser,window,chat" in col_plist["ProgramArguments"]
    assert dream_plist["Label"] == DREAM_LABEL
    assert dream_plist["RunAtLoad"] is False
    assert "StartCalendarInterval" in dream_plist

    uninst = uninstall_macos_services(agents_dir=agents_dir, unload=False)
    assert sum(1 for r in uninst["removed"] if r["existed"]) == expected_svc_count
    assert not (agents_dir / f"{WORKBENCH_LABEL}.plist").exists()

    # 4. Readiness snapshot runs cleanly against temp Hub
    readiness = build_readiness_report(data_dir=tmp_path / "hub", workbench_port=18765)
    assert readiness["hub"]["db_exists"] is True
    assert readiness["hub"]["by_source"]["wechat"]["shareable"] == 2
    assert readiness["hub"]["by_source"]["wechat"]["local_only"] == 0


def test_timeline_memory_types_annotation_and_closed_loop_feedback(tmp_path: Path) -> None:
    """Verify typed Memory creation, Episode promotion, inline annotation, closed-loop feedback, and restore."""
    hub_dir = tmp_path / "hub_tl"
    store = HubStore(hub_dir)
    now = int(time.time() * 1000)

    # Seed one L0 event + pending episode to test Episode promotion & skip/restore
    ev = store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=now - 60_000,
            actor="self",
            project="demo-proj",
            content={"title": "Design Spec", "text": "Native macOS sidebar layout notes"},
            provenance={"connector": "browser-history", "source_id": "tl-spec-1"},
            privacy={"tier": "shareable"},
        )
    )
    ev_id = ev["event"]["id"]
    ep_id = "ep_demo_timeline_1"
    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO episodes
               (id, title, summary, overview, project, primary_source, t_start, t_end, status,
                boundary_reason, entities_json, privacy_tier, markdown_path, curated_by, revision, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending_curation', 'session', '[]', 'shareable', NULL, NULL, 1, ?, ?)""",
            (ep_id, "桌面客户端设计调研", "三栏布局与时间流设计讨论", "", "demo-proj", "browser", now - 60_000, now - 30_000, now, now),
        )
        conn.execute("INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)", (ep_id, ev_id))

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Manual capture across distinct MemoryKind types (preference, workflow, person, decision)
    r_pref = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "preference",
            "title": "UI 审美偏好",
            "body": "偏好原生三栏 macOS 风格，克制紧凑。",
            "scope": "global",
            "privacy_tier": "shareable",
            "tags": ["UI", "审美"],
        },
    )
    assert r_pref.status_code == 200
    pref_id = r_pref.json()["id"]

    r_wf = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "workflow",
            "title": "发布前验证流程",
            "body": "先跑 ruff 和 pytest，再打包签名重启本地客户端。",
            "scope": "project",
            "project": "demo-proj",
            "privacy_tier": "shareable",
            "tags": ["SOP"],
        },
    )
    assert r_wf.status_code == 200
    wf_id = r_wf.json()["id"]

    r_dec = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "decision",
            "title": "时间流架构决策",
            "body": "采用方案 B 三栏原生桌面布局作为默认主页。",
            "scope": "project",
            "project": "demo-proj",
            "privacy_tier": "shareable",
        },
    )
    assert r_dec.status_code == 200
    dec_id = r_dec.json()["id"]

    # 2. Promote Episode into a typed `person` memory & verify evidence attachment + episode curated
    r_prom = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "person",
            "title": "设计评审协作者",
            "body": "负责桌面端交互规范确认。",
            "scope": "project",
            "project": "demo-proj",
            "privacy_tier": "shareable",
            "source_episode_id": ep_id,
        },
    )
    assert r_prom.status_code == 200
    person_id = r_prom.json()["id"]

    # Verify granular kind filtering & summary counts
    tl_all = client.get("/api/timeline/memory?range=today&kind=all").json()
    assert tl_all["summary"]["kind_counts"]["preference"] == 1
    assert tl_all["summary"]["kind_counts"]["workflow"] == 1
    assert tl_all["summary"]["kind_counts"]["person"] == 1
    assert tl_all["summary"]["kind_counts"]["decision"] == 1
    assert "demo-proj" in tl_all["summary"]["available_projects"]

    tl_wf = client.get("/api/timeline/memory?range=today&kind=workflow").json()
    assert [it["id"] for it in tl_wf["items"]] == [wf_id]
    assert tl_wf["items"][0]["kind_tone"] == "violet"

    tl_person = client.get("/api/timeline/memory?range=today&kind=person").json()
    assert len(tl_person["items"]) == 1
    assert tl_person["items"][0]["id"] == person_id
    assert ev_id in tl_person["items"][0]["evidence_ids"]

    # 3. Inline annotation: reclassify memory, set ephemeral expiry, toggle privacy, update tags & note
    blocked = client.post(
        "/api/timeline/memory/annotate",
        json={"artifact_type": "memory", "target_id": pref_id, "expected_sha256": r_pref.json()["sha256"],
              "privacy_tier": "local_only"},
    )
    assert blocked.status_code == 403
    r_ann = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "memory",
            "target_id": pref_id,
            "expected_sha256": r_pref.json()["sha256"],
            "kind": "commitment",
            "scope": "ephemeral",
            "expires_in_days": 7,
            "privacy_tier": "redacted",
            "tags": ["高优", "验收"],
            "note": "本周优先落实交互细节",
        },
    )
    assert r_ann.status_code == 200
    tl_com = client.get("/api/timeline/memory?range=today&kind=commitment").json()
    assert len(tl_com["items"]) == 1
    item_com = tl_com["items"][0]
    assert item_com["id"] == pref_id
    assert item_com["effective_scope"]["privacy_tier"] == "redacted"
    assert item_com["effective_scope"]["scope_type"] == "ephemeral"
    assert item_com["tags"] == ["高优", "验收"]
    assert item_com["feedback"]["note"] == "本周优先落实交互细节"

    # 4. Inline decision correction preserves superseded_by chain
    r_dcorr = client.post(
        "/api/timeline/memory/annotate",
        json={
            "artifact_type": "decision",
            "target_id": dec_id,
            "expected_sha256": r_dec.json()["sha256"],
            "body": "采用方案 B 三栏布局，并直接在今日时间流卡片上支持行内标注与反馈。",
            "note": "补充标注反馈闭环",
        },
    )
    assert r_dcorr.status_code == 200
    new_dec_id = r_dcorr.json()["id"]
    assert r_dcorr.json()["superseded_from"] == dec_id
    assert new_dec_id != dec_id

    # 5. Closed-loop feedback: over_extrapolated -> needs_review, noise -> hidden, restore -> active again
    r_over = client.post(
        "/api/timeline/memory/feedback",
        json={"artifact_type": "memory", "target_id": wf_id, "verdict": "over_extrapolated",
              "expected_sha256": r_wf.json()["sha256"], "note": "步骤漏了签名校验"},
    )
    assert r_over.status_code == 200
    assert r_over.json()["action_applied"] == "quarantined_needs_review"
    tl_wf_q = client.get("/api/timeline/memory?range=today&kind=workflow").json()
    assert tl_wf_q["items"][0]["needs_review"] is True

    r_ok = client.post(
        "/api/timeline/memory/feedback",
        json={"artifact_type": "memory", "target_id": wf_id, "verdict": "accurate",
              "expected_sha256": r_over.json()["sha256"]},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["action_applied"] == "verified"

    r_noise = client.post(
        "/api/timeline/memory/feedback",
        json={"artifact_type": "memory", "target_id": wf_id, "verdict": "noise", "note": "测试噪点",
              "expected_sha256": r_ok.json()["sha256"]},
    )
    assert r_noise.status_code == 200
    assert r_noise.json()["action_applied"] == "deleted"
    assert client.get("/api/timeline/memory?range=today&kind=workflow").json()["items"] == []
    tl_hidden = client.get("/api/timeline/memory?range=today&kind=workflow&include_dismissed=true").json()
    assert len(tl_hidden["items"]) == 1
    assert tl_hidden["items"][0]["dismissed"] is True

    r_rest = client.post(
        "/api/timeline/memory/restore",
        json={"artifact_type": "memory", "target_id": wf_id, "expected_sha256": r_noise.json()["sha256"]},
    )
    assert r_rest.status_code == 200
    tl_wf_back = client.get("/api/timeline/memory?range=today&kind=workflow").json()
    assert [it["id"] for it in tl_wf_back["items"]] == [wf_id]

    # 6. Verify Workbench HTML renders with timeline annotation controls
    html = client.get("/").text
    assert "MEMORY_TYPE_CATALOG" in html
    assert "submitTimelineFeedback" in html
    assert "saveCardAnnotation" in html
    assert "promoteEpisodeSubmit" in html


def test_agent_connect_json_toml_install_uninstall_and_api(tmp_path: Path) -> None:
    """Verify safe backup-protected MCP install/uninstall across JSON & TOML clients plus Workbench Agent Connect API."""
    import tomllib

    from context_eval.agent_connect import (
        get_agents_connect_status,
        install_agent_mcp,
        uninstall_agent_mcp,
    )

    hub_dir = tmp_path / "hub_ag"
    fake_home = tmp_path / "home"
    store = HubStore(hub_dir)
    now = int(time.time() * 1000)

    # Seed 1 shareable + 1 strictly local_only event to verify privacy isolation snapshot
    store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=now,
            actor="self",
            content={"title": "Public Doc", "text": "Shareable engineering note"},
            provenance={"connector": "browser-history", "source_id": "ag-pub-1"},
            privacy={"tier": "shareable"},
        )
    )
    store.ingest_event(
        RawEventIn(
            source="wechat",
            kind="message",
            t_start=now + 10,
            actor="Friend",
            content={"title": "Secret", "text": "Strictly local_only private message"},
            context={"session_id": "wx_priv_1", "session_name": "PrivateFriend"},
            provenance={"connector": "wechat-vision-ocr", "source_id": "ag-priv-1"},
            privacy={"tier": "local_only"},
        )
    )

    # Pre-populate realistic Cursor JSON, Claude Code JSON, and Codex TOML
    cursor_cfg = fake_home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True, exist_ok=True)
    cursor_cfg.write_text(json.dumps({"mcpServers": {"other-mcp": {"command": "echo"}}}), encoding="utf-8")

    claude_cfg = fake_home / ".claude.json"
    claude_cfg.write_text(json.dumps({"numStartups": 42, "mcpServers": {"keep-me": {"command": "true"}}}), encoding="utf-8")

    codex_cfg = fake_home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True, exist_ok=True)
    codex_cfg.write_text(
        'model = "o3"\n\n[mcp_servers.existing_srv]\ncommand = "node"\nargs = ["index.js"]\n',
        encoding="utf-8",
    )

    st0 = get_agents_connect_status(hub_dir, home_dir=fake_home)
    assert st0["connected_count"] == 0
    assert st0["visibility"]["raw_shareable"] == 1
    assert st0["visibility"]["raw_local_only"] == 1

    # Install MCP configs into Cursor, Claude Code, and Codex (explicit opt-in MCP profile to verify JSON/TOML merging)
    for cid in ("cursor", "claude_code", "codex"):
        res = install_agent_mcp(cid, data_dir=hub_dir, home_dir=fake_home, profile="compact")
        assert res["ok"] is True
        assert res["client"]["connected"] is True
        assert res["client"]["up_to_date"] is True

    # Verify backups created & unrelated keys/servers preserved!
    assert cursor_cfg.with_name("mcp.json.rawmemory.bak").is_file()
    cursor_parsed = json.loads(cursor_cfg.read_text(encoding="utf-8"))
    assert "other-mcp" in cursor_parsed["mcpServers"]
    assert "raw-memory" in cursor_parsed["mcpServers"]

    claude_parsed = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert claude_parsed["numStartups"] == 42
    assert "keep-me" in claude_parsed["mcpServers"]
    assert "raw-memory" in claude_parsed["mcpServers"]

    codex_parsed = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert codex_parsed["model"] == "o3"
    assert "existing_srv" in codex_parsed["mcp_servers"]
    assert "raw-memory" in codex_parsed["mcp_servers"]

    # Uninstall cleanly and verify zero corruption
    for cid in ("cursor", "claude_code", "codex"):
        res_u = uninstall_agent_mcp(cid, data_dir=hub_dir, home_dir=fake_home)
        assert res_u["client"]["connected"] is False

    assert "raw-memory" not in json.loads(cursor_cfg.read_text(encoding="utf-8"))["mcpServers"]
    assert "other-mcp" in json.loads(cursor_cfg.read_text(encoding="utf-8"))["mcpServers"]
    codex_after = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert "raw-memory" not in (codex_after.get("mcp_servers") or {})
    assert "existing_srv" in codex_after["mcp_servers"]

    # Verify Workbench REST status & HTML shell include Connect Agents Studio
    client = TestClient(create_workbench_app(hub_dir))
    r_st = client.get("/api/agents/status")
    assert r_st.status_code == 200
    assert r_st.json()["visibility"]["raw_local_only"] == 1
    assert "renderAgents" in client.get("/").text


def test_wechat_multisurface_feeds_stitching_privacy_and_chat_isolation(tmp_path: Path) -> None:
    """Verify Moments / Official Account scroll-stitched articles / Favorites never pollute chat sessions and support privacy & deletion."""
    hub_dir = tmp_path / "hub_wx_surf"
    store = HubStore(hub_dir)
    now = int(time.time() * 1000)

    # 1 real chat session
    store.ingest_event(
        RawEventIn(
            source="wechat",
            kind="visible_message",
            t_start=now - 5000,
            actor="Alice",
            content={"title": "Alice · Alice", "text": "下午一起讨论架构"},
            context={"platform": "wechat", "session_id": "wx_chat_alice", "session_name": "Alice", "is_group": False},
            provenance={"connector": "wechat-vision-ocr", "source_id": "wx-chat-1"},
            privacy={"tier": "local_only"},
        )
    )
    # 1 Moment post (local_only)
    mom = store.ingest_event(
        RawEventIn(
            source="wechat",
            kind="moment_post",
            t_start=now - 4000,
            actor="老友B",
            content={"title": "老友B 的朋友圈", "text": "周末去徒步，天气真好"},
            context={
                "platform": "wechat",
                "wechat_surface": "moments",
                "session_id": "wx_surface_moments",
                "session_name": "朋友圈",
                "author": "老友B",
                "time_hint": "10分钟前",
            },
            provenance={"connector": "wechat-vision-ocr", "source_id": "wx-mom-1"},
            privacy={"tier": "local_only"},
        )
    )
    mom_id = mom["event"]["id"]

    # 2 scrolled chunks of the same Official Account article (with overlapping paragraph to test deduplication!)
    art_id = "wx_art_demo0001"
    store.ingest_event(
        RawEventIn(
            source="wechat",
            kind="article_read",
            t_start=now - 3000,
            actor="AI 深度观察",
            content={"title": "本地优先 Agent 架构演进", "text": "第一段引言内容。\n\n第二段核心观点。"},
            context={
                "platform": "wechat",
                "wechat_surface": "articles",
                "session_id": art_id,
                "session_name": "本地优先 Agent 架构演进",
                "article_id": art_id,
                "article_title": "本地优先 Agent 架构演进",
                "account_name": "AI 深度观察",
            },
            provenance={"connector": "wechat-vision-ocr", "source_id": "wx-art-chunk-1"},
            privacy={"tier": "shareable"},
        )
    )
    store.ingest_event(
        RawEventIn(
            source="wechat",
            kind="article_read",
            t_start=now - 2000,
            actor="AI 深度观察",
            content={"title": "本地优先 Agent 架构演进", "text": "第二段核心观点。\n\n第三段总结与展望。"},
            context={
                "platform": "wechat",
                "wechat_surface": "articles",
                "session_id": art_id,
                "session_name": "本地优先 Agent 架构演进",
                "article_id": art_id,
                "article_title": "本地优先 Agent 架构演进",
                "account_name": "AI 深度观察",
            },
            provenance={"connector": "wechat-vision-ocr", "source_id": "wx-art-chunk-2"},
            privacy={"tier": "local_only"},
        )
    )
    # 1 Favorite item
    store.ingest_event(
        RawEventIn(
            source="wechat",
            kind="favorite_item",
            t_start=now - 1000,
            actor="微信收藏 / 订阅号",
            content={"title": "常用部署命令清单", "text": "uv run pytest -q && build"},
            context={
                "platform": "wechat",
                "wechat_surface": "favorites",
                "session_id": "wx_surface_favorites",
                "session_name": "微信收藏 / 订阅号",
            },
            provenance={"connector": "wechat-vision-ocr", "source_id": "wx-fav-1"},
            privacy={"tier": "local_only"},
        )
    )

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Chat session list MUST contain ONLY Alice (zero pollution from Moments / Articles / Favorites!)
    st = client.get("/api/channels/status").json()
    assert [s["session_id"] for s in st["im_sessions"]] == ["wx_chat_alice"]

    # 2. Feeds API returns accurate counts and stitched deduplicated article text
    feeds = client.get("/api/channels/chat/feeds?surface=all").json()
    assert feeds["counts"]["moments"] == 1
    assert feeds["counts"]["articles"] == 1
    assert feeds["counts"]["favorites"] == 1
    assert len(feeds["articles"]) == 1
    stitched = feeds["articles"][0]
    assert stitched["id"] == art_id
    assert stitched["chunk_count"] == 2
    assert stitched["text"].count("第二段核心观点。") == 1
    assert "第一段引言内容。" in stitched["text"] and "第三段总结与展望。" in stitched["text"]

    # Any protected chunk keeps the whole article restricted. Stale clients cannot change it.
    r_pa = client.post(
        "/api/channels/chat/feed/privacy",
        json={"target_id": art_id, "surface": "articles", "tier": "local_only"},
    )
    assert r_pa.status_code == 410
    assert stitched["privacy_tier"] == "local_only"
    assert client.get("/api/channels/chat/feeds").json()["articles"][0]["privacy_tier"] == "local_only"

    r_pm = client.post(
        "/api/channels/chat/feed/privacy",
        json={"target_id": mom_id, "surface": "moments", "tier": "shareable"},
    )
    assert r_pm.status_code == 410
    assert client.get("/api/channels/chat/feeds").json()["items"][0]["privacy_tier"] == "local_only"

    # 4. Delete stitched article removes all chunks cleanly
    r_del = client.delete(f"/api/channels/chat/feed/{art_id}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] == 2
    assert client.get("/api/channels/chat/feeds").json()["counts"]["articles"] == 0

    # Capture switches remain, separate grant settings cannot be posted.
    r_cfg = client.post(
        "/api/channels/chat/config",
        json={
            "capture_moments_enabled": True,
            "capture_articles_enabled": True,
            "capture_favorites_enabled": True,
            "capture_channels_enabled": True,
            "capture_miniprogram_enabled": True,
        },
    )
    assert r_cfg.status_code == 200
    al = r_cfg.json()["allowlist"]
    assert client.post("/api/channels/chat/config", json={"articles_default_shareable": True}).status_code == 410
    assert al["capture_channels_enabled"] is True
    assert al["capture_miniprogram_enabled"] is True


def test_chat_export_decodes_gb18030_utf16_and_scrubs_xml_html_and_pua(tmp_path: Path) -> None:
    """REC-245: non-UTF8 exports must not mojibake, raw <sysmsg>/<msg> XML must never leak, and HTML/PUA clean up."""
    from context_collectors.chat import parse_chat_export_file

    # 1. GB18030-encoded CSV export (common on Windows Excel/export tools)
    gb_csv = tmp_path / "team_sync.csv"
    csv_body = (
        "timestamp,sender,content,session_name\n"
        "2026-11-25 14:00:00,Alice,明天下午三点同步发布计划 &amp; 检查清单,产品同步群\n"
        "2026-11-25 14:01:00,Bob,<sysmsg type=\"revokemsg\"><revokemsg><content>Alice 撤回了一条消息</content><revoketime>1764050460</revoketime></revokemsg></sysmsg>,产品同步群\n"
        "2026-11-25 14:02:00,Alice,\"<msg><appmsg><title>架构设计文档</title><des>核心模块说明</des><url>https://example.org/doc?a=1&b=2</url></appmsg></msg>\",产品同步群\n"
        "2026-11-25 14:03:00,Bob,<msg><emoji fromusername=\"u1\" md5=\"deadbeef\" /></msg>,产品同步群\n"
    )
    gb_csv.write_bytes(csv_body.encode("gb18030"))
    csv_events = parse_chat_export_file(gb_csv)
    assert len(csv_events) == 2
    assert "\ufffd" not in csv_events[0].content["text"]
    assert csv_events[0].content["text"] == "明天下午三点同步发布计划 & 检查清单"
    assert csv_events[0].context["session_name"] == "产品同步群"
    assert "[分享链接] 架构设计文档" in csv_events[1].content["text"]
    assert "核心模块说明" in csv_events[1].content["text"]
    assert csv_events[1].content["url"] == "https://example.org/doc?a=1&b=2"
    assert all("<sysmsg" not in ev.content["text"] and "<emoji" not in ev.content["text"] for ev in csv_events)

    # 2. UTF-16 LE BOM text export with PUA, bidi controls, and zero-width marks
    u16_txt = tmp_path / "sync_notes.txt"
    txt_body = (
        "\u200bAlice\u202a 2026-11-25 15:10\n"
        "好的\ue055，确认收到了\u200b。\n"
        "Bob 2026-11-25 15:11\n"
        "收到 &#39;beta.8&#39; 构建完成\n"
    )
    u16_txt.write_bytes(txt_body.encode("utf-16"))
    txt_events = parse_chat_export_file(u16_txt)
    assert len(txt_events) == 2
    assert txt_events[0].actor == "Alice"
    assert txt_events[0].content["text"] == "好的，确认收到了。"
    assert "\ue055" not in txt_events[0].content["text"]
    assert "\u200b" not in txt_events[0].content["text"]
    assert txt_events[1].content["text"] == "收到 'beta.8' 构建完成"

    # 3. HTML export must ignore <script> and <style> contents while extracting clean chat lines
    html_export = tmp_path / "archive.html"
    html_body = (
        "<!doctype html><html><head><title>研发群</title>"
        "<style>.msg { color: red; }</style>"
        "<script>window.__DATA__ = { secret: 'noise' };</script>"
        "</head><body>"
        "<div>Alice 2026-11-25 16:00</div><div>本周完成接口压测</div>"
        "<div>Bob 2026-11-25 16:01</div><div>太好了，晚点合并</div>"
        "</body></html>"
    )
    html_export.write_bytes(html_body.encode("gb18030"))
    html_events = parse_chat_export_file(html_export)
    assert len(html_events) == 2
    assert all("__DATA__" not in ev.content["text"] and "color: red" not in ev.content["text"] for ev in html_events)
    assert html_events[0].content["text"] == "本周完成接口压测"

    # 4. JSON export with session title newline, <appmsg> refermsg quote, and group sender prefix XML
    json_export = tmp_path / "weflow_xml.json"
    json_export.write_text(
        json.dumps(
            {
                "session": {"accountId": "room_demo@chatroom", "displayName": "核心\n研发群\ue056", "isGroup": True},
                "messages": [
                    {
                        "serverId": "srv_1",
                        "createTime": 1764054000,
                        "senderDisplayName": "Alice\nLead",
                        "content": "wxid_demo:\n<msg><appmsg><title>已修复并发问题</title><refermsg><displayname>Bob</displayname><content>昨天日志有报错</content></refermsg></appmsg></msg>",
                    },
                    {
                        "serverId": "srv_2",
                        "createTime": 1764054060,
                        "senderDisplayName": "Bob",
                        "content": "wxid_demo:\n<sysmsg type=\"pat\"><pat><template>拍了拍</template></pat></sysmsg>",
                    },
                    {
                        "serverId": "srv_3",
                        "createTime": 1764054120,
                        "senderDisplayName": "Bob",
                        "content": "我们在代码里用 <msg> 表示普通结构体，这段不是 XML 噪声",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    json_events = parse_chat_export_file(json_export)
    assert len(json_events) == 2
    assert json_events[0].context["session_name"] == "核心 研发群"
    assert json_events[0].actor == "Alice Lead"
    assert json_events[0].content["text"] == "[回复「Bob: 昨天日志有报错」] 已修复并发问题"
    assert json_events[1].content["text"] == "我们在代码里用 <msg> 表示普通结构体，这段不是 XML 噪声"


def test_chat_cleanup_preserves_zwj_url_params_plain_tags_and_blocks_xml_redos(tmp_path: Path) -> None:
    """Regression suite for REC-245 review findings (ZWJ, plain <msg>, &copy= URL, ReDoS, BOM)."""
    import time as _time

    from context_collectors.chat import (
        _clean_chat_text,
        _decode_chat_bytes,
        looks_like_wechat_thread,
        parse_chat_export_file,
    )

    # 1. ZWJ emojis (👨‍👩‍👧‍👦, 👨‍💻) MUST stay intact in both text and labels
    zwj_txt, _, _ = _clean_chat_text("👨‍👩‍👧‍👦 周末聚餐 👨‍💻\u200b\ue055")
    assert zwj_txt == "👨‍👩‍👧‍👦 周末聚餐 👨‍💻"

    # 2. Legitimate messages starting with <msg> / <sysmsg> or simple <msg>hello</msg> MUST NOT be dropped
    for sample in (
        "<msg> 这个标签在代码里怎么解析？",
        "<sysmsg> 字段在协议里是什么意思？",
        "<msg>hello world</msg>",
    ):
        cleaned, _, handled = _clean_chat_text(sample)
        assert handled is False and cleaned == sample

    # 3. URL query params like &copy=2&reg=3 MUST NOT turn into ©=2®=3 when &amp; is also present
    url_msg, _, _ = _clean_chat_text("Check https://example.org/api?a=1&copy=2&reg=3 &amp; docs")
    assert url_msg == "Check https://example.org/api?a=1&copy=2&reg=3 & docs"

    # 4. Invisible-prefixed and HTML-entity-escaped <sysmsg> envelopes MUST be dropped cleanly
    for hidden_xml in (
        '\u200b<sysmsg type="revokemsg"><revokemsg><content>recalled</content></revokemsg></sysmsg>',
        '&lt;sysmsg type="revokemsg"&gt;&lt;revokemsg/&gt;&lt;/sysmsg&gt;',
        '<!DOCTYPE lolz [<!ENTITY a "xxxxxxxx">]><msg><appmsg><title>&a;</title></appmsg></msg>',
    ):
        cleaned, _, handled = _clean_chat_text(hidden_xml)
        assert handled is True and cleaned == ""

    # 5. <appmsg> with <thumburl> before <url> and entity-escaped &amp; picks real <url> unescaped once
    xml_csv = tmp_path / "appmsg_urls.csv"
    xml_csv.write_text(
        "timestamp,sender,content,session_name\n"
        '2026-11-25 14:00:00,Alice,"<msg><appmsg><title>Use &amp;lt;div&amp;gt; Guide</title>'
        "<thumburl>https://cdn.example.org/thumb.jpg</thumburl>"
        '<url>https://example.org/real?a=1&amp;b=2</url></appmsg></msg>",研发群\n'
        '2026-11-25 14:01:00,Bob,"<msg><appmsg><title>R&D 已确认</title>'
        "<refermsg><displayname>Alice</displayname><content>进展如何</content></refermsg></appmsg></msg>\",研发群\n"
        '2026-11-25 14:02:00,Bob,"<msg><appmsg><title>Q4_P&L.xlsx</title><type>6</type></appmsg></msg>",研发群\n',
        encoding="utf-8",
    )
    evs = parse_chat_export_file(xml_csv)
    assert len(evs) == 3
    assert evs[0].content["url"] == "https://example.org/real?a=1&b=2"
    assert "&lt;div&gt;" in evs[0].content["text"]
    assert evs[1].content["text"] == "[回复「Alice: 进展如何」] R&D 已确认"
    assert evs[2].content["text"] == "[文件] Q4_P&L.xlsx"

    # 6. Malformed repeated <title> XML MUST execute in linear time (<0.2s, zero ReDoS)
    hostile_xml = "<msg><appmsg>" + "<title>" * 18000
    t0 = _time.monotonic()
    _, _, _ = _clean_chat_text(hostile_xml)
    assert (_time.monotonic() - t0) < 0.25

    # 7. Explicit UTF-8 BOM + 1 stray byte stays UTF-8 (does not mojibake as GB18030)
    bom_corrupt = b"\xef\xbb\xbf" + "今天同步计划".encode() + b"\xc3a"
    assert "今天同步计划" in _decode_chat_bytes(bom_corrupt)

    # 8. looks_like_wechat_thread handles leading invisible/bidi characters
    assert looks_like_wechat_thread("\u200bAlice 2026-11-25 14:30\n你好\nBob 2026-11-25 14:31\n收到")



