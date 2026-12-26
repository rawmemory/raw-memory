"""Wave 3N-3 shift-left regression tests: collector checkpoint stat fast-path, Codex pruning, and audio single snapshot.

Covers `#398` §3 / `#400`:
1. Codex `seen_turns` time-pruning beyond `2 * _CODEX_DEDUP_WINDOW_MS` while preserving 5s dedup,
   out-of-order turns within 10s, untimed sentinels, and dropping resolved `tool_calls_by_id`
   plus bounding the unresolved tail.
2. `CheckpointStore.get_all_stats(collector)` (both `HubCheckpointStore` and `StandaloneCheckpointStore`)
   avoiding `cursor_json` transfer / `json.loads()` on unchanged files while accurately detecting
   top-level `"boundary"`, `malformed`, and Gemini `"revisions"` flags, and `AIChatCollector.sync()`
   lazily calling `checkpoints.get()` ONLY on changed or legacy-boundary files.
3. `AudioCollector.sync()` sharing a single `checkpoints.get_all("audio")` snapshot across inbox
   and all iCloud Recordings directories, keeping it updated in-memory on checkpoint writes.
"""

from __future__ import annotations

import datetime
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from context_collectors import runtime as runtime_mod
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import (
    _CODEX_DEDUP_WINDOW_MS,
    _CODEX_UNRESOLVED_TOOL_CALL_MAX,
    parse_codex_file,
)
from context_collectors.audio.collector import AudioCollector, AudioPaths
from context_collectors.runtime import (
    DirectHubSink,
    HubCheckpointStore,
    StandaloneCheckpointStore,
    run_collector,
)
from context_hub import store as store_mod
from context_hub.store import HubStore


def _iso_from_ms(ts_ms: int) -> str:
    dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=datetime.UTC)
    return dt.isoformat().replace("+00:00", "Z")


def _jsonl_line(obj: dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"


def _set_mtime(path: Path, epoch_seconds: float) -> None:
    ns = int(epoch_seconds * 1_000_000_000)
    os.utime(path, ns=(ns, ns))


def _codex_meta_line(uid: str, ts_ms: int, cwd: str = "/workspace/demo-repo") -> str:
    return _jsonl_line(
        {
            "timestamp": _iso_from_ms(ts_ms),
            "type": "session_meta",
            "payload": {"id": uid, "cwd": cwd, "source": "cli"},
        }
    )


def _codex_user_native(uid: str, msg_id: str, text: str, ts_ms: int) -> str:
    return _jsonl_line(
        {
            "timestamp": _iso_from_ms(ts_ms),
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": uid,
                "item": {
                    "id": msg_id,
                    "type": "UserMessage",
                    "content": [{"type": "text", "text": text}],
                },
            },
        }
    )


def _codex_user_response_item(text: str, ts_ms: int) -> str:
    return _jsonl_line(
        {
            "timestamp": _iso_from_ms(ts_ms),
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
        }
    )


def _codex_agent_native(uid: str, msg_id: str, text: str, ts_ms: int) -> str:
    return _jsonl_line(
        {
            "timestamp": _iso_from_ms(ts_ms),
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": uid,
                "item": {
                    "id": msg_id,
                    "type": "AgentMessage",
                    "content": [{"type": "text", "text": text}],
                },
            },
        }
    )


def _codex_tool_call(call_id: str, name: str, cmd: str, ts_ms: int) -> str:
    return _jsonl_line(
        {
            "timestamp": _iso_from_ms(ts_ms),
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "id": f"fc_{call_id}",
                "call_id": call_id,
                "name": name,
                "arguments": json.dumps({"cmd": cmd}),
            },
        }
    )


def _codex_tool_output(call_id: str, output: str, ts_ms: int) -> str:
    return _jsonl_line(
        {
            "timestamp": _iso_from_ms(ts_ms),
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "id": f"fco_{call_id}",
                "call_id": call_id,
                "output": output,
            },
        }
    )


def test_codex_prunes_expired_seen_turns_and_resolved_tool_calls_keeping_cursor_tiny(
    tmp_path: Path,
) -> None:
    """Multi-hour Codex session prunes expired seen_turns & resolved tool_calls_by_id cleanly."""
    uid = "11111111-2222-4333-8444-555555555551"
    rollout = tmp_path / f"rollout-2026-12-26-{uid}.jsonl"
    base_ms = 1_766_700_000_000

    chunks: list[list[str]] = []
    # 120 turns spaced 30 seconds apart (1 hour total), each with a matched tool call + output.
    lines: list[str] = [_codex_meta_line(uid, base_ms)]
    for i in range(120):
        t = base_ms + (i + 1) * 30_000
        lines.append(_codex_user_native(uid, f"u-{i}", f"Run check iteration {i}", t))
        lines.append(_codex_tool_call(f"call_{i}", "exec_command", f"pytest -k test_{i}", t + 500))
        lines.append(_codex_tool_output(f"call_{i}", f"passed {i}", t + 1_500))
        lines.append(_codex_agent_native(uid, f"a-{i}", f"Iteration {i} finished.", t + 2_000))
        if i in (39, 79, 119):
            chunks.append(lines)
            lines = []

    # Incremental 3-pass parse vs full parse parity
    state: dict[str, Any] = {}
    offset = 0
    inc_events = []
    with rollout.open("w", encoding="utf-8") as fh:
        for chunk in chunks:
            fh.write("".join(chunk))
            fh.flush()
            next_state: dict[str, Any] = {}
            part = parse_codex_file(
                rollout,
                byte_offset=offset,
                state=state or None,
                state_out=next_state,
            )
            inc_events.extend(part)
            offset = int(next_state["next_offset"])
            state = next_state

    full_state: dict[str, Any] = {}
    full_events = parse_codex_file(rollout, state_out=full_state)

    assert len(inc_events) == len(full_events) == 120 * 4
    assert [
        (e.provenance.source_id, e.content["role"], e.content["text"], e.context["turn_index"])
        for e in inc_events
    ] == [
        (e.provenance.source_id, e.content["role"], e.content["text"], e.context["turn_index"])
        for e in full_events
    ]

    # Only the final 30s turn's events (within 2 * _CODEX_DEDUP_WINDOW_MS = 10s of latest_ts_ms)
    # should remain in `seen_turns`, and all 120 resolved tool calls must be dropped!
    for st in (state, full_state):
        assert len(st["seen_turns"]) <= 4
        assert st["tool_calls_by_id"] == {}
        serialized = json.dumps(st, ensure_ascii=False, sort_keys=True)
        assert len(serialized) < 2048


def test_codex_dedup_window_out_of_order_untimed_and_unresolved_tool_cap(tmp_path: Path) -> None:
    """Pruning preserves 5s dedup, 10s out-of-order echoes, untimed sentinels, and bounds unresolved calls."""
    uid = "11111111-2222-4333-8444-555555555552"
    rollout = tmp_path / f"rollout-2026-12-26-{uid}.jsonl"
    base_ms = 1_766_710_000_000

    # Chunk 1: turn A at T+0s, turn B at T+6s (so A is within 2*5s=10s of latest T+6s),
    # plus an unresolved tool call `call_inflight`.
    part1 = [
        _codex_meta_line(uid, base_ms),
        _codex_user_native(uid, "u-a", "Alpha prompt", base_ms + 0),
        _codex_user_native(uid, "u-b", "Beta prompt", base_ms + 6_000),
        _codex_tool_call("call_inflight", "exec_command", "sleep 1", base_ms + 6_500),
    ]
    rollout.write_text("".join(part1), encoding="utf-8")

    state1: dict[str, Any] = {}
    ev1 = parse_codex_file(rollout, state_out=state1)
    assert len(ev1) == 3
    # Both A (T+0) and B (T+6s) stay in seen_turns because latest_ts=T+6.5s -> cutoff=T-3.5s
    assert len(state1["seen_turns"]) == 3
    assert state1["tool_calls_by_id"] == {"call_inflight": "exec_command"}

    # Inject a pre-fix bloated state entry (1 day old) + untimed sentinel (-1) to verify self-healing
    state1["seen_turns"]["user:expired-old-hash"] = base_ms - 86_400_000
    state1["seen_turns"]["user:untimed-sentinel"] = -1

    # Chunk 2:
    # - Out-of-order cross-wire echo of Alpha at T+2s (within 5s of T+0s) -> MUST deduplicate!
    # - Cross-wire echo of Beta at T+9s (within 5s of T+6s) -> MUST deduplicate!
    # - Output for `call_inflight` at T+8s -> MUST resolve "exec_command" and then drop from cache!
    # - Legitimate repeat of Alpha at T+25s (> 5s after T+0s) -> MUST emit!
    part2 = [
        _codex_user_response_item("Alpha prompt", base_ms + 2_000),
        _codex_user_response_item("Beta prompt", base_ms + 9_000),
        _codex_tool_output("call_inflight", "done sleeping", base_ms + 8_000),
        _codex_user_native(uid, "u-a-repeat", "Alpha prompt", base_ms + 25_000),
    ]
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write("".join(part2))

    state2: dict[str, Any] = {}
    ev2 = parse_codex_file(
        rollout,
        byte_offset=int(state1["next_offset"]),
        state=state1,
        state_out=state2,
    )
    assert len(ev2) == 2
    tool_out = next(e for e in ev2 if e.content["role"] == "tool")
    assert tool_out.context["tool_name"] == "exec_command"
    assert "[tool_result: exec_command]" in tool_out.content["text"]
    repeat_user = next(e for e in ev2 if e.content["role"] == "user")
    assert repeat_user.content["text"] == "Alpha prompt"

    # Expired 1-day-old entry & old T+0..T+8s entries pruned (< 25s - 10s = 15s); untimed kept;
    # resolved call_inflight removed!
    assert "user:expired-old-hash" not in state2["seen_turns"]
    assert state2["seen_turns"].get("user:untimed-sentinel") == -1
    latest = max(ts for ts in state2["seen_turns"].values() if ts >= 0)
    for ts in state2["seen_turns"].values():
        assert ts < 0 or ts >= latest - 2 * _CODEX_DEDUP_WINDOW_MS
    assert state2["tool_calls_by_id"] == {}

    # Unresolved orphan tool calls above `_CODEX_UNRESOLVED_TOOL_CALL_MAX` are capped keeping newest
    orphan_uid = "11111111-2222-4333-8444-555555555553"
    orphan_rollout = tmp_path / f"rollout-2026-12-26-{orphan_uid}.jsonl"
    total_orphans = _CODEX_UNRESOLVED_TOOL_CALL_MAX + 50
    orphan_lines = [_codex_meta_line(orphan_uid, base_ms)]
    for i in range(total_orphans):
        orphan_lines.append(
            _codex_tool_call(f"orphan_{i:04d}", "exec_command", f"echo {i}", base_ms + i * 1000)
        )
    orphan_rollout.write_text("".join(orphan_lines), encoding="utf-8")
    orphan_state: dict[str, Any] = {}
    parse_codex_file(orphan_rollout, state_out=orphan_state)
    assert len(orphan_state["tool_calls_by_id"]) == _CODEX_UNRESOLVED_TOOL_CALL_MAX
    assert f"orphan_{total_orphans - 1:04d}" in orphan_state["tool_calls_by_id"]
    assert "orphan_0000" not in orphan_state["tool_calls_by_id"]


def test_checkpoint_store_get_all_stats_exact_flags_zero_json_loads_and_corrupt_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both HubCheckpointStore & StandaloneCheckpointStore compute exact SQL flags without json.loads."""
    store = HubStore(tmp_path / "hub")
    hub_cps = HubCheckpointStore(store)
    sa_cps = StandaloneCheckpointStore(tmp_path / "standalone.sqlite3")

    for cps in (hub_cps, sa_cps):
        cps.put(
            "ai_chat",
            "codex:/tmp/ok.jsonl",
            inode=101,
            file_size=2048,
            mtime_ns=1_000_000,
            byte_offset=2048,
            cursor={"boundary": "a" * 64, "malformed": 0, "state": {"seen_turns": {"x": 1}}},
        )
        cps.put(
            "ai_chat",
            "claude:/tmp/empty.jsonl",
            inode=102,
            file_size=0,
            mtime_ns=2_000_000,
            byte_offset=0,
            cursor={"boundary": "", "malformed": 2, "state": {}},
        )
        cps.put(
            "ai_chat",
            "codex:/tmp/legacy_nested.jsonl",
            inode=103,
            file_size=512,
            mtime_ns=3_000_000,
            byte_offset=512,
            # Nested "boundary" inside state MUST NOT count as top-level cursor["boundary"]!
            cursor={"state": {"boundary": "nested-fake", "format_version": 1}},
        )
        cps.put(
            "ai_chat",
            "codex:/tmp/legacy_empty.jsonl",
            inode=104,
            file_size=128,
            mtime_ns=4_000_000,
            byte_offset=128,
            cursor={},
        )
        cps.put(
            "ai_chat",
            "gemini_cli:/tmp/session-1.json",
            inode=105,
            file_size=300,
            mtime_ns=5_000_000,
            byte_offset=300,
            cursor={"revisions": {"m1": "h1"}},
        )
        cps.put(
            "ai_chat",
            "gemini_cli:/tmp/session-bad-rev.json",
            inode=106,
            file_size=300,
            mtime_ns=6_000_000,
            byte_offset=300,
            cursor={"revisions": ["not-a-dict"]},
        )

    def _forbid_json_loads(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("json.loads must not be called by get_all_stats")

    monkeypatch.setattr(store_mod.json, "loads", _forbid_json_loads)
    monkeypatch.setattr(runtime_mod.json, "loads", _forbid_json_loads)

    for cps in (hub_cps, sa_cps):
        stats = cps.get_all_stats("ai_chat")
        assert set(stats) == {
            "codex:/tmp/ok.jsonl",
            "claude:/tmp/empty.jsonl",
            "codex:/tmp/legacy_nested.jsonl",
            "codex:/tmp/legacy_empty.jsonl",
            "gemini_cli:/tmp/session-1.json",
            "gemini_cli:/tmp/session-bad-rev.json",
        }
        assert all("cursor" not in v and "cursor_json" not in v for v in stats.values())

        ok = stats["codex:/tmp/ok.jsonl"]
        assert (ok["inode"], ok["file_size"], ok["mtime_ns"], ok["byte_offset"]) == (
            101,
            2048,
            1_000_000,
            2048,
        )
        assert ok["has_boundary"] is True
        assert ok["malformed"] == 0
        assert ok["has_revisions"] is False

        empty = stats["claude:/tmp/empty.jsonl"]
        assert empty["has_boundary"] is True
        assert empty["malformed"] == 2

        assert stats["codex:/tmp/legacy_nested.jsonl"]["has_boundary"] is False
        assert stats["codex:/tmp/legacy_empty.jsonl"]["has_boundary"] is False
        assert stats["gemini_cli:/tmp/session-1.json"]["has_revisions"] is True
        assert stats["gemini_cli:/tmp/session-bad-rev.json"]["has_revisions"] is False

    # Inject a corrupted non-JSON row directly via SQL to verify safe `json_valid` fallback
    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO collector_checkpoints
               (collector, source_key, inode, file_size, mtime_ns, byte_offset, cursor_json, updated_at)
               VALUES ('ai_chat', 'codex:/tmp/corrupt.jsonl', 999, 10, 10, 10, '{corrupt', 1)"""
        )
    with sqlite3.connect(str(sa_cps.db_path)) as conn:
        conn.execute(
            """INSERT INTO collector_checkpoints
               (collector, source_key, inode, file_size, mtime_ns, byte_offset, cursor_json, updated_at)
               VALUES ('ai_chat', 'codex:/tmp/corrupt.jsonl', 999, 10, 10, 10, '{corrupt', 1)"""
        )
        conn.commit()

    for cps in (hub_cps, sa_cps):
        stats_corrupt = cps.get_all_stats("ai_chat")
        assert stats_corrupt["codex:/tmp/corrupt.jsonl"]["has_boundary"] is False
        assert stats_corrupt["codex:/tmp/corrupt.jsonl"]["malformed"] == 0
        assert stats_corrupt["codex:/tmp/ok.jsonl"]["has_boundary"] is True

    store.close()


def test_ai_chat_sync_uses_get_all_stats_zero_json_loads_unchanged_and_lazy_get_on_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AIChatCollector uses get_all_stats on idle ticks (0 json.loads, 0 get()) and lazy get() on changed/legacy."""
    codex_dir = tmp_path / "codex"
    claude_dir = tmp_path / "claude"
    ag_dir = tmp_path / "ag"
    gemini_dir = tmp_path / "gemini"
    for d in (codex_dir, claude_dir, ag_dir, gemini_dir):
        d.mkdir()

    base_ms = 1_766_720_000_000
    now = time.time()

    # 3 Codex files
    codex_paths: list[tuple[str, Path]] = []
    for i in range(3):
        uid = f"aaaaaaaa-bbbb-4ccc-8ddd-{i:012d}"
        p = codex_dir / f"rollout-2026-12-26-{uid}.jsonl"
        p.write_text(
            _codex_meta_line(uid, base_ms)
            + _codex_user_native(uid, f"u-{i}", f"Codex prompt {i}", base_ms + 1_000),
            encoding="utf-8",
        )
        _set_mtime(p, now - 600 - i * 60)
        codex_paths.append((uid, p))

    # 2 Claude files (1 normal, 1 will later get a legacy checkpoint without boundary)
    claude_ok = claude_dir / "claude-ok.jsonl"
    claude_ok.write_text(
        _jsonl_line(
            {
                "type": "user",
                "uuid": "cu-1",
                "sessionId": "cl-s1",
                "cwd": "/workspace/demo",
                "timestamp": _iso_from_ms(base_ms + 2_000),
                "message": {"role": "user", "content": "Claude unchanged turn"},
            }
        ),
        encoding="utf-8",
    )
    _set_mtime(claude_ok, now - 500)

    # 1 Antigravity file WITH 1 malformed line to verify unchanged malformed gap reporting via stats!
    ag_logs = ag_dir / "conv-malformed" / ".system_generated" / "logs"
    ag_logs.mkdir(parents=True)
    ag_path = ag_logs / "transcript.jsonl"
    ag_path.write_text(
        _jsonl_line(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": _iso_from_ms(base_ms + 3_000),
                "content": "Antigravity turn with sibling corrupt line",
            }
        )
        + "{malformed-json-line\n",
        encoding="utf-8",
    )
    _set_mtime(ag_path, now - 400)

    # 1 Gemini CLI session file
    gem_chats = gemini_dir / "proj_x" / "chats"
    gem_chats.mkdir(parents=True)
    gem_path = gem_chats / "session-2026-12-26T09-00-abcd.json"
    gem_path.write_text(
        json.dumps(
            {
                "sessionId": "gem-s1",
                "messages": [
                    {
                        "id": "g-1",
                        "timestamp": _iso_from_ms(base_ms + 4_000),
                        "type": "user",
                        "content": "Gemini unchanged turn",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    _set_mtime(gem_path, now - 300)

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    col = AIChatCollector(
        AIChatPaths(
            codex_sessions=codex_dir,
            claude_projects=claude_dir,
            antigravity_brain=ag_dir,
            gemini_cli_dir=gemini_dir,
            enabled_providers={"codex", "claude", "antigravity", "gemini_cli"},
        )
    )

    # Initial sync ingests all 6 files
    rep0 = run_collector(col, sink, cps)
    assert rep0.created == 6
    assert rep0.gaps == {"antigravity": {"malformed_records": 1}}

    # Spy on checkpoint access + json.loads during quiescent tick
    class _SpyCheckpoints:
        def __init__(self, inner: HubCheckpointStore) -> None:
            self.inner = inner
            self.get_all_calls = 0
            self.get_all_stats_calls = 0
            self.get_keys: list[str] = []

        def get_all(self, collector: str) -> dict[str, dict[str, Any]]:
            self.get_all_calls += 1
            return self.inner.get_all(collector)

        def get_all_stats(self, collector: str) -> dict[str, dict[str, Any]]:
            self.get_all_stats_calls += 1
            return self.inner.get_all_stats(collector)

        def get(self, collector: str, source_key: str) -> dict[str, Any] | None:
            self.get_keys.append(source_key)
            return self.inner.get(collector, source_key)

        def put(self, collector: str, source_key: str, **kwargs: Any) -> dict[str, Any]:
            return self.inner.put(collector, source_key, **kwargs)

    spy = _SpyCheckpoints(cps)
    orig_store_loads = store_mod.json.loads
    store_json_loads_calls = 0

    def _counting_loads(*args: Any, **kwargs: Any) -> Any:
        nonlocal store_json_loads_calls
        store_json_loads_calls += 1
        return orig_store_loads(*args, **kwargs)

    monkeypatch.setattr(store_mod.json, "loads", _counting_loads)

    # Tick 1 (quiescent): ZERO get_all(), ZERO get(), ZERO store json.loads(), malformed gap preserved!
    rep1 = col.sync(sink, spy)
    assert rep1.created == 0
    assert rep1.sources_scanned == 6
    assert rep1.sources_unchanged == 6
    assert rep1.gaps == {"antigravity": {"malformed_records": 1}}
    assert rep1.skipped_errors == 1
    assert spy.get_all_stats_calls == 1
    assert spy.get_all_calls == 0
    assert spy.get_keys == []
    assert store_json_loads_calls == 0

    # Tick 2: mutate 1 Codex file + add 1 legacy pre-96ca15f Claude checkpoint (no "boundary").
    # Lazy checkpoints.get() MUST be called ONLY for those 2 keys (not the 5 unchanged files!).
    changed_uid, changed_codex = codex_paths[0]
    with changed_codex.open("a", encoding="utf-8") as fh:
        fh.write(_codex_user_native(changed_uid, "u-live", "New live codex turn", base_ms + 90_000))
    _set_mtime(changed_codex, now)

    claude_legacy = claude_dir / "claude-legacy.jsonl"
    claude_legacy.write_text(
        _jsonl_line(
            {
                "type": "user",
                "uuid": "cu-leg",
                "sessionId": "cl-leg",
                "cwd": "/workspace/demo",
                "timestamp": _iso_from_ms(base_ms - 60_000),
                "message": {"role": "user", "content": "Historical legacy turn"},
            }
        ),
        encoding="utf-8",
    )
    _set_mtime(claude_legacy, now - 1_000)
    st_leg = claude_legacy.stat()
    cps.put(
        "ai_chat",
        f"claude:{claude_legacy}",
        inode=st_leg.st_ino,
        file_size=st_leg.st_size,
        mtime_ns=st_leg.st_mtime_ns,
        byte_offset=st_leg.st_size,
        cursor={"line_no": 1, "state": {"handoff_sessions": [], "turn_index": 1}},
    )

    # Reset counters
    spy.get_all_stats_calls = 0
    spy.get_all_calls = 0
    spy.get_keys.clear()
    store_json_loads_calls = 0

    rep2 = col.sync(sink, spy)
    assert rep2.created == 1  # ONLY the 1 new live Codex turn (zero replay of legacy Claude!)
    assert rep2.legacy_checkpoints_upgraded == 1
    assert rep2.sources_scanned == 7
    assert rep2.sources_unchanged == 6  # 5 unchanged + 1 upgraded in place
    assert spy.get_all_stats_calls == 1
    assert spy.get_all_calls == 0
    assert set(spy.get_keys) == {f"codex:{changed_codex}", f"claude:{claude_legacy}"}

    # Verify upgraded legacy checkpoint now has boundary and next tick hits pure stat fast-path again
    upgraded_cp = cps.get("ai_chat", f"claude:{claude_legacy}")
    assert upgraded_cp is not None
    assert len(upgraded_cp["cursor"].get("boundary", "")) == 64

    spy.get_all_stats_calls = 0
    spy.get_keys.clear()
    store_json_loads_calls = 0
    rep3 = col.sync(sink, spy)
    assert rep3.created == 0
    assert rep3.sources_unchanged == 7
    assert spy.get_all_stats_calls == 1
    assert spy.get_keys == []
    assert store_json_loads_calls == 0

    # Verify budget deferral skips checkpoints.get() for deferred files when budget is exhausted
    claude_legacy_2 = claude_dir / "claude-legacy-2.jsonl"
    claude_legacy_3 = claude_dir / "claude-legacy-3.jsonl"
    for idx, leg_path in enumerate((claude_legacy_2, claude_legacy_3), start=2):
        leg_path.write_text(
            _jsonl_line(
                {
                    "type": "user",
                    "uuid": f"cu-leg-{idx}",
                    "sessionId": f"cl-leg-{idx}",
                    "cwd": "/workspace/demo",
                    "timestamp": _iso_from_ms(base_ms - idx * 60_000),
                    "message": {"role": "user", "content": f"Historical legacy {idx}"},
                }
            ),
            encoding="utf-8",
        )
        _set_mtime(leg_path, now - idx * 1_000)
        st_l = leg_path.stat()
        cps.put(
            "ai_chat",
            f"claude:{leg_path}",
            inode=st_l.st_ino,
            file_size=st_l.st_size,
            mtime_ns=st_l.st_mtime_ns,
            byte_offset=st_l.st_size,
            cursor={"line_no": 1, "state": {"handoff_sessions": [], "turn_index": 1}},
        )

    spy.get_keys.clear()
    rep_budget = col.sync(sink, spy, max_files_per_cycle=1)
    assert rep_budget.legacy_checkpoints_upgraded == 1
    assert rep_budget.budget_deferred == 1
    assert rep_budget.sources_unchanged == 8  # 7 already unchanged + 1 upgraded
    assert spy.get_keys == [f"claude:{claude_legacy_2}"]  # deferred claude_legacy_3 never called get()!

    store.close()


def test_audio_sync_calls_get_all_at_most_once_across_inbox_and_icloud(tmp_path: Path) -> None:
    """AudioCollector.sync() shares one checkpoints.get_all('audio') snapshot across inbox + iCloud dirs."""
    inbox_dir = tmp_path / "inbox"
    icloud_a = tmp_path / "icloud_a"
    icloud_b = tmp_path / "icloud_b"
    day_a = icloud_a / "2026-12-26"
    day_b = icloud_b / "2026-12-26"
    for d in (inbox_dir, day_a, day_b):
        d.mkdir(parents=True)

    # Seed 1 inbox recording + 2 iCloud recordings (across two separate iCloud directories)
    (inbox_dir / "rec-inbox-1.json").write_text(
        json.dumps(
            {
                "id": "rec-inbox-1",
                "startedAt": "2026-12-26T09:00:00Z",
                "endedAt": "2026-12-26T09:01:00Z",
                "transcript": "Inbox recording summary for weekly roadmap.",
                "humanVerified": True,
                "locale": "en-US",
            }
        ),
        encoding="utf-8",
    )
    (day_a / "rec-icloud-a.json").write_text(
        json.dumps(
            {
                "id": "rec-icloud-a",
                "startedAt": "2026-12-26T10:00:00Z",
                "endedAt": "2026-12-26T10:01:00Z",
                "transcript": "iCloud directory A transcript.",
                "humanVerified": True,
                "locale": "en-US",
            }
        ),
        encoding="utf-8",
    )
    (day_b / "rec-icloud-b.json").write_text(
        json.dumps(
            {
                "id": "rec-icloud-b",
                "startedAt": "2026-12-26T11:00:00Z",
                "endedAt": "2026-12-26T11:01:00Z",
                "transcript": "iCloud directory B transcript.",
                "humanVerified": True,
                "locale": "en-US",
            }
        ),
        encoding="utf-8",
    )

    store = HubStore(tmp_path / "hub_audio")
    sink = DirectHubSink(store)
    real_cps = HubCheckpointStore(store)

    class _AudioSpyCheckpoints:
        def __init__(self, inner: HubCheckpointStore) -> None:
            self.inner = inner
            self.get_all_calls = 0
            self.get_calls = 0
            self.put_keys: list[str] = []

        def get_all(self, collector: str) -> dict[str, dict[str, Any]]:
            self.get_all_calls += 1
            return self.inner.get_all(collector)

        def get(self, collector: str, source_key: str) -> dict[str, Any] | None:
            self.get_calls += 1
            return self.inner.get(collector, source_key)

        def put(self, collector: str, source_key: str, **kwargs: Any) -> dict[str, Any]:
            self.put_keys.append(source_key)
            return self.inner.put(collector, source_key, **kwargs)

    spy = _AudioSpyCheckpoints(real_cps)
    col = AudioCollector(
        AudioPaths(
            inbox_dir=inbox_dir,
            icloud_recordings_dirs=(icloud_a, icloud_b),
        ),
        asr_mode="existing_only",
        upgrade_apple_transcripts=False,
    )

    # Pass 1: ingests inbox + BOTH iCloud dirs with AT MOST ONE get_all("audio") call!
    rep1 = col.sync(sink, spy)
    assert rep1.status == "ok"
    assert rep1.created == 3
    assert spy.get_all_calls == 1
    assert spy.get_calls == 0  # dedup_cp_key also served from shared `known` snapshot!
    assert any(k.startswith("inbox:") for k in spy.put_keys)
    assert any(k.startswith(f"icloud:{icloud_a}/") for k in spy.put_keys)
    assert any(k.startswith(f"icloud:{icloud_b}/") for k in spy.put_keys)

    # Pass 2 (quiescent tick): still AT MOST ONE get_all("audio") call, 0 get() calls, all 3 unchanged!
    spy.get_all_calls = 0
    spy.get_calls = 0
    spy.put_keys.clear()
    rep2 = col.sync(sink, spy)
    assert rep2.status == "ok"
    assert rep2.created == 0
    assert rep2.sources_unchanged == 3
    assert spy.get_all_calls == 1
    assert spy.get_calls == 0
    assert spy.put_keys == []

    # Empty inbox + no iCloud dirs => 0 get_all() calls
    empty_inbox = tmp_path / "empty_inbox"
    empty_inbox.mkdir()
    col_empty = AudioCollector(
        AudioPaths(inbox_dir=empty_inbox, icloud_recordings_dirs=()),
        asr_mode="existing_only",
        upgrade_apple_transcripts=False,
    )
    spy.get_all_calls = 0
    col_empty.sync(sink, spy)
    assert spy.get_all_calls == 0

    # Verify in-memory `known` snapshot stays updated across inbox -> iCloud within a single sync()
    observed_in_icloud: dict[str, dict[str, Any]] = {}
    orig_icloud_sync = col._sync_icloud_recordings_dir

    def _capture_icloud_known(*args: Any, **kwargs: Any) -> None:
        loader = kwargs.get("known_loader")
        if callable(loader):
            snap = loader()
            if isinstance(snap, dict):
                observed_in_icloud.update(snap)
        orig_icloud_sync(*args, **kwargs)

    # Drop a brand-new inbox sidecar so inbox writes a new checkpoint BEFORE iCloud runs in the same sync()
    (inbox_dir / "rec-inbox-2.json").write_text(
        json.dumps(
            {
                "id": "rec-inbox-2",
                "startedAt": "2026-12-26T12:00:00Z",
                "endedAt": "2026-12-26T12:01:00Z",
                "transcript": "Second inbox recording written before iCloud scan.",
                "humanVerified": True,
                "locale": "en-US",
            }
        ),
        encoding="utf-8",
    )
    spy.get_all_calls = 0
    col._sync_icloud_recordings_dir = _capture_icloud_known  # type: ignore[method-assign]
    try:
        rep3 = col.sync(sink, spy)
    finally:
        col._sync_icloud_recordings_dir = orig_icloud_sync  # type: ignore[method-assign]
    assert rep3.created == 1
    assert spy.get_all_calls == 1
    assert "inbox:rec-inbox-2.json" in observed_in_icloud
    assert observed_in_icloud["inbox:rec-inbox-2.json"]["cursor"]["recording_id"] == "rec-inbox-2"

    store.close()


def test_ai_chat_standalone_checkpoint_store_and_minimal_backend_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """StandaloneCheckpointStore uses get_all_stats fast-path; minimal get/put-only backend still works."""
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    uid = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
    p = codex_dir / f"rollout-2026-12-26-{uid}.jsonl"
    base_ms = 1_766_730_000_000
    p.write_text(
        _codex_meta_line(uid, base_ms)
        + _codex_user_native(uid, "u-sa", "Standalone fast-path prompt", base_ms + 1_000),
        encoding="utf-8",
    )

    store = HubStore(tmp_path / "hub_sa")
    sink = DirectHubSink(store)
    sa_cps = StandaloneCheckpointStore(tmp_path / "checkpoints.sqlite3")
    col = AIChatCollector(AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}))

    r1 = run_collector(col, sink, sa_cps)
    assert r1.created == 1

    def _forbid_runtime_loads(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("StandaloneCheckpointStore.get_all_stats must not call json.loads")

    with monkeypatch.context() as mp:
        mp.setattr(runtime_mod.json, "loads", _forbid_runtime_loads)
        r2 = run_collector(col, sink, sa_cps)
    assert r2.created == 0
    assert r2.sources_unchanged == 1

    # Minimal CheckpointBackend implementing ONLY get/put (no get_all_stats, no get_all)
    class _MinimalBackend:
        def __init__(self) -> None:
            self.rows: dict[tuple[str, str], dict[str, Any]] = {}

        def get(self, collector: str, source_key: str) -> dict[str, Any] | None:
            return self.rows.get((collector, source_key))

        def put(self, collector: str, source_key: str, **kwargs: Any) -> dict[str, Any]:
            rec = {"collector": collector, "source_key": source_key, **kwargs}
            self.rows[(collector, source_key)] = rec
            return rec

    minimal = _MinimalBackend()
    store2 = HubStore(tmp_path / "hub_min")
    sink2 = DirectHubSink(store2)
    m1 = col.sync(sink2, minimal)
    assert m1.created == 1
    m2 = col.sync(sink2, minimal)
    assert m2.created == 0
    assert m2.sources_unchanged == 1

    store.close()
    store2.close()
