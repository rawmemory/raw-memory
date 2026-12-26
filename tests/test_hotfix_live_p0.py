"""Regression tests for live P0 hotfix PR #111:
- P0-LIVE-1: `packaging` declared in runtime `[project].dependencies` so `raw-collectors` boots in clean non-dev wheels.
- P0-LIVE-2: Exact legacy chat allowlist path `inbox/chat/chat_allowlist.json` allowed while keeping strict sandbox/symlink checks.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from context_eval.plugin_manager import ConnectorManifest, PluginManager

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _manifest_payload(config_file: str, *, plugin_id: str = "legacy-chat-connector") -> dict:
    return {
        "schema_version": 1,
        "id": plugin_id,
        "name": "Legacy Chat Connector",
        "version": "0.4.6",
        "source_namespace": "chat.legacy",
        "entry": "connector.py",
        "config_file": config_file,
    }


def test_p0_live_1_packaging_declared_in_runtime_dependencies_and_service_imports() -> None:
    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert any(
        d.strip().lower().startswith("packaging") for d in deps
    ), f"'packaging' must be declared in [project].dependencies (got {deps!r})"

    import context_collectors.service as svc

    assert hasattr(svc, "Version")
    assert hasattr(svc, "InvalidVersion")
    assert svc.Version("0.5.0b10") > svc.Version("0.5.0b9")


def test_p0_live_2_legacy_chat_allowlist_config_file_allowed_and_loads_cleanly(tmp_path: Path) -> None:
    # 1. Manifest accepts exact legacy path
    m = ConnectorManifest.model_validate(_manifest_payload("inbox/chat/chat_allowlist.json"))
    assert m.config_file == "inbox/chat/chat_allowlist.json"

    # 2. Installed plugin using legacy path loads cleanly (NOT quarantined into broken_plugins)
    pdir = tmp_path / "plugins" / "legacy-chat-connector"
    pdir.mkdir(parents=True)
    (pdir / "manifest.json").write_text(
        json.dumps(_manifest_payload("inbox/chat/chat_allowlist.json")),
        encoding="utf-8",
    )
    (pdir / "connector.py").write_text("print('ok')\n", encoding="utf-8")

    pm = PluginManager(tmp_path)
    detailed = pm.list_plugins_detailed()
    assert any(p["id"] == "legacy-chat-connector" for p in detailed["plugins"])
    assert detailed["broken_plugins"] == []

    # Authoring/install validator also accepts exact legacy path
    validation = PluginManager.validate_plugin_dir(pdir)
    assert validation["ok"] is True, validation["errors"]

    # 3. Config path resolves inside data_dir and supports save/read roundtrip
    resolved = pm.resolve_config_path(m)
    assert resolved == tmp_path / "inbox" / "chat" / "chat_allowlist.json"
    pm.save_config("legacy-chat-connector", {"allow_sessions": ["room-1"]})
    assert pm.get_config("legacy-chat-connector") == {"allow_sessions": ["room-1"]}


@pytest.mark.parametrize(
    "bad_path",
    [
        "inbox/chat/../secret.json",
        "inbox/other.json",
        "inbox/chat/other.json",
        "inbox/chat/chat_allowlist.json/extra",
        "./inbox/chat/chat_allowlist.json",
        "inbox\\chat\\chat_allowlist.json",
        "/etc/passwd",
        "browser_config.json",
        "privacy_pause.json",
        "../inbox/chat/chat_allowlist.json",
        "plugin_configs/../inbox/chat/chat_allowlist.json",
    ],
)
def test_p0_live_2_config_file_still_rejects_traversal_and_non_allowlisted_paths(
    tmp_path: Path,
    bad_path: str,
) -> None:
    with pytest.raises(ValidationError):
        ConnectorManifest.model_validate(_manifest_payload(bad_path))

    # Defense-in-depth: resolve_config_path also rejects even if model validation were bypassed
    pm = PluginManager(tmp_path)
    m = ConnectorManifest.model_construct(
        id="evil-plugin",
        name="Evil",
        version="0.1.0",
        source_namespace="evil.test",
        entry="connector.py",
        config_file=bad_path,
    )
    with pytest.raises(ValueError):
        pm.resolve_config_path(m)


def test_p0_live_2_legacy_chat_allowlist_rejects_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.json"
    outside.write_text('{"secret": true}', encoding="utf-8")

    data_dir = tmp_path / "data"
    (data_dir / "inbox" / "chat").mkdir(parents=True)
    (data_dir / "inbox" / "chat" / "chat_allowlist.json").symlink_to(outside)

    pm = PluginManager(data_dir)
    m = ConnectorManifest.model_validate(_manifest_payload("inbox/chat/chat_allowlist.json"))
    with pytest.raises(ValueError, match="Unsafe symlink"):
        pm.resolve_config_path(m)

    # Also reject symlinked parent directory
    data_dir2 = tmp_path / "data2"
    (data_dir2 / "inbox").mkdir(parents=True)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (data_dir2 / "inbox" / "chat").symlink_to(outside_dir)
    pm2 = PluginManager(data_dir2)
    with pytest.raises(ValueError, match="Unsafe symlink"):
        pm2.resolve_config_path(m)


def test_ui_p0_1_mobile_memory_topbar_column_no_wrap() -> None:
    css = (
        _REPO_ROOT
        / "packages"
        / "eval"
        / "src"
        / "context_eval"
        / "workbench_assets"
        / "workbench.css"
    ).read_text(encoding="utf-8")
    # Several independent views use this breakpoint. Inspect the memory rules.
    blocks = re.findall(r"@media\s*\(max-width:\s*720px\)\s*\{((?:[^{}]|\{[^{}]*\})*)\}", css)
    block = next((section for section in blocks if ".mv2-header-inner" in section), None)
    assert block, "Missing @media (max-width: 720px) mobile Memory topbar block"

    inner_m = re.search(r"\.mv2-header-inner\s*\{([^}]*)\}", block)
    assert inner_m, "Missing .mv2-header-inner rule inside @media (max-width: 720px)"
    assert "flex-direction: column" in inner_m.group(1)
    assert "flex-wrap: nowrap" in inner_m.group(1)

    right_m = re.search(r"\.mv2-header-r\s*\{([^}]*)\}", block)
    assert right_m, "Missing .mv2-header-r rule inside @media (max-width: 720px)"
    assert "flex: 0 0 auto" in right_m.group(1)
    assert "flex: 1 1 100%" not in right_m.group(1)
