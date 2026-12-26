"""Wave 3T-1 regression suite: Bounded plugin/native daemon log rotation & atomic `_privacy_overrides.jsonl` compaction.

Covers:
1. P1-2a (`plugin_manager.py`):
   - `PLUGIN_LOG_MAX_BYTES == 4 MiB` bounded rotation (`current + .1`, `0o600`) before action logs,
     on `start_daemon`, and during live daemon supervision (`bootstrap_auto_start_daemons`).
   - Copy-truncate in-place rotation preserves open `O_APPEND` FDs for continuously running daemons
     with zero PID restarts and zero sparse NUL-byte holes.
   - Symlink refusal across `logs/`, `plugin_<id>.log`, and `plugin_<id>.log.1` (and tail reads).
2. P1-2b (`EngineManager.swift`):
   - `openAppendLogHandle` opens strictly with `O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW` (`0o600`).
   - Periodic 30-minute `DispatchSourceTimer` with coalescing leeway, in-place copy-truncate capping
     (`current + .1 <= 10 MiB`), and full suspension on system/display sleep (zero idle wakeups)
     plus clean teardown in `stopOwnedProcesses()` and `deinit`.
3. P2-2 (`raw_log.py`):
   - `compact_privacy_overrides(data_dir, ...)` and `RawLog.compact_privacy_overrides(...)`
     keep the exact latest entry per `raw_id` (last-write-wins, preserving `lock`), enforce
     threshold gating (`min_bytes` + `min_duplicate_ratio`), write atomically via sibling temp +
     `fsync` + `0o600` + `os.replace`, refuse symlinks, fail closed on corruption, and serialize
     safely against concurrent multi-thread and multi-process `record_privacy_override()` writers.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import context_eval.plugin_manager as pm_mod
import context_hub.raw_log as raw_log_mod
from context_eval.plugin_manager import PLUGIN_LOG_MAX_BYTES, PluginManager
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.raw_log import (
    PRIVACY_OVERRIDES_COMPACT_MIN_BYTES,
    PRIVACY_OVERRIDES_COMPACT_MIN_DUP_RATIO,
    RawLog,
    compact_privacy_overrides,
)
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENGINE_SWIFT = _REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift"


def _extract_swift_block(src: str, signature: str) -> str:
    idx = src.find(signature)
    assert idx != -1, f"Missing Swift declaration: {signature!r}"
    brace_start = src.find("{", idx)
    assert brace_start != -1, f"Missing opening brace for {signature!r}"
    depth = 0
    for pos in range(brace_start, len(src)):
        ch = src[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[idx : pos + 1]
    raise AssertionError(f"Unclosed Swift block for {signature!r}")


def _install_test_plugin(
    pm: PluginManager,
    *,
    plugin_id: str = "demo-log-plugin",
    source_namespace: str = "im.logdemo",
    with_daemon: bool = False,
    daemon_code: str = "",
) -> Path:
    src_dir = pm.root / "_src_plugins" / plugin_id
    src_dir.mkdir(parents=True, exist_ok=True)
    action_script = src_dir / "action.py"
    action_script.write_text(
        'import json; print(json.dumps({"status": "ok", "created": 1}))\n',
        encoding="utf-8",
    )
    manifest: dict[str, Any] = {
        "schema_version": 2,
        "id": plugin_id,
        "name": "Demo Log Plugin",
        "version": "0.1.0",
        "source_namespace": source_namespace,
        "icon": "chat",
        "default_privacy": "shareable",
        "consumption_mode": "narrative",
        "ui_views": ["im_threads"],
        "actions": [
            {
                "id": "sync",
                "label": "Sync",
                "command": [sys.executable, "{plugin_dir}/action.py"],
            }
        ],
    }
    if with_daemon:
        daemon_script = src_dir / "daemon.py"
        daemon_script.write_text(
            daemon_code
            or (
                "import signal, sys, time\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "i = 0\n"
                "while True:\n"
                "    i += 1\n"
                "    print(f'tick={i:05d} ' + ('x' * 120), flush=True)\n"
                "    time.sleep(0.02)\n"
            ),
            encoding="utf-8",
        )
        manifest["daemon"] = {
            "command": [sys.executable, "{plugin_dir}/daemon.py"],
            "args": [],
            "auto_start": True,
        }
    (src_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    pm.install_from_local_dir(src_dir)
    return pm.plugins_dir / plugin_id


# ===========================================================================
# 1. P1-2a: Plugin Log Bounded Rotation (`plugin_manager.py`)
# ===========================================================================


def test_plugin_action_log_rotation_bounded_and_0600(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PLUGIN_LOG_MAX_BYTES == 4 * 1024 * 1024

    hub_dir = tmp_path / "hub_plugin_act"
    pm = PluginManager(hub_dir)
    plugin_id = "demo-act-rot"
    _install_test_plugin(pm, plugin_id=plugin_id, source_namespace="im.actrot")

    # Lower cap to 2 KiB for fast deterministic rotation checks.
    monkeypatch.setattr(pm_mod, "PLUGIN_LOG_MAX_BYTES", 2048)

    log_path = pm._log_file(plugin_id)
    backup_path = log_path.with_name(f"{log_path.name}.1")
    pm.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # Seed pre-existing log right over threshold.
    seed_payload = ("OLD_ACTION_ENTRY_LINE\n" * 120).encode("utf-8")
    assert len(seed_payload) > 2048
    log_path.write_bytes(seed_payload)
    os.chmod(log_path, 0o644)

    res = pm.run_action(plugin_id, "sync", trigger="manual")
    assert res["ok"] is True

    assert backup_path.is_file()
    assert backup_path.read_bytes() == seed_payload
    assert log_path.is_file()
    new_text = log_path.read_text(encoding="utf-8")
    assert "action=sync" in new_text
    assert "OLD_ACTION_ENTRY_LINE" not in new_text

    if os.name == "posix":
        assert stat.S_IMODE(log_path.lstat().st_mode) == 0o600
        assert stat.S_IMODE(backup_path.lstat().st_mode) == 0o600

    # Giant legacy log (> 2 * limit) must be tail-capped to <= max_bytes on rotation.
    giant = (b"A" * 5000) + b"TAIL_MARKER_END\n"
    log_path.write_bytes(giant)
    assert pm.rotate_plugin_log_if_needed(plugin_id, max_bytes=2048, copy_truncate=False) is True
    assert not log_path.exists()
    assert backup_path.is_file()
    bak_bytes = backup_path.read_bytes()
    assert len(bak_bytes) == 2048
    assert bak_bytes.endswith(b"TAIL_MARKER_END\n")
    # Never creates .2 backups.
    assert not log_path.with_name(f"{log_path.name}.2").exists()


def test_plugin_daemon_start_and_live_supervision_copy_truncate_preserves_open_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_plugin_daemon"
    pm = PluginManager(hub_dir)
    plugin_id = "demo-daemon-rot"
    _install_test_plugin(
        pm,
        plugin_id=plugin_id,
        source_namespace="im.daemonrot",
        with_daemon=True,
    )

    limit = 3072
    monkeypatch.setattr(pm_mod, "PLUGIN_LOG_MAX_BYTES", limit)

    log_path = pm._log_file(plugin_id)
    backup_path = log_path.with_name(f"{log_path.name}.1")
    pm.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # 1. Pre-existing oversized log rotates cleanly BEFORE start_daemon spawns child.
    pre_seed = "PRE_START_LOG_LINE\n" * 220
    log_path.write_text(pre_seed, encoding="utf-8")

    started = pm.start_daemon(plugin_id)
    assert started["ok"] is True
    assert started["running"] is True
    pid = int(started["pid"])
    try:
        assert backup_path.is_file()
        assert "PRE_START_LOG_LINE" in backup_path.read_text(encoding="utf-8")
        if os.name == "posix":
            assert stat.S_IMODE(log_path.lstat().st_mode) == 0o600
            assert stat.S_IMODE(backup_path.lstat().st_mode) == 0o600

        # 2. Wait for live daemon to grow active log past `limit`.
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if log_path.is_file() and log_path.stat().st_size >= limit:
                break
            time.sleep(0.05)
        assert log_path.stat().st_size >= limit, "Live daemon did not grow log past test threshold"

        pre_rot_inode = log_path.lstat().st_ino

        # 3. Live supervision (`bootstrap_auto_start_daemons`) performs in-place copy-truncate
        # without restarting the daemon or breaking its open O_APPEND FD!
        sup_res = pm.bootstrap_auto_start_daemons(respect_privacy_pause=False)
        assert plugin_id in sup_res["already_running"]

        st_after = pm.daemon_status(plugin_id, cleanup_stale=False)
        assert st_after["running"] is True
        assert st_after["pid"] == pid
        assert log_path.lstat().st_ino == pre_rot_inode

        bak_bytes = backup_path.read_bytes()
        assert 0 < len(bak_bytes) <= limit
        assert b"tick=" in bak_bytes
        assert b"PRE_START_LOG_LINE" not in bak_bytes

        # 4. Wait for the SAME running daemon to emit fresh lines after in-place ftruncate.
        post_deadline = time.monotonic() + 5.0
        while time.monotonic() < post_deadline:
            if log_path.stat().st_size >= 150:
                break
            time.sleep(0.04)
        fresh_bytes = log_path.read_bytes()
        assert len(fresh_bytes) >= 150
        assert b"\x00" not in fresh_bytes, "Detected sparse NUL hole — FD was not opened with O_APPEND!"
        assert b"tick=" in fresh_bytes
        assert len(fresh_bytes) < limit * 2

        # 5. Action logging while daemon is alive ALSO uses copy-truncate (preserves daemon inode).
        deadline2 = time.monotonic() + 8.0
        while time.monotonic() < deadline2:
            if log_path.stat().st_size >= limit:
                break
            time.sleep(0.05)
        assert log_path.stat().st_size >= limit
        pm._append_plugin_log(plugin_id, "ACTION_WHILE_DAEMON_RUNNING")
        assert log_path.lstat().st_ino == pre_rot_inode
        assert b"ACTION_WHILE_DAEMON_RUNNING" in log_path.read_bytes()
        assert pm.daemon_status(plugin_id, cleanup_stale=False)["pid"] == pid
    finally:
        pm.stop_daemon(plugin_id)


def test_plugin_log_rotation_refuses_symlinks_and_non_regular_files(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_plugin_sym"
    pm = PluginManager(hub_dir)
    plugin_id = "demo-sym-guard"
    _install_test_plugin(pm, plugin_id=plugin_id, source_namespace="im.symguard", with_daemon=True)

    outside_target = tmp_path / "outside_secret.txt"
    outside_payload = "SENSITIVE_OUTSIDE_CONTENT\n" * 400
    outside_target.write_text(outside_payload, encoding="utf-8")

    pm.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    log_path = pm._log_file(plugin_id)
    backup_path = log_path.with_name(f"{log_path.name}.1")

    # 1. Symlinked plugin_<id>.log refused on rotate, append, tail read, and daemon start.
    log_path.symlink_to(outside_target)
    with pytest.raises(OSError, match="symlink"):
        pm.rotate_plugin_log_if_needed(plugin_id, max_bytes=128, copy_truncate=True)
    with pytest.raises(OSError, match="symlink"):
        pm.rotate_plugin_log_if_needed(plugin_id, max_bytes=128, copy_truncate=False)
    pm._append_plugin_log(plugin_id, "MUST_NOT_WRITE_TO_TARGET")
    assert pm._read_log_tail(log_path) == ""
    with pytest.raises(OSError, match="symlink"):
        pm.start_daemon(plugin_id)
    assert outside_target.read_text(encoding="utf-8") == outside_payload
    log_path.unlink()

    # 2. Symlinked plugin_<id>.log.1 refused on rotate (never overwrites target).
    log_path.write_text("X" * 4096, encoding="utf-8")
    backup_path.symlink_to(outside_target)
    with pytest.raises(OSError, match="backup"):
        pm.rotate_plugin_log_if_needed(plugin_id, max_bytes=128, copy_truncate=True)
    with pytest.raises(OSError, match="backup"):
        pm.rotate_plugin_log_if_needed(plugin_id, max_bytes=128, copy_truncate=False)
    assert outside_target.read_text(encoding="utf-8") == outside_payload
    backup_path.unlink()
    log_path.unlink()

    # 3. Symlinked logs/ directory refused completely.
    outside_dir = tmp_path / "outside_logs_dir"
    outside_dir.mkdir()
    pm.logs_dir.rmdir()
    pm.logs_dir.symlink_to(outside_dir)
    with pytest.raises(OSError, match="symlink"):
        pm.rotate_plugin_log_if_needed(plugin_id, max_bytes=128)
    pm._append_plugin_log(plugin_id, "MUST_NOT_CREATE_IN_OUTSIDE_DIR")
    assert list(outside_dir.iterdir()) == []
    with pytest.raises(OSError, match="symlink"):
        pm.start_daemon(plugin_id)


# ===========================================================================
# 2. P1-2b: Native Swift EngineManager Periodic Bounded Log Capping Guards
# ===========================================================================


def test_engine_manager_swift_bounded_log_rotation_and_zero_sleep_wakeups() -> None:
    eng_swift = _ENGINE_SWIFT.read_text(encoding="utf-8")

    # 1. Bounded size & 30-minute coalesced cadence constants for all 4 daemon logs.
    assert "private static let maxLogBytes: UInt64 = 5 * 1024 * 1024" in eng_swift
    assert "private static let logRotationIntervalSec: TimeInterval = 30.0 * 60.0" in eng_swift
    assert "private static let logRotationLeewaySec: Int = 120" in eng_swift
    for log_name in (
        '"workbench.out.log"',
        '"workbench.err.log"',
        '"collectors.out.log"',
        '"collectors.err.log"',
    ):
        assert log_name in eng_swift

    # 2. openAppendLogHandle opens strictly with O_APPEND | O_NOFOLLOW (0o600) and refuses symlinks.
    open_fn = _extract_swift_block(eng_swift, "private func openAppendLogHandle(")
    assert "O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW" in open_fn
    assert "FileHandle(forWritingTo:" not in open_fn, (
        "openAppendLogHandle must use O_APPEND so in-place ftruncate never creates sparse NUL holes"
    )
    assert "Darwin.lstat(" in open_fn
    assert "S_IFDIR" in open_fn
    assert "S_IFREG" in open_fn
    assert "rotateLogFileInPlaceIfNeeded(" in open_fn
    assert "Darwin.fchmod(fd, mode_t(0o600))" in open_fn

    # 3. rotateLogFileInPlaceIfNeeded enforces symlink refusal, O_NOFOLLOW, atomic .1 backup, and ftruncate.
    rot_fn = _extract_swift_block(eng_swift, "static func rotateLogFileInPlaceIfNeeded(")
    assert "isSafeDirectory(atPath: logDir.path)" in rot_fn
    assert "O_RDWR | O_NOFOLLOW" in rot_fn
    assert "O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW" in rot_fn
    assert "Darwin.fsync(dstFd)" in rot_fn
    assert "Darwin.rename(tmpURL.path, rotatedURL.path)" in rot_fn
    assert "Darwin.ftruncate(srcFd, 0)" in rot_fn
    assert "Darwin.fchmod(srcFd, mode_t(0o600))" in rot_fn

    # 4. Sleep-aware timer: ZERO idle wakeups while system or display is asleep, armed only when daemons run.
    should_run_fn = _extract_swift_block(eng_swift, "private func shouldRunLogRotationTimerLocked(")
    assert "!isShuttingDown" in should_run_fn
    assert "!isSystemSleeping" in should_run_fn
    assert "!isDisplaySleeping" in should_run_fn
    assert "workbenchProcess?.isRunning == true" in should_run_fn
    assert "collectorProcess?.isRunning == true" in should_run_fn

    sync_timer_fn = _extract_swift_block(eng_swift, "private func syncLogRotationTimerStateLocked(")
    assert "guard shouldRunLogRotationTimerLocked() else" in sync_timer_fn
    assert "logRotationTimer?.cancel()" in sync_timer_fn
    assert "logRotationTimer = nil" in sync_timer_fn
    assert "DispatchSource.makeTimerSource(queue: logQueue)" in sync_timer_fn
    assert "leeway: .seconds(Self.logRotationLeewaySec)" in sync_timer_fn
    assert "self.rotateManagedLogsIfNeeded()" in sync_timer_fn

    obs_fn = _extract_swift_block(eng_swift, "private func ensureLogSleepObserversInstalled(")
    assert "NSWorkspace.willSleepNotification" in obs_fn
    assert "NSWorkspace.screensDidSleepNotification" in obs_fn
    assert "NSWorkspace.didWakeNotification" in obs_fn
    assert "NSWorkspace.screensDidWakeNotification" in obs_fn

    # 5. Both spawn methods arm observers + timer; both exit handlers sync timer; stop + deinit clean up.
    spawn_wb = _extract_swift_block(eng_swift, "private func spawnOwnedWorkbench(")
    assert "ensureLogSleepObserversInstalled()" in spawn_wb
    assert "syncLogRotationTimerState()" in spawn_wb

    spawn_col = _extract_swift_block(eng_swift, "private func spawnOwnedCollectors(")
    assert "ensureLogSleepObserversInstalled()" in spawn_col
    assert "syncLogRotationTimerState()" in spawn_col

    wb_exit = _extract_swift_block(eng_swift, "private func handleOwnedWorkbenchExit(")
    assert "syncLogRotationTimerStateLocked()" in wb_exit
    col_exit = _extract_swift_block(eng_swift, "private func handleOwnedCollectorsExit(")
    assert "syncLogRotationTimerStateLocked()" in col_exit

    stop_fn = _extract_swift_block(eng_swift, "func stopOwnedProcesses()")
    assert "logRotationTimer = nil" in stop_fn
    assert "timer?.cancel()" in stop_fn
    assert "wsCenter.removeObserver(obs)" in stop_fn

    deinit_fn = _extract_swift_block(eng_swift, "deinit")
    assert "logRotationTimer = nil" in deinit_fn
    assert "timer?.cancel()" in deinit_fn
    assert "wsCenter.removeObserver(obs)" in deinit_fn


# ===========================================================================
# 3. P2-2: Atomic Lock-Safe `_privacy_overrides.jsonl` Compaction (`raw_log.py`)
# ===========================================================================


def test_compact_privacy_overrides_deduplicates_latest_preserves_lock_and_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PRIVACY_OVERRIDES_COMPACT_MIN_BYTES == 2 * 1024 * 1024
    assert PRIVACY_OVERRIDES_COMPACT_MIN_DUP_RATIO == 0.20

    # 1. Missing file returns cleanly without creating directories or lock files.
    empty_dir = tmp_path / "hub_missing"
    res_missing = compact_privacy_overrides(empty_dir)
    assert res_missing["compacted"] is False
    assert res_missing["reason"] == "missing"
    assert not empty_dir.exists()

    # 2. Seed real HubStore events + repeated overrides (including same-ms last-write-wins & lock flags).
    hub_dir = tmp_path / "hub_compact"
    store = HubStore(hub_dir)
    base_ts = now_ms() - 60_000
    ids: list[str] = []
    try:
        for idx in range(6):
            ev = RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=base_ts + idx * 1000,
                t_end=base_ts + idx * 1000,
                actor="self",
                content={"title": f"Note {idx}", "text": f"Body text for note {idx}"},
                provenance=Provenance(connector="manual", source_id=f"compact-n-{idx}"),
                privacy=Privacy(tier="shareable"),
            )
            ids.append(store.ingest_event(ev)["event"]["id"])

        raw_log = store.raw_log
        ov_ts = now_ms() + 5_000
        # Write redundant overrides for the 6 events + extra IDs so dup ratio > 60%.
        raw_log.record_privacy_override(ids[0], "local_only", ov_ts + 100, auto_compact=False)
        raw_log.record_privacy_override(ids[0], "shareable", ov_ts + 200, lock=False, auto_compact=False)
        raw_log.record_privacy_override(ids[0], "redacted", ov_ts + 300, lock=True, auto_compact=False)

        # Same updated_at timestamp: later line in file order MUST win.
        raw_log.record_privacy_override(ids[1], "shareable", ov_ts + 500, auto_compact=False)
        raw_log.record_privacy_override(ids[1], "local_only", ov_ts + 500, auto_compact=False)

        # Explicit lock=True -> lock=False transition.
        raw_log.record_privacy_override(ids[2], "local_only", ov_ts + 600, lock=True, auto_compact=False)
        raw_log.record_privacy_override(ids[2], "shareable", ov_ts + 700, lock=False, auto_compact=False)

        # Single entry with lock omitted (None).
        raw_log.record_privacy_override(ids[3], "local_only", ov_ts + 800, auto_compact=False)

        # Many repeated updates on ids[4] to push duplicate ratio high.
        for step in range(40):
            tier = "local_only" if step % 2 == 0 else "redacted"
            raw_log.record_privacy_override(ids[4], tier, ov_ts + 1000 + step, auto_compact=False)
        raw_log.record_privacy_override(ids[4], "local_only", ov_ts + 2000, lock=True, auto_compact=False)

        ov_path = raw_log.privacy_overrides_path
        expected_before = raw_log.privacy_overrides()
        bytes_before = ov_path.stat().st_size

        # 3. Threshold gating: below default 2 MiB -> no-op.
        res_small = compact_privacy_overrides(hub_dir)
        assert res_small["compacted"] is False
        assert res_small["reason"] == "below_size_threshold"
        assert ov_path.stat().st_size == bytes_before

        # 4. Duplicate-ratio gating: if min_duplicate_ratio=0.99, skip compaction.
        res_ratio = compact_privacy_overrides(hub_dir, min_bytes=100, min_duplicate_ratio=0.99)
        assert res_ratio["compacted"] is False
        assert res_ratio["reason"] == "below_duplicate_ratio"
        assert ov_path.stat().st_size == bytes_before

        # 5. Trigger compaction cleanly via module helper (`data_dir`).
        res_ok = compact_privacy_overrides(hub_dir, min_bytes=512, min_duplicate_ratio=0.20)
        assert res_ok["compacted"] is True
        assert res_ok["reason"] == "compacted"
        assert res_ok["lines_before"] == 49
        assert res_ok["lines_after"] == 5
        assert res_ok["duplicates_removed"] == 44
        assert res_ok["bytes_after"] < res_ok["bytes_before"]
        assert res_ok["bytes_reclaimed"] == res_ok["bytes_before"] - res_ok["bytes_after"]

        # Exact latest mapping preserved identically!
        assert raw_log.privacy_overrides() == expected_before
        assert expected_before[ids[0]] == {"tier": "redacted", "updated_at": ov_ts + 300, "lock": True}
        assert expected_before[ids[1]] == {"tier": "local_only", "updated_at": ov_ts + 500, "lock": None}
        assert expected_before[ids[2]] == {"tier": "shareable", "updated_at": ov_ts + 700, "lock": False}
        assert expected_before[ids[3]] == {"tier": "local_only", "updated_at": ov_ts + 800, "lock": None}
        assert expected_before[ids[4]] == {"tier": "local_only", "updated_at": ov_ts + 2000, "lock": True}

        # Verify `lock` omitted on disk when None, permissions 0o600, and zero leftover temp files.
        raw_lines = [json.loads(ln) for ln in ov_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(raw_lines) == 5
        by_id_raw = {row["id"]: row for row in raw_lines}
        assert "lock" not in by_id_raw[ids[1]]
        assert "lock" not in by_id_raw[ids[3]]
        assert by_id_raw[ids[0]]["lock"] is True
        assert by_id_raw[ids[2]]["lock"] is False
        assert not list(raw_log.root.glob("*.tmp"))
        if os.name == "posix":
            assert stat.S_IMODE(ov_path.lstat().st_mode) == 0o600

        # Second compaction is an idempotent no-op (also verifying direct `raw/` path acceptance).
        res_again = compact_privacy_overrides(hub_dir / "raw", min_bytes=1, force=True)
        assert res_again["compacted"] is False
        assert res_again["reason"] == "already_compact"

        # 6. Auto-compaction triggers cleanly from record_privacy_override when thresholds are met.
        monkeypatch.setattr(raw_log_mod, "PRIVACY_OVERRIDES_COMPACT_MIN_BYTES", 1024)
        monkeypatch.setattr(raw_log_mod, "PRIVACY_OVERRIDES_COMPACT_MIN_DUP_RATIO", 0.20)
        for step in range(25):
            raw_log.record_privacy_override(ids[5], "local_only", ov_ts + 5000 + step, auto_compact=True)
        post_auto_lines = [ln for ln in ov_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(post_auto_lines) < 20, "Expected auto-compaction to collapse repeated overrides"
        assert raw_log.privacy_overrides()[ids[5]]["updated_at"] == ov_ts + 5024
    finally:
        store.close()

    # 7. Wipe L1 SQLite and rebuild from L0 -> every compacted override & lock restores faithfully!
    for suffix in ("", "-wal", "-shm"):
        p = hub_dir / f"hub.sqlite3{suffix}"
        if p.exists():
            p.unlink()
    rebuilt = HubStore(hub_dir)
    try:
        rebuilt.rebuild_from_l0()
        assert rebuilt.get_raw(ids[0], agent=False)["privacy"]["tier"] == "redacted"
        assert rebuilt.get_raw(ids[0], agent=False)["privacy"].get("locked") is True
        assert rebuilt.get_raw(ids[1], agent=False)["privacy"]["tier"] == "local_only"
        assert rebuilt.get_raw(ids[2], agent=False)["privacy"]["tier"] == "shareable"
        assert rebuilt.get_raw(ids[4], agent=False)["privacy"]["tier"] == "local_only"
        assert rebuilt.get_raw(ids[4], agent=False)["privacy"].get("locked") is True
        assert rebuilt.get_raw(ids[5], agent=False)["privacy"]["tier"] == "local_only"
    finally:
        rebuilt.close()


def test_compact_privacy_overrides_refuses_symlinks_and_fails_closed_on_corrupt(tmp_path: Path) -> None:
    outside = tmp_path / "outside.jsonl"
    outside_text = '{"id":"ev_1","tier":"local_only","updated_at":100}\n' * 5
    outside.write_text(outside_text, encoding="utf-8")

    # 1. Symlinked data_dir refused.
    real_hub = tmp_path / "real_hub"
    (real_hub / "raw").mkdir(parents=True)
    sym_hub = tmp_path / "sym_hub"
    sym_hub.symlink_to(real_hub)
    with pytest.raises(ValueError, match="Symlinked"):
        compact_privacy_overrides(sym_hub, force=True)

    # 2. Symlinked raw/ dir refused.
    hub_sym_raw = tmp_path / "hub_sym_raw"
    hub_sym_raw.mkdir()
    (hub_sym_raw / "raw").symlink_to(real_hub / "raw")
    with pytest.raises(ValueError, match="Symlinked"):
        compact_privacy_overrides(hub_sym_raw, force=True)

    # 3. Symlinked _privacy_overrides.jsonl refused without mutating target.
    hub_sym_file = tmp_path / "hub_sym_file"
    (hub_sym_file / "raw").mkdir(parents=True)
    (hub_sym_file / "raw" / "_privacy_overrides.jsonl").symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinked"):
        compact_privacy_overrides(hub_sym_file, force=True)
    assert outside.read_text(encoding="utf-8") == outside_text

    # 4. Symlinked lock file refused.
    hub_sym_lock = tmp_path / "hub_sym_lock"
    (hub_sym_lock / "raw").mkdir(parents=True)
    (hub_sym_lock / "raw" / "_privacy_overrides.jsonl").write_text(outside_text, encoding="utf-8")
    (hub_sym_lock / "raw" / "._privacy_overrides.lock").symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinked"):
        compact_privacy_overrides(hub_sym_lock, force=True)
    assert outside.read_text(encoding="utf-8") == outside_text

    # 5. Corrupt JSON, invalid tier, non-int updated_at, invalid lock, and empty file ALL fail closed
    # without modifying or deleting the original _privacy_overrides.jsonl.
    hub_corrupt = tmp_path / "hub_corrupt"
    raw_dir = hub_corrupt / "raw"
    raw_dir.mkdir(parents=True)
    ov_path = raw_dir / "_privacy_overrides.jsonl"
    corrupt_cases = [
        '{"id":"ev_1","tier":"local_only","updated_at":100}\n{broken-json\n',
        '{"id":"ev_1","tier":"invalid_tier","updated_at":100}\n',
        '{"id":"ev_1","tier":"local_only","updated_at":"not_int"}\n',
        '{"id":"ev_1","tier":"local_only","updated_at":100,"lock":"yes"}\n',
        "\n   \n",
    ]
    for bad_body in corrupt_cases:
        ov_path.write_text(bad_body, encoding="utf-8")
        with pytest.raises(ValueError):
            compact_privacy_overrides(hub_corrupt, min_bytes=0, min_duplicate_ratio=0.0, force=True)
        assert ov_path.read_text(encoding="utf-8") == bad_body
        assert not list(raw_dir.glob("*.tmp"))


def test_compact_privacy_overrides_concurrent_writers_zero_lost_overrides(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_concurrent"
    raw_dir = hub_dir / "raw"
    raw_log = RawLog(raw_dir)

    # Seed baseline entries.
    for i in range(40):
        raw_log.record_privacy_override(f"seed_{i}", "shareable", 1000 + i, auto_compact=False)
        raw_log.record_privacy_override(f"seed_{i}", "local_only", 2000 + i, auto_compact=False)

    errors: list[BaseException] = []
    expected_final: dict[str, dict[str, Any]] = {
        f"seed_{i}": {"tier": "local_only", "updated_at": 2000 + i, "lock": None}
        for i in range(40)
    }
    expected_lock = threading.Lock()
    stop_compactor = threading.Event()
    compactions_done = 0

    def writer_worker(worker_id: int) -> None:
        try:
            local_log = RawLog(raw_dir)
            for item_idx in range(35):
                rid = f"t{worker_id}_item_{item_idx}"
                for rev in range(3):
                    tier = ("shareable", "redacted", "local_only")[(worker_id + item_idx + rev) % 3]
                    ts = 10_000 + worker_id * 1000 + item_idx * 10 + rev
                    lock_flag = True if (rev == 2 and tier == "local_only") else None
                    local_log.record_privacy_override(
                        rid,
                        tier,
                        ts,
                        lock=lock_flag,
                        auto_compact=False,
                    )
                    if rev == 2:
                        with expected_lock:
                            expected_final[rid] = {"tier": tier, "updated_at": ts, "lock": lock_flag}
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    def compactor_worker() -> None:
        nonlocal compactions_done
        try:
            while not stop_compactor.is_set():
                res = compact_privacy_overrides(hub_dir, min_bytes=0, min_duplicate_ratio=0.0, force=True)
                if res["compacted"]:
                    compactions_done += 1
                time.sleep(0.005)
        except BaseException as exc:  # pragma: no cover - asserted empty below
            errors.append(exc)

    # Also launch a real child process writing concurrently via flock across OS processes!
    subproc_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from context_hub.raw_log import RawLog\n"
        "rl = RawLog(Path(sys.argv[1]))\n"
        "for i in range(40):\n"
        "    rl.record_privacy_override(f'proc_item_{i}', 'shareable', 50000 + i, auto_compact=False)\n"
        "    rl.record_privacy_override(f'proc_item_{i}', 'local_only', 60000 + i, lock=True, auto_compact=False)\n"
    )
    for i in range(40):
        expected_final[f"proc_item_{i}"] = {"tier": "local_only", "updated_at": 60000 + i, "lock": True}

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT / "packages/hub/src"), env.get("PYTHONPATH", "")]
    ).strip(os.pathsep)

    comp_thread = threading.Thread(target=compactor_worker, daemon=True)
    writers = [threading.Thread(target=writer_worker, args=(w,)) for w in range(4)]

    comp_thread.start()
    child = subprocess.Popen(
        [sys.executable, "-c", subproc_code, str(raw_dir)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    for t in writers:
        t.start()
    for t in writers:
        t.join(timeout=30.0)
        assert not t.is_alive()
    out, err = child.communicate(timeout=30.0)
    assert child.returncode == 0, f"Child writer failed: {out}\n{err}"

    stop_compactor.set()
    comp_thread.join(timeout=10.0)
    assert not errors, f"Concurrent errors: {errors!r}"
    assert compactions_done >= 1, "Expected at least one live compaction during concurrent writes"

    # Final compaction and exact completeness proof.
    compact_privacy_overrides(hub_dir, min_bytes=0, min_duplicate_ratio=0.0, force=True)
    actual = raw_log.privacy_overrides()
    assert actual == expected_final
    assert not list(raw_dir.glob("*.tmp"))
    if os.name == "posix":
        assert stat.S_IMODE(raw_log.privacy_overrides_path.lstat().st_mode) == 0o600
