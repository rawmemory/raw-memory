"""Fail-Closed Redacted Mobile Snapshot Exporter & Feedback Queue Consumer (`REC-221`).

Exports a read-only mobile snapshot into the user's own iCloud Drive container
(`~/Library/Mobile Documents/iCloud~...~RecordForAgent/Documents/RawMemory/` or custom dir):
- `MEMORY.md` (rendered strictly from verified shareable/redacted data, capped <=200 lines)
- `memory_v2.json` (`about_me`, `active_projects`, `people`, `commitments`, `knowledge_cards`)
- `timeline/YYYY-MM-DD.json` (scene-grouped moments with 100% L0-verified verbatim quotes)
- `people/<slug>.md` (Markdown person profiles)
- `mobile_fts.sqlite` (lightweight read-only SQLite FTS5 index for <10ms offline mobile search)
- `snapshot_manifest.json` (written LAST atomically with SHA-256 checksums for every exported file)

Hard security invariants:
1. NEVER reads, imports, or references `context-vault`.
2. Strictly excludes every `local_only` or `source='vault'` raw event, memory, episode, decision,
   project profile, user profile, or knowledge card, including items whose evidence references
   any `local_only` / `vault` record.
3. Prunes stale `timeline/*.json` and `people/*.md` files on re-export so downgraded/deleted data
   cannot linger in iCloud Drive.
4. Refuses symlinks and validates every generated filename against strict allowlist regexes.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import tempfile
import time
from contextlib import closing, nullcontext
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

from .atomic_io import (
    atomic_write_json,
    atomic_write_text,
    ensure_valid_tempdir,
)
from .audio_curation import transcript_hash
from .audio_highlights import marked_turns, matches_reviewed_turn
from .audio_narrative import build_fallback_timeline_days, validate_and_filter_timeline_day
from .cloud_files import is_placeholder, local_file_stat, safe_directory
from .conversation_signals import agent_episode_title
from .evidence_visibility import (
    evidence_sql,
    has_raw_blob_col,
    lookup_only_ids,
    safe_text,
    visible_profiles,
    voice_event,
    withheld_project_refs,
)
from .evidence_visibility import has_private_evidence as _has_private_evidence
from .markdown_sync import cap_markdown_index
from .md_memory import MAX_MARKDOWN_CARD_BYTES, read_regular_text_bounded
from .mobile_feedback import process_mobile_feedback_queues as process_mobile_feedback_queues
from .mobile_grounding import commitment_versions, snapshot_index
from .mobile_publish import (
    DEFAULT_HYDRATE_TIMEOUT_SECONDS,
    check_unchanged_snapshot_destination,
    load_local_sync_state,
    prewarm_owned_cloud_files,
    publish_snapshot,
    record_noop_check_sync_state,
    record_published_sync_state,
)
from .mobile_publish import assert_no_symlink as _assert_not_symlink
from .mobile_publish import mobile_publish_lock as _mobile_publish_lock
from .models import now_ms
from .privacy import redact_sensitive_text
from .project_resolver import is_noise_project_slug
from .store import HubStore, HubStoreError, _is_calendar_name_project
from .voice_calendar import closing_dates_match, moment_dates_match

MOBILE_SNAPSHOT_SCHEMA_VERSION = 1
MAX_NARRATIVE_JSON_BYTES = MAX_MARKDOWN_CARD_BYTES
_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+", re.UNICODE)
_CONFLICT_MSG = "Raw Memory changed while preparing mobile snapshot. Retry sync."
_DEFAULT_PUBLISH_SNAPSHOT = publish_snapshot
_DEFAULT_PREWARM_OWNED_CLOUD_FILES = prewarm_owned_cloud_files


def _stat_token(path: Path) -> tuple[Any, ...]:
    """Fail-closed stat fingerprint distinguishing absent, regular local, and unavailable files."""
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return ("missing",)
    except OSError:
        return ("error",)
    if not stat.S_ISREG(info.st_mode) or is_placeholder(path, info):
        return ("unavailable",)
    return ("file", info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _hash_event_json(event_json: str | None) -> str:
    return hashlib.sha256((event_json or "").encode("utf-8")).hexdigest()


def _resolve_raw_row_body(store: HubStore, row: sqlite3.Row) -> dict[str, Any]:
    """Resolve full body text via L0.5 `body_blob_sha256` so slim-index blobs preserve voice verification."""
    data = dict(row)
    sha = str(data.get("body_blob_sha256") or "").strip()
    if sha:
        try:
            blob = store.blobs.get_text(sha)
            txt = blob.get("text")
            if isinstance(txt, str):
                data["body_text"] = txt
        except (FileNotFoundError, ValueError, OSError, UnicodeDecodeError):
            pass
    return data


def _fetch_raw_guard_rows(
    conn: sqlite3.Connection, raw_ids: set[str]
) -> dict[str, tuple[sqlite3.Row, tuple[Any, ...]]]:
    fetched: dict[str, tuple[sqlite3.Row, tuple[Any, ...]]] = {}
    ordered = sorted(raw_ids)
    for start in range(0, len(ordered), 250):
        chunk = ordered[start : start + 250]
        rows = conn.execute(
            """SELECT r.id, r.source, r.deleted, r.privacy_tier, r.valid_until,
                      r.revision, r.content_hash, r.updated_at,
                      CASE WHEN r.source='voice' THEN r.source_id END AS source_id,
                      CASE WHEN r.source='voice' THEN r.t_start END AS t_start,
                      CASE WHEN r.source='voice' THEN r.t_end END AS t_end,
                      CASE WHEN r.source='voice' THEN r.body_text END AS body_text,
                      CASE WHEN r.source='voice' THEN r.body_blob_sha256 END AS body_blob_sha256,
                      CASE WHEN r.source='voice' THEN r.event_json END AS event_json
               FROM json_each(?) refs
               CROSS JOIN raw_events r ON r.id = refs.value""",
            (json.dumps(chunk),),
        ).fetchall()
        for row in rows:
            rid = str(row["id"])
            sig = (
                int(row["deleted"]),
                str(row["privacy_tier"] or ""),
                row["valid_until"],
                int(row["revision"]),
                row["content_hash"],
                int(row["updated_at"]),
                _hash_event_json(row["event_json"]) if row["source"] == "voice" else None,
            )
            fetched[rid] = (row, sig)
    return fetched


def _shareable_candidate_projects(
    conn: sqlite3.Connection,
    store: HubStore,
    candidates: set[str],
    *,
    at_ms: int,
) -> set[str]:
    """Check which candidate project slugs are agent-visible without scanning all raw_events."""
    clean = {c for c in candidates if c and c not in {"unassigned", "vault"}}
    if not clean:
        return set()
    dec_matched = {
        str(r[0])
        for r in conn.execute(
            f"""SELECT DISTINCT project FROM decisions
                WHERE project IN (SELECT value FROM json_each(?))
                  AND privacy_tier != 'local_only'
                  AND {evidence_sql("decision", at_ms=at_ms)}""",
            (json.dumps(sorted(clean)),),
        ).fetchall()
    }
    matched = set(dec_matched)
    remaining = sorted(clean - dec_matched)
    if not remaining:
        return matched
    has_blob = has_raw_blob_col(conn)
    voice_ok_sql = (
        "rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256) >= 1"
        if has_blob
        else "rm_voice_allowed(event_json, body_text, privacy_tier) >= 1"
    )
    mem_sql: str | None = None
    for proj in remaining:
        found = (
            conn.execute(
                """SELECT 1 FROM raw_events
                   WHERE deleted = 0 AND project = ? AND privacy_tier != 'local_only'
                     AND source != 'vault' COLLATE NOCASE AND source NOT LIKE 'vault.%'
                     AND source NOT IN ('voice', 'calendar.local')
                     AND (valid_until IS NULL OR valid_until > ?)
                   LIMIT 1""",
                (proj, at_ms),
            ).fetchone()
            is not None
        )
        if not found:
            found = (
                conn.execute(
                    f"""SELECT 1 FROM raw_events
                        WHERE deleted = 0 AND project = ? AND privacy_tier != 'local_only'
                          AND source = 'voice'
                          AND (valid_until IS NULL OR valid_until > ?)
                          AND {voice_ok_sql}
                        LIMIT 1""",
                    (proj, at_ms),
                ).fetchone()
                is not None
            )
        if not found:
            for cr in conn.execute(
                """SELECT DISTINCT
                          json_extract(event_json, '$.context.calendar'),
                          json_extract(event_json, '$.context.list')
                   FROM raw_events
                   WHERE deleted = 0 AND project = ? AND privacy_tier != 'local_only'
                     AND source = 'calendar.local'
                     AND (valid_until IS NULL OR valid_until > ?)""",
                (proj, at_ms),
            ).fetchall():
                if not _is_calendar_name_project(proj, cr[0], cr[1]):
                    found = True
                    break
        if not found:
            continue
        if is_noise_project_slug(proj):
            if mem_sql is None:
                mem_sql = store._active_memory_sql(conn, at_ms=at_ms)
            in_curated = (
                conn.execute(
                    "SELECT 1 FROM project_profiles WHERE project=? LIMIT 1", (proj,)
                ).fetchone()
                is not None
                or conn.execute(
                    f"SELECT 1 FROM memories WHERE deleted=0 AND project=? AND {mem_sql} LIMIT 1",
                    (proj,),
                ).fetchone()
                is not None
            )
            if not in_curated:
                continue
        matched.add(proj)
    return matched


def _export_episode_records(
    conn: sqlite3.Connection,
    store: HubStore,
    ep_rows: list[sqlite3.Row],
) -> list[dict[str, Any]]:
    """Build lightweight mobile-export episode records (only up to 16 earliest visible event_ids)."""
    voice_filter = store._voice_child_filter_sql(conn, "r")
    records: list[dict[str, Any]] = []
    for row in ep_rows:
        if (
            row["primary_source"] == "voice"
            and not (row["summary"] or "").strip()
            and not (row["overview"] or "").strip()
        ):
            full_ep = store._episode_dict(conn, row, agent=True)
            full_ep["event_ids"] = list(full_ep.get("event_ids") or [])[:16]
            records.append(full_ep)
            continue
        eid = str(row["id"])
        ev_ids: list[str] | None = None
        ee_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM episode_events WHERE episode_id=?", (eid,)
            ).fetchone()[0]
            or 0
        )
        if ee_count > 64:
            raw_ep_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_events WHERE episode_id=?", (eid,)
                ).fetchone()[0]
                or 0
            )
            if ee_count == raw_ep_count:
                fast_rows = conn.execute(
                    f"""SELECT r.id, r.t_start FROM raw_events r
                        WHERE r.episode_id = ? AND r.deleted = 0 AND {voice_filter}
                          AND EXISTS (
                              SELECT 1 FROM episode_events ee
                              WHERE ee.episode_id = ? AND ee.raw_id = r.id
                          )
                        ORDER BY r.t_start ASC LIMIT 32""",
                    (eid, eid),
                ).fetchall()
                if len(fast_rows) >= 16 and (
                    len(fast_rows) < 32 or fast_rows[15]["t_start"] != fast_rows[-1]["t_start"]
                ):
                    cutoff_t = int(fast_rows[15]["t_start"] or 0)
                    candidates = [
                        (int(x["t_start"] or 0), str(x["id"]))
                        for x in fast_rows
                        if int(x["t_start"] or 0) <= cutoff_t
                    ]
                    candidates.sort()
                    ev_ids = [cid for _, cid in candidates[:16]]
        if ev_ids is None:
            member_rows = conn.execute(
                f"""SELECT ee.raw_id FROM episode_events ee
                    CROSS JOIN raw_events r ON r.id = ee.raw_id
                    WHERE ee.episode_id = ? AND r.deleted = 0 AND {voice_filter}
                    ORDER BY r.t_start ASC, r.id LIMIT 16""",
                (eid,),
            ).fetchall()
            ev_ids = [str(x[0]) for x in member_rows]
        records.append(
            {
                "id": eid,
                "title": agent_episode_title(row["title"], row["primary_source"]),
                "summary": row["summary"],
                "overview": row["overview"],
                "project": row["project"],
                "primary_source": row["primary_source"],
                "t_end": row["t_end"],
                "updated_at": row["updated_at"],
                "event_ids": ev_ids,
            }
        )
    return records


def _hash_rows(rows: list[tuple[Any, ...]]) -> str:
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _memory_rows_digest(rows: list[sqlite3.Row]) -> str:
    ordered = sorted(
        (
            (
                str(r["id"]),
                str(r["title"] or ""),
                str(r["body"] or ""),
                str(r["tags_json"] or ""),
                int(r["revision"]),
                int(r["updated_at"]),
            )
            for r in rows
        ),
        key=lambda item: item[0],
    )
    return _hash_rows(ordered)


def _curated_table_fingerprints(
    conn: sqlite3.Connection, store: HubStore
) -> dict[str, tuple[Any, ...] | None]:
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    out: dict[str, tuple[Any, ...] | None] = {}

    if "memories" in tables:
        m_cols = store._memory_columns(conn)
        decayed_expr = "COALESCE(SUM(COALESCE(decayed, 0)), 0)" if "decayed" in m_cols else "0"
        expires_expr = (
            "COALESCE(SUM(COALESCE(expires_at, 0)), 0)" if "expires_at" in m_cols else "0"
        )
        out["memories"] = tuple(
            conn.execute(
                f"""SELECT COUNT(*),
                           COALESCE(SUM(CASE WHEN deleted != 0 THEN 1 ELSE 0 END), 0),
                           COALESCE(SUM(CASE WHEN privacy_tier IN ('shareable','redacted') THEN 1 ELSE 0 END), 0),
                           COALESCE(SUM(revision), 0),
                           COALESCE(MAX(updated_at), 0),
                           COALESCE(SUM(updated_at), 0),
                           COALESCE(SUM(CASE WHEN needs_review != 0 THEN 1 ELSE 0 END), 0),
                           {decayed_expr},
                           {expires_expr},
                           COALESCE(SUM(rowid), 0)
                    FROM memories"""
            ).fetchone()
        )
    else:
        out["memories"] = None

    if "memory_evidence" in tables:
        out["memory_evidence"] = tuple(
            conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(rowid), 0), COALESCE(MAX(rowid), 0) FROM memory_evidence"
            ).fetchone()
        )
    else:
        out["memory_evidence"] = None

    if "decisions" in tables:
        out["decisions"] = tuple(
            conn.execute(
                """SELECT COUNT(*),
                          COALESCE(SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN status = 'retracted' THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(CASE WHEN privacy_tier IN ('shareable','redacted') THEN 1 ELSE 0 END), 0),
                          COALESCE(SUM(revision), 0),
                          COALESCE(MAX(updated_at), 0),
                          COALESCE(SUM(rowid), 0)
                   FROM decisions"""
            ).fetchone()
        )
    else:
        out["decisions"] = None

    if "decision_evidence" in tables:
        out["decision_evidence"] = tuple(
            conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(rowid), 0), COALESCE(MAX(rowid), 0) FROM decision_evidence"
            ).fetchone()
        )
    else:
        out["decision_evidence"] = None

    if "project_profiles" in tables:
        pp_cols = {r[1] for r in conn.execute("PRAGMA table_info(project_profiles)").fetchall()}
        pp_parent = "parent_project" if "parent_project" in pp_cols else "NULL"
        pp_nr = "COALESCE(needs_review, 0)" if "needs_review" in pp_cols else "0"
        pp_rows = [
            tuple(r)
            for r in conn.execute(
                f"""SELECT project, display_name, {pp_parent}, summary, repos_json, domains_json,
                           status_pointers_json, tech_notes_json, evidence_ids_json,
                           updated_by, {pp_nr}, updated_at
                    FROM project_profiles
                    ORDER BY project ASC"""
            ).fetchall()
        ]
        out["project_profiles"] = (len(pp_rows), _hash_rows(pp_rows))
    else:
        out["project_profiles"] = None

    if "user_profiles" in tables:
        up_cols = {r[1] for r in conn.execute("PRAGMA table_info(user_profiles)").fetchall()}
        up_nr = "COALESCE(needs_review, 0)" if "needs_review" in up_cols else "0"
        up_rows = [
            tuple(r)
            for r in conn.execute(
                f"""SELECT profile_key, static_traits_json, dynamic_focus_json,
                           evidence_ids_json, updated_by, {up_nr}, updated_at
                    FROM user_profiles
                    ORDER BY profile_key ASC"""
            ).fetchall()
        ]
        out["user_profiles"] = (len(up_rows), _hash_rows(up_rows))
    else:
        out["user_profiles"] = None

    if "mobile_commitment_heads" in tables:
        out["mobile_commitment_heads"] = tuple(
            conn.execute(
                """SELECT COUNT(*),
                          COALESCE(SUM(base_revision), 0),
                          COALESCE(SUM(last_revision), 0),
                          COALESCE(SUM(rowid), 0)
                   FROM mobile_commitment_heads"""
            ).fetchone()
        )
    else:
        out["mobile_commitment_heads"] = None

    if "mobile_receipts" in tables:
        out["mobile_receipts"] = tuple(
            conn.execute(
                """SELECT COUNT(*),
                          COALESCE(MAX(sent_at_ms), 0),
                          COALESCE(SUM(sent_at_ms), 0),
                          COALESCE(SUM(rowid), 0)
                   FROM mobile_receipts"""
            ).fetchone()
        )
    else:
        out["mobile_receipts"] = None

    if "voice_private_windows" in tables:
        out["voice_private_windows"] = tuple(
            conn.execute(
                """SELECT COUNT(*),
                          COALESCE(MAX(t_end), 0),
                          COALESCE(SUM(t_start), 0),
                          COALESCE(SUM(t_end), 0),
                          COALESCE(SUM(rowid), 0)
                   FROM voice_private_windows"""
            ).fetchone()
        )
    else:
        out["voice_private_windows"] = None

    return out


@dataclass(frozen=True)
class _SnapshotGuard:
    """Compact MVCC consistency guard verified under HubStore's publish transaction.

    Tolerates unrelated live collector writes (e.g. shareable `window`/`browser`/`ai_chat`/
    `clipboard` appends to open `pending_curation` episodes or checkpoint/status updates)
    while failing closed with HTTP 409 on any privacy downgrade, deletion, expiry, edit,
    curated table mutation, episode taint, project withholding, or sidecar file change.
    """

    cited_raw_state: dict[str, tuple[Any, ...]]
    exported_voice_ids: frozenset[str]
    curated_fingerprints: dict[str, tuple[Any, ...] | None]
    exported_memory_ids: frozenset[str]
    exported_memories_digest: str
    exported_decision_ids: frozenset[str]
    exported_commitment_versions: dict[str, dict[str, Any]]
    exported_episodes: dict[str, tuple[Any, ...]]
    exported_user_profile_keys: frozenset[str]
    exported_profile_project_slugs: frozenset[str]
    exported_project_slugs_non_withheld: frozenset[str]
    watched_file_stats: dict[Path, tuple[Any, ...]]
    missing_cited_at_capture: bool = False
    markdown_memory_active: bool = False
    earliest_expiry_ms: int | None = None

    def watched_files_unchanged(self) -> bool:
        return all(_stat_token(path) == expected for path, expected in self.watched_file_stats.items())

    def verify(self, conn: sqlite3.Connection, store: HubStore) -> None:
        publish_now = now_ms()
        if self.missing_cited_at_capture:
            raise HubStoreError(_CONFLICT_MSG, 409)

        if self.cited_raw_state:
            actual_raw = _fetch_raw_guard_rows(conn, set(self.cited_raw_state))
            if len(actual_raw) != len(self.cited_raw_state):
                raise HubStoreError(_CONFLICT_MSG, 409)
            for rid, expected_sig in self.cited_raw_state.items():
                entry = actual_raw.get(rid)
                if entry is None:
                    raise HubStoreError(_CONFLICT_MSG, 409)
                row, actual_sig = entry
                if actual_sig != expected_sig:
                    raise HubStoreError(_CONFLICT_MSG, 409)
                if (
                    int(row["deleted"]) != 0
                    or str(row["privacy_tier"] or "") not in ("shareable", "redacted")
                    or (row["valid_until"] is not None and int(row["valid_until"]) <= publish_now)
                ):
                    raise HubStoreError(_CONFLICT_MSG, 409)
                if rid in self.exported_voice_ids and voice_event(_resolve_raw_row_body(store, row)) is None:  # type: ignore[arg-type]
                    raise HubStoreError(_CONFLICT_MSG, 409)

        if _curated_table_fingerprints(conn, store) != self.curated_fingerprints:
            raise HubStoreError(_CONFLICT_MSG, 409)

        if not self.markdown_memory_active and self.exported_memory_ids:
            m_cols = store._memory_columns(conn)
            mem_where = [
                "m.deleted=0",
                "m.needs_review=0",
                "m.privacy_tier IN ('shareable', 'redacted')",
            ]
            mem_params: list[Any] = []
            if "decayed" in m_cols:
                mem_where.append("COALESCE(m.decayed, 0) = 0")
            if "expires_at" in m_cols:
                mem_where.append("(m.expires_at IS NULL OR m.expires_at > ?)")
                mem_params.append(publish_now)
            mem_where.append(evidence_sql("memory", "m", at_ms=publish_now))
            mem_rows: list[sqlite3.Row] = []
            mem_ids = sorted(self.exported_memory_ids)
            for start in range(0, len(mem_ids), 250):
                chunk = mem_ids[start : start + 250]
                mem_rows.extend(
                    conn.execute(
                        f"""SELECT m.* FROM json_each(?) refs
                            CROSS JOIN memories m ON m.id = refs.value
                            WHERE {' AND '.join(mem_where)}""",
                        [json.dumps(chunk), *mem_params],
                    ).fetchall()
                )
            if len(mem_rows) != len(self.exported_memory_ids):
                raise HubStoreError(_CONFLICT_MSG, 409)
            if _memory_rows_digest(mem_rows) != self.exported_memories_digest:
                raise HubStoreError(_CONFLICT_MSG, 409)
            reloaded_commitments = [
                store._memory_dict(conn, r) for r in mem_rows if r["kind"] == "commitment"
            ]
            actual_cv = {
                k: v.export() for k, v in commitment_versions(conn, reloaded_commitments).items()
            }
            if actual_cv != self.exported_commitment_versions:
                raise HubStoreError(_CONFLICT_MSG, 409)
        elif not self.markdown_memory_active and self.exported_commitment_versions:
            raise HubStoreError(_CONFLICT_MSG, 409)

        if not self.markdown_memory_active and self.exported_user_profile_keys:
            up_keys = sorted(self.exported_user_profile_keys)
            up_rows = conn.execute(
                """SELECT u.* FROM json_each(?) refs
                   CROSS JOIN user_profiles u ON u.profile_key = refs.value""",
                (json.dumps(up_keys),),
            ).fetchall()
            if len(up_rows) != len(up_keys) or len(visible_profiles(conn, up_rows)) != len(up_keys):
                raise HubStoreError(_CONFLICT_MSG, 409)

        if not self.markdown_memory_active and self.exported_decision_ids:
            dec_count = 0
            dec_ids = sorted(self.exported_decision_ids)
            for start in range(0, len(dec_ids), 250):
                chunk = dec_ids[start : start + 250]
                dec_count += int(
                    conn.execute(
                        f"""SELECT COUNT(*) FROM json_each(?) refs
                            CROSS JOIN decisions d ON d.id = refs.value
                            WHERE d.status='active'
                              AND d.privacy_tier IN ('shareable', 'redacted')
                              AND {evidence_sql("decision", "d", at_ms=publish_now)}""",
                        (json.dumps(chunk),),
                    ).fetchone()[0]
                )
            if dec_count != len(self.exported_decision_ids):
                raise HubStoreError(_CONFLICT_MSG, 409)

        if self.exported_episodes:
            actual_eps: dict[str, tuple[Any, ...]] = {}
            ep_ids = sorted(self.exported_episodes)
            for start in range(0, len(ep_ids), 250):
                chunk = ep_ids[start : start + 250]
                rows = conn.execute(
                    f"""SELECT e.id, e.title, e.summary, e.overview, e.project,
                               e.primary_source, e.privacy_tier, e.boundary_reason
                        FROM json_each(?) refs
                        CROSS JOIN episodes e ON e.id = refs.value
                        WHERE {evidence_sql("episode", "e", at_ms=publish_now)}""",
                    (json.dumps(chunk),),
                ).fetchall()
                for r in rows:
                    actual_eps[str(r["id"])] = (
                        r["title"],
                        r["summary"],
                        r["overview"],
                        r["project"],
                        r["primary_source"],
                        r["privacy_tier"],
                        r["boundary_reason"],
                    )
            if actual_eps != self.exported_episodes:
                raise HubStoreError(_CONFLICT_MSG, 409)

        check_profiles = not self.markdown_memory_active
        if self.exported_profile_project_slugs and withheld_project_refs(
            conn, set(self.exported_profile_project_slugs), check_profiles=check_profiles
        ):
            raise HubStoreError(_CONFLICT_MSG, 409)
        if self.exported_project_slugs_non_withheld and withheld_project_refs(
            conn, set(self.exported_project_slugs_non_withheld), check_profiles=check_profiles
        ):
            raise HubStoreError(_CONFLICT_MSG, 409)

        for path, expected_stat in self.watched_file_stats.items():
            if _stat_token(path) != expected_stat:
                raise HubStoreError(_CONFLICT_MSG, 409)


def _anchor_and_split_scenes(day: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> None:
    scenes = []
    for scene in day["scenes"]:
        current = None
        for moment in scene["moments"]:
            event = by_id[moment["evidence_id"]]
            title = moment.pop("scene_title", None) or scene["title"]
            if current is None or current["title"] != title:
                current = {
                    **scene,
                    "title": title,
                    "moments": [],
                    "started_at_ms": event["t_start"],
                    "ended_at_ms": event["t_start"],
                    "scene_id": f"scn_{day['date']}_{len(scenes) + 1:02d}",
                }
                scenes.append(current)
            current["ended_at_ms"] = max(current["ended_at_ms"], event["t_end"] or event["t_start"])
            current["moments"].append(moment)
            anchor = moment["audio_anchor"]
            quote = moment["verbatim_quote"]
            if not anchor or not quote:
                continue
            pinned = marked_turns(event["context"], event["spans"], event["body_text"])
            for span in [*pinned, *event["spans"]]:
                if not isinstance(span, dict) or quote not in str(span.get("text") or ""):
                    continue
                try:
                    start, end = float(span["start"]), float(span["end"])
                except (ValueError, OverflowError, TypeError, KeyError):
                    continue
                if math.isfinite(end) and 0 <= start < end <= anchor["duration_seconds"]:
                    anchor.update(offset_seconds=start, duration_seconds=round(end - start, 3))
                    break
    day["scenes"] = scenes


def _parse_iso_timestamp_ms(value: Any) -> int | None:
    """Parse an ISO-8601 date/datetime string (or numeric epoch) into deterministic epoch ms."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0:
            return None
        val = int(value)
        return val if val >= 1_000_000_000_000 else val * 1000
    raw = str(value).strip()
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        if val <= 0:
            return 0
        return val if val >= 1_000_000_000_000 else val * 1000
    try:
        dt = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    ms = int(dt.timestamp() * 1000)
    return ms if ms >= 0 else 0


def _markdown_card_timestamp_ms(card: Any, card_file: Path | None = None) -> int:
    """Resolve deterministic epoch-ms timestamp for a Markdown card (never wall-clock `now`)."""
    for candidate in (
        getattr(card, "updated_at", None),
        getattr(card, "created_at", None),
        getattr(card, "as_of", None),
    ):
        parsed = _parse_iso_timestamp_ms(candidate)
        if parsed is not None:
            return parsed
    if card_file is not None:
        try:
            info = card_file.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                return max(0, int(info.st_mtime_ns // 1_000_000))
        except OSError:
            pass
    return 0


def _profile_has_private_evidence(conn: sqlite3.Connection, raw_ev_ids: Any) -> bool:
    """Allow owner/Markdown profiles with empty evidence_ids=[], while failing closed on listed or malformed IDs."""
    if raw_ev_ids is None:
        return False
    if not isinstance(raw_ev_ids, list):
        return True
    if not raw_ev_ids:
        return False
    return _has_private_evidence(conn, raw_ev_ids)


def _slug(text: str, max_len: int = 48) -> str:
    cleaned = _SLUG_RE.sub("-", (text or "").strip()).strip("-").lower()
    return (cleaned[:max_len].strip("-")) or "unknown"


def _sha256_file(path: Path) -> tuple[str, int]:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise HubStoreError("Refusing to hash non-regular file in mobile snapshot", 400)
        h = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            for chunk in iter(lambda: fh.read(128 * 1024), b""):
                h.update(chunk)
                total += len(chunk)
        return h.hexdigest(), total
    finally:
        if fd >= 0:
            os.close(fd)


def discover_default_mobile_export_dir(home: Path | None = None) -> Path | None:
    """Resolve `RAW_MEMORY_MOBILE_EXPORT_DIR` or native iCloud `Record for Agent/Documents/RawMemory`."""
    env_dir = os.environ.get("RAW_MEMORY_MOBILE_EXPORT_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    h = (home or Path.home()).expanduser()
    mobile_docs = h / "Library" / "Mobile Documents"
    if mobile_docs.is_dir():
        try:
            containers = sorted(
                p
                for p in mobile_docs.iterdir()
                if p.is_dir() and not p.is_symlink() and "recordforagent" in p.name.lower()
            )
        except OSError:
            containers = []
        if containers:
            return containers[0] / "Documents" / "RawMemory"
    return None


def _load_shareable_knowledge_cards(
    data_dir: Path,
    hub_conn: sqlite3.Connection,
    limit: int = 120,
    *,
    all_evidence_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Fail-closed reader for `knowledge_cards.sqlite3` excluding `local_only`, `vault`, and tainted evidence."""
    kc_db = data_dir / "knowledge_cards.sqlite3"
    if not local_file_stat(kc_db):
        return []
    cards: list[dict[str, Any]] = []
    try:
        conn = sqlite3.connect(kc_db.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(knowledge_cards)").fetchall()}
            # Fail closed if required privacy column is absent
            if not {"privacy_tier", "status"} <= cols:
                return []
            where = ["privacy_tier IN ('shareable', 'redacted')"]
            if "deleted" in cols:
                where.append("COALESCE(deleted, 0) = 0")
            if "status" in cols:
                where.append("status = 'archived'")
            if "primary_source" in cols:
                where.append("COALESCE(primary_source, '') != 'vault'")

            has_items_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge_items'"
                ).fetchone()
                is not None
            )
            order_col = "updated_at" if "updated_at" in cols else "rowid"
            rows = conn.execute(
                f"SELECT * FROM knowledge_cards WHERE {' AND '.join(where)} ORDER BY {order_col} DESC LIMIT ?",
                (limit,),
            ).fetchall()
            for r in rows:
                rd = dict(r)
                sources_raw = str(rd.get("sources_json") or "[]")
                try:
                    sources = [str(s).lower() for s in json.loads(sources_raw)]
                except (ValueError, TypeError):
                    continue
                if any(src == "vault" or src.startswith("vault.") for src in sources):
                    continue

                card_id = str(rd.get("id") or "")
                card_ev_ids: list[str] = []
                invalid = False
                if has_items_tbl and card_id:
                    item_rows = conn.execute(
                        "SELECT evidence_ids_json,state,source_type FROM knowledge_items WHERE card_id=?",
                        (card_id,),
                    ).fetchall()
                    for ir in item_rows:
                        try:
                            if ir["state"] != "accepted" or str(
                                ir["source_type"]
                            ).lower().startswith("vault"):
                                invalid = True
                                break
                            parsed = json.loads(ir["evidence_ids_json"] or "[]")
                            if not isinstance(parsed, list) or not parsed:
                                invalid = True
                                break
                            card_ev_ids.extend(str(x) for x in parsed)
                        except (ValueError, TypeError):
                            invalid = True
                            break
                if invalid or _has_private_evidence(hub_conn, card_ev_ids):
                    continue

                # An archived card lives in a separate database. User corrections
                # replace the words behind a stable source ID. Require a
                # subsequent review before those statements can leave the Mac.
                try:
                    last_update = int(rd.get("updated_at") or rd.get("created_at") or 0)
                    reviewed_at = (
                        int(rd.get("archived_at") or 0) if "archived_at" in rd else last_update
                    )
                except (TypeError, ValueError, OverflowError):
                    continue
                if hub_conn.execute(
                    """SELECT 1 FROM json_each(?) refs CROSS JOIN raw_events r
                       WHERE r.id=refs.value AND NULLIF(MAX(
                           COALESCE(CAST(json_extract(r.event_json,'$.context.transcript_edited_at_ms') AS INTEGER), 0),
                           COALESCE(CAST(json_extract(r.event_json,'$.context.evidence_edited_at_ms') AS INTEGER), 0),
                           CASE WHEN r.source='voice'
                                AND json_extract(r.event_json,'$.context.raw_asr_transcript') IS NOT NULL
                                THEN COALESCE(
                                    CAST(json_extract(r.event_json,'$.context.verified_at_ms') AS INTEGER),
                                    r.updated_at,
                                    0
                                )
                                ELSE 0
                           END
                       ), 0) >= ?
                       LIMIT 1""",
                    (json.dumps(card_ev_ids), reviewed_at),
                ).fetchone():
                    continue

                title, _ = redact_sensitive_text(str(rd.get("title") or "").strip())
                summary, _ = redact_sensitive_text(
                    str(rd.get("summary") or rd.get("conclusion") or "").strip()[:400]
                )
                if not title and not summary:
                    continue
                if all_evidence_ids is not None:
                    all_evidence_ids.update(card_ev_ids)
                cards.append(
                    {
                        "id": card_id,
                        "title": title[:140],
                        "summary": summary,
                        "topic": safe_text(rd.get("project") or rd.get("topic")).strip() or None,
                        "evidence_ids": sorted(set(card_ev_ids))[:16],
                        "updated_at": last_update,
                    }
                )
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return cards


def _search_pairs(doc: dict[str, Any]) -> str:
    """Add Han pairs and preserve item numbers embedded in unspaced text."""
    pairs: dict[str, None] = {}
    for col in ("title", "body", "project"):
        # Keep the display text untouched. unicode61 would index
        # "查ABC123状态" as one word and "REC-22今天" as "REC" and "22今天".
        for ticket in re.finditer(
            r"(?<![A-Za-z0-9])[A-Za-z]{2,32}[-_]?[0-9]{1,16}[A-Za-z0-9]{0,8}(?![A-Za-z0-9])",
            doc.get(col) or "",
        ):
            source = ticket.string
            left = source[ticket.start() - 1] if ticket.start() else ""
            right = source[ticket.end():ticket.end() + 1]
            if left.isalnum() or right.isalnum():
                pairs.setdefault(ticket[0], None)
        for run in re.findall(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}", doc.get(col) or ""):
            for i in range(len(run) - 1):
                pairs.setdefault(run[i : i + 2], None)
    return " ".join(pairs)


def _build_mobile_fts_sqlite(
    dest_path: Path, docs: list[dict[str, Any]], index: list[tuple[str, str, str]]
) -> None:
    """Atomically construct a compact read-only FTS5 SQLite index for mobile offline recall."""
    _assert_not_symlink(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest_path.parent, prefix=".mobile-fts-", suffix=".sqlite")
    os.close(fd)
    tmp_path = Path(tmp_name)
    # Deduplicate by `id` so `docs_fts` never accumulates duplicate rows
    deduped: dict[str, dict[str, Any]] = {}
    for d in docs:
        doc_id = str(d.get("id") or "").strip()
        if doc_id:
            deduped[doc_id] = d
    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute(
                """CREATE TABLE docs (
                    id TEXT PRIMARY KEY,
                    doc_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    project TEXT,
                    source TEXT,
                    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
                    updated_at INTEGER NOT NULL DEFAULT 0
                )"""
            )
            conn.execute(
                """CREATE VIRTUAL TABLE docs_fts USING fts5(
                    id UNINDEXED,
                    title,
                    body,
                    project,
                    han_pairs,
                    tokenize='unicode61 remove_diacritics 2'
                )"""
            )
            conn.execute("""CREATE TABLE evidence_index (
                evidence_id TEXT NOT NULL, doc_id TEXT NOT NULL, stamp TEXT NOT NULL,
                PRIMARY KEY(evidence_id, stamp, doc_id)) WITHOUT ROWID""")
            conn.executemany("INSERT INTO evidence_index VALUES (?,?,?)", index)
            # FTS rowid is the stable tie-break for common phrases. Assign the
            # lowest IDs to the newest items before building either table.
            for d in sorted(
                deduped.values(),
                key=lambda row: (-int(row.get("updated_at") or 0), str(row.get("id") or "")),
            ):
                conn.execute(
                    """INSERT INTO docs
                       (id, doc_type, title, body, project, source, evidence_ids_json, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        d["id"],
                        d["doc_type"],
                        d["title"],
                        d["body"],
                        d.get("project"),
                        d.get("source"),
                        json.dumps(d.get("evidence_ids") or [], ensure_ascii=False),
                        int(d.get("updated_at") or 0),
                    ),
                )
                conn.execute(
                    "INSERT INTO docs_fts (id, title, body, project, han_pairs) VALUES (?,?,?,?,?)",
                    (d["id"], d["title"], d["body"], d.get("project") or "", _search_pairs(d)),
                )
            conn.commit()
            conn.execute("VACUUM")
        finally:
            conn.close()
        os.replace(tmp_path, dest_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _verify_snapshot_ro(
    store: HubStore,
    snapshot_guard: _SnapshotGuard | None,
    watcher: sqlite3.Connection | None,
    initial_version: Any,
) -> Any:
    """Verify snapshot consistency strictly on a read-only SQLite connection (never BEGIN IMMEDIATE)."""
    verified_version = (
        watcher.execute("PRAGMA data_version").fetchone()[0] if watcher is not None else None
    )
    if isinstance(snapshot_guard, _SnapshotGuard):
        with store._tx(False) as conn:
            snapshot_guard.verify(conn, store)
    elif watcher is not None and initial_version != verified_version:
        raise HubStoreError(_CONFLICT_MSG, 409)
    return verified_version


def _snapshot_content_fingerprint(
    *,
    memory_md: str,
    memory_v2_logical: dict[str, Any],
    people_files: list[tuple[Path, str]],
    selected_day_keys: list[str],
    merged_days: dict[str, dict[str, Any]],
    fts_docs: list[dict[str, Any]],
    fts_index: list[tuple[str, str, str]],
    quote_fidelity_stats: dict[str, int],
) -> str:
    """Compute a deterministic SHA-256 over all logical snapshot content, excluding wall-clock timestamps."""
    deduped_fts: dict[str, dict[str, Any]] = {}
    for d in fts_docs:
        doc_id = str(d.get("id") or "").strip()
        if doc_id:
            deduped_fts[doc_id] = d
    ordered_fts = sorted(
        deduped_fts.values(),
        key=lambda row: (-int(row.get("updated_at") or 0), str(row.get("id") or "")),
    )
    canonical = {
        "fingerprint_version": 1,
        "schema_version": MOBILE_SNAPSHOT_SCHEMA_VERSION,
        "memory_md": memory_md,
        "memory_v2": memory_v2_logical,
        "people": sorted((path.name, text) for path, text in people_files),
        "timeline": [(day_key, merged_days[day_key]) for day_key in selected_day_keys],
        "fts_docs": ordered_fts,
        "fts_index": fts_index,
        "quote_fidelity": quote_fidelity_stats,
    }
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def export_mobile_snapshot(
    store: HubStore,
    output_dir: Path | str,
    *,
    max_days: int = 30,
    skip_if_unchanged: bool = False,
    hydrate_timeout_seconds: float = DEFAULT_HYDRATE_TIMEOUT_SECONDS,
    hydrate_deadline: float | None = None,
) -> dict[str, Any]:
    """Export strictly redacted, read-only mobile snapshot for Record for Agent 2.0 / Raw Memory Mobile."""
    out = Path(output_dir).expanduser()
    _assert_not_symlink(out)
    resolved_out = out.resolve()
    if not store.in_memory:
        data_resolved = store.data_dir.resolve()
        md_resolved = store.markdown.root.resolve()
        if data_resolved.is_relative_to(resolved_out) or resolved_out.is_relative_to(data_resolved):
            raise HubStoreError("Refusing to export mobile snapshot over HubStore data_dir", 400)
        if md_resolved.is_relative_to(resolved_out) or resolved_out.is_relative_to(md_resolved):
            raise HubStoreError(
                "Refusing to export mobile snapshot over live markdown directory", 400
            )

    peek_fingerprint: str | None = None
    if skip_if_unchanged:
        peek_state = load_local_sync_state(store.data_dir, resolved_out)
        if isinstance(peek_state, dict) and isinstance(peek_state.get("content_fingerprint"), str):
            peek_fingerprint = peek_state["content_fingerprint"]

    # Build off-cloud without ever holding a SQLite write lock across guard verification or iCloud I/O.
    # Concurrent publishes to the same destination serialize via the dedicated publish file lock, while
    # read-only MVCC guard verification + PRAGMA data_version checks fail closed (409) on any revocation.
    guard = (
        nullcontext(None)
        if store.in_memory
        else closing(
            sqlite3.connect(store.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=20)
        )
    )
    ensure_valid_tempdir()
    with guard as watcher, tempfile.TemporaryDirectory(prefix="rm-mobile-") as tmp:
        version = watcher.execute("PRAGMA data_version").fetchone()[0] if watcher else None
        stage = Path(tmp).resolve()
        if (
            skip_if_unchanged
            and peek_fingerprint
            and _render_snapshot is _DEFAULT_RENDER_SNAPSHOT
        ):
            result = _render_snapshot(
                store,
                stage,
                max_days=max_days,
                defer_stage_if_fingerprint=peek_fingerprint,
            )
        else:
            result = _render_snapshot(store, stage, max_days=max_days)
        snapshot_guard = result.pop("_snapshot_guard", None)
        materialize_stage = result.pop("_materialize_stage", None)
        file_sizes = result.pop("_file_sizes", None)
        content_fingerprint = result.get("content_fingerprint")
        with _mobile_publish_lock(store.data_dir, resolved_out):
            if skip_if_unchanged and isinstance(content_fingerprint, str):
                manifest_mtime_ms = check_unchanged_snapshot_destination(
                    store.data_dir, resolved_out, content_fingerprint
                )
                if manifest_mtime_ms is not None:
                    _verify_snapshot_ro(store, snapshot_guard, watcher, version)
                    record_noop_check_sync_state(
                        store.data_dir,
                        resolved_out,
                        checked_at_ms=now_ms(),
                        manifest_mtime_ms=manifest_mtime_ms,
                    )
                    result.update(
                        {
                            "ok": True,
                            "skipped": "unchanged",
                            "skipped_unchanged": True,
                            "output_dir": str(resolved_out),
                            "manifest_path": str(resolved_out / "snapshot_manifest.json"),
                            "files_exported": 0,
                            "files_written": 0,
                            "files_pruned": 0,
                        }
                    )
                    return result

            if materialize_stage is not None:
                staged = materialize_stage()
                result["files_exported"] = staged["files_exported"]
                file_sizes = staged["file_sizes"]

            shared_hydrate_deadline = (
                float(hydrate_deadline)
                if hydrate_deadline is not None
                else (time.monotonic() + max(0.5, float(hydrate_timeout_seconds)))
            )
            if prewarm_owned_cloud_files is _DEFAULT_PREWARM_OWNED_CLOUD_FILES:
                prewarm_owned_cloud_files(
                    store.data_dir,
                    stage,
                    resolved_out,
                    deadline=shared_hydrate_deadline,
                )
            else:
                prewarm_owned_cloud_files(store.data_dir, stage, resolved_out)
            last_verified_version = _verify_snapshot_ro(store, snapshot_guard, watcher, version)

            def _reverify_if_needed() -> None:
                nonlocal last_verified_version
                if isinstance(snapshot_guard, _SnapshotGuard):
                    expiry_crossed = (
                        snapshot_guard.earliest_expiry_ms is not None
                        and now_ms() >= snapshot_guard.earliest_expiry_ms
                    )
                    if watcher is not None:
                        cur_ver = watcher.execute("PRAGMA data_version").fetchone()[0]
                        if (
                            not expiry_crossed
                            and cur_ver == last_verified_version
                            and snapshot_guard.watched_files_unchanged()
                        ):
                            return
                        last_verified_version = _verify_snapshot_ro(
                            store, snapshot_guard, watcher, version
                        )
                    else:
                        _verify_snapshot_ro(store, snapshot_guard, None, version)
                elif watcher is not None:
                    cur_ver = watcher.execute("PRAGMA data_version").fetchone()[0]
                    if cur_ver != version:
                        raise HubStoreError(_CONFLICT_MSG, 409)

            if publish_snapshot is _DEFAULT_PUBLISH_SNAPSHOT:
                pub_result = publish_snapshot(
                    store.data_dir,
                    stage,
                    resolved_out,
                    allow_hydrate=True,
                    hydrate_deadline=shared_hydrate_deadline,
                    before_publish=_reverify_if_needed,
                    before_manifest=_reverify_if_needed,
                )
            else:
                pub_result = publish_snapshot(
                    store.data_dir, stage, resolved_out, allow_hydrate=True
                )
            if isinstance(content_fingerprint, str) and isinstance(file_sizes, dict):
                record_published_sync_state(
                    store.data_dir,
                    resolved_out,
                    content_fingerprint=content_fingerprint,
                    file_sizes=file_sizes,
                    published_at_ms=now_ms(),
                )
            result.update(pub_result)
        return result


def _render_snapshot(
    store: HubStore,
    out: Path,
    *,
    max_days: int,
    defer_stage_if_fingerprint: str | None = None,
) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    timeline_dir = out / "timeline"
    people_dir = out / "people"
    _assert_not_symlink(timeline_dir)
    _assert_not_symlink(people_dir)
    timeline_dir.mkdir(parents=True, exist_ok=True)
    people_dir.mkdir(parents=True, exist_ok=True)

    now = now_ms()
    fts_docs: list[dict[str, Any]] = []
    exported_files: list[Path] = []
    quote_fidelity_stats = {
        "moments_in": 0,
        "moments_kept": 0,
        "moments_dropped_private_or_missing": 0,
        "quotes_verified": 0,
        "quotes_stripped_unfaithful": 0,
    }
    watched_file_stats: dict[Path, tuple[Any, ...]] = {}
    people_files_to_write: list[tuple[Path, str]] = []

    # Pin ONE read-only SQLite WAL MVCC snapshot across every query, narrative overlay,
    # snapshot_index, and _SnapshotGuard capture so torn reads across tables are impossible,
    # then release the read snapshot before staging files or prewarming iCloud files.
    with store.read_snapshot() as conn:
        from .md_memory import ARCHIVE_DIR, MarkdownMemoryStore, _is_expired_date
        from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

        md_active = is_markdown_memory_active(store.data_dir)
        check_profiles = not md_active
        shareable_proj_names: set[str] = set()
        raw_project_profiles: list[dict[str, Any]] = []
        raw_user_profile: dict[str, Any] | None = None
        earliest_expiry_ms: int | None = None

        if md_active:
            ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
            watched_file_stats[ms.manifest_path] = _stat_token(ms.manifest_path)
            watched_file_stats[ms.toc_path] = _stat_token(ms.toc_path)
            safe_memories = []
            safe_decisions = []
            md_project_cards: list[dict[str, Any]] = []
            md_profile_card = None
            for card in ms.list_cards():
                if (
                    card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                    or card.status != "active"
                    or str(card.privacy_tier or "").strip().lower() == "local_only"
                    or _is_expired_date(card.expires_at)
                ):
                    continue
                ev_ids = [str(e).strip() for e in card.evidence_ids if str(e).strip()]
                if ev_ids and _has_private_evidence(conn, ev_ids):
                    continue
                card_file = ms.root / card.rel_path
                watched_file_stats[card_file] = _stat_token(card_file)
                rev_int = int(
                    hashlib.sha256(
                        f"{card.id}|{card.updated_at}|{card.title}|{card.body}".encode(
                            "utf-8", errors="ignore"
                        )
                    ).hexdigest()[:8],
                    16,
                )
                ts_ms = _markdown_card_timestamp_ms(card, card_file)
                if card.rel_path == "user/profile.md" or card.kind == "user_profile":
                    md_profile_card = card
                elif card.kind == "project" and card.project:
                    proj_slug = str(card.project).strip()
                    if proj_slug and proj_slug not in {"vault", "unassigned"}:
                        md_project_cards.append(
                            {
                                "project": proj_slug,
                                "display_name": card.title or proj_slug,
                                "summary": card.summary or card.body[:240],
                                "evidence_ids": ev_ids,
                                "updated_at": ts_ms,
                            }
                        )
                        shareable_proj_names.add(proj_slug)
                elif card.kind == "decision":
                    safe_decisions.append(
                        {
                            "id": card.id,
                            "project": card.project or "global",
                            "topic": card.title,
                            "statement": card.body or card.summary,
                            "evidence_ids": ev_ids,
                            "updated_at": ts_ms,
                        }
                    )
                else:
                    safe_memories.append(
                        {
                            "id": card.id,
                            "title": card.title,
                            "body": card.body or card.summary,
                            "kind": card.kind,
                            "project": card.project,
                            "tags": list(card.tags),
                            "evidence_ids": ev_ids,
                            "revision": rev_int,
                            "updated_at": ts_ms,
                        }
                    )
            exported_memories_digest = ""
            # Only bind commitment versions for commitments backed by real L0 evidence IDs
            task_versions = commitment_versions(
                conn,
                [m for m in safe_memories if m["kind"] == "commitment" and m["evidence_ids"]],
            )
            if md_profile_card is not None:
                raw_user_profile = {
                    "profile_key": "self",
                    "static_traits": [
                        ln.lstrip("-* ").strip()
                        for ln in (md_profile_card.body or "").splitlines()
                        if ln.strip() and not ln.strip().startswith("#")
                    ],
                    "dynamic_focus": [],
                    "evidence_ids": list(md_profile_card.evidence_ids),
                }
            else:
                raw_user_profile = None
            raw_project_profiles = md_project_cards
        else:
            raw_project_profiles = store.list_project_profiles(agent=True)
            raw_user_profile = store.get_user_profile(agent=True)
            m_cols = store._memory_columns(conn)
            mem_where = ["deleted=0", "needs_review=0", "privacy_tier IN ('shareable', 'redacted')"]
            mem_params: list[Any] = []
            if "decayed" in m_cols:
                mem_where.append("COALESCE(decayed, 0) = 0")
            if "expires_at" in m_cols:
                mem_where.append("(expires_at IS NULL OR expires_at > ?)")
                mem_params.append(now)

            # Evaluate original links in this read transaction, before trimming
            # history. Revoked or unreviewed items must not consume a visible slot.
            mem_where.append(evidence_sql("memory", at_ms=now))
            mem_rows = conn.execute(
                f"""SELECT * FROM memories WHERE {' AND '.join(mem_where)}
                    ORDER BY updated_at DESC, id LIMIT 600""",
                mem_params,
            ).fetchall()
            if "expires_at" in m_cols:
                for mr in mem_rows:
                    exp_val = mr["expires_at"]
                    if exp_val is not None:
                        exp_int = int(exp_val)
                        if earliest_expiry_ms is None or exp_int < earliest_expiry_ms:
                            earliest_expiry_ms = exp_int
            safe_memories = [store._memory_dict(conn, r) for r in mem_rows]
            exported_memories_digest = _memory_rows_digest(mem_rows)
            task_versions = commitment_versions(conn, safe_memories)
            safe_decisions = [
                store._decision_dict(conn, r)
                for r in conn.execute(
                    f"""SELECT * FROM decisions
                        WHERE status='active' AND privacy_tier IN ('shareable', 'redacted')
                          AND {evidence_sql("decision", at_ms=now)}
                        ORDER BY updated_at DESC, id LIMIT 200"""
                )
            ]
        lookup_only = lookup_only_ids(conn, safe_memories + safe_decisions)
        ep_rows = conn.execute(
            f"""SELECT * FROM episodes
                WHERE {evidence_sql("episode", at_ms=now)}
                  AND (trim(title)!='' OR trim(summary)!='' OR trim(overview)!='')
                ORDER BY t_end DESC, id LIMIT 150"""
        ).fetchall()
        safe_episodes = _export_episode_records(conn, store, ep_rows)
        exported_episodes_guard = {
            str(r["id"]): (
                r["title"],
                r["summary"],
                r["overview"],
                r["project"],
                r["primary_source"],
                r["privacy_tier"],
                r["boundary_reason"],
            )
            for r in ep_rows
        }

        cited_raw_ids: set[str] = set()
        exported_profile_project_slugs: set[str] = set()
        all_exported_project_slugs: set[str] = set()

        # Pre-filter profile/focus project slugs with the same withheld_project_refs predicate
        # enforced by _SnapshotGuard.verify() so genuinely private-only / withheld projects are
        # cleanly excluded in both Markdown and SQLite modes instead of triggering permanent 409s.
        profile_project_candidates: set[str] = set()
        if isinstance(raw_user_profile, dict):
            for focus_item in list(raw_user_profile.get("dynamic_focus") or []):
                if isinstance(focus_item, dict):
                    proj = str(focus_item.get("project") or "").strip()
                    if proj:
                        profile_project_candidates.add(proj)
        for pp in raw_project_profiles:
            pname = str(pp.get("project") or "").strip()
            if pname:
                profile_project_candidates.add(pname)
        withheld_profile_projects = (
            withheld_project_refs(conn, profile_project_candidates, check_profiles=check_profiles)
            if profile_project_candidates
            else set()
        )
        if not md_active and profile_project_candidates:
            shareable_proj_names = _shareable_candidate_projects(
                conn,
                store,
                profile_project_candidates - withheld_profile_projects,
                at_ms=now,
            )
        if withheld_profile_projects:
            shareable_proj_names -= withheld_profile_projects

        # Filter user_profile & project_profiles under the same fail-closed evidence gate
        profile_traits: list[dict[str, Any]] = []
        exported_user_profile_keys: set[str] = set()
        if isinstance(raw_user_profile, dict) and not _profile_has_private_evidence(
            conn, raw_user_profile.get("evidence_ids")
        ):
            exported_user_profile_keys.add(str(raw_user_profile.get("profile_key") or "self"))
            cited_raw_ids.update(
                str(eid) for eid in (raw_user_profile.get("evidence_ids") or []) if eid
            )
            for trait_text in list(raw_user_profile.get("static_traits") or []):
                val, _ = redact_sensitive_text(str(trait_text or "").strip())
                if val:
                    profile_traits.append({"category": "trait", "project": None, "summary": val})
            for focus_item in list(raw_user_profile.get("dynamic_focus") or []):
                if not isinstance(focus_item, dict):
                    continue
                proj = str(focus_item.get("project") or "").strip() or None
                if proj and (
                    proj not in shareable_proj_names or proj in withheld_profile_projects
                ):
                    continue
                val, _ = redact_sensitive_text(
                    str(
                        focus_item.get("text")
                        or focus_item.get("summary")
                        or focus_item.get("focus")
                        or ""
                    ).strip()
                )
                if val:
                    if proj:
                        exported_profile_project_slugs.add(proj)
                        all_exported_project_slugs.add(proj)
                    profile_traits.append(
                        {"category": "focus", "project": safe_text(proj) or None, "summary": val}
                    )

        project_profiles: list[dict[str, Any]] = []
        for pp in raw_project_profiles:
            pname = str(pp.get("project") or "").strip()
            if (
                not pname
                or pname in {"vault", "unassigned"}
                or pname not in shareable_proj_names
                or pname in withheld_profile_projects
            ):
                continue
            if _profile_has_private_evidence(conn, pp.get("evidence_ids")):
                continue
            cited_raw_ids.update(str(eid) for eid in (pp.get("evidence_ids") or []) if eid)
            exported_profile_project_slugs.add(pname)
            all_exported_project_slugs.add(pname)
            disp, _ = redact_sensitive_text(str(pp.get("display_name") or pname).strip())
            summary, _ = redact_sensitive_text(str(pp.get("summary") or "").strip())
            project_profiles.append(
                {
                    "project": safe_text(pname),
                    "display_name": disp,
                    "summary": summary,
                    "updated_at": int(pp.get("updated_at") or 0),
                }
            )

        # Fetch newest shareable voice L0 records first (DESC -> reversed to ASC) so today is never truncated
        cutoff_ms = now - max(1, max_days) * 86_400_000
        with closing(
            conn.execute(
                """SELECT id, source, source_id, t_start, t_end, title, body_text,
                          body_blob_sha256, event_json, privacy_tier
                   FROM raw_events
                   WHERE deleted=0 AND source='voice'
                     AND privacy_tier IN ('shareable', 'redacted')
                     AND (valid_until IS NULL OR valid_until > ?)
                     AND t_start >= ?
                   ORDER BY t_start DESC, id""",
                (now, cutoff_ms),
            )
        ) as cursor:
            reviewed = (
                event
                for row in cursor
                if (event := voice_event(_resolve_raw_row_body(store, row)))  # type: ignore[arg-type]
            )
            voice_events = list(islice(reviewed, 10_000))
        voice_events.reverse()

        kc_db = store.data_dir / "knowledge_cards.sqlite3"
        kc_wal = Path(f"{kc_db}-wal")
        watched_file_stats[kc_db] = _stat_token(kc_db)
        watched_file_stats[kc_wal] = _stat_token(kc_wal)
        kc_all_ev_ids: set[str] = set()
        knowledge_cards = _load_shareable_knowledge_cards(
            store.data_dir, conn, all_evidence_ids=kc_all_ev_ids
        )
        # SQLite may create a zero-byte WAL on the first read-only open.
        # Pin that inode now. Keep the original DB fingerprint and reject any
        # pre-existing or nonempty WAL change at publication, as before.
        if watched_file_stats[kc_wal] == ("missing",):
            opened_wal = _stat_token(kc_wal)
            if opened_wal[0] == "file" and opened_wal[3] == 0:
                watched_file_stats[kc_wal] = opened_wal
        cited_raw_ids.update(kc_all_ev_ids)

        l0_voice_texts = {e["id"]: e["body_text"] for e in voice_events}
        exported_voice_ids = frozenset(l0_voice_texts)
        cited_raw_ids.update(exported_voice_ids)

        # 1. Build & validate timeline/YYYY-MM-DD.json (per-moment overlay; never reject a whole day for 1 stale/revoked moment)
        fallback_days = build_fallback_timeline_days(voice_events, max_days=max_days)
        narratives_dir = store.data_dir / "mobile_narratives"
        by_id = {e["id"]: e for e in voice_events}
        merged_days = fallback_days
        if safe_directory(narratives_dir):
            for day_key, day in merged_days.items():
                p = narratives_dir / f"{day_key}.json"
                if not local_file_stat(p):
                    continue
                watched_file_stats[p] = _stat_token(p)
                try:
                    raw_text = read_regular_text_bounded(
                        p,
                        root=narratives_dir,
                        max_bytes=MAX_NARRATIVE_JSON_BYTES,
                        reject_placeholder=True,
                        errors="strict",
                    )
                    raw_doc = json.loads(raw_text)
                    if not isinstance(raw_doc, dict) or raw_doc.get("date") != day_key:
                        continue
                    validated, stats = validate_and_filter_timeline_day(raw_doc, l0_voice_texts)
                    for key in quote_fidelity_stats:
                        quote_fidelity_stats[key] += stats[key]

                    current = {m["evidence_id"] for sc in day["scenes"] for m in sc["moments"]}
                    raw_scenes = raw_doc.get("scenes")
                    if not isinstance(raw_scenes, list):
                        continue
                    prior: dict[str, dict[str, Any]] = {}
                    duplicate_eids: set[str] = set()
                    had_invalid_moment = bool(
                        stats["moments_dropped_private_or_missing"]
                        or stats["quotes_stripped_unfaithful"]
                    )
                    for sc in raw_scenes:
                        if not isinstance(sc, dict) or not isinstance(sc.get("moments"), list):
                            had_invalid_moment = True
                            continue
                        for m in sc["moments"]:
                            if not isinstance(m, dict):
                                had_invalid_moment = True
                                continue
                            eid = str(m.get("evidence_id") or "").strip()
                            if not eid:
                                had_invalid_moment = True
                                continue
                            if eid in prior:
                                duplicate_eids.add(eid)
                                had_invalid_moment = True
                                continue
                            prior[eid] = m
                    if not prior:
                        continue

                    descriptions = {
                        m["evidence_id"]: m for sc in validated["scenes"] for m in sc["moments"]
                    }
                    valid_eids: set[str] = set()
                    for eid, raw_m in prior.items():
                        if eid in duplicate_eids or eid not in current:
                            had_invalid_moment = True
                            continue
                        desc = descriptions.get(eid)
                        quote = str((desc or {}).get("verbatim_quote") or "")
                        if (
                            not desc
                            or not quote
                            or raw_m.get("transcript_hash")
                            != transcript_hash(l0_voice_texts[eid])
                            or not matches_reviewed_turn(by_id[eid], quote)
                            or not moment_dates_match(by_id[eid], raw_m)
                            or not moment_dates_match(by_id[eid], desc)
                        ):
                            had_invalid_moment = True
                            continue
                        valid_eids.add(eid)

                    # Overlay ONLY individually verified moments. Leave invalid, revoked,
                    # stale-hash, or uncurated recordings on their clean L0 fallback.
                    if valid_eids:
                        for scene in day["scenes"]:
                            for moment in scene["moments"]:
                                eid = moment["evidence_id"]
                                if eid in valid_eids:
                                    desc = descriptions[eid]
                                    moment.update(
                                        {
                                            k: desc[k]
                                            for k in ("headline", "summary", "verbatim_quote")
                                        }
                                    )
                                    moment["scene_title"] = safe_text(
                                        prior[eid].get("scene_title")
                                    )[:36]

                    # Fail closed on nightly_closing:
                    # - When explicit `nightly_closing_evidence_ids` are recorded, require every
                    #   cited ID to remain valid on this day.
                    # - Otherwise (legacy files without closing citations), require zero invalid,
                    #   revoked, or stale moments in the file so revoked content never leaks.
                    closing_text = validated["nightly_closing"]
                    if closing_text:
                        closing_refs = raw_doc.get("nightly_closing_evidence_ids")
                        if closing_refs is not None:
                            closing_ok = (
                                isinstance(closing_refs, list)
                                and bool(closing_refs)
                                and all(isinstance(i, str) and i in valid_eids for i in closing_refs)
                                and closing_dates_match(
                                    closing_text, (by_id[i] for i in closing_refs)
                                )
                            )
                        else:
                            closing_ok = (
                                not had_invalid_moment
                                and bool(valid_eids)
                                and valid_eids == set(prior)
                                and closing_dates_match(
                                    closing_text, (by_id[i] for i in valid_eids)
                                )
                            )
                        if closing_ok:
                            day["nightly_closing"] = closing_text
                except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
                    continue
        for day in merged_days.values():
            _anchor_and_split_scenes(day, by_id)
        selected_day_keys = sorted(merged_days.keys(), reverse=True)[: max(1, max_days)]
        for day_key in selected_day_keys:
            day_doc = merged_days[day_key]
            for scene in day_doc["scenes"]:
                for moment in scene["moments"]:
                    fts_docs.append(
                        {
                            "id": moment["moment_id"],
                            "doc_type": "voice_moment",
                            "source": "voice",
                            "title": moment["headline"],
                            "body": moment["summary"],
                            "evidence_ids": [moment["evidence_id"]],
                            "updated_at": scene["started_at_ms"],
                        }
                    )

        # 2. Classify Memory v2 sections + people/*.md (with collision disambiguation + stale prune)
        about_me: list[dict[str, Any]] = []
        people: list[dict[str, Any]] = []
        commitments: list[dict[str, Any]] = []
        general_memories: list[dict[str, Any]] = []
        used_person_slugs: set[str] = set()

        for mem in safe_memories:
            raw_proj = str(mem.get("project") or "").strip()
            if raw_proj:
                all_exported_project_slugs.add(raw_proj)
            ev_ids = list(mem.get("evidence_ids") or [])
            cited_raw_ids.update(str(eid) for eid in ev_ids if eid)
            title, _ = redact_sensitive_text(str(mem.get("title") or "").strip())
            body, _ = redact_sensitive_text(str(mem.get("body") or "").strip())
            item = {
                "id": str(mem["id"]),
                "title": title,
                "body": body,
                "kind": str(mem.get("kind") or "fact"),
                "project": safe_text(mem.get("project")) or None,
                "tags": [
                    safe_text(t) for t in mem.get("tags") or [] if not t.startswith("mobile_req:")
                ],
                "evidence_ids": ev_ids,
                "updated_at": int(mem.get("updated_at") or 0),
            }
            kind = item["kind"]
            if kind == "person":
                base_slug = _slug(title)
                slug = (
                    base_slug
                    if base_slug not in used_person_slugs
                    else f"{base_slug}-{item['id'][-6:].lower()}"
                )
                used_person_slugs.add(slug)
                fname = f"{slug}.md"
                person_md_rel = f"people/{fname}"
                person_path = people_dir / fname
                md_text = (
                    f"---\nid: {item['id']}\nkind: person\nupdated_at: {item['updated_at']}\n---\n\n"
                    f"# {title}\n\n{body}\n"
                )
                people_files_to_write.append((person_path, md_text))
                people.append({**item, "markdown_path": person_md_rel})
            elif kind == "commitment":
                completed = "completed" in {t.lower() for t in item["tags"]}
                ver_export = task_versions[item["id"]].export() if item["id"] in task_versions else {}
                commitments.append({**item, "completed": completed, **ver_export})
            elif kind in {"preference", "procedure", "workflow"} and not item["project"]:
                about_me.append(item)
            else:
                general_memories.append(item)

            fts_docs.append(
                {
                    "id": item["id"],
                    "doc_type": f"memory:{kind}",
                    "title": title,
                    "body": body,
                    "project": item["project"],
                    "source": "memory",
                    "evidence_ids": item["evidence_ids"],
                    "updated_at": item["updated_at"],
                }
            )

        decisions_out: list[dict[str, Any]] = []
        for dec in safe_decisions:
            raw_proj = str(dec.get("project") or "").strip()
            if raw_proj:
                all_exported_project_slugs.add(raw_proj)
            ev_ids = list(dec.get("evidence_ids") or [])
            cited_raw_ids.update(str(eid) for eid in ev_ids if eid)
            topic, _ = redact_sensitive_text(str(dec.get("topic") or "").strip())
            stmt, _ = redact_sensitive_text(str(dec.get("statement") or "").strip())
            d_item = {
                "id": str(dec["id"]),
                "project": safe_text(dec.get("project")),
                "topic": topic,
                "statement": stmt,
                "evidence_ids": ev_ids,
                "updated_at": int(dec.get("updated_at") or 0),
            }
            decisions_out.append(d_item)
            fts_docs.append(
                {
                    "id": d_item["id"],
                    "doc_type": "decision",
                    "title": f"[{d_item['project']}] {topic}",
                    "body": stmt,
                    "project": d_item["project"],
                    "source": "decision",
                    "evidence_ids": d_item["evidence_ids"],
                    "updated_at": d_item["updated_at"],
                }
            )

        for ep in safe_episodes:
            raw_proj = str(ep.get("project") or "").strip()
            if raw_proj:
                all_exported_project_slugs.add(raw_proj)
            ep_ev_ids = list(ep.get("event_ids") or ep.get("evidence_ids") or [])[:16]
            cited_raw_ids.update(str(eid) for eid in ep_ev_ids if eid)
            ep_title, _ = redact_sensitive_text(str(ep.get("title") or "").strip())
            ep_sum, _ = redact_sensitive_text(
                str(ep.get("summary") or ep.get("overview") or "").strip()[:500]
            )
            if not ep_title and not ep_sum:
                continue
            fts_docs.append(
                {
                    "id": str(ep["id"]),
                    "doc_type": "episode",
                    "title": ep_title,
                    "body": ep_sum,
                    "project": safe_text(ep.get("project")) or None,
                    "source": str(ep.get("primary_source") or "episode"),
                    "evidence_ids": ep_ev_ids[:16],
                    "updated_at": int(ep.get("t_end") or ep.get("updated_at") or 0),
                }
            )

        for kc in knowledge_cards:
            fts_docs.append(
                {
                    "id": kc["id"] or f"kc_{len(fts_docs)}",
                    "doc_type": "knowledge_card",
                    "title": kc["title"],
                    "body": kc["summary"],
                    "project": kc.get("topic"),
                    "source": "knowledge",
                    "evidence_ids": list(kc.get("evidence_ids") or []),
                    "updated_at": kc.get("updated_at") or 0,
                }
            )

        index = snapshot_index(conn, {d["id"]: d for d in fts_docs if d.get("id")}.values())

        raw_fetched = _fetch_raw_guard_rows(conn, cited_raw_ids) if cited_raw_ids else {}
        for _row, sig in raw_fetched.values():
            vu = sig[2]
            if vu is not None:
                vu_int = int(vu)
                if earliest_expiry_ms is None or vu_int < earliest_expiry_ms:
                    earliest_expiry_ms = vu_int
        initial_withheld_projects = (
            withheld_project_refs(
                conn, all_exported_project_slugs, check_profiles=check_profiles
            )
            if all_exported_project_slugs
            else set()
        )
        snapshot_guard = _SnapshotGuard(
            cited_raw_state={rid: entry[1] for rid, entry in raw_fetched.items()},
            exported_voice_ids=exported_voice_ids,
            curated_fingerprints=_curated_table_fingerprints(conn, store),
            exported_memory_ids=frozenset(str(m["id"]) for m in safe_memories),
            exported_memories_digest=exported_memories_digest,
            exported_decision_ids=frozenset(str(d["id"]) for d in safe_decisions),
            exported_commitment_versions={k: v.export() for k, v in task_versions.items()},
            exported_episodes=exported_episodes_guard,
            exported_user_profile_keys=frozenset(exported_user_profile_keys),
            exported_profile_project_slugs=frozenset(exported_profile_project_slugs),
            exported_project_slugs_non_withheld=frozenset(
                all_exported_project_slugs - initial_withheld_projects
            ),
            watched_file_stats=watched_file_stats,
            missing_cited_at_capture=len(raw_fetched) != len(cited_raw_ids),
            markdown_memory_active=md_active,
            earliest_expiry_ms=earliest_expiry_ms,
        )

    # All SQLite reads complete and WAL read snapshot released; build logical payload & fingerprint
    # before writing staged files (so unchanged periodic ticks skip SQLite FTS rebuilds & disk churn).
    # 3. Always render MEMORY.md freshly from strictly verified safe_* objects (never copy raw disk MEMORY.md)
    md_lines = ["# Raw Memory · Personal Memory Index (Mobile Redacted Snapshot)", ""]
    if profile_traits:
        md_lines.append("## User Profile")
        for tr in profile_traits[:12]:
            proj_tag = f" (`{tr['project']}`)" if tr.get("project") else ""
            md_lines.append(f"- [{tr['category']}]{proj_tag} {tr['summary'][:140]}")
        md_lines.append("")
    if project_profiles:
        md_lines.append("## Active Projects")
        for p in project_profiles[:20]:
            md_lines.append(f"- `{p['project']}` ({p['display_name']}) — {p['summary'][:120]}")
        md_lines.append("")

    def for_index(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [it for it in entries if it["id"] not in lookup_only]

    if index_decisions := for_index(decisions_out):
        md_lines.append("## Active Decisions")
        for d in index_decisions[:25]:
            md_lines.append(f"- **[{d['project']}] {d['topic']}**: {d['statement'][:160]}")
        md_lines.append("")
    if index_people := for_index(people):
        md_lines.append("## People")
        for person in index_people[:20]:
            md_lines.append(
                f"- **{person['title']}** (`{person['markdown_path']}`): {person['body'][:120]}"
            )
        md_lines.append("")
    if commitments:
        open_c = [c for c in for_index(commitments) if not c["completed"]]
        if open_c:
            md_lines.append("## Open Commitments")
            for c in open_c[:20]:
                md_lines.append(f"- [ ] **{c['title']}**: {c['body'][:120]}")
            md_lines.append("")
    if indexed := for_index(about_me + general_memories):
        md_lines.append("## Durable Memories")
        for m in indexed[:30]:
            md_lines.append(f"- **[{m['kind']}] {m['title']}**: {m['body'][:140]}")
        md_lines.append("")

    capped_md, _ = cap_markdown_index("\n".join(md_lines) + "\n")

    memory_v2_logical = {
        "schema_version": MOBILE_SNAPSHOT_SCHEMA_VERSION,
        "about_me": {"traits": profile_traits, "memories": about_me[:60]},
        "active_projects": project_profiles,
        "decisions": decisions_out,
        "people": people,
        "commitments": commitments,
        "memories": general_memories[:120],
        "knowledge_cards": knowledge_cards,
        "timeline_dates": selected_day_keys,
        "stats": {
            "memories": len(safe_memories),
            "decisions": len(decisions_out),
            "people": len(people),
            "commitments": len(commitments),
            "knowledge_cards": len(knowledge_cards),
            "timeline_days": len(selected_day_keys),
            "fts_docs": len({d["id"] for d in fts_docs if d.get("id")}),
        },
    }
    content_fingerprint = _snapshot_content_fingerprint(
        memory_md=capped_md,
        memory_v2_logical=memory_v2_logical,
        people_files=people_files_to_write,
        selected_day_keys=selected_day_keys,
        merged_days=merged_days,
        fts_docs=fts_docs,
        fts_index=index,
        quote_fidelity_stats=quote_fidelity_stats,
    )
    manifest_path = out / "snapshot_manifest.json"

    def _materialize_stage() -> dict[str, Any]:
        for day_key in selected_day_keys:
            fname = f"{day_key}.json"
            day_path = timeline_dir / fname
            _assert_not_symlink(day_path)
            atomic_write_json(day_path, merged_days[day_key])
            exported_files.append(day_path)

        for person_path, md_text in people_files_to_write:
            _assert_not_symlink(person_path)
            atomic_write_text(person_path, md_text)
            exported_files.append(person_path)

        memory_md_dest = out / "MEMORY.md"
        _assert_not_symlink(memory_md_dest)
        atomic_write_text(memory_md_dest, capped_md)
        exported_files.append(memory_md_dest)

        # 4. Write memory_v2.json
        memory_v2 = {
            "schema_version": MOBILE_SNAPSHOT_SCHEMA_VERSION,
            "exported_at_ms": now,
            **{k: v for k, v in memory_v2_logical.items() if k != "schema_version"},
        }
        memory_v2_path = out / "memory_v2.json"
        _assert_not_symlink(memory_v2_path)
        atomic_write_json(memory_v2_path, memory_v2)
        exported_files.append(memory_v2_path)

        # 5. Write read-only mobile_fts.sqlite
        fts_path = out / "mobile_fts.sqlite"
        _build_mobile_fts_sqlite(fts_path, fts_docs, index)
        exported_files.append(fts_path)

        # 6. Write snapshot_manifest.json LAST with deterministic SHA-256 digests
        manifest_entries: list[dict[str, Any]] = []
        file_sizes: dict[str, int] = {}
        seen_rel: set[str] = set()
        for fp in sorted(exported_files, key=lambda p: p.relative_to(out).as_posix()):
            rel = fp.relative_to(out).as_posix()
            if rel in seen_rel or not fp.is_file():
                continue
            seen_rel.add(rel)
            digest, nbytes = _sha256_file(fp)
            manifest_entries.append({"path": rel, "sha256": digest, "bytes": nbytes})
            file_sizes[rel] = nbytes

        manifest_doc = {
            "schema_version": MOBILE_SNAPSHOT_SCHEMA_VERSION,
            "exported_at_ms": now,
            "files": manifest_entries,
            "stats": memory_v2["stats"],
            "quote_fidelity": quote_fidelity_stats,
        }
        _assert_not_symlink(manifest_path)
        atomic_write_json(manifest_path, manifest_doc)
        file_sizes["snapshot_manifest.json"] = manifest_path.stat().st_size
        return {"files_exported": len(manifest_entries), "file_sizes": file_sizes}

    if (
        defer_stage_if_fingerprint is not None
        and content_fingerprint == defer_stage_if_fingerprint
    ):
        return {
            "ok": True,
            "output_dir": str(out),
            "manifest_path": str(manifest_path),
            "files_exported": 0,
            "stats": memory_v2_logical["stats"],
            "quote_fidelity": quote_fidelity_stats,
            "content_fingerprint": content_fingerprint,
            "_snapshot_guard": snapshot_guard,
            "_materialize_stage": _materialize_stage,
        }

    staged = _materialize_stage()
    return {
        "ok": True,
        "output_dir": str(out),
        "manifest_path": str(manifest_path),
        "files_exported": staged["files_exported"],
        "stats": memory_v2_logical["stats"],
        "quote_fidelity": quote_fidelity_stats,
        "content_fingerprint": content_fingerprint,
        "_snapshot_guard": snapshot_guard,
        "_file_sizes": staged["file_sizes"],
    }


_DEFAULT_RENDER_SNAPSHOT = _render_snapshot
