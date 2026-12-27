"""Wave 4G-2 (P1-1): Regression, isolation, and DoS-resistance tests for `context_stream.internal_id`."""

from __future__ import annotations

import gc
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_hub import context_stream
from context_hub.api import create_app
from context_hub.context_stream import RawContext, event_ref, internal_id, public_id
from context_hub.models import new_ulid, now_ms
from context_hub.store import HubStore, HubStoreError


def _make_event(raw_id: str, ts: int, text: str = "synthetic body") -> dict:
    return {
        "id": raw_id,
        "source": "ai_chat",
        "kind": "chat_turn",
        "actor": "self",
        "privacy": {"tier": "shareable"},
        "t_start": ts,
        "project": "wave4g-test",
        "content": {"text": text},
        "context": {
            "role": "user",
            "session_id": "sess-w4g",
            "provider": "test",
            "origin": "user",
        },
        "provenance": {
            "connector": "chat-history/test",
            "source_id": f"src:{raw_id}:{ts}",
        },
    }


def _create_bare_db(path: Path, ids: list[str], *, wal: bool = False) -> None:
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        if wal:
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE raw_events (id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO raw_events(id) VALUES (?)", [(rid,) for rid in ids])
    finally:
        conn.close()


def test_valid_opaque_handles_all_unsafe_classes_and_standard_ulids(tmp_path: Path) -> None:
    """Every raw_id that `public_id()` maps to `opaque.<64-hex>` resolves back identically."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 10_000

    # Runtime-assembled synthetic PII/key-shaped IDs (zero static secret literals).
    synth_mobile = "ev_" + "138" + "0013" + "8000"
    synth_uscc = "9131" + "0000" + "MA1F" + "L1234X"
    synth_api_key = "-".join(["sk", "proj", "a" * 24])
    near_ulid_bad_first = "ev_8A" + "138" + "0013" + "8000" + "A" * 13  # len 29, first char '8'
    near_ulid_bad_char = "ev_0I" + "138" + "0013" + "8000" + "A" * 13  # len 29, forbidden 'I'
    valid_ulid_with_digits = "ev_01A" + "138" + "0013" + "8000" + "A" * 12  # len 29, valid Crockford ULID

    assert len(near_ulid_bad_first) == 29
    assert len(near_ulid_bad_char) == 29
    assert len(valid_ulid_with_digits) == 29

    unsafe_ids = [
        "legacy/illegal?key=opaque",
        "event:second",
        "user" + "@" + "example.invalid",
        "has space inside",
        "line1\nline2",
        "中文/记录#1",
        "-looks-like-option",
        "-",
        "a" * 129,
        "opaque.abc",
        "opaque." + "0" * 64,
        synth_mobile,
        synth_uscc,
        near_ulid_bad_first,
        near_ulid_bad_char,
    ]
    safe_ids = [
        new_ulid("ev_"),
        valid_ulid_with_digits,
        "ev_plain_safe_123",
    ]

    for idx, rid in enumerate([*safe_ids, *unsafe_ids]):
        hub.ingest_event(_make_event(rid, ts + idx, f"body-{idx}"))

    # Legacy empty and key-shaped IDs must remain addressable only by an
    # opaque handle. Current ingestion normalizes sensitive inbound identities.
    with hub._tx(True) as wconn:
        wconn.executemany(
            """INSERT INTO raw_events (
                id, source, connector, source_id, kind, t_start, t_end, t_observed,
                privacy_tier, title, body_text, created_at, updated_at
            ) VALUES (?, 'notes', 'test', ?, 'note', ?, ?, ?, 'shareable', '', '', ?, ?)""",
            [(rid, f"legacy-{i}", ts, ts, ts, ts, ts) for i, rid in enumerate(("", synth_api_key))],
        )
    unsafe_ids.extend(("", synth_api_key))

    with hub.read_snapshot() as conn:
        for rid in safe_ids:
            pub = public_id(rid)
            assert pub == rid
            assert internal_id(conn, pub) == rid

        for rid in unsafe_ids:
            pub = public_id(rid)
            assert pub.startswith("opaque."), f"Expected opaque handle for {rid!r}, got {pub!r}"
            assert internal_id(conn, pub) == rid

        # A literal raw_id shaped like `opaque.<64-hex>` hashes again; raw string itself must not match.
        with pytest.raises(HubStoreError) as exc:
            internal_id(conn, "opaque." + "0" * 64)
        assert exc.value.status == 409

    hub.close()


def test_forged_and_malformed_handles_reject_fast_without_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Malformed handles never touch SQLite; warm forged handles never rescan."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    for i in range(40):
        hub.ingest_event(_make_event(new_ulid("ev_"), ts + i))

    full_scans = 0
    inc_scans = 0
    orig_full = context_stream._scan_non_ulid_ids
    orig_inc = context_stream._scan_non_ulid_ids_range

    def spy_full(conn: sqlite3.Connection) -> list[str]:
        nonlocal full_scans
        full_scans += 1
        return orig_full(conn)

    def spy_inc(conn: sqlite3.Connection, after_rid: int, through_rid: int) -> list[str]:
        nonlocal inc_scans
        inc_scans += 1
        return orig_inc(conn, after_rid, through_rid)

    monkeypatch.setattr(context_stream, "_scan_non_ulid_ids", spy_full)
    monkeypatch.setattr(context_stream, "_scan_non_ulid_ids_range", spy_inc)

    # 1. Malformed opaque handles reject in O(1) without touching SQLite at all.
    class _NeverTouchConn:
        def execute(self, *_args, **_kwargs):  # pragma: no cover - must never run
            raise AssertionError("Malformed opaque handle must not touch SQLite")

    malformed = [
        "opaque.",
        "opaque.xyz",
        "opaque." + "A" * 64,
        "opaque." + "0" * 63,
        "opaque." + "0" * 65,
        "opaque." + "0" * 64 + "\n",
        "opaque." + "0" * 100_000,
    ]
    for bad in malformed:
        with pytest.raises(HubStoreError) as exc:
            internal_id(_NeverTouchConn(), bad)  # type: ignore[arg-type]
        assert exc.value.status == 409
    assert full_scans == 0 and inc_scans == 0

    # 2. First forged valid-hex handle warms cache with 1 covering-index scan.
    with hub.read_snapshot() as conn:
        with pytest.raises(HubStoreError) as exc:
            internal_id(conn, "opaque." + "f" * 64)
        assert exc.value.status == 409
    assert full_scans == 1 and inc_scans == 0

    # 3. 100 distinct forged handles across fresh read_snapshot() calls trigger ZERO rescans.
    for i in range(100):
        forged = f"opaque.{i:064x}"
        with hub.read_snapshot() as conn:
            with pytest.raises(HubStoreError) as exc:
                internal_id(conn, forged)
            assert exc.value.status == 409
    assert full_scans == 1 and inc_scans == 0

    # Forged handles must never bloat the cached opaque_ids set.
    with context_stream._OPAQUE_CACHE_LOCK:
        for entry in context_stream._OPAQUE_DB_CACHES.values():
            assert len(entry.opaque_ids) == 0
            assert len(entry.ref_to_id) == 0

    hub.close()


def test_incremental_resolution_in_process_and_cross_process_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New opaque IDs inserted in-process OR from another WAL process resolve incrementally."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    for i in range(10):
        hub.ingest_event(_make_event(new_ulid("ev_"), ts + i))

    full_scans = 0
    inc_scans = 0
    orig_full = context_stream._scan_non_ulid_ids
    orig_inc = context_stream._scan_non_ulid_ids_range

    def spy_full(conn: sqlite3.Connection) -> list[str]:
        nonlocal full_scans
        full_scans += 1
        return orig_full(conn)

    def spy_inc(conn: sqlite3.Connection, after_rid: int, through_rid: int) -> list[str]:
        nonlocal inc_scans
        inc_scans += 1
        return orig_inc(conn, after_rid, through_rid)

    monkeypatch.setattr(context_stream, "_scan_non_ulid_ids", spy_full)
    monkeypatch.setattr(context_stream, "_scan_non_ulid_ids_range", spy_inc)

    # Warm the cache (1 cold full scan).
    with hub.read_snapshot() as conn, pytest.raises(HubStoreError):
        internal_id(conn, "opaque." + "a" * 64)
    assert full_scans == 1 and inc_scans == 0

    # In-process insert of a new opaque ID -> MUST advance incrementally without full rescan.
    in_proc_id = "inproc/opaque?k=1"
    hub.ingest_event(_make_event(in_proc_id, ts + 100))
    with hub.read_snapshot() as conn:
        assert internal_id(conn, public_id(in_proc_id)) == in_proc_id
    assert full_scans == 1 and inc_scans == 1

    # Cross-process WAL insert from a separate Python subprocess!
    cross_proc_id = "crossproc/wal/opaque#2"
    writer_code = (
        "import sqlite3, sys; "
        "db, rid, ts = sys.argv[1], sys.argv[2], int(sys.argv[3]); "
        "c = sqlite3.connect(db, timeout=15, isolation_level=None); "
        "c.execute('PRAGMA journal_mode=WAL'); "
        "c.execute("
        "'INSERT INTO raw_events(id, source, connector, source_id, kind, t_start, t_end, "
        "t_observed, privacy_tier, title, body_text, created_at, updated_at) "
        "VALUES (?, \"ai_chat\", \"wal-proc\", ?, \"chat_turn\", ?, ?, ?, \"shareable\", \"t\", \"b\", ?, ?)', "
        "(rid, 'src:' + rid, ts, ts, ts, ts, ts)); "
        "c.close()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", writer_code, str(hub.db_path), cross_proc_id, str(ts + 200)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0

    with hub.read_snapshot() as conn:
        assert internal_id(conn, public_id(cross_proc_id)) == cross_proc_id
        # Previously cached opaque ID still resolves too.
        assert internal_id(conn, public_id(in_proc_id)) == in_proc_id
    assert full_scans == 1 and inc_scans == 2

    hub.close()


def test_post_delete_eviction_tail_reuse_and_reinsert(tmp_path: Path) -> None:
    """Hard-deleted IDs never falsely resolve, evict cleanly, and tail rowid reuse rebuilds."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    head_id = new_ulid("ev_")
    mid_opaque = "mid/opaque/delete-me"
    pad_id = new_ulid("ev_")
    tail_id = new_ulid("ev_")
    hub.ingest_event(_make_event(head_id, ts))
    hub.ingest_event(_make_event(mid_opaque, ts + 1))
    hub.ingest_event(_make_event(pad_id, ts + 2))
    hub.ingest_event(_make_event(tail_id, ts + 3))

    mid_handle = public_id(mid_opaque)
    with hub.read_snapshot() as conn:
        assert internal_id(conn, mid_handle) == mid_opaque

    # 1. Middle hard delete -> PK verification rejects & evicts from cache.
    with hub._tx(True) as wconn:
        wconn.execute("DELETE FROM raw_events WHERE id = ?", (mid_opaque,))
    with hub.read_snapshot() as conn:
        with pytest.raises(HubStoreError) as exc:
            internal_id(conn, mid_handle)
        assert exc.value.status == 409

    # Confirm evicted from cached ref_to_id & opaque_ids.
    with context_stream._OPAQUE_CACHE_LOCK:
        for entry in context_stream._OPAQUE_DB_CACHES.values():
            assert mid_opaque not in entry.opaque_ids
            assert mid_handle[7:] not in entry.ref_to_id

    # 2. Tail hard delete + insert reusing the EXACT same `high_water_rowid`!
    reused_tail_opaque = "reused/tail/rowid-opaque"
    with hub._tx(True) as wconn:
        old_max = wconn.execute("SELECT MAX(rowid) FROM raw_events").fetchone()[0]
        wconn.execute("DELETE FROM raw_events WHERE id = ?", (tail_id,))
        wconn.execute(
            """INSERT INTO raw_events(
                id, source, connector, source_id, kind, t_start, t_end, t_observed,
                privacy_tier, title, body_text, created_at, updated_at
            ) VALUES (?, 'ai_chat', 'test', 'src-reuse', 'chat_turn', ?, ?, ?, 'shareable', 't', 'b', ?, ?)""",
            (reused_tail_opaque, ts + 4, ts + 4, ts + 4, ts + 4, ts + 4),
        )
        new_max = wconn.execute("SELECT MAX(rowid) FROM raw_events").fetchone()[0]
        assert new_max == old_max  # SQLite reused the exact high_water_rowid!

    with hub.read_snapshot() as conn:
        assert internal_id(conn, public_id(reused_tail_opaque)) == reused_tail_opaque

    # 2b. Tail hard delete + insert reusing `high_water_rowid` + another append (`max_rowid > hw`)!
    reused_then_append_opaque = "reused/tail/then-append-opaque"
    after_append_safe = new_ulid("ev_")
    with hub._tx(True) as wconn:
        old_max2 = wconn.execute("SELECT MAX(rowid) FROM raw_events").fetchone()[0]
        wconn.execute("DELETE FROM raw_events WHERE id = ?", (reused_tail_opaque,))
        wconn.execute(
            """INSERT INTO raw_events(
                id, source, connector, source_id, kind, t_start, t_end, t_observed,
                privacy_tier, title, body_text, created_at, updated_at
            ) VALUES (?, 'ai_chat', 'test', 'src-reuse2', 'chat_turn', ?, ?, ?, 'shareable', 't', 'b', ?, ?)""",
            (reused_then_append_opaque, ts + 5, ts + 5, ts + 5, ts + 5, ts + 5),
        )
        reused_rid = wconn.execute(
            "SELECT rowid FROM raw_events WHERE id = ?", (reused_then_append_opaque,)
        ).fetchone()[0]
        assert reused_rid == old_max2
    hub.ingest_event(_make_event(after_append_safe, ts + 6))

    with hub.read_snapshot() as conn:
        assert internal_id(conn, public_id(reused_then_append_opaque)) == reused_then_append_opaque
        with pytest.raises(HubStoreError):
            internal_id(conn, public_id(reused_tail_opaque))

    # 3. Re-inserting previously evicted `mid_opaque` makes it resolvable again.
    hub.ingest_event(_make_event(mid_opaque, ts + 10))
    with hub.read_snapshot() as conn:
        assert internal_id(conn, mid_handle) == mid_opaque

    hub.close()


def test_db_truncation_vacuum_and_file_replacement(tmp_path: Path) -> None:
    """Truncation, VACUUM, atomic `os.replace`, and in-place `shutil.copyfile` invalidate cleanly."""
    context_stream._clear_opaque_handle_cache()

    # A. HubStore truncation + VACUUM + os.replace
    dir_a = tmp_path / "hub_a"
    hub_a = HubStore(dir_a)
    ts = now_ms() - 5_000
    old_opaque = "trunc/old/opaque"
    keep_opaque = "trunc/keep/opaque"
    hub_a.ingest_event(_make_event(new_ulid("ev_"), ts))
    hub_a.ingest_event(_make_event(old_opaque, ts + 1))
    hub_a.ingest_event(_make_event(keep_opaque, ts + 2))

    with hub_a.read_snapshot() as conn:
        assert internal_id(conn, public_id(old_opaque)) == old_opaque
        assert internal_id(conn, public_id(keep_opaque)) == keep_opaque

    # Delete + VACUUM renumbers rowids cleanly.
    with hub_a._tx(True) as wconn:
        wconn.execute("DELETE FROM raw_events WHERE id = ?", (old_opaque,))
    vconn = sqlite3.connect(str(hub_a.db_path), isolation_level=None)
    vconn.execute("VACUUM")
    vconn.close()

    with hub_a.read_snapshot() as conn:
        with pytest.raises(HubStoreError):
            internal_id(conn, public_id(old_opaque))
        assert internal_id(conn, public_id(keep_opaque)) == keep_opaque

    # Full truncation -> empty table -> fresh insert at rowid 1.
    with hub_a._tx(True) as wconn:
        wconn.execute("DELETE FROM raw_events")
    with hub_a.read_snapshot() as conn, pytest.raises(HubStoreError):
        internal_id(conn, public_id(keep_opaque))

    fresh_opaque = "trunc/fresh/after-empty"
    hub_a.ingest_event(_make_event(fresh_opaque, ts + 5))
    with hub_a.read_snapshot() as conn:
        assert internal_id(conn, public_id(fresh_opaque)) == fresh_opaque
    hub_a.close()

    # Replace hub_a's sqlite file with hub_b via os.replace (different inode & cursor_key).
    dir_b = tmp_path / "hub_b"
    hub_b = HubStore(dir_b)
    replaced_opaque = "replaced/hub-b/opaque"
    hub_b.ingest_event(_make_event(replaced_opaque, ts + 20))
    hub_b.close()

    for suffix in ("-wal", "-shm"):
        p = Path(str(hub_a.db_path) + suffix)
        if p.exists():
            p.unlink()
    os.replace(hub_b.db_path, hub_a.db_path)

    hub_a2 = HubStore(dir_a)
    with hub_a2.read_snapshot() as conn:
        with pytest.raises(HubStoreError):
            internal_id(conn, public_id(fresh_opaque))
        assert internal_id(conn, public_id(replaced_opaque)) == replaced_opaque
    hub_a2.close()

    # B. Bare SQLite DB (no `context_cursor_key`) overwritten IN PLACE via `shutil.copyfile`
    # keeping the SAME inode, SAME row count, and SAME first/last IDs while swapping middle row!
    bare_target = tmp_path / "bare.sqlite3"
    bare_src = tmp_path / "bare_replacement.sqlite3"
    first_id = new_ulid("ev_")
    last_id = new_ulid("ev_")
    mid_v1 = "bare/mid/v1"
    mid_v2 = "bare/mid/v2-longer-content"
    _create_bare_db(bare_target, [first_id, mid_v1, last_id])
    _create_bare_db(bare_src, [first_id, mid_v2, last_id])

    c1 = sqlite3.connect(str(bare_target), isolation_level=None)
    assert internal_id(c1, public_id(mid_v1)) == mid_v1
    c1.close()

    ino_before = os.stat(bare_target).st_ino
    time.sleep(0.01)
    shutil.copyfile(bare_src, bare_target)
    assert os.stat(bare_target).st_ino == ino_before  # Same inode!

    c2 = sqlite3.connect(str(bare_target), isolation_level=None)
    with pytest.raises(HubStoreError):
        internal_id(c2, public_id(mid_v1))
    assert internal_id(c2, public_id(mid_v2)) == mid_v2
    c2.close()


def test_uncommitted_write_tx_and_rollback_isolation(tmp_path: Path) -> None:
    """Uncommitted opaque rows resolve inside the writer tx, never leak, and rollback cleanly."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    hub.ingest_event(_make_event(new_ulid("ev_"), ts))

    # Warm shared cache.
    with hub.read_snapshot() as rconn, pytest.raises(HubStoreError):
        internal_id(rconn, "opaque." + "1" * 64)

    uncommitted_id = "tx/uncommitted/opaque"
    committed_after_rb = "tx/committed/after-rollback"

    wconn = sqlite3.connect(str(hub.db_path), timeout=15, isolation_level=None)
    try:
        wconn.execute("BEGIN IMMEDIATE")
        wconn.execute(
            """INSERT INTO raw_events(
                id, source, connector, source_id, kind, t_start, t_end, t_observed,
                privacy_tier, title, body_text, created_at, updated_at
            ) VALUES (?, 'ai_chat', 'tx-test', 'src-uncommitted', 'chat_turn', ?, ?, ?, 'shareable', 't', 'b', ?, ?)""",
            (uncommitted_id, ts + 1, ts + 1, ts + 1, ts + 1, ts + 1),
        )
        # Writer sees its own uncommitted row.
        assert internal_id(wconn, public_id(uncommitted_id)) == uncommitted_id

        # Independent reader MUST NOT see uncommitted row.
        with hub.read_snapshot() as rconn, pytest.raises(HubStoreError):
            internal_id(rconn, public_id(uncommitted_id))

        # Roll back the write transaction!
        wconn.execute("ROLLBACK")
    finally:
        wconn.close()

    # Commit a different opaque ID (which gets the same rowid the rolled-back row used).
    hub.ingest_event(_make_event(committed_after_rb, ts + 2))
    with hub.read_snapshot() as rconn:
        with pytest.raises(HubStoreError):
            internal_id(rconn, public_id(uncommitted_id))
        assert internal_id(rconn, public_id(committed_after_rb)) == committed_after_rb

    hub.close()


def test_older_concurrent_read_snapshot_preserves_isolation_and_cache(tmp_path: Path) -> None:
    """An older WAL read_snapshot must not see newer rows or evict them from the shared cache."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    before_id = "snap/before/opaque"
    after_id = "snap/after/opaque"
    hub.ingest_event(_make_event(before_id, ts))

    # Pin an older read snapshot before `after_id` is committed.
    older = sqlite3.connect(f"{hub.db_path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None)
    older.execute("PRAGMA query_only=ON")
    older.execute("BEGIN")
    older.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
    try:
        # Commit `after_id` and let a fresh reader advance the shared cache.
        hub.ingest_event(_make_event(after_id, ts + 1))
        with hub.read_snapshot() as fresh1:
            assert internal_id(fresh1, public_id(after_id)) == after_id

        # Older snapshot must NOT see `after_id` (409), yet MUST still resolve `before_id`.
        with pytest.raises(HubStoreError):
            internal_id(older, public_id(after_id))
        assert internal_id(older, public_id(before_id)) == before_id

        # Fresh reader MUST still see `after_id` (proving `older` did not evict it).
        with hub.read_snapshot() as fresh2:
            assert internal_id(fresh2, public_id(after_id)) == after_id
    finally:
        older.rollback()
        older.close()

    hub.close()


def test_in_memory_db_isolation_and_zero_shared_cache_pollution() -> None:
    """Separate `:memory:` DBs stay strictly isolated and never enter the shared file cache."""
    context_stream._clear_opaque_handle_cache()

    def _make_mem(ids: list[str]) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.execute("CREATE TABLE raw_events (id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO raw_events(id) VALUES (?)", [(rid,) for rid in ids])
        return conn

    mem1 = _make_mem([new_ulid("ev_"), "mem/db1/opaque"])
    mem2 = _make_mem([new_ulid("ev_"), "mem/db2/opaque"])
    try:
        assert internal_id(mem1, public_id("mem/db1/opaque")) == "mem/db1/opaque"
        assert internal_id(mem2, public_id("mem/db2/opaque")) == "mem/db2/opaque"
        with pytest.raises(HubStoreError):
            internal_id(mem1, public_id("mem/db2/opaque"))
        with pytest.raises(HubStoreError):
            internal_id(mem2, public_id("mem/db1/opaque"))
    finally:
        mem1.close()
        mem2.close()

    del mem1, mem2
    gc.collect()

    mem3 = _make_mem([new_ulid("ev_"), "mem/db3/opaque"])
    try:
        assert internal_id(mem3, public_id("mem/db3/opaque")) == "mem/db3/opaque"
        with pytest.raises(HubStoreError):
            internal_id(mem3, public_id("mem/db1/opaque"))
    finally:
        mem3.close()

    with context_stream._OPAQUE_CACHE_LOCK:
        assert len(context_stream._OPAQUE_DB_CACHES) == 0


def test_bounded_cache_lru_and_per_db_overflow_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB LRU cap and per-DB entry cap bound memory while preserving 100% lookup accuracy."""
    context_stream._clear_opaque_handle_cache()
    monkeypatch.setattr(context_stream, "_OPAQUE_CACHE_MAX_DBS", 3)
    monkeypatch.setattr(context_stream, "_OPAQUE_CACHE_MAX_ENTRIES_PER_DB", 2)

    # 1. Verify LRU cap across 5 distinct DBs.
    db_paths: list[tuple[Path, str]] = []
    for i in range(5):
        p = tmp_path / f"lru_{i}.sqlite3"
        rid = f"lru/db{i}/opaque"
        _create_bare_db(p, [new_ulid("ev_"), rid])
        db_paths.append((p, rid))
        conn = sqlite3.connect(str(p), isolation_level=None)
        try:
            assert internal_id(conn, public_id(rid)) == rid
        finally:
            conn.close()

    with context_stream._OPAQUE_CACHE_LOCK:
        assert len(context_stream._OPAQUE_DB_CACHES) <= 3

    # Evicted DBs still resolve transparently on re-access.
    conn0 = sqlite3.connect(str(db_paths[0][0]), isolation_level=None)
    try:
        assert internal_id(conn0, public_id(db_paths[0][1])) == db_paths[0][1]
    finally:
        conn0.close()

    # 2. Verify per-DB overflow fallback when opaque count exceeds `_OPAQUE_CACHE_MAX_ENTRIES_PER_DB`.
    overflow_db = tmp_path / "overflow.sqlite3"
    overflow_ids = [f"overflow/opaque/{i}" for i in range(5)]
    _create_bare_db(overflow_db, [new_ulid("ev_"), *overflow_ids])
    oconn = sqlite3.connect(str(overflow_db), isolation_level=None)
    try:
        for rid in overflow_ids:
            assert internal_id(oconn, public_id(rid)) == rid
        with pytest.raises(HubStoreError):
            internal_id(oconn, "opaque." + "e" * 64)
    finally:
        oconn.close()

    with context_stream._OPAQUE_CACHE_LOCK:
        entries = [e for (f, *_), e in context_stream._OPAQUE_DB_CACHES.items() if f == str(overflow_db.resolve())]
        assert len(entries) == 1
        assert entries[0].overflowed is True
        assert len(entries[0].opaque_ids) == 2


def test_monkeypatched_event_ref_cache_coherence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing `context_stream.event_ref` after warmup keeps cached opaque handles coherent."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    rid = "patch/opaque:item"
    hub.ingest_event(_make_event(rid, ts))

    real_handle = public_id(rid)
    with hub.read_snapshot() as conn:
        assert internal_id(conn, real_handle) == rid

    custom_hex = "c" * 64
    orig_ref = context_stream.event_ref
    with monkeypatch.context() as mp:
        mp.setattr(
            context_stream,
            "event_ref",
            lambda key: custom_hex if key == rid else orig_ref(key),
        )
        with hub.read_snapshot() as conn:
            assert internal_id(conn, "opaque." + custom_hex) == rid
            with pytest.raises(HubStoreError):
                internal_id(conn, real_handle)

    # After monkeypatch unwinds, real handle resolves again.
    with hub.read_snapshot() as conn:
        assert internal_id(conn, real_handle) == rid
        with pytest.raises(HubStoreError):
            internal_id(conn, "opaque." + custom_hex)

    hub.close()


def test_multithreaded_concurrent_reads_and_wal_writes(tmp_path: Path) -> None:
    """Concurrent forged/valid lookups and WAL inserts must be thread-safe and deadlock-free."""
    context_stream._clear_opaque_handle_cache()
    hub = HubStore(tmp_path)
    ts = now_ms() - 5_000
    seed_opaque = [f"mt/seed/{i}" for i in range(5)]
    for idx, rid in enumerate([*[new_ulid("ev_") for _ in range(25)], *seed_opaque]):
        hub.ingest_event(_make_event(rid, ts + idx))

    seed_handles = [(rid, public_id(rid)) for rid in seed_opaque]
    written_handles: list[tuple[str, str]] = []
    written_lock = threading.Lock()
    stop_writer = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            for j in range(15):
                rid = f"mt/live/{j}"
                hub.ingest_event(_make_event(rid, ts + 1000 + j))
                with written_lock:
                    written_handles.append((rid, public_id(rid)))
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            stop_writer.set()

    def reader(worker_idx: int) -> None:
        try:
            for step in range(40):
                with hub.read_snapshot() as conn:
                    # 1. Valid seed opaque handle
                    exp_rid, handle = seed_handles[(worker_idx + step) % len(seed_handles)]
                    assert internal_id(conn, handle) == exp_rid

                    # 2. Forged valid-hex handle
                    forged = f"opaque.{(worker_idx * 1000 + step):064x}"
                    with pytest.raises(HubStoreError) as exc:
                        internal_id(conn, forged)
                    assert exc.value.status == 409

                    # 3. Malformed opaque handle
                    with pytest.raises(HubStoreError) as exc:
                        internal_id(conn, f"opaque.bad-{worker_idx}-{step}")
                    assert exc.value.status == 409

                    # 4. Any newly committed live opaque handle
                    with written_lock:
                        live_snap = list(written_handles)
                    if live_snap:
                        live_rid, live_handle = live_snap[-1]
                        # Note: if `read_snapshot` started before commit, 409 is allowed;
                        # otherwise it MUST match `live_rid` exactly.
                        try:
                            assert internal_id(conn, live_handle) == live_rid
                        except HubStoreError as live_exc:
                            assert live_exc.status == 409
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    w_thread = threading.Thread(target=writer, daemon=True)
    w_thread.start()
    with ThreadPoolExecutor(max_workers=10) as pool:
        futs = [pool.submit(reader, idx) for idx in range(10)]
        for fut in futs:
            fut.result()
    w_thread.join(timeout=15)
    assert stop_writer.is_set()
    assert not errors

    # After writer finished, every written opaque handle resolves cleanly.
    with hub.read_snapshot() as conn:
        for rid, handle in written_handles:
            assert internal_id(conn, handle) == rid

    hub.close()


def test_http_api_forged_and_valid_opaque_handles_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hub HTTP `/api/v2/context/evidence|exchange|around/{raw_id}` handles opaque IDs without DoS rescans."""
    context_stream._clear_opaque_handle_cache()
    app = create_app(tmp_path)
    hub: HubStore = app.state.store
    ts = now_ms() - 5_000

    opaque_raw = "http/legacy?opaque=1"
    hub.ingest_event(_make_event(new_ulid("ev_"), ts))
    hub.ingest_event(_make_event(opaque_raw, ts + 10, "visible opaque text"))

    full_scans = 0
    orig_full = context_stream._scan_non_ulid_ids

    def spy_full(conn: sqlite3.Connection) -> list[str]:
        nonlocal full_scans
        full_scans += 1
        return orig_full(conn)

    monkeypatch.setattr(context_stream, "_scan_non_ulid_ids", spy_full)

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {app.state.agent_token}"}

    pub = public_id(opaque_raw)
    assert pub.startswith("opaque.")

    # Valid opaque handle succeeds (warms cache: 1 cold scan).
    resp_ok = client.get(f"/api/v2/context/evidence/{pub}", headers=headers)
    assert resp_ok.status_code == 200
    assert resp_ok.json()["id"] == pub
    assert resp_ok.json()["text"] == "visible opaque text"
    assert full_scans == 1

    # Repeated forged & malformed handles via HTTP API return 404 with ZERO additional scans.
    for i in range(15):
        forged = f"opaque.{i:064x}"
        assert client.get(f"/api/v2/context/evidence/{forged}", headers=headers).status_code == 404
        assert (
            client.get(
                f"/api/v2/context/around/{forged}",
                params={"stamp": "0" * 64},
                headers=headers,
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v2/context/exchange/{forged}",
                params={"stamp": "0" * 64},
                headers=headers,
            ).status_code
            == 404
        )
    assert client.get("/api/v2/context/evidence/opaque.not-hex", headers=headers).status_code == 404
    assert full_scans == 1

    # Also verify RawContext.expand() directly with stamp (Remote MCP path).
    stream = RawContext(hub)
    item = stream.expand(pub, stamp=resp_ok.json()["stamp"], shareable_only=True)
    assert item["id"] == pub
    with pytest.raises(HubStoreError) as exc:
        stream.expand("opaque." + "d" * 64, stamp="0" * 64, shareable_only=True)
    assert exc.value.status == 404
    assert full_scans == 1

    # Verify `event_ref` contract unchanged.
    assert pub == "opaque." + event_ref(opaque_raw)
    hub.close()
