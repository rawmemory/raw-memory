"""Exercise owner recovery and already-running local readers using only a throwaway home."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from pathlib import Path

import pytest

from context_eval import agent_connect as agents
from context_hub import cli, context_brief, context_commands, mcp_server
from context_hub.models import now_ms
from context_hub.store import HubStore

CANARY = "The blue notebook is on the third shelf."


@pytest.fixture
def hub(tmp_path):
    root = tmp_path / "source"
    with closing(HubStore(root)) as store:
        store.ingest_event({
            "id": "ev_notebook", "source": "notes.manual", "kind": "note", "project": "fiction",
            "privacy": {"tier": "shareable"}, "t_start": now_ms(), "actor": "self",
            "content": {"title": "Workspace", "text": CANARY},
            "provenance": {"connector": "example", "source_id": "note"},
        })
        yield store


@pytest.mark.parametrize("value", ["", "{", "null", "[]", "{}", '{"paused":0}', '{"paused":"false"}',
                                    '{"paused":true,"paused":false}', '{"paused":false,"version":2}',
                                    '{"paused":false,"version":1,"clients":{}}', "link", "directory"])
def test_damaged_pause_never_releases_hook_or_discards_restore_point(tmp_path, value, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    fake = tmp_path / "client"
    fake.mkdir()
    path = root / cli.PAUSE_SNAPSHOT_FILENAME
    if value == "link":
        target = tmp_path / "elsewhere"
        target.write_text('{"paused":false}')
        path.symlink_to(target)
    elif value == "directory":
        path.mkdir()
    else:
        path.write_text(value)

    def unexpected(*args, **kwargs):
        pytest.fail("must not launch a database reader or edit client files")

    monkeypatch.setattr(cli, "HubStore", unexpected)
    monkeypatch.setattr(agents, "_install_mcp_config", unexpected)
    monkeypatch.setattr(agents, "_uninstall_mcp_config", unexpected)
    assert cli.is_agent_injection_paused(root)
    assert context_brief.paused(root)
    for mode in ("plain", "claude", "antigravity"):
        assert cli._render_hook_context_output(root, fmt=mode) == ("" if mode == "plain" else "{}")
    assert not list(root.glob("*.corrupt-*"))
    state = agents.get_agent_pause_state(root)
    assert state["paused"] and state["recovery_required"] and state["clients"] == {}
    message = cli._format_agent_audit_plain({"paused": True, "pause_recovery_required": True})
    assert "recovery required" in message and "all injections stripped" not in message
    for op in (agents.pause_all_agent_injections, agents.resume_all_agent_injections):
        with pytest.raises(ValueError, match="snapshot"):
            op(root, home_dir=fake)
    assert not list(fake.iterdir())
    assert not (root / "hub.sqlite3").exists()
    if value not in ("link", "directory"):
        assert path.read_text() == value
        backups = list(root.glob("*.corrupt-*"))
        assert len(backups) == 1 and backups[0].read_text() == value
    else:
        assert path.is_symlink() if value == "link" else path.is_dir()


def test_no_pause_and_explicit_resume_keep_the_hook_fast(tmp_path):
    assert not cli.is_agent_injection_paused(tmp_path)
    (tmp_path / cli.PAUSE_SNAPSHOT_FILENAME).write_text('{"paused":false}')
    assert not cli.is_agent_injection_paused(tmp_path)
    assert not context_brief.paused(tmp_path)
    assert not agents.get_agent_pause_state(tmp_path)["paused"]
    assert not (tmp_path / "hub.sqlite3").exists()


@pytest.mark.parametrize("mode", ["plain", "claude", "antigravity"])
def test_hook_checks_for_pause_after_reading_the_index(hub, mode, monkeypatch):
    def render(*args, **kwargs):
        (hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME).write_text('{"paused":true}')
        return CANARY

    monkeypatch.setattr(HubStore, "render_hot_memory_index", render)
    got = cli._render_hook_context_output(hub.data_dir, fmt=mode)
    assert got == ("" if mode == "plain" else "{}")


@pytest.mark.parametrize("args", [["recall", "notebook"], ["expand", "ev_notebook"],
                                  ["context", "snapshot"], ["context", "coverage"]])
def test_cli_discards_reads_finished_during_pause(hub, capsys, args, monkeypatch):
    path = hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME

    def stop(*unused, **kw):
        path.write_text('{"paused":true}')
        return {"text": CANARY, "items": [CANARY]}

    if args[0] == "context":
        monkeypatch.setattr(context_commands, "_read", stop)
    else:
        monkeypatch.setattr(mcp_server, "execute_" + args[0], stop)
    for _ in range(2):
        assert cli.main(["--data-dir", str(hub.data_dir), *args, "--json"]) == 0
        output = capsys.readouterr()
        assert path.exists()
        assert CANARY not in (output.out + output.err)
        assert json.loads(output.out)["paused"]


@pytest.mark.parametrize("profile,tool", [("lite", "expand"), ("compact", "expand_evidence"), ("full", "expand")])
def test_already_running_mcp_rechecks_pause_then_supports_resume(hub, profile, tool):
    server = mcp_server.build_mcp_server(hub, profile=profile)
    path = hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME

    async def read():
        _, answer = await server.call_tool(tool, {"id": "ev_notebook"})
        return answer

    assert CANARY in str(asyncio.run(read()))
    for value in ('{"paused":true}', '{'):
        path.write_text(value)
        result = asyncio.run(read())
        assert result.get("paused") is True and CANARY not in str(result)
    path.unlink()
    assert CANARY in str(asyncio.run(read()))


@pytest.mark.parametrize("action", ["reviews", "review_candidates"])
def test_paused_reviews_keep_their_state_without_excerpts(hub, capsys, action, monkeypatch):
    flag = hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME
    server = mcp_server.build_mcp_server(hub, profile="full")

    def stop(*args, **kwargs):
        flag.write_text('{"paused":true}')
        return {"state": "ok", "items": [CANARY]}

    monkeypatch.setattr("context_hub.todo_attention.recent_reviews", stop)
    expected = {"paused": True, "state": "paused", "items": []}

    async def read():
        _, result = await server.call_tool("raw_context", {"action": action})
        return result

    for _ in range(2):
        assert asyncio.run(read()) == expected
    flag.unlink()
    args = ["context", "reviews"] + (["--unclassified"] if action == "review_candidates" else [])
    for _ in range(2):
        assert cli.main(["--data-dir", str(hub.data_dir), *args]) == 0
        assert json.loads(capsys.readouterr().out) == expected


def test_pause_during_mcp_read_drops_the_completed_result(hub, monkeypatch):
    server = mcp_server.build_mcp_server(hub, profile="lite")

    def stop(*a, **kw):
        (hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME).write_text('{"paused":true}')
        return {"text": CANARY}

    monkeypatch.setattr(mcp_server, "execute_recall", stop)
    _, answer = asyncio.run(server.call_tool("recall", {}))
    assert answer.get("paused") is True and CANARY not in str(answer)


def test_connected_resources_stop_during_pause(hub, monkeypatch):
    server = mcp_server.build_mcp_server(hub, profile="compact")
    (hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME).write_text('{"paused":true}')

    def blocked(*a, **kw):
        pytest.fail("paused Agent resource must not reach the store")

    for attr in ("list_projects", "what_was_i_doing", "render_hot_memory_index"):
        monkeypatch.setattr(HubStore, attr, blocked)

    async def check():
        for uri in ("context://now", "context://projects", "context://memory-index"):
            part, = await server.read_resource(uri)
            assert json.loads(part.content)["paused"] is True

    asyncio.run(check())


def test_management_preserves_explicit_read_only_brief_through_pause_resume(tmp_path):
    home = tmp_path / "fake"
    root = tmp_path / "data"
    home.mkdir()
    root.mkdir()
    args = dict(home_dir=home, data_dir=root)
    target = "claude_desktop"

    def inspect():
        return next(item for item in agents.get_agents_connect_status(**args)["clients"] if item["id"] == target)

    agents.install_agent_mcp(target, profile="brief", **args)
    current = inspect()
    assert current["layers"]["mcp"]["profile"] == "brief"
    assert current["channel_mode"] == "brief_mcp"
    assert current["scope_summary"] == "今日简报 + 关联依据"
    assert current["up_to_date"] and not current["needs_upgrade"]
    assert agents.pause_all_agent_injections(**args)["paused"]
    assert agents.get_agent_pause_state(root)["clients"][target]["mcp_profile"] == "brief"
    assert not inspect()["connected"]
    assert agents.resume_all_agent_injections(**args)["restored_clients"] == [target]
    assert inspect()["layers"]["mcp"]["profile"] == "brief"
    assert not agents.get_agent_pause_state(root)["paused"]
    assert agents._detect_profile_from_args(["mcp", "--profile=brief"]) == "brief"
    assert agents._detect_profile_from_args(["mcp", "--profile", "lite", "--mode=brief"]) == "brief"


@pytest.mark.parametrize("change", ["incomplete", "layer", "unknown", "profile", "skill", "version"])
def test_do_not_rewrite_client_files_from_an_incomplete_or_unknown_snapshot(tmp_path, change):
    root = tmp_path / "data"
    home = tmp_path / "fake"
    root.mkdir()
    home.mkdir()
    args = dict(data_dir=root, home_dir=home)
    agents.install_agent_mcp("claude_desktop", profile="lite", **args)
    agents.pause_all_agent_injections(**args)
    flag = root / cli.PAUSE_SNAPSHOT_FILENAME
    original = flag.read_bytes()
    saved = json.loads(original)
    client = saved["clients"]["claude_desktop"]
    if change == "incomplete":
        del saved["clients"]
    elif change == "layer":
        client["hook"] = "false"
    elif change == "skill":
        client["installed_skills"] = ["unsupported"]
    elif change == "unknown":
        saved["clients"]["unrecognized"] = dict(client)
    elif change == "profile":
        client["mcp_profile"] = "unknown"
    else:
        saved["version"] = 2
    bad = json.dumps(saved)
    flag.write_text(bad)
    files = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    with pytest.raises(ValueError, match="snapshot"):
        agents.resume_all_agent_injections(**args)
    assert flag.read_text() == bad and agents.get_agent_pause_state(root)["recovery_required"]
    assert files == {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    flag.write_bytes(original)
    assert agents.resume_all_agent_injections(**args)["restored_clients"] == ["claude_desktop"]


def test_failed_pause_file_removal_never_reports_a_successful_resume(tmp_path, monkeypatch):
    home = tmp_path / "fake"
    root = tmp_path / "data"
    home.mkdir()
    root.mkdir()
    args = dict(data_dir=root, home_dir=home)
    agents.pause_all_agent_injections(**args)
    path = root / cli.PAUSE_SNAPSHOT_FILENAME
    real = Path.unlink

    def fail_one(self, *a, **kw):
        if self == path:
            raise PermissionError
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", fail_one)
    with pytest.raises((OSError, ValueError)):
        agents.resume_all_agent_injections(**args)
    assert cli.is_agent_injection_paused(root)


@pytest.mark.parametrize("operation", ["install", "layers", "slim"])
def test_pause_freezes_local_injection_controls(tmp_path, operation):
    root = tmp_path / "hub"
    home = tmp_path / "fake"
    root.mkdir()
    home.mkdir()
    args = dict(data_dir=root, home_dir=home)
    client = "claude_desktop"
    agents.install_agent_mcp(client, profile="brief", **args)
    agents.pause_all_agent_injections(**args)
    saved = (root / cli.PAUSE_SNAPSHOT_FILENAME).read_bytes()
    files = {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    with pytest.raises(ValueError, match="paused"):
        if operation == "install":
            agents.install_agent_mcp(client, **args)
        elif operation == "slim":
            agents.slim_down_agent_client(client, **args)
        else:
            agents.set_agent_client_layers(client, mcp_profile="full", **args)
    assert files == {p: p.read_bytes() for p in home.rglob("*") if p.is_file()}
    assert saved == (root / cli.PAUSE_SNAPSHOT_FILENAME).read_bytes()


def test_brief_does_not_gain_write_tools_during_auto_repair_or_slim_down(tmp_path):
    home = tmp_path / "fake"
    root = tmp_path / "hub"
    root.mkdir()
    home.mkdir()
    args = dict(data_dir=root, home_dir=home)
    for client in ("claude_code", "claude_desktop"):
        agents.install_agent_mcp(client, profile="brief", **args)
        result = agents.install_agent_mcp(client, profile="auto", install_skills=True, **args)
        assert result["mode"] == "brief"
        assert not result["client"]["layers"]["skills"]["installed_names"]
        assert result["client"]["layers"]["mcp"]["profile"] == "brief"
        updated = agents.slim_down_agent_client(client, **args)
        assert updated["target_mode"] == "brief"
        assert updated["client"]["layers"]["mcp"]["profile"] == "brief"


def test_workbench_sets_only_the_selected_mcp_layer_and_reports_recovery(hub, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from context_eval.workbench_connect import build_connect_router

    home = tmp_path / "home"
    home.mkdir()
    args = dict(data_dir=hub.data_dir, home_dir=home)
    client = "claude_code"
    agents.install_agent_mcp(client, mode="cli", **args)
    app = FastAPI()
    app.include_router(build_connect_router(hub.data_dir, home_dir=home))
    with TestClient(app) as web:
        layers = "/api/v1/connect/local/layers"
        result = web.post(layers, json={"client_id": client, "mcp_profile": "brief"})
        assert result.status_code == 200
        info = result.json()
        assert info["changed_layers"] == ["mcp:brief"]
        assert info["client"]["layers"]["mcp"]["profile"] == "brief"
        assert info["client"]["layers"]["skills"]["cli_skill_installed"]
        assert info["client"]["scope_summary"] == "MCP 只读简报 + 其他接入已启用"
        flag = hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME
        flag.write_text("{")
        state = web.get("/api/v1/connect/overview").json()["local"]
        assert state["paused"] and state["pause_recovery_required"]
        assert web.post("/api/v1/connect/local/resume").status_code == 400
        assert web.post(layers, json={"client_id": client, "mcp_profile": "full"}).status_code == 400
        assert flag.read_text() == "{"


@pytest.mark.parametrize("tool", ["recall_memory", "expand_evidence"])
def test_cloud_brief_and_citations_recheck_pause_before_return(hub, monkeypatch, tool):
    from context_hub import remote_mcp

    name = "_cloud_brief" if tool == "recall_memory" else "_cloud_citation"
    params = {"scope": "brief"}
    if tool == "expand_evidence":
        record, = context_brief.RawContext(hub).snapshot()["items"]
        params = {k: record[k] for k in ("id", "stamp")}

    def stop(event):
        (hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME).write_text('{"paused":true}')
        return {**event, "items": [CANARY]}

    monkeypatch.setattr(remote_mcp, name, stop)
    result = remote_mcp._execute_cloud_tool(hub.data_dir, {"scopes": ["memories:read"]}, tool, params)
    assert result == ({"paused": True, "items": []}, False, "paused", 0)


def test_brief_handshake_rejects_a_fallback_to_write_capable_tools(hub, monkeypatch):
    import sys

    def cmd(actual):
        return sys.executable, ["-m", "context_hub.cli", "mcp", "--profile", actual], True

    monkeypatch.setattr(agents, "resolve_mcp_command", lambda path, profile: cmd("lite"))
    fallback = agents.test_mcp_stdio_handshake(hub.data_dir, profile="brief")
    assert "remember" in fallback["tool_names"]
    assert not fallback["ok"] and fallback["error"]

    monkeypatch.setattr(agents, "resolve_mcp_command", lambda path, profile: cmd(profile))
    actual = agents.test_mcp_stdio_handshake(hub.data_dir, profile="brief")
    assert actual["ok"] and actual["profile"] == "brief"
    assert set(actual["tool_names"]) == {"get_brief", "expand_evidence"}
    assert actual["resource_count"] == 0
    st = agents.get_agents_connect_status(hub.data_dir, profile="brief", home_dir=hub.data_dir / "fake")
    assert {t["name"] for t in st["tools"]} == set(actual["tool_names"])
    assert all(t["group"] == "read" for t in st["tools"])
    default = agents.get_agents_connect_status(hub.data_dir, home_dir=hub.data_dir / "fake")
    assert st["tools"] == default["tools_brief"]
    assert st["universal_json"] == default["brief_json"]
    assert st["codex_toml"] == default["brief_toml"]
    assert json.loads(default["brief_json"])["mcpServers"]["raw-memory"]["args"][-1] == "brief"
    assert '"--profile", "brief"' in default["brief_toml"]


def test_workbench_connection_check_skips_unrelated_or_paused_content(hub, monkeypatch):
    from fastapi.testclient import TestClient

    from context_eval import workbench_channels_vault as endpoints
    from context_eval.workbench import create_workbench_app

    flag = hub.data_dir / cli.PAUSE_SNAPSHOT_FILENAME
    called = []

    def handshake(root, *, profile):
        return {"ok": True, "profile": profile}

    def preview(*args, **kwargs):
        called.append(True)
        return {"ok": True, "hot_index_preview": CANARY}

    monkeypatch.setattr(endpoints, "test_mcp_stdio_handshake", handshake)
    monkeypatch.setattr(endpoints, "preview_agent_context_pack", preview)
    with TestClient(create_workbench_app(hub.data_dir, enable_plugin_scheduler=False)) as web:
        def run(profile, include):
            result = web.post("/api/agents/test", json={"profile": profile, "include_pack": include})
            assert result.status_code == 200
            return result.json()

        assert run("brief", True)["pack_preview"] is None
        assert run("lite", False)["pack_preview"] is None
        flag.write_text("{")
        assert run("lite", True)["pack_preview"] is None
        assert not called
        flag.unlink()
        assert run("lite", True)["pack_preview"]["hot_index_preview"] == CANARY

        def delayed(*args, **kwargs):
            flag.write_text('{"paused":true}')
            return preview()

        monkeypatch.setattr(endpoints, "preview_agent_context_pack", delayed)
        assert run("lite", True)["pack_preview"] is None


def test_manual_toml_injection_preview_does_not_include_unrelated_client_settings(tmp_path):
    home = tmp_path / "fake"
    root = tmp_path / "hub"
    home.mkdir()
    root.mkdir()
    cfg = home / next(s.rel_config_path for s in agents.DEFAULT_AGENT_CLIENTS if s.id == "codex")
    cfg.parent.mkdir(parents=True, exist_ok=True)
    body = (
        f'private_note = "{CANARY}"\n'
        '[mcp_servers.raw-memory]\ncommand = "raw-memory"\nargs = ["mcp", "--profile", "brief"]\n'
        '[mcp_servers.other]\ncommand = "other-application"\n'
    )
    cfg.write_text(body)
    result = agents.get_client_injection_preview("codex", data_dir=root, home_dir=home)
    entry, = [row for row in result["files"] if row["layer"] == "mcp"]
    assert CANARY not in entry["content"] and "other-application" not in entry["content"]
    assert "brief" in entry["content"] and "raw-memory" in entry["content"]
    assert cfg.read_text() == body


@pytest.mark.parametrize("client", ["opencode", "codex", "claude_desktop"])
def test_pause_and_bulk_repair_leave_disabled_mcp_entries_untouched(tmp_path, client):
    root = tmp_path / "hub"
    home = tmp_path / "fake"
    root.mkdir()
    home.mkdir()
    args = dict(home_dir=home, data_dir=root)
    agents.install_agent_mcp(client, profile="brief", **args)
    cfg = home / next(s.rel_config_path for s in agents.DEFAULT_AGENT_CLIENTS if s.id == client)
    body = cfg.read_text()
    if client == "codex":
        body = body.replace("[mcp_servers.raw-memory]", "[mcp_servers.raw-memory]\nenabled = false")
    else:
        obj = json.loads(body)
        if client == "opencode":
            obj["mcp"]["raw-memory"]["enabled"] = False
        else:
            obj["mcpServers"]["raw-memory"]["disabled"] = True
        body = json.dumps(obj, indent=1)
    cfg.write_text(body)
    record = agents.pause_all_agent_injections(**args)
    assert cfg.read_text() == body and client not in record["paused_clients"]
    assert agents.resume_all_agent_injections(**args)["restored_clients"] == []
    result = agents.install_all_detected_agents(**args)
    assert client in result["skipped_ids"]
    assert cfg.read_text() == body
    view = agents.get_agents_connect_status(**args)["clients"]
    match = next(c for c in view if c["id"] == client)
    assert match["layers"]["mcp"]["disabled"] and not match["connected"]


def test_install_route_limits_brief_to_mcp_unless_other_layers_are_requested(hub, monkeypatch):
    from fastapi.testclient import TestClient

    from context_eval import workbench_channels_vault as endpoints
    from context_eval.workbench import create_workbench_app

    options = []

    def fake_install(client, *, profile, install_skills):
        options.append((profile, install_skills))
        return {"ok": True}

    monkeypatch.setattr(endpoints, "install_agent_mcp", fake_install)
    with TestClient(create_workbench_app(hub.data_dir, enable_plugin_scheduler=False)) as web:
        for extras in ({"profile": "brief"}, {"profile": "brief", "install_skills": True}, {}):
            result = web.post("/api/agents/install", json={"client_id": "sample", **extras})
            assert result.status_code == 200
    assert options == [("brief", False), ("brief", True), ("auto", True)]
