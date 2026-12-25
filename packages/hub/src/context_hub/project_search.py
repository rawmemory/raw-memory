"""Refresh project headers on the first FTS segment. Preserve every subsequent passage."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import Any

from .blob_store import BlobStore, chunk_text
from .evidence_visibility import blob_store_for_conn, has_raw_blob_col, resolve_raw_body
from .tokenizer import index_tokens


def current_anchors(anchors: Any, project: str | None) -> list[str]:
    values = (
        [a for a in anchors if isinstance(a, str) and not a.startswith("project:")]
        if isinstance(anchors, list)
        else []
    )
    if project:
        values.append(f"project:{project}")
    return values


def _headers(conn: sqlite3.Connection, keys: list[str], table: str) -> dict[str, int]:
    """Restore all row IDs of a legacy item together, with at most one scan per table.

    Tracking just the header would strand deep hits when the user deletes it.
    A recycled FTS row ID must never update a different event.
    """
    if not keys:
        return {}
    tracked = {
        r[0]: int(r[1])
        for r in conn.execute(
            f"""SELECT t.raw_id, MIN(t.fts_rowid) FROM json_each(?) x
                 CROSS JOIN raw_fts_rowids t CROSS JOIN {table} f
                 WHERE t.raw_id=x.value AND t.tbl=? AND f.rowid=t.fts_rowid AND f.raw_id=t.raw_id
                 GROUP BY t.raw_id""",
            (json.dumps(keys), table),
        )
    }
    missing = set(keys) - tracked.keys()
    if missing:
        # Older builds and bulk imports did not keep the auxiliary map.
        batch = json.dumps(sorted(missing))
        conn.execute(
            """DELETE FROM raw_fts_rowids WHERE tbl=? AND raw_id IN (SELECT value FROM json_each(?))""",
            (table, batch),
        )
        conn.execute(
            f"""INSERT OR IGNORE INTO raw_fts_rowids(raw_id,tbl,fts_rowid)
                SELECT f.raw_id,?,f.rowid FROM {table} f
                WHERE f.raw_id IN (SELECT value FROM json_each(?))""",
            (table, batch),
        )
        tracked.update(
            (r[0], int(r[1]))
            for r in conn.execute(
                """SELECT t.raw_id,MIN(t.fts_rowid) FROM json_each(?) x CROSS JOIN raw_fts_rowids t
               WHERE t.raw_id=x.value AND t.tbl=? GROUP BY t.raw_id""",
                (batch, table),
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
    eff_blobs = blobs if blobs is not None else blob_store_for_conn(conn)
    has_blob = has_raw_blob_col(conn)
    heads = _headers(conn, keys, "raw_fts")
    long_keys = (
        [
            r[0]
            for r in conn.execute(
                """SELECT r.id FROM json_each(?) x CROSS JOIN raw_events r WHERE r.id=x.value
           AND r.body_blob_sha256 IS NOT NULL AND r.privacy_tier!='local_only'""",
                (json.dumps(keys),),
            )
        ]
        if (chunks and has_blob)
        else []
    )
    long_heads = _headers(conn, long_keys, "raw_chunks_fts")
    blob_col = ",r.body_blob_sha256" if has_blob else ""
    rows = conn.execute(
        f"""SELECT r.id,r.title,r.body_text{blob_col},r.project,
           (SELECT json_group_array(anchor) FROM event_anchors WHERE event_id=r.id) AS anchors
           FROM json_each(?) x CROSS JOIN raw_events r WHERE r.id=x.value AND r.deleted=0""",
        (json.dumps(keys),),
    )
    for row in rows:
        key = row["id"]
        blob_sha = row["body_blob_sha256"] if has_blob else None
        full_body = resolve_raw_body(row["body_text"], blob_sha, eff_blobs) or ""
        first = (chunk_text(full_body, max_chunks=1) or [""])[0]
        title = row["title"] or ""
        project = row["project"] or ""
        if key in heads:
            terms = index_tokens(
                "\n".join([title, project, " ".join(json.loads(row["anchors"])), first])
            )
            conn.execute(
                "UPDATE raw_fts SET tokens=? WHERE rowid=? AND raw_id=?", (terms, heads[key], key)
            )
        if key in long_heads:
            terms = index_tokens("\n".join([title, project, first]))
            conn.execute(
                "UPDATE raw_chunks_fts SET tokens=? WHERE rowid=? AND raw_id=?",
                (terms, long_heads[key], key),
            )
