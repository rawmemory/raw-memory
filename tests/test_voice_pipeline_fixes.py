"""Targeted regression tests for the voice consumption pipeline fixes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from context_collectors.audio.speaker_turns import AnonymousTurns
from context_hub.audio_highlights import highlighted_excerpt
from context_hub.audio_narrative import classify_ambient_media_signal
from context_hub.dream_runner import (
    _apply_structured_dream_payload,
    prepare_daily_dream_brief,
    save_dream_config,
)
from context_hub.models import RawEventIn, now_ms
from context_hub.speaker_review import (
    MAX_VOICE_REVIEW_RETRIES,
    _has_exchange,
    _judge,
    _pair_gap_ok,
    _valid_dialogue_turn_pairs,
    _valid_pair,
    daily_audio_batch,
    review_hint,
    supported_assessment,
)
from context_hub.store import HubStore
from context_hub.voice_calendar import closing_dates_match, date_conflicts, moment_dates_match
from context_hub.voice_fast_path import (
    DEFAULT_FAILURE_BACKOFF_SECONDS,
    MAX_FAILURE_BACKOFF_SECONDS,
    VOICE_FAST_PATH_STATE_FILENAME,
    _effective_backoff_seconds,
    _find_pending_voice_candidates,
    has_due_voice_fast_path,
    run_voice_fast_path,
)


def _ensure_retry_attempts_col(store: HubStore) -> None:
    """Ensure `attempts` column exists in test DBs whether or not store.py migration has landed."""
    with store._tx(True) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(voice_review_retries)").fetchall()}
        if "attempts" not in cols:
            conn.execute(
                "ALTER TABLE voice_review_retries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1"
            )


def _ingest_voice(
    store: HubStore,
    *,
    sid: str,
    text: str,
    spans: list[dict[str, Any]],
    age_minutes: int = 20,
    tier: str = "shareable",
    extra_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    end_ms = now_ms() - int(age_minutes * 60_000)
    start_ms = end_ms - 45_000
    ctx: dict[str, Any] = {
        "session_id": sid,
        "capture_mode": "always_on",
        "source_device": "iphone",
        "duration_seconds": 45.0,
        "speech_ratio": 0.65,
        "time_zone": "Asia/Shanghai",
        **(extra_ctx or {}),
    }
    return store.ingest_event(
        RawEventIn(
            source="voice",
            kind="transcript_segment",
            actor="unknown",
            t_start=start_ms,
            t_end=end_ms,
            privacy={"tier": tier},
            provenance={"connector": "test.voice", "source_id": sid},
            content={"title": text[:40], "text": text, "spans": spans},
            context=ctx,
        )
    )


def _row_for_hint(payload: dict[str, Any], body_text: str) -> dict[str, Any]:
    return {"event_json": json.dumps(payload, ensure_ascii=False), "body_text": body_text}


# ---------------------------------------------------------------------------
# 1. speaker_turns.py: 0.8s minimum utterance length
# ---------------------------------------------------------------------------


def test_speaker_turns_0_8s_retention_and_abstain_below_threshold() -> None:
    class StubExtractor:
        def __init__(self, vectors: list[list[float]]) -> None:
            self._vectors = iter(vectors)

        def create_stream(self) -> StubExtractor:
            return self

        def accept_waveform(self, rate: int, samples: Any) -> None:
            assert rate == 16_000

        def input_finished(self) -> None:
            pass

        def is_ready(self, stream: Any) -> bool:
            return True

        def compute(self, stream: Any) -> list[float]:
            return next(self._vectors)

    extractor = StubExtractor(
        [
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.98, 0.02, 0.0],
            [0.4, 0.0, 0.92],  # cosine=0.40 in ambiguous [0.28, 0.45) band -> abstain
        ]
    )
    turns = AnonymousTurns(extractor)
    assert turns.identify(range(12_799), 16_000) is None
    assert turns.identify(range(12_800), 16_000) == 1
    assert turns.identify(range(14_400), 16_000) == 2
    assert turns.identify(range(12_800), 16_000) == 1
    assert turns.identify(range(16_000), 16_000) is None


# ---------------------------------------------------------------------------
# 2. speaker_review.py: intervening None-slot gap handling + review_hint/judge agreement
# ---------------------------------------------------------------------------


def test_intervening_none_slot_spans_accepted_up_to_bounds() -> None:
    q = "我们周五带样品过去，你几点方便？"
    a = "我下午三点在办公室等你。"

    # 1, 2, and 3 intervening unslotted spans (within 48 alnum and 12s)
    for fillers in (
        [{"text": "嗯。", "start": 4.2, "end": 4.6}],
        [
            {"text": "嗯。", "speaker_slot": None, "start": 4.2, "end": 4.6},
            {"text": "我想想。", "speaker_slot": None, "start": 5.0, "end": 6.0},
        ],
        [
            {"text": "嗯", "speaker_slot": None, "start": 4.2, "end": 4.5},
            {"text": "让我想一下周五大概要干嘛", "speaker_slot": None, "start": 5.0, "end": 8.0},
            {"text": "好的没问题", "speaker_slot": None, "start": 9.0, "end": 11.0},
        ],
    ):
        spans = [
            {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
            *fillers,
            {"text": a, "speaker_slot": 2, "start": 16.0, "end": 19.0},  # exact 12.0s delta
        ]
        body = " ".join(s["text"] for s in spans)
        payload = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans}}

        assert _pair_gap_ok(spans, 0, len(spans) - 1, body, len(q), body.index(a)) is True
        assert _valid_pair(payload, body, (q, a)) is True
        assert _has_exchange(payload, body) is True
        assert _valid_dialogue_turn_pairs(payload, body, body) == [(1, 2)]

        hint = review_hint(_row_for_hint(payload, body), body)
        assert "verdict ∈ dialogue / uncertain / ambient_media" in hint
        assert "reply_turn must be 2 if present" in hint

        ranges: list[list[int]] = []
        verdict = _judge(
            {
                "scene": "exchange",
                "audience": "participants",
                "verdict": "dialogue",
                "quote_turn": 1,
                "reply_turn": 2,
            },
            payload,
            body,
            body,
            ranges=ranges,
        )
        assert verdict == "dialogue"
        assert len(ranges) == 2

        saved_payload = {
            "context": {
                "capture_mode": "always_on",
                "speaker_assessment": "dialogue",
                "speaker_evidence": ranges,
            },
            "content": {"spans": spans},
        }
        assert supported_assessment(saved_payload, body, purpose="moment") is True
        legacy_payload = {
            "context": {"capture_mode": "always_on", "speaker_assessment": "dialogue"},
            "content": {"spans": spans},
        }
        assert supported_assessment(legacy_payload, body, purpose="moment") is True


def test_valid_pair_handles_duplicate_short_filler_before_exchange() -> None:
    q = "周三的样品单你核对了吗？"
    a = "已经核对完了，数量都对得上。"
    spans = [
        {"text": "嗯", "speaker_slot": None, "start": 0.1, "end": 0.4},
        {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
        {"text": "嗯", "speaker_slot": None, "start": 4.2, "end": 4.5},
        {"text": a, "speaker_slot": 2, "start": 5.0, "end": 8.0},
    ]
    body = " ".join(s["text"] for s in spans)
    payload = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans}}
    assert _valid_pair(payload, body, (q, a)) is True
    assert _has_exchange(payload, body) is True


def test_intervening_gap_rejections_preserve_security_invariants() -> None:
    q = "我们周五带样品过去，你几点方便？"
    a = "我下午三点在办公室等你。"

    # 1. Attributed 3rd speaker in between (even if duplicated in excerpt so _turns skips it!)
    dup = "重复插话内容"
    spans_third = [
        {"text": dup, "speaker_slot": 3, "start": 0.0, "end": 1.0},
        {"text": q, "speaker_slot": 1, "start": 1.2, "end": 4.0},
        {"text": dup, "speaker_slot": 3, "start": 4.2, "end": 5.0},
        {"text": a, "speaker_slot": 2, "start": 5.5, "end": 8.0},
    ]
    body_third = " ".join(s["text"] for s in spans_third)
    payload_third = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans_third}}
    assert _valid_pair(payload_third, body_third, (q, a)) is False
    assert _valid_dialogue_turn_pairs(payload_third, body_third, body_third) == []
    assert "dialogue" not in review_hint(_row_for_hint(payload_third, body_third), body_third)
    assert (
        _judge(
            {
                "scene": "exchange",
                "audience": "participants",
                "verdict": "dialogue",
                "quote_turn": 1,
                "reply_turn": 2,
            },
            payload_third,
            body_third,
            body_third,
        )
        is None
    )

    # 2. Too many intervening unslotted spans (4 > 3)
    spans_4 = [
        {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
        {"text": "嗯", "speaker_slot": None, "start": 4.2, "end": 4.4},
        {"text": "啊", "speaker_slot": None, "start": 4.6, "end": 4.8},
        {"text": "哦", "speaker_slot": None, "start": 5.0, "end": 5.2},
        {"text": "好", "speaker_slot": None, "start": 5.4, "end": 5.6},
        {"text": a, "speaker_slot": 2, "start": 6.0, "end": 9.0},
    ]
    body_4 = " ".join(s["text"] for s in spans_4)
    payload_4 = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans_4}}
    assert _valid_pair(payload_4, body_4, (q, a)) is False
    assert _has_exchange(payload_4, body_4) is False
    assert "dialogue" not in review_hint(_row_for_hint(payload_4, body_4), body_4)

    # 3. Over 48 alphanumeric chars in gap (49 alnum)
    long_filler = "a" * 49
    spans_alnum = [
        {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
        {"text": long_filler, "speaker_slot": None, "start": 4.2, "end": 7.0},
        {"text": a, "speaker_slot": 2, "start": 7.5, "end": 10.0},
    ]
    body_alnum = " ".join(s["text"] for s in spans_alnum)
    payload_alnum = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans_alnum}}
    assert _valid_pair(payload_alnum, body_alnum, (q, a)) is False
    assert _has_exchange(payload_alnum, body_alnum) is False
    assert "dialogue" not in review_hint(_row_for_hint(payload_alnum, body_alnum), body_alnum)

    # 4. Time gap > 12.0s (12.1s) and negative delta
    for right_start_t in (16.1, 3.5):
        spans_time = [
            {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
            {"text": "嗯。", "speaker_slot": None, "start": 4.2, "end": 4.6},
            {"text": a, "speaker_slot": 2, "start": right_start_t, "end": right_start_t + 3.0},
        ]
        body_time = " ".join(s["text"] for s in spans_time)
        payload_time = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans_time}}
        assert _valid_pair(payload_time, body_time, (q, a)) is False
        assert _has_exchange(payload_time, body_time) is False
        assert "dialogue" not in review_hint(_row_for_hint(payload_time, body_time), body_time)

    # 5. Unspanned / corrupted text inside gap not accounted for by None-slot spans
    spans_corrupt = [
        {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
        {"text": "嗯。", "speaker_slot": None, "start": 4.2, "end": 4.6},
        {"text": a, "speaker_slot": 2, "start": 5.0, "end": 8.0},
    ]
    body_corrupt = f"{q} 偷塞未归属句子 嗯。 {a}"
    payload_corrupt = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans_corrupt}}
    assert _valid_pair(payload_corrupt, body_corrupt, (q, a)) is False
    assert _has_exchange(payload_corrupt, body_corrupt) is False
    assert "dialogue" not in review_hint(_row_for_hint(payload_corrupt, body_corrupt), body_corrupt)


def test_review_hint_valid_pairs_agreement_and_acoustic_telemetry() -> None:
    spans = [
        {"text": "先确认一下今天的议程。", "speaker_slot": 1, "start": 0.0, "end": 3.0},
        {"text": "第一项是看样机进度。", "speaker_slot": 1, "start": 3.2, "end": 6.0},
        {"text": "嗯。", "speaker_slot": None, "start": 6.1, "end": 6.4},
        {"text": "样机已经在深圳工厂发货了。", "speaker_slot": 2, "start": 7.0, "end": 10.0},
        {"text": "预计周五上午就能送到。", "speaker_slot": 1, "start": 10.5, "end": 13.0},
    ]
    body = " ".join(s["text"] for s in spans)
    payload = {
        "context": {
            "capture_mode": "always_on",
            "snr_db": 15.4,
            "speech_seconds": 25.0,
            "duration_seconds": 50.0,
        },
        "content": {"spans": spans},
    }
    valid_pairs = _valid_dialogue_turn_pairs(payload, body, body)
    assert valid_pairs == [(2, 3), (3, 4)]

    hint = review_hint(_row_for_hint(payload, body), body)
    assert "verdict ∈ dialogue / uncertain / ambient_media" in hint
    assert "valid_pairs=#2->#3,#3->#4" in hint
    assert "snr=15.4dB" in hint
    assert "vad=0.50" in hint

    for left_turn, right_turn in valid_pairs:
        assert (
            _judge(
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "quote_turn": left_turn,
                    "reply_turn": right_turn,
                },
                payload,
                body,
                body,
            )
            == "dialogue"
        )

    # Non-numeric / bool / NaN telemetry must be omitted cleanly
    bad_telemetry_payload = {
        "context": {
            "capture_mode": "always_on",
            "snr_db": float("nan"),
            "speech_seconds": True,
            "duration_seconds": 0,
        },
        "content": {"spans": spans},
    }
    bad_hint = review_hint(_row_for_hint(bad_telemetry_payload, body), body)
    assert "snr=" not in bad_hint
    assert "vad=" not in bad_hint

    # Short < 3 alnum turn cannot pass _locate -> neither review_hint nor _judge allows dialogue
    short_spans = [
        {"text": "我们周五带样品过去，你几点方便？", "speaker_slot": 1, "start": 0.0, "end": 3.0},
        {"text": "好。", "speaker_slot": 2, "start": 3.5, "end": 4.0},
    ]
    short_body = " ".join(s["text"] for s in short_spans)
    short_payload = {"context": {"capture_mode": "always_on"}, "content": {"spans": short_spans}}
    assert _valid_dialogue_turn_pairs(short_payload, short_body, short_body) == []
    assert "dialogue" not in review_hint(_row_for_hint(short_payload, short_body), short_body)
    assert (
        _judge(
            {
                "scene": "exchange",
                "audience": "participants",
                "verdict": "dialogue",
                "quote_turn": 1,
                "reply_turn": 2,
            },
            short_payload,
            short_body,
            short_body,
        )
        is None
    )

    # More than 8 valid pairs -> valid_pairs hint caps output at 8
    many_spans = [
        {
            "text": f"第{i:02d}轮核对样机进展。",
            "speaker_slot": 1 if i % 2 == 0 else 2,
            "start": float(i * 3),
            "end": float(i * 3 + 2),
        }
        for i in range(12)
    ]
    many_body = " ".join(s["text"] for s in many_spans)
    many_payload = {"context": {"capture_mode": "always_on"}, "content": {"spans": many_spans}}
    many_hint = review_hint(_row_for_hint(many_payload, many_body), many_body)
    assert "valid_pairs=" in many_hint
    pair_str = many_hint.split("valid_pairs=", 1)[1].split(";", 1)[0]
    assert len(pair_str.split(",")) == 8


# ---------------------------------------------------------------------------
# 3. audio_highlights.py: 420-char excerpt centering on late 2nd speaker
# ---------------------------------------------------------------------------


def test_highlighted_excerpt_centers_on_late_second_speaker() -> None:
    intro_spans = [
        {
            "text": f"前期独白第{i:02d}段背景铺垫内容。",
            "speaker_slot": 1,
            "start": float(i * 4),
            "end": float(i * 4 + 3),
        }
        for i in range(40)
    ]
    late_q = "这里切换到真实现场讨论，下周二能验收吗？"
    late_a = "完全没问题，下周二下午就能验收。"
    spans = [
        *intro_spans,
        {"text": late_q, "speaker_slot": 1, "start": 200.0, "end": 204.0},
        {"text": "嗯。", "speaker_slot": None, "start": 204.2, "end": 204.5},
        {"text": late_a, "speaker_slot": 2, "start": 205.0, "end": 208.0},
        {"text": "收尾补充说明继续记录一下细节。", "speaker_slot": 1, "start": 209.0, "end": 212.0},
    ]
    body = " ".join(s["text"] for s in spans)
    assert len(body) > 420
    assert late_q not in body[:420]

    payload = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans}}
    excerpt = highlighted_excerpt(payload, body, 420)
    assert excerpt is not None
    assert len(excerpt) <= 420
    assert late_q in excerpt and late_a in excerpt

    hint = review_hint(_row_for_hint(payload, body), excerpt)
    assert "dialogue" in hint
    pairs = _valid_dialogue_turn_pairs(payload, excerpt, body)
    assert pairs
    first_t, second_t = pairs[0]
    assert (
        _judge(
            {
                "scene": "exchange",
                "audience": "participants",
                "verdict": "dialogue",
                "quote_turn": first_t,
                "reply_turn": second_t,
            },
            payload,
            excerpt,
            body,
        )
        == "dialogue"
    )

    # Prefix already containing 2 distinct speakers returns None as before
    early_spans = [
        {"text": "第一句话是甲方提的。", "speaker_slot": 1, "start": 0.0, "end": 2.0},
        {"text": "第二句话是乙方回的。", "speaker_slot": 2, "start": 2.5, "end": 4.0},
        *intro_spans,
    ]
    early_body = " ".join(s["text"] for s in early_spans)
    assert len(early_body) > 420
    assert (
        highlighted_excerpt(
            {"context": {"capture_mode": "always_on"}, "content": {"spans": early_spans}},
            early_body,
            420,
        )
        is None
    )


# ---------------------------------------------------------------------------
# 4. audio_narrative.py: Silero-VAD low speech ratio filter
# ---------------------------------------------------------------------------


def test_silero_vad_low_signal_filter() -> None:
    low_vad = {
        "body_text": "嗯好的可以",
        "context": {"speech_seconds": 12.0, "duration_seconds": 600.0},
    }
    res = classify_ambient_media_signal(low_vad)
    assert res == {"is_low_signal": True, "reason": "low_vad_speech_ratio", "category": "silence"}

    # Rich text (>= 30 normalized chars) is NOT discarded despite low VAD ratio
    rich_text = {
        "body_text": "这段十分钟录音里只有最后二十秒是有效对话，我们约好周五下午三点在深圳会议室复盘整个发布方案。",
        "context": {"speech_seconds": 15.0, "duration_seconds": 600.0},
    }
    assert classify_ambient_media_signal(rich_text)["is_low_signal"] is False

    # User bookmark overrides low VAD filter
    marked = {
        "body_text": "嗯好的可以",
        "context": {
            "speech_seconds": 5.0,
            "duration_seconds": 600.0,
            "markers": [{"offsetSeconds": 10.0}],
        },
    }
    assert classify_ambient_media_signal(marked)["is_low_signal"] is False

    # Normal VAD ratio (>= 0.05) passes
    normal_vad = {
        "body_text": "嗯好的可以",
        "context": {"speech_seconds": 35.0, "duration_seconds": 600.0},
    }
    assert classify_ambient_media_signal(normal_vad)["is_low_signal"] is False

    # Bool / zero duration ignored safely
    bad_ctx = {
        "body_text": "嗯好的可以",
        "context": {"speech_seconds": False, "duration_seconds": 600.0},
    }
    assert classify_ambient_media_signal(bad_ctx)["is_low_signal"] is False


# ---------------------------------------------------------------------------
# 5. voice_calendar.py: closing same-day time-of-day allowances vs strict date checks
# ---------------------------------------------------------------------------


def test_voice_calendar_closing_allows_same_day_periods_while_rejecting_dates_and_clocks(
    tmp_path: Path,
) -> None:
    ev = {
        "body_text": "把语音管线的几个边界条件全部修完了。",
        "t_start": now_ms() - 60_000,
        "t_end": now_ms() - 30_000,
        "context": {"capture_mode": "manual", "time_zone": "Asia/Shanghai"},
    }
    assert closing_dates_match("凌晨还在打磨语音管线，晚上顺利收尾。", [ev]) is True
    assert closing_dates_match("早上上午中午下午傍晚都在推进。", [ev]) is True
    assert closing_dates_match("Morning, noon, afternoon, evening, midnight wrap-up.", [ev]) is True

    # Explicit dates / weekdays / relative days / clock times MUST still be rejected
    assert closing_dates_match("周四就能送达。", [ev]) is False
    assert closing_dates_match("明天继续推进。", [ev]) is False
    assert closing_dates_match("下午14:00开会。", [ev]) is False
    assert closing_dates_match("凌晨三点完成。", [ev]) is False

    # moment_dates_match allows same-day periods (aligned with closing_dates_match),
    # while still rejecting ungrounded dates/clocks; date_conflicts MUST NOT be weakened
    assert moment_dates_match(ev, {"headline": "凌晨修完管线", "summary": "凌晨推进。"}) is True
    assert moment_dates_match(ev, {"headline": "凌晨三点完成", "summary": "凌晨三点完成。"}) is False
    assert moment_dates_match(ev, {"headline": "明天修完管线", "summary": "周四推进。"}) is False

    store = HubStore(tmp_path / "hub")
    try:
        eid = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="transcript_segment",
                actor="self",
                t_start=ev["t_start"],
                t_end=ev["t_end"],
                privacy={"tier": "shareable"},
                provenance={"connector": "test.voice", "source_id": "cal-period"},
                content={"text": ev["body_text"], "spans": [{"text": ev["body_text"], "start": 0, "end": 5}]},
                context=ev["context"],
            )
        )["event"]["id"]
        with store._tx(False) as conn:
            assert date_conflicts(conn, [([eid], "凌晨修管线", ev["body_text"])]) == {eid}
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. Retry cap, dialogue L3 pending pass-through, backoff fix, unseen bypass & closings
# ---------------------------------------------------------------------------


def test_retry_attempts_cap_and_unseen_bypasses_no_verdicts_backoff(tmp_path: Path) -> None:
    assert MAX_VOICE_REVIEW_RETRIES == 3
    assert _effective_backoff_seconds(DEFAULT_FAILURE_BACKOFF_SECONDS, 6) == MAX_FAILURE_BACKOFF_SECONDS

    store = HubStore(tmp_path / "hub")
    try:
        _ensure_retry_attempts_col(store)
        save_dream_config(store.data_dir, {"enabled": True, "runner_mode": "auto"})

        ev_poison = _ingest_voice(
            store,
            sid="poison-clip",
            text="单人自言自语但模型每次都不给判定。",
            spans=[{"text": "单人自言自语但模型每次都不给判定。", "speaker_slot": 1, "start": 1.0, "end": 5.0}],
            age_minutes=30,
        )
        poison_id = ev_poison["event"]["id"]

        # Fail 1 -> attempts == 1, status == no_verdicts_applied
        r1 = run_voice_fast_path(
            store, force=True, runner_fn=lambda _b, _p: {"summary": "empty", "audio_attributions": []}
        )
        assert r1["status"] == "no_verdicts_applied"
        with store._tx(False) as conn:
            row = conn.execute(
                "SELECT seq, attempts FROM voice_review_retries WHERE raw_id=?", (poison_id,)
            ).fetchone()
            assert row["attempts"] == 1
            seq1 = row["seq"]

        # With ONLY retried poison clip, fast path stays in backoff
        assert has_due_voice_fast_path(store) is False
        res_bo = run_voice_fast_path(store, runner_fn=lambda _b, _p: {})
        assert res_bo["status"] == "skipped_backoff"

        # Now a brand-new settled UNSEEN clip arrives -> bypasses no_verdicts_applied backoff!
        t1 = "新到的真实对话，我们明天上午十点对一下需求？"
        t2 = "好的，十点在会议室见。"
        ev_new = _ingest_voice(
            store,
            sid="unseen-clip",
            text=f"{t1} {t2}",
            spans=[
                {"text": t1, "speaker_slot": 1, "start": 1.0, "end": 4.0},
                {"text": t2, "speaker_slot": 2, "start": 4.5, "end": 7.0},
            ],
            age_minutes=20,
        )
        new_id = ev_new["event"]["id"]
        new_ep_id = ev_new["episode_id"]

        assert has_due_voice_fast_path(store) is True

        # Real error (`failed`) MUST still enforce backoff even when unseen clip exists!
        state_path = store.data_dir / VOICE_FAST_PATH_STATE_FILENAME
        saved_state = json.loads(state_path.read_text(encoding="utf-8"))
        state_path.write_text(
            json.dumps({**saved_state, "last_status": "failed"}), encoding="utf-8"
        )
        assert has_due_voice_fast_path(store) is False
        assert run_voice_fast_path(store, runner_fn=lambda _b, _p: {})["status"] == "skipped_backoff"

        # `no_verdicts_applied` with unseen clip STILL respects min_interval_seconds after a recent success!
        state_path.write_text(
            json.dumps({**saved_state, "last_success_at_ms": now_ms() - 60_000}), encoding="utf-8"
        )
        assert has_due_voice_fast_path(store) is False
        assert run_voice_fast_path(store, runner_fn=lambda _b, _p: {})["status"] == "skipped_interval"

        # Restore `no_verdicts_applied` and verify unseen clip runs, tags dialogue L3 pending,
        # closes pure-voice dialogue episode to curated, and saves grounded `凌晨` closing!
        state_path.write_text(json.dumps(saved_state), encoding="utf-8")
        seen_prompts: list[str] = []

        def _review_new(brief: dict[str, Any], prompt: str) -> dict[str, Any]:
            seen_prompts.append(prompt)
            return {
                "summary": "核验新对话并生成收尾",
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": new_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": new_id,
                        "scene_title": "需求对齐",
                        "headline": "约好十点对需求",
                        "summary": "双方约定明天上午十点在会议室对需求。",
                        "verbatim_quote": t1,
                    }
                ],
                "nightly_closings": [
                    {"evidence_ids": [new_id], "text": "凌晨整理并敲定了明天上午十点的需求沟通。"}
                ],
            }

        r_ok = run_voice_fast_path(store, runner_fn=_review_new)
        assert r_ok["ok"] is True
        assert r_ok["status"] == "succeeded"
        assert r_ok["verdicts"] == {"dialogue": 1}
        assert r_ok["moments_saved"] == 1
        assert "nightly_closings" in seen_prompts[0]
        assert "Optionally emit concise `nightly_closings`" in seen_prompts[0]

        with store._tx(False) as conn:
            new_ctx = json.loads(
                conn.execute("SELECT event_json FROM raw_events WHERE id=?", (new_id,)).fetchone()[0]
            )["context"]
            assert new_ctx["speaker_assessment"] == "dialogue"
            assert new_ctx.get("voice_dialogue_l3_pending") is True
            assert conn.execute("SELECT status FROM episodes WHERE id=?", (new_ep_id,)).fetchone()[0] == "curated"

            # poison_id was also presented in the same batch and remained unanswered -> attempts == 2!
            row2 = conn.execute(
                "SELECT seq, attempts FROM voice_review_retries WHERE raw_id=?", (poison_id,)
            ).fetchone()
            assert row2["attempts"] == 2
            assert row2["seq"] > seq1

        # Verify grounded `凌晨` closing landed in mobile_narratives
        narr = json.loads(next((store.data_dir / "mobile_narratives").glob("*.json")).read_text())
        assert narr["nightly_closing"] == "凌晨整理并敲定了明天上午十点的需求沟通。"

        # Verify daily_audio_batch passes dialogue + voice_dialogue_l3_pending=True into `other`
        # and skips exhausted clips without manufacturing verdicts!
        with store._tx(False) as conn:
            raw_rows = conn.execute(
                "SELECT * FROM raw_events WHERE id IN (?, ?) ORDER BY t_start ASC",
                (poison_id, new_id),
            ).fetchall()
        other, chosen, deferred = daily_audio_batch(
            raw_rows, 10, {}, exhausted={poison_id}
        )
        assert [r["id"] for r in other] == [new_id]
        assert chosen == []
        assert deferred == 0

        # Fail poison clip a 3rd time -> attempts == MAX_VOICE_REVIEW_RETRIES (3) -> exhausted!
        r3 = run_voice_fast_path(
            store, force=True, runner_fn=lambda _b, _p: {"summary": "empty", "audio_attributions": []}
        )
        assert r3["status"] == "no_verdicts_applied"
        with store._tx(False) as conn:
            assert (
                conn.execute(
                    "SELECT attempts FROM voice_review_retries WHERE raw_id=?", (poison_id,)
                ).fetchone()["attempts"]
                == MAX_VOICE_REVIEW_RETRIES
            )

        candidates, _, exhausted_count = _find_pending_voice_candidates(
            store, now=now_ms(), lookback_hours=72
        )
        assert candidates == []
        assert exhausted_count == 1
        assert has_due_voice_fast_path(store, failure_backoff_seconds=0, min_interval_seconds=0) is False
        r4 = run_voice_fast_path(store, force=True, runner_fn=lambda _b, _p: {})
        assert r4["status"] == "skipped_empty"
        assert r4["exhausted_clips"] == 1
    finally:
        store.close()


def test_legacy_retry_table_without_attempts_column_falls_back_cleanly(tmp_path: Path) -> None:
    """Verify apply_reviews and _find_pending_voice_candidates work if `attempts` column is absent."""
    store = HubStore(tmp_path / "hub")
    try:
        # Rebuild voice_review_retries without `attempts` column if already present
        with store._tx(True) as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(voice_review_retries)").fetchall()}
            if "attempts" in cols:
                conn.execute("DROP TABLE voice_review_retries")
                conn.execute(
                    """CREATE TABLE voice_review_retries (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        raw_id TEXT NOT NULL UNIQUE REFERENCES raw_events(id) ON DELETE CASCADE,
                        episode_id TEXT NOT NULL
                    )"""
                )

        ev = _ingest_voice(
            store,
            sid="legacy-retry",
            text="兼容性测试语音片段内容。",
            spans=[{"text": "兼容性测试语音片段内容。", "speaker_slot": 1, "start": 1.0, "end": 4.0}],
            age_minutes=20,
        )
        clip_id = ev["event"]["id"]
        brief = prepare_daily_dream_brief(store, allow_local_only=False, expand_on_empty=False)
        assert clip_id in brief["valid_evidence_ids"]
        _apply_structured_dream_payload(
            store,
            parsed={"summary": "skip", "audio_attributions": []},
            brief=brief,
            curator_agent="autodream:test",
            allow_local_only=False,
        )
        candidates, retries, exhausted_count = _find_pending_voice_candidates(
            store, now=now_ms(), lookback_hours=72
        )
        assert [c["id"] for c in candidates] == [clip_id]
        assert retries[clip_id] >= 1
        assert exhausted_count == 0
    finally:
        store.close()


def test_batch2_edge_guards_timestamps_cursor_and_consec_fail_backoff(tmp_path: Path) -> None:
    q = "我们需要核对一下这周的实验数据。"
    a = "数据已经整理好了，可以直接评审。"

    # 1. pair_gap_ok fails closed when either timestamp is malformed (str / bool / NaN / negative)
    for bad_end, bad_start in (
        ("4.0", 5.0),
        (True, 5.0),
        (float("nan"), 5.0),
        (-1.0, 5.0),
        (4.0, None),
    ):
        spans_bad = [
            {"text": q, "speaker_slot": 1, "start": 1.0, "end": bad_end},
            {"text": "嗯。", "speaker_slot": None, "start": 4.2, "end": 4.5},
            {"text": a, "speaker_slot": 2, "start": bad_start, "end": 8.0},
        ]
        body_bad = " ".join(s["text"] for s in spans_bad)
        assert (
            _pair_gap_ok(spans_bad, 0, 2, body_bad, len(q), body_bad.index(a)) is False
        )

    # 2. Unslotted span whose text only appears far later MUST NOT jump cursor past genuine exchange
    spans_jump = [
        {"text": "不存在于前文的词", "speaker_slot": None, "start": 0.0, "end": 0.5},
        {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
        {"text": a, "speaker_slot": 2, "start": 4.5, "end": 7.0},
        {"text": "结尾顺便提到不存在于前文的词。", "speaker_slot": 1, "start": 8.0, "end": 10.0},
    ]
    body_jump = f"{q} {a} 结尾顺便提到不存在于前文的词。"
    payload_jump = {"context": {"capture_mode": "always_on"}, "content": {"spans": spans_jump}}
    assert _has_exchange(payload_jump, body_jump) is True

    # 3. Prefix containing only short filler slot-2 (`好。`) does NOT block centering on real late exchange
    filler_intro = [
        {"text": "前缀第一句话。", "speaker_slot": 1, "start": 0.0, "end": 1.0},
        {"text": "好。", "speaker_slot": 2, "start": 1.5, "end": 2.0},
        *[
            {
                "text": f"长独白铺垫第{i:02d}句。",
                "speaker_slot": 1,
                "start": float(10 + i * 3),
                "end": float(12 + i * 3),
            }
            for i in range(45)
        ],
        {"text": q, "speaker_slot": 1, "start": 200.0, "end": 204.0},
        {"text": a, "speaker_slot": 2, "start": 205.0, "end": 208.0},
    ]
    body_late = " ".join(s["text"] for s in filler_intro)
    assert len(body_late) > 420
    excerpt = highlighted_excerpt(
        {"context": {"capture_mode": "always_on"}, "content": {"spans": filler_intro}},
        body_late,
        420,
    )
    assert excerpt is not None
    assert q in excerpt and a in excerpt

    # 4. Negative speech_seconds MUST NOT falsely classify as silence
    assert (
        classify_ambient_media_signal(
            {"body_text": "嗯好的可以", "context": {"speech_seconds": -5.0, "duration_seconds": 600.0}}
        )["is_low_signal"]
        is False
    )

    # 5. Repeated no_verdicts_applied (consecutive_failures >= 2) enforces backoff even with unseen clip
    store = HubStore(tmp_path / "hub_bo")
    try:
        save_dream_config(store.data_dir, {"enabled": True, "runner_mode": "auto"})
        _ingest_voice(
            store,
            sid="unseen-settled",
            text=f"{q} {a}",
            spans=[
                {"text": q, "speaker_slot": 1, "start": 1.0, "end": 4.0},
                {"text": a, "speaker_slot": 2, "start": 4.5, "end": 7.0},
            ],
            age_minutes=20,
        )
        state_path = store.data_dir / VOICE_FAST_PATH_STATE_FILENAME
        state_path.write_text(
            json.dumps(
                {
                    "last_status": "no_verdicts_applied",
                    "last_failure_at_ms": now_ms() - 30_000,
                    "consecutive_failures": 2,
                }
            ),
            encoding="utf-8",
        )
        assert has_due_voice_fast_path(store) is False
        assert run_voice_fast_path(store, runner_fn=lambda _b, _p: {})["status"] == "skipped_backoff"
    finally:
        store.close()
