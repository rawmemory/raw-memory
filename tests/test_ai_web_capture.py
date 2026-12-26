"""Synthetic web chat, history reconciliation, privacy and Workbench tests."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_collectors.ai_chat.web_capture import WEB_HOSTS, WebObservation, save_turns, web_events
from context_collectors.browser import _is_noise_url
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

BASE = "/api/channels/ai_chat/"
FILE = {"content-type": "application/octet-stream"}
SID = "web~chatgpt~sample"
THREAD = BASE + "session/" + SID + "/turns"
TIME = 1740000000000


@pytest.fixture
def owner(tmp_path: Path):
    return TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))


def observation():
    return {
        "provider": "chatgpt",
        "session": "sample",
        "host": "chatgpt.com",
        "observed_at": TIME,
        "title": "A red kite",
        "incomplete": False,
        "turns": [
            {"role": "user", "id": "q", "text": "What colour?", "index": 0},
            {"role": "assistant", "id": "a", "text": "Red.", "index": 1},
        ],
    }


def archive():
    nodes = {}
    for t in observation()["turns"]:
        nodes[t["id"]] = {
            "parent": "q" if t["index"] else None,
            "message": {
                "author": {"role": t["role"]},
                "id": t["id"],
                "content": {"content_type": "text", "parts": [t["text"]]},
                "create_time": 1700000000 + t["index"],
            },
        }
    return json.dumps(
        [
            {
                "conversation_id": "sample",
                "current_node": "a",
                "title": "Kite design",
                "mapping": nodes,
            }
        ]
    ).encode()


def test_cloud_chat_does_not_inherit_adjacent_project(tmp_path):
    store = HubStore(tmp_path)
    one = web_events(WebObservation.model_validate(observation()))[0]
    two = web_events(WebObservation.model_validate({**observation(), "session": "other"}))[1]
    one.project = "sample-project"
    save_turns(store, [one, two])
    with store._tx(False) as db:
        rows = db.execute("SELECT project FROM raw_events ORDER BY rowid").fetchall()
    assert rows[0][0] == "sample-project" and not rows[1][0]


def test_domain_gate_for_desktop_history():
    for hosts in WEB_HOSTS.values():
        for host in hosts:
            assert _is_noise_url(f"https://{host}/c/sample", "Question", allow_search=True)
    assert not _is_noise_url("https://example.org/notes", "Notes")


def test_archive_limits(owner):
    assert owner.post(BASE + "archive", json=[]).status_code == 415
    response = owner.post(BASE + "archive", headers=FILE, content=b"invalid-upload-fixture")
    assert response.status_code == 422 and "fixture" not in response.text


@pytest.mark.parametrize("deleted", [False, True])
def test_legacy_mapping_node_upgrade_preserves_identity(owner, tmp_path, deleted):
    from context_collectors.ai_chat.parsers import make_chat_event

    store = HubStore(tmp_path)
    old = make_chat_event(
        provider="chatgpt",
        session_id="sample",
        message_id="old-q",
        role="user",
        text="What colour?",
        timestamp_ms=1700000000000,
    )
    rid = store.ingest_event(old)["event"]["id"]
    if deleted:
        store.delete_raw(rid)
    contents = json.loads(archive())
    mapping = contents[0]["mapping"]
    mapping["old-q"] = mapping.pop("q")
    mapping["a"]["parent"] = "old-q"
    for _ in range(2):
        receipt = owner.post(BASE + "archive", headers=FILE, content=json.dumps(contents).encode())
        assert receipt.is_success
        assert receipt.json().get("deleted_skipped", 0) == int(deleted)
    turns = owner.get(THREAD).json()["turns"]
    assert len(turns) == 2 - int(deleted)
    if not deleted:
        assert turns[0]["id"] == rid and turns[0]["privacy_tier"] == "shareable" and store.get_raw(rid)["privacy"]["device_bound"]


def test_archive_cli_rejects_http_before_delivery(tmp_path, monkeypatch, capsys):
    from context_collectors.cli import main
    from context_collectors.runtime import HttpHubSink

    monkeypatch.setattr(HttpHubSink, "emit_batch", lambda *_: pytest.fail("Unexpected upload"))
    path = tmp_path / "conversations.json"
    path.write_bytes(archive())
    result = main(
        [
            "--hub-url",
            "http://127.0.0.1:9999",
            "--data-dir",
            str(tmp_path),
            "import-chat",
            "--source",
            "auto",
            str(path),
        ]
    )
    assert result == 1
    assert json.loads(capsys.readouterr().out)["errors"] == 1


def test_explicit_local_backfill_only_changes_ai_history_window(tmp_path, monkeypatch):
    from context_collectors.ai_chat.collector import AIChatCollector, AIChatSyncReport

    seen = []

    def check(self, sink, checkpoints):
        seen.append(self.since_days)
        report = AIChatSyncReport(collector="ai_chat", source="ai_chat")
        report.gap("codex", "pending_tail")
        return report

    monkeypatch.setattr(AIChatCollector, "sync", check)
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))
    for extra in [{}, {"all_ai_history": True}]:
        res = client.post("/api/channels/sync", json={"collector": "ai_chat", **extra})
        assert res.json()["report"]["has_gaps"]
    assert seen == [14.0, None]


def test_archive_pause_rejects_import_but_keeps_owner_comparison(owner, tmp_path, capsys):
    from context_collectors.cli import main

    path = tmp_path / "archive.json"
    path.write_bytes(archive())
    (tmp_path / "privacy_pause.json").write_text('{"paused":true}')
    assert owner.post(BASE + "archive/coverage", headers=FILE, content=path.read_bytes()).is_success
    assert owner.post(BASE + "archive", headers=FILE, content=path.read_bytes()).status_code == 423
    assert main(["--data-dir", str(tmp_path), "import-chat", "--source", "auto", str(path)]) == 1
    assert json.loads(capsys.readouterr().out)["errors"] == 1
    assert owner.get(BASE + "sessions").json()["total_turns"] == 0
