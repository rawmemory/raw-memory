"""A real recording ID cannot justify inventing a due date in an otherwise accurate promise."""

import datetime
import json

import pytest

from context_hub.audio_curation import save_audio_moments, transcript_hash
from context_hub.dream_runner import _apply_structured_dream_payload, prepare_daily_dream_brief
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

ORIGINAL = "我会寄出这份样品。"


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path / "hub")
    try:
        yield store
    finally:
        store.close()


def add(hub, text=ORIGINAL, *, zone="Asia/Shanghai", when=None):
    t = when or now_ms() - 30_000
    return hub.ingest_event(
        dict(
            source="voice",
            kind="transcript_segment",
            actor="self",
            t_start=t,
            t_end=t + 12_000,
            context={"capture_mode": "manual", "time_zone": zone},
            content={"text": text, "spans": [{"text": text, "start": 0, "end": 5}]},
            provenance={"connector": "voice-test", "source_id": "sample"},
            privacy={"tier": "shareable"},
        )
    )["event"]["id"]


def task(eid, body=ORIGINAL, title="寄样品"):
    return dict(kind="commitment", title=title, body=body, evidence_ids=[eid])


@pytest.mark.parametrize(
    "source,claim",
    [
        (ORIGINAL, "明天寄出样品"),
        ("周二寄样品。", "周四寄样品"),
        ("星期二寄样品。", "下星期二寄样品"),
        ("我明早寄样品。", "后天寄样品"),
        ("周三八点寄样品。", "周三九点寄样品"),
        ("下午三点寄样品。", "上午三点寄样品"),
        ("我定在3月1号出发。", "3月11号出发"),
        ("I will send the samples.", "Send the samples by tomorrow"),
        ("I will send samples next Tuesday.", "Send samples next Friday"),
        ("I will send samples at 13:00.", "Send samples at 14:00"),
        ("Ship by 2026-01-03.", "Ship by 2026-01-04"),
    ],
)
def test_ungrounded_dates_remain_proposals_even_with_a_real_id(hub, source, claim):
    eid = add(hub, source)
    result = hub.commit_curation_batch(dict(curator_agent="local", memories=[task(eid, claim)]))
    assert not hub.list_memories(agent=True)
    assert len(result["committed"]["pending_review"]) == 1
    assert hub.get_raw(eid)["body_text"] == source


def test_daily_prompt_cannot_rewrite_date_via_metadata(hub, tmp_path):
    key = add(hub)
    brief = prepare_daily_dream_brief(hub, allow_local_only=False, expand_on_empty=False)
    _apply_structured_dream_payload(
        hub,
        brief=brief,
        curator_agent="autodream:test",
        allow_local_only=False,
        parsed=dict(
            memories=[task(key, title="下周六寄样品")],
            decisions=[
                dict(topic="交付", project="test", statement="周一交付", evidence_ids=[key])
            ],
            user_profile=dict(static_traits=["周三寄出样品"], evidence_ids=[key]),
            audio_moments=[dict(evidence_id=key, verbatim_quote=ORIGINAL, headline="明天寄出")],
        ),
    )
    assert brief["pending_review"] == 1
    assert not hub.list_memories(agent=True)
    assert not hub.list_decisions(agent=True)
    assert not hub.get_user_profile(agent=True)
    root = tmp_path / "phone"
    export_mobile_snapshot(hub, root)
    assert not json.loads((root / "memory_v2.json").read_text())["commitments"]
    payload = json.loads(next((root / "timeline").glob("*.json")).read_text())
    assert "明天" not in json.dumps(payload, ensure_ascii=False)
    assert "样品" in json.dumps(payload, ensure_ascii=False)


def test_existing_overlay_with_a_faithful_quote_and_false_calendar_is_ignored(hub, tmp_path):
    key = add(hub)
    output = tmp_path / "phone"
    assert (
        save_audio_moments(
            hub,
            dict(
                audio_moments=[
                    dict(evidence_id=key, verbatim_quote=ORIGINAL, headline="准备寄样品"),
                ]
            ),
            {key},
        )
        == 1
    )
    path = next((hub.data_dir / "mobile_narratives").glob("*.json"))
    doc = json.loads(path.read_text())
    item = doc["scenes"][0]["moments"][0]
    assert item["transcript_hash"] == transcript_hash(ORIGINAL)
    item["summary"] = "下周三去寄出"
    doc["nightly_closing"] = "周四就能送达"
    path.write_text(json.dumps(doc))
    export_mobile_snapshot(hub, output)
    day = json.loads(next((output / "timeline").glob("*.json")).read_text())
    assert "周三" not in json.dumps(day, ensure_ascii=False)
    assert "周四" not in json.dumps(day, ensure_ascii=False)
    assert "寄出" in json.dumps(day, ensure_ascii=False)


@pytest.mark.parametrize(
    "zone,expected", [("Asia/Shanghai", "2028-03-01"), ("America/Los_Angeles", "2028-02-29")]
)
def test_relative_dates_use_recorders_calendar_not_host_or_current_day(hub, zone, expected):
    t = datetime.datetime(2028, 2, 28, 19, tzinfo=datetime.UTC)
    text = "明天我会寄出样品。"
    eid = add(hub, text, zone=zone, when=int(t.timestamp() * 1000))
    wrong = "2028-03-01" if expected == "2028-02-29" else "2028-02-29"
    with pytest.raises(HubStoreError, match="date"):
        hub.remember_from_agent(**task(eid, text, wrong + " 寄样"))
    saved = hub.remember_from_agent(**task(eid, text, expected + " 寄样"))
    assert saved["memory"]["body"] == text
    assert expected in hub.list_memories(agent=True)[0]["title"]


def test_whole_week_does_not_support_a_specific_deadline_or_decision(hub):
    key = add(hub, "下周安排寄样品。")
    with pytest.raises(HubStoreError, match="date"):
        hub.commit_curation_batch(
            dict(
                curator_agent="local",
                decisions=[
                    dict(
                        topic="下周五交付",
                        statement="寄样品",
                        project="shipping",
                        evidence_ids=[key],
                    )
                ],
            )
        )
    assert not hub.list_decisions(agent=True)
    assert (
        hub.save_manual_memory(task(key, "本人已确认周五交付。"))["body"] == "本人已确认周五交付。"
    )


def test_moment_dates_match_allows_same_day_periods_and_non_clock_chinese_phrases(hub):
    from context_hub.voice_calendar import _tokens, moment_dates_match

    ev = {
        "body_text": "我们对齐了一下语音管线的边界条件和后续优化思路。",
        "t_start": now_ms() - 60_000,
        "t_end": now_ms() - 30_000,
        "context": {"capture_mode": "manual", "time_zone": "Asia/Shanghai"},
    }
    # Same-day period words in scene_title / headline / summary must not drop moments
    for fields in (
        {"scene_title": "今天上午同步", "headline": "上午对齐语音管线", "summary": "凌晨定位问题，晚上收尾。"},
        {"scene_title": "今晚复盘", "headline": "今早与下午推进", "summary": "中午傍晚持续跟进。"},
        {"scene_title": "Morning sync", "headline": "Today review", "summary": "Evening wrap-up."},
    ):
        assert moment_dates_match(ev, fields) is True

    # Everyday non-time Chinese phrases ("一点", "两点", "三点", "第一点", "一时") must not emit clock tokens
    for phrase in (
        "聊了一点项目进展",
        "差一点忘了发邮件",
        "好一点再继续",
        "一点点推进优化",
        "早一点出发更好",
        "晚一点开会也没事",
        "遇到一点小问题",
        "准备一点资料",
        "带一点给客户",
        "有一点发烧",
        "提了两点建议",
        "总结三点结论",
        "总结三点原因",
        "核心就两点。",
        "总结八点建议",
        "第七点问题",
        "第一点是延迟，第二点是准确度",
        "一时想不起来名字",
        "一时半会儿搞不定",
    ):
        assert _tokens(phrase) == set(), phrase
        assert moment_dates_match(ev, {"scene_title": phrase, "headline": phrase, "summary": phrase}) is True

    # Real Chinese/Arabic clock times (including bare Chinese hours) and explicit/relative dates
    # must still be caught fail-closed when ungrounded
    for bad in (
        "明天继续讨论",
        "周四交付",
        "下周三评审",
        "3月11号上线",
        "下午三点开会",
        "凌晨三点完成",
        "周三八点碰头",
        "计划九点给客户发合同",
        "在八点提交方案",
        "十点发邮件",
        "十六点去机场",
        "十一点打电话",
        "七点交稿",
        "三点去医院",
        "两点回公司",
        "零点上线",
        "三点钟出发",
        "两点半开始",
        "十点整见",
        "一点左右到",
        "大概两点见",
        "约三点开会",
        "八点前发你",
        "14点开会",
        "3点出发",
        "14:30评审",
    ):
        assert moment_dates_match(ev, {"headline": "同步", "summary": bad}) is False, bad

    # End-to-end save_audio_moments accepts same-day periods + "一点/两点" phrases
    key = add(hub, "我们对齐了一下语音管线的优化思路。")
    drops: dict[str, int] = {}
    assert (
        save_audio_moments(
            hub,
            dict(
                audio_moments=[
                    dict(
                        evidence_id=key,
                        scene_title="今天下午技术同步",
                        headline="聊了一点优化思路",
                        summary="下午提了两点想法并总结三点结论，一时没拍板细节。",
                        verbatim_quote="我们对齐了一下语音管线的优化思路。",
                    )
                ]
            ),
            {key},
            drop_reasons=drops,
        )
        == 1
    )
    assert drops == {}
