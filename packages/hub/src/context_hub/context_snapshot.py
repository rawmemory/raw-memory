"""Read-only adapter for pre-stream installations. No index migration or durable changes."""

from __future__ import annotations

import secrets
from contextlib import contextmanager
from pathlib import Path

from .replay_guards import import_legacy_gaps
from .store import HubStore


class ReadSource(HubStore):
    """Read older installations with a per-run cursor and no migration.

    SQLite opens the real database in mode=ro. All compatibility tables live
    on the connection's temp schema. Rescan from scratch after a completed pass
    because pre-upgrade installations have no committed mutation log.
    """

    def __init__(self, source: Path):
        self._key = secrets.token_bytes(32)
        super().__init__(source, read_only=True)

    @contextmanager
    def read_snapshot(self):
        nested = self._read_snapshot.conn is not None
        with super().read_snapshot() as db:
            if not nested:
                db.execute("PRAGMA query_only=OFF")
                db.execute("CREATE TEMP TABLE context_cursor_key(singleton INTEGER,secret BLOB)")
                db.execute("INSERT INTO temp.context_cursor_key VALUES(1,?)", (self._key,))
                db.execute("""CREATE TEMP TABLE context_changes(seq INTEGER PRIMARY KEY,
                    raw_id TEXT, old_source TEXT, old_project TEXT, old_start INTEGER,
                    old_session TEXT)""")
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='conversation_boundaries'"
                ).fetchone():
                    db.execute("""CREATE TEMP TABLE conversation_boundaries(
                        thread TEXT, at_ms INTEGER, ordinal INTEGER,
                        PRIMARY KEY(thread, at_ms, ordinal)) WITHOUT ROWID""")
                    import_legacy_gaps(db)
                db.execute("PRAGMA query_only=ON")
            yield db
