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
def test_standalone_codex_connection_respects_existing_files(tmp_path, use_default_agent_home, fixture):
    home = tmp_path / "home"
    use_default_agent_home(home)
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


def test_standalone_codex_skill_rewrites_bundled_runtime_commands(tmp_path, monkeypatch, use_default_agent_home):
    home = tmp_path / "home"
    home.mkdir()
    use_default_agent_home(home)
    runtime = tmp_path / "本地 Mac's Applications" / "Raw Memory Preview.app" / "Contents/Resources/runtime"
    bin_dir = runtime / "bin"
    bin_dir.mkdir(parents=True)
    (runtime / ".raw-memory-bundled").write_text("1\n")
    cli = bin_dir / "raw-memory"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    monkeypatch.setattr(setup.sys, "prefix", str(runtime))

    default_hub = home / ".local/share/context-hub-v2"
    from context_hub.dream_runner import cli_connected

    assert not cli_connected(default_hub, "codex")
    assert setup.connect_codex(home, default_hub) == 0
    assert cli_connected(default_hub, "codex")
    assert not cli_connected(home / "second-library", "codex")
    skill = home / ".codex/skills/raw-memory/SKILL.md"
    body = skill.read_text(encoding="utf-8")
    line = next(ln for ln in body.splitlines() if ' recall "<query>"' in ln)
    assert shlex.split(line) == [str(cli), "recall", "<query>", "--budget", "600"]


def test_standalone_mcp_and_hook_use_the_same_app_even_with_an_older_hub(tmp_path, monkeypatch):
    from context_eval import agent_connect as ac

    runtime = tmp_path / "New user's App.app" / "Contents/Resources/runtime"
    data = tmp_path / "prior library"
    old = data / "runtime/bin/raw-memory"
    new = runtime / "bin/raw-memory"
    for cli in (old, new):
        cli.parent.mkdir(parents=True)
        cli.write_text("#!/bin/sh\nexit 71\n")
        cli.chmod(0o700)
    (runtime / ".raw-memory-bundled").write_text("1\n")
    monkeypatch.setenv("PATH", str(old.parent))
    assert ac.resolve_mcp_command(data)[0] == str(old)
    monkeypatch.setattr(setup.sys, "prefix", str(runtime))
    assert ac.resolve_mcp_command(data)[0] == str(new)
    assert ac.build_mcp_server_entry(data)["command"] == str(new)
    assert ac.build_opencode_mcp_entry(data)["command"][0] == str(new)
    args = shlex.split(ac.build_hook_command(data, "claude"))
    assert args[:4] == [str(new), "--data-dir", str(data), "hook-context"]
    assert old.read_text() == "#!/bin/sh\nexit 71\n"
    new.unlink()
    with pytest.raises(ValueError):
        ac.resolve_mcp_command(data)
    new.symlink_to(old)
    with pytest.raises(ValueError):
        ac.resolve_mcp_command(data)


@pytest.mark.parametrize("enabled", [False, True])
def test_manual_workbench_has_no_automatic_schedulers(tmp_path, monkeypatch, enabled):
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
                kw["allow_collector_probes"],
                os.getenv("RAW_MEMORY_DISABLE_WARMUP"),
                os.getenv("RAWMEMORY_UPDATE_CHECK_DISABLED"),
            )
        )

    monkeypatch.setattr(workbench_mod, "create_workbench_app", create)
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_kw: None)
    args = ["workbench", "--data-dir", str(tmp_path)]
    assert setup.main(args + (["--enable-collector-probes"] if enabled else [])) == 0
    assert calls == [(tmp_path, False, enabled, "1", "1")]


def test_manual_workbench_stays_on_loopback():
    with pytest.raises(SystemExit) as err:
        setup.main(["workbench", "--host", "0.0.0.0"])
    assert err.value.code == 2


def test_first_launch_status_never_opens_sources_before_consent(tmp_path, monkeypatch):
    """A beta.9 clean boot attempted System Events from the window doctor."""
    from fastapi.testclient import TestClient

    from context_eval import workbench_channels_vault as channels

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    monkeypatch.setenv("RAWMEMORY_UPDATE_CHECK_DISABLED", "1")
    attempted = []

    def forbidden(*args, **kwargs):
        attempted.append("probe")
        raise AssertionError("A passive view must not open a private source")

    for cls in (
        channels.WindowFocusCollector,
        channels.BrowserHistoryCollector,
        channels.AIChatCollector,
        channels.AudioCollector,
        channels.ChatInboxCollector,
        channels.ClipContextCollector,
    ):
        monkeypatch.setattr(cls, "doctor", forbidden)
    monkeypatch.setattr(channels, "discover_audio_paths", forbidden)
    app = workbench_mod.create_workbench_app(
        tmp_path / "data", enable_plugin_scheduler=False, allow_collector_probes=False
    )
    with TestClient(app, base_url="http://127.0.0.1:19876") as client:
        for path in ("status", "status?refresh=true", "warehouse-summary",
                     "voice/icloud-policy", "voice/icloud-backfill"):
            result = client.get(f"/api/channels/{path}")
            assert result.status_code == 200
            if path.startswith("status"):
                doctors = result.json()["doctors"]
                assert set(doctors) == {"window", "browser", "audio", "chat", "clipcontext", "ai_chat"}
                assert all(d["collection_disabled"] and not d["available"] for d in doctors.values())
    assert not attempted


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


def test_standalone_requires_consent_before_startup_probes():
    sources = NATIVE / "Sources/RawMemoryApp"
    engine = (sources / "EngineManager.swift").read_text()
    state = (sources / "AppState.swift").read_text()
    vault = (sources / "VaultApprovalManager.swift").read_text()
    web = (sources / "WorkbenchWebView.swift").read_text()
    assert 'collectionEnabled ? ["--enable-collector-probes"] : []' in engine
    assert "if !isStandaloneCollectionPaused { _ = await refreshPermissionsAsync() }" in state
    assert "if !EngineManager.isStandalone { loadKeychainStatusIfNeeded() }" in vault
    assert "!StandaloneInstallationCheck.requested" in vault
    assert "owned === verifiedWorkbenchProcess" in engine
    assert "engineOnline && state.engine.canContactWorkbench" in web
    assert "guard state.engine.canContactWorkbench, let u = candidate" in web


@pytest.mark.parametrize("flag", ["--standlone", "--out-dir="])
def test_typo_cannot_silently_build_the_wrong_app(flag):
    result = subprocess.run(
        ["bash", NATIVE / "scripts/build_app.sh", flag],
        capture_output=True, timeout=5, check=False,
    )
    assert result.returncode == 2
    assert b"Building Swift release binary" not in result.stdout
