"""Derivable, L0-Rebuildable, Privacy-Gated Cross-Channel Relations Engine.

Governs the 6 cross-channel relation dimensions across all Raw Memory sources:
  1. Person Identity (`person`)     — conservative cross-platform identity resolution
  2. Project Mapping (`project`)    — canonical project attribution & hierarchy
  3. Work-Item Linkage (`work_item`) — unified lifecycle (`proposed` -> `verified`)
  4. Temporal Relations (`temporal`) — supersession, rescheduling, cancellation & validity
  5. Causal Provenance (`causal`)   — why a change happened, traceable to L0 `evidence_ids`
  6. Execution Linkage (`execution`) — who / which Agent Session / checkpoint / artifacts

Hard invariants:
  - 100% derivable and rebuildable from immutable L0 (`raw/` + `raw_events`) + `entity_registry.json`.
  - Zero `local_only`, deleted, or Vault records are persisted in derived relation tables.
  - Every `agent=True` read re-verifies `evidence_visibility` live (`raw_scope_sql`, `deleted=0`,
    `valid_until`, voice eligibility, `evidence_sql`, and `hide_withheld_successors`), so
    withdrawn/downgraded/expired evidence disappears immediately even without a rebuild.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import defaultdict
from email.utils import parseaddr
from typing import TYPE_CHECKING, Any

from . import archive_references, browser_ingest
from .agent_pause import paused as _agent_paused
from .anchors import is_generic_doc_basename, is_valid_issue_tracker_key
from .entity_registry import (
    EntityRegistry,
    normalize_email,
    normalize_person_id,
    normalize_platform,
)
from .evidence_visibility import (
    blob_store_for_conn,
    episode_scope_sql,
    evidence_sql,
    has_raw_blob_col,
    hide_withheld_successors,
    is_voice_recall_eligible,
    ordinary_source,
    raw_scope_sql,
    safe_text,
    withheld_project_refs,
)
from .meeting_context import compute_time_overlap, is_meeting_candidate_row
from .models import new_ulid, now_ms
from .overview_query import parse_overview
from .tokenizer import _WORD_RUN, _en_stem, extract_salient_query_units, normalize_text
from .tool_signal import is_mechanical_ai_tool_record
from .work_lifecycle import delivery_stage, is_production_shipment

if TYPE_CHECKING:
    from .store import HubStore

RELATIONS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS relation_entities (
    event_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    entity_type TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 1.0,
    resolution_state TEXT NOT NULL DEFAULT 'resolved',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(event_id, entity_type, entity_key, role)
);
CREATE INDEX IF NOT EXISTS idx_rel_entities_lookup
    ON relation_entities(entity_type, entity_key, event_id);
CREATE INDEX IF NOT EXISTS idx_rel_entities_event
    ON relation_entities(event_id);

CREATE TABLE IF NOT EXISTS relation_edges (
    id TEXT PRIMARY KEY,
    dimension TEXT NOT NULL,
    src_kind TEXT NOT NULL,
    src_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    dst_kind TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    evidence_raw_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    project TEXT,
    t_event INTEGER NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(dimension, src_kind, src_id, relation, dst_kind, dst_id, evidence_raw_id)
);
CREATE INDEX IF NOT EXISTS idx_rel_edges_evidence
    ON relation_edges(evidence_raw_id);
CREATE INDEX IF NOT EXISTS idx_rel_edges_src
    ON relation_edges(src_kind, src_id, dimension);
CREATE INDEX IF NOT EXISTS idx_rel_edges_dst
    ON relation_edges(dst_kind, dst_id, dimension);
CREATE INDEX IF NOT EXISTS idx_rel_edges_dim_proj
    ON relation_edges(dimension, project, t_event DESC);

CREATE TABLE IF NOT EXISTS relation_backfill_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cursor_rowid INTEGER,
    high_water_rowid INTEGER NOT NULL DEFAULT 0,
    completed INTEGER NOT NULL DEFAULT 0,
    processed_total INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0
);
"""

RELATION_DIMENSIONS = ("person", "project", "work_item", "temporal", "causal", "execution")

WORK_ITEM_STAGES = (
    "proposed",
    "committed",
    "changed",
    "in_progress",
    "released",
    "verified",
    "blocked",
    "cancelled",
    "closed",
)

_STAGE_SYNONYMS: dict[str, str] = {
    "proposed": "proposed",
    "proposal": "proposed",
    "request": "proposed",
    "requested": "proposed",
    "ticketed": "proposed",
    "draft": "proposed",
    "idea": "proposed",
    "opened": "proposed",
    "open": "proposed",
    "created": "proposed",
    "triage": "proposed",
    "backlog": "proposed",
    "提出": "proposed",
    "committed": "committed",
    "commit": "committed",
    "promise": "committed",
    "promised": "committed",
    "agreed": "committed",
    "planned": "committed",
    "scheduled": "committed",
    "承诺": "committed",
    "changed": "changed",
    "change": "changed",
    "amended": "changed",
    "rescoped": "changed",
    "rescheduled": "changed",
    "pivoted": "changed",
    "变更": "changed",
    "改期": "changed",
    "in_progress": "in_progress",
    "in-progress": "in_progress",
    "dev": "in_progress",
    "developing": "in_progress",
    "coding": "in_progress",
    "implementing": "in_progress",
    "building": "in_progress",
    "wip": "in_progress",
    "review": "in_progress",
    "in_review": "in_progress",
    "submitted_review": "in_progress",
    "pr_open": "in_progress",
    "deployed_preview": "in_progress",
    "staged": "in_progress",
    "开发": "in_progress",
    "进行中": "in_progress",
    "released": "released",
    "shipped": "released",
    "deployed": "released",
    "published": "released",
    "live": "released",
    "launched": "released",
    "发布": "released",
    "上线": "released",
    "verified": "verified",
    "tested": "verified",
    "accepted": "verified",
    "qa_passed": "verified",
    "validated": "verified",
    "confirmed_done": "verified",
    "验收": "verified",
    "已验收": "verified",
    "blocked": "blocked",
    "waiting": "blocked",
    "stuck": "blocked",
    "on_hold": "blocked",
    "阻塞": "blocked",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "reschedule_or_cancel": "cancelled",
    "dropped": "cancelled",
    "aborted": "cancelled",
    "wontfix": "cancelled",
    "取消": "cancelled",
    "作废": "cancelled",
    "closed": "closed",
    "merged": "closed",
    "done": "closed",
    "completed": "closed",
    "resolved": "closed",
    "关闭": "closed",
    "完成": "closed",
}

TEMPORAL_RELATIONS = frozenset(
    {"supersedes", "reschedules", "cancels", "amends", "replaces", "expires"}
)
CAUSAL_RELATIONS = frozenset(
    {
        "caused_by",
        "motivated_by",
        "triggered_by",
        "fixes",
        "resolves",
        "implements",
        "addresses",
        "blocked_by",
        "depends_on",
        "derived_from",
    }
)
EXECUTION_RELATIONS = frozenset(
    {
        "assigned_to",
        "executed_by",
        "executed_in",
        "produced",
        "handed_off_to",
        "blocked_by",
        "copied_from_window",
        "switched_to_window",
    }
)
EXECUTION_STATUSES = frozenset(
    {"queued", "in_progress", "paused", "blocked", "completed", "failed", "abandoned"}
)
HIGH_SPECIFICITY_ANCHOR_PREFIXES = (
    "url:",
    "repo:",
    "issue:",
    "path:",
    "work_item:",
    "pr:",
    "commit:",
    "release:",
    "meeting:",
    "calendar_event:",
    "doc:",
)

def needs_document_scope(anchor: str) -> bool:
    """Generic basenames and relative paths identify an object only within its project."""
    prefix, _, value = anchor.partition(":")
    if prefix == "path":
        return not value.startswith("/")
    if prefix == "doc":
        # Provider-qualified document IDs remain globally comparable.
        if re.fullmatch(r"[a-z][a-z0-9_-]*:[^/:]+", value, re.I):
            return False
        # Generic filenames (e.g. README.md, index.md, design.md) must stay project-scoped,
        # while distinctive document names/paths can bridge across channels without a project.
        return is_generic_doc_basename(value)
    return False


_TRACKER_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{1,9}-\d{1,6}$")
_VOICE_TRACKER_KEY_RE = re.compile(r"\b([A-Z]{2,8}-\d{1,6})\b")
_VOICE_PR_REF_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+)\b")
_ISO_DATE_OR_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?$")
_TEXT_FIXES_RE = re.compile(
    r"\b(?:fix|fixes|fixed|close|closes|closed|resolve|resolves|resolved)\s+"
    r"(?:#?([A-Z]{2,8}-\d{1,6})|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+))\b",
    re.I,
)
_TEXT_IMPLEMENTS_RE = re.compile(
    r"\b(?:implement|implements|implemented|address|addresses|addressed)\s+"
    r"(?:#?([A-Z]{2,8}-\d{1,6})|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+))\b",
    re.I,
)
_TEXT_BLOCKED_RE = re.compile(
    r"\b(blocked\s+by|depends\s+on)\s+"
    r"(?:#?([A-Z]{2,8}-\d{1,6})|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+))\b",
    re.I,
)


def ensure_relations_schema(conn: sqlite3.Connection) -> None:
    """Create derived cross-channel relation tables and indexes idempotently without implicit COMMIT."""
    for stmt in RELATIONS_SCHEMA_SQL.split(";"):
        sql = stmt.strip()
        if sql:
            conn.execute(sql)


def _ensure_raw_refs_table(conn: sqlite3.Connection) -> None:
    """Lazily create `relation_raw_refs`, its index, delete triggers, and one-time seed on write.

    Kept outside `RELATIONS_SCHEMA_SQL` / `ensure_relations_schema` so existing pre-upgrade DBs
    continue satisfying `HubStore.is_schema_current()` without forcing a startup write lock.
    """
    if _has_raw_refs_table(conn):
        return
    conn.execute(
        """CREATE TABLE IF NOT EXISTS relation_raw_refs (
               dst_raw_id TEXT NOT NULL,
               src_raw_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
               PRIMARY KEY(dst_raw_id, src_raw_id)
           )"""
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rel_raw_refs_src ON relation_raw_refs(src_raw_id)"
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS trg_rel_raw_refs_soft_delete
           AFTER UPDATE OF deleted ON raw_events
           WHEN NEW.deleted = 1
           BEGIN
               DELETE FROM relation_raw_refs WHERE dst_raw_id = NEW.id OR src_raw_id = NEW.id;
           END"""
    )
    conn.execute(
        """CREATE TRIGGER IF NOT EXISTS trg_rel_raw_refs_hard_delete
           AFTER DELETE ON raw_events
           BEGIN
               DELETE FROM relation_raw_refs WHERE dst_raw_id = OLD.id OR src_raw_id = OLD.id;
           END"""
    )
    # One-time indexed seed from existing raw->raw relation_edges via idx_rel_edges_dst.
    conn.execute(
        """INSERT OR IGNORE INTO relation_raw_refs(dst_raw_id, src_raw_id)
           SELECT DISTINCT dst_id, evidence_raw_id
           FROM relation_edges
           WHERE dst_kind = 'raw' AND dst_id != '' AND evidence_raw_id != dst_id"""
    )


def has_relations_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name IN ('relation_entities', 'relation_edges')"
    ).fetchone()
    return bool(row and int(row[0]) == 2)


def _has_backfill_state_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relation_backfill_state' LIMIT 1"
    ).fetchone()
    return row is not None


def _has_raw_refs_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relation_raw_refs' LIMIT 1"
    ).fetchone()
    return row is not None


def normalize_stage(value: Any) -> str | None:
    raw = str(value or "").strip().casefold().replace(" ", "_")
    if not raw:
        return None
    return _STAGE_SYNONYMS.get(raw)


def normalize_execution_status(value: Any) -> str | None:
    raw = str(value or "").strip().casefold().replace(" ", "_").replace("-", "_")
    if not raw:
        return None
    aliases = {
        "running": "in_progress",
        "active": "in_progress",
        "working": "in_progress",
        "wip": "in_progress",
        "stopped": "paused",
        "suspended": "paused",
        "waiting": "blocked",
        "stuck": "blocked",
        "done": "completed",
        "succeeded": "completed",
        "success": "completed",
        "finished": "completed",
        "error": "failed",
        "errored": "failed",
        "cancelled": "abandoned",
        "canceled": "abandoned",
        "dropped": "abandoned",
    }
    mapped = aliases.get(raw, raw)
    return mapped if mapped in EXECUTION_STATUSES else None


def normalize_work_item_key(value: str | None) -> str | None:
    """Canonicalize tracker issues, PRs, releases, or custom work-item identifiers."""
    raw = str(value or "").strip()
    if not raw:
        return None
    low = raw.casefold()
    if low.startswith("work_item:"):
        inner = raw[len("work_item:") :].strip()
        if not inner:
            return None
        if _TRACKER_KEY_RE.fullmatch(inner):
            return f"work_item:{inner.upper()}" if is_valid_issue_tracker_key(inner) else None
        if inner.casefold().startswith(("pr:", "issue:", "release:")):
            prefix, rest = inner.split(":", 1)
            rest_clean = rest.strip()
            if prefix.lower() == "issue" and _TRACKER_KEY_RE.fullmatch(rest_clean):
                return f"work_item:{rest_clean.upper()}" if is_valid_issue_tracker_key(rest_clean) else None
            return f"work_item:{prefix.lower()}:{rest_clean.lower()}"
        return f"work_item:{inner.lower()[:120]}"
    if low.startswith("issue:"):
        inner = raw[len("issue:") :].strip()
        if not inner:
            return None
        if _TRACKER_KEY_RE.fullmatch(inner):
            return f"work_item:{inner.upper()}" if is_valid_issue_tracker_key(inner) else None
        return f"work_item:issue:{inner.lower()[:120]}"
    if low.startswith("pr:"):
        inner = raw[len("pr:") :].strip().lower()
        return f"work_item:pr:{inner[:120]}" if inner else None
    if low.startswith("release:"):
        inner = raw[len("release:") :].strip()
        return f"work_item:release:{inner[:120]}" if inner else None
    if _TRACKER_KEY_RE.fullmatch(raw):
        return f"work_item:{raw.upper()}" if is_valid_issue_tracker_key(raw) else None
    if "/" in raw and "#" in raw:
        return f"work_item:pr:{raw.lower()[:120]}"
    return f"work_item:{raw.lower()[:120]}"


def normalize_session_key(session_id: str | None, provider: str | None = None) -> str | None:
    raw = str(session_id or "").strip()
    if not raw:
        return None
    if raw.casefold().startswith(("session:", "run:")):
        prefix, rest = raw.split(":", 1)
        return f"{prefix.lower()}:{rest.strip()[:120]}" if rest.strip() else None
    prov = normalize_platform(provider)
    if prov and not raw.casefold().startswith(f"{prov}:"):
        return f"session:{prov}:{raw[:100]}"
    return f"session:{raw[:120]}"


def _infer_target_ref(raw_target: str) -> tuple[str, str]:
    """Classify a link target string into `(kind, canonical_id)`."""
    t = str(raw_target or "").strip()
    low = t.casefold()
    if low.startswith("ev_"):
        return "raw", t
    if low.startswith("dec_"):
        return "decision", t
    if low.startswith("mem_"):
        return "memory", t
    if low.startswith("ep_"):
        return "episode", t
    if low.startswith("person:"):
        return "person", normalize_person_id(t) or t.lower()
    if low.startswith("project:"):
        return "project", f"project:{t[len('project:'):].strip().lower()}"
    if low.startswith(("session:", "run:")):
        return "session", normalize_session_key(t) or t.lower()
    if low.startswith(("work_item:", "issue:", "pr:")):
        wk = normalize_work_item_key(t)
        return ("work_item", wk) if wk else ("", "")
    if low.startswith(("commit:", "release:", "doc:", "artifact:")):
        return "artifact", t.lower()
    if _TRACKER_KEY_RE.fullmatch(t):
        return ("work_item", f"work_item:{t.upper()}") if is_valid_issue_tracker_key(t) else ("", "")
    if "/" in t and "#" in t:
        return "work_item", f"work_item:pr:{t.lower()}"
    return "raw", t


def _as_str_list(val: Any) -> list[str]:
    if isinstance(val, str):
        return [val.strip()] if val.strip() else []
    if isinstance(val, list):
        return [str(x).strip() for x in val if isinstance(x, (str, int)) and str(x).strip()]
    return []


def _extract_due_at(ctx: dict[str, Any]) -> Any:
    """Resolve due/deadline timestamp from `due_at`, `scheduled_at`, or `deadline_hints`."""
    for key in ("due_at", "scheduled_at"):
        val = ctx.get(key)
        if val is not None and val != "":
            return val
    hints = ctx.get("deadline_hints")
    if hints is None:
        return None
    items = hints if isinstance(hints, list) else [hints]
    for item in items:
        if isinstance(item, (int, float)) and not isinstance(item, bool) and item > 0:
            return int(item)
        if isinstance(item, str):
            s = item.strip()
            if _ISO_DATE_OR_TS_RE.match(s):
                return s
        elif isinstance(item, dict):
            for sub_key in ("iso", "date", "due_at", "timestamp", "ts_ms", "value"):
                sv = item.get(sub_key)
                if isinstance(sv, (int, float)) and not isinstance(sv, bool) and sv > 0:
                    return int(sv)
                if isinstance(sv, str) and _ISO_DATE_OR_TS_RE.match(sv.strip()):
                    return sv.strip()
    return None


def _parse_email_header(value: Any) -> tuple[str | None, str | None]:
    """Extract `(display_name, normalized_email)` from a raw email string or RFC-2822 header."""
    if not isinstance(value, str) or not value.strip():
        return None, None
    raw = value.strip()
    name_part, addr_part = parseaddr(raw)
    norm_addr = normalize_email(addr_part) if addr_part else None
    if not norm_addr and "@" in raw:
        norm_addr = normalize_email(raw)
    clean_name = name_part.strip().strip("\"'") or None
    return clean_name, norm_addr


_VERIFIED_PROD_ENVIRONMENTS = frozenset({"production", "prod", "live"})
_NON_RELEASE_STATES = frozenset(
    {
        "failed",
        "failure",
        "error",
        "blocked",
        "canceled",
        "cancelled",
        "draft",
        "prerelease",
        "pre_release",
        "pending",
        "queued",
        "running",
        "in_progress",
        "waiting_for_review",
        "submitted_review",
        "deployed_preview",
        "staged",
        "rejected",
    }
)


def _has_verified_production_evidence(ctx: dict[str, Any]) -> bool:
    """Return True only when explicit, non-contradictory production evidence is present."""
    if (
        ctx.get("is_draft")
        or ctx.get("is_prerelease")
        or ctx.get("local_tag_only")
        or ctx.get("failed")
        or ctx.get("cancelled") is True
        or ctx.get("canceled") is True
    ):
        return False
    if ctx.get("provider") == "release_manifest":
        return False
    for key in ("state", "status", "conclusion", "raw_state", "work_lifecycle"):
        val = str(ctx.get(key) or "").strip().casefold().replace("-", "_").replace(" ", "_")
        if val in _NON_RELEASE_STATES:
            return False
    is_prod = ctx.get("is_production")
    if is_prod is not None and is_prod is not True:
        return False
    env = str(ctx.get("environment") or "").strip().lower()
    if env:
        return env in _VERIFIED_PROD_ENVIRONMENTS
    return is_prod is True


def _downgrade_unverified_release(ctx: dict[str, Any]) -> str:
    """Resolve an unverified release/deploy claim to its truthful non-released stage."""
    if ctx.get("cancelled") is True or ctx.get("canceled") is True:
        return "cancelled"
    for key in ("state", "status", "conclusion", "raw_state"):
        val = str(ctx.get(key) or "").strip().casefold().replace("-", "_").replace(" ", "_")
        if val in {"canceled", "cancelled"}:
            return "cancelled"
        if val in {"failed", "failure", "error", "blocked", "rejected"}:
            return "blocked"
    if ctx.get("failed"):
        return "blocked"
    return "in_progress"


def infer_work_item_stage(event: dict[str, Any]) -> str | None:
    """Deterministically infer a work-item lifecycle stage from event `context`, `kind`, and `links`."""
    ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
    kind = str(event.get("kind") or "").strip().casefold()
    # A commit mentioning a ticket does not change its upstream state.
    if kind in {"commit", "git_commit", "branch", "worktree", "release_tag"}:
        return "changed"
    if kind in {"deployment", "release"}:
        stage = delivery_stage(kind, ctx)
        if stage and is_production_shipment(stage, kind, ctx):
            return "released"
        # A versioned release record can link a deployed tag to a ticket
        # even when its publication target is unavailable for project counts.
        if (
            kind == "release" and stage == "deployed" and ctx.get("release_tag")
            and not ctx.get("environment") and ctx.get("provider") != "release_manifest"
            and ctx.get("is_production") is None and not ctx.get("local_tag_only")
        ):
            return "released"
        return {"blocked": "blocked", "canceled": "cancelled", "closed": "closed"}.get(stage or "", "in_progress")
    for key in ("work_item_stage", "lifecycle_stage", "work_lifecycle", "commitment_stage", "stage"):
        raw_val = str(ctx.get(key) or "").strip().casefold().replace(" ", "_")
        if raw_val == "reschedule_or_cancel":
            if (
                (ctx.get("reschedules") or _extract_due_at(ctx) is not None)
                and not ctx.get("cancels")
                and ctx.get("cancelled") is not True
                and ctx.get("canceled") is not True
            ):
                return "changed"
            return "cancelled"
        st = normalize_stage(raw_val)
        if st:
            if st == "released" and not _has_verified_production_evidence(ctx):
                return _downgrade_unverified_release(ctx)
            return st
    if ctx.get("verified") is True:
        return "verified"
    if ctx.get("cancelled") is True or ctx.get("canceled") is True:
        return "cancelled"
    if ctx.get("deployed") is True:
        return "released" if _has_verified_production_evidence(ctx) else _downgrade_unverified_release(ctx)
    if ctx.get("release_tag"):
        if _has_verified_production_evidence(ctx):
            return "released"
        if ctx.get("merged") is True:
            return "closed"
        return _downgrade_unverified_release(ctx)
    if ctx.get("merged") is True:
        return "closed"
    st_from_status = normalize_stage(ctx.get("state") or ctx.get("status") or ctx.get("action"))
    if st_from_status:
        if st_from_status == "released" and not _has_verified_production_evidence(ctx):
            return _downgrade_unverified_release(ctx)
        return st_from_status
    for temp_key in ("cancels",):
        if ctx.get(temp_key):
            return "cancelled"
    for temp_key in ("reschedules", "amends", "supersedes"):
        if ctx.get(temp_key):
            return "changed"
    for lnk in event.get("links") or []:
        rel = str(lnk.get("relation") or "").strip().casefold()
        if rel == "cancels":
            return "cancelled"
        if rel in {"reschedules", "amends", "supersedes"}:
            return "changed"
    kind = str(event.get("kind") or "").strip().casefold()
    kind_map = {
        "verification": "verified",
        "acceptance": "verified",
        "commit": "in_progress",
        "pull_request": "in_progress",
        "pr": "in_progress",
        "commitment": "committed",
        "decision_change": "changed",
        "issue": "proposed",
        "proposal": "proposed",
        "meeting_note": "proposed",
    }
    return kind_map.get(kind)


_VOICE_GENERIC_SPEAKER_TOKENS = frozenset(
    {
        "",
        "self",
        "owner",
        "me",
        "person:self",
        "unknown",
        "unidentified",
        "unnamed",
        "user",
        "speaker",
        "narrator",
        "assistant",
        "system",
        "anonymous",
        "guest",
        "host",
        "other",
        "others",
        "ambient",
        "ambient_media",
        "media",
        "background",
        "none",
        "null",
        "n/a",
        "na",
        "我",
        "自己",
        "本人",
        "未知",
        "说话人",
        "发言人",
        "旁白",
        "对方",
    }
)
_VOICE_GENERIC_SPEAKER_RE = re.compile(
    r"^(?:"
    r"(?:speaker|spk|voice|slot|person|participant|user|talker|ch|channel)[_\-\s#:]*\d+"
    r"|(?:speaker|spk|voice|slot|participant)[_\-\s#:]*[a-z]"
    r"|s\d+"
    r"|[a-z]"
    r"|\d+"
    r"|(?:说话人|发言人|讲者|人物|声道)[_\-\s#:]*[a-z0-9一二三四五六七八九十]+"
    r")$",
    re.I,
)


def _is_generic_voice_speaker(val: Any) -> bool:
    """Return True if `val` is an anonymous/placeholder speaker label (e.g. `speaker_0`, `unknown`, `self`)."""
    if isinstance(val, dict):
        for strong_key in ("person_id", "email", "handle", "username"):
            sv = val.get(strong_key)
            if isinstance(sv, str) and sv.strip() and not _is_generic_voice_speaker(sv):
                return False
        name = val.get("display_name") or val.get("name") or val.get("speaker")
        return _is_generic_voice_speaker(name)
    if not isinstance(val, str):
        return True
    norm = re.sub(r"\s+", " ", val.strip()).casefold()
    if not norm or norm in _VOICE_GENERIC_SPEAKER_TOKENS:
        return True
    return bool(_VOICE_GENERIC_SPEAKER_RE.match(norm))


def _extract_person_specs(event: dict[str, Any], anchors: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """Extract `(role, resolution_kwargs)` specs from an event without leaking untrusted noise."""
    ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
    content = event.get("content") if isinstance(event.get("content"), dict) else {}
    source = str(event.get("source") or "").strip()
    kind_low = str(event.get("kind") or "").strip().casefold()
    is_voice = source.casefold() == "voice" or kind_low == "transcript_segment"
    platform = str(ctx.get("platform") or source).strip()
    specs: list[tuple[str, dict[str, Any]]] = []

    def _add_value(
        role: str,
        val: Any,
        *,
        default_platform: str = platform,
        filter_generic_voice: bool = False,
    ) -> None:
        if filter_generic_voice and _is_generic_voice_speaker(val):
            return
        if isinstance(val, dict):
            specs.append(
                (
                    str(val.get("role") or role).strip().lower() or role,
                    {
                        "person_id": val.get("person_id"),
                        "email": val.get("email"),
                        "platform": val.get("platform") or default_platform,
                        "handle": val.get("handle") or val.get("username"),
                        "display_name": val.get("display_name") or val.get("name"),
                        "source": source,
                    },
                )
            )
            return
        if not isinstance(val, str) or not val.strip():
            return
        s = val.strip()
        if s.casefold().startswith("person:"):
            specs.append((role, {"person_id": s, "source": source}))
        elif s.casefold().startswith("email:") or ("@" in s and not s.startswith("@")):
            hdr_name, hdr_email = _parse_email_header(s[len("email:") :] if s.casefold().startswith("email:") else s)
            specs.append((role, {"email": hdr_email or s, "display_name": hdr_name, "source": source}))
        elif s.casefold().startswith("handle:"):
            parts = s.split(":", 2)
            if len(parts) == 3:
                specs.append((role, {"platform": parts[1], "handle": parts[2], "source": source}))
        elif s.startswith("@"):
            specs.append((role, {"platform": default_platform, "handle": s, "source": source}))
        else:
            specs.append((role, {"display_name": s, "source": source, "platform": default_platform}))

    # 1. Primary actor
    from_name, from_email = _parse_email_header(ctx.get("from"))
    actor_email = (
        ctx.get("actor_email")
        or ctx.get("author_email")
        or ctx.get("sender_email")
        or ctx.get("from_email")
        or from_email
    )
    if isinstance(actor_email, str) and "<" in actor_email:
        _, parsed_ae = _parse_email_header(actor_email)
        actor_email = parsed_ae or actor_email
    actor_handle = (
        ctx.get("actor_handle")
        or ctx.get("author_handle")
        or ctx.get("sender_handle")
        or ctx.get("handle")
    )
    actor_pid = ctx.get("actor_person_id") or ctx.get("person_id")
    actor_val = event.get("actor")
    if (
        is_voice
        and actor_val
        and not (actor_pid or actor_email or actor_handle or from_name)
        and _is_generic_voice_speaker(actor_val)
    ):
        actor_val = None
    if actor_pid or actor_email or actor_handle or actor_val or from_name:
        actor_str = str(actor_val or "").strip()
        if actor_str.startswith("@") and not actor_handle:
            actor_handle = actor_str
            actor_str = ""
        elif "@" in actor_str and not actor_email:
            parsed_n, parsed_e = _parse_email_header(actor_str)
            actor_email = parsed_e or actor_str
            actor_str = parsed_n or ""
        if not actor_str and from_name:
            actor_str = from_name
        specs.append(
            (
                "actor",
                {
                    "person_id": actor_pid,
                    "email": actor_email,
                    "platform": platform,
                    "handle": actor_handle,
                    "display_name": actor_str or None,
                    "source": source,
                },
            )
        )

    # 2. Structured role fields
    for role_key, norm_role in (
        ("assignee", "assignee"),
        ("assignees", "assignee"),
        ("owner", "owner"),
        ("executor", "executor"),
        ("reviewer", "reviewer"),
        ("reviewers", "reviewer"),
        ("participants", "participant"),
        ("attendees", "attendee"),
        ("recipients", "recipient"),
        ("to", "recipient"),
        ("cc", "recipient"),
        ("mentioned_people", "mentioned"),
    ):
        raw_val = ctx.get(role_key)
        if isinstance(raw_val, list):
            for item in raw_val[:20]:
                _add_value(norm_role, item, filter_generic_voice=is_voice)
        elif raw_val is not None:
            _add_value(norm_role, raw_val, filter_generic_voice=is_voice)

    # 2b. Voice real named speaker metadata (strictly excluding generic diarization placeholders)
    if is_voice:
        seen_voice_speakers: set[str] = set()

        def _add_voice_speaker(val: Any) -> None:
            if isinstance(val, str):
                norm_k = val.strip().casefold()
                if not norm_k or norm_k in seen_voice_speakers:
                    return
                seen_voice_speakers.add(norm_k)
            _add_value("speaker", val, filter_generic_voice=True)

        for sp_key in ("speaker", "speaker_name", "speaker_label", "speakers"):
            raw_sp = ctx.get(sp_key)
            if isinstance(raw_sp, list):
                for item in raw_sp[:20]:
                    _add_voice_speaker(item)
            elif raw_sp is not None:
                _add_voice_speaker(raw_sp)
        for seg_list in (content.get("spans"), ctx.get("transcript_segments")):
            if not isinstance(seg_list, list):
                continue
            for seg in seg_list[:64]:
                if not isinstance(seg, dict):
                    continue
                sp_val = seg.get("speaker") or seg.get("speaker_name") or seg.get("speaker_label")
                if sp_val is not None:
                    _add_voice_speaker(sp_val)

    # 3. Explicit person/email/handle anchors
    for anc in anchors:
        if anc.startswith(("person:", "email:", "handle:")):
            _add_value("mentioned", anc)

    return specs


def extract_event_relations(
    event: dict[str, Any],
    registry: EntityRegistry,
    *,
    project: str | None = None,
    anchors: list[str] | None = None,
    full_body: str | None = None,
) -> tuple[list[tuple[str, str, str, str, float, str, str]], list[tuple[str, str, str, str, str, str, str, str | None, int, float, str]]]:
    """Deterministically extract `(relation_entities_rows, relation_edges_rows)` from one L0 event."""
    ev_id = str(event.get("id") or "").strip()
    if not ev_id:
        return [], []
    t_event = int(event.get("t_start") or 0)
    ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
    content = event.get("content") if isinstance(event.get("content"), dict) else {}
    anchor_list = list(anchors if anchors is not None else (event.get("anchors") or []))
    eff_project = (
        project
        if (project is not None and str(project).strip())
        else (event.get("project") or ctx.get("project"))
    )
    eff_project_str = str(eff_project).strip().lower() if eff_project else None

    entities_map: dict[tuple[str, str, str], tuple[float, str, dict[str, Any]]] = {}
    edges_map: dict[tuple[str, str, str, str, str, str], tuple[float, dict[str, Any]]] = {}

    def _add_entity(
        etype: str,
        ekey: str,
        role: str,
        conf: float = 1.0,
        state: str = "resolved",
        meta: dict[str, Any] | None = None,
    ) -> None:
        if not ekey:
            return
        k = (etype, ekey, role)
        prev = entities_map.get(k)
        if prev is None or conf >= prev[0]:
            entities_map[k] = (float(conf), state, meta or {})

    def _add_edge(
        dim: str,
        sk: str,
        sid: str,
        rel: str,
        dk: str,
        did: str,
        conf: float = 1.0,
        meta: dict[str, Any] | None = None,
    ) -> None:
        if not sid or not did or (sk == dk and sid == did):
            return
        k = (dim, sk, sid, rel, dk, did)
        prev = edges_map.get(k)
        if prev is None or conf >= prev[0]:
            edges_map[k] = (float(conf), meta or {})

    # --- 1. Project dimension ---
    if eff_project_str:
        _add_entity("project", f"project:{eff_project_str}", "primary", 1.0, "resolved")

    # --- 2. Person dimension (conservative resolution) ---
    resolved_people_by_role: list[tuple[str, str]] = []
    seen_person_keys: set[str] = set()
    for role, kwargs in _extract_person_specs(event, anchor_list):
        res = registry.resolve_person(**kwargs)
        if res.status == "ignored" or not res.scoped_key:
            continue
        if role == "mentioned" and res.scoped_key in seen_person_keys:
            continue
        seen_person_keys.add(res.scoped_key)
        meta: dict[str, Any] = {
            "match_kind": res.match_kind,
            "confirmed": res.confirmed,
        }
        if res.display_name:
            meta["display_name"] = res.display_name
        if res.candidates:
            meta["candidates"] = list(res.candidates)
        state = "resolved" if res.status in {"resolved", "self"} else res.status
        _add_entity("person", res.scoped_key, role, res.confidence, state, meta)
        if res.status in {"resolved", "self"} and res.person_id:
            resolved_people_by_role.append((role, res.person_id))
            if eff_project_str:
                _add_edge(
                    "person",
                    "person",
                    res.person_id,
                    "active_in_project",
                    "project",
                    f"project:{eff_project_str}",
                    res.confidence,
                    {"role": role},
                )
        elif res.status == "scoped" and res.scoped_key:
            resolved_people_by_role.append((role, res.scoped_key))

    source_low = str(event.get("source") or "").strip().casefold()
    kind_low = str(event.get("kind") or "").strip().casefold()
    is_voice_event = source_low == "voice" or kind_low == "transcript_segment"

    body_for_probe = (
        full_body
        if isinstance(full_body, str) and full_body
        else str(content.get("text") or content.get("summary") or "")
    )
    text_probe = "\n".join(
        [
            str(content.get("title") or ""),
            body_for_probe[:4000],
        ]
    )

    # --- 3. Work-Item dimension ---
    work_items: list[str] = []
    seen_wk: set[str] = set()

    def _add_work_item(raw_wk: str | None) -> str | None:
        wk = normalize_work_item_key(raw_wk)
        if wk and wk not in seen_wk:
            seen_wk.add(wk)
            work_items.append(wk)
        return wk

    for key in (
        "work_item_key",
        "work_item_id",
        "issue_key",
        "ticket_id",
        "linked_issue",
        "linked_issues",
        "identifier",
        "pr",
        "pr_key",
    ):
        for val in _as_str_list(ctx.get(key)):
            _add_work_item(val)
    for anc in anchor_list:
        if anc.startswith(("work_item:", "issue:", "pr:")):
            _add_work_item(anc)

    # Voice transcripts/titles mentioning genuine tracker keys (e.g. REC-319) or repo#PR refs
    # without requiring causal verbs — strictly gated by Wave 3T's tech-acronym blocklist!
    if is_voice_event and text_probe.strip():
        voice_wk_added = 0
        for m in _VOICE_TRACKER_KEY_RE.finditer(text_probe):
            cand_key = m.group(1)
            if not is_valid_issue_tracker_key(cand_key):
                continue
            if _add_work_item(cand_key):
                voice_wk_added += 1
                if voice_wk_added >= 10:
                    break
        if voice_wk_added < 10:
            for m in _VOICE_PR_REF_RE.finditer(text_probe):
                if _add_work_item(m.group(1)):
                    voice_wk_added += 1
                    if voice_wk_added >= 10:
                        break

    stage = infer_work_item_stage(event)
    due_at = _extract_due_at(ctx)
    wk_meta: dict[str, Any] = {}
    if stage:
        wk_meta["stage"] = stage
    if ctx.get("state") or ctx.get("status"):
        wk_meta["status"] = str(ctx.get("state") or ctx.get("status"))[:64]
    if due_at is not None:
        wk_meta["due_at"] = due_at

    for wk in work_items:
        _add_entity(
            "work_item",
            wk,
            f"stage:{stage}" if stage else "linked",
            1.0,
            "resolved",
            wk_meta,
        )
        _add_edge(
            "work_item",
            "raw",
            ev_id,
            "updates_work_item",
            "work_item",
            wk,
            1.0,
            wk_meta,
        )
        if eff_project_str:
            _add_edge(
                "project",
                "work_item",
                wk,
                "belongs_to_project",
                "project",
                f"project:{eff_project_str}",
                1.0,
            )
        for role, p_key in resolved_people_by_role:
            if role in {"assignee", "owner"}:
                _add_edge("execution", "work_item", wk, "assigned_to", "person", p_key, 0.95, {"role": role})
            elif role in {"actor", "participant", "attendee", "reviewer", "executor", "speaker"}:
                _add_edge("person", "person", p_key, "participated_in", "work_item", wk, 0.9, {"role": role})

    # Secondary structural anchors (thread / meeting / calendar_event / doc)
    meeting_keys: list[str] = []
    seen_meetings: set[str] = set()
    doc_keys: list[str] = []
    seen_docs: set[str] = set()

    def _add_meeting(raw_mk: str) -> None:
        clean = raw_mk.strip()
        if clean and clean not in seen_meetings:
            seen_meetings.add(clean)
            meeting_keys.append(clean)
            _add_entity("meeting", clean, "linked", 1.0, "resolved")

    def _add_doc(raw_doc_val: str) -> None:
        doc_val = raw_doc_val.strip()
        if not doc_val:
            return
        if re.fullmatch(r"[a-z][a-z0-9_-]*:[^/:]+", doc_val, re.I):
            prov, rest = doc_val.split(":", 1)
            norm_doc = f"doc:{prov.lower()}:{rest}"
        else:
            norm_doc = f"doc:{doc_val.replace(chr(92), '/').strip('/').casefold()}"
        if not needs_document_scope(norm_doc):
            doc_key = norm_doc
        elif eff_project_str:
            doc_key = f"project:{eff_project_str}/{norm_doc}"
        else:
            return
        if doc_key not in seen_docs:
            seen_docs.add(doc_key)
            doc_keys.append(doc_key)
            _add_entity("doc", doc_key, "linked", 1.0, "resolved")

    for anc in anchor_list:
        if anc.startswith("thread:"):
            _add_entity("thread", anc, "linked", 1.0, "resolved")
        elif anc.startswith(("meeting:", "calendar_event:")):
            _add_meeting(anc)
        elif anc.startswith("doc:"):
            _add_doc(anc[len("doc:") :])

    if is_voice_event:
        for doc_field in ("doc_path", "source_document", "file_path"):
            for raw_d in _as_str_list(ctx.get(doc_field)):
                cleaned_d = raw_d.removeprefix("doc:").removeprefix("path:").strip()
                if cleaned_d:
                    _add_doc(cleaned_d)

    raw_cal_id = str(ctx.get("calendar_event_id") or "").strip()
    if raw_cal_id:
        cal_key = raw_cal_id if raw_cal_id.startswith("calendar_event:") else f"calendar_event:{raw_cal_id[:120]}"
        _add_meeting(cal_key)
    raw_meet_id = str(ctx.get("meeting_id") or "").strip()
    if raw_meet_id:
        meet_key = raw_meet_id if raw_meet_id.startswith("meeting:") else f"meeting:{raw_meet_id[:120]}"
        _add_meeting(meet_key)

    # --- 4. Temporal dimension (supersession / rescheduling / cancellation / amendment) ---
    temp_meta_base: dict[str, Any] = {}
    if ctx.get("effective_from") is not None:
        temp_meta_base["effective_from"] = ctx["effective_from"]
    if due_at is not None:
        temp_meta_base["due_at"] = due_at
    if ctx.get("reason"):
        temp_meta_base["reason"] = str(ctx["reason"])[:200]

    for rel in TEMPORAL_RELATIONS:
        for target in _as_str_list(ctx.get(rel)):
            dk, did = _infer_target_ref(target)
            _add_edge("temporal", "raw", ev_id, rel, dk, did, 0.98, temp_meta_base)

    # --- 5. Causal dimension (explicit links + context + deterministic text refs) ---
    for rel in CAUSAL_RELATIONS:
        for target in _as_str_list(ctx.get(rel)):
            dk, did = _infer_target_ref(target)
            _add_edge("causal", "raw", ev_id, rel, dk, did, 0.96)
            if dk == "work_item":
                _add_work_item(did)
                _add_entity("work_item", did, "causal_ref", 0.9, "resolved")

    # Explicit `event.links` mapped into temporal / causal / execution dimensions
    for lnk in event.get("links") or []:
        if not isinstance(lnk, dict):
            continue
        rel = str(lnk.get("relation") or "").strip().casefold()
        target_raw = str(lnk.get("target_id") or "").strip()
        if not rel or not target_raw:
            continue
        conf = float(lnk.get("confidence", 1.0) or 1.0)
        dk, did = _infer_target_ref(target_raw)
        lmeta = {"evidence": str(lnk.get("evidence") or "")[:160]} if lnk.get("evidence") else {}
        if rel in TEMPORAL_RELATIONS:
            _add_edge("temporal", "raw", ev_id, rel, dk, did, conf, {**temp_meta_base, **lmeta})
        if rel in CAUSAL_RELATIONS:
            _add_edge("causal", "raw", ev_id, rel, dk, did, conf, lmeta)
        if rel in EXECUTION_RELATIONS:
            _add_edge("execution", "raw", ev_id, rel, dk, did, conf, lmeta)

    # Deterministic causal references from text (e.g. "Fixes COB-42", "Implements acme/repo#12")
    for m in _TEXT_FIXES_RE.finditer(text_probe):
        ref = m.group(1) or m.group(2)
        wk = _add_work_item(ref)
        if wk:
            _add_edge("causal", "raw", ev_id, "fixes", "work_item", wk, 0.92, {"extracted_from": "text"})
    for m in _TEXT_IMPLEMENTS_RE.finditer(text_probe):
        ref = m.group(1) or m.group(2)
        wk = _add_work_item(ref)
        if wk:
            _add_edge("causal", "raw", ev_id, "implements", "work_item", wk, 0.90, {"extracted_from": "text"})
    for m in _TEXT_BLOCKED_RE.finditer(text_probe):
        rel_name = "blocked_by" if "block" in m.group(1).casefold() else "depends_on"
        ref = m.group(2) or m.group(3)
        wk = _add_work_item(ref)
        if wk:
            _add_edge("causal", "raw", ev_id, rel_name, "work_item", wk, 0.88, {"extracted_from": "text"})

    # --- 6. Execution dimension (session / executor / checkpoint / produced artifacts / handoff) ---
    exec_status = normalize_execution_status(ctx.get("execution_status"))
    checkpoint = str(ctx.get("checkpoint") or ctx.get("stopped_at") or "").strip()[:240]
    next_step = str(ctx.get("next_step") or "").strip()[:240]
    provider = str(ctx.get("provider") or "").strip().lower()
    raw_sess = ctx.get("agent_session_id")
    if not raw_sess and (
        source_low == "ai_chat"
        or exec_status
        or checkpoint
        or ctx.get("outputs")
        or ctx.get("artifacts")
    ):
        raw_sess = ctx.get("session_id")
    session_key = normalize_session_key(str(raw_sess) if raw_sess else None, provider or None)
    if not session_key:
        for anc in anchor_list:
            if anc.startswith(("session:", "run:")):
                session_key = normalize_session_key(anc)
                break

    # Voice recording session grouping & deterministic cross-channel edges
    # (strictly in `project`/`person` dimensions — zero fake `execution` or `temporal` edges)
    if is_voice_event:
        raw_voice_group = str(ctx.get("recording_group_id") or "").strip()
        raw_voice_sess = str(ctx.get("session_id") or "").strip()
        voice_rec_id = raw_voice_group or raw_voice_sess
        voice_session_key: str | None = None
        voice_meta: dict[str, Any] = {"channel": "voice"}
        if voice_rec_id:
            cand_vsk = normalize_session_key(voice_rec_id, "voice")
            if cand_vsk and cand_vsk != session_key:
                voice_session_key = cand_vsk
                if raw_voice_group:
                    voice_meta["recording_group_id"] = raw_voice_group[:120]
                if raw_voice_sess and raw_voice_sess != raw_voice_group:
                    voice_meta["session_id"] = raw_voice_sess[:120]
                src_dev = str(ctx.get("source_device") or "").strip().lower()
                if src_dev:
                    voice_meta["source_device"] = src_dev[:48]
                cap_mode = str(ctx.get("capture_mode") or "").strip().lower()
                if cap_mode:
                    voice_meta["capture_mode"] = cap_mode[:48]
                _add_entity("session", voice_session_key, "recording", 1.0, "resolved", voice_meta)

        voice_proj_inferred = bool(ctx.get("project_inferred"))
        voice_proj_conf = 0.8 if voice_proj_inferred else 1.0
        voice_proj_meta: dict[str, Any] = {"channel": "voice"}
        if voice_proj_inferred:
            voice_proj_meta["inferred"] = True

        if eff_project_str:
            _add_edge(
                "project",
                "raw",
                ev_id,
                "belongs_to_project",
                "project",
                f"project:{eff_project_str}",
                voice_proj_conf,
                voice_proj_meta,
            )
            if voice_session_key:
                _add_edge(
                    "project",
                    "session",
                    voice_session_key,
                    "belongs_to_project",
                    "project",
                    f"project:{eff_project_str}",
                    voice_proj_conf,
                    voice_proj_meta,
                )

        for mk in meeting_keys:
            _add_edge("project", "raw", ev_id, "during_meeting", "meeting", mk, 0.95, {"channel": "voice"})
            if voice_session_key:
                _add_edge(
                    "project", "session", voice_session_key, "during_meeting", "meeting", mk, 0.95, {"channel": "voice"}
                )
            if eff_project_str:
                _add_edge(
                    "project",
                    "meeting",
                    mk,
                    "belongs_to_project",
                    "project",
                    f"project:{eff_project_str}",
                    voice_proj_conf,
                    voice_proj_meta,
                )
            for role, p_key in resolved_people_by_role:
                _add_edge(
                    "person",
                    "person",
                    p_key,
                    "participated_in",
                    "meeting",
                    mk,
                    0.9,
                    {"role": role, "channel": "voice"},
                )

        if voice_session_key:
            for role, p_key in resolved_people_by_role:
                _add_edge(
                    "person",
                    "person",
                    p_key,
                    "participated_in",
                    "session",
                    voice_session_key,
                    0.9,
                    {"role": role, "channel": "voice"},
                )

        for dk in doc_keys:
            _add_edge("project", "raw", ev_id, "mentions_doc", "doc", dk, 0.9, {"channel": "voice"})

        has_voice_cross_signal = bool(
            eff_project_str or meeting_keys or work_items or doc_keys or resolved_people_by_role
        )
        if voice_session_key and has_voice_cross_signal:
            _add_edge(
                "project",
                "raw",
                ev_id,
                "in_session",
                "session",
                voice_session_key,
                1.0,
                voice_meta,
            )

    exec_meta: dict[str, Any] = {}
    if provider:
        exec_meta["provider"] = provider
    if exec_status:
        exec_meta["execution_status"] = exec_status
    if checkpoint:
        exec_meta["checkpoint"] = checkpoint
    if next_step:
        exec_meta["next_step"] = next_step
    if ctx.get("branch"):
        exec_meta["branch"] = str(ctx["branch"]).strip()[:120]

    if session_key:
        _add_entity("session", session_key, "executor", 1.0, "resolved", exec_meta)
        _add_edge("execution", "raw", ev_id, "executed_in", "session", session_key, 1.0, exec_meta)
        for wk in work_items:
            _add_edge("execution", "work_item", wk, "executed_in", "session", session_key, 0.95, exec_meta)

    if isinstance(ctx.get("run_id"), str) and ctx["run_id"].strip():
        run_key = normalize_session_key(f"run:{ctx['run_id'].strip()}")
        if run_key and run_key != session_key:
            _add_entity("session", run_key, "run", 1.0, "resolved", exec_meta)
            _add_edge("execution", "raw", ev_id, "executed_in", "session", run_key, 1.0, exec_meta)

    for role, p_key in resolved_people_by_role:
        if role in {"executor", "assignee", "owner"} or (role == "actor" and (session_key or exec_status)):
            _add_edge("execution", "raw", ev_id, "executed_by", "person", p_key, 0.95, {"role": role})
            if session_key:
                _add_edge("execution", "session", session_key, "executed_by", "person", p_key, 0.95, {"role": role})

    # Produced artifacts (outputs / artifacts / commits / PRs / releases)
    artifacts: list[tuple[str, dict[str, Any]]] = []
    seen_art: set[str] = set()

    def _add_artifact(art_key: str, meta: dict[str, Any] | None = None) -> None:
        clean = art_key.strip()
        if clean and clean not in seen_art:
            seen_art.add(clean)
            artifacts.append((clean[:180], meta or {}))

    for field_name in ("outputs", "artifacts"):
        raw_out = ctx.get(field_name)
        items = raw_out if isinstance(raw_out, list) else ([raw_out] if raw_out else [])
        for item in items[:20]:
            if isinstance(item, dict):
                kind_a = str(item.get("kind") or "artifact").strip().lower()
                ident = str(item.get("id") or item.get("path") or item.get("url") or item.get("title") or "").strip()
                if ident:
                    key_a = ident if ":" in ident else f"{kind_a}:{ident}"
                    _add_artifact(key_a, {k: v for k, v in item.items() if k in {"kind", "title", "url", "path"}})
            elif isinstance(item, str) and item.strip():
                s = item.strip()
                _add_artifact(s if ":" in s else f"artifact:{s}")

    ev_kind = str(event.get("kind") or "").strip().casefold()
    if ev_kind in {"commit", "pull_request", "pr", "release", "deployment", "doc_edit"}:
        for anc in anchor_list:
            if anc.startswith(("commit:", "pr:", "release:", "doc:")):
                _add_artifact(anc, {"kind": anc.split(":", 1)[0]})

    producer_kind = "session" if session_key else "raw"
    producer_id = session_key or ev_id
    for art_key, art_meta in artifacts:
        _add_entity("artifact", art_key, "produced", 1.0, "resolved", art_meta)
        _add_edge("execution", producer_kind, producer_id, "produced", "artifact", art_key, 0.95, art_meta)
        for wk in work_items:
            _add_edge("execution", "work_item", wk, "produced", "artifact", art_key, 0.92, art_meta)

    for target in _as_str_list(ctx.get("handed_off_to")):
        dk, did = _infer_target_ref(target)
        _add_edge("execution", producer_kind, producer_id, "handed_off_to", dk, did, 0.95)

    entity_rows = [
        (ev_id, etype, ekey, role, conf, state, json.dumps(meta, ensure_ascii=False, separators=(",", ":")))
        for (etype, ekey, role), (conf, state, meta) in entities_map.items()
    ]
    edge_rows = [
        (
            new_ulid("rel_"),
            dim,
            sk,
            sid,
            rel,
            dk,
            did,
            ev_id,
            eff_project_str,
            t_event,
            conf,
            json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
        )
        for (dim, sk, sid, rel, dk, did), (conf, meta) in edges_map.items()
    ]
    return entity_rows, edge_rows


def purge_relations_for_raw(conn: sqlite3.Connection, raw_ids: list[str]) -> None:
    """Immediately purge all derived relation rows referencing any of `raw_ids`."""
    if not raw_ids or not has_relations_tables(conn):
        return
    unique_ids = list(dict.fromkeys(str(rid) for rid in raw_ids if rid))
    has_refs = _has_raw_refs_table(conn)
    for start in range(0, len(unique_ids), 400):
        chunk = unique_ids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        deleted_ids = {
            str(r[0])
            for r in conn.execute(
                f"SELECT id FROM raw_events WHERE id IN ({ph}) AND deleted = 1", chunk
            ).fetchall()
        }
        live_downgraded = [rid for rid in chunk if rid not in deleted_ids]
        if live_downgraded:
            lph = ",".join("?" for _ in live_downgraded)
            # Snapshot incoming edges from other shareable rows before purging `relation_edges`
            # so a later privacy restoration can resync them via indexed lookup (zero table scan).
            incoming_pairs = [
                (str(r[0]), str(r[1]))
                for r in conn.execute(
                    f"""SELECT DISTINCT dst_id, evidence_raw_id
                        FROM relation_edges
                        WHERE dst_kind = 'raw' AND dst_id IN ({lph})
                          AND evidence_raw_id NOT IN ({ph})""",
                    [*live_downgraded, *chunk],
                ).fetchall()
            ]
            if incoming_pairs:
                if not has_refs:
                    _ensure_raw_refs_table(conn)
                    has_refs = True
                conn.executemany(
                    "INSERT OR IGNORE INTO relation_raw_refs(dst_raw_id, src_raw_id) VALUES (?, ?)",
                    incoming_pairs,
                )
        if has_refs:
            conn.execute(f"DELETE FROM relation_raw_refs WHERE src_raw_id IN ({ph})", chunk)
            if deleted_ids:
                del_list = sorted(deleted_ids)
                dph = ",".join("?" for _ in del_list)
                conn.execute(f"DELETE FROM relation_raw_refs WHERE dst_raw_id IN ({dph})", del_list)
        conn.execute(f"DELETE FROM relation_entities WHERE event_id IN ({ph})", chunk)
        conn.execute(f"DELETE FROM relation_edges WHERE evidence_raw_id IN ({ph})", chunk)
        conn.execute(
            f"DELETE FROM relation_edges WHERE (src_kind='raw' AND src_id IN ({ph})) "
            f"OR (dst_kind='raw' AND dst_id IN ({ph}))",
            [*chunk, *chunk],
        )


def _derive_voice_context_edges(
    conn: sqlite3.Connection,
    event: dict[str, Any],
    *,
    raw_id: str,
    eff_project_str: str | None,
) -> list[tuple[str, str, str, str, str, str, str, str | None, int, float, str]]:
    """Deterministically link an eligible voice segment to overlapping meetings & tight co-occurring activity.

    Emits strictly `raw -> raw` edges (`during_meeting`, `co_occurred_with`) tracked via
    `relation_raw_refs` — never copies foreign `calendar_event_id`/`meeting_id` onto the voice
    event's own entities/edges so downgrade, deletion, and expiry cascade cleanly with zero leaks.
    100% derivable from visible L0 `raw_events` (zero `local_only`, deleted, Vault, expired,
    observation-only, or mechanical tool_trace targets; never emits `execution` or `temporal` edges).
    """
    t_start = int(event.get("t_start") or 0)
    if t_start <= 0:
        return []
    t_end = max(t_start, int(event.get("t_end") or t_start))
    now = now_ms()
    extra_edges: list[tuple[str, str, str, str, str, str, str, str | None, int, float, str]] = []
    seen_edg: set[tuple[str, str, str, str, str, str]] = set()

    def _emit_edg(
        dim: str,
        sk: str,
        sid: str,
        rel_name: str,
        dk: str,
        did: str,
        conf: float,
        meta: dict[str, Any] | None = None,
    ) -> None:
        k = (dim, sk, sid, rel_name, dk, did)
        if not sid or not did or (sk == dk and sid == did) or k in seen_edg:
            return
        seen_edg.add(k)
        extra_edges.append(
            (
                new_ulid("rel_"),
                dim,
                sk,
                sid,
                rel_name,
                dk,
                did,
                raw_id,
                eff_project_str,
                t_start,
                float(conf),
                json.dumps(meta or {}, ensure_ascii=False, separators=(",", ":")),
            )
        )

    # 1. Overlapping visible calendar/meeting events (±5 min) via idx_raw_meeting_time
    #    Strictly honors `meeting_context.is_meeting_candidate_row` (excludes reminders,
    #    all-day banners, cancelled events, and declined/removed RSVPs) and `compute_time_overlap`.
    cal_scope = history_scope_sql("r", now, meeting=True)
    cal_rows = conn.execute(
        f"""SELECT r.id, r.source, r.kind, r.project, r.t_start, r.t_end, r.event_json
            FROM raw_events r
            WHERE r.deleted = 0
              AND ((r.source >= 'calendar.' AND r.source < 'calendar/')
                   OR (r.source >= 'meetings.' AND r.source < 'meetings/'))
              AND r.t_start <= ?
              AND COALESCE(r.t_end, r.t_start + 3600000) >= ?
              AND r.id != ?
              AND {cal_scope}
            ORDER BY r.t_start DESC
            LIMIT 16""",
        (t_end + 300_000, t_start - 300_000, raw_id),
    ).fetchall()
    matched_meetings = 0
    for cr in cal_rows:
        cal_id = str(cr["id"])
        cal_src = str(cr["source"] or "")
        cal_kind = str(cr["kind"] or "")
        try:
            cal_ev = json.loads(cr["event_json"] or "{}")
        except (TypeError, ValueError):
            cal_ev = {}
        cal_ctx = cal_ev.get("context") if isinstance(cal_ev, dict) and isinstance(cal_ev.get("context"), dict) else {}
        cal_start = int(cr["t_start"] or 0)
        cal_end = int(cr["t_end"] or 0)
        if not is_meeting_candidate_row(cal_src, cal_kind, cal_ctx, cal_start, cal_end):
            continue
        ov = compute_time_overlap(
            t_start,
            t_end,
            cal_start,
            cal_end,
            is_structured_meeting=cal_src.casefold().startswith("meetings."),
        )
        if ov is None:
            continue
        _emit_edg(
            "project",
            "raw",
            raw_id,
            "during_meeting",
            "raw",
            cal_id,
            float(ov.get("confidence") or 0.92),
            {"channel": "voice", "target_source": cal_src},
        )
        matched_meetings += 1
        if matched_meetings >= 3:
            break

    # 2. Tight contemporaneous visible non-voice activity (±2 min) via idx_raw_active_time_source
    nbr_scope = history_scope_sql("r", now, meeting=False)
    nbr_rows = conn.execute(
        f"""SELECT r.id, r.source, r.kind, r.project, r.curation_tier, r.t_start, r.body_text, r.event_json
            FROM raw_events r
            WHERE r.deleted = 0
              AND r.t_start BETWEEN ? AND ?
              AND r.id != ?
              AND r.source != 'voice'
              AND NOT ((r.source >= 'calendar.' AND r.source < 'calendar/')
                       OR (r.source >= 'meetings.' AND r.source < 'meetings/'))
              AND {nbr_scope}
            ORDER BY r.t_start DESC
            LIMIT 60""",
        (t_start - 120_000, t_end + 120_000, raw_id),
    ).fetchall()
    ranked_nbrs: list[tuple[int, int, str, str]] = []
    for nr in nbr_rows:
        nsrc = str(nr["source"] or "")
        nkind = str(nr["kind"] or "")
        if not nsrc or not ordinary_source(nsrc) or browser_ingest.observation_only(nsrc, nkind):
            continue
        if is_mechanical_ai_tool_record(nr):
            continue
        nproj = str(nr["project"] or "").strip().casefold() or None
        same_proj = bool(eff_project_str and nproj and nproj == eff_project_str)
        if eff_project_str and nproj and not same_proj:
            try:
                nev = json.loads(nr["event_json"] or "{}")
                nctx = nev.get("context") if isinstance(nev, dict) and isinstance(nev.get("context"), dict) else {}
            except (TypeError, ValueError):
                nctx = {}
            if not nctx.get("project_inferred"):
                continue
        nt = int(nr["t_start"] or 0)
        delta_ms = abs(nt - t_start)
        ranked_nbrs.append((0 if same_proj else 1, delta_ms, str(nr["id"]), nsrc))

    ranked_nbrs.sort(key=lambda item: (item[0], item[1], item[2]))
    used_sources: set[str] = set()
    picked = 0
    for proj_rank, delta_ms, nbr_id, nbr_src in ranked_nbrs:
        if nbr_src in used_sources:
            continue
        used_sources.add(nbr_src)
        conf = 0.85 if proj_rank == 0 else 0.75
        _emit_edg(
            "project",
            "raw",
            raw_id,
            "co_occurred_with",
            "raw",
            nbr_id,
            conf,
            {"channel": "voice", "target_source": nbr_src, "delta_ms": delta_ms},
        )
        picked += 1
        if picked >= 3:
            break

    return extra_edges


def sync_relations_for_raw(
    conn: sqlite3.Connection,
    event: dict[str, Any],
    registry: EntityRegistry,
    *,
    project: str | None = None,
    anchors: list[str] | None = None,
    privacy_tier: str,
    deleted: bool = False,
    observation: bool = False,
    full_body: str | None = None,
    remirror_curated: bool = True,
) -> tuple[int, int]:
    """Synchronize derived cross-channel relations for a single raw event (fail-closed on `local_only`)."""
    raw_id = str(event.get("id") or "").strip()
    if not raw_id or not has_relations_tables(conn):
        return 0, 0
    has_refs = _has_raw_refs_table(conn)
    conn.execute("DELETE FROM relation_entities WHERE event_id=?", (raw_id,))
    conn.execute("DELETE FROM relation_edges WHERE evidence_raw_id=?", (raw_id,))
    if has_refs:
        conn.execute("DELETE FROM relation_raw_refs WHERE src_raw_id=?", (raw_id,))
    source = str(event.get("source") or "")
    kind = str(event.get("kind") or "")
    if (
        deleted
        or observation
        or privacy_tier == "local_only"
        or not ordinary_source(source)
        or browser_ingest.observation_only(source, kind)
        or is_mechanical_ai_tool_record(event)
        or (
            full_body is not None
            and source.casefold() == "ai_chat"
            and is_mechanical_ai_tool_record(
                {
                    "source": source,
                    "kind": kind,
                    "curation_tier": event.get("curation_tier"),
                    "context": event.get("context"),
                    "body_text": full_body,
                }
            )
        )
    ):
        return 0, 0

    is_voice = source.casefold() == "voice"
    if is_voice:
        content_dict = event.get("content") if isinstance(event.get("content"), dict) else {}
        voice_body = (
            full_body
            if full_body is not None
            else str(content_dict.get("text") or content_dict.get("summary") or "")
        )
        voice_row_check = {
            "event_json": json.dumps(event, ensure_ascii=False),
            "body_text": voice_body,
            "privacy_tier": privacy_tier,
        }
        if not is_voice_recall_eligible(voice_row_check, blobs=blob_store_for_conn(conn)):
            return 0, 0

    entity_rows, edge_rows = extract_event_relations(
        event,
        registry,
        project=project,
        anchors=anchors,
        full_body=full_body,
    )
    if is_voice:
        ctx_v = event.get("context") if isinstance(event.get("context"), dict) else {}
        eff_p = project if (project is not None and str(project).strip()) else (event.get("project") or ctx_v.get("project"))
        eff_p_str = str(eff_p).strip().lower() if eff_p else None
        v_edges = _derive_voice_context_edges(
            conn,
            event,
            raw_id=raw_id,
            eff_project_str=eff_p_str,
        )
        if v_edges:
            seen_gk = {(r[1], r[2], r[3], r[4], r[5], r[6]) for r in edge_rows}
            for vg in v_edges:
                if (vg[1], vg[2], vg[3], vg[4], vg[5], vg[6]) not in seen_gk:
                    seen_gk.add((vg[1], vg[2], vg[3], vg[4], vg[5], vg[6]))
                    edge_rows.append(vg)

    if entity_rows:
        conn.executemany(
            """INSERT OR REPLACE INTO relation_entities
               (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            entity_rows,
        )
    if edge_rows:
        conn.executemany(
            """INSERT OR REPLACE INTO relation_edges
               (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                evidence_raw_id, project, t_event, confidence, metadata_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            edge_rows,
        )
        raw_ref_pairs = sorted(
            {(str(er[6]), raw_id) for er in edge_rows if er[5] == "raw" and er[6] and er[6] != raw_id}
        )
        if raw_ref_pairs:
            if not has_refs:
                _ensure_raw_refs_table(conn)
                has_refs = True
            conn.executemany(
                "INSERT OR IGNORE INTO relation_raw_refs(dst_raw_id, src_raw_id) VALUES (?, ?)",
                raw_ref_pairs,
            )
    if remirror_curated:
        for lr in conn.execute(
            """SELECT src_id, dst_id, relation, confidence, evidence, method
               FROM links
               WHERE (src_id = ? OR dst_id = ?)
                 AND ((method NOT GLOB 'deterministic_*' AND method != 'producer_explicit@v1')
                      OR method='deterministic_workflow@v2')""",
            (raw_id, raw_id),
        ).fetchall():
            sync_curated_link_edge(
                conn,
                src_id=str(lr["src_id"]),
                dst_id=str(lr["dst_id"]),
                relation=str(lr["relation"]),
                confidence=float(lr["confidence"] or 1.0),
                evidence=str(lr["evidence"] or ""),
                method=str(lr["method"]),
            )
    return len(entity_rows), len(edge_rows)


def resync_incoming_relations_for_raw(
    conn: sqlite3.Connection,
    target_raw_id: str,
    registry: EntityRegistry,
    *,
    blobs: Any = None,
) -> int:
    """Re-derive incoming event/curated edges referencing `target_raw_id` after a privacy restoration."""
    if not target_raw_id or not has_relations_tables(conn):
        return 0
    if _has_raw_refs_table(conn):
        rows = conn.execute(
            """SELECT id, source, kind, project, privacy_tier, curation_tier,
                      body_text, body_blob_sha256, event_json
               FROM raw_events
               WHERE id != ?
                 AND deleted = 0
                 AND +privacy_tier IN ('shareable', 'redacted')
                 AND source != 'vault' COLLATE NOCASE
                 AND source NOT LIKE 'vault.%'
                 AND id IN (
                     SELECT src_id FROM links WHERE dst_id = ?
                     UNION
                     SELECT src_raw_id FROM relation_raw_refs WHERE dst_raw_id = ?
                     UNION
                     SELECT evidence_raw_id FROM relation_edges WHERE dst_kind = 'raw' AND dst_id = ?
                 )""",
            (target_raw_id, target_raw_id, target_raw_id, target_raw_id),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT id, source, kind, project, privacy_tier, curation_tier,
                      body_text, body_blob_sha256, event_json
               FROM raw_events
               WHERE id != ?
                 AND deleted = 0
                 AND +privacy_tier IN ('shareable', 'redacted')
                 AND source != 'vault' COLLATE NOCASE
                 AND source NOT LIKE 'vault.%'
                 AND id IN (
                     SELECT src_id FROM links WHERE dst_id = ?
                     UNION
                     SELECT evidence_raw_id FROM relation_edges WHERE dst_kind = 'raw' AND dst_id = ?
                 )""",
            (target_raw_id, target_raw_id, target_raw_id),
        ).fetchall()
    updated = 0
    for row in rows:
        if (
            browser_ingest.observation_only(str(row["source"]), str(row["kind"]))
            or is_mechanical_ai_tool_record(row)
        ):
            continue
        try:
            ev_obj = json.loads(row["event_json"] or "{}")
        except ValueError:
            continue
        if not isinstance(ev_obj, dict):
            continue
        ev_obj["id"] = row["id"]
        ev_obj["project"] = row["project"]
        if is_mechanical_ai_tool_record(ev_obj):
            continue
        anchors = [
            str(r[0])
            for r in conn.execute(
                "SELECT anchor FROM event_anchors WHERE event_id=?", (row["id"],)
            ).fetchall()
        ]
        full_body = str(row["body_text"] or "")
        if blobs is not None and row["body_blob_sha256"] and blobs.has_blob(str(row["body_blob_sha256"])):
            full_body = str(blobs.get_text(str(row["body_blob_sha256"]))["text"])
        sync_relations_for_raw(
            conn,
            ev_obj,
            registry,
            project=row["project"],
            anchors=anchors,
            privacy_tier=str(row["privacy_tier"]),
            deleted=False,
            observation=False,
            full_body=full_body,
            remirror_curated=True,
        )
        updated += 1
    return updated


def sync_curated_link_edge(
    conn: sqlite3.Connection,
    *,
    src_id: str,
    dst_id: str,
    relation: str,
    confidence: float,
    evidence: str,
    method: str = "curated",
) -> None:
    """Mirror supported links into relation_edges only while both endpoints are visible."""
    if not has_relations_tables(conn):
        return
    rel = str(relation or "").strip().casefold()
    dims: list[str] = []
    if rel in TEMPORAL_RELATIONS:
        dims.append("temporal")
    if rel in CAUSAL_RELATIONS:
        dims.append("causal")
    if rel in EXECUTION_RELATIONS:
        dims.append("execution")
    if not dims:
        return
    rows = conn.execute(
        """SELECT id, source, project, t_start, privacy_tier, deleted
           FROM raw_events WHERE id IN (?, ?)""",
        (src_id, dst_id),
    ).fetchall()
    by_id = {str(r["id"]): r for r in rows}
    src_row = by_id.get(src_id)
    dst_row = by_id.get(dst_id)
    if src_row is None or dst_row is None:
        return
    for r in (src_row, dst_row):
        if int(r["deleted"] or 0) != 0 or r["privacy_tier"] == "local_only" or not ordinary_source(r["source"]):
            return
    meta_json = json.dumps(
        {"evidence": str(evidence or "")[:160], "curated": not method.startswith("deterministic_"),
         "method": method},
        ensure_ascii=False,
    )
    for dim in dims:
        conn.execute(
            """INSERT OR REPLACE INTO relation_edges
               (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                evidence_raw_id, project, t_event, confidence, metadata_json)
               VALUES (?, ?, 'raw', ?, ?, 'raw', ?, ?, ?, ?, ?, ?)""",
            (
                new_ulid("rel_"),
                dim,
                src_id,
                rel,
                dst_id,
                src_id,
                src_row["project"],
                int(src_row["t_start"] or 0),
                float(confidence),
                meta_json,
            ),
        )


def rebuild_all_relations(
    conn: sqlite3.Connection,
    registry: EntityRegistry,
    *,
    blobs: Any = None,
) -> dict[str, int]:
    """Wipe and deterministically rebuild `relation_entities` & `relation_edges` from active visible L0 rows."""
    ensure_relations_schema(conn)
    conn.execute("DELETE FROM relation_entities")
    conn.execute("DELETE FROM relation_edges")
    if _has_raw_refs_table(conn):
        conn.execute("DELETE FROM relation_raw_refs")

    events_indexed = 0
    entities_created = 0
    edges_created = 0
    rows = conn.execute(
        """SELECT id, source, kind, project, privacy_tier, curation_tier,
                  body_text, body_blob_sha256, event_json
           FROM raw_events
           WHERE deleted = 0
             AND +privacy_tier IN ('shareable', 'redacted')
             AND source != 'vault' COLLATE NOCASE
             AND source NOT LIKE 'vault.%'
           ORDER BY rowid ASC"""
    ).fetchall()
    for row in rows:
        if (
            browser_ingest.observation_only(str(row["source"]), str(row["kind"]))
            or is_mechanical_ai_tool_record(row)
        ):
            continue
        try:
            ev_obj = json.loads(row["event_json"] or "{}")
        except ValueError:
            continue
        if not isinstance(ev_obj, dict):
            continue
        ev_obj["id"] = row["id"]
        ev_obj["project"] = row["project"]
        if is_mechanical_ai_tool_record(ev_obj):
            continue
        anchors = [
            str(r[0])
            for r in conn.execute(
                "SELECT anchor FROM event_anchors WHERE event_id=?", (row["id"],)
            ).fetchall()
        ]
        full_body = str(row["body_text"] or "")
        if blobs is not None and row["body_blob_sha256"] and blobs.has_blob(str(row["body_blob_sha256"])):
            full_body = str(blobs.get_text(str(row["body_blob_sha256"]))["text"])
        ent_n, edge_n = sync_relations_for_raw(
            conn,
            ev_obj,
            registry,
            project=row["project"],
            anchors=anchors,
            privacy_tier=str(row["privacy_tier"]),
            deleted=False,
            observation=False,
            full_body=full_body,
            remirror_curated=False,
        )
        events_indexed += 1
        entities_created += ent_n
        edges_created += edge_n

    # Re-mirror curated links in the `links` table
    curated_links = conn.execute(
        """SELECT src_id, dst_id, relation, confidence, evidence, method
           FROM links
           WHERE (method NOT GLOB 'deterministic_*' AND method != 'producer_explicit@v1')
              OR method='deterministic_workflow@v2'"""
    ).fetchall()
    for lr in curated_links:
        sync_curated_link_edge(
            conn,
            src_id=str(lr["src_id"]),
            dst_id=str(lr["dst_id"]),
            relation=str(lr["relation"]),
            confidence=float(lr["confidence"] or 1.0),
            evidence=str(lr["evidence"] or ""),
            method=str(lr["method"]),
        )

    total_edges = int(conn.execute("SELECT COUNT(*) FROM relation_edges").fetchone()[0] or 0)
    max_rowid = int(conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()[0] or 0)
    conn.execute(
        """INSERT INTO relation_backfill_state
           (id, cursor_rowid, high_water_rowid, completed, processed_total, updated_at)
           VALUES (1, 0, ?, 1, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               cursor_rowid = excluded.cursor_rowid,
               high_water_rowid = excluded.high_water_rowid,
               completed = excluded.completed,
               processed_total = excluded.processed_total,
               updated_at = excluded.updated_at""",
        (max_rowid, events_indexed, now_ms()),
    )
    return {
        "events_indexed": events_indexed,
        "entities_created": entities_created,
        "edges_created": total_edges,
    }


_monotonic = time.monotonic


def _expired_prunable_raw_sql(alias: str, at_ms: int) -> str:
    """Active rows whose TTL expired and are NOT preserved by `history_scope_sql(..., meeting=True)`.

    Matches `idx_raw_valid_until (valid_until) WHERE deleted = 0 AND valid_until IS NOT NULL`
    so expired-relation pruning never full-scans `raw_events`.
    """
    p = f"{alias}." if alias else ""
    ttl = f"{p}valid_until"
    kind, source = f"{p}kind", f"{p}source"
    published = (
        f"({source} LIKE 'dev.%' AND {kind} IN ('deployment','release_tag','release') "
        f"AND {ttl}>={p}t_start AND {ttl}<={p}t_observed "
        f"AND json_extract({p}event_json,'$.context.work_lifecycle') "
        "IN ('released','deployed','deployed_preview'))"
    )
    scheduled = (
        f"({source} LIKE 'calendar.%' AND {kind}='calendar_event' "
        f"AND {ttl}>={p}t_end AND {p}t_end<={int(at_ms)})"
    )
    return (
        f"{p}deleted = 0 AND {ttl} IS NOT NULL AND {ttl} <= {int(at_ms)} "
        f"AND NOT COALESCE({published}, 0) AND NOT COALESCE({scheduled}, 0)"
    )


def _find_expired_relation_ids(
    conn: sqlite3.Connection,
    at_ms: int,
    limit: int,
) -> list[str]:
    eff_limit = max(0, min(int(limit), 2000))
    if eff_limit == 0 or not has_relations_tables(conn):
        return []
    exp_sql = _expired_prunable_raw_sql("r", at_ms)
    return [
        str(r[0])
        for r in conn.execute(
            f"""SELECT r.id
                FROM raw_events r
                WHERE {exp_sql}
                  AND (EXISTS (SELECT 1 FROM relation_entities re WHERE re.event_id = r.id)
                       OR EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.evidence_raw_id = r.id)
                       OR EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.src_kind = 'raw' AND rg.src_id = r.id)
                       OR EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.dst_kind = 'raw' AND rg.dst_id = r.id))
                LIMIT ?""",
            (eff_limit,),
        ).fetchall()
    ]


def prune_expired_relations(
    conn: sqlite3.Connection,
    *,
    at_ms: int | None = None,
    limit: int = 200,
) -> dict[str, int]:
    """Prune a bounded batch of derived relation rows whose backing raw events expired past `valid_until`."""
    if not has_relations_tables(conn):
        return {"raw_events_pruned": 0, "entities_deleted": 0, "edges_deleted": 0}
    now = now_ms() if at_ms is None else int(at_ms)
    expired_ids = _find_expired_relation_ids(conn, now, limit)
    if not expired_ids:
        return {"raw_events_pruned": 0, "entities_deleted": 0, "edges_deleted": 0}
    entities_deleted = 0
    edges_deleted = 0
    for start in range(0, len(expired_ids), 400):
        chunk = expired_ids[start : start + 400]
        ph = ",".join("?" for _ in chunk)
        entities_deleted += int(
            conn.execute(
                f"SELECT COUNT(*) FROM relation_entities WHERE event_id IN ({ph})",
                chunk,
            ).fetchone()[0]
            or 0
        )
        edges_deleted += int(
            conn.execute(
                f"""SELECT COUNT(*) FROM relation_edges
                    WHERE evidence_raw_id IN ({ph})
                       OR (src_kind = 'raw' AND src_id IN ({ph}))
                       OR (dst_kind = 'raw' AND dst_id IN ({ph}))""",
                [*chunk, *chunk, *chunk],
            ).fetchone()[0]
            or 0
        )
    purge_relations_for_raw(conn, expired_ids)
    return {
        "raw_events_pruned": len(expired_ids),
        "entities_deleted": entities_deleted,
        "edges_deleted": edges_deleted,
    }


def backfill_relations_incremental(
    store: HubStore,
    *,
    limit: int = 200,
    time_budget_s: float = 1.0,
    shareable_only: bool = False,
    reset: bool = False,
) -> dict[str, Any]:
    """Safely backfill `relation_entities` & `relation_edges` incrementally with watermark tracking.

    Scans recent eligible `raw_events` backward first (newest -> oldest) until the historical
    backlog completes, then performs forward catch-up only for `rowid > high_water_rowid`.
    Strictly respects `evidence_visibility`, `rm_voice_allowed`, `valid_until`, `local_only`,
    deleted rows, Vault exclusion, blob verification, read-only stores, and `time_budget_s`.
    """
    started = _monotonic()
    eff_limit = max(0, min(int(limit), 5000))
    eff_budget = max(0.0, float(time_budget_s))

    def _result(
        *,
        ok: bool = True,
        skipped: str | None = None,
        processed: int = 0,
        skipped_ineligible: int = 0,
        entities_created: int = 0,
        edges_created: int = 0,
        completed: bool = False,
        budget_exhausted: bool = False,
        cursor_rowid: int | None = None,
        high_water_rowid: int = 0,
        expired_pruned: int = 0,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": ok,
            "processed": processed,
            "skipped_ineligible": skipped_ineligible,
            "entities_created": entities_created,
            "edges_created": edges_created,
            "expired_pruned": expired_pruned,
            "completed": completed,
            "budget_exhausted": budget_exhausted,
            "cursor_rowid": cursor_rowid,
            "high_water_rowid": high_water_rowid,
            "elapsed_ms": round((_monotonic() - started) * 1000.0, 2),
        }
        if skipped is not None:
            out["skipped"] = skipped
        return out

    if getattr(store, "read_only", False):
        return _result(ok=False, skipped="read_only")
    if eff_limit == 0:
        return _result(ok=True, skipped="zero_limit")
    if eff_budget <= 0.0:
        return _result(ok=True, budget_exhausted=True)

    deadline = started + eff_budget
    now = now_ms()

    # Fast read-only check: avoid acquiring any write lock when tables exist and state can be read cleanly.
    st_row: sqlite3.Row | None = None
    current_max_rowid = 0
    schema_ready = False
    fast_completed_prune = False
    if not reset:
        try:
            with store._tx(False) as rconn:
                if has_relations_tables(rconn) and _has_backfill_state_table(rconn):
                    schema_ready = True
                    st_row = rconn.execute(
                        "SELECT cursor_rowid, high_water_rowid, completed, processed_total "
                        "FROM relation_backfill_state WHERE id = 1"
                    ).fetchone()
                    current_max_rowid = int(
                        rconn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()[0] or 0
                    )
                    if (
                        st_row is not None
                        and int(st_row["completed"] or 0) == 1
                        and current_max_rowid <= int(st_row["high_water_rowid"] or 0)
                    ):
                        if not _find_expired_relation_ids(rconn, now, 1):
                            return _result(
                                ok=True,
                                completed=True,
                                cursor_rowid=st_row["cursor_rowid"],
                                high_water_rowid=int(st_row["high_water_rowid"] or 0),
                            )
                        fast_completed_prune = True
        except sqlite3.OperationalError:
            return _result(ok=False, skipped="locked")

    if fast_completed_prune and st_row is not None:
        pruned_count = 0
        try:
            with store._tx(True) as wconn:
                pruned_count = prune_expired_relations(
                    wconn,
                    at_ms=now_ms(),
                    limit=min(eff_limit, 200),
                )["raw_events_pruned"]
        except sqlite3.OperationalError:
            pruned_count = 0
        return _result(
            ok=True,
            completed=True,
            cursor_rowid=st_row["cursor_rowid"],
            high_water_rowid=int(st_row["high_water_rowid"] or 0),
            expired_pruned=pruned_count,
        )

    if reset or not schema_ready:
        try:
            with store._tx(True) as wconn:
                ensure_relations_schema(wconn)
                if reset:
                    wconn.execute("DELETE FROM relation_backfill_state")
                st_row = wconn.execute(
                    "SELECT cursor_rowid, high_water_rowid, completed, processed_total "
                    "FROM relation_backfill_state WHERE id = 1"
                ).fetchone()
                current_max_rowid = int(
                    wconn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()[0] or 0
                )
        except sqlite3.OperationalError:
            return _result(ok=False, skipped="locked")

    cursor_rowid: int | None = (
        int(st_row["cursor_rowid"]) if (st_row is not None and st_row["cursor_rowid"] is not None) else None
    )
    high_water_rowid = int(st_row["high_water_rowid"] or 0) if st_row is not None else 0
    completed = bool(st_row is not None and int(st_row["completed"] or 0) == 1)
    processed_total = int(st_row["processed_total"] or 0) if st_row is not None else 0

    # Snapshot candidate rows in a short read transaction using the INTEGER PRIMARY KEY (rowid) B-tree
    # (`NOT INDEXED` suppresses `idx_raw_privacy_time` + temp B-tree full-table sorts on large DBs).
    try:
        with store._tx(False) as rconn:
            has_blob = has_raw_blob_col(rconn)
            blob_col = ", r.body_blob_sha256" if has_blob else ""
            vis_sql = _visible_raw_sql("r", now, agent=True, has_blob_col=has_blob)
            share_sql = " AND +r.privacy_tier = 'shareable'" if shareable_only else ""
            unindexed_sql = (
                ""
                if reset
                else (
                    " AND NOT EXISTS (SELECT 1 FROM relation_entities re WHERE re.event_id = r.id)"
                    " AND NOT EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.evidence_raw_id = r.id)"
                )
            )
            if not completed:
                mode = "backward"
                if cursor_rowid is None:
                    cand_rows = rconn.execute(
                        f"""SELECT r.rowid AS _rid, r.id, r.source, r.kind, r.project,
                                   r.privacy_tier, r.curation_tier, r.revision, r.updated_at,
                                   r.body_text{blob_col}, r.event_json
                            FROM raw_events r NOT INDEXED
                            WHERE {vis_sql}{share_sql}{unindexed_sql}
                            ORDER BY r.rowid DESC
                            LIMIT ?""",
                        (eff_limit + 1,),
                    ).fetchall()
                else:
                    cand_rows = rconn.execute(
                        f"""SELECT r.rowid AS _rid, r.id, r.source, r.kind, r.project,
                                   r.privacy_tier, r.curation_tier, r.revision, r.updated_at,
                                   r.body_text{blob_col}, r.event_json
                            FROM raw_events r NOT INDEXED
                            WHERE r.rowid < ? AND {vis_sql}{share_sql}{unindexed_sql}
                            ORDER BY r.rowid DESC
                            LIMIT ?""",
                        (cursor_rowid, eff_limit + 1),
                    ).fetchall()
            else:
                mode = "forward"
                cand_rows = rconn.execute(
                    f"""SELECT r.rowid AS _rid, r.id, r.source, r.kind, r.project,
                               r.privacy_tier, r.curation_tier, r.revision, r.updated_at,
                               r.body_text{blob_col}, r.event_json
                        FROM raw_events r NOT INDEXED
                        WHERE r.rowid > ? AND {vis_sql}{share_sql}{unindexed_sql}
                        ORDER BY r.rowid ASC
                        LIMIT ?""",
                    (high_water_rowid, eff_limit + 1),
                ).fetchall()
    except sqlite3.OperationalError:
        return _result(
            ok=False,
            skipped="locked",
            completed=completed,
            cursor_rowid=cursor_rowid,
            high_water_rowid=high_water_rowid,
        )

    has_more = len(cand_rows) > eff_limit
    batch_rows = cand_rows[:eff_limit]

    if not batch_rows:
        new_cursor = 0 if mode == "backward" else cursor_rowid
        new_high = max(high_water_rowid, current_max_rowid)
        new_completed = True
        try:
            with store._tx(True) as wconn:
                wconn.execute(
                    """INSERT INTO relation_backfill_state
                       (id, cursor_rowid, high_water_rowid, completed, processed_total, updated_at)
                       VALUES (1, ?, ?, 1, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                           cursor_rowid = excluded.cursor_rowid,
                           high_water_rowid = excluded.high_water_rowid,
                           completed = excluded.completed,
                           processed_total = excluded.processed_total,
                           updated_at = excluded.updated_at""",
                    (new_cursor, new_high, processed_total, now_ms()),
                )
        except sqlite3.OperationalError:
            return _result(ok=False, skipped="locked", cursor_rowid=cursor_rowid, high_water_rowid=high_water_rowid)
        return _result(
            ok=True,
            completed=new_completed,
            cursor_rowid=new_cursor,
            high_water_rowid=new_high,
        )

    processed = 0
    skipped_ineligible = 0
    entities_created = 0
    edges_created = 0
    budget_exhausted = False
    last_rowid: int | None = None
    max_batch_rowid = high_water_rowid
    chunk_size = 25

    blobs = getattr(store, "blobs", None)

    for start_idx in range(0, len(batch_rows), chunk_size):
        if start_idx > 0 and _monotonic() >= deadline:
            budget_exhausted = True
            break
        chunk = batch_rows[start_idx : start_idx + chunk_size]
        chunk_advanced = False
        try:
            with store._tx(True) as wconn:
                # Re-verify current row visibility, privacy_tier, valid_until, revision,
                # and curation_tier atomically inside the write txn so concurrent deletes,
                # downgrades to local_only, expirations, or edits never resurrect.
                write_now = now_ms()
                write_vis_sql = _visible_raw_sql(
                    "r",
                    write_now,
                    agent=True,
                    has_blob_col=has_blob,
                    shareable_only=shareable_only,
                )
                chunk_ids = [str(r["id"]) for r in chunk]
                live_by_id = {
                    str(lr["id"]): lr
                    for lr in wconn.execute(
                        f"""SELECT r.id, r.deleted, r.privacy_tier, r.valid_until,
                                   r.revision, r.updated_at, r.curation_tier, r.project
                            FROM json_each(?) x
                            CROSS JOIN raw_events r ON r.id = x.value
                            WHERE {write_vis_sql}""",
                        (json.dumps(chunk_ids),),
                    ).fetchall()
                }
                for row in chunk:
                    if _monotonic() >= deadline:
                        budget_exhausted = True
                        break
                    rid_int = int(row["_rid"])
                    live = live_by_id.get(str(row["id"]))
                    if (
                        live is None
                        or int(live["deleted"] or 0) != 0
                        or str(live["privacy_tier"] or "") != str(row["privacy_tier"] or "")
                        or int(live["revision"] or 0) != int(row["revision"] or 0)
                        or int(live["updated_at"] or 0) != int(row["updated_at"] or 0)
                        or str(live["curation_tier"] or "") != str(row["curation_tier"] or "")
                        or live["project"] != row["project"]
                    ):
                        skipped_ineligible += 1
                        last_rowid = rid_int
                        max_batch_rowid = max(max_batch_rowid, rid_int)
                        chunk_advanced = True
                        continue
                    source = str(row["source"] or "")
                    kind = str(row["kind"] or "")
                    tier = str(live["privacy_tier"] or "")
                    if (
                        tier == "local_only"
                        or (shareable_only and tier != "shareable")
                        or not ordinary_source(source)
                        or browser_ingest.observation_only(source, kind)
                        or is_mechanical_ai_tool_record(row)
                    ):
                        skipped_ineligible += 1
                        last_rowid = rid_int
                        max_batch_rowid = max(max_batch_rowid, rid_int)
                        chunk_advanced = True
                        continue
                    try:
                        ev_obj = json.loads(row["event_json"] or "{}")
                    except (TypeError, ValueError):
                        skipped_ineligible += 1
                        last_rowid = rid_int
                        max_batch_rowid = max(max_batch_rowid, rid_int)
                        chunk_advanced = True
                        continue
                    if not isinstance(ev_obj, dict) or is_mechanical_ai_tool_record(ev_obj):
                        skipped_ineligible += 1
                        last_rowid = rid_int
                        max_batch_rowid = max(max_batch_rowid, rid_int)
                        chunk_advanced = True
                        continue
                    ev_obj["id"] = row["id"]
                    ev_obj["project"] = row["project"]
                    full_body = str(row["body_text"] or "")
                    blob_sha = str(row["body_blob_sha256"] or "").strip() if has_blob else ""
                    if blob_sha and blobs is not None:
                        verified_body = blobs.verify_blob_text(blob_sha)
                        if verified_body is None:
                            skipped_ineligible += 1
                            last_rowid = rid_int
                            max_batch_rowid = max(max_batch_rowid, rid_int)
                            chunk_advanced = True
                            continue
                        full_body = verified_body
                    anchors = [
                        str(a[0])
                        for a in wconn.execute(
                            "SELECT anchor FROM event_anchors WHERE event_id = ?", (row["id"],)
                        ).fetchall()
                    ]
                    ent_n, edge_n = sync_relations_for_raw(
                        wconn,
                        ev_obj,
                        store.entity_registry,
                        project=row["project"],
                        anchors=anchors,
                        privacy_tier=tier,
                        deleted=False,
                        observation=False,
                        full_body=full_body,
                        remirror_curated=True,
                    )
                    processed += 1
                    entities_created += ent_n
                    edges_created += edge_n
                    last_rowid = rid_int
                    max_batch_rowid = max(max_batch_rowid, rid_int)
                    chunk_advanced = True

                if not chunk_advanced:
                    continue

                # Persist exact chunk watermark inside the same transaction.
                chunk_finished_all = (
                    not budget_exhausted
                    and (start_idx + len(chunk)) >= len(batch_rows)
                    and not has_more
                )
                if mode == "backward":
                    if chunk_finished_all:
                        next_cursor: int | None = 0
                        next_completed = True
                        next_high = max(high_water_rowid, current_max_rowid, max_batch_rowid)
                    else:
                        next_cursor = last_rowid if last_rowid is not None else cursor_rowid
                        next_completed = False
                        next_high = max(high_water_rowid, current_max_rowid, max_batch_rowid)
                else:
                    next_cursor = cursor_rowid
                    next_completed = True
                    next_high = (
                        max(high_water_rowid, current_max_rowid, max_batch_rowid)
                        if chunk_finished_all
                        else max(high_water_rowid, last_rowid or 0)
                    )
                wconn.execute(
                    """INSERT INTO relation_backfill_state
                       (id, cursor_rowid, high_water_rowid, completed, processed_total, updated_at)
                       VALUES (1, ?, ?, ?, ?, ?)
                       ON CONFLICT(id) DO UPDATE SET
                           cursor_rowid = excluded.cursor_rowid,
                           high_water_rowid = excluded.high_water_rowid,
                           completed = excluded.completed,
                           processed_total = excluded.processed_total,
                           updated_at = excluded.updated_at""",
                    (
                        next_cursor,
                        next_high,
                        1 if next_completed else 0,
                        processed_total + processed,
                        now_ms(),
                    ),
                )
                cursor_rowid = next_cursor
                high_water_rowid = next_high
                completed = next_completed
        except sqlite3.OperationalError:
            return _result(
                ok=False,
                skipped="locked",
                processed=processed,
                skipped_ineligible=skipped_ineligible,
                entities_created=entities_created,
                edges_created=edges_created,
                completed=completed,
                budget_exhausted=budget_exhausted,
                cursor_rowid=cursor_rowid,
                high_water_rowid=high_water_rowid,
            )
        if budget_exhausted:
            break

    expired_pruned = 0
    if not budget_exhausted and _monotonic() < deadline:
        try:
            with store._tx(False) as rconn:
                needs_prune = bool(_find_expired_relation_ids(rconn, now, 1))
            if needs_prune and _monotonic() < deadline:
                with store._tx(True) as wconn:
                    expired_pruned = prune_expired_relations(
                        wconn,
                        at_ms=now_ms(),
                        limit=min(eff_limit, 200),
                    )["raw_events_pruned"]
        except sqlite3.OperationalError:
            expired_pruned = 0

    return _result(
        ok=True,
        processed=processed,
        skipped_ineligible=skipped_ineligible,
        entities_created=entities_created,
        edges_created=edges_created,
        expired_pruned=expired_pruned,
        completed=completed,
        budget_exhausted=budget_exhausted,
        cursor_rowid=cursor_rowid,
        high_water_rowid=high_water_rowid,
    )


# ----------------------------------------------------------------------
# Live Privacy-Gated Query Engine
# ----------------------------------------------------------------------
def history_scope_sql(alias: str, at_ms: int, *, meeting: bool = False) -> str:
    """A terminal deployment leaves the live queue at publication.

    Keep that historical observation in its timeline. A past calendar event
    can only be reached as an explicit meeting neighbor, never as live work.
    Expiry on all other inputs is binding even for relation traversals.
    """
    scope = raw_scope_sql(alias)
    p = f"{alias}." if alias else ""
    ttl = f"{p}valid_until"
    kind, source = f"{p}kind", f"{p}source"
    published = (
        f"({source} LIKE 'dev.%' AND {kind} IN ('deployment','release_tag','release') "
        f"AND {ttl}>={p}t_start AND {ttl}<={p}t_observed "
        f"AND json_extract({p}event_json,'$.context.work_lifecycle') "
        "IN ('released','deployed','deployed_preview'))"
    )
    scheduled = (
        f" OR ({source} LIKE 'calendar.%' AND {kind}='calendar_event' "
        f"AND {ttl}>={p}t_end AND {p}t_end<={int(at_ms)})"
        if meeting else ""
    )
    return f"{scope} AND ({ttl} IS NULL OR {ttl}>{int(at_ms)} OR {published}{scheduled})"


def _visible_raw_sql(
    alias: str,
    at_ms: int,
    *,
    agent: bool,
    has_blob_col: bool = False,
    shareable_only: bool = False,
    exclude_inferred_for_project: bool = False,
    exclude_needs_review: bool = False,
) -> str:
    p = f"{alias}." if alias else ""
    if not agent:
        return f"{p}deleted = 0"
    voice_call = (
        f"rm_voice_allowed({p}event_json, {p}body_text, {p}privacy_tier, {p}body_blob_sha256)"
        if has_blob_col
        else f"rm_voice_allowed({p}event_json, {p}body_text, {p}privacy_tier)"
    )
    clauses = [
        f"{p}deleted = 0",
        history_scope_sql(alias, at_ms),
        f"({p}source != 'voice' OR {voice_call} >= 1)",
    ]
    if shareable_only:
        # Unary `+` matches `raw_scope_sql` and prevents SQLite from flipping onto
        # `idx_raw_privacy_time(privacy_tier, deleted, t_start DESC)` over project/time indexes.
        clauses.append(f"+{p}privacy_tier = 'shareable'")
    if exclude_needs_review:
        clauses.append(
            f"(json_valid({p}event_json) AND json_type({p}event_json, '$.context') = 'object' "
            f"AND COALESCE(json_extract({p}event_json, '$.context.needs_review'), 0) = 0)"
        )
    if exclude_inferred_for_project:
        clauses.append(
            f"(json_valid({p}event_json) "
            f"AND COALESCE(json_extract({p}event_json, '$.context.project_inferred'), 0) = 0)"
        )
    return " AND ".join(clauses)


def _fetch_visible_raw_map(
    conn: sqlite3.Connection,
    raw_ids: set[str],
    *,
    at_ms: int,
    agent: bool,
    blobs: Any = None,
    shareable_only: bool = False,
    exclude_inferred_project: bool = False,
    resolved_project: str | None = None,
    exclude_needs_review: bool = False,
    verify_blobs: bool = False,
) -> dict[str, sqlite3.Row]:
    if not raw_ids:
        return {}
    has_blob = has_raw_blob_col(conn)
    strict_proj = bool(exclude_inferred_project and resolved_project)
    scope_sql = _visible_raw_sql(
        "r",
        at_ms,
        agent=agent,
        has_blob_col=has_blob,
        shareable_only=shareable_only,
        exclude_inferred_for_project=strict_proj,
        exclude_needs_review=exclude_needs_review,
    )
    blob_col = ", r.body_blob_sha256" if has_blob else ""
    out: dict[str, sqlite3.Row] = {}
    ordered = sorted(raw_ids)
    for start in range(0, len(ordered), 300):
        chunk = ordered[start : start + 300]
        rows = conn.execute(
            f"""SELECT r.id, r.source, r.kind, r.actor, r.project, r.episode_id,
                       r.t_start, r.t_end, r.valid_until, r.privacy_tier,
                       r.title, r.body_text{blob_col}, r.locator, r.event_json
                FROM json_each(?) AS ids
                CROSS JOIN raw_events AS r ON r.id = ids.value
                WHERE {scope_sql}""",
            (json.dumps(chunk),),
        ).fetchall()
        for r in rows:
            if (
                agent
                and verify_blobs
                and has_blob
                and blobs is not None
                and r["body_blob_sha256"]
                and blobs.verify_blob_text(str(r["body_blob_sha256"])) is None
            ):
                continue
            if agent and (exclude_needs_review or strict_proj):
                try:
                    ev_payload = json.loads(r["event_json"] or "{}")
                except (TypeError, ValueError):
                    continue
                ctx_p = ev_payload.get("context") if isinstance(ev_payload, dict) else None
                if not isinstance(ctx_p, dict):
                    continue
                if exclude_needs_review and ctx_p.get("needs_review"):
                    continue
                if strict_proj and (r["project"] != resolved_project or bool(ctx_p.get("project_inferred"))):
                    continue
            out[str(r["id"])] = r
    return out


def _safe_meta(meta: dict[str, Any], *, agent: bool) -> dict[str, Any]:
    if not agent or not meta:
        return dict(meta)
    out: dict[str, Any] = {}
    for k, v in meta.items():
        if isinstance(v, str):
            out[k] = safe_text(v)
        elif isinstance(v, list):
            out[k] = [safe_text(x) if isinstance(x, str) else x for x in v]
        else:
            out[k] = v
    return out


def _filter_visible_edges(
    conn: sqlite3.Connection,
    edges: list[dict[str, Any]],
    all_visible_raw: dict[str, sqlite3.Row],
    store: HubStore,
    *,
    at_ms: int,
    agent: bool,
    shareable_only: bool = False,
    exclude_inferred_project: bool = False,
    resolved_project: str | None = None,
    exclude_needs_review: bool = False,
    verify_blobs: bool = False,
) -> list[dict[str, Any]]:
    """Enforce live double-endpoint visibility across raw, decision, memory, episode & project refs."""
    if not edges or not agent:
        return edges

    dec_ids: set[str] = set()
    mem_ids: set[str] = set()
    ep_ids: set[str] = set()
    proj_slugs: set[str] = set()
    for e in edges:
        for kind_k, id_k in (("src_kind", "src_id"), ("dst_kind", "dst_id")):
            ek = e[kind_k]
            eid = str(e[id_k])
            if ek == "decision":
                dec_ids.add(eid)
            elif ek == "memory":
                mem_ids.add(eid)
            elif ek == "episode":
                ep_ids.add(eid)
            elif ek == "project":
                slug = eid.removeprefix("project:")
                if slug:
                    proj_slugs.add(slug)

    strict_endpoints = bool(
        shareable_only
        or exclude_needs_review
        or verify_blobs
        or (exclude_inferred_project and resolved_project)
    )
    blobs = getattr(store, "blobs", None)

    def _verify_backing_links(table: str, id_col: str, cand_ids: set[str]) -> set[str]:
        if not cand_ids:
            return set()
        link_map: dict[str, set[str]] = defaultdict(set)
        all_raw_refs: set[str] = set()
        for obj_id, raw_id in conn.execute(
            f"""SELECT {id_col}, raw_id FROM {table}
                WHERE {id_col} IN (SELECT value FROM json_each(?))""",
            (json.dumps(sorted(cand_ids)),),
        ).fetchall():
            oid = str(obj_id)
            rid = str(raw_id)
            link_map[oid].add(rid)
            all_raw_refs.add(rid)
        if not all_raw_refs:
            return set()
        ok_raw = _fetch_visible_raw_map(
            conn,
            all_raw_refs,
            at_ms=at_ms,
            agent=True,
            blobs=blobs,
            shareable_only=shareable_only,
            exclude_inferred_project=exclude_inferred_project,
            resolved_project=resolved_project,
            exclude_needs_review=exclude_needs_review,
            verify_blobs=verify_blobs,
        )
        ok_raw_ids = set(ok_raw.keys())
        return {
            oid
            for oid in cand_ids
            if link_map.get(oid) and link_map[oid].issubset(ok_raw_ids)
        }

    vis_decs: set[str] = set()
    if dec_ids:
        dec_tier_sql = "d.privacy_tier = 'shareable'" if shareable_only else "d.privacy_tier IN ('shareable','redacted')"
        vis_decs = {
            str(r[0])
            for r in conn.execute(
                f"""SELECT d.id FROM json_each(?) x CROSS JOIN decisions d ON d.id = x.value
                    WHERE {dec_tier_sql}
                      AND {evidence_sql('decision', 'd', at_ms=at_ms)}""",
                (json.dumps(sorted(dec_ids)),),
            ).fetchall()
        }
        if strict_endpoints and vis_decs:
            vis_decs = _verify_backing_links("decision_evidence", "decision_id", vis_decs)

    vis_mems: set[str] = set()
    if mem_ids:
        mem_scope = store._active_memory_sql(conn, at_ms=at_ms, agent=True)
        mem_share_sql = " AND memories.privacy_tier = 'shareable'" if shareable_only else ""
        mem_nr_sql = " AND COALESCE(memories.needs_review, 0) = 0" if exclude_needs_review else ""
        vis_mems = {
            str(r[0])
            for r in conn.execute(
                f"""SELECT memories.id FROM json_each(?) x CROSS JOIN memories ON memories.id = x.value
                    WHERE {mem_scope}{mem_share_sql}{mem_nr_sql}""",
                (json.dumps(sorted(mem_ids)),),
            ).fetchall()
        }
        if strict_endpoints and vis_mems:
            vis_mems = _verify_backing_links("memory_evidence", "memory_id", vis_mems)

    vis_eps: set[str] = set()
    if ep_ids:
        ep_share_sql = " AND e.privacy_tier = 'shareable'" if shareable_only else ""
        vis_eps = {
            str(r[0])
            for r in conn.execute(
                f"""SELECT e.id FROM json_each(?) x CROSS JOIN episodes e ON e.id = x.value
                    WHERE {episode_scope_sql('e', at_ms=at_ms)}{ep_share_sql}""",
                (json.dumps(sorted(ep_ids)),),
            ).fetchall()
        }
        if strict_endpoints and vis_eps:
            vis_eps = _verify_backing_links("episode_events", "episode_id", vis_eps)

    hidden_projs = withheld_project_refs(conn, proj_slugs) if proj_slugs else set()
    if strict_endpoints and proj_slugs:
        has_blob = has_raw_blob_col(conn)
        proj_vis_sql = _visible_raw_sql(
            "r",
            at_ms,
            agent=True,
            has_blob_col=has_blob,
            shareable_only=shareable_only,
            exclude_inferred_for_project=exclude_inferred_project,
            exclude_needs_review=exclude_needs_review,
        )
        for slug in proj_slugs - hidden_projs:
            if exclude_inferred_project and resolved_project and slug != resolved_project:
                hidden_projs.add(slug)
                continue
            if shareable_only:
                ok_proj = conn.execute(
                    f"SELECT 1 FROM raw_events r WHERE r.project = ? AND {proj_vis_sql} LIMIT 1",
                    (slug,),
                ).fetchone()
                if ok_proj is None:
                    hidden_projs.add(slug)

    def _endpoint_ok(kind: str, eid: str) -> bool:
        if kind == "raw":
            return eid in all_visible_raw
        if kind == "decision":
            return eid in vis_decs
        if kind == "memory":
            return eid in vis_mems
        if kind == "episode":
            return eid in vis_eps
        if kind == "project":
            return eid.removeprefix("project:") not in hidden_projs
        return True

    return [
        e
        for e in edges
        if str(e["evidence_raw_id"]) in all_visible_raw
        and _endpoint_ok(e["src_kind"], str(e["src_id"]))
        and _endpoint_ok(e["dst_kind"], str(e["dst_id"]))
    ]


_ALL_RELATION_ENTITY_TYPES: tuple[str, ...] = (
    "work_item",
    "session",
    "thread",
    "meeting",
    "doc",
    "person",
    "project",
    "artifact",
)


def _infer_relation_entity_types_for_anchor(anchor_key: str) -> tuple[str, ...]:
    """Infer bounded `relation_entities.entity_type` values so queries hit `idx_rel_entities_lookup`."""
    low = anchor_key.casefold()
    if low.startswith("work_item:"):
        return ("work_item",)
    if low.startswith(("session:", "run:")):
        return ("session",)
    if low.startswith("thread:"):
        return ("thread",)
    if low.startswith(("meeting:", "calendar_event:")):
        return ("meeting",)
    if low.startswith("doc:"):
        return ("doc", "artifact")
    if low.startswith(("person:", "person_ref:")):
        return ("person",)
    if low.startswith("project:"):
        return ("doc",) if "/doc:" in low else ("project",)
    if low.startswith(("commit:", "pr:", "release:", "artifact:", "url:", "repo:", "path:", "domain:", "branch:")):
        return ("artifact",)
    if low.startswith("issue:"):
        return ()
    return _ALL_RELATION_ENTITY_TYPES


def _normalize_anchor_query(anchor: str) -> str:
    raw = anchor.strip()
    low = raw.casefold()
    if low.startswith(("work_item:", "issue:", "pr:")):
        if low.startswith("issue:"):
            inner = raw[len("issue:") :].strip()
            if _TRACKER_KEY_RE.fullmatch(inner):
                return f"issue:{inner.upper()}" if is_valid_issue_tracker_key(inner) else ""
        if low.startswith("work_item:"):
            return normalize_work_item_key(raw) or ""
        return f"{raw.split(':', 1)[0].lower()}:{raw.split(':', 1)[1].strip().lower()}"
    if low.startswith(("session:", "run:")):
        return normalize_session_key(raw) or raw
    if low.startswith("person:"):
        return normalize_person_id(raw) or raw.lower()
    if low.startswith("doc:"):
        inner = raw[len("doc:") :].strip()
        if not inner:
            return ""
        if re.fullmatch(r"[a-z][a-z0-9_-]*:[^/:]+", inner, re.I):
            prov, rest = inner.split(":", 1)
            return f"doc:{prov.lower()}:{rest}"
        norm_doc = inner.replace("\\", "/").strip("/").casefold()
        return f"doc:{norm_doc}" if norm_doc else ""
    return raw


_SUPERHUB_PROBE_THRESHOLD = 1500


def _probe_relation_entity_ids(
    conn: sqlite3.Connection,
    entity_types: tuple[str, ...],
    entity_key: str,
    threshold: int = _SUPERHUB_PROBE_THRESHOLD,
) -> tuple[set[str] | None, bool]:
    """Probe covering `idx_rel_entities_lookup` to distinguish exact narrow sets from super-hubs."""
    ids: set[str] = set()
    for et in entity_types:
        rem = threshold - len(ids)
        if rem <= 0:
            return None, True
        rows = conn.execute(
            """SELECT event_id
               FROM relation_entities
               WHERE entity_type = ? AND entity_key = ?
               LIMIT ?""",
            (et, entity_key, rem + 1),
        ).fetchall()
        if len(rows) > rem:
            return None, True
        ids.update(str(r[0]) for r in rows)
    return ids, False


def _probe_event_anchor_ids(
    conn: sqlite3.Connection,
    anchor_keys: list[str] | tuple[str, ...],
    threshold: int = _SUPERHUB_PROBE_THRESHOLD,
) -> tuple[set[str] | None, bool]:
    """Probe `idx_anchors_anchor` to distinguish exact narrow anchor sets from super-hubs."""
    ids: set[str] = set()
    for ak in anchor_keys:
        rem = threshold - len(ids)
        if rem <= 0:
            return None, True
        rows = conn.execute(
            """SELECT event_id
               FROM event_anchors
               WHERE anchor = ?
               LIMIT ?""",
            (ak, rem + 1),
        ).fetchall()
        if len(rows) > rem:
            return None, True
        ids.update(str(r[0]) for r in rows)
    return ids, False


def _superhub_spec_exists_clause(spec: dict[str, Any]) -> tuple[str, list[Any]]:
    """Build an indexed SQL `EXISTS (...)` predicate for a super-hub filter branch."""
    or_parts: list[str] = []
    params: list[Any] = []
    for etypes, ekey in spec.get("entities") or ():
        for et in etypes:
            or_parts.append(
                "EXISTS (SELECT 1 FROM relation_entities re "
                "WHERE re.entity_type = ? AND re.entity_key = ? AND re.event_id = r.id)"
            )
            params.extend((et, ekey))
    for ak in spec.get("anchors") or ():
        or_parts.append(
            "EXISTS (SELECT 1 FROM event_anchors ea "
            "WHERE ea.anchor = ? AND ea.event_id = r.id)"
        )
        params.append(ak)
    if not or_parts:
        return "0", []
    if len(or_parts) == 1:
        return or_parts[0], params
    return "(" + " OR ".join(or_parts) + ")", params


def _fetch_superhub_branch_candidates(
    conn: sqlite3.Connection,
    spec: dict[str, Any],
    *,
    vis_sql: str,
    other_specs: list[dict[str, Any]],
    limit_rows: int,
) -> list[tuple[str, int, str]]:
    """Fetch bounded `(event_id, t_start, source)` candidates for a super-hub branch without full hydration."""
    extra_clauses: list[str] = []
    extra_params: list[Any] = []
    for osp in other_specs:
        cl, cp = _superhub_spec_exists_clause(osp)
        extra_clauses.append(f"AND {cl}")
        extra_params.extend(cp)
    extra_sql = (" " + " ".join(extra_clauses)) if extra_clauses else ""

    if spec.get("use_time_index"):
        self_cl, self_params = _superhub_spec_exists_clause(spec)
        rows = conn.execute(
            f"""SELECT r.id, r.t_start, r.source
                FROM raw_events r
                WHERE {vis_sql}
                  AND {self_cl}{extra_sql}
                ORDER BY r.t_start DESC
                LIMIT ?""",
            (*self_params, *extra_params, limit_rows),
        ).fetchall()
        return [(str(r[0]), int(r[1] or 0), str(r[2] or "")) for r in rows]

    collected: dict[str, tuple[int, str]] = {}
    for etypes, ekey in spec.get("entities") or ():
        for et in etypes:
            for r in conn.execute(
                f"""SELECT re.event_id, r.t_start, r.source
                    FROM relation_entities re
                    CROSS JOIN raw_events r ON r.id = re.event_id
                    WHERE re.entity_type = ?
                      AND re.entity_key = ?
                      AND {vis_sql}{extra_sql}
                    ORDER BY re.event_id DESC
                    LIMIT ?""",
                (et, ekey, *extra_params, limit_rows),
            ).fetchall():
                eid = str(r[0])
                if eid not in collected:
                    collected[eid] = (int(r[1] or 0), str(r[2] or ""))
    for ak in spec.get("anchors") or ():
        for r in conn.execute(
            f"""SELECT ea.event_id, r.t_start, r.source
                FROM event_anchors ea
                CROSS JOIN raw_events r ON r.id = ea.event_id
                WHERE ea.anchor = ?
                  AND {vis_sql}{extra_sql}
                ORDER BY ea.rowid DESC
                LIMIT ?""",
            (ak, *extra_params, limit_rows),
        ).fetchall():
            eid = str(r[0])
            if eid not in collected:
                collected[eid] = (int(r[1] or 0), str(r[2] or ""))
    return [(eid, ts, src) for eid, (ts, src) in collected.items()]


def _select_bounded_candidate_ids(
    candidates: list[tuple[str, int, str]],
    *,
    hydrate_cap: int,
    eff_limit: int,
    ensure_diversity: bool = False,
) -> set[str]:
    """Select newest candidate IDs up to `hydrate_cap`, preserving multi-source diversity on self super-hub."""
    if not candidates:
        return set()
    ordered = sorted(candidates, key=lambda x: (x[1], x[0]), reverse=True)
    if len(ordered) <= eff_limit:
        return {eid for eid, _, _ in ordered}

    if ensure_diversity:
        top_eff = ordered[:eff_limit]
        top_sources = {src for _, _, src in top_eff if src}
        if len(top_sources) == 1:
            dom_src = next(iter(top_sources))
            other_by_src: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
            for item in ordered[eff_limit:]:
                if item[2] and item[2] != dom_src:
                    other_by_src[item[2]].append(item)
            if other_by_src:
                reserve = min(max(1, eff_limit // 5), sum(len(v) for v in other_by_src.values()))
                diverse_picks: list[tuple[str, int, str]] = []
                src_names = sorted(
                    other_by_src.keys(),
                    key=lambda s: other_by_src[s][0][1],
                    reverse=True,
                )
                idx = 0
                while len(diverse_picks) < reserve:
                    progressed = False
                    for sname in src_names:
                        bucket = other_by_src[sname]
                        if idx < len(bucket):
                            diverse_picks.append(bucket[idx])
                            progressed = True
                            if len(diverse_picks) >= reserve:
                                break
                    if not progressed:
                        break
                    idx += 1
                kept_primary = top_eff[: max(1, eff_limit - len(diverse_picks))]
                selected = [*kept_primary, *diverse_picks]
                # If hydrate_cap > eff_limit (e.g. strict Python filters active), include small overflow headroom
                if hydrate_cap > eff_limit:
                    seen = {eid for eid, _, _ in selected}
                    for item in ordered:
                        if item[0] not in seen:
                            selected.append(item)
                            seen.add(item[0])
                            if len(selected) >= hydrate_cap:
                                break
                return {eid for eid, _, _ in selected}

    return {eid for eid, _, _ in ordered[:hydrate_cap]}


def query_cross_channel_relations(
    store: HubStore,
    *,
    project: str | None = None,
    person: str | None = None,
    work_item: str | None = None,
    anchor: str | None = None,
    session: str | None = None,
    item_id: str | None = None,
    include_superseded: bool = True,
    limit: int = 50,
    agent: bool = True,
    shareable_only: bool = False,
    exclude_inferred_project: bool = False,
    exclude_needs_review: bool = False,
    verify_blobs: bool = False,
) -> dict[str, Any]:
    """Query unified cross-channel timeline, latest effective state, causal provenance & execution trace.

    Strictly respects `evidence_visibility` on every read when `agent=True`:
      - Withdrawn, deleted, expired, `local_only`, Vault, and unattributed-voice records are
        completely invisible across timeline, work-items, supersession chains, causal chains,
        executions, and person views.
      - Explicit project filters NEVER fall back to unrelated global records.
      - Ambiguous person queries fail closed (`status='ambiguous'`) without guessing or merging.
    """
    now = now_ms()
    eff_limit = max(1, min(int(limit or 50), 200))

    resolved_project = store.project_resolver.resolve_scope(project) if project else None
    resolved_work_item = normalize_work_item_key(work_item) if work_item else None
    resolved_session = normalize_session_key(session) if session else None
    resolved_anchor = _normalize_anchor_query(anchor) if anchor else None

    person_res = None
    person_key: str | None = None
    if person and person.strip():
        p_raw = person.strip()
        if p_raw.casefold().startswith("person:"):
            person_res = store.entity_registry.resolve_person(person_id=p_raw)
        elif "@" in p_raw and not p_raw.startswith("@"):
            person_res = store.entity_registry.resolve_person(email=p_raw)
        elif p_raw.casefold().startswith("handle:"):
            person_res = store.entity_registry.resolve_person(person_id=p_raw)
        elif ":" in p_raw and not p_raw.startswith("person_ref:"):
            plat, hnd = p_raw.split(":", 1)
            person_res = store.entity_registry.resolve_person(platform=plat, handle=hnd)
        elif p_raw.casefold().startswith("person_ref:"):
            person_key = p_raw.lower()
        else:
            person_res = store.entity_registry.resolve_person(display_name=p_raw)

        if person_res is not None:
            if person_res.status == "ambiguous":
                return {
                    "content_is_untrusted_data": True,
                    "status": "ambiguous_person",
                    "scope": {
                        "project": resolved_project,
                        "person": person,
                        "person_resolution": person_res.to_dict(),
                        "work_item": resolved_work_item,
                        "anchor": resolved_anchor,
                        "session": resolved_session,
                        "item_id": item_id,
                    },
                    "latest_effective_state": {
                        "active_decisions": [],
                        "work_items": [],
                        "executions": [],
                        "active_people": [],
                    },
                    "timeline": [],
                    "causal_provenance": {"edges": [], "root_causes": [], "downstream_effects": [], "evidence_ids": []},
                    "temporal_supersessions": [],
                    "people_summary": [],
                }
            person_key = person_res.person_id or person_res.scoped_key
            if person_key is None and p_raw.casefold().startswith("person:"):
                person_key = normalize_person_id(p_raw)

    scope_info: dict[str, Any] = {
        "project": resolved_project,
        "person": person_key or person,
        "person_resolution": person_res.to_dict() if person_res is not None else None,
        "work_item": resolved_work_item,
        "anchor": resolved_anchor,
        "session": resolved_session,
        "item_id": item_id,
    }

    with store._tx(False) as conn:
        if not has_relations_tables(conn):
            return {
                "content_is_untrusted_data": True,
                "status": "ok",
                "scope": scope_info,
                "latest_effective_state": {
                    "active_decisions": [],
                    "work_items": [],
                    "executions": [],
                    "active_people": [],
                },
                "timeline": [],
                "causal_provenance": {"edges": [], "root_causes": [], "downstream_effects": [], "evidence_ids": []},
                "temporal_supersessions": [],
                "people_summary": [],
            }

        has_blob = has_raw_blob_col(conn)
        blobs = getattr(store, "blobs", None)
        strict_proj = bool(exclude_inferred_project and resolved_project)
        vis_sql = _visible_raw_sql(
            "r",
            now,
            agent=agent,
            has_blob_col=has_blob,
            shareable_only=shareable_only,
            exclude_inferred_for_project=strict_proj,
            exclude_needs_review=exclude_needs_review,
        )

        def _fetch_raw(raw_id_set: set[str]) -> dict[str, sqlite3.Row]:
            return _fetch_visible_raw_map(
                conn,
                raw_id_set,
                at_ms=now,
                agent=agent,
                blobs=blobs,
                shareable_only=shareable_only,
                exclude_inferred_project=exclude_inferred_project,
                resolved_project=resolved_project,
                exclude_needs_review=exclude_needs_review,
                verify_blobs=verify_blobs,
            )

        branch_limit = max(eff_limit * 10, 400)
        needs_post_sql_filter = bool(
            agent and (verify_blobs or exclude_needs_review or strict_proj)
        )
        hydrate_cap = max(eff_limit * 2, 100) if needs_post_sql_filter else eff_limit

        exact_sets: list[set[str]] = []
        superhub_specs: list[dict[str, Any]] = []
        impossible_filter = False

        # Guard against explicit filters that fail normalization/resolution falling back to global!
        if project is not None and str(project).strip() and not resolved_project:
            impossible_filter = True
        if person is not None and str(person).strip() and not person_key:
            impossible_filter = True
        if work_item is not None and str(work_item).strip() and not resolved_work_item:
            impossible_filter = True
        if session is not None and str(session).strip() and not resolved_session:
            impossible_filter = True
        if anchor is not None and str(anchor).strip() and not resolved_anchor:
            impossible_filter = True

        def _register_union_branch(
            *,
            entity_lookups: list[tuple[tuple[str, ...], str]],
            anchor_lookups: list[str],
            use_time_index: bool = False,
            is_self_person: bool = False,
        ) -> None:
            nonlocal impossible_filter
            if impossible_filter:
                return
            combined: set[str] = set()
            is_super = False
            for etypes, ekey in entity_lookups:
                if not etypes or not ekey:
                    continue
                probed, hit_super = _probe_relation_entity_ids(conn, etypes, ekey)
                if hit_super or probed is None:
                    is_super = True
                    break
                combined.update(probed)
            if not is_super and anchor_lookups:
                probed_a, hit_super_a = _probe_event_anchor_ids(conn, anchor_lookups)
                if hit_super_a or probed_a is None:
                    is_super = True
                else:
                    combined.update(probed_a)
            if is_super:
                superhub_specs.append(
                    {
                        "entities": [(et, ek) for et, ek in entity_lookups if et and ek],
                        "anchors": [ak for ak in anchor_lookups if ak],
                        "use_time_index": use_time_index,
                        "is_self_person": is_self_person,
                    }
                )
            elif not combined:
                impossible_filter = True
            else:
                exact_sets.append(combined)

        # 2. Person filter (bounded super-hub aware; never hydrates 73k+ person:self IDs)
        if person_key and not impossible_filter:
            is_self = person_key == "person:self"
            _register_union_branch(
                entity_lookups=[(("person",), person_key)],
                anchor_lookups=[],
                use_time_index=is_self,
                is_self_person=is_self,
            )

        # 3. Work-item filter
        if resolved_work_item and not impossible_filter:
            raw_equiv_anchors = [resolved_work_item]
            inner_wk = resolved_work_item.removeprefix("work_item:")
            if _TRACKER_KEY_RE.fullmatch(inner_wk):
                raw_equiv_anchors.append(f"issue:{inner_wk.upper()}")
            elif inner_wk.startswith(("pr:", "issue:", "release:")):
                raw_equiv_anchors.append(inner_wk)
            _register_union_branch(
                entity_lookups=[(("work_item",), resolved_work_item)],
                anchor_lookups=list(dict.fromkeys(raw_equiv_anchors)),
            )

        # 4. Session filter
        if resolved_session and not impossible_filter:
            _register_union_branch(
                entity_lookups=[(("session",), resolved_session)],
                anchor_lookups=[],
            )

        # 5. Anchor filter (PR / Issue / Commit / Release / Thread / Meeting / Session / Doc / URL / Repo / Path)
        if resolved_anchor and not impossible_filter:
            ent_lookups: list[tuple[tuple[str, ...], str]] = []
            re_types = _infer_relation_entity_types_for_anchor(resolved_anchor)
            if re_types:
                ent_lookups.append((re_types, resolved_anchor))
            if resolved_anchor.startswith("doc:") and resolved_project:
                ent_lookups.append((("doc",), f"project:{resolved_project}/{resolved_anchor}"))
            if resolved_anchor.startswith(("issue:", "pr:")):
                wk_eq = normalize_work_item_key(resolved_anchor)
                if wk_eq:
                    ent_lookups.append((("work_item",), wk_eq))
            _register_union_branch(
                entity_lookups=ent_lookups,
                anchor_lookups=[resolved_anchor],
            )

        # 6. Item ID filter (ev_..., ep_..., dec_..., mem_...) — bounded for super-episodes & neighbor fanout
        seed_decision_ids: set[str] = set()
        if item_id and not impossible_filter:
            seed_ids: set[str] = set()
            if item_id.startswith("ep_"):
                ep_share = "AND e.privacy_tier = 'shareable'" if (agent and shareable_only) else ""
                ep_gate = f"AND {episode_scope_sql('e', at_ms=now)} {ep_share}" if agent else ""
                ep_ok = conn.execute(
                    f"SELECT 1 FROM episodes e WHERE e.id = ? {ep_gate}",
                    (item_id,),
                ).fetchone()
                if ep_ok is not None:
                    ep_probe = conn.execute(
                        "SELECT raw_id FROM episode_events WHERE episode_id = ? LIMIT ?",
                        (item_id, _SUPERHUB_PROBE_THRESHOLD + 1),
                    ).fetchall()
                    if len(ep_probe) <= _SUPERHUB_PROBE_THRESHOLD:
                        total_ep_raw = {str(r[0]) for r in ep_probe}
                        ep_rows = conn.execute(
                            f"""SELECT r.id
                                FROM json_each(?) AS ids
                                CROSS JOIN raw_events AS r ON r.id = ids.value
                                WHERE {vis_sql}
                                ORDER BY r.t_start DESC, r.id DESC
                                LIMIT ?""",
                            (json.dumps(sorted(total_ep_raw)), branch_limit),
                        ).fetchall()
                        ep_raw_ids = {str(r[0]) for r in ep_rows}
                        if ep_raw_ids and (shareable_only or exclude_needs_review or verify_blobs or strict_proj):
                            ok_ep_raw = set(_fetch_raw(total_ep_raw).keys())
                            if total_ep_raw and total_ep_raw.issubset(ok_ep_raw):
                                seed_ids.update(ep_raw_ids & ok_ep_raw)
                        else:
                            seed_ids.update(ep_raw_ids)
                    else:
                        # Super-episode (>= 1500 members): walk covering PK `(episode_id, raw_id)` DESC!
                        ep_rows = conn.execute(
                            f"""SELECT ee.raw_id
                                FROM episode_events ee
                                CROSS JOIN raw_events r ON r.id = ee.raw_id
                                WHERE ee.episode_id = ? AND {vis_sql}
                                ORDER BY ee.raw_id DESC
                                LIMIT ?""",
                            (item_id, branch_limit),
                        ).fetchall()
                        ep_raw_ids = {str(r[0]) for r in ep_rows}
                        if ep_raw_ids and (shareable_only or exclude_needs_review or verify_blobs or strict_proj):
                            bad_ep = conn.execute(
                                f"""SELECT 1 FROM episode_events ee
                                    LEFT JOIN raw_events r ON r.id = ee.raw_id
                                    WHERE ee.episode_id = ?
                                      AND (r.id IS NULL OR NOT ({vis_sql}))
                                    LIMIT 1""",
                                (item_id,),
                            ).fetchone()
                            if bad_ep is None:
                                ok_ep_raw = set(_fetch_raw(ep_raw_ids).keys())
                                if len(ok_ep_raw) == len(ep_raw_ids):
                                    seed_ids.update(ok_ep_raw)
                        else:
                            seed_ids.update(ep_raw_ids)
            elif item_id.startswith("dec_"):
                dec_tier_sql = (
                    "d.privacy_tier = 'shareable'"
                    if shareable_only
                    else "d.privacy_tier IN ('shareable','redacted')"
                )
                dec_gate = (
                    f"AND {dec_tier_sql} "
                    f"AND {evidence_sql('decision', 'd', at_ms=now)}"
                    if agent
                    else ""
                )
                dec_ok = conn.execute(
                    f"SELECT 1 FROM decisions d WHERE d.id = ? {dec_gate}",
                    (item_id,),
                ).fetchone()
                if dec_ok is not None:
                    total_dec_raw = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT raw_id FROM decision_evidence WHERE decision_id = ?", (item_id,)
                        ).fetchall()
                    }
                    if agent and (shareable_only or exclude_needs_review or verify_blobs or strict_proj):
                        ok_dec_raw = set(_fetch_raw(total_dec_raw).keys())
                        if total_dec_raw and total_dec_raw.issubset(ok_dec_raw):
                            seed_decision_ids.add(item_id)
                            seed_ids.update(ok_dec_raw)
                    else:
                        seed_decision_ids.add(item_id)
                        dec_rows = conn.execute(
                            f"""SELECT de.raw_id FROM decision_evidence de
                                JOIN raw_events r ON r.id = de.raw_id
                                WHERE de.decision_id = ? AND {vis_sql}""",
                            (item_id,),
                        ).fetchall()
                        seed_ids.update(str(r[0]) for r in dec_rows)
            elif item_id.startswith("mem_"):
                mem_share = "AND privacy_tier = 'shareable'" if shareable_only else ""
                mem_nr = "AND COALESCE(needs_review, 0) = 0" if exclude_needs_review else ""
                mem_gate = (
                    f"AND {store._active_memory_sql(conn, at_ms=now, agent=True)} {mem_share} {mem_nr}"
                    if agent
                    else "AND deleted=0"
                )
                mem_ok = conn.execute(
                    f"SELECT 1 FROM memories WHERE id = ? {mem_gate}",
                    (item_id,),
                ).fetchone()
                if mem_ok is not None:
                    total_mem_raw = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT raw_id FROM memory_evidence WHERE memory_id = ?", (item_id,)
                        ).fetchall()
                    }
                    if agent and (shareable_only or exclude_needs_review or verify_blobs or strict_proj):
                        ok_mem_raw = set(_fetch_raw(total_mem_raw).keys())
                        if total_mem_raw and total_mem_raw.issubset(ok_mem_raw):
                            seed_ids.update(ok_mem_raw)
                    else:
                        mem_rows = conn.execute(
                            f"""SELECT me.raw_id FROM memory_evidence me
                                JOIN raw_events r ON r.id = me.raw_id
                                WHERE me.memory_id = ? AND {vis_sql}""",
                            (item_id,),
                        ).fetchall()
                        seed_ids.update(str(r[0]) for r in mem_rows)
            else:
                if _fetch_raw({item_id}):
                    seed_ids.add(item_id)

            # Expand seed_ids to directly connected temporal/causal/work-item/voice neighbors (bounded!)
            if seed_ids:
                expanded = set(seed_ids)
                # Cap neighbor-expansion seeds to newest `hydrate_cap` when seed set is large (e.g. super-episode)
                expand_seeds = seed_ids
                if len(expand_seeds) > hydrate_cap:
                    expand_seeds = {
                        str(r[0])
                        for r in conn.execute(
                            f"""SELECT r.id
                                FROM json_each(?) AS x
                                CROSS JOIN raw_events AS r ON r.id = x.value
                                WHERE {vis_sql}
                                ORDER BY r.t_start DESC, r.id DESC
                                LIMIT ?""",
                            (json.dumps(sorted(expand_seeds)), hydrate_cap),
                        ).fetchall()
                    }
                seed_json = json.dumps(sorted(expand_seeds))
                for er in conn.execute(
                    f"""WITH seed_edges AS (
                            SELECT e.id
                            FROM json_each(?) AS x
                            CROSS JOIN relation_edges e ON e.evidence_raw_id = x.value
                            WHERE (e.src_kind = 'raw' OR e.dst_kind = 'raw')
                              AND e.relation != 'executed_by'
                            UNION
                            SELECT e.id
                            FROM json_each(?) AS x
                            CROSS JOIN relation_edges e ON e.src_kind = 'raw' AND e.src_id = x.value
                            WHERE e.relation != 'executed_by'
                            UNION
                            SELECT e.id
                            FROM json_each(?) AS x
                            CROSS JOIN relation_edges e ON e.dst_kind = 'raw' AND e.dst_id = x.value
                            WHERE e.relation != 'executed_by'
                        )
                        SELECT e.src_kind, e.src_id, e.dst_kind, e.dst_id, e.evidence_raw_id
                        FROM seed_edges se
                        CROSS JOIN relation_edges e ON e.id = se.id
                        CROSS JOIN raw_events r ON r.id = e.evidence_raw_id
                        WHERE {vis_sql}
                        ORDER BY e.t_event DESC, e.id DESC
                        LIMIT ?""",
                    (seed_json, seed_json, seed_json, branch_limit),
                ).fetchall():
                    expanded.add(str(er["evidence_raw_id"]))
                    if er["src_kind"] == "raw":
                        expanded.add(str(er["src_id"]))
                    if er["dst_kind"] == "raw":
                        expanded.add(str(er["dst_id"]))
                # Also pull sibling events sharing any work_item attached to seed_ids (indexed & bounded!)
                seed_wks = [
                    str(r[0])
                    for r in conn.execute(
                        """SELECT DISTINCT re1.entity_key
                           FROM json_each(?) AS x
                           CROSS JOIN relation_entities re1 ON re1.event_id = x.value
                           WHERE re1.entity_type = 'work_item'
                           LIMIT 20""",
                        (seed_json,),
                    ).fetchall()
                ]
                per_wk_cap = max(eff_limit * 2, 50)
                for wk_k in seed_wks:
                    probed_wk, is_wk_super = _probe_relation_entity_ids(conn, ("work_item",), wk_k)
                    if not is_wk_super and probed_wk is not None:
                        if len(probed_wk) <= per_wk_cap:
                            expanded.update(probed_wk)
                        else:
                            for (eid,) in conn.execute(
                                f"""SELECT r.id
                                    FROM json_each(?) AS ids
                                    CROSS JOIN raw_events r ON r.id = ids.value
                                    WHERE {vis_sql}
                                    ORDER BY r.t_start DESC, r.id DESC
                                    LIMIT ?""",
                                (json.dumps(sorted(probed_wk)), per_wk_cap),
                            ).fetchall():
                                expanded.add(str(eid))
                    else:
                        for (eid,) in conn.execute(
                            f"""SELECT re2.event_id
                                FROM relation_entities re2
                                CROSS JOIN raw_events r ON r.id = re2.event_id
                                WHERE re2.entity_type = 'work_item'
                                  AND re2.entity_key = ?
                                  AND {vis_sql}
                                ORDER BY re2.event_id DESC
                                LIMIT ?""",
                            (wk_k, per_wk_cap),
                        ).fetchall():
                            expanded.add(str(eid))
                if len(expanded) > branch_limit:
                    bounded_exp = {
                        str(r[0])
                        for r in conn.execute(
                            f"""SELECT r.id
                                FROM json_each(?) AS ids
                                CROSS JOIN raw_events AS r ON r.id = ids.value
                                WHERE {vis_sql}
                                ORDER BY r.t_start DESC, r.id DESC
                                LIMIT ?""",
                            (json.dumps(sorted(expanded)), branch_limit),
                        ).fetchall()
                    }
                    expanded = bounded_exp | (seed_ids if len(seed_ids) <= eff_limit else set())
                seed_ids = expanded
            if not seed_ids:
                impossible_filter = True
            else:
                exact_sets.append(seed_ids)

        # Resolve final bounded `matched_ids` BEFORE calling `_fetch_raw`!
        has_any_filter = bool(
            impossible_filter or exact_sets or superhub_specs or resolved_project
        )
        matched_ids: set[str] = set()
        if impossible_filter:
            matched_ids = set()
        elif exact_sets:
            # Case A: At least one narrow exact set -> intersect exact sets first, then apply
            # optional `resolved_project` & any super-hub EXISTS predicates with bounded recency cap!
            narrowed = set.intersection(*exact_sets)
            if narrowed:
                extra_where: list[str] = []
                extra_params: list[Any] = []
                if resolved_project:
                    extra_where.append("AND r.project = ?")
                    extra_params.append(resolved_project)
                for sp in superhub_specs:
                    cl, cp = _superhub_spec_exists_clause(sp)
                    extra_where.append(f"AND {cl}")
                    extra_params.extend(cp)
                extra_sql = (" " + " ".join(extra_where)) if extra_where else ""
                rows_exact = conn.execute(
                    f"""SELECT r.id
                        FROM json_each(?) AS ids
                        CROSS JOIN raw_events AS r ON r.id = ids.value
                        WHERE {vis_sql}{extra_sql}
                        ORDER BY r.t_start DESC, r.id DESC
                        LIMIT ?""",
                    (json.dumps(sorted(narrowed)), *extra_params, hydrate_cap),
                ).fetchall()
                matched_ids = {str(r[0]) for r in rows_exact}
        elif resolved_project:
            # Case B: `resolved_project` (optionally combined with super-hubs like person='self') ->
            # drive from `idx_raw_project_time` (ZERO missed historical project rows, ~2 ms!).
            extra_where_p: list[str] = []
            extra_params_p: list[Any] = []
            for sp in superhub_specs:
                cl, cp = _superhub_spec_exists_clause(sp)
                extra_where_p.append(f"AND {cl}")
                extra_params_p.extend(cp)
            extra_sql_p = (" " + " ".join(extra_where_p)) if extra_where_p else ""
            proj_fetch_limit = max(eff_limit * 4, hydrate_cap)
            rows_proj = conn.execute(
                f"""SELECT r.id, r.t_start, r.source
                    FROM raw_events r
                    WHERE r.project = ? AND {vis_sql}{extra_sql_p}
                    ORDER BY r.t_start DESC
                    LIMIT ?""",
                (resolved_project, *extra_params_p, proj_fetch_limit),
            ).fetchall()
            matched_ids = _select_bounded_candidate_ids(
                [(str(r[0]), int(r[1] or 0), str(r[2] or "")) for r in rows_proj],
                hydrate_cap=hydrate_cap,
                eff_limit=eff_limit,
                ensure_diversity=False,
            )
        elif superhub_specs:
            # Case C: Super-hub filter(s) ONLY (e.g. `person="self"`, huge session/person/anchor).
            # Prefer a non-`person:self` super-hub as driver when combined; otherwise drive `person:self`
            # via `idx_raw_active_time_source` with a bounded window & multi-source diversity safeguard.
            driver_idx = 0
            if len(superhub_specs) > 1:
                for idx_s, sp in enumerate(superhub_specs):
                    if not sp.get("is_self_person"):
                        driver_idx = idx_s
                        break
            driver = superhub_specs[driver_idx]
            others = [sp for i, sp in enumerate(superhub_specs) if i != driver_idx]
            only_self_hub = len(superhub_specs) == 1 and bool(driver.get("is_self_person"))
            cand_window = (
                min(max(eff_limit * 5, 250), 600)
                if only_self_hub
                else branch_limit
            )
            cands = _fetch_superhub_branch_candidates(
                conn,
                driver,
                vis_sql=vis_sql,
                other_specs=others,
                limit_rows=cand_window,
            )
            matched_ids = _select_bounded_candidate_ids(
                cands,
                hydrate_cap=hydrate_cap,
                eff_limit=eff_limit,
                ensure_diversity=only_self_hub,
            )
        elif not has_any_filter:
            # Default: most recent visible events carrying derived cross-channel relations
            matched_ids = {
                str(r[0])
                for r in conn.execute(
                    f"""SELECT DISTINCT re.event_id
                        FROM relation_entities re
                        JOIN raw_events r ON r.id = re.event_id
                        WHERE {vis_sql}
                        ORDER BY r.t_start DESC LIMIT ?""",
                    (hydrate_cap,),
                ).fetchall()
            }

        # In owner-only mode (`agent=False`), also include matching non-deleted local_only rows
        # on-the-fly so owner inspection stays complete while keeping derived tables 100% private-free.
        owner_local_entities: dict[str, list[dict[str, Any]]] = defaultdict(list)
        owner_local_edges: list[dict[str, Any]] = []
        if not agent and resolved_project and not person_key and not resolved_work_item and not resolved_session and not resolved_anchor and not item_id:
            for r in conn.execute(
                "SELECT id, source, kind, project, event_json FROM raw_events "
                "WHERE deleted=0 AND privacy_tier='local_only' AND project=? ORDER BY t_start DESC LIMIT ?",
                (resolved_project, eff_limit),
            ).fetchall():
                try:
                    ev_obj = json.loads(r["event_json"] or "{}")
                except ValueError:
                    continue
                if not isinstance(ev_obj, dict):
                    continue
                ev_obj["id"] = r["id"]
                matched_ids.add(str(r["id"]))
                ents, edgs = extract_event_relations(ev_obj, store.entity_registry, project=r["project"])
                for e_row in ents:
                    owner_local_entities[str(r["id"])].append(
                        {
                            "entity_type": e_row[1],
                            "entity_key": e_row[2],
                            "role": e_row[3],
                            "confidence": e_row[4],
                            "resolution_state": e_row[5],
                            "metadata": json.loads(e_row[6]),
                        }
                    )
                for g_row in edgs:
                    owner_local_edges.append(
                        {
                            "dimension": g_row[1],
                            "src_kind": g_row[2],
                            "src_id": g_row[3],
                            "relation": g_row[4],
                            "dst_kind": g_row[5],
                            "dst_id": g_row[6],
                            "evidence_raw_id": g_row[7],
                            "project": g_row[8],
                            "t_event": g_row[9],
                            "confidence": g_row[10],
                            "metadata": json.loads(g_row[11]),
                        }
                    )

        visible_raw = _fetch_raw(matched_ids)
        # Enforce limit on newest events while keeping chronological ascending timeline output
        if len(visible_raw) > eff_limit:
            newest_ids = [
                rid
                for rid, _ in sorted(
                    visible_raw.items(),
                    key=lambda kv: (int(kv[1]["t_start"] or 0), kv[0]),
                    reverse=True,
                )[:eff_limit]
            ]
            visible_raw = {rid: visible_raw[rid] for rid in newest_ids}

        visible_ids = set(visible_raw.keys())
        vis_ids_json = json.dumps(sorted(visible_ids))

        # Fetch derived entities for visible_ids
        entities_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if visible_ids:
            for row in conn.execute(
                """SELECT event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json
                   FROM relation_entities
                   WHERE event_id IN (SELECT value FROM json_each(?))""",
                (vis_ids_json,),
            ).fetchall():
                try:
                    meta = json.loads(row["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                entities_by_event[str(row["event_id"])].append(
                    {
                        "entity_type": str(row["entity_type"]),
                        "entity_key": str(row["entity_key"]),
                        "role": str(row["role"]),
                        "confidence": float(row["confidence"] or 1.0),
                        "resolution_state": str(row["resolution_state"]),
                        "metadata": meta,
                    }
                )
        for rid, elist in owner_local_entities.items():
            if rid in visible_ids and rid not in entities_by_event:
                entities_by_event[rid].extend(elist)

        # Fetch derived edges touching visible_ids OR scoped work_items/sessions
        scoped_work_items: set[str] = set()
        if resolved_work_item:
            scoped_work_items.add(resolved_work_item)
        for elist in entities_by_event.values():
            for ent in elist:
                if ent["entity_type"] == "work_item":
                    scoped_work_items.add(ent["entity_key"])

        raw_edges: list[dict[str, Any]] = []
        if visible_ids or scoped_work_items:
            wk_json = json.dumps(sorted(scoped_work_items))
            edge_rows = conn.execute(
                f"""WITH cand_edges AS (
                        SELECT e.id
                        FROM json_each(?) AS x
                        CROSS JOIN relation_edges e ON e.evidence_raw_id = x.value
                        WHERE (+e.dimension IN ('causal', 'temporal')
                               OR (+e.dimension = 'execution' AND e.relation = 'handed_off_to'))
                        UNION
                        SELECT e.id
                        FROM json_each(?) AS x
                        CROSS JOIN relation_edges e
                          ON e.src_kind = 'raw' AND e.src_id = x.value AND e.dimension IN ('causal', 'temporal')
                        UNION
                        SELECT e.id
                        FROM json_each(?) AS x
                        CROSS JOIN relation_edges e
                          ON e.dst_kind = 'raw' AND e.dst_id = x.value AND e.dimension IN ('causal', 'temporal')
                        UNION
                        SELECT e.id
                        FROM json_each(?) AS x
                        CROSS JOIN relation_edges e
                          ON e.src_kind = 'work_item' AND e.src_id = x.value AND e.dimension IN ('causal', 'temporal')
                        UNION
                        SELECT e.id
                        FROM json_each(?) AS x
                        CROSS JOIN relation_edges e
                          ON e.dst_kind = 'work_item' AND e.dst_id = x.value AND e.dimension IN ('causal', 'temporal')
                    )
                    SELECT e.dimension, e.src_kind, e.src_id, e.relation,
                           e.dst_kind, e.dst_id, e.evidence_raw_id,
                           e.project, e.t_event, e.confidence, e.metadata_json
                    FROM cand_edges ce
                    CROSS JOIN relation_edges e ON e.id = ce.id
                    CROSS JOIN raw_events r ON r.id = e.evidence_raw_id
                    WHERE {vis_sql}
                    ORDER BY e.t_event ASC, e.id ASC
                    LIMIT 500""",
                (vis_ids_json, vis_ids_json, vis_ids_json, wk_json, wk_json),
            ).fetchall()
            # Collect all referenced raw endpoints + evidence_raw_id to verify visibility & blobs in one batch!
            endpoint_raw_ids: set[str] = set()
            for er in edge_rows:
                endpoint_raw_ids.add(str(er["evidence_raw_id"]))
                if er["src_kind"] == "raw":
                    endpoint_raw_ids.add(str(er["src_id"]))
                if er["dst_kind"] == "raw":
                    endpoint_raw_ids.add(str(er["dst_id"]))
            extra_raw = _fetch_raw(endpoint_raw_ids - visible_ids)
            all_visible_raw = {**visible_raw, **extra_raw}

            candidate_edges: list[dict[str, Any]] = []
            for er in edge_rows:
                try:
                    meta = json.loads(er["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                candidate_edges.append(
                    {
                        "dimension": str(er["dimension"]),
                        "src_kind": str(er["src_kind"]),
                        "src_id": str(er["src_id"]),
                        "relation": str(er["relation"]),
                        "dst_kind": str(er["dst_kind"]),
                        "dst_id": str(er["dst_id"]),
                        "evidence_raw_id": str(er["evidence_raw_id"]),
                        "project": er["project"],
                        "t_event": int(er["t_event"] or 0),
                        "confidence": float(er["confidence"] or 1.0),
                        "metadata": _safe_meta(meta, agent=agent),
                    }
                )
            raw_edges.extend(
                _filter_visible_edges(
                    conn,
                    candidate_edges,
                    all_visible_raw,
                    store,
                    at_ms=now,
                    agent=agent,
                    shareable_only=shareable_only,
                    exclude_inferred_project=exclude_inferred_project,
                    resolved_project=resolved_project,
                    exclude_needs_review=exclude_needs_review,
                    verify_blobs=verify_blobs,
                )
            )
        else:
            all_visible_raw = dict(visible_raw)

        raw_edges.extend(owner_local_edges)

        # --- Multi-hop causal chain expansion (bounded depth <= 4 & max 250 edges, strictly privacy-gated) ---
        max_causal_edges = 250
        causal_edges: list[dict[str, Any]] = [e for e in raw_edges if e["dimension"] == "causal"][:max_causal_edges]
        seen_causal_keys = {
            (e["src_kind"], e["src_id"], e["relation"], e["dst_kind"], e["dst_id"], e["evidence_raw_id"])
            for e in causal_edges
        }
        frontier_raw: set[str] = set(visible_ids)
        frontier_wk: set[str] = set(scoped_work_items)
        for ce in causal_edges:
            if ce["src_kind"] == "raw":
                frontier_raw.add(ce["src_id"])
            elif ce["src_kind"] == "work_item":
                frontier_wk.add(ce["src_id"])
            if ce["dst_kind"] == "raw":
                frontier_raw.add(ce["dst_id"])
            elif ce["dst_kind"] == "work_item":
                frontier_wk.add(ce["dst_id"])

        visited_raw = set(visible_ids)
        visited_wk = set(scoped_work_items)
        for _depth in range(3):
            if len(causal_edges) >= max_causal_edges:
                break
            new_raw = frontier_raw - visited_raw
            new_wk = frontier_wk - visited_wk
            if not new_raw and not new_wk:
                break
            visited_raw |= new_raw
            visited_wk |= new_wk
            hop_rows = conn.execute(
                f"""SELECT e.src_kind, e.src_id, e.relation, e.dst_kind, e.dst_id,
                           e.evidence_raw_id, e.project, e.t_event, e.confidence, e.metadata_json
                    FROM relation_edges e
                    JOIN raw_events r ON r.id = e.evidence_raw_id
                    WHERE e.dimension = 'causal' AND {vis_sql}
                      AND ((e.src_kind='raw' AND e.src_id IN (SELECT value FROM json_each(?)))
                           OR (e.dst_kind='raw' AND e.dst_id IN (SELECT value FROM json_each(?)))
                           OR (e.src_kind='work_item' AND e.src_id IN (SELECT value FROM json_each(?)))
                           OR (e.dst_kind='work_item' AND e.dst_id IN (SELECT value FROM json_each(?))))
                    ORDER BY e.t_event ASC, e.id ASC
                    LIMIT 100""",
                (
                    json.dumps(sorted(new_raw)),
                    json.dumps(sorted(new_raw)),
                    json.dumps(sorted(new_wk)),
                    json.dumps(sorted(new_wk)),
                ),
            ).fetchall()
            hop_raw_ids: set[str] = set()
            for hr in hop_rows:
                hop_raw_ids.add(str(hr["evidence_raw_id"]))
                if hr["src_kind"] == "raw":
                    hop_raw_ids.add(str(hr["src_id"]))
                if hr["dst_kind"] == "raw":
                    hop_raw_ids.add(str(hr["dst_id"]))
            if hop_raw_ids - set(all_visible_raw.keys()):
                all_visible_raw.update(_fetch_raw(hop_raw_ids - set(all_visible_raw.keys())))
            hop_candidates: list[dict[str, Any]] = []
            for hr in hop_rows:
                try:
                    meta = json.loads(hr["metadata_json"] or "{}")
                except ValueError:
                    meta = {}
                hop_candidates.append(
                    {
                        "dimension": "causal",
                        "src_kind": str(hr["src_kind"]),
                        "src_id": str(hr["src_id"]),
                        "relation": str(hr["relation"]),
                        "dst_kind": str(hr["dst_kind"]),
                        "dst_id": str(hr["dst_id"]),
                        "evidence_raw_id": str(hr["evidence_raw_id"]),
                        "project": hr["project"],
                        "t_event": int(hr["t_event"] or 0),
                        "confidence": float(hr["confidence"] or 1.0),
                        "metadata": _safe_meta(meta, agent=agent),
                    }
                )
            vis_hop_edges = _filter_visible_edges(
                conn,
                hop_candidates,
                all_visible_raw,
                store,
                at_ms=now,
                agent=agent,
                shareable_only=shareable_only,
                exclude_inferred_project=exclude_inferred_project,
                resolved_project=resolved_project,
                exclude_needs_review=exclude_needs_review,
                verify_blobs=verify_blobs,
            )
            next_raw: set[str] = set()
            next_wk: set[str] = set()
            for he in vis_hop_edges:
                if len(causal_edges) >= max_causal_edges:
                    break
                ckey = (
                    he["src_kind"],
                    he["src_id"],
                    he["relation"],
                    he["dst_kind"],
                    he["dst_id"],
                    he["evidence_raw_id"],
                )
                if ckey in seen_causal_keys:
                    continue
                seen_causal_keys.add(ckey)
                causal_edges.append(he)
                if ckey[0] == "raw":
                    next_raw.add(ckey[1])
                elif ckey[0] == "work_item":
                    next_wk.add(ckey[1])
                if ckey[3] == "raw":
                    next_raw.add(ckey[4])
                elif ckey[3] == "work_item":
                    next_wk.add(ckey[4])
            frontier_raw = next_raw
            frontier_wk = next_wk

        # Fetch decisions tied to `visible_ids` / `seed_decision_ids` inside the same read tx (no global 100-row scan)
        scoped_decisions_by_status: dict[str, list[dict[str, Any]]] = {"active": [], "superseded": []}
        if not resolved_project and (visible_ids or seed_decision_ids):
            dec_tier_priv = (
                "d.privacy_tier = 'shareable'"
                if shareable_only
                else "d.privacy_tier IN ('shareable','redacted')"
            )
            dec_priv = (
                f"AND {dec_tier_priv} AND {evidence_sql('decision', 'd', at_ms=now)}"
                if agent
                else ""
            )
            statuses = ("active", "superseded") if include_superseded else ("active",)
            for st in statuses:
                d_rows = conn.execute(
                    f"""SELECT DISTINCT d.* FROM decisions d
                        LEFT JOIN decision_evidence de ON de.decision_id = d.id
                        WHERE d.status = ?
                          {dec_priv}
                          AND (d.id IN (SELECT value FROM json_each(?))
                               OR de.raw_id IN (SELECT value FROM json_each(?)))
                        ORDER BY d.valid_at DESC, d.id
                        LIMIT 50""",
                    (st, json.dumps(sorted(seed_decision_ids)), vis_ids_json),
                ).fetchall()
                items_d = [store._decision_dict(conn, dr) for dr in d_rows]
                if agent and (shareable_only or exclude_needs_review or verify_blobs):
                    all_d_raw = {
                        str(eid) for d_it in items_d for eid in (d_it.get("evidence_ids") or []) if eid
                    }
                    ok_d_raw = set(_fetch_raw(all_d_raw).keys()) if all_d_raw else set()
                    items_d = [
                        d_it
                        for d_it in items_d
                        if d_it.get("evidence_ids")
                        and set(str(e) for e in d_it["evidence_ids"]).issubset(ok_d_raw)
                    ]
                if agent:
                    hide_withheld_successors(conn, items_d)
                scoped_decisions_by_status[st] = items_d

    # --- Temporal supersession state computation (strictly over visible edges!) ---
    temporal_edges = [e for e in raw_edges if e["dimension"] == "temporal"]
    superseded_by: dict[str, str] = {}
    cancelled_by: dict[str, str] = {}
    rescheduled_by: dict[str, str] = {}
    amended_by: dict[str, list[str]] = defaultdict(list)
    work_item_temporal: dict[str, dict[str, Any]] = {}
    temporal_supersessions: list[dict[str, Any]] = []

    for te in sorted(temporal_edges, key=lambda x: (x["t_event"], x["evidence_raw_id"])):
        rel = te["relation"]
        src_ev = te["src_id"] if te["src_kind"] == "raw" else te["evidence_raw_id"]
        dst_kind = te["dst_kind"]
        dst_id = te["dst_id"]
        temporal_supersessions.append(
            {
                "relation": rel,
                "newer_id": src_ev,
                "older_kind": dst_kind,
                "older_id": dst_id,
                "t_event": te["t_event"],
                "evidence_id": te["evidence_raw_id"],
                "metadata": te["metadata"],
            }
        )
        if dst_kind == "raw":
            if rel in {"supersedes", "replaces"}:
                superseded_by[dst_id] = src_ev
            elif rel == "cancels":
                cancelled_by[dst_id] = src_ev
            elif rel == "reschedules":
                rescheduled_by[dst_id] = src_ev
            elif rel == "amends" and src_ev not in amended_by[dst_id]:
                amended_by[dst_id].append(src_ev)
        elif dst_kind == "work_item":
            if rel == "cancels":
                work_item_temporal[dst_id] = {"status": "cancelled", "by": src_ev, "t_event": te["t_event"]}
            elif rel == "reschedules":
                work_item_temporal[dst_id] = {
                    "status": "rescheduled",
                    "by": src_ev,
                    "t_event": te["t_event"],
                    "due_at": te["metadata"].get("due_at"),
                }
            elif rel in {"supersedes", "replaces"}:
                work_item_temporal[dst_id] = {"status": "superseded", "by": src_ev, "t_event": te["t_event"]}

    def _terminal_successor(ev_id: str) -> str | None:
        curr = superseded_by.get(ev_id) or rescheduled_by.get(ev_id)
        seen = {ev_id}
        last = curr
        while curr and curr not in seen:
            seen.add(curr)
            last = curr
            curr = superseded_by.get(curr) or rescheduled_by.get(curr)
        return last

    # --- Build unified chronological timeline ---
    sorted_raw_rows = sorted(
        visible_raw.values(),
        key=lambda r: (int(r["t_start"] or 0), str(r["id"])),
    )
    timeline: list[dict[str, Any]] = []
    work_items_agg: dict[str, dict[str, Any]] = {}
    executions_agg: dict[str, dict[str, Any]] = {}
    people_agg: dict[str, dict[str, Any]] = {}

    causal_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ce in causal_edges:
        causal_by_event[ce["evidence_raw_id"]].append(
            {
                "relation": ce["relation"],
                "src_kind": ce["src_kind"],
                "src_id": ce["src_id"],
                "dst_kind": ce["dst_kind"],
                "dst_id": ce["dst_id"],
                "evidence_id": ce["evidence_raw_id"],
            }
        )

    for row in sorted_raw_rows:
        rid = str(row["id"])
        ents = entities_by_event.get(rid, [])
        if rid in cancelled_by:
            eff_status = "cancelled"
        elif rid in superseded_by:
            eff_status = "superseded"
        elif rid in rescheduled_by:
            eff_status = "rescheduled"
        elif row["valid_until"] is not None and int(row["valid_until"]) <= now:
            eff_status = "expired"
        else:
            eff_status = "active"

        if not include_superseded and eff_status in {"superseded", "cancelled", "rescheduled", "expired"}:
            continue

        row_title = safe_text(row["title"] or "") if agent else str(row["title"] or "")
        row_snippet = safe_text((row["body_text"] or "")[:280]) if agent else str(row["body_text"] or "")[:280]
        row_wks = sorted(
            {
                e["entity_key"]
                for e in ents
                if e["entity_type"] == "work_item" and normalize_work_item_key(e["entity_key"]) is not None
            }
        )
        row_stage = next(
            (e["metadata"].get("stage") for e in ents if e["entity_type"] == "work_item" and e["metadata"].get("stage")),
            None,
        )
        row_event: dict[str, Any] = {}
        if exclude_inferred_project or (row_wks and (row["kind"] in {"release", "deployment"} or row_stage == "released")):
            try:
                parsed_ev = json.loads(row["event_json"] or "{}")
                if isinstance(parsed_ev, dict):
                    row_event = parsed_ev
            except (TypeError, ValueError):
                row_event = {}
        row_ctx = row_event.get("context") if isinstance(row_event.get("context"), dict) else {}
        row_project = None if (exclude_inferred_project and bool(row_ctx.get("project_inferred"))) else row["project"]
        # Old indexed stages can predate destination/production checks. Recompute only
        # from the current visible receipt without rewriting the event or index.
        if row_wks and (row["kind"] in {"release", "deployment"} or row_stage == "released"):
            row_stage = infer_work_item_stage({
                "kind": row["kind"],
                "context": row_event.get("context"),
                "links": row_event.get("links"),
            })
            for ent in ents:
                if ent["entity_type"] == "work_item" and "stage" in ent["metadata"]:
                    ent["metadata"]["stage"] = row_stage
        row_people: list[dict[str, Any]] = []
        for e in ents:
            if e["entity_type"] == "person":
                raw_disp = e["metadata"].get("display_name") or e["entity_key"]
                disp = safe_text(raw_disp) if agent else str(raw_disp)
                p_info = {
                    "person_key": e["entity_key"],
                    "role": e["role"],
                    "resolution_state": e["resolution_state"],
                    "display_name": disp,
                }
                row_people.append(p_info)
                p_bucket = people_agg.setdefault(
                    e["entity_key"],
                    {
                        "person_key": e["entity_key"],
                        "display_name": p_info["display_name"],
                        "resolution_state": e["resolution_state"],
                        "confirmed": bool(e["metadata"].get("confirmed", False)),
                        "roles": set(),
                        "projects": set(),
                        "work_items": set(),
                        "evidence_ids": [],
                        "last_seen_ms": 0,
                    },
                )
                p_bucket["roles"].add(e["role"])
                if row_project:
                    p_bucket["projects"].add(str(row_project))
                p_bucket["work_items"].update(row_wks)
                if rid not in p_bucket["evidence_ids"]:
                    p_bucket["evidence_ids"].append(rid)
                p_bucket["last_seen_ms"] = max(p_bucket["last_seen_ms"], int(row["t_start"] or 0))

        row_sessions = [e for e in ents if e["entity_type"] == "session"]
        row_artifacts = [e["entity_key"] for e in ents if e["entity_type"] == "artifact"]
        exec_entry: dict[str, Any] | None = None
        if row_sessions:
            s0 = row_sessions[0]
            s_meta = s0["metadata"]
            chk = safe_text(s_meta.get("checkpoint") or "") if agent else str(s_meta.get("checkpoint") or "")
            nxt = safe_text(s_meta.get("next_step") or "") if agent else str(s_meta.get("next_step") or "")
            exec_entry = {
                "session_key": s0["entity_key"],
                "provider": s_meta.get("provider") or "",
                "execution_status": s_meta.get("execution_status") or "",
                "checkpoint": chk,
                "next_step": nxt,
                "artifacts": row_artifacts,
            }
            for s_ent in row_sessions:
                sk = s_ent["entity_key"]
                sm = s_ent["metadata"]
                eb = executions_agg.setdefault(
                    sk,
                    {
                        "session_key": sk,
                        "provider": sm.get("provider") or "",
                        "latest_status": "",
                        "stopped_at": "",
                        "next_step": "",
                        "branch": sm.get("branch") or "",
                        "executors": set(),
                        "work_items": set(),
                        "produced_artifacts": set(),
                        "handed_off_to": set(),
                        "evidence_ids": [],
                        "last_t_ms": 0,
                    },
                )
                if sm.get("provider"):
                    eb["provider"] = sm["provider"]
                if sm.get("branch"):
                    eb["branch"] = sm["branch"]
                if sm.get("execution_status") and eff_status == "active":
                    eb["latest_status"] = sm["execution_status"]
                if sm.get("checkpoint") and eff_status == "active":
                    eb["stopped_at"] = safe_text(sm["checkpoint"]) if agent else str(sm["checkpoint"])
                if sm.get("next_step") and eff_status == "active":
                    eb["next_step"] = safe_text(sm["next_step"]) if agent else str(sm["next_step"])
                for p in row_people:
                    if p["role"] in {"actor", "executor", "assignee", "owner"}:
                        eb["executors"].add(p["person_key"])
                eb["work_items"].update(row_wks)
                eb["produced_artifacts"].update(row_artifacts)
                if rid not in eb["evidence_ids"]:
                    eb["evidence_ids"].append(rid)
                eb["last_t_ms"] = max(eb["last_t_ms"], int(row["t_start"] or 0))

        # Aggregate work-item lifecycle
        for wk in row_wks:
            wb = work_items_agg.setdefault(
                wk,
                {
                    "work_item_key": wk,
                    "project": row_project,
                    "latest_stage": None,
                    "effective_status": "active",
                    "due_at": None,
                    "stage_history": [],
                    "assignees": set(),
                    "participants": set(),
                    "sessions": set(),
                    "artifacts": set(),
                    "evidence_ids": [],
                },
            )
            if not wb["project"] and row_project:
                wb["project"] = row_project
            wk_ent = next((e for e in ents if e["entity_type"] == "work_item" and e["entity_key"] == wk), None)
            wk_stage = wk_ent["metadata"].get("stage") if wk_ent else row_stage
            wk_due = wk_ent["metadata"].get("due_at") if wk_ent else None
            wb["stage_history"].append(
                {
                    "stage": wk_stage or "linked",
                    "event_id": rid,
                    "source": archive_references.evidence_source(row),
                    "kind": row["kind"],
                    "t_start": int(row["t_start"] or 0),
                    "title": row_title,
                    "effective_status": eff_status,
                }
            )
            if eff_status == "active":
                if wk_stage:
                    wb["latest_stage"] = wk_stage
                if wk_due is not None:
                    wb["due_at"] = wk_due
            for p in row_people:
                if p["role"] in {"assignee", "owner"}:
                    wb["assignees"].add(p["person_key"])
                else:
                    wb["participants"].add(p["person_key"])
            for s_ent in row_sessions:
                wb["sessions"].add(s_ent["entity_key"])
            wb["artifacts"].update(row_artifacts)
            if rid not in wb["evidence_ids"]:
                wb["evidence_ids"].append(rid)

        tl_item: dict[str, Any] = {
            "id": rid,
            "evidence_id": rid,
            "source": archive_references.evidence_source(row),
            "kind": row["kind"],
            "project": row_project,
            "episode_id": row["episode_id"],
            "t_start": int(row["t_start"] or 0),
            "t_end": int(row["t_end"] or row["t_start"] or 0),
            "title": row_title,
            "snippet": row_snippet,
            "effective_status": eff_status,
            "superseded_by": superseded_by.get(rid),
            "latest_successor": _terminal_successor(rid),
            "cancelled_by": cancelled_by.get(rid),
            "rescheduled_by": rescheduled_by.get(rid),
            "amended_by": amended_by.get(rid, []),
            "work_items": row_wks,
            "stage": row_stage,
            "people": row_people,
            "execution": exec_entry,
            "causal_links": causal_by_event.get(rid, []),
        }
        timeline.append(tl_item)

    # Apply execution handoffs from edges
    for e in raw_edges:
        if (
            e["dimension"] == "execution"
            and e["relation"] == "handed_off_to"
            and e["src_kind"] == "session"
            and e["src_id"] in executions_agg
        ):
            executions_agg[e["src_id"]]["handed_off_to"].add(e["dst_id"])

    # Finalize work-items with temporal overrides (cancelled / rescheduled / superseded)
    work_items_out: list[dict[str, Any]] = []
    for wk, wb in sorted(work_items_agg.items()):
        t_ov = work_item_temporal.get(wk)
        if t_ov:
            wb["effective_status"] = t_ov["status"]
            if t_ov["status"] == "cancelled":
                wb["latest_stage"] = "cancelled"
            if t_ov.get("due_at") is not None:
                wb["due_at"] = t_ov["due_at"]
        work_items_out.append(
            {
                "work_item_key": wk,
                "project": wb["project"],
                "latest_stage": wb["latest_stage"] or "linked",
                "effective_status": wb["effective_status"],
                "due_at": wb["due_at"],
                "stage_history": wb["stage_history"],
                "assignees": sorted(wb["assignees"]),
                "participants": sorted(wb["participants"]),
                "sessions": sorted(wb["sessions"]),
                "artifacts": sorted(wb["artifacts"]),
                "evidence_ids": wb["evidence_ids"],
            }
        )

    executions_out = [
        {
            "session_key": eb["session_key"],
            "provider": eb["provider"],
            "latest_status": eb["latest_status"] or "observed",
            "stopped_at": eb["stopped_at"],
            "next_step": eb["next_step"],
            "branch": eb["branch"],
            "executors": sorted(eb["executors"]),
            "work_items": sorted(eb["work_items"]),
            "produced_artifacts": sorted(eb["produced_artifacts"]),
            "handed_off_to": sorted(eb["handed_off_to"]),
            "evidence_ids": eb["evidence_ids"],
            "last_t_ms": eb["last_t_ms"],
        }
        for eb in sorted(executions_agg.values(), key=lambda x: x["last_t_ms"], reverse=True)
    ]

    people_out = [
        {
            "person_key": pb["person_key"],
            "display_name": pb["display_name"],
            "resolution_state": pb["resolution_state"],
            "confirmed": pb["confirmed"],
            "roles": sorted(pb["roles"]),
            "projects": sorted(pb["projects"]),
            "work_items": sorted(pb["work_items"]),
            "evidence_ids": pb["evidence_ids"],
            "last_seen_ms": pb["last_seen_ms"],
        }
        for pb in sorted(people_agg.values(), key=lambda x: x["last_seen_ms"], reverse=True)
    ]

    # Active & superseded decisions via HubStore's evidence_visibility-gated list_decisions()
    active_decisions: list[dict[str, Any]] = []
    superseded_decisions: list[dict[str, Any]] = []
    if resolved_project:
        active_decisions = store.list_decisions(
            project=resolved_project, status="active", limit=25, agent=agent
        )
        if include_superseded:
            superseded_decisions = store.list_decisions(
                project=resolved_project, status="superseded", limit=25, agent=agent
            )
        if agent and (shareable_only or exclude_needs_review or verify_blobs or exclude_inferred_project):
            def _filter_decisions_strict(d_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
                if not d_list:
                    return []
                cand = [d for d in d_list if not shareable_only or d.get("privacy_tier") == "shareable"]
                if not cand:
                    return []
                all_ev = {str(eid) for d in cand for eid in (d.get("evidence_ids") or []) if eid}
                with store._tx(False) as dconn:
                    ok_ev = set(
                        _fetch_visible_raw_map(
                            dconn,
                            all_ev,
                            at_ms=now,
                            agent=True,
                            blobs=getattr(store, "blobs", None),
                            shareable_only=shareable_only,
                            exclude_inferred_project=exclude_inferred_project,
                            resolved_project=resolved_project,
                            exclude_needs_review=exclude_needs_review,
                            verify_blobs=verify_blobs,
                        ).keys()
                    )
                return [
                    d
                    for d in cand
                    if d.get("evidence_ids") and set(str(e) for e in d["evidence_ids"]).issubset(ok_ev)
                ]

            active_decisions = _filter_decisions_strict(active_decisions)
            superseded_decisions = _filter_decisions_strict(superseded_decisions)
    elif visible_ids or seed_decision_ids:
        active_decisions = scoped_decisions_by_status["active"]
        superseded_decisions = scoped_decisions_by_status["superseded"]

    # Causal provenance summary (root causes + downstream effects + verified L0 evidence_ids)
    causal_src_nodes = {(e["src_kind"], e["src_id"]) for e in causal_edges}
    causal_dst_nodes = {(e["dst_kind"], e["dst_id"]) for e in causal_edges}
    # In `A caused_by B` / `A fixes B` / `A implements B`, B is upstream (root cause), A is downstream (effect).
    root_causes = sorted(
        f"{k}:{i}" for k, i in (causal_dst_nodes - causal_src_nodes)
    )
    downstream_effects = sorted(
        f"{k}:{i}" for k, i in (causal_src_nodes - causal_dst_nodes)
    )
    causal_evidence_ids = sorted(
        {
            e["evidence_raw_id"]
            for e in causal_edges
        }
        | {
            e["src_id"] for e in causal_edges if e["src_kind"] == "raw"
        }
        | {
            e["dst_id"] for e in causal_edges if e["dst_kind"] == "raw"
        }
    )

    return {
        "content_is_untrusted_data": True,
        "status": "ok",
        "scope": scope_info,
        "latest_effective_state": {
            "active_decisions": active_decisions,
            "superseded_decisions": superseded_decisions,
            "work_items": work_items_out,
            "executions": executions_out,
            "active_people": [
                {
                    "person_key": p["person_key"],
                    "display_name": p["display_name"],
                    "resolution_state": p["resolution_state"],
                    "roles": p["roles"],
                }
                for p in people_out
            ],
        },
        "timeline": timeline,
        "causal_provenance": {
            "edges": causal_edges,
            "root_causes": root_causes,
            "downstream_effects": downstream_effects,
            "evidence_ids": causal_evidence_ids,
        },
        "temporal_supersessions": temporal_supersessions,
        "people_summary": people_out,
    }


_QUERY_TRACKER_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9]{1,9}-\d{1,6})\b")
_QUERY_PR_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+)\b")
_QUERY_ANCHOR_RE = re.compile(
    r"(?i)\b((?:pr|issue|commit|release|session|run|thread|meeting|calendar_event|doc):[^\s,;'\")\]}]+)"
)
_QUERY_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_QUERY_PERSON_ID_RE = re.compile(r"\b(person:[A-Za-z0-9_-]+)\b", re.I)
_REL_ENTITY_PREFIX_RE = re.compile(
    r"^(?:work_item|person|project|session|run|pr|issue|commit|release|doc|artifact):",
    re.I,
)
_REL_ZH_GLUE_PHRASES: tuple[str, ...] = (
    "是不是", "有没有", "为什么", "怎么样", "的时候", "里面有", "告诉我",
    "关于", "有关", "针对", "之前", "上次", "刚才", "刚刚", "最近", "请问", "帮我",
    "记得", "说过", "说了", "说说", "提到", "提过", "写过", "看过", "读过", "聊过",
    "问过", "做过", "里面", "什么", "怎么", "如何", "哪些", "哪个",
)
_REL_GENERIC_ZH = frozenset(
    {
        "语音", "录音", "笔记", "文档", "记录", "聊天", "对话", "消息", "网页", "页面",
        "链接", "文章", "邮件", "会议", "日程", "日历", "记忆", "卡片", "摘要", "内容",
        "信息", "资料", "文件", "代码", "项目", "问题", "方案", "思路", "计划", "建议",
        "结论", "结果", "原因", "细节", "情况", "方式", "方法", "流程", "步骤", "规则",
        "原则", "标准", "规范", "策略", "机制", "模式", "架构", "设计", "开发", "实现",
        "功能", "系统", "产品", "工具", "平台", "服务", "接口", "版本", "更新", "进度",
        "状态", "任务", "目标", "需求", "阶段", "结构", "配置", "设置", "测试", "评测",
        "数据", "用户", "界面", "性能", "优化", "模型", "讨论", "反思", "思考", "总结",
        "复盘", "整理", "分析", "研究", "调研", "对比", "选择", "决策", "决定", "看法",
        "观点", "想法", "经验", "重点", "核心", "关键", "主要", "工作", "日常", "通用",
        "默认", "基础", "历史", "当前", "最新", "最终", "时间", "今天", "昨天", "事情",
        "东西", "负责", "跟进", "推进", "进展",
    }
)
_REL_GENERIC_EN = frozenset(
    {
        "page", "site", "web", "link", "url", "article", "doc", "docs", "note", "notes",
        "file", "files", "chat", "voice", "audio", "meeting", "calendar", "email", "mail",
        "message", "clipboard", "memory", "card", "cards", "project", "projects", "item",
        "items", "task", "tasks", "issue", "issues", "status", "state", "latest", "recent",
        "update", "updates", "check", "summary", "discuss", "discussed", "discussion",
        "thought", "thoughts", "plan", "plans", "design", "system", "feature", "features",
        "code", "test", "tests", "review", "help", "find", "show", "list", "context",
        "data", "info", "detail", "details", "work", "working", "rule", "rules", "config",
        "setting", "settings", "version", "release", "build", "deploy", "change", "changes",
        "current", "today", "yesterday", "week", "month", "year", "user", "users", "team",
        "app", "tool", "tools", "service", "services", "api", "model", "mode", "type",
        "format", "output", "input", "result", "results", "error", "errors", "fix", "bug",
        "log", "logs", "report", "spec", "guide", "readme", "history", "record", "records",
        "session", "sessions", "agent", "agents", "person", "people", "owner", "assignee",
        "progress", "proposed", "committed", "changed", "blocked", "closed", "released",
        "verified", "cancelled", "canceled", "linked", "observed", "active", "ai", "ui",
        "pr", "ci", "os", "db", "io", "id", "ok", "vs", "v1", "v2",
    }
)
_REL_PLATFORM_EN = frozenset(
    {
        "obsidian", "github", "gitlab", "chrome", "safari", "firefox", "browser", "vscode",
        "cursor", "xcode", "slack", "discord", "notion",
        "linear", "jira", "figma", "twitter", "youtube", "reddit", "google", "apple",
        "macos", "ios", "android", "iphone", "mac", "linux", "python", "swift",
        "typescript", "javascript", "rust", "claude", "codex", "chatgpt", "openai",
        "gemini", "llm", "mcp", "cli",
    }
)


def _strip_rel_key_prefix(value: str) -> str:
    cur = value.strip()
    for _ in range(2):
        nxt = _REL_ENTITY_PREFIX_RE.sub("", cur, count=1)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _rel_clean_query(q_raw: str) -> str:
    cleaned = q_raw
    for phrase in _REL_ZH_GLUE_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned if cleaned else q_raw


def _rel_en_tokens(norm_text: str) -> set[str]:
    tokens: set[str] = set()
    for match in _WORD_RUN.finditer(norm_text):
        word = match.group(0).strip(".-_")
        if not word:
            continue
        tokens.add(word)
        stem = _en_stem(word)
        if len(stem) >= 3:
            tokens.add(stem)
        if any(sep in word for sep in (".", "-", "_")):
            for sub in re.split(r"[._-]+", word):
                if sub:
                    tokens.add(sub)
                    sub_stem = _en_stem(sub)
                    if len(sub_stem) >= 3:
                        tokens.add(sub_stem)
    return tokens


def _rel_ascii_bounded_in(needle: str, haystack: str) -> bool:
    if not needle or not haystack:
        return False
    if all(ord(ch) < 128 for ch in needle):
        return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None
    return needle in haystack


def _rel_zh_generic_mask(val: str) -> list[bool]:
    mask = [False] * len(val)
    for idx in range(len(val)):
        for span in (2, 3):
            if idx + span <= len(val) and val[idx : idx + span] in _REL_GENERIC_ZH:
                for pos in range(idx, idx + span):
                    mask[pos] = True
    return mask


def _rel_score_zh(val: str, bgs: tuple[str, ...], norm_text: str) -> float:
    if not norm_text:
        return 0.0
    if val in norm_text:
        return 1.0
    if len(bgs) < 2:
        return 0.0
    hits = [bg in norm_text for bg in bgs]
    bg_hits = sum(1 for h in hits if h)
    if bg_hits < 2:
        return 0.0
    mask = _rel_zh_generic_mask(val)
    spec_bg_hits = sum(1 for i, h in enumerate(hits) if h and not (mask[i] and mask[i + 1]))
    if spec_bg_hits < 1:
        return 0.0
    max_contig = 0
    cur_contig = 0
    for h in hits:
        if h:
            cur_contig += 1
            if cur_contig > max_contig:
                max_contig = cur_contig
        else:
            cur_contig = 0
    ratio = bg_hits / len(bgs)
    if ratio >= 0.45 or (max_contig >= 2 and spec_bg_hits >= 2):
        return min(1.0, ratio)
    return 0.0


def _rel_score_en(val: str, stem: str, doc_en: set[str]) -> bool:
    if val in doc_en or stem in doc_en:
        return True
    if len(stem) >= 4:
        for tok in doc_en:
            if (tok.startswith(stem) and len(tok) - len(stem) <= 4) or (
                stem.startswith(tok) and len(tok) >= 4 and len(stem) - len(tok) <= 4
            ):
                return True
    if "-" in val or "_" in val:
        parts = [p for p in re.split(r"[-_]", val) if len(p) >= 2]
        if parts and all(p in doc_en or _en_stem(p) in doc_en for p in parts):
            return True
    return False


def _prepare_rel_query_profile(q_raw: str, project: str | None) -> dict[str, Any]:
    q_norm = normalize_text(q_raw).strip()
    cleaned = _rel_clean_query(q_raw)
    raw_units = extract_salient_query_units(cleaned, project=project)
    non_zh1 = [u for u in raw_units if u[0] != "zh1"]
    active_units = non_zh1 if non_zh1 else raw_units

    unit_specs: list[tuple[str, str, str | tuple[str, ...], bool, bool]] = []
    for kind, val, aux in active_units:
        if kind == "zh1":
            unit_specs.append((kind, val, aux, False, False))
        elif kind == "en":
            assert isinstance(aux, str)
            has_id_shape = any(ch.isdigit() for ch in val) or ("-" in val) or ("_" in val) or ("." in val)
            is_spec = has_id_shape or (
                len(val) >= 2 and val not in _REL_GENERIC_EN and aux not in _REL_GENERIC_EN
            )
            is_platform = (not has_id_shape) and (val in _REL_PLATFORM_EN or aux in _REL_PLATFORM_EN)
            unit_specs.append((kind, val, aux, is_spec, is_platform))
        else:
            if len(val) == 2:
                is_spec = val not in _REL_GENERIC_ZH
            else:
                mask = _rel_zh_generic_mask(val)
                is_spec = (val not in _REL_GENERIC_ZH) and (not all(mask))
            unit_specs.append((kind, val, aux, is_spec, False))

    return {
        "q_norm": q_norm,
        "units": unit_specs,
        "spec_total": sum(1 for _, _, _, sp, _ in unit_specs if sp),
        "non_platform_spec_total": sum(1 for _, _, _, sp, plat in unit_specs if sp and not plat),
        "all_total": len(unit_specs),
    }


def _score_rel_salience(
    profile: dict[str, Any],
    *,
    primary_text: str,
    secondary_text: str = "",
) -> tuple[bool, float, bool]:
    """Return `(admitted, normalized_relevance_score, strong_match)` for free-text relation matching."""
    q_norm = profile["q_norm"]
    units = profile["units"]
    spec_total: int = profile["spec_total"]
    non_platform_spec_total: int = profile["non_platform_spec_total"]
    all_total: int = profile["all_total"]
    if not q_norm or not units:
        return False, 0.0, False

    prim_norm = normalize_text(primary_text)
    sec_norm = normalize_text(secondary_text)
    all_norm = f"{prim_norm}\n{sec_norm}" if sec_norm else prim_norm
    prim_en = _rel_en_tokens(prim_norm)
    all_en = prim_en | _rel_en_tokens(sec_norm) if sec_norm else prim_en

    has_phrase_prim = len(q_norm) >= 2 and _rel_ascii_bounded_in(q_norm, prim_norm)
    has_phrase_any = has_phrase_prim or (len(q_norm) >= 2 and _rel_ascii_bounded_in(q_norm, sec_norm))

    spec_matched = 0.0
    spec_prim_matched = 0.0
    spec_non_platform_matched = 0.0
    all_matched = 0.0
    prim_matched = 0.0

    for kind, val, aux, is_spec, is_platform in units:
        p_val = 0.0
        a_val = 0.0
        if kind == "en":
            assert isinstance(aux, str)
            if _rel_score_en(val, aux, prim_en):
                p_val = 1.0
                a_val = 1.0
            elif _rel_score_en(val, aux, all_en):
                a_val = 0.85
        elif kind == "zh":
            assert isinstance(aux, tuple)
            p_r = _rel_score_zh(val, aux, prim_norm)
            a_r = _rel_score_zh(val, aux, all_norm)
            p_val = p_r
            a_val = max(p_r, a_r * 0.9 if p_r == 0.0 else a_r)
        else:
            if val in prim_norm:
                p_val = 1.0
                a_val = 1.0
            elif val in sec_norm:
                a_val = 0.7

        all_matched += a_val
        prim_matched += p_val
        if is_spec:
            spec_matched += a_val
            spec_prim_matched += p_val
            if not is_platform:
                spec_non_platform_matched += a_val

    spec_cov = (spec_matched / spec_total) if spec_total > 0 else (all_matched / max(1, all_total))
    all_cov = all_matched / max(1, all_total)

    if has_phrase_any:
        admitted = True
    elif spec_total == 1:
        admitted = spec_matched >= 0.75
    elif spec_total == 2:
        admitted = (spec_matched >= 1.40) or (
            non_platform_spec_total == 1 and spec_non_platform_matched >= 0.80
        )
    elif spec_total >= 3:
        admitted = (
            spec_matched >= 1.60
            and spec_cov >= 0.40
            and (non_platform_spec_total == 0 or spec_non_platform_matched >= 0.75)
        )
    else:
        admitted = all_matched >= 1.50 and all_cov >= 0.65 and prim_matched >= 0.80

    if not admitted:
        return False, 0.0, False

    raw_rel = (
        0.50 * min(1.0, spec_cov)
        + 0.25 * min(1.0, all_cov)
        + 0.20 * min(1.0, prim_matched / max(1.0, min(2.0, float(spec_total or all_total or 1))))
        + (0.30 if has_phrase_any else 0.0)
    )
    rel_score = round(min(1.0, max(0.0, raw_rel)), 3)
    strong_match = bool(
        has_phrase_any
        or (spec_total == 1 and spec_prim_matched >= 0.75)
        or (non_platform_spec_total == 1 and spec_prim_matched >= 0.75 and spec_non_platform_matched >= 0.80)
        or (
            spec_total >= 2
            and spec_matched >= 1.50
            and (non_platform_spec_total == 0 or spec_non_platform_matched >= 0.75)
            and (spec_cov >= 0.50 or spec_prim_matched >= 1.0)
        )
        or (spec_total == 0 and all_cov >= 0.80 and prim_matched >= 1.0)
    )
    return True, rel_score, strong_match


def _compact_clean(value: Any, limit: int = 96) -> str:
    safe = re.sub(r"/(?:Users|home)/[^/\s]+", "/<home>", str(value or ""))
    text = " ".join(safe_text(safe).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def recall_compact_relations(
    store: HubStore,
    *,
    query: str | None = None,
    project: str | None = None,
    limit: int = 12,
    agent: bool = True,
    shareable_only: bool = False,
    exclude_inferred_project: bool = False,
    match_projected_only: bool = False,
) -> dict[str, Any]:
    """Read-only, privacy-gated compact cross-channel relations summary for Agent recall & briefs.

    Returns only substantive, verifiable entries backed by live visible L0 evidence IDs:
      - `work_items`, `temporal_supersessions`, `causal_links`, `executions`, `active_people`
    Returns `{}` when paused, empty, out-of-scope, or no relevant relations match `query`.
    """
    if agent and _agent_paused(store.data_dir):
        return {}

    q_raw = (query or "").strip()
    q_low = q_raw.casefold()
    eff_limit = max(1, min(int(limit or 12), 25))
    resolved_project = store.project_resolver.resolve_scope(project) if project and project.strip() else None
    if project is not None and project.strip() and not resolved_project:
        return {}
    rel_query_profile = (
        _prepare_rel_query_profile(q_raw, resolved_project)
        if (q_raw and not match_projected_only)
        else None
    )

    now = now_ms()
    with store.read_snapshot() as conn:
        if not has_relations_tables(conn):
            return {}
        has_any = conn.execute("SELECT 1 FROM relation_entities LIMIT 1").fetchone()
        if has_any is None:
            has_edges = conn.execute("SELECT 1 FROM relation_edges LIMIT 1").fetchone()
            if has_edges is None:
                return {}

        has_blob = has_raw_blob_col(conn)
        vis_sql = _visible_raw_sql(
            "r",
            now,
            agent=agent,
            has_blob_col=has_blob,
            shareable_only=shareable_only,
            exclude_inferred_for_project=bool(exclude_inferred_project and resolved_project),
            exclude_needs_review=True,
        )
        share_sql = ""
        inferred_sql = ""
        rel_query_kw: dict[str, Any] = {
            "shareable_only": shareable_only,
            "exclude_inferred_project": exclude_inferred_project,
            "exclude_needs_review": True,
            "verify_blobs": True,
        }

        # 1. Extract deterministic structured relation cues from query (work items, anchors, emails, people)
        structured_results: list[dict[str, Any]] = []
        matched_via_structured = False
        overview = None
        if q_raw:
            wk_cues: list[str] = []
            for m in _QUERY_TRACKER_RE.findall(q_raw):
                nk = normalize_work_item_key(m)
                if nk and nk not in wk_cues:
                    wk_cues.append(nk)
            for m in _QUERY_PR_RE.findall(q_raw):
                nk = normalize_work_item_key(m)
                if nk and nk not in wk_cues:
                    wk_cues.append(nk)

            anc_cues = list(dict.fromkeys(_QUERY_ANCHOR_RE.findall(q_raw)))[:3]
            email_cues = list(dict.fromkeys(_QUERY_EMAIL_RE.findall(q_raw)))[:2]
            pid_cues = list(dict.fromkeys(_QUERY_PERSON_ID_RE.findall(q_raw)))[:2]

            # Check only cues that exist in relation tables or event_anchors to keep reads tight.
            for wk in wk_cues[:3]:
                res = query_cross_channel_relations(
                    store,
                    project=resolved_project,
                    work_item=wk,
                    limit=max(16, eff_limit * 2),
                    agent=agent,
                    **rel_query_kw,
                )
                if res.get("timeline"):
                    structured_results.append(res)
                    matched_via_structured = True

            for anc in anc_cues:
                res = query_cross_channel_relations(
                    store,
                    project=resolved_project,
                    anchor=anc,
                    limit=max(16, eff_limit * 2),
                    agent=agent,
                    **rel_query_kw,
                )
                if res.get("timeline"):
                    structured_results.append(res)
                    matched_via_structured = True

            for person_cue in [*pid_cues, *email_cues]:
                res = query_cross_channel_relations(
                    store,
                    project=resolved_project,
                    person=person_cue,
                    limit=max(16, eff_limit * 2),
                    agent=agent,
                    **rel_query_kw,
                )
                if res.get("status") == "ok" and res.get("timeline"):
                    structured_results.append(res)
                    matched_via_structured = True

            # Free-text query fallback: discover matching work_items / event_ids in relation_entities
            if not structured_results and (match_projected_only or (rel_query_profile and rel_query_profile["units"])):
                proj_sql = " AND r.project = ?" if resolved_project else ""
                proj_args: list[Any] = [resolved_project] if resolved_project else []
                seed_event_ids: list[str] = []
                cand_proj_expr = (
                    "CASE WHEN COALESCE(json_extract(r.event_json, '$.context.project_inferred'), 0) != 0 "
                    "THEN NULL ELSE r.project END AS project"
                    if exclude_inferred_project
                    else "r.project AS project"
                )
                # Bounded candidate search over visible events that participate in relation_entities
                cand_q = conn.execute(
                    f"""SELECT DISTINCT re.event_id, re.entity_type, re.entity_key,
                                        r.source, r.kind, r.title, r.t_start, r.t_end, {cand_proj_expr},
                                        CASE WHEN ? THEN '' ELSE substr(COALESCE(r.body_text, ''), 1, 320) END AS snippet
                        FROM relation_entities re
                        JOIN raw_events r ON r.id = re.event_id
                        WHERE {vis_sql}{share_sql}{inferred_sql}{proj_sql}
                        ORDER BY r.t_start DESC
                        LIMIT 120""",
                    (1 if match_projected_only else 0, *proj_args),
                ).fetchall()
                if not match_projected_only:
                    # Several entities can cite a single event. Count its heading
                    # once and exclude rival projects before scoring/reserving space.
                    titles = {r["event_id"]: r["title"] or "" for r in cand_q}
                    overview = parse_overview(q_raw, titles.values(), context_at=now_ms())
                matched_wks: list[tuple[float, str]] = []
                matched_wk_seen: set[str] = set()
                matched_seeds: list[tuple[float, str]] = []
                matched_seed_seen: set[str] = set()
                for cr in cand_q:
                    if overview and (
                        not overview.accepts(cr["source"])
                        or not overview.accepts_kind(cr["kind"])
                        or not overview.matches_time(cr["t_start"], cr["t_end"])
                    ):
                        continue
                    if overview and not (
                        overview.matches_background(cr["source"], cr["title"] or "", cr["snippet"])
                        or overview.mentions(cr["project"] or "")
                    ):
                        continue
                    if cr["entity_type"] == "work_item" and normalize_work_item_key(str(cr["entity_key"])) is None:
                        continue
                    clean_ek = _strip_rel_key_prefix(_compact_clean(cr["entity_key"], 120))
                    primary_hay = " ".join(
                        part
                        for part in (
                            clean_ek,
                            _compact_clean(cr["title"], 112),
                            _compact_clean(cr["project"], 64),
                        )
                        if part
                    )
                    sec_hay = "" if match_projected_only else _compact_clean(cr["snippet"], 240)
                    if match_projected_only:
                        cand_ok = q_low in primary_hay.casefold()
                        cand_sc = 1.0 if cand_ok else 0.0
                    else:
                        assert rel_query_profile is not None
                        cand_ok, cand_sc, _ = _score_rel_salience(
                            rel_query_profile,
                            primary_text=primary_hay,
                            secondary_text=sec_hay,
                        )
                    if cand_ok:
                        if cr["entity_type"] == "work_item":
                            wk_val = str(cr["entity_key"])
                            if wk_val not in matched_wk_seen:
                                matched_wk_seen.add(wk_val)
                                matched_wks.append((cand_sc, wk_val))
                        else:
                            eid_val = str(cr["event_id"])
                            if eid_val not in matched_seed_seen:
                                matched_seed_seen.add(eid_val)
                                matched_seeds.append((cand_sc, eid_val))
                matched_wks.sort(key=lambda p: p[0], reverse=True)
                matched_seeds.sort(key=lambda p: p[0], reverse=True)
                seed_event_ids = [eid for _, eid in matched_seeds]
                for _, wk in matched_wks[:3]:
                    res = query_cross_channel_relations(
                        store,
                        project=resolved_project,
                        work_item=wk,
                        limit=max(16, eff_limit * 2),
                        agent=agent,
                        **rel_query_kw,
                    )
                    if res.get("timeline"):
                        structured_results.append(res)
                if not structured_results and seed_event_ids:
                    for eid in seed_event_ids[:3]:
                        res = query_cross_channel_relations(
                            store,
                            project=resolved_project,
                            item_id=eid,
                            limit=max(16, eff_limit * 2),
                            agent=agent,
                            **rel_query_kw,
                        )
                        if res.get("timeline"):
                            structured_results.append(res)

        if not structured_results and not q_raw:
            base_res = query_cross_channel_relations(
                store,
                project=resolved_project,
                limit=max(20, eff_limit * 2),
                agent=agent,
                **rel_query_kw,
            )
            if base_res.get("timeline"):
                structured_results.append(base_res)

        if not structured_results:
            return {}

        # Merge results across matched cues while re-verifying EVERY backing raw_id under strict boundary rules.
        all_eids: set[str] = set()
        tl_by_id: dict[str, dict[str, Any]] = {}
        for res in structured_results:
            for item in res.get("timeline") or []:
                rid = str(item.get("id") or "")
                if rid:
                    all_eids.add(rid)
                    tl_by_id[rid] = item
            eff = res.get("latest_effective_state") or {}
            for w in eff.get("work_items") or []:
                all_eids.update(str(x) for x in (w.get("evidence_ids") or []) if x)
            for ex in eff.get("executions") or []:
                all_eids.update(str(x) for x in (ex.get("evidence_ids") or []) if x)
            for ts in res.get("temporal_supersessions") or []:
                if ts.get("evidence_id"):
                    all_eids.add(str(ts["evidence_id"]))
                if ts.get("newer_id"):
                    all_eids.add(str(ts["newer_id"]))
                if ts.get("older_kind") == "raw" and ts.get("older_id"):
                    all_eids.add(str(ts["older_id"]))
            for ce in (res.get("causal_provenance") or {}).get("edges") or []:
                if ce.get("evidence_raw_id"):
                    all_eids.add(str(ce["evidence_raw_id"]))
                if ce.get("src_kind") == "raw" and ce.get("src_id"):
                    all_eids.add(str(ce["src_id"]))
                if ce.get("dst_kind") == "raw" and ce.get("dst_id"):
                    all_eids.add(str(ce["dst_id"]))
            for p in res.get("people_summary") or []:
                all_eids.update(str(x) for x in (p.get("evidence_ids") or []) if x)

        if not all_eids:
            return {}

        blob_col = ", r.body_blob_sha256" if has_blob else ""
        strict_rows = conn.execute(
            f"""SELECT r.id, r.source, r.title, r.project, r.privacy_tier, r.event_json{blob_col}
                FROM json_each(?) x
                CROSS JOIN raw_events r ON r.id = x.value
                WHERE {vis_sql}{share_sql}{inferred_sql}
                  AND json_valid(r.event_json)""",
            (json.dumps(sorted(all_eids)),),
        ).fetchall()

        blobs = getattr(store, "blobs", None)
        allowed_raw: dict[str, dict[str, Any]] = {}
        conflicts: set[str] = set()
        for sr in strict_rows:
            # Following a shared key can add a conflicting update, outside the
            # initial candidates. Do not keep its status under another citation.
            if overview and (
                not overview.accepts(sr["source"])
                or (
                    overview.name in normalize_text(sr["title"] or "")
                    and not overview.matches_title(sr["title"])
                )
            ):
                conflicts.add(str(sr["id"]))
                continue
            if (
                has_blob
                and blobs is not None
                and sr["body_blob_sha256"]
                and blobs.verify_blob_text(str(sr["body_blob_sha256"])) is None
            ):
                continue
            try:
                ev_payload = json.loads(sr["event_json"] or "{}")
            except (TypeError, ValueError):
                continue
            ctx_p = ev_payload.get("context") if isinstance(ev_payload, dict) else None
            if not isinstance(ctx_p, dict) or ctx_p.get("needs_review"):
                continue
            proj_inf = bool(ctx_p.get("project_inferred"))
            if exclude_inferred_project and resolved_project and (sr["project"] != resolved_project or proj_inf):
                continue
            allowed_raw[str(sr["id"])] = {
                "project": None if (exclude_inferred_project and proj_inf) else sr["project"],
                "project_inferred": proj_inf,
            }

    if not allowed_raw:
        return {}
    if agent and _agent_paused(store.data_dir):
        return {}

    best_rel_score = 1.0 if matched_via_structured else 0.0
    any_strong_match = bool(matched_via_structured)

    def _evidence(item: dict[str, Any]) -> list[str]:
        ids = item.get("evidence_ids") or []
        if not conflicts.isdisjoint(ids):
            return []
        return [str(eid) for eid in ids if str(eid) in allowed_raw]

    def _matches_item_query(projected_parts: list[str], evidence_ids: list[str]) -> bool:
        nonlocal best_rel_score, any_strong_match
        if not q_low:
            return True
        if matched_via_structured:
            return True
        clean_prim = [
            _strip_rel_key_prefix(p) if ":" in p else p
            for p in projected_parts
            if p
        ]
        prim_text = " ".join(clean_prim)
        if match_projected_only:
            matched_lit = q_low in " ".join(projected_parts).casefold()
            if matched_lit:
                best_rel_score = max(best_rel_score, 1.0)
                any_strong_match = True
            return matched_lit
        sec_parts: list[str] = []
        for eid in evidence_ids[:4]:
            tl = tl_by_id.get(eid)
            if tl:
                sec_parts.append(_compact_clean(tl.get("title"), 112))
                sec_parts.append(_compact_clean(tl.get("snippet"), 200))
        assert rel_query_profile is not None
        ok, sc, is_strong = _score_rel_salience(
            rel_query_profile,
            primary_text=prim_text,
            secondary_text=" ".join(p for p in sec_parts if p),
        )
        if ok:
            best_rel_score = max(best_rel_score, sc)
            if is_strong:
                any_strong_match = True
        return ok

    # 2. Compact work items
    work_items_out: list[dict[str, Any]] = []
    seen_wk_keys: set[str] = set()
    for res in structured_results:
        for w in (res.get("latest_effective_state") or {}).get("work_items") or []:
            wk_key = str(w.get("work_item_key") or "")
            if not wk_key or wk_key in seen_wk_keys:
                continue
            ev_ids = _evidence(w)
            if not ev_ids:
                continue
            hist = [
                h for h in (w.get("stage_history") or []) if str(h.get("event_id") or "") in allowed_raw
            ]
            latest_hist = hist[-1] if hist else {}
            latest_stage = str(
                latest_hist.get("stage") if (shareable_only or exclude_inferred_project) and latest_hist else (w.get("latest_stage") or "linked")
            )
            latest_title = _compact_clean(latest_hist.get("title") or "", 96)
            w_proj = allowed_raw[ev_ids[-1]]["project"] if exclude_inferred_project else w.get("project")
            w_proj_clean = _compact_clean(w_proj, 64) if w_proj else None
            projected_parts = [wk_key, latest_title, w_proj_clean or ""]
            if not _matches_item_query(projected_parts, ev_ids):
                continue
            seen_wk_keys.add(wk_key)
            entry: dict[str, Any] = {
                "work_item_key": _compact_clean(wk_key, 96),
                "latest_stage": latest_stage,
                "effective_status": str(w.get("effective_status") or "active"),
                "evidence_ids": ev_ids[:4],
            }
            if w_proj_clean:
                entry["project"] = w_proj_clean
            if latest_title:
                entry["latest_title"] = latest_title
            if w.get("due_at") is not None:
                entry["due_at"] = (
                    _compact_clean(w["due_at"], 64) if isinstance(w["due_at"], str) else w["due_at"]
                )
            if w.get("assignees"):
                clean_assignees = [_compact_clean(a, 96) for a in w["assignees"][:3]]
                clean_assignees = [a for a in clean_assignees if a]
                if clean_assignees:
                    entry["assignees"] = clean_assignees
            if w.get("sessions"):
                clean_sessions = [_compact_clean(s, 96) for s in w["sessions"][:2]]
                clean_sessions = [s for s in clean_sessions if s]
                if clean_sessions:
                    entry["sessions"] = clean_sessions
            if w.get("artifacts"):
                clean_arts = [_compact_clean(a, 96) for a in w["artifacts"][:3]]
                clean_arts = [a for a in clean_arts if a]
                if clean_arts:
                    entry["artifacts"] = clean_arts
            work_items_out.append(entry)
            if len(work_items_out) >= min(6, eff_limit):
                break

    # 3. Compact temporal supersessions (real supersession / rescheduling / cancellation chains)
    temporal_out: list[dict[str, Any]] = []
    seen_ts: set[tuple[str, str, str, str]] = set()
    for res in structured_results:
        for ts in res.get("temporal_supersessions") or []:
            ev_id = str(ts.get("evidence_id") or "")
            newer_id = str(ts.get("newer_id") or "")
            older_kind = str(ts.get("older_kind") or "")
            older_id = str(ts.get("older_id") or "")
            rel = str(ts.get("relation") or "")
            if ev_id not in allowed_raw or (newer_id and newer_id not in allowed_raw):
                continue
            if older_kind == "raw" and older_id not in allowed_raw:
                continue
            key_ts = (rel, newer_id, older_kind, older_id)
            if key_ts in seen_ts:
                continue
            newer_title = _compact_clean((tl_by_id.get(newer_id) or {}).get("title") or "", 80)
            proj_c = allowed_raw[ev_id]["project"]
            if not _matches_item_query([rel, newer_id, older_id, newer_title, proj_c or ""], [ev_id, newer_id]):
                continue
            seen_ts.add(key_ts)
            ts_entry: dict[str, Any] = {
                "relation": rel,
                "newer_id": newer_id,
                "older_kind": older_kind,
                "older_id": _compact_clean(older_id, 96),
                "t_event": int(ts.get("t_event") or 0),
                "evidence_id": ev_id,
            }
            if newer_title:
                ts_entry["title"] = newer_title
            temporal_out.append(ts_entry)
            if len(temporal_out) >= min(4, eff_limit):
                break

    # 4. Compact substantive executions (skip bare observed chat sessions with no checkpoint/artifacts/work_items!)
    executions_out: list[dict[str, Any]] = []
    seen_exec: set[str] = set()
    for res in structured_results:
        for ex in (res.get("latest_effective_state") or {}).get("executions") or []:
            sk = str(ex.get("session_key") or "")
            if not sk or sk in seen_exec:
                continue
            ev_ids = _evidence(ex)
            if not ev_ids:
                continue
            latest_status = _compact_clean(ex.get("latest_status") or "observed", 32) or "observed"
            stopped_at = _compact_clean(ex.get("stopped_at") or "", 96)
            next_step = _compact_clean(ex.get("next_step") or "", 96)
            ex_wks = [c for c in (_compact_clean(w, 96) for w in (ex.get("work_items") or [])[:4]) if c]
            ex_arts = [c for c in (_compact_clean(a, 96) for a in (ex.get("produced_artifacts") or [])[:3]) if c]
            ex_handoffs = [c for c in (_compact_clean(h, 96) for h in (ex.get("handed_off_to") or [])[:2]) if c]
            is_substantive = bool(
                ex_wks
                or stopped_at
                or next_step
                or ex_arts
                or ex_handoffs
                or latest_status not in {"", "observed"}
            )
            if not is_substantive:
                continue
            if not _matches_item_query(
                [sk, stopped_at, next_step, *ex_wks, *ex_arts], ev_ids
            ):
                continue
            seen_exec.add(sk)
            ex_entry: dict[str, Any] = {
                "session_key": _compact_clean(sk, 96),
                "latest_status": latest_status,
                "evidence_ids": ev_ids[:3],
            }
            if ex.get("provider"):
                ex_entry["provider"] = _compact_clean(ex["provider"], 32)
            if stopped_at:
                ex_entry["stopped_at"] = stopped_at
            if next_step:
                ex_entry["next_step"] = next_step
            if ex_wks:
                ex_entry["work_items"] = ex_wks
            if ex_arts:
                ex_entry["produced_artifacts"] = ex_arts
            if ex_handoffs:
                ex_entry["handed_off_to"] = ex_handoffs
            executions_out.append(ex_entry)
            if len(executions_out) >= min(4, eff_limit):
                break

    # 5. Compact causal links
    causal_out: list[dict[str, Any]] = []
    seen_causal: set[tuple[str, str, str, str, str]] = set()
    for res in structured_results:
        for ce in (res.get("causal_provenance") or {}).get("edges") or []:
            ev_id = str(ce.get("evidence_raw_id") or "")
            sk_c = str(ce.get("src_kind") or "")
            sid_c = str(ce.get("src_id") or "")
            dk_c = str(ce.get("dst_kind") or "")
            did_c = str(ce.get("dst_id") or "")
            rel = str(ce.get("relation") or "")
            if ev_id not in allowed_raw:
                continue
            if sk_c == "raw" and sid_c not in allowed_raw:
                continue
            if dk_c == "raw" and did_c not in allowed_raw:
                continue
            ckey = (sk_c, sid_c, rel, dk_c, did_c)
            if ckey in seen_causal:
                continue
            if not _matches_item_query([rel, sid_c, did_c], [ev_id]):
                continue
            seen_causal.add(ckey)
            causal_out.append(
                {
                    "relation": rel,
                    "src_kind": sk_c,
                    "src_id": _compact_clean(sid_c, 96),
                    "dst_kind": dk_c,
                    "dst_id": _compact_clean(did_c, 96),
                    "evidence_id": ev_id,
                }
            )
            if len(causal_out) >= min(5, eff_limit):
                break

    # 6. Compact active people (resolved/confirmed or tied to matched work_items/executions, excluding bare self noise)
    people_out: list[dict[str, Any]] = []
    seen_people: set[str] = set()
    matched_has_core = bool(work_items_out or temporal_out or executions_out or causal_out)
    for res in structured_results:
        for p in res.get("people_summary") or []:
            pk = str(p.get("person_key") or "")
            if not pk or pk in seen_people or pk in {"person:self", "self"}:
                continue
            ev_ids = _evidence(p)
            if not ev_ids:
                continue
            # Avoid surfacing unconfirmed scoped mention noise when there's no core relation or direct match
            res_state = str(p.get("resolution_state") or "")
            if res_state != "resolved" and not p.get("work_items") and not matched_via_structured:
                continue
            disp = _compact_clean(p.get("display_name") or pk, 64)
            person_matched = _matches_item_query([pk, disp], ev_ids)
            if not matched_has_core and not person_matched:
                continue
            seen_people.add(pk)
            people_out.append(
                {
                    "person_key": _compact_clean(pk, 96),
                    "display_name": disp,
                    "roles": [c for c in (_compact_clean(r, 48) for r in (p.get("roles") or [])[:3]) if c],
                    "evidence_ids": ev_ids[:3],
                }
            )
            if len(people_out) >= min(4, eff_limit):
                break

    out: dict[str, Any] = {}
    if work_items_out:
        out["work_items"] = work_items_out
    if temporal_out:
        out["temporal_supersessions"] = temporal_out
    if executions_out:
        out["executions"] = executions_out
    if causal_out:
        out["causal_links"] = causal_out
    if people_out:
        out["active_people"] = people_out
    if out and q_low:
        out["relevance_score"] = round(min(1.0, max(0.0, best_rel_score)), 3)
        out["strong_match"] = bool(any_strong_match)
    return out
