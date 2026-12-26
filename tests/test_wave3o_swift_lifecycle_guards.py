"""Wave 3O-2 Shift-Left Regression Guards: Native Swift Vault Security, Focus Energy & Shutdown Lifecycle.

Verifies:
  1. P1 Security (`VaultApprovalManager.swift`):
     - `unlockWithTouchID()` NEVER silently persists an unprotected (`accessFlags: []`)
       `blindDelegatePassphrase` to Keychain (even when `/api/vault/unlock` returns
       `blind_delegate_armed: true` under `touch_id` mode or after owner opt-out).
     - Explicit opt-out (`disableBlindDelegate()` / `alsoEnableBlindDelegate: false`) is
       persisted in `UserDefaults`, enforced by `isBlindDelegateEnabled`,
       `readBlindDelegatePassphraseSilently`, and `saveMasterPassphraseToKeychain`, and
       only cleared on explicit opt-in (`enableBlindDelegate()`) or full keychain reset.
     - `addKeychainItem()` releases any +1 retained `CFError` written to `accessErr` via
       `accessErr?.takeRetainedValue()`.
     - `seenPopupIds` is pruned via `formIntersection(activeIds)` on every poll in both
       `runWatchLoop()` and `refreshPendingNow()` so long-running sessions never leak memory.
  2. P2 Energy (`NativeFocusSensor.swift`):
     - 15s `heartbeatTimer` sets `.tolerance = Self.heartbeatToleranceSec` (`3.0`s) for
       macOS timer coalescing.
     - `heartbeatTimer` is suspended on `onSystemSleepChanged(sleeping: true)` OR
       `onScreenLockChanged(locked: true)`, resumed ONLY when `isRunning && !isSystemSleeping && !isScreenLocked`,
       and guarded against double-scheduling if wake and unlock fire back-to-back.
  3. P2 Lifecycle (`AppState.swift`):
     - `AppState.shutdown()` cancels and nils EVERY stored `Task` property in `AppState`,
       including `activeCalendarSyncTask` and `updateNoticeClearTask`.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SWIFT_DIR = _REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp"


def _extract_swift_func_body(src: str, func_sig: str) -> str:
    idx = src.find(func_sig)
    assert idx != -1, f"Missing Swift declaration: {func_sig!r}"
    # Find the opening brace of the function/computed-property body (skipping default arg braces if any)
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
    raise AssertionError(f"Unclosed Swift body for {func_sig!r}")


def _extract_if_else_branches(body: str, condition: str) -> tuple[str, str]:
    cond_idx = body.find(condition)
    assert cond_idx != -1, f"Missing branch condition: {condition!r}"
    if_brace = body.find("{", cond_idx)
    assert if_brace != -1
    depth = 0
    if_end = -1
    for pos in range(if_brace, len(body)):
        if body[pos] == "{":
            depth += 1
        elif body[pos] == "}":
            depth -= 1
            if depth == 0:
                if_end = pos
                break
    assert if_end != -1, f"Unclosed if branch for {condition!r}"
    else_idx = body.find("else", if_end)
    assert else_idx != -1, f"Missing else branch for {condition!r}"
    else_brace = body.find("{", else_idx)
    assert else_brace != -1
    depth = 0
    else_end = -1
    for pos in range(else_brace, len(body)):
        if body[pos] == "{":
            depth += 1
        elif body[pos] == "}":
            depth -= 1
            if depth == 0:
                else_end = pos
                break
    assert else_end != -1, f"Unclosed else branch for {condition!r}"
    return body[if_brace : if_end + 1], body[else_brace : else_end + 1]


def test_vault_touch_id_unlock_never_silently_persists_blind_delegate_and_enforces_opt_out() -> None:
    vault_swift = (_SWIFT_DIR / "VaultApprovalManager.swift").read_text(encoding="utf-8")

    # 1. Explicit opt-out helpers in VaultKeychainHelper
    assert "rawmemory.vault.blindDelegateOptedOut." in vault_swift
    is_enabled_fn = _extract_swift_func_body(vault_swift, "static func isBlindDelegateEnabled(")
    assert "!isBlindDelegateOptedOut(account: account)" in is_enabled_fn

    read_silent_fn = _extract_swift_func_body(
        vault_swift, "static func readBlindDelegatePassphraseSilently("
    )
    assert "!isBlindDelegateOptedOut(account: account)" in read_silent_fn

    # 2. unlockWithTouchID MUST NEVER persist blindDelegatePassphrase silently
    unlock_fn = _extract_swift_func_body(vault_swift, "func unlockWithTouchID(")
    assert "saveBlindDelegatePassphrase" not in unlock_fn, (
        "unlockWithTouchID() must NEVER silently persist unprotected blindDelegatePassphrase"
    )
    assert "setBlindDelegateEnabled(true" not in unlock_fn
    assert "blindDelegateArmed = armed" in unlock_fn
    assert "blindDelegateEnabledInKeychain = VaultKeychainHelper.isBlindDelegateEnabled(" in unlock_fn

    # 3. saveMasterPassphraseToKeychain respects explicit opt-out and strict touch_id mode
    save_master_fn = _extract_swift_func_body(vault_swift, "func saveMasterPassphraseToKeychain(")
    assert "VaultKeychainHelper.setBlindDelegateOptedOut(true, account: keychainAccount)" in save_master_fn
    assert "!VaultKeychainHelper.isBlindDelegateOptedOut(account: acct)" in save_master_fn
    assert 'mode != "touch_id"' in save_master_fn
    assert save_master_fn.index("isBlindDelegateOptedOut") < save_master_fn.index(
        "saveBlindDelegatePassphrase"
    )
    assert save_master_fn.index('mode != "touch_id"') < save_master_fn.index(
        "saveBlindDelegatePassphrase"
    )

    # 4. disableBlindDelegate persists opt-out AFTER reading the stored passphrase for server disarm
    disable_fn = _extract_swift_func_body(vault_swift, "func disableBlindDelegate()")
    assert disable_fn.index("readBlindDelegatePassphraseSilently") < disable_fn.index(
        "deleteBlindDelegatePassphrase"
    )
    assert disable_fn.index("readBlindDelegatePassphraseSilently") < disable_fn.index(
        "setBlindDelegateOptedOut(true"
    )

    # 5. enableBlindDelegate clears opt-out ONLY after server arm succeeds
    enable_fn = _extract_swift_func_body(vault_swift, "func enableBlindDelegate(")
    assert enable_fn.index("guard res.ok else") < enable_fn.index("setBlindDelegateOptedOut(false")
    assert enable_fn.index("setBlindDelegateOptedOut(false") < enable_fn.index(
        "saveBlindDelegatePassphrase"
    )

    # 6. addKeychainItem releases +1 retained CFError from SecAccessControlCreateWithFlags
    add_item_fn = _extract_swift_func_body(vault_swift, "private static func addKeychainItem(")
    assert "var accessErr: Unmanaged<CFError>?" in add_item_fn
    assert "defer { _ = accessErr?.takeRetainedValue() }" in add_item_fn


def test_vault_seen_popup_ids_pruned_against_active_pending() -> None:
    vault_swift = (_SWIFT_DIR / "VaultApprovalManager.swift").read_text(encoding="utf-8")

    watch_fn = _extract_swift_func_body(vault_swift, "private func runWatchLoop(")
    assert "let activeIds = Set(res.pending.map(\\.id))" in watch_fn
    assert "seenPopupIds.formIntersection(activeIds)" in watch_fn
    assert watch_fn.index("seenPopupIds.formIntersection(activeIds)") < watch_fn.index(
        "let newIds ="
    )

    refresh_fn = _extract_swift_func_body(vault_swift, "private func refreshPendingNow()")
    assert "let activeIds = Set(res.pending.map(\\.id))" in refresh_fn
    assert "self.seenPopupIds.formIntersection(activeIds)" in refresh_fn


def test_native_focus_sensor_suspends_and_resumes_heartbeat_timer_with_tolerance() -> None:
    focus_swift = (_SWIFT_DIR / "NativeFocusSensor.swift").read_text(encoding="utf-8")

    # 1. Tolerance constant and timer coalescing
    assert "private static let heartbeatToleranceSec: TimeInterval = 3.0" in focus_swift
    assert "private var isRunning: Bool = false" in focus_swift

    should_run_prop = _extract_swift_func_body(focus_swift, "private var shouldRunHeartbeatTimer: Bool")
    assert "isRunning" in should_run_prop
    assert "!isSystemSleeping" in should_run_prop
    assert "!isScreenLocked" in should_run_prop

    sync_fn = _extract_swift_func_body(focus_swift, "private func syncHeartbeatTimerState()")
    assert "guard shouldRunHeartbeatTimer else" in sync_fn
    assert "suspendHeartbeatTimer()" in sync_fn
    assert "if let existing = heartbeatTimer, existing.isValid" in sync_fn
    assert "timer.tolerance = Self.heartbeatToleranceSec" in sync_fn
    assert "heartbeatTimer = timer" in sync_fn

    suspend_fn = _extract_swift_func_body(focus_swift, "private func suspendHeartbeatTimer()")
    assert "heartbeatTimer?.invalidate()" in suspend_fn
    assert "heartbeatTimer = nil" in suspend_fn

    # 2. start() and stop() delegate through syncHeartbeatTimerState / suspendHeartbeatTimer
    start_fn = _extract_swift_func_body(focus_swift, "func start()")
    assert "isRunning = true" in start_fn
    assert "syncHeartbeatTimerState()" in start_fn
    assert "Timer.scheduledTimer(" not in start_fn, (
        "start() must schedule heartbeatTimer exclusively through syncHeartbeatTimerState()"
    )

    stop_fn = _extract_swift_func_body(focus_swift, "func stop()")
    assert "isRunning = false" in stop_fn
    assert "suspendHeartbeatTimer()" in stop_fn

    # 3. Both sleep and screen-lock handlers suspend on true and conditionally resume on false
    sleep_fn = _extract_swift_func_body(focus_swift, "func onSystemSleepChanged(sleeping: Bool)")
    sleep_true, sleep_false = _extract_if_else_branches(sleep_fn, "if sleeping")
    assert "isSystemSleeping = true" in sleep_true
    assert "syncHeartbeatTimerState()" in sleep_true
    assert "isSystemSleeping = false" in sleep_false
    assert "syncHeartbeatTimerState()" in sleep_false

    lock_fn = _extract_swift_func_body(focus_swift, "func onScreenLockChanged(locked: Bool)")
    lock_true, lock_false = _extract_if_else_branches(lock_fn, "if locked")
    assert "isScreenLocked = true" in lock_true
    assert "syncHeartbeatTimerState()" in lock_true
    assert "isScreenLocked = false" in lock_false
    assert "syncHeartbeatTimerState()" in lock_false


def test_app_state_shutdown_cancels_and_clears_all_stored_tasks() -> None:
    state_swift = (_SWIFT_DIR / "AppState.swift").read_text(encoding="utf-8")

    # Dynamically discover every stored Task property in AppState so no future task can be forgotten
    stored_tasks = re.findall(r"private\s+var\s+(\w+)\s*:\s*Task<", state_swift)
    assert "activeCalendarSyncTask" in stored_tasks
    assert "updateNoticeClearTask" in stored_tasks
    assert len(stored_tasks) >= 7, f"Expected all AppState Task properties, found: {stored_tasks}"

    shutdown_fn = _extract_swift_func_body(state_swift, "func shutdown()")
    for task_name in stored_tasks:
        assert f"{task_name}?.cancel()" in shutdown_fn, (
            f"AppState.shutdown() must cancel {task_name}"
        )
        assert f"{task_name} = nil" in shutdown_fn, (
            f"AppState.shutdown() must nil out {task_name}"
        )
    assert "activeCalendarSyncInteractive = false" in shutdown_fn

    notice_fn = _extract_swift_func_body(state_swift, "private func showTransientUpdateNotice(")
    assert "guard !isShuttingDown else { return }" in notice_fn
