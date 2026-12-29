"""Owner-only comparison of L0, indexed evidence and its FTS5 projection.

No HubStore is opened. External source completeness, Agent visibility and
arbitrary query results are outside the scope of this comparison.
"""
from __future__ import annotations

import re
import sqlite3
from collections import Counter
from contextlib import nullcontext
from itertools import groupby
from pathlib import Path

from context_hub import agent_pause, live_state
from context_hub.atomic_io import DEFAULT_MAX_JSON_DICT_BYTES, read_regular_bytes_bounded
from context_hub.blob_store import INLINE_BODY_LIMIT, MAX_BLOB_BYTES
from context_hub.cloud_files import safe_directory
from context_hub.context_changes import digest
from context_hub.evidence_visibility import ordinary_source
from context_hub.models import RawEventIn, now_ms
from context_hub.project_search import current_anchors
from context_hub.raw_log import REVISION
from context_hub.store import HubStore, _extract_title_and_body, _extract_valid_until

from . import capture_audit as audit
from .capture_chain_files import Archive, Changed, LimitExceeded, MissingBlob, decode, fingerprint
from .capture_coverage import _check_selection
from .capture_manifest import _name

_MAX_ITEMS = 100_000
_FTS = ("raw_fts", "raw_chunks_fts")
_RESULTS = (
    "matched", "withdrawn", "expired", "archive_only", "index_only", "identity_mismatch",
    "version_mismatch", "time_mismatch", "content_mismatch", "content_unavailable",
    "policy_mismatch", "ambiguous", "observation_advanced", "lease_extended",
    "fts_checked", "fts_mismatch", "fts_unknown", "fts_document_missing", "fts_document_multiple",
    "fts_document_mismatch", "fts_chunks_mismatch", "fts_probe_mismatch", "fts_untracked",
    "fts_withdrawn", "fts_rebuilt_header", "expired_after_extension",
)


def _permissions(root: Path, source: str) -> dict:
    # Also reject duplicate JSON keys, hardlinks and cloud placeholders before
    # passing the file to the normal read-only access checks.
    paths = [
        root / "privacy_pause.json", root / agent_pause.PAUSE_SNAPSHOT_FILENAME,
        audit.builtin_modules_config_path(root),
    ]
    if source == "browser":
        paths.append(audit.default_browser_config_path(root))
    states = {}
    for path in paths:
        try:
            states[path] = fingerprint(path)
            data, _ = read_regular_bytes_bounded(path, max_bytes=DEFAULT_MAX_JSON_DICT_BYTES)
            decode(data)
        except FileNotFoundError:
            continue
        except (ValueError, OSError, RecursionError) as exc:
            raise audit._Blocked from exc
    _check_selection(root, source)
    if agent_pause.paused(root):
        raise audit._Blocked
    return states


def _fts_untracked(db, ids: set[str]) -> set[str] | None:
    """Detect extra rows, including legacy orphans without a rowid receipt.

    Scan compact document IDs once per table, never every source's token text.
    """
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"raw_fts_rowids", *_FTS, *(t + "_docsize" for t in _FTS)} <= tables:
        return None
    extra = set()
    for table in _FTS:
        query = f"""SELECT id FROM {table}_docsize
                    EXCEPT SELECT fts_rowid FROM raw_fts_rowids WHERE tbl=? LIMIT ?"""
        for index, (rowid,) in enumerate(db.execute(query, (table, _MAX_ITEMS + 1))):
            if index >= _MAX_ITEMS:
                raise LimitExceeded
            row = db.execute(f"SELECT raw_id FROM {table} WHERE rowid=?", (rowid,)).fetchone()
            if row is None:
                return None
            if row[0] in ids:
                extra.add(row[0])
    return extra


def _fts(db, row, event: dict, body: str, counts: Counter) -> str:
    """Check canonical document, chunks, offsets and one bounded MATCH per row."""
    rid = row["id"]
    anchors = event.get("anchors", [])
    if len(anchors) + sum(map(len, anchors)) + len(row["project"] or "") > 64 * 1024:
        raise LimitExceeded
    header = f"{row['title']}\n{row['project'] or ''}\n{' '.join(anchors)}"
    expected = {
        "raw_fts": HubStore._build_canonical_raw_fts_rows(rid, body, header=header),
        "raw_chunks_fts": HubStore._build_raw_chunk_fts_rows(
            rid, body, title=row["title"], project=row["project"], privacy_tier=row["privacy_tier"],
            has_blob=row["body_blob_sha256"] is not None,
        ),
    }
    found = rebuilt = False
    problems = set()
    for table, items in expected.items():
        rows = db.execute(
            """SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl=?
               ORDER BY fts_rowid LIMIT ?""", (rid, table, len(items) + 1),
        ).fetchall()
        mismatch = "fts_chunks_mismatch" if table == "raw_chunks_fts" else "fts_document_mismatch"
        if len(rows) != len(items):
            if table == "raw_fts":
                problems.add("fts_document_multiple" if rows else "fts_document_missing")
            else:
                problems.add(mismatch)
            continue
        for (rowid,), item in zip(rows, items, strict=True):
            actual = db.execute(f"SELECT * FROM {table} WHERE rowid=?", (rowid,)).fetchone()
            if table == "raw_fts" and actual and tuple(actual) != item:
                # _rebuild_raw_indexes moves the current project to the end of
                # the anchors. Accept only that complete, deterministic projection.
                normalized = current_anchors(anchors, row["project"])
                rebuilt_header = f"{row['title']}\n{row['project'] or ''}\n{' '.join(normalized)}"
                item, = HubStore._build_canonical_raw_fts_rows(rid, body, header=rebuilt_header)
                rebuilt = True
            if not actual or tuple(actual) != item:
                problems.add("fts_document_missing" if not actual and table == "raw_fts" else mismatch)
                break
            # Stored token text alone says nothing about the inverted index.
            # Never splice untrusted text into the MATCH expression.
            probe = re.search(r"[a-z0-9\u3400-\u9fff]{1,65}", item[-1])
            if probe:
                query = '"' + probe[0][:64] + '"' + ("*" if len(probe[0]) > 64 else "")
                if not db.execute(
                    f"SELECT 1 FROM {table} WHERE rowid=? AND {table} MATCH ?",
                    (rowid, query),
                ).fetchone():
                    problems.add("fts_probe_mismatch")
                    break
                found = True
    if problems:
        counts.update(problems)
        return "fts_mismatch"
    if found and rebuilt:
        counts["fts_rebuilt_header"] += 1
    return "fts_checked" if found else "fts_unknown"


def _policy(row, event, indexed, override) -> bool:
    """A prior locked restriction survives even a later collector clock."""
    original, current = event["privacy"], indexed["privacy"]
    tier, locked = original["tier"], original.get("locked")
    if override:
        lock = override.get("lock")
        if lock is None and override["tier"] != "shareable":
            lock = True
        if override["updated_at"] >= event["t_observed"]:
            tier, locked = override["tier"], lock
        elif lock:
            order = ("shareable", "redacted", "local_only")
            if order.index(override["tier"]) >= order.index(tier):
                tier, locked = override["tier"], True
    return (tier == row["privacy_tier"] == current["tier"]
            and (not locked or current.get("locked") is True)
            and original.get("device_bound") == current.get("device_bound"))


def _body(archive: Archive, row, event: dict, indexed: dict) -> str | None:
    """Allow compacted L1 previews only when they still bind to the full bytes."""
    title, text = _extract_title_and_body(event)
    original, saved = dict(event["content"]), dict(indexed["content"])
    sha = row["body_blob_sha256"]
    if original.get("body_blob_sha256") is not None and original["body_blob_sha256"] != sha:
        return None
    if saved.get("body_blob_sha256") != sha or row["title"] != title:
        return None
    body = archive.body(sha) if sha is not None else row["body_text"]
    if (not isinstance(body, str) or len(body) != row["body_char_len"] or text != body
            or not body.startswith(row["body_text"]) or (body and not row["body_text"])):
        return None
    for content in (original, saved):
        content.pop("body_blob_sha256", None)
        if content.pop("body_char_len", len(body)) != len(body):
            return None
    if sha is not None:
        # ingest_event trims each large text field. A later compact_l1_index
        # only shortens fields known to duplicate the body.
        for key in ("text", "transcript", "summary"):
            value = original.get(key)
            if not isinstance(value, str):
                continue
            preview = value[:INLINE_BODY_LIMIT]
            if preview != saved.get(key) and body.startswith(preview.strip()):
                preview = preview.strip()[:len(row["body_text"])]
            original[key] = preview
    return body if original == saved else None


def _observation(row, event: dict, indexed: dict) -> str | None:
    """Classify the sole in-place renewal allowed by live_state.advance_observation.

    This checks the shape of the change, not whether a poll actually occurred.
    A SQL-only update, stale observation or shortened deadline remains a gap.
    """
    before, after = _extract_valid_until(event), row["valid_until"]
    extended = before != after
    if not extended and event["t_observed"] == row["t_observed"]:
        return None
    reason = "policy_mismatch" if extended else "version_mismatch"
    ctx = event.get("context", {})
    if extended and (not before or not after or after <= before or live_state._is_finished(ctx)
                     or indexed.get("context", {}).get("valid_until") != after):
        return reason
    change = live_state.transition({**event, "valid_until": before}, ctx, indexed, after)
    if not change.observed or change.stale or change.membership_change or change.changed:
        return reason
    return "lease_extended" if extended else "observation_advanced"


def _match(db, archive, rid, event, counts, extra, on_mismatch=None):
    row = db.execute("SELECT * FROM raw_events WHERE id=?", (rid,)).fetchone()
    indexed = decode(row["event_json"])
    RawEventIn.model_validate(event, strict=True)
    RawEventIn.model_validate(indexed, strict=True)
    prov = event["provenance"]
    saved = indexed["provenance"]
    if (any(row[k] != event[k] or row[k] != indexed[k] for k in ("id", "source", "kind"))
            or any(row[k] != prov[k] or row[k] != saved[k] for k in ("source_id", "connector"))):
        return "identity_mismatch"
    if (any(row[k] != event[k] or row[k] != indexed[k] for k in ("t_start", "t_end"))
            or event["t_end"] < event["t_start"]):
        return "time_mismatch"
    source_extra = dict(prov.get("extra", {}))
    source_extra.pop(REVISION, None)
    if (row["t_observed"] != indexed["t_observed"]
            or source_extra != saved.get("extra", {})
            or prov.get("version") != saved.get("version")
            or prov.get("source_hash") != saved.get("source_hash")):
        return "version_mismatch"
    if (not _policy(row, event, indexed, archive.overrides.get(rid))
            or row["valid_until"] != _extract_valid_until(indexed)):
        return "policy_mismatch"
    observation = _observation(row, event, indexed)
    if observation in {"version_mismatch", "policy_mismatch"}:
        return observation
    # Project inheritance is mutable. All remaining context, including an
    # actor's role, native session, window title and source status, must agree.
    original_ctx = dict(event.get("context", {}))
    saved_ctx = dict(indexed.get("context", {}))
    for ctx in (original_ctx, saved_ctx):
        ctx.pop("project", None)
        ctx.pop("valid_until", None)
    if (any(row[k] != prov.get(k) or row[k] != saved.get(k) for k in ("locator", "content_hash"))
            or row["actor"] != event.get("actor") or row["actor"] != indexed.get("actor")
            or any(event.get(k) != indexed.get(k) for k in (
                "device_id", "anchors", "location", "tz", "tz_source", "links",
            ))
            or original_ctx != saved_ctx):
        return "content_mismatch"
    try:
        body = _body(archive, row, event, indexed)
    except MissingBlob:
        return "content_unavailable"
    if body is None:
        return "content_mismatch"
    if observation:
        counts[observation] += 1
    if extra is None:
        counts["fts_unknown"] += 1
    else:
        if rid in extra:
            outcome = "fts_mismatch"  # already counted by _fts_untracked
        else:
            outcome = _fts(db, row, indexed, body, counts)
            counts[outcome] += 1
        if on_mismatch and outcome == "fts_mismatch":
            on_mismatch(row, indexed, body)
    return "matched"


def _compare(db, archive, connector, start, end, now, *, on_mismatch=None):
    if db.execute("SELECT 1 FROM withdrawal_jobs LIMIT 1").fetchone():
        raise audit._Blocked
    latest = archive.latest(connector)
    in_window = {rid for rid, ev in latest.items() if start <= ev.start <= end}
    sql = """SELECT id FROM raw_events WHERE source=? AND connector=? AND t_start BETWEEN ? AND ?
             LIMIT ?"""
    indexed = {r[0] for r in db.execute(sql, (archive.source, connector, start, end, _MAX_ITEMS + 1))}
    ids = in_window | indexed
    if len(ids) > _MAX_ITEMS:
        raise LimitExceeded
    counts = Counter(dict.fromkeys(_RESULTS, 0))
    origins = Counter(ev.origin for ev in latest.values())
    extra = _fts_untracked(db, ids) if ids else set()
    if extra:
        counts["fts_untracked"] = counts["fts_mismatch"] = len(extra)
    earliest = None

    def bucket(rid):
        return latest[rid].path if rid in latest else archive.log.root

    visited = 0
    ordered = sorted(ids, key=lambda k: (bucket(k), latest[k].offset if k in latest else 0))
    for path, grouped in groupby(ordered, key=bucket):
        with archive.open(path) if path != archive.log.root else nullcontext() as fp:
            for rid in grouped:
                if visited % 256 == 0:
                    archive.check()
                visited += 1
                edition = latest.get(rid)
                row = db.execute(
                    "SELECT source,connector,source_id,deleted,valid_until,t_observed FROM raw_events WHERE id=?",
                    (rid,),
                ).fetchone()
                native = digest(row["source"], row["connector"], row["source_id"]) if row else edition.origin
                expiry = row["valid_until"] if row else edition.expires
                for deadline in (expiry, edition.expires if edition else None):
                    if deadline is not None and deadline > now:
                        earliest = min(earliest or deadline, deadline)
                logged = rid in archive.tombstones
                denied = native in archive.revoked or db.execute(
                    "SELECT 1 FROM replay_tombstones WHERE key IN (?,?) LIMIT 1",
                    (digest(rid), native),
                ).fetchone()
                if row and row["deleted"] not in (0, 1):
                    raise ValueError
                if logged or denied or (row and row["deleted"]):
                    verdict = "withdrawn" if logged and (not row or row["deleted"]) else "policy_mismatch"
                    if extra is not None and rid not in extra and db.execute(
                        "SELECT 1 FROM raw_fts_rowids WHERE raw_id=? LIMIT 1", (rid,),
                    ).fetchone():
                        counts["fts_withdrawn"] += 1
                        counts["fts_mismatch"] += 1
                elif not edition:
                    verdict = "identity_mismatch" if origins[native] else "index_only"
                elif edition.conflict or origins[edition.origin] > 1:
                    verdict = "ambiguous"
                elif native != edition.origin:
                    verdict = "identity_mismatch"
                elif row and (rid not in indexed or rid not in in_window):
                    verdict = "time_mismatch"
                elif (row and edition.expires and expiry and edition.expires < expiry <= now
                      and row["t_observed"] >= edition.order[1]):
                    # Both observations expired. Count the changed deadline
                    # without opening the indexed payload or attesting renewal.
                    counts["expired_after_extension"] += 1
                    verdict = "expired"
                elif row and expiry != edition.expires and (
                    not expiry or not edition.expires or expiry <= edition.expires or edition.expires <= now
                ):
                    verdict = "policy_mismatch"
                elif expiry is not None and expiry <= now:
                    verdict = "expired"
                elif not row:
                    verdict = "archive_only"
                else:
                    verdict = _match(db, archive, rid, archive.read(fp, edition), counts, extra, on_mismatch)
                counts[verdict] += 1
    acceptable = {
        "matched", "withdrawn", "expired", "fts_checked", "observation_advanced", "lease_extended",
        "expired_after_extension", "fts_rebuilt_header",
    }
    ok = (counts["matched"] > 0 and counts["fts_checked"] == counts["matched"]
          and not any(n for key, n in counts.items() if key not in acceptable))
    counts.update(archived_ids=len(in_window), indexed_ids=len(indexed))
    return {
        "status": "observed_match" if ok else "review",
        "upstream": "unknown", "since_ms": start, "through_ms": end, "counts": dict(counts),
    }, earliest


def _valid_scope(source, connector, since_ms, through_ms, now):
    return (
        type(since_ms) is int and type(through_ms) is int and 0 < since_ms <= through_ms <= now
        and through_ms - since_ms <= 90 * audit.DAY and _name(source, 100) and _name(connector, 256)
        and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}(?:\.[a-z][a-z0-9_-]{0,63})*", source)
        and ordinary_source(source)
    )


def report(root: Path, *, source: str, connector: str, since_ms: int, through_ms: int) -> dict:
    """Audit the closed event-time interval. Return only fixed codes, bounds and counts."""
    now = now_ms()
    if not _valid_scope(source, connector, since_ms, through_ms, now):
        return {"status": "invalid_request"}
    try:
        if not safe_directory(root):
            return {"status": "archive_unavailable"}
        permissions = _permissions(root, source)

        def check():
            if _permissions(root, source) != permissions:
                raise Changed

        database = root / "hub.sqlite3"
        if not audit._available_database(database) or not safe_directory(root / "raw"):
            return {"status": "archive_unavailable"}
        baseline = fingerprint(database)
        wal, shm = Path(f"{database}-wal"), Path(f"{database}-shm")
        live = wal.exists()
        if live != shm.exists() or Path(f"{database}-journal").exists():
            return {"status": "archive_unavailable"}
        if live:
            fingerprint(wal)
            fingerprint(shm)
        archive = Archive(root, source, check)
        with audit._read_index(root) as db:
            db.execute("PRAGMA temp_store=MEMORY")
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BLOB_BYTES)
            generation = db.execute("PRAGMA data_version").fetchone()[0]
            db.execute("BEGIN")
            result, expiry = _compare(db, archive, connector, since_ms, through_ms, now)
            db.rollback()
            if (not archive.unchanged() or db.execute("PRAGMA data_version").fetchone()[0] != generation
                    or (not live and (wal.exists() or fingerprint(database) != baseline))):
                raise Changed
        check()
        if expiry is not None and expiry <= now_ms():
            raise Changed
        return result
    except Changed:
        return {"status": "archive_changed"}
    except LimitExceeded:
        return {"status": "limit_exceeded"}
    except audit._Blocked:
        return {"status": "disabled_or_paused"}
    except Exception:
        return {"status": "comparison_failed"}
