"""Wave 4C-1 regression suite (`#797` P0-1a/1b/1c + P1-3a):
1. P0-1a: `_semantic_kind_coverage` TTL/version cache + covering-index eligible raw count
   (non-`ai_chat` short-circuit, exact small `ai_chat` count, stratified large `ai_chat` sample,
   exact `valid_until`/`expires_at` invalidation, raw-SQL & external-connection invalidation)
   and `_load_semantic_matrix` `_db_change_token` fast path.
2. P0-1b: `_query_raw_fts_with_chunks` `rowid`-first FTS prefix, chunk deduplication before
   `raw_events` heap fetch, tiered slim `scoped_or_rows` with sparse-project fallback parity,
   bounded `_supplement_non_tool_rows`, and CJK/deduped `_score_and_matched_units` parity.
3. P0-1c: `graph_bridge_search` bounded covering-index DF pre-check (`idx_entity_edges_kind_entity`),
   2-phase covering-index walk + exact matched-pair weight hydration, pre-visibility filtering,
   and `local_only`/`deleted`/project isolation.
4. P1-3a: `_episode_dict` `include_event_ids` / `event_ids_limit` fast path (covering
   `episode_events` count + bounded `idx_raw_episode_time` scan, zero temp B-tree) across
   `what_was_i_doing`, `get_context_pack`, `search_context`, and `get_project_state`, while
   preserving full `event_ids` in `get_episode` and zero voice/browser leak on large episodes.
5. Zero startup migration lock (`is_schema_current() == True`) & `read_snapshot` + `record_usage`
   compatibility on both disk and in-memory stores.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.tokenizer import extract_salient_query_units


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "proj-w4c",
    title: str = "Note",
    text: str = "Substantive engineering note for retrieval testing.",
    t_start: int | None = None,
    t_end: int | None = None,
    valid_until: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    locator: str | None = None,
    spans: list[dict[str, Any]] | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    content: dict[str, Any] = {"title": title, "text": text}
    if spans is not None:
        content["spans"] = spans
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 1000,
        valid_until=valid_until,
        device_id="mac-w4c",
        actor=actor,
        project=project,
        episode_id=episode_id,
        content=content,
        context=dict(context or {}),
        provenance=Provenance(
            connector=f"test-{source}",
            source_id=f"src-{ev_id}",
            locator=locator or f"test://{source}/{ev_id}",
        ),
        privacy=Privacy(tier=privacy),
    )


def _bulk_insert_raw_rows(
    conn: sqlite3.Connection,
    rows: list[tuple[Any, ...]],
) -> None:
    conn.executemany(
        """INSERT INTO raw_events
           (id, source, connector, source_id, kind, t_start, t_end, t_observed,
            device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
            title, body_text, body_blob_sha256, body_char_len, locator, event_json,
            content_hash, valid_until, deleted, revision, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )


def _raw_tuple(
    ev_id: str,
    *,
    source: str,
    kind: str,
    ts: int,
    title: str,
    body: str,
    actor: str = "self",
    project: str | None = "proj-w4c",
    episode_id: str | None = None,
    privacy_tier: str = "shareable",
    curation_tier: str | None = None,
    valid_until: int | None = None,
    deleted: int = 0,
    event_json: str | None = None,
) -> tuple[Any, ...]:
    ej = event_json or json.dumps(
        {"kind": kind, "context": {}, "content": {"title": title, "text": body}},
        ensure_ascii=False,
    )
    return (
        ev_id,
        source,
        f"test-{source}",
        f"src-{ev_id}",
        kind,
        ts,
        ts + 1000,
        ts,
        "mac-w4c",
        actor,
        project,
        episode_id,
        privacy_tier,
        None,
        curation_tier,
        title,
        body,
        None,
        len(body),
        f"test://{source}/{ev_id}",
        ej,
        f"h-{ev_id}",
        valid_until,
        deleted,
        1,
        ts,
        ts,
    )


def _insert_sem_vec(
    conn: sqlite3.Connection,
    *,
    item_kind: str,
    item_id: str,
    model: str,
    ts: int,
    vec: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0),
) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO semantic_vectors
           (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
           VALUES (?, ?, ?, 4, ?, ?, ?)""",
        (item_kind, item_id, model, f"th-{item_id}", struct.pack("<4f", *vec), ts),
    )


def _eqp_lines(conn: sqlite3.Connection, sql: str, params: Any = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


# ===========================================================================
# 1. P0-1a: `_semantic_kind_coverage` Caching, Invalidation & Covering SQL
# ===========================================================================


def test_p0_1a_semantic_coverage_covering_eqp_short_circuits_non_ai_chat(
    tmp_path: Path,
) -> None:
    """`_distinct_active_raw_sources` and `_bounded_eligible_raw_count` MUST use covering
    indexes and short-circuit on non-`ai_chat` rows without scanning mechanical `ai_chat` rows."""
    base = now_ms() - 500_000
    model = "test-embed-w4c"
    with closing(HubStore(tmp_path / "hub_cov_eqp")) as store:
        with store._tx(True) as conn:
            # 300 non-ai_chat shareable rows (> raw_cap=201 for indexed_raw=5) + 800 ai_chat tool rows
            rows = [
                _raw_tuple(
                    f"br_{i}",
                    source="browser",
                    kind="page_read",
                    ts=base + i * 100,
                    title=f"Doc {i}",
                    body=f"Substantive browser article {i} about retrieval indexing.",
                )
                for i in range(300)
            ] + [
                _raw_tuple(
                    f"tool_{i}",
                    source="ai_chat",
                    kind="tool_call",
                    ts=base + 100_000 + i * 100,
                    title="Tool",
                    body=f"[tool_call: exec] noisy mechanical trace {i}",
                    curation_tier="tool_trace",
                )
                for i in range(800)
            ]
            _bulk_insert_raw_rows(conn, rows)
            for i in range(5):
                _insert_sem_vec(conn, item_kind="raw", item_id=f"br_{i}", model=model, ts=base)

        with store._tx(False) as conn:
            # Verify covering index plans for loose-index source scan and per-source count
            src_eqp = "\n".join(
                _eqp_lines(
                    conn,
                    """WITH RECURSIVE s(src) AS (
                           SELECT MIN(source) FROM raw_events WHERE deleted=0
                           UNION ALL
                           SELECT (SELECT MIN(source) FROM raw_events WHERE deleted=0 AND source > s.src)
                           FROM s WHERE s.src IS NOT NULL
                       )
                       SELECT src FROM s WHERE src IS NOT NULL""",
                )
            )
            assert "COVERING INDEX" in src_eqp, src_eqp

            per_src_eqp = "\n".join(
                _eqp_lines(
                    conn,
                    "SELECT COUNT(*) FROM (SELECT 1 FROM raw_events "
                    "WHERE deleted=0 AND source=? AND privacy_tier='shareable' "
                    "AND (valid_until IS NULL OR valid_until>?) LIMIT ?)",
                    ("browser", base + 999_999, 201),
                )
            )
            assert "COVERING INDEX idx_raw_warehouse_stats" in per_src_eqp, per_src_eqp

            # Trace executed SQL: mechanical_ai_tool_sql MUST NOT execute when non-ai_chat hits raw_cap
            executed: list[str] = []
            conn.set_trace_callback(executed.append)
            try:
                cov = store._semantic_kind_coverage(
                    conn, model=model, agent=True, at_ms=base + 999_999
                )
            finally:
                conn.set_trace_callback(None)
            assert cov["raw"][0] is False
            assert cov["raw"][2] == 0.0
            assert not any("tool_trace" in s for s in executed), (
                f"Should short-circuit on non-ai_chat without scanning mechanical ai_chat: {executed}"
            )


def test_p0_1a_semantic_coverage_cache_hit_and_all_invalidation_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify warm cache hits execute 0 coverage SQL queries AND every mutation path
    (local store write, raw `_tx(True)` SQL on disk & memory, external SQLite connection,
    exact `valid_until` crossing, and TTL expiry) invalidates immediately."""
    base = now_ms() - 200_000
    model = "test-embed-cache"

    for in_memory in (False, True):
        db_dir = tmp_path / f"hub_cov_cache_mem_{in_memory}"
        with closing(HubStore(db_dir, in_memory=in_memory)) as store:
            # Seed 10 eligible prose rows + 20 mechanical tool rows -> eligible total = 10
            for i in range(10):
                store.ingest_event(
                    _make_ev(
                        f"prose_{i}",
                        source="ai_chat",
                        kind="chat_turn",
                        title=f"Prose {i}",
                        text=f"Detailed design discussion number {i} on SQLite query planning.",
                        t_start=base + i * 1000,
                        valid_until=(base + 500_000) if i < 2 else None,
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            with store._tx(True) as conn:
                _bulk_insert_raw_rows(
                    conn,
                    [
                        _raw_tuple(
                            f"mech_{i}",
                            source="ai_chat",
                            kind="tool_call",
                            ts=base + 50_000 + i * 100,
                            title="Tool",
                            body=f"[tool_call: exec] mechanical output {i}",
                            curation_tier="tool_trace",
                        )
                        for i in range(20)
                    ],
                )
                # 4/10 = 40% (< 50% small corpus threshold -> disabled)
                for i in range(4):
                    _insert_sem_vec(conn, item_kind="raw", item_id=f"prose_{i}", model=model, ts=base)

            # 1. Cold call computes exact 4/10 (disabled); warm call hits cache with 0 semantic_vectors queries
            with store._tx(False) as conn:
                c1 = store._semantic_kind_coverage(conn, model=model, agent=True, at_ms=base + 100_000)
            assert c1["raw"][0] is False
            assert c1["raw"][1] == pytest.approx(0.4)

            with store._tx(False) as conn:
                traced: list[str] = []
                conn.set_trace_callback(traced.append)
                try:
                    c2 = store._semantic_kind_coverage(
                        conn, model=model, agent=True, at_ms=base + 100_500
                    )
                finally:
                    conn.set_trace_callback(None)
            assert c2 == c1
            assert not any("semantic_vectors" in s or "raw_events" in s for s in traced), traced

            # 2. Exact `valid_until` boundary crossing (`prose_0`, `prose_1` expire at base+500_000)
            #    drops eligible total 10 -> 8, lifting 4/8 = 50.0% -> enabled=True IMMEDIATELY!
            with store._tx(False) as conn:
                c_exp = store._semantic_kind_coverage(
                    conn, model=model, agent=True, at_ms=base + 500_000
                )
            assert c_exp["raw"][0] is True
            assert c_exp["raw"][1] == pytest.approx(0.5)

            # 3. Raw SQL write via `with store._tx(True)` (no explicit `_invalidate_semantic_cache`)
            #    MUST invalidate immediately via `_write_tx_gen` / `total_changes`.
            with store._tx(True) as conn:
                _insert_sem_vec(conn, item_kind="raw", item_id="prose_4", model=model, ts=base + 1000)
            with store._tx(False) as conn:
                c_raw_tx = store._semantic_kind_coverage(
                    conn, model=model, agent=True, at_ms=base + 100_000
                )
            assert c_raw_tx["raw"][0] is True
            assert c_raw_tx["raw"][1] == pytest.approx(0.5)

            # 4. External separate SQLite connection write (on-disk) MUST invalidate immediately!
            if not in_memory:
                ext = sqlite3.connect(str(store.db_path), isolation_level=None)
                try:
                    ext.execute("BEGIN IMMEDIATE")
                    _insert_sem_vec(ext, item_kind="raw", item_id="prose_5", model=model, ts=base + 2000)
                    ext.commit()
                finally:
                    ext.close()
                with store._tx(False) as conn:
                    c_ext = store._semantic_kind_coverage(
                        conn, model=model, agent=True, at_ms=base + 100_000
                    )
                assert c_ext["raw"][0] is True
                assert c_ext["raw"][1] == pytest.approx(0.6)

            # 5. TTL expiry triggers recompute even when DB is unchanged
            monkeypatch.setattr(store, "_SEMANTIC_COVERAGE_CACHE_TTL_S", 0.0)
            with store._tx(False) as conn:
                traced_ttl: list[str] = []
                conn.set_trace_callback(traced_ttl.append)
                try:
                    store._semantic_kind_coverage(conn, model=model, agent=True, at_ms=base + 100_000)
                finally:
                    conn.set_trace_callback(None)
            assert any("semantic_vectors" in s for s in traced_ttl)


def test_p0_1a_large_ai_chat_stratified_sampling_and_matrix_cache_invalidation(
    tmp_path: Path,
) -> None:
    """On large `ai_chat` corpora (`> 2,000` shareable rows), `_bounded_eligible_raw_count`
    samples via `idx_raw_source_time` cleanly without scanning all mechanical rows, and
    `_load_semantic_matrix` fast-paths warm hits while invalidating on external DB writes."""
    base = now_ms() - 5_000_000
    model = "test-embed-large"
    with closing(HubStore(tmp_path / "hub_large_ai")) as store:
        # 2,400 ai_chat rows: evenly interleaved 1 real prose per 5 mechanical tool rows (~400 prose, 2,000 tool)
        rows = []
        prose_ids = []
        for i in range(2400):
            is_prose = (i % 6) == 0
            ev_id = f"ai_{i:04d}"
            if is_prose:
                prose_ids.append(ev_id)
                rows.append(
                    _raw_tuple(
                        ev_id,
                        source="ai_chat",
                        kind="chat_turn",
                        ts=base + i * 1000,
                        title=f"Architecture decision {i}",
                        body=f"Substantive engineering prose turn {i} discussing indexing.",
                    )
                )
            else:
                rows.append(
                    _raw_tuple(
                        ev_id,
                        source="ai_chat",
                        kind="tool_call",
                        ts=base + i * 1000,
                        title="Tool",
                        body=f"[tool_call: shell] mechanical tool output {i}",
                        curation_tier="tool_trace",
                    )
                )
        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, rows)
            # Index 220 prose rows (~55% of ~400 eligible prose, > 200 min_abs and > 15%)
            for eid in prose_ids[:220]:
                _insert_sem_vec(conn, item_kind="raw", item_id=eid, model=model, ts=base)

        with store._tx(False) as conn:
            t0 = time.perf_counter()
            cov = store._semantic_kind_coverage(conn, model=model, agent=True, at_ms=base + 9_999_999)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert cov["raw"][0] is True, f"Expected enabled on 220/~400 eligible prose, got {cov['raw']}"
        assert 0.35 <= cov["raw"][1] <= 0.80, cov["raw"]
        assert elapsed_ms < 250.0, f"Large ai_chat coverage cold miss too slow: {elapsed_ms:.1f}ms"

        # Verify `_load_semantic_matrix` skips `MAX(updated_at)` on warm cache hit, then detects external write
        if importlib.util.find_spec("numpy") is None:
            return
        with store._tx(False) as conn:
            ids1, _ = store._load_semantic_matrix(conn, "raw", model)
        assert len(ids1) == 220

        with store._tx(False) as conn:
            traced: list[str] = []
            conn.set_trace_callback(traced.append)
            try:
                ids2, _ = store._load_semantic_matrix(conn, "raw", model)
            finally:
                conn.set_trace_callback(None)
        assert len(ids2) == 220
        assert not any("semantic_vectors" in s for s in traced), (
            f"Warm matrix cache hit should not scan semantic_vectors: {traced}"
        )

        ext = sqlite3.connect(str(store.db_path), isolation_level=None)
        try:
            ext.execute("BEGIN IMMEDIATE")
            _insert_sem_vec(ext, item_kind="raw", item_id=prose_ids[220], model=model, ts=base + 99_000)
            ext.commit()
        finally:
            ext.close()
        with store._tx(False) as conn:
            ids3, _ = store._load_semantic_matrix(conn, "raw", model)
        assert len(ids3) == 221


# ===========================================================================
# 2. P0-1b: `_query_raw_fts_with_chunks` Rowid-First, Tiered Scoped OR & Parity
# ===========================================================================


def test_p0_1b_fts_rowid_first_chunk_dedup_and_sparse_project_fallback_parity(
    tmp_path: Path,
) -> None:
    """Verify:
    - Unfiltered multi-chunk docs deduplicate by `raw_id` cleanly while keeping exact chunk offsets.
    - Scoped OR (`project=...`) accepts dense projects on Tier-1 without unbounded `direct_sql`.
    - Sparse tiny projects buried behind >1,100 other-project FTS matches still fall back and
      recover 100% of their matching rows!
    - Mechanical tool trace floods surface real prose hits without unbounded scans.
    """
    base = now_ms() - 2_000_000
    with closing(HubStore(tmp_path / "hub_fts_p01b")) as store:
        # 1. Long chunked doc with repeated target term across multiple chunks
        filler = "Background operational notes about routine builds and documentation hygiene.\n" * 20
        long_text = (
            filler * 4
            + "QuantumLedger checkpoint verification details appear in deep chunk one.\n"
            + filler * 4
            + "QuantumLedger checkpoint verification summary repeated in deep chunk two.\n"
        )
        assert len(long_text) > INLINE_BODY_LIMIT
        store.ingest_event(
            _make_ev(
                "ev_long_chunk",
                source="notes.obsidian",
                kind="note",
                project="proj-dense",
                title="Long Architecture Note",
                text=long_text,
                t_start=base + 1000,
                episode_id="ep_long",
            ),
            write_l0=False,
            sync_md=False,
        )

        # 2. Dense project (`proj-dense`: 36 matching rows -> hits Tier-1 early accept!)
        for i in range(36):
            store.ingest_event(
                _make_ev(
                    f"ev_dense_{i:02d}",
                    source="ai_chat",
                    kind="chat_turn",
                    project="proj-dense",
                    title=f"Dense QuantumLedger Note {i}",
                    text=f"QuantumLedger shard replication discussion item {i}.",
                    t_start=base + 10_000 + i * 500,
                    episode_id=f"ep_dense_{i // 3}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # 3. Sparse tiny project (`proj-sparse`: 2 matching rows) buried behind 1,100 higher-BM25 noise rows in `proj-other`
        for i in range(2):
            store.ingest_event(
                _make_ev(
                    f"ev_sparse_{i}",
                    source="notes.manual",
                    kind="note",
                    project="proj-sparse",
                    title=f"Sparse Target {i}",
                    text=f"Rare ObsidianRelay protocol note {i} with lengthy unrelated preamble "
                    + ("extra context words " * 25),
                    t_start=base + 50_000 + i * 1000,
                    episode_id=f"ep_sparse_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )
        # Bulk insert 1,100 short exact-keyword noise rows in `proj-other` (higher BM25 than `ev_sparse_*`)
        with store._tx(True) as conn:
            noise_raw = [
                _raw_tuple(
                    f"ev_noise_{i:04d}",
                    source="ai_chat",
                    kind="chat_turn",
                    ts=base + 100_000 + i * 10,
                    title="ObsidianRelay",
                    body="ObsidianRelay ObsidianRelay",
                    project="proj-other",
                )
                for i in range(1100)
            ]
            _bulk_insert_raw_rows(conn, noise_raw)
            conn.executemany(
                "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                [(f"ev_noise_{i:04d}", "obsidianrelay obsidianrelay") for i in range(1100)],
            )

        # 4. Mechanical tool trace flood alongside real prose hit
        for i in range(30):
            store.ingest_event(
                _make_ev(
                    f"ev_tool_flood_{i:02d}",
                    source="ai_chat",
                    kind="tool_call",
                    actor="assistant",
                    project="proj-tools",
                    title="Tool Call",
                    text=f"[tool_call: exec] NebulaTracer NebulaTracer trace output {i}",
                    t_start=base + 200_000 + i * 100,
                    episode_id="ep_tool_flood",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _make_ev(
                "ev_prose_winner",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                project="proj-tools",
                title="NebulaTracer Decision",
                text="We configured NebulaTracer to sample 5% of production spans.",
                t_start=base + 250_000,
                episode_id="ep_prose_winner",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Verify A: Unfiltered chunked hit returns unique raw_id with valid chunk offset
        with store._tx(False) as conn:
            rows_u, _, chunk_map = store._query_raw_fts_with_chunks(
                conn,
                q="QuantumLedger checkpoint verification nonexistent-and-term",
                limit=14,
                agent=True,
                filter_voice=True,
                dedup_candidates=True,
            )
        u_ids = [r["id"] for r in rows_u]
        assert "ev_long_chunk" in u_ids
        assert len(u_ids) == len(set(u_ids)), "Duplicate raw_ids must not appear"
        assert "ev_long_chunk" in chunk_map and chunk_map["ev_long_chunk"][0] > 0

        # Verify B: Dense project Tier-1 slim CTE avoids unbounded `direct_sql` fallback!
        with store._tx(False) as conn:
            sql_log: list[str] = []
            conn.set_trace_callback(sql_log.append)
            try:
                rows_dense, _, _ = store._query_raw_fts_with_chunks(
                    conn,
                    q="QuantumLedger shard replication nonexistent-and-term",
                    project="proj-dense",
                    limit=10,
                    agent=True,
                    filter_voice=True,
                    dedup_candidates=True,
                )
            finally:
                conn.set_trace_callback(None)
        assert len(rows_dense) == 10
        assert all(r["project"] == "proj-dense" for r in rows_dense)
        # In Stage-2 OR (`OR` inside MATCH literal), direct unbounded JOIN without CTE MUST NOT run
        direct_or_sqls = [
            s
            for s in sql_log
            if "FROM raw_fts f JOIN raw_events r" in s
            and "WITH ranked" not in s
            and (m := re.search(r"MATCH\s+'([^']*)'", s)) is not None
            and " OR " in m.group(1)
        ]
        assert not direct_or_sqls, f"Dense project should accept on Tier-1 CTE: {direct_or_sqls}"

        # Verify C: Sparse tiny project buried behind 1,100 noise rows STILL recovers both rows!
        with store._tx(False) as conn:
            rows_sparse, _, _ = store._query_raw_fts_with_chunks(
                conn,
                q="ObsidianRelay protocol nonexistent-and-term",
                project="proj-sparse",
                limit=10,
                agent=True,
                filter_voice=True,
                dedup_candidates=True,
            )
        sparse_ids = {r["id"] for r in rows_sparse}
        assert {"ev_sparse_0", "ev_sparse_1"}.issubset(sparse_ids), sparse_ids

        # Verify D: Mechanical tool flood demoted behind real prose winner
        with store._tx(False) as conn:
            rows_tool, _, _ = store._query_raw_fts_with_chunks(
                conn,
                q="NebulaTracer production spans",
                project="proj-tools",
                limit=10,
                agent=True,
                filter_voice=True,
                dedup_candidates=True,
            )
        assert rows_tool and rows_tool[0]["id"] == "ev_prose_winner"


def test_p0_1b_score_and_matched_units_cjk_and_repeated_en_parity() -> None:
    """Optimized `_score_and_matched_units` (skipping `_en_stem` on CJK-only queries and
    deduplicating repeated English tokens) preserves exact scores and unit weights."""
    # Pure CJK query (multiple distinct CJK units -> skips English stem loop entirely)
    zh_q = "录音 说话人识别 声纹特征 多因子 联合决策"
    zh_units = extract_salient_query_units(zh_q)
    assert len(zh_units) >= 4
    assert all(k != "en" for k, _, _ in zh_units)
    sc, total, cov, hits, uw = HubStore._score_and_matched_units(
        zh_units,
        title="说话人识别设计",
        body="录音说话人识别不能仅依赖声纹特征，必须引入多因子联合决策。",
    )
    assert sc > 0.0 and total > 0.0 and cov > 0.7 and hits >= 4 and sum(uw.values()) == pytest.approx(sc)

    # Bilingual query with hyphenated/underscored/repeated English tokens
    bi_q = "SQLite wal-checkpoint partial_index 检索延迟"
    bi_units = extract_salient_query_units(bi_q)
    sc2, _, _, hits2, uw2 = HubStore._score_and_matched_units(
        bi_units,
        title="SQLite SQLite wal-checkpoint",
        body=("sqlite sqlite partial_index checkpointing 检索延迟 " * 5),
    )
    assert hits2 >= 3 and sum(uw2.values()) == pytest.approx(sc2)


# ===========================================================================
# 3. P0-1c: `graph_bridge_search` Covering-Index DF Cap & 2-Phase Walk
# ===========================================================================


def test_p0_1c_graph_bridge_covering_eqp_bounded_hub_df_and_isolation(
    tmp_path: Path,
) -> None:
    """Verify:
    - Both DF pre-check and Phase-1 bipartite walk use `COVERING INDEX idx_entity_edges_kind_entity`.
    - On large corpora (`total_items > 5,000`), ultra-high-DF hub entities (`df = 2,500`) are
      capped at `max_q_df + 1 = 1501` without scanning all rows, and skipped BEFORE reading `weight`.
    - Project-scoped & privacy-gated visibility filters never leak `local_only` or `deleted` items.
    """
    base = now_ms() - 400_000
    with closing(HubStore(tmp_path / "hub_gb_p01c")) as store:
        for ev_id, proj, priv, text in [
            ("gb_seed", "proj-alpha", "shareable", "HeliosCore hubstormterm rarebridgekey kickoff"),
            ("gb_target_ok", "proj-alpha", "shareable", "HeliosCore rarebridgekey architecture proof"),
            ("gb_other_proj", "proj-beta", "shareable", "HeliosCore rarebridgekey other project"),
            ("gb_local_secret", "proj-alpha", "local_only", "HeliosCore rarebridgekey private secret"),
            ("gb_deleted", "proj-alpha", "shareable", "HeliosCore rarebridgekey deleted item"),
            ("gb_hub_noise", "proj-alpha", "shareable", "HeliosCore hubstormterm generic noise"),
        ]:
            store.ingest_event(
                _make_ev(
                    ev_id,
                    source="notes.obsidian",
                    kind="note",
                    project=proj,
                    privacy=priv,
                    title=ev_id,
                    text=text,
                    t_start=base,
                ),
                write_l0=False,
                sync_md=False,
            )

        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted=1 WHERE id='gb_deleted'")
            # Seed 2,500 edges on `hubstormterm` + 400 edges on a secondary term so `len(cov_rows) > 300`
            bulk_edges: list[tuple[str, str, str, str, float]] = [
                ("hubstormterm", "raw", f"bulk_hub_{i}", "", 1.0) for i in range(2500)
            ]
            bulk_edges.extend(
                [
                    ("helioscore", "raw", f"bulk_q_{i}", "", 1.0) for i in range(320)
                ]
            )
            bulk_edges.extend(
                [
                    ("helioscore", "raw", "gb_seed", "", 1.5),
                    ("hubstormterm", "raw", "gb_seed", "", 1.0),
                    ("rarebridgekey", "raw", "gb_seed", "", 1.4),
                    ("helioscore", "raw", "gb_target_ok", "", 1.5),
                    ("rarebridgekey", "raw", "gb_target_ok", "", 1.4),
                    ("helioscore", "raw", "gb_other_proj", "", 1.8),
                    ("rarebridgekey", "raw", "gb_other_proj", "", 1.8),
                    ("helioscore", "raw", "gb_local_secret", "", 1.8),
                    ("rarebridgekey", "raw", "gb_local_secret", "", 1.8),
                    ("helioscore", "raw", "gb_deleted", "", 1.8),
                    ("rarebridgekey", "raw", "gb_deleted", "", 1.8),
                    ("helioscore", "raw", "gb_hub_noise", "", 1.5),
                    ("hubstormterm", "raw", "gb_hub_noise", "", 1.5),
                ]
            )
            conn.executemany(
                "INSERT OR REPLACE INTO entity_edges(entity, item_kind, item_id, episode_id, weight) "
                "VALUES (?, ?, ?, ?, ?)",
                bulk_edges,
            )

        # Verify covering-index EQP for both DF pre-check and Phase-1 bipartite walk
        with store._tx(False) as conn:
            df_eqp = "\n".join(
                _eqp_lines(
                    conn,
                    "SELECT COUNT(*) FROM (SELECT 1 FROM entity_edges "
                    "WHERE item_kind=? AND entity=? LIMIT ?)",
                    ("raw", "hubstormterm", 1501),
                )
            )
            assert "COVERING INDEX idx_entity_edges_kind_entity" in df_eqp, df_eqp

            walk_eqp = "\n".join(
                _eqp_lines(
                    conn,
                    "SELECT entity, item_id FROM entity_edges WHERE item_kind=? AND entity IN (?, ?)",
                    ("raw", "helioscore", "rarebridgekey"),
                )
            )
            assert "COVERING INDEX idx_entity_edges_kind_entity" in walk_eqp, walk_eqp

        # Simulate large corpus (> 5,000 docs) so bounded DF pre-check (`LIMIT 1501`) activates!
        store._invalidate_entity_df_cache()
        store._entity_total_cache = {"raw": 20_000}

        hits = store.graph_bridge_search(
            "HeliosCore",
            seed_texts=["HeliosCore hubstormterm rarebridgekey kickoff architecture"],
            item_kind="raw",
            top_k=10,
            agent=True,
            project="proj-alpha",
        )
        hit_ids = [iid for iid, _ in hits]
        assert "gb_target_ok" in hit_ids
        assert "gb_hub_noise" not in hit_ids
        assert "gb_other_proj" not in hit_ids
        assert "gb_local_secret" not in hit_ids
        assert "gb_deleted" not in hit_ids
        # Bounded DF probe stopped at max_q_df + 1 = 1501 instead of counting all 2,502 hub rows!
        assert store._entity_df_cache[("raw", "hubstormterm")] == 1501
        assert store._entity_df_cache[("raw", "rarebridgekey")] == 5


# ===========================================================================
# 4. P1-3a: `_episode_dict` Fast Path, Parity, Latency & Voice/Browser Safety
# ===========================================================================


def test_p1_3a_episode_dict_fast_path_parity_and_zero_temp_btree(
    tmp_path: Path,
) -> None:
    """On large episodes (`> 64` members), `_episode_dict(include_event_ids=False)` and
    `_episode_dict(event_ids_limit=8)` avoid full member joins & temp B-trees while matching
    `get_episode()`'s earliest visible `event_ids[:8]` and `event_count`."""
    base = now_ms() - 600_000
    ep_id = "ep_large_w4c"
    with closing(HubStore(tmp_path / "hub_ep_fast")) as store:
        # Seed 180 events inside one episode, including equal-`t_start` ties on the first 4 events!
        store.ingest_event(
            _make_ev(
                "ev_ep_000_b",
                source="ai_chat",
                title="Big Episode Topic",
                text="First tie-break event B.",
                t_start=base,
                episode_id=ep_id,
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            extra_raw = [
                _raw_tuple(
                    "ev_ep_000_a",
                    source="ai_chat",
                    kind="chat_turn",
                    ts=base,  # same t_start as ev_ep_000_b -> 'a' MUST sort before 'b'!
                    title="Big Episode Topic",
                    body="First tie-break event A.",
                    episode_id=ep_id,
                )
            ] + [
                _raw_tuple(
                    f"ev_ep_{i:03d}",
                    source="ai_chat",
                    kind="chat_turn",
                    ts=base + i * 1000,
                    title="Big Episode Topic",
                    body=f"Episode turn {i} discussing latency optimization.",
                    episode_id=ep_id,
                )
                for i in range(1, 180)
            ]
            _bulk_insert_raw_rows(conn, extra_raw)
            conn.executemany(
                "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                [(ep_id, r[0]) for r in extra_raw],
            )
            conn.execute("UPDATE episodes SET t_end=? WHERE id=?", (base + 200_000, ep_id))

        # 1. `get_episode` still returns FULL 181 event_ids
        full_ep = store.get_episode(ep_id, agent=True, include_events=False, include_links=False)
        assert full_ep["event_count"] == 181
        assert len(full_ep["event_ids"]) == 181
        assert full_ep["event_ids"][0] == "ev_ep_000_a"
        assert full_ep["event_ids"][1] == "ev_ep_000_b"

        # 2. `_episode_dict(..., include_event_ids=False)` runs ONLY covering count (0 raw_events joins!)
        with store._tx(False) as conn:
            ep_row = conn.execute("SELECT * FROM episodes WHERE id=?", (ep_id,)).fetchone()
            sql_no_ids: list[str] = []
            conn.set_trace_callback(sql_no_ids.append)
            try:
                no_ids_ep = store._episode_dict(
                    conn, ep_row, agent=True, discover_titles=False, include_event_ids=False
                )
            finally:
                conn.set_trace_callback(None)
            assert no_ids_ep["event_ids"] == []
            assert no_ids_ep["event_count"] == 181
            assert not any("ORDER BY r.t_start" in s for s in sql_no_ids), sql_no_ids

            # 3. `_episode_dict(..., event_ids_limit=8)` matches exact earliest 8 with ZERO TEMP B-TREE!
            sql_lim8: list[str] = []
            conn.set_trace_callback(sql_lim8.append)
            try:
                lim8_ep = store._episode_dict(
                    conn, ep_row, agent=True, discover_titles=False, event_ids_limit=8
                )
            finally:
                conn.set_trace_callback(None)
            assert lim8_ep["event_count"] == 181
            assert lim8_ep["event_ids"] == full_ep["event_ids"][:8]
            fast_sqls = [s for s in sql_lim8 if "ORDER BY r.t_start ASC LIMIT" in s]
            assert fast_sqls, f"Expected bounded idx_raw_episode_time query, got: {sql_lim8}"
            plan = "\n".join(_eqp_lines(conn, fast_sqls[0]))
            assert "idx_raw_episode_time" in plan, plan
            assert "TEMP B-TREE" not in plan, plan

        # 4. Summary callers (`what_was_i_doing`, `get_context_pack(query="")`, `get_project_state`) work cleanly
        wwid = store.what_was_i_doing(minutes=60, at_ms=base + 210_000, agent=True)
        matched_ep = next(e for e in wwid["episodes"] if e["id"] == ep_id)
        assert matched_ep["event_count"] == 181
        assert matched_ep["event_ids"] == full_ep["event_ids"][:8]

        pack_empty = store.get_context_pack(query="", minutes=60, agent=True, record_usage=False)
        assert isinstance(pack_empty["episodes"], list)

        pstate = store.get_project_state("proj-w4c", agent=True)
        ps_ep = next(e for e in pstate["recent_episodes"] if e["id"] == ep_id)
        assert ps_ep["event_count"] == 181


def test_p1_3a_large_summary_free_voice_episode_never_leaks_suppressed_title(
    tmp_path: Path,
) -> None:
    """Even on a `> 64`-member summary-free voice episode, bounded `_episode_dict` MUST
    still detect suppressed siblings and derive the heading strictly from eligible clips."""
    base = now_ms() - 500_000
    ep_id = "ep_voice_large_safe"
    suppressed_canary = "SUPPRESSED_AMBIENT_TV_LEAK_W4C_CANARY"
    allowed_canary = "ALLOWED_VERIFIED_DIALOGUE_W4C_CANARY"
    with closing(HubStore(tmp_path / "hub_voice_large")) as store:
        # Ingest first clip (ambient_media, va=0) so episodes.title initially copies suppressed_canary
        store.ingest_event(
            _make_ev(
                "ev_vl_000",
                source="voice",
                kind="transcript_segment",
                actor="unknown",
                title=suppressed_canary,
                text=f"{suppressed_canary} tv weather broadcast.",
                t_start=base,
                t_end=base + 40_000,
                episode_id=ep_id,
                context={
                    "session_id": "sess-vl",
                    "capture_mode": "always_on",
                    "duration_seconds": 40.0,
                    "speech_ratio": 0.65,
                    "time_zone": "UTC",
                },
                spans=[{"text": suppressed_canary, "start": 1.0, "end": 8.0, "speaker_slot": 1}],
            ),
            write_l0=False,
            sync_md=False,
        )
        # Bulk add 70 verified dialogue clips (`va=1`) into the same episode (> 64 threshold)
        with store._tx(True) as conn:
            dlg_rows = []
            for i in range(1, 71):
                turn1 = f"{allowed_canary} 第{i}轮：我们今天必须把本地检索延迟压到两百毫秒以内，先确认索引方案。"
                turn2 = "没问题，我已经实测过覆盖索引和覆盖率缓存，今天下午就把验证结果发给你。"
                txt = f"{turn1} {turn2}"
                ej = json.dumps(
                    {
                        "kind": "transcript_segment",
                        "context": {
                            "session_id": "sess-vl",
                            "capture_mode": "always_on",
                            "source_device": "iphone",
                            "duration_seconds": 40.0,
                            "speech_ratio": 0.65,
                            "time_zone": "UTC",
                            "speaker_assessment": "dialogue",
                            "quote_turn": 1,
                            "reply_turn": 2,
                            "speaker_review_basis": "test",
                        },
                        "content": {
                            "title": f"{allowed_canary} #{i}",
                            "text": txt,
                            "spans": [
                                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
                            ],
                        },
                    },
                    ensure_ascii=False,
                )
                dlg_rows.append(
                    _raw_tuple(
                        f"ev_vl_{i:03d}",
                        source="voice",
                        kind="transcript_segment",
                        actor="unknown",
                        ts=base + i * 60_000,
                        title=f"{allowed_canary} #{i}",
                        body=txt,
                        episode_id=ep_id,
                        event_json=ej,
                    )
                )
            _bulk_insert_raw_rows(conn, dlg_rows)
            conn.executemany(
                "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                [(ep_id, r[0]) for r in dlg_rows],
            )
            conn.execute(
                "UPDATE episodes SET title=?, summary='', overview='' WHERE id=?",
                (suppressed_canary, ep_id),
            )
            va_check = conn.execute(
                "SELECT rm_voice_allowed(event_json, body_text, privacy_tier) FROM raw_events WHERE id='ev_vl_001'"
            ).fetchone()[0]
            assert int(va_check) >= 1, f"Verified dialogue fixture must pass rm_voice_allowed >= 1, got {va_check}"

        with store._tx(False) as conn:
            ep_row = conn.execute("SELECT * FROM episodes WHERE id=?", (ep_id,)).fetchone()
            ep_lim8 = store._episode_dict(conn, ep_row, agent=True, event_ids_limit=8)
            ep_none = store._episode_dict(conn, ep_row, agent=True, include_event_ids=False)

        for ep_out in (ep_lim8, ep_none):
            assert suppressed_canary not in ep_out["title"]
            assert allowed_canary in ep_out["title"]
            assert "ev_vl_000" not in ep_out["event_ids"]
        assert len(ep_lim8["event_ids"]) == 8
        assert ep_lim8["event_ids"][0] == "ev_vl_001"


# ===========================================================================
# 5. Zero Startup Migration Lock, Read-Only WAL Safety & `record_usage`
# ===========================================================================


@pytest.mark.parametrize("in_memory", [False, True])
def test_w4c_schema_current_read_snapshot_and_record_usage_no_409(
    tmp_path: Path,
    in_memory: bool,
) -> None:
    """Confirm:
    - `is_schema_current()` stays `True` (zero new migration indexes added in Wave 4C-1).
    - `get_context_pack(record_usage=True)` works cleanly on both disk & in-memory stores
      (exiting `read_snapshot()` BEFORE writing memory usage counts).
    - `read_only=True` `get_context_pack()` leaves DB & WAL files completely untouched.
    """
    hub_dir = tmp_path / f"hub_snap_mem_{in_memory}"
    with closing(HubStore(hub_dir, in_memory=in_memory)) as store:
        assert store.is_schema_current() is True
        ev = store.ingest_event(
            _make_ev(
                "ev_snap_1",
                source="ai_chat",
                title="Snapshot Preference",
                text="Always keep retrieval latency under 250ms on local SQLite.",
                project="proj-snap",
            ),
            write_l0=False,
            sync_md=False,
        )
        mem = store.save_manual_memory(
            MemoryCurationIn(
                title="Latency Budget Rule",
                body="Keep warm recall latency under 250ms without startup index locks.",
                kind="workflow",
                project="proj-snap",
                evidence_ids=[str(ev["event"]["id"])],
            ),
            sync_md=False,
        )
        pack = store.get_context_pack(
            query="latency budget 250ms",
            project="proj-snap",
            agent=True,
            record_usage=True,
        )
        assert any(m["id"] == mem["id"] for m in pack["memories"])
        with store._tx(False) as conn:
            uc = conn.execute("SELECT usage_count FROM memories WHERE id=?", (mem["id"],)).fetchone()[0]
        assert int(uc or 0) >= 1

    if not in_memory:
        db_path = hub_dir / "hub.sqlite3"
        wal_path = Path(f"{db_path}-wal")
        # Keep an observer connection open (mirroring live daemon WAL state) so SQLite does not
        # delete/recreate a 0-byte `-wal` purely from 0->1->0 connection count transitions.
        observer = sqlite3.connect(str(db_path), isolation_level=None)
        try:
            dv_before = observer.execute("PRAGMA data_version").fetchone()[0]
            before_db = (db_path.stat().st_size, db_path.stat().st_mtime_ns)
            before_wal = (wal_path.stat().st_size, wal_path.stat().st_mtime_ns) if wal_path.exists() else None

            with closing(HubStore(hub_dir, read_only=True)) as ro_store:
                assert ro_store.is_schema_current() is True
                ro_pack = ro_store.get_context_pack(
                    query="latency budget 250ms",
                    project="proj-snap",
                    agent=True,
                    record_usage=True,
                )
                assert any(m["id"] == mem["id"] for m in ro_pack["memories"])

            dv_after = observer.execute("PRAGMA data_version").fetchone()[0]
            after_db = (db_path.stat().st_size, db_path.stat().st_mtime_ns)
            after_wal = (wal_path.stat().st_size, wal_path.stat().st_mtime_ns) if wal_path.exists() else None
            assert dv_after == dv_before
            assert after_db == before_db
            assert after_wal == before_wal
        finally:
            observer.close()
