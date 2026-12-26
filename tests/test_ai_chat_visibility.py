"""Private and hidden records stay out of local agent history. All data is synthetic."""

from __future__ import annotations

import json
from contextlib import closing

import pytest
from test_ai_archive_import import _node
from test_ai_desktop_stores import _INPUT, _OUTPUT, _create_database, _message, _part, _write_blob
from test_cli_history_scope import CLI, append, brain, collector, step
from test_cli_history_scope import path as cli_path

from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.archive import ArchiveError, parse_archive_data
from context_collectors.ai_chat.local_stores import (
    TranscriptSnapshot,
    read_replica,
    read_session_db,
)
from context_collectors.ai_chat.parsers import parse_antigravity_records, parse_codex_file
from context_collectors.ai_chat.web_capture import WebObservation, save_turns, web_events
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

_SECRET = "SyntheticHiddenPine"
_VISIBLE = "SyntheticVisibleElm"


def _mixed():
    return [
        {"type": "text", "text": _SECRET, "hidden": True},
        {"type": "text", "text": _SECRET, "metadata": {"is_private": True}},
        {"type": "text", "text": _SECRET, "channel": "analysis"},
        {"type": "text", "text": _VISIBLE, "private": False},
    ]


def test_tree_archive_only_persists_visible_turns_and_keeps_message_ids(tmp_path):
    nodes = {
        "a": _node("a", "user", "unused"),
        "b": _node("b", "assistant", _SECRET, "a"),
        "c": _node("c", "assistant", _SECRET, "b"),
        "d": _node("d", "assistant", _SECRET, "c"),
        "e": _node("e", "assistant", _VISIBLE, "d"),
    }
    nodes["a"]["message"]["content"]["parts"] = _mixed()
    nodes["b"]["message"]["channel"] = "analysis"
    nodes["c"]["message"]["content"]["is_hidden"] = True
    nodes["d"]["hidden"] = True
    data = [
        {"id": "private-input", "is_temporary_chat": True,
         "mapping": {"x": _node("x", "user", _SECRET)}},
        {"id": "public-input", "mapping": nodes, "current_node": "e"},
    ]
    parsed = parse_archive_data(data)
    assert parsed.sessions == 1
    assert [e.provenance.source_id for e in parsed.events] == ["public-input:a", "public-input:e"]
    assert [e.content["text"] for e in parsed.events] == [_VISIBLE, _VISIBLE]
    assert parsed.events[-1].context["parent_message_id"] == "a"
    assert _SECRET not in str(parsed)
    with closing(HubStore(tmp_path / "hub")) as store:
        assert save_turns(store, parsed.events)["created"] == 2
        store.rebuild_from_l0()
        records = store.list_raw(agent=True)
        assert len(records) == 2 and _SECRET not in str(records)
        for record in records:
            store.delete_raw(record["id"])
        store.rebuild_from_l0()
        assert save_turns(store, parse_archive_data(data).events)["deleted_skipped"] == 2
        assert not store.list_raw(agent=True)


def test_deepseek_hidden_fragment_does_not_rekey_its_visible_sibling():
    chat = {"id": "demo", "mapping": {"n": {"message": {"id": "m", "fragments": [
        {"type": "REQUEST", "content": _VISIBLE},
        {"type": "RESPONSE", "content": _SECRET, "is_hidden": True},
    ]}}}}
    result = parse_archive_data([chat])
    event, = result.events
    assert event.provenance.source_id == "demo:m-user"
    assert event.content["text"] == _VISIBLE and _SECRET not in str(result)


@pytest.mark.parametrize("chat", [
    {"id": "demo", "messages": [
        {"id": "x", "role": "model", "content": {"is_hidden": True, "text": _SECRET}},
        {"id": "a", "role": "user", "content": {"parts": _mixed()}},
    ]},
    {"uuid": "demo", "chat_messages": [
        {"uuid": "x", "sender": "assistant", "content": _mixed(), "text": _SECRET},
        {"uuid": "a", "sender": "human", "text": _SECRET, "metadata": {"is_private": True}},
    ]},
    {"header": "Gemini", "title": "Prompted " + _VISIBLE, "time": "2025-01-02T12:00:00Z",
     "safeHtmlItem": [{"hidden": True, "html": _SECRET}]},
])
def test_flat_exports_never_use_hidden_blocks_or_their_flat_fallback(chat):
    result = parse_archive_data([chat])
    assert [e.content["text"] for e in result.events] == [_VISIBLE]
    assert _SECRET not in str(result)


def test_takeout_html_excludes_hidden_subtrees_only():
    result = parse_archive_data([{
        "header": "Gemini", "title": "Prompted Please list the trees",
        "time": "2025-01-02T12:00:00Z",
        "safeHtmlItem": [{"html": (
            f"<div hidden><div>{_SECRET}</div>{_SECRET}</div>"
            f"<span aria-hidden='true'>{_SECRET}</span>"
            f"<div style='display: none !important'>{_SECRET}</div>"
            f"<input hidden><p>{_VISIBLE}</p>"
        )}],
    }])
    assert [e.content["text"] for e in result.events] == ["Please list the trees", _VISIBLE]
    assert _SECRET not in str(result)


@pytest.mark.parametrize("privacy", [{"tier": "local_only"}, {"tier": "excluded"}, {"private": True}])
def test_explicit_archive_wrapper_restrictions_cannot_be_stripped_by_unwrapping(privacy):
    data = {"privacy": privacy, "conversations": [
        {"id": "demo", "mapping": {"q": _node("q", "user", _SECRET)}},
    ]}
    with pytest.raises(ArchiveError, match="archive_no_visible_turns"):
        parse_archive_data(data)


def test_private_request_excludes_linked_reply_but_not_other_branches():
    nodes = {
        "q": _node("q", "user", "Question"),
        "a": _node("a", "assistant", _VISIBLE, "q"),
        "p": _node("p", "user", _SECRET, "a"),
        "x": _node("x", "assistant", _SECRET, "p"),
        "b": _node("b", "assistant", "Alternative", "q"),
        "c": _node("c", "user", "Next", "x"),
    }
    nodes["p"]["message"]["metadata"] = {"is_private": True}
    result = parse_archive_data([{"id": "demo", "mapping": nodes}])
    assert [e.content["text"] for e in result.events] == ["Question", _VISIBLE, "Alternative", "Next"]
    assert _SECRET not in str(result)


@pytest.mark.parametrize("session", ["PrIvAtE", "TEMPORARY", "incognito"])
def test_reserved_browser_session_cannot_enter_via_live_endpoint(session):
    observation = WebObservation(
        provider="chatgpt", host="chatgpt.com", session=session, observed_at=now_ms(),
        incomplete=False, turns=[dict(id="prompt", index=0, text=_SECRET, role="user")],
    )
    with pytest.raises(HubStoreError):
        web_events(observation)


def test_hidden_request_also_excludes_its_replica_reply(tmp_path):
    blob = _write_blob(tmp_path, [
        dict(_INPUT, content=_SECRET, isPrivate=True),
        dict(_OUTPUT, message={"type": "text", "content": _SECRET}),
        dict(_INPUT, id="visible", requestId="other", content=_VISIBLE),
    ])
    snapshot = TranscriptSnapshot("grok", set())
    read_replica(blob, snapshot)
    assert [e.content["text"] for e in snapshot.events] == [_VISIBLE]
    assert _SECRET not in str(snapshot)
    data = json.loads(blob.read_bytes())
    data["value"]["metadata"] = {"incognito": True}
    blob.write_text(json.dumps(data))
    snapshot = TranscriptSnapshot("grok", set())
    read_replica(blob, snapshot)
    assert not snapshot.events and not snapshot.current


def test_desktop_sql_only_projects_visible_text_parts(tmp_path):
    path = tmp_path / "session.sqlite"
    with closing(_create_database(path)) as db:
        _message(db, "a", "user")
        _part(db, "a", _VISIBLE)
        _part(db, "a", _SECRET, pid="hidden", hidden=True)
        _part(db, "a", _SECRET, pid="private", visibility="private")
        _message(db, "b", "assistant", extra={"isPrivate": True})
        _part(db, "b", _SECRET)
        _message(db, "c", "assistant")
        _part(db, "c", _SECRET, metadata={"hidden": True})
        db.commit()
    snapshot = TranscriptSnapshot("zcode", set())
    read_session_db(path, snapshot)
    assert [e.content["text"] for e in snapshot.events] == [_VISIBLE]
    assert not snapshot.gaps["pending_bodies"]
    assert _SECRET not in str(snapshot)


def test_antigravity_private_turn_stays_suppressed_across_resume(tmp_path):
    def step(i, kind, text, **extra):
        return i, dict(type=kind, content=text, step_index=i, **extra)

    args = dict(conversation_id="sample", path=tmp_path / "synthetic.jsonl", cli=True)
    events, state = parse_antigravity_records(
        [step(0, "USER_INPUT", _SECRET, metadata={"is_private": True})], **args,
    )
    assert not events and _SECRET not in str(state)
    events, state = parse_antigravity_records([
        step(1, "PLANNER_RESPONSE", _SECRET),
        step(2, "USER_INPUT", _VISIBLE),
        step(3, "PLANNER_RESPONSE", _SECRET, channel="analysis"),
    ], state=state, **args)
    assert [e.content["text"] for e in events] == [_VISIBLE] and _SECRET not in str(state)


def test_codex_private_session_does_not_reopen_on_appended_task(tmp_path):
    def line(tag, **payload):
        return json.dumps({"type": tag, "payload": payload}) + "\n"

    path = tmp_path / "rollout.jsonl"
    path.write_text(line("session_meta", id="sample", source="cli", is_temporary=True, cwd=_SECRET))
    state = {}
    assert not parse_codex_file(path, state_out=state)
    offset = path.stat().st_size
    with path.open("a") as stream:
        stream.write(line("event_msg", type="task_started", turn_id="task"))
        stream.write(line("event_msg", type="user_message", message=_SECRET))
    assert _SECRET not in str(state)
    assert not parse_codex_file(path, state=state, byte_offset=offset)
    assert not parse_codex_file(path)


def _downgrade_checkpoint(cps, key, *, missing):
    cp = cps.get("ai_chat", key)
    cursor = cp["cursor"]
    cursor["state"].pop(missing)
    cursor["state"]["handoff_turn"] = False
    cps.put(
        "ai_chat", key, cursor=cursor,
        **{k: cp[k] for k in ("inode", "file_size", "mtime_ns", "byte_offset")},
    )


@pytest.mark.parametrize("provider", ["codex", CLI])
def test_private_guard_upgrade_only_emits_unacknowledged_rows(tmp_path, provider, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    if provider == CLI:
        path = cli_path(brain(home))
        append(path, step(0, "already delivered"))
        # The pre-visibility cursor falls in a second batch. A budget pause
        # must preserve the previous acknowledgement without losing the guard.
        append(path, *([{"type": "STATUS"}] * 4999))
        append(path, step(1, "already delivered too"), dict(step(2, _SECRET), is_private=True))
        reader = collector(home, CLI)
        missing = "visibility_checked"
        tail = [step(3, _SECRET, kind="PLANNER_RESPONSE"), step(4, _VISIBLE)]
    else:
        path = home / "rollout-01234567-0123-4000-8000-012345678901.jsonl"

        def msg(text, *, role="user", **extra):
            return {"type": "event_msg", "payload": {
                "type": role + "_message", "message": text, **extra,
            }}

        append(path, {"type": "session_meta", "payload": {"id": path.stem[8:], "source": "cli"}},
               msg("already delivered"), msg(_SECRET, is_private=True))
        reader = AIChatCollector(AIChatPaths(codex_sessions=home, enabled_providers={"codex"}))
        missing = "private_session"
        tail = [msg(_SECRET, role="agent"), msg(_VISIBLE)]

    delivered = []
    with closing(HubStore(tmp_path / "hub")) as hub:
        sink = DirectHubSink(hub)
        original = sink.emit_batch

        def capture(name, events):
            delivered.extend(e.content["text"] for e in events)
            return original(name, events)

        monkeypatch.setattr(sink, "emit_batch", capture)
        cps = HubCheckpointStore(hub)
        key = f"{provider}:{path}"
        assert reader.sync(sink, cps).created == (2 if provider == CLI else 1)
        _downgrade_checkpoint(cps, key, missing=missing)
        delivered.clear()
        assert reader.sync(sink, cps).sources_unchanged == 1
        assert missing not in cps.get("ai_chat", key)["cursor"]["state"]
        append(path, *tail)
        if provider == CLI:
            assert not reader.sync(sink, cps, max_bytes_per_cycle=1).created
            assert cps.get("ai_chat", key)["cursor"]["visibility_through_line"] == 5002
        assert reader.sync(sink, cps).created == 1
        assert delivered == [_VISIBLE]
        assert _SECRET not in str(hub.list_raw())
        assert "visibility_through_line" not in cps.get("ai_chat", key)["cursor"]
        assert reader.sync(sink, cps).sources_unchanged == 1
