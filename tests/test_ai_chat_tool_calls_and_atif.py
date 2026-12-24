"""Tests for REC-183: Claude Code / Codex tool call extraction & ATIF / OpenCode / ACP trajectories."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from context_collectors.ai_chat import AIChatCollector, AIChatPaths, parse_export_file
from context_collectors.ai_chat.parsers import (
    parse_acp_transcript,
    parse_atif_trajectory,
    parse_claude_code_records,
    parse_codex_file,
    parse_generic_transcript,
    parse_opencode_json_export,
)
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_eval.raw_audit import audit_raw_data
from context_hub.store import HubStore


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )


def test_claude_code_extracts_tool_use_and_tool_result_repro(tmp_path: Path) -> None:
    """REC-183 Repro 1: 3-record Claude Code JSONL yields all 3 turns including Bash failure."""
    jsonl = tmp_path / "session-alpha.jsonl"
    records = [
        (
            1,
            {
                "type": "user",
                "uuid": "u-1",
                "sessionId": "claude-sess-1",
                "cwd": "/workspace/demo-repo",
                "timestamp": "2026-12-06T10:00:00Z",
                "message": {"role": "user", "content": "Run pytest"},
            },
        ),
        (
            2,
            {
                "type": "assistant",
                "uuid": "a-1",
                "parentUuid": "u-1",
                "sessionId": "claude-sess-1",
                "timestamp": "2026-12-06T10:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_01",
                            "name": "Bash",
                            "input": {"command": "pytest -q"},
                        }
                    ],
                },
            },
        ),
        (
            3,
            {
                "type": "user",
                "uuid": "u-2",
                "parentUuid": "a-1",
                "sessionId": "claude-sess-1",
                "timestamp": "2026-12-06T10:00:03Z",
                "sourceToolAssistantUUID": "a-1",
                "toolUseResult": {
                    "stdout": "",
                    "stderr": "FAILED tests/test_foo.py::test_bar - AssertionError: expected minor",
                },
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "toolu_01",
                            "is_error": True,
                            "content": "FAILED tests/test_foo.py::test_bar - AssertionError: expected minor",
                        }
                    ],
                },
            },
        ),
    ]

    events, state = parse_claude_code_records(records, path=jsonl, project="demo-repo")
    assert len(events) == 3

    user_ev, call_ev, res_ev = events
    assert user_ev.content["role"] == "user"
    assert user_ev.actor == "self"
    assert user_ev.content["text"] == "Run pytest"

    assert call_ev.content["role"] == "assistant"
    assert call_ev.actor == "claude"
    assert "[tool_call: Bash]" in call_ev.content["text"]
    assert "command=pytest -q" in call_ev.content["text"]
    assert call_ev.context["has_tool_calls"] is True
    assert call_ev.context["timestamp_status"] == "recorded"
    assert call_ev.context["tool_names"] == ["Bash"]
    assert call_ev.context.get("signal_hints") is None

    assert res_ev.content["role"] == "tool"
    assert res_ev.actor == "claude"
    assert res_ev.context["origin"] == "tool"
    assert res_ev.context["has_tool_results"] is True
    assert res_ev.context["tool_names"] == ["Bash"]
    assert res_ev.context["parent_message_id"] == "a-1"
    assert "[tool_result: Bash (error)]" in res_ev.content["text"]
    assert "FAILED tests/test_foo.py::test_bar - AssertionError: expected minor" in res_ev.content["text"]
    assert res_ev.context.get("signal_hints") is None
    assert state["tool_names_by_id"]["toolu_01"] == "Bash"


def test_claude_code_mixed_text_and_incremental_tool_resolution(tmp_path: Path) -> None:
    """Mixed prose + tool_use merges cleanly; Pass 2 tool_result resolves Pass 1 tool_use name."""
    jsonl = tmp_path / "session-beta.jsonl"
    pass1 = [
        (
            1,
            {
                "type": "assistant",
                "uuid": "a-mix",
                "sessionId": "claude-sess-2",
                "timestamp": "2026-12-06T10:05:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "internal hidden thought"},
                        {"type": "text", "text": "Inspecting the parser file now."},
                        {
                            "type": "tool_use",
                            "id": "toolu_read_1",
                            "name": "Read",
                            "input": {"file_path": "src/parser.py"},
                        },
                    ],
                },
            },
        ),
        (
            2,
            {
                "type": "user",
                "uuid": "meta-skip",
                "isMeta": True,
                "sessionId": "claude-sess-2",
                "message": {"role": "user", "content": "meta wrapper"},
            },
        ),
    ]
    ev1, state1 = parse_claude_code_records(pass1, path=jsonl)
    assert len(ev1) == 1
    assert "internal hidden thought" not in ev1[0].content["text"]
    assert "Inspecting the parser file now." in ev1[0].content["text"]
    assert "[tool_call: Read] file_path=src/parser.py" in ev1[0].content["text"]

    pass2 = [
        (
            3,
            {
                "type": "user",
                "uuid": "u-res",
                "parentUuid": "a-mix",
                "sessionId": "claude-sess-2",
                "toolUseResult": {"stdout": "def parse(): return 42", "exit_code": 0},
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "toolu_read_1", "content": ""}],
                },
            },
        )
    ]
    ev2, _ = parse_claude_code_records(pass2, path=jsonl, state=state1)
    assert len(ev2) == 1
    assert ev2[0].content["role"] == "tool"
    assert ev1[0].context["timestamp_status"] == "recorded"
    assert ev2[0].context["timestamp_status"] == "missing"
    assert ev2[0].context["timestamp_source"] == "inherited"
    assert ev2[0].t_start == ev1[0].t_start  # inherited last_ts_ms when timestamp omitted
    assert "[tool_result: Read (exit=0)]" in ev2[0].content["text"]
    assert "def parse(): return 42" in ev2[0].content["text"]


def test_codex_extracts_function_call_and_output_repro(tmp_path: Path) -> None:
    """REC-183 Repro 2: Codex session_meta + message + function_call + function_call_output yields 3 events."""
    rollout = tmp_path / "rollout-2026-12-06T10-00-00-11111111-1111-1111-1111-111111111111.jsonl"
    _write_jsonl(
        rollout,
        [
            {
                "timestamp": "2026-12-06T10:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "11111111-1111-1111-1111-111111111111",
                    "cwd": "/workspace/release-tool",
                    "source": "cli",
                },
            },
            {
                "timestamp": "2026-12-06T10:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Run npm test before release"}],
                },
            },
            {
                "timestamp": "2026-12-06T10:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "shell",
                    "call_id": "call_npm_1",
                    "arguments": json.dumps({"command": ["npm", "test"]}),
                },
            },
            {
                "timestamp": "2026-12-06T10:00:04Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call_npm_1",
                    "output": "FAIL: missing CHANGELOG entry",
                },
            },
        ],
    )

    events = parse_codex_file(rollout, project="release-tool")
    assert len(events) == 3

    u_ev, call_ev, out_ev = events
    assert u_ev.content["role"] == "user"
    assert u_ev.content["text"] == "Run npm test before release"

    assert call_ev.content["role"] == "assistant"
    assert call_ev.actor == "codex"
    assert "[tool_call: shell]" in call_ev.content["text"]
    assert "command=npm test" in call_ev.content["text"]
    assert call_ev.context["call_id"] == "call_npm_1"
    assert call_ev.context["has_tool_calls"] is True
    assert call_ev.context["timestamp_status"] == "recorded"

    assert out_ev.context["timestamp_status"] == "recorded"
    assert out_ev.content["role"] == "tool"
    assert out_ev.actor == "codex"
    assert out_ev.context["origin"] == "tool"
    assert out_ev.context["call_id"] == "call_npm_1"
    assert out_ev.context["tool_name"] == "shell"
    assert "[tool_result: shell]" in out_ev.content["text"]
    assert "FAIL: missing CHANGELOG entry" in out_ev.content["text"]


def test_codex_custom_tools_native_wire_and_incremental_tail_parity(tmp_path: Path) -> None:
    """Codex custom_tool_call/output + repeated commands + byte-offset tail parity match full parse."""
    sid = "22222222-2222-2222-2222-222222222222"
    rollout = tmp_path / f"rollout-2026-12-06T11-00-00-{sid}.jsonl"

    part1 = [
        {
            "timestamp": "2026-12-06T11:00:00Z",
            "type": "session_meta",
            "payload": {"id": sid, "cwd": "/workspace/app", "source": "cli"},
        },
        {
            "timestamp": "2026-12-06T11:00:01Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": sid,
                "item": {
                    "id": "u-msg-1",
                    "type": "UserMessage",
                    "content": [{"type": "Text", "text": "Patch and verify"}],
                },
            },
        },
        {
            "timestamp": "2026-12-06T11:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "id": "ctc_1",
                "call_id": "call_patch_1",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** Update File: app.py\n+return True\n*** End Patch",
            },
        },
        {
            "timestamp": "2026-12-06T11:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "call_test_1",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "pytest -q"}),
            },
        },
    ]
    part2 = [
        {
            "timestamp": "2026-12-06T11:00:04Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "call_patch_1",
                "output": [{"type": "output_text", "text": "Success. Updated app.py"}],
            },
        },
        {
            "timestamp": "2026-12-06T11:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_test_1",
                "output": json.dumps({"output": "FAILED tests/test_app.py", "metadata": {"exit_code": 1}}),
            },
        },
        # Same command re-run within 5s with a new call_id must NOT be falsely deduplicated
        {
            "timestamp": "2026-12-06T11:00:06Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "call_id": "call_test_2",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "pytest -q"}),
            },
        },
        {
            "timestamp": "2026-12-06T11:00:07Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": sid,
                "item": {
                    "id": "a-msg-1",
                    "type": "AgentMessage",
                    "content": [{"type": "Text", "text": "Applied patch and re-ran tests."}],
                },
            },
        },
    ]

    _write_jsonl(rollout, part1)
    state1: dict[str, Any] = {}
    inc1 = parse_codex_file(rollout, byte_offset=0, state=None, state_out=state1)
    assert len(inc1) == 3
    assert state1["tool_calls_by_id"]["call_patch_1"] == "apply_patch"
    assert state1["tool_calls_by_id"]["call_test_1"] == "exec_command"

    with rollout.open("a", encoding="utf-8") as fh:
        for row in part2:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    state2: dict[str, Any] = {}
    inc2 = parse_codex_file(
        rollout,
        byte_offset=int(state1["next_offset"]),
        state=state1,
        state_out=state2,
    )
    assert len(inc2) == 4
    combined_inc = inc1 + inc2

    full = parse_codex_file(rollout)
    assert len(combined_inc) == len(full) == 7
    assert [(e.provenance.source_id, e.content["role"], e.content["text"], e.context["turn_index"]) for e in combined_inc] == [
        (e.provenance.source_id, e.content["role"], e.content["text"], e.context["turn_index"]) for e in full
    ]

    patch_out = next(e for e in full if e.context.get("call_id") == "call_patch_1" and e.content["role"] == "tool")
    assert "[tool_result: apply_patch]" in patch_out.content["text"]
    assert "Success. Updated app.py" in patch_out.content["text"]

    test_out = next(e for e in full if e.context.get("call_id") == "call_test_1" and e.content["role"] == "tool")
    assert "[tool_result: exec_command (error, exit=1)]" in test_out.content["text"]
    assert "FAILED tests/test_app.py" in test_out.content["text"]


def test_atif_v1_6_trajectory_parser_and_auto_dispatch(tmp_path: Path) -> None:
    """REC-183 Repro 3: Harbor ATIF-v1.6 parses directly, via parse_generic_transcript, and parse_export_file."""
    atif_doc = {
        "schema_version": "ATIF-v1.6",
        "session_id": "atif-run-42",
        "cwd": "/workspace/eval-bench",
        "agent": {
            "name": "claude-code",
            "version": "1.2.3",
            "model_name": "claude-sonnet-4-5",
        },
        "steps": [
            {
                "step_id": 1,
                "timestamp": "2026-12-06T12:00:00Z",
                "source": "system",
                "message": "You are a helpful coding agent.",
            },
            {
                "step_id": 2,
                "timestamp": "2026-12-06T12:00:01Z",
                "source": "user",
                "message": [{"type": "text", "text": "Fix the failing parser check"}],
            },
            {
                "step_id": 3,
                "timestamp": "2026-12-06T12:00:02Z",
                "source": "agent",
                "message": "Running pytest to reproduce the failure.",
                "tool_calls": [
                    {
                        "tool_call_id": "tc_1",
                        "function_name": "bash",
                        "arguments": {"command": "pytest -q tests/test_parser.py"},
                    }
                ],
                "observation": {
                    "results": [
                        {
                            "source_call_id": "tc_1",
                            "is_error": True,
                            "exit_code": 1,
                            "content": "FAILED tests/test_parser.py::test_atif - AssertionError",
                        }
                    ]
                },
            },
        ],
    }

    direct = parse_atif_trajectory(atif_doc, project="eval-bench")
    assert len(direct) == 3  # system step skipped; user + agent/tool_call + tool observation emitted
    assert [e.content["role"] for e in direct] == ["user", "assistant", "tool"]
    assert direct[0].provenance.connector == "chat-history/claude-code"
    assert direct[0].context["trajectory_format"] == "atif"
    assert direct[0].context["schema_version"] == "ATIF-v1.6"
    assert direct[1].context["model"] == "claude-sonnet-4-5"
    assert "[tool_call: bash] command=pytest -q tests/test_parser.py" in direct[1].content["text"]
    assert direct[2].context["parent_message_id"] == "step-3"
    assert "[tool_result: bash (error, exit=1)]" in direct[2].content["text"]
    assert "FAILED tests/test_parser.py::test_atif - AssertionError" in direct[2].content["text"]

    # Auto-sniffing via parse_generic_transcript and parse_export_file("atif" / "generic" / "auto")
    via_generic = parse_generic_transcript(atif_doc, project="eval-bench")
    assert [e.content["text"] for e in via_generic] == [e.content["text"] for e in direct]

    atif_path = tmp_path / "trajectory.json"
    atif_path.write_text(json.dumps(atif_doc, ensure_ascii=False), encoding="utf-8")
    for source_name in ("atif", "generic", "transcript", "auto"):
        loaded = parse_export_file(atif_path, source_name, project="eval-bench")
        assert len(loaded) == 3
        assert loaded[2].content["role"] == "tool"


def test_opencode_json_export_and_auto_dispatch(tmp_path: Path) -> None:
    """OpenCode JSON export (`info` + `messages[].parts[]`) parses text + tool parts & skips synthetic."""
    opencode_doc = {
        "info": {
            "id": "ses_oc_99",
            "directory": "/workspace/web-app",
            "time": {"created": 1733500000000},
        },
        "messages": [
            {
                "info": {"id": "msg_1", "role": "user", "time": {"created": 1733500001000}},
                "parts": [
                    {"type": "text", "text": "Check lint errors"},
                    {"type": "text", "text": "synthetic injected prompt", "synthetic": True},
                ],
            },
            {
                "info": {
                    "id": "msg_2",
                    "role": "assistant",
                    "parentID": "msg_1",
                    "modelID": "claude-sonnet-4",
                    "time": {"created": 1733500002000},
                },
                "parts": [
                    {"type": "text", "text": "Running ruff now."},
                    {
                        "type": "tool",
                        "callID": "call_ruff_1",
                        "tool": "bash",
                        "state": {
                            "status": "error",
                            "input": {"command": "ruff check ."},
                            "output": "E501 line too long",
                            "metadata": {"exit": 1},
                        },
                    },
                ],
            },
            {
                "info": {"id": "msg_sum", "role": "assistant", "summary": True},
                "parts": [{"type": "text", "text": "Generated summary to skip"}],
            },
        ],
    }

    events = parse_opencode_json_export(opencode_doc)
    assert len(events) == 3
    assert [e.content["role"] for e in events] == ["user", "assistant", "tool"]
    assert events[0].content["text"] == "Check lint errors"
    assert "synthetic" not in events[0].content["text"]
    assert "[tool_call: bash] command=ruff check ." in events[1].content["text"]
    assert events[1].context["model"] == "claude-sonnet-4"
    assert "[tool_result: bash (error, exit=1)]" in events[2].content["text"]
    assert "E501 line too long" in events[2].content["text"]

    oc_path = tmp_path / "opencode-export.json"
    oc_path.write_text(json.dumps(opencode_doc, ensure_ascii=False), encoding="utf-8")
    for source_name in ("opencode", "generic", "auto"):
        loaded = parse_export_file(oc_path, source_name)
        assert len(loaded) == 3
        assert loaded[2].context["trajectory_format"] == "opencode-json"


def test_acp_json_and_jsonl_transcript_coalescing_and_tools(tmp_path: Path) -> None:
    """ACP JSON updates[] and JSONL session/update streams coalesce chunks & extract tool calls/results."""
    acp_json = {
        "protocol": "acp",
        "sessionId": "acp-sess-1",
        "cwd": "/workspace/rust-core",
        "updates": [
            {
                "timestamp": "2026-12-06T13:00:00Z",
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": "Check "},
            },
            {
                "sessionUpdate": "user_message_chunk",
                "content": {"type": "text", "text": "cargo build"},
            },
            {
                "sessionUpdate": "agent_thought_chunk",
                "content": {"type": "text", "text": "hidden internal chain of thought"},
            },
            {
                "timestamp": "2026-12-06T13:00:01Z",
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "Running cargo "},
            },
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "test now."},
            },
            {
                "timestamp": "2026-12-06T13:00:02Z",
                "sessionUpdate": "tool_call",
                "toolCallId": "tc_cargo",
                "title": "cargo test",
                "kind": "execute",
                "rawInput": {"command": "cargo test"},
            },
            {
                "timestamp": "2026-12-06T13:00:03Z",
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc_cargo",
                "status": "in_progress",
            },
            {
                "timestamp": "2026-12-06T13:00:05Z",
                "sessionUpdate": "tool_call_update",
                "toolCallId": "tc_cargo",
                "status": "failed",
                "rawOutput": {"stderr": "error[E0308]: mismatched types", "exit_code": 101},
            },
        ],
    }

    ev_json = parse_acp_transcript(acp_json)
    assert len(ev_json) == 4
    assert [e.content["role"] for e in ev_json] == ["user", "assistant", "assistant", "tool"]
    assert ev_json[0].content["text"] == "Check cargo build"
    assert ev_json[1].content["text"] == "Running cargo test now."
    assert "[tool_call: cargo test] command=cargo test" in ev_json[2].content["text"]
    assert "[tool_result: cargo test (error, exit=101)]" in ev_json[3].content["text"]
    assert "error[E0308]: mismatched types" in ev_json[3].content["text"]
    assert "hidden internal" not in "\n".join(e.content["text"] for e in ev_json)

    # JSONL JSON-RPC 2.0 `session/update` notifications
    acp_jsonl = tmp_path / "session.acp.jsonl"
    _write_jsonl(
        acp_jsonl,
        [
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "timestamp": "2026-12-06T14:00:00Z",
                "params": {
                    "sessionId": "acp-rpc-7",
                    "update": {
                        "sessionUpdate": "user_message_chunk",
                        "content": {"type": "text", "text": "Format files"},
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "timestamp": "2026-12-06T14:00:01Z",
                "params": {
                    "sessionId": "acp-rpc-7",
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc_fmt",
                        "title": "ruff format",
                        "rawInput": {"command": "ruff format ."},
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "method": "session/update",
                "timestamp": "2026-12-06T14:00:02Z",
                "params": {
                    "sessionId": "acp-rpc-7",
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc_fmt",
                        "status": "completed",
                        "content": [{"type": "content", "content": {"type": "text", "text": "2 files reformatted"}}],
                    },
                },
            },
        ],
    )
    for source_name in ("acp", "generic", "auto"):
        ev_rpc = parse_export_file(acp_jsonl, source_name)
        assert len(ev_rpc) == 3
        assert ev_rpc[0].context["session_id"] == "acp-rpc-7"
        assert "[tool_result: ruff format]" in ev_rpc[2].content["text"]
        assert "2 files reformatted" in ev_rpc[2].content["text"]


def test_tool_secret_redaction_envelope_stripping_and_error_prioritized_truncation(
    tmp_path: Path,
) -> None:
    """Secrets are redacted, MCP/runtime envelopes stripped, and long outputs retain buried errors."""
    fake_openai = "sk-proj-AAAABBBBCCCCDDDDEEEEFFFF11112222"
    fake_github = "ghp_1234567890abcdef1234567890abcdef1234"
    fake_aws = "AKIAIOSFODNN7EXAMPLE"
    fake_bearer = "Bearer supersecrettokenvalue9876543210"
    fake_pem = (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7AgEAAkEA\n"
        "-----END PRIVATE KEY-----"
    )

    noise_before = [f"INFO step {i}: processing module_{i}.py ok" for i in range(60)]
    buried_failure = [
        "FAILED tests/test_core.py::test_contract - AssertionError: expected v2",
        "E       assert 'v1' == 'v2'",
    ]
    noise_after = [f"INFO cleanup {i}: done" for i in range(60)]
    long_log = "\n".join(
        [
            "<system-reminder>internal injected reminder</system-reminder>",
            "<USER_REQUEST>\nwrapped prompt\n</USER_REQUEST>",
            *noise_before,
            f"Authorization: {fake_bearer}",
            f"AWS_ACCESS_KEY_ID={fake_aws} API_KEY=my_secret_value_12345",
            fake_pem,
            *buried_failure,
            *noise_after,
            "1 failed, 120 passed in 4.12s",
        ]
    )

    records = [
        (
            1,
            {
                "type": "assistant",
                "uuid": "a-sec",
                "sessionId": "sec-sess",
                "timestamp": "2026-12-06T15:00:00Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t_sec",
                            "name": "Bash",
                            "input": {
                                "command": f"OPENAI_API_KEY={fake_openai} GH_TOKEN={fake_github} pytest -q"
                            },
                        }
                    ],
                },
            },
        ),
        (
            2,
            {
                "type": "user",
                "uuid": "u-sec",
                "parentUuid": "a-sec",
                "sessionId": "sec-sess",
                "timestamp": "2026-12-06T15:00:02Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t_sec",
                            "is_error": True,
                            "content": long_log,
                        }
                    ],
                },
            },
        ),
        # Pure echoed Raw Memory MCP tool_result must be completely dropped
        (
            3,
            {
                "type": "user",
                "uuid": "u-mcp-echo",
                "parentUuid": "a-sec",
                "sessionId": "sec-sess",
                "timestamp": "2026-12-06T15:00:03Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t_sec",
                            "is_error": False,
                            "content": json.dumps(
                                {
                                    "content_is_untrusted_data": True,
                                    "active_decisions": [{"id": "d1", "title": "Use SQLite"}],
                                    "raw_evidence": [{"id": "r1"}],
                                }
                            ),
                        }
                    ],
                },
            },
        ),
    ]

    events, _ = parse_claude_code_records(records, path=tmp_path / "sec.jsonl")
    assert len(events) == 2  # echoed MCP tool_result dropped cleanly

    call_text = events[0].content["text"]
    res_text = events[1].content["text"]
    combined = f"{call_text}\n{res_text}"

    for secret in (
        fake_openai,
        fake_github,
        fake_aws,
        "supersecrettokenvalue9876543210",
        "my_secret_value_12345",
        "MIIBVQIBADANBgkqhkiG9w0BAQEFAASCAT8wggE7AgEAAkEA",
    ):
        assert secret not in combined
    assert "[REDACTED:" in call_text
    assert "<system-reminder>" not in res_text
    assert "<USER_REQUEST>" not in res_text

    # Bounded output cap while preserving buried failure/assertion lines
    assert len(res_text) <= 1350
    assert "FAILED tests/test_core.py::test_contract - AssertionError: expected v2" in res_text
    assert "assert 'v1' == 'v2'" in res_text


def test_collector_sync_with_tool_events_passes_all_raw_audit_gates(tmp_path: Path) -> None:
    """End-to-end collector sync + audit_raw_data passes all 13 hygiene gates with tool calls."""
    hub_dir = tmp_path / "hub"
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    sid = "33333333-3333-3333-3333-333333333333"

    _write_jsonl(
        claude_dir / "proj-a" / "s1.jsonl",
        [
            {
                "type": "user",
                "uuid": "cu-1",
                "sessionId": "cs-1",
                "cwd": "/workspace/demo-audit",
                "timestamp": "2026-12-06T16:00:00Z",
                "message": {"role": "user", "content": "Run unit tests"},
            },
            {
                "type": "assistant",
                "uuid": "ca-1",
                "parentUuid": "cu-1",
                "sessionId": "cs-1",
                "timestamp": "2026-12-06T16:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "pytest -q"}}
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "cu-2",
                "parentUuid": "ca-1",
                "sessionId": "cs-1",
                "timestamp": "2026-12-06T16:00:02Z",
                "sourceToolAssistantUUID": "ca-1",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu-1", "is_error": True, "content": "FAILED test_x"}
                    ],
                },
            },
        ],
    )
    _write_jsonl(
        codex_dir / "2026" / "12" / "06" / f"rollout-2026-12-06T16-01-00-{sid}.jsonl",
        [
            {
                "timestamp": "2026-12-06T16:01:00Z",
                "type": "session_meta",
                "payload": {"id": sid, "cwd": "/workspace/demo-audit", "source": "cli"},
            },
            {
                "timestamp": "2026-12-06T16:01:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Verify changelog"}],
                },
            },
            {
                "timestamp": "2026-12-06T16:01:02Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "call_1",
                    "name": "shell",
                    "arguments": '{"command":"npm test"}',
                },
            },
            {
                "timestamp": "2026-12-06T16:01:03Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "FAIL: missing CHANGELOG entry",
                },
            },
        ],
    )

    store = HubStore(hub_dir)
    collector = AIChatCollector(
        paths=AIChatPaths(
            claude_projects=claude_dir,
            codex_sessions=codex_dir,
            enabled_providers={"claude", "codex"},
        ),
    )
    report = run_collector(
        collector,
        sink=DirectHubSink(store),
        checkpoints=HubCheckpointStore(store),
    )
    assert report.created == 6
    assert report.errors == []

    audit = audit_raw_data(hub_dir, probe_query="CHANGELOG")
    failed = [c.name for c in audit.checks if not c.passed]
    assert audit.ready_for_curation is True, f"Failed audit gates: {failed}"
    assert audit.signal_hygiene["leaked_envelopes"] == 0


def test_parse_export_file_auto_and_classic_generic_transcript(tmp_path: Path) -> None:
    """`parse_export_file(..., 'auto')` detects Claude JSONL, Codex JSONL, and classic generic JSON."""
    claude_path = tmp_path / "claude.jsonl"
    _write_jsonl(
        claude_path,
        [
            {
                "type": "user",
                "uuid": "u1",
                "sessionId": "cl-auto-1",
                "timestamp": "2026-12-06T17:00:00Z",
                "message": {"role": "user", "content": "Check status"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "sessionId": "cl-auto-1",
                "timestamp": "2026-12-06T17:00:01Z",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "git status"}}
                    ],
                },
            },
        ],
    )
    cl_events = parse_export_file(claude_path, "auto")
    assert len(cl_events) == 2
    assert "[tool_call: Bash] command=git status" in cl_events[1].content["text"]

    sid = "44444444-4444-4444-4444-444444444444"
    codex_path = tmp_path / f"rollout-2026-12-06T17-00-00-{sid}.jsonl"
    _write_jsonl(
        codex_path,
        [
            {"timestamp": "2026-12-06T17:00:00Z", "type": "session_meta", "payload": {"id": sid}},
            {
                "timestamp": "2026-12-06T17:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "shell",
                    "arguments": '{"command": "pytest"}',
                },
            },
            {
                "timestamp": "2026-12-06T17:00:02Z",
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "c1", "output": "3 passed"},
            },
        ],
    )
    cx_events = parse_export_file(codex_path, "auto")
    assert len(cx_events) == 2
    assert "[tool_result: shell]" in cx_events[1].content["text"]

    classic_path = tmp_path / "classic.json"
    classic_path.write_text(
        json.dumps(
            {
                "provider": "custom-agent",
                "session_id": "sess-generic-1",
                "messages": [
                    {"id": "m1", "role": "user", "text": "Hello", "timestamp": "2026-12-06T17:10:00Z"},
                    {"id": "m2", "role": "assistant", "text": "Hi there", "timestamp": "2026-12-06T17:10:01Z"},
                ],
            }
        ),
        encoding="utf-8",
    )
    for src in ("generic", "transcript", "auto"):
        gen_events = parse_export_file(classic_path, src)
        assert len(gen_events) == 2
        assert gen_events[0].provenance.connector == "chat-history/custom-agent"


def test_rec195_opencode_json_per_message_cwd_reasoning_steps_and_missing_info_id(
    tmp_path: Path,
) -> None:
    """REC-195: OpenCode JSON honors per-message `info.path.cwd`, skips reasoning/step parts, and works without `info.id`."""
    opencode_doc = {
        "info": {"title": "Build check"},
        "messages": [
            {
                "info": {
                    "role": "user",
                    "time": {"created": 1733510000000},
                },
                "parts": [
                    {"type": "text", "text": "Run tests in beta service"},
                ],
            },
            {
                "info": {
                    "role": "assistant",
                    "time": {"created": 1733510001000},
                    "path": {"cwd": "/workspace/beta-svc"},
                },
                "parts": [
                    {"type": "step-start"},
                    {"type": "reasoning", "text": "internal hidden reasoning chain"},
                    {"type": "text", "text": "Running pytest now."},
                    {
                        "type": "tool",
                        "callID": "call_oc_1",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "pytest -q"},
                            "output": "10 passed",
                            "metadata": {"exit": 0},
                        },
                    },
                    {"type": "step-finish"},
                ],
            },
            {
                "info": {
                    "role": "assistant",
                    "time": {"created": 1733510005000},
                    "path": {"cwd": "/workspace/gamma-svc"},
                },
                "parts": [
                    {"type": "text", "text": "Switched to gamma service."},
                ],
            },
        ],
    }

    oc_path = tmp_path / "opencode-rec195.json"
    oc_path.write_text(json.dumps(opencode_doc, ensure_ascii=False), encoding="utf-8")

    for src in ("opencode", "generic", "auto"):
        events = parse_export_file(oc_path, src)
        assert len(events) == 4
        assert [e.content["role"] for e in events] == ["user", "assistant", "tool", "assistant"]
        # User turn inherited first available message cwd when top-level info.directory is absent
        assert events[0].context["cwd"] == "/workspace/beta-svc"
        assert events[0].project == "beta-svc"
        assert events[0].context["session_id"].startswith("opencode-")
        assert events[1].context["cwd"] == "/workspace/beta-svc"
        assert "internal hidden reasoning" not in events[1].content["text"]
        assert "Running pytest now." in events[1].content["text"]
        assert "[tool_call: bash] command=pytest -q" in events[1].content["text"]
        assert "[tool_result: bash (exit=0)]" in events[2].content["text"]
        assert "10 passed" in events[2].content["text"]
        # Third message tracks its own updated path.cwd
        assert events[3].context["cwd"] == "/workspace/gamma-svc"
        assert events[3].project == "gamma-svc"


def test_rec195_acp_flat_jsonl_auto_detect_and_failed_empty_content(tmp_path: Path) -> None:
    """REC-195: Top-level ACP JSONL auto-detects, skips agent_thought, and emits error for failed empty content."""
    acp_path = tmp_path / "flat-session.acp.jsonl"
    _write_jsonl(
        acp_path,
        [
            {
                "type": "user_message",
                "cwd": "/workspace/acp-demo",
                "content": [{"content": {"text": "Run lint and tests"}}],
            },
            {
                "type": "agent_thought",
                "content": [{"content": {"text": "secret internal chain of thought"}}],
            },
            {
                "type": "tool_call",
                "kind": "execute",
                "title": "pytest",
                "status": "completed",
                "content": [{"content": {"text": "4 passed"}}],
            },
            {
                "type": "tool_call",
                "kind": "execute",
                "title": "ruff check",
                "status": "failed",
                "content": [],
            },
            {
                "type": "tool_call",
                "kind": "execute",
                "title": "mypy",
                "status": "failed",
            },
            {
                "type": "tool_call",
                "kind": "edit",
                "title": "patch file",
                "status": "completed",
                "content": [{"content": {"type": "diff", "path": "src/a.py", "newText": "x = 1"}}],
            },
            {
                "type": "agent_message",
                "content": [{"content": {"text": "Tests passed, lint failed."}}],
            },
        ],
    )

    for src in ("acp", "generic", "auto"):
        events = parse_export_file(acp_path, src)
        roles = [e.content["role"] for e in events]
        assert roles == [
            "user",
            "assistant",
            "tool",
            "assistant",
            "tool",
            "assistant",
            "tool",
            "assistant",
            "tool",
            "assistant",
        ]
        all_text = "\n".join(e.content["text"] for e in events)
        assert "secret internal chain of thought" not in all_text
        assert events[0].content["text"] == "Run lint and tests"
        assert events[0].project == "acp-demo"
        assert "[tool_call: pytest]" in events[1].content["text"]
        assert "[tool_result: pytest]" in events[2].content["text"]
        assert "4 passed" in events[2].content["text"]
        assert "[tool_call: ruff check]" in events[3].content["text"]
        assert events[4].content["text"] == "[tool_result: ruff check (error)]"
        assert "[tool_call: mypy]" in events[5].content["text"]
        assert events[6].content["text"] == "[tool_result: mypy (error)]"
        assert "[tool_result: patch file]" in events[8].content["text"]
        assert "diff src/a.py: x = 1" in events[8].content["text"]
        assert events[9].content["text"] == "Tests passed, lint failed."
