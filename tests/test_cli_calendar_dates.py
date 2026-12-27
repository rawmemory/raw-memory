"""Calendar dates in plain recall use the host zone at the event, never the lease."""

import datetime as dt
import json
import time
from contextlib import closing

import pytest

from context_hub import cli
from context_hub.models import RawEventIn
from context_hub.store import HubStore


@pytest.fixture
def local_zone(monkeypatch, request):
    if not hasattr(time, "tzset"):
        pytest.skip("Needs a configurable local timezone")
    try:
        with monkeypatch.context() as env:
            env.setenv("TZ", request.param)
            time.tzset()
            yield
    finally:
        time.tzset()


def _event(label, at, *, source="calendar.local", hours=1, **context):
    start = int(at.timestamp() * 1000)
    return RawEventIn(
        source=source,
        kind="calendar_event",
        actor="self",
        t_start=start,
        t_end=start + hours * 3_600_000,
        context={
            "consumption_mode": "live_state",
            "status": "confirmed",
            "valid_until": start + 2 * 86_400_000,
            **context,
        },
        content={"title": label, "text": label},
        provenance={"connector": "fixture", "source_id": label},
        privacy={"tier": "shareable"},
    )


@pytest.mark.parametrize(
    "local_zone", ["Asia/Shanghai", "UTC", "America/Los_Angeles"], indirect=True
)
def test_plain_recall_uses_local_start_on_both_sides_of_midnight(
    tmp_path, capsys, local_zone, monkeypatch
):
    tomorrow = dt.date.today() + dt.timedelta(days=1)
    midnight = dt.datetime.combine(tomorrow, dt.time())
    with closing(HubStore(tmp_path, initialize_memory=True)) as store:
        for label, hour in [("Dawn", 1), ("Night", 23)]:
            store.ingest_event(_event(f"HazelPier · {label}", midnight.replace(hour=hour)))
    args = [
        "--data-dir",
        str(tmp_path),
        "recall",
        "HazelPier meetings tomorrow",
        "--budget",
        "1500",
    ]
    assert cli.main(args) == 0
    lines = [s for s in capsys.readouterr().out.splitlines() if s.startswith("- ")]
    assert len(lines) == 6
    for line in lines:
        assert line.startswith(f"- {tomorrow} ")
        if "[ev_" in line:
            assert line.startswith(f"- {tomorrow} " + ("01:00" if "Dawn" in line else "23:00"))

    # Machine output must not consult the additional presentation metadata.
    monkeypatch.setattr(cli, "_calendar_labels", lambda *_: pytest.fail("JSON looked up dates"))
    assert cli.main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [r["t_start"] for r in result["raw_evidence"]] == [
        int(midnight.replace(hour=h).timestamp() * 1000) for h in (1, 23)
    ]


@pytest.mark.parametrize("local_zone", ["Asia/Shanghai", "America/Los_Angeles"], indirect=True)
def test_all_day_source_dates_and_real_midnight_are_distinct(tmp_path, capsys, local_zone):
    tomorrow = dt.date.today() + dt.timedelta(days=1)
    midnight = dt.datetime.combine(tomorrow, dt.time())
    with closing(HubStore(tmp_path, initialize_memory=True)) as store:
        store.ingest_event(
            _event(
                "CedarPier · Whole",
                midnight,
                hours=24,
                all_day=True,
                start_local_date=tomorrow.isoformat(),
            )
        )
        store.ingest_event(_event("CedarPier · Timed", midnight, source="calendar.second"))
    args = [
        "--data-dir",
        str(tmp_path),
        "recall",
        "CedarPier calendar tomorrow",
        "--budget",
        "1500",
        "--brief",
    ]
    assert cli.main(args) == 0
    lines = [s for s in capsys.readouterr().out.splitlines() if s.startswith("- ")]
    assert len(lines) == 6
    for s in lines:
        if "Whole" in s:
            assert s.startswith(f"- {tomorrow} [")
        elif "[ev_" in s:
            assert s.startswith(f"- {tomorrow} 00:00 [")


@pytest.mark.parametrize("local_zone", ["America/Los_Angeles"], indirect=True)
def test_calendar_day_flags_and_unverified_receipts_cannot_invent_a_clock(tmp_path, local_zone):
    at = dt.datetime(2099, 7, 2, tzinfo=dt.UTC)
    with closing(HubStore(tmp_path)) as store:
        records = {}
        for name, attrs in (
            ("source_day", {"all_day": True, "timezone": "UTC"}),
            ("floating_day", {"start_local_date": "2099-07-02"}),
            ("date_text", {"start": "2099-07-02"}),
            ("bad_zone", {"all_day": True, "timezone": "unavailable"}),
            ("inferred", {"start_inferred": True}),
            ("private", {}),
            ("deleted", {}),
            ("retimed", {}),
            ("summer", {}),
            ("winter", {}),
        ):
            item = _event(name, at.replace(month=1) if name == "winter" else at, **attrs)
            if name == "private":
                item.privacy.tier = "local_only"
                item.privacy.locked = True
            row = store.ingest_event(item, sync_md=False)["event"]
            records[name] = {key: row[key] for key in ("id", "source", "t_start")}
        store.delete_raw(records["deleted"]["id"])
        records["retimed"]["t_start"] += 60_000
        payload = {"raw_evidence": list(records.values())}
        labels = cli._calendar_labels(store, payload)
        printed = {
            name: labels.get((r["id"], r["source"], r["t_start"])) for name, r in records.items()
        }
        assert printed == {
            "source_day": "2099-07-02",
            "floating_day": "2099-07-02",
            "date_text": "2099-07-02",
            "bad_zone": None,
            "inferred": None,
            "private": None,
            "deleted": None,
            "retimed": None,
            "summer": "2099-07-01 17:00",
            "winter": "2099-01-01 16:00",
        }


@pytest.mark.parametrize("local_zone", ["Asia/Shanghai"], indirect=True)
def test_non_calendar_dates_and_lease_only_items(local_zone):
    stamp = int(dt.datetime(2027, 1, 2, 1).timestamp() * 1000)
    text, _, _ = cli._format_recall_plain(
        {
            "raw_evidence": [{"id": "note", "source": "notes.manual", "t_start": stamp}],
            "live_context": [
                {"id": "lease", "source": "calendar.local", "valid_until": stamp},
                {"id": "task", "source": "calendar.local", "kind": "task", "t_start": stamp},
            ],
        }
    )
    assert "- 2027-01-01 [note]" in text
    assert "- [lease]" in text
    assert "- 2027-01-02 [task]" in text
