"""Synthetic evidence only. No session host or actual delivery."""

import json

import pytest

from context_hub.models import now_ms
from context_hub.session_host import Anchor, Target, Unavailable
from context_hub.store import HubStore
from context_hub.todo_board import TodoBoard
from context_hub.todo_routing import indexed_anchor, material, options

SESSION = "fixture-session"
PROJECT = "fixture"
CONNECTOR = "chat-history/fixture"


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    yield store
    store.close()


def put(hub, seq, text, *, role="user", connector=CONNECTOR, native_id=SESSION, **ctx):
    return hub.ingest_event({
        "id": f"ev_turn{seq}",
        "source": "ai_chat",
        "kind": "chat_turn",
        "device_id": "local",
        "actor": "self" if role == "user" else "writer",
        "project": PROJECT,
        "t_start": now_ms() - 60_000 + seq * 1000,
        "privacy": {"tier": "shareable"},
        "context": {
            "session_id": SESSION,
            "provider": "fixture",
            "role": role,
            "origin": "user",
            "cwd": "/sample/fixture",
            "turn_index": seq,
            **ctx,
        },
        "content": {"title": "Fixture", "text": text},
        "provenance": {"connector": connector, "source_id": f"{native_id}:{seq}"},
    })["event"]["id"]


def target(conn, handle):
    anchor, _ = indexed_anchor(conn, PROJECT, handle, provider="fixture", connector=CONNECTOR)
    return Target(anchor, False, "generation", "Fixture")


@pytest.mark.parametrize("other", [
    {"provider": "different"},
    {"project_inferred": True},
    {"native_id": "different"},
])
def test_sibling_with_conflicting_routing_evidence_blocks_resume(hub, other):
    handle = put(hub, 1, "POND-87 请你拟三个展板标题。")
    put(hub, 2, "收到。", role="assistant")
    with hub.read_snapshot() as conn:
        assert target(conn, handle).thread == SESSION
    put(hub, 3, "继续。", **other)
    with hub.read_snapshot() as conn, pytest.raises(Unavailable, match="thread_restricted"):
        target(conn, handle)


def detail(hub):
    board = TodoBoard(hub)
    board.scan()
    (task,) = board.listing()["items"]
    return board.detail(task["id"])


def test_equal_session_ids_on_distinct_connectors_are_not_the_same_thread(hub):
    handle = put(hub, 1, "POND-87 请你拟三个展板标题。")
    put(hub, 2, "POND-87 只保留第二条，改为一般疑问句。",
        connector="chat-history/another", provider="another")
    view = detail(hub)
    with hub.read_snapshot() as conn:
        preview = material("fixture", target(conn, handle), view)
    evidence = json.loads(preview[preview.index("{"):])["evidence"]
    assert [q["source_session"] for q in evidence] == ["target", "other"]


class PreviewOnly:
    provider = "fixture"
    connector = CONNECTOR

    def new_anchor(self, project):
        return Anchor(self.provider, self.connector, "", "/sample/new", "local", project, "isolated")


def test_earlier_report_in_thread_does_not_shadow_original_user_handle(hub):
    put(hub, 1, "POND-87 已完成文案。", role="assistant")
    handle = put(hub, 2, "POND-87 请你拟三个展板标题。")
    view = detail(hub)
    assert view["anchor_id"] == handle
    assert len(view["evidence"]) == 2
    with hub.read_snapshot() as conn:
        result = options(conn, PreviewOnly(), view)["items"]
    assert [(x["handle"], x["mode"]) for x in result if x["mode"] != "new"] == [
        (handle, "original")
    ]
