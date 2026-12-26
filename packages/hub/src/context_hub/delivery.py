"""Separate a manually connected device agent from existing external grants.

Project the privacy tier on request-local read connections. This reuses the
same checks for links, mixed episodes, profiles and search, including queries
that predate the device flag. Direct citation checks on writers and independent
readers additionally check the flag under the current delivery scope.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_external = ContextVar("raw_memory_external_delivery", default=False)


@contextmanager
def external_delivery() -> Iterator[None]:
    token = _external.set(True)
    try:
        yield
    finally:
        _external.reset(token)


def is_external() -> bool:
    return _external.get()


def portable_sql(alias: str = "") -> str:
    """Only an intact privacy envelope may use the pre-flag delivery default."""
    if not is_external():
        return "1"
    if alias and not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    payload = (alias + "." if alias else "") + "event_json"
    return (
        f"(CASE WHEN json_valid({payload}) THEN "
        f"coalesce(json_extract({payload}, '$.privacy.tier'), '') "
        "IN ('local_only','redacted','shareable') AND "
        f"coalesce(json_type({payload}, '$.privacy.device_bound'), 'absent') "
        "IN ('absent','false') ELSE 0 END)"
    )


def project_reads(conn: sqlite3.Connection) -> bool:
    """Install before query_only. The caller owns the SQLite connection."""
    if not is_external():
        return False
    columns = [row[1] for row in conn.execute("PRAGMA main.table_info(raw_events)")]
    if not {"privacy_tier", "event_json"}.issubset(columns):
        raise sqlite3.OperationalError("Cannot verify evidence audience")
    if not all(col.isidentifier() for col in columns):
        raise sqlite3.OperationalError("Unsupported evidence schema")
    projection = ", ".join(
        f"CASE WHEN {portable_sql()} THEN privacy_tier ELSE 'local_only' END AS privacy_tier"
        if name == "privacy_tier" else f'"{name}"'
        for name in columns
    )
    conn.execute(
        f"CREATE TEMP VIEW raw_events AS SELECT rowid AS rowid, {projection} FROM main.raw_events"
    )
    return True


def eligible_episode_sql() -> str:
    """Leave device and mixed sessions pending for a connected client.

    An external job must neither disclose episode-level labels nor acknowledge
    a partial session on behalf of a later device job.
    """
    if not is_external():
        return "1"
    return (
        "NOT EXISTS (SELECT 1 FROM episode_events ee JOIN raw_events r ON r.id=ee.raw_id "
        f"WHERE ee.episode_id=episodes.id AND r.deleted=0 AND NOT {portable_sql('r')})"
    )


def require_scoped_read(conn: sqlite3.Connection) -> None:
    if is_external() and not conn.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE type='view' AND name='raw_events'"
    ).fetchone():
        raise sqlite3.OperationalError("Cannot export from an existing device snapshot")
