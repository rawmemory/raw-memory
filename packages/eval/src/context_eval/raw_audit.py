"""Raw Data Integrity & Agent Consumption Readiness Gate for Raw Memory.

Verifies BEFORE memory curation that real raw data is trustworthy, noise-free,
privacy-bounded, and genuinely consumable by Agents via Raw Memory's retrieval APIs.
Never prints or emits private user text — reports aggregate metrics and pass/fail gates only.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pydantic import BaseModel, Field

from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.models import now_ms
from context_hub.store import HubStore

_LEAKED_ENVELOPE_PREFIXES = (
    "<USER_REQUEST>",
    "<ADDITIONAL_METADATA>",
    "<CONTEXT_SUMMARY>",
    "<SYSTEM_MESSAGE>",
    "<context_hub_memory>",
    "<context_pack>",
    "<memory_index>",
    "<heartbeat>",
    "<task-notification>",
    "<external_codex_apps_open_page>",
    "<in-app-browser-context>",
)

# Exact partial-index predicate for `idx_raw_active_empty_content` in `context_hub.store`.
_RAW_EMPTY_CONTENT_PRED_SQL = (
    "deleted = 0 AND LENGTH(TRIM(COALESCE(title, ''))) = 0 "
    "AND LENGTH(TRIM(COALESCE(body_text, ''))) = 0"
)

# When `raw_fts_rowids` is empty or out of sync on a small DB, fall back to direct SQL
# against `raw_fts` / `raw_chunks_fts` (without loading full ID sets into Python).
_FTS_SMALL_DB_FALLBACK_LIMIT = 2_000

# Bounded streaming IO constants for L0 `raw/*.jsonl` audit scanning.
_RAW_LOG_CHUNK_BYTES = 262_144  # 256 KiB fixed read buffer -> O(1) RAM
_MAX_RAW_LOG_LINE_BYTES = 16 * 1024 * 1024  # 16 MiB per-line hard guard


class GateCheck(BaseModel):
    name: str
    passed: bool
    value: Any
    target: str
    detail: str = ""


class RawAuditReport(BaseModel):
    data_dir: str
    audited_at_ms: int
    ready_for_curation: bool
    checks: list[GateCheck] = Field(default_factory=list)
    storage: dict[str, Any] = Field(default_factory=dict)
    signal_hygiene: dict[str, Any] = Field(default_factory=dict)
    privacy: dict[str, Any] = Field(default_factory=dict)
    consumption: dict[str, Any] = Field(default_factory=dict)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        is not None
    )


def _get_table_indexes(conn: sqlite3.Connection, table: str) -> set[str]:
    escaped = table.replace('"', '""')
    return {str(r[1]) for r in conn.execute(f'PRAGMA index_list("{escaped}")').fetchall()}


def _query_raw_storage_breakdowns(
    conn: sqlite3.Connection,
    raw_indexes: set[str],
) -> tuple[int, dict[str, int], dict[str, int], dict[str, int]]:
    """Return `(total_raw, by_source, by_connector, privacy_tiers)` using covering indexes.

    Avoids fetching the 9+ GB `raw_events` heap for `GROUP BY connector` by partitioning
    across covering `idx_raw_coverage` (`WHERE deleted=0 AND source!='voice'`) plus the
    small `source='voice'` slice. Falls back cleanly on unmigrated schemas.
    """
    rows: list[tuple[Any, Any, Any, Any]] | None = None
    if "idx_raw_coverage" in raw_indexes:
        try:
            cov_rows = conn.execute(
                "SELECT source, connector, privacy_tier, COUNT(*) "
                "FROM raw_events INDEXED BY idx_raw_coverage "
                "WHERE deleted = 0 AND source != 'voice' "
                "GROUP BY source, connector, privacy_tier"
            ).fetchall()
            voice_rows = conn.execute(
                "SELECT source, connector, privacy_tier, COUNT(*) "
                "FROM raw_events "
                "WHERE deleted = 0 AND source = 'voice' "
                "GROUP BY source, connector, privacy_tier"
            ).fetchall()
            rows = [(r[0], r[1], r[2], r[3]) for r in cov_rows] + [
                (r[0], r[1], r[2], r[3]) for r in voice_rows
            ]
        except sqlite3.OperationalError:
            rows = None

    if rows is None:
        if "idx_raw_active_source_health" in raw_indexes:
            try:
                src_priv_rows = conn.execute(
                    "SELECT source, privacy_tier, COUNT(*) "
                    "FROM raw_events INDEXED BY idx_raw_active_source_health "
                    "WHERE deleted = 0 "
                    "GROUP BY source, privacy_tier"
                ).fetchall()
                conn_rows = conn.execute(
                    "SELECT connector, COUNT(*) FROM raw_events WHERE deleted = 0 "
                    "GROUP BY connector ORDER BY COUNT(*) DESC"
                ).fetchall()
                src_counts: Counter[str] = Counter()
                priv_counts: Counter[str] = Counter()
                total_raw = 0
                for src, tier, cnt in src_priv_rows:
                    n = int(cnt or 0)
                    total_raw += n
                    src_counts[str(src)] += n
                    priv_counts[str(tier)] += n
                by_source = dict(sorted(src_counts.items(), key=lambda kv: (-kv[1], kv[0])))
                by_connector = dict(
                    sorted(
                        ((str(k), int(v or 0)) for k, v in conn_rows),
                        key=lambda kv: (-kv[1], kv[0]),
                    )
                )
                return total_raw, by_source, by_connector, dict(priv_counts)
            except sqlite3.OperationalError:
                pass

        raw_rows = conn.execute(
            "SELECT source, connector, privacy_tier, COUNT(*) "
            "FROM raw_events WHERE deleted = 0 "
            "GROUP BY source, connector, privacy_tier"
        ).fetchall()
        rows = [(r[0], r[1], r[2], r[3]) for r in raw_rows]

    src_counts = Counter()
    conn_counts: Counter[str] = Counter()
    priv_counts = Counter()
    total_raw = 0
    for src, connector, tier, cnt in rows:
        n = int(cnt or 0)
        total_raw += n
        src_counts[str(src)] += n
        conn_counts[str(connector)] += n
        priv_counts[str(tier)] += n

    by_source = dict(sorted(src_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    by_connector = dict(sorted(conn_counts.items(), key=lambda kv: (-kv[1], kv[0])))
    return total_raw, by_source, by_connector, dict(priv_counts)


def _count_fts_table_fast(conn: sqlite3.Connection, tbl: str) -> int:
    """Count rows in an FTS5 table using its compact `*_docsize` shadow table when present."""
    docsize_tbl = f"{tbl}_docsize"
    if _has_table(conn, docsize_tbl):
        return int(conn.execute(f"SELECT COUNT(*) FROM {docsize_tbl}").fetchone()[0] or 0)
    return int(conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] or 0)


def _query_fts_integrity(
    conn: sqlite3.Connection,
    *,
    total_raw: int,
    raw_indexes: set[str],
    small_db_fallback_limit: int = _FTS_SMALL_DB_FALLBACK_LIMIT,
) -> tuple[int, int, int, int]:
    """Return `(fts_rows, unindexed_raw, fts_orphan_rows, chunks_fts_orphan_rows)`.

    Uses a single streaming covering scan over `raw_fts_rowids` (`PRIMARY KEY(raw_id, tbl, fts_rowid)`)
    probing active events via covering `idx_raw_citation_state` — zero FTS5 virtual-table scans
    and zero Python ID sets. Falls back to direct SQL on `raw_fts` / `raw_chunks_fts` (still
    without Python ID sets) only for small DBs (`<= small_db_fallback_limit` rows) when
    `raw_fts_rowids` is absent, empty, or out of sync.
    """
    has_chunks_fts = _has_table(conn, "raw_chunks_fts")
    has_rowid_map = _has_table(conn, "raw_fts_rowids")
    cit_hint = "INDEXED BY idx_raw_citation_state" if "idx_raw_citation_state" in raw_indexes else ""

    def _run_with_optional_citation_hint(sql_template: str) -> sqlite3.Row:
        if cit_hint:
            try:
                return conn.execute(sql_template.format(cit_hint=cit_hint)).fetchone()
            except sqlite3.OperationalError:
                pass
        return conn.execute(sql_template.format(cit_hint="")).fetchone()

    def _fallback_raw_fts_sql() -> tuple[int, int, int]:
        counts_row = _run_with_optional_citation_hint(
            """SELECT
                   COUNT(*) AS fts_rows,
                   COALESCE(SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END), 0) AS fts_orphans
               FROM (
                   SELECT EXISTS(
                       SELECT 1 FROM raw_events r {cit_hint}
                       WHERE r.id = f.raw_id AND r.deleted = 0
                   ) AS is_active
                   FROM raw_fts f
               )"""
        )
        active_distinct_row = _run_with_optional_citation_hint(
            """SELECT COUNT(*) FROM (
                   SELECT DISTINCT f.raw_id
                   FROM raw_fts f
                   WHERE EXISTS(
                       SELECT 1 FROM raw_events r {cit_hint}
                       WHERE r.id = f.raw_id AND r.deleted = 0
                   )
               )"""
        )
        fts_cnt = int(counts_row[0] or 0)
        orphans = int(counts_row[1] or 0)
        active_distinct = int(active_distinct_row[0] or 0)
        return fts_cnt, max(0, total_raw - active_distinct), orphans

    def _fallback_chunks_fts_orphans_sql() -> int:
        row = _run_with_optional_citation_hint(
            """SELECT COUNT(*) FROM raw_chunks_fts f
               WHERE NOT EXISTS (
                   SELECT 1 FROM raw_events r {cit_hint}
                   WHERE r.id = f.raw_id AND r.deleted = 0
               )"""
        )
        return int(row[0] or 0)

    if has_rowid_map:
        row = _run_with_optional_citation_hint(
            """SELECT
                   COALESCE(SUM(CASE WHEN tbl = 'raw_fts' THEN cnt ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN tbl = 'raw_fts' AND is_active = 1 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN tbl = 'raw_fts' AND is_active = 0 THEN cnt ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN tbl = 'raw_chunks_fts' THEN cnt ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN tbl = 'raw_chunks_fts' AND is_active = 0 THEN cnt ELSE 0 END), 0)
               FROM (
                   SELECT
                       m.raw_id,
                       m.tbl,
                       COUNT(*) AS cnt,
                       EXISTS(
                           SELECT 1 FROM raw_events r {cit_hint}
                           WHERE r.id = m.raw_id AND r.deleted = 0
                       ) AS is_active
                   FROM raw_fts_rowids m
                   GROUP BY m.raw_id, m.tbl
               )"""
        )
        tracked_fts_rows = int(row[0] or 0)
        tracked_fts_active_distinct = int(row[1] or 0)
        tracked_fts_orphans = int(row[2] or 0)
        tracked_chunks_rows = int(row[3] or 0)
        tracked_chunks_orphans = int(row[4] or 0)

        if tracked_fts_rows > 0 and total_raw > small_db_fallback_limit:
            fts_rows = tracked_fts_rows
            unindexed_raw = max(0, total_raw - tracked_fts_active_distinct)
            fts_orphan_rows = tracked_fts_orphans
        else:
            actual_fts_rows = _count_fts_table_fast(conn, "raw_fts")
            if tracked_fts_rows == actual_fts_rows:
                fts_rows = tracked_fts_rows
                unindexed_raw = max(0, total_raw - tracked_fts_active_distinct)
                fts_orphan_rows = tracked_fts_orphans
            elif actual_fts_rows <= small_db_fallback_limit:
                fts_rows, unindexed_raw, fts_orphan_rows = _fallback_raw_fts_sql()
            else:
                fts_rows = actual_fts_rows
                unindexed_raw = max(0, total_raw - tracked_fts_active_distinct)
                fts_orphan_rows = tracked_fts_orphans

        if not has_chunks_fts:
            chunks_fts_orphan_rows = 0
        elif tracked_chunks_rows > 0 and total_raw > small_db_fallback_limit:
            chunks_fts_orphan_rows = tracked_chunks_orphans
        else:
            actual_chunks_rows = _count_fts_table_fast(conn, "raw_chunks_fts")
            if tracked_chunks_rows == actual_chunks_rows:
                chunks_fts_orphan_rows = tracked_chunks_orphans
            elif actual_chunks_rows <= small_db_fallback_limit:
                chunks_fts_orphan_rows = _fallback_chunks_fts_orphans_sql()
            else:
                chunks_fts_orphan_rows = tracked_chunks_orphans

        return fts_rows, unindexed_raw, fts_orphan_rows, chunks_fts_orphan_rows

    # Legacy DB without `raw_fts_rowids` table
    actual_fts_rows = _count_fts_table_fast(conn, "raw_fts")
    if actual_fts_rows <= small_db_fallback_limit:
        fts_rows, unindexed_raw, fts_orphan_rows = _fallback_raw_fts_sql()
    else:
        fts_rows = actual_fts_rows
        unindexed_raw = total_raw
        fts_orphan_rows = 0

    if not has_chunks_fts:
        chunks_fts_orphan_rows = 0
    else:
        actual_chunks_rows = _count_fts_table_fast(conn, "raw_chunks_fts")
        chunks_fts_orphan_rows = (
            _fallback_chunks_fts_orphans_sql()
            if actual_chunks_rows <= small_db_fallback_limit
            else 0
        )

    return fts_rows, unindexed_raw, fts_orphan_rows, chunks_fts_orphan_rows


def _query_duplicate_source_keys(conn: sqlite3.Connection) -> int:
    """Return duplicate active `(source, connector, source_id)` groups.

    When SQLite enforces a non-partial UNIQUE index over all three `NOT NULL` columns,
    duplicates are impossible by schema invariant (`0.1 ms` vs `31 s` full heap scan).
    """
    col_notnull = {
        str(r[1]): bool(r[3]) for r in conn.execute("PRAGMA table_info(raw_events)").fetchall()
    }
    if col_notnull.get("source") and col_notnull.get("connector") and col_notnull.get("source_id"):
        for idx in conn.execute("PRAGMA index_list(raw_events)").fetchall():
            # Columns: (seq, name, unique, origin, partial)
            if int(idx[2] or 0) == 1 and int(idx[4] or 0) == 0:
                idx_name = str(idx[1]).replace('"', '""')
                icols = [
                    str(c[2]) for c in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()
                ]
                if len(icols) == 3 and set(icols) == {"source", "connector", "source_id"}:
                    return 0

    return int(
        conn.execute(
            """SELECT COUNT(*) FROM (
                   SELECT source, connector, source_id
                   FROM raw_events WHERE deleted = 0
                   GROUP BY source, connector, source_id
                   HAVING COUNT(*) > 1
               )"""
        ).fetchone()[0]
        or 0
    )


def _query_bad_timestamps(
    conn: sqlite3.Connection,
    future_horizon_ms: int,
    raw_indexes: set[str],
) -> int:
    """Count active rows with `t_start <= 0` or `t_start > future_horizon_ms` via two B-tree range searches."""
    if "idx_raw_active_time_source" in raw_indexes:
        try:
            row = conn.execute(
                """SELECT
                       (SELECT COUNT(*) FROM raw_events INDEXED BY idx_raw_active_time_source
                        WHERE deleted = 0 AND t_start <= 0)
                     + (SELECT COUNT(*) FROM raw_events INDEXED BY idx_raw_active_time_source
                        WHERE deleted = 0 AND t_start > ?)""",
                (future_horizon_ms,),
            ).fetchone()
            return int(row[0] or 0)
        except sqlite3.OperationalError:
            pass

    row = conn.execute(
        """SELECT
               (SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND t_start <= 0)
             + (SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND t_start > ?)""",
        (future_horizon_ms,),
    ).fetchone()
    return int(row[0] or 0)


def _query_empty_bodies(conn: sqlite3.Connection, raw_indexes: set[str]) -> int:
    """Count active events with empty content using partial covering `idx_raw_active_empty_content`."""
    if "idx_raw_active_empty_content" in raw_indexes:
        try:
            return int(
                conn.execute(
                    f"SELECT COUNT(*) FROM raw_events INDEXED BY idx_raw_active_empty_content "
                    f"WHERE {_RAW_EMPTY_CONTENT_PRED_SQL}"
                ).fetchone()[0]
                or 0
            )
        except sqlite3.OperationalError:
            pass

    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM raw_events WHERE {_RAW_EMPTY_CONTENT_PRED_SQL}"
        ).fetchone()[0]
        or 0
    )


def _query_blob_refs(
    conn: sqlite3.Connection,
    *,
    total_raw: int,
    raw_indexes: set[str],
    small_db_limit: int = _FTS_SMALL_DB_FALLBACK_LIMIT,
) -> list[str]:
    """Return distinct non-empty `body_blob_sha256` digests without scanning all inline heap rows."""
    if total_raw > small_db_limit and "idx_raw_warehouse_stats" in raw_indexes:
        try:
            return [
                str(r[0])
                for r in conn.execute(
                    "SELECT DISTINCT body_blob_sha256 "
                    "FROM raw_events INDEXED BY idx_raw_warehouse_stats "
                    "WHERE deleted = 0 AND body_char_len > ? "
                    "AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != ''",
                    (INLINE_BODY_LIMIT,),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            pass

    return [
        str(r[0])
        for r in conn.execute(
            "SELECT DISTINCT body_blob_sha256 FROM raw_events "
            "WHERE deleted = 0 AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != ''"
        ).fetchall()
    ]


def _scan_raw_jsonl_logs(
    raw_dir: Path,
    *,
    chunk_bytes: int = _RAW_LOG_CHUNK_BYTES,
    max_line_bytes: int = _MAX_RAW_LOG_LINE_BYTES,
) -> tuple[int, int, int]:
    """Safely count regular `*.jsonl` files and non-empty lines under `raw_dir`.

    Security & memory guards:
    - Refuses symlinked root, symlinked subdirectories (`followlinks=False` + `lstat`),
      symlinked files, and path escapes outside `realpath(raw_dir)`.
    - Opens each candidate with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` and verifies
      `stat.S_ISREG(fstat(fd).st_mode)` so FIFOs, sockets, and devices never block.
    - Streams fixed-size chunks (`chunk_bytes`) in O(1) RAM and skips any file containing
      an unbounded line exceeding `max_line_bytes`.

    Returns `(regular_file_count, non_empty_line_count, skipped_unsafe_count)`.
    """
    try:
        root_st = os.lstat(raw_dir)
    except OSError:
        return 0, 0, 0
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return 0, 0, 1

    raw_dir_real = os.path.realpath(raw_dir)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    eff_chunk = max(1, int(chunk_bytes))
    eff_max_line = max(1, int(max_line_bytes))

    file_count = 0
    line_count = 0
    skipped_unsafe = 0

    for dirpath, dirnames, filenames in os.walk(raw_dir, followlinks=False):
        safe_dirs: list[str] = []
        for dname in dirnames:
            sub = os.path.join(dirpath, dname)
            try:
                dst = os.lstat(sub)
            except OSError:
                skipped_unsafe += 1
                continue
            if stat.S_ISLNK(dst.st_mode) or not stat.S_ISDIR(dst.st_mode):
                skipped_unsafe += 1
                continue
            safe_dirs.append(dname)
        dirnames[:] = safe_dirs

        for fname in filenames:
            if not fname.endswith(".jsonl"):
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                lst = os.lstat(fpath)
            except OSError:
                skipped_unsafe += 1
                continue
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                skipped_unsafe += 1
                continue
            try:
                real_fp = os.path.realpath(fpath)
                if os.path.commonpath([raw_dir_real, real_fp]) != raw_dir_real:
                    skipped_unsafe += 1
                    continue
            except ValueError:
                skipped_unsafe += 1
                continue

            fd = -1
            try:
                fd = os.open(fpath, open_flags)
            except OSError:
                skipped_unsafe += 1
                continue

            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    skipped_unsafe += 1
                    continue

                file_lines = 0
                has_non_ws = False
                cur_line_bytes = 0
                exceeded_line_cap = False

                with os.fdopen(fd, "rb", buffering=0) as fh:
                    fd = -1
                    while True:
                        chunk = fh.read(eff_chunk)
                        if not chunk:
                            break
                        parts = chunk.split(b"\n")
                        if len(parts) == 1:
                            cur_line_bytes += len(parts[0])
                            if cur_line_bytes > eff_max_line:
                                exceeded_line_cap = True
                                break
                            if not has_non_ws and parts[0].strip():
                                has_non_ws = True
                        else:
                            cur_line_bytes += len(parts[0])
                            if cur_line_bytes > eff_max_line:
                                exceeded_line_cap = True
                                break
                            if has_non_ws or parts[0].strip():
                                file_lines += 1

                            for seg in parts[1:-1]:
                                if len(seg) > eff_max_line:
                                    exceeded_line_cap = True
                                    break
                                if seg.strip():
                                    file_lines += 1
                            if exceeded_line_cap:
                                break

                            tail = parts[-1]
                            cur_line_bytes = len(tail)
                            if cur_line_bytes > eff_max_line:
                                exceeded_line_cap = True
                                break
                            has_non_ws = bool(tail.strip())

                if exceeded_line_cap:
                    skipped_unsafe += 1
                    continue
                if has_non_ws:
                    file_lines += 1
                file_count += 1
                line_count += file_lines
            except OSError:
                skipped_unsafe += 1
            finally:
                if fd >= 0:
                    os.close(fd)

    return file_count, line_count, skipped_unsafe


def _find_local_only_ids(
    conn: sqlite3.Connection,
    candidate_ids: set[str],
    raw_indexes: set[str],
) -> set[str]:
    """Check a small set of returned event IDs for `local_only` membership via indexed SQL."""
    ids = sorted(cid for cid in candidate_ids if cid)
    if not ids:
        return set()
    found: set[str] = set()
    cit_hint = "INDEXED BY idx_raw_citation_state" if "idx_raw_citation_state" in raw_indexes else ""
    for start in range(0, len(ids), 400):
        batch = ids[start : start + 400]
        ph = ",".join("?" for _ in batch)
        sql_tpl = (
            "SELECT id FROM raw_events {cit_hint} "
            f"WHERE deleted = 0 AND privacy_tier = 'local_only' AND id IN ({ph})"
        )
        try:
            rows = conn.execute(sql_tpl.format(cit_hint=cit_hint), batch).fetchall()
        except sqlite3.OperationalError:
            rows = conn.execute(sql_tpl.format(cit_hint=""), batch).fetchall()
        found.update(str(r[0]) for r in rows)
    return found


def _pick_probe_query(conn: sqlite3.Connection, raw_indexes: set[str]) -> str:
    """Pick an objective non-private probe token from top `project:` / `repo:` anchors."""
    anchor_indexes = _get_table_indexes(conn, "event_anchors")
    cit_hint = "INDEXED BY idx_raw_citation_state" if "idx_raw_citation_state" in raw_indexes else ""
    if "idx_anchors_anchor" in anchor_indexes:
        try:
            top_anchors = conn.execute(
                """SELECT anchor, cnt FROM (
                       SELECT anchor, COUNT(*) AS cnt
                       FROM event_anchors INDEXED BY idx_anchors_anchor
                       WHERE anchor >= 'project:' AND anchor < 'project;'
                       GROUP BY anchor
                       UNION ALL
                       SELECT anchor, COUNT(*) AS cnt
                       FROM event_anchors INDEXED BY idx_anchors_anchor
                       WHERE anchor >= 'repo:' AND anchor < 'repo;'
                       GROUP BY anchor
                   )
                   ORDER BY cnt DESC
                   LIMIT 10"""
            ).fetchall()
            for row in top_anchors:
                anchor = str(row[0] or "")
                if not anchor:
                    continue
                verify_sql = (
                    "SELECT 1 FROM event_anchors ea "
                    f"JOIN raw_events r {cit_hint} ON r.id = ea.event_id "
                    "WHERE ea.anchor = ? AND r.deleted = 0 AND r.privacy_tier != 'local_only' "
                    "LIMIT 1"
                )
                try:
                    hit = conn.execute(verify_sql, (anchor,)).fetchone()
                except sqlite3.OperationalError:
                    hit = conn.execute(verify_sql.replace(cit_hint, ""), (anchor,)).fetchone()
                if hit:
                    return anchor.split(":", 1)[1].split("/")[-1]
        except sqlite3.OperationalError:
            pass

    anchor_row = conn.execute(
        """SELECT ea.anchor FROM event_anchors ea
           JOIN raw_events r ON r.id = ea.event_id
           WHERE r.deleted = 0 AND r.privacy_tier != 'local_only'
             AND (ea.anchor LIKE 'project:%' OR ea.anchor LIKE 'repo:%')
           GROUP BY ea.anchor ORDER BY COUNT(*) DESC LIMIT 1"""
    ).fetchone()
    if anchor_row:
        return str(anchor_row[0]).split(":", 1)[1].split("/")[-1]
    return "memory"


def audit_raw_data(data_dir: Path, *, probe_query: str | None = None) -> RawAuditReport:
    """Run all 4 Raw Data readiness gates against a local Raw Memory data directory."""
    root = Path(data_dir).expanduser()
    db_path = root / "hub.sqlite3"
    if not db_path.is_file():
        return RawAuditReport(
            data_dir=str(root),
            audited_at_ms=now_ms(),
            ready_for_curation=False,
            checks=[
                GateCheck(
                    name="db_exists",
                    passed=False,
                    value=False,
                    target="True",
                    detail=f"Missing {db_path}",
                )
            ],
        )

    store = HubStore(root, read_only=True)
    db_uri = f"file:{quote(str(db_path), safe='/:')}?mode=ro"
    conn = sqlite3.connect(db_uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA cache_size = -32768")
        conn.execute("PRAGMA temp_store = MEMORY")
        raw_indexes = _get_table_indexes(conn, "raw_events")

        # ---------------- Gate 1: Storage & Index Integrity ----------------
        total_raw, by_source, by_connector, privacy_tiers = _query_raw_storage_breakdowns(
            conn, raw_indexes
        )
        fts_rows, unindexed_raw, fts_orphan_rows, chunks_fts_orphan_rows = _query_fts_integrity(
            conn, total_raw=total_raw, raw_indexes=raw_indexes
        )
        duplicate_source_keys = _query_duplicate_source_keys(conn)

        future_horizon_ms = now_ms() + 24 * 3600 * 1000
        bad_timestamps = _query_bad_timestamps(conn, future_horizon_ms, raw_indexes)
        empty_bodies = _query_empty_bodies(conn, raw_indexes)

        blob_refs = _query_blob_refs(conn, total_raw=total_raw, raw_indexes=raw_indexes)
        missing_blobs = sum(1 for sha in blob_refs if not store.blobs.has_blob(sha))

        raw_log_files_count, raw_log_lines, raw_log_skipped_unsafe = _scan_raw_jsonl_logs(
            root / "raw"
        )
        l0_parity_ok = raw_log_lines >= total_raw if raw_log_files_count else total_raw == 0

        episodes_by_status = dict(
            conn.execute("SELECT status, COUNT(*) FROM episodes GROUP BY status").fetchall()
        )
        links_total = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0] or 0)
        if links_total == 0:
            cross_channel_links = 0
        elif "idx_raw_citation_state" in raw_indexes:
            try:
                cross_channel_links = int(
                    conn.execute(
                        """SELECT COUNT(*) FROM links l
                           JOIN raw_events a INDEXED BY idx_raw_citation_state
                             ON a.id = l.src_id AND a.deleted = 0
                           JOIN raw_events b INDEXED BY idx_raw_citation_state
                             ON b.id = l.dst_id AND b.deleted = 0
                           WHERE a.source != b.source"""
                    ).fetchone()[0]
                    or 0
                )
            except sqlite3.OperationalError:
                cross_channel_links = int(
                    conn.execute(
                        """SELECT COUNT(*) FROM links l
                           JOIN raw_events a ON a.id = l.src_id
                           JOIN raw_events b ON b.id = l.dst_id
                           WHERE a.source != b.source"""
                    ).fetchone()[0]
                    or 0
                )
        else:
            cross_channel_links = int(
                conn.execute(
                    """SELECT COUNT(*) FROM links l
                       JOIN raw_events a ON a.id = l.src_id
                       JOIN raw_events b ON b.id = l.dst_id
                       WHERE a.source != b.source"""
                ).fetchone()[0]
                or 0
            )

        # ---------------- Gate 2: Signal Hygiene & Anti-Echo ----------------
        ai_chat_total = int(by_source.get("ai_chat", 0))
        leaked_envelopes = 0
        reflexive_filtered = 0
        subagent_turns = 0
        signal_hints: Counter[str] = Counter()
        if ai_chat_total > 0:
            for row in conn.execute(
                """SELECT body_text, event_json
                   FROM raw_events
                   WHERE source = 'ai_chat' AND deleted = 0
                     AND (
                         INSTR(COALESCE(body_text, ''), '<') > 0
                         OR INSTR(COALESCE(event_json, ''), 'reflexive_filtered') > 0
                         OR INSTR(COALESCE(event_json, ''), 'is_subagent') > 0
                         OR INSTR(COALESCE(event_json, ''), 'signal_hints') > 0
                     )"""
            ):
                stripped = (row["body_text"] or "").lstrip()
                if stripped.startswith(_LEAKED_ENVELOPE_PREFIXES):
                    leaked_envelopes += 1
                raw_json = row["event_json"] or ""
                if (
                    "reflexive_filtered" in raw_json
                    or "is_subagent" in raw_json
                    or "signal_hints" in raw_json
                ):
                    try:
                        parsed = json.loads(raw_json)
                    except (TypeError, ValueError):
                        parsed = {}
                    ctx = (parsed.get("context") if isinstance(parsed, dict) else None) or {}
                    if isinstance(ctx, dict):
                        if ctx.get("reflexive_filtered"):
                            reflexive_filtered += 1
                        if ctx.get("is_subagent"):
                            subagent_turns += 1
                        for hint in ctx.get("signal_hints") or []:
                            signal_hints[str(hint)] += 1

        leaked_envelope_rate = round(leaked_envelopes / ai_chat_total, 4) if ai_chat_total else 0.0

        # ---------------- Gate 3: Privacy Boundary ----------------
        local_only_count = int(privacy_tiers.get("local_only", 0))
        sample_local_only = (
            conn.execute(
                "SELECT id FROM raw_events WHERE deleted = 0 AND privacy_tier = 'local_only' "
                "ORDER BY t_start DESC LIMIT 1"
            ).fetchone()
            if local_only_count > 0
            else None
        )

        # Pick an objective non-private probe query from top anchor/project token if none passed
        chosen_query = probe_query or _pick_probe_query(conn, raw_indexes)

        # ---------------- Gate 4: Live Agent Consumption Smoke ----------------
        t0 = time.perf_counter()
        now_view = store.what_was_i_doing(minutes=24 * 60, agent=True, max_tokens=1500)
        now_ms_lat = round((time.perf_counter() - t0) * 1000.0, 2)

        t0 = time.perf_counter()
        pack = store.get_context_pack(
            query=chosen_query,
            minutes=24 * 60,
            max_tokens=2000,
            agent=True,
        )
        pack_ms_lat = round((time.perf_counter() - t0) * 1000.0, 2)

        t0 = time.perf_counter()
        searched = store.search_context(chosen_query, limit=10, agent=True)
        search_ms_lat = round((time.perf_counter() - t0) * 1000.0, 2)

        t0 = time.perf_counter()
        queue = store.get_curation_queue(limit=5, include_local_only=False)
        queue_ms_lat = round((time.perf_counter() - t0) * 1000.0, 2)

        # Verify expand(level='raw') works on a shareable ordinary-source event
        sample_shareable = conn.execute(
            "SELECT id FROM raw_events "
            "WHERE deleted = 0 AND privacy_tier != 'local_only' "
            "AND LOWER(TRIM(source)) != 'vault' AND LOWER(TRIM(source)) NOT LIKE 'vault.%' "
            "ORDER BY t_start DESC LIMIT 1"
        ).fetchone()
        expand_ok = True
        expand_ms_lat = 0.0
        if sample_shareable:
            t0 = time.perf_counter()
            expanded = store.expand(sample_shareable[0], kind="raw", level="raw", agent=True)
            expand_ms_lat = round((time.perf_counter() - t0) * 1000.0, 2)
            rec = expanded.get("record") if isinstance(expanded, dict) else None
            expand_ok = bool(isinstance(rec, dict) and rec.get("id") == sample_shareable[0])

        # Verify local_only is strictly blocked across ALL agent=True entrypoints
        local_only_expand_blocked = True
        if sample_local_only:
            try:
                store.expand(sample_local_only[0], kind="raw", level="raw", agent=True)
                local_only_expand_blocked = False
            except Exception:
                local_only_expand_blocked = True

        returned_ids: set[str] = set()
        for r in pack.get("raw_evidence") or []:
            if isinstance(r, dict) and r.get("id"):
                returned_ids.add(str(r["id"]))
        for r in searched.get("raw_matches") or []:
            if isinstance(r, dict) and r.get("id"):
                returned_ids.add(str(r["id"]))
        for item in queue.get("items") or []:
            if isinstance(item, dict):
                for ev in item.get("events") or []:
                    if isinstance(ev, dict) and ev.get("id"):
                        returned_ids.add(str(ev["id"]))

        leaked_local_only_ids = (
            _find_local_only_ids(conn, returned_ids, raw_indexes)
            if local_only_count > 0 and returned_ids
            else set()
        )
        leaked_pack = sum(
            1 for r in (pack.get("raw_evidence") or []) if r.get("id") in leaked_local_only_ids
        )
        leaked_search = sum(
            1 for r in (searched.get("raw_matches") or []) if r.get("id") in leaked_local_only_ids
        )
        leaked_queue = sum(
            1
            for item in (queue.get("items") or [])
            for ev in (item.get("events") or [])
            if ev.get("id") in leaked_local_only_ids
        )
        total_privacy_leaks = (
            leaked_pack + leaked_search + leaked_queue + (0 if local_only_expand_blocked else 1)
        )

        # Verify get_context_pack surfaces direct evidence when search_context matches raw events
        search_raw_hits = len(searched.get("raw_matches") or [])
        pack_raw_hits = len(pack.get("raw_evidence") or [])
        pack_has_consumable_content = bool(
            pack.get("active_decisions")
            or pack.get("memories")
            or pack.get("episodes")
            or pack_raw_hits > 0
        )
        pack_raw_wiring_ok = (search_raw_hits == 0) or (
            pack_raw_hits > 0 or bool(pack.get("active_decisions"))
        )
        pack_within_budget = (
            int(pack.get("approx_tokens") or 0) <= int(pack.get("max_tokens") or 2000) + 120
        )
        pending_total = int(queue.get("total_pending") or 0)
        queue_returned = len(queue.get("items") or [])
        queue_ok = (pending_total == 0) or (queue_returned > 0)
    finally:
        conn.close()
        store.close()

    checks = [
        GateCheck(
            name="non_empty_raw_store",
            passed=total_raw > 0,
            value=total_raw,
            target="> 0",
        ),
        GateCheck(
            name="l0_l1_parity",
            passed=l0_parity_ok,
            value=f"L0={raw_log_lines} / L1={total_raw}",
            target="L0 >= L1",
            detail=f"skipped_unsafe={raw_log_skipped_unsafe}" if raw_log_skipped_unsafe else "",
        ),
        GateCheck(
            name="fts5_full_coverage",
            passed=unindexed_raw == 0 and fts_rows >= total_raw,
            value=f"unindexed={unindexed_raw}, fts_rows={fts_rows}",
            target="unindexed == 0",
        ),
        GateCheck(
            name="fts5_zero_orphans",
            passed=fts_orphan_rows == 0 and chunks_fts_orphan_rows == 0,
            value=f"raw_fts={fts_orphan_rows}, chunks_fts={chunks_fts_orphan_rows}",
            target="0",
        ),
        GateCheck(
            name="zero_duplicates",
            passed=duplicate_source_keys == 0,
            value=duplicate_source_keys,
            target="0",
        ),
        GateCheck(
            name="timestamp_sanity",
            passed=bad_timestamps == 0,
            value=bad_timestamps,
            target="0",
        ),
        GateCheck(
            name="zero_empty_bodies",
            passed=empty_bodies == 0,
            value=empty_bodies,
            target="0",
        ),
        GateCheck(
            name="blob_store_integrity",
            passed=missing_blobs == 0,
            value=f"missing={missing_blobs}/{len(blob_refs)}",
            target="missing == 0",
        ),
        GateCheck(
            name="zero_leaked_envelopes",
            passed=leaked_envelopes == 0,
            value=f"{leaked_envelopes}/{ai_chat_total} ({leaked_envelope_rate * 100:.2f}%)",
            target="0.0%",
        ),
        GateCheck(
            name="privacy_boundary_zero_leaks",
            passed=total_privacy_leaks == 0,
            value=total_privacy_leaks,
            target="0",
        ),
        GateCheck(
            name="agent_context_pack_consumable",
            passed=pack_has_consumable_content and pack_raw_wiring_ok and pack_within_budget,
            value=f"raw_evidence={pack_raw_hits}, tokens={pack.get('approx_tokens')}/{pack.get('max_tokens')}",
            target="consumable & within budget",
        ),
        GateCheck(
            name="agent_curation_queue_ready",
            passed=queue_ok,
            value=f"returned={queue_returned}, pending={pending_total}",
            target="returned > 0 when pending > 0",
        ),
        GateCheck(
            name="agent_expand_raw_ok",
            passed=expand_ok,
            value=expand_ok,
            target="True",
        ),
    ]

    return RawAuditReport(
        data_dir=str(root),
        audited_at_ms=now_ms(),
        ready_for_curation=all(c.passed for c in checks),
        checks=checks,
        storage={
            "db_size_mib": round(db_path.stat().st_size / 1_048_576.0, 2),
            "total_raw": total_raw,
            "by_source": by_source,
            "by_connector": by_connector,
            "fts_rows": fts_rows,
            "fts_orphan_rows": fts_orphan_rows,
            "chunks_fts_orphan_rows": chunks_fts_orphan_rows,
            "raw_log_files": raw_log_files_count,
            "raw_log_lines": raw_log_lines,
            "blob_refs": len(blob_refs),
            "missing_blobs": missing_blobs,
            "episodes_by_status": episodes_by_status,
            "links_total": links_total,
            "cross_channel_links": cross_channel_links,
        },
        signal_hygiene={
            "ai_chat_total": ai_chat_total,
            "leaked_envelopes": leaked_envelopes,
            "leaked_envelope_rate": leaked_envelope_rate,
            "reflexive_filtered": reflexive_filtered,
            "subagent_turns": subagent_turns,
            "signal_hints": dict(signal_hints),
        },
        privacy={
            "tiers": privacy_tiers,
            "local_only_count": local_only_count,
            "local_only_expand_blocked": local_only_expand_blocked,
            "total_leaks": total_privacy_leaks,
        },
        consumption={
            "what_was_i_doing_ms": now_ms_lat,
            "what_was_i_doing_episodes": len(now_view.get("episodes") or []),
            "get_context_pack_ms": pack_ms_lat,
            "get_context_pack_tokens": pack.get("approx_tokens"),
            "get_context_pack_raw_evidence": pack_raw_hits,
            "search_context_ms": search_ms_lat,
            "search_context_raw_matches": search_raw_hits,
            "get_curation_queue_ms": queue_ms_lat,
            "get_curation_queue_returned": queue_returned,
            "get_curation_queue_pending": pending_total,
            "expand_raw_ms": expand_ms_lat,
        },
    )


def render_raw_audit_markdown(report: RawAuditReport) -> str:
    badge = "READY ✅" if report.ready_for_curation else "BLOCKED ❌"
    lines = [
        f"# Raw Memory — Raw Data Readiness & Consumption Gate ({badge})",
        "",
        f"- **Data Dir**: `{report.data_dir}`",
        f"- **Raw Events**: `{report.storage.get('total_raw', 0)}` · **DB Size**: `{report.storage.get('db_size_mib', 0)} MiB` · **Cross-Channel Links**: `{report.storage.get('cross_channel_links', 0)}`",
        "",
        "| Gate Check | Value | Target | Status |",
        "| :--- | :--- | :--- | :---: |",
    ]
    for chk in report.checks:
        lines.append(
            f"| `{chk.name}` | `{chk.value}` | `{chk.target}` | {'PASS' if chk.passed else 'FAIL'} |"
        )
    c = report.consumption
    if c:
        lines.extend(
            [
                "",
                "## Agent Consumption Latencies",
                "",
                "| Tool / Entrypoint | Latency (ms) | Result Summary |",
                "| :--- | ---: | :--- |",
                f"| `what_was_i_doing` | {c.get('what_was_i_doing_ms', 0):.2f} | episodes={c.get('what_was_i_doing_episodes', 0)} |",
                f"| `get_context_pack` | {c.get('get_context_pack_ms', 0):.2f} | raw_evidence={c.get('get_context_pack_raw_evidence', 0)}, tokens={c.get('get_context_pack_tokens', 0)} |",
                f"| `search_context` | {c.get('search_context_ms', 0):.2f} | raw_matches={c.get('search_context_raw_matches', 0)} |",
                f"| `get_curation_queue` | {c.get('get_curation_queue_ms', 0):.2f} | returned={c.get('get_curation_queue_returned', 0)} / pending={c.get('get_curation_queue_pending', 0)} |",
                f"| `expand(level='raw')` | {c.get('expand_raw_ms', 0):.2f} | verified verbatim raw read |",
            ]
        )
    return "\n".join(lines) + "\n"
