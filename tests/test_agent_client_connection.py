"""Selected-client connection lifecycle, isolated probes and fail-closed profile changes."""

import json
import tomllib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval import agent_connect as ac
from context_eval import agent_probe as probe
from context_eval.workbench_connect import build_connect_router
from context_hub.cli import main


@pytest.fixture
def paths(tmp_path, monkeypatch):
    home = tmp_path / "example home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var, *_ in ac._PROFILE_DIRS.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("CONTEXT_HUB_WORKBENCH_URL", raising=False)
    return home, tmp_path / "test library"


def test_cli_preview_idempotence_and_preserving_foreign_settings(paths, capsys):
    home, root = paths
    config = home / ".codex/config.toml"
    config.parent.mkdir()
    original = '[mcp_servers.other]\ncommand = "example"\n'
    config.write_text(original)

    def run(action, *args, code=0, client="codex"):
        assert main(["--data-dir", str(root), "agent", action, "--client", client, "--json", *args]) == code
        return json.loads(capsys.readouterr().out)

    assert run("connect", "--dry-run", "--mode", "lite")["status"] == "would_connect"
    assert config.read_text() == original and not root.exists()
    assert run("verify", code=1, client="missing")["status"] == "unknown_client"
    assert run("connect", "--mode", "lite")["changed"]
    linked = config.read_bytes()
    assert not run("connect")["changed"]
    assert run("connect", "--mode", "brief", code=1)["status"] == "profile_conflict"
    assert run("disconnect", "--dry-run")["status"] == "would_disconnect"
    assert config.read_bytes() == linked
    assert run("disconnect")["changed"]
    assert tomllib.loads(config.read_text()) == tomllib.loads(original)
    assert not run("disconnect")["changed"]
    assert run("verify", code=1)["status"] == "disconnected"


@pytest.mark.parametrize("mode", ["cli", "lite", "brief", "compact", "full", "curator"])
def test_real_sample_profiles_do_not_touch_the_bound_library(paths, mode, monkeypatch):
    home, root = paths
    ac.install_agent_mcp("codex", home_dir=home, data_dir=root, mode=mode)
    before = {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()}
    original = probe._fixture
    samples = []

    def record_sample(directory, brief):
        assert not directory.is_relative_to(root)
        samples.append(directory)
        return original(directory, brief)

    monkeypatch.setattr(probe, "_fixture", record_sample)
    checked = probe.verify_agent_client("codex", home_dir=home, data_dir=root)
    assert checked == dict(ok=True, client_id="codex", mode=mode, status="ready", host_verified=False)
    assert len(samples) == 1 and not samples[0].exists()
    assert before == {f.relative_to(root): f.read_bytes() for f in root.rglob("*") if f.is_file()}


@pytest.mark.parametrize(("client", "variable", "target"), [
    ("codex", "CODEX_HOME", "config.toml"),
    ("claude_code", "CLAUDE_CONFIG_DIR", ".claude.json"),
    ("opencode", "XDG_CONFIG_HOME", "opencode/opencode.json"),
    ("gemini_cli", "GEMINI_CLI_HOME", ".gemini/settings.json"),
])
def test_profile_override_and_pause_restore(paths, monkeypatch, client, variable, target):
    home, root = paths
    default = ac._find_client_spec(client).rel_config_path
    active = home / "custom profile"
    monkeypatch.setenv(variable, str(active))
    assert ac._find_client_spec(client, home_dir=home / "other").rel_config_path == default
    assert probe.change_agent_connection(client, connect=True, data_dir=root, mode="lite")["ok"]
    assert (active / target).is_file() and not (home / default).exists()
    assert ac.pause_all_agent_injections(root, home_dir=home)["ok"]
    assert probe.verify_agent_client(client, data_dir=root)["status"] == "paused"
    monkeypatch.delenv(variable)
    with pytest.raises(ValueError, match="profile"):
        ac.resume_all_agent_injections(root, home_dir=home)
    assert probe.change_agent_connection(client, connect=False, data_dir=root)["status"] == "configuration_changed"
    assert not (home / default).exists()
    monkeypatch.setenv(variable, str(active))
    assert ac.resume_all_agent_injections(root, home_dir=home)["ok"]
    assert "raw-memory" in (active / target).read_text()
    ac.pause_all_agent_injections(root, home_dir=home)
    assert probe.change_agent_connection(client, connect=False, data_dir=root)["changed"]
    ac.resume_all_agent_injections(root, home_dir=home)
    assert "raw-memory" not in (active / target).read_text()


@pytest.mark.parametrize("client", [s.id for s in ac.DEFAULT_AGENT_CLIENTS])
def test_each_preset_auto_roundtrip(paths, client, monkeypatch):
    home, root = paths
    monkeypatch.setattr(probe, "_probe", lambda *args: True)
    spec = ac._find_client_spec(client)
    result = probe.change_agent_connection(client, connect=True, data_dir=root)
    assert result["changed"] and result["mode"] == ac.default_channel_mode_for_spec(spec)
    assert probe.verify_agent_client(client, data_dir=root)["ok"]
    assert probe.change_agent_connection(client, connect=False, data_dir=root)["changed"]
    assert probe.verify_agent_client(client, data_dir=root)["status"] == "disconnected"


@pytest.mark.parametrize(("client", "text"), [
    ("codex", "mcp_servers = 7"),
    ("codex", '[mcp_servers]\nraw-memory = "reserved"'),
    ("cursor", '{"mcpServers":{"raw-memory":false}}'),
    ("opencode", '{"mcp":{"raw-memory":{}}}'),
    ("zed", '{"context_servers":{"raw-memory":{}}}'),
    ("claude_code", '{"mcpServers":'),
])
def test_bad_configuration_is_preserved(paths, client, text, monkeypatch):
    home, root = paths
    path = home / ac._find_client_spec(client).rel_config_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    monkeypatch.setattr(probe, "_probe", lambda *_: pytest.fail("invalid client must not start a process"))
    assert not probe.verify_agent_client(client, data_dir=root)["ok"]
    for connect in (True, False):
        assert not probe.change_agent_connection(client, connect=connect, data_dir=root, mode="lite")["ok"]
    assert path.read_text() == text


@pytest.mark.parametrize(("setting", "status"), [
    ("enabled = false", "disabled"),
    ("enabled_tools = []", "configuration_changed"),
    ('disabled_tools = ["recall"]', "configuration_changed"),
])
def test_configured_but_restricted_client_is_not_ready(paths, monkeypatch, setting, status):
    home, root = paths
    config = home / ".codex/config.toml"
    ac.install_agent_mcp("codex", data_dir=root, mode="lite")
    config.write_text(config.read_text().replace("command =", setting + "\ncommand ="))
    monkeypatch.setattr(probe, "_probe", lambda *_: pytest.fail("must not invoke changed client"))
    assert probe.verify_agent_client("codex", data_dir=root)["status"] == status
    assert not probe.change_agent_connection("codex", connect=True, data_dir=root)["ok"]


def test_client_route_rechecks_pause_and_sanitizes_failure(paths, monkeypatch):
    home, root = paths
    app = FastAPI()
    app.include_router(build_connect_router(root, home_dir=home))
    url = "/api/v1/connect/local/codex/verify"

    def interrupted(*_):
        ac.pause_all_agent_injections(root, home_dir=home)
        return True

    def failed(*_):
        raise RuntimeError("sensitive process output")

    with TestClient(app, base_url="http://127.0.0.1:8765") as web:
        assert web.post(url.replace("codex", "missing")).status_code == 404
        assert web.post(url).json()["status"] == "disconnected"
        ac.install_agent_mcp("codex", data_dir=root, home_dir=home, mode="lite")
        monkeypatch.setattr(probe, "_probe", failed)
        result = web.post(url)
        assert "sensitive" not in result.text and result.json()["status"] == "probe_failed"
        monkeypatch.setattr(probe, "_probe", interrupted)
        assert web.post(url).json()["status"] == "paused"
        monkeypatch.setattr(probe, "_probe", lambda *_: pytest.fail("paused client must not be probed"))
        assert web.post(url).json()["status"] == "paused"


def test_wrong_library_escaping_profile_and_stale_skill(paths, monkeypatch):
    home, root = paths
    monkeypatch.setattr(probe, "_probe", lambda *_: pytest.fail("invalid binding must not run"))
    ac.install_agent_mcp("codex", data_dir=root, home_dir=home, mode="cli")
    assert not probe.verify_agent_client("codex", data_dir=root / "other")["ok"]
    ac._skill_binding(root, ac._find_client_spec("codex")).unlink()
    assert not probe.verify_agent_client("codex", data_dir=root)["ok"]
    monkeypatch.setenv("CODEX_HOME", str(home.parent / "other home"))
    assert probe.verify_agent_client("codex", data_dir=root)["status"] == "configuration_error"
    assert "codex" not in {s.id for s in ac.client_specs(home)}
    assert "gemini_cli" in {s.id for s in ac.client_specs(home)}


def test_cross_profile_handoff_and_withdrawal(paths):
    """Exercise two new stdio servers using only the generated TOML and JSON bindings."""
    import asyncio
    from contextlib import asynccontextmanager, closing

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from context_hub.store import HubStore

    home, root = paths
    for client in ("codex", "gemini_cli"):
        assert probe.change_agent_connection(client, connect=True, data_dir=root, mode="lite")["ok"]
    first = tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"]["raw-memory"]
    second = json.loads((home / ".gemini/settings.json").read_text())["mcpServers"]["raw-memory"]
    with closing(HubStore(root)):
        pass

    @asynccontextmanager
    async def session(binding):
        assert binding == ac.build_mcp_server_entry(root, profile="lite")
        params = StdioServerParameters(**binding, cwd=home)
        # The SDK default may bind to a pytest capture stream without a file descriptor.
        with (home / "sample-server.log").open("a") as err:
            async with stdio_client(params, errlog=err) as streams, ClientSession(*streams) as client:
                await client.initialize()
                yield client

    async def exercise():
        subject = "OrchidLedger"
        body = f"{subject} 展台先放纸船，再放蓝色灯塔。"
        args = {"title": f"{subject} 展示顺序", "body": body, "kind": "preference"}
        quote = "请记住，" + body
        async with session(first) as writer:
            assert (await writer.call_tool("remember", args)).isError
            saved = await writer.call_tool("remember", {**args, "quote": quote})
            assert not saved.isError
            result = saved.structuredContent
            assert result["storage"] == "markdown-first"
            card = result["memory"]["id"]
            raw = result["auto_created_evidence_id"]
        async with session(second) as reader:
            found = await reader.call_tool("recall", {"query": subject})
            assert [c["id"] for c in found.structuredContent["markdown_memory"]["cards"]] == [card]
            expanded = await reader.call_tool("expand", {"id": card, "level": "raw"})
            assert expanded.structuredContent["evidence_ids"] == [raw]
            original = await reader.call_tool("expand", {"id": raw, "level": "raw"})
            assert quote in original.model_dump_json()
            with closing(HubStore(root)) as store:
                assert store.delete_raw(raw)["deleted"]
            after = await reader.call_tool("recall", {"query": subject})
            assert not after.isError and card not in after.model_dump_json()
            for key in (raw, card):
                denied = await reader.call_tool("expand", {"id": key, "level": "raw"})
                assert denied.isError and body not in denied.model_dump_json()

    asyncio.run(asyncio.wait_for(exercise(), timeout=45))
