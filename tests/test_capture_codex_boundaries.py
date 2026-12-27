"""Codex writer boundaries and capture evidence. All inputs are synthetic."""

from __future__ import annotations

import json
import time
from contextlib import closing

import pytest
from test_capture_codex_echo import zstd

from context_collectors import capture_audit, capture_coverage
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import parse_codex_file
from context_collectors.capture_rollouts import _validate
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore

_SESSION = "11234567-0123-4000-8000-012345678901"
_TEXT = "不对，别用 Postgres，就用 SQLite，定了"


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    at = time.time_ns() // 1_000_000 - 3_600_000
    active, archive = tmp_path / "active", tmp_path / "archive"
    active.mkdir()
    archive.mkdir()
    path = active / f"rollout-{_SESSION}.jsonl"
    paths = AIChatPaths(codex_sessions=active, codex_archived=archive, enabled_providers=("codex",))
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kw: AIChatCollector(paths=paths, **kw))

    def line(tag, *, offset=0, **payload):
        return json.dumps({"type": tag, "timestamp": at + offset, "payload": payload}) + "\n"

    path.write_text(line("session_meta", id=_SESSION, source="cli"))
    with closing(HubStore(tmp_path / "hub")) as hub:
        def sync():
            return AIChatCollector(paths=paths).sync(DirectHubSink(hub), HubCheckpointStore(hub))

        def verify():
            report = capture_coverage.report(
                hub.data_dir, ["ai_chat"], compare=True, providers=["codex"], since_ms=at-1, through_ms=at+5000,
            )
            output = json.dumps(report, ensure_ascii=False)
            assert not any(field in output for field in (_SESSION, _TEXT, str(tmp_path), "fictional"))
            return report["channels"][0]

        yield path, archive, hub, line, sync, verify


@pytest.mark.parametrize("split", [True, False])
@pytest.mark.parametrize("native", [True, False])
def test_independent_tasks_are_not_wire_duplicates(sessions, split, native):
    path, _, hub, line, sync, verify = sessions

    def turn(index):
        with path.open("a") as f:
            f.write(line("event_msg", type="task_started", turn_id=f"task-{index}", offset=index * 100))
            f.write(line("event_msg", type="user_message", message=_TEXT, offset=index * 100 + 1))
            if native:
                f.write(line("event_msg", type="item_completed", offset=index * 100 + 2,
                             item={"id": f"user-{index}", "type": "UserMessage",
                                   "content": [{"type": "text", "text": _TEXT}]}))

    turn(1)
    if split:
        assert sync().created == 1
    turn(2)
    assert sync().created == (1 if split else 2)
    assert sync().events_emitted == 0
    rows = hub.list_raw()
    assert len(rows) == 2 and all(r["actor"] == "self" for r in rows)
    assert all("user_decision" in r["context"]["signal_hints"] for r in rows)
    assert verify()["sources"]["fully_matched"] == 2


@pytest.mark.parametrize("parallel", [True, False])
@pytest.mark.parametrize("source", [None, "unregistered", {"future_agent": "fictional"}])
def test_unknown_source_hidden_channels_and_new_envelopes(sessions, monkeypatch, parallel, source):
    path, _, hub, line, sync, verify = sessions
    monkeypatch.setattr(capture_audit, "_parallel", lambda _: parallel)
    path.write_text(
        line("session_meta", id=_SESSION, **({"source": source} if source else {}))
        + line("event_msg", type="user_message", message=_TEXT)
        + line("event_msg", type="agent_message", channel="analysis", message="fictional hidden note")
        + line("event_msg", type="item_completed", item={
            "type": "AgentMessage", "recipient": "local-tool",
            "content": [{"type": "text", "text": "fictional tool input"}],
        })
        + line("response_item", type="message", role="assistant", channel="analysis",
               content=[{"type": "output_text", "text": "fictional hidden response"}])
        + line("event_msg", type="item_completed", item={
            "type": "FutureMessage", "content": [{"type": "text", "text": "fictional new role"}],
        })
        + line("response_item", type="message", role="fictional-new",
               content=[{"type": "output_text", "text": "fictional new message"}])
        + line("event_msg", type="item_completed", item={
            "type": "UserMessage", "role": "tool", "content": [{"type": "text", "text": "fictional tool"}],
        })
        + line("response_item", type="message", role="assistant", channel="final", offset=2,
               content=[{"type": "output_text", "text": "fictional thought", "hidden": True},
                        {"type": "output_text", "text": "Public reply"}])
    )
    progress = sync()
    assert progress.created == 2 and progress.gaps["codex"]["unrecognized_messages"] == 3
    rows = hub.list_raw(agent=True)
    assert {r["content"]["text"] for r in rows} == {_TEXT, "Public reply"}
    prompt = next(r for r in rows if r["context"]["role"] == "user")
    assert prompt["actor"] == prompt["context"]["origin"] == "unknown"
    assert not prompt["context"].get("signal_hints")
    result = verify()
    assert result["status"] == "partial" and result["counts"]["matched"] == 2
    assert result["sources"]["unverified_user_turns"] == 1
    assert result["sources"]["unrecognized_messages"] == 3
    assert not any(b"fictional" in f.read_bytes() for f in (hub.data_dir / "raw").rglob("*.jsonl"))


def test_later_session_metadata_cannot_reassign_an_earlier_prompt(sessions):
    path, _, _, line, _, _ = sessions
    with path.open("a") as f:
        f.write(line("event_msg", type="user_message", message=_TEXT))
        f.write(line("session_meta", id=_SESSION, source="exec"))
        f.write(line("event_msg", type="user_message", message="A separate automated turn", offset=2))
        f.write(line("session_meta", id=_SESSION, source="cli", thread_source="future"))
        f.write(line("event_msg", type="user_message", message="Unattributed text", offset=3))
    assert [e.actor for e in parse_codex_file(path)] == ["self", "automation", "unknown"]


@pytest.mark.parametrize("parallel", [True, False])
def test_active_and_closed_last_line_have_different_completion_rules(sessions, monkeypatch, parallel):
    path, archive, hub, line, sync, verify = sessions
    monkeypatch.setattr(capture_audit, "_parallel", lambda _: parallel)
    with path.open("a") as f:
        f.write(line("event_msg", type="user_message", message=_TEXT).rstrip())
    assert sync().gaps["codex"]["pending_tail"] == 1 and not hub.list_raw()
    assert verify()["sources"]["active_files"] == 1
    moved = path.rename(archive / path.name)
    assert sync().created == 1
    stats = verify()["sources"]
    assert stats["archived_files"] == stats["fully_matched"] == 1
    assert stats["unconfirmed_path_changes"] == 1
    with moved.open("a") as f:
        f.write("\n" + line("event_msg", type="agent_message", message="Last line", offset=5))
    assert sync().created == 1
    assert verify()["sources"]["order_matched"] == 2
    with moved.open("a") as f:
        f.write('{"type":"event_msg","payload":')
    assert sync().gaps["codex"]["pending_tail"] == 1
    assert len(hub.list_raw()) == 2
    stats = verify()["sources"]
    assert stats["indexed_only_pending_session"] == 2


def test_stable_shortened_transcript_does_not_hide_an_index_only_turn(sessions):
    from context_eval.workbench_capture_audit import compare

    path, _, hub, line, sync, verify = sessions
    prefix = path.read_text() + line("event_msg", type="user_message", message=_TEXT, offset=1)
    path.write_text(prefix + line("event_msg", type="agent_message", message="fictional reply", offset=2))
    assert sync().created == 2
    assert compare(hub, "ai_chat")["status"] == "compared"
    path.write_text(prefix)
    assert sync().created == 0
    assert sync().events_emitted == 0
    before = hub.list_collector_checkpoints()
    for report in (verify(), capture_audit.compare_capture(hub.data_dir, "ai_chat"), compare(hub, "ai_chat")):
        stats = report["sources"]
        assert report["counts"]["eligible"] == stats["fully_matched"] == 1
        assert stats["indexed_only_turns"] == stats["indexed_only_other"] == 1
        assert stats["indexed_only_enrolled_session"] == 1
        assert report["status"] == "partial"
        assert "fictional" not in json.dumps(report) and _SESSION not in json.dumps(report)
    assert hub.list_collector_checkpoints() == before and len(hub.list_raw()) == 2
    # Until this file settles, neither turn can be independently verified.
    path.write_text(prefix + '{"type":')
    pending = compare(hub, "ai_chat")
    assert pending["status"] == "no_comparable_source" and "counts" not in pending
    assert pending["sources"]["indexed_only_pending_session"] == 2


def test_complete_rename_preserves_receipts_but_equal_uuid_alone_is_insufficient(sessions):
    path, archive, _, line, sync, verify = sessions
    with path.open("a") as f:
        f.write(line("event_msg", type="user_message", message=_TEXT))
    assert sync().created == 1
    moved = path.rename(archive / path.name)
    assert sync().created == 0
    stats = verify()["sources"]
    assert stats["moved_rollout_candidates"] == stats["fully_matched"] == 1
    assert not stats.get("previously_tracked_unseen")
    moved.write_text(line("session_meta", id=_SESSION, source="cli"))
    sync()
    stats = verify()["sources"]
    assert stats["unconfirmed_path_changes"] == stats["previously_tracked_unseen"] == 1
    assert stats["indexed_only_other"] == stats["indexed_only_enrolled_session"] == 1


@pytest.mark.parametrize("preserve", [True, False])
def test_repacked_sources_retain_an_independent_turn_comparison(sessions, preserve):
    path, _, _, line, sync, verify = sessions
    original = path.read_bytes()
    with path.open("a") as f:
        f.write(line("event_msg", type="user_message", message=_TEXT))
    assert sync().created == 1
    payload = path.read_bytes() if preserve else original
    path.with_suffix(".jsonl.zstd").write_bytes(zstd.compress(payload))
    path.unlink()
    assert sync().created == 0
    result = verify()
    stats = result["sources"]
    assert stats["compressed_files"] == stats["compressed_replacement_candidates"] == 1
    assert stats["compressed_matching_cursors" if preserve else "compressed_changed_cursors"] == 1
    assert stats["fully_matched"] == int(preserve)
    assert result["status"] == ("observed_match" if preserve else "partial")


@pytest.mark.parametrize("extra", [[0, 1], [True, 0], [0, "fictional"], [-1, 0], [2**53, 0]])
def test_worker_diagnostics_are_only_bounded_counts(extra):
    with pytest.raises(ValueError):
        _validate(json.dumps([0, [], 0, 0, *extra]).encode(), 1, 2)


@pytest.mark.parametrize("change", ["cloud", "symlink"])
def test_closed_rollout_discovery_never_reads_a_stub_or_linked_root(sessions, monkeypatch, change):
    from context_collectors.ai_chat import collector as scans

    path, archive, hub, line, sync, _ = sessions
    with path.open("a") as f:
        f.write(line("event_msg", type="user_message", message=_TEXT))
    path.rename(archive / path.name)
    if change == "cloud":
        monkeypatch.setattr(scans, "is_placeholder", lambda *_: True)
    else:
        original = archive.rename(archive.with_name("outside"))
        archive.symlink_to(original, target_is_directory=True)
    monkeypatch.setattr(scans, "_boundary", lambda *a, **kw: pytest.fail("opened a protected path"))
    assert sync().events_emitted == 0 and not hub.list_raw()
    assert not hub.list_collector_checkpoints("ai_chat")
