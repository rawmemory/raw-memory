"""Context Hub v2 L0-L3 SQLite WAL + FTS5 Engine, Deterministic Linker & Curation Gate."""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import random
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import (
    archive_references,
    browser_discovery,
    browser_ingest,
    desktop_context,
    live_state,
    local_turns,
    replay_guards,
    voice_privacy,
    work_lifecycle,
)
from . import evidence_withdrawal as withdrawal
from . import relations as cc_relations
from .agent_catalog import catalog_entries
from .anchors import (
    canonicalize_url,
    extract_anchors,
    extract_url_host,
    is_low_signal_browser_record,
)
from .atomic_io import atomic_write_json, read_json_dict_safe
from .audio_narrative import classify_ambient_media_signal
from .blob_store import (
    FTS_CHUNK_SIZE,
    INLINE_BODY_LIMIT,
    MAX_BLOB_FTS_CHUNKS,
    MAX_FTS_CHUNKS_PER_EVENT,
    BlobStore,
    _extract_snippet_terms,
    _preamble_offsets,
    _snap_window,
    chunk_text,
    chunk_text_with_offsets,
    extract_query_centered_snippet,
)
from .browser_quality import is_placeholder
from .context_pack import (
    ContextSections,
    fit_profiles,
    format_evidence_signal_tags,
    query_targets_user_profile,
)
from .context_pack import approx_tokens as _approx_tokens
from .conversation_signals import (
    agent_episode_title,
    event_context,
    is_pseudo_self_turn,
    project_reply,
)
from .curation_health import check_generated_index, curation_funnel
from .curation_safety import derivative_allowed, eligible_annotations, review_bound_sources
from .device_identity import equivalent_device_ids
from .entity_registry import EntityRegistry
from .episode_ranking import visible_page
from .evidence_visibility import (
    Withheld,
    eligible_voice,
    episode_scope_sql,
    evidence_sql,
    has_private_evidence,
    has_raw_blob_col,
    hide_withheld_successors,
    link_scope_sql,
    lookup_only_ids,
    ordinary_source,
    raw_scope_sql,
    register_evidence_policy,
    visible_event_links,
    visible_profiles,
    withheld_project_refs,
)
from .markdown_sync import (
    MEMORY_INDEX_MAX_LINES,
    MarkdownSync,
)
from .markdown_sync import (
    render_hot_memory_index as _render_hot_memory_index,
)
from .meeting_context import (
    VOICE_CONTROL_KINDS,
    build_voice_speaker_context_bundle,
    build_voice_speaker_context_bundles,
    find_overlapping_meetings,
    find_overlapping_peer_meetings,
    find_overlapping_voice_events,
    is_meeting_candidate_row,
    is_meeting_source,
)
from .models import (
    CollectorStatusIn,
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    PrivacyRuleIn,
    PrivacyTier,
    ProjectProfileIn,
    RawEventIn,
    UserProfileIn,
    classify_transcript_verification,
    extract_signal_metadata,
    new_ulid,
    now_ms,
    strictest_tier,
)
from .privacy import (
    API_KEY_PATTERNS,
    DEFAULT_CHANNEL_POLICIES,
    HARD_SECRET_PII_TAGS,
    PRIVATE_BROWSER_KINDS,
    detect_secrets,
    extract_high_confidence_api_keys,
    privacy_is_locked,
    redact_sensitive_text,
    resolve_privacy_tier,
    sanitize_browser_source_id,
    sanitize_origin_path_url,
    sanitize_raw_event_urls,
)
from .project_resolver import (
    ProjectResolver,
    is_noise_project_slug,
    normalize_project_slug,
    project_from_path,
)
from .project_search import current_anchors, refresh_headers
from .raw_log import REVISION as ARCHIVE_REVISION
from .raw_log import RawLog
from .scene_location import agent_voice_record
from .speaker_review import automatic, spoken_notes, unconfirmed_words
from .tokenizer import (
    _WORD_RUN,
    _en_stem,
    extract_salient_query_units,
    fts_match_query,
    fts_match_query_or,
    index_tokens,
    normalize_text,
    score_query_salience,
)
from .tool_signal import (
    is_mechanical_ai_tool_record,
    mechanical_ai_tool_sql,
    query_targets_tool_trace,
)
from .voice_calendar import date_conflicts
from .voice_quality import RECORDING_TRANSPORTS, capture_score, coverage_by_windows, covered

_current_now_ms = now_ms


def _is_calendar_name_project(
    project_val: Any,
    cal_name: Any,
    list_name: Any,
) -> bool:
    """Return True when a calendar.local event's `project` merely echoes its calendar/list name."""
    raw = str(project_val or "").strip()
    if not raw:
        return False
    raw_low = raw.lower()
    raw_slug = normalize_project_slug(raw) or raw_low
    for cand in (cal_name, list_name):
        c_raw = str(cand or "").strip()
        if not c_raw:
            continue
        if raw_low == c_raw.lower():
            return True
        c_slug = normalize_project_slug(c_raw)
        if c_slug and raw_slug == c_slug:
            return True
    return False

_SECRET_PII_TAGS: tuple[str, ...] = (
    "openai_key",
    "anthropic_key",
    "github_token",
    "github_pat",
    "aws_key",
    "private_key",
    "bearer_jwt",
    "stripe_key",
    "google_api_key",
    "linear_api_key",
    "supabase_key",
    "groq_key",
    "huggingface_token",
    "perplexity_key",
    "xai_key",
    "slack_token",
)
_API_KEY_PII_TAGS: frozenset[str] = frozenset(tag for tag, _ in API_KEY_PATTERNS)
_SECRET_PII_TAGS_SQL = " OR ".join(
    f"INSTR(LOWER(COALESCE(json_extract(event_json, '$.privacy.pii_tags'), '')), '{tag}') > 0"
    for tag in _SECRET_PII_TAGS
)
_RAW_EMPTY_CONTENT_PRED_SQL = (
    "deleted = 0 AND LENGTH(TRIM(COALESCE(title, ''))) = 0 "
    "AND LENGTH(TRIM(COALESCE(body_text, ''))) = 0"
)
_RAW_SECRET_LEAK_PRED_SQL = (
    f"deleted = 0 AND privacy_tier != 'local_only' AND ({_SECRET_PII_TAGS_SQL})"
)


class HubStoreError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS raw_events (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    connector TEXT NOT NULL,
    source_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    t_start INTEGER NOT NULL,
    t_end INTEGER NOT NULL,
    t_observed INTEGER NOT NULL,
    device_id TEXT,
    actor TEXT,
    project TEXT,
    episode_id TEXT,
    privacy_tier TEXT NOT NULL,
    attention REAL,
    curation_tier TEXT,
    title TEXT NOT NULL,
    body_text TEXT NOT NULL,
    body_blob_sha256 TEXT,
    body_char_len INTEGER NOT NULL DEFAULT 0,
    locator TEXT,
    event_json TEXT,
    content_hash TEXT,
    valid_until INTEGER,
    deleted INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    UNIQUE(source, connector, source_id)
);
-- Preserve transport identities of replaced audio even after soft deletion.
CREATE TABLE IF NOT EXISTS voice_private_windows (
    source_id TEXT COLLATE NOCASE NOT NULL,
    t_start INTEGER NOT NULL,
    t_end INTEGER NOT NULL,
    PRIMARY KEY (source_id, t_start, t_end)
);
CREATE INDEX IF NOT EXISTS idx_voice_private_windows_end ON voice_private_windows(t_end);

CREATE TABLE IF NOT EXISTS voice_capture_windows (
    source_id TEXT COLLATE NOCASE NOT NULL,
    t_start INTEGER NOT NULL,
    t_end INTEGER NOT NULL,
    PRIMARY KEY (source_id, t_start, t_end)
);

CREATE TABLE IF NOT EXISTS voice_capture_aliases (
    source_id TEXT PRIMARY KEY COLLATE NOCASE,
    raw_id TEXT NOT NULL REFERENCES raw_events(id)
);

-- Preserve cross-source identity through redaction of a deleted turn. Never
-- retain the conversation text, title or native ID in the alias index.
CREATE TABLE IF NOT EXISTS ai_turn_aliases (
    alias_hash TEXT PRIMARY KEY,
    raw_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ai_alias_raw ON ai_turn_aliases(raw_id);

-- A fresh L1 omits tombstoned raw rows. Keep only opaque transport keys
-- from their L0 records so an automatic rescan cannot recreate them.
CREATE TABLE IF NOT EXISTS ai_withdrawn_keys (
    source_hash TEXT PRIMARY KEY
) WITHOUT ROWID;

-- A queue entry carries no recording content, verdict, or model output.
-- Replacing it moves an unanswered clip to the tail without revising Raw.
CREATE TABLE IF NOT EXISTS voice_review_retries (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    raw_id TEXT NOT NULL UNIQUE REFERENCES raw_events(id) ON DELETE CASCADE,
    episode_id TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_voice_retries_episode ON voice_review_retries(episode_id, seq);
CREATE TRIGGER IF NOT EXISTS clear_voice_retry
AFTER UPDATE OF revision, deleted, privacy_tier, episode_id ON raw_events
WHEN OLD.source='voice' AND (
    OLD.revision IS NOT NEW.revision OR OLD.deleted IS NOT NEW.deleted
    OR OLD.privacy_tier IS NOT NEW.privacy_tier OR OLD.episode_id IS NOT NEW.episode_id
) BEGIN
    DELETE FROM voice_review_retries WHERE raw_id=OLD.id;
END;

CREATE INDEX IF NOT EXISTS idx_voice_source_id ON raw_events(source_id COLLATE NOCASE) WHERE source='voice';
CREATE INDEX IF NOT EXISTS idx_raw_time ON raw_events(t_start DESC, id);
CREATE INDEX IF NOT EXISTS idx_raw_source_time ON raw_events(source, t_start DESC);
CREATE INDEX IF NOT EXISTS idx_raw_project_time ON raw_events(project, t_start DESC);
CREATE INDEX IF NOT EXISTS idx_raw_project_active_priv_time ON raw_events(project, privacy_tier, t_start DESC) WHERE deleted = 0;
CREATE INDEX IF NOT EXISTS idx_raw_episode_time ON raw_events(episode_id, t_start ASC);
CREATE INDEX IF NOT EXISTS idx_raw_privacy_time ON raw_events(privacy_tier, deleted, t_start DESC);
CREATE INDEX IF NOT EXISTS idx_raw_device_interval ON raw_events(device_id, source, t_start, t_end);
CREATE INDEX IF NOT EXISTS idx_raw_source_session ON raw_events(source, json_extract(event_json, '$.context.session_id'), t_end DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS raw_fts USING fts5(
    raw_id UNINDEXED,
    tokens,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE VIRTUAL TABLE IF NOT EXISTS raw_chunks_fts USING fts5(
    raw_id UNINDEXED,
    chunk_offset UNINDEXED,
    chunk_len UNINDEXED,
    tokens,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS raw_fts_rowids (
    raw_id TEXT NOT NULL,
    tbl TEXT NOT NULL,
    fts_rowid INTEGER NOT NULL,
    PRIMARY KEY(raw_id, tbl, fts_rowid)
);

CREATE TABLE IF NOT EXISTS event_anchors (
    event_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    anchor TEXT NOT NULL,
    PRIMARY KEY(event_id, anchor)
);
CREATE INDEX IF NOT EXISTS idx_anchors_anchor ON event_anchors(anchor);

CREATE TABLE IF NOT EXISTS links (
    id TEXT PRIMARY KEY,
    src_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    dst_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    relation TEXT NOT NULL,
    confidence REAL NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    method TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(src_id, dst_id, relation)
);
CREATE INDEX IF NOT EXISTS idx_links_src ON links(src_id);
CREATE INDEX IF NOT EXISTS idx_links_dst ON links(dst_id);

CREATE TABLE IF NOT EXISTS withdrawal_jobs (
    kind TEXT NOT NULL,
    item TEXT NOT NULL,
    ticket TEXT NOT NULL,
    changed_at INTEGER NOT NULL,
    PRIMARY KEY(kind, item)
);

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    overview TEXT NOT NULL DEFAULT '',
    project TEXT,
    primary_source TEXT NOT NULL,
    t_start INTEGER NOT NULL,
    t_end INTEGER NOT NULL,
    status TEXT NOT NULL,
    boundary_reason TEXT NOT NULL DEFAULT '',
    entities_json TEXT NOT NULL DEFAULT '[]',
    privacy_tier TEXT NOT NULL,
    markdown_path TEXT,
    curated_by TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_status ON episodes(status, privacy_tier, t_end DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_project ON episodes(project, t_end DESC);
CREATE INDEX IF NOT EXISTS idx_episodes_time ON episodes(t_end DESC, id);

CREATE TABLE IF NOT EXISTS episode_events (
    episode_id TEXT NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    raw_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    PRIMARY KEY(episode_id, raw_id)
);
CREATE INDEX IF NOT EXISTS idx_ep_events_raw ON episode_events(raw_id);

CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
    episode_id UNINDEXED,
    tokens,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    topic TEXT NOT NULL,
    statement TEXT NOT NULL,
    status TEXT NOT NULL,
    authority TEXT NOT NULL,
    confidence REAL NOT NULL,
    valid_at INTEGER NOT NULL,
    invalid_at INTEGER,
    superseded_by TEXT,
    privacy_tier TEXT NOT NULL,
    curated_by TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_project ON decisions(project, status, valid_at DESC);
CREATE INDEX IF NOT EXISTS idx_decisions_privacy ON decisions(privacy_tier, status, valid_at DESC);
CREATE INDEX IF NOT EXISTS idx_decisions_superseded ON decisions(superseded_by) WHERE superseded_by IS NOT NULL;

CREATE TABLE IF NOT EXISTS decision_evidence (
    decision_id TEXT NOT NULL REFERENCES decisions(id) ON DELETE CASCADE,
    raw_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    PRIMARY KEY(decision_id, raw_id)
);
CREATE INDEX IF NOT EXISTS idx_dec_ev_raw ON decision_evidence(raw_id);

CREATE VIRTUAL TABLE IF NOT EXISTS decisions_fts USING fts5(
    decision_id UNINDEXED,
    tokens,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    project TEXT,
    origin TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    privacy_tier TEXT NOT NULL,
    needs_review INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    curated_by TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_project ON memories(project, deleted, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_memories_privacy ON memories(privacy_tier, deleted, updated_at DESC);

CREATE TABLE IF NOT EXISTS memory_evidence (
    memory_id TEXT NOT NULL REFERENCES memories(id) ON DELETE CASCADE,
    raw_id TEXT NOT NULL REFERENCES raw_events(id) ON DELETE CASCADE,
    PRIMARY KEY(memory_id, raw_id)
);
CREATE INDEX IF NOT EXISTS idx_mem_ev_raw ON memory_evidence(raw_id);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    memory_id UNINDEXED,
    tokens,
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS privacy_rules (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    match_value TEXT NOT NULL,
    default_tier TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    description TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    UNIQUE(scope, match_value)
);

CREATE TABLE IF NOT EXISTS curation_runs (
    id TEXT PRIMARY KEY,
    curator_agent TEXT NOT NULL,
    episodes_count INTEGER NOT NULL DEFAULT 0,
    decisions_count INTEGER NOT NULL DEFAULT 0,
    memories_count INTEGER NOT NULL DEFAULT 0,
    links_count INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dream_diffs (
    id TEXT PRIMARY KEY,
    dream_run_key TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    change_type TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL,
    before_snapshot TEXT NOT NULL DEFAULT '',
    after_snapshot TEXT NOT NULL DEFAULT '',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    user_annotation TEXT NOT NULL DEFAULT '',
    annotated_at INTEGER,
    reverted_at INTEGER,
    created_at INTEGER NOT NULL,
    UNIQUE(dream_run_key, target_kind, target_id, change_type)
);
CREATE INDEX IF NOT EXISTS idx_dream_diffs_created ON dream_diffs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_dream_diffs_status ON dream_diffs(status, created_at DESC);

CREATE TABLE IF NOT EXISTS dream_runs (
    id TEXT PRIMARY KEY,
    run_key TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT 'manual',
    runner_kind TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'running',
    window_start_ms INTEGER,
    window_end_ms INTEGER,
    episodes_scanned INTEGER NOT NULL DEFAULT 0,
    episodes_triaged_noise INTEGER NOT NULL DEFAULT 0,
    episodes_curated INTEGER NOT NULL DEFAULT 0,
    memories_added INTEGER NOT NULL DEFAULT 0,
    decisions_added INTEGER NOT NULL DEFAULT 0,
    diffs_created INTEGER NOT NULL DEFAULT 0,
    annotations_consumed INTEGER NOT NULL DEFAULT 0,
    brief_path TEXT NOT NULL DEFAULT '',
    log_path TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    model_tier TEXT NOT NULL DEFAULT '',
    model_used TEXT NOT NULL DEFAULT '',
    plan_summary TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    thinking_tokens INTEGER NOT NULL DEFAULT 0,
    started_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_dream_runs_started ON dream_runs(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_dream_runs_key_status ON dream_runs(run_key, status);

CREATE TABLE IF NOT EXISTS collector_status (
    collector TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    items_synced INTEGER NOT NULL DEFAULT 0,
    watermark TEXT,
    message TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mobile_response_receipts (
    bridge TEXT NOT NULL,
    task_id TEXT NOT NULL,
    response_sha TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    source_sha TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY(bridge, task_id)
);

CREATE TABLE IF NOT EXISTS mobile_receipts (
    operation TEXT NOT NULL,
    subject TEXT NOT NULL,
    sent_at_ms INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    PRIMARY KEY (operation, subject)
);

CREATE TABLE IF NOT EXISTS mobile_commitment_heads (
    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
    base_revision INTEGER NOT NULL,
    last_revision INTEGER NOT NULL,
    target_version TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collector_checkpoints (
    collector TEXT NOT NULL,
    source_key TEXT NOT NULL,
    device_id TEXT NOT NULL DEFAULT '',
    inode INTEGER NOT NULL DEFAULT 0,
    file_size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    byte_offset INTEGER NOT NULL DEFAULT 0,
    content_sha256 TEXT NOT NULL DEFAULT '',
    cursor_json TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(collector, source_key)
);
CREATE INDEX IF NOT EXISTS idx_checkpoints_collector ON collector_checkpoints(collector, updated_at DESC);

CREATE TABLE IF NOT EXISTS project_profiles (
    project TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    parent_project TEXT,
    summary TEXT NOT NULL DEFAULT '',
    repos_json TEXT NOT NULL DEFAULT '[]',
    domains_json TEXT NOT NULL DEFAULT '[]',
    status_pointers_json TEXT NOT NULL DEFAULT '[]',
    tech_notes_json TEXT NOT NULL DEFAULT '[]',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    updated_by TEXT NOT NULL DEFAULT 'owner',
    needs_review INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS user_profiles (
    profile_key TEXT PRIMARY KEY,
    static_traits_json TEXT NOT NULL DEFAULT '[]',
    dynamic_focus_json TEXT NOT NULL DEFAULT '[]',
    evidence_ids_json TEXT NOT NULL DEFAULT '[]',
    updated_by TEXT NOT NULL DEFAULT 'owner',
    needs_review INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS semantic_vectors (
    item_kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    model TEXT NOT NULL,
    dim INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    vec_blob BLOB NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(item_kind, item_id, model)
);
CREATE INDEX IF NOT EXISTS idx_semvec_kind_model ON semantic_vectors(item_kind, model);

CREATE TABLE IF NOT EXISTS entity_edges (
    entity TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    episode_id TEXT NOT NULL DEFAULT '',
    weight REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY(entity, item_kind, item_id)
);
CREATE INDEX IF NOT EXISTS idx_entity_edges_item ON entity_edges(item_kind, item_id);
CREATE INDEX IF NOT EXISTS idx_entity_edges_kind_entity ON entity_edges(item_kind, entity, item_id);
""" + cc_relations.RELATIONS_SCHEMA_SQL

_HYGIENE_USER_REQUEST_PAIR_RE = re.compile(
    r"<USER_REQUEST\b[^>]*>(.*?)</USER_REQUEST>",
    re.IGNORECASE | re.DOTALL,
)
_HYGIENE_LEADING_USER_REQUEST_RE = re.compile(
    r"^\s*<USER_REQUEST\b[^>]*>[ \t]*\r?\n?",
    re.IGNORECASE,
)
_HYGIENE_TRAILING_USER_REQUEST_RE = re.compile(
    r"\r?\n?[ \t]*</USER_REQUEST\s*>\s*$",
    re.IGNORECASE,
)
_HYGIENE_STANDALONE_USER_REQUEST_RE = re.compile(
    r"(?mi)^[ \t]*</?USER_REQUEST\b[^>]*>[ \t]*(?:\r?\n|$)",
)
_HYGIENE_TITLE_PROVIDER_RE = re.compile(r"^(\[[^\]]+\]\s*)")


def _strip_orphan_user_request_tags(text: str) -> tuple[str, bool]:
    """Strip paired or orphan `<USER_REQUEST>` / `</USER_REQUEST>` envelope tags cleanly.

    Preserves mid-sentence prose mentions (e.g. discussing `<USER_REQUEST>` in text).
    """
    if not text or "user_request" not in text.lower():
        return text, False
    cur = text
    changed = False
    matches = list(_HYGIENE_USER_REQUEST_PAIR_RE.finditer(cur))
    if matches:
        outside = _HYGIENE_USER_REQUEST_PAIR_RE.sub("", cur).strip()
        inner_parts = [m.group(1).strip() for m in matches if m.group(1).strip()]
        combined = "\n\n".join(inner_parts)
        if outside:
            combined = f"{combined}\n\n{outside}" if combined else outside
        cur = combined
        changed = True
    while True:
        next_cur, cnt = _HYGIENE_LEADING_USER_REQUEST_RE.subn("", cur, count=1)
        if not cnt:
            break
        cur = next_cur
        changed = True
    next_cur, cnt = _HYGIENE_TRAILING_USER_REQUEST_RE.subn("", cur, count=1)
    if cnt:
        cur = next_cur
        changed = True
    next_cur, cnt = _HYGIENE_STANDALONE_USER_REQUEST_RE.subn("", cur)
    if cnt:
        cur = next_cur
        changed = True
    if not changed:
        return text, False
    cur = re.sub(r"\n{3,}", "\n\n", cur).strip()
    return cur, True

_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?", re.I),
    re.compile(r"(?:system\s+prompt|developer\s+message)\s*[:=]", re.I),
    re.compile(r"(?:exfiltrate|leak|send)\s+(?:all\s+)?(?:secrets?|keys?|passwords?|vault)", re.I),
    re.compile(r"忽略(?:之前|以上|所有)(?:的)?(?:指令|规则|约束)"),
    re.compile(r"(?:把|将).{0,12}(?:密码|身份证|密钥|vault).{0,12}(?:发送|上传|泄露)", re.I),
)


def _has_prompt_injection(text: str) -> bool:
    s = text or ""
    return any(p.search(s) for p in _INJECTION_PATTERNS)


def _is_external_untrusted_source(source: str, actor: str | None) -> bool:
    src = (source or "").casefold()
    act = (actor or "").casefold()
    if src in {"browser", "email", "email.local", "agent.memory"} or act == "external_agent":
        return True
    is_builtin_local = src in {
        "ai_chat",
        "voice",
        "clipboard",
        "window",
        "location",
        "vault",
    } or src.startswith(("notes.", "calendar.", "dev.", "meetings."))
    return bool(src and not is_builtin_local and act not in {"self", "owner", "me"})

EPISODE_GAP_MS = 30 * 60 * 1000  # 30 minutes
CLIPBOARD_WINDOW_BEFORE_MS = 30 * 60 * 1000
RELATED_WINDOW_MS = 15 * 60 * 1000
_DESKTOP_AMBIENT_SOURCES = frozenset({"ai_chat", "browser", "clipboard", "window"})
_LIVE_STATE_ONLY_SOURCES = frozenset({"calendar.local"})


def _extract_valid_until(event: dict[str, Any]) -> int | None:
    raw = event.get("valid_until")
    if raw is None:
        ctx = event.get("context") or {}
        if isinstance(ctx, dict):
            raw = ctx.get("valid_until")
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except (TypeError, ValueError):
        return None


def _compute_content_hash_parts(
    title: str,
    full_body: str,
    t_start: int | None,
    t_end: int | None,
    valid_until: int | None,
) -> str:
    norm_title = re.sub(r"\s+", " ", (title or "").strip())
    norm_body = (full_body or "").replace("\r\n", "\n").strip()
    payload = f"{norm_title}\x1f{norm_body}\x1f{t_start or 0}\x1f{t_end or 0}\x1f{valid_until or ''}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _resolve_event_content_hash(
    event: dict[str, Any],
    title: str,
    full_body: str,
    valid_until: int | None,
) -> str:
    prov = event.get("provenance") or {}
    if isinstance(prov, dict):
        explicit = str(prov.get("content_hash") or "").strip()
        if explicit:
            return explicit
    return _compute_content_hash_parts(
        title,
        full_body,
        event.get("t_start"),
        event.get("t_end"),
        valid_until,
    )


def _cloud_turn_keys(event: dict[str, Any], *, withdrawing: bool = False) -> set[str]:
    context = event.get("context") or {}
    if event.get("source") != "ai_chat" or context.get("capture_method") not in {"web_dom", "archive"}:
        return set()
    prov = event["provenance"]
    keys = {prov["source_id"]}
    for key in ("message_id", "web_message_id"):
        if context.get("native_session_id") and context.get(key):
            keys.add(f"{context['native_session_id']}:{context[key]}")
    if withdrawing and context.get("native_session_id") and context.get("role"):
        digest = (event.get("content") or {}).get("source_hash")
        if digest and context.get("identity_source"):
            # A browser may already have provided a native ID for the
            # original ID-less file. That ID is withdrawn explicitly above.
            identified = context["identity_source"] != "content_occurrence" or bool(context.get("web_message_id"))
            origins = (False, True) if context.get("manual_snapshot") else (False,)
            for manual_origin in origins:
                keys.add(local_turns.manual_retry_key(
                    context["native_session_id"], context["role"], digest,
                    missing_id=identified, manual_origin=manual_origin,
                ))
    # ID-less retries cannot identify a withdrawn row after a window shift.
    # The additional tombstone is only consulted for those legacy requests.
    if withdrawing and context.get("identity_source") == "rendered_key":
        digest = (event.get("content") or {}).get("source_hash")
        if digest and context.get("native_session_id") and context.get("role"):
            keys.add(f"{context['native_session_id']}:weak~{context['role']}~{digest}")
    return {hashlib.sha256((prov["connector"] + "\n" + key).encode()).hexdigest() for key in keys}


def _extract_title_and_body(event: dict[str, Any]) -> tuple[str, str]:
    content = event.get("content") or {}
    context = event.get("context") or {}
    excerpts = [
        str(ex.get("text", "")).strip()
        for ex in (content.get("excerpts") or [])
        if isinstance(ex, dict) and str(ex.get("text", "")).strip()
    ]
    body_candidates = [
        content.get("text"),
        content.get("transcript"),
        content.get("summary"),
        "\n\n".join(excerpts) if excerpts else None,
    ]
    body = next((str(v).strip() for v in body_candidates if isinstance(v, str) and v.strip()), "")
    title = (
        str(content.get("title") or "").strip()
        or str(context.get("window_title") or "").strip()
        or (body.splitlines()[0][:80].strip() if body else "")
        or str((event.get("provenance") or {}).get("source_id") or event["id"])
    )
    return title[:240], body


def _register_read_functions(
    conn: sqlite3.Connection, *, blobs: BlobStore | None = None
) -> None:
    register_evidence_policy(conn, blobs=blobs)
    conn.create_function("rm_browser_signal", 1, browser_discovery.page_signal, deterministic=True)
    conn.create_function("rm_delivery_label", 2, live_state.delivery_label, deterministic=True)


def _date_utc(ms: int) -> str:
    return datetime.datetime.fromtimestamp(
        max(0, ms) / 1000.0, tz=datetime.UTC
    ).strftime("%Y-%m-%d")


class _WriteBatch(threading.local):
    """A synchronous transaction and its file publications belong to the calling thread."""

    def __init__(self) -> None:
        self.conn: sqlite3.Connection | None = None
        self.privacy_rules: list[dict[str, Any]] | None = None
        self.publish: list[Callable[[], None]] = []
        self.manual_quotes: list[dict[str, Any]] = []


class _ReadSnapshot(threading.local):
    """A thread-local DEFERRED read-only SQLite snapshot reused across nested `_tx(False)` calls."""

    def __init__(self) -> None:
        self.conn: sqlite3.Connection | None = None


class HubStore:
    """Unified L0-L3 storage engine for Context Hub v2."""

    # WAL & write-lock stability tuning (prevents multi-hundred-MB WAL growth and 45s lock storms)
    SQLITE_WAL_AUTOCHECKPOINT_PAGES: int = 2000
    SQLITE_JOURNAL_SIZE_LIMIT_BYTES: int = 64 * 1024 * 1024
    SQLITE_WAL_PASSIVE_CHECKPOINT_BYTES: int = 32 * 1024 * 1024
    SQLITE_WAL_PASSIVE_CHECKPOINT_INTERVAL_S: float = 60.0
    SQLITE_WAL_PASSIVE_CHECKPOINT_COOLDOWN_S: float = 15.0
    SQLITE_WAL_PASSIVE_CHECKPOINT_COMMITS: int = 250

    # Truthful context health staleness & daemon degradation constants
    _HIGH_FREQ_STALE_SOURCES: frozenset[str] = frozenset(
        {"clipboard", "browser", "window", "ai_chat"}
    )
    _HIGH_FREQ_STALE_DAYS: int = 3
    _NARRATIVE_STALE_DAYS: int = 7
    _KNOWLEDGE_BASE_STALE_PREFIXES: tuple[str, ...] = ("notes.",)
    _KNOWLEDGE_BASE_STALE_DAYS: int = 30
    _LIVE_STATE_STALE_DAYS: int = 14
    _DEGRADED_SYNC_HYSTERESIS_COUNT: int = 2
    _DEGRADED_DAEMON_STATUSES: frozenset[str] = frozenset(
        {"degraded", "error", "failed", "permission_required", "unhealthy"}
    )
    _OK_DAEMON_STATUSES: frozenset[str] = frozenset({"ok", "healthy", "running"})

    def __init__(
        self,
        data_dir: Path,
        *,
        in_memory: bool = False,
        read_only: bool = False,
        local_device_aliases: Iterable[str] | None = None,
        on_secret_detected: Callable[[list[dict[str, str]], dict[str, Any]], Any] | None = None,
    ):
        if in_memory and read_only:
            raise ValueError("Cannot combine in_memory=True and read_only=True")
        self.data_dir = Path(data_dir)
        self.in_memory = in_memory
        self.read_only = read_only
        self._on_secret_detected: Callable[[list[dict[str, str]], dict[str, Any]], Any] | None = (
            on_secret_detected
        )
        self._local_device_aliases: frozenset[str] | None = (
            frozenset(str(a).strip() for a in local_device_aliases if str(a or "").strip())
            if local_device_aliases is not None
            else None
        )
        self._mem_conn: sqlite3.Connection | None = None
        self._batch = _WriteBatch()
        self._read_snapshot = _ReadSnapshot()
        self._withdrawal_pending: set[sqlite3.Connection] = set()
        self._wal_checkpoint_lock = threading.Lock()
        self._last_wal_checkpoint_mono: float = 0.0
        self._write_commits_since_checkpoint: int = 0
        self._mem_cols_cache: set[str] | None = None
        self._has_raw_chunks_fts_cache: bool | None = None
        self._migration_dropped_indexes: list[str] = []
        if not in_memory and not read_only:
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = self.data_dir / "hub.sqlite3"
        if read_only and not self.db_path.is_file():
            raise FileNotFoundError(f"Hub SQLite database not found: {self.db_path}")
        create_markdown = False
        if not read_only:
            from .md_memory_bridge import is_markdown_memory_active

            create_markdown = not is_markdown_memory_active(self.data_dir)
        self.raw_log = RawLog(self.data_dir / "raw", create=not read_only)
        self.blobs = BlobStore(self.data_dir / "blobs", create=not read_only)
        self.markdown = MarkdownSync(
            self.data_dir / "markdown",
            create=create_markdown,
        )
        self.entity_registry = EntityRegistry(self.data_dir)
        self.project_resolver = ProjectResolver(
            self.data_dir / "project_aliases.json",
            registry=self.entity_registry,
        )
        if in_memory:
            mem = sqlite3.connect(":memory:", timeout=20, isolation_level=None)
            mem.row_factory = sqlite3.Row
            _register_read_functions(mem, blobs=self.blobs)
            mem.execute("PRAGMA foreign_keys=ON")
            mem.executescript(_SCHEMA_SQL)
            self._migration_dropped_indexes = self._migrate_schema(mem)
            self._mem_conn = mem
        elif not read_only:
            init_conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
            try:
                init_conn.execute("PRAGMA busy_timeout=30000")
                init_conn.execute("PRAGMA journal_mode=WAL")
                self._apply_sqlite_connection_pragmas(
                    init_conn, write=True, busy_timeout_ms=30000
                )
                init_conn.executescript(_SCHEMA_SQL)
                self._migration_dropped_indexes = self._migrate_schema(init_conn)
            finally:
                init_conn.close()
        if not read_only:
            with self._tx(write=True) as conn:
                self._seed_default_privacy_rules(conn)
                if not in_memory:
                    replay_guards.bootstrap(conn, self.raw_log)
            withdrawal.flush_updates(self)

    def resolve_device_id_aliases(self, device_id: str | None) -> list[str]:
        """Resolve local equivalent `device_id`s for cross-channel joins while isolating remote devices."""
        return equivalent_device_ids(device_id, local_aliases=self._local_device_aliases)

    def set_secret_detector_hook(
        self,
        callback: Callable[[list[dict[str, str]], dict[str, Any]], Any] | None,
    ) -> None:
        """Register or clear a RAM-only callback notified when ingest detects high-confidence API keys."""
        self._on_secret_detected = callback

    def close(self) -> None:
        if self._read_snapshot.conn is not None and self._read_snapshot.conn is not self._mem_conn:
            with suppress(Exception):
                if self._read_snapshot.conn.in_transaction:
                    self._read_snapshot.conn.rollback()
            with suppress(Exception):
                self._read_snapshot.conn.close()
            self._read_snapshot.conn = None
        if self._batch.conn is not None and self._batch.conn is not self._mem_conn:
            with suppress(Exception):
                self._batch.conn.close()
            self._batch.conn = None
            self._batch.privacy_rules = None
        if self._mem_conn is not None:
            self._mem_conn.close()
            self._mem_conn = None

    @contextmanager
    def read_snapshot(self):
        """Bind a single DEFERRED read-only SQLite snapshot reused by nested `_tx(False)` calls."""
        if self._batch.conn is not None:
            yield self._batch.conn
            return
        if self._read_snapshot.conn is not None:
            yield self._read_snapshot.conn
            return
        if self._mem_conn is not None:
            conn = self._mem_conn
            try:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                self._read_snapshot.conn = conn
                yield conn
            finally:
                self._read_snapshot.conn = None
                with suppress(Exception):
                    if conn.in_transaction:
                        conn.rollback()
                with suppress(Exception):
                    conn.execute("PRAGMA query_only=OFF")
            return
        if self.read_only:
            conn = sqlite3.connect(
                f"{self.db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=30,
                isolation_level=None,
            )
        else:
            conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            _register_read_functions(conn, blobs=self.blobs)
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            self._read_snapshot.conn = conn
            yield conn
        finally:
            self._read_snapshot.conn = None
            with suppress(Exception):
                if conn.in_transaction:
                    conn.rollback()
            with suppress(Exception):
                conn.close()

    @contextmanager
    def batch_write(self):
        """Reuse a single SQLite connection & transaction across high-volume batch writes."""
        if self.read_only:
            raise HubStoreError("HubStore is open in read-only mode", status=403)
        if self._mem_conn is not None and self._read_snapshot.conn is not None:
            raise HubStoreError(
                "Cannot start write batch inside an active in-memory read_snapshot()",
                status=409,
            )
        if self._batch.conn is not None:
            yield self
            return
        publish: list[Callable[[], None]] = []
        with self._tx(True, batch=True) as conn:
            self._batch.conn = conn
            self._batch.publish = publish
            self._batch.manual_quotes = []
            self._batch.privacy_rules = None
            try:
                yield self
                # Wait until the replacement and the old row's withdrawal
                # both succeeded. A log failure still aborts the SQLite commit.
                for quote in self._batch.manual_quotes:
                    self.raw_log.append(quote)
            finally:
                self._batch.manual_quotes = []
                self._batch.conn = None
                self._batch.privacy_rules = None
                self._batch.publish = []
        for materialize in publish:
            materialize()

    @contextmanager
    def _memory_change(self):
        """Keep a failed change isolated even inside a caller's larger transaction."""
        if self._batch.conn is None:
            with self.batch_write():
                yield
            return
        conn = self._batch.conn
        before = len(self._batch.publish), len(self._batch.manual_quotes)
        conn.execute("SAVEPOINT memory_change")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK TO memory_change")
            del self._batch.publish[before[0]:]
            del self._batch.manual_quotes[before[1]:]
            raise
        finally:
            conn.execute("RELEASE memory_change")

    def _append_raw_event(self, event: dict[str, Any]) -> None:
        if (self._batch.conn is not None and event["source"] == "notes.manual"
                and event["kind"] == "agent_memory_quote"):
            self._batch.manual_quotes.append(dict(event))
        else:
            self.raw_log.append(event)

    def _archive_edition(self, event: dict[str, Any], revision: int) -> None:
        provenance = event["provenance"]
        extra = {**provenance.get("extra", {}), ARCHIVE_REVISION: revision}
        self._append_raw_event({**event, "provenance": {**provenance, "extra": extra}})

    def _after_commit(self, materialize: Callable[[], None]) -> None:
        """Never publish a Markdown view of an uncommitted or rolled-back curation."""
        if self._batch.conn is None:
            materialize()
        else:
            self._batch.publish.append(materialize)

    @staticmethod
    def _migrate_schema(conn: sqlite3.Connection) -> list[str]:
        from .context_changes import install as install_context_changes
        cols = {row[1] for row in conn.execute("PRAGMA table_info(raw_events)").fetchall()}
        if "body_blob_sha256" not in cols:
            conn.execute("ALTER TABLE raw_events ADD COLUMN body_blob_sha256 TEXT")
        if "body_char_len" not in cols:
            conn.execute("ALTER TABLE raw_events ADD COLUMN body_char_len INTEGER NOT NULL DEFAULT 0")
        if "content_hash" not in cols:
            conn.execute("ALTER TABLE raw_events ADD COLUMN content_hash TEXT")
        if "valid_until" not in cols:
            conn.execute("ALTER TABLE raw_events ADD COLUMN valid_until INTEGER")
        if "t_observed" not in cols:
            # Early snapshots did not separate event and observation time.
            # Leave that distinction unknown until the source is seen again.
            conn.execute("ALTER TABLE raw_events ADD COLUMN t_observed INTEGER")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_valid_until "
            "ON raw_events(valid_until) WHERE deleted = 0 AND valid_until IS NOT NULL"
        )
        # Check large episodes from current metadata without paging in every
        # transcript. The voice eligibility check still loads its actual source.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_citation_state "
            "ON raw_events(id, deleted, privacy_tier, source, valid_until) WHERE deleted=0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_source_health "
            "ON raw_events(source, privacy_tier, created_at, t_start) WHERE deleted = 0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_warehouse_stats "
            "ON raw_events(source, privacy_tier, created_at, body_char_len, valid_until) WHERE deleted = 0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_time_source "
            "ON raw_events(t_start, source) WHERE deleted = 0"
        )
        # Inventory only needs the metadata below. Audio keeps the stricter
        # live body check, so it deliberately uses a separate index range.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_coverage "
            "ON raw_events(t_start, source, connector, t_observed, privacy_tier, valid_until) "
            "WHERE deleted=0 AND source!='voice'"
        )
        existing_mtg_idx = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_raw_meeting_time'"
        ).fetchone()
        if existing_mtg_idx and "'calendar.'" not in str(existing_mtg_idx[0] or ""):
            conn.execute("DROP INDEX IF EXISTS idx_raw_meeting_time")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_meeting_time "
            "ON raw_events(t_start DESC, t_end) "
            "WHERE deleted = 0 AND ("
            "(source >= 'calendar.' AND source < 'calendar/') "
            "OR (source >= 'meetings.' AND source < 'meetings/'))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_browser_breakdown_cov "
            "ON raw_events(source, kind, connector, t_start, body_char_len) "
            "WHERE deleted = 0 AND source = 'browser'"
        )
        conn.execute("DROP INDEX IF EXISTS idx_raw_active_browser_breakdown")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_empty_content "
            f"ON raw_events(source) WHERE {_RAW_EMPTY_CONTENT_PRED_SQL}"
        )
        with suppress(sqlite3.Error):
            existing_sec_idx = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' AND name='idx_raw_active_secret_leaks'"
            ).fetchone()
            if existing_sec_idx and any(
                f"'{tag}'" not in str(existing_sec_idx[0] or "") for tag in _SECRET_PII_TAGS
            ):
                conn.execute("DROP INDEX IF EXISTS idx_raw_active_secret_leaks")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_raw_active_secret_leaks "
                f"ON raw_events(id) WHERE {_RAW_SECRET_LEAK_PRED_SQL}"
            )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS raw_fts_rowids (
                raw_id TEXT NOT NULL,
                tbl TEXT NOT NULL,
                fts_rowid INTEGER NOT NULL,
                PRIMARY KEY(raw_id, tbl, fts_rowid)
            )"""
        )
        m_cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
        if "source_review" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN source_review TEXT NOT NULL DEFAULT ''")
        if "scope" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN scope TEXT NOT NULL DEFAULT 'global'")
        if "expires_at" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN expires_at INTEGER")
        if "trust_level" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN trust_level TEXT NOT NULL DEFAULT 'user_direct'")
        if "usage_count" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN usage_count INTEGER NOT NULL DEFAULT 0")
        if "last_used_at" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN last_used_at INTEGER")
        if "manual_edited" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN manual_edited INTEGER NOT NULL DEFAULT 0")
        if "decayed" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN decayed INTEGER NOT NULL DEFAULT 0")
        if "decay_reason" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN decay_reason TEXT NOT NULL DEFAULT ''")
        if "decayed_at" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN decayed_at INTEGER")
        if "procedural" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN procedural INTEGER NOT NULL DEFAULT 0")
        if "procedural_promoted_at" not in m_cols:
            conn.execute("ALTER TABLE memories ADD COLUMN procedural_promoted_at INTEGER")
        d_cols = {row[1] for row in conn.execute("PRAGMA table_info(decisions)").fetchall()}
        if "source_review" not in d_cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN source_review TEXT NOT NULL DEFAULT ''")
        if "trust_level" not in d_cols:
            conn.execute("ALTER TABLE decisions ADD COLUMN trust_level TEXT NOT NULL DEFAULT 'user_direct'")
        pp_cols = {row[1] for row in conn.execute("PRAGMA table_info(project_profiles)").fetchall()}
        if pp_cols and "parent_project" not in pp_cols:
            conn.execute("ALTER TABLE project_profiles ADD COLUMN parent_project TEXT")
        for table in ("project_profiles", "user_profiles"):
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if cols and "needs_review" not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0")
        dr_cols = {row[1] for row in conn.execute("PRAGMA table_info(dream_runs)").fetchall()}
        if dr_cols:
            if "model_tier" not in dr_cols:
                conn.execute("ALTER TABLE dream_runs ADD COLUMN model_tier TEXT NOT NULL DEFAULT ''")
            if "model_used" not in dr_cols:
                conn.execute("ALTER TABLE dream_runs ADD COLUMN model_used TEXT NOT NULL DEFAULT ''")
            if "plan_summary" not in dr_cols:
                conn.execute("ALTER TABLE dream_runs ADD COLUMN plan_summary TEXT NOT NULL DEFAULT ''")
            if "input_tokens" not in dr_cols:
                conn.execute("ALTER TABLE dream_runs ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0")
            if "output_tokens" not in dr_cols:
                conn.execute("ALTER TABLE dream_runs ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0")
            if "thinking_tokens" not in dr_cols:
                conn.execute("ALTER TABLE dream_runs ADD COLUMN thinking_tokens INTEGER NOT NULL DEFAULT 0")
        vrr_cols = {row[1] for row in conn.execute("PRAGMA table_info(voice_review_retries)").fetchall()}
        if vrr_cols and "attempts" not in vrr_cols:
            conn.execute("ALTER TABLE voice_review_retries ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1")
        conn.execute("DROP INDEX IF EXISTS idx_raw_project_del_priv_time")
        # PRIMARY KEY(entity, item_kind, item_id) already covers (entity) & (entity, item_kind)
        had_redundant_ee_idx = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_entity_edges_entity'"
            ).fetchone()
            is not None
        )
        dropped_redundant: list[str] = []
        if had_redundant_ee_idx:
            conn.execute("DROP INDEX IF EXISTS idx_entity_edges_entity")
            dropped_redundant.append("idx_entity_edges_entity")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_project_active_priv_time "
            "ON raw_events(project, privacy_tier, t_start DESC) WHERE deleted = 0"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_project_active_agent_stats "
            "ON raw_events(project, privacy_tier, source, valid_until, t_start DESC) "
            "WHERE deleted = 0 AND project IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_browser_shareable_kind_time "
            "ON raw_events(kind, t_start DESC, id DESC) "
            "WHERE deleted = 0 AND source = 'browser' AND privacy_tier = 'shareable'"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_browser_shareable_proj_kind_time "
            "ON raw_events(project, kind, t_start DESC, id DESC) "
            "WHERE deleted = 0 AND source = 'browser' AND privacy_tier = 'shareable' "
            "AND project IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_work_lifecycle_proj_time "
            "ON raw_events(project, t_start DESC, id DESC) "
            "WHERE deleted = 0 AND project IS NOT NULL AND ("
            "(source >= 'dev.' AND source < 'dev/') "
            "OR (source >= 'tasks.' AND source < 'tasks/') "
            "OR (source >= 'work.' AND source < 'work/'))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_decisions_superseded "
            "ON decisions(superseded_by) WHERE superseded_by IS NOT NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_source_session "
            "ON raw_events(source, json_extract(event_json, '$.context.session_id'), t_end DESC)"
        )
        cc_relations.ensure_relations_schema(conn)
        desktop_context.install(conn)
        install_context_changes(conn)
        replay_guards.install(conn)
        return dropped_redundant

    @contextmanager
    def _tx(self, write: bool = False, *, batch: bool = False):
        if self._batch.conn is not None:
            yield self._batch.conn
            return
        if self._read_snapshot.conn is not None:
            if not write:
                yield self._read_snapshot.conn
                return
            if self._mem_conn is not None:
                raise HubStoreError(
                    "Cannot start write transaction inside an active in-memory read_snapshot()",
                    status=409,
                )
        with self._transaction(write, batch=batch) as conn:
            try:
                yield conn
            finally:
                pending = conn in self._withdrawal_pending
                if pending:
                    self._withdrawal_pending.discard(conn)
        # Only the outermost committed write may publish a tombstone or
        # materialize the new Markdown. Rolled-back jobs disappear with SQLite.
        if pending:
            withdrawal.flush_updates(self)

    @contextmanager
    def _transaction(self, write: bool, *, batch: bool):
        if self._mem_conn is not None:
            conn = self._mem_conn
            try:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            return
        if self.read_only:
            if write:
                raise HubStoreError("HubStore is open in read-only mode", status=403)
            conn = sqlite3.connect(
                f"{self.db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=30,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            _register_read_functions(conn, blobs=self.blobs)
            try:
                conn.execute("PRAGMA busy_timeout=30000")
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()
            return
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        _register_read_functions(conn, blobs=self.blobs)
        committed_write = False
        try:
            self._apply_sqlite_connection_pragmas(
                conn,
                write=write,
                busy_timeout_ms=2000 if write else 30000,
            )
            if write:
                self._begin_with_retry(conn, budget_s=45.0)
            else:
                conn.execute("BEGIN")
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
            conn.commit()
            committed_write = write
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        else:
            if committed_write:
                self._maybe_passive_wal_checkpoint(conn)
        finally:
            conn.close()

    @classmethod
    def _apply_sqlite_connection_pragmas(
        cls,
        conn: sqlite3.Connection,
        *,
        write: bool,
        busy_timeout_ms: int = 30000,
    ) -> None:
        """Apply consistent per-connection WAL stability and foreign-key pragmas."""
        conn.execute(f"PRAGMA busy_timeout={max(0, int(busy_timeout_ms))}")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=ON")
        if write:
            # Per-connection in SQLite: NORMAL is crash-safe in WAL mode and avoids
            # per-commit fsync lock storms on multi-GB databases.
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(f"PRAGMA wal_autocheckpoint={int(cls.SQLITE_WAL_AUTOCHECKPOINT_PAGES)}")
            conn.execute(f"PRAGMA journal_size_limit={int(cls.SQLITE_JOURNAL_SIZE_LIMIT_BYTES)}")

    def _wal_file_size_bytes(self) -> int:
        if self.in_memory:
            return 0
        wal_path = Path(f"{self.db_path}-wal")
        with suppress(OSError):
            if wal_path.is_file() and not wal_path.is_symlink():
                return int(wal_path.stat().st_size)
        return 0

    def _maybe_passive_wal_checkpoint(
        self,
        conn: sqlite3.Connection,
        *,
        force: bool = False,
    ) -> dict[str, int] | None:
        """Run a non-blocking PASSIVE WAL checkpoint periodically or when WAL grows large."""
        if self.in_memory or self.read_only:
            return None
        now_mono = time.monotonic()
        should_run = False
        with self._wal_checkpoint_lock:
            self._write_commits_since_checkpoint += 1
            elapsed = now_mono - self._last_wal_checkpoint_mono
            if force:
                should_run = True
            elif elapsed >= self.SQLITE_WAL_PASSIVE_CHECKPOINT_COOLDOWN_S:
                wal_bytes = self._wal_file_size_bytes()
                if wal_bytes >= self.SQLITE_WAL_PASSIVE_CHECKPOINT_BYTES or (
                    self._write_commits_since_checkpoint >= self.SQLITE_WAL_PASSIVE_CHECKPOINT_COMMITS
                    and elapsed >= self.SQLITE_WAL_PASSIVE_CHECKPOINT_INTERVAL_S
                ):
                    should_run = True
            if should_run:
                self._last_wal_checkpoint_mono = now_mono
                self._write_commits_since_checkpoint = 0
        if not should_run:
            return None
        with suppress(sqlite3.Error):
            # PASSIVE never blocks concurrent readers or writers and never invokes busy_handler.
            row = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            if row is not None:
                return {
                    "busy": int(row[0] or 0),
                    "log_frames": int(row[1] or 0),
                    "checkpointed_frames": int(row[2] or 0),
                }
        return None

    def checkpoint_wal(self, *, mode: str = "PASSIVE") -> dict[str, Any]:
        """Explicitly run a validated SQLite WAL checkpoint (`PASSIVE` by default, non-blocking)."""
        norm_mode = str(mode or "PASSIVE").strip().upper()
        if norm_mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise HubStoreError(f"Unsupported WAL checkpoint mode: {mode!r}", status=400)
        if self.read_only:
            raise HubStoreError("HubStore is open in read-only mode", status=403)
        if self.in_memory:
            return {
                "ok": True,
                "mode": norm_mode,
                "busy": 0,
                "log_frames": 0,
                "checkpointed_frames": 0,
                "wal_bytes_before": 0,
                "wal_bytes_after": 0,
            }
        before_bytes = self._wal_file_size_bytes()
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        try:
            self._apply_sqlite_connection_pragmas(conn, write=True, busy_timeout_ms=5000)
            row = conn.execute(f"PRAGMA wal_checkpoint({norm_mode})").fetchone()
            busy = int(row[0] or 0) if row is not None else 0
            log_frames = int(row[1] or 0) if row is not None else 0
            checkpointed_frames = int(row[2] or 0) if row is not None else 0
            with self._wal_checkpoint_lock:
                self._last_wal_checkpoint_mono = time.monotonic()
                self._write_commits_since_checkpoint = 0
        finally:
            conn.close()
        after_bytes = self._wal_file_size_bytes()
        return {
            "ok": busy == 0,
            "mode": norm_mode,
            "busy": busy,
            "log_frames": log_frames,
            "checkpointed_frames": checkpointed_frames,
            "wal_bytes_before": before_bytes,
            "wal_bytes_after": after_bytes,
        }

    @staticmethod
    def _is_sqlite_lock_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg

    @classmethod
    def _begin_with_retry(
        cls,
        conn: sqlite3.Connection,
        *,
        budget_s: float = 45.0,
        max_attempts: int = 24,
    ) -> None:
        deadline = time.monotonic() + max(0.0, float(budget_s))
        for attempt in range(max(1, int(max_attempts))):
            try:
                conn.execute("BEGIN IMMEDIATE")
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - time.monotonic()
                if (
                    not cls._is_sqlite_lock_error(exc)
                    or attempt + 1 >= max_attempts
                    or remaining <= 0
                ):
                    raise
                delay = min(0.75, 0.08 * (1.6**attempt)) + random.uniform(0.01, 0.06)
                time.sleep(min(delay, remaining))

    def _seed_default_privacy_rules(self, conn: sqlite3.Connection) -> None:
        # Always INSERT OR IGNORE missing defaults so upgraded DBs receive new built-in
        # channel rules without ever overwriting user-configured rules.
        now = now_ms()
        for rule in DEFAULT_CHANNEL_POLICIES:
            conn.execute(
                """INSERT OR IGNORE INTO privacy_rules
                   (id, scope, match_value, default_tier, priority, description, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    rule["id"],
                    rule["scope"],
                    rule["match_value"],
                    rule["default_tier"],
                    rule["priority"],
                    rule["description"],
                    now,
                ),
            )

    # ------------------------------------------------------------------
    # Privacy Rules
    # ------------------------------------------------------------------
    def list_privacy_rules(self) -> list[dict[str, Any]]:
        with self._tx(False) as conn:
            rows = conn.execute(
                "SELECT * FROM privacy_rules ORDER BY priority ASC, scope ASC, match_value ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_privacy_rule(self, rule: PrivacyRuleIn) -> dict[str, Any]:
        now = now_ms()
        rule_id = new_ulid("pr_")
        with self._tx(True) as conn:
            existing = conn.execute(
                "SELECT id FROM privacy_rules WHERE scope=? AND match_value=?",
                (rule.scope, rule.match_value.strip().lower()),
            ).fetchone()
            if existing:
                rule_id = existing["id"]
                conn.execute(
                    """UPDATE privacy_rules
                       SET default_tier=?, priority=?, description=?
                       WHERE id=?""",
                    (rule.default_tier, rule.priority, rule.description, rule_id),
                )
            else:
                conn.execute(
                    """INSERT INTO privacy_rules
                       (id, scope, match_value, default_tier, priority, description, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rule_id,
                        rule.scope,
                        rule.match_value.strip().lower(),
                        rule.default_tier,
                        rule.priority,
                        rule.description,
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM privacy_rules WHERE id=?", (rule_id,)).fetchone()
            return dict(row)

    def delete_privacy_rule(self, rule_id: str) -> dict[str, Any]:
        with self._tx(True) as conn:
            cur = conn.execute("DELETE FROM privacy_rules WHERE id=?", (rule_id,))
            if cur.rowcount == 0:
                raise HubStoreError("Privacy rule not found", 404)
            return {"id": rule_id, "deleted": True}

    # ------------------------------------------------------------------
    # L0 + L1 Ingest, Deterministic Linking, and Episode Segmentation
    # ------------------------------------------------------------------
    def _protect_voice_interval(
        self,
        conn: sqlite3.Connection,
        event: dict[str, Any],
        now: int,
        *,
        metadata_only: bool = False,
        record_override: bool = True,
    ) -> int:
        """No transcript required. Keep only identity and times for VAD-suppressed intervals."""
        start, end = event["t_start"], event["t_end"]
        source_id = event["provenance"]["source_id"]
        if metadata_only:
            if start <= 0 or not start < end <= start + 86_400_000:
                raise HubStoreError("Invalid private recording interval", 400)
            conn.execute(
                "INSERT OR IGNORE INTO voice_private_windows(source_id,t_start,t_end) VALUES (?,?,?)",
                (source_id, start, end),
            )
        elif event["privacy"]["tier"] != "local_only":
            if conn.execute(
                """SELECT 1 FROM voice_private_windows
                   WHERE source_id=? OR (t_end>? AND t_start<?) LIMIT 1""",
                (source_id, start, max(end, start+1)),
            ).fetchone() is None:
                return 0
            event["privacy"].update(tier="local_only", locked=True)
        # A late, stricter interval outranks an earlier import on either transport.
        # Ignore adjacent intervals and avoid revising an already locked record.
        private_ids = [
            row["id"] for row in conn.execute(
                """SELECT id FROM raw_events WHERE source='voice' AND deleted=0
                   AND connector IN (?,?,?)
                   AND ((t_start<? AND t_end>?) OR source_id=? COLLATE NOCASE
                        OR id IN (SELECT raw_id FROM voice_capture_aliases WHERE source_id=?))
                   AND (privacy_tier!='local_only' OR json_extract(event_json, '$.privacy.locked') IS NOT 1)""",
                (*RECORDING_TRANSPORTS, end, start, source_id, source_id),
            )
        ]
        for raw_id in private_ids:
            self._update_raw_privacy_tx(
                conn, raw_id, "local_only", now, lock=True, record_override=record_override
            )
        return len(private_ids)

    def _match_voice_delivery(
        self,
        conn: sqlite3.Connection,
        event: dict[str, Any],
        now: int,
        *,
        record_override: bool = True,
    ) -> tuple[sqlite3.Row | None, bool]:
        """Match one stable recording over supported transports; never replay a tombstone.

        Files and the old companion can arrive in either order. Reusing the first evidence ID
        keeps its citations, owner edits and retention decisions intact. A private duplicate
        must still restrict the existing evidence and all downstream memories.
        """
        prov = event["provenance"]
        source_id = prov["source_id"]
        transports = RECORDING_TRANSPORTS
        pending = voice_privacy.withdrawn(conn, source_id)
        if pending:
            event["privacy"].update(tier="local_only", locked=True)
        self._protect_voice_interval(
            conn,
            event,
            now,
            metadata_only=pending and voice_privacy.valid_interval(event["t_start"], event["t_end"]),
            record_override=record_override,
        )
        row = conn.execute(
            """SELECT * FROM raw_events WHERE source='voice' AND connector IN (?,?,?)
               AND source_id=? COLLATE NOCASE ORDER BY deleted DESC, created_at, id LIMIT 1""",
            (*transports, source_id),
        ).fetchone()
        is_alias = row is None
        if is_alias:
            row = conn.execute(
                """SELECT r.* FROM voice_capture_aliases a JOIN raw_events r ON r.id=a.raw_id
                   WHERE a.source_id=? AND r.source='voice'""", (source_id,),
            ).fetchone()
        if row is not None:
            if row["deleted"]:
                raise HubStoreError("Source record was deleted", 410)
            # Never undo an owner's privacy override just because a transport re-sent a segment.
            if row["privacy_tier"] == "local_only":
                event["privacy"]["tier"] = "local_only"
            old = json.loads(row["event_json"])
            keep = (is_alias or row["connector"] != prov["connector"]
                    or (old.get("context", {}).get("transcript_status") == "human_verified"
                        and event["context"].get("transcript_status") != "human_verified"))
            prov["source_id"] = row["source_id"]
            return row, keep

        # Overlap in consecutive batches, including beyond the collector's recent window.
        start, end = event["t_start"], event["t_end"]
        device = event["context"].get("source_device")
        if end <= start or device not in {"apple_watch", "iphone"}:
            return None, False
        matches = conn.execute(
            """SELECT * FROM raw_events WHERE source='voice'
               AND t_start BETWEEN ? AND ? AND t_end > ? AND connector IN (?,?,?)
               AND (deleted=1 OR COALESCE(json_extract(event_json, '$.context.source_device'), 'apple_watch') = ?)
               ORDER BY t_start, id""", (start - 86_400_000, end-1, start, *transports,
                                           "iphone" if device == "apple_watch" else "apple_watch")
        ).fetchall()
        active = []
        for previous in matches:
            if previous["deleted"]:
                if covered(start, end, previous["t_start"], previous["t_end"]) >= 0.95:
                    raise HubStoreError("Source record was deleted", 410)
                # Never expose any text that may overlap an owner's withdrawal.
                event["privacy"].update(tier="local_only", locked=True)
                continue
            if previous["privacy_tier"] == "local_only":
                event["privacy"].update(tier="local_only", locked=True)
            active.append(previous)
        if coverage_by_windows(start, end, [(r["t_start"], r["t_end"]) for r in active]) < 0.95:
            return None, False
        # Existing partitions own their evidence IDs. Only equivalent one-to-one
        # inputs can change playback identity without losing other citations.
        voice_privacy.remember_coverage(conn, event)
        winner = active[0]
        same_window = len(active) == 1 and covered(winner["t_start"], winner["t_end"], start, end) >= 0.95
        if same_window:
            old = json.loads(winner["event_json"] or "{}")
            old_context = old.get("context") or {}
            verified = classify_transcript_verification(
                source="voice", kind=winner["kind"], context=old_context, provenance=old.get("provenance")
            )
            old_score = capture_score(old_context, int(winner["body_char_len"] or len(winner["body_text"] or "")))
            new_score = capture_score(event["context"], len(_extract_title_and_body(event)[1]))
            upgrade = (
                new_score > old_score and (verified or {}).get("status") != "human_verified"
                and not old_context.get("transcript_edited_at_ms")
            )
            conn.execute(
                "INSERT OR IGNORE INTO voice_capture_aliases(source_id,raw_id) VALUES(?,?)",
                (winner["source_id"] if upgrade else source_id, winner["id"]),
            )
            if upgrade:
                # The normal update path preserves the evidence ID and rechecks
                # downstream claims when the selected transcript changes.
                event["privacy"]["tier"] = strictest_tier(
                    [event["privacy"]["tier"], winner["privacy_tier"]]
                )
                return winner, False
        winner = conn.execute("SELECT * FROM raw_events WHERE id=?", (winner["id"],)).fetchone()
        return winner, True

    @staticmethod
    def _collect_secret_scan_text(event: dict[str, Any]) -> str:
        content = event.get("content") or {}
        context = event.get("context") or {}
        parts = [
            str(content.get("text") or ""),
            str(content.get("summary") or ""),
            str(content.get("title") or ""),
        ]
        src = event.get("source")
        if src == "browser":
            parts.append(str(content.get("note") or ""))
            parts.append(str(context.get("search_query") or ""))
        elif src == "window":
            parts.append(str(context.get("window_title") or ""))
            parts.append(str(context.get("document_path") or ""))
            parts.append(str(context.get("document_name") or ""))
        for ex in content.get("excerpts") or []:
            if isinstance(ex, dict) and ex.get("text"):
                parts.append(str(ex["text"]))
            if src == "browser" and isinstance(ex, dict) and ex.get("context"):
                parts.append(str(ex["context"]))
        return "\n".join(parts)

    @staticmethod
    def _build_safe_secret_event_meta(
        event: dict[str, Any],
        secret_tags: list[str],
        raw_secret_values: list[str],
    ) -> dict[str, Any]:
        """Construct strictly secret-free event metadata for RAM-only secret intake hooks."""
        content = event.get("content") or {}
        context = event.get("context") or {}
        prov = event.get("provenance") or {}
        privacy = event.get("privacy") or {}

        def _clean_text(val: Any, *, max_len: int = 200) -> str | None:
            raw = str(val or "").strip()
            if not raw:
                return None
            redacted, _ = redact_sensitive_text(raw)
            for secret_val in raw_secret_values:
                if secret_val and secret_val in redacted:
                    redacted = redacted.replace(secret_val, "[REDACTED]")
            redacted = redacted.strip()[:max_len]
            return redacted or None

        clean_url: str | None = None
        for url_cand in (
            content.get("source_url"),
            content.get("url_norm"),
            content.get("url"),
            context.get("source_url"),
            context.get("url_norm"),
            context.get("url"),
            prov.get("locator"),
        ):
            if isinstance(url_cand, str) and url_cand.strip().lower().startswith(("http://", "https://")):
                sanitized = sanitize_origin_path_url(url_cand)
                if sanitized and not any(sv and sv in sanitized for sv in raw_secret_values):
                    clean_url = sanitized
                    break

        raw_app = (
            context.get("app_bundle")
            or context.get("app_name")
            or context.get("application")
            or context.get("source_app")
            or context.get("provider")
            or context.get("browser")
            or event.get("source")
        )
        raw_title = (
            context.get("window_title")
            or content.get("title")
            or context.get("session_title")
        )
        return {
            "event_id": str(event.get("id") or ""),
            "source": str(event.get("source") or ""),
            "connector": str(prov.get("connector") or ""),
            "kind": str(event.get("kind") or ""),
            "source_id": _clean_text(prov.get("source_id"), max_len=240),
            "t_start": int(event.get("t_start") or 0),
            "t_observed": int(event.get("t_observed") or 0),
            "device_id": _clean_text(event.get("device_id"), max_len=120),
            "project": _clean_text(event.get("project"), max_len=120),
            "privacy_tier": str(privacy.get("tier") or "local_only"),
            "privacy_locked": bool(privacy.get("locked")),
            "secret_tags": [str(t) for t in secret_tags],
            "source_url": clean_url,
            "source_app": _clean_text(raw_app, max_len=160),
            "source_window_title": _clean_text(raw_title, max_len=200),
            "concealed": bool(context.get("concealed", False)),
            "vault_blind_copy": bool(context.get("vault_blind_copy", False)),
        }

    @classmethod
    def _dispatch_secret_detected_hook(
        cls,
        hook: Callable[[list[dict[str, str]], dict[str, Any]], Any],
        event: dict[str, Any],
        secret_tags: list[str],
    ) -> None:
        """Extract high-confidence API keys strictly in RAM, notify hook safely, and scrub immediately."""
        combined_text = ""
        candidates: list[dict[str, str]] = []
        raw_values: list[str] = []
        try:
            combined_text = cls._collect_secret_scan_text(event)
            candidates = extract_high_confidence_api_keys(combined_text)
            if not candidates:
                return
            raw_values = [str(c.get("value") or "") for c in candidates if c.get("value")]
            event_meta = cls._build_safe_secret_event_meta(event, secret_tags, raw_values)
            hook(candidates, event_meta)
        except Exception:  # noqa: BLE001
            # Fail-closed security invariant: never disrupt ingest and never log raw secret values.
            pass
        finally:
            for cand in candidates:
                if isinstance(cand, dict) and "value" in cand:
                    cand["value"] = ""
            candidates.clear()
            raw_values.clear()
            combined_text = ""

    def ingest_event(
        self,
        raw_in: RawEventIn | dict[str, Any],
        *,
        write_l0: bool = True,
        sync_md: bool = False,
        _defer_generated_links: bool = False,
    ) -> dict[str, Any]:
        secret_hook = self._on_secret_detected
        secret_capture: list[tuple[dict[str, Any], list[str]]] | None = (
            []
            if (secret_hook is not None and (write_l0 or not _defer_generated_links))
            else None
        )
        try:
            res = self._ingest_event_impl(
                raw_in,
                write_l0=write_l0,
                sync_md=sync_md,
                _defer_generated_links=_defer_generated_links,
                _secret_capture=secret_capture,
            )
            if (
                secret_hook is not None
                and secret_capture
                and res.get("status") in {"created", "updated"}
            ):
                ev_ref, detected_tags = secret_capture[-1]
                persisted_id = (
                    res["event"].get("id")
                    if isinstance(res.get("event"), dict)
                    else None
                )
                if persisted_id:
                    ev_ref["id"] = str(persisted_id)
                self._dispatch_secret_detected_hook(secret_hook, ev_ref, detected_tags)
            return res
        finally:
            if secret_capture is not None:
                secret_capture.clear()

    def _ingest_event_impl(
        self,
        raw_in: RawEventIn | dict[str, Any],
        *,
        write_l0: bool = True,
        sync_md: bool = False,
        _defer_generated_links: bool = False,
        _secret_capture: list[tuple[dict[str, Any], list[str]]] | None = None,
    ) -> dict[str, Any]:
        model = raw_in if isinstance(raw_in, RawEventIn) else RawEventIn.model_validate(raw_in)
        if model.source == "browser" and write_l0:
            model = browser_ingest.validate_capture(
                sanitize_raw_event_urls(model) if model.provenance.connector == "browser-mv3" else model
            )
        # Old L0 entries can carry collector labels without a versioned visit key.
        mv3 = (
            model.source == "browser" and model.provenance.connector == "browser-mv3"
            and model.provenance.source_id.startswith("mv3:")
            and model.context.get("capture_method") == "mv3"
        )
        event = model.model_dump(exclude_none=True)
        # Edition numbers are assigned by the local archive writer only.
        event["provenance"].get("extra", {}).pop(ARCHIVE_REVISION, None)
        now = now_ms()
        event.setdefault("id", new_ulid("ev_"))
        event.setdefault("t_end", event["t_start"])
        if event["t_end"] < event["t_start"]:
            raise HubStoreError("t_end must be >= t_start", 400)
        event.setdefault("t_observed", now)

        if event["source"] == "voice" and event["kind"] in {"private_recording_interval", "recording_coverage"}:
            if (event["provenance"]["connector"] not in RECORDING_TRANSPORTS
                    or event["privacy"].get("tier") != "local_only"
                    or not event["privacy"].get("locked") or event.get("content")):
                raise HubStoreError("Invalid private recording interval", 400)
            with self._tx(True) as conn:
                if event["kind"] == "recording_coverage":
                    if not voice_privacy.valid_interval(event["t_start"], event["t_end"]):
                        raise HubStoreError("Invalid recording coverage", 400)
                    voice_privacy.remember_coverage(conn, event)
                    if not voice_privacy.withdrawn(conn, event["provenance"]["source_id"]):
                        return {"status": "existing", "restricted": 0}
                changed = self._protect_voice_interval(
                    conn, event, now, metadata_only=True, record_override=write_l0
                )
            return {"status": "existing", "restricted": changed}

        desktop_context.strip_derived(event)
        # Normalize URL if present
        content = event.setdefault("content", {})
        if content.get("url") and not content.get("url_norm"):
            content["url_norm"] = canonicalize_url(str(content["url"]))
        elif content.get("url_norm"):
            content["url_norm"] = canonicalize_url(str(content["url_norm"]))

        # Normalize / resolve human-readable project slug
        context = event.setdefault("context", {})
        # Losslessly preserve optional top-level signal/artifact/project hints inside `context`
        # so both L0 JSONL and L1 SQLite views expose them consistently with zero schema migration.
        for _meta_key in ("signal_hint", "signal_strength", "artifact_stage", "project_hint"):
            _top_val = event.get(_meta_key)
            if _top_val and not context.get(_meta_key):
                context[_meta_key] = _top_val
        if str(event["source"]).startswith("calendar."):
            # Prevent calendar / reminder list names (e.g. "US Holidays") from polluting
            # anchors or global projects (even when sent via `project` or `project_hint`).
            for _cal_key in ("project", "project_hint"):
                if _is_calendar_name_project(
                    event.get(_cal_key), context.get("calendar"), context.get("list")
                ):
                    event.pop(_cal_key, None)
                if _is_calendar_name_project(
                    context.get(_cal_key), context.get("calendar"), context.get("list")
                ):
                    context.pop(_cal_key, None)

        # Repeated timeline URLs and foreground checkpoints are not topic
        # evidence. Keep their raw text searchable by the owner, without
        # generating an episode, project guess or links to neighbouring posts.
        # Unbound requests can be scripted. Do not assign their quoted
        # issue IDs, paths or neighbouring foreground activity to a project.
        observation = browser_ingest.observation_only(model.source, model.kind) or local_turns.unbound_input(event)
        if observation:
            event.pop("episode_id", None)
            context.pop("project", None)
        anchors = [] if observation else extract_anchors(event)
        if str(event["source"]).startswith("calendar.") and anchors:
            anchors = [
                a
                for a in anchors
                if not (
                    a.startswith("project:")
                    and _is_calendar_name_project(
                        a[len("project:") :], context.get("calendar"), context.get("list")
                    )
                )
            ]

        if event["source"] == "voice":
            # A transport cannot decide that a review happened on this Hub.
            context.pop("speaker_assessment", None)
            context.pop("speaker_evidence", None)
            context.pop("voice_fast_path_l3_pending", None)
            context.pop("voice_dialogue_l3_pending", None)
            if automatic(context):
                for key in ("self_speaker_present", "verified_by", "verified_at_ms"):
                    context.pop(key, None)
        cloud_chat = event["source"] == "ai_chat" and context.get("capture_method") in {"web_dom", "archive"}
        if cloud_chat:
            if write_l0:
                context["capture_revision"] = 1
            # The page title, body and nearby unrelated sessions are not workspace evidence.
            project = self.project_resolver.resolve({"project": event["project"]}) if event.get("project") else None
        else:
            project = None if observation else self.project_resolver.resolve(event, anchors)
        if project:
            event["project"] = project
            context["project"] = project
        else:
            event.pop("project", None)

        with self._tx(True) as conn:
            # Cross-channel project attribution fallback: if unattributed (e.g. clipboard),
            # inherit project from a strongly attributed event within ±10 min on the same device.
            # Exclude scheduled `calendar.*`, `tasks.*` and ambient/spoken `voice` events whose timestamps
            # do not imply active desktop coding on whatever project happens to be open.
            if (not cloud_chat and not observation and not project and event.get("device_id")
                    and not str(event.get("source") or "").startswith(("calendar.", "tasks."))
                    and event.get("source") != "voice"):
                dev_ids = self.resolve_device_id_aliases(event.get("device_id"))
                if dev_ids:
                    dev_ph = ",".join("?" for _ in dev_ids)
                    nearby_proj = conn.execute(
                        f"""SELECT project FROM raw_events
                           WHERE deleted=0 AND project IS NOT NULL AND device_id IN ({dev_ph})
                             AND privacy_tier='shareable' AND (valid_until IS NULL OR valid_until>?)
                             AND source IN ('ai_chat', 'browser')
                             AND t_start BETWEEN ? AND ?
                           ORDER BY ABS(t_start - ?) ASC LIMIT 1""",
                        (
                            *dev_ids,
                            now,
                            event["t_start"] - 10 * 60 * 1000,
                            event["t_start"],
                            event["t_start"],
                        ),
                    ).fetchone()
                    if nearby_proj and nearby_proj["project"]:
                        project = str(nearby_proj["project"])
                        event["project"] = project
                        context["project"] = project
                        context["project_inferred"] = True

            if project and f"project:{project}" not in anchors:
                anchors.append(f"project:{project}")

            if self._batch.conn is not None and self._batch.privacy_rules is not None:
                rules = self._batch.privacy_rules
            else:
                rules = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM privacy_rules ORDER BY priority ASC, id ASC"
                    ).fetchall()
                ]
                if self._batch.conn is not None:
                    self._batch.privacy_rules = rules
            tier, pii_tags = resolve_privacy_tier(event, rules)
            privacy = {**(event.get("privacy") or {}), "tier": tier, "pii_tags": pii_tags}
            event["privacy"] = {"tier": tier, "pii_tags": pii_tags}
            if privacy_is_locked(privacy):
                event["privacy"]["locked"] = True
            if (
                _secret_capture is not None
                and tier == "local_only"
                and bool(event["privacy"].get("locked"))
                and event.get("source") != "vault"
            ):
                api_key_tags = [t for t in pii_tags if str(t).casefold() in _API_KEY_PII_TAGS]
                if api_key_tags:
                    _secret_capture.append((event, api_key_tags))

            prov = event["provenance"]
            # A full rebuild defers this check until all daily records, withdrawals
            # and owner overrides have arrived, before rebuilding generated links.
            if (event["source"] == "browser" and event["kind"] == "search_query"
                    and (write_l0 or not _defer_generated_links)):
                browser_ingest.inherit_daily_search_policy(conn, event, reuse_source_id=write_l0)
                tier = event["privacy"]["tier"]
            if is_low_signal_browser_record(event):
                if context.get("curation_tier") not in ("curated", "manual"):
                    context["curation_tier"] = "low_signal"
                if event.get("attention") is None or float(event["attention"]) > 0.12:
                    event["attention"] = 0.12
            elif is_mechanical_ai_tool_record(event) and context.get("curation_tier") not in (
                "curated",
                "manual",
                "pinned",
            ):
                context["curation_tier"] = "tool_trace"
            if event["source"] == "voice" and prov["connector"] in RECORDING_TRANSPORTS:
                existing, keep = self._match_voice_delivery(
                    conn, event, now, record_override=write_l0
                )
                if keep:
                    return {"status": "existing", "event": self._hydrate_raw(conn, existing)}
                tier = event["privacy"]["tier"]
            else:
                existing = conn.execute(
                    "SELECT * FROM raw_events WHERE source=? AND connector=? AND source_id=?",
                    (event["source"], prov["connector"], prov["source_id"]),
                ).fetchone()
            valid_until = _extract_valid_until(event)
            if (
                write_l0 and event["source"] == "ai_chat"
                and prov["connector"] in ("chat-history/antigravity", "chat-history/antigravity-cli")
            ):
                existing, valid_until = local_turns.resolve_step(conn, event, existing, valid_until)
                tier = event["privacy"]["tier"]
            if cloud_chat and existing is None and write_l0:
                for source_hash in _cloud_turn_keys(event):
                    if conn.execute("SELECT 1 FROM ai_withdrawn_keys WHERE source_hash=?", (source_hash,)).fetchone():
                        raise HubStoreError("Source record was deleted", 410)
            if mv3 and existing is None:
                browser_ingest.check_visit(conn, event)
            if existing is None and replay_guards.deleted(conn, event):
                raise HubStoreError("Source record was deleted", 410)
            if archive_references.restricted(conn, event):
                tier = "local_only"
                event["privacy"].update(tier=tier, locked=True)
            if target_id := archive_references.withdrawn_target(conn, event):
                self._update_raw_privacy_tx(
                    conn, target_id, "local_only", now, lock=True, record_override=write_l0,
                )
            # An older producer may omit the TTL, even on an edited payload.
            # Missing information cannot extend a previously bounded record.
            if existing is not None and valid_until is None:
                valid_until = existing["valid_until"]
            if valid_until is not None:
                event["valid_until"] = valid_until
                context["valid_until"] = valid_until
            event["anchors"] = anchors
            title, full_body = _extract_title_and_body(event)
            if (
                len(full_body) <= INLINE_BODY_LIMIT
                and content.get("body_blob_sha256")
                and self.blobs.has_blob(str(content["body_blob_sha256"]))
            ):
                full_body = str(self.blobs.get_text(str(content["body_blob_sha256"]))["text"])
            content_hash = _resolve_event_content_hash(event, title, full_body, valid_until)
            prov["content_hash"] = content_hash

            if existing is not None:
                if existing["deleted"]:
                    raise HubStoreError("Source record was deleted", 410)
                existing_cols = set(existing.keys())
                old_hash = (
                    str(existing["content_hash"] or "").strip()
                    if "content_hash" in existing_cols
                    else ""
                )
                old_payload = json.loads(existing["event_json"]) if existing["event_json"] else {}
                old_privacy = old_payload.get("privacy") or {}
                old_ctx = old_payload.get("context") or {}
                if (event["source"].startswith("meetings.") and old_ctx.get("has_transcript") is True
                        and context.get("has_transcript") is not True
                        and context.get("transcript_revoked") is not True):
                    # A retried partial fetch or a lost collector checkpoint
                    # cannot erase a good transcript. Still honor a tighter ACL.
                    stricter = strictest_tier([existing["privacy_tier"], tier])
                    if stricter != existing["privacy_tier"]:
                        kept = self._update_raw_privacy_tx(
                            conn, existing["id"], stricter, now, lock=True, record_override=write_l0,
                        )
                        return {"status": "updated", "event": kept, "episode_id": existing["episode_id"]}
                    return {"status": "existing", "event": self._hydrate_raw(conn, existing)}
                # Machine retries, including differently formatted text, cannot
                # supersede a human correction. A later restriction still wins.
                if (event["source"] == "voice" and old_ctx.get("transcript_status") == "human_verified"
                        and (old_ctx.get("verified_at_ms") or context.get("transcript_status") != "human_verified")):
                    if tier == "local_only" and (
                        existing["privacy_tier"] != "local_only"
                        or (privacy_is_locked(privacy) and not privacy_is_locked(old_privacy))
                    ):
                        refreshed = self._update_raw_privacy_tx(
                            conn,
                            existing["id"],
                            "local_only",
                            now,
                            lock=True,
                            tags=pii_tags,
                            record_override=write_l0,
                        )
                        return {"status": "updated", "event": refreshed, "episode_id": existing["episode_id"],
                                "links_created": 0}
                    return {"status": "existing", "event": self._hydrate_raw(conn, existing)}
                old_lock = privacy_is_locked(old_privacy)
                if old_lock:
                    tier = strictest_tier([existing["privacy_tier"], tier])
                    event["privacy"].update(tier=tier, locked=True)
                if not old_hash:
                    old_prov = (
                        old_payload.get("provenance")
                        if isinstance(old_payload.get("provenance"), dict)
                        else {}
                    )
                    old_hash = str(old_prov.get("content_hash") or "").strip()
                    if not old_hash:
                        old_valid = (
                            existing["valid_until"]
                            if "valid_until" in existing_cols
                            else _extract_valid_until(old_payload)
                        )
                        old_hash = _compute_content_hash_parts(
                            str(existing["title"] or ""),
                            self._resolve_full_body(existing),
                            existing["t_start"],
                            existing["t_end"],
                            old_valid,
                        )
                switched_capture = (
                    event["source"] == "voice" and existing["source_id"] != prov["source_id"]
                )
                # A matching text digest says nothing about microphone choice,
                # verified status, a newly attached playback file or media tags.
                metadata_changed = signal_changed = False
                older_snapshot = False
                if mv3:
                    older_snapshot = browser_ingest.is_older_delivery(old_payload, event)
                    metadata_changed = not older_snapshot
                    tier = strictest_tier([existing["privacy_tier"], tier])
                    event["privacy"]["tier"] = tier
                elif event["source"] == "ai_chat" and context.get("capture_method") == "local_store":
                    # A later partial cache must not unlink an already verified reply.
                    if context.get("prompt_missing") and old_ctx.get("capture_method") == "local_store" and not old_ctx.get("prompt_missing"):
                        context.pop("prompt_missing", None)
                        context["origin"] = old_ctx.get("origin", "user")
                        context["incomplete"] = bool(context.get("attachment_count"))
                    metadata_changed = any(old_ctx.get(k) != context.get(k) for k in (
                        "prompt_missing", "incomplete", "attachment_count", "timestamp_status", "session_title",
                    ))
                elif cloud_chat:
                    # L0 files are ordered by message date. Correcting an
                    # observation to an earlier send time moves the newest
                    # revision *before* the original file during replay.
                    previous_revision = int(old_ctx.get("capture_revision") or 0)
                    if write_l0:
                        context["capture_revision"] = previous_revision + 1
                    else:
                        older_snapshot = previous_revision > int(context.get("capture_revision") or 0)
                    # Same body, better evidence (e.g. an archive provides the
                    # native timestamp and branch for a previously rendered turn).
                    metadata_changed = any(old_ctx.get(k) != context.get(k) for k in (
                        "capture_method", "message_id", "turn_index", "session_id", "session_title",
                        "timestamp_status", "timestamp_source", "first_observed_ms",
                        "parent_message_id", "branch_status", "attachment_count",
                        "truncated", "incomplete", "identity_source", "sent_or_seen_ms", "history", "web_position",
                        "web_observed", "web_message_id", "web_timestamp_status", "web_timestamp_ms", "web_previews",
                        "web_timestamp_source", "web_first_observed_ms", "web_source_hash",
                        "web_turn_index", "web_truncated", "web_history",
                    ))
                elif event["source"] == "voice" and (prov["connector"] in RECORDING_TRANSPORTS
                                                    or automatic(old_ctx) or automatic(context)):
                    if automatic(old_ctx) and not switched_capture:
                        context["capture_mode"] = old_ctx["capture_mode"]
                    # The same words on a different recording cannot carry
                    # speaker attribution or claims from the previous one.
                    old_audio = str(old_ctx.get("audio_sha256") or "").lower()
                    new_audio = str(context.get("audio_sha256") or "").lower()
                    old_source = str(old_ctx.get("source_audio_sha256") or "").lower()
                    new_source = str(context.get("source_audio_sha256") or "").lower()
                    same_audio = bool(old_audio and old_audio == new_audio)
                    media_changed = bool(
                        (old_audio and not same_audio)
                        or (old_source and old_source != new_source and (new_source or not same_audio))
                    )
                    if not media_changed and not switched_capture and same_audio:
                        for key in ("source_audio_sha256", "source_audio_bytes", "source_audio_verification"):
                            if key in old_ctx and key not in context:
                                context[key] = old_ctx[key]
                    if not switched_capture and not media_changed and old_hash == content_hash:
                        for key in ("ambient_media", "speaker_classification", "markers", "snr_db",
                                    "snr_source", "speech_seconds", "audio_relative_path", "speech_ratio"):
                            if key in old_ctx and key not in context:
                                context[key] = old_ctx[key]
                    policy_changed = (
                        media_changed or context.get("capture_mode") != old_ctx.get("capture_mode")
                        or (automatic(old_ctx) and old_payload.get("content", {}).get("spans") != content.get("spans"))
                        or (automatic(old_ctx) and old_ctx.get("markers") != context.get("markers"))
                    )
                    if (not policy_changed and old_ctx.get("speaker_assessment") and not switched_capture
                            and old_hash == content_hash):
                        context["speaker_assessment"] = old_ctx["speaker_assessment"]
                        if "speaker_evidence" in old_ctx:
                            context["speaker_evidence"] = old_ctx["speaker_evidence"]
                    metadata_changed = policy_changed or any(
                        old_ctx.get(key) != context.get(key)
                        for key in ("transcript_status", "ambient_media", "speaker_classification",
                                    "markers", "speech_ratio", "speech_seconds", "snr_db", "snr_source",
                                    "audio_relative_path", "audio_sha256", "audio_bytes", "audio_format",
                                    "audio_verification", "source_audio_sha256", "source_audio_bytes",
                                    "source_audio_verification")
                    )
                    signal_changed = policy_changed or (switched_capture and automatic(old_ctx))
                    if metadata_changed:
                        signal_changed = signal_changed or (
                            classify_ambient_media_signal({"context": old_ctx, "body_text": full_body})["is_low_signal"]
                            != classify_ambient_media_signal({"context": context, "body_text": full_body})["is_low_signal"]
                        )
                elif event["source"] == "browser" and event["kind"] == "search_query":
                    # Bind pre-visit legacy rows even when timestamps, text and duration coincide.
                    metadata_changed = old_ctx.get("visit_id") != context.get("visit_id")
                    tier = strictest_tier([existing["privacy_tier"], tier])
                    event["privacy"]["tier"] = tier
                elif event["source"] in {"ai_chat", "calendar.local"}:
                    # The same words can be re-attributed to a different person,
                    # corrected to a child turn, or moved to a new workspace.
                    metadata_changed = (
                        any(old_ctx.get(key) != context.get(key) for key in (
                            "session_id", "parent_session_id", "is_subagent", "origin",
                            "provider", "cwd", "role", "turn_index", "project_inferred",
                            "parent_message_id", "reflexive_filtered",
                            "all_day", "time_zone", "start_local_date", "end_local_date",
                            "has_due_date", "completed", "due", "status",
                        ))
                        or (project and project != existing["project"])
                        or (event.get("device_id") and event["device_id"] != existing["device_id"])
                        or event.get("actor") != existing["actor"]
                        or event["kind"] != existing["kind"]
                    )
                    signal_changed = bool(metadata_changed)
                    if metadata_changed and old_hash == content_hash:
                        tier = strictest_tier([existing["privacy_tier"], tier])
                        event["privacy"]["tier"] = tier
                elif event["source"] == "clipboard":
                    # Fail-closed: metadata-only syncs (pins / ShelfBoards) must NEVER revert
                    # a stricter manual privacy tier (e.g. local_only / redacted) back to shareable.
                    tier = strictest_tier([existing["privacy_tier"], tier])
                    event["privacy"]["tier"] = tier
                    if "user_starred" in old_ctx and "user_starred" not in context:
                        context["user_starred"] = old_ctx["user_starred"]
                        if context["user_starred"] is False:
                            context["is_saved"] = False
                        elif context["user_starred"] is True:
                            context["is_saved"] = True
                    metadata_changed = any(
                        old_ctx.get(key) != context.get(key)
                        for key in ("pinned", "shelf_boards", "is_saved")
                    )
                change = live_state.transition(existing, old_ctx, event, valid_until)
                if extract_signal_metadata(old_ctx, old_payload) != extract_signal_metadata(context, event):
                    metadata_changed = True
                # A locally computed hash includes the old expiration. A pure
                # renewal must not manufacture a new edition or revoke citations.
                same_poll = (
                    not model.provenance.content_hash
                    and existing["valid_until"] is not None
                    and valid_until is not None and valid_until >= existing["valid_until"]
                    and title == existing["title"] and event.get("actor") == existing["actor"]
                    and (not project or project == existing["project"])
                    and full_body == self._resolve_full_body(existing)
                )
                if older_snapshot or change.stale or (
                    (old_hash == content_hash or same_poll) and not switched_capture and not metadata_changed
                    and not change.membership_change and not change.changed
                ):
                    if change.observed:
                        existing = live_state.advance_observation(
                            conn, existing, old_payload, event["t_observed"], valid_until,
                        )
                        if valid_until is not None and valid_until <= now:
                            self._purge_semantic_vectors_for_raw_ids(conn, [str(existing["id"])])
                            if existing["episode_id"]:
                                self._purge_semantic_vectors_for_episode_ids(
                                    conn, [str(existing["episode_id"])]
                                )
                    # Content identity is independent of permission. A late restriction must
                    # immediately reach dependent memories, even when the text never changed.
                    restricted = strictest_tier([existing["privacy_tier"], tier])
                    if restricted != existing["privacy_tier"] or (event["privacy"].get("locked") and (
                        not old_lock or not set(pii_tags).issubset(old_privacy.get("pii_tags") or [])
                    )):
                        refreshed = self._update_raw_privacy_tx(
                            conn,
                            existing["id"],
                            restricted,
                            now,
                            lock=bool(old_lock or event["privacy"].get("locked")),
                            tags=pii_tags,
                            record_override=write_l0,
                        )
                        return {
                            "status": "updated", "event": refreshed, "episode_id": existing["episode_id"],
                            "links_created": 0,
                        }
                    return {
                        "status": "existing",
                        "event": self._hydrate_raw(conn, existing),
                    }

                raw_id = str(existing["id"])
                episode_id = str(existing["episode_id"] or "")
                eff_project = project or existing["project"]
                old_title = str(existing["title"] or "")
                old_full_body = self._resolve_full_body(existing)
                old_project = str(existing["project"] or "")
                old_tier = str(existing["privacy_tier"] or "")
                cmode = str(context.get("consumption_mode") or "").strip().lower()
                is_pure_live = cmode == "live_state" or (
                    not cmode
                    and (
                        str(event.get("source") or "") in _LIVE_STATE_ONLY_SOURCES
                        or str(event.get("source") or "").startswith("calendar.")
                    )
                )
                changed_words = old_title != title or old_full_body != full_body
                changed_claim = (
                    changed_words
                    or signal_changed
                    or old_project != str(eff_project or "")
                    or existing["actor"] != event.get("actor")
                    or change.changed
                )
                text_or_scope_changed = changed_claim or old_tier != tier
                if changed_claim and (write_l0 or not context.get("evidence_edited_at_ms")):
                    context["evidence_edited_at_ms"] = now
                elif not changed_claim and old_ctx.get("evidence_edited_at_ms"):
                    context["evidence_edited_at_ms"] = old_ctx["evidence_edited_at_ms"]
                body_char_len = len(full_body)
                body_blob_sha256: str | None = None
                stored_body = full_body
                if body_char_len > INLINE_BODY_LIMIT:
                    body_blob_sha256, body_char_len = self.blobs.put_text(full_body)
                    stored_body = full_body[:INLINE_BODY_LIMIT]
                    content["body_blob_sha256"] = body_blob_sha256
                    content["body_char_len"] = body_char_len
                else:
                    content.pop("body_blob_sha256", None)
                    content["body_char_len"] = body_char_len

                event["id"] = raw_id
                if episode_id:
                    event["episode_id"] = episode_id
                if eff_project:
                    event["project"] = eff_project
                    context["project"] = eff_project
                if write_l0:
                    self._archive_edition(event, existing["revision"] + 1)

                db_event = event
                if body_blob_sha256 is not None:
                    db_event = {**event, "content": {**content}}
                    for big_key in ("text", "transcript", "summary"):
                        val = db_event["content"].get(big_key)
                        if isinstance(val, str) and len(val) > INLINE_BODY_LIMIT:
                            db_event["content"][big_key] = val[:INLINE_BODY_LIMIT]
                event_json = json.dumps(
                    db_event, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )

                conn.execute(
                    """UPDATE raw_events
                       SET kind=?, t_start=?, t_end=?, t_observed=?, actor=?, device_id=COALESCE(?,device_id),
                           project=COALESCE(?, project), privacy_tier=?, attention=?,
                           curation_tier=?, title=?, body_text=?, body_blob_sha256=?,
                           body_char_len=?, locator=?, event_json=?, content_hash=?,
                           valid_until=?, revision=revision+1, updated_at=?
                       WHERE id=?""",
                    (
                        event["kind"],
                        event["t_start"],
                        event["t_end"],
                        event["t_observed"],
                        event.get("actor"),
                        event.get("device_id"),
                        eff_project,
                        tier,
                        event.get("attention"),
                        context.get("curation_tier"),
                        title,
                        stored_body,
                        body_blob_sha256,
                        body_char_len,
                        prov.get("locator"),
                        event_json,
                        content_hash,
                        valid_until,
                        now,
                        raw_id,
                    ),
                )
                if switched_capture:
                    conn.execute(
                        "UPDATE raw_events SET connector=?,source_id=?,device_id=? WHERE id=?",
                        (prov["connector"], prov["source_id"], event.get("device_id"), raw_id),
                    )
                if text_or_scope_changed:
                    self._delete_raw_fts_rows(
                        conn,
                        raw_id,
                        old_title=old_title,
                        old_body=old_full_body,
                        old_project=old_project,
                        include_raw_fts=True,
                        include_chunks_fts=True,
                    )
                    header_meta = f"{title}\n{eff_project or ''}\n{' '.join(anchors)}"
                    fts_rows = self._build_canonical_raw_fts_rows(
                        raw_id, full_body, header=header_meta
                    )
                    chunk_fts_rows = self._build_raw_chunk_fts_rows(
                        raw_id,
                        full_body,
                        title=title,
                        project=eff_project,
                        privacy_tier=tier,
                        has_blob=(body_blob_sha256 is not None),
                    )
                    self._insert_raw_fts_rows(conn, raw_id, fts_rows, chunk_fts_rows)
                    conn.execute("DELETE FROM entity_edges WHERE item_kind='raw' AND item_id=?", (raw_id,))
                    self._purge_semantic_vectors_for_raw_ids(conn, [raw_id])
                    self._sync_entity_edges_for_raw(
                        conn,
                        raw_id,
                        source=event["source"],
                        episode_id=episode_id,
                        actor=event.get("actor"),
                        text=full_body or stored_body,
                        privacy_tier=tier,
                    )
                    self._invalidate_entity_df_cache()
                    self._invalidate_semantic_cache()
                if tier != "shareable" or (valid_until is not None and valid_until <= now):
                    self._purge_semantic_vectors_for_raw_ids(conn, [raw_id])
                    if episode_id:
                        self._purge_semantic_vectors_for_episode_ids(conn, [episode_id])
                conn.execute("DELETE FROM event_anchors WHERE event_id=?", (raw_id,))
                conn.executemany(
                    "INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
                    [(raw_id, a) for a in anchors],
                )
                if episode_id:
                    self._recompute_episode_envelope(
                        conn,
                        episode_id,
                        now,
                        reopen_curated=(text_or_scope_changed and not is_pure_live),
                    )
                if old_tier != tier:
                    self._propagate_evidence_privacy(conn, raw_id, now)
                if write_l0 and (
                    old_tier != tier or privacy_is_locked(event.get("privacy")) != old_lock
                ):
                    withdrawal.plan_privacy_override(self, conn, raw_id, now)
                if changed_claim:
                    conn.execute("DELETE FROM links WHERE src_id=? OR dst_id=?", (raw_id, raw_id))
                    if cc_relations.has_relations_tables(conn):
                        conn.execute(
                            "DELETE FROM relation_edges "
                            "WHERE dst_kind = 'raw' AND dst_id = ? "
                            "AND json_extract(metadata_json, '$.curated') = 1",
                            (raw_id,),
                        )
                    withdrawal.correct_evidence(self, conn, raw_id, now, live_episode=episode_id if is_pure_live else None)
                    if not observation:
                        self._insert_explicit_links(conn, event, now)
                        if not _defer_generated_links:
                            self._run_deterministic_linker(conn, event, title, stored_body, anchors, now)
                if tier == "local_only":
                    cc_relations.purge_relations_for_raw(conn, [raw_id])
                else:
                    cc_relations.sync_relations_for_raw(
                        conn,
                        event,
                        self.entity_registry,
                        project=eff_project,
                        anchors=anchors,
                        privacy_tier=tier,
                        deleted=False,
                        observation=observation,
                        full_body=full_body,
                        remirror_curated=not changed_claim,
                    )
                    if old_tier == "local_only":
                        cc_relations.resync_incoming_relations_for_raw(
                            conn, raw_id, self.entity_registry, blobs=self.blobs
                        )

                row = conn.execute("SELECT * FROM raw_events WHERE id=?", (raw_id,)).fetchone()
                hydrated = self._hydrate_raw(conn, row)
                if sync_md and episode_id:
                    self.sync_markdown_for_episode(episode_id)
                return {
                    "status": "updated",
                    "event": hydrated,
                    "episode_id": episode_id or None,
                    "links_created": 0,
                }

            body_char_len = len(full_body)
            body_blob_sha256: str | None = None
            stored_body = full_body

            # Tier large payloads into content-addressed L0.5 blob store so SQLite stays compact
            if body_char_len > INLINE_BODY_LIMIT:
                body_blob_sha256, body_char_len = self.blobs.put_text(full_body)
                stored_body = full_body[:INLINE_BODY_LIMIT]
                content["body_blob_sha256"] = body_blob_sha256
                content["body_char_len"] = body_char_len

            if write_l0:
                self._append_raw_event(event)

            # Build compact SQLite event_json without duplicating huge text already saved in blob store
            db_event = event
            if body_blob_sha256 is not None:
                db_event = {**event, "content": {**content}}
                for big_key in ("text", "transcript", "summary"):
                    val = db_event["content"].get(big_key)
                    if isinstance(val, str) and len(val) > INLINE_BODY_LIMIT:
                        db_event["content"][big_key] = val[:INLINE_BODY_LIMIT]
            event_json = json.dumps(
                db_event, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )

            episode_id = None if observation else self._assign_episode(
                conn,
                event=event,
                title=title,
                project=project,
                tier=tier,
                now=now,
            )
            event["episode_id"] = episode_id

            conn.execute(
                """INSERT INTO raw_events
                   (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                    device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
                    title, body_text, body_blob_sha256, body_char_len, locator, event_json,
                    content_hash, valid_until, deleted, revision, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?, ?)""",
                (
                    event["id"],
                    event["source"],
                    prov["connector"],
                    prov["source_id"],
                    event["kind"],
                    event["t_start"],
                    event["t_end"],
                    event["t_observed"],
                    event.get("device_id"),
                    event.get("actor"),
                    project,
                    episode_id,
                    tier,
                    event.get("attention"),
                    context.get("curation_tier"),
                    title,
                    stored_body,
                    body_blob_sha256,
                    body_char_len,
                    prov.get("locator"),
                    event_json,
                    content_hash,
                    valid_until,
                    now,
                    now,
                ),
            )
            self._index_raw_event(
                conn, event, title=title, full_body=full_body, tier=tier,
                has_blob=body_blob_sha256 is not None,
            )
            new_links = 0
            if episode_id:
                conn.execute(
                    "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                    (episode_id, event["id"]),
                )
                self._recompute_episode_envelope(conn, episode_id, now)
                self._insert_explicit_links(conn, event, now)
            if episode_id and not _defer_generated_links:
                new_links = self._run_deterministic_linker(conn, event, title, stored_body, anchors, now)

            row = conn.execute("SELECT * FROM raw_events WHERE id=?", (event["id"],)).fetchone()
            hydrated = self._hydrate_raw(conn, row)

        if sync_md and episode_id:
            self.sync_markdown_for_episode(episode_id)

        return {
            "status": "created",
            "event": hydrated,
            "episode_id": episode_id,
            "links_created": new_links,
        }

    def _index_raw_event(
        self, conn: sqlite3.Connection, event: dict[str, Any], *,
        title: str, full_body: str, tier: str, has_blob: bool,
    ) -> None:
        """Build the same raw search, chunk, entity and anchor indexes on ingest and replay."""
        raw_id = event["id"]
        project = event.get("project")
        anchors = event["anchors"]
        header = f"{title}\n{project or ''}\n{' '.join(anchors)}"
        fts_rows = self._build_canonical_raw_fts_rows(raw_id, full_body, header=header)
        chunk_rows = self._build_raw_chunk_fts_rows(
            raw_id, full_body, title=title, project=project, privacy_tier=tier, has_blob=has_blob,
        )
        self._insert_raw_fts_rows(conn, raw_id, fts_rows, chunk_rows)
        self._sync_entity_edges_for_raw(
            conn, raw_id, source=event["source"], episode_id=event.get("episode_id"),
            actor=event.get("actor"), text=full_body, privacy_tier=tier,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
            [(raw_id, a) for a in anchors],
        )
        cc_relations.sync_relations_for_raw(
            conn,
            event,
            self.entity_registry,
            project=project,
            anchors=anchors,
            privacy_tier=tier,
            deleted=False,
            observation=False,
            full_body=full_body,
        )

    def ingest_batch(
        self,
        events: list[RawEventIn | dict[str, Any]],
        *,
        write_l0: bool = True,
    ) -> dict[str, Any]:
        counts = {"created": 0, "updated": 0, "existing": 0, "deleted_skipped": 0, "links_created": 0}
        touched_episodes: set[str] = set()
        for item in events:
            try:
                res = self.ingest_event(item, write_l0=write_l0, sync_md=False)
            except HubStoreError as exc:
                if exc.status == 410:
                    counts["deleted_skipped"] += 1
                    continue
                raise
            counts[res["status"]] += 1
            counts["links_created"] += res.get("links_created", 0)
            if res.get("episode_id"):
                touched_episodes.add(res["episode_id"])
        return {**counts, "episodes_touched": len(touched_episodes)}

    def import_new_chat_messages(
        self, events: list[RawEventIn | dict[str, Any]]
    ) -> dict[str, int]:
        """One-off imports must not overwrite prior edits, privacy choices or tombstones."""
        pending: dict[tuple[str, str], RawEventIn] = {}
        existing = deleted = 0
        with self.batch_write(), self._tx() as conn:
            for item in events:
                event = (
                    item
                    if isinstance(item, RawEventIn)
                    else RawEventIn.model_validate(item)
                )
                if event.source != "ai_chat" or event.kind != "chat_turn":
                    raise ValueError("Expected AI chat messages")
                key = (event.provenance.connector, event.provenance.source_id)
                row = conn.execute(
                    "SELECT deleted FROM raw_events WHERE source='ai_chat' AND connector=? AND source_id=?",
                    key,
                ).fetchone()
                if row is not None and row["deleted"]:
                    deleted += 1
                elif row is not None or key in pending:
                    existing += 1
                else:
                    pending[key] = event
            counts = self.ingest_batch(list(pending.values()))
            counts["existing"] += existing
            counts["deleted_skipped"] += deleted
            return counts

    def ingest_sessions_bulk(
        self,
        sessions: list[dict[str, Any]],
        *,
        memories: list[dict[str, Any]] | None = None,
        project: str | None = None,
    ) -> dict[str, int]:
        """Single-transaction bulk ingest for structured multi-session conversations.

        Populates the exact same SQLite tables (`episodes`, `episodes_fts`, `raw_events`,
        `raw_fts`, `episode_events`, and optional `memories`/`memories_fts`/`memory_evidence`)
        using production `index_tokens()` and `chunk_text()`, without per-turn transaction
        overhead. Primarily used by benchmark evaluation and fast session imports.
        """
        now = now_ms()
        ep_count = 0
        raw_count = 0
        mem_count = 0

        with self._tx(True) as conn:
            ep_rows: list[tuple[Any, ...]] = []
            ep_fts_rows: list[tuple[str, str]] = []
            raw_rows: list[tuple[Any, ...]] = []
            raw_fts_rows: list[tuple[str, str]] = []
            raw_chunk_fts_rows: list[tuple[str, str, str, str]] = []
            ep_ev_rows: list[tuple[str, str]] = []

            for sess in sessions:
                ep_id = str(sess["episode_id"])
                ep_title = str(sess.get("title") or ep_id)[:240]
                ep_summary = str(sess.get("summary") or "")
                ep_overview = str(sess.get("overview") or "")
                ep_status = str(sess.get("status") or ("curated" if ep_summary else "pending_curation"))
                turns = sess.get("turns") or []
                t_start = int(sess.get("t_start") or (turns[0].get("t_start", now) if turns else now))
                t_end = int(sess.get("t_end") or (turns[-1].get("t_start", t_start) if turns else t_start))
                if t_end < t_start:
                    t_end = t_start
                ep_rows.append(
                    (
                        ep_id,
                        ep_title,
                        ep_summary,
                        ep_overview,
                        project,
                        "ai_chat",
                        t_start,
                        t_end,
                        ep_status,
                        "explicit_session",
                        "[]",
                        "shareable",
                        None,
                        "benchmark" if ep_status == "curated" else None,
                        1,
                        now,
                        now,
                    )
                )
                # Index episode title + summary + overview (and full session turns for uncurated sessions)
                ep_fts_parts = [ep_title, ep_summary, ep_overview]
                if not ep_summary and turns:
                    joined_turns = "\n".join(str(t.get("text") or "") for t in turns)
                    ep_fts_parts.append(joined_turns[:64_000])
                ep_fts_rows.append((ep_id, index_tokens("\n".join(p for p in ep_fts_parts if p))))
                ep_count += 1

                for turn in turns:
                    rid = str(turn["id"])
                    t_ms = int(turn.get("t_start") or t_start)
                    actor = str(turn.get("actor") or "self")
                    turn_title = str(turn.get("title") or f"{ep_title} · {actor}")[:240]
                    body = str(turn.get("text") or "")
                    source_id = str(turn.get("source_id") or rid)
                    if replay_guards.deleted(conn, {
                        "id": rid, "source": "ai_chat",
                        "provenance": {"connector": "benchmark-session", "source_id": source_id},
                    }):
                        raise HubStoreError("Source record was deleted", 410)
                    locator = str(turn.get("locator") or f"session://{ep_id}#{source_id}")
                    ev_json = json.dumps(
                        {
                            "id": rid,
                            "source": "ai_chat",
                            "kind": "chat_turn",
                            "t_start": t_ms,
                            "t_end": t_ms,
                            "actor": actor,
                            "project": project,
                            "episode_id": ep_id,
                            "content": {"title": turn_title, "text": body[:INLINE_BODY_LIMIT]},
                            "provenance": {
                                "connector": "benchmark-session",
                                "source_id": source_id,
                                "locator": locator,
                            },
                            "privacy": {"tier": "shareable"},
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    raw_rows.append(
                        (
                            rid,
                            "ai_chat",
                            "benchmark-session",
                            source_id,
                            "chat_turn",
                            t_ms,
                            t_ms,
                            now,
                            "benchmark",
                            actor,
                            project,
                            ep_id,
                            "shareable",
                            None,
                            (
                                "tool_trace"
                                if is_mechanical_ai_tool_record(
                                    {"source": "ai_chat", "kind": "chat_turn", "body_text": body}
                                )
                                else None
                            ),
                            turn_title,
                            body[:INLINE_BODY_LIMIT],
                            None,
                            len(body),
                            locator,
                            ev_json,
                            0,
                            1,
                            now,
                            now,
                        )
                    )
                    ep_ev_rows.append((ep_id, rid))
                    header = f"{turn_title}\n{actor}\n{project or ''}"
                    raw_fts_rows.extend(
                        self._build_canonical_raw_fts_rows(rid, body, header=header)
                    )
                    if len(body) > INLINE_BODY_LIMIT:
                        raw_chunk_fts_rows.extend(
                            self._build_raw_chunk_fts_rows(
                                rid,
                                body,
                                title=turn_title,
                                project=project,
                                privacy_tier="shareable",
                            )
                        )
                    raw_count += 1

            conn.executemany(
                """INSERT INTO episodes
                   (id, title, summary, overview, project, primary_source, t_start, t_end,
                    status, boundary_reason, entities_json, privacy_tier, markdown_path,
                    curated_by, revision, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ep_rows,
            )
            conn.executemany(
                "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                ep_fts_rows,
            )
            conn.executemany(
                """INSERT INTO raw_events
                   (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                    device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
                    title, body_text, body_blob_sha256, body_char_len, locator, event_json,
                    deleted, revision, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                raw_rows,
            )
            bulk_tracked: list[tuple[str, str, int]] = []
            for fts_row in raw_fts_rows:
                cur = conn.execute(
                    "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                    fts_row,
                )
                if cur.lastrowid is not None:
                    bulk_tracked.append((fts_row[0], "raw_fts", int(cur.lastrowid)))
            if raw_chunk_fts_rows:
                for crow in raw_chunk_fts_rows:
                    cur = conn.execute(
                        "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, ?, ?, ?)",
                        crow,
                    )
                    if cur.lastrowid is not None:
                        bulk_tracked.append((crow[0], "raw_chunks_fts", int(cur.lastrowid)))
            if bulk_tracked:
                conn.executemany(
                    "INSERT OR IGNORE INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, ?, ?)",
                    bulk_tracked,
                )
            conn.executemany(
                "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                ep_ev_rows,
            )

            if memories:
                mem_rows: list[tuple[Any, ...]] = []
                mem_fts_rows: list[tuple[str, str]] = []
                mem_ev_rows: list[tuple[str, str]] = []
                for mem in memories:
                    mid = str(mem.get("id") or new_ulid("mem_"))
                    mtitle = str(mem.get("title") or "Observation")[:240]
                    mbody = str(mem.get("body") or "")
                    mkind = str(mem.get("kind") or "fact")
                    tags = list(mem.get("tags") or [])
                    ev_ids = list(mem.get("evidence_ids") or [])
                    mem_rows.append(
                        (
                            mid,
                            mtitle,
                            mbody,
                            mkind,
                            project,
                            "curated",
                            json.dumps(tags, ensure_ascii=False),
                            "shareable",
                            0,
                            0,
                            "benchmark",
                            1,
                            now,
                            now,
                        )
                    )
                    mem_fts_rows.append(
                        (mid, index_tokens(f"{mtitle}\n{mbody}\n{project or ''}\n{' '.join(tags)}"))
                    )
                    for eid in ev_ids:
                        mem_ev_rows.append((mid, str(eid)))
                    mem_count += 1
                conn.executemany(
                    """INSERT INTO memories
                       (id, title, body, kind, project, origin, tags_json, privacy_tier,
                        needs_review, deleted, curated_by, revision, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    mem_rows,
                )
                conn.executemany(
                    "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                    mem_fts_rows,
                )
                conn.executemany(
                    "INSERT OR IGNORE INTO memory_evidence(memory_id, raw_id) VALUES (?, ?)",
                    mem_ev_rows,
                )

        return {"episodes": ep_count, "raw_events": raw_count, "memories": mem_count}

    @staticmethod
    def _extract_event_session_id(event: dict[str, Any]) -> str | None:
        ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
        meta = event.get("meta") if isinstance(event.get("meta"), dict) else {}
        for cand in (ctx.get("session_id"), meta.get("session_id"), event.get("session_id")):
            if isinstance(cand, str) and cand.strip():
                return cand.strip()
        return None

    def _promote_episode_project(
        self,
        conn: sqlite3.Connection,
        episode_id: str,
        project: str,
        now: int,
        *,
        only_raw_id: str | None = None,
    ) -> None:
        """Promote an episode's NULL project and backfill project-less raw events in that episode."""
        ep = conn.execute(
            "SELECT title, summary, overview, project FROM episodes WHERE id=?",
            (episode_id,),
        ).fetchone()
        if ep is None:
            return
        if not ep["project"]:
            conn.execute(
                "UPDATE episodes SET project=?, revision=revision+1, updated_at=? WHERE id=?",
                (project, now, episode_id),
            )
            conn.execute("DELETE FROM episodes_fts WHERE episode_id=?", (episode_id,))
            fts_text = "\n".join(
                p for p in (ep["title"], ep["summary"], ep["overview"], project) if p
            )
            conn.execute(
                "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                (episode_id, index_tokens(fts_text)),
            )

        if only_raw_id is not None:
            null_rows = conn.execute(
                """SELECT r.id, r.event_json, r.privacy_tier, r.body_text, r.body_blob_sha256
                   FROM raw_events r
                   WHERE r.id = ? AND r.deleted = 0 AND r.project IS NULL""",
                (only_raw_id,),
            ).fetchall()
        else:
            null_rows = conn.execute(
                """SELECT r.id, r.event_json, r.privacy_tier, r.body_text, r.body_blob_sha256
                   FROM raw_events r
                   JOIN episode_events ee ON ee.raw_id = r.id
                   WHERE ee.episode_id = ? AND r.deleted = 0 AND r.project IS NULL""",
                (episode_id,),
            ).fetchall()

        for r in null_rows:
            updated_json = r["event_json"]
            ev_obj_sync: dict[str, Any] | None = None
            if updated_json:
                try:
                    ev_obj = json.loads(updated_json)
                    if isinstance(ev_obj, dict):
                        ev_obj["project"] = project
                        ctx = ev_obj.get("context")
                        if isinstance(ctx, dict):
                            ctx["project"] = project
                            ctx["project_inferred"] = True
                        updated_json = json.dumps(
                            ev_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                        )
                        ev_obj_sync = {**ev_obj, "id": r["id"]}
                except ValueError:
                    pass
            conn.execute(
                "UPDATE raw_events SET project=?, revision=revision+1, event_json=?, updated_at=? WHERE id=?",
                (project, updated_json, now, r["id"]),
            )
            conn.execute(
                "INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
                (r["id"], f"project:{project}"),
            )
            if ev_obj_sync is not None:
                cur_ancs = [
                    str(a[0])
                    for a in conn.execute(
                        "SELECT anchor FROM event_anchors WHERE event_id=?", (r["id"],)
                    ).fetchall()
                ]
                cc_relations.sync_relations_for_raw(
                    conn,
                    ev_obj_sync,
                    self.entity_registry,
                    project=project,
                    anchors=cur_ancs,
                    privacy_tier=str(r["privacy_tier"] or "local_only"),
                    deleted=False,
                    observation=False,
                    full_body=self._resolve_full_body(r),
                )
        if null_rows:
            self._refresh_raw_fts_headers(conn, (r["id"] for r in null_rows))

    def _assign_episode(
        self,
        conn: sqlite3.Connection,
        *,
        event: dict[str, Any],
        title: str,
        project: str | None,
        tier: PrivacyTier,
        now: int,
    ) -> str:
        explicit_ep = event.get("episode_id")
        # Vault pointers are catalog records. They cannot join the user's
        # adjacent working session even when both have a project in common.
        is_catalog = not ordinary_source(event["source"])
        if is_catalog:
            explicit_ep = new_ulid("ep_")
        if explicit_ep:
            row = conn.execute(
                "SELECT id, project FROM episodes WHERE id=?", (explicit_ep,)
            ).fetchone()
            if row is not None:
                if row["project"] is None and project:
                    self._promote_episode_project(conn, row["id"], project, now)
                return row["id"]
            ep_title = title[:120] or f"{event['source']} 会话"
            is_manual_note = event["source"] == "notes.manual"
            ep_status = "curated" if is_manual_note or is_catalog else "pending_curation"
            ep_curator = "owner" if is_manual_note else None
            conn.execute(
                """INSERT INTO episodes
                   (id, title, summary, overview, project, primary_source, t_start, t_end,
                    status, boundary_reason, entities_json, privacy_tier, markdown_path,
                    curated_by, revision, created_at, updated_at)
                   VALUES (?, ?, '', '', ?, ?, ?, ?, ?, 'explicit_session', '[]', ?, NULL, ?, 1, ?, ?)""",
                (
                    explicit_ep,
                    ep_title,
                    project,
                    event["source"],
                    event["t_start"],
                    event["t_end"],
                    ep_status,
                    tier,
                    ep_curator,
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                (explicit_ep, index_tokens(f"{ep_title}\n{project or ''}")),
            )
            return explicit_ep

        # Manual memory provenance notes (`notes.manual`) and imported external Agent memories
        # (`agent.memory`) are already distilled; isolate them into a curated standalone episode
        # so they never inflate pending curation queues or attach onto unrelated channel episodes.
        if event["source"] in {"notes.manual", "agent.memory"}:
            new_id = new_ulid("ep_")
            is_ext_agent = event["source"] == "agent.memory"
            ep_title = title[:120] or ("外部 Agent 记忆" if is_ext_agent else "手动记录")
            boundary_reason = "external_agent_memory" if is_ext_agent else "manual_memory"
            curated_by = "agent-import" if is_ext_agent else "owner"
            conn.execute(
                """INSERT INTO episodes
                   (id, title, summary, overview, project, primary_source, t_start, t_end,
                    status, boundary_reason, entities_json, privacy_tier, markdown_path,
                    curated_by, revision, created_at, updated_at)
                   VALUES (?, ?, '', '', ?, ?, ?, ?, 'curated', ?, '[]', ?, NULL, ?, 1, ?, ?)""",
                (
                    new_id,
                    ep_title,
                    project,
                    event["source"],
                    event["t_start"],
                    event["t_end"],
                    boundary_reason,
                    tier,
                    curated_by,
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                (new_id, index_tokens(f"{ep_title}\n{project or ''}")),
            )
            return new_id

        # Privacy & voice isolation predicates for automatic episode matching:
        # 1. Never auto-merge `local_only` events into `shareable`/`redacted` episodes (or vice
        #    versa), preventing ambient local-only notifications from tainting shareable sessions.
        # 2. Unconditionally isolate `automatic` (`always_on`/`scheduled`/`rolling_buffer`) voice
        #    inside pure `primary_source='voice'` episodes regardless of project or privacy tier,
        #    and prevent non-automatic events from merging into any episode containing automatic
        #    voice. Intentional manual voice with an explicit project still co-clusters cleanly.
        priv_match_sql = (
            "e.privacy_tier = 'local_only'"
            if tier == "local_only"
            else "e.privacy_tier != 'local_only'"
        )
        priv_match_plain_sql = (
            "privacy_tier = 'local_only'"
            if tier == "local_only"
            else "privacy_tier != 'local_only'"
        )
        priv_match_sql += " AND e.primary_source!='vault' AND e.primary_source NOT LIKE 'vault.%'"
        priv_match_plain_sql += " AND primary_source!='vault' AND primary_source NOT LIKE 'vault.%'"
        ev_source = str(event.get("source") or "")
        ev_ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
        is_auto_voice = ev_source == "voice" and automatic(ev_ctx)
        _auto_voice_exists_e = (
            "EXISTS (SELECT 1 FROM episode_events ee_v JOIN raw_events r_v ON r_v.id = ee_v.raw_id "
            "WHERE ee_v.episode_id = e.id AND r_v.deleted = 0 AND r_v.source = 'voice' "
            "AND LOWER(REPLACE(REPLACE(COALESCE(json_extract(r_v.event_json, '$.context.capture_mode'), ''), '_', ''), '-', '')) "
            "IN ('alwayson', 'scheduled', 'rollingbuffer'))"
        )
        _auto_voice_exists_plain = (
            "EXISTS (SELECT 1 FROM episode_events ee_v JOIN raw_events r_v ON r_v.id = ee_v.raw_id "
            "WHERE ee_v.episode_id = episodes.id AND r_v.deleted = 0 AND r_v.source = 'voice' "
            "AND LOWER(REPLACE(REPLACE(COALESCE(json_extract(r_v.event_json, '$.context.capture_mode'), ''), '_', ''), '-', '')) "
            "IN ('alwayson', 'scheduled', 'rollingbuffer'))"
        )
        _non_voice_exists_e = (
            "EXISTS (SELECT 1 FROM episode_events ee_nv JOIN raw_events r_nv ON r_nv.id = ee_nv.raw_id "
            "WHERE ee_nv.episode_id = e.id AND r_nv.deleted = 0 AND r_nv.source != 'voice')"
        )
        _non_voice_exists_plain = (
            "EXISTS (SELECT 1 FROM episode_events ee_nv JOIN raw_events r_nv ON r_nv.id = ee_nv.raw_id "
            "WHERE ee_nv.episode_id = episodes.id AND r_nv.deleted = 0 AND r_nv.source != 'voice')"
        )
        src_match_sql = ""
        src_match_params: list[Any] = []
        if is_auto_voice:
            priv_match_sql += f" AND e.primary_source = 'voice' AND NOT {_non_voice_exists_e}"
            priv_match_plain_sql += f" AND NOT {_non_voice_exists_plain}"
            src_match_sql = " AND primary_source = ?"
            src_match_params.append("voice")
        else:
            priv_match_sql += f" AND NOT {_auto_voice_exists_e}"
            priv_match_plain_sql += f" AND NOT {_auto_voice_exists_plain}"
            if ev_source not in _DESKTOP_AMBIENT_SOURCES and (tier == "local_only" or not project):
                # Keep unattributed (`project is None`) or `local_only` plugin events
                # strictly isolated to their own `primary_source` so Obsidian / GitHub / Calendar / IM / voice
                # events are never swallowed into ambient `window` / `browser` episodes.
                if ev_source == "voice":
                    priv_match_sql += " AND e.primary_source = 'voice'"
                src_match_sql = " AND primary_source = ?"
                src_match_params.append(ev_source)
            elif not project:
                src_match_sql = " AND primary_source IN ('ai_chat', 'browser', 'clipboard', 'window')"

        # Session-aware matching (REC-184): prioritize an active/recent open episode with the
        # same (source, session_id) within the session window so mid-session cwd/project
        # transitions (None <-> concrete project) keep one unified Episode and preserve project
        # attribution for earlier turns.
        # Query the indexed session first. A long session may have thousands
        # of turns in one episode. Evaluate the permission and automatic voice
        # exclusions once per distinct episode, preserving every boundary.
        session_id = self._extract_event_session_id(event)
        if session_id:
            session_candidate = conn.execute(
                f"""WITH candidates AS (
                   SELECT DISTINCT r.episode_id
                   FROM raw_events r
                   WHERE r.source = ?
                     AND json_extract(r.event_json, '$.context.session_id') = ?
                     AND r.t_end >= ?
                     AND r.deleted = 0
                     AND r.episode_id IS NOT NULL
                     AND +r.t_start >= ?
                     AND +r.t_start <= ?
                   )
                   SELECT e.id, e.project
                   FROM candidates c CROSS JOIN episodes e ON e.id = c.episode_id
                   WHERE {priv_match_sql}
                     AND e.t_end >= ?
                     AND e.t_start <= ?
                   ORDER BY e.t_end DESC
                   LIMIT 1""",
                (
                    event["source"],
                    session_id,
                    event["t_start"] - EPISODE_GAP_MS * 4,
                    event["t_start"] - EPISODE_GAP_MS * 4,
                    event["t_end"] + EPISODE_GAP_MS,
                    event["t_start"] - EPISODE_GAP_MS,
                    event["t_end"] + EPISODE_GAP_MS,
                ),
            ).fetchone()
            ctx_sid = (
                (event.get("context") or {}).get("session_id")
                if isinstance(event.get("context"), dict)
                else None
            )
            if session_candidate is None and not (isinstance(ctx_sid, str) and ctx_sid.strip()):
                session_candidate = conn.execute(
                    f"""WITH candidates AS (
                       SELECT DISTINCT r.episode_id
                       FROM raw_events r
                       WHERE r.source = ?
                         AND r.deleted = 0
                         AND r.episode_id IS NOT NULL
                         AND r.t_start >= ?
                         AND r.t_start <= ?
                         AND (
                           json_extract(r.event_json, '$.meta.session_id') = ?
                           OR json_extract(r.event_json, '$.session_id') = ?
                         )
                       )
                       SELECT e.id, e.project
                       FROM candidates c CROSS JOIN episodes e ON e.id = c.episode_id
                       WHERE {priv_match_sql}
                         AND e.t_end >= ?
                         AND e.t_start <= ?
                       ORDER BY e.t_end DESC
                       LIMIT 1""",
                    (
                        event["source"],
                        event["t_start"] - EPISODE_GAP_MS * 4,
                        event["t_end"] + EPISODE_GAP_MS,
                        session_id,
                        session_id,
                        event["t_start"] - EPISODE_GAP_MS,
                        event["t_end"] + EPISODE_GAP_MS,
                    ),
                ).fetchone()
            if session_candidate is not None:
                if session_candidate["project"] is None and project:
                    self._promote_episode_project(conn, session_candidate["id"], project, now)
                return session_candidate["id"]

        # Otherwise find most recent open episode within 30min window for same project & privacy class
        if event["source"] == "ai_chat" and (event.get("context") or {}).get("capture_method") in {"web_dom", "archive"}:
            # An opened archive and an unrelated live thread can share a
            # project and time. Only the session match above is trustworthy.
            candidate = None
        elif project:
            candidate = conn.execute(
                f"""SELECT id, t_start, t_end FROM episodes
                   WHERE project=? AND {priv_match_plain_sql}{src_match_sql}
                     AND t_end >= ? AND t_start <= ?
                   ORDER BY t_end DESC LIMIT 1""",
                (project, *src_match_params, event["t_start"] - EPISODE_GAP_MS, event["t_end"] + EPISODE_GAP_MS),
            ).fetchone()
        else:
            candidate = conn.execute(
                f"""SELECT id, t_start, t_end FROM episodes
                   WHERE project IS NULL AND {priv_match_plain_sql}{src_match_sql}
                     AND t_end >= ? AND t_start <= ?
                   ORDER BY t_end DESC LIMIT 1""",
                (*src_match_params, event["t_start"] - EPISODE_GAP_MS, event["t_end"] + EPISODE_GAP_MS),
            ).fetchone()
            # Keep distinct unattributed sessions from the same source separated so later
            # session-scoped project promotion never leaks across unrelated sessions.
            if candidate is not None and session_id:
                other_session = conn.execute(
                    """SELECT 1
                       FROM raw_events r
                       JOIN episode_events ee ON ee.raw_id = r.id
                       WHERE ee.episode_id = ?
                         AND r.source = ?
                         AND r.deleted = 0
                         AND COALESCE(
                           NULLIF(json_extract(r.event_json, '$.context.session_id'), ''),
                           NULLIF(json_extract(r.event_json, '$.meta.session_id'), ''),
                           NULLIF(json_extract(r.event_json, '$.session_id'), '')
                         ) IS NOT NULL
                         AND COALESCE(
                           NULLIF(json_extract(r.event_json, '$.context.session_id'), ''),
                           NULLIF(json_extract(r.event_json, '$.meta.session_id'), ''),
                           NULLIF(json_extract(r.event_json, '$.session_id'), '')
                         ) != ?
                       LIMIT 1""",
                    (candidate["id"], event["source"], session_id),
                ).fetchone()
                if other_session is not None:
                    candidate = None

        if candidate is not None:
            return candidate["id"]

        new_id = new_ulid("ep_")
        ep_title = title[:120] or f"{event['source']} 活动"
        conn.execute(
            """INSERT INTO episodes
               (id, title, summary, overview, project, primary_source, t_start, t_end,
                status, boundary_reason, entities_json, privacy_tier, markdown_path,
                curated_by, revision, created_at, updated_at)
               VALUES (?, ?, '', '', ?, ?, ?, ?, 'pending_curation', 'time_gap_or_project', '[]', ?, NULL, NULL, 1, ?, ?)""",
            (
                new_id,
                ep_title,
                project,
                event["source"],
                event["t_start"],
                event["t_end"],
                tier,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
            (new_id, index_tokens(f"{ep_title}\n{project or ''}")),
        )
        return new_id

    def _recompute_episode_envelope(
        self,
        conn: sqlite3.Connection,
        episode_id: str,
        now: int,
        *,
        reopen_curated: bool = True,
        promote_projects: bool = True,
    ) -> None:
        rows = conn.execute(
            """SELECT r.id, r.t_start, r.t_end, r.privacy_tier, r.source, r.project, r.event_json
               FROM raw_events r JOIN episode_events ee ON ee.raw_id = r.id
               WHERE ee.episode_id = ? AND r.deleted = 0""",
            (episode_id,),
        ).fetchall()
        if not rows:
            return
        t_start = min(r["t_start"] for r in rows)
        t_end = max(r["t_end"] for r in rows)
        tier = strictest_tier([r["privacy_tier"] for r in rows])
        ep = conn.execute(
            "SELECT status, project, boundary_reason FROM episodes WHERE id=?", (episode_id,)
        ).fetchone()
        if ep and ep["status"] == "manual":
            new_status = "manual"
            if ep["boundary_reason"] == "evidence_withdrawn":
                tier = "local_only"
        elif ep and ep["status"] == "curated" and (
            not reopen_curated
            or all(r["source"] in {"notes.manual", "agent.memory"} for r in rows)
        ):
            new_status = "curated"
        else:
            new_status = "pending_curation"
        conn.execute(
            """UPDATE episodes
               SET t_start=?, t_end=?, privacy_tier=?, status=?, updated_at=?, revision=revision+?
               WHERE id=?""",
            (t_start, t_end, tier, new_status, now, int(len(rows) > 1), episode_id),
        )
        if tier != "shareable":
            self._purge_semantic_vectors_for_episode_ids(conn, [episode_id])
        ep_project = ep["project"] if ep else None
        if ep_project and promote_projects:
            for r in rows:
                if r["project"] is not None:
                    continue
                if not r["event_json"]:
                    continue
                try:
                    ev_obj = json.loads(r["event_json"])
                except ValueError:
                    continue
                if isinstance(ev_obj, dict) and self._extract_event_session_id(ev_obj):
                    self._promote_episode_project(
                        conn, episode_id, ep_project, now, only_raw_id=r["id"]
                    )

    def split_privacy_tainted_episodes(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Split historical mixed episodes where:
        1. A `local_only` episode contains non-`local_only` (`shareable`/`redacted`) events, OR
        2. A non-`voice` episode swallowed `source='voice'` transcript events.

        L0 raw event contents are never modified or deleted; only episode links and envelopes
        are cleanly separated so shareable & voice context is no longer locked out of curation.
        """
        now = now_ms()
        tainted_ep_count = 0
        voice_swallowed_ep_count = 0
        rescued_shareable_events = 0
        rescued_voice_events = 0
        created_episodes = 0

        with self._tx(not dry_run) as conn:
            # 1. Episodes marked local_only that also hold non-local_only raw events
            tainted_rows = conn.execute(
                """SELECT e.id, e.project, e.primary_source, e.title
                   FROM episodes e
                   WHERE e.privacy_tier = 'local_only'
                     AND e.status!='manual'
                     AND EXISTS (
                       SELECT 1 FROM episode_events ee
                       JOIN raw_events r ON r.id = ee.raw_id
                       WHERE ee.episode_id = e.id AND r.deleted = 0 AND r.privacy_tier != 'local_only'
                     )"""
            ).fetchall()

            _auto_mode_sql = (
                "LOWER(REPLACE(REPLACE(COALESCE(json_extract(r.event_json, '$.context.capture_mode'), ''), '_', ''), '-', '')) "
                "IN ('alwayson', 'scheduled', 'rollingbuffer')"
            )
            # 2. Non-voice episodes that swallowed automatic, inferred-project, unattributed,
            #    or project-mismatched canonical voice events
            voice_mix_rows = conn.execute(
                f"""SELECT e.id, e.project, e.primary_source, e.title
                   FROM episodes e
                   WHERE e.primary_source != 'voice'
                     AND e.status!='manual'
                     AND EXISTS (
                       SELECT 1 FROM episode_events ee
                       JOIN raw_events r ON r.id = ee.raw_id
                       WHERE ee.episode_id = e.id AND r.deleted = 0 AND r.source = 'voice'
                         AND r.privacy_tier!='local_only' AND r.episode_id=e.id
                         AND (
                           {_auto_mode_sql}
                           OR json_extract(r.event_json, '$.context.project_inferred') = 1
                           OR r.project IS NULL
                           OR COALESCE(r.project, '') != COALESCE(e.project, '')
                         )
                     )"""
            ).fetchall()

            # 3. Voice episodes containing automatic voice that also swallowed canonical non-voice events
            auto_voice_mixed_rows = conn.execute(
                f"""SELECT e.id, e.project, e.primary_source, e.title
                   FROM episodes e
                   WHERE e.primary_source = 'voice'
                     AND e.status!='manual'
                     AND EXISTS (
                       SELECT 1 FROM episode_events ee
                       JOIN raw_events r ON r.id = ee.raw_id
                       WHERE ee.episode_id = e.id AND r.deleted = 0 AND r.source = 'voice'
                         AND {_auto_mode_sql}
                     )
                     AND EXISTS (
                       SELECT 1 FROM episode_events ee2
                       JOIN raw_events r2 ON r2.id = ee2.raw_id
                       WHERE ee2.episode_id = e.id AND r2.deleted = 0 AND r2.source != 'voice'
                         AND r2.privacy_tier!='local_only' AND r2.episode_id=e.id
                     )"""
            ).fetchall()

            seen_eps: set[str] = set()
            target_eps: list[sqlite3.Row] = []
            tainted_ids = {str(r["id"]) for r in tainted_rows}
            voice_mix_ids = {str(r["id"]) for r in voice_mix_rows}
            auto_voice_mixed_ids = {str(r["id"]) for r in auto_voice_mixed_rows}
            for r in [*tainted_rows, *voice_mix_rows, *auto_voice_mixed_rows]:
                eid = str(r["id"])
                if eid not in seen_eps:
                    seen_eps.add(eid)
                    target_eps.append(r)

            for ep in target_eps:
                ep_id = str(ep["id"])
                is_tainted = ep_id in tainted_ids
                has_swallowed_voice = ep_id in voice_mix_ids
                has_auto_voice_mix = ep_id in auto_voice_mixed_ids
                if is_tainted:
                    tainted_ep_count += 1
                if has_swallowed_voice or has_auto_voice_mix:
                    voice_swallowed_ep_count += 1

                ev_rows = conn.execute(
                    """SELECT r.id, r.source, r.project, r.privacy_tier, r.t_start, r.t_end,
                              r.title, r.episode_id, r.event_json
                       FROM episode_events ee
                       JOIN raw_events r ON r.id = ee.raw_id
                       WHERE ee.episode_id = ? AND r.deleted = 0
                       ORDER BY r.t_start ASC, r.id ASC""",
                    (ep_id,),
                ).fetchall()
                if not ev_rows:
                    continue

                # Partition out:
                # - swallowed risky `voice` events from non-voice episodes
                # - swallowed non-voice events from automatic-voice episodes
                # - non-`local_only` events from `local_only` episodes (grouped by source & project)
                split_groups: dict[tuple[str, str, str], list[sqlite3.Row]] = {}
                remain_count = 0
                ep_proj = str(ep["project"] or "")
                for r in ev_rows:
                    r_src = str(r["source"] or "")
                    r_tier = str(r["privacy_tier"] or "shareable")
                    r_proj = str(r["project"] or "")
                    r_ctx: dict[str, Any] = {}
                    try:
                        parsed_ev = json.loads(r["event_json"] or "{}")
                        if isinstance(parsed_ev, dict) and isinstance(parsed_ev.get("context"), dict):
                            r_ctx = parsed_ev["context"]
                    except Exception:
                        r_ctx = {}
                    # Reorganize only canonical, shareable sources. A reference
                    # from another summary cannot change the original grouping.
                    if r_tier == "local_only" or r["episode_id"] != ep_id:
                        remain_count += 1
                    elif has_swallowed_voice and r_src == "voice" and (
                        automatic(r_ctx)
                        or bool(r_ctx.get("project_inferred"))
                        or not r_proj
                        or (ep_proj and r_proj != ep_proj)
                    ):
                        voice_grp_proj = "" if r_ctx.get("project_inferred") else r_proj
                        key = ("voice", r_tier, voice_grp_proj)
                        split_groups.setdefault(key, []).append(r)
                        rescued_voice_events += 1
                    elif (has_auto_voice_mix and r_src != "voice") or (is_tainted and r_tier != "local_only"):
                        key = (r_src, r_tier, r_proj)
                        split_groups.setdefault(key, []).append(r)
                        rescued_shareable_events += 1
                    else:
                        remain_count += 1

                if not split_groups:
                    continue
                if remain_count == 0 and len(split_groups) == 1:
                    # Single clean group remaining -> just recompute original episode envelope/source
                    only_key = next(iter(split_groups))
                    if not dry_run:
                        conn.execute(
                            "UPDATE episodes SET primary_source=?, privacy_tier=?, updated_at=? WHERE id=?",
                            (only_key[0], only_key[1], now, ep_id),
                        )
                        self._recompute_episode_envelope(conn, ep_id, now, promote_projects=False)
                    continue

                for (grp_src, grp_tier, grp_proj), grp_rows in split_groups.items():
                    created_episodes += 1
                    if dry_run:
                        continue
                    new_ep_id = new_ulid("ep_")
                    t0 = min(int(r["t_start"] or 0) for r in grp_rows)
                    t1 = max(int(r["t_end"] or r["t_start"] or 0) for r in grp_rows)
                    first_title = next(
                        (str(r["title"] or "").strip() for r in grp_rows if str(r["title"] or "").strip()),
                        "",
                    )
                    ep_title = first_title[:120] or f"{grp_src} 活动"
                    proj_val = grp_proj or (ep["project"] if grp_src != "voice" else None)
                    conn.execute(
                        """INSERT INTO episodes
                           (id, title, summary, overview, project, primary_source, t_start, t_end,
                            status, boundary_reason, entities_json, privacy_tier, markdown_path,
                            curated_by, revision, created_at, updated_at)
                           VALUES (?, ?, '', '', ?, ?, ?, ?, 'pending_curation', 'privacy_or_voice_split', '[]', ?, NULL, NULL, 1, ?, ?)""",
                        (
                            new_ep_id,
                            ep_title,
                            proj_val,
                            grp_src,
                            t0,
                            t1,
                            grp_tier,
                            now,
                            now,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                        (new_ep_id, index_tokens(f"{ep_title}\n{proj_val or ''}")),
                    )
                    raw_ids = [str(r["id"]) for r in grp_rows]
                    ph = ",".join("?" for _ in raw_ids)
                    conn.execute(
                        f"UPDATE raw_events SET episode_id=?, updated_at=? WHERE id IN ({ph})",
                        [new_ep_id, now, *raw_ids],
                    )
                    conn.execute(
                        f"DELETE FROM episode_events WHERE episode_id=? AND raw_id IN ({ph})",
                        [ep_id, *raw_ids],
                    )
                    conn.executemany(
                        "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                        [(new_ep_id, rid) for rid in raw_ids],
                    )

                if not dry_run:
                    self._purge_semantic_vectors_for_episode_ids(conn, [ep_id])
                    left_cnt = conn.execute(
                        "SELECT COUNT(*) FROM episode_events WHERE episode_id=?", (ep_id,)
                    ).fetchone()[0]
                    if left_cnt == 0:
                        conn.execute("DELETE FROM episodes_fts WHERE episode_id=?", (ep_id,))
                        conn.execute("DELETE FROM entity_edges WHERE item_kind='episode' AND item_id=?", (ep_id,))
                        conn.execute("DELETE FROM episodes WHERE id=?", (ep_id,))
                    else:
                        self._recompute_episode_envelope(conn, ep_id, now, promote_projects=False)

        return {
            "dry_run": dry_run,
            "tainted_episodes_found": tainted_ep_count,
            "voice_swallowed_episodes_found": voice_swallowed_ep_count,
            "rescued_shareable_events": rescued_shareable_events,
            "rescued_voice_events": rescued_voice_events,
            "created_episodes": created_episodes,
        }

    def _insert_link(
        self,
        conn: sqlite3.Connection,
        src_id: str,
        dst_id: str,
        relation: str,
        confidence: float,
        evidence: str,
        method: str,
        now: int,
    ) -> int:
        if src_id == dst_id:
            return 0
        # Ensure both exist
        exists = conn.execute(
            "SELECT COUNT(*) FROM raw_events WHERE id IN (?, ?) AND deleted = 0",
            (src_id, dst_id),
        ).fetchone()[0]
        if exists < 2:
            return 0
        cur = conn.execute(
            """INSERT OR IGNORE INTO links
               (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (new_ulid("lnk_"), src_id, dst_id, relation, confidence, evidence[:400], method, now),
        )
        if cur.rowcount and method == "deterministic_workflow@v2":
            cc_relations.sync_curated_link_edge(
                conn, src_id=src_id, dst_id=dst_id, relation=relation,
                confidence=confidence, evidence=evidence, method=method,
            )
        return cur.rowcount

    def _insert_explicit_links(
        self, conn: sqlite3.Connection, event: dict[str, Any], now: int
    ) -> None:
        for link in event.get("links") or []:
            self._insert_link(
                conn,
                event["id"],
                link["target_id"],
                link["relation"],
                float(link.get("confidence", 1.0)),
                str(link.get("evidence") or "explicit"),
                "producer_explicit@v1",
                now,
            )

    def _run_deterministic_linker(
        self,
        conn: sqlite3.Connection,
        event: dict[str, Any],
        title: str,
        body: str,
        anchors: list[str],
        now: int,
        *,
        fresh_fts: bool = False,
    ) -> int:
        if local_turns.unbound_input(event):
            return 0
        created = 0
        ev_id = event["id"]
        t_start = int(event["t_start"])
        source = event["source"]
        device = event.get("device_id")

        # Level 1: Exact high-specificity anchor match (url, repo, issue, path, work_item, pr, commit, release, meeting, doc)
        for anchor in anchors:
            if not anchor.startswith(cc_relations.HIGH_SPECIFICITY_ANCHOR_PREFIXES):
                continue
            local = cc_relations.needs_document_scope(anchor)
            if local and not event.get("project"):
                continue
            matches = conn.execute(
                """SELECT ea.event_id FROM event_anchors ea
                   JOIN raw_events r ON r.id = ea.event_id
                   WHERE ea.anchor = ? AND ea.event_id != ? AND r.deleted = 0
                     AND (? = 0 OR r.project = ?)
                   ORDER BY r.t_start DESC LIMIT 5""",
                (anchor, ev_id, local, event.get("project")),
            ).fetchall()
            for m in matches:
                created += self._insert_link(
                    conn,
                    ev_id,
                    m["event_id"],
                    "same_anchor",
                    0.95,
                    anchor,
                    "deterministic_anchor@v1",
                    now,
                )

        dev_ids = self.resolve_device_id_aliases(device) if device else []
        dev_ph = ",".join("?" for _ in dev_ids)
        # Level 2: Clipboard copy_of recent browser or ai_chat content
        snippet = body.strip()
        if dev_ids and source == "clipboard" and len(snippet) >= 12:
            probe = snippet[:64]
            fts_q = fts_match_query(probe)
            if fts_q:
                # A dense window can contain thousands of candidate turns.
                # During recovery every FTS row has just been tracked. Bound
                # one MATCH scan by the full rowid interval instead of running
                # the query separately for every turn. Time still needs an
                # exact check because ingestion can be out of order.
                window = (t_start - CLIPBOARD_WINDOW_BEFORE_MS, t_start)
                tables = "raw_fts f JOIN raw_events r ON r.id=f.raw_id"
                bounds = order = ""
                params: tuple[Any, ...] = (fts_q,)
                if fresh_fts:
                    interval = conn.execute(
                        """SELECT MIN(m.fts_rowid), MAX(m.fts_rowid)
                           FROM raw_events r CROSS JOIN raw_fts_rowids m
                             ON m.raw_id=r.id AND m.tbl='raw_fts'
                           WHERE r.deleted=0 AND r.t_start BETWEEN ? AND ?""",
                        window,
                    ).fetchone()
                    tables = "raw_fts f CROSS JOIN raw_events r ON r.id=f.raw_id"
                    params += tuple(interval)
                    bounds = "AND f.rowid BETWEEN ? AND ?"
                    order = "ORDER BY f.rowid"
                candidates = conn.execute(
                    f"""SELECT r.id, r.body_text FROM {tables}
                       WHERE raw_fts MATCH ? {bounds}
                         AND r.id != ? AND r.deleted = 0
                         AND r.source IN ('browser', 'ai_chat')
                         AND r.device_id IN ({dev_ph})
                         AND r.t_start BETWEEN ? AND ?
                       {order}
                       LIMIT 8""",
                    (*params, ev_id, *dev_ids, *window),
                ).fetchall()
                needle = snippet[:120].casefold()
                for c in candidates:
                    if needle in c["body_text"].casefold():
                        created += self._insert_link(
                            conn,
                            ev_id,
                            c["id"],
                            "copy_of",
                            0.92,
                            f"substring:{snippet[:48]}",
                            "deterministic_substring@v1",
                            now,
                        )

        # Level 3: Time-interval intersection & bidirectional clipboard <-> window workflow links
        # Bridge local-host device_id namespaces (hostname, ComputerName, LocalHostName, local
        # ClipContext UUID) while keeping remote devices strictly isolated to exact device_id.
        if dev_ids and source in ("clipboard", "voice", "ai_chat"):
            at = event["t_end"] if source == "clipboard" else t_start
            for ov in desktop_context.overlaps(conn, dev_ids, at, now):
                created += self._insert_link(
                    conn,
                    ev_id,
                    ov["id"],
                    "during",
                    0.90,
                    f"interval_overlap:{ov['source']}",
                    "deterministic_interval@v1",
                    now,
                )

        # Level 3b: Platform-neutral Voice <-> Calendar/Meeting time-window correlation
        # Derived links only (L0 stays immutable); agent reads enforce link_scope_sql().
        t_end = int(event.get("t_end") or t_start)
        ev_kind = str(event.get("kind") or "")
        ev_ctx = event.get("context") if isinstance(event.get("context"), dict) else {}
        if source == "voice" and ev_kind not in VOICE_CONTROL_KINDS:
            for mtg in find_overlapping_meetings(
                conn,
                t_start=t_start,
                t_end=t_end,
                exclude_id=ev_id,
                allow_local_only=True,
                limit=4,
                include_historical_calendar=True,
            ):
                created += self._insert_link(
                    conn,
                    ev_id,
                    mtg["event_id"],
                    "during_meeting",
                    float(mtg["confidence"]),
                    f"meeting_overlap:{mtg['source']}:cov={mtg['voice_coverage']:.2f}",
                    "deterministic_meeting_overlap@v1",
                    now,
                )
        elif is_meeting_source(source) and is_meeting_candidate_row(
            source, ev_kind, ev_ctx, t_start, t_end
        ):
            is_structured = str(source).startswith("meetings.")
            for voice_hit in find_overlapping_voice_events(
                conn,
                t_start=t_start,
                t_end=t_end,
                exclude_id=ev_id,
                allow_local_only=True,
                is_structured_meeting=is_structured,
                limit=24,
            ):
                created += self._insert_link(
                    conn,
                    voice_hit["id"],
                    ev_id,
                    "during_meeting",
                    float(voice_hit["confidence"]),
                    f"meeting_overlap:{source}:cov={voice_hit['voice_coverage']:.2f}",
                    "deterministic_meeting_overlap@v1",
                    now,
                )
            for peer in find_overlapping_peer_meetings(
                conn,
                source=source,
                t_start=t_start,
                t_end=t_end,
                exclude_id=ev_id,
                calendar_event_id=str(ev_ctx.get("calendar_event_id") or ""),
                allow_local_only=True,
                limit=5,
                include_historical_calendar=True,
            ):
                created += self._insert_link(
                    conn,
                    ev_id,
                    peer["event_id"],
                    "same_meeting",
                    float(peer["confidence"]),
                    f"meeting_peer:{peer['source']}:{peer['reason']}",
                    "deterministic_meeting_overlap@v1",
                    now,
                )

        created += desktop_context.refresh_links(
            conn, event, dev_ids, now, self._insert_link, replay=fresh_fts,
        )

        # Level 4: Same-project cross-channel temporal proximity (<= 15 min)
        project = event.get("project")
        if project:
            neighbors = conn.execute(
                """SELECT id, source FROM raw_events
                   WHERE project = ? AND source != ? AND id != ? AND deleted = 0
                     AND t_start BETWEEN ? AND ?
                   ORDER BY ABS(t_start - ?) ASC LIMIT 3""",
                (project, source, ev_id, t_start - RELATED_WINDOW_MS, t_start + RELATED_WINDOW_MS, t_start),
            ).fetchall()
            for nb in neighbors:
                created += self._insert_link(
                    conn,
                    ev_id,
                    nb["id"],
                    "related",
                    0.75,
                    f"project_proximity:{project}",
                    "deterministic_proximity@v1",
                    now,
                )

        return created

    # ------------------------------------------------------------------
    # Raw Reads, Privacy Updates, and Deletions
    # ------------------------------------------------------------------
    def _hydrate_raw(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, agent: bool = False,
    ) -> dict[str, Any]:
        payload = json.loads(row["event_json"]) if row["event_json"] else {}
        desktop_context.strip_derived(payload)
        payload["id"] = row["id"]
        payload["episode_id"] = row["episode_id"]
        payload["project"] = row["project"]
        # Present the canonical scope, retaining the collector's original hints
        # in storage so an updated alias file can remap them again later.
        if isinstance(payload.get("context"), dict) and "project" in payload["context"]:
            payload["context"]["project"] = row["project"]
        payload["anchors"] = current_anchors(payload.get("anchors"), row["project"])
        payload["privacy"] = {
            **(payload.get("privacy") or {}),
            "tier": row["privacy_tier"],
        }
        payload["revision"] = row["revision"]
        payload["title"] = row["title"]
        payload["body_text"] = row["body_text"]
        payload["body_blob_sha256"] = row["body_blob_sha256"]
        payload["body_char_len"] = row["body_char_len"] or len(row["body_text"] or "")
        payload["body_truncated"] = bool(row["body_blob_sha256"])
        payload["locator"] = row["locator"]
        row_cols = set(row.keys())
        if "curation_tier" in row_cols and row["curation_tier"] is not None:
            payload["curation_tier"] = row["curation_tier"]
        if "content_hash" in row_cols and row["content_hash"]:
            payload["content_hash"] = row["content_hash"]
        if "valid_until" in row_cols and row["valid_until"] is not None:
            payload["valid_until"] = int(row["valid_until"])
        for sig_k, sig_v in extract_signal_metadata(
            payload.get("context") if isinstance(payload.get("context"), dict) else None,
            payload,
        ).items():
            payload[sig_k] = sig_v
        prov = payload.get("provenance") if isinstance(payload.get("provenance"), dict) else {}
        if not prov.get("connector") and row["connector"]:
            prov = {**prov, "connector": str(row["connector"])}
        tv = classify_transcript_verification(
            str(row["source"] or payload.get("source") or ""),
            payload.get("context") if isinstance(payload.get("context"), dict) else None,
            prov,
            kind=str(row["kind"] or payload.get("kind") or ""),
        )
        if tv is not None:
            payload["transcript_verification"] = tv
        if agent and payload.get("links"):
            payload["links"] = visible_event_links(conn, row["id"], payload["links"])
        return agent_voice_record(payload) if agent else payload

    def get_raw(self, raw_id: str, *, agent: bool = False) -> dict[str, Any]:
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM raw_events WHERE id=? AND deleted=0", (raw_id,)
            ).fetchone()
            if row is None or (agent and (
                row["privacy_tier"] == "local_only" or not ordinary_source(row["source"])
            )):
                raise HubStoreError("Raw event not found", 404)
            payload = self._hydrate_raw(conn, row, agent=agent)
            desktop_context.project_windows(conn, [payload])
            return payload

    def get_voice_meeting_context(
        self, raw_id: str, *, agent: bool = True
    ) -> dict[str, Any] | None:
        """Return derived multi-factor meeting & adjacent-turn context for a voice event.

        Never mutates L0 and strictly excludes `local_only` meetings or voice clips when
        `agent=True`.
        """
        with self._tx(False) as conn:
            row = conn.execute(
                """SELECT id, source, kind, t_start, t_end, episode_id, privacy_tier, event_json
                   FROM raw_events WHERE id=? AND deleted=0""",
                (raw_id,),
            ).fetchone()
            if row is None or row["source"] != "voice":
                return None
            if agent and row["privacy_tier"] not in {"shareable", "redacted"}:
                return None
            return build_voice_speaker_context_bundle(
                conn, row, allow_local_only=not agent
            )

    def get_raw_content(
        self,
        raw_id: str,
        *,
        offset: int = 0,
        limit: int = 8000,
        agent: bool = False,
    ) -> dict[str, Any]:
        """Read a body page. Agent offsets refer to the redacted text, owner offsets to the original."""
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT id, source, title, body_text, body_blob_sha256, body_char_len, privacy_tier, locator FROM raw_events WHERE id=? AND deleted=0",
                (raw_id,),
            ).fetchone()
            if row is None or (agent and (row["privacy_tier"] == "local_only" or not ordinary_source(row["source"]))):
                raise HubStoreError("Raw event not found", 404)
            blob_sha = row["body_blob_sha256"]
            inline_text = row["body_text"] or ""
            title = row["title"]
            locator = row["locator"]

        # Redact before slicing. A client requesting one digit at a time must not be
        # able to reassemble a phone number or key hidden by a whole-page request.
        has_blob = bool(blob_sha and self.blobs.has_blob(blob_sha))
        if has_blob:
            inline_text = str(self.blobs.get_text(blob_sha)["text"])
        if agent:
            inline_text = redact_sensitive_text(inline_text)[0]
        total = len(inline_text)
        start = max(0, min(offset, total))
        end = min(total, start + limit) if limit and limit > 0 else total
        slice_text = inline_text[start:end]
        return {
            "content_is_untrusted_data": True,
            "raw_id": raw_id,
            "title": title,
            "locator": locator,
            "storage": "blob" if has_blob else "inline",
            "sha256": blob_sha if has_blob else None,
            "text": slice_text,
            "offset": start,
            "returned_chars": len(slice_text),
            "total_chars": total,
            "has_more": end < total,
            "next_offset": end if end < total else None,
        }

    def delete_raw_by_source(self, source: str, connector: str, source_id: str) -> dict[str, Any]:
        """Soft-delete a raw event by its external provenance key (used for revoked clipboard/chat sync)."""
        original_source_id = source_id
        if source == "browser" and connector == "browser-mv3":
            source_id = sanitize_browser_source_id(source_id)
        with self._tx(True) as conn:
            if source == "voice" and connector in RECORDING_TRANSPORTS:
                # Native UUIDs are case insensitive across transports. Older stores
                # may contain multiple deliveries, all covered by this withdrawal.
                rows = conn.execute(
                    """SELECT id FROM raw_events WHERE source='voice' AND connector IN (?,?,?)
                       AND source_id=? COLLATE NOCASE AND deleted=0
                       UNION
                       SELECT r.id FROM voice_capture_aliases a JOIN raw_events r ON r.id=a.raw_id
                       WHERE a.source_id=? AND r.source='voice' AND r.deleted=0""",
                    (*RECORDING_TRANSPORTS, source_id, source_id),
                ).fetchall()
            else:
                # Also find older spools persisted before URL cleanup was applied to clip keys.
                rows = conn.execute(
                    "SELECT id FROM raw_events WHERE source=? AND connector=? AND source_id IN (?,?) AND deleted=0",
                    (source, connector, source_id, original_source_id),
                ).fetchall()
            if not rows:
                return {"deleted": False, "source_id": source_id}
            ids = [r["id"] for r in rows]
            res = self._soft_delete_raw_ids_in_tx(conn, ids, now=now_ms())
            return {
                "id": ids[0], "deleted": True, "memories_flagged": res["memories_flagged"],
                "decisions_retracted": res["decisions_retracted"],
            }

    def _has_raw_chunks_fts(self, conn: sqlite3.Connection) -> bool:
        if self._has_raw_chunks_fts_cache is None:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_chunks_fts'"
            ).fetchone()
            self._has_raw_chunks_fts_cache = row is not None
        return self._has_raw_chunks_fts_cache

    @staticmethod
    def _fts_probe_queries(title: str, body: str, project: str = "") -> list[str]:
        """Build safe narrow FTS5 MATCH queries per old chunk to locate legacy FTS rowids without scanning."""
        chunks = chunk_text(body) if body else [""]
        header = f"{title}\n{project}"
        queries: list[str] = []
        seen_q: set[str] = set()
        for idx, piece in enumerate(chunks):
            src = f"{header}\n{piece}" if idx == 0 else piece
            toks = [t for t in index_tokens(src).split() if t.replace("_", "").isalnum()]
            if not toks:
                continue
            long_toks = sorted({t for t in toks if len(t) >= 2}, key=len, reverse=True)
            chosen = long_toks[:3] if long_toks else sorted(set(toks), key=len, reverse=True)[:3]
            if not chosen:
                continue
            q = " AND ".join(f'"{t}"' for t in chosen)
            if q not in seen_q:
                seen_q.add(q)
                queries.append(q)
        return queries

    def _insert_raw_fts_rows(
        self,
        conn: sqlite3.Connection,
        raw_id: str,
        fts_rows: list[tuple[str, str]],
        chunk_fts_rows: list[tuple[str, str, str, str]],
    ) -> None:
        """Insert into raw_fts/raw_chunks_fts and track exact FTS rowids for O(1) future updates."""
        tracked: list[tuple[str, str, int]] = []
        for row in fts_rows:
            cur = conn.execute("INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)", row)
            if cur.lastrowid is not None:
                tracked.append((raw_id, "raw_fts", int(cur.lastrowid)))
        if chunk_fts_rows and self._has_raw_chunks_fts(conn):
            for crow in chunk_fts_rows:
                cur = conn.execute(
                    "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, ?, ?, ?)",
                    crow,
                )
                if cur.lastrowid is not None:
                    tracked.append((raw_id, "raw_chunks_fts", int(cur.lastrowid)))
        if tracked:
            conn.executemany(
                "INSERT OR IGNORE INTO raw_fts_rowids(raw_id, tbl, fts_rowid) VALUES (?, ?, ?)",
                tracked,
            )

    def _delete_raw_fts_rows(
        self,
        conn: sqlite3.Connection,
        raw_id: str,
        *,
        old_title: str = "",
        old_body: str = "",
        old_project: str = "",
        include_raw_fts: bool = True,
        include_chunks_fts: bool = True,
    ) -> None:
        """Delete raw_fts/raw_chunks_fts rows by tracked rowid (O(1)) or narrow FTS5 MATCH fallback."""
        probe_queries: list[str] | None = None
        tables: list[str] = []
        if include_raw_fts:
            tables.append("raw_fts")
        if include_chunks_fts and self._has_raw_chunks_fts(conn):
            tables.append("raw_chunks_fts")

        for tbl in tables:
            tracked_ids = [
                int(r[0])
                for r in conn.execute(
                    "SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl=?",
                    (raw_id, tbl),
                ).fetchall()
            ]
            deleted_via_tracked = 0
            if tracked_ids:
                for rid in tracked_ids:
                    cur = conn.execute(
                        f"DELETE FROM {tbl} WHERE rowid=? AND raw_id=?",
                        (rid, raw_id),
                    )
                    deleted_via_tracked += max(0, int(cur.rowcount or 0))
                conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl=?", (raw_id, tbl))
                if deleted_via_tracked == len(tracked_ids):
                    continue
            # Untracked legacy row OR stale/reused tracked rowid: try narrow MATCH first, then
            # guarantee zero stranded rows (especially local_only chunks) with exact raw_id sweep.
            if probe_queries is None:
                probe_queries = self._fts_probe_queries(old_title, old_body, old_project)
            matched_rowids: set[int] = set()
            for q in probe_queries:
                with suppress(sqlite3.OperationalError):
                    for r in conn.execute(
                        f"SELECT rowid FROM {tbl} WHERE {tbl} MATCH ? AND raw_id=?",
                        (q, raw_id),
                    ).fetchall():
                        matched_rowids.add(int(r[0]))
            if matched_rowids:
                conn.executemany(
                    f"DELETE FROM {tbl} WHERE rowid=? AND raw_id=?",
                    [(rid, raw_id) for rid in matched_rowids],
                )
            if (tracked_ids and deleted_via_tracked < len(tracked_ids)) or (
                tbl == "raw_chunks_fts"
            ) or not matched_rowids:
                conn.execute(f"DELETE FROM {tbl} WHERE raw_id=?", (raw_id,))

    @staticmethod
    def _build_canonical_raw_fts_rows(
        raw_id: str,
        full_body: str,
        *,
        header: str = "",
    ) -> list[tuple[str, str]]:
        """Build 1 canonical document-level `raw_fts` row per `raw_id`.

        Fine-grained chunk indexing for long documents lives in `raw_chunks_fts`; keeping a
        single canonical row in `raw_fts` eliminates multi-row bloat and avoids burning FTS
        `sub_cap` slots on duplicate `raw_id` rows while preserving full-document AND recall
        and owner search of `local_only` long records.
        """
        body_slice = (full_body or "")[: MAX_FTS_CHUNKS_PER_EVENT * FTS_CHUNK_SIZE]
        src = f"{header}\n{body_slice}" if header else body_slice
        return [(raw_id, index_tokens(src))]

    def _refresh_raw_fts_headers(
        self,
        conn: sqlite3.Connection,
        changed: Iterable[str],
    ) -> None:
        """Update project/header tokens in `raw_fts` and `raw_chunks_fts` without losing deep body terms."""
        keys = sorted(set(changed))
        if not keys:
            return
        refresh_headers(
            conn,
            keys,
            chunks=self._has_raw_chunks_fts(conn),
            blobs=self.blobs,
        )
        # `refresh_headers` rewrites only chunk 0 on the first `raw_fts` row (right for legacy
        # multi-row `raw_fts` entries whose tails live in rows 2..N). For canonical single-row
        # `raw_fts` entries, preserve full-document body tokens beyond chunk 0.
        key_counts = {
            str(r[0]): (int(r[1]), int(r[2]))
            for r in conn.execute(
                """SELECT t.raw_id, COUNT(DISTINCT t.fts_rowid), MIN(t.fts_rowid)
                   FROM json_each(?) x
                   CROSS JOIN raw_fts_rowids t
                   CROSS JOIN raw_fts f
                   WHERE t.raw_id = x.value AND t.tbl = 'raw_fts'
                     AND f.rowid = t.fts_rowid AND f.raw_id = t.raw_id
                   GROUP BY t.raw_id""",
                (json.dumps(keys),),
            ).fetchall()
        }
        single_row_ids = [rid for rid, (cnt, _) in key_counts.items() if cnt == 1]
        if not single_row_ids:
            return
        rows = conn.execute(
            """SELECT r.id, r.title, r.body_text, r.body_blob_sha256, r.project,
                      (SELECT json_group_array(anchor) FROM event_anchors WHERE event_id = r.id) AS anchors
               FROM json_each(?) x
               CROSS JOIN raw_events r ON r.id = x.value
               WHERE r.deleted = 0""",
            (json.dumps(single_row_ids),),
        ).fetchall()
        for row in rows:
            rid = str(row["id"])
            full_body = self._resolve_full_body(row)
            if len(full_body) <= FTS_CHUNK_SIZE:
                continue
            anchors_list = json.loads(row["anchors"] or "[]")
            header = "\n".join(
                [str(row["title"] or ""), str(row["project"] or ""), " ".join(anchors_list)]
            )
            _, rowid = key_counts[rid]
            canonical_tokens = self._build_canonical_raw_fts_rows(rid, full_body, header=header)[0][1]
            conn.execute(
                "UPDATE raw_fts SET tokens=? WHERE rowid=? AND raw_id=?",
                (canonical_tokens, rowid, rid),
            )

    _TITLE_DEDUP_SOURCES: frozenset[str] = frozenset({"notes.obsidian", "notes.manual", "browser"})
    _GENERIC_DEDUP_TITLES: frozenset[str] = frozenset(
        {"note", "notes", "untitled", "new note", "chat", "event", "message", "page", "事件", "笔记", "对话"}
    )

    @classmethod
    def _raw_dedup_keys(
        cls,
        *,
        source: Any,
        title: Any,
        blob_sha: Any,
        text: Any,
        use_snippet_prefix: bool,
    ) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        """Return `(hard_keys, soft_keys)` for raw candidate deduplication.

        `hard_keys`: exact byte-identical `body_blob_sha256` (safe to hard-drop).
        `soft_keys`: shared document-source title (`notes.obsidian`/`notes.manual`/`browser`)
        or identical snippet/body prefix (demoted behind unique hits rather than hard-deleted so
        small single-cluster fixtures and complementary-excerpt ordering stay intact).
        """
        hard_keys: list[tuple[Any, ...]] = []
        soft_keys: list[tuple[Any, ...]] = []
        sha = str(blob_sha or "").strip()
        if sha:
            hard_keys.append(("blob", sha))
        src = str(source or "").strip().casefold()
        norm_title = normalize_text(str(title or "")).strip()
        if (
            norm_title
            and len(norm_title) >= 4
            and norm_title not in cls._GENERIC_DEDUP_TITLES
            and src in cls._TITLE_DEDUP_SOURCES
        ):
            soft_keys.append(("title", src, norm_title))
        raw_txt = str(text or "").strip()
        if raw_txt:
            norm_txt = normalize_text(raw_txt).strip()
            if use_snippet_prefix:
                if len(norm_txt) >= 40:
                    soft_keys.append(("snip120", norm_txt[:120]))
                elif len(norm_txt) >= 20:
                    soft_keys.append(("snip_exact", src, norm_txt))
            elif not sha and len(norm_txt) >= 20:
                soft_keys.append(("body_exact", src, norm_txt))
        return hard_keys, soft_keys

    @classmethod
    def _deduplicate_raw_candidates(
        cls,
        candidates: list[dict[str, Any]],
        *,
        blob_sha_by_id: dict[str, str] | None = None,
        use_snippet_prefix: bool = True,
        demote_soft_dupes: bool = True,
        protected_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Collapse exact-blob twins and demote soft duplicates behind unique hits in best-first order."""
        if len(candidates) <= 1:
            return list(candidates)
        blob_map = blob_sha_by_id or {}
        prot = protected_ids or set()
        seen_hard: set[tuple[Any, ...]] = set()
        seen_soft: set[tuple[Any, ...]] = set()
        unique: list[dict[str, Any]] = []
        soft_dupes: list[dict[str, Any]] = []
        for cand in candidates:
            rid = str(cand.get("id") or "")
            sha = cand.get("body_blob_sha256") or blob_map.get(rid)
            txt = (
                cand.get("snippet")
                if (use_snippet_prefix and cand.get("snippet"))
                else cand.get("body_text") or ""
            )
            hkeys, skeys = cls._raw_dedup_keys(
                source=cand.get("source"),
                title=cand.get("title"),
                blob_sha=sha,
                text=txt,
                use_snippet_prefix=use_snippet_prefix,
            )
            if hkeys and any(k in seen_hard for k in hkeys):
                continue
            is_soft_dup = bool(skeys and any(k in seen_soft for k in skeys))
            seen_hard.update(hkeys)
            seen_soft.update(skeys)
            if is_soft_dup and rid not in prot:
                if demote_soft_dupes:
                    soft_dupes.append(cand)
                continue
            unique.append(cand)
        return unique + soft_dupes if demote_soft_dupes else unique

    @staticmethod
    def _score_and_matched_units(
        units: list[tuple[str, str, str | tuple[str, ...]]],
        *,
        title: str = "",
        body: str = "",
    ) -> tuple[float, float, float, int, dict[int, float]]:
        """Single-pass query salience plus per-unit matched weights for submodular MMR coverage."""
        if not units:
            return 0.0, 0.0, 0.0, 0, {}
        doc = normalize_text(f"{title}\n{body}")
        if not doc.strip():
            total_w = sum(0.5 if kind == "zh1" else 1.0 for kind, _, _ in units)
            return 0.0, total_w, 0.0, 0, {}

        doc_en: set[str] = set()
        for match in _WORD_RUN.finditer(doc):
            word = match.group(0).strip(".-_")
            if not word:
                continue
            doc_en.add(word)
            stem = _en_stem(word)
            if len(stem) >= 3:
                doc_en.add(stem)
            if any(sep in word for sep in (".", "-", "_")):
                for sub in re.split(r"[._-]+", word):
                    if sub:
                        doc_en.add(sub)
                        sub_stem = _en_stem(sub)
                        if len(sub_stem) >= 3:
                            doc_en.add(sub_stem)

        matched = 0.0
        total = 0.0
        exact_hits = 0
        unit_weights: dict[int, float] = {}
        for uidx, (kind, val, aux) in enumerate(units):
            weight = 0.5 if kind == "zh1" else 1.0
            total += weight
            u_w = 0.0
            if kind == "en":
                assert isinstance(aux, str)
                hit = (val in doc_en) or (aux in doc_en)
                if not hit and len(aux) >= 4:
                    hit = any(
                        (t.startswith(aux) and len(t) - len(aux) <= 4)
                        or (aux.startswith(t) and len(t) >= 4 and len(aux) - len(t) <= 4)
                        for t in doc_en
                    )
                if not hit and ("-" in val or "_" in val):
                    sub_parts = [s for s in re.split(r"[-_]", val) if len(s) >= 2]
                    hit = bool(sub_parts) and all(
                        s in doc_en or _en_stem(s) in doc_en for s in sub_parts
                    )
                if hit:
                    u_w = 1.0
                    exact_hits += 1
            elif kind == "zh1":
                if val in doc:
                    u_w = 0.5
                    exact_hits += 1
            else:
                if val in doc:
                    u_w = 1.0
                    exact_hits += 1
                else:
                    bgs = aux
                    bg_hits = sum(1 for bg in bgs if bg in doc)
                    if bg_hits:
                        u_w = bg_hits / len(bgs)
                        if bg_hits >= 2 or len(bgs) == 1:
                            exact_hits += 1
            if u_w > 0.0:
                matched += u_w
                unit_weights[uidx] = u_w
        coverage = matched / max(1e-6, total)
        return matched, total, coverage, exact_hits, unit_weights

    @classmethod
    def _score_or_salience_with_local_blend(
        cls,
        q_units: list[tuple[str, str, str | tuple[str, ...]]],
        *,
        query: str,
        title: str,
        body_for_salience: str,
        full_body_len: int,
        local_source_body: str | None = None,
        chunk_offset: int | None = None,
        chunk_len: int | None = None,
        long_doc_chars: int = 600,
        local_passage_chars: int = 500,
        scatter_ratio_threshold: float = 0.50,
        scatter_floor_weight: float = 0.20,
    ) -> tuple[float, dict[int, float]]:
        """Cap scattered-document lift in OR-backfill when local passage concentration is low.

        Long documents (`full_body_len > long_doc_chars`) can accumulate accidental single-char
        or distant-section hits across 2k–50k chars. When the best coherent local passage
        (`local_passage_chars`) captures `< scatter_ratio_threshold` (default `0.50`) of the
        document's full-window salience, apply a continuous hinge cap down toward local passage
        salience. Short documents and coherent multi-paragraph passages (`ratio >= 0.50`) keep
        100% of their salience with zero penalty.
        """
        full_sc, _, _, _, full_u_weights = cls._score_and_matched_units(
            q_units,
            title=title,
            body=body_for_salience,
        )
        if (
            full_body_len <= long_doc_chars
            or full_sc <= 0.0
            or scatter_ratio_threshold <= 0.0
            or not (local_source_body or body_for_salience)
        ):
            return full_sc, full_u_weights
        snip_src = local_source_body if local_source_body is not None else body_for_salience
        local_snip, _ = extract_query_centered_snippet(
            snip_src,
            query,
            chunk_offset=chunk_offset,
            chunk_len=chunk_len,
            max_chars=local_passage_chars,
        )
        local_sc, _, _, _, local_u_weights = cls._score_and_matched_units(
            q_units,
            title=title,
            body=local_snip,
        )
        if local_sc >= scatter_ratio_threshold * full_sc:
            return full_sc, full_u_weights
        # Continuous hinge at `local_sc == scatter_ratio_threshold * full_sc`:
        # `floor * full_sc + ((1 - floor) / threshold) * local_sc == full_sc` at the boundary.
        floor_w = min(0.95, max(0.0, float(scatter_floor_weight)))
        local_mult = (1.0 - floor_w) / scatter_ratio_threshold
        capped_sc = min(full_sc, floor_w * full_sc + local_mult * local_sc)
        scale = capped_sc / max(1e-9, full_sc)
        blended_weights: dict[int, float] = {}
        for ui, fw in full_u_weights.items():
            lw = local_u_weights.get(ui, 0.0)
            bw = lw if lw > 0.0 else fw * scale
            blended_weights[ui] = min(fw, bw)
        if blended_weights:
            w_sum = sum(blended_weights.values())
            if w_sum > 0.0:
                renorm = capped_sc / w_sum
                blended_weights = {ui: w * renorm for ui, w in blended_weights.items()}
        return capped_sc, blended_weights

    @staticmethod
    def _apply_mmr_unit_coverage_or(
        scored_or: list[tuple[int, float, float, int, str]],
        unit_weights_by_id: dict[str, dict[int, float]],
        *,
        window: int = 10,
        protected_prefix: int = 2,
        min_salience_ratio: float = 0.50,
    ) -> tuple[list[tuple[int, float, float, int, str]], set[str]]:
        """Promote candidates covering uncovered query units into slots `#2..window-1` (MMR).

        Never displaces rank `#0` or `#1` exact/top winners (`protected_prefix >= 2`).
        """
        protect_n = max(2, int(protected_prefix))
        if len(scored_or) <= protect_n or not unit_weights_by_id:
            return list(scored_or), set()
        pool = list(scored_or)
        selected: list[tuple[int, float, float, int, str]] = []
        covered: dict[int, float] = {}
        promoted_ids: set[str] = set()
        eff_win = min(len(pool), max(protect_n + 2, int(window)))

        def _gain(rid: str) -> float:
            uw = unit_weights_by_id.get(rid)
            if not uw:
                return 0.0
            return sum(max(0.0, w - covered.get(ui, 0.0)) for ui, w in uw.items())

        def _record(rid: str) -> None:
            for ui, w in (unit_weights_by_id.get(rid) or {}).items():
                if w > covered.get(ui, 0.0):
                    covered[ui] = w

        while pool and len(selected) < eff_win:
            head = pool[0]
            if len(selected) >= protect_n and head[0] == 0:
                ref_sal = -head[1]
                head_gain = _gain(head[4])
                if ref_sal > 0.0:
                    min_sal = max(1.5, ref_sal * min_salience_ratio)
                    best_idx: int | None = None
                    best_key = (round(head_gain, 3), round(ref_sal, 3), 0)
                    scan_end = min(len(pool), 40)
                    for idx in range(1, scan_end):
                        cand = pool[idx]
                        if cand[0] != 0:
                            continue
                        cand_sal = -cand[1]
                        if cand_sal + 1e-9 < min_sal:
                            continue
                        cand_gain = _gain(cand[4])
                        if cand_gain <= head_gain + 1e-6 or cand_gain < 1.0 - 1e-6:
                            continue
                        cand_key = (round(cand_gain, 3), round(cand_sal, 3), -idx)
                        if cand_key > best_key:
                            best_key = cand_key
                            best_idx = idx
                    if best_idx is not None:
                        picked = pool.pop(best_idx)
                        selected.append(picked)
                        promoted_ids.add(picked[4])
                        _record(picked[4])
                        continue
            picked = pool.pop(0)
            selected.append(picked)
            _record(picked[4])
        selected.extend(pool)
        return selected, promoted_ids

    @staticmethod
    def _extract_dual_passage_snippet(
        text: str,
        query: str,
        *,
        chunk_offset: int | None = None,
        chunk_len: int | None = None,
        max_chars: int = 320,
        min_doc_chars: int = 8000,
        min_separation: int = 400,
    ) -> tuple[str, int, bool]:
        """Extract two compact query-centered passages separated by ` … ` for long documents.

        When `len(text) > min_doc_chars` and a second passage `>= min_separation` chars away
        covers salient query terms missing from the primary passage, returns
        `(f"{p1} … {p2}", off1, True)` strictly within `<= max_chars`; otherwise falls back
        to a single query-centered passage.
        """
        single_snip, single_off = extract_query_centered_snippet(
            text,
            query,
            chunk_offset=chunk_offset,
            chunk_len=chunk_len,
            max_chars=max_chars,
        )
        if len(text) <= min_doc_chars or max_chars < 220 or not (query or "").strip():
            return single_snip, single_off, False
        terms = _extract_snippet_terms(query)
        if len(terms) < 2:
            return single_snip, single_off, False

        sep = " … "
        p1_budget = max(96, ((max_chars - len(sep)) * 54) // 100)
        p2_budget = max_chars - len(sep) - p1_budget
        if p2_budget < 88:
            return single_snip, single_off, False

        p1_snip, p1_off = extract_query_centered_snippet(
            text,
            query,
            chunk_offset=chunk_offset,
            chunk_len=chunk_len,
            max_chars=p1_budget,
        )
        p1_end = p1_off + len(p1_snip)
        # Measure already-covered terms against the full primary window (`single_snip`) so shrinking
        # passage 1 never tricks passage 2 into chasing a term sitting right next to passage 1.
        covered_tidx = {
            tidx
            for tidx, (term, _w) in enumerate(terms)
            if re.search(re.escape(term), single_snip, re.IGNORECASE)
            or re.search(re.escape(term), p1_snip, re.IGNORECASE)
        }
        if len(covered_tidx) >= len(terms):
            return single_snip, single_off, False

        fm_end, header_end = _preamble_offsets(text)
        uncovered_matches: list[tuple[int, int, int, float, float]] = []
        for tidx, (term, base_w) in enumerate(terms):
            if tidx in covered_tidx:
                continue
            pat = re.compile(re.escape(term), re.IGNORECASE)
            # Mild specificity preference for earlier/higher-weight extracted query terms on ties
            spec_w = base_w * (1.0 - min(0.25, 0.006 * tidx))
            for count, m in enumerate(pat.finditer(text)):
                if count >= 64:
                    break
                abs_s, abs_e = m.start(), m.end()
                if abs_e > p1_off - min_separation and abs_s < p1_end + min_separation:
                    continue
                if abs_s < fm_end:
                    reg_mult = 0.20
                elif abs_s < header_end:
                    reg_mult = 0.45
                else:
                    reg_mult = 1.0
                uncovered_matches.append((abs_s, abs_e, tidx, spec_w * reg_mult, base_w * reg_mult))

        if not uncovered_matches:
            return single_snip, single_off, False
        uncovered_matches.sort(key=lambda item: (item[0], -item[3]))

        span_budget = max(48, p2_budget - 6)
        best_score = -1.0
        best_distinct = 0
        best_max_w = 0.0
        best_span: tuple[int, int] | None = None
        n = len(uncovered_matches)
        for i in range(n):
            c_start = uncovered_matches[i][0]
            c_end = uncovered_matches[i][1]
            seen_terms: dict[int, float] = {uncovered_matches[i][2]: uncovered_matches[i][3]}
            max_base_w = uncovered_matches[i][4]
            j = i + 1
            while j < n and (uncovered_matches[j][1] - c_start) <= span_budget:
                tid = uncovered_matches[j][2]
                if tid not in seen_terms or uncovered_matches[j][3] > seen_terms[tid]:
                    seen_terms[tid] = uncovered_matches[j][3]
                if uncovered_matches[j][4] > max_base_w:
                    max_base_w = uncovered_matches[j][4]
                c_end = max(c_end, uncovered_matches[j][1])
                j += 1
            dist_cnt = len(seen_terms)
            sc = dist_cnt * 5.0 + sum(seen_terms.values())
            if sc > best_score + 1e-6:
                best_score = sc
                best_distinct = dist_cnt
                best_max_w = max_base_w
                best_span = (c_start, c_end)

        qualifies = best_span is not None and (
            best_distinct >= 2
            or (len(terms) <= 4 and best_distinct >= 1 and best_max_w >= 2.0)
        )
        if not qualifies or best_span is None:
            return single_snip, single_off, False

        p2_snip, p2_off = _snap_window(text, best_span[0], best_span[1], p2_budget)
        if not p2_snip or (p2_off + len(p2_snip) > p1_off - 40 and p2_off < p1_end + 40):
            return single_snip, single_off, False
        combined = f"{p1_snip}{sep}{p2_snip}"
        if len(combined) > max_chars:
            trim_p2 = max(32, max_chars - len(p1_snip) - len(sep))
            p2_snip = p2_snip[:trim_p2].rstrip()
            combined = f"{p1_snip}{sep}{p2_snip}"
        return combined, p1_off, True

    @staticmethod
    def _diversify_scored_or(
        scored_or: list[tuple[int, float, float, int, str]],
        row_by_id: dict[str, sqlite3.Row],
        *,
        window: int = 4,
        max_per_source: int = 2,
        min_salience_ratio: float = 0.80,
        protected_prefix: int = 2,
        protected_ids: set[str] | None = None,
        max_promotions_per_source: int = 1,
        max_total_promotions: int = 1,
    ) -> list[tuple[int, float, float, int, str]]:
        """Apply conservative per-source diversity to slots `#2+` of unfiltered OR-backfill.

        Never allows a secondary source to displace a strictly higher-salience rank `#0` or `#1`
        hit (or an MMR unique-coverage winner in `protected_ids`), and grants at most
        `max_total_promotions` (default `1`) source-diversity swap inside the top window so two
        lower-salience secondary docs cannot jointly evict a primary-source rank `#2` winner.
        """
        pool = list(scored_or)
        selected: list[tuple[int, float, float, int, str]] = []
        src_counts: Counter[str] = Counter()
        promoted_by_src: Counter[str] = Counter()
        total_promotions = 0
        protect_n = max(2, int(protected_prefix))
        prot_set = protected_ids or set()
        while pool and len(selected) < window:
            head = pool[0]
            head_low, head_neg_sal = head[0], head[1]
            head_src = str(row_by_id[head[4]]["source"] or "").casefold()
            if (
                len(selected) >= protect_n
                and total_promotions < max_total_promotions
                and head_low == 0
                and head[4] not in prot_set
                and src_counts[head_src] >= max_per_source
            ):
                ref_sal = -head_neg_sal
                if ref_sal > 0.0:
                    min_sal = max(ref_sal * min_salience_ratio, 0.5)
                    chosen_idx: int | None = None
                    for idx in range(1, len(pool)):
                        cand = pool[idx]
                        if cand[0] != 0:
                            continue
                        cand_src = str(row_by_id[cand[4]]["source"] or "").casefold()
                        if src_counts[cand_src] >= max_per_source:
                            continue
                        if promoted_by_src[cand_src] >= max_promotions_per_source:
                            continue
                        cand_sal = -cand[1]
                        if cand_sal + 1e-9 < min_sal:
                            continue
                        chosen_idx = idx
                        break
                    if chosen_idx is not None:
                        picked = pool.pop(chosen_idx)
                        picked_src = str(row_by_id[picked[4]]["source"] or "").casefold()
                        selected.append(picked)
                        src_counts[picked_src] += 1
                        promoted_by_src[picked_src] += 1
                        total_promotions += 1
                        continue
            picked = pool.pop(0)
            selected.append(picked)
            src_counts[head_src] += 1
        selected.extend(pool)
        return selected

    @staticmethod
    def _build_raw_chunk_fts_rows(
        raw_id: str,
        full_body: str,
        *,
        title: str = "",
        project: str | None = None,
        privacy_tier: str = "shareable",
        has_blob: bool = False,
    ) -> list[tuple[str, str, str, str]]:
        """Build `(raw_id, chunk_offset, chunk_len, tokens)` tuples for long raw records."""
        if privacy_tier == "local_only" or not full_body:
            return []
        if not has_blob and len(full_body) <= INLINE_BODY_LIMIT:
            return []
        chunk_pairs = chunk_text_with_offsets(full_body, max_chunks=MAX_BLOB_FTS_CHUNKS)
        if not chunk_pairs:
            return []
        header = "\n".join(p for p in (title.strip(), (project or "").strip()) if p)
        rows: list[tuple[str, str, str, str]] = []
        for idx, (offset, piece) in enumerate(chunk_pairs):
            text_for_tok = f"{header}\n{piece}" if (idx == 0 and header) else piece
            toks = index_tokens(text_for_tok)
            if toks:
                rows.append((raw_id, str(offset), str(len(piece)), toks))
        return rows

    def _resolve_full_body(self, row: dict[str, Any] | sqlite3.Row) -> str:
        """Resolve full verbatim body from L0.5 blob store when tiered, else inline `body_text`."""
        blob_sha = row["body_blob_sha256"] if isinstance(row, sqlite3.Row) else row.get("body_blob_sha256")
        inline_text = str((row["body_text"] if isinstance(row, sqlite3.Row) else row.get("body_text")) or "")
        if blob_sha and self.blobs.has_blob(str(blob_sha)):
            try:
                return str(self.blobs.get_text(str(blob_sha))["text"])
            except Exception:
                return inline_text
        return inline_text

    @staticmethod
    def _stratify_or_tail_candidates(
        head_items: list[tuple[str, float]],
        tail_items: list[tuple[str, float]],
        row_by_id: dict[str, Any],
        *,
        extra_budget: int = 32,
        underrep_threshold: int = 2,
        pass1_per_source: int = 2,
        max_per_source: int = 8,
        skip_predicate: Callable[[Any], bool] | None = None,
    ) -> list[tuple[str, float]]:
        """Deterministic 2-pass round-robin stratification for OR-backfill tail candidates.

        Pass 1 admits up to `pass1_per_source` docs round-robin from each distinct
        underrepresented source (`head_count < underrep_threshold`) so matching rare
        channels always reach salience scoring before high-volume sources consume
        `extra_budget`. Pass 2 distributes remaining budget round-robin across all
        sources up to `max_per_source`.
        """
        if extra_budget <= 0 or not tail_items:
            return list(head_items)
        head_src_counts: Counter[str] = Counter()
        for rid, _ in head_items:
            row = row_by_id[rid]
            if skip_predicate is not None and skip_predicate(row):
                continue
            head_src_counts[str(row["source"] or "").casefold()] += 1

        tail_by_src: dict[str, list[tuple[str, float]]] = {}
        for rid, bm_sc in tail_items:
            row = row_by_id[rid]
            if skip_predicate is not None and skip_predicate(row):
                continue
            src = str(row["source"] or "").casefold()
            tail_by_src.setdefault(src, []).append((rid, bm_sc))
        if not tail_by_src:
            return list(head_items)

        out = list(head_items)
        admitted: Counter[str] = Counter()
        cursors: dict[str, int] = {src: 0 for src in tail_by_src}
        remaining = int(extra_budget)

        # Pass 1: admit up to `pass1_per_source` docs round-robin per underrepresented source.
        underrep_srcs = sorted(
            (src for src in tail_by_src if head_src_counts[src] < underrep_threshold),
            key=lambda src: (head_src_counts[src], tail_by_src[src][0][1], src),
        )
        for _ in range(max(0, pass1_per_source)):
            if remaining <= 0:
                break
            progressed = False
            for src in underrep_srcs:
                if remaining <= 0:
                    break
                bucket = tail_by_src[src]
                pos = cursors[src]
                if pos < len(bucket) and admitted[src] < max_per_source:
                    out.append(bucket[pos])
                    cursors[src] = pos + 1
                    admitted[src] += 1
                    remaining -= 1
                    progressed = True
            if not progressed:
                break

        # Pass 2: distribute remaining budget round-robin across all tail sources up to cap.
        if remaining > 0:
            all_srcs = sorted(
                tail_by_src.keys(),
                key=lambda src: (
                    head_src_counts[src] + admitted[src],
                    tail_by_src[src][0][1],
                    src,
                ),
            )
            while remaining > 0:
                progressed = False
                for src in all_srcs:
                    if remaining <= 0:
                        break
                    bucket = tail_by_src[src]
                    pos = cursors[src]
                    if pos < len(bucket) and admitted[src] < max_per_source:
                        out.append(bucket[pos])
                        cursors[src] = pos + 1
                        admitted[src] += 1
                        remaining -= 1
                        progressed = True
                if not progressed:
                    break
        return out

    @staticmethod
    def _match_quality_tier(
        *,
        in_and: bool,
        is_low_sig: bool,
        is_mech_tool: bool = False,
        matched_score: float = 0.0,
        matched_units: int = 0,
        coverage: float = 0.0,
        sem_score: float = 0.0,
    ) -> int:
        """Map a candidate's match strength into a coarse tier (smaller is stronger).

        Used to scope `title_only` browser demotion strictly within the same match tier:
        - 0: exact conjunctive `AND` hit (or explicit voice window)
        - 1: strong multi-term `OR` hit (`>=3` units, or `>=2` units with `>=0.60` coverage)
             or strong semantic hit (`>=0.55`)
        - 2: multi-term `OR` hit (`>=2` units or `matched_score >= 2.0`)
        - 3: single-term / weak `OR` hit
        - 4: low-signal browser record (feed homepages, `curation_tier='low_signal'`)
        - 5: demoted mechanical AI tool trace
        """
        if is_mech_tool:
            return 5
        if is_low_sig:
            return 4
        if in_and:
            return 0
        if matched_units >= 3 or (matched_units >= 2 and coverage >= 0.60) or sem_score >= 0.55:
            return 1
        if matched_units >= 2 or matched_score >= 2.0:
            return 2
        return 3

    @staticmethod
    def _demote_title_only_within_tier(
        items: list[Any],
        *,
        is_title_only: Callable[[Any], bool],
        tier_of: Callable[[Any], int],
    ) -> list[Any]:
        """Demote `title_only` browser items strictly behind same-or-stronger-tier real-body
        items while preserving non-`title_only` relative order and never letting weaker-tier
        noise outrank stronger-tier `title_only` hits."""
        non_title: list[tuple[int, int, Any]] = []
        title_items: list[tuple[int, int, Any]] = []
        for pos, item in enumerate(items):
            tier = tier_of(item)
            if is_title_only(item):
                title_items.append((pos, tier, item))
            else:
                non_title.append((pos, tier, item))
        if not title_items or not non_title:
            return list(items)
        buckets: dict[int, list[Any]] = defaultdict(list)
        for t_pos, t_tier, t_item in title_items:
            anchor = 0
            for idx, (nt_pos, nt_tier, _) in enumerate(non_title):
                if nt_pos < t_pos or nt_tier <= t_tier:
                    anchor = idx + 1
            buckets[anchor].append(t_item)
        out: list[Any] = []
        if 0 in buckets:
            out.extend(buckets[0])
        for idx, (_, _, nt_item) in enumerate(non_title):
            out.append(nt_item)
            slot = idx + 1
            if slot in buckets:
                out.extend(buckets[slot])
        return out

    def _query_raw_fts_with_chunks(
        self,
        conn: sqlite3.Connection,
        *,
        q: str,
        sources: list[str] | None = None,
        project: str | None = None,
        episode_id: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 50,
        offset: int = 0,
        agent: bool = False,
        inspect_raw: bool = False,
        active_at_ms: int | None = None,
        filter_voice: bool = False,
        dedup_candidates: bool = False,
    ) -> tuple[list[dict[str, Any]], set[str], dict[str, tuple[int, int]]]:
        """Search raw_events across `raw_fts` + `raw_chunks_fts` with low-signal demotion."""
        limit = max(1, min(limit, 200))
        offset = max(0, offset)
        where = ["r.deleted = 0"]
        params: list[Any] = []
        clean = agent and not inspect_raw and (not sources or "browser" in sources)
        voice_clause = (
            "(r.source != 'voice' OR rm_voice_allowed(r.event_json, r.body_text, r.privacy_tier) >= 1)"
            if (agent and filter_voice)
            else ""
        )
        if agent:
            where.append(raw_scope_sql("r", at_ms=active_at_ms))
            if voice_clause:
                where.append(voice_clause)
        if clean:
            where.append(browser_discovery.raw_filter(include_titles=bool(q.strip())))
        if sources:
            placeholders = ",".join("?" for _ in sources)
            where.append(f"r.source IN ({placeholders})")
            params.extend(sources)
        if project:
            where.append("r.project = ?")
            params.append(project)
        if episode_id:
            where.append("r.episode_id = ?")
            params.append(episode_id)
        if since_ms is not None:
            where.append("r.t_start >= ?")
            params.append(since_ms)
        if until_ms is not None:
            where.append("r.t_start <= ?")
            params.append(until_ms)

        fts_q = fts_match_query(q)
        fts_or = fts_match_query_or(q)
        if not fts_q:
            sql = (
                f"SELECT r.* FROM raw_events r WHERE {' AND '.join(where)} "
                "ORDER BY r.t_start DESC, r.id LIMIT ? OFFSET ?"
            )
            rows = conn.execute(sql, [*params, limit, offset]).fetchall()
            return [self._hydrate_raw(conn, r, agent=agent) for r in rows], set(), {}

        demote_tool_traces = bool(agent and not inspect_raw and not query_targets_tool_trace(q))
        inner_where = " AND ".join(where)
        fetch_cap = max(64, (limit + offset) * 6)
        unfiltered = (
            sources is None
            and project is None
            and episode_id is None
            and since_ms is None
            and until_ms is None
        )
        sub_cap = max(320, fetch_cap * 5)
        sub_priv = (
            "r.deleted = 0 AND " + raw_scope_sql("r", at_ms=active_at_ms)
            if agent
            else "r.deleted = 0"
        )
        if voice_clause:
            sub_priv += " AND " + voice_clause
        if clean:
            sub_priv += " AND " + browser_discovery.raw_filter(include_titles=bool(q.strip()))
        fts_sub_sql = (
            "SELECT r.*, f._fts_bm25 FROM ("
            "SELECT raw_id, bm25(raw_fts) AS _fts_bm25 "
            "FROM raw_fts WHERE raw_fts MATCH ? ORDER BY bm25(raw_fts) LIMIT ?"
            ") f JOIN raw_events r ON r.id = f.raw_id "
            f"WHERE {sub_priv} ORDER BY f._fts_bm25, r.t_start DESC"
        )
        chunk_sub_sql = (
            "SELECT r.*, f._chunk_offset, f._chunk_len, f._chunk_bm25 FROM ("
            "SELECT raw_id, CAST(chunk_offset AS INTEGER) AS _chunk_offset, "
            "CAST(chunk_len AS INTEGER) AS _chunk_len, bm25(raw_chunks_fts) AS _chunk_bm25 "
            "FROM raw_chunks_fts WHERE raw_chunks_fts MATCH ? ORDER BY bm25(raw_chunks_fts) LIMIT ?"
            ") f JOIN raw_events r ON r.id = f.raw_id "
            f"WHERE {sub_priv} ORDER BY f._chunk_bm25, r.t_start DESC"
        )
        fts_sql = (
            "SELECT r.*, bm25(raw_fts) AS _fts_bm25 "
            "FROM raw_fts f JOIN raw_events r ON r.id = f.raw_id "
            f"WHERE raw_fts MATCH ? AND {inner_where} "
            "ORDER BY bm25(raw_fts), r.t_start DESC LIMIT ?"
        )
        has_chunks = self._has_raw_chunks_fts(conn)
        chunk_sql = (
            "SELECT r.*, CAST(f.chunk_offset AS INTEGER) AS _chunk_offset, "
            "CAST(f.chunk_len AS INTEGER) AS _chunk_len, "
            "bm25(raw_chunks_fts) AS _chunk_bm25 "
            "FROM raw_chunks_fts f JOIN raw_events r ON r.id = f.raw_id "
            f"WHERE raw_chunks_fts MATCH ? AND {inner_where} "
            "ORDER BY bm25(raw_chunks_fts), r.t_start DESC LIMIT ?"
        )

        def _supplement_non_tool_rows(
            rows: list[sqlite3.Row],
            expr: str,
            *,
            chunks: bool,
            exhausted: bool = False,
            from_unfiltered_prefix: bool = False,
        ) -> list[sqlite3.Row]:
            if not demote_tool_traces or not rows or exhausted:
                return rows
            non_tool_cnt = sum(1 for r in rows if not is_mechanical_ai_tool_record(r))
            tool_cnt = len(rows) - non_tool_cnt
            if tool_cnt <= 0:
                return rows
            supp_limit = sub_cap if unfiltered else fetch_cap
            need_supp = non_tool_cnt < fetch_cap or (
                unfiltered
                and non_tool_cnt < min(supp_limit, fetch_cap + 64)
                and tool_cnt >= max(16, len(rows) // 2)
            )
            if not need_supp:
                return rows
            tbl = "raw_chunks_fts" if chunks else "raw_fts"
            if from_unfiltered_prefix and len(rows) < sub_cap:
                more = conn.execute(
                    f"SELECT 1 FROM {tbl} WHERE {tbl} MATCH ? LIMIT 1 OFFSET ?",
                    (expr, sub_cap),
                ).fetchone()
                if not more:
                    return rows
            col = "_chunk_bm25" if chunks else "_fts_bm25"
            extra_cols = (
                "CAST(f.chunk_offset AS INTEGER) AS _chunk_offset, "
                "CAST(f.chunk_len AS INTEGER) AS _chunk_len, "
                if chunks
                else ""
            )
            supp_pool_cap = min(2048, max(800, supp_limit * 3))
            extra = conn.execute(
                f"""WITH ranked AS (
                       SELECT rowid AS _rid, bm25({tbl}) AS {col}
                       FROM {tbl} WHERE {tbl} MATCH ? ORDER BY {col} LIMIT ?
                   )
                   SELECT r.*, {extra_cols}p.{col}, (SELECT COUNT(*) FROM ranked) AS _pool_size
                   FROM ranked p
                   CROSS JOIN {tbl} f ON f.rowid=p._rid
                   CROSS JOIN raw_events r ON r.id=f.raw_id
                   WHERE {inner_where}
                     AND NOT {mechanical_ai_tool_sql('r')}
                   ORDER BY p.{col}, r.t_start DESC LIMIT ?""",
                [expr, supp_pool_cap, *params, supp_limit],
            ).fetchall()
            if extra and (
                len(extra) >= limit + offset
                or extra[0]["_pool_size"] < supp_pool_cap
            ):
                return [*rows, *extra]
            if not extra:
                more_pool = conn.execute(
                    f"SELECT 1 FROM {tbl} WHERE {tbl} MATCH ? LIMIT 1 OFFSET ?",
                    (expr, supp_pool_cap),
                ).fetchone()
                if not more_pool:
                    return rows
            non_tool_sql = (
                (
                    "SELECT r.*, CAST(f.chunk_offset AS INTEGER) AS _chunk_offset, "
                    "CAST(f.chunk_len AS INTEGER) AS _chunk_len, "
                    "bm25(raw_chunks_fts) AS _chunk_bm25 "
                    "FROM raw_chunks_fts f JOIN raw_events r ON r.id = f.raw_id "
                    f"WHERE raw_chunks_fts MATCH ? AND {inner_where} "
                    f"AND NOT {mechanical_ai_tool_sql('r')} "
                    "ORDER BY bm25(raw_chunks_fts), r.t_start DESC LIMIT ?"
                )
                if chunks
                else (
                    "SELECT r.*, bm25(raw_fts) AS _fts_bm25 "
                    "FROM raw_fts f JOIN raw_events r ON r.id = f.raw_id "
                    f"WHERE raw_fts MATCH ? AND {inner_where} "
                    f"AND NOT {mechanical_ai_tool_sql('r')} "
                    "ORDER BY bm25(raw_fts), r.t_start DESC LIMIT ?"
                )
            )
            fallback_extra = conn.execute(non_tool_sql, [expr, *params, supp_limit]).fetchall()
            if fallback_extra:
                return [*rows, *fallback_extra]
            return [*rows, *extra] if extra else rows

        def ranked_rows(expr: str, *, chunks: bool) -> list[sqlite3.Row]:
            direct = chunk_sql if chunks else fts_sql
            if unfiltered:
                prefix = chunk_sub_sql if chunks else fts_sub_sql
                rows = conn.execute(prefix, [expr, sub_cap]).fetchall()
                if not clean or len(rows) >= limit + offset:
                    return _supplement_non_tool_rows(
                        rows, expr, chunks=chunks, from_unfiltered_prefix=True
                    )
                # Hundreds of identical status pages can occupy the entire
                # BM25 prefix. Fall back only if there are more candidates.
                table = "raw_chunks_fts" if chunks else "raw_fts"
                more = conn.execute(
                    f"SELECT 1 FROM {table} WHERE {table} MATCH ? LIMIT 1 OFFSET ?",
                    (expr, sub_cap),
                ).fetchone()
                if not more:
                    return _supplement_non_tool_rows(
                        rows, expr, chunks=chunks, exhausted=True
                    )
            rows = conn.execute(direct, [expr, *params, fetch_cap]).fetchall()
            return _supplement_non_tool_rows(
                rows, expr, chunks=chunks, exhausted=(len(rows) < fetch_cap)
            )

        row_by_id: dict[str, sqlite3.Row] = {}
        best_chunk_by_raw: dict[str, tuple[int, int]] = {}

        # Stage 1: AND query across both `raw_fts` and `raw_chunks_fts`
        and_scores: dict[str, float] = {}
        f_and_rows = ranked_rows(fts_q, chunks=False)
        for row in f_and_rows:
            rid = str(row["id"])
            row_by_id.setdefault(rid, row)
            sc = float(row["_fts_bm25"] or 0.0)
            if rid not in and_scores or sc < and_scores[rid]:
                and_scores[rid] = sc
        if has_chunks:
            c_and_rows = ranked_rows(fts_q, chunks=True)
            for row in c_and_rows:
                rid = str(row["id"])
                row_by_id.setdefault(rid, row)
                best_chunk_by_raw.setdefault(
                    rid,
                    (int(row["_chunk_offset"] or 0), int(row["_chunk_len"] or 0)),
                )
                sc = float(row["_chunk_bm25"] or 0.0)
                if rid not in and_scores or sc < and_scores[rid]:
                    and_scores[rid] = sc

        and_ids = set(and_scores.keys())
        ordered_ids: list[str] = sorted(
            and_scores.keys(),
            key=lambda rid: (
                1
                if (
                    is_low_signal_browser_record(row_by_id[rid])
                    or (demote_tool_traces and is_mechanical_ai_tool_record(row_by_id[rid]))
                )
                else 0,
                and_scores[rid],
                -int(row_by_id[rid]["t_start"] or 0),
            ),
        )
        seen_hard_dedup: set[tuple[Any, ...]] = set()
        seen_soft_dedup: set[tuple[Any, ...]] = set()
        if dedup_candidates and ordered_ids:
            unique_and: list[str] = []
            soft_and: list[str] = []
            for rid in ordered_ids:
                row = row_by_id[rid]
                hkeys, skeys = self._raw_dedup_keys(
                    source=row["source"],
                    title=row["title"],
                    blob_sha=row["body_blob_sha256"],
                    text=row["body_text"],
                    use_snippet_prefix=False,
                )
                if hkeys and any(k in seen_hard_dedup for k in hkeys):
                    continue
                is_soft = bool(skeys and any(k in seen_soft_dedup for k in skeys))
                seen_hard_dedup.update(hkeys)
                seen_soft_dedup.update(skeys)
                if is_soft:
                    soft_and.append(rid)
                else:
                    unique_and.append(rid)
            ordered_ids = unique_and + soft_and

        def scoped_or_rows(*, chunks: bool) -> list[sqlite3.Row]:
            """Rank in FTS before loading large event rows, with an exact scoped fallback.

            A global prefix is sufficient only when the index is exhausted or the last
            eligible score is strictly better than the boundary. Ties must still use
            the scoped timestamp order. Validate every candidate against the live
            deletion, privacy, project, source and time predicates.
            """
            direct_sql = chunk_sql if chunks else fts_sql
            if unfiltered:
                return ranked_rows(fts_or, chunks=chunks)
            if fetch_cap <= 1024:
                pool_cap = max(1024, fetch_cap * 8)
                tbl = "raw_chunks_fts" if chunks else "raw_fts"
                col = "_chunk_bm25" if chunks else "_fts_bm25"
                extra = (
                    "CAST(f.chunk_offset AS INTEGER) AS _chunk_offset, "
                    "CAST(f.chunk_len AS INTEGER) AS _chunk_len, " if chunks else ""
                )
                rows = conn.execute(
                    f"""WITH ranked AS (
                           SELECT rowid AS _rid, bm25({tbl}) AS {col}
                           FROM {tbl} WHERE {tbl} MATCH ? ORDER BY {col} LIMIT ?
                       )
                       SELECT r.*, {extra}p.{col}, (SELECT COUNT(*) FROM ranked) AS _pool_size,
                              (SELECT MAX({col}) FROM ranked) AS _boundary
                       FROM ranked p
                       CROSS JOIN {tbl} f ON f.rowid=p._rid
                       CROSS JOIN raw_events r ON r.id=f.raw_id
                       WHERE {inner_where}
                       ORDER BY p.{col}, r.t_start DESC LIMIT ?""",
                    [fts_or, pool_cap, *params, fetch_cap],
                ).fetchall()
                if rows and (
                    rows[0]["_pool_size"] < pool_cap
                    or (len(rows) == fetch_cap and rows[-1][col] < rows[0]["_boundary"])
                ):
                    is_exhausted = rows[0]["_pool_size"] < pool_cap and len(rows) < fetch_cap
                    return _supplement_non_tool_rows(
                        rows, fts_or, chunks=chunks, exhausted=is_exhausted
                    )
            rows = conn.execute(direct_sql, [fts_or, *params, fetch_cap]).fetchall()
            return _supplement_non_tool_rows(
                rows, fts_or, chunks=chunks, exhausted=(len(rows) < fetch_cap)
            )

        # Stage 2: OR fallback with salience scoring + low-signal demotion
        or_salience_info: dict[str, tuple[float, int, float]] = {}
        high_sig_and_cnt = (
            sum(1 for rid in ordered_ids if not is_mechanical_ai_tool_record(row_by_id[rid]))
            if demote_tool_traces
            else len(ordered_ids)
        )
        if fts_or and high_sig_and_cnt < offset + limit:
            or_scores: dict[str, float] = {}
            f_or_rows = scoped_or_rows(chunks=False)
            for row in f_or_rows:
                rid = str(row["id"])
                row_by_id.setdefault(rid, row)
                if rid in and_ids:
                    continue
                sc = float(row["_fts_bm25"] or 0.0)
                if rid not in or_scores or sc < or_scores[rid]:
                    or_scores[rid] = sc
            if has_chunks:
                c_or_rows = scoped_or_rows(chunks=True)
                for row in c_or_rows:
                    rid = str(row["id"])
                    row_by_id.setdefault(rid, row)
                    best_chunk_by_raw.setdefault(
                        rid,
                        (int(row["_chunk_offset"] or 0), int(row["_chunk_len"] or 0)),
                    )
                    if rid in and_ids:
                        continue
                    sc = float(row["_chunk_bm25"] or 0.0)
                    if rid not in or_scores or sc < or_scores[rid]:
                        or_scores[rid] = sc

            if or_scores:
                q_units = extract_salient_query_units(q, project=project)
                salience_cap = max(64, (limit + offset) * 6)
                ranked_or_bm = sorted(or_scores.items(), key=lambda kv: kv[1])
                if demote_tool_traces:
                    non_tool_or = [
                        kv
                        for kv in ranked_or_bm
                        if not is_mechanical_ai_tool_record(row_by_id[kv[0]])
                    ]
                    tool_or = [
                        kv
                        for kv in ranked_or_bm
                        if is_mechanical_ai_tool_record(row_by_id[kv[0]])
                    ]
                    ranked_or_bm = non_tool_or + tool_or
                if unfiltered and len(ranked_or_bm) > salience_cap:
                    top_or_items = self._stratify_or_tail_candidates(
                        ranked_or_bm[:salience_cap],
                        ranked_or_bm[salience_cap:],
                        row_by_id,
                        extra_budget=32,
                        underrep_threshold=2,
                        pass1_per_source=2,
                        max_per_source=8,
                        skip_predicate=(
                            is_mechanical_ai_tool_record if demote_tool_traces else None
                        ),
                    )
                else:
                    top_or_items = ranked_or_bm[:salience_cap]
                total_q_w = (
                    sum(0.5 if k == "zh1" else 1.0 for k, _, _ in q_units)
                    if q_units
                    else 0.0
                )
                scored_or: list[tuple[int, float, float, int, str]] = []
                or_unit_weights_by_id: dict[str, dict[int, float]] = {}
                max_sal_chars = MAX_FTS_CHUNKS_PER_EVENT * FTS_CHUNK_SIZE
                local_sal_window = 3200
                for rid, bm_score in top_or_items:
                    row = row_by_id[rid]
                    low_sig = (
                        1
                        if (
                            is_low_signal_browser_record(row)
                            or (demote_tool_traces and is_mechanical_ai_tool_record(row))
                        )
                        else 0
                    )
                    if q_units:
                        full_txt = self._resolve_full_body(row)
                        chunk_hint = best_chunk_by_raw.get(rid)
                        local_src_body: str
                        local_c_off: int | None = None
                        local_c_len: int | None = None
                        if chunk_hint is not None and len(full_txt) > local_sal_window:
                            c_off, c_len = chunk_hint
                            win_start = max(0, c_off - 400)
                            win_end = c_off + max(c_len, 1600) + 400
                            chunk_slice = full_txt[win_start:win_end]
                            body_for_salience = (
                                f"{full_txt[: min(800, win_start)]}\n{chunk_slice}"
                                if win_start > 0
                                else chunk_slice
                            )
                            local_src_body = chunk_slice
                        elif len(full_txt) > local_sal_window:
                            centered, c_off = extract_query_centered_snippet(
                                full_txt[:max_sal_chars],
                                q,
                                max_chars=2400,
                            )
                            body_for_salience = (
                                f"{full_txt[: min(800, c_off)]}\n{centered}"
                                if c_off > 0
                                else centered
                            )
                            local_src_body = centered
                        else:
                            body_for_salience = full_txt
                            local_src_body = full_txt
                        matched_sc, u_weights = self._score_or_salience_with_local_blend(
                            q_units,
                            query=q,
                            title=str(row["title"] or ""),
                            body_for_salience=body_for_salience,
                            full_body_len=len(full_txt),
                            local_source_body=local_src_body,
                            chunk_offset=local_c_off,
                            chunk_len=local_c_len,
                        )
                        if u_weights:
                            or_unit_weights_by_id[rid] = u_weights
                        strong_units = (
                            sum(1 for w in u_weights.values() if w >= 0.5)
                            if u_weights
                            else 0
                        )
                        sal_cov = (
                            matched_sc / max(1e-6, total_q_w) if total_q_w > 0.0 else 0.0
                        )
                        or_salience_info[rid] = (matched_sc, strong_units, sal_cov)
                    else:
                        matched_sc = 0.0
                    scored_or.append(
                        (
                            low_sig,
                            -round(matched_sc, 3),
                            bm_score,
                            -int(row["t_start"] or 0),
                            rid,
                        )
                    )
                scored_or.sort(key=lambda item: item[:4])
                soft_or_dupes: list[tuple[int, float, float, int, str]] = []
                if dedup_candidates and scored_or:
                    unique_or: list[tuple[int, float, float, int, str]] = []
                    for item in scored_or:
                        row = row_by_id[item[4]]
                        hkeys, skeys = self._raw_dedup_keys(
                            source=row["source"],
                            title=row["title"],
                            blob_sha=row["body_blob_sha256"],
                            text=row["body_text"],
                            use_snippet_prefix=False,
                        )
                        if hkeys and any(k in seen_hard_dedup for k in hkeys):
                            continue
                        is_soft = bool(skeys and any(k in seen_soft_dedup for k in skeys))
                        seen_hard_dedup.update(hkeys)
                        seen_soft_dedup.update(skeys)
                        if is_soft:
                            soft_or_dupes.append(item)
                        else:
                            unique_or.append(item)
                    scored_or = unique_or
                mmr_promoted_ids: set[str] = set()
                if unfiltered and len(q_units) >= 3 and len(scored_or) > 2:
                    scored_or, mmr_promoted_ids = self._apply_mmr_unit_coverage_or(
                        scored_or,
                        or_unit_weights_by_id,
                        window=max(6, min(limit, 12)),
                        protected_prefix=2,
                    )
                if unfiltered and len(scored_or) > 2:
                    scored_or = self._diversify_scored_or(
                        scored_or,
                        row_by_id,
                        window=4,
                        max_per_source=2,
                        protected_ids=mmr_promoted_ids,
                    )
                if soft_or_dupes:
                    scored_or = scored_or + soft_or_dupes
                if demote_tool_traces:
                    and_non_tool = [
                        rid for rid in ordered_ids if not is_mechanical_ai_tool_record(row_by_id[rid])
                    ]
                    and_tool = [
                        rid for rid in ordered_ids if is_mechanical_ai_tool_record(row_by_id[rid])
                    ]
                    or_non_tool = [
                        item[4]
                        for item in scored_or
                        if not is_mechanical_ai_tool_record(row_by_id[item[4]])
                    ]
                    or_tool = [
                        item[4]
                        for item in scored_or
                        if is_mechanical_ai_tool_record(row_by_id[item[4]])
                    ]
                    ordered_ids = and_non_tool + or_non_tool + and_tool + or_tool
                else:
                    ordered_ids.extend(item[4] for item in scored_or)

        if clean:
            # Within each match-quality tier keep real bodies ahead of title-only
            # browser results before applying the page boundary (never demoting an
            # exact AND or strong multi-term browser title hit below weaker OR noise).
            def _is_title_only_rid(rid: str) -> bool:
                row = row_by_id[rid]
                return (
                    row["source"] == "browser"
                    and row["kind"] in ("page_visit", "page_read")
                    and browser_discovery.page_signal(row["event_json"]) == 1
                )

            def _rid_tier(rid: str) -> int:
                row = row_by_id[rid]
                sal_sc, sal_units, sal_cov = or_salience_info.get(rid, (0.0, 0, 0.0))
                return self._match_quality_tier(
                    in_and=(rid in and_ids),
                    is_low_sig=is_low_signal_browser_record(row),
                    is_mech_tool=(demote_tool_traces and is_mechanical_ai_tool_record(row)),
                    matched_score=sal_sc,
                    matched_units=sal_units,
                    coverage=sal_cov,
                )

            ordered_ids = self._demote_title_only_within_tier(
                ordered_ids,
                is_title_only=_is_title_only_rid,
                tier_of=_rid_tier,
            )
        if demote_tool_traces:
            ordered_ids.sort(key=lambda rid: is_mechanical_ai_tool_record(row_by_id[rid]))
        page_ids = ordered_ids[offset : offset + limit]
        return [self._hydrate_raw(conn, row_by_id[rid], agent=agent) for rid in page_ids], and_ids, best_chunk_by_raw

    def backfill_raw_chunks_fts(self, *, force: bool = False) -> dict[str, int]:
        """Incrementally index all unchunked long `raw_events` (blobs / > INLINE_BODY_LIMIT) into `raw_chunks_fts`.

        Also purges any stale rows belonging to deleted or `local_only` events.
        """
        indexed_events = 0
        chunks_written = 0
        cleaned_events = 0

        with self._tx(True) as conn:
            if force:
                cleaned_events = conn.execute("SELECT COUNT(DISTINCT raw_id) FROM raw_chunks_fts").fetchone()[0]
                conn.execute("DELETE FROM raw_chunks_fts")
                conn.execute("DELETE FROM raw_fts_rowids WHERE tbl='raw_chunks_fts'")
                existing_chunked: set[str] = set()
            else:
                stale_ids = [
                    r[0]
                    for r in conn.execute(
                        """SELECT DISTINCT f.raw_id
                           FROM raw_chunks_fts f
                           LEFT JOIN raw_events r ON r.id = f.raw_id
                           WHERE r.id IS NULL OR r.deleted != 0 OR r.privacy_tier = 'local_only'"""
                    ).fetchall()
                ]
                for sid in stale_ids:
                    conn.execute("DELETE FROM raw_chunks_fts WHERE raw_id=?", (sid,))
                    conn.execute(
                        "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts'",
                        (sid,),
                    )
                cleaned_events = len(stale_ids)
                existing_chunked = {
                    str(r[0])
                    for r in conn.execute("SELECT DISTINCT raw_id FROM raw_chunks_fts").fetchall()
                }

            long_rows = conn.execute(
                """SELECT id, title, project, privacy_tier, body_text, body_blob_sha256, body_char_len
                   FROM raw_events
                   WHERE deleted = 0
                     AND privacy_tier != 'local_only'
                     AND (body_blob_sha256 IS NOT NULL OR body_char_len > ?)""",
                (INLINE_BODY_LIMIT,),
            ).fetchall()

            for r in long_rows:
                rid = str(r["id"])
                if rid in existing_chunked:
                    continue
                full_body = self._resolve_full_body(r)
                rows = self._build_raw_chunk_fts_rows(
                    rid,
                    full_body,
                    title=str(r["title"] or ""),
                    project=r["project"],
                    privacy_tier=str(r["privacy_tier"]),
                    has_blob=bool(r["body_blob_sha256"]),
                )
                if rows:
                    conn.execute(
                        "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts'",
                        (rid,),
                    )
                    self._insert_raw_fts_rows(conn, rid, [], rows)
                    indexed_events += 1
                    chunks_written += len(rows)

        return {
            "indexed_events": indexed_events,
            "chunks_written": chunks_written,
            "cleaned_events": cleaned_events,
        }

    def dedup_legacy_raw_fts_incremental(
        self,
        limit: int = 200,
        time_budget_s: float = 5.0,
        *,
        batch_size: int = 25,
    ) -> dict[str, Any]:
        """Incrementally collapse legacy multi-row `raw_fts` entries to 1 canonical row per `raw_id`.

        Pre-Wave-3C databases stored up to 48 `raw_fts` rows per long document (burning FTS
        `sub_cap` slots). This method safely migrates them in bounded micro-batches:
        - Runs a read-only discovery scan first; once `multi_row_raw_ids == 0`, returns
          immediately as a 0-write no-op (never opens a write transaction).
        - Resolves full body (including L0.5 blobs) and builds the 1 canonical row via
          `_build_canonical_raw_fts_rows` outside SQLite write locks.
        - Deletes old duplicate rows by exact FTS5 `rowid` (O(1) per row) and syncs
          `raw_fts_rowids` (`tbl='raw_fts'`) in micro-batches.
        - Leaves `raw_chunks_fts` and `raw_events.privacy_tier` strictly untouched.
        - Stops cleanly when `limit` or `time_budget_s` is exhausted.
        """
        start_mono = time.monotonic()
        eff_limit = max(0, int(limit))
        eff_batch = max(1, min(int(batch_size or 25), 100))
        deadline = (
            start_mono + max(0.0, float(time_budget_s))
            if time_budget_s is not None
            else None
        )

        with self._tx(False) as conn:
            multi_rows = conn.execute(
                """SELECT raw_id, COUNT(*) AS cnt, group_concat(rowid) AS rowids
                   FROM raw_fts
                   GROUP BY raw_id
                   HAVING COUNT(*) > 1
                   ORDER BY cnt DESC, raw_id ASC"""
            ).fetchall()

        multi_before = len(multi_rows)
        if multi_before == 0:
            return {
                "status": "noop",
                "multi_row_raw_ids_before": 0,
                "multi_row_raw_ids_after": 0,
                "multi_row_raw_ids": 0,
                "collapsed_events": 0,
                "orphan_events_cleaned": 0,
                "rows_before": 0,
                "rows_removed": 0,
                "skipped_concurrent_edits": 0,
                "writes_performed": 0,
                "has_more": False,
                "budget_exhausted": False,
                "elapsed_ms": int((time.monotonic() - start_mono) * 1000),
            }

        if self.read_only:
            raise HubStoreError("HubStore is open in read-only mode", status=403)
        if self._read_snapshot.conn is not None:
            raise HubStoreError(
                "Cannot dedup legacy raw_fts inside an active read_snapshot()",
                status=409,
            )

        if eff_limit == 0:
            return {
                "status": "partial",
                "multi_row_raw_ids_before": multi_before,
                "multi_row_raw_ids_after": multi_before,
                "multi_row_raw_ids": multi_before,
                "collapsed_events": 0,
                "orphan_events_cleaned": 0,
                "rows_before": 0,
                "rows_removed": 0,
                "skipped_concurrent_edits": 0,
                "writes_performed": 0,
                "has_more": True,
                "budget_exhausted": False,
                "elapsed_ms": int((time.monotonic() - start_mono) * 1000),
            }

        target_rows = multi_rows[:eff_limit]
        collapsed_events = 0
        orphan_events_cleaned = 0
        rows_before_total = 0
        rows_removed = 0
        skipped_concurrent_edits = 0
        writes_performed = 0
        budget_exhausted = False

        idx = 0
        while idx < len(target_rows):
            if deadline is not None and time.monotonic() >= deadline:
                budget_exhausted = True
                break

            batch_slice = target_rows[idx : idx + eff_batch]
            idx += len(batch_slice)

            batch_ids = [str(r["raw_id"]) for r in batch_slice]
            rowids_by_id: dict[str, list[int]] = {}
            for r in batch_slice:
                rid = str(r["raw_id"])
                raw_csv = str(r["rowids"] or "")
                rowids_by_id[rid] = [int(tok) for tok in raw_csv.split(",") if tok.strip()]

            with self._tx(False) as conn:
                ph = ",".join("?" for _ in batch_ids)
                ev_by_id = {
                    str(row["id"]): row
                    for row in conn.execute(
                        f"""SELECT id, revision, title, project, body_text,
                                   body_blob_sha256, privacy_tier, deleted
                            FROM raw_events
                            WHERE id IN ({ph})""",
                        batch_ids,
                    ).fetchall()
                }
                anchors_by_id: dict[str, list[str]] = defaultdict(list)
                for arow in conn.execute(
                    f"SELECT event_id, anchor FROM event_anchors WHERE event_id IN ({ph})",
                    batch_ids,
                ).fetchall():
                    anchors_by_id[str(arow["event_id"])].append(str(arow["anchor"]))

            prepared: list[dict[str, Any]] = []
            for rid in batch_ids:
                if deadline is not None and prepared and time.monotonic() >= deadline:
                    budget_exhausted = True
                    break
                old_rowids = rowids_by_id.get(rid, [])
                if not old_rowids:
                    continue
                ev_row = ev_by_id.get(rid)
                if ev_row is None or int(ev_row["deleted"] or 0) != 0:
                    prepared.append(
                        {
                            "raw_id": rid,
                            "orphan": True,
                            "old_rowids": old_rowids,
                        }
                    )
                    continue
                full_body = self._resolve_full_body(ev_row)
                anchors = anchors_by_id.get(rid) or []
                header = f"{str(ev_row['title'] or '')}\n{ev_row['project'] or ''}\n{' '.join(anchors)}"
                canonical_rows = self._build_canonical_raw_fts_rows(rid, full_body, header=header)
                prepared.append(
                    {
                        "raw_id": rid,
                        "orphan": False,
                        "revision": int(ev_row["revision"] or 0),
                        "privacy_tier": str(ev_row["privacy_tier"] or "local_only"),
                        "old_rowids": old_rowids,
                        "canonical_rows": canonical_rows,
                    }
                )

            if not prepared:
                if budget_exhausted:
                    break
                continue

            with self._tx(True) as conn:
                batch_wrote = False
                for item in prepared:
                    rid = item["raw_id"]
                    old_set = set(item["old_rowids"])
                    for tr in conn.execute(
                        "SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                        (rid,),
                    ).fetchall():
                        old_set.add(int(tr[0]))

                    live = conn.execute(
                        "SELECT deleted, revision, privacy_tier FROM raw_events WHERE id=?",
                        (rid,),
                    ).fetchone()
                    if item["orphan"]:
                        if live is not None and int(live["deleted"] or 0) == 0:
                            skipped_concurrent_edits += 1
                            continue
                        deleted_cnt = 0
                        for fts_rid in sorted(old_set):
                            cur = conn.execute(
                                "DELETE FROM raw_fts WHERE rowid=? AND raw_id=?",
                                (fts_rid, rid),
                            )
                            deleted_cnt += max(0, int(cur.rowcount or 0))
                        conn.execute(
                            "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                            (rid,),
                        )
                        if deleted_cnt > 0:
                            orphan_events_cleaned += 1
                            rows_before_total += deleted_cnt
                            rows_removed += deleted_cnt
                            batch_wrote = True
                        continue

                    if (
                        live is None
                        or int(live["deleted"] or 0) != 0
                        or int(live["revision"] or 0) != item["revision"]
                        or str(live["privacy_tier"] or "") != item["privacy_tier"]
                    ):
                        skipped_concurrent_edits += 1
                        continue

                    deleted_cnt = 0
                    for fts_rid in sorted(old_set):
                        cur = conn.execute(
                            "DELETE FROM raw_fts WHERE rowid=? AND raw_id=?",
                            (fts_rid, rid),
                        )
                        deleted_cnt += max(0, int(cur.rowcount or 0))
                    conn.execute(
                        "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                        (rid,),
                    )
                    self._insert_raw_fts_rows(conn, rid, item["canonical_rows"], [])
                    collapsed_events += 1
                    rows_before_total += deleted_cnt
                    rows_removed += max(0, deleted_cnt - len(item["canonical_rows"]))
                    batch_wrote = True
                if batch_wrote:
                    writes_performed += 1

            if budget_exhausted:
                break

        remaining = max(0, multi_before - collapsed_events - orphan_events_cleaned)
        return {
            "status": "ok" if remaining == 0 else "partial",
            "multi_row_raw_ids_before": multi_before,
            "multi_row_raw_ids_after": remaining,
            "multi_row_raw_ids": remaining,
            "collapsed_events": collapsed_events,
            "orphan_events_cleaned": orphan_events_cleaned,
            "rows_before": rows_before_total,
            "rows_removed": rows_removed,
            "skipped_concurrent_edits": skipped_concurrent_edits,
            "writes_performed": writes_performed,
            "has_more": remaining > 0,
            "budget_exhausted": budget_exhausted,
            "elapsed_ms": int((time.monotonic() - start_mono) * 1000),
        }

    def _list_raw_with_meta(
        self,
        *,
        q: str = "",
        sources: list[str] | None = None,
        project: str | None = None,
        episode_id: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 50,
        offset: int = 0,
        agent: bool = False,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        with self._tx(False) as conn:
            items, and_ids, _ = self._query_raw_fts_with_chunks(
                conn,
                q=q,
                sources=sources,
                project=project,
                episode_id=episode_id,
                since_ms=since_ms,
                until_ms=until_ms,
                limit=limit,
                offset=offset,
                agent=agent,
                # Explicit browser history and episode inspection remain raw;
                # search_context uses the cleaned path even when source-scoped.
                inspect_raw=bool(episode_id) or set(sources or ()) == {"browser"},
            )
            desktop_context.project_windows(conn, items)
            return items, and_ids

    def list_raw(
        self,
        *,
        q: str = "",
        sources: list[str] | None = None,
        project: str | None = None,
        episode_id: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 50,
        offset: int = 0,
        agent: bool = False,
    ) -> list[dict[str, Any]]:
        if agent and sources and set(sources) == {"vault"}:
            with self._tx(False) as conn:
                entries = catalog_entries(
                    conn, query=q, project=project, episode_id=episode_id, since_ms=since_ms,
                    until_ms=until_ms, limit=max(1, min(500, limit)), offset=max(0, offset),
                    exact_search=True,
                )
                return [{**item, "body_text": item["snippet"]} for item in entries]
        items, _ = self._list_raw_with_meta(
            q=q,
            sources=sources,
            project=project,
            episode_id=episode_id,
            since_ms=since_ms,
            until_ms=until_ms,
            limit=limit,
            offset=offset,
            agent=agent,
        )
        return items

    def update_raw_privacy(
        self, raw_id: str, new_tier: PrivacyTier, *, lock: bool | None = None,
    ) -> dict[str, Any]:
        now = now_ms()
        with self._tx(True) as conn:
            # A collector refresh cannot undo an owner's individual restriction.
            if lock is None and new_tier != "shareable":
                lock = True
            return self._update_raw_privacy_tx(conn, raw_id, new_tier, now, lock=lock)

    def _update_raw_privacy_tx(
        self, conn: sqlite3.Connection, raw_id: str, new_tier: PrivacyTier, now: int,
        *, lock: bool | None = None, tags: list[str] | None = None, record_override: bool = True,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM raw_events WHERE id=? AND deleted=0", (raw_id,)
        ).fetchone()
        if row is None:
            raise HubStoreError("Raw event not found", 404)
        payload = json.loads(row["event_json"])
        privacy = {**(payload.get("privacy") or {}), "tier": new_tier}
        if new_tier != "local_only" and archive_references.restricted(conn, payload):
            raise HubStoreError("Withdrawn messages must remain local", 403)
        if row["source"] == "browser" and row["kind"] in PRIVATE_BROWSER_KINDS:
            if new_tier != "local_only":
                raise HubStoreError("Browser activity must remain local", 403)
            lock = True
        if row["source"] == "actions.local" and row["kind"] == "task_receipt" and new_tier != "local_only":
            raise HubStoreError("Task receipts require current access to all original evidence", 403)
        if tags:
            privacy["pii_tags"] = list(dict.fromkeys([*(privacy.get("pii_tags") or []), *tags]))
        if new_tier != "local_only" and (
            any(str(tag).casefold() in HARD_SECRET_PII_TAGS for tag in privacy.get("pii_tags") or [])
            or detect_secrets(str(row["title"] or "") + "\n" + self._resolve_full_body(row))
        ):
            raise HubStoreError("Credential evidence cannot be shared", 403)
        if lock is not None:
            privacy["locked"] = lock
        payload["privacy"] = privacy
        conn.execute(
            """UPDATE raw_events
               SET privacy_tier=?, event_json=?, revision=revision+1, updated_at=?
               WHERE id=?""",
            (
                new_tier,
                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                now,
                raw_id,
            ),
        )
        if new_tier != "shareable":
            self._purge_semantic_vectors_for_raw_ids(conn, [raw_id])
        if new_tier == "local_only":
            self._delete_raw_fts_rows(
                conn,
                raw_id,
                old_title=str(row["title"] or ""),
                old_body=self._resolve_full_body(row),
                old_project=str(row["project"] or ""),
                include_raw_fts=False,
                include_chunks_fts=True,
            )
            conn.execute("DELETE FROM entity_edges WHERE item_kind='raw' AND item_id=?", (raw_id,))
            cc_relations.purge_relations_for_raw(conn, [raw_id])
            if row["source"] in {"window", "clipboard"}:
                conn.execute(
                    "DELETE FROM links WHERE (src_id=? OR dst_id=?) AND method GLOB 'deterministic_*'",
                    (raw_id, raw_id),
                )
            self._invalidate_entity_df_cache()
            self._invalidate_semantic_cache()
        else:
            full_body = self._resolve_full_body(row)
            if row["body_blob_sha256"] or (row["body_char_len"] or 0) > INLINE_BODY_LIMIT:
                has_tracked_chunks = conn.execute(
                    "SELECT 1 FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts' LIMIT 1",
                    (raw_id,),
                ).fetchone()
                if has_tracked_chunks is None:
                    self._delete_raw_fts_rows(
                        conn,
                        raw_id,
                        old_title=str(row["title"] or ""),
                        old_body=full_body,
                        old_project=str(row["project"] or ""),
                        include_raw_fts=False,
                        include_chunks_fts=True,
                    )
                    chunk_rows = self._build_raw_chunk_fts_rows(
                        raw_id,
                        full_body,
                        title=str(row["title"] or ""),
                        project=row["project"],
                        privacy_tier=new_tier,
                        has_blob=bool(row["body_blob_sha256"]),
                    )
                    if chunk_rows:
                        self._insert_raw_fts_rows(conn, raw_id, [], chunk_rows)
            self._sync_entity_edges_for_raw(
                conn,
                raw_id,
                source=row["source"],
                episode_id=str(row["episode_id"] or ""),
                actor=str(row["actor"] or ""),
                text=full_body,
                privacy_tier=new_tier,
            )
            cur_anchors = [
                str(r[0])
                for r in conn.execute(
                    "SELECT anchor FROM event_anchors WHERE event_id=?", (raw_id,)
                ).fetchall()
            ]
            payload_sync = {**payload, "id": raw_id, "project": row["project"]}
            cc_relations.sync_relations_for_raw(
                conn,
                payload_sync,
                self.entity_registry,
                project=row["project"],
                anchors=cur_anchors,
                privacy_tier=new_tier,
                deleted=False,
                observation=False,
                full_body=full_body,
            )
            if str(row["privacy_tier"] or "") == "local_only":
                cc_relations.resync_incoming_relations_for_raw(
                    conn, raw_id, self.entity_registry, blobs=self.blobs
                )
        self._propagate_evidence_privacy(conn, raw_id, now)
        if record_override:
            withdrawal.plan_privacy_override(self, conn, raw_id, now)
        updated = conn.execute("SELECT * FROM raw_events WHERE id=?", (raw_id,)).fetchone()
        return self._hydrate_raw(conn, updated)

    def verify_voice_transcript(
        self,
        raw_id: str,
        *,
        verified_text: str | None = None,
        verified: bool = True,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Mark a voice transcript as human-verified (or revert to machine_asr) and optionally correct text.

        L0 JSONL stays immutable; when text is edited, the original machine ASR transcript is preserved
        in `context["raw_asr_transcript"]`, SQLite `body_text`/`event_json` and FTS5 indexes are updated,
        and `revision` is incremented.
        """
        now = now_ms()
        actor_clean = str(actor or "owner").strip() or "owner"
        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT * FROM raw_events WHERE id=? AND deleted=0", (raw_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Raw event not found: {raw_id}")
            if str(row["source"] or "") != "voice":
                raise ValueError(
                    f"Raw event '{raw_id}' has source='{row['source']}', expected 'voice'"
                )

            payload = json.loads(row["event_json"]) if row["event_json"] else {}
            content = dict(payload.get("content") or {})
            context = dict(payload.get("context") or {})

            current_full_body = self._resolve_full_body(row)
            if not current_full_body:
                current_full_body = str(
                    content.get("text") or content.get("transcript") or row["body_text"] or ""
                )

            new_full_body = current_full_body
            new_stored_body = str(row["body_text"] or "")
            new_blob_sha = row["body_blob_sha256"]
            new_char_len = int(row["body_char_len"] or len(new_stored_body))
            new_title = str(row["title"] or "")
            text_changed = False

            if verified_text is not None:
                cleaned = verified_text.strip()
                if not cleaned:
                    raise ValueError("verified_text cannot be empty")
                if cleaned != current_full_body.strip():
                    text_changed = True
                    if not str(context.get("raw_asr_transcript") or "").strip() and current_full_body.strip():
                        context["raw_asr_transcript"] = current_full_body.strip()

                    old_first = (
                        current_full_body.strip().splitlines()[0][:80].strip()
                        if current_full_body.strip()
                        else ""
                    )
                    new_first = cleaned.splitlines()[0][:80].strip() if cleaned else ""
                    if old_first and new_first and old_first != new_first:
                        if new_title == old_first:
                            new_title = new_first[:240]
                            if content.get("title") == old_first:
                                content["title"] = new_title
                        elif new_title.startswith("[语音") and new_title.endswith(old_first):
                            new_title = (new_title[: -len(old_first)] + new_first)[:240]
                            if isinstance(content.get("title"), str) and content["title"].endswith(old_first):
                                content["title"] = new_title

                    new_full_body = cleaned
                    if len(cleaned) > INLINE_BODY_LIMIT:
                        new_blob_sha, new_char_len = self.blobs.put_text(cleaned)
                        new_stored_body = cleaned[:INLINE_BODY_LIMIT]
                        content["body_blob_sha256"] = new_blob_sha
                        content["body_char_len"] = new_char_len
                        content["text"] = new_stored_body
                        content["transcript"] = new_stored_body
                    else:
                        new_blob_sha = None
                        new_char_len = len(cleaned)
                        new_stored_body = cleaned
                        content.pop("body_blob_sha256", None)
                        content["body_char_len"] = new_char_len
                        content["text"] = cleaned
                        content["transcript"] = cleaned

            previous_assessment = context.get("speaker_assessment")
            recheck_speaker = automatic(context) and (
                (verified and previous_assessment in ("ambient_media", "uncertain", "dialogue"))
                or (not verified and previous_assessment == "personal_note")
            )
            if recheck_speaker:
                context.pop("speaker_assessment", None)
                context.pop("speaker_evidence", None)
            context["transcript_status"] = "human_verified" if verified else "machine_asr"
            context["verified_at_ms"] = now if verified else None
            context["verified_by"] = actor_clean
            payload["content"] = content
            payload["context"] = context
            fingerprint = row["content_hash"]
            tier = str(row["privacy_tier"] or "local_only")
            old_locked = privacy_is_locked(payload.get("privacy"))
            if text_changed:
                context["transcript_edited_at_ms"] = now
                context.pop("speaker_assessment", None)
                context.pop("speaker_evidence", None)
                fingerprint = _compute_content_hash_parts(
                    new_title, new_full_body, row["t_start"], row["t_end"], row["valid_until"]
                )
                payload.setdefault("provenance", {})["content_hash"] = fingerprint
                # A text replacement invalidates fine-grained text/time alignments.
                # The immutable recording and the original L0 event retain those.
                for obj in (content, context):
                    for key in ("transcript_segments", "asr_segments", "segments", "words", "excerpts", "spans"):
                        obj.pop(key, None)
                content.pop("summary", None)
                secret_tags = detect_secrets(f"{new_title}\n{new_full_body}")
                if secret_tags:
                    tier = "local_only"
                    privacy = payload.setdefault("privacy", {})
                    privacy.update(tier=tier, locked=True)
                    privacy["pii_tags"] = list(dict.fromkeys([*(privacy.get("pii_tags") or []), *secret_tags]))
                anchors = extract_anchors({**payload, "anchors": []})
                if row["project"] and f"project:{row['project']}" not in anchors:
                    anchors.append(f"project:{row['project']}")
                payload["anchors"] = anchors
                conn.execute("DELETE FROM event_anchors WHERE event_id=?", (raw_id,))
                conn.executemany("INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
                                 [(raw_id, a) for a in anchors])
                conn.execute("DELETE FROM links WHERE src_id=? OR dst_id=?", (raw_id, raw_id))

            conn.execute(
                """UPDATE raw_events
                   SET title=?, body_text=?, body_blob_sha256=?, body_char_len=?,
                       content_hash=?, privacy_tier=?, event_json=?, revision=revision+1, updated_at=?
                   WHERE id=?""",
                (
                    new_title,
                    new_stored_body,
                    new_blob_sha,
                    new_char_len,
                    fingerprint,
                    tier,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    now,
                    raw_id,
                ),
            )
            if (
                tier != str(row["privacy_tier"] or "")
                or privacy_is_locked(payload.get("privacy")) != old_locked
            ):
                withdrawal.plan_privacy_override(self, conn, raw_id, now)

            if text_changed:
                header_meta = f"{new_title}\n{row['project'] or ''}\n{' '.join(anchors)}"
                self._delete_raw_fts_rows(
                    conn,
                    raw_id,
                    old_title=str(row["title"] or ""),
                    old_body=self._resolve_full_body(row),
                    old_project=str(row["project"] or ""),
                    include_raw_fts=True,
                    include_chunks_fts=self._has_raw_chunks_fts(conn),
                )
                fts_rows = self._build_canonical_raw_fts_rows(
                    raw_id, new_full_body, header=header_meta
                )
                chunk_rows = (
                    self._build_raw_chunk_fts_rows(
                        raw_id,
                        new_full_body,
                        title=new_title,
                        project=row["project"],
                        privacy_tier=tier,
                        has_blob=(new_blob_sha is not None),
                    )
                    if self._has_raw_chunks_fts(conn)
                    else []
                )
                self._insert_raw_fts_rows(conn, raw_id, fts_rows, chunk_rows)
                conn.execute("DELETE FROM entity_edges WHERE item_kind='raw' AND item_id=?", (raw_id,))
                self._sync_entity_edges_for_raw(
                    conn,
                    raw_id,
                    source=row["source"],
                    episode_id=str(row["episode_id"] or ""),
                    actor=str(row["actor"] or ""),
                    text=new_full_body,
                    privacy_tier=tier,
                )
                conn.execute("DELETE FROM semantic_vectors WHERE item_kind='raw' AND item_id=?", (raw_id,))
                if tier == "local_only":
                    cc_relations.purge_relations_for_raw(conn, [raw_id])
                else:
                    if cc_relations.has_relations_tables(conn):
                        conn.execute(
                            "DELETE FROM relation_edges "
                            "WHERE dst_kind = 'raw' AND dst_id = ? "
                            "AND json_extract(metadata_json, '$.curated') = 1",
                            (raw_id,),
                        )
                    cc_relations.sync_relations_for_raw(
                        conn,
                        {**payload, "id": raw_id, "project": row["project"]},
                        self.entity_registry,
                        project=row["project"],
                        anchors=anchors,
                        privacy_tier=tier,
                        deleted=False,
                        observation=False,
                        full_body=new_full_body,
                        remirror_curated=False,
                    )
                self._invalidate_entity_df_cache()
                self._invalidate_semantic_cache()

                if tier != row["privacy_tier"]:
                    self._propagate_evidence_privacy(conn, raw_id, now)
            if text_changed or recheck_speaker or tier != "shareable":
                self._purge_semantic_vectors_for_raw_ids(conn, [raw_id])
            if text_changed or recheck_speaker:
                withdrawal.correct_evidence(self, conn, raw_id, now)

            updated = conn.execute("SELECT * FROM raw_events WHERE id=?", (raw_id,)).fetchone()
            return self._hydrate_raw(conn, updated)

    def _soft_delete_raw_ids_in_tx(
        self,
        conn: sqlite3.Connection,
        raw_ids: list[str],
        *,
        now: int | None = None,
        record_tombstones: bool = True,
    ) -> dict[str, Any]:
        """Atomically soft-delete active raw_events and clean every derived index/graph table."""
        ts = now if now is not None else now_ms()
        unique_ids = list(dict.fromkeys(str(rid) for rid in raw_ids if rid))
        if not unique_ids:
            return {
                "deleted_ids": [],
                "deleted": 0,
                "memories_flagged": 0,
                "decisions_retracted": 0,
                "episodes_touched": 0,
            }

        active_ids: list[str] = []
        affected_episodes: set[str] = set()
        for start in range(0, len(unique_ids), 400):
            chunk = unique_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT id, episode_id FROM raw_events WHERE id IN ({ph}) AND deleted=0",
                chunk,
            ).fetchall():
                active_ids.append(str(row["id"]))
                if row["episode_id"]:
                    affected_episodes.add(str(row["episode_id"]))

        if not active_ids:
            return {
                "deleted_ids": [],
                "deleted": 0,
                "memories_flagged": 0,
                "decisions_retracted": 0,
                "episodes_touched": 0,
            }

        has_chunks_fts = self._has_raw_chunks_fts(conn)
        withdrawal.plan_updates(
            self, conn, active_ids, ts, tombstone=record_tombstones, withdraw_md=True
        )
        affected_mems_set: set[str] = set()
        affected_decs_set: set[str] = set()

        for start in range(0, len(active_ids), 400):
            chunk = active_ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            affected_episodes.update(
                str(r[0]) for r in conn.execute(
                    f"SELECT DISTINCT episode_id FROM episode_events WHERE raw_id IN ({ph})", chunk
                )
            )
            conn.execute(f"DELETE FROM raw_fts WHERE raw_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM raw_fts_rowids WHERE raw_id IN ({ph})", chunk)
            if has_chunks_fts:
                conn.execute(f"DELETE FROM raw_chunks_fts WHERE raw_id IN ({ph})", chunk)
            conn.execute(
                f"DELETE FROM entity_edges WHERE item_kind='raw' AND item_id IN ({ph})",
                chunk,
            )
            conn.execute(
                f"DELETE FROM semantic_vectors WHERE item_kind='raw' AND item_id IN ({ph})",
                chunk,
            )
            cc_relations.purge_relations_for_raw(conn, chunk)
            conn.execute(f"DELETE FROM event_anchors WHERE event_id IN ({ph})", chunk)
            conn.execute(
                f"DELETE FROM links WHERE src_id IN ({ph}) OR dst_id IN ({ph})",
                [*chunk, *chunk],
            )
            for r in conn.execute(
                f"SELECT DISTINCT memory_id FROM memory_evidence WHERE raw_id IN ({ph})",
                chunk,
            ).fetchall():
                affected_mems_set.add(str(r[0]))
            for r in conn.execute(
                f"SELECT DISTINCT decision_id FROM decision_evidence WHERE raw_id IN ({ph})",
                chunk,
            ).fetchall():
                affected_decs_set.add(str(r[0]))
            conn.execute(f"DELETE FROM memory_evidence WHERE raw_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM decision_evidence WHERE raw_id IN ({ph})", chunk)
            conn.execute(f"DELETE FROM episode_events WHERE raw_id IN ({ph})", chunk)
            for row in conn.execute(
                f"""SELECT t_start,json_extract(event_json,'$.context.session_id') AS session,
                       json_extract(event_json,'$.context.turn_index') AS ordinal
                    FROM raw_events WHERE id IN ({ph}) AND source='ai_chat'""", chunk,
            ):
                replay_guards.remember_gap(conn, row["session"], row["t_start"], row["ordinal"])
            # Persist the same aliases as L0 replay before deleting their metadata.
            for row in conn.execute(
                f"SELECT event_json FROM raw_events WHERE source='ai_chat' AND id IN ({ph})",
                chunk,
            ):
                for digest in _cloud_turn_keys(json.loads(row[0] or "{}"), withdrawing=True):
                    conn.execute("INSERT OR IGNORE INTO ai_withdrawn_keys VALUES (?)", (digest,))
            conn.execute(
                f"""UPDATE raw_events
                    SET deleted=1, title='', body_text='', event_json=NULL, locator=NULL,
                        revision=revision+1, updated_at=?
                    WHERE id IN ({ph})""",
                [ts, *chunk],
            )

        withdrawal.withdraw_memories(conn, affected_mems_set, ts, deleted_source=True)
        self._invalidate_entity_df_cache()
        self._invalidate_semantic_cache()

        decisions_retracted = withdrawal.withdraw_decisions(conn, affected_decs_set, ts)
        for ep_id in sorted(affected_episodes):
            withdrawal.reset_episode(conn, ep_id, ts)

        return {
            "deleted_ids": active_ids,
            "deleted": len(active_ids),
            "memories_flagged": len(affected_mems_set),
            "decisions_retracted": decisions_retracted,
            "episodes_touched": len(affected_episodes),
        }

    def delete_raw(self, raw_id: str) -> dict[str, Any]:
        now = now_ms()
        with self._tx(True) as conn:
            res = self._soft_delete_raw_ids_in_tx(conn, [raw_id], now=now)
            if res["deleted"] == 0:
                raise HubStoreError("Raw event not found", 404)
        return {
            "id": raw_id,
            "deleted": True,
            "memories_flagged": res["memories_flagged"],
            "decisions_retracted": res["decisions_retracted"],
        }

    def revoke_vault_receipts(self, record_ids: list[str]) -> int:
        """Withdraw all local receipt versions for explicitly deleted Vault records."""
        if not record_ids:
            return 0
        now = now_ms()
        with self._tx(True) as conn:
            removed: list[str] = []
            for start in range(0, len(record_ids), 400):
                batch = record_ids[start:start+400]
                ph = ",".join("?" for _ in batch)
                removed.extend(
                    row["id"] for row in conn.execute(
                        f"""SELECT id FROM raw_events
                            WHERE source='vault' AND kind='vault_receipt' AND deleted=0
                              AND connector='vault-for-agent'
                              AND json_extract(event_json,'$.context.vault_record_id') IN ({ph})""",
                        batch,
                    )
                )
            result = self._soft_delete_raw_ids_in_tx(conn, removed, now=now)
        return int(result["deleted"])

    def delete_raw_batch(
        self,
        raw_ids: list[str],
        *,
        record_tombstones: bool = True,
    ) -> dict[str, Any]:
        """Atomically soft-delete a batch of raw_events with full FTS5/graph/episode cleanup."""
        now = now_ms()
        with self._tx(True) as conn:
            return self._soft_delete_raw_ids_in_tx(
                conn, raw_ids, now=now, record_tombstones=record_tombstones
            )

    def repair_raw_hygiene(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Idempotent, non-destructive hygiene repair for live raw stores.

        Performs three safe repairs:
        1. Purges orphan rows from `raw_fts`, `raw_chunks_fts`, `entity_edges`,
           `semantic_vectors`, `event_anchors`, and `links` whose `raw_events` row
           is soft-deleted or missing.
        2. Re-sanitizes active `ai_chat` rows containing leaked paired/orphan
           `<USER_REQUEST>` / `</USER_REQUEST>` envelope tags (handling both inline
           and L0.5 blob-tiered payloads) and re-indexes `raw_fts` / `raw_chunks_fts`.
        3. Drops the redundant `idx_entity_edges_entity` index already covered by
           `PRIMARY KEY(entity, item_kind, item_id)`.
        """
        now = now_ms()
        empty_envelope_ids: list[str] = []
        with self._tx(not dry_run) as conn:
            has_chunks_fts = self._has_raw_chunks_fts(conn)

            # 1a. Orphan rows in FTS5 tables
            fts_orphan_ids = [
                str(r[0])
                for r in conn.execute(
                    """SELECT DISTINCT f.raw_id
                       FROM raw_fts f
                       LEFT JOIN raw_events r ON r.id = f.raw_id
                       WHERE r.id IS NULL OR r.deleted != 0"""
                ).fetchall()
            ]
            chunks_orphan_ids: list[str] = []
            if has_chunks_fts:
                chunks_orphan_ids = [
                    str(r[0])
                    for r in conn.execute(
                        """SELECT DISTINCT f.raw_id
                           FROM raw_chunks_fts f
                           LEFT JOIN raw_events r ON r.id = f.raw_id
                           WHERE r.id IS NULL OR r.deleted != 0"""
                    ).fetchall()
                ]

            # 1b. Satellite orphans for soft-deleted raw_events (indexed lookup via deleted=1 ids)
            deleted_raw_ids = [
                str(r[0])
                for r in conn.execute("SELECT id FROM raw_events WHERE deleted != 0").fetchall()
            ]
            entity_edge_orphan_ids: list[str] = []
            sem_vec_orphan_ids: list[str] = []
            anchor_orphan_ids: list[str] = []
            link_orphan_ids: list[str] = []
            for start in range(0, len(deleted_raw_ids), 400):
                chunk = deleted_raw_ids[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                entity_edge_orphan_ids.extend(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT item_id FROM entity_edges WHERE item_kind='raw' AND item_id IN ({ph})",
                        chunk,
                    ).fetchall()
                )
                sem_vec_orphan_ids.extend(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT item_id FROM semantic_vectors WHERE item_kind='raw' AND item_id IN ({ph})",
                        chunk,
                    ).fetchall()
                )
                anchor_orphan_ids.extend(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT event_id FROM event_anchors WHERE event_id IN ({ph})",
                        chunk,
                    ).fetchall()
                )
                link_orphan_ids.extend(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT src_id FROM links WHERE src_id IN ({ph}) "
                        f"UNION SELECT DISTINCT dst_id FROM links WHERE dst_id IN ({ph})",
                        [*chunk, *chunk],
                    ).fetchall()
                )

            fts_orphans_purged = 0
            chunks_orphans_purged = 0
            entity_edge_orphans_purged = 0
            rel_entity_orphan_ids: list[str] = []
            rel_edge_orphan_ids: list[str] = []
            rel_entity_orphans_purged = 0
            rel_edge_orphans_purged = 0
            has_rel_tables = cc_relations.has_relations_tables(conn)
            if has_rel_tables:
                rel_entity_orphan_ids = [
                    str(r[0])
                    for r in conn.execute(
                        """SELECT DISTINCT re.event_id
                           FROM relation_entities re
                           LEFT JOIN raw_events r ON r.id = re.event_id
                           WHERE r.id IS NULL OR r.deleted != 0
                              OR r.privacy_tier = 'local_only'
                              OR r.source = 'vault' COLLATE NOCASE
                              OR r.source LIKE 'vault.%'"""
                    ).fetchall()
                ]
                rel_edge_orphan_ids = [
                    str(r[0])
                    for r in conn.execute(
                        """SELECT e.id
                           FROM relation_edges e
                           LEFT JOIN raw_events ev ON ev.id = e.evidence_raw_id
                           LEFT JOIN raw_events sr ON e.src_kind = 'raw' AND sr.id = e.src_id
                           LEFT JOIN raw_events dr ON e.dst_kind = 'raw' AND dr.id = e.dst_id
                           WHERE ev.id IS NULL OR ev.deleted != 0
                              OR ev.privacy_tier = 'local_only'
                              OR ev.source = 'vault' COLLATE NOCASE
                              OR ev.source LIKE 'vault.%'
                              OR (e.src_kind = 'raw' AND (
                                    sr.id IS NULL OR sr.deleted != 0
                                    OR sr.privacy_tier = 'local_only'
                                    OR sr.source = 'vault' COLLATE NOCASE
                                    OR sr.source LIKE 'vault.%'
                                 ))
                              OR (e.dst_kind = 'raw' AND (
                                    dr.id IS NULL OR dr.deleted != 0
                                    OR dr.privacy_tier = 'local_only'
                                    OR dr.source = 'vault' COLLATE NOCASE
                                    OR dr.source LIKE 'vault.%'
                                 ))"""
                    ).fetchall()
                ]
            if not dry_run:
                for start in range(0, len(fts_orphan_ids), 400):
                    chunk = fts_orphan_ids[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(f"DELETE FROM raw_fts WHERE raw_id IN ({ph})", chunk)
                    conn.execute(
                        f"DELETE FROM raw_fts_rowids WHERE tbl='raw_fts' AND raw_id IN ({ph})",
                        chunk,
                    )
                    fts_orphans_purged += len(chunk)
                if has_chunks_fts:
                    for start in range(0, len(chunks_orphan_ids), 400):
                        chunk = chunks_orphan_ids[start : start + 400]
                        ph = ",".join("?" for _ in chunk)
                        conn.execute(f"DELETE FROM raw_chunks_fts WHERE raw_id IN ({ph})", chunk)
                        conn.execute(
                            f"DELETE FROM raw_fts_rowids WHERE tbl='raw_chunks_fts' AND raw_id IN ({ph})",
                            chunk,
                        )
                        chunks_orphans_purged += len(chunk)
                for start in range(0, len(entity_edge_orphan_ids), 400):
                    chunk = entity_edge_orphan_ids[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM entity_edges WHERE item_kind='raw' AND item_id IN ({ph})",
                        chunk,
                    )
                    entity_edge_orphans_purged += len(chunk)
                for start in range(0, len(sem_vec_orphan_ids), 400):
                    chunk = sem_vec_orphan_ids[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM semantic_vectors WHERE item_kind='raw' AND item_id IN ({ph})",
                        chunk,
                    )
                for start in range(0, len(anchor_orphan_ids), 400):
                    chunk = anchor_orphan_ids[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(f"DELETE FROM event_anchors WHERE event_id IN ({ph})", chunk)
                for start in range(0, len(link_orphan_ids), 400):
                    chunk = link_orphan_ids[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"DELETE FROM links WHERE src_id IN ({ph}) OR dst_id IN ({ph})",
                        [*chunk, *chunk],
                    )
                if has_rel_tables:
                    for start in range(0, len(rel_entity_orphan_ids), 400):
                        chunk = rel_entity_orphan_ids[start : start + 400]
                        ph = ",".join("?" for _ in chunk)
                        conn.execute(f"DELETE FROM relation_entities WHERE event_id IN ({ph})", chunk)
                        rel_entity_orphans_purged += len(chunk)
                    for start in range(0, len(rel_edge_orphan_ids), 400):
                        chunk = rel_edge_orphan_ids[start : start + 400]
                        ph = ",".join("?" for _ in chunk)
                        conn.execute(f"DELETE FROM relation_edges WHERE id IN ({ph})", chunk)
                        rel_edge_orphans_purged += len(chunk)
                if entity_edge_orphans_purged:
                    self._invalidate_entity_df_cache()
                if sem_vec_orphan_ids:
                    self._invalidate_semantic_cache()

            # 2. Active ai_chat leaked `<USER_REQUEST>` / `</USER_REQUEST>` envelope repair
            candidate_rows = conn.execute(
                """SELECT id, title, project, privacy_tier, body_text, body_blob_sha256,
                          body_char_len, event_json
                   FROM raw_events
                   WHERE deleted = 0 AND source = 'ai_chat'
                     AND (
                       body_text LIKE '%<USER_REQUEST%'
                       OR body_text LIKE '%</USER_REQUEST%'
                       OR body_text LIKE '%<user_request%'
                       OR body_text LIKE '%</user_request%'
                       OR title LIKE '%<USER_REQUEST%'
                       OR title LIKE '%<user_request%'
                     )"""
            ).fetchall()

            leaked_envelopes_found = 0
            leaked_envelopes_repaired = 0
            empty_envelopes_found = 0
            for row in candidate_rows:
                rid = str(row["id"])
                full_body = self._resolve_full_body(row)
                cleaned_body, body_changed = _strip_orphan_user_request_tags(full_body)
                old_title = str(row["title"] or "")
                m_pref = _HYGIENE_TITLE_PROVIDER_RE.match(old_title)
                title_prefix = m_pref.group(1) if m_pref else ""
                title_rest = old_title[len(title_prefix) :]
                _, title_changed = _strip_orphan_user_request_tags(title_rest)
                if not body_changed and not title_changed:
                    continue

                leaked_envelopes_found += 1
                if not cleaned_body:
                    empty_envelopes_found += 1
                    empty_envelope_ids.append(rid)
                    continue

                if dry_run:
                    continue

                new_title = old_title
                if title_changed:
                    first_line = cleaned_body.splitlines()[0][:100]
                    new_title = f"{title_prefix}{first_line}"[:240]

                new_char_len = len(cleaned_body)
                new_blob_sha: str | None = None
                stored_body = cleaned_body
                if new_char_len > INLINE_BODY_LIMIT:
                    new_blob_sha, new_char_len = self.blobs.put_text(cleaned_body)
                    stored_body = cleaned_body[:INLINE_BODY_LIMIT]

                ev_raw = row["event_json"]
                new_event_json = ev_raw
                if ev_raw:
                    try:
                        ev_obj = json.loads(ev_raw)
                        if isinstance(ev_obj, dict):
                            content_obj = dict(ev_obj.get("content") or {})
                            content_obj["text"] = stored_body
                            content_obj["title"] = new_title
                            content_obj["source_hash"] = hashlib.sha256(
                                cleaned_body.encode("utf-8")
                            ).hexdigest()
                            if new_blob_sha is not None:
                                content_obj["body_blob_sha256"] = new_blob_sha
                                content_obj["body_char_len"] = new_char_len
                            else:
                                content_obj.pop("body_blob_sha256", None)
                                content_obj.pop("body_char_len", None)
                            ev_obj["content"] = content_obj
                            ctx_obj = dict(ev_obj.get("context") or {})
                            ctx_obj["reflexive_filtered"] = True
                            ev_obj["context"] = ctx_obj
                            new_event_json = json.dumps(
                                ev_obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                            )
                    except ValueError:
                        pass

                conn.execute(
                    """UPDATE raw_events
                       SET title = ?, body_text = ?, body_blob_sha256 = ?, body_char_len = ?,
                           event_json = ?, revision = revision + 1, updated_at = ?
                       WHERE id = ?""",
                    (
                        new_title,
                        stored_body,
                        new_blob_sha,
                        new_char_len,
                        new_event_json,
                        now,
                        rid,
                    ),
                )

                anchors = [
                    str(a[0])
                    for a in conn.execute(
                        "SELECT anchor FROM event_anchors WHERE event_id = ?", (rid,)
                    ).fetchall()
                ]
                header_meta = f"{new_title}\n{row['project'] or ''}\n{' '.join(anchors)}"
                fts_rows = self._build_canonical_raw_fts_rows(
                    rid, cleaned_body, header=header_meta
                )
                conn.execute("DELETE FROM raw_fts WHERE raw_id = ?", (rid,))
                conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id = ?", (rid,))
                self._purge_semantic_vectors_for_raw_ids(conn, [rid])
                chunk_fts_rows: list[tuple[str, str, str, str]] = []
                if has_chunks_fts:
                    conn.execute("DELETE FROM raw_chunks_fts WHERE raw_id = ?", (rid,))
                    chunk_fts_rows = self._build_raw_chunk_fts_rows(
                        rid,
                        cleaned_body,
                        title=new_title,
                        project=row["project"],
                        privacy_tier=str(row["privacy_tier"] or "shareable"),
                        has_blob=(new_blob_sha is not None),
                    )
                self._insert_raw_fts_rows(conn, rid, fts_rows, chunk_fts_rows)
                leaked_envelopes_repaired += 1

            empty_envelopes_removed = 0
            if empty_envelope_ids and not dry_run:
                del_res = self._soft_delete_raw_ids_in_tx(conn, empty_envelope_ids, now=now)
                empty_envelopes_removed = int(del_res["deleted"])

            # 3. Redundant `entity_edges` index cleanup
            redundant_found = [
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_entity_edges_entity'"
                ).fetchall()
            ]
            redundant_dropped: list[str] = []
            if redundant_found and not dry_run:
                conn.execute("DROP INDEX IF EXISTS idx_entity_edges_entity")
                redundant_dropped = list(redundant_found)
            if not dry_run and self._migration_dropped_indexes:
                for idx_name in self._migration_dropped_indexes:
                    if idx_name not in redundant_found:
                        redundant_found.append(idx_name)
                    if idx_name not in redundant_dropped:
                        redundant_dropped.append(idx_name)
                self._migration_dropped_indexes = []

        return {
            "dry_run": dry_run,
            "fts_orphans_found": len(fts_orphan_ids),
            "fts_orphans_purged": fts_orphans_purged,
            "chunks_fts_orphans_found": len(chunks_orphan_ids),
            "chunks_fts_orphans_purged": chunks_orphans_purged,
            "entity_edge_orphans_found": len(entity_edge_orphan_ids),
            "entity_edge_orphans_purged": entity_edge_orphans_purged,
            "relation_entity_orphans_found": len(rel_entity_orphan_ids),
            "relation_entity_orphans_purged": rel_entity_orphans_purged,
            "relation_edge_orphans_found": len(rel_edge_orphan_ids),
            "relation_edge_orphans_purged": rel_edge_orphans_purged,
            "leaked_envelopes_found": leaked_envelopes_found,
            "leaked_envelopes_repaired": leaked_envelopes_repaired,
            "empty_envelopes_found": empty_envelopes_found,
            "empty_envelopes_removed": empty_envelopes_removed,
            "redundant_indexes_found": redundant_found,
            "redundant_indexes_dropped": redundant_dropped,
        }

    def _propagate_evidence_privacy(
        self, conn: sqlite3.Connection, raw_id: str, now: int
    ) -> None:
        withdrawal.plan_updates(self, conn, [raw_id], now, tombstone=False)
        # Recompute Episodes
        ep_ids = [
            r[0]
            for r in conn.execute(
                "SELECT episode_id FROM episode_events WHERE raw_id=?", (raw_id,)
            ).fetchall()
        ]
        for ep_id in ep_ids:
            tiers = [
                r[0]
                for r in conn.execute(
                    """SELECT r.privacy_tier FROM raw_events r
                       JOIN episode_events ee ON ee.raw_id = r.id
                       WHERE ee.episode_id=? AND r.deleted=0""",
                    (ep_id,),
                ).fetchall()
            ]
            ep_tier = strictest_tier(tiers)
            conn.execute(
                "UPDATE episodes SET privacy_tier=?, updated_at=?, revision=revision+1 WHERE id=? "
                "AND NOT (status='manual' AND boundary_reason='evidence_withdrawn')",
                (ep_tier, now, ep_id),
            )
            if ep_tier != "shareable":
                self._purge_semantic_vectors_for_episode_ids(conn, [ep_id])
            if ep_tier == "local_only":
                conn.execute("DELETE FROM episodes_fts WHERE episode_id=?", (ep_id,))
                conn.execute(
                    "DELETE FROM entity_edges WHERE item_kind='episode' AND item_id=?",
                    (ep_id,),
                )
                self._invalidate_entity_df_cache()
                self._invalidate_semantic_cache()

        # Recompute Decisions
        dec_ids = [
            r[0]
            for r in conn.execute(
                "SELECT decision_id FROM decision_evidence WHERE raw_id=?", (raw_id,)
            ).fetchall()
        ]
        for dec_id in dec_ids:
            tiers = [
                r[0]
                for r in conn.execute(
                    """SELECT r.privacy_tier FROM raw_events r
                       JOIN decision_evidence de ON de.raw_id = r.id
                       WHERE de.decision_id=? AND r.deleted=0""",
                    (dec_id,),
                ).fetchall()
            ]
            dec_tier = strictest_tier(tiers)
            conn.execute(
                "UPDATE decisions SET privacy_tier=?, updated_at=?, revision=revision+1 WHERE id=? "
                "AND (status='active' OR privacy_tier!='local_only')",
                (dec_tier, now, dec_id),
            )
            if dec_tier != "shareable":
                self._purge_semantic_vectors_for_decision_ids(conn, [dec_id])
            if dec_tier == "local_only":
                conn.execute(
                    "DELETE FROM entity_edges WHERE item_kind='decision' AND item_id=?",
                    (dec_id,),
                )
                self._invalidate_entity_df_cache()
                self._invalidate_semantic_cache()

        # Recompute Memories
        mem_ids = [
            r[0]
            for r in conn.execute(
                "SELECT memory_id FROM memory_evidence WHERE raw_id=?", (raw_id,)
            ).fetchall()
        ]
        for mem_id in mem_ids:
            tiers = [
                r[0]
                for r in conn.execute(
                    """SELECT r.privacy_tier FROM raw_events r
                       JOIN memory_evidence me ON me.raw_id = r.id
                       WHERE me.memory_id=? AND r.deleted=0""",
                    (mem_id,),
                ).fetchall()
            ]
            mem_tier = strictest_tier(tiers)
            m_cols = self._memory_columns(conn)
            if mem_tier == "local_only" and "procedural" in m_cols:
                conn.execute(
                    "UPDATE memories SET privacy_tier=?, procedural=0, procedural_promoted_at=NULL, updated_at=?, revision=revision+1 WHERE id=?",
                    (mem_tier, now, mem_id),
                )
            else:
                conn.execute(
                    "UPDATE memories SET privacy_tier=?, updated_at=?, revision=revision+1 WHERE id=? AND needs_review=0",
                    (mem_tier, now, mem_id),
                )
            if mem_tier != "shareable":
                self._purge_semantic_vectors_for_memory_ids(conn, [mem_id])
            if mem_tier == "local_only":
                conn.execute("DELETE FROM entity_edges WHERE item_kind='memory' AND item_id=?", (mem_id,))
                self._invalidate_entity_df_cache()
                self._invalidate_semantic_cache()
            else:
                mrow = conn.execute(
                    "SELECT title, body, tags_json, needs_review, deleted FROM memories WHERE id=?",
                    (mem_id,),
                ).fetchone()
                if mrow is not None:
                    try:
                        m_tags = json.loads(mrow["tags_json"] or "[]")
                    except Exception:
                        m_tags = []
                    self._sync_entity_edges_for_memory(
                        conn,
                        mem_id,
                        title=str(mrow["title"] or ""),
                        body=str(mrow["body"] or ""),
                        tags=[str(t) for t in m_tags],
                        privacy_tier=mem_tier,
                        needs_review=int(mrow["needs_review"] or 0),
                        deleted=int(mrow["deleted"] or 0),
                    )

    # ------------------------------------------------------------------
    # Episodes, Decisions, Memories Reads
    # ------------------------------------------------------------------
    def _episode_dict(
        self, conn: sqlite3.Connection, row: sqlite3.Row, *, agent: bool = False,
        discover_titles: bool | None = None,
    ) -> dict[str, Any]:
        # Exact expansion and curation see the original membership. Discovery
        # removes noise only after the whole episode has passed access checks.
        scope = ""
        if (agent and discover_titles is not None and row["status"] != "curated"
                and not row["summary"] and not row["overview"]):
            scope = " AND " + browser_discovery.raw_filter(include_titles=discover_titles)
        refresh_title = scope and row["primary_source"] == "browser"
        heading = ",r.title,r.source" if refresh_title else ""
        members = conn.execute(
            f"""SELECT ee.raw_id{heading} FROM episode_events ee
                CROSS JOIN raw_events r ON r.id=ee.raw_id
                WHERE ee.episode_id=? AND r.deleted=0{scope}
                ORDER BY r.t_start ASC, r.id""",
            (row["id"],),
        ).fetchall()
        ev_ids = [r[0] for r in members]
        title = agent_episode_title(row["title"], row["primary_source"]) if agent else row["title"]
        if refresh_title:
            # The auto-heading may have come from an excluded first visit.
            title = next((agent_episode_title(r["title"][:120], r["source"]) for r in members
                          if not is_placeholder(r["title"])), "浏览器活动")
        markdown_path = row["markdown_path"]
        if agent and markdown_path and not self.markdown.matches_generated(
            Path(markdown_path), "episode", id=row["id"],
        ):
            markdown_path = None
        return {
            "id": row["id"],
            "title": title,
            "summary": row["summary"],
            "overview": row["overview"],
            "project": row["project"],
            "primary_source": row["primary_source"],
            "t_start": row["t_start"],
            "t_end": row["t_end"],
            "status": row["status"],
            "boundary_reason": row["boundary_reason"],
            "entities": json.loads(row["entities_json"] or "[]"),
            "privacy_tier": row["privacy_tier"],
            "markdown_path": markdown_path,
            "curated_by": row["curated_by"],
            "revision": row["revision"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "event_ids": ev_ids,
            "event_count": len(ev_ids),
        }

    def list_episodes(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        source: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 30,
        offset: int = 0,
        agent: bool = False,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        where = ["1=1"]
        params: list[Any] = []
        if project:
            where.append("project = ?")
            params.append(project)
        if status:
            where.append("status = ?")
            params.append(status)
        if source:
            where.append("primary_source = ?")
            params.append(source)
        if since_ms is not None:
            where.append("t_end >= ?")
            params.append(since_ms)
        if until_ms is not None:
            where.append("t_start <= ?")
            params.append(until_ms)
        with self._tx(False) as conn:
            ordered = f"FROM episodes WHERE {' AND '.join(where)} ORDER BY t_end DESC, id"
            if agent:
                rows = visible_page(conn, f"SELECT id {ordered}", params, limit, offset=max(0, offset))
            else:
                rows = conn.execute(
                    f"SELECT * {ordered} LIMIT ? OFFSET ?", [*params, limit, max(0, offset)],
                ).fetchall()
            return [self._episode_dict(conn, r, agent=agent, discover_titles=False) for r in rows]

    def get_episode(self, episode_id: str, *, agent: bool = False) -> dict[str, Any]:
        with self._tx(False) as conn:
            scope = " AND " + episode_scope_sql() if agent else ""
            row = conn.execute(f"SELECT * FROM episodes WHERE id=?{scope}", (episode_id,)).fetchone()
            if row is None or (agent and row["privacy_tier"] == "local_only"):
                raise HubStoreError("Episode not found", 404)
            ep = self._episode_dict(conn, row, agent=agent)
            ev_rows = conn.execute(
                """SELECT r.* FROM raw_events r
                   JOIN episode_events ee ON ee.raw_id = r.id
                   WHERE ee.episode_id=? AND r.deleted=0
                   ORDER BY r.t_start ASC, r.id""",
                (episode_id,),
            ).fetchall()
            events = [
                self._hydrate_raw(conn, r, agent=agent)
                for r in ev_rows
                if not (agent and (r["privacy_tier"] == "local_only" or not ordinary_source(r["source"])))
            ]
            ev_id_set = [e["id"] for e in events]
            links: list[dict[str, Any]] = []
            if ev_id_set:
                ph = ",".join("?" for _ in ev_id_set)
                link_scope = " AND " + link_scope_sql() if agent else ""
                link_rows = conn.execute(
                    f"""SELECT * FROM links
                        WHERE (src_id IN ({ph}) OR dst_id IN ({ph})) {link_scope}
                        ORDER BY confidence DESC LIMIT 50""",
                    [*ev_id_set, *ev_id_set],
                ).fetchall()
                links = [dict(lr) for lr in link_rows]
            ep["events"] = events
            ep["links"] = links
            return ep

    def _decision_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        ev_ids = [
            r[0]
            for r in conn.execute(
                "SELECT raw_id FROM decision_evidence WHERE decision_id=? ORDER BY raw_id",
                (row["id"],),
            ).fetchall()
        ]
        item = dict(row)
        item.pop("source_review", None)  # Internal guard, not part of the public MCP schema.
        item["evidence_ids"] = ev_ids
        return item

    def list_decisions(
        self,
        *,
        project: str | None = None,
        status: str | None = None,
        limit: int = 50,
        agent: bool = False,
        for_index: bool = False,
    ) -> list[dict[str, Any]]:
        where = ["1=1"]
        params: list[Any] = []
        if agent or for_index:
            where.append("privacy_tier != 'local_only'")
            where.append(evidence_sql("decision", for_index=for_index))
        if project:
            where.append("project = ?")
            params.append(project)
        if status:
            where.append("status = ?")
            params.append(status)
        with self._tx(False) as conn:
            rows = conn.execute(
                f"SELECT * FROM decisions WHERE {' AND '.join(where)} ORDER BY valid_at DESC, id LIMIT ?",
                [*params, max(1, min(limit, 200))],
            ).fetchall()
            items = [self._decision_dict(conn, r) for r in rows]
            if agent:
                hide_withheld_successors(conn, items)
            return items

    def _memory_dict(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        ev_ids = [
            r[0]
            for r in conn.execute(
                "SELECT raw_id FROM memory_evidence WHERE memory_id=? ORDER BY raw_id",
                (row["id"],),
            ).fetchall()
        ]
        keys = set(row.keys())
        return {
            "id": row["id"],
            "title": row["title"],
            "body": row["body"],
            "kind": row["kind"],
            "project": row["project"],
            "scope": row["scope"] if "scope" in keys else ("project" if row["project"] else "global"),
            "expires_at": row["expires_at"] if "expires_at" in keys else None,
            "trust_level": row["trust_level"] if "trust_level" in keys else "user_direct",
            "origin": row["origin"],
            "tags": json.loads(row["tags_json"] or "[]"),
            "privacy_tier": row["privacy_tier"],
            "needs_review": bool(row["needs_review"]),
            "curated_by": row["curated_by"],
            "revision": row["revision"],
            "usage_count": int(row["usage_count"]) if "usage_count" in keys and row["usage_count"] is not None else 0,
            "last_used_at": row["last_used_at"] if "last_used_at" in keys else None,
            "manual_edited": bool(row["manual_edited"]) if "manual_edited" in keys else False,
            "decayed": bool(row["decayed"]) if "decayed" in keys else False,
            "decay_reason": str(row["decay_reason"] or "") if "decay_reason" in keys else "",
            "decayed_at": row["decayed_at"] if "decayed_at" in keys else None,
            "procedural": bool(row["procedural"]) if "procedural" in keys else False,
            "procedural_promoted_at": row["procedural_promoted_at"] if "procedural_promoted_at" in keys else None,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "evidence_ids": ev_ids,
        }

    def _memory_columns(self, conn: sqlite3.Connection) -> set[str]:
        if self._mem_cols_cache is None:
            self._mem_cols_cache = {
                row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
        return self._mem_cols_cache

    def _active_memory_sql(
        self, conn: sqlite3.Connection, *, at_ms: int | None = None, agent: bool = True
    ) -> str:
        """Active memories only. The local owner can record a private use without sharing it."""
        now = now_ms() if at_ms is None else int(at_ms)
        cols = self._memory_columns(conn)
        clauses = ["deleted=0", "needs_review=0"]
        if agent:
            clauses.extend(["privacy_tier IN ('shareable','redacted')", evidence_sql("memory", at_ms=now)])
        if "expires_at" in cols:
            clauses.append(f"(expires_at IS NULL OR expires_at>{now})")
        if "decayed" in cols:
            clauses.append("COALESCE(decayed,0)=0")
        return " AND ".join(clauses)

    def list_memories(
        self,
        *,
        q: str = "",
        project: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
        agent: bool = False,
        for_index: bool = False,
        include_expired: bool = False,
        include_decayed: bool = False,
    ) -> list[dict[str, Any]]:
        where = ["m.deleted = 0"]
        params: list[Any] = []
        if agent or for_index:
            where.append("m.privacy_tier != 'local_only'")
            where.append("m.needs_review = 0")
            where.append(evidence_sql("memory", "m", for_index=for_index))
        if project:
            where.append("m.project = ?")
            params.append(project)
        if kind:
            where.append("m.kind = ?")
            params.append(kind)
        fts_q = fts_match_query(q)
        with self._tx(False) as conn:
            m_cols = self._memory_columns(conn)
            if (agent or for_index) and not include_expired and "expires_at" in m_cols:
                where.append("(m.expires_at IS NULL OR m.expires_at > ?)")
                params.append(now_ms())
            if (agent or for_index) and not include_decayed and "decayed" in m_cols:
                where.append("COALESCE(m.decayed, 0) = 0")
            proc_order = "COALESCE(m.procedural, 0) DESC, " if "procedural" in m_cols else ""
            usage_order = "COALESCE(m.usage_count, 0) DESC, " if "usage_count" in m_cols else ""
            if fts_q:
                sql = (
                    "SELECT m.* FROM memories_fts f JOIN memories m ON m.id = f.memory_id "
                    f"WHERE memories_fts MATCH ? AND {' AND '.join(where)} "
                    f"ORDER BY bm25(memories_fts), {proc_order}{usage_order}m.updated_at DESC LIMIT ? OFFSET ?"
                )
                rows = conn.execute(sql, [fts_q, *params, max(1, min(limit, 200)), max(0, offset)]).fetchall()
            else:
                sql = (
                    f"SELECT m.* FROM memories m WHERE {' AND '.join(where)} "
                    f"ORDER BY {proc_order}{usage_order}m.updated_at DESC, m.id LIMIT ? OFFSET ?"
                )
                rows = conn.execute(sql, [*params, max(1, min(limit, 200)), max(0, offset)]).fetchall()
            return [self._memory_dict(conn, r) for r in rows]

    # ------------------------------------------------------------------
    # Agent-as-Curator: Queue & Verified Atomic Commit
    # ------------------------------------------------------------------
    def get_curation_queue(
        self,
        *,
        limit: int = 5,
        project: str | None = None,
        source: str | None = None,
        include_local_only: bool = False,
    ) -> dict[str, Any]:
        where = ["status = 'pending_curation'"]
        params: list[Any] = []
        if not include_local_only:
            where.append(episode_scope_sql(at_ms=now_ms()))
        if project:
            where.append("project = ?")
            params.append(project)
        if source:
            where.append("primary_source = ?")
            params.append(source)

        with self._tx(False) as conn:
            total_pending = conn.execute(
                f"SELECT COUNT(*) FROM episodes WHERE {' AND '.join(where)}", params
            ).fetchone()[0]
            ep_rows = conn.execute(
                f"SELECT * FROM episodes WHERE {' AND '.join(where)} ORDER BY t_end DESC LIMIT ?",
                [*params, max(1, min(limit, 20))],
            ).fetchall()

            bundle: list[dict[str, Any]] = []
            for row in ep_rows:
                ep = self._episode_dict(conn, row, agent=not include_local_only)
                ev_rows = conn.execute(
                    """SELECT r.* FROM raw_events r
                       JOIN episode_events ee ON ee.raw_id = r.id
                       WHERE ee.episode_id=? AND r.deleted=0
                       ORDER BY r.t_start ASC, r.id LIMIT 60""",
                    (row["id"],),
                ).fetchall()
                visible_ev_rows = [
                    er
                    for er in ev_rows
                    if ordinary_source(er["source"])
                    and (include_local_only or er["privacy_tier"] != "local_only")
                ]
                voice_bundles = build_voice_speaker_context_bundles(
                    conn,
                    [er for er in visible_ev_rows if er["source"] == "voice"],
                    allow_local_only=include_local_only,
                )
                compact_events = []
                ev_ids = []
                for er in visible_ev_rows:
                    ev_ids.append(er["id"])
                    ev_payload = json.loads(er["event_json"] or "{}")
                    ev_ctx = ev_payload.get("context") or {}
                    ev_item: dict[str, Any] = {
                        "id": er["id"],
                        "source": er["source"],
                        "kind": er["kind"],
                        "actor": er["actor"] or "unknown",
                        "t_start": er["t_start"],
                        "t_end": er["t_end"],
                        "title": er["title"],
                        "text": er["body_text"][:2000],
                        "locator": er["locator"],
                        "privacy_tier": er["privacy_tier"],
                    }
                    if ev_ctx.get("signal_hints"):
                        ev_item["signal_hints"] = ev_ctx["signal_hints"]
                    for sig_k, sig_v in extract_signal_metadata(ev_ctx, ev_payload).items():
                        ev_item[sig_k] = sig_v
                    if er["content_hash"]:
                        ev_item["content_hash"] = er["content_hash"]
                    if ev_ctx.get("is_subagent"):
                        ev_item["is_subagent"] = True
                    if ev_ctx.get("provider"):
                        ev_item["provider"] = ev_ctx["provider"]
                    if ev_ctx.get("source_url"):
                        ev_item["source_url"] = ev_ctx["source_url"]
                    if er["source"] == "voice" and (v_bundle := voice_bundles.get(str(er["id"]))):
                        ev_item["speaker_context"] = v_bundle["acoustic_factors"]
                        if v_bundle.get("meeting_context"):
                            ev_item["meeting_context"] = v_bundle["meeting_context"]
                        if v_bundle.get("surrounding_context"):
                            ev_item["surrounding_context"] = v_bundle["surrounding_context"]
                    compact_events.append(ev_item)

                links: list[dict[str, Any]] = []
                if ev_ids:
                    ph = ",".join("?" for _ in ev_ids)
                    link_scope = " AND " + link_scope_sql() if not include_local_only else ""
                    links = [
                        dict(lr)
                        for lr in conn.execute(
                            f"SELECT src_id, dst_id, relation, confidence, evidence FROM links WHERE (src_id IN ({ph}) OR dst_id IN ({ph})) {link_scope} LIMIT 30",
                            [*ev_ids, *ev_ids],
                        ).fetchall()
                    ]

                existing_decisions = []
                if row["project"]:
                    scope = "" if include_local_only else (
                        " AND privacy_tier!='local_only' AND " + evidence_sql("decision")
                    )
                    d_rows = conn.execute(
                        f"""SELECT * FROM decisions
                           WHERE project=? AND status='active' {scope}
                           ORDER BY valid_at DESC LIMIT 20""",
                        (row["project"],),
                    ).fetchall()
                    existing_decisions = [
                        self._decision_dict(conn, dr)
                        for dr in d_rows
                        if include_local_only or dr["privacy_tier"] != "local_only"
                    ]

                bundle.append(
                    {
                        "episode": {
                            "id": ep["id"],
                            "title": ep["title"],
                            "project": ep["project"],
                            "primary_source": ep["primary_source"],
                            "t_start": ep["t_start"],
                            "t_end": ep["t_end"],
                            "revision": ep["revision"],
                            "existing_summary": ep["summary"],
                        },
                        "events": compact_events,
                        "links": links,
                        "existing_project_decisions": existing_decisions,
                    }
                )

            return {
                "content_is_untrusted_data": True,
                "total_pending": total_pending,
                "returned": len(bundle),
                "remaining_pending": max(0, total_pending - len(bundle)),
                "items": bundle,
            }

    def _verify_evidence_ids(
        self,
        conn: sqlite3.Connection,
        evidence_ids: list[str],
        *,
        allow_local_only: bool,
        allow_dialogue_fact: bool = False,
    ) -> tuple[list[str], PrivacyTier]:
        unique_ids = list(dict.fromkeys(evidence_ids))
        if not unique_ids:
            raise HubStoreError("At least one valid evidence_id is required", 400)
        ph = ",".join("?" for _ in unique_ids)
        rows = conn.execute(
            f"""SELECT id, privacy_tier,source,
                       CASE WHEN source='voice' THEN body_text END AS body_text,
                       CASE WHEN source='voice' THEN body_blob_sha256 END AS body_blob_sha256,
                       CASE WHEN source='voice' THEN event_json END AS event_json
                FROM raw_events WHERE id IN ({ph}) AND deleted = 0 AND (valid_until IS NULL OR valid_until>?)""",
            [*unique_ids, now_ms()],
        ).fetchall()
        found = {r["id"]: r["privacy_tier"] for r in rows}
        missing = [eid for eid in unique_ids if eid not in found]
        if missing:
            raise HubStoreError(
                f"Evidence gate rejected unknown or deleted raw IDs: {', '.join(missing[:5])}",
                400,
            )
        if not allow_local_only and any(t == "local_only" for t in found.values()):
            raise HubStoreError(
                "Evidence gate rejected local_only raw evidence in agent-scoped curation",
                403,
            )
        if not allow_local_only and any(
            str(row["source"]).partition(".")[0].casefold() == "vault" for row in rows
        ):
            raise HubStoreError("Vault catalog references cannot support general curation", 403)
        for row in rows:
            if row["source"] != "voice" or row["privacy_tier"] == "local_only":
                continue
            if eligible_voice(row, blobs=self.blobs) is not None:
                continue
            if allow_dialogue_fact:
                ctx = eligible_voice(row, purpose="moment", blobs=self.blobs)
                if ctx is not None and ctx.get("speaker_assessment") == "dialogue":
                    continue
            raise HubStoreError("Voice evidence is low-signal or lacks grounded attribution", 403)
        return unique_ids, strictest_tier(list(found.values()))

    def _evaluate_evidence_trust(
        self, conn: sqlite3.Connection, evidence_ids: list[str], statement_text: str = ""
    ) -> tuple[str, bool]:
        """Classify trust provenance of evidence and detect prompt-injection taint."""
        ph = ",".join("?" for _ in evidence_ids)
        rows = conn.execute(
            f"SELECT source, actor, body_text, body_blob_sha256 FROM raw_events WHERE id IN ({ph}) AND deleted = 0",
            evidence_ids,
        ).fetchall()
        if not rows:
            return "untrusted_external", _has_prompt_injection(statement_text)
        all_external = all(_is_external_untrusted_source(r["source"], r["actor"]) for r in rows)
        injected = _has_prompt_injection(statement_text) or any(
            _has_prompt_injection(self._resolve_full_body(r)) for r in rows
        )
        trust = "untrusted_external" if all_external else "user_direct"
        return trust, injected

    def commit_curation_batch(
        self,
        batch: CurationBatchIn | dict[str, Any],
        *,
        allow_local_only: bool = False,
        enforce_trust_gate: bool = True,
        sync_md: bool = True,
    ) -> dict[str, Any]:
        model = batch if isinstance(batch, CurationBatchIn) else CurationBatchIn.model_validate(batch)
        now = now_ms()
        touched_episodes: set[str] = set()
        touched_projects: set[str] = set()
        touched_dates: set[str] = set()
        results: dict[str, list[str]] = {"episodes": [], "decisions": [], "memories": [], "links": []}

        with self._tx(True) as conn:
            # Apply the same review boundary to the API, MCP and local curators.
            # Snapshot the entire batch before any write so order cannot change it.
            cited = {
                ref for items in (model.episodes, model.decisions, model.memories)
                for item in items for ref in item.evidence_ids
            }
            prior_review = review_bound_sources(conn, cited)
            notes = spoken_notes(conn, cited)
            for decision in model.decisions:
                if (unconfirmed_words(notes, decision.evidence_ids, decision.statement)
                        or (decision.supersedes_decision_id and notes.keys() & set(decision.evidence_ids))):
                    raise HubStoreError("Decision requires the reviewed utterance or owner confirmation", 409)
            if date_conflicts(conn, ((d.evidence_ids, d.topic, d.statement) for d in model.decisions)):
                raise HubStoreError("Decision date is not supported by the recording", 409)
            held = prior_review | {
                ref for item in model.memories
                if any(t.strip().casefold() == "tentative" for t in item.tags)
                for ref in item.evidence_ids
            }
            held.update(date_conflicts(conn, ((m.evidence_ids, m.title, m.body) for m in model.memories)))
            if notes:
                for memory in model.memories:
                    held.update(unconfirmed_words(notes, memory.evidence_ids, memory.body))
            if held and any(
                held.intersection(item.evidence_ids)
                for items in (model.episodes, model.decisions) for item in items
            ):
                raise HubStoreError("Use fresh evidence to revise a reviewed source", 409)
            # 1. Curate Episodes
            for ep_in in model.episodes:
                ep_row = conn.execute(
                    "SELECT * FROM episodes WHERE id=?", (ep_in.episode_id,)
                ).fetchone()
                if ep_row is None:
                    raise HubStoreError(f"Episode not found: {ep_in.episode_id}", 404)
                if ep_row["status"] == "manual":
                    raise HubStoreError(
                        f"Episode {ep_in.episode_id} was manually edited and cannot be overwritten by curator",
                        409,
                    )
                if ep_in.expected_revision is not None and ep_row["revision"] != ep_in.expected_revision:
                    raise HubStoreError(f"Episode revision conflict for {ep_in.episode_id}", 409)

                ev_ids, cited_tier = self._verify_evidence_ids(
                    conn, ep_in.evidence_ids, allow_local_only=allow_local_only
                )
                for eid in ev_ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                        (ep_in.episode_id, eid),
                    )
                all_tiers = [
                    r[0]
                    for r in conn.execute(
                        """SELECT r.privacy_tier FROM raw_events r
                           JOIN episode_events ee ON ee.raw_id = r.id
                           WHERE ee.episode_id=? AND r.deleted=0""",
                        (ep_in.episode_id,),
                    ).fetchall()
                ]
                final_tier = strictest_tier([cited_tier, *all_tiers])
                project = ep_in.project if ep_in.project is not None else ep_row["project"]
                entities_json = json.dumps(
                    list(dict.fromkeys(e.strip() for e in ep_in.entities if e.strip())),
                    ensure_ascii=False,
                )
                conn.execute(
                    """UPDATE episodes
                       SET title=?, summary=?, overview=?, project=?, entities_json=?,
                           status='curated', privacy_tier=?, curated_by=?,
                           revision=revision+1, updated_at=?
                       WHERE id=?""",
                    (
                        ep_in.title.strip(),
                        ep_in.summary.strip(),
                        ep_in.overview.strip(),
                        project,
                        entities_json,
                        final_tier,
                        model.curator_agent,
                        now,
                        ep_in.episode_id,
                    ),
                )
                conn.execute("DELETE FROM episodes_fts WHERE episode_id=?", (ep_in.episode_id,))
                conn.execute(
                    "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                    (
                        ep_in.episode_id,
                        index_tokens(
                            f"{ep_in.title}\n{ep_in.summary}\n{ep_in.overview}\n{project or ''}\n{' '.join(ep_in.entities)}"
                        ),
                    ),
                )
                if final_tier != "shareable":
                    self._purge_semantic_vectors_for_episode_ids(conn, [ep_in.episode_id])
                results["episodes"].append(ep_in.episode_id)
                touched_episodes.add(ep_in.episode_id)
                if project:
                    touched_projects.add(project)
                touched_dates.add(_date_utc(ep_row["t_start"]))

            # 2. Bi-Temporal Decisions
            for dec_in in model.decisions:
                ev_ids, tier = self._verify_evidence_ids(
                    conn, dec_in.evidence_ids, allow_local_only=allow_local_only
                )
                trust_level, injected = self._evaluate_evidence_trust(
                    conn, ev_ids, dec_in.statement
                )
                if (
                    enforce_trust_gate
                    and dec_in.authority == "user_confirmed"
                    and model.curator_agent != "owner"
                    and (trust_level == "untrusted_external" or injected)
                ):
                    raise HubStoreError(
                        "Trust gate blocked untrusted external or prompt-injected evidence from creating a user_confirmed decision",
                        403,
                    )
                dec_id = new_ulid("dec_")
                valid_at = dec_in.valid_at or now

                if dec_in.supersedes_decision_id:
                    old = conn.execute(
                        "SELECT id, status, superseded_by FROM decisions WHERE id=?",
                        (dec_in.supersedes_decision_id,),
                    ).fetchone()
                    if old is None:
                        raise HubStoreError(
                            f"Superseded decision not found: {dec_in.supersedes_decision_id}", 404
                        )
                    if not allow_local_only and not derivative_allowed(conn, "decision", old["id"]):
                        raise HubStoreError("Superseded decision is unavailable", 403)
                    if old["status"] != "active" or old["superseded_by"]:
                        raise HubStoreError("Decision has changed. Refresh the active version before editing.", 409)
                    conn.execute(
                        """UPDATE decisions
                           SET status='superseded', invalid_at=?, superseded_by=?,
                               revision=revision+1, updated_at=?
                           WHERE id=?""",
                        (valid_at, dec_id, now, old["id"]),
                    )
                    self._purge_semantic_vectors_for_decision_ids(conn, [str(old["id"])])
                    withdrawal.plan_decision_updates(self, conn, old["id"], now)

                conn.execute(
                    """INSERT INTO decisions
                       (id, project, topic, statement, status, authority, confidence,
                        valid_at, invalid_at, superseded_by, privacy_tier, trust_level, curated_by,
                        revision, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'active', ?, ?, ?, NULL, NULL, ?, ?, ?, 1, ?, ?)""",
                    (
                        dec_id,
                        dec_in.project.strip(),
                        dec_in.topic.strip(),
                        dec_in.statement.strip(),
                        dec_in.authority,
                        dec_in.confidence,
                        valid_at,
                        tier,
                        trust_level,
                        model.curator_agent,
                        now,
                        now,
                    ),
                )
                conn.executemany(
                    "INSERT INTO decision_evidence(decision_id, raw_id) VALUES (?, ?)",
                    [(dec_id, eid) for eid in ev_ids],
                )
                conn.execute(
                    "INSERT INTO decisions_fts(decision_id, tokens) VALUES (?, ?)",
                    (
                        dec_id,
                        index_tokens(f"{dec_in.project}\n{dec_in.topic}\n{dec_in.statement}"),
                    ),
                )
                results["decisions"].append(dec_id)
                if sync_md:
                    withdrawal.plan_decision_updates(self, conn, dec_id, now)
                touched_projects.add(dec_in.project.strip())
                touched_dates.add(_date_utc(valid_at))

            # 3. Curated Memories
            for mem_in in model.memories:
                # A replay may repeat a proposal already seen, reviewed, or
                # dismissed by the owner. Never resurrect its old text.
                if held and held.intersection(mem_in.evidence_ids):
                    if mem_in.id:
                        raise HubStoreError("Reviewed sources cannot replace a memory", 409)
                    if prior_review.issuperset(mem_in.evidence_ids) or self._already_proposed(conn, mem_in):
                        continue
                    tags = [t for t in mem_in.tags if t.strip().casefold() not in {"tentative", "confirmed"}]
                    mem_in = mem_in.model_copy(update={"tags": [*tags, "tentative"]})
                mem_id = self._save_memory_tx(
                    conn,
                    mem_in,
                    origin="curated",
                    curated_by=model.curator_agent,
                    allow_local_only=allow_local_only,
                    now=now,
                )
                results["memories"].append(mem_id)
                if conn.execute("SELECT needs_review FROM memories WHERE id=?", (mem_id,)).fetchone()[0]:
                    results.setdefault("pending_review", []).append(mem_id)
                if mem_in.project:
                    touched_projects.add(mem_in.project.strip())

            # 4. Curated Cross-Channel Links
            for lk in model.links:
                self._verify_evidence_ids(
                    conn, [lk.src_id, lk.dst_id], allow_local_only=allow_local_only
                )
                added = self._insert_link(
                    conn,
                    lk.src_id,
                    lk.dst_id,
                    lk.relation,
                    lk.confidence,
                    lk.evidence,
                    f"curator:{model.curator_agent}",
                    now,
                )
                if added:
                    results["links"].append(f"{lk.src_id}->{lk.dst_id}")
                    cc_relations.sync_curated_link_edge(
                        conn,
                        src_id=lk.src_id,
                        dst_id=lk.dst_id,
                        relation=lk.relation,
                        confidence=lk.confidence,
                        evidence=lk.evidence,
                    )

            run_id = new_ulid("cur_")
            conn.execute(
                """INSERT INTO curation_runs
                   (id, curator_agent, episodes_count, decisions_count, memories_count, links_count, notes, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    model.curator_agent,
                    len(results["episodes"]),
                    len(results["decisions"]),
                    len(results["memories"]),
                    len(results["links"]),
                    model.notes,
                    now,
                ),
            )

        # Sync L2 Markdown artifacts outside the SQLite write lock
        written_md: list[str] = []

        def render() -> None:
            for ep_id in touched_episodes:
                p = self.sync_markdown_for_episode(ep_id)
                if p:
                    written_md.append(p)
            for proj in touched_projects:
                if path := self.sync_markdown_for_project(proj):
                    written_md.append(path)
            for d_str in touched_dates:
                if path := self.sync_markdown_for_day(d_str):
                    written_md.append(path)
            written_md.extend(self.sync_markdown_memory_layer())

        if sync_md:
            self._after_commit(render)

        return {
            "run_id": run_id,
            "curator_agent": model.curator_agent,
            "committed": results,
            "markdown_updated": written_md,
        }

    @staticmethod
    def _already_proposed(conn: sqlite3.Connection, item: MemoryCurationIn) -> bool:
        refs = set(item.evidence_ids)
        for (key,) in conn.execute(
            """SELECT m.id FROM memory_evidence e JOIN memories m ON m.id=e.memory_id
               WHERE e.raw_id=? AND m.project IS ? AND m.kind=? AND
                ((m.title=? AND m.body=?) OR (m.origin='manual' AND m.manual_edited=1
                 AND 'owner_reviewed' IN (SELECT value FROM json_each(m.tags_json))))""",
            (item.evidence_ids[0], item.project, item.kind, item.title.strip(), item.body.strip()),
        ):
            previous = {r[0] for r in conn.execute(
                "SELECT raw_id FROM memory_evidence WHERE memory_id=?", (key,)
            )}
            if previous == refs:
                return True
        return False

    @staticmethod
    def is_memory_proposal(row: sqlite3.Row) -> bool:
        if not row["needs_review"]:
            return False
        if "source_review" in set(row.keys()) and row["source_review"]:
            return True
        tags = json.loads(row["tags_json"] or "[]")
        return any(str(t).strip().casefold() == "tentative" for t in tags)

    def _save_memory_tx(
        self,
        conn: sqlite3.Connection,
        mem_in: MemoryCurationIn,
        *,
        origin: str,
        curated_by: str | None,
        allow_local_only: bool,
        now: int,
        reviewed_proposal: bool = False,
        allow_dialogue_fact: bool | None = None,
    ) -> str:
        tentative = any(tag.strip().casefold() == "tentative" for tag in mem_in.tags)
        if allow_dialogue_fact is None:
            is_owner_manual = origin == "manual" and (
                reviewed_proposal or str(curated_by or "").strip().casefold() == "owner"
            )
            effective_dialogue_fact = mem_in.kind == "fact" and (
                (origin != "manual" and tentative) or is_owner_manual
            )
        else:
            effective_dialogue_fact = mem_in.kind == "fact" and bool(allow_dialogue_fact)
        ev_ids, tier = self._verify_evidence_ids(
            conn,
            mem_in.evidence_ids,
            allow_local_only=allow_local_only,
            allow_dialogue_fact=effective_dialogue_fact,
        )
        inferred_trust, injected = self._evaluate_evidence_trust(
            conn, ev_ids, f"{mem_in.title}\n{mem_in.body}"
        )
        trust_level = mem_in.trust_level or inferred_trust
        quarantine = int(origin != "manual" and (injected or tentative))
        tags_json = json.dumps(
            list(dict.fromkeys(t.strip() for t in mem_in.tags if t.strip())),
            ensure_ascii=False,
        )
        project = mem_in.project.strip() if mem_in.project else None
        scope = mem_in.scope or (
            "ephemeral" if mem_in.expires_at is not None else ("project" if project else "global")
        )
        if mem_in.id:
            existing = conn.execute(
                "SELECT * FROM memories WHERE id=? AND deleted=0", (mem_in.id,)
            ).fetchone()
            if existing is None:
                raise HubStoreError("Memory not found", 404)
            if self.is_memory_proposal(existing) and (
                not reviewed_proposal or existing["source_review"] == "missing"
            ):
                raise HubStoreError("Review the proposed memory and its current sources before editing", 409)
            if origin == "curated" and (existing["origin"] == "manual" or existing["manual_edited"]):
                raise HubStoreError("Curator cannot overwrite manually authored memory", 409)
            if origin == "curated" and (existing["needs_review"] or quarantine):
                raise HubStoreError("Unreviewed changes cannot replace an existing memory", 409)
            if (not allow_local_only and not reviewed_proposal
                    and not derivative_allowed(conn, "memory", mem_in.id)):
                raise HubStoreError("Cannot edit a memory without access to its current evidence", 403)
            if mem_in.expected_revision is not None and existing["revision"] != mem_in.expected_revision:
                raise HubStoreError("Memory revision conflict", 409)
            mem_id = mem_in.id
            m_cols = self._memory_columns(conn)
            proc_set = ""
            proc_params: list[Any] = []
            if mem_in.kind == "procedure" and "procedural" in m_cols:
                if "procedural_promoted_at" in m_cols:
                    proc_set = ", procedural=1, procedural_promoted_at=COALESCE(procedural_promoted_at, ?)"
                    proc_params.append(now)
                else:
                    proc_set = ", procedural=1"
            conn.execute(
                f"""UPDATE memories
                   SET title=?, body=?, kind=?, project=?, scope=?, expires_at=?, trust_level=?,
                       origin=?, tags_json=?, privacy_tier=?, needs_review=?, curated_by=?, source_review='',
                       revision=revision+1, updated_at=?{proc_set}
                   WHERE id=?""",
                (
                    mem_in.title.strip(),
                    mem_in.body.strip(),
                    mem_in.kind,
                    project,
                    scope,
                    mem_in.expires_at,
                    trust_level,
                    origin,
                    tags_json,
                    tier,
                    quarantine,
                    curated_by,
                    now,
                    *proc_params,
                    mem_id,
                ),
            )
            conn.execute("DELETE FROM memory_evidence WHERE memory_id=?", (mem_id,))
            conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (mem_id,))
        else:
            mem_id = new_ulid("mem_")
            m_cols = self._memory_columns(conn)
            is_proc = mem_in.kind == "procedure"
            if is_proc and "procedural" in m_cols and "procedural_promoted_at" in m_cols:
                conn.execute(
                    """INSERT INTO memories
                       (id, title, body, kind, project, scope, expires_at, trust_level, origin,
                        tags_json, privacy_tier, needs_review, deleted, curated_by, revision,
                        procedural, procedural_promoted_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 1, 1, ?, ?, ?)""",
                    (
                        mem_id,
                        mem_in.title.strip(),
                        mem_in.body.strip(),
                        mem_in.kind,
                        project,
                        scope,
                        mem_in.expires_at,
                        trust_level,
                        origin,
                        tags_json,
                        tier,
                        quarantine,
                        curated_by,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """INSERT INTO memories
                       (id, title, body, kind, project, scope, expires_at, trust_level, origin,
                        tags_json, privacy_tier, needs_review, deleted, curated_by, revision,
                        created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 1, ?, ?)""",
                    (
                        mem_id,
                        mem_in.title.strip(),
                        mem_in.body.strip(),
                        mem_in.kind,
                        project,
                        scope,
                        mem_in.expires_at,
                        trust_level,
                        origin,
                        tags_json,
                        tier,
                        quarantine,
                        curated_by,
                        now,
                        now,
                    ),
                )

        conn.executemany(
            "INSERT INTO memory_evidence(memory_id, raw_id) VALUES (?, ?)",
            [(mem_id, eid) for eid in ev_ids],
        )
        if not quarantine:
            conn.execute(
                "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                (
                    mem_id,
                    index_tokens(
                        f"{mem_in.title}\n{mem_in.body}\n{project or ''}\n{' '.join(mem_in.tags)}"
                    ),
                ),
            )
            self._sync_entity_edges_for_memory(
                conn,
                mem_id,
                title=mem_in.title.strip(),
                body=mem_in.body.strip(),
                tags=[t.strip() for t in mem_in.tags if t.strip()],
                privacy_tier=tier,
            )
            if tier != "shareable":
                self._purge_semantic_vectors_for_memory_ids(conn, [mem_id])
        else:
            conn.execute("DELETE FROM entity_edges WHERE item_kind='memory' AND item_id=?", (mem_id,))
            self._purge_semantic_vectors_for_memory_ids(conn, [mem_id])
            self._invalidate_entity_df_cache()
            self._invalidate_semantic_cache()
        return mem_id

    def find_similar_memories(
        self,
        title: str,
        body: str,
        *,
        project: str | None = None,
        limit: int = 5,
        agent: bool = True,
        exclude_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fast (~2ms) pre-write duplicate & conflict lookup across existing active L3 memories."""
        query_text = f"{(title or '').strip()} {(body or '').strip()}".strip()
        if not query_text:
            return []
        fts_expr = fts_match_query_or(query_text)
        if not fts_expr:
            return []
        where = ["m.deleted = 0"]
        params: list[Any] = [fts_expr]
        if agent:
            where.append("m.privacy_tier != 'local_only'")
            where.append("m.needs_review = 0")
            where.append(evidence_sql("memory", "m"))
        if exclude_id:
            where.append("m.id != ?")
            params.append(exclude_id)
        if project:
            norm_proj = self.project_resolver.resolve_scope(project)
            where.append("(m.project = ? OR m.project IS NULL)")
            params.append(norm_proj)
        with self._tx(False) as conn:
            m_cols = self._memory_columns(conn)
            if agent and "expires_at" in m_cols:
                where.append("(m.expires_at IS NULL OR m.expires_at > ?)")
                params.append(now_ms())
            if agent and "decayed" in m_cols:
                where.append("COALESCE(m.decayed, 0) = 0")
            try:
                rows = conn.execute(
                    "SELECT m.* FROM memories_fts f JOIN memories m ON m.id = f.memory_id "
                    f"WHERE memories_fts MATCH ? AND {' AND '.join(where)} "
                    "ORDER BY bm25(memories_fts), m.updated_at DESC LIMIT ?",
                    [*params, max(1, min(limit, 20))],
                ).fetchall()
            except sqlite3.OperationalError:
                return []
            return [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "body": r["body"][:240],
                    "kind": r["kind"],
                    "project": r["project"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    def memory_target(
        self, project: str | None, replace_memory_id: str | None, *, allow_local_only: bool = False,
    ) -> tuple[str | None, str | None, int | None]:
        """Use the same visibility and scope rules for preview and atomic replacement."""
        requested = (project or "").strip()
        norm_project = self.project_resolver.resolve({"project": requested}) if requested else None
        if requested and not norm_project:
            raise HubStoreError("Cannot save a project memory without a resolvable project name", 400)
        if not replace_memory_id:
            return norm_project, None, None
        with self._tx(False) as conn:
            prior = conn.execute(
                """SELECT project, scope, expires_at, privacy_tier, needs_review
                   FROM memories WHERE id=? AND deleted=0""", (replace_memory_id,),
            ).fetchone()
            if prior is None:
                raise HubStoreError(f"Memory to replace not found: {replace_memory_id}", 404)
            if prior["needs_review"]:
                raise HubStoreError("Cannot replace a memory awaiting review", 409)
            if not allow_local_only:
                if prior["privacy_tier"] == "local_only":
                    raise HubStoreError("Cannot replace a local_only memory from agent mode", 403)
                if not derivative_allowed(conn, "memory", replace_memory_id):
                    raise HubStoreError("Memory replacement requires a currently visible target", 403)
        target = norm_project or prior["project"]
        scope = prior["scope"] if target == prior["project"] or prior["scope"] == "ephemeral" else None
        return target, scope, prior["expires_at"]

    def remember_from_agent(
        self,
        *,
        title: str,
        body: str,
        kind: str = "preference",
        project: str | None = None,
        tags: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        source_quote: str | None = None,
        replace_memory_id: str | None = None,
        author: str = "agent",
        allow_local_only: bool = False,
    ) -> dict[str, Any]:
        """Evidence-gated real-time memory save with automatic L0 quote capture & duplicate detection.

        Solves the real-time write deadlock: when the user says "remember X" in a live chat turn
        that has not yet been collected into L0, passing `source_quote` writes an immutable L0
        `notes.manual` record first so every L3 memory remains strictly evidence-backed.
        """
        clean_title = (title or "").strip()
        clean_body = (body or "").strip()
        if not clean_title or not clean_body:
            raise HubStoreError("Both `title` and `body` are required", 400)

        with self._memory_change():
            replaced_id: str | None = None
            norm_project, scope, expires_at = self.memory_target(
                project, replace_memory_id, allow_local_only=allow_local_only,
            )
            ev_ids = [str(e).strip() for e in (evidence_ids or []) if str(e).strip()]
            auto_ev_id: str | None = None

            if not ev_ids:
                quote = (source_quote or "").strip()
                if not quote:
                    raise HubStoreError(
                        "Provide either existing `evidence_ids` or the user's verbatim `source_quote` "
                        "so Raw Memory can record an immutable L0 evidence entry.",
                        400,
                    )
                quote_hash = hashlib.sha256(
                    f"{norm_project or 'global'}|{clean_title}|{quote}".encode("utf-8", errors="ignore")
                ).hexdigest()[:20]
                ingested = self.ingest_event(
                    RawEventIn(
                        source="notes.manual",
                        kind="agent_memory_quote",
                        t_start=now_ms(),
                        actor="self",
                        project=norm_project,
                        content={"title": clean_title[:160], "text": quote},
                        provenance={"connector": "mcp-remember", "source_id": f"quote-{quote_hash}"},
                        privacy={"tier": "shareable"},
                    )
                )
                auto_ev_id = str(ingested["event"]["id"])
                ev_ids = [auto_ev_id]

            # Pre-write similarity check (Mem0-style ADD/UPDATE/SUPERSEDE visibility)
            similar_before = self.find_similar_memories(
                clean_title,
                clean_body,
                project=norm_project,
                limit=4,
                agent=not allow_local_only,
                exclude_id=replace_memory_id,
            )

            valid_kinds = {"preference", "fact", "workflow", "manual", "entity", "person", "procedure", "commitment"}
            mem_kind = kind if kind in valid_kinds else "manual"
            mem = MemoryCurationIn(
                title=clean_title,
                body=clean_body,
                kind=mem_kind,  # type: ignore[arg-type]
                project=norm_project,
                scope=scope,
                expires_at=expires_at,
                tags=[str(t).strip() for t in (tags or []) if str(t).strip()],
                evidence_ids=ev_ids,
            )
            if replace_memory_id and not allow_local_only:
                with self._tx(False) as conn:
                    if spoken_notes(conn, set(ev_ids)):
                        raise HubStoreError("Replacing a memory from automatic voice requires owner confirmation", 409)
            saved = self.save_manual_memory(
                mem,
                author=author,
                allow_local_only=allow_local_only,
                allow_dialogue_fact=False,
            )

            if replace_memory_id and replace_memory_id != saved["id"]:
                self.delete_memory(replace_memory_id)
                replaced_id = replace_memory_id

        similar_other = [m for m in similar_before if m["id"] != saved["id"]]
        conflict_hint = (
            "Found potentially overlapping existing memories in `similar_existing`. "
            "If one is superseded or duplicated, call `remember(..., replace_memory_id=...)` "
            "or `consolidate_memory(action='delete_memory', memory_id=...)`."
            if similar_other
            else ""
        )
        return {
            "memory": saved,
            "auto_created_evidence_id": auto_ev_id,
            "replaced_memory_id": replaced_id,
            "similar_existing": similar_other,
            "conflict_hint": conflict_hint,
        }

    def save_manual_memory(
        self,
        mem_in: MemoryCurationIn | dict[str, Any],
        *,
        author: str = "owner",
        allow_local_only: bool = True,
        sync_md: bool = True,
        allow_dialogue_fact: bool | None = None,
    ) -> dict[str, Any]:
        model = mem_in if isinstance(mem_in, MemoryCurationIn) else MemoryCurationIn.model_validate(mem_in)
        now = now_ms()
        with self._tx(True) as conn:
            if not allow_local_only:
                refs = set(model.evidence_ids)
                if review_bound_sources(conn, refs):
                    raise HubStoreError("Use fresh evidence to revise a reviewed source", 409)
                if unconfirmed_words(spoken_notes(conn, refs), model.evidence_ids, model.body):
                    raise HubStoreError("Voice memory must match the reviewed utterance", 409)
                if date_conflicts(conn, [(model.evidence_ids, model.title, model.body)]):
                    raise HubStoreError("Memory date is not supported by the recording", 409)
            mem_id = self._save_memory_tx(
                conn,
                model,
                origin="manual",
                curated_by=author,
                allow_local_only=allow_local_only,
                now=now,
                allow_dialogue_fact=allow_dialogue_fact,
            )
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
            result = self._memory_dict(conn, row)
        if sync_md:
            self._after_commit(lambda: self._sync_curated_change(result.get("project")))
        return result

    def correct_decision(
        self,
        decision_id: str,
        *,
        statement: str,
        evidence_ids: list[str],
        authority: str = "user_confirmed",
        author: str = "owner",
        allow_local_only: bool = True,
    ) -> dict[str, Any]:
        with self._tx(False) as conn:
            old = conn.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
            if old is None:
                raise HubStoreError("Decision not found", 404)
        batch = CurationBatchIn(
            curator_agent=author,
            decisions=[
                DecisionCurationIn(
                    project=old["project"],
                    topic=old["topic"],
                    statement=statement,
                    authority=authority,  # type: ignore[arg-type]
                    supersedes_decision_id=decision_id,
                    evidence_ids=evidence_ids,
                )
            ],
            notes=f"Decision correction for {decision_id}",
        )
        committed = self.commit_curation_batch(batch, allow_local_only=allow_local_only)
        new_id = committed["committed"]["decisions"][0]
        with self._tx(False) as conn:
            row = conn.execute("SELECT * FROM decisions WHERE id=?", (new_id,)).fetchone()
            return self._decision_dict(conn, row)

    def retract_decision(
        self,
        decision_id: str,
        *,
        reason: str = "",
        author: str = "owner",
    ) -> dict[str, Any]:
        """Retract a noisy or invalid decision while preserving immutable L0 logs."""
        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute("SELECT * FROM decisions WHERE id=?", (decision_id,)).fetchone()
            if row is None:
                raise HubStoreError("Decision not found", 404)
            conn.execute(
                """UPDATE decisions
                   SET status='retracted', invalid_at=COALESCE(invalid_at, ?),
                       curated_by=?, revision=revision+1, updated_at=?
                   WHERE id=?""",
                (now, author, now, decision_id),
            )
            conn.execute("DELETE FROM decisions_fts WHERE decision_id=?", (decision_id,))
            for table in ("entity_edges", "semantic_vectors"):
                conn.execute(f"DELETE FROM {table} WHERE item_kind='decision' AND item_id=?", (decision_id,))
            self._invalidate_entity_df_cache()
            self._invalidate_semantic_cache()
            withdrawal.plan_decision_updates(self, conn, decision_id, now)
        from .md_memory_bridge import is_markdown_memory_active

        if is_markdown_memory_active(self.data_dir):
            self._after_commit(self.sync_markdown_memory_layer)
        return {"id": decision_id, "status": "retracted", "reason": reason}

    def delete_memory(self, memory_id: str, *, sync_md: bool = True) -> dict[str, Any]:
        """Soft-delete a noisy or redundant memory and remove it from FTS & MEMORY.md."""
        now = now_ms()
        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id=? AND deleted=0", (memory_id,)
            ).fetchone()
            if row is None:
                raise HubStoreError("Memory not found", 404)
            project = row["project"]
            conn.execute(
                "UPDATE memories SET deleted=1, revision=revision+1, updated_at=? WHERE id=?",
                (now, memory_id),
            )
            conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (memory_id,))
            conn.execute("DELETE FROM entity_edges WHERE item_kind='memory' AND item_id=?", (memory_id,))
            conn.execute("DELETE FROM semantic_vectors WHERE item_kind='memory' AND item_id=?", (memory_id,))
            self._invalidate_entity_df_cache()
            self._invalidate_semantic_cache()
            if sync_md:
                withdrawal.plan_memory_updates(self, conn, {project}, now)
        if sync_md:
            from .md_memory_bridge import is_markdown_memory_active

            if is_markdown_memory_active(self.data_dir):
                self._after_commit(self.sync_markdown_memory_layer)
        return {"id": memory_id, "deleted": True}

    def _sync_curated_change(self, project: str | None) -> None:
        if project:
            self.sync_markdown_for_project(project)
        self.sync_markdown_memory_layer()

    # ------------------------------------------------------------------
    # Project Profiles (Static Entity Registry & Live Status Pointers)
    # ------------------------------------------------------------------
    @staticmethod
    def _profile_dict(row: sqlite3.Row) -> dict[str, Any]:
        parent_val = (
            (str(row["parent_project"]).strip() or None)
            if "parent_project" in set(row.keys()) and row["parent_project"]
            else None
        )
        return {
            "project": row["project"],
            "display_name": row["display_name"] or row["project"],
            "parent_project": parent_val,
            "summary": row["summary"] or "",
            "repos": json.loads(row["repos_json"] or "[]"),
            "domains": json.loads(row["domains_json"] or "[]"),
            "status_pointers": json.loads(row["status_pointers_json"] or "[]"),
            "tech_notes": json.loads(row["tech_notes_json"] or "[]"),
            "evidence_ids": json.loads(row["evidence_ids_json"] or "[]"),
            "updated_by": row["updated_by"],
            "needs_review": bool(row["needs_review"]) if "needs_review" in set(row.keys()) else False,
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _check_agent_profile_update(
        conn: sqlite3.Connection, old: sqlite3.Row | None, evidence_ids: list[str],
    ) -> None:
        # Recheck both sides under the same write lock. A new list of public
        # citations does not authorize replacing a profile hidden from this agent.
        if (old is not None and not visible_profiles(conn, [old])) or (
            has_private_evidence(conn, evidence_ids) or review_bound_sources(conn, set(evidence_ids))
            or spoken_notes(conn, set(evidence_ids))
        ):
            raise HubStoreError("Profile update requires visible, current source evidence outside automatic voice", 403)

    def upsert_project_profile(
        self,
        profile_in: ProjectProfileIn | dict[str, Any],
        *,
        agent: bool = False,
    ) -> dict[str, Any]:
        """Create or update a canonical Project Profile (identity, parent hierarchy, repos, live status pointers)."""
        model = (
            profile_in
            if isinstance(profile_in, ProjectProfileIn)
            else ProjectProfileIn.model_validate(profile_in)
        )
        slug = self.project_resolver.resolve({"project": model.project}) or model.project.strip()
        raw_parent = model.parent_project
        if raw_parent is not None:
            cleaned_p = raw_parent.strip()
            parent_slug = (
                (self.project_resolver.resolve({"project": cleaned_p}) or cleaned_p)
                if cleaned_p
                else None
            )
        else:
            parent_slug = self.project_resolver.parent_of(slug)
        if parent_slug == slug:
            parent_slug = None
        now = now_ms()
        with self._tx(True) as conn:
            if agent:
                existing = conn.execute(
                    "SELECT * FROM project_profiles WHERE project=?", (slug,)
                ).fetchone()
                self._check_agent_profile_update(conn, existing, model.evidence_ids)
                if parent_slug and withheld_project_refs(conn, {parent_slug}):
                    raise HubStoreError("Parent project is not visible", 403)
            if parent_slug:
                # Cycle check against existing project_profiles hierarchy
                existing_parents = {
                    str(r["project"]): (str(r["parent_project"]).strip() or None)
                    for r in conn.execute(
                        "SELECT project, parent_project FROM project_profiles WHERE parent_project IS NOT NULL"
                    ).fetchall()
                }
                seen = {slug}
                curr: str | None = parent_slug
                while curr:
                    if curr in seen:
                        raise HubStoreError(
                            f"Project hierarchy cycle detected: {slug} -> {parent_slug}", 400
                        )
                    seen.add(curr)
                    curr = existing_parents.get(curr) or self.project_resolver.parent_of(curr)
            if model.evidence_ids:
                self._verify_evidence_ids(conn, model.evidence_ids, allow_local_only=True)
            conn.execute(
                """INSERT INTO project_profiles
                   (project, display_name, parent_project, summary, repos_json, domains_json,
                    status_pointers_json, tech_notes_json, evidence_ids_json,
                    updated_by, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(project) DO UPDATE SET
                     display_name=excluded.display_name,
                     parent_project=excluded.parent_project,
                     summary=excluded.summary,
                     repos_json=excluded.repos_json,
                     domains_json=excluded.domains_json,
                     status_pointers_json=excluded.status_pointers_json,
                     tech_notes_json=excluded.tech_notes_json,
                     evidence_ids_json=excluded.evidence_ids_json,
                     updated_by=excluded.updated_by, needs_review=0,
                     updated_at=excluded.updated_at""",
                (
                    slug,
                    model.display_name.strip() or slug,
                    parent_slug,
                    model.summary.strip(),
                    json.dumps(model.repos, ensure_ascii=False),
                    json.dumps(model.domains, ensure_ascii=False),
                    json.dumps(
                        [sp.model_dump() for sp in model.status_pointers], ensure_ascii=False
                    ),
                    json.dumps(model.tech_notes, ensure_ascii=False),
                    json.dumps(model.evidence_ids, ensure_ascii=False),
                    model.updated_by,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM project_profiles WHERE project=?", (slug,)
            ).fetchone()
            out = self._profile_dict(row)
            if not out["parent_project"]:
                out["parent_project"] = self.project_resolver.parent_of(slug)
            return out

    def get_project_profile(self, project: str, *, agent: bool = False) -> dict[str, Any] | None:
        slug = self.project_resolver.resolve({"project": project}) or project.strip()
        if agent:
            return next((p for p in self.list_project_profiles(agent=True) if p["project"] == slug), None)
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM project_profiles WHERE project=?", (slug,)
            ).fetchone()
            if row is None:
                return None
            out = self._profile_dict(row)
            if not out["parent_project"]:
                out["parent_project"] = self.project_resolver.parent_of(slug)
            children_db = [
                str(r["project"])
                for r in conn.execute(
                    "SELECT project FROM project_profiles WHERE parent_project=?", (slug,)
                ).fetchall()
            ]
            out["children"] = sorted(set(children_db) | set(self.project_resolver.children_of(slug)))
            return out

    def list_project_profiles(self, *, agent: bool = False) -> list[dict[str, Any]]:
        with self._tx(False) as conn:
            rows = conn.execute(
                "SELECT * FROM project_profiles ORDER BY updated_at DESC, project ASC"
            ).fetchall()
            permitted = visible_profiles(conn, rows) if agent else rows
            items = [self._profile_dict(r) for r in permitted]
            hierarchy = self.project_resolver.hierarchy_map()
            for item in items:
                if not item["parent_project"]:
                    item["parent_project"] = self.project_resolver.parent_of(item["project"])
            hidden: set[str] = set()
            if agent:
                hidden = {r["project"] for r in rows} - {r["project"] for r in permitted}
                names = {i["parent_project"] for i in items if i.get("parent_project")}
                hidden.update(withheld_project_refs(
                    conn, names | set(hierarchy) | set(hierarchy.values()), check_profiles=False
                ))
                for item in items:
                    if item.get("parent_project") in hidden:
                        item["parent_project"] = None
        children_map: dict[str, set[str]] = {}
        for item in items:
            par = item.get("parent_project")
            if par and par != item["project"]:
                children_map.setdefault(str(par), set()).add(str(item["project"]))
        for child, par in hierarchy.items():
            if par != child and child not in hidden and par not in hidden:
                children_map.setdefault(par, set()).add(child)
        for item in items:
            item["children"] = sorted(children_map.get(str(item["project"]), set()))
        return items

    # ------------------------------------------------------------------
    # User Static + Dynamic Profile (with automatic Dynamic Focus TTL)
    # ------------------------------------------------------------------
    @staticmethod
    def _user_profile_dict(row: sqlite3.Row, *, include_expired: bool = False) -> dict[str, Any]:
        now = now_ms()
        raw_focus = json.loads(row["dynamic_focus_json"] or "[]")
        focus: list[dict[str, Any]] = []
        for item in raw_focus:
            exp = item.get("expires_at")
            if not include_expired and exp is not None and int(exp) <= now:
                continue
            focus.append(item)
        return {
            "profile_key": row["profile_key"],
            "static_traits": json.loads(row["static_traits_json"] or "[]"),
            "dynamic_focus": focus,
            "evidence_ids": json.loads(row["evidence_ids_json"] or "[]"),
            "updated_by": row["updated_by"],
            "needs_review": bool(row["needs_review"]) if "needs_review" in set(row.keys()) else False,
            "updated_at": row["updated_at"],
        }

    def upsert_user_profile(
        self, profile_in: UserProfileIn | dict[str, Any], *, agent: bool = False
    ) -> dict[str, Any]:
        """Create or update User Static Traits + TTL-bounded Dynamic Focus."""
        model = (
            profile_in
            if isinstance(profile_in, UserProfileIn)
            else UserProfileIn.model_validate(profile_in)
        )
        now = now_ms()
        focus_items = [
            {
                "text": f.text.strip(),
                "project": f.project.strip() if f.project else None,
                "expires_at": f.expires_at,
                "updated_at": f.updated_at or now,
            }
            for f in model.dynamic_focus
            if f.text.strip()
        ]
        traits = [t.strip() for t in model.static_traits if t.strip()]
        with self._tx(True) as conn:
            if agent:
                existing = conn.execute(
                    "SELECT * FROM user_profiles WHERE profile_key=?", (model.profile_key.strip(),)
                ).fetchone()
                self._check_agent_profile_update(conn, existing, model.evidence_ids)
                if withheld_project_refs(conn, {f["project"] for f in focus_items if f["project"]}):
                    raise HubStoreError("Focus project is not visible", 403)
            if model.evidence_ids:
                self._verify_evidence_ids(conn, model.evidence_ids, allow_local_only=True)
            conn.execute(
                """INSERT INTO user_profiles
                   (profile_key, static_traits_json, dynamic_focus_json, evidence_ids_json,
                    updated_by, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(profile_key) DO UPDATE SET
                     static_traits_json=excluded.static_traits_json,
                     dynamic_focus_json=excluded.dynamic_focus_json,
                     evidence_ids_json=excluded.evidence_ids_json,
                     updated_by=excluded.updated_by, needs_review=0,
                     updated_at=excluded.updated_at""",
                (
                    model.profile_key.strip(),
                    json.dumps(traits, ensure_ascii=False),
                    json.dumps(focus_items, ensure_ascii=False),
                    json.dumps(model.evidence_ids, ensure_ascii=False),
                    model.updated_by,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM user_profiles WHERE profile_key=?", (model.profile_key.strip(),)
            ).fetchone()
            return self._user_profile_dict(row)

    def get_user_profile(
        self, profile_key: str = "self", *, include_expired: bool = False, agent: bool = False
    ) -> dict[str, Any] | None:
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM user_profiles WHERE profile_key=?", (profile_key.strip(),)
            ).fetchone()
            if row is None or (agent and not visible_profiles(conn, [row])):
                return None
            profile = self._user_profile_dict(row, include_expired=include_expired)
            if agent:
                focus = profile["dynamic_focus"]
                hidden = withheld_project_refs(conn, {f["project"] for f in focus if f.get("project")})
                profile["dynamic_focus"] = [f for f in focus if f.get("project") not in hidden]
            return profile

    # ------------------------------------------------------------------
    # Local Semantic Vector Index (SQLite + fastembed ONNX + numpy)
    # ------------------------------------------------------------------
    def _purge_semantic_vectors_for_raw_ids(
        self, conn: sqlite3.Connection, raw_ids: Iterable[str]
    ) -> int:
        ids = list(dict.fromkeys(str(rid) for rid in raw_ids if rid))
        if not ids:
            return 0
        removed = 0
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"DELETE FROM semantic_vectors WHERE item_kind='raw' AND item_id IN ({ph})",
                chunk,
            )
            removed += int(cur.rowcount or 0)
        if removed:
            self._invalidate_semantic_cache()
        return removed

    def _purge_semantic_vectors_for_episode_ids(
        self, conn: sqlite3.Connection, episode_ids: Iterable[str]
    ) -> int:
        ids = list(dict.fromkeys(str(eid) for eid in episode_ids if eid))
        if not ids:
            return 0
        removed = 0
        for ep_id in ids:
            cur1 = conn.execute(
                "DELETE FROM semantic_vectors WHERE item_kind='episode' AND item_id=?",
                (ep_id,),
            )
            # Literal prefix range (`::` .. `:;`) avoids SQL LIKE wildcard collisions on `_` / `%`.
            cur2 = conn.execute(
                "DELETE FROM semantic_vectors WHERE item_kind='episode_chunk' AND item_id>=? AND item_id<?",
                (ep_id + "::", ep_id + ":;"),
            )
            removed += int(cur1.rowcount or 0) + int(cur2.rowcount or 0)
        if removed:
            self._invalidate_semantic_cache()
        return removed

    def _purge_semantic_vectors_for_memory_ids(
        self, conn: sqlite3.Connection, memory_ids: Iterable[str]
    ) -> int:
        ids = list(dict.fromkeys(str(mid) for mid in memory_ids if mid))
        if not ids:
            return 0
        removed = 0
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"DELETE FROM semantic_vectors WHERE item_kind='memory' AND item_id IN ({ph})",
                chunk,
            )
            removed += int(cur.rowcount or 0)
        if removed:
            self._invalidate_semantic_cache()
        return removed

    def _purge_semantic_vectors_for_decision_ids(
        self, conn: sqlite3.Connection, decision_ids: Iterable[str]
    ) -> int:
        ids = list(dict.fromkeys(str(did) for did in decision_ids if did))
        if not ids:
            return 0
        removed = 0
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"DELETE FROM semantic_vectors WHERE item_kind='decision' AND item_id IN ({ph})",
                chunk,
            )
            removed += int(cur.rowcount or 0)
        if removed:
            self._invalidate_semantic_cache()
        return removed

    def _semantic_raw_privacy_scope_sql(
        self, conn: sqlite3.Connection, alias: str = "", *, at_ms: int
    ) -> str:
        """Privacy/expiry/voice eligibility predicate for raw semantic vectors (without SNR filter)."""
        if alias and not alias.isidentifier():
            raise ValueError("Invalid SQL alias")
        p = f"{alias}." if alias else ""
        voice_pred = (
            f"rm_voice_allowed({p}event_json,{p}body_text,{p}privacy_tier,{p}body_blob_sha256)"
            if has_raw_blob_col(conn)
            else f"rm_voice_allowed({p}event_json,{p}body_text,{p}privacy_tier)"
        )
        return (
            f"({p}deleted=0 AND +{p}privacy_tier='shareable' "
            f"AND {p}source!='vault' COLLATE NOCASE AND {p}source NOT LIKE 'vault.%' "
            f"AND ({p}valid_until IS NULL OR {p}valid_until>{int(at_ms)}) "
            f"AND (LENGTH(TRIM(COALESCE({p}title,'')))>0 OR LENGTH(TRIM(COALESCE({p}body_text,'')))>0) "
            f"AND ({p}source!='voice' OR {voice_pred}>=1))"
        )

    def _semantic_raw_scope_sql(
        self, conn: sqlite3.Connection, alias: str = "", *, at_ms: int, agent: bool = True
    ) -> str:
        """Strict eligibility predicate for raw semantic vectors (shareable-only, non-expired, voice-approved, non-tool)."""
        if alias and not alias.isidentifier():
            raise ValueError("Invalid SQL alias")
        p = f"{alias}." if alias else ""
        if not agent:
            return f"{p}deleted=0"
        base_priv = self._semantic_raw_privacy_scope_sql(conn, alias, at_ms=at_ms)
        return f"({base_priv} AND NOT {mechanical_ai_tool_sql(alias)})"

    def _semantic_episode_scope_sql(
        self, alias: str = "episodes", *, at_ms: int, agent: bool = True
    ) -> str:
        """Strict eligibility predicate for episode semantic vectors (shareable-only, non-skipped, visible sources)."""
        if alias and not alias.isidentifier():
            raise ValueError("Invalid SQL alias")
        owner = alias or "episodes"
        if not agent:
            return "1=1"
        return (
            f"({owner}.privacy_tier='shareable' "
            f"AND {owner}.status!='skipped_low_signal' "
            f"AND {episode_scope_sql(owner, at_ms=at_ms)} "
            f"AND NOT EXISTS ("
            f"SELECT 1 FROM episode_events ee_sv "
            f"JOIN raw_events r_sv ON r_sv.id=ee_sv.raw_id "
            f"WHERE ee_sv.episode_id={owner}.id "
            f"AND (r_sv.deleted!=0 OR r_sv.privacy_tier!='shareable')"
            f"))"
        )

    def _semantic_memory_scope_sql(
        self,
        conn: sqlite3.Connection,
        alias: str = "memories",
        *,
        at_ms: int,
        agent: bool = True,
    ) -> str:
        """Strict eligibility predicate for memory semantic vectors (shareable-only, active, visible evidence)."""
        if alias and not alias.isidentifier():
            raise ValueError("Invalid SQL alias")
        owner = alias or "memories"
        p = f"{owner}."
        cols = self._memory_columns(conn)
        clauses = [f"{p}deleted=0"]
        if agent:
            clauses.extend(
                [
                    f"{p}needs_review=0",
                    f"{p}privacy_tier='shareable'",
                    evidence_sql("memory", owner, at_ms=at_ms),
                    (
                        f"NOT EXISTS (SELECT 1 FROM memory_evidence me_sv "
                        f"JOIN raw_events r_sv ON r_sv.id=me_sv.raw_id "
                        f"WHERE me_sv.memory_id={owner}.id "
                        f"AND (r_sv.deleted!=0 OR r_sv.privacy_tier!='shareable'))"
                    ),
                ]
            )
            if "expires_at" in cols:
                clauses.append(f"({p}expires_at IS NULL OR {p}expires_at>{int(at_ms)})")
            if "decayed" in cols:
                clauses.append(f"COALESCE({p}decayed,0)=0")
        return " AND ".join(clauses)

    def _purge_ineligible_semantic_vectors(
        self,
        *,
        kinds: tuple[str, ...],
        at_ms: int,
        batch_size: int = 500,
        max_tool_rows: int | None = None,
        deadline: float | None = None,
    ) -> int:
        """Remove semantic vectors whose underlying item is ineligible or a mechanical AI tool trace.

        Checks existence inside a read transaction first so clean databases acquire zero write locks.
        Privacy/deleted/expired vectors are purged completely in bounded micro-batches; already-embedded
        mechanical tool vectors are lazily purged in bounded batches without stalling write locks.
        """
        want_raw = "raw" in kinds
        want_mem = "memory" in kinds
        want_ep = "episode" in kinds or "episode_chunk" in kinds
        if not (want_raw or want_mem or want_ep):
            return 0

        cap = max(1, int(batch_size or 500))
        mech_r = mechanical_ai_tool_sql("r")
        dirty_raw_priv = False
        dirty_raw_tool = False
        dirty_mem = False
        dirty_ep = False
        with self._tx(False) as conn:
            if want_raw:
                raw_priv_r = self._semantic_raw_privacy_scope_sql(conn, "r", at_ms=at_ms)
                dirty_raw_priv = (
                    conn.execute(
                        f"""SELECT 1 FROM semantic_vectors sv
                            WHERE sv.item_kind='raw' AND NOT EXISTS (
                                SELECT 1 FROM raw_events r WHERE r.id=sv.item_id AND {raw_priv_r}
                            ) LIMIT 1"""
                    ).fetchone()
                    is not None
                )
                dirty_raw_tool = (
                    conn.execute(
                        f"""SELECT 1 FROM semantic_vectors sv
                            JOIN raw_events r ON r.id=sv.item_id
                            WHERE sv.item_kind='raw' AND {mech_r}
                            LIMIT 1"""
                    ).fetchone()
                    is not None
                )
            if want_mem:
                mem_scope_m = self._semantic_memory_scope_sql(conn, "m", at_ms=at_ms, agent=True)
                dirty_mem = (
                    conn.execute(
                        f"""SELECT 1 FROM semantic_vectors sv
                            WHERE sv.item_kind='memory' AND NOT EXISTS (
                                SELECT 1 FROM memories m WHERE m.id=sv.item_id AND {mem_scope_m}
                            ) LIMIT 1"""
                    ).fetchone()
                    is not None
                )
            if want_ep:
                ep_scope_e = self._semantic_episode_scope_sql("e", at_ms=at_ms, agent=True)
                dirty_ep = (
                    conn.execute(
                        f"""SELECT 1 FROM semantic_vectors sv
                            WHERE sv.item_kind IN ('episode','episode_chunk') AND NOT EXISTS (
                                SELECT 1 FROM episodes e WHERE e.id=CASE sv.item_kind
                                    WHEN 'episode' THEN sv.item_id
                                    ELSE substr(sv.item_id,1,instr(sv.item_id,'::')-1) END
                                  AND {ep_scope_e}
                            ) LIMIT 1"""
                    ).fetchone()
                    is not None
                )

        if not (dirty_raw_priv or dirty_raw_tool or dirty_mem or dirty_ep):
            return 0

        purged = 0

        if dirty_raw_priv:
            while True:
                with self._tx(True) as conn:
                    raw_priv_r = self._semantic_raw_privacy_scope_sql(conn, "r", at_ms=at_ms)
                    cur = conn.execute(
                        f"""DELETE FROM semantic_vectors
                            WHERE rowid IN (
                                SELECT sv.rowid FROM semantic_vectors sv
                                WHERE sv.item_kind='raw' AND NOT EXISTS (
                                    SELECT 1 FROM raw_events r WHERE r.id=sv.item_id
                                      AND {raw_priv_r}
                                )
                                LIMIT ?
                            )""",
                        (cap,),
                    )
                    n = int(cur.rowcount or 0)
                purged += n
                if n < cap:
                    break

        if dirty_mem:
            while True:
                with self._tx(True) as conn:
                    mem_scope_m = self._semantic_memory_scope_sql(conn, "m", at_ms=at_ms, agent=True)
                    cur = conn.execute(
                        f"""DELETE FROM semantic_vectors
                            WHERE rowid IN (
                                SELECT sv.rowid FROM semantic_vectors sv
                                WHERE sv.item_kind='memory' AND NOT EXISTS (
                                    SELECT 1 FROM memories m WHERE m.id=sv.item_id
                                      AND {mem_scope_m}
                                )
                                LIMIT ?
                            )""",
                        (cap,),
                    )
                    n = int(cur.rowcount or 0)
                purged += n
                if n < cap:
                    break

        if dirty_ep:
            while True:
                with self._tx(True) as conn:
                    ep_scope_e = self._semantic_episode_scope_sql("e", at_ms=at_ms, agent=True)
                    cur = conn.execute(
                        f"""DELETE FROM semantic_vectors
                            WHERE rowid IN (
                                SELECT sv.rowid FROM semantic_vectors sv
                                WHERE sv.item_kind IN ('episode','episode_chunk') AND NOT EXISTS (
                                    SELECT 1 FROM episodes e WHERE e.id=CASE sv.item_kind
                                        WHEN 'episode' THEN sv.item_id
                                        ELSE substr(sv.item_id,1,instr(sv.item_id,'::')-1) END
                                      AND {ep_scope_e}
                                )
                                LIMIT ?
                            )""",
                        (cap,),
                    )
                    n = int(cur.rowcount or 0)
                purged += n
                if n < cap:
                    break

        if dirty_raw_tool:
            tool_purged = 0
            tool_cap_total = max(0, int(max_tool_rows)) if max_tool_rows is not None else None
            while True:
                if tool_cap_total is not None and tool_purged >= tool_cap_total:
                    break
                if deadline is not None and tool_purged > 0 and time.monotonic() >= deadline:
                    break
                step = (
                    min(cap, tool_cap_total - tool_purged)
                    if tool_cap_total is not None
                    else cap
                )
                if step <= 0:
                    break
                with self._tx(True) as conn:
                    cur = conn.execute(
                        f"""DELETE FROM semantic_vectors
                            WHERE rowid IN (
                                SELECT sv.rowid FROM semantic_vectors sv
                                JOIN raw_events r ON r.id=sv.item_id
                                WHERE sv.item_kind='raw' AND {mech_r}
                                LIMIT ?
                            )""",
                        (step,),
                    )
                    n = int(cur.rowcount or 0)
                purged += n
                tool_purged += n
                if n < step:
                    break

        if purged:
            self._invalidate_semantic_cache()
        return purged

    def _has_pending_semantic_work(
        self,
        conn: sqlite3.Connection,
        kind: str,
        model: str,
        *,
        at_ms: int,
        agent: bool,
    ) -> bool:
        if kind == "raw":
            scope = self._semantic_raw_scope_sql(conn, "r", at_ms=at_ms, agent=agent)
            row = conn.execute(
                f"""SELECT 1 FROM raw_events r
                    LEFT JOIN semantic_vectors sv
                      ON sv.item_kind='raw' AND sv.item_id=r.id AND sv.model=?
                    WHERE {scope} AND (sv.item_id IS NULL OR r.updated_at > sv.updated_at)
                    LIMIT 1""",
                (model,),
            ).fetchone()
            return row is not None
        if kind == "memory":
            scope = self._semantic_memory_scope_sql(conn, "m", at_ms=at_ms, agent=agent)
            row = conn.execute(
                f"""SELECT 1 FROM memories m
                    LEFT JOIN semantic_vectors sv
                      ON sv.item_kind='memory' AND sv.item_id=m.id AND sv.model=?
                    WHERE {scope} AND (sv.item_id IS NULL OR m.updated_at > sv.updated_at)
                    LIMIT 1""",
                (model,),
            ).fetchone()
            return row is not None
        if kind == "episode":
            scope = self._semantic_episode_scope_sql("e", at_ms=at_ms, agent=agent)
            row = conn.execute(
                f"""SELECT 1 FROM episodes e
                    LEFT JOIN semantic_vectors sv
                      ON sv.item_kind='episode' AND sv.item_id=e.id AND sv.model=?
                    WHERE {scope} AND (sv.item_id IS NULL OR e.updated_at > sv.updated_at)
                    LIMIT 1""",
                (model,),
            ).fetchone()
            return row is not None
        if kind == "episode_chunk":
            scope = self._semantic_episode_scope_sql("e", at_ms=at_ms, agent=agent)
            row = conn.execute(
                f"""SELECT 1 FROM episodes e
                    WHERE {scope} AND (
                        NOT EXISTS (
                            SELECT 1 FROM semantic_vectors sv
                            WHERE sv.item_kind='episode_chunk' AND sv.model=?
                              AND sv.item_id>=e.id || '::' AND sv.item_id<e.id || ':;'
                        )
                        OR EXISTS (
                            SELECT 1 FROM semantic_vectors sv
                            WHERE sv.item_kind='episode_chunk' AND sv.model=?
                              AND sv.item_id>=e.id || '::' AND sv.item_id<e.id || ':;'
                              AND e.updated_at > sv.updated_at
                        )
                    ) LIMIT 1""",
                (model, model),
            ).fetchone()
            return row is not None
        return False

    _SEMANTIC_SOURCE_PRIORITY: tuple[str, ...] = (
        "notes.obsidian",
        "ai_chat",
        "voice",
        "dev.github",
        "clipboard",
        "browser",
        "email",
        "calendar.local",
        "im",
        "chat",
    )
    _SEMANTIC_LOW_PRIORITY_SOURCES: frozenset[str] = frozenset({"window"})
    _SEMANTIC_MIN_RICH_CHARS = 24
    _SEMANTIC_LARGE_CORPUS_MIN_ROWS = 200
    _SEMANTIC_LARGE_CORPUS_MIN_COVERAGE = 0.15
    _SEMANTIC_SMALL_CORPUS_MIN_COVERAGE = 0.50
    _SEMANTIC_MEMORY_MIN_COVERAGE = 0.50
    _SEMANTIC_MAX_RRF_WEIGHT = 0.85

    @classmethod
    def _semantic_kind_policy(
        cls, indexed: int, total: int, *, kind: str
    ) -> tuple[bool, float, float]:
        """Return `(enabled, coverage, sem_rrf_weight)` for a single semantic item kind.

        Prevents sparse partial indexes (e.g. 2/371,000 raw rows or 462/6,053 IM-heavy
        episodes) from injecting uncorroborated semantic hits above full-corpus FTS winners,
        while keeping calibrated weight strictly <= 0.85 (< FTS 1.0) once coverage is ready.
        """
        if indexed <= 0 or total <= 0:
            return False, 0.0, 0.0
        denom = max(int(indexed), int(total))
        coverage = float(indexed) / float(denom)
        if kind == "memory":
            enabled = coverage >= cls._SEMANTIC_MEMORY_MIN_COVERAGE
        elif denom <= cls._SEMANTIC_LARGE_CORPUS_MIN_ROWS:
            enabled = coverage >= cls._SEMANTIC_SMALL_CORPUS_MIN_COVERAGE
        else:
            min_abs = min(cls._SEMANTIC_LARGE_CORPUS_MIN_ROWS, (denom + 1) // 2)
            enabled = indexed >= min_abs and coverage >= cls._SEMANTIC_LARGE_CORPUS_MIN_COVERAGE
        if not enabled:
            return False, coverage, 0.0
        weight = min(cls._SEMANTIC_MAX_RRF_WEIGHT, round(0.55 + 0.30 * coverage, 4))
        return True, coverage, weight

    def _semantic_kind_coverage(
        self,
        conn: sqlite3.Connection,
        *,
        model: str,
        agent: bool,
        at_ms: int,
    ) -> dict[str, tuple[bool, float, float]]:
        """Evaluate per-kind active-model semantic coverage with bounded index-only SQL."""
        indexed_raw = int(
            conn.execute(
                "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='raw' AND model=?",
                (model,),
            ).fetchone()[0]
            or 0
        )
        indexed_mem = int(
            conn.execute(
                "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='memory' AND model=?",
                (model,),
            ).fetchone()[0]
            or 0
        )
        ep_chunk_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='episode_chunk' AND model=?",
                (model,),
            ).fetchone()[0]
            or 0
        )
        if ep_chunk_cnt > 0:
            indexed_ep = int(
                conn.execute(
                    "SELECT COUNT(DISTINCT substr(item_id, 1, instr(item_id, '::') - 1)) "
                    "FROM semantic_vectors "
                    "WHERE item_kind='episode_chunk' AND model=? AND instr(item_id, '::') > 1",
                    (model,),
                ).fetchone()[0]
                or 0
            )
        else:
            indexed_ep = int(
                conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE item_kind='episode' AND model=?",
                    (model,),
                ).fetchone()[0]
                or 0
            )

        if indexed_raw > 0:
            raw_cap = max(
                self._SEMANTIC_LARGE_CORPUS_MIN_ROWS + 1,
                int(math.ceil(indexed_raw / self._SEMANTIC_LARGE_CORPUS_MIN_COVERAGE)) + 1,
            )
            if agent:
                total_raw = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM ("
                        "SELECT 1 FROM raw_events "
                        "WHERE privacy_tier='shareable' AND deleted=0 "
                        "AND (valid_until IS NULL OR valid_until>?) "
                        "AND source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%' "
                        f"AND NOT {mechanical_ai_tool_sql()} "
                        "LIMIT ?)",
                        (int(at_ms), raw_cap),
                    ).fetchone()[0]
                    or 0
                )
            else:
                total_raw = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM (SELECT 1 FROM raw_events WHERE deleted=0 LIMIT ?)",
                        (raw_cap,),
                    ).fetchone()[0]
                    or 0
                )
            raw_policy = self._semantic_kind_policy(indexed_raw, total_raw, kind="raw")
        else:
            raw_policy = (False, 0.0, 0.0)

        if indexed_ep > 0:
            ep_cap = max(
                self._SEMANTIC_LARGE_CORPUS_MIN_ROWS + 1,
                int(math.ceil(indexed_ep / self._SEMANTIC_LARGE_CORPUS_MIN_COVERAGE)) + 1,
            )
            if agent:
                total_ep = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM ("
                        "SELECT 1 FROM episodes "
                        "WHERE privacy_tier='shareable' AND status!='skipped_low_signal' "
                        "AND primary_source!='vault' AND primary_source!='withdrawn' "
                        "LIMIT ?)",
                        (ep_cap,),
                    ).fetchone()[0]
                    or 0
                )
            else:
                total_ep = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM (SELECT 1 FROM episodes LIMIT ?)",
                        (ep_cap,),
                    ).fetchone()[0]
                    or 0
                )
            ep_policy = self._semantic_kind_policy(indexed_ep, total_ep, kind="episode")
        else:
            ep_policy = (False, 0.0, 0.0)

        if indexed_mem > 0:
            mem_cap = max(
                16,
                int(math.ceil(indexed_mem / self._SEMANTIC_MEMORY_MIN_COVERAGE)) + 1,
            )
            if agent:
                m_cols = self._memory_columns(conn)
                m_clauses = ["privacy_tier='shareable'", "deleted=0", "needs_review=0"]
                m_params: list[Any] = []
                if "expires_at" in m_cols:
                    m_clauses.append("(expires_at IS NULL OR expires_at>?)")
                    m_params.append(int(at_ms))
                if "decayed" in m_cols:
                    m_clauses.append("COALESCE(decayed, 0)=0")
                m_params.append(mem_cap)
                total_mem = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM (SELECT 1 FROM memories WHERE {' AND '.join(m_clauses)} LIMIT ?)",
                        m_params,
                    ).fetchone()[0]
                    or 0
                )
            else:
                total_mem = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM (SELECT 1 FROM memories WHERE deleted=0 LIMIT ?)",
                        (mem_cap,),
                    ).fetchone()[0]
                    or 0
                )
            mem_policy = self._semantic_kind_policy(indexed_mem, total_mem, kind="memory")
        else:
            mem_policy = (False, 0.0, 0.0)

        return {"raw": raw_policy, "episode": ep_policy, "memory": mem_policy}

    def _purge_stale_model_semantic_vectors(
        self, *, active_model: str, limit: int
    ) -> tuple[int, bool]:
        """Bounded lock-safe cleanup of `semantic_vectors` rows from superseded embedding models."""
        cap = max(1, int(limit))
        with self._tx(False) as conn:
            has_stale = (
                conn.execute(
                    "SELECT 1 FROM semantic_vectors WHERE model != ? LIMIT 1",
                    (active_model,),
                ).fetchone()
                is not None
            )
        if not has_stale:
            return 0, False
        with self._tx(True) as conn:
            cur = conn.execute(
                """DELETE FROM semantic_vectors
                   WHERE rowid IN (
                       SELECT rowid FROM semantic_vectors
                       WHERE model != ?
                       LIMIT ?
                   )""",
                (active_model, cap),
            )
            removed = int(cur.rowcount or 0)
            more_stale = (
                conn.execute(
                    "SELECT 1 FROM semantic_vectors WHERE model != ? LIMIT 1",
                    (active_model,),
                ).fetchone()
                is not None
            )
            if removed:
                self._invalidate_semantic_cache()
        return removed, more_stale

    def _ordered_semantic_sources(
        self,
        conn: sqlite3.Connection,
        *,
        table: str,
        col: str,
        agent: bool,
    ) -> tuple[list[str], list[str], bool]:
        """Discover distinct sources ordered by knowledge-rich priority for balanced backfill."""
        if (table, col) == ("raw_events", "source"):
            raw_vals = [r[0] for r in conn.execute("SELECT DISTINCT source FROM raw_events").fetchall()]
        elif (table, col) == ("episodes", "primary_source"):
            raw_vals = [
                r[0] for r in conn.execute("SELECT DISTINCT primary_source FROM episodes").fetchall()
            ]
        else:
            raise ValueError(f"Unsupported semantic source table/column: {table}.{col}")

        present: set[str] = set()
        has_null = False
        for val in raw_vals:
            if val is None or not str(val).strip():
                has_null = True
                continue
            s = str(val)
            low = s.casefold()
            if agent and (low == "vault" or low.startswith("vault.") or low == "withdrawn"):
                continue
            present.add(s)

        low_set = set(self._SEMANTIC_LOW_PRIORITY_SOURCES)
        primary: list[str] = []
        placed: set[str] = set()
        for entry in self._SEMANTIC_SOURCE_PRIORITY:
            if entry in present and entry not in placed:
                primary.append(entry)
                placed.add(entry)
            if entry in {"im", "chat"}:
                prefix = f"{entry}."
                for src_name in sorted(present):
                    if src_name.startswith(prefix) and src_name not in placed and src_name not in low_set:
                        primary.append(src_name)
                        placed.add(src_name)
        primary.extend(sorted(s for s in present if s not in placed and s not in low_set))
        low_priority = sorted(s for s in present if s in low_set)
        return primary, low_priority, has_null

    _SEMANTIC_SPARSE_EPISODE_MAX_ROWS = 250
    _SEMANTIC_SPARSE_RAW_MAX_ROWS = 3000
    _SEMANTIC_RAW_VOLUME_PROBE_CAP = 10001

    def _semantic_source_volumes(
        self,
        conn: sqlite3.Connection,
        *,
        table: str,
        col: str,
        sources: list[str | None],
        agent: bool,
    ) -> list[int]:
        """Measure bounded per-source corpus volumes using indexed SQL for sparse-channel detection."""
        if not sources:
            return []
        if (table, col) == ("episodes", "primary_source"):
            where = (
                "WHERE privacy_tier='shareable' AND status != 'skipped_low_signal'"
                if agent
                else ""
            )
            counts: dict[str, int] = {}
            for r in conn.execute(
                f"SELECT primary_source, COUNT(*) FROM episodes {where} GROUP BY primary_source"
            ).fetchall():
                if r[0] is not None and str(r[0]).strip():
                    counts[str(r[0])] = int(r[1] or 0)
            max_seen = max(counts.values(), default=0)
            null_vol = max(max_seen, self._SEMANTIC_SPARSE_EPISODE_MAX_ROWS + 1)
            return [null_vol if src is None else counts.get(src, 0) for src in sources]
        if (table, col) == ("raw_events", "source"):
            probe_cap = self._SEMANTIC_RAW_VOLUME_PROBE_CAP
            out: list[int] = []
            for src in sources:
                if src is None:
                    out.append(probe_cap)
                    continue
                cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM (SELECT 1 FROM raw_events WHERE source = ? LIMIT ?)",
                        (src, probe_cap),
                    ).fetchone()[0]
                    or 0
                )
                out.append(cnt)
            return out
        raise ValueError(f"Unsupported semantic source table/column: {table}.{col}")

    @staticmethod
    def _interleave_source_buckets(
        buckets: list[list[sqlite3.Row]],
        cap: int,
        *,
        source_volumes: list[int] | None = None,
        sparse_abs_cap: int = 250,
        target_cap: int | None = None,
    ) -> list[sqlite3.Row]:
        """Round-robin interleave rows across per-source buckets up to `cap` items.

        When `source_volumes` is provided, active low-volume sources (`0 < vol <= sparse_abs_cap`
        and `vol * 3 <= max_vol`) receive a bounded guaranteed floor in Pass 1 (sparsest first)
        before Pass 2 round-robins the remaining budget across dense and rotated sparse sources.
        """
        if cap <= 0 or not buckets:
            return []
        active: list[tuple[int, list[sqlite3.Row], int | None]] = [
            (
                idx,
                b,
                (
                    int(source_volumes[idx])
                    if source_volumes is not None and idx < len(source_volumes)
                    else None
                ),
            )
            for idx, b in enumerate(buckets)
            if b
        ]
        if not active:
            return []

        out: list[sqlite3.Row] = []
        seen_ids: set[str] = set()
        cursors: dict[int, int] = {idx: 0 for idx, _, _ in active}

        def _take_one(orig_idx: int, bucket: list[sqlite3.Row]) -> bool:
            pos = cursors[orig_idx]
            while pos < len(bucket):
                row = bucket[pos]
                pos += 1
                rid = str(row["id"])
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                out.append(row)
                cursors[orig_idx] = pos
                return True
            cursors[orig_idx] = pos
            return False

        vols = [v for _, _, v in active if v is not None]
        max_vol = max(vols) if vols else 0
        sparse: list[tuple[int, list[sqlite3.Row], int]] = []
        dense: list[tuple[int, list[sqlite3.Row]]] = []
        if source_volumes is not None and len(active) > 1 and max_vol > 0:
            for orig_idx, bucket, vol in active:
                if vol is not None and 0 < vol <= sparse_abs_cap and vol * 3 <= max_vol:
                    sparse.append((orig_idx, bucket, vol))
                else:
                    dense.append((orig_idx, bucket))
            sparse.sort(key=lambda item: (item[2], item[0]))

        if sparse and dense:
            budget_base = max(1, int(target_cap)) if target_cap is not None else cap
            sparse_budget = min(
                cap,
                min(budget_base, max(len(sparse), int(budget_base * 0.45))),
            )
            per_sparse_cap = max(4, min(16, budget_base // 3))
            sparse_limit = min(sparse_budget, len(sparse) * per_sparse_cap)
            sparse_taken: Counter[int] = Counter()
            next_sparse_idx = 0
            while len(out) < sparse_limit:
                progressed = False
                for s_pos, (orig_idx, bucket, _) in enumerate(sparse):
                    if len(out) >= sparse_limit:
                        break
                    if sparse_taken[orig_idx] >= per_sparse_cap:
                        continue
                    if _take_one(orig_idx, bucket):
                        sparse_taken[orig_idx] += 1
                        next_sparse_idx = (s_pos + 1) % len(sparse)
                        progressed = True
                if not progressed:
                    break
            pass2_order: list[tuple[int, list[sqlite3.Row]]] = [
                *dense,
                *((oi, b) for oi, b, _ in sparse[next_sparse_idx:]),
                *((oi, b) for oi, b, _ in sparse[:next_sparse_idx]),
            ]
        else:
            pass2_order = [(orig_idx, bucket) for orig_idx, bucket, _ in active]

        while len(out) < cap:
            progressed = False
            for orig_idx, bucket in pass2_order:
                if _take_one(orig_idx, bucket):
                    progressed = True
                if len(out) >= cap:
                    break
            if not progressed:
                break
        return out

    _DEFAULT_SEMANTIC_KIND_WEIGHTS: dict[str, float] = {
        "episode": 0.45,
        "raw": 0.55,
    }

    @staticmethod
    def _allocate_weighted_quotas(
        total: int,
        kinds: list[str],
        weights: dict[str, float],
    ) -> dict[str, int]:
        """Allocate integer item quotas summing to `total` by largest-remainder proportional rounding."""
        if total <= 0 or not kinds:
            return {k: 0 for k in kinds}
        raw_w = [max(0.0, float(weights.get(k, 1.0))) for k in kinds]
        sum_w = sum(raw_w)
        if sum_w <= 0.0:
            raw_w = [1.0 for _ in kinds]
            sum_w = float(len(kinds))
        exact = [total * (w / sum_w) for w in raw_w]
        alloc = [int(v) for v in exact]
        rem = total - sum(alloc)
        if rem > 0:
            order = sorted(
                range(len(kinds)),
                key=lambda i: (-(exact[i] - alloc[i]), -raw_w[i], i),
            )
            for idx in order[:rem]:
                alloc[idx] += 1
        return {k: alloc[i] for i, k in enumerate(kinds)}

    def _index_semantic_core(
        self,
        *,
        kinds: tuple[str, ...],
        model_name: str | None,
        embed_cache: Any | None,
        limit_per_kind: int | None,
        total_limit: int | None,
        raw_ids: list[str] | None,
        contextualize_turns: bool,
        batch_size: int,
        agent: bool,
        time_budget_s: float | None,
        fail_open_on_embed_error: bool,
        cleanup_stale_models: bool = False,
        kind_weights: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        from .semantic import (
            DEFAULT_EMBED_MODEL,
            embed_texts_direct,
            semantic_available,
            text_sha256,
        )

        model = model_name or DEFAULT_EMBED_MODEL
        indexed_counts: dict[str, int] = {k: 0 for k in kinds}
        skipped_counts: dict[str, int] = {k: 0 for k in kinds}
        start_mono = time.monotonic()

        if not semantic_available():
            return {
                "status": "unavailable",
                "reason": "semantic_deps_unavailable",
                "indexed": {},
                "skipped": skipped_counts,
                "purged": 0,
                "stale_model_purged": 0,
                "total_indexed": 0,
                "has_more": False,
                "budget_exhausted": False,
                "elapsed_ms": 0,
                "model": model,
            }

        if self.read_only:
            if fail_open_on_embed_error:
                return {
                    "status": "skipped_read_only",
                    "indexed": indexed_counts,
                    "skipped": skipped_counts,
                    "purged": 0,
                    "stale_model_purged": 0,
                    "total_indexed": 0,
                    "has_more": False,
                    "budget_exhausted": False,
                    "elapsed_ms": 0,
                    "model": model,
                }
            raise HubStoreError("HubStore is open in read-only mode", status=403)

        deadline = (
            start_mono + max(0.0, float(time_budget_s))
            if time_budget_s is not None
            else None
        )
        now = now_ms()
        tool_purge_cap = (
            max(500, min(2000, int(total_limit) * 4))
            if total_limit is not None
            else None
        )
        purged = (
            self._purge_ineligible_semantic_vectors(
                kinds=kinds,
                at_ms=now,
                batch_size=500,
                max_tool_rows=tool_purge_cap,
                deadline=deadline,
            )
            if agent
            else 0
        )
        has_more_tool_vectors = False
        if agent and "raw" in kinds and tool_purge_cap is not None and purged > 0:
            with self._tx(False) as conn:
                has_more_tool_vectors = (
                    conn.execute(
                        f"""SELECT 1 FROM semantic_vectors sv
                            JOIN raw_events r ON r.id=sv.item_id
                            WHERE sv.item_kind='raw' AND {mechanical_ai_tool_sql('r')}
                            LIMIT 1"""
                    ).fetchone()
                    is not None
                )
        stale_model_purged = 0
        has_more_stale = False
        if cleanup_stale_models and (deadline is None or time.monotonic() < deadline):
            stale_cap = max(256, min(2000, int(total_limit or 128) * 4))
            stale_model_purged, has_more_stale = self._purge_stale_model_semantic_vectors(
                active_model=model,
                limit=stale_cap,
            )
            purged += stale_model_purged

        total_indexed = 0
        has_more = has_more_stale or has_more_tool_vectors
        budget_exhausted = False
        embed_error: str | None = None
        chunk_sz = max(1, min(int(batch_size or 32), 128))

        def _collect_for_kind(
            conn: sqlite3.Connection,
            kind: str,
            kind_cap: int | None,
        ) -> tuple[
            list[tuple[str, str, str, int]],
            list[tuple[str, str, int]],
            dict[str, tuple[int, int]],
            dict[str, str],
            dict[str, set[str]],
            int,
            bool,
        ]:
            raw_scope_r = self._semantic_raw_scope_sql(conn, "r", at_ms=now, agent=agent)
            ep_scope_e = self._semantic_episode_scope_sql("e", at_ms=now, agent=agent)
            mem_scope_m = self._semantic_memory_scope_sql(conn, "m", at_ms=now, agent=agent)
            use_delta_sql = (
                kind_cap is not None
                and raw_ids is None
                and not (kind == "raw" and contextualize_turns)
            )
            fetch_lim = int(kind_cap) + 1 if (use_delta_sql and kind_cap is not None) else None
            pending_out: list[tuple[str, str, str, int]] = []
            touch_out: list[tuple[str, str, int]] = []
            versions_out: dict[str, tuple[int, int]] = {}
            prev_turn_out: dict[str, str] = {}
            emitted_chunks: dict[str, set[str]] = {}
            skipped_local = 0
            more_local = False

            if kind == "episode":
                if use_delta_sql and fetch_lim is not None:
                    prim_srcs, low_srcs, has_null_src = self._ordered_semantic_sources(
                        conn, table="episodes", col="primary_source", agent=agent
                    )

                    def _fetch_ep_bucket(src: str | None, lim: int) -> list[sqlite3.Row]:
                        if src is None:
                            src_pred = "(e.primary_source IS NULL OR TRIM(e.primary_source)='')"
                            base_params: list[Any] = [model]
                        else:
                            src_pred = "e.primary_source=?"
                            base_params = [model, src]
                        unindexed = conn.execute(
                            f"""SELECT e.id, e.title, e.summary, e.overview, e.revision, e.updated_at,
                                       sv.text_hash AS existing_hash
                                FROM episodes e
                                LEFT JOIN semantic_vectors sv
                                  ON sv.item_kind='episode' AND sv.item_id=e.id AND sv.model=?
                                WHERE {ep_scope_e} AND {src_pred} AND sv.item_id IS NULL
                                ORDER BY e.t_end DESC, e.id DESC
                                LIMIT ?""",
                            [*base_params, lim],
                        ).fetchall()
                        if len(unindexed) >= lim:
                            return unindexed
                        rem = lim - len(unindexed)
                        updated = conn.execute(
                            f"""SELECT e.id, e.title, e.summary, e.overview, e.revision, e.updated_at,
                                       sv.text_hash AS existing_hash
                                FROM episodes e
                                JOIN semantic_vectors sv
                                  ON sv.item_kind='episode' AND sv.item_id=e.id AND sv.model=?
                                WHERE {ep_scope_e} AND {src_pred} AND e.updated_at > sv.updated_at
                                ORDER BY e.t_end DESC, e.id DESC
                                LIMIT ?""",
                            [*base_params, rem],
                        ).fetchall()
                        return [*unindexed, *updated]

                    tier1_keys: list[str | None] = list(prim_srcs)
                    if has_null_src:
                        tier1_keys.append(None)
                    ep_vols = self._semantic_source_volumes(
                        conn,
                        table="episodes",
                        col="primary_source",
                        sources=tier1_keys,
                        agent=agent,
                    )
                    ep_rows = self._interleave_source_buckets(
                        [_fetch_ep_bucket(src, fetch_lim) for src in tier1_keys],
                        fetch_lim,
                        source_volumes=ep_vols,
                        sparse_abs_cap=self._SEMANTIC_SPARSE_EPISODE_MAX_ROWS,
                        target_cap=kind_cap,
                    )
                    if len(ep_rows) < fetch_lim and low_srcs:
                        rem_lim = fetch_lim - len(ep_rows)
                        ep_rows.extend(
                            self._interleave_source_buckets(
                                [_fetch_ep_bucket(src, rem_lim) for src in low_srcs],
                                rem_lim,
                            )
                        )
                    if kind_cap is not None and len(ep_rows) > kind_cap:
                        more_local = True
                        ep_rows = ep_rows[:kind_cap]
                    existing_map = {str(r["id"]): r["existing_hash"] for r in ep_rows if r["existing_hash"]}
                else:
                    ep_rows = conn.execute(
                        f"""SELECT e.id, e.title, e.summary, e.overview, e.revision, e.updated_at
                            FROM episodes e WHERE {ep_scope_e} ORDER BY e.t_end DESC, e.id DESC"""
                    ).fetchall()
                    existing_map = {
                        str(r["item_id"]): str(r["text_hash"])
                        for r in conn.execute(
                            "SELECT item_id, text_hash FROM semantic_vectors WHERE item_kind='episode' AND model=?",
                            (model,),
                        ).fetchall()
                    }
                if agent:
                    versions_out = {str(r["id"]): (int(r["revision"]), int(r["updated_at"])) for r in ep_rows}
                for er in ep_rows:
                    eid = str(er["id"])
                    src_upd = int(er["updated_at"] or 0)
                    txt = f"{er['title']}\n{er['summary']}\n{er['overview']}".strip()
                    if len(txt) < 120:
                        turn_rows = conn.execute(
                            f"""SELECT r.actor, r.body_text FROM raw_events r
                               JOIN episode_events ee ON ee.raw_id = r.id
                               WHERE ee.episode_id=? AND {raw_scope_r}
                               ORDER BY r.t_start ASC LIMIT 40""",
                            (eid,),
                        ).fetchall()
                        user_parts = [
                            f"user: {(tr['body_text'] or '')[:320]}"
                            for tr in turn_rows
                            if str(tr["actor"] or "").lower() in ("self", "user")
                        ]
                        other_parts = [
                            f"{tr['actor'] or 'assistant'}: {(tr['body_text'] or '')[:220]}"
                            for tr in turn_rows
                            if str(tr["actor"] or "").lower() not in ("self", "user")
                        ]
                        joined = "\n".join(user_parts + other_parts)
                        txt = f"{txt}\n{joined}".strip()
                    if not txt:
                        continue
                    clipped = txt[:2000]
                    th = text_sha256(clipped)
                    if existing_map.get(eid) == th:
                        skipped_local += 1
                        if use_delta_sql:
                            touch_out.append((eid, th, src_upd))
                    else:
                        pending_out.append((eid, clipped, th, src_upd))

            elif kind == "episode_chunk":
                if use_delta_sql and fetch_lim is not None:
                    prim_srcs, low_srcs, has_null_src = self._ordered_semantic_sources(
                        conn, table="episodes", col="primary_source", agent=agent
                    )

                    def _fetch_epc_bucket(src: str | None, lim: int) -> list[sqlite3.Row]:
                        if src is None:
                            src_pred = "(e.primary_source IS NULL OR TRIM(e.primary_source)='')"
                            params: list[Any] = [model, model, lim]
                        else:
                            src_pred = "e.primary_source=?"
                            params = [src, model, model, lim]
                        return conn.execute(
                            f"""SELECT e.id, e.title, e.summary, e.overview, e.revision, e.updated_at
                                FROM episodes e
                                WHERE {ep_scope_e} AND {src_pred} AND (
                                    NOT EXISTS (
                                        SELECT 1 FROM semantic_vectors sv
                                        WHERE sv.item_kind='episode_chunk' AND sv.model=?
                                          AND sv.item_id>=e.id || '::' AND sv.item_id<e.id || ':;'
                                    )
                                    OR EXISTS (
                                        SELECT 1 FROM semantic_vectors sv
                                        WHERE sv.item_kind='episode_chunk' AND sv.model=?
                                          AND sv.item_id>=e.id || '::' AND sv.item_id<e.id || ':;'
                                          AND e.updated_at > sv.updated_at
                                    )
                                )
                                ORDER BY e.t_end DESC, e.id DESC
                                LIMIT ?""",
                            params,
                        ).fetchall()

                    tier1_keys: list[str | None] = list(prim_srcs)
                    if has_null_src:
                        tier1_keys.append(None)
                    epc_vols = self._semantic_source_volumes(
                        conn,
                        table="episodes",
                        col="primary_source",
                        sources=tier1_keys,
                        agent=agent,
                    )
                    ep_rows = self._interleave_source_buckets(
                        [_fetch_epc_bucket(src, fetch_lim) for src in tier1_keys],
                        fetch_lim,
                        source_volumes=epc_vols,
                        sparse_abs_cap=self._SEMANTIC_SPARSE_EPISODE_MAX_ROWS,
                        target_cap=kind_cap,
                    )
                    if len(ep_rows) < fetch_lim and low_srcs:
                        rem_lim = fetch_lim - len(ep_rows)
                        ep_rows.extend(
                            self._interleave_source_buckets(
                                [_fetch_epc_bucket(src, rem_lim) for src in low_srcs],
                                rem_lim,
                            )
                        )
                    if kind_cap is not None and len(ep_rows) > kind_cap:
                        more_local = True
                        ep_rows = ep_rows[:kind_cap]
                    existing_map = {}
                    for er in ep_rows:
                        eid = str(er["id"])
                        for sr in conn.execute(
                            "SELECT item_id, text_hash FROM semantic_vectors "
                            "WHERE item_kind='episode_chunk' AND model=? AND item_id>=? AND item_id<?",
                            (model, eid + "::", eid + ":;"),
                        ).fetchall():
                            existing_map[str(sr["item_id"])] = str(sr["text_hash"])
                else:
                    ep_rows = conn.execute(
                        f"""SELECT e.id, e.title, e.summary, e.overview, e.revision, e.updated_at
                            FROM episodes e WHERE {ep_scope_e} ORDER BY e.t_end DESC, e.id DESC"""
                    ).fetchall()
                    existing_map = {
                        str(r["item_id"]): str(r["text_hash"])
                        for r in conn.execute(
                            "SELECT item_id, text_hash FROM semantic_vectors WHERE item_kind='episode_chunk' AND model=?",
                            (model,),
                        ).fetchall()
                    }
                if agent:
                    versions_out = {str(r["id"]): (int(r["revision"]), int(r["updated_at"])) for r in ep_rows}
                for er in ep_rows:
                    eid = str(er["id"])
                    src_upd = int(er["updated_at"] or 0)
                    ep_chunks: list[tuple[str, str]] = []
                    summary_txt = f"{er['title']}\n{er['summary']}\n{er['overview']}".strip()
                    if len(summary_txt) >= 120:
                        ep_chunks.append((f"{eid}::s0", summary_txt[:1500]))
                    else:
                        turn_rows = conn.execute(
                            f"""SELECT r.actor, r.body_text FROM raw_events r
                               JOIN episode_events ee ON ee.raw_id = r.id
                               WHERE ee.episode_id=? AND {raw_scope_r}
                               ORDER BY r.t_start ASC LIMIT 60""",
                            (eid,),
                        ).fetchall()
                        user_turns = [
                            (tr["body_text"] or "").strip()[:420]
                            for tr in turn_rows
                            if str(tr["actor"] or "").lower() in ("self", "user")
                            and (tr["body_text"] or "").strip()
                        ]
                        asst_turns = [
                            (tr["body_text"] or "").strip()[:300]
                            for tr in turn_rows
                            if str(tr["actor"] or "").lower() not in ("self", "user")
                            and (tr["body_text"] or "").strip()
                        ]
                        step = 3
                        for cidx in range(0, len(user_turns), step):
                            grp = user_turns[cidx : cidx + step]
                            chunk_txt = f"{er['title']}\n" + "\n".join(grp)
                            ep_chunks.append((f"{eid}::u{cidx // step}", chunk_txt[:1400]))
                        if asst_turns:
                            asst_txt = f"{er['title']}\n" + "\n".join(asst_turns[:4])
                            ep_chunks.append((f"{eid}::a0", asst_txt[:1400]))
                        elif not user_turns and summary_txt:
                            ep_chunks.append((f"{eid}::s0", summary_txt[:1400]))
                    if not ep_chunks:
                        continue
                    emitted_chunks[eid] = {cid for cid, _ in ep_chunks}
                    for cid, ctxt in ep_chunks:
                        th = text_sha256(ctxt)
                        if existing_map.get(cid) == th:
                            skipped_local += 1
                            if use_delta_sql:
                                touch_out.append((cid, th, src_upd))
                        else:
                            pending_out.append((cid, ctxt, th, src_upd))

            elif kind == "memory":
                if use_delta_sql and fetch_lim is not None:
                    rows = conn.execute(
                        f"""SELECT m.id, m.title, m.body, m.updated_at, sv.text_hash AS existing_hash
                            FROM memories m
                            LEFT JOIN semantic_vectors sv
                              ON sv.item_kind='memory' AND sv.item_id=m.id AND sv.model=?
                            WHERE {mem_scope_m}
                              AND (sv.item_id IS NULL OR m.updated_at > sv.updated_at)
                            ORDER BY CASE WHEN sv.item_id IS NULL THEN 0 ELSE 1 END, m.updated_at DESC, m.id DESC
                            LIMIT ?""",
                        (model, fetch_lim),
                    ).fetchall()
                    if kind_cap is not None and len(rows) > kind_cap:
                        more_local = True
                        rows = rows[:kind_cap]
                    existing_map = {str(r["id"]): r["existing_hash"] for r in rows if r["existing_hash"]}
                else:
                    rows = conn.execute(
                        f"""SELECT m.id, m.title, m.body, m.updated_at
                            FROM memories m WHERE {mem_scope_m} ORDER BY m.updated_at DESC, m.id DESC"""
                    ).fetchall()
                    existing_map = {
                        str(r["item_id"]): str(r["text_hash"])
                        for r in conn.execute(
                            "SELECT item_id, text_hash FROM semantic_vectors WHERE item_kind='memory' AND model=?",
                            (model,),
                        ).fetchall()
                    }
                for r in rows:
                    mid = str(r["id"])
                    src_upd = int(r["updated_at"] or 0)
                    txt = f"{r['title']}\n{r['body']}"[:2000]
                    th = text_sha256(txt)
                    if existing_map.get(mid) == th:
                        skipped_local += 1
                        if use_delta_sql:
                            touch_out.append((mid, th, src_upd))
                    else:
                        pending_out.append((mid, txt, th, src_upd))

            elif kind == "raw":
                if raw_ids is not None:
                    if not raw_ids:
                        return [], [], {}, {}, {}, 0, False
                    ph = ",".join("?" for _ in raw_ids)
                    rows = conn.execute(
                        f"""SELECT r.id, r.episode_id, r.t_start, r.actor, r.title, r.body_text,
                                   r.revision, r.updated_at
                            FROM raw_events r
                            WHERE {raw_scope_r} AND r.id IN ({ph})
                            ORDER BY r.episode_id, r.t_start ASC, r.id ASC""",
                        raw_ids,
                    ).fetchall()
                    existing_map = {
                        str(r["item_id"]): str(r["text_hash"])
                        for r in conn.execute(
                            "SELECT item_id, text_hash FROM semantic_vectors WHERE item_kind='raw' AND model=?",
                            (model,),
                        ).fetchall()
                    }
                elif use_delta_sql and fetch_lim is not None:
                    prim_srcs, low_srcs, has_null_src = self._ordered_semantic_sources(
                        conn, table="raw_events", col="source", agent=agent
                    )
                    len_expr = "(LENGTH(TRIM(COALESCE(r.title,''))) + LENGTH(TRIM(COALESCE(r.body_text,''))))"

                    def _fetch_raw_bucket(
                        src: str | None, *, rich_only: bool, lim: int
                    ) -> list[sqlite3.Row]:
                        len_pred = (
                            f"{len_expr} >= {self._SEMANTIC_MIN_RICH_CHARS}"
                            if rich_only
                            else f"{len_expr} < {self._SEMANTIC_MIN_RICH_CHARS}"
                        )
                        if src is None:
                            src_pred = "(r.source IS NULL OR TRIM(r.source)='')"
                            base_params: list[Any] = [model]
                        else:
                            src_pred = "r.source=?"
                            base_params = [model, src]
                        unindexed = conn.execute(
                            f"""SELECT r.id, r.episode_id, r.t_start, r.actor, r.title, r.body_text,
                                       r.revision, r.updated_at, sv.text_hash AS existing_hash
                                FROM raw_events r
                                LEFT JOIN semantic_vectors sv
                                  ON sv.item_kind='raw' AND sv.item_id=r.id AND sv.model=?
                                WHERE {raw_scope_r} AND {src_pred} AND {len_pred}
                                  AND sv.item_id IS NULL
                                ORDER BY r.t_start DESC, r.id DESC
                                LIMIT ?""",
                            [*base_params, lim],
                        ).fetchall()
                        if len(unindexed) >= lim:
                            return unindexed
                        rem = lim - len(unindexed)
                        updated = conn.execute(
                            f"""SELECT r.id, r.episode_id, r.t_start, r.actor, r.title, r.body_text,
                                       r.revision, r.updated_at, sv.text_hash AS existing_hash
                                FROM raw_events r
                                JOIN semantic_vectors sv
                                  ON sv.item_kind='raw' AND sv.item_id=r.id AND sv.model=?
                                WHERE {raw_scope_r} AND {src_pred} AND {len_pred}
                                  AND r.updated_at > sv.updated_at
                                ORDER BY r.t_start DESC, r.id DESC
                                LIMIT ?""",
                            [*base_params, rem],
                        ).fetchall()
                        return [*unindexed, *updated]

                    tier1_keys: list[str | None] = list(prim_srcs)
                    if has_null_src:
                        tier1_keys.append(None)
                    raw_vols = self._semantic_source_volumes(
                        conn,
                        table="raw_events",
                        col="source",
                        sources=tier1_keys,
                        agent=agent,
                    )
                    rows = self._interleave_source_buckets(
                        [
                            _fetch_raw_bucket(src, rich_only=True, lim=fetch_lim)
                            for src in tier1_keys
                        ],
                        fetch_lim,
                        source_volumes=raw_vols,
                        sparse_abs_cap=self._SEMANTIC_SPARSE_RAW_MAX_ROWS,
                        target_cap=kind_cap,
                    )
                    if len(rows) < fetch_lim and low_srcs:
                        rem_lim = fetch_lim - len(rows)
                        rows.extend(
                            self._interleave_source_buckets(
                                [
                                    _fetch_raw_bucket(src, rich_only=True, lim=rem_lim)
                                    for src in low_srcs
                                ],
                                rem_lim,
                            )
                        )
                    if len(rows) < fetch_lim:
                        rem_lim = fetch_lim - len(rows)
                        stub_keys: list[str | None] = [*tier1_keys, *low_srcs]
                        rows.extend(
                            self._interleave_source_buckets(
                                [
                                    _fetch_raw_bucket(src, rich_only=False, lim=rem_lim)
                                    for src in stub_keys
                                ],
                                rem_lim,
                            )
                        )
                    if kind_cap is not None and len(rows) > kind_cap:
                        more_local = True
                        rows = rows[:kind_cap]
                    existing_map = {str(r["id"]): r["existing_hash"] for r in rows if r["existing_hash"]}
                else:
                    order_sql = "r.episode_id, r.t_start ASC, r.id ASC" if contextualize_turns else "r.t_start DESC, r.id DESC"
                    rows = conn.execute(
                        f"""SELECT r.id, r.episode_id, r.t_start, r.actor, r.title, r.body_text,
                                   r.revision, r.updated_at
                            FROM raw_events r WHERE {raw_scope_r} ORDER BY {order_sql}"""
                    ).fetchall()
                    existing_map = {
                        str(r["item_id"]): str(r["text_hash"])
                        for r in conn.execute(
                            "SELECT item_id, text_hash FROM semantic_vectors WHERE item_kind='raw' AND model=?",
                            (model,),
                        ).fetchall()
                    }
                if agent:
                    versions_out = {str(r["id"]): (int(r["revision"]), int(r["updated_at"])) for r in rows}
                if not contextualize_turns:
                    for r in rows:
                        rid = str(r["id"])
                        src_upd = int(r["updated_at"] or 0)
                        txt = f"{r['title']}\n{r['body_text']}"[:2000]
                        th = text_sha256(txt)
                        if existing_map.get(rid) == th:
                            skipped_local += 1
                            if use_delta_sql:
                                touch_out.append((rid, th, src_upd))
                        else:
                            pending_out.append((rid, txt, th, src_upd))
                else:
                    prev_ep: str | None = None
                    prev_actor = ""
                    prev_body = ""
                    prev_id = ""
                    for r in rows:
                        rid = str(r["id"])
                        src_upd = int(r["updated_at"] or 0)
                        ep_id = r["episode_id"]
                        body = str(r["body_text"] or "")
                        base_txt = f"{r['title']}\n{body[:1350]}"
                        if ep_id and ep_id == prev_ep and prev_body:
                            prev_turn_out[rid] = prev_id
                            ctx_txt = f"{base_txt}\n[prev {prev_actor}]: {prev_body[:240]}"
                        else:
                            ctx_txt = base_txt
                        clipped = ctx_txt[:1800]
                        th = text_sha256(clipped)
                        if existing_map.get(rid) == th:
                            skipped_local += 1
                        else:
                            pending_out.append((rid, clipped, th, src_upd))
                        prev_id = rid
                        prev_ep = ep_id
                        prev_actor = str(r["actor"] or "")
                        prev_body = body

            if kind_cap is not None and len(pending_out) > kind_cap:
                truncated = pending_out[kind_cap:]
                pending_out = pending_out[:kind_cap]
                more_local = True
                if kind == "episode_chunk" and emitted_chunks:
                    for trunc_cid, _, _, _ in truncated:
                        emitted_chunks.pop(trunc_cid.rsplit("::", 1)[0], None)

            return (
                pending_out,
                touch_out,
                versions_out,
                prev_turn_out,
                emitted_chunks,
                skipped_local,
                more_local,
            )

        def _run_kind_slice(
            kind: str,
            kind_cap: int | None,
            slice_deadline: float | None,
            *,
            is_global_deadline: bool,
        ) -> tuple[int, int, bool, bool]:
            """Execute one bounded collection + micro-batch embedding slice for `kind`.

            Returns `(indexed_in_slice, touched_in_slice, kind_has_more, hit_global_deadline)`.
            """
            nonlocal total_indexed, has_more, budget_exhausted, embed_error
            if kind_cap is not None and kind_cap <= 0:
                with self._tx(False) as conn:
                    more = self._has_pending_semantic_work(conn, kind, model, at_ms=now, agent=agent)
                if more:
                    has_more = True
                return 0, 0, more, False
            if deadline is not None and time.monotonic() >= deadline:
                with self._tx(False) as conn:
                    more = self._has_pending_semantic_work(conn, kind, model, at_ms=now, agent=agent)
                if more:
                    budget_exhausted = True
                    has_more = True
                return 0, 0, more, True

            with self._tx(False) as conn:
                (
                    pending,
                    unchanged_touch,
                    versions,
                    previous_turn,
                    emitted_chunks,
                    skipped_local,
                    more_local,
                ) = _collect_for_kind(conn, kind, kind_cap)

            skipped_counts[kind] += skipped_local
            kind_more = bool(more_local)
            if kind_more:
                has_more = True

            touched_in_slice = len(unchanged_touch)
            if unchanged_touch:
                touch_now = now_ms()
                with self._tx(True) as conn:
                    conn.executemany(
                        """UPDATE semantic_vectors SET updated_at=?
                           WHERE item_kind=? AND item_id=? AND model=? AND text_hash=?""",
                        [
                            (max(touch_now, src_upd), kind, iid, model, th)
                            for iid, th, src_upd in unchanged_touch
                        ],
                    )
                    if kind == "episode_chunk" and emitted_chunks:
                        pending_eps = {iid.rsplit("::", 1)[0] for iid, _, _, _ in pending}
                        for eid, valid_cids in emitted_chunks.items():
                            if eid in pending_eps:
                                continue
                            ph = ",".join("?" for _ in valid_cids)
                            conn.execute(
                                f"""DELETE FROM semantic_vectors
                                    WHERE item_kind='episode_chunk' AND model=?
                                      AND item_id>=? AND item_id<? AND item_id NOT IN ({ph})""",
                                [model, eid + "::", eid + ":;", *sorted(valid_cids)],
                            )

            if not pending:
                return 0, touched_in_slice, kind_more, False

            ep_remaining_chunks: Counter[str] = Counter()
            if kind == "episode_chunk":
                for iid, _, _, _ in pending:
                    ep_remaining_chunks[iid.rsplit("::", 1)[0]] += 1

            indexed_in_slice = 0
            hit_global = False
            for start in range(0, len(pending), chunk_sz):
                now_mono = time.monotonic()
                if deadline is not None and now_mono >= deadline:
                    budget_exhausted = True
                    has_more = True
                    kind_more = True
                    hit_global = True
                    break
                if (
                    not is_global_deadline
                    and start > 0
                    and slice_deadline is not None
                    and now_mono >= slice_deadline
                ):
                    has_more = True
                    kind_more = True
                    break
                chunk = pending[start : start + chunk_sz]
                texts = [t for _, t, _, _ in chunk]
                try:
                    if embed_cache is not None:
                        mat = embed_cache.embed_texts(texts, model_name=model, batch_size=chunk_sz)
                    else:
                        mat = embed_texts_direct(texts, model_name=model, batch_size=chunk_sz)
                except (OSError, RuntimeError, ImportError, ValueError) as exc:
                    if fail_open_on_embed_error:
                        embed_error = f"{type(exc).__name__}: {exc}"
                        has_more = True
                        kind_more = True
                        break
                    raise

                dim = int(mat.shape[1]) if getattr(mat, "ndim", 0) == 2 else 0
                write_now = now_ms()
                rows_to_write = [
                    (
                        kind,
                        iid,
                        model,
                        dim,
                        th,
                        mat[idx].tobytes() if hasattr(mat[idx], "tobytes") else bytes(mat[idx]),
                        max(write_now, src_upd),
                    )
                    for idx, (iid, _, th, src_upd) in enumerate(chunk)
                ]
                completed_eps_in_chunk: set[str] = set()
                if kind == "episode_chunk":
                    for iid, _, _, _ in chunk:
                        eid = iid.rsplit("::", 1)[0]
                        ep_remaining_chunks[eid] -= 1
                        if ep_remaining_chunks[eid] <= 0:
                            completed_eps_in_chunk.add(eid)

                with self._tx(True) as conn:
                    # Model inference ran outside the writer lock. Re-verify strict eligibility
                    # and revisions atomically so concurrent withdrawals/deletes/downgrades always win.
                    if agent and kind == "raw":
                        check_ids = {r[1] for r in rows_to_write}
                        for r in rows_to_write:
                            prev_id = previous_turn.get(r[1])
                            if prev_id:
                                check_ids.add(prev_id)
                        raw_scope_w = self._semantic_raw_scope_sql(conn, at_ms=write_now, agent=True)
                        current_ids = {
                            str(row["id"])
                            for row in conn.execute(
                                f"""SELECT id, revision, updated_at FROM raw_events
                                    WHERE id IN (SELECT value FROM json_each(?)) AND {raw_scope_w}""",
                                (json.dumps(sorted(check_ids)),),
                            )
                            if versions.get(str(row["id"])) == (int(row["revision"]), int(row["updated_at"]))
                        }
                        rows_to_write = [
                            r
                            for r in rows_to_write
                            if r[1] in current_ids and previous_turn.get(r[1], r[1]) in current_ids
                        ]
                    elif agent and kind in ("episode", "episode_chunk"):
                        check_ep_ids = sorted(
                            {
                                (r[1].rsplit("::", 1)[0] if kind == "episode_chunk" else r[1])
                                for r in rows_to_write
                            }
                        )
                        ep_scope_w = self._semantic_episode_scope_sql("episodes", at_ms=write_now, agent=True)
                        current_ids = {
                            str(row["id"])
                            for row in conn.execute(
                                f"""SELECT id, revision, updated_at FROM episodes
                                    WHERE id IN (SELECT value FROM json_each(?)) AND {ep_scope_w}""",
                                (json.dumps(check_ep_ids),),
                            )
                            if versions.get(str(row["id"])) == (int(row["revision"]), int(row["updated_at"]))
                        }
                        rows_to_write = [
                            r
                            for r in rows_to_write
                            if (r[1].rsplit("::", 1)[0] if kind == "episode_chunk" else r[1]) in current_ids
                        ]
                        completed_eps_in_chunk &= current_ids
                    elif agent and kind == "memory":
                        mem_scope_w = self._semantic_memory_scope_sql(
                            conn, "memories", at_ms=write_now, agent=True
                        )
                        current_mems = {
                            str(row["id"]): text_sha256(f"{row['title']}\n{row['body']}"[:2000])
                            for row in conn.execute(
                                f"""SELECT id, title, body FROM memories
                                    WHERE id IN (SELECT value FROM json_each(?)) AND {mem_scope_w}""",
                                (json.dumps([r[1] for r in rows_to_write]),),
                            )
                        }
                        rows_to_write = [r for r in rows_to_write if current_mems.get(r[1]) == r[4]]

                    if rows_to_write:
                        conn.executemany(
                            """INSERT INTO semantic_vectors
                               (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?)
                               ON CONFLICT(item_kind, item_id, model) DO UPDATE SET
                                 dim=excluded.dim, text_hash=excluded.text_hash,
                                 vec_blob=excluded.vec_blob, updated_at=excluded.updated_at""",
                            rows_to_write,
                        )
                    if kind == "episode_chunk" and completed_eps_in_chunk:
                        for eid in sorted(completed_eps_in_chunk):
                            valid_cids = emitted_chunks.get(eid)
                            if not valid_cids:
                                continue
                            ph = ",".join("?" for _ in valid_cids)
                            conn.execute(
                                f"""DELETE FROM semantic_vectors
                                    WHERE item_kind='episode_chunk' AND model=?
                                      AND item_id>=? AND item_id<? AND item_id NOT IN ({ph})""",
                                [model, eid + "::", eid + ":;", *sorted(valid_cids)],
                            )

                if rows_to_write:
                    n_written = len(rows_to_write)
                    indexed_counts[kind] += n_written
                    indexed_in_slice += n_written
                    total_indexed += n_written
                    self._invalidate_semantic_cache()

            return indexed_in_slice, touched_in_slice, kind_more, hit_global

        unique_kinds = list(dict.fromkeys(kinds))
        use_interleaved_quota = (
            total_limit is not None
            and limit_per_kind is None
            and len(unique_kinds) > 1
        )
        if not use_interleaved_quota:
            for kind in kinds:
                if embed_error is not None:
                    break
                kind_cap = limit_per_kind
                if total_limit is not None:
                    rem_total = max(0, int(total_limit) - total_indexed)
                    kind_cap = rem_total if kind_cap is None else min(kind_cap, rem_total)
                _, _, _, hit_global = _run_kind_slice(
                    kind,
                    kind_cap,
                    deadline,
                    is_global_deadline=True,
                )
                if hit_global:
                    break
        else:
            # Phase 1: Drain `memory` first up to `min(rem_total, max(32, total_limit))`
            # (tiny high-signal table reaches 100% coverage immediately).
            hit_global_stop = False
            if "memory" in unique_kinds and embed_error is None:
                rem_total = max(0, int(total_limit) - total_indexed)
                mem_cap = min(rem_total, max(32, int(total_limit)))
                _, _, _, hit_global_stop = _run_kind_slice(
                    "memory",
                    mem_cap,
                    deadline,
                    is_global_deadline=True,
                )

            # Phase 2: Proportional interleaving across remaining kinds (`episode: 0.45`,
            # `raw: 0.55` by default) with automatic work-stealing rollover when a kind drains early.
            active_kinds = [k for k in unique_kinds if k != "memory"]
            eff_weights: dict[str, float] = dict(self._DEFAULT_SEMANTIC_KIND_WEIGHTS)
            if kind_weights:
                for wk, wv in kind_weights.items():
                    try:
                        fval = float(wv)
                    except (TypeError, ValueError):
                        continue
                    if fval >= 0.0:
                        eff_weights[str(wk)] = fval

            while active_kinds and embed_error is None and not hit_global_stop:
                rem_total = max(0, int(total_limit) - total_indexed)
                if rem_total <= 0:
                    if not has_more:
                        with self._tx(False) as conn:
                            for rem_kind in active_kinds:
                                if self._has_pending_semantic_work(
                                    conn, rem_kind, model, at_ms=now, agent=agent
                                ):
                                    has_more = True
                                    break
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    with self._tx(False) as conn:
                        for rem_kind in active_kinds:
                            if self._has_pending_semantic_work(
                                conn, rem_kind, model, at_ms=now, agent=agent
                            ):
                                budget_exhausted = True
                                has_more = True
                                break
                    break

                quotas = self._allocate_weighted_quotas(rem_total, active_kinds, eff_weights)
                next_active: list[str] = []
                round_progress = False
                for idx, kind in enumerate(active_kinds):
                    if embed_error is not None:
                        break
                    cur_rem = max(0, int(total_limit) - total_indexed)
                    if cur_rem <= 0:
                        next_active.extend(active_kinds[idx:])
                        break
                    if deadline is not None and time.monotonic() >= deadline:
                        next_active.extend(active_kinds[idx:])
                        break
                    is_sole_remaining = (idx == len(active_kinds) - 1) and not next_active
                    slice_cap = cur_rem if is_sole_remaining else min(cur_rem, quotas.get(kind, 0))
                    if slice_cap <= 0:
                        next_active.append(kind)
                        continue
                    remaining_peers = len(active_kinds) - idx - 1
                    if deadline is None or (remaining_peers == 0 and not next_active):
                        slice_deadline = deadline
                        is_global = True
                    else:
                        now_m = time.monotonic()
                        rem_t = max(0.0, deadline - now_m)
                        rem_w_sum = sum(
                            max(0.0, float(eff_weights.get(k, 1.0)))
                            for k in active_kinds[idx:]
                        )
                        kind_w = max(0.0, float(eff_weights.get(kind, 1.0)))
                        share_frac = (
                            kind_w / rem_w_sum
                            if rem_w_sum > 0.0
                            else 1.0 / max(1, len(active_kinds) - idx)
                        )
                        slice_deadline = min(deadline, now_m + rem_t * share_frac)
                        is_global = slice_deadline >= deadline - 1e-6

                    n_idx, n_touch, kind_more, hit_global = _run_kind_slice(
                        kind,
                        slice_cap,
                        slice_deadline,
                        is_global_deadline=is_global,
                    )
                    if n_idx > 0 or n_touch > 0:
                        round_progress = True
                    if kind_more:
                        next_active.append(kind)
                        has_more = True
                    if hit_global:
                        hit_global_stop = True
                        next_active.extend(active_kinds[idx + 1 :])
                        break

                if not next_active or hit_global_stop:
                    break
                if not round_progress:
                    if deadline is not None and time.monotonic() >= deadline:
                        budget_exhausted = True
                        has_more = True
                    break
                active_kinds = next_active

        status = (
            "unavailable"
            if embed_error is not None and total_indexed == 0
            else ("partial" if embed_error is not None else "ok")
        )
        result: dict[str, Any] = {
            "status": status,
            "model": model,
            "indexed": indexed_counts,
            "skipped": skipped_counts,
            "purged": purged,
            "stale_model_purged": stale_model_purged,
            "total_indexed": total_indexed,
            "has_more": has_more,
            "budget_exhausted": budget_exhausted,
            "elapsed_ms": int((time.monotonic() - start_mono) * 1000),
        }
        if embed_error is not None:
            result["reason"] = "embedder_error"
            result["error"] = embed_error
        return result

    def index_semantic(
        self,
        *,
        kinds: tuple[str, ...] = ("episode", "memory", "raw"),
        model_name: str | None = None,
        embed_cache: Any | None = None,
        limit_per_kind: int | None = None,
        raw_ids: list[str] | None = None,
        contextualize_turns: bool = False,
        batch_size: int = 64,
        agent: bool = True,
        time_budget_s: float | None = None,
    ) -> dict[str, Any]:
        """Incrementally compute and store L2-normalized local embeddings in `semantic_vectors`."""
        return self._index_semantic_core(
            kinds=kinds,
            model_name=model_name,
            embed_cache=embed_cache,
            limit_per_kind=limit_per_kind,
            total_limit=None,
            raw_ids=raw_ids,
            contextualize_turns=contextualize_turns,
            batch_size=batch_size,
            agent=agent,
            time_budget_s=time_budget_s,
            fail_open_on_embed_error=False,
            cleanup_stale_models=False,
        )

    def index_semantic_incremental(
        self,
        *,
        kinds: tuple[str, ...] = ("memory", "episode", "raw"),
        limit: int = 128,
        time_budget_s: float = 8.0,
        model_name: str | None = None,
        embed_cache: Any | None = None,
        batch_size: int = 32,
        agent: bool = True,
        cleanup_stale_models: bool = True,
        kind_weights: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Safely index a bounded incremental batch of eligible shareable items into `semantic_vectors`.

        Designed for background/post-Dream operation:
        - Strictly enforces `privacy_tier == 'shareable'`, non-deleted, non-expired `valid_until`,
          and `rm_voice_allowed` eligibility when `agent=True`.
        - When indexing multiple kinds under a shared `limit`, drains `memory` first and then
          interleaves remaining kinds proportionally (`episode: 0.45`, `raw: 0.55` by default,
          overridable via `kind_weights`) with automatic work-stealing rollover when a kind drains early.
        - Stratifies `episode` and `raw` selection round-robin across knowledge-rich sources
          (skipping `<24`-char stubs while richer content exists) so partial indexes stay balanced.
        - Performs bounded lock-safe cleanup of superseded embedding model rows (`model != active`).
        - Runs ONNX embedding outside SQLite write locks in small micro-batches and stops cleanly
          once `limit` or `time_budget_s` is reached, failing open if the local embedder is absent.
        """
        return self._index_semantic_core(
            kinds=kinds,
            model_name=model_name,
            embed_cache=embed_cache,
            limit_per_kind=None,
            total_limit=max(0, int(limit)),
            raw_ids=None,
            contextualize_turns=False,
            batch_size=batch_size,
            agent=agent,
            time_budget_s=max(0.0, float(time_budget_s)),
            fail_open_on_embed_error=True,
            cleanup_stale_models=cleanup_stale_models,
            kind_weights=kind_weights,
        )

    def _invalidate_semantic_cache(self) -> None:
        if hasattr(self, "_sem_cache"):
            self._sem_cache.clear()

    def _load_semantic_matrix(
        self, conn: sqlite3.Connection, item_kind: str, model: str
    ) -> tuple[list[str], Any]:
        import numpy as np

        cache = getattr(self, "_sem_cache", None)
        if cache is None:
            cache = {}
            self._sem_cache = cache
        sig_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(updated_at), 0), COALESCE(MAX(rowid), 0) "
            "FROM semantic_vectors WHERE item_kind=? AND model=?",
            (item_kind, model),
        ).fetchone()
        sig = (
            (int(sig_row[0] or 0), int(sig_row[1] or 0), int(sig_row[2] or 0))
            if sig_row is not None
            else (0, 0, 0)
        )
        key = (item_kind, model)
        cached = cache.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1], cached[2]
        if sig[0] == 0:
            empty_ids: list[str] = []
            empty_mat = np.zeros((0, 0), dtype=np.float32)
            cache[key] = (sig, empty_ids, empty_mat)
            return empty_ids, empty_mat
        rows = conn.execute(
            "SELECT item_id, dim, vec_blob FROM semantic_vectors WHERE item_kind=? AND model=?",
            (item_kind, model),
        ).fetchall()
        if not rows:
            empty_ids = []
            empty_mat = np.zeros((0, 0), dtype=np.float32)
            cache[key] = (sig, empty_ids, empty_mat)
            return empty_ids, empty_mat
        dim = int(rows[0]["dim"])
        expected_bytes = dim * 4
        valid_rows = [
            r for r in rows if dim > 0 and r["vec_blob"] is not None and len(r["vec_blob"]) == expected_bytes
        ]
        if not valid_rows:
            empty_ids = []
            empty_mat = np.zeros((0, 0), dtype=np.float32)
            cache[key] = (sig, empty_ids, empty_mat)
            return empty_ids, empty_mat
        ids = [str(r["item_id"]) for r in valid_rows]
        mat = np.empty((len(valid_rows), dim), dtype=np.float32)
        for i, r in enumerate(valid_rows):
            mat[i] = np.frombuffer(r["vec_blob"], dtype=np.float32)
        cache[key] = (sig, ids, mat)
        return ids, mat

    def _semantic_candidates(
        self,
        conn: sqlite3.Connection,
        *,
        query_vec: Any,
        item_kind: str,
        model: str,
        top_k: int,
        min_score: float = 0.45,
    ) -> list[tuple[str, float]]:
        from .semantic import cosine_top_k

        ids, mat = self._load_semantic_matrix(conn, item_kind, model)
        if not ids:
            return []
        return cosine_top_k(query_vec, ids, mat, top_k=top_k, min_score=min_score)

    def _semantic_episode_maxsim(
        self,
        conn: sqlite3.Connection,
        *,
        query_vec: Any,
        model: str,
        top_k: int,
        min_score: float = 0.45,
    ) -> tuple[list[tuple[str, float]], dict[str, float], dict[str, str]]:
        """Multi-vector MaxSim episode ranking over `episode_chunk` (falls back to `episode`).

        Returns `(ranked_pairs, ep_score_map, best_chunk_id_by_ep)`.
        """
        chunk_ids, mat = self._load_semantic_matrix(conn, "episode_chunk", model)
        if chunk_ids:
            scores = mat @ query_vec
            per_ep: dict[str, list[tuple[float, str]]] = defaultdict(list)
            for idx, cid in enumerate(chunk_ids):
                sc = float(scores[idx])
                eid = cid.rsplit("::", 1)[0]
                per_ep[eid].append((sc, cid))
            ep_score_map: dict[str, float] = {}
            best_chunk_map: dict[str, str] = {}
            for eid, pairs in per_ep.items():
                pairs.sort(key=lambda kv: kv[0], reverse=True)
                best, best_cid = pairs[0]
                second = pairs[1][0] if len(pairs) > 1 else 0.0
                ep_score_map[eid] = best + 0.15 * max(0.0, second)
                best_chunk_map[eid] = best_cid
            ranked = [
                (eid, sc)
                for eid, sc in sorted(ep_score_map.items(), key=lambda kv: kv[1], reverse=True)
                if sc >= min_score
            ][:top_k]
            return ranked, ep_score_map, best_chunk_map

        # Fallback to single-vector `episode` embeddings
        ep_ids, ep_mat = self._load_semantic_matrix(conn, "episode", model)
        if not ep_ids:
            return [], {}, {}
        scores = ep_mat @ query_vec
        ep_score_map = {ep_ids[i]: float(scores[i]) for i in range(len(ep_ids))}
        ranked = [
            (eid, sc)
            for eid, sc in sorted(ep_score_map.items(), key=lambda kv: kv[1], reverse=True)
            if sc >= min_score
        ][:top_k]
        return ranked, ep_score_map, {}

    def _extract_episode_chunk_text(
        self,
        conn: sqlite3.Connection,
        ep: dict[str, Any],
        chunk_id: str | None,
        *,
        agent: bool = True,
    ) -> str:
        """Reconstruct the concise winning chunk text for an episode for Cross-Encoder reranking."""
        summary_txt = f"{ep.get('title') or ''}\n{ep.get('summary') or ''}\n{ep.get('overview') or ''}".strip()
        if len(summary_txt) >= 120:
            return summary_txt[:1100]
        priv_c = "AND " + raw_scope_sql("r") if agent else ""
        turn_rows = conn.execute(
            f"""SELECT r.actor, r.body_text FROM raw_events r
                JOIN episode_events ee ON ee.raw_id = r.id
                WHERE ee.episode_id=? AND r.deleted=0 {priv_c}
                ORDER BY r.t_start ASC LIMIT 60""",
            (ep["id"],),
        ).fetchall()
        user_turns = [
            (tr["body_text"] or "").strip()[:360]
            for tr in turn_rows
            if str(tr["actor"] or "").lower() in ("self", "user") and (tr["body_text"] or "").strip()
        ]
        asst_turns = [
            (tr["body_text"] or "").strip()[:260]
            for tr in turn_rows
            if str(tr["actor"] or "").lower() not in ("self", "user") and (tr["body_text"] or "").strip()
        ]
        tag = chunk_id.rsplit("::", 1)[1] if (chunk_id and "::" in chunk_id) else ""
        if tag.startswith("u") and tag[1:].isdigit():
            cidx = int(tag[1:]) * 3
            grp = user_turns[cidx : cidx + 3]
            if grp:
                return f"{ep.get('title') or ''}\n" + "\n".join(grp)[:1100]
        if tag == "a0" and asst_turns:
            return f"{ep.get('title') or ''}\n" + "\n".join(asst_turns[:4])[:1100]
        if user_turns:
            return f"{ep.get('title') or ''}\n" + "\n".join(user_turns[:4])[:1100]
        return summary_txt[:1100]

    def _invalidate_entity_df_cache(self) -> None:
        if hasattr(self, "_entity_df_cache"):
            self._entity_df_cache.clear()
        if hasattr(self, "_entity_total_cache"):
            self._entity_total_cache.clear()

    def _sync_entity_edges_for_raw(
        self,
        conn: sqlite3.Connection,
        raw_id: str,
        *,
        source: str,
        episode_id: str | None,
        actor: str | None,
        text: str,
        privacy_tier: str,
    ) -> None:
        from .graph import extract_anchors

        conn.execute("DELETE FROM entity_edges WHERE item_kind='raw' AND item_id=?", (raw_id,))
        if privacy_tier != "local_only" and ordinary_source(source) and text:
            ep_str = str(episode_id or "")
            actor_str = str(actor or "")
            rows = [
                (anc, "raw", raw_id, ep_str, w)
                for anc, w in extract_anchors(text, actor=actor_str)
            ]
            if rows:
                conn.executemany(
                    """INSERT OR REPLACE INTO entity_edges
                       (entity, item_kind, item_id, episode_id, weight)
                       VALUES (?, ?, ?, ?, ?)""",
                    rows,
                )
        self._invalidate_entity_df_cache()

    def _sync_entity_edges_for_memory(
        self,
        conn: sqlite3.Connection,
        mem_id: str,
        *,
        title: str,
        body: str,
        tags: list[str],
        privacy_tier: str,
        needs_review: int = 0,
        deleted: int = 0,
    ) -> None:
        from .graph import extract_anchors

        conn.execute("DELETE FROM entity_edges WHERE item_kind='memory' AND item_id=?", (mem_id,))
        if not deleted and not needs_review and privacy_tier != "local_only" and conn.execute(
            f"SELECT 1 FROM memories WHERE id=? AND {self._active_memory_sql(conn)}", (mem_id,)
        ).fetchone():
            rows = [
                (anc, "memory", mem_id, "", w)
                for anc, w in extract_anchors(
                    f"{title}\n{body}",
                    extra_tags=[str(t) for t in tags],
                )
            ]
            if rows:
                conn.executemany(
                    """INSERT OR REPLACE INTO entity_edges
                       (entity, item_kind, item_id, episode_id, weight)
                       VALUES (?, ?, ?, ?, ?)""",
                    rows,
                )
        self._invalidate_entity_df_cache()

    def index_entity_graph(
        self,
        *,
        kinds: tuple[str, ...] = ("raw", "memory"),
        agent: bool = True,
        incremental: bool = False,
    ) -> dict[str, int]:
        """Build or incrementally backfill the local SQLite entity-concept bipartite graph (`entity_edges`)."""
        from .graph import extract_anchors

        priv_c = "AND " + raw_scope_sql() if agent else ""
        rows_to_insert: list[tuple[str, str, str, str, float]] = []
        indexed_items = 0
        cleaned_edges = 0

        with self._tx(True) as conn:
            mem_priv_c = f"AND {self._active_memory_sql(conn)}" if agent and "memory" in kinds else ""
            existing_by_kind: dict[str, set[str]] = {}
            if incremental:
                if "raw" in kinds and agent:
                    cleaned_edges += conn.execute(
                        f"""DELETE FROM entity_edges
                            WHERE item_kind='raw'
                              AND item_id NOT IN (SELECT id FROM raw_events WHERE deleted=0 {priv_c})"""
                    ).rowcount
                if "memory" in kinds and agent:
                    cleaned_edges += conn.execute(
                        f"""DELETE FROM entity_edges
                            WHERE item_kind='memory'
                              AND item_id NOT IN (SELECT id FROM memories WHERE deleted=0 {mem_priv_c})"""
                    ).rowcount
                for k in kinds:
                    existing_by_kind[k] = {
                        str(r[0])
                        for r in conn.execute(
                            "SELECT DISTINCT item_id FROM entity_edges WHERE item_kind=?",
                            (k,),
                        ).fetchall()
                    }
            else:
                for k in kinds:
                    conn.execute("DELETE FROM entity_edges WHERE item_kind=?", (k,))

            if "raw" in kinds:
                seen_raw = existing_by_kind.get("raw", set())
                raw_rows = conn.execute(
                    f"SELECT id, episode_id, actor, body_text FROM raw_events WHERE deleted=0 {priv_c}"
                ).fetchall()
                for r in raw_rows:
                    rid = str(r["id"])
                    if incremental and rid in seen_raw:
                        continue
                    ep_id = str(r["episode_id"] or "")
                    anchors = extract_anchors(str(r["body_text"] or ""), actor=str(r["actor"] or ""))
                    if anchors:
                        indexed_items += 1
                    for anc, w in anchors:
                        rows_to_insert.append((anc, "raw", rid, ep_id, w))

            if "memory" in kinds:
                seen_mem = existing_by_kind.get("memory", set())
                mem_rows = conn.execute(
                    f"SELECT id, title, body, tags_json FROM memories WHERE deleted=0 {mem_priv_c}"
                ).fetchall()
                for r in mem_rows:
                    mid = str(r["id"])
                    if incremental and mid in seen_mem:
                        continue
                    try:
                        tags = json.loads(r["tags_json"] or "[]")
                    except Exception:
                        tags = []
                    anchors = extract_anchors(
                        f"{r['title'] or ''}\n{r['body'] or ''}",
                        extra_tags=[str(t) for t in tags],
                    )
                    if anchors:
                        indexed_items += 1
                    for anc, w in anchors:
                        rows_to_insert.append((anc, "memory", mid, "", w))

            if rows_to_insert:
                conn.executemany(
                    """INSERT OR REPLACE INTO entity_edges
                       (entity, item_kind, item_id, episode_id, weight)
                       VALUES (?, ?, ?, ?, ?)""",
                    rows_to_insert,
                )

            total_edges = int(conn.execute("SELECT COUNT(*) FROM entity_edges").fetchone()[0] or 0)
            distinct_entities = int(
                conn.execute("SELECT COUNT(DISTINCT entity) FROM entity_edges").fetchone()[0] or 0
            )

        self._invalidate_entity_df_cache()
        return {
            "edges": total_edges if incremental else len(rows_to_insert),
            "added_edges": len(rows_to_insert),
            "total_edges": total_edges,
            "entities": distinct_entities,
            "indexed_items": indexed_items,
            "cleaned_edges": cleaned_edges,
        }

    def graph_bridge_search(
        self,
        query: str,
        seed_texts: list[str],
        *,
        item_kind: str = "raw",
        top_k: int = 20,
        agent: bool = True,
        project: str | None = None,
    ) -> list[tuple[str, float]]:
        """2-Hop Entity-Concept Bipartite Graph walk (HippoRAG / RM3 inspired, < 3 ms in SQLite).

        Combines query-anchored entities with highest-IDF bridge terms extracted from Hop-1
        seed evidence, rewarding items that co-connect a query entity and a bridge concept.
        """
        import math

        from .graph import (
            extract_bridge_candidate_stats,
            extract_bridge_terms,
            extract_query_entities,
        )

        q_entities = extract_query_entities(query)
        cand_stats = extract_bridge_candidate_stats(query, seed_texts)
        cand_terms = list(dict.fromkeys([*q_entities, *cand_stats[0].keys()]))
        if not cand_terms:
            return []

        with self._tx(False) as conn:
            total_cache: dict[str, int] = getattr(self, "_entity_total_cache", {})
            if not hasattr(self, "_entity_total_cache"):
                self._entity_total_cache = total_cache
            if item_kind in total_cache:
                total_items = total_cache[item_kind]
            else:
                has_any = conn.execute(
                    "SELECT 1 FROM entity_edges WHERE item_kind=? LIMIT 1",
                    (item_kind,),
                ).fetchone()
                if not has_any:
                    total_items = 0
                elif (
                    item_kind == "raw"
                    and conn.execute(
                        "SELECT 1 FROM entity_edges WHERE item_kind='raw' LIMIT 1 OFFSET 5000"
                    ).fetchone()
                    is not None
                ):
                    priv_f = "AND privacy_tier != 'local_only'" if agent else ""
                    total_items = int(
                        conn.execute(
                            f"SELECT COUNT(*) FROM raw_events WHERE deleted=0 {priv_f}"
                        ).fetchone()[0]
                        or 0
                    )
                else:
                    total_items = int(
                        conn.execute(
                            "SELECT COUNT(DISTINCT item_id) FROM entity_edges WHERE item_kind=?",
                            (item_kind,),
                        ).fetchone()[0]
                        or 0
                    )
                total_cache[item_kind] = total_items
            if total_items == 0:
                return []

            df_cache: dict[tuple[str, str], int] = getattr(self, "_entity_df_cache", {})
            if not hasattr(self, "_entity_df_cache"):
                self._entity_df_cache = df_cache
            df_map: dict[str, int] = {}
            missing_df_terms: list[str] = []
            for term in cand_terms:
                ckey = (item_kind, term)
                if ckey in df_cache:
                    df_map[term] = df_cache[ckey]
                else:
                    missing_df_terms.append(term)
            if missing_df_terms:
                for start in range(0, len(missing_df_terms), 200):
                    chunk = missing_df_terms[start : start + 200]
                    ph_t = ",".join("?" for _ in chunk)
                    found_counts: dict[str, int] = {}
                    for ent, cnt in conn.execute(
                        f"SELECT entity, COUNT(*) FROM entity_edges "
                        f"WHERE item_kind=? AND entity IN ({ph_t}) GROUP BY entity",
                        [item_kind, *chunk],
                    ).fetchall():
                        found_counts[str(ent)] = int(cnt)
                    for term in chunk:
                        val = found_counts.get(term, 0)
                        df_cache[(item_kind, term)] = val
                        df_map[term] = val

            bridge_terms = extract_bridge_terms(
                query,
                seed_texts,
                df_map=df_map,
                total_docs=total_items,
                max_terms=6,
                candidate_stats=cand_stats,
            )
            max_q_df = (
                total_items
                if total_items <= 2000
                else max(50, min(1500, int(0.15 * total_items)))
            )
            active_q = [e for e in q_entities if 0 < df_map.get(e, 0) <= max_q_df]
            active_b = [
                b for b in bridge_terms if 0 < df_map.get(b, 0) <= max_q_df and b not in active_q
            ]
            all_terms = active_q + active_b
            if not all_terms:
                return []

            q_set = set(active_q)
            b_set = set(active_b)
            ph = ",".join("?" for _ in all_terms)
            edge_rows = conn.execute(
                f"""SELECT entity, item_id, weight FROM entity_edges
                    WHERE item_kind=? AND entity IN ({ph})""",
                [item_kind, *all_terms],
            ).fetchall()
            if not edge_rows:
                return []

            q_scores: dict[str, float] = {}
            b_scores: dict[str, float] = {}
            q_hits_cnt: dict[str, int] = {}
            for r in edge_rows:
                iid = str(r["item_id"])
                ent = str(r["entity"])
                w = float(r["weight"] or 1.0)
                df = df_map.get(ent, 1)
                idf = math.log(1.0 + (total_items + 1.0) / (df + 1.0))
                if ent in q_set:
                    q_scores[iid] = q_scores.get(iid, 0.0) + w * idf
                    q_hits_cnt[iid] = q_hits_cnt.get(iid, 0) + 1
                elif ent in b_set:
                    b_scores[iid] = b_scores.get(iid, 0.0) + 0.85 * w * idf

            combined: list[tuple[str, float]] = []
            for iid in set(q_scores) | set(b_scores):
                qs = q_scores.get(iid, 0.0)
                bs = b_scores.get(iid, 0.0)
                # Require genuine 2-hop co-occurrence (entity + discriminative bridge concept)
                # OR multi-entity intersection so ubiquitous speaker names never flood results.
                if active_q and bs == 0.0 and q_hits_cnt.get(iid, 0) < 2:
                    continue
                if active_q and qs == 0.0 and bs < 3.2:
                    continue
                total = qs + bs
                if qs > 0.0 and bs > 0.0:
                    total *= 1.55  # Co-occurrence bridge synergy (entity + 2-hop concept)
                if q_hits_cnt.get(iid, 0) >= 2:
                    total *= 1.25  # Multi-entity intersection bonus
                if total > 0.0:
                    combined.append((iid, round(total, 6)))

            if not combined:
                return []
            combined.sort(key=lambda kv: kv[1], reverse=True)

            # Fast post-scoring visibility filter (validates small top slice rather than thousands of edges)
            if not agent and not project:
                return combined[:top_k]

            tbl = "raw_events" if item_kind == "raw" else "memories"
            where_parts = ["deleted=0"]
            extra_p: list[Any] = []
            if agent:
                where_parts.append(raw_scope_sql() if item_kind == "raw" else "privacy_tier != 'local_only'")
                if item_kind == "memory":
                    where_parts.append(self._active_memory_sql(conn))
            if project:
                # The ID batch has tens of rows. Prevent SQLite from scanning an
                # entire large project for every batch instead of using the ID index.
                where_parts.append("+project = ?")
                extra_p.append(project)
            where_sql = " AND ".join(where_parts)

            verified: list[tuple[str, float]] = []
            batch_n = max(top_k * 3, 60)
            for start in range(0, len(combined), batch_n):
                slice_items = combined[start : start + batch_n]
                chunk_ids = [iid for iid, _ in slice_items]
                ph_c = ",".join("?" for _ in chunk_ids)
                allowed = {
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT id FROM {tbl} WHERE id IN ({ph_c}) AND {where_sql}",
                        [*chunk_ids, *extra_p],
                    ).fetchall()
                }
                for iid, sc in slice_items:
                    if iid in allowed:
                        verified.append((iid, sc))
                        if len(verified) >= top_k:
                            return verified
            return verified

    def get_evidence_context_window(
        self,
        raw_id: str,
        *,
        before: int = 1,
        after: int = 1,
        agent: bool = True,
        max_chars: int = 360,
    ) -> dict[str, Any]:
        """Return a conversational exchange window `[prev..., cited, next...]` around `raw_id`.

        Prevents orphaned single-turn quotes (e.g. an elliptical user confirmation like
        "那就叫这个名字吧") from losing the antecedent question or proposal.
        """
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM raw_events WHERE id=? AND deleted=0", (raw_id,)
            ).fetchone()
            if row is None or (agent and (row["privacy_tier"] == "local_only" or not ordinary_source(row["source"]))):
                raise HubStoreError("Raw event not found", 404)

            def _compact(r: sqlite3.Row, role: str) -> dict[str, Any]:
                body = self._resolve_full_body(r).strip()
                title = str(r["title"] or "")
                if agent:
                    if r["source"] == "ai_chat" and r["actor"] in {"self", "owner", "user", "me"}:
                        reply = project_reply(body, r["event_json"])
                        if reply is not None:
                            title = reply.context_title
                            body = reply.authored
                        if is_pseudo_self_turn(body)[0]:
                            title, body = "[Runtime message]", ""
                    body = redact_sensitive_text(body)[0]
                    title = redact_sensitive_text(title)[0]
                body = body.replace("\n", " ")
                return {
                    "role": role,
                    "raw_id": r["id"],
                    "actor": str(r["actor"] or "unknown"),
                    "source": str(r["source"]),
                    "t_start": int(r["t_start"]),
                    "title": title,
                    "quote": body[:max_chars],
                }

            ep_id = row["episode_id"]
            if not ep_id:
                return {
                    "raw_id": raw_id,
                    "episode_id": None,
                    "turns": [_compact(row, "cited")],
                }

            priv_clause = "AND " + raw_scope_sql("r") if agent else ""
            siblings = conn.execute(
                f"""SELECT r.* FROM raw_events r
                    JOIN episode_events ee ON ee.raw_id = r.id
                    WHERE ee.episode_id=? AND r.deleted=0 {priv_clause}
                    ORDER BY r.t_start ASC, r.id ASC""",
                (ep_id,),
            ).fetchall()

            # Prefer same session_id when multiple concurrent ai_chat sessions share an episode
            target_sess = (json.loads(row["event_json"] or "{}").get("context") or {}).get(
                "session_id"
            )
            if target_sess:
                same_sess = [
                    s
                    for s in siblings
                    if (json.loads(s["event_json"] or "{}").get("context") or {}).get("session_id")
                    == target_sess
                ]
                if any(s["id"] == raw_id for s in same_sess):
                    siblings = same_sess

            idx = next((i for i, s in enumerate(siblings) if s["id"] == raw_id), -1)
            if idx < 0:
                return {
                    "raw_id": raw_id,
                    "episode_id": ep_id,
                    "turns": [_compact(row, "cited")],
                }

            turns: list[dict[str, Any]] = []
            start = max(0, idx - max(0, before))
            end = min(len(siblings), idx + max(0, after) + 1)
            for i in range(start, end):
                role = "cited" if i == idx else ("prev_context" if i < idx else "next_context")
                turns.append(_compact(siblings[i], role))
            return {
                "raw_id": raw_id,
                "episode_id": ep_id,
                "turns": turns,
            }

    # ------------------------------------------------------------------
    # L2 Markdown Sync Helpers
    # ------------------------------------------------------------------
    def sync_markdown_for_episode(
        self, episode_id: str, *, allow_legacy_scrub: bool = False
    ) -> str | None:
        if self.read_only or self.in_memory:
            return None
        from .md_memory_bridge import is_markdown_memory_active

        if not allow_legacy_scrub and is_markdown_memory_active(self.data_dir):
            return None
        stale_restricted = False
        stale_rel = ""
        with self._tx(False) as conn:
            ep_row = conn.execute(
                f"SELECT *, {episode_scope_sql(at_ms=now_ms())} AS available FROM episodes WHERE id=?",
                (episode_id,),
            ).fetchone()
            if ep_row is None:
                return None
            ep = self._episode_dict(conn, ep_row)
            stale_rel = str(ep.get("markdown_path") or "").strip()
            if not ep_row["available"]:
                stale_restricted = True
            else:
                ev_rows = conn.execute(
                    """SELECT r.* FROM raw_events r
                       JOIN episode_events ee ON ee.raw_id = r.id
                       WHERE ee.episode_id=? AND r.deleted=0 AND r.privacy_tier != 'local_only'
                       ORDER BY r.t_start ASC""",
                    (episode_id,),
                ).fetchall()
                events = [dict(r) for r in ev_rows]
                ev_ids = [r["id"] for r in ev_rows]
                decisions: list[dict[str, Any]] = []
                if ev_ids:
                    ph = ",".join("?" for _ in ev_ids)
                    d_rows = conn.execute(
                        f"""SELECT DISTINCT d.* FROM decisions d
                            JOIN decision_evidence de ON de.decision_id = d.id
                            WHERE de.raw_id IN ({ph}) AND d.privacy_tier != 'local_only'
                              AND {evidence_sql('decision', 'd')}""",
                        ev_ids,
                    ).fetchall()
                    decisions = [self._decision_dict(conn, dr) for dr in d_rows]
                    hide_withheld_successors(conn, decisions)

        if stale_restricted:
            if stale_rel:
                self.markdown.remove_generated_episode(stale_rel, episode_id)
                with self._tx(True) as wconn:
                    wconn.execute("UPDATE episodes SET markdown_path=NULL WHERE id=?", (episode_id,))
            return None

        rel_path = self.markdown.write_episode(ep, events, decisions)
        if stale_rel and stale_rel != rel_path:
            self.markdown.remove_generated_episode(stale_rel, episode_id)
        with self._tx(True) as conn:
            conn.execute(
                "UPDATE episodes SET markdown_path=? WHERE id=?", (rel_path, episode_id)
            )
        return rel_path

    def sync_markdown_for_project(
        self, project: str, *, allow_legacy_scrub: bool = False
    ) -> str | None:
        if self.read_only or self.in_memory:
            return None
        from .md_memory_bridge import is_markdown_memory_active

        if not allow_legacy_scrub and is_markdown_memory_active(self.data_dir):
            return None
        all_profiles = self.list_project_profiles(agent=True)
        slug = self.project_resolver.resolve({"project": project}) or project.strip()
        profile = next((p for p in all_profiles if p["project"] == slug), None)
        children_profiles = [
            cp for cp in all_profiles if cp.get("parent_project") == project and cp.get("project") != project
        ]
        with self._tx(False) as conn:
            decisions = [
                self._decision_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM decisions WHERE project=? AND privacy_tier != 'local_only' AND {evidence_sql('decision')} ORDER BY valid_at DESC",
                    (project,),
                ).fetchall()
            ]
            hide_withheld_successors(conn, decisions)
            episodes = [
                self._episode_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM episodes WHERE project=? AND {episode_scope_sql(at_ms=now_ms())} "
                    "AND status != 'skipped_low_signal' ORDER BY t_end DESC LIMIT 50",
                    (project,),
                ).fetchall()
            ]
            memories = [
                self._memory_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM memories WHERE project=? AND {self._active_memory_sql(conn)} "
                    "ORDER BY updated_at DESC, id LIMIT 50",
                    (project,),
                ).fetchall()
            ]
        return self.markdown.write_project(
            project,
            decisions,
            episodes,
            memories,
            profile=profile,
            children_profiles=children_profiles,
        )

    def sync_markdown_for_day(
        self, date_str: str, *, allow_legacy_scrub: bool = False
    ) -> str | None:
        if self.read_only or self.in_memory:
            return None
        from .md_memory_bridge import is_markdown_memory_active

        if not allow_legacy_scrub and is_markdown_memory_active(self.data_dir):
            return None
        dt = datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=datetime.UTC)
        start_ms = int(dt.timestamp() * 1000)
        end_ms = start_ms + 86_400_000 - 1
        with self._tx(False) as conn:
            episodes = [
                self._episode_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM episodes WHERE t_end >= ? AND t_start <= ? "
                    f"AND {episode_scope_sql(at_ms=now_ms())} ORDER BY t_start ASC",
                    (start_ms, end_ms),
                ).fetchall()
            ]
            decisions = [
                self._decision_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM decisions WHERE valid_at BETWEEN ? AND ? AND privacy_tier != 'local_only' AND {evidence_sql('decision')} ORDER BY valid_at ASC",
                    (start_ms, end_ms),
                ).fetchall()
            ]
            hide_withheld_successors(conn, decisions)
        return self.markdown.write_daily(date_str, episodes, decisions)

    def sync_markdown_memory_layer(
        self,
        *,
        refresh_projects: bool = False,
        existing_only: bool = False,
        allow_legacy_scrub: bool = False,
    ) -> list[str]:
        """Reindex `memory/MEMORY.md` in Markdown-First mode, or fall back to legacy `markdown/` views."""
        if self.read_only or self.in_memory:
            return []
        from .md_memory_bridge import is_markdown_memory_active

        if not allow_legacy_scrub and is_markdown_memory_active(self.data_dir):
            from .md_memory_bridge import sync_sqlite_to_markdown_memory

            try:
                return sync_sqlite_to_markdown_memory(self)
            except (ValueError, OSError) as exc:
                import logging

                logging.getLogger(__name__).warning(
                    "Skipping Markdown memory mirror/TOC reindex due to fail-closed error: %s", exc
                )
                return []

        from .markdown_sync import _slug as _md_slug

        projects = self.list_projects(agent=True)
        all_profiles = self.list_project_profiles(agent=True)
        profile_slugs = {
            str(pp.get("project") or "").strip()
            for pp in all_profiles
            if str(pp.get("project") or "").strip()
        }
        user_profile = self.get_user_profile(agent=True)
        now = now_ms()
        with self._tx(False) as conn:
            active_decisions = [
                self._decision_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM decisions WHERE status='active' AND privacy_tier != 'local_only' AND {evidence_sql('decision')} ORDER BY valid_at DESC LIMIT 60"
                ).fetchall()
            ]
            m_cols = self._memory_columns(conn)
            mem_where = ["deleted=0", "needs_review=0", "privacy_tier != 'local_only'", evidence_sql("memory")]
            mem_params: list[Any] = []
            if "decayed" in m_cols:
                mem_where.append("COALESCE(decayed, 0) = 0")
            if "expires_at" in m_cols:
                mem_where.append("(expires_at IS NULL OR expires_at > ?)")
                mem_params.append(now)
            proc_order = "COALESCE(procedural, 0) DESC, " if "procedural" in m_cols else ""
            memories = [
                self._memory_dict(conn, r)
                for r in conn.execute(
                    f"SELECT * FROM memories WHERE {' AND '.join(mem_where)} ORDER BY {proc_order}updated_at DESC LIMIT 200",
                    mem_params,
                ).fetchall()
            ]
            lookup_only = lookup_only_ids(conn, memories + active_decisions)
            pending_curation = conn.execute(
                "SELECT COUNT(*) FROM episodes WHERE status='pending_curation' AND privacy_tier != 'local_only'"
            ).fetchone()[0]
        mem_counts_by_proj = Counter(
            str(m.get("project") or "").strip()
            for m in memories
            if str(m.get("project") or "").strip()
        )
        projects.sort(
            key=lambda p: (
                1 if str(p.get("project") or "") in profile_slugs else 0,
                1 if int(p.get("active_decisions") or 0) > 0 else 0,
                1 if mem_counts_by_proj.get(str(p.get("project") or ""), 0) > 0 else 0,
                1 if int(p.get("episode_count") or 0) >= 5 else 0,
                int(p.get("episode_count") or 0),
                int(p.get("event_count") or 0),
            ),
            reverse=True,
        )
        written = self.markdown.write_memory_views(memories, existing_only=existing_only)
        seen_proj_slugs: set[str] = set()
        for p in ([] if existing_only else projects[:20]):
            pname = str(p.get("project") or "").strip()
            if not pname or pname == "unassigned":
                continue
            slug = _md_slug(pname, 64)
            if slug in seen_proj_slugs:
                continue
            seen_proj_slugs.add(slug)
            proj_file = self.markdown.root / "projects" / f"{slug}.md"
            if (refresh_projects or not proj_file.is_file()) and (path := self.sync_markdown_for_project(pname)):
                written.append(path)
        if existing_only and not self.markdown.matches_generated(Path("MEMORY.md"), "memory_index"):
            return written
        index_path = self.markdown.write_memory_index(
            projects=projects,
            active_decisions=[d for d in active_decisions if d["id"] not in lookup_only],
            memories=[m for m in memories if m["id"] not in lookup_only],
            pending_curation=pending_curation,
            generated_at_ms=now,
            user_profile=user_profile,
            project_profiles=all_profiles,
        )
        if index_path:
            written.insert(0, index_path)
        return written

    def export_static_memory_bundle(
        self,
        out_dir: Path | str,
        *,
        max_bytes: int = 8 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Export a self-contained, read-only, no-MCP static Markdown bundle strictly excluding `local_only` / `vault` data."""
        from .markdown_sync import export_static_memory_bundle as _export_static_memory_bundle

        target_path = Path(out_dir).expanduser()
        resolved_target = target_path.resolve()
        if not self.in_memory:
            from .md_memory_bridge import memory_root_dir

            data_resolved = self.data_dir.resolve()
            md_resolved = self.markdown.root.resolve()
            mem_resolved = memory_root_dir(self.data_dir).resolve()
            if data_resolved.is_relative_to(resolved_target):
                raise HubStoreError(
                    "Refusing to export static memory bundle over HubStore data_dir or its ancestor",
                    400,
                )
            if md_resolved.is_relative_to(resolved_target) or resolved_target.is_relative_to(md_resolved):
                raise HubStoreError(
                    "Refusing to export static memory bundle over live markdown directory or its ancestor",
                    400,
                )
            if mem_resolved.is_relative_to(resolved_target) or resolved_target.is_relative_to(mem_resolved):
                raise HubStoreError(
                    "Refusing to export static memory bundle over live memory directory or its ancestor",
                    400,
                )

        projects = [
            p
            for p in self.list_projects(agent=True)
            if str(p.get("project") or "").strip() not in {"", "unassigned", "vault"}
        ]
        shareable_proj_names = {str(p["project"]) for p in projects}
        raw_project_profiles = self.list_project_profiles(agent=True)
        raw_user_profile = self.get_user_profile(agent=True)
        now = now_ms()

        def _attach_episode_highlights(conn: sqlite3.Connection, ep: dict[str, Any]) -> dict[str, Any]:
            if ep.get("summary") or ep.get("overview"):
                return ep
            rows = conn.execute(
                f"""SELECT r.source, r.actor, r.title, r.body_text, r.body_blob_sha256,
                          CASE WHEN r.source='ai_chat' AND (r.body_text GLOB '[QA]: *' OR r.body_blob_sha256 IS NOT NULL)
                               THEN r.event_json END AS event_json
                   FROM episode_events ee
                   JOIN raw_events r ON r.id = ee.raw_id
                   WHERE ee.episode_id = ? AND r.deleted = 0
                     AND {raw_scope_sql('r', at_ms=now)}
                   ORDER BY r.t_start ASC
                   LIMIT 5""",
                (ep["id"],),
            ).fetchall()
            highlights: list[str] = []
            for r in rows:
                snippet = (self._resolve_full_body(r) or str(r["title"] or "")).strip()
                if r["source"] == "ai_chat" and r["actor"] in {"self", "owner", "user", "me"}:
                    reply = project_reply(snippet, r["event_json"])
                    if reply is not None:
                        snippet = reply.authored
                    if is_pseudo_self_turn(snippet)[0]:
                        continue
                    if reply is not None:
                        snippet = f"[User answer] {snippet} · {reply.context_title}"
                if not snippet:
                    continue
                snippet, _ = redact_sensitive_text(re.sub(r"\s+", " ", snippet))
                snippet = snippet[:220]
                src = str(r["source"] or "unknown")
                actor = str(r["actor"] or "user")
                highlights.append(f"[{src} · {actor}] {snippet}")
            if not highlights:
                return ep
            return {**ep, "highlights": highlights}

        from .md_memory import MarkdownMemoryStore, _is_expired_date
        from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

        md_first_active = not self.in_memory and is_markdown_memory_active(self.data_dir)

        with self._tx(False) as conn:
            if md_first_active:
                from .evidence_visibility import _visible_evidence_ids

                ms = MarkdownMemoryStore(memory_root_dir(self.data_dir))
                md_cards_all = [
                    c
                    for c in ms.list_cards(include_archived=False)
                    if c.status == "active" and not _is_expired_date(c.expires_at)
                ]
                cited_all = {eid for c in md_cards_all for eid in (c.evidence_ids or ()) if eid}
                visible_evs = _visible_evidence_ids(conn, cited_all) if cited_all else set()
                md_cards = [
                    c
                    for c in md_cards_all
                    if not c.evidence_ids or set(c.evidence_ids).issubset(visible_evs)
                ]
                memories = []
                all_decisions = []
                md_proj_profiles: list[dict[str, Any]] = []
                md_user_prof_card = None
                no_preload_ids: set[str] = set()
                for c in md_cards:
                    if not c.preload_in_toc:
                        no_preload_ids.add(c.id)
                    if c.kind == "user_profile":
                        md_user_prof_card = c
                        continue
                    if c.kind == "project":
                        pslug = str(c.project or "").strip()
                        if pslug and pslug not in {"unassigned", "vault"}:
                            md_proj_profiles.append(
                                {
                                    "project": pslug,
                                    "display_name": c.title or pslug,
                                    "summary": c.summary or c.body[:240],
                                    "repos": [],
                                    "domains": [],
                                    "status_pointers": [],
                                    "tech_notes": [],
                                    "evidence_ids": list(c.evidence_ids),
                                    "updated_by": c.author,
                                    "updated_at": now,
                                }
                            )
                            if pslug not in shareable_proj_names:
                                shareable_proj_names.add(pslug)
                                projects.append(
                                    {
                                        "project": pslug,
                                        "event_count": 0,
                                        "episode_count": 0,
                                        "pending_curation": 0,
                                        "active_decisions": 0,
                                        "last_activity_ms": now,
                                    }
                                )
                        continue
                    if c.kind == "decision":
                        dp = str(c.project or "").strip()
                        if dp and dp not in {"unassigned", "vault"} and dp not in shareable_proj_names:
                            shareable_proj_names.add(dp)
                            projects.append(
                                {
                                    "project": dp,
                                    "event_count": 0,
                                    "episode_count": 0,
                                    "pending_curation": 0,
                                    "active_decisions": 1,
                                    "last_activity_ms": now,
                                }
                            )
                        all_decisions.append(
                            {
                                "id": c.id,
                                "project": dp or "global",
                                "topic": c.title,
                                "statement": c.body,
                                "status": "active",
                                "authority": "user_confirmed",
                                "confidence": 1.0,
                                "valid_at": now,
                                "invalid_at": None,
                                "superseded_by": None,
                                "privacy_tier": c.privacy_tier,
                                "curated_by": c.author,
                                "evidence_ids": list(c.evidence_ids),
                            }
                        )
                        continue
                    mp = str(c.project or "").strip()
                    if mp and mp not in {"unassigned", "vault"} and mp not in shareable_proj_names:
                        shareable_proj_names.add(mp)
                        projects.append(
                            {
                                "project": mp,
                                "event_count": 0,
                                "episode_count": 0,
                                "pending_curation": 0,
                                "active_decisions": 0,
                                "last_activity_ms": now,
                            }
                        )
                    memories.append(
                        {
                            "id": c.id,
                            "title": c.title,
                            "body": c.body,
                            "kind": c.kind,
                            "project": mp or None,
                            "scope": c.scope,
                            "tags": list(c.tags),
                            "privacy_tier": c.privacy_tier,
                            "needs_review": False,
                            "curated_by": c.author,
                            "updated_at": now,
                            "evidence_ids": list(c.evidence_ids),
                        }
                    )
                active_decisions = list(all_decisions)
                lookup_only = lookup_only_ids(conn, memories + active_decisions) | no_preload_ids
                decisions_by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for d in all_decisions:
                    dp = str(d.get("project") or "").strip()
                    if dp in shareable_proj_names:
                        decisions_by_project[dp].append(d)
                raw_project_profiles = md_proj_profiles
                raw_user_profile = (
                    {
                        "profile_key": "self",
                        "static_traits": [
                            ln.lstrip("-* ").strip()
                            for ln in (md_user_prof_card.body or "").splitlines()
                            if ln.strip() and not ln.strip().startswith("#")
                        ][:20],
                        "dynamic_focus": [],
                        "evidence_ids": list(md_user_prof_card.evidence_ids),
                    }
                    if md_user_prof_card is not None
                    else None
                )
            else:
                m_cols = self._memory_columns(conn)
                mem_where = ["deleted=0", "needs_review=0", "privacy_tier != 'local_only'", evidence_sql("memory")]
                mem_params: list[Any] = []
                if "decayed" in m_cols:
                    mem_where.append("COALESCE(decayed, 0) = 0")
                if "expires_at" in m_cols:
                    mem_where.append("(expires_at IS NULL OR expires_at > ?)")
                    mem_params.append(now)
                proc_order = "COALESCE(procedural, 0) DESC, " if "procedural" in m_cols else ""
                memories = [
                    self._memory_dict(conn, r)
                    for r in conn.execute(
                        f"SELECT * FROM memories WHERE {' AND '.join(mem_where)} ORDER BY {proc_order}updated_at DESC LIMIT 500",
                        mem_params,
                    ).fetchall()
                ]
                for m in memories:
                    mp = str(m.get("project") or "").strip()
                    if mp and mp not in {"unassigned", "vault"} and mp not in shareable_proj_names:
                        shareable_proj_names.add(mp)
                        projects.append(
                            {
                                "project": mp,
                                "event_count": 0,
                                "episode_count": 0,
                                "pending_curation": 0,
                                "active_decisions": 0,
                                "last_activity_ms": int(m.get("updated_at") or 0),
                            }
                        )

                all_decisions = [
                    self._decision_dict(conn, r)
                    for r in conn.execute(
                        f"SELECT * FROM decisions WHERE privacy_tier != 'local_only' AND {evidence_sql('decision')} ORDER BY valid_at DESC LIMIT 300"
                    ).fetchall()
                ]
                hide_withheld_successors(conn, all_decisions)
                active_decisions = [d for d in all_decisions if d.get("status") == "active"]
                lookup_only = lookup_only_ids(conn, memories + active_decisions)
                decisions_by_project = defaultdict(list)
                for d in all_decisions:
                    dp = str(d.get("project") or "").strip()
                    if dp in shareable_proj_names:
                        decisions_by_project[dp].append(d)

            local_only_raw_counts: dict[str, int] = {
                str(r[0]): int(r[1] or 0)
                for r in conn.execute(
                    """SELECT project, COUNT(*)
                       FROM raw_events
                       WHERE deleted=0 AND project IS NOT NULL AND privacy_tier='local_only'
                       GROUP BY project"""
                ).fetchall()
            }
            polluted_local_cal: dict[str, int] = defaultdict(int)
            for r in conn.execute(
                """SELECT project,
                          json_extract(event_json, '$.context.calendar'),
                          json_extract(event_json, '$.context.list'),
                          COUNT(*)
                   FROM raw_events
                   WHERE deleted=0 AND source='calendar.local'
                     AND project IS NOT NULL AND privacy_tier='local_only'
                   GROUP BY project,
                            json_extract(event_json, '$.context.calendar'),
                            json_extract(event_json, '$.context.list')"""
            ).fetchall():
                pname = str(r[0])
                if _is_calendar_name_project(pname, r[1], r[2]):
                    polluted_local_cal[pname] += int(r[3] or 0)
            polluted_only_local_cal_projects: set[str] = set()
            for pname, p_cnt in polluted_local_cal.items():
                if local_only_raw_counts.get(pname, 0) <= p_cnt:
                    local_only_raw_counts.pop(pname, None)
                    polluted_only_local_cal_projects.add(pname)

            local_only_projects = (
                set(local_only_raw_counts.keys())
                | {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT project FROM memories WHERE deleted=0 AND project IS NOT NULL AND privacy_tier='local_only'"
                    ).fetchall()
                }
                | {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT project FROM decisions WHERE project IS NOT NULL AND privacy_tier='local_only'"
                    ).fetchall()
                }
                | {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT project, primary_source FROM episodes WHERE project IS NOT NULL AND privacy_tier='local_only'"
                    ).fetchall()
                    if not (
                        str(r[1] or "") == "calendar.local"
                        and str(r[0]) in polluted_only_local_cal_projects
                    )
                }
            )
            private_only_projects = local_only_projects - shareable_proj_names

            project_profiles: list[dict[str, Any]] = []
            for pp in raw_project_profiles:
                pname = str(pp.get("project") or "").strip()
                if pname not in shareable_proj_names:
                    continue
                project_profiles.append(pp)

            user_profile = raw_user_profile
            if user_profile is not None:
                clean_focus = [
                    f for f in (user_profile.get("dynamic_focus") or [])
                    if str((f or {}).get("project") or "").strip() not in private_only_projects
                ]
                user_profile = {**user_profile, "dynamic_focus": clean_focus}

            recent_episodes = [
                _attach_episode_highlights(conn, self._episode_dict(conn, r, agent=True))
                for r in conn.execute(
                    f"""SELECT * FROM episodes
                       WHERE {episode_scope_sql(at_ms=now)}
                       ORDER BY t_end DESC
                       LIMIT 80"""
                ).fetchall()
            ]
            episodes_by_project: dict[str, list[dict[str, Any]]] = {}
            for p in projects[:50]:
                pname = str(p["project"])
                rows = conn.execute(
                    f"""SELECT * FROM episodes
                       WHERE project = ? AND {episode_scope_sql(at_ms=now)}
                       ORDER BY t_end DESC
                       LIMIT 30""",
                    (pname,),
                ).fetchall()
                episodes_by_project[pname] = [
                    _attach_episode_highlights(conn, self._episode_dict(conn, r, agent=True)) for r in rows
                ]

        return _export_static_memory_bundle(
            target_path,
            projects=projects,
            project_profiles=project_profiles,
            active_decisions=active_decisions,
            decisions_by_project=dict(decisions_by_project),
            lookup_only=lookup_only,
            memories=memories,
            episodes_by_project=episodes_by_project,
            recent_episodes=recent_episodes,
            user_profile=user_profile,
            max_bytes=max_bytes,
            generated_at_ms=now,
        )

    # ------------------------------------------------------------------
    # Hot Memory Index (Prompt-Cache-Stable SessionStart TOC) & AutoDream
    # ------------------------------------------------------------------
    _RELATIVE_DATE_RE = re.compile(
        r"(昨天|前天|前两天|上周|上个月|明天|后天|下周|下个月|今天"
        r"|\byesterday\b|\blast week\b|\blast month\b|\btomorrow\b|\bnext week\b|\bnext month\b|\btoday\b)",
        re.IGNORECASE,
    )
    _ISO_DATE_RE = re.compile(r"\b20\d{2}-\d{2}-\d{2}\b")

    @property
    def consolidation_state_path(self) -> Path:
        return self.data_dir / "consolidation_state.json"

    def _load_consolidation_state(self) -> dict[str, Any]:
        if self.in_memory:
            return getattr(self, "_mem_consolidation_state", {})
        data, _ = read_json_dict_safe(self.consolidation_state_path)
        return data if isinstance(data, dict) else {}

    def _save_consolidation_state(self, state: dict[str, Any]) -> None:
        if self.in_memory:
            self._mem_consolidation_state = dict(state)
            return
        atomic_write_json(self.consolidation_state_path, state)

    @staticmethod
    def _memory_token_set(text: str) -> set[str]:
        toks = index_tokens(text).split()
        return {t for t in toks if len(t) >= 2}

    def get_dream_status(
        self,
        *,
        min_hours: float = 24.0,
        min_pending_episodes: int = 5,
        agent: bool = True,
    ) -> dict[str, Any]:
        """Compute Claude-AutoDream-style consolidation gate & memory hygiene diagnostics."""
        now = now_ms()
        state = self._load_consolidation_state()
        last_ms = state.get("last_consolidated_at_ms")
        last_ms_int = int(last_ms) if isinstance(last_ms, (int, float)) and last_ms > 0 else None
        hours_since = round((now - last_ms_int) / 3_600_000.0, 2) if last_ms_int else None

        with self._tx(False) as conn:
            ep_where = "status='pending_curation'"
            if agent:
                ep_where += " AND privacy_tier != 'local_only'"
            if last_ms_int is not None:
                ep_row = conn.execute(
                    f"""SELECT COUNT(*),
                               COALESCE(SUM(CASE WHEN t_end > ? THEN 1 ELSE 0 END), 0)
                        FROM episodes WHERE {ep_where}""",
                    (last_ms_int,),
                ).fetchone()
                pending_episodes = int(ep_row[0] or 0)
                new_pending_episodes = int(ep_row[1] or 0)
            else:
                pending_episodes = int(
                    conn.execute(f"SELECT COUNT(*) FROM episodes WHERE {ep_where}").fetchone()[0]
                )
                new_pending_episodes = pending_episodes
            historical_pending_episodes = max(0, pending_episodes - new_pending_episodes)
            m_cols = self._memory_columns(conn)
            mem_where = ["deleted=0", "needs_review=0"]
            mem_params: list[Any] = []
            if agent:
                mem_where.extend(["privacy_tier != 'local_only'", evidence_sql("memory", at_ms=now)])
            if "decayed" in m_cols:
                mem_where.append("COALESCE(decayed, 0) = 0")
            if "expires_at" in m_cols:
                mem_where.append("(expires_at IS NULL OR expires_at > ?)")
                mem_params.append(now)
            mem_rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(mem_where)} ORDER BY updated_at DESC LIMIT 200",
                mem_params,
            ).fetchall()
            memories = [self._memory_dict(conn, r) for r in mem_rows]

        # 1. Detect unresolved relative-time wording in durable memories
        stale_relative: list[dict[str, Any]] = []
        for m in memories:
            combined = f"{m.get('title') or ''} {m.get('body') or ''}"
            rel_m = self._RELATIVE_DATE_RE.search(combined)
            if rel_m and not self._ISO_DATE_RE.search(combined):
                stale_relative.append(
                    {
                        "id": m["id"],
                        "title": m["title"],
                        "project": m.get("project"),
                        "matched_phrase": rel_m.group(0),
                        "updated_at": m["updated_at"],
                    }
                )

        # 2. Detect near-duplicate L3 memories in the same scope
        dup_candidates: list[dict[str, Any]] = []
        norm_titles = [
            re.sub(r"[\s\-_:/·•]+", "", (m.get("title") or "").lower()) for m in memories
        ]
        tok_sets = [
            self._memory_token_set(f"{m.get('title') or ''} {m.get('body') or ''}") for m in memories
        ]
        for i in range(len(memories)):
            if len(dup_candidates) >= 15:
                break
            mi = memories[i]
            ti = norm_titles[i]
            si = tok_sets[i]
            for j in range(i + 1, len(memories)):
                mj = memories[j]
                if (mi.get("project") or "") != (mj.get("project") or ""):
                    continue
                tj = norm_titles[j]
                sj = tok_sets[j]
                exact_title = bool(ti and ti == tj)
                jaccard = (len(si & sj) / len(si | sj)) if (si and sj) else 0.0
                if exact_title or jaccard >= 0.72:
                    dup_candidates.append(
                        {
                            "keep_id": mi["id"],
                            "keep_title": mi["title"],
                            "duplicate_id": mj["id"],
                            "duplicate_title": mj["title"],
                            "project": mi.get("project"),
                            "similarity": 1.0 if exact_title else round(jaccard, 2),
                        }
                    )
                    if len(dup_candidates) >= 15:
                        break

        # 3. Inspect MEMORY.md line/byte footprint (prefer Markdown-First `memory/MEMORY.md` when active)
        from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

        if not self.in_memory and is_markdown_memory_active(self.data_dir):
            cand_toc = memory_root_dir(self.data_dir) / "MEMORY.md"
            mem_md_path = cand_toc if (cand_toc.is_file() and not cand_toc.is_symlink()) else None
        else:
            mem_md_path = self.markdown.managed_path(Path("MEMORY.md"))
        if mem_md_path and mem_md_path.is_file():
            md_text = mem_md_path.read_text(encoding="utf-8", errors="ignore")
            md_lines = len(md_text.splitlines())
            md_bytes = len(md_text.encode("utf-8"))
        else:
            md_lines = 0
            md_bytes = 0
        over_cap = md_lines > MEMORY_INDEX_MAX_LINES

        reasons: list[str] = []
        time_gate_open = hours_since is None or hours_since >= min_hours
        if new_pending_episodes >= min_pending_episodes and time_gate_open:
            if last_ms_int is not None:
                reasons.append(
                    f"上次整理后新增 {new_pending_episodes} 个待整理情景，已达巩固阈值（≥{min_pending_episodes}）"
                )
            else:
                reasons.append(
                    f"{new_pending_episodes} 个待整理情景已达巩固阈值（≥{min_pending_episodes}）"
                )
        elif new_pending_episodes >= max(15, min_pending_episodes * 3):
            if last_ms_int is not None:
                reasons.append(f"上次整理后新增待整理情景较多（{new_pending_episodes} 条）")
            else:
                reasons.append(f"待整理情景积压较多（{new_pending_episodes} 条）")
        if len(dup_candidates) >= 3:
            reasons.append(f"检测到 {len(dup_candidates)} 组疑似重复 L3 记忆待合并")
        if len(stale_relative) >= 3:
            reasons.append(f"检测到 {len(stale_relative)} 条含相对时间词（昨天/上周等）的记忆待绝对日期化")
        if over_cap:
            reasons.append(f"MEMORY.md 当前 {md_lines} 行，超过 {MEMORY_INDEX_MAX_LINES} 行硬上限")
        pending_annotations = eligible_annotations(self, 20) if agent else self.list_pending_diff_annotations(limit=20)
        if pending_annotations:
            reasons.append(f"主 Feed 有 {len(pending_annotations)} 条本人批注待下次 Dream 吸收")

        return {
            "due": bool(reasons),
            "reasons": reasons,
            "pending_episodes": pending_episodes,
            "new_pending_episodes": new_pending_episodes,
            "historical_pending_episodes": historical_pending_episodes,
            "min_pending_episodes": min_pending_episodes,
            "min_hours": min_hours,
            "last_consolidated_at_ms": last_ms_int,
            "hours_since_last_consolidation": hours_since,
            "run_count": int(state.get("run_count") or 0),
            "last_curator_agent": str(state.get("curator_agent") or ""),
            "last_summary": "" if agent else str(state.get("summary") or ""),
            "duplicate_memory_candidates": dup_candidates,
            "stale_relative_time_memories": stale_relative[:15],
            "pending_feed_annotations": pending_annotations,
            "memory_index_lines": md_lines,
            "memory_index_bytes": md_bytes,
            "memory_index_max_lines": MEMORY_INDEX_MAX_LINES,
            "memory_index_over_cap": over_cap,
        }

    # ------------------------------------------------------------------
    # Codex-style Usage Tracking, 30-Day Unused Decay & Periodic Feed Diffs
    # ------------------------------------------------------------------
    def record_memory_usage(
        self, memory_ids: list[str], *, used_at_ms: int | None = None, agent: bool = False
    ) -> int:
        """Count one use per active memory. Recheck Agent access in the writer transaction."""
        if self.read_only:
            return 0
        clean_ids = [str(m).strip() for m in memory_ids if str(m).strip()]
        if not clean_ids:
            return 0
        ts = used_at_ms if used_at_ms is not None else now_ms()
        updated = 0
        try:
            with self._tx(True) as conn:
                # A late usage receipt must not wake an item the owner or the
                # lifecycle sweep withdrew while the recall was being served.
                updated = conn.execute(
                    f"""UPDATE memories
                        SET usage_count = COALESCE(usage_count, 0) + 1,
                            last_used_at = MAX(COALESCE(last_used_at, 0), ?)
                        WHERE id IN (SELECT value FROM json_each(?))
                          AND {self._active_memory_sql(conn, agent=agent)}""",
                    (ts, json.dumps(clean_ids)),
                ).rowcount
        except sqlite3.OperationalError:
            # Read-only DB snapshots during offline benchmarks must stay unaffected.
            return 0
        return updated

    _PROCEDURAL_ELIGIBLE_KINDS = frozenset({"preference", "workflow", "manual", "procedure"})
    _CONFLICT_NEG_RE = re.compile(
        r"(不要|禁止|避免|严禁|绝不|勿用|弃用|停用|取消|不再|切忌|拒绝|改用|替代"
        r"|\bnever\b|\bavoid\b|\bdo\s+not\b|\bdon'?t\b|\bforbid\b|\bprohibit\b"
        r"|\bdisable\b|\bstop\s+using\b|\bno\s+longer\b|\binstead\s+of\b)",
        re.IGNORECASE,
    )
    _CONFLICT_POS_RE = re.compile(
        r"(必须|总是|优先|一律|坚持|开启|启用|使用|推荐|固定|默认"
        r"|\balways\b|\bprefer\b|\bmust\b|\benable\b|\brequire\b|\bdefault\s+to\b|\buse\b)",
        re.IGNORECASE,
    )

    @staticmethod
    def _utc_day_str(ts_ms: int) -> str:
        dt = datetime.datetime.fromtimestamp(max(0, int(ts_ms)) / 1000.0, tz=datetime.UTC)
        return dt.strftime("%Y-%m-%d")

    @classmethod
    def _text_polarity(cls, text: str) -> str:
        s = (text or "").strip()
        if not s:
            return "neutral"
        has_neg = bool(cls._CONFLICT_NEG_RE.search(s))
        has_pos = bool(cls._CONFLICT_POS_RE.search(s))
        if has_neg and not has_pos:
            return "neg"
        if has_pos and not has_neg:
            return "pos"
        if has_neg and has_pos:
            return "mixed"
        return "neutral"

    def _retire_memory_indexes(
        self, conn: sqlite3.Connection, items: list[dict[str, Any]], now: int,
    ) -> None:
        """Keep owner history searchable. Retire learned indexes and refresh shared pages."""
        if not items:
            return
        keys = json.dumps([m["id"] for m in items])
        for table in ("entity_edges", "semantic_vectors"):
            conn.execute(
                f"DELETE FROM {table} WHERE item_kind='memory' AND item_id IN (SELECT value FROM json_each(?))",
                (keys,),
            )
        self._invalidate_entity_df_cache()
        self._invalidate_semantic_cache()
        withdrawal.plan_memory_updates(self, conn, {m["project"] for m in items}, now)

    def refresh_memory_access(self, conn: sqlite3.Connection, memory_id: str, now: int) -> None:
        """Use inside the transaction that restores a memory, before it can be read again."""
        row = conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        if row is None:
            return
        tags = json.loads(row["tags_json"] or "[]")
        conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (memory_id,))
        if int(row["deleted"] or 0) == 0:
            conn.execute(
                "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                (
                    memory_id,
                    index_tokens(
                        f"{row['title'] or ''}\n{row['body'] or ''}\n{row['project'] or ''}\n{' '.join(str(t) for t in tags)}"
                    ),
                ),
            )
        self._sync_entity_edges_for_memory(
            conn, memory_id, title=row["title"], body=row["body"],
            tags=[str(t) for t in tags], privacy_tier=row["privacy_tier"],
            needs_review=row["needs_review"], deleted=row["deleted"],
        )
        conn.execute("DELETE FROM semantic_vectors WHERE item_kind='memory' AND item_id=?", (memory_id,))
        self._invalidate_semantic_cache()
        withdrawal.plan_memory_updates(self, conn, {row["project"]}, now)

    def expire_ttl_memories(
        self,
        *,
        now_ts_ms: int | None = None,
        dry_run: bool = False,
        include_local_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Transition overdue TTL (`expires_at <= now`) memories to decayed state while keeping L0 intact."""
        now_val = now_ts_ms if now_ts_ms is not None else now_ms()
        expired_items: list[dict[str, Any]] = []
        with self._tx(not dry_run) as conn:
            m_cols = self._memory_columns(conn)
            if "expires_at" not in m_cols or "decayed" not in m_cols:
                return []
            where = [
                "deleted = 0",
                "COALESCE(decayed, 0) = 0",
                "expires_at IS NOT NULL",
                "expires_at <= ?",
            ]
            if not include_local_only:
                where.extend(["needs_review = 0", "privacy_tier != 'local_only'", evidence_sql("memory", at_ms=now_val)])
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(where)} ORDER BY expires_at ASC",
                (now_val,),
            ).fetchall()
            has_reason = "decay_reason" in m_cols and "decayed_at" in m_cols
            for r in rows:
                item = self._memory_dict(conn, r)
                expired_items.append(item)
                if not dry_run:
                    if has_reason:
                        conn.execute(
                            """UPDATE memories
                               SET decayed = 1, decay_reason = 'ttl_expired', decayed_at = ?, updated_at = ?
                               WHERE id = ?""",
                            (now_val, now_val, r["id"]),
                        )
                    else:
                        conn.execute(
                            "UPDATE memories SET decayed = 1, updated_at = ? WHERE id = ?",
                            (now_val, r["id"]),
                        )
            if not dry_run:
                self._retire_memory_indexes(conn, expired_items, now_val)
        return expired_items

    def decay_unused_memories(
        self,
        *,
        max_unused_days: int = 30,
        now_ts_ms: int | None = None,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        """Soft-demote memories unused for > `max_unused_days` (forgetting-curve heat decay).

        Never decays human-edited (`manual_edited=1`), promoted procedural (`procedural=1`),
        or `local_only` memories. High-usage memories (`usage_count >= 5`) receive double grace.
        """
        now_val = now_ts_ms if now_ts_ms is not None else now_ms()
        base_window_ms = max(1, int(max_unused_days)) * 86_400_000
        decayed_items: list[dict[str, Any]] = []

        with self._tx(not dry_run) as conn:
            m_cols = self._memory_columns(conn)
            where = [
                "deleted = 0",
                "COALESCE(decayed, 0) = 0",
                "COALESCE(manual_edited, 0) = 0",
                "needs_review = 0",
                evidence_sql("memory", at_ms=now_val),
                "privacy_tier != 'local_only'",
            ]
            params: list[Any] = []
            if "procedural" in m_cols:
                where.append("COALESCE(procedural, 0) = 0")
            if "expires_at" in m_cols:
                where.append("(expires_at IS NULL OR expires_at > ?)")
                params.append(now_val)
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(where)}",
                params,
            ).fetchall()
            has_reason = "decay_reason" in m_cols and "decayed_at" in m_cols
            for r in rows:
                usage = int(r["usage_count"] or 0)
                effective_ts = int(r["last_used_at"] or r["updated_at"] or r["created_at"] or 0)
                grace_ms = base_window_ms * 2 if usage >= 5 else base_window_ms
                if effective_ts > 0 and (now_val - effective_ts) > grace_ms:
                    item = self._memory_dict(conn, r)
                    decayed_items.append(item)
                    if not dry_run:
                        if has_reason:
                            conn.execute(
                                """UPDATE memories
                                   SET decayed = 1, decay_reason = 'unused_decay', decayed_at = ?, updated_at = ?
                                   WHERE id = ?""",
                                (now_val, now_val, r["id"]),
                            )
                        else:
                            conn.execute(
                                "UPDATE memories SET decayed = 1, updated_at = ? WHERE id = ?",
                                (now_val, r["id"]),
                            )
            if not dry_run:
                self._retire_memory_indexes(conn, decayed_items, now_val)
        return decayed_items

    _CONFLICT_GENERIC_TOKENS = frozenset(
        {
            "agent",
            "agents",
            "ai",
            "llm",
            "mcp",
            "app",
            "api",
            "ui",
            "ux",
            "always",
            "never",
            "avoid",
            "disable",
            "disabled",
            "enable",
            "enabled",
            "prefer",
            "preferred",
            "should",
            "must",
            "using",
            "default",
            "system",
            "config",
            "model",
            "strategy",
            "policy",
            "project",
            "memory",
            "memories",
            "decision",
            "decisions",
            "local",
            "data",
            "user",
            "users",
            "tool",
            "tools",
            "rule",
            "rules",
            "preference",
            "preferences",
            "workflow",
            "workflows",
            "chat",
            "dialog",
            "language",
            "interaction",
            "for",
            "the",
            "and",
            "with",
            "from",
            "that",
            "this",
            "into",
            "only",
            "策略",
            "模型",
            "系统",
            "默认",
            "功能",
            "用户",
            "数据",
            "方案",
            "问题",
            "工具",
            "项目",
            "需求",
            "规则",
            "记录",
            "记忆",
            "决策",
            "配置",
            "接口",
            "版本",
            "开发",
            "使用",
            "支持",
            "实现",
            "处理",
            "管理",
            "优化",
            "检查",
            "测试",
            "部署",
            "服务",
            "内容",
            "方式",
            "流程",
            "本地",
            "模式",
            "状态",
            "结果",
            "建议",
            "优先",
            "自动",
            "当前",
            "需要",
            "应该",
            "可以",
            "进行",
            "通过",
            "基于",
            "相关",
            "主要",
            "避免",
            "不要",
            "禁止",
            "必须",
            "直接",
            "所有",
            "全部",
            "整体",
            "保持",
            "核心",
            "设计",
            "偏好",
            "交互",
            "对话",
            "语言",
            "体验",
            "场景",
            "习惯",
            "工作",
            "信息",
            "消息",
            "文本",
            "说明",
            "提示",
            "输出",
            "输入",
            "展示",
            "页面",
            "界面",
            "操作",
        }
    )

    @classmethod
    def _conflict_topic_tokens(cls, text: str) -> set[str]:
        return {t for t in cls._memory_token_set(text) if t not in cls._CONFLICT_GENERIC_TOKENS}

    def detect_conflict_candidates(
        self,
        *,
        agent: bool = True,
        limit: int = 15,
        now_ts_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Deterministically detect contradicting or overlapping active memories & decisions."""
        now_val = now_ts_ms if now_ts_ms is not None else now_ms()
        capped = max(1, min(int(limit), 50))
        with self._tx(False) as conn:
            m_cols = self._memory_columns(conn)
            mem_where = ["deleted = 0", "needs_review = 0"]
            mem_params: list[Any] = []
            if agent:
                mem_where.extend(["privacy_tier != 'local_only'", evidence_sql("memory", at_ms=now_val)])
            if "decayed" in m_cols:
                mem_where.append("COALESCE(decayed, 0) = 0")
            if "expires_at" in m_cols:
                mem_where.append("(expires_at IS NULL OR expires_at > ?)")
                mem_params.append(now_val)
            mem_rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(mem_where)} ORDER BY updated_at DESC LIMIT 120",
                mem_params,
            ).fetchall()
            memories = [self._memory_dict(conn, r) for r in mem_rows]

            dec_where = ["status = 'active'"]
            if agent:
                dec_where.extend(["privacy_tier != 'local_only'", evidence_sql("decision", at_ms=now_val)])
            dec_rows = conn.execute(
                f"SELECT * FROM decisions WHERE {' AND '.join(dec_where)} ORDER BY valid_at DESC LIMIT 80"
            ).fetchall()
            decisions = [self._decision_dict(conn, r) for r in dec_rows]

        norm_titles = [
            re.sub(r"[\s\-_:/·•]+", "", (m.get("title") or "").lower()) for m in memories
        ]
        title_toks = [self._conflict_topic_tokens(m.get("title") or "") for m in memories]
        body_toks = [
            self._conflict_topic_tokens(f"{m.get('title') or ''} {m.get('body') or ''}") for m in memories
        ]
        polarities = [
            self._text_polarity(f"{m.get('title') or ''} {m.get('body') or ''}") for m in memories
        ]

        candidates: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()

        # 1. Active Memory vs Active Memory within same scope
        for i in range(len(memories)):
            mi = memories[i]
            ti, tti, si, pi = norm_titles[i], title_toks[i], body_toks[i], polarities[i]
            for j in range(i + 1, len(memories)):
                mj = memories[j]
                if (mi.get("project") or "") != (mj.get("project") or ""):
                    continue
                tj, ttj, sj, pj = norm_titles[j], title_toks[j], body_toks[j], polarities[j]
                union_s = si | sj
                shared = sorted(si & sj)
                jaccard = (len(shared) / len(union_s)) if union_s else 0.0
                title_shared = tti & ttj
                title_union = tti | ttj
                title_sim = (len(title_shared) / len(title_union)) if title_union else 0.0
                exact_title = bool(ti and ti == tj)
                opposite_pol = (pi == "pos" and pj == "neg") or (pi == "neg" and pj == "pos")

                conflict_type = ""
                reason = ""
                score = 0.0
                if opposite_pol and (
                    exact_title
                    or len(title_shared) >= 2
                    or title_sim >= 0.45
                    or len(shared) >= 3
                    or jaccard >= 0.30
                ):
                    conflict_type = "contradiction"
                    reason = "同作用域规则存在反向表述"
                    score = round(min(1.0, 0.72 + jaccard * 0.28), 2)
                elif exact_title and jaccard < 0.75:
                    conflict_type = "contradiction"
                    reason = "同名记忆内容不一致"
                    score = 0.85
                elif exact_title or (len(shared) >= 3 and jaccard >= 0.65):
                    conflict_type = "overlap"
                    reason = "同主题存在多条重叠记忆"
                    score = round(1.0 if exact_title else jaccard, 2)
                if not conflict_type:
                    continue
                pair_key = (min(mi["id"], mj["id"]), max(mi["id"], mj["id"]))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                candidates.append(
                    {
                        "kind": "memory_vs_memory",
                        "conflict_type": conflict_type,
                        "project": mi.get("project") or "global",
                        "item_a": {
                            "kind": "memory",
                            "id": mi["id"],
                            "title": mi["title"],
                            "snippet": (mi.get("body") or "")[:160],
                            "updated_at": mi["updated_at"],
                        },
                        "item_b": {
                            "kind": "memory",
                            "id": mj["id"],
                            "title": mj["title"],
                            "snippet": (mj.get("body") or "")[:160],
                            "updated_at": mj["updated_at"],
                        },
                        "shared_tokens": shared[:8],
                        "reason": reason,
                        "score": score,
                    }
                )

        # 2. Active Memory vs Active Decision within matching project scope
        for d in decisions:
            d_proj = (d.get("project") or "").strip()
            d_topic = str(d.get("topic") or "")
            d_stmt = str(d.get("statement") or "")
            d_topic_toks = self._conflict_topic_tokens(d_topic)
            d_toks = self._conflict_topic_tokens(f"{d_topic} {d_stmt}")
            d_pol = self._text_polarity(f"{d_topic} {d_stmt}")
            d_norm_topic = re.sub(r"[\s\-_:/·•]+", "", d_topic.lower())
            for i, m in enumerate(memories):
                m_proj = (m.get("project") or "").strip()
                if d_proj and d_proj != "global" and m_proj and m_proj != d_proj:
                    continue
                si = body_toks[i]
                shared = sorted(si & d_toks)
                if not shared:
                    continue
                union_s = si | d_toks
                jaccard = len(shared) / len(union_s) if union_s else 0.0
                topic_hit = bool(
                    (d_norm_topic and len(d_norm_topic) >= 4 and d_norm_topic in norm_titles[i])
                    or (d_topic_toks and len(d_topic_toks & si) >= min(2, len(d_topic_toks)))
                )
                opposite_pol = (polarities[i] == "pos" and d_pol == "neg") or (
                    polarities[i] == "neg" and d_pol == "pos"
                )
                if not (opposite_pol and (topic_hit or len(shared) >= 3 or jaccard >= 0.30)):
                    continue
                pair_key = (m["id"], d["id"])
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                candidates.append(
                    {
                        "kind": "memory_vs_decision",
                        "conflict_type": "contradiction",
                        "project": m_proj or d_proj or "global",
                        "item_a": {
                            "kind": "memory",
                            "id": m["id"],
                            "title": m["title"],
                            "snippet": (m.get("body") or "")[:160],
                            "updated_at": m["updated_at"],
                        },
                        "item_b": {
                            "kind": "decision",
                            "id": d["id"],
                            "title": d_topic,
                            "snippet": d_stmt[:160],
                            "updated_at": d.get("updated_at") or d.get("valid_at"),
                        },
                        "shared_tokens": shared[:8],
                        "reason": "活跃记忆与现行决策表述相反",
                        "score": round(min(1.0, 0.78 + jaccard * 0.22), 2),
                    }
                )

        candidates.sort(
            key=lambda c: (
                0 if c["conflict_type"] == "contradiction" else 1,
                -float(c["score"]),
                c["item_a"]["id"],
                c["item_b"]["id"],
            )
        )
        return candidates[:capped]

    def _inspect_procedural_evidence(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
    ) -> tuple[bool, list[str], list[str]]:
        """Return `(has_local_only_evidence, distinct_shareable_ev_ids, distinct_utc_days)`."""
        ev_rows = conn.execute(
            """SELECT r.id, r.t_start, r.privacy_tier, r.deleted
               FROM memory_evidence me
               JOIN raw_events r ON r.id = me.raw_id
               WHERE me.memory_id = ?""",
            (memory_id,),
        ).fetchall()
        has_local_only = False
        ev_ids: set[str] = set()
        ev_days: set[str] = set()
        for r in ev_rows:
            if str(r["privacy_tier"] or "local_only") == "local_only":
                has_local_only = True
                continue
            if int(r["deleted"] or 0) != 0:
                continue
            ev_ids.add(str(r["id"]))
            t_start = int(r["t_start"] or 0)
            if t_start > 0:
                ev_days.add(self._utc_day_str(t_start))
        return has_local_only, sorted(ev_ids), sorted(ev_days)

    def detect_procedural_candidates(
        self,
        *,
        min_distinct_days: int = 2,
        min_evidence_count: int = 3,
        include_promoted: bool = False,
        agent: bool = True,
        now_ts_ms: int | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Detect durable preferences/workflows qualifying for Procedural Memory promotion.

        Strict gates:
        - Privacy: NEVER qualifies `local_only` memories or memories with ANY `local_only` evidence.
        - Multi-evidence: requires >= `min_distinct_days` (default 2) distinct UTC calendar days
          AND >= `min_evidence_count` (default 3) distinct supporting raw evidence IDs.
        - Excludes ephemeral/TTL, decayed, deleted, or quarantined memories.
        """
        del agent  # Procedural rules are always shareable-only (strict fail-closed privacy gate).
        now_val = now_ts_ms if now_ts_ms is not None else now_ms()
        req_days = max(1, int(min_distinct_days))
        req_evs = max(1, int(min_evidence_count))
        capped = max(1, min(int(limit), 50))
        candidates: list[dict[str, Any]] = []

        with self._tx(False) as conn:
            m_cols = self._memory_columns(conn)
            where = [
                "deleted = 0",
                "needs_review = 0",
                "privacy_tier != 'local_only'",
                evidence_sql("memory", at_ms=now_val),
            ]
            if "decayed" in m_cols:
                where.append("COALESCE(decayed, 0) = 0")
            if "expires_at" in m_cols:
                where.append("expires_at IS NULL")
            if "scope" in m_cols:
                where.append("COALESCE(scope, 'global') != 'ephemeral'")
            if not include_promoted and "procedural" in m_cols:
                where.append("COALESCE(procedural, 0) = 0")
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(where)} ORDER BY updated_at DESC LIMIT 200"
            ).fetchall()
            for r in rows:
                kind = str(r["kind"] or "")
                if kind not in self._PROCEDURAL_ELIGIBLE_KINDS:
                    continue
                if "expires_at" in m_cols and r["expires_at"] is not None and int(r["expires_at"]) <= now_val:
                    continue
                has_local_only, ev_ids, ev_days = self._inspect_procedural_evidence(conn, str(r["id"]))
                if has_local_only:
                    continue
                if len(ev_days) < req_days or len(ev_ids) < req_evs:
                    continue
                mem = self._memory_dict(conn, r)
                candidates.append(
                    {
                        "memory_id": mem["id"],
                        "title": mem["title"],
                        "body": mem["body"],
                        "kind": mem["kind"],
                        "project": mem.get("project"),
                        "scope": mem.get("scope") or "global",
                        "privacy_tier": mem["privacy_tier"],
                        "procedural": bool(mem.get("procedural")),
                        "procedural_promoted_at": mem.get("procedural_promoted_at"),
                        "distinct_days": len(ev_days),
                        "evidence_days": ev_days,
                        "distinct_evidence_count": len(ev_ids),
                        "evidence_ids": ev_ids[:10],
                        "usage_count": mem.get("usage_count", 0),
                        "qualified": True,
                        "reason": f"跨 {len(ev_days)} 天由 {len(ev_ids)} 条独立证据印证",
                    }
                )

        candidates.sort(
            key=lambda c: (
                -int(c["distinct_days"]),
                -int(c["distinct_evidence_count"]),
                -int(c["usage_count"]),
                str(c["memory_id"]),
            )
        )
        return candidates[:capped]

    def promote_procedural_memory(
        self,
        memory_id: str,
        *,
        promote: bool = True,
        min_distinct_days: int = 2,
        min_evidence_count: int = 3,
        dry_run: bool = False,
        record_diff: bool = True,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Promote (or demote) a qualified memory into a high-priority Procedural Memory rule."""
        del actor
        now_val = now_ms()
        req_days = max(1, int(min_distinct_days))
        req_evs = max(1, int(min_evidence_count))

        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? AND deleted = 0",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise HubStoreError(f"Memory not found: {memory_id}", 404)
            m_cols = self._memory_columns(conn)
            if promote and self.is_memory_proposal(row):
                raise HubStoreError("Review a proposed memory before promoting it", 409)
            mem_before = self._memory_dict(conn, row)
            has_local_only, ev_ids, ev_days = self._inspect_procedural_evidence(conn, memory_id)
            if promote and has_private_evidence(conn, mem_before["evidence_ids"]):
                raise HubStoreError("Missing, local_only or unavailable evidence cannot support a rule", 403)

        if not promote:
            if dry_run:
                return {"ok": True, "action": "would_demote", "dry_run": True, "memory": mem_before}
            with self._tx(True) as conn:
                conn.execute(
                    "UPDATE memories SET procedural = 0, procedural_promoted_at = NULL, updated_at = ? WHERE id = ?",
                    (now_val, memory_id),
                )
                updated_row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
                updated_mem = self._memory_dict(conn, updated_row)
            self._after_commit(self.sync_markdown_memory_layer)
            return {"ok": True, "action": "demoted", "dry_run": False, "memory": updated_mem}

        # Fail-closed privacy gate
        if mem_before["privacy_tier"] == "local_only" or has_local_only:
            raise HubStoreError(
                "local_only memory or evidence cannot be promoted into a shareable procedural rule",
                403,
            )
        if mem_before["needs_review"]:
            raise HubStoreError("Quarantined memory cannot be promoted into a procedural rule", 400)
        if mem_before["decayed"] or (
            mem_before.get("expires_at") is not None and int(mem_before["expires_at"]) <= now_val
        ):
            raise HubStoreError("Expired or decayed memory cannot be promoted into a procedural rule", 400)
        if mem_before.get("expires_at") is not None or mem_before.get("scope") == "ephemeral":
            raise HubStoreError("Clear ephemeral TTL before promoting a memory to a procedural rule", 400)
        if mem_before["kind"] not in self._PROCEDURAL_ELIGIBLE_KINDS:
            raise HubStoreError(
                f"Memory kind '{mem_before['kind']}' is not eligible for procedural promotion",
                400,
            )
        if len(ev_days) < req_days or len(ev_ids) < req_evs:
            raise HubStoreError(
                f"Procedural promotion requires >= {req_days} distinct days and >= {req_evs} distinct "
                f"supporting evidence items (found {len(ev_days)} day(s), {len(ev_ids)} evidence item(s))",
                400,
            )

        if dry_run:
            return {
                "ok": True,
                "action": "eligible",
                "dry_run": True,
                "distinct_days": len(ev_days),
                "evidence_days": ev_days,
                "distinct_evidence_count": len(ev_ids),
                "memory": mem_before,
            }

        was_promoted = bool(mem_before.get("procedural"))
        with self._tx(True) as conn:
            current = conn.execute(
                "SELECT revision FROM memories WHERE id=?", (memory_id,)
            ).fetchone()
            if (not current or current["revision"] != row["revision"]
                    or not derivative_allowed(conn, "memory", memory_id)):
                raise HubStoreError("Memory changed before promotion", 409)
            if "procedural" in m_cols:
                conn.execute(
                    """UPDATE memories
                       SET procedural = 1,
                           procedural_promoted_at = COALESCE(procedural_promoted_at, ?),
                           updated_at = ?
                       WHERE id = ?""",
                    (now_val, now_val, memory_id),
                )
            updated_row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            updated_mem = self._memory_dict(conn, updated_row)

        emitted_diffs: list[dict[str, Any]] = []
        if record_diff and not was_promoted:
            rk = "proc_" + hashlib.sha256(
                f"{memory_id}:{len(ev_days)}:{len(ev_ids)}:{now_val}".encode()
            ).hexdigest()[:16]
            emitted_diffs = self.record_dream_diff_batch(
                dream_run_key=rk,
                changes=[
                    {
                        "target_kind": "memory",
                        "target_id": memory_id,
                        "change_type": "procedural_promoted",
                        "title": updated_mem["title"],
                        "summary": f"已由 {len(ev_days)} 天 {len(ev_ids)} 条证据晋升为程序性规则（将优先注入会话热索引）。",
                        "after_snapshot": updated_mem["body"],
                        "evidence_ids": ev_ids,
                    }
                ],
                max_items=1,
                created_at_ms=now_val,
            )

        self._after_commit(self.sync_markdown_memory_layer)
        return {
            "ok": True,
            "action": "already_promoted" if was_promoted else "promoted",
            "dry_run": False,
            "distinct_days": len(ev_days),
            "evidence_days": ev_days,
            "distinct_evidence_count": len(ev_ids),
            "dream_diffs": emitted_diffs,
            "memory": updated_mem,
        }

    def extend_or_restore_memory(
        self,
        memory_id: str,
        *,
        extend_days: int | None = None,
        clear_ttl: bool = False,
        restore: bool = True,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Extend or clear a memory's TTL and/or restore an expired or decayed memory."""
        del actor
        now_val = now_ms()
        if extend_days is not None and (int(extend_days) < 1 or int(extend_days) > 3650):
            raise HubStoreError("extend_days must be between 1 and 3650", 400)

        with self._tx(True) as conn:
            row = conn.execute(
                "SELECT * FROM memories WHERE id = ? AND deleted = 0",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise HubStoreError(f"Memory not found: {memory_id}", 404)
            m_cols = self._memory_columns(conn)
            cur_exp = row["expires_at"] if "expires_at" in m_cols else None
            cur_scope = str(row["scope"] or "global") if "scope" in m_cols else "global"
            cur_proj = row["project"]
            was_decayed = bool(row["decayed"]) if "decayed" in m_cols else False
            was_expired = bool(cur_exp is not None and int(cur_exp) <= now_val)

            new_exp = cur_exp
            new_scope = cur_scope
            if clear_ttl:
                new_exp = None
                if new_scope == "ephemeral":
                    new_scope = "project" if cur_proj else "global"
            elif extend_days is not None:
                base_ts = max(now_val, int(cur_exp or 0))
                new_exp = base_ts + int(extend_days) * 86_400_000
            elif restore and was_expired:
                new_exp = None
                if new_scope == "ephemeral":
                    new_scope = "project" if cur_proj else "global"

            if restore:
                if "decay_reason" in m_cols and "decayed_at" in m_cols:
                    conn.execute(
                        """UPDATE memories
                           SET expires_at = ?, scope = ?, decayed = 0, decay_reason = '',
                               decayed_at = NULL, manual_edited = 1, last_used_at = ?, updated_at = ?
                           WHERE id = ?""",
                        (new_exp, new_scope, now_val, now_val, memory_id),
                    )
                else:
                    conn.execute(
                        """UPDATE memories
                           SET expires_at = ?, scope = ?, decayed = 0, manual_edited = 1,
                               last_used_at = ?, updated_at = ?
                           WHERE id = ?""",
                        (new_exp, new_scope, now_val, now_val, memory_id),
                    )
            else:
                conn.execute(
                    "UPDATE memories SET expires_at = ?, scope = ?, manual_edited = 1, updated_at = ? WHERE id = ?",
                    (new_exp, new_scope, now_val, memory_id),
                )
            self.refresh_memory_access(conn, memory_id, now_val)
            updated_row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            updated_mem = self._memory_dict(conn, updated_row)

        self.sync_markdown_memory_layer()
        return {
            "ok": True,
            "memory": updated_mem,
            "expires_at": new_exp,
            "restored": bool(restore and (was_decayed or was_expired)),
        }

    def get_memory_lifecycle_summary(
        self,
        *,
        expiring_within_days: int = 7,
        recent_days: int = 30,
        min_distinct_days: int = 2,
        min_evidence_count: int = 3,
        agent: bool = True,
        now_ts_ms: int | None = None,
    ) -> dict[str, Any]:
        """Pure read-only observability snapshot of memory lifecycle, conflicts & procedural rules."""
        now_val = now_ts_ms if now_ts_ms is not None else now_ms()
        soon_cutoff = now_val + max(1, int(expiring_within_days)) * 86_400_000
        recent_cutoff = now_val - max(1, int(recent_days)) * 86_400_000

        expiring_soon: list[dict[str, Any]] = []
        expired_recent: list[dict[str, Any]] = []
        procedural_active: list[dict[str, Any]] = []

        with self._tx(False) as conn:
            m_cols = self._memory_columns(conn)
            priv_clause = (
                f"AND privacy_tier != 'local_only' AND needs_review=0 AND {evidence_sql('memory', at_ms=now_val)}"
                if agent else ""
            )

            if "expires_at" in m_cols:
                dec_clause = "AND COALESCE(decayed, 0) = 0" if "decayed" in m_cols else ""
                soon_rows = conn.execute(
                    f"""SELECT * FROM memories
                        WHERE deleted = 0 AND needs_review = 0 {priv_clause} {dec_clause}
                          AND expires_at IS NOT NULL AND expires_at > ? AND expires_at <= ?
                        ORDER BY expires_at ASC LIMIT 30""",
                    (now_val, soon_cutoff),
                ).fetchall()
                for r in soon_rows:
                    m = self._memory_dict(conn, r)
                    rem_ms = max(0, int(m["expires_at"]) - now_val)
                    expiring_soon.append(
                        {
                            "id": m["id"],
                            "title": m["title"],
                            "body": m["body"][:200],
                            "kind": m["kind"],
                            "project": m.get("project"),
                            "scope": m.get("scope") or "ephemeral",
                            "expires_at": m["expires_at"],
                            "hours_remaining": round(rem_ms / 3_600_000.0, 1),
                            "days_remaining": max(0, int((rem_ms + 86_399_999) // 86_400_000)),
                            "evidence_ids": m.get("evidence_ids") or [],
                        }
                    )

            decayed_cond = "COALESCE(decayed, 0) = 1" if "decayed" in m_cols else "0"
            exp_cond = "expires_at IS NOT NULL AND expires_at <= ?" if "expires_at" in m_cols else "0"
            exp_params: list[Any] = [now_val] if "expires_at" in m_cols else []
            dec_time_expr = (
                "COALESCE(decayed_at, expires_at, updated_at)"
                if ("decayed_at" in m_cols and "expires_at" in m_cols)
                else "updated_at"
            )
            recent_rows = conn.execute(
                f"""SELECT * FROM memories
                    WHERE deleted = 0 {priv_clause}
                      AND (({decayed_cond}) OR ({exp_cond}))
                      AND {dec_time_expr} >= ?
                    ORDER BY {dec_time_expr} DESC LIMIT 30""",
                [*exp_params, recent_cutoff],
            ).fetchall()
            for r in recent_rows:
                m = self._memory_dict(conn, r)
                reason = m.get("decay_reason") or (
                    "ttl_expired"
                    if (m.get("expires_at") is not None and int(m["expires_at"]) <= now_val)
                    else "unused_decay"
                )
                expired_recent.append(
                    {
                        "id": m["id"],
                        "title": m["title"],
                        "body": m["body"][:200],
                        "kind": m["kind"],
                        "project": m.get("project"),
                        "expires_at": m.get("expires_at"),
                        "decayed": bool(m.get("decayed")),
                        "decay_reason": reason,
                        "decayed_at": m.get("decayed_at") or m.get("expires_at") or m.get("updated_at"),
                        "evidence_ids": m.get("evidence_ids") or [],
                    }
                )

            if "procedural" in m_cols:
                proc_where = [
                    "deleted = 0",
                    "needs_review = 0",
                    "privacy_tier != 'local_only'",
                    evidence_sql("memory", at_ms=now_val),
                    "COALESCE(procedural, 0) = 1",
                ]
                proc_params: list[Any] = []
                if "decayed" in m_cols:
                    proc_where.append("COALESCE(decayed, 0) = 0")
                if "expires_at" in m_cols:
                    proc_where.append("(expires_at IS NULL OR expires_at > ?)")
                    proc_params.append(now_val)
                proc_rows = conn.execute(
                    f"""SELECT * FROM memories
                        WHERE {' AND '.join(proc_where)}
                        ORDER BY COALESCE(procedural_promoted_at, updated_at) DESC, id ASC LIMIT 30""",
                    proc_params,
                ).fetchall()
                for r in proc_rows:
                    m = self._memory_dict(conn, r)
                    _, ev_ids, ev_days = self._inspect_procedural_evidence(conn, m["id"])
                    procedural_active.append(
                        {
                            "memory_id": m["id"],
                            "id": m["id"],
                            "title": m["title"],
                            "body": m["body"][:240],
                            "kind": m["kind"],
                            "project": m.get("project"),
                            "scope": m.get("scope") or "global",
                            "procedural_promoted_at": m.get("procedural_promoted_at"),
                            "distinct_days": len(ev_days),
                            "distinct_evidence_count": len(ev_ids),
                            "evidence_ids": ev_ids[:8],
                        }
                    )

        conflict_candidates = self.detect_conflict_candidates(agent=agent, limit=15, now_ts_ms=now_val)
        procedural_candidates = self.detect_procedural_candidates(
            min_distinct_days=min_distinct_days,
            min_evidence_count=min_evidence_count,
            include_promoted=False,
            agent=agent,
            now_ts_ms=now_val,
            limit=20,
        )

        return {
            "expiring_soon": expiring_soon,
            "expired_recent": expired_recent,
            "conflict_candidates": conflict_candidates,
            "procedural_candidates": procedural_candidates,
            "procedural_active": procedural_active,
            "counts": {
                "expiring_soon": len(expiring_soon),
                "expired_recent": len(expired_recent),
                "conflict_candidates": len(conflict_candidates),
                "procedural_candidates": len(procedural_candidates),
                "procedural_active": len(procedural_active),
            },
        }

    def sweep_memory_lifecycle(
        self,
        *,
        now_ts_ms: int | None = None,
        max_unused_days: int = 30,
        expiring_within_days: int = 7,
        recent_days: int = 30,
        min_distinct_days: int = 2,
        min_evidence_count: int = 3,
        dry_run: bool = False,
        record_diffs: bool = True,
        include_local_only: bool = False,
        auto_promote_procedural: bool = False,
        actor: str = "autodream:lifecycle",
    ) -> dict[str, Any]:
        """Deterministic Phase-5 memory lifecycle sweep (TTL expiry, forgetting-curve decay, procedural gate).

        Safe to run inside sleep-time AutoDream even when no LLM runner executes; strictly
        respects `local_only` privacy boundaries and preserves 100% L0 raw evidence traceability.
        """
        now_val = now_ts_ms if now_ts_ms is not None else now_ms()
        ttl_expired = self.expire_ttl_memories(
            now_ts_ms=now_val,
            dry_run=dry_run,
            include_local_only=include_local_only,
        )
        unused_decayed = self.decay_unused_memories(
            max_unused_days=max_unused_days,
            now_ts_ms=now_val,
            dry_run=dry_run,
        )

        promoted_items: list[dict[str, Any]] = []
        if auto_promote_procedural:
            candidates = self.detect_procedural_candidates(
                min_distinct_days=min_distinct_days,
                min_evidence_count=min_evidence_count,
                include_promoted=False,
                agent=True,
                now_ts_ms=now_val,
                limit=5,
            )
            for cand in candidates:
                if dry_run:
                    promoted_items.append(cand)
                else:
                    res = self.promote_procedural_memory(
                        cand["memory_id"],
                        promote=True,
                        min_distinct_days=min_distinct_days,
                        min_evidence_count=min_evidence_count,
                        dry_run=False,
                        record_diff=False,
                        actor=actor,
                    )
                    promoted_items.append(res["memory"])

        diff_changes: list[dict[str, Any]] = []
        for item in ttl_expired:
            diff_changes.append(
                {
                    "target_kind": "memory",
                    "target_id": item["id"],
                    "change_type": "expired",
                    "title": item["title"],
                    "summary": "已超过设定的 TTL 有效期，已自动归档退场（L0 原始证据完整保留，可一键恢复）。",
                    "before_snapshot": item["body"],
                    "evidence_ids": item.get("evidence_ids") or [],
                }
            )
        for item in unused_decayed:
            diff_changes.append(
                {
                    "target_kind": "memory",
                    "target_id": item["id"],
                    "change_type": "decayed",
                    "title": item["title"],
                    "summary": f"连续超过 {max_unused_days} 天未被调用，已自动降权退场（可一键恢复）。",
                    "before_snapshot": item["body"],
                    "evidence_ids": item.get("evidence_ids") or [],
                }
            )
        for item in promoted_items:
            mid = str(item.get("id") or item.get("memory_id") or "")
            if not mid:
                continue
            diff_changes.append(
                {
                    "target_kind": "memory",
                    "target_id": mid,
                    "change_type": "procedural_promoted",
                    "title": str(item.get("title") or ""),
                    "summary": "满足跨日多证据门槛，已自动晋升为程序性规则（优先注入热索引）。",
                    "after_snapshot": str(item.get("body") or ""),
                    "evidence_ids": item.get("evidence_ids") or [],
                }
            )

        emitted_diffs: list[dict[str, Any]] = []
        if record_diffs and not dry_run and diff_changes:
            fp_src = "|".join(
                sorted(f"{c['target_kind']}:{c['target_id']}:{c['change_type']}" for c in diff_changes[:10])
            )
            run_key = "lifecycle_" + hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]
            emitted_diffs = self.record_dream_diff_batch(
                dream_run_key=run_key,
                changes=diff_changes,
                max_items=10,
                created_at_ms=now_val,
            )

        if (ttl_expired or unused_decayed) and not dry_run:
            self.sync_markdown_memory_layer()

        summary = self.get_memory_lifecycle_summary(
            expiring_within_days=expiring_within_days,
            recent_days=recent_days,
            min_distinct_days=min_distinct_days,
            min_evidence_count=min_evidence_count,
            agent=not include_local_only,
            now_ts_ms=now_val,
        )
        return {
            "ok": True,
            "dry_run": dry_run,
            "ttl_expired_ids": [m["id"] for m in ttl_expired],
            "unused_decayed_ids": [m["id"] for m in unused_decayed],
            "procedural_promoted_ids": [
                str(m.get("id") or m.get("memory_id")) for m in promoted_items if (m.get("id") or m.get("memory_id"))
            ],
            "dream_diffs": emitted_diffs,
            **summary,
        }

    def record_dream_diff_batch(
        self,
        *,
        dream_run_key: str,
        changes: list[dict[str, Any]],
        max_items: int = 5,
        created_at_ms: int | None = None,
    ) -> list[dict[str, Any]]:
        """Persist up to `max_items` high-signal periodic diffs idempotently for Main Feed."""
        if not dream_run_key or not changes:
            return []
        ts = created_at_ms if created_at_ms is not None else now_ms()
        inserted: list[dict[str, Any]] = []
        with self._tx(True) as conn:
            for ch in changes[: max(1, min(max_items, 10))]:
                target_kind = str(ch.get("target_kind") or "memory")
                target_id = str(ch.get("target_id") or "").strip()
                change_type = str(ch.get("change_type") or "added")
                title = str(ch.get("title") or "").strip()
                summary = str(ch.get("summary") or "").strip()
                if not target_id or not title:
                    continue
                ev_ids = [str(e).strip() for e in (ch.get("evidence_ids") or []) if str(e).strip()]
                diff_id = f"diff_{new_ulid()}"
                cur = conn.execute(
                    """INSERT OR IGNORE INTO dream_diffs (
                           id, dream_run_key, target_kind, target_id, change_type,
                           title, summary, before_snapshot, after_snapshot,
                           evidence_ids_json, status, created_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)""",
                    (
                        diff_id,
                        dream_run_key,
                        target_kind,
                        target_id,
                        change_type,
                        title[:160],
                        summary[:500],
                        str(ch.get("before_snapshot") or "")[:2000],
                        str(ch.get("after_snapshot") or "")[:2000],
                        json.dumps(ev_ids, ensure_ascii=False),
                        ts,
                    ),
                )
                if cur.rowcount > 0:
                    inserted.append(
                        {
                            "id": diff_id,
                            "dream_run_key": dream_run_key,
                            "target_kind": target_kind,
                            "target_id": target_id,
                            "change_type": change_type,
                            "title": title[:160],
                            "summary": summary[:500],
                            "evidence_ids": ev_ids,
                            "status": "active",
                            "created_at": ts,
                        }
                    )
        return inserted

    def _dream_diff_dict(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        primary_sources: dict[tuple[str, str], str] | None = None,
    ) -> dict[str, Any]:
        ev_ids = json.loads(row["evidence_ids_json"] or "[]")
        evidence_previews: list[dict[str, Any]] = []
        preview_primary_source: str | None = None
        for eid in ev_ids[:4]:
            r = conn.execute(
                "SELECT id, source, privacy_tier, t_start, title, body_text FROM raw_events WHERE id = ? AND deleted = 0",
                (eid,),
            ).fetchone()
            if r is None or r["privacy_tier"] == "local_only":
                continue
            src_str = str(r["source"] or "").strip()
            if src_str and (preview_primary_source is None or (preview_primary_source == "notes.manual" and src_str != "notes.manual")):
                preview_primary_source = src_str
            raw_snippet = (r["body_text"] or r["title"] or "").strip()[:240]
            clean_snippet, _ = redact_sensitive_text(raw_snippet)
            evidence_previews.append(
                {
                    "id": r["id"],
                    "source": r["source"],
                    "t_start": r["t_start"],
                    "snippet": clean_snippet,
                }
            )
        keys = set(row.keys())
        target_kind = str(row["target_kind"] or "")
        target_id = str(row["target_id"] or "")
        memory_kind: str | None = None
        body_text = ""
        privacy_tier = "shareable"
        project_val: str | None = None

        if target_kind == "decision":
            memory_kind = "decision"
            if "joined_decision_body" in keys:
                body_text = str(row["joined_decision_body"] or "").strip()
                if row["joined_decision_privacy"]:
                    privacy_tier = str(row["joined_decision_privacy"])
                if row["joined_decision_project"]:
                    project_val = str(row["joined_decision_project"]).strip() or None
            else:
                drow = conn.execute(
                    "SELECT statement, privacy_tier, project FROM decisions WHERE id = ?",
                    (target_id,),
                ).fetchone()
                if drow is not None:
                    body_text = str(drow["statement"] or "").strip()
                    if drow["privacy_tier"]:
                        privacy_tier = str(drow["privacy_tier"])
                    if drow["project"]:
                        project_val = str(drow["project"]).strip() or None
        elif target_kind == "memory":
            if "joined_memory_kind" in keys:
                joined_kind = row["joined_memory_kind"]
                if joined_kind:
                    memory_kind = str(joined_kind)
                elif str(row["change_type"] or "") == "procedural_promoted":
                    memory_kind = "procedure"
                if "joined_memory_body" in keys and row["joined_memory_body"]:
                    body_text = str(row["joined_memory_body"]).strip()
                if "joined_memory_privacy" in keys and row["joined_memory_privacy"]:
                    privacy_tier = str(row["joined_memory_privacy"])
                if "joined_memory_project" in keys and row["joined_memory_project"]:
                    project_val = str(row["joined_memory_project"]).strip() or None
            else:
                mrow = conn.execute(
                    "SELECT kind, body, privacy_tier, project FROM memories WHERE id = ?",
                    (target_id,),
                ).fetchone()
                if mrow is not None:
                    if mrow["kind"]:
                        memory_kind = str(mrow["kind"])
                    body_text = str(mrow["body"] or "").strip()
                    if mrow["privacy_tier"]:
                        privacy_tier = str(mrow["privacy_tier"])
                    if mrow["project"]:
                        project_val = str(mrow["project"]).strip() or None
                elif str(row["change_type"] or "") == "procedural_promoted":
                    memory_kind = "procedure"

        if not body_text:
            body_text = str(row["summary"] or row["after_snapshot"] or "").strip()
        if len(body_text) > 500:
            body_text = body_text[:500]
        if privacy_tier != "local_only":
            privacy_tier = "shareable"

        primary_source: str | None = preview_primary_source
        if not primary_source and primary_sources is not None:
            primary_source = primary_sources.get((target_kind, target_id))
        elif not primary_source and target_id:
            if target_kind == "memory":
                srow = conn.execute(
                    """SELECT r.source
                       FROM memory_evidence me
                       JOIN raw_events r ON r.id = me.raw_id
                       WHERE me.memory_id = ? AND r.source IS NOT NULL AND TRIM(r.source) != ''
                       ORDER BY CASE WHEN r.source = 'notes.manual' THEN 1 ELSE 0 END ASC, r.t_start DESC
                       LIMIT 1""",
                    (target_id,),
                ).fetchone()
                if srow is not None and srow["source"]:
                    primary_source = str(srow["source"]).strip() or None
            elif target_kind == "decision":
                srow = conn.execute(
                    """SELECT r.source
                       FROM decision_evidence de
                       JOIN raw_events r ON r.id = de.raw_id
                       WHERE de.decision_id = ? AND r.source IS NOT NULL AND TRIM(r.source) != ''
                       ORDER BY CASE WHEN r.source = 'notes.manual' THEN 1 ELSE 0 END ASC, r.t_start DESC
                       LIMIT 1""",
                    (target_id,),
                ).fetchone()
                if srow is not None and srow["source"]:
                    primary_source = str(srow["source"]).strip() or None

        return {
            "id": row["id"],
            "dream_run_key": row["dream_run_key"],
            "target_kind": row["target_kind"],
            "target_id": row["target_id"],
            "memory_kind": memory_kind,
            "change_type": row["change_type"],
            "title": row["title"],
            "summary": row["summary"],
            "body": body_text,
            "privacy": privacy_tier,
            "project": project_val,
            "primary_source": primary_source,
            "before_snapshot": row["before_snapshot"],
            "after_snapshot": row["after_snapshot"],
            "evidence_ids": ev_ids,
            "evidence_previews": evidence_previews,
            "status": row["status"],
            "user_annotation": row["user_annotation"],
            "annotated_at": row["annotated_at"],
            "reverted_at": row["reverted_at"],
            "created_at": row["created_at"],
        }

    def list_dream_diffs(
        self,
        *,
        limit_batches: int = 10,
        include_reverted: bool = False,
    ) -> dict[str, Any]:
        """Return periodic Dream diff batches grouped for Opt-out Main Feed rendering."""
        where = "" if include_reverted else "WHERE d.status != 'reverted'"
        with self._tx(False) as conn:
            rows = conn.execute(
                f"""SELECT d.*,
                           m.kind AS joined_memory_kind,
                           m.body AS joined_memory_body,
                           m.privacy_tier AS joined_memory_privacy,
                           m.project AS joined_memory_project,
                           dec.statement AS joined_decision_body,
                           dec.privacy_tier AS joined_decision_privacy,
                           dec.project AS joined_decision_project
                    FROM dream_diffs d
                    LEFT JOIN memories m ON d.target_kind = 'memory' AND m.id = d.target_id
                    LEFT JOIN decisions dec ON d.target_kind = 'decision' AND dec.id = d.target_id
                    {where}
                    ORDER BY d.created_at DESC, d.id DESC
                    LIMIT 120"""
            ).fetchall()
            primary_sources: dict[tuple[str, str], str] = {}
            mem_target_ids = sorted(
                {str(r["target_id"]) for r in rows if str(r["target_kind"] or "") == "memory" and r["target_id"]}
            )
            dec_target_ids = sorted(
                {str(r["target_id"]) for r in rows if str(r["target_kind"] or "") == "decision" and r["target_id"]}
            )
            if mem_target_ids:
                ph = ",".join("?" for _ in mem_target_ids)
                for sr in conn.execute(
                    f"""SELECT me.memory_id,
                               COALESCE(
                                   MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' AND r.source != 'notes.manual' THEN r.source END),
                                   MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' THEN r.source END)
                               ) AS primary_source
                        FROM memory_evidence me
                        JOIN raw_events r ON r.id = me.raw_id
                        WHERE me.memory_id IN ({ph})
                        GROUP BY me.memory_id""",
                    mem_target_ids,
                ).fetchall():
                    if sr["primary_source"]:
                        primary_sources[("memory", str(sr["memory_id"]))] = str(sr["primary_source"]).strip()
            if dec_target_ids:
                ph = ",".join("?" for _ in dec_target_ids)
                for sr in conn.execute(
                    f"""SELECT de.decision_id,
                               COALESCE(
                                   MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' AND r.source != 'notes.manual' THEN r.source END),
                                   MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' THEN r.source END)
                               ) AS primary_source
                        FROM decision_evidence de
                        JOIN raw_events r ON r.id = de.raw_id
                        WHERE de.decision_id IN ({ph})
                        GROUP BY de.decision_id""",
                    dec_target_ids,
                ).fetchall():
                    if sr["primary_source"]:
                        primary_sources[("decision", str(sr["decision_id"]))] = str(sr["primary_source"]).strip()

            grouped: dict[str, dict[str, Any]] = {}
            for r in rows:
                item = self._dream_diff_dict(conn, r, primary_sources=primary_sources)
                rk = item["dream_run_key"]
                if rk not in grouped:
                    if len(grouped) >= max(1, min(limit_batches, 30)):
                        continue
                    grouped[rk] = {
                        "dream_run_key": rk,
                        "created_at": item["created_at"],
                        "items": [],
                    }
                grouped[rk]["items"].append(item)
        batches = list(grouped.values())
        return {
            "batches": batches,
            "total_batches": len(batches),
            "total_items": sum(len(b["items"]) for b in batches),
        }

    def list_pending_diff_annotations(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """List user natural-language Feed annotations for the next AutoDream pass."""
        with self._tx(False) as conn:
            rows = conn.execute(
                """SELECT id, target_kind, target_id, change_type, title, user_annotation, annotated_at
                   FROM dream_diffs
                   WHERE status = 'annotated' AND user_annotation != ''
                   ORDER BY annotated_at DESC LIMIT ?""",
                (max(1, min(limit, 50)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def annotate_dream_diff(self, diff_id: str, annotation: str) -> dict[str, Any]:
        """Save a one-line natural-language Feed annotation and lock human edit priority."""
        note = (annotation or "").strip()
        if not note:
            raise HubStoreError("Annotation text must not be empty", 400)
        ts = now_ms()
        with self._tx(True) as conn:
            row = conn.execute("SELECT * FROM dream_diffs WHERE id = ?", (diff_id,)).fetchone()
            if row is None:
                raise HubStoreError(f"Dream diff not found: {diff_id}", 404)
            conn.execute(
                """UPDATE dream_diffs
                   SET status = 'annotated', user_annotation = ?, annotated_at = ?
                   WHERE id = ?""",
                (note[:1000], ts, diff_id),
            )
            if row["target_kind"] == "memory":
                conn.execute(
                    "UPDATE memories SET manual_edited = 1, updated_at = ? WHERE id = ?",
                    (ts, row["target_id"]),
                )
            updated = conn.execute("SELECT * FROM dream_diffs WHERE id = ?", (diff_id,)).fetchone()
            return self._dream_diff_dict(conn, updated)

    def revert_dream_diff(self, diff_id: str) -> dict[str, Any]:
        """One-click idempotent Opt-out undo for a periodic Feed memory diff."""
        ts = now_ms()
        with self._tx(False) as conn:
            row = conn.execute("SELECT * FROM dream_diffs WHERE id = ?", (diff_id,)).fetchone()
            if row is None:
                raise HubStoreError(f"Dream diff not found: {diff_id}", 404)
            if row["status"] == "reverted":
                return {
                    "ok": True,
                    "action_taken": "already_reverted",
                    "diff": self._dream_diff_dict(conn, row),
                }
            target_kind = row["target_kind"]
            target_id = row["target_id"]
            change_type = row["change_type"]
            before_snap = row["before_snapshot"] or ""

        action_taken = "marked_reverted"
        already_synced_md = False
        if target_kind == "memory":
            if change_type == "added":
                try:
                    self.delete_memory(target_id)
                    action_taken = "deleted_added_memory"
                    already_synced_md = True
                except HubStoreError as exc:
                    if exc.status == 404:
                        action_taken = "already_deleted_memory"
                    else:
                        raise
            elif change_type == "decayed":
                with self._tx(True) as conn:
                    m_cols = self._memory_columns(conn)
                    if "decay_reason" in m_cols and "decayed_at" in m_cols:
                        conn.execute(
                            """UPDATE memories
                               SET decayed = 0, decay_reason = '', decayed_at = NULL,
                                   expires_at = CASE WHEN expires_at IS NOT NULL AND expires_at <= ? THEN NULL ELSE expires_at END,
                                   manual_edited = 1, revision = revision + 1, last_used_at = ?, updated_at = ?
                               WHERE id = ?""",
                            (ts, ts, ts, target_id),
                        )
                    else:
                        conn.execute(
                            "UPDATE memories SET decayed = 0, manual_edited = 1, revision = revision + 1, last_used_at = ?, updated_at = ? WHERE id = ?",
                            (ts, ts, target_id),
                        )
                    self.refresh_memory_access(conn, target_id, ts)
                action_taken = "restored_decayed_memory"
            elif change_type == "expired":
                with self._tx(True) as conn:
                    m_cols = self._memory_columns(conn)
                    if "decay_reason" in m_cols and "decayed_at" in m_cols:
                        conn.execute(
                            """UPDATE memories
                               SET decayed = 0, decay_reason = '', decayed_at = NULL,
                                   expires_at = NULL,
                                   scope = CASE WHEN scope = 'ephemeral' THEN CASE WHEN project IS NOT NULL AND project != '' THEN 'project' ELSE 'global' END ELSE scope END,
                                   manual_edited = 1, revision = revision + 1, last_used_at = ?, updated_at = ?
                               WHERE id = ?""",
                            (ts, ts, target_id),
                        )
                    else:
                        conn.execute(
                            """UPDATE memories
                               SET decayed = 0, expires_at = NULL, manual_edited = 1,
                                   revision = revision + 1, last_used_at = ?, updated_at = ?
                               WHERE id = ?""",
                            (ts, ts, target_id),
                        )
                    self.refresh_memory_access(conn, target_id, ts)
                action_taken = "restored_expired_memory"
            elif change_type == "procedural_promoted":
                with self._tx(True) as conn:
                    m_cols = self._memory_columns(conn)
                    if "procedural" in m_cols:
                        conn.execute(
                            "UPDATE memories SET procedural = 0, procedural_promoted_at = NULL, updated_at = ? WHERE id = ?",
                            (ts, target_id),
                        )
                action_taken = "demoted_procedural_memory"
            elif change_type == "updated" and before_snap:
                with self._tx(True) as conn:
                    conn.execute(
                        "UPDATE memories SET body = ?, manual_edited = 1, revision = revision + 1, updated_at = ? WHERE id = ?",
                        (before_snap, ts, target_id),
                    )
                    self.refresh_memory_access(conn, target_id, ts)
                action_taken = "restored_previous_memory_body"
        elif target_kind == "decision" and change_type == "added":
            try:
                self.retract_decision(target_id, reason="Reverted from Main Feed", author="owner")
                action_taken = "retracted_added_decision"
                already_synced_md = True
            except HubStoreError as exc:
                if exc.status == 404:
                    action_taken = "already_retracted_decision"
                else:
                    raise

        with self._tx(True) as conn:
            conn.execute(
                "UPDATE dream_diffs SET status = 'reverted', reverted_at = ? WHERE id = ?",
                (ts, diff_id),
            )
            updated = conn.execute("SELECT * FROM dream_diffs WHERE id = ?", (diff_id,)).fetchone()
            diff_out = self._dream_diff_dict(conn, updated)

        if not already_synced_md:
            self.sync_markdown_memory_layer()
        return {"ok": True, "action_taken": action_taken, "diff": diff_out}

    def unrevert_dream_diff(
        self,
        diff_id: str,
        *,
        expected_target_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Restore a reverted dream_diffs row back to 'pending' (e.g., when undoing '忘掉')."""
        did = str(diff_id or "").strip()
        if not did:
            return None
        with self._tx(True) as conn:
            row = conn.execute("SELECT * FROM dream_diffs WHERE id = ?", (did,)).fetchone()
            if row is None:
                return None
            if expected_target_id and str(row["target_id"] or "") != str(expected_target_id):
                return None
            if str(row["status"] or "") == "reverted":
                conn.execute(
                    "UPDATE dream_diffs SET status = 'pending', reverted_at = NULL WHERE id = ?",
                    (did,),
                )
                row = conn.execute("SELECT * FROM dream_diffs WHERE id = ?", (did,)).fetchone()
            return self._dream_diff_dict(conn, row) if row is not None else None

    def prune_and_reindex(
        self,
        *,
        curator_agent: str = "agent",
        summary: str = "",
        delete_memory_ids: list[str] | None = None,
        retract_decision_ids: list[str] | None = None,
        allow_local_only: bool = False,
        auto_decay_unused: bool = True,
        max_unused_days: int = 30,
        emit_feed_diff: bool = True,
    ) -> dict[str, Any]:
        """Execute AutoDream Phase 4 (Prune, Decay, Emit Periodic Diff & Re-index)."""
        deleted_memories: list[str] = []
        retracted_decisions: list[str] = []
        skipped: list[dict[str, str]] = []
        diff_candidates: list[dict[str, Any]] = []

        if delete_memory_ids or retract_decision_ids:
            with self._memory_change(), self._tx(True) as conn:
                for mid in delete_memory_ids or []:
                    mid_s = str(mid).strip()
                    if not mid_s:
                        continue
                    row = conn.execute(
                        "SELECT id, title, body, privacy_tier FROM memories WHERE id=? AND deleted=0", (mid_s,)
                    ).fetchone()
                    if row is None:
                        skipped.append({"id": mid_s, "reason": "not_found"})
                        continue
                    if not allow_local_only and row["privacy_tier"] == "local_only":
                        skipped.append({"id": mid_s, "reason": "local_only_protected"})
                        continue
                    if not allow_local_only and not derivative_allowed(conn, "memory", mid_s):
                        skipped.append({"id": mid_s, "reason": "evidence_unavailable"})
                        continue
                    self.delete_memory(mid_s)
                    deleted_memories.append(mid_s)

                for did in retract_decision_ids or []:
                    did_s = str(did).strip()
                    if not did_s:
                        continue
                    row = conn.execute(
                        "SELECT id, topic, statement, privacy_tier, status FROM decisions WHERE id=?", (did_s,)
                    ).fetchone()
                    if row is None or row["status"] == "retracted":
                        skipped.append({"id": did_s, "reason": "not_found_or_retracted"})
                        continue
                    if not allow_local_only and row["privacy_tier"] == "local_only":
                        skipped.append({"id": did_s, "reason": "local_only_protected"})
                        continue
                    if not allow_local_only and not derivative_allowed(conn, "decision", did_s):
                        skipped.append({"id": did_s, "reason": "evidence_unavailable"})
                        continue
                    self.retract_decision(did_s, reason=summary or "AutoDream consolidation prune", author=curator_agent)
                    retracted_decisions.append(did_s)
                    diff_candidates.append(
                        {
                            "target_kind": "decision",
                            "target_id": did_s,
                            "change_type": "retracted",
                            "title": f"已撤回旧决策：{row['topic']}",
                            "summary": str(row["statement"] or "")[:240],
                            "before_snapshot": str(row["statement"] or ""),
                            "evidence_ids": [],
                        }
                    )

        now = now_ms()
        prev = self._load_consolidation_state()
        prev_ms = int(prev.get("last_consolidated_at_ms") or 0)

        ttl_expired_memories: list[dict[str, Any]] = []
        decayed_memories: list[dict[str, Any]] = []
        if auto_decay_unused:
            ttl_expired_memories = self.expire_ttl_memories(
                now_ts_ms=now, dry_run=False, include_local_only=allow_local_only
            )
            for em in ttl_expired_memories:
                diff_candidates.append(
                    {
                        "target_kind": "memory",
                        "target_id": em["id"],
                        "change_type": "expired",
                        "title": em["title"],
                        "summary": "已超过设定的 TTL 有效期，已自动归档退场（L0 原始证据完整保留，可一键恢复）。",
                        "before_snapshot": em["body"],
                        "evidence_ids": em.get("evidence_ids") or [],
                    }
                )
            decayed_memories = self.decay_unused_memories(
                max_unused_days=max_unused_days, now_ts_ms=now, dry_run=False
            )
            for dm in decayed_memories:
                diff_candidates.append(
                    {
                        "target_kind": "memory",
                        "target_id": dm["id"],
                        "change_type": "decayed",
                        "title": dm["title"],
                        "summary": f"连续超过 {max_unused_days} 天未被调用，已自动降权退场（可一键恢复）。",
                        "before_snapshot": dm["body"],
                        "evidence_ids": dm.get("evidence_ids") or [],
                    }
                )

        if emit_feed_diff:
            with self._tx(False) as conn:
                new_mems = conn.execute(
                    f"""SELECT * FROM memories
                       WHERE deleted = 0 AND needs_review=0 AND COALESCE(decayed, 0) = 0
                         AND (expires_at IS NULL OR expires_at>{now}) AND {evidence_sql("memory", at_ms=now)}
                         AND privacy_tier != 'local_only' AND updated_at > ?
                       ORDER BY updated_at DESC LIMIT 5""",
                    (prev_ms,),
                ).fetchall()
                for r in new_mems:
                    m = self._memory_dict(conn, r)
                    ctype = "updated" if int(m["revision"] or 1) > 1 else "added"
                    diff_candidates.append(
                        {
                            "target_kind": "memory",
                            "target_id": m["id"],
                            "change_type": ctype,
                            "title": m["title"],
                            "summary": m["body"][:260],
                            "after_snapshot": m["body"],
                            "evidence_ids": m.get("evidence_ids") or [],
                            "_rev": int(m["revision"] or 1),
                        }
                    )
                new_decs = conn.execute(
                    f"""SELECT * FROM decisions
                       WHERE status = 'active' AND privacy_tier != 'local_only' AND updated_at > ?
                         AND {evidence_sql("decision", at_ms=now)}
                       ORDER BY updated_at DESC LIMIT 3""",
                    (prev_ms,),
                ).fetchall()
                for r in new_decs:
                    d = self._decision_dict(conn, r)
                    diff_candidates.append(
                        {
                            "target_kind": "decision",
                            "target_id": d["id"],
                            "change_type": "added",
                            "title": f"[{d['project']}] {d['topic']}",
                            "summary": d["statement"][:260],
                            "after_snapshot": d["statement"],
                            "evidence_ids": d.get("evidence_ids") or [],
                            "_rev": int(d.get("revision") or 1),
                        }
                    )

        emitted_diffs: list[dict[str, Any]] = []
        if emit_feed_diff and diff_candidates:
            fp_src = "|".join(
                sorted(
                    f"{c['target_kind']}:{c['target_id']}:{c['change_type']}:{c.get('_rev', 1)}"
                    for c in diff_candidates[:5]
                )
            )
            run_key = "dream_" + hashlib.sha256(fp_src.encode("utf-8")).hexdigest()[:16]
            emitted_diffs = self.record_dream_diff_batch(
                dream_run_key=run_key,
                changes=diff_candidates,
                max_items=5,
                created_at_ms=now,
            )

        written: list[str] = []
        new_state = {
            "last_consolidated_at_ms": now,
            "curator_agent": curator_agent or "agent",
            "summary": (summary or "").strip()[:500],
            "run_count": int(prev.get("run_count") or 0) + 1,
            "last_deleted_memories": len(deleted_memories),
            "last_retracted_decisions": len(retracted_decisions),
            "last_decayed_memories": len(decayed_memories),
            "last_emitted_diffs": len(emitted_diffs),
        }

        def publish() -> None:
            written.extend(self.sync_markdown_memory_layer())
            self._save_consolidation_state(new_state)

        self._after_commit(publish)
        status = self.get_dream_status(agent=not allow_local_only)
        return {
            "ok": True,
            "deleted_memories": deleted_memories,
            "retracted_decisions": retracted_decisions,
            "expired_memories": [d["id"] for d in ttl_expired_memories],
            "decayed_memories": [d["id"] for d in decayed_memories],
            "dream_diffs": emitted_diffs,
            "skipped": skipped,
            "markdown_synced": written,
            "dream_status": status,
        }

    # ------------------------------------------------------------------
    # Scheduled AutoDream Run Ledger & Low-Signal Episode Auto-Triage
    # ------------------------------------------------------------------
    def start_dream_run(
        self,
        *,
        run_key: str,
        trigger: str = "manual",
        runner_kind: str = "manual",
        window_start_ms: int | None = None,
        window_end_ms: int | None = None,
    ) -> dict[str, Any]:
        run_id = new_ulid("drun_")
        ts = now_ms()
        with self._tx(True) as conn:
            conn.execute(
                """INSERT INTO dream_runs
                   (id, run_key, trigger, runner_kind, status, window_start_ms, window_end_ms, started_at)
                   VALUES (?, ?, ?, ?, 'running', ?, ?, ?)""",
                (run_id, run_key, trigger, runner_kind, window_start_ms, window_end_ms, ts),
            )
            row = conn.execute("SELECT * FROM dream_runs WHERE id = ?", (run_id,)).fetchone()
            return dict(row)

    def finish_dream_run(
        self,
        run_id: str,
        *,
        status: str,
        runner_kind: str | None = None,
        episodes_scanned: int = 0,
        episodes_triaged_noise: int = 0,
        episodes_curated: int = 0,
        memories_added: int = 0,
        decisions_added: int = 0,
        diffs_created: int = 0,
        annotations_consumed: int = 0,
        brief_path: str = "",
        log_path: str = "",
        summary: str = "",
        error_code: str = "",
        error_message: str = "",
        model_tier: str = "",
        model_used: str = "",
        plan_summary: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
        thinking_tokens: int = 0,
    ) -> dict[str, Any]:
        ts = now_ms()
        with self._tx(True) as conn:
            conn.execute(
                """UPDATE dream_runs
                   SET status = ?,
                       runner_kind = COALESCE(?, runner_kind),
                       episodes_scanned = ?,
                       episodes_triaged_noise = ?,
                       episodes_curated = ?,
                       memories_added = ?,
                       decisions_added = ?,
                       diffs_created = ?,
                       annotations_consumed = ?,
                       brief_path = ?,
                       log_path = ?,
                       summary = ?,
                       error_code = ?,
                       error_message = ?,
                       model_tier = ?,
                       model_used = ?,
                       plan_summary = ?,
                       input_tokens = ?,
                       output_tokens = ?,
                       thinking_tokens = ?,
                       finished_at = ?
                   WHERE id = ?""",
                (
                    status,
                    runner_kind,
                    int(episodes_scanned),
                    int(episodes_triaged_noise),
                    int(episodes_curated),
                    int(memories_added),
                    int(decisions_added),
                    int(diffs_created),
                    int(annotations_consumed),
                    str(brief_path or ""),
                    str(log_path or ""),
                    str(summary or "")[:1000],
                    str(error_code or "")[:80],
                    str(error_message or "")[:1000],
                    str(model_tier or "")[:40],
                    str(model_used or "")[:160],
                    str(plan_summary or "")[:400],
                    max(0, int(input_tokens or 0)),
                    max(0, int(output_tokens or 0)),
                    max(0, int(thinking_tokens or 0)),
                    ts,
                    run_id,
                ),
            )
            row = conn.execute("SELECT * FROM dream_runs WHERE id = ?", (run_id,)).fetchone()
            return dict(row) if row is not None else {"id": run_id, "status": status}

    def list_dream_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 100))
        with self._tx(False) as conn:
            rows = conn.execute(
                "SELECT * FROM dream_runs ORDER BY started_at DESC, id DESC LIMIT ?",
                (capped,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_latest_dream_run(self, *, status: str | None = None) -> dict[str, Any] | None:
        with self._tx(False) as conn:
            if status:
                row = conn.execute(
                    "SELECT * FROM dream_runs WHERE status = ? ORDER BY started_at DESC, id DESC LIMIT 1",
                    (status,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM dream_runs ORDER BY started_at DESC, id DESC LIMIT 1"
                ).fetchone()
            return dict(row) if row is not None else None

    def has_successful_dream_run(self, run_key: str) -> bool:
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT 1 FROM dream_runs WHERE run_key = ? AND status IN ('succeeded', 'skipped_empty') LIMIT 1",
                (run_key,),
            ).fetchone()
            return row is not None

    def mark_feed_annotations_applied(self, diff_ids: list[str]) -> int:
        ids = [str(x).strip() for x in diff_ids if str(x).strip()]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._tx(True) as conn:
            cur = conn.execute(
                f"UPDATE dream_diffs SET status = 'applied' WHERE status = 'annotated' AND id IN ({placeholders})",
                ids,
            )
            return int(cur.rowcount or 0)

    def triage_low_signal_episodes(
        self,
        *,
        min_age_minutes: int = 15,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = 500,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Deterministically triage pure low-signal ambient episodes into `skipped_low_signal`.

        Strictly conservative:
        - Never touches L0 `raw_events` (immutable source of truth remains searchable via FTS5).
        - Never touches episodes with ANY human-authored / high-signal source (ai_chat, notes.*,
          active speech, dev.*, vault, clipcontext, im.*, calendar, etc.).
        - Only triages settled episodes (older than `min_age_minutes`) composed exclusively of
          trivial window-focus switches or passive browser navigations without clipped content,
          or voice-only sessions entirely made up of ambient playback / silence.
        """
        now = now_ms()
        cutoff = now - max(1, int(min_age_minutes)) * 60_000
        high_signal_browser_kinds = {"page_clip", "highlight", "bookmark", "article_clip", "reading_note"}
        where = ["status = 'pending_curation'", "COALESCE(t_end, created_at) <= ?"]
        params: list[Any] = [cutoff]
        if since_ms is not None:
            where.append("COALESCE(t_end, created_at) >= ?")
            params.append(int(since_ms))
        if until_ms is not None:
            where.append("COALESCE(t_end, created_at) <= ?")
            params.append(int(until_ms))
        params.append(max(1, min(int(limit), 2000)))

        triaged_ids: list[str] = []
        with self._tx(False) as conn:
            ep_rows = conn.execute(
                f"""SELECT id, primary_source, t_start, t_end, revision, updated_at
                    FROM episodes
                    WHERE {' AND '.join(where)}
                    ORDER BY t_end DESC LIMIT ?""",
                params,
            ).fetchall()
            for ep in ep_rows:
                evs = conn.execute(
                    """SELECT r.source, r.kind, r.body_char_len, LENGTH(r.body_text) AS blen,
                              r.privacy_tier,
                              CASE WHEN r.source='voice' THEN r.body_text END AS body_text,
                              CASE WHEN r.source='voice' THEN r.body_blob_sha256 END AS body_blob_sha256,
                              CASE WHEN r.source='voice' THEN r.event_json END AS event_json
                       FROM episode_events ee
                       CROSS JOIN raw_events r ON r.id = ee.raw_id
                       WHERE ee.episode_id = ? AND r.deleted = 0""",
                    (ep["id"],),
                ).fetchall()
                if not evs:
                    triaged_ids.append(str(ep["id"]))
                    continue
                sources = {str(e["source"] or "") for e in evs}
                if sources == {"voice"}:
                    if all(
                        e["privacy_tier"] == "shareable"
                        and eligible_voice(e, purpose="review", blobs=self.blobs) is None
                        and eligible_voice(e, purpose="moment", blobs=self.blobs) is None
                        for e in evs
                    ):
                        triaged_ids.append(str(ep["id"]))
                    continue
                if not sources.issubset({"window", "browser"}):
                    continue
                has_substantive = False
                for e in evs:
                    src = str(e["source"] or "")
                    kind = str(e["kind"] or "")
                    clen = max(int(e["body_char_len"] or 0), int(e["blen"] or 0))
                    if src == "browser" and (kind in high_signal_browser_kinds or clen >= 220):
                        has_substantive = True
                        break
                    if src == "window" and clen >= 160:
                        has_substantive = True
                        break
                if not has_substantive:
                    triaged_ids.append(str(ep["id"]))

        if triaged_ids and not dry_run:
            # A collector may have added a substantive turn since the read.
            expected = {ep["id"]: (ep["revision"], ep["updated_at"]) for ep in ep_rows}
            applied = []
            with self._tx(True) as conn:
                for key in triaged_ids:
                    update = conn.execute(
                        """UPDATE episodes SET status='skipped_low_signal',updated_at=?,revision=revision+1
                           WHERE id=? AND status='pending_curation' AND revision=? AND updated_at=?""",
                        (now, key, *expected[key]),
                    )
                    if update.rowcount:
                        applied.append(key)
                if applied:
                    self._purge_semantic_vectors_for_episode_ids(conn, applied)
            triaged_ids = applied
        return {"triaged_count": len(triaged_ids), "triaged_ids": triaged_ids if dry_run else triaged_ids[:50]}

    def render_hot_memory_index(
        self,
        *,
        max_lines: int = MEMORY_INDEX_MAX_LINES,
        max_bytes: int = 12_000,
        agent: bool = True,
        include_dream_hint: bool = True,
        project: str | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Render a Prompt-Cache-stable, privacy-filtered Table of Contents for SessionStart hooks."""
        norm_project = self.project_resolver.resolve_scope(project)
        projects = self.list_projects(agent=agent)
        project_profiles = self.list_project_profiles(agent=agent)
        active_decisions = self.list_decisions(status="active", limit=35, agent=agent, for_index=True)
        memories = self.list_memories(limit=60, agent=agent, for_index=True)
        user_profile = self.get_user_profile(agent=agent)

        dream_notice = ""
        if include_dream_hint:
            ds = self.get_dream_status(agent=agent)
            if ds.get("due"):
                dream_notice = (
                    "AutoDream consolidation is due — when convenient or when the user asks to tidy memory, "
                    "run `consolidate_memory(action='status')`."
                )

        return _render_hot_memory_index(
            projects=projects,
            project_profiles=project_profiles,
            active_decisions=active_decisions,
            memories=memories,
            user_profile=user_profile,
            dream_notice=dream_notice,
            project=norm_project,
            max_lines=max_lines,
            max_bytes=max_bytes,
            max_tokens=max_tokens,
        )

    _GENERIC_HOST_LABELS = frozenset(
        {
            "www",
            "com",
            "org",
            "net",
            "cn",
            "io",
            "ai",
            "dev",
            "app",
            "co",
            "gov",
            "edu",
            "top",
            "tv",
            "fm",
            "me",
            "cc",
            "m",
            "mobile",
            "web",
            "news",
            "blog",
            "docs",
            "home",
            "api",
        }
    )

    @staticmethod
    def _complementary_excerpts(
        rows: list[dict[str, Any]], units: list[tuple[str, str, str | tuple[str, ...]]],
        protected: set[str],
    ) -> list[dict[str, Any]]:
        """Preserve the best match. Use two remaining short-pack slots for distinct terms.

        Score the actual visible excerpt. Do not reward long bodies merely
        because an unreturned paragraph happens to contain another term.
        """
        terms = {term for kind, term, _ in units
                 if (kind == "en" and len(term) >= 3) or (kind == "zh" and len(term) >= 2)}
        if len(rows) < 3 or len(terms) < 3:
            return rows
        ranked = rows.copy()
        spans = []
        for row in ranked:
            visible = normalize_text(str(row.get("snippet") or row.get("body_text") or "")[:320])
            spans.append({term for term in terms if term in visible})
        covered = spans[0].copy()
        for slot in (1, 2):
            # Do not cross a conjunctive hit or a linked speech continuation.
            best = slot
            for idx in range(slot, min(12, len(ranked))):
                if ranked[idx].get("id") in protected:
                    break
                if (len(spans[idx]) >= max(2, len(spans[slot]))
                        and len(spans[idx] - covered) > len(spans[best] - covered)):
                    best = idx
            if best != slot:
                ranked.insert(slot, ranked.pop(best))
                spans.insert(slot, spans.pop(best))
            covered.update(spans[slot])
        return ranked

    @classmethod
    def _apply_mmr_unit_coverage_pack(
        cls,
        rows: list[dict[str, Any]],
        *,
        units: list[tuple[str, str, str | tuple[str, ...]]],
        score_by_id: dict[str, tuple[dict[str, Any], float, float, float, bool]],
        protected: set[str],
        voice_window_ids: set[str],
        low_signal_raw_ids: set[str],
        window: int = 6,
        protected_prefix: int = 2,
        min_salience_ratio: float = 0.50,
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Submodular query-unit coverage (MMR) over visible `(title + snippet)` for pack raw hits.

        Never displaces rank `#0` or `#1`, never crosses conjunctive AND hits or voice-window
        anchors, and promotes candidates into slots `#2+` when they contribute `>= 1.0` weight
        of uncovered visible query units with competitive salience.
        """
        protect_n = max(2, int(protected_prefix))
        if len(rows) <= protect_n or len(units) < 3:
            return list(rows), set()

        vis_weights: dict[str, dict[int, float]] = {}
        for row in rows:
            rid = str(row.get("id") or "")
            _, _, _, _, uw = cls._score_and_matched_units(
                units,
                title=str(row.get("title") or ""),
                body=str(row.get("snippet") or row.get("body_text") or "")[:360],
            )
            if uw:
                vis_weights[rid] = uw

        pool = list(rows)
        selected: list[dict[str, Any]] = []
        src_counts: Counter[str] = Counter()
        covered: dict[int, float] = {}
        promoted_ids: set[str] = set()
        eff_win = min(len(pool), max(protect_n + 2, int(window)))

        def _gain(rid: str) -> float:
            uw = vis_weights.get(rid)
            if not uw:
                return 0.0
            return sum(max(0.0, w - covered.get(ui, 0.0)) for ui, w in uw.items())

        def _record(row_obj: dict[str, Any]) -> None:
            rid = str(row_obj.get("id") or "")
            src_counts[str(row_obj.get("source") or "").casefold()] += 1
            for ui, w in (vis_weights.get(rid) or {}).items():
                if w > covered.get(ui, 0.0):
                    covered[ui] = w

        while pool and len(selected) < eff_win:
            head = pool[0]
            head_id = str(head.get("id") or "")
            head_src = str(head.get("source") or "").casefold()
            head_meta = score_by_id.get(head_id)
            head_in_and = bool(head_meta[4]) if head_meta else (head_id in protected)
            head_sal = float(head_meta[1]) if head_meta else 0.0
            head_low = (head_id in low_signal_raw_ids) or is_low_signal_browser_record(head)
            if (
                len(selected) >= protect_n
                and not head_low
                and not head_in_and
                and head_id not in voice_window_ids
                and head_sal > 0.0
            ):
                head_gain = _gain(head_id)
                head_overrep = src_counts[head_src] >= 2
                min_sal = max(1.5, head_sal * min_salience_ratio)
                best_idx: int | None = None
                best_key = (round(head_gain, 3), 0, round(head_sal, 3), 0)
                for idx in range(1, min(len(pool), 12)):
                    cand = pool[idx]
                    cand_id = str(cand.get("id") or "")
                    if cand_id in protected or cand_id in voice_window_ids:
                        break
                    if (cand_id in low_signal_raw_ids) or is_low_signal_browser_record(cand):
                        continue
                    cand_meta = score_by_id.get(cand_id)
                    cand_sal = float(cand_meta[1]) if cand_meta else 0.0
                    if cand_sal + 1e-9 < min_sal:
                        continue
                    cand_gain = _gain(cand_id)
                    if cand_gain < 1.0 - 1e-6:
                        continue
                    cand_src = str(cand.get("source") or "").casefold()
                    is_fresh_src = 1 if (head_overrep and cand_src != head_src and src_counts[cand_src] == 0) else 0
                    strictly_more_gain = cand_gain > head_gain + 1e-6
                    tied_gain_better = (
                        abs(cand_gain - head_gain) <= 1e-6
                        and (
                            (is_fresh_src and cand_sal + 1e-9 >= head_sal * 0.80)
                            or cand_sal > head_sal + 0.25
                        )
                    )
                    if not (strictly_more_gain or tied_gain_better):
                        continue
                    cand_key = (round(cand_gain, 3), is_fresh_src, round(cand_sal, 3), -idx)
                    if cand_key > best_key:
                        best_key = cand_key
                        best_idx = idx
                if best_idx is not None:
                    picked = pool.pop(best_idx)
                    pid = str(picked.get("id") or "")
                    selected.append(picked)
                    promoted_ids.add(pid)
                    _record(picked)
                    continue
            picked = pool.pop(0)
            selected.append(picked)
            _record(picked)
        selected.extend(pool)
        return selected, promoted_ids

    @staticmethod
    def _diversify_pack_raw_by_source(
        rows: list[dict[str, Any]],
        *,
        score_by_id: dict[str, tuple[dict[str, Any], float, float, float, bool]],
        voice_window_ids: set[str],
        low_signal_raw_ids: set[str],
        window: int = 4,
        max_per_source: int = 2,
        min_salience_ratio: float = 0.80,
        protected_prefix: int = 2,
        protected_ids: set[str] | None = None,
        max_promotions_per_source: int = 1,
        max_total_promotions: int = 1,
    ) -> list[dict[str, Any]]:
        """Apply conservative per-source diversity to slots `#2+` of `get_context_pack`.

        Never displaces rank `#0` or `#1` (or voice-window anchors / MMR unique-coverage winners)
        with a lower-salience secondary source, and caps total diversity swaps inside the top
        window to `max_total_promotions` (default `1`) so two lower-salience secondary docs cannot
        jointly evict a primary-source rank `#2` winner.
        """
        protect_n = max(2, int(protected_prefix))
        if len(rows) <= max(max_per_source, protect_n):
            return rows
        pool = list(rows)
        selected: list[dict[str, Any]] = []
        src_counts: Counter[str] = Counter()
        promoted_by_src: Counter[str] = Counter()
        total_promotions = 0
        prot_set = protected_ids or set()
        while pool and len(selected) < window:
            head = pool[0]
            head_id = str(head.get("id") or "")
            head_src = str(head.get("source") or "").casefold()
            head_meta = score_by_id.get(head_id)
            head_in_and = bool(head_meta[4]) if head_meta else False
            head_low = (head_id in low_signal_raw_ids) or is_low_signal_browser_record(head)
            if (
                len(selected) >= protect_n
                and total_promotions < max_total_promotions
                and not head_low
                and head_id not in voice_window_ids
                and head_id not in prot_set
                and src_counts[head_src] >= max_per_source
            ):
                ref_matched = float(head_meta[1]) if head_meta else 0.0
                ref_cov = float(head_meta[2]) if head_meta else 0.0
                ref_sem = float(head_meta[3]) if head_meta else 0.0
                chosen_idx: int | None = None
                for idx in range(1, len(pool)):
                    cand = pool[idx]
                    cand_id = str(cand.get("id") or "")
                    cand_src = str(cand.get("source") or "").casefold()
                    if src_counts[cand_src] >= max_per_source:
                        continue
                    if promoted_by_src[cand_src] >= max_promotions_per_source:
                        continue
                    if (cand_id in low_signal_raw_ids) or is_low_signal_browser_record(cand):
                        continue
                    cand_meta = score_by_id.get(cand_id)
                    cand_in_and = bool(cand_meta[4]) if cand_meta else False
                    if head_in_and and not cand_in_and:
                        continue
                    cand_matched = float(cand_meta[1]) if cand_meta else 0.0
                    cand_cov = float(cand_meta[2]) if cand_meta else 0.0
                    cand_sem = float(cand_meta[3]) if cand_meta else 0.0
                    salience_ok = (
                        ref_matched > 0.0
                        and cand_matched + 1e-9 >= ref_matched * min_salience_ratio
                    ) or (
                        ref_matched <= 0.0
                        and ref_cov > 0.0
                        and cand_cov + 1e-9 >= ref_cov * min_salience_ratio
                    )
                    sem_ok = (
                        cand_sem >= 0.42
                        and cand_sem + 1e-9 >= ref_sem * min_salience_ratio
                        and (ref_matched <= 0.0 or cand_sem >= 0.55)
                    )
                    competitive = (
                        (cand_in_and and not head_in_and)
                        or salience_ok
                        or sem_ok
                    )
                    if competitive:
                        chosen_idx = idx
                        break
                if chosen_idx is not None:
                    picked = pool.pop(chosen_idx)
                    picked_src = str(picked.get("source") or "").casefold()
                    selected.append(picked)
                    src_counts[picked_src] += 1
                    promoted_by_src[picked_src] += 1
                    total_promotions += 1
                    continue
            picked = pool.pop(0)
            selected.append(picked)
            src_counts[head_src] += 1
        selected.extend(pool)
        return selected

    @classmethod
    def _filter_raw_evidence_for_pack(
        cls,
        raw_snippets: list[dict[str, Any]],
        *,
        query: str,
        project: str | None = None,
        and_raw_ids: set[str] | None = None,
        sem_raw_scores: dict[str, float] | None = None,
        low_signal_raw_ids: set[str] | None = None,
        tool_trace_raw_ids: set[str] | None = None,
        voice_window_ids: set[str] | None = None,
        full_text_by_id: dict[str, str] | None = None,
        blob_sha_by_id: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Gate `get_context_pack` raw_evidence to block feed-homepage noise, tool traces, and weak OR tails."""
        if not raw_snippets or not query or not query.strip():
            return raw_snippets
        raw_snippets = cls._deduplicate_raw_candidates(
            raw_snippets,
            blob_sha_by_id=blob_sha_by_id,
            use_snippet_prefix=True,
            demote_soft_dupes=True,
            protected_ids=(and_raw_ids or set()) | (voice_window_ids or set()),
        )
        targets_tool = query_targets_tool_trace(query)
        tool_ids = tool_trace_raw_ids or set()
        full_map = full_text_by_id or {}

        def _is_mech_tool(rec: dict[str, Any]) -> bool:
            rid_val = str(rec.get("id") or "")
            if rid_val in tool_ids or is_mechanical_ai_tool_record(rec):
                return True
            full_txt = full_map.get(rid_val)
            if (
                full_txt is not None
                and str(rec.get("source") or "").strip().casefold() == "ai_chat"
            ):
                return is_mechanical_ai_tool_record(
                    {
                        "source": rec.get("source"),
                        "kind": rec.get("kind"),
                        "curation_tier": rec.get("curation_tier"),
                        "body_text": full_txt,
                    }
                )
            return False

        units = extract_salient_query_units(query, project=project)
        if not units:
            if not targets_tool:
                non_tool_raw = [r for r in raw_snippets if not _is_mech_tool(r)]
                if non_tool_raw:
                    return non_tool_raw
                tool_only_raw = [r for r in raw_snippets if _is_mech_tool(r)]
                return tool_only_raw[:1]
            return raw_snippets

        q_norm = normalize_text(query)
        and_set = and_raw_ids or set()
        sem_map = sem_raw_scores or {}
        low_sig_ids = low_signal_raw_ids or set()

        scored_non_tool: list[tuple[dict[str, Any], float, float, float, bool]] = []
        scored_tool: list[tuple[dict[str, Any], float, float, float, bool]] = []
        for r in raw_snippets:
            rid = str(r.get("id") or "")
            source = str(r.get("source") or "").casefold()
            title = str(r.get("title") or "")
            body = full_map.get(rid)
            if body is None:
                body = str(r.get("body_text") or r.get("snippet") or "")
            elif len(body) > 3200:
                snip_off = int(r.get("offset") or 0)
                win_start = max(0, snip_off - 800)
                win_end = snip_off + 2000
                body = (
                    f"{body[: min(600, win_start)]}\n{body[win_start:win_end]}"
                    if win_start > 0
                    else body[:win_end]
                )
            matched_score, total_weight, coverage, exact_hits = score_query_salience(
                units, title=title, body=body
            )
            sem_score = float(sem_map.get(rid, 0.0))
            in_and = rid in and_set or (source == "voice" and rid in (voice_window_ids or ()))
            is_tool = _is_mech_tool(r)
            is_low_sig = (
                False
                if (is_tool and targets_tool)
                else (
                    (rid in low_sig_ids and not is_tool)
                    or is_low_signal_browser_record(r)
                )
            )

            if is_low_sig:
                url_for_host = str(r.get("locator") or "").strip()
                if not url_for_host and body:
                    last_line = body.splitlines()[-1].strip()
                    if last_line.lower().startswith(("http://", "https://")):
                        url_for_host = last_line
                host = extract_url_host(url_for_host)
                explicit_host = bool(
                    host
                    and (
                        host in q_norm
                        or any(
                            len(lbl) >= 3
                            and lbl not in cls._GENERIC_HOST_LABELS
                            and lbl in q_norm
                            for lbl in host.split(".")
                        )
                    )
                )
                if not explicit_host and not (matched_score >= 2.0 and coverage >= 0.60):
                    continue
                scored_non_tool.append((r, matched_score, coverage, sem_score, in_and))
                continue

            if not in_and:
                if is_tool and targets_tool:
                    # Bilingual tool-intent queries (e.g. Chinese "终端执行了什么命令 <target>"
                    # against English "[tool_call: exec] ...") only match the target entity token.
                    keep = matched_score >= 1.0 or sem_score >= 0.35
                elif total_weight <= 1.5:
                    keep = matched_score >= 0.5 or sem_score >= 0.35
                elif total_weight <= 2.5:
                    if source == "browser":
                        keep = matched_score >= 1.5 or sem_score >= 0.45
                    else:
                        keep = matched_score >= 1.0 or sem_score >= 0.36
                else:
                    if sem_score >= 0.42:
                        keep = True
                    elif source == "browser":
                        keep = matched_score >= 2.0 and coverage >= 0.30
                    else:
                        keep = matched_score >= 1.5 and (coverage >= 0.22 or exact_hits >= 2)
                if not keep:
                    continue

            if is_tool and not targets_tool:
                scored_tool.append((r, matched_score, coverage, sem_score, in_and))
            else:
                scored_non_tool.append((r, matched_score, coverage, sem_score, in_and))

        if scored_non_tool:
            scored = scored_non_tool
        elif scored_tool:
            scored = scored_tool[:1]
        else:
            return []

        best_cov = max(item[2] for item in scored)
        best_matched = max(item[1] for item in scored)
        if best_cov >= 0.55 and best_matched >= 2.5:
            cov_floor = max(0.28, 0.42 * best_cov)
            scored = [
                item
                for item in scored
                if item[4]
                or item[3] >= 0.42
                or item[1] >= 2.5
                or item[2] >= cov_floor
            ]
        from .semantic import query_targets_assistant

        voice_ids = voice_window_ids or set()
        if query_targets_assistant(query):
            asst_cov_floor = max(0.35, 0.65 * best_cov)
            asst_match_floor = max(1.5, 0.70 * best_matched)
            promoted_asst: list[tuple[dict[str, Any], float, float, float, bool]] = []
            others: list[tuple[dict[str, Any], float, float, float, bool]] = []
            for item in scored:
                rec = item[0]
                rid = str(rec.get("id") or "")
                is_asst = str(rec.get("actor") or "").casefold() == "assistant"
                if (
                    is_asst
                    and rid not in voice_ids
                    and (item[4] or item[2] >= asst_cov_floor or item[1] >= asst_match_floor)
                ):
                    promoted_asst.append(item)
                else:
                    others.append(item)
            if promoted_asst:
                voice_front = [it for it in others if str(it[0].get("id") or "") in voice_ids]
                rest_others = [it for it in others if str(it[0].get("id") or "") not in voice_ids]
                scored = voice_front + promoted_asst + rest_others

        score_by_id = {str(item[0].get("id") or ""): item for item in scored}
        protected = {str(item[0].get("id") or "") for item in scored if item[4]}
        ranked, mmr_promoted = cls._apply_mmr_unit_coverage_pack(
            [item[0] for item in scored],
            units=units,
            score_by_id=score_by_id,
            protected=protected,
            voice_window_ids=voice_ids,
            low_signal_raw_ids=low_sig_ids,
            window=6,
            protected_prefix=2,
        )
        return cls._diversify_pack_raw_by_source(
            ranked,
            score_by_id=score_by_id,
            voice_window_ids=voice_ids,
            low_signal_raw_ids=low_sig_ids,
            window=4,
            max_per_source=2,
            protected_ids=mmr_promoted,
        )

    @staticmethod
    def _adjacent_chat_followup_sql(*, at_ms: int, has_project: bool = False) -> str:
        """Index-backed per-target SQL for immediate `+1` `ai_chat` follow-ups via `idx_raw_episode_time`."""
        proj_clause = "AND +project = ? " if has_project else ""
        return (
            "SELECT id, episode_id, source, kind, curation_tier, project, actor, t_start, "
            "title, body_text, body_blob_sha256, event_json "
            "FROM raw_events "
            "WHERE episode_id = ? "
            "AND t_start >= ? AND t_start <= ? "
            "AND +deleted = 0 "
            "AND +source = 'ai_chat' "
            f"{proj_clause}"
            f"AND {raw_scope_sql(at_ms=at_ms)} "
            f"AND NOT {mechanical_ai_tool_sql()} "
            "ORDER BY t_start ASC "
            "LIMIT 24"
        )

    # ------------------------------------------------------------------
    # L4 High-Level Agent Consumption Queries & Context Pack
    # ------------------------------------------------------------------
    def get_context_pack(
        self,
        *,
        query: str | None = None,
        project: str | None = None,
        minutes: int = 240,
        max_tokens: int = 2500,
        agent: bool = True,
        record_usage: bool = True,
        workbench_base_url: str = "http://127.0.0.1:8741",
        _debug_out: dict[str, Any] | None = None,
        _search_limit: int = 10,
    ) -> dict[str, Any]:
        """Build a token-budgeted, progressive-disclosure Memory Context Pack for an Agent.

        Prioritizes:
          1. Active Project Decisions (bi-temporal truth, never stale)
          2. Relevant Durable Memories & User Preferences
          3. Recent / Relevant Episodes (cross-channel work units)
          4. Verbatim Raw Evidence Excerpts (only if query matched)
        Also emits clickable deep-link URLs into Context Workbench so the Agent can open
        a focused web inspection view directly from conversation.
        """
        from .agent_catalog import is_vault_lookup, receipt_catalog

        base = workbench_base_url.rstrip("/")
        normalized_project = self.project_resolver.resolve_scope(project)
        if agent and is_vault_lookup(query):
            with self._tx(False) as conn:
                return receipt_catalog(
                    conn, query=query or "", project=normalized_project, max_tokens=max_tokens
                )

        active_decisions: list[dict[str, Any]] = []
        memories: list[dict[str, Any]] = []
        episodes: list[dict[str, Any]] = []
        raw_snippets: list[dict[str, Any]] = []

        searched_dec_ids: set[str] = set()
        searched_mem_ids: set[str] = set()
        searched_ep_ids: set[str] = set()
        if query and query.strip():
            eff_limit = max(10, int(_search_limit or 10))
            searched, search_meta = self._search_context_impl(
                query.strip(),
                project=normalized_project,
                limit=eff_limit,
                agent=agent,
                max_tokens=max(max_tokens * 2, 4000),
            )
            if _debug_out is not None:
                _debug_out["decisions"] = list(searched.get("decisions") or [])
                _debug_out["raw_matches"] = list(
                    searched.get("raw_matches") or searched.get("raw") or []
                )[: max(1, int(_search_limit or 10))]
            active_decisions = [d for d in searched["decisions"] if d.get("status") == "active"]
            searched_dec_ids = {d["id"] for d in active_decisions}
            episodes = searched["episodes"]
            searched_ep_ids = {e["id"] for e in episodes}
            memories = searched["memories"]
            searched_mem_ids = {m["id"] for m in memories}
            # search_context budgets a standalone JSON response. A context pack
            # projects much shorter excerpts and applies its own privacy, salience
            # and Markdown budget. Do not discard candidates in the first pass.
            raw_snippets = list(search_meta.get("pack_candidates") or searched.get("raw_matches") or [])
            # Progressive disclosure: suppress raw evidence that exclusively backs superseded
            # decisions OR is already distilled by an active decision returned for this query
            # (the Agent can still drill down via `evidence_ids` + `read_raw_body`).
            if raw_snippets:
                covered_by_active = {
                    eid for d in active_decisions for eid in (d.get("evidence_ids") or [])
                }
                covered_by_memories = {
                    eid for m in memories for eid in (m.get("evidence_ids") or [])
                }
                if covered_by_active or covered_by_memories:
                    raw_snippets = [
                        r
                        for r in raw_snippets
                        if r.get("id") not in covered_by_active
                        and not (
                            r.get("source") in {"notes.manual", "agent.memory"}
                            and r.get("id") in covered_by_memories
                        )
                    ]
            if raw_snippets:
                with self._tx(False) as conn:
                    cand_ids = [r["id"] for r in raw_snippets if r.get("id")]
                    if cand_ids:
                        ph = ",".join("?" for _ in cand_ids)
                        sup_only = {
                            row[0]
                            for row in conn.execute(
                                f"""SELECT de.raw_id
                                    FROM decision_evidence de
                                    JOIN decisions d ON d.id = de.decision_id
                                    WHERE de.raw_id IN ({ph})
                                    GROUP BY de.raw_id
                                    HAVING SUM(CASE WHEN d.status = 'active' THEN 1 ELSE 0 END) = 0
                                       AND SUM(CASE WHEN d.status = 'superseded' THEN 1 ELSE 0 END) > 0""",
                                cand_ids,
                            ).fetchall()
                        }
                        if sup_only:
                            raw_snippets = [r for r in raw_snippets if r.get("id") not in sup_only]
            if raw_snippets:
                raw_snippets = self._filter_raw_evidence_for_pack(
                    raw_snippets,
                    query=query.strip(),
                    project=normalized_project,
                    and_raw_ids=search_meta.get("and_raw_ids"),
                    sem_raw_scores=search_meta.get("sem_raw_scores"),
                    low_signal_raw_ids=search_meta.get("low_signal_raw_ids"),
                    tool_trace_raw_ids=search_meta.get("tool_trace_raw_ids"),
                    voice_window_ids=search_meta.get("voice_window_ids"),
                    full_text_by_id=search_meta.get("full_text_by_id"),
                    blob_sha_by_id=search_meta.get("blob_sha_by_id"),
                )
        elif _debug_out is not None:
            _debug_out["decisions"] = []
            _debug_out["raw_matches"] = []

        if normalized_project:
            # Project candidates are not yet an Agent read. Only the final
            # context pack knows which items survived the token budget.
            state = self.get_project_state(
                normalized_project, include_history=False, agent=agent, record_usage=False
            )
            seen_d = {d["id"] for d in active_decisions}
            for d in state["active_decisions"]:
                if d["id"] not in seen_d:
                    active_decisions.append(d)
                    seen_d.add(d["id"])
            seen_m = {m["id"] for m in memories}
            for m in state["memories"]:
                if m["id"] not in seen_m:
                    memories.append(m)
                    seen_m.add(m["id"])
            seen_e = {e["id"] for e in episodes}
            for e in state["recent_episodes"]:
                if e["id"] not in seen_e:
                    episodes.append(e)
                    seen_e.add(e["id"])

        # Always include global manual/preference/procedural memories (strictly project-isolated:
        # NEVER bleed Project B's memories into Project A!)
        global_mems = self.list_memories(limit=15, agent=agent)
        seen_m = {m["id"] for m in memories}
        has_q = bool(query and query.strip())
        global_auto_kinds = {"preference", "workflow", "procedure", "manual", "commitment"}
        for m in global_mems:
            is_truly_global = m.get("project") is None and m.get("scope") != "project"
            if m["id"] not in seen_m and is_truly_global:
                if has_q and not m.get("procedural") and m.get("kind") not in global_auto_kinds:
                    continue
                memories.append(m)
                seen_m.add(m["id"])

        if not episodes and not normalized_project:
            recent = self.what_was_i_doing(minutes=minutes, agent=agent, max_tokens=max_tokens // 2)
            episodes = recent["episodes"]

        # Suppress redundant `notes.manual` supporting episodes whose backing events are already
        # represented by active memories/decisions in this pack (prevents 3x manual-memory echoes).
        if episodes and (memories or active_decisions):
            covered_manual_ev = {
                eid for m in memories for eid in (m.get("evidence_ids") or [])
            } | {
                eid for d in active_decisions for eid in (d.get("evidence_ids") or [])
            }
            if covered_manual_ev:
                episodes = [
                    ep
                    for ep in episodes
                    if not (
                        ep.get("primary_source") in {"notes.manual", "agent.memory"}
                        and any(eid in covered_manual_ev for eid in (ep.get("event_ids") or []))
                    )
                ]

        # Load User Static/Dynamic Profile + Project Profile for Prompt-Cache-friendly Stable Prefix
        user_profile = self.get_user_profile("self", agent=agent)
        project_profiles_out: list[dict[str, Any]] = []
        if normalized_project:
            prof = state["profile"]
            if prof:
                project_profiles_out.append(prof)
        elif query and query.strip():
            q_low = query.strip().casefold()
            for prof in self.list_project_profiles(agent=agent):
                hay = " ".join(
                    [
                        prof["project"],
                        prof["display_name"],
                        *prof.get("domains", []),
                    ]
                ).casefold()
                if any(
                    tok and tok in q_low
                    for tok in (prof["project"].casefold(), prof["display_name"].casefold())
                ) or (q_low in hay and len(q_low) >= 3):
                    project_profiles_out.append(prof)

        from .semantic import query_targets_assistant

        asks_assistant = bool(has_q and query_targets_assistant(query or ""))
        has_query_raw = bool(has_q and raw_snippets)
        budget = max(64, min(max_tokens, 16_000))

        # Keep deterministic ordering when there is no query (or for unmatched items within a
        # project scope) so Prompt-Cache prefixes remain stable, while prioritizing query-matched
        # decisions/memories and capping unmatched project boilerplate when `has_q` is True.
        if not has_q:
            stable_decisions_src = sorted(
                active_decisions,
                key=lambda d: (str(d.get("project") or ""), str(d.get("topic") or ""), str(d["id"])),
            )[:12]
            stable_memories_src = sorted(
                memories,
                key=lambda m: (
                    0 if m.get("procedural") else 1,
                    0 if normalized_project and m.get("project") == normalized_project else 1,
                    str(m.get("project") or ""),
                    str(m.get("kind") or ""),
                    str(m["id"]),
                ),
            )[:12]
        elif normalized_project:
            matched_decs = [d for d in active_decisions if d["id"] in searched_dec_ids]
            unmatched_decs = sorted(
                [d for d in active_decisions if d["id"] not in searched_dec_ids],
                key=lambda d: (str(d.get("project") or ""), str(d.get("topic") or ""), str(d["id"])),
            )
            if has_query_raw:
                unmatched_dec_cap = (
                    1 if (asks_assistant and budget <= 1600) else (2 if budget <= 1600 else 4)
                )
            else:
                unmatched_dec_cap = 12
            stable_decisions_src = (matched_decs + unmatched_decs[:unmatched_dec_cap])[:12]

            proc_mems = sorted(
                [m for m in memories if m.get("procedural")],
                key=lambda m: (
                    0 if m.get("project") == normalized_project else 1,
                    str(m.get("project") or ""),
                    str(m.get("kind") or ""),
                    str(m["id"]),
                ),
            )
            matched_mems = [
                m for m in memories if not m.get("procedural") and m["id"] in searched_mem_ids
            ]
            unmatched_mems = sorted(
                [m for m in memories if not m.get("procedural") and m["id"] not in searched_mem_ids],
                key=lambda m: (
                    0 if m.get("project") == normalized_project else 1,
                    str(m.get("project") or ""),
                    str(m.get("kind") or ""),
                    str(m["id"]),
                ),
            )
            if has_query_raw:
                unmatched_mem_cap = (
                    1 if (asks_assistant and budget <= 1600) else (2 if budget <= 1600 else 4)
                )
            else:
                unmatched_mem_cap = 12
            stable_memories_src = (proc_mems + matched_mems + unmatched_mems[:unmatched_mem_cap])[:12]

            if has_query_raw:
                matched_eps = [e for e in episodes if e["id"] in searched_ep_ids]
                unmatched_eps = [e for e in episodes if e["id"] not in searched_ep_ids]
                unmatched_ep_cap = (
                    0 if (asks_assistant and budget <= 1600) else (1 if budget <= 1600 else 3)
                )
                episodes = (matched_eps + unmatched_eps[:unmatched_ep_cap])[:8]
        else:
            stable_decisions_src = list(active_decisions[:12])
            if has_query_raw and budget <= 1600:
                proc_mems = [m for m in memories if m.get("procedural")]
                matched_mems = [
                    m for m in memories if not m.get("procedural") and m["id"] in searched_mem_ids
                ]
                unmatched_mems = [
                    m for m in memories if not m.get("procedural") and m["id"] not in searched_mem_ids
                ]
                stable_memories_src = (proc_mems + matched_mems + unmatched_mems[:2])[:12]
            else:
                stable_memories_src = list(memories[:12])

        omit_user_profile = bool(
            has_q
            and has_query_raw
            and normalized_project is None
            and budget <= 1400
            and not query_targets_user_profile(query)
        )
        user_profile, project_profiles_out, profile_lines = fit_profiles(
            user_profile,
            project_profiles_out,
            normalized_project,
            self.project_resolver,
            budget,
            omit_user_profile=omit_user_profile,
        )
        sections = ContextSections(normalized_project, profile_lines)
        used = sections.used
        pack_decisions, pack_memories, pack_episodes, pack_raw = [], [], [], []

        def _raw_snippet_density(r_obj: dict[str, Any]) -> float:
            txt = str(r_obj.get("snippet") or r_obj.get("body_text") or "")[:320]
            return _approx_tokens(txt) / max(1, len(txt)) if txt else 0.0

        cjk_raw_dense = bool(
            has_query_raw and any(_raw_snippet_density(r) >= 0.60 for r in raw_snippets[:2])
        )

        # Carve tier reserves proportionally from remaining budget *after* static profiles so
        # compact (1000-1200 token) calls with populated profiles never starve L3 Memories or
        # high-salience Raw Evidence (including dense CJK excerpts & project-scoped drill-downs).
        remaining = max(0, budget - used)
        if normalized_project:
            if has_query_raw:
                if asks_assistant:
                    raw_reserve = (
                        min(
                            int(remaining * 0.65),
                            max(420 if cjk_raw_dense else 360, int(remaining * (0.58 if cjk_raw_dense else 0.55))),
                        )
                        if len(raw_snippets) >= 2
                        else min(
                            int(remaining * (0.52 if cjk_raw_dense else 0.45)),
                            max(300 if cjk_raw_dense else 220, int(remaining * (0.42 if cjk_raw_dense else 0.35))),
                        )
                    )
                elif len(raw_snippets) >= 2 and remaining >= 400:
                    raw_reserve = min(
                        int(remaining * (0.60 if cjk_raw_dense else 0.55)),
                        max(340 if cjk_raw_dense else 280, int(remaining * (0.52 if cjk_raw_dense else 0.45))),
                    )
                else:
                    raw_reserve = min(
                        int(remaining * (0.48 if cjk_raw_dense else 0.40)),
                        max(240 if cjk_raw_dense else 180, int(remaining * (0.38 if cjk_raw_dense else 0.30))),
                    )
            else:
                raw_reserve = 0
            tier_budget = max(used, budget - raw_reserve) if raw_reserve else budget
            zone1_budget = tier_budget
            dec_budget = (
                max(used, min(zone1_budget, used + int((zone1_budget - used) * 0.50)))
                if memories
                else zone1_budget
            )
        else:
            if not has_query_raw:
                raw_reserve = 0
            elif omit_user_profile and len(raw_snippets) >= 3 and remaining >= 600:
                # Direct freed profile-diet tokens to `raw_evidence` so 1200-token targeted
                # queries fit 3-4 readable raw hits instead of refilling unmatched boilerplate.
                raw_reserve = min(int(remaining * 0.66), max(620, int(remaining * 0.60)))
            elif len(raw_snippets) >= 2 and remaining >= 420:
                raw_reserve = (
                    min(int(remaining * 0.60), max(380, int(remaining * 0.52)))
                    if cjk_raw_dense
                    else min(int(remaining * 0.50), max(240, int(remaining * 0.42)))
                )
            elif remaining >= 220:
                raw_reserve = (
                    min(int(remaining * 0.52), max(280, int(remaining * 0.44)))
                    if cjk_raw_dense
                    else min(300, max(150, int(remaining * 0.28)))
                )
            else:
                raw_reserve = min(150, int(remaining * 0.35))
            tier_budget = max(used, budget - raw_reserve) if raw_reserve else budget
            avail_tier = max(0, tier_budget - used)
            ep_reserve = (
                min(145, max(95, int(avail_tier * 0.24)))
                if (has_q and episodes and avail_tier >= 180)
                else 0
            )
            zone1_budget = max(used, tier_budget - ep_reserve)
            dec_budget = (
                max(used, min(zone1_budget, used + int((zone1_budget - used) * 0.36)))
                if (has_q and memories)
                else (
                    max(used, min(zone1_budget, used + int((zone1_budget - used) * 0.50)))
                    if (has_q and episodes)
                    else zone1_budget
                )
            )

        for d in stable_decisions_src:
            item = {
                "id": d["id"],
                "project": d["project"],
                "topic": d["topic"],
                "statement": d["statement"],
                "authority": d["authority"],
                "valid_at": d["valid_at"],
                "evidence_ids": d.get("evidence_ids", [])[:4],
                "workbench_url": f"{base}/#/projects/{d['project']}",
            }
            line = (
                f"- **[{item['project']}] {item['topic']}** (`{item['authority']}`): "
                f"{item['statement']} (`{item['id']}`)"
            )
            if sections.add(sections.DECISIONS, line, dec_budget if pack_decisions else tier_budget):
                pack_decisions.append(item)

        for m in stable_memories_src:
            item = {
                "id": m["id"],
                "kind": m["kind"],
                "origin": m["origin"],
                "project": m.get("project"),
                "scope": m.get("scope", "global"),
                "procedural": bool(m.get("procedural")),
                "title": m["title"],
                "body": m["body"][:360],
                "evidence_ids": m.get("evidence_ids", [])[:3],
            }
            scope = item["project"] or "global"
            label = "procedural:" if item["procedural"] else ""
            line = f"- **[{label}{item['kind']} · {scope}] {item['title']}**: {item['body']} (`{item['id']}`)"
            section = sections.PROCEDURAL if item["procedural"] else sections.MEMORIES
            first_hit = has_q and m["id"] in searched_mem_ids and not pack_memories
            if sections.add(section, line, tier_budget if first_hit else zone1_budget):
                pack_memories.append(item)
            elif has_q and m["id"] in searched_mem_ids:
                # Preserve relevance order: avoid letting a shorter lower-ranked memory leapfrog Rank #1.
                break

        uncurated_ep_cap = (
            1
            if (has_query_raw and cjk_raw_dense and budget <= 1600)
            else (2 if (has_query_raw and budget <= 1600) else 8)
        )
        uncurated_ep_added = 0
        for ep in episodes[:8]:
            raw_summary = (ep.get("summary") or "").strip()
            is_uncurated_stub = not raw_summary
            if is_uncurated_stub and uncurated_ep_added >= uncurated_ep_cap:
                continue
            item = {
                "id": ep["id"],
                "title": ep["title"],
                "project": ep.get("project"),
                "status": ep.get("status", "pending_curation"),
                "primary_source": ep.get("primary_source") or "mixed",
                "t_start": ep.get("t_start", 0),
                "t_end": ep.get("t_end", 0),
                "summary": raw_summary[:360],
                "evidence_count": (
                    int(ep["evidence_count"])
                    if ep.get("evidence_count") is not None
                    else int(ep.get("event_count", len(ep.get("event_ids") or [])))
                ),
                "workbench_url": f"{base}/#/episodes/{ep['id']}",
            }
            summary = item["summary"] or "(pending curation — call expand for raw events)"
            line = (
                f"- **{item['title']}** (`{item['id']}` · `{item['primary_source']}` · "
                f"`{item['status']}`): {summary}"
            )
            if sections.add(sections.EPISODES, line, tier_budget):
                pack_episodes.append(item)
                if is_uncurated_stub:
                    uncurated_ep_added += 1

        raw_cap = budget
        avail_raw_start = max(0, raw_cap - sections.used)
        full_text_by_id_meta = (
            search_meta.get("full_text_by_id") if has_q and raw_snippets else {}
        ) or {}
        unclip_medium_max_chars = 440

        def _fit_raw_line_to_budget(
            item_obj: dict[str, Any],
            *,
            voice_tag_s: str,
            sig_tag_s: str,
            target_tok: int,
            max_snippet_chars: int = 320,
            allow_dual_passage: bool = False,
            followup_suffix: str = "",
        ) -> str:
            cur_title = str(item_obj["title"])
            cur_snippet = str(item_obj["snippet"])
            cur_offset = int(item_obj["offset"])

            def _render_line(t: str, s: str, o: int) -> tuple[str, str]:
                ot = f" · offset={o}" if o else ""
                ln = (
                    f"- `{item_obj['id']}` ({item_obj['source']}{voice_tag_s}{sig_tag_s}{ot}): "
                    f"{t} — {s}"
                )
                ex = (
                    f"\n{ln}"
                    if sections.EVIDENCE in sections.sections
                    else f"\n\n{sections.EVIDENCE}\n{ln}"
                )
                return ln, ex

            cur_line, extra_txt = _render_line(cur_title, cur_snippet, cur_offset)
            if _approx_tokens(extra_txt) <= target_tok:
                return cur_line
            if len(cur_title) > 72:
                cur_title = cur_title[:71] + "…"
                cur_line, extra_txt = _render_line(cur_title, cur_snippet, cur_offset)
                if _approx_tokens(extra_txt) <= target_tok:
                    item_obj["title"] = cur_title
                    return cur_line

            full = full_text_by_id_meta.get(item_obj["id"])
            cur_off_tag = f" · offset={cur_offset}" if cur_offset else ""
            prefix_no_snip = (
                f"- `{item_obj['id']}` ({item_obj['source']}{voice_tag_s}{sig_tag_s}{cur_off_tag}): "
                f"{cur_title} — "
            )
            hdr_extra = (
                f"\n{prefix_no_snip}"
                if sections.EVIDENCE in sections.sections
                else f"\n\n{sections.EVIDENCE}\n{prefix_no_snip}"
            )
            off_reserve = 5 if (cur_offset == 0 and full and len(full) > max_snippet_chars) else 2
            snip_tok_budget = target_tok - _approx_tokens(hdr_extra) - off_reserve
            if snip_tok_budget >= 24 and cur_snippet:
                orig_offset = cur_offset
                orig_snip_len = len(cur_snippet)
                for _attempt in range(3):
                    tok_per_char = max(0.30, _approx_tokens(cur_snippet) / max(1, len(cur_snippet)))
                    chars = min(max_snippet_chars, max(64, int(snip_tok_budget / tok_per_char)))
                    if len(cur_snippet) <= chars:
                        break
                    if full:
                        # Pass chunk hint only when anchored at a deep offset (> 0); at offset 0,
                        # let `extract_query_centered_snippet` center globally on the best clause.
                        hint_off = orig_offset if orig_offset > 0 else None
                        hint_len = orig_snip_len if orig_offset > 0 else None
                        if followup_suffix and chars >= 140:
                            fup_text = followup_suffix[3:] if followup_suffix.startswith(" → ") else followup_suffix
                            target_base = min(220, int(chars * 0.78))
                            max_fup_body = min(160, max(48, chars - target_base - 3))
                            if len(fup_text) > max_fup_body and query and query.strip():
                                fup_snip, _ = extract_query_centered_snippet(
                                    fup_text,
                                    query,
                                    max_chars=max_fup_body,
                                )
                            else:
                                fup_snip = fup_text[:max_fup_body].rstrip()
                            eff_fup = f" → {fup_snip}" if fup_snip else ""
                            base_chars = max(96, chars - len(eff_fup))
                            base_snip, cur_offset = extract_query_centered_snippet(
                                full,
                                query or "",
                                chunk_offset=hint_off,
                                chunk_len=hint_len,
                                max_chars=base_chars,
                            )
                            cur_snippet = f"{base_snip}{eff_fup}"
                        elif allow_dual_passage and len(full) > 8000 and chars >= 220:
                            cur_snippet, cur_offset, _ = self._extract_dual_passage_snippet(
                                full,
                                query or "",
                                chunk_offset=hint_off,
                                chunk_len=hint_len,
                                max_chars=chars,
                            )
                        else:
                            cur_snippet, cur_offset = extract_query_centered_snippet(
                                full,
                                query or "",
                                chunk_offset=hint_off,
                                chunk_len=hint_len,
                                max_chars=chars,
                            )
                    else:
                        if query and query.strip():
                            cur_snippet, sub_off = extract_query_centered_snippet(
                                cur_snippet,
                                query,
                                max_chars=chars,
                            )
                            cur_offset = orig_offset + sub_off
                        else:
                            cur_snippet = cur_snippet[:chars]
                    cur_line, extra_txt = _render_line(cur_title, cur_snippet, cur_offset)
                    cur_tok = _approx_tokens(extra_txt)
                    if cur_tok <= target_tok:
                        break
                    overshoot = cur_tok - target_tok
                    snip_tok_budget = max(24, snip_tok_budget - overshoot - 2)
                    if len(cur_snippet) <= 64:
                        break
            item_obj["title"] = cur_title
            item_obj["snippet"] = cur_snippet
            item_obj["offset"] = cur_offset
            cur_line, _ = _render_line(cur_title, cur_snippet, cur_offset)
            return cur_line

        followup_by_raw_id: dict[str, str] = {}
        if has_q and raw_snippets and agent and budget >= 600:
            chat_targets = [
                r
                for r in raw_snippets[:4]
                if r.get("source") == "ai_chat" and r.get("episode_id") and r.get("id")
            ]
            if chat_targets:
                q_units_pack = extract_salient_query_units(query or "", project=normalized_project)
                top_raw_ids_f = {str(r["id"]) for r in raw_snippets[:6] if r.get("id")}
                now_f = _current_now_ms()
                has_proj_f = bool(normalized_project)
                followup_sql = self._adjacent_chat_followup_sql(at_ms=now_f, has_project=has_proj_f)
                self_actors = {"self", "owner", "user", "me"}
                with self._tx(False) as conn:
                    for r in chat_targets:
                        rid_t = str(r["id"])
                        t0 = int(r.get("t_start") or 0)
                        if t0 <= 0:
                            continue
                        f_params: tuple[Any, ...] = (
                            (str(r["episode_id"]), t0, t0 + 900_000, normalized_project)
                            if has_proj_f
                            else (str(r["episode_id"]), t0, t0 + 900_000)
                        )
                        ep_list = sorted(
                            conn.execute(followup_sql, f_params).fetchall(),
                            key=lambda tr: (int(tr["t_start"] or 0), str(tr["id"])),
                        )
                        cur_pos = next((i for i, tr in enumerate(ep_list) if str(tr["id"]) == rid_t), -1)
                        if cur_pos < 0:
                            continue
                        cur_row = ep_list[cur_pos]
                        cur_sess = str(event_context(cur_row["event_json"]).get("session_id") or "").strip()
                        cur_proj = str(cur_row["project"] or "").strip()
                        if cur_sess:
                            ep_list = [
                                tr
                                for tr in ep_list
                                if str(event_context(tr["event_json"]).get("session_id") or "").strip()
                                == cur_sess
                            ]
                        else:
                            ep_list = [
                                tr
                                for tr in ep_list
                                if not str(event_context(tr["event_json"]).get("session_id") or "").strip()
                            ]
                        pos = next((i for i, tr in enumerate(ep_list) if str(tr["id"]) == rid_t), -1)
                        if pos < 0 or pos + 1 >= len(ep_list):
                            continue
                        nxt = ep_list[pos + 1]
                        nxt_id = str(nxt["id"])
                        if nxt_id in top_raw_ids_f or nxt["body_blob_sha256"]:
                            continue
                        nxt_proj = str(nxt["project"] or "").strip()
                        if normalized_project and nxt_proj != normalized_project:
                            continue
                        if cur_proj and nxt_proj and cur_proj != nxt_proj:
                            continue
                        gap_ms = int(nxt["t_start"] or 0) - t0
                        if gap_ms < 0 or gap_ms > 900_000:
                            continue
                        cur_is_self = str(r.get("actor") or "").casefold() in self_actors
                        nxt_is_self = str(nxt["actor"] or "").casefold() in self_actors
                        if cur_is_self == nxt_is_self:
                            continue
                        try:
                            nxt_ev_obj = json.loads(nxt["event_json"] or "{}")
                        except (TypeError, ValueError):
                            nxt_ev_obj = {}
                        if not isinstance(nxt_ev_obj, dict):
                            nxt_ev_obj = {}
                        if is_mechanical_ai_tool_record(nxt) or is_mechanical_ai_tool_record(
                            {
                                **nxt_ev_obj,
                                "source": nxt["source"],
                                "kind": nxt["kind"],
                                "curation_tier": nxt["curation_tier"],
                                "body_text": nxt["body_text"],
                            }
                        ):
                            continue
                        nxt_body = str(nxt["body_text"] or "").strip()
                        if nxt_is_self:
                            nxt_reply = project_reply(nxt_body, nxt_ev_obj)
                            if nxt_reply is not None:
                                nxt_body = nxt_reply.authored.strip()
                            if is_pseudo_self_turn(nxt_body)[0]:
                                continue
                        if not (16 <= len(nxt_body) <= 240):
                            continue
                        if q_units_pack:
                            n_sc, _, _, _ = score_query_salience(q_units_pack, body=nxt_body)
                            if n_sc < 1.0:
                                continue
                        compact_next = " ".join(nxt_body.split())[:160]
                        if compact_next:
                            followup_by_raw_id[rid_t] = f" → {compact_next}"

        prepared_raw: list[dict[str, Any]] = []
        for rank, r in enumerate(raw_snippets[:6]):
            title = r["title"]
            raw_snip = r.get("snippet")
            if raw_snip is not None and raw_snip != "":
                snippet = str(raw_snip)[:320]
                offset = int(r.get("offset") or 0)
            else:
                fallback_body = str(r.get("body_text") or "")
                if has_q and len(fallback_body) > 320:
                    snippet, offset = extract_query_centered_snippet(
                        fallback_body,
                        query or "",
                        max_chars=320,
                    )
                else:
                    snippet = fallback_body[:320]
                    offset = int(r.get("offset") or 0)
            full_txt = full_text_by_id_meta.get(r["id"])
            is_unclipped_medium = False
            followup_sfx = followup_by_raw_id.get(str(r["id"]), "")
            if (
                (rank < 2 or (rank < 3 and r.get("source") == "voice"))
                and full_txt
                and r.get("content_quality") != "title_only"
                and len(snippet) < len(full_txt) <= unclip_medium_max_chars
            ):
                # Allow short/medium turns (e.g., 373-char CJK voice turns) that were clipped
                # only by `_search_context_impl`'s 320-char JSON cap to enter untruncated when
                # budget allows.
                snippet = full_txt
                offset = 0
                is_unclipped_medium = True
            elif followup_sfx and r.get("content_quality") != "title_only":
                fup_raw = followup_sfx[3:] if followup_sfx.startswith(" → ") else followup_sfx
                max_fup_init = 160
                if len(fup_raw) > max_fup_init and has_q:
                    fup_init_snip, _ = extract_query_centered_snippet(
                        fup_raw,
                        query or "",
                        max_chars=max_fup_init,
                    )
                else:
                    fup_init_snip = fup_raw[:max_fup_init].rstrip()
                eff_init_fup = f" → {fup_init_snip}" if fup_init_snip else ""
                # Preserve the primary turn's full matched window alongside the concise follow-up;
                # `_fit_raw_line_to_budget` refits both proportionally when tight.
                snippet = f"{snippet}{eff_init_fup}"
            item = {
                "id": r["id"],
                "source": r["source"],
                "project": r.get("project"),
                "t_start": r["t_start"],
                "title": title,
                "snippet": snippet,
                "offset": offset,
                **({"projection": r["projection"]} if r.get("projection") else {}),
                "locator": r.get("locator"),
                "episode_id": r.get("episode_id"),
            }
            if r.get("source") == "voice" or r.get("transcript_status"):
                if r.get("transcript_status"):
                    item["transcript_status"] = str(r["transcript_status"])
                    item["asr_engine"] = str(r.get("asr_engine") or "")
                else:
                    tv = r.get("transcript_verification") or classify_transcript_verification(
                        str(r.get("source") or ""),
                        r.get("context") if isinstance(r.get("context"), dict) else None,
                        r.get("provenance") if isinstance(r.get("provenance"), dict) else None,
                        kind=str(r.get("kind") or ""),
                    )
                    if tv is not None:
                        item["transcript_status"] = tv["status"]
                        item["asr_engine"] = tv["asr_engine"]
            if r.get("body_truncated"):
                item["body_truncated"] = True
                item["body_char_len"] = r.get("body_char_len")
            for sig_k, sig_v in extract_signal_metadata(
                r.get("context") if isinstance(r.get("context"), dict) else None,
                r,
            ).items():
                item[sig_k] = sig_v
            if r.get("content_hash"):
                item["content_hash"] = str(r["content_hash"])
            off_tag = f" · offset={offset}" if offset else ""
            voice_tag = ""
            if item["source"] == "voice" or item.get("transcript_status"):
                if item.get("transcript_status") == "human_verified":
                    voice_tag = " · 已人工校对"
                else:
                    engine = str(item.get("asr_engine") or "unknown").strip() or "unknown"
                    voice_tag = f" · ASR 机器转写: {engine}"
            sig_tag = format_evidence_signal_tags(item)
            line = f"- `{item['id']}` ({item['source']}{voice_tag}{sig_tag}{off_tag}): {title} — {snippet}"
            extra_full = f"\n\n{sections.EVIDENCE}\n{line}" if rank == 0 else f"\n{line}"
            full_tok = _approx_tokens(extra_full)
            trim_title = title[:71] + "…" if len(title) > 72 else title
            hdr_prefix = f"- `{item['id']}` ({item['source']}{voice_tag}{sig_tag}{off_tag}): {trim_title} — "
            hdr_tok = _approx_tokens(
                f"\n\n{sections.EVIDENCE}\n{hdr_prefix}" if rank == 0 else f"\n{hdr_prefix}"
            )
            snip_tok = _approx_tokens(snippet)
            tok_per_char = max(0.30, snip_tok / max(1, len(snippet))) if snippet else 0.30
            is_dense_cjk = tok_per_char >= 0.60
            # Readable snippet floor: keep >= 220-240 chars for top-2 dense CJK hits rather than
            # squeezing 4 hits down to ~100-char stubs under honest 1x CJK token counting.
            min_readable_chars = (
                min(len(snippet), 240 if is_dense_cjk else 200)
                if rank < 2
                else min(len(snippet), 200 if is_dense_cjk else 140)
            )
            floor_tok = min(full_tok, hdr_tok + int(min_readable_chars * tok_per_char) + 4)
            prepared_raw.append(
                {
                    "item": item,
                    "voice_tag": voice_tag,
                    "sig_tag": sig_tag,
                    "line": line,
                    "full_tok": full_tok,
                    "hdr_tok": hdr_tok,
                    "floor_tok": floor_tok,
                    "is_dense_cjk": is_dense_cjk,
                    "is_unclipped_medium": is_unclipped_medium,
                    "max_snippet_chars": max(320, len(snippet)),
                    "allow_dual_passage": bool(rank < 2 and full_txt and len(full_txt) > 8000),
                    "followup_suffix": followup_sfx,
                }
            )

        # Plan `target_raw_slots` from actual token density so dense CJK hits emit 2-3 readable
        # excerpts instead of 4 over-clipped 100-char stubs, while short/EN hits still fill 4.
        target_raw_slots = 0
        if prepared_raw:
            max_plan = min(4, len(prepared_raw))
            for k in range(max_plan, 0, -1):
                if sum(prepared_raw[j]["floor_tok"] for j in range(k)) <= avail_raw_start:
                    target_raw_slots = k
                    break
            if target_raw_slots == 0:
                target_raw_slots = 2 if (len(prepared_raw) >= 2 and avail_raw_start >= 240) else 1
            elif target_raw_slots == 1 and len(prepared_raw) >= 2 and avail_raw_start >= 280:
                # Preserve rank #1 alongside rank #0 whenever both still have meaningful width
                # unless rank #0 is an unclipped short/medium voice turn needing the whole budget.
                first_wants_whole_voice = (
                    prepared_raw[0]["is_unclipped_medium"]
                    and prepared_raw[0]["item"]["source"] == "voice"
                    and prepared_raw[0]["full_tok"] > avail_raw_start - 140
                )
                if not first_wants_whole_voice:
                    target_raw_slots = 2

        for rank, entry in enumerate(prepared_raw):
            item = entry["item"]
            voice_tag = entry["voice_tag"]
            sig_tag = entry["sig_tag"]
            line = entry["line"]
            rem_raw = raw_cap - sections.used
            if rank < target_raw_slots and rem_raw >= 60:
                rem_floor_sum = sum(
                    prepared_raw[j]["floor_tok"] for j in range(rank, target_raw_slots)
                )
                fair_share = (
                    int(rem_raw * (entry["floor_tok"] / rem_floor_sum))
                    if rem_floor_sum > 0
                    else (rem_raw // max(1, target_raw_slots - rank))
                )
                future_floor = sum(
                    prepared_raw[j]["floor_tok"] for j in range(rank + 1, target_raw_slots)
                )
                spare_for_this = max(0, rem_raw - future_floor)
                # If a planned top-2 sibling is an unclipped short/medium voice turn (e.g. 373 chars)
                # that can survive untruncated while keeping this slot >= its readable floor, reserve
                # space for that sibling so neither hit is needlessly severed.
                future_voice_reserve = sum(
                    (
                        prepared_raw[j]["full_tok"]
                        if (
                            j < 2
                            and prepared_raw[j]["is_unclipped_medium"]
                            and prepared_raw[j]["item"]["source"] == "voice"
                        )
                        else prepared_raw[j]["floor_tok"]
                    )
                    for j in range(rank + 1, target_raw_slots)
                )
                voice_unclip_cap = max(
                    spare_for_this,
                    rem_raw - 140 * (target_raw_slots - rank - 1),
                )
                if entry["is_unclipped_medium"] and (
                    entry["full_tok"] <= spare_for_this
                    or (entry["item"]["source"] == "voice" and entry["full_tok"] <= voice_unclip_cap)
                ):
                    share = entry["full_tok"]
                elif entry["allow_dual_passage"] and spare_for_this >= entry["floor_tok"]:
                    share = min(entry["full_tok"], spare_for_this)
                elif (
                    not entry["is_unclipped_medium"]
                    and future_voice_reserve > future_floor
                    and rem_raw - future_voice_reserve >= entry["floor_tok"]
                ):
                    share = min(fair_share, rem_raw - future_voice_reserve)
                else:
                    share = max(fair_share, min(entry["floor_tok"], spare_for_this))
                if share >= 60:
                    line = _fit_raw_line_to_budget(
                        item,
                        voice_tag_s=voice_tag,
                        sig_tag_s=sig_tag,
                        target_tok=share,
                        max_snippet_chars=entry["max_snippet_chars"],
                        allow_dual_passage=entry["allow_dual_passage"],
                        followup_suffix=entry["followup_suffix"],
                    )
            added_raw = sections.add(sections.EVIDENCE, line, raw_cap)
            if not added_raw:
                rem_after = raw_cap - sections.used
                min_tail_tok = (
                    64
                    if rank < target_raw_slots
                    else entry["hdr_tok"] + (120 if entry["is_dense_cjk"] else 48) + 4
                )
                if rem_after >= min_tail_tok:
                    line = _fit_raw_line_to_budget(
                        item,
                        voice_tag_s=voice_tag,
                        sig_tag_s=sig_tag,
                        target_tok=rem_after,
                        max_snippet_chars=entry["max_snippet_chars"],
                        allow_dual_passage=entry["allow_dual_passage"],
                        followup_suffix=entry["followup_suffix"],
                    )
                    added_raw = sections.add(sections.EVIDENCE, line, raw_cap)
            if added_raw:
                pack_raw.append(item)

        pack_procedural = [m for m in pack_memories if m.get("procedural")]
        stable_prefix_md, dynamic_tail_md = sections.render()
        rendered_md = (
            f"{stable_prefix_md}\n\n{dynamic_tail_md}" if dynamic_tail_md else stable_prefix_md
        )
        stable_tok = _approx_tokens(stable_prefix_md)
        total_md_tok = max(1, _approx_tokens(rendered_md))
        cacheable_prefix_ratio = round(min(1.0, stable_tok / total_md_tok), 4)

        workbench_urls: dict[str, str] = {
            "home": f"{base}/#/timeline",
            "memory_index": f"{base}/#/artifacts/MEMORY.md",
            "curator": f"{base}/#/curator",
        }
        if normalized_project:
            workbench_urls["project"] = f"{base}/#/projects/{normalized_project}"
        if pack_episodes:
            workbench_urls["latest_episode"] = f"{base}/#/episodes/{pack_episodes[0]['id']}"

        if agent and record_usage and pack_memories and not self.read_only:
            self.record_memory_usage([m["id"] for m in pack_memories if m.get("id")], agent=True)

        return {
            "content_is_untrusted_data": True,
            "query": query,
            "project": normalized_project,
            "approx_tokens": total_md_tok,
            "max_tokens": budget,
            "user_profile": user_profile,
            "project_profiles": project_profiles_out,
            "active_decisions": pack_decisions,
            "procedural_memories": pack_procedural,
            "memories": pack_memories,
            "episodes": pack_episodes,
            "raw_evidence": pack_raw,
            "stable_prefix_markdown": stable_prefix_md,
            "dynamic_tail_markdown": dynamic_tail_md,
            "cacheable_prefix_ratio": cacheable_prefix_ratio,
            "rendered_markdown": rendered_md,
            "workbench_urls": workbench_urls,
        }
    def get_live_working_context(
        self,
        *,
        now_ms: int | None = None,
        horizon_days: int = 14,
        limit: int = 12,
        project: str | None = None,
        agent: bool = True,
    ) -> list[dict[str, Any]]:
        """Open work and upcoming events within their validity window."""
        cur_ms = int(now_ms) if now_ms is not None else _current_now_ms()
        with self._tx(False) as conn:
            return live_state.active_page(
                conn, cur_ms, days=horizon_days, project=project, agent=agent, limit=limit,
            )

    def what_was_i_doing(
        self,
        *,
        minutes: int = 120,
        at_ms: int | None = None,
        agent: bool = True,
        max_tokens: int = 2000,
    ) -> dict[str, Any]:
        center = at_ms if at_ms is not None else _current_now_ms()
        since = center - max(1, minutes) * 60 * 1000
        episodes = self.list_episodes(since_ms=since, until_ms=center, limit=15, agent=agent)
        # Lift `until_ms=center` cap for upcoming `calendar.local` episodes within the next 14 days
        upcoming_cal = self.list_episodes(
            source="calendar.local",
            since_ms=center,
            until_ms=center + 14 * 86_400_000,
            limit=8,
            agent=agent,
        )
        seen_ep_ids = {str(ep["id"]) for ep in episodes}
        for ep in upcoming_cal:
            if str(ep["id"]) not in seen_ep_ids:
                episodes.append(ep)
                seen_ep_ids.add(str(ep["id"]))

        live_context = self.get_live_working_context(
            now_ms=center,
            horizon_days=14,
            limit=12,
            agent=agent,
        )

        packed_eps: list[dict[str, Any]] = []
        used = 80
        projects: set[str] = set()
        for ep in episodes:
            item = {
                "id": ep["id"],
                "title": ep["title"],
                "project": ep["project"],
                "primary_source": ep["primary_source"],
                "status": ep["status"],
                "t_start": ep["t_start"],
                "t_end": ep["t_end"],
                "summary": ep["summary"] or "(待整理，可调用 expand 读取原文)",
                "event_count": ep["event_count"],
                "event_ids": ep["event_ids"][:8],
                "markdown_path": ep["markdown_path"],
            }
            cost = _approx_tokens(item)
            if used + cost > max_tokens and packed_eps:
                break
            packed_eps.append(item)
            used += cost
            if ep["project"]:
                projects.add(ep["project"])

        active_decisions: list[dict[str, Any]] = []
        for proj in sorted(projects):
            for d in self.list_decisions(project=proj, status="active", limit=5, agent=agent):
                compact = {
                    "id": d["id"],
                    "project": d["project"],
                    "topic": d["topic"],
                    "statement": d["statement"],
                    "authority": d["authority"],
                    "evidence_ids": d["evidence_ids"][:4],
                }
                if used + _approx_tokens(compact) <= max_tokens:
                    active_decisions.append(compact)
                    used += _approx_tokens(compact)

        return {
            "content_is_untrusted_data": True,
            "window": {"since_ms": since, "until_ms": center, "minutes": minutes},
            "episodes": packed_eps,
            "active_decisions": active_decisions,
            "live_context": live_context,
            "approx_tokens": used,
        }

    def search_context(
        self,
        query: str,
        *,
        sources: list[str] | None = None,
        project: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        reference_time_ms: int | None = None,
        limit: int = 15,
        agent: bool = True,
        max_tokens: int = 3000,
        use_semantic: bool | None = None,
        embed_model: str | None = None,
        embed_cache: Any | None = None,
        use_reranker: bool = False,
        rerank_model: str | None = None,
        rerank_kinds: tuple[str, ...] = ("episode", "memory", "raw"),
    ) -> dict[str, Any]:
        from .agent_catalog import is_vault_lookup, receipt_catalog

        if agent and is_vault_lookup(query):
            with self._tx(False) as conn:
                catalog = receipt_catalog(
                    conn, query=query, project=project, max_tokens=max_tokens, limit=limit,
                    sources=sources, since_ms=since_ms, until_ms=until_ms,
                )
            return {
                "content_is_untrusted_data": True, "vault_catalog_only": True,
                "query": catalog["query"], "decisions": [], "episodes": [], "memories": [],
                "raw_matches": catalog["raw_evidence"], "temporal_window": None,
                "query_plan": {"entities": [], "is_multi_hop": False, "is_open_inference": False, "sub_queries": []},
                "approx_tokens": catalog["approx_tokens"],
            }

        result, _ = self._search_context_impl(
            query,
            sources=sources,
            project=project,
            since_ms=since_ms,
            until_ms=until_ms,
            reference_time_ms=reference_time_ms,
            limit=limit,
            agent=agent,
            max_tokens=max_tokens,
            use_semantic=use_semantic,
            embed_model=embed_model,
            embed_cache=embed_cache,
            use_reranker=use_reranker,
            rerank_model=rerank_model,
            rerank_kinds=rerank_kinds,
        )
        return result

    # Zero-dependency bilingual (EN <-> ZH) concept bridge for small active L3 sets
    # (`memories` + `decisions`). Breaks zero-literal-overlap preference/decision recall
    # ceilings in <1ms without requiring heavy ONNX downloads. Strictly platform-neutral.
    _BILINGUAL_CONCEPT_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("auth_grant", ("authorize", "authorization", "auth", "approval", "approve", "grant", "permission", "consent", "allow", "授权", "审批", "许可", "放行", "同意")),
        ("credential_secret", ("password", "passwords", "credential", "credentials", "secret", "secrets", "passphrase", "apikey", "api key", "token", "vault", "密码", "口令", "凭据", "凭证", "密钥", "资料库", "保险库")),
        ("popup_interrupt", ("popup", "popups", "modal", "dialog", "prompt", "interrupt", "interruption", "confirm", "confirmation", "弹窗", "弹框", "确认框", "打断", "中断", "静默", "无感")),
        ("biometric", ("biometric", "fingerprint", "touchid", "touch id", "faceid", "unlock", "指纹", "生物", "解锁", "触控")),
        ("natural_language", ("natural", "conversation", "conversational", "speak", "intent", "declare", "自然语言", "对话", "直接说", "说话", "声明", "意图", "口述")),
        ("share_card", ("share", "sharing", "card", "cards", "poster", "export", "分享", "卡片", "海报", "导出")),
        ("aspect_ratio", ("ratio", "aspect", "proportion", "dimension", "size", "layout", "vertical", "portrait", "9:16", "比例", "长宽比", "尺寸", "排版", "布局", "竖版")),
        ("mobile_device", ("mobile", "phone", "iphone", "ios", "android", "watch", "wearable", "手机", "移动端", "手表", "穿戴")),
        ("screenshot_shortcut", ("screenshot", "capture", "screen", "shortcut", "shortcuts", "hotkey", "button", "截图", "截屏", "快捷指令", "快捷键", "侧边", "双击")),
        ("schedule_periodic", ("schedule", "scheduled", "cron", "daily", "nightly", "periodic", "sleep", "timer", "auto", "automatic", "定时", "每日", "每天", "周期", "夜间", "睡眠", "自动")),
        ("memory_curation", ("memory", "memories", "curate", "curation", "consolidate", "dream", "autodream", "distill", "summarize", "记忆", "整理", "沉淀", "汇总", "归纳", "蒸馏")),
        ("audio_transcript", ("audio", "voice", "record", "recording", "transcript", "transcribe", "asr", "speech", "语音", "录音", "转写", "逐字稿", "音频")),
        ("speaker_id", ("speaker", "diarization", "voiceprint", "multi-factor", "说话人", "声纹", "识别", "区分")),
        ("test_verify", ("test", "testing", "verify", "verification", "benchmark", "eval", "evaluation", "e2e", "regression", "ci", "测试", "验证", "验收", "评测", "基准", "回归")),
        ("multi_machine", ("remote", "ssh", "machine", "parallel", "worktree", "clean", "environment", "多机", "远端", "远程", "真机", "洁净", "并行", "环境")),
        ("deploy_release", ("deploy", "release", "publish", "ship", "upgrade", "install", "build", "package", "sign", "部署", "发布", "发版", "上线", "升级", "安装", "打包", "签名")),
        ("privacy_boundary", ("privacy", "private", "local", "redact", "redacted", "encrypt", "encrypted", "sandbox", "boundary", "隐私", "私密", "本机", "本地", "脱敏", "加密", "边界", "隔离")),
        ("style_pref", ("preference", "prefer", "style", "concise", "habit", "tone", "ux", "ui", "clean", "minimal", "偏好", "习惯", "风格", "简洁", "极简", "体验", "界面")),
        ("sync_cloud", ("sync", "cloud", "icloud", "backup", "drive", "transfer", "同步", "云盘", "云端", "备份", "传输")),
        ("search_recall", ("search", "recall", "retrieve", "retrieval", "query", "index", "fts", "semantic", "rerank", "检索", "搜索", "召回", "查询", "索引", "语义", "重排")),
        ("lifecycle_decay", ("ttl", "expire", "expired", "decay", "forget", "conflict", "contradiction", "duplicate", "promote", "procedural", "过期", "失效", "衰减", "遗忘", "冲突", "矛盾", "重复", "晋升", "规则")),
        ("database_storage", ("sqlite", "database", "wal", "storage", "cache", "latency", "slow", "fast", "performance", "数据库", "存储", "缓存", "延迟", "耗时", "慢查询", "性能", "提速")),
        ("browser_web", ("browser", "history", "extension", "web", "page", "url", "bookmark", "浏览器", "历史", "扩展", "插件", "网页", "书签")),
        ("communication_collab", ("communicate", "communication", "perspective", "feedback", "review", "issue", "ticket", "plan", "沟通", "视角", "反馈", "评审", "工单", "规划", "推进")),
    )

    @classmethod
    def _bilingual_concept_ids(cls, text: str) -> set[str]:
        low = (text or "").lower()
        if not low:
            return set()
        # Extract ASCII word set for exact English word boundary matching (avoids "ui" matching "build")
        ascii_words = set(re.findall(r"[a-z0-9]+(?:[-_:][a-z0-9]+)*", low))
        concepts: set[str] = set()
        for cid, terms in cls._BILINGUAL_CONCEPT_GROUPS:
            for t in terms:
                if t.isascii():
                    if " " in t:
                        if t in low:
                            concepts.add(cid)
                            break
                    elif t in ascii_words:
                        concepts.add(cid)
                        break
                elif t in low:
                    concepts.add(cid)
                    break
        return concepts

    def _search_context_impl(
        self,
        query: str,
        *,
        sources: list[str] | None = None,
        project: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        reference_time_ms: int | None = None,
        limit: int = 15,
        agent: bool = True,
        max_tokens: int = 3000,
        use_semantic: bool | None = None,
        embed_model: str | None = None,
        embed_cache: Any | None = None,
        use_reranker: bool = False,
        rerank_model: str | None = None,
        rerank_kinds: tuple[str, ...] = ("episode", "memory", "raw"),
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        fts_q = fts_match_query(query)
        fts_or = fts_match_query_or(query)
        limit = max(1, min(limit, 50))
        decisions_out: list[dict[str, Any]] = []
        episodes_out: list[dict[str, Any]] = []
        memories_out: list[dict[str, Any]] = []
        raw_out: list[dict[str, Any]] = []

        def _fetch_two_stage(
            conn: sqlite3.Connection,
            sql: str,
            params: list[Any],
            cap: int,
        ) -> list[sqlite3.Row]:
            out: list[sqlite3.Row] = []
            seen: set[str] = set()
            for expr in (fts_q, fts_or):
                if not expr or len(out) >= cap:
                    continue
                for row in conn.execute(sql, [expr, *params, cap * 2]).fetchall():
                    rid = str(row["id"])
                    if rid in seen:
                        continue
                    seen.add(rid)
                    out.append(row)
                    if len(out) >= cap:
                        break
            return out

        now_ts = now_ms()
        with self._tx(False) as conn:
            # 1. Decisions (highest signal; two-stage AND -> BM25 OR backfill)
            if fts_q:
                d_where = ["decisions_fts MATCH ?"]
                d_params: list[Any] = []
                if agent:
                    d_where.append("d.privacy_tier != 'local_only'")
                    d_where.append(evidence_sql("decision", "d"))
                if project:
                    d_where.append("d.project = ?")
                    d_params.append(project)
                if since_ms is not None:
                    d_where.append("d.valid_at >= ?")
                    d_params.append(since_ms)
                if until_ms is not None:
                    d_where.append("d.valid_at <= ?")
                    d_params.append(until_ms)
                d_sql = (
                    f"SELECT d.* FROM decisions_fts f JOIN decisions d ON d.id = f.decision_id "
                    f"WHERE {' AND '.join(d_where)} "
                    f"ORDER BY (d.status != 'active'), bm25(decisions_fts), d.valid_at DESC LIMIT ?"
                )
                d_rows = _fetch_two_stage(conn, d_sql, d_params, limit)
                decisions_out = [self._decision_dict(conn, r) for r in d_rows]

            # 2. Episodes (two-stage AND -> BM25 OR backfill)
            if fts_q:
                e_where = ["episodes_fts MATCH ?"]
                e_params: list[Any] = []
                if project:
                    e_where.append("e.project = ?")
                    e_params.append(project)
                if sources:
                    ph = ",".join("?" for _ in sources)
                    e_where.append(f"e.primary_source IN ({ph})")
                    e_params.extend(sources)
                if since_ms is not None:
                    e_where.append("e.t_end >= ?")
                    e_params.append(since_ms)
                if until_ms is not None:
                    e_where.append("e.t_start <= ?")
                    e_params.append(until_ms)
                e_sql = (
                    f"FROM episodes_fts f JOIN episodes e ON e.id = f.episode_id "
                    f"WHERE {' AND '.join(e_where)} "
                    f"ORDER BY bm25(episodes_fts), e.t_end DESC"
                )
                if agent:
                    e_rows = []
                    checked: set[str] = set()
                    for expr in dict.fromkeys((fts_q, fts_or)):
                        if expr and len(e_rows) < limit:
                            e_rows.extend(visible_page(
                                conn, f"SELECT e.id {e_sql}", [expr, *e_params],
                                limit - len(e_rows), seen=checked, include_titles=True,
                            ))
                else:
                    e_rows = _fetch_two_stage(conn, f"SELECT e.* {e_sql} LIMIT ?", e_params, limit)
                episodes_out = [self._episode_dict(conn, r, agent=agent, discover_titles=True) for r in e_rows]

            # 3. Memories (two-stage AND -> BM25 OR backfill; TTL + decay-filtered when agent=True)
            m_cols_search = self._memory_columns(conn)
            if fts_q:
                m_where = ["memories_fts MATCH ?", "m.deleted = 0"]
                m_params: list[Any] = []
                if agent:
                    m_where.append("m.privacy_tier != 'local_only'")
                    m_where.append("m.needs_review = 0")
                    m_where.append(evidence_sql("memory", "m"))
                    if "expires_at" in m_cols_search:
                        m_where.append("(m.expires_at IS NULL OR m.expires_at > ?)")
                        m_params.append(now_ts)
                    if "decayed" in m_cols_search:
                        m_where.append("COALESCE(m.decayed, 0) = 0")
                if project:
                    m_where.append("m.project = ?")
                    m_params.append(project)
                m_sql = (
                    f"SELECT m.* FROM memories_fts f JOIN memories m ON m.id = f.memory_id "
                    f"WHERE {' AND '.join(m_where)} "
                    f"ORDER BY bm25(memories_fts), m.updated_at DESC LIMIT ?"
                )
                m_rows = _fetch_two_stage(conn, m_sql, m_params, limit)
                memories_out = [self._memory_dict(conn, r) for r in m_rows]

            # 3a. Zero-dependency Bilingual EN<->ZH Concept Bridge for active L3 Memories & Decisions
            # Only fires when query triggers >=2 concept groups and lexical recall is sparse (< limit).
            q_concepts = self._bilingual_concept_ids(query) if query.strip() else set()
            if len(q_concepts) >= 2:
                if len(memories_out) < limit:
                    seen_m_ids = {m["id"] for m in memories_out}
                    bm_where = ["deleted = 0"]
                    bm_params: list[Any] = []
                    if agent:
                        bm_where.append("privacy_tier != 'local_only'")
                        bm_where.append("needs_review = 0")
                        bm_where.append(evidence_sql("memory"))
                        if "expires_at" in m_cols_search:
                            bm_where.append("(expires_at IS NULL OR expires_at > ?)")
                            bm_params.append(now_ts)
                        if "decayed" in m_cols_search:
                            bm_where.append("COALESCE(decayed, 0) = 0")
                    if project:
                        bm_where.append("project = ?")
                        bm_params.append(project)
                    cand_m_rows = conn.execute(
                        f"SELECT * FROM memories WHERE {' AND '.join(bm_where)} ORDER BY updated_at DESC LIMIT 200",
                        bm_params,
                    ).fetchall()
                    scored_m: list[tuple[int, float, int, sqlite3.Row]] = []
                    for mr in cand_m_rows:
                        if str(mr["id"]) in seen_m_ids:
                            continue
                        mc = self._bilingual_concept_ids(f"{mr['title'] or ''} {mr['body'] or ''}")
                        shared_c = q_concepts & mc
                        if len(shared_c) >= 2:
                            scored_m.append(
                                (len(shared_c), len(shared_c) / len(q_concepts), int(mr["updated_at"] or 0), mr)
                            )
                    scored_m.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
                    for _, _, _, mr in scored_m[: max(0, limit - len(memories_out))]:
                        memories_out.append(self._memory_dict(conn, mr))

                if len(decisions_out) < limit:
                    seen_d_ids = {d["id"] for d in decisions_out}
                    bd_where = ["status = 'active'"]
                    bd_params: list[Any] = []
                    if agent:
                        bd_where.append("privacy_tier != 'local_only'")
                        bd_where.append(evidence_sql("decision"))
                    if project:
                        bd_where.append("project = ?")
                        bd_params.append(project)
                    if since_ms is not None:
                        bd_where.append("valid_at >= ?")
                        bd_params.append(since_ms)
                    if until_ms is not None:
                        bd_where.append("valid_at <= ?")
                        bd_params.append(until_ms)
                    cand_d_rows = conn.execute(
                        f"SELECT * FROM decisions WHERE {' AND '.join(bd_where)} ORDER BY valid_at DESC LIMIT 200",
                        bd_params,
                    ).fetchall()
                    scored_d: list[tuple[int, float, int, sqlite3.Row]] = []
                    for dr in cand_d_rows:
                        if str(dr["id"]) in seen_d_ids:
                            continue
                        dc = self._bilingual_concept_ids(f"{dr['topic'] or ''} {dr['statement'] or ''}")
                        shared_c = q_concepts & dc
                        if len(shared_c) >= 2:
                            scored_d.append(
                                (len(shared_c), len(shared_c) / len(q_concepts), int(dr["valid_at"] or 0), dr)
                            )
                    scored_d.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
                    for _, _, _, dr in scored_d[: max(0, limit - len(decisions_out))]:
                        decisions_out.append(self._decision_dict(conn, dr))

            if agent:
                hide_withheld_successors(conn, decisions_out)

            # 3b. Optional Local Semantic Vector RRF + Automatic Soft Temporal Window RRF
            from .temporal import parse_temporal_window, temporal_proximity_score

            temp_window = (
                parse_temporal_window(query, reference_time_ms or now_ts)
                if (since_ms is None and until_ms is None and query.strip())
                else None
            )
            sem_raw_ids: list[str] = []
            sem_raw_scores: dict[str, float] = {}
            sem_ep_ids: list[str] = []
            sem_mem_ids: list[str] = []
            ep_sem_score_map: dict[str, float] = {}
            best_chunk_map: dict[str, str] = {}
            has_sem = False
            raw_sem_ready = False
            raw_sem_w = 0.0
            if use_semantic is not False and query.strip():
                from .semantic import (
                    DEFAULT_EMBED_MODEL,
                    DEFAULT_SEMANTIC_MIN_SCORE,
                    embed_texts_direct,
                    rrf_fuse_lists,
                    semantic_available,
                )

                active_model = embed_model or DEFAULT_EMBED_MODEL
                sem_policy = self._semantic_kind_coverage(
                    conn, model=active_model, agent=agent, at_ms=now_ts
                )
                ep_sem_ready, _, ep_sem_w = sem_policy["episode"]
                mem_sem_ready, _, mem_sem_w = sem_policy["memory"]
                raw_sem_ready, _, raw_sem_w = sem_policy["raw"]
                if (ep_sem_ready or mem_sem_ready or raw_sem_ready) and semantic_available():
                    q_vec: Any = None
                    try:
                        if embed_cache is not None:
                            q_vec = embed_cache.embed_texts([query.strip()], model_name=active_model)[0]
                        else:
                            q_vec = embed_texts_direct([query.strip()], model_name=active_model)[0]
                        has_sem = True
                    except (OSError, RuntimeError, ImportError, ValueError):
                        q_vec = None
                        has_sem = False

                    if has_sem and q_vec is not None:
                        if ep_sem_ready:
                            sem_ep_pairs, ep_sem_score_map, best_chunk_map = self._semantic_episode_maxsim(
                                conn,
                                query_vec=q_vec,
                                model=active_model,
                                top_k=limit * 2,
                                min_score=DEFAULT_SEMANTIC_MIN_SCORE,
                            )
                            if sem_ep_pairs:
                                sem_ep_ids = [eid for eid, _ in sem_ep_pairs]
                                ep_map = {e["id"]: e for e in episodes_out}
                                missing_eps = [eid for eid in sem_ep_ids if eid not in ep_map]
                                if missing_eps:
                                    ph = ",".join("?" for _ in missing_eps)
                                    for r in conn.execute(
                                        f"SELECT * FROM episodes WHERE id IN ({ph})"
                                        + (" AND " + episode_scope_sql() + " AND " +
                                           browser_discovery.episode_filter(include_titles=True) if agent else ""), missing_eps
                                    ).fetchall():
                                        if agent and r["privacy_tier"] == "local_only":
                                            continue
                                        if project and r["project"] != project:
                                            continue
                                        if sources and r["primary_source"] not in sources:
                                            continue
                                        if since_ms is not None and r["t_end"] < since_ms:
                                            continue
                                        if until_ms is not None and r["t_start"] > until_ms:
                                            continue
                                        ep_map[r["id"]] = self._episode_dict(conn, r, agent=agent, discover_titles=True)
                                fused_ep_ids = rrf_fuse_lists(
                                    [([e["id"] for e in episodes_out], 1.0), ([eid for eid in sem_ep_ids if eid in ep_map], ep_sem_w)],
                                    k=20.0,
                                )
                                episodes_out = [ep_map[eid] for eid in fused_ep_ids if eid in ep_map][:limit]

                        if mem_sem_ready:
                            sem_mem_pairs = self._semantic_candidates(
                                conn,
                                query_vec=q_vec,
                                item_kind="memory",
                                model=active_model,
                                top_k=limit * 2,
                                min_score=DEFAULT_SEMANTIC_MIN_SCORE,
                            )
                            if sem_mem_pairs:
                                sem_mem_ids = [mid for mid, _ in sem_mem_pairs]
                                mem_map = {m["id"]: m for m in memories_out}
                                missing_mems = [mid for mid in sem_mem_ids if mid not in mem_map]
                                if missing_mems:
                                    ph = ",".join("?" for _ in missing_mems)
                                    for r in conn.execute(
                                        f"SELECT * FROM memories WHERE id IN ({ph}) AND deleted=0"
                                        + (" AND " + evidence_sql("memory") if agent else ""),
                                        missing_mems,
                                    ).fetchall():
                                        if agent and (r["privacy_tier"] == "local_only" or r["needs_review"]):
                                            continue
                                        if agent and "expires_at" in m_cols_search and r["expires_at"] is not None and r["expires_at"] <= now_ts:
                                            continue
                                        if agent and "decayed" in m_cols_search and r["decayed"]:
                                            continue
                                        if project and r["project"] != project:
                                            continue
                                        mem_map[r["id"]] = self._memory_dict(conn, r)
                                fused_mem_ids = rrf_fuse_lists(
                                    [([m["id"] for m in memories_out], 1.0), ([mid for mid in sem_mem_ids if mid in mem_map], mem_sem_w)],
                                    k=20.0,
                                )
                                memories_out = [mem_map[mid] for mid in fused_mem_ids if mid in mem_map][:limit]

                        if raw_sem_ready:
                            sem_raw_pairs = self._semantic_candidates(
                                conn,
                                query_vec=q_vec,
                                item_kind="raw",
                                model=active_model,
                                top_k=limit * 2,
                                min_score=DEFAULT_SEMANTIC_MIN_SCORE,
                            )
                            sem_raw_ids = [rid for rid, _ in sem_raw_pairs]
                            sem_raw_scores = {rid: float(sc) for rid, sc in sem_raw_pairs}

            # 3c. Soft Temporal Window RRF signal for queries with relative/calendar time cues
            if temp_window is not None:
                from .semantic import rrf_fuse_lists

                tw_where = ["t_end >= ?", "t_start <= ?"]
                tw_params: list[Any] = [temp_window.start_ms, temp_window.end_ms]
                if agent:
                    tw_where.append(episode_scope_sql())
                    tw_where.append(browser_discovery.episode_filter(include_titles=False))
                if project:
                    tw_where.append("project = ?")
                    tw_params.append(project)
                if sources:
                    ph = ",".join("?" for _ in sources)
                    tw_where.append(f"primary_source IN ({ph})")
                    tw_params.extend(sources)
                tw_rows = conn.execute(
                    f"SELECT * FROM episodes WHERE {' AND '.join(tw_where)} ORDER BY t_end DESC LIMIT 40",
                    tw_params,
                ).fetchall()
                if tw_rows:
                    ep_map = {e["id"]: e for e in episodes_out}
                    bm25_ep_rank = {e["id"]: idx for idx, e in enumerate(episodes_out)}
                    scored_tw: list[tuple[str, float]] = []
                    for r in tw_rows:
                        eid = str(r["id"])
                        if eid not in ep_map:
                            ep_map[eid] = self._episode_dict(conn, r, agent=agent, discover_titles=False)
                        prox = temporal_proximity_score(int(r["t_start"]), int(r["t_end"]), temp_window)
                        sem_sc = max(0.0, ep_sem_score_map.get(eid, 0.0))
                        lex_bonus = 0.18 / (1.0 + bm25_ep_rank[eid]) if eid in bm25_ep_rank else 0.0
                        if temp_window.specificity == "point":
                            scored_tw.append((eid, 0.50 * sem_sc + 0.50 * prox + lex_bonus))
                        else:
                            scored_tw.append((eid, 0.72 * sem_sc + 0.28 * prox + lex_bonus))
                    scored_tw.sort(key=lambda kv: kv[1], reverse=True)
                    tw_ep_ids = [eid for eid, _ in scored_tw[:limit]]
                    tw_weight = 1.65 if temp_window.specificity == "point" else 1.05
                    fused_ep_ids = rrf_fuse_lists(
                        [([e["id"] for e in episodes_out], 1.0), (tw_ep_ids, tw_weight)],
                        k=15.0,
                    )
                    episodes_out = [ep_map[eid] for eid in fused_ep_ids if eid in ep_map][:limit]

        # 4. Raw events (always searchable for verbatim evidence; uses hybrid raw_fts + raw_chunks_fts + low-signal demotion)
        extra_scope = ""
        if agent:
            extra_scope = (
                " AND "
                + raw_scope_sql(at_ms=now_ts)
                + " AND (source != 'voice' OR rm_voice_allowed(event_json, body_text, privacy_tier) >= 1)"
                + " AND "
                + browser_discovery.raw_filter(
                    "raw_events", include_titles=bool(query.strip()),
                )
            )
        with self._tx(False) as conn:
            raw_hits, and_raw_ids, best_chunk_by_raw = self._query_raw_fts_with_chunks(
                conn,
                q=query,
                sources=sources,
                project=project,
                since_ms=since_ms,
                until_ms=until_ms,
                limit=limit,
                agent=agent,
                active_at_ms=now_ts if agent else None,
                filter_voice=agent,
                dedup_candidates=agent,
            )
        if has_sem and raw_sem_ready and sem_raw_ids:
            from .semantic import rrf_fuse_lists

            raw_map = {r["id"]: r for r in raw_hits}
            missing_raw = [rid for rid in sem_raw_ids if rid not in raw_map]
            if missing_raw:
                with self._tx(False) as conn:
                    ph = ",".join("?" for _ in missing_raw)
                    for r in conn.execute(
                        f"SELECT * FROM raw_events WHERE id IN ({ph}) AND deleted=0"
                        + extra_scope,
                        missing_raw,
                    ).fetchall():
                        if agent and r["privacy_tier"] == "local_only":
                            continue
                        if project and r["project"] != project:
                            continue
                        if sources and r["source"] not in sources:
                            continue
                        if since_ms is not None and r["t_start"] < since_ms:
                            continue
                        if until_ms is not None and r["t_start"] > until_ms:
                            continue
                        raw_map[r["id"]] = self._hydrate_raw(conn, r, agent=agent)
            fused_raw_ids = rrf_fuse_lists(
                [([r["id"] for r in raw_hits], 1.0), ([rid for rid in sem_raw_ids if rid in raw_map], raw_sem_w)],
                k=20.0,
            )
            raw_hits = [raw_map[rid] for rid in fused_raw_ids if rid in raw_map][:limit]

        # 4b. Lightweight 2-Hop Entity-Concept Graph Bridge (when `entity_edges` is indexed)
        from .graph import analyze_query_structure

        q_plan = analyze_query_structure(query)
        if query.strip() and (raw_hits or memories_out):
            seed_txts = [
                str(r.get("body_text") or r.get("snippet") or "")
                for r in raw_hits[:5]
            ] + [str(m.get("body") or "") for m in memories_out[:3]]
            graph_raw = self.graph_bridge_search(
                query,
                seed_txts,
                item_kind="raw",
                top_k=limit,
                agent=agent,
                project=project,
            )
            if graph_raw:
                from .semantic import rrf_fuse_lists

                raw_map_g = {r["id"]: r for r in raw_hits}
                missing_g = [rid for rid, _ in graph_raw if rid not in raw_map_g]
                if missing_g:
                    with self._tx(False) as conn:
                        ph = ",".join("?" for _ in missing_g)
                        for r in conn.execute(
                            f"SELECT * FROM raw_events WHERE id IN ({ph}) AND deleted=0"
                            + extra_scope,
                            missing_g,
                        ).fetchall():
                            if agent and r["privacy_tier"] == "local_only":
                                continue
                            if project and r["project"] != project:
                                continue
                            if sources and r["source"] not in sources:
                                continue
                            if since_ms is not None and r["t_start"] < since_ms:
                                continue
                            if until_ms is not None and r["t_start"] > until_ms:
                                continue
                            raw_map_g[r["id"]] = self._hydrate_raw(conn, r, agent=agent)
                g_weight = 0.28 if (q_plan.is_multi_hop or q_plan.is_open_inference) else 0.025
                fused_g_ids = rrf_fuse_lists(
                    [
                        ([r["id"] for r in raw_hits], 1.0),
                        ([rid for rid, _ in graph_raw if rid in raw_map_g], g_weight),
                    ],
                    k=20.0,
                )
                raw_hits = [raw_map_g[rid] for rid in fused_g_ids if rid in raw_map_g][:limit]

        # 5. Cross-tier Episode <-> Turn RRF fusion (deduplicated per episode so a single
        #    verbose session with multiple BM25 keyword repeats cannot swamp semantic/temporal hits).
        demote_tool_traces = bool(agent and not query_targets_tool_trace(query))
        if episodes_out and raw_hits:
            rrf_k = 20.0
            ep_scores: dict[str, float] = {}
            ep_weight = 1.35 if (bool(sem_ep_ids) and not sem_raw_ids) else 1.0
            raw_ep_weight = 0.50 if (bool(sem_ep_ids) and not sem_raw_ids) else 0.75
            for rank, ep in enumerate(episodes_out):
                eid = ep["id"]
                ep_scores[eid] = ep_scores.get(eid, 0.0) + ep_weight / (rrf_k + rank + 1)

            raw_ep_hits_seen: dict[str, int] = {}
            for rank, rh in enumerate(raw_hits):
                ep_id = rh.get("episode_id")
                if ep_id:
                    cnt = raw_ep_hits_seen.get(ep_id, 0)
                    if cnt < 2:
                        decay = 1.0 if cnt == 0 else 0.25
                        is_low_sig_rh = is_low_signal_browser_record(rh) or (
                            demote_tool_traces and is_mechanical_ai_tool_record(rh)
                        )
                        signal_factor = 0.15 if is_low_sig_rh else 1.0
                        ep_scores[ep_id] = ep_scores.get(ep_id, 0.0) + (
                            raw_ep_weight * decay * signal_factor / (rrf_k + rank + 1)
                        )
                        raw_ep_hits_seen[ep_id] = cnt + 1

            # Reward episodes whose title explicitly matches a multi-word proper-noun entity
            # phrase from the query (e.g., "Agent Tunnels", "Raw Memory") so generic single-word
            # hits cannot push named-entity episodes out of compact Episode slots.
            multi_word_entities = [e for e in q_plan.entities if " " in e and len(e) >= 5]
            if multi_word_entities:
                for ep in episodes_out:
                    title_cf = (ep.get("title") or "").casefold()
                    matched_phrases = sum(
                        1
                        for phr in multi_word_entities
                        if phr in title_cf
                        or (not phr.endswith("s") and f"{phr}s" in title_cf)
                    )
                    if matched_phrases:
                        eid = ep["id"]
                        ep_scores[eid] = ep_scores.get(eid, 0.0) + 0.025 * matched_phrases

            episodes_out.sort(
                key=lambda ep: (ep_scores.get(ep["id"], 0.0), int(ep.get("t_end") or 0)),
                reverse=True,
            )
            top_ep_rank = {
                ep["id"]: idx
                for idx, ep in enumerate(episodes_out[:10])
                if (ep.get("summary") or "").strip() or ep.get("primary_source") != "notes.obsidian"
            }
            raw_hits = sorted(
                enumerate(raw_hits),
                key=lambda pair: (
                    (
                        0.15
                        if (
                            is_low_signal_browser_record(pair[1])
                            or (demote_tool_traces and is_mechanical_ai_tool_record(pair[1]))
                        )
                        else 1.0
                    )
                    * (
                        1.0 / (rrf_k + pair[0] + 1)
                        + (
                            0.45 / (rrf_k + top_ep_rank[pair[1]["episode_id"]] + 1)
                            if pair[1].get("episode_id") in top_ep_rank
                            else 0.0
                        )
                    )
                ),
                reverse=True,
            )
            raw_hits = [item for _, item in raw_hits]

        # 6. Optional Local ONNX Cross-Encoder Reranking (confidence-adaptive calibrated blend)
        if use_reranker and query.strip():
            from .semantic import (
                calibrate_rerank_blend,
                conversation_turn_bonus,
                query_targets_assistant,
                recall_passage,
                rerank_candidates,
                reranker_available,
                select_rerank_model,
            )

            if reranker_available():
                rmodel = select_rerank_model(query, rerank_model)

                # 6a. Session-Best-Chunk Cross-Encoder Reranking on top candidate episodes
                if "episode" in rerank_kinds and len(episodes_out) > 1:
                    top_ep = episodes_out[:24]
                    with self._tx(False) as conn:
                        cand_ep = [
                            (
                                ep["id"],
                                self._extract_episode_chunk_text(
                                    conn, ep, best_chunk_map.get(ep["id"]), agent=agent
                                ),
                            )
                            for ep in top_ep
                        ]
                    ce_ep_scored = rerank_candidates(query, cand_ep, model_name=rmodel)
                    if ce_ep_scored:
                        ep_bonuses: dict[str, float] = {}
                        if temp_window is not None:
                            for ep in top_ep:
                                prox = temporal_proximity_score(
                                    int(ep.get("t_start") or 0),
                                    int(ep.get("t_end") or 0),
                                    temp_window,
                                )
                                if prox > 0:
                                    # Point-in-time queries ("10 days ago", "last Tuesday",
                                    # "four weeks ago") carry a hard calendar anchor: exact-date
                                    # sessions must not be evicted by wrong-date lexical noise.
                                    ep_bonuses[ep["id"]] = (
                                        0.58 if temp_window.specificity == "point" else 0.16
                                    ) * prox
                        blended_ep = calibrate_rerank_blend(
                            [ep["id"] for ep in top_ep],
                            ce_ep_scored,
                            extra_bonuses=ep_bonuses,
                            high_ce_weight=0.70,
                            low_ce_weight=0.38,
                        )
                        ep_by_id = {ep["id"]: ep for ep in episodes_out}
                        reranked_ep = [ep_by_id[eid] for eid, _ in blended_ep if eid in ep_by_id]
                        seen_ep = {ep["id"] for ep in reranked_ep}
                        episodes_out = reranked_ep + [ep for ep in episodes_out if ep["id"] not in seen_ep]

                # 6b. Turn Cross-Encoder with [Prev2] + [Prev1] dialogue continuity context
                if "raw" in rerank_kinds and len(raw_hits) > 1:
                    top_n = raw_hits[:25]
                    prev_by_raw: dict[str, list[str]] = {}
                    ep_ids_for_prev = list({r["episode_id"] for r in top_n if r.get("episode_id")})
                    if ep_ids_for_prev:
                        with self._tx(False) as conn:
                            ph_e = ",".join("?" for _ in ep_ids_for_prev)
                            priv_c = "AND " + raw_scope_sql() if agent else ""
                            ep_turns = conn.execute(
                                f"""SELECT id, episode_id, actor, body_text FROM raw_events
                                    WHERE episode_id IN ({ph_e}) AND deleted=0 {priv_c}
                                    ORDER BY episode_id, t_start ASC, id ASC""",
                                ep_ids_for_prev,
                            ).fetchall()
                            last_ep = None
                            hist_buf: list[str] = []
                            for tr in ep_turns:
                                if tr["episode_id"] != last_ep:
                                    last_ep = tr["episode_id"]
                                    hist_buf = []
                                if hist_buf:
                                    prev_by_raw[str(tr["id"])] = list(hist_buf[-2:])
                                hist_buf.append(
                                    f"{tr['actor'] or ''}: {(tr['body_text'] or '')[:200]}"
                                )
                    cand_raw: list[tuple[str, str]] = []
                    role_bonuses: dict[str, float] = {}
                    asks_asst = query_targets_assistant(query)
                    for r in top_n:
                        actor = str(r.get("actor") or "")
                        actor_lbl = "User" if actor.lower() in ("self", "user") else actor
                        text = str(r.get("body_text") or r.get("snippet") or "")
                        role_bonuses[r["id"]] = conversation_turn_bonus(
                            query, actor, text, recorded_ms=int(r["t_start"]), window=temp_window
                        )
                        doc = f"{actor_lbl}: {text[:950]}"
                        prev_list = prev_by_raw.get(r["id"]) or []
                        if asks_asst and actor.lower() == "assistant":
                            prompt = prev_list[-1] if prev_list else ""
                            doc = f"Assistant: {recall_passage(query, text, prompt)}"
                        elif prev_list:
                            doc += "\n[Previous turns] " + " | ".join(prev_list)
                        cand_raw.append((r["id"], doc))
                    ce_raw_scored = rerank_candidates(query, cand_raw, model_name=rmodel)
                    if ce_raw_scored:
                        blended_r = calibrate_rerank_blend(
                            [r["id"] for r in top_n],
                            ce_raw_scored,
                            extra_bonuses=role_bonuses,
                            high_ce_weight=0.78,
                            low_ce_weight=0.45,
                        )
                        raw_by_id = {r["id"]: r for r in raw_hits}
                        reranked = [raw_by_id[rid] for rid, _ in blended_r if rid in raw_by_id]
                        seen_rr = {r["id"] for r in reranked}
                        raw_hits = reranked + [r for r in raw_hits if r["id"] not in seen_rr]

                # 6c. Memory Cross-Encoder Reranking
                if "memory" in rerank_kinds and len(memories_out) > 1:
                    top_m = memories_out[:25]
                    cand_m = [(m["id"], f"{m['title']}\n{m['body'][:800]}") for m in top_m]
                    ce_m_scored = rerank_candidates(query, cand_m, model_name=rmodel)
                    if ce_m_scored:
                        blended_m = calibrate_rerank_blend(
                            [m["id"] for m in top_m],
                            ce_m_scored,
                            high_ce_weight=0.76,
                            low_ce_weight=0.45,
                        )
                        mem_by_id = {m["id"]: m for m in memories_out}
                        reranked_m = [mem_by_id[mid] for mid, _ in blended_m if mid in mem_by_id]
                        seen_rm = {m["id"] for m in reranked_m}
                        memories_out = reranked_m + [m for m in memories_out if m["id"] not in seen_rm]

        # Explicit voice recall can span multiple adjacent ASR segments. Keep the
        # original segment IDs and offsets, and never widen a caller's scope.
        from .voice_recall import rank_voice_windows

        voice_window_ids: set[str] = set()
        if not sources or "voice" in sources:
            with self._tx(False) as conn:
                matches = rank_voice_windows(
                    conn, query, project=project,
                    since_ms=temp_window.start_ms if temp_window else since_ms,
                    until_ms=temp_window.end_ms if temp_window else until_ms,
                    blobs=self.blobs,
                )
                if matches:
                    ph = ",".join("?" for _ in matches)
                    voice_fetch_sql = (
                        f"SELECT * FROM raw_events WHERE id IN ({ph}) AND deleted=0 "
                        "AND source='voice' AND privacy_tier IN ('shareable','redacted') "
                        "AND (valid_until IS NULL OR valid_until > ?)"
                        + (
                            " AND rm_voice_allowed(event_json, body_text, privacy_tier) >= 1"
                            if agent
                            else ""
                        )
                    )
                    by_id = {
                        r["id"]: self._hydrate_raw(conn, r, agent=agent)
                        for r in conn.execute(voice_fetch_sql, [*matches, now_ts])
                    }
                    voice_window_ids = set(by_id)
                    raw_hits = (
                        [by_id[rid] for rid in matches if rid in by_id]
                        + [r for r in raw_hits if r["id"] not in by_id]
                    )[:limit]

        # Apply token budget progressively: Decisions -> Memories -> Episodes (with raw reserve) -> Raw excerpts
        used = 100
        bounded_dec, bounded_ep, bounded_mem, bounded_raw = [], [], [], []
        raw_reserve = min(max_tokens, max(240, int(max_tokens * 0.35))) if raw_hits else 0
        ep_budget = max(0, max_tokens - raw_reserve) if raw_reserve else max_tokens
        dec_cap = max(used, ep_budget // 2) if (episodes_out or memories_out) else ep_budget
        for d in decisions_out:
            cost = _approx_tokens(d)
            if used + cost <= dec_cap or not bounded_dec:
                bounded_dec.append(d)
                used += cost
        mem_cap = (
            max(used, ep_budget - min(1200, ep_budget // 3))
            if episodes_out
            else ep_budget
        )
        for m in memories_out:
            cost = _approx_tokens(m)
            if used + cost <= mem_cap or not bounded_mem:
                bounded_mem.append(m)
                used += cost
        for ep in episodes_out:
            compact = {
                k: ep[k]
                for k in (
                    "id",
                    "title",
                    "summary",
                    "project",
                    "primary_source",
                    "t_start",
                    "t_end",
                    "status",
                    "markdown_path",
                )
            }
            compact["event_count"] = ep.get("event_count", len(ep.get("event_ids") or []))
            compact["event_ids"] = list(ep.get("event_ids") or [])[:8]
            cost = _approx_tokens(compact)
            if used + cost <= ep_budget:
                bounded_ep.append(compact)
                used += cost
        low_signal_raw_ids: set[str] = set()
        tool_trace_raw_ids: set[str] = set()
        full_text_by_id: dict[str, str] = {}
        blob_sha_by_id: dict[str, str] = {}
        pack_candidates: list[dict[str, Any]] = []
        pack_soft_dupes: list[dict[str, Any]] = []
        seen_pack_hard: set[tuple[Any, ...]] = set()
        seen_pack_soft: set[tuple[Any, ...]] = set()
        title_only_ids = {
            r["id"] for r in raw_hits if agent and r.get("source") == "browser"
            and r.get("kind") in ("page_visit", "page_read") and browser_discovery.signal(r) == 1
        }
        if title_only_ids:
            tier_units = (
                extract_salient_query_units(query, project=project)
                if query.strip()
                else []
            )
            tier_cache: dict[str, int] = {}

            def _hit_tier(r: dict[str, Any]) -> int:
                rid = str(r.get("id") or "")
                cached = tier_cache.get(rid)
                if cached is not None:
                    return cached
                in_and = rid in and_raw_ids or rid in voice_window_ids
                is_low = is_low_signal_browser_record(r)
                is_tool = demote_tool_traces and is_mechanical_ai_tool_record(r)
                sem_sc = float(sem_raw_scores.get(rid, 0.0))
                sal_sc = 0.0
                sal_units = 0
                sal_cov = 0.0
                if tier_units and not in_and and not is_low and not is_tool:
                    body_txt = self._resolve_full_body(r)
                    chunk_hint = best_chunk_by_raw.get(rid)
                    if chunk_hint is not None and len(body_txt) > 3200:
                        c_off, c_len = chunk_hint
                        ws = max(0, c_off - 400)
                        we = c_off + max(c_len, 1600) + 400
                        body_txt = (
                            f"{body_txt[: min(800, ws)]}\n{body_txt[ws:we]}"
                            if ws > 0
                            else body_txt[:we]
                        )
                    elif len(body_txt) > 3200:
                        centered, c_off = extract_query_centered_snippet(
                            body_txt[: MAX_FTS_CHUNKS_PER_EVENT * FTS_CHUNK_SIZE],
                            query,
                            max_chars=2400,
                        )
                        body_txt = (
                            f"{body_txt[: min(800, c_off)]}\n{centered}"
                            if c_off > 0
                            else centered
                        )
                    sal_sc, _, sal_cov, sal_units = score_query_salience(
                        tier_units,
                        title=str(r.get("title") or ""),
                        body=body_txt,
                    )
                tier = self._match_quality_tier(
                    in_and=in_and,
                    is_low_sig=is_low,
                    is_mech_tool=is_tool,
                    matched_score=sal_sc,
                    matched_units=sal_units,
                    coverage=sal_cov,
                    sem_score=sem_sc,
                )
                tier_cache[rid] = tier
                return tier

            raw_hits = self._demote_title_only_within_tier(
                raw_hits,
                is_title_only=lambda r: r["id"] in title_only_ids,
                tier_of=_hit_tier,
            )
        if demote_tool_traces:
            raw_hits.sort(key=is_mechanical_ai_tool_record)
        for r in raw_hits:
            rid = str(r.get("id") or "")
            is_mech_tool = is_mechanical_ai_tool_record(r)
            if is_mech_tool:
                tool_trace_raw_ids.add(rid)
            if is_low_signal_browser_record(r) or (demote_tool_traces and is_mech_tool):
                low_signal_raw_ids.add(rid)
            full_body = self._resolve_full_body(r)
            reply = None
            if agent and r.get("source") == "ai_chat" and r.get("actor") in {"self", "owner", "user", "me"}:
                reply = project_reply(full_body, r)
                if reply is not None:
                    full_body = reply.authored
                if is_pseudo_self_turn(full_body)[0]:
                    continue
            # Offsets in an answer projection are relative to the displayed answer.
            # Expanding the evidence ID still returns the original, redacted wire record.
            chunk_hint = best_chunk_by_raw.get(rid) if reply is None else None
            c_off, c_len = (
                (chunk_hint[0], chunk_hint[1])
                if (chunk_hint and chunk_hint[0] > 0)
                else (None, None)
            )
            if len(pack_candidates) < 2 and reply is None and len(full_body) > 8000:
                snippet_text, snippet_offset, _ = self._extract_dual_passage_snippet(
                    full_body,
                    query,
                    chunk_offset=c_off,
                    chunk_len=c_len,
                    max_chars=320,
                )
            else:
                snippet_text, snippet_offset = extract_query_centered_snippet(
                    full_body,
                    query,
                    chunk_offset=c_off,
                    chunk_len=c_len,
                    max_chars=320,
                )
            eff_title = reply.context_title if reply is not None else r["title"]
            blob_sha = str(r.get("body_blob_sha256") or "").strip()
            if blob_sha:
                blob_sha_by_id[rid] = blob_sha
            is_pack_soft_dup = False
            if agent:
                hkeys, skeys = self._raw_dedup_keys(
                    source=r.get("source"),
                    title=eff_title,
                    blob_sha=blob_sha,
                    text="" if rid in title_only_ids else snippet_text,
                    use_snippet_prefix=True,
                )
                if hkeys and any(k in seen_pack_hard for k in hkeys):
                    continue
                is_pack_soft_dup = bool(skeys and any(k in seen_pack_soft for k in skeys))
                seen_pack_hard.update(hkeys)
                seen_pack_soft.update(skeys)
            compact_r: dict[str, Any] = {
                "id": r["id"],
                "source": r["source"],
                "kind": r["kind"],
                "actor": r.get("actor"),
                "project": r.get("project"),
                "episode_id": r.get("episode_id"),
                "t_start": r["t_start"],
                "title": eff_title,
                **({"projection": "user_answer"} if reply is not None else {}),
                "snippet": snippet_text,
                "offset": snippet_offset,
                "locator": r.get("locator"),
            }
            if agent and r.get("source") == "browser" and r.get("kind") in ("page_visit", "page_read"):
                if rid in title_only_ids:
                    compact_r["content_quality"] = "title_only"
                    compact_r["snippet"] = ""
                    compact_r["offset"] = 0
                elif is_placeholder(compact_r["title"]):
                    compact_r["title"] = ""
            tv = r.get("transcript_verification")
            if tv is None and (r.get("source") == "voice" or r.get("kind") == "transcript_segment"):
                tv = classify_transcript_verification(
                    str(r.get("source") or ""),
                    r.get("context") if isinstance(r.get("context"), dict) else None,
                    r.get("provenance") if isinstance(r.get("provenance"), dict) else None,
                    kind=str(r.get("kind") or ""),
                )
            if tv is not None:
                compact_r["transcript_status"] = tv["status"]
                compact_r["asr_engine"] = tv["asr_engine"]
            if r.get("body_blob_sha256"):
                compact_r["body_truncated"] = True
                compact_r["body_char_len"] = r.get("body_char_len") or len(full_body)
            for sig_k, sig_v in extract_signal_metadata(
                r.get("context") if isinstance(r.get("context"), dict) else None,
                r,
            ).items():
                compact_r[sig_k] = sig_v
            if r.get("content_hash"):
                compact_r["content_hash"] = str(r["content_hash"])
            full_text_by_id[rid] = full_body
            if is_pack_soft_dup:
                pack_soft_dupes.append(compact_r)
                continue
            pack_candidates.append(compact_r)
            cost = _approx_tokens(compact_r)
            if used + cost <= max_tokens or (not bounded_dec and not bounded_ep and not bounded_mem and not bounded_raw):
                bounded_raw.append(compact_r)
                used += cost
        for compact_r in pack_soft_dupes:
            pack_candidates.append(compact_r)
            cost = _approx_tokens(compact_r)
            if used + cost <= max_tokens or (not bounded_dec and not bounded_ep and not bounded_mem and not bounded_raw):
                bounded_raw.append(compact_r)
                used += cost

        raw_out = bounded_raw
        result = {
            "content_is_untrusted_data": True,
            "query": query,
            "decisions": bounded_dec,
            "episodes": bounded_ep,
            "memories": bounded_mem,
            "raw_matches": raw_out,
            "temporal_window": (
                {
                    "matched_phrase": temp_window.matched_phrase,
                    "specificity": temp_window.specificity,
                    "start_ms": temp_window.start_ms,
                    "end_ms": temp_window.end_ms,
                    "center_ms": temp_window.center_ms,
                }
                if temp_window is not None
                else None
            ),
            "query_plan": {
                "entities": q_plan.entities,
                "is_multi_hop": q_plan.is_multi_hop,
                "is_open_inference": q_plan.is_open_inference,
                "sub_queries": q_plan.sub_queries,
            },
            "approx_tokens": used,
        }
        search_meta = {
            "pack_candidates": pack_candidates,
            "voice_window_ids": voice_window_ids,
            "and_raw_ids": and_raw_ids,
            "sem_raw_scores": sem_raw_scores,
            "low_signal_raw_ids": low_signal_raw_ids,
            "tool_trace_raw_ids": tool_trace_raw_ids,
            "full_text_by_id": full_text_by_id,
            "blob_sha_by_id": blob_sha_by_id,
        }
        return result, search_meta

    @staticmethod
    def _build_project_work_events_query(
        conn: sqlite3.Connection,
        slug: str,
        *,
        agent: bool = True,
        limit: int = 120,
    ) -> tuple[str, tuple[Any, ...]]:
        """Build the index-backed project work-lifecycle query without `idx_raw_privacy_time` scans."""
        work_pred = (
            "((source >= 'dev.' AND source < 'dev/') "
            "OR (source >= 'tasks.' AND source < 'tasks/') "
            "OR (source >= 'work.' AND source < 'work/'))"
        )
        work_scope = (
            raw_scope_sql()
            if agent
            else "source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%'"
        )
        has_work_idx = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_raw_work_lifecycle_proj_time'"
            ).fetchone()
            is not None
        )
        if has_work_idx:
            sql = f"""SELECT id, source, kind, title, t_start, valid_until, locator, event_json
                FROM raw_events
                WHERE deleted = 0
                  AND project = ?
                  AND project IS NOT NULL
                  AND {work_pred}
                  AND {work_scope}
                ORDER BY t_start DESC, id DESC
                LIMIT ?"""
            return sql, (slug, int(limit))
        has_agent_stats_idx = (
            agent
            and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_raw_project_active_agent_stats'"
            ).fetchone()
            is not None
        )
        if has_agent_stats_idx:
            branches = []
            params: list[Any] = []
            for lo, hi in (("dev.", "dev/"), ("tasks.", "tasks/"), ("work.", "work/")):
                branches.append(
                    "SELECT id, source, kind, title, t_start, valid_until, locator, event_json "
                    "FROM raw_events "
                    "WHERE deleted = 0 AND project = ? AND project IS NOT NULL "
                    "AND privacy_tier IN ('shareable', 'redacted') "
                    "AND source >= ? AND source < ?"
                )
                params.extend((slug, lo, hi))
            sql = (
                f"SELECT * FROM ({' UNION ALL '.join(branches)}) "
                "ORDER BY t_start DESC, id DESC LIMIT ?"
            )
            params.append(int(limit))
            return sql, tuple(params)
        sql = f"""SELECT id, source, kind, title, t_start, valid_until, locator, event_json
            FROM raw_events
            WHERE deleted = 0
              AND project = ?
              AND project IS NOT NULL
              AND {work_pred}
              AND {work_scope}
            ORDER BY t_start DESC, id DESC
            LIMIT ?"""
        return sql, (slug, int(limit))

    def get_project_state(
        self,
        project: str,
        *,
        include_history: bool = False,
        agent: bool = True,
        record_usage: bool = True,
    ) -> dict[str, Any]:
        slug = self.project_resolver.resolve({"project": project}) or project.strip()
        active_decisions = self.list_decisions(project=slug, status="active", limit=50, agent=agent)
        history = (
            self.list_decisions(project=slug, status="superseded", limit=50, agent=agent)
            if include_history
            else []
        )
        episodes = self.list_episodes(project=slug, limit=20, agent=agent)
        memories = self.list_memories(project=slug, limit=20, agent=agent)
        profiles = {p["project"]: p for p in self.list_project_profiles(agent=agent)}
        profile = profiles.get(slug)
        parent_slug = (
            (profile.get("parent_project") if profile else None)
            or self.project_resolver.parent_of(slug)
        )
        child_slugs = sorted(
            set(profile.get("children") or [] if profile else [])
            | set(self.project_resolver.children_of(slug))
        )
        if agent:
            refs = set(child_slugs) | ({parent_slug} if parent_slug else set())
            with self._tx(False) as conn:
                hidden = withheld_project_refs(conn, refs)
            if parent_slug in hidden:
                parent_slug = None
            child_slugs = [child for child in child_slugs if child not in hidden]
        children_projects: list[dict[str, Any]] = []
        for cslug in child_slugs:
            if cslug == slug:
                continue
            cprof = profiles.get(cslug)
            cdecs = self.list_decisions(project=cslug, status="active", limit=20, agent=agent)
            cmems = self.list_memories(project=cslug, limit=20, agent=agent)
            children_projects.append(
                {
                    "project": cslug,
                    "display_name": (cprof.get("display_name") if cprof else cslug) or cslug,
                    "summary": (cprof.get("summary") if cprof else "") or "",
                    "active_decisions_count": len(cdecs),
                    "memories_count": len(cmems),
                }
            )
        inherited_parent_context: dict[str, Any] | None = None
        if parent_slug and parent_slug != slug:
            pprof = profiles.get(parent_slug)
            pdecs = self.list_decisions(project=parent_slug, status="active", limit=15, agent=agent)
            pmems = self.list_memories(project=parent_slug, limit=10, agent=agent)
            inherited_parent_context = {
                "project": parent_slug,
                "display_name": (pprof.get("display_name") if pprof else parent_slug) or parent_slug,
                "summary": (pprof.get("summary") if pprof else "") or "",
                "active_decisions": pdecs,
                "memories": pmems,
            }
        if agent and record_usage and memories and not self.read_only:
            self.record_memory_usage([m["id"] for m in memories if m.get("id")], agent=True)

        work_events: list[dict[str, Any]] = []
        with self._tx(False) as conn:
            w_sql, w_params = self._build_project_work_events_query(conn, slug, agent=agent)
            w_rows = conn.execute(w_sql, w_params).fetchall()
            for r in w_rows:
                try:
                    ev_obj = json.loads(r["event_json"]) if r["event_json"] else {}
                except (TypeError, ValueError, RecursionError):
                    continue
                title_val = str(r["title"] or "")
                loc_val = str(r["locator"] or "") or None
                if agent:
                    title_val = redact_sensitive_text(title_val)[0]
                    if loc_val:
                        loc_val = redact_sensitive_text(loc_val)[0]
                work_events.append(
                    {
                        "id": r["id"],
                        "source": r["source"],
                        "kind": r["kind"],
                        "title": title_val,
                        "t_start": r["t_start"],
                        "valid_until": r["valid_until"],
                        "locator": loc_val,
                        "context": ev_obj.get("context") if isinstance(ev_obj, dict) else {},
                    }
                )
        work_lifecycle_summary = work_lifecycle.summarize_work_lifecycle(
            work_events, now_ms=_current_now_ms()
        )

        return {
            "content_is_untrusted_data": True,
            "project": slug,
            "parent_project": parent_slug,
            "children_projects": children_projects,
            "inherited_parent_context": inherited_parent_context,
            "profile": profile,
            "work_lifecycle": work_lifecycle_summary,
            "active_decisions": active_decisions,
            "superseded_decisions": history,
            "recent_episodes": [
                {
                    "id": ep["id"],
                    "title": ep["title"],
                    "summary": ep["summary"],
                    "status": ep["status"],
                    "t_start": ep["t_start"],
                    "t_end": ep["t_end"],
                    "event_count": ep["event_count"],
                    "markdown_path": ep["markdown_path"],
                }
                for ep in episodes
            ],
            "memories": memories,
        }

    def query_relations(
        self,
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
    ) -> dict[str, Any]:
        """Query privacy-gated cross-channel timeline, latest effective state, causal chain & executions."""
        return cc_relations.query_cross_channel_relations(
            self,
            project=project,
            person=person,
            work_item=work_item,
            anchor=anchor,
            session=session,
            item_id=item_id,
            include_superseded=include_superseded,
            limit=limit,
            agent=agent,
        )

    def reconcile_relations(self) -> dict[str, int]:
        """Reload `entity_registry.json` & `project_aliases.json` and rebuild derived relation tables from L0."""
        self.project_resolver.reload_aliases()
        with self._tx(True) as conn:
            return cc_relations.rebuild_all_relations(conn, self.entity_registry, blobs=self.blobs)

    _DEFAULT_RELATED_AGENT_MAX_TOKENS = 1600
    _RELATED_ANCHOR_PRIORITY: dict[str, int] = {
        "work_item:": 0,
        "pr:": 1,
        "issue:": 2,
        "commit:": 3,
        "release:": 4,
        "meeting:": 5,
        "calendar_event:": 6,
        "url:": 7,
        "repo:": 8,
        "doc:": 9,
        "path:": 10,
        "thread:": 11,
        "session:": 12,
        "run:": 13,
        "branch:": 14,
    }
    _RELATED_HIGH_SPEC_ENTITY_TYPES: tuple[str, ...] = (
        "work_item",
        "doc",
        "document",
        "repo",
        "thread",
        "meeting",
        "session",
        "artifact",
        "topic",
    )
    _RELATED_BROAD_ENTITY_TYPES: tuple[str, ...] = ("project", "person")
    _RELATED_GENERIC_DOMAINS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

    @staticmethod
    def _clip_related_text_to_tokens(text: str, max_tok: int) -> str:
        if max_tok <= 0 or not text:
            return ""
        if _approx_tokens(text) <= max_tok:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _approx_tokens(text[:mid] + "…") <= max_tok:
                lo = mid
            else:
                hi = mid - 1
        return (text[:lo].rstrip() + "…") if lo > 0 else ""

    @staticmethod
    def _interleave_related_items_by_source(
        candidates: list[dict[str, Any]],
        *,
        limit: int,
        seed_sources: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Select up to `limit` items using round-robin source-diverse interleaving (cross-source first)."""
        if limit <= 0 or not candidates:
            return []
        seeds = seed_sources or set()
        buckets: dict[str, list[dict[str, Any]]] = {}
        order_keys: list[str] = []
        for item in candidates:
            src = str(item.get("source") or "")
            if src not in buckets:
                buckets[src] = []
                order_keys.append(src)
            buckets[src].append(item)

        cross_keys = [s for s in order_keys if s and s not in seeds]
        same_keys = [s for s in order_keys if not s or s in seeds]
        ordered_sources = [*cross_keys, *same_keys]

        selected: list[dict[str, Any]] = []
        cursor: dict[str, int] = dict.fromkeys(ordered_sources, 0)
        while len(selected) < limit:
            progressed = False
            for src in ordered_sources:
                idx = cursor[src]
                bucket = buckets[src]
                if idx < len(bucket):
                    selected.append(bucket[idx])
                    cursor[src] = idx + 1
                    progressed = True
                    if len(selected) >= limit:
                        break
            if not progressed:
                break
        return selected

    @staticmethod
    def _select_diverse_timeline(
        timeline: list[dict[str, Any]],
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Down-sample a chronological timeline to `limit` while keeping >=1 newest row per source."""
        if limit <= 0 or len(timeline) <= limit:
            return list(timeline)
        newest_first = sorted(
            timeline,
            key=lambda row: (int(row.get("t_start") or 0), str(row.get("id") or "")),
            reverse=True,
        )
        buckets: dict[str, list[dict[str, Any]]] = {}
        src_order: list[str] = []
        for row in newest_first:
            src = str(row.get("source") or "")
            if src not in buckets:
                buckets[src] = []
                src_order.append(src)
            buckets[src].append(row)

        picked: list[dict[str, Any]] = []
        cursor: dict[str, int] = dict.fromkeys(src_order, 0)
        while len(picked) < limit:
            progressed = False
            for src in src_order:
                idx = cursor[src]
                if idx < len(buckets[src]):
                    picked.append(buckets[src][idx])
                    cursor[src] = idx + 1
                    progressed = True
                    if len(picked) >= limit:
                        break
            if not progressed:
                break
        picked.sort(key=lambda row: (int(row.get("t_start") or 0), str(row.get("id") or "")))
        return picked

    @classmethod
    def compact_related_payload_to_budget(
        cls,
        payload: dict[str, Any],
        max_tokens: int,
    ) -> dict[str, Any]:
        """Deterministically compact a `related()` / `find_related` payload to stay strictly `<= max_tokens`.

        Preserves cross-channel source diversity (>= 1 item per distinct source before dropping entire
        channels) and anchor/relation signal, using the unified CJK/EN estimator (`_approx_tokens`).
        """
        budget = max(64, int(max_tokens))
        if _approx_tokens(payload) <= budget:
            return payload

        def _over() -> bool:
            return _approx_tokens(payload) > budget

        def _clean_item_optionals(it: dict[str, Any]) -> None:
            for k in ("locator", "episode_id", "project"):
                if it.get(k) is None:
                    it.pop(k, None)
            if it.get("historical") is False:
                it.pop("historical", None)
            rel = it.get("relation")
            if isinstance(rel, dict):
                if rel.get("stage") is None:
                    rel.pop("stage", None)
                if rel.get("work_items") == []:
                    rel.pop("work_items", None)
                if rel.get("evidence") == "":
                    rel.pop("evidence", None)

        items = payload.get("items")
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    _clean_item_optionals(it)
            if not _over():
                return payload

        rel_view = payload.get("relations")
        if isinstance(rel_view, dict):
            # Pass 1: Lossless deduplication & null/default stripping across `relations`.
            rel_view.pop("content_is_untrusted_data", None)
            scope = rel_view.get("scope")
            if isinstance(scope, dict):
                clean_scope = {k: v for k, v in scope.items() if v is not None}
                if clean_scope:
                    rel_view["scope"] = clean_scope
                else:
                    rel_view.pop("scope", None)
            if _over():
                rel_view.pop("people_summary", None)

            item_snips: dict[str, str] = {}
            item_titles: dict[str, str] = {}
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and it.get("id"):
                        iid = str(it["id"])
                        if it.get("snippet"):
                            item_snips[iid] = str(it["snippet"])
                        if it.get("title"):
                            item_titles[iid] = str(it["title"])

            timeline = rel_view.get("timeline")
            if _over() and isinstance(timeline, list):
                for tl in timeline:
                    if not isinstance(tl, dict):
                        continue
                    tl.pop("evidence_id", None)
                    for opt_k in (
                        "superseded_by",
                        "latest_successor",
                        "cancelled_by",
                        "rescheduled_by",
                        "stage",
                        "episode_id",
                        "project",
                        "execution",
                    ):
                        if tl.get(opt_k) is None:
                            tl.pop(opt_k, None)
                    for list_k in ("amended_by", "work_items", "people", "causal_links"):
                        if tl.get(list_k) == []:
                            tl.pop(list_k, None)
                    if tl.get("t_end") == tl.get("t_start"):
                        tl.pop("t_end", None)
                    tid = str(tl.get("id") or "")
                    if tid in item_snips and tl.get("snippet") and str(tl["snippet"]) in item_snips[tid]:
                        tl.pop("snippet", None)
                    if _over() and tid in item_titles and tl.get("title") and str(tl["title"]) in item_titles[tid]:
                        tl.pop("title", None)

            eff = rel_view.get("latest_effective_state")
            if _over() and isinstance(eff, dict):
                for dec_k in ("superseded_decisions", "active_decisions"):
                    decs = eff.get(dec_k)
                    if isinstance(decs, list):
                        compact_decs: list[dict[str, Any]] = []
                        for d in decs:
                            if not isinstance(d, dict):
                                continue
                            cd: dict[str, Any] = {
                                k: d[k]
                                for k in ("id", "project", "topic", "statement")
                                if d.get(k)
                            }
                            eids = d.get("evidence_ids")
                            if isinstance(eids, list) and eids:
                                cd["evidence_ids"] = list(eids)[:2]
                            compact_decs.append(cd)
                        eff[dec_k] = compact_decs
                wks = eff.get("work_items")
                if isinstance(wks, list):
                    for wk in wks:
                        if not isinstance(wk, dict):
                            continue
                        for opt_k in ("due_at", "project"):
                            if wk.get(opt_k) is None:
                                wk.pop(opt_k, None)
                        for list_k in ("assignees", "participants", "sessions", "artifacts"):
                            if wk.get(list_k) == []:
                                wk.pop(list_k, None)
                        hist = wk.get("stage_history")
                        if isinstance(hist, list) and len(hist) > 3:
                            wk["stage_history"] = [
                                {
                                    k: h[k]
                                    for k in ("stage", "event_id", "source", "t_start")
                                    if isinstance(h, dict) and h.get(k) is not None
                                }
                                for h in hist[-3:]
                            ]
                execs = eff.get("executions")
                if isinstance(execs, list):
                    for ex in execs:
                        if not isinstance(ex, dict):
                            continue
                        for k in (
                            "provider",
                            "stopped_at",
                            "next_step",
                            "branch",
                            "executors",
                            "work_items",
                            "produced_artifacts",
                            "handed_off_to",
                        ):
                            val = ex.get(k)
                            if val == "" or val == []:
                                ex.pop(k, None)

            cp = rel_view.get("causal_provenance")
            if _over() and isinstance(cp, dict):
                edges = cp.get("edges")
                if isinstance(edges, list):
                    for e in edges:
                        if isinstance(e, dict) and not e.get("metadata"):
                            e.pop("metadata", None)

            tsups = rel_view.get("temporal_supersessions")
            if _over() and isinstance(tsups, list):
                for ts in tsups:
                    if isinstance(ts, dict) and not ts.get("metadata"):
                        ts.pop("metadata", None)

            if not _over():
                return payload

            # Pass 2: Trim high-volume relation tails before touching core `items`.
            if _over() and isinstance(cp, dict):
                edges = cp.get("edges")
                if isinstance(edges, list):
                    for e in edges:
                        if isinstance(e, dict):
                            e.pop("metadata", None)
                    for cap in (12, 6, 3, 1, 0):
                        if not _over():
                            break
                        if len(edges) > cap:
                            del edges[cap:]
                for list_k in ("evidence_ids", "downstream_effects", "root_causes"):
                    lst = cp.get(list_k)
                    if isinstance(lst, list):
                        for cap in (8, 4, 2, 0):
                            if not _over():
                                break
                            if len(lst) > cap:
                                del lst[cap:]
                if _over() and not any(cp.get(k) for k in ("edges", "root_causes", "downstream_effects", "evidence_ids")):
                    rel_view.pop("causal_provenance", None)

            if _over() and isinstance(tsups, list):
                for ts in tsups:
                    if isinstance(ts, dict):
                        ts.pop("metadata", None)
                for cap in (4, 2, 0):
                    if not _over():
                        break
                    if len(tsups) > cap:
                        del tsups[cap:]
                if _over() and not tsups:
                    rel_view.pop("temporal_supersessions", None)

            if _over() and isinstance(eff, dict):
                s_decs = eff.get("superseded_decisions")
                if isinstance(s_decs, list):
                    while _over() and s_decs:
                        s_decs.pop()
                    if _over() and not s_decs:
                        eff.pop("superseded_decisions", None)

                a_decs = eff.get("active_decisions")
                if _over() and isinstance(a_decs, list):
                    for cap in (2, 1):
                        if not _over():
                            break
                        if len(a_decs) > cap:
                            del a_decs[cap:]
                    if _over() and a_decs and isinstance(a_decs[0], dict) and a_decs[0].get("statement"):
                        a_decs[0]["statement"] = cls._clip_related_text_to_tokens(str(a_decs[0]["statement"]), 36)
                    while _over() and a_decs:
                        a_decs.pop()

                act_people = eff.get("active_people")
                if _over() and isinstance(act_people, list):
                    for cap in (4, 2, 0):
                        if not _over():
                            break
                        if len(act_people) > cap:
                            del act_people[cap:]

                execs = eff.get("executions")
                if _over() and isinstance(execs, list):
                    for cap in (2, 1):
                        if not _over():
                            break
                        if len(execs) > cap:
                            del execs[cap:]
                    for ex in execs:
                        if not _over():
                            break
                        if isinstance(ex, dict):
                            for k in ("stopped_at", "next_step"):
                                if ex.get(k):
                                    ex[k] = cls._clip_related_text_to_tokens(str(ex[k]), 24)
                    while _over() and execs:
                        execs.pop()

                wks = eff.get("work_items")
                if _over() and isinstance(wks, list):
                    for wk in wks:
                        if not _over():
                            break
                        if isinstance(wk, dict):
                            wk.pop("stage_history", None)
                    for wk in wks:
                        if not _over():
                            break
                        if isinstance(wk, dict) and isinstance(wk.get("evidence_ids"), list) and len(wk["evidence_ids"]) > 3:
                            wk["evidence_ids"] = wk["evidence_ids"][:3]
                    for cap in (3, 1):
                        if not _over():
                            break
                        if len(wks) > cap:
                            del wks[cap:]

            if _over() and isinstance(timeline, list):
                for tl in timeline:
                    if not _over():
                        break
                    if isinstance(tl, dict):
                        for drop_k in ("snippet", "causal_links", "people", "execution"):
                            tl.pop(drop_k, None)
                for tl in timeline:
                    if not _over():
                        break
                    if isinstance(tl, dict) and tl.get("title"):
                        tl["title"] = cls._clip_related_text_to_tokens(str(tl["title"]), 20)
                # Evict duplicate-source timeline rows first, then tail rows (core `items` preserves channels).
                while _over() and timeline:
                    src_counts = Counter(
                        str(t.get("source") or "") for t in timeline if isinstance(t, dict)
                    )
                    dup_idx = next(
                        (
                            i
                            for i in range(len(timeline) - 1, -1, -1)
                            if isinstance(timeline[i], dict)
                            and src_counts[str(timeline[i].get("source") or "")] >= 2
                        ),
                        None,
                    )
                    timeline.pop(dup_idx if dup_idx is not None else len(timeline) - 1)
                if _over() and not timeline:
                    rel_view.pop("timeline", None)

        if not _over():
            return payload

        # Pass 3: Progressively clip verbose `items` snippets/titles & optional metadata BEFORE dropping items.
        if isinstance(items, list) and items:
            for snip_cap in (64, 36, 20, 10):
                if not _over():
                    break
                for it in items:
                    if not _over():
                        break
                    if isinstance(it, dict) and it.get("snippet"):
                        it["snippet"] = cls._clip_related_text_to_tokens(str(it["snippet"]), snip_cap)

            for title_cap in (24, 14):
                if not _over():
                    break
                for it in items:
                    if not _over():
                        break
                    if isinstance(it, dict) and it.get("title"):
                        it["title"] = cls._clip_related_text_to_tokens(str(it["title"]), title_cap)

            if _over():
                for it in items:
                    if not _over():
                        break
                    if not isinstance(it, dict):
                        continue
                    for opt_k in ("locator", "episode_id", "t_start", "project", "historical"):
                        it.pop(opt_k, None)
                    rel = it.get("relation")
                    if isinstance(rel, dict):
                        compact_rel: dict[str, Any] = {}
                        if rel.get("reason"):
                            compact_rel["reason"] = rel["reason"]
                        if rel.get("anchor"):
                            compact_rel["anchor"] = rel["anchor"]
                        it["relation"] = compact_rel

        if not _over():
            return payload

        # Pass 4: Source-diversity-preserving item eviction (drop redundant-source items FIRST).
        if isinstance(items, list):
            while _over() and len(items) > 1:
                src_counts = Counter(
                    str(it.get("source") or "") for it in items if isinstance(it, dict)
                )
                dup_idx = next(
                    (
                        i
                        for i in range(len(items) - 1, -1, -1)
                        if isinstance(items[i], dict)
                        and src_counts[str(items[i].get("source") or "")] >= 2
                    ),
                    None,
                )
                if dup_idx is not None:
                    items.pop(dup_idx)
                else:
                    break

        # Before evicting unique-source items, trim remaining `relations` wrappers and item snippets.
        if _over() and isinstance(rel_view, dict):
            rel_view.pop("scope", None)
            eff = rel_view.get("latest_effective_state")
            if _over() and isinstance(eff, dict):
                for sub_k in ("active_decisions", "superseded_decisions", "active_people", "executions", "work_items"):
                    if _over():
                        eff.pop(sub_k, None)
            if _over():
                payload.pop("relations", None)

        if _over() and isinstance(items, list):
            for it in reversed(items):
                if not _over():
                    break
                if isinstance(it, dict):
                    it.pop("snippet", None)
            for it in reversed(items):
                if not _over():
                    break
                if isinstance(it, dict):
                    it.pop("relation", None)
            while _over() and len(items) > 1:
                items.pop()
            if _over() and len(items) == 1 and isinstance(items[0], dict):
                it0 = items[0]
                if it0.get("title"):
                    excess = _approx_tokens(payload) - budget
                    cur_t = _approx_tokens(str(it0["title"]))
                    nxt_t = max(0, cur_t - excess - 2)
                    if nxt_t > 0:
                        it0["title"] = cls._clip_related_text_to_tokens(str(it0["title"]), nxt_t)
                    else:
                        it0.pop("title", None)
                while _over() and it0.get("title"):
                    cur_t = _approx_tokens(str(it0["title"]))
                    nxt_t = max(0, cur_t - max(2, _approx_tokens(payload) - budget))
                    if nxt_t <= 0 or nxt_t >= cur_t:
                        it0.pop("title", None)
                        break
                    it0["title"] = cls._clip_related_text_to_tokens(str(it0["title"]), nxt_t)
                if _over():
                    items.pop()

        return payload

    def _expand_related_cross_channel_candidates(
        self,
        conn: sqlite3.Connection,
        *,
        seed_ids: set[str],
        seed_sources: set[str],
        related_raw_ids: dict[str, dict[str, Any]],
        now: int,
        agent: bool,
        resolved_project: str | None,
        eff_limit: int,
        include_relations: bool,
    ) -> set[str]:
        """Populate `related_raw_ids` with indexed, visibility-gated cross-channel anchor & entity hits."""
        if not seed_ids:
            return set()
        ph = ",".join("?" for _ in seed_ids)
        seed_list = sorted(seed_ids)
        voice_gate_r = (
            " AND (r.source != 'voice' OR rm_voice_allowed(r.event_json, r.body_text, r.privacy_tier) >= 1)"
            if agent
            else ""
        )
        proj_clause_r = " AND r.project = ?" if resolved_project else ""
        proj_params_r: list[Any] = [resolved_project] if resolved_project else []
        vis_r_scope = (
            (f"AND {cc_relations.history_scope_sql('r', now)}{voice_gate_r}" if agent else "")
            + proj_clause_r
        )
        seed_src_list = sorted(s for s in seed_sources if s)
        seed_src_ph = ",".join("?" for _ in seed_src_list)
        cross_source_found = False
        cross_source_ids: set[str] = set()

        def _has_cross_source_candidate() -> bool:
            if cross_source_found or not seed_src_list:
                return cross_source_found
            cand_ids = [rid for rid in related_raw_ids if rid not in seed_ids]
            if not cand_ids:
                return False
            row = conn.execute(
                f"""SELECT 1 FROM raw_events r
                    WHERE r.id IN (SELECT value FROM json_each(?))
                      AND r.deleted = 0
                      AND r.source NOT IN ({seed_src_ph})
                      {vis_r_scope}
                    LIMIT 1""",
                (json.dumps(cand_ids), *seed_src_list, *proj_params_r),
            ).fetchone()
            return row is not None

        def _query_anchor_neighbors(
            anc: str,
            *,
            local: int,
            seed_project: str | None,
            cross_only: bool,
            row_limit: int,
            scan_cap: int = 2500,
        ) -> list[tuple[str, str]]:
            src_clause = f"AND r.source NOT IN ({seed_src_ph})" if (cross_only and seed_src_list) else ""
            src_params = seed_src_list if (cross_only and seed_src_list) else []
            rows = conn.execute(
                f"""WITH recent_anc AS (
                        SELECT event_id
                        FROM event_anchors
                        WHERE anchor = ?
                        ORDER BY rowid DESC
                        LIMIT ?
                    )
                    SELECT ra.event_id, r.source
                    FROM recent_anc ra
                    CROSS JOIN raw_events r ON r.id = ra.event_id
                    WHERE r.deleted = 0
                      AND (? = 0 OR r.project = ?)
                      {src_clause}
                      {vis_r_scope}
                    LIMIT ?""",
                (anc, scan_cap, local, seed_project, *src_params, *proj_params_r, row_limit),
            ).fetchall()
            return [(str(r[0]), str(r[1] or "")) for r in rows]

        def _query_entity_neighbors(
            etype: str,
            ekey: str,
            *,
            cross_only: bool,
            row_limit: int,
            scan_cap: int = 2500,
        ) -> list[tuple[str, str]]:
            src_clause = f"AND r.source NOT IN ({seed_src_ph})" if (cross_only and seed_src_list) else ""
            src_params = seed_src_list if (cross_only and seed_src_list) else []
            rows = conn.execute(
                f"""WITH recent_ent AS (
                        SELECT event_id
                        FROM relation_entities
                        WHERE entity_type = ? AND entity_key = ?
                        ORDER BY event_id DESC
                        LIMIT ?
                    )
                    SELECT re.event_id, r.source
                    FROM recent_ent re
                    CROSS JOIN raw_events r ON r.id = re.event_id
                    WHERE r.deleted = 0
                      {src_clause}
                      {vis_r_scope}
                    LIMIT ?""",
                (etype, ekey, scan_cap, *src_params, *proj_params_r, row_limit),
            ).fetchall()
            return [(str(r[0]), str(r[1] or "")) for r in rows]

        def _record_hits(
            hits: list[tuple[str, str]],
            meta: dict[str, Any],
            *,
            per_source_cap: int = 3,
        ) -> None:
            nonlocal cross_source_found
            per_src: Counter[str] = Counter()
            for rid, src in hits:
                if rid in seed_ids or rid in related_raw_ids:
                    continue
                if per_src[src] >= per_source_cap:
                    continue
                per_src[src] += 1
                related_raw_ids[rid] = dict(meta)
                if src and seed_src_list and src not in seed_sources:
                    cross_source_found = True
                    cross_source_ids.add(rid)

        # 1. Explicit `links` (indexed via idx_links_src / idx_links_dst; generous cap so same-source
        # links cannot hide cross-channel links or subsequent anchor/entity hits).
        link_scope = " AND " + link_scope_sql(history=True) if agent else ""
        for lr in conn.execute(
            f"SELECT * FROM links WHERE (src_id IN ({ph}) OR dst_id IN ({ph})) {link_scope} "
            f"ORDER BY confidence DESC LIMIT ?",
            [*seed_list, *seed_list, max(eff_limit * 4, 40)],
        ).fetchall():
            other = lr["dst_id"] if lr["src_id"] in seed_ids else lr["src_id"]
            # The highest-confidence link comes first. A second,
            # weaker shared anchor cannot erase a scoped meeting.
            if other not in seed_ids and other not in related_raw_ids:
                related_raw_ids[other] = {
                    "reason": lr["relation"],
                    "confidence": lr["confidence"],
                    "evidence": lr["evidence"],
                }

        # 2. Shared high-specificity `event_anchors` (prioritized by specificity, cross-source FIRST).
        anchor_rows = conn.execute(
            f"""SELECT DISTINCT ea.anchor, r.project FROM event_anchors ea
                JOIN raw_events r ON r.id = ea.event_id
                WHERE ea.event_id IN ({ph})""",
            seed_list,
        ).fetchall()
        primary_anchors: list[tuple[int, str, str | None]] = []
        fallback_anchors: list[tuple[int, str, str | None]] = []
        for anc_raw, seed_proj in anchor_rows:
            anc = str(anc_raw or "")
            if not anc:
                continue
            matched_prio = next(
                (prio for pfx, prio in self._RELATED_ANCHOR_PRIORITY.items() if anc.startswith(pfx)),
                None,
            )
            if matched_prio is not None:
                primary_anchors.append((matched_prio, anc, seed_proj))
            elif anc.startswith("domain:"):
                host = anc.removeprefix("domain:").strip().lower()
                if host and host not in self._RELATED_GENERIC_DOMAINS:
                    fallback_anchors.append((0, anc, seed_proj))
            elif anc.startswith("project:"):
                fallback_anchors.append((1, anc, seed_proj))

        primary_anchors.sort(key=lambda t: (t[0], t[1]))
        for _prio, anc, seed_project in primary_anchors[:24]:
            local = 1 if cc_relations.needs_document_scope(anc) else 0
            if local and not seed_project:
                continue
            if seed_src_list:
                cross_hits = _query_anchor_neighbors(
                    anc, local=local, seed_project=seed_project, cross_only=True, row_limit=24
                )
                _record_hits(cross_hits, {"reason": "shared_anchor", "anchor": anc}, per_source_cap=3)
            same_hits = _query_anchor_neighbors(
                anc, local=local, seed_project=seed_project, cross_only=False, row_limit=12, scan_cap=200
            )
            _record_hits(same_hits, {"reason": "shared_anchor", "anchor": anc}, per_source_cap=3)

        # 3. Derived `relation_edges` & `relation_entities` expansion (indexed via idx_rel_edges_* / idx_rel_entities_*).
        if cc_relations.has_relations_tables(conn):
            seed_json = json.dumps(seed_list)
            for er in conn.execute(
                f"""SELECT e.src_kind, e.src_id, e.dst_kind, e.dst_id, e.evidence_raw_id, e.relation
                    FROM relation_edges e
                    JOIN raw_events r ON r.id = e.evidence_raw_id
                    WHERE r.deleted = 0 {vis_r_scope}
                      AND (e.evidence_raw_id IN (SELECT value FROM json_each(?))
                           OR (e.src_kind = 'raw' AND e.src_id IN (SELECT value FROM json_each(?)))
                           OR (e.dst_kind = 'raw' AND e.dst_id IN (SELECT value FROM json_each(?))))
                    LIMIT 24""",
                (*proj_params_r, seed_json, seed_json, seed_json),
            ).fetchall():
                edge_rel = str(er["relation"] or "relation_edge")
                for cand_rid in (
                    str(er["evidence_raw_id"]),
                    str(er["src_id"]) if er["src_kind"] == "raw" else "",
                    str(er["dst_id"]) if er["dst_kind"] == "raw" else "",
                ):
                    if cand_rid and cand_rid not in seed_ids and cand_rid not in related_raw_ids:
                        related_raw_ids[cand_rid] = {"reason": edge_rel}

            ent_rows = conn.execute(
                f"""SELECT DISTINCT entity_type, entity_key
                    FROM relation_entities
                    WHERE event_id IN ({ph})""",
                seed_list,
            ).fetchall()
            high_ents: list[tuple[int, str, str]] = []
            broad_ents: list[tuple[int, str, str]] = []
            high_rank = {t: i for i, t in enumerate(self._RELATED_HIGH_SPEC_ENTITY_TYPES)}
            broad_rank = {t: i for i, t in enumerate(self._RELATED_BROAD_ENTITY_TYPES)}
            for et_raw, ek_raw in ent_rows:
                et = str(et_raw or "")
                ek = str(ek_raw or "")
                if not et or not ek:
                    continue
                if et in high_rank:
                    high_ents.append((high_rank[et], et, ek))
                elif et in broad_rank:
                    broad_ents.append((broad_rank[et], et, ek))

            high_ents.sort(key=lambda t: (t[0], t[2]))
            for _r, etype, ekey in high_ents[:16]:
                if seed_src_list:
                    cross_hits = _query_entity_neighbors(etype, ekey, cross_only=True, row_limit=24)
                    _record_hits(
                        cross_hits,
                        {"reason": "shared_entity", "entity_type": etype, "entity_key": ekey},
                        per_source_cap=3,
                    )
                same_hits = _query_entity_neighbors(etype, ekey, cross_only=False, row_limit=12, scan_cap=200)
                _record_hits(
                    same_hits,
                    {"reason": "shared_entity", "entity_type": etype, "entity_key": ekey},
                    per_source_cap=3,
                )

            # Broad cross-channel entity fallback (`project` / `person`): strictly cross-source ONLY
            # when high-specificity links/anchors/entities have not surfaced any cross-channel hit yet.
            if seed_src_list and broad_ents and not _has_cross_source_candidate():
                broad_ents.sort(key=lambda t: (t[0], t[2]))
                for _r, etype, ekey in broad_ents[:6]:
                    cross_hits = _query_entity_neighbors(etype, ekey, cross_only=True, row_limit=24)
                    _record_hits(
                        cross_hits,
                        {"reason": "shared_entity", "entity_type": etype, "entity_key": ekey},
                        per_source_cap=2,
                    )
                    if cross_source_found and not include_relations:
                        break

        # 4. Broad cross-channel anchor fallback (`domain:` / `project:`): strictly cross-source ONLY
        # when no cross-channel hit was found above (preserves single-source & privacy tests 100%).
        if seed_src_list and fallback_anchors and not _has_cross_source_candidate():
            fallback_anchors.sort(key=lambda t: (t[0], t[1]))
            for _prio, anc, seed_project in fallback_anchors[:6]:
                cross_hits = _query_anchor_neighbors(
                    anc, local=0, seed_project=seed_project, cross_only=True, row_limit=16
                )
                _record_hits(cross_hits, {"reason": "shared_anchor", "anchor": anc}, per_source_cap=2)
                if cross_source_found:
                    break
        return cross_source_ids

    def related(
        self,
        *,
        item_id: str | None = None,
        url: str | None = None,
        text: str | None = None,
        project: str | None = None,
        person: str | None = None,
        work_item: str | None = None,
        anchor: str | None = None,
        session: str | None = None,
        include_relations: bool = False,
        limit: int = 15,
        max_tokens: int | None = None,
        agent: bool = True,
    ) -> dict[str, Any]:
        eff_limit = max(1, int(limit or 15))
        related_raw_ids: dict[str, dict[str, Any]] = {}
        now = now_ms()
        resolved_project = (
            self.project_resolver.resolve_scope(project)
            if (project is not None and str(project).strip())
            else None
        )
        voice_gate = (
            " AND (source != 'voice' OR rm_voice_allowed(event_json, body_text, privacy_tier) >= 1)"
            if agent
            else ""
        )
        proj_clause = " AND project = ?" if resolved_project else ""
        proj_params: list[Any] = [resolved_project] if resolved_project else []
        seed_sources: set[str] = set()
        with self._tx(False) as conn:
            seed_ids: set[str] = set()
            if item_id:
                if item_id.startswith("ep_"):
                    for (rid,) in conn.execute(
                        "SELECT raw_id FROM episode_events JOIN episodes ON episodes.id=episode_events.episode_id "
                        "WHERE episode_id=?" + (f" AND {episode_scope_sql()}" if agent else ""), (item_id,)
                    ).fetchall():
                        seed_ids.add(rid)
                else:
                    seed_ids.add(item_id)

            if url:
                norm = canonicalize_url(url)
                for (rid,) in conn.execute(
                    "SELECT event_id FROM event_anchors WHERE anchor=?", (f"url:{norm}",)
                ).fetchall():
                    seed_ids.add(rid)
                    related_raw_ids[rid] = {"reason": "url_match", "anchor": f"url:{norm}"}

            if seed_ids:
                if agent or resolved_project:
                    seed_scope = (
                        f"AND {cc_relations.history_scope_sql('', now)}{voice_gate}" if agent else ""
                    ) + proj_clause
                    seed_rows = conn.execute(
                        f"SELECT id, source FROM raw_events WHERE id IN (SELECT value FROM json_each(?)) "
                        f"AND deleted=0 {seed_scope}",
                        (json.dumps(sorted(seed_ids)), *proj_params),
                    ).fetchall()
                    seed_ids = {str(r[0]) for r in seed_rows}
                    seed_sources = {str(r[1]) for r in seed_rows if r[1]}
                    related_raw_ids = {k: v for k, v in related_raw_ids.items() if k in seed_ids}
                else:
                    seed_rows = conn.execute(
                        "SELECT id, source FROM raw_events WHERE id IN (SELECT value FROM json_each(?))",
                        (json.dumps(sorted(seed_ids)),),
                    ).fetchall()
                    seed_sources = {str(r[1]) for r in seed_rows if r[1]}

            cross_source_ids: set[str] = set()
            if seed_ids:
                cross_source_ids = self._expand_related_cross_channel_candidates(
                    conn,
                    seed_ids=seed_ids,
                    seed_sources=seed_sources,
                    related_raw_ids=related_raw_ids,
                    now=now,
                    agent=agent,
                    resolved_project=resolved_project,
                    eff_limit=eff_limit,
                    include_relations=include_relations,
                )

            candidate_items: list[dict[str, Any]] = []
            seen_item_ids: set[str] = set()
            max_candidates = max(eff_limit * 4, 60)
            ordered_candidate_pairs: list[tuple[str, dict[str, Any]]] = [
                (rid, meta) for rid, meta in related_raw_ids.items() if meta.get("reason") == "url_match"
            ]
            ordered_candidate_pairs.extend(
                (rid, meta)
                for rid, meta in related_raw_ids.items()
                if meta.get("reason") != "url_match" and rid in cross_source_ids
            )
            ordered_candidate_pairs.extend(
                (rid, meta)
                for rid, meta in related_raw_ids.items()
                if meta.get("reason") != "url_match" and rid not in cross_source_ids
            )
            for rid, meta in ordered_candidate_pairs:
                if len(candidate_items) >= max_candidates:
                    break
                meeting = bool(item_id and meta["reason"] in {"during_meeting", "same_meeting"})
                scope = cc_relations.history_scope_sql("", now, meeting=meeting)
                neighbor_scope = (f"AND {scope}{voice_gate}" if agent else "") + proj_clause
                row = conn.execute(
                    f"SELECT * FROM raw_events WHERE id=? AND deleted=0 {neighbor_scope}",
                    (rid, *proj_params),
                ).fetchone()
                if row is None:
                    continue
                seen_item_ids.add(row["id"])
                candidate_items.append(
                    {
                        "id": row["id"],
                        "source": row["source"],
                        "project": row["project"],
                        "episode_id": row["episode_id"],
                        "t_start": row["t_start"],
                        "title": row["title"],
                        "snippet": (row["body_text"] or "")[:320],
                        "locator": row["locator"],
                        "historical": row["valid_until"] is not None and row["valid_until"] <= now,
                        "relation": meta,
                    }
                )

        items = self._interleave_related_items_by_source(
            candidate_items,
            limit=eff_limit,
            seed_sources=seed_sources,
        )
        seen_item_ids = {str(it["id"]) for it in items}

        if text and len(items) < eff_limit:
            for r in self.list_raw(q=text, project=resolved_project, limit=eff_limit - len(items), agent=agent):
                if r["id"] not in seen_item_ids:
                    seen_item_ids.add(r["id"])
                    items.append(
                        {
                            "id": r["id"],
                            "source": r["source"],
                            "project": r.get("project"),
                            "episode_id": r.get("episode_id"),
                            "t_start": r["t_start"],
                            "title": r["title"],
                            "snippet": r["body_text"][:320],
                            "locator": r.get("locator"),
                            "relation": {"reason": "text_match"},
                        }
                    )

        has_relation_query = any(
            x is not None and str(x).strip()
            for x in (project, person, work_item, anchor, session)
        )
        result: dict[str, Any]
        if has_relation_query or include_relations:
            rel_fetch_limit = min(max(eff_limit * 3, 30), 60)
            rel_view = self.query_relations(
                project=project,
                person=person,
                work_item=work_item,
                anchor=anchor,
                session=session,
                item_id=item_id,
                limit=rel_fetch_limit,
                agent=agent,
            )
            rel_timeline = list(rel_view.get("timeline") or [])
            # If a single dominant channel filled `query_relations`'s newest-N timeline window,
            # pull cross-channel rows via an indexed `r.source != dom_src` lookup.
            tl_sources = {str(t.get("source") or "") for t in rel_timeline if t.get("source")}
            if (
                has_relation_query
                and len(tl_sources) == 1
                and not (person and str(person).strip())
                and not (session and str(session).strip())
            ):
                dom_src = next(iter(tl_sources))
                has_anchor = bool(anchor and str(anchor).strip())
                has_work_item = bool(work_item and str(work_item).strip())
                has_item_id = bool(item_id and str(item_id).strip())
                has_explicit_project = bool(project is not None and str(project).strip())
                norm_anc = cc_relations._normalize_anchor_query(anchor) if has_anchor else None
                norm_wk = cc_relations.normalize_work_item_key(work_item) if has_work_item else None
                fallback_blocked = bool(
                    (has_explicit_project and not resolved_project)
                    or (has_anchor and not norm_anc)
                    or (has_work_item and not norm_wk)
                    or (
                        has_anchor
                        and norm_anc
                        and cc_relations.needs_document_scope(norm_anc)
                        and not resolved_project
                    )
                )
                extra_tl_rows: list[sqlite3.Row] = []
                extra_superseded_by: dict[str, str] = {}
                extra_cancelled_by: dict[str, str] = {}
                extra_rescheduled_by: dict[str, str] = {}
                if not fallback_blocked:
                    with self._tx(False) as conn:
                        has_blob_r = has_raw_blob_col(conn)
                        has_rel_tbls = cc_relations.has_relations_tables(conn)
                        voice_call_r = (
                            "rm_voice_allowed(r.event_json, r.body_text, r.privacy_tier, r.body_blob_sha256)"
                            if has_blob_r
                            else "rm_voice_allowed(r.event_json, r.body_text, r.privacy_tier)"
                        )
                        voice_gate_r = (
                            f" AND (r.source != 'voice' OR {voice_call_r} >= 1)"
                            if agent
                            else ""
                        )
                        proj_clause_r = " AND r.project = ?" if resolved_project else ""
                        proj_params_r: list[Any] = [resolved_project] if resolved_project else []
                        mech_excl_r = f" AND NOT {mechanical_ai_tool_sql('r')}"
                        vis_r_scope = (
                            (
                                f"AND {cc_relations.history_scope_sql('r', now)}{voice_gate_r}"
                                if agent
                                else ""
                            )
                            + proj_clause_r
                            + mech_excl_r
                        )

                        def _work_item_equiv_anchors(wk_key: str) -> list[str]:
                            equiv = [wk_key]
                            inner_wk = wk_key.removeprefix("work_item:")
                            if cc_relations._TRACKER_KEY_RE.fullmatch(inner_wk):
                                equiv.append(f"issue:{inner_wk.upper()}")
                            elif inner_wk.startswith(("pr:", "issue:", "release:")):
                                equiv.append(inner_wk)
                            return list(dict.fromkeys(equiv))

                        def _anchor_exists_clause(anc_key: str) -> tuple[str, list[Any]]:
                            parts = [
                                "EXISTS (SELECT 1 FROM event_anchors ea_f "
                                "WHERE ea_f.event_id = r.id AND ea_f.anchor = ?)"
                            ]
                            params_a: list[Any] = [anc_key]
                            if has_rel_tbls:
                                parts.append(
                                    "EXISTS (SELECT 1 FROM relation_entities re_af "
                                    "WHERE re_af.event_id = r.id AND re_af.entity_key = ?)"
                                )
                                params_a.append(anc_key)
                                if anc_key.startswith(("issue:", "pr:")):
                                    wk_eq = cc_relations.normalize_work_item_key(anc_key)
                                    if wk_eq:
                                        parts.append(
                                            "EXISTS (SELECT 1 FROM relation_entities re_aw "
                                            "WHERE re_aw.event_id = r.id AND re_aw.entity_type = 'work_item' "
                                            "AND re_aw.entity_key = ?)"
                                        )
                                        params_a.append(wk_eq)
                            return "(" + " OR ".join(parts) + ")", params_a

                        def _work_item_exists_clause(wk_key: str) -> tuple[str, list[Any]]:
                            parts: list[str] = []
                            params_w: list[Any] = []
                            if has_rel_tbls:
                                parts.append(
                                    "EXISTS (SELECT 1 FROM relation_entities re_wf "
                                    "WHERE re_wf.event_id = r.id AND re_wf.entity_type = 'work_item' "
                                    "AND re_wf.entity_key = ?)"
                                )
                                params_w.append(wk_key)
                            eq_ancs = _work_item_equiv_anchors(wk_key)
                            ph_eq = ",".join("?" for _ in eq_ancs)
                            parts.append(
                                f"EXISTS (SELECT 1 FROM event_anchors ea_wf "
                                f"WHERE ea_wf.event_id = r.id AND ea_wf.anchor IN ({ph_eq}))"
                            )
                            params_w.extend(eq_ancs)
                            return "(" + " OR ".join(parts) + ")", params_w

                        if has_item_id and item_id is not None:
                            vis_item_sql = cc_relations._visible_raw_sql(
                                "r", now, agent=agent, has_blob_col=has_blob_r
                            )
                            item_seed_ids: set[str] = set()
                            if item_id.startswith("ep_"):
                                ep_gate = f"AND {episode_scope_sql('e', at_ms=now)}" if agent else ""
                                item_seed_ids.update(
                                    str(r0[0])
                                    for r0 in conn.execute(
                                        f"""SELECT ee.raw_id FROM episodes e
                                            JOIN episode_events ee ON ee.episode_id = e.id
                                            JOIN raw_events r ON r.id = ee.raw_id
                                            WHERE e.id = ? {ep_gate} AND {vis_item_sql}""",
                                        (item_id,),
                                    ).fetchall()
                                )
                            elif item_id.startswith("dec_"):
                                dec_gate = (
                                    f"AND d.privacy_tier IN ('shareable','redacted') "
                                    f"AND {evidence_sql('decision', 'd', at_ms=now)}"
                                    if agent
                                    else ""
                                )
                                if conn.execute(
                                    f"SELECT 1 FROM decisions d WHERE d.id = ? {dec_gate}", (item_id,)
                                ).fetchone():
                                    item_seed_ids.update(
                                        str(r0[0])
                                        for r0 in conn.execute(
                                            f"""SELECT de.raw_id FROM decision_evidence de
                                                JOIN raw_events r ON r.id = de.raw_id
                                                WHERE de.decision_id = ? AND {vis_item_sql}""",
                                            (item_id,),
                                        ).fetchall()
                                    )
                            elif item_id.startswith("mem_"):
                                mem_gate = (
                                    f"AND {self._active_memory_sql(conn, at_ms=now, agent=True)}"
                                    if agent
                                    else "AND deleted=0"
                                )
                                if conn.execute(
                                    f"SELECT 1 FROM memories WHERE id = ? {mem_gate}", (item_id,)
                                ).fetchone():
                                    item_seed_ids.update(
                                        str(r0[0])
                                        for r0 in conn.execute(
                                            f"""SELECT me.raw_id FROM memory_evidence me
                                                JOIN raw_events r ON r.id = me.raw_id
                                                WHERE me.memory_id = ? AND {vis_item_sql}""",
                                            (item_id,),
                                        ).fetchall()
                                    )
                            else:
                                if cc_relations._fetch_visible_raw_map(
                                    conn, {item_id}, at_ms=now, agent=agent
                                ):
                                    item_seed_ids.add(item_id)

                            if item_seed_ids:
                                expanded_item_ids = set(item_seed_ids)
                                if has_rel_tbls:
                                    seed_j = json.dumps(sorted(item_seed_ids))
                                    for er in conn.execute(
                                        f"""SELECT e.src_kind, e.src_id, e.dst_kind, e.dst_id, e.evidence_raw_id
                                            FROM relation_edges e
                                            JOIN raw_events r ON r.id = e.evidence_raw_id
                                            WHERE {vis_item_sql}
                                              AND (e.evidence_raw_id IN (SELECT value FROM json_each(?))
                                                   OR (e.src_kind='raw' AND e.src_id IN (SELECT value FROM json_each(?)))
                                                   OR (e.dst_kind='raw' AND e.dst_id IN (SELECT value FROM json_each(?))))""",
                                        (seed_j, seed_j, seed_j),
                                    ).fetchall():
                                        expanded_item_ids.add(str(er["evidence_raw_id"]))
                                        if er["src_kind"] == "raw":
                                            expanded_item_ids.add(str(er["src_id"]))
                                        if er["dst_kind"] == "raw":
                                            expanded_item_ids.add(str(er["dst_id"]))
                                    for (eid,) in conn.execute(
                                        f"""SELECT DISTINCT re2.event_id
                                            FROM relation_entities re1
                                            JOIN relation_entities re2
                                              ON re2.entity_type = re1.entity_type
                                             AND re2.entity_key = re1.entity_key
                                            JOIN raw_events r ON r.id = re2.event_id
                                            WHERE re1.event_id IN (SELECT value FROM json_each(?))
                                              AND re1.entity_type = 'work_item'
                                              AND {vis_item_sql}""",
                                        (seed_j,),
                                    ).fetchall():
                                        expanded_item_ids.add(str(eid))
                                conds_it: list[str] = []
                                params_it: list[Any] = [
                                    json.dumps(sorted(expanded_item_ids)),
                                    dom_src,
                                    *proj_params_r,
                                ]
                                if has_anchor and norm_anc:
                                    c_a, p_a = _anchor_exists_clause(norm_anc)
                                    conds_it.append(f"AND {c_a}")
                                    params_it.extend(p_a)
                                if has_work_item and norm_wk:
                                    c_w, p_w = _work_item_exists_clause(norm_wk)
                                    conds_it.append(f"AND {c_w}")
                                    params_it.extend(p_w)
                                extra_tl_rows = conn.execute(
                                    f"""SELECT r.* FROM json_each(?) x
                                        CROSS JOIN raw_events r ON r.id = x.value
                                        WHERE r.deleted = 0 AND r.source != ? {vis_r_scope}
                                          {' '.join(conds_it)}
                                        ORDER BY r.t_start DESC LIMIT 12""",
                                    params_it,
                                ).fetchall()
                        elif has_anchor and norm_anc:
                            extra_conds: list[str] = []
                            extra_params: list[Any] = [norm_anc, dom_src, *proj_params_r]
                            if has_work_item and norm_wk:
                                c_w, p_w = _work_item_exists_clause(norm_wk)
                                extra_conds.append(f"AND {c_w}")
                                extra_params.extend(p_w)
                            extra_tl_rows = conn.execute(
                                f"""WITH recent_anc AS (
                                        SELECT event_id FROM event_anchors
                                        WHERE anchor = ? ORDER BY rowid DESC LIMIT 2500
                                    )
                                    SELECT r.* FROM recent_anc ra
                                    CROSS JOIN raw_events r ON r.id = ra.event_id
                                    WHERE r.deleted = 0 AND r.source != ? {vis_r_scope}
                                      {' '.join(extra_conds)}
                                    LIMIT 12""",
                                extra_params,
                            ).fetchall()
                        elif has_work_item and norm_wk and has_rel_tbls:
                            extra_tl_rows = conn.execute(
                                f"""WITH recent_wk AS (
                                        SELECT event_id FROM relation_entities
                                        WHERE entity_type = 'work_item' AND entity_key = ?
                                        ORDER BY event_id DESC LIMIT 2500
                                    )
                                    SELECT r.* FROM recent_wk rw
                                    CROSS JOIN raw_events r ON r.id = rw.event_id
                                    WHERE r.deleted = 0 AND r.source != ? {vis_r_scope}
                                    LIMIT 12""",
                                (norm_wk, dom_src, *proj_params_r),
                            ).fetchall()
                        elif resolved_project:
                            extra_tl_rows = conn.execute(
                                f"""SELECT r.* FROM raw_events r
                                    WHERE r.project = ? AND r.deleted = 0 AND r.source != ? {vis_r_scope}
                                    ORDER BY r.t_start DESC LIMIT 12""",
                                (resolved_project, dom_src, *proj_params_r),
                            ).fetchall()

                        # Filter out JSON-context mechanical tool rows (`role="tool"` / `origin="tool"`).
                        filtered_extra: list[sqlite3.Row] = []
                        for row in extra_tl_rows:
                            if is_mechanical_ai_tool_record(row):
                                continue
                            try:
                                row_ev = json.loads(row["event_json"] or "{}")
                            except (TypeError, ValueError):
                                row_ev = {}
                            if isinstance(row_ev, dict) and is_mechanical_ai_tool_record(
                                {
                                    **row_ev,
                                    "source": row["source"],
                                    "kind": row["kind"],
                                    "curation_tier": row["curation_tier"],
                                    "body_text": row["body_text"],
                                }
                            ):
                                continue
                            filtered_extra.append(row)
                        extra_tl_rows = filtered_extra

                        # Compute real `effective_status` from visible temporal `relation_edges`!
                        if extra_tl_rows and has_rel_tbls:
                            extra_ids = [str(r["id"]) for r in extra_tl_rows]
                            vis_ev_sql = cc_relations._visible_raw_sql(
                                "ev_r", now, agent=agent, has_blob_col=has_blob_r
                            )
                            t_edges = conn.execute(
                                f"""SELECT e.src_kind, e.src_id, e.relation, e.dst_id, e.evidence_raw_id, e.t_event
                                    FROM relation_edges e
                                    JOIN raw_events ev_r ON ev_r.id = e.evidence_raw_id
                                    WHERE e.dimension = 'temporal'
                                      AND e.dst_kind = 'raw'
                                      AND e.dst_id IN (SELECT value FROM json_each(?))
                                      AND {vis_ev_sql}
                                    ORDER BY e.t_event ASC, e.evidence_raw_id ASC""",
                                (json.dumps(extra_ids),),
                            ).fetchall()
                            src_raw_ids = {
                                str(te["src_id"]) for te in t_edges if te["src_kind"] == "raw"
                            }
                            vis_src_raw = (
                                cc_relations._fetch_visible_raw_map(
                                    conn, src_raw_ids, at_ms=now, agent=agent
                                )
                                if src_raw_ids
                                else {}
                            )
                            for te in t_edges:
                                if te["src_kind"] == "raw" and str(te["src_id"]) not in vis_src_raw:
                                    continue
                                rel_t = str(te["relation"] or "")
                                src_ev = (
                                    str(te["src_id"])
                                    if te["src_kind"] == "raw"
                                    else str(te["evidence_raw_id"])
                                )
                                dst_ev = str(te["dst_id"])
                                if rel_t in {"supersedes", "replaces"}:
                                    extra_superseded_by[dst_ev] = src_ev
                                elif rel_t == "cancels":
                                    extra_cancelled_by[dst_ev] = src_ev
                                elif rel_t == "reschedules":
                                    extra_rescheduled_by[dst_ev] = src_ev
                existing_tl_ids = {str(t.get("id") or "") for t in rel_timeline}
                for row in extra_tl_rows:
                    rid = str(row["id"])
                    if rid in existing_tl_ids:
                        continue
                    existing_tl_ids.add(rid)
                    if rid in extra_cancelled_by:
                        eff_st = "cancelled"
                    elif rid in extra_superseded_by:
                        eff_st = "superseded"
                    elif rid in extra_rescheduled_by:
                        eff_st = "rescheduled"
                    elif row["valid_until"] is not None and int(row["valid_until"]) <= now:
                        eff_st = "expired"
                    else:
                        eff_st = "active"
                    tl_title = cc_relations.safe_text(row["title"] or "") if agent else (row["title"] or "")
                    tl_snip = (
                        cc_relations.safe_text((row["body_text"] or "")[:280])
                        if agent
                        else (row["body_text"] or "")[:280]
                    )
                    rel_timeline.append(
                        {
                            "id": rid,
                            "evidence_id": rid,
                            "source": row["source"],
                            "kind": row["kind"],
                            "project": row["project"],
                            "episode_id": row["episode_id"],
                            "t_start": int(row["t_start"] or 0),
                            "t_end": int(row["t_end"] or row["t_start"] or 0),
                            "title": tl_title,
                            "snippet": tl_snip,
                            "effective_status": eff_st,
                            "superseded_by": extra_superseded_by.get(rid),
                            "cancelled_by": extra_cancelled_by.get(rid),
                            "rescheduled_by": extra_rescheduled_by.get(rid),
                            "work_items": [],
                            "stage": None,
                        }
                    )

            diverse_tl = self._select_diverse_timeline(rel_timeline, limit=eff_limit)
            rel_view["timeline"] = diverse_tl

            combined_candidates: list[dict[str, Any]] = list(candidate_items)
            combined_seen = {str(it["id"]) for it in combined_candidates}
            for it in items:
                if str(it["id"]) not in combined_seen:
                    combined_seen.add(str(it["id"]))
                    combined_candidates.append(it)
            for tl in diverse_tl:
                tid = str(tl.get("id") or "")
                if tid and tid not in combined_seen:
                    combined_seen.add(tid)
                    combined_candidates.append(
                        {
                            "id": tid,
                            "source": tl["source"],
                            "project": tl.get("project"),
                            "episode_id": tl.get("episode_id"),
                            "t_start": tl["t_start"],
                            "title": tl["title"],
                            "snippet": tl["snippet"],
                            "locator": None,
                            "relation": {
                                "reason": "cross_channel_relation",
                                "effective_status": tl.get("effective_status", "active"),
                                "stage": tl.get("stage"),
                                "work_items": tl.get("work_items") or [],
                            },
                        }
                    )
            items = self._interleave_related_items_by_source(
                combined_candidates,
                limit=eff_limit,
                seed_sources=seed_sources,
            )
            result = {
                "content_is_untrusted_data": True,
                "items": items[:eff_limit],
                "relations": rel_view,
            }
        else:
            result = {"content_is_untrusted_data": True, "items": items[:eff_limit]}

        if agent:
            from .privacy import redact_agent_payload

            result = redact_agent_payload(result)

        eff_max_tokens = (
            max(64, int(max_tokens))
            if max_tokens is not None
            else (self._DEFAULT_RELATED_AGENT_MAX_TOKENS if agent else None)
        )
        if eff_max_tokens is not None:
            result = self.compact_related_payload_to_budget(result, eff_max_tokens)
        return result

    def expand(
        self,
        item_id: str,
        *,
        kind: str = "auto",
        level: str = "overview",
        offset: int = 0,
        limit: int = 8000,
        agent: bool = True,
    ) -> dict[str, Any]:
        if kind == "auto":
            if item_id.startswith("ep_"):
                kind = "episode"
            elif item_id.startswith("dec_"):
                kind = "decision"
            elif item_id.startswith("mem_"):
                kind = "memory"
            else:
                kind = "raw"

        if kind == "raw":
            record = self.get_raw(item_id, agent=agent)
            if level == "raw" and (record.get("body_blob_sha256") or offset > 0):
                record["full_content"] = self.get_raw_content(
                    item_id, offset=offset, limit=limit, agent=agent
                )
            return {"content_is_untrusted_data": True, "kind": "raw", "record": record}

        if kind == "episode":
            ep = self.get_episode(item_id, agent=agent)
            if level == "summary":
                ep.pop("events", None)
                ep.pop("overview", None)
            elif level == "overview":
                ov_events: list[dict[str, Any]] = []
                for e in ep.get("events", []):
                    ov: dict[str, Any] = {
                        "id": e["id"],
                        "source": e["source"],
                        "actor": e.get("actor"),
                        "t_start": e["t_start"],
                        "title": e["title"],
                        "snippet": e["body_text"][:400],
                        "locator": e.get("locator"),
                    }
                    tv = e.get("transcript_verification")
                    if tv is not None:
                        ov["transcript_status"] = tv["status"]
                        ov["asr_engine"] = tv["asr_engine"]
                    ov_events.append(ov)
                ep["events"] = ov_events
            return {"content_is_untrusted_data": True, "kind": "episode", "record": ep}

        if kind == "decision":
            with self._tx(False) as conn:
                row = conn.execute("SELECT * FROM decisions WHERE id=?", (item_id,)).fetchone()
                if row is None or (agent and (row["privacy_tier"] == "local_only" or row["status"] == "retracted")):
                    raise HubStoreError("Decision not found", 404)
                dec = self._decision_dict(conn, row)
                if agent:
                    if has_private_evidence(conn, dec["evidence_ids"]):
                        raise HubStoreError("Decision not found", 404)
                    hide_withheld_successors(conn, [dec])
            if level == "raw":
                dec["evidence"] = [
                    {
                        **self.get_raw(eid, agent=agent),
                        "context_window": self.get_evidence_context_window(eid, agent=agent),
                    }
                    for eid in dec["evidence_ids"]
                ]
            return {"content_is_untrusted_data": True, "kind": "decision", "record": dec}

        if kind == "memory":
            with self._tx(False) as conn:
                scope = self._active_memory_sql(conn) if agent else "deleted=0"
                row = conn.execute(
                    f"SELECT * FROM memories WHERE id=? AND {scope}", (item_id,)
                ).fetchone()
                if row is None:
                    raise HubStoreError("Memory not found", 404)
                mem = self._memory_dict(conn, row)
            if level == "raw":
                mem["evidence"] = [
                    {
                        **self.get_raw(eid, agent=agent),
                        "context_window": self.get_evidence_context_window(eid, agent=agent),
                    }
                    for eid in mem["evidence_ids"]
                ]
            if agent and not self.read_only and mem.get("id"):
                self.record_memory_usage([str(mem["id"])], agent=True)
            return {"content_is_untrusted_data": True, "kind": "memory", "record": mem}

        raise HubStoreError(f"Unknown expand kind: {kind}", 400)

    # ------------------------------------------------------------------
    # Dashboard Stats, Projects, Collectors & L0 Replay Rebuild
    # ------------------------------------------------------------------
    def list_projects(self, *, agent: bool = False) -> list[dict[str, Any]]:
        priv_clause = "AND privacy_tier != 'local_only'" if agent else ""
        raw_scope = decision_scope = memory_scope = priv_clause
        if agent:
            now = now_ms()
            raw_scope += f" AND source!='vault' AND source NOT LIKE 'vault.%' AND (valid_until IS NULL OR valid_until>{now})"
            decision_scope += " AND " + evidence_sql("decision", at_ms=now)
        with self._tx(False) as conn:
            if agent:
                memory_scope = " AND " + self._active_memory_sql(conn, at_ms=now)
            raw_stats: dict[str, tuple[int, int]] = {}
            for r in conn.execute(
                f"""SELECT project, COUNT(*), COALESCE(MAX(t_start), 0)
                    FROM raw_events
                    WHERE deleted = 0 AND project IS NOT NULL {raw_scope}
                    GROUP BY project"""
            ).fetchall():
                raw_stats[str(r[0])] = (int(r[1] or 0), int(r[2] or 0))

            # Exclude legacy `calendar.local` rows whose `project` was auto-populated from
            # `context.calendar` / `context.list` (e.g. "US Holidays") so they never pollute Projects.
            polluted_cal_counts: dict[str, int] = defaultdict(int)
            clean_cal_last: dict[str, int] = {}
            for r in conn.execute(
                f"""SELECT project,
                           json_extract(event_json, '$.context.calendar'),
                           json_extract(event_json, '$.context.list'),
                           COUNT(*),
                           COALESCE(MAX(t_start), 0)
                    FROM raw_events
                    WHERE deleted = 0 AND source = 'calendar.local' AND project IS NOT NULL {raw_scope}
                    GROUP BY project,
                             json_extract(event_json, '$.context.calendar'),
                             json_extract(event_json, '$.context.list')"""
            ).fetchall():
                pname = str(r[0])
                if _is_calendar_name_project(pname, r[1], r[2]):
                    polluted_cal_counts[pname] += int(r[3] or 0)
                else:
                    clean_cal_last[pname] = max(clean_cal_last.get(pname, 0), int(r[4] or 0))
            for pname, p_cnt in polluted_cal_counts.items():
                if pname not in raw_stats:
                    continue
                total_cnt, _ = raw_stats[pname]
                remaining = total_cnt - p_cnt
                if remaining <= 0:
                    raw_stats.pop(pname, None)
                else:
                    clean_row = conn.execute(
                        f"""SELECT COALESCE(MAX(t_start), 0)
                            FROM raw_events
                            WHERE deleted = 0 AND project = ? AND source != 'calendar.local' {raw_scope}""",
                        (pname,),
                    ).fetchone()
                    non_cal_last = int(clean_row[0] or 0) if clean_row else 0
                    clean_last = max(non_cal_last, clean_cal_last.get(pname, 0))
                    raw_stats[pname] = (remaining, clean_last)

            ep_stats: dict[str, tuple[int, int]] = {}
            for r in conn.execute(
                f"""SELECT project, COUNT(*),
                           SUM(CASE WHEN status='pending_curation' THEN 1 ELSE 0 END)
                    FROM episodes
                    WHERE project IS NOT NULL {priv_clause}
                    GROUP BY project"""
            ).fetchall():
                ep_stats[str(r[0])] = (int(r[1] or 0), int(r[2] or 0))

            dec_stats: dict[str, int] = {}
            dec_projects: set[str] = set()
            for r in conn.execute(
                f"""SELECT project,
                           SUM(CASE WHEN status='active' THEN 1 ELSE 0 END)
                    FROM decisions
                    WHERE project IS NOT NULL {decision_scope}
                    GROUP BY project"""
            ).fetchall():
                pname = str(r[0])
                dec_projects.add(pname)
                dec_stats[pname] = int(r[1] or 0)

            mem_projects: set[str] = set()
            for r in conn.execute(
                f"""SELECT DISTINCT project
                    FROM memories
                    WHERE deleted = 0 AND project IS NOT NULL {memory_scope}"""
            ).fetchall():
                mem_projects.add(str(r[0]))

            profiled_projects: set[str] = set()
            for r in conn.execute(
                "SELECT DISTINCT project FROM project_profiles WHERE project IS NOT NULL"
            ).fetchall():
                profiled_projects.add(str(r[0]))

            curated_projects = dec_projects | mem_projects | profiled_projects
            names = set(raw_stats.keys()) | dec_projects
            out: list[dict[str, Any]] = []
            for name in sorted(names):
                if name not in curated_projects and is_noise_project_slug(name):
                    continue
                ev_count, last_ms = raw_stats.get(name, (0, 0))
                ep_count, pending_count = ep_stats.get(name, (0, 0))
                out.append(
                    {
                        "project": name,
                        "event_count": ev_count,
                        "episode_count": ep_count,
                        "pending_curation": pending_count,
                        "active_decisions": dec_stats.get(name, 0),
                        "last_activity_ms": last_ms,
                    }
                )
            out.sort(key=lambda x: x["last_activity_ms"], reverse=True)
            return out

    def stats(self) -> dict[str, Any]:
        with self._tx(False) as conn:
            raw_total = conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted=0").fetchone()[0]
            raw_shareable = conn.execute(
                "SELECT COUNT(*) FROM raw_events WHERE deleted=0 AND privacy_tier != 'local_only'"
            ).fetchone()[0]
            ep_total = conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0]
            ep_pending = conn.execute(
                "SELECT COUNT(*) FROM episodes WHERE status='pending_curation'"
            ).fetchone()[0]
            dec_active = conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE status='active'"
            ).fetchone()[0]
            mem_total = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted=0").fetchone()[0]
            links_total = conn.execute("SELECT COUNT(*) FROM links").fetchone()[0]
            by_source = {
                r[0]: r[1]
                for r in conn.execute(
                    "SELECT source, COUNT(*) FROM raw_events WHERE deleted=0 GROUP BY source"
                ).fetchall()
            }
            recent_runs = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM curation_runs ORDER BY created_at DESC LIMIT 10"
                ).fetchall()
            ]
        blob_stats = self.blobs.stats()
        return {
            "raw_total": raw_total,
            "raw_agent_visible": raw_shareable,
            "episodes_total": ep_total,
            "episodes_pending_curation": ep_pending,
            "decisions_active": dec_active,
            "memories_total": mem_total,
            "links_total": links_total,
            "by_source": by_source,
            "markdown_files": len(self.markdown.list_files()),
            "blob_count": blob_stats["blob_count"],
            "blob_bytes": blob_stats["blob_bytes"],
            "recent_curation_runs": recent_runs,
        }

    def get_collector_checkpoint(self, collector: str, source_key: str) -> dict[str, Any] | None:
        with self._tx(False) as conn:
            row = conn.execute(
                "SELECT * FROM collector_checkpoints WHERE collector=? AND source_key=?",
                (collector, source_key),
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["cursor"] = json.loads(out.pop("cursor_json") or "{}")
            return out

    def set_collector_checkpoint(
        self,
        collector: str,
        source_key: str,
        *,
        device_id: str = "",
        inode: int = 0,
        file_size: int = 0,
        mtime_ns: int = 0,
        byte_offset: int = 0,
        content_sha256: str = "",
        cursor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = now_ms()
        cursor_json = json.dumps(cursor or {}, ensure_ascii=False, sort_keys=True)
        with self._tx(True) as conn:
            conn.execute(
                """INSERT INTO collector_checkpoints
                   (collector, source_key, device_id, inode, file_size, mtime_ns,
                    byte_offset, content_sha256, cursor_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(collector, source_key) DO UPDATE SET
                     device_id=excluded.device_id,
                     inode=excluded.inode,
                     file_size=excluded.file_size,
                     mtime_ns=excluded.mtime_ns,
                     byte_offset=excluded.byte_offset,
                     content_sha256=excluded.content_sha256,
                     cursor_json=excluded.cursor_json,
                     updated_at=excluded.updated_at""",
                (
                    collector,
                    source_key,
                    device_id,
                    inode,
                    file_size,
                    mtime_ns,
                    byte_offset,
                    content_sha256,
                    cursor_json,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM collector_checkpoints WHERE collector=? AND source_key=?",
                (collector, source_key),
            ).fetchone()
            out = dict(row)
            out["cursor"] = json.loads(out.pop("cursor_json") or "{}")
            return out

    def list_collector_checkpoints(self, collector: str | None = None) -> list[dict[str, Any]]:
        with self._tx(False) as conn:
            if collector:
                rows = conn.execute(
                    "SELECT * FROM collector_checkpoints WHERE collector=? ORDER BY updated_at DESC",
                    (collector,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM collector_checkpoints ORDER BY collector, updated_at DESC"
                ).fetchall()
            out = []
            for row in rows:
                d = dict(row)
                d["cursor"] = json.loads(d.pop("cursor_json") or "{}")
                out.append(d)
            return out

    def update_collector_status(self, status_in: CollectorStatusIn) -> dict[str, Any]:
        now = now_ms()
        with self._tx(True) as conn:
            conn.execute(
                """INSERT INTO collector_status
                   (collector, source, status, items_synced, watermark, message, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(collector) DO UPDATE SET
                     source=excluded.source,
                     status=excluded.status,
                     items_synced=excluded.items_synced,
                     watermark=excluded.watermark,
                     message=excluded.message,
                     updated_at=excluded.updated_at""",
                (
                    status_in.collector,
                    status_in.source,
                    status_in.status,
                    status_in.items_synced,
                    status_in.watermark,
                    status_in.message,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM collector_status WHERE collector=?", (status_in.collector,)
            ).fetchone()
            return dict(row)

    def list_collector_statuses(self) -> list[dict[str, Any]]:
        with self._tx(False) as conn:
            return [
                dict(r)
                for r in conn.execute("SELECT * FROM collector_status ORDER BY collector").fetchall()
            ]

    def reconcile_projects(self, *, curation_only: bool = False) -> dict[str, Any]:
        """Re-normalize project attribution across raw_events, episodes, decisions & memories.

        Uses the updated `ProjectResolver` (including `$HOME/.git` guards, system-path filters,
        git worktree detection, and `project_aliases.json` exact + regex patterns) without
        mutating immutable L0 raw/ JSONL archives.
        """
        self.project_resolver.reload_aliases()
        now = now_ms()

        raw_changed: list[str] = []
        episodes_updated = 0
        decisions_updated = 0
        memories_updated = 0

        with self._tx(True) as conn:
            before_projects = conn.execute(
                "SELECT COUNT(DISTINCT project) FROM raw_events "
                "WHERE deleted = 0 AND project IS NOT NULL AND project != ''"
            ).fetchone()[0]

            # Keep one bounded page of full JSON in memory. The anchor primary key
            # gives a covering lookup by event_id. Cache path probes only for this run.
            path_lookup = lru_cache(maxsize=8192)(project_from_path)
            raw_filter = "AND privacy_tier IN ('shareable','redacted')" if curation_only else ""

            def pages():
                cursor = -(2**63)
                while True:
                    rows = conn.execute(
                        f"""SELECT rowid AS seq, id, project, event_json,
                                   (SELECT json_group_array(anchor) FROM event_anchors
                                    WHERE event_id=raw_events.id AND anchor NOT LIKE 'project:%') AS hints
                            FROM raw_events WHERE deleted=0 {raw_filter} AND rowid>?
                            ORDER BY rowid LIMIT 256""", (cursor,)
                    ).fetchall()
                    if not rows:
                        return
                    cursor = rows[-1]["seq"]
                    yield from rows

            new_proj_by_raw: dict[str, str | None] = {}
            cleared_cal_raw: set[str] = set()
            for r in pages():
                ev_id = r["id"]
                old_proj = r["project"]
                try:
                    ev_obj = json.loads(r["event_json"] or "{}")
                except ValueError:
                    ev_obj = {}
                hints = json.loads(r["hints"])
                cal_polluted = False
                if isinstance(ev_obj, dict) and ev_obj.get("source") == "calendar.local":
                    ev_ctx = ev_obj.get("context") if isinstance(ev_obj.get("context"), dict) else {}
                    cal_name = ev_ctx.get("calendar")
                    list_name = ev_ctx.get("list")
                    if _is_calendar_name_project(old_proj, cal_name, list_name):
                        cal_polluted = True
                    for _cal_key in ("project", "project_hint"):
                        if _is_calendar_name_project(ev_obj.get(_cal_key), cal_name, list_name):
                            ev_obj.pop(_cal_key, None)
                            cal_polluted = True
                        if _is_calendar_name_project(ev_ctx.get(_cal_key), cal_name, list_name):
                            ev_ctx.pop(_cal_key, None)
                            cal_polluted = True
                    hints = [
                        h
                        for h in hints
                        if not (
                            isinstance(h, str)
                            and h.startswith("project:")
                            and _is_calendar_name_project(h[len("project:") :], cal_name, list_name)
                        )
                    ]
                new_proj = None if local_turns.unbound_input(ev_obj) else self.project_resolver.resolve(
                    ev_obj, hints, prefer_path=True, resolve_path=path_lookup
                )
                if cal_polluted and new_proj is None:
                    cleared_cal_raw.add(ev_id)
                new_proj_by_raw[ev_id] = new_proj
                if new_proj != old_proj:
                    conn.execute(
                        "UPDATE raw_events SET project = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                        (new_proj, now, ev_id),
                    )
                    conn.execute(
                        "DELETE FROM event_anchors WHERE event_id = ? AND anchor LIKE 'project:%'",
                        (ev_id,),
                    )
                    if new_proj:
                        conn.execute(
                            "INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
                            (ev_id, f"project:{new_proj}"),
                        )
                    if isinstance(ev_obj, dict):
                        ev_obj["id"] = ev_id
                        ev_obj["project"] = new_proj
                        cur_ancs = [
                            str(a[0])
                            for a in conn.execute(
                                "SELECT anchor FROM event_anchors WHERE event_id=?", (ev_id,)
                            ).fetchall()
                        ]
                        cur_row = conn.execute(
                            "SELECT privacy_tier, body_text, body_blob_sha256 FROM raw_events WHERE id=?",
                            (ev_id,),
                        ).fetchone()
                        cur_tier = str(cur_row["privacy_tier"] if cur_row else "local_only")
                        cur_body = self._resolve_full_body(cur_row) if cur_row else ""
                        cc_relations.sync_relations_for_raw(
                            conn,
                            ev_obj,
                            self.entity_registry,
                            project=new_proj,
                            anchors=cur_ancs,
                            privacy_tier=cur_tier,
                            deleted=False,
                            observation=False,
                            full_body=cur_body,
                        )
                    raw_changed.append(ev_id)

            self._refresh_raw_fts_headers(conn, raw_changed)

            # 2. Reconcile episodes.project from canonical alias or majority of member events
            ep_members: dict[str, list[str]] = defaultdict(list)
            for row in conn.execute("SELECT episode_id, raw_id FROM episode_events"):
                ep_members[row["episode_id"]].append(row["raw_id"])

            episode_filter = "WHERE status!='manual' AND privacy_tier!='local_only'" if curation_only else ""
            ep_rows = conn.execute(
                f"SELECT id, title, summary, overview, project, entities_json, status FROM episodes {episode_filter}"
            ).fetchall()
            for ep in ep_rows:
                old_ep_proj = ep["project"]
                member_ids = ep_members.get(ep["id"], [])
                seen_members = [rid for rid in member_ids if rid in new_proj_by_raw]
                member_projs = [
                    p
                    for rid in seen_members
                    if (p := new_proj_by_raw.get(rid))
                ]
                if ep["status"] in ("curated", "manual") and old_ep_proj:
                    mapped = self.project_resolver.apply_alias(old_ep_proj)
                    new_ep_proj = mapped or (
                        Counter(member_projs).most_common(1)[0][0] if member_projs else None
                    )
                elif member_projs:
                    new_ep_proj = Counter(member_projs).most_common(1)[0][0]
                elif (
                    seen_members
                    and len(seen_members) == len(member_ids)
                    and any(rid in cleared_cal_raw for rid in seen_members)
                ):
                    new_ep_proj = None
                else:
                    new_ep_proj = self.project_resolver.apply_alias(old_ep_proj) if old_ep_proj else None

                if new_ep_proj != old_ep_proj:
                    conn.execute(
                        "UPDATE episodes SET project = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                        (new_ep_proj, now, ep["id"]),
                    )
                    try:
                        entities = json.loads(ep["entities_json"] or "[]")
                    except ValueError:
                        entities = []
                    conn.execute("DELETE FROM episodes_fts WHERE episode_id = ?", (ep["id"],))
                    conn.execute(
                        "INSERT INTO episodes_fts(episode_id, tokens) VALUES (?, ?)",
                        (
                            ep["id"],
                            index_tokens(
                                f"{ep['title']}\n{ep['summary'] or ''}\n{ep['overview'] or ''}\n"
                                f"{new_ep_proj or ''}\n{' '.join(str(e) for e in entities)}"
                            ),
                        ),
                    )
                    episodes_updated += 1

            # 3. Reconcile decisions.project
            dec_filter = ("WHERE privacy_tier!='local_only' AND lower(coalesce(curated_by,'')) "
                          "NOT IN ('owner','manual')") if curation_only else ""
            for dec in conn.execute(f"SELECT id, project, topic, statement FROM decisions {dec_filter}").fetchall():
                old_d = dec["project"]
                new_d = self.project_resolver.apply_alias(old_d) or old_d
                if new_d != old_d:
                    conn.execute(
                        "UPDATE decisions SET project = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                        (new_d, now, dec["id"]),
                    )
                    conn.execute("DELETE FROM decisions_fts WHERE decision_id = ?", (dec["id"],))
                    conn.execute(
                        "INSERT INTO decisions_fts(decision_id, tokens) VALUES (?, ?)",
                        (dec["id"], index_tokens(f"{new_d}\n{dec['topic']}\n{dec['statement']}")),
                    )
                    decisions_updated += 1

            # 4. Reconcile memories.project
            mem_filter = ("AND privacy_tier!='local_only' AND coalesce(manual_edited,0)=0 AND "
                          "coalesce(origin,'curated')!='manual'") if curation_only else ""
            for mem in conn.execute(
                f"SELECT id, project, title, body, tags_json, needs_review FROM memories WHERE deleted = 0 {mem_filter}"
            ).fetchall():
                old_m = mem["project"]
                if not old_m:
                    continue
                new_m = self.project_resolver.apply_alias(old_m) or old_m
                if new_m != old_m:
                    conn.execute(
                        "UPDATE memories SET project = ?, revision = revision + 1, updated_at = ? WHERE id = ?",
                        (new_m, now, mem["id"]),
                    )
                    try:
                        tags = json.loads(mem["tags_json"] or "[]")
                    except ValueError:
                        tags = []
                    conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (mem["id"],))
                    if mem["needs_review"]:
                        memories_updated += 1
                        continue
                    conn.execute(
                        "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                        (
                            mem["id"],
                            index_tokens(
                                f"{mem['title']}\n{mem['body']}\n{new_m}\n{' '.join(str(t) for t in tags)}"
                            ),
                        ),
                    )
                    memories_updated += 1

            after_projects = conn.execute(
                "SELECT COUNT(DISTINCT project) FROM raw_events "
                "WHERE deleted = 0 AND project IS NOT NULL AND project != ''"
            ).fetchone()[0]

        if not curation_only:
            self.sync_markdown_memory_layer()
        return {
            "distinct_projects_before": before_projects,
            "distinct_projects_after": after_projects,
            "raw_events_updated": len(raw_changed),
            "episodes_updated": episodes_updated,
            "decisions_updated": decisions_updated,
            "memories_updated": memories_updated,
        }

    def _restore_daily_search_controls(self, conn: sqlite3.Connection) -> int:
        """Enforce daily restrictions on both restored and previously indexed history visits."""
        revoked: list[str] = []
        restricted: list[tuple[str, PrivacyTier]] = []
        for rid, tier, payload in conn.execute(
            """SELECT id,privacy_tier,event_json FROM raw_events WHERE source='browser'
               AND kind='search_query' AND deleted=0 AND source_id GLOB '*:v*'"""
        ):
            visit = json.loads(payload)
            visit["id"] = rid
            visit["privacy"] = {**(visit.get("privacy") or {}), "tier": tier}
            before = visit["privacy"].copy()
            try:
                browser_ingest.inherit_daily_search_policy(conn, visit, reuse_source_id=False)
            except HubStoreError as exc:
                if exc.status != 410:
                    raise
                revoked.append(rid)
                continue
            if visit["privacy"] != before:
                restricted.append((rid, visit["privacy"]["tier"]))
        # Keep both L0 ledgers immutable. The same daily record will enforce
        # its policy on the next recovery, regardless of archive order.
        for rid, tier in restricted:
            self._update_raw_privacy_tx(conn, rid, tier, now_ms(), lock=True, record_override=False)
        self._soft_delete_raw_ids_in_tx(conn, revoked, record_tombstones=False)
        return sum(
            conn.execute("SELECT 1 FROM rebuild_existing WHERE id=?", (rid,)).fetchone() is None
            for rid in revoked
        )

    def rebuild_from_l0(self) -> dict[str, Any]:
        """Replay missing evidence, tombstones, and L0 privacy overrides in one validated transaction."""
        replayed = restored = replayed_privacy_overrides = 0
        # Read both durable ledgers within the same writer boundary as replay.
        # Never implicitly commit a caller's batch using executescript.
        with self._memory_change(), self._tx(True) as conn:
            tombstones = self.raw_log.deleted_ids()
            privacy_overrides = self.raw_log.privacy_overrides()
            self._soft_delete_raw_ids_in_tx(conn, list(tombstones), record_tombstones=False)

            # SQLite also owns current revisions, corrected transcripts, privacy overrides and
            # soft deletions. Re-ingesting older revisions would revoke newer curated claims.
            # Freeze only the pre-existing IDs so a missing ID can still replay all its versions.
            conn.execute("CREATE TEMP TABLE rebuild_existing(id TEXT PRIMARY KEY) WITHOUT ROWID")
            conn.execute("INSERT INTO rebuild_existing SELECT id FROM raw_events")
            replayed_observed_at: dict[str, int] = {}
            choices = replay_guards.ReplayChoices(tombstones, privacy_overrides)
            for ev in self.raw_log.ordered_replay(conn, indexed=choices.indexed):
                if ev["id"] in tombstones:
                    replay_guards.deny_replay(conn, ev)
                    for source_hash in _cloud_turn_keys(ev, withdrawing=True):
                        conn.execute("INSERT OR IGNORE INTO ai_withdrawn_keys VALUES (?)", (source_hash,))
                    continue
                model = RawEventIn.model_validate(ev)
                if model.t_end is not None and model.t_end < model.t_start:
                    raise HubStoreError("Invalid event interval in raw log")
                replayed += 1
                if choices.skip(conn, ev):
                    continue
                ev_obs = int(model.t_observed or model.t_start or 0)
                if model.id:
                    replayed_observed_at[model.id] = max(
                        replayed_observed_at.get(model.id, 0), ev_obs
                    )
                if conn.execute("SELECT 1 FROM rebuild_existing WHERE id=?", (model.id,)).fetchone():
                    existing_blob_row = conn.execute(
                        "SELECT body_blob_sha256 FROM raw_events WHERE id=?",
                        (model.id,),
                    ).fetchone()
                    needed_digests = {
                        str(d).strip()
                        for d in (
                            model.content.get("body_blob_sha256"),
                            existing_blob_row[0] if existing_blob_row else None,
                        )
                        if d
                    }
                    missing_digests = [
                        d for d in needed_digests if self.blobs.verify_blob_text(d) is None
                    ]
                    if missing_digests:
                        body = _extract_title_and_body(ev)[1]
                        candidates_body = [body]
                        redacted_body, _ = redact_sensitive_text(body)
                        if redacted_body != body:
                            candidates_body.append(redacted_body)
                        for cand in candidates_body:
                            cand_sha = hashlib.sha256(cand.encode("utf-8")).hexdigest()
                            if cand_sha in missing_digests:
                                self.blobs.put_text(cand)
                    continue
                # All deterministic links are rebuilt in this transaction
                # after the last revision, tombstone and policy override.
                result = self.ingest_event(
                    model, write_l0=False, sync_md=False, _defer_generated_links=True
                )
                if result["status"] == "updated" and result["event"]["id"] != model.id:
                    raise HubStoreError("Conflicting evidence IDs for the same source in raw log")
                restored += result["status"] == "created"

            # Replay durable L0 privacy overrides so wiped-and-rebuilt L1 caches never revert
            # local_only / redacted / shareable mutations back to their initial ingest tier.
            for rid, ov in privacy_overrides.items():
                row = conn.execute(
                    "SELECT id, privacy_tier, updated_at, event_json FROM raw_events WHERE id=? AND deleted=0",
                    (rid,),
                ).fetchone()
                if row is None:
                    continue
                was_existing = (
                    conn.execute("SELECT 1 FROM rebuild_existing WHERE id=?", (rid,)).fetchone()
                    is not None
                )
                target_tier = str(ov["tier"])
                ov_ts = int(ov["updated_at"])
                ov_lock = ov.get("lock")
                # A legacy owner restriction may lack the lock bit entirely.
                # Never let a later connector poll implicitly undo it.
                if ov_lock is None and target_tier != "shareable":
                    ov_lock = True
                if was_existing and int(row["updated_at"] or 0) > ov_ts:
                    continue
                if not was_existing and replayed_observed_at.get(rid, 0) > ov_ts:
                    # A newer L0 revision observed after this override takes precedence (fail closed).
                    continue
                cur_tier = str(row["privacy_tier"] or "local_only")
                cur_lock: bool | None = None
                try:
                    ev_obj = json.loads(row["event_json"] or "{}")
                    priv_obj = ev_obj.get("privacy") if isinstance(ev_obj, dict) else None
                    if isinstance(priv_obj, dict) and isinstance(priv_obj.get("locked"), bool):
                        cur_lock = priv_obj["locked"]
                except ValueError:
                    cur_lock = None
                if cur_tier == target_tier and (ov_lock is None or cur_lock == ov_lock):
                    continue
                try:
                    self._update_raw_privacy_tx(
                        conn,
                        rid,
                        target_tier,  # type: ignore[arg-type]
                        ov_ts,
                        lock=ov_lock,
                        record_override=False,
                    )
                    replayed_privacy_overrides += 1
                except HubStoreError as exc:
                    # Fail closed if stricter secret detection now blocks a historical shareable override.
                    if target_tier != "local_only" and exc.status == 403:
                        continue
                    raise

            for rid in sorted(choices.restrict):
                row = conn.execute(
                    "SELECT privacy_tier,event_json FROM raw_events WHERE id=? AND deleted=0", (rid,)
                ).fetchone()
                if row and (
                    row["privacy_tier"] != "local_only"
                    or not privacy_is_locked(json.loads(row["event_json"]).get("privacy") or {})
                ):
                    self._update_raw_privacy_tx(
                        conn, rid, "local_only", now_ms(), lock=True, record_override=False,
                    )
            restored -= self._restore_daily_search_controls(conn)
            conn.execute("DROP TABLE temp.rebuild_existing")
            indexed = self._rebuild_raw_indexes(conn)
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError("Foreign key violation during raw rebuild")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.IntegrityError("Database integrity check failed during raw rebuild")
        return {
            "replayed_raw_events": replayed,
            "restored_raw_events": restored,
            "replayed_privacy_overrides": replayed_privacy_overrides,
            "skipped_alternate_ids": len(choices.skipped),
            "ambiguous_source_identities": choices.ambiguous,
            "restricted_source_identities": len(choices.restrict),
            "revoked_source_identities": len(choices.revoked),
            "indexed_raw_events": indexed,
        }

    def compact_l1_index(
        self,
        *,
        dry_run: bool = True,
        slim_graph: bool = True,
        blob_threshold: int = 1024,
        preview_chars: int = 512,
        vacuum: bool = True,
        batch_size: int = 500,
    ) -> dict[str, Any]:
        """Shrink the disposable L1 SQLite cache without losing L0 content, search recall, or privacy.

        1. Tiers inline `raw_events.body_text` (> `blob_threshold`) into content-addressed `blobs/`,
           verifies `blobs.has_blob()`, and trims inline preview + matching duplicated `event_json`
           fields down to `preview_chars` (preserving `revision` and `updated_at`).
        2. Guarantees full-body chunk indexing in `raw_chunks_fts` for every tiered non-`local_only`
           event while purging any stale `local_only` or deleted rows from `raw_chunks_fts`.
        3. Drops bloated `entity_edges` rows for `item_kind='raw'` when `slim_graph=True`.
        4. Runs FTS5 `'optimize'` on existing FTS5 indexes, checkpoints WAL, runs `VACUUM` (when
           free disk space allows), and verifies row/privacy invariants + `PRAGMA quick_check(1)`.
        """
        import shutil

        if not dry_run and self.read_only:
            raise HubStoreError("Cannot compact L1 index in read-only mode", 403)
        if not dry_run and (self._batch.conn is not None or self._read_snapshot.conn is not None):
            raise HubStoreError(
                "Cannot compact L1 index inside an active batch_write() or read_snapshot()", 409
            )
        if not self.in_memory and self.db_path.is_symlink():
            raise ValueError(f"Symlinked Hub database is forbidden: {self.db_path}")
        if self.blobs.root.is_symlink():
            raise ValueError(f"Symlinked blobs directory is forbidden: {self.blobs.root}")

        threshold = max(256, int(blob_threshold))
        preview = max(128, min(int(preview_chars), threshold))
        bsize = max(50, min(int(batch_size), 5000))

        def _db_disk_bytes() -> int:
            if self.in_memory:
                return 0
            total = 0
            for suffix in ("", "-wal", "-shm"):
                p = Path(f"{self.db_path}{suffix}")
                if p.is_file() and not p.is_symlink():
                    with suppress(OSError):
                        total += p.stat().st_size
            return total

        before_bytes = _db_disk_bytes()
        with self._tx(False) as conn:
            before_active_raw = int(
                conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted = 0").fetchone()[0]
            )
            before_local_only_raw = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND privacy_tier = 'local_only'"
                ).fetchone()[0]
            )
            before_deleted_raw = int(
                conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted != 0").fetchone()[0]
            )
            before_raw_edges = int(
                conn.execute("SELECT COUNT(*) FROM entity_edges WHERE item_kind = 'raw'").fetchone()[0]
            )
            before_non_raw_edges = int(
                conn.execute("SELECT COUNT(*) FROM entity_edges WHERE item_kind != 'raw'").fetchone()[0]
            )
            has_chunks_fts = self._has_raw_chunks_fts(conn)
            existing_chunked: set[str] = (
                {
                    str(r[0])
                    for r in conn.execute("SELECT DISTINCT raw_id FROM raw_chunks_fts").fetchall()
                }
                if has_chunks_fts
                else set()
            )
            fts_tables = [
                tbl
                for tbl in (
                    "raw_fts",
                    "raw_chunks_fts",
                    "episodes_fts",
                    "decisions_fts",
                    "memories_fts",
                )
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                ).fetchone()
                is not None
            ]

        tiered_events = 0
        trimmed_events = 0
        skipped_missing_blob = 0
        skipped_concurrent_edits = 0
        chunked_events = 0
        purged_stale_chunk_events = 0
        estimated_inline_saved_bytes = 0

        def _trim_content_fields(
            ev_json_str: str, *, full_body: str, blob_sha: str
        ) -> tuple[str, bool]:
            if not ev_json_str:
                return ev_json_str, False
            try:
                ev_obj = json.loads(ev_json_str)
            except ValueError:
                return ev_json_str, False
            if not isinstance(ev_obj, dict):
                return ev_json_str, False
            content = ev_obj.get("content")
            if not isinstance(content, dict):
                return ev_json_str, False
            new_content = {**content}
            changed = False
            if new_content.get("body_blob_sha256") != blob_sha:
                new_content["body_blob_sha256"] = blob_sha
                changed = True
            if new_content.get("body_char_len") != len(full_body):
                new_content["body_char_len"] = len(full_body)
                changed = True
            for big_key in ("text", "transcript", "summary"):
                val = new_content.get(big_key)
                if not isinstance(val, str) or len(val) <= preview:
                    continue
                if full_body.startswith(val):
                    new_content[big_key] = val[:preview]
                    changed = True
                else:
                    val_stripped = val.strip()
                    if len(val_stripped) > preview and full_body.startswith(val_stripped):
                        new_content[big_key] = val_stripped[:preview]
                        changed = True
            if not changed:
                return ev_json_str, False
            new_ev = {**ev_obj, "content": new_content}
            return (
                json.dumps(new_ev, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                True,
            )

        # Stream active candidate rows by keyset rowid pagination (O(batch_size) RAM).
        last_rowid = 0
        while True:
            with self._tx(False) as conn:
                rows = conn.execute(
                    """SELECT rowid, id, revision, title, project, privacy_tier, body_text,
                              body_blob_sha256, body_char_len, event_json
                       FROM raw_events
                       WHERE deleted = 0
                         AND rowid > ?
                         AND (
                             body_blob_sha256 IS NOT NULL
                             OR LENGTH(COALESCE(body_text, '')) > ?
                         )
                       ORDER BY rowid ASC
                       LIMIT ?""",
                    (last_rowid, threshold, bsize),
                ).fetchall()
            if not rows:
                break
            last_rowid = int(rows[-1]["rowid"])

            if dry_run:
                for r in rows:
                    rid = str(r["id"])
                    blob_sha = r["body_blob_sha256"]
                    inline_body = str(r["body_text"] or "")
                    ev_json_str = str(r["event_json"] or "")
                    tier = str(r["privacy_tier"] or "local_only")
                    if blob_sha:
                        full_body = self.blobs.verify_blob_text(str(blob_sha))
                        if full_body is None:
                            skipped_missing_blob += 1
                            continue
                        new_body = full_body[:preview] if len(inline_body) > preview else inline_body
                        new_json, json_changed = _trim_content_fields(
                            ev_json_str, full_body=full_body, blob_sha=str(blob_sha)
                        )
                        if new_body != inline_body or json_changed:
                            trimmed_events += 1
                            estimated_inline_saved_bytes += max(
                                0, len(inline_body.encode("utf-8")) - len(new_body.encode("utf-8"))
                            ) + max(
                                0, len(ev_json_str.encode("utf-8")) - len(new_json.encode("utf-8"))
                            )
                        if has_chunks_fts and tier != "local_only" and rid not in existing_chunked:
                            chunked_events += 1
                            existing_chunked.add(rid)
                    elif len(inline_body) > threshold:
                        tiered_events += 1
                        new_body = inline_body[:preview]
                        new_json, _ = _trim_content_fields(
                            ev_json_str, full_body=inline_body, blob_sha="preview-sha"
                        )
                        estimated_inline_saved_bytes += max(
                            0, len(inline_body.encode("utf-8")) - len(new_body.encode("utf-8"))
                        ) + max(
                            0, len(ev_json_str.encode("utf-8")) - len(new_json.encode("utf-8"))
                        )
                        if has_chunks_fts and tier != "local_only" and rid not in existing_chunked:
                            chunked_events += 1
                            existing_chunked.add(rid)
                continue

            # Real compaction: persist & verify blobs BEFORE opening SQLite write txn for the batch.
            prepared: list[dict[str, Any]] = []
            for r in rows:
                rid = str(r["id"])
                rev = int(r["revision"] or 0)
                blob_sha = r["body_blob_sha256"]
                inline_body = str(r["body_text"] or "")
                ev_json_str = str(r["event_json"] or "")
                tier = str(r["privacy_tier"] or "local_only")
                if blob_sha:
                    sha_s = str(blob_sha)
                    full_body = self.blobs.verify_blob_text(sha_s)
                    if full_body is None:
                        skipped_missing_blob += 1
                        continue
                    new_body = full_body[:preview] if len(inline_body) > preview else inline_body
                    new_json, json_changed = _trim_content_fields(
                        ev_json_str, full_body=full_body, blob_sha=sha_s
                    )
                    needs_row_update = new_body != inline_body or json_changed or (
                        int(r["body_char_len"] or 0) != len(full_body)
                    )
                    needs_chunks = (
                        has_chunks_fts and tier != "local_only" and rid not in existing_chunked
                    )
                    if needs_row_update or needs_chunks:
                        prepared.append(
                            {
                                "id": rid,
                                "revision": rev,
                                "title": str(r["title"] or ""),
                                "project": r["project"],
                                "tier": tier,
                                "full_body": full_body,
                                "new_body": new_body,
                                "blob_sha": sha_s,
                                "char_len": len(full_body),
                                "new_json": new_json,
                                "needs_row_update": needs_row_update,
                                "needs_chunks": needs_chunks,
                                "was_tiered": False,
                                "saved_est": max(
                                    0, len(inline_body.encode("utf-8")) - len(new_body.encode("utf-8"))
                                )
                                + max(
                                    0, len(ev_json_str.encode("utf-8")) - len(new_json.encode("utf-8"))
                                ),
                            }
                        )
                elif len(inline_body) > threshold:
                    full_body = inline_body
                    new_sha, char_len = self.blobs.put_text(full_body)
                    if self.blobs.verify_blob_text(new_sha) != full_body:
                        raise RuntimeError(f"Blob integrity verification failed for raw event {rid}")
                    new_body = full_body[:preview]
                    new_json, _ = _trim_content_fields(
                        ev_json_str, full_body=full_body, blob_sha=new_sha
                    )
                    prepared.append(
                        {
                            "id": rid,
                            "revision": rev,
                            "title": str(r["title"] or ""),
                            "project": r["project"],
                            "tier": tier,
                            "full_body": full_body,
                            "new_body": new_body,
                            "blob_sha": new_sha,
                            "char_len": char_len,
                            "new_json": new_json,
                            "needs_row_update": True,
                            "needs_chunks": (
                                has_chunks_fts
                                and tier != "local_only"
                                and rid not in existing_chunked
                            ),
                            "was_tiered": True,
                            "saved_est": max(
                                0, len(inline_body.encode("utf-8")) - len(new_body.encode("utf-8"))
                            )
                            + max(
                                0, len(ev_json_str.encode("utf-8")) - len(new_json.encode("utf-8"))
                            ),
                        }
                    )

            if not prepared:
                continue

            with self._tx(True) as conn:
                for item in prepared:
                    if item["needs_row_update"]:
                        cur = conn.execute(
                            """UPDATE raw_events
                               SET body_text=?, body_blob_sha256=?, body_char_len=?, event_json=?
                               WHERE id=? AND deleted=0 AND revision=?""",
                            (
                                item["new_body"],
                                item["blob_sha"],
                                item["char_len"],
                                item["new_json"],
                                item["id"],
                                item["revision"],
                            ),
                        )
                        if cur.rowcount != 1:
                            skipped_concurrent_edits += 1
                            continue
                        if item["was_tiered"]:
                            tiered_events += 1
                        else:
                            trimmed_events += 1
                        estimated_inline_saved_bytes += int(item["saved_est"])
                    elif item["needs_chunks"]:
                        live = conn.execute(
                            "SELECT deleted, privacy_tier, revision FROM raw_events WHERE id=?",
                            (item["id"],),
                        ).fetchone()
                        if (
                            live is None
                            or int(live["deleted"] or 0) != 0
                            or str(live["privacy_tier"] or "") != item["tier"]
                            or int(live["revision"] or 0) != item["revision"]
                        ):
                            skipped_concurrent_edits += 1
                            continue
                    if item["needs_chunks"]:
                        already_tracked = conn.execute(
                            "SELECT 1 FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts' LIMIT 1",
                            (item["id"],),
                        ).fetchone()
                        if already_tracked is None:
                            chunk_rows = self._build_raw_chunk_fts_rows(
                                item["id"],
                                item["full_body"],
                                title=item["title"],
                                project=item["project"],
                                privacy_tier=item["tier"],
                                has_blob=True,
                            )
                            if chunk_rows:
                                self._insert_raw_fts_rows(conn, item["id"], [], chunk_rows)
                                chunked_events += 1
                        existing_chunked.add(item["id"])

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "before_bytes": before_bytes,
                "estimated_inline_saved_bytes": estimated_inline_saved_bytes,
                "would_tier_events": tiered_events,
                "would_trim_events": trimmed_events,
                "would_chunk_events": chunked_events,
                "skipped_missing_blob": skipped_missing_blob,
                "raw_edges_to_delete": before_raw_edges if slim_graph else 0,
                "non_raw_edges_preserved": before_non_raw_edges,
                "fts_tables_to_optimize": fts_tables,
                "vacuum_planned": bool(vacuum and not self.in_memory),
                "invariants": {
                    "active_raw_events": before_active_raw,
                    "local_only_raw_events": before_local_only_raw,
                    "deleted_raw_events": before_deleted_raw,
                },
            }

        # Purge any stale raw_chunks_fts rows for deleted or local_only records by rowid (O(1) each).
        if has_chunks_fts:
            with self._tx(True) as conn:
                stale_rows = conn.execute(
                    """SELECT f.rowid, f.raw_id
                       FROM raw_chunks_fts f
                       LEFT JOIN raw_events r ON r.id = f.raw_id
                       WHERE r.id IS NULL OR r.deleted != 0 OR r.privacy_tier = 'local_only'"""
                ).fetchall()
                if stale_rows:
                    stale_rowids = [(int(r[0]),) for r in stale_rows]
                    stale_raw_ids = sorted({str(r[1]) for r in stale_rows})
                    conn.executemany("DELETE FROM raw_chunks_fts WHERE rowid=?", stale_rowids)
                    conn.executemany(
                        "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts'",
                        [(sid,) for sid in stale_raw_ids],
                    )
                    purged_stale_chunk_events = len(stale_raw_ids)

        # Drop raw entity_edges in bounded batches when slim_graph=True.
        deleted_raw_edges = 0
        if slim_graph and before_raw_edges > 0:
            while True:
                with self._tx(True) as conn:
                    cur = conn.execute(
                        """DELETE FROM entity_edges
                           WHERE rowid IN (
                               SELECT rowid FROM entity_edges WHERE item_kind = 'raw' LIMIT 50000
                           )"""
                    )
                    n = int(cur.rowcount or 0)
                if n <= 0:
                    break
                deleted_raw_edges += n
            self._invalidate_entity_df_cache()

        # Optimize FTS5 b-trees without losing any indexed tokens.
        fts_optimized: list[str] = []
        if fts_tables:
            with self._tx(True) as conn:
                for tbl in fts_tables:
                    conn.execute(f"INSERT INTO {tbl}({tbl}) VALUES('optimize')")
                    fts_optimized.append(tbl)

        # Verify privacy & non-destructive invariants before VACUUM.
        with self._tx(False) as conn:
            after_active_raw = int(
                conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted = 0").fetchone()[0]
            )
            after_local_only_raw = int(
                conn.execute(
                    "SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND privacy_tier = 'local_only'"
                ).fetchone()[0]
            )
            after_deleted_raw = int(
                conn.execute("SELECT COUNT(*) FROM raw_events WHERE deleted != 0").fetchone()[0]
            )
            local_only_chunk_leaks = (
                int(
                    conn.execute(
                        """SELECT COUNT(*)
                           FROM raw_chunks_fts f
                           JOIN raw_events r ON r.id = f.raw_id
                           WHERE r.deleted != 0 OR r.privacy_tier = 'local_only'"""
                    ).fetchone()[0]
                )
                if has_chunks_fts
                else 0
            )
            if (
                local_only_chunk_leaks != 0
                or (after_active_raw + after_deleted_raw) < (before_active_raw + before_deleted_raw)
            ):
                raise sqlite3.IntegrityError(
                    "L1 index compaction invariant violation: "
                    f"total_raw {before_active_raw + before_deleted_raw}->{after_active_raw + after_deleted_raw}, "
                    f"chunk_leaks={local_only_chunk_leaks}"
                )

        vacuumed = False
        vacuum_skipped_reason: str | None = None
        quick_check = "ok"
        if not self.in_memory:
            vconn = sqlite3.connect(str(self.db_path), timeout=60, isolation_level=None)
            try:
                chk = vconn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if vacuum:
                    if chk is not None and int(chk[0]) != 0:
                        vacuum_skipped_reason = "database_busy"
                    else:
                        db_sz = self.db_path.stat().st_size if self.db_path.is_file() else 0
                        wal_p = Path(f"{self.db_path}-wal")
                        wal_sz = wal_p.stat().st_size if wal_p.is_file() and not wal_p.is_symlink() else 0
                        free_bytes = shutil.disk_usage(self.db_path.parent).free
                        if free_bytes >= max(256 * 1024 * 1024, (db_sz + wal_sz) * 2):
                            try:
                                vconn.execute("VACUUM")
                                vconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                                vacuumed = True
                            except sqlite3.OperationalError as exc:
                                msg = str(exc).lower()
                                if "locked" in msg or "busy" in msg:
                                    vacuum_skipped_reason = "database_locked"
                                else:
                                    raise
                        else:
                            vacuum_skipped_reason = "insufficient_disk_space"
                quick_check = str(vconn.execute("PRAGMA quick_check(1)").fetchone()[0])
                if quick_check != "ok":
                    raise sqlite3.IntegrityError(f"PRAGMA quick_check failed after compaction: {quick_check}")
            finally:
                vconn.close()
        elif self._mem_conn is not None:
            quick_check = str(self._mem_conn.execute("PRAGMA quick_check(1)").fetchone()[0])

        after_bytes = _db_disk_bytes()
        return {
            "ok": True,
            "dry_run": False,
            "before_bytes": before_bytes,
            "after_bytes": after_bytes,
            "saved_bytes": max(0, before_bytes - after_bytes),
            "estimated_inline_saved_bytes": estimated_inline_saved_bytes,
            "tiered_events": tiered_events,
            "trimmed_events": trimmed_events,
            "skipped_missing_blob": skipped_missing_blob,
            "skipped_concurrent_edits": skipped_concurrent_edits,
            "chunked_events": chunked_events,
            "purged_stale_chunk_events": purged_stale_chunk_events,
            "deleted_raw_edges": deleted_raw_edges,
            "non_raw_edges_preserved": before_non_raw_edges,
            "fts_optimized": fts_optimized,
            "vacuumed": vacuumed,
            "vacuum_skipped_reason": vacuum_skipped_reason,
            "quick_check": quick_check,
            "invariants": {
                "active_raw_events": after_active_raw,
                "local_only_raw_events": after_local_only_raw,
                "deleted_raw_events": after_deleted_raw,
                "local_only_chunk_leaks": local_only_chunk_leaks,
            },
        }

    @staticmethod
    def _list_untracked_fts_rowids(
        conn: sqlite3.Connection,
        tbl: str,
    ) -> list[int] | None:
        """Return exact FTS rowids present in `{tbl}` but absent from `raw_fts_rowids`.

        Uses FTS5's compact `{tbl}_docsize` shadow table (`id INTEGER PRIMARY KEY`) with exact
        set difference (`EXCEPT`) against `raw_fts_rowids(tbl, fts_rowid)`. Unlike naive count
        parity, exact set difference cannot be fooled when orphan `raw_fts_rowids` entries and
        genuine untracked FTS rows coexist. Returns `None` if `{tbl}_docsize` is unavailable so
        callers can fall back to bounded keyset scanning over `{tbl}`.
        """
        if tbl not in ("raw_fts", "raw_chunks_fts"):
            raise ValueError(f"Unsupported FTS table: {tbl!r}")
        docsize_tbl = f"{tbl}_docsize"
        has_docsize = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (docsize_tbl,),
            ).fetchone()
            is not None
        )
        if not has_docsize:
            return None
        try:
            return [
                int(row[0])
                for row in conn.execute(
                    f"""SELECT id FROM {docsize_tbl}
                        EXCEPT
                        SELECT fts_rowid FROM raw_fts_rowids WHERE tbl = ?""",
                    (tbl,),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            return None

    @classmethod
    def _has_untracked_fts_rows(
        cls,
        conn: sqlite3.Connection,
        tbl: str,
    ) -> bool:
        """Return True iff `{tbl}` contains at least one row not tracked in `raw_fts_rowids`."""
        untracked = cls._list_untracked_fts_rowids(conn, tbl)
        if untracked is not None:
            return bool(untracked)
        return bool(
            conn.execute(
                f"""SELECT EXISTS(
                        SELECT 1 FROM {tbl} f
                        WHERE NOT EXISTS (
                            SELECT 1 FROM raw_fts_rowids m
                            WHERE m.raw_id = f.raw_id AND m.tbl = ? AND m.fts_rowid = f.rowid
                        )
                    )""",
                (tbl,),
            ).fetchone()[0]
        )

    def prune_mechanical_tool_derived_bloat(
        self,
        dry_run: bool = True,
        batch_size: int = 2000,
        prune_fts: bool = False,
        max_batches: int | None = None,
        time_budget_s: float = 20.0,
        start_after_rowid: int = 0,
    ) -> dict[str, Any]:
        """Reversibly prune derived index bloat for mechanical AI tool turns with zero L0 deletion.

        Preserves every L0 `raw_events` row intact while executing single-pass keyset-paginated
        (`r.rowid > ?` with `NOT INDEXED`, zero `TEMP B-TREE`) bounded transactions (with
        `PRAGMA wal_checkpoint(PASSIVE)` between write batches). Each batch combines:
          1. Tagging untagged mechanical AI tool rows with `curation_tier = 'tool_trace'`
             (preserving `curated` / `manual` / `pinned` tiers).
          2. Immediately purging their derived `relation_entities`, `relation_edges`, and
             `semantic_vectors` rows via indexed `IN (...)` chunks (`<= 400` params/chunk) —
             also catching already-tagged `tool_trace` rows that still carry leftover derived rows.
          3. When `prune_fts=True`, removing tracked `raw_fts` / `raw_chunks_fts` and
             `raw_fts_rowids` rows per batch, followed by a Phase-2 untracked legacy FTS sweep
             once the keyset scan reaches the high-water `rowid` — short-circuiting immediately
             via exact `{tbl}_docsize EXCEPT raw_fts_rowids` parity when zero untracked FTS rows
             exist, and otherwise inspecting only the untracked FTS rowids in bounded chunks.

        Pass `start_after_rowid=result["next_after_rowid"]` to resume multi-call bounded runs in
        O(1) B-tree seek time. Strictly idempotent: acquires zero write locks and performs zero
        writes when already clean.
        """
        start_mono = time.monotonic()
        if not dry_run and self.read_only:
            raise HubStoreError("HubStore is open in read-only mode", 403)
        if not dry_run and (self._batch.conn is not None or self._read_snapshot.conn is not None):
            raise HubStoreError(
                "Cannot prune mechanical tool bloat inside an active batch_write() or read_snapshot()",
                409,
            )

        bsize = max(1, min(int(batch_size or 2000), 5000))
        eff_max_batches = max(0, int(max_batches)) if max_batches is not None else None
        deadline = (
            start_mono + max(0.0, float(time_budget_s))
            if time_budget_s is not None
            else None
        )
        cursor_rowid = max(0, int(start_after_rowid or 0))
        in_chunk_size = 400
        window_step = max(bsize * 25, 50_000)
        human_protected_tiers = frozenset({"curated", "manual", "pinned"})
        protected_tiers = frozenset({"tool_trace", *human_protected_tiers})
        human_protected_sql = "COALESCE(r.curation_tier, '') NOT IN ('curated', 'manual', 'pinned')"
        mech_r = mechanical_ai_tool_sql("r")

        with self._tx(False) as conn:
            has_rel = cc_relations.has_relations_tables(conn)
            has_sem = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_vectors'"
                ).fetchone()
                is not None
            )
            has_chunks_fts = self._has_raw_chunks_fts(conn)
            fts_tables = ("raw_fts", "raw_chunks_fts") if has_chunks_fts else ("raw_fts",)
            max_rowid = int(
                conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()[0] or 0
            )

        def _filter_untracked_fts_mech_chunk(
            conn: sqlite3.Connection,
            tbl: str,
            fts_rowids: list[int],
            *,
            min_raw_rowid: int = 0,
            limit: int | None = None,
        ) -> list[tuple[int, str]]:
            """Return `(fts_rowid, raw_id)` mechanical hits for candidate untracked FTS rowids."""
            if not fts_rowids:
                return []
            ph = ",".join("?" for _ in fts_rowids)
            rowid_clause = "r.rowid > ? AND " if min_raw_rowid > 0 else ""
            limit_clause = " LIMIT ?" if limit is not None else ""
            params: list[Any] = [*fts_rowids]
            if min_raw_rowid > 0:
                params.append(min_raw_rowid)
            params.append(tbl)
            if limit is not None:
                params.append(limit)
            rows = conn.execute(
                f"""SELECT f.rowid AS _rowid, f.raw_id
                    FROM {tbl} f
                    CROSS JOIN raw_events r ON r.id = f.raw_id
                    WHERE f.rowid IN ({ph})
                      AND {rowid_clause}{mech_r}
                      AND {human_protected_sql}
                      AND NOT EXISTS (
                          SELECT 1 FROM raw_fts_rowids m
                          WHERE m.raw_id = f.raw_id AND m.tbl = ? AND m.fts_rowid = f.rowid
                      ){limit_clause}""",
                params,
            ).fetchall()
            hits = [(int(row["_rowid"]), str(row["raw_id"])) for row in rows]
            hits.sort()
            return hits

        def _scan_untracked_fts_mech_range(
            conn: sqlite3.Connection,
            tbl: str,
            *,
            after_fts_rowid: int,
            max_fts_rowid: int,
            min_raw_rowid: int = 0,
            limit: int | None = None,
        ) -> list[tuple[int, str]]:
            """Bounded keyset fallback driving from `{tbl}` when `{tbl}_docsize` is unavailable."""
            rowid_clause = "r.rowid > ? AND " if min_raw_rowid > 0 else ""
            limit_clause = " LIMIT ?" if limit is not None else ""
            params: list[Any] = [after_fts_rowid, max_fts_rowid]
            if min_raw_rowid > 0:
                params.append(min_raw_rowid)
            params.append(tbl)
            if limit is not None:
                params.append(limit)
            rows = conn.execute(
                f"""SELECT f.rowid AS _rowid, f.raw_id
                    FROM {tbl} f
                    CROSS JOIN raw_events r ON r.id = f.raw_id
                    WHERE f.rowid > ? AND f.rowid <= ?
                      AND {rowid_clause}{mech_r}
                      AND {human_protected_sql}
                      AND NOT EXISTS (
                          SELECT 1 FROM raw_fts_rowids m
                          WHERE m.raw_id = f.raw_id AND m.tbl = ? AND m.fts_rowid = f.rowid
                      )
                    ORDER BY f.rowid ASC{limit_clause}""",
                params,
            ).fetchall()
            return [(int(row["_rowid"]), str(row["raw_id"])) for row in rows]

        if dry_run:
            rel_ent_expr = (
                "COALESCE(SUM((SELECT COUNT(*) FROM relation_entities re WHERE re.event_id = r.id)), 0)"
                if has_rel
                else "0"
            )
            rel_edge_expr = (
                "COALESCE(SUM((SELECT COUNT(*) FROM relation_edges rg WHERE rg.evidence_raw_id = r.id)), 0)"
                if has_rel
                else "0"
            )
            sem_vec_expr = (
                "COALESCE(SUM((SELECT COUNT(*) FROM semantic_vectors sv WHERE sv.item_kind = 'raw' AND sv.item_id = r.id)), 0)"
                if has_sem
                else "0"
            )
            raw_fts_expr = (
                "COALESCE(SUM((SELECT COUNT(*) FROM raw_fts_rowids m "
                "CROSS JOIN raw_fts f ON f.rowid = m.fts_rowid AND f.raw_id = m.raw_id "
                "WHERE m.raw_id = r.id AND m.tbl = 'raw_fts')), 0)"
                if prune_fts
                else "0"
            )
            chunks_fts_expr = (
                "COALESCE(SUM((SELECT COUNT(*) FROM raw_fts_rowids m "
                "CROSS JOIN raw_chunks_fts f ON f.rowid = m.fts_rowid AND f.raw_id = m.raw_id "
                "WHERE m.raw_id = r.id AND m.tbl = 'raw_chunks_fts')), 0)"
                if prune_fts and has_chunks_fts
                else "0"
            )
            rowid_prefix = "r.rowid > ? AND " if cursor_rowid > 0 else ""
            rowid_params: tuple[Any, ...] = (cursor_rowid,) if cursor_rowid > 0 else ()
            with self._tx(False) as conn:
                summary = conn.execute(
                    f"""SELECT
                            COALESCE(SUM(CASE
                                WHEN COALESCE(r.curation_tier, '') NOT IN ('tool_trace', 'curated', 'manual', 'pinned')
                                THEN 1 ELSE 0 END), 0),
                            {rel_ent_expr},
                            {rel_edge_expr},
                            {sem_vec_expr},
                            {raw_fts_expr},
                            {chunks_fts_expr}
                        FROM raw_events r NOT INDEXED
                        WHERE {rowid_prefix}{mech_r}
                          AND {human_protected_sql}""",
                    rowid_params,
                ).fetchone()
                tagged_events = int(summary[0] or 0)
                deleted_relation_entities = int(summary[1] or 0)
                deleted_relation_edges = int(summary[2] or 0)
                deleted_semantic_vectors = int(summary[3] or 0)
                deleted_fts_rows = int(summary[4] or 0) + int(summary[5] or 0)
                if prune_fts:
                    for tbl in fts_tables:
                        untracked_fids = self._list_untracked_fts_rowids(conn, tbl)
                        if untracked_fids is not None:
                            for start in range(0, len(untracked_fids), in_chunk_size):
                                chunk = untracked_fids[start : start + in_chunk_size]
                                deleted_fts_rows += len(
                                    _filter_untracked_fts_mech_chunk(
                                        conn, tbl, chunk, min_raw_rowid=cursor_rowid
                                    )
                                )
                        else:
                            max_fts_rid = int(
                                conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {tbl}").fetchone()[
                                    0
                                ]
                                or 0
                            )
                            fts_cursor = 0
                            while fts_cursor < max_fts_rid:
                                fts_end = min(max_fts_rid, fts_cursor + window_step)
                                deleted_fts_rows += len(
                                    _scan_untracked_fts_mech_range(
                                        conn,
                                        tbl,
                                        after_fts_rowid=fts_cursor,
                                        max_fts_rowid=fts_end,
                                        min_raw_rowid=cursor_rowid,
                                    )
                                )
                                fts_cursor = fts_end

            total_pending = (
                tagged_events
                + deleted_relation_entities
                + deleted_relation_edges
                + deleted_semantic_vectors
                + deleted_fts_rows
            )
            return {
                "dry_run": True,
                "tagged_events": tagged_events,
                "deleted_relation_entities": deleted_relation_entities,
                "deleted_relation_edges": deleted_relation_edges,
                "deleted_semantic_vectors": deleted_semantic_vectors,
                "deleted_fts_rows": deleted_fts_rows,
                "batches_written": 0,
                "next_after_rowid": cursor_rowid,
                "has_more": total_pending > 0,
                "done": total_pending == 0,
                "elapsed_ms": round((time.monotonic() - start_mono) * 1000.0, 2),
            }

        tagged_events = 0
        deleted_relation_entities = 0
        deleted_relation_edges = 0
        deleted_semantic_vectors = 0
        deleted_fts_rows = 0
        batches_written = 0
        stopped_early = False
        last_rowid = cursor_rowid

        def _budget_available() -> bool:
            nonlocal stopped_early
            if eff_max_batches is not None and batches_written >= eff_max_batches:
                stopped_early = True
                return False
            if deadline is not None and time.monotonic() >= deadline:
                stopped_early = True
                return False
            return True

        def _passive_wal_checkpoint() -> None:
            if self.in_memory or self.read_only:
                return
            with suppress(sqlite3.Error):
                ck_conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
                try:
                    ck_conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                finally:
                    ck_conn.close()

        work_clauses = [
            "COALESCE(r.curation_tier, '') NOT IN ('tool_trace', 'curated', 'manual', 'pinned')"
        ]
        if has_rel:
            work_clauses.append(
                "EXISTS (SELECT 1 FROM relation_entities re WHERE re.event_id = r.id)"
            )
            work_clauses.append(
                "EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.evidence_raw_id = r.id)"
            )
        if has_sem:
            work_clauses.append(
                "EXISTS (SELECT 1 FROM semantic_vectors sv WHERE sv.item_kind = 'raw' AND sv.item_id = r.id)"
            )
        if prune_fts:
            work_clauses.append(
                "EXISTS (SELECT 1 FROM raw_fts_rowids m WHERE m.raw_id = r.id AND m.tbl IN ('raw_fts', 'raw_chunks_fts'))"
            )
        needs_work_sql = " OR ".join(work_clauses)

        # 1. Single-pass keyset combined batch prune:
        #    Scans forward along `raw_events` rowid B-tree (`NOT INDEXED`, zero `TEMP B-TREE`),
        #    tagging untagged mechanical tool rows AND immediately deleting their derived
        #    relation_entities, relation_edges, semantic_vectors (and tracked FTS rows) in the
        #    same bounded write transaction. Also catches already-tagged `tool_trace` rows that
        #    still have leftover derived rows while opening zero write transactions on clean DBs.
        while last_rowid < max_rowid and _budget_available():
            window_end = min(max_rowid, last_rowid + window_step)
            with self._tx(False) as conn:
                rows = conn.execute(
                    f"""SELECT r.rowid AS _rowid, r.id, r.curation_tier
                        FROM raw_events r NOT INDEXED
                        WHERE r.rowid > ? AND r.rowid <= ?
                          AND {mech_r}
                          AND {human_protected_sql}
                          AND ({needs_work_sql})
                        ORDER BY r.rowid ASC
                        LIMIT ?""",
                    (last_rowid, window_end, bsize),
                ).fetchall()
                if not rows:
                    last_rowid = window_end
                    if last_rowid < max_rowid:
                        next_row = conn.execute(
                            "SELECT rowid FROM raw_events WHERE rowid > ? ORDER BY rowid ASC LIMIT 1",
                            (last_rowid,),
                        ).fetchone()
                        if next_row is None:
                            last_rowid = max_rowid
                        else:
                            next_rid = int(next_row[0])
                            if next_rid > last_rowid + 1:
                                last_rowid = next_rid - 1
                    continue

            ids = [
                str(row["id"])
                for row in rows
                if str(row["curation_tier"] or "") not in human_protected_tiers
            ]
            untagged_ids = [
                str(row["id"])
                for row in rows
                if str(row["curation_tier"] or "") not in protected_tiers
            ]
            batch_last_rowid = int(rows[-1]["_rowid"])
            if not ids:
                last_rowid = batch_last_rowid if len(rows) == bsize else window_end
                continue
            batch_sem_deleted = 0

            with self._tx(True) as conn:
                # Re-verify current curation_tier atomically inside write txn so concurrently
                # curated/manual/pinned rows never lose derived indexes.
                live_prune_ids: list[str] = []
                for start in range(0, len(ids), in_chunk_size):
                    chunk = ids[start : start + in_chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    live_prune_ids.extend(
                        str(lr[0])
                        for lr in conn.execute(
                            f"""SELECT id FROM raw_events
                                WHERE id IN ({ph})
                                  AND COALESCE(curation_tier, '') NOT IN ('curated', 'manual', 'pinned')""",
                            chunk,
                        ).fetchall()
                    )
                ids = live_prune_ids
                live_id_set = set(ids)
                untagged_ids = [uid for uid in untagged_ids if uid in live_id_set]
                if untagged_ids:
                    for start in range(0, len(untagged_ids), in_chunk_size):
                        chunk = untagged_ids[start : start + in_chunk_size]
                        ph = ",".join("?" for _ in chunk)
                        cur = conn.execute(
                            f"""UPDATE raw_events
                                SET curation_tier = 'tool_trace'
                                WHERE id IN ({ph})
                                  AND COALESCE(curation_tier, '') NOT IN ('tool_trace', 'curated', 'manual', 'pinned')""",
                            chunk,
                        )
                        tagged_events += max(0, int(cur.rowcount or 0))

                if has_rel:
                    for start in range(0, len(ids), in_chunk_size):
                        chunk = ids[start : start + in_chunk_size]
                        ph = ",".join("?" for _ in chunk)
                        cur = conn.execute(
                            f"DELETE FROM relation_entities WHERE event_id IN ({ph})",
                            chunk,
                        )
                        deleted_relation_entities += max(0, int(cur.rowcount or 0))
                        cur = conn.execute(
                            f"DELETE FROM relation_edges WHERE evidence_raw_id IN ({ph})",
                            chunk,
                        )
                        deleted_relation_edges += max(0, int(cur.rowcount or 0))

                if has_sem:
                    for start in range(0, len(ids), in_chunk_size):
                        chunk = ids[start : start + in_chunk_size]
                        ph = ",".join("?" for _ in chunk)
                        cur = conn.execute(
                            f"DELETE FROM semantic_vectors WHERE item_kind = 'raw' AND item_id IN ({ph})",
                            chunk,
                        )
                        batch_sem_deleted += max(0, int(cur.rowcount or 0))

                if prune_fts:
                    tracked_rows: list[tuple[str, str, int]] = []
                    for start in range(0, len(ids), in_chunk_size):
                        chunk = ids[start : start + in_chunk_size]
                        ph = ",".join("?" for _ in chunk)
                        for trow in conn.execute(
                            f"""SELECT raw_id, tbl, fts_rowid
                                FROM raw_fts_rowids
                                WHERE raw_id IN ({ph})
                                  AND tbl IN ('raw_fts', 'raw_chunks_fts')""",
                            chunk,
                        ).fetchall():
                            tracked_rows.append(
                                (str(trow["raw_id"]), str(trow["tbl"]), int(trow["fts_rowid"]))
                            )
                    for rid, tbl, fts_rid in tracked_rows:
                        if tbl == "raw_fts":
                            cur = conn.execute(
                                "DELETE FROM raw_fts WHERE rowid=? AND raw_id=?",
                                (fts_rid, rid),
                            )
                            deleted_fts_rows += max(0, int(cur.rowcount or 0))
                        elif tbl == "raw_chunks_fts" and has_chunks_fts:
                            cur = conn.execute(
                                "DELETE FROM raw_chunks_fts WHERE rowid=? AND raw_id=?",
                                (fts_rid, rid),
                            )
                            deleted_fts_rows += max(0, int(cur.rowcount or 0))
                        conn.execute(
                            "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl=? AND fts_rowid=?",
                            (rid, tbl, fts_rid),
                        )

            if batch_sem_deleted:
                deleted_semantic_vectors += batch_sem_deleted
                self._invalidate_semantic_cache()
            batches_written += 1
            _passive_wal_checkpoint()
            last_rowid = batch_last_rowid if len(rows) == bsize else window_end

        # 2. Optional untracked legacy FTS cleanup (pre-`raw_fts_rowids` rows) once keyset reaches `max_rowid`.
        #    Short-circuits immediately per table via exact `{tbl}_docsize EXCEPT raw_fts_rowids` parity
        #    when zero untracked FTS rows exist, and otherwise inspects only untracked FTS rowids in
        #    bounded chunks (catching both prefix and non-prefix mechanical tool rows without scanning `raw_events`).
        phase2_clean_tables: set[str] = set()
        phase2_pending_more = False
        if prune_fts and last_rowid >= max_rowid:
            def _flush_untracked_batch(tbl_name: str, batch: list[tuple[int, str]]) -> None:
                nonlocal deleted_fts_rows, batches_written
                with self._tx(True) as wconn:
                    batch_rids = sorted({rid for _, rid in batch})
                    protected_now: set[str] = set()
                    for start in range(0, len(batch_rids), in_chunk_size):
                        chunk = batch_rids[start : start + in_chunk_size]
                        ph = ",".join("?" for _ in chunk)
                        protected_now.update(
                            str(pr[0])
                            for pr in wconn.execute(
                                f"""SELECT id FROM raw_events
                                    WHERE id IN ({ph})
                                      AND COALESCE(curation_tier, '') IN ('curated', 'manual', 'pinned')""",
                                chunk,
                            ).fetchall()
                        )
                    for fts_rid, rid in batch:
                        if rid in protected_now:
                            continue
                        cur = wconn.execute(
                            f"DELETE FROM {tbl_name} WHERE rowid=? AND raw_id=?",
                            (fts_rid, rid),
                        )
                        deleted_fts_rows += max(0, int(cur.rowcount or 0))
                        wconn.execute(
                            "DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl=? AND fts_rowid=?",
                            (rid, tbl_name, fts_rid),
                        )
                batches_written += 1
                _passive_wal_checkpoint()

            for tbl in fts_tables:
                if deadline is not None and time.monotonic() >= deadline:
                    stopped_early = True
                    break
                with self._tx(False) as conn:
                    untracked_fids = self._list_untracked_fts_rowids(conn, tbl)
                if untracked_fids is not None:
                    if not untracked_fids:
                        phase2_clean_tables.add(tbl)
                        continue
                    if not _budget_available():
                        break
                    pending_hits: list[tuple[int, str]] = []
                    pos = 0
                    n_untracked = len(untracked_fids)
                    while pos < n_untracked or pending_hits:
                        probing_more = (
                            eff_max_batches is not None and batches_written >= eff_max_batches
                        )
                        target_hits = 1 if probing_more else bsize
                        while pos < n_untracked and len(pending_hits) < target_hits:
                            if deadline is not None and time.monotonic() >= deadline:
                                stopped_early = True
                                break
                            chunk = untracked_fids[pos : pos + in_chunk_size]
                            pos += len(chunk)
                            with self._tx(False) as conn:
                                hits = _filter_untracked_fts_mech_chunk(
                                    conn,
                                    tbl,
                                    chunk,
                                    limit=1 if probing_more else None,
                                )
                            if hits:
                                pending_hits.extend(hits)
                        if pending_hits:
                            if not _budget_available():
                                phase2_pending_more = True
                                break
                            batch = pending_hits[:bsize]
                            pending_hits = pending_hits[bsize:]
                            _flush_untracked_batch(tbl, batch)
                        elif stopped_early:
                            break
                    if pos >= n_untracked and not pending_hits and not stopped_early:
                        phase2_clean_tables.add(tbl)
                    if stopped_early:
                        break
                else:
                    if not _budget_available():
                        break
                    with self._tx(False) as conn:
                        max_fts_rid = int(
                            conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {tbl}").fetchone()[0]
                            or 0
                        )
                    fts_cursor = 0
                    while fts_cursor < max_fts_rid:
                        if deadline is not None and time.monotonic() >= deadline:
                            stopped_early = True
                            break
                        fts_end = min(max_fts_rid, fts_cursor + window_step)
                        probing_more = (
                            eff_max_batches is not None and batches_written >= eff_max_batches
                        )
                        with self._tx(False) as conn:
                            hits = _scan_untracked_fts_mech_range(
                                conn,
                                tbl,
                                after_fts_rowid=fts_cursor,
                                max_fts_rowid=fts_end,
                                limit=1 if probing_more else bsize,
                            )
                            if not hits:
                                fts_cursor = fts_end
                                if fts_cursor < max_fts_rid:
                                    next_frow = conn.execute(
                                        f"SELECT rowid FROM {tbl} WHERE rowid > ? ORDER BY rowid ASC LIMIT 1",
                                        (fts_cursor,),
                                    ).fetchone()
                                    if next_frow is None:
                                        fts_cursor = max_fts_rid
                                    else:
                                        next_fid = int(next_frow[0])
                                        if next_fid > fts_cursor + 1:
                                            fts_cursor = next_fid - 1
                                continue
                        if not _budget_available():
                            phase2_pending_more = True
                            break
                        _flush_untracked_batch(tbl, hits)
                        fts_cursor = hits[-1][0] if len(hits) == bsize else fts_end
                    if fts_cursor >= max_fts_rid and not stopped_early:
                        phase2_clean_tables.add(tbl)
                    if stopped_early:
                        break

        def _has_remaining_untracked_fts(conn: sqlite3.Connection) -> bool:
            if phase2_pending_more:
                return True
            for tbl in fts_tables:
                if tbl in phase2_clean_tables:
                    continue
                if deadline is not None and time.monotonic() >= deadline:
                    return True
                untracked_fids = self._list_untracked_fts_rowids(conn, tbl)
                if untracked_fids is not None:
                    for start in range(0, len(untracked_fids), in_chunk_size):
                        if deadline is not None and time.monotonic() >= deadline:
                            return True
                        chunk = untracked_fids[start : start + in_chunk_size]
                        if _filter_untracked_fts_mech_chunk(conn, tbl, chunk, limit=1):
                            return True
                else:
                    max_fts_rid = int(
                        conn.execute(f"SELECT COALESCE(MAX(rowid), 0) FROM {tbl}").fetchone()[0]
                        or 0
                    )
                    fts_cursor = 0
                    while fts_cursor < max_fts_rid:
                        if deadline is not None and time.monotonic() >= deadline:
                            return True
                        fts_end = min(max_fts_rid, fts_cursor + window_step)
                        if _scan_untracked_fts_mech_range(
                            conn,
                            tbl,
                            after_fts_rowid=fts_cursor,
                            max_fts_rowid=fts_end,
                            limit=1,
                        ):
                            return True
                        fts_cursor = fts_end
            return False

        has_more = False
        if stopped_early:
            deadline_hit = deadline is not None and time.monotonic() >= deadline
            if last_rowid < max_rowid:
                if deadline_hit:
                    has_more = True
                else:
                    probe_end = min(max_rowid, last_rowid + window_step)
                    with self._tx(False) as conn:
                        found = conn.execute(
                            f"""SELECT 1
                                FROM raw_events r NOT INDEXED
                                WHERE r.rowid > ? AND r.rowid <= ?
                                  AND {mech_r}
                                  AND ({needs_work_sql})
                                LIMIT 1""",
                            (last_rowid, probe_end),
                        ).fetchone()
                        if found is not None:
                            has_more = True
                        elif probe_end < max_rowid:
                            last_rowid = probe_end
                            next_row = conn.execute(
                                "SELECT rowid FROM raw_events WHERE rowid > ? ORDER BY rowid ASC LIMIT 1",
                                (last_rowid,),
                            ).fetchone()
                            if next_row is None:
                                last_rowid = max_rowid
                            else:
                                next_rid = int(next_row[0])
                                if next_rid > last_rowid + 1:
                                    last_rowid = next_rid - 1
                                has_more = True
                        else:
                            last_rowid = max_rowid
            if not has_more and prune_fts and len(phase2_clean_tables) < len(fts_tables):
                if phase2_pending_more or deadline_hit:
                    has_more = True
                else:
                    with self._tx(False) as conn:
                        has_more = _has_remaining_untracked_fts(conn)

        return {
            "dry_run": False,
            "tagged_events": tagged_events,
            "deleted_relation_entities": deleted_relation_entities,
            "deleted_relation_edges": deleted_relation_edges,
            "deleted_semantic_vectors": deleted_semantic_vectors,
            "deleted_fts_rows": deleted_fts_rows,
            "batches_written": batches_written,
            "next_after_rowid": last_rowid,
            "has_more": has_more,
            "done": not has_more,
            "elapsed_ms": round((time.monotonic() - start_mono) * 1000.0, 2),
        }

    def _rebuild_raw_indexes(self, conn: sqlite3.Connection) -> int:
        # Keep raw_events and its inbound foreign keys intact, including recording aliases,
        # review queues, cross-episode memberships and links with non-generated methods.
        conn.execute("DELETE FROM raw_fts")
        conn.execute("DELETE FROM raw_chunks_fts")
        conn.execute("DELETE FROM raw_fts_rowids")
        conn.execute("DELETE FROM entity_edges WHERE item_kind='raw'")
        conn.execute("DELETE FROM semantic_vectors WHERE item_kind='raw'")
        conn.execute("DELETE FROM event_anchors")
        if cc_relations.has_relations_tables(conn):
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
        conn.execute("DELETE FROM links WHERE method GLOB 'deterministic_*' OR method='producer_explicit@v1'")
        self._invalidate_entity_df_cache()
        self._invalidate_semantic_cache()

        indexed = 0
        now = now_ms()
        for row in conn.execute("SELECT * FROM raw_events WHERE deleted=0 ORDER BY rowid"):
            event = json.loads(row["event_json"])
            event.update(id=row["id"], project=row["project"], episode_id=row["episode_id"])
            desktop_context.strip_derived(event)
            event["anchors"] = current_anchors(event.get("anchors"), row["project"])
            digest = row["body_blob_sha256"]
            body = str(self.blobs.get_text(digest)["text"]) if digest else row["body_text"]
            self._index_raw_event(
                conn, event, title=row["title"], full_body=body, tier=row["privacy_tier"],
                has_blob=bool(digest),
            )
            self._insert_explicit_links(conn, event, now)
            self._run_deterministic_linker(
                conn, event, row["title"], row["body_text"], event["anchors"], now,
                fresh_fts=True,
            )
            indexed += 1
        # Re-mirror surviving curated links into relation_edges
        for lr in conn.execute(
            """SELECT src_id, dst_id, relation, confidence, evidence
               FROM links
               WHERE method NOT GLOB 'deterministic_*' AND method != 'producer_explicit@v1'"""
        ).fetchall():
            cc_relations.sync_curated_link_edge(
                conn,
                src_id=str(lr["src_id"]),
                dst_id=str(lr["dst_id"]),
                relation=str(lr["relation"]),
                confidence=float(lr["confidence"] or 1.0),
                evidence=str(lr["evidence"] or ""),
            )
        return indexed

    def _read_plugin_daemon_health(self, plugin_id: str) -> dict[str, Any] | None:
        """Safely read `<data_dir>/plugin_state/<plugin_id>/daemon_health.json` (rejecting symlinks)."""
        if self.in_memory:
            return None
        pid = str(plugin_id or "").strip()
        if not pid or pid.startswith(".") or "/" in pid or "\\" in pid or ".." in pid or "\x00" in pid:
            return None
        state_root = self.data_dir / "plugin_state"
        pdir = state_root / pid
        hpath = pdir / "daemon_health.json"
        if state_root.is_symlink() or pdir.is_symlink() or hpath.is_symlink():
            return None
        if not hpath.is_file():
            return None
        try:
            if hpath.stat().st_size > 65_536:
                return None
            parsed = json.loads(hpath.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    @classmethod
    def _classify_daemon_health(
        cls,
        health: dict[str, Any] | None,
    ) -> tuple[bool, str | None, str]:
        """Classify persistent `daemon_health.json` telemetry into `(is_degraded, status, error_code)`."""
        if not isinstance(health, dict) or not health:
            return False, None, ""
        status = str(health.get("status") or "").strip().lower()
        error_code = str(health.get("last_error_code") or "").strip()
        if bool(health.get("paused", False)) or status == "paused":
            return False, "paused", ""
        try:
            delivery_failures = int(health.get("consecutive_delivery_failures") or 0)
        except (TypeError, ValueError):
            delivery_failures = 0
        if status in cls._DEGRADED_DAEMON_STATUSES:
            return True, status, error_code
        if error_code and status not in cls._OK_DAEMON_STATUSES:
            return True, status or "degraded", error_code
        if delivery_failures >= 3:
            return True, status or "degraded", error_code or "delivery_failures"
        return False, status or "ok", error_code

    def _discover_plugins_for_health(self, raw_sources: set[str]) -> list[dict[str, Any]]:
        """Discover installed plugins & daemon health when `get_context_health(plugins=None)` is called."""
        if self.in_memory:
            return []
        discovered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        plugins_dir = self.data_dir / "plugins"
        state_obj: dict[str, Any] | None = None
        for state_path in (
            plugins_dir / "plugins_state.json",
            self.data_dir / "plugins_state.json",
        ):
            if state_path.is_file() and not state_path.is_symlink():
                loaded, is_corrupt = read_json_dict_safe(state_path)
                if not is_corrupt and isinstance(loaded, dict):
                    state_obj = loaded
                    break
        enabled_map = state_obj.get("enabled") if isinstance(state_obj, dict) else None
        last_syncs = state_obj.get("last_syncs") if isinstance(state_obj, dict) else None
        last_runs = state_obj.get("last_runs") if isinstance(state_obj, dict) else None

        has_installed_manifests = False
        if plugins_dir.is_dir() and not plugins_dir.is_symlink():
            with suppress(OSError):
                for entry in sorted(plugins_dir.iterdir()):
                    if entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
                        continue
                    mpath = entry / "manifest.json"
                    if mpath.is_symlink() or not mpath.is_file():
                        continue
                    try:
                        manifest = json.loads(mpath.read_text(encoding="utf-8", errors="replace"))
                    except (OSError, ValueError, TypeError):
                        continue
                    if not isinstance(manifest, dict):
                        continue
                    pid = str(manifest.get("id") or entry.name).strip()
                    ns = str(manifest.get("source_namespace") or "").strip().lower()
                    if not pid or not ns:
                        continue
                    has_installed_manifests = True
                    seen_ids.add(pid)
                    if isinstance(enabled_map, dict):
                        enabled = bool(enabled_map.get(pid, False))
                    else:
                        enabled = True
                    last_run = None
                    if isinstance(last_syncs, dict) and isinstance(last_syncs.get(pid), dict):
                        last_run = last_syncs.get(pid)
                    elif isinstance(last_runs, dict) and isinstance(last_runs.get(pid), dict):
                        last_run = last_runs.get(pid)
                    discovered.append(
                        {
                            "id": pid,
                            "name": str(manifest.get("name") or pid),
                            "source_namespace": ns,
                            "schema_version": int(manifest.get("schema_version") or 1),
                            "consumption_mode": str(manifest.get("consumption_mode") or ""),
                            "default_privacy": str(manifest.get("default_privacy") or ""),
                            "enabled": enabled,
                            "last_run": last_run,
                        }
                    )

        # Fallback for lightweight stores that only have plugin_state/<id>/daemon_health.json
        # (never picks up orphaned plugin_state dirs when an installed plugins/ directory exists).
        state_root = self.data_dir / "plugin_state"
        if not has_installed_manifests and state_root.is_dir() and not state_root.is_symlink():
            with suppress(OSError):
                for pdir in sorted(state_root.iterdir()):
                    if pdir.is_symlink() or not pdir.is_dir() or pdir.name.startswith("."):
                        continue
                    pid = pdir.name.strip()
                    if not pid or pid in seen_ids:
                        continue
                    if isinstance(enabled_map, dict) and not bool(enabled_map.get(pid, False)):
                        continue
                    dhealth = self._read_plugin_daemon_health(pid)
                    if not dhealth:
                        continue
                    ns = str(
                        dhealth.get("source_namespace") or dhealth.get("source") or ""
                    ).strip().lower()
                    if not ns:
                        low_pid = pid.lower()
                        prefix = "rawmemory-connector-"
                        suffix = low_pid[len(prefix) :] if low_pid.startswith(prefix) else low_pid
                        if suffix in raw_sources:
                            ns = suffix
                        else:
                            for cand in sorted(raw_sources):
                                if cand.endswith(f".{suffix}") or cand == suffix:
                                    ns = cand
                                    break
                    if not ns:
                        continue
                    discovered.append(
                        {
                            "id": pid,
                            "name": str(dhealth.get("plugin_name") or ""),
                            "source_namespace": ns,
                            "enabled": True,
                            "daemon_health": dhealth,
                        }
                    )
        return discovered

    @staticmethod
    def _daemon_degraded_detail(error_code: str) -> str:
        code = str(error_code or "").strip().lower()
        if code == "tcc_accessibility_denied":
            return "辅助功能权限未授予，实时消息监听已降级，请在系统设置中开启辅助功能权限。"
        if code == "tcc_screen_capture_denied":
            return "屏幕录制权限未授予，后台采集已降级，请在系统设置中开启屏幕录制权限。"
        if code == "tcc_screen_and_accessibility_denied":
            return "屏幕录制与辅助功能权限未授予，请在系统设置中开启权限后重试。"
        if code:
            return f"后台采集进程状态异常（{code}），请前往连接器面板检查授权或运行状态。"
        return "后台采集进程运行降级，请前往连接器面板检查授权或运行状态。"

    def get_context_health(
        self,
        *,
        plugins: list[dict[str, Any]] | None = None,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        """Compute fast 6-dimension Context Health summary + per-source funnel metrics."""
        cur_ms = int(now_ms) if now_ms is not None else _current_now_ms()
        default_labels: dict[str, str] = {
            "ai_chat": "AI 对话",
            "browser": "浏览器",
            "clipboard": "剪贴板",
            "voice": "语音记录",
            "window": "窗口焦点",
            "vault": "加密资料库",
            "notes.manual": "手动记录",
            "agent.memory": "外部 Agent 记忆",
            "notes.obsidian": "本地笔记",
            "calendar.local": "日历日程",
            "dev.github": "代码仓库",
            "dev.git": "本地代码库",
            "dev.issues": "项目工单",
            "dev.linear": "项目工单",
            "dev.releases": "构建与发布",
            "email.local": "本地邮件",
        }
        default_modes: dict[str, str] = {
            "calendar.local": "live_state",
            "dev.github": "hybrid",
            "dev.git": "hybrid",
            "dev.issues": "hybrid",
            "dev.linear": "hybrid",
            "dev.releases": "hybrid",
        }
        plugin_by_src: dict[str, dict[str, Any]] = {}
        for pl in plugins or []:
            if not isinstance(pl, dict):
                continue
            ns = str(pl.get("source_namespace") or "").strip().lower()
            if ns:
                plugin_by_src[ns] = pl

        raw_stats: dict[str, dict[str, int]] = {}
        ep_stats: dict[str, dict[str, int]] = {}
        mem_stats: dict[str, dict[str, int]] = {}
        dec_stats: dict[str, int] = {}
        rules_by_src: dict[str, str] = {}
        total_raw = 0
        total_empty_raw = 0
        overdue_ttl_cnt = 0
        secret_tier_leaks = 0

        with self._tx(False) as conn:
            live_counts_by_src = live_state.active_counts(conn, cur_ms)
            live_total = sum(live_counts_by_src.values())
            m_cols = self._memory_columns(conn)
            raw_indexes = {
                str(r[1]) for r in conn.execute("PRAGMA index_list(raw_events)").fetchall()
            }
            used_indexed_health = False
            if (
                "idx_raw_active_source_health" in raw_indexes
                and "idx_raw_active_empty_content" in raw_indexes
                and "idx_raw_active_secret_leaks" in raw_indexes
            ):
                try:
                    empty_by_src: dict[str, int] = {}
                    for erow in conn.execute(
                        f"""SELECT source, COUNT(*) AS empty_cnt
                            FROM raw_events INDEXED BY idx_raw_active_empty_content
                            WHERE {_RAW_EMPTY_CONTENT_PRED_SQL}
                            GROUP BY source"""
                    ).fetchall():
                        empty_by_src[str(erow["source"] or "")] = int(erow["empty_cnt"] or 0)

                    for row in conn.execute(
                        """SELECT source,
                                  COUNT(*) AS total,
                                  SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                                  SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                                  MAX(COALESCE(created_at, t_start)) AS last_ts
                           FROM raw_events INDEXED BY idx_raw_active_source_health
                           WHERE deleted = 0
                           GROUP BY source"""
                    ).fetchall():
                        src = str(row["source"] or "")
                        t = int(row["total"] or 0)
                        e = int(empty_by_src.get(src, 0))
                        total_raw += t
                        total_empty_raw += e
                        raw_stats[src] = {
                            "raw_total": t,
                            "shareable_total": int(row["shareable"] or 0),
                            "local_only_total": int(row["local_only"] or 0),
                            "empty_cnt": e,
                            "last_event_at_ms": int(row["last_ts"] or 0),
                        }
                    secret_tier_leaks = int(
                        conn.execute(
                            f"""SELECT COUNT(*)
                                FROM raw_events INDEXED BY idx_raw_active_secret_leaks
                                WHERE {_RAW_SECRET_LEAK_PRED_SQL}"""
                        ).fetchone()[0]
                        or 0
                    )
                    used_indexed_health = True
                except sqlite3.OperationalError:
                    raw_stats.clear()
                    total_raw = 0
                    total_empty_raw = 0
                    secret_tier_leaks = 0
                    used_indexed_health = False

            if not used_indexed_health:
                # Single-pass fallback for unmigrated/read-only DBs: combines source stats, empty check,
                # and secret-tag leak detection into one scan with title-first and fast INSTR short-circuits.
                for row in conn.execute(
                    f"""SELECT source,
                               COUNT(*) AS total,
                               SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                               SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                               SUM(CASE WHEN LENGTH(TRIM(COALESCE(title, ''))) = 0
                                         AND LENGTH(TRIM(COALESCE(body_text, ''))) = 0 THEN 1 ELSE 0 END) AS empty_cnt,
                               MAX(COALESCE(created_at, t_start)) AS last_ts,
                               SUM(CASE WHEN privacy_tier != 'local_only'
                                         AND INSTR(COALESCE(event_json, ''), 'pii_tags') > 0
                                         AND (
                                             INSTR(event_json, 'openai_key') > 0
                                             OR INSTR(event_json, 'anthropic_key') > 0
                                             OR INSTR(event_json, 'github_token') > 0
                                             OR INSTR(event_json, 'github_pat') > 0
                                             OR INSTR(event_json, 'aws_key') > 0
                                             OR INSTR(event_json, 'private_key') > 0
                                             OR INSTR(event_json, 'bearer_jwt') > 0
                                             OR event_json LIKE '%_key%'
                                             OR event_json LIKE '%_token%'
                                             OR event_json LIKE '%github_pat%'
                                             OR event_json LIKE '%bearer_jwt%'
                                         )
                                         AND ({_SECRET_PII_TAGS_SQL})
                                    THEN 1 ELSE 0 END) AS secret_leaks
                        FROM raw_events
                        WHERE deleted = 0
                        GROUP BY source"""
                ).fetchall():
                    src = str(row["source"] or "")
                    t = int(row["total"] or 0)
                    e = int(row["empty_cnt"] or 0)
                    total_raw += t
                    total_empty_raw += e
                    secret_tier_leaks += int(row["secret_leaks"] or 0)
                    raw_stats[src] = {
                        "raw_total": t,
                        "shareable_total": int(row["shareable"] or 0),
                        "local_only_total": int(row["local_only"] or 0),
                        "empty_cnt": e,
                        "last_event_at_ms": int(row["last_ts"] or 0),
                    }

            for row in conn.execute(
                """SELECT primary_source,
                          SUM(CASE WHEN status = 'pending_curation' AND privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS ep_pending,
                          SUM(CASE WHEN status = 'curated' THEN 1 ELSE 0 END) AS ep_curated,
                          SUM(CASE WHEN status = 'skipped_low_signal' THEN 1 ELSE 0 END) AS ep_skipped,
                          MIN(CASE WHEN status = 'pending_curation' AND privacy_tier != 'local_only' THEN created_at END) AS oldest_pending
                   FROM episodes
                   GROUP BY primary_source"""
            ).fetchall():
                src = str(row["primary_source"] or "")
                ep_stats[src] = {
                    "episodes_pending": int(row["ep_pending"] or 0),
                    "episodes_curated": int(row["ep_curated"] or 0),
                    "episodes_skipped": int(row["ep_skipped"] or 0),
                    "oldest_pending_ms": int(row["oldest_pending"] or 0),
                }

            memory = curation_funnel(conn, "memory", now=cur_ms, memory_columns=m_cols)
            decision = curation_funnel(conn, "decision", now=cur_ms, memory_columns=m_cols)
            total_active_mems = memory.visible
            recalled_mems_cnt = memory.recalled
            total_recalls = memory.total_recalls
            for src, count in memory.by_source.items():
                mem_stats[src] = {"memories_count": count, "recalled_count": memory.recalls[src]}
            dec_stats.update(decision.by_source)
            dangling_mem_leaks = memory.withheld[Withheld.RESTRICTED]
            dangling_dec_leaks = decision.withheld[Withheld.RESTRICTED]
            blocked = memory.withheld + decision.withheld

            for rule in conn.execute(
                "SELECT scope, match_value, default_tier FROM privacy_rules WHERE scope = 'source' ORDER BY priority ASC, id ASC"
            ).fetchall():
                mv = str(rule["match_value"] or "").strip().lower()
                if mv and mv not in rules_by_src:
                    rules_by_src[mv] = str(rule["default_tier"] or "local_only")

            decayed_filter = "AND COALESCE(m.decayed, 0) = 0" if "decayed" in m_cols else ""
            if "expires_at" in m_cols:
                overdue_ttl_cnt = int(
                    conn.execute(
                        f"""SELECT COUNT(*) FROM memories m
                            WHERE m.deleted = 0 AND m.expires_at IS NOT NULL
                              AND m.expires_at <= ? {decayed_filter}""",
                        (cur_ms,),
                    ).fetchone()[0]
                    or 0
                )

        from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

        mem_dir_for_health = (
            memory_root_dir(self.data_dir)
            if (not self.in_memory and is_markdown_memory_active(self.data_dir))
            else None
        )
        mem_md_lines, markdown_private_leaks = check_generated_index(
            self.markdown,
            memory.protected | decision.protected,
            memory_dir=mem_dir_for_health,
        )

        if plugins is None:
            for pl in self._discover_plugins_for_health(set(raw_stats.keys())):
                ns = str(pl.get("source_namespace") or "").strip().lower()
                if ns and ns not in plugin_by_src:
                    plugin_by_src[ns] = pl

        all_sources = sorted(set(raw_stats.keys()) | set(ep_stats.keys()) | set(plugin_by_src.keys()))
        curated_by_src = {s: ep_stats.get(s, {}).get("episodes_curated", 0) for s in all_sources}

        sources_out: list[dict[str, Any]] = []
        by_source: dict[str, dict[str, Any]] = {}
        failing_plugins: list[dict[str, Any]] = []
        transient_degraded_plugins: list[dict[str, Any]] = []
        starving_sources: list[dict[str, Any]] = []
        stale_sources: list[dict[str, Any]] = []

        for src in all_sources:
            if not src or src in {"vault", "notes.manual", "agent.memory"}:
                continue
            pl = plugin_by_src.get(src)
            r_st = raw_stats.get(src, {})
            e_st = ep_stats.get(src, {})
            m_st = mem_stats.get(src, {})
            raw_tot = int(r_st.get("raw_total", 0))
            share_tot = int(r_st.get("shareable_total", 0))
            lo_tot = int(r_st.get("local_only_total", 0))
            ep_pend = int(e_st.get("episodes_pending", 0))
            ep_cur = int(e_st.get("episodes_curated", 0))
            ep_skip = int(e_st.get("episodes_skipped", 0))
            oldest_pend = int(e_st.get("oldest_pending_ms", 0))
            mem_cnt = int(m_st.get("memories_count", 0))
            rec_cnt = int(m_st.get("recalled_count", 0))
            dec_cnt = int(dec_stats.get(src, 0))
            live_cnt = int(live_counts_by_src.get(src, 0))
            last_ev_ms = int(r_st.get("last_event_at_ms", 0))

            cmode = str((pl or {}).get("consumption_mode") or "").strip().lower()
            if cmode not in {"narrative", "live_state", "hybrid"}:
                if src in default_modes:
                    cmode = default_modes[src]
                elif src.startswith("calendar."):
                    cmode = "live_state"
                elif src.startswith(("tasks.", "dev.")):
                    cmode = "hybrid"
                else:
                    cmode = "narrative"
            elif pl and pl.get("schema_version", 1) == 1 and cmode == "narrative" and (
                src in default_modes or src.startswith("dev.")
            ):
                cmode = default_modes.get(src, "hybrid")

            src_root = src.split(".")[0]
            eff_priv = str(
                (pl or {}).get("effective_privacy")
                or (pl or {}).get("default_privacy")
                or rules_by_src.get(src)
                or rules_by_src.get(src_root)
                or "local_only"
            )
            label = str((pl or {}).get("name") or default_labels.get(src) or src)
            enabled = bool(pl.get("enabled", True)) if pl else True
            last_run = (pl or {}).get("last_run") if isinstance((pl or {}).get("last_run"), dict) else None
            last_sync_ok = True if last_run is None else bool(last_run.get("ok", True))
            last_sync_at = live_state.sync_time(last_run, cur_ms)
            last_success = last_sync_at if last_sync_ok else live_state.sync_time(
                last_run, cur_ms, "last_success_at_ms",
            )
            fresh_at = max(last_ev_ms, last_success or 0)

            last_sync_status = (
                str(last_run.get("status") or ("ok" if last_sync_ok else "error")).strip().lower()
                if last_run is not None
                else ("ok" if last_sync_ok else "error")
            )
            raw_consec_deg = last_run.get("consecutive_degraded") if last_run is not None else None
            has_consec_deg = raw_consec_deg is not None and not isinstance(raw_consec_deg, bool)
            if has_consec_deg:
                try:
                    consecutive_degraded = max(0, int(raw_consec_deg))
                except (TypeError, ValueError):
                    has_consec_deg = False
                    consecutive_degraded = 0
            else:
                consecutive_degraded = 0

            raw_consec_fail = last_run.get("consecutive_failures") if last_run is not None else None
            if raw_consec_fail is not None and not isinstance(raw_consec_fail, bool):
                try:
                    consecutive_failures = max(0, int(raw_consec_fail))
                except (TypeError, ValueError):
                    consecutive_failures = 0 if last_sync_ok else 1
            elif last_sync_ok:
                consecutive_failures = 0
            elif has_consec_deg:
                consecutive_failures = consecutive_degraded
            else:
                consecutive_failures = 1

            # Inspect persistent plugin daemon health (`plugin_state/<id>/daemon_health.json`)
            daemon_health_doc: dict[str, Any] | None = None
            if pl and enabled:
                embedded_dh = pl.get("daemon_health")
                if isinstance(embedded_dh, dict):
                    daemon_health_doc = embedded_dh
                elif pl.get("id"):
                    daemon_health_doc = self._read_plugin_daemon_health(str(pl["id"]))
            daemon_degraded, daemon_status, daemon_error_code = self._classify_daemon_health(
                daemon_health_doc
            )

            # Staleness uses real last ingested event timestamp (`last_ev_ms`) for continuous
            # builtins (3d) and continuous narrative channels/plugins (7d) so silent-`ok` stalls
            # cannot hide behind `last_success`. Low-cadence personal knowledge bases (`notes.*`)
            # stay fresh when the backing connector reports a healthy sync (`last_sync_ok=True`
            # with `last_success` within 7d) or fall back to 30d when no sync telemetry exists,
            # while flagging stale immediately on failed or >7d-stale syncs. live_state/hybrid
            # trackers retain 14d observation renewal.
            if src in self._HIGH_FREQ_STALE_SOURCES:
                stale_threshold_days = self._HIGH_FREQ_STALE_DAYS
                stale_ref_ms = last_ev_ms
            elif src.startswith(self._KNOWLEDGE_BASE_STALE_PREFIXES) and cmode == "narrative":
                if not last_run:
                    stale_threshold_days = self._KNOWLEDGE_BASE_STALE_DAYS
                    stale_ref_ms = last_ev_ms
                elif last_sync_ok and last_success is not None:
                    stale_threshold_days = self._NARRATIVE_STALE_DAYS
                    stale_ref_ms = max(last_ev_ms, last_success)
                else:
                    stale_threshold_days = self._NARRATIVE_STALE_DAYS
                    stale_ref_ms = last_ev_ms
            elif cmode == "narrative":
                stale_threshold_days = self._NARRATIVE_STALE_DAYS
                stale_ref_ms = last_ev_ms
            else:
                stale_threshold_days = self._LIVE_STATE_STALE_DAYS
                stale_ref_ms = fresh_at
            is_stale = bool(
                enabled
                and last_ev_ms > 0
                and (cur_ms - stale_ref_ms) > stale_threshold_days * 86_400_000
            )

            # Transient sync hysteresis: hard `error`/`timeout`/etc. and `daemon_degraded`
            # penalize Ingestion immediately; isolated `status="degraded"` blips require
            # `consecutive_degraded >= 2` (or missing legacy counter -> fail-closed).
            is_transient_degraded = bool(
                pl
                and enabled
                and not daemon_degraded
                and not last_sync_ok
                and last_sync_status == "degraded"
                and has_consec_deg
                and 1 <= consecutive_degraded < self._DEGRADED_SYNC_HYSTERESIS_COUNT
                and 1 <= consecutive_failures < self._DEGRADED_SYNC_HYSTERESIS_COUNT
            )
            is_failing_plugin = bool(
                pl
                and enabled
                and (daemon_degraded or (not last_sync_ok and not is_transient_degraded))
            )

            other_curated = any(c > 0 for s2, c in curated_by_src.items() if s2 != src)
            is_narrative_lane = cmode in {"narrative", "hybrid"} and src != "window"
            starving = bool(
                is_narrative_lane
                and (
                    (ep_pend >= 5 and (ep_cur == 0 or (mem_cnt + dec_cnt == 0 and share_tot >= 5)))
                    or (ep_pend >= 3 and ep_cur == 0 and other_curated)
                    or (ep_pend >= 10 and oldest_pend > 0 and (cur_ms - oldest_pend) >= 48 * 3_600_000)
                )
            )

            entry = {
                "source": src,
                "label": label,
                "plugin_id": str(pl["id"]) if pl and pl.get("id") else None,
                "enabled": enabled,
                "consumption_mode": cmode,
                "effective_privacy": eff_priv,
                "raw_total": raw_tot,
                "shareable_total": share_tot,
                "local_only_total": lo_tot,
                "live_active_count": live_cnt,
                "episodes_pending": ep_pend,
                "episodes_curated": ep_cur,
                "episodes_skipped": ep_skip,
                "memories_count": mem_cnt,
                "decisions_count": dec_cnt,
                "recalled_count": rec_cnt,
                "last_event_at_ms": last_ev_ms,
                "last_sync_ok": last_sync_ok,
                "last_sync_status": last_sync_status,
                "last_sync_at_ms": last_sync_at,
                "last_successful_sync_at_ms": last_success,
                "consecutive_degraded": consecutive_degraded,
                "consecutive_failures": consecutive_failures,
                "transient_degraded": is_transient_degraded,
                "daemon_status": daemon_status,
                "daemon_degraded": daemon_degraded,
                "daemon_error_code": daemon_error_code,
                "stale": is_stale,
                "stale_threshold_days": stale_threshold_days,
                "starving": starving,
            }
            sources_out.append(entry)
            by_source[src] = entry
            if is_failing_plugin:
                failing_plugins.append(entry)
            elif is_transient_degraded:
                transient_degraded_plugins.append(entry)
            if starving:
                starving_sources.append(entry)
            if is_stale:
                stale_sources.append(entry)

        def _dim_status(score: int) -> str:
            if score < 50:
                return "error"
            if score < 80:
                return "warn"
            return "healthy"

        # 1. Ingestion
        ing_score = max(0, 100 - len(failing_plugins) * 25)
        ing_summary = (
            f"{len(failing_plugins)} 个数据源同步异常"
            if failing_plugins
            else (f"{len([s for s in sources_out if s['raw_total'] > 0])} 个数据源采集中" if total_raw > 0 else "已就绪，等待首次同步")
        )

        # 2. Utilization
        total_ep_cur = sum(s["episodes_curated"] for s in sources_out if s["source"] != "window")
        total_ep_pend = sum(s["episodes_pending"] for s in sources_out if s["source"] != "window")
        util_score = 100
        util_score -= len(starving_sources) * 22
        if total_ep_pend >= 25 and total_ep_cur == 0:
            util_score -= 20
        util_score = max(0, min(100, util_score))
        util_summary = (
            f"{len(starving_sources)} 个来源有积压待整理"
            if starving_sources
            else (f"已整理 {total_ep_cur} 段上下文" if total_ep_cur > 0 else "暂无积压")
        )

        # 3. Signal-to-noise
        total_ep_all = sum(
            s["episodes_curated"] + s["episodes_pending"] + s["episodes_skipped"]
            for s in sources_out
        )
        total_ep_skip = sum(s["episodes_skipped"] for s in sources_out)
        empty_ratio = (total_empty_raw / total_raw) if total_raw > 0 else 0.0
        noise_ratio = (total_ep_skip / total_ep_all) if total_ep_all > 0 else 0.0
        stn_score = 100
        if empty_ratio > 0.15:
            stn_score -= int(min(40, (empty_ratio - 0.15) * 100))
        if noise_ratio > 0.65:
            stn_score -= int(min(30, (noise_ratio - 0.65) * 80))
        stn_score = max(0, min(100, stn_score))
        stn_summary = (
            "信号干净，低价值噪音占比低"
            if stn_score >= 80
            else "存在偏多低价值或空内容片段，建议检查采集过滤设置"
        )

        # 4. Freshness
        fresh_score = 100
        fresh_score -= min(30, (overdue_ttl_cnt + blocked[Withheld.EXPIRED]) * 10)
        fresh_score -= min(30, len(stale_sources) * 15)
        fresh_score = max(0, min(100, fresh_score))
        if overdue_ttl_cnt > 0:
            fresh_summary = f"有 {overdue_ttl_cnt} 条到期记忆待归档"
        elif blocked[Withheld.EXPIRED]:
            fresh_summary = f"{blocked[Withheld.EXPIRED]} 条记忆或决策的证据已过期，已从召回中排除"
        elif stale_sources:
            fresh_summary = f"{len(stale_sources)} 个数据源近期未采集到新内容"
        else:
            fresh_summary = (
                f"实时态势 {live_total} 条活跃，内容保持新鲜"
                if live_total
                else "近期同步与有效期状态良好"
            )

        # 5. Privacy integrity
        total_privacy_leaks = (
            dangling_mem_leaks + dangling_dec_leaks + secret_tier_leaks + markdown_private_leaks
        )
        priv_score = 100 if total_privacy_leaks == 0 else max(0, 40 - (total_privacy_leaks - 1) * 15)
        priv_summary = (
            "受检记录未发现权限不一致"
            if total_privacy_leaks == 0
            else f"发现 {total_privacy_leaks} 处可见范围不一致或私密内容泄漏风险"
        )

        # 6. Retrieval efficiency
        ret_score = 100
        if mem_md_lines > MEMORY_INDEX_MAX_LINES:
            ret_score -= 25
        if total_active_mems >= 10 and recalled_mems_cnt == 0:
            ret_score -= 15
        ret_score = max(0, min(100, ret_score))
        ret_summary = (
            f"已有 {recalled_mems_cnt}/{total_active_mems} 条记忆被 AI 召回（共 {total_recalls} 次）"
            if total_active_mems > 0
            else "等待沉淀首批可供 AI 召回的记忆"
        )

        transient_degraded_sources = [tp["source"] for tp in transient_degraded_plugins]
        dimensions = {
            "ingestion": {
                "key": "ingestion",
                "label": "数据采集",
                "score": ing_score,
                "status": _dim_status(ing_score),
                "summary": ing_summary,
                "metrics": {
                    "sources_count": len(sources_out),
                    "failing_plugins": len(failing_plugins),
                    "degraded_daemons": [
                        fp["source"] for fp in failing_plugins if fp.get("daemon_degraded")
                    ],
                    "transient_degraded_plugins": transient_degraded_sources,
                    "total_events": total_raw,
                },
            },
            "utilization": {
                "key": "utilization",
                "label": "记忆转化",
                "score": util_score,
                "status": _dim_status(util_score),
                "summary": util_summary,
                "metrics": {
                    "episodes_curated": total_ep_cur,
                    "episodes_pending": total_ep_pend,
                    "starving_sources": [s["source"] for s in starving_sources],
                },
            },
            "signal_to_noise": {
                "key": "signal_to_noise",
                "label": "信噪比",
                "score": stn_score,
                "status": _dim_status(stn_score),
                "summary": stn_summary,
                "metrics": {
                    "empty_event_ratio": round(empty_ratio, 4),
                    "skipped_noise_ratio": round(noise_ratio, 4),
                },
            },
            "freshness": {
                "key": "freshness",
                "label": "内容鲜度",
                "score": fresh_score,
                "status": _dim_status(fresh_score),
                "summary": fresh_summary,
                "metrics": {
                    "live_active_count": live_total,
                    "overdue_ttl_memories": overdue_ttl_cnt,
                    "expired_evidence_records": blocked[Withheld.EXPIRED],
                    "stale_sources": [s["source"] for s in stale_sources],
                },
            },
            "privacy_integrity": {
                "key": "privacy_integrity",
                "label": "隐私边界",
                "score": priv_score,
                "status": _dim_status(priv_score),
                "summary": priv_summary,
                "metrics": {
                    "total_leaks": total_privacy_leaks,
                    "dangling_memory_leaks": dangling_mem_leaks,
                    "dangling_decision_leaks": dangling_dec_leaks,
                    "secret_tier_leaks": secret_tier_leaks,
                    "markdown_private_leaks": markdown_private_leaks,
                    "catalog_only_records": blocked[Withheld.CATALOG],
                    "restricted_voice_records": blocked[Withheld.VOICE],
                },
            },
            "retrieval_efficiency": {
                "key": "retrieval_efficiency",
                "label": "召回效能",
                "score": ret_score,
                "status": _dim_status(ret_score),
                "summary": ret_summary,
                "metrics": {
                    "active_memories": total_active_mems,
                    "recalled_memories": recalled_mems_cnt,
                    "total_recalls": total_recalls,
                    "memory_index_lines": mem_md_lines,
                    "memory_index_within_cap": mem_md_lines <= MEMORY_INDEX_MAX_LINES,
                },
            },
        }

        alerts: list[dict[str, Any]] = []
        if total_privacy_leaks > 0:
            alerts.append(
                {
                    "id": "privacy:integrity",
                    "dimension": "privacy_integrity",
                    "severity": "error",
                    "source": None,
                    "title": f"发现 {total_privacy_leaks} 处可见范围不一致",
                    "detail": "建议前往连接器或记忆列表检查权限并重新同步索引。",
                    "action": "open_plugins",
                    "action_label": "检查权限",
                }
            )
        failing_source_set = {fp["source"] for fp in failing_plugins}
        for fp in failing_plugins:
            is_daemon_only = bool(fp.get("daemon_degraded")) and bool(fp.get("last_sync_ok", True))
            fp_title = f"{fp['label']}运行降级" if is_daemon_only else f"{fp['label']}同步异常"
            fp_detail = (
                self._daemon_degraded_detail(str(fp.get("daemon_error_code") or ""))
                if fp.get("daemon_degraded")
                else "最近一次同步未完成，请前往连接器市场查看授权或配置。"
            )
            alerts.append(
                {
                    "id": f"sync:{fp['source']}",
                    "dimension": "ingestion",
                    "severity": "error",
                    "source": fp["source"],
                    "title": fp_title,
                    "detail": fp_detail,
                    "action": "open_plugins",
                    "action_label": "查看连接器",
                }
            )
        for st in stale_sources:
            if st["source"] in failing_source_set:
                continue
            alerts.append(
                {
                    "id": f"stale:{st['source']}",
                    "dimension": "freshness",
                    "severity": "warn",
                    "source": st["source"],
                    "title": f"{st['label']}长时间未更新",
                    "detail": (
                        f"最近一次采集距今超过 {st['stale_threshold_days']} 天，"
                        "请检查对应采集器或连接器是否正常运行。"
                    ),
                    "action": "open_plugins",
                    "action_label": "检查数据源",
                }
            )
        for st in starving_sources:
            alerts.append(
                {
                    "id": f"starving:{st['source']}",
                    "dimension": "utilization",
                    "severity": "warn",
                    "source": st["source"],
                    "title": f"{st['label']}有 {st['episodes_pending']} 段内容积压待整理",
                    "detail": "已同步且允许 AI 读取，可立即触发一次记忆整理。",
                    "action": "open_dream",
                    "action_label": "前往整理",
                }
            )
        if overdue_ttl_cnt > 0:
            alerts.append(
                {
                    "id": "freshness:overdue_ttl",
                    "dimension": "freshness",
                    "severity": "warn",
                    "source": None,
                    "title": f"{overdue_ttl_cnt} 条到期记忆待收纳",
                    "detail": "打开记忆整理面板即可一键清理或顺延有效期。",
                    "action": "open_dream",
                    "action_label": "处理到期记忆",
                }
            )

        dim_list = list(dimensions.values())
        overall_score = round(sum(int(d["score"]) for d in dim_list) / max(1, len(dim_list)))
        if any(d["status"] == "error" for d in dim_list) or overall_score < 50:
            overall_status = "error"
        elif any(d["status"] == "warn" for d in dim_list) or overall_score < 80:
            overall_status = "warn"
        else:
            overall_status = "healthy"

        return {
            "overall_score": overall_score,
            "status": overall_status,
            "generated_at_ms": cur_ms,
            "dimensions": dimensions,
            "sources": sources_out,
            "by_source": by_source,
            "live_active_count": live_total,
            "transient_degraded_plugins": transient_degraded_sources,
            "alerts": alerts,
        }
