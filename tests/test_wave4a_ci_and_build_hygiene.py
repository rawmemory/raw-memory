"""Wave 4A-1 CI, Codesign, Diagnostics & Makefile Atomic Swap Hardening Suite.

Covers:
  - P1-P1 (`.github/workflows/ci.yml` & `project-auto-add.yml`): top-level `concurrency`,
    per-job `timeout-minutes`, least-privilege `permissions`, and `swift test` (+ release)
    execution in `macos-app` gated cleanly on `swift package dump-package` test targets.
  - P1-P2 (`native/RawMemoryApp/scripts/build_app.sh`): Developer ID `--timestamp` +
    inside-out nested Mach-O & bundle signing replacing deprecated `--deep` signing,
    keeping ad-hoc signing and `codesign --verify --deep --strict` intact, plus
    `bash -n` and `shellcheck -S warning` clean checks.
  - P1-P3 (`scripts/diagnostics.sh`): `_NoRedirects` on `_LOOPBACK_OPENER`, 1 MiB
    streamed response cap (both declared `Content-Length` and chunked/unannounced bodies),
    `${TMPDIR:-/tmp}` default `mktemp` output path with mode `0o600`, plus `bash -n` and
    `shellcheck -S warning` clean checks.
  - P2-P4 (`Makefile` `app-install`): atomic stage -> verify (`Info.plist` + `codesign`)
    -> swap -> cleanup / rollback inside `/Applications` (or `RAW_MEMORY_APPS_DIR`),
    plus symlink refusal and zero destructive pre-copy `rm -rf`.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
AUTO_ADD_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "project-auto-add.yml"
BUILD_APP_SCRIPT = REPO_ROOT / "native" / "RawMemoryApp" / "scripts" / "build_app.sh"
DIAGNOSTICS_SCRIPT = REPO_ROOT / "scripts" / "diagnostics.sh"
MAKEFILE = REPO_ROOT / "Makefile"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_makefile_target(makefile_text: str, target_name: str) -> str:
    lines = makefile_text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{target_name}:"))
    collected = [lines[start]]
    for ln in lines[start + 1 :]:
        if ln.startswith("\t") or ln.strip() == "":
            collected.append(ln)
        else:
            break
    return "\n".join(collected)


def _extract_makefile_atomic_swap_cmd(makefile_text: str) -> str:
    recipe = _extract_makefile_target(makefile_text, "app-install")
    lines = recipe.splitlines()
    swap_lines: list[str] = []
    in_swap = False
    for ln in lines[1:]:
        stripped = ln.lstrip("\t")
        if not in_swap and "RAW_MEMORY_APPS_DIR" in stripped:
            in_swap = True
            if stripped.startswith("@"):
                stripped = stripped[1:]
        if in_swap:
            swap_lines.append(stripped)
            if not stripped.endswith("\\"):
                break
    assert swap_lines, "Could not locate atomic swap command block in Makefile app-install"
    return "\n".join(swap_lines).replace("$$", "$")


def _extract_shell_function(script_text: str, func_name: str) -> str:
    pattern = re.compile(rf"^{re.escape(func_name)}\(\)\s*\{{", re.MULTILINE)
    m = pattern.search(script_text)
    assert m is not None, f"Missing shell function {func_name}()"
    lines = script_text[m.start() :].splitlines()
    collected: list[str] = []
    for ln in lines:
        collected.append(ln)
        if ln.strip() == "}":
            break
    assert collected and collected[-1].strip() == "}", f"Unclosed shell function {func_name}()"
    return "\n".join(collected)


@contextlib.contextmanager
def _serve_diagnostics_mock(handler_cls: type[http.server.BaseHTTPRequestHandler]):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# P1-P1: GitHub Actions CI & Project Auto-Add Workflow Hardening
# ---------------------------------------------------------------------------


def test_ci_workflow_concurrency_timeouts_permissions_and_swift_test_gate() -> None:
    ci_yaml = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(ci_yaml, dict)

    # Least-privilege permissions
    assert ci_yaml.get("permissions") == {"contents": "read"}

    # Concurrency cancels duplicate PR runs while keeping full main push runs intact
    concurrency = ci_yaml.get("concurrency")
    assert isinstance(concurrency, dict), "ci.yml must define top-level concurrency"
    group = str(concurrency.get("group") or "")
    assert "github.workflow" in group
    assert "github.event.pull_request.number" in group
    assert "github.ref" in group
    assert concurrency.get("cancel-in-progress") == "${{ github.event_name == 'pull_request' }}"

    # Explicit timeout-minutes on ALL 4 jobs
    expected_timeouts = {
        "python-and-guards": 35,
        "remote-mcp-edge": 10,
        "macos-app": 25,
        "browser-extension": 15,
    }
    jobs = ci_yaml.get("jobs") or {}
    assert set(jobs.keys()) == set(expected_timeouts.keys())
    for job_name, expected_min in expected_timeouts.items():
        job = jobs[job_name]
        timeout_val = job.get("timeout-minutes")
        assert isinstance(timeout_val, int) and timeout_val == expected_min, (
            f"Expected timeout-minutes={expected_min} on job {job_name}, got {timeout_val!r}"
        )

    # macos-app runs build_app.sh, L8 ad-hoc check, AND Debug+Release swift test when testTarget exists
    macos_steps = jobs["macos-app"]["steps"]
    swift_test_step = next(
        (s for s in macos_steps if "swift test" in str(s.get("run") or "")),
        None,
    )
    assert swift_test_step is not None, "macos-app job must include a swift test step"
    assert swift_test_step.get("working-directory") == "native/RawMemoryApp"
    run_body = str(swift_test_step["run"])
    assert "swift package dump-package" in run_body
    assert re.search(r"(?m)^\s*swift test\s*$", run_body)
    assert re.search(r"(?m)^\s*swift test -c release\s*$", run_body)

    # Behaviorally verify the dump-package Python detector snippet on 0-test, 1-test, and malformed JSON
    m = re.search(r"python3 -c '([^']+)'", run_body)
    assert m is not None, "Expected inline python3 dump-package parser in macos-app swift test step"
    py_snippet = m.group(1)

    no_tests = subprocess.run(
        [sys.executable, "-c", py_snippet],
        input=json.dumps({"targets": [{"name": "RawMemoryApp", "type": "executable"}]}),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert no_tests.stdout.strip() == "0"

    with_tests = subprocess.run(
        [sys.executable, "-c", py_snippet],
        input=json.dumps(
            {
                "targets": [
                    {"name": "RawMemoryApp", "type": "executable"},
                    {"name": "RawMemoryAppTests", "type": "test"},
                ]
            }
        ),
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
    )
    assert with_tests.stdout.strip() == "1"

    bad_json = subprocess.run(
        [sys.executable, "-c", py_snippet],
        input="{not-valid-json",
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert bad_json.returncode != 0


def test_project_auto_add_workflow_concurrency_timeout_and_permissions() -> None:
    auto_yaml = yaml.safe_load(AUTO_ADD_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(auto_yaml, dict)
    assert auto_yaml.get("permissions") == {}

    concurrency = auto_yaml.get("concurrency")
    assert isinstance(concurrency, dict), "project-auto-add.yml must define concurrency"
    assert "project-auto-add" in str(concurrency.get("group") or "")
    assert concurrency.get("cancel-in-progress") is False

    job = auto_yaml["jobs"]["add-to-project"]
    assert job.get("permissions") == {}
    assert job.get("timeout-minutes") == 5
    assert job.get("if") == "vars.PROJECT_URL != ''"


# ---------------------------------------------------------------------------
# P1-P2: build_app.sh (--timestamp, no deprecated --deep, inside-out signing)
# ---------------------------------------------------------------------------


def test_build_app_sh_syntax_shellcheck_and_codesign_contract() -> None:
    subprocess.run(["bash", "-n", str(BUILD_APP_SCRIPT)], check=True, timeout=10)
    if shutil.which("shellcheck"):
        sc = subprocess.run(
            ["shellcheck", "-S", "warning", str(BUILD_APP_SCRIPT)],
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        assert sc.returncode == 0, f"shellcheck warnings/errors in build_app.sh:\n{sc.stdout}\n{sc.stderr}"

    script = BUILD_APP_SCRIPT.read_text(encoding="utf-8")

    # Never invoke `codesign` with `--deep` during signing (only `--verify --deep --strict`)
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if "codesign" in stripped and "--sign" in stripped:
            assert "--deep" not in stripped, f"Deprecated --deep used in codesign signing line: {stripped}"

    # Developer ID signing must include --timestamp and --options runtime
    assert (
        'codesign --force --timestamp --options runtime --entitlements "${ENTITLEMENTS_PATH}" '
        '--sign "${IDENTITY}" "${APP_BUNDLE}"' in script
    )
    # Ad-hoc signing keeps entitlements without --deep
    assert 'codesign --force --entitlements "${ENTITLEMENTS_PATH}" --sign - "${APP_BUNDLE}"' in script
    # Final verification still uses --verify --deep --strict
    assert 'codesign --verify --deep --strict "${APP_BUNDLE}"' in script


@pytest.mark.parametrize("sign_mode,sign_id", [
    ("release", "Developer ID Application: Example Corp (TEAM123456)"),
    ("adhoc", "-"),
])
def test_build_app_sh_inside_out_nested_signing_order_and_flags(
    tmp_path: Path,
    sign_mode: str,
    sign_id: str,
) -> None:
    script = BUILD_APP_SCRIPT.read_text(encoding="utf-8")
    fn_src = _extract_shell_function(script, "sign_nested_code_inside_out")

    # Build a synthetic .app bundle with nested Mach-O binaries, frameworks, appex, text, and symlinks
    app_bundle = tmp_path / "Raw Memory.app"
    contents = app_bundle / "Contents"
    main_exec = contents / "MacOS" / "RawMemoryApp"
    helper_bin = contents / "Helpers" / "nested_helper"
    fw_dir = contents / "Frameworks" / "Sample.framework"
    fw_bin = fw_dir / "Versions" / "A" / "Sample"
    appex_dir = contents / "PlugIns" / "Widget.appex"
    appex_bin = appex_dir / "Contents" / "MacOS" / "Widget"
    plain_txt = contents / "Resources" / "readme.txt"
    sym_bin = contents / "Resources" / "helper_link"
    entitlements = tmp_path / "RawMemoryApp.entitlements"
    entitlements.write_text("<plist/>", encoding="utf-8")

    for p in (main_exec, helper_bin, fw_bin, appex_bin, plain_txt):
        p.parent.mkdir(parents=True, exist_ok=True)
    main_exec.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    helper_bin.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 32)
    fw_bin.write_bytes(b"\xfe\xed\xfa\xcf" + b"\x00" * 32)
    appex_bin.write_bytes(b"\xca\xfe\xba\xbe" + b"\x00" * 32)
    plain_txt.write_text("not a mach-o binary\n", encoding="utf-8")
    sym_bin.symlink_to(helper_bin)

    # Stub codesign recording each invocation as a JSON array of argv (use /bin/sh wrapper so
    # paths containing spaces in sys.executable never break Unix #! shebang parsing).
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    log_path = tmp_path / "codesign.jsonl"
    mock_codesign = stub_bin / "codesign"
    mock_codesign.write_text(
        "#!/bin/sh\n"
        f'exec "{sys.executable}" -c '
        '"import json, os, sys; '
        "open(os.environ['CODESIGN_LOG'], 'a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\" "
        '"$@"\n',
        encoding="utf-8",
    )
    mock_codesign.chmod(0o755)

    outer_cmd = (
        'codesign --force --timestamp --options runtime --entitlements "$ENT" --sign "$SIGN_ID" "$APP"'
        if sign_mode == "release"
        else 'codesign --force --entitlements "$ENT" --sign - "$APP"'
    )
    harness = (
        "set -euo pipefail\n"
        f"{fn_src}\n"
        'sign_nested_code_inside_out "$CONTENTS" "$MAIN_EXEC" "$SIGN_ID" "$SIGN_MODE"\n'
        f"{outer_cmd}\n"
    )
    res = subprocess.run(
        ["bash", "-c", harness],
        env={
            **os.environ,
            "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "CODESIGN_LOG": str(log_path),
            "CONTENTS": str(contents),
            "MAIN_EXEC": str(main_exec),
            "SIGN_ID": sign_id,
            "SIGN_MODE": sign_mode,
            "ENT": str(entitlements),
            "APP": str(app_bundle),
        },
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, f"Harness failed: {res.stderr}"

    calls = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    targets = [Path(argv[-1]) for argv in calls]

    # Zero --deep flags anywhere during signing
    assert all("--deep" not in argv for argv in calls)

    # Non-Mach-O files, symlinks, and main_exec are NOT individually signed
    assert plain_txt not in targets
    assert sym_bin not in targets
    assert main_exec not in targets

    # All nested Mach-O binaries and nested bundles are signed BEFORE the outer .app
    expected_nested_bins = {helper_bin, fw_bin, appex_bin}
    expected_nested_bundles = {fw_dir, appex_dir}
    assert expected_nested_bins.issubset(set(targets))
    assert expected_nested_bundles.issubset(set(targets))
    assert targets[-1] == app_bundle

    # Inside-out ordering: internal Mach-O signed before its enclosing nested bundle, and all before .app
    assert targets.index(fw_bin) < targets.index(fw_dir) < targets.index(app_bundle)
    assert targets.index(appex_bin) < targets.index(appex_dir) < targets.index(app_bundle)
    assert targets.index(helper_bin) < targets.index(app_bundle)

    # Only the outer .app gets --entitlements; nested binaries/bundles NEVER get top-level TCC entitlements
    for argv in calls[:-1]:
        assert "--entitlements" not in argv
    assert "--entitlements" in calls[-1]

    # Release vs ad-hoc flag verification
    for argv in calls:
        if sign_mode == "release":
            assert "--timestamp" in argv
            assert "--options" in argv and "runtime" in argv
            assert sign_id in argv
        else:
            assert "--timestamp" not in argv
            assert "--options" not in argv
            assert "-" in argv


# ---------------------------------------------------------------------------
# P1-P3: scripts/diagnostics.sh (_NoRedirects, 1 MiB cap, ${TMPDIR:-/tmp})
# ---------------------------------------------------------------------------


def test_diagnostics_sh_syntax_shellcheck_no_redirects_1mib_cap_and_tmpdir(tmp_path: Path) -> None:
    subprocess.run(["bash", "-n", str(DIAGNOSTICS_SCRIPT)], check=True, timeout=10)
    if shutil.which("shellcheck"):
        sc = subprocess.run(
            ["shellcheck", "-S", "warning", str(DIAGNOSTICS_SCRIPT)],
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        assert sc.returncode == 0, f"shellcheck warnings/errors in diagnostics.sh:\n{sc.stdout}\n{sc.stderr}"

    script_text = DIAGNOSTICS_SCRIPT.read_text(encoding="utf-8")
    assert "class _NoRedirects(urllib.request.HTTPRedirectHandler):" in script_text
    assert "_NoRedirects()" in script_text
    assert "MAX_HTTP_RESPONSE_BYTES = 1024 * 1024" in script_text
    assert "${TMPDIR:-/tmp}" in script_text
    assert 'mktemp "/tmp/' not in script_text

    # Behavioral server covering: (1) 302 redirect refusal, (2) declared >1 MiB body,
    # (3) chunked/unannounced >1 MiB stream, and (4) normal small JSON response.
    mode_state: dict[str, Any] = {"mode": "redirect", "redirect_target_hits": 0}

    class _DiagMockHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect-target":
                mode_state["redirect_target_hits"] += 1
                body = json.dumps({"leaked": "should_never_be_followed"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            mode = mode_state["mode"]
            if self.path == "/api/v2/health":
                if mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/redirect-target")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mode == "oversize_cl":
                    payload = b'{"pad":"' + (b"A" * (1024 * 1024 + 256)) + b'"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    with contextlib.suppress(OSError):
                        self.wfile.write(payload)
                    return
                if mode == "oversize_stream":
                    # No Content-Length header; stream > 1 MiB then close connection
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    with contextlib.suppress(OSError):
                        self.wfile.write(b'{"pad":"')
                        chunk = b"B" * 32768
                        for _ in range(34):  # 34 * 32 KiB = 1.0625 MiB > 1 MiB cap
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        self.wfile.write(b'"}')
                    return
                if mode == "ok":
                    body = json.dumps({"status": "ok", "service": "diag-mock"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    def _run_diag(port: int, *, out_file: Path | None, env_override: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess[str], Path]:
        env = {**os.environ, "HOME": str(tmp_path / "home")}
        if env_override is not None:
            for k, v in env_override.items():
                if v == "":
                    env.pop(k, None)
                else:
                    env[k] = v
        cmd = [
            "bash",
            str(DIAGNOSTICS_SCRIPT),
            "--data-dir",
            str(tmp_path / "data"),
            "--port",
            str(port),
            "--no-copy",
        ]
        if out_file is not None:
            cmd.extend(["--out", str(out_file)])
        res = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=20, check=True)
        if out_file is not None:
            return res, out_file
        m = re.search(r"^\s+(/\S+/rawmemory-diagnostics-\d{8}-\d{6}\.[A-Za-z0-9]+)\s*$", res.stdout, re.MULTILINE)
        assert m is not None, f"Could not extract output path from stdout:\n{res.stdout}"
        return res, Path(m.group(1))

    def _parse_report(path: Path) -> dict[str, Any]:
        raw = path.read_text(encoding="utf-8")
        lines = [ln for ln in raw.splitlines() if not ln.startswith("=== ")]
        return json.loads("\n".join(lines))

    with _serve_diagnostics_mock(_DiagMockHandler) as port:
        # 1. Redirect MUST be refused without ever hitting /redirect-target
        mode_state["mode"] = "redirect"
        _, redir_out = _run_diag(port, out_file=tmp_path / "redir.txt")
        redir_report = _parse_report(redir_out)
        assert mode_state["redirect_target_hits"] == 0, "_NoRedirects failed: redirect target was fetched!"
        assert redir_report["workbench_health"]["http_status"] == 0
        assert "redirect" in redir_report["workbench_health"]["payload"]["error"].lower()
        assert "should_never_be_followed" not in redir_out.read_text(encoding="utf-8")

        # 2. Declared Content-Length > 1 MiB MUST fail closed
        mode_state["mode"] = "oversize_cl"
        _, cl_out = _run_diag(port, out_file=tmp_path / "oversize_cl.txt")
        cl_report = _parse_report(cl_out)
        assert cl_report["workbench_health"]["http_status"] == 0
        assert "byte cap" in cl_report["workbench_health"]["payload"]["error"].lower()

        # 3. Unannounced streamed body > 1 MiB MUST fail closed
        mode_state["mode"] = "oversize_stream"
        _, stream_out = _run_diag(port, out_file=tmp_path / "oversize_stream.txt")
        stream_report = _parse_report(stream_out)
        assert stream_report["workbench_health"]["http_status"] == 0
        assert "byte cap" in stream_report["workbench_health"]["payload"]["error"].lower()

        # 4. Default output respects custom TMPDIR (including macOS-style trailing slash) with 0o600
        mode_state["mode"] = "ok"
        custom_tmp = tmp_path / "custom_tmpdir"
        custom_tmp.mkdir()
        res_tmp, created_tmp_path = _run_diag(
            port,
            out_file=None,
            env_override={"TMPDIR": str(custom_tmp) + "/"},
        )
        assert created_tmp_path.parent == custom_tmp
        assert "//rawmemory-diagnostics-" not in res_tmp.stdout
        assert stat.S_IMODE(created_tmp_path.stat().st_mode) == 0o600
        ok_report = _parse_report(created_tmp_path)
        assert ok_report["workbench_health"]["http_status"] == 200
        assert ok_report["workbench_health"]["payload"]["service"] == "diag-mock"

        # 5. Unset TMPDIR cleanly falls back to /tmp with 0o600
        created_fallback: Path | None = None
        try:
            _, created_fallback = _run_diag(port, out_file=None, env_override={"TMPDIR": ""})
            assert created_fallback.parent == Path("/tmp")
            assert stat.S_IMODE(created_fallback.stat().st_mode) == 0o600
        finally:
            if created_fallback is not None:
                created_fallback.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# P2-P4: Makefile app-install Atomic Stage, Verify, Swap & Rollback
# ---------------------------------------------------------------------------


def _make_fake_app(app_dir: Path, version: str) -> None:
    contents = app_dir / "Contents"
    macos = contents / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    (macos / "RawMemoryApp").write_text(f"binary-{version}\n", encoding="utf-8")
    (contents / "Info.plist").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>Version</key><string>{version}</string></dict></plist>\n',
        encoding="utf-8",
    )


def test_makefile_app_install_atomic_stage_verify_swap_and_rollback(tmp_path: Path) -> None:
    makefile_text = MAKEFILE.read_text(encoding="utf-8")
    recipe = _extract_makefile_target(makefile_text, "app-install")

    # Destructive pre-copy `rm -rf "/Applications/Raw Memory.app"` MUST be gone
    assert 'rm -rf "/Applications/Raw Memory.app"' not in recipe
    assert ".Raw Memory.app.staging." in recipe
    assert ".Raw Memory.app.prev." in recipe
    assert 'plutil -lint "$$STAGE_APP/Contents/Info.plist"' in recipe
    assert 'codesign --verify --deep --strict "$$STAGE_APP"' in recipe

    # Ordering inside app-install: orphan check -> stage copy -> plutil -> codesign -> prev backup -> swap -> launch
    assert recipe.index("find_orphans") < recipe.index('cp -RP "$$SRC_APP" "$$STAGE_APP"')
    assert recipe.index('cp -RP "$$SRC_APP" "$$STAGE_APP"') < recipe.index("plutil -lint")
    assert recipe.index("plutil -lint") < recipe.index("codesign --verify --deep --strict")
    assert recipe.index("codesign --verify --deep --strict") < recipe.index('mv "$$DST_APP" "$$PREV_APP"')
    assert recipe.index('mv "$$DST_APP" "$$PREV_APP"') < recipe.index('mv "$$STAGE_APP" "$$DST_APP"')
    assert recipe.index('mv "$$STAGE_APP" "$$DST_APP"') < recipe.index('open -a "/Applications/Raw Memory.app"')

    # `make -n app-install` parses cleanly and extracted swap shell passes `/bin/sh -n`
    dry = subprocess.run(["make", "-n", "app-install"], cwd=str(REPO_ROOT), text=True, capture_output=True, timeout=10)
    assert dry.returncode == 0, dry.stderr

    swap_cmd = _extract_makefile_atomic_swap_cmd(makefile_text)
    subprocess.run(["/bin/sh", "-n", "-c", swap_cmd], check=True, timeout=10)

    def _run_swap(
        case_dir: Path,
        *,
        existing_version: str | None = "v1",
        new_version: str = "v2",
        fail_plutil: bool = False,
        fail_codesign: bool = False,
        fail_cp: bool = False,
        fail_second_mv: bool = False,
        dst_is_symlink: bool = False,
    ) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
        work = case_dir / "repo"
        apps = case_dir / "Apps"
        stub = case_dir / "stub_bin"
        work.mkdir(parents=True)
        apps.mkdir(parents=True)
        stub.mkdir(parents=True)

        src_app = work / "dist" / "deliverables" / "macos-app" / "Raw Memory.app"
        _make_fake_app(src_app, new_version)

        dst_app = apps / "Raw Memory.app"
        victim = case_dir / "symlink_victim"
        if dst_is_symlink:
            victim.mkdir()
            (victim / "sentinel.txt").write_text("KEEP_ME", encoding="utf-8")
            dst_app.symlink_to(victim)
        elif existing_version is not None:
            _make_fake_app(dst_app, existing_version)

        # Stub plutil and codesign (cross-platform: works on both macOS and Ubuntu CI!)
        (stub / "plutil").write_text(
            "#!/bin/sh\n" + ("exit 1\n" if fail_plutil else "exit 0\n"),
            encoding="utf-8",
        )
        (stub / "plutil").chmod(0o755)

        (stub / "codesign").write_text(
            "#!/bin/sh\n" + ("exit 1\n" if fail_codesign else "exit 0\n"),
            encoding="utf-8",
        )
        (stub / "codesign").chmod(0o755)

        if fail_cp:
            # Simulate partial copy followed by ENOSPC failure
            (stub / "cp").write_text(
                "#!/bin/sh\n"
                'eval "dst=\\$$#"\n'
                'mkdir -p "$dst/Contents"\n'
                'echo "partial" > "$dst/Contents/partial"\n'
                "echo 'cp: No space left on device' >&2\n"
                "exit 1\n",
                encoding="utf-8",
            )
            (stub / "cp").chmod(0o755)

        if fail_second_mv:
            real_mv = shutil.which("mv") or "/bin/mv"
            mv_counter = case_dir / "mv_count.txt"
            (stub / "mv").write_text(
                "#!/bin/sh\n"
                f'n=$(cat "{mv_counter}" 2>/dev/null || echo 0)\n'
                "n=$((n + 1))\n"
                f'echo "$n" > "{mv_counter}"\n'
                'if [ "$n" -eq 2 ]; then\n'
                '  echo "mv: simulated swap failure" >&2\n'
                "  exit 1\n"
                "fi\n"
                f'exec "{real_mv}" "$@"\n',
                encoding="utf-8",
            )
            (stub / "mv").chmod(0o755)

        res = subprocess.run(
            ["/bin/sh", "-c", swap_cmd],
            cwd=str(work),
            env={
                **os.environ,
                "PATH": f"{stub}:{os.environ.get('PATH', '/usr/bin:/bin')}",
                "RAW_MEMORY_APPS_DIR": str(apps),
            },
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        return res, apps, victim

    # 1. Happy-path upgrade: v1 -> v2, zero staging/prev residue
    r_ok, apps_ok, _ = _run_swap(tmp_path / "case_ok", existing_version="v1", new_version="v2")
    assert r_ok.returncode == 0, r_ok.stderr
    assert "v2" in (apps_ok / "Raw Memory.app" / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert not list(apps_ok.glob(".Raw Memory.app.*"))

    # 2. Fresh install (no existing app): installs v2 cleanly
    r_fresh, apps_fresh, _ = _run_swap(tmp_path / "case_fresh", existing_version=None, new_version="v2")
    assert r_fresh.returncode == 0, r_fresh.stderr
    assert "v2" in (apps_fresh / "Raw Memory.app" / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert not list(apps_fresh.glob(".Raw Memory.app.*"))

    # 3. Mid-copy failure (ENOSPC): preserves v1 intact and cleans partial staging dir
    r_cp, apps_cp, _ = _run_swap(tmp_path / "case_cp_fail", existing_version="v1", fail_cp=True)
    assert r_cp.returncode != 0
    assert "v1" in (apps_cp / "Raw Memory.app" / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert not list(apps_cp.glob(".Raw Memory.app.*"))

    # 4. Invalid staged Info.plist: preserves v1 intact and cleans staging dir
    r_pl, apps_pl, _ = _run_swap(tmp_path / "case_plutil_fail", existing_version="v1", fail_plutil=True)
    assert r_pl.returncode != 0
    assert "v1" in (apps_pl / "Raw Memory.app" / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert not list(apps_pl.glob(".Raw Memory.app.*"))

    # 5. Failed codesign verification: preserves v1 intact and cleans staging dir
    r_cs, apps_cs, _ = _run_swap(tmp_path / "case_codesign_fail", existing_version="v1", fail_codesign=True)
    assert r_cs.returncode != 0
    assert "v1" in (apps_cs / "Raw Memory.app" / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert not list(apps_cs.glob(".Raw Memory.app.*"))

    # 6. Atomic swap mv failure AFTER moving existing app to .prev -> automatic rollback restores v1!
    r_mv, apps_mv, _ = _run_swap(tmp_path / "case_mv_rollback", existing_version="v1", fail_second_mv=True)
    assert r_mv.returncode != 0
    assert "v1" in (apps_mv / "Raw Memory.app" / "Contents" / "Info.plist").read_text(encoding="utf-8")
    assert not list(apps_mv.glob(".Raw Memory.app.*"))

    # 7. Symlink destination refused without modifying symlink target
    r_sym, apps_sym, victim = _run_swap(tmp_path / "case_symlink", dst_is_symlink=True)
    assert r_sym.returncode != 0
    assert (apps_sym / "Raw Memory.app").is_symlink()
    assert (victim / "sentinel.txt").read_text(encoding="utf-8") == "KEEP_ME"
    assert not list(apps_sym.glob(".Raw Memory.app.*"))
