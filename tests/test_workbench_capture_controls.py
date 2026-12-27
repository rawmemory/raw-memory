"""Workbench capture controls use synthetic records and never probe local applications."""

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval import workbench_channels_vault as channels
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


@pytest.fixture
def wb(tmp_path):
    store = HubStore(tmp_path)
    ms = MarkdownMemoryStore(tmp_path / "memory")
    ms.reindex_toc()
    app = FastAPI()
    app.include_router(channels.build_channels_and_vault_router(tmp_path, store, allow_collector_probes=False))
    try:
        with TestClient(app) as client:
            yield client, store, ms
    finally:
        store.close()


def seed(store, key, *, source="im.synthetic", sid="team", restricted=True):
    return store.ingest_event(RawEventIn(
        source=source, kind="message", t_start=now_ms() - 5000, actor="self",
        content={"title": "Test room", "text": f"Original record {key}."},
        context={"session_id": sid, "session_name": "Test room"}, project="original",
        privacy=Privacy(tier="local_only" if restricted else "shareable", locked=restricted),
        provenance=Provenance(connector="demo", source_id=key),
    ))["event"]["id"]


def mock_policy(monkeypatch, state):
    def save(_path: Path, changes: dict):
        state.clear()
        state.update(changes)
        return dict(state)

    monkeypatch.setattr(channels, "load_chat_allowlist", lambda _: dict(state))
    monkeypatch.setattr(channels, "save_chat_allowlist", save)


def test_legacy_exclusions_affect_future_capture_only(wb, monkeypatch):
    client, store, _ = wb
    ids = [seed(store, "private"), seed(store, "ordinary", restricted=False)]
    before = [store.get_raw(key, agent=False) for key in ids]
    state = {"exclude_sessions": ["Direct"], "session_tiers": {"team": "local_only", "other": "redacted"},
             "project_map": {"team": "original"}}
    mock_policy(monkeypatch, state)
    body = {"source": "im.synthetic", "session_id": "team"}
    path = "/api/channels/chat/exclusion"
    assert client.post(path, json={**body, "excluded": "false"}).status_code == 422
    assert client.post(path, json={**body, "excluded": False, "allow": True}).status_code == 422
    assert client.post(path, json={**body, "excluded": False}).status_code == 200
    assert state["exclude_sessions"] == ["Direct"]
    assert state["session_tiers"] == {"other": "redacted"}
    assert client.post(path, json={**body, "excluded": True}).status_code == 200
    assert state["exclude_sessions"] == ["Direct", "team"]
    assert client.post("/api/channels/chat/config", json={"ocr_capture_all": True}).status_code == 200
    assert state["ocr_capture_all"] is True
    assert state["project_map"] == {"team": "original"}
    assert state["exclude_sessions"] == ["Direct", "team"]
    assert [store.get_raw(key, agent=False) for key in ids] == before
    assert client.delete("/api/channels/chat/session/team?source=im.synthetic").json()["deleted_messages"] == 2
    assert state["exclude_sessions"] == ["Direct", "team"]


def test_corrupt_exclusion_policy_does_not_reset_or_prevent_withdrawal(wb, monkeypatch):
    client, store, _ = wb
    seed(store, "old")
    state = {"config_error": True, "project_map": {"team": "before"}}
    mock_policy(monkeypatch, state)
    for route, body in [
        ("project", {"source": "im.synthetic", "session_ids": ["team"], "project": "other"}),
        ("exclusion", {"session_id": "team", "excluded": False}),
        ("config", {"self_names": ["Owner"]}), ("paste", {"text": "test"}),
        ("upload", {"filename": "export.txt", "content": "test"}),
        ("merge", {"source_session_id": "team", "target_session_id": "other"}),
    ]:
        assert client.post(f"/api/channels/chat/{route}", json=body).status_code == 503
    assert client.delete("/api/channels/chat/session/team?source=im.synthetic").json()["deleted_messages"] == 1
    assert state == {"config_error": True, "project_map": {"team": "before"}}


def test_batch_assignment_is_atomic_on_missing_session(wb, monkeypatch):
    client, store, _ = wb
    key = seed(store, "first")
    before = store.get_raw(key, agent=False)
    state = {"exclude_sessions": [], "session_tiers": {"team": "local_only"}}
    mock_policy(monkeypatch, state)
    body = {"source": "im.synthetic", "session_ids": ["team", "absent"], "project": "changed"}
    assert client.post("/api/channels/chat/project", json=body).status_code == 404
    assert store.get_raw(key, agent=False) == before
    assert "project_map" not in state


def test_resume_only_with_explicit_action_and_no_old_override(wb, monkeypatch):
    client, store, _ = wb
    key = seed(store, "before")
    original = store.get_raw(key, agent=False)
    calls = []

    def set_enabled(_manager, plugin_id, enabled, *, resume_capture=False):
        calls.append((plugin_id, enabled, resume_capture))
        return {"enabled": enabled}

    monkeypatch.setattr(channels.PluginManager, "set_enabled", set_enabled)
    path = "/api/plugins/demo/enable"
    assert client.post(path, json={"enabled": False, "resume_capture": True}).status_code == 422
    assert client.post(path, json={"enabled": True, "resume_capture": "true"}).status_code == 422
    assert client.post(path, json={"enabled": False}).status_code == 200
    assert client.post(path, json={"enabled": True, "resume_capture": True}).status_code == 200
    assert calls == [("demo", False, False), ("demo", True, True)]
    for field in ("default_privacy_tier", "privacy_mode", "session_tiers"):
        assert client.post("/api/plugins/demo/config", json={"config": {field: "shareable"}}).status_code == 410
    assert client.post("/api/channels/builtin-modules", json={
        "source": "browser", "privacy_tier": "shareable", "enabled": True,
    }).status_code == 410
    assert store.get_raw(key, agent=False) == original
