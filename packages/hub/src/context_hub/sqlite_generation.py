"""Change tokens for live SQLite databases, without bypassing SQLite's file locks."""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path


def database_generation(path: str | Path) -> tuple[int, ...] | None:
    # Never open/close SQLite files behind the VFS. On POSIX an unrelated
    # close can drop process locks and leave a pooled reader on stale pages.
    try:
        db = os.lstat(path)
        if not stat.S_ISREG(db.st_mode):
            return None
        generation = (db.st_dev, db.st_ino, db.st_size, db.st_mtime_ns)
        try:
            wal = os.lstat(f"{path}-wal")
        except FileNotFoundError:
            return generation
        if not stat.S_ISREG(wal.st_mode):
            return None
        # SQLite can recreate an empty WAL on every clean open. A nonempty
        # WAL's ctime changes even when a writer restores the prior mtime.
        if not wal.st_size:
            return generation
        return (*generation, wal.st_dev, wal.st_ino, wal.st_size, wal.st_mtime_ns, wal.st_ctime_ns)
    except OSError:
        return None


def file_token_for_conn(conn: sqlite3.Connection, db_resolved: str) -> tuple[int, ...] | None:
    """Return a token comparable across fresh connections to the same file."""
    try:
        schema = int(conn.execute("PRAGMA schema_version").fetchone()[0] or 0)
    except sqlite3.Error:
        return None
    generation = database_generation(db_resolved)
    return (schema, *generation) if generation else None
