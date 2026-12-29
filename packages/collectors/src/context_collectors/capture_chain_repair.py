"""Local, explicitly confirmed repair of verified, active search projections.

A read transaction prepares the complete plan. Hold a writer only for the
replacement and verification. Never run application startup or replay L0.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from context_hub.archive_repair import _blocked
from context_hub.atomic_io import DEFAULT_MAX_JSON_DICT_BYTES, read_regular_bytes_bounded
from context_hub.blob_store import MAX_BLOB_BYTES
from context_hub.cloud_files import safe_directory
from context_hub.intake_boundary import masked_identity
from context_hub.models import now_ms
from context_hub.privacy import resolve_privacy_tier
from context_hub.project_search import current_anchors
from context_hub.store import HubStore

from . import capture_audit as audit
from . import capture_chain as chain
from .capture_chain_files import Archive, Changed, LimitExceeded, decode, fingerprint

_MAX_REPAIRS = 100
_MAX_BYTES = 32 << 20


def _scope(root, source, connector):
    from context_eval.plugin_manager import ACTIVE_CORE_NAMESPACES, PLUGIN_ID_RE, PluginManager

    policy = chain._permissions(root, source)
    if source == "notes.manual":
        return policy, "native"
    # Other native sources have their own exclusions and retention policies.
    if source in ACTIVE_CORE_NAMESPACES or not PLUGIN_ID_RE.fullmatch(connector):
        raise audit._Blocked
    pm = PluginManager(root)
    folder = pm._plugin_dir(connector)
    if not safe_directory(folder):
        raise audit._Blocked
    fingerprint(pm.state_path)
    state = decode(read_regular_bytes_bounded(pm.state_path, max_bytes=DEFAULT_MAX_JSON_DICT_BYTES)[0])
    fingerprint(folder / "manifest.json")
    manifest = pm._load_manifest(folder)
    if (manifest.id != connector or manifest.source_namespace != source
            or state.get("privacy_overrides", {}).get(connector) not in (None, "shareable")):
        raise audit._Blocked
    blocked, _, stamp = pm._capture_context(manifest, state)
    if blocked or not stamp:
        raise audit._Blocked
    return policy, stamp


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _collect(db, archive, connector, since, through):
    rules = [dict(r) for r in db.execute("SELECT * FROM privacy_rules ORDER BY priority, id")]
    targets = {}
    budget = _MAX_BYTES

    def candidate(row, event, body):
        nonlocal budget
        rid = row["id"]
        if (row["privacy_tier"] != "shareable" or row["curation_tier"] == "tool_trace"
                or event["privacy"].get("pii_tags")
                or any(value and masked_identity(value) != value for value in (
                    row["title"], body, row["event_json"], row["project"],
                ))):
            return
        full = {**event, "content": {**event["content"], "text": body}}
        if resolve_privacy_tier(full, rules)[0] != "shareable":
            return
        budget -= len(body.encode())
        if len(targets) >= _MAX_REPAIRS or budget < 0:
            raise LimitExceeded
        anchors = current_anchors(event.get("anchors"), row["project"])
        header = f"{row['title']}\n{row['project'] or ''}\n{' '.join(anchors)}"
        docs = HubStore._build_canonical_raw_fts_rows(rid, body, header=header)
        chunks = HubStore._build_raw_chunk_fts_rows(
            rid, body, title=row["title"], project=row["project"], privacy_tier=row["privacy_tier"],
            has_blob=bool(row["body_blob_sha256"]),
        )
        budget -= sum(len(r[-1].encode()) for r in docs + chunks)
        if budget < 0:
            raise LimitExceeded
        targets[rid] = (row, event, body, docs, chunks)

    result, expiry = chain._compare(
        db, archive, connector, since, through, now_ms(), on_mismatch=candidate,
    )
    return targets, rules, result, expiry


def _current(db, targets):
    """Read just the owner key column of FTS content, once per table and outside the write lock.

    The rowid tracker is itself repairable. A stale tracker, missing tracker,
    or legacy document mixed with modern rows must not hide duplicate tails.
    """
    by_key = {rid: {table: [] for table in chain._FTS} for rid in targets}
    keys = json.dumps(sorted(targets))
    snapshot = []
    for table in chain._FTS:
        for rowid, rid in db.execute(
            f"SELECT id,c0 FROM {table}_content WHERE c0 IN (SELECT value FROM json_each(?)) ORDER BY id", (keys,),
        ):
            if len(snapshot) >= chain._MAX_ITEMS:
                raise LimitExceeded
            by_key[rid][table].append(rowid)
            data = db.execute(f"SELECT * FROM {table} WHERE rowid=?", (rowid,)).fetchone()
            if not data or data["raw_id"] != rid:
                raise Changed
            snapshot.append((table, rowid, _digest(tuple(data))))
    tracked = db.execute(
        """SELECT raw_id,tbl,fts_rowid FROM raw_fts_rowids
           WHERE raw_id IN (SELECT value FROM json_each(?)) ORDER BY raw_id,tbl,fts_rowid LIMIT ?""",
        (keys, chain._MAX_ITEMS + 1),
    ).fetchall()
    if len(tracked) > chain._MAX_ITEMS or any(r[1] not in chain._FTS for r in tracked):
        raise LimitExceeded
    return by_key, _digest([snapshot, list(map(tuple, tracked))])


def _writes(action, table, _column, schema, trigger):
    if (action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_INSERT, sqlite3.SQLITE_DELETE)
            and (schema != "main" or trigger or table not in _WRITABLE)):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


_WRITABLE = {"raw_fts_rowids"} | {
    table + suffix for table in chain._FTS
    for suffix in ("", "_content", "_docsize", "_data", "_idx", "_config")
}


def _replace(db, root, targets, by_key):
    # Do not reuse the fast-path delete. It intentionally stops at successful
    # tracker hits, which would leave mixed legacy untracked duplicates intact.
    with closing(HubStore(root, _index_repair=True)) as hub:
        for rid, tables in by_key.items():
            for table, ids in tables.items():
                for rowid in ids:
                    cur = db.execute(f"DELETE FROM {table} WHERE rowid=? AND raw_id=?", (rowid, rid))
                    if cur.rowcount != 1:
                        raise Changed
            db.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (rid,))
        for rid, (row, event, body, docs, chunks) in targets.items():
            hub._insert_raw_fts_rows(db, rid, docs, chunks)
            if chain._fts(db, row, event, body, Counter()) != "fts_checked":
                raise Changed


def _database(path):
    if not audit._available_database(path) or Path(f"{path}-journal").exists():
        raise Changed
    wal, shm = Path(f"{path}-wal"), Path(f"{path}-shm")
    if wal.exists() != shm.exists():
        raise Changed
    if wal.exists():
        fingerprint(wal)
        fingerprint(shm)
    return fingerprint(path)[:2]


def repair(root: Path, *, source: str, connector: str, since_ms: int, through_ms: int,
           confirm: str | None = None) -> dict:
    """Return an aggregate-only dry run or revalidate and apply that exact plan."""
    if not chain._valid_scope(source, connector, since_ms, through_ms, now_ms()) or (
        confirm is not None and (not isinstance(confirm, str) or not re.fullmatch("[0-9a-f]{64}", confirm))
    ):
        return {"status": "invalid_request"}
    try:
        database = root / "hub.sqlite3"
        if not safe_directory(root / "raw") or not audit._available_database(database):
            return {"status": "archive_unavailable"}
        identity = _database(database)
        policy = _scope(root, source, connector)

        def check():
            if _scope(root, source, connector) != policy or _database(database) != identity:
                raise Changed

        archive = Archive(root, source, check)
        connection = audit._read_index(root) if confirm is None else closing(sqlite3.connect(
            database.absolute().as_uri() + "?mode=rw", uri=True, timeout=2, isolation_level=None,
        ))
        with connection as db:
            db.row_factory = sqlite3.Row
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BLOB_BYTES)
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            generation = db.execute("PRAGMA data_version").fetchone()[0]
            if _blocked(db, root, live=confirm is not None):
                raise audit._Blocked
            targets, rules, result, expiry = _collect(db, archive, connector, since_ms, through_ms)
            count = len(targets)
            if targets:
                by_key, previous = _current(db, targets)
                token = _digest([
                    "capture-fts-repair-v1", identity, source, connector, since_ms, through_ms, rules, previous,
                    [sorted((str(k), v) for k, v in policy[0].items()), policy[1]],
                    sorted((str(k), v) for k, v in archive.files.items()),
                    [(rid, _digest(dict(row)), _digest([docs, chunks]))
                     for rid, (row, _, _, docs, chunks) in sorted(targets.items())],
                ])
            db.rollback()

            def verify():
                check()
                if (not archive.unchanged() or db.execute("PRAGMA data_version").fetchone()[0] != generation
                        or (expiry is not None and expiry <= now_ms())):
                    raise Changed

            verify()
            if not count:
                if confirm is not None:
                    return {"status": "stale_plan"}
                return {"status": "clean" if result["status"] == "observed_match" else "review", "eligible": 0}
            if confirm is None:
                return {"status": "preview", "eligible": count, "confirmation": token}
            if confirm != token:
                return {"status": "stale_plan"}
            db.execute("PRAGMA query_only=OFF")
            db.execute("BEGIN IMMEDIATE")
            verify()
            if _blocked(db, root):
                raise audit._Blocked
            db.set_authorizer(_writes)
            _replace(db, root, targets, by_key)
            verify()
            db.commit()
            return {"status": "repaired", "repaired": count}
    except audit._Blocked:
        return {"status": "disabled_or_paused"}
    except Changed:
        return {"status": "archive_changed"}
    except LimitExceeded:
        return {"status": "limit_exceeded"}
    except Exception:
        return {"status": "repair_failed"}
