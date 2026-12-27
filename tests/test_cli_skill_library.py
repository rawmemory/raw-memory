"""Client Skills must open the Hub chosen in Workbench, even from another project."""

import hashlib
import json
import shlex
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from context_eval import agent_connect as ac
from context_eval import desktop_setup as setup
from context_hub.api import seed_demo_data
from context_hub.store import HubStore


@pytest.fixture
def home(tmp_path, monkeypatch):
    directory = tmp_path / "home"
    directory.mkdir()
    monkeypatch.setenv("HOME", str(directory))
    monkeypatch.setenv("PATH", "")
    for key in (
        "CONTEXT_HUB_DATA_DIR",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "GEMINI_CLI_HOME",
        "XDG_CONFIG_HOME",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    return directory


def test_installed_command_finds_selected_library_with_no_path(home, tmp_path):
    library = tmp_path / "User's 资料 $(printf x >marker) `echo example` ; &"
    with closing(HubStore(library, initialize_memory=True)) as store:
        seed_demo_data(store)
    client = ac.install_agent_mcp("codex", data_dir=library, home_dir=home)["client"]
    assert client["up_to_date"]
    skill = home / ".codex/skills/raw-memory/SKILL.md"
    body = skill.read_text()
    command = next(line for line in body.splitlines() if ' recall "<query>"' in line)
    project = home / "project"
    project.mkdir()
    other = home / "other"
    result = subprocess.run(
        ["/bin/sh", "-c", command.replace("<query>", "Defuddle") + " --json"],
        cwd=project,
        env={
            "HOME": str(home),
            "PATH": "",
            "CONTEXT_HUB_DATA_DIR": str(other),
            "TMPDIR": str(tmp_path),
            "RAW_MEMORY_DISABLE_WARMUP": "1",
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert any(
        row["id"] == "ev_demo_browser_01" for row in json.loads(result.stdout)["raw_evidence"]
    )
    assert not other.exists() and not (home / ".local/share/context-hub-v2").exists()
    assert not (project / "marker").exists()
    assert f"``{library}/memory/MEMORY.md``" in body
    assert f"``{library}/memory/user/profile.md``" in body
    assert "raw-memory recall" not in body
    assert (
        shlex.join([sys.executable, "-P", "-m", "context_vault.cli", "--data-dir", str(library)])
        in body
    )


@pytest.mark.parametrize("standalone", [False, True])
def test_all_examples_use_chosen_runtime_and_library(home, monkeypatch, standalone):
    data = Path("home") / "Data ' & `project`"
    runtime = data / "runtime"
    if standalone:
        runtime = home / "My Preview.app/Contents/Resources/runtime"
        runtime.mkdir(parents=True)
        (runtime / ".raw-memory-bundled").touch()
        monkeypatch.setattr(setup.sys, "prefix", str(runtime))
    commands = {}
    for name in ("raw-memory", "raw-vault"):
        exe = runtime.absolute() / "bin" / name
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o700)
        commands[name] = shlex.join([str(exe), "--data-dir", str(data.absolute())])
    body = ac._load_bundled_skills(data)["raw-memory"]
    assert body.count(commands["raw-memory"]) == 9
    assert body.count(commands["raw-vault"]) == 6
    assert f"``{commands['raw-memory']} memory-lint``" in body
    assert f"``{data.absolute()}/memory/MEMORY.md``" in body
    assert "description: Local personal memory via `raw-memory` CLI" in body
    fallback = setup._cli_skill_for_client(ac._FALLBACK_CLI_SKILL, data)
    assert fallback.count(commands["raw-memory"]) == 6
    assert f"``{data.absolute()}/memory/MEMORY.md``" in fallback
    assert "audit | pause" not in fallback


@pytest.mark.parametrize("client", ["codex", "claude_code", "gemini_cli", "opencode"])
def test_external_skill_binds_even_default_hub(home, client):
    data = home / ".local/share/context-hub-v2"
    ac.install_agent_mcp(client, data_dir=data, home_dir=home)
    skill = home / ac._find_client_spec(client).rel_skills_dir / "raw-memory/SKILL.md"
    body = skill.read_text()
    assert f"--data-dir {shlex.quote(str(data))} recall" in body
    assert str(data / "memory/MEMORY.md") in body


def test_existing_managed_skill_can_rebind_but_modified_skill_is_protected(home):
    first, second = home / "first", home / "second"
    skill = home / ".codex/skills/raw-memory/SKILL.md"
    skill.parent.mkdir(parents=True)
    legacy = ac._load_bundled_skills()["raw-memory"]
    skill.write_text(legacy)
    skill.with_name(".raw-memory.sha256").write_text(hashlib.sha256(skill.read_bytes()).hexdigest())
    for hub in (first, second):
        ac.install_agent_mcp("codex", home_dir=home, data_dir=hub)
        assert ac.connected_for_curation("codex", hub, home_dir=home)
        assert str(hub) in skill.read_text()
    assert not ac.connected_for_curation("codex", first, home_dir=home)
    skill.write_text("user changes")
    with pytest.raises(ValueError, match="SKILL.md"):
        ac.install_agent_mcp("codex", data_dir=first, home_dir=home)
    assert skill.read_text() == "user changes"


@pytest.mark.parametrize("control", ["\n", "\r", "\u2028"])
def test_skill_never_interpolates_line_breaks(home, control):
    with pytest.raises(ValueError, match="换行"):
        setup._cli_skill_for_client(ac._FALLBACK_CLI_SKILL, home / f"bad{control}line")
