"""Reading a captured chat and volunteering a task have different evidence requirements."""

from contextlib import closing

import pytest
from test_todo_board import pin, put, sync

from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import TodoBoard
from context_hub.todo_signals import Suggestion


@pytest.mark.parametrize(("attributes", "speaker"), [
    ({"actor": "unknown"}, "unknown"),
    ({"info": {"origin": "unknown"}}, "unknown"),  # legacy parser wrote actor=self
    ({"actor": "subagent"}, "automation"),
    ({"info": {"parent_session_id": "source"}}, "automation"),
    ({"info": {"is_subagent": True}}, "automation"),
    ({"role": "developer"}, "agent"),
    ({"role": "system"}, "agent"),
    ({"role": "tool"}, "agent"),
    ({"role": "assistant", "info": {"has_tool_results": True}}, "agent"),
    ({"info": {"origin": "automation"}}, "automation"),
])
def test_unverified_turn_is_readable_but_cannot_volunteer_work(tmp_path, attributes, speaker):
    with closing(HubStore(tmp_path)) as hub:
        board = TodoBoard(hub)
        quote = "CROWN-62 请你周五交付海报标题。"
        rid = put(board, 1, quote, **attributes)
        item = board.stream.expand(rid)
        assert item["role"] == speaker and item["text"] == quote
        assert not sync(board)
        proposal = Suggestion(
            evidence=pin(board, rid), quote=quote, kind="project", event="request", owner="agent",
        )
        with pytest.raises(HubStoreError, match="authored quote"):
            board.submit([proposal])
        assert not board.listing(history=True)["items"]
        # Keep the independent owner instruction, including across a fresh scan.
        put(board, 2, "PINE-22 请你周五交付海报标题。", session="other")
        (task,) = sync(board, restart=True)
        assert "PINE-22" in task["title"] and task["owner"] == "agent"
        hub.delete_raw(rid)
        with pytest.raises(HubStoreError):
            board.stream.expand(rid)
        assert [t["id"] for t in sync(board)] == [task["id"]]


def test_uncertain_speaker_refresh_keeps_original_handles_and_ordinary_pins(tmp_path, monkeypatch):
    from context_hub import context_stream

    with closing(HubStore(tmp_path)) as hub:
        board = TodoBoard(hub)
        uncertain = put(board, 1, "PINE-66 请你今天交付新标题。", info={"origin": "unknown"})
        own = put(board, 2, "PINE-22 请你周五交付新标题。", session="different")
        before, ordinary = pin(board, uncertain), pin(board, own)
        snapshot_key = context_stream.Scope(source="ai_chat").signature()
        sync(board)
        monkeypatch.setattr(context_stream, "AUTHORSHIP_VIEW", "next-attribution")
        after = pin(board, uncertain)
        assert before["id"] == after["id"] and before["ref"] == after["ref"]
        assert before["stamp"] != after["stamp"] and pin(board, own) == ordinary
        assert context_stream.Scope(source="ai_chat").signature() == snapshot_key
        assert board.scan()["reset"]
        task, = sync(board)
        assert "PINE-22" in task["title"]
        assert hub.get_raw(uncertain)["actor"] == "self"  # The legacy original is never rewritten.
