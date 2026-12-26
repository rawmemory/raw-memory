"""Wave 3G-4 shift-left regression tests: AIChatCollector backfill budgets & legacy checkpoints.

Guards against the live production P0 caught in #236:
1. Pre-96ca15f checkpoints lacking `"boundary"` MUST upgrade in place without replaying
   historical files from byte 0 or re-emitting historical Codex tool-call noise.
2. Backlogs MUST obey per-cycle time/byte/file budgets, process newest-first (`mtime DESC`)
   across providers, yield cleanly so sibling collectors in `watch_collectors` are never
   starved, and converge monotonically to 100% completion across subsequent ticks.
3. Single giant files (exceeding byte/time budget, including multi-batch >5,000-line JSONL
   files with malformed lines) MUST always make forward progress and never deadlock.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat import collector as collector_mod
from context_collectors.runtime import (
    DirectHubSink,
    HubCheckpointStore,
    SyncReport,
    run_collector,
    watch_collectors,
)
from context_hub.store import HubStore


def _codex_rollout_with_tool_calls(uid: str, prompt: str, *, pad_chars: int = 0) -> str:
    pad = (" " + ("x" * pad_chars)) if pad_chars > 0 else ""
    rows = [
        {
            "timestamp": "2026-12-20T09:00:00Z",
            "type": "session_meta",
            "payload": {"id": uid, "cwd": "/workspace/demo-repo", "source": "cli"},
        },
        {
            "timestamp": "2026-12-20T09:00:01Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": uid,
                "item": {
                    "id": f"msg-u-{uid[-6:]}",
                    "type": "UserMessage",
                    "content": [{"type": "text", "text": f"{prompt}{pad}"}],
                },
            },
        },
        {
            "timestamp": "2026-12-20T09:00:02Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "id": f"fc_{uid[-6:]}",
                "call_id": f"call_fc_{uid[-6:]}",
                "name": "exec_command",
                "arguments": json.dumps({"cmd": "pytest -q"}),
            },
        },
        {
            "timestamp": "2026-12-20T09:00:03Z",
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "id": f"fco_{uid[-6:]}",
                "call_id": f"call_fc_{uid[-6:]}",
                "output": "12 passed in 0.42s",
            },
        },
        {
            "timestamp": "2026-12-20T09:00:04Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "id": f"ctc_{uid[-6:]}",
                "call_id": f"call_ctc_{uid[-6:]}",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** Update File: app.py\n+pass\n*** End Patch",
            },
        },
        {
            "timestamp": "2026-12-20T09:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "id": f"ctco_{uid[-6:]}",
                "call_id": f"call_ctc_{uid[-6:]}",
                "output": "Success. Updated app.py",
            },
        },
    ]
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def _codex_single_turn_rollout(uid: str, prompt: str, *, pad_chars: int = 0) -> str:
    pad = (" " + ("p" * pad_chars)) if pad_chars > 0 else ""
    rows = [
        {
            "timestamp": "2026-12-20T09:00:00Z",
            "type": "session_meta",
            "payload": {"id": uid, "cwd": "/workspace/demo-repo", "source": "cli"},
        },
        {
            "timestamp": "2026-12-20T09:00:01Z",
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": uid,
                "item": {
                    "id": f"u-{uid[-6:]}",
                    "type": "UserMessage",
                    "content": [{"type": "text", "text": f"{prompt}{pad}"}],
                },
            },
        },
    ]
    return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def _claude_session_line(sid: str, mid: str, text: str, *, pad_chars: int = 0) -> str:
    pad = (" " + ("c" * pad_chars)) if pad_chars > 0 else ""
    return (
        json.dumps(
            {
                "type": "user",
                "uuid": mid,
                "sessionId": sid,
                "cwd": "/workspace/claude-repo",
                "timestamp": "2026-12-20T10:00:00Z",
                "message": {"role": "user", "content": f"{text}{pad}"},
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _antigravity_turn_line(step_idx: int, text: str, *, pad_chars: int = 0) -> str:
    pad = (" " + ("a" * pad_chars)) if pad_chars > 0 else ""
    return (
        json.dumps(
            {
                "step_index": step_idx,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-20T11:00:00Z",
                "content": f"<USER_REQUEST>{text}{pad}</USER_REQUEST>",
            },
            ensure_ascii=False,
        )
        + "\n"
    )


def _set_mtime(path: Path, epoch_seconds: float) -> None:
    ns = int(epoch_seconds * 1_000_000_000)
    os.utime(path, ns=(ns, ns))


def test_legacy_checkpoints_upgrade_in_place_without_byte0_replay_or_tool_call_bloat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """65 legacy checkpoints (55 Codex with tool calls + 10 Claude) upgrade in place with 0 replay."""
    codex_dir = tmp_path / "codex"
    claude_dir = tmp_path / "claude"
    codex_dir.mkdir()
    claude_dir.mkdir()

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    base_ts = time.time() - 86_400 * 30
    codex_files: list[tuple[str, Path]] = []
    for i in range(55):
        uid = f"11111111-2222-4333-8444-{i:012d}"
        path = codex_dir / f"rollout-2026-12-01-{uid}.jsonl"
        path.write_text(
            _codex_rollout_with_tool_calls(uid, f"historical codex prompt {i}"),
            encoding="utf-8",
        )
        _set_mtime(path, base_ts + i * 60)
        st = path.stat()
        # Pre-96ca15f legacy checkpoint: NO "boundary" key in cursor!
        cps.put(
            "ai_chat",
            f"codex:{path}",
            inode=st.st_ino,
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            byte_offset=st.st_size,
            cursor={
                "state": {
                    "format_version": 1,
                    "session_id": uid,
                    "cwd": "/workspace/demo-repo",
                    "origin": "user",
                    "own": True,
                    "line_no": 6,
                    "turn_index": 1,
                    "handoff_turn": False,
                    "task_boundaries": False,
                    "wire_modes": {"user": "native"},
                    "seen_turns": {},
                    "tool_calls_by_id": {},
                }
            },
        )
        codex_files.append((uid, path))

    claude_files: list[Path] = []
    for i in range(10):
        path = claude_dir / f"claude-legacy-{i:02d}.jsonl"
        path.write_text(
            _claude_session_line(f"cl-sess-{i}", f"cl-u-{i}", f"historical claude prompt {i}"),
            encoding="utf-8",
        )
        _set_mtime(path, base_ts + (100 + i) * 60)
        st = path.stat()
        cps.put(
            "ai_chat",
            f"claude:{path}",
            inode=st.st_ino,
            file_size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            byte_offset=st.st_size,
            cursor={"line_no": 1, "state": {"handoff_sessions": [], "turn_index": 1}},
        )
        claude_files.append(path)

    codex_parse_calls = 0
    claude_parse_calls = 0
    orig_codex = collector_mod.parse_codex_file
    orig_claude = collector_mod.parse_claude_code_records

    def _spy_codex(*args: Any, **kwargs: Any):
        nonlocal codex_parse_calls
        codex_parse_calls += 1
        return orig_codex(*args, **kwargs)

    def _spy_claude(*args: Any, **kwargs: Any):
        nonlocal claude_parse_calls
        claude_parse_calls += 1
        return orig_claude(*args, **kwargs)

    monkeypatch.setattr(collector_mod, "parse_codex_file", _spy_codex)
    monkeypatch.setattr(collector_mod, "parse_claude_code_records", _spy_claude)

    col = AIChatCollector(
        AIChatPaths(
            codex_sessions=codex_dir,
            claude_projects=claude_dir,
            enabled_providers={"codex", "claude"},
        )
    )

    # Tick 1: all 65 legacy checkpoints upgrade in place with ZERO full parses & ZERO emitted rows!
    rep1 = run_collector(col, sink, cps)
    assert rep1.status == "ok"
    assert not rep1.to_dict()["has_gaps"]
    assert rep1.created == 0
    assert rep1.events_emitted == 0
    assert rep1.legacy_checkpoints_upgraded == 65
    assert rep1.sources_unchanged == 65
    assert rep1.sources_scanned == 65
    assert codex_parse_calls == 0
    assert claude_parse_calls == 0
    assert store.list_raw(sources=["ai_chat"], limit=100, agent=True) == []

    # Verify every checkpoint now has a verified SHA-256 boundary and preserved its original offset.
    for _uid, path in codex_files:
        cp = cps.get("ai_chat", f"codex:{path}")
        assert cp is not None
        assert len(cp["cursor"].get("boundary", "")) == 64
        assert cp["byte_offset"] == path.stat().st_size
    for path in claude_files:
        cp = cps.get("ai_chat", f"claude:{path}")
        assert cp is not None
        assert len(cp["cursor"].get("boundary", "")) == 64
        assert cp["byte_offset"] == path.stat().st_size

    # Tick 2: quiescent run hits pure O(1) memory stat skips (0 bytes processed, 0 upgrades).
    rep2 = run_collector(col, sink, cps)
    assert rep2.created == 0
    assert rep2.legacy_checkpoints_upgraded == 0
    assert rep2.bytes_processed == 0
    assert rep2.sources_unchanged == 65
    assert codex_parse_calls == 0 and claude_parse_calls == 0

    # Pre-REC-191 empty-cursor `{}` checkpoint + empty 0-byte legacy file also upgrade cleanly
    # without replay and obey max_files_per_cycle if bounded!
    empty_uid = "99999999-8888-4777-8666-000000000001"
    pre_rec191_path = codex_dir / f"rollout-2026-11-01-{empty_uid}.jsonl"
    pre_rec191_path.write_text(
        _codex_rollout_with_tool_calls(empty_uid, "pre-rec191 historical turn"),
        encoding="utf-8",
    )
    _set_mtime(pre_rec191_path, base_ts - 600)
    st_pre = pre_rec191_path.stat()
    cps.put(
        "ai_chat",
        f"codex:{pre_rec191_path}",
        inode=st_pre.st_ino,
        file_size=st_pre.st_size,
        mtime_ns=st_pre.st_mtime_ns,
        byte_offset=st_pre.st_size,
        cursor={},
    )
    zero_path = claude_dir / "claude-empty-legacy.jsonl"
    zero_path.write_text("", encoding="utf-8")
    _set_mtime(zero_path, base_ts - 1200)
    st_zero = zero_path.stat()
    cps.put(
        "ai_chat",
        f"claude:{zero_path}",
        inode=st_zero.st_ino,
        file_size=0,
        mtime_ns=st_zero.st_mtime_ns,
        byte_offset=0,
        cursor={"line_no": 0, "state": {}},
    )
    rep_pre1 = col.sync(sink, cps, max_files_per_cycle=1)
    assert rep_pre1.created == 0
    assert rep_pre1.legacy_checkpoints_upgraded == 1
    assert rep_pre1.budget_deferred == 1
    assert codex_parse_calls == 0 and claude_parse_calls == 0
    rep_pre2 = col.sync(sink, cps, max_files_per_cycle=1)
    assert rep_pre2.created == 0
    assert rep_pre2.legacy_checkpoints_upgraded == 1
    assert rep_pre2.budget_deferred == 0
    assert codex_parse_calls == 0 and claude_parse_calls == 0
    assert cps.get("ai_chat", f"claude:{zero_path}")["cursor"]["boundary"] == ""

    # Live-append integrity: appending 1 new turn to an upgraded Codex file resumes incrementally
    # from byte_offset without replaying the 4 historical fc_/fco_/ctc_/ctco_ tool rows!
    append_uid, append_path = codex_files[0]
    with append_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "timestamp": "2026-12-26T12:00:00Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "item_completed",
                        "thread_id": append_uid,
                        "item": {
                            "id": "live-new-turn",
                            "type": "UserMessage",
                            "content": [{"type": "text", "text": "Fresh live turn after upgrade"}],
                        },
                    },
                }
            )
            + "\n"
        )
    _set_mtime(append_path, time.time())
    rep_append = run_collector(col, sink, cps)
    assert rep_append.created == 1
    assert codex_parse_calls == 1
    rows_after_append = store.list_raw(sources=["ai_chat"], limit=50, agent=True)
    assert [r["body_text"] for r in rows_after_append] == ["Fresh live turn after upgrade"]

    # Live-rewrite integrity: overwriting an upgraded Codex file AND an upgraded Claude file
    # in place (same inode, larger size) MUST be detected by the upgraded boundary hash!
    rewrite_uid, rewrite_codex = codex_files[1]
    old_codex_st = rewrite_codex.stat()
    rewrite_codex.write_text(
        _codex_single_turn_rollout(rewrite_uid, "Rewritten codex replacement", pad_chars=600)
        + json.dumps(
            {
                "timestamp": "2026-12-26T12:05:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "thread_id": rewrite_uid,
                    "item": {
                        "id": "rw-2",
                        "type": "AgentMessage",
                        "content": [{"type": "text", "text": "Replacement assistant answer"}],
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assert rewrite_codex.stat().st_ino == old_codex_st.st_ino
    assert rewrite_codex.stat().st_size > old_codex_st.st_size

    rewrite_claude = claude_files[0]
    old_claude_st = rewrite_claude.stat()
    rewrite_claude.write_text(
        _claude_session_line("cl-rw", "cl-rw-1", "Rewritten claude turn 1", pad_chars=200)
        + _claude_session_line("cl-rw", "cl-rw-2", "Rewritten claude turn 2", pad_chars=200),
        encoding="utf-8",
    )
    assert rewrite_claude.stat().st_ino == old_claude_st.st_ino
    assert rewrite_claude.stat().st_size > old_claude_st.st_size

    rep_rewrite = run_collector(col, sink, cps)
    assert rep_rewrite.created == 4  # 2 rewritten codex turns + 2 rewritten claude turns
    bodies = {r["body_text"] for r in store.list_raw(sources=["ai_chat"], limit=50, agent=True)}
    assert any("Rewritten codex replacement" in b for b in bodies)
    assert "Replacement assistant answer" in bodies
    assert any("Rewritten claude turn 1" in b for b in bodies)
    assert any("Rewritten claude turn 2" in b for b in bodies)
    store.close()


def test_backlog_obeys_byte_budget_newest_first_and_never_starves_siblings(
    tmp_path: Path,
) -> None:
    """60-file multi-provider backlog obeys byte budget, captures newest-first, and yields cleanly."""
    codex_dir = tmp_path / "codex"
    claude_dir = tmp_path / "claude"
    ag_dir = tmp_path / "ag"
    codex_dir.mkdir()
    claude_dir.mkdir()
    ag_dir.mkdir()

    now = time.time()
    # Create 60 files (~2.2 KB each = ~132 KB total) with strictly unique mtimes across 60 days.
    # Make the 3 NEWEST files span all 3 providers (Claude newest, Antigravity #2, Codex #3).
    expected_order: list[tuple[float, str]] = []

    for i in range(45):
        uid = f"aaaaaaaa-bbbb-4ccc-8ddd-{i:012d}"
        path = codex_dir / f"rollout-{i:03d}-{uid}.jsonl"
        marker = f"CODEX_ITEM_{i:03d}"
        path.write_text(_codex_single_turn_rollout(uid, marker, pad_chars=2000), encoding="utf-8")
        # i=44 is #3 newest overall (now - 180s); older ones descend by 1 day each
        mtime = (now - 180) if i == 44 else (now - (60 - i) * 3600)
        _set_mtime(path, mtime)
        expected_order.append((mtime, marker))

    for i in range(10):
        path = claude_dir / f"claude-{i:03d}.jsonl"
        marker = f"CLAUDE_ITEM_{i:03d}"
        path.write_text(
            _claude_session_line(f"cl-{i:03d}", f"m-{i:03d}", marker, pad_chars=2000),
            encoding="utf-8",
        )
        # i=9 is #1 newest overall (now - 30s)
        mtime = (now - 30) if i == 9 else (now - (25 - i) * 3600)
        _set_mtime(path, mtime)
        expected_order.append((mtime, marker))

    for i in range(5):
        conv_dir = ag_dir / f"conv-{i:03d}" / ".system_generated" / "logs"
        conv_dir.mkdir(parents=True)
        path = conv_dir / "transcript.jsonl"
        marker = f"AG_ITEM_{i:03d}"
        path.write_text(_antigravity_turn_line(0, marker, pad_chars=2000), encoding="utf-8")
        # i=4 is #2 newest overall (now - 90s)
        mtime = (now - 90) if i == 4 else (now - (12 - i) * 3600)
        _set_mtime(path, mtime)
        expected_order.append((mtime, marker))

    expected_order.sort(key=lambda pair: pair[0], reverse=True)
    newest_three = {marker for _, marker in expected_order[:3]}
    assert newest_three == {"CLAUDE_ITEM_009", "AG_ITEM_004", "CODEX_ITEM_044"}
    oldest_ten = {marker for _, marker in expected_order[-10:]}

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    # Budget ~18 KB per cycle -> ~8 files per tick -> needs ~8 ticks for all 60 files.
    ai_col = AIChatCollector(
        AIChatPaths(
            antigravity_brain=ag_dir,
            codex_sessions=codex_dir,
            claude_projects=claude_dir,
            enabled_providers={"antigravity", "codex", "claude"},
        ),
        max_bytes_per_cycle=18_000,
        max_cycle_seconds=20.0,
    )

    sibling_ticks: list[int] = []

    class _SiblingCollector:
        name = "browser"
        source = "browser"

        def doctor(self) -> dict[str, Any]:
            return {"ok": True}

        def sync(self, _sink: Any, _cps: Any) -> SyncReport:
            sibling_ticks.append(len(sibling_ticks) + 1)
            return SyncReport(collector=self.name, source=self.source, status="ok", message="tick")

    sibling = _SiblingCollector()

    # Tick 1 via watch_collectors: ai_chat yields after budget AND sibling runs immediately!
    history1 = watch_collectors([ai_col, sibling], sink, cps, interval_seconds=0.5, max_ticks=1)
    assert len(history1) == 1
    ai_rep1, sib_rep1 = history1[0]
    assert isinstance(ai_rep1, collector_mod.AIChatSyncReport)
    assert ai_rep1.status == "ok"
    assert not ai_rep1.to_dict()["has_gaps"]
    assert 5 <= ai_rep1.created <= 12
    assert ai_rep1.budget_deferred == 60 - ai_rep1.created
    assert sib_rep1.status == "ok"
    assert len(sibling_ticks) == 1

    # Verify collector_status was persisted for BOTH collectors on tick 1.
    statuses = {s["collector"]: s for s in store.list_collector_statuses()}
    assert statuses["ai_chat"]["status"] == "ok"
    assert "deferred=" in (statuses["ai_chat"]["watermark"] or "")
    assert statuses["browser"]["status"] == "ok"

    # Verify the 3 newest multi-provider files were captured on tick 1, while oldest 10 were deferred!
    tick1_bodies = {
        r["body_text"].split()[0]
        for r in store.list_raw(sources=["ai_chat"], limit=100, agent=True)
    }
    assert newest_three.issubset(tick1_bodies)
    assert tick1_bodies.isdisjoint(oldest_ten)

    # Continue running watch_collectors ticks until budget_deferred reaches 0.
    total_ticks = 1
    while total_ticks < 25:
        tick_hist = watch_collectors([ai_col, sibling], sink, cps, interval_seconds=0.5, max_ticks=1)
        total_ticks += 1
        ai_rep = tick_hist[0][0]
        assert isinstance(ai_rep, collector_mod.AIChatSyncReport)
        assert ai_rep.status == "ok"
        assert not ai_rep.to_dict()["has_gaps"]
        if ai_rep.budget_deferred == 0:
            break

    assert 3 <= total_ticks < 25
    assert len(sibling_ticks) == total_ticks

    # Verify 100% convergence with zero data loss and zero duplicates.
    all_rows = store.list_raw(sources=["ai_chat"], limit=200, agent=True)
    assert len(all_rows) == 60
    ingested_markers = {r["body_text"].split()[0] for r in all_rows}
    assert ingested_markers == {marker for _, marker in expected_order}

    # Final quiescent tick does zero I/O work.
    quiescent = run_collector(ai_col, sink, cps)
    assert quiescent.created == 0
    assert quiescent.budget_deferred == 0
    assert quiescent.sources_unchanged == 60
    assert quiescent.bytes_processed == 0
    store.close()


def test_backlog_obeys_max_cycle_seconds_time_budget_and_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Synthetic monotonic clock proves max_cycle_seconds cleanly bounds each tick until convergence."""
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    now = time.time()
    for i in range(15):
        uid = f"22222222-3333-4444-8555-{i:012d}"
        path = codex_dir / f"rollout-{i:02d}-{uid}.jsonl"
        path.write_text(_codex_single_turn_rollout(uid, f"time-budget-{i:02d}"), encoding="utf-8")
        _set_mtime(path, now - (15 - i) * 60)

    fake_clock = {"t": 100.0}
    orig_parse = collector_mod.parse_codex_file

    def _slow_parse(*args: Any, **kwargs: Any):
        fake_clock["t"] += 0.4
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(collector_mod.time, "monotonic", lambda: fake_clock["t"])
    monkeypatch.setattr(collector_mod, "parse_codex_file", _slow_parse)

    store = HubStore(tmp_path / "hub")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    col = AIChatCollector(
        AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
        max_cycle_seconds=1.0,
        max_bytes_per_cycle=None,
    )

    rep1 = run_collector(col, sink, cps)
    assert rep1.status == "ok"
    assert rep1.created == 3  # 3 * 0.4s = 1.2s >= 1.0s
    assert rep1.budget_deferred == 12
    # Newest 3 files were processed first
    tick1_texts = {r["body_text"] for r in store.list_raw(sources=["ai_chat"], limit=50, agent=True)}
    assert tick1_texts == {"time-budget-14", "time-budget-13", "time-budget-12"}

    ticks = 1
    while ticks < 10:
        rep = run_collector(col, sink, cps)
        ticks += 1
        if rep.budget_deferred == 0:
            break

    assert ticks == 5  # 15 files / 3 per tick = 5 ticks exact
    assert len(store.list_raw(sources=["ai_chat"], limit=50, agent=True)) == 15
    store.close()


def test_giant_single_file_always_makes_forward_progress_never_deadlocks(tmp_path: Path) -> None:
    """Single file exceeding byte/time budget still makes forward progress (Codex & multi-batch JSONL)."""
    # 1. Giant Codex file larger than max_bytes_per_cycle=2048 + max_cycle_seconds=0.0
    codex_dir = tmp_path / "codex_big"
    codex_dir.mkdir()
    now = time.time()
    big_uid = "33333333-4444-4555-8666-000000000001"
    small_uid = "33333333-4444-4555-8666-000000000002"
    big_path = codex_dir / f"rollout-{big_uid}.jsonl"
    small_path = codex_dir / f"rollout-{small_uid}.jsonl"
    big_path.write_text(
        _codex_single_turn_rollout(big_uid, "giant codex turn", pad_chars=50_000),
        encoding="utf-8",
    )
    small_path.write_text(
        _codex_single_turn_rollout(small_uid, "older codex turn"),
        encoding="utf-8",
    )
    _set_mtime(big_path, now)
    _set_mtime(small_path, now - 600)
    assert big_path.stat().st_size > 50_000

    store = HubStore(tmp_path / "hub_big")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    col_codex = AIChatCollector(
        AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
        max_bytes_per_cycle=2048,
        max_cycle_seconds=0.0,
    )

    # Tick 1 MUST process giant newest file (never deadlock on budget!) and defer older file.
    rep1 = run_collector(col_codex, sink, cps)
    assert rep1.status == "ok"
    assert rep1.created == 1
    assert rep1.budget_deferred == 1
    assert rep1.bytes_processed >= 50_000

    # Tick 2 skips already-checkpointed giant file and processes the remaining older file.
    rep2 = run_collector(col_codex, sink, cps)
    assert rep2.status == "ok"
    assert rep2.created == 1
    assert rep2.sources_unchanged == 1
    assert rep2.budget_deferred == 0
    store.close()

    # 2. Multi-batch >5,000-line JSONL file WITH a malformed line in batch 1 pauses cleanly
    # mid-file on byte budget, resumes at batch 2 without resetting to byte 0, and completes!
    ag_dir = tmp_path / "ag_big"
    transcript = ag_dir / "giant-conv" / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    lines = [_antigravity_turn_line(0, "start giant turn")]
    lines.append("{corrupt-json-line\n")
    for idx in range(1, 5200):
        lines.append(
            json.dumps(
                {
                    "step_index": idx,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-20T11:00:01Z",
                    "content": "filler noise payload",
                }
            )
            + "\n"
        )
    lines.append(_antigravity_turn_line(5200, "final giant turn"))
    transcript.write_text("".join(lines), encoding="utf-8")

    store_ag = HubStore(tmp_path / "hub_ag_big")
    sink_ag = DirectHubSink(store_ag)
    cps_ag = HubCheckpointStore(store_ag)
    col_ag = AIChatCollector(
        AIChatPaths(antigravity_brain=ag_dir, enabled_providers={"antigravity"}),
        max_bytes_per_cycle=4096,
        max_cycle_seconds=20.0,
    )

    ag_rep1 = run_collector(col_ag, sink_ag, cps_ag)
    assert ag_rep1.created == 1
    assert ag_rep1.budget_deferred == 1
    cp_mid = cps_ag.get("ai_chat", f"antigravity:{transcript}")
    assert cp_mid is not None
    assert 0 < cp_mid["byte_offset"] < transcript.stat().st_size
    assert cp_mid["cursor"].get("budget_paused") is True

    # Tick 2 resumes from cp_mid["byte_offset"] (does NOT loop back to byte 0 despite malformed line!)
    ag_rep2 = run_collector(col_ag, sink_ag, cps_ag)
    assert ag_rep2.created == 1
    assert ag_rep2.existing == 0
    assert ag_rep2.budget_deferred == 0
    assert ag_rep2.gaps == {"antigravity": {"malformed_records": 1}}
    cp_end = cps_ag.get("ai_chat", f"antigravity:{transcript}")
    assert cp_end is not None
    assert cp_end["byte_offset"] == transcript.stat().st_size
    assert "budget_paused" not in cp_end["cursor"]

    # Tick 3 is quiescent O(1) unchanged.
    ag_rep3 = run_collector(col_ag, sink_ag, cps_ag)
    assert ag_rep3.created == 0
    assert ag_rep3.sources_unchanged == 1
    assert {r["body_text"] for r in store_ag.list_raw(sources=["ai_chat"], agent=True)} == {
        "start giant turn",
        "final giant turn",
    }
    store_ag.close()


def test_budget_env_overrides_sync_overrides_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Budget defaults, env overrides, per-call sync overrides, doctor(), and input validation."""
    monkeypatch.delenv("CONTEXT_AI_CHAT_MAX_CYCLE_SECONDS", raising=False)
    monkeypatch.delenv("CONTEXT_AI_CHAT_MAX_BYTES_PER_CYCLE", raising=False)
    monkeypatch.delenv("CONTEXT_AI_CHAT_MAX_FILES_PER_CYCLE", raising=False)

    col_default = AIChatCollector(AIChatPaths(enabled_providers=set()))
    assert col_default.max_cycle_seconds == collector_mod.DEFAULT_MAX_CYCLE_SECONDS == 20.0
    assert col_default.max_bytes_per_cycle == collector_mod.DEFAULT_MAX_BYTES_PER_CYCLE == 64 * 1024 * 1024
    assert col_default.max_files_per_cycle is None
    doc = col_default.doctor()
    assert doc["filters"] == {"since_days": None, "max_files_per_provider": None}
    assert doc["budget"] == {
        "max_cycle_seconds": 20.0,
        "max_bytes_per_cycle": 64 * 1024 * 1024,
        "max_files_per_cycle": None,
    }

    # Env overrides (including "unlimited" -> None and malformed fallback to default)
    monkeypatch.setenv("CONTEXT_AI_CHAT_MAX_CYCLE_SECONDS", "7.5")
    monkeypatch.setenv("CONTEXT_AI_CHAT_MAX_BYTES_PER_CYCLE", "unlimited")
    monkeypatch.setenv("CONTEXT_AI_CHAT_MAX_FILES_PER_CYCLE", "12")
    col_env = AIChatCollector(AIChatPaths(enabled_providers=set()))
    assert col_env.max_cycle_seconds == 7.5
    assert col_env.max_bytes_per_cycle is None
    assert col_env.max_files_per_cycle == 12

    monkeypatch.setenv("CONTEXT_AI_CHAT_MAX_CYCLE_SECONDS", "not-a-number")
    monkeypatch.setenv("CONTEXT_AI_CHAT_MAX_BYTES_PER_CYCLE", "-5")
    col_fallback = AIChatCollector(AIChatPaths(enabled_providers=set()))
    assert col_fallback.max_cycle_seconds == 20.0
    assert col_fallback.max_bytes_per_cycle == 64 * 1024 * 1024

    # Invalid explicit constructor arguments fail fast
    with pytest.raises(ValueError, match="max_cycle_seconds"):
        AIChatCollector(AIChatPaths(enabled_providers=set()), max_cycle_seconds=-1.0)
    with pytest.raises(ValueError, match="max_cycle_seconds"):
        AIChatCollector(AIChatPaths(enabled_providers=set()), max_cycle_seconds=float("nan"))
    with pytest.raises(ValueError, match="max_bytes_per_cycle"):
        AIChatCollector(AIChatPaths(enabled_providers=set()), max_bytes_per_cycle=-1)
    with pytest.raises(ValueError, match="max_files_per_cycle"):
        AIChatCollector(AIChatPaths(enabled_providers=set()), max_files_per_cycle=-1)

    # Per-call sync() override caps work without mutating instance defaults
    codex_dir = tmp_path / "codex_ov"
    codex_dir.mkdir()
    now = time.time()
    for i in range(5):
        uid = f"44444444-5555-4666-8777-{i:012d}"
        p = codex_dir / f"rollout-{i}-{uid}.jsonl"
        p.write_text(_codex_single_turn_rollout(uid, f"ov-{i}"), encoding="utf-8")
        _set_mtime(p, now - i * 60)

    store = HubStore(tmp_path / "hub_ov")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)
    col = AIChatCollector(
        AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
        max_cycle_seconds=20.0,
        max_bytes_per_cycle=64 * 1024 * 1024,
        max_files_per_cycle=None,
    )
    r1 = col.sync(sink, cps, max_files_per_cycle=2)
    assert r1.created == 2
    assert r1.budget_deferred == 3
    assert col.max_files_per_cycle is None
    r2 = col.sync(sink, cps)
    assert r2.created == 3
    assert r2.budget_deferred == 0
    store.close()
