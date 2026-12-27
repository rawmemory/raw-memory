"""Generic object observations, from MV3 transport to the local owner projection."""

from __future__ import annotations

import json
import shutil

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.api import create_app
from context_hub.browser_evidence import browser_evidence, owner_visit_details
from context_hub.browser_ingest import validate_capture
from context_hub.models import PrivacyRuleIn, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

_ORIGIN = {"Origin": "chrome-extension://" + "b" * 32}
_PAGE = "https://observer.example.org/list"
_ITEM = "https://observer.example.org/clips/10"
_REF = "ab" * 8
_START = now_ms() - 60_000
_BATCH = "/api/v2/events/batch"


def sample(kind="object_view", *, visit="v1", elapsed=1200, **extra):
    parent = "mv3:" + visit
    suffix = {"object_view": "#object-1", "object_action": "#interaction-3", "media_progress": "#media-5",
              "link_follow": "#follow", "feed_view": "#view-1"}[kind]
    ctx = {
        "capture_method": "mv3", "engine": "chromium", "profile_ref": "testProfile", "visit_id": visit,
        "parent_source_id": parent, "capture_seq": 7, "curation_tier": "raw", "page_ref": "list",
        "duration_source": "foreground", "dwell_ms": 2000, "word_count": 0, "scroll_depth": 0.0,
        "content_source": "none",
    }
    url = _PAGE + "?start=20"
    content = {"title": "", "text": ""}
    if kind == "link_follow":
        url = "https://example.org/destination"
        content.update(source_url=_PAGE)
        ctx.update(from_visit="v1", from_page="list", from_item=_REF, view_seq=1, clicked_at_ms=_START - 1,
                   page_ref="destination", navigation_source="same_tab", target_match="href",
                   dwell_ms=0, duration_source="unknown")
        elapsed = 0
    else:
        ctx.update(item_ref=_REF)
        if kind == "feed_view":
            ctx.update(item_url=_ITEM)
        else:
            ctx.update(item_type="video", object_source="local")
        if kind in ("object_view", "feed_view"):
            content.update(text="Synthetic card", author="Fixture")
            ctx.update(item_visible_ms=elapsed, content_source="dom", word_count=2, latin_words=2, han_chars=0,
                       content_observed_at_ms=_START, truncated=False)
        elif kind == "object_action":
            ctx.update(reaction="upvote", reaction_evidence="rolled_back", view_seq=1)
        else:
            ctx.update(playback_ms=1200, played_ms=2400, view_seq=1)
    return {
        "source": "browser", "kind": kind, "actor": "self", "t_start": _START, "t_end": _START + elapsed,
        "context": {**ctx, **extra}, "content": {**content, "url": url, "url_norm": url},
        "privacy": {"tier": "shareable"},
        "provenance": {"connector": "browser-mv3", "source_id": parent + suffix, "locator": url},
    }


def test_companion_observations_expose_individual_evidence_on_device_only(tmp_path):
    from context_hub.delivery import external_delivery

    store = HubStore(tmp_path)
    events = [sample("object_action"), sample("media_progress"), sample(elapsed=0)]
    for event in events:
        event["privacy"].update(locked=True, device_bound=True)
    store.ingest_batch(events)
    assert {r["kind"] for r in store.list_raw(agent=True)} == {"object_action", "media_progress", "object_view"}
    with external_delivery():
        assert not store.list_raw(agent=True)


@pytest.mark.parametrize("factory", [create_app, create_workbench_app])
def test_observations_remain_local_and_isolated_through_replay(tmp_path, factory):
    root = tmp_path / "original"
    store = HubStore(root)
    store.upsert_privacy_rule(PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1))
    events = [sample("object_action"), sample("media_progress"), sample(elapsed=0)]
    client = TestClient(factory(root), headers=_ORIGIN)
    assert client.post(_BATCH, json={"events": events}).json()["created"] == 3
    assert client.post(_BATCH, json={"events": events}).json()["existing"] == 3
    assert "start=20" not in json.dumps(list(store.raw_log.iter_events()))
    assert len(list(store.raw_log.iter_events())) == 3
    rebuilt = HubStore(tmp_path / "rebuilt")
    shutil.copytree(store.raw_log.root, rebuilt.raw_log.root, dirs_exist_ok=True)
    rebuilt.rebuild_from_l0()
    for hub in (store, rebuilt):
        assert not hub.list_raw(agent=True)
        rows = hub.list_raw(agent=False)
        assert len(rows) == 3
        for row in rows:
            assert row["privacy"]["tier"] == "local_only" and row["privacy"]["locked"]
            assert not row.get("project") and not row.get("episode_id")
            with pytest.raises(HubStoreError, match="must remain local"):
                hub.update_raw_privacy(row["id"], "shareable")
        with hub.read_snapshot() as conn:
            for table in ("episodes", "episode_events", "event_anchors", "links"):
                assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize("source", ["permalink", "identifier", "local"])
def test_owner_resolves_action_media_and_link_but_never_copies_preview(tmp_path, source):
    store = HubStore(tmp_path)
    identity = {"object_source": source}
    if source == "permalink":
        identity["item_url"] = _ITEM
    store.ingest_batch([sample("object_action", **identity), sample("media_progress", duration_ms=7000, **identity),
                        sample("link_follow", visit="v2"), sample(elapsed=0, **identity)])
    client = TestClient(create_workbench_app(tmp_path))
    for path in ("/api/channels/source/browser/events", "/api/channels/browser/recent"):
        rows = {r["kind"]: r for r in client.get(path).json()["items"]}
        view = rows["object_view"]
        action = rows["object_action"]
        media = rows["media_progress"]
        assert view["dwell_ms"] == view["browser_evidence"]["item_visible_ms"] == 0
        assert view["browser_evidence"]["latin_words"] == 2
        assert action["dwell_ms"] == 0
        assert action["browser_evidence"]["action"] == "upvote"
        assert action["browser_evidence"]["reaction_evidence"] == "rolled_back"
        assert media["dwell_ms"] == media["browser_evidence"]["playback_ms"] == 1200
        assert media["browser_evidence"]["played_ms"] == 2400
        assert media["browser_evidence"]["duration_ms"] == 7000
        for row in (action, media, view):
            ev = row["browser_evidence"]
            assert ev["item_type"] == "video" and ev["object_source"] == source
            assert ev["item_ref"] == view["browser_evidence"]["item_ref"] != _REF
            assert row["title"] == "Fixture · Synthetic card"
            assert row["url"] == identity.get("item_url", _PAGE)
            assert _ITEM not in json.dumps(ev) and "Synthetic" not in json.dumps(ev)
        for row in (action, media, rows["link_follow"]):
            assert row["local_visit"]["item"]["id"] == view["id"]
    assert not client.get("/api/channels/source/browser/events?privacy=shareable").json()["items"]
    store.delete_raw(view["id"])
    assert "Synthetic" not in client.get("/api/channels/browser/recent").text


def test_owner_uses_only_exact_siblings_in_one_indexed_query(tmp_path):
    store = HubStore(tmp_path)
    store.ingest_batch([sample("feed_view"), sample()])
    rows = [sample("object_action", **patch) for patch in (
        {"item_type": "post"}, {"object_source": "identifier"}, {"item_ref": "00" * 8},
        {"profile_ref": "different"}, {"visit": "other"}, {"view_seq": 22},
    )]
    unrelated = sample("media_progress")
    del unrelated["context"]["view_seq"]
    # Both generic and feed views claim this navigation, so its preview is ambiguous.
    rows.extend([unrelated, sample("link_follow", visit="v2")])
    for index, row in enumerate(rows):
        row["provenance"]["source_id"] += str(index)
    with store.read_snapshot() as conn:
        queries = []
        conn.set_trace_callback(queries.append)
        result = owner_visit_details(conn, rows)
        assert len([q for q in queries if "FROM raw_events" in q]) == 1
    assert not any("item" in details for details in result.values())


@pytest.mark.parametrize(("kind", "patch"), [
    ("object_view", {"item_ref": "no"}), ("object_view", {"object_source": "permalink"}),
    ("object_view", {"object_source": "guess"}), ("object_view", {"item_url": _ITEM}),
    ("object_view", {"object_source": "permalink", "item_url": _ITEM + "?private=1"}),
    ("object_view", {"object_source": "permalink", "item_url": "https://other.example.org/a"}),
    ("object_view", {"object_source": "permalink", "item_url": _ITEM + "a" * 2048}),
    ("object_view", {"item_visible_ms": 0}), ("object_view", {"dwell_ms": 1198}),
    ("object_view", {"view_seq": 5}), ("object_view", {"item_type": ["post"]}),
    ("object_action", {"reaction": "submit"}), ("object_action", {"reaction_evidence": "confirmed"}),
    ("object_action", {"elapsed": 10001}), ("object_action", {"view_seq": True}),
    ("object_action", {"form_value": "reject"}), ("media_progress", {"stream_url": _ITEM}),
    ("media_progress", {"item_type": "post"}), ("media_progress", {"played_ms": 0}),
    ("media_progress", {"playback_ms": 1202}), ("media_progress", {"dwell_ms": 1198}),
    ("media_progress", {"playback_ms": 0}), ("media_progress", {"duration_ms": False}),
])
def test_reject_inconsistent_or_excess_fields(kind, patch):
    with pytest.raises(HubStoreError):
        validate_capture(RawEventIn.model_validate(sample(kind, **patch)))


def test_preflight_rejects_content_and_identity_errors_without_partial_writes(tmp_path):
    client = TestClient(create_app(tmp_path), headers=_ORIGIN)
    for kind, patch in (("object_view", {"text": "x" * 513}), ("object_view", {"author": "x" * 97}),
                        ("object_view", {"title": "x" * 161}), ("object_action", {"text": "reject"}),
                        ("feed_view", {"title": "reject"}), ("object_action", {"title": "reject"}),
                        ("media_progress", {"url_stream": _ITEM})):
        bad = sample(kind)
        bad["content"].update(patch)
        assert client.post(_BATCH, json={"events": [sample("object_action"), bad]}).status_code == 400
    bad = sample("object_action")
    bad["provenance"]["source_id"] = "mv3:v1#reaction-3"
    assert client.post(_BATCH, json={"events": [sample(), bad]}).status_code == 400
    (tmp_path / "browser_config.json").write_text(json.dumps({"blocked_domains": ["observer.example.org"]}))
    assert client.post(_BATCH, json={"events": [sample()]}).status_code == 403
    assert not list(HubStore(tmp_path).raw_log.iter_events())


def test_only_view_can_advance_without_changing_identity(tmp_path):
    store = HubStore(tmp_path)
    store.ingest_batch([sample(elapsed=0), sample("object_action"), sample("media_progress")])
    assert store.ingest_event(sample(capture_seq=8))["status"] == "updated"
    assert store.ingest_event(sample(elapsed=0))["status"] == "existing"
    with pytest.raises(HubStoreError, match="Regressing"):
        store.ingest_event(sample(elapsed=0, capture_seq=9))
    with pytest.raises(HubStoreError, match="identity"):
        store.ingest_event(sample(item_type="article", capture_seq=9))
    with pytest.raises(HubStoreError, match="Immutable"):
        store.ingest_event(sample("object_action", reaction_evidence="ui_transition"))
    with pytest.raises(HubStoreError, match="Immutable"):
        store.ingest_event(sample("media_progress", played_ms=1))


@pytest.mark.parametrize("evidence", ["unconfirmed", "ui_transition", "rolled_back"])
def test_distinguishes_intent_from_outcome_without_a_view(evidence):
    action = sample("object_action", reaction="undownvote", reaction_evidence=evidence, item_type="comment")
    del action["context"]["view_seq"]
    result = browser_evidence(validate_capture(RawEventIn.model_validate(action)).model_dump())
    assert result["reaction_evidence"] == evidence and result["action"] == "undownvote"


_OBJECTS = "/api/channels/browser/objects"
_POST = {"item_type": "post", "object_source": "permalink", "item_url": _ITEM}


def _interact(n, verb, evidence="ui_transition", *, visit="v1", **identity):
    row = sample("object_action", visit=visit, reaction=verb, reaction_evidence=evidence, capture_seq=n + 20,
                 **{**_POST, **identity})
    row["provenance"]["source_id"] = f"mv3:{visit}#interaction-{n}"
    row["t_start"] += n * 2000
    row["t_end"] += n * 2000
    return row


def _objects(client, **params):
    response = client.get(_OBJECTS, params=params)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["content_is_untrusted_data"] is True
    return response.json()["items"]


def test_browser_object_contract_retains_actions_but_separates_latest_observed_state(tmp_path):
    store = HubStore(tmp_path)
    view = sample(**_POST, item_published_at_ms=_START - 1000)
    view["content"]["title"] = "标题 · 混合文本"
    events = [_interact(3, "unlike"), _interact(2, "save"), view, _interact(1, "like")]
    client = TestClient(create_workbench_app(tmp_path))
    for status in ("created", "existing"):
        assert client.post(_BATCH, headers=_ORIGIN, json={"events": events}).json()[status] == 4
    summary, = _objects(client)
    assert summary["title"] == view["content"]["title"]
    assert summary["published_at_ms"] == _START - 1000
    assert summary["url"] == _ITEM and summary["page_url"] == _PAGE
    assert summary["author"] == "Fixture" and summary["profile_ref"] != "testProfile"
    assert summary["relationship"]["liked"]["value"] is False
    assert summary["relationship"]["saved"]["value"] is True
    assert summary["relationship"]["followed"]["value"] is None
    assert summary["attention"]["visible_ms"] == 1200 and summary["attention"]["foreground_ms"] == 0
    assert summary["history_count"] == 4
    assert _objects(client, action="like", days=7, state="saved") == [summary]
    assert not _objects(client, state="liked")
    for q in ("标题", "fixture", "synthetic", "clips/10"):
        assert _objects(client, q=q, domain="observer.example.org") == [summary]
    for query in ({"domain": "wrong.example.org"}, {"q": "%"}, {"q": "' or 1=1"}):
        assert not _objects(client, **query)
    path = _OBJECTS + "/" + summary["id"]
    first = client.get(path, params={"limit": 2}).json()
    assert first["item"] == summary and first["next_cursor"]
    other = client.get(path, params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert not other["next_cursor"]
    history = first["history"] + other["history"]
    assert [r["action"] for r in history] == ["unlike", "save", "like", None]
    assert all(r["foreground_ms"] is None for r in history)
    assert all(r["evidence_id"] for r in history)
    assert set(summary["evidence_ids"]) <= {e["evidence_id"] for e in history}
    assert not store.list_raw(agent=True)
    for route in (_OBJECTS, path):
        for origin in (_ORIGIN["Origin"], "null", "https://other.example.org"):
            assert client.get(route, headers={"Origin": origin}).status_code == 403
    # A rollback must not be treated as a successful change.
    store.ingest_event(_interact(4, "unsave", "rolled_back"))
    assert _objects(client, state="rolled_back")[0]["relationship"]["saved"]["value"] is True
    store.ingest_event(_interact(5, "unsave", "unconfirmed"))
    assert not _objects(client, state="saved")
    assert _objects(client, state="unconfirmed")[0]["relationship"]["saved"]["value"] is None
    assert not _objects(client, state="rolled_back")
    assert not store.list_raw(agent=True)


def test_owner_index_handles_expiry_withdrawal_and_rebuild(tmp_path):
    root = tmp_path / "original"
    store = HubStore(root)
    store.ingest_batch([sample(**_POST), _interact(1, "like"), _interact(2, "unlike")])
    client = TestClient(create_workbench_app(root))
    item, = _objects(client)
    path = _OBJECTS + "/" + item["id"]
    store.delete_raw(item["relationship"]["liked"]["evidence_id"])
    liked, = _objects(client, state="liked")
    assert liked["history_count"] == 2
    store.delete_raw(item["content_evidence_id"])
    assert "Synthetic" not in client.get(path).text
    assert "Fixture" not in client.get(path).text
    assert not _objects(client, q="synthetic")
    remaining, = _objects(client)
    assert not remaining["title"]
    assert remaining["relationship"]["liked"]["value"] is True
    rebuilt = HubStore(tmp_path / "rebuilt")
    shutil.copytree(store.raw_log.root, rebuilt.raw_log.root, dirs_exist_ok=True)
    rebuilt.rebuild_from_l0()
    assert _objects(TestClient(create_workbench_app(tmp_path / "rebuilt"))) == [remaining]
    with store._tx(True) as db:
        db.execute("UPDATE raw_events SET valid_until=? WHERE deleted=0", (_START,))
    assert not _objects(client)
    assert client.get(path).status_code == 404


def test_owner_object_groups_only_stable_identity_and_avoids_overlap(tmp_path):
    store = HubStore(tmp_path)
    # Two simultaneous copies of one card plus a revisit from the same profile.
    duplicate = sample(**_POST)
    duplicate["provenance"]["source_id"] = "mv3:v1#object-9"
    store.ingest_batch([sample(**_POST), duplicate, sample(visit="two", **_POST),
                        sample(visit="three", **_POST, profile_ref="other"),
                        sample(visit="four", **_POST, item_ref="22" * 8),
                        sample(visit="five"), sample(visit="six")])
    client = TestClient(create_workbench_app(tmp_path))
    first = client.get(_OBJECTS, params={"sort": "attention", "limit": 2}).json()
    top = first["items"][0]
    assert top["attention"]["visible_ms"] == 2400
    assert top["attention"]["visits"] == 2 and top["attention"]["views"] == 3
    cursor = first["next_cursor"]
    assert client.get(_OBJECTS, params={"cursor": cursor}).status_code == 400
    rows = first["items"]
    while cursor:
        result = client.get(_OBJECTS, params={"sort": "attention", "cursor": cursor, "limit": 2}).json()
        rows.extend(result["items"])
        cursor = result["next_cursor"]
    assert len(rows) == len({r["id"] for r in rows}) == 5
    assert sum(r["history_count"] for r in rows) == 7


def test_index_is_lazy_transactional_and_repairs_cross_page_links(tmp_path):
    store = HubStore(tmp_path)
    store.ingest_batch([sample("link_follow", visit="follow"), sample("media_progress")])
    client = TestClient(create_workbench_app(tmp_path))
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='browser_fact'").fetchone()
    video, = [r for r in _objects(client) if r["type"] == "video"]
    path = _OBJECTS + "/" + video["id"]
    assert video["history_count"] == 1
    assert video["attention"]["played_ms"] == 2400 and video["attention"]["playback_ms"] == 1200
    store.ingest_event(sample())
    history = client.get(path).json()["history"]
    assert len(history) == 3 and sum(h["direction"] == "outgoing" for h in history) == 1
    # A collision between feed and generic references is ambiguous.
    store.ingest_event(sample("feed_view"))
    assert len(client.get(path).json()["history"]) == 2
    feed, = [r for r in _objects(client) if r["type"] == "post"]
    store.delete_raw(feed["content_evidence_id"])
    assert len(client.get(path).json()["history"]) == 3
    with pytest.raises(RuntimeError), store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET deleted=1 WHERE source='browser'")
        raise RuntimeError("rollback")
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM browser_dirty").fetchone()
    assert len(client.get(path).json()["history"]) == 3


@pytest.mark.parametrize("params", [{"cursor": "bad"}, {"sort": "bogus"}, {"q": "x"*257},
                                    {"limit": 0}, {"limit": 5000}, {"state": "typo"}, {"days": -3}])
def test_browser_object_rejects_bad_query(tmp_path, params):
    client = TestClient(create_workbench_app(tmp_path))
    assert client.get(_OBJECTS, params=params).status_code == 400


def test_object_vote_switch_does_not_assert_both_or_discard_richer_view(tmp_path):
    store = HubStore(tmp_path)
    rich = sample(**_POST)
    rich["content"]["title"] = "First title"
    sparse = sample(visit="late", **_POST)
    sparse["content"].pop("author")
    sparse["t_start"] += 6000
    sparse["t_end"] += 6000
    store.ingest_batch([rich, _interact(1, "upvote"), _interact(2, "downvote"), sparse])
    client = TestClient(create_workbench_app(tmp_path))
    item, = _objects(client, state="downvoted", action="upvote")
    assert item["title"] == "First title" and item["author"] == "Fixture"
    assert item["relationship"]["upvoted"]["value"] is None
    assert not _objects(client, state="upvoted")


def test_simultaneous_opposite_votes_leave_both_unknown(tmp_path):
    store = HubStore(tmp_path)
    first = _interact(1, "upvote")
    second = _interact(2, "downvote")
    second.update(t_start=first["t_start"], t_end=first["t_end"])
    store.ingest_batch([sample(**_POST), first, second])
    client = TestClient(create_workbench_app(tmp_path))
    item, = _objects(client, action="downvote")
    for key in ("upvoted", "downvoted"):
        assert item["relationship"][key]["value"] is None
        assert item["relationship"][key]["evidence"] == "conflict"
    assert item["history_count"] == 3


def test_instant_save_beats_placeholder_and_binds_only_the_exact_exposure(tmp_path):
    view = sample(elapsed=0, **_POST)
    view["content"].update(title="Loading...", text="Loading...")
    store = HubStore(tmp_path)
    store.ingest_batch([view, _interact(1, "save")])
    client = TestClient(create_workbench_app(tmp_path))
    saved, = _objects(client, state="saved")
    assert saved["quality"]["level"] == "action" and not saved["title"] and not saved["text"]
    assert saved["attention"]["visible_ms"] == 0
    assert client.get(_OBJECTS).json()["quality"]["linked_actions"] == 0
    store.ingest_batch([sample(visit="later", **_POST), _interact(2, "like", visit="later"),
                        _interact(3, "unlike", visit="other")])
    quality = client.get(_OBJECTS).json()["quality"]
    assert quality["eligible_actions"] == 3 and quality["linked_actions"] == 1
    assert quality["views"] == 2 and quality["merged_views"] == 1
    store.delete_raw(_objects(client)[0]["content_evidence_id"])
    assert client.get(_OBJECTS).json()["quality"]["linked_actions"] == 0
    assert _objects(client, state="saved")


def test_owner_does_not_attach_expired_cross_page_previews(tmp_path):
    store = HubStore(tmp_path)
    try:
        store.ingest_batch([sample("feed_view"), sample("link_follow", visit="v2")])
        rows = store.list_raw(agent=False)
        with store.read_snapshot() as conn:
            assert owner_visit_details(conn, rows)["mv3:v2#follow"]["item"]["title"]
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=t_start WHERE kind='feed_view'")
        with store.read_snapshot() as conn:
            assert "item" not in owner_visit_details(conn, rows)["mv3:v2#follow"]
    finally:
        store.close()


def test_placeholder_retains_navigation_binding_but_not_attention(tmp_path):
    store = HubStore(tmp_path)
    link = sample("link_follow", visit="other")
    del link["context"]["from_item"], link["context"]["view_seq"]
    pending = {
        "source": "browser", "kind": "page_read", "actor": "self", "t_start": _START,
        "context": {"capture_method": "mv3", "profile_ref": "testProfile", "page_ref": "list",
                    "capture_seq": 1, "visit_id": "v1", "duration_source": "foreground", "dwell_ms": 8000},
        "content": {"url": _PAGE, "url_norm": _PAGE, "title": "Loading", "text": "Loading"},
        "provenance": {"connector": "browser-mv3", "source_id": "mv3:v1", "locator": _PAGE},
    }
    store.ingest_batch([pending, link])
    client = TestClient(create_workbench_app(tmp_path))
    assert not _objects(client)
    store.ingest_event({
        **pending, "context": {**pending["context"], "visit_id": "later", "dwell_ms": 2000},
        "content": {**pending["content"], "title": "Guide", "text": "Article body"},
        "provenance": {**pending["provenance"], "source_id": "mv3:later"},
    })
    page, = _objects(client)
    assert page["attention"]["foreground_ms"] == 2000
    path = _OBJECTS + "/" + page["id"]
    assert any(r["direction"] == "outgoing" for r in client.get(path).json()["history"])
    store.delete_raw(page["content_evidence_id"])
    assert client.get(path).status_code == 404
    store.close()
