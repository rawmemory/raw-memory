"""Agenda invitations and owner-edited dates must not create false commitments."""

from contextlib import closing

import pytest

from context_hub.context_brief import build_brief
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import Mutation, TodoBoard

HOUR = 3_600_000


@pytest.fixture
def board(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        yield TodoBoard(hub)


def invite(board, status, **context):
    at = now_ms() + HOUR
    board.hub.ingest_event({
        "id": "ev_invite",
        "source": "calendar.local",
        "kind": "calendar_event",
        "actor": "owner",
        "device_id": "local",
        "t_start": at,
        "t_end": at + HOUR,
        "valid_until": at + 2 * HOUR,
        "privacy": {"tier": "shareable"},
        "context": {"status": status, **context},
        "content": {"title": "Fixture", "text": "Fixture"},
        "provenance": {"connector": "fixture", "source_id": "invitation"},
    })
    board.scan()
    return at


@pytest.mark.parametrize("status", [" Pending ", "NeedsAction", "unconfirmed", " Tentative "])
def test_tentative_invitation_is_not_a_confirmed_commitment(board, status):
    at = invite(board, status)
    (item,) = board.listing()["items"]
    assert (item["status"], item["owner"], item["due_ms"], item["proposed_ms"]) == (
        "verify", "unknown", None, at,
    )
    (entry,) = build_brief(board.hub)["items"]
    assert entry["type"] == "tentative"


def test_cancelled_invitation_stays_out_of_current_tasks_and_brief(board):
    invite(board, " Cancelled ")
    assert not build_brief(board.hub)["items"]
    assert not board.listing()["items"]
    (past,) = board.listing(history=True)["items"]
    assert past["status"] == "cancelled" and past["due_ms"] is None


@pytest.mark.parametrize("fields", [
    {"state": " Declined "}, {"self_rsvp_status": "decline", "rsvp_status": "accepted"},
    {"rsvp_status": "removed"}, {"canceled": True}, {"deleted": True},
])
def test_calendar_refusal_wins_over_confirmed_label(board, fields):
    invite(board, "confirmed", **fields)
    assert not build_brief(board.hub)["items"]
    assert not board.listing()["items"]
    (past,) = board.listing(history=True)["items"]
    assert past["status"] == "cancelled" and past["due_ms"] is None


@pytest.mark.parametrize("key", ["self_rsvp_status", "rsvp_status", "state"])
def test_unanswered_invite_is_tentative_in_both_surfaces(board, key):
    at = invite(board, "confirmed", **{key: "needs_action"})
    (item,) = board.listing()["items"]
    assert item["status"] == "verify" and item["due_ms"] is None and item["proposed_ms"] == at
    (entry,) = build_brief(board.hub)["items"]
    assert entry["type"] == "tentative"


def waiting(board):
    invite(board, "confirmed")
    (item,) = board.listing()["items"]
    board.mutate(item["id"], Mutation(op="wait", version=item["version"], edits={"trigger": "等样稿"}))
    (item,) = board.listing()["items"]
    assert item["status"] == "waiting" and item["trigger"] == "等样稿" and item["due_ms"] is None
    return item


@pytest.mark.parametrize("op", ["edit", "confirm"])
def test_replacing_wait_with_date_restores_deadline(board, op):
    item = waiting(board)
    board.mutate(item["id"], Mutation(op=op, version=item["version"], edits={"due": "周五"}))
    updated = board.detail(item["id"])
    assert (updated["status"], updated["trigger"], updated["due"]) == ("self", "", "周五")


@pytest.mark.parametrize("edits", [{"trigger": " "}, {"due": "周五"}])
def test_wait_must_validate_the_edited_condition(board, edits):
    item = waiting(board)
    with pytest.raises(HubStoreError, match="Waiting condition required"):
        board.mutate(item["id"], Mutation(op="wait", version=item["version"], edits=edits))
    assert board.detail(item["id"])["version"] == item["version"]


@pytest.mark.parametrize("op,edits", [
    ("edit", {"due": "周六"}),
    ("edit", {"due": ""}),
    ("wait", {"trigger": "等回复"}),
    ("cancel", {}),
])
def test_superseded_proposed_time_cannot_reappear_in_card(board, op, edits):
    at = invite(board, "tentative")
    (item,) = board.listing()["items"]
    assert item["proposed_ms"] == at
    board.mutate(item["id"], Mutation(op=op, version=item["version"], edits=edits))
    assert board.detail(item["id"])["proposed_ms"] is None
