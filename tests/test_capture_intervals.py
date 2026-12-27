"""Owner history marks observations, not the time or quantity of inferred losses."""

import json
import sqlite3
from contextlib import closing

import pytest

from context_eval.workbench_capture_health import DAY, snapshot

END = 1_800_000_000_000
START = END - 30 * DAY


def event(
    at,
    *,
    source="window",
    kind="window_focus",
    context=None,
    until=None,
    deleted=False,
    written=None,
    broken=False,
):
    doc = "{" if broken else json.dumps({"context": context, "body": "private text"})
    return source, kind, at, written or at, until, deleted, doc


def report(path, events, *sources):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE raw_events(
            source TEXT, kind TEXT, t_start INTEGER, created_at INTEGER,
            valid_until INTEGER, deleted INTEGER, event_json TEXT, connector TEXT,
            id TEXT, device_id TEXT, source_id TEXT)""")
        conn.executemany(
            """INSERT INTO raw_events(source,kind,t_start,created_at,valid_until,deleted,event_json)
               VALUES(?,?,?,?,?,?,?)""",
            events,
        )
        conn.commit()
    original = path.read_bytes()
    data = snapshot(path, END, plugins=[{"source_namespace": src} for src in sources])
    assert path.read_bytes() == original
    assert "private" not in json.dumps(data)
    return data


def good(at, **kwargs):
    return event(at, context={"window_title": "private title"}, **kwargs)


def blank(at, **kwargs):
    return event(at, context={"window_title": " \n"}, **kwargs)


@pytest.mark.parametrize("reverse", [False, True])
def test_title_runs_recover_in_event_order_and_keep_first_denial_separate(tmp_path, reverse):
    at = END - 100
    events = [
        good(at),
        *[blank(at + i) for i in range(1, 10)],
        event(at + 10, context={"window_title_status": "access_revoked"}),
        event(at + 11, context={"accessibility_trusted": False}),
        good(at + 12, deleted=True),
        good(at + 13, until=END),
        event(at + 14, broken=True),
        event(at + 15, context={"window_title": 5}),
        good(at + 16, written=END - 1),
        *[blank(at + i) for i in range(17, 27)],
        good(at + 27, written=END),
        good(END, written=END - 1),
    ]
    data = report(tmp_path / "events", reversed(events) if reverse else events)
    assert data["intervals"] == [
        {
            "source": "window",
            "kind": "window_focus",
            "reason": "title_empty",
            "prior_good_ms": at + 16,
            "start_ms": at + 17,
            "last_ms": at + 26,
            "count": 10,
            "resumed_ms": None,
        },
        {
            "source": "window",
            "kind": "window_focus",
            "reason": "title_denied",
            "prior_good_ms": at,
            "start_ms": at + 1,
            "first_denied_ms": at + 10,
            "last_ms": at + 11,
            "count": 11,
            "resumed_ms": at + 16,
        },
    ]
    assert not data["intervals_truncated"]


@pytest.mark.parametrize("reverse", [False, True])
def test_tied_readable_sample_dominates_denial_and_short_runs_do_not_join(tmp_path, reverse):
    at = START + 100
    events = [
        *[blank(at + i) for i in range(9)],
        good(at + 9),
        event(at + 9, context={"accessibility_trusted": False}),
        *[blank(at + i) for i in range(10, 19)],
    ]
    data = report(tmp_path / "events", reversed(events) if reverse else events)
    assert data["intervals"] == []
    title = data["channels"][0]["title"]
    assert title["empty_run"] == 9
    assert title["latest_permission"] is None


def test_no_invented_left_boundary_or_recovery(tmp_path):
    events = [
        good(START - 1),
        *[blank(START + i) for i in range(10)],
        blank(START + 10, deleted=True),
        good(END - 3, until=END),
        good(END - 2, until="invalid"),
    ]
    data = report(tmp_path / "events", events)
    (row,) = data["intervals"]
    assert row["prior_good_ms"] is None
    assert row["resumed_ms"] is None
    assert row["start_ms"] == START and row["last_ms"] == START + 9
    # Owner volume retains expired rows even though they cannot close a warning interval.
    assert data["channels"][0]["count_30d"] == 12


def day(n):
    return START + n * DAY


@pytest.mark.parametrize(
    "source,target,peer",
    [
        ("im.one", "notification_message", "visible_message"),
        ("browser", "page_read", "page_visit"),
    ],
)
def test_same_source_activity_and_next_actual_evidence(tmp_path, source, target, peer):
    def item(at, kind, **changes):
        return event(at, source=source, kind=kind, **changes)

    events = [
        *[item(day(i), target) for i in (0, 2, 3)],
        item(day(4) + 13, peer),
        item(day(4) + 2, peer),
        item(day(4) + 1, peer, until=END),
        item(day(5) + 8, peer),
        item(day(5) + 9, peer, deleted=True),
        item(day(5) + 10, target, until=END),
        item(day(6), target, deleted=True),
        item(day(7), peer),  # One isolated day between quiet days is insufficient.
        item(day(9) + 10, target),
        item(day(9) + 1, target, written=END - 1),
        item(day(28), peer),
        item(END - 1, peer),
        item(END - 1, target, written=END),
    ]
    data = report(tmp_path / "events", reversed(events), source)
    assert data["intervals"] == [
        {
            "source": source,
            "kind": target,
            "reason": "peer_only",
            "start_ms": day(28),
            "last_ms": END - 1,
            "resumed_ms": None,
            "count": 2,
        },
        {
            "source": source,
            "kind": target,
            "reason": "peer_only",
            "start_ms": day(4) + 2,
            "last_ms": day(5) + 8,
            "resumed_ms": day(9) + 1,
            "count": 3,
        },
    ]
    row = next(r for r in data["channels"] if r["kind"] == peer)
    assert row["count_30d"] == 7 and row["days"][4] == 3


def test_no_cross_source_activity_or_future_baseline(tmp_path):
    def notify(source, *days):
        return [event(day(i), source=source, kind="notification_message") for i in days]

    def visible(source, *days):
        return [event(day(i), source=source, kind="visible_message") for i in days]

    events = [
        *notify("im.a", 1, 2, 3),
        *visible("im.b", 4, 5),
        *notify("im.b", 6, 7, 8),
        *notify("im.c", 1, 1, 2),
        *visible("im.c", 4, 5),
        *notify("im.d", 1, 2, 3),
        *visible("im.d", 4, 6),
        *notify("private.a", 0, 1, 2),
        *visible("private.b", 3, 4),
        *notify("im.e", 1, 2, 3),
        *visible("im.e", 4),
        event(day(5), source="im.e", kind="visible_message", until=END),
    ]
    data = report(tmp_path / "events", events, "im.a", "im.b", "im.c", "im.d", "im.e")
    assert data["intervals"] == []


@pytest.mark.parametrize("n", [24, 25, 30])
def test_recent_history_is_bounded_and_truncation_is_explicit(tmp_path, n):
    events = []
    for i in range(n):
        at = START + i * 100
        events += [blank(at + j) for j in range(10)]
        events += [good(at + 10)]
    data = report(tmp_path / "events", reversed(events))
    assert data["intervals_truncated"] is (n > 24)
    assert [row["start_ms"] for row in data["intervals"]] == [
        START + i * 100 for i in range(n - 1, n - 25, -1)
    ]
