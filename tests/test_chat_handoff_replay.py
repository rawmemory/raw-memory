"""The local dispatch receipt must not be imported as another owner's ordinary request."""

from __future__ import annotations

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import (
    parse_antigravity_records,
    parse_claude_code_records,
    parse_codex_file,
    parse_gemini_export,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_hub.session_host import marker
from context_hub.store import HubStore

REQUEST = marker("run_fixture") + "\nOne-time instructions for a synthetic poster"
WRAPPED = f"<USER_REQUEST>\n{REQUEST}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>test</ADDITIONAL_METADATA>"
CURATOR = "<raw_memory_headless_dream>\nSynthetic evidence"
STAMP = datetime.now(UTC) - timedelta(hours=1)


def step(index, content, kind="PLANNER_RESPONSE", source=None):
    return {
        "step_index": index, "type": kind,
        "created_at": (STAMP + timedelta(seconds=index)).isoformat(),
        "source": source or ("USER_EXPLICIT" if kind == "USER_INPUT" else "MODEL"),
        "content": content,
    }


def sample(user=WRAPPED):
    return [
        step(0, "A normal question", "USER_INPUT"),
        step(1, "An ordinary answer"),
        step(2, user, "USER_INPUT"),
        step(3, "Background metadata", "SYSTEM_MESSAGE", "SYSTEM_SDK"),
        step(4, "Intermediate draft"),
        step(5, "<USER_REQUEST>\n</USER_REQUEST>", "USER_INPUT"),
        step(6, "Local result"),
        step(7, "Another real question", "USER_INPUT"),
        step(8, "Ordinary follow-up"),
    ]


def parse(path, records, state=None):
    return parse_antigravity_records(records, conversation_id="fiction", path=path, state=state)


@pytest.mark.parametrize("user", [
    WRAPPED, REQUEST, "  " + REQUEST, "<USER_REQUEST>\n" + REQUEST,
    REQUEST + " quotes <USER_REQUEST>example</USER_REQUEST>",
    CURATOR, f"<USER_REQUEST>{CURATOR}</USER_REQUEST>",
])
def test_internal_delivery_does_not_resurface_across_any_tail_boundary(tmp_path, user):
    records = list(enumerate(sample(user), 1))
    path = tmp_path / "transcript.jsonl"
    for cut in range(len(records) + 1):
        first, state = parse(path, records[:cut])
        second, final = parse(path, records[cut:], state)
        events = first + second
        assert [e.content["text"] for e in events] == [
            "A normal question", "An ordinary answer", "Another real question", "Ordinary follow-up",
        ]
        assert [e.provenance.source_id for e in events] == [
            "fiction:step-0", "fiction:step-1", "fiction:step-7", "fiction:step-8",
        ]
        assert [e.context["turn_index"] for e in events] == list(range(4))
        assert final["handoff_turn"] is False and final["turn_index"] == 4
        assert "Local result" not in json.dumps(final)


def test_example_inside_owner_text_is_not_a_dispatch(tmp_path):
    quote = "What does this example mean? " + REQUEST
    rows = [step(0, quote, "USER_INPUT"), step(1, "A technical explanation")]
    turns, _ = parse(tmp_path / "example", list(enumerate(rows, 1)))
    assert [t.content["text"] for t in turns] == [quote, "A technical explanation"]


def test_internal_notifications_do_not_release_a_pending_response(tmp_path):
    path = tmp_path / "example"
    _, state = parse(path, [(1, step(0, WRAPPED, "USER_INPUT"))])
    data = [step(1, "context refresh", "USER_INPUT", "SYSTEM_SDK"), step(2, "Restricted final")]
    pending, state = parse(path, list(enumerate(data, 2)), state)
    assert not pending and state["handoff_turn"]
    rows, state = parse(path, [(4, step(3, "A new task", "USER_INPUT"))], state)
    assert [r.content["text"] for r in rows] == ["A new task"] and not state["handoff_turn"]


def test_only_ordinary_steps_can_establish_project(tmp_path):
    path = tmp_path / "transcript.jsonl"
    records = [
        step(0, "A proposal", "USER_INPUT"),
        step(1, REQUEST + " /workspace/hidden", "USER_INPUT"),
        {**step(2, None), "tool_calls": [{"name": "view", "args": {"cwd": "/workspace/ignored"}}]},
        step(3, "Reply mentions /workspace/withheld"),
    ]
    first, state = parse(path, list(enumerate(records, 1)))
    assert len(first) == 1 and first[0].project is None
    assert state["project"] is None and state["cwd"] is None and state["handoff_turn"]
    assert "workspace" not in json.dumps(state)
    next_steps = [
        {**step(4, "Resume work", "USER_INPUT"), "source": ""},
        {**step(5, None), "tool_calls": [{"name": "view", "args": {"cwd": "/workspace/ordinary"}}]},
        step(6, "Normal result"),
    ]
    visible, state = parse(path, list(enumerate(next_steps, 5)), state)
    assert [x.content["text"] for x in visible] == ["Resume work", "Normal result"]
    assert not state["handoff_turn"]
    assert [x.project for x in visible] == ["ordinary", "ordinary"]
    assert state["cwd"] == "/workspace/ordinary"


@pytest.mark.parametrize("legacy", [False, True, "malformed"])
def test_restarted_collector_reconstructs_protected_tail_without_duplicate_owner_turns(tmp_path, legacy):
    brain = tmp_path / "brain"
    path = brain / "fiction" / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    paths = AIChatPaths(antigravity_brain=brain, enabled_providers={"antigravity"})
    key = f"antigravity:{path}"

    def append(steps):
        with path.open("a") as output:
            for row in steps:
                output.write(json.dumps(row) + "\n")

    def sync(hub):
        report = run_collector(AIChatCollector(paths), DirectHubSink(hub), HubCheckpointStore(hub))
        assert report.status == "ok"
        return report

    root = tmp_path / "store"
    append(sample()[:3])
    with closing(HubStore(root)) as hub:
        sync(hub)
        cp = HubCheckpointStore(hub)
        data = cp.get("ai_chat", key)
        if legacy:
            # The previous reader did not track a hidden turn at the saved offset.
            state = data["cursor"]["state"]
            if legacy == "malformed":
                state["handoff_turn"] = 0
            else:
                state.pop("handoff_turn", None)
            cp.put("ai_chat", key, **{k: data[k] for k in (
                "inode", "file_size", "mtime_ns", "byte_offset", "cursor",
            )})
        else:
            assert data["cursor"]["state"]["handoff_turn"]
    append(sample()[3:7])
    with closing(HubStore(root)) as hub:
        assert sync(hub).created == 0
        assert len(hub.list_raw()) == 2
        append(sample()[7:])
        assert sync(hub).created == 2
        assert sync(hub).created == 0
        assert {x["content"]["text"] for x in hub.list_raw()} == {
            "A normal question", "An ordinary answer", "Another real question", "Ordinary follow-up",
        }
        done = HubCheckpointStore(hub).get("ai_chat", key)
        assert done["byte_offset"] == path.stat().st_size and done["cursor"]["state"]["handoff_turn"] is False


@pytest.mark.parametrize("prompt", [CURATOR, REQUEST])
def test_json_history_keeps_unrelated_sessions_even_with_pending_turns(prompt):
    def entry(role, text):
        return {"type": role, "content": [{"text": text}], "timestamp": STAMP.isoformat()}

    result = parse_gemini_export([
        {"sessionId": "first", "messages": [
            entry("user", "Normal"), entry("model", "Visible"),
            entry("user", prompt), entry("model", "Internal note"), entry("user", ""),
            entry("gemini", "Internal result"), entry("user", "Continue"), entry("model", "Another answer"),
            entry("user", prompt),
        ]},
        {"sessionId": "second", "messages": [entry("model", "Unrelated")]},
    ])
    assert [r.content["text"] for r in result] == [
        "Normal", "Visible", "Continue", "Another answer", "Unrelated",
    ]
    assert [r.context["turn_index"] for r in result] == [0, 1, 2, 3, 0]
    assert result[2].provenance.source_id == "first:msg-6"


@pytest.mark.parametrize("prompt", [CURATOR, REQUEST])
def test_concurrent_jsonl_sessions_hide_only_the_internal_turn_across_restarts(tmp_path, prompt):
    def entry(session, role, text):
        return {"sessionId": session, "type": role, "timestamp": STAMP.isoformat(),
                "message": {"role": role, "content": text}}

    tool = [{"type": "tool_result", "tool_use_id": "synthetic", "content": "Internal note"}]
    lines = list(enumerate([
        entry("one", "user", "Ordinary request"),
        entry("one", "user", prompt),
        entry("one", "assistant", "Intermediate"),
        entry("two", "user", "Independent"),
        entry("one", "user", tool),
        entry("two", "assistant", "Visible"),
        entry("one", "assistant", "Restricted answer"),
        entry("one", "user", "Continue"),
        entry("one", "assistant", "Ordinary answer"),
    ], 1))
    for end in range(1, len(lines)):
        path = tmp_path / "log"
        a, cursor = parse_claude_code_records(lines[:end], path=path)
        b, _ = parse_claude_code_records(lines[end:], path=path, state=cursor)
        assert [r.content["text"] for r in a + b] == [
            "Ordinary request", "Independent", "Visible", "Continue", "Ordinary answer",
        ]
        assert "Internal note" not in json.dumps(cursor)


def test_ephemeral_curator_in_a_local_export_does_not_leave_an_assistant_orphan(tmp_path):
    sid = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
    path = tmp_path / f"rollout-{sid}.jsonl"
    data = [
        ("session_meta", {"id": sid}),
        ("event_msg", {"type": "task_started", "turn_id": "1"}),
        ("event_msg", {"type": "user_message", "message": CURATOR}),
        ("event_msg", {"type": "agent_message", "message": "Restricted summary"}),
        ("event_msg", {"type": "task_started", "turn_id": "2"}),
        ("event_msg", {"type": "user_message", "message": "Normal follow-up"}),
        ("event_msg", {"type": "agent_message", "message": "Normal answer"}),
    ]
    path.write_text("".join(json.dumps({
        "type": kind, "timestamp": STAMP.isoformat(), "payload": payload,
    }) + "\n" for kind, payload in data))
    turns = parse_codex_file(path)
    assert [e.content["text"] for e in turns] == ["Normal follow-up", "Normal answer"]


@pytest.mark.parametrize("provider", ["claude", "codex"])
@pytest.mark.parametrize("malformed", [False, True])
def test_reader_upgrades_pre_filter_tail_cursors_before_importing_orphan_replies(tmp_path, provider, malformed):
    root = tmp_path / "logs"
    root.mkdir()
    sid = "bbbbbbbb-bbbb-4bbb-abbb-bbbbbbbbbbbb"
    claude = provider == "claude"
    name = f"{sid}.jsonl" if claude else f"rollout-{sid}.jsonl"
    path = root / name
    paths = AIChatPaths(claude_projects=root, codex_sessions=root, enabled_providers={provider})
    key = f"{provider}:{path}"

    def record(role, text):
        if claude:
            return {"sessionId": sid, "type": role, "timestamp": STAMP.isoformat(),
                    "message": {"role": role, "content": text}}
        kind = "user_message" if role == "user" else "agent_message"
        return {"type": "event_msg", "timestamp": STAMP.isoformat(), "payload": {"type": kind, "message": text}}

    def run(store):
        result = run_collector(AIChatCollector(paths), DirectHubSink(store), HubCheckpointStore(store))
        assert result.status == "ok"
        return result

    rows = [] if claude else [{"type": "session_meta", "payload": {"id": sid}}]
    rows.append(record("user", REQUEST))
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    with closing(HubStore(tmp_path / "store")) as hub:
        assert run(hub).created == 0
        checkpoints = HubCheckpointStore(hub)
        data = checkpoints.get("ai_chat", key)
        field = "handoff_sessions" if claude else "handoff_turn"
        state = data["cursor"]["state"]
        if malformed:
            state[field] = 0
        else:
            state.pop(field, None)
        checkpoints.put("ai_chat", key, **{k: data[k] for k in (
            "inode", "file_size", "mtime_ns", "byte_offset", "cursor",
        )})
        with path.open("a") as output:
            output.write(json.dumps(record("assistant", "Never import this result")) + "\n")
        assert run(hub).created == 0
        assert not hub.list_raw()
        assert run(hub).sources_unchanged == 1


@pytest.mark.parametrize("framed", [False, True])
def test_sparse_exports_reopen_only_on_a_clean_user_prompt(tmp_path, framed):
    sid = "cccccccc-cccc-4ccc-accc-cccccccccccc"
    path = tmp_path / f"rollout-{sid}.jsonl"

    def write(kind, **fields):
        with path.open("a") as fp:
            fp.write(json.dumps({"type": kind, "payload": fields, "timestamp": STAMP.isoformat()}) + "\n")

    def turn(role, text):
        kind = "input_text" if role == "user" else "output_text"
        write("response_item", type="message", role=role, content=[{"type": kind, "text": text}])

    write("session_meta", id=sid)
    if framed:
        write("event_msg", type="task_started", turn_id="one")
    turn("user", REQUEST)
    progress = {}
    assert parse_codex_file(path, state_out=progress) == []
    turn("user", "<environment_context>renew</environment_context>")
    if framed:
        turn("user", "A continuation within the same task")
    turn("assistant", "Internal")
    if framed:
        write("event_msg", type="task_started", turn_id="two")
    turn("user", "Next real question")
    turn("assistant", "Real answer")
    incremental = parse_codex_file(path, byte_offset=progress["next_offset"], state=progress)
    for result in (incremental, parse_codex_file(path)):
        assert [r.content["text"] for r in result] == ["Next real question", "Real answer"]
