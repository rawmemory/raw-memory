"""Tests for REC-191: Gemini CLI & Codex archived discovery, incremental Codex JSONL tailing,
deterministic content-derived IDs, same-session dedup, and large-rollout append latency.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import parse_codex_file, parse_gemini_session_file
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_hub.store import HubStore


def _jsonl_line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def test_gemini_cli_discovery_project_root_and_incremental_sync(tmp_path: Path) -> None:
    gemini_tmp = tmp_path / "gemini_tmp"
    proj_dir = gemini_tmp / "workspace_alpha"
    chats_dir = proj_dir / "chats"
    chats_dir.mkdir(parents=True)

    # .project_root maps Gemini CLI project hash/slug back to workspace path
    workspace_path = tmp_path / "code" / "nova-search"
    (proj_dir / ".project_root").write_text(f"{workspace_path}\n", encoding="utf-8")

    # Non-session noise file MUST be ignored by discovery
    (proj_dir / "logs.json").write_text(json.dumps([{"type": "log"}]), encoding="utf-8")

    session_file = chats_dir / "session-2026-12-06T09-00-abcd1234.json"
    session_payload: dict[str, Any] = {
        "sessionId": "gem-sess-001",
        "projectHash": "0123456789abcdef0123456789abcdef",
        "startTime": "2026-12-06T09:00:00.000Z",
        "lastUpdated": "2026-12-06T09:01:00.000Z",
        "messages": [
            {
                "id": "g-info-0",
                "timestamp": "2026-12-06T09:00:00.000Z",
                "type": "info",
                "content": "Session initialized",
            },
            {
                "id": "g-u-1",
                "timestamp": "2026-12-06T09:00:05.000Z",
                "type": "user",
                # Real Gemini CLI emits list blocks without a "type" key or with type=None
                "content": [{"text": "Explain WAL checkpoint tuning for nova-search"}],
            },
            {
                "id": "g-a-1",
                "timestamp": "2026-12-06T09:00:12.000Z",
                "type": "gemini",
                "model": "gemini-2.5-pro",
                "content": "Use passive WAL checkpoints with busy_timeout=5000.",
            },
            {
                "id": "g-u-2",
                "timestamp": "2026-12-06T09:00:30.000Z",
                "type": "user",
                "content": [{"type": None, "text": "Confirmed, let us standardize on WAL."}],
            },
        ],
    }
    session_file.write_text(json.dumps(session_payload), encoding="utf-8")

    # Direct parser check
    parsed_evs, seen_ids = parse_gemini_session_file(session_file)
    assert len(parsed_evs) == 3
    assert len(seen_ids) == 3
    assert parsed_evs[0].project == "nova-search"
    assert parsed_evs[0].context["cwd"] == str(workspace_path)
    assert parsed_evs[1].context["model"] == "gemini-2.5-pro"
    assert parsed_evs[2].content["text"] == "Confirmed, let us standardize on WAL."

    # Collector doctor + multi-pass incremental sync
    col = AIChatCollector(
        AIChatPaths(gemini_cli_dir=gemini_tmp, enabled_providers={"gemini_cli"})
    )
    doc = col.doctor()
    assert doc["providers"]["gemini_cli"]["available"] is True
    assert doc["providers"]["gemini_cli"]["files"] == 1
    assert doc["providers"]["gemini_cli"]["total_files"] == 1

    store = HubStore(tmp_path / "hub_gemini")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    rep1 = run_collector(col, sink, cps)
    assert rep1.status == "ok"
    assert rep1.created == 3
    assert rep1.skipped_errors == 0

    # Pass 2: unchanged -> O(1) stat skip
    rep2 = run_collector(col, sink, cps)
    assert rep2.created == 0
    assert rep2.sources_unchanged == 1

    # Pass 3: append 1 new reply to the session JSON -> only 1 new event emitted!
    session_payload["messages"].append(
        {
            "id": "g-a-2",
            "timestamp": "2026-12-06T09:02:00.000Z",
            "type": "gemini",
            "model": "gemini-2.5-pro",
            "content": "Updated WAL settings and verified tests.",
        }
    )
    session_file.write_text(json.dumps(session_payload), encoding="utf-8")
    nxt_ns = session_file.stat().st_mtime_ns + 50_000_000
    os.utime(session_file, ns=(nxt_ns, nxt_ns))

    rep3 = run_collector(col, sink, cps)
    assert rep3.events_emitted == 1
    assert rep3.created == 1
    assert rep3.existing == 0


def test_codex_archived_sessions_discovery_zstd_and_uuid_dedup(tmp_path: Path) -> None:
    active_dir = tmp_path / "codex_sessions"
    archived_dir = tmp_path / "codex_archived"
    active_dir.mkdir()
    archived_dir.mkdir()

    uid_active = "11111111-2222-4333-8444-555555555555"
    uid_archived_only = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    uid_overlap = "99999999-8888-4777-8666-555555555555"

    def _rollout_text(uid: str, user_text: str, asst_text: str) -> str:
        return "".join(
            [
                _jsonl_line(
                    {
                        "type": "session_meta",
                        "payload": {"id": uid, "cwd": str(tmp_path / "repo-codex"), "source": "cli"},
                    }
                ),
                _jsonl_line(
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-05T10:00:00Z",
                        "payload": {
                            "type": "item_completed",
                            "thread_id": uid,
                            "item": {
                                "id": "u-1",
                                "type": "UserMessage",
                                "content": [{"type": "text", "text": user_text}],
                            },
                        },
                    }
                ),
                _jsonl_line(
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-05T10:00:05Z",
                        "payload": {
                            "type": "item_completed",
                            "thread_id": uid,
                            "item": {
                                "id": "a-1",
                                "type": "AgentMessage",
                                "content": [{"type": "text", "text": asst_text}],
                            },
                        },
                    }
                ),
            ]
        )

    active_file = active_dir / f"rollout-2026-12-05-{uid_active}.jsonl"
    active_file.write_text(_rollout_text(uid_active, "Active question", "Active answer"), encoding="utf-8")

    # Overlap UUID present in BOTH active and archived -> active takes precedence, no double scan
    (active_dir / f"rollout-2026-12-05-{uid_overlap}.jsonl").write_text(
        _rollout_text(uid_overlap, "Overlap active prompt", "Overlap active reply"),
        encoding="utf-8",
    )
    (archived_dir / f"rollout-2026-12-05-{uid_overlap}.jsonl").write_text(
        _rollout_text(uid_overlap, "Overlap active prompt", "Overlap active reply"),
        encoding="utf-8",
    )

    # Archived-only rollout (compressed with zstd if available, else plain .jsonl)
    archived_raw = archived_dir / f"rollout-2026-12-01-{uid_archived_only}.jsonl"
    archived_raw.write_text(
        _rollout_text(uid_archived_only, "Archived question", "Archived answer"),
        encoding="utf-8",
    )
    if shutil.which("zstd"):
        subprocess.run(["zstd", "-q", "--rm", str(archived_raw)], check=True)
        assert (archived_dir / f"rollout-2026-12-01-{uid_archived_only}.jsonl.zst").is_file()

    col = AIChatCollector(
        AIChatPaths(
            codex_sessions=active_dir,
            codex_archived=archived_dir,
            enabled_providers={"codex"},
        )
    )
    doc = col.doctor()
    assert doc["providers"]["codex"]["available"] is True
    assert doc["providers"]["codex"]["total_files"] == 3
    assert doc["providers"]["codex"]["archived_files"] == 1

    store = HubStore(tmp_path / "hub_codex_arch")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    rep1 = run_collector(col, sink, cps)
    assert rep1.status == "ok"
    assert rep1.created == 6
    assert rep1.skipped_errors == 0

    # Simulate archiving active_file into archived_dir -> 0 new duplicates created!
    moved_archived = archived_dir / active_file.name
    active_file.rename(moved_archived)
    rep2 = run_collector(col, sink, cps)
    assert rep2.created == 0
    assert rep2.existing == 2


def test_codex_incremental_byte_offset_tailing_parity_and_truncation_reset(tmp_path: Path) -> None:
    codex_dir = tmp_path / "codex_inc"
    codex_dir.mkdir()
    uid = "22222222-3333-4444-8555-666666666666"
    rollout = codex_dir / f"rollout-2026-12-06-{uid}.jsonl"
    proj_cwd = str(tmp_path / "projects" / "atlas-engine")

    part1 = "".join(
        [
            _jsonl_line(
                {
                    "type": "session_meta",
                    "payload": {"id": uid, "cwd": proj_cwd, "source": "cli"},
                }
            ),
            _jsonl_line(
                {
                    "type": "turn_context",
                    "payload": {"model": "o4-mini", "cwd": proj_cwd},
                }
            ),
            # Both response_item and native item_completed emitted 20ms apart
            _jsonl_line(
                {
                    "type": "response_item",
                    "timestamp": "2026-12-06T08:00:00.000Z",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Design incremental rollout reader"}],
                    },
                }
            ),
            _jsonl_line(
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-06T08:00:00.020Z",
                    "payload": {
                        "type": "item_completed",
                        "thread_id": uid,
                        "item": {
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "Design incremental rollout reader"}],
                        },
                    },
                }
            ),
            _jsonl_line(
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-06T08:00:05.000Z",
                    "payload": {
                        "type": "item_completed",
                        "thread_id": uid,
                        "item": {
                            "type": "AgentMessage",
                            "content": [{"type": "text", "text": "Seek to byte_offset with format_version=1."}],
                        },
                    },
                }
            ),
        ]
    )
    rollout.write_text(part1, encoding="utf-8")

    col = AIChatCollector(AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}))
    store = HubStore(tmp_path / "hub_inc")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    # Pass 1: ingests initial 2 turns and stores rich incremental checkpoint
    rep1 = run_collector(col, sink, cps)
    assert rep1.created == 2
    cp1 = cps.get("ai_chat", f"codex:{rollout}")
    assert cp1 is not None
    assert cp1["byte_offset"] == rollout.stat().st_size
    st1 = cp1["cursor"]["state"]
    assert st1["format_version"] == 1
    assert st1["session_id"] == uid
    assert st1["cwd"] == proj_cwd
    assert st1["model"] == "o4-mini"
    assert st1["turn_index"] == 2

    # Pass 2: write a PARTIAL (no trailing newline) line -> must NOT consume or advance past it
    turn3_line = _jsonl_line(
        {
            "type": "event_msg",
            "timestamp": "2026-12-06T08:01:00.000Z",
            "payload": {
                "type": "item_completed",
                "thread_id": uid,
                "item": {
                    "type": "UserMessage",
                    "content": [{"type": "text", "text": "Now verify truncation recovery"}],
                },
            },
        }
    )
    partial_prefix = turn3_line[:-10]
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(partial_prefix)
    nxt_ns = rollout.stat().st_mtime_ns + 50_000_000
    os.utime(rollout, ns=(nxt_ns, nxt_ns))

    rep_partial = run_collector(col, sink, cps)
    assert rep_partial.created == 0
    cp_partial = cps.get("ai_chat", f"codex:{rollout}")
    assert cp_partial is not None
    assert cp_partial["byte_offset"] == len(part1.encode("utf-8"))

    # Pass 3: finish line 3 + append line 4 (assistant) + redundant response_item echo
    turn4_lines = (
        turn3_line[-10:]
        + _jsonl_line(
            {
                "type": "response_item",
                "timestamp": "2026-12-06T08:01:05.000Z",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Truncation resets cleanly to byte 0."}],
                },
            }
        )
        + _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T08:01:05.015Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "type": "AgentMessage",
                        "content": [{"type": "text", "text": "Truncation resets cleanly to byte 0."}],
                    },
                },
            }
        )
    )
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(turn4_lines)
    nxt_ns = rollout.stat().st_mtime_ns + 50_000_000
    os.utime(rollout, ns=(nxt_ns, nxt_ns))

    rep3 = run_collector(col, sink, cps)
    assert rep3.created == 2
    assert rep3.existing == 0

    # Verify 100% parity between multi-pass incremental DB events and single full parse_codex_file()
    full_events = parse_codex_file(rollout)
    assert len(full_events) == 4
    db_rows = sorted(
        store.list_raw(sources=["ai_chat"], limit=20, agent=True),
        key=lambda r: (r["t_start"], r["context"].get("turn_index", 0)),
    )
    assert len(db_rows) == 4
    for db_ev, full_ev in zip(db_rows, full_events, strict=True):
        assert db_ev["provenance"]["source_id"] == full_ev.provenance.source_id
        assert db_ev["t_start"] == full_ev.t_start
        assert db_ev["actor"] == full_ev.actor
        assert db_ev["body_text"] == full_ev.content["text"]
        assert db_ev["context"]["turn_index"] == full_ev.context["turn_index"]
        assert db_ev["context"]["source_order"] == full_ev.context["source_order"]
        assert db_ev["context"]["model"] == "o4-mini"
        assert db_ev["project"] == "atlas-engine"

    # Pass 4: truncate/rewrite rollout smaller than byte_offset -> safely resets to byte 0
    truncated_content = "".join(
        [
            _jsonl_line(
                {
                    "type": "session_meta",
                    "payload": {"id": uid, "cwd": proj_cwd, "source": "cli"},
                }
            ),
            _jsonl_line(
                {
                    "type": "event_msg",
                    "timestamp": "2026-12-06T09:00:00.000Z",
                    "payload": {
                        "type": "item_completed",
                        "thread_id": uid,
                        "item": {
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "Fresh turn after truncation"}],
                        },
                    },
                }
            ),
        ]
    )
    rollout.write_text(truncated_content, encoding="utf-8")
    nxt_ns = rollout.stat().st_mtime_ns + 50_000_000
    os.utime(rollout, ns=(nxt_ns, nxt_ns))

    rep4 = run_collector(col, sink, cps)
    assert rep4.created == 1
    assert rep4.skipped_errors == 0
    cp4 = cps.get("ai_chat", f"codex:{rollout}")
    assert cp4 is not None
    assert cp4["byte_offset"] == rollout.stat().st_size

    # Legacy pre-REC-191 checkpoint (cursor={} without format_version) safely re-parses from byte 0
    cps.put(
        "ai_chat",
        f"codex:{rollout}",
        inode=rollout.stat().st_ino,
        file_size=rollout.stat().st_size - 1,
        mtime_ns=rollout.stat().st_mtime_ns - 1,
        byte_offset=rollout.stat().st_size - 1,
        cursor={},
    )
    rep_legacy = run_collector(col, sink, cps)
    assert rep_legacy.skipped_errors == 0
    assert rep_legacy.existing == 1
    cp_upgraded = cps.get("ai_chat", f"codex:{rollout}")
    assert cp_upgraded is not None
    assert cp_upgraded["cursor"]["state"]["format_version"] == 1


def test_codex_same_session_dedup_and_deterministic_ids(tmp_path: Path) -> None:
    uid = "33333333-4444-4555-8666-777777777777"
    rollout = tmp_path / f"rollout-2026-12-06-{uid}.jsonl"
    lines = [
        _jsonl_line(
            {
                "type": "session_meta",
                "payload": {"id": uid, "cwd": str(tmp_path / "proj-dedup"), "source": "cli"},
            }
        ),
        # Replayed user message with distinct item-10 / item-100 / item-102 IDs at identical timestamp
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "id": "item-10",
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": "Run storage health check"}],
                    },
                },
            }
        ),
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T10:00:00.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "id": "item-100",
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": "Run storage health check"}],
                    },
                },
            }
        ),
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T10:00:01.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "id": "item-102",
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": "Run   storage   health check"}],
                    },
                },
            }
        ),
        # Missing-ID assistant reply + replay 500ms later
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T10:00:05.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "type": "AgentMessage",
                        "content": [{"type": "text", "text": "All gates green."}],
                    },
                },
            }
        ),
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T10:00:05.500Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "type": "AgentMessage",
                        "content": [{"type": "text", "text": "All gates green."}],
                    },
                },
            }
        ),
        # Legitimate repeated short prompt 2 minutes later MUST be preserved!
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T10:02:00.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {
                        "type": "UserMessage",
                        "content": [{"type": "text", "text": "Run storage health check"}],
                    },
                },
            }
        ),
    ]
    rollout.write_text("".join(lines), encoding="utf-8")

    events = parse_codex_file(rollout)
    assert len(events) == 3
    assert [e.content["text"] for e in events] == [
        "Run storage health check",
        "All gates green.",
        "Run storage health check",
    ]
    # Missing-ID turns must use deterministic content-derived IDs, never fragile `line-N`
    for ev in events[1:]:
        msg_id = ev.provenance.source_id.split(":", 1)[1]
        assert not msg_id.startswith("line-")
        assert msg_id.startswith("turn-")


def test_codex_large_rollout_incremental_append_latency_under_50ms(tmp_path: Path) -> None:
    codex_dir = tmp_path / "codex_perf"
    codex_dir.mkdir()
    uid = "44444444-5555-4666-8777-888888888888"
    rollout = codex_dir / f"rollout-2026-12-06-{uid}.jsonl"

    # Write a ~10 MB synthetic rollout simulating large tool-dump rollouts
    pad_payload = "x" * 4096
    noise_line = _jsonl_line({"type": "response_item", "payload": {"type": "function_call_output", "output": pad_payload}})
    header = (
        _jsonl_line({"type": "session_meta", "payload": {"id": uid, "cwd": str(tmp_path / "big-repo"), "source": "cli"}})
        + _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T07:00:00.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {"id": "u-0", "type": "UserMessage", "content": [{"type": "text", "text": "Start big run"}]},
                },
            }
        )
    )
    with rollout.open("w", encoding="utf-8") as fh:
        fh.write(header)
        for _ in range(2500):
            fh.write(noise_line)
    assert rollout.stat().st_size > 10_000_000

    col = AIChatCollector(AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}))
    store = HubStore(tmp_path / "hub_perf")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    rep1 = run_collector(col, sink, cps)
    assert rep1.created == 1

    # Append 2 new turns at EOF and verify incremental seek parses them in < 50ms!
    appended = (
        _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T07:30:00.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {"type": "UserMessage", "content": [{"type": "text", "text": "Appended fast user turn"}]},
                },
            }
        )
        + _jsonl_line(
            {
                "type": "event_msg",
                "timestamp": "2026-12-06T07:30:05.000Z",
                "payload": {
                    "type": "item_completed",
                    "thread_id": uid,
                    "item": {"type": "AgentMessage", "content": [{"type": "text", "text": "Appended fast assistant turn"}]},
                },
            }
        )
    )
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(appended)
    nxt_ns = rollout.stat().st_mtime_ns + 50_000_000
    os.utime(rollout, ns=(nxt_ns, nxt_ns))

    t0 = time.perf_counter()
    cp = cps.get("ai_chat", f"codex:{rollout}")
    assert cp is not None
    state_out: dict[str, Any] = {}
    new_events = parse_codex_file(
        rollout,
        byte_offset=cp["byte_offset"],
        state=cp["cursor"]["state"],
        state_out=state_out,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert len(new_events) == 2
    assert elapsed_ms < 50.0, f"Incremental tail of >10MB rollout took {elapsed_ms:.2f}ms (expected < 50ms)"

    # Full collector tick on the appended 10MB file also succeeds and creates 2 turns
    rep2 = run_collector(col, sink, cps)
    assert rep2.created == 2
    assert rep2.skipped_errors == 0


def test_interleaved_repeated_correction_and_delegation_across_checkpoints(tmp_path: Path) -> None:
    from context_hub.dream_backfill import is_automation_or_heartbeat_episode, pack_episode_samples

    rollout = tmp_path / "rollout.jsonl"
    header = _jsonl_line({"type": "session_meta", "payload": {"id": "fixture", "source": "cli"}})

    def message(offset, role, key, body):
        return _jsonl_line({
            "type": "event_msg", "timestamp": 1_790_000_000_000 + offset,
            "payload": {"type": "item_completed", "thread_id": "fixture",
                        "item": {"type": role, "id": key, "content": [{"type": "text", "text": body}]}},
        })

    prompt = "不对，改成深蓝色，就用这个"
    first = message(100, "UserMessage", "first", prompt)
    reply = message(900, "AgentMessage", "reply", "Draft two")
    again = message(3000, "UserMessage", "second", prompt)
    rollout.write_text(header + first + reply)
    checkpoint = {}
    before = parse_codex_file(rollout, state_out=checkpoint)
    rollout.write_text(header + first + reply + again)
    after = parse_codex_file(rollout, byte_offset=checkpoint["next_offset"], state=checkpoint)
    whole = parse_codex_file(rollout)
    assert [e.provenance.source_id for e in whole] == ["fixture:first", "fixture:reply", "fixture:second"]
    assert [e.provenance.source_id for e in before + after] == [e.provenance.source_id for e in whole]
    assert "user_correction" in after[0].context["signal_hints"]
    child = _jsonl_line({"type": "session_meta", "payload": {
        "id": "fixture", "source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent"}}},
    }})
    rollout.write_text(child + first)
    delegated, = parse_codex_file(rollout)
    assert delegated.actor == "subagent"
    assert not delegated.context.get("signal_hints")
    # Replay a legacy self label with current lineage. It cannot establish a user task.
    row = {"id": "old", "actor": "self", "source": "ai_chat", "body_text": prompt,
           "event_json": delegated.model_dump_json(), "title": "", "kind": "chat_turn",
           "t_start": delegated.t_start}
    assert is_automation_or_heartbeat_episode(ep_title="", primary_source="ai_chat", raw_rows=[row])[0]
    assert pack_episode_samples([row])[0][0]["actor"] == "subagent"
