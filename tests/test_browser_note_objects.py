"""Local Note is an explicit endorsement, independent of automatic attention and site actions."""

from contextlib import closing

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.models import now_ms
from context_hub.store import HubStore

_PAGE = "https://news.example.org/articles"
_POST = "https://news.example.org/articles/31"
_ITEM = {"item_url": _POST, "item_ref": "28" * 8}
_START = now_ms() - 90_000
_PATH = "/api/channels/browser/objects"


def _event(n, target, text, *, item=None, profile="profile", title=""):
    at = _START + n * 1000
    visit = "visit" + profile
    parent = "mv3:" + visit
    ctx = {
        "capture_method": "mv3", "engine": "chromium", "visit_id": visit, "profile_ref": profile,
        "parent_source_id": parent, "page_ref": "page", "capture_seq": n, "curation_tier": "raw",
        "duration_source": "foreground", "dwell_ms": 2000, "content_source": "dom",
        "word_count": len(text.split()), "scroll_depth": 0, **(item or {}),
    }
    start = at
    if target == "feed_view":
        kind, suffix = target, f"#view-{n}"
        start = at - 900
        ctx.update(item_visible_ms=900, content_observed_at_ms=at)
    elif target == "feed_reaction":
        kind, suffix = target, f"#reaction-{n}"
        ctx.update(content_source="none", reaction="save", reaction_evidence="ui_transition", view_seq=1)
    elif target == "page_read":
        kind, suffix = target, ""
    else:
        kind, suffix = "content_note", f"#note-{n}"
        ctx.update(action="note", action_source="extension_command", note_target=target, truncated=False,
                   content_observed_at_ms=at, content_source="selection" if target == "selection" else
                   "dom" if text else "metadata")
    return {
        "source": "browser", "actor": "self", "kind": kind, "t_start": start, "t_end": at,
        "context": ctx, "content": {"url": _PAGE, "url_norm": _PAGE, "text": text, "title": title},
        "provenance": {"connector": "browser-mv3", "locator": _PAGE, "source_id": parent + suffix},
    }


def _post(client, *events):
    result = client.post("/api/v2/events/batch", json={"events": events},
                         headers={"Origin": "chrome-extension://" + "b" * 32})
    assert result.status_code == 201, result.text
    return result.json()


def test_note_on_post_is_independent_of_site_actions_and_passive_views(tmp_path):
    with closing(HubStore(tmp_path)) as store, TestClient(create_workbench_app(tmp_path)) as client:
        note = _event(3, "post", "A useful post", item=_ITEM)
        assert _post(client, note)["created"] == 1
        assert _post(client, note)["existing"] == 1
        result = client.get(_PATH, params={"state": "noted", "action": "note"}).json()
        post, = result["items"]
        assert post["url"] == _POST and post["type"] == "post"
        assert post["history_count"] == 1
        assert result["quality"]["eligible_actions"] == result["quality"]["views"] == 0
        assert post["attention"]["visible_ms"] == post["attention"]["foreground_ms"] == 0
        noted = post["relationship"]["noted"]
        assert noted == {"value": True, "observed_at_ms": note["t_start"], "evidence": "extension_command",
                         "evidence_id": post["content_evidence_id"], "note_target": "post"}
        for key in ("saved", "bookmarked", "liked"):
            assert post["relationship"][key]["value"] is None
        assert not store.list_raw(agent=True)

        # A later note is delivered before the original observation.
        _post(client, _event(4, "selection", "Selected phrase", item=_ITEM),
              _event(2, "feed_reaction", "", item=_ITEM), _event(1, "feed_view", "A useful post", item=_ITEM))
        result = client.get(_PATH, params={"state": "noted", "action": "save", "q": "Selected phrase"}).json()
        updated, = result["items"]
        assert updated["id"] == post["id"] and updated["text"] == "A useful post"
        assert updated["history_count"] == 4 and updated["relationship"]["saved"]["value"] is True
        assert updated["attention"]["visible_ms"] == 900 and updated["attention"]["foreground_ms"] == 0
        assert result["quality"]["linked_actions"] == result["quality"]["eligible_actions"] == 1
        history = client.get(_PATH + "/" + post["id"]).json()["history"]
        assert history[0]["text"] == "Selected phrase" and history[0]["note_target"] == "selection"
        assert history[0]["foreground_ms"] is None and history[0]["url"] == _POST
        assert history[0]["evidence_id"] == updated["relationship"]["noted"]["evidence_id"]
        assert history[0]["evidence"] == "extension_command"
        store.delete_raw(history[0]["evidence_id"])
        previous, = client.get(_PATH, params={"state": "noted"}).json()["items"]
        assert previous["relationship"]["noted"] == noted
        store.delete_raw(noted["evidence_id"])
        assert not client.get(_PATH, params={"state": "noted"}).json()["items"]
        saved, = client.get(_PATH, params={"state": "saved"}).json()["items"]
        assert saved["relationship"]["noted"]["value"] is None


def test_selection_keeps_full_quote_without_replacing_article_or_marking_other_objects(tmp_path):
    with TestClient(create_workbench_app(tmp_path)) as client:
        quote = "Chosen passage " * 55 + "end of selection"
        _post(client, _event(1, "page_read", "Article body", title="Published piece"),
              _event(2, "selection", quote), _event(3, "feed_view", "Different card", item=_ITEM),
              _event(1, "page_read", "Another profile", profile="second"))
        result = client.get(_PATH, params={"state": "noted"}).json()
        page, = result["items"]
        assert page["text"] == "Article body" and page["type"] == "page"
        assert page["relationship"]["noted"]["evidence_id"] in page["evidence_ids"]
        note, read = client.get(_PATH + "/" + page["id"]).json()["history"]
        assert note["text"] == quote and read["kind"] == "page_read"
        assert note["action"] == "note" and note["note_target"] == "selection"
        assert len(client.get(_PATH).json()["items"]) == 3


def test_explicit_notes_survive_empty_snapshot_and_url_only_selection(tmp_path):
    with TestClient(create_workbench_app(tmp_path)) as client:
        _post(client, _event(1, "page", "", title="Loading..."))
        page, = client.get(_PATH).json()["items"]
        assert not page["title"] and not page["text"]
        assert page["quality"] == {"level": "action", "reason": "content_note"}
        assert page["relationship"]["noted"]["note_target"] == "page"
        _post(client, _event(2, "selection", _POST))
        same, = client.get(_PATH, params={"q": _POST}).json()["items"]
        assert same["id"] == page["id"] and same["text"] == _POST
