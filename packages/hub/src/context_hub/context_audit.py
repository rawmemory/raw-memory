"""Owner-only audit of a time window. No migration, repair or content export."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections import Counter
from pathlib import Path

from .blob_store import INLINE_BODY_LIMIT
from .context_snapshot import ReadSource
from .context_stream import RawContext, Scope, event_ref
from .evidence_visibility import ordinary_source
from .models import now_ms
from .raw_log import REVISION
from .store import (
    HubStoreError,
    _extract_title_and_body,
    _strip_orphan_user_request_tags,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _files(root: Path) -> dict:
    if not root.is_dir() or root.is_symlink():
        raise ValueError("No safe raw archive")
    result = {}
    for path in root.rglob("*.jsonl"):
        if path.is_symlink() or path.resolve() != path.absolute() or not path.is_file():
            raise ValueError("Unsafe raw archive")
        info = path.stat()
        result[path] = (info.st_ino, info.st_size, info.st_mtime_ns)
    return result


def _events(files: dict):
    """Read only complete ledger prefixes as of the SQLite snapshot.

    Later appends are common while collecting. Never include a newer edition
    that the pinned SQL reader could not have observed.
    """
    for path, (inode, length, _) in sorted(files.items()):
        if path.name.startswith("_"):
            continue
        if path.resolve() != path.absolute():
            raise ValueError("Archive link changed")
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as fp:
            snapshot = os.fstat(fp.fileno())
            if snapshot.st_ino != inode or snapshot.st_size < length:
                raise ValueError("Archive was replaced")
            while length:
                line = fp.readline(length)
                if not line.endswith(b"\n"):
                    raise ValueError("Partial raw record")
                length -= len(line)
                if line.strip():
                    yield json.loads(line)


def _changed(before: dict, after: dict) -> bool:
    """Normal appends outside the snapshot are harmless. Ledger changes are not."""
    for path in before.keys() | after.keys():
        if path.name.startswith("_"):
            if before.get(path) != after.get(path):
                return True
        elif path in before:
            if path not in after:
                return True
            ino, size, at = before[path]
            new_ino, new_size, updated = after[path]
            if new_ino != ino or new_size < size or (size == new_size and at != updated):
                return True
    return False


def _archived_hash(event: dict) -> tuple[str, str]:
    _, body = _extract_title_and_body(event)
    blob = event["content"].get("body_blob_sha256")
    if blob and len(body) <= INLINE_BODY_LIMIT:
        return blob, ""
    cleaned = ""
    if event["source"] == "ai_chat" and "user_request" in body.lower():
        stripped, changed = _strip_orphan_user_request_tags(body)
        if changed and stripped:
            cleaned = _sha(stripped)
    return _sha(body), cleaned


def _archive(
    hub: ReadSource, start: int, end: int, indexed: dict, files: dict
) -> tuple[dict, dict]:
    log = hub.raw_log
    tombstones = log.deleted_ids()
    # The recovery path backs up bad ledgers. A diagnostic must leave them alone.
    policy = log.privacy_overrides_path
    log._assert_safe_log_file(policy, "privacy overrides")
    overrides = log._read_privacy_overrides() if policy.exists() else {}
    latest = {}
    unindexed = {}
    with hub.read_snapshot() as db:
        existing = set()
        withdrawn = set()
        for rid, deleted in db.execute("SELECT id,deleted FROM raw_events"):
            existing.add(rid)
            if deleted:
                withdrawn.add(rid)
        for ev in _events(files):
            rid = ev["id"]
            if not isinstance(rid, str) or not rid:
                raise ValueError("Invalid event ID")
            if rid in tombstones or not ordinary_source(ev["source"]):
                continue
            rev = (ev["provenance"].get("extra") or {}).get(REVISION, 0)
            observed = ev.get("t_observed") or 0
            if type(rev) is not int or rev < 0 or type(observed) is not int:
                raise ValueError("Invalid archive edition")
            if rid in latest and latest[rid][:2] > (rev, observed):
                continue
            at = ev["t_start"]
            body_hash = normalized = state = ""
            if rid in indexed:
                body_hash, normalized = _archived_hash(ev)
            elif rid in withdrawn:
                # Logged IDs were excluded above. A cold restore from these
                # bytes alone could otherwise turn a withdrawal back into data.
                state = "unlogged_deletion"
            elif rid not in existing and start <= at < end:
                prov = ev["provenance"]
                alternate = db.execute(
                    """SELECT body_blob_sha256, body_text, deleted FROM raw_events
                       WHERE source=? AND connector=? AND source_id=?""",
                    (ev["source"], prov["connector"], prov["source_id"]),
                ).fetchone()
                if alternate and not alternate["deleted"]:
                    saved = alternate["body_blob_sha256"] or _sha(alternate["body_text"] or "")
                    state = (
                        "other_id_same_body"
                        if saved == _archived_hash(ev)[0]
                        else "other_id_different_body"
                    )
                elif alternate:
                    state = "other_id_withdrawn"
                else:
                    state = "unindexed"
            if state == "unindexed":
                family = ev["source"]
                unindexed[rid] = (
                    family
                    if family
                    in {
                        "window",
                        "browser",
                        "clipboard",
                        "voice",
                        "ai_chat",
                        "calendar.local",
                        "notes.manual",
                        "actions.local",
                    }
                    else "other"
                )
            else:
                unindexed.pop(rid, None)
            latest[rid] = (rev, observed, at, body_hash, normalized, state)
        matched = indexed.keys() & latest.keys()
        diffs = {k for k in matched if indexed[k][1] != latest[k][3]}
        # Only recognize a deterministic cleanup also attested by the local row.
        normalized = sum(
            latest[k][4] == indexed[k][1]
            and db.execute(
                """SELECT json_extract(event_json,'$.context.reflexive_filtered')=1
                   FROM raw_events WHERE id=?""",
                (k,),
            ).fetchone()[0]
            == 1
            for k in diffs
        )
    states = Counter(row[5] for row in latest.values() if start <= row[2] < end)
    return {
        "archived_ids": states.total(),
        "archive_gaps_by_source": dict(Counter(unindexed.values())),
        "other_id_same_body": states["other_id_same_body"],
        "other_id_different_body": states["other_id_different_body"],
        "other_id_withdrawn": states["other_id_withdrawn"],
        "verified_envelope_cleanups": normalized,
    }, {
        "archive_without_index_row": states["unindexed"],
        "unlogged_deletions": states["unlogged_deletion"],
        "readable_without_archive": len(indexed.keys() - latest.keys()),
        "readable_tombstones": len(indexed.keys() & tombstones),
        "readable_after_restriction": sum(
            rid in overrides
            and overrides[rid]["tier"] == "local_only"
            and overrides[rid]["updated_at"] >= max(indexed[rid][2], latest[rid][1])
            for rid in matched
        ),
        "body_disagreement": len(diffs) - normalized,
        "time_disagreement": sum(indexed[k][0] != latest[k][2] for k in matched),
    }


def audit(source: Path, start: int, end: int) -> dict:
    """Reconcile membership and bytes. Coverage outside the local store is unknown."""
    if not 0 <= start < end < 2**63:
        raise ValueError("Invalid time range")
    hub = ReadSource(source)
    try:
        before = _files(hub.raw_log.root)
        with hub.read_snapshot() as db:
            changed = before != _files(hub.raw_log.root)
            at = now_ms()
            # Independent key scan, with the same voice permission evaluator.
            indexed = {}
            sources = set()
            connectors = set()
            for row in db.execute(
                """SELECT id, source, connector, t_start, updated_at, body_blob_sha256,
                       CASE WHEN body_blob_sha256 IS NULL THEN body_text END AS inline
                   FROM raw_events WHERE deleted=0 AND t_start>=? AND t_start<?
                   AND privacy_tier IN ('redacted','shareable')
                   AND (valid_until IS NULL OR valid_until>?)
                   AND CASE WHEN source='voice'
                       THEN rm_voice_allowed(event_json,body_text,privacy_tier)>=2 ELSE 1 END""",
                (start, end, at),
            ):
                if not ordinary_source(row["source"]):
                    continue
                sources.add(row["source"])
                connectors.add((row["source"], row["connector"]))
                indexed[row["id"]] = (
                    row["t_start"],
                    row["body_blob_sha256"] or _sha(row["inline"] or ""),
                    row["updated_at"],
                )
            archive, issues = _archive(hub, start, end, indexed, before)
            expected = {event_ref(k) for k in indexed}
            seen = set()
            gaps = duplicates = unknown = no_thread = 0
            roles = Counter()
            stream = RawContext(hub)
            scope = Scope(since_ms=start, until_ms=end)
            cursor = None
            while True:
                page = stream.page(scope, cursor=cursor, limit=250, excerpt=0)
                for row in page["items"]:
                    duplicates += row["ref"] in seen
                    seen.add(row["ref"])
                    gaps += bool(row.get("gap"))
                    roles[row["role"]] += 1
                    unknown += not row["project"] or row["project_inferred"]
                    no_thread += row["source"] == "ai_chat" and not row["session_ref"]
                if not page["has_more"]:
                    break
                cursor = page["cursor"]
            elapsed = db.execute(
                """SELECT COUNT(*) FROM raw_events WHERE deleted=0 AND t_start>=? AND t_start<?
                   AND valid_until>? AND valid_until<=?""",
                (start, end, at, now_ms()),
            ).fetchone()[0]
            issues.update(
                missing_from_stream=len(expected - seen),
                unexpected_in_stream=len(seen - expected),
                duplicate_refs=duplicates,
                unavailable_bodies=gaps,
            )
            changed = changed or _changed(before, _files(hub.raw_log.root))
            unstable = changed or bool(elapsed)
            return {
                "since_ms": start,
                "until_ms": end,
                "status": "retry"
                if unstable
                else ("review" if any(issues.values()) else "consistent"),
                "archive_changed_during_read": changed,
                "expiry_during_read": elapsed,
                **archive,
                "eligible_index_rows": len(indexed),
                "stream_refs": len(seen),
                "source_types": len(sources),
                "source_connector_pairs": len(connectors),
                "roles": dict(roles),
                "unconfirmed_project": unknown,
                "chat_without_session": no_thread,
                "issues": issues,
                "capture_completeness": "unknown",
            }
    finally:
        hub.close()


def report(source: Path, start: int, end: int) -> dict:
    """Return aggregates or explicit failure without exposing data in error details."""
    try:
        return audit(source, start, end)
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
        HubStoreError,
    ):
        return {"status": "unavailable", "capture_completeness": "unknown"}
