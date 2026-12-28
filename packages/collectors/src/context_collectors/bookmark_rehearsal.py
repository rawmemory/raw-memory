"""Owner-invoked, count-only bookmark device correction on a disposable index.

Only the projection in :memory: is writable. The projection has no event
bodies or paths and is never saved to disk.
"""
from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter
from contextlib import closing, suppress
from pathlib import Path

from context_hub.raw_log import REVISION, RawLog

from . import capture_audit as audit
from . import capture_bookmarks as bookmarks
from .browser import BrowserHistoryCollector
from .runtime import default_device_id


def _receipts(db, collector, policy):
    keys = Counter()
    device = default_device_id()
    now = time.time_ns() // 1_000_000
    pending = 0
    for src in collector._sources():
        if src.engine != "chromium":
            continue
        location = src.bookmarks_path or src.db_path.with_name("Bookmarks")
        key = f"browser_bookmarks:{src.browser}:{src.profile}:{location}"
        checkpoint = audit._position(db, collector.name, key)
        if checkpoint is None:
            continue
        owner = audit._position(db, collector.name, f"browser_profile_owner:{src.browser}:{src.profile}")
        ref = json.loads(owner["cursor_json"]).get("profile_ref") if owner else None
        scope = src.profile_ref if ref and ref != src.profile_ref else ""
        counts = bookmarks.snapshot(db, src, checkpoint, policy, scope)
        if not counts["compared_profiles"]:
            pending += 1
            continue
        cursor = json.loads(checkpoint["cursor_json"])
        waiting = set(cursor.get("pending", []))
        for sid, proof in cursor["state"].items():
            if sid not in waiting and bookmarks._receipt(
                db, src, sid, proof, device, now, True,
            ) == "device_id_only":
                keys[f"read-for-agent/{src.browser}-bookmarks", sid] += 1
    return keys, pending


def _verified(log, candidates):
    # Compare the latest L0 edition itself. A matching title or timestamp
    # alone cannot establish device ownership. Reject tied, conflicting heads.
    latest, conflicts = {}, set()
    for path in log._iter_bucket_paths():
        if path.name != "browser.jsonl":
            continue
        if not audit._local(path):
            raise ValueError
        for event in log._records(path):
            eid = event["id"]
            if eid not in candidates:
                continue
            revision = event["provenance"].get("extra", {}).pop(REVISION, 1)
            rank = revision, event["t_observed"]
            if not all(type(n) is int and n > 0 for n in rank):
                raise ValueError
            if eid not in latest or rank > latest[eid][0]:
                latest[eid] = rank, event
                conflicts.discard(eid)
            elif rank == latest[eid][0] and event != latest[eid][1]:
                conflicts.add(eid)
    denied = log.deleted_ids() | conflicts
    with suppress(FileNotFoundError):
        denied.update(record["id"] for record in log._records(log.privacy_overrides_path))
    return {eid for eid, (_, event) in latest.items() if eid not in denied and event == candidates[eid]}


def _exercise(rows, approved: set[str]) -> dict:
    # Replay the actual index projection in memory. Never accept a writable
    # path, a caller-provided connection, or a previously approved plan.
    repair = """UPDATE receipt SET device_id=archived WHERE device_id<>archived
                AND id IN (SELECT id FROM approved)"""
    with closing(sqlite3.connect(":memory:")) as replica, replica:
        replica.execute("CREATE TABLE receipt(id TEXT PRIMARY KEY, device_id TEXT, archived TEXT)")
        replica.executemany("INSERT INTO receipt VALUES(?,?,?)", rows)
        replica.execute("CREATE TABLE approved(id TEXT PRIMARY KEY)")
        replica.executemany("INSERT INTO approved VALUES(?)", ((key,) for key in approved))
        changed = replica.execute(repair).rowcount
        serialized = replica.serialize()
    with closing(sqlite3.connect(":memory:")) as reopened:
        reopened.deserialize(serialized)
        actual = dict(reopened.execute("SELECT id,device_id FROM receipt"))
        expected = {key: new if key in approved else old for key, old, new in rows}
        remaining = reopened.execute("SELECT count(*) FROM receipt WHERE device_id IS NOT archived").fetchone()[0]
        repeated = reopened.execute(repair).rowcount
        if actual != expected or changed != len(approved) or repeated:
            raise ValueError
    return {"before": len(rows), "changed_in_copy": changed, "after_reopen": remaining, "repeat_updates": repeated}


def rehearse(root: Path) -> dict:
    audit._check(root, "browser")
    collector = BrowserHistoryCollector(data_dir=root, read_only_config=True)
    policy = collector._load_policy()
    if policy.get("config_error") or not policy.get("sync_bookmarks"):
        raise ValueError
    device = default_device_id()
    rows, candidates, reasons = [], {}, Counter()
    with audit._read_index(root) as db:
        db.execute("BEGIN")
        keys, pending = _receipts(db, collector, policy)
        for row in db.execute("""SELECT id,device_id,connector,source_id,event_json,privacy_tier
            FROM raw_events WHERE source='browser' AND kind='bookmark' AND deleted=0
            AND (valid_until IS NULL OR valid_until>?) AND device_id<>?""", (time.time_ns() // 1_000_000, device)):
            event = json.loads(row["event_json"])
            archived = event.get("device_id")
            if archived == row["device_id"]:
                continue
            rows.append((row["id"], row["device_id"], archived if isinstance(archived, str) else None))
            origin = event["provenance"]
            key = row["connector"], row["source_id"]
            if row["privacy_tier"] != "shareable" or event["privacy"]["tier"] != "shareable":
                reasons["restricted"] += 1
            elif (not device.strip() or not row["device_id"].strip() or keys[key] != 1
                  or archived != device or event["id"] != row["id"]
                  or (origin["connector"], origin["source_id"]) != key):
                reasons["unconfirmed_receipt"] += 1
            else:
                candidates[row["id"]] = event
        verified = _verified(RawLog(root / "raw", create=False), candidates)
        reasons["unconfirmed_archive"] = len(candidates) - len(verified)
        audit._check(root, "browser")
        if (collector._load_policy() != policy or default_device_id() != device
                or _receipts(db, collector, policy) != (keys, pending)):
            raise ValueError
    return {**_exercise(rows, verified),
            "skipped": dict(reasons), "unavailable_profiles": pending}
