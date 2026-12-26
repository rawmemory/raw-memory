"""Invalidate rowid-based Workbench counts when a write changes an old row.

PRAGMA data_version identifies a new snapshot, but cannot distinguish a
collector append from a simultaneous privacy change. The public context log
does not cover private rows. Keep just two transactional counters, without
capturing row identities or running triggers for normal append-only writes.
"""

from __future__ import annotations

import sqlite3
from typing import Literal


def install(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS aggregate_revisions (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        raw_events INTEGER NOT NULL, links INTEGER NOT NULL)""")
    conn.execute("INSERT OR IGNORE INTO aggregate_revisions VALUES (1, 0, 0)")
    # Removing a previously hidden tail also matters. The next ordinary
    # insert can reuse its rowid, below a reader's high-water mark.
    for table, operation, condition in (
        (
            "raw_events",
            "DELETE",
            "OLD.deleted=0 OR OLD.rowid > COALESCE((SELECT MAX(rowid) FROM raw_events),0)",
        ),
        (
            "raw_events",
            "UPDATE",
            """OLD.rowid IS NOT NEW.rowid
            OR OLD.deleted IS NOT NEW.deleted OR (OLD.deleted=0 AND (
                OLD.source IS NOT NEW.source OR OLD.t_start IS NOT NEW.t_start
                OR OLD.privacy_tier IS NOT NEW.privacy_tier))""",
        ),
        ("links", "DELETE", "1"),
        ("links", "UPDATE", "OLD.rowid IS NOT NEW.rowid"),
    ):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS aggregate_{table}_{operation.lower()}
            AFTER {operation} ON {table} WHEN {condition}
            BEGIN
                UPDATE aggregate_revisions SET {table}={table}+1 WHERE singleton=1;
            END""")


def revision(
    conn: sqlite3.Connection, table: Literal["raw_events", "links"]
) -> tuple[int, int] | None:
    """Read inside the same transaction as the aggregate. Older archives use exact queries."""
    count = conn.execute(
        """SELECT COUNT(*) FROM sqlite_master WHERE name IN (
          'aggregate_revisions','aggregate_raw_events_delete','aggregate_raw_events_update',
          'aggregate_links_delete','aggregate_links_update')"""
    ).fetchone()[0]
    if count != 5:
        return None
    row = conn.execute(
        "SELECT raw_events, links FROM aggregate_revisions WHERE singleton=1"
    ).fetchone()
    if row is None:
        return None
    # Replacing missing triggers during migration invalidates prior deltas.
    schema_version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
    return schema_version, int(row[0 if table == "raw_events" else 1])
