"""Anonymous turn evidence, context judgments and promotion constraints for automatic audio."""

from __future__ import annotations

import json

import pytest

from context_hub.dream_runner import (
    _apply_structured_dream_payload,
    _build_stage2_synthesis_prompt,
    prepare_daily_dream_brief,
)
from context_hub.evidence_visibility import curation_rows
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

Q = "我周五带样品过去，你几点方便？"
A = "我下午三点有空。"


def add(store, *, name="test", question=Q, answer=A, slots=(1, 2), tier="shareable", **ctx):
    t = now_ms() - 600_000
    spans = [
        {"text": text, "speaker_slot": slot, "start": i * 6.0, "end": i * 6.0 + 4}
        for i, (text, slot) in enumerate(zip([question, answer], slots, strict=False))
        if text
    ]
    return store.ingest_event(
        dict(
            source="voice",
            kind="transcript_segment",
            actor="unknown",
            t_start=t,
            t_end=t + 13000,
            privacy={"tier": tier},
            provenance={"connector": "record-for-agent/icloud-drive", "source_id": name},
            context={"capture_mode": "always_on", "source_device": "iphone", **ctx},
            content={"title": question, "text": (question + " " + answer).strip(), "spans": spans},
        )
    )["event"]


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path / "hub")
    try:
        yield store
    finally:
        store.close()


def brief(store):
    return prepare_daily_dream_brief(store, allow_local_only=False, expand_on_empty=False)


def review(key, **kw):
    return {**dict(evidence_id=key, verdict="dialogue", quote=Q, reply_quote=A), **kw}


def propose(key, *judgments):
    return dict(
        summary="整理",
        audio_attributions=list(judgments),
        audio_moments=[
            dict(evidence_id=key, headline="看样品", verbatim_quote=Q, summary="约好下午三点。")
        ],
        memories=[
            dict(kind=kind, title="样品" + kind, body=Q, evidence_ids=[key])
            for kind in ("person", "commitment", "preference")
        ],
        decisions=[dict(project="launch", topic="样品", statement=Q, evidence_ids=[key])],
        user_profile={"static_traits": [Q], "evidence_ids": [key]},
    )


def apply(store, pack, parsed):
    return _apply_structured_dream_payload(
        store, parsed=parsed, brief=pack, curator_agent="autodream:test", allow_local_only=False
    )


def exported(store, tmp_path):
    path = tmp_path / "mobile"
    export_mobile_snapshot(store, path)
    return "\n".join(f.read_text() for f in path.rglob("*.json"))


def test_pending_voice_is_l0_only_and_its_slots_survive_both_daily_prompts(hub, tmp_path):
    item = add(hub, speaker_assessment={"verdict": "dialogue"}, self_speaker_present=True)
    k = item["id"]
    assert Q in hub.get_raw(k)["body_text"]
    assert "speaker_assessment" not in hub.get_raw(k)["context"]
    assert Q not in exported(hub, tmp_path)
    with hub._tx(False) as db:
        assert not curation_rows(db, item["episode_id"])
    with pytest.raises(HubStoreError):
        hub.remember_from_agent(title="行动", body=Q, evidence_ids=[k])
    pack = brief(hub)
    assert pack["valid_evidence_ids"] == [k]
    digest = dict(
        episode_id=item["episode_id"],
        evidence_ids=[k],
        title="样品",
        project="",
        signal_score=4,
        summary="约时间",
        candidate_notes=[],
    )
    for prompt in (
        pack["prompt_text"],
        _build_stage2_synthesis_prompt(pack, {"episodes": [digest]}),
    ):
        assert "audio_attributions" in prompt and "S1" in prompt and "S2" in prompt
        assert Q in prompt and A in prompt
    assert "embedding" not in json.dumps(pack["episodes_packed"])


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "same_slot",
        "invented",
        "reversed",
        "conflict",
        "uncertain",
        "media",
        "malformed",
        "no_context",
        "substring",
    ],
)
def test_weak_or_contradictory_judgments_do_not_promote_anything(hub, tmp_path, case):
    k = add(hub, slots=(1, 1) if case == "same_slot" else (1, 2))["id"]
    judgments = {
        "missing": [],
        "invented": [review(k, quote="大家都说周日见")],
        "reversed": [review(k, quote=A, reply_quote=Q)],
        "conflict": [review(k), review(k, verdict="ambient_media")],
        "uncertain": [review(k, verdict="uncertain")],
        "media": [review(k, verdict="ambient_media")],
        "malformed": [review(k, reply_quote=[A])],
        "no_context": [review(k, reply_quote="")],
        "substring": [review(k, quote="我")],
    }.get(case, [review(k)])
    apply(hub, brief(hub), propose(k, *judgments))
    assert not hub.list_memories() and not hub.get_user_profile()
    assert Q not in exported(hub, tmp_path)
    with hub._tx(False) as db:
        assert not db.execute("select 1 from decisions").fetchone()
        assert not curation_rows(db, hub.get_raw(k)["episode_id"])
    if case == "media":
        assert k not in brief(hub)["valid_evidence_ids"]


def test_unnamed_dialogue_is_a_moment_but_does_not_identify_the_owner(hub, tmp_path):
    k = add(hub)["id"]
    apply(hub, brief(hub), propose(k, review(k)))
    assert Q in exported(hub, tmp_path)
    assert hub.get_raw(k)["actor"] == "unknown"
    assert not hub.get_user_profile()
    assert not hub.list_memories()
    with hub._tx(False) as db:
        assert not db.execute("select 1 from decisions").fetchone()
    hub.verify_voice_transcript(k, verified_text="新转写没有复核说话人。")
    assert "speaker_assessment" not in hub.get_raw(k)["context"]
    assert Q not in exported(hub, tmp_path)


def test_deliberately_marked_note_with_confirmed_quote_supports_commitments_and_people(
    hub, tmp_path
):
    item = add(hub, answer="", slots=(1,), markers=[{"offset": 2}])
    k = item["id"]
    apply(hub, brief(hub), propose(k, review(k, verdict="personal_note", reply_quote="")))
    assert {m["kind"] for m in hub.list_memories()} == {"person", "commitment", "preference"}
    assert Q in exported(hub, tmp_path)
    profile = list((tmp_path / "mobile" / "people").glob("*.md"))
    assert len(profile) == 1 and Q in profile[0].read_text()
    with hub._tx(False) as db:
        assert curation_rows(db, item["episode_id"])
        assert (
            db.execute("SELECT COUNT(*) FROM entity_edges WHERE item_kind='memory'").fetchone()[0]
            > 0
        )
    hub.delete_raw(k)
    assert Q not in exported(hub, tmp_path)
    assert not profile[0].exists()


def test_unmarked_monologue_and_private_calls_are_never_made_owner_facts(hub, tmp_path):
    k = add(hub, answer="", slots=(1,))["id"]
    pack = brief(hub)
    apply(hub, pack, propose(k, review(k, verdict="personal_note", reply_quote="")))
    assert not hub.list_memories() and Q not in exported(hub, tmp_path)
    private = add(hub, name="private", tier="local_only", markers=[{"offset": 2}])["id"]
    assert private not in brief(hub)["valid_evidence_ids"]


def test_anonymous_turns_are_per_recording_and_abstain_when_unreliable():
    from context_collectors.audio.speaker_turns import AnonymousTurns

    class Stub:
        def __init__(self, vectors):
            self.vectors = iter(vectors)

        def create_stream(self):
            return self

        def accept_waveform(self, rate, samples):
            assert rate == 16000

        def input_finished(self):
            pass

        def is_ready(self, stream):
            return True

        def compute(self, stream):
            return next(self.vectors)

    samples = range(32000)
    fake = Stub(
        [
            [1, 0, 0],
            [0, 1, 0],
            [0.99, 0.01, 0],
            [0.4, 0, 0.92],
            [0.66, 0.66, 0.33],
            [0, 0, 0],
            [0, float("nan"), 0],
            [0, 1, 0],
        ]
    )
    turns = AnonymousTurns(fake)
    assert turns.identify(range(4500), 16000) is None
    assert [turns.identify(samples, 16000) for _ in range(7)] == [1, 2, 1, None, None, None, None]
    assert AnonymousTurns(fake).identify(samples, 16000) == 1
    assert AnonymousTurns(None).identify(samples, 16000) is None


def test_corrupt_speaker_model_never_executes_or_replaces_user_file(tmp_path, monkeypatch):
    import io

    from context_collectors.audio import asr, speaker_turns

    path = tmp_path / speaker_turns.MODEL_NAME
    path.write_bytes(b"offline")
    assert not speaker_turns.model_verified(tmp_path)
    assert speaker_turns.load_extractor(tmp_path, 1) is None
    monkeypatch.setattr(asr.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"bad"))
    with pytest.raises(ValueError, match="digest"):
        asr._download_file("https://example.test/model", path, sha256=speaker_turns.MODEL_SHA256)
    assert path.read_bytes() == b"offline"
    assert not list(tmp_path.glob(".dl-*"))


def test_model_output_cannot_use_a_private_voice_or_an_unshown_quote(hub, tmp_path):
    k = add(hub, question="发言" * 320 + Q, answer="", markers=[{"offset": 2}])["id"]
    pack = brief(hub)
    assert Q not in pack["episodes_packed"][0]["samples"][0]["snippet"]
    apply(hub, pack, propose(k, review(k, verdict="personal_note")))
    assert not hub.list_memories()
    assert "speaker_assessment" not in hub.get_raw(k)["context"]


def test_correction_between_review_and_commit_rejects_stale_assessment(hub):
    k = add(hub)["id"]
    pack = brief(hub)
    hub.verify_voice_transcript(k, verified_text="时间待确认。")
    with pytest.raises(RuntimeError, match="changed"):
        apply(hub, pack, propose(k, review(k)))
    assert "speaker_assessment" not in hub.get_raw(k)["context"]


def test_explicit_broadcast_language_cannot_be_overruled_by_bookmark(hub):
    k = add(
        hub, question="欢迎收听本期节目，点赞关注。", answer="", slots=(1,), markers=[{"offset": 1}]
    )["id"]
    assert k not in brief(hub)["valid_evidence_ids"]


def test_human_review_can_reopen_uncertain_attribution_then_withdraw(hub, tmp_path):
    k = add(hub, answer="", slots=(1,))["id"]
    apply(hub, brief(hub), propose(k, review(k, verdict="uncertain")))
    assert k not in brief(hub)["valid_evidence_ids"]
    hub.verify_voice_transcript(k, verified=True)
    pack = brief(hub)
    assert k in pack["valid_evidence_ids"]
    apply(hub, pack, propose(k, review(k, verdict="personal_note", reply_quote="")))
    assert hub.list_memories(agent=True) and Q in exported(hub, tmp_path)
    hub.verify_voice_transcript(k, verified=False)
    assert not hub.list_memories(agent=True)
    assert Q not in exported(hub, tmp_path)


@pytest.mark.parametrize(
    "text",
    ["此时选手已经率先到达终点，大屏幕上有成绩。", "Third quarter, the lead changes hands again."],
)
def test_bookmarked_commentary_requires_personal_ownership_not_just_a_model_label(hub, text):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 3}])["id"]
    apply(
        hub,
        brief(hub),
        propose(key, review(key, verdict="personal_note", quote=text, reply_quote="")),
    )
    assert not hub.list_memories()
    assert hub.get_raw(key)["context"].get("speaker_assessment") != "personal_note"


def test_second_speaker_outside_excerpt_or_an_asserted_reply_cannot_establish_ownership(hub):
    from context_hub.speaker_review import _judge

    payload = dict(
        context={"markers": [{"offset": 2}]},
        content={"spans": [{"text": Q, "speaker_slot": 1}, {"text": A, "speaker_slot": 2}]},
    )
    note = review("ignored", verdict="personal_note", reply_quote="")
    assert _judge(note, payload, Q, Q + " " * 500 + A) is None
    assert _judge({**note, "reply_quote": A}, {"context": payload["context"]}, Q, Q) is None


def test_multi_speaker_review_lists_only_supported_verdicts(hub):
    key = add(hub, markers=[{"offset": 1}])["id"]
    sample = next(
        s for ep in brief(hub)["episodes_packed"] for s in ep["samples"] if s["id"] == key
    )
    assert "dialogue" in sample["review_hint"]
    assert "quote_turn < reply_turn" in sample["review_hint"]
    assert "personal_note" not in sample["review_hint"]


@pytest.mark.parametrize(
    "body",
    [
        "各位观众好，我在这儿给大家演示一件新到的产品。",
        "我把刚到的货摆在这里了，家人们你们直接下单就行。",
        "Listeners, I'll see you again after the break.",
    ],
)
def test_marked_public_address_cannot_become_an_owner_note_even_with_first_person(hub, body):
    key = add(hub, question=body, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    pack = brief(hub)
    if key in pack["valid_evidence_ids"]:
        apply(
            hub,
            pack,
            propose(key, review(key, verdict="personal_note", quote=body, reply_quote="")),
        )
    assert not hub.list_memories()
    assert hub.get_raw(key)["context"].get("speaker_assessment") != "personal_note"


def test_personal_note_can_still_address_named_people(hub):
    body = "我答应你们明晚会把项目材料送来。"
    key = add(hub, question=body, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    apply(
        hub,
        brief(hub),
        {
            "audio_attributions": [
                review(key, verdict="personal_note", quote=body, reply_quote="")
            ],
            "memories": [dict(kind="commitment", title="送材料", body=body, evidence_ids=[key])],
        },
    )
    assert hub.list_memories(agent=True)[0]["body"] == body


def test_media_label_without_a_source_quote_is_uncertain_not_an_identification(hub):
    key = add(hub, answer="", slots=(1,))["id"]
    apply(
        hub,
        brief(hub),
        propose(key, review(key, verdict="ambient_media", quote="", reply_quote="")),
    )
    assert hub.get_raw(key)["context"]["speaker_assessment"] == "uncertain"
    assert not hub.list_memories(agent=True)


@pytest.mark.parametrize(
    "text",
    [
        "我在那家工厂待了三年，当时条件很艰苦。",
        "我今天上午就去过这家店，他们的价格没变。",
        "我想问问在场的嘉宾，如果换作你要怎么办？",
        "I will take a listener question from our studio in a moment.",
        "I saw the manager do that once, he was working late.",
        "我明天会在直播间给大家讲清楚如何选购表带。",
        "我会在下期节目详细解释今天留下的问题。",
        "我来介绍一下今天做客的两位嘉宾。",
    ],
)
def test_bookmark_does_not_imply_personal_authorship(hub, text):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 2}])["id"]
    pack = brief(hub)
    if key in pack["valid_evidence_ids"]:
        sample = next(s for ep in pack["episodes_packed"] for s in ep["samples"] if s["id"] == key)
        assert "personal_note" not in sample["review_hint"]
        apply(
            hub,
            pack,
            propose(key, review(key, verdict="personal_note", quote=text, reply_quote="")),
        )
    assert not hub.list_memories()
    assert hub.get_raw(key)["context"].get("speaker_assessment") != "personal_note"


@pytest.mark.parametrize(
    "q,a",
    [
        ("现在轮到场外观众提问了，您是第几次参加？", "我已经来过两次了。"),
        ("这位嘉宾最喜欢哪里的景色？", "我喜欢有点雾的山。"),
        ("直播间还有几份优惠？", "后台显示最后十份。"),
        ("A question from a listener, where should I start?", "I would try the local museum."),
    ],
)
def test_interview_or_public_sales_is_not_a_conversation_with_the_owner(hub, tmp_path, q, a):
    key = add(hub, question=q, answer=a)["id"]
    pack = brief(hub)
    if key in pack["valid_evidence_ids"]:
        apply(hub, pack, propose(key, review(key, quote=q, reply_quote=a)))
    assert hub.get_raw(key)["context"].get("speaker_assessment") != "dialogue"
    assert q not in exported(hub, tmp_path)


@pytest.mark.parametrize(
    "text",
    [
        "我下周把照片发给爸妈，周六下午先挑一遍。",
        "给自己留个提醒，出发之前别忘了取样品。",
        "我决定以后周二上午不排会，先写项目复盘。",
        "My reminder for tomorrow is to pack a lunch.",
        "I promised to lend Sam my tent on Friday.",
    ],
)
def test_deliberate_note_or_specific_first_person_commitment_is_still_supported(hub, text):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    # Use the supplied note as the claim too. The generic proposal helper
    # otherwise attaches an unrelated conversation about samples to every note.
    payload = propose(key, review(key, verdict="personal_note", quote=text, reply_quote=""))
    payload["memories"] = [dict(kind="commitment", title="个人安排", body=text, evidence_ids=[key])]
    apply(hub, brief(hub), payload)
    assert [m["body"] for m in hub.list_memories(agent=True)] == [text]


def test_quoted_turn_indices_bind_to_exact_adjacent_speakers(hub, tmp_path):
    key = add(hub)["id"]
    pack = brief(hub)
    sample = next(s for ep in pack["episodes_packed"] for s in ep["samples"] if s["id"] == key)
    assert "#1" in sample["review_hint"] and "#2" in sample["review_hint"]
    j = dict(evidence_id=key, verdict="dialogue", quote_turn=1, reply_turn=2)
    apply(hub, pack, propose(key, j))
    assert hub.get_raw(key)["context"]["speaker_assessment"] == "dialogue"
    assert not hub.list_memories() and Q in exported(hub, tmp_path)


@pytest.mark.parametrize(
    "error",
    [
        {"quote_turn": True},
        {"quote_turn": 0},
        {"quote_turn": 1.0},
        {"quote_turn": "1"},
        {"quote_turn": -1},
        {"reply_turn": 1},
        {"reply_turn": 3},
        {"quote": "另一句话"},
        {"reply_quote": Q},
        {"quote_turn": 2, "reply_turn": 1},
    ],
)
def test_indices_cannot_replace_an_invented_or_conflicting_quote(hub, error):
    key = add(hub)["id"]
    apply(
        hub,
        brief(hub),
        propose(key, dict(evidence_id=key, verdict="dialogue", quote_turn=1, reply_turn=2) | error),
    )
    assert "speaker_assessment" not in hub.get_raw(key)["context"]


def test_does_not_promote_a_conditional_commentary_or_an_old_unverified_label(hub, tmp_path):
    text = "要是让我来选本场的最佳镜头，我会选开头那段。"
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 2}])["id"]
    pack = brief(hub)
    apply(hub, pack, propose(key, review(key, verdict="personal_note", quote=text, reply_quote="")))
    assert not hub.list_memories()
    with hub._tx(True) as db:
        db.execute(
            """UPDATE raw_events SET event_json=json_set(event_json,
                      '$.context.speaker_assessment','personal_note') WHERE id=?""",
            (key,),
        )
    assert text not in exported(hub, tmp_path)
    # The recorder's source still exists for the owner to inspect.
    assert text in hub.get_raw(key)["body_text"]
    with hub._tx(False) as db:
        assert not curation_rows(db, hub.get_raw(key)["episode_id"])


@pytest.mark.parametrize("extra", [{"reply_turn": None}, {"reply_turn": None, "reply_quote": None}])
def test_absent_reply_as_json_null_is_still_a_single_marked_note(hub, tmp_path, extra):
    note = "我明早会把屏幕尺寸发给木工，给自己记一条。"
    key = add(hub, question=note, answer="", markers=[{"offset": 2}])["id"]
    item = dict(evidence_id=key, verdict="personal_note", audience="self", quote_turn=1)
    payload = propose(key, item | extra)
    payload.pop("user_profile")
    payload.pop("decisions")
    payload["memories"] = [dict(kind="commitment", title="发尺寸", body=note, evidence_ids=[key])]
    payload["audio_moments"][0].update(verbatim_quote=note, headline="发尺寸")
    apply(hub, brief(hub), payload)
    assert hub.get_raw(key)["context"]["speaker_assessment"] == "personal_note"
    assert [m["body"] for m in hub.list_memories(agent=True)] == [note]
    assert note in exported(hub, tmp_path)


@pytest.mark.parametrize(
    "fields",
    [
        {"reply_turn": False},
        {"reply_turn": 0},
        {"reply_turn": ""},
        {"reply_turn": "null"},
        {"reply_turn": 1},
        {"reply_turn": None, "reply_quote": Q},
        {"reply_turn": None, "quote_turn": False},
        {"reply_turn": None, "quote": "我会处理另一件事"},
        {"evidence_id": "S1[0:9]#1"},
        {"audience": "public"},
        {"audience": "participants"},
        {"audience": "unknown"},
        {"audience": ["self"]},
    ],
)
def test_a_reply_or_conflicting_audience_cannot_establish_personal_authorship(hub, fields):
    key = add(hub, answer="", markers=[{"offset": 2}])["id"]
    item = dict(evidence_id=key, verdict="personal_note", quote_turn=1)
    apply(hub, brief(hub), propose(key, item | fields))
    assert not hub.list_memories() and not hub.list_decisions()
    assert hub.get_raw(key)["context"].get("speaker_assessment") != "personal_note"


@pytest.mark.parametrize(
    "q,a,audience",
    [
        (Q, A, "public"),
        (Q, A, "self"),
        (Q, A, "unknown"),
        (Q, A, {}),
        ("接下来把问题交给台下的观众。", "您会再次报名吗？", "participants"),
        ("这个实验怎么操作？", "请所有学员跟着屏幕再做一次。", "participants"),
        ("买一件还是两件？", "今天前五十名付款的顾客都送礼品。", "participants"),
        ("Do you see it now?", "Our viewers can see the slow motion replay.", "participants"),
    ],
)
def test_public_or_inconsistent_audience_is_never_a_private_exchange(hub, tmp_path, q, a, audience):
    key = add(hub, question=q, answer=a)["id"]
    item = dict(evidence_id=key, verdict="dialogue", quote_turn=1, reply_turn=2, audience=audience)
    apply(hub, brief(hub), propose(key, item))
    assert hub.get_raw(key)["context"].get("speaker_assessment") != "dialogue"
    assert q not in exported(hub, tmp_path)


@pytest.mark.parametrize(
    "spans",
    [
        [],
        [dict(text=Q, speaker_slot=1)],
        [
            dict(text=Q, speaker_slot=1),
            dict(text=A, speaker_slot=1),
        ],
    ],
)
def test_legacy_dialogue_requires_an_actual_exchange_on_the_current_source(spans):
    from context_hub.speaker_review import supported_assessment

    payload = dict(
        context=dict(capture_mode="always_on", speaker_assessment="dialogue"),
        content=dict(spans=spans),
    )
    assert not supported_assessment(payload, Q + " " + A, purpose="moment")


@pytest.mark.parametrize(
    "text, quote",
    [
        ("我答应给他代班了吗？我不太确定。", "我答应给他代班"),
        ("我来接手吗？我没听清。", None),
        ("我明天负责带文件这事是真的吗？", None),
        ("我决定搬家了吗？还没想好。", None),
        ("如果我明早去开会的话，你能来接我吗？", None),
        ("假如我承诺了要替他签收，你觉得会怎样？", "我承诺了要替他签收"),
        ("Did I promise to drive Jo to the airport on Tuesday?", None),
        ("I will be away next week?", "I will be away next week"),
        ("I promised to cover the desk on Friday, didn't I?", None),
    ],
)
def test_asking_about_a_plan_does_not_confirm_a_commitment(hub, tmp_path, text, quote):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    j = review(key, verdict="personal_note", quote=quote or text, reply_quote="")
    payload = dict(
        audio_attributions=[j],
        memories=[dict(kind="commitment", title="待确认", body=quote or text, evidence_ids=[key])],
        audio_moments=[
            dict(headline="待确认", summary=text, verbatim_quote=quote or text, evidence_id=key)
        ],
    )
    apply(hub, brief(hub), payload)
    assert not hub.list_memories(agent=True)
    assert text not in exported(hub, tmp_path)
    assert text in hub.get_raw(key)["body_text"]
    assert key not in brief(hub)["valid_evidence_ids"]
    with hub._tx(True) as conn:
        # Even a legacy label and an excerpt stripped of the question mark must be rechecked.
        conn.execute(
            """UPDATE raw_events SET event_json=json_set(event_json,
               '$.context.speaker_assessment','personal_note',
               '$.context.speaker_evidence',json(?)) WHERE id=?""",
            (
                json.dumps(
                    [[text.index(quote or text), text.index(quote or text) + len(quote or text)]]
                ),
                key,
            ),
        )
    assert text not in exported(hub, tmp_path)
    with hub._tx(False) as conn:
        assert not curation_rows(conn, hub.get_raw(key)["episode_id"])


@pytest.mark.parametrize(
    "text",
    [
        "我周五把原稿还给小范。你看下午几点合适？",
        "我答应给奶奶修车了，星期天我去取件。需要带别的东西吗？",
        "I promised to bring the keys on Wednesday. Will you be there?",
        "我需要在周四之前确认客户是否来访。",
    ],
)
def test_a_followup_question_does_not_negate_an_earlier_standalone_promise(hub, text):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    apply(
        hub,
        brief(hub),
        dict(
            audio_attributions=[review(key, verdict="personal_note", quote=text, reply_quote="")],
            memories=[dict(kind="commitment", title="约定", body=text, evidence_ids=[key])],
        ),
    )
    assert [m["body"] for m in hub.list_memories(agent=True)] == [text]


@pytest.mark.parametrize(
    "text",
    [
        "我决定重新开始这个故事，给结局换一种写法。",
        "我准备再发一批折扣码，想要的抓紧时间。",
        "我下周会录制下一个单元，先看完这个示范。",
        "我准备把今天用到的工具整理成一个合集。",
        "我决定挑战七天不用电脑，结尾揭晓我的成绩。",
        "I will share another lesson with you next week.",
    ],
)
def test_future_tense_and_a_tap_are_insufficient_for_cross_session_use(hub, tmp_path, text):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    apply(
        hub,
        brief(hub),
        dict(
            audio_attributions=[dict(evidence_id=key, verdict="personal_note", quote_turn=1)],
            memories=[dict(kind="commitment", title="续集", body=text, evidence_ids=[key])],
        ),
    )
    assert not hub.list_memories(agent=True)
    assert not hub.list_memories()
    assert text in hub.get_raw(key)["body_text"]
    assert key not in hub.render_hot_memory_index()
    export_mobile_snapshot(hub, tmp_path / "phone")
    doc = json.loads((tmp_path / "phone/memory_v2.json").read_text())
    assert not doc["commitments"]
    with pytest.raises(HubStoreError):
        hub.remember_from_agent(title="续集", body=text, kind="commitment", evidence_ids=[key])


@pytest.mark.parametrize("direct", [True, False])
def test_searchable_task_needs_a_direct_note_for_preload_across_index_variants(
    hub, tmp_path, direct
):
    text = ("给自己留条备忘，" if direct else "") + "我答应周三把封好的信带给小李。"
    title = "紫藤信封转交"
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    apply(
        hub,
        brief(hub),
        dict(
            audio_attributions=[dict(evidence_id=key, verdict="personal_note", quote_turn=1)],
            memories=[dict(kind="commitment", title=title, body=text, evidence_ids=[key])],
            decisions=[
                dict(project="letters", topic="交接选项", statement=text, evidence_ids=[key])
            ],
        ),
    )
    assert [m["body"] for m in hub.list_memories(q=title, agent=True)] == [text]
    (memory,) = hub.list_memories(agent=True)
    hub.sync_markdown_memory_layer()
    folder = tmp_path / "phone"
    export_mobile_snapshot(hub, folder)
    hub.export_static_memory_bundle(tmp_path / "bundle")
    assert json.loads((folder / "memory_v2.json").read_text())["commitments"][0]["body"] == text
    for index in (
        hub.render_hot_memory_index(),
        (hub.markdown.root / "MEMORY.md").read_text(),
        (tmp_path / "bundle/MEMORY.md").read_text(),
        (folder / "MEMORY.md").read_text(),
    ):
        assert any(word in index for word in (title, text, memory["id"])) == direct
        if not direct:
            assert "交接选项" not in index
    hub.delete_raw(key)
    assert not hub.list_memories(agent=True)
    assert title not in hub.render_hot_memory_index()


@pytest.mark.parametrize("legacy", [False, True])
def test_checking_a_transcript_does_not_confirm_a_broadcast_as_mine(hub, tmp_path, legacy):
    words = "我决定把这段花絮剪成下集的预告。"
    key = add(hub, question=words, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    hub.verify_voice_transcript(key, verified=True)
    if legacy:
        with hub._tx(True) as conn:
            conn.execute(
                """UPDATE raw_events SET event_json=json_set(event_json,
                   '$.context.speaker_assessment','personal_note') WHERE id=?""",
                (key,),
            )
    else:
        apply(
            hub,
            brief(hub),
            dict(
                audio_attributions=[dict(evidence_id=key, verdict="personal_note", quote_turn=1)],
                memories=[dict(kind="commitment", title="剪辑", body=words, evidence_ids=[key])],
            ),
        )
    assert not hub.list_memories(agent=True)
    with pytest.raises(HubStoreError):
        hub.remember_from_agent(title="剪辑", kind="fact", body=words, evidence_ids=[key])
    assert words not in hub.render_hot_memory_index()


@pytest.mark.parametrize(
    "text",
    [
        "我周四会把笔记本交给小陆。",
        "我答应周五把课堂笔记带给同桌。",
        "我明晚去拿回我的口述材料。",
        "I promised to send my notes to Sara on Tuesday.",
    ],
)
def test_mentioning_a_notebook_or_transcript_is_not_a_request_to_preload(hub, text):
    key = add(hub, question=text, answer="", slots=(1,), markers=[{"offset": 1}])["id"]
    apply(
        hub,
        brief(hub),
        dict(
            audio_attributions=[dict(evidence_id=key, verdict="personal_note", quote_turn=1)],
            memories=[dict(kind="commitment", title="资料归还", body=text, evidence_ids=[key])],
        ),
    )
    assert hub.list_memories(agent=True)
    assert "资料归还" not in hub.render_hot_memory_index()


@pytest.mark.parametrize("reply", ["好的。", "可以。", "收到。", "行啊。", "对的。", "嗯嗯。", "是的。", "没空。"])
def test_two_char_chinese_reply_accepted_with_substantive_partner(hub, tmp_path, reply):
    question = "明天把接口文档和压测结果发群里吗？"
    key = add(hub, name=f"reply-{reply}", question=question, answer=reply)["id"]
    pack = brief(hub)
    sample = next(s for ep in pack["episodes_packed"] for s in ep["samples"] if s["id"] == key)
    assert "dialogue" in sample["review_hint"]
    assert "#1" in sample["review_hint"] and "#2" in sample["review_hint"]
    apply(
        hub,
        pack,
        dict(
            summary="核验短回复对话",
            audio_attributions=[
                dict(
                    scene="exchange",
                    audience="participants",
                    verdict="dialogue",
                    evidence_id=key,
                    quote_turn=1,
                    reply_turn=2,
                )
            ],
            audio_moments=[
                dict(
                    evidence_id=key,
                    scene_title="接口文档同步",
                    headline="同步压测结果",
                    summary="确认把接口文档和压测结果发到群里。",
                    verbatim_quote=question,
                )
            ],
        ),
    )
    assert hub.get_raw(key)["context"]["speaker_assessment"] == "dialogue"
    assert question in exported(hub, tmp_path)


def test_two_char_chinese_opener_allowed_and_thin_or_one_char_pairs_still_rejected():
    from context_hub.speaker_review import _judge, _valid_dialogue_turn_pairs

    # 2-char CJK opener paired with >=4-alnum reply -> accepted
    q_short = "行吗？"
    a_long = "完全没问题，我下午整理完发你。"
    body = f"{q_short} {a_long}"
    payload = {
        "context": {"capture_mode": "always_on"},
        "content": {
            "spans": [
                {"text": q_short, "speaker_slot": 1, "start": 0.0, "end": 1.0},
                {"text": a_long, "speaker_slot": 2, "start": 1.5, "end": 5.0},
            ]
        },
    }
    assert _valid_dialogue_turn_pairs(payload, body, body) == [(1, 2)]
    assert (
        _judge(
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
        )
        == "dialogue"
    )

    # Reject: 1-char grunts ("嗯"/"哦"), two 2-char turns together ("好的"+"可以"), and 2-char ASCII ("ok")
    for left, right in (
        ("明天下午三点开会吗？", "嗯。"),
        ("明天下午三点开会吗？", "哦"),
        ("好的", "可以"),
        ("Can we ship this patch?", "ok"),
    ):
        b = f"{left} {right}"
        p = {
            "context": {"capture_mode": "always_on"},
            "content": {
                "spans": [
                    {"text": left, "speaker_slot": 1, "start": 0.0, "end": 2.0},
                    {"text": right, "speaker_slot": 2, "start": 2.5, "end": 3.5},
                ]
            },
        }
        assert _valid_dialogue_turn_pairs(p, b, b) == []
        assert (
            _judge(
                {
                    "scene": "exchange",
                    "audience": "participants",
                    "verdict": "dialogue",
                    "quote_turn": 1,
                    "reply_turn": 2,
                },
                p,
                b,
                b,
            )
            is None
        )


def test_private_work_meeting_demo_allowed_while_livestream_still_blocked(hub, tmp_path):
    q_work = "下午评审我先给大家演示一下新版语音管线，顺便给大家介绍一下改动。"
    a_work = "好的。"
    key_work = add(hub, name="work-demo", question=q_work, answer=a_work)["id"]
    pack = brief(hub)
    sample = next(s for ep in pack["episodes_packed"] for s in ep["samples"] if s["id"] == key_work)
    assert "dialogue" in sample["review_hint"]
    apply(
        hub,
        pack,
        dict(
            summary="工作评审演示",
            audio_attributions=[
                dict(
                    scene="exchange",
                    audience="participants",
                    verdict="dialogue",
                    evidence_id=key_work,
                    quote_turn=1,
                    reply_turn=2,
                )
            ],
            audio_moments=[
                dict(
                    evidence_id=key_work,
                    scene_title="新版管线评审",
                    headline="演示语音管线改动",
                    summary="下午评审演示新版语音管线并介绍改动。",
                    verbatim_quote=q_work,
                )
            ],
        ),
    )
    assert hub.get_raw(key_work)["context"]["speaker_assessment"] == "dialogue"
    assert q_work in exported(hub, tmp_path)

    # Livestream / e-commerce try-on remains blocked by _PUBLIC_ADDRESS
    q_live = "今天给大家试穿一下新款风衣，版型非常显瘦。"
    a_live = "看起来很不错。"
    key_live = add(hub, name="live-tryon", question=q_live, answer=a_live)["id"]
    pack_live = brief(hub)
    sample_live = next(
        s for ep in pack_live["episodes_packed"] for s in ep["samples"] if s["id"] == key_live
    )
    assert "dialogue" not in sample_live["review_hint"]
    apply(
        hub,
        pack_live,
        propose(key_live, review(key_live, quote=q_live, reply_quote=a_live)),
    )
    assert hub.get_raw(key_live)["context"].get("speaker_assessment") != "dialogue"
