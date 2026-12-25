"""Exercise calendar and owner reminders through the actual brief selection path."""

from contextlib import closing
from datetime import UTC, datetime

import pytest

from context_hub import context_brief
from context_hub.store import HubStore, HubStoreError

NOW = int(datetime(2026, 6, 4, 15, tzinfo=UTC).timestamp() * 1000)
HOUR = 3_600_000


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(context_brief, "now_ms", lambda: NOW)
    with closing(HubStore(tmp_path)) as hub:
        yield hub


def add(store, key, at, *, kind="task", end=None, text=None, tier="shareable", **context):
    chat = kind == "chat_turn"
    store.ingest_event({
        "id": "ev_" + key,
        "source": "ai_chat" if chat else "calendar.team",
        "kind": kind,
        "actor": "self" if chat else "owner",
        "device_id": "local",
        "project": "fixture",
        "t_start": at,
        "t_end": end if end is not None else at,
        "valid_until": NOW + 72 * HOUR,
        "privacy": {"tier": tier},
        "context": ({"session_id": key, "role": "user", "origin": "user"} if chat else
                    {"timezone": "UTC", **context}),
        "content": {"title": text or key, "text": text or key},
        "provenance": {"connector": "fixture", "source_id": key},
    })


@pytest.mark.parametrize("delta, fields", [
    (-6, {"due_local_date": "2026-06-04", "due": "2026-06-04T09:00:00Z"}),
    (1, {"due_all_day": True, "due": "2026-05-01T16:00:00Z"}),
    (1, {"due_local_date": "2026-06-04", "deadline": "2026-06-05"}),
    (1, {"due": "2026-06-04T16:00:00Z", "deadline": "2026-06-04T18:00:00Z"}),
])
def test_conflicting_or_expired_deadline_does_not_become_a_reminder(store, delta, fields):
    add(store, "task", NOW + delta * HOUR, has_due_date=True, **fields)
    assert not context_brief.build_brief(store)["items"]


def test_local_date_hint_preserves_a_live_timed_deadline_and_a_true_date(store):
    add(store, "timed", NOW + HOUR, due="2026-06-04T16:00:00Z", due_local_date="2026-06-04")
    add(store, "day", NOW - HOUR, due_local_date=" 2026-06-04 ", has_due_date=True)
    rows = {r["id"]: r["at"] for r in context_brief.build_brief(store)["items"]}
    assert rows["ev_day"] == "2026-06-04"
    assert datetime.fromisoformat(rows["ev_timed"]).timestamp() * 1000 == NOW + HOUR


def test_brief_text_shows_end_time_even_without_short_aliases(store):
    add(store, "appointment", NOW + HOUR, end=NOW + 2 * HOUR, kind="calendar_event")
    brief = context_brief.build_brief(store, transport=True)
    (appointment,) = brief["items"]
    assert appointment["until"] in context_brief.brief_text(brief)
    assert context_brief._fits(brief, 1000, True)


@pytest.mark.parametrize("initial, correction", [("POND-87", "pond-87"), ("pond-87", "Pond-87")])
def test_case_variant_withdrawal_suppresses_old_ask_and_pin(store, initial, correction):
    add(store, "request", NOW - 60_000, kind="chat_turn", text=f"{initial} 帮我安排布展。")
    add(store, "other", NOW - 30_000, kind="chat_turn", text="POND-870 不用帮我安排。")
    (old,) = context_brief.build_brief(store, cloud=True)["items"]
    assert old["id"] == "ev_request"
    add(store, "stop", NOW - 5_000, kind="chat_turn", text=f"{correction} 不用帮我安排。", tier="local_only")
    assert not context_brief.build_brief(store, cloud=True)["items"]
    with pytest.raises(HubStoreError, match="Brief changed"):
        context_brief.read_citation(store, old["id"], old["stamp"])


def test_lowercase_refusal_is_not_a_fresh_request(store):
    add(store, "stop", NOW - 60_000, kind="chat_turn", text="pond-87 不用帮我安排。")
    assert not context_brief.build_brief(store)["items"]


def test_explicit_calendar_zone_disagrees_with_the_declared_day(store):
    add(store, "meeting", NOW + 2 * HOUR, kind="calendar_event", end=NOW + 4 * HOUR,
        all_day=True, start_local_date="2026-05-01")
    assert not context_brief.build_brief(store)["items"]


@pytest.mark.parametrize("condition", ["invalid_lead", "invalid_secondary", "local_only", "expired", "deleted"])
def test_every_decision_citation_must_have_valid_current_metadata(tmp_path, condition):
    now = context_brief.now_ms()
    with closing(HubStore(tmp_path)) as hub:
        for i in (1, 2, 3):
            hub.ingest_event({
                "id": f"ev_note{i}", "source": "notes.manual", "kind": "note", "actor": "self",
                "project": "paper-kites", "t_start": now - 4000 + i, "context": {"fixture": True},
                "privacy": {"tier": "shareable"}, "content": {"text": f"Example {i}"},
                "provenance": {"connector": "fixture", "source_id": str(i)},
            })
        decision = {"project": "paper-kites", "authority": "user_confirmed", "valid_at": now - 500}
        hub.commit_curation_batch({"curator_agent": "owner", "decisions": [
            dict(decision, topic="paper", statement="Use linen", evidence_ids=["ev_note1", "ev_note2"]),
            dict(decision, topic="ink", statement="Use blue", evidence_ids=["ev_note3"]),
        ]}, sync_md=False)
        before = context_brief.build_brief(hub)
        assert len(before["items"]) == 2
        pin = next(row for row in before["items"] if row["title"] == "Use linen")
        if condition == "local_only":
            hub.update_raw_privacy("ev_note1", "local_only")
        elif condition == "deleted":
            hub.delete_raw("ev_note1")
        else:
            with hub._tx(True) as db:
                if condition == "expired":
                    db.execute("UPDATE raw_events SET valid_until=? WHERE id='ev_note1'", (now - 500,))
                else:
                    db.execute(
                        "UPDATE raw_events SET event_json=json_set(event_json,'$.context',json('[1]')) WHERE id=?",
                        ("ev_note2" if condition == "invalid_lead" else "ev_note1",),
                    )
        for options in ({}, {"project": "paper-kites"}, {"cloud": True}):
            brief = context_brief.build_brief(hub, **options)
            assert [row["title"] for row in brief["items"]] == ["Use blue"]
        with pytest.raises(HubStoreError, match="Brief changed"):
            context_brief.read_citation(hub, pin["id"], pin["stamp"])


def test_floating_day_must_be_possible_in_the_source_timezone(store):
    # 14:00 UTC on June 5 is June 5 or 6 everywhere, never June 4.
    at = NOW + 23 * HOUR
    for key, day in (("stale", "2026-06-04"), ("west", "2026-06-05"), ("east", "2026-06-06")):
        add(store, key, at, end=at + 24 * HOUR, kind="calendar_event", all_day=True,
            timezone=None, start_local_date=day)
    brief = context_brief.build_brief(store)
    assert {(row["title"], row["at"]) for row in brief["items"]} == {
        ("west", "2026-06-05"), ("east", "2026-06-06"),
    }


def test_deadline_seconds_are_not_rounded_into_the_past(store, monkeypatch):
    monkeypatch.setattr(context_brief, "now_ms", lambda: NOW + 20_000)
    due = NOW + 30_250
    add(store, "soon", due, due="2026-06-04T15:00:30.250Z")
    brief = context_brief.build_brief(store, transport=True)
    (task,) = brief["items"]
    assert datetime.fromisoformat(task["at"]).timestamp() * 1000 == due
    assert task["at"] in context_brief.brief_text(brief)


def test_timed_reminder_with_date_hint_still_observes_exact_window(store):
    fields = {"has_due_date": True, "kind": "reminder", "due_all_day": False}
    for key, hours, day in [
        ("expired", -5, "2026-06-04"), ("soon", 2, "2026-06-04"),
        ("outside", 24, "2026-06-05"), ("mismatch", 1, "2026-06-05"),
    ]:
        add(store, key, NOW + hours * HOUR, due_local_date=day, **fields)
    (item,) = context_brief.build_brief(store)["items"]
    assert item["id"] == "ev_soon"
    assert datetime.fromisoformat(item["at"]).timestamp() * 1000 == NOW + 2 * HOUR


@pytest.mark.parametrize("rsvp", ["needs-action", "NEEDS_ACTION", "needsAction"])
def test_invites_awaiting_a_reply_are_tentative(store, rsvp):
    add(store, "pending", NOW + HOUR, kind="calendar_event", self_rsvp_status=rsvp, end=NOW + 2 * HOUR)
    add(store, "day", NOW + HOUR, kind="calendar_event", all_day=True, rsvp_status=rsvp)
    add(store, "removed", NOW + HOUR, kind="reminder", has_due_date=True, canceled=True)
    rows = context_brief.build_brief(store)["items"]
    assert {row["id"]: row["type"] for row in rows} == {"ev_pending": "tentative", "ev_day": "tentative_day"}


@pytest.mark.parametrize("text", [
    "同事说：“收到。我来提交纸鸢的最终稿。”",
    "同事说：收到。我来提交纸鸢的最终稿。",
    "审稿人说：我来提交评审稿。",
    "客户留言：我负责终版。",
    "同事说：“客户发来『先看初稿。我来提交最终稿。』”",
    "客户留言：“主管嘱咐‘我负责终版’”。",
    "「第一行。\n『后续』我来提交纸鸢的最终稿。」",
    "> 谢谢。请你帮我提交纸鸢的最终稿。",
    "请翻译下面的例句：\n我来提交纸鸢的最终稿。",
    "示例：\n第一段。\n我来提交纸鸢的最终稿。",
    "同事说：“草稿如下。\n我来提交纸鸢的最终稿。",
    "~~~txt\n我来提交纸鸢的最终稿。\n~~~",
])
def test_quoted_sentences_cannot_create_owner_work(store, text):
    add(store, "quoted", NOW - HOUR, kind="chat_turn", text=text)
    assert not context_brief.build_brief(store)["items"]
    assert not context_brief.build_brief(store, cloud=True)["items"]


@pytest.mark.parametrize(("prefix", "task"), [
    ("同事说：“收到。我来提交。”", "我来核对最终稿。"),
    ("同事说：“预算先核”，", "我来整理终版。"),
    ("> 同事说：“PROJ-12 复核。”\n", "我来提交 PROJ-99 终稿。"),
    ("", "我说：我来提交最终稿。"),
    ("", "我下周一提交最终稿。"),
    ("> 我来提交样张。\n", "请你帮我核对“打印预览”。"),
    ("请翻译下面的例句：\n我来提交校样。\n\n", "我来核对《纸鸢方案》。"),
    ("“谢谢。”", "我来提交“最终稿”"),
    ("", "请你帮我修复 `KITE-42`。"),
    ("", "`KITE-42` 我来提交最终稿。"),
])
def test_real_owner_quote_keeps_original_offsets_and_inline_titles(store, prefix, task):
    add(store, "own", NOW - HOUR, kind="chat_turn", text=prefix + task)
    (row,) = context_brief.build_brief(store)["items"]
    assert row["type"] == "check_with_owner" and row["title"] == task


@pytest.mark.parametrize("message", ["取消我承诺的纸鸢最终稿。", "撤销我负责的展板任务。"])
def test_canceling_a_promise_cannot_create_a_new_promise(store, message):
    add(store, "cancel", NOW - HOUR, kind="chat_turn", text=message)
    assert not context_brief.build_brief(store)["items"]
