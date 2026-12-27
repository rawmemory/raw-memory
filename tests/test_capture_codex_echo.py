"""An earlier Codex wire copy can legitimately own the incremental receipt."""

from __future__ import annotations

import json
import sys
import time
from contextlib import closing

import pytest

from context_collectors import capture_audit
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore

if sys.version_info >= (3, 14):
    from compression import zstd
else:
    from backports import zstd


def _line(file, outer, now, **payload):
    with file.open("a") as f:
        print(json.dumps({"type": outer, "timestamp": now, "payload": payload}), file=f)


@pytest.fixture
def history(tmp_path, monkeypatch):
    now = int(time.time() * 1000) - 3_600_000
    logs = tmp_path / "source"
    logs.mkdir()
    file = logs / "rollout-sample.jsonl"
    _line(file, "session_meta", now, id="private-session", source="cli")
    collector = AIChatCollector(paths=AIChatPaths(codex_sessions=logs, enabled_providers=("codex",)))
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kw: collector)
    with closing(HubStore(tmp_path / "hub")) as store:
        def sync():
            return collector.sync(DirectHubSink(store), HubCheckpointStore(store))
        yield now, file, store, sync


def _native(file, now, body, role="user"):
    _line(file, "event_msg", now, type="item_completed", thread_id="private-session",
          item={"type": "UserMessage" if role == "user" else "AgentMessage", "id": "native-id",
                "content": [{"type": "text", "text": body}]})


@pytest.mark.parametrize("suffix", [".zst", ".zstd"])
@pytest.mark.parametrize("parallel", [False, True])
def test_compressed_rollout_needs_no_shell_decoder_and_rejects_partial_frames(history, monkeypatch, suffix, parallel):
    now, file, store, sync = history
    compressed = file.with_name(file.name + suffix)
    first = zstd.compress(file.read_bytes())
    file.write_bytes(b"")
    _line(file, "event_msg", now, type="user_message", message="Local frame")
    second = zstd.compress(file.read_bytes())
    file.unlink()
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(capture_audit, "_parallel", lambda jobs: parallel)
    compressed.write_bytes(first + second[:-1])
    assert sync().skipped_errors == 1
    assert not store.list_raw() and not HubCheckpointStore(store).get_all("ai_chat")
    compressed.write_bytes(first + second)
    assert sync().created == 1
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["status"] == "compared" and result["sources"]["fully_matched"] == 1
    assert result["counts"]["eligible"] == result["counts"]["matched"] == 1
    assert sync().events_emitted == 0


def test_reverse_inventory_separates_repacked_pending_and_missing_sessions(history):
    now, file, store, sync = history
    file.unlink()
    paths = []
    for i in range(4):
        sid = f"00000000-0000-0000-0000-{i:012d}"
        path = file.with_name(f"rollout-{sid}.jsonl")
        _line(path, "session_meta", now, id=sid)
        _line(path, "event_msg", now, type="user_message", message=f"Synthetic turn {i}")
        paths.append(path)
    assert sync().created == 4
    original = paths[1]
    original.with_suffix(".jsonl.zst").write_bytes(zstd.compress(original.read_bytes()))
    original.unlink()
    assert sync().created == 0
    paths[2].unlink()
    _line(paths[3], "event_msg", now + 1, type="agent_message", message="In progress")
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["status"] == "partial" and result["counts"]["matched"] == 2
    stats = result["sources"]
    assert stats["compressed_replacement_candidates"] == 1
    assert stats["pending_or_changed"] == stats["previously_tracked_unseen"] == 1
    assert stats["indexed_only_turns"] == 2
    assert stats["indexed_only_pending_session"] == stats["indexed_only_unseen_session"] == 1
    assert "00000000-" not in json.dumps(result)


def test_same_assistant_text_with_reused_identity_is_a_conflict_not_two_matches(history):
    now, file, store, sync = history
    for stamp in (now, now + 55_000):
        _line(file, "event_msg", stamp, type="agent_message", id="repeated", message="Same assistant sentence")
    sync()
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["status"] == "partial" and result["counts"]["eligible"] == 0
    stats = result["sources"]
    assert stats["identity_conflicts"] == stats["conflict_same_assistant_text"] == stats["conflict_one_receipt"] == 1
    assert stats["conflicting_time"] == stats["conflicting_order"] == 1
    assert stats["conflicting_body"] == stats["conflicting_role"] == 0
    assert "Same assistant" not in json.dumps(result)


@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("wire", ["legacy", "response_item"])
@pytest.mark.parametrize("parallel", [False, True])
def test_split_echo_is_already_delivered(history, monkeypatch, role, wire, parallel):
    now, file, store, sync = history
    body = "Synthetic wire example"
    if wire == "legacy":
        _line(file, "event_msg", now, type="user_message" if role == "user" else "agent_message", message=body)
    else:
        _line(file, "response_item", now, type="message", role=role,
              content=[{"type": "input_text" if role == "user" else "output_text", "text": body}])
    assert sync().created == 1
    _native(file, now + 4, body, role)
    assert sync().events_emitted == 0
    before = store.list_raw()
    positions = store.list_collector_checkpoints()
    monkeypatch.setattr(capture_audit, "_parallel", lambda jobs: parallel)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["counts"] == dict(eligible=1, matched=1, deleted=0, time_only=0, unmatched=0)
    assert result["sources"]["fully_matched"] == result["sources"]["order_matched"] == 1
    assert all(s not in json.dumps(result) for s in (body, "private-session", "native-id"))
    assert store.list_raw() == before and store.list_collector_checkpoints() == positions


@pytest.mark.parametrize("mismatch", ["id", "order", "text", "role", "time", "different_session"])
def test_no_fuzzy_match_from_a_similar_indexed_turn(history, mismatch):
    now, file, store, sync = history
    body = "Similar example"
    _line(file, "event_msg", now, type="user_message", message=body)
    assert sync().created == 1
    _native(file, now + 4, body)
    assert sync().events_emitted == 0
    path = {"id": "source_id='other'", "order": "event_json=json_set(event_json,'$.context.source_order',1)",
            "text": "body_text='Other text'", "role": "event_json=json_set(event_json,'$.context.role','assistant')",
            "time": "t_start=t_start-1", "different_session": "source_id='other-session:' || substr(source_id,17)"}
    with store._tx(True) as db:
        db.execute(f"UPDATE raw_events SET {path[mismatch]}")
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["counts"]["unmatched"] == result["sources"]["owner_unmatched"] == 1


def test_withdrawn_fallback_is_never_counted_as_delivered_or_missing(history):
    now, file, store, sync = history
    _line(file, "event_msg", now, type="user_message", message="Withdrawn")
    assert sync().created == 1
    store.delete_raw(store.list_raw()[0]["id"])
    _native(file, now + 1, "Withdrawn")
    assert sync().events_emitted == 0
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["counts"] == dict(eligible=1, matched=0, deleted=1, time_only=0, unmatched=0)
    assert not store.list_raw()


def test_same_id_at_same_time_uses_the_archived_source_line(history):
    now, file, store, sync = history
    _line(file, "event_msg", now, type="user_message", message="Same timestamp")
    assert sync().created == 1
    _line(file, "event_msg", now, type="item_completed", thread_id="private-session",
          item={"type": "UserMessage", "content": [{"type": "text", "text": "Same timestamp"}]})
    assert sync().events_emitted == 0
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["status"] == "compared"
    assert result["sources"]["fully_matched"] == result["sources"]["order_matched"] == 1


def test_explicit_unrelated_id_is_not_a_fallback(history):
    now, file, store, sync = history
    _line(file, "event_msg", now, type="user_message", message="Same text", id="original-user-id")
    assert sync().created == 1
    _native(file, now + 1, "Same text")
    assert sync().events_emitted == 0
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["counts"]["unmatched"] == 1


@pytest.mark.parametrize("copies", [
    [], "raw-id", [["raw-id", 9999, 2]], [["1" * 64, 10001, 2]], [["1" * 64, 1, 2]],
    [["1" * 64, 9999, True]], [["1" * 64, 9999, 3]], [["1" * 64, 9999, 1]] * 3,
])
def test_worker_rejects_unbounded_or_unverifiable_echoes(copies):
    from context_collectors.capture_rollouts import _validate

    row = ["a" * 64, 10000, False, True, "b" * 64, "user", 3, copies]
    with pytest.raises(ValueError):
        _validate(json.dumps([0, [row], 0, 0, 0, 0]).encode(), 1, 10001)


def test_two_wire_lines_can_have_the_same_single_withdrawal(history):
    now, file, store, sync = history
    for _ in range(2):
        _line(file, "event_msg", now, type="user_message", message="One withdrawn item")
    assert sync().created == 1
    store.delete_raw(store.list_raw()[0]["id"])
    _native(file, now + 1, "One withdrawn item")
    assert sync().events_emitted == 0
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["counts"] == dict(eligible=1, matched=0, deleted=1, time_only=0, unmatched=0)


@pytest.mark.parametrize("failure", ["incomplete_read", "read_errors"])
def test_source_changed_while_waiting_for_failed_reader(history, monkeypatch, failure):
    now, file, store, sync = history
    _line(file, "event_msg", now, type="user_message", message="Initial sample")
    assert sync().created == 1

    def failed(*args):
        _line(file, "event_msg", now + 1, type="user_message", message="Late sample")
        yield failure

    monkeypatch.setattr(capture_audit, "_receipts", failed)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat")
    assert result["sources"].get("changed_during_read") == 1
    assert not result["sources"].get(failure) and not result["counts"]["eligible"]
