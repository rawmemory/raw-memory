"""Wave 3E Shift-Left Regression Guards: RawMemoryApp Shutdown Lifecycle & 842 Flake Determinism.

Verifies:
  1. `App.swift` installs retained `SIGTERM`/`SIGINT` `DispatchSource` handlers calling idempotent
     `appState.shutdown()` so `killall RawMemoryApp` never orphans `workbench` or `raw-collectors`.
  2. `EngineManager.swift` tears down owned `collector` and `workbench` children in parallel via
     one shared bounded wait loop (`~1.5s`) rather than sequential double-waits (`4.2s`).
  3. `Makefile` `app-install` uses bounded `pgrep -x RawMemoryApp` polling (AppleEvent quit ->
     `killall -TERM` -> `killall -KILL`) and verifies zero orphaned runtime `workbench` /
     `raw-collectors` processes without touching unrelated Python/MCP/bridge processes.
  4. Both previously ~1% flaky `"842"` CVV redaction tests are 100% deterministic across a 200x
     stress loop even when every `ts_ms`, `install_id`, and `signature` contains `"842"`.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

from context_eval import telemetry as tel_mod
from context_hub import diagnostics_log

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_swift_func_body(src: str, func_sig: str) -> str:
    idx = src.find(func_sig)
    assert idx != -1, f"Missing Swift function signature: {func_sig!r}"
    brace_start = src.find("{", idx)
    assert brace_start != -1, f"Missing opening brace for {func_sig!r}"
    depth = 0
    for pos in range(brace_start, len(src)):
        ch = src[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[idx : pos + 1]
    raise AssertionError(f"Unclosed Swift function body for {func_sig!r}")


def _extract_makefile_target(makefile_text: str, target_name: str) -> str:
    lines = makefile_text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.startswith(f"{target_name}:"):
            start = i
            break
    assert start is not None, f"Missing Makefile target: {target_name}"
    collected = [lines[start]]
    for line in lines[start + 1 :]:
        if line.startswith("\t") or line.strip() == "":
            collected.append(line)
        else:
            break
    return "\n".join(collected)


def test_app_swift_graceful_signal_handler_contract() -> None:
    app_swift = (_REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/App.swift").read_text(
        encoding="utf-8"
    )
    assert "import Darwin" in app_swift
    assert "private var signalSources: [DispatchSourceSignal]" in app_swift
    assert "private var didBeginShutdown: Bool = false" in app_swift

    did_launch = _extract_swift_func_body(app_swift, "func applicationDidFinishLaunching(")
    assert "installTerminationSignalHandlers()" in did_launch
    assert did_launch.index("installTerminationSignalHandlers()") < did_launch.index(
        "appState.bootstrap()"
    ), "Signal handlers must be installed before appState.bootstrap() spawns child processes"

    install_fn = _extract_swift_func_body(app_swift, "private func installTerminationSignalHandlers()")
    assert "signal(SIGTERM, SIG_IGN)" in install_fn
    assert "signal(SIGINT, SIG_IGN)" in install_fn
    assert "DispatchSource.makeSignalSource(signal:" in install_fn
    assert "queue: .main" in install_fn
    assert "signalSources.append(source)" in install_fn
    assert "handleTerminationSignal()" in install_fn

    shutdown_once = _extract_swift_func_body(app_swift, "private func performShutdownOnce()")
    assert "guard !didBeginShutdown else { return }" in shutdown_once
    assert "didBeginShutdown = true" in shutdown_once
    assert "appState.shutdown()" in shutdown_once

    will_term = _extract_swift_func_body(app_swift, "func applicationWillTerminate(")
    assert "performShutdownOnce()" in will_term

    handle_sig = _extract_swift_func_body(app_swift, "private func handleTerminationSignal()")
    assert "performShutdownOnce()" in handle_sig
    assert "NSApp.terminate(nil)" in handle_sig
    assert "Darwin.exit(0)" in handle_sig


def test_engine_manager_parallel_child_teardown_contract() -> None:
    eng_swift = (
        _REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift"
    ).read_text(encoding="utf-8")

    stop_fn = _extract_swift_func_body(eng_swift, "func stopOwnedProcesses()")
    assert "collectorProcess" in stop_fn
    assert "workbenchProcess" in stop_fn
    assert "intentionalStopPids.insert(" in stop_fn
    assert "terminateProcessesGracefully(" in stop_fn
    # Must NOT fall back to sequential per-child terminateProcessGracefully calls inside stopOwnedProcesses
    assert "terminateProcessGracefully(" not in stop_fn

    batch_fn = _extract_swift_func_body(eng_swift, "private func terminateProcessesGracefully(")
    assert "gracefulTimeout: TimeInterval = 1.5" in batch_fn
    assert "for proc in running where proc.isRunning" in batch_fn
    assert "proc.terminate()" in batch_fn
    assert "ProcessInfo.processInfo.systemUptime" in batch_fn
    assert "running.contains(where: { $0.isRunning })" in batch_fn
    assert "pid > 0 && proc.isRunning" in batch_fn
    assert "kill(pid, SIGKILL)" in batch_fn
    # Signal SIGTERM upfront to all running children before entering the shared poll loop
    assert batch_fn.index("proc.terminate()") < batch_fn.index("while running.contains(where:")
    assert batch_fn.index("while running.contains(where:") < batch_fn.index("kill(pid, SIGKILL)")

    single_fn = _extract_swift_func_body(eng_swift, "private func terminateProcessGracefully(")
    assert "terminateProcessesGracefully([proc])" in single_fn


def test_makefile_app_install_bounded_shutdown_and_orphan_filter() -> None:
    makefile_text = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = _extract_makefile_target(makefile_text, "app-install")

    # Old blind sleep + immediate killall race MUST be gone
    assert "sleep 1.2" not in recipe
    assert re.search(r"killall\s+RawMemoryApp\b", recipe) is None

    # Bounded AppleEvent quit -> SIGTERM -> SIGKILL sequence
    assert 'osascript -e \'quit app "Raw Memory"\'' in recipe
    assert "pgrep -x RawMemoryApp" in recipe
    assert "killall -TERM RawMemoryApp" in recipe
    assert "killall -KILL RawMemoryApp" in recipe
    assert recipe.index('osascript -e \'quit app "Raw Memory"\'') < recipe.index(
        "killall -TERM RawMemoryApp"
    )
    assert recipe.index("killall -TERM RawMemoryApp") < recipe.index("killall -KILL RawMemoryApp")
    assert recipe.index("killall -KILL RawMemoryApp") < recipe.index("find_orphans")
    assert recipe.index("find_orphans") < recipe.index('open -a "/Applications/Raw Memory.app"')

    # Verify GNU/BSD make parses the target cleanly without executing it
    dry_run = subprocess.run(
        ["make", "-n", "app-install"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert dry_run.returncode == 0, f"make -n app-install failed: {dry_run.stderr}"

    # Extract and execute the exact awk orphan filter against realistic macOS ps output
    m = re.search(r"awk -v rt=\"\$\$RUNTIME_DIR\" '([^']+)'", recipe)
    assert m is not None, "Could not locate awk orphan filter in Makefile app-install target"
    awk_prog = m.group(1).replace("$$", "$")

    runtime_dir = "/Users/tester/.local/share/context-hub-v2/runtime/"
    ps_fixture = "\n".join(
        [
            # Orphaned app-owned children (PPID 1) -> MUST MATCH
            f" 31001     1 {runtime_dir}bin/python {runtime_dir}bin/raw-memory-eval workbench --data-dir /Users/tester/.local/share/context-hub-v2 --host 127.0.0.1 --port 8765",
            f" 31002     1 {runtime_dir}bin/python {runtime_dir}bin/raw-collectors --data-dir /Users/tester/.local/share/context-hub-v2 watch --collector ai_chat,browser,clipcontext,audio --interval 60",
            # Live app-owned children (PPID != 1) -> MUST NOT MATCH
            f" 31003 21449 {runtime_dir}bin/python {runtime_dir}bin/raw-memory-eval workbench --data-dir /Users/tester/.local/share/context-hub-v2 --host 127.0.0.1 --port 8765",
            f" 31004 21449 {runtime_dir}bin/python {runtime_dir}bin/raw-collectors --data-dir /Users/tester/.local/share/context-hub-v2 watch --collector ai_chat,browser",
            # Developer manual terminal workbench (PPID != 1) -> MUST NOT MATCH
            f" 31005  8888 {runtime_dir}bin/python {runtime_dir}bin/raw-memory-eval workbench --host 127.0.0.1 --port 8765",
            # Unrelated RawMemory helper/MCP services sharing the same runtime python -> MUST NOT MATCH
            f" 31006     1 {runtime_dir}bin/python -u /Users/tester/.local/share/context-hub-v2/scripts/agy_mobile_bridge.py",
            f" 31007     1 {runtime_dir}bin/python -B -E -s /Users/tester/Library/Application Support/RawMemory/Instinct/service.py",
            f" 31008     1 {runtime_dir}bin/python {runtime_dir}bin/raw-memory mcp --profile compact",
            f" 31009 51272 {runtime_dir}bin/python {runtime_dir}bin/raw-memory mcp --profile compact",
            # Non-daemon CLI subcommands -> MUST NOT MATCH
            f" 31010     1 {runtime_dir}bin/python {runtime_dir}bin/raw-memory-eval bench-personal",
            f" 31011     1 {runtime_dir}bin/python {runtime_dir}bin/raw-collectors sync --once",
            # Unrelated system/user Python processes -> MUST NOT MATCH
            " 31012     1 /opt/homebrew/bin/python3 -m http.server 8000",
            " 31013     1 /usr/bin/python3 /tmp/other_workbench.py workbench",
        ]
    )
    res = subprocess.run(
        ["awk", "-v", f"rt={runtime_dir}", awk_prog],
        input=ps_fixture + "\n",
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    matched_pids = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    assert matched_pids == ["31001", "31002"], f"Unexpected orphan filter match: {matched_pids}"


def test_842_redaction_tests_200x_deterministic_stress(tmp_path: Path, monkeypatch) -> None:
    from test_audit_hub_surface import (
        test_p1_8_diagnostics_log_secret_key_redaction_strict_and_export,
    )
    from test_rec295_telemetry_error_reports import (
        _strip_volatile_telemetry_metadata,
        test_adversarial_privacy_redaction_even_under_local_verbose,
    )

    # 1. Stress-test Site 1 (`test_audit_hub_surface.py`) 200x with ts_ms ALWAYS containing "842"
    current_ts = {"val": 1_798_248_420.842}
    monkeypatch.setattr(
        diagnostics_log,
        "time",
        SimpleNamespace(time=lambda: current_ts["val"], monotonic=time.monotonic),
    )
    for i in range(200):
        # Alternate placements of "842" across ms suffix, seconds, and higher epoch digits
        current_ts["val"] = (1_798_248_420.842 + i) if (i % 2 == 0) else (1_798_842_000.123 + i * 0.001)
        run_dir = tmp_path / f"site1_{i}"
        test_p1_8_diagnostics_log_secret_key_redaction_strict_and_export(run_dir)
        raw_disk = (run_dir / "logs" / diagnostics_log.DEFAULT_LOG_FILENAME).read_text(encoding="utf-8")
        # Confirm the raw JSONL line actually contained "842" in its timestamp metadata on every pass
        assert "842" in raw_disk

    # 2. Verify Site 2 (`test_rec295_telemetry_error_reports.py`) end-to-end when EVERY volatile field
    #    (ts_ms, last_error_sent_at_ms, install_id UUID, and SHA-256 signature) contains "842"!
    now_base = float(int(time.time())) + 0.842
    current_ts["val"] = now_base
    forced_uuid = uuid.UUID("84208420-8420-4842-8842-842084208420")
    monkeypatch.setattr(
        tel_mod,
        "time",
        SimpleNamespace(time=lambda: current_ts["val"], monotonic=time.monotonic),
    )
    monkeypatch.setattr(
        tel_mod,
        "uuid",
        SimpleNamespace(UUID=uuid.UUID, uuid4=lambda: forced_uuid),
    )
    orig_compute_sig = tel_mod._compute_error_signature

    def _sig_with_842(**kwargs: object) -> str:
        raw_sig = orig_compute_sig(**kwargs)
        return f"{raw_sig[:6]}842{raw_sig[9:]}"

    monkeypatch.setattr(tel_mod, "_compute_error_signature", _sig_with_842)
    site2_e2e_dir = tmp_path / "site2_e2e"
    site2_e2e_dir.mkdir()
    test_adversarial_privacy_redaction_even_under_local_verbose(site2_e2e_dir)

    # 3. Stress-test Site 2 redaction & volatile-metadata stripping 200x across distinct 842 collisions
    for i in range(200):
        current_ts["val"] = now_base - (i % 60) + 0.842
        forced_uuid = uuid.UUID(f"8420{i:04x}-8420-4842-8842-84208420{i:04x}")
        hub_dir = tmp_path / f"site2_stress_{i}"
        hub_dir.mkdir()
        (hub_dir / diagnostics_log.DIAGNOSTICS_CONFIG_FILENAME).write_text(
            json.dumps({"local_verbose": True}), encoding="utf-8"
        )
        diag = diagnostics_log.DiagnosticsLogger(hub_dir, component="workbench")
        diag.emit(
            "http_exception",
            severity="error",
            detail=f"RuntimeError secret='Private{i}' cvv=842 ip=203.0.113.42",
            extra={"path": "/api/v1/memory/mem_9999", "status": 500, "exc": "RuntimeError"},
        )
        tel_mod.update_telemetry_config(hub_dir, enabled=True)
        cands = tel_mod.collect_scrubbed_error_candidates(hub_dir)
        outbound = tel_mod.build_error_telemetry_payload(hub_dir, cands)
        preview, is_sample = tel_mod.build_error_telemetry_preview(hub_dir)
        assert is_sample is False

        for obj in (outbound, preview):
            raw_json = json.dumps(obj, ensure_ascii=False)
            # Volatile metadata (install_id / signature) intentionally contains "842"
            assert "842" in raw_json
            assert "cvv=842" not in raw_json
            stable_json = json.dumps(_strip_volatile_telemetry_metadata(obj), ensure_ascii=False)
            assert "842" not in stable_json
            assert any("cvv=<REDACTED>" in str(e.get("message") or "") for e in obj["errors"])

    # 4. Negative control: stripping volatile metadata MUST NOT hide a real "842" leak in payload prose
    leaked_sample = {
        "install_id": "84208420-8420-4842-8842-842084208420",
        "errors": [{"signature": "aa842bb", "message": "unredacted cvv=842 leak"}],
        "error_preview_json": json.dumps(
            {"install_id": "84208420-8420-4842-8842-842084208420", "errors": [{"message": "cvv=842"}]}
        ),
    }
    stripped_leaked = json.dumps(_strip_volatile_telemetry_metadata(leaked_sample), ensure_ascii=False)
    assert "842" in stripped_leaked
    assert "84208420" not in stripped_leaked
