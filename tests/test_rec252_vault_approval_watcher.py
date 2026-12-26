"""Regression tests for REC-252: macOS native Vault approval watcher cold-start recovery,
token-safe task lifecycle, relaxed EngineManager cold-start health wait budget, and
MenuBar / diagnostics watcher state observability.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SWIFT_DIR = _REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp"
_APP_STATE_SWIFT = _SWIFT_DIR / "AppState.swift"
_ENGINE_SWIFT = _SWIFT_DIR / "EngineManager.swift"
_VAULT_SWIFT = _SWIFT_DIR / "VaultApprovalManager.swift"
_MENUBAR_SWIFT = _SWIFT_DIR / "MenuBarView.swift"
_WEBVIEW_SWIFT = _SWIFT_DIR / "WorkbenchWebView.swift"


def _extract_brace_block(src: str, open_brace_idx: int) -> str:
    """Return the balanced `{ ... }` block starting at `open_brace_idx` (inclusive)."""
    assert src[open_brace_idx] == "{"
    depth = 0
    i = open_brace_idx
    n = len(src)
    in_string = False
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_string:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[open_brace_idx : i + 1]
        i += 1
    raise AssertionError(f"Unbalanced brace block starting at index {open_brace_idx}")


def _extract_swift_function(src: str, signature_regex: str) -> str:
    m = re.search(signature_regex, src)
    assert m is not None, f"Could not locate Swift function matching {signature_regex!r}"
    brace_idx = src.find("{", m.end() - 1)
    assert brace_idx != -1
    return _extract_brace_block(src, brace_idx)


def test_bootstrap_starts_vault_approval_watcher_unconditionally() -> None:
    src = _APP_STATE_SWIFT.read_text(encoding="utf-8")
    helper = _extract_swift_function(src, r"private\s+func\s+startVaultApprovalsIfAllowed\s*\(\s*\)\s*\{")
    assert "!isShuttingDown" in helper
    assert "!isAnySleepActive" in helper
    assert "!isStandaloneEngineBlocked" in helper
    assert "vaultApprovals.start()" in helper

    bootstrap = _extract_swift_function(src, r"func\s+bootstrap\s*\(\s*\)\s*\{")

    task_m = re.search(r"Task\s*\{", bootstrap)
    assert task_m is not None
    task_block = _extract_brace_block(bootstrap, task_m.end() - 1)

    if_ok_m = re.search(r"\bif\s+ok\s*\{", task_block)
    assert if_ok_m is not None
    if_ok_block = _extract_brace_block(task_block, if_ok_m.end() - 1)

    # Remove the `if ok { ... }` block and verify the non-conflict fallback still starts the watcher
    # (so cold-start health timeouts in non-standalone builds never leave approval popups disconnected).
    outside_if_ok = task_block[: if_ok_m.start()] + task_block[if_ok_m.start() + len(if_ok_block) :]
    assert "startVaultApprovalsIfAllowed()" in outside_if_ok, (
        "AppState.bootstrap() must invoke startVaultApprovalsIfAllowed() in the non-conflict fallback outside `if ok`"
    )
    assert "enterStandaloneConflictState()" in outside_if_ok, (
        "AppState.bootstrap() must enter standalone conflict isolation when port 8765 is occupied externally"
    )


def test_recovery_restart_and_wake_paths_keep_vault_watcher_alive() -> None:
    src = _APP_STATE_SWIFT.read_text(encoding="utf-8")
    helper = _extract_swift_function(src, r"private\s+func\s+startVaultApprovalsIfAllowed\s*\(\s*\)\s*\{")
    assert "!isAnySleepActive" in helper
    assert "vaultApprovals.start()" in helper

    refresh_step = _extract_swift_function(
        src, r"private\s+func\s+performSingleRefreshStep\s*\(\s*mode\s*:\s*String\s*\)\s*async\s*\{"
    )
    # Must ensure startVaultApprovalsIfAllowed() across pulse-ok, health-ok fallback, and ensureRunning auto-recovery paths.
    assert refresh_step.count("startVaultApprovalsIfAllowed()") >= 3, (
        "performSingleRefreshStep() must idempotently ensure startVaultApprovalsIfAllowed() in all online/recovery branches"
    )
    assert "ensureCollectorsRunning()" in refresh_step

    restart_fn = _extract_swift_function(src, r"func\s+restartEngineNow\s*\(\s*\)\s*\{")
    assert restart_fn.count("startVaultApprovalsIfAllowed()") >= 2, (
        "restartEngineNow() must idempotently ensure startVaultApprovalsIfAllowed() on both ok and non-conflict recovery"
    )

    sleep_fn = _extract_swift_function(
        src,
        r"private\s+func\s+handleSleepChange\s*\(\s*screenAsleep\s*:\s*Bool\?\s*,\s*systemAsleep\s*:\s*Bool\?\s*\)\s*\{",
    )
    assert "vaultApprovals.setSleeping(true)" in sleep_fn
    assert "vaultApprovals.setSleeping(false)" in sleep_fn
    assert "startVaultApprovalsIfAllowed()" in sleep_fn


def test_engine_manager_cold_start_health_wait_budget_relaxed() -> None:
    src = _ENGINE_SWIFT.read_text(encoding="utf-8")

    timeout_m = re.search(r"defaultColdStartHealthTimeoutSec\s*:\s*TimeInterval\s*=\s*([0-9.]+)", src)
    attempts_m = re.search(r"defaultHealthWaitMaxAttempts\s*:\s*Int\s*=\s*([0-9_]+)", src)
    interval_m = re.search(r"healthPollIntervalNs\s*:\s*UInt64\s*=\s*([0-9_]+)", src)
    assert timeout_m and attempts_m and interval_m

    timeout_sec = float(timeout_m.group(1))
    max_attempts = int(attempts_m.group(1).replace("_", ""))
    interval_sec = int(interval_m.group(1).replace("_", "")) / 1_000_000_000.0
    assert timeout_sec >= 20.0, f"Expected cold-start health timeout >= 20s, got {timeout_sec}s"
    assert max_attempts * interval_sec >= 20.0, (
        f"Expected attempts * poll interval >= 20s, got {max_attempts * interval_sec}s"
    )

    wait_fn = _extract_swift_function(src, r"private\s+func\s+waitForHealth\s*\([^)]*\)\s*async\s*->\s*Bool\s*\{")
    assert "0..<32" not in wait_fn, "Old 8s (32 x 250ms) hardcoded health wait loop must be removed"
    assert "Task.isCancelled" in wait_fn, "waitForHealth must abort immediately on Task cancellation"
    assert "isAppShuttingDown()" in wait_fn
    assert "systemUptime" in wait_fn, "waitForHealth must use monotonic systemUptime for deadline"
    assert "!proc.isRunning" in wait_fn, "waitForHealth must fail fast if owned workbench process exits"
    assert "try await Task.sleep(nanoseconds: Self.healthPollIntervalNs)" in wait_fn


def test_vault_approval_coordinator_lifecycle_and_token_safe_defer() -> None:
    src = _VAULT_SWIFT.read_text(encoding="utf-8")

    # Observable watcher state properties and transitions
    assert "@Published private(set) var isWatching: Bool = false" in src
    assert '@Published private(set) var watcherStatus: String = "stopped"' in src
    for status_name in ('"active"', '"reconnecting"', '"sleeping"', '"stopped"'):
        assert status_name in src

    # Bounded reconnect backoff constants (2s-5s)
    init_bo_m = re.search(r"initialReconnectBackoffNs\s*:\s*UInt64\s*=\s*([0-9_]+)", src)
    max_bo_m = re.search(r"maxReconnectBackoffNs\s*:\s*UInt64\s*=\s*([0-9_]+)", src)
    assert init_bo_m and max_bo_m
    init_bo_s = int(init_bo_m.group(1).replace("_", "")) / 1_000_000_000.0
    max_bo_s = int(max_bo_m.group(1).replace("_", "")) / 1_000_000_000.0
    assert 1.5 <= init_bo_s <= 3.0
    assert init_bo_s <= max_bo_s <= 5.0

    # start() must be idempotent, self-healing if cancelled, and use token-gated defer cleanup
    start_fn = _extract_swift_function(src, r"func\s+start\s*\(\s*\)\s*\{")
    assert "guard !isSleeping" in start_fn
    assert "if let existing = watchTask, !existing.isCancelled" in start_fn
    assert "let token = UUID()" in start_fn
    assert "watchTaskToken = token" in start_fn
    defer_m = re.search(r"\bdefer\s*\{", start_fn)
    assert defer_m is not None
    defer_block = _extract_brace_block(start_fn, defer_m.end() - 1)
    assert "self.watchTaskToken == token" in defer_block
    assert "self.watchTask = nil" in defer_block
    assert "self.watchTaskToken = nil" in defer_block

    # stop() and setSleeping(_:) invalidate token before cancelling so stale defer cannot race
    stop_fn = _extract_swift_function(src, r"func\s+stop\s*\(\s*\)\s*\{")
    assert "watchTaskToken = nil" in stop_fn
    assert "watchTask?.cancel()" in stop_fn
    assert "watchTask = nil" in stop_fn
    assert '"stopped"' in stop_fn

    sleep_fn = _extract_swift_function(src, r"func\s+setSleeping\s*\(\s*_\s+sleeping\s*:\s*Bool\s*\)\s*\{")
    assert "watchTaskToken = nil" in sleep_fn
    assert "watchTask?.cancel()" in sleep_fn
    assert '"sleeping"' in sleep_fn
    assert "start()" in sleep_fn

    # runWatchLoop() checks taskToken after every await, probes with timeoutSeconds=0 while reconnecting, and resets lastSeq on disconnect
    loop_fn = _extract_swift_function(
        src, r"private\s+func\s+runWatchLoop\s*\(\s*taskToken\s*:\s*UUID\s*\)\s*async\s*\{"
    )
    assert loop_fn.count("watchTaskToken == taskToken") >= 4, (
        "runWatchLoop must guard watchTaskToken == taskToken at loop entry and after every await"
    )
    assert "self.lastSeq = 0" in loop_fn
    assert "self.serverDisarmedByOwner = false" in loop_fn
    assert '(watcherStatus == "active") ? 25 : 0' in loop_fn
    assert "Self.initialReconnectBackoffNs" in loop_fn
    assert "Self.maxReconnectBackoffNs" in loop_fn

    # refreshPendingNow() must be private, tracked, cancellable, and monotonic against active lastSeq
    refresh_fn = _extract_swift_function(src, r"private\s+func\s+refreshPendingNow\s*\(\s*\)\s*\{")
    assert "refreshPendingTask?.cancel()" in refresh_fn
    assert "!self.isDeciding" in refresh_fn
    assert "res.seq < self.lastSeq" in refresh_fn

    # Diagnostic transitions logged without exposing sensitive payload variables
    update_fn = _extract_swift_function(
        src,
        r"private\s+func\s+updateWatcherState\s*\(\s*status\s*:\s*String\s*,\s*watching\s*:\s*Bool\s*,\s*reason\s*:\s*String\s*\)\s*\{",
    )
    assert "Self.logger.info" in update_fn
    assert "passphrase" not in update_fn.lower()
    assert "secret" not in update_fn.lower()

    # Keep VaultPendingRequest struct untouched for parallel REC-253 track compatibility
    pending_struct = _extract_swift_function(src, r"struct\s+VaultPendingRequest\s*:[^{]+\{")
    for required_prop in ("let id: String", "let mode: String", "let requestedFields: [String]", "let purpose: String"):
        assert required_prop in pending_struct


def test_menubar_and_native_diagnostics_surface_watcher_state() -> None:
    app_state_src = _APP_STATE_SWIFT.read_text(encoding="utf-8")
    menubar_src = _MENUBAR_SWIFT.read_text(encoding="utf-8")
    webview_src = _WEBVIEW_SWIFT.read_text(encoding="utf-8")

    payload_fn = _extract_swift_function(src=app_state_src, signature_regex=r"func\s+nativeStatusPayload\s*\(\s*\)\s*->\s*\[String:\s*Any\]\s*\{")
    assert '"vaultApprovalWatcher"' in payload_fn
    assert '"active": isVaultApprovalWatcherActive' in payload_fn
    assert "vaultApprovals.isWatching" in payload_fn
    assert "vaultApprovals.watcherStatus" in payload_fn

    ensure_fn = _extract_swift_function(
        app_state_src, r"func\s+ensureVaultApprovalWatcherRunning\s*\([^)]*\)\s*\{"
    )
    assert "forceWake" in ensure_fn
    assert "handleSleepChange(screenAsleep: false, systemAsleep: false)" in ensure_fn

    assert '"watcherActive": state.isVaultApprovalWatcherActive' in webview_src
    assert '"watcherWatching": state.vaultApprovals.isWatching' in webview_src
    assert '"watcherStatus": state.vaultApprovals.watcherStatus' in webview_src

    assert "vaultApprovals.watcherStatus" in menubar_src
    assert "vaultApprovals.isWatching" in menubar_src
    assert "ensureVaultApprovalWatcherRunning(forceWake: true)" in menubar_src
    assert "state.isVaultApprovalWatcherActive" in menubar_src


def test_vault_requests_wait_supports_zero_timeout_probe_for_fast_reconnect(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_vault_wait"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir))

    for stale_since_seq in (0, 99):
        t0 = time.monotonic()
        resp = client.get("/api/vault/requests/wait", params={"since_seq": stale_since_seq, "timeout_seconds": 0})
        elapsed = time.monotonic() - t0

        assert resp.status_code == 200
        assert elapsed < 2.0, (
            f"timeout_seconds=0 probe (since_seq={stale_since_seq}) should return immediately, took {elapsed:.2f}s"
        )
        body = resp.json()
        assert body["seq"] == 0
        assert body["pending"] == []
        assert "vault_initialized" in body
        assert "vault_unlocked" in body
        assert "blind_delegate_armed" in body
        assert "blind_delegate_disarmed_by_owner" in body


def test_rec261_vault_approval_panel_nonactivating_focus_restore_and_ui_refactor() -> None:
    """REC-261: Approval panel must never hijack focus to RawMemoryApp's main window and must keep UI compact."""
    src = _VAULT_SWIFT.read_text(encoding="utf-8")

    # 1. Focus hijacking eliminated in showApprovalPanel() + restored on dismiss/close
    show_fn = _extract_swift_function(src, r"func\s+showApprovalPanel\s*\(\s*\)\s*\{")
    assert "NSApp.activate" not in show_fn, "showApprovalPanel() must never activate RawMemoryApp's main window"
    assert ".nonactivatingPanel" in show_fn
    assert "capturePreviousFrontmostAppIfNeeded()" in show_fn
    assert "orderFrontRegardless()" in show_fn
    assert "sizingOptions = [.intrinsicContentSize, .preferredContentSize]" in show_fn
    assert "host.safeAreaRegions = []" in show_fn
    assert "host.sizeThatFits(" in show_fn
    assert "p.setContentSize(fit)" in show_fn
    assert "VaultApprovalPanel(" in show_fn

    loop_fn = _extract_swift_function(
        src, r"private\s+func\s+runWatchLoop\s*\(\s*taskToken\s*:\s*UUID\s*\)\s*async\s*\{"
    )
    assert "res.pending.isEmpty && approvedGrantFields.isEmpty && panel != nil" in loop_fn

    capture_fn = _extract_swift_function(
        src, r"private\s+func\s+capturePreviousFrontmostAppIfNeeded\s*\([^)]*\)\s*\{"
    )
    assert "NSWorkspace.shared.frontmostApplication" in capture_fn
    assert "ProcessInfo.processInfo.processIdentifier" in capture_fn

    dismiss_fn = _extract_swift_function(src, r"func\s+dismissPanel\s*\(\s*\)\s*\{")
    assert "closingPanel?.orderOut(nil)" in dismiss_fn
    assert "if let appToRestore {" in dismiss_fn
    assert "restorePreviousAppFocusIfNeeded(appToRestore)" in dismiss_fn

    restore_fn = _extract_swift_function(
        src, r"private\s+func\s+restorePreviousAppFocusIfNeeded\s*\([^)]*\)\s*\{"
    )
    assert "yieldAndActivate(app)" in restore_fn
    assert "self.pendingFocusRestoreWorkItem = nil" in restore_fn
    assert "self.panel == nil" in restore_fn

    yield_fn = _extract_swift_function(src, r"private\s+func\s+yieldAndActivate\s*\([^)]*\)\s*\{")
    assert "NSApp.yieldActivation(to: app)" in yield_fn
    assert "app.activate()" in yield_fn
    assert "yieldMainAppFocusWhileKeepingPanelFloating()" in src

    assert "final class VaultApprovalPanel: NSPanel" in src
    assert "override var canBecomeMain: Bool { false }" in src
    assert "override var canBecomeKey: Bool { true }" in src
    assert "func windowWillClose(" in src

    # 2. Compact calm UI: frosted material, hidden raw field keys, collapsible manual passphrase, Esc & Cmd+Return
    assert ".background(.regularMaterial" in src
    assert "static func humanizedFieldLabel(for key: String" in src
    assert "VaultPendingRequest.humanizedFieldLabel(for: k, labels: labels)" in src
    assert "Text(req.displayFieldLabel(for: fk))" in src
    assert "Text(fk)" not in src, "Raw technical field keys must not be exposed in approval panel"
    assert '"改用主口令输入"' in src
    assert ".keyboardShortcut(.escape, modifiers: [])" in src
    assert ".keyboardShortcut(.return, modifiers: .command)" in src


def test_rec281_vault_approval_panel_plan_a_eye_icon_trust_origin_and_multicontent() -> None:
    """REC-281: Quiet macOS Glass (Plan A) native panel with eye-slash blind icon,
    permanent website trust option, text-only attachment summary, and multi-content scroll cap.
    """
    src = _VAULT_SWIFT.read_text(encoding="utf-8")

    # Plan A Quiet macOS Glass adaptive palette + continuous 18pt shell + frosted material
    assert "private struct VaultPanelPalette" in src
    assert "private struct VaultQuietActionStyle: ButtonStyle" in src
    assert ".background(.regularMaterial, in: RoundedRectangle(cornerRadius: 18, style: .continuous))" in src

    # Blind mode expressed via eye.slash SF Symbol (concise visual signal without verbose badge clutter)
    assert 'if req.isBlindMode { return "eye.slash.fill" }' in src
    assert 'Image(systemName: "eye.slash")' in src

    # Permanent website trust option strictly gated to non-attachment blind website modes
    assert "var supportsPermanentTrust: Bool" in src
    assert 'if req.supportsPermanentTrust {' in src
    assert 'title: "以后永远信任该网站"' in src
    assert "trustOrigin: trustOrigin" in src

    # Text-only attachment rows (zero image preview / zero thumbnail rendering in approval popup)
    att_row_fn = _extract_swift_function(
        src, r"private\s+func\s+attachmentSummaryRow\s*\([^)]*\)\s*->\s*some\s+View\s*\{"
    )
    assert "NSImage" not in att_row_fn
    assert "AsyncImage" not in att_row_fn
    assert "att.displaySlotTitle" in att_row_fn
    assert "att.filename" in att_row_fn

    # Multi-content compatibility: bounded ScrollView when many items or multi-line/long purpose/command
    assert "private func shouldScrollDetails(for req: VaultPendingRequest) -> Bool" in src
    assert "components(separatedBy: .newlines).count > 4" in src
    assert ".frame(minHeight: estimatedScrollMinHeight(for: req), maxHeight: 272)" in src
    assert ".frame(minHeight: 156, maxHeight: 200)" in src

