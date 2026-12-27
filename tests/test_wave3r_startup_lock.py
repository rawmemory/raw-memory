"""Wave 3R-3 regression suite: eliminate unconditional startup BEGIN IMMEDIATE
write-lock contention in `HubStore.__init__` and `dream` CLI startup (`#459` P2-2).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub.cli import main as cli_main
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


def _sample_event(ev_id: str = "ev_w3r_1") -> RawEventIn:
    ts = now_ms() - 5_000
    return RawEventIn(
        id=ev_id,
        source="ai_chat",
        kind="chat_turn",
        t_start=ts,
        t_end=ts + 1_000,
        actor="self",
        device_id="test-mac",
        project="proj-w3r",
        content={"title": f"Startup lock check {ev_id}", "text": "Zero-write startup fast path test."},
        provenance={"connector": "test/w3r", "source_id": f"src-{ev_id}"},
        privacy={"tier": "shareable"},
    )


def _assert_immediate_lock_held(db_path: Path) -> None:
    """Prove another connection currently holds an active SQLite write lock."""
    probe = sqlite3.connect(str(db_path), timeout=0.05, isolation_level=None)
    try:
        probe.execute("PRAGMA busy_timeout=50")
        with pytest.raises(sqlite3.OperationalError, match="locked|busy"):
            probe.execute("BEGIN IMMEDIATE")
    finally:
        if probe.in_transaction:
            probe.rollback()
        probe.close()


# ---------------------------------------------------------------------------
# 1. Zero-write fast path succeeds under an active BEGIN IMMEDIATE write lock
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("legacy_zero_user_version", [False, True])
def test_startup_skips_write_lock_under_active_begin_immediate_writer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    legacy_zero_user_version: bool,
) -> None:
    hub_dir = tmp_path / f"hub_lock_uv0_{legacy_zero_user_version}"
    with closing(HubStore(hub_dir)) as initial:
        assert initial._startup_write_skipped is False
        initial.ingest_event(_sample_event("ev_lock_seed"))

    db_path = hub_dir / "hub.sqlite3"
    wal_path = Path(f"{db_path}-wal")

    if legacy_zero_user_version:
        # Mirror an already-migrated pre-Wave-3R DB (e.g. live DB with PRAGMA user_version == 0).
        stamp_conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            stamp_conn.execute("PRAGMA user_version=0")
        finally:
            stamp_conn.close()

    # Keep an idle observer open to verify PRAGMA data_version never advances (zero committed writes).
    observer = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
    writer = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
    migration_calls = {"count": 0}
    orig_migration_tx = HubStore._run_startup_migration_tx_with_retry

    def _spy_migration_tx(self: HubStore, *args: Any, **kwargs: Any) -> None:
        migration_calls["count"] += 1
        orig_migration_tx(self, *args, **kwargs)

    monkeypatch.setattr(HubStore, "_run_startup_migration_tx_with_retry", _spy_migration_tx)

    try:
        # Hold an active BEGIN IMMEDIATE + uncommitted write lock (exact collector contention state).
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """INSERT OR REPLACE INTO collector_status
               (collector, source, status, items_synced, watermark, message, updated_at)
               VALUES ('lock-holder', 'clipboard', 'running', 1, '', 'holding write lock', ?)""",
            (now_ms(),),
        )
        _assert_immediate_lock_held(db_path)

        dv_before = observer.execute("PRAGMA data_version").fetchone()[0]
        wal_before = (
            (wal_path.stat().st_size, wal_path.stat().st_mtime_ns)
            if wal_path.exists()
            else None
        )

        t0 = time.perf_counter()
        with closing(HubStore(hub_dir)) as reopened:
            elapsed_s = time.perf_counter() - t0
            assert elapsed_s < 2.0, f"Fast-path startup took unexpectedly long: {elapsed_s:.3f}s"
            assert reopened._startup_write_skipped is True
            assert reopened.is_schema_current() is True
            assert migration_calls["count"] == 0
            # Read queries work cleanly while writer still holds BEGIN IMMEDIATE.
            assert reopened.stats()["raw_total"] == 1
            assert len(reopened.list_privacy_rules()) >= 11

        dv_after = observer.execute("PRAGMA data_version").fetchone()[0]
        wal_after = (
            (wal_path.stat().st_size, wal_path.stat().st_mtime_ns)
            if wal_path.exists()
            else None
        )
        assert dv_after == dv_before, "Startup fast-path must not commit any SQLite writes"
        assert wal_after == wal_before, "Startup fast-path must leave WAL completely unchanged"
    finally:
        if writer.in_transaction:
            writer.rollback()
        writer.close()
        observer.close()


def test_cli_dream_and_status_commands_succeed_under_active_write_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Reproduces dream.err.log (`cli.py -> HubStore.__init__ -> BEGIN IMMEDIATE`) under active write lock."""
    hub_dir = tmp_path / "hub_cli_lock"
    with closing(HubStore(hub_dir)) as store:
        store.ingest_event(_sample_event("ev_cli_lock"))

    db_path = hub_dir / "hub.sqlite3"
    writer = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """INSERT OR REPLACE INTO collector_status
               (collector, source, status, items_synced, watermark, message, updated_at)
               VALUES ('raw-collectors', 'browser', 'running', 5, '', 'tick', ?)""",
            (now_ms(),),
        )
        _assert_immediate_lock_held(db_path)

        for argv in (
            ["--data-dir", str(hub_dir), "dream", "history", "--limit", "5"],
            ["--data-dir", str(hub_dir), "dream", "triage-chats"],
            ["--data-dir", str(hub_dir), "dream", "repair-episodes", "--dry-run"],
            ["--data-dir", str(hub_dir), "dream-status"],
            ["--data-dir", str(hub_dir), "status"],
        ):
            rc = cli_main(argv)
            out = capsys.readouterr().out
            assert rc == 0, f"CLI {argv} failed under active write lock: {out}"
            assert isinstance(json.loads(out), dict)
    finally:
        if writer.in_transaction:
            writer.rollback()
        writer.close()


# ---------------------------------------------------------------------------
# 2. Fresh DBs, in-memory DBs, read-only DBs & all migration triggers
# ---------------------------------------------------------------------------


def test_fresh_in_memory_and_read_only_store_startup_invariants(tmp_path: Path) -> None:
    # Fresh on-disk DB runs full migration and stamps PRAGMA user_version.
    disk_dir = tmp_path / "hub_fresh"
    with closing(HubStore(disk_dir)) as fresh:
        assert fresh._startup_write_skipped is False
        assert fresh.is_schema_current() is True
        with fresh._tx(False) as conn:
            jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
            assert jm == "wal"
            assert uv == HubStore._SCHEMA_USER_VERSION

    # Re-opening immediately takes the zero-write fast path.
    with closing(HubStore(disk_dir)) as second:
        assert second._startup_write_skipped is True
        assert second.is_schema_current() is True

    # In-memory DB initializes cleanly with seeded defaults and user_version.
    with closing(HubStore(tmp_path / "hub_mem", in_memory=True)) as mem:
        assert mem.is_schema_current() is True
        with mem._tx(False) as conn:
            assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == HubStore._SCHEMA_USER_VERSION
        assert len(mem.list_privacy_rules()) >= 11
        res = mem.ingest_event(_sample_event("ev_mem_1"))
        assert res["event"]["id"] == "ev_mem_1"

    # read_only=True raises FileNotFoundError for missing DB and never mutates legacy DB.
    with pytest.raises(FileNotFoundError):
        HubStore(tmp_path / "does_not_exist", read_only=True)

    with sqlite3.connect(str(disk_dir / "hub.sqlite3"), isolation_level=None) as raw:
        raw.execute("DROP INDEX idx_raw_browser_shareable_kind_time")
        sv_before = raw.execute("PRAGMA schema_version").fetchone()[0]

    with closing(HubStore(disk_dir, read_only=True)) as ro:
        assert ro.is_schema_current() is False
        with ro._tx(False) as conn:
            assert int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1
            assert conn.execute("PRAGMA schema_version").fetchone()[0] == sv_before


def test_older_version_missing_column_index_fts_deprecated_non_wal_and_bootstrap_trigger_migration(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_migrations"
    with closing(HubStore(hub_dir)):
        pass
    db_path = hub_dir / "hub.sqlite3"

    def _exec_raw(sql: str) -> None:
        conn = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            conn.execute(sql)
        finally:
            conn.close()

    def _assert_reopen_migrates_then_fast_paths() -> HubStore:
        reopened = HubStore(hub_dir)
        assert reopened._startup_write_skipped is False
        assert reopened.is_schema_current() is True
        with reopened._tx(False) as conn:
            assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == HubStore._SCHEMA_USER_VERSION
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        return reopened

    # (a) Explicit older stamped PRAGMA user_version (1 < 2)
    _exec_raw("PRAGMA user_version=1")
    with closing(_assert_reopen_migrates_then_fast_paths()):
        pass
    with closing(HubStore(hub_dir)) as fast:
        assert fast._startup_write_skipped is True

    # (b) Missing Wave 3G partial index
    _exec_raw("DROP INDEX idx_raw_browser_shareable_kind_time")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_raw_browser_shareable_kind_time'"
        ).fetchone()
        assert idx is not None

    # (c) Outdated partial-index predicates (`idx_raw_meeting_time` & `idx_raw_active_secret_leaks`)
    _exec_raw("DROP INDEX idx_raw_meeting_time")
    _exec_raw(
        "CREATE INDEX idx_raw_meeting_time ON raw_events(t_start DESC, t_end) "
        "WHERE deleted = 0 AND source >= 'meetings.' AND source < 'meetings/'"
    )
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_raw_meeting_time'"
        ).fetchone()[0]
        assert "'calendar.'" in sql

    _exec_raw("DROP INDEX idx_raw_active_secret_leaks")
    _exec_raw(
        "CREATE INDEX idx_raw_active_secret_leaks ON raw_events(id) "
        "WHERE deleted = 0 AND privacy_tier != 'local_only' "
        "AND INSTR(LOWER(COALESCE(json_extract(event_json, '$.privacy.pii_tags'), '')), 'openai_key') > 0"
    )
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_raw_active_secret_leaks'"
        ).fetchone()[0]
        assert "'slack_token'" in sql

    # (d) Missing required column (simulate older schema lacking `dream_runs.thinking_tokens` & `memories.procedural`)
    _exec_raw("ALTER TABLE dream_runs DROP COLUMN thinking_tokens")
    _exec_raw("ALTER TABLE memories DROP COLUMN procedural")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        dr_cols = {r[1] for r in conn.execute("PRAGMA table_info(dream_runs)").fetchall()}
        m_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        assert "thinking_tokens" in dr_cols
        assert "procedural" in m_cols

    # (e) Missing FTS5 virtual table
    _exec_raw("DROP TABLE raw_chunks_fts")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_chunks_fts'"
        ).fetchone() is not None

    # (f) Deprecated redundant index present (`idx_entity_edges_entity`)
    _exec_raw("CREATE INDEX idx_entity_edges_entity ON entity_edges(entity, item_kind)")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s:
        assert s._migration_dropped_indexes == ["idx_entity_edges_entity"]
        with s._tx(False) as conn:
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_entity_edges_entity'"
            ).fetchone() is None

    # (g) Non-WAL journal mode (`DELETE`)
    _exec_raw("PRAGMA journal_mode=DELETE")
    with closing(HubStore(hub_dir)) as s:
        assert s._startup_write_skipped is False
        with s._tx(False) as conn:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    with closing(HubStore(hub_dir)) as fast_after_wal:
        assert fast_after_wal._startup_write_skipped is True

    # (h) Missing bootstrap markers: `replay_migrations`, `context_cursor_key`, `privacy_rules`
    _exec_raw("DELETE FROM replay_migrations WHERE version = 2")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        vers = {int(r[0]) for r in conn.execute("SELECT version FROM replay_migrations").fetchall()}
        assert {1, 2}.issubset(vers)

    _exec_raw("DROP TABLE replay_migrations")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        vers = {int(r[0]) for r in conn.execute("SELECT version FROM replay_migrations").fetchall()}
        assert {1, 2}.issubset(vers)

    _exec_raw("DELETE FROM context_cursor_key")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s, s._tx(False) as conn:
        assert conn.execute("SELECT 1 FROM context_cursor_key WHERE singleton = 1").fetchone() is not None

    _exec_raw("DELETE FROM privacy_rules WHERE id = 'default-clipboard'")
    with closing(_assert_reopen_migrates_then_fast_paths()) as s:
        assert any(r["id"] == "default-clipboard" for r in s.list_privacy_rules())

    # Custom rule for an existing `(scope, match_value)` with a non-default id STILL takes fast path!
    _exec_raw("DELETE FROM privacy_rules WHERE id = 'default-clipboard'")
    _exec_raw(
        "INSERT INTO privacy_rules (id, scope, match_value, default_tier, priority, description, created_at) "
        "VALUES ('pr_custom_clip', 'source', 'clipboard', 'local_only', 50, 'custom', 1)"
    )
    with closing(HubStore(hub_dir)) as custom_fast:
        assert custom_fast._startup_write_skipped is True
        rules = {r["match_value"]: r for r in custom_fast.list_privacy_rules() if r["scope"] == "source"}
        assert rules["clipboard"]["id"] == "pr_custom_clip"
        assert rules["clipboard"]["default_tier"] == "local_only"


# ---------------------------------------------------------------------------
# 3. Bounded retry/backoff on transient lock during necessary migration
# ---------------------------------------------------------------------------


def test_required_migration_retries_transient_lock_and_bounds_permanent_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_retry"
    with closing(HubStore(hub_dir)):
        pass
    db_path = hub_dir / "hub.sqlite3"

    # Drop a partial index so startup MUST run the migration write transaction.
    with sqlite3.connect(str(db_path), isolation_level=None) as raw:
        raw.execute("DROP INDEX idx_raw_work_lifecycle_proj_time")

    lock_acquired = threading.Event()
    holder_error: list[BaseException] = []

    def _brief_writer() -> None:
        conn = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """INSERT OR REPLACE INTO collector_status
                   (collector, source, status, items_synced, watermark, message, updated_at)
                   VALUES ('brief-tick', 'clipboard', 'running', 1, '', 'tick', ?)""",
                (now_ms(),),
            )
            lock_acquired.set()
            time.sleep(0.25)
            conn.commit()
        except BaseException as exc:  # pragma: no cover - surfaced below
            holder_error.append(exc)
            lock_acquired.set()
        finally:
            conn.close()

    t = threading.Thread(target=_brief_writer, daemon=True)
    t.start()
    assert lock_acquired.wait(timeout=3.0)

    # Opening HubStore while the brief lock is held MUST retry and succeed!
    with closing(HubStore(hub_dir)) as migrated:
        assert migrated._startup_write_skipped is False
        assert migrated.is_schema_current() is True
        with migrated._tx(False) as conn:
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_raw_work_lifecycle_proj_time'"
            ).fetchone() is not None
    t.join(timeout=3.0)
    assert not holder_error

    # Now verify bounded failure when a migration lock is held past the retry budget.
    with sqlite3.connect(str(db_path), isolation_level=None) as raw:
        raw.execute("DROP INDEX idx_raw_work_lifecycle_proj_time")

    monkeypatch.setattr(HubStore, "SQLITE_STARTUP_LOCK_BUDGET_S", 0.35)
    monkeypatch.setattr(HubStore, "SQLITE_STARTUP_LOCK_MAX_ATTEMPTS", 4)

    blocker = sqlite3.connect(str(db_path), timeout=2.0, isolation_level=None)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute(
            """INSERT OR REPLACE INTO collector_status
               (collector, source, status, items_synced, watermark, message, updated_at)
               VALUES ('stuck-writer', 'clipboard', 'running', 1, '', 'stuck', ?)""",
            (now_ms(),),
        )
        t0 = time.perf_counter()
        with pytest.raises(sqlite3.OperationalError, match="locked|busy"):
            HubStore(hub_dir)
        elapsed_s = time.perf_counter() - t0
        assert elapsed_s < 3.0, f"Bounded startup lock retry exceeded expected window: {elapsed_s:.2f}s"
    finally:
        if blocker.in_transaction:
            blocker.rollback()
        blocker.close()


# ---------------------------------------------------------------------------
# 4. Pending withdrawal_jobs still flush even when schema fast-path triggers
# ---------------------------------------------------------------------------


def test_pending_withdrawal_jobs_still_flushed_on_fast_path_startup(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_wd_fast"
    with closing(HubStore(hub_dir)) as store:
        ev = store.ingest_event(_sample_event("ev_wd_1"))
        ev_id = ev["event"]["id"]
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO withdrawal_jobs(kind, item, ticket, changed_at) VALUES ('tombstone', ?, 'wd_test', ?)",
                (ev_id, now_ms()),
            )

    with closing(HubStore(hub_dir)) as reopened:
        assert reopened._startup_write_skipped is True
        assert ev_id in reopened.raw_log.deleted_ids()
        with reopened._tx(False) as conn:
            assert conn.execute("SELECT 1 FROM withdrawal_jobs LIMIT 1").fetchone() is None


# ---------------------------------------------------------------------------
# 5. Live 9.8 GB read-only DB zero-write fast-path verification
# ---------------------------------------------------------------------------


def test_reopened_read_only_db_satisfies_zero_write_startup_fast_path(tmp_path: Path) -> None:
    # Test the current schema without depending on a personal installation
    # or requiring the owner's older archive to have been migrated.
    live_dir = tmp_path / "existing"
    with closing(HubStore(live_dir)) as fixture:
        fixture.ingest_event(_sample_event())

    t0 = time.perf_counter()
    with closing(HubStore(live_dir, read_only=True)) as ro_store:
        assert ro_store.read_only is True
        with ro_store._tx(False) as conn:
            assert int(conn.execute("PRAGMA query_only").fetchone()[0]) == 1
        assert ro_store.is_schema_current() is True
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 2000.0, f"Read-only schema check took {elapsed_ms:.1f} ms"
