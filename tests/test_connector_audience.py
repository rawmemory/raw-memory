"""Upgrading a connector cannot resume an earlier user restriction."""

import json
import sys

import pytest

from context_eval.plugin_manager import PluginManager, build_sanitized_plugin_env


def test_restricted_connector_needs_explicit_resume(tmp_path):
    source = tmp_path / "source"
    plugin_id = "local.demo-source"
    PluginManager.scaffold_plugin(
        source, plugin_id=plugin_id, name="Demo", source_namespace="notes.demo",
    )
    manager = PluginManager(tmp_path / "hub")
    manager.install_from_local_dir(source)
    plugin = manager.get_plugin(plugin_id)
    assert plugin["default_device_bound"] and plugin["effective_privacy"] == "shareable"
    assert plugin["enabled"] and not plugin["capture_paused"]
    manager.set_plugin_privacy_override(plugin_id, "local_only")
    for state in [manager.get_plugin(plugin_id), manager.list_plugins_health_summary()[0]]:
        assert state["capture_paused"] and not state["enabled"]
    with pytest.raises(PermissionError):
        manager.run_action(plugin_id, "sync")
    with pytest.raises(ValueError):
        manager.set_enabled(plugin_id, True)
    assert manager.get_plugin_privacy_override(plugin_id) == "local_only"
    state = manager.set_enabled(plugin_id, True, resume_capture=True)
    assert state["enabled"] and not state["capture_paused"]
    assert manager.get_plugin_privacy_override(plugin_id) is None
    manifest = manager._load_manifest(source)
    cmd = manager._resolve_command_tokens(
        source, manifest, ["python3", "{plugin_dir}/scripts/bundled_sync.py"],
        workbench_url="http://127.0.0.1:8765",
    )
    assert cmd[0] == sys.executable


def test_capture_policy_is_owned_by_host(tmp_path):
    env = build_sanitized_plugin_env(
        data_dir=tmp_path, workbench_url="http://127.0.0.1:8765", plugin_dir=tmp_path,
        config_path=tmp_path / "demo.json", plugin_privacy="shareable", plugin_device_bound=True,
        extra={"RAW_MEMORY_PLUGIN_PRIVACY": "local_only", "RAW_MEMORY_PLUGIN_DEVICE_BOUND": "0"},
    )
    assert env["RAW_MEMORY_PLUGIN_PRIVACY"] == "shareable"
    assert env["RAW_MEMORY_PLUGIN_DEVICE_BOUND"] == "1"


def test_live_desktop_bridges_are_independent_in_legacy_catalog(tmp_path):
    manager = PluginManager(tmp_path / "hub")
    catalog = tmp_path / "catalog.json"
    original = {"plugins": [
        {"id": "sample-bridge", "ui_views": ["im_threads", "social_feed"]},
        {"id": "sample-export", "ui_views": ["im_threads"]},
        {"id": "desktop-reader", "separate_extension": True},
    ]}
    catalog.write_text(json.dumps(original))
    items = manager.fetch_registry_catalog(str(catalog))["plugins"]
    assert [item.get("separate_extension", False) for item in items] == [True, False, True]
    assert json.loads(catalog.read_text()) == original


def test_independent_install_requires_activation_and_upgrade_preserves_pause(tmp_path):
    source = tmp_path / "bridge"
    plugin_id = "sample-bridge"
    PluginManager.scaffold_plugin(
        source, plugin_id=plugin_id, name="Bridge", source_namespace="im.bridge",
    )
    path = source / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["ui_views"] = ["im_threads", "social_feed"]
    path.write_text(json.dumps(manifest))
    manager = PluginManager(tmp_path / "hub")
    manager.install_from_local_dir(source)
    plugin = manager.get_plugin(plugin_id)
    assert plugin["separate_extension"] and not plugin["enabled"]
    with pytest.raises(PermissionError):
        manager.run_action(plugin_id, "sync_once")
    assert manager.set_enabled(plugin_id, True)["enabled"]
    assert not manager.set_enabled(plugin_id, False)["enabled"]
    manifest["version"] = "0.1.1"
    path.write_text(json.dumps(manifest))
    manager.install_from_local_dir(source)
    assert not manager.get_plugin(plugin_id)["enabled"]
