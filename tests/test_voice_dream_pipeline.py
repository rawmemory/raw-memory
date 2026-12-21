"""End-to-end curation of synthetic L0 audio, including stale evidence and attribution."""

from __future__ import annotations

import json
from pathlib import Path

from context_hub.audio_narrative import verify_moment_quote_in_l0
from context_hub.curation_rules import get_skill_entry, save_skill_entry
from context_hub.dream_runner import (
    _apply_structured_dream_payload,
    _build_stage2_synthesis_prompt,
    prepare_daily_dream_brief,
)
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.wiki_v6 import run_stage1_prescreen


def _voice(store: HubStore, sid: str, text: str, age: int, tier="shareable", **ctx) -> str:
    start = now_ms() - age * 60_000
    return store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            t_start=start,
            t_end=start + 60_000,
            privacy={"tier": tier},
            provenance={"connector": "test.voice", "source_id": sid},
            content={
                "title": text,
                "text": text,
                "spans": [{"text": text, "start": 12.5, "end": 18.25}],
            },
            context={"session_id": sid, "time_zone": "UTC", **ctx},
        )
    )["event"]["id"]


def _timeline(root: Path) -> list:
    return [json.loads(p.read_text()) for p in (root / "timeline").glob("*.json")]


def test_literal_quote_keeps_numeric_signs_punctuation_and_case() -> None:
    for bad in ("目标10分", "目标1.0分", "目标-1.0分？", "plan"):
        assert not verify_moment_quote_in_l0(bad, "目标-1.0分！Plan")[0]
    # Full-width vs half-width equivalent punctuation and trailing ellipsis are benign
    assert verify_moment_quote_in_l0("目标-1.0分!", "目标-1.0分！Plan")[0]
    assert verify_moment_quote_in_l0("目标-1.0分！...", "目标-1.0分！Plan")[0]


def test_brief_to_moments_to_mobile_with_edited_skill_and_revocation(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    out = tmp_path / "mobile"
    try:
        voice = _voice(store, "a", "明天把样品交给小李，运费我出。", 30)
        other = _voice(store, "b", "我们会留下这句未经整理的话。", 34)
        radio = _voice(store, "c", "欢迎收听本期节目，今天带你买车。", 65)
        silent = _voice(store, "d", "不可晋升的静音记录", 95, speech_ratio=0.01)
        private = _voice(store, "e", "不想公开的口头日记", 125, "local_only")
        skill = get_skill_entry("audio-narrative", store.data_dir)
        assert skill is not None and skill["kind"] == "builtin"
        save_skill_entry(
            store.data_dir, "audio-narrative", skill["raw_markdown"] + "\n用自己的话写标题。\n"
        )
        brief = prepare_daily_dream_brief(store, allow_local_only=True, expand_on_empty=False)
        assert set(brief["valid_evidence_ids"]) == {voice, other}
        stats = run_stage1_prescreen(store.db_path)
        assert stats["excluded_voice_noise"] == {"broadcast_media_cue": 1, "low_speech_ratio": 1}
        assert "用自己的话写标题" in brief["prompt_text"]
        assert not any(
            x in brief["prompt_text"] for x in (radio, silent, private, "带你买车", "口头日记")
        )
        stage2 = _build_stage2_synthesis_prompt(
            brief,
            {
                "episodes": [
                    {
                        "episode_id": "ep_test",
                        "evidence_ids": [voice],
                        "project": None,
                        "title": "试验",
                        "signal_score": 3,
                        "summary": "送样",
                        "candidate_notes": [],
                    }
                ]
            },
        )
        assert "明天把样品交给小李" in stage2
        assert "未经整理的话" not in stage2
        _apply_structured_dream_payload(
            store,
            parsed={
                "summary": "收下送样约定",
                "memories": [
                    {
                        "kind": "commitment",
                        "body": "寄出材料",
                        "title": "送样",
                        "evidence_ids": [voice],
                    },
                    {
                        "kind": "fact",
                        "body": "伪造事实",
                        "title": "越权拼接",
                        "evidence_ids": [private, voice],
                    },
                ],
                "audio_moments": [
                    {
                        "evidence_id": voice,
                        "headline": "寄出样品",
                        "summary": "我来承担运费。",
                        "verbatim_quote": "运费我出",
                        "audio_anchor": {"segment_id": "wrong", "offset_seconds": 33},
                    },
                    {"evidence_id": other, "headline": "无效记录", "verbatim_quote": "幻觉原话"},
                    {"evidence_id": private, "headline": "越权标题", "verbatim_quote": "口头日记"},
                ],
                "nightly_closings": [{"evidence_ids": [voice], "text": "今天说定了运费。"}],
            },
            brief=brief,
            curator_agent="autodream:test",
            allow_local_only=False,
        )
        export_mobile_snapshot(store, out)
        days = _timeline(out)
        moments = {m["evidence_id"]: m for d in days for s in d["scenes"] for m in s["moments"]}
        assert set(moments) == {voice, other}
        assert moments[voice]["headline"] == "寄出样品"
        assert moments[voice]["verbatim_quote"] == "运费我出"
        assert moments[voice]["audio_anchor"]["offset_seconds"] == 12.5
        assert moments[voice]["audio_anchor"]["segment_id"] == "a"
        assert moments[other]["verbatim_quote"] != "幻觉原话"
        assert any(d["nightly_closing"] == "今天说定了运费。" for d in days)
        assert {m["title"] for m in store.list_memories()} == {"送样"}
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM raw_events WHERE source='voice' AND deleted=0"
                ).fetchone()[0]
                == 5
            )
        store.update_raw_privacy(voice, "local_only")
        export_mobile_snapshot(store, out)
        raw = b"".join(p.read_bytes() for p in out.rglob("*") if p.is_file())
        assert not any(s.encode() in raw for s in ("送样", "运费", "口头日记", "带你买车", "越权"))
        assert "未经整理的话".encode() in raw
    finally:
        store.close()
