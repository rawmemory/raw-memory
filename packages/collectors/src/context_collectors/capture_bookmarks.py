"""Current Chromium bookmark checkpoint receipts, separate from dated visits.

The collector already stores salted-by-profile page references and digests of
bookmark metadata. Only check those for an unchanged, enrolled generation.
The diagnostic never opens the bookmark JSON or follows paths from SQLite.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter

from context_hub.raw_log import native_key

from .browser import (
    BrowserProfileSource,
    _bookmark_digest,
    _bookmark_proof,
    _bookmark_signature,
    _bookmark_stat,
)
from .runtime import default_device_id

ITEMS = ("matched", "withdrawn", "pending", "missing", "unverified")
FIELDS = ("compared_profiles", "unavailable_profiles", "changed_profiles", "items", *ITEMS, "device_id_only")


def _receipt(db: sqlite3.Connection, src: BrowserProfileSource, sid: str, proof: list[str],
             device: str, now: int, withdrawals: bool) -> str:
    connector = f"read-for-agent/{src.browser}-bookmarks"
    row = db.execute(
        """SELECT deleted,device_id,kind,valid_until,t_start,privacy_tier,
                  CASE WHEN deleted=0 AND (valid_until IS NULL OR valid_until>?)
                       THEN json_extract(event_json,'$.context') END,
                  CASE WHEN deleted=0 AND (valid_until IS NULL OR valid_until>?)
                       THEN json_extract(event_json,'$.content.title') END,
                  CASE WHEN deleted=0 AND (valid_until IS NULL OR valid_until>?)
                            AND json_type(event_json,'$.device_id')='text'
                       THEN json_extract(event_json,'$.device_id') END
           FROM raw_events WHERE source='browser' AND connector=? AND source_id=?""",
        (now, now, now, connector, sid),
    ).fetchone()
    if not row:
        if withdrawals:
            key = native_key({"source": "browser", "provenance": {"connector": connector, "source_id": sid}})
            if db.execute("SELECT 1 FROM replay_tombstones WHERE key=?", (key,)).fetchone():
                return "withdrawn"
        return "missing"
    deleted, device_id, kind, expiry, stamp, tier, context, title, archived_device = row
    if kind != "bookmark":
        return "unverified"
    if deleted or (expiry is not None and expiry <= now):
        return "withdrawn" if device == device_id else "unverified"
    ctx = json.loads(context or "{}")
    if (not isinstance(ctx, dict) or ctx.get("profile_ref") != src.profile_ref
            or not isinstance(ctx.get("folder"), str) or not isinstance(title, str)
            or ctx.get("time_source") not in {"bookmark_date_added", "file_mtime"}
            or ctx.get("page_ref") != proof[0]):
        return "unverified"
    if _bookmark_proof(ctx, title, tier, stamp) != proof:
        return "unverified"
    # A legacy index can still name the current device after a receipt changed.
    if not all(isinstance(value, str) and value.strip() for value in (device, device_id, archived_device)):
        return "unverified"
    if device != device_id or device != archived_device:
        return "device_id_only"
    return "matched"


def snapshot(
    db: sqlite3.Connection, src: BrowserProfileSource, cp: sqlite3.Row, policy: dict, namespace: str,
) -> Counter:
    """Return only aggregate integers. Fail closed for a changed policy or file."""
    unavailable = Counter(unavailable_profiles=1)
    changed = Counter(changed_profiles=1)
    try:
        cursor = json.loads(cp["cursor_json"] or "{}")
        scope = _bookmark_digest(policy.get("blocked_domains"), policy.get("local_only_domains"),
                                 namespace, src.profile_ref)
        if (not src.bookmarks_path or not isinstance(cursor, dict) or cursor.get("paused")
                or cursor.get("scope") != scope):
            return unavailable
        state, pending = cursor.get("state"), cursor.get("pending", [])
        if (not isinstance(state, dict) or len(state) != cursor.get("bookmarks")
                or not isinstance(pending, list) or not all(isinstance(k, str) and k in state for k in pending)
                or len(set(pending)) != len(pending)):
            return unavailable
        before = _bookmark_stat(src.bookmarks_path)
        if (before.st_ino != cp["inode"] or before.st_size != cp["file_size"]
                or before.st_mtime_ns != cp["mtime_ns"]
                or before.st_ctime_ns != cursor.get("ctime_ns", before.st_ctime_ns)):
            return changed
        counts = Counter(compared_profiles=1, items=len(state))
        device = default_device_id()
        now = time.time_ns() // 1_000_000
        withdrawals = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='replay_tombstones'"
        ).fetchone())
        waiting = set(pending)
        for sid, proof in state.items():
            if (not re.fullmatch(r"[a-f0-9]{24}", sid)
                    or not isinstance(proof, list) or len(proof) != 3
                    or not all(isinstance(d, str) and re.fullmatch(r"(?:hist-)?[a-f0-9]{24}", d) for d in proof)):
                return unavailable
            outcome = "pending" if sid in waiting else _receipt(db, src, sid, proof, device, now, withdrawals)
            if outcome == "device_id_only":
                counts["unverified"] += 1
            counts[outcome] += 1
        if _bookmark_signature(_bookmark_stat(src.bookmarks_path)) != _bookmark_signature(before):
            return changed
        return counts
    except (OSError, ValueError, TypeError, RecursionError):
        return unavailable
