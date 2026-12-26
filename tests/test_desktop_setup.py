"""The standalone preview must not silently turn a sample into a real import."""

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from context_collectors import cli as collectors
from context_eval import desktop_setup as setup
from context_eval import workbench as workbench_mod
from context_hub import mobile_sync

NATIVE = Path(__file__).resolve().parents[1] / "native/RawMemoryApp"


@pytest.fixture(autouse=True)
def _restore_standalone_env():
    keys = ("RAW_MEMORY_DISABLE_WARMUP", "RAWMEMORY_UPDATE_CHECK_DISABLED")
    saved = {k: os.environ.get(k) for k in keys}
    try:
        yield
    finally:
        for k, val in saved.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val


def test_disposable_sample_never_opens_existing_hub(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    db = home / "hub.sqlite3"
    db.write_bytes(b"leave alone")
    env = {
        "HOME": str(home),
        "CONTEXT_HUB_DATA_DIR": str(home),
        "PATH": "",
        "TMPDIR": str(tmp_path),
        "RAW_MEMORY_DISABLE_WARMUP": "1",
    }
    subprocess.run(
        [sys.executable, "-IB", "-m", "context_eval.desktop_setup", "sample"],
        cwd=tmp_path,
        env=env,
        check=True,
        timeout=25,
    )
    assert list(home.iterdir()) == [db]
    assert db.read_bytes() == b"leave alone"
    assert not list(tmp_path.glob("raw-memory-demo-*"))


@pytest.mark.parametrize("fixture", ["symlink", "custom", "paused", "broken", "mcp", "new"])
def test_standalone_codex_connection_respects_existing_files(tmp_path, monkeypatch, fixture):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    hub = home / "hub"
    codex = home / ".codex"
    skills = codex / "skills"
    skill = skills / "raw-memory" / "SKILL.md"
    codex.mkdir(parents=True)
    config = codex / "config.toml"
    config.write_text('model = "keep"\n')
    expected = setup.PROTECTED
    if fixture == "symlink":
        skills.symlink_to(tmp_path, target_is_directory=True)
    elif fixture == "custom":
        skill.parent.mkdir(parents=True)
        skill.write_text("user content")
    elif fixture == "paused":
        hub.mkdir()
        (hub / "agent_pause_snapshot.json").write_text('{"paused":true}')
    elif fixture == "broken":
        config.write_text("[")
    elif fixture == "mcp":
        config.write_text('[mcp_servers.raw-memory]\ncommand = "keep"\n')
        expected = setup.EXISTING
    else:
        expected = 0
    original = config.read_bytes()
    assert setup.connect_codex(home, hub) == expected
    assert config.read_bytes() == original
    assert not (hub / "hub.sqlite3").exists()
    if fixture == "new":
        before = skill.read_bytes()
        assert setup.connect_codex(home, hub) == setup.EXISTING
        assert skill.read_bytes() == before
        assert skill.with_name(".raw-memory.sha256").is_file()
    elif fixture == "custom":
        assert skill.read_text() == "user content"
    else:
        assert not skill.exists()


def test_standalone_codex_skill_rewrites_bundled_runtime_commands(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    runtime = tmp_path / "本地 Mac's Applications" / "Raw Memory Preview.app" / "Contents/Resources/runtime"
    bin_dir = runtime / "bin"
    bin_dir.mkdir(parents=True)
    (runtime / ".raw-memory-bundled").write_text("1\n")
    cli = bin_dir / "raw-memory"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    monkeypatch.setattr(setup.sys, "prefix", str(runtime))

    default_hub = home / ".local/share/context-hub-v2"
    assert setup.connect_codex(home, default_hub) == 0
    skill = home / ".codex/skills/raw-memory/SKILL.md"
    body = skill.read_text(encoding="utf-8")
    line = next(ln for ln in body.splitlines() if ' recall "<query>"' in ln)
    assert shlex.split(line) == [str(cli), "recall", "<query>", "--budget", "600"]


def test_manual_workbench_has_no_automatic_schedulers(tmp_path, monkeypatch):
    import uvicorn

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("RAW_MEMORY_DISABLE_WARMUP", raising=False)
    monkeypatch.delenv("RAWMEMORY_UPDATE_CHECK_DISABLED", raising=False)
    calls = []

    def create(root, **kw):
        calls.append(
            (
                root,
                kw["enable_plugin_scheduler"],
                os.getenv("RAW_MEMORY_DISABLE_WARMUP"),
                os.getenv("RAWMEMORY_UPDATE_CHECK_DISABLED"),
            )
        )

    monkeypatch.setattr(workbench_mod, "create_workbench_app", create)
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_kw: None)
    assert setup.main(["workbench", "--data-dir", str(tmp_path)]) == 0
    assert calls == [(tmp_path, False, "1", "1")]


def test_collector_opt_in_does_not_opt_in_to_mobile_sync_or_curation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("RAW_MEMORY_DISABLE_WARMUP", raising=False)
    monkeypatch.delenv("RAWMEMORY_UPDATE_CHECK_DISABLED", raising=False)
    monkeypatch.setattr(collectors, "_build_collectors", lambda *a, **kw: [])
    ticks = []

    def forbidden(*a, **kw):
        pytest.fail("Unexpected background processing")

    def run_tick(*args, **kw):
        kw["on_tick"]([])
        ticks.append(1)

    monkeypatch.setattr(collectors, "watch_collectors", run_tick)
    monkeypatch.setattr(collectors, "_BackgroundCurationDispatcher", forbidden)
    monkeypatch.setattr(mobile_sync, "sync_if_enabled", forbidden)
    assert setup.main(["watch-collect-only", "--data-dir", str(tmp_path)]) == 0
    assert ticks == [1]


def test_preview_gates_window_menu_and_automatic_capture():
    sources = NATIVE / "Sources/RawMemoryApp"
    app = (sources / "App.swift").read_text()
    state = (sources / "AppState.swift").read_text()
    engine = (sources / "EngineManager.swift").read_text()
    welcome = (sources / "StandaloneWelcomeView.swift").read_text()
    assert "if !appState.showWelcome" in app and app.count("LaunchSurface(state:") == 2
    # Wave 3E coexistence: signal handlers must be installed unconditionally BEFORE showWelcome gate.
    assert app.index("installTerminationSignalHandlers()") < app.index("if !appState.showWelcome")
    assert "guard !showWelcome, !didBootstrap" in state
    assert state.index("guard !standalonePortBusy") < state.index("engine.collectionEnabled = allowCollection")
    assert "guard engine.collectionEnabled else" in state
    assert "private var _collectionEnabled: Bool = !EngineManager.isStandalone" in engine
    assert "var collectionEnabled: Bool {" in engine
    assert "guard collectionEnabled else" in engine
    assert '"context_eval.desktop_setup", "workbench"' in engine
    assert '"context_eval.desktop_setup", "watch-collect-only"' in engine
    assert '"--asr-mode", "existing_only"' in engine
    # Wave 3E coexistence: parallel graceful child teardown stays intact.
    assert "terminateProcessesGracefully(" in engine
    assert "var allowCollection = false" in welcome
    assert "sampleVerified != true" in welcome
