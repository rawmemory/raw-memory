"""Offline desktop contract checks. Every source and every transcript is synthetic."""

from __future__ import annotations

import base64
import json
import os
import sqlite3

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat import AIChatCollector, AIChatPaths, discover_default_paths
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

_TS = 1730000000123
_BOT = "00000000-0000-0000-0000-000000000001"
_INPUT = {
    "id": "t1s1",
    "kind": "message",
    "seq": 1,
    "timestampMs": _TS,
    "role": "user",
    "requestId": "pair",
    "content": "Sample question",
}
_OUTPUT = {
    "id": "t1s2",
    "kind": "send-message",
    "seq": 2,
    "timestampMs": _TS + 1,
    "requestId": "pair",
    "message": {"type": "text", "content": "Sample answer"},
}


def _write_blob(root, entries, *, account="test%7Cfixture", other=False):
    path = root / "replicas"
    path.mkdir(exist_ok=True)
    field = "roster.last-roster" if other else "transcript.replicas." + _BOT
    key = f"sand.client.slice.account.{account}.{field}"
    blob = path / (base64.b32encode(key.encode()).decode().rstrip("=").lower() + ".blob")
    blob.write_text(json.dumps({"schemaVersion": 1, "value": {"entries": entries}}))
    return blob


def _create_database(path, *, sequences=True):
    db = sqlite3.connect(path)
    seq = ", sequence INTEGER" if sequences else ""
    db.executescript(f"""
        PRAGMA journal_mode=WAL;
        CREATE TABLE session(id TEXT PRIMARY KEY, title TEXT, parent_id TEXT,
                             time_deleted INTEGER, revert TEXT);
        CREATE TABLE message(id TEXT PRIMARY KEY, session_id TEXT,
                            time_created INTEGER, data TEXT{seq});
        CREATE TABLE part(id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT,
                         time_created INTEGER, data TEXT{seq});
        INSERT INTO session(id,title) VALUES('s','Example');
        INSERT INTO session(id,title,time_deleted) VALUES('removed','Removed',1);
        """)
    return db


def _message(db, mid, role, *, sid="s", extra=None):
    info = {"role": role, "time": {"created": _TS + (role == "assistant")}, **(extra or {})}
    db.execute(
        "INSERT INTO message(id,session_id,time_created,data) VALUES(?,?,?,?)",
        (mid, sid, _TS, json.dumps(info)),
    )


def _part(db, mid, text, *, sid="s", pid=None, **extra):
    db.execute(
        "INSERT INTO part(id,session_id,message_id,time_created,data) VALUES(?,?,?,?,?)",
        (pid or mid, sid, mid, _TS, json.dumps({"type": "text", "text": text, **extra})),
    )


def _populate(db, *, sequences=True):
    _message(db, "u", "user")
    _part(db, "u", "Sample question")
    _message(db, "a", "assistant", extra={"parentID": "u"})
    _part(db, "a", "Sample answer")
    if sequences:
        _part(db, "a", "Before", pid="z")
        db.execute("UPDATE part SET sequence=CASE WHEN id='z' THEN 1 ELSE 2 END")
    _part(db, "a", "unwanted reasoning", pid="r", type="reasoning")
    _part(db, "u", "unwanted context", pid="b", synthetic=True)
    _part(db, "u", "unwanted ignored", pid="x", ignored=True)
    _message(db, "removed", "user", sid="removed")
    _part(db, "removed", "unwanted removed", sid="removed")
    for i, blocked in enumerate(
        [
            {"synthetic": True},
            {"visibility": "model-only"},
            {"semantics": {"uiVisibility": "hidden", "transcriptVisibility": "visible"}},
            {"anchor": {"origin": "mailbox"}},
            {"summary": True},
        ]
    ):
        _message(db, f"skip{i}", "user", extra=blocked)
        _part(db, f"skip{i}", "unwanted background instruction")
    db.commit()


def _run(collector, store):
    return run_collector(collector, DirectHubSink(store), HubCheckpointStore(store))


def test_desktop_providers_require_explicit_paths(tmp_path, monkeypatch):
    env = {
        "CONTEXT_GROK_BOT_DIR": "grok_bot_dir",
        "CONTEXT_QWEN_WORK_DB": "qwen_work_db",
        "CONTEXT_ZCODE_DB": "zcode_db",
    }
    for var in env:
        monkeypatch.delenv(var, raising=False)
    defaults = discover_default_paths(tmp_path)
    for k, field in env.items():
        assert getattr(defaults, field) is None
        monkeypatch.setenv(k, str(tmp_path / field))
    selected = discover_default_paths(tmp_path)
    for field in env.values():
        assert getattr(selected, field) == tmp_path / field
    selected.enabled_providers = set()
    assert not _run(AIChatCollector(selected), HubStore(tmp_path / "data")).sources_scanned


def test_three_sources_through_owner_workbench_and_replay(tmp_path):
    z = tmp_path / "db.sqlite"
    q = tmp_path / "qwenwork.db"
    _write_blob(tmp_path, [_INPUT, _OUTPUT])
    _write_blob(tmp_path, [{**_INPUT, "message": {"content": "unwanted roster"}}], other=True)
    for path in [z, q]:
        db = _create_database(path, sequences=path == z)
        _populate(db, sequences=path == z)
        db.close()

    paths = AIChatPaths(zcode_db=z, qwen_work_db=q, grok_bot_dir=tmp_path / "replicas")
    collector = AIChatCollector(paths)
    assert collector.doctor()["providers"]["grok-bot"]["files"] == 1
    root = tmp_path / "data"
    store = HubStore(root)
    report = _run(collector, store)
    assert report.created == 6
    assert report.provider_counts == {"grok-bot": 2, "qwen-work": 2, "zcode": 2}
    assert report.gaps == {"grok-bot": {"local_cache_only": 1}}
    assert len(store.list_raw(agent=True)) == 6
    assert "fixture" not in json.dumps(store.list_collector_checkpoints("ai_chat"))
    assert "Sample" not in json.dumps(store.list_collector_checkpoints("ai_chat"))
    unchanged = _run(collector, store)
    assert unchanged.sources_unchanged == 3 and unchanged.events_emitted == 0
    assert unchanged.gaps == report.gaps
    rows = store.list_raw(agent=False)
    assert all(r["privacy"]["device_bound"] and r["privacy"]["tier"] == "shareable" for r in rows)
    assert sorted(r["t_start"] for r in rows) == [_TS] * 3 + [_TS + 1] * 3
    assert "unwanted" not in json.dumps(rows)
    assert "fixture" not in json.dumps(rows)
    store.close()

    for suffix in ("", "-wal", "-shm"):
        (root / f"hub.sqlite3{suffix}").unlink(missing_ok=True)
    replayed = HubStore(root)
    assert replayed.rebuild_from_l0()["restored_raw_events"] == 6
    assert len(replayed.list_raw(agent=True)) == 6
    assert all(r["privacy"]["device_bound"] for r in replayed.list_raw())
    assert _run(collector, replayed).existing == 6
    replayed.close()
    owner = TestClient(create_workbench_app(root, enable_plugin_scheduler=False))
    listing = owner.get("/api/channels/ai_chat/sessions").json()
    assert listing["by_provider"] == {"grok-bot": 1, "qwen-work": 1, "zcode": 1}
    for session in listing["sessions"]:
        assert session["local_only_count"] == 0
        sid = session["session_id"]
        turns = owner.get(f"/api/channels/ai_chat/session/{sid}/turns").json()["turns"]
        assert [t["role"] for t in turns] == ["user", "assistant"]
        expected = "Before\nSample answer" if session["provider"] == "zcode" else "Sample answer"
        assert [t["body_text"] for t in turns] == ["Sample question", expected]


@pytest.mark.parametrize("provider", ["zcode_db", "qwen_work_db"])
def test_late_parts_edits_and_malformed_siblings_do_not_lose_turns(tmp_path, provider):
    db_path = tmp_path / "chat.db"
    db = _create_database(db_path)
    _message(db, "m", "assistant")
    _message(db, "u", "user")
    _part(db, "u", "Question")
    _part(db, "u", "unwanted reference", type="file", pid="ref")
    _message(db, "malformed", "user")
    db.execute("UPDATE message SET data='{' WHERE id='malformed'")
    db.commit()
    collector = AIChatCollector(AIChatPaths(**{provider: db_path}))
    store = HubStore(tmp_path / "data")
    first = _run(collector, store)
    key = "zcode" if provider == "zcode_db" else "qwen-work"
    assert first.created == 1 and first.status == "degraded"
    assert first.gaps[key] == {"pending_bodies": 1, "malformed_records": 1, "attachments": 1}
    assert _run(collector, store).gaps == first.gaps
    db.execute("DELETE FROM message WHERE id='malformed'")
    _part(db, "m", "Answer 1")
    db.commit()
    second = _run(collector, store)
    assert second.status == "ok" and second.created == second.events_emitted == 1
    assert second.gaps == {key: {"attachments": 1}}
    for n in (2, 1):
        db.execute(
            "UPDATE part SET data=? WHERE id='m'",
            (json.dumps({"type": "text", "text": f"Answer {n}"}),),
        )
        db.commit()
        replay = _run(collector, store)
        assert replay.events_emitted == replay.updated == 1 and replay.created == 0
    assert len(store.list_raw(agent=False)) == len(store.list_raw(agent=True)) == 2
    db.close()


def test_replica_account_isolation_boundaries_and_retry(tmp_path):
    a = _write_blob(
        tmp_path,
        [
            _INPUT,
            {**_OUTPUT, "isStreaming": True},
            {"kind": "user-attachment", "file_path": "unwanted attachment"},
        ],
    )
    _write_blob(tmp_path, [_INPUT, _OUTPUT], account="other")
    bad = _write_blob(tmp_path, [], account="broken")
    bad.write_bytes(b"{}")
    old = _write_blob(tmp_path, [_INPUT], account="ancient")
    os.utime(old, (1, 1))
    link = _write_blob(tmp_path, [], account="link")
    link.unlink()
    link.symlink_to(a)
    collector = AIChatCollector(AIChatPaths(grok_bot_dir=a.parent), since_days=1)
    store = HubStore(tmp_path / "data")
    checkpoints = HubCheckpointStore(store)

    class NoReceipt:
        def emit_batch(self, *args):
            return {"created": 0}

    failed = collector.sync(NoReceipt(), checkpoints)
    assert failed.skipped_errors == 3 and checkpoints.get_all("ai_chat") == {}
    assert "fixture" not in json.dumps(failed.to_dict())
    first = _run(collector, store)
    assert first.created == 3 and first.sources_scanned == 3
    assert first.gaps["grok-bot"] == {
        "local_cache_only": 2,
        "attachments": 1,
        "pending_bodies": 1,
        "read_or_delivery_error": 1,
    }
    _write_blob(tmp_path, [_INPUT, _OUTPUT])
    bad.unlink()
    next_pass = _run(collector, store)
    assert next_pass.events_emitted == next_pass.created == 1
    rows = store.list_raw(agent=False)
    assert len({r["context"]["session_id"] for r in rows}) == 2
    assert all(r["context"]["timestamp_status"] == "recorded" for r in rows)
    assert "unwanted" not in json.dumps(rows)


def test_wrong_database_and_unreadable_paths_are_not_empty(tmp_path):
    db_path = tmp_path / "fixture.db"
    sqlite3.connect(db_path).close()
    link = tmp_path / "link"
    link.symlink_to(db_path)
    collector = AIChatCollector(
        AIChatPaths(grok_bot_dir=tmp_path / "absent", zcode_db=db_path, qwen_work_db=link)
    )
    store = HubStore(tmp_path / "data")
    report = _run(collector, store)
    assert report.skipped_errors == 3 and report.events_emitted == 0
    assert store.list_collector_checkpoints("ai_chat") == []
    assert "fixture" not in json.dumps(report.to_dict())


def test_desktop_baseline_eight_local_sources_end_to_end(tmp_path):
    """One prompt and reply per documented source, through discovery and storage."""

    def append(relative, row):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(row) + "\n")

    append("codex/main.jsonl", {"type": "session_meta", "payload": {"id": "main"}})
    for idx, (role, body) in enumerate(
        [("user", "Sample question"), ("assistant", "Sample answer")]
    ):
        mid = f"item-{idx}"
        t = _TS + idx
        append(
            "brain/agent/.system_generated/logs/transcript.jsonl",
            {
                "type": "USER_INPUT" if idx == 0 else "PLANNER_RESPONSE",
                "content": body,
                "created_at": t,
                "step_index": idx,
            },
        )
        append(
            "claude/turns.jsonl",
            {
                "type": role,
                "message": {"role": role, "content": body},
                "timestamp": t,
                "uuid": mid,
                "sessionId": "code",
            },
        )
        append(
            "codex/main.jsonl",
            {
                "type": "event_msg",
                "timestamp": t,
                "payload": {
                    "id": mid,
                    "type": "user_message" if idx == 0 else "agent_message",
                    "message": body,
                },
            },
        )
        append(
            "workbuddy/sample.jsonl",
            {
                "type": "message",
                "id": mid,
                "timestamp": t,
                "role": role,
                "sessionId": "buddy",
                "content": [{"type": "input_text" if idx == 0 else "output_text", "text": body}],
            },
        )
        message = {"id": mid, "role": role, "content": [{"type": "text", "text": body}]}
        append(
            "harness/local.jsonl",
            {
                "type": f"{role}/message",
                "time": t,
                "seq": idx,
                "data": {**message, "source": {"kind": "user"}}
                if idx == 0
                else {"message": message},
            },
        )

    _write_blob(tmp_path, [_INPUT, _OUTPUT])
    for name in ("z.db", "q.db"):
        db = _create_database(tmp_path / name, sequences=False)
        _populate(db, sequences=False)
        db.close()
    paths = AIChatPaths(
        antigravity_brain=tmp_path / "brain",
        claude_projects=tmp_path / "claude",
        codex_sessions=tmp_path / "codex",
        workbuddy_dir=tmp_path / "workbuddy",
        deepseek_dir=tmp_path / "harness",
        grok_bot_dir=tmp_path / "replicas",
        zcode_db=tmp_path / "z.db",
        qwen_work_db=tmp_path / "q.db",
    )
    collector = AIChatCollector(paths)
    store = HubStore(tmp_path / "data")
    report = _run(collector, store)
    assert report.created == 16 and report.status == "ok", report
    assert _run(collector, store).sources_unchanged == 8
    owner = TestClient(create_workbench_app(tmp_path / "data", enable_plugin_scheduler=False))
    listing = owner.get("/api/channels/ai_chat/sessions").json()
    assert listing["by_provider"] == dict.fromkeys(
        [
            "antigravity",
            "claude",
            "codex",
            "workbuddy",
            "deepseek-harness",
            "grok-bot",
            "zcode",
            "qwen-work",
        ],
        1,
    )
    for session in listing["sessions"]:
        sid = session["session_id"]
        turns = owner.get(f"/api/channels/ai_chat/session/{sid}/turns").json()["turns"]
        assert [(t["role"], t["body_text"], t["t_start"]) for t in turns] == [
            ("user", "Sample question", _TS),
            ("assistant", "Sample answer", _TS + 1),
        ], session["provider"]


def test_ambiguous_agent_authorship_and_untrusted_time(tmp_path):
    blob = _write_blob(
        tmp_path,
        [
            {**_INPUT, "fromAgent": {"id": "other"}},
            {**_OUTPUT, "wake": "agent"},
            {**_OUTPUT, "id": "ambiguous"},
            {**_INPUT, "id": "unknown", "role": "system"},
            {
                **_INPUT,
                "id": "direct",
                "role": "assistant",
                "timestampMs": None,
                "content": "Direct, but undated",
            },
        ],
    )
    store = HubStore(tmp_path / "data")
    report = _run(AIChatCollector(AIChatPaths(grok_bot_dir=blob.parent)), store)
    assert report.created == 1 and report.gaps["grok-bot"] == {
        "automations_excluded": 3,
        "ambiguous_role": 1,
        "local_cache_only": 1,
        "missing_time": 1,
    }
    (row,) = store.list_raw(agent=False)
    assert row["context"]["timestamp_status"] == "missing"
    assert row["context"]["role"] == "assistant"
    assert row["content"]["text"] == "Direct, but undated"


def test_recover_standalone_output_without_inventing_a_user(tmp_path):
    request = "12345678-1234-4321-8123-123456789abc"
    bot_output = {**_OUTPUT, "requestId": request}
    question = {**_INPUT, "requestId": request}
    blob = _write_blob(tmp_path, [bot_output])
    root = tmp_path / "store"
    store = HubStore(root)
    collector = AIChatCollector(AIChatPaths(grok_bot_dir=blob.parent))
    first = _run(collector, store)
    assert first.created == 1 and first.gaps["grok-bot"]["unlinked_outputs"] == 1
    (answer,) = store.list_raw(agent=False)
    assert answer["context"]["role"] == "assistant"
    assert answer["context"]["origin"] == "unlinked" and answer["context"]["prompt_missing"]
    assert answer["context"]["incomplete"]
    assert len(store.list_raw(agent=True)) == 1 and answer["privacy"]["device_bound"]
    _write_blob(tmp_path, [question, {"kind": "event", "requestId": request}, bot_output])
    assert _run(collector, store).created == 1

    def verify():
        turns = store.list_raw(agent=False)
        assert len(turns) == 2
        assert not any(t["context"].get("prompt_missing") for t in turns)

    verify()
    _write_blob(tmp_path, [bot_output])
    _run(collector, store)
    verify()
    store.rebuild_from_l0()
    verify()


def test_unlinked_output_requires_request_schema_and_skips_agent_requests(tmp_path):
    req = "00000000-aaaa-bbbb-cccc-000000000000"
    blob = _write_blob(
        tmp_path,
        [
            {**_OUTPUT, "id": "unknown", "requestId": "legacy"},
            {**_INPUT, "id": "bot", "requestId": req, "fromAgent": {"id": "other"}},
            {**_OUTPUT, "id": "text", "requestId": req},
            {**_OUTPUT, "id": "unknown-type", "requestId": req, "message": {"type": "widget"}},
        ],
    )
    store = HubStore(tmp_path / "store")
    report = _run(AIChatCollector(AIChatPaths(grok_bot_dir=blob.parent)), store)
    assert report.created == 0 and not store.list_raw(agent=False)
    assert report.gaps["grok-bot"] == {
        "local_cache_only": 1,
        "automations_excluded": 2,
        "non_text_entries": 1,
        "ambiguous_role": 1,
    }
