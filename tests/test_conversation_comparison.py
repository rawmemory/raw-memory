"""Owner comparisons are opt-in, content-free and independent of ingestion."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from context_collectors import capture_audit, cli
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.runtime import DirectHubSink, HubCheckpointStore
from context_hub.store import HubStore


def _write(path, *items):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item) + "\n" for item in items))


def _setup_files(root, t, body):
    mid = "secret-item"
    _write(root / "brain/session-x/.system_generated/logs/transcript.jsonl",
           {"step_index": 1, "type": "USER_INPUT", "content": body, "created_at": t})
    _write(root / "claude/one.jsonl",
           {"type": "user", "message": {"role": "user", "content": body},
            "timestamp": t, "uuid": mid, "sessionId": "private-session"})
    _write(root / "codex/rollout-local.jsonl",
           {"type": "session_meta", "payload": {"id": "private-session"}},
           {"type": "event_msg", "timestamp": t,
            "payload": {"type": "user_message", "message": body, "id": mid}})
    _write(root / "workbuddy/one.jsonl",
           {"type": "message", "id": mid, "timestamp": t, "role": "user",
            "sessionId": "private-session", "content": [{"type": "input_text", "text": body}]})
    message = {"role": "user", "content": [{"type": "text", "text": body}], "id": mid}
    _write(root / "qclaw/one.jsonl",
           {"type": "session", "id": "private-session"},
           {"type": "message", "id": mid, "timestamp": t, "message": message})
    _write(root / "harness/one.jsonl",
           {"type": "user/message", "time": t, "seq": 7,
            "data": {**message, "source": {"kind": "user"}}})
    _write(root / "cli/example/chats/session-one.json", {
        "sessionId": "private-session",
        "messages": [{"type": "user", "id": mid, "timestamp": t, "content": body}],
    })
    db = sqlite3.connect(root / "cursor.db")
    try:
        db.execute("CREATE TABLE cursorDiskKV (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO cursorDiskKV VALUES ('composerData:s',?)", (
            json.dumps({"composerId": "s", "fullConversationHeadersOnly": [{"bubbleId": mid}]}),
        ))
        db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (
            f"bubbleId:s:{mid}", json.dumps({"bubbleId": mid, "type": 1, "text": body, "createdAt": t}),
        ))
        db.commit()
    finally:
        db.close()
    db = sqlite3.connect(root / "open.db")
    try:
        db.executescript("""
            CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, directory TEXT, parent_id TEXT);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, time_created INTEGER, data TEXT);
            INSERT INTO session VALUES ('s','fixture-project',NULL,NULL);
        """)
        db.execute("INSERT INTO message VALUES (?, 's', ?, ?)", (mid, t, json.dumps({"role": "user"})))
        db.execute("INSERT INTO part VALUES ('part', 's', ?, ?, ?)", (
            mid, t, json.dumps({"type": "text", "text": body}),
        ))
        db.commit()
    finally:
        db.close()


@pytest.fixture
def archive(tmp_path, monkeypatch):
    root = tmp_path / "private-root"
    now = int(time.time() * 1000) - 3600000
    _setup_files(root, now, "Private sample")
    paths = AIChatPaths(
        antigravity_brain=root / "brain", codex_sessions=root / "codex",
        claude_projects=root / "claude", cursor_global_db=root / "cursor.db",
        opencode_db=root / "open.db", gemini_cli_dir=root / "cli",
        qclaw_dir=root / "qclaw", workbuddy_dir=root / "workbuddy",
        deepseek_dir=root / "harness",
    )
    instance = AIChatCollector(paths=paths)
    monkeypatch.setattr(capture_audit, "AIChatCollector", lambda **kw: instance)
    store = HubStore(tmp_path / "data")
    try:
        report = instance.sync(DirectHubSink(store), HubCheckpointStore(store))
        assert report.created == 9, report
        yield store, instance, root
    finally:
        store.close()


PROVIDERS = (
    "codex", "claude", "antigravity", "cursor", "opencode", "workbuddy", "qclaw",
    "deepseek", "gemini_cli",
)


def _audit(store, provider):
    return capture_audit.compare_capture(store.data_dir, "ai_chat", provider=provider)


def test_all_providers_compare_independently_without_writing_or_emitting_text(
    archive, monkeypatch, capsys
):
    hub, instance, root = archive
    before = hub.list_collector_checkpoints()
    raw = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def trap(*args, **kwargs):
        pytest.fail("An audit may not ingest, advance a cursor, or enrich")

    monkeypatch.setattr(cli, "_build_sink_and_checkpoints", trap)
    monkeypatch.setattr(instance, "sync", trap)
    for provider in PROVIDERS:
        args = ["--data-dir", str(hub.data_dir), "audit", "--collector", "ai_chat", "--provider", provider]
        assert cli.main(args) == 0
        serialized = capsys.readouterr().out
        for denied in (str(root), "fixture-project", "secret-item", "private-session", "Private sample"):
            assert denied not in serialized
        result = json.loads(serialized)
        assert result["status"] == "compared", (provider, result)
        assert result["provider"] == provider
        assert result["counts"]["eligible"] == result["counts"]["matched"] == 1
        stats = result["sources"]
        assert stats["body_matched"] == stats["role_matched"] == stats["time_matched"] == 1
        assert stats["fully_matched"] == 1
    assert hub.list_collector_checkpoints() == before
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == raw


def test_an_identity_match_does_not_prove_text_time_role_or_order(archive):
    hub, _, _ = archive
    with hub._tx(True) as db:
        db.execute("""UPDATE raw_events SET body_text='stale',t_start=t_start+1,
                      event_json=json_set(event_json,'$.context.role','assistant','$.context.source_order',100)
                      WHERE connector='chat-history/claude'""")
    res = _audit(hub, "claude")
    assert res["status"] == "partial" and res["counts"]["matched"] == 1
    s = res["sources"]
    assert s["body_matched"] == s["time_matched"] == s["role_matched"] == s["fully_matched"] == 0
    assert s["order_compared"] == 1 and not s["order_matched"]
    assert "stale" not in json.dumps(res)


def test_conversation_comparison_is_explicit_and_scoped(archive, monkeypatch):
    hub, collector, _ = archive
    monkeypatch.setattr(collector, "_scan_codex_entries", lambda: pytest.fail("unrequested"))
    assert _audit(hub, "qclaw")["counts"]["matched"] == 1
    with pytest.raises(ValueError):
        _audit(hub, "arbitrary")
    with pytest.raises(ValueError):
        capture_audit.compare_capture(hub.data_dir, "voice", provider="claude")
    collector.paths.enabled_providers.remove("claude")
    assert _audit(hub, "claude")["status"] == "disabled_or_paused"


def test_revoked_changed_untracked_and_empty_are_distinct(archive):
    hub, _, root = archive
    key = next(e["id"] for e in hub.list_raw() if e["provenance"]["connector"] == "chat-history/gemini")
    hub.delete_raw(key)
    res = _audit(hub, "gemini_cli")
    assert res["counts"]["deleted"] == 1 and res["sources"]["fully_matched"] == 0
    _write(root / "workbuddy/extra.jsonl", {"pid": 20, "kind": "boot"})
    _write(root / "workbuddy/one.jsonl", {"pid": 19, "kind": "boot"})
    res = _audit(hub, "workbuddy")
    assert res["status"] == "no_comparable_source"
    assert res["sources"]["untracked"] == res["sources"]["pending_or_changed"] == 1
    f = root / "workbuddy/one.jsonl"
    st = f.stat()
    hub.set_collector_checkpoint("ai_chat", f"workbuddy:{f}", inode=st.st_ino,
                                 file_size=st.st_size, mtime_ns=st.st_mtime_ns, byte_offset=st.st_size)
    res = _audit(hub, "workbuddy")
    assert res["counts"]["eligible"] == 0 and res["sources"]["compared"] == 1


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_database_comparison_refuses_links(archive, suffix, monkeypatch):
    from context_collectors.ai_chat import parsers

    hub, _, root = archive
    f = root / ("cursor.db" + suffix)
    other = root / "unrelated"
    if not suffix:
        f.rename(other)
    else:
        other.write_bytes(b"unrelated")
    f.symlink_to(other)
    monkeypatch.setattr(parsers, "parse_cursor_db", lambda *a, **kw: pytest.fail("followed link"))
    assert _audit(hub, "cursor")["status"] == "no_comparable_source"

def _completed(store, key, path):
    st = path.stat()
    store.set_collector_checkpoint(
        "ai_chat", f"{key}:{path}", inode=st.st_ino, file_size=st.st_size,
        mtime_ns=st.st_mtime_ns, byte_offset=st.st_size,
    )


@pytest.mark.parametrize("existing_last", [True, False])
def test_reused_steps_match_the_archived_occurrence_regardless_of_file_order(archive, existing_last):
    hub, instance, root = archive
    log = next((root / "brain").rglob("transcript.jsonl"))
    orig_cp = hub.get_collector_checkpoint("ai_chat", f"antigravity:{log}")
    assert orig_cp is not None
    old = json.loads(log.read_text())
    other = {**old, "content": "Second question", "created_at": old["created_at"] + 222}
    _write(log, *((other, old) if existing_last else (old, other)))
    _completed(hub, "antigravity", log)
    result = _audit(hub, "antigravity")
    assert result["counts"]["eligible"] == 2
    assert result["counts"]["matched"] == result["sources"]["fully_matched"] == 1
    assert result["counts"]["unmatched"] == result["sources"]["reused_steps"] == 1
    if existing_last:
        # An old source can hold only the later position at its primary key.
        with hub._tx(True) as db:
            db.execute("""UPDATE raw_events SET event_json=json_set(event_json,'$.context.turn_index',1)
                        WHERE connector='chat-history/antigravity'""")
    # Restore the real pre-rewrite checkpoint (removed only to enroll the spoofed audit above)
    # so sync detects the in-place rewrite via its verified boundary rather than relying on
    # legacy boundary-less replay.
    hub.set_collector_checkpoint(
        "ai_chat",
        f"antigravity:{log}",
        device_id=orig_cp["device_id"],
        inode=orig_cp["inode"],
        file_size=orig_cp["file_size"],
        mtime_ns=orig_cp["mtime_ns"],
        byte_offset=orig_cp["byte_offset"],
        content_sha256=orig_cp["content_sha256"],
        cursor=orig_cp["cursor"],
    )
    instance.sync(DirectHubSink(hub), HubCheckpointStore(hub))
    after = _audit(hub, "antigravity")
    assert after["counts"]["matched"] == after["sources"]["fully_matched"] == 2
    assert after["sources"]["reused_steps"] == 1


def test_repeated_transcript_copy_does_not_multiply_a_reused_step(archive):
    hub, _, root = archive
    log = next((root / "brain").rglob("transcript.jsonl"))
    old = json.loads(log.read_text())
    other = {**old, "content": "Second question", "created_at": old["created_at"] + 444}
    _write(log, old, other, other)
    _completed(hub, "antigravity", log)
    report = _audit(hub, "antigravity")
    assert report["counts"]["eligible"] == 2
    assert report["sources"]["duplicate"] == report["sources"]["reused_steps"] == 1


def test_full_batches_unknown_times_and_incomplete_tail(archive):
    hub, _, root = archive
    log = next((root / "brain").rglob("transcript.jsonl"))
    old = json.loads(log.read_text())
    with log.open("a") as f:
        f.write("{}\n" * 4999 + "incomplete\n")
        f.write(json.dumps({**old, "step_index": 2, "created_at": None}) + "\n")
        f.write(json.dumps({**old, "step_index": 3, "created_at": old["created_at"] + 999}) + "\n")
    _completed(hub, "antigravity", log)
    res = _audit(hub, "antigravity")
    assert res["status"] == "partial" and res["counts"]["eligible"] == 2
    assert res["sources"]["malformed_lines"] == res["sources"]["invalid_times"] == 1
    assert res["counts"]["matched"] == res["counts"]["unmatched"] == 1
    with log.open("a") as f:
        f.write('{"partial":')
    _completed(hub, "antigravity", log)
    res = _audit(hub, "antigravity")
    assert res["sources"]["incomplete_read"] == 1
    assert res["counts"]["eligible"] == 0


@pytest.mark.parametrize("interrupt", ["wal", "pause", "error"])
def test_discard_reader_results_on_pause_wal_change_or_error(archive, monkeypatch, interrupt):
    from context_collectors.ai_chat import parsers

    hub, _, root = archive
    read = parsers.parse_opencode_db

    def after(*a, **kw):
        result = read(*a, **kw)
        if interrupt == "error":
            raise ValueError("private log")
        if interrupt == "wal":
            (root / "open.db-wal").write_bytes(b"changed")
        else:
            monkeypatch.setattr(capture_audit, "is_privacy_paused", lambda root: True)
        return result

    monkeypatch.setattr(parsers, "parse_opencode_db", after)
    res = _audit(hub, "opencode")
    assert "private log" not in json.dumps(res)
    if interrupt == "pause":
        assert res["status"] == "disabled_or_paused" and "counts" not in res
    else:
        assert res["counts"]["matched"] == res["sources"]["compared"] == 0
        assert res["sources"]["changed_during_read" if interrupt == "wal" else "read_errors"] == 1


def test_read_snapshot_released_before_slow_source_read(archive, monkeypatch):
    from context_collectors import capture_conversations as compare

    hub, _, _ = archive
    snapshot = compare._index
    stream = compare._batches
    inspected = []

    def observe(db, *a):
        assert db.in_transaction
        inspected.append(db)
        return snapshot(db, *a)

    def read(*a):
        if inspected[0].in_transaction:
            pytest.fail("Slow source reads should not hold the Hub snapshot open")
        yield from stream(*a)

    monkeypatch.setattr(compare, "_index", observe)
    monkeypatch.setattr(compare, "_batches", read)
    assert _audit(hub, "claude")["counts"]["matched"] == 1
    assert len(inspected) == 1


def test_growing_transcript_is_distinct_from_incomplete_tail(archive, monkeypatch):
    from context_collectors import capture_conversations as compare

    hub, _, _ = archive
    read = compare.read_incremental_jsonl

    def grow(path, cp):
        with path.open("a") as f:
            f.write("{}\n")
        return read(path, cp)

    monkeypatch.setattr(compare, "read_incremental_jsonl", grow)
    res = _audit(hub, "claude")
    assert res["sources"]["changed_during_read"] == 1
    assert res["counts"]["matched"] == 0
