"""Device-bound browser observations, historical audiences and L0 replay."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.api import create_app
from context_hub.models import PrivacyRuleIn, now_ms
from context_hub.store import HubStore, HubStoreError

_ORIGIN = {"Origin": "chrome-extension://" + "b" * 32}
_URL = "https://docs.example.org/story"
_FEED = "https://feed.example.org/home"
_BATCH = "/api/v2/events/batch"
_START = now_ms() - 120_000
_ITEM = "ab" * 8


def sample(kind: str, visit: str = "reading", *, seq: int = 2, dwell: int = 20_000, **extra):
    feed = kind.startswith("feed")
    url = _FEED if feed else _URL
    parent = "mv3:" + visit
    suffix = {"page_read": "", "reading_progress": "#reading", "link_follow": "#follow",
              "feed_view": "#view-1", "feed_reaction": "#reaction-2"}[kind]
    ctx = {
        "capture_method": "mv3", "engine": "chromium", "visit_id": visit, "profile_ref": "testProfile",
        "tab_ref": "testTab", "document_ref": "book" if not feed else "index",
        "page_ref": "story" if not feed else "feed", "capture_seq": seq, "curation_tier": "raw",
        "duration_source": "foreground", "dwell_ms": dwell, "word_count": 0, "scroll_depth": 0.0,
        "content_source": "none",
    }
    content = {"title": "", "text": "", "url": url, "url_norm": url}
    if suffix:
        ctx.update(parent_source_id=parent)
    end = _START + dwell
    if kind == "page_read":
        content.update(title="Fixture", text="A single story 正文")
        ctx.update(content_source="dom", han_chars=2, latin_words=3, word_count=5)
    if kind == "reading_progress":
        ctx.update(boundary="hidden", focus_count=2, viewport_coverage=0.25, scrollable=True, scroll_depth=0.95)
    if feed:
        ctx.update(item_ref=_ITEM, item_url="https://feed.example.org/entry/100")
        if kind == "feed_view":
            content.update(text="Sample", author="Synthetic")
            ctx.update(item_visible_ms=dwell, content_source="dom", word_count=1, latin_words=1, han_chars=0,
                       content_observed_at_ms=_START, truncated=False)
        else:
            end = _START + 250
            ctx.update(reaction="unlike", reaction_evidence="ui_transition", view_seq=1)
    if kind == "link_follow":
        content.update(source_url=_FEED + "?part=3")
        end = _START
        ctx.update(from_visit="timeline", from_page="feed", from_item=_ITEM, view_seq=1, clicked_at_ms=_START - 500,
                   navigation_source="same_tab", target_match="href", dwell_ms=0, duration_source="unknown")
    return {
        "source": "browser", "kind": kind, "actor": "self", "t_start": _START, "t_end": end,
        "context": {**ctx, **extra}, "content": content, "privacy": {"tier": "shareable"},
        "provenance": {"connector": "browser-mv3", "source_id": parent + suffix, "locator": url},
    }


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_transport_confines_observations_to_owner(tmp_path: Path, factory):
    store = HubStore(tmp_path)
    store.upsert_privacy_rule(PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1))
    events = [sample("reading_progress"), sample("feed_view", "timeline"),
              sample("feed_reaction", "timeline"), sample("link_follow")]
    client = TestClient(factory(tmp_path), headers=_ORIGIN)
    assert client.post(_BATCH, json={"events": events}).json()["created"] == 4
    assert client.post(_BATCH, json={"events": events}).json()["existing"] == 4
    assert not store.list_raw(agent=True)
    assert "part=3" not in json.dumps(list(store.raw_log.iter_events()))
    assert len(list(store.raw_log.iter_events())) == 4
    for row in store.list_raw(agent=False):
        assert row["privacy"]["locked"] and row["privacy"]["tier"] == "local_only"
        with pytest.raises(HubStoreError, match="must remain local"):
            store.update_raw_privacy(row["id"], "shareable")
        with pytest.raises(HubStoreError):
            store.get_raw(row["id"], agent=True)


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_new_attention_is_available_on_device_and_keeps_original_audience(tmp_path, factory):
    from context_hub.delivery import external_delivery

    store = HubStore(tmp_path / "source")
    client = TestClient(factory(tmp_path / "source"), headers=_ORIGIN)
    grant = {"tier": "shareable", "locked": True, "device_bound": True}
    observations = [sample("reading_progress"), sample("link_follow"),
                    sample("feed_view", "timeline"), sample("feed_reaction", "timeline")]
    batch = [{**r, "privacy": grant} for r in observations]
    assert client.post(_BATCH, json={"events": batch}).json()["created"] == len(batch)
    assert client.post(_BATCH, json={"events": batch}).json()["existing"] == len(batch)
    # A new copy of an observation already delivered by a previous client
    # must not grant access, even with a higher sequence and a longer read.
    store.ingest_event(sample("reading_progress", "old"))
    store.ingest_event({**sample("reading_progress", "old", seq=4, dwell=23_000), "privacy": grant})
    rebuilt = HubStore(tmp_path / "rebuilt")
    shutil.copytree(store.raw_log.root, rebuilt.raw_log.root, dirs_exist_ok=True)
    rebuilt.rebuild_from_l0()
    for hub in (store, rebuilt):
        assert len(hub.list_raw(agent=False)) == len(batch) + 1
        rows = hub.list_raw(agent=True)
        assert {r["kind"] for r in rows} == {r["kind"] for r in batch} and len(rows) == len(batch)
        for r in rows:
            assert hub.get_raw(r["id"], agent=True)["privacy"]["device_bound"] is True
            assert r["privacy"]["locked"] and r["context"]["visit_id"] != "old"
        with external_delivery():
            assert not hub.list_raw(agent=True)
            for r in rows:
                with pytest.raises(HubStoreError):
                    hub.get_raw(r["id"], agent=True)


@pytest.mark.parametrize("priority", [10, 100, 110])
def test_navigation_inherits_restricted_origin_and_rejects_missing_grants(tmp_path, priority):
    store = HubStore(tmp_path)
    grant = {"tier": "shareable", "locked": True, "device_bound": True}
    store.upsert_privacy_rule(PrivacyRuleIn(scope="source", match_value="browser",
                                           default_tier="shareable", priority=1))
    store.upsert_privacy_rule(PrivacyRuleIn(scope="domain", match_value="private.example.org",
                                           default_tier="local_only", priority=priority))
    linked = sample("feed_view", "linked", item_url="https://sub.private.example.org/docs")
    linked["content"].update(url="https://sub.private.example.org/home", url_norm="https://sub.private.example.org/home")
    linked["provenance"]["locator"] = linked["content"]["url"]
    store.ingest_event({**linked, "privacy": grant})
    main = sample("reading_progress", "private")
    main["content"].update(url="https://private.example.org/", url_norm="https://private.example.org/")
    main["provenance"]["locator"] = main["content"]["url"]
    store.ingest_event({**main, "privacy": grant})
    for n, host in enumerate(("mail.google.com", "private.example.org")):
        link = sample("link_follow", f"v{n}")
        link["content"]["source_url"] = f"https://{host}/inbox"
        store.ingest_event({**link, "privacy": grant})
    for n, missing in enumerate(grant):
        access = {k: v for k, v in grant.items() if k != missing}
        store.ingest_event({**sample("reading_progress", f"p{n}"), "privacy": access})
    assert len(store.list_raw(agent=False)) == 7
    assert not store.list_raw(agent=True)


@pytest.mark.parametrize("on_device", [True, False])
def test_visit_projection_uses_exact_identity_and_separate_evidence(tmp_path, on_device):
    store = HubStore(tmp_path)
    store.upsert_privacy_rule(PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1))
    events = [sample("link_follow"), sample("reading_progress"), sample("page_read", dwell=5000),
              sample("feed_view", "timeline"), sample("feed_reaction", "timeline"),
              sample("page_read", "revisit", dwell=2000)]
    if on_device:
        for event in events:
            if event["kind"] != "page_read":
                event["privacy"].update(device_bound=True, locked=True)
    store.ingest_batch(events)
    client = TestClient(create_workbench_app(tmp_path))
    for path in ("/api/channels/source/browser/events", "/api/channels/browser/recent"):
        data = client.get(path).json()["items"]
        by_kind = {i["kind"]: i for i in data}
        reads = {i["dwell_ms"]: i for i in data if i["kind"] == "page_read"}
        assert set(reads) == {2000, 20_000}
        assert not reads[2000]["local_visit"]
        body = reads[20_000]
        assert body["browser_evidence"]["foreground_ms"] == 5000
        assert body["browser_evidence"]["han_chars"] == 2
        progress = body["local_visit"]["progress"]
        assert progress["id"] == by_kind["reading_progress"]["id"]
        assert progress["focus_count"] == 2 and progress["viewport_coverage"] == 0.25
        link = body["local_visit"]["incoming"]
        assert link["source_url"] == _FEED
        view = by_kind["feed_view"]["browser_evidence"]
        reaction = by_kind["feed_reaction"]["browser_evidence"]
        assert link["from_visit_ref"] == view["visit_ref"]
        assert link["from_item_ref"] == reaction["item_ref"] == view["item_ref"] != _ITEM
        assert reaction["action"] == "unlike"
        assert by_kind["feed_view"]["url"].endswith("/entry/100")
        assert by_kind["feed_reaction"]["title"] == "Synthetic · Sample"
        assert body["local_visit"]["item"]["id"] == by_kind["feed_view"]["id"]
        assert "Synthetic" in body["local_visit"]["item"]["title"]
    shared = client.get("/api/channels/source/browser/events?privacy=shareable").json()["items"]
    assert len(shared) == (6 if on_device else 2)
    assert all(not row["local_visit"] for row in shared)
    assert {r["dwell_ms"] for r in shared if r["kind"] == "page_read"} == {2000, 5000}
    filtered = client.get("/api/channels/source/browser/events?domain=feed.example.org").json()["items"]
    assert {i["kind"] for i in filtered} == {"feed_view", "feed_reaction"}
    assert (_FEED in json.dumps(store.list_raw(agent=True))) is on_device
    hidden = by_kind["feed_view"]["id"]
    with_focus = client.get("/api/channels/source/browser/events",
                            params={"privacy": "shareable", "focus_event_id": hidden}).json()
    assert (hidden in {row["id"] for row in with_focus["items"]}) is on_device
    store.delete_raw(hidden)
    removed = client.get("/api/channels/source/browser/events").json()["items"]
    assert not any(row["local_visit"].get("item") for row in removed)
    assert "Synthetic" not in json.dumps(removed)


@pytest.mark.parametrize("kind", ["reading_progress", "feed_view"])
def test_monotonic_checkpoint_replay_and_regression(tmp_path, kind):
    store = HubStore(tmp_path / "original")
    original = sample(kind, seq=1)
    rid = store.ingest_event(original)["event"]["id"]
    later = sample(kind, seq=3, dwell=65_000)
    assert store.ingest_event(later)["status"] == "updated"
    assert store.ingest_event(original)["status"] == "existing"
    assert store.get_raw(rid)["context"]["dwell_ms"] == 65_000
    with pytest.raises(HubStoreError, match="Regressing"):
        store.ingest_event(sample(kind, seq=4, dwell=35_000))
    if kind == "feed_view":
        with pytest.raises(HubStoreError, match="identity"):
            store.ingest_event(sample(kind, seq=4, dwell=80_000, item_ref="34" * 8))
    assert len(list(store.raw_log.iter_events())) == 2
    rebuilt = HubStore(tmp_path / "rebuilt")
    shutil.copytree(store.raw_log.root, rebuilt.raw_log.root, dirs_exist_ok=True)
    rebuilt.rebuild_from_l0()
    assert len(rebuilt.list_raw(agent=False)) == 1 and not rebuilt.list_raw(agent=True)
    assert rebuilt.get_raw(rid)["context"]["dwell_ms"] == 65_000


@pytest.mark.parametrize(("kind", "patch"), [
    ("reading_progress", {"dwell_ms": 40_000}), ("reading_progress", {"boundary": "invented"}),
    ("reading_progress", {"focus_count": False}), ("reading_progress", {"viewport_coverage": 1.5}),
    ("reading_progress", {"article_estimate": {"text": "reject"}}),
    ("reading_progress", {"scrollable": False}), ("reading_progress", {"form_value": "bad"}),
    ("feed_view", {"item_visible_ms": 0}), ("feed_view", {"item_ref": "not-a-ref"}),
    ("feed_view", {"item_url": "https://other.example/path"}), ("feed_view", {"han_chars": -1}),
    ("feed_reaction", {"reaction": "clicked"}), ("feed_reaction", {"reaction_evidence": "press"}),
    ("feed_reaction", {"input": "bad"}), ("link_follow", {"clicked_at_ms": _START - 13000}),
    ("link_follow", {"from_page": "story"}), ("link_follow", {"target_match": "guessed"}),
])
def test_bad_measurements_rejected_before_append(tmp_path, kind, patch):
    store = HubStore(tmp_path)
    event = sample(kind)
    event["context"].update(patch)
    with pytest.raises(HubStoreError):
        store.ingest_event(event)
    assert not list(store.raw_log.iter_events())


def test_source_of_navigation_must_be_allowed(tmp_path):
    client = TestClient(create_app(tmp_path), headers=_ORIGIN)
    (tmp_path / "browser_config.json").write_text(json.dumps({"blocked_domains": ["feed.example.org"]}))
    resp = client.post(_BATCH, json={"events": [sample("page_read"), sample("link_follow")]})
    assert resp.status_code == 403
    assert not list(HubStore(tmp_path).raw_log.iter_events())


def test_reading_signals_do_not_create_artificial_episodes_or_cross_post_links(tmp_path):
    store = HubStore(tmp_path)
    one = sample("feed_view", "first")
    two = sample("feed_view", "second", item_ref="cd" * 8, item_url="https://feed.example.org/entry/101")
    assert store.ingest_batch([one, two, sample("reading_progress")])["created"] == 3
    with store._tx(False) as conn:
        for table in ("episodes", "episode_events", "event_anchors", "links"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert not store.list_raw(agent=True)
    assert len(store.list_raw(agent=False)) == 3
    assert all(not r.get("episode_id") and not r.get("project") for r in store.list_raw(agent=False))


def test_browser_workspace_renders_provenance_and_escapes_private_previews(tmp_path):
    store = HubStore(tmp_path)
    post = sample("feed_view", "timeline")
    post["content"]["text"] = "<img src=x onerror=alert(1)>"
    store.ingest_batch([
        post, sample("feed_reaction", "timeline"), sample("page_read", dwell=5000),
        sample("link_follow"), sample("reading_progress"),
    ])
    client = TestClient(create_workbench_app(tmp_path))
    payload = {
        "html": _render_workbench_html(modular=False),
        "rows": client.get("/api/channels/source/browser/events").json(),
    }
    script = r'''
    const {JSDOM} = require("jsdom");
    const assert = require("node:assert/strict");
    const payload = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const dom = new JSDOM(payload.html, {
      url: "http://127.0.0.1:8765/#channels/browser",
      runScripts: "dangerously",
      pretendToBeVisual: true,
      beforeParse(w) {
        w.fetch = async () => ({ ok:true, json:async()=>({}) });
        w.matchMedia = () => ({ matches:false, addEventListener(){} });
      },
    });
    const w = dom.window;
    w.__browserRows = payload.rows;
    const html = w.eval('STATE.rawStreamSource="browser";STATE.rawStreamData=window.__browserRows;' +
      'renderBrowserWorkspace({source:"browser", counts:{}})');
    const el = w.document.createElement("div");
    el.innerHTML = html;
    assert.equal(el.querySelectorAll(".feed-row").length, 5);
    assert.equal(el.querySelectorAll("[data-ch-action=toggle-raw-privacy]").length, 0);
    const available = payload.rows.items.filter(item => item.privacy_tier !== "local_only");
    assert.equal(el.querySelectorAll("[data-ch-action=promote-raw]").length, available.length);
    assert.equal(el.querySelectorAll(".ch-legacy-label").length, 5 - available.length);
    assert.equal(el.querySelectorAll("[onerror]").length, 0);
    assert.equal(el.querySelectorAll("details.browser-proof:not([open])").length, 5);
    const summaries = [...el.querySelectorAll(".browser-proof summary")].map(e=>e.textContent).join(" ");
    assert.doesNotMatch(summaries, /配置 [0-9a-f]{6}|访问 [0-9a-f]{6}/);
    assert.match(summaries, /累计前台 20\.0 秒/);
    assert.match(el.querySelector(".browser-proof div").textContent, /配置 [0-9a-f]{6}/);
    assert.match(el.textContent, /累计前台 20\.0 秒/);
    assert.match(el.textContent, /前台可见 20\.0 秒/);
    assert.match(el.textContent, /2 个汉字/);
    assert.match(el.textContent, /取消点赞/);
    assert.match(el.textContent, /停留区域约 25%/);
    assert.match(el.textContent, /来源 · Synthetic/);
    assert.ok(el.querySelector("a[href='https://feed.example.org/entry/100']"));
    assert.equal(w.browserSourceLink({kind:'page_read',local_visit:{item:{url:'javascript:alert(1)'}}}), '');
    // This synchronous component test ends before the global dashboard refresh.
    process.exit(0);
    '''
    subprocess.run(
        ["node", "-e", script], cwd=Path(__file__).resolve().parents[1] / "extensions/browser",
        text=True, input=json.dumps(payload), check=True, timeout=20,
    )


@pytest.mark.parametrize(("kind", "patch"), [
    ("link_follow", {"from_item": "11" * 8}),
    ("feed_reaction", {"reaction": "like"}),
])
def test_retries_cannot_replace_an_existing_action(tmp_path, kind, patch):
    store = HubStore(tmp_path)
    store.ingest_event(sample(kind))
    with pytest.raises(HubStoreError, match="Immutable"):
        store.ingest_event(sample(kind, **patch))
    assert len(list(store.raw_log.iter_events())) == 1


def test_browser_objects_preserve_page_totals_and_scoped_reactions(tmp_path):
    store = HubStore(tmp_path)
    store.ingest_batch([sample("link_follow"), sample("reading_progress"), sample("page_read", dwell=5000),
                        sample("feed_view", "timeline"), sample("feed_reaction", "timeline"),
                        sample("page_read", "revisit", dwell=2000)])
    client = TestClient(create_workbench_app(tmp_path))
    path = "/api/channels/browser/objects"
    rows = {r["type"]: r for r in client.get(path).json()["items"]}
    assert set(rows) == {"post", "page"}
    page = rows["page"]["attention"]
    assert page["visits"] == 2 and page["foreground_ms"] == 22_000 and page["scroll_depth"] == .95
    assert page["viewport_coverage"] == .25 and not page["visible_ms"]
    post = rows["post"]
    assert post["attention"]["visible_ms"] == 20_000 and not post["attention"]["foreground_ms"]
    assert post["relationship"]["liked"]["value"] is False
    history = client.get(path + "/" + post["id"]).json()["history"]
    follow, = [row for row in history if row["kind"] == "link_follow"]
    assert follow["direction"] == "outgoing" and follow["source_url"] == _FEED


def test_browser_object_links_plain_page_visits_with_article_estimate(tmp_path):
    store = HubStore(tmp_path)
    size = {"observed_at_ms": _START + 500, "truncated": False, "han_chars": 7, "latin_words": 4}
    source = sample("reading_progress", visit="timeline", page_ref="feed", article_estimate=size)
    source["content"].update(url=_FEED, url_norm=_FEED)
    source["provenance"]["locator"] = _FEED
    follow = sample("link_follow")
    for key in ("from_item", "view_seq"):
        del follow["context"][key]
    store.ingest_batch([follow, source])
    client = TestClient(create_workbench_app(tmp_path))
    path = "/api/channels/browser/objects"
    rows = {r["url"]: r for r in client.get(path, params={"action": "link_follow"}).json()["items"]}
    assert set(rows) == {_FEED, _URL}
    stats = rows[_FEED]["attention"]
    assert stats["focus_count"] == 2 and stats["article_estimate"] == size
    for url, direction in ((_FEED, "outgoing"), (_URL, "incoming")):
        events = client.get(path + "/" + rows[url]["id"]).json()["history"]
        link, = [h for h in events if h["action"] == "link_follow"]
        assert link["direction"] == direction
        assert link["target_object_id"] == rows[_URL]["id"]
        assert link["source_object_id"] == rows[_FEED]["id"]


def test_copy_after_brief_visit_preserves_excerpt_without_placeholder(tmp_path):
    store = HubStore(tmp_path)
    clip = sample("page_read", dwell=300, capture_trigger="implicit_copy", content_source="selection",
                  action_source="trusted_event", parent_source_id="mv3:reading")
    clip.update(kind="excerpt", t_end=_START)
    clip["provenance"]["source_id"] = "mv3:reading#ex-3-abc"
    clip["content"].update(title="请稍候... · 划词摘录", text="> Quick reference")
    store.ingest_event(clip)
    client = TestClient(create_workbench_app(tmp_path))
    item, = client.get("/api/channels/browser/objects").json()["items"]
    assert item["last_action"]["action"] == "copy_event"
    assert item["quality"] == {"level": "action", "reason": "excerpt"}
    assert "Quick reference" in item["text"] and "请稍候" not in item["title"]
