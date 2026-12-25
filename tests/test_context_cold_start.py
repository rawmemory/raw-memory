"""Check first-call imports without timing thresholds or saved user state."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from context_hub.diagnostics_log import package_version
from context_hub.models import now_ms
from context_hub.store import HubStore

PROBE = """
import json, sys
sys.path.insert(0, sys.argv.pop(1))
before = set(sys.modules)
from context_hub.cli import main
try:
    exit_code = main(sys.argv[1:])
except SystemExit as exc:
    exit_code = exc.code
print(json.dumps(sorted(set(sys.modules) - before)), file=sys.stderr)
sys.exit(exit_code)
"""


def _invoke(root, *params, code=0):
    env = {
        **os.environ, "HOME": str(root), "CFFIXED_USER_HOME": str(root),
        "CONTEXT_HUB_DATA_DIR": str(root), "RAWMEMORY_TELEMETRY_DISABLED": "1",
        "RAWMEMORY_UPDATE_CHECK_DISABLED": "1",
    }
    src = Path(__file__).resolve().parents[1] / "packages" / "hub" / "src"
    result = subprocess.run(
        [sys.executable, "-IB", "-c", PROBE, str(src), *params], env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == code, result.stderr
    return result.stdout, set(json.loads(result.stderr.splitlines()[-1]))


@pytest.mark.parametrize("args", [("brief",), ("context", "snapshot"), ("context", "coverage")])
def test_read_commands_skip_unrelated_startup_work(tmp_path, args):
    with closing(HubStore(tmp_path)):
        pass
    output, imports = _invoke(tmp_path, *args)
    assert isinstance(json.loads(output), dict)
    assert not imports.intersection({
        "context_hub.diagnostics_log", "context_hub.md_memory_bridge",
        "context_hub.mcp_server", "context_hub.curation_rules",
        "context_hub.wiki_v6", "context_hub.todo_signals", "yaml",
    })


def test_new_request_still_loads_the_signal_reader(tmp_path):
    with closing(HubStore(tmp_path)) as hub:
        hub.ingest_event({
            "id": "ev_review", "source": "ai_chat", "kind": "chat_turn",
            "actor": "self", "privacy": {"tier": "shareable"}, "t_start": now_ms() - 1000,
            "content": {"text": "请帮我把候鸟展览的说明改成蓝色。"},
            "context": {"role": "user", "origin": "user", "session_id": "pending"},
            "provenance": {"source_id": "review", "connector": "fixture"},
        })
    output, imports = _invoke(tmp_path, "brief")
    assert "context_hub.todo_signals" in imports
    assert any(item["id"] == "ev_review" for item in json.loads(output)["items"])


@pytest.mark.parametrize("flag", ["-V", "--version"])
def test_version_matches_installed_distribution_without_opening_hub(tmp_path, flag):
    output, _ = _invoke(tmp_path, flag)
    assert output == f"raw-memory {package_version()}\n"
    assert not (tmp_path / "hub.sqlite3").exists()


def test_no_db_and_paused_do_not_require_an_index(tmp_path):
    output, _ = _invoke(tmp_path, "context", "snapshot", code=1)
    assert json.loads(output)["status"] == 404
    (tmp_path / "agent_pause_snapshot.json").write_text('{"paused":true}', encoding="utf-8")
    output, _ = _invoke(tmp_path, "context", "reviews")
    assert json.loads(output) == {"paused": True, "state": "paused", "items": []}
    assert not (tmp_path / "hub.sqlite3").exists()
