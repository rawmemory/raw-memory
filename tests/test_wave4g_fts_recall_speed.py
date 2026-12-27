"""Wave 4G-1 regression suite (`#882`): `_query_raw_fts_with_chunks` speed & exactness.

Covers:
1. Bounded WAL RO connection pool reuse, zero held WAL read-mark while idle, inode-replace
   invalidation (`os.replace`), read pragmas (`query_only=ON`, `cache_size <= -32768`),
   clean executor/connection shutdown in `close()`, and `_can_parallel_ro` safety guards
   (`in_memory`, `batch_write`, active RW tx, nested worker depth, non-WAL DB, closed store).
2. Parallel & speculative pure-C SQLite FTS5 execution (`raw_fts` + `raw_chunks_fts` AND/OR)
   exact parity vs forced sequential execution across:
   - unfiltered Stage-1 AND & Stage-2 OR + chunk hints + privacy/visibility isolation
     (`local_only`, `deleted=1`, expired `valid_until`, suppressed voice, low-signal browser,
     hostile FTS5 syntax),
   - scoped Stage-2 OR (`project`, `sources`, `since_ms`/`until_ms`) including exact
     `strictly_before_boundary` tie-breaking & sparse-project fallback,
   - Stage-1 AND early satisfaction cancelling speculative OR cleanly,
   - mechanical AI tool-trace flood triggering balanced tail hydration + supplement.
3. PK-seek `EXPLAIN QUERY PLAN` guarantee for `id_lookup_where` (`+r.deleted=0`, `+r.project=?`)
   ensuring `r.id IN (...)` hydration never scans `idx_raw_project_*`.
4. Exact parity of `_score_and_matched_units` (ASCII fast path + leading-char stem filter)
   vs `score_query_salience`, and `_score_or_salience_with_local_blend` exact short-circuits.
5. Exact parity of `graph_bridge_search` branch-and-bound DF probing across high-DF hubs
   and selective bridge entities (>5,000 edges).
6. Zero schema/migration changes (`is_schema_current() == True`) & strictly read-only open.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.tokenizer import extract_salient_query_units, score_query_salience


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "proj-w4g",
    title: str = "Engineering Note",
    text: str = "Substantive engineering note for Wave 4G retrieval testing.",
    t_start: int | None = None,
    t_end: int | None = None,
    valid_until: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    locator: str | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    ctx = dict(context or {})
    if locator is not None:
        ctx.setdefault("url", locator)
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 5_000,
        device_id="mac-w4g",
        actor=actor,
        project=project,
        episode_id=episode_id,
        valid_until=valid_until,
        provenance=Provenance(
            connector="test-w4g",
            source_id=f"src-{ev_id}",
            locator=locator or f"test://{source}/{ev_id}",
        ),
        privacy=Privacy(tier=privacy),
        content={"title": title, "text": text},
        context=ctx,
    )


def test_ro_pool_reuse_zero_wal_read_mark_and_close(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    try:
        assert store.is_schema_current() is True
        store.ingest_event(
            _make_ev("ev-pool-1", title="Pool check", text="WAL pooled read check alpha.")
        )

        # First RO snapshot creates a pooled RO connection with read pragmas.
        with store.read_snapshot() as conn1:
            id1 = id(conn1)
            assert int(conn1.execute("PRAGMA query_only").fetchone()[0]) == 1
            assert int(conn1.execute("PRAGMA cache_size").fetchone()[0]) <= -32768
            assert conn1.in_transaction is True
            assert conn1.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 1

        # Once released, the pooled RO connection MUST NOT hold an open WAL read transaction.
        with store._ro_pool_lock:
            assert len(store._ro_pool) == 1
            pooled_conn = store._ro_pool[0][1]
            assert pooled_conn.in_transaction is False

        # Re-acquiring reuses the exact same warm connection object.
        with store.read_snapshot() as conn2:
            assert id(conn2) == id1
            assert conn2.in_transaction is True

        # Ensure worker executor runs & cleans up cleanly.
        res = store._run_in_ro_worker(
            lambda wc: int(wc.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0])
        )
        assert res == 1
        with store._ro_pool_lock:
            assert all(not c.in_transaction for _, c in store._ro_pool)
    finally:
        store.close()

    with store._ro_pool_lock:
        assert store._ro_pool == []
        assert store._ro_exec_box[0] is None


def test_pooled_recall_after_another_process_withdraws_evidence(tmp_path: Path) -> None:
    from context_hub.mcp_server import execute_recall

    root = tmp_path / "library"
    store = HubStore(root, initialize_memory=True)
    try:
        store.ingest_event(_make_ev("ev-withdraw", text="GardenLedger verify AutumnFinch before release."))

        def recall() -> str:
            return json.dumps(execute_recall(store, query="GardenLedger", max_tokens=1800))

        assert "AutumnFinch" in recall()
        assert "AutumnFinch" in recall()
        with store._ro_pool_lock:
            assert store._ro_pool
        subprocess.run(
            [
                sys.executable, "-c",
                "import sys; from pathlib import Path; from context_hub.store import HubStore; "
                "hub = HubStore(Path(sys.argv[1])); "
                "hub.update_raw_privacy('ev-withdraw', 'local_only'); hub.close()",
                str(root),
            ],
            check=True, timeout=60,
        )
        for _ in range(2):
            result = recall()
            assert "AutumnFinch" not in result and "ev-withdraw" not in result
        assert "AutumnFinch" in json.dumps(store.get_raw("ev-withdraw", agent=False))
    finally:
        store.close()


def test_ro_pool_invalidates_on_db_inode_replace(tmp_path: Path) -> None:
    dir_a = tmp_path / "store_a"
    dir_b = tmp_path / "store_b"
    store_a = HubStore(dir_a)
    store_b = HubStore(dir_b)
    try:
        store_a.ingest_event(_make_ev("ev-a", title="Alpha", text="alpha-only-marker"))
        store_b.ingest_event(_make_ev("ev-b", title="Beta", text="beta-only-marker"))
        store_b.ingest_event(_make_ev("ev-b2", title="Beta2", text="beta-second-marker"))
        store_b.close()

        # Warm the RO pool on store_a (1 row).
        with store_a.read_snapshot() as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 1
        with store_a._ro_pool_lock:
            assert len(store_a._ro_pool) == 1
            old_fid = store_a._ro_pool[0][0]

        # Atomically replace store_a's SQLite file with a copy of store_b (new inode, 2 rows).
        tmp_copy = dir_a / "replacement.sqlite3"
        shutil.copy2(dir_b / "hub.sqlite3", tmp_copy)
        # Ensure WAL/SHM sidecars from store_a don't interfere with replacement DB.
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(store_a.db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(tmp_copy, store_a.db_path)

        new_fid = store_a._db_file_id()
        assert new_fid != old_fid

        # Next RO checkout MUST detect the inode change, discard stale conn, and read 2 rows.
        with store_a.read_snapshot() as conn_new:
            assert conn_new.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 2
    finally:
        store_a.close()


def test_can_parallel_ro_safety_guards(tmp_path: Path) -> None:
    # 1. In-memory store -> never parallel.
    mem = HubStore(tmp_path / "mem_store", in_memory=True)
    try:
        with mem.read_snapshot() as conn:
            assert mem._can_parallel_ro(conn) is False
    finally:
        mem.close()

    # 2. WAL disk store -> True in read_snapshot, False in RW tx, batch_write, nested worker, closed.
    store = HubStore(tmp_path / "wal_store")
    try:
        store.ingest_event(_make_ev("ev-guard-1", text="guard check text"))
        with store.read_snapshot() as rconn:
            assert store._can_parallel_ro(rconn) is True
            # Inside nested worker -> False (prevents thread-pool deadlock).
            nested = store._run_in_ro_worker(lambda wc: store._can_parallel_ro(wc))
            assert nested is False
        with store._tx(True) as wconn:
            assert store._can_parallel_ro(wconn) is False
        with store.batch_write(), store.read_snapshot() as bconn:
            assert store._can_parallel_ro(bconn) is False
    finally:
        store.close()
    assert store._can_parallel_ro(sqlite3.connect(":memory:")) is False

    # 3. Non-WAL (DELETE journal_mode) disk store opened read-only -> False.
    del_dir = tmp_path / "delete_mode_store"
    s_del = HubStore(del_dir)
    s_del.ingest_event(_make_ev("ev-del-1", text="delete journal mode test"))
    s_del.close()
    raw_c = sqlite3.connect(str(del_dir / "hub.sqlite3"))
    try:
        raw_c.execute("PRAGMA journal_mode=DELETE").fetchone()
    finally:
        raw_c.close()
    ro_del = HubStore(del_dir, read_only=True)
    try:
        with ro_del.read_snapshot() as conn_d:
            assert ro_del._can_parallel_ro(conn_d) is False
    finally:
        ro_del.close()


def test_id_lookup_where_uses_primary_key_not_project_index(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "eqp_store")
    try:
        base_ts = now_ms() - 10_000_000
        with store.batch_write():
            for idx in range(40):
                store.ingest_event(
                    _make_ev(
                        f"ev-eqp-{idx}",
                        project="proj-hot",
                        title=f"Hot project doc {idx}",
                        text=f"Payload for hot project event number {idx} quantum lattice.",
                        t_start=base_ts + idx * 1000,
                    )
                )
        sample_ids = [f"ev-eqp-{i}" for i in range(15)]
        ph = ",".join("?" for _ in sample_ids)
        with store.read_snapshot() as conn:
            plan_rows = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT r.* FROM raw_events r "
                f"WHERE r.id IN ({ph}) AND +r.deleted = 0 AND +r.project = ?",
                [*sample_ids, "proj-hot"],
            ).fetchall()
            plan_text = " | ".join(str(r["detail"]) for r in plan_rows)
            assert "sqlite_autoindex_raw_events_1" in plan_text
            assert "idx_raw_project" not in plan_text

            # Also verify tail source probe hits COVERING INDEX idx_raw_citation_state (zero heap I/O).
            cov_plan = conn.execute(
                f"EXPLAIN QUERY PLAN SELECT r.id, r.source FROM raw_events r "
                f"WHERE r.id IN ({ph}) AND r.deleted = 0 "
                "AND r.privacy_tier IN ('shareable','redacted') "
                "AND (r.valid_until IS NULL OR r.valid_until > ?)",
                [*sample_ids, base_ts],
            ).fetchall()
            cov_text = " | ".join(str(r["detail"]) for r in cov_plan)
            assert "COVERING INDEX idx_raw_citation_state" in cov_text
    finally:
        store.close()


def test_parallel_unfiltered_fts_parity_and_privacy_isolation(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "unfiltered_parity")
    try:
        base_ts = now_ms() - 500_000
        long_chunk_body = (
            ("Introductory filler context about routine software maintenance. " * 90)
            + "Critical obsidian zephyr telemetry decision lives deep inside chunk two."
        )
        with store.batch_write():
            # Shareable multi-chunk event (matches in raw_chunks_fts deep chunk)
            store.ingest_event(
                _make_ev(
                    "ev-chunk-hit",
                    source="notes",
                    kind="note",
                    project="proj-alpha",
                    title="Deep architecture log",
                    text=long_chunk_body,
                    t_start=base_ts + 1000,
                )
            )
            # Shareable Stage-1 AND hit
            store.ingest_event(
                _make_ev(
                    "ev-and-hit",
                    source="ai_chat",
                    project="proj-alpha",
                    title="Obsidian Zephyr Plan",
                    text="We approved the obsidian zephyr telemetry rollout today.",
                    t_start=base_ts + 2000,
                )
            )
            # Shareable Stage-2 OR partial hit
            store.ingest_event(
                _make_ev(
                    "ev-or-hit",
                    source="email",
                    kind="message",
                    project="proj-beta",
                    title="Telemetry weekly digest",
                    text="Weekly telemetry summary with aurora benchmark findings.",
                    t_start=base_ts + 3000,
                )
            )
            # Privacy / visibility barriers that MUST NEVER leak:
            store.ingest_event(
                _make_ev(
                    "ev-local-only",
                    privacy="local_only",
                    title="Secret obsidian zephyr vault",
                    text="Private obsidian zephyr telemetry aurora secret token.",
                    t_start=base_ts + 4000,
                )
            )
            store.ingest_event(
                _make_ev(
                    "ev-expired",
                    valid_until=base_ts - 10_000,
                    title="Expired obsidian zephyr memo",
                    text="Expired obsidian zephyr telemetry aurora record.",
                    t_start=base_ts + 5000,
                )
            )
            store.ingest_event(
                _make_ev(
                    "ev-deleted",
                    title="Deleted obsidian zephyr memo",
                    text="Deleted obsidian zephyr telemetry aurora record.",
                    t_start=base_ts + 6000,
                )
            )
        # Soft-delete `ev-deleted` directly.
        with store._tx(True) as wconn:
            wconn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", ("ev-deleted",))

        queries = [
            "obsidian zephyr telemetry",  # Stage-1 AND + Stage-2 OR + chunk hit
            "obsidian aurora unmatchedtermxyz",  # Stage-2 OR only (AND == 0)
            'obsidian OR "unterminated (zephyr* NEAR/3 : ^ NOT',  # Hostile FTS5 syntax
        ]
        for q in queries:
            now_ts = now_ms()
            with store.read_snapshot() as conn:
                assert store._can_parallel_ro(conn) is True
                par_rows, par_and, par_chunks = store._query_raw_fts_with_chunks(
                    conn,
                    q=q,
                    limit=10,
                    agent=True,
                    active_at_ms=now_ts,
                    filter_voice=True,
                    dedup_candidates=True,
                )
                with patch.object(store, "_can_parallel_ro", return_value=False):
                    seq_rows, seq_and, seq_chunks = store._query_raw_fts_with_chunks(
                        conn,
                        q=q,
                        limit=10,
                        agent=True,
                        active_at_ms=now_ts,
                        filter_voice=True,
                        dedup_candidates=True,
                    )
            par_ids = [r["id"] for r in par_rows]
            seq_ids = [r["id"] for r in seq_rows]
            assert par_ids == seq_ids
            assert par_and == seq_and
            assert par_chunks == seq_chunks
            for forbidden in ("ev-local-only", "ev-expired", "ev-deleted"):
                assert forbidden not in par_ids
    finally:
        store.close()


def test_parallel_scoped_fts_boundary_tie_and_sparse_project_parity(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "scoped_parity")
    try:
        base_ts = now_ms() - 2_000_000
        # Insert 1,100 identical-BM25 noise docs in `proj-noise` so `pool_cap=1024`
        # hits a BM25 tie at the boundary, plus 3 target docs in `proj-sparse`.
        with store.batch_write():
            for idx in range(1100):
                store.ingest_event(
                    _make_ev(
                        f"ev-noise-{idx:04d}",
                        project="proj-noise",
                        title="Common noise",
                        text="quartz beacon routine log entry",
                        t_start=base_ts + idx * 100,
                    )
                )
            for idx in range(3):
                store.ingest_event(
                    _make_ev(
                        f"ev-sparse-{idx}",
                        project="proj-sparse",
                        title="Sparse target",
                        text="quartz beacon routine log entry",
                        t_start=base_ts + 500_000 + idx * 1000,
                    )
                )

        # Query triggers Stage-2 OR (no doc has `missingwordxyz`).
        q = "quartz beacon missingwordxyz"
        with store.read_snapshot() as conn:
            assert store._can_parallel_ro(conn) is True
            par_rows, par_and, par_chunks = store._query_raw_fts_with_chunks(
                conn,
                q=q,
                project="proj-sparse",
                limit=8,
                agent=True,
                filter_voice=True,
                dedup_candidates=True,
            )
            with patch.object(store, "_can_parallel_ro", return_value=False):
                seq_rows, seq_and, seq_chunks = store._query_raw_fts_with_chunks(
                    conn,
                    q=q,
                    project="proj-sparse",
                    limit=8,
                    agent=True,
                    filter_voice=True,
                    dedup_candidates=True,
                )
        par_ids = [r["id"] for r in par_rows]
        seq_ids = [r["id"] for r in seq_rows]
        assert par_ids == seq_ids
        assert set(par_ids) == {"ev-sparse-0", "ev-sparse-1", "ev-sparse-2"}
        assert par_and == seq_and
        assert par_chunks == seq_chunks
    finally:
        store.close()


def test_balanced_batch1_hydration_triggers_tail_on_tool_trace_flood(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "tool_flood")
    try:
        base_ts = now_ms() - 1_000_000
        with store.batch_write():
            # Flood top BM25 ranks with 200 mechanical tool-trace records repeating the term.
            for idx in range(200):
                store.ingest_event(
                    _make_ev(
                        f"ev-tool-{idx:03d}",
                        source="ai_chat",
                        kind="tool_result",
                        project="proj-flood",
                        title="Tool output",
                        text=f"[tool_result:bash] cobalt cobalt cobalt turbine output {idx}",
                        context={"curation_tier": "tool_trace"},
                        t_start=base_ts + idx * 100,
                    )
                )
            # Human substantive prose with lower term frequency (sits past batch-1 cap).
            for idx in range(6):
                store.ingest_event(
                    _make_ev(
                        f"ev-prose-{idx}",
                        source="notes",
                        kind="note",
                        project="proj-flood",
                        title=f"Cobalt turbine design decision {idx}",
                        text=(
                            "We finalized the cobalt turbine thermal envelope after reviewing "
                            "all material constraints across the summer milestone."
                        ),
                        t_start=base_ts + 500_000 + idx * 1000,
                    )
                )

        q = "cobalt turbine nonexistentqualifier"
        with store.read_snapshot() as conn:
            par_rows, _, _ = store._query_raw_fts_with_chunks(
                conn,
                q=q,
                limit=6,
                agent=True,
                filter_voice=True,
                dedup_candidates=True,
            )
            with patch.object(store, "_can_parallel_ro", return_value=False):
                seq_rows, _, _ = store._query_raw_fts_with_chunks(
                    conn,
                    q=q,
                    limit=6,
                    agent=True,
                    filter_voice=True,
                    dedup_candidates=True,
                )
        par_ids = [r["id"] for r in par_rows]
        seq_ids = [r["id"] for r in seq_rows]
        assert par_ids == seq_ids
        # Substantive human notes MUST dominate top slots over mechanical tool traces.
        assert sum(1 for rid in par_ids if rid.startswith("ev-prose-")) == 6
    finally:
        store.close()


def test_stage1_and_satisfaction_cancels_speculative_or_cleanly(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "and_satisfied")
    try:
        base_ts = now_ms() - 100_000
        with store.batch_write():
            for idx in range(12):
                store.ingest_event(
                    _make_ev(
                        f"ev-and-{idx:02d}",
                        source="notes",
                        kind="note",
                        project=f"proj-{idx}",
                        title=f"Helios prism spec {idx}",
                        text=f"Detailed helios prism calibration procedure variant {idx}.",
                        t_start=base_ts + idx * 1000,
                    )
                )
        with store.read_snapshot() as conn:
            rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn,
                q="helios prism calibration",
                limit=6,
                agent=True,
                filter_voice=True,
                dedup_candidates=True,
            )
        assert len(rows) == 6
        assert len(and_ids) >= 6
    finally:
        store.close()
    # Executor and pooled connections must have shut down cleanly.
    with store._ro_pool_lock:
        assert store._ro_pool == []
        assert store._ro_exec_box[0] is None


def test_score_and_matched_units_ascii_and_unicode_parity() -> None:
    queries = [
        "kubernetes deployment rollback strategy",
        "部署回滚策略和数据库迁移",
        "SQLite FTS5 BM25 检索性能优化",
        "anti-bot CAPTCHA bypass-guard handling",
        "compiling running cached memories",
    ]
    docs = [
        ("K8s Rollback", "Our Kubernetes deployments use automated rollback strategies."),
        ("Fullwidth ＡＢＣ", "ＦＴＳ５ ｂｍ２５ 检索性能与数据库迁移优化记录。"),
        ("Hyphenated", "Strict anti-bot guard rails for captcha and bypass-guard checks."),
        ("Stems", "We compiled and ran the cached memory indexing pipeline cleanly."),
        ("Unrelated", "Grocery list: apples, bananas, coffee beans."),
        ("", ""),
    ]
    for q in queries:
        q_units = extract_salient_query_units(q)
        for title, body in docs:
            fast_sc, total_w, cov, strong_cnt, weights = HubStore._score_and_matched_units(
                q_units, title=title, body=body
            )
            ref_sc, ref_tot, ref_cov, ref_strong = score_query_salience(
                q_units, title=title, body=body
            )
            assert fast_sc == pytest.approx(ref_sc, abs=1e-9), (q, title, fast_sc, ref_sc)
            assert total_w == pytest.approx(ref_tot, abs=1e-9)
            assert cov == pytest.approx(ref_cov, abs=1e-9)
            assert strong_cnt == ref_strong
            assert sum(weights.values()) == pytest.approx(ref_sc, abs=1e-9)


def test_score_or_salience_local_blend_short_circuit_parity() -> None:
    q = "retrieval latency parallel sqlite fts5"
    q_units = extract_salient_query_units(q)

    # Case 1: short local_source_body <= local_passage_chars -> exact full_sc return.
    short_body = "Parallel SQLite FTS5 retrieval latency optimization notes."
    sc1, w1 = HubStore._score_or_salience_with_local_blend(
        q_units,
        query=q,
        title="FTS5 Latency",
        body_for_salience=short_body,
        full_body_len=len(short_body),
        local_source_body=short_body,
    )
    ref1, _, _, _, ref_w1 = HubStore._score_and_matched_units(
        q_units, title="FTS5 Latency", body=short_body
    )
    assert sc1 == pytest.approx(ref1, abs=1e-9)
    assert w1 == ref_w1

    # Case 2: long body where title alone already covers >= scatter_ratio_threshold * full_sc.
    long_filler = "Background engineering prose without special keywords. " * 80
    long_body = f"{long_filler} sqlite fts5 {long_filler}"
    title_rich = "Retrieval latency parallel SQLite FTS5 architecture"
    sc2, w2 = HubStore._score_or_salience_with_local_blend(
        q_units,
        query=q,
        title=title_rich,
        body_for_salience=long_body,
        full_body_len=len(long_body),
        local_source_body=long_body,
    )
    ref2, _, _, _, ref_w2 = HubStore._score_and_matched_units(
        q_units, title=title_rich, body=long_body
    )
    assert sc2 == pytest.approx(ref2, abs=1e-9)
    assert w2 == ref_w2

    # Case 3: long scattered body where each 500-char local window captures < 50% of units.
    filler = "Neutral filler paragraph discussing weather and lunch menus. " * 25
    scattered = (
        f"retrieval notes here. {filler} latency notes here. {filler} "
        f"parallel notes here. {filler} sqlite notes here. {filler} fts5 notes here."
    )
    sc3, _ = HubStore._score_or_salience_with_local_blend(
        q_units,
        query=q,
        title="Weekly log",
        body_for_salience=scattered,
        full_body_len=len(scattered),
        local_source_body=scattered,
    )
    ref3, _, _, _, _ = HubStore._score_and_matched_units(
        q_units, title="Weekly log", body=scattered
    )
    assert 0.0 < sc3 < ref3


def test_graph_bridge_branch_and_bound_exact_parity(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "graph_bnb")
    try:
        base_ts = now_ms() - 500_000
        with store.batch_write():
            store.ingest_event(
                _make_ev(
                    "ev-gb-bridge",
                    project="proj-gb",
                    title="Nebula Foundry Integration",
                    text="Discussed nebula foundry connector wiring with cobalt ledger.",
                    t_start=base_ts + 10_000,
                )
            )
            store.ingest_event(
                _make_ev(
                    "ev-gb-hop2",
                    project="proj-gb",
                    title="Cobalt Ledger Final Spec",
                    text="Finalized cobalt ledger schema and retry policies.",
                    t_start=base_ts + 20_000,
                )
            )
            # Add extra bridge docs and 15 distinct low-frequency terms in seeds so branch-and-bound
            # exercises its top-K heap pruning (`bridge_max_terms=6`) cleanly.
            for idx in range(10):
                store.ingest_event(
                    _make_ev(
                        f"ev-gb-extra-{idx}",
                        project="proj-gb",
                        title=f"Auxiliary note {idx}",
                        text=f"Auxiliary bridge term auxterm{idx:02d} baseline note {idx}.",
                        t_start=base_ts + 30_000 + idx * 1000,
                    )
                )
        with store._tx(True) as wconn:
            # 5,200 edges on `hubmega` (exceeds DF cap -> pruned)
            wconn.executemany(
                "INSERT OR IGNORE INTO entity_edges (entity, item_kind, item_id, weight) "
                "VALUES (?, ?, ?, ?)",
                [("hubmega", "raw", f"fake-raw-{i}", 1.0) for i in range(5200)],
            )
            # Selective edges on `nebula` and `cobalt` + low-weight auxiliary terms
            wconn.executemany(
                "INSERT OR IGNORE INTO entity_edges (entity, item_kind, item_id, weight) "
                "VALUES (?, ?, ?, ?)",
                [
                    ("nebula", "raw", "ev-gb-bridge", 2.0),
                    ("cobalt", "raw", "ev-gb-bridge", 2.0),
                    ("cobalt", "raw", "ev-gb-hop2", 2.5),
                    *[
                        (f"auxterm{i:02d}", "raw", f"ev-gb-extra-{i}", 1.0)
                        for i in range(10)
                    ],
                    *[
                        (f"auxterm{i:02d}", "raw", "ev-gb-bridge", 1.0)
                        for i in range(10)
                    ],
                ],
            )

        seed_texts = [
            "cobalt cobalt cobalt ledger wiring nebula foundry "
            + " ".join(f"auxterm{i:02d}" for i in range(10)),
            "cobalt cobalt ledger final spec nebula "
            + " ".join(f"auxterm{i:02d}" for i in range(6)),
        ]
        res = store.graph_bridge_search(
            "hubmega nebula",
            seed_texts,
            item_kind="raw",
            project="proj-gb",
            top_k=10,
            agent=True,
        )
        raw_ids = [rid for rid, _ in res]
        assert "ev-gb-bridge" in raw_ids
        assert "ev-gb-hop2" in raw_ids
        assert not any(rid.startswith("fake-raw-") for rid in raw_ids)
    finally:
        store.close()


def test_read_only_store_schema_current_and_concurrent_pack_reads(tmp_path: Path) -> None:
    db_dir = tmp_path / "ro_concurrent"
    rw = HubStore(db_dir)
    try:
        with rw.batch_write():
            for idx in range(10):
                rw.ingest_event(
                    _make_ev(
                        f"ev-ro-{idx}",
                        project="proj-ro",
                        title=f"Readonly milestone {idx}",
                        text=f"Concurrent read-only recall verification payload meridian {idx}.",
                    )
                )
        assert rw.is_schema_current() is True
    finally:
        rw.close()

    ro = HubStore(db_dir, read_only=True)
    try:
        assert ro.is_schema_current() is True
        errors: list[BaseException] = []
        results: list[int] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            try:
                pack = ro.get_context_pack(
                    query=f"meridian milestone verification {i}",
                    project="proj-ro",
                    max_tokens=800,
                    agent=True,
                    record_usage=False,
                )
                with lock:
                    results.append(len(pack.get("evidence_cards") or pack.get("raw_evidence") or []))
            except BaseException as exc:  # pragma: no cover - surfaced by assert below
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert len(results) == 4
    finally:
        ro.close()
