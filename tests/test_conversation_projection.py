"""Legacy wire metadata is not an owner's statement, a task or a search hit."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from context_hub.context_brief import build_brief
from context_hub.context_changes import Cursor, digest
from context_hub.context_mentions import mentions
from context_hub.context_stream import RawContext, Scope
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

_META = "<USER_SETTINGS_CHANGE>我来提交纸鸢的最终稿。 internalmarker</USER_SETTINGS_CHANGE>"
_NOTE = "<oai-mem-citation>\n<citation_entries>internalmarker</citation_entries>\n</oai-mem-citation>"


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    try:
        yield store
    finally:
        store.close()


def _put(store, body, *, title="Sample", role="user", channel="ai_chat"):
    return store.ingest_event({
        "id": "ev_garden", "source": channel, "kind": "chat_turn",
        "project": "garden", "actor": "self" if role == "user" else "assistant",
        "privacy": {"tier": "shareable"}, "t_start": now_ms() - 60_000,
        "content": {"title": title, "text": body},
        "context": {"role": role, "session_id": "gallery", "origin": "user"},
        "provenance": {"connector": "chat-history/test", "source_id": "gallery:single"},
    })


@pytest.mark.parametrize(("role", "hidden"), [("user", _META), ("assistant", _NOTE)])
@pytest.mark.parametrize("long", [False, True])
def test_same_clean_view_for_snapshot_search_and_expansion(hub, role, hidden, long):
    before = "Questions" + (" about gardens." * 2300 if long else "")
    visible = before + "\n\nField notes"
    raw = before + "\n" + hidden + "\nField notes"
    _put(hub, raw, role=role, title="Sample " + hidden.split("</")[0])
    stream = RawContext(hub)
    snapshot = stream.snapshot(excerpt=12)
    item, = snapshot["items"]
    assert item["reflexive_filtered"]
    assert "internalmarker" not in json.dumps(snapshot)
    assert item["role"] == ("self" if role == "user" else "agent")
    assert item["title"]
    pins = {item["id"]: item["stamp"]}
    page = stream.page(excerpt=12)
    assert page["items"] == [item]
    assert stream.current(pins, excerpt=12)[item["id"]] == item
    text = item["text"]
    at = item["next_offset"]
    while at is not None:
        chunk = stream.expand(item["id"], stamp=item["stamp"], offset=at, limit=2300)
        assert "internalmarker" not in json.dumps(chunk)
        text += chunk["text"]
        at = chunk["next_offset"]
    assert text == visible
    assert not stream.snapshot(Scope(query="internalmarker"))["items"]
    assert not stream.page(Scope(query="internalmarker"))["items"]
    assert not mentions(stream, "internalmarker", mine=False, since_ms=0)["items"]
    found, = mentions(stream, "Field notes", mine=False, since_ms=0)["items"]
    assert "internalmarker" not in found["excerpt"] and "Field notes" in found["excerpt"]
    with hub.read_snapshot() as db:
        row = db.execute("SELECT * FROM raw_events").fetchone()
        blob = row["body_blob_sha256"]
        assert (hub.blobs.verify_blob_text(blob) if blob else row["body_text"]) == raw


def test_metadata_alone_is_not_a_human_commitment(hub):
    _put(hub, _META, title=_META)
    item, = RawContext(hub).snapshot()["items"]
    assert item["role"] != "self"
    assert not item["text"]
    assert "internalmarker" not in json.dumps(item)
    assert not build_brief(hub)["items"]


def test_real_promise_before_settings_is_still_a_scoped_candidate(hub):
    promise = "我来提交纸鸢的最终稿。"
    _put(hub, promise + "\n<USER_SETTINGS_CHANGE>取消之前的安排。</USER_SETTINGS_CHANGE>")
    for cloud in (False, True):
        lead, = build_brief(hub, project="garden", cloud=cloud)["items"]
        assert lead["type"] == "check_with_owner" and "纸鸢" in lead["title"]
        assert RawContext(hub).expand(lead["id"], stamp=lead["stamp"])["text"] == promise


@pytest.mark.parametrize(("channel", "body"), [
    ("ai_chat", "How do you spell <USER_SETTINGS_CHANGE> as an XML tag?"),
    ("ai_chat", "A literal <oai-mem-citation> tag in this manual."),
    ("fixture.notes", "In the example, " + _META),
])
def test_preserve_prose_and_nonchat_content(hub, channel, body):
    _put(hub, body, channel=channel, title=body)
    item = RawContext(hub).expand("ev_garden")
    assert item["text"] == body and item["title"] == body


def test_a_pre_projection_cursor_cannot_retain_stale_search_hits(hub):
    _put(hub, "Field notes\n" + _META)
    stream = RawContext(hub)

    def before(scope):
        with hub.read_snapshot() as db:
            token = Cursor(db, digest(asdict(scope)))
            return token.encode(phase="ready", seq=token.high, at=now_ms())

    for scope in (Scope(), Scope(source="ai_chat"), Scope(query="internalmarker")):
        with pytest.raises(HubStoreError, match="cursor"):
            stream.page(scope, cursor=before(scope))
    unrelated = Scope(source="calendar.local")
    assert not stream.page(unrelated, cursor=before(unrelated))["items"]


def test_discard_unfinished_settings_tail_without_treating_it_as_a_promise(hub):
    raw = "Ordinary question\n<USER_SETTINGS_CHANGE>\n我来提交纸鸢的最终稿。"
    _put(hub, raw, title=raw)
    item, = RawContext(hub).snapshot(excerpt=0)["items"]
    assert item["title"] == "Ordinary question" and not item["text"]
    assert RawContext(hub).expand("ev_garden")["text"] == "Ordinary question"
    assert not build_brief(hub)["items"]


def test_projection_version_guards_stale_offsets_and_task_citations(hub, monkeypatch):
    from context_hub import context_stream

    _put(hub, "Field notes\n" + _META)
    stream = RawContext(hub)
    item, = stream.snapshot()["items"]
    monkeypatch.setattr(context_stream, "CHAT_VIEW", "future-view")
    assert not stream.current({item["id"]: item["stamp"]}, excerpt=200)
    with pytest.raises(HubStoreError, match="changed"):
        stream.expand(item["id"], stamp=item["stamp"], offset=2)
    fresh, = stream.snapshot()["items"]
    assert (fresh["ref"], fresh["revision"]) == (item["ref"], item["revision"])
    assert fresh["stamp"] != item["stamp"]
