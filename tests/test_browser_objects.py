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
                        ("object_view", {"title": "reject"}), ("object_action", {"text": "reject"}),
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
