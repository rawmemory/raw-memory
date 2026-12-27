"""A date-only card follows the owner's calendar. An exact deadline follows the clock."""

import datetime as dt
import time
from contextlib import closing

import pytest

from context_hub import md_memory, md_memory_bridge, store
from context_hub.md_memory import MarkdownMemoryStore


@pytest.fixture
def local_clock(tmp_path):
    if not hasattr(time, "tzset"):
        pytest.skip("Changing the test process timezone requires tzset")
    clock = [0]

    def set_clock(zone, instant):
        monkeypatch.setenv("TZ", zone)
        time.tzset()
        clock[0] = int(dt.datetime.fromisoformat(instant).timestamp() * 1000)
        return clock

    def today():
        return dt.datetime.fromtimestamp(clock[0] / 1000).date().isoformat()

    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setenv("HOME", str(tmp_path))
            for module in (md_memory, md_memory_bridge, store):
                monkeypatch.setattr(module, "now_ms", lambda: clock[0])
            for module in (md_memory, md_memory_bridge):
                monkeypatch.setattr(module, "_today_iso", today)
            yield set_clock
    finally:
        time.tzset()


@pytest.mark.parametrize(("zone", "instant", "day"), [
    ("UTC", "2030-01-17T16:12:00Z", "2030-01-17"),
    ("Asia/Shanghai", "2030-01-17T16:12:00Z", "2030-01-18"),
    ("America/Los_Angeles", "2030-01-18T01:12:00Z", "2030-01-17"),
])
def test_mirror_uses_local_date_and_expires_at_the_exact_millisecond(tmp_path, local_clock, zone, instant, day):
    clock = local_clock(zone, instant)
    deadline = clock[0] + 30_000
    with closing(store.HubStore(tmp_path)) as hub:
        ref = hub.ingest_event(dict(
            source="ai_chat", kind="chat_turn", actor="self", t_start=clock[0] - 5_000,
            content={"text": "Short lived instruction."},
            provenance={"connector": "fixture", "source_id": "advice"},
            privacy={"tier": "shareable"},
        ), sync_md=False)["event"]["id"]
        memory = hub.save_manual_memory(dict(
            title="Temporary instruction", body="Pause synthetic indexing.",
            kind="workflow", expires_at=deadline, evidence_ids=[ref],
        ), sync_md=False)
        ms = MarkdownMemoryStore(tmp_path / "memory")
        ms.reindex_toc()
        md_memory_bridge.sync_sqlite_to_markdown_memory(hub)
        ms.reindex_toc()
        clock[0] = deadline - 1
        card, = md_memory_bridge.load_active_markdown_cards(tmp_path)
        assert card.id == memory["id"] and card.expires_at_ms == deadline
        assert card.expires_at == card.as_of == day
        assert "Pause synthetic" in md_memory_bridge.render_markdown_hook_context(tmp_path)
        paths = (ms.root / card.rel_path, ms.toc_path, ms.manifest_path)
        untouched = [p.read_bytes() for p in paths]
        clock[0] = deadline
        assert not ms.list_cards()
        assert not md_memory_bridge.load_active_markdown_cards(tmp_path)
        assert "Pause synthetic" not in md_memory_bridge.render_markdown_hook_context(tmp_path)
        assert [p.read_bytes() for p in paths] == untouched


def test_preexisting_utc_date_cannot_shorten_a_precise_receipt(local_clock):
    clock = local_clock("Asia/Shanghai", "2030-01-17T16:00:05Z")
    deadline = clock[0] + 1
    card = md_memory._parse_markdown_document(
        '---\nexpires_at: "2030-01-17"\n---\n# Short instruction\nWait.',
        rel_path="user/legacy.md", manifest_entry={"sqlite_expires_at_ms": deadline},
    )
    assert card.available()
    clock[0] = deadline
    assert not card.available()


def test_explicit_start_in_an_older_utc_mirror_is_not_delayed_to_local_midnight(local_clock):
    clock = local_clock("America/Los_Angeles", "2030-01-18T01:59:59.999Z")
    card = md_memory._parse_markdown_document(
        '---\nas_of: "2030-01-18"\n---\n# Plan\nProceed.',
        rel_path="user/legacy.md", manifest_entry={"sqlite_valid_at_ms": clock[0] + 1},
    )
    assert not card.available()
    clock[0] += 1
    assert card.available()


@pytest.mark.parametrize(("zone", "start", "day", "next_midnight"), [
    ("UTC", "2030-01-18T00:00:00Z", "2030-01-18", "2030-01-19T00:00:00Z"),
    ("Asia/Shanghai", "2030-01-17T16:00:00Z", "2030-01-18", "2030-01-18T16:00:00Z"),
    # A local day spans only 23 hours when summer time starts.
    ("America/Los_Angeles", "2030-03-10T08:00:00Z", "2030-03-10", "2030-03-11T07:00:00Z"),
    ("America/Los_Angeles", "2030-11-03T07:00:00Z", "2030-11-03", "2030-11-04T08:00:00Z"),
])
def test_native_date_only_window_includes_the_entire_local_day(local_clock, zone, start, day, next_midnight):
    clock = local_clock(zone, start)
    end = int(dt.datetime.fromisoformat(next_midnight).timestamp() * 1000)
    card = md_memory.MarkdownCard(
        id="owner", rel_path="user/owner.md", title="Today", body="Use the owner calendar.",
        as_of=day, expires_at=day,
    )
    assert card.available()
    item, = md_memory_bridge._markdown_inventory_items([card], {})
    assert item["created_at"] == clock[0] and item["expires_at"] == end
    clock[0] -= 1
    assert not card.available()
    clock[0] = end - 1
    assert card.available()
    clock[0] = end
    assert not card.available()
