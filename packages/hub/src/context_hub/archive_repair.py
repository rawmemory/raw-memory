"""Owner-run, aggregate-only audit and opt-in restoration of missing L1 rows.

L0 can contain committed events, superseded editions and interrupted writes.
Its contents alone never authorize a recovery. Only unambiguous, current,
ordinary visits and window observations are eligible for an index-only repair.
"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from copy import deepcopy
from pathlib import Path

from . import agent_pause, browser_ingest, replay_guards
from .blob_store import INLINE_BODY_LIMIT
from .cloud_files import local_file_stat
from .context_audit import _archived_hash, _changed, _events, _files, _sha
from .context_changes import digest
from .dream_runner import is_capture_privacy_paused
from .evidence_visibility import ordinary_source
from .intake_boundary import protect_capture
from .models import RawEventIn, now_ms
from .privacy import resolve_privacy_tier, sanitize_raw_event_urls
from .raw_log import REVISION, RawLog, native_key
from .store import (
    HubStore,
    _compute_content_hash_parts,
    _extract_title_and_body,
    _extract_valid_until,
)

END = (1 << 63) - 1
_WINDOW = {"focus-for-agent/macos-app", "focus-for-agent/macos_native", "focus-for-agent/activitywatch"}
_BROWSERS = {
    "chrome", "arc", "ego-lite", "brave", "edge", "dia", "comet", "vivaldi", "opera",
    "safari", "firefox", "zen",
}


def _policy(db: sqlite3.Connection, root: Path) -> tuple[list, dict]:
    rules = [dict(r) for r in db.execute("SELECT * FROM privacy_rules ORDER BY priority, id")]
    return rules, browser_ingest.load_domain_policy(root / "browser_config.json", read_only=True)


def _blocked(db: sqlite3.Connection, root: Path, *, live: bool = True) -> str | None:
    if (db.execute("PRAGMA user_version").fetchone()[0] > HubStore._SCHEMA_USER_VERSION
            or not HubStore._is_schema_and_bootstrap_current(db, require_wal=live)):
        return "migration_required"
    if db.execute("SELECT 1 FROM withdrawal_jobs LIMIT 1").fetchone():
        return "pending_withdrawal"
    for name in ("privacy_pause.json", agent_pause.PAUSE_SNAPSHOT_FILENAME,
                 "entity_registry.json", "project_aliases.json"):
        path = root / name
        if path.is_symlink() or (path.exists() and local_file_stat(path) is None):
            return "unsafe_configuration"
    if agent_pause.paused(root) or is_capture_privacy_paused(root, read_only=True):
        return "paused"
    return None


def _browser_allowed(model: RawEventIn, config: dict) -> bool:
    browser = model.provenance.connector.removeprefix("read-for-agent/")
    if (config.get("config_error") or browser not in _BROWSERS
            or model.provenance.connector != "read-for-agent/" + browser
            or model.context.get("browser") != browser
            or model.context.get("capture_method") not in (None, "history")
            or model.context.get("content_source") not in (None, "metadata_only")
            or browser in {b.strip().lower() for b in config.get("disabled_browsers", [])}):
        return False
    if model != sanitize_raw_event_urls(model):
        return False
    hosts = {browser_ingest._http_host(value) for value in (
        model.content.get("url"), model.content.get("url_norm"), model.provenance.locator,
    )}
    blocked = config.get("blocked_domains", []) + config.get("local_only_domains", [])
    return not any(browser_ingest.host_matches_rule(h, rule) for h in hosts for rule in blocked)


def _ineligible(ev: dict, policy: tuple[list, dict], now: int) -> str | None:
    """Fail closed on unknown identities, current access rules and lossy repairs."""
    rules, browser = policy
    privacy = ev.get("privacy") or {}
    if privacy.get("tier") != "shareable" or privacy.get("locked") or privacy.get("pii_tags"):
        return "private"
    ctx = ev.get("context") or {}
    valid = _extract_valid_until(ev)
    for value in (ev.get("valid_until"), ctx.get("valid_until")):
        if value is not None and (type(value) is not int or value != valid):
            return "invalid_expiry"
    if valid is not None and valid <= now:
        return "expired"
    prov = ev["provenance"]
    if ev["source"] == "window" and ev["kind"] == "window_focus":
        if prov["connector"] not in _WINDOW or not ctx.get("app_name"):
            return "unsupported_source"
    elif ev["source"] != "browser" or ev["kind"] != "page_visit":
        return "unsupported_source"
    if (ev.get("actor") != "self" or not ev.get("device_id") or not ev["id"].strip()
            or ev["id"] != ev["id"].strip() or not re.fullmatch(r"[0-9a-f]{24}", prov["source_id"])
            or not prov.get("locator") or any(type(ev.get(k)) is not int or not 0 < ev[k] < END
                for k in ("t_observed", "t_start", "t_end"))
            or ev["t_start"] > ev["t_end"] or ev["t_end"] > now or ev["t_observed"] > now):
        return "incomplete_identity"
    if (ev.get("episode_id") or ev.get("links") or ctx.get("project") != ev.get("project")
            or any(ctx.get(k) for k in (
                "session_id", "concealed", "vault_blind_copy", "private", "incognito", "is_private",
            ))):
        return "unverified_context"
    if REVISION in (prov.get("extra") or {}):
        return "revision"
    title, text = _extract_title_and_body(ev)
    if ev["content"].get("body_blob_sha256") or len(text) > INLINE_BODY_LIMIT:
        return "external_body"
    if not text.strip() or prov.get("content_hash") != _compute_content_hash_parts(
        title, text, ev["t_start"], ev["t_end"], valid,
    ):
        return "unverified_content"
    try:
        model = RawEventIn.model_validate(ev)
        if model.source == "browser" and not _browser_allowed(model, browser):
            return "browser_policy"
        clean = deepcopy(ev)
        protect_capture(clean)
        if clean != ev or resolve_privacy_tier(ev, rules) != ("shareable", []):
            return "current_privacy"
    except (KeyError, ValueError, TypeError, OverflowError):
        return "invalid_payload"
    return None


def _residual_ids(db: sqlite3.Connection, events: list[dict]) -> set[str]:
    """Exclude orphaned search hits and citations before a new row can bind them."""
    if not events:
        return set()
    ids = {ev["id"] for ev in events}
    stale = set()
    for rid in ids:
        if db.execute(
            """SELECT 1 FROM raw_fts_rowids WHERE raw_id=?1
               UNION ALL SELECT 1 FROM episode_events WHERE raw_id=?1
               UNION ALL SELECT 1 FROM event_anchors WHERE event_id=?1
               UNION ALL SELECT 1 FROM links WHERE src_id=?1 OR dst_id=?1 LIMIT 1""",
            (rid,),
        ).fetchone():
            stale.add(rid)
    # Earlier builds did not track every FTS rowid. Check only those rows,
    # never read the titles or bodies of unrelated records.
    for table in ("raw_fts", "raw_chunks_fts"):
        untracked = HubStore._list_untracked_fts_rowids(db, table)
        if untracked is None:
            raise ValueError("Cannot verify full-text index")
        for rowid in untracked:
            row = db.execute(f"SELECT raw_id FROM {table} WHERE rowid=?", (rowid,)).fetchone()
            if not row:
                raise ValueError("Missing indexed record")
            if row[0] in ids:
                stale.add(row[0])
    return stale


def _sort_key(ev: dict) -> tuple:
    return ev["t_start"], ev["id"]


def _identity(path: Path) -> tuple[int, int]:
    info = local_file_stat(path)
    if info is None or info.st_nlink != 1:
        raise ValueError("Unsafe file")
    return info.st_dev, info.st_ino


def _restore(root: Path, before: dict, db_id: tuple[int, int], policy: tuple, events: list) -> None:
    """One BEGIN IMMEDIATE. Any conflict, policy change or write failure rolls it all back."""
    database = root / "hub.sqlite3"

    def verify(db: sqlite3.Connection) -> None:
        if (_identity(database) != db_id or before != _files(root / "raw") or _blocked(db, root)
                or policy != _policy(db, root)):
            raise ValueError("Changed snapshot")

    if _identity(database) != db_id:
        raise ValueError("Changed database")
    for suffix in ("-wal", "-shm"):
        if (root / (database.name + suffix)).is_symlink():
            raise ValueError("Unsafe database")
    with closing(HubStore(root, _index_repair=True)) as hub, hub.batch_write(), hub._tx() as db:
        verify(db)
        if hub.entity_registry.corrupt_files or _residual_ids(db, events):
            raise ValueError("Unsafe index")
        for ev in events:
            p = ev["provenance"]
            if (_ineligible(ev, policy, now_ms()) or replay_guards.deleted(db, ev)
                    or db.execute(
                        """SELECT 1 FROM raw_events WHERE id=? OR (source=? AND t_start=?)
                           OR (source=? AND connector=? AND source_id=?) LIMIT 1""",
                        (ev["id"], ev["source"], ev["t_start"],
                         ev["source"], p["connector"], p["source_id"]),
                    ).fetchone()):
                raise ValueError("Changed identity")
            result = hub.ingest_event(ev, write_l0=False)
            row = db.execute("SELECT * FROM raw_events WHERE id=?", (ev["id"],)).fetchone()
            title, text = _extract_title_and_body(ev)
            expected = {
                "deleted": 0, "privacy_tier": "shareable", "episode_id": None,
                "body_text": text, "body_blob_sha256": None, "title": title,
                "valid_until": _extract_valid_until(ev),
                **{k: ev.get(k) for k in (
                    "source", "kind", "t_start", "t_end", "t_observed", "device_id", "actor", "project",
                )},
                **{k: p.get(k) for k in ("source_id", "connector", "content_hash", "locator")},
            }
            if (result["status"] != "created" or not row
                    or any(row[k] != value for k, value in expected.items())):
                raise ValueError("Changed evidence")
        verify(db)
        now = now_ms()
        if any((_extract_valid_until(ev) or END) <= now for ev in events):
            raise ValueError("Expired during repair")


def _order(saved: int, archived: int) -> str:
    if not saved or not archived:
        return "unknown"
    if saved == archived:
        return "tied"
    return "indexed_newer" if saved > archived else "archive_newer"


def _scan(db: sqlite3.Connection, log: RawLog, files: dict, start: int, end: int, policy: tuple):
    now = now_ms()
    erased = log.deleted_ids()
    overrides = log.privacy_overrides_path
    log._assert_safe_log_file(overrides, "privacy overrides")
    restricted = log._read_privacy_overrides() if overrides.exists() else {}
    # One ID map keeps the count distinct across editions without retaining
    # a second copy of every identifier in a large archive.
    existing = {r[0]: False for r in db.execute("SELECT id FROM raw_events")}
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    revoked = (
        {row[0] for row in db.execute("SELECT key FROM replay_tombstones")}
        if "replay_tombstones" in tables else set()
    )
    absent, edition_counts = {}, Counter()
    all_origins, all_times = Counter(), Counter()
    deleted = set()
    for ev in _events(files):
        rid, source, when = ev["id"], ev["source"], ev["t_start"]
        if not ordinary_source(source):
            continue
        selected = start <= when < end
        key = native_key(ev)
        if source in ("browser", "window"):
            all_origins[key] += 1
            all_times[(source, when)] += 1
        if rid in erased:
            if selected:
                deleted.add(rid)
            revoked.add(key)
            continue
        if rid in existing:
            if selected:
                existing[rid] = True
            continue
        edition_counts[rid] += 1
        p = ev["provenance"]
        rev = (p.get("extra") or {}).get(REVISION, 0)
        observed = ev.get("t_observed") or 0
        if type(rev) is not int or rev < 0 or type(observed) is not int:
            raise ValueError("Invalid edition")
        if rid in absent and absent[rid]["edition"] > (rev, observed):
            continue
        alternate = db.execute(
            """SELECT t_observed, body_blob_sha256, body_text, deleted, t_start
               FROM raw_events WHERE source=? AND connector=? AND source_id=?""",
            (source, p["connector"], p["source_id"]),
        ).fetchone()
        body = _archived_hash(ev)[0]
        bucket = source if source in {"window", "browser", "ai_chat", "clipboard", "voice"} else "other"
        row = {
            "edition": (rev, observed), "native": key, "source": bucket, "selected": selected,
            "body": body, "private": (ev.get("privacy") or {}).get("tier") != "shareable",
            "payload": digest({k: v for k, v in ev.items() if k not in ("id", "episode_id")}),
            "expired": (_extract_valid_until(ev) or END) <= now,
        }
        if alternate:
            saved = alternate["body_blob_sha256"] or _sha(alternate["body_text"] or "")
            row["alternate"] = (
                "withdrawn" if alternate["deleted"] else "same_body" if body == saved else "different_body"
            )
            row["order"] = _order(alternate["t_observed"], observed)
            row["same_time"] = alternate["t_start"] == when
        else:
            peers = db.execute(
                """SELECT body_blob_sha256,body_text FROM raw_events
                   WHERE source=? AND t_start=? LIMIT 100""",
                (source, when),
            ).fetchall()
            row["time_peer"] = bool(peers)
            row["time_body_peer"] = any((b or _sha(t or "")) == body for b, t in peers)
            if digest(rid) in revoked:
                revoked.add(key)
            if selected:
                if rid in restricted:
                    row["exclude"] = "owner_override"
                elif reason := _ineligible(ev, policy, now):
                    row["exclude"] = reason
                else:
                    row["event"] = ev
        absent[rid] = row

    groups = defaultdict(list)
    alternatives = defaultdict(Counter)
    gaps, by_source = Counter(), Counter()
    for row in absent.values():
        if reason := row.get("alternate"):
            if row["selected"]:
                detail = alternatives[reason]
                detail["ids"] += 1
                detail[row["source"]] += 1
                detail[row["order"]] += 1
                detail["same_start"] += row["same_time"]
        else:
            groups[row["native"]].append(row)
            if row["selected"]:
                gaps["ids"] += 1
                by_source[row["source"]] += 1
                for field in ("time_peer", "time_body_peer", "private", "expired"):
                    gaps[field] += row[field]
                gaps["revision_marked"] += bool(row["edition"][0])
                gaps["no_observation"] += not row["edition"][1]

    reasons, totals = Counter(), Counter()
    excluded, candidates = Counter(), []
    for key, rows in groups.items():
        scoped = sum(r["selected"] for r in rows)
        if not scoped:
            continue
        times = [r["edition"][1] for r in rows]
        if key in revoked:
            cause = "withdrawn_identity"
        elif len(rows) == 1:
            cause = "single_identity"
        elif min(times) <= 0:
            cause = "duplicate_missing_observation"
        elif times.count(max(times)) == 1:
            cause = "duplicate_distinct_observation"
        elif len({r["payload"] for r in rows}) == 1:
            cause = "duplicate_identical_payload"
        elif len({r["body"] for r in rows}) == 1:
            cause = "duplicate_tied_same_body"
        else:
            cause = "duplicate_tied_conflicting_body"
        reasons[cause] += scoped
        totals[cause] += 1
        if cause != "single_identity":
            excluded[cause] += scoped
            continue
        row = rows[0]
        if reason := row.get("exclude"):
            excluded[reason] += 1
            continue
        event = row["event"]
        if edition_counts[event["id"]] != 1 or all_origins[key] != 1:
            excluded["multiple_editions"] += 1
        elif row["time_peer"] or all_times[(event["source"], event["t_start"])] != 1:
            excluded["time_conflict"] += 1
        else:
            candidates.append(event)

    if candidates and {
        "raw_fts_rowids", "raw_fts_docsize", "raw_chunks_fts_docsize",
        "episode_events", "event_anchors", "links",
    } <= tables:
        stale = _residual_ids(db, candidates)
        candidates = [ev for ev in candidates if ev["id"] not in stale]
        if stale:
            excluded["residual_index"] = len(stale)
    report = {
        "status": "ok", "indexed_ids": sum(existing.values()), "tombstoned_ids": len(deleted),
        "missing": dict(gaps), "missing_by_source": dict(by_source),
        "missing_ids_by_class": dict(reasons), "native_groups_by_class": dict(totals),
        "alternate_id": {k: dict(v) for k, v in alternatives.items()},
        "eligible": len(candidates), "eligible_by_source": dict(Counter(e["source"] for e in candidates)),
        "excluded_by_reason": dict(excluded),
    }
    return report, sorted(candidates, key=_sort_key)


def diagnose(root: Path, start: int = 0, end: int = END, *, confirm_plan: str | None = None) -> dict:
    """Inspect the complete archive by default. Never disclose individual evidence."""
    if not 0 <= start < end <= END:
        raise ValueError("Invalid range")
    if confirm_plan is not None and not re.fullmatch("[0-9a-f]{64}", confirm_plan):
        return {"status": "confirmation_required"}
    if root.is_symlink():
        raise ValueError("Unsafe source")
    root = root.resolve(strict=True)
    log = RawLog(root / "raw", create=False)
    before = _files(log.root)
    for path in before:
        _identity(path)
    database = root / "hub.sqlite3"
    db_id = _identity(database)
    sidecars = [database.with_name(database.name + suffix) for suffix in ("-wal", "-shm")]
    journal = root / "hub.sqlite3-journal"
    if journal.is_symlink() or journal.exists():
        return {"status": "retry"}
    if any(path.is_symlink() for path in sidecars):
        raise ValueError("Unsafe database")
    first = database.stat()
    live = [path.exists() for path in sidecars]
    if any(live) and not all(live):
        return {"status": "retry"}
    if any(live):
        for path in sidecars:
            _identity(path)
    # A normal mode=ro connection may create SQLite sidecars on a closed
    # archive. Use immutable only for a quiescent database with no WAL,
    # reject a changing copy, and keep WAL snapshot semantics on live DBs.
    uri = database.as_uri() + "?mode=ro" + ("" if any(live) else "&immutable=1")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        if before != _files(log.root):
            return {"status": "retry"}
        blocker = _blocked(db, root, live=any(live))
        policy = _policy(db, root)
        report, events = _scan(db, log, before, start, end, policy)
        if _changed(before, _files(log.root)) or _identity(database) != db_id:
            return {"status": "retry"}
        if not any(live):
            last = database.stat()
            if ((first.st_size, first.st_mtime_ns) != (last.st_size, last.st_mtime_ns)
                    or any(path.exists() for path in sidecars)):
                return {"status": "retry"}

    report.update(apply_ready=bool(events and not blocker), blocked=blocker)
    if not events:
        if confirm_plan is not None:
            report.update(status="unchanged", restored=0)
        return report
    if blocker:
        if confirm_plan is not None:
            report.update(status="blocked", restored=0)
        return report
    token = digest("repair-l1-v1", str(root), db_id, start, end, policy, [digest(e) for e in events])
    if confirm_plan is None:
        report.update(confirm_plan=token)
    elif token != confirm_plan:
        report.update(status="plan_changed", restored=0)
    else:
        try:
            _restore(root, before, db_id, policy, events)
        except Exception:
            report.update(status="rolled_back", restored=0)
        else:
            report.update(status="applied", restored=len(events), apply_ready=False)
    return report
