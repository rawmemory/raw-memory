"""Narrow dated agendas and named channels inside packs, after the normal search."""

from datetime import datetime, timedelta

import pytest

from context_hub.mcp_server import execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.overview_query import parse_agenda, parse_overview
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = HubStore(tmp_path / "data", initialize_memory=True)
    try:
        yield store
    finally:
        store.close()


def _day(days, hour=0):
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return int((today + timedelta(days=days, hours=hour)).timestamp() * 1000)


def _put(hub, key, title, start, *, source="calendar.local", project="port", private=False):
    calendar = source.startswith("calendar.")
    ticket = source == "dev.linear"
    return hub.ingest_event(RawEventIn(
        id=f"ev_plan_{key}", t_start=start, t_end=start + 3_600_000, actor="self",
        valid_until=start + 7_200_000 if calendar or ticket else None,
        source=source, kind="calendar_event" if calendar else "issue" if ticket else "note",
        content={"title": title, "text": f"Booked space {key}."}, project=project,
        context={"status": "confirmed", "consumption_mode": "live_state"} if calendar else (
            {"identifier": "HBR-231", "issue_key": "HBR-231", "state": "open"} if ticket else {}
        ),
        provenance={"source_id": key, "connector": "schedule-fixture"},
        privacy={"tier": "local_only" if private else "shareable", "locked": private},
    ), sync_md=False)["event"]["id"]


def _ids(pack, field="raw_evidence"):
    return [item["id"] for item in pack[field]]


def test_bare_meeting_request_matches_dates_not_words_in_notes(hub):
    _put(hub, "memo", "明天有哪些会议 tomorrow meetings", _day(-1), source="notes.manual")
    _put(hub, "secret", "Restricted", _day(1, 8), private=True)
    wanted = _put(hub, "art", "Pottery", _day(1, 9))
    second = _put(hub, "photo", "暗房", _day(1, 14), source="calendar.lark", project="photo")
    _put(hub, "future", "Future", _day(2, 0))
    for query in ("明天有哪些会议？", "tomorrow meetings", "What meetings do I have tomorrow?"):
        pack = execute_recall(hub, query=query, max_tokens=1200)
        assert _ids(pack) == _ids(pack, "live_context") == [wanted, second]
        assert not pack["episodes"] and "Restricted" not in str(pack)
        assert _ids(hub.get_context_pack(query=query, project="port")) == [wanted]
    assert hub.delete_raw(wanted)["deleted"]
    pack = execute_recall(hub, query="明天上午有哪些会议", max_tokens=1200)
    assert not _ids(pack) and not pack["live_context"] and not pack["episodes"]
    assert not pack["memories"] and not pack["active_decisions"]
    assert "Pottery" not in str(pack) and "ev_plan_memo" not in str(pack)


def test_bare_meetings_apply_window_before_live_page_limit(hub):
    for n in range(14):
        _put(hub, f"early{n}", f"Breakfast {n}", _day(1, 6) + n * 60_000)
    wanted = _put(hub, "late", "Pottery", _day(1, 14))
    assert wanted not in {row["id"] for row in hub.get_live_working_context(limit=12)}
    for query in ("明天下午有哪些会议", "tomorrow afternoon meetings"):
        pack = execute_recall(hub, query=query, max_tokens=1200)
        assert _ids(pack) == _ids(pack, "live_context") == [wanted]


def test_bare_agenda_requires_one_unambiguous_read_only_window():
    for text in ("tomorrow's meetings", "What’s on my calendar tomorrow?",
                 "明天的会议", "帮我看看明天的日历"):
        assert parse_agenda(text, now_ms()).window == (_day(1), _day(2))
    for text in ("明天会议纪要", "明天不开会", "明天会议或下周会议", "明天只有哪些会议",
                 "取消明天的会议", "明天设计会议", "calendar", "show meetings",
                 "tomorrow meetings except reviews", "review tomorrow's meetings",
                 "please schedule a meeting tomorrow", "tomorrow or next week meetings",
                 "schedule meetings today", "project tomorrow meetings", "next week’s meeting minutes"):
        assert parse_agenda(text, now_ms()) is None, text


def test_single_named_channel_does_not_repopulate_with_tickets_or_neighbours(hub):
    wanted = _put(hub, "studio", "ElmPier · studio", _day(1, 14))
    _put(hub, "neighbour", "ElmPierPlus · meeting", _day(1, 9))
    _put(hub, "hidden", "ElmPier · hidden", _day(1, 7), private=True)
    mail = _put(hub, "post", "ElmPier · dispatch", now_ms() - 4_000, source="email.local")
    task = _put(hub, "job", "HBR-231: ElmPier", now_ms() - 2_000, source="dev.linear")
    for q, expected in (("ElmPier calendar", wanted), ("ElmPier 邮件", mail)):
        pack = execute_recall(hub, query=q, max_tokens=4000)
        assert _ids(pack) == [expected]
        assert _ids(pack, "live_context") == ([wanted] if expected == wanted else [])
        assert task not in str(pack) and "ElmPierPlus" not in str(pack)
        assert "hidden" not in str(pack)
    assert hub.delete_raw(wanted)["deleted"]
    after = execute_recall(hub, query="ElmPier calendar", max_tokens=4000)
    assert not after["raw_evidence"] and not after["episodes"] and not after["live_context"]
    assert "ElmPierPlus" not in str(after) and "HBR-231" not in str(after)


def test_calendar_uses_occurrence_not_import_and_keeps_explicit_project(hub):
    first = _put(hub, "first", "ElmPier · studio", _day(1, 10))
    later = _put(hub, "later", "ElmPier · drawing", _day(3, 11))
    _put(hub, "other", "ElmPierPlus · meeting", _day(1, 8))
    _put(hub, "hidden", "ElmPier · hidden", _day(1, 7), private=True)
    for q in ("ElmPier meetings tomorrow", "ElmPier 明天的会议", "When is the ElmPier meeting tomorrow?"):
        for budget in (1000, 4000):
            pack = execute_recall(hub, query=q, max_tokens=budget)
            assert _ids(pack) == _ids(pack, "live_context") == [first]
            assert "ElmPierPlus" not in str(pack) and "hidden" not in str(pack)
            assert "drawing" not in pack["rendered_markdown"]
    _put(hub, "separate", "ElmPier · showroom", _day(1, 9), project="remote")
    lookup = execute_recall(hub, query="When is the next ElmPier meeting?", project="port", max_tokens=4000)
    assert _ids(lookup) == _ids(lookup, "live_context") == [first, later]
    assert "showroom" not in str(lookup)
    missed = execute_recall(hub, query="ElmPier meetings yesterday", max_tokens=4000)
    assert not missed["raw_evidence"] and not missed["live_context"] and not missed["episodes"]


def test_calendar_intervals_cross_local_midnight(hub):
    # An appointment ending at midnight belongs to the previous day.
    _put(hub, "end", "NorthQuay · shift", _day(1) - 3_600_000)
    overlap = _put(hub, "overlap", "NorthQuay · handover", _day(1) - 1_800_000)
    _put(hub, "next", "NorthQuay · studio", _day(2))
    pack = execute_recall(hub, query="NorthQuay calendar tomorrow", max_tokens=4000)
    assert _ids(pack) == _ids(pack, "live_context") == [overlap]


def test_calendar_in_named_week_and_untargeted_controls(hub):
    monday = 7 - datetime.today().weekday()
    wanted = _put(hub, "wanted", "松桥工坊 · 设计", _day(monday, 12))
    _put(hub, "other", "松桥工坊东区 · 例会", _day(monday, 9))
    _put(hub, "previous", "松桥工坊 · 其他", _day(-1, 16))
    for q in ("松桥工坊 下周例会", "松桥工坊 meetings next week", "松桥工坊下周例会几点？"):
        pack = execute_recall(hub, query=q, max_tokens=4000)
        assert _ids(pack) == _ids(pack, "live_context") == [wanted]
        assert "东区" not in str(pack)
    for q in ("ElmPier latest status last week", "ElmPier calendar without email",
              "ElmPier and SunPier next meeting", "next week's meeting"):
        assert parse_overview(q, ["ElmPier · studio", "SunPier · plans"], context_at=now_ms()) is None


@pytest.mark.parametrize("date", [datetime(2026, 3, 8), datetime(2026, 11, 1)])
def test_calendar_local_midnights_are_independent(date):
    lower = int(date.timestamp() * 1000)
    upper = int((date + timedelta(days=1)).timestamp() * 1000)
    for phrase in ("meetings today", "今天的会议"):
        plan = parse_overview("ElmPier " + phrase, ["ElmPier · studio"], context_at=lower + 10_000)
        assert plan.window == (lower, upper)
        assert not plan.matches_time(lower - 1, lower)
        assert plan.matches_time(lower - 1, lower + 1)
        assert plan.matches_time(upper - 1, None)
        assert not plan.matches_time(upper, upper + 1)
