"""Synthetic evidence only. No session host or actual delivery."""

import json

import pytest

from context_hub.models import now_ms
from context_hub.session_host import Anchor, Receipt, Target, Unavailable
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import Mutation, TodoBoard
from context_hub.todo_dispatch import Handoffs
from context_hub.todo_model import Attempt
from context_hub.todo_routing import indexed_anchor, material, options

SESSION = "fixture-session"
PROJECT = "fixture"
CONNECTOR = "chat-history/fixture"


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    yield store
    store.close()


def put(hub, seq, text, *, role="user", connector=CONNECTOR, native_id=SESSION, project=PROJECT,
        tier="shareable", **ctx):
    return hub.ingest_event({
        "id": f"ev_turn{seq}",
        "source": "ai_chat",
        "kind": "chat_turn",
        "device_id": "local",
        "actor": "self" if role == "user" else "writer",
        "project": project,
        "t_start": now_ms() - 60_000 + seq * 1000,
        "privacy": {"tier": tier},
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

    def prepare(self, anchor, *, fresh=False):
        return Target(anchor, fresh, "generation", "Fixture")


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


@pytest.fixture
def previews(hub):
    put(hub, 1, "POND-87 请你拟三个展板标题。")
    handle = put(hub, 2, "POND-87 只保留第二条，改为一般疑问句。", native_id="linked", session_id="linked")
    board = TodoBoard(hub)
    board.scan()
    (item,) = board.listing()["items"]
    handoffs = Handoffs(board, PreviewOnly())
    result = handoffs.preview(item["id"], item["version"], handle)
    return handoffs, handoffs.pending[result["token"]]


def test_incomplete_inventory_does_not_list_targets(previews):
    handoffs, p = previews
    with handoffs.todos.file.change() as board:
        board.more = True
    assert not handoffs.detail(p.task_id)["can_dispatch"]
    with pytest.raises(Unavailable):
        handoffs.targets(p.task_id)


def test_correction_in_project_changed_source_thread_invalidates_preview(previews):
    handoffs, p = previews
    board = handoffs.todos.file.read()
    task = board.tasks[p.task_id]
    put(handoffs.hub, 3, "Unrelated", project="other", session_id="unrelated", native_id="unrelated")
    assert handoffs._verify(board, task, p)
    put(handoffs.hub, 4, "POND-87 取消这项任务。", project="other")
    with pytest.raises(Unavailable):
        handoffs._verify(board, task, p)


def record_attempt(handoffs, p):
    # Model a previously recorded attempt without calling confirm, deliver or a host.
    with handoffs.todos.file.change() as board:
        task = board.tasks[p.task_id]
        task.attempts.append(Attempt(
            dispatch=p.dispatch, pid=42, version=p.version, created=now_ms(),
            target_id=p.handle, target_stamp=p.stamp, host="fixture",
            fresh=False, thread="linked", prompt_hash=p.prompt_hash,
            target_fingerprint=p.fingerprint, cursor=p.cursor, status="running",
            accepted=True, premises=task.pins(),
        ))
    return Receipt(p.dispatch, "linked", "returned", True, artifact="Do the reeds glow?")


@pytest.mark.parametrize("restricted_early", [True, False])
def test_restricted_target_sibling_blocks_artifact_and_approval(previews, restricted_early):
    handoffs, p = previews
    receipt = record_attempt(handoffs, p)
    if not restricted_early:
        handoffs._finish(p.task_id, receipt)
        assert handoffs.detail(p.task_id)["attempts"][0]["artifact"] == receipt.artifact
    put(handoffs.hub, 3, "Restricted", tier="local_only", native_id="linked", session_id="linked")
    if restricted_early:
        handoffs._finish(p.task_id, receipt)
    detail = handoffs.detail(p.task_id)
    (result,) = detail["attempts"]
    assert "artifact" not in result and result["unavailable"] and not result["thread"]
    if restricted_early:
        assert result["superseded"]
    else:
        with pytest.raises(HubStoreError, match="Result unavailable"):
            handoffs.todos.mutate(p.task_id, Mutation(op="done", version=detail["version"]))


def test_finished_uncertain_attempt_releases_runner_pid(previews):
    handoffs, p = previews
    record_attempt(handoffs, p)
    handoffs._finish(p.task_id, Receipt(p.dispatch, "linked", "unknown", True))
    (attempt,) = handoffs.todos.file.read().tasks[p.task_id].attempts
    assert attempt.status == "unknown" and attempt.pid == 0
