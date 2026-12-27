"""Only fake local executables and isolated native traces. No real agent login."""

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from context_eval.codex_resume import CodexResume
from context_hub.context_changes import digest
from context_hub.session_host import Anchor, GuardedProgress, Unavailable, marker

SID = "11111111-2222-4333-8444-555555555555"
ALT = "aaaa1111-2222-4333-8444-555555555555"
DISPATCH = "d1"
PROMPT = marker(DISPATCH) + "\nPlease rewrite a synthetic title."


def _script(path: Path, source: str):
    path.write_text("#!/usr/bin/env python3\nimport os,json,sys,time\n" + source, encoding="utf-8")
    path.chmod(0o700)


def _rollout(directory, anchor, **overrides):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"rollout-sample-{anchor.session}.jsonl"
    data = [
        (
            "session_meta",
            {
                "id": anchor.session,
                "source": "cli",
                "cwd": anchor.workspace,
                "thread_source": "user",
                **overrides,
            },
        ),
        ("event_msg", {"type": "task_started", "turn_id": "t1"}),
        (
            "event_msg",
            {
                "type": "item_completed",
                "turn_id": "t1",
                "thread_id": anchor.session,
                "item": {"type": "UserMessage", "content": [{"type": "text", "text": PROMPT}]},
            },
        ),
        (
            "event_msg",
            {"type": "task_complete", "turn_id": "t1", "last_agent_message": "What is blue?"},
        ),
    ]
    path.write_text(
        "".join(json.dumps({"type": kind, "payload": body}) + "\n" for kind, body in data)
    )
    return path


@pytest.fixture
def sample(tmp_path):
    home = tmp_path / "home"
    workspace = tmp_path / "paper"
    workspace.mkdir()
    cmd = tmp_path / "fixture-local-host"
    _script(cmd, "raise RuntimeError")
    host = CodexResume(home=home, executable=str(cmd), device="sample", timeout=3)
    a = Anchor(
        "codex", "chat-history/codex", SID, str(workspace.resolve()), "sample", "paper", "user"
    )
    path = _rollout(home / "sessions" / "2025" / "01" / "01", a)
    return host, a, path, cmd


def _events(sid=SID):
    return [
        {"type": "thread.started", "thread_id": sid},
        {"type": "turn.started"},
        {"type": "item.started", "item": {"type": "agent_message"}},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "final_answer", "text": "What is blue?"},
        },
        {"type": "turn.completed"},
    ]


def _fake(cmd, events, extra=""):
    _script(cmd, extra + f"\nfor item in {events!r}:\n    print(json.dumps(item),flush=True)\n")


def test_named_thread_exact_match_checks_envelope_and_reconciles(sample, monkeypatch):
    host, a, path, cmd = sample
    _rollout(path.parent, replace(a, session=ALT))
    monkeypatch.setenv("CODEX_THREAD_ID", "other")
    monkeypatch.setenv("NO_PROXY", "example.invalid")
    monkeypatch.setenv("CODEX_API_KEY", "placeholder")
    _fake(
        cmd,
        _events(),
        f"""
assert sys.argv[-3:]==["resume",{SID!r},"-"]
assert "--last" not in sys.argv and "--ignore-user-config" in sys.argv
assert "read-only" in sys.argv and "shell_tool" in sys.argv and "hooks" in sys.argv
assert "code_mode_host" in sys.argv and "plugins" in sys.argv
for feature in ("view_image", "image_generation", "goals", "sleep_tool"):
    assert sys.argv[sys.argv.index(feature) - 1] == "--disable"
assert "project_doc_max_bytes=0" in sys.argv and "unified_exec" in sys.argv
assert {PROMPT!r} not in sys.argv
assert "CODEX_THREAD_ID" not in os.environ and "CODEX_API_KEY" not in os.environ
assert os.environ["NO_PROXY"]=="example.invalid"
assert sys.stdin.read()=={PROMPT!r}
assert os.getcwd()=={a.workspace!r}
""",
    )
    target = host.prepare(a)
    trace = []
    receipt = host.deliver(
        target, DISPATCH, PROMPT, lambda step, sid: trace.append((step, sid)) or True
    )
    assert (
        receipt.thread == SID
        and receipt.status == "returned"
        and receipt.artifact == "What is blue?"
    )
    assert trace == [("accepted", SID), ("running", SID)]
    assert receipt == host.reconcile(a, DISPATCH, digest(PROMPT))
    assert host.reconcile(a, DISPATCH, digest("other")).status == "unknown"
    assert host.reconcile(a, "another", digest(PROMPT)).status == "unknown"
    _fake(
        cmd,
        _events(ALT),
        """assert "resume" not in sys.argv and sys.argv[-1]=="-"\nsys.stdin.read()""",
    )
    _rollout(path.parent, replace(a, session=ALT), source="exec")
    new = host.deliver(host.prepare(a, fresh=True), DISPATCH, PROMPT, lambda *_: True)
    assert new.thread == ALT and new.accepted and new.status == "returned"


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"child": True}, "not_main_thread"),
        ({"session": "ev_display_fallback"}, "missing_native_id"),
        ({"session": ALT}, "thread_missing"),
        ({"connector": "other"}, "wrong_host"),
        ({"device": "different"}, "other_device"),
        ({"workspace": "/"}, "wrong_workspace"),
        ({"workspace": ""}, "wrong_workspace"),
        ({"origin": "automation"}, "not_main_thread"),
        ({"project": ""}, "wrong_workspace"),
    ],
)
def test_reject_before_start(sample, fields, reason):
    host, a, _, _ = sample
    with pytest.raises(Unavailable, match=reason):
        host.prepare(replace(a, **fields))


def test_native_mismatch_child_ambiguity_busy_and_time_of_use(sample):
    host, a, path, cmd = sample
    other = _rollout(path.parent.parent / "02", a)
    with pytest.raises(Unavailable, match="ambiguous_thread"):
        host.prepare(a)
    other.unlink()
    _rollout(path.parent, a, id=ALT)
    with pytest.raises(Unavailable, match="identity_mismatch"):
        host.prepare(a)
    _rollout(path.parent, a, parent_thread_id=ALT)
    with pytest.raises(Unavailable, match="not_main_thread"):
        host.prepare(a)
    _rollout(path.parent, a, source="exec", thread_source=None)
    with pytest.raises(Unavailable, match="not_main_thread"):
        host.prepare(a)
    _rollout(path.parent, a)
    target = host.prepare(a)
    with path.open("a") as fp:
        fp.write(
            json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t2"}})
            + "\n"
        )
    with pytest.raises(Unavailable, match="thread_busy"):
        host.prepare(a)
    result = host.deliver(target, DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "blocked" and result.reason == "thread_busy"
    assert host.prepare(a, fresh=True).thread == ""
    path.write_text("truncated")
    with pytest.raises(Unavailable, match="thread_changing"):
        host.prepare(a)
    path.unlink()
    os.symlink(cmd, path)
    with pytest.raises(Unavailable, match="thread_missing"):
        host.prepare(a)


@pytest.mark.parametrize(
    ("events", "expected", "accepted"),
    [
        ([], "unknown", False),
        (_events()[:1], "unknown", False),
        (_events()[:-1], "unknown", True),
        (_events(ALT), "unknown", False),
        (_events()[1:], "unknown", False),
        (_events()[:2] + _events()[-1:], "blocked", True),
        (_events()[:2] + [{"type": "turn.failed"}], "blocked", True),
        (_events() + _events(), "unknown", True),
    ],
)
def test_receipts_are_not_exit_codes(sample, events, expected, accepted):
    host, a, _, cmd = sample
    _fake(cmd, events, "sys.stdin.read()")
    receipt = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert receipt.status == expected and receipt.accepted == accepted and receipt.artifact == ""


def test_timeout_and_revoked_delivery_are_unknown_without_retry(sample):
    host, a, _, cmd = sample
    _fake(cmd, [], "sys.stdin.read()\ntime.sleep(5)")
    host.timeout = 0.15
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "unknown" and result.reason == "timeout"
    _fake(cmd, _events(), "sys.stdin.read()")
    host.timeout = 3
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: False)
    assert result.status == "unknown" and not result.artifact


def test_disabled_text_host_diagnostic_and_other_errors(sample):
    host, a, _, cmd = sample
    events = _events()
    item = {
        "type": "error",
        "message": (
            "Code Mode is unavailable because code-mode host is disabled. "
            "Code mode will fail closed; enable the host."
        ),
    }
    events.insert(1, {"type": "item.completed", "item": item})
    _fake(cmd, events)
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "returned"
    item["message"] = "login failed"
    _fake(cmd, events)
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "unknown" and not result.accepted


def test_startup_metadata_warning_is_not_acceptance_or_a_generic_error_bypass(sample):
    host, a, _, cmd = sample
    events = _events()
    item = {
        "type": "error",
        "severity": "warning",
        "message": (
            "Model metadata for `fictional-model` not found. "
            "Defaulting to fallback metadata; this can degrade performance and cause issues."
        ),
    }
    events.insert(1, {"type": "item.completed", "item": item})
    _fake(cmd, events[:2])
    incomplete = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert incomplete.status == "unknown" and not incomplete.accepted
    _fake(cmd, events)
    assert host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True).status == "returned"
    for patch in ({"severity": "error"}, {"message": item["message"] + " Additional failure"}):
        events[1]["item"] = {**item, **patch}
        _fake(cmd, events)
        invalid = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
        assert invalid.status == "unknown" and not invalid.accepted


def test_different_thread_in_native_terminal_event_never_resumes_or_reconciles(sample):
    host, a, path, _ = sample
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["payload"]["thread_id"] = ALT
    path.write_text("".join(json.dumps(line) + "\n" for line in rows))
    with pytest.raises(Unavailable, match="identity_mismatch"):
        host.prepare(a)
    with pytest.raises(Unavailable, match="identity_mismatch"):
        host.reconcile(a, DISPATCH, digest(PROMPT))


def test_final_permission_check_precedes_stdin(sample):
    host, a, path, cmd = sample
    capture = path.parent / "unexpected"
    _script(cmd, f"if sys.stdin.read(): open({str(capture)!r}, 'w').close()")

    def before_start(first):
        if first:
            raise Unavailable("agent_paused")

    progress = GuardedProgress(lambda *_: True, before_start)
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, progress)
    assert result.status == "blocked" and result.reason == "agent_paused"
    assert not result.accepted and not capture.exists()


@pytest.mark.parametrize("close_pipe", [True, False])
def test_silent_cli_is_stopped_on_revocation_without_claiming_that_delivery_was_undone(
    sample, close_pipe, monkeypatch
):
    host, a, path, cmd = sample
    monkeypatch.setattr("context_eval.codex_resume._REVOCATION_INTERVAL", 0.03)
    sent = path.parent / "sent"
    _script(cmd, f"""
assert sys.stdin.read() == {PROMPT!r}
for item in {_events()[:2]!r}:
    print(json.dumps(item), flush=True)
if {close_pipe!r}:
    os.close(1)
with open({str(sent)!r}, "w") as f:
    f.write(str(os.getpid()))
time.sleep(20)
""")
    started = []

    def while_running(first):
        if not first and started and sent.exists():
            raise Unavailable("dispatch_revoked")

    progress = GuardedProgress(lambda *args: started.append(args) or True, while_running)
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, progress)
    assert started == [("accepted", SID)]
    assert result.status == "unknown" and result.reason == "dispatch_revoked"
    assert result.accepted and not result.artifact
    with pytest.raises(ProcessLookupError):
        os.kill(int(sent.read_text()), 0)


def test_pause_on_fast_completion_defers_native_read_until_reconciliation(sample, monkeypatch):
    host, a, _, cmd = sample
    _fake(cmd, _events(), "sys.stdin.read()")
    steps = []

    def check(first):
        if not first and steps and steps[-1] == "running":
            raise Unavailable("agent_paused")

    def forbidden(*_):
        pytest.fail("Must not read the host again while paused")

    with monkeypatch.context() as m:
        m.setattr(host, "reconcile", forbidden)
        guard = GuardedProgress(lambda state, _: steps.append(state) or True, check)
        result = host.deliver(host.prepare(a), DISPATCH, PROMPT, guard)
    assert result.accepted and result.status == "unknown" and result.reason == "agent_paused"
    assert host.reconcile(a, DISPATCH, digest(PROMPT)).artifact == "What is blue?"


def test_tool_activity_or_divergent_native_artifact_never_offered_for_approval(sample):
    host, a, path, cmd = sample
    events = _events()
    events.insert(2, {"type": "item.started", "item": {"type": "command_execution"}})
    _fake(cmd, events)
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "unknown" and result.reason == "unexpected_tool"
    _fake(cmd, _events())
    raw = path.read_text()
    path.write_text(raw.replace("What is blue?", "What is red?"))
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "unknown" and result.reason == "unverified_receipt"
    lines = raw.splitlines()
    lines.insert(-1, json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call"}}))
    path.write_text("\n".join(lines) + "\n")
    result = host.deliver(host.prepare(a), DISPATCH, PROMPT, lambda *_: True)
    assert result.status == "blocked" and result.reason == "unexpected_tool"
    assert not result.artifact
    assert host.reconcile(a, DISPATCH, digest(PROMPT)) == result


def test_reasoning_effort_update_is_metadata_but_other_operations_are_still_blocked(sample):
    host, anchor, path, _ = sample
    initial = path.read_text().splitlines()
    for metadata, allowed in [
        ({"reasoning": {"effort": "medium"}}, True),
        ({"reasoning": {"effort": "medium"}, "command": "extra"}, False),
        ({"reasoning": {"effort": "medium", "input": "extra"}}, False),
        ({"reasoning": {"effort": "unsupported"}}, False),
    ]:
        lines = initial.copy()
        lines.insert(-1, json.dumps({"type": "response_item", "payload": {
            "type": "configuration_update", **metadata,
        }}))
        path.write_text("\n".join(lines) + "\n")
        receipt = host.reconcile(anchor, DISPATCH, digest(PROMPT))
        assert receipt.status == ("returned" if allowed else "blocked")
        assert bool(receipt.artifact) == allowed


def test_handoff_prompt_and_response_are_not_reimported_on_tail_boundary(sample):
    from context_collectors.ai_chat.parsers import parse_codex_file

    _, a, path, _ = sample
    progress = {}
    assert not parse_codex_file(path, state_out=progress)
    assert progress["handoff_turn"]

    def append(**fields):
        with path.open("a") as fp:
            fp.write(
                json.dumps(
                    {"type": "event_msg", "timestamp": "2025-01-01T00:00:01Z", "payload": fields}
                )
                + "\n"
            )

    def text(role, body, idx):
        append(
            type="item_completed",
            thread_id=a.session,
            item={"type": role, "id": idx, "content": [{"type": "text", "text": body}]},
        )

    text("AgentMessage", "Private derivative", "m1")
    append(type="task_started", turn_id="t2")
    text("UserMessage", "A later user turn", "m2")
    text("AgentMessage", "A later answer", "m3")
    tail = parse_codex_file(path, byte_offset=progress["next_offset"], state=progress)
    for events in (tail, parse_codex_file(path)):
        assert [r.content["text"] for r in events] == ["A later user turn", "A later answer"]
