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


def turn(stream, key, at, order=None, *, private=False, role="user"):
    ctx = {"role": role, "session_id": "fixture", "origin": "user", "cwd": "/sample"}
    if order is not None:
        ctx["turn_index"] = order
    stream.store.ingest_event({
        "id": f"ev_{key}", "source": "ai_chat", "kind": "chat_turn",
        "actor": "self" if role == "user" else "writer",
        "device_id": "fixture", "t_start": at, "project": "sample",
        "privacy": {"tier": "local_only" if private else "shareable"},
        "context": ctx, "content": {"text": f"Fixture {key}"},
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
