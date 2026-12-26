"""Small, body-free replay guards shared by the L0 reader and the write path.

Tombstones are authoritative by original id. Relearn the connector identity at
rebuild so a collector assigning a fresh id cannot resurrect a deleted item.
Owner privacy overrides travel with an archive even if its SQLite file does not.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .context_changes import digest
from .intake_boundary import masked_identity
from .raw_log import RawLog, native_key


def import_legacy_gaps(conn: sqlite3.Connection) -> None:
    """Pre-upgrade deletions retained the native prefix but no text or ordinal.

    Step between distinct, non-null tiers so (privacy_tier,deleted,t_start)
    can seek tombstones. A source-only index walks the entire chat archive.
    """
    for row in conn.execute("""WITH RECURSIVE levels(tier) AS (
          SELECT MIN(privacy_tier) FROM raw_events
          UNION ALL
          SELECT (SELECT MIN(privacy_tier) FROM raw_events WHERE privacy_tier>tier)
          FROM levels WHERE tier IS NOT NULL
        )
        SELECT source_id, t_start FROM raw_events
        WHERE +source='ai_chat' AND deleted=1 AND privacy_tier IN (SELECT tier FROM levels)
    """):
        prefix, separator, _ = str(row[0]).partition(":")
        if separator and prefix:
            remember_gap(conn, prefix, row[1], None)


def bootstrap(conn: sqlite3.Connection, raw_log: RawLog) -> None:
    """Queue pre-upgrade SQLite restrictions once, in the migration transaction.

    Earlier builds bumped revision on owner changes, without updating L0.
    A stale restored DB must not overwrite a restriction already in the log.
    """
    conn.execute("""CREATE TABLE IF NOT EXISTS replay_migrations (
        version INTEGER PRIMARY KEY) WITHOUT ROWID""")
    if conn.execute("INSERT OR IGNORE INTO replay_migrations VALUES(1)").rowcount:
        import_legacy_gaps(conn)
        old = raw_log.privacy_overrides()
        conn.execute(
            """INSERT OR IGNORE INTO withdrawal_jobs(kind, item, ticket, changed_at)
               SELECT 'privacy_override',id,hex(randomblob(16)),updated_at FROM raw_events
               WHERE deleted=0 AND revision>1 AND privacy_tier!='shareable'
                 AND id NOT IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(old)),),
        )
    if conn.execute("INSERT OR IGNORE INTO replay_migrations VALUES(2)").rowcount:
        # Some legacy connectors only flipped deleted, without changing revision
        # or scrubbing the old payload. Never infer visibility from those fields.
        # The committed queue checks the actual ledger and skips logged IDs.
        conn.execute(
            """INSERT OR IGNORE INTO withdrawal_jobs(kind, item, ticket, changed_at)
               SELECT 'tombstone',id,hex(randomblob(16)),updated_at
               FROM raw_events WHERE deleted=1"""
        )


def native(event: dict[str, Any]) -> str:
    return native_key(event)


def install(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS replay_tombstones (
        key TEXT PRIMARY KEY) WITHOUT ROWID""")
    conn.execute("""CREATE TABLE IF NOT EXISTS conversation_boundaries (
        thread TEXT NOT NULL, at_ms INTEGER NOT NULL, ordinal INTEGER NOT NULL,
        PRIMARY KEY(thread,at_ms,ordinal)) WITHOUT ROWID""")


def remember_gap(conn: sqlite3.Connection, session: str, at_ms: int, ordinal: int | None) -> None:
    """Preserve a break, with no copy of the erased message, author or topic."""
    if session and isinstance(session, str):
        conn.execute(
            "INSERT OR IGNORE INTO conversation_boundaries VALUES (?,?,?)",
            (digest("gap", session), at_ms, ordinal if type(ordinal) is int else -1),
        )


def gaps(conn: sqlite3.Connection, session: str) -> list[tuple[int, int]]:
    return [
        (r[0], r[1])
        for r in conn.execute(
            "SELECT at_ms,ordinal FROM conversation_boundaries WHERE thread=?",
            (digest("gap", session),),
        )
    ]


def crosses(
    deleted: list[tuple[int, int]],
    start: int,
    first: int | None,
    end: int,
    last: int | None,
) -> bool:
    if not deleted:
        return False
    if (start > end) or (
        start == end and type(first) is int and type(last) is int and first > last
    ):
        start, end, first, last = end, start, last, first
    for at, turn in deleted:
        if start <= at <= end:
            if turn < 0:
                return True
            if start == at and type(first) is int and first > turn:
                continue
            if end == at and type(last) is int and last < turn:
                continue
            return True
    return False


def deny_replay(conn: sqlite3.Connection, event: dict[str, Any]) -> None:
    if event["source"] == "ai_chat":
        ctx = event.get("context") or {}
        remember_gap(conn, ctx.get("session_id"), event["t_start"], ctx.get("turn_index"))
    identities = {digest(event["id"]), native(event)}
    prov = event.get("provenance") or {}
    if source_id := prov.get("source_id"):
        identities.add(digest(event["source"], prov.get("connector"), masked_identity(source_id)))
    identities.add(digest(masked_identity(event["id"])))
    conn.executemany(
        "INSERT OR IGNORE INTO replay_tombstones VALUES (?)",
        [(key,) for key in identities],
    )


def deleted(conn: sqlite3.Connection, event: dict[str, Any]) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM replay_tombstones WHERE key IN (?,?) LIMIT 1",
            (digest(event["id"]), native(event)),
        ).fetchone()
        is not None
    )


class ReplayChoices:
    """Resolve legacy re-collections before any edition overwrites newer evidence.

    Some old archives contain multiple event IDs for a single connector
    identity. An existing row owns its ID. In a cold restore accept only a
    unique latest observation. Never translate a stale citation to a winner.
    """

    def __init__(self, tombstones: set[str], overrides: dict[str, dict[str, Any]]):
        self.tombstones = tombstones
        self.overrides = overrides
        self.by_origin: dict[str, dict[str, tuple[int, bool]]] = {}
        self.resolved: dict[str, str | None] = {}
        self.restrict: set[str] = set()
        self.ambiguous = 0
        self.skipped: set[str] = set()
        self.revoked: set[str] = set()

    def indexed(self, conn: sqlite3.Connection) -> None:
        for key, rid, observed, restricted in conn.execute("""
            SELECT identity,rid,MAX(observed),MAX(restricted)
            FROM temp.replay_order
            WHERE identity IN (
                SELECT identity FROM temp.replay_order
                GROUP BY identity HAVING MIN(rid) <> MAX(rid)
            )
            GROUP BY identity,rid
        """):
            tier = self.overrides.get(rid, {}).get("tier")
            self.by_origin.setdefault(key, {})[rid] = (
                observed,
                bool(restricted) or tier in {"local_only", "redacted"},
            )

    def _choose(self, conn, ev: dict[str, Any], key: str) -> str | None:
        group = self.by_origin[key]
        prov = ev["provenance"]
        existing = conn.execute(
            "SELECT id, deleted FROM raw_events WHERE source=? AND connector=? AND source_id=?",
            (ev["source"], prov["connector"], prov["source_id"]),
        ).fetchone()
        if self.tombstones.intersection(group) or (existing and existing["deleted"]):
            self.revoked.add(key)
            if existing and not existing["deleted"]:
                self.restrict.add(existing["id"])
            return None
        if existing:
            winner = existing["id"]
        else:
            newest = max(ts for ts, _ in group.values())
            choices = [rid for rid, (ts, _) in group.items() if ts == newest]
            if len(choices) != 1 or not all(ts > 0 for ts, _ in group.values()):
                self.ambiguous += 1
                return None
            winner = choices[0]
        # A grant on one ID is never permission to undo a sibling's restriction.
        if any(private for rid, (_, private) in group.items() if rid != winner):
            self.restrict.add(winner)
        return winner

    def skip(self, conn: sqlite3.Connection, ev: dict[str, Any]) -> bool:
        if not self.by_origin:
            return False
        key = native(ev)
        if key not in self.by_origin:
            return False
        if key not in self.resolved:
            self.resolved[key] = self._choose(conn, ev, key)
        if key in self.revoked:
            deny_replay(conn, ev)
        if self.resolved[key] != ev["id"]:
            self.skipped.add(ev["id"])
            return True
        return False
