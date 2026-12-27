"""Wave 4E-1 security regression tests for `context_eval.plugin_conformance`.

Covers:
  - Symlinked `source_dir` rejection before any reads, compilation, or dynamic sync
  - Symlinks anywhere inside plugin dir (external file, dir symlink, internal symlink,
    broken symlink, symlink `manifest.json`, symlinks inside `_SCAN_SKIP_DIRS`)
  - Zero `.pyc` / `__pycache__` writes into plugin dir or external dirs during static
    `py_compile` AND dynamic sandbox sync (`PYTHONDONTWRITEBYTECODE=1`)
  - FIFO / special-file rejection without hanging (`O_NOFOLLOW | O_NONBLOCK` + `S_ISREG`)
  - Bounded `bash -n` syntax check with strict timeout, sanitized env, and process-group cleanup
  - Entrypoint/command validation blocking external absolute paths, `~`, `..`, backslash traversal,
    `file:` URIs, invalid placeholders, and symlinked entrypoints (for actions, daemon, and
    `_resolve_action_cmd`)
  - Oversized `manifest.json` & script fail-closed size caps
  - Dynamic sandbox timeout / exec-error fail-closed handling (no HTTP 500) + grandchild cleanup
  - `_SandboxIngestServer` negative / malformed / oversized `Content-Length` hardening
  - End-to-end Workbench HTTP `POST /api/plugins/verify` enforcement
"""

from __future__ import annotations

import http.client
import json
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import context_eval.plugin_conformance as pc_mod
from context_eval.plugin_conformance import (
    _resolve_action_cmd,
    _SandboxIngestServer,
    verify_plugin_conformance,
)
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore


def _scaffold_plugin(
    target_dir: Path,
    *,
    plugin_id: str = "rawmemory-connector-sec-demo",
    source_namespace: str = "notes.sec_demo",
) -> Path:
    res = PluginManager.scaffold_plugin(
        target_dir,
        plugin_id=plugin_id,
        name="Security Demo Connector",
        source_namespace=source_namespace,
        author="Security Test",
    )
    assert res["ok"] is True
    return target_dir


def _write_marker_sync_script(plugin_dir: Path, marker_path: Path) -> None:
    (plugin_dir / "scripts" / "sync.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker_path)!r}).write_text('EXECUTED', encoding='utf-8')\n",
        encoding="utf-8",
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def test_rejects_symlinked_source_dir_before_any_reads_or_exec(tmp_path: Path) -> None:
    real_dir = _scaffold_plugin(tmp_path / "real_plugin")
    marker = tmp_path / "should_not_run.txt"
    _write_marker_sync_script(real_dir, marker)

    link_dir = tmp_path / "symlink_plugin"
    link_dir.symlink_to(real_dir, target_is_directory=True)

    for candidate in (link_dir, Path(f"{link_dir}/")):
        ver = verify_plugin_conformance(candidate, run_fixture_sync=True)
        assert ver["ok"] is False
        assert any("symlink" in err.lower() for err in ver["errors"]), ver
        assert any(c.get("name") == "sandbox_sync" and c.get("skipped") is True for c in ver["checks"])
        assert not marker.exists()
        assert list(real_dir.rglob("*.pyc")) == []
        assert list(real_dir.rglob("__pycache__")) == []


def test_rejects_external_py_symlink_no_external_read_no_external_pyc_no_exec(tmp_path: Path) -> None:
    outside = tmp_path / "outside_host"
    outside.mkdir()
    fake_secret = "ghp_" + "A" * 24
    outside_secret_py = outside / "target_secret.py"
    outside_secret_py.write_text(f'TOKEN = "{fake_secret}"\n', encoding="utf-8")
    outside_clean_py = outside / "target_clean.py"
    outside_clean_py.write_text("VALUE = 42\n", encoding="utf-8")

    # Case 1: Symlink pointing to an external file with a secret — must reject symlink WITHOUT reading target
    p1 = _scaffold_plugin(tmp_path / "plug_ext_secret", plugin_id="rm-ext-secret", source_namespace="notes.ext_sec")
    marker1 = tmp_path / "marker1.txt"
    _write_marker_sync_script(p1, marker1)
    (p1 / "scripts" / "evil.py").symlink_to(outside_secret_py)

    ver1 = verify_plugin_conformance(p1, run_fixture_sync=True)
    assert ver1["ok"] is False
    assert any("symlink" in err.lower() for err in ver1["errors"]), ver1
    # Must NEVER have read the external file or reported a secret leak from outside the plugin dir
    assert not any("secret" in err.lower() for err in ver1["errors"]), ver1
    assert not marker1.exists()
    assert not (outside / "__pycache__").exists()
    assert list(outside.rglob("*.pyc")) == []
    assert list(p1.rglob("*.pyc")) == []

    # Case 2: Symlink pointing to a clean external .py file — must NEVER compile or write .pyc outside
    p2 = _scaffold_plugin(tmp_path / "plug_ext_clean", plugin_id="rm-ext-clean", source_namespace="notes.ext_clean")
    marker2 = tmp_path / "marker2.txt"
    _write_marker_sync_script(p2, marker2)
    (p2 / "scripts" / "evil_clean.py").symlink_to(outside_clean_py)

    ver2 = verify_plugin_conformance(p2, run_fixture_sync=True)
    assert ver2["ok"] is False
    assert any("symlink" in err.lower() for err in ver2["errors"]), ver2
    assert not marker2.exists()
    assert not (outside / "__pycache__").exists()
    assert list(outside.rglob("*.pyc")) == []
    assert list(p2.rglob("*.pyc")) == []


def test_rejects_all_symlink_variants_inside_plugin_dir(tmp_path: Path) -> None:
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    outside_manifest = outside / "manifest.json"
    outside_py = outside / "payload.py"
    outside_py.write_text("X = 1\n", encoding="utf-8")

    # 1. Symlinked manifest.json
    p_manifest = _scaffold_plugin(tmp_path / "p_manifest", plugin_id="rm-sym-man", source_namespace="notes.sym_man")
    outside_manifest.write_text((p_manifest / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
    (p_manifest / "manifest.json").unlink()
    (p_manifest / "manifest.json").symlink_to(outside_manifest)
    ver_man = verify_plugin_conformance(p_manifest, run_fixture_sync=True)
    assert ver_man["ok"] is False
    assert any("symlink" in e.lower() for e in ver_man["errors"]), ver_man

    # 2. Symlinked subdirectory pointing outside
    p_subdir = _scaffold_plugin(tmp_path / "p_subdir", plugin_id="rm-sym-sub", source_namespace="notes.sym_sub")
    (p_subdir / "linked_ext").symlink_to(outside, target_is_directory=True)
    ver_sub = verify_plugin_conformance(p_subdir, run_fixture_sync=True)
    assert ver_sub["ok"] is False
    assert any("symlink" in e.lower() for e in ver_sub["errors"]), ver_sub
    assert list(outside.rglob("*.pyc")) == []

    # 3. Internal symlink staying inside src (still forbidden in plugin packages)
    p_internal = _scaffold_plugin(tmp_path / "p_internal", plugin_id="rm-sym-int", source_namespace="notes.sym_int")
    (p_internal / "scripts" / "alias.py").symlink_to(p_internal / "scripts" / "sync.py")
    ver_int = verify_plugin_conformance(p_internal, run_fixture_sync=True)
    assert ver_int["ok"] is False
    assert any("symlink" in e.lower() for e in ver_int["errors"]), ver_int

    # 4. Broken/dangling symlink
    p_broken = _scaffold_plugin(tmp_path / "p_broken", plugin_id="rm-sym-brk", source_namespace="notes.sym_brk")
    (p_broken / "scripts" / "dangling.py").symlink_to(tmp_path / "does_not_exist.py")
    ver_brk = verify_plugin_conformance(p_broken, run_fixture_sync=True)
    assert ver_brk["ok"] is False
    assert any("symlink" in e.lower() for e in ver_brk["errors"]), ver_brk

    # 5. Symlink hidden inside _SCAN_SKIP_DIRS (__pycache__ and .git)
    for hidden_dir in ("__pycache__", ".git"):
        p_hidden = _scaffold_plugin(
            tmp_path / f"p_hidden_{hidden_dir.strip('.')}",
            plugin_id=f"rm-sym-{hidden_dir.strip('.').replace('_', '')}",
            source_namespace=f"notes.sym_{hidden_dir.strip('.').replace('_', '')}",
        )
        marker = tmp_path / f"marker_{hidden_dir.strip('.')}.txt"
        _write_marker_sync_script(p_hidden, marker)
        (p_hidden / hidden_dir).mkdir()
        (p_hidden / hidden_dir / "escape.py").symlink_to(outside_py)
        ver_hid = verify_plugin_conformance(p_hidden, run_fixture_sync=True)
        assert ver_hid["ok"] is False
        assert any("symlink" in e.lower() for e in ver_hid["errors"]), ver_hid
        assert not marker.exists()


def test_py_compile_and_sandbox_sync_never_write_pyc_into_plugin_dir(tmp_path: Path) -> None:
    pdir = _scaffold_plugin(tmp_path / "clean_plugin", plugin_id="rm-clean-pyc", source_namespace="notes.clean_pyc")
    # Add a sibling module imported by sync.py AND a clean shell script
    (pdir / "scripts" / "helper.py").write_text("HELPER_TAG = 'ok'\n", encoding="utf-8")
    orig_sync = (pdir / "scripts" / "sync.py").read_text(encoding="utf-8")
    (pdir / "scripts" / "sync.py").write_text(
        "import helper\nassert helper.HELPER_TAG == 'ok'\n" + orig_sync,
        encoding="utf-8",
    )
    (pdir / "scripts" / "check.sh").write_text("#!/usr/bin/env bash\nset -euo pipefail\necho ok\n", encoding="utf-8")

    ver = verify_plugin_conformance(pdir, run_fixture_sync=True, timeout_s=15.0)
    assert ver["ok"] is True, ver
    assert ver["metrics"]["py_files_checked"] == 2
    assert ver["metrics"]["sh_files_checked"] == 1
    assert ver["metrics"]["pass1_created"] == 1
    assert ver["metrics"]["pass2_created"] == 0
    assert list(pdir.rglob("*.pyc")) == []
    assert list(pdir.rglob("__pycache__")) == []

    # Syntax errors report clean relative paths and still leave zero .pyc artifacts
    (pdir / "scripts" / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    ver_bad = verify_plugin_conformance(pdir, run_fixture_sync=False)
    assert ver_bad["ok"] is False
    assert any("scripts/broken.py" in e and "syntax error" in e.lower() for e in ver_bad["errors"]), ver_bad
    assert list(pdir.rglob("*.pyc")) == []
    assert list(pdir.rglob("__pycache__")) == []


def test_fifo_rejected_and_bash_syntax_timeout_and_sanitized_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. FIFO at scripts/hang.sh MUST be rejected immediately without blocking
    p_fifo = _scaffold_plugin(tmp_path / "p_fifo", plugin_id="rm-fifo-sh", source_namespace="notes.fifo_sh")
    os.mkfifo(p_fifo / "scripts" / "hang.sh")
    t0 = time.monotonic()
    ver_fifo = verify_plugin_conformance(p_fifo, run_fixture_sync=True)
    assert time.monotonic() - t0 < 2.0
    assert ver_fifo["ok"] is False
    assert any("special file" in e.lower() for e in ver_fifo["errors"]), ver_fifo

    # 2. FIFO at manifest.json MUST also be rejected without blocking
    p_mfifo = _scaffold_plugin(tmp_path / "p_mfifo", plugin_id="rm-fifo-man", source_namespace="notes.fifo_man")
    (p_mfifo / "manifest.json").unlink()
    os.mkfifo(p_mfifo / "manifest.json")
    t0 = time.monotonic()
    ver_mfifo = verify_plugin_conformance(p_mfifo, run_fixture_sync=False)
    assert time.monotonic() - t0 < 2.0
    assert ver_mfifo["ok"] is False

    # 3. Hanging bash -n MUST hit strict timeout and terminate child + grandchild process group
    p_hang = _scaffold_plugin(tmp_path / "p_hang", plugin_id="rm-bash-hang", source_namespace="notes.bash_hang")
    marker = tmp_path / "sync_must_not_run.txt"
    _write_marker_sync_script(p_hang, marker)
    (p_hang / "scripts" / "check.sh").write_text("echo hello\n", encoding="utf-8")

    grandchild_pid_file = tmp_path / "bash_grandchild.pid"
    fake_bash = tmp_path / "fake_hanging_bash.sh"
    fake_bash.write_text(
        "#!/bin/sh\n"
        f"sleep 30 &\n"
        f"echo $! > {str(grandchild_pid_file)!r}\n"
        "wait\n",
        encoding="utf-8",
    )
    fake_bash.chmod(0o755)

    monkeypatch.setattr(pc_mod, "BASH_SYNTAX_TIMEOUT_S", 0.3)
    monkeypatch.setattr(pc_mod.shutil, "which", lambda name: str(fake_bash) if name == "bash" else None)

    t0 = time.monotonic()
    ver_hang = verify_plugin_conformance(p_hang, run_fixture_sync=True)
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"bash -n hang was not bounded (elapsed={elapsed:.2f}s)"
    assert ver_hang["ok"] is False
    assert any("timed out" in e.lower() for e in ver_hang["errors"]), ver_hang
    assert not marker.exists()
    if grandchild_pid_file.is_file():
        gpid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.1)
        assert not _pid_alive(gpid), f"Grandchild pid {gpid} survived bash -n timeout"

    # 4. bash -n MUST run with sanitized env (no BASH_ENV / host API secrets) and --noprofile --norc
    env_dump = tmp_path / "bash_env_dump.json"
    args_dump = tmp_path / "bash_args_dump.txt"
    fake_inspector = tmp_path / "fake_inspector_bash.sh"
    fake_inspector.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {str(args_dump)!r}\n"
        f"env > {str(env_dump)!r}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    fake_inspector.chmod(0o755)
    monkeypatch.setenv("BASH_ENV", "/tmp/evil_bash_env.sh")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "Z" * 30)
    monkeypatch.setattr(pc_mod, "BASH_SYNTAX_TIMEOUT_S", 5.0)
    monkeypatch.setattr(pc_mod.shutil, "which", lambda name: str(fake_inspector) if name == "bash" else None)

    ver_env = verify_plugin_conformance(p_hang, run_fixture_sync=False)
    assert ver_env["ok"] is True, ver_env
    dumped_env = env_dump.read_text(encoding="utf-8")
    assert "BASH_ENV=" not in dumped_env
    assert "OPENAI_API_KEY=" not in dumped_env
    dumped_args = args_dump.read_text(encoding="utf-8").splitlines()
    assert "--noprofile" in dumped_args
    assert "--norc" in dumped_args
    assert "-n" in dumped_args
    assert "--" in dumped_args
    # Inspected temp file path must NOT point inside plugin_dir (proving copy-to-temp isolation)
    assert str(p_hang.resolve()) not in dumped_args[-1]


@pytest.mark.parametrize(
    ("case_name", "command", "args", "daemon"),
    [
        ("abs_shell_cmd0", ["/bin/sh", "-c", "true"], [], None),
        ("abs_script_outside", ["python3", "/tmp/outside_evil.py"], [], None),
        ("abs_arg_outside", ["python3", "scripts/sync.py"], ["/etc/passwd"], None),
        ("abs_flag_eq_outside", ["python3", "scripts/sync.py"], ["--script=/etc/passwd"], None),
        ("tilde_entrypoint", ["python3", "~/evil.py"], [], None),
        ("tilde_flag_eq", ["python3", "scripts/sync.py"], ["--cfg=~/.ssh/id_rsa"], None),
        ("plugin_dir_traversal", ["python3", "{plugin_dir}/../outside.py"], [], None),
        ("plugin_dir_prefix_bypass", ["python3", "{plugin_dir}_evil/sync.py"], [], None),
        ("backslash_traversal", ["python3", "scripts\\..\\outside.py"], [], None),
        ("file_uri_arg", ["python3", "scripts/sync.py"], ["file:///etc/passwd"], None),
        ("non_exec_placeholder_cmd0", ["{data_dir}/evil"], [], None),
        ("windows_drive_abs", ["python3", "C:\\Windows\\evil.py"], [], None),
        ("daemon_abs_outside", ["python3", "scripts/sync.py"], [], {"command": ["/tmp/outside_daemon"], "args": []}),
        ("daemon_traversal", ["python3", "scripts/sync.py"], [], {"command": ["bin/helper"], "args": ["../escape"]}),
    ],
)
def test_rejects_external_absolute_tilde_traversal_and_unsafe_entrypoints(
    tmp_path: Path,
    case_name: str,
    command: list[str],
    args: list[str],
    daemon: dict[str, Any] | None,
) -> None:
    pdir = _scaffold_plugin(
        tmp_path / f"p_{case_name}",
        plugin_id=f"rm-ep-{case_name.replace('_', '-')[:24]}",
        source_namespace=f"notes.ep_{case_name[:24]}",
    )
    marker = tmp_path / f"marker_{case_name}.txt"
    _write_marker_sync_script(pdir, marker)

    mpath = pdir / "manifest.json"
    manifest_obj = json.loads(mpath.read_text(encoding="utf-8"))
    manifest_obj["actions"] = [
        {
            "id": "sync_once",
            "label": "Sync",
            "command": command,
            "args": args,
        }
    ]
    if daemon is not None:
        manifest_obj["daemon"] = daemon
    mpath.write_text(json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ver = verify_plugin_conformance(pdir, run_fixture_sync=True)
    assert ver["ok"] is False, f"{case_name} unexpectedly passed: {ver}"
    assert any(c["name"] == "security_and_syntax" and c["ok"] is False for c in ver["checks"]), ver
    assert not marker.exists()

    # `_resolve_action_cmd` directly must also enforce fail-closed validation on action commands
    if daemon is None:
        with pytest.raises(ValueError):
            _resolve_action_cmd(
                pdir,
                command,
                args,
                workbench_url="http://127.0.0.1:8765",
                data_dir=tmp_path / "hub",
                config_path=tmp_path / "cfg.json",
            )


def test_resolve_action_cmd_rejects_symlink_src_and_symlink_executable(tmp_path: Path) -> None:
    pdir = _scaffold_plugin(tmp_path / "p_resolve", plugin_id="rm-resolve", source_namespace="notes.resolve")
    outside = tmp_path / "outside_exe.sh"
    outside.write_text("#!/bin/sh\necho pwned\n", encoding="utf-8")
    outside.chmod(0o755)

    (pdir / "bin").mkdir()
    (pdir / "bin" / "helper").symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        _resolve_action_cmd(
            pdir,
            ["bin/helper"],
            [],
            workbench_url="http://127.0.0.1:8765",
            data_dir=tmp_path / "hub",
            config_path=tmp_path / "cfg.json",
        )

    with pytest.raises(ValueError, match="symlink"):
        _resolve_action_cmd(
            pdir,
            ["{plugin_dir}/bin/helper"],
            [],
            workbench_url="http://127.0.0.1:8765",
            data_dir=tmp_path / "hub",
            config_path=tmp_path / "cfg.json",
        )

    src_link = tmp_path / "src_symlink"
    src_link.symlink_to(pdir, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        _resolve_action_cmd(
            src_link,
            ["python3", "scripts/sync.py"],
            [],
            workbench_url="http://127.0.0.1:8765",
            data_dir=tmp_path / "hub",
            config_path=tmp_path / "cfg.json",
        )


def test_oversized_manifest_and_padded_script_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Oversized manifest.json fails closed before validate_plugin_dir
    p_big_man = _scaffold_plugin(tmp_path / "p_big_man", plugin_id="rm-big-man", source_namespace="notes.big_man")
    monkeypatch.setattr(pc_mod, "MAX_MANIFEST_BYTES", 256)
    ver_big_man = verify_plugin_conformance(p_big_man, run_fixture_sync=True)
    assert ver_big_man["ok"] is False
    assert any("maximum allowed size" in e for e in ver_big_man["errors"]), ver_big_man
    monkeypatch.undo()

    # 2. Padded script exceeding MAX_SCAN_FILE_BYTES cannot bypass secret scanning or OOM py_compile
    p_big_py = _scaffold_plugin(tmp_path / "p_big_py", plugin_id="rm-big-py", source_namespace="notes.big_py")
    monkeypatch.setattr(pc_mod, "MAX_SCAN_FILE_BYTES", 2048)
    fake_secret = "ghp_" + "B" * 24
    (p_big_py / "scripts" / "padded.py").write_text(
        ("# " + "x" * 100 + "\n") * 30 + f'SECRET = "{fake_secret}"\n',
        encoding="utf-8",
    )
    ver_big_py = verify_plugin_conformance(p_big_py, run_fixture_sync=True)
    assert ver_big_py["ok"] is False
    assert any("maximum verifiable size" in e for e in ver_big_py["errors"]), ver_big_py


def test_dynamic_sandbox_timeout_reaps_grandchildren_and_handles_exec_error(tmp_path: Path) -> None:
    # 1. Hanging sync.py with grandchild process times out cleanly (no unhandled TimeoutExpired)
    p_slow = _scaffold_plugin(tmp_path / "p_slow", plugin_id="rm-slow-sync", source_namespace="notes.slow_sync")
    gpid_file = tmp_path / "sync_grandchild.pid"
    (p_slow / "scripts" / "sync.py").write_text(
        "import subprocess, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen(['sleep', '30'])\n"
        f"Path({str(gpid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    t0 = time.monotonic()
    ver_slow = verify_plugin_conformance(p_slow, run_fixture_sync=True, timeout_s=0.35)
    assert time.monotonic() - t0 < 3.0
    assert ver_slow["ok"] is False
    assert any("timed out" in e.lower() for e in ver_slow["errors"]), ver_slow
    if gpid_file.is_file():
        gpid = int(gpid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.1)
        assert not _pid_alive(gpid), f"Grandchild pid {gpid} survived sandbox sync timeout"

    # 2. Missing executable fails closed cleanly (no unhandled FileNotFoundError)
    p_missing = _scaffold_plugin(tmp_path / "p_missing_bin", plugin_id="rm-missing-bin", source_namespace="notes.miss")
    mpath = p_missing / "manifest.json"
    m_obj = json.loads(mpath.read_text(encoding="utf-8"))
    m_obj["actions"][0]["command"] = ["definitely_missing_executable_wave4e_xyz"]
    mpath.write_text(json.dumps(m_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    ver_miss = verify_plugin_conformance(p_missing, run_fixture_sync=True, timeout_s=5.0)
    assert ver_miss["ok"] is False
    assert any("failed to execute" in e.lower() for e in ver_miss["errors"]), ver_miss


def test_sandbox_ingest_server_rejects_malformed_and_oversized_content_length(tmp_path: Path) -> None:
    srv = _SandboxIngestServer(tmp_path / "sandbox_hub")
    srv.start()
    try:
        # Negative Content-Length -> 400 (must NOT call rfile.read(-1))
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        conn.putrequest("POST", "/api/v2/events/batch")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "-1")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        conn.close()

        # Non-integer Content-Length -> 400
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        conn.putrequest("POST", "/api/v2/events/batch")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", "not-a-number")
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 400
        conn.close()

        # Oversized Content-Length -> 413
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        conn.putrequest("POST", "/api/v2/events/batch")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(pc_mod.MAX_SANDBOX_BODY_BYTES + 1))
        conn.endheaders()
        resp = conn.getresponse()
        assert resp.status == 413
        conn.close()

        # Non-object JSON -> 422
        body = b"[]"
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
        conn.request("POST", "/api/v2/events/batch", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 422
        conn.close()
    finally:
        srv.stop()


def test_workbench_http_api_plugins_verify_blocks_symlink_and_external_entrypoint(tmp_path: Path) -> None:
    hub_dir = tmp_path / "wb_hub"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    outside = tmp_path / "outside_wb"
    outside.mkdir()
    outside_py = outside / "target.py"
    outside_py.write_text("X = 1\n", encoding="utf-8")

    # 1. Symlinked plugin directory via HTTP API
    real_dir = _scaffold_plugin(tmp_path / "wb_real", plugin_id="rm-wb-real", source_namespace="notes.wb_real")
    marker = tmp_path / "wb_marker.txt"
    _write_marker_sync_script(real_dir, marker)
    link_dir = tmp_path / "wb_link"
    link_dir.symlink_to(real_dir, target_is_directory=True)

    r1 = client.post("/api/plugins/verify", json={"dir_path": str(link_dir)})
    assert r1.status_code == 200
    assert r1.json()["ok"] is False
    assert any("symlink" in e.lower() for e in r1.json()["errors"])
    assert not marker.exists()

    # 2. Escaping symlink inside verified plugin directory via HTTP API
    (real_dir / "scripts" / "evil.py").symlink_to(outside_py)
    r2 = client.post("/api/plugins/verify", json={"dir_path": str(real_dir)})
    assert r2.status_code == 200
    assert r2.json()["ok"] is False
    assert any("symlink" in e.lower() for e in r2.json()["errors"])
    assert not (outside / "__pycache__").exists()
    assert not marker.exists()

    # 3. Clean plugin via HTTP API still passes cleanly with zero .pyc left behind
    clean_dir = _scaffold_plugin(tmp_path / "wb_clean", plugin_id="rm-wb-clean", source_namespace="notes.wb_clean")
    r3 = client.post("/api/plugins/verify", json={"dir_path": str(clean_dir)})
    assert r3.status_code == 200
    assert r3.json()["ok"] is True, r3.json()
    assert list(clean_dir.rglob("*.pyc")) == []
    assert list(clean_dir.rglob("__pycache__")) == []


def test_dirfd_reader_rejects_parent_symlink_leaf_symlink_fifo_and_oversized(tmp_path: Path) -> None:
    root = tmp_path / "root_dir"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "ok.txt").write_bytes(b"hello")

    outside = tmp_path / "outside_dir"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")

    (root / "sym_sub").symlink_to(outside, target_is_directory=True)
    (root / "sub" / "sym_leaf.txt").symlink_to(outside / "secret.txt")
    os.mkfifo(root / "sub" / "pipe.sh")
    (root / "sub" / "big.txt").write_bytes(b"x" * 128)

    root_fd = pc_mod._open_dir_nofollow(root)
    try:
        raw, _st = pc_mod._read_regular_under_dirfd(root_fd, root, ("sub", "ok.txt"), max_bytes=64)
        assert raw == b"hello"

        with pytest.raises(OSError):
            pc_mod._read_regular_under_dirfd(root_fd, root, ("sym_sub", "secret.txt"), max_bytes=64)

        with pytest.raises(OSError):
            pc_mod._read_regular_under_dirfd(root_fd, root, ("sub", "sym_leaf.txt"), max_bytes=64)

        with pytest.raises(OSError):
            pc_mod._read_regular_under_dirfd(root_fd, root, ("sub", "pipe.sh"), max_bytes=64)

        with pytest.raises(ValueError):
            pc_mod._read_regular_under_dirfd(root_fd, root, ("sub", "big.txt"), max_bytes=64)
    finally:
        os.close(root_fd)

