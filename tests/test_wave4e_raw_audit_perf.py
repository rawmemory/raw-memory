"""Wave 4E-2 regression suite: `raw_audit.py` SQL/FTS5 perf, zero full-corpus ID sets,
covering-index plans, small-DB fallbacks, and hardened `raw/*.jsonl` scanning.

Proves:
  1. Zero new schema/migration indexes (`HubStore.is_schema_current() == True`) and strict
     read-only DB access (`?mode=ro`, `PRAGMA query_only=ON`).
  2. `EXPLAIN QUERY PLAN` + live SQL tracing prove:
     - Covering `idx_raw_coverage` for `(source, connector, privacy_tier)` (no heap fetch).
     - Single-pass streaming `raw_fts_rowids` + covering `idx_raw_citation_state` (zero
       `raw_fts` / `raw_chunks_fts` virtual-table scans, zero `USE TEMP B-TREE`).
     - Partial covering `idx_raw_active_empty_content` for `empty_bodies`.
     - Split B-tree range searches on `idx_raw_active_time_source` for `bad_timestamps`.
     - Schema-proven `duplicate_source_keys == 0` when `UNIQUE(source, connector, source_id)`
       over `NOT NULL` columns is enforced (with exact SQL fallback otherwise).
     - Zero full-corpus `active_ids` / `indexed_ids` / `local_only_ids` Python sets.
  3. 100% parity against brute-force reference queries across mixed channels (`voice` +
     non-`voice` sharing connectors), blob-tiered chunks, unindexed rows, orphans, bad
     timestamps, empty content, and missing blobs — plus small-DB (`<= 2,000`) & unmigrated
     index fallbacks.
  4. Hardened `raw/*.jsonl` scanning rejects symlinked roots/dirs/files, never blocks on
     FIFOs (`O_NOFOLLOW | O_NONBLOCK` + `S_ISREG`), enforces bounded chunk/line limits, and
     counts lines identically across arbitrary chunk boundaries.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from context_eval import raw_audit as ra
from context_eval.raw_audit import audit_raw_data, render_raw_audit_markdown
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _mk_event(
    *,
    source: str,
    connector: str,
    source_id: str,
    text: str,
    title: str = "Audit Event",
    kind: str = "note",
    t_start: int | None = None,
    project: str | None = "wave4e-audit",
    privacy_tier: str = "shareable",
    context: dict[str, Any] | None = None,
) -> RawEventIn:
    ts = int(t_start if t_start is not None else now_ms() - 60_000)
    return RawEventIn(
        source=source,
        kind=kind,
        t_start=ts,
        t_end=ts + 1_000,
        actor="self",
        project=project,
        content={"title": title, "text": text},
        context=dict(context or {}),
        provenance=Provenance(
            connector=connector,
            source_id=source_id,
            locator=f"test://{source}/{source_id}",
        ),
        privacy=Privacy(tier=privacy_tier),
    )


def _normalize_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", str(sql or "")).strip().lower()


def _seed_multichannel_hub(hub_dir: Path, *, run_analyze: bool = True) -> dict[str, str]:
    """Seed an isolated multi-channel HubStore exercising every `raw_audit.py` code path."""
    store = HubStore(hub_dir)
    base_ts = now_ms() - 3_600_000
    ids: dict[str, str] = {}
    try:
        # 1. ai_chat shareable with context metadata
        ids["chat_1"] = store.ingest_event(
            _mk_event(
                source="ai_chat",
                connector="chat-history/codex",
                source_id="c1",
                title="Wave4E Perf Plan",
                text="Wave4EPerfToken covering index verification for raw_audit.",
                kind="chat_turn",
                t_start=base_ts,
                context={
                    "provider": "codex",
                    "session_id": "s-w4e",
                    "reflexive_filtered": True,
                    "is_subagent": True,
                    "signal_hints": ["decision", "architecture"],
                },
            )
        )["event"]["id"]

        # 2. voice row sharing connector name with another source? + distinct voice connector
        ids["voice_1"] = store.ingest_event(
            _mk_event(
                source="voice",
                connector="shared-connector",
                source_id="v1",
                title="Voice Memo",
                text="Voice transcript mentioning Wave4EPerfToken.",
                kind="transcript",
                t_start=base_ts + 10_000,
            )
        )["event"]["id"]

        # 3. browser row sharing `shared-connector` + blob-tiered long body (>4096 chars -> raw_chunks_fts)
        long_text = ("Wave4EPerfToken long blob payload for chunked FTS indexing. " * 100).strip()
        ids["browser_blob"] = store.ingest_event(
            _mk_event(
                source="browser",
                connector="shared-connector",
                source_id="b1",
                title="Long Architecture Article",
                text=long_text,
                kind="page_visit",
                t_start=base_ts + 20_000,
            )
        )["event"]["id"]

        # 4. local_only row (must never leak via agent=True paths)
        ids["local_only"] = store.ingest_event(
            _mk_event(
                source="clipboard",
                connector="clip-for-agent",
                source_id="lo1",
                title="Private Clipboard",
                text="LOCAL_ONLY_W4E_SECRET_SENTINEL Wave4EPerfToken",
                kind="text",
                t_start=base_ts + 30_000,
                privacy_tier="local_only",
            )
        )["event"]["id"]

        # 5. redacted vault receipt
        ids["vault_1"] = store.ingest_event(
            _mk_event(
                source="vault",
                connector="vault-for-agent",
                source_id="vault1",
                title="Vault Receipt",
                text="Encrypted receipt metadata only",
                kind="vault_receipt",
                t_start=base_ts + 40_000,
                privacy_tier="redacted",
            )
        )["event"]["id"]

        # 6. Cross-channel link + same-channel link + project anchor
        with store._tx(True) as conn:
            conn.execute(
                """INSERT OR IGNORE INTO links
                   (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
                   VALUES (?, ?, ?, 'related', 0.9, 'test', 'unit', ?)""",
                ("lnk_cross_1", ids["chat_1"], ids["browser_blob"], base_ts + 50_000),
            )
            conn.execute(
                "INSERT OR IGNORE INTO event_anchors (event_id, anchor) VALUES (?, ?)",
                (ids["chat_1"], "project:wave4e-audit"),
            )
            if run_analyze:
                conn.execute("ANALYZE")
    finally:
        store.close()
    return ids


# ---------------------------------------------------------------------------
# 1. Covering-Index Query Plans, Zero FTS5 Scans & Zero Full-Corpus ID Sets
# ---------------------------------------------------------------------------


def test_raw_audit_uses_covering_indexes_zero_fts5_scans_and_zero_corpus_sets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`audit_raw_data` uses covering indexes, `raw_fts_rowids`, and zero full-corpus ID sets."""
    hub_dir = tmp_path / "hub #1 with spaces"
    _seed_multichannel_hub(hub_dir, run_analyze=True)

    # Zero new schema/migration indexes: HubStore reports schema current immediately.
    ro_store = HubStore(hub_dir, read_only=True)
    try:
        assert ro_store.is_schema_current() is True
    finally:
        ro_store.close()

    # Verify EXPLAIN QUERY PLAN for every optimized Gate 1 query directly.
    db_path = hub_dir / "hub.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        plan_cov = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT source, connector, privacy_tier, COUNT(*) "
                "FROM raw_events INDEXED BY idx_raw_coverage "
                "WHERE deleted = 0 AND source != 'voice' "
                "GROUP BY source, connector, privacy_tier"
            ).fetchall()
        )
        assert "USING COVERING INDEX idx_raw_coverage" in plan_cov

        plan_fts = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT
                       COALESCE(SUM(CASE WHEN tbl = 'raw_fts' THEN cnt ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN tbl = 'raw_fts' AND is_active = 1 THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN tbl = 'raw_fts' AND is_active = 0 THEN cnt ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN tbl = 'raw_chunks_fts' THEN cnt ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN tbl = 'raw_chunks_fts' AND is_active = 0 THEN cnt ELSE 0 END), 0)
                   FROM (
                       SELECT m.raw_id, m.tbl, COUNT(*) AS cnt,
                              EXISTS(
                                  SELECT 1 FROM raw_events r INDEXED BY idx_raw_citation_state
                                  WHERE r.id = m.raw_id AND r.deleted = 0
                              ) AS is_active
                       FROM raw_fts_rowids m
                       GROUP BY m.raw_id, m.tbl
                   )"""
            ).fetchall()
        )
        assert "USING COVERING INDEX sqlite_autoindex_raw_fts_rowids_1" in plan_fts
        assert "USING COVERING INDEX idx_raw_citation_state" in plan_fts
        assert "USE TEMP B-TREE" not in plan_fts

        plan_empty = " ".join(
            str(r[3])
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN SELECT COUNT(*) FROM raw_events "
                f"INDEXED BY idx_raw_active_empty_content WHERE {ra._RAW_EMPTY_CONTENT_PRED_SQL}"
            ).fetchall()
        )
        assert "idx_raw_active_empty_content" in plan_empty

        plan_ts = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT
                       (SELECT COUNT(*) FROM raw_events INDEXED BY idx_raw_active_time_source
                        WHERE deleted = 0 AND t_start <= 0)
                     + (SELECT COUNT(*) FROM raw_events INDEXED BY idx_raw_active_time_source
                        WHERE deleted = 0 AND t_start > 9999999999999)"""
            ).fetchall()
        )
        assert "SEARCH raw_events USING COVERING INDEX idx_raw_active_time_source" in plan_ts
    finally:
        conn.close()

    # Trace every SQL statement executed on `?mode=ro` connections during `audit_raw_data`.
    # Note: `HubStore(read_only=True)` legitimately executes indexed FTS5 `MATCH` queries
    # during Gate 4 (`search_context` / `get_context_pack`), whereas Gate 1-3 must NEVER
    # run an unscoped FTS5 virtual-table scan or load full-corpus ULID sets.
    traced_by_conn: list[list[str]] = []
    orig_connect = ra.sqlite3.connect

    def _traced_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        c = orig_connect(*args, **kwargs)
        if kwargs.get("uri") is True and args and "mode=ro" in str(args[0]):
            bucket: list[str] = []
            traced_by_conn.append(bucket)
            c.set_trace_callback(bucket.append)
        return c

    monkeypatch.setattr(ra.sqlite3, "connect", _traced_connect)
    mtime_before = db_path.stat().st_mtime_ns

    report = audit_raw_data(hub_dir, probe_query="Wave4EPerfToken")

    assert db_path.stat().st_mtime_ns == mtime_before
    assert report.ready_for_curation is True, [
        (c.name, c.value, c.detail) for c in report.checks if not c.passed
    ]
    assert len(report.checks) == 13
    assert set(report.storage.keys()) == {
        "db_size_mib",
        "total_raw",
        "by_source",
        "by_connector",
        "fts_rows",
        "fts_orphan_rows",
        "chunks_fts_orphan_rows",
        "raw_log_files",
        "raw_log_lines",
        "blob_refs",
        "missing_blobs",
        "episodes_by_status",
        "links_total",
        "cross_channel_links",
    }
    assert report.storage["total_raw"] == 5
    assert report.storage["by_connector"]["shared-connector"] == 2
    assert report.storage["by_connector"]["chat-history/codex"] == 1
    assert report.storage["cross_channel_links"] >= 1
    assert report.privacy["local_only_count"] == 1
    assert report.privacy["local_only_expand_blocked"] is True
    assert report.privacy["total_leaks"] == 0
    assert report.signal_hygiene["ai_chat_total"] == 1
    assert report.signal_hygiene["reflexive_filtered"] == 1
    assert report.signal_hygiene["subagent_turns"] == 1
    assert report.signal_hygiene["signal_hints"] == {"decision": 1, "architecture": 1}

    # Markdown renderer stays 100% compatible
    md = render_raw_audit_markdown(report)
    assert "READY ✅" in md
    assert "`fts5_zero_orphans`" in md

    # Identify `audit_raw_data`'s direct read-only audit connection (the one running `raw_fts_rowids`)
    audit_buckets = [
        [_normalize_sql(q) for q in bucket]
        for bucket in traced_by_conn
        if any("from raw_fts_rowids" in _normalize_sql(q) for q in bucket)
    ]
    assert len(audit_buckets) == 1
    norm_sqls = audit_buckets[0]
    # Read-only pragma must be enforced on direct connection
    assert any("pragma query_only = on" in q for q in norm_sqls)
    # ZERO full-corpus ID set queries (`active_ids`, `indexed_ids`, unbounded `local_only_ids`)
    assert not any(q == "select id from raw_events where deleted = 0" for q in norm_sqls)
    assert not any("select raw_id from raw_fts" in q for q in norm_sqls)
    assert not any(
        "privacy_tier = 'local_only'" in q and "limit 1" not in q and "id in (" not in q
        for q in norm_sqls
    )
    # ZERO FTS5 virtual-table scans on the audit connection when `raw_fts_rowids` is 1:1 populated
    assert not any("from raw_fts " in q or q.endswith("from raw_fts") for q in norm_sqls)
    assert not any(
        "from raw_chunks_fts " in q or q.endswith("from raw_chunks_fts") for q in norm_sqls
    )
    # ZERO unindexed full-heap `GROUP BY connector` or `GROUP BY source, connector, source_id`
    assert not any(
        "group by connector" in q and "idx_raw_coverage" not in q for q in norm_sqls
    )
    assert not any("group by source, connector, source_id" in q for q in norm_sqls)
    # Uses `raw_fts_rowids` and `idx_raw_active_empty_content`
    assert any("from raw_fts_rowids" in q for q in norm_sqls)
    assert any("idx_raw_active_empty_content" in q for q in norm_sqls)


# ---------------------------------------------------------------------------
# 2. 100% Exact Parity Against Brute-Force SQL on Anomalous Corpus States
# ---------------------------------------------------------------------------


def test_fast_indexed_helpers_match_bruteforce_parity_with_anomalies(tmp_path: Path) -> None:
    """Fast indexed helpers match brute-force SQL 100% across orphans, unindexed rows, bad ts, and empty rows."""
    hub_dir = tmp_path / "hub_anomalies"
    ids = _seed_multichannel_hub(hub_dir, run_analyze=False)
    store = HubStore(hub_dir)
    try:
        # Add an unindexed event (remove from raw_fts + raw_fts_rowids)
        unindexed_id = store.ingest_event(
            _mk_event(
                source="notes.obsidian",
                connector="obsidian-conn",
                source_id="unidx-1",
                title="Unindexed Note",
                text="Missing from FTS deliberately",
            )
        )["event"]["id"]

        # Add an event we will soft-delete via raw SQL to leave tracked FTS + chunk orphans
        orphan_id = store.ingest_event(
            _mk_event(
                source="im.demo",
                connector="shared-connector",
                source_id="orph-1",
                title="Orphan Long Message",
                text=("Orphan chunked message text for raw_chunks_fts verification. " * 100).strip(),
            )
        )["event"]["id"]

        # Add a truly empty-content event (both title and body_text whitespace -> matches SQLite TRIM)
        empty_id = store.ingest_event(
            _mk_event(
                source="clipboard",
                connector="clip-for-agent",
                source_id="empty-1",
                title="   ",
                text="     ",
            )
        )["event"]["id"]

        # Add a title-only event (non-empty title, empty body_text -> valid under idx_raw_active_empty_content)
        store.ingest_event(
            _mk_event(
                source="browser",
                connector="browser-mv3",
                source_id="title-only-1",
                title="Bookmark Title Only",
                text="",
            )
        )

        # Add bad-timestamp rows (t_start <= 0 and t_start far future)
        bad_zero_id = store.ingest_event(
            _mk_event(
                source="clipboard",
                connector="clip-for-agent",
                source_id="ts-zero",
                title="Zero TS",
                text="Zero timestamp body",
            )
        )["event"]["id"]
        bad_future_id = store.ingest_event(
            _mk_event(
                source="clipboard",
                connector="clip-for-agent",
                source_id="ts-future",
                title="Future TS",
                text="Future timestamp body",
            )
        )["event"]["id"]

        future_horizon_ms = now_ms() + 24 * 3600 * 1000
        with store._tx(True) as conn:
            conn.execute("DELETE FROM raw_fts WHERE raw_id = ?", (unindexed_id,))
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id = ?", (unindexed_id,))
            # Raw-SQL soft-delete leaves tracked FTS + chunk orphans
            conn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (orphan_id,))
            # Ghost FTS row with no raw_events parent at all (tracked in raw_fts_rowids)
            cur = conn.execute(
                "INSERT INTO raw_fts(raw_id, tokens) VALUES ('ev_ghost_missing_parent', 'ghost')"
            )
            conn.execute(
                "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES ('ev_ghost_missing_parent', 'raw_fts', ?)",
                (int(cur.lastrowid),),
            )
            # Corrupt content directly to simulate empty-content row caught by idx_raw_active_empty_content
            conn.execute(
                "UPDATE raw_events SET title = '', body_text = '   ' WHERE id = ?",
                (empty_id,),
            )
            # Corrupt timestamps directly
            conn.execute("UPDATE raw_events SET t_start = 0 WHERE id = ?", (bad_zero_id,))
            conn.execute(
                "UPDATE raw_events SET t_start = ? WHERE id = ?",
                (future_horizon_ms + 3_600_000, bad_future_id),
            )
            conn.execute("ANALYZE")
    finally:
        store.close()

    conn = sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        raw_indexes = ra._get_table_indexes(conn, "raw_events")

        # 1. Storage breakdowns parity vs brute-force SQL
        total_raw, by_source, by_connector, privacy_tiers = ra._query_raw_storage_breakdowns(
            conn, raw_indexes
        )
        bf_total = conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted = 0").fetchone()[0]
        bf_by_source = dict(
            conn.execute(
                "SELECT source, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY source"
            ).fetchall()
        )
        bf_by_connector = dict(
            conn.execute(
                "SELECT connector, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY connector"
            ).fetchall()
        )
        bf_privacy = dict(
            conn.execute(
                "SELECT privacy_tier, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY privacy_tier"
            ).fetchall()
        )
        assert total_raw == bf_total
        assert by_source == bf_by_source
        assert by_connector == bf_by_connector
        assert privacy_tiers == bf_privacy

        # 2. FTS integrity parity vs brute-force Python sets & virtual-table LEFT JOIN
        fts_rows, unindexed_raw, fts_orphans, chunks_orphans = ra._query_fts_integrity(
            conn, total_raw=total_raw, raw_indexes=raw_indexes
        )
        bf_fts_rows = conn.execute("SELECT COUNT(*) FROM raw_fts").fetchone()[0]
        bf_active = {
            r[0] for r in conn.execute("SELECT id FROM raw_events WHERE deleted = 0").fetchall()
        }
        bf_indexed = {r[0] for r in conn.execute("SELECT raw_id FROM raw_fts").fetchall()}
        bf_unindexed = len(bf_active - bf_indexed)
        bf_fts_orphans = conn.execute(
            "SELECT COUNT(*) FROM raw_fts f LEFT JOIN raw_events r ON r.id = f.raw_id "
            "WHERE r.id IS NULL OR r.deleted != 0"
        ).fetchone()[0]
        bf_chunks_orphans = conn.execute(
            "SELECT COUNT(*) FROM raw_chunks_fts f LEFT JOIN raw_events r ON r.id = f.raw_id "
            "WHERE r.id IS NULL OR r.deleted != 0"
        ).fetchone()[0]

        assert fts_rows == bf_fts_rows
        assert unindexed_raw == bf_unindexed == 1
        assert fts_orphans == bf_fts_orphans
        assert fts_orphans >= 2  # soft-deleted orphan_id + ghost missing parent
        assert chunks_orphans == bf_chunks_orphans
        assert chunks_orphans >= 1

        # 3. Bad timestamps, empty bodies, duplicate keys, blob refs, local_only leak check
        assert ra._query_bad_timestamps(conn, future_horizon_ms, raw_indexes) == 2
        assert ra._query_empty_bodies(conn, raw_indexes) == 1  # only empty_id, not title-only
        assert ra._query_duplicate_source_keys(conn) == 0

        # Blob refs parity for both small-DB and large-DB (`small_db_limit=0`) code paths
        small_blobs = set(
            ra._query_blob_refs(conn, total_raw=total_raw, raw_indexes=raw_indexes, small_db_limit=2_000)
        )
        large_blobs = set(
            ra._query_blob_refs(conn, total_raw=total_raw, raw_indexes=raw_indexes, small_db_limit=0)
        )
        assert len(small_blobs) == 1
        assert large_blobs == small_blobs

        # Indexed `_find_local_only_ids` accurately isolates local_only IDs without loading corpus set
        leaked = ra._find_local_only_ids(
            conn, {ids["chat_1"], ids["local_only"], empty_id, "nonexistent"}, raw_indexes
        )
        assert leaked == {ids["local_only"]}
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. Small-DB Fallback (<= 2,000), Drift Detection, Legacy Schema & Dup Check
# ---------------------------------------------------------------------------


def test_fts_small_db_fallback_drift_detection_and_large_db_guard(tmp_path: Path) -> None:
    """Empty or drifted `raw_fts_rowids` falls back on small DBs (`<= 2,000`), never on large DBs."""
    hub_dir = tmp_path / "hub_fallback"
    ids = _seed_multichannel_hub(hub_dir, run_analyze=False)
    db_path = hub_dir / "hub.sqlite3"

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        raw_indexes = ra._get_table_indexes(conn, "raw_events")
        total_raw = conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted = 0").fetchone()[0]

        # 3a. Empty `raw_fts_rowids` + an active unindexed row + raw_fts & raw_chunks_fts orphans
        conn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (ids["browser_blob"],))
        conn.execute("DELETE FROM raw_fts WHERE raw_id = ?", (ids["vault_1"],))
        conn.execute("DELETE FROM raw_fts_rowids")
        conn.commit()
        total_raw = conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted = 0").fetchone()[0]

        fts_rows, unindexed_raw, fts_orphans, chunks_orphans = ra._query_fts_integrity(
            conn, total_raw=total_raw, raw_indexes=raw_indexes, small_db_fallback_limit=2_000
        )
        assert unindexed_raw == 1  # vault_1 removed from raw_fts
        assert fts_orphans >= 1  # browser_blob soft-deleted
        assert chunks_orphans >= 1  # browser_blob chunks orphaned
        assert fts_rows >= total_raw

        # 3b. Large-DB guard: when `actual_fts_rows > small_db_fallback_limit` and `raw_fts_rowids` is empty,
        #     do NOT trigger a full virtual-table scan of `raw_fts` / `raw_chunks_fts`!
        traced: list[str] = []
        conn.set_trace_callback(traced.append)
        fts_rows_lg, _, _, _ = ra._query_fts_integrity(
            conn, total_raw=total_raw, raw_indexes=raw_indexes, small_db_fallback_limit=1
        )
        conn.set_trace_callback(None)
        assert fts_rows_lg == fts_rows
        assert not any(
            "from raw_fts " in _normalize_sql(q) or "from raw_chunks_fts " in _normalize_sql(q)
            for q in traced
        )

        # 3c. Partial drift on small DB: untracked orphan inserted directly into `raw_fts`
        conn.execute(
            "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) "
            "SELECT raw_id, 'raw_fts', rowid FROM raw_fts"
        )
        conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES ('untracked_ghost', 'boom')")
        conn.commit()
        fts_rows_d, _, fts_orphans_d, _ = ra._query_fts_integrity(
            conn, total_raw=total_raw, raw_indexes=raw_indexes, small_db_fallback_limit=2_000
        )
        assert fts_rows_d == fts_rows + 1
        assert fts_orphans_d == fts_orphans + 1

        # 3d. Legacy DB with `raw_fts_rowids` table dropped + covering indexes dropped
        conn.execute("DROP TABLE raw_fts_rowids")
        for idx_name in (
            "idx_raw_coverage",
            "idx_raw_citation_state",
            "idx_raw_active_empty_content",
            "idx_raw_active_time_source",
            "idx_raw_warehouse_stats",
        ):
            conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
        conn.commit()
        legacy_indexes = ra._get_table_indexes(conn, "raw_events")
        t_leg, by_src_leg, by_conn_leg, priv_leg = ra._query_raw_storage_breakdowns(
            conn, legacy_indexes
        )
        assert t_leg == total_raw
        assert sum(by_src_leg.values()) == total_raw
        assert sum(by_conn_leg.values()) == total_raw
        assert sum(priv_leg.values()) == total_raw

        fts_leg, unidx_leg, orph_leg, ch_orph_leg = ra._query_fts_integrity(
            conn, total_raw=total_raw, raw_indexes=legacy_indexes, small_db_fallback_limit=2_000
        )
        assert fts_leg == fts_rows_d
        assert unidx_leg == 1
        assert orph_leg == fts_orphans_d
        assert ch_orph_leg == chunks_orphans
        assert ra._query_empty_bodies(conn, legacy_indexes) == 0
        assert ra._query_bad_timestamps(conn, now_ms() + 86_400_000, legacy_indexes) == 0
    finally:
        conn.close()


def test_duplicate_source_keys_fallback_without_unique_constraint(tmp_path: Path) -> None:
    """When a legacy schema lacks `UNIQUE(source, connector, source_id)`, fallback detects duplicates."""
    db_path = tmp_path / "legacy_dups.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """CREATE TABLE raw_events (
                   id TEXT PRIMARY KEY,
                   source TEXT NOT NULL,
                   connector TEXT NOT NULL,
                   source_id TEXT NOT NULL,
                   deleted INTEGER NOT NULL DEFAULT 0
               )"""
        )
        conn.executemany(
            "INSERT INTO raw_events(id, source, connector, source_id, deleted) VALUES (?, ?, ?, ?, ?)",
            [
                ("e1", "ai_chat", "codex", "dup-key", 0),
                ("e2", "ai_chat", "codex", "dup-key", 0),
                ("e3", "ai_chat", "codex", "unique-key", 0),
                ("e4", "ai_chat", "codex", "deleted-dup", 1),
                ("e5", "ai_chat", "codex", "deleted-dup", 1),
            ],
        )
        conn.commit()
        assert ra._query_duplicate_source_keys(conn) == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Hardened `raw/*.jsonl` Scanning (Symlinks, FIFOs, Unbounded Lines, Chunks)
# ---------------------------------------------------------------------------


def test_scan_raw_jsonl_logs_blocks_symlinks_fifos_and_unbounded_lines(tmp_path: Path) -> None:
    """`_scan_raw_jsonl_logs` rejects symlinks, FIFOs, and oversized lines without blocking or OOM."""
    raw_dir = tmp_path / "raw"
    (raw_dir / "2026" / "12").mkdir(parents=True)

    # Legitimate regular file (3 non-empty lines + blank/whitespace lines + CRLF + no trailing LF)
    valid_path = raw_dir / "2026" / "12" / "valid.jsonl"
    valid_bytes = b'{"id":"1"}\n   \n\t\r\n{"id":"2"}\r\n{"id":"3"}'
    valid_path.write_bytes(valid_bytes)

    # External decoy file (100 lines) that must NEVER be counted via symlinked file or dir
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    outside_file = outside_dir / "secret.jsonl"
    outside_file.write_text("\n".join(f'{{"secret":{i}}}' for i in range(100)) + "\n", encoding="utf-8")

    # 1. Symlinked .jsonl file inside raw/
    os.symlink(outside_file, raw_dir / "2026" / "12" / "evil_file.jsonl")
    # 2. Symlinked subdirectory inside raw/
    os.symlink(outside_dir, raw_dir / "2026" / "evil_dir")
    # 3. FIFO named pipe inside raw/ (would hang forever without O_NONBLOCK + S_ISREG)
    fifo_path = raw_dir / "2026" / "12" / "trap_pipe.jsonl"
    os.mkfifo(fifo_path)
    # 4. Unbounded single-line hostile file (exceeds max_line_bytes=256)
    huge_line_path = raw_dir / "2026" / "12" / "unbounded.jsonl"
    huge_line_path.write_bytes(b'{"id":"ok"}\n' + (b"A" * 1024))

    t0 = time.perf_counter()
    files, lines, skipped = ra._scan_raw_jsonl_logs(raw_dir, chunk_bytes=7, max_line_bytes=256)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < 500.0, f"FIFO or large line stalled scan: {elapsed_ms:.1f} ms"
    assert files == 1  # ONLY valid.jsonl
    assert lines == 3  # ONLY the 3 non-empty lines in valid.jsonl
    assert skipped == 4  # evil_file.jsonl + evil_dir + trap_pipe.jsonl + unbounded.jsonl

    # 5. Symlinked `raw/` root directory itself must be rejected immediately
    symlink_root = tmp_path / "raw_symlink_root"
    os.symlink(outside_dir, symlink_root)
    assert ra._scan_raw_jsonl_logs(symlink_root) == (0, 0, 1)

    # 6. Chunk-boundary parity across multiple tiny chunk sizes (1, 2, 3, 7, 16, 64 bytes)
    clean_dir = tmp_path / "clean_raw"
    clean_dir.mkdir()
    tricky = b"   \n\r\n{\"a\":1}\n   \t  \n{\"b\":\"\xe4\xb8\xad\xe6\x96\x87\"}\r\n  {\"c\":3}  "
    (clean_dir / "tricky.jsonl").write_bytes(tricky)
    expected = sum(1 for ln in tricky.splitlines() if ln.strip())
    for csize in (1, 2, 3, 7, 16, 64, 4096):
        f_cnt, l_cnt, sk_cnt = ra._scan_raw_jsonl_logs(clean_dir, chunk_bytes=csize, max_line_bytes=1024)
        assert (f_cnt, l_cnt, sk_cnt) == (1, expected, 0)


def test_audit_raw_data_symlink_cannot_spoof_l0_parity(tmp_path: Path) -> None:
    """Dropping a symlinked `.jsonl` inside `raw/` cannot spoof `l0_l1_parity` in `audit_raw_data`."""
    hub_dir = tmp_path / "hub_l0_spoof"
    store = HubStore(hub_dir)
    try:
        # Ingest 2 events with write_l0=False so L0 is genuinely missing
        for i in range(2):
            store.ingest_event(
                _mk_event(
                    source="ai_chat",
                    connector="codex",
                    source_id=f"nol0-{i}",
                    title=f"No L0 {i}",
                    text=f"Wave4ESpoofGuard body {i}",
                ),
                write_l0=False,
            )
    finally:
        store.close()

    # Attacker tries to spoof L0 parity via symlink to an external 50-line file
    outside = tmp_path / "spoof_source.jsonl"
    outside.write_text("\n".join(f'{{"line":{i}}}' for i in range(50)) + "\n", encoding="utf-8")
    raw_dir = hub_dir / "raw"
    raw_dir.mkdir(exist_ok=True)
    os.symlink(outside, raw_dir / "spoofed.jsonl")

    report = audit_raw_data(hub_dir, probe_query="Wave4ESpoofGuard")
    checks = {c.name: c for c in report.checks}
    assert checks["l0_l1_parity"].passed is False
    assert "skipped_unsafe=1" in checks["l0_l1_parity"].detail
    assert report.storage["raw_log_files"] == 0
    assert report.storage["raw_log_lines"] == 0
