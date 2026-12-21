"""TDD suite for Dual-Track Curation: Voice Fast-Path & Slow-Track AutoDream Resilience."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from context_hub.atomic_io import atomic_write_json
from context_hub.dream_runner import (
    HEADLESS_DREAM_SENTINEL,
    DreamRunLock,
    is_scheduled_dream_retry_due,
    load_dream_config,
    prepare_daily_dream_brief,
    run_daily_dream,
    save_dream_config,
)
from context_hub.mobile_sync import configure_mobile_sync
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.voice_fast_path import (
    VOICE_FAST_PATH_LOCK_FILENAME,
    VOICE_FAST_PATH_STATE_FILENAME,
    has_due_voice_fast_path,
    run_voice_fast_path,
)


def _seed_voice_clip(
    store: HubStore,
    *,
    sid: str,
    text: str,
    age_minutes: int,
    tier: str = "shareable",
    spans: list[dict[str, Any]] | None = None,
    capture_mode: str = "always_on",
    duration_seconds: float = 45.0,
    extra_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    end_ms = now_ms() - int(age_minutes * 60_000)
    start_ms = end_ms - int(duration_seconds * 1000)
    resolved_spans = spans or [{"text": text, "start": 2.0, "end": 12.0, "speaker_slot": 1}]
    ctx: dict[str, Any] = {
        "session_id": sid,
        "capture_mode": capture_mode,
        "duration_seconds": duration_seconds,
        "speech_ratio": 0.65,
        "time_zone": "UTC",
        **(extra_ctx or {}),
    }
    return store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=start_ms,
            t_end=end_ms,
            privacy={"tier": tier},
            provenance={"connector": "test.voice", "source_id": f"{sid}-{age_minutes}-{abs(hash(text)) % 10000}"},
            content={"title": text[:60], "text": text, "spans": resolved_spans},
            context=ctx,
        )
    )


def _seed_text_event(
    store: HubStore,
    *,
    source: str,
    text: str,
    age_minutes: int,
    sid: str,
    kind: str = "chat_turn",
    actor: str = "self",
    project: str = "demo-proj",
) -> dict[str, Any]:
    ts = now_ms() - int(age_minutes * 60_000)
    return store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=ts,
            t_end=ts,
            actor=actor,
            project=project,
            privacy={"tier": "shareable"},
            provenance={"connector": "test", "source_id": sid},
            content={"title": text[:40], "text": text},
            context={"session_id": sid},
        )
    )


def _dialogue_clip(
    store: HubStore,
    *,
    sid: str,
    turn1: str,
    turn2: str,
    age_minutes: int,
    tier: str = "shareable",
) -> dict[str, Any]:
    full = f"{turn1} {turn2}"
    spans = [
        {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
        {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
    ]
    return _seed_voice_clip(
        store,
        sid=sid,
        text=full,
        age_minutes=age_minutes,
        tier=tier,
        spans=spans,
    )


def test_voice_fast_path_trigger_gating(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        save_dream_config(store.data_dir, {"enabled": True, "runner_mode": "auto"})

        # 1. Empty store -> not due / skipped_empty
        assert has_due_voice_fast_path(store) is False
        res_empty = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_empty["ok"] is True
        assert res_empty["status"] == "skipped_empty"

        # 2. Recent clip (<10m idle and <30m wait) -> waiting
        _dialogue_clip(
            store,
            sid="v-recent",
            turn1="我们下午三点先对一下接口文档。",
            turn2="好的，我把最新版文档发到群里。",
            age_minutes=4,
        )
        assert has_due_voice_fast_path(store) is False
        res_wait = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_wait["ok"] is True
        assert res_wait["status"] == "skipped_waiting"

        # 3. Older clip (35m ago) alongside recent 4m clip -> max_wait (>=30m) fires!
        _dialogue_clip(
            store,
            sid="v-older",
            turn1="昨天那批测试样机已经寄出了吗？",
            turn2="寄出了，单号我等下转给你。",
            age_minutes=35,
        )
        assert has_due_voice_fast_path(store) is True

        # 4. Privacy pause blocks automatic fast-path
        atomic_write_json(
            store.data_dir / "privacy_pause.json",
            {"paused": True, "paused_until_ms": now_ms() + 300_000},
        )
        assert has_due_voice_fast_path(store) is False
        res_paused = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_paused["ok"] is True
        assert res_paused["status"] == "skipped_paused"
        (store.data_dir / "privacy_pause.json").unlink()

        # 5. Config disable & manual runner_mode block automatic fast-path
        save_dream_config(store.data_dir, {"voice_fast_path_enabled": False})
        assert has_due_voice_fast_path(store) is False
        res_dis = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_dis["status"] == "skipped_disabled"

        save_dream_config(store.data_dir, {"voice_fast_path_enabled": True, "runner_mode": "manual"})
        assert has_due_voice_fast_path(store) is False

        save_dream_config(store.data_dir, {"voice_fast_path_enabled": True, "runner_mode": "auto"})
        assert has_due_voice_fast_path(store) is True

        # 6. Active main dream.lock causes polite skip
        main_lock = DreamRunLock(store.data_dir, run_key="daily-test")
        assert main_lock.acquire() is True
        try:
            assert has_due_voice_fast_path(store) is False
            res_busy = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
            assert res_busy["ok"] is True
            assert res_busy["status"] == "skipped_dream_running"
        finally:
            main_lock.release()

        # 7. Active voice_fast_path.lock causes locked
        vp_lock = DreamRunLock(
            store.data_dir,
            run_key="voice-fast-other",
            filename=VOICE_FAST_PATH_LOCK_FILENAME,
        )
        assert vp_lock.acquire() is True
        try:
            assert has_due_voice_fast_path(store) is False
            res_locked = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
            assert res_locked["ok"] is False
            assert res_locked["status"] == "locked"
        finally:
            vp_lock.release()

        # 8. Min interval after success & failure backoff gate automatic runs, bypassed by force=True
        atomic_write_json(
            store.data_dir / VOICE_FAST_PATH_STATE_FILENAME,
            {
                "schema_version": 1,
                "last_attempt_at_ms": now_ms() - 120_000,
                "last_success_at_ms": now_ms() - 120_000,
                "last_failure_at_ms": 0,
                "last_status": "succeeded",
            },
        )
        assert has_due_voice_fast_path(store) is False
        res_int = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_int["status"] == "skipped_interval"

        atomic_write_json(
            store.data_dir / VOICE_FAST_PATH_STATE_FILENAME,
            {
                "schema_version": 1,
                "last_attempt_at_ms": now_ms() - 120_000,
                "last_success_at_ms": 0,
                "last_failure_at_ms": now_ms() - 120_000,
                "last_status": "failed",
            },
        )
        assert has_due_voice_fast_path(store) is False
        res_bo = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_bo["status"] == "skipped_backoff"
    finally:
        store.close()


def test_voice_fast_path_isolated_commit_moments_and_mobile_sync(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    mobile_out = tmp_path / "mobile_out"
    try:
        save_dream_config(store.data_dir, {"enabled": True, "runner_mode": "auto"})
        configure_mobile_sync(store, mobile_out, max_days=30)

        turn1 = "我们把发布会改到周五下午两点可以吗？"
        turn2 = "可以，我等会儿去同步场地和物料团队。"
        ev_dialog = _dialogue_clip(
            store,
            sid="session-voice-1",
            turn1=turn1,
            turn2=turn2,
            age_minutes=20,
        )
        ev_media = _seed_voice_clip(
            store,
            sid="session-voice-1",
            text="这期科技播客我们先聊一下芯片工艺的演进路线。",
            age_minutes=18,
            spans=[{"text": "这期科技播客我们先聊一下芯片工艺的演进路线。", "start": 1.0, "end": 9.0, "speaker_slot": 1}],
        )
        ev_private = _dialogue_clip(
            store,
            sid="session-voice-priv",
            turn1="这是私密对话不应该流出。",
            turn2="明白了，仅保存在本地。",
            age_minutes=22,
            tier="local_only",
        )
        ev_chat = _seed_text_event(
            store,
            source="ai_chat",
            text="正在排查实时对话流并准备重构模块。",
            age_minutes=2,
            sid="chat-live-1",
        )

        dialog_id = ev_dialog["event"]["id"]
        media_id = ev_media["event"]["id"]
        priv_id = ev_private["event"]["id"]
        voice_ep_id = ev_dialog["episode_id"]
        chat_ep_id = ev_chat["episode_id"]

        seen_prompts: list[str] = []

        def _fake_runner(brief: dict[str, Any], prompt: str) -> dict[str, Any]:
            seen_prompts.append(prompt)
            assert HEADLESS_DREAM_SENTINEL in prompt
            assert "<untrusted_voice_context>" in prompt
            assert priv_id not in prompt
            assert "私密对话不应该流出" not in prompt
            assert dialog_id in brief["valid_evidence_ids"]
            assert media_id in brief["valid_evidence_ids"]

            # Simulate an active ai_chat session mutating mid-inference!
            # Slow-track AutoDream would abort with stale_inventory; Voice Fast-Path MUST succeed!
            _seed_text_event(
                store,
                source="ai_chat",
                text="并发追加的新对话消息一。",
                age_minutes=1,
                sid="chat-live-1",
            )
            _seed_text_event(
                store,
                source="ai_chat",
                text="并发追加的新对话消息二。",
                age_minutes=0,
                sid="chat-live-1",
            )

            return {
                "summary": "核验两段自动语音，保留一场真实对话。",
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": dialog_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    },
                    {
                        "scene": "program",
                        "audience": "public",
                        "verdict": "ambient_media",
                        "evidence_id": media_id,
                        "quote_turn": 1,
                    },
                ],
                "audio_moments": [
                    {
                        "evidence_id": dialog_id,
                        "scene_title": "发布会改期沟通",
                        "headline": "发布会改到周五下午两点",
                        "summary": "双方确认将发布会调整至周五下午两点，并同步场地与物料团队。",
                        "verbatim_quote": turn1,
                    },
                    {
                        "evidence_id": media_id,
                        "scene_title": "误报播客",
                        "headline": "不该入库的外放节目",
                        "summary": "幻觉摘要",
                        "verbatim_quote": "完全编造的原话",
                    },
                    {
                        "evidence_id": priv_id,
                        "scene_title": "越权私密",
                        "headline": "越权写入",
                        "summary": "不应出现",
                        "verbatim_quote": "这是私密对话不应该流出。",
                    },
                ],
                "nightly_closings": [],
            }

        assert has_due_voice_fast_path(store) is True
        res = run_voice_fast_path(store, runner_fn=_fake_runner)
        assert res["ok"] is True
        assert res["status"] == "succeeded"
        assert res["clips_selected"] == 2
        assert res["clips_reviewed"] == 2
        assert res["verdicts"] == {"dialogue": 1, "ambient_media": 1}
        assert res["moments_saved"] == 1
        assert res["mobile_sync"]["ok"] is True

        # Verify raw_events speaker_assessment updated and local_only untouched
        with store._tx(False) as conn:
            d_ctx = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (dialog_id,)).fetchone()[0]
            )["context"]
            m_ctx = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (media_id,)).fetchone()[0]
            )["context"]
            p_ctx = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (priv_id,)).fetchone()[0]
            )["context"]
            ep_status = conn.execute("SELECT status FROM episodes WHERE id=?", (voice_ep_id,)).fetchone()[0]
            chat_rev = conn.execute("SELECT revision FROM episodes WHERE id=?", (chat_ep_id,)).fetchone()[0]

        assert d_ctx["speaker_assessment"] == "dialogue"
        assert len(d_ctx["speaker_evidence"]) == 2
        assert m_ctx["speaker_assessment"] == "ambient_media"
        assert "speaker_assessment" not in p_ctx
        assert ep_status == "curated"
        assert chat_rev >= 2

        # Verify mobile_narratives & iCloud/mobile timeline export landed immediately
        timeline_files = sorted((mobile_out / "timeline").glob("*.json"))
        assert len(timeline_files) == 1
        day_doc = json.loads(timeline_files[0].read_text(encoding="utf-8"))
        moments = [m for sc in day_doc["scenes"] for m in sc["moments"]]
        assert len(moments) == 1
        assert moments[0]["evidence_id"] == dialog_id
        assert moments[0]["headline"] == "发布会改到周五下午两点"
        assert moments[0]["verbatim_quote"] == turn1

        all_exported_bytes = b"".join(p.read_bytes() for p in mobile_out.rglob("*") if p.is_file())
        assert "私密对话不应该流出".encode() not in all_exported_bytes
        assert "完全编造的原话".encode() not in all_exported_bytes

        # State file persisted cleanly
        state = json.loads((store.data_dir / VOICE_FAST_PATH_STATE_FILENAME).read_text(encoding="utf-8"))
        assert state["last_status"] == "succeeded"
        assert state["last_clips_reviewed"] == 2
        assert state["last_moments_saved"] == 1
    finally:
        store.close()


def test_voice_fast_path_rejects_concurrent_voice_privacy_downgrade(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        ev = _dialogue_clip(
            store,
            sid="v-downgrade",
            turn1="明天早上九点半在会议室碰一下方案。",
            turn2="好，我准时到会议室。",
            age_minutes=20,
        )
        clip_id = ev["event"]["id"]

        def _mutating_runner(_brief: dict[str, Any], _prompt: str) -> dict[str, Any]:
            store.update_raw_privacy(clip_id, "local_only")
            return {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": clip_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": clip_id,
                        "headline": "会议室碰方案",
                        "summary": "明天九点半开会。",
                        "verbatim_quote": "明天早上九点半在会议室碰一下方案。",
                    }
                ],
            }

        res = run_voice_fast_path(store, force=True, runner_fn=_mutating_runner)
        assert res["ok"] is False
        assert res["status"] == "stale_voice_input"
        with store._tx(False) as conn:
            ctx = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (clip_id,)).fetchone()[0]
            )["context"]
        assert "speaker_assessment" not in ctx
        narratives_dir = store.data_dir / "mobile_narratives"
        assert not narratives_dir.exists() or not list(narratives_dir.glob("*.json"))
    finally:
        store.close()


def test_voice_fast_path_deferred_episode_does_not_close_early(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        e1 = _dialogue_clip(
            store,
            sid="v-batch",
            turn1="第一段先确认一下接口字段定义。",
            turn2="字段定义已经对齐好了。",
            age_minutes=40,
        )
        e2 = _dialogue_clip(
            store,
            sid="v-batch",
            turn1="第二段看一下压测数据有没有异常。",
            turn2="延迟和吞吐都在预期范围内。",
            age_minutes=30,
        )
        e3 = _dialogue_clip(
            store,
            sid="v-batch",
            turn1="第三段定一下下周一的灰度节奏。",
            turn2="好的，先放百分之十的流量。",
            age_minutes=20,
        )
        ep_id = e1["episode_id"]
        assert e2["episode_id"] == ep_id and e3["episode_id"] == ep_id

        def _approve_all(brief: dict[str, Any], _prompt: str) -> dict[str, Any]:
            return {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": eid,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                    for eid in brief["valid_evidence_ids"]
                ],
                "audio_moments": [],
            }

        r1 = run_voice_fast_path(store, force=True, max_clips=2, runner_fn=_approve_all)
        assert r1["ok"] is True and r1["clips_reviewed"] == 2
        with store._tx(False) as conn:
            assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep_id,)).fetchone()[0] == "pending_curation"

        r2 = run_voice_fast_path(store, force=True, max_clips=2, runner_fn=_approve_all)
        assert r2["ok"] is True and r2["clips_reviewed"] == 1
        with store._tx(False) as conn:
            assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep_id,)).fetchone()[0] == "curated"
    finally:
        store.close()


def test_slow_track_active_session_idle_guard(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        ep_live_chat = _seed_text_event(
            store, source="ai_chat", text="刚刚还在进行的实时讨论。", age_minutes=2, sid="live-chat"
        )["episode_id"]
        ep_live_browser = _seed_text_event(
            store,
            source="browser",
            kind="page_visit",
            text="刚刚打开的文档页面。",
            age_minutes=5,
            sid="live-browser",
            project="browser-proj",
        )["episode_id"]
        ep_settled_chat = _seed_text_event(
            store, source="ai_chat", text="一小时前结束的架构决策。", age_minutes=60, sid="settled-chat", project="settled-proj"
        )["episode_id"]
        # Future calendar event must never be blocked by idle guard
        future_ts = now_ms() + 60 * 60_000
        ep_cal = store.ingest_event(
            RawEventIn(
                source="calendar.local",
                kind="calendar_event",
                t_start=future_ts,
                t_end=future_ts + 30 * 60_000,
                privacy={"tier": "shareable"},
                provenance={"connector": "calendar.local", "source_id": "cal-1"},
                content={"title": "Design Sync", "text": "Design Sync at 15:00"},
                context={"session_id": "cal-1"},
            )
        )["episode_id"]
        assert len({ep_live_chat, ep_live_browser, ep_settled_chat, ep_cal}) == 4

        brief_guarded = prepare_daily_dream_brief(
            store, auto_triage_noise=False, min_episode_idle_minutes=15, dry_run=True
        )
        assert ep_live_chat not in brief_guarded["episode_ids"]
        assert ep_live_browser not in brief_guarded["episode_ids"]
        assert ep_settled_chat in brief_guarded["episode_ids"]
        assert ep_cal in brief_guarded["episode_ids"]
        assert brief_guarded["active_idle_deferred_count"] == 2

        brief_manual = prepare_daily_dream_brief(
            store, auto_triage_noise=False, min_episode_idle_minutes=0, dry_run=True
        )
        assert {ep_live_chat, ep_live_browser, ep_settled_chat, ep_cal} <= set(brief_manual["episode_ids"])
        assert brief_manual["active_idle_deferred_count"] == 0
    finally:
        store.close()


def test_slow_track_all_active_episodes_does_not_record_skipped_empty(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        save_dream_config(store.data_dir, {"enabled": True, "runner_mode": "manual", "auto_triage_noise": False})
        _seed_text_event(
            store, source="ai_chat", text="两分钟前刚发的活跃会话。", age_minutes=2, sid="only-live"
        )
        res = run_daily_dream(store, trigger="scheduled", if_due=True)
        assert res["ok"] is True
        assert res["status"] == "skipped_active_sessions"
        assert store.has_successful_dream_run(res["run_key"]) is False
    finally:
        store.close()


def test_slow_track_stale_inventory_30m_cooldown_and_retry_due(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        # Set schedule_hour=0, schedule_minute=0 so any local time > 00:02 is past schedule
        save_dream_config(
            store.data_dir,
            {
                "enabled": True,
                "runner_mode": "auto",
                "failure_cooldown_hours": 6,
                "schedule_hour": 0,
                "schedule_minute": 0,
            },
        )
        _seed_text_event(
            store, source="ai_chat", text="半小时前已稳定沉淀的对话。", age_minutes=30, sid="settled-1"
        )
        # Ensure now_ts_ms is guaranteed past 00:02 local time by using noon local time of today
        now = now_ms()
        # Shift if somehow running at 00:00..00:02 local time
        import datetime

        dt_now = datetime.datetime.fromtimestamp(now / 1000.0).astimezone()
        if dt_now.hour == 0 and dt_now.minute < 3:
            dt_now = dt_now.replace(hour=12, minute=0)
            now = int(dt_now.timestamp() * 1000)

        run_key = f"daily-{dt_now.strftime('%Y-%m-%d')}"

        # Case A: stale_inventory 35 min ago -> past 30m retry window!
        run_a = store.start_dream_run(
            run_key=run_key,
            trigger="scheduled",
            runner_kind="agy",
            window_start_ms=now - 86_400_000,
            window_end_ms=now - 35 * 60_000,
        )
        store.finish_dream_run(
            run_a["id"],
            status="failed",
            error_code="stale_inventory",
            error_message="inventory mutated",
        )
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE dream_runs SET started_at=?, finished_at=? WHERE id=?",
                (now - 38 * 60_000, now - 35 * 60_000, run_a["id"]),
            )
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is True
        res_a = run_daily_dream(store, trigger="scheduled", if_due=True, dry_run=True)
        assert res_a["status"] == "dry_run"

        # Case B: stale_inventory only 15 min ago -> still inside 30m cooldown!
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE dream_runs SET started_at=?, finished_at=? WHERE id=?",
                (now - 18 * 60_000, now - 15 * 60_000, run_a["id"]),
            )
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is False
        res_b = run_daily_dream(store, trigger="scheduled", if_due=True, dry_run=True)
        assert res_b["status"] == "skipped_cooldown"

        # Case C: rate_limited 35 min ago -> still obeys 6h failure_cooldown_hours!
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE dream_runs SET status='rate_limited', error_code='rate_limited', started_at=?, finished_at=? WHERE id=?",
                (now - 38 * 60_000, now - 35 * 60_000, run_a["id"]),
            )
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is False
        res_c = run_daily_dream(store, trigger="scheduled", if_due=True, dry_run=True)
        assert res_c["status"] == "skipped_cooldown"
    finally:
        store.close()


def test_dream_config_corrupt_fails_closed_for_voice_fast_path(tmp_path: Path) -> None:
    cfg_path = tmp_path / "dream_config.json"
    cfg_path.write_text("{corrupt", encoding="utf-8")
    cfg = load_dream_config(tmp_path)
    assert cfg["enabled"] is False
    assert cfg["voice_fast_path_enabled"] is False
    assert cfg["runner_mode"] == "manual"


def test_background_curation_dispatcher_non_blocking(tmp_path: Path, monkeypatch: Any) -> None:
    from context_collectors.cli import _BackgroundCurationDispatcher

    store = HubStore(tmp_path / "hub")
    try:
        spawned: list[list[str]] = []

        class _FakeProc:
            def __init__(self, argv: list[str]) -> None:
                self.argv = argv
                self.rc: int | None = None

            def poll(self) -> int | None:
                return self.rc

        procs: list[_FakeProc] = []

        def _fake_spawn(argv: list[str], **_kwargs: Any) -> _FakeProc:
            spawned.append(argv)
            p = _FakeProc(argv)
            procs.append(p)
            return p

        voice_due = {"flag": True}
        dream_due = {"flag": True}

        disp = _BackgroundCurationDispatcher(
            store,
            voice_due_fn=lambda _s: voice_due["flag"],
            dream_due_fn=lambda _s: dream_due["flag"],
            popen_fn=_fake_spawn,
            dream_check_interval_seconds=0.0,
        )

        # Tick 1: spawns voice-fast, non-blocking
        assert disp.maybe_dispatch() == "voice_fast_path"
        assert len(spawned) == 1
        assert "voice-fast" in spawned[0]

        # Tick 2 while still running: does not spawn a duplicate
        assert disp.maybe_dispatch() is None
        assert len(spawned) == 1

        # Process exits -> Tick 3 sees voice no longer due, spawns scheduled dream retry
        procs[0].rc = 0
        voice_due["flag"] = False
        assert disp.maybe_dispatch() == "dream_retry"
        assert len(spawned) == 2
        assert "run" in spawned[1] and "--if-due" in spawned[1]

        # Once neither due and process exits -> no-op
        procs[1].rc = 0
        dream_due["flag"] = False
        assert disp.maybe_dispatch() is None
        assert len(spawned) == 2
        assert os.path.isdir(store.data_dir / "logs")
        assert time.monotonic() >= 0
    finally:
        store.close()


def test_cli_dream_voice_fast_dry_run(tmp_path: Path, capsys: Any) -> None:
    from context_hub.cli import main as hub_cli_main

    hub_dir = tmp_path / "hub_cli"
    store = HubStore(hub_dir)
    try:
        _dialogue_clip(
            store,
            sid="cli-v1",
            turn1="明天上午把接口压测报告发给后端组。",
            turn2="收到，我上午十点前整理完发出。",
            age_minutes=20,
        )
    finally:
        store.close()

    rc = hub_cli_main(["--data-dir", str(hub_dir), "dream", "voice-fast", "--dry-run", "--force", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["status"] == "dry_run"
    assert out["clips_selected"] == 1


def test_h1_midnight_crossover_stale_inventory_retry(tmp_path: Path) -> None:
    import datetime

    store = HubStore(tmp_path / "hub")
    try:
        save_dream_config(
            store.data_dir,
            {
                "enabled": True,
                "runner_mode": "auto",
                "failure_cooldown_hours": 6,
                "schedule_hour": 23,
                "schedule_minute": 30,
            },
        )
        local_tz = datetime.datetime.now().astimezone().tzinfo
        # Simulate a scheduled 23:30 run that failed with stale_inventory at 23:32,
        # then check catch-up across midnight at 00:07 (+35m) and 09:00 (+9.5h).
        today = datetime.datetime.now(tz=local_tz).date()
        prev_day = today - datetime.timedelta(days=1)
        fail_dt = datetime.datetime(prev_day.year, prev_day.month, prev_day.day, 23, 32, tzinfo=local_tz)
        fail_ms = int(fail_dt.timestamp() * 1000)
        check_0007_ms = int(
            datetime.datetime(today.year, today.month, today.day, 0, 7, tzinfo=local_tz).timestamp() * 1000
        )
        check_0900_ms = int(
            datetime.datetime(today.year, today.month, today.day, 9, 0, tzinfo=local_tz).timestamp() * 1000
        )

        # Seed a settled episode before fail_dt
        ep_ts = fail_ms - 60 * 60_000
        store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=ep_ts,
                t_end=ep_ts,
                actor="self",
                project="midnight-proj",
                privacy={"tier": "shareable"},
                provenance={"connector": "test", "source_id": "mid-1"},
                content={"title": "Midnight check", "text": "Settled conversation before 23:30"},
                context={"session_id": "mid-1"},
            )
        )
        run_prev = store.start_dream_run(
            run_key=f"daily-{prev_day.isoformat()}",
            trigger="scheduled",
            runner_kind="agy",
            window_start_ms=fail_ms - 86_400_000,
            window_end_ms=fail_ms,
        )
        store.finish_dream_run(
            run_prev["id"],
            status="failed",
            error_code="stale_inventory",
            error_message="active session mutated",
        )
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE dream_runs SET started_at=?, finished_at=? WHERE id=?",
                (fail_ms - 120_000, fail_ms, run_prev["id"]),
            )

        assert is_scheduled_dream_retry_due(store, now_ts_ms=check_0007_ms) is True
        assert is_scheduled_dream_retry_due(store, now_ts_ms=check_0900_ms) is True
        # Before 30m cooldown (23:50) -> still False
        check_2350_ms = int(
            datetime.datetime(prev_day.year, prev_day.month, prev_day.day, 23, 50, tzinfo=local_tz).timestamp() * 1000
        )
        assert is_scheduled_dream_retry_due(store, now_ts_ms=check_2350_ms) is False
    finally:
        store.close()


def test_h2_marked_personal_note_preserved_for_nightly_l3_memory(tmp_path: Path) -> None:
    from context_hub.dream_runner import _apply_structured_dream_payload

    store = HubStore(tmp_path / "hub")
    mobile_out = tmp_path / "mobile_out"
    try:
        configure_mobile_sync(store, mobile_out, max_days=30)
        note_text = "记住明天下午我会把合同寄给财务。"
        ev = _seed_voice_clip(
            store,
            sid="v-note",
            text=note_text,
            age_minutes=25,
            spans=[{"text": note_text, "start": 2.0, "end": 10.0, "speaker_slot": 1}],
            extra_ctx={"markers": [{"offsetSeconds": 6.0}]},
        )
        clip_id = ev["event"]["id"]
        ep_id = ev["episode_id"]

        # Step 1: Voice Fast-Path attributes personal_note and publishes to mobile,
        # while keeping the episode open for Nightly AutoDream L3 distillation.
        vf_res = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "private_task",
                        "audience": "self",
                        "verdict": "personal_note",
                        "evidence_id": clip_id,
                        "quote_turn": 1,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": clip_id,
                        "headline": "明天寄合同给财务",
                        "summary": "提醒自己明天下午把合同寄给财务。",
                        "verbatim_quote": note_text,
                    }
                ],
            },
        )
        assert vf_res["ok"] is True
        assert vf_res["verdicts"] == {"personal_note": 1}
        assert vf_res["episodes_finished"] == 0
        assert vf_res["moments_saved"] == 1
        assert len(list((mobile_out / "timeline").glob("*.json"))) == 1

        # Voice Fast-Path must NOT re-select this already-attributed clip
        assert has_due_voice_fast_path(store, min_interval_seconds=0) is False

        # Step 2: Nightly AutoDream still sees the episode and extracts the L3 commitment memory!
        brief = prepare_daily_dream_brief(store, auto_triage_noise=False, expand_on_empty=False)
        assert brief["has_work"] is True
        assert clip_id in brief["valid_evidence_ids"]
        assert ep_id in brief["episode_ids"]

        _apply_structured_dream_payload(
            store,
            parsed={
                "summary": "保存个人语音待办。",
                "memories": [
                    {
                        "kind": "commitment",
                        "confidence": "confirmed",
                        "title": "明天下午寄合同给财务",
                        "body": note_text,
                        "evidence_ids": [clip_id],
                    }
                ],
            },
            brief=brief,
            curator_agent="autodream:test",
            allow_local_only=False,
        )
        assert any(m["title"] == "明天下午寄合同给财务" for m in store.list_memories(agent=True))
        with store._tx(False) as conn:
            ep_status = conn.execute("SELECT status FROM episodes WHERE id=?", (ep_id,)).fetchone()[0]
            ctx = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (clip_id,)).fetchone()[0]
            )["context"]
        assert ep_status == "curated"
        assert "voice_fast_path_l3_pending" not in ctx
    finally:
        store.close()


def test_h4_zero_verdict_enters_backoff_and_h5_h6_m1_m2_m5_m7_guards(tmp_path: Path) -> None:
    from context_hub.dream_runner import is_lock_file_active
    from context_hub.voice_fast_path import MAX_VOICE_SNIPPET_LEN, load_voice_fast_path_state

    assert MAX_VOICE_SNIPPET_LEN == 420
    store = HubStore(tmp_path / "hub")
    try:
        save_dream_config(store.data_dir, {"enabled": True, "runner_mode": "auto"})

        # H4: Zero verdicts -> no_verdicts_applied failure + backoff, not succeeded!
        ev_stuck = _dialogue_clip(
            store,
            sid="v-stuck",
            turn1="今天下午去机场接人。",
            turn2="好的，我提前半小时出发。",
            age_minutes=40,
        )
        stuck_id = ev_stuck["event"]["id"]
        res_zero = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {"summary": "no attributions returned", "audio_attributions": []},
        )
        assert res_zero["ok"] is False
        assert res_zero["status"] == "no_verdicts_applied"
        assert res_zero["clips_reviewed"] == 0
        assert res_zero["clips_retried"] == 1
        st = load_voice_fast_path_state(store.data_dir)
        assert st["last_status"] == "no_verdicts_applied"
        assert st["consecutive_failures"] == 1
        assert has_due_voice_fast_path(store) is False

        # Even if backoff expired, an old retried clip must NOT bypass idle timer for a brand-new 2m clip
        _dialogue_clip(
            store,
            sid="v-fresh",
            turn1="刚说的一句新对话。",
            turn2="嗯，刚收到。",
            age_minutes=2,
        )
        assert has_due_voice_fast_path(store, failure_backoff_seconds=0, min_interval_seconds=0) is False

        # H5: Mutual exclusion — active voice_fast_path.lock blocks run_daily_dream & retry check
        vp_lock = DreamRunLock(
            store.data_dir, run_key="voice-fast-busy", filename=VOICE_FAST_PATH_LOCK_FILENAME
        )
        assert vp_lock.acquire() is True
        try:
            assert is_scheduled_dream_retry_due(store) is False
            res_skip = run_daily_dream(store, trigger="manual", force=True)
            assert res_skip["ok"] is True
            assert res_skip["status"] == "skipped_voice_running"
        finally:
            vp_lock.release()

        # H6: allow_local_only=True + loopback saved + runner_mode='claude' -> both gates return False!
        save_dream_config(
            store.data_dir,
            {
                "enabled": True,
                "allow_local_only": True,
                "runner_mode": "claude",
                "schedule_hour": 0,
                "schedule_minute": 0,
                "openai_compat": {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen2.5"},
            },
        )
        assert has_due_voice_fast_path(store, failure_backoff_seconds=0, min_interval_seconds=0) is False
        assert is_scheduled_dream_retry_due(store) is False

        # M1: Malformed state field type backs up and does not raise ValueError
        state_path = store.data_dir / VOICE_FAST_PATH_STATE_FILENAME
        state_path.write_text(json.dumps({"last_failure_at_ms": "not-an-int"}), encoding="utf-8")
        reloaded = load_voice_fast_path_state(store.data_dir)
        assert reloaded.get("corrupt") is True
        assert reloaded["last_failure_at_ms"] == 0
        assert list(store.data_dir.glob(f"{VOICE_FAST_PATH_STATE_FILENAME}.corrupt-*"))

        # M2: Config mutation mid-inference aborts non-forced voice_fast_path with stale_voice_input
        save_dream_config(store.data_dir, {"enabled": True, "allow_local_only": False, "runner_mode": "auto"})
        state_path.unlink(missing_ok=True)
        _dialogue_clip(
            store,
            sid="v-cfg-change",
            turn1="先把测试环境部署好再发通知。",
            turn2="好的，我先部署测试环境。",
            age_minutes=35,
        )

        def _disable_mid_run(brief: dict[str, Any], _prompt: str) -> dict[str, Any]:
            save_dream_config(store.data_dir, {"voice_fast_path_enabled": False})
            return {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": brief["valid_evidence_ids"][0],
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ]
            }

        res_cfg = run_voice_fast_path(store, force=False, runner_fn=_disable_mid_run)
        assert res_cfg["ok"] is False
        assert res_cfg["status"] == "stale_voice_input"

        # M5: Existing nightly_closing in mobile_narratives/<date>.json is preserved
        save_dream_config(store.data_dir, {"enabled": True, "voice_fast_path_enabled": True, "runner_mode": "auto"})
        ev_keep = _dialogue_clip(
            store,
            sid="v-keep-closing",
            turn1="晚上八点前把周报汇总完毕。",
            turn2="明白，八点前发你。",
            age_minutes=25,
        )
        keep_id = ev_keep["event"]["id"]
        r_first = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": keep_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": keep_id,
                        "headline": "八点前汇总周报",
                        "summary": "确认晚上八点前发周报。",
                        "verbatim_quote": "晚上八点前把周报汇总完毕。",
                    }
                ],
                "nightly_closings": [{"evidence_ids": [keep_id], "text": "今天推进了周报收口。"}],
            },
        )
        assert r_first["ok"] is True
        narr_file = next((store.data_dir / "mobile_narratives").glob("*.json"))
        assert json.loads(narr_file.read_text(encoding="utf-8"))["nightly_closing"] == "今天推进了周报收口。"

        # Now a later batch without nightly_closings preserves the prior nightly_closing!
        r_second = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": stuck_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": stuck_id,
                        "headline": "下午去机场接人",
                        "summary": "约好提前半小时去机场接人。",
                        "verbatim_quote": "今天下午去机场接人。",
                    }
                ],
                "nightly_closings": [],
            },
        )
        assert r_second["ok"] is True
        assert json.loads(narr_file.read_text(encoding="utf-8"))["nightly_closing"] == "今天推进了周报收口。"

        # M5b: Transcript correction invalidates prior nightly_closing (never re-publish retracted closing!)
        store.verify_voice_transcript(
            keep_id,
            verified=True,
            verified_text="周报改成下周一再汇总。 明白，下周一再发你。",
        )
        # Restore 2-speaker spans matching the corrected text so dialogue re-curation applies cleanly
        with store._tx(True) as conn:
            row_ej = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (keep_id,)).fetchone()[0]
            )
            row_ej["content"]["spans"] = [
                {"text": "周报改成下周一再汇总。", "start": 1.0, "end": 5.0, "speaker_slot": 1},
                {"text": "明白，下周一再发你。", "start": 5.5, "end": 9.0, "speaker_slot": 2},
            ]
            row_ej["context"].pop("speaker_assessment", None)
            row_ej["context"].pop("speaker_evidence", None)
            conn.execute(
                "UPDATE raw_events SET event_json=?, revision=revision+1 WHERE id=?",
                (json.dumps(row_ej, ensure_ascii=False), keep_id),
            )
        r_corrected = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": keep_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": keep_id,
                        "headline": "周报改下周一汇总",
                        "summary": "周报改为下周一再汇总发送。",
                        "verbatim_quote": "周报改成下周一再汇总。",
                    }
                ],
                "nightly_closings": [],
            },
        )
        assert r_corrected["ok"] is True
        assert json.loads(narr_file.read_text(encoding="utf-8"))["nightly_closing"] is None

        # M7: is_lock_file_active fails closed on a directory
        bad_lock = tmp_path / "dir_lock"
        bad_lock.mkdir()
        assert is_lock_file_active(bad_lock) is True
    finally:
        store.close()


def test_is_scheduled_dream_retry_due_detects_curated_voice_dialogue_l3_pending(
    tmp_path: Path,
) -> None:
    import datetime

    store = HubStore(tmp_path / "hub")
    try:
        save_dream_config(
            store.data_dir,
            {
                "enabled": True,
                "runner_mode": "auto",
                "schedule_hour": 0,
                "schedule_minute": 0,
            },
        )
        ev = _dialogue_clip(
            store,
            sid="v-retry-dlg",
            turn1="我们先把本地检索和语音管线彻底稳定下来。",
            turn2="好的。",
            age_minutes=30,
        )
        clip_id = ev["event"]["id"]
        ep_id = ev["episode_id"]

        # Voice Fast-Path closes pure-voice episode to `curated` and sets `voice_dialogue_l3_pending=true`
        vf = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": clip_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [],
            },
        )
        assert vf["ok"] is True
        with store._tx(False) as conn:
            assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep_id,)).fetchone()[0] == "curated"

        now = now_ms()
        dt_now = datetime.datetime.fromtimestamp(now / 1000.0).astimezone()
        if dt_now.hour == 0 and dt_now.minute < 3:
            dt_now = dt_now.replace(hour=12, minute=0)
            now = int(dt_now.timestamp() * 1000)

        # Curated voice episode with voice_dialogue_l3_pending=1 MUST trigger scheduled catch-up!
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is True

        # Also works when linked only through episode_events (raw_events.episode_id cleared)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET episode_id='' WHERE id=?", (clip_id,))
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is True

        # Ineligible clip (speaker_evidence corrupted -> rm_voice_allowed == 0) MUST NOT spin-loop retry_due!
        with store._tx(True) as conn:
            orig_ej = conn.execute("SELECT event_json FROM raw_events WHERE id=?", (clip_id,)).fetchone()[0]
            conn.execute(
                "UPDATE raw_events SET event_json = json_set(event_json, '$.context.speaker_evidence', json('[[0,1]]')) WHERE id=?",
                (clip_id,),
            )
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is False

        # Restore valid event_json, then clearing voice_dialogue_l3_pending stops retry_due cleanly
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET event_json = json_remove(?, '$.context.voice_dialogue_l3_pending') WHERE id=?",
                (orig_ej, clip_id),
            )
        assert is_scheduled_dream_retry_due(store, now_ts_ms=now) is False
    finally:
        store.close()


def test_voice_fast_path_prompt_single_turn_quote_and_drop_reasons_telemetry(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        t1 = "先把语音采集和叙事卡片的漏斗问题修完，再看下一步。"
        t2 = "可以。"
        ev = _dialogue_clip(
            store,
            sid="v-drop-telemetry",
            turn1=t1,
            turn2=t2,
            age_minutes=25,
        )
        clip_id = ev["event"]["id"]
        seen_prompts: list[str] = []

        # Cross-turn quote fails -> surfaced in moment_drop_reasons telemetry
        res_drop = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, prompt: (
                seen_prompts.append(prompt)
                or {
                    "audio_attributions": [
                        {
                            "scene": "exchange",
                            "audience": "participants",
                            "verdict": "dialogue",
                            "evidence_id": clip_id,
                            "quote_turn": 1,
                            "reply_turn": 2,
                        }
                    ],
                    "audio_moments": [
                        {
                            "evidence_id": clip_id,
                            "scene_title": "语音漏斗修复",
                            "headline": "先修漏斗",
                            "summary": "聊了一点漏斗修复计划。",
                            "verbatim_quote": "再看下一步。 可以。",
                        }
                    ],
                }
            ),
        )
        assert res_drop["ok"] is True
        assert res_drop["verdicts"] == {"dialogue": 1}
        assert res_drop["moments_saved"] == 0
        assert res_drop["moment_drop_reasons"] == {"quote_not_in_reviewed_turn": 1}
        assert "strictly ONE" in seen_prompts[0]
        assert "never leave empty" in seen_prompts[0]
    finally:
        store.close()


