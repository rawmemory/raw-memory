"""Disconnecting an agent revokes its grant, including during a pause."""
import pytest

from context_eval import agent_connect as agents


@pytest.mark.parametrize("client, mode", [("codex", "cli"), ("claude_desktop", "lite")])
def test_disconnect_during_pause_does_not_restore_the_removed_client(tmp_path, client, mode):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "hub"
    root.mkdir()
    args = dict(home_dir=home, data_dir=root)
    agents.install_agent_mcp(client, mode=mode, **args)
    agents.install_agent_mcp("gemini_cli", mode="cli", **args)
    assert sorted(agents.pause_all_agent_injections(**args)["paused_clients"]) == sorted([client, "gemini_cli"])
    outcome = agents.uninstall_agent_mcp(client, **args)
    assert "paused_connection" in outcome["removed_layers"]
    saved = agents.get_agent_pause_state(root)
    assert saved["paused"] and list(saved["clients"]) == ["gemini_cli"]
    assert not agents.connected_for_curation("gemini", root, home_dir=home)
    assert "paused_connection" not in agents.uninstall_agent_mcp(client, **args)["removed_layers"]
    restored = agents.resume_all_agent_injections(**args)
    assert restored["restored_clients"] == ["gemini_cli"]
    state = {c["id"]: c for c in agents.get_agents_connect_status(**args)["clients"]}
    assert not state[client]["connected"] and state["gemini_cli"]["connected"]
    assert agents.connected_for_curation("gemini", root, home_dir=home)
    assert not agents.connected_for_curation("codex", root, home_dir=home)


def test_pause_and_disconnect_last_client_preserves_pause(tmp_path):
    home, root = tmp_path / "home", tmp_path / "hub"
    home.mkdir()
    root.mkdir()
    args = dict(home_dir=home, data_dir=root)
    agents.install_agent_mcp("codex", mode="cli", **args)
    agents.pause_all_agent_injections(**args)
    agents.uninstall_agent_mcp("codex", **args)
    state = agents.get_agent_pause_state(root)
    assert state["paused"] and not state["recovery_required"] and not state["clients"]
    assert agents.resume_all_agent_injections(**args)["restored_clients"] == []
    assert not agents.connected_for_curation("codex", root, home_dir=home)
