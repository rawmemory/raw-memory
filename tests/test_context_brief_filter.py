"""Busy calendars and quoted owner signals must be filtered before their output limits."""

from contextlib import closing
from datetime import UTC, datetime

import pytest

from context_hub import context_brief
from context_hub.context_stream import RawContext
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

MINUTE = 60_000
HOUR = 60 * MINUTE


@pytest.fixture
def agenda(tmp_path, monkeypatch):
    now = now_ms()
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    with closing(HubStore(tmp_path)) as store:
        yield store, now


def add(store, key, at, *, end=None, title=None, body=None, project="workshop", tier="shareable",
        kind="calendar_event", source="calendar.local", actor="owner", **context):
    store.ingest_event({
        "id": f"ev_{key}", "kind": kind, "source": source, "actor": actor, "project": project,
        "t_start": at, "t_end": end, "valid_until": now_ms() + 72 * HOUR,
        "privacy": {"tier": tier}, "context": context,
        "content": {"title": title or key, "text": body or title or key},
        "provenance": {"connector": "sample", "source_id": key},
    })


def test_filter_precedes_busy_due_and_work_limits_and_pins_revalidate(agenda):
    store, now = agenda
    with store.batch_write():
        for i in range(49):
            end = now + (i + 2) * MINUTE
            add(store, f"slot{i}", end - MINUTE, end=end)
            add(store, f"due{i}", now - HOUR, end=end, kind="reminder", has_due_date=True)
            add(store, f"stop{i}", now - i, source="work.board", kind="issue", state="blocked")
        add(store, "first", now + HOUR, end=now + 2 * HOUR, title="Straße design")
        add(store, "second", now + HOUR + 1, end=now + 3 * HOUR, title="Straße review")
        add(store, "deadline", now - HOUR, end=now + 4 * HOUR,
            kind="reminder", has_due_date=True, title="Straße deadline")
        add(store, "blocked", now - HOUR, source="work.board", kind="issue",
            state="blocked", title="Straße blocker")
        for key, scope in [
            ("private", {"tier": "local_only"}), ("masked", {"tier": "redacted"}),
            ("other", {"project": "another"}), ("guess", {"project_inferred": True}),
        ]:
            add(store, key, now + 500, end=now + 2 * HOUR, title="Straße", **scope)
    for cloud in (False, True):
        brief = context_brief.build_brief(
            store, query="STRASSE", project="workshop", cloud=cloud, transport=True, max_tokens=1800,
        )
        assert context_brief._fits(brief, 1800, True)
        rows = {r["id"]: r for r in brief["items"]}
        expected = {"ev_first", "ev_second", "ev_deadline", "ev_blocked"}
        assert set(rows) == (expected if cloud else expected | {"ev_masked"})
        assert rows["ev_deadline"]["type"] == "due" and rows["ev_blocked"]["type"] == "blocked"
        assert "ev_second" in rows["ev_first"]["overlaps"]
        assert "ev_first" in rows["ev_second"]["overlaps"]
        match = rows["ev_first"]
        pin = {"raw_id": match["id"], "stamp": match["stamp"], "shareable_only": cloud}
        assert RawContext(store).expand(**pin)["text"] == "Straße design"
    store.update_raw_privacy("ev_first", "local_only")
    with pytest.raises(HubStoreError):
        RawContext(store).expand(**pin)


@pytest.mark.parametrize("query", ["", "workshop"])
def test_first_late_collision_has_both_citations_within_the_busy_limit(agenda, query, monkeypatch):
    store, now = agenda
    with store.batch_write():
        for i in range(55):
            at = now + (i + 1) * MINUTE
            add(store, f"slot{i}", at, end=at + MINUTE)
        add(store, "left", now + HOUR, end=now + 2 * HOUR)
        add(store, "right", now + 2 * HOUR - 1, end=now + 3 * HOUR)
    seen = []
    original = context_brief.event_stamp

    def count(row):
        seen.append(row["id"])
        return original(row)

    monkeypatch.setattr(context_brief, "event_stamp", count)
    brief = context_brief.build_brief(store, query=query, max_tokens=1000, transport=True)
    assert len(seen) == 48
    rows = {r["id"]: r for r in brief["items"]}
    assert "ev_slot0" in rows
    assert rows["ev_left"]["overlaps"] == ["ev_right"]
    assert rows["ev_right"]["overlaps"] == ["ev_left"]
    assert brief["truncated"] and context_brief._fits(brief, 1000, True)


def test_query_only_matches_projected_fields_and_literal_punctuation(agenda):
    store, now = agenda
    add(store, "one", now + HOUR, title="Agenda 90%_done", body="invisible")
    add(store, "two", now + HOUR, title="Review", project="guessed", project_inferred=True)
    add(store, "three", now + HOUR, title="/home/hiddenfolder/files")
    add(store, "four", now + HOUR, title="z" * 130 + "beyondlimit")
    for query in ("invisible", "guessed", "hiddenfolder", "beyondlimit", "' OR 1=1 --"):
        assert context_brief.build_brief(store, query=query)["items"] == []
    result = context_brief.build_brief(store, query="%_")
    assert [r["id"] for r in result["items"]] == ["ev_one"]


def test_query_precedes_decision_and_signal_output_caps_without_reviving_old_turns(agenda):
    store, now = agenda
    decisions = []
    for i in range(7):
        add(store, f"note{i}", now - HOUR, source="notes.manual", kind="note", actor="self")
        decisions.append({
            "topic": f"choice{i}", "statement": "Use linen" if i == 6 else f"Use board {i}",
            "authority": "user_confirmed", "project": "workshop", "valid_at": now - 1000 - i,
            "evidence_ids": [f"ev_note{i}"],
        })
        add(store, f"ask{i}", now - 5000 - i, source="ai_chat", kind="chat_turn", actor="self",
            role="user", origin="user", session_id=f"chat{i}",
            title="我来提交 linen 最终稿。" if i == 6 else "我来提交最终稿。")
    store.commit_curation_batch({"curator_agent": "owner", "decisions": decisions}, sync_md=False)
    assert {r["id"] for r in context_brief.build_brief(store, query="linen")["items"]} == {"ev_ask6", "ev_note6"}
    add(store, "cancel", now - 100, source="ai_chat", kind="chat_turn", actor="self", role="user",
        origin="user", session_id="chat6", title="取消之前的安排。", tier="local_only")
    assert [r["id"] for r in context_brief.build_brief(store, query="linen")["items"]] == ["ev_note6"]


@pytest.mark.parametrize("count", [1, 49])
def test_date_only_deadline_never_uses_creation_time_for_priority(agenda, monkeypatch, count):
    store, _ = agenda
    now = int(datetime(2026, 6, 4, 15, tzinfo=UTC).timestamp() * 1000)
    monkeypatch.setattr(context_brief, "now_ms", lambda: now)
    with store.batch_write():
        for i in range(count):
            # Created today without an end time. The civil deadline is tomorrow.
            add(store, f"later{i}", now - HOUR, kind="task", due_date="2026-06-05", timezone="UTC")
        add(store, "urgent", now - HOUR, kind="task", end=now + 2 * HOUR, due="2026-06-04T17:00:00Z")
    items = context_brief.build_brief(store, max_tokens=1000)["items"]
    assert items[0]["id"] == "ev_urgent"
    assert items[1]["at"] == "2026-06-05"
