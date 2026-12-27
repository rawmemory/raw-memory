"""The standalone control surface must never transfer ownership of an old macOS job."""

import plistlib
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_collectors import service
from context_eval import workbench_dream
from context_hub import dream_runner
from context_hub.store import HubStore

CONFIG = "/api/v1/dream/config"


@pytest.fixture
def desktop(monkeypatch, tmp_path, connect_test_agents):
    data = tmp_path / "store"
    home = tmp_path / "home-for-store"
    home.mkdir()
    root = tmp_path / "Demo Memory.app/Contents/Resources/runtime"
    cli = root / "bin/raw-memory"
    old = data / "runtime/bin/raw-memory"
    for path in (cli, old):
        path.parent.mkdir(parents=True)
        path.write_text("Synthetic executable, never run")
        path.chmod(0o700)
    (root / ".raw-memory-bundled").write_text("1\n")
    monkeypatch.setattr(sys, "prefix", str(root))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(data))
    monkeypatch.setenv("RAW_MEMORY_NATIVE_HOST", "1")
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    monkeypatch.setattr(
        dream_runner,
        "_which_cli",
        lambda name: str(home / "fake-codex") if name == "codex" else None,
    )
    calls = []
    x = SimpleNamespace(
        data=data,
        cli=cli,
        old=old,
        calls=calls,
        loaded=None,
        fail=[],
        root=root,
        plist=home / "Library/LaunchAgents/app.rawmemory.dream.plist",
        config=dream_runner.dream_config_path(data),
        connect=lambda: connect_test_agents(data, "codex"),
    )

    def fake(args, *, system_binary=False):
        assert system_binary, "App operations must use the absolute system command"
        op = args[0]
        calls.append(op)
        if x.fail and x.fail[0] == op:
            x.fail.pop(0)
            return 5, "", "Synthetic macOS failure"
        if op == "print":
            return (0, x.loaded, "") if x.loaded is not None else (113, "", "unregistered")
        assert args[1:] == [service._launchctl_domain(), str(x.plist)]
        if op == "bootstrap":
            assert x.loaded is None
            obj = plistlib.loads(x.plist.read_bytes())
            assert obj["ProgramArguments"] == [
                str(cli),
                "--data-dir",
                str(data),
                "dream",
                "run",
                "--trigger",
                "scheduled",
                "--if-due",
            ]
            assert obj["RunAtLoad"] is False
            assert obj["EnvironmentVariables"]["RAW_MEMORY_STANDALONE_DREAM"] == "1"
            x.loaded = (
                f"path = {x.plist}\nprogram = {cli}\nRAW_MEMORY_STANDALONE_DREAM => 1"
                f"\nCONTEXT_HUB_DATA_DIR => {data}"
            )
        else:
            assert op == "bootout" and x.loaded and str(cli) in x.loaded
            x.loaded = None
        return 0, "", ""

    monkeypatch.setattr(service, "_run_launchctl", fake)
    monkeypatch.setattr(service, "sync_dream_launchagent", lambda **kw: pytest.fail("legacy sync"))
    with closing(HubStore(data)) as store:
        app = FastAPI()
        app.include_router(workbench_dream.build_dream_router(store))
        with TestClient(app) as client:
            x.client = client
            x.status = lambda: client.get(CONFIG).json()["scheduler"]
            x.edit = lambda action, **kw: client.post(
                CONFIG,
                json={
                    "schedule_action": action,
                    "schedule_revision": x.status()["schedule_revision"],
                    "enabled": action != "pause",
                    **kw,
                },
            )
            yield x


def test_bundle_startup_never_registers_even_without_warmup_flag(desktop, monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("RAW_MEMORY_DISABLE_WARMUP", raising=False)
    monkeypatch.setattr(
        workbench_dream.threading, "Thread", lambda **kwargs: pytest.fail("Unexpected startup job")
    )
    # Suppress the unrelated aggregate counter warmup without changing the
    # branch that used to install a nightly task at router construction.
    workbench_dream.build_dream_router(SimpleNamespace(in_memory=True, data_dir=desktop.data))
    assert not desktop.calls and not desktop.plist.exists()


def test_standalone_initial_state_and_ordinary_saves_do_not_register(desktop):
    d = desktop
    cfg = d.client.get(CONFIG).json()
    assert not cfg["config"]["enabled"] and cfg["scheduler"]["app_schedule"] == "off"
    assert cfg["scheduler"]["next_scheduled_run_ms"] is None
    for patch in (
        {},
        {"extraction_goal": "Short notes"},
        {"enabled": True, "schedule_hour": 4, "schedule_minute": 50, "auto_triage_noise": False},
    ):
        r = d.client.post(CONFIG, json=patch)
        assert r.status_code == 200 and not r.json()["config"]["enabled"]
        assert r.json()["launchagent_synced"] is None
    assert d.status()["schedule_label"] == "23:30"
    assert not d.plist.parent.exists() and not d.calls
    assert workbench_dream._try_sync_launchagent(d.data, {"enabled": True}) is None
    assert (
        d.client.post("/api/v1/dream/run-now", json={"dry_run": True}).json()["status"] == "dry_run"
    )
    assert not d.calls


def test_verified_app_enable_edit_stale_window_and_pause(desktop):
    d = desktop
    assert d.edit("enable").status_code == 409  # Installed CLI but no connection.
    d.connect()
    stale = d.status()["schedule_revision"]
    assert d.edit("enable", runner_mode="manual").status_code == 409
    assert (
        d.client.post(CONFIG, json={"schedule_action": "enable", "enabled": True}).status_code
        == 409
    )
    assert not d.calls and not d.plist.exists()
    r = d.edit("enable", schedule_hour=3, schedule_minute=0)
    assert r.status_code == 200, r.text
    assert r.json()["launchagent_synced"]["loaded"] and d.calls == ["print", "bootstrap"]
    assert d.status()["schedule_label"] == "03:00"
    before = d.plist.read_bytes()
    assert str(d.old).encode() not in before
    assert d.edit("reschedule", schedule_revision=stale, schedule_hour=6).status_code == 409
    assert (
        d.client.post(
            CONFIG, json={"extraction_goal": "Old choices", "schedule_revision": stale}
        ).status_code
        == 409
    )
    assert d.edit("reschedule", schedule_hour=3).status_code == 409
    assert (
        d.client.post(
            CONFIG, json={"enabled": False, "schedule_hour": 8, "lookback_hours": 18}
        ).status_code
        == 200
    )
    assert d.plist.read_bytes() == before and d.calls == ["print", "bootstrap"]
    assert d.edit("reschedule", schedule_hour=0, schedule_minute=15).status_code == 200
    assert (
        d.calls[-4:] == ["print", "bootout", "print", "bootstrap"]
        and d.status()["schedule_label"] == "00:15"
    )
    assert plistlib.loads(d.plist.read_bytes())["StartCalendarInterval"] == {
        "Hour": 0,
        "Minute": 15,
    }
    (Path.home() / ".codex/config.toml").unlink()
    assert d.edit("reschedule", schedule_hour=11).status_code == 409
    assert d.edit("pause").status_code == 200
    assert (
        d.calls[-3:] == ["print", "bootout", "print"] and not d.plist.exists() and d.loaded is None
    )
    assert not d.status()["enabled"] and d.status()["next_scheduled_run_ms"] is None
    assert (
        d.client.post("/api/v1/dream/run-now", json={"dry_run": True}).json()["status"] == "dry_run"
    )


@pytest.mark.parametrize(
    "failure",
    [
        "foreign",
        "corrupt",
        "linked",
        "linked-parent",
        "missing-marker",
        "missing-cli",
        "linked-cli",
        "other-data",
    ],
)
def test_refuse_ambiguous_service_or_bundle(desktop, failure, monkeypatch):
    d = desktop
    d.connect()
    if failure == "linked-parent":
        d.plist.parent.parent.mkdir()
        d.plist.parent.symlink_to(d.old.parent, target_is_directory=True)
    elif failure in {"foreign", "corrupt", "linked"}:
        d.plist.parent.mkdir(parents=True)
        if failure == "foreign":
            d.plist.write_bytes(
                plistlib.dumps({"Label": service.DREAM_LABEL, "ProgramArguments": [str(d.old)]})
            )
        elif failure == "corrupt":
            d.plist.write_bytes(b"not plist")
        else:
            d.plist.symlink_to(d.old)
    elif failure == "missing-marker":
        (d.root / ".raw-memory-bundled").unlink()
    elif failure == "other-data":
        monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(d.data.parent / "elsewhere"))
    else:
        d.cli.unlink()
        if failure == "linked-cli":
            d.cli.symlink_to(d.old)
    before = d.plist.read_bytes() if d.plist.is_file() else None
    assert d.status()["app_schedule"] in {"unavailable", "conflict"}
    assert not d.status()["enabled"]
    for action in ("enable", "reschedule", "pause"):
        assert d.edit(action).status_code == 409
    assert not d.calls and not d.config.exists()
    assert (d.plist.read_bytes() if d.plist.is_file() else None) == before


@pytest.mark.parametrize("failure", ["print", "loaded", "bootstrap"])
def test_first_enable_never_unloads_a_different_job(desktop, failure):
    d = desktop
    d.connect()
    if failure == "loaded":
        d.loaded = f"path = {d.plist}\nprogram = {d.old}"
    else:
        d.fail = [failure]
    r = d.edit("enable")
    assert r.status_code == 409
    assert "bootout" not in d.calls and not d.plist.exists() and not d.config.exists()


@pytest.mark.parametrize(
    "failure", ["bootout", "bootstrap", "other-program", "other-data", "rollback"]
)
def test_failed_schedule_edit_preserves_current_config_and_plist(desktop, failure):
    d = desktop
    d.connect()
    assert d.edit("enable").status_code == 200
    before = d.plist.read_bytes(), d.config.read_bytes()
    d.calls.clear()
    if failure == "other-program":
        d.loaded = f"path = {d.plist}\nprogram = {d.old}"
    elif failure == "other-data":
        d.loaded = d.loaded.replace(f"DATA_DIR => {d.data}", "DATA_DIR => /another/library")
    else:
        d.fail = ["bootstrap", "bootstrap"] if failure == "rollback" else [failure]
    r = d.edit("reschedule", schedule_hour=2, extraction_goal="Discard all edits on failure")
    assert r.status_code == 409 and before == (d.plist.read_bytes(), d.config.read_bytes())
    if failure in {"other-program", "other-data"}:
        assert d.calls == ["print"]
    elif failure == "rollback":
        assert "无法确认原任务已恢复" in r.json()["detail"]
    else:
        assert d.loaded is not None


@pytest.mark.parametrize("delay", [2, 25])
def test_wait_for_confirmed_service_exit_before_replacement(desktop, monkeypatch, delay):
    d = desktop
    d.connect()
    assert d.edit("enable").status_code == 200
    before = d.plist.read_bytes(), d.config.read_bytes()
    original = service._run_launchctl
    previous = d.loaded
    attempts = []

    def delayed(args, **kwargs):
        if args[0] == "print" and d.loaded is None and len(attempts) < delay:
            assert before == (d.plist.read_bytes(), d.config.read_bytes())
            attempts.append(1)
            return 0, previous, ""
        return original(args, **kwargs)

    monkeypatch.setattr(service, "_run_launchctl", delayed)
    monkeypatch.setattr(service.time, "sleep", lambda seconds: None)
    d.calls.clear()
    r = d.edit("reschedule", schedule_hour=2)
    if delay == 2:
        assert len(attempts) == 2 and r.status_code == 200
        assert d.status()["schedule_label"] == "02:30"
    else:
        assert r.status_code == 409 and "bootstrap" not in d.calls
        assert before == (d.plist.read_bytes(), d.config.read_bytes())


@pytest.mark.parametrize("when", ["before", "after"])
def test_foreign_file_appearing_during_publication_is_never_loaded_or_overwritten(
    desktop, monkeypatch, when
):
    d = desktop
    d.connect()
    original = service._atomic_write_plist
    foreign = plistlib.dumps({"Label": service.DREAM_LABEL, "ProgramArguments": [str(d.old)]})

    def racing(path, obj, **kwargs):
        path.parent.mkdir(parents=True, exist_ok=True)
        if when == "before":
            path.write_bytes(foreign)
        original(path, obj, **kwargs)
        if when == "after":
            path.write_bytes(foreign)

    monkeypatch.setattr(service, "_atomic_write_plist", racing)
    assert d.edit("enable").status_code == 409
    assert d.calls == ["print"] and not d.config.exists()
    assert d.plist.read_bytes() == foreign


@pytest.mark.parametrize("symlink", ["logs", "logs/dream.err.log", ".dream-settings.lock"])
def test_never_follow_log_or_config_lock_redirect(desktop, symlink):
    d = desktop
    d.connect()
    target = d.data / symlink
    target.parent.mkdir(parents=True, exist_ok=True)
    outside = d.data.parent / "not-selected"
    target.symlink_to(outside)
    assert d.edit("enable").status_code == 409
    assert not d.calls and not outside.exists() and not d.config.exists()


def test_non_bundled_saves_retain_service_sync(desktop, monkeypatch):
    d = desktop
    monkeypatch.setattr(sys, "prefix", str(d.data / "runtime"))
    captured = []
    monkeypatch.setattr(service, "sync_dream_launchagent", lambda **kwargs: captured.append(kwargs))
    assert d.client.post(CONFIG, json={"schedule_hour": 9, "lookback_hours": 18}).status_code == 200
    assert (
        len(captured) == 1 and captured[0]["load"] and captured[0]["config"]["schedule_hour"] == 9
    )
    assert "app_schedule" not in d.status() and not d.calls
