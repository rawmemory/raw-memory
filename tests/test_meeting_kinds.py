"""Dated meeting intent is narrower than a calendar or task lookup."""

from datetime import datetime, timedelta

import pytest

from context_hub.mcp_server import execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.overview_query import parse_overview
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = HubStore(tmp_path / "synthetic")
    try:
        yield store
    finally:
        store.close()


def _at(days, hour):
    today = datetime.now().replace(hour=hour, minute=0, second=0, microsecond=0)
    return int((today + timedelta(days=days)).timestamp() * 1000)


def _add(store, key, source, kind, start, end=None):
    event = RawEventIn(
        id=f"ev_plan_{key}", actor="owner", source=source, kind=kind,
        t_start=start, t_end=end, valid_until=(end or start) + 86_400_000,
        content={"title": f"FenGate · {key}", "text": f"Details for {key}."},
        context={"status": "confirmed" if kind == "calendar_event" else "open",
                 "consumption_mode": "live_state"},
        provenance={"connector": "fixture", "source_id": key},
        privacy={"tier": "shareable", "device_bound": True},
    )
    return store.ingest_event(event, sync_md=False)["event"]["id"]


@pytest.mark.parametrize("source,kind", [("calendar.local", "reminder"), ("calendar.lark", "task")])
def test_reminders_and_tasks_never_substitute_for_dated_meetings(hub, source, kind):
    # An undated task can have its creation time as its only timestamp.
    created = _add(hub, "undated", source, kind, now_ms())
    due = _add(hub, "due", source, kind, _at(1, 10), _at(1, 10))
    span = _add(hub, "span", source, kind, _at(0, 10), _at(2, 11))
    for query in ("FenGate meetings today", "FenGate 明天的会议"):
        pack = execute_recall(hub, query=query, max_tokens=4000)
        assert not pack["raw_evidence"] and not pack["live_context"] and not pack["episodes"]
        assert all(eid not in str(pack) for eid in (created, due, span))

    item = _add(hub, "studio", source, "calendar_event", _at(1, 12), _at(1, 13))
    for query in (
        "FenGate next meeting", "FenGate meetings tomorrow", "FenGate 明天例会",
        "fengate next meeting", "fengate 明天例会",
    ):
        pack = execute_recall(hub, query=query, max_tokens=4000)
        assert [r["id"] for r in pack["raw_evidence"]] == [item]
        assert [r["id"] for r in pack["live_context"]] == [item]
        assert all(r["title"] == "FenGate · studio" for r in pack["episodes"])
        assert all(eid not in str(pack) for eid in (created, due, span))
    calendar = execute_recall(hub, query="FenGate calendar tomorrow", max_tokens=4000)
    assert {r["id"] for r in calendar["live_context"]} == {due, span, item}
    general = execute_recall(hub, query="FenGate calendar", max_tokens=4000)
    assert {r["id"] for r in general["live_context"]} == {created, due, span, item}


def test_chinese_weekday_and_half_day_do_not_expand_to_the_entire_week(hub):
    monday = 7 - datetime.today().weekday()
    for n, days, hour in (("tue", 1, 15), ("wedam", 2, 9), ("wedpm", 2, 15)):
        _add(hub, n, "calendar.local", "calendar_event", _at(monday + days, hour))
    for phrase, keys in (("下周三会议", ["wedam", "wedpm"]), ("下周三上午例会", ["wedam"]),
                         ("下周三下午会议", ["wedpm"])):
        pack = execute_recall(hub, query="FenGate " + phrase, max_tokens=4000)
        assert [x["id"] for x in pack["raw_evidence"]] == ["ev_plan_" + k for k in keys]
    plan = parse_overview("FenGate 明天下午会议", ["FenGate · studio"], context_at=now_ms())
    assert plan.window == (_at(1, 12), _at(2, 0))


def test_ordinary_notes_recaps_and_unparsed_modifiers_keep_normal_search():
    headings = ["Design · spec", "FenGate · studio"]
    for q in ("design notes", "FenGate 昨天会议总结", "FenGate 昨天会议纪要",
              "FenGate meeting summary yesterday", "FenGate tomorrow afternoon meetings",
              "FenGate 明天中午会议", "FenGate 本周四晚会议"):
        assert parse_overview(q, headings, context_at=now_ms()) is None


@pytest.mark.parametrize("typed", ["fengate", "gate123", "ivy-hill"])
def test_dated_schedule_can_reuse_distinctive_spelling_from_exact_visible_heading(typed):
    titles = ["FenGate · Install", "Gate123 · Calendar", "Ivy-Hill · agenda"]
    parsed = parse_overview(f"{typed} meetings tomorrow", titles, context_at=now_ms())
    assert parsed is not None and parsed.meetings_only and parsed.window
    assert parse_overview("design meetings tomorrow", ["Design · review"], context_at=now_ms()) is None
    assert parse_overview("design notes", ["DesignDocs · review"], context_at=now_ms()) is None
