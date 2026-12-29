"""Local owner audit of an *external* population against one connector.

A manifest is produced independently of Hub ingestion, never from raw_events.
Only fixed counters leave this module. No auth, source discovery, sync or replay.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path

from context_hub.atomic_io import read_regular_bytes_bounded
from context_hub.blob_store import BlobStore
from context_hub.cloud_files import local_file_stat, safe_directory
from context_hub.context_changes import digest
from context_hub.evidence_visibility import ordinary_source

from . import capture_audit as audit
from .capture_coverage import _check_selection

_MAX_BYTES = 32 * 1024 * 1024
_MAX_ITEMS = 100_000
_DIGEST = re.compile("[0-9a-f]{64}")
_HEADER = {"schema", "source", "connector", "since_ms", "through_ms", "snapshot_ms", "complete", "total", "items"}
_FIELDS = {"body_sha256", "title_sha256", "window_title_sha256"}
_RESULTS = (
    "matched", "missing", "time_mismatch", "kind_mismatch", "version_mismatch",
    "content_mismatch", "content_unavailable", "unverified_fields", "unexpected_withdrawal", "unexpected_expiry",
    "excluded", "withdrawn", "expired", "unverified_withdrawal", "unverified_expiry",
    "retained_against_policy", "index_only", "duplicate_index", "duplicate_reference",
)


def _strict_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _name(value, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value


def _fingerprint(path: Path) -> tuple:
    st = local_file_stat(path)
    if st is None:
        raise ValueError
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _load(path: Path, now: int) -> tuple[dict, tuple]:
    if not safe_directory(path.parent):
        raise ValueError
    stamp = _fingerprint(path)
    data, info = read_regular_bytes_bounded(path, max_bytes=_MAX_BYTES)
    if (info.st_dev, info.st_ino, len(data)) != stamp[:3] or stamp != _fingerprint(path):
        raise ValueError
    doc = json.loads(data.decode("utf-8"), object_pairs_hook=_strict_object)
    if not isinstance(doc, dict) or set(doc) != _HEADER or doc["schema"] != "capture-reference-v1":
        raise ValueError
    start, end = doc["since_ms"], doc["through_ms"]
    if (type(start) is not int or type(end) is not int or type(doc["snapshot_ms"]) is not int
            or not 0 < start <= end <= doc["snapshot_ms"] <= now
            or end - start > 90 * audit.DAY or type(doc["complete"]) is not bool
            or type(doc["total"]) is not int or not 0 <= doc["total"] < 2**63
            or not _name(doc["connector"], 256) or not _name(doc["source"], 100)
            or not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*", doc["source"])
            or not ordinary_source(doc["source"])
            or not isinstance(doc["items"], list) or len(doc["items"]) > _MAX_ITEMS):
        raise ValueError
    for item in doc["items"]:
        if (not isinstance(item, dict) or not isinstance(item.get("key"), str)
                or not _DIGEST.fullmatch(item["key"])):
            raise ValueError
        if item.get("state") in ("excluded", "withdrawn", "expired"):
            if set(item) != {"key", "state"}:
                raise ValueError
            continue
        if (item.get("state") != "expected" or type(item.get("t_start")) is not int
                or not start <= item["t_start"] <= end or not _name(item.get("kind"), 100)
                or set(item) - _FIELDS - {"key", "state", "kind", "t_start", "version"}
                or ("version" in item and not _name(item["version"], 256))
                or not _FIELDS.intersection(item)):
            raise ValueError
        for field in _FIELDS.intersection(item):
            if not isinstance(item[field], str) or not _DIGEST.fullmatch(item[field]):
                raise ValueError
        if (doc["source"] == "window") != ("window_title_sha256" in item):
            raise ValueError
        if item["kind"] in {"page_read", "chat_turn", "copy", "transcript_segment", "message"} and (
            "body_sha256" not in item
        ):
            raise ValueError
    return doc, stamp


def _match(db: sqlite3.Connection, row: sqlite3.Row, item: dict, blobs: BlobStore) -> str:
    if row["t_start"] != item["t_start"]:
        return "time_mismatch"
    if row["kind"] != item["kind"]:
        return "kind_mismatch"
    # Do not materialize content on withdrawn, expired or unlisted events.
    # A title-only check must not read the inline text.
    row = db.execute("""SELECT title, body_blob_sha256, body_char_len,
                        CASE WHEN ? AND body_blob_sha256 IS NULL THEN body_text END AS inline,
                        CASE WHEN ? THEN json_extract(event_json,'$.context.window_title') END AS window_title,
                        json_extract(event_json,'$.provenance.version') AS source_version
                        FROM raw_events WHERE id=?""",
                     ("body_sha256" in item, "window_title_sha256" in item, row["id"])).fetchone()
    if "version" in item and item["version"] != row["source_version"]:
        return "version_mismatch"
    for field in sorted(_FIELDS.intersection(item)):
        if field == "body_sha256":
            sha = row["body_blob_sha256"]
            if sha is not None:
                if (not isinstance(sha, str) or not _DIGEST.fullmatch(sha)
                        or not safe_directory(blobs.root / sha[:2])
                        or not local_file_stat(blobs.root / sha[:2] / (sha + ".txt"))):
                    return "content_unavailable"
                value = blobs.verify_blob_text(sha, max_bytes=_MAX_BYTES)
            else:
                value = row["inline"]
        else:
            value = row["window_title" if field == "window_title_sha256" else "title"]
        if not isinstance(value, str) or not value.strip():
            return "content_unavailable"
        if hashlib.sha256(value.encode()).hexdigest() != item[field]:
            return "content_mismatch"
    # Focus bodies are synthetic descriptions. Their independently checkable
    # source is the title. Elsewhere do not certify untested text or revisions.
    if (row["source_version"] is not None and "version" not in item) or (
        "body_sha256" not in item and "window_title_sha256" not in item
        and (row["body_blob_sha256"] or row["body_char_len"])
    ):
        return "unverified_fields"
    return "matched"


def _is_withdrawn(db, key):
    return db.execute("SELECT 1 FROM replay_tombstones WHERE key=?", (key,)).fetchone() is not None


def _compare(db, root, doc, now, *, include_missing_time=False):
    counts = Counter(dict.fromkeys(_RESULTS, 0))
    source, connector = doc["source"], doc["connector"]
    entries = {item["key"]: item for item in doc["items"]}
    counts["duplicate_reference"] = len(doc["items"]) - len(entries)
    seen = set()
    blobs = BlobStore(root / "blobs", create=False)
    earliest_expiry = None
    sql = """SELECT id,source_id,kind,t_start,deleted,valid_until
             FROM raw_events WHERE source=? AND connector=? AND t_start BETWEEN ? AND ?"""
    for n, row in enumerate(db.execute(sql, (source, connector, doc["since_ms"], doc["through_ms"]))):
        if n >= _MAX_ITEMS:
            raise ValueError
        if n % 256 == 0:
            _check_selection(root, source)
        key = digest(source, connector, row["source_id"])
        if key in seen:
            counts["duplicate_index"] += 1
            continue
        seen.add(key)
        item = entries.pop(key, None)
        expired = row["valid_until"] is not None and row["valid_until"] <= now
        if not item:
            if not row["deleted"] and not expired:
                counts["index_only"] += 1
            continue
        state = item["state"]
        if row["deleted"]:
            verdict = "withdrawn" if state == "withdrawn" else (
                "excluded" if state == "excluded" else "unexpected_withdrawal"
            )
        elif expired:
            verdict = "expired" if state == "expired" else "unexpected_expiry"
        elif state != "expected" or _is_withdrawn(db, key):
            verdict = "retained_against_policy"
        else:
            verdict = _match(db, row, item, blobs)
            if row["valid_until"] is not None:
                earliest_expiry = min(earliest_expiry or row["valid_until"], row["valid_until"])
        counts[verdict] += 1

    # Anonymous native tombstones survive a cold rebuild without dated rows.
    # A time correction must not make a retained excluded item look absent.
    if any(item["state"] in ("excluded", "withdrawn") for item in entries.values()):
        query = """SELECT source_id FROM raw_events WHERE source=? AND connector=? AND deleted=0
                   AND (valid_until IS NULL OR valid_until>?) AND t_start NOT BETWEEN ? AND ?"""
        args = (source, connector, now, doc["since_ms"], doc["through_ms"])
        for n, (sid,) in enumerate(db.execute(query, args)):
            if n % 256 == 0:
                _check_selection(root, source)
            key = digest(source, connector, sid)
            if key in entries and entries[key]["state"] in ("excluded", "withdrawn"):
                counts["retained_against_policy"] += 1
                del entries[key]
    first_missing = None
    for key, item in entries.items():
        state = item["state"]
        if state == "withdrawn":
            proof = _is_withdrawn(db, key)
            verdict = "withdrawn" if proof else "unverified_withdrawal"
        elif state == "expired":
            verdict = "unverified_expiry"
        elif state == "excluded":
            verdict = "excluded"
        else:
            verdict = "missing"
            first_missing = min(first_missing or item["t_start"], item["t_start"])
        counts[verdict] += 1

    if earliest_expiry is not None and earliest_expiry <= time.time_ns() // 1_000_000:
        return {"status": "archive_changed"}
    accounted = {"matched", "excluded", "withdrawn", "expired"}
    ok = (doc["complete"] and doc["total"] == len(doc["items"]) and counts["matched"] > 0
          and not any(value for key, value in counts.items() if key not in accounted))
    return {
        "status": "observed_match" if ok else "review",
        "since_ms": doc["since_ms"], "through_ms": doc["through_ms"],
        "snapshot_ms": doc["snapshot_ms"],
        **({"first_missing_event_ms": first_missing} if include_missing_time else {}),
        "fields_requested": {f: sum(f in r for r in doc["items"]) for f in sorted(_FIELDS)},
        "declared_complete": doc["complete"], "declared_total": doc["total"],
        "listed": len(doc["items"]), "expected": sum(r["state"] == "expected" for r in doc["items"]),
        "counts": dict(counts),
    }


def report(root: Path, path: Path) -> dict:
    """Read one caller-selected local manifest. Never open a path supplied by an item."""
    now = time.time_ns() // 1_000_000
    try:
        doc, stamp = _load(path, now)
    except (OSError, ValueError, RecursionError):
        return {"status": "invalid_reference"}
    try:
        if not safe_directory(root):
            return {"status": "archive_unavailable"}
        _check_selection(root, doc["source"])
        if not audit._available_database(root / "hub.sqlite3"):
            return {"status": "archive_unavailable"}
        with audit._read_index(root) as db:
            generation = db.execute("PRAGMA data_version").fetchone()[0]
            db.execute("BEGIN")
            result = _compare(db, root, doc, now)
            db.rollback()
            if db.execute("PRAGMA data_version").fetchone()[0] != generation:
                result = {"status": "archive_changed"}
        _check_selection(root, doc["source"])
        if not safe_directory(path.parent) or stamp != _fingerprint(path):
            return {"status": "reference_changed"}
        return result
    except audit._Blocked:
        return {"status": "disabled_or_paused"}
    except Exception:
        return {"status": "comparison_failed"}
