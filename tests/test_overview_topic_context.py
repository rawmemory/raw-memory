"""A named project's supplemental context must also support a specific topic."""

import pytest

from context_hub.mcp_server import execute_recall
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = HubStore(tmp_path / "hub", initialize_memory=True)
    try:
        yield store
    finally:
        store.close()


def _add(hub, n, title, body, *, calendar=False, blocked=False, private=False):
    start = now_ms() + (n * 1_800_000 if calendar else -60_000)
    key = f"PRM-{500 + n}"
    row = RawEventIn(
        id=f"ev_subject_{n}", actor="self", project="board",
        t_start=start, t_end=start + (900_000 if calendar else 0),
        valid_until=start + 86_400_000,
        kind="calendar_event" if calendar else "issue",
        source="calendar.local" if calendar else "dev.linear",
        content={"title": title if calendar else f"{key}: {title}", "text": body},
        context={"status": "confirmed", "consumption_mode": "live_state"} if calendar else {
            "identifier": key, "issue_key": key,
            "state": "blocked" if blocked else "open",
            "work_lifecycle": "blocked" if blocked else "in_progress",
        },
        provenance={
            "connector": "rawmemory-connector-apple-calendar" if calendar else "rawmemory-connector-linear",
            "source_id": key,
        },
        privacy={"tier": "local_only" if private else "shareable", "locked": private},
    )
    return hub.ingest_event(row, sync_md=False)["event"]["id"]


def _live(pack):
    return {r["id"] for r in pack["live_context"]}


@pytest.mark.parametrize("name,peer,topic", [
    ("木桥画室", "木桥画室东区", "contract"),
    ("SilkHarbor", "SilkHarborPlus", "groundwater"),
])
def test_topic_miss_does_not_repeat_a_recent_title_or_promote_a_neighbour(hub, name, peer, topic):
    own = _add(hub, 1, name, "Finished packing. 已装箱。")
    _add(hub, 2, peer, f"Latest {topic} update.")
    meeting = _add(hub, 3, f"{name} · review", "Studio A", calendar=True)
    _add(hub, 4, name, f"{topic} restricted", private=True)

    before = execute_recall(hub, query=f"{name} latest status", max_tokens=4000)
    assert _live(before) == {own, meeting}
    assert before["episodes"]
    assert _live(execute_recall(hub, query="PRM-501")) == {own}
    for budget in (600, 1000, 4000):
        missed = execute_recall(hub, query=f"{name} {topic}", max_tokens=budget)
        assert not missed["raw_evidence"]
        assert not missed["episodes"] and not _live(missed)
        assert "PRM-501" not in missed["rendered_markdown"]
        assert peer not in str(missed) and "restricted" not in str(missed)

    for record in (own, meeting):
        assert hub.delete_raw(record)["deleted"]
    after = execute_recall(hub, query=f"{name} {topic}", max_tokens=4000)
    assert not _live(after) and not after["raw_evidence"] and not after["episodes"]
    assert peer not in str(after) and "restricted" not in str(after)


def test_topic_matches_keep_full_body_narrative_state_and_calendar_support(hub):
    cargo = _add(hub, 1, "SilkHarbor", "Inventory check. " * 20 + "Freight arrived.")
    blocked = _add(hub, 2, "SilkHarbor", "Awaiting a permit.", blocked=True)
    room = _add(hub, 3, "Planning", "SilkHarbor freight in room 12.", calendar=True)
    review = _add(hub, 4, "SilkHarbor · review", "Studio A", calendar=True)
    _add(hub, 5, "SilkHarborPlus · review", "SilkHarbor freight.", calendar=True)
    pack = execute_recall(hub, query="SilkHarbor freight", max_tokens=4000)
    assert {r["id"] for r in pack["raw_evidence"]} == {cargo, room}
    assert _live(pack) == {cargo, room}
    assert [ep["title"] for ep in pack["episodes"]] == ["PRM-501: SilkHarbor"]
    assert "SilkHarborPlus" not in str(pack)
    assert _live(execute_recall(hub, query="SilkHarbor blocked")) == {blocked}
    for query in ("SilkHarbor 最近的会议", "SilkHarbor meetings"):
        assert _live(execute_recall(hub, query=query, max_tokens=4000)) == {room, review}
    assert {room, review} <= _live(execute_recall(hub, scope="recent", max_tokens=4000))


def test_same_episode_does_not_make_another_ticket_the_answer(hub):
    first = _add(hub, 1, "SilkHarbor", "Packaging only.")
    second = _add(hub, 2, "SilkHarbor", "Freight released.")
    episode = hub.get_raw(first, agent=True)["episode_id"]
    assert episode and episode == hub.get_raw(second, agent=True)["episode_id"]
    pack = execute_recall(hub, query="SilkHarbor freight", max_tokens=4000)
    assert {r["id"] for r in pack["raw_evidence"]} == {second}
    assert _live(pack) == {second}
    assert "PRM-501" not in str(pack["episodes"]) and "PRM-501" not in pack["rendered_markdown"]


@pytest.mark.parametrize("topic,translated,partial", [
    ("mobile screenshot", "手机截图", "手机"),
    ("转写 声纹", "audio voiceprint", "audio"),
])
def test_bilingual_topic_needs_more_than_one_translated_concept(hub, topic, translated, partial):
    match = _add(hub, 1, f"SilkHarbor · {translated}", "Studio A", calendar=True)
    _add(hub, 2, f"SilkHarbor · {partial}", "Studio B", calendar=True)
    pack = execute_recall(hub, query=f"SilkHarbor {topic}", max_tokens=4000)
    assert _live(pack) == {match}
    assert [ep["title"] for ep in pack["episodes"]] == [f"SilkHarbor · {translated}"]


@pytest.mark.parametrize("name,questions,miss,hit", [
    (
        "SilkHarbor",
        ("{} upcoming meetings", "{} meeting schedule", "When is the {} meeting?", "{} syncs"),
        "contract meeting", "freight meeting",
    ),
    (
        "木桥画室",
        ("{} 接下来的会议", "{} 近期例会", "{} 会议议程", "{} 什么时候开会？", "{} 下次 meeting"),
        "合同会议", "货运会议",
    ),
])
def test_general_agenda_and_specific_meeting_subject_are_distinct(hub, name, questions, miss, hit):
    first = _add(hub, 1, f"{name} · review", "Studio A", calendar=True)
    second = _add(hub, 2, f"{name} · 会议", "Freight meeting. 货运。", calendar=True)
    _add(hub, 3, f"{name}Plus · review", "Other project.", calendar=True)
    for question in questions:
        pack = execute_recall(hub, query=question.format(name), max_tokens=4000)
        assert _live(pack) == {first, second}
        assert f"{name}Plus" not in str(pack)
    unrelated = execute_recall(hub, query=f"{name} {miss}", max_tokens=4000)
    assert not unrelated["raw_evidence"] and not unrelated["episodes"] and not _live(unrelated)
    target = execute_recall(hub, query=f"{name} {hit}", max_tokens=4000)
    assert {r["id"] for r in target["raw_evidence"]} == _live(target) == {second}


def test_scheduled_items_respect_requested_evidence_channels(hub):
    _add(hub, 1, "SilkHarbor", "Freight meeting.")
    item = _add(hub, 3, "SilkHarbor · review", "Freight meeting.", calendar=True)
    pack = execute_recall(hub, query="SilkHarbor calendar freight meeting", max_tokens=4000)
    assert {r["id"] for r in pack["raw_evidence"]} == _live(pack) == {item}
    missed = execute_recall(hub, query="SilkHarbor upcoming meetings from emails", max_tokens=4000)
    assert not missed["raw_evidence"] and not missed["episodes"] and not _live(missed)
