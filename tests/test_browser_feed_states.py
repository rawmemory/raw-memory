"""Scoped feed actions keep the right target and never imply a read or server confirmation."""

from __future__ import annotations

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.browser_ingest import validate_capture
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

_PAGE = "https://feed.example.org/home"
_ITEM = "https://feed.example.org/posts/81"
_START = now_ms() - 30_000
_OBJECTS = "/api/channels/browser/objects"
_ORIGIN = {"Origin": "chrome-extension://" + "b" * 32}


def _event(n, action=None, *, outcome="ui_transition", elapsed=0, **patch):
    view = action is None
    start = _START if view else _START + n * 100
    ctx = {
        "capture_method": "mv3", "engine": "chromium", "visit_id": "visit", "profile_ref": "profile",
        "parent_source_id": "mv3:visit", "page_ref": "feed", "capture_seq": n, "curation_tier": "raw",
        "duration_source": "foreground", "dwell_ms": start - _START + elapsed, "content_source": "none",
        "item_url": _ITEM, "item_ref": "01" * 8,
    }
    content = {"title": "", "text": "", "url": _PAGE, "url_norm": _PAGE}
    if view:
        ctx.update(content_source="dom", item_visible_ms=elapsed, content_observed_at_ms=start)
        content.update(text="Fixture post", author="Fixture")
    else:
        ctx.update(view_seq=1, reaction=action, reaction_evidence=outcome)
    return {
        "source": "browser", "actor": "self", "kind": "feed_view" if view else "feed_reaction",
        "t_start": start, "t_end": start + elapsed, "content": content, "context": {**ctx, **patch},
        "provenance": {"connector": "browser-mv3", "locator": _PAGE,
                       "source_id": "mv3:visit#view-1" if view else f"mv3:visit#reaction-{n}"},
    }


def _post(client, events):
    response = client.post("/api/v2/events/batch", json={"events": events}, headers=_ORIGIN)
    assert response.status_code == 201, response.text
    return response.json()


def test_instant_feed_actions_are_linked_when_their_snapshot_arrives_and_extends(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        actions = [_event(4, "save"), _event(3, "like")]
        assert _post(client, actions)["created"] == 2
        assert client.get(_OBJECTS).json()["quality"]["linked_actions"] == 0
        instant = _event(2)
        assert _post(client, [instant])["created"] == 1
        result = client.get(_OBJECTS, params={"state": "saved", "action": "like"}).json()
        post, = result["items"]
        rid = post["content_evidence_id"]
        assert post["url"] == _ITEM and post["text"] == "Fixture post"
        assert post["relationship"]["liked"]["value"] is True
        assert post["relationship"]["saved"]["value"] is True
        assert post["relationship"]["bookmarked"]["value"] is None
        assert post["attention"]["visible_ms"] == 0
        assert result["quality"]["linked_actions"] == result["quality"]["eligible_actions"] == 2
        later = _event(5, elapsed=2450)
        _post(client, [later])
        assert _post(client, [instant, *actions])["existing"] == 3
        detail = client.get(_OBJECTS + "/" + post["id"]).json()
        assert detail["item"]["content_evidence_id"] == rid
        assert detail["item"]["attention"]["visible_ms"] == 2450
        assert [r["action"] for r in detail["history"]] == ["save", "like", None]
        assert not store.list_raw(agent=True)
        store.delete_raw(rid)
        result = client.get(_OBJECTS).json()
        assert result["quality"]["linked_actions"] == 0
        assert result["items"][0]["text"] == ""
        assert "Fixture post" not in client.get("/api/channels/browser/recent").text


def test_feed_vote_and_save_undo_preserve_distinct_intent_and_outcome(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        _post(client, [_event(2), _event(3, "like"), _event(4, "upvote"), _event(5, "save"),
                       _event(6, "unsave", outcome="rolled_back")])
        post, = client.get(_OBJECTS, params={"state": "rolled_back"}).json()["items"]
        assert all(post["relationship"][k]["value"] is True for k in ("saved", "liked", "upvoted"))
        _post(client, [_event(8, "unlike", outcome="unconfirmed"), _event(7, "unupvote")])
        post, = client.get(_OBJECTS, params={"state": "unconfirmed"}).json()["items"]
        assert post["relationship"]["liked"]["value"] is None
        assert post["relationship"]["upvoted"]["value"] is False
        assert post["relationship"]["saved"]["value"] is True
        _post(client, [_event(9, "unsave")])
        assert not client.get(_OBJECTS, params={"state": "saved"}).json()["items"]
        result = client.get(_OBJECTS, params={"action": "save"}).json()
        assert result["items"][0]["relationship"]["saved"]["value"] is False
        assert result["quality"]["linked_actions"] == 7
        with pytest.raises(HubStoreError, match="Immutable"):
            store.ingest_event(_event(8, "unlike", outcome="ui_transition"))


def test_feed_collision_on_a_different_permalink_never_borrows_the_wrong_text(tmp_path):
    with TestClient(create_workbench_app(tmp_path)) as client:
        _post(client, [_event(2), _event(3, "like", item_url=_ITEM + "0")])
        result = client.get(_OBJECTS, params={"state": "liked"}).json()
        post, = result["items"]
        assert not post["text"] and result["quality"]["linked_actions"] == 0
        for path in ("/api/channels/browser/recent", "/api/channels/source/browser/events"):
            action, = [r for r in client.get(path).json()["items"] if r["kind"] == "feed_reaction"]
            assert not action["local_visit"].get("item")
            assert "Fixture" not in action["title"]


@pytest.mark.parametrize("row", [
    _event(2, item_url=None), _event(2, item_url=_ITEM + "?query=discard"), _event(2, item_visible_ms=1),
    _event(3, "like", outcome="confirmed"), _event(3, "like", elapsed=5001),
    _event(3, "follow"), _event(3, "downvote"), _event(3, "save", view_seq=0),
])
def test_feed_expansion_does_not_widen_other_fields(row):
    with pytest.raises(HubStoreError):
        validate_capture(RawEventIn.model_validate(row))


def test_feed_instant_snapshot_requires_an_addressable_view():
    instant = _event(2)
    instant["provenance"]["source_id"] = "mv3:visit#view-0"
    with pytest.raises(HubStoreError):
        validate_capture(RawEventIn.model_validate(instant))
