"""Identity conflicts and cross-file occurrences in owner-only chat comparisons."""

from __future__ import annotations

import json
import os
import time
from contextlib import closing

import pytest

from context_collectors import capture_audit
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore


def _write(path, *items):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item) + "\n" for item in items))


def _pin(store, provider, path):
    st = path.stat()
    store.set_collector_checkpoint(
        "ai_chat", f"{provider}:{path}", inode=st.st_ino, mtime_ns=st.st_mtime_ns,
        file_size=st.st_size, byte_offset=st.st_size,
    )


@pytest.fixture
def archive(tmp_path, monkeypatch):
    now = int(time.time() * 1000) - 3_600_000
    paths = AIChatPaths(antigravity_brain=tmp_path / "primary", antigravity_extra_brains=(tmp_path / "secondary",),
                        claude_projects=tmp_path / "claude", enabled_providers=("claude", "antigravity"))
    collector = AIChatCollector(paths=paths)
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kw: collector)
    with closing(HubStore(tmp_path / "hub")) as store:
        def sync():
            return collector.sync(DirectHubSink(store), HubCheckpointStore(store))
        yield store, sync, now


def _user(stamp, text):
    return {"type": "user", "sessionId": "unit", "uuid": "original", "timestamp": stamp,
            "message": {"role": "user", "content": text}}


def test_masked_turn_matches_only_its_original_edition(archive, tmp_path):
    store, sync, at = archive
    path = tmp_path / "claude" / "session.jsonl"
    keys = ["sk-proj-" + c * 36 for c in "KT"]
    _write(path, _user(at, "synthetic draft " + keys[0]))
    assert sync().created == 1
    row = store.list_raw()[0]
    assert keys[0] not in row["content"]["text"]
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")
    assert result["status"] == "compared"
    assert result["sources"]["fully_matched"] == 1

    # Simulate an advanced file checkpoint with a stale stored edition.
    _write(path, _user(at, "synthetic draft " + keys[1]))
    _pin(store, "claude", path)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")
    assert result["status"] == "partial" and result["sources"]["fidelity_gaps"] == 1
    assert not any(key in json.dumps(result) for key in keys)
    store.delete_raw(row["id"])
    assert capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")["counts"]["deleted"] == 1


def test_a_deleted_timestamp_is_not_evidence_for_another_turn(archive, tmp_path):
    store, sync, at = archive
    path = tmp_path / "claude" / "session.jsonl"
    first = _user(at, "Withdrawn example")
    _write(path, first)
    assert sync().created == 1
    store.delete_raw(store.list_raw()[0]["id"])
    _write(path, first, {**_user(at, "Missing example"), "uuid": "new"})
    _pin(store, "claude", path)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")
    assert result["counts"] == dict(eligible=2, matched=0, deleted=1, unmatched=1, time_only=0)
    assert result["sources"]["owner_unmatched"] == 1


@pytest.mark.parametrize("reverse", [True, False])
def test_conflicting_source_revisions_are_not_scored_by_file_order(archive, tmp_path, reverse):
    store, sync, at = archive
    first = tmp_path / "claude" / "a.jsonl"
    second = first.with_name("b.jsonl")
    _write(first, _user(at, "Original version"))
    assert sync().created == 1
    _write(second, _user(at, "Incompatible version"))
    os.utime(second, times=(time.time(), first.stat().st_mtime + (5 if reverse else -5)))
    _pin(store, "claude", second)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")
    assert result["status"] == "partial" and result["sources"]["identity_conflicts"] == 1
    assert result["counts"]["eligible"] == result["sources"]["fully_matched"] == 0


@pytest.mark.parametrize("reverse", [True, False])
def test_cross_file_reuse_reserves_the_actual_primary_occurrence(archive, tmp_path, reverse):
    store, sync, at = archive
    name = "unit/.system_generated/logs/transcript.jsonl"
    first, second = tmp_path / "primary" / name, tmp_path / "secondary" / name
    _write(first, {"step_index": 2, "type": "USER_INPUT", "content": "Original question", "created_at": at})
    assert sync().created == 1
    _write(second, {"step_index": 2, "type": "USER_INPUT", "content": "New question", "created_at": at + 10})
    os.utime(second, times=(time.time(), first.stat().st_mtime + (5 if reverse else -5)))
    _pin(store, "antigravity", second)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="antigravity")
    assert result["counts"] == dict(eligible=2, matched=1, deleted=0, unmatched=1, time_only=0)
    assert result["sources"]["owner_unmatched"] == result["sources"]["reused_steps"] == 1
    assert result["sources"]["fully_matched"] == 1


def test_distinct_source_orders_for_same_turn_are_ambiguous(archive, tmp_path):
    store, sync, at = archive
    first = tmp_path / "claude" / "a.jsonl"
    second = first.with_name("b.jsonl")
    _write(first, _user(at, "Same content"))
    assert sync().created == 1
    _write(second, {}, _user(at, "Same content"))
    _pin(store, "claude", second)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")
    assert result["status"] == "partial" and result["sources"]["identity_conflicts"] == 1
    assert result["counts"]["eligible"] == 0 and result["sources"]["order_compared"] == 0


@pytest.mark.parametrize("reverse", [True, False])
def test_primary_conflict_does_not_hide_unindexed_reused_step(archive, tmp_path, reverse):
    store, sync, at = archive
    name = "unit/.system_generated/logs/transcript.jsonl"
    first, second = tmp_path / "primary" / name, tmp_path / "secondary" / name
    item = {"step_index": 2, "type": "USER_INPUT", "content": "Initial", "created_at": at}
    _write(first, item)
    assert sync().created == 1
    _write(second, {**item, "content": "Conflict"}, {**item, "content": "Independent", "created_at": at + 10})
    os.utime(second, times=(time.time(), first.stat().st_mtime + (5 if reverse else -5)))
    _pin(store, "antigravity", second)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="antigravity")
    assert result["sources"]["identity_conflicts"] == 1
    assert result["counts"] == dict(eligible=1, matched=0, deleted=0, unmatched=1, time_only=0)
    assert result["sources"]["owner_unmatched"] == result["sources"]["reused_steps"] == 1


@pytest.mark.parametrize("reverse", [True, False])
def test_conflicted_turn_cannot_leave_order_dependent_duplicates(archive, tmp_path, reverse):
    store, _, at = archive
    for i, text in enumerate(["Same", "Same", "Different"]):
        path = tmp_path / "claude" / f"{i}.jsonl"
        _write(path, _user(at, text))
        os.utime(path, times=(time.time(), at / 1000 + (-i if reverse else i)))
        _pin(store, "claude", path)
    result = capture_audit.compare_capture(store.data_dir, "ai_chat", provider="claude")
    assert result["sources"]["identity_conflicts"] == 1
    assert result["counts"]["eligible"] == result["sources"].get("duplicate", 0) == 0
