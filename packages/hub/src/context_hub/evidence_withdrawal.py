"""Invalidate derivatives on evidence withdrawal and refresh local views after commit."""

from __future__ import annotations

import datetime
import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .blob_store import _is_valid_sha256_hex
from .markdown_sync import _slug
from .memory_layout import (
    clear_withdrawal_pending,
    markdown_memory_unavailable,
    markdown_withdrawal_pending,
)
from .models import new_ulid, strictest_tier
from .tokenizer import index_tokens

if TYPE_CHECKING:
    from .store import HubStore


def discard_episode_index(conn: sqlite3.Connection, episode_id: str) -> None:
    """Use a literal prefix range. Episode IDs can include SQL wildcard characters."""
    conn.execute("DELETE FROM episodes_fts WHERE episode_id=?", (episode_id,))
    conn.execute("DELETE FROM entity_edges WHERE item_kind='episode' AND item_id=?", (episode_id,))
    conn.execute("DELETE FROM semantic_vectors WHERE item_kind='episode' AND item_id=?", (episode_id,))
    conn.execute(
        "DELETE FROM semantic_vectors WHERE item_kind='episode_chunk' AND item_id>=? AND item_id<?",
        (episode_id + "::", episode_id + ":;"),
    )


def reset_episode(conn: sqlite3.Connection, episode_id: str, now: int) -> None:
    """Preserve surviving evidence. Summary text cannot be attributed sentence by sentence."""
    ep = conn.execute("SELECT status FROM episodes WHERE id=?", (episode_id,)).fetchone()
    if ep is None:
        return
    discard_episode_index(conn, episode_id)
    if ep["status"] == "manual":
        # Keep the owner's edit locally. Later grants on a different surviving
        # citation must not promote an unreviewed manual summary.
        conn.execute(
            """UPDATE episodes SET privacy_tier='local_only', boundary_reason='evidence_withdrawn',
                   revision=revision+1, updated_at=? WHERE id=?""", (now, episode_id),
        )
        return
    rows = conn.execute(
        """SELECT r.title,r.t_start,r.t_end,r.privacy_tier,r.source,r.project
           FROM episode_events ee CROSS JOIN raw_events r ON r.id=ee.raw_id
           WHERE ee.episode_id=? AND r.deleted=0 AND (r.valid_until IS NULL OR r.valid_until>?)
           ORDER BY r.t_start, r.id""",
        (episode_id, now),
    ).fetchall()
    title = (rows[0]["title"] or rows[0]["source"]) if rows else "已撤回"
    projects = {r["project"] for r in rows}
    project = next(iter(projects)) if len(projects) == 1 else None
    tier = strictest_tier([r["privacy_tier"] for r in rows]) if rows else "local_only"
    conn.execute(
        """UPDATE episodes SET title=?, summary='', overview='', entities_json='[]', project=?,
               primary_source=?, status=?, boundary_reason='evidence_withdrawn', privacy_tier=?,
               curated_by=NULL, t_start=COALESCE(?, t_start), t_end=COALESCE(?, t_end),
               revision=revision+1, updated_at=? WHERE id=?""",
        (title, project, rows[0]["source"] if rows else "withdrawn",
         "pending_curation" if rows else "skipped_low_signal", tier,
         rows[0]["t_start"] if rows else None, max((r["t_end"] for r in rows), default=None),
         now, episode_id),
    )
    if rows:
        conn.execute("INSERT INTO episodes_fts(episode_id,tokens) VALUES(?,?)",
                     (episode_id, index_tokens(f"{title}\n{project or ''}")))


def withdraw_decisions(conn: sqlite3.Connection, decisions: set[str], now: int) -> int:
    """Hold even partly supported statements locally until a fresh decision is curated."""
    if not decisions:
        return 0
    args = (json.dumps(sorted(decisions)),)
    count = conn.execute(
        "SELECT COUNT(*) FROM decisions WHERE id IN (SELECT value FROM json_each(?)) AND status='active'",
        args,
    ).fetchone()[0]
    conn.execute(
        """UPDATE decisions SET privacy_tier='local_only', source_review='withdrawn',
               status=CASE WHEN status='active' THEN 'retracted' ELSE status END,
               invalid_at=COALESCE(invalid_at,?), revision=revision+1, updated_at=?
           WHERE id IN (SELECT value FROM json_each(?))""", (now, now, *args),
    )
    conn.execute("DELETE FROM decisions_fts WHERE decision_id IN (SELECT value FROM json_each(?))", args)
    for table in ("entity_edges", "semantic_vectors"):
        conn.execute(
            f"DELETE FROM {table} WHERE item_kind='decision' AND item_id IN (SELECT value FROM json_each(?))",
            args,
        )
    return int(count)


def _date(ts: int) -> str:
    return datetime.datetime.fromtimestamp(max(0, ts)/1000, tz=datetime.UTC).date().isoformat()


def plan_updates(
    store: HubStore,
    conn: sqlite3.Connection,
    ids: list[str],
    now: int,
    *,
    tombstone: bool,
    withdraw_md: bool | None = None,
    gc_blobs: bool | None = None,
) -> None:
    """Queue only metadata in the same transaction as the source change.

    Capture cross-episode decision links and old project/date references before
    the underlying joins are removed. Do not create exports in a headless DB.
    """
    if not ids:
        return
    root = store.markdown.root
    updates = {("tombstone", rid) for rid in ids} if tombstone else set()

    # Queue post-commit unreferenced blob cleanup for deleted events so withdrawn
    # verbatim payloads never linger in `<data_dir>/blobs/` once no active row references them.
    should_gc_blobs = (bool(tombstone) or withdraw_md is True) if gc_blobs is None else bool(gc_blobs)
    if should_gc_blobs:
        for row in conn.execute(
            """SELECT DISTINCT body_blob_sha256 FROM raw_events
               WHERE id IN (SELECT value FROM json_each(?))
                 AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != ''""",
            (json.dumps(ids),),
        ).fetchall():
            sha = str(row[0] or "").strip().lower()
            if _is_valid_sha256_hex(sha):
                updates.add(("blob_gc", sha))

    # Queue atomic Markdown-First withdrawal whenever L0 evidence is deleted, corrected, or restricted.
    from .md_memory_bridge import is_markdown_memory_active

    md_active = is_markdown_memory_active(store.data_dir)
    if md_active or (store.data_dir / "dream_runs").is_dir():
        action = "md_memory" if md_active else "daily"
        if withdraw_md is True:
            updates.update((action, rid) for rid in ids)
        elif withdraw_md is None:
            raw_ids_json = json.dumps(ids)
            restricted_rows = conn.execute(
                """SELECT id FROM raw_events
                   WHERE id IN (SELECT value FROM json_each(?))
                     AND (deleted != 0 OR privacy_tier NOT IN ('shareable', 'redacted')
                          OR source = 'vault' COLLATE NOCASE OR source LIKE 'vault.%')""",
                (raw_ids_json,),
            ).fetchall()
            updates.update((action, str(r[0])) for r in restricted_rows)

    if root.is_dir() and not root.is_symlink() and any(root.iterdir()):
        from . import wiki_projection

        raw_ids = json.dumps(ids)
        updates.add(("index", "memory"))
        if wiki_projection.has_projections(root):
            updates.update(("wiki", rid) for rid in ids)
        decisions = list(conn.execute(
            """SELECT DISTINCT d.id, d.project, d.valid_at
               FROM decision_evidence de JOIN decisions d ON d.id=de.decision_id
               WHERE de.raw_id IN (SELECT value FROM json_each(?))""", (raw_ids,),
        ))
        for row in decisions:
            updates.add(("project", row["project"]))
            updates.add(("day", _date(row["valid_at"])))
        for row in conn.execute(
            """SELECT DISTINCT m.project FROM memory_evidence me JOIN memories m ON m.id=me.memory_id
               WHERE me.raw_id IN (SELECT value FROM json_each(?)) AND m.project IS NOT NULL""",
            (raw_ids,),
        ):
            updates.add(("project", row[0]))
        for row in conn.execute(
            """SELECT p.project, p.parent_project FROM project_profiles p
               WHERE EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(p.evidence_ids_json)
                         THEN p.evidence_ids_json ELSE '[]' END)
                            WHERE value IN (SELECT value FROM json_each(?)))""",
            (raw_ids,),
        ):
            updates.add(("project", row["project"]))
            if row["parent_project"]:
                updates.add(("project", row["parent_project"]))
        for row in conn.execute(
            """WITH impacted(raw_id) AS (
                   SELECT value FROM json_each(?) UNION
                   SELECT raw_id FROM decision_evidence WHERE decision_id IN (SELECT value FROM json_each(?))
               )
               SELECT id,project,t_start,t_end,markdown_path FROM episodes
               WHERE id IN (SELECT episode_id FROM episode_events WHERE raw_id IN impacted
                            UNION SELECT episode_id FROM raw_events WHERE id IN impacted)""",
            (raw_ids, json.dumps([d["id"] for d in decisions])),
        ):
            if row["markdown_path"]:
                updates.add(("episode", row["id"]))
            if row["project"]:
                updates.add(("project", row["project"]))
            start, end = _date(row["t_start"]), _date(row["t_end"])
            updates.add(("day", start))
            if start != end and not (root / "daily").is_symlink():
                updates.update(("day", f.stem) for f in (root / "daily").glob("*.md") if start <= f.stem <= end)
    _enqueue(store, conn, updates, now)


def plan_memory_updates(
    store: HubStore, conn: sqlite3.Connection, projects: set[str | None], now: int,
) -> None:
    """Refresh only existing generated pages for the affected projects and index (legacy mode only)."""
    from .md_memory_bridge import is_markdown_memory_active

    if is_markdown_memory_active(store.data_dir):
        return
    root = store.markdown.root
    if not root.is_dir() or root.is_symlink() or not any(root.iterdir()):
        return
    updates = {("index", "memory")}
    updates.update(("project", project) for project in projects if project)
    _enqueue(store, conn, updates, now)


def plan_decision_updates(
    store: HubStore, conn: sqlite3.Connection, decision_id: str, now: int,
) -> None:
    """Refresh generated pages listing a decision without withdrawing its raw events (legacy mode only)."""
    from .md_memory_bridge import is_markdown_memory_active

    if is_markdown_memory_active(store.data_dir):
        return
    root = store.markdown.root
    if not root.is_dir() or root.is_symlink() or not any(root.iterdir()):
        return
    decision = conn.execute(
        "SELECT project,valid_at FROM decisions WHERE id=?", (decision_id,)
    ).fetchone()
    if decision is None:
        return
    updates = {("index", "memory"), ("day", _date(decision["valid_at"]))}
    if decision["project"]:
        updates.add(("project", decision["project"]))
    for row in conn.execute(
        """SELECT DISTINCT ep.id FROM decision_evidence de
           JOIN episode_events ee ON ee.raw_id=de.raw_id
           JOIN episodes ep ON ep.id=ee.episode_id
           WHERE de.decision_id=? AND ep.markdown_path IS NOT NULL""",
        (decision_id,),
    ):
        updates.add(("episode", row["id"]))
    _enqueue(store, conn, updates, now)


def plan_privacy_override(
    store: HubStore, conn: sqlite3.Connection, raw_id: str, now: int,
) -> None:
    """Queue a durable L0 `_privacy_overrides.jsonl` append inside the privacy-update transaction."""
    if not raw_id:
        return
    _enqueue(store, conn, {("privacy_override", raw_id)}, now)


def _enqueue(
    store: HubStore, conn: sqlite3.Connection, updates: set[tuple[str, str]], now: int,
) -> None:
    if updates:
        ticket = new_ulid("wd_")
        conn.executemany(
            """INSERT INTO withdrawal_jobs(kind, item, ticket, changed_at) VALUES (?,?,?,?)
               ON CONFLICT(kind,item) DO UPDATE SET ticket=excluded.ticket, changed_at=excluded.changed_at""",
            [(kind, key, ticket, now) for kind, key in sorted(updates)],
        )
        store._withdrawal_pending.add(conn)


_SYNC_BLOB_GC_MAX_UNINDEXED_ROWID = 20_000


def _has_body_blob_index(conn: sqlite3.Connection) -> bool:
    """Return True iff SQLite plans an indexed SEARCH on `body_blob_sha256` (never a full table SCAN)."""
    rows = conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT 1 FROM raw_events "
        "WHERE deleted = 0 AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != '' "
        "AND body_blob_sha256 = ? LIMIT 1",
        ("0" * 64,),
    ).fetchall()
    details = [str(r[-1] or "").upper() for r in rows]
    return any("SEARCH RAW_EVENTS USING" in d and "BODY_BLOB_SHA256" in d for d in details)


def cleanup_unreferenced_blobs_for_shas(
    store: HubStore,
    shas: list[str] | set[str],
    *,
    allow_full_scan: bool = False,
) -> dict[str, int]:
    """Delete candidate content-addressed blobs strictly AFTER commit iff zero active rows reference them.

    Never holds a SQLite write lock during the DB refcount check and refuses symlinks/non-regular files.
    When `allow_full_scan=False` (default for synchronous `flush_updates()`), fails fast in O(1) on large
    unindexed DBs (`MAX(rowid) > _SYNC_BLOB_GC_MAX_UNINDEXED_ROWID` without a `body_blob_sha256` index)
    so withdrawals never stall on a multi-GB full-table scan; periodic `gc_unreferenced_blobs()` reaps
    any deferred orphans cleanly.
    """
    candidates = sorted(
        {
            s.strip().lower()
            for s in shas
            if isinstance(s, str) and _is_valid_sha256_hex(s.strip().lower())
        }
    )
    if not candidates:
        return {"checked": 0, "still_referenced": 0, "deleted": 0, "deferred_unindexed": 0}

    # Skip disk/DB work for SHAs that are not present as regular files on disk.
    present = [sha for sha in candidates if store.blobs.has_blob(sha)]
    if not present:
        return {"checked": len(candidates), "still_referenced": 0, "deleted": 0, "deferred_unindexed": 0}

    still_referenced: set[str] = set()
    with store._tx(False) as conn:
        if not allow_full_scan and not _has_body_blob_index(conn):
            max_rowid = int(
                conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()[0] or 0
            )
            if max_rowid > _SYNC_BLOB_GC_MAX_UNINDEXED_ROWID:
                return {
                    "checked": len(candidates),
                    "still_referenced": 0,
                    "deleted": 0,
                    "deferred_unindexed": len(present),
                }
        if len(present) == 1:
            sha = present[0]
            ref = conn.execute(
                "SELECT 1 FROM raw_events "
                "WHERE deleted = 0 AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != '' "
                "AND body_blob_sha256 = ? LIMIT 1",
                (sha,),
            ).fetchone()
            if ref is not None:
                still_referenced.add(sha)
        else:
            for start in range(0, len(present), 400):
                batch = present[start : start + 400]
                for row in conn.execute(
                    """SELECT DISTINCT body_blob_sha256 FROM raw_events
                       WHERE deleted = 0
                         AND body_blob_sha256 IS NOT NULL
                         AND body_blob_sha256 != ''
                         AND body_blob_sha256 IN (SELECT value FROM json_each(?))""",
                    (json.dumps(batch),),
                ).fetchall():
                    if row[0]:
                        still_referenced.add(str(row[0]).strip().lower())

    deleted = 0
    for sha in present:
        if sha in still_referenced:
            continue
        if store.blobs.delete_blob(sha):
            deleted += 1
    return {
        "checked": len(candidates),
        "still_referenced": len(still_referenced),
        "deleted": deleted,
        "deferred_unindexed": 0,
    }


def gc_unreferenced_blobs(
    store: HubStore,
    *,
    min_age_seconds: float = 3600.0,
    max_delete: int = 2000,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Collect active `body_blob_sha256` references (read-only) and run bounded orphan blob GC."""
    if store.read_only and not dry_run:
        raise PermissionError("Cannot delete orphan blobs on a read-only HubStore (use dry_run=True).")
    with store._tx(False) as conn:
        referenced_shas = {
            str(row[0]).strip().lower()
            for row in conn.execute(
                "SELECT DISTINCT body_blob_sha256 FROM raw_events "
                "WHERE deleted = 0 AND body_blob_sha256 IS NOT NULL AND body_blob_sha256 != ''"
            ).fetchall()
            if row[0]
        }
    return store.blobs.gc_orphan_blobs(
        referenced_shas,
        min_age_seconds=min_age_seconds,
        max_delete=max_delete,
        dry_run=dry_run,
    )


def _clear_if_done(store: HubStore, conn: sqlite3.Connection) -> None:
    # The writer lock serializes this check with a concurrent _enqueue().
    if not conn.execute("SELECT 1 FROM withdrawal_jobs WHERE kind='md_memory' LIMIT 1").fetchone():
        clear_withdrawal_pending(store.data_dir)


def flush_updates(store: HubStore) -> None:
    """Replay committed work only. A failure leaves the queue for the next writable open."""
    with store._tx(False) as conn:
        rows = conn.execute(
            "SELECT kind,item,ticket,changed_at FROM withdrawal_jobs ORDER BY changed_at,kind,item"
        ).fetchall()
    if not rows:
        if markdown_withdrawal_pending(store.data_dir):
            # A prior process may have rolled back after publishing the fence.
            with store._tx(True) as conn:
                _clear_if_done(store, conn)
        return
    pending = {(r["kind"], r["item"]) for r in rows}
    tombstones = [r for r in rows if r["kind"] == "tombstone"]
    if tombstones:
        # A crash may have followed the durable append but preceded the
        # acknowledgement. Do not duplicate the existing L0 record on retry.
        recorded = store.raw_log.deleted_ids()
        for r in tombstones:
            if r["item"] not in recorded:
                store.raw_log.record_tombstone(r["item"], r["changed_at"])
    priv_rows = [r for r in rows if r["kind"] == "privacy_override"]
    if priv_rows:
        existing_overrides = store.raw_log.privacy_overrides()
        to_write: list[tuple[str, str, int, bool | None]] = []
        with store._tx(False) as conn:
            for r in priv_rows:
                rid = str(r["item"])
                row = conn.execute(
                    "SELECT privacy_tier, event_json, updated_at, deleted FROM raw_events WHERE id=?",
                    (rid,),
                ).fetchone()
                if row is None or int(row["deleted"] or 0) != 0:
                    continue
                tier = str(row["privacy_tier"] or "local_only")
                upd_ms = int(row["updated_at"] or r["changed_at"])
                lock_val: bool | None = None
                try:
                    ev_obj = json.loads(row["event_json"] or "{}")
                    priv_obj = ev_obj.get("privacy") if isinstance(ev_obj, dict) else None
                    if isinstance(priv_obj, dict) and isinstance(priv_obj.get("locked"), bool):
                        lock_val = priv_obj["locked"]
                except ValueError:
                    lock_val = None
                to_write.append((rid, tier, upd_ms, lock_val))
        # Append & fsync outside the SQLite read transaction to avoid pinning WAL snapshots.
        for rid, tier, upd_ms, lock_val in to_write:
            prev = existing_overrides.get(rid)
            if (
                prev is not None
                and prev.get("tier") == tier
                and prev.get("updated_at") == upd_ms
                and prev.get("lock") == lock_val
            ):
                continue
            store.raw_log.record_privacy_override(rid, tier, upd_ms, lock=lock_val)
            existing_overrides[rid] = {"tier": tier, "updated_at": upd_ms, "lock": lock_val}
    md = store.markdown
    if not md.root.is_symlink() and md.root.is_dir():
        for kind, key in sorted(pending):
            if kind == "episode":
                with store._tx(False) as conn:
                    row = conn.execute("SELECT markdown_path FROM episodes WHERE id=?", (key,)).fetchone()
                if row and row[0] and md.matches_generated(Path(row[0]), "episode", id=key):
                    store.sync_markdown_for_episode(key, allow_legacy_scrub=True)
            elif kind == "day" and md.matches_generated(Path("daily") / f"{key}.md", "daily", date=key):
                store.sync_markdown_for_day(key, allow_legacy_scrub=True)
            elif kind == "project" and md.matches_generated(
                Path("projects") / f"{_slug(key, 64)}.md", "project", project=key
            ):
                store.sync_markdown_for_project(key, allow_legacy_scrub=True)
        if ("index", "memory") in pending and (
            md.matches_generated(Path("MEMORY.md"), "memory_index")
            or any(md.matches_generated(Path("memories") / f"{name}.md", "memory_view")
                   for name in ("facts", "preferences", "manual", "workflows"))
        ):
            store.sync_markdown_memory_layer(existing_only=True, allow_legacy_scrub=True)
    md_withdraw_ids = {key for kind, key in pending if kind == "md_memory"}
    deferred = False
    if md_withdraw_ids:
        from .md_memory import InvalidMarkdownCitations, MarkdownMemoryStore, WithdrawalDeferred
        from .memory_layout import memory_root_dir

        root = memory_root_dir(store.data_dir)
        if markdown_memory_unavailable(store.data_dir) or root.is_symlink() or not root.is_dir():
            deferred = True
        else:
            try:
                MarkdownMemoryStore(root, _withdrawal_worker=True).withdraw_evidence(md_withdraw_ids)
            except (InvalidMarkdownCitations, WithdrawalDeferred):
                deferred = True
            except (ValueError, OSError):
                if not markdown_memory_unavailable(store.data_dir):
                    raise
                deferred = True

    from .daily_receipts import withdraw_daily

    withdraw_daily(store, md_withdraw_ids | {key for kind, key in pending if kind in {"daily", "tombstone"}})

    blob_gc_shas = [
        str(r["item"]).strip().lower()
        for r in rows
        if r["kind"] == "blob_gc" and str(r["item"] or "").strip()
    ]
    if blob_gc_shas:
        cleanup_unreferenced_blobs_for_shas(store, blob_gc_shas)

    from . import wiki_projection

    with store._tx(True) as conn:
        # Serialize changes to system-generated cards and their backups with publication.
        wiki_projection.withdraw_projections(md.root, {key for kind, key in pending if kind == "wiki"})
        if tombstones:
            # Clear stale blob pointer on soft-deleted rows via O(1) primary-key update.
            conn.executemany(
                "UPDATE raw_events SET body_blob_sha256 = NULL "
                "WHERE id = ? AND deleted != 0 AND body_blob_sha256 IS NOT NULL",
                [(r["item"],) for r in tombstones],
            )
        # Do not acknowledge a newer withdrawal enqueued during materialization.
        conn.executemany(
            "DELETE FROM withdrawal_jobs WHERE kind=? AND item=? AND ticket=?",
            [(r["kind"], r["item"], r["ticket"]) for r in rows
             if not deferred or r["kind"] != "md_memory"],
        )
        if md_withdraw_ids or markdown_withdrawal_pending(store.data_dir):
            _clear_if_done(store, conn)


def withdraw_memories(
    conn: sqlite3.Connection, ids: set[str], now: int, *, deleted_source: bool = False
) -> None:
    """A later correction never restores a premise that was previously erased."""
    if not ids:
        return
    args = (json.dumps(sorted(ids)),)
    conn.execute(
        """UPDATE memories SET needs_review=1, privacy_tier='local_only', procedural=0,
               source_review=CASE WHEN ? OR source_review='missing' THEN 'missing' ELSE 'changed' END,
               procedural_promoted_at=NULL, revision=revision+1, updated_at=?
           WHERE id IN (SELECT value FROM json_each(?))""",
        (int(deleted_source), now, *args),
    )
    conn.execute("DELETE FROM memories_fts WHERE memory_id IN (SELECT value FROM json_each(?))", args)
    for table in ("entity_edges", "semantic_vectors"):
        conn.execute(
            f"DELETE FROM {table} WHERE item_kind='memory' AND item_id IN (SELECT value FROM json_each(?))",
            args,
        )


def correct_evidence(
    store: HubStore, conn: sqlite3.Connection, raw_id: str, now: int, *, live_episode: str | None = None
) -> None:
    """The same source ID now refers to different words. Keep the provenance, revoke old conclusions."""
    plan_updates(store, conn, [raw_id], now, tombstone=False, withdraw_md=True, gc_blobs=False)
    episodes = conn.execute(
        """SELECT ee.episode_id,e.status FROM episode_events ee JOIN episodes e ON e.id=ee.episode_id
           WHERE ee.raw_id=?""", (raw_id,),
    ).fetchall()
    for row in episodes:
        reset_episode(conn, row[0], now)
        # A live-state record represents the latest value. Erase the obsolete
        # summary without scheduling another narrative pass on each refresh.
        if row[0] == live_episode and row[1] == "curated":
            conn.execute("UPDATE episodes SET status='curated' WHERE id=?", (row[0],))
    mems = {r[0] for r in conn.execute("SELECT memory_id FROM memory_evidence WHERE raw_id=?", (raw_id,))}
    decs = {r[0] for r in conn.execute("SELECT decision_id FROM decision_evidence WHERE raw_id=?", (raw_id,))}
    withdraw_memories(conn, mems, now)
    withdraw_decisions(conn, decs, now)
    for table in ("project_profiles", "user_profiles"):
        conn.execute(
            f"""UPDATE {table} SET needs_review=1
                WHERE EXISTS (SELECT 1 FROM json_each(
                    CASE WHEN json_valid(evidence_ids_json) THEN evidence_ids_json ELSE '[]' END
                ) WHERE value=?)""",
            (raw_id,),
        )
    store._invalidate_entity_df_cache()
    store._invalidate_semantic_cache()
