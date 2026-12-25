"""A local conversation must never inherit the ordering of unrelated event IDs."""

from contextlib import closing

import pytest

from context_hub.context_exchange import exchange, exchanges
from context_hub.context_stream import RawContext
from context_hub.models import now_ms
from context_hub.store import HubStore


@pytest.fixture
def chat(tmp_path):
    now = now_ms() - 60_000
    with closing(HubStore(tmp_path / "sample")) as store:
        stream = RawContext(store)

        def turn(key, at, role, *, device="one", connector="fixture", index=None):
            raw_id = store.ingest_event({
                "id": "ev_" + key, "source": "ai_chat", "kind": "chat_turn",
                "actor": "self" if role == "user" else "helper", "project": "garden",
                "t_start": now + at, "device_id": device, "privacy": {"tier": "shareable"},
                "context": {"role": role, "session_id": "default", "turn_index": index},
                "content": {"text": key}, "provenance": {"source_id": key, "connector": connector},
            })["event"]["id"]
            return raw_id, stream.expand(raw_id)["stamp"]

        yield stream, turn


@pytest.mark.parametrize("field", ["connector", "device"])
def test_same_session_label_is_independent_across_sources(chat, field):
    stream, turn = chat
    a = turn("start", 1, "user")
    b = turn("other", 2, "user", **{field: "two"})
    first = turn("first", 3, "assistant")
    second = turn("second", 4, "assistant", **{field: "two"})
    pairs = exchanges(stream, dict([a, b]))
    assert [(q["id"], r and r["id"]) for q, r in pairs] == [(a[0], first[0]), (b[0], second[0])]
    assert [item["id"] for item in exchange(stream, *a)["items"]] == [a[0], first[0]]


@pytest.mark.parametrize("index", [None, 5])
@pytest.mark.parametrize("order", [("alpha", "beta"), ("beta", "alpha")])
def test_reply_tied_with_next_request_cannot_be_assigned_by_id(chat, order, index):
    stream, turn = chat
    previous = turn("start", 1, "user")
    turn(order[0], 2, "assistant", index=index)
    following = turn(order[1], 2, "user", index=index)
    turn("later", 3, "assistant")
    for pin in (previous, following):
        view = exchange(stream, *pin)
        assert not view["paired"] and view["reply_status"] == "unordered"
        assert [row["id"] for row in view["items"]] == [pin[0]]


def test_tied_requests_cannot_steal_an_answer_and_ordered_turns_recover(chat):
    stream, turn = chat
    a = turn("alpha", 1, "user")
    b = turn("beta", 1, "user")
    turn("unknown", 2, "assistant")
    c = turn("next", 3, "user", index=3)
    d = turn("known", 3, "assistant", index=4)
    for pin in (a, b):
        assert exchange(stream, *pin)["reply_status"] == "unordered"
    assert [row["id"] for row in exchange(stream, *c)["items"]] == [c[0], d[0]]


@pytest.mark.parametrize("order", [("alpha", "beta"), ("beta", "alpha")])
def test_ambiguous_reply_and_barrier_cannot_validate_an_earlier_draft(chat, order):
    stream, turn = chat
    start = turn("start", 1, "user")
    turn("draft", 2, "assistant")
    turn(order[0], 3, "system")
    turn(order[1], 3, "assistant")
    view = exchange(stream, *start)
    assert view["reply_status"] == "unordered" and not view["paired"]
    assert [row["id"] for row in view["items"]] == [start[0]]


def test_later_tied_questions_cannot_erase_an_earlier_answer(chat):
    stream, turn = chat
    start = turn("start", 1, "user")
    reply = turn("done", 2, "assistant")
    turn("alpha", 3, "user")
    turn("beta", 3, "user")
    assert [row["id"] for row in exchange(stream, *start)["items"]] == [start[0], reply[0]]


@pytest.mark.parametrize("role", ["assistant", "user"])
@pytest.mark.parametrize("order", [("alpha", "beta"), ("beta", "alpha")])
def test_backfill_revisits_the_whole_ambiguous_boundary(chat, role, order):
    stream, turn = chat
    previous = turn("start", 1, "user")
    draft = turn("draft", 2, "assistant")
    question = turn(order[0], 3, "user")
    answer = turn("later", 4, "assistant")
    assert [i["id"] for i in exchange(stream, *question)["items"]] == [question[0], answer[0]]
    backfill = turn(order[1], 3, role)
    delta = exchanges(stream, dict([backfill]), revisit_neighbors=True)
    seen = {q["id"]: (q.get("reply_status"), a and a["id"]) for q, a in delta}
    assert seen[question[0]] == ("unordered", None)
    if role == "user":
        assert seen[backfill[0]] == ("unordered", None)
        assert seen[previous[0]] == (None, draft[0])
    else:
        assert seen[previous[0]] == ("unordered", None)
