"""Tests for audio narrative L0 quote fidelity gate, ambient-media filter & timeline builder (REC-220)."""

from __future__ import annotations

from context_hub.audio_narrative import (
    build_fallback_timeline_days,
    classify_ambient_media_signal,
    validate_and_filter_timeline_day,
    verify_moment_quote_in_l0,
)


def test_verbatim_quote_fidelity_gate_exact_and_hallucination() -> None:
    l0 = "我觉得我们先做进 Record for Agent 2.0 版本，底层模块化留退路。"
    ok, reason = verify_moment_quote_in_l0("“我们先做进 Record for Agent 2.0 版本”", l0)
    assert ok is True
    assert reason == "exact_normalized_substring"

    bad_ok, bad_reason = verify_moment_quote_in_l0("我们一定要立刻拆分两个独立 App", l0)
    assert bad_ok is False
    assert bad_reason == "quote_not_found_in_l0"


def test_ambient_media_filter_catches_broadcast_and_keeps_real_conversation() -> None:
    podcast = {
        "body_text": "欢迎收听本期节目，喜欢的朋友记得点赞关注一键三连，接下来请听嘉宾分享。",
        "context": {"speech_ratio": 0.6},
    }
    res_pod = classify_ambient_media_signal(podcast)
    assert res_pod["is_low_signal"] is True
    assert res_pod["category"] == "ambient_media"

    # If user is explicitly present (multi-factor diarization), do not blindly discard
    user_talking = {
        "body_text": "我刚刚听播客说欢迎收听本期节目，其实这个方案挺有启发。",
        "context": {"speech_ratio": 0.4, "self_speaker_present": True},
    }
    res_user = classify_ambient_media_signal(user_talking)
    assert res_user["is_low_signal"] is False

    silence = {"body_text": "嗯", "context": {"speech_ratio": 0.02}}
    assert classify_ambient_media_signal(silence)["is_low_signal"] is True


def test_validate_timeline_drops_private_evidence_and_strips_hallucinated_quote() -> None:
    l0_map = {"ev_public_1": "下周三之前把移动端导出接口和单测全部补齐。"}
    doc = {
        "date": "2026-12-11",
        "scenes": [
            {
                "scene_id": "scn_1",
                "title": "下午工位",
                "moments": [
                    {
                        "moment_id": "m1",
                        "time_label": "14:10",
                        "headline": "补齐导出接口",
                        "summary": "计划下周三前完成导出接口和单测。",
                        "verbatim_quote": "下周三之前把移动端导出接口和单测全部补齐",
                        "evidence_id": "ev_public_1",
                    },
                    {
                        "moment_id": "m2",
                        "time_label": "14:15",
                        "headline": "编造金句测试",
                        "summary": "模型编造了一句未说过的原话。",
                        "verbatim_quote": "这句根本没在原文里出现过",
                        "evidence_id": "ev_public_1",
                    },
                    {
                        "moment_id": "m3",
                        "time_label": "14:20",
                        "headline": "私密对话",
                        "summary": "引用了未出现在共享 L0 中的私密证据。",
                        "verbatim_quote": "私密内容",
                        "evidence_id": "ev_local_only_999",
                    },
                ],
            }
        ],
    }

    cleaned, stats = validate_and_filter_timeline_day(doc, l0_map)
    assert stats["moments_dropped_private_or_missing"] == 1
    assert stats["quotes_verified"] == 1
    assert stats["quotes_stripped_unfaithful"] == 1
    moments = cleaned["scenes"][0]["moments"]
    assert len(moments) == 2
    assert moments[0]["verbatim_quote"] == "下周三之前把移动端导出接口和单测全部补齐"
    assert moments[1]["verbatim_quote"] is None


def test_fallback_timeline_clusters_by_time_gap_and_location() -> None:
    base = 1_796_958_000_000  # 2026-12-11 morning
    events = [
        {
            "id": "ev_1",
            "source_id": "seg-1",
            "t_start": base,
            "t_end": base + 60_000,
            "body_text": "早起讨论一下今天的功能排期和优先级。",
            "privacy_tier": "shareable",
            "context": {
                "time_zone": "Asia/Shanghai",
                "coarse_location_label": "家",
                "audio_relative_path": "Recordings/2026-12-11/1.m4a",
            },
        },
        {
            "id": "ev_2",
            "source_id": "seg-2",
            "t_start": base + 300_000,  # 5 min later, location changed -> new scene
            "t_end": base + 360_000,
            "body_text": "到公司之后先跑一遍全量单测再合并。",
            "privacy_tier": "shareable",
            "context": {
                "time_zone": "Asia/Shanghai",
                "coarse_location_label": "公司",
                "audio_relative_path": "Recordings/2026-12-11/2.m4a",
            },
        },
        {
            "id": "ev_priv",
            "source_id": "seg-3",
            "t_start": base + 400_000,
            "t_end": base + 460_000,
            "body_text": "私密内容绝不可进入时间线。",
            "privacy_tier": "local_only",
            "context": {"time_zone": "Asia/Shanghai"},
        },
    ]
    days = build_fallback_timeline_days(events)
    assert len(days) == 1
    doc = next(iter(days.values()))
    assert len(doc["scenes"]) == 2
    assert doc["scenes"][0]["location_hint"] == "家"
    assert doc["scenes"][1]["location_hint"] == "公司"
    all_ev_ids = [m["evidence_id"] for s in doc["scenes"] for m in s["moments"]]
    assert all_ev_ids == ["ev_1", "ev_2"]


def test_benign_quote_normalization_and_reviewed_turn_agreement(tmp_path) -> None:
    from context_hub.audio_curation import save_audio_moments
    from context_hub.audio_highlights import matches_reviewed_turn
    from context_hub.models import RawEventIn, now_ms
    from context_hub.store import HubStore

    l0 = "明天把样品交给小李，运费我出！细节：Record for Agent 2.0，可行吗？"
    # Benign whitespace collapsing, trailing ellipsis, and full/half-width `, . ? ! :`
    for ok_quote in (
        "明天把样品交给小李, 运费我出!",
        "明天把样品交给小李,运费我出!...",
        "细节: Record  for   Agent 2.0, 可行吗?…",
        "“明天把样品交给小李，运费我出…”",
    ):
        ok, reason = verify_moment_quote_in_l0(ok_quote, l0)
        assert ok is True, ok_quote
        assert reason == "exact_normalized_substring"

    # Strict fidelity invariants remain enforced
    for bad_quote in (
        "明天把样品交给小王，运费我出！",  # hallucinated word
        "明天把样品交给小李，运费我出？",  # punctuation kind mismatch (`?` vs `!`)
        "细节: record for agent 2.0",  # case mismatch
        "细节: Record for Agent 20",  # dropped decimal point
        "...",  # ellipsis only
    ):
        ok, _ = verify_moment_quote_in_l0(bad_quote, l0)
        assert ok is False, bad_quote

    # Decimal "." flanked by ASCII digits MUST NEVER match CJK full stop "。"
    assert verify_moment_quote_in_l0("预算增长3.5", "预算增长3。5分钟后继续")[0] is False
    assert verify_moment_quote_in_l0("预算增长3.5.", "预算增长3.5。")[0] is True

    # validate_and_filter_timeline_day canonicalizes benign quote back to exact literal L0 slice
    val_doc, val_stats = validate_and_filter_timeline_day(
        {
            "date": "2026-12-21",
            "scenes": [
                {
                    "scene_id": "scn_1",
                    "title": "工位同步",
                    "moments": [
                        {
                            "moment_id": "m1",
                            "evidence_id": "ev_canon",
                            "headline": "确认运费",
                            "summary": "确认运费。",
                            "verbatim_quote": "明天把样品交给小李, 运费我出!...",
                        }
                    ],
                }
            ],
        },
        {"ev_canon": l0},
    )
    assert val_stats["quotes_verified"] == 1
    assert val_doc["scenes"][0]["moments"][0]["verbatim_quote"] == "明天把样品交给小李，运费我出！"

    # matches_reviewed_turn uses the exact same benign normalization and blocks cross-turn quotes
    t1 = "明天把样品交给小李，运费我出！"
    t2 = "好的，我来跟进物流单号。"
    body = f"{t1} {t2}"
    ev = {
        "body_text": body,
        "context": {
            "capture_mode": "always_on",
            "speaker_assessment": "dialogue",
            "speaker_evidence": [[0, len(t1)], [len(t1) + 1, len(body)]],
        },
        "spans": [
            {"text": t1, "speaker_slot": 1, "start": 1.0, "end": 4.0},
            {"text": t2, "speaker_slot": 2, "start": 4.5, "end": 7.0},
        ],
    }
    assert matches_reviewed_turn(ev, "明天把样品交给小李, 运费我出!...") is True
    assert matches_reviewed_turn(ev, "好的, 我来跟进物流单号.") is True
    # Cross-turn spanning quote MUST still be rejected
    assert matches_reviewed_turn(ev, "运费我出！ 好的，我来跟进") is False

    # save_audio_moments canonicalizes benign quote to exact L0 substring and reports drop_reasons
    store = HubStore(tmp_path / "hub")
    try:
        ts = now_ms() - 30_000
        ing = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                t_start=ts,
                t_end=ts + 8_000,
                privacy={"tier": "shareable"},
                provenance={"connector": "test.voice", "source_id": "norm-1"},
                context={
                    "capture_mode": "always_on",
                    "time_zone": "Asia/Shanghai",
                },
                content={"title": t1, "text": body, "spans": ev["spans"]},
            )
        )
        eid = ing["event"]["id"]
        with store._tx(True) as conn:
            conn.execute(
                """UPDATE raw_events
                   SET event_json = json_set(
                       event_json,
                       '$.context.speaker_assessment', 'dialogue',
                       '$.context.speaker_evidence', json(?)
                   )
                   WHERE id = ?""",
                (f"[[0,{len(t1)}],[{len(t1) + 1},{len(body)}]]", eid),
            )

        drops_bad: dict[str, int] = {}
        assert (
            save_audio_moments(
                store,
                {
                    "audio_moments": [
                        {
                            "evidence_id": eid,
                            "scene_title": "样品交付",
                            "headline": "跨轮拼接",
                            "summary": "跨轮测试",
                            "verbatim_quote": "运费我出！ 好的，我来跟进",
                        }
                    ]
                },
                {eid},
                drop_reasons=drops_bad,
            )
            == 0
        )
        assert drops_bad == {"quote_not_in_reviewed_turn": 1}

        drops_ok: dict[str, int] = {}
        assert (
            save_audio_moments(
                store,
                {
                    "audio_moments": [
                        {
                            "evidence_id": eid,
                            "scene_title": "今天样品交付",
                            "headline": "运费由我承担",
                            "summary": "今天确认明天把样品交给小李，运费我出。",
                            "verbatim_quote": "明天把样品交给小李, 运费我出!...",
                        }
                    ]
                },
                {eid},
                drop_reasons=drops_ok,
            )
            == 1
        )
        assert drops_ok == {}
        import json

        saved_doc = json.loads(next((store.data_dir / "mobile_narratives").glob("*.json")).read_text())
        # Canonicalized to exact literal L0 substring for downstream audio anchoring
        assert saved_doc["scenes"][0]["moments"][0]["verbatim_quote"] == t1

        # nightly_closing_evidence_ids persisted, propagated across batches, and cleared on edit
        ing2 = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                t_start=ts + 60_000,
                t_end=ts + 68_000,
                privacy={"tier": "shareable"},
                provenance={"connector": "test.voice", "source_id": "norm-2"},
                context={"capture_mode": "always_on", "time_zone": "Asia/Shanghai"},
                content={
                    "title": "第二段同步",
                    "text": "我们顺便把测试脚本也补齐了。 好的，马上跑一遍。",
                    "spans": [
                        {"text": "我们顺便把测试脚本也补齐了。", "speaker_slot": 1, "start": 1.0, "end": 4.0},
                        {"text": "好的，马上跑一遍。", "speaker_slot": 2, "start": 4.5, "end": 7.0},
                    ],
                },
            )
        )
        eid2 = ing2["event"]["id"]
        t2_a = "我们顺便把测试脚本也补齐了。"
        t2_body = "我们顺便把测试脚本也补齐了。 好的，马上跑一遍。"
        with store._tx(True) as conn:
            conn.execute(
                """UPDATE raw_events
                   SET event_json = json_set(
                       event_json,
                       '$.context.speaker_assessment', 'dialogue',
                       '$.context.speaker_evidence', json(?)
                   )
                   WHERE id = ?""",
                (f"[[0,{len(t2_a)}],[{len(t2_a) + 1},{len(t2_body)}]]", eid2),
            )

        assert (
            save_audio_moments(
                store,
                {
                    "audio_moments": [
                        {
                            "evidence_id": eid,
                            "scene_title": "样品交付",
                            "headline": "运费由我承担",
                            "summary": "确认运费由我承担。",
                            "verbatim_quote": t1,
                        }
                    ],
                    "nightly_closings": [
                        {"evidence_ids": [eid], "text": "今天敲定了样品运费安排。"}
                    ],
                },
                {eid},
            )
            == 1
        )
        narr_path = next((store.data_dir / "mobile_narratives").glob("*.json"))
        doc1 = json.loads(narr_path.read_text())
        assert doc1["nightly_closing"] == "今天敲定了样品运费安排。"
        assert doc1["nightly_closing_evidence_ids"] == [eid]

        # Adding eid2 without nightly_closings preserves both nightly_closing and nightly_closing_evidence_ids
        assert (
            save_audio_moments(
                store,
                {
                    "audio_moments": [
                        {
                            "evidence_id": eid2,
                            "scene_title": "测试补齐",
                            "headline": "补齐测试脚本",
                            "summary": "顺便补齐测试脚本。",
                            "verbatim_quote": t2_a,
                        }
                    ],
                    "nightly_closings": [],
                },
                {eid2},
            )
            == 1
        )
        doc2 = json.loads(narr_path.read_text())
        assert doc2["nightly_closing"] == "今天敲定了样品运费安排。"
        assert doc2["nightly_closing_evidence_ids"] == [eid]

        # Revoking unrelated eid2 STILL keeps closing for eid in mobile export!
        from context_hub.mobile_export import export_mobile_snapshot

        store.update_raw_privacy(eid2, "local_only")
        mob_dir = tmp_path / "mobile_out"
        export_mobile_snapshot(store, mob_dir)
        tl = json.loads(next((mob_dir / "timeline").glob("*.json")).read_text())
        assert tl["nightly_closing"] == "今天敲定了样品运费安排。"

        # Correcting transcript of eid clears BOTH nightly_closing and nightly_closing_evidence_ids
        t1_new = "明天改由仓库直接寄出样品。"
        t1_new_body = f"{t1_new} {t2}"
        with store._tx(True) as conn:
            row_ej = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (eid,)).fetchone()[0]
            )
            row_ej["content"]["text"] = t1_new_body
            row_ej["content"]["spans"] = [
                {"text": t1_new, "speaker_slot": 1, "start": 1.0, "end": 4.0},
                {"text": t2, "speaker_slot": 2, "start": 4.5, "end": 7.0},
            ]
            row_ej["context"]["speaker_evidence"] = [[0, len(t1_new)], [len(t1_new) + 1, len(t1_new_body)]]
            conn.execute(
                "UPDATE raw_events SET body_text=?, event_json=? WHERE id=?",
                (t1_new_body, json.dumps(row_ej, ensure_ascii=False), eid),
            )
        assert (
            save_audio_moments(
                store,
                {
                    "audio_moments": [
                        {
                            "evidence_id": eid,
                            "scene_title": "样品交付",
                            "headline": "仓库直寄样品",
                            "summary": "改为仓库直接寄出。",
                            "verbatim_quote": t1_new,
                        }
                    ],
                    "nightly_closings": [],
                },
                {eid},
            )
            == 1
        )
        doc3 = json.loads(narr_path.read_text())
        assert doc3["nightly_closing"] is None
        assert "nightly_closing_evidence_ids" not in doc3
    finally:
        store.close()
