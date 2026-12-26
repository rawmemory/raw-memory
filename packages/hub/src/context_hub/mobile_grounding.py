"""Match cited passages to a visible snapshot revision, independent of iCloud file order."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

EVIDENCE_ID = re.compile(r"ev_[A-Za-z0-9_-]{1,125}")
_CITATION = re.compile(r"\[(" + EVIDENCE_ID.pattern + r")\]")
_TABLES = {"memories": "memories", "active_decisions": "decisions", "episodes": "episodes"}


def verified_citations(reply: str, allowed: Iterable[str]) -> list[str]:
    """A bare ID, partial match, malformed extra or unknown source invalidates the answer."""
    if not isinstance(reply, str) or not reply.strip() or len(reply) > 6000:
        return []
    leftover = unicodedata.normalize("NFKC", _CITATION.sub("", reply))
    if re.search(r"(?<![a-z0-9_])ev_", leftover, re.IGNORECASE | re.ASCII):
        return []
    ids = list(dict.fromkeys(_CITATION.findall(reply)))
    if len(ids) > 24 or not set(ids).issubset(allowed):
        return []
    return ids


def _stamp(key: str, revision: int, raw: sqlite3.Row) -> str:
    # Never place a transcript, a source locator or a raw content hash in the index.
    state = (key, revision, raw["id"], raw["revision"], raw["content_hash"])
    return hashlib.sha256(json.dumps(state, separators=(",", ":")).encode()).hexdigest()


def _versions(conn: sqlite3.Connection, ids: Iterable[str]) -> dict[str, sqlite3.Row]:
    return {
        row["id"]: row
        for row in conn.execute(
            """SELECT r.id, r.revision, r.content_hash FROM json_each(?) x
               CROSS JOIN raw_events r WHERE r.id=x.value""",
            (json.dumps(sorted(set(ids))),),
        )
    }


def item_stamps(conn: sqlite3.Connection, row: sqlite3.Row, ids: list[str]) -> dict[str, str]:
    visible = _versions(conn, ids)
    stamps: dict[str, str] = {}
    for eid in ids:
        source = visible.get(eid)
        if source is None:
            return {}
        stamps[eid] = _stamp(row["id"], row["revision"], source)
    return stamps


def snapshot_index(
    conn: sqlite3.Connection, docs: Iterable[dict[str, Any]]
) -> list[tuple[str, str, str]]:
    """Index only references already present in the final, privacy-filtered export.

    An answer may cite a raw excerpt or a derived document. In the latter case
    a change to either the summary or its primary evidence invalidates the answer.
    """
    items = list(docs)
    links: dict[str, dict[str, list[str]]] = {k: {} for k in _TABLES}
    raw_ids: set[str] = set()
    for doc in items:
        refs = doc.get("evidence_ids") or []
        raw_ids.update(refs)
        kind = doc["doc_type"]
        bucket = (
            "memories"
            if kind.startswith("memory:")
            else {"decision": "active_decisions", "episode": "episodes"}.get(kind)
        )
        if bucket:
            links[bucket][doc["id"]] = refs
    raw = _versions(conn, raw_ids)
    versions: dict[str, int] = {}
    for bucket, table in _TABLES.items():
        versions.update(
            (r["id"], r["revision"])
            for r in conn.execute(
                f"SELECT d.id,d.revision FROM json_each(?) x CROSS JOIN {table} d WHERE d.id=x.value",
                (json.dumps(sorted(links[bucket])),),
            )
        )
    rows = set()
    for doc in items:
        key = doc["id"]
        for eid in doc.get("evidence_ids") or []:
            source = raw.get(eid)
            if not source or not EVIDENCE_ID.fullmatch(eid):
                continue
            rows.add((eid, key, _stamp(eid, source["revision"], source)))
            if key in versions:
                rows.add((eid, key, _stamp(key, versions[key], source)))
    return sorted(rows)


@dataclass(frozen=True)
class CommitmentVersion:
    target_version: str
    base_revision: int
    applied_at_ms: int = 0
    applied_ack_id: str = ""

    def export(self) -> dict[str, Any]:
        return {
            "target_version": self.target_version,
            "applied_at_ms": self.applied_at_ms,
            "applied_ack_id": self.applied_ack_id,
        }


def _merge_markdown_heads(
    conn: sqlite3.Connection,
    tasks: dict[str, dict[str, Any]],
    heads: dict[str, Any],
) -> None:
    """Merge Markdown commitment heads stored in `mobile_receipts` (no FK to SQLite `memories`)."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='mobile_receipts'"
    ).fetchone():
        return
    for row in conn.execute(
        """SELECT mh.subject AS memory_id, mh.request_id AS head_json,
                  r.sent_at_ms, r.request_id
           FROM json_each(?) x
           CROSS JOIN mobile_receipts mh ON mh.operation='md_head' AND mh.subject=x.value
           CROSS JOIN mobile_receipts r ON r.operation='ack' AND r.subject=mh.subject""",
        (json.dumps(list(tasks)),),
    ):
        try:
            parsed_head = json.loads(row["head_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(parsed_head, dict):
            continue
        base_rev = parsed_head.get("base_revision")
        last_rev = parsed_head.get("last_revision")
        t_ver = parsed_head.get("target_version")
        if (
            type(base_rev) is not int
            or type(last_rev) is not int
            or not isinstance(t_ver, str)
        ):
            continue
        mid_key = row["memory_id"]
        existing = heads.get(mid_key)
        if existing is None or existing["last_revision"] != tasks[mid_key]["revision"]:
            heads[mid_key] = {
                "memory_id": mid_key,
                "base_revision": base_rev,
                "last_revision": last_rev,
                "target_version": t_ver,
                "sent_at_ms": row["sent_at_ms"],
                "request_id": row["request_id"],
            }


def commitment_versions(
    conn: sqlite3.Connection, items: Iterable[dict[str, Any]]
) -> dict[str, CommitmentVersion]:
    """Bind offline actions to the reviewed task and every premise.

    A chain of mobile check/uncheck operations keeps the same base revision.
    Any other edit (even edit-then-revert) starts a new chain. A separate
    evidence revision also invalidates outstanding requests and receipts.
    """
    tasks = {item["id"]: item for item in items if item["kind"] == "commitment"}
    if not tasks:
        return {}
    heads = {}
    if conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='mobile_commitment_heads'"
    ).fetchone():
        heads = {
            row["memory_id"]: row
            for row in conn.execute(
                """SELECT h.*, r.sent_at_ms, r.request_id FROM json_each(?) x
                   CROSS JOIN mobile_commitment_heads h ON h.memory_id=x.value
                   CROSS JOIN mobile_receipts r ON r.operation='ack' AND r.subject=h.memory_id""",
                (json.dumps(list(tasks)),),
            )
        }
    raw = _versions(conn, (eid for item in tasks.values() for eid in item["evidence_ids"]))
    result = {}
    _merge_markdown_heads(conn, tasks, heads)
    for key, item in tasks.items():
        head = heads.get(key)
        revision = item["revision"]
        same = head is not None and head["last_revision"] == revision
        base = head["base_revision"] if same else revision
        ev_ids = sorted(item["evidence_ids"])
        if not ev_ids:
            continue
        stamps: list[str] = []
        missing_evidence = False
        for eid in ev_ids:
            source = raw.get(eid)
            if source is None:
                missing_evidence = True
                break
            stamps.append(_stamp(key, base, source))
        if missing_evidence:
            continue
        state = (
            key,
            base,
            item["title"],
            item["body"],
            item["project"],
            [tag for tag in item["tags"] if tag.lower() != "completed"],
            stamps,
        )
        token = hashlib.sha256(json.dumps(state, separators=(",", ":")).encode()).hexdigest()
        if same and head["target_version"] == token:
            result[key] = CommitmentVersion(token, base, head["sent_at_ms"], head["request_id"])
        else:
            result[key] = CommitmentVersion(token, base)
    return result
