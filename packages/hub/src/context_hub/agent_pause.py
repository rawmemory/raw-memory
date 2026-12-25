"""Read-only local Agent injection flag. Never load client configuration on this path."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

PAUSE_SNAPSHOT_FILENAME = "agent_pause_snapshot.json"


def _unique(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(fields)
    if len(obj) != len(fields):
        raise ValueError("Duplicate pause setting")
    return obj


def read_pause_snapshot(root: Path) -> dict[str, Any] | None:
    """Return None for an untrustworthy snapshot. Only absence or explicit false permits injection."""
    path = Path(root).expanduser() / PAUSE_SNAPSHOT_FILENAME
    try:
        before = path.lstat()
    except FileNotFoundError:
        return {"paused": False}
    except OSError:
        return None
    if not stat.S_ISREG(before.st_mode):
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "r", encoding="utf-8") as source:
            if not os.path.samestat(before, os.fstat(source.fileno())):
                return None
            data = json.load(source, object_pairs_hook=_unique)
        if not os.path.samestat(before, path.lstat()):
            return None
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or type(data.get("paused")) is not bool:
        return None
    # Resume removes the file. Only the bare legacy flag denotes an explicit opt-in.
    # A false flag alongside restore data must never reopen reads or be overwritten.
    if not data["paused"] and len(data) != 1:
        return None
    return data


def paused(root: Path) -> bool:
    snapshot = read_pause_snapshot(root)
    return snapshot is None or snapshot["paused"]


def paused_result(action: str | None = None) -> dict[str, Any]:
    """Return no payload. Keep the local review client's explicit state contract."""
    if action in ("reviews", "review_candidates"):
        return {"paused": True, "state": "paused", "items": []}
    return {"paused": True, "items": []}
