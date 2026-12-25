"""A storage id cannot establish the order of simultaneous conversation turns."""

from contextlib import closing

import pytest

from context_hub.context_exchange import around, exchange
from context_hub.context_stream import RawContext
from context_hub.store import HubStore


@pytest.fixture
def conversation(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        yield RawContext(hub)


def turn(stream, key, at, order=None, *, private=False, role="user", text=None):
    ctx = {"role": role, "session_id": "fixture", "origin": "user", "cwd": "/sample"}
    if order is not None:
        ctx["turn_index"] = order
    stream.store.ingest_event({
        "id": f"ev_{key}", "source": "ai_chat", "kind": "chat_turn",
        "actor": "self" if role == "user" else "writer",
        "device_id": "fixture", "t_start": at, "project": "sample",
        "privacy": {"tier": "local_only" if private else "shareable"},
        "context": ctx, "content": {"text": text or f"Fixture {key}"},
        "provenance": {"connector": "sample", "source_id": key},
    })


def nearby(stream, key, radius=3):
    anchor = stream.expand(f"ev_{key}")
    return around(stream, anchor["id"], anchor["stamp"], radius=radius)


@pytest.mark.parametrize("order", ["1", 1.5, -1.5, True, False])
def test_non_integer_turn_index_cannot_block_distinct_timestamps(conversation, order):
    turn(conversation, "before", 100)
    turn(conversation, "anchor", 200, order)
    turn(conversation, "after", 300)
    result = nearby(conversation, "anchor")
    assert [r["id"] for r in result["items"]] == ["ev_before", "ev_anchor", "ev_after"]
    assert result["before"] == result["after"] == "end"


@pytest.mark.parametrize("sibling_order", [None, True, "1", 2])
def test_unordered_anchor_group_never_bridges_either_side(conversation, sibling_order):
    turn(conversation, "before", 100)
    turn(conversation, "anchor", 200, 2)
    turn(conversation, "side", 200, sibling_order, private=True)
    turn(conversation, "after", 300)
    result = nearby(conversation, "anchor")
    assert [r["id"] for r in result["items"]] == ["ev_anchor"]
    assert {result["before"], result["after"]} <= {"boundary", "unordered"}


@pytest.mark.parametrize("at", [100, 300])
def test_first_row_of_an_unordered_neighbor_group_is_never_emitted(conversation, at):
    turn(conversation, "anchor", 200)
    turn(conversation, "a", at, 1)
    turn(conversation, "b", at, 2)
    turn(conversation, "c", at, None)
    result = nearby(conversation, "anchor", radius=1)
    assert [r["id"] for r in result["items"]] == ["ev_anchor"]
    assert result["before" if at < 200 else "after"] == "unordered"


@pytest.mark.parametrize("ordinal,paired", [(True, False), (1, True)])
def test_json_boolean_does_not_order_simultaneous_messages(conversation, ordinal, paired):
    turn(conversation, "request", 100, 0)
    turn(conversation, "reply", 100, ordinal, role="assistant")
    pin = conversation.expand("ev_request")
    assert exchange(conversation, pin["id"], pin["stamp"])["paired"] is paired


def test_large_ordered_group_pages_from_either_end_and_an_interior_anchor(conversation):
    turn(conversation, "earlier", 100)
    for i in range(96):
        turn(conversation, f"step{i}", 200, i)
    turn(conversation, "later", 300)
    for key, side, expected in (("step95", "after", "ev_later"), ("step0", "before", "ev_earlier")):
        page = nearby(conversation, key, radius=1)
        assert page[side] == "end"
        assert expected in {item["id"] for item in page["items"]}

    turn(conversation, "step96", 200, 96)
    page = nearby(conversation, "step50", radius=1)
    assert page["before"] == page["after"] == "more"
    assert [row["id"] for row in page["items"]] == ["ev_step49", "ev_step50", "ev_step51"]
    next_pin = page["items"][-1]
    next_page = around(conversation, next_pin["id"], next_pin["stamp"], radius=1)
    assert [row["id"] for row in next_page["items"]] == ["ev_step50", "ev_step51", "ev_step52"]

    conversation.store.update_raw_privacy("ev_step51", "local_only")
    page = nearby(conversation, "step50", radius=1)
    assert page["after"] == "boundary"
    assert [row["id"] for row in page["items"]] == ["ev_step49", "ev_step50"]


def test_neighbor_beyond_lookahead_requires_proof_of_the_entire_group(conversation):
    turn(conversation, "anchor", 100)
    for i in range(100):
        turn(conversation, f"step{i}", 200, i)
    page = nearby(conversation, "anchor", radius=1)
    assert page["after"] == "more"
    assert [row["id"] for row in page["items"]] == ["ev_anchor", "ev_step0"]
    # Even an inaccessible duplicate past the lookahead makes this whole group ambiguous.
    turn(conversation, "hidden", 200, 99, private=True)
    for key in ("anchor", "step50"):
        page = nearby(conversation, key, radius=1)
        assert page["after"] in {"budget", "boundary", "unordered"}
        assert [row["id"] for row in page["items"]] == [f"ev_{key}"]


def test_multiple_dense_groups_can_be_paged_until_a_private_neighbor(conversation):
    keys = []
    for at, count in enumerate((1, 100, 96, 5), start=1):
        for index in range(count):
            key = f"turn{len(keys)}"
            keys.append(f"ev_{key}")
            turn(conversation, key, at, index)
    turn(conversation, "private", 4, 5, private=True)
    turn(conversation, "unrelated", 5, 0)
    for forward in (True, False):
        expected = keys if forward else keys[::-1]
        pin = conversation.expand(expected[0])
        seen = [pin["id"]]
        for _ in range(len(keys)):
            page = around(conversation, pin["id"], pin["stamp"], radius=12)
            rows = page["items"] if forward else page["items"][::-1]
            tail = rows[[row["id"] for row in rows].index(pin["id"]) + 1:]
            seen.extend(row["id"] for row in tail)
            status = page["after" if forward else "before"]
            if status != "more":
                assert status == ("boundary" if forward else "end")
                break
            pin = tail[-1]
        assert seen == expected


@pytest.mark.parametrize("stop", ["boundary", "missing_body"])
def test_lookahead_only_advertises_readable_turns(conversation, tmp_path, stop):
    turn(conversation, "anchor", 1)
    turn(conversation, "visible", 2)
    text = "<heartbeat>sample" if stop == "boundary" else "sample " * 1200
    turn(conversation, "unavailable", 3, text=text)
    turn(conversation, "later", 4)
    if stop == "missing_body":
        next((tmp_path / "blobs").rglob("*.txt")).unlink()
    page = nearby(conversation, "anchor", radius=1)
    assert [row["id"] for row in page["items"]] == ["ev_anchor", "ev_visible"]
    assert page["after"] == nearby(conversation, "visible", radius=1)["after"] == stop
