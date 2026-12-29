"""Refresh project headers on the first FTS segment. Preserve every subsequent passage."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from .blob_store import BlobStore, chunk_text
from .evidence_visibility import blob_store_for_conn, has_raw_blob_col, resolve_raw_body
from .tokenizer import index_tokens

_ALLOWED_FTS_TABLES: frozenset[str] = frozenset({"raw_fts", "raw_chunks_fts"})
# Small-DB ceiling for legacy untracked FTS recovery inside a caller's write transaction.
# Above this row count, `_headers` never executes an unindexed `SCAN {table}` fallback
# (on 361k-row live hubs that holds SQLite's exclusive `BEGIN IMMEDIATE` lock for ~6.1 s
# whenever an intentionally unindexed event — e.g. pruned `tool_trace` — is touched).
_LEGACY_SCAN_ROW_LIMIT: int = 2_000


def current_anchors(anchors: Any, project: str | None) -> list[str]:
    values = (
        [a for a in anchors if isinstance(a, str) and not a.startswith("project:")]
        if isinstance(anchors, list)
        else []
    )
    if project:
        values.append(f"project:{project}")
    return values


def _docsize_table(conn: sqlite3.Connection, table: str) -> str | None:
    """Return FTS5's compact `{table}_docsize` shadow table name when present."""
    shadow = f"{table}_docsize"
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (shadow,),
    ).fetchone()
    return shadow if row is not None else None


def _has_untracked_boundary_rows(
    conn: sqlite3.Connection,
    table: str,
    docsize_tbl: str,
) -> bool:
    """O(1) boundary check (oldest + newest FTS rowid) against `raw_fts_rowids`.

    Used on hybrid databases where `raw_fts_rowids` is large (e.g. hundreds of thousands of
    `raw_fts` entries) while `table` (e.g. `raw_chunks_fts`) is small (`<= _LEGACY_SCAN_ROW_LIMIT`).
    Avoids scanning `raw_fts_rowids` by non-leading column `tbl` while still detecting untracked
    or partially migrated tables via two O(log N) PK seeks.
    """
    return (
        conn.execute(
            f"""SELECT 1
                FROM (
                    SELECT MIN(id) AS rid FROM {docsize_tbl}
                    UNION
                    SELECT MAX(id) AS rid FROM {docsize_tbl}
                ) b
                CROSS JOIN {table} f ON f.rowid = b.rid
                WHERE NOT EXISTS (
                    SELECT 1 FROM raw_fts_rowids t
                    WHERE t.raw_id = f.raw_id AND t.tbl = ? AND t.fts_rowid = f.rowid
                )
                LIMIT 1""",
            (table,),
        ).fetchone()
        is not None
    )


def _headers(conn: sqlite3.Connection, keys: list[str], table: str) -> dict[str, int]:
    """Resolve the first tracked FTS row ID per event without full-table FTS scans on large hubs.

    Tracking just the header would strand deep hits when the user deletes it.
    A recycled FTS row ID must never update a different event.
    """
    if table not in _ALLOWED_FTS_TABLES:
        raise ValueError(f"Unsupported FTS table: {table!r}")
    unique_keys = sorted(set(keys))
    if not unique_keys:
        return {}
    tracked: dict[str, int] = {}
    stale_keys: list[str] = []
    for raw_id, min_rowid in conn.execute(
        f"""SELECT t.raw_id,
                   MIN(CASE WHEN f.rowid IS NOT NULL THEN t.fts_rowid END)
            FROM json_each(?) x
            CROSS JOIN raw_fts_rowids t
            LEFT JOIN {table} f ON f.rowid=t.fts_rowid AND f.raw_id=t.raw_id
            WHERE t.raw_id=x.value AND t.tbl=?
            GROUP BY t.raw_id""",
        (json.dumps(unique_keys), table),
    ):
        if min_rowid is not None:
            tracked[str(raw_id)] = int(min_rowid)
        else:
            stale_keys.append(str(raw_id))
    missing = [k for k in unique_keys if k not in tracked]
    if not missing:
        return tracked

    missing_batch = json.dumps(missing)
    # Delete ONLY genuinely stale/recycled tracker rows (zero writes for cleanly unindexed events).
    if stale_keys:
        conn.execute(
            """DELETE FROM raw_fts_rowids
               WHERE tbl=? AND raw_id IN (SELECT value FROM json_each(?))""",
            (table, json.dumps(stale_keys)),
        )

    docsize_tbl = _docsize_table(conn, table)
    probe_tbl = docsize_tbl or table
    # O(1) bounded size check: never run unindexed FTS5 scans on large tables under a write lock.
    if (
        conn.execute(
            f"SELECT 1 FROM {probe_tbl} LIMIT 1 OFFSET ?",
            (_LEGACY_SCAN_ROW_LIMIT,),
        ).fetchone()
        is not None
    ):
        return tracked
    if conn.execute(f"SELECT 1 FROM {probe_tbl} LIMIT 1").fetchone() is None:
        return tracked

    # Small table (`1.._LEGACY_SCAN_ROW_LIMIT` rows): recover legacy untracked items cleanly while
    # skipping FTS reads whenever tracking is already complete.
    recovered = False
    if docsize_tbl is not None:
        map_is_large = (
            conn.execute(
                "SELECT 1 FROM raw_fts_rowids LIMIT 1 OFFSET ?",
                (_LEGACY_SCAN_ROW_LIMIT,),
            ).fetchone()
            is not None
        )
        if not map_is_large:
            # Exact set difference (`docsize EXCEPT raw_fts_rowids`) cannot be fooled by orphan
            # `raw_fts_rowids` entries and resolves only exact untracked FTS rowids via PK seek.
            untracked_rowids = [
                int(r[0])
                for r in conn.execute(
                    f"""SELECT id FROM {docsize_tbl}
                        EXCEPT
                        SELECT fts_rowid FROM raw_fts_rowids WHERE tbl=?""",
                    (table,),
                ).fetchall()
            ]
            if not untracked_rowids:
                return tracked
            cur = conn.execute(
                f"""INSERT OR IGNORE INTO raw_fts_rowids(raw_id, tbl, fts_rowid)
                    SELECT f.raw_id, ?, f.rowid
                    FROM json_each(?) u
                    CROSS JOIN {table} f ON f.rowid = u.value
                    WHERE f.raw_id IN (SELECT value FROM json_each(?))""",
                (table, json.dumps(untracked_rowids), missing_batch),
            )
            recovered = cur.rowcount != 0
        else:
            # Hybrid DB: large `raw_fts_rowids`, small `table` (e.g. small `raw_chunks_fts`).
            if not stale_keys and not _has_untracked_boundary_rows(conn, table, docsize_tbl):
                return tracked
            cur = conn.execute(
                f"""INSERT OR IGNORE INTO raw_fts_rowids(raw_id, tbl, fts_rowid)
                    SELECT f.raw_id, ?, f.rowid FROM {table} f
                    WHERE f.raw_id IN (SELECT value FROM json_each(?))""",
                (table, missing_batch),
            )
            recovered = cur.rowcount != 0
    else:
        cur = conn.execute(
            f"""INSERT OR IGNORE INTO raw_fts_rowids(raw_id, tbl, fts_rowid)
                SELECT f.raw_id, ?, f.rowid FROM {table} f
                WHERE f.raw_id IN (SELECT value FROM json_each(?))""",
            (table, missing_batch),
        )
        recovered = cur.rowcount != 0

    if recovered:
        tracked.update(
            (str(r[0]), int(r[1]))
            for r in conn.execute(
                """SELECT t.raw_id, MIN(t.fts_rowid) FROM json_each(?) x
                   CROSS JOIN raw_fts_rowids t
                   WHERE t.raw_id=x.value AND t.tbl=?
                   GROUP BY t.raw_id""",
                (missing_batch, table),
            )
        )
    return tracked


def refresh_headers(
    conn: sqlite3.Connection,
    changed: Iterable[str],
    *,
    chunks: bool,
    blobs: BlobStore | None = None,
) -> None:
    """Update derivatives under the caller's transaction, resolving L0.5 blobs when available."""
    keys = sorted(set(changed))
    if not keys:
        return
    has_blob = has_raw_blob_col(conn)
    long_expr = (
        "(r.body_blob_sha256 IS NOT NULL AND r.privacy_tier != 'local_only')"
        if (chunks and has_blob)
        else "0"
    )
    active_rows = conn.execute(
        f"""SELECT r.id, {long_expr}
            FROM json_each(?) x
            CROSS JOIN raw_events r ON r.id = x.value
            WHERE r.deleted = 0""",
        (json.dumps(keys),),
    ).fetchall()
    if not active_rows:
        return
    active_keys = [str(r[0]) for r in active_rows]
    long_keys = [str(r[0]) for r in active_rows if r[1]]

    heads = _headers(conn, active_keys, "raw_fts")
    long_heads = _headers(conn, long_keys, "raw_chunks_fts") if long_keys else {}
    update_keys = sorted(heads.keys() | long_heads.keys())
    if not update_keys:
        return

    eff_blobs = blobs if blobs is not None else blob_store_for_conn(conn)
    blob_col = ", r.body_blob_sha256" if has_blob else ""
    # The anchor relation is a set. Its index sorts and deduplicates values,
    # which changes phrase positions. Match replay's stable serialized order.
    anchor_sql = "(SELECT json_group_array(anchor) FROM event_anchors WHERE event_id = r.id)"
    if any(col[1] == "event_json" for col in conn.execute("PRAGMA table_info(raw_events)")):
        anchor_sql = f"COALESCE(json_extract(r.event_json, '$.anchors'), {anchor_sql})"
    rows = conn.execute(
        f"""SELECT r.id, r.title, r.body_text, r.project,
                   {anchor_sql} AS anchors{blob_col}
            FROM json_each(?) x
            CROSS JOIN raw_events r ON r.id = x.value
            WHERE r.deleted = 0""",
        (json.dumps(update_keys),),
    )
    for row in rows:
        key = str(row[0])
        title = str(row[1] or "")
        body_text = row[2]
        project = str(row[3] or "")
        anchors_raw = row[4]
        blob_sha = row[5] if has_blob else None
        full_body = resolve_raw_body(body_text, blob_sha, eff_blobs) or ""
        first = (chunk_text(full_body, max_chunks=1) or [""])[0]
        if key in heads:
            anchors_list = current_anchors(json.loads(anchors_raw or "[]"), project)
            terms = index_tokens("\n".join([title, project, " ".join(anchors_list), first]))
            conn.execute(
                "UPDATE raw_fts SET tokens=? WHERE rowid=? AND raw_id=?",
                (terms, heads[key], key),
            )
        if key in long_heads:
            terms = index_tokens("\n".join([title, project, first]))
            conn.execute(
                "UPDATE raw_chunks_fts SET tokens=? WHERE rowid=? AND raw_id=?",
                (terms, long_heads[key], key),
            )
