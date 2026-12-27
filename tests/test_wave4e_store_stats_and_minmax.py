"""Wave 4E-3 regression suite (`#839` P1-2):
1. `HubStore.stats()` optimization:
   - Single covering-index `raw_events` scan (`GROUP BY source, privacy_tier` on
     `idx_raw_active_source_health`, ZERO temp B-tree) replacing 3 separate full-index scans.
   - Exact DB stats cache keyed by `_db_change_token(conn)` (including `-shm` `WalIndexHdr`
     for adversarial same-size WAL appends with pinned `-wal` mtime), race-safe under
     concurrent writers, and bypassed inside `write_batch()` / `read_snapshot()`.
   - Per-bucket directory-signature blob stats cache preserving `BlobStore` symlink guards,
     plus directory-tree signature markdown file count cache.
   - Strict defensive copy isolation so caller mutations never poison cached dicts/lists.
2. Wave 4C `#830` follow-up (`_bounded_eligible_raw_count` in `store.py`):
   - Split `SELECT MIN(t_start), MAX(t_start) FROM raw_events WHERE source='ai_chat'` into
     two scalar covering-index endpoint subqueries (`O(log N)` seeks on `idx_raw_source_time`).
3. Zero schema/migration changes (`is_schema_current() == True`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.models import (
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    project: str | None = "proj-w4e",
    title: str = "Note",
    text: str = "Substantive engineering note for Wave 4E stats tests.",
    t_start: int | None = None,
    privacy: str = "shareable",
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=ts + 1000,
        device_id="mac-w4e",
        actor="self",
        project=project,
        content={"title": title, "text": text},
        context={},
        provenance=Provenance(
            connector=f"test-{source}",
            source_id=f"src-{ev_id}",
            locator=f"test://{source}/{ev_id}",
        ),
        privacy=Privacy(tier=privacy),
    )


def _reference_stats(store: HubStore) -> dict[str, Any]:
    """Uncached reference implementation matching original `HubStore.stats()` semantics."""
    with store._tx(False) as conn:
        raw_total = conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted=0").fetchone()[0]
        raw_shareable = conn.execute(
            "SELECT COUNT(*) FROM raw_events WHERE deleted=0 AND privacy_tier != 'local_only'"
        ).fetchone()[0]
        ep_total = conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
        ep_pending = conn.execute(
            "SELECT COUNT(*) FROM episodes WHERE status='pending_curation'"
        ).fetchone()[0]
        dec_active = conn.execute(
            "SELECT COUNT(*) FROM decisions WHERE status='active'"
        ).fetchone()[0]
        mem_total = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted=0").fetchone()[0]
        links_total = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
        by_source = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT source, COUNT(*) FROM raw_events WHERE deleted=0 GROUP BY source"
            ).fetchall()
        }
        recent_runs = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM curation_runs ORDER BY created_at DESC LIMIT 10"
            ).fetchall()
        ]
    blob_stats = store.blobs.stats()
    return {
        "raw_total": raw_total,
        "raw_agent_visible": raw_shareable,
        "episodes_total": ep_total,
        "episodes_pending_curation": ep_pending,
        "decisions_active": dec_active,
        "memories_total": mem_total,
        "links_total": links_total,
        "by_source": by_source,
        "markdown_files": len(store.markdown.list_files()),
        "blob_count": blob_stats["blob_count"],
        "blob_bytes": blob_stats["blob_bytes"],
        "recent_curation_runs": recent_runs,
    }


def _eqp_lines(conn: sqlite3.Connection, sql: str, params: Any = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _bulk_raw_tuple(
    ev_id: str,
    *,
    source: str,
    kind: str,
    ts: int,
    title: str,
    body: str,
    privacy_tier: str = "shareable",
    curation_tier: str | None = None,
    deleted: int = 0,
) -> tuple[Any, ...]:
    ej = json.dumps(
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
        "mac-w4e",
        "self",
        "proj-w4e",
        None,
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
        None,
        deleted,
        1,
        ts,
        ts,
    )


def _bulk_insert_raw_rows(conn: sqlite3.Connection, rows: list[tuple[Any, ...]]) -> None:
    conn.executemany(
        """INSERT INTO raw_events
           (id, source, connector, source_id, kind, t_start, t_end, t_observed,
            device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
            title, body_text, body_blob_sha256, body_char_len, locator, event_json,
            content_hash, valid_until, deleted, revision, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )


# ===========================================================================
# 1. Collapsed Raw Scan, Covering EQP, Warm Cache Zero-Scan & Full Parity
# ===========================================================================


def test_stats_collapsed_covering_eqp_exact_parity_and_warm_cache_hit(tmp_path: Path) -> None:
    """`store.stats()` collapses 3 raw scans into 1 covering `idx_raw_active_source_health`
    scan, matches uncached reference SQL across all 12 keys, and serves warm hits with
    zero table scans and zero per-bucket blob rescans."""
    base = now_ms() - 1_000_000
    with closing(HubStore(tmp_path / "hub_stats_parity")) as store:
        assert store.is_schema_current() is True

        # Empty store exact parity
        empty_stats = store.stats()
        assert empty_stats == _reference_stats(store)
        assert empty_stats["raw_total"] == 0
        assert empty_stats["by_source"] == {}
        assert empty_stats["blob_count"] == 0
        assert empty_stats["blob_bytes"] == 0
        assert empty_stats["recent_curation_runs"] == []

        # Populate rich multi-source, multi-privacy, blob-backed, episodes, decisions, memories,
        # links, curation_runs, and markdown files.
        long_body = "Long payload for blob storage verification.\n" * 160
        assert len(long_body) > INLINE_BODY_LIMIT

        store.ingest_event(
            _make_ev("ev_ai_sh", source="ai_chat", privacy="shareable", t_start=base + 1000),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_ai_lo",
                source="ai_chat",
                privacy="local_only",
                text=long_body,
                t_start=base + 2000,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev("ev_br_red", source="browser", privacy="redacted", t_start=base + 3000),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_br_sh",
                source="browser",
                privacy="shareable",
                text=long_body + " second blob",
                t_start=base + 4000,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev("ev_del", source="clipboard", privacy="shareable", t_start=base + 5000),
            write_l0=False,
            sync_md=False,
        )
        store.delete_raw("ev_del")

        pre_ep_stats = store.stats()
        pre_ep_total = pre_ep_stats["episodes_total"]
        pre_ep_pending = pre_ep_stats["episodes_pending_curation"]

        # Episodes (1 curated, 1 pending_curation), decisions (1 active, 1 superseded),
        # memories (1 active, 1 deleted), links, and 12 curation_runs.
        with store._tx(True) as conn:
            conn.execute(
                """INSERT INTO episodes
                   (id, title, summary, overview, project, primary_source, t_start, t_end,
                    status, boundary_reason, entities_json, privacy_tier, created_at, updated_at)
                   VALUES ('ep_cur_1', 'Curated', 'Summary', '', 'proj-w4e', 'ai_chat', ?, ?,
                           'curated', 'gap', '[]', 'shareable', ?, ?),
                          ('ep_pend_1', 'Pending', '', '', 'proj-w4e', 'browser', ?, ?,
                           'pending_curation', 'gap', '[]', 'shareable', ?, ?)""",
                (
                    base + 1000,
                    base + 2000,
                    base + 2000,
                    base + 2000,
                    base + 3000,
                    base + 4000,
                    base + 4000,
                    base + 4000,
                ),
            )
            conn.execute(
                """INSERT INTO decisions
                   (id, project, topic, statement, status, authority, confidence,
                    valid_at, privacy_tier, created_at, updated_at)
                   VALUES ('dec_active_1', 'proj-w4e', 'caching', 'Use covering cache',
                           'active', 'owner', 0.95, ?, 'shareable', ?, ?),
                          ('dec_sup_1', 'proj-w4e', 'caching', 'Old uncached approach',
                           'superseded', 'owner', 0.80, ?, 'shareable', ?, ?)""",
                (base + 1000, base + 1000, base + 1000, base + 500, base + 500, base + 500),
            )
            conn.execute(
                """INSERT INTO memories
                   (id, title, body, kind, project, origin, tags_json, privacy_tier,
                    needs_review, deleted, created_at, updated_at)
                   VALUES ('mem_act_1', 'Active Memory', 'Keep stats fast.', 'preference',
                           'proj-w4e', 'manual', '[]', 'shareable', 0, 0, ?, ?),
                          ('mem_del_1', 'Deleted Memory', 'Ignored.', 'fact',
                           'proj-w4e', 'manual', '[]', 'shareable', 0, 1, ?, ?)""",
                (base + 1000, base + 1000, base + 2000, base + 2000),
            )
            conn.execute(
                """INSERT INTO links
                   (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
                   VALUES ('lnk_1', 'ev_ai_sh', 'ev_br_sh', 'same_session', 0.9, 'e', 'm', ?),
                          ('lnk_2', 'ev_br_sh', 'ev_br_red', 'same_session', 0.8, 'e', 'm', ?)""",
                (base + 5000, base + 6000),
            )
            for idx in range(12):
                conn.execute(
                    """INSERT INTO curation_runs
                       (id, curator_agent, episodes_count, decisions_count, memories_count,
                        links_count, notes, created_at)
                       VALUES (?, 'agent-w4e', ?, 1, 1, 2, ?, ?)""",
                    (f"run_{idx:02d}", idx, f"note-{idx}", base + idx * 100),
                )

        # Add managed markdown files
        md_dir = store.markdown.root / "projects"
        md_dir.mkdir(parents=True, exist_ok=True)
        (md_dir / "proj-w4e.md").write_text("# proj-w4e\n", encoding="utf-8")

        # 1. Verify EQP for collapsed raw query hits covering index with ZERO temp B-tree
        with store._tx(False) as conn:
            eqp = "\n".join(
                _eqp_lines(
                    conn,
                    "SELECT source, privacy_tier, COUNT(*) "
                    "FROM raw_events WHERE deleted=0 "
                    "GROUP BY source, privacy_tier",
                )
            )
        assert "COVERING INDEX idx_raw_active_source_health" in eqp, eqp
        assert "TEMP B-TREE" not in eqp, eqp

        # 2. Cold stats(): exact 12-key parity & strictly 1 raw_events SQL query
        orig_compute = HubStore._compute_stats_db
        traced_cold: list[str] = []

        def _tracing_compute(conn: sqlite3.Connection) -> dict[str, Any]:
            conn.set_trace_callback(traced_cold.append)
            try:
                return orig_compute(conn)
            finally:
                conn.set_trace_callback(None)

        store._stats_db_cache = None
        store._stats_blob_cache = None
        store._stats_md_cache = None
        old_fn = store._compute_stats_db
        store._compute_stats_db = _tracing_compute  # type: ignore[method-assign]
        try:
            cold = store.stats()
        finally:
            store._compute_stats_db = old_fn  # type: ignore[method-assign]

        ref = _reference_stats(store)
        assert cold == ref
        assert cold["raw_total"] == 4
        assert cold["raw_agent_visible"] == 3  # shareable (2) + redacted (1), excludes local_only (1)
        assert cold["by_source"] == {"ai_chat": 2, "browser": 2}
        assert cold["episodes_total"] == pre_ep_total + 2
        assert cold["episodes_pending_curation"] == pre_ep_pending + 1
        assert cold["decisions_active"] == 1
        assert cold["memories_total"] == 1
        assert cold["links_total"] >= 2
        assert cold["blob_count"] == 2
        assert cold["blob_bytes"] > 0
        assert cold["markdown_files"] == len(store.markdown.list_files())
        assert len(cold["recent_curation_runs"]) == 10
        assert cold["recent_curation_runs"][0]["id"] == "run_11"

        raw_sql_hits = [s for s in traced_cold if "raw_events" in s]
        assert len(raw_sql_hits) == 1, f"Expected 1 collapsed raw_events query, got: {raw_sql_hits}"

        # 3. Warm stats(): 0 SQL recomputations and exact parity
        compute_calls = 0

        def _fail_if_recomputed(conn: sqlite3.Connection) -> dict[str, Any]:
            nonlocal compute_calls
            compute_calls += 1
            return orig_compute(conn)

        store._compute_stats_db = _fail_if_recomputed  # type: ignore[method-assign]
        try:
            warm = store.stats()
        finally:
            store._compute_stats_db = old_fn  # type: ignore[method-assign]

        assert compute_calls == 0, "Warm store.stats() must hit DB cache without recomputing SQL"
        assert warm == ref


# ===========================================================================
# 2. In-Process Write Invalidation (Disk & In-Memory)
# ===========================================================================


@pytest.mark.parametrize("in_memory", [False, True])
def test_stats_invalidation_all_in_process_write_paths(tmp_path: Path, in_memory: bool) -> None:
    """Every in-process mutation (ingest, privacy tier flip, soft-delete, link insert/delete,
    blob put/delete, markdown file add/remove) invalidates `store.stats()` immediately."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / f"hub_inv_mem_{in_memory}", in_memory=in_memory)) as store:
        s0 = store.stats()
        assert s0["raw_total"] == 0

        # Ingest shareable event
        store.ingest_event(
            _make_ev("e1", source="ai_chat", privacy="shareable", t_start=base + 100),
            write_l0=False,
            sync_md=False,
        )
        s1 = store.stats()
        assert s1["raw_total"] == 1
        assert s1["raw_agent_visible"] == 1
        assert s1["by_source"] == {"ai_chat": 1}

        # Privacy flip shareable -> local_only
        store.update_raw_privacy("e1", "local_only")
        s2 = store.stats()
        assert s2["raw_total"] == 1
        assert s2["raw_agent_visible"] == 0

        # Privacy flip local_only -> redacted (counts in raw_agent_visible because != 'local_only')
        store.update_raw_privacy("e1", "redacted")
        s3 = store.stats()
        assert s3["raw_total"] == 1
        assert s3["raw_agent_visible"] == 1

        # Ingest large blob-backed event
        big_text = "Blob-backed event content for Wave 4E invalidation.\n" * 150
        assert len(big_text) > INLINE_BODY_LIMIT
        store.ingest_event(
            _make_ev("e2", source="browser", privacy="shareable", text=big_text, t_start=base + 200),
            write_l0=False,
            sync_md=False,
        )
        s4 = store.stats()
        assert s4["raw_total"] == 2
        assert s4["raw_agent_visible"] == 2
        assert s4["by_source"] == {"ai_chat": 1, "browser": 1}
        assert s4["blob_count"] == 1
        assert s4["blob_bytes"] == store.blobs.stats()["blob_bytes"]
        assert s4["blob_bytes"] > INLINE_BODY_LIMIT

        # Insert link, then delete link
        with store._tx(True) as conn:
            conn.execute(
                """INSERT INTO links
                   (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
                   VALUES ('lnk_w4e', 'e1', 'e2', 'references', 0.9, 'ev', 'test', ?)""",
                (base + 300,),
            )
        s5 = store.stats()
        assert s5["links_total"] == s4["links_total"] + 1

        with store._tx(True) as conn:
            conn.execute("DELETE FROM links WHERE id='lnk_w4e'")
        s6 = store.stats()
        assert s6["links_total"] == s4["links_total"]

        # Soft-delete raw event
        store.delete_raw("e1")
        s7 = store.stats()
        assert s7["raw_total"] == 1
        assert s7["raw_agent_visible"] == 1
        assert s7["by_source"] == {"browser": 1}

        # Direct blob put & delete
        sha, _ = store.blobs.put_text("direct standalone blob payload")
        s8 = store.stats()
        assert s8["blob_count"] == 2
        assert s8["blob_bytes"] == s4["blob_bytes"] + len(b"direct standalone blob payload")

        assert store.blobs.delete_blob(sha) is True
        s9 = store.stats()
        assert s9["blob_count"] == 1
        assert s9["blob_bytes"] == s4["blob_bytes"]

        # Markdown file add & remove
        md_file = store.markdown.root / "projects" / "demo.md"
        md_file.parent.mkdir(parents=True, exist_ok=True)
        md_file.write_text("# Demo\n", encoding="utf-8")
        s10 = store.stats()
        assert s10["markdown_files"] == len(store.markdown.list_files())
        assert s10["markdown_files"] >= 1

        md_file.unlink()
        s11 = store.stats()
        assert s11["markdown_files"] == len(store.markdown.list_files())
        assert s11["markdown_files"] == s10["markdown_files"] - 1


# ===========================================================================
# 3. Cross-Process External SQLite WAL, External Blobs & Symlink Safety
# ===========================================================================


def test_stats_cross_process_external_wal_and_adversarial_wal_reuse(tmp_path: Path) -> None:
    """External SQLite writes (normal WAL append, post-checkpoint delete, and adversarial
    same-size WAL reuse with pinned `-wal` mtime) invalidate both RW and `read_only=True`
    `HubStore.stats()` caches immediately."""
    base = now_ms() - 400_000
    db_dir = tmp_path / "hub_ext_wal"
    with closing(HubStore(db_dir)) as rw_store:
        rw_store.ingest_event(
            _make_ev("seed_1", source="ai_chat", t_start=base + 100),
            write_l0=False,
            sync_md=False,
        )
        rw_store.ingest_event(
            _make_ev("seed_2", source="browser", t_start=base + 200),
            write_l0=False,
            sync_md=False,
        )

        with closing(HubStore(db_dir, read_only=True)) as ro_store:
            # Prime both caches
            assert rw_store.stats()["raw_total"] == 2
            assert ro_store.stats()["raw_total"] == 2

            # Keep a reader open so WAL stays active across commits (simulating live daemon)
            keeper = sqlite3.connect(str(rw_store.db_path), isolation_level=None)
            try:
                keeper.execute("SELECT 1").fetchone()

                # 1. External WAL insert into raw_events + links
                ext = sqlite3.connect(str(rw_store.db_path), isolation_level=None)
                try:
                    ext.execute("BEGIN IMMEDIATE")
                    _bulk_insert_raw_rows(
                        ext,
                        [
                            _bulk_raw_tuple(
                                "ext_1",
                                source="notes.manual",
                                kind="note",
                                ts=base + 300,
                                title="Ext",
                                body="External WAL insert.",
                            )
                        ],
                    )
                    ext.execute(
                        """INSERT INTO links
                           (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
                           VALUES ('ext_lnk_1', 'seed_1', 'ext_1', 'related', 0.8, '', 'ext', ?)""",
                        (base + 300,),
                    )
                    ext.commit()
                finally:
                    ext.close()

                s_rw1 = rw_store.stats()
                s_ro1 = ro_store.stats()
                assert s_rw1["raw_total"] == 3
                assert s_ro1["raw_total"] == 3
                assert s_rw1["by_source"]["notes.manual"] == 1
                assert s_rw1["links_total"] == s_ro1["links_total"] >= 1

                # 2. Pre-size WAL via multi-row write + passive checkpoint + frame 0 write,
                #    prime caches, then append frame 1 into SAME-size WAL AND pin `-wal` mtime!
                ext2 = sqlite3.connect(str(rw_store.db_path), isolation_level=None)
                try:
                    ext2.execute("BEGIN IMMEDIATE")
                    _bulk_insert_raw_rows(
                        ext2,
                        [
                            _bulk_raw_tuple(
                                f"pad_{i}",
                                source="browser",
                                kind="page_read",
                                ts=base + 1000 + i,
                                title=f"Pad {i}",
                                body="Padding payload " * 30,
                            )
                            for i in range(12)
                        ],
                    )
                    ext2.commit()
                    ext2.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    ext2.execute("BEGIN IMMEDIATE")
                    ext2.execute("UPDATE raw_events SET deleted=1 WHERE id='pad_0'")
                    ext2.commit()
                finally:
                    ext2.close()

                pre_rw = rw_store.stats()
                pre_ro = ro_store.stats()
                assert pre_rw["raw_total"] == pre_ro["raw_total"] == 14

                wal_path = Path(f"{rw_store.db_path}-wal")
                wal_stat_before = os.stat(wal_path) if wal_path.exists() else None

                ext3 = sqlite3.connect(str(rw_store.db_path), isolation_level=None)
                try:
                    ext3.execute("BEGIN IMMEDIATE")
                    ext3.execute("UPDATE raw_events SET deleted=1 WHERE id='pad_1'")
                    ext3.commit()
                finally:
                    ext3.close()

                # Adversarially pin `-wal` mtime back to pre-write nanosecond if WAL exists
                if wal_stat_before is not None and wal_path.exists():
                    os.utime(wal_path, ns=(wal_stat_before.st_atime_ns, wal_stat_before.st_mtime_ns))

                post_rw = rw_store.stats()
                post_ro = ro_store.stats()
                assert post_rw["raw_total"] == 13
                assert post_ro["raw_total"] == 13
            finally:
                keeper.close()


def test_stats_external_blob_add_remove_utime_pin_symlink_and_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External blob file add/remove (incl. `os.utime` pin-back), symlink root/bucket guards,
    per-bucket incremental rescan, and TTL full-reconcile for abnormal in-place edits."""
    with closing(HubStore(tmp_path / "hub_ext_blobs")) as store:
        # Seed 2 blobs in distinct buckets
        d1 = "aa" + "1" * 62
        d2 = "bb" + "2" * 62
        p1 = store.blobs.root / "aa" / f"{d1}.txt"
        p2 = store.blobs.root / "bb" / f"{d2}.txt"
        p1.parent.mkdir(parents=True, exist_ok=True)
        p2.parent.mkdir(parents=True, exist_ok=True)
        p1.write_bytes(b"alpha-12345")
        p2.write_bytes(b"beta-1234567890")

        s0 = store.stats()
        assert s0["blob_count"] == 2
        assert s0["blob_bytes"] == len(b"alpha-12345") + len(b"beta-1234567890")

        # Warm hit scans only root bucket dirs, NOT individual bucket contents
        orig_scandir = os.scandir
        scanned_paths: list[str] = []

        def _spy_scandir(path: Any = "."):
            scanned_paths.append(str(path))
            return orig_scandir(path)

        monkeypatch.setattr(os, "scandir", _spy_scandir)
        s_warm = store.stats()
        assert s_warm["blob_count"] == 2
        assert not any(p.endswith("/aa") or p.endswith("/bb") for p in scanned_paths), scanned_paths

        # External add into bucket `bb` ONLY rescans bucket `bb` (not `aa`), even with mtime pinned!
        scanned_paths.clear()
        bb_st_before = os.lstat(p2.parent)
        d3 = "bb" + "3" * 62
        p3 = p2.parent / f"{d3}.txt"
        p3.write_bytes(b"gamma-99")
        os.utime(p2.parent, ns=(bb_st_before.st_atime_ns, bb_st_before.st_mtime_ns))

        s_add = store.stats()
        assert s_add["blob_count"] == 3
        assert s_add["blob_bytes"] == s0["blob_bytes"] + len(b"gamma-99")
        assert any(p.endswith("/bb") for p in scanned_paths), scanned_paths
        assert not any(p.endswith("/aa") for p in scanned_paths), scanned_paths

        # External remove of file + entire bucket
        p3.unlink()
        s_rem = store.stats()
        assert s_rem["blob_count"] == 2
        assert s_rem["blob_bytes"] == s0["blob_bytes"]

        # Abnormal external in-place edit of existing `.txt` file reconciles on TTL expiry
        monkeypatch.setattr(os, "scandir", orig_scandir)
        p1.write_bytes(b"alpha-expanded-payload-bytes")
        monkeypatch.setattr(store, "_STATS_FS_FULL_RECONCILE_TTL_S", 0.0)
        s_ttl = store.stats()
        assert s_ttl["blob_count"] == 2
        assert s_ttl["blob_bytes"] == len(b"alpha-expanded-payload-bytes") + len(b"beta-1234567890")
        monkeypatch.setattr(store, "_STATS_FS_FULL_RECONCILE_TTL_S", 60.0)

        # Symlinked bucket is skipped (matches BlobStore.stats())
        outside = tmp_path / "outside_bucket"
        outside.mkdir()
        (outside / ("cc" + "4" * 62 + ".txt")).write_bytes(b"secret-outside")
        (store.blobs.root / "cc").symlink_to(outside)
        s_sym_bucket = store.stats()
        assert s_sym_bucket["blob_count"] == 2
        assert s_sym_bucket["blob_bytes"] == store.blobs.stats()["blob_bytes"]

        # Symlinked root fails closed with ValueError (never masked by cached stats!)
        real_blobs = store.blobs.root
        moved = tmp_path / "real_blobs_moved"
        real_blobs.rename(moved)
        real_blobs.symlink_to(moved)
        with pytest.raises(ValueError, match="Symlinked blob store root"):
            store.stats()
        assert store._stats_blob_cache is None


# ===========================================================================
# 4. Defensive Copy Isolation, Batch/Snapshot Semantics, Concurrency & Mocks
# ===========================================================================


def test_stats_defensive_copy_isolation(tmp_path: Path) -> None:
    """Mutating returned `stats()` containers (`by_source`, `recent_curation_runs`, top-level)
    MUST NOT poison subsequent cached `stats()` calls."""
    base = now_ms() - 100_000
    with closing(HubStore(tmp_path / "hub_defcopy")) as store:
        store.ingest_event(
            _make_ev("dc_1", source="ai_chat", t_start=base + 100),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            conn.execute(
                """INSERT INTO curation_runs
                   (id, curator_agent, episodes_count, decisions_count, memories_count,
                    links_count, notes, created_at)
                   VALUES ('run_dc', 'agent', 1, 0, 0, 0, 'original-note', ?)""",
                (base + 200,),
            )

        first = store.stats()
        first["raw_total"] = 999_999
        first["by_source"]["poisoned"] = 42
        first["by_source"]["ai_chat"] = -1
        first["recent_curation_runs"][0]["notes"] = "poisoned-note"
        first["recent_curation_runs"].append({"id": "injected"})

        second = store.stats()
        assert second["raw_total"] == 1
        assert second["by_source"] == {"ai_chat": 1}
        assert len(second["recent_curation_runs"]) == 1
        assert second["recent_curation_runs"][0]["notes"] == "original-note"


@pytest.mark.parametrize("in_memory", [False, True])
def test_stats_write_batch_rollback_and_read_snapshot_isolation(
    tmp_path: Path, in_memory: bool
) -> None:
    """Uncommitted `write_batch()` mutations that roll back MUST NOT poison the stats cache,
    and `read_snapshot()` MUST preserve snapshot isolation without poisoning post-snapshot stats."""
    base = now_ms() - 100_000
    with closing(HubStore(tmp_path / f"hub_tx_iso_{in_memory}", in_memory=in_memory)) as store:
        store.ingest_event(
            _make_ev("iso_1", source="ai_chat", t_start=base + 100),
            write_l0=False,
            sync_md=False,
        )
        assert store.stats()["raw_total"] == 1

        # Rollback inside batch_write()
        with pytest.raises(RuntimeError, match="force rollback"), store.batch_write():
            store.ingest_event(
                _make_ev("iso_rollback", source="browser", t_start=base + 200),
                write_l0=False,
                sync_md=False,
            )
            in_batch = store.stats()
            assert in_batch["raw_total"] == 2
            raise RuntimeError("force rollback")

        # Post-rollback stats MUST reflect exact committed count (1), never cached 2!
        post_rb = store.stats()
        assert post_rb["raw_total"] == 1
        assert post_rb["by_source"] == {"ai_chat": 1}

        # read_snapshot() on disk: concurrent external write while snapshot is open
        if not in_memory:
            with store.read_snapshot():
                snap1 = store.stats()
                assert snap1["raw_total"] == 1
                ext = sqlite3.connect(str(store.db_path), isolation_level=None)
                try:
                    ext.execute("BEGIN IMMEDIATE")
                    _bulk_insert_raw_rows(
                        ext,
                        [
                            _bulk_raw_tuple(
                                "iso_ext",
                                source="browser",
                                kind="page_read",
                                ts=base + 300,
                                title="Ext",
                                body="Concurrent write during read_snapshot.",
                            )
                        ],
                    )
                    ext.commit()
                finally:
                    ext.close()
                # Snapshot still sees 1 and does not poison cache with 1 under new token
                snap2 = store.stats()
                assert snap2["raw_total"] == 1
            # Outside read_snapshot(), sees 2 immediately!
            after_snap = store.stats()
            assert after_snap["raw_total"] == 2


def test_stats_monkeypatched_blobs_and_markdown_fallback(tmp_path: Path) -> None:
    """Instance-monkeypatched `store.blobs.stats` or `store.markdown.list_files` are honored."""
    with closing(HubStore(tmp_path / "hub_mock_fb")) as store:
        store.blobs.stats = lambda: {"blob_count": 77, "blob_bytes": 8888}  # type: ignore[method-assign]
        store.markdown.list_files = lambda: [{"path": "a.md"}, {"path": "b.md"}]  # type: ignore[method-assign]
        st = store.stats()
        assert st["blob_count"] == 77
        assert st["blob_bytes"] == 8888
        assert st["markdown_files"] == 2


def test_stats_concurrent_readers_and_writers_consistency(tmp_path: Path) -> None:
    """Multi-threaded concurrent `stats()` readers + `ingest_event()`/`put_text()` writers
    never raise and converge to exact uncached reference parity."""
    base = now_ms() - 100_000
    with closing(HubStore(tmp_path / "hub_threads")) as store:
        errors: list[BaseException] = []
        stop = threading.Event()

        def _writer(tid: int) -> None:
            try:
                for i in range(15):
                    store.ingest_event(
                        _make_ev(
                            f"thr_{tid}_{i}",
                            source="ai_chat" if tid == 0 else "browser",
                            text=(
                                f"Blob content {tid}-{i} " * 250
                                if (i % 5 == 0)
                                else f"Small content {tid}-{i}"
                            ),
                            t_start=base + tid * 1000 + i,
                        ),
                        write_l0=False,
                        sync_md=False,
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def _reader() -> None:
            try:
                while not stop.is_set():
                    s = store.stats()
                    assert s["raw_total"] >= s["raw_agent_visible"] >= 0
                    assert sum(s["by_source"].values()) == s["raw_total"]
                    assert s["blob_count"] >= 0 and s["blob_bytes"] >= 0
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        readers = [threading.Thread(target=_reader) for _ in range(3)]
        writers = [threading.Thread(target=_writer, args=(t,)) for t in range(2)]
        for r in readers:
            r.start()
        for w in writers:
            w.start()
        for w in writers:
            w.join()
        stop.set()
        for r in readers:
            r.join()

        assert not errors, errors
        final = store.stats()
        ref = _reference_stats(store)
        assert final == ref
        assert final["raw_total"] == 30
        assert final["blob_count"] == 6


# ===========================================================================
# 5. Wave 4C `#830` Follow-up: `ai_chat` Split MIN/MAX Scalar Subqueries
# ===========================================================================


def test_bounded_eligible_raw_count_ai_chat_split_minmax_covering_eqp_and_parity(
    tmp_path: Path,
) -> None:
    """`_bounded_eligible_raw_count` MUST use two scalar subqueries for `ai_chat` `MIN/MAX(t_start)`
    so SQLite executes two O(log N) covering-index endpoint seeks on `idx_raw_source_time`
    instead of scanning all `ai_chat` entries."""
    base = now_ms() - 5_000_000
    with closing(HubStore(tmp_path / "hub_ai_minmax")) as store:
        # 2,400 ai_chat rows: 1/6 real prose (~400), 5/6 mechanical tool traces (~2,000)
        rows = []
        for i in range(2400):
            ts = base + i * 1000
            if i % 6 == 0:
                rows.append(
                    _bulk_raw_tuple(
                        f"ai_p_{i:04d}",
                        source="ai_chat",
                        kind="chat_turn",
                        ts=ts,
                        title=f"Design note {i}",
                        body=f"Substantive engineering discussion {i} on SQLite index endpoints.",
                    )
                )
            else:
                rows.append(
                    _bulk_raw_tuple(
                        f"ai_t_{i:04d}",
                        source="ai_chat",
                        kind="tool_call",
                        ts=ts,
                        title="Tool",
                        body=f"[tool_call: exec] mechanical trace {i}",
                        curation_tier="tool_trace",
                    )
                )
        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, rows)

        # 1. Verify EXPLAIN QUERY PLAN for the split scalar subquery
        split_sql = (
            "SELECT "
            "(SELECT MIN(t_start) FROM raw_events WHERE source='ai_chat'), "
            "(SELECT MAX(t_start) FROM raw_events WHERE source='ai_chat')"
        )
        with store._tx(False) as conn:
            eqp = _eqp_lines(conn, split_sql)
            joined = "\n".join(eqp)
            assert "SCALAR SUBQUERY 1" in joined, eqp
            assert "SCALAR SUBQUERY 2" in joined, eqp
            assert joined.count("COVERING INDEX idx_raw_source_time") == 2, eqp

            # Exact parity vs combined MIN/MAX
            orig_bounds = tuple(
                conn.execute(
                    "SELECT MIN(t_start), MAX(t_start) FROM raw_events WHERE source='ai_chat'"
                ).fetchone()
            )
            split_bounds = tuple(conn.execute(split_sql).fetchone())
            assert split_bounds == orig_bounds == (base, base + 2399 * 1000)

            # 2. Trace actual SQL executed inside `_bounded_eligible_raw_count`
            executed: list[str] = []
            conn.set_trace_callback(executed.append)
            try:
                t0 = time.perf_counter()
                est = store._bounded_eligible_raw_count(
                    conn, raw_cap=1000, at_ms=base + 9_999_999
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
            finally:
                conn.set_trace_callback(None)

        assert 250 <= est <= 600, f"Unexpected non-mechanical ai_chat estimate: {est}"
        assert elapsed_ms < 200.0, f"Stratified ai_chat count too slow: {elapsed_ms:.1f}ms"
        assert any(
            "(SELECT MIN(t_start) FROM raw_events WHERE source='ai_chat')" in sql
            and "(SELECT MAX(t_start) FROM raw_events WHERE source='ai_chat')" in sql
            for sql in executed
        ), f"Expected split scalar MIN/MAX subquery in trace, got: {executed}"
        assert not any(
            "SELECT MIN(t_start), MAX(t_start) FROM raw_events" in sql for sql in executed
        ), f"Legacy combined MIN/MAX query must not execute: {executed}"


def test_bounded_eligible_raw_count_ai_chat_minmax_edge_cases(tmp_path: Path) -> None:
    """Verify single-timestamp (`min_t == max_t`) and all-mechanical large `ai_chat` corpora."""
    ts = now_ms() - 100_000
    with closing(HubStore(tmp_path / "hub_ai_edges")) as store:
        # 2,100 all-mechanical ai_chat rows sharing the exact same timestamp
        rows = [
            _bulk_raw_tuple(
                f"same_ts_{i:04d}",
                source="ai_chat",
                kind="tool_call",
                ts=ts,
                title="Tool",
                body=f"[tool_call: run] noise {i}",
                curation_tier="tool_trace",
            )
            for i in range(2100)
        ]
        with store._tx(True) as conn:
            _bulk_insert_raw_rows(conn, rows)
        with store._tx(False) as conn:
            est = store._bounded_eligible_raw_count(conn, raw_cap=1000, at_ms=ts + 10_000)
        assert est == 0


def test_zero_schema_migration_changes_and_startup_fast_path(tmp_path: Path) -> None:
    """Freshly initialized store has `is_schema_current() == True` and reopens via zero-write fast path."""
    db_dir = tmp_path / "hub_schema_guard"
    with closing(HubStore(db_dir)) as store:
        assert store.is_schema_current() is True
    with closing(HubStore(db_dir)) as reopened:
        assert reopened.is_schema_current() is True
        assert reopened._startup_write_skipped is True
        assert reopened.stats()["raw_total"] == 0
