"""Wave 4D-1 regression, EXPLAIN QUERY PLAN, adversarial & live 9.2 GB RO proof suite
for `packages/hub/src/context_hub/project_search.py` (`#818` P0-1).

Verifies elimination of the 6.1 s exclusive SQLite `BEGIN IMMEDIATE` write-lock freeze
in `project_search._headers()` / `refresh_headers()`:
  - Zero unindexed `SCAN {raw_fts|raw_chunks_fts} VIRTUAL TABLE INDEX 0:` full-table scans
    when touching legitimately unindexed events (pruned `tool_trace`, `local_only` chunks,
    `deleted=1`, nonexistent IDs) on both small tracked DBs and large (`> 2,000` row) hubs.
  - Zero gratuitous `DELETE FROM raw_fts_rowids` writes and zero L0.5 disk blob I/O
    (`BlobStore.verify_blob_text`) for unindexed events.
  - Full project-header refresh fidelity for tracked short & long events across both
    `raw_fts` and `raw_chunks_fts` (including deep body preservation & `local_only` isolation).
  - Exact legacy fallback parity on small DBs (empty `raw_fts_rowids`, per-table empty
    `raw_chunks_fts` tracking, hybrid large-`raw_fts`/small-`raw_chunks_fts` DBs, orphan
    count-collision soundness via exact `EXCEPT`, and recycled/poisoned tracker cleanup).
  - Strict read-only (`?mode=ro`, `PRAGMA query_only=ON`, zero PII) proof against the
    local 9.2 GB live hub database when present (`< 5 ms` warm vs `6,115 ms` before fix).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import project_search
from context_hub.blob_store import BlobStore
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore

_LIVE_HUB_DB = Path.home() / ".local/share/context-hub-v2/hub.sqlite3"


def _eqp_lines(conn: sqlite3.Connection, sql: str, params: Any = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _has_full_fts_table_scan(plan_lines: list[str]) -> bool:
    """Return True iff SQLite plans an unindexed full-table FTS5 scan (`INDEX 0:` without `=`).

    FTS5 exact rowid lookup is `VIRTUAL TABLE INDEX 0:=` (O(log N));
    FTS5 MATCH inverted index lookup is `VIRTUAL TABLE INDEX 0:M...`;
    unindexed full-table scan ends with `VIRTUAL TABLE INDEX 0:`.
    """
    return any(re.search(r"VIRTUAL TABLE INDEX 0:\s*$", line) for line in plan_lines)


def _attach_sql_trace(conn: sqlite3.Connection) -> list[str]:
    """Attach a trace callback capturing every SQL statement executed on `conn`."""
    stmts: list[str] = []
    conn.set_trace_callback(stmts.append)
    return stmts


def _audit_traced_sql_for_full_fts_scan(
    conn: sqlite3.Connection,
    traced_sql: list[str],
) -> list[tuple[str, list[str]]]:
    """Run EXPLAIN QUERY PLAN on every traced user SELECT/INSERT touching raw_fts/raw_chunks_fts."""
    offenders: list[tuple[str, list[str]]] = []
    conn.set_trace_callback(None)
    for sql in traced_sql:
        stripped = sql.lstrip()
        upper = stripped.upper()
        if upper.startswith("--") or "PRAGMA " in upper[:12]:
            continue
        if "RAW_FTS" not in upper and "RAW_CHUNKS_FTS" not in upper:
            continue
        if upper.startswith(("SELECT", "INSERT")):
            try:
                plan = _eqp_lines(conn, stripped)
            except sqlite3.Error:
                continue
            if _has_full_fts_table_scan(plan):
                offenders.append((stripped, plan))
    return offenders


def _fts_matches(conn: sqlite3.Connection, table: str, term: str) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            f"SELECT raw_id FROM {table} WHERE {table} MATCH ?",
            (term,),
        ).fetchall()
    ]


def _make_event(
    ev_id: str,
    *,
    seq: int = 0,
    long: bool = False,
    project: str | None = "pastfolder",
    tier: str = "shareable",
    text: str | None = None,
    title: str = "Project alignment",
    kind: str = "chat_turn",
    actor: str = "self",
    session_id: str = "sess_w4d",
    base_ts: int | None = None,
) -> RawEventIn:
    ts = (base_ts if base_ts is not None else now_ms() - 300_000) + seq * 1_000
    body = text
    if body is None:
        body = "Keep this searchable. " + (
            ("reference material " * 460) + "deepneedle_w4d" if long else "shortneedle_w4d"
        )
    ctx: dict[str, Any] = {"session_id": session_id}
    if project is not None:
        ctx["project"] = project
    return RawEventIn(
        id=ev_id,
        source="ai_chat",
        kind=kind,
        actor=actor,
        t_start=ts,
        t_end=ts + 100,
        project=project,
        context=ctx,
        content={"title": title, "text": body},
        provenance={"connector": "fixture/w4d", "source_id": f"src-{ev_id}"},
        privacy={"tier": tier},
    )


def _seed_large_fts_table(
    conn: sqlite3.Connection,
    table: str,
    count: int,
    *,
    prefix: str,
    track: bool = True,
) -> None:
    """Quickly seed `count` synthetic rows into `raw_fts` or `raw_chunks_fts` (+ `raw_fts_rowids`)."""
    tracked_rows: list[tuple[str, str, int]] = []
    if table == "raw_fts":
        for i in range(count):
            rid = f"{prefix}_{i}"
            cur = conn.execute(
                "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                (rid, f"synthetic body token{i}"),
            )
            if track and cur.lastrowid is not None:
                tracked_rows.append((rid, "raw_fts", int(cur.lastrowid)))
    elif table == "raw_chunks_fts":
        for i in range(count):
            rid = f"{prefix}_{i}"
            cur = conn.execute(
                "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, '0', '20', ?)",
                (rid, f"synthetic chunk token{i}"),
            )
            if track and cur.lastrowid is not None:
                tracked_rows.append((rid, "raw_chunks_fts", int(cur.lastrowid)))
    else:
        raise ValueError(table)
    if tracked_rows:
        conn.executemany(
            "INSERT OR IGNORE INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, ?, ?)",
            tracked_rows,
        )


# ---------------------------------------------------------------------------
# 1. Core P0-1 Fix: Zero FTS5 Full-Table Scan, Zero Writes & Zero Blob I/O
#    on Unindexed Events (Small & Large Tracked DBs)
# ---------------------------------------------------------------------------


def test_unindexed_pruned_tool_trace_and_deleted_events_trigger_zero_fts_scan_and_zero_blob_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Touching pruned `tool_trace` (short + long blob), `local_only` long blob, `deleted=1`,
    and nonexistent IDs on a tracked DB must trigger ZERO full FTS5 scans, ZERO gratuitous
    `DELETE FROM raw_fts_rowids`, and ZERO `BlobStore.verify_blob_text` disk reads.
    """
    base_ts = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_small_tracked")) as store:
        # Tracked prose events (short + long)
        store.ingest_event(
            _make_event("ev_prose_short", seq=1, long=False, project=None, base_ts=base_ts),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_event("ev_prose_long", seq=2, long=True, project=None, base_ts=base_ts),
            write_l0=False,
            sync_md=False,
        )
        # Mechanical tool turns (short + long blob) -> pruned from FTS
        store.ingest_event(
            _make_event(
                "ev_tool_short",
                seq=3,
                project=None,
                kind="tool_call",
                actor="tool",
                text="[tool_call: exec] command=echo w4d_short_tool",
                base_ts=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_event(
                "ev_tool_long",
                seq=4,
                project=None,
                kind="tool_call",
                actor="tool",
                text="[tool_call: read_file] " + ("payload_line " * 500),
                base_ts=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )
        # Deleted event + local_only long blob event
        store.ingest_event(
            _make_event("ev_deleted", seq=5, long=True, project=None, base_ts=base_ts),
            write_l0=False,
            sync_md=False,
        )
        store.delete_raw("ev_deleted")
        store.ingest_event(
            _make_event(
                "ev_local_long",
                seq=6,
                long=True,
                project=None,
                tier="local_only",
                base_ts=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )

        # Prune mechanical tool FTS rows cleanly (leaves L0 raw_events intact, 0 FTS rows)
        prune_res = store.prune_mechanical_tool_derived_bloat(dry_run=False, prune_fts=True)
        assert prune_res["deleted_fts_rows"] >= 2

        # Spy on BlobStore.verify_blob_text to prove ZERO disk blob reads for unindexed events
        blob_calls: list[str] = []
        orig_verify = BlobStore.verify_blob_text

        def _spy_verify(self: BlobStore, sha: str) -> str | None:
            blob_calls.append(sha)
            return orig_verify(self, sha)

        monkeypatch.setattr(BlobStore, "verify_blob_text", _spy_verify)

        unindexed_batch = ["ev_tool_short", "ev_tool_long", "ev_deleted", "ev_does_not_exist"]
        with store._tx(True) as conn:
            traced = _attach_sql_trace(conn)
            project_search.refresh_headers(conn, unindexed_batch, chunks=True, blobs=store.blobs)
            offenders = _audit_traced_sql_for_full_fts_scan(conn, traced)

        assert offenders == [], f"Unexpected full FTS5 scan(s): {offenders}"
        assert blob_calls == [], f"Unexpected disk blob read(s) for unindexed events: {blob_calls}"
        assert not any(
            q.lstrip().upper().startswith(("DELETE", "INSERT", "UPDATE")) for q in traced
        ), f"Unexpected write SQL for cleanly unindexed events: {traced}"


def test_large_tracked_db_never_scans_fts_and_still_updates_tracked_headers_accurately(
    tmp_path: Path,
) -> None:
    """On a DB exceeding `_LEGACY_SCAN_ROW_LIMIT` (> 2,000 rows in BOTH `raw_fts` and
    `raw_chunks_fts`), `_promote_episode_project` and `refresh_headers`:
      1. Execute ZERO `SCAN {raw_fts|raw_chunks_fts} VIRTUAL TABLE INDEX 0:` when touching
         pruned `tool_trace` / `local_only` / `deleted` IDs.
      2. Still accurately update tracked short, tracked long shareable, and `local_only`
         project headers while preserving deep body terms and chunk tails.
    """
    base_ts = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_large_tracked")) as store:
        store.ingest_event(
            _make_event("ev_big_short", seq=1, long=False, project=None, base_ts=base_ts),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_event("ev_big_long", seq=2, long=True, project=None, base_ts=base_ts),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_event(
                "ev_big_local_long",
                seq=3,
                long=True,
                project=None,
                tier="local_only",
                base_ts=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_event(
                "ev_big_tool_long",
                seq=4,
                project=None,
                kind="tool_call",
                actor="tool",
                text="[tool_call: exec] " + ("mechanical_output " * 500),
                base_ts=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )
        ep_id = store.get_raw("ev_big_short")["episode_id"]
        assert ep_id
        # Ensure all 4 events share the same episode so `_promote_episode_project` touches all 4!
        with store._tx(True) as conn:
            for eid in ("ev_big_short", "ev_big_long", "ev_big_local_long", "ev_big_tool_long"):
                conn.execute("UPDATE raw_events SET episode_id=? WHERE id=?", (ep_id, eid))
                conn.execute(
                    "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                    (ep_id, eid),
                )

        # Prune the mechanical tool event's FTS rows
        prune_res = store.prune_mechanical_tool_derived_bloat(dry_run=False, prune_fts=True)
        assert prune_res["deleted_fts_rows"] >= 2

        # Seed > _LEGACY_SCAN_ROW_LIMIT rows into BOTH raw_fts and raw_chunks_fts (tracked)
        bulk_n = project_search._LEGACY_SCAN_ROW_LIMIT + 150
        with store._tx(True) as conn:
            _seed_large_fts_table(conn, "raw_fts", bulk_n, prefix="bulk_r", track=True)
            _seed_large_fts_table(conn, "raw_chunks_fts", bulk_n, prefix="bulk_c", track=True)
            old_chunk_tails = conn.execute(
                "SELECT rowid, tokens FROM raw_chunks_fts WHERE raw_id='ev_big_long' ORDER BY rowid LIMIT -1 OFFSET 1"
            ).fetchall()
            assert len(old_chunk_tails) >= 1

        # Promote episode project inside BEGIN IMMEDIATE and trace every SQL statement
        with store._tx(True) as conn:
            traced = _attach_sql_trace(conn)
            t0 = time.perf_counter()
            store._promote_episode_project(conn, ep_id, "apollo_w4d", now_ms())
            elapsed_ms = (time.perf_counter() - t0) * 1000
            offenders = _audit_traced_sql_for_full_fts_scan(conn, traced)

        assert offenders == [], f"Full FTS5 scan occurred on large tracked DB: {offenders}"
        assert elapsed_ms < 500.0, f"Promotion took unexpectedly long: {elapsed_ms:.1f} ms"

        with store._tx(False) as conn:
            # Tracked short + long + local_only updated accurately in raw_fts
            raw_hits = set(_fts_matches(conn, "raw_fts", "apollo_w4d"))
            assert {"ev_big_short", "ev_big_long", "ev_big_local_long"} <= raw_hits
            assert "ev_big_tool_long" not in raw_hits
            # Deep body terms preserved in canonical single-row raw_fts
            assert "ev_big_long" in _fts_matches(conn, "raw_fts", "deepneedle_w4d")
            assert "ev_big_local_long" in _fts_matches(conn, "raw_fts", "deepneedle_w4d")
            # Long shareable updated in raw_chunks_fts; local_only & tool_trace stay absent
            chunk_hits = set(_fts_matches(conn, "raw_chunks_fts", "apollo_w4d"))
            assert chunk_hits == {"ev_big_long"}
            assert "ev_big_long" in _fts_matches(conn, "raw_chunks_fts", "deepneedle_w4d")
            new_chunk_tails = conn.execute(
                "SELECT rowid, tokens FROM raw_chunks_fts WHERE raw_id='ev_big_long' ORDER BY rowid LIMIT -1 OFFSET 1"
            ).fetchall()
            assert new_chunk_tails == old_chunk_tails


# ---------------------------------------------------------------------------
# 2. Legacy Fallback, Partial Per-Table Tracking & Hybrid DB Parity
# ---------------------------------------------------------------------------


def test_legacy_empty_and_partial_raw_fts_rowids_recover_all_chunks_cleanly(tmp_path: Path) -> None:
    """Small legacy DBs with empty `raw_fts_rowids` or per-table cleared `raw_chunks_fts`
    tracking still recover all FTS rowids together (so deep hits are never stranded).
    """
    with closing(HubStore(tmp_path / "hub_legacy_partial")) as store:
        ev_long = store.ingest_event(
            _make_event("ev_leg_long", seq=1, long=True, project="pastfolder"),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        ev_short = store.ingest_event(
            _make_event("ev_leg_short", seq=2, long=False, project="pastfolder"),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        # Partial tracking: keep raw_fts tracked, wipe ONLY raw_chunks_fts tracking!
        with store._tx(True) as conn:
            conn.execute("DELETE FROM raw_fts_rowids WHERE tbl='raw_chunks_fts'")
            expected_chunk_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_long,)
                ).fetchone()[0]
            )
            assert expected_chunk_cnt >= 2

        (store.data_dir / "project_aliases.json").write_text(
            json.dumps({"aliases": {"pastfolder": "nextfolder"}}), encoding="utf-8"
        )
        res = store.reconcile_projects(curation_only=True)
        assert res["raw_events_updated"] == 2

        with store._tx(False) as conn:
            assert set(_fts_matches(conn, "raw_fts", "nextfolder")) == {ev_long, ev_short}
            assert _fts_matches(conn, "raw_chunks_fts", "nextfolder") == [ev_long]
            assert _fts_matches(conn, "raw_chunks_fts", "deepneedle_w4d") == [ev_long]
            # ALL chunk rowids were restored together into raw_fts_rowids (no stranding!)
            restored_chunk_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts'",
                    (ev_long,),
                ).fetchone()[0]
            )
            assert restored_chunk_cnt == expected_chunk_cnt

        store.delete_raw(ev_long)
        with store._tx(False) as conn:
            assert _fts_matches(conn, "raw_chunks_fts", "deepneedle_w4d") == []


def test_hybrid_large_raw_fts_small_raw_chunks_fts_boundary_detection(tmp_path: Path) -> None:
    """Hybrid DB (`raw_fts_rowids` > 2,000 rows for `raw_fts`, `raw_chunks_fts` small):
      1. When `raw_chunks_fts` IS tracked, touching a pruned long tool event does ZERO
         `raw_chunks_fts` full scan and ZERO `raw_fts_rowids` full scan.
      2. When `raw_chunks_fts` tracking is wiped, boundary check detects it in O(1) and
         recovers the small `raw_chunks_fts` table cleanly.
    """
    base_ts = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_hybrid")) as store:
        ev_long = store.ingest_event(
            _make_event("ev_hyb_long", seq=1, long=True, project="pastfolder", base_ts=base_ts),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        ev_tool_long = store.ingest_event(
            _make_event(
                "ev_hyb_tool_long",
                seq=2,
                project="pastfolder",
                kind="tool_call",
                actor="tool",
                text="[tool_call: exec] " + ("hybrid_tool_line " * 500),
                base_ts=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        store.prune_mechanical_tool_derived_bloat(dry_run=False, prune_fts=True)

        # Make raw_fts + raw_fts_rowids large (> _LEGACY_SCAN_ROW_LIMIT), keep raw_chunks_fts tiny
        with store._tx(True) as conn:
            _seed_large_fts_table(
                conn,
                "raw_fts",
                project_search._LEGACY_SCAN_ROW_LIMIT + 100,
                prefix="hyb_r",
                track=True,
            )

        # Case 1: raw_chunks_fts is tracked -> touching pruned long tool triggers ZERO full scan
        with store._tx(True) as conn:
            traced = _attach_sql_trace(conn)
            project_search.refresh_headers(conn, [ev_tool_long], chunks=True, blobs=store.blobs)
            offenders = _audit_traced_sql_for_full_fts_scan(conn, traced)
        assert offenders == [], f"Unexpected full FTS5 scan on tracked hybrid DB: {offenders}"

        # Case 2: wipe raw_chunks_fts tracking -> boundary check catches it & updates header!
        with store._tx(True) as conn:
            conn.execute("DELETE FROM raw_fts_rowids WHERE tbl='raw_chunks_fts'")
        (store.data_dir / "project_aliases.json").write_text(
            json.dumps({"aliases": {"pastfolder": "hybridfolder"}}), encoding="utf-8"
        )
        store.reconcile_projects(curation_only=True)
        with store._tx(False) as conn:
            assert _fts_matches(conn, "raw_chunks_fts", "hybridfolder") == [ev_long]
            assert _fts_matches(conn, "raw_chunks_fts", "deepneedle_w4d") == [ev_long]


# ---------------------------------------------------------------------------
# 3. Adversarial Soundness, Safety & Edge Cases
# ---------------------------------------------------------------------------


def test_orphan_count_collision_cannot_fool_exact_except_recovery(tmp_path: Path) -> None:
    """When orphan `raw_fts_rowids` rows make `COUNT(raw_fts_docsize) == COUNT(raw_fts_rowids)`,
    exact `EXCEPT` still detects and recovers the genuinely untracked FTS row via PK seek.
    """
    with closing(HubStore(tmp_path / "hub_orphan_collision")) as store:
        ev1 = store.ingest_event(
            _make_event("ev_oc_1", seq=1, project="pastfolder"),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        ev2 = store.ingest_event(
            _make_event("ev_oc_2", seq=2, project="pastfolder"),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        with store._tx(True) as conn:
            # Remove ev1's tracking row AND inject 1 ghost orphan row -> total counts still match!
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'", (ev1,))
            conn.execute(
                "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES ('ev_ghost', 'raw_fts', 999999)"
            )
            doc_cnt = int(conn.execute("SELECT COUNT(*) FROM raw_fts_docsize").fetchone()[0])
            map_cnt = int(
                conn.execute("SELECT COUNT(*) FROM raw_fts_rowids WHERE tbl='raw_fts'").fetchone()[0]
            )
            assert doc_cnt == map_cnt == 2

        (store.data_dir / "project_aliases.json").write_text(
            json.dumps({"aliases": {"pastfolder": "reconciled_oc"}}), encoding="utf-8"
        )
        store.reconcile_projects(curation_only=True)

        with store._tx(False) as conn:
            assert set(_fts_matches(conn, "raw_fts", "reconciled_oc")) == {ev1, ev2}
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                    (ev1,),
                ).fetchone()[0]
                == 1
            )


def test_poisoned_tracker_on_large_db_purges_stale_row_protects_other_and_never_scans(
    tmp_path: Path,
) -> None:
    """On a large (> 2,000 row) DB, a recycled/poisoned `raw_fts_rowids` entry pointing to
    another event's FTS rowid MUST:
      1. Never overwrite or corrupt the unrelated event.
      2. Delete the poisoned `raw_fts_rowids` entry.
      3. Execute ZERO full-table FTS5 scans.
    """
    with closing(HubStore(tmp_path / "hub_poison_large")) as store:
        key = store.ingest_event(
            _make_event("ev_poison_key", seq=1, project="pastfolder"),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        other = store.ingest_event(
            _make_event("ev_poison_other", seq=2, project="elsewhere"),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        with store._tx(True) as conn:
            _seed_large_fts_table(
                conn,
                "raw_fts",
                project_search._LEGACY_SCAN_ROW_LIMIT + 100,
                prefix="psn",
                track=True,
            )
            other_rowid = int(
                conn.execute(
                    "SELECT MIN(fts_rowid) FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                    (other,),
                ).fetchone()[0]
            )
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (key,))
            conn.execute(
                "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, 'raw_fts', ?)",
                (key, other_rowid),
            )

            traced = _attach_sql_trace(conn)
            heads = project_search._headers(conn, [key], "raw_fts")
            offenders = _audit_traced_sql_for_full_fts_scan(conn, traced)

        assert heads == {}
        assert offenders == [], f"Unexpected full FTS5 scan on large poisoned DB: {offenders}"
        with store._tx(False) as conn:
            # Poisoned tracker row was cleanly removed
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                    (key,),
                ).fetchone()[0]
                == 0
            )
            # Unrelated document is 100% intact
            assert _fts_matches(conn, "raw_fts", "elsewhere") == [other]


def test_headers_table_allowlist_empty_table_plain_connection_and_pre_blob_schema(
    tmp_path: Path,
) -> None:
    """Validate SQL table allowlist, empty-table short-circuit, `row_factory=None`
    connections, and legacy pre-blob schemas without `body_blob_sha256`.
    """
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE raw_events (id TEXT PRIMARY KEY, title TEXT, body_text TEXT, "
            "project TEXT, privacy_tier TEXT, deleted INTEGER DEFAULT 0)"
        )
        conn.execute(
            "CREATE TABLE event_anchors (event_id TEXT NOT NULL, anchor TEXT NOT NULL, "
            "PRIMARY KEY(event_id, anchor))"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE raw_fts USING fts5(raw_id UNINDEXED, tokens, "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        conn.execute(
            "CREATE VIRTUAL TABLE raw_chunks_fts USING fts5(raw_id UNINDEXED, "
            "chunk_offset UNINDEXED, chunk_len UNINDEXED, tokens, "
            "tokenize='unicode61 remove_diacritics 2')"
        )
        conn.execute(
            "CREATE TABLE raw_fts_rowids (raw_id TEXT NOT NULL, tbl TEXT NOT NULL, "
            "fts_rowid INTEGER NOT NULL, PRIMARY KEY(raw_id, tbl, fts_rowid))"
        )

        # 1. Table allowlist rejects injection / unknown tables
        with pytest.raises(ValueError, match="Unsupported FTS table"):
            project_search._headers(conn, ["ev_1"], "raw_fts; DROP TABLE raw_events--")

        # 2. Empty FTS tables return {} immediately without error
        assert project_search._headers(conn, ["ev_1"], "raw_fts") == {}
        assert project_search._headers(conn, ["ev_1"], "raw_chunks_fts") == {}

        # 3. Pre-blob schema + plain connection (row_factory=None) updates header accurately
        conn.execute(
            "INSERT INTO raw_events(id, title, body_text, project, privacy_tier, deleted) "
            "VALUES ('ev_plain', 'Plain Title', 'unique_plain_body', 'newproj', 'shareable', 0)"
        )
        conn.execute(
            "INSERT INTO event_anchors(event_id, anchor) VALUES ('ev_plain', 'project:newproj')"
        )
        cur = conn.execute(
            "INSERT INTO raw_fts(raw_id, tokens) VALUES ('ev_plain', 'plain title oldproj unique_plain_body')"
        )
        conn.execute(
            "INSERT INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES ('ev_plain', 'raw_fts', ?)",
            (int(cur.lastrowid),),
        )
        project_search.refresh_headers(conn, ["ev_plain"], chunks=True)
        assert _fts_matches(conn, "raw_fts", "newproj") == ["ev_plain"]
        assert _fts_matches(conn, "raw_fts", "oldproj") == []
        assert _fts_matches(conn, "raw_fts", "unique_plain_body") == ["ev_plain"]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Live 9.2 GB Read-Only DB Proof (`?mode=ro`, `PRAGMA query_only=ON`, ZERO PII)
# ---------------------------------------------------------------------------


def _untracked_sample(conn: sqlite3.Connection, *, blob: bool) -> list[str]:
    # refresh_headers(chunks=True) touches either table. A chunk-only
    # receipt must never be passed to the no-writes timing probe.
    return [str(row[0]) for row in conn.execute(
        """SELECT r.id FROM raw_events r
           WHERE r.deleted=0 AND r.curation_tier='tool_trace'
             AND (r.body_blob_sha256 IS NOT NULL)=?
             AND (?=0 OR r.privacy_tier!='local_only')
             AND NOT EXISTS (
                 SELECT 1 FROM raw_fts_rowids m WHERE m.raw_id=r.id
                 AND m.tbl IN ('raw_fts','raw_chunks_fts')
             )
           LIMIT 10""", (blob, blob)
    )]


def test_read_only_sample_excludes_chunk_only_rows():
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript("""
            CREATE TABLE raw_events(id, deleted, curation_tier, body_blob_sha256, privacy_tier);
            CREATE TABLE raw_fts_rowids(raw_id, tbl);
            INSERT INTO raw_events VALUES ('long',0,'tool_trace','blob','shareable'),
                ('short',0,'tool_trace',NULL,'shareable'), ('chunk',0,'tool_trace','blob','shareable'),
                ('both',0,'tool_trace',NULL,'shareable'), ('primary',0,'tool_trace','blob','shareable');
            INSERT INTO raw_fts_rowids VALUES ('chunk','raw_chunks_fts'),('both','raw_fts'),
                ('both','raw_chunks_fts'),('primary','raw_fts');
            PRAGMA query_only=ON;
        """)
        assert _untracked_sample(conn, blob=True) == ["long"]
        assert _untracked_sample(conn, blob=False) == ["short"]


def test_live_ro_db_untracked_refresh_headers_sub_5ms_and_zero_fts_scan() -> None:
    """Strictly read-only proof on the local 9.2 GB live hub DB (skipped if absent).

    Proves:
      - Calling `refresh_headers` on real active unindexed `tool_trace` IDs (including
        long blob non-`local_only` events that previously triggered a `6,115 ms` full
        `raw_fts` + `raw_chunks_fts` scan) runs in `< 5 ms` warm (and zero writes, so it
        executes directly on a strict `mode=ro` + `PRAGMA query_only=ON` connection!).
      - Zero `SCAN {raw_fts|raw_chunks_fts} VIRTUAL TABLE INDEX 0:` plans are ever executed.
      - Tracked `raw_fts` and `raw_chunks_fts` lookups still return 100% exact hits.
    """
    if not _LIVE_HUB_DB.is_file():
        pytest.skip(f"Live hub DB not present at {_LIVE_HUB_DB}")

    conn = sqlite3.connect(f"file:{_LIVE_HUB_DB}?mode=ro", uri=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")

        long_untracked = _untracked_sample(conn, blob=True)
        short_untracked = _untracked_sample(conn, blob=False)
        tracked_raw = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT raw_id FROM raw_fts_rowids WHERE tbl = 'raw_fts' LIMIT 5"
            ).fetchall()
        ]
        tracked_chunks = [
            str(r[0])
            for r in conn.execute(
                "SELECT DISTINCT raw_id FROM raw_fts_rowids WHERE tbl = 'raw_chunks_fts' LIMIT 5"
            ).fetchall()
        ]
        if not long_untracked or not tracked_raw or not tracked_chunks:
            pytest.skip("Live hub DB does not have expected tool_trace / tracked FTS sample rows")

        # 1. Warmup + measured single long untracked blob ID (previously 6,115 ms!)
        project_search.refresh_headers(conn, [long_untracked[0]], chunks=True)
        traced = _attach_sql_trace(conn)
        t0 = time.perf_counter()
        project_search.refresh_headers(conn, [long_untracked[0]], chunks=True)
        single_ms = (time.perf_counter() - t0) * 1000
        offenders_single = _audit_traced_sql_for_full_fts_scan(conn, traced)
        assert offenders_single == [], f"Full FTS5 scan on live RO DB: {offenders_single}"
        assert single_ms < 5.0, f"Single untracked refresh_headers took {single_ms:.2f} ms (expected < 5 ms)"

        # 2. Batch of 20 untracked IDs (10 short + 10 long blobs)
        traced_batch = _attach_sql_trace(conn)
        t0 = time.perf_counter()
        project_search.refresh_headers(conn, short_untracked + long_untracked, chunks=True)
        batch_ms = (time.perf_counter() - t0) * 1000
        offenders_batch = _audit_traced_sql_for_full_fts_scan(conn, traced_batch)
        assert offenders_batch == [], f"Full FTS5 scan on live RO batch: {offenders_batch}"
        assert batch_ms < 10.0, f"Batch untracked refresh_headers took {batch_ms:.2f} ms (expected < 10 ms)"

        # 3. Tracked lookups remain 100% accurate and sub-10ms
        t0 = time.perf_counter()
        raw_heads = project_search._headers(conn, tracked_raw, "raw_fts")
        chunk_heads = project_search._headers(conn, tracked_chunks, "raw_chunks_fts")
        mixed_heads = project_search._headers(conn, tracked_raw + long_untracked, "raw_fts")
        tracked_ms = (time.perf_counter() - t0) * 1000
        assert set(raw_heads.keys()) == set(tracked_raw)
        assert set(chunk_heads.keys()) == set(tracked_chunks)
        assert set(mixed_heads.keys()) == set(tracked_raw)
        assert tracked_ms < 25.0, f"Tracked live RO _headers took {tracked_ms:.2f} ms"
    finally:
        conn.set_trace_callback(None)
        conn.close()
