"""Project filters and proposals must check each visible piece of evidence."""

from contextlib import closing

import pytest

from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import TodoBoard
from context_hub.todo_model import Lead, Pin
from context_hub.todo_review import Review
from context_hub.todo_signals import Suggestion


@pytest.fixture
def board(tmp_path):
    with closing(HubStore(tmp_path)) as store:
        yield TodoBoard(store)


def turn(board, seq, text, project=None, *, inferred=False, reply=False):
    sid = f"fixture-{seq - int(reply)}"
    rid = board.hub.ingest_event({
        "id": f"ev_turn{seq}",
        "source": "ai_chat",
        "kind": "chat_turn",
        "actor": "writer" if reply else "self",
        "project": project,
        "device_id": "local",
        "t_start": now_ms() - 60_000 + seq * 1000,
        "privacy": {"tier": "shareable"},
        "context": {
            "session_id": sid, "origin": "user", "role": "assistant" if reply else "user",
            "provider": "fixture",
            "project_inferred": inferred,
        },
        "content": {"text": text},
        "provenance": {"connector": "chat-history/fixture", "source_id": f"{sid}:{seq}"},
    })["event"]["id"]
    row = board.stream.expand(rid)
    assert row["project"] == (project or "")
    return {k: row[k] for k in ("id", "ref", "stamp")}


def test_unattributed_main_quote_cannot_bridge_unrelated_projects(board):
    quote = "标题以最终文案为准"
    proposal = Suggestion(
        evidence=turn(board, 1, quote),
        quote=quote,
        event="amend",
        kind="change",
        supporting=[turn(board, 2, "标题写蓝色。", "paper-kites")],
        contradicting=[turn(board, 3, "标题写红色。", "water-lilies")],
    )
    with pytest.raises(HubStoreError, match="Cross-project proposal"):
        board.submit([proposal])
    assert not board.file.path.exists()
    single = proposal.model_copy(update={"contradicting": []})
    assert board.submit([single])["state"] == "awaiting_owner_review"


@pytest.mark.parametrize("project", ["paper-kites", " Paper-Kites "])
def test_review_filter_matches_only_explicit_project(board, project):
    turn(board, 1, "Explicit " + "a" * 2500, "paper-kites")
    turn(board, 2, "Inferred " + "b" * 2500, "paper-kites", inferred=True)
    turn(board, 3, "Different " + "c" * 2500, "water-lilies")
    board.scan()
    review = Review(board)
    assert review.page()["total"] == 3
    scoped = review.page(project=project)
    assert scoped["total"] == 1
    assert scoped["items"][0]["text"].startswith("Explicit")


def test_scoped_review_rejects_an_inferred_answer_and_blank_scope(board):
    root = turn(board, 1, "建议讨论边框。", "paper-kites")
    answer = turn(board, 2, "边框选蓝色。", "paper-kites", inferred=True, reply=True)
    lead = Lead(
        **root,
        reason="independent",
        at=board.stream.expand(root["id"])["t_start"],
        reply=Pin(**answer),
    )
    review = Review(board, (lead,))
    assert review.page()["total"] == 1
    assert review.page(project="paper-kites")["total"] == 0
    with pytest.raises(HubStoreError):
        review.page(project=" ")


def test_casing_change_on_refusal_cannot_create_another_agent_assignment(board):
    turn(board, 1, "POND-87 帮我安排布展。", "paper-kites")
    turn(board, 2, "pond-87 不用帮我安排。", "paper-kites")
    board.scan()
    (item,) = board.listing()["items"]
    assert item["status"] == "waiting" and not item["can_dispatch"]
    assert item["evidence_count"] == 2 and item["latest"].startswith("pond-87")
