"""Wave 3S-4 regression tests: Collectors Resilience & Tight-Disk Hygiene (`#536`).

Covers:
1. P1-1:
   - `watch_collectors()` bounds in-memory history (`deque(maxlen=64)`) in continuous daemon mode
     (`max_ticks is None`) while preserving full history when `max_ticks` is set.
   - `run_collector()` isolates arbitrary `Exception` subclasses (`KeyError`, `TypeError`,
     `AttributeError`, `RuntimeError`, `subprocess.TimeoutExpired`) without killing the watch loop
     or starving sibling collectors, while preserving `KeyboardInterrupt`/`SystemExit`.
   - `sink.report_status()` failures (e.g. `sqlite3.OperationalError: database is locked`) are
     isolated with throttled sanitized logging and never abort `run_collector()` or `watch_collectors()`.
   - `cli.py:watch` `_on_tick` isolates `relations_backfill.maybe_step()` and
     `curation_dispatcher.maybe_dispatch()` independently with throttled sanitized logging.
2. P1-5:
   - Compressed rollouts use the packaged in-process decoder without shell tools.
     Broken frames must not stall sibling sessions or advance their own checkpoint.
     The AST guard still forbids unbounded subprocess waits throughout collectors.
3. P1-2:
   - Bounded size rotation (`4 MiB + .1`) for `dream.out.log` and `dream.err.log` via
     `rotate_dream_logs()`, respecting active `dream.lock`, refusing symlinks, and wired through
     `sync_dream_launchagent()`, `_BackgroundCurationDispatcher`, and `cli.py:watch`.
4. P1-3:
   - Periodic 24h marker-gated, bounded-batch orphaned `ai_chat` checkpoint GC in `AIChatCollector`
     across both `HubCheckpointStore` and `StandaloneCheckpointStore`, pruning ONLY missing-file
     checkpoints strictly older than 30 days while preserving active, recent, hashed, TCC-blocked,
     unmounted-volume, and other-collector checkpoints.
5. P2-1:
   - `shutil.disk_usage(data_dir)` tight-disk backpressure guard (`< 5 GiB` throttled warn,
     `< 1 GiB` critical pause of `relations_backfill.maybe_step()`, clean recovery on free space).
"""

from __future__ import annotations

import ast
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections import namedtuple
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_collectors import cli as collectors_cli
from context_collectors import runtime as runtime_mod
from context_collectors.ai_chat import AIChatCollector, AIChatPaths
from context_collectors.runtime import (
    WATCH_HISTORY_MAXLEN,
    DirectHubSink,
    HubCheckpointStore,
    StandaloneCheckpointStore,
    SyncReport,
    open_maybe_zstd,
    run_collector,
    watch_collectors,
)
from context_collectors.service import (
    DREAM_LOG_MAX_BYTES,
    rotate_dream_logs,
    sync_dream_launchagent,
)
from context_hub import mobile_sync
from context_hub.models import CollectorStatusIn
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DiskUsage = namedtuple("_DiskUsage", ("total", "used", "free"))
_GIB = 1024**3


class _StubCollector:
    def __init__(
        self,
        name: str,
        source: str,
        *,
        exc: BaseException | None = None,
        created: int = 0,
    ) -> None:
        self.name = name
        self.source = source
        self.exc = exc
        self.created = created
        self.calls = 0

    def doctor(self) -> dict[str, Any]:
        return {"collector": self.name, "ok": True}

    def sync(self, sink: Any, checkpoints: Any) -> SyncReport:
        self.calls += 1
        if self.exc is not None:
            raise self.exc
        return SyncReport(
            collector=self.name,
            source=self.source,
            status="ok",
            created=self.created,
            watermark=f"tick={self.calls}",
        )


class _DummySink:
    def __init__(self, *, report_status_exc: BaseException | None = None) -> None:
        self.report_status_exc = report_status_exc
        self.reported: list[CollectorStatusIn] = []

    def emit_batch(self, collector: str, events: list[Any]) -> dict[str, int]:
        return {"created": len(events), "updated": 0, "existing": 0, "deleted_skipped": 0, "spooled": 0}

    def revoke(self, source: str, connector: str, source_id: str) -> bool:
        return False

    def report_status(self, status_in: CollectorStatusIn) -> None:
        if self.report_status_exc is not None:
            raise self.report_status_exc
        self.reported.append(status_in)

    def drain_spool(self, collector: str) -> int:
        return 0


class _DummyCheckpoints:
    def get(self, collector: str, source_key: str) -> dict[str, Any] | None:
        return None

    def put(self, collector: str, source_key: str, **kwargs: Any) -> dict[str, Any]:
        return {"collector": collector, "source_key": source_key, **kwargs}


# ===========================================================================
# 1. P1-1: Daemon RAM Leak & Crash Isolation
# ===========================================================================


def test_watch_collectors_bounds_history_in_daemon_mode_and_preserves_bounded_max_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`max_ticks=None` keeps bounded `deque(maxlen=64)`; explicit `max_ticks` keeps full history."""
    # Avoid real sleeping so we can simulate 150 daemon ticks in milliseconds.
    mono_state = {"t": 100.0}

    def _fast_mono() -> float:
        mono_state["t"] += 10.0
        return mono_state["t"]

    monkeypatch.setattr(runtime_mod.time, "monotonic", _fast_mono)
    monkeypatch.setattr(runtime_mod.time, "sleep", lambda _s: None)

    col_daemon = _StubCollector("daemon_col", "window", created=1)
    sink = _DummySink()
    cps = _DummyCheckpoints()
    seen_ticks = 0

    def _stop_after_150(_reports: list[SyncReport]) -> None:
        nonlocal seen_ticks
        seen_ticks += 1
        if seen_ticks >= 150:
            os.kill(os.getpid(), signal.SIGTERM)

    daemon_history = watch_collectors(
        [col_daemon],
        sink,
        cps,
        interval_seconds=1.0,
        max_ticks=None,
        on_tick=_stop_after_150,
    )
    assert seen_ticks == 150
    assert isinstance(daemon_history, list)
    assert len(daemon_history) == WATCH_HISTORY_MAXLEN == 64
    # Must retain the *latest* 64 ticks (ticks 87..150), not the first 64.
    assert daemon_history[0][0].watermark == "tick=87"
    assert daemon_history[-1][0].watermark == "tick=150"

    # Explicit `max_ticks=80` (> 64) still returns all 80 ticks for test callers.
    col_bounded = _StubCollector("bounded_col", "window", created=1)
    bounded_history = watch_collectors(
        [col_bounded],
        sink,
        cps,
        interval_seconds=1.0,
        max_ticks=80,
    )
    assert len(bounded_history) == 80
    assert bounded_history[0][0].watermark == "tick=1"
    assert bounded_history[-1][0].watermark == "tick=80"


@pytest.mark.parametrize(
    "exc",
    [
        KeyError("missing_field"),
        TypeError("unexpected NoneType"),
        AttributeError("'NoneType' object has no attribute 'get'"),
        RuntimeError("unexpected parser crash"),
        subprocess.TimeoutExpired(cmd=["zstd", "-dc"], timeout=10.0),
    ],
)
def test_run_collector_isolates_broad_exceptions_and_preserves_sibling_collectors(
    exc: Exception,
) -> None:
    """Arbitrary `Exception` subclasses in one collector NEVER crash `run_collector` or siblings."""
    bad = _StubCollector("flaky_col", "ai_chat", exc=exc)
    good = _StubCollector("healthy_col", "browser", created=2)
    sink = _DummySink()
    cps = _DummyCheckpoints()

    history = watch_collectors([bad, good], sink, cps, interval_seconds=0.5, max_ticks=1)
    assert len(history) == 1
    bad_rep, good_rep = history[0]
    assert bad_rep.status == "error"
    assert type(exc).__name__ in bad_rep.message
    assert bad_rep.errors and type(exc).__name__ in bad_rep.errors[0]
    assert isinstance(bad_rep.error_frames, list)
    assert good_rep.status == "ok"
    assert good_rep.created == 2
    assert len(sink.reported) == 2
    assert sink.reported[0].status == "error"
    assert sink.reported[1].status == "ok"


def test_run_collector_does_not_swallow_keyboard_interrupt() -> None:
    """`BaseException` signals like `KeyboardInterrupt` must still exit cleanly."""
    interrupted = _StubCollector("kb_col", "window", exc=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        run_collector(interrupted, _DummySink(), _DummyCheckpoints())


def test_collector_errors_never_forward_source_bodies_to_diagnostics() -> None:
    secret = "SYNTHETIC_PRIVATE_SESSION_CONTENT"
    sink = _DummySink()
    collector = _StubCollector("alpha", "ai_chat", exc=RuntimeError(secret))
    report = run_collector(collector, sink, _DummyCheckpoints())
    assert report.status == "error" and report.error_frames
    assert "RuntimeError" in report.message
    assert secret not in str(report.to_dict()) and secret not in str(sink.reported)


def test_run_collector_guards_report_status_sqlite_lock_with_throttled_sanitized_log(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Transient `sqlite3.OperationalError: database is locked` in `report_status` never kills watch."""
    runtime_mod._REPORT_STATUS_ERROR_LAST_LOG.clear()
    sink = _DummySink(
        report_status_exc=sqlite3.OperationalError(
            "database is locked at /Users/alice/private/hub.sqlite3"
        )
    )
    col = _StubCollector("lock_test_col", "window", created=3)
    cps = _DummyCheckpoints()

    r1 = run_collector(col, sink, cps)
    r2 = run_collector(col, sink, cps)
    assert r1.status == "ok" and r1.created == 3
    assert r2.status == "ok" and r2.created == 3

    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if "report_status" in ln]
    # Throttled: 2 rapid failures produce only 1 sanitized stderr line, zero raw paths.
    assert len(err_lines) == 1
    assert "OperationalError" in err_lines[0]
    assert "/Users/alice" not in err_lines[0]


def test_cli_watch_on_tick_isolates_backfill_and_curation_hooks_with_throttled_sanitized_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Crashing `relations_backfill` or `curation_dispatcher` never kills `_on_tick` or each other."""
    hub_dir = tmp_path / "hub_watch_hooks"
    HubStore(hub_dir).close()

    monkeypatch.setattr(collectors_cli, "_build_collectors", lambda *a, **kw: [])
    monkeypatch.setattr(mobile_sync, "sync_if_enabled", lambda _store: {"ok": True, "skipped": True})
    monkeypatch.setattr(
        collectors_cli.shutil,
        "disk_usage",
        lambda _p: _DiskUsage(100 * _GIB, 50 * _GIB, 50 * _GIB),
    )

    backfill_calls = 0
    curation_calls = 0
    fake_gh_token = "ghp" + "_" + "1234567890abcdefghij"

    class _BoomBackfill:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def maybe_step(self) -> dict[str, Any]:
            nonlocal backfill_calls
            backfill_calls += 1
            raise RuntimeError(f"backfill failed on /Users/alice/secret.db token={fake_gh_token}")

    class _BoomCuration:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.closed = False

        def maybe_dispatch(self) -> str | None:
            nonlocal curation_calls
            curation_calls += 1
            raise KeyError("bad key /Users/bob/private.json")

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(collectors_cli, "_RelationsBackfillTicker", _BoomBackfill)
    monkeypatch.setattr(collectors_cli, "_BackgroundCurationDispatcher", _BoomCuration)

    def _fake_watch(_cols: Any, _sink: Any, _cp: Any, *, on_tick: Any, **_kw: Any) -> list[Any]:
        # Run 3 consecutive ticks even when BOTH hooks raise every tick.
        on_tick([])
        on_tick([])
        on_tick([])
        return []

    monkeypatch.setattr(collectors_cli, "watch_collectors", _fake_watch)
    # Omit `--max-ticks` so `curation_dispatcher` is instantiated alongside `relations_backfill`.
    rc = collectors_cli.main(["--data-dir", str(hub_dir), "watch", "--collector", "window"])
    assert rc == 0
    assert backfill_calls == 3
    assert curation_calls == 3

    err = capsys.readouterr().err
    bf_lines = [ln for ln in err.splitlines() if "hook 'relations_backfill'" in ln]
    cur_lines = [ln for ln in err.splitlines() if "hook 'curation_dispatcher'" in ln]
    # Throttled: 3 identical failures within 300s emit only 1 log line per hook!
    assert len(bf_lines) == 1
    assert len(cur_lines) == 1
    # Sanitized: zero user paths or secret tokens in stderr or diagnostics JSONL.
    assert "/Users/alice" not in err
    assert "/Users/bob" not in err
    assert fake_gh_token not in err
    diag_file = hub_dir / "logs" / "ai_diagnostics.jsonl"
    assert diag_file.is_file()
    diag_text = diag_file.read_text(encoding="utf-8")
    assert "/Users/alice" not in diag_text
    assert fake_gh_token not in diag_text


# ===========================================================================
# 2. P1-5. In-process decoding and the subprocess guard
# ===========================================================================


@pytest.mark.parametrize("suffix", [".zst", ".zstd"])
def test_open_maybe_zstd_uses_packaged_decoder_and_closes_after_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    if sys.version_info >= (3, 14):
        from compression import zstd
    else:
        from backports import zstd

    path = tmp_path / ("synthetic-rollout.jsonl" + suffix)
    content = b'{"ok":true}\n'
    frame = zstd.compress(content)
    path.write_bytes(frame + frame)

    def no_subprocess(*_a: Any, **_kw: Any) -> None:
        pytest.fail("Packaged history must not invoke a shell tool")

    monkeypatch.setattr(subprocess, "Popen", no_subprocess)
    monkeypatch.setenv("PATH", "")
    with open_maybe_zstd(path) as stream:
        assert stream.read() == content * 2
    assert stream.closed
    with pytest.raises(RuntimeError, match="caller_abort"), open_maybe_zstd(path) as stream:
        assert stream.readline() == content
        raise RuntimeError("caller_abort")
    assert stream.closed

    path.write_bytes(frame[:-1])
    with pytest.raises(ValueError, match="^Incomplete or invalid zstd stream$"), open_maybe_zstd(path) as stream:
        stream.read()
    assert stream.closed


def test_aichat_isolates_corrupt_zstd_archive_while_syncing_sibling_sessions(
    tmp_path: Path,
) -> None:
    """Reject a damaged frame without advancing it or depriving siblings of a receipt."""
    codex_dir = tmp_path / "codex_sessions"
    codex_dir.mkdir()
    good_uid = "22222222-2222-4222-8222-000000000001"
    bad_uid = "22222222-2222-4222-8222-000000000002"
    good_file = codex_dir / f"rollout-2026-12-26-{good_uid}.jsonl"
    good_file.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-26T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": good_uid, "cwd": str(tmp_path)},
            }
        )
        + "\n"
        + json.dumps(
            {
                "timestamp": "2026-12-26T10:00:05Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Sibling codex session survives corrupt zstd"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    corrupt_zst = codex_dir / f"rollout-2026-12-26-{bad_uid}.jsonl.zst"
    corrupt_zst.write_bytes(b"corrupt-or-hung")

    with closing(HubStore(tmp_path / "hub")) as store:
        col = AIChatCollector(
            AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
            data_dir=store.data_dir,
        )
        rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
        assert rep.status == "degraded"
        assert rep.created == 1
        assert rep.skipped_errors == 1
        assert any("ValueError" in e for e in rep.errors)
        cps = HubCheckpointStore(store)
        assert cps.get("ai_chat", f"codex:{corrupt_zst}") is None
        assert cps.get("ai_chat", f"codex:{good_file}")["byte_offset"] == good_file.stat().st_size
        assert str(corrupt_zst) not in str(rep.errors)
        raw_rows = store.list_raw(sources=["ai_chat"], limit=10, agent=True)
        assert len(raw_rows) == 1
        assert "Sibling codex session survives corrupt zstd" in raw_rows[0]["body_text"]


def test_collectors_ast_has_zero_untimed_subprocess_wait_calls() -> None:
    """Shift-left AST guard: every `proc.wait(...)` in collectors MUST pass `timeout=`."""
    collectors_root = _REPO_ROOT / "packages" / "collectors" / "src" / "context_collectors"
    untimed: list[str] = []
    for py_file in sorted(collectors_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "wait":
                # Flag subprocess `.wait()` calls lacking a `timeout` keyword or positional arg.
                has_timeout = bool(node.args) or any(kw.arg == "timeout" for kw in node.keywords)
                if not has_timeout:
                    rel = py_file.relative_to(_REPO_ROOT)
                    untimed.append(f"{rel}:{node.lineno}")
    assert untimed == [], f"Found untimed .wait() calls in collectors: {untimed}"


# ===========================================================================
# 3. P1-2: Dream Log Rotation (`dream.out.log` / `dream.err.log`)
# ===========================================================================


def test_dream_log_rotation_rotates_oversized_respects_active_lock_and_refuses_symlinks(
    tmp_path: Path,
) -> None:
    """`rotate_dream_logs` rotates `> max_bytes` to `.1`, skips active lock, refuses symlinks."""
    data_dir = tmp_path / "hub_dream_logs"
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True)
    out_log = logs_dir / "dream.out.log"
    err_log = logs_dir / "dream.err.log"

    # Under threshold -> no rotation
    out_log.write_bytes(b"a" * 1024)
    err_log.write_bytes(b"b" * 1024)
    assert rotate_dream_logs(data_dir, max_bytes=2048) == []
    assert not (logs_dir / "dream.out.log.1").exists()

    # Over threshold WITH active dream.lock (live current PID) -> defers rotation cleanly!
    out_log.write_bytes(b"x" * 4096)
    err_log.write_bytes(b"y" * 4096)
    lock_file = data_dir / "dream.lock"
    lock_file.write_text(json.dumps({"pid": os.getpid(), "run_key": "daily-test"}), encoding="utf-8")
    assert rotate_dream_logs(data_dir, max_bytes=2048) == []
    assert out_log.exists() and not (logs_dir / "dream.out.log.1").exists()

    # Stale dream.lock (dead PID) -> rotates both logs to `.1` atomically with mode 0600!
    lock_file.write_text(json.dumps({"pid": 999_999_999, "run_key": "daily-stale"}), encoding="utf-8")
    rotated = rotate_dream_logs(data_dir, max_bytes=2048)
    assert rotated == ["dream.out.log", "dream.err.log"]
    assert not out_log.exists() and not err_log.exists()
    out_prev = logs_dir / "dream.out.log.1"
    err_prev = logs_dir / "dream.err.log.1"
    assert out_prev.read_bytes() == b"x" * 4096
    assert err_prev.read_bytes() == b"y" * 4096
    assert (out_prev.stat().st_mode & 0o777) == 0o600
    assert (err_prev.stat().st_mode & 0o777) == 0o600

    # Symlink target refusal: symlinked `dream.out.log` or `.1` must NOT be rotated or clobbered.
    outside_target = tmp_path / "sensitive.txt"
    outside_target.write_bytes(b"z" * 4096)
    out_log.symlink_to(outside_target)
    assert rotate_dream_logs(data_dir, max_bytes=2048) == []
    assert out_log.is_symlink()
    assert outside_target.read_bytes() == b"z" * 4096
    out_log.unlink()

    # Symlinked `.1` backup refusal:
    err_prev.unlink()
    err_prev.symlink_to(outside_target)
    err_log.write_bytes(b"w" * 4096)
    assert rotate_dream_logs(data_dir, max_bytes=2048) == []
    assert err_log.exists()
    assert outside_target.read_bytes() == b"z" * 4096


def test_dream_log_rotation_wired_in_launchagent_sync_and_curation_dispatcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both `sync_dream_launchagent(load=False)` and `_BackgroundCurationDispatcher` rotate dream logs."""
    # 1. sync_dream_launchagent rotates >4 MiB dream.out.log
    hub_a = tmp_path / "hub_launch"
    logs_a = hub_a / "logs"
    logs_a.mkdir(parents=True)
    big_out = logs_a / "dream.out.log"
    big_out.write_bytes(b"L" * (DREAM_LOG_MAX_BYTES + 128))
    sync_dream_launchagent(data_dir=hub_a, agents_dir=tmp_path / "LaunchAgents", load=False)
    assert not big_out.exists()
    assert (logs_a / "dream.out.log.1").stat().st_size == DREAM_LOG_MAX_BYTES + 128

    # 2. _BackgroundCurationDispatcher rotates >4 MiB dream.err.log even when no job is due
    with closing(HubStore(tmp_path / "hub_disp")) as store:
        logs_b = store.data_dir / "logs"
        logs_b.mkdir(parents=True, exist_ok=True)
        big_err = logs_b / "dream.err.log"
        big_err.write_bytes(b"E" * (DREAM_LOG_MAX_BYTES + 64))

        disp = collectors_cli._BackgroundCurationDispatcher(
            store,
            voice_due_fn=lambda _s: False,
            dream_due_fn=lambda _s: False,
            dream_check_interval_seconds=300.0,
        )
        assert disp.maybe_dispatch() is None
        assert not big_err.exists()
        assert (logs_b / "dream.err.log.1").stat().st_size == DREAM_LOG_MAX_BYTES + 64


# ===========================================================================
# 4. P1-3: `ai_chat` Orphaned Checkpoint GC
# ===========================================================================


def _set_checkpoint_updated_at(
    store_or_db: HubStore | Path,
    collector: str,
    source_key: str,
    updated_at_ms: int,
) -> None:
    if isinstance(store_or_db, HubStore):
        with store_or_db._tx(True) as conn:
            conn.execute(
                "UPDATE collector_checkpoints SET updated_at=? WHERE collector=? AND source_key=?",
                (updated_at_ms, collector, source_key),
            )
    else:
        conn = sqlite3.connect(str(store_or_db), timeout=15)
        try:
            conn.execute(
                "UPDATE collector_checkpoints SET updated_at=? WHERE collector=? AND source_key=?",
                (updated_at_ms, collector, source_key),
            )
            conn.commit()
        finally:
            conn.close()


@pytest.mark.parametrize("backend", ["hub", "standalone"])
def test_aichat_orphan_checkpoint_gc_prunes_only_old_missing_files_with_24h_throttle_and_batch_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """Periodic GC prunes only >30d missing path-backed ai_chat checkpoints under batch & 24h caps."""
    now_ms_val = int(time.time() * 1000)
    day_ms = 86_400 * 1000
    old_45d = now_ms_val - 45 * day_ms
    old_35d = now_ms_val - 35 * day_ms
    recent_5d = now_ms_val - 5 * day_ms
    just_under_30d = now_ms_val - (30 * day_ms - 60_000)

    codex_dir = tmp_path / "codex_sessions"
    codex_dir.mkdir()
    existing_old_file = codex_dir / "existing-old-session.jsonl"
    existing_old_file.write_text("", encoding="utf-8")
    # Set file mtime to 60d ago so `since_days=7` excludes it from `work_queue`, proving
    # GC still checks disk existence before deleting!
    old_epoch_s = time.time() - 60 * 86_400
    os.utime(existing_old_file, (old_epoch_s, old_epoch_s))

    hub_store: HubStore | None = None
    if backend == "hub":
        hub_store = HubStore(tmp_path / "hub_gc")
        cps: Any = HubCheckpointStore(hub_store)
        sink: Any = DirectHubSink(hub_store)
        db_target: HubStore | Path = hub_store
        marker_dir = hub_store.data_dir
    else:
        sa_db = tmp_path / "standalone" / "checkpoints.sqlite3"
        cps = StandaloneCheckpointStore(sa_db)
        sink = _DummySink()
        db_target = sa_db
        marker_dir = sa_db.parent

    try:
        # Seed 8 old (>30d) missing path-backed checkpoints (should be pruned in batches of 5)
        orphan_keys: list[str] = []
        for idx in range(8):
            missing_path = codex_dir / "deleted_dir" / f"rollout-orphan-{idx:02d}.jsonl"
            key = f"codex:{missing_path}"
            orphan_keys.append(key)
            cps.put("ai_chat", key, file_size=1024, byte_offset=1024, cursor={"boundary": "b", "state": {"x": idx}})
            # Older indices have strictly older `updated_at` so ordering is deterministic.
            _set_checkpoint_updated_at(db_target, "ai_chat", key, old_45d + idx * 1000)

        # Seed rows that MUST NEVER be deleted:
        # 1. Existing file > 30d old (even when excluded by since_days=7)
        key_existing_old = f"codex:{existing_old_file}"
        cps.put("ai_chat", key_existing_old, file_size=0, byte_offset=0, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(db_target, "ai_chat", key_existing_old, old_45d)

        # 2. Recently deleted file (5d old) and exact-boundary 30d file
        key_recent_missing = f"codex:{codex_dir / 'deleted_dir' / 'recent.jsonl'}"
        cps.put("ai_chat", key_recent_missing, file_size=512, byte_offset=512, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(db_target, "ai_chat", key_recent_missing, recent_5d)

        key_boundary_30d = f"codex:{codex_dir / 'deleted_dir' / 'boundary30d.jsonl'}"
        cps.put("ai_chat", key_boundary_30d, file_size=512, byte_offset=512, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(db_target, "ai_chat", key_boundary_30d, just_under_30d)

        # 3. Hashed desktop store key (`grok-bot:<sha256>`) > 30d old
        key_hashed = "grok-bot:" + ("a" * 64)
        cps.put("ai_chat", key_hashed, file_size=100, byte_offset=100, cursor={"reader_version": 2})
        _set_checkpoint_updated_at(db_target, "ai_chat", key_hashed, old_45d)

        # 4. Path where `os.lstat` raises PermissionError (TCC denied) > 30d old
        tcc_path = codex_dir / "transcript.jsonl"
        key_tcc = f"codex:{tcc_path}"
        cps.put("ai_chat", key_tcc, file_size=256, byte_offset=256, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(db_target, "ai_chat", key_tcc, old_35d)

        # 5. Unmounted external volume path `/Volumes/NotMountedTestVol/...` > 30d old
        key_unmounted = "codex:/Volumes/NotMountedTestVolWave3S/session.jsonl"
        cps.put("ai_chat", key_unmounted, file_size=256, byte_offset=256, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(db_target, "ai_chat", key_unmounted, old_35d)

        # 6. Other collector (`audio`) checkpoint > 30d old with missing path
        key_other_col = f"inbox:{codex_dir / 'deleted_dir' / 'audio.json'}"
        cps.put("audio", key_other_col, file_size=128, cursor={"asr_done": True})
        _set_checkpoint_updated_at(db_target, "audio", key_other_col, old_45d)

        real_lstat = os.lstat

        def _tcc_aware_lstat(p: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if str(p) == str(tcc_path):
                raise PermissionError("Operation not permitted (TCC)")
            return real_lstat(p, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", _tcc_aware_lstat)

        col = AIChatCollector(
            AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
            since_days=7.0,
            checkpoint_gc_interval_seconds=86_400.0,
            checkpoint_gc_min_age_days=30.0,
            checkpoint_gc_batch_size=5,
        )

        # Pass 1: prunes oldest 5 orphans only (bounded batch=5) and writes 24h marker!
        rep1 = col.sync(sink, cps)
        assert rep1.orphaned_checkpoints_pruned == 5
        assert "pruned_checkpoints=5" in (rep1.watermark or "")
        remaining1 = cps.get_all("ai_chat")
        for k in orphan_keys[:5]:
            assert k not in remaining1
        for k in orphan_keys[5:]:
            assert k in remaining1
        marker_file = marker_dir / "ai_chat_checkpoint_gc.json"
        assert marker_file.is_file()

        # Pass 2 immediately (same collector + brand new collector reading marker): 24h throttle -> 0 pruned!
        rep2 = col.sync(sink, cps)
        assert rep2.orphaned_checkpoints_pruned == 0
        col_restarted = AIChatCollector(
            AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
            since_days=7.0,
            checkpoint_gc_interval_seconds=86_400.0,
            checkpoint_gc_min_age_days=30.0,
            checkpoint_gc_batch_size=5,
        )
        rep3 = col_restarted.sync(sink, cps)
        assert rep3.orphaned_checkpoints_pruned == 0
        assert len([k for k in orphan_keys[5:] if k in cps.get_all("ai_chat")]) == 3

        # Backdate marker by 25 hours -> restarted collector prunes remaining 3 orphans!
        marker_file.write_text(
            json.dumps({"last_gc_at_ms": now_ms_val - 25 * 3600 * 1000, "last_pruned": 5}),
            encoding="utf-8",
        )
        col_next_day = AIChatCollector(
            AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}),
            since_days=7.0,
            checkpoint_gc_interval_seconds=86_400.0,
            checkpoint_gc_min_age_days=30.0,
            checkpoint_gc_batch_size=5,
        )
        rep4 = col_next_day.sync(sink, cps)
        assert rep4.orphaned_checkpoints_pruned == 3
        remaining_final = cps.get_all("ai_chat")
        for k in orphan_keys:
            assert k not in remaining_final

        # ALL protected checkpoints MUST remain intact!
        for must_keep in (
            key_existing_old,
            key_recent_missing,
            key_boundary_30d,
            key_hashed,
            key_tcc,
            key_unmounted,
        ):
            assert must_keep in remaining_final, f"Unexpectedly pruned protected checkpoint: {must_keep}"
        assert cps.get("audio", key_other_col) is not None
    finally:
        if hub_store is not None:
            hub_store.close()


def test_aichat_orphan_gc_survives_sqlite_lock_without_advancing_marker_and_respects_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Locked DB defers GC cleanly without advancing marker; read-only store performs zero writes."""
    hub_dir = tmp_path / "hub_gc_lock"
    old_ts = int(time.time() * 1000) - 45 * 86_400 * 1000
    codex_dir = tmp_path / "codex_sessions"
    codex_dir.mkdir()
    orphan_key = f"codex:{codex_dir / 'gone' / 'locked.jsonl'}"

    with closing(HubStore(hub_dir)) as store:
        cps = HubCheckpointStore(store)
        cps.put("ai_chat", orphan_key, file_size=100, byte_offset=100, cursor={"boundary": "b"})
        _set_checkpoint_updated_at(store, "ai_chat", orphan_key, old_ts)

        attempts = []

        def _locked_delete(*_a: Any, **_kw: Any) -> int:
            attempts.append(1)
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(cps, "delete_many", _locked_delete)
        col = AIChatCollector(AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}))
        rep = col.sync(DirectHubSink(store), cps)
        assert rep.status == "ok"
        assert rep.orphaned_checkpoints_pruned == 0
        assert attempts == [1]
        # Marker must NOT have been written when delete failed so next pass retries.
        assert not (hub_dir / "ai_chat_checkpoint_gc.json").exists()
        assert cps.get("ai_chat", orphan_key) is not None

    # Read-only store must never delete or write marker
    with closing(HubStore(hub_dir, read_only=True)) as ro_store:
        ro_cps = HubCheckpointStore(ro_store)
        col_ro = AIChatCollector(AIChatPaths(codex_sessions=codex_dir, enabled_providers={"codex"}))
        rep_ro = col_ro.sync(_DummySink(), ro_cps)
        assert rep_ro.orphaned_checkpoints_pruned == 0
        assert not (hub_dir / "ai_chat_checkpoint_gc.json").exists()
        assert ro_cps.get("ai_chat", orphan_key) is not None


@pytest.mark.parametrize("backend", ["hub", "standalone"])
def test_gc_skips_new_acknowledgements_partial_private_and_unapproved_sources(
    tmp_path: Path, backend: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "sessions"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    (root / ".cloud.jsonl.icloud").write_bytes(b"")
    old = int(time.time() * 1000) - 45 * 86_400_000
    hub = HubStore(tmp_path / "gc") if backend == "hub" else None
    db: HubStore | Path = hub if hub else tmp_path / "standalone" / "db.sqlite"
    cps = HubCheckpointStore(hub) if hub else StandaloneCheckpointStore(Path(db))
    reader = AIChatCollector(AIChatPaths(codex_sessions=root, enabled_providers={"codex"}))
    try:
        keys: dict[str, str] = {}
        for label, cursor in (
            ("private", {"state": {"private_session": True}}),
            ("reply", {"state": {"handoff_turn": True}}),
            ("migration", {"visibility_through_line": 10}),
            ("budget", {"budget_paused": True}),
            ("malformed", {"malformed": 1}),
            ("partial", {}),
            ("cloud", {}),
            ("link/missing", {}),
            ("race", {}),
            ("orphan", {}),
        ):
            key = f"codex:{root / (label + '.jsonl')}"
            keys[label] = key
            cps.put("ai_chat", key, file_size=42, byte_offset=30 if label == "partial" else 42,
                    cursor={"boundary": "b", **cursor})
            _set_checkpoint_updated_at(db, "ai_chat", key, old)
        for label, key in (
            ("outside", f"codex:{outside / 'unapproved.jsonl'}"),
            ("disabled", f"claude:{root / 'disabled.jsonl'}"),
            ("traversal", f"codex:{root / '..' / 'unapproved.jsonl'}"),
        ):
            keys[label] = key
            cps.put("ai_chat", key, file_size=42, byte_offset=42, cursor={"boundary": "b"})
            _set_checkpoint_updated_at(db, "ai_chat", key, old)

        probed = []
        check_missing = reader._is_path_definitively_missing

        def probe(start: Path, path: Path) -> bool:
            probed.append(path)
            return check_missing(start, path)

        monkeypatch.setattr(reader, "_is_path_definitively_missing", probe)
        # A concurrent scan can refresh the same key after the file probe.
        snapshot = cps.get_all_stats("ai_chat")
        cps.put("ai_chat", keys["race"], file_size=99, byte_offset=99, cursor={"boundary": "fresh"})
        removed = reader._maybe_gc_orphaned_checkpoints(cps, snapshot, active_source_keys=set())
        assert removed == 1
        remaining = cps.get_all("ai_chat")
        assert set(remaining) == set(keys.values()) - {keys["orphan"]}
        assert remaining[keys["race"]]["cursor"]["boundary"] == "fresh"
        assert all(Path(keys[k].partition(":")[2]) not in probed for k in ("outside", "disabled", "traversal"))
    finally:
        if hub is not None:
            hub.close()


# ===========================================================================
# 5. P2-1: Tight-Disk Backpressure Guard (`shutil.disk_usage`)
# ===========================================================================


def test_check_disk_space_and_guard_thresholds_throttling_and_recovery(tmp_path: Path) -> None:
    """<5 GiB warns (throttled), <1 GiB sets `pause_backfill=True`, recovery resets cleanly."""
    data_dir = tmp_path / "hub_disk"
    data_dir.mkdir()

    ok_res = collectors_cli.check_disk_space(
        data_dir, usage_fn=lambda _p: _DiskUsage(100 * _GIB, 90 * _GIB, 10 * _GIB)
    )
    assert ok_res["ok"] is True
    assert ok_res["level"] == "ok"
    assert ok_res["pause_backfill"] is False

    warn_res = collectors_cli.check_disk_space(
        data_dir, usage_fn=lambda _p: _DiskUsage(100 * _GIB, 97 * _GIB, 3 * _GIB)
    )
    assert warn_res["level"] == "warn"
    assert warn_res["pause_backfill"] is False

    crit_res = collectors_cli.check_disk_space(
        data_dir, usage_fn=lambda _p: _DiskUsage(100 * _GIB, 99 * _GIB + _GIB // 2, _GIB // 2)
    )
    assert crit_res["level"] == "critical"
    assert crit_res["pause_backfill"] is True

    def _os_err(_p: Path) -> Any:
        raise OSError("statvfs failed")

    err_res = collectors_cli.check_disk_space(data_dir, usage_fn=_os_err)
    assert err_res["ok"] is False
    assert err_res["level"] == "unknown"
    assert err_res["pause_backfill"] is False

    # Throttled _DiskSpaceGuard state transitions: warn -> warn (suppressed) -> critical (immediate!) -> ok (recovery!)
    buf = io.StringIO()
    free_box = {"bytes": 3 * _GIB}
    guard = collectors_cli._DiskSpaceGuard(
        data_dir,
        cooldown_seconds=900.0,
        stream=buf,
        usage_fn=lambda _p: _DiskUsage(100 * _GIB, 100 * _GIB - free_box["bytes"], free_box["bytes"]),
    )

    s1 = guard.check()
    assert s1["level"] == "warn" and s1["pause_backfill"] is False
    s2 = guard.check()  # suppressed within 900s cooldown
    assert s2["level"] == "warn"
    lines_after_warn = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines_after_warn) == 1
    assert "WARNING low disk space" in lines_after_warn[0]
    assert str(data_dir) not in lines_after_warn[0]

    # Escalating from warn -> critical emits immediately even inside cooldown!
    free_box["bytes"] = int(0.5 * _GIB)
    s3 = guard.check()
    assert s3["level"] == "critical" and s3["pause_backfill"] is True
    s4 = guard.check()  # suppressed repeat critical
    assert s4["pause_backfill"] is True
    lines_after_crit = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines_after_crit) == 2
    assert "CRITICAL low disk space" in lines_after_crit[1]
    assert "pausing background backfill" in lines_after_crit[1]

    # Recovery back above 5 GiB logs recovery line once
    free_box["bytes"] = 8 * _GIB
    s5 = guard.check()
    assert s5["level"] == "ok" and s5["pause_backfill"] is False
    s6 = guard.check()
    assert s6["level"] == "ok"
    lines_after_rec = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines_after_rec) == 3
    assert "Disk space recovered" in lines_after_rec[2]


def test_cli_watch_pauses_relations_backfill_under_1gib_and_resumes_when_free_space_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """End-to-end `cli.py:watch`: `<1 GiB` skips `relations_backfill`, `<5 GiB` warns, recovery resumes."""
    hub_dir = tmp_path / "hub_disk_watch"
    HubStore(hub_dir).close()

    monkeypatch.setattr(collectors_cli, "_build_collectors", lambda *a, **kw: [])
    monkeypatch.setattr(mobile_sync, "sync_if_enabled", lambda _store: {"ok": True, "skipped": True})

    free_seq = [int(0.5 * _GIB), 3 * _GIB, 12 * _GIB]
    idx = {"i": 0}

    def _disk_probe(_path: Path) -> _DiskUsage:
        cur = free_seq[min(idx["i"], len(free_seq) - 1)]
        idx["i"] += 1
        return _DiskUsage(100 * _GIB, 100 * _GIB - cur, cur)

    monkeypatch.setattr(collectors_cli.shutil, "disk_usage", _disk_probe)

    bf_steps: list[int] = []

    class _SpyBackfill:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def maybe_step(self) -> dict[str, Any]:
            bf_steps.append(idx["i"])
            return {"ok": True, "completed": False, "processed": 1}

    monkeypatch.setattr(collectors_cli, "_RelationsBackfillTicker", _SpyBackfill)

    def _fake_watch(_cols: Any, _sink: Any, _cp: Any, *, on_tick: Any, **_kw: Any) -> list[Any]:
        on_tick([])  # tick 1: 0.5 GiB -> critical -> skip backfill!
        on_tick([])  # tick 2: 3.0 GiB -> warn -> backfill runs!
        on_tick([])  # tick 3: 12.0 GiB -> ok -> backfill runs + recovery logged!
        return []

    monkeypatch.setattr(collectors_cli, "watch_collectors", _fake_watch)
    rc = collectors_cli.main(
        ["--data-dir", str(hub_dir), "watch", "--collector", "window", "--max-ticks", "3"]
    )
    assert rc == 0
    # Tick 1 (critical <1 GiB) skipped; ticks 2 and 3 ran!
    assert bf_steps == [2, 3]
    err = capsys.readouterr().err
    assert "CRITICAL low disk space" in err
    assert "WARNING low disk space" in err
    assert "Disk space recovered" in err
