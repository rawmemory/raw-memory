"""Wave 3P-0 P0 live regression tests for legacy v0.4.x chat connector manifests.

Commit 0059dbf narrowed `_is_legacy_safe_config_file()` to `schema_version == 1`,
which quarantined live published `rawmemory-connector-wechat v0.4.5` manifests
(`schema_version=2`, `icon="chat"`, `ui_views=["im_threads", ...]`,
`config_file="inbox/chat/chat_allowlist.json"`) into `broken_plugins`.

To preserve core platform neutrality (`test_engineering_guards.py` forbids
vendor brand names in `plugin_manager.py`), `_is_legacy_safe_config_file()`
allows `inbox/chat/chat_allowlist.json` for `schema_version == 1` and strictly
for pre-0.4.7 `schema_version == 2` chat connectors (`icon == "chat"`,
`"im_threads" in ui_views`, `0.4.0 <= version < 0.4.7`).

These tests prove:
1. Exact `rawmemory-connector-wechat` v0.4.2–v0.4.6 (`schema_version=2`,
   `config_file="inbox/chat/chat_allowlist.json"`) loads cleanly with
   `broken_plugins == []`, resolves/reads/writes config cleanly, validates cleanly,
   and still rejects symlinks.
2. Unrelated `schema_version=2` plugins (e.g. `rawmemory-connector-evil`,
   `rawmemory-connector-obsidian`, `rawmemory-connector-github`, non-chat views,
   or any `v0.4.7+` / `v1.0.0+` / unversioned plugin) trying
   `config_file="inbox/chat/chat_allowlist.json"` still fail closed everywhere.
3. `rawmemory-connector-wechat` trying any non-allowlisted path (`inbox/other.json`,
   `../evil.json`, `/etc/passwd`, etc.) still fails closed everywhere.
4. Canonical `rawmemory-connector-wechat` v0.4.7 (`schema_version=2`,
   `config_file="plugin_configs/rawmemory-connector-wechat.json"`) loads cleanly
   and upgrades cleanly from v0.4.5.
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from context_eval.plugin_manager import ConnectorManifest, PluginManager


def _wechat_manifest(
    *,
    plugin_id: str = "rawmemory-connector-wechat",
    version: str = "0.4.5",
    schema_version: int = 2,
    config_file: str = "inbox/chat/chat_allowlist.json",
    source_namespace: str = "wechat",
    icon: str = "chat",
    ui_views: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "id": plugin_id,
        "name": "微信连接器 (社区插件)",
        "version": version,
        "author": "BENZEMA216 (Community)",
        "license": "MIT",
        "source_namespace": source_namespace,
        "icon": icon,
        "default_privacy": "shareable",
        "consumption_mode": "narrative",
        "ui_views": (
            list(ui_views)
            if ui_views is not None
            else ["im_threads", "social_feed", "article_reader", "other_feeds"]
        ),
        "capabilities": ["paste_import", "archive_import", "session_merge", "live_daemon"],
        "platforms": ["darwin"],
        "config_file": config_file,
        "settings_schema": [
            {
                "key": "ambient_ocr_enabled",
                "type": "boolean",
                "label": "屏幕实时识别",
                "default": True,
            }
        ],
    }


def _make_plugin_zip(manifest: dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
        zf.writestr("scripts/sync_inbox.py", "print('ok')\n")
    return buf.getvalue()


@pytest.mark.parametrize("legacy_ver", ["0.4.0", "0.4.2", "0.4.3", "0.4.5", "0.4.6"])
def test_w3p0_wechat_v04x_schema_v2_legacy_allowlist_loads_cleanly(
    tmp_path: Path,
    legacy_ver: str,
) -> None:
    payload = _wechat_manifest(
        plugin_id="rawmemory-connector-wechat",
        version=legacy_ver,
        schema_version=2,
        config_file="inbox/chat/chat_allowlist.json",
    )

    # 1. Manifest validation succeeds
    m = ConnectorManifest.model_validate(payload)
    assert m.id == "rawmemory-connector-wechat"
    assert m.version == legacy_ver
    assert m.schema_version == 2
    assert m.config_file == "inbox/chat/chat_allowlist.json"

    # 2. Installed plugin on disk loads cleanly into active plugins (broken_plugins == [])
    hub_dir = tmp_path / f"hub_{legacy_ver}"
    pdir = hub_dir / "plugins" / "rawmemory-connector-wechat"
    pdir.mkdir(parents=True)
    (pdir / "manifest.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    pm = PluginManager(hub_dir)
    detailed = pm.list_plugins_detailed()
    assert detailed["broken_plugins"] == []
    assert [p["id"] for p in detailed["plugins"]] == ["rawmemory-connector-wechat"]
    assert detailed["plugins"][0]["version"] == legacy_ver
    assert detailed["plugins"][0]["config_path"] == str(hub_dir / "inbox" / "chat" / "chat_allowlist.json")

    health_summary = pm.list_plugins_health_summary()
    assert [p["id"] for p in health_summary] == ["rawmemory-connector-wechat"]

    # 3. validate_plugin_dir, resolve_config_path, and config roundtrip all succeed
    validation = PluginManager.validate_plugin_dir(pdir)
    assert validation["ok"] is True, validation["errors"]

    resolved = pm.resolve_config_path(m)
    assert resolved == hub_dir / "inbox" / "chat" / "chat_allowlist.json"
    pm.save_config("rawmemory-connector-wechat", {"allow_sessions": ["wx-room-1"]})
    cfg = pm.get_config("rawmemory-connector-wechat")
    assert cfg["allow_sessions"] == ["wx-room-1"]
    assert cfg["ambient_ocr_enabled"] is True

    # 4. install_from_zip_bytes works consistently for legacy v0.4.x archive
    pm2 = PluginManager(tmp_path / f"zip_install_{legacy_ver}")
    installed = pm2.install_from_zip_bytes(_make_plugin_zip(payload))
    assert installed["id"] == "rawmemory-connector-wechat"
    assert installed["version"] == legacy_ver
    assert pm2.list_plugins_detailed()["broken_plugins"] == []


def test_w3p0_wechat_v045_legacy_allowlist_still_rejects_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside_secret.json"
    outside.write_text('{"secret": true}', encoding="utf-8")

    data_dir = tmp_path / "data"
    (data_dir / "inbox" / "chat").mkdir(parents=True)
    (data_dir / "inbox" / "chat" / "chat_allowlist.json").symlink_to(outside)

    pm = PluginManager(data_dir)
    m = ConnectorManifest.model_validate(_wechat_manifest())
    with pytest.raises(ValueError, match="Unsafe symlink"):
        pm.resolve_config_path(m)

    data_dir2 = tmp_path / "data2"
    (data_dir2 / "inbox").mkdir(parents=True)
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (data_dir2 / "inbox" / "chat").symlink_to(outside_dir)

    pm2 = PluginManager(data_dir2)
    with pytest.raises(ValueError, match="Unsafe symlink"):
        pm2.resolve_config_path(m)


@pytest.mark.parametrize(
    ("other_id", "other_ns", "version", "icon", "ui_views"),
    [
        ("rawmemory-connector-evil", "social.evil", "1.0.0", "plug", ["raw_stream"]),
        ("rawmemory-connector-evil", "social.evil", "0.4.5", "plug", ["raw_stream"]),
        ("rawmemory-connector-obsidian", "notes.obsidian", "0.3.1", "doc", ["article_reader"]),
        ("rawmemory-connector-obsidian", "notes.obsidian", "0.4.5", "doc", ["article_reader"]),
        ("rawmemory-connector-github", "dev.github", "0.4.5", "code", ["raw_stream"]),
        ("rawmemory-connector-chat-no-im", "chat.other", "0.4.5", "chat", ["raw_stream"]),
        ("rawmemory-connector-wechat", "wechat", "0.4.7", "chat", ["im_threads"]),
        ("rawmemory-connector-wechat", "wechat", "0.4.7rc1", "chat", ["im_threads"]),
        ("rawmemory-connector-wechat", "wechat", "1.0.0", "chat", ["im_threads"]),
        ("rawmemory-connector-wechat", "wechat", "0.1.0", "chat", ["im_threads"]),
        ("rawmemory-connector-wechat", "wechat", "0.3.9", "chat", ["im_threads"]),
        ("rawmemory-connector-wechat", "wechat", "1!0.4.5", "chat", ["im_threads"]),
        ("rawmemory-connector-wechat", "wechat", "not-a-semver", "chat", ["im_threads"]),
    ],
)
def test_w3p0_unrelated_or_post_047_v2_plugins_trying_legacy_allowlist_still_fail_closed(
    tmp_path: Path,
    other_id: str,
    other_ns: str,
    version: str,
    icon: str,
    ui_views: list[str],
) -> None:
    bad_payload = _wechat_manifest(
        plugin_id=other_id,
        version=version,
        schema_version=2,
        config_file="inbox/chat/chat_allowlist.json",
        source_namespace=other_ns,
        icon=icon,
        ui_views=ui_views,
    )

    # 1. ConnectorManifest rejects
    with pytest.raises(ValidationError, match="plugin_configs/"):
        ConnectorManifest.model_validate(bad_payload)

    # 2. Defense-in-depth: resolve_config_path rejects even if validation was bypassed
    slug = f"{other_id}_{version.replace('!', '_')}"
    pm = PluginManager(tmp_path / f"hub_{slug}")
    constructed = ConnectorManifest.model_construct(
        schema_version=2,
        id=other_id,
        name="Rejected V2",
        version=version,
        source_namespace=other_ns,
        icon=icon,
        ui_views=ui_views,
        config_file="inbox/chat/chat_allowlist.json",
    )
    with pytest.raises(ValueError, match="plugin_configs/"):
        pm.resolve_config_path(constructed)

    # 3. validate_plugin_dir rejects
    pdir = tmp_path / f"dir_{slug}"
    pdir.mkdir()
    (pdir / "manifest.json").write_text(json.dumps(bad_payload, ensure_ascii=False), encoding="utf-8")
    assert PluginManager.validate_plugin_dir(pdir)["ok"] is False

    # 4. install_from_zip_bytes rejects
    with pytest.raises(ValidationError, match="plugin_configs/"):
        pm.install_from_zip_bytes(_make_plugin_zip(bad_payload))

    # 5. If placed directly on disk, list_plugins_detailed quarantines it in broken_plugins
    disk_dir = pm.plugins_dir / other_id
    disk_dir.mkdir(parents=True)
    (disk_dir / "manifest.json").write_text(json.dumps(bad_payload, ensure_ascii=False), encoding="utf-8")
    detailed = pm.list_plugins_detailed()
    assert detailed["plugins"] == []
    assert len(detailed["broken_plugins"]) == 1
    assert detailed["broken_plugins"][0]["id"] == other_id


@pytest.mark.parametrize(
    "bad_path",
    [
        "inbox/other.json",
        "inbox/chat/other.json",
        "inbox/chat/chat_allowlist.json/extra",
        "./inbox/chat/chat_allowlist.json",
        "inbox//chat/chat_allowlist.json",
        "inbox\\chat\\chat_allowlist.json",
        "inbox/chat/../chat/chat_allowlist.json",
        "../evil.json",
        "../inbox/chat/chat_allowlist.json",
        "plugin_configs/../inbox/chat/chat_allowlist.json",
        "/etc/passwd",
        "browser_config.json",
        "privacy_pause.json",
    ],
)
def test_w3p0_wechat_v045_rejects_any_non_allowlisted_or_traversal_path(
    tmp_path: Path,
    bad_path: str,
) -> None:
    bad_payload = _wechat_manifest(
        plugin_id="rawmemory-connector-wechat",
        version="0.4.5",
        schema_version=2,
        config_file=bad_path,
    )

    with pytest.raises(ValidationError):
        ConnectorManifest.model_validate(bad_payload)

    pm = PluginManager(tmp_path)
    constructed = ConnectorManifest.model_construct(
        schema_version=2,
        id="rawmemory-connector-wechat",
        name="WeChat",
        version="0.4.5",
        source_namespace="wechat",
        icon="chat",
        ui_views=["im_threads"],
        config_file=bad_path,
    )
    with pytest.raises(ValueError):
        pm.resolve_config_path(constructed)

    pdir = tmp_path / "bad_dir"
    pdir.mkdir(exist_ok=True)
    (pdir / "manifest.json").write_text(json.dumps(bad_payload, ensure_ascii=False), encoding="utf-8")
    assert PluginManager.validate_plugin_dir(pdir)["ok"] is False


def test_w3p0_canonical_wechat_v047_loads_and_upgrades_cleanly(tmp_path: Path) -> None:
    v045 = _wechat_manifest(
        plugin_id="rawmemory-connector-wechat",
        version="0.4.5",
        schema_version=2,
        config_file="inbox/chat/chat_allowlist.json",
    )
    v047 = _wechat_manifest(
        plugin_id="rawmemory-connector-wechat",
        version="0.4.7",
        schema_version=2,
        config_file="plugin_configs/rawmemory-connector-wechat.json",
    )

    m_v047 = ConnectorManifest.model_validate(v047)
    assert m_v047.config_file == "plugin_configs/rawmemory-connector-wechat.json"

    pm = PluginManager(tmp_path)
    assert pm.resolve_config_path(m_v047) == tmp_path / "plugin_configs" / "rawmemory-connector-wechat.json"

    # Install v0.4.5 -> verify clean load -> upgrade in-place to v0.4.7 -> verify clean load
    pm.install_from_zip_bytes(_make_plugin_zip(v045))
    assert pm.list_plugins_detailed()["broken_plugins"] == []

    upgraded = pm.install_from_zip_bytes(_make_plugin_zip(v047))
    assert upgraded["id"] == "rawmemory-connector-wechat"
    assert upgraded["version"] == "0.4.7"
    assert upgraded["config_path"] == str(tmp_path / "plugin_configs" / "rawmemory-connector-wechat.json")

    detailed = pm.list_plugins_detailed()
    assert detailed["broken_plugins"] == []
    assert len(detailed["plugins"]) == 1
    assert detailed["plugins"][0]["version"] == "0.4.7"

    v047_dir = tmp_path / "v047_dir"
    v047_dir.mkdir()
    (v047_dir / "manifest.json").write_text(json.dumps(v047, ensure_ascii=False), encoding="utf-8")
    assert PluginManager.validate_plugin_dir(v047_dir)["ok"] is True


def test_w3p0_schema_v1_default_and_explicit_remain_allowed() -> None:
    # Explicit schema_version=1
    m_v1 = ConnectorManifest.model_validate(
        _wechat_manifest(
            plugin_id="legacy-v1-chat",
            version="0.1.0",
            schema_version=1,
            source_namespace="chat.legacy",
            icon="plug",
            ui_views=["raw_stream"],
        )
    )
    assert m_v1.config_file == "inbox/chat/chat_allowlist.json"

    # Omitted schema_version defaults to 1
    omitted = _wechat_manifest(
        plugin_id="legacy-v1-default",
        version="0.1.0",
        schema_version=1,
        source_namespace="chat.legacy",
        icon="plug",
        ui_views=["raw_stream"],
    )
    omitted.pop("schema_version")
    m_default = ConnectorManifest.model_validate(omitted)
    assert m_default.schema_version == 1
    assert m_default.config_file == "inbox/chat/chat_allowlist.json"
