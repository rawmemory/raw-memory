"""Classify Codex file changes using enrolled cursors only. Never open an old path."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import NamedTuple

from . import capture_audit as audit
from .ai_chat.collector import _CODEX_SESSION_UUID_RE

FIELDS = (
    "active_files", "archived_files", "compressed_files", "unverified_user_turns",
    "compressed_matching_cursors", "compressed_changed_cursors", "compressed_unverified_cursors",
    "moved_rollout_candidates", "unconfirmed_path_changes", "indexed_only_enrolled_session",
)


class _Position(NamedTuple):
    inode: int
    size: int
    mtime: int
    boundary: str
    session: str
    turns: int
    lines: int
    last_ms: int


def _cursor(db: sqlite3.Connection, key: str) -> _Position | None:
    row = audit._position(db, "ai_chat", key)
    if not row or row["byte_offset"] != row["file_size"]:
        return None
    try:
        cursor = json.loads(row["cursor_json"] or "{}")
        state = cursor["state"]
        result = _Position(
            row["inode"], row["file_size"], row["mtime_ns"], cursor["boundary"],
            state["session_id"], state["turn_index"], state["line_no"], state["last_ts_ms"],
        )
        if (cursor.get("malformed") or not isinstance(result.session, str) or not result.session
                or not isinstance(result.boundary, str) or not re.fullmatch("[a-f0-9]{64}", result.boundary)
                or any(type(n) is not int or n <= 0 for n in (*result[:3], result.lines, result.last_ms))
                or type(result.turns) is not int or not 0 <= result.turns <= result.lines):
            return None
        return result
    except (ValueError, KeyError, TypeError, RecursionError):
        return None


def classify(root: Path, db: sqlite3.Connection, paths: set[Path], unseen: set[str], stats: Counter) -> None:
    """Repacking can preserve turn counts without proving the same contents.

    A UUID match alone never clears a missing-file warning. For a move we
    additionally require a matching inode, size, mtime and header/tail proof.
    Current source content is still scored independently for every turn.
    """
    compressed, sessions = {}, {}
    for path in paths:
        current = f"codex:{path}"
        if path.suffix in (".zst", ".zstd"):
            compressed[f"codex:{path.with_suffix('')}"] = current
        if match := _CODEX_SESSION_UUID_RE.search(path.name):
            sessions[match[1].lower()] = current
    for index, key in enumerate(tuple(unseen)):
        if index % 128 == 0:
            audit._check(root, "ai_chat")
        if replacement := compressed.get(key):
            stats["compressed_replacement_candidates"] += 1
            old, new = _cursor(db, key), _cursor(db, replacement)
            if old and new:
                field = "compressed_matching_cursors" if old[4:] == new[4:] else "compressed_changed_cursors"
            else:
                field = "compressed_unverified_cursors"
            stats[field] += 1
            unseen.remove(key)
        elif (match := _CODEX_SESSION_UUID_RE.search(key.rpartition("/")[2])) and (
            current := sessions.get(match[1].lower())
        ):
            old = _cursor(db, key)
            if old and old.session.lower() == match[1].lower() and old == _cursor(db, current):
                stats["moved_rollout_candidates"] += 1
                unseen.remove(key)
            else:
                stats["unconfirmed_path_changes"] += 1
