"""Comprehensive regression tests for Lane 3A Hub Core Storage, slim-index, FTS,
Markdown-First engine, Voice visibility, Meeting context, and AutoDream fixes.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from context_hub import (
    audio_curation,
    daily_signals,
    dream_backfill,
    dream_checkpoints,
    dream_runner,
    md_memory,
    md_memory_bridge,
    meeting_context,
    models,
    privacy,
    project_search,
    speaker_review,
    voice_calendar,
    voice_fast_path,
    voice_recall,
    wiki_projection,
    wiki_v6,
)
from context_hub.curation_safety import StaleCurationError
from context_hub.evidence_visibility import curation_rows, eligible_voice
from context_hub.models import CurationBatchIn, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def _set_voice_context(store: HubStore, raw_id: str, updates: dict[str, Any]) -> None:
    """Apply curator-level voice context fields post-ingest (since ingest strips them)."""
    with store._tx(True) as conn:
        row = conn.execute("SELECT event_json FROM raw_events WHERE id=?", (raw_id,)).fetchone()
        assert row is not None
        payload = json.loads(row["event_json"])
        ctx = dict(payload.get("context") or {})
        ctx.update(updates)
        payload["context"] = ctx
        conn.execute(
            "UPDATE raw_events SET event_json=? WHERE id=?",
            (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")), raw_id),
        )


def _make_voice_event(
    *,
    sid: str,
    text: str,
    t_start: int,
    t_end: int | None = None,
    project: str | None = "proj-voice",
    valid_until: int | None = None,
    context: dict[str, Any] | None = None,
    spans: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
) -> RawEventIn:
    content: dict[str, Any] = {"title": f"Voice {sid}", "text": text}
    if spans is not None:
        content["spans"] = spans
    return RawEventIn(
        source="voice",
        kind="transcript_segment",
        t_start=t_start,
        t_end=t_end if t_end is not None else t_start + 30_000,
        valid_until=valid_until,
        actor="self",
        project=project,
        content=content,
        context=context or {},
        provenance={"connector": "test-voice", "source_id": sid},
        privacy={"tier": tier},
    )


# ---------------------------------------------------------------------------
# P0-8: Voice recall visibility (valid_until, ambient/unverified, blobs)
# ---------------------------------------------------------------------------
def test_p0_8_voice_recall_blocks_expired_unverified_ambient_and_resolves_blobs(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms()
        # 1. Expired voice segment
        ev_exp = store.ingest_event(
            _make_voice_event(
                sid="v-exp",
                text="讨论量子引擎和星河计划的过期会议内容 quantumengine starplan",
                t_start=now - 120_000,
                valid_until=now - 10_000,
            )
        )["event"]["id"]

        # 2. Ambient media voice segment
        ev_amb = store.ingest_event(
            _make_voice_event(
                sid="v-amb",
                text="讨论量子引擎和星河计划的电视背景播客 quantumengine starplan",
                t_start=now - 110_000,
                context={"capture_mode": "always_on"},
            )
        )["event"]["id"]
        _set_voice_context(store, ev_amb, {"speaker_assessment": "ambient_media"})

        # 3. Unverified automatic voice segment
        ev_unv = store.ingest_event(
            _make_voice_event(
                sid="v-unv",
                text="讨论量子引擎和星河计划的未核验自动录音 quantumengine starplan",
                t_start=now - 100_000,
                context={"capture_mode": "always_on"},
            )
        )["event"]["id"]

        # 4. Valid manual long voice segment (>1200 chars, keywords past char 700, compacted to blob!)
        long_text = (
            ("开场背景铺垫说明与日常记录内容整理 " * 55)
            + "核心结论是量子引擎和星河计划本周五完成验收 quantumengine starplan "
            + ("后续补充跟进细节说明 " * 30)
        )
        assert len(long_text) > 1200
        ev_ok = store.ingest_event(
            _make_voice_event(
                sid="v-ok",
                text=long_text,
                t_start=now - 90_000,
            )
        )["event"]["id"]

        # Compact L1 index so ev_ok is truncated to 512 chars in raw_events.body_text
        comp = store.compact_l1_index(dry_run=False, vacuum=False)
        assert comp["tiered_events"] >= 1
        assert len(store.get_raw(ev_ok, agent=False)["body_text"]) == 512

        # Direct rank_voice_windows check
        with store._tx(False) as conn:
            ranked = voice_recall.rank_voice_windows(
                conn, "之前录音里提到的量子引擎和星河计划", project="proj-voice", blobs=store.blobs
            )
        assert ev_ok in ranked
        assert ev_exp not in ranked
        assert ev_amb not in ranked
        assert ev_unv not in ranked

        # Full get_context_pack (explicit Chinese voice recall query)
        pack_zh = store.get_context_pack(
            query="之前录音里提到的量子引擎和星河计划",
            project="proj-voice",
            agent=True,
        )
        zh_ids = {r["id"] for r in pack_zh["raw_evidence"]}
        assert ev_ok in zh_ids
        assert zh_ids.isdisjoint({ev_exp, ev_amb, ev_unv})

        # Non-_RECALL English query must ALSO block expired / ambient / unverified voice items
        pack_en = store.get_context_pack(
            query="quantumengine starplan",
            project="proj-voice",
            agent=True,
        )
        en_ids = {r["id"] for r in pack_en["raw_evidence"]}
        assert ev_ok in en_ids
        assert en_ids.isdisjoint({ev_exp, ev_amb, ev_unv})
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P0-9: slim-index / L0.5 blob resolution across readers, rebuild, refresh_headers
# ---------------------------------------------------------------------------
def test_p0_9_slim_index_voice_verification_broadcast_firewall_calendar_and_moments(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms() - 30 * 60_000
        prefix = "今天记录一下工作思路与日常复盘内容，先梳理几个模块进展。" * 45
        assert len(prefix) > 1050
        note_utterance = "我明天下午三点必须提交核心架构方案评审，我这边会提前整理好文档。"
        full_good = prefix + note_utterance + ("其他补充说明。" * 10)
        assert len(full_good) > 1200
        span_start = full_good.index(note_utterance)
        span_end = span_start + len(note_utterance)

        # Clip 1: Valid automatic personal_note with reviewed span past char 1050
        ev_good = store.ingest_event(
            _make_voice_event(
                sid="slim-good-note",
                text=full_good,
                t_start=now,
                context={
                    "capture_mode": "always_on",
                    "tz": "Asia/Shanghai",
                    "markers": [{"offsetSeconds": 10.0}],
                    "transcript_status": "human_verified",
                    "verified_at_ms": now,
                },
                spans=[
                    {"start": 0.0, "end": 9.0, "text": prefix, "speaker_slot": 1},
                    {"start": 9.5, "end": 14.0, "text": note_utterance, "speaker_slot": 1},
                ],
            )
        )
        ev_good_id = ev_good["event"]["id"]
        ep_good_id = ev_good["episode_id"]
        _set_voice_context(
            store,
            ev_good_id,
            {
                "speaker_assessment": "personal_note",
                "speaker_evidence": [[span_start, span_end]],
            },
        )

        # Clip 2: Broadcast audio disguised in first 512 chars, public address cue past char 1050
        head_ok = "记住明天提交方案。"
        broadcast_tail = ("常规介绍背景信息。" * 130) + "欢迎各位听众朋友们来到本期播客，记得点赞关注！"
        full_broadcast = head_ok + broadcast_tail
        assert full_broadcast.index("欢迎各位听众") > 1050
        ev_bcast = store.ingest_event(
            _make_voice_event(
                sid="slim-bcast",
                text=full_broadcast,
                t_start=now + 3_600_000,
                context={
                    "capture_mode": "always_on",
                    "tz": "Asia/Shanghai",
                    "markers": [{"offsetSeconds": 1.0}],
                    "transcript_status": "human_verified",
                    "verified_at_ms": now,
                },
                spans=[{"start": 0.0, "end": 3.0, "text": head_ok, "speaker_slot": 1}],
            )
        )["event"]["id"]
        _set_voice_context(
            store,
            ev_bcast,
            {
                "speaker_assessment": "personal_note",
                "speaker_evidence": [[0, len(head_ok)]],
            },
        )

        # Compact L1 index -> truncates both to 512 chars
        store.compact_l1_index(dry_run=False, vacuum=False)
        assert len(store.get_raw(ev_good_id, agent=False)["body_text"]) == 512
        assert len(store.get_raw(ev_bcast, agent=False)["body_text"]) == 512

        with store._tx(False) as conn:
            # 1. SQL rm_voice_allowed & Python eligible_voice resolve blobs
            r_good = conn.execute("SELECT * FROM raw_events WHERE id=?", (ev_good_id,)).fetchone()
            r_bcast = conn.execute("SELECT * FROM raw_events WHERE id=?", (ev_bcast,)).fetchone()
            assert eligible_voice(r_good, blobs=store.blobs) is not None
            assert eligible_voice(r_bcast, blobs=store.blobs) is None
            assert conn.execute(
                "SELECT rm_voice_allowed(event_json, body_text, privacy_tier) FROM raw_events WHERE id=?",
                (ev_good_id,),
            ).fetchone()[0] == 2
            assert conn.execute(
                "SELECT rm_voice_allowed(event_json, body_text, privacy_tier) FROM raw_events WHERE id=?",
                (ev_bcast,),
            ).fetchone()[0] == 0

            # 2. voice_calendar.date_conflicts sees spoken time past char 512 (no false 409)
            conflicts = voice_calendar.date_conflicts(
                conn, [([ev_good_id], "架构评审", "明天下午三点提交核心架构方案评审")]
            )
            assert conflicts == set()

            # 3. speaker_review.spoken_notes resolves reviewed utterance past char 512
            notes = speaker_review.spoken_notes(conn, {ev_good_id})
            assert notes[ev_good_id] == note_utterance

            # 4. curation_rows hydrates full >1200-char body
            c_rows = curation_rows(conn, ep_good_id)
            assert len(c_rows) == 1
            assert c_rows[0]["body_text"] == full_good

        # 5. audio_curation.save_audio_moments accepts verbatim quote past char 512
        saved_moments = audio_curation.save_audio_moments(
            store,
            {
                "audio_moments": [
                    {
                        "evidence_id": ev_good_id,
                        "scene_title": "架构评审提醒",
                        "headline": "明天下午三点评审",
                        "summary": "明天下午三点提交核心架构方案评审。",
                        "verbatim_quote": note_utterance,
                    }
                ]
            },
            {ev_good_id},
        )
        assert saved_moments == 1

        # 6. triage_low_signal_episodes must NOT discard valid compacted personal_note episode
        triage = store.triage_low_signal_episodes(min_age_minutes=1)
        assert ep_good_id not in triage["triaged_ids"]
    finally:
        store.close()


def test_p0_9_slim_index_wiki_secret_scan_fails_closed(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        # Outbound sensitive phone number past char 650 (not a hard secret at ingest, so stays shareable)
        secret_body = ("clean architecture note " * 50) + " contact phone 13812345678 " + ("tail " * 40)
        assert len(secret_body) > 1200
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="wiki-proj",
                content={"title": "Clean Title", "text": secret_body},
                provenance={"connector": "test", "source_id": "wiki-sec-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        store.compact_l1_index(dry_run=False, vacuum=False)
        assert len(store.get_raw(ev_id, agent=False)["body_text"]) == 512

        # 1. wiki_projection.source_details must detect sensitive phone past char 512
        _, _, sensitive = wiki_projection.source_details(store.db_path, {ev_id})
        assert ev_id in sensitive

        # 2. wiki_v6.lint_wiki_v6 must flag SENSITIVE_L0_SOURCE
        wiki_dir = tmp_path / "wiki"
        wiki_dir.mkdir()
        card_text = (
            "---\n"
            "name: Test Card\n"
            "description: Test description\n"
            "type: project\n"
            "status: confirmed\n"
            'as_of: "2026-12-25"\n'
            "sources:\n"
            f"  - {ev_id}\n"
            "---\n\n"
            "Clean summary without secrets.\n"
        )
        (wiki_dir / "project_test.md").write_text(card_text, encoding="utf-8")
        (wiki_dir / "MEMORY.md").write_text(wiki_v6.render_memory_md_v6(wiki_dir), encoding="utf-8")

        lint_res = wiki_v6.lint_wiki_v6(wiki_dir, store.db_path)
        assert lint_res["ok"] is False
        assert any("SENSITIVE_L0_SOURCE" in e for e in lint_res["errors"])

        # 3. Missing blob fails closed on BOTH wiki_projection and lint_wiki_v6
        sha = store.get_raw(ev_id, agent=False)["body_blob_sha256"]
        store.blobs._path_for(sha).unlink()
        _, _, sens_missing = wiki_projection.source_details(store.db_path, {ev_id})
        assert ev_id in sens_missing
        lint_missing = wiki_v6.lint_wiki_v6(wiki_dir, store.db_path)
        assert lint_missing["ok"] is False
        assert any("MISSING_OR_CORRUPT_BLOB" in e for e in lint_missing["errors"])
    finally:
        store.close()


def test_p0_9_slim_index_rebuild_from_l0_recovers_missing_blob_1025_to_4096(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        # 2000-char body: stored inline in L0 JSONL (no body_blob_sha256 in L0!), tiered later by compact_l1_index
        body = ("medium length architecture note " * 60) + "REBUILD_RECOVERED_NEEDLE_441 " + ("end " * 20)
        assert 1025 <= len(body) <= 4096
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="rebuild-proj",
                content={"title": "Medium Doc", "text": body},
                provenance={"connector": "test", "source_id": "reb-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        store.compact_l1_index(dry_run=False, vacuum=False)
        sha = store.get_raw(ev_id, agent=False)["body_blob_sha256"]
        assert sha is not None
        blob_path = store.blobs._path_for(sha)
        assert blob_path.is_file()

        # Delete the blob file -> rebuild_from_l0 must recover it from L0 JSONL without FileNotFoundError!
        blob_path.unlink()
        assert not blob_path.exists()

        res = store.rebuild_from_l0()
        assert res["indexed_raw_events"] >= 1
        assert store.blobs.verify_blob_text(sha) == body.strip()
        hits = store.list_raw(q="REBUILD_RECOVERED_NEEDLE_441", agent=True)
        assert any(h["id"] == ev_id for h in hits)
    finally:
        store.close()


def test_p0_9_slim_index_refresh_headers_preserves_chunk0_512_to_1040(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        prefix = "opening summary text " * 32  # ~672 chars (> 512!)
        needle = "CHUNK_ZERO_HOLE_NEEDLE_812"
        body = prefix + f" {needle} " + ("trailing context paragraph " * 65)
        assert 600 < body.index(needle) < 1000
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="alpha-proj",
                content={"title": "Header Doc", "text": body},
                provenance={"connector": "test", "source_id": "hdr-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        store.compact_l1_index(dry_run=False, vacuum=False)
        assert len(store.get_raw(ev_id, agent=False)["body_text"]) == 512

        # Trigger refresh_headers (as called by reconcile_projects / _promote_episode_project)
        with store._tx(True) as conn:
            project_search.refresh_headers(conn, [ev_id], chunks=True, blobs=store.blobs)

        hits = store.list_raw(q=needle, agent=True)
        assert any(h["id"] == ev_id for h in hits)
    finally:
        store.close()


def test_p0_9_slim_index_conversation_signals_and_daily_signals_no_false_link(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms()
        # 1. Long <send_user_message_question_reply> envelope (>1200 chars, closing tag past char 1000)
        long_q = "请确认发布方案：" + ("背景细节 " * 260)
        env_text = (
            "<send_user_message_question_reply>"
            + json.dumps([{"question": long_q, "answer": "同意按方案A执行"}], ensure_ascii=False)
            + "</send_user_message_question_reply>"
        )
        assert len(env_text) > 1200
        res_env = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 10_000,
                actor="self",
                project="sig-proj",
                content={"title": "Q&A", "text": env_text},
                provenance={"connector": "test", "source_id": "env-long-1"},
                privacy={"tier": "shareable"},
            )
        )
        ev_env_id = res_env["event"]["id"]
        ep_env_id = res_env["episode_id"]

        # 2. Divergent >1200-char clipboard and ai_chat turn sharing first 512 chars
        shared_prefix = "我习惯每次发布前都执行全量检查并核对指标数据，" * 30  # >600 chars
        clip_body = shared_prefix + "CLIPBOARD_ENDING_ALPHA " + ("a " * 300)
        chat_body = shared_prefix + "CHAT_DIVERGENT_ENDING_BETA " + ("b " * 300)
        ev_clip = store.ingest_event(
            RawEventIn(
                source="clipboard",
                kind="clip",
                t_start=now - 5_000,
                actor="self",
                project="sig-proj",
                content={"title": "Clip", "text": clip_body},
                provenance={"connector": "test", "source_id": "clip-div-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 3_000,
                actor="self",
                project="sig-proj",
                content={"title": "Chat", "text": chat_body},
                provenance={"connector": "test", "source_id": "chat-div-1"},
                privacy={"tier": "shareable"},
            )
        )

        store.compact_l1_index(dry_run=False, vacuum=False)
        assert len(store.get_raw(ev_env_id, agent=False)["body_text"]) == 512

        # Envelope answer must NOT be dropped as empty/pseudo-self!
        with store._tx(False) as conn:
            rows = curation_rows(conn, ep_env_id)
        samples, _ = dream_backfill.pack_episode_samples(rows)
        assert any("同意按方案A执行" in s["snippet"] for s in samples)

        win = store.get_evidence_context_window(ev_env_id, agent=True)
        assert any("同意按方案A执行" in t["quote"] for t in win["turns"])

        # Divergent >1024-char clipboard and ai_chat must NOT falsely link!
        fake_eps = [
            {
                "id": "ep_clip",
                "samples": [
                    {
                        "id": ev_clip,
                        "source": "clipboard",
                        "review_candidate": True,
                        "snippet": shared_prefix[:200],
                    }
                ],
            }
        ]
        with store._tx(False) as conn:
            linked = daily_signals.link_submitted_turns(conn, fake_eps, now - 60_000, now + 60_000)
        assert linked == set()
        assert "submitted_turn" not in fake_eps[0]["samples"][0]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P0-10: raw_fts_rowids integrity + AND raw_id=? guard + backfill/hygiene sync
# ---------------------------------------------------------------------------
def test_p0_10_stale_raw_fts_rowids_never_leaks_local_only_or_deletes_unrelated(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms()
        body_a = ("event alpha shared prose " * 200) + " ALPHA_UNIQUE_CHUNK_TOKEN_901 " + ("end " * 60)
        body_b = ("event beta shared prose " * 200) + " BETA_UNIQUE_CHUNK_TOKEN_902 " + ("end " * 60)
        assert len(body_a) > 4500 and len(body_b) > 4500

        ev_a = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 2000,
                actor="self",
                project="fts-proj",
                content={"title": "Alpha Doc", "text": body_a},
                provenance={"connector": "test", "source_id": "fts-a"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        ev_b = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 1000,
                actor="self",
                project="fts-proj",
                content={"title": "Beta Doc", "text": body_b},
                provenance={"connector": "test", "source_id": "fts-b"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        # 1. backfill_raw_chunks_fts(force=True) must keep raw_fts_rowids accurately synced!
        store.backfill_raw_chunks_fts(force=True)
        with store._tx(False) as conn:
            tracked_a = {
                int(r[0])
                for r in conn.execute(
                    "SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts'",
                    (ev_a,),
                )
            }
            live_a = {
                int(r[0])
                for r in conn.execute("SELECT rowid FROM raw_chunks_fts WHERE raw_id=?", (ev_a,))
            }
            assert tracked_a == live_a and len(live_a) > 0

        # 2. Adversarially poison raw_fts_rowids for ev_a with ev_b's live rowids!
        with store._tx(True) as conn:
            b_fts_rowids = [
                int(r[0]) for r in conn.execute("SELECT rowid FROM raw_fts WHERE raw_id=?", (ev_b,))
            ]
            b_chunk_rowids = [
                int(r[0])
                for r in conn.execute("SELECT rowid FROM raw_chunks_fts WHERE raw_id=?", (ev_b,))
            ]
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (ev_a,))
            for rid in b_fts_rowids:
                conn.execute(
                    "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, 'raw_fts', ?)",
                    (ev_a, rid),
                )
            for rid in b_chunk_rowids:
                conn.execute(
                    "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, 'raw_chunks_fts', ?)",
                    (ev_a, rid),
                )

        # Downgrade ev_a -> local_only: MUST purge ALL of ev_a's chunks AND NEVER delete ev_b!
        store.update_raw_privacy(ev_a, "local_only")
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_a,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (ev_b,)).fetchone()[0] > 0
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_b,)).fetchone()[0] > 0
        assert store.list_raw(q="ALPHA_UNIQUE_CHUNK_TOKEN_901", agent=True) == []
        assert any(h["id"] == ev_b for h in store.list_raw(q="BETA_UNIQUE_CHUNK_TOKEN_902", agent=True))

        # Delete ev_a with poisoned raw_fts_rowids pointing to ev_b -> MUST purge ev_a's raw_fts AND keep ev_b intact!
        store.delete_raw(ev_a)
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (ev_a,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_a,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (ev_b,)).fetchone()[0] > 0
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_b,)).fetchone()[0] > 0

        # 3. repair_raw_hygiene() must maintain raw_fts_rowids accurately on FTS rewrite
        ev_leak = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now,
                actor="self",
                project="fts-proj",
                content={"title": "<USER_REQUEST>Fix bug", "text": "<USER_REQUEST>Actual prompt HYGIENE_TOKEN_77</USER_REQUEST>"},
                provenance={"connector": "test", "source_id": "hyg-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        rep = store.repair_raw_hygiene(dry_run=False)
        assert rep["leaked_envelopes_repaired"] >= 1
        with store._tx(False) as conn:
            live_hyg = {
                int(r[0]) for r in conn.execute("SELECT rowid FROM raw_fts WHERE raw_id=?", (ev_leak,))
            }
            tracked_hyg = {
                int(r[0])
                for r in conn.execute(
                    "SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                    (ev_leak,),
                )
            }
            assert tracked_hyg == live_hyg and len(live_hyg) > 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-10: Markdown-First Mirror, Export, Health, Supersession expires_at & L0 TTL
# ---------------------------------------------------------------------------
def test_p1_10_markdown_first_mirror_export_health_expires_and_l0_ttl(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_md"
    ms = md_memory.MarkdownMemoryStore(hub_dir / "memory")
    store = HubStore(hub_dir)
    try:
        assert not store.markdown_authority
        now = now_ms()
        ev_live = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 5_000,
                actor="self",
                project="alpha",
                content={"title": "Arch Note", "text": "Use WAL mode and strict evidence provenance."},
                provenance={"connector": "test", "source_id": "md-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        ev_expiring = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 4_000,
                valid_until=now + 60_000,
                actor="self",
                project="alpha",
                content={"title": "TTL Note", "text": "Temporary release window ends soon."},
                provenance={"connector": "test", "source_id": "md-ttl"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        ev_priv = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 3_000,
                actor="self",
                project="alpha",
                content={"title": "Private Note", "text": "PRIVATE_MIRROR_NEVER_LEAK_555"},
                provenance={"connector": "test", "source_id": "md-priv"},
                privacy={"tier": "local_only"},
            )
        )["event"]["id"]

        # 1. Only a pre-switch writer may hold legacy, local-only SQL memories.
        committed = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream",
                decisions=[
                    {
                        "project": "alpha",
                        "topic": "SQLite WAL",
                        "statement": "Enable SQLite WAL mode for concurrent local readers.",
                        "evidence_ids": [ev_live],
                    }
                ],
                memories=[
                    {
                        "title": "Evidence Provenance Rule",
                        "body": "Every memory must cite verifiable L0 evidence.",
                        "kind": "preference",
                        "project": "alpha",
                        "evidence_ids": [ev_live],
                    },
                    {
                        "title": "Private Memory Should Not Mirror",
                        "body": "PRIVATE_MIRROR_NEVER_LEAK_555",
                        "kind": "fact",
                        "project": "alpha",
                        "evidence_ids": [ev_priv],
                    },
                ],
            ),
            allow_local_only=True,
            sync_md=False,
        )["committed"]
        mem_id = committed["memories"][0]
        dec_id = committed["decisions"][0]
        priv_mem_id = committed["memories"][1]

        migrated = tmp_path / "migration"
        md_memory.migrate_sqlite_to_markdown_memory(store, output_dir=migrated)
        migrated_text = "\n".join(p.read_text() for p in migrated.rglob("*.md"))
        assert "Evidence Provenance Rule" in migrated_text and "SQLite WAL" in migrated_text
        assert "PRIVATE_MIRROR_NEVER_LEAK_555" not in migrated_text
        if (hub_dir / "markdown").exists():
            (hub_dir / "markdown").rename(hub_dir / "before_markdown")
        ms.upsert_card(title="Pure MD Rule", body="Always verify contracts.", kind="preference")
        assert store.markdown_authority
        md_memory_bridge.sync_sqlite_to_markdown_memory(store)
        with pytest.raises(HubStoreError) as denied:
            store.commit_curation_batch({
                "curator_agent": "autodream",
                "memories": [{
                    "title": "Private source", "body": "PRIVATE_MIRROR_NEVER_LEAK_555",
                    "kind": "fact", "evidence_ids": [ev_priv],
                }],
            }, allow_local_only=True)
        assert denied.value.status == 403
        assert not (hub_dir / "markdown").exists()
        assert ms.get_card(mem_id) is not None
        assert ms.get_card(dec_id) is not None
        assert ms.get_card(priv_mem_id) is None
        toc = ms.toc_path.read_text(encoding="utf-8")
        assert "Evidence Provenance Rule" in toc
        assert "PRIVATE_MIRROR_NEVER_LEAK_555" not in toc

        # 2. Idempotent re-sync & preserves external user edits
        assert store.sync_markdown_memory_layer() == ["MEMORY.md"]
        mem_card = ms.get_card(mem_id)
        assert mem_card is not None
        card_file = ms.root / mem_card.rel_path
        orig_text = card_file.read_text(encoding="utf-8")
        card_file.write_text(orig_text + "\nUser hand-added note.\n", encoding="utf-8")
        store.sync_markdown_memory_layer()
        assert "User hand-added note." in card_file.read_text(encoding="utf-8")

        # 3. An owner archives the reviewed versions without changing SQL history.
        store.retract_decision(dec_id, reason="Superseded")
        retracted_card = ms.get_card(dec_id)
        assert retracted_card is not None and retracted_card.rel_path.startswith("archive/")
        store.delete_memory(mem_id)
        deleted_card = ms.get_card(mem_id)
        assert deleted_card is not None and deleted_card.rel_path.startswith("archive/")
        assert "User hand-added note." in deleted_card.body
        with store._tx() as conn:
            assert conn.execute("SELECT status FROM decisions WHERE id=?", (dec_id,)).fetchone()[0] == "active"
            assert conn.execute("SELECT deleted FROM memories WHERE id=?", (mem_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 2

        # 4. get_dream_status & get_context_health audit memory/MEMORY.md
        ds = store.get_dream_status()
        assert ds["memory_index_lines"] > 0
        health = store.get_context_health()
        assert health["dimensions"]["privacy_integrity"]["metrics"]["markdown_private_leaks"] == 0

        # 5. export_static_memory_bundle reads memory/ and excludes cards archived in Markdown Lens
        active_md_card = ms.upsert_card(
            title="Exported MD Card",
            body="Visible in static export bundle.",
            kind="preference",
            project="alpha",
            evidence_ids=[ev_live],
        )
        archived_md_card = ms.upsert_card(
            title="Archived Lens Card",
            body="ARCHIVED_LENS_SECRET_888",
            kind="fact",
            project="alpha",
            evidence_ids=[ev_live],
        )
        ms.archive_card(archived_md_card.id, reason="Owner archived")
        out_bundle = tmp_path / "static_bundle"
        store.export_static_memory_bundle(out_bundle)
        bundle_all = "\n".join(p.read_text(encoding="utf-8") for p in out_bundle.rglob("*.md"))
        assert active_md_card.title in bundle_all
        assert "ARCHIVED_LENS_SECRET_888" not in bundle_all

        # 6. Supersession preserves expires_at in BOTH md_memory.upsert_card AND remember_to_markdown
        exp_card = ms.upsert_card(
            title="Sprint Focus",
            body="Focus on Q4 milestone.",
            kind="commitment",
            expires_at="2027-06-30",
            evidence_ids=[ev_live],
        )
        with pytest.raises(HubStoreError) as blocked:
            md_memory_bridge.remember_to_markdown(
                store, title="Do not overwrite", body="Protected owner commitment.",
                kind="commitment", evidence_ids=[ev_live], replace_memory_id=exp_card.id,
            )
        assert blocked.value.status == 409
        assert ms.get_card(exp_card.id).sha256 == exp_card.sha256
        sup_direct = ms.upsert_card(
            title="Sprint Focus Updated",
            body="Focus on Q4 milestone v2.",
            kind="commitment",
            author="autodream:test",
            supersedes=exp_card.id,
            evidence_ids=[ev_live],
        )
        assert sup_direct.expires_at == "2027-06-30"

        rem_res = md_memory_bridge.remember_to_markdown(
            store,
            title="Sprint Focus v3",
            body="Focus on Q4 milestone v3.",
            kind="commitment",
            evidence_ids=[ev_live],
            replace_memory_id=sup_direct.id,
        )
        assert rem_res["memory"]["expires_at"] == "2027-06-30"

        # 7. recall_markdown_memory hides cards citing passively expired L0 rows (valid_until <= now)
        ttl_card = ms.upsert_card(
            title="Passive L0 Expiry Card",
            body="PASSIVE_EXPIRED_L0_MARKER_321",
            kind="fact",
            project="alpha",
            evidence_ids=[ev_expiring],
        )
        recalled_before = md_memory_bridge.recall_markdown_memory(
            hub_dir, query="PASSIVE_EXPIRED_L0_MARKER_321", project="alpha"
        )
        assert any(c["id"] == ttl_card.id for c in recalled_before["cards"])

        # Passively expire the L0 event directly in SQLite (no explicit withdrawal hook)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (now - 1000, ev_expiring))

        recalled_after = md_memory_bridge.recall_markdown_memory(
            hub_dir, query="PASSIVE_EXPIRED_L0_MARKER_321", project="alpha"
        )
        assert all(c["id"] != ttl_card.id for c in recalled_after["cards"])
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-12: Non-blocking stdin in _run_subprocess_with_pgkill (no 64KiB pipe deadlock)
# ---------------------------------------------------------------------------
def test_p1_12_nonblocking_stdin_avoids_pipe_deadlock_and_respects_timeout(tmp_path: Path) -> None:
    # 1. Child writes 128 KiB stdout BEFORE reading 256 KiB UTF-8 CJK stdin -> would deadlock synchronously!
    large_cjk_prompt = ("这是一段用于测试管道防死锁的中文长文本上下文记录。" * 4000)
    assert len(large_cjk_prompt.encode("utf-8")) > 200_000

    script = (
        "import sys; "
        "sys.stdout.write('X' * 131072); sys.stdout.flush(); "
        "data = sys.stdin.read(); "
        "sys.stdout.write('LEN=' + str(len(data))); sys.stdout.flush()"
    )
    rc, out, err, timed_out = dream_runner._run_subprocess_with_pgkill(
        [sys.executable, "-c", script],
        stdin_text=large_cjk_prompt,
        cwd=tmp_path,
        env={},
        timeout_seconds=10,
    )
    assert timed_out is False
    assert rc == 0
    assert out.endswith(f"LEN={len(large_cjk_prompt)}")
    assert err == ""

    # 2. Child stalls without reading 256 KiB stdin -> hits deadline cleanly instead of blocking forever
    t0 = time.monotonic()
    rc2, _, _, timed_out2 = dream_runner._run_subprocess_with_pgkill(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin_text=large_cjk_prompt,
        cwd=tmp_path,
        env={},
        timeout_seconds=5,
    )
    elapsed = time.monotonic() - t0
    assert timed_out2 is True
    assert rc2 == -1
    assert elapsed < 12.0


# ---------------------------------------------------------------------------
# P1-13: Expired meetings excluded + voice_fast_path pins meeting_event_ids
# ---------------------------------------------------------------------------
def test_p1_13_expired_meetings_blocked_and_voice_fast_path_pins_meeting_revs(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms()
        t_start = now - 30 * 60_000
        t_end = t_start + 15 * 60_000

        # Expired meeting whose valid_until > t_start but valid_until <= now
        ev_exp_mtg = store.ingest_event(
            RawEventIn(
                source="calendar.local",
                kind="calendar_event",
                t_start=t_start,
                t_end=t_end,
                valid_until=now - 60_000,
                actor="self",
                content={"title": "Expired Standup", "text": "Expired meeting"},
                context={"attendees": ["Alice", "Bob"]},
                provenance={"connector": "cal", "source_id": "mtg-exp-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        # Active overlapping meeting
        ev_live_mtg = store.ingest_event(
            RawEventIn(
                source="calendar.local",
                kind="calendar_event",
                t_start=t_start,
                t_end=t_end,
                valid_until=now + 3_600_000,
                actor="self",
                content={"title": "Live Architecture Review", "text": "Active meeting"},
                context={"attendees": ["Carol", "Dave"]},
                provenance={"connector": "cal", "source_id": "mtg-live-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        # Automatic unreviewed voice clip overlapping both
        ev_voice = store.ingest_event(
            _make_voice_event(
                sid="v-mtg-1",
                text="我们今天评审下模块接口设计。好的，我觉得可以按这个方案推进。",
                t_start=t_start + 60_000,
                t_end=t_start + 180_000,
                context={"capture_mode": "always_on"},
                spans=[
                    {"start_s": 0.0, "end_s": 5.0, "text": "我们今天评审下模块接口设计。", "speaker_slot": 1},
                    {"start_s": 5.5, "end_s": 10.0, "text": "好的，我觉得可以按这个方案推进。", "speaker_slot": 2},
                ],
            )
        )["event"]["id"]

        with store._tx(False) as conn:
            found = meeting_context.find_overlapping_meetings(
                conn, t_start=t_start + 60_000, t_end=t_start + 180_000
            )
        found_ids = [m["event_id"] for m in found]
        assert ev_live_mtg in found_ids
        assert ev_exp_mtg not in found_ids

        # Direct _rank_overlapping_meetings check
        ranked = meeting_context._rank_overlapping_meetings(
            [
                {
                    "event_id": ev_exp_mtg,
                    "source": "calendar.local",
                    "topic": "Expired",
                    "t_start": t_start,
                    "t_end": t_end,
                    "_valid_until": now - 10_000,
                }
            ],
            t_start=t_start + 60_000,
            t_end=t_start + 180_000,
            exclude_id=ev_voice,
            grace_ms=300_000,
            limit=3,
        )
        assert ranked == []

        # voice_fast_path pins attached meeting_event_ids into evidence_revisions
        candidates, _, _ = voice_fast_path._find_pending_voice_candidates(
            store, now=now, lookback_hours=72
        )
        brief = voice_fast_path._prepare_voice_fast_path_brief(
            store,
            candidates,
            now=now,
            max_clips=10,
            force=True,
            min_clip_settle_seconds=0,
            run_key="voice-fast-test",
            dry_run=True,
        )
        assert brief["has_work"] is True
        assert ev_live_mtg in brief["evidence_revisions"]
        assert ev_exp_mtg not in brief["evidence_revisions"]

        # Downgrading attached meeting mid-inference MUST invalidate _validate_voice_inputs!
        store.update_raw_privacy(ev_live_mtg, "local_only")
        with pytest.raises(StaleCurationError):
            voice_fast_path._validate_voice_inputs(store, brief, force=True)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-14: triage_low_signal_episodes preserves pending dialogue voice episodes
# ---------------------------------------------------------------------------
def test_p1_14_triage_preserves_pending_dialogue_voice_episodes(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        t0 = now_ms() - 40 * 60_000
        turn_a = "下周的版本发布流程我们统一用自动化脚本检查。"
        turn_b = "没问题，我这边把校验清单也接入进去。"
        full = turn_a + turn_b
        res = store.ingest_event(
            _make_voice_event(
                sid="dlg-pending-1",
                text=full,
                t_start=t0,
                t_end=t0 + 20_000,
                context={"capture_mode": "always_on"},
                spans=[
                    {"start": 0.0, "end": 5.0, "text": turn_a, "speaker_slot": 1},
                    {"start": 5.5, "end": 10.0, "text": turn_b, "speaker_slot": 2},
                ],
            )
        )
        ep_id = res["episode_id"]
        ev_id = res["event"]["id"]
        _set_voice_context(
            store,
            ev_id,
            {
                "speaker_assessment": "dialogue",
                "speaker_evidence": [[0, len(turn_a)], [len(turn_a), len(full)]],
                "voice_dialogue_l3_pending": True,
            },
        )

        triage = store.triage_low_signal_episodes(min_age_minutes=15)
        assert ep_id not in triage["triaged_ids"]
        assert store.get_episode(ep_id)["status"] == "pending_curation"

        brief = dream_runner.prepare_daily_dream_brief(store, dry_run=True, auto_triage_noise=True)
        assert ev_id in brief["dialogue_l3_evidence_ids"]
        assert store.get_episode(ep_id)["status"] == "pending_curation"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P2 & P3 Fixes
# ---------------------------------------------------------------------------
def test_p2_legacy_readonly_db_missing_expires_at(tmp_path: Path) -> None:
    hub_dir = tmp_path / "legacy_hub"
    store = HubStore(hub_dir)
    ev_id = store.ingest_event(
        RawEventIn(
            source="notes.manual",
            kind="note",
            t_start=now_ms(),
            actor="self",
            project="leg",
            content={"title": "Legacy", "text": "Legacy memory source"},
            provenance={"connector": "test", "source_id": "leg-1"},
            privacy={"tier": "shareable"},
        )
    )["event"]["id"]
    store.save_manual_memory(
        {"title": "Legacy Pref", "body": "Prefer deterministic checks.", "kind": "preference", "project": "leg", "evidence_ids": [ev_id]},
        sync_md=False,
    )
    store.close()

    # Recreate memories table WITHOUT expires_at column to simulate pre-migration read-only DB
    con = sqlite3.connect(hub_dir / "hub.sqlite3")
    con.execute("PRAGMA foreign_keys=OFF")
    con.executescript(
        """
        CREATE TABLE memories_old AS SELECT
            id, title, body, kind, project, origin, tags_json, privacy_tier,
            needs_review, deleted, curated_by, revision, created_at, updated_at
        FROM memories;
        DROP TABLE memories;
        ALTER TABLE memories_old RENAME TO memories;
        """
    )
    con.commit()
    con.close()

    ro = HubStore(hub_dir, read_only=True)
    try:
        mems = ro.list_memories(agent=True)
        assert len(mems) == 1 and mems[0]["title"] == "Legacy Pref"
        sim = ro.find_similar_memories("Legacy Pref", "deterministic checks", project="leg", agent=True)
        assert len(sim) == 1
    finally:
        ro.close()


def test_p2_revert_dream_diff_syncs_fts_edges_vectors_and_privacy_propagation(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        now = now_ms()
        ev1 = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 2000,
                actor="self",
                project="sync-proj",
                content={"title": "Sync", "text": "Use AlphaProtocol for sync"},
                provenance={"connector": "test", "source_id": "sp-1"},
                privacy={"tier": "shareable"},
            )
        )
        ev_id = ev1["event"]["id"]
        ep_id = ev1["episode_id"]

        # 1. revert_dream_diff(updated) must update memories_fts, entity_edges, and purge stale semantic_vectors
        mem = store.save_manual_memory(
            {
                "title": "Sync Protocol",
                "body": "NEW_REVERTED_TOKEN_ZZZ via `legacy_engine.py`",
                "kind": "fact",
                "project": "sync-proj",
                "evidence_ids": [ev_id],
            },
            sync_md=False,
        )
        mid = mem["id"]
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO semantic_vectors(item_kind, item_id, model, dim, text_hash, vec_blob, updated_at) "
                "VALUES ('memory', ?, 'test-model', 2, 'h', X'0000000000000000', ?)",
                (mid, now),
            )
        diffs = store.record_dream_diff_batch(
            dream_run_key="rk-rev-1",
            changes=[
                {
                    "target_kind": "memory",
                    "target_id": mid,
                    "change_type": "updated",
                    "title": "Sync Protocol",
                    "summary": "Updated body",
                    "before_snapshot": "RESTORED_ORIGINAL_TOKEN_AAA via `restore_engine.py`",
                    "after_snapshot": "NEW_REVERTED_TOKEN_ZZZ via `legacy_engine.py`",
                    "evidence_ids": [ev_id],
                }
            ],
        )
        store.revert_dream_diff(diffs[0]["id"])
        assert store.list_memories(q="RESTORED_ORIGINAL_TOKEN_AAA", agent=True)
        assert store.list_memories(q="NEW_REVERTED_TOKEN_ZZZ", agent=True) == []
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='memory' AND item_id=?",
                    (mid,),
                ).fetchone()[0]
                == 0
            )
            edges = {
                r[0]
                for r in conn.execute(
                    "SELECT entity FROM entity_edges WHERE item_kind='memory' AND item_id=?",
                    (mid,),
                )
            }
            assert "restore" in edges
            assert "legacy" not in edges

        # 2. _propagate_evidence_privacy cleans episodes_fts/entity_edges/semantic_vectors & escapes LIKE '_'
        dec_id = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "sync-proj",
                        "topic": "Dec",
                        "statement": "Decision statement",
                        "evidence_ids": [ev_id],
                    }
                ],
            ),
            sync_md=False,
        )["committed"]["decisions"][0]
        # Construct sibling episode_chunk whose ID differs only at '_' positions in ep_id (e.g. ep_... -> epX...)
        wildcard_sibling = ep_id.replace("_", "X") + "::0"
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO entity_edges(item_kind, item_id, entity, episode_id, weight) VALUES ('episode', ?, 'ent_ep', ?, 1.0)",
                (ep_id, ep_id),
            )
            conn.execute(
                "INSERT INTO entity_edges(item_kind, item_id, entity, episode_id, weight) VALUES ('decision', ?, 'ent_dec', '', 1.0)",
                (dec_id,),
            )
            conn.execute(
                "INSERT INTO semantic_vectors(item_kind, item_id, model, dim, text_hash, vec_blob, updated_at) "
                "VALUES ('decision', ?, 'm', 2, 'h', X'0000000000000000', ?)",
                (dec_id, now),
            )
            conn.execute(
                "INSERT INTO semantic_vectors(item_kind, item_id, model, dim, text_hash, vec_blob, updated_at) "
                "VALUES ('episode_chunk', ?, 'm', 2, 'h', X'0000000000000000', ?)",
                (f"{ep_id}::0", now),
            )
            conn.execute(
                "INSERT INTO semantic_vectors(item_kind, item_id, model, dim, text_hash, vec_blob, updated_at) "
                "VALUES ('episode_chunk', ?, 'm', 2, 'h', X'0000000000000000', ?)",
                (wildcard_sibling, now),
            )

        store.update_raw_privacy(ev_id, "local_only")
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM episodes_fts WHERE episode_id=?", (ep_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM entity_edges WHERE item_kind='episode' AND item_id=?", (ep_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM entity_edges WHERE item_kind='decision' AND item_id=?", (dec_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='decision' AND item_id=?", (dec_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='episode_chunk' AND item_id=?", (f"{ep_id}::0",)).fetchone()[0] == 0
            # Unrelated sibling whose chars happen to match unescaped '_' MUST survive!
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='episode_chunk' AND item_id=?", (wildcard_sibling,)).fetchone()[0] == 1
    finally:
        store.close()


def test_p2_secret_pii_tags_rec262_detected_in_context_health(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        new_tags = (
            "stripe_key",
            "google_api_key",
            "linear_api_key",
            "supabase_key",
            "groq_key",
            "huggingface_token",
            "perplexity_key",
            "xai_key",
            "slack_token",
        )
        now = now_ms()
        with store._tx(True) as conn:
            for idx, tag in enumerate(new_tags):
                ev_json = json.dumps({"privacy": {"tier": "shareable", "pii_tags": [tag]}})
                conn.execute(
                    """INSERT INTO raw_events(
                           id, source, connector, source_id, kind, t_start, t_end, t_observed,
                           actor, privacy_tier, title, body_text, body_char_len, event_json,
                           deleted, revision, created_at, updated_at
                       ) VALUES (?, 'notes.manual', 'c', ?, 'note', ?, ?, ?, 'self', 'shareable',
                                 't', 'b', 1, ?, 0, 1, ?, ?)""",
                    (f"ev_sec_{idx:02d}", f"sec-{idx}", now, now, now, ev_json, now, now),
                )
        health = store.get_context_health()
        assert health["dimensions"]["privacy_integrity"]["metrics"]["secret_tier_leaks"] == len(new_tags)

        # Also verify unmigrated fallback (without idx_raw_active_secret_leaks) reports all 9!
        with store._tx(True) as conn:
            conn.execute("DROP INDEX IF EXISTS idx_raw_active_secret_leaks")
        health_fb = store.get_context_health()
        assert health_fb["dimensions"]["privacy_integrity"]["metrics"]["secret_tier_leaks"] == len(new_tags)
    finally:
        store.close()


def test_p2_shadow_clone_copies_blobs_and_memory(tmp_path: Path) -> None:
    src = tmp_path / "src_hub"
    dst = tmp_path / "shadow_hub"
    store = HubStore(src)
    try:
        ms = md_memory.MarkdownMemoryStore(src / "memory")
        ms.upsert_card(title="Shadow Card", body="Shadow card content.", kind="preference")
        digest_sha, _ = store.blobs.put_text("long blob payload for shadow clone")
    finally:
        store.close()

    res = dream_checkpoints.clone_hub_for_shadow_dream(src, dst)
    assert res["ok"] is True
    assert "blobs" in res["copied_meta"] and "memory" in res["copied_meta"]
    assert (dst / "memory" / "MEMORY.md").is_file()
    shadow_store = HubStore(dst, read_only=True)
    try:
        assert shadow_store.blobs.verify_blob_text(digest_sha) == "long blob payload for shadow clone"
    finally:
        shadow_store.close()


def test_p2_dream_runner_oserror_failover_stdin_argv_and_no_dead_mcp_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connect_test_agents
) -> None:
    # 1. gemini and agy MUST NOT place prompt_text on argv; both use stdin_text
    secret_brief = "PERSONAL_BRIEF_NEVER_ON_ARGV_777 " * 500
    for kind in ("gemini", "agy"):
        argv, stdin_text = dream_runner._build_cli_invocation(
            kind,
            executable=f"/bin/{kind}",
            prompt_text=secret_brief,
            timeout_seconds=120,
        )
        assert all("PERSONAL_BRIEF_NEVER_ON_ARGV_777" not in tok for tok in argv)
        assert stdin_text == secret_brief

    # 2. OSError (e.g. ENOENT/E2BIG) on first runner cleanly fails over to second runner & writes NO mcp_curator.json
    store = HubStore(tmp_path / "hub")
    connect_test_agents(store.data_dir, "claude_code", "antigravity")
    try:
        seeded = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now_ms() - 30 * 60_000,
                actor="self",
                project="fo-proj",
                content={"title": "Failover", "text": "Decided to verify OSError runner failover cleanly."},
                provenance={"connector": "test", "source_id": "oserr-1"},
                privacy={"tier": "shareable"},
            )
        )
        ev_id = seeded["event"]["id"]
        ep_id = seeded["episode_id"]
        dream_runner.save_dream_config(
            tmp_path / "hub",
            {"enabled": True, "runner_mode": "auto", "model_tier": "standard"},
        )
        monkeypatch.setattr(
            "context_hub.dream_runner._which_cli",
            lambda name: f"/bin/{name}" if name in {"claude", "agy"} else None,
        )
        tried: list[str] = []

        def _oserr_then_ok(argv, *, stdin_text, cwd, env, timeout_seconds, fast_abort_markers=()):
            exe = Path(argv[0]).name
            tried.append(exe)
            if exe == "claude":
                raise OSError("ENOENT simulated")
            assert stdin_text and "OSError runner failover" in stdin_text
            assert all("OSError runner failover" not in tok for tok in argv)
            payload = {
                "summary": "Recovered via agy after OSError",
                "episodes": [{"episode_id": ep_id, "title": "Failover", "summary": "ok", "evidence_ids": [ev_id]}],
                "decisions": [],
                "memories": [],
            }
            return 0, json.dumps({"response": json.dumps(payload)}), "", False

        monkeypatch.setattr("context_hub.dream_runner._run_subprocess_with_pgkill", _oserr_then_ok)
        res = dream_runner.run_daily_dream(store, trigger="manual", force=True)
        assert res["ok"] is True
        assert tried == ["claude", "agy"]
        run_dir = Path(res["run"]["brief_path"]).parent
        assert not (run_dir / "mcp_curator.json").exists()
    finally:
        store.close()


def test_p2_dream_backfill_voice_lock_cluster_isolation_and_md_first(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_bf"
    ms = md_memory.MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Init Card", body="Markdown-first active.", kind="preference")
    store = HubStore(hub_dir)
    try:
        # 1. Active voice_fast_path.lock blocks backfill
        vlock = dream_runner.DreamRunLock(
            hub_dir,
            run_key="voice-fast-busy",
            filename=dream_runner.VOICE_FAST_PATH_LOCK_FILENAME,
        )
        assert vlock.acquire() is True
        try:
            res_locked = dream_backfill.run_historical_dream_backfill(
                store, mode="incremental", dry_run=False
            )
            assert res_locked["ok"] is False and res_locked["status"] == "locked"
        finally:
            vlock.release()

        # 2. Markdown-First active: backfill skips recreating deprecated markdown/wiki/ AND isolates cluster checkpoints
        t0 = now_ms() - 48 * 3_600_000
        for proj in ("proj-good", "proj-bad"):
            for i in range(6):
                store.ingest_event(
                    RawEventIn(
                        source="ai_chat",
                        kind="chat_turn",
                        t_start=t0 + i * 3_600_000,
                        actor="self",
                        project=proj,
                        content={"title": f"{proj} {i}", "text": f"Architecture decision {i} for {proj} " + ("detail " * 80)},
                        provenance={"connector": "test", "source_id": f"{proj}-{i}"},
                        privacy={"tier": "shareable"},
                    )
                )

        # Force 2 shards per cluster by keeping shard_max_episodes=4 (6 episodes -> 2 shards), then fail reduce ONLY for proj-bad!
        reduce_seen: list[str] = []
        lock_r = threading.Lock()

        def _fake_caller(sys_prompt: str, user_prompt: str, max_tokens: int):
            if "Cluster Playbook Reducer" in sys_prompt or "chronological_shards" in user_prompt:
                data = json.loads(user_prompt)
                c_slug = data.get("cluster_slug", "")
                with lock_r:
                    reduce_seen.append(c_slug)
                if c_slug == "proj-bad":
                    raise RuntimeError("Simulated cluster reduce failure")
                return {
                    "display_name": c_slug,
                    "summary": "Reduced ok",
                    "standing_rules": [],
                    "verified_workflows": [],
                    "pitfalls_and_fixes": [],
                    "decisions": [],
                    "superseded_history": [],
                    "project_profile": {},
                    "reusable_skill": {"enabled": False},
                    "global_spillover": [],
                    "user_focus_hints": [],
                }, {"prompt_tokens": 10, "completion_tokens": 5}
            return {
                "episodes": [],
                "standing_rules": [],
                "verified_workflows": [],
                "pitfalls_and_fixes": [],
                "candidate_decisions": [],
                "superseded_history": [],
                "project_signal": {},
                "global_spillover": [],
                "user_focus_hints": [],
            }, {"prompt_tokens": 10, "completion_tokens": 5}

        with pytest.raises(RuntimeError, match="Cluster reduce incomplete"):
            dream_backfill.run_historical_dream_backfill(
                store,
                mode="incremental",
                shard_max_episodes=2,
                concurrency=2,
                auto_triage_noise=False,
                reconcile_projects=False,
                llm_caller=_fake_caller,
            )
        # Even though proj-bad failed concurrently, proj-good's playbook.json checkpoint MUST be written!
        good_playbooks = list(hub_dir.rglob("proj_good-*/playbook.json"))
        bad_playbooks = list(hub_dir.rglob("proj_bad-*/playbook.json"))
        assert len(good_playbooks) == 1
        assert len(bad_playbooks) == 0
        assert not (hub_dir / "markdown").exists()
    finally:
        store.close()


def test_p2_wiki_v6_uri_symlinks_and_escaping_links(tmp_path: Path) -> None:
    # DB path with special URI characters ('#', '?') must open cleanly via .as_uri()
    special_dir = tmp_path / "hub #1?test"
    store = HubStore(special_dir)
    try:
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="wp",
                content={"title": "Note", "text": "Clean engineering note."},
                provenance={"connector": "test", "source_id": "w6-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        wiki_dir = tmp_path / "wiki"
        wiki_dir.mkdir()
        outside = tmp_path / "outside.md"
        outside.write_text("# Outside\n", encoding="utf-8")

        # Card with escaping relative link ../outside.md
        (wiki_dir / "project_escape.md").write_text(
            "---\n"
            "name: Escape\n"
            "description: Escaping link test\n"
            "type: project\n"
            "status: confirmed\n"
            'as_of: "2026-12-25"\n'
            "sources:\n"
            f"  - {ev_id}\n"
            "---\n\n"
            "See [outside](../outside.md).\n",
            encoding="utf-8",
        )
        # Symlinked .md inside wiki_dir
        (wiki_dir / "project_symlink.md").symlink_to(outside)
        (wiki_dir / "MEMORY.md").write_text("# Memory\n", encoding="utf-8")

        res = wiki_v6.lint_wiki_v6(wiki_dir, store.db_path, check_projection=False)
        assert res["ok"] is False
        assert any("SYMLINK_FORBIDDEN" in e for e in res["errors"])
        assert any("LINK_ESCAPES_WIKI_DIR" in e for e in res["errors"])
    finally:
        store.close()


def test_p3_core_platform_neutrality() -> None:
    # privacy.DEFAULT_CHANNEL_POLICIES has no hardcoded third-party IM brand names
    rules_blob = json.dumps(privacy.DEFAULT_CHANNEL_POLICIES, ensure_ascii=False).lower()
    for brand in ("wechat", "微信", "飞书", "telegram", "slack"):
        assert brand not in rules_blob

    # Unknown external messaging source still fails closed to local_only
    tier, _ = privacy.resolve_privacy_tier(
        {"source": "custom_im", "content": {"text": "hello"}, "privacy": {}},
        privacy.DEFAULT_CHANNEL_POLICIES,
    )
    assert tier == "local_only"

    # models.RawEventIn accepts lowercase single-token & namespaced sources without hardcoding brand names
    ev = models.RawEventIn(
        source="custom_im",
        kind="message",
        t_start=now_ms(),
        provenance={"connector": "test", "source_id": "n-1"},
    )
    assert ev.source == "custom_im"

    # dream_backfill._SYSTEM_NOTIFICATION_NOISE_RE has no hardcoded WeChat UI strings
    pat = dream_backfill._SYSTEM_NOTIFICATION_NOISE_RE.pattern
    for token in ("服务号", "公众号", "订阅号消息", "文件传输助手", "折叠置顶聊天"):
        assert token not in pat


# ---------------------------------------------------------------------------
# Follow-up Gap #1: meeting_context enforces rm_voice_allowed / eligible_voice
# ---------------------------------------------------------------------------
def test_followup_gap1_meeting_context_enforces_voice_gate_single_and_batch(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_gap1")
    try:
        now = now_ms()
        base = now - 600_000

        def _put_v(sid: str, offset_s: int, text: str, ctx: dict, *, valid_until: int | None = None) -> str:
            return store.ingest_event(
                RawEventIn(
                    source="voice",
                    kind="transcript_segment",
                    t_start=base + offset_s * 1000,
                    t_end=base + (offset_s + 5) * 1000,
                    valid_until=valid_until,
                    actor="unknown",
                    content={"title": text[:40], "text": text},
                    context={"session_id": "sess_gap1", **ctx},
                    provenance=models.Provenance(connector="record-for-agent", source_id=sid),
                    privacy=models.Privacy(tier="shareable"),
                )
            )["event"]["id"]

        ev_elig_prev = _put_v("g1-elig-prev", 0, "前序已确认的人工记录讨论。", {"capture_mode": "manual"})
        ev_unverified_prev = _put_v(
            "g1-unver-prev", 20, "UNVERIFIED_ALWAYS_ON_LEAK_111", {"capture_mode": "always_on"}
        )
        ev_target_1 = _put_v("g1-target-1", 40, "核心目标片段一。", {"capture_mode": "manual"})
        ev_target_2 = _put_v("g1-target-2", 45, "核心目标片段二。", {"capture_mode": "manual"})
        ev_ambient_next = _put_v(
            "g1-amb-next",
            55,
            "AMBIENT_MEDIA_LEAK_222",
            {"capture_mode": "always_on"},
        )
        # Simulate Hub speaker review stamping `speaker_assessment="ambient_media"` on a voice row
        with store._tx(True) as conn:
            row_amb = conn.execute("SELECT event_json FROM raw_events WHERE id=?", (ev_ambient_next,)).fetchone()
            ev_obj = json.loads(row_amb["event_json"])
            ev_obj.setdefault("context", {})["speaker_assessment"] = "ambient_media"
            conn.execute(
                "UPDATE raw_events SET event_json=? WHERE id=?",
                (json.dumps(ev_obj, ensure_ascii=False), ev_ambient_next),
            )
        ev_broadcast_next = _put_v(
            "g1-bcast-next",
            60,
            "欢迎来到本期播客，关注不迷路，BROADCAST_LEAK_333。",
            {"capture_mode": "always_on", "markers": [{"offset": 1.0}]},
        )
        ev_forged_next = _put_v(
            "g1-forged-next",
            65,
            "FORGED_VERDICT_LEAK_444",
            {"capture_mode": "always_on"},
        )
        # Simulate stale/forged `speaker_assessment="personal_note"` without markers/verification
        with store._tx(True) as conn:
            for eid_tag in (ev_broadcast_next, ev_forged_next):
                row_f = conn.execute("SELECT event_json FROM raw_events WHERE id=?", (eid_tag,)).fetchone()
                ev_obj = json.loads(row_f["event_json"])
                ev_obj.setdefault("context", {})["speaker_assessment"] = "personal_note"
                conn.execute(
                    "UPDATE raw_events SET event_json=? WHERE id=?",
                    (json.dumps(ev_obj, ensure_ascii=False), eid_tag),
                )
        long_blob_text = "BLESSED_BLOB_TAIL_555 " + ("后续人工确认跟进记录。" * 140)
        ev_elig_next_blob = _put_v("g1-elig-next-blob", 80, long_blob_text, {"capture_mode": "manual"})

        # Tier long_blob_text into L0.5 blobs so 4-arg rm_voice_allowed + blob resolution are exercised
        store.compact_l1_index(dry_run=False, vacuum=False)

        with store._tx(False) as conn:
            # 1. Single-row path: find_adjacent_voice_context
            surr = meeting_context.find_adjacent_voice_context(
                conn,
                raw_id=ev_target_1,
                t_start=base + 40_000,
                t_end=base + 45_000,
                session_id="sess_gap1",
                allow_local_only=False,
            )
            assert surr["prev"]["id"] == ev_elig_prev
            assert surr["next"]["id"] == ev_target_2

            surr_t2 = meeting_context.find_adjacent_voice_context(
                conn,
                raw_id=ev_target_2,
                t_start=base + 45_000,
                t_end=base + 50_000,
                session_id="sess_gap1",
                allow_local_only=False,
            )
            assert surr_t2["prev"]["id"] == ev_target_1
            assert surr_t2["next"]["id"] == ev_elig_next_blob
            assert "BLESSED_BLOB_TAIL_555" in surr_t2["next"]["excerpt"]
            dump_single = json.dumps([surr, surr_t2], ensure_ascii=False)
            for forbidden in (
                ev_unverified_prev,
                ev_ambient_next,
                ev_broadcast_next,
                ev_forged_next,
                "UNVERIFIED_ALWAYS_ON_LEAK_111",
                "AMBIENT_MEDIA_LEAK_222",
                "BROADCAST_LEAK_333",
                "FORGED_VERDICT_LEAK_444",
            ):
                assert forbidden not in dump_single

            # 2. Multi-row batch prefetch path: build_voice_speaker_context_bundles
            rows = conn.execute(
                "SELECT id, source, kind, t_start, t_end, episode_id, event_json FROM raw_events WHERE id IN (?, ?)",
                (ev_target_1, ev_target_2),
            ).fetchall()
            bundles = meeting_context.build_voice_speaker_context_bundles(conn, rows, allow_local_only=False)
            assert bundles[ev_target_1]["surrounding_context"]["prev"]["id"] == ev_elig_prev
            assert bundles[ev_target_2]["surrounding_context"]["next"]["id"] == ev_elig_next_blob
            dump_batch = json.dumps(bundles, ensure_ascii=False)
            for forbidden in (
                ev_unverified_prev,
                ev_ambient_next,
                ev_broadcast_next,
                ev_forged_next,
                "UNVERIFIED_ALWAYS_ON_LEAK_111",
                "AMBIENT_MEDIA_LEAK_222",
                "BROADCAST_LEAK_333",
                "FORGED_VERDICT_LEAK_444",
            ):
                assert forbidden not in dump_batch

        # 3. Missing blob fails closed (never leaks truncated snippet of missing blob)
        for p in (tmp_path / "hub_gap1" / "blobs").rglob("*.txt"):
            p.unlink()
        with store._tx(False) as conn:
            surr_after = meeting_context.find_adjacent_voice_context(
                conn,
                raw_id=ev_target_2,
                t_start=base + 45_000,
                t_end=base + 50_000,
                session_id="sess_gap1",
                allow_local_only=False,
            )
            assert "next" not in surr_after
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Follow-up Gap #2: Reverse Markdown-First in dream_runner Stage-1
# ---------------------------------------------------------------------------
def test_followup_gap2_reverse_md_first_dream_runner_reads_memory_dir(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_gap2_dream"
    store = HubStore(hub_dir)
    try:
        ms = md_memory.MarkdownMemoryStore(hub_dir / "memory")
        ms.reindex_toc()
        now = now_ms()

        ev_share = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 300_000,
                actor="self",
                project="apollo",
                content={"title": "Apollo chat", "text": "We should standardize release checks for Apollo."},
                context={"role": "user", "session_id": "s_g2"},
                provenance=models.Provenance(connector="test", source_id="g2-share"),
                privacy=models.Privacy(tier="shareable"),
            )
        )["event"]["id"]
        ev_priv = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now - 200_000,
                actor="self",
                project="apollo",
                content={"title": "Private", "text": "PRIVATE_EVIDENCE_ONLY_999"},
                provenance=models.Provenance(connector="test", source_id="g2-priv"),
                privacy=models.Privacy(tier="local_only"),
            )
        )["event"]["id"]

        # Seed a SQLite memory & decision (mirrored to memory/), then archive them directly in MarkdownMemoryStore
        committed = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "apollo",
                        "topic": "Archived SQL Decision",
                        "statement": "ARCHIVED_DECISION_MUST_NOT_APPEAR_777",
                        "evidence_ids": [ev_share],
                    }
                ],
                memories=[
                    {
                        "title": "Archived SQL Memory",
                        "body": "ARCHIVED_MEMORY_MUST_NOT_APPEAR_666",
                        "kind": "fact",
                        "project": "apollo",
                        "evidence_ids": [ev_share],
                    }
                ],
            )
        )["committed"]
        ms.archive_card(committed["decisions"][0], reason="Owner archived in Markdown Lens")
        ms.archive_card(committed["memories"][0], reason="Owner archived in Markdown Lens")

        # Create manual Markdown-only cards directly in memory/ (no SQLite rows) + expired + private-cited cards
        ms.upsert_card(
            title="Manual MD Preference",
            body="MANUAL_MD_PREF_VISIBLE_123: Prefer pure-white editorial layout.",
            kind="preference",
            project="apollo",
            evidence_ids=[ev_share],
        )
        ms.upsert_card(
            title="Manual MD Decision",
            body="MANUAL_MD_DEC_VISIBLE_456: Ship beta via immutable GitHub releases.",
            kind="decision",
            project="apollo",
            evidence_ids=[ev_share],
        )
        ms.upsert_card(
            title="User Profile",
            body="MANUAL_USER_PROFILE_VISIBLE_789: Local-first engineering founder.",
            kind="user_profile",
            rel_path="user/profile.md",
            evidence_ids=[ev_share],
        )
        ms.upsert_card(
            title="Expired MD Card",
            body="EXPIRED_MD_CARD_HIDDEN_000",
            kind="commitment",
            project="apollo",
            expires_at="2020-01-01",
            evidence_ids=[ev_share],
        )
        ms.upsert_card(
            title="Private Cited MD Card",
            body="PRIVATE_CITED_MD_HIDDEN_111",
            kind="fact",
            project="apollo",
            evidence_ids=[ev_priv],
        )

        # New pending episode so Stage-1 brief has work and can apply a payload cleanly
        ev_new = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 60_000,
                actor="self",
                project="apollo",
                content={"title": "Followup", "text": "Keep release scripts deterministic across CI runs."},
                context={"role": "user", "session_id": "s_g2_new"},
                provenance=models.Provenance(connector="test", source_id="g2-new"),
                privacy=models.Privacy(tier="shareable"),
            )
        )["event"]["id"]

        brief = dream_runner.prepare_daily_dream_brief(
            store, allow_local_only=False, expand_on_empty=False, dry_run=True
        )
        prompt = brief["prompt_text"]
        assert "MANUAL_MD_PREF_VISIBLE_123" in prompt
        assert "MANUAL_MD_DEC_VISIBLE_456" in prompt
        assert "MANUAL_USER_PROFILE_VISIBLE_789" in prompt
        assert "ARCHIVED_DECISION_MUST_NOT_APPEAR_777" not in prompt
        assert "ARCHIVED_MEMORY_MUST_NOT_APPEAR_666" not in prompt
        assert "EXPIRED_MD_CARD_HIDDEN_000" not in prompt
        assert "PRIVATE_CITED_MD_HIDDEN_111" not in prompt
        assert committed["memories"][0] not in brief["inventory_memory_ids"]
        assert committed["decisions"][0] not in brief["inventory_decision_ids"]

        # Applying a structured payload must NOT fail check_curation_inputs on Markdown-only cards!
        ep_id = store.get_raw(ev_new)["episode_id"]
        dream_runner._apply_structured_dream_payload(
            store,
            brief=brief,
            parsed={
                "summary": "Reviewed deterministic CI note",
                "episodes": [
                    {
                        "episode_id": ep_id,
                        "title": "Deterministic CI",
                        "summary": "Keep release scripts deterministic.",
                        "evidence_ids": [ev_new],
                    }
                ],
                "decisions": [],
                "memories": [],
            },
            curator_agent="autodream:test",
            allow_local_only=False,
        )
    finally:
        store.close()


def test_followup_gap2_dream_runner_large_inventory_revisions_and_backfill_ev_validation(
    tmp_path: Path,
) -> None:
    # 1. Over 40 legacy rows must retain the source revision and a current file hash.
    hub_rev = tmp_path / "hub_gap2_revs"
    store_rev = HubStore(hub_rev)
    try:
        ms_rev = md_memory.MarkdownMemoryStore(hub_rev / "memory")
        assert not store_rev.markdown_authority
        now = now_ms()
        ev_r = store_rev.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 120_000,
                actor="self",
                project="apollo",
                content={"title": "Rev test", "text": "Testing revision lookup past 40 SQLite rows."},
                context={"role": "user", "session_id": "s_rev"},
                provenance=models.Provenance(connector="test", source_id="rev-1"),
                privacy=models.Privacy(tier="shareable"),
            )
        )["event"]["id"]

        # Seed 5 older memories prefixed 'aaa_' (sort early in MD) + 42 newer prefixed 'zzz_' (fill SQLite top-40)
        early_ids: list[str] = []
        for i in range(5):
            mid = store_rev.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="autodream:test",
                    memories=[
                        {
                            "title": f"aaa_early_mem_{i:02d}",
                            "body": f"Early auto-curated memory {i}.",
                            "kind": "preference",
                            "project": "apollo",
                            "evidence_ids": [ev_r],
                        }
                    ],
                )
            )["committed"]["memories"][0]
            early_ids.append(mid)
        for i in range(42):
            store_rev.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="autodream:test",
                    memories=[
                        {
                            "title": f"zzz_later_mem_{i:02d}",
                            "body": f"Later auto-curated memory {i}.",
                            "kind": "preference",
                            "project": "apollo",
                            "evidence_ids": [ev_r],
                        }
                    ],
                )
            )
        with store_rev._tx() as conn:
            migrated_versions = dict(conn.execute("SELECT id, revision FROM memories"))
        assert len(migrated_versions) == 47
        ms_rev.reindex_toc()
        md_memory_bridge.sync_sqlite_to_markdown_memory(store_rev)
        assert store_rev.markdown_authority
        assert len(ms_rev.list_cards(kind="preference")) == 47
        brief_rev = dream_runner.prepare_daily_dream_brief(
            store_rev, allow_local_only=False, expand_on_empty=False, dry_run=True
        )
        entries = ms_rev.load_manifest()["entries"]
        assert not brief_rev["memory_revisions"]
        for mid in early_ids:
            card = ms_rev.get_card(mid)
            assert entries[card.rel_path]["sqlite_revision"] == migrated_versions[mid]
            assert brief_rev["md_memory_shas"][mid] == card.sha256
            assert mid in brief_rev["inventory_memory_ids"], f"Mislabeled {mid} as manual"
        with store_rev._tx() as conn:
            assert dict(conn.execute("SELECT id, revision FROM memories")) == migrated_versions
    finally:
        store_rev.close()

    # 2. Bug #6 regression: dream_backfill under allow_local_only=True filters deleted/vault/nonexistent MD evidence_ids
    hub_bf = tmp_path / "hub_gap2_backfill"
    store_bf = HubStore(hub_bf)
    try:
        ms_bf = md_memory.MarkdownMemoryStore(hub_bf / "memory")
        ms_bf.reindex_toc()
        now = now_ms()
        ev_live = store_bf.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 300_000,
                actor="self",
                project="apollo",
                content={"title": "Live", "text": "Live shareable turn for backfill."},
                context={"role": "user", "session_id": "s_bf_1"},
                provenance=models.Provenance(connector="test", source_id="bf-live"),
                privacy=models.Privacy(tier="shareable"),
            )
        )["event"]["id"]
        ev_deleted = store_bf.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="chat_turn",
                t_start=now - 290_000,
                actor="self",
                project="apollo",
                content={"title": "Del", "text": "Soon deleted turn."},
                context={"role": "user", "session_id": "s_bf_del"},
                provenance=models.Provenance(connector="test", source_id="bf-del"),
                privacy=models.Privacy(tier="shareable"),
            )
        )["event"]["id"]
        ev_vault = store_bf.ingest_event(
            RawEventIn(
                source="vault",
                kind="vault_receipt",
                t_start=now - 280_000,
                actor="self",
                content={"title": "Vault receipt", "text": "Vault catalog entry."},
                provenance=models.Provenance(connector="vault-for-agent", source_id="bf-vault"),
                privacy=models.Privacy(tier="redacted"),
            )
        )["event"]["id"]
        store_bf.delete_raw(ev_deleted)

        # Hand-craft active MD card citing live + deleted + vault + nonexistent IDs in manifest
        card = ms_bf.upsert_card(
            title="Hand-edited Backfill Card",
            body="Mentions live and stale evidence.",
            kind="fact",
            project="apollo",
            evidence_ids=[ev_live],
        )
        manifest = ms_bf.load_manifest()
        manifest["entries"][card.rel_path]["evidence_ids"] = [
            ev_live,
            ev_deleted,
            ev_vault,
            "ev_01ZZZZZZZZZZZZZZZZZZZZZZZZ",
        ]
        ms_bf._save_manifest(manifest)

        # Backfill Stage-1 with allow_local_only=True MUST NOT fail evidence_revisions() on stale/vault/missing IDs
        res_bf = dream_backfill.run_historical_dream_backfill(
            store_bf,
            mode="incremental",
            allow_local_only=True,
            dry_run=True,
        )
        assert res_bf["status"] in {"dry_run", "ok", "noop"}
    finally:
        store_bf.close()
