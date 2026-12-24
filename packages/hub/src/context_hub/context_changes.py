"""A disposable, bounded L1 change index. No second copy of raw bodies.

SQLite triggers also cover collectors, privacy changes and repairs performed by
other processes. Time spent offline or an old event timestamp can't move the
change watermark backwards. A fresh database has a fresh cursor namespace.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
from typing import Any

# Evict in blocks. A consumer behind the retained range must resnapshot.
RETENTION = 250_000


class Resnapshot(ValueError):
    """A checkpoint cannot be used with this scope or generation."""


def install(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS context_cursor_key (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), secret BLOB NOT NULL)""")
    conn.execute("""INSERT OR IGNORE INTO context_cursor_key VALUES(1, randomblob(32))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS context_changes (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, raw_id TEXT NOT NULL,
        old_source TEXT, old_project TEXT, old_start INTEGER, old_session TEXT)""")

    # Store only the old routing dimensions to invalidate membership for the old
    # scope. Never emit the old metadata or withdrawn row ID to a reader.
    def eligible(side: str) -> str:
        return (
            f"({side}.deleted=0 AND {side}.privacy_tier IN ('shareable','redacted') "
            f"AND {side}.source!='vault' COLLATE NOCASE AND {side}.source NOT LIKE 'vault.%')"
        )

    for operation in ("INSERT", "UPDATE", "DELETE"):
        new = operation == "INSERT"
        values = "NEW.id, NULL, NULL, NULL, NULL"
        if not new:
            columns = (
                "OLD.source",
                "OLD.project",
                "OLD.t_start",
                "CASE WHEN json_valid(OLD.event_json) THEN json_extract(OLD.event_json,'$.context.session_id') END",
            )
            values = "OLD.id, " + ", ".join(
                f"CASE WHEN {eligible('OLD')} THEN {col} END" for col in columns
            )

        condition = eligible("NEW" if new else "OLD")
        if operation == "UPDATE":
            condition = f"({condition} OR {eligible('NEW')})"
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS context_track_{operation.lower()}
            AFTER {operation} ON raw_events WHEN {condition}
            BEGIN
                INSERT INTO context_changes(raw_id, old_source, old_project, old_start, old_session)
                VALUES ({values});
            END""")
    conn.execute(f"""CREATE TRIGGER IF NOT EXISTS context_prune AFTER INSERT ON context_changes
        WHEN NEW.seq % 1024 = 0 AND NEW.seq > {RETENTION}
        BEGIN
            DELETE FROM context_changes WHERE seq <= NEW.seq - {RETENTION};
        END""")


def digest(*parts: Any) -> str:
    return hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


class Cursor:
    def __init__(self, conn: sqlite3.Connection, scope: str):
        self.scope = scope
        self._key = conn.execute(
            "SELECT secret FROM context_cursor_key WHERE singleton=1"
        ).fetchone()[0]
        self.high = conn.execute("SELECT COALESCE(MAX(seq),0) FROM context_changes").fetchone()[0]
        self.low = (
            conn.execute("SELECT COALESCE(MIN(seq),1) FROM context_changes").fetchone()[0] - 1
        )

    def encode(self, **kwargs: Any) -> str:
        payload = json.dumps([1, self.scope, kwargs], separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(
            hmac.digest(self._key, payload, "sha256") + payload
        ).decode()

    def decode(self, token: str) -> dict[str, Any]:
        try:
            if len(token) > 4096:
                raise ValueError
            data = base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True)
            if base64.urlsafe_b64encode(data).decode() != token:
                raise ValueError
            signature, payload = data[:32], data[32:]
            if not hmac.compare_digest(signature, hmac.digest(self._key, payload, "sha256")):
                raise ValueError
            version, scope, state = json.loads(payload)
            if version != 1 or scope != self.scope or not self.low <= state["seq"] <= self.high:
                raise ValueError
            return state
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise Resnapshot(
                "The context cursor expired or its scope changed. Start a fresh inventory."
            ) from exc
