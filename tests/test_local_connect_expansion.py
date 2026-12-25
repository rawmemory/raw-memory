"""Tests for REC-213 Local Multi-Agent Expansion, Connect Router Wiring & Pulse Telemetry."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fastapi import APIRouter
from fastapi.testclient import TestClient

from context_eval import workbench as wb_mod
from context_eval import workbench_channels_vault as wcv
from context_eval.agent_connect import (
    DEFAULT_AGENT_CLIENTS,
    DEFAULT_SCOPE_SUMMARY,
    RULE_START_MARK,
    SKILL_NAMES,
    get_agents_connect_status,
    install_agent_mcp,
    install_all_detected_agents,
    uninstall_agent_mcp,
)
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore


def test_registry_has_11_clients_with_clean_detection_and_scope_summary(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_reg"
    fake_home = tmp_path / "empty_home"
    fake_home.mkdir()
    HubStore(hub_dir).close()

    ids = [spec.id for spec in DEFAULT_AGENT_CLIENTS]
    assert len(ids) == 11
    assert set(ids) == {
        "antigravity",
        "claude_code",
        "codex",
        "cursor",
        "windsurf",
        "claude_desktop",
        "gemini_cli",
        "opencode",
        "zed",
        "workbuddy",
        "deepseek_harness",
    }

    st = get_agents_connect_status(hub_dir, home_dir=fake_home)
    assert st["total_count"] == 11
    assert st["detected_count"] == 0
    assert st["connected_count"] == 0
    assert st["connected_names"] == []
    for client in st["clients"]:
        assert client["detected"] is False
        assert client["connected"] is False
        assert client["needs_upgrade"] is False
        assert client["scope_summary"] == DEFAULT_SCOPE_SUMMARY
        assert set(client["layers"].keys()) == {"mcp", "rule", "skills", "hook"}

    # Antigravity alone under ~/.gemini/antigravity MUST NOT falsely mark gemini_cli as detected
    agy_cfg = fake_home / ".gemini" / "antigravity" / "mcp_config.json"
    agy_cfg.parent.mkdir(parents=True, exist_ok=True)
    agy_cfg.write_text("{}", encoding="utf-8")
    (fake_home / ".gemini" / "GEMINI.md").write_text("# Antigravity user rule\n", encoding="utf-8")

    st_agy = {c["id"]: c for c in get_agents_connect_status(hub_dir, home_dir=fake_home)["clients"]}
    assert st_agy["antigravity"]["detected"] is True
    assert st_agy["gemini_cli"]["detected"] is False


def test_gemini_cli_atomic_install_status_and_uninstall(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_gemini"
    fake_home = tmp_path / "home_gemini"
    HubStore(hub_dir).close()

    settings_path = fake_home / ".gemini" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(
            {
                "theme": "Default",
                "security": {"auth": {"selectedType": "oauth-personal"}},
                "mcpServers": {"keep-gemini-mcp": {"command": "echo", "args": ["hi"]}},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    rule_path = fake_home / ".gemini" / "GEMINI.md"
    rule_path.write_text("# Personal Gemini Rule\nKeep answers concise.\n", encoding="utf-8")

    before = {c["id"]: c for c in get_agents_connect_status(hub_dir, home_dir=fake_home)["clients"]}
    assert before["gemini_cli"]["detected"] is True
    assert before["gemini_cli"]["connected"] is False
    assert before["gemini_cli"]["needs_upgrade"] is False

    # 1. Default lightweight CLI install: single `raw-memory` skill only, ZERO changes to settings.json / GEMINI.md!
    res_cli = install_agent_mcp("gemini_cli", data_dir=hub_dir, home_dir=fake_home)
    assert res_cli["ok"] is True
    assert res_cli["mode"] == "cli"
    assert res_cli["installed_layers"] == ["skills"]
    assert res_cli["client"]["connected"] is True
    assert res_cli["client"]["channel_mode"] == "cli"
    assert res_cli["client"]["token_bill"]["startup_tokens"] <= 80
    assert "raw-memory" not in json.loads(settings_path.read_text(encoding="utf-8"))["mcpServers"]
    assert RULE_START_MARK not in rule_path.read_text(encoding="utf-8")

    # 2. Explicit legacy 4-layer opt-in (`profile="compact"`) STILL works cleanly and preserves all user settings
    res = install_agent_mcp(
        "gemini_cli",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=True,
    )
    assert res["ok"] is True
    assert set(res["installed_layers"]) == {"mcp", "rule", "skills"}
    assert res["client"]["detected"] is True
    assert res["client"]["connected"] is True
    assert res["client"]["up_to_date"] is True
    assert res["client"]["needs_upgrade"] is False
    assert res["client"]["scope_summary"] == DEFAULT_SCOPE_SUMMARY
    assert res["client"]["rule_installed"] is True
    assert res["client"]["skills_installed"] is True
    assert res["client"]["skills_up_to_date"] is True

    # Backup + all existing settings preserved verbatim
    assert settings_path.with_name("settings.json.rawmemory.bak").is_file()
    merged = json.loads(settings_path.read_text(encoding="utf-8"))
    assert merged["theme"] == "Default"
    assert merged["security"] == {"auth": {"selectedType": "oauth-personal"}}
    assert merged["mcpServers"]["keep-gemini-mcp"] == {"command": "echo", "args": ["hi"]}
    rm_entry = merged["mcpServers"]["raw-memory"]
    assert rm_entry["args"][-2:] == ["--profile", "compact"]
    assert rm_entry["env"]["CONTEXT_HUB_DATA_DIR"] == str(hub_dir)

    # Rule preserved & idempotent, all 4 skills installed under .gemini/skills
    rule_text = rule_path.read_text(encoding="utf-8")
    assert "Keep answers concise." in rule_text
    assert rule_text.count(RULE_START_MARK) == 1
    for sname in SKILL_NAMES:
        assert (fake_home / ".gemini" / "skills" / sname / "SKILL.md").is_file()

    # Surgical uninstall removes ONLY raw-memory
    u_res = uninstall_agent_mcp("gemini_cli", data_dir=hub_dir, home_dir=fake_home)
    assert u_res["ok"] is True
    assert set(u_res["removed_layers"]) == {"mcp", "rule", "skills"}
    assert u_res["client"]["connected"] is False
    assert u_res["client"]["rule_installed"] is False
    assert u_res["client"]["skills_installed"] is False

    after = json.loads(settings_path.read_text(encoding="utf-8"))
    assert after["theme"] == "Default"
    assert after["security"] == {"auth": {"selectedType": "oauth-personal"}}
    assert "keep-gemini-mcp" in after["mcpServers"]
    assert "raw-memory" not in after["mcpServers"]
    rule_after = rule_path.read_text(encoding="utf-8")
    assert "Keep answers concise." in rule_after
    assert RULE_START_MARK not in rule_after
    for sname in SKILL_NAMES:
        assert not (fake_home / ".gemini" / "skills" / sname).exists()


def test_opencode_atomic_install_legacy_migration_and_uninstall(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_opencode"
    fake_home = tmp_path / "home_opencode"
    HubStore(hub_dir).close()

    cfg_path = fake_home / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    # Include JSONC comments, existing top-level keys, an unrelated MCP server, and a legacy mcpServers raw-memory entry
    cfg_path.write_text(
        """{
  // OpenCode user config
  "$schema": "https://opencode.ai/config.json",
  "model": "anthropic/claude-sonnet-4-5",
  "mcp": {
    "other-server": {
      "type": "local",
      "command": ["npx", "-y", "demo-mcp"],
      "enabled": true,
    },
  },
  "mcpServers": {
    "raw-memory": {
      "command": "/old/raw-memory",
      "args": ["mcp"],
    },
    "keep-legacy-other": {
      "command": "echo",
    },
  },
}
""",
        encoding="utf-8",
    )
    rule_path = fake_home / ".config" / "opencode" / "AGENTS.md"
    rule_path.write_text("# OpenCode Project Conventions\nPrefer small commits.\n", encoding="utf-8")

    # Legacy mcpServers entry should be detected as connected + needs_upgrade
    st_legacy = {c["id"]: c for c in get_agents_connect_status(hub_dir, home_dir=fake_home)["clients"]}
    assert st_legacy["opencode"]["detected"] is True
    assert st_legacy["opencode"]["connected"] is True
    assert st_legacy["opencode"]["up_to_date"] is False
    assert st_legacy["opencode"]["needs_upgrade"] is True

    # Explicit opt-in MCP install upgrades cleanly into OpenCode's native `mcp` schema and removes duplicate legacy raw-memory
    res = install_agent_mcp(
        "opencode",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=False,
    )
    assert res["ok"] is True
    assert set(res["installed_layers"]) == {"mcp", "rule"}
    assert res["client"]["connected"] is True
    assert res["client"]["up_to_date"] is True
    assert res["client"]["needs_upgrade"] is False
    assert res["client"]["rule_installed"] is True

    assert cfg_path.with_name("opencode.json.rawmemory.bak").is_file()
    parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["$schema"] == "https://opencode.ai/config.json"
    assert parsed["model"] == "anthropic/claude-sonnet-4-5"
    assert "other-server" in parsed["mcp"]
    assert "keep-legacy-other" in parsed["mcpServers"]
    assert "raw-memory" not in parsed["mcpServers"]

    rm = parsed["mcp"]["raw-memory"]
    assert rm["type"] == "local"
    assert rm["enabled"] is True
    assert isinstance(rm["command"], list) and len(rm["command"]) >= 3
    assert rm["command"][-2:] == ["--profile", "compact"]
    assert rm["environment"]["CONTEXT_HUB_DATA_DIR"] == str(hub_dir)
    assert "Prefer small commits." in rule_path.read_text(encoding="utf-8")
    assert RULE_START_MARK in rule_path.read_text(encoding="utf-8")

    # If user disables raw-memory in opencode.json, status reports connected=False
    parsed["mcp"]["raw-memory"]["enabled"] = False
    cfg_path.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
    st_disabled = {c["id"]: c for c in get_agents_connect_status(hub_dir, home_dir=fake_home)["clients"]}
    assert st_disabled["opencode"]["connected"] is False

    # Re-enable via explicit MCP install, then cleanly uninstall
    install_agent_mcp(
        "opencode",
        data_dir=hub_dir,
        home_dir=fake_home,
        profile="compact",
        install_rule=True,
        install_skills=False,
    )
    u_res = uninstall_agent_mcp("opencode", data_dir=hub_dir, home_dir=fake_home)
    assert u_res["ok"] is True
    assert set(u_res["removed_layers"]) == {"mcp", "rule"}
    assert u_res["client"]["connected"] is False
    assert u_res["client"]["rule_installed"] is False

    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "raw-memory" not in after["mcp"]
    assert "other-server" in after["mcp"]
    assert after["model"] == "anthropic/claude-sonnet-4-5"
    assert "Prefer small commits." in rule_path.read_text(encoding="utf-8")
    assert RULE_START_MARK not in rule_path.read_text(encoding="utf-8")


def test_zed_atomic_install_jsonc_preservation_and_uninstall(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_zed"
    fake_home = tmp_path / "home_zed"
    HubStore(hub_dir).close()

    cfg_path = fake_home / ".config" / "zed" / "settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        """{
  // Zed editor settings (JSONC with URL & trailing commas)
  "theme": "One Dark",
  "vim_mode": true,
  "docs_url": "https://zed.dev/docs", /* inline comment */
  "context_servers": {
    "keep-zed-ctx": {
      "command": {
        "path": "/usr/bin/env",
        "args": ["echo", "ok"],
      },
    },
  },
}
""",
        encoding="utf-8",
    )

    st0 = {c["id"]: c for c in get_agents_connect_status(hub_dir, home_dir=fake_home)["clients"]}
    assert st0["zed"]["detected"] is True
    assert st0["zed"]["connected"] is False

    res = install_agent_mcp("zed", data_dir=hub_dir, home_dir=fake_home)
    assert res["ok"] is True
    assert res["installed_layers"] == ["mcp"]
    assert res["client"]["detected"] is True
    assert res["client"]["connected"] is True
    assert res["client"]["up_to_date"] is True
    assert res["client"]["needs_upgrade"] is False
    assert res["client"]["scope_summary"] == "记忆读写 + 展开依据"

    assert cfg_path.with_name("settings.json.rawmemory.bak").is_file()
    parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert parsed["theme"] == "One Dark"
    assert parsed["vim_mode"] is True
    assert parsed["docs_url"] == "https://zed.dev/docs"
    assert "keep-zed-ctx" in parsed["context_servers"]

    rm = parsed["context_servers"]["raw-memory"]
    assert isinstance(rm["command"], dict)
    assert rm["command"]["path"]
    assert rm["command"]["args"][-2:] == ["--profile", "lite"]
    assert rm["command"]["env"]["CONTEXT_HUB_DATA_DIR"] == str(hub_dir)

    u_res = uninstall_agent_mcp("zed", data_dir=hub_dir, home_dir=fake_home)
    assert u_res["ok"] is True
    assert u_res["removed_layers"] == ["mcp"]
    assert u_res["client"]["connected"] is False

    after = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "raw-memory" not in after["context_servers"]
    assert "keep-zed-ctx" in after["context_servers"]
    assert after["theme"] == "One Dark"
    assert after["vim_mode"] is True


def test_install_all_detected_agents_selective_upgrade_and_idempotency(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_all"
    fake_home = tmp_path / "home_all"
    HubStore(hub_dir).close()

    # 1. gemini_cli: detected, NOT connected
    gem_cfg = fake_home / ".gemini" / "settings.json"
    gem_cfg.parent.mkdir(parents=True, exist_ok=True)
    gem_cfg.write_text(json.dumps({"theme": "Dark"}), encoding="utf-8")

    # 2. opencode: detected, connected with stale command -> needs_upgrade=True
    oc_cfg = fake_home / ".config" / "opencode" / "opencode.json"
    oc_cfg.parent.mkdir(parents=True, exist_ok=True)
    oc_cfg.write_text(
        json.dumps(
            {
                "mcp": {
                    "raw-memory": {
                        "type": "local",
                        "command": ["/stale/bin/raw-memory", "mcp"],
                        "enabled": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    # 3. zed: detected, ALREADY connected & up-to-date -> must be skipped
    install_agent_mcp("zed", data_dir=hub_dir, home_dir=fake_home)

    # First run: installs gemini_cli + upgrades opencode, skips zed, ignores undetected 6 clients
    r1 = install_all_detected_agents(hub_dir, home_dir=fake_home)
    assert r1["ok"] is True
    assert r1["installed_count"] == 2
    assert set(r1["installed_ids"]) == {"gemini_cli", "opencode"}
    assert r1["skipped_ids"] == ["zed"]
    assert r1["errors"] == []

    # Undetected clients were NOT touched
    assert not (fake_home / ".cursor" / "mcp.json").exists()
    assert not (fake_home / ".claude.json").exists()
    assert not (fake_home / ".codex" / "config.toml").exists()

    # Repeat run: 100% idempotent
    r2 = install_all_detected_agents(hub_dir, home_dir=fake_home)
    assert r2["ok"] is True
    assert r2["installed_count"] == 0
    assert r2["installed_ids"] == []
    assert set(r2["skipped_ids"]) == {"gemini_cli", "opencode", "zed"}
    assert r2["errors"] == []


def test_workbench_mounts_connect_router_gracefully(tmp_path: Path, monkeypatch) -> None:
    hub_dir = tmp_path / "hub_router"
    HubStore(hub_dir).close()

    # Case 1: standalone when workbench_connect is absent (build_connect_router=None)
    monkeypatch.setattr(wb_mod, "build_connect_router", None)
    app_standalone = create_workbench_app(hub_dir)
    c1 = TestClient(app_standalone)
    assert c1.get("/api/v2/health").status_code == 200

    # Case 2: automatically mounts router when build_connect_router is present
    captured_dirs: list[Path] = []

    def _fake_connect_router(data_dir: Path) -> APIRouter:
        captured_dirs.append(data_dir)
        router = APIRouter()

        @router.get("/api/v1/connect/ping")
        def _ping() -> dict[str, object]:
            return {"ok": True, "data_dir": str(data_dir)}

        return router

    monkeypatch.setattr(wb_mod, "build_connect_router", _fake_connect_router)
    app_mounted = create_workbench_app(hub_dir)
    c2 = TestClient(app_mounted)
    r = c2.get("/api/v1/connect/ping")
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert captured_dirs == [hub_dir]


def test_menubar_pulse_enriches_connected_names_and_remote_telemetry(
    tmp_path: Path, monkeypatch
) -> None:
    hub_dir = tmp_path / "hub_pulse"
    HubStore(hub_dir).close()

    # Stub 8 connected local clients so we verify the 6-item cap on `connected_names`
    fake_clients = [
        {"id": f"c{i}", "name": f"Agent {i}", "connected": True, "detected": True}
        for i in range(1, 9)
    ]

    def _fake_status(*args, **kwargs) -> dict[str, object]:
        return {
            "binary_ready": True,
            "connected_count": 8,
            "installed_count": 8,
            "clients": fake_clients,
            "visibility": {"memories_shareable": 12, "decisions_shareable": 3},
        }

    monkeypatch.setattr(wcv, "get_agents_connect_status", _fake_status)
    client = TestClient(create_workbench_app(hub_dir))

    # 1. Baseline: no remote state/grants files -> clean defaults + capped connected_names
    p0 = client.get("/api/menubar/pulse", params={"recent_limit": 0}).json()
    assert p0["ok"] is True
    ag0 = p0["agents"]
    assert ag0["connected_count"] == 8
    assert ag0["connected_names"] == ["Agent 1", "Agent 2", "Agent 3", "Agent 4", "Agent 5", "Agent 6"]
    assert ag0["remote_enabled"] is False
    assert ag0["remote_active_grants"] == 0
    assert ag0["remote_public_url"] == ""

    # 2. Populate remote_mcp_state.json + remote_mcp_grants.json (2 active, 1 revoked, 1 expired)
    now_ms = int(time.time() * 1000)
    state_path = hub_dir / "remote_mcp_state.json"
    grants_path = hub_dir / "remote_mcp_grants.json"
    state_path.write_text(
        json.dumps(
            {
                "running": True,
                "enabled": True,
                "port": 8766,
                "tunnel_mode": "cloudflared",
                "public_url": "https://demo-tunnel.trycloudflare.com",
                "mcp_endpoint_url": "https://demo-tunnel.trycloudflare.com/mcp",
                "started_at_ms": now_ms - 5_000,
                "updated_at_ms": now_ms,
                "last_error": "",
            }
        ),
        encoding="utf-8",
    )
    grants_path.write_text(
        json.dumps(
            {
                "version": 1,
                "grants": [
                    {
                        "id": "g_static",
                        "label": "Cloud Bot A",
                        "grant_type": "static",
                        "scopes": ["memories:read"],
                        "created_at_ms": now_ms - 10_000,
                        "expires_at_ms": None,
                        "revoked": False,
                    },
                    {
                        "id": "g_oauth",
                        "label": "Cloud Bot B",
                        "grant_type": "oauth",
                        "scopes": ["memories:read", "knowledge:read"],
                        "created_at_ms": now_ms - 5_000,
                        "expires_at_ms": now_ms + 3_600_000,
                        "revoked": False,
                    },
                    {
                        "id": "g_revoked",
                        "label": "Revoked Bot",
                        "grant_type": "static",
                        "scopes": ["memories:read"],
                        "created_at_ms": now_ms - 20_000,
                        "expires_at_ms": None,
                        "revoked": True,
                    },
                    {
                        "id": "g_expired",
                        "label": "Expired Bot",
                        "grant_type": "oauth",
                        "scopes": ["memories:read"],
                        "created_at_ms": now_ms - 30_000,
                        "expires_at_ms": now_ms - 1_000,
                        "revoked": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    p1 = client.get("/api/menubar/pulse", params={"recent_limit": 0}).json()
    ag1 = p1["agents"]
    assert ag1["remote_enabled"] is True
    assert ag1["remote_active_grants"] == 2
    assert ag1["remote_public_url"] == "https://demo-tunnel.trycloudflare.com"

    # 3. Stop remote state (bump mtime to guarantee cache invalidation even on coarse FS clocks)
    state_path.write_text(
        json.dumps({"running": False, "enabled": False, "public_url": ""}),
        encoding="utf-8",
    )
    st_stat = state_path.stat()
    os.utime(state_path, ns=(st_stat.st_atime_ns, st_stat.st_mtime_ns + 1_000_000))
    p2 = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"}).json()
    ag2 = p2["agents"]
    assert ag2["remote_enabled"] is False
    assert ag2["remote_public_url"] == ""
    assert ag2["remote_active_grants"] == 2

    # 4. Corrupt state/grants files fail closed cleanly without crashing pulse
    state_path.write_text("{not valid json", encoding="utf-8")
    grants_path.write_text("[corrupt", encoding="utf-8")
    st_stat2 = state_path.stat()
    os.utime(state_path, ns=(st_stat2.st_atime_ns, st_stat2.st_mtime_ns + 2_000_000))
    gs_stat2 = grants_path.stat()
    os.utime(grants_path, ns=(gs_stat2.st_atime_ns, gs_stat2.st_mtime_ns + 2_000_000))
    p3 = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"}).json()
    assert p3["ok"] is True
    assert p3["agents"]["remote_enabled"] is False
    assert p3["agents"]["remote_active_grants"] == 0
    assert p3["agents"]["remote_public_url"] == ""
