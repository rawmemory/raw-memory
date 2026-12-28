"""Dated meeting intent is narrower than a calendar or task lookup."""

import time
from datetime import datetime, timedelta

import pytest

from context_hub import cli
from context_hub.mcp_server import execute_expand, execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.overview_query import parse_agenda, parse_overview
from context_hub.store import HubStore, HubStoreError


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


def _add(store, key, source, kind, start, end=None, *, subject="FenGate", **flags):
    event = RawEventIn(
        id=f"ev_plan_{key}", actor="owner", source=source, kind=kind,
        t_start=start, t_end=end, valid_until=(end or start) + 86_400_000,
        content={"title": f"{subject} · {key}", "text": f"Details for {key}."},
        context={"status": "confirmed" if kind == "calendar_event" else "open",
                 "consumption_mode": "live_state", **flags},
        provenance={"connector": "fixture", "source_id": key},
        privacy={"tier": "shareable", "device_bound": True},
    )
    return store.ingest_event(event, sync_md=False)["event"]["id"]


def test_bare_meetings_honor_lifecycle_and_do_not_treat_holidays_as_meetings(hub):
    for key, flags in (
        ("closed", {"status": "cancelled"}), ("cancelled", {"cancelled": True}),
        ("declined", {"self_rsvp_status": "declined"}), ("inferred", {"start_inferred": True}),
        ("holiday", {"calendar_kind": "holiday"}), ("birthday", {"calendar_type": "birthday"}),
    ):
        _add(hub, key, "calendar.local", "calendar_event", _at(1, 10), **flags)
    rem = _add(hub, "due", "calendar.local", "reminder", _at(1, 11))
    span = _add(hub, "span", "calendar.lark", "calendar_event", _at(0, 23), _at(1, 1))
    _add(hub, "touch", "calendar.lark", "calendar_event", _at(0, 23), _at(1, 0))
    for query in ("tomorrow meetings", "明天有哪些会议"):
        pack = execute_recall(hub, query=query, max_tokens=1200)
        assert [r["id"] for r in pack["raw_evidence"]] == [span]
        assert [r["id"] for r in pack["live_context"]] == [span]
    calendar = execute_recall(hub, query="明天的日历", max_tokens=4000)
    assert {r["id"] for r in calendar["live_context"]} == {
        span, rem, "ev_plan_holiday", "ev_plan_birthday",
    }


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


def test_calendar_window_cannot_borrow_a_sibling_task_interval(hub):
    # These two tasks share an episode. Its aggregate interval ends tomorrow,
    # but the heading comes from the later-created, undated task.
    now = now_ms()
    absent = _add(hub, "undated", "calendar.lark", "task", now)
    span = _add(hub, "active", "calendar.lark", "task", now - 60_000, _at(1, 18))
    general = execute_recall(hub, query="FenGate calendar", max_tokens=4000)
    assert any(r["title"] == "FenGate · undated" for r in general["episodes"])
    for query in ("FenGate calendar tomorrow", "FenGate 明天的日历"):
        pack = execute_recall(hub, query=query, max_tokens=4000)
        assert [r["id"] for r in pack["raw_evidence"]] == [span]
        assert [r["id"] for r in pack["live_context"]] == [span]
        assert all(r["title"] == "FenGate · active" for r in pack["episodes"])
        assert absent not in str(pack)


def test_english_half_days_match_local_chinese_windows(hub):
    for key, hour in (("early", 9), ("midday", 12), ("late", 15)):
        _add(hub, key, "calendar.local", "calendar_event", _at(1, hour))
    for phrase, keys in (
        ("meetings tomorrow morning", ["early"]),
        ("tomorrow afternoon meetings", ["midday", "late"]),
        ("明天上午的会议", ["early"]),
        ("明天下午的会议", ["midday", "late"]),
    ):
        pack = execute_recall(hub, query="FenGate " + phrase, max_tokens=4000)
        expected = ["ev_plan_" + k for k in keys]
        assert [x["id"] for x in pack["raw_evidence"]] == expected
        assert [x["id"] for x in pack["live_context"]] == expected


def test_ordinary_notes_recaps_and_unparsed_modifiers_keep_normal_search():
    headings = ["Design · spec", "FenGate · studio"]
    for q in ("design notes", "FenGate 昨天会议总结", "FenGate 昨天会议纪要",
              "FenGate meeting summary yesterday", "FenGate tomorrow afternoon meeting minutes",
              "FenGate 明天中午会议总结", "FenGate 本周四晚会议",
              "FenGate 明天中午会议纪要", "FenGate meetings tomorrow noon summary"):
        assert parse_overview(q, headings, context_at=now_ms()) is None
    undated = parse_overview("FenGate 中午会议", headings, context_at=now_ms())
    assert undated is None or undated.window is None


@pytest.mark.parametrize("typed", ["fengate", "gate123", "ivy-hill"])
def test_dated_schedule_can_reuse_distinctive_spelling_from_exact_visible_heading(typed):
    titles = ["FenGate · Install", "Gate123 · Calendar", "Ivy-Hill · agenda"]
    parsed = parse_overview(f"{typed} meetings tomorrow", titles, context_at=now_ms())
    assert parsed is not None and parsed.meetings_only and parsed.window
    assert parse_overview("design meetings tomorrow", ["Design · review"], context_at=now_ms()) is None
    assert parse_overview("design notes", ["DesignDocs · review"], context_at=now_ms()) is None


@pytest.mark.parametrize("scenario", ["absent", "present", "withdrawn"])
def test_noon_meeting_respects_project_kind_and_withdrawal(hub, scenario, capsys):
    query = "FenGate 明天中午会议"
    for key, days, hour in (("morning", 1, 9), ("afternoon", 1, 15), ("otherday", 2, 12)):
        _add(hub, key, "calendar.local", "calendar_event", _at(days, hour))
    _add(hub, "reminder", "calendar.local", "reminder", _at(1, 12))
    _add(hub, "memo", "notes.manual", "note", _at(1, 12))
    _add(hub, "sibling", "calendar.local", "calendar_event", _at(1, 12), subject="FenGateWest")
    expected = []
    if scenario != "absent":
        item = _add(hub, "noon", "calendar.local", "calendar_event", _at(1, 12))
        if scenario == "withdrawn":
            assert hub.delete_raw(item)["deleted"]
            with pytest.raises(HubStoreError):
                execute_expand(hub, item_id=item, kind="raw")
        else:
            expected.append(item)
    pack = execute_recall(hub, query=query, max_tokens=4000)
    assert [r["id"] for r in pack["raw_evidence"]] == expected
    assert [r["id"] for r in pack["live_context"]] == expected
    assert all(r["title"] == "FenGate · noon" for r in pack["episodes"])
    if not expected:
        assert not pack["episodes"]
    for key in ("morning", "afternoon", "otherday", "memo", "sibling", "reminder"):
        assert f"ev_plan_{key}" not in str(pack)
    assert cli.main(["--data-dir", str(hub.data_dir), "recall", query, "--budget", "1000"]) == 0
    output = capsys.readouterr().out
    assert ("FenGate · noon" in output) == bool(expected)
    assert "FenGateWest" not in output and "FenGate · memo" not in output
    if expected:
        assert "Details for noon." in str(execute_expand(hub, item_id=expected[0], kind="raw"))
        assert "FenGate · noon" in pack["rendered_markdown"]
    else:
        assert "ev_plan_noon" not in str(pack)


def test_local_noon_boundaries_for_bare_and_named_meetings(hub):
    lower, upper = _at(1, 11), _at(1, 13)
    for key, start, end in (
        ("touch", lower - 60_000, lower), ("overlap", lower - 60_000, lower + 60_000),
        ("start", lower, None), ("last", upper - 1, None), ("end", upper, None),
    ):
        _add(hub, key, "calendar.local", "calendar_event", start, end)
    for phrase in (
        "明天中午会议", "明天 中午会议", "tomorrow noon meetings",
        "meetings tomorrow midday", "meetings tomorrow at noon",
    ):
        agenda = parse_agenda(phrase, now_ms())
        plan = parse_overview("FenGate " + phrase, ["FenGate · start"], context_at=now_ms())
        for intent in (agenda, plan):
            assert intent and intent.window == (lower, upper) and intent.meetings_only
        for query in (phrase, "FenGate " + phrase):
            pack = execute_recall(hub, query=query, max_tokens=4000)
            for field in ("raw_evidence", "live_context"):
                assert [r["id"] for r in pack[field]] == ["ev_plan_overlap", "ev_plan_start", "ev_plan_last"]


@pytest.mark.parametrize("zone", ["Asia/Shanghai", "UTC", "America/Los_Angeles"])
def test_noon_stays_on_the_requested_civil_day_across_dst(zone, monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("Needs a configurable local timezone")
    try:
        with monkeypatch.context() as env:
            env.setenv("TZ", zone)
            time.tzset()
            for day in (datetime(2026, 3, 8), datetime(2026, 11, 1)):
                previous = int((day - timedelta(hours=6)).timestamp() * 1000)
                expected = tuple(int(day.replace(hour=h).timestamp() * 1000) for h in (11, 13))
                for phrase in ("明天中午会议", "本周日中午会议", "meetings tomorrow at noon"):
                    agenda = parse_agenda(phrase, previous)
                    assert agenda and agenda.meetings_only and agenda.window == expected
    finally:
        time.tzset()


def test_noon_lookup_after_last_heading_withdrawn_cannot_use_unrelated_recent_context(hub):
    item = _add(hub, "noon", "calendar.local", "calendar_event", _at(1, 12))
    _add(hub, "other", "calendar.local", "calendar_event", _at(1, 12), subject="Sunset")
    assert hub.delete_raw(item)["deleted"]
    pack = execute_recall(hub, query="FenGate 明天中午会议", max_tokens=4000)
    assert not pack["raw_evidence"] and not pack["live_context"] and not pack["episodes"]
    assert "Sunset" not in str(pack)
