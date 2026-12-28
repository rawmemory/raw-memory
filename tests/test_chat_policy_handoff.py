"""Do not publish default connector settings over an unresolved shared chat policy."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from context_eval.plugin_manager import PendingChatMigration, PluginManager
from context_eval.workbench import create_workbench_app

PID = "demo-chat-companion"
CANONICAL = f"plugin_configs/{PID}.json"
OLD = "inbox/chat/chat_allowlist.json"


def install(root, *, chat=True):
    directory = root / "plugins" / PID
    directory.mkdir(parents=True)
    manifest = {
        "schema_version": 2,
        "id": PID,
        "name": "Demo companion",
        "version": "0.4.7",
        "source_namespace": "demo.chat",
        "config_file": CANONICAL,
        "icon": "chat" if chat else "plug",
        "capabilities": ["live_daemon"] if chat else [],
        "ui_views": ["im_threads"] if chat else ["raw_stream"],
        "settings_schema": [
            {"key": "enabled_auto_sync", "type": "boolean", "label": "Sync", "default": True}
        ],
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return PluginManager(root)


def test_host_waits_for_connector_before_first_settings_save(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    monkeypatch.setenv("RAWMEMORY_UPDATE_CHECK_DISABLED", "1")
    root = tmp_path / "data"
    manager = install(root)
    old, new = root / OLD, root / CANONICAL
    old.parent.mkdir(parents=True)
    policy = {
        "ambient_exclude_titles": ["Sample room"],
        "session_tiers": {"example": "local_only"},
        "allow_sessions": ["another"],
    }
    old.write_text(json.dumps(policy))
    before = old.read_bytes()
    endpoint = f"/api/plugins/{PID}/config"
    app = create_workbench_app(root, enable_plugin_scheduler=False, allow_collector_probes=False)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        info = manager.list_plugins_detailed()["plugins"][0]
        assert info["config_migration_pending"] and info["config"] == {}
        changes = {"config": {"enabled_auto_sync": False}}
        for r in (client.get(endpoint), client.post(endpoint, json=changes)):
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "pending_chat_migration"
            assert "Sample room" not in r.text
        assert old.read_bytes() == before and not new.exists()
        # Only the original connector is entitled to migrate its policy.
        new.parent.mkdir(exist_ok=True)
        new.write_bytes(before)
        assert client.post(endpoint, json=changes).status_code == 200
        assert json.loads(new.read_text()) == {**policy, "enabled_auto_sync": False}
        assert not manager.list_plugins_detailed()["plugins"][0]["config_migration_pending"]
        assert old.read_bytes() == before


@pytest.mark.parametrize("unsafe", ["symlink", "malformed", "directory"])
def test_unknown_shared_policy_never_adopted(tmp_path, unsafe):
    manager = install(tmp_path)
    old = tmp_path / OLD
    old.parent.mkdir(parents=True)
    if unsafe == "symlink":
        old.symlink_to(tmp_path / "missing")
    elif unsafe == "directory":
        old.mkdir()
    else:
        old.write_text("{")
    with pytest.raises(PendingChatMigration):
        manager.save_config(PID, {"enabled_auto_sync": False})
    assert not (tmp_path / CANONICAL).exists()


@pytest.mark.parametrize("chat", [True, False])
def test_fresh_or_unrelated_connector_can_save(tmp_path, chat):
    manager = install(tmp_path, chat=chat)
    if not chat:
        old = tmp_path / OLD
        old.parent.mkdir(parents=True)
        old.write_text("{}")
    manager.save_config(PID, {"enabled_auto_sync": False})
    assert not json.loads((tmp_path / CANONICAL).read_text())["enabled_auto_sync"]
