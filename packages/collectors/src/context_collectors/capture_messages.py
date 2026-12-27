"""Compare only an explicitly selected, already ingested local message export."""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from pathlib import Path

from context_hub.cloud_files import local_file_stat, safe_directory
from context_hub.intake_boundary import masked_identity
from context_hub.raw_log import native_key

from . import capture_audit as audit
from .chat import _archive_signature, parse_chat_export_file


def _verify(
    db: sqlite3.Connection, events: dict[tuple[str, str, str], tuple[str, int]],
    root: Path, counts: Counter, stats: Counter,
) -> None:
    """Check the indexed identity, kind and timestamp, never a body or a session label."""
    tombstones = db.execute("SELECT 1 FROM sqlite_master WHERE name='replay_tombstones'").fetchone()
    now = time.time_ns() // 1_000_000
    for index, ((source, connector, sid), (kind, stamp)) in enumerate(events.items()):
        if index % 128 == 0:
            audit._check(root, "chat")
        row = db.execute(
            """SELECT kind,t_start,deleted FROM raw_events
               WHERE source=? AND connector=? AND source_id=? AND
                     (deleted=1 OR valid_until IS NULL OR valid_until>?)""",
            (source, connector, sid, now),
        ).fetchone()
        deleted = None
        if row:
            if row["deleted"] == 1 or (row["kind"], row["t_start"]) == (kind, stamp):
                deleted = row["deleted"]
            else:
                stats["identity_conflicts"] += 1
        elif tombstones:
            key = native_key({"source": source, "provenance": {"connector": connector, "source_id": sid}})
            if db.execute("SELECT 1 FROM replay_tombstones WHERE key=?", (key,)).fetchone():
                deleted = 1
        audit._record(counts, deleted, False)


def compare(root: Path, path: Path, start: int, end: int) -> dict:
    """A single archive can confirm only its own receipt. Never discover watch folders."""
    path = path.expanduser().absolute()
    key = f"chat:{path}"
    counts, stats = audit._counts(), Counter(compared=0)
    result = {"collector": "im", "unit": "archive_message_identity", "since_ms": start, "through_ms": end,
              "status": "no_comparable_source", "counts": counts, "sources": stats}
    audit._check(root, "chat")
    with audit._read_index(root) as db:
        checkpoint = audit._position(db, "chat", key)
    if checkpoint is None:
        stats["untracked"] += 1
        return result
    cursor = json.loads(checkpoint["cursor_json"])
    if (not isinstance(cursor, dict) or type(cursor.get("validated_ctime_ns")) is not int
            or type(cursor.get("events")) is not int):
        stats["legacy"] += 1
        return result
    before = local_file_stat(path) if safe_directory(path.parent) else None
    if not before or (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        checkpoint["inode"], checkpoint["file_size"], checkpoint["mtime_ns"], cursor["validated_ctime_ns"]
    ):
        stats["pending_or_changed"] += 1
        return result
    audit._check(root, "chat")
    parsed = parse_chat_export_file(path, require_complete=True)
    if len(parsed) != cursor["events"]:
        stats["incomplete_read"] += 1
        return result
    seen = {}
    for event in parsed:
        if start <= event.t_start <= end:
            ident = (event.source, event.provenance.connector, masked_identity(event.provenance.source_id))
            observation = (event.kind, event.t_start)
            if ident in seen:
                stats["duplicate" if seen[ident] == observation else "identity_conflicts"] += 1
            else:
                seen[ident] = observation
    del parsed
    with audit._read_index(root) as db:
        db.execute("BEGIN")
        if checkpoint != audit._position(db, "chat", key):
            raise OSError("Archive checkpoint changed")
        _verify(db, seen, root, counts, stats)
    after = local_file_stat(path)
    if not after or _archive_signature(after) != _archive_signature(before):
        raise OSError("Archive changed during comparison")
    audit._check(root, "chat")
    result["status"] = "compared"
    stats["compared"] = 1
    return result
