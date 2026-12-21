"""Regression tests for voice episode isolation, poisoning detox, attempts migration, and dialogue L3 facts."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from context_hub.dream_runner import (
    _apply_structured_dream_payload,
    _build_planned_episodes_markdown,
    _build_skip_noise_episode_entries,
    _validate_extraction_plan,
    prepare_daily_dream_brief,
)
from context_hub.models import MemoryCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.voice_fast_path import run_voice_fast_path

TURN_1 = "我们刚才对了一下检索方案，决定先把 SQLite WAL 和 FTS5 的分片逻辑拆清楚。"
TURN_2 = "对，分片逻辑拆完之后单机延迟会更稳定。"


@pytest.fixture
def hub(tmp_path: Path):
    store = HubStore(tmp_path / "hub")
    try:
        yield store
    finally:
        store.close()


def _ingest_desktop(
    store: HubStore,
    *,
    source: str = "ai_chat",
    project: str | None = "demo-proj",
    t_start: int,
    device_id: str = "mac-main",
    session_id: str = "sess-desk-1",
    source_id: str = "desk-1",
    text: str = "我们在 demo-proj 里排查主干检索模块的缓存失效问题。",
    episode_id: str | None = None,
) -> dict[str, Any]:
    return store.ingest_event(
        RawEventIn(
            source=source,
            kind="page_visit" if source == "browser" else ("clip" if source == "clipboard" else "chat_turn"),
            t_start=t_start,
            t_end=t_start + 5_000,
            device_id=device_id,
            actor="self",
            project=project,
            episode_id=episode_id,
            privacy={"tier": "shareable"},
            provenance={"connector": f"test/{source}", "source_id": source_id},
            context={"session_id": session_id},
            content={"title": text[:60], "text": text},
        )
    )


def _ingest_dialogue_voice(
    store: HubStore,
    *,
    t_start: int,
    turn1: str = TURN_1,
    turn2: str = TURN_2,
    project: str | None = None,
    device_id: str = "mac-main",
    session_id: str = "voice-sess-1",
    source_id: str = "voice-1",
    episode_id: str | None = None,
    tier: str = "shareable",
) -> dict[str, Any]:
    spans = [
        {"text": turn1, "start": 1.0, "end": 5.0, "speaker_slot": 1},
        {"text": turn2, "start": 5.5, "end": 9.5, "speaker_slot": 2},
    ]
    return store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=t_start,
            t_end=t_start + 10_000,
            device_id=device_id,
            actor="unknown",
            project=project,
            episode_id=episode_id,
            privacy={"tier": tier},
            provenance={"connector": "record-for-agent/icloud-drive", "source_id": source_id},
            context={
                "session_id": session_id,
                "capture_mode": "always_on",
                "source_device": "iphone",
            },
            content={"title": turn1[:60], "text": f"{turn1} {turn2}", "spans": spans},
        )
    )


# ---------------------------------------------------------------------------
# 1. Voice Episode Isolation & Zero Cross-Channel Desktop Project Inference
# ---------------------------------------------------------------------------


def test_voice_never_inherits_desktop_project_and_always_isolates_episode(hub: HubStore) -> None:
    t0 = now_ms() - 40 * 60_000

    # Active ai_chat event on mac-main with project="alpha-core"
    chat_res = _ingest_desktop(
        hub,
        source="ai_chat",
        project="alpha-core",
        t_start=t0,
        device_id="mac-main",
        session_id="shared-sess-id",
        source_id="chat-1",
    )
    # Clipboard within ±10 min on same device STILL inherits project (regression guard)
    clip_res = _ingest_desktop(
        hub,
        source="clipboard",
        project=None,
        t_start=t0 + 60_000,
        device_id="mac-main",
        session_id="clip-sess",
        source_id="clip-1",
        text="Copied stack trace snippet",
    )
    assert clip_res["event"]["project"] == "alpha-core"
    assert clip_res["event"]["context"].get("project_inferred") is True

    # Unattributed voice within 2 min on the SAME device_id & even same session_id:
    # MUST NOT inherit project_inferred and MUST NOT join the ai_chat episode!
    v_unattr = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 120_000,
        project=None,
        device_id="mac-main",
        session_id="shared-sess-id",
        source_id="voice-unattr",
    )
    assert v_unattr["event"].get("project") is None
    assert not v_unattr["event"]["context"].get("project_inferred")
    assert v_unattr["episode_id"] != chat_res["episode_id"]

    # Explicit same-project voice MUST STILL stay in its own primary_source='voice' episode!
    v_proj_1 = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 180_000,
        project="alpha-core",
        device_id="mac-main",
        session_id="voice-rec-1",
        source_id="voice-proj-1",
    )
    v_proj_2 = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 240_000,
        project="alpha-core",
        device_id="mac-main",
        session_id="voice-rec-1",
        source_id="voice-proj-2",
    )
    assert v_proj_1["episode_id"] != chat_res["episode_id"]
    assert v_proj_2["episode_id"] == v_proj_1["episode_id"]

    # A subsequent browser event with the SAME project="alpha-core" MUST NOT merge into the voice episode!
    browser_res = _ingest_desktop(
        hub,
        source="browser",
        project="alpha-core",
        t_start=t0 + 250_000,
        device_id="mac-main",
        session_id="browser-1",
        source_id="browser-1",
        text="Reading SQLite WAL documentation",
    )
    assert browser_res["episode_id"] != v_proj_1["episode_id"]
    assert browser_res["episode_id"] != v_unattr["episode_id"]

    with hub._tx(False) as conn:
        for ep_id in (v_unattr["episode_id"], v_proj_1["episode_id"]):
            src = conn.execute("SELECT primary_source FROM episodes WHERE id=?", (ep_id,)).fetchone()[0]
            assert src == "voice"
        chat_src = conn.execute(
            "SELECT primary_source FROM episodes WHERE id=?", (chat_res["episode_id"],)
        ).fetchone()[0]
        assert chat_src == "ai_chat"


# ---------------------------------------------------------------------------
# 2. Poisoning Detox via split_privacy_tainted_episodes()
# ---------------------------------------------------------------------------


def test_split_privacy_tainted_episodes_rescues_same_project_voice_and_restores_desktop_visibility(
    hub: HubStore,
) -> None:
    t0 = now_ms() - 50 * 60_000
    poisoned_ep = "ep_poisoned_browser_01"

    _ingest_desktop(
        hub,
        source="browser",
        project="raw-memory",
        t_start=t0,
        episode_id=poisoned_ep,
        source_id="browser-clean",
        text="Reading architecture notes for raw-memory indexing.",
    )
    # Force-attach a same-project unreviewed always_on voice event into the browser episode
    swallowed = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 30_000,
        project="raw-memory",
        episode_id=poisoned_ep,
        source_id="voice-swallowed",
    )
    voice_id = swallowed["event"]["id"]

    # Before detox: the browser episode is poisoned by unreviewed voice and hidden from agents!
    assert poisoned_ep not in {e["id"] for e in hub.list_episodes(agent=True)}

    dry = hub.split_privacy_tainted_episodes(dry_run=True)
    assert dry["voice_swallowed_episodes_found"] == 1
    assert dry["rescued_voice_events"] == 1
    assert dry["created_episodes"] == 1
    assert poisoned_ep not in {e["id"] for e in hub.list_episodes(agent=True)}

    stats = hub.split_privacy_tainted_episodes(dry_run=False)
    assert stats["voice_swallowed_episodes_found"] == 1
    assert stats["rescued_voice_events"] == 1
    assert stats["created_episodes"] == 1

    # After detox: desktop episode is immediately visible to agents again!
    visible_ids = {e["id"] for e in hub.list_episodes(agent=True)}
    assert poisoned_ep in visible_ids

    # Rescued voice event lives in its own primary_source='voice' episode
    with hub._tx(False) as conn:
        new_ep_id = conn.execute("SELECT episode_id FROM raw_events WHERE id=?", (voice_id,)).fetchone()[0]
        assert new_ep_id != poisoned_ep
        ep_row = conn.execute(
            "SELECT primary_source, privacy_tier FROM episodes WHERE id=?", (new_ep_id,)
        ).fetchone()
        assert ep_row["primary_source"] == "voice"
        assert ep_row["privacy_tier"] == "shareable"
        still_linked = conn.execute(
            "SELECT 1 FROM episode_events WHERE episode_id=? AND raw_id=?", (poisoned_ep, voice_id)
        ).fetchone()
        assert still_linked is None


# ---------------------------------------------------------------------------
# 3. Verified Dialogue -> Slow-Track Tentative `fact`, Approval, Index Exclusion & Revocation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("revoke_mode", ["local_only", "delete"])
def test_dialogue_l3_pending_flow_approval_index_exclusion_and_revocation(
    hub: HubStore, revoke_mode: str
) -> None:
    t0 = now_ms() - 45 * 60_000
    desk = _ingest_desktop(
        hub,
        source="ai_chat",
        project="search-engine",
        t_start=t0,
        session_id="desk-sess-1",
        source_id="desk-ev-1",
        text="我们把本地检索索引切换到 WAL 模式以减少锁等待。",
    )
    desk_ep = desk["episode_id"]
    desk_ev = desk["event"]["id"]

    dlg = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 60_000,
        turn1=TURN_1,
        turn2=TURN_2,
        session_id="dlg-sess-1",
        source_id="dlg-ev-1",
    )
    dlg_ev = dlg["event"]["id"]
    dlg_ep = dlg["episode_id"]

    # Step 1: Voice Fast-Path attributes the clip as verified `dialogue`, closes the pure-voice
    # episode to `curated`, and tags `voice_dialogue_l3_pending = true`.
    vf = run_voice_fast_path(
        hub,
        force=True,
        runner_fn=lambda _b, _p: {
            "audio_attributions": [
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "evidence_id": dlg_ev,
                    "quote_turn": 1,
                    "reply_turn": 2,
                }
            ],
            "audio_moments": [
                {
                    "evidence_id": dlg_ev,
                    "headline": "讨论 SQLite WAL 分片方案",
                    "summary": "讨论先拆清楚 SQLite WAL 与 FTS5 分片逻辑。",
                    "verbatim_quote": TURN_1,
                }
            ],
        },
    )
    assert vf["ok"] is True
    with hub._tx(False) as conn:
        dlg_ep_status = conn.execute("SELECT status FROM episodes WHERE id=?", (dlg_ep,)).fetchone()[0]
        dlg_ctx = json.loads(
            conn.execute("SELECT event_json FROM raw_events WHERE id=?", (dlg_ev,)).fetchone()[0]
        )["context"]
    assert dlg_ep_status == "curated"
    assert dlg_ctx["speaker_assessment"] == "dialogue"
    assert dlg_ctx.get("voice_dialogue_l3_pending") is True

    # Step 2: Slow-Track AutoDream brief picks up the curated dialogue episode cleanly
    brief = prepare_daily_dream_brief(hub, auto_triage_noise=False, expand_on_empty=False)
    assert dlg_ep in brief["episode_ids"]
    assert dlg_ev in brief["dialogue_l3_evidence_ids"]
    assert dlg_ev in brief["valid_evidence_ids"]
    assert brief["audio_review_samples"] == 0
    dlg_packed = next(ep for ep in brief["episodes_packed"] if ep["id"] == dlg_ep)
    assert len(dlg_packed["samples"]) == 1
    assert dlg_packed["samples"][0].get("voice_dialogue_l3_pending") is True
    assert not dlg_packed["samples"][0].get("review_hint")

    # Step 3: Planner MUST NOT drop voice_dialogue_l3_pending to skip_noise or truncate it
    plan = _validate_extraction_plan(
        {
            "execution_strategy": "skip_low_signal",
            "episode_plan": [
                {"episode_id": desk_ep, "action": "skip_noise"},
                {"episode_id": dlg_ep, "action": "skip_noise"},
            ],
        },
        brief=brief,
        skill_policy={},
        available_models=[],
    )
    assert plan["execution_strategy"] == "single_lightweight"
    dlg_plan_entry = next(p for p in plan["episode_plan"] if p["episode_id"] == dlg_ep)
    assert dlg_plan_entry["action"] == "summarize_light"
    planned_md = _build_planned_episodes_markdown(brief, plan)
    assert dlg_ev in planned_md and TURN_1 in planned_md and TURN_2 in planned_md

    # Step 4: Agent direct write (`remember_from_agent`) MUST STILL REJECT dialogue even for kind='fact'
    with pytest.raises(HubStoreError):
        hub.remember_from_agent(
            title="越权写入",
            body=TURN_1,
            kind="fact",
            tags=["tentative"],
            evidence_ids=[dlg_ev],
        )

    # Step 5: AutoDream commit allows tentative `fact` from dialogue, rejects bad dates & non-fact
    # kinds/decisions/profiles, and does NOT suppress unrelated desktop episode commits!
    _apply_structured_dream_payload(
        hub,
        brief=brief,
        curator_agent="autodream:test",
        allow_local_only=False,
        parsed={
            "summary": "整理检索讨论与语音对话候选事实。",
            "episodes": [
                {
                    "episode_id": desk_ep,
                    "title": "WAL 索引切换排查",
                    "summary": "排查主干检索缓存并切换到 WAL 模式。",
                    "overview": "桌面开发会话完成整理。",
                    "project": "search-engine",
                    "evidence_ids": [desk_ev],
                },
                {
                    "episode_id": dlg_ep,
                    "title": "不该覆盖对话情景",
                    "summary": "对话不应生成自由摘要",
                    "evidence_ids": [dlg_ev],
                },
            ],
            "memories": [
                {
                    "kind": "fact",
                    "confidence": "confirmed",
                    "title": "讨论先拆分 SQLite WAL 与 FTS5 分片逻辑",
                    "body": "在检索方案讨论中提出先拆清 SQLite WAL 和 FTS5 的分片逻辑以稳定单机延迟。",
                    "evidence_ids": [dlg_ev],
                },
                {
                    "kind": "fact",
                    "confidence": "tentative",
                    "title": "编造截止日期的对话事实",
                    "body": "约定下周五下午三点前完成 SQLite 分片重构。",
                    "evidence_ids": [dlg_ev],
                },
                {"kind": "commitment", "title": "禁止承诺", "body": TURN_1, "evidence_ids": [dlg_ev]},
                {"kind": "preference", "title": "禁止偏好", "body": TURN_1, "evidence_ids": [dlg_ev]},
                {"kind": "person", "title": "禁止人物", "body": TURN_1, "evidence_ids": [dlg_ev]},
                {"kind": "workflow", "title": "禁止流程", "body": TURN_1, "evidence_ids": [dlg_ev]},
            ],
            "decisions": [
                {
                    "project": "search-engine",
                    "topic": "禁止语音对话自动决策",
                    "statement": TURN_1,
                    "evidence_ids": [dlg_ev],
                }
            ],
            "user_profile": {"static_traits": [TURN_1], "evidence_ids": [dlg_ev]},
            "project_profiles": [
                {"project": "search-engine", "summary": TURN_1, "evidence_ids": [dlg_ev]}
            ],
        },
    )

    # Unrelated desktop episode MUST have committed cleanly (not suppressed by dialogue_fact_ev)
    with hub._tx(False) as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (desk_ep,)).fetchone()[0] == "curated"
        # Dialogue pending flag cleared after processing
        post_ctx = json.loads(
            conn.execute("SELECT event_json FROM raw_events WHERE id=?", (dlg_ev,)).fetchone()[0]
        )["context"]
        assert "voice_dialogue_l3_pending" not in post_ctx

    # Next AutoDream brief does NOT re-pack the already-processed dialogue clip
    next_brief = prepare_daily_dream_brief(hub, auto_triage_noise=False, expand_on_empty=False)
    assert dlg_ev not in next_brief["dialogue_l3_evidence_ids"]
    assert dlg_ev not in next_brief["valid_evidence_ids"]

    # Decisions & profiles blocked
    assert not hub.list_decisions()
    assert not hub.get_user_profile()
    assert hub.get_project_profile("search-engine") is None

    # Only the valid `kind='fact'` tentative candidate exists; hallucinated-date & non-fact blocked!
    all_mems = hub.list_memories()
    assert len(all_mems) == 1
    cand = all_mems[0]
    assert cand["kind"] == "fact"
    assert cand["needs_review"] is True
    assert set(cand["tags"]) >= {"autodream", "tentative", "voice_dialogue"}
    assert cand["title"] == "讨论先拆分 SQLite WAL 与 FTS5 分片逻辑"

    # Unapproved tentative candidate MUST stay hidden from agent=True and MEMORY.md
    assert not hub.list_memories(agent=True)
    assert cand["title"] not in hub.render_hot_memory_index(agent=True)

    # Step 6: Owner approves the tentative dialogue fact (same path as Workbench proposal review)
    with hub._tx(True) as conn:
        updated = MemoryCurationIn(
            id=cand["id"],
            title=cand["title"],
            body=cand["body"],
            kind="fact",
            scope=cand["scope"],
            project=cand["project"],
            evidence_ids=cand["evidence_ids"],
            expected_revision=cand["revision"],
            trust_level="user_direct",
            tags=["autodream", "voice_dialogue", "owner_reviewed", "confirmed"],
        )
        hub._save_memory_tx(
            conn,
            updated,
            origin="manual",
            curated_by="owner",
            allow_local_only=False,
            now=now_ms(),
            reviewed_proposal=True,
        )
        conn.execute("UPDATE memories SET manual_edited=1 WHERE id=?", (cand["id"],))

    # Visible to agent=True search/list, STILL excluded from MEMORY.md / for_index=True!
    agent_mems = hub.list_memories(agent=True)
    assert [m["id"] for m in agent_mems] == [cand["id"]]
    assert not hub.list_memories(agent=True, for_index=True)
    assert cand["title"] not in hub.render_hot_memory_index(agent=True)
    hub.sync_markdown_memory_layer()
    mem_md = (hub.markdown.root / "MEMORY.md").read_text(encoding="utf-8")
    assert cand["title"] not in mem_md
    assert cand["id"] not in mem_md

    # Step 7: Revoking the underlying voice event immediately hides the approved memory!
    if revoke_mode == "local_only":
        hub.update_raw_privacy(dlg_ev, "local_only")
    else:
        hub.delete_raw(dlg_ev)
    assert not hub.list_memories(agent=True)
    assert cand["title"] not in hub.render_hot_memory_index(agent=True)


def test_skipped_episodes_preserve_voice_l3_pending_flags_and_exhausted_retries_skipped(
    hub: HubStore,
) -> None:
    t0 = now_ms() - 40 * 60_000
    note_text = "记住明天上午我会把合同发给财务审核。"
    note_ev = hub.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=t0,
            t_end=t0 + 8_000,
            actor="unknown",
            privacy={"tier": "shareable"},
            provenance={"connector": "record-for-agent/icloud-drive", "source_id": "note-skip-1"},
            context={
                "session_id": "note-skip-sess",
                "capture_mode": "always_on",
                "source_device": "iphone",
                "markers": [{"offsetSeconds": 3.0}],
            },
            content={
                "title": note_text,
                "text": note_text,
                "spans": [{"text": note_text, "start": 0.5, "end": 7.5, "speaker_slot": 1}],
            },
        )
    )
    note_id = note_ev["event"]["id"]
    note_ep = note_ev["episode_id"]

    dlg_ev_res = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 60_000,
        session_id="dlg-skip-sess",
        source_id="dlg-skip-1",
    )
    dlg_id = dlg_ev_res["event"]["id"]
    dlg_ep = dlg_ev_res["episode_id"]

    # Attribute both via fast path so voice_fast_path_l3_pending & voice_dialogue_l3_pending are set
    vf = run_voice_fast_path(
        hub,
        force=True,
        runner_fn=lambda _b, _p: {
            "audio_attributions": [
                {
                    "scene": "private_task",
                    "audience": "self",
                    "verdict": "personal_note",
                    "evidence_id": note_id,
                    "quote_turn": 1,
                },
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "evidence_id": dlg_id,
                    "quote_turn": 1,
                    "reply_turn": 2,
                },
            ],
            "audio_moments": [],
        },
    )
    assert vf["ok"] is True
    assert vf["verdicts"] == {"personal_note": 1, "dialogue": 1}

    # Test planner protection for BOTH voice_fast_path_l3_pending and voice_dialogue_l3_pending
    brief = prepare_daily_dream_brief(hub, auto_triage_noise=False, expand_on_empty=False)
    assert note_ep in brief["episode_ids"]
    assert dlg_ep in brief["episode_ids"]
    note_packed = next(ep for ep in brief["episodes_packed"] if ep["id"] == note_ep)
    dlg_packed = next(ep for ep in brief["episodes_packed"] if ep["id"] == dlg_ep)
    assert note_packed["samples"][0].get("voice_fast_path_l3_pending") is True
    assert dlg_packed["samples"][0].get("voice_dialogue_l3_pending") is True

    validated = _validate_extraction_plan(
        {
            "execution_strategy": "skip_low_signal",
            "episode_plan": [
                {"episode_id": note_ep, "action": "skip_noise"},
                {"episode_id": dlg_ep, "action": "skip_noise"},
            ],
        },
        brief=brief,
        skill_policy={},
        available_models=[],
    )
    assert validated["execution_strategy"] == "single_lightweight"
    assert all(p["action"] == "summarize_light" for p in validated["episode_plan"])

    # Defense-in-depth: if an episode WAS marked skipped in commit, do NOT clear either pending flag!
    raw_skip = _build_skip_noise_episode_entries(
        brief,
        {
            "episode_plan": [
                {"episode_id": note_ep, "action": "skip_noise", "reason": "skipped"},
                {"episode_id": dlg_ep, "action": "skip_noise", "reason": "skipped"},
            ]
        },
    )
    _apply_structured_dream_payload(
        hub,
        brief={**brief, "_skipped_episode_ids": [note_ep, dlg_ep]},
        parsed={"summary": "跳过测试", "episodes": raw_skip, "memories": []},
        curator_agent="autodream:test",
        allow_local_only=False,
    )
    with hub._tx(False) as conn:
        ctx_note = json.loads(
            conn.execute("SELECT event_json FROM raw_events WHERE id=?", (note_id,)).fetchone()[0]
        )["context"]
        ctx_dlg = json.loads(
            conn.execute("SELECT event_json FROM raw_events WHERE id=?", (dlg_id,)).fetchone()[0]
        )["context"]
        ep_status = conn.execute("SELECT status FROM episodes WHERE id=?", (note_ep,)).fetchone()[0]
    assert ctx_note.get("voice_fast_path_l3_pending") is True
    assert ctx_dlg.get("voice_dialogue_l3_pending") is True
    assert ep_status == "pending_curation"

    # MAX_VOICE_REVIEW_RETRIES cap: attempts >= 3 skipped; attempts < 3 still eligible
    v_ok = _ingest_dialogue_voice(
        hub, t_start=t0 + 10 * 60_000, session_id="retry-sess", source_id="retry-ok"
    )
    v_exhausted = _ingest_dialogue_voice(
        hub, t_start=t0 + 11 * 60_000, session_id="retry-sess", source_id="retry-exhausted"
    )
    with hub._tx(True) as conn:
        conn.execute(
            "INSERT INTO voice_review_retries(raw_id, episode_id, attempts) VALUES (?, ?, 2)",
            (v_ok["event"]["id"], v_ok["episode_id"]),
        )
        conn.execute(
            "INSERT INTO voice_review_retries(raw_id, episode_id, attempts) VALUES (?, ?, 3)",
            (v_exhausted["event"]["id"], v_exhausted["episode_id"]),
        )
    retry_brief = prepare_daily_dream_brief(hub, auto_triage_noise=False, expand_on_empty=False)
    assert v_ok["event"]["id"] in retry_brief["valid_evidence_ids"]
    assert v_exhausted["event"]["id"] not in retry_brief["valid_evidence_ids"]


# ---------------------------------------------------------------------------
# 4. Idempotent `voice_review_retries.attempts` Migration on Legacy DBs
# ---------------------------------------------------------------------------


def test_voice_review_retries_attempts_migration_is_idempotent_on_legacy_db(tmp_path: Path) -> None:
    db_dir = tmp_path / "legacy_hub"
    store = HubStore(db_dir)
    ev = _ingest_dialogue_voice(
        store,
        t_start=now_ms() - 30 * 60_000,
        session_id="leg-retry",
        source_id="leg-retry-1",
    )
    raw_id = ev["event"]["id"]
    ep_id = ev["episode_id"]
    store.close()

    # Recreate voice_review_retries without the `attempts` column (legacy schema)
    conn = sqlite3.connect(str(db_dir / "hub.sqlite3"))
    try:
        conn.execute("DROP TABLE voice_review_retries")
        conn.execute(
            """CREATE TABLE voice_review_retries (
                   seq INTEGER PRIMARY KEY AUTOINCREMENT,
                   raw_id TEXT NOT NULL UNIQUE REFERENCES raw_events(id) ON DELETE CASCADE,
                   episode_id TEXT NOT NULL
               )"""
        )
        conn.execute(
            "INSERT INTO voice_review_retries(raw_id, episode_id) VALUES (?, ?)",
            (raw_id, ep_id),
        )
        conn.commit()
        cols_before = {r[1] for r in conn.execute("PRAGMA table_info(voice_review_retries)").fetchall()}
        assert "attempts" not in cols_before
    finally:
        conn.close()

    # First reopen migrates cleanly and backfills DEFAULT 1
    upgraded = HubStore(db_dir)
    try:
        with upgraded._tx(True) as c:
            cols_after = {r[1] for r in c.execute("PRAGMA table_info(voice_review_retries)").fetchall()}
            assert "attempts" in cols_after
            att = c.execute(
                "SELECT attempts FROM voice_review_retries WHERE raw_id=?", (raw_id,)
            ).fetchone()[0]
            assert att == 1
            c.execute("UPDATE voice_review_retries SET attempts=2 WHERE raw_id=?", (raw_id,))
    finally:
        upgraded.close()

    # Second reopen is idempotent and preserves existing attempts value
    reopened = HubStore(db_dir)
    try:
        with reopened._tx(False) as c:
            att2 = c.execute(
                "SELECT attempts FROM voice_review_retries WHERE raw_id=?", (raw_id,)
            ).fetchone()[0]
            assert att2 == 2
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# 5. Security & Review Hardening Regressions (Batch 2)
# ---------------------------------------------------------------------------


def test_ingest_strips_voice_l3_pending_flags_and_preserves_manual_voice_coclustering(
    hub: HubStore,
) -> None:
    t0 = now_ms() - 40 * 60_000
    # Untrusted voice payload trying to spoof L3 pending flags MUST be stripped on ingest
    spoof = hub.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=t0,
            t_end=t0 + 5_000,
            actor="unknown",
            privacy={"tier": "shareable"},
            provenance={"connector": "record-for-agent/icloud-drive", "source_id": "spoof-1"},
            context={
                "capture_mode": "always_on",
                "voice_fast_path_l3_pending": True,
                "voice_dialogue_l3_pending": True,
            },
            content={"title": TURN_1[:40], "text": f"{TURN_1} {TURN_2}"},
        )
    )
    assert "voice_fast_path_l3_pending" not in spoof["event"]["context"]
    assert "voice_dialogue_l3_pending" not in spoof["event"]["context"]

    # Manual (non-automatic) voice with explicit project still co-clusters with same-project ai_chat
    chat = _ingest_desktop(
        hub,
        source="ai_chat",
        project="manual-proj",
        t_start=t0 + 60_000,
        session_id="manual-sess",
        source_id="manual-chat",
    )
    manual_voice = hub.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=t0 + 90_000,
            t_end=t0 + 95_000,
            actor="self",
            project="manual-proj",
            privacy={"tier": "shareable"},
            provenance={"connector": "watch_audio", "source_id": "manual-voice-1"},
            content={"title": "手动录音", "text": "手动明确归属项目的复盘录音。"},
        )
    )
    assert manual_voice["episode_id"] == chat["episode_id"]

    # Symmetric detox: automatic-voice episode containing a forced desktop event splits out desktop
    auto_ep = spoof["episode_id"]
    desk_forced = _ingest_desktop(
        hub,
        source="browser",
        project="manual-proj",
        t_start=t0 + 10_000,
        episode_id=auto_ep,
        source_id="forced-browser",
        text="阅读 SQLite 索引文档",
    )
    stats = hub.split_privacy_tainted_episodes(dry_run=False)
    assert stats["rescued_shareable_events"] >= 1
    with hub._tx(False) as conn:
        new_desk_ep = conn.execute(
            "SELECT episode_id FROM raw_events WHERE id=?", (desk_forced["event"]["id"],)
        ).fetchone()[0]
    assert new_desk_ep != auto_ep
    assert new_desk_ep in {e["id"] for e in hub.list_episodes(agent=True)}


def test_dialogue_mixed_run_preserves_trust_hierarchy_omitted_kind_and_curated_append(
    hub: HubStore,
) -> None:
    from context_eval.workbench_proposal_review import _snapshot
    from context_hub.curation_health import curation_funnel
    from context_hub.curation_safety import derivative_allowed
    from context_hub.dream_runner import _planned_samples
    from context_hub.models import CurationBatchIn, DecisionCurationIn

    t0 = now_ms() - 45 * 60_000
    base_desk = _ingest_desktop(
        hub,
        source="ai_chat",
        project="guard-proj",
        t_start=t0 - 120 * 60_000,
        session_id="base-sess",
        source_id="base-ev",
        text="基线决策与记忆证据。",
    )
    base_ev = base_desk["event"]["id"]
    seed_curated = hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="autodream:prev",
            decisions=[
                DecisionCurationIn(
                    project="guard-proj",
                    topic="旧缓存策略",
                    statement="临时关闭缓存预热。",
                    evidence_ids=[base_ev],
                ),
                DecisionCurationIn(
                    project="guard-proj",
                    topic="日志级别",
                    statement="线上默认 DEBUG 日志。",
                    evidence_ids=[base_ev],
                ),
            ],
            memories=[
                MemoryCurationIn(
                    kind="fact",
                    title="基线事实",
                    body="项目采用本地单机 SQLite。",
                    project="guard-proj",
                    scope="project",
                    evidence_ids=[base_ev],
                ),
                MemoryCurationIn(
                    kind="fact",
                    title="过时缓存备注",
                    body="缓存预热暂时不可用。",
                    project="guard-proj",
                    scope="project",
                    evidence_ids=[base_ev],
                ),
            ],
        )
    )
    keep_mem_id, obsolete_mem_id = seed_curated["committed"]["memories"]
    superseded_dec_id, retracted_dec_id = seed_curated["committed"]["decisions"]

    # Seed a pending user annotation on keep_mem_id so we verify it stays fail-closed under `limited`
    pruned_seed = hub.prune_and_reindex(curator_agent="autodream:prev", summary="seed")
    diff_id = next(
        (d["id"] for d in pruned_seed["dream_diffs"] if d["target_id"] == keep_mem_id),
        None,
    )
    if diff_id is None:
        with hub._tx(True) as conn:
            diff_id = "diff_01TESTANN00000000000000001"
            conn.execute(
                """INSERT INTO dream_diffs(id, run_id, target_kind, target_id, change_type, title,
                       summary, evidence_ids_json, status, user_annotation, annotated_at, created_at)
                   VALUES (?, ?, 'memory', ?, 'created', '基线事实', 'seed', ?, 'annotated',
                           '补充确认本地单机模式', ?, ?)""",
                (diff_id, "run_seed", keep_mem_id, json.dumps([base_ev]), now_ms(), now_ms()),
            )
    else:
        with hub._tx(True) as conn:
            conn.execute(
                "UPDATE dream_diffs SET status='annotated', user_annotation='补充确认本地单机模式', annotated_at=? WHERE id=?",
                (now_ms(), diff_id),
            )

    # Mark base desktop episode curated, then add a fresh desktop episode + verified dialogue episode
    with hub._tx(True) as conn:
        conn.execute("UPDATE episodes SET status='curated' WHERE id=?", (base_desk["episode_id"],))
    desk = _ingest_desktop(
        hub,
        source="ai_chat",
        project="guard-proj",
        t_start=t0,
        session_id="fresh-desk",
        source_id="fresh-desk-ev",
        text="继续排查索引锁竞争问题，确认恢复缓存预热并关闭线上 DEBUG 日志。",
    )
    desk_ev = desk["event"]["id"]
    desk_ep = desk["episode_id"]
    dlg = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 60_000,
        session_id="guard-dlg-sess",
        source_id="guard-dlg-1",
    )
    dlg_ev = dlg["event"]["id"]
    dlg_ep = dlg["episode_id"]

    vf = run_voice_fast_path(
        hub,
        force=True,
        runner_fn=lambda _b, _p: {
            "audio_attributions": [
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "evidence_id": dlg_ev,
                    "quote_turn": 1,
                    "reply_turn": 2,
                }
            ],
            "audio_moments": [],
        },
    )
    assert vf["ok"] is True

    brief = prepare_daily_dream_brief(hub, auto_triage_noise=False, expand_on_empty=False)

    # _planned_samples under summarize_light MUST preserve i >= 2 voice_*_l3_pending samples
    planned_keep = _planned_samples(
        [
            {"id": "s0"},
            {"id": "s1"},
            {"id": "s2", "voice_dialogue_l3_pending": True},
            {"id": "s3", "voice_fast_path_l3_pending": True},
        ],
        {"action": "summarize_light"},
    )
    assert [s["id"] for s in planned_keep] == ["s0", "s1", "s2", "s3"]

    # Simulate user speaking again into the already-curated dialogue carrier episode during inference:
    # MUST NOT raise StaleCurationError because curated dialogue episodes are not re-curated!
    _ingest_dialogue_voice(
        hub,
        t_start=t0 + 120_000,
        turn1="补充一句新对话记录一下。",
        turn2="收到，等下个周期单独评审。",
        session_id="guard-dlg-sess",
        source_id="guard-dlg-append",
        episode_id=dlg_ep,
    )

    summary_out = _apply_structured_dream_payload(
        hub,
        brief=brief,
        curator_agent="autodream:test",
        allow_local_only=False,
        parsed={
            "summary": "自由摘要不得绕过语音核验门禁。",
            "applied_annotation_ids": [diff_id],
            "delete_memory_ids": [obsolete_mem_id],
            "retract_decision_ids": [retracted_dec_id],
            "episodes": [
                {
                    "episode_id": desk_ep,
                    "title": "索引锁竞争排查",
                    "summary": "排查索引锁竞争并确认恢复缓存预热。",
                    "project": "guard-proj",
                    "evidence_ids": [desk_ev],
                }
            ],
            "decisions": [
                {
                    "project": "guard-proj",
                    "topic": "缓存策略",
                    "statement": "试图在含匿名语音的混合轮次覆盖既有决策。",
                    "supersedes_decision_id": superseded_dec_id,
                    "evidence_ids": [desk_ev],
                },
                {
                    "project": "guard-proj",
                    "topic": "索引监控",
                    "statement": "为索引锁等待增加慢查询采样。",
                    "evidence_ids": [desk_ev],
                },
            ],
            "memories": [
                {
                    "kind": "fact",
                    "confidence": "confirmed",
                    "title": "恢复缓存预热并关闭 DEBUG 日志",
                    "body": "在索引排查中确认恢复缓存预热并关闭线上 DEBUG 日志。",
                    "project": "guard-proj",
                    "scope": "project",
                    "evidence_ids": [desk_ev],
                },
                {
                    # Omitted kind + hallucinated date: MUST NOT default to fact and slip through!
                    "title": "缺省类型编造日期",
                    "body": "下周五下午三点交付分片。",
                    "evidence_ids": [dlg_ev],
                },
                {
                    "kind": "fact",
                    "title": "拆分 SQLite WAL 分片逻辑",
                    "body": "在讨论中确认先拆清楚 SQLite WAL 与 FTS5 的分片逻辑。",
                    "evidence_ids": [dlg_ev],
                },
            ],
        },
    )

    # Trust-hierarchy invariant: anonymous third-party dialogue MUST stay fail-closed under `limited`
    # (never enjoying more privileges than higher-trust `personal_note`)!
    # Uncited delete, retract, supersede, annotation ack, and free-form summary MUST stay blocked!
    assert summary_out == "已逐条核验语音依据，单独保留可溯源的片段。"
    assert any(m["id"] == obsolete_mem_id for m in hub.list_memories())
    all_decs = {d["id"]: d for d in hub.list_decisions()}
    assert all_decs[retracted_dec_id]["status"] == "active"
    assert all_decs[superseded_dec_id]["status"] == "active"
    assert not brief.get("annotations_consumed")
    with hub._tx(False) as conn:
        assert conn.execute("SELECT status FROM dream_diffs WHERE id=?", (diff_id,)).fetchone()[0] == "annotated"
        # Desktop episode, non-superseding desktop decision, and confirmed desktop memory STILL commit!
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (desk_ep,)).fetchone()[0] == "curated"
    assert any(d["topic"] == "索引监控" and d["status"] == "active" for d in hub.list_decisions())
    assert any(m["title"] == "恢复缓存预热并关闭 DEBUG 日志" for m in hub.list_memories(agent=True))

    # Only the explicit valid kind='fact' dialogue candidate was created (omitted kind blocked!)
    dlg_mems = [m for m in hub.list_memories() if "voice_dialogue" in (m.get("tags") or [])]
    assert len(dlg_mems) == 1
    cand = dlg_mems[0]
    assert cand["title"] == "拆分 SQLite WAL 分片逻辑"

    # Workbench proposal review snapshot MUST allow owner confirmation (`can_confirm=True`)
    with hub._tx(False) as conn:
        _prop, snap = _snapshot(hub, conn, cand["id"])
    assert snap["can_confirm"] is True

    # Owner approves -> derivative_allowed() and curation_funnel() both recognize it as visible!
    with hub._tx(True) as conn:
        hub._save_memory_tx(
            conn,
            MemoryCurationIn(
                id=cand["id"],
                title=cand["title"],
                body=cand["body"],
                kind="fact",
                scope=cand["scope"],
                project=cand["project"],
                evidence_ids=cand["evidence_ids"],
                expected_revision=cand["revision"],
                trust_level="user_direct",
                tags=["autodream", "voice_dialogue", "owner_reviewed", "confirmed"],
            ),
            origin="manual",
            curated_by="owner",
            allow_local_only=False,
            now=now_ms(),
            reviewed_proposal=True,
        )
        conn.execute("UPDATE memories SET manual_edited=1 WHERE id=?", (cand["id"],))
        assert derivative_allowed(conn, "memory", cand["id"]) is True
        mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        funnel = curation_funnel(conn, "memory", now=now_ms(), memory_columns=mem_cols)
        assert funnel.visible == 4
        assert funnel.by_source["voice"] == 1
        assert not funnel.withheld


def test_autodream_prompt_skill_alignment_and_episode_events_dialogue_linkage(hub: HubStore) -> None:
    from context_hub.curation_rules import get_skill_entry

    skill = get_skill_entry("audio-narrative", hub.data_dir)
    assert skill is not None
    body_md = str(skill.get("body_markdown") or "")
    assert "双方的发言都不作为机主的长期事实" not in body_md
    assert "needs_review=1" in body_md
    assert 'kind="fact"' in body_md

    t0 = now_ms() - 40 * 60_000
    dlg = _ingest_dialogue_voice(
        hub,
        t_start=t0,
        session_id="ee-link-sess",
        source_id="ee-link-1",
    )
    dlg_ev = dlg["event"]["id"]
    dlg_ep = dlg["episode_id"]

    # Create a second curated voice episode and cross-link dlg_ev into it via episode_events
    dlg2 = _ingest_dialogue_voice(
        hub,
        t_start=t0 + 60_000,
        turn1="另一段已整理完的语音对话。",
        turn2="收到，没有待提炼项。",
        session_id="ee-link-sess-2",
        source_id="ee-link-2",
    )
    dlg2_ep = dlg2["episode_id"]

    vf = run_voice_fast_path(
        hub,
        force=True,
        runner_fn=lambda _b, _p: {
            "audio_attributions": [
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "evidence_id": dlg_ev,
                    "quote_turn": 1,
                    "reply_turn": 2,
                },
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "evidence_id": dlg2["event"]["id"],
                    "quote_turn": 1,
                    "reply_turn": 2,
                },
            ],
            "audio_moments": [],
        },
    )
    assert vf["ok"] is True

    # Simulate legacy/cross-linked clip linked ONLY via episode_events AND cross-linked to dlg2_ep
    with hub._tx(True) as conn:
        conn.execute("UPDATE raw_events SET episode_id = '' WHERE id = ?", (dlg_ev,))
        conn.execute(
            "UPDATE raw_events SET event_json = json_remove(event_json, '$.context.voice_dialogue_l3_pending') WHERE id = ?",
            (dlg2["event"]["id"],),
        )
        conn.execute(
            "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
            (dlg2_ep, dlg_ev),
        )

    brief = prepare_daily_dream_brief(hub, auto_triage_noise=False, expand_on_empty=False)
    assert dlg_ev in brief["dialogue_l3_evidence_ids"]
    # Cross-linked clip MUST be packed strictly ONCE across all episodes_packed!
    packed_occurrences = [
        ep["id"]
        for ep in brief["episodes_packed"]
        for sp in (ep.get("samples") or [])
        if sp["id"] == dlg_ev
    ]
    assert len(packed_occurrences) == 1
    assert packed_occurrences[0] in {dlg_ep, dlg2_ep}
    assert "[verified dialogue: tentative kind=fact only]" in brief["prompt_text"]
    assert "kind='fact'" in brief["prompt_text"] and "confidence='tentative'" in brief["prompt_text"]
