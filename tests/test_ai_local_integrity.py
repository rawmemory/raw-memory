"""Synthetic-only checks for local chat capture and checkpoint boundaries."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.ai_chat.parsers import parse_claude_code_records, parse_codex_file
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_hub.store import HubStore


def _line(kind: str, **payload: Any) -> str:
    return json.dumps({"type": kind, "payload": payload}) + "\n"


def _claude(sid: str, mid: str, text: str, **kwargs: Any) -> dict[str, Any]:
    return {
        "type": "user",
        "sessionId": sid,
        "uuid": mid,
        "message": {"role": "user", "content": text},
        **kwargs,
    }


def _db(tmp_path: Path) -> tuple[HubStore, DirectHubSink, HubCheckpointStore]:
    store = HubStore(tmp_path / "hub")
    return store, DirectHubSink(store), HubCheckpointStore(store)


def _touch(path: Path) -> None:
    stamp = path.stat().st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(stamp, stamp))


def test_codex_mixed_wire_unique_turns_thread_and_turn_context(tmp_path: Path) -> None:
    path = tmp_path / "session.jsonl"
    path.write_text(
        _line("session_meta", id="main", cwd="/workspace/first", model="a")
        + _line("event_msg", type="user_message", message="first prompt")
        + _line(
            "event_msg",
            type="item_completed",
            item={
                "type": "UserMessage",
                "id": "n1",
                "content": [{"type": "text", "text": "first prompt"}],
            },
        )
        + _line("turn_context", model="b", cwd="/workspace/second")
        + _line("event_msg", type="user_message", thread_id="other", message="foreign prompt")
        + _line("event_msg", type="user_message", message="second prompt")
        + _line("event_msg", type="agent_message", message="first response")
    )
    state: dict[str, Any] = {}
    first = parse_codex_file(path, state_out=state)
    assert [e.content["text"] for e in first] == ["first prompt", "second prompt", "first response"]
    assert first[0].provenance.source_id.endswith(":n1")
    assert [(e.context["model"], e.context["cwd"]) for e in first] == [
        ("a", "/workspace/first"),
        ("b", "/workspace/second"),
        ("b", "/workspace/second"),
    ]
    with path.open("a") as f:
        f.write(
            _line(
                "response_item",
                type="message",
                role="assistant",
                content=[{"type": "output_text", "text": "reply on fallback wire"}],
            )
        )
    tail = parse_codex_file(path, byte_offset=state["next_offset"], state=state)
    assert len(tail) == 1
    assert tail[0].context["turn_index"] == 3
    assert tail[0].content["text"] == "reply on fallback wire"


def test_claude_session_scoped_index_project_and_role(tmp_path: Path) -> None:
    path = tmp_path / "claude.jsonl"
    first, state = parse_claude_code_records(
        [(1, _claude("a", "u1", "start project", cwd="/workspace/sample"))], path=path
    )
    rest, state = parse_claude_code_records(
        [
            (2, _claude("b", "u2", "unrelated prompt")),
            (3, _claude("b", "bad", "ambiguous", type="assistant")),
            (4, _claude("a", "u3", "second prompt")),
        ],
        state=state,
        path=path,
    )
    assert state["malformed"] == 1
    assert [e.context["turn_index"] for e in first + rest] == [0, 0, 1]
    assert [e.project for e in first + rest] == ["sample", None, "sample"]


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_repair_partial_and_rewrite_even_when_regrown(tmp_path: Path, provider: str) -> None:
    folder = tmp_path / "logs"
    folder.mkdir()
    path = folder / "sample.jsonl"
    store, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(
        AIChatPaths(codex_sessions=folder, claude_projects=folder, enabled_providers={provider})
    )
    header = _line("session_meta", id="one") if provider == "codex" else ""

    def turn(mid: str) -> str:
        if provider == "codex":
            return _line("event_msg", id=mid, type="user_message", message="prompt " + mid)
        return json.dumps(_claude("one", mid, "prompt " + mid)) + "\n"

    original = header + turn("a") + "not-json\n" + turn("b")
    path.write_text(original)
    report = run_collector(collector, sink, checkpoints)
    assert report.status == "degraded" and report.created == 2
    assert report.to_dict()["gaps"] == {provider: {"malformed_records": 1}}
    assert report.to_dict()["provider_counts"] == {provider: 2}
    unchanged = run_collector(collector, sink, checkpoints)
    assert unchanged.sources_unchanged == 1 and unchanged.to_dict()["has_gaps"]
    path.write_text(original.replace("not-json\n", turn("c")) + turn("d")[:-1])
    partial = run_collector(collector, sink, checkpoints)
    assert partial.created == 1 and partial.to_dict()["gaps"] == {provider: {"pending_tail": 1}}
    with path.open("a") as f:
        f.write("\n")
    repaired = run_collector(collector, sink, checkpoints)
    assert repaired.created == 1 and not repaired.to_dict()["has_gaps"]
    before = path.stat()
    path.write_text(header + "".join(turn(mid) for mid in ["e", "f", "g", "h", "i"]))
    assert before.st_ino == path.stat().st_ino and before.st_size < path.stat().st_size
    regrown = run_collector(collector, sink, checkpoints)
    assert regrown.created == 5 and not regrown.skipped_errors
    assert len(store.list_raw(sources=["ai_chat"], agent=True, limit=20)) == 9


def test_legacy_checkpoint_upgrades_boundary_in_place_without_replay(tmp_path: Path) -> None:
    """Wave 3G-4: unchanged pre-96ca15f checkpoints attach a live boundary hash in place.

    Replaying unchanged legacy checkpoints from byte 0 caused mass re-ingestion of
    historical tool calls and watch-loop starvation. Upgrading the boundary in place
    preserves zero-replay efficiency while still catching subsequent in-place rewrites.
    """
    folder = tmp_path / "logs"
    folder.mkdir()
    path = folder / "session.jsonl"
    path.write_text(
        _line("session_meta", id="main")
        + _line("event_msg", type="user_message", message="already ingested prompt")
    )
    _, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(AIChatPaths(codex_sessions=folder, enabled_providers={"codex"}))
    st = path.stat()
    checkpoints.put(
        "ai_chat",
        f"codex:{path}",
        inode=st.st_ino,
        file_size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        byte_offset=st.st_size,
        cursor={"state": {"format_version": 1}},
    )
    upgraded = run_collector(collector, sink, checkpoints)
    assert upgraded.created == 0
    assert upgraded.sources_unchanged == 1
    assert upgraded.legacy_checkpoints_upgraded == 1
    cp_after = checkpoints.get("ai_chat", f"codex:{path}")
    assert cp_after is not None and cp_after["cursor"].get("boundary")
    assert run_collector(collector, sink, checkpoints).sources_unchanged == 1

    # Subsequent in-place rewrite (same inode, larger size) is caught by the upgraded boundary.
    path.write_text(
        _line("session_meta", id="main")
        + _line("event_msg", type="user_message", message="rewritten prompt 1")
        + _line("event_msg", type="user_message", message="rewritten prompt 2")
    )
    assert path.stat().st_ino == st.st_ino and path.stat().st_size > st.st_size
    rewritten = run_collector(collector, sink, checkpoints)
    assert rewritten.created == 2


def test_incomplete_delivery_does_not_advance_and_report_has_no_content(tmp_path: Path) -> None:
    folder = tmp_path / "logs"
    folder.mkdir()
    path = folder / "sample-path.jsonl"
    path.write_text(json.dumps(_claude("one", "m", "sample-content")) + "\n")
    _, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(AIChatPaths(claude_projects=folder, enabled_providers={"claude"}))

    class IncompleteSink:
        def emit_batch(self, *args: Any) -> dict[str, int]:
            return {"created": 0}

    report = collector.sync(IncompleteSink(), checkpoints)
    assert report.to_dict()["gaps"] == {"claude": {"read_or_delivery_error": 1}}
    assert "sample-" not in json.dumps(report.to_dict())
    assert checkpoints.get("ai_chat", f"claude:{path}") is None
    assert run_collector(collector, sink, checkpoints).created == 1


def test_cursor_header_before_body_and_same_length_replacement(tmp_path: Path) -> None:
    path = tmp_path / "cursor.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
    _, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(AIChatPaths(cursor_global_db=path, enabled_providers={"cursor"}))

    def update(mid: str, *, body: bool) -> None:
        headers = {"composerId": "s", "fullConversationHeadersOnly": [{"bubbleId": mid}]}
        conn.execute(
            "INSERT OR REPLACE INTO cursorDiskKV VALUES ('composerData:s', ?)",
            (json.dumps(headers),),
        )
        if body:
            bubble = {"bubbleId": mid, "type": 2, "text": f"reply {mid}"}
            conn.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)", (f"bubbleId:s:{mid}", json.dumps(bubble))
            )
        conn.commit()
        _touch(path)

    update("one", body=False)
    for _ in range(2):
        report = run_collector(collector, sink, checkpoints)
        assert report.to_dict()["gaps"] == {"cursor": {"pending_bodies": 1}}
    update("one", body=True)
    repaired = run_collector(collector, sink, checkpoints)
    assert repaired.created == 1 and not repaired.to_dict()["has_gaps"]
    update("two", body=True)
    assert run_collector(collector, sink, checkpoints).created == 1
    conn.close()


def test_opencode_delayed_body_tied_timestamp_and_backdated_insert(tmp_path: Path) -> None:
    path = tmp_path / "opencode.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT)"
    )
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT)"
    )
    conn.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT)"
    )
    store, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(AIChatPaths(opencode_db=path, enabled_providers={"opencode"}))

    def message(mid: str, created: int) -> None:
        conn.execute(
            "INSERT INTO message VALUES (?, 's', ?, ?)",
            (mid, created, json.dumps({"role": "user"})),
        )

    def body(mid: str) -> None:
        part = json.dumps({"type": "text", "text": "prompt " + mid})
        conn.execute("INSERT INTO part VALUES (?, 's', ?, 100, ?)", (mid, mid, part))
        conn.commit()
        _touch(path)

    message("a", 100)
    message("b", 100)
    body("b")
    first = run_collector(collector, sink, checkpoints)
    assert first.created == 1 and first.to_dict()["gaps"] == {"opencode": {"pending_bodies": 1}}
    message("c", 100)
    body("c")
    second = run_collector(collector, sink, checkpoints)
    assert second.created == 1 and second.existing == 0 and second.to_dict()["has_gaps"]
    message("d", 99)
    body("d")
    body("a")
    repaired = run_collector(collector, sink, checkpoints)
    assert repaired.created == 2 and repaired.existing == 0 and not repaired.to_dict()["has_gaps"]
    rows = store.list_raw(sources=["ai_chat"], limit=10, agent=True)
    assert {r["body_text"]: r["context"]["turn_index"] for r in rows} == {
        "prompt a": 0,
        "prompt b": 1,
        "prompt c": 2,
        "prompt d": 3,
    }
    conn.close()


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_rewrite_between_parse_and_checkpoint_does_not_skip_replacement(
    tmp_path: Path, provider: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import context_collectors.ai_chat.collector as module

    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / "stream.jsonl"
    store, sink, checkpoints = _db(tmp_path)
    paths = AIChatPaths(codex_sessions=logs, claude_projects=logs, enabled_providers={provider})
    if provider == "claude":
        fn = "parse_claude_code_records"

        def line(mid: str) -> str:
            return json.dumps(_claude("test", mid, "prompt " + mid)) + "\n"

        header = ""
    else:
        fn = "parse_codex_file"

        def line(mid: str) -> str:
            return _line("event_msg", id=mid, type="user_message", message="prompt " + mid)

        header = _line("session_meta", id="test")
    path.write_text(header + line("a"))
    original = getattr(module, fn)

    def rewrite(*args: Any, **kwargs: Any):
        result = original(*args, **kwargs)
        # The path, inode and length at the committed offset still match.
        path.write_text(header + line("b") + line("c"))
        return result

    with monkeypatch.context() as patch:
        patch.setattr(module, fn, rewrite)
        raced = AIChatCollector(paths).sync(sink, checkpoints)
    assert raced.to_dict()["has_gaps"]
    assert checkpoints.get("ai_chat", f"{provider}:{path}") is None
    assert AIChatCollector(paths).sync(sink, checkpoints).created == 2
    assert {r["body_text"] for r in store.list_raw(sources=["ai_chat"])} == {"prompt b", "prompt c"}
    store.close()


@pytest.mark.parametrize("provider", ["cursor", "opencode", "gemini_cli"])
def test_in_place_reply_revision_survives_restart_and_failed_delivery(
    tmp_path: Path, provider: str
) -> None:
    path = tmp_path / "test.db"
    session = tmp_path / "gemini" / "project" / "chats" / "session-test.json"
    session.parent.mkdir(parents=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE cursorDiskKV(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE session(id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT);
        CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
        CREATE TABLE part(id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT);
    """)
    paths = AIChatPaths(
        gemini_cli_dir=tmp_path / "gemini",
        cursor_global_db=path,
        opencode_db=path,
        enabled_providers={provider},
    )
    store, sink, checkpoints = _db(tmp_path)

    def change(reply: str, *, follow_up: bool = False) -> None:
        ids = ["m1", "m2"] if follow_up else ["m1"]
        turns = [
            dict(id=mid, type="gemini", content=reply if mid == "m1" else "next") for mid in ids
        ]
        if provider == "gemini_cli":
            session.write_text(json.dumps(dict(sessionId="s", messages=turns)))
            _touch(session)
            return
        if provider == "cursor":
            headers = dict(
                composerId="s", fullConversationHeadersOnly=[{"bubbleId": m} for m in ids]
            )
            db.execute(
                "INSERT OR REPLACE INTO cursorDiskKV VALUES ('composerData:s', ?)",
                (json.dumps(headers),),
            )
        for i, turn in enumerate(turns):
            mid, content = turn["id"], turn["content"]
            if provider == "cursor":
                bubble = dict(bubbleId=mid, type=2, text=content, createdAt=1700000000000 + i)
                db.execute(
                    "INSERT OR REPLACE INTO cursorDiskKV VALUES (?,?)",
                    (f"bubbleId:s:{mid}", json.dumps(bubble)),
                )
            else:
                db.execute(
                    "INSERT OR IGNORE INTO message VALUES (?, 's', ?, ?)",
                    (mid, 1700000000000 + i, json.dumps({"role": "assistant"})),
                )
                db.execute(
                    "INSERT OR REPLACE INTO part VALUES (?, 's', ?, 100, ?)",
                    (mid, mid, json.dumps({"type": "text", "text": content})),
                )
        db.commit()
        _touch(path)

    class FailedSink:
        def emit_batch(self, *args: Any):
            raise OSError("synthetic failure")

    change("draft")
    assert AIChatCollector(paths).sync(sink, checkpoints).created == 1
    before = checkpoints.get_all("ai_chat")
    change("final")
    assert AIChatCollector(paths).sync(FailedSink(), checkpoints).to_dict()["has_gaps"]
    assert before == checkpoints.get_all("ai_chat")
    store.close()
    store, sink, checkpoints = _db(tmp_path)
    retried = AIChatCollector(paths).sync(sink, checkpoints)
    assert retried.updated == retried.events_emitted == 1
    assert AIChatCollector(paths).sync(sink, checkpoints).sources_unchanged == 1
    # Prove the updated body survives loss of every index and checkpoint.
    # The rebuilt store has no access to the live database or source files.
    replay = tmp_path / "replay"
    shutil.copytree(store.data_dir / "raw", replay / "raw")
    cold = HubStore(replay)
    cold.rebuild_from_l0()
    for target in (store, cold):
        rows = target.list_raw(sources=["ai_chat"], agent=False)
        assert [(r["provenance"]["source_id"], r["body_text"]) for r in rows] == [("s:m1", "final")]
    cold.close()
    change("draft", follow_up=True)
    reverted = AIChatCollector(paths).sync(sink, checkpoints)
    assert (reverted.created, reverted.updated) == (1, 1)
    change("draft", follow_up=True)
    assert AIChatCollector(paths).sync(sink, checkpoints).events_emitted == 0
    assert "draft" not in json.dumps(checkpoints.get_all("ai_chat"))
    store.rebuild_from_l0()
    rows = store.list_raw(sources=["ai_chat"], agent=False)
    assert len(rows) == 2
    assert {r["body_text"]: r["context"]["turn_index"] for r in rows} == {"draft": 0, "next": 1}
    db.close()
    store.close()


def test_append_while_parsing_does_not_stall_a_busy_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import context_collectors.ai_chat.collector as module

    logs = tmp_path / "logs"
    logs.mkdir()
    path = logs / "stream.jsonl"
    original = module.parse_claude_code_records
    store, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(AIChatPaths(claude_projects=logs, enabled_providers={"claude"}))

    def append(*args: Any, **kwargs: Any):
        result = original(*args, **kwargs)
        with path.open("a") as stream:
            stream.write(json.dumps(_claude("s", "two", "second")) + "\n")
        return result

    path.write_text(json.dumps(_claude("s", "one", "first")) + "\n")
    with monkeypatch.context() as patch:
        patch.setattr(module, "parse_claude_code_records", append)
        assert collector.sync(sink, checkpoints).created == 1
    tail = collector.sync(sink, checkpoints)
    assert tail.created == tail.events_emitted == 1
    assert collector.sync(sink, checkpoints).sources_unchanged == 1
    store.close()


def test_gemini_conflicting_duplicate_does_not_rollback_or_advance(tmp_path: Path) -> None:
    session = tmp_path / "project" / "chats" / "session-test.json"
    session.parent.mkdir(parents=True)
    store, sink, checkpoints = _db(tmp_path)
    collector = AIChatCollector(
        AIChatPaths(gemini_cli_dir=tmp_path, enabled_providers={"gemini_cli"})
    )

    def write(*contents: str) -> None:
        turns = [dict(id="one", type="gemini", content=body) for body in contents]
        session.write_text(json.dumps(dict(sessionId="s", messages=turns)))
        _touch(session)

    write("latest", "latest")
    first = collector.sync(sink, checkpoints)
    assert first.events_emitted == first.created == 1
    before = checkpoints.get_all("ai_chat")
    write("stale", "latest")
    ambiguous = collector.sync(sink, checkpoints)
    assert ambiguous.to_dict()["has_gaps"] and not ambiguous.events_emitted
    assert "stale" not in json.dumps(ambiguous.to_dict())
    assert before == checkpoints.get_all("ai_chat")
    write("completed")
    assert collector.sync(sink, checkpoints).updated == 1
    assert [e["body_text"] for e in store.list_raw(sources=["ai_chat"])] == ["completed"]
    store.close()
