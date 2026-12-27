"""Exercise real MCP and CLI-only connection files in a disposable home."""

import json
from contextlib import closing

import pytest

from context_eval.agent_connect import install_agent_mcp, uninstall_agent_mcp
from context_hub import dream_runner as dream
from context_hub.agent_pause import PAUSE_SNAPSHOT_FILENAME
from context_hub.curation_safety import StaleCurationError
from context_hub.store import HubStore


@pytest.mark.parametrize("kind,client", [
    ("claude", "claude_code"), ("codex", "codex"), ("gemini", "gemini_cli"), ("agy", "antigravity"),
])
@pytest.mark.parametrize("mode", ["cli", "lite"])
def test_automated_selection_requires_a_live_connection(tmp_path, monkeypatch, kind, client, mode):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CONTEXT_HUB_WORKBENCH_URL", raising=False)
    monkeypatch.setattr(dream, "_which_cli", lambda name: f"/synthetic/{name}")

    def candidates(library=root):
        result = dream.detect_dream_runners(library)
        assert all(r["installed"] for r in result["runners"] if r["tier"] == "cli")
        return result["candidate_order"]

    assert not candidates()
    install_agent_mcp(client, home_dir=home, data_dir=root, mode=mode)
    assert candidates() == [kind]
    assert not candidates(tmp_path / "other")
    flag = root / PAUSE_SNAPSHOT_FILENAME
    flag.write_text(json.dumps({"paused": True}))
    assert not candidates()
    flag.write_text("{")
    assert not candidates()
    flag.unlink()
    assert candidates() == [kind]
    uninstall_agent_mcp(client, home_dir=home, data_dir=root)
    assert not candidates()
    with closing(HubStore(root)) as store, pytest.raises(StaleCurationError, match="disconnected"):
        dream._validate_daily_inputs(store, {"_connected_runner": kind}, False)


def test_read_only_brief_is_not_curation_consent(tmp_path, monkeypatch):
    home, root = tmp_path / "home", tmp_path / "data"
    home.mkdir()
    root.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CONTEXT_HUB_WORKBENCH_URL", raising=False)
    install_agent_mcp("codex", home_dir=home, data_dir=root, mode="brief", profile="brief")
    assert not dream.cli_connected(root, "codex")


def test_detected_but_unconnected_cli_never_receives_background_data(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(dream, "_which_cli", lambda name: f"/synthetic/{name}")
    monkeypatch.setattr(dream, "_run_cli_with_model_fallback", lambda *a, **kw: pytest.fail("unconnected"))
    with closing(HubStore(tmp_path / "data", initialize_memory=True)) as store:
        store.ingest_event({
            "source": "im.chat", "kind": "message", "actor": "self",
            "t_start": dream.now_ms() - 1800000, "content": {"text": "Schedule Friday room review."},
            "provenance": {"connector": "fixture", "source_id": "thread"},
        })
        result = dream.run_daily_dream(
            store, trigger="scheduled", if_due=True,
            config_override={"runner_mode": "auto", "enabled": True},
        )
        assert result["ok"] and result["status"] == "skipped_unconnected"
        forced = dream.run_daily_dream(store, force=True, runner_override="codex")
        assert not forced["ok"] and forced["status"] == "skipped_unconnected"
        assert not store.list_dream_runs()


@pytest.mark.parametrize("outcome", ["unknown model", "valid response", "failover"])
def test_disconnect_between_inference_and_retry_or_commit(tmp_path, monkeypatch, connect_test_agents, outcome):
    from pathlib import Path

    from context_hub.md_memory import MarkdownMemoryStore

    root = tmp_path / "library"
    with closing(HubStore(root, initialize_memory=True)) as store:
        connect_test_agents(root, "claude_code", "antigravity")
        monkeypatch.setattr(dream, "_which_cli", lambda name: "/fake/" + name if name in {"claude", "agy"} else None)
        monkeypatch.setattr(dream, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None))
        row = store.ingest_event({
            "source": "ai_chat", "kind": "chat_turn", "actor": "self",
            "t_start": dream.now_ms() - 3600000, "project": "field",
            "content": {"title": "Team review", "text": "Always review Friday's plan before booking."},
            "context": {"role": "user", "session_id": "field"},
            "provenance": {"connector": "fixture", "source_id": "source-disconnect"},
        })
        calls = []

        def disconnect(argv, **kwargs):
            calls.append(Path(argv[0]).name)
            uninstall_agent_mcp("claude_code", home_dir=Path.home(), data_dir=root)
            uninstall_agent_mcp("antigravity", home_dir=Path.home(), data_dir=root)
            if outcome == "failover":
                return 1, "", "connection closed", False
            if outcome == "unknown model":
                return 1, "", "unknown model", False
            refs = {"evidence_ids": [row["event"]["id"]], "project": "field"}
            return 0, json.dumps({
                "episodes": [{**refs, "episode_id": row["episode_id"], "title": "Plan", "summary": "Review plan"}],
                "memories": [{**refs, "title": "Review", "kind": "workflow", "body": "Review before booking."}],
            }), "", False

        monkeypatch.setattr(dream, "_run_subprocess_with_pgkill", disconnect)
        result = dream.run_daily_dream(
            store, trigger="scheduled", if_due=True,
            config_override={"runner_mode": "auto", "model_tier": "lightweight", "auto_triage_noise": False},
        )
        assert calls == ["claude"]
        assert result["status"] != "succeeded"
        assert not MarkdownMemoryStore(root / "memory").list_cards(include_archived=True)
