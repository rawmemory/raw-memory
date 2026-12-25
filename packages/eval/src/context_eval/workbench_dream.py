"""Standalone FastAPI router for Scheduled Daily AutoDream Control & Telemetry (REC-122)."""

from __future__ import annotations

import contextlib
import datetime
import math
import os
import platform
import sqlite3
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from context_hub.curation_rules import (
    load_curator_skill,
    reset_curator_skill,
    save_curator_skill,
)
from context_hub.dream_runner import (
    compute_next_scheduled_run_ms,
    detect_dream_runners,
    is_capture_privacy_paused,
    load_dream_config,
    run_daily_dream,
    save_dream_config,
)
from context_hub.mcp_server import default_data_dir
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.remote_mcp import audit_file_path, read_remote_audit
from context_hub.store import HubStore, HubStoreError

from .workbench_md_memory import md_card_timestamp_ms, md_memory_dir_signature


class DreamOpenAICompatIn(BaseModel):
    base_url: str | None = None
    model: str | None = None
    api_key_env: str | None = None


class DreamConfigPatchIn(BaseModel):
    enabled: bool | None = None
    runner_mode: str | None = None
    model_tier: str | None = None
    extraction_goal: str | None = None
    cli_lightweight_models: dict[str, str] | None = None
    schedule_hour: int | None = Field(default=None, ge=0, le=23)
    schedule_minute: int | None = Field(default=None, ge=0, le=59)
    lookback_hours: int | None = Field(default=None, ge=6, le=336)
    max_episodes_per_run: int | None = Field(default=None, ge=1, le=80)
    timeout_seconds: int | None = Field(default=None, ge=30, le=1200)
    failure_cooldown_hours: int | None = Field(default=None, ge=0, le=72)
    auto_triage_noise: bool | None = None
    auto_promote_procedural: bool | None = None
    allow_local_only: bool | None = None
    voice_fast_path_enabled: bool | None = None
    voice_fast_path_idle_minutes: int | None = Field(default=None, ge=1, le=120)
    voice_fast_path_max_wait_minutes: int | None = Field(default=None, ge=5, le=240)
    voice_fast_path_max_clips: int | None = Field(default=None, ge=1, le=64)
    openai_compat: DreamOpenAICompatIn | None = None


class DreamRunNowIn(BaseModel):
    date: str | None = None
    runner: str | None = None
    goal: str | None = None
    force: bool = True
    dry_run: bool = False


class DreamSkillSaveIn(BaseModel):
    markdown: str = Field(..., min_length=10, max_length=64000)


class DreamLifecycleExtendIn(BaseModel):
    memory_id: str = Field(..., min_length=1, max_length=128)
    extend_days: int | None = Field(default=None, ge=1, le=3650)
    clear_ttl: bool = False
    restore: bool = True


class DreamLifecyclePromoteIn(BaseModel):
    memory_id: str = Field(..., min_length=1, max_length=128)
    promote: bool = True
    dry_run: bool = False


class DreamLifecycleSweepIn(BaseModel):
    dry_run: bool = False
    auto_promote_procedural: bool = False
    max_unused_days: int = Field(default=30, ge=1, le=365)


def _scheduler_snapshot(data_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    plist_path = Path.home() / "Library" / "LaunchAgents" / "app.rawmemory.dream.plist"
    host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"
    return {
        "platform": platform.system(),
        "engine_host_mode": host_mode,
        "launchagent_installed": plist_path.is_file(),
        "launchagent_plist": str(plist_path),
        "enabled": bool(cfg.get("enabled", True)),
        "schedule_label": f"{int(cfg.get('schedule_hour', 23)):02d}:{int(cfg.get('schedule_minute', 30)):02d}",
        "next_scheduled_run_ms": compute_next_scheduled_run_ms(cfg),
        "privacy_paused": is_capture_privacy_paused(data_dir),
    }


def _try_sync_launchagent(data_dir: Path, cfg: dict[str, Any]) -> dict[str, Any] | None:
    if platform.system() != "Darwin":
        return None
    # Safety: never mutate the user's live ~/Library/LaunchAgents when running against a temp/test data_dir
    try:
        if Path(data_dir).expanduser().resolve() != default_data_dir().expanduser().resolve():
            return None
    except OSError:
        return None
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    if not bool(cfg.get("enabled", True)) and not (agents_dir / "app.rawmemory.dream.plist").is_file():
        return None
    try:
        from context_collectors.service import sync_dream_launchagent

        return sync_dream_launchagent(data_dir=data_dir, agents_dir=agents_dir, config=cfg, load=True)
    except Exception:
        return None


_WEEKDAY_LABELS_ZH: tuple[str, ...] = ("一", "二", "三", "四", "五", "六", "日")


def _local_day_bounds_ms(day: datetime.date, tz: datetime.tzinfo | None) -> tuple[int, int]:
    start_dt = datetime.datetime(day.year, day.month, day.day, tzinfo=tz)
    next_day = day + datetime.timedelta(days=1)
    end_dt = datetime.datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _empty_today_pulse(now_dt: datetime.datetime | None = None) -> dict[str, Any]:
    now_local = (now_dt or datetime.datetime.now().astimezone()).astimezone()
    today = now_local.date()
    days: list[dict[str, Any]] = []
    for offset in range(6, -1, -1):
        d = today - datetime.timedelta(days=offset)
        is_today = offset == 0
        days.append(
            {
                "day_key": d.isoformat(),
                "label": "今" if is_today else _WEEKDAY_LABELS_ZH[d.weekday()],
                "count": 0,
                "level": 0,
                "is_today": is_today,
            }
        )
    return {
        "recall": {
            "total_recalls": 0,
            "used_this_week": 0,
            "used_this_week_memories": 0,
            "new_this_week_memories": 0,
            "active_memories": 0,
            "memories_count": 0,
            "decisions_count": 0,
            "top_memory": None,
        },
        "rhythm": {
            "streak_days": 0,
            "days": days,
            "links_total": 0,
            "active_sources_count": 0,
        },
        "echoes": [],
        "recent_memories": [],
        "recent_feed": [],
        "recent_recalls": [],
    }


def compute_today_pulse(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime.datetime | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute Homepage pulse payload on a single read-only SQLite connection (zero N+1)."""
    now_local = (now_dt or datetime.datetime.now().astimezone()).astimezone()
    now_ts_ms = int(now_local.timestamp() * 1000)
    week_ago_ms = now_ts_ms - 7 * 86_400_000
    today = now_local.date()
    tz = now_local.tzinfo

    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }

    # ---------------- 1. Recall, Echoes, Recent Feed & Recent Recalls ----------------
    total_recalls = 0
    used_this_week = 0
    new_this_week = 0
    memories_count = 0
    decisions_count = 0
    top_memory: dict[str, Any] | None = None
    echo_rows: list[sqlite3.Row] = []
    recent_rows: list[sqlite3.Row] = []
    feed_mem_rows: list[sqlite3.Row] = []
    feed_dec_rows: list[sqlite3.Row] = []
    recalled_mem_rows: list[sqlite3.Row] = []

    md_active = data_dir is not None and is_markdown_memory_active(data_dir)
    md_echoes: list[dict[str, Any]] = []
    md_recent_memories: list[dict[str, Any]] = []
    md_recent_feed: list[dict[str, Any]] = []

    if md_active and data_dir is not None:
        ms = MarkdownMemoryStore(memory_root_dir(data_dir))
        md_cards = ms.list_cards(include_archived=False, include_expired=False)
        card_entries = sorted(
            ((c, md_card_timestamp_ms(c, ms.root)) for c in md_cards),
            key=lambda pair: (pair[1], pair[0].id),
            reverse=True,
        )
        all_ev_ids = sorted({eid for c, _ in card_entries for eid in c.evidence_ids})
        ev_source_by_id: dict[str, str] = {}
        if all_ev_ids and "raw_events" in tables:
            for idx in range(0, len(all_ev_ids), 400):
                chunk = all_ev_ids[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                for er in conn.execute(
                    f"SELECT id, source FROM raw_events WHERE deleted = 0 AND id IN ({ph})",
                    chunk,
                ).fetchall():
                    if er["source"]:
                        ev_source_by_id[str(er["id"])] = str(er["source"]).strip()

        def _md_card_ev_info(card_ev_ids: list[str]) -> tuple[int, str | None, bool]:
            cnt = len(card_ev_ids)
            if cnt == 0:
                return 0, None, False
            srcs = [ev_source_by_id[eid] for eid in card_ev_ids if eid in ev_source_by_id]
            non_manual = [s for s in srcs if s and s != "notes.manual"]
            primary = non_manual[0] if non_manual else (srcs[0] if srcs else None)
            is_manual_only = bool(srcs) and len(non_manual) == 0
            return cnt, primary, is_manual_only

        mem_entries = [(c, ts) for c, ts in card_entries if c.kind != "decision"]
        dec_entries = [(c, ts) for c, ts in card_entries if c.kind == "decision"]
        memories_count = len(mem_entries)
        decisions_count = len(dec_entries)
        new_this_week = sum(1 for _, ts in mem_entries if ts >= week_ago_ms)

        if "memories" in tables:
            m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            if "usage_count" in m_cols:
                u_row = conn.execute(
                    "SELECT COALESCE(SUM(usage_count), 0) AS total_recalls FROM memories WHERE deleted = 0"
                ).fetchone()
                if u_row is not None:
                    total_recalls = int(u_row["total_recalls"] or 0)
            if "last_used_at" in m_cols:
                w_row = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE deleted = 0 AND last_used_at IS NOT NULL AND last_used_at >= ?",
                    (week_ago_ms,),
                ).fetchone()
                if w_row is not None:
                    used_this_week = int(w_row[0] or 0)

        if mem_entries:
            top_c, top_ts = mem_entries[0]
            top_memory = {
                "id": top_c.id,
                "rel_path": top_c.rel_path,
                "title": top_c.title,
                "body": (top_c.body or top_c.summary)[:240],
                "kind": top_c.kind,
                "usage_count": 0,
                "last_used_at": None,
                "updated_at": top_ts,
            }

        for c, ts in mem_entries:
            if not (c.title.strip() or c.body.strip()):
                continue
            ev_cnt, _, is_man = _md_card_ev_info(c.evidence_ids)
            md_echoes.append(
                {
                    "id": c.id,
                    "rel_path": c.rel_path,
                    "title": c.title,
                    "body": c.body or c.summary,
                    "kind": c.kind,
                    "usage_count": 0,
                    "last_used_at": None,
                    "created_at": ts,
                    "project": c.project,
                    "evidence_count": ev_cnt,
                    "is_manual_only": is_man,
                }
            )
            if len(md_echoes) >= 8:
                break

        for c, ts in mem_entries[:5]:
            ev_cnt, primary_src, is_man = _md_card_ev_info(c.evidence_ids)
            md_recent_memories.append(
                {
                    "id": c.id,
                    "rel_path": c.rel_path,
                    "target_type": "memory",
                    "title": c.title,
                    "body": c.body or c.summary,
                    "kind": c.kind,
                    "procedural": c.kind == "workflow",
                    "privacy": "shareable",
                    "verified": c.author == "owner",
                    "primary_source": primary_src,
                    "usage_count": 0,
                    "last_used_at": None,
                    "created_at": ts,
                    "updated_at": ts,
                    "revision": 1,
                    "project": c.project,
                    "evidence_count": ev_cnt,
                    "is_manual_only": is_man,
                }
            )

        for c, ts in card_entries[:30]:
            ev_cnt, primary_src, is_man = _md_card_ev_info(c.evidence_ids)
            is_dec = c.kind == "decision"
            md_recent_feed.append(
                {
                    "id": c.id,
                    "rel_path": c.rel_path,
                    "target_type": "decision" if is_dec else "memory",
                    "kind": "decision" if is_dec else c.kind,
                    "procedural": c.kind == "workflow",
                    "title": c.title,
                    "body": (c.body or c.summary)[:360],
                    "privacy": "shareable",
                    "verified": c.author == "owner",
                    "project": c.project,
                    "primary_source": primary_src,
                    "usage_count": 0,
                    "last_used_at": None,
                    "created_at": ts,
                    "updated_at": ts,
                    "revision": 1,
                    "evidence_count": ev_cnt,
                    "is_manual_only": False if is_dec else is_man,
                }
            )
    elif "memories" in tables:
        m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        where_parts: list[str] = []
        where_params: list[Any] = []
        if "deleted" in m_cols:
            where_parts.append("deleted = 0")
        if "decayed" in m_cols:
            where_parts.append("COALESCE(decayed, 0) = 0")
        if "expires_at" in m_cols:
            where_parts.append("(expires_at IS NULL OR expires_at > ?)")
            where_params.append(now_ts_ms)
        where_sql = " AND ".join(where_parts) if where_parts else "1=1"

        # Use CAST(0 AS INTEGER) (never bare literal 0) so SQLite ORDER BY never treats it as a column ordinal.
        usage_expr = "COALESCE(usage_count, 0)" if "usage_count" in m_cols else "CAST(0 AS INTEGER)"
        last_used_expr = "last_used_at" if "last_used_at" in m_cols else "NULL"
        created_expr = "COALESCE(created_at, 0)" if "created_at" in m_cols else "CAST(0 AS INTEGER)"
        updated_expr = "COALESCE(updated_at, 0)" if "updated_at" in m_cols else "CAST(0 AS INTEGER)"
        project_expr = "project" if "project" in m_cols else "NULL"
        kind_expr = "COALESCE(kind, 'fact')" if "kind" in m_cols else "'fact'"
        title_expr = "COALESCE(title, '')" if "title" in m_cols else "''"
        body_expr = "COALESCE(body, '')" if "body" in m_cols else "''"
        privacy_expr = "COALESCE(privacy_tier, 'shareable')" if "privacy_tier" in m_cols else "'shareable'"
        trust_expr = "COALESCE(trust_level, '')" if "trust_level" in m_cols else "''"
        manual_edited_expr = "COALESCE(manual_edited, 0)" if "manual_edited" in m_cols else "CAST(0 AS INTEGER)"
        procedural_expr = "COALESCE(procedural, 0)" if "procedural" in m_cols else "CAST(0 AS INTEGER)"

        agg_row = conn.execute(
            f"""SELECT COUNT(*) AS cnt,
                       COALESCE(SUM({usage_expr}), 0) AS total_recalls,
                       COALESCE(SUM(CASE WHEN {last_used_expr} IS NOT NULL AND {last_used_expr} >= ? THEN 1 ELSE 0 END), 0) AS used_week,
                       COALESCE(SUM(CASE WHEN {created_expr} >= ? THEN 1 ELSE 0 END), 0) AS new_week
                FROM memories
                WHERE {where_sql}""",
            [week_ago_ms, week_ago_ms, *where_params],
        ).fetchone()
        if agg_row is not None:
            memories_count = int(agg_row["cnt"] or 0)
            total_recalls = int(agg_row["total_recalls"] or 0)
            used_this_week = int(agg_row["used_week"] or 0)
            new_this_week = int(agg_row["new_week"] or 0)

        top_row = conn.execute(
            f"""SELECT id,
                       {title_expr} AS title,
                       substr({body_expr}, 1, 240) AS body,
                       {kind_expr} AS kind,
                       {usage_expr} AS usage_count,
                       {last_used_expr} AS last_used_at
                FROM memories
                WHERE {where_sql}
                ORDER BY (CASE WHEN {usage_expr} > 0 THEN 0 ELSE 1 END) ASC,
                         {usage_expr} DESC,
                         COALESCE({last_used_expr}, 0) DESC,
                         {updated_expr} DESC,
                         {created_expr} DESC,
                         id ASC
                LIMIT 1""",
            where_params,
        ).fetchone()
        if top_row is not None:
            top_memory = {
                "id": str(top_row["id"]),
                "title": str(top_row["title"] or ""),
                "body": str(top_row["body"] or ""),
                "kind": str(top_row["kind"] or "fact"),
                "usage_count": int(top_row["usage_count"] or 0),
                "last_used_at": int(top_row["last_used_at"]) if top_row["last_used_at"] is not None else None,
            }

        echo_rows = conn.execute(
            f"""SELECT id,
                       {title_expr} AS title,
                       {body_expr} AS body,
                       {kind_expr} AS kind,
                       {usage_expr} AS usage_count,
                       {last_used_expr} AS last_used_at,
                       {created_expr} AS created_at,
                       {project_expr} AS project
                FROM memories
                WHERE {where_sql}
                  AND (TRIM({title_expr}) != '' OR TRIM({body_expr}) != '')
                ORDER BY (CASE WHEN {usage_expr} > 0 THEN 0 ELSE 1 END) ASC,
                         COALESCE({last_used_expr}, 0) DESC,
                         {usage_expr} DESC,
                         {updated_expr} DESC,
                         {created_expr} DESC,
                         id ASC
                LIMIT 8""",
            where_params,
        ).fetchall()

        recent_rows = conn.execute(
            f"""SELECT id,
                       {title_expr} AS title,
                       {body_expr} AS body,
                       {kind_expr} AS kind,
                       {privacy_expr} AS privacy_tier,
                       {trust_expr} AS trust_level,
                       {manual_edited_expr} AS manual_edited,
                       {procedural_expr} AS procedural,
                       {usage_expr} AS usage_count,
                       {last_used_expr} AS last_used_at,
                       {created_expr} AS created_at,
                       {updated_expr} AS updated_at,
                       {project_expr} AS project,
                       {"COALESCE(revision, 1)" if "revision" in m_cols else "1"} AS revision
                FROM memories
                WHERE {where_sql}
                ORDER BY {created_expr} DESC, {updated_expr} DESC, id DESC
                LIMIT 5""",
            where_params,
        ).fetchall()

        feed_mem_rows = conn.execute(
            f"""SELECT id,
                       {title_expr} AS title,
                       substr({body_expr}, 1, 360) AS body,
                       {kind_expr} AS kind,
                       {privacy_expr} AS privacy_tier,
                       {trust_expr} AS trust_level,
                       {manual_edited_expr} AS manual_edited,
                       {procedural_expr} AS procedural,
                       {usage_expr} AS usage_count,
                       {last_used_expr} AS last_used_at,
                       {created_expr} AS created_at,
                       {updated_expr} AS updated_at,
                       {project_expr} AS project,
                       {"COALESCE(revision, 1)" if "revision" in m_cols else "1"} AS revision
                FROM memories
                WHERE {where_sql}
                ORDER BY COALESCE(NULLIF({updated_expr}, 0), {created_expr}) DESC, {created_expr} DESC, id DESC
                LIMIT 30""",
            where_params,
        ).fetchall()

        if "last_used_at" in m_cols:
            recalled_mem_rows = conn.execute(
                f"""SELECT id,
                           {title_expr} AS title,
                           substr({body_expr}, 1, 160) AS body,
                           {kind_expr} AS kind,
                           {project_expr} AS project,
                           {usage_expr} AS usage_count,
                           {last_used_expr} AS last_used_at
                    FROM memories
                    WHERE {where_sql}
                      AND {last_used_expr} IS NOT NULL
                    ORDER BY {last_used_expr} DESC, {usage_expr} DESC, id ASC
                    LIMIT 4""",
                where_params,
            ).fetchall()

    if not md_active and "decisions" in tables:
        d_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(decisions)").fetchall()}
        d_where_sql = "status = 'active'" if "status" in d_cols else "1=1"
        decisions_count = int(
            conn.execute(f"SELECT COUNT(*) FROM decisions WHERE {d_where_sql}").fetchone()[0] or 0
        )
        d_topic_expr = "COALESCE(topic, '')" if "topic" in d_cols else "''"
        d_stmt_expr = "COALESCE(statement, '')" if "statement" in d_cols else "''"
        d_proj_expr = "project" if "project" in d_cols else "NULL"
        d_priv_expr = "COALESCE(privacy_tier, 'shareable')" if "privacy_tier" in d_cols else "'shareable'"
        d_auth_expr = "COALESCE(authority, '')" if "authority" in d_cols else "''"
        d_trust_expr = "COALESCE(trust_level, '')" if "trust_level" in d_cols else "''"
        d_created_expr = "COALESCE(created_at, 0)" if "created_at" in d_cols else "CAST(0 AS INTEGER)"
        d_updated_expr = "COALESCE(updated_at, 0)" if "updated_at" in d_cols else "CAST(0 AS INTEGER)"
        feed_dec_rows = conn.execute(
            f"""SELECT id,
                       {d_topic_expr} AS title,
                       substr({d_stmt_expr}, 1, 360) AS body,
                       {d_proj_expr} AS project,
                       {d_priv_expr} AS privacy_tier,
                       {d_auth_expr} AS authority,
                       {d_trust_expr} AS trust_level,
                       {d_created_expr} AS created_at,
                       {d_updated_expr} AS updated_at,
                       {"COALESCE(revision, 1)" if "revision" in d_cols else "1"} AS revision
                FROM decisions
                WHERE {d_where_sql}
                ORDER BY COALESCE(NULLIF({d_updated_expr}, 0), {d_created_expr}) DESC, {d_created_expr} DESC, id DESC
                LIMIT 30"""
        ).fetchall()

    ev_counts: dict[str, int] = {}
    ev_non_manual_counts: dict[str, int] = {}
    mem_primary_sources: dict[str, str] = {}
    mem_ids = sorted({str(r["id"]) for r in [*echo_rows, *recent_rows, *feed_mem_rows]})
    if mem_ids and "memory_evidence" in tables:
        ph = ",".join("?" for _ in mem_ids)
        if "raw_events" in tables:
            for er in conn.execute(
                f"""SELECT me.memory_id,
                           COUNT(*) AS cnt,
                           SUM(CASE WHEN COALESCE(r.source, '') != 'notes.manual' THEN 1 ELSE 0 END) AS non_manual_cnt,
                           COALESCE(
                               MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' AND r.source != 'notes.manual' THEN r.source END),
                               MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' THEN r.source END)
                           ) AS primary_source
                    FROM memory_evidence me
                    LEFT JOIN raw_events r ON r.id = me.raw_id
                    WHERE me.memory_id IN ({ph})
                    GROUP BY me.memory_id""",
                mem_ids,
            ).fetchall():
                mid = str(er["memory_id"])
                ev_counts[mid] = int(er["cnt"] or 0)
                ev_non_manual_counts[mid] = int(er["non_manual_cnt"] or 0)
                if er["primary_source"]:
                    mem_primary_sources[mid] = str(er["primary_source"]).strip()
        else:
            for er in conn.execute(
                f"SELECT memory_id, COUNT(*) AS cnt FROM memory_evidence WHERE memory_id IN ({ph}) GROUP BY memory_id",
                mem_ids,
            ).fetchall():
                mid = str(er["memory_id"])
                cnt = int(er["cnt"] or 0)
                ev_counts[mid] = cnt
                ev_non_manual_counts[mid] = cnt

    dec_ev_counts: dict[str, int] = {}
    dec_primary_sources: dict[str, str] = {}
    dec_ids = sorted({str(r["id"]) for r in feed_dec_rows})
    if dec_ids and "decision_evidence" in tables:
        ph = ",".join("?" for _ in dec_ids)
        if "raw_events" in tables:
            for er in conn.execute(
                f"""SELECT de.decision_id,
                           COUNT(*) AS cnt,
                           COALESCE(
                               MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' AND r.source != 'notes.manual' THEN r.source END),
                               MIN(CASE WHEN r.source IS NOT NULL AND TRIM(r.source) != '' THEN r.source END)
                           ) AS primary_source
                    FROM decision_evidence de
                    LEFT JOIN raw_events r ON r.id = de.raw_id
                    WHERE de.decision_id IN ({ph})
                    GROUP BY de.decision_id""",
                dec_ids,
            ).fetchall():
                did = str(er["decision_id"])
                dec_ev_counts[did] = int(er["cnt"] or 0)
                if er["primary_source"]:
                    dec_primary_sources[did] = str(er["primary_source"]).strip()
        else:
            for er in conn.execute(
                f"SELECT decision_id, COUNT(*) AS cnt FROM decision_evidence WHERE decision_id IN ({ph}) GROUP BY decision_id",
                dec_ids,
            ).fetchall():
                dec_ev_counts[str(er["decision_id"])] = int(er["cnt"] or 0)

    if md_active:
        echoes = md_echoes
        recent_memories = md_recent_memories
        recent_feed = md_recent_feed
    else:
        echoes = [
            {
                "id": str(r["id"]),
                "title": str(r["title"] or ""),
                "body": str(r["body"] or ""),
                "kind": str(r["kind"] or "fact"),
                "usage_count": int(r["usage_count"] or 0),
                "last_used_at": int(r["last_used_at"]) if r["last_used_at"] is not None else None,
                "created_at": int(r["created_at"] or 0),
                "project": str(r["project"]) if r["project"] is not None else None,
                "evidence_count": ev_counts.get(str(r["id"]), 0),
                "is_manual_only": bool(
                    ev_counts.get(str(r["id"]), 0) > 0 and ev_non_manual_counts.get(str(r["id"]), 0) == 0
                ),
            }
            for r in echo_rows
        ]

        recent_memories = [
            {
                "id": str(r["id"]),
                "target_type": "memory",
                "title": str(r["title"] or ""),
                "body": str(r["body"] or ""),
                "kind": str(r["kind"] or "fact"),
                "procedural": bool(int(r["procedural"] or 0)),
                "privacy": "local_only" if str(r["privacy_tier"] or "") == "local_only" else "shareable",
                "verified": bool(str(r["trust_level"] or "") == "user_direct" or int(r["manual_edited"] or 0) == 1),
                "primary_source": mem_primary_sources.get(str(r["id"])),
                "usage_count": int(r["usage_count"] or 0),
                "last_used_at": int(r["last_used_at"]) if r["last_used_at"] is not None else None,
                "created_at": int(r["created_at"] or 0),
                "updated_at": int(r["updated_at"] or 0),
                "revision": int(r["revision"] or 1),
                "project": str(r["project"]) if r["project"] is not None else None,
                "evidence_count": ev_counts.get(str(r["id"]), 0),
                "is_manual_only": bool(
                    ev_counts.get(str(r["id"]), 0) > 0 and ev_non_manual_counts.get(str(r["id"]), 0) == 0
                ),
            }
            for r in recent_rows
        ]

        merged_feed: list[dict[str, Any]] = []
        for r in feed_mem_rows:
            mid = str(r["id"])
            is_proc = bool(int(r["procedural"] or 0))
            merged_feed.append(
                {
                    "id": mid,
                    "target_type": "memory",
                    "kind": str(r["kind"] or "fact"),
                    "procedural": is_proc,
                    "title": str(r["title"] or ""),
                    "body": str(r["body"] or ""),
                    "privacy": "local_only" if str(r["privacy_tier"] or "") == "local_only" else "shareable",
                    "verified": bool(str(r["trust_level"] or "") == "user_direct" or int(r["manual_edited"] or 0) == 1),
                    "project": str(r["project"]) if r["project"] else None,
                    "primary_source": mem_primary_sources.get(mid),
                    "usage_count": int(r["usage_count"] or 0),
                    "last_used_at": int(r["last_used_at"]) if r["last_used_at"] is not None else None,
                    "created_at": int(r["created_at"] or 0),
                    "updated_at": int(r["updated_at"] or 0),
                    "revision": int(r["revision"] or 1),
                    "evidence_count": ev_counts.get(mid, 0),
                    "is_manual_only": bool(ev_counts.get(mid, 0) > 0 and ev_non_manual_counts.get(mid, 0) == 0),
                }
            )
        for r in feed_dec_rows:
            did = str(r["id"])
            merged_feed.append(
                {
                    "id": did,
                    "target_type": "decision",
                    "kind": "decision",
                    "procedural": False,
                    "title": str(r["title"] or ""),
                    "body": str(r["body"] or ""),
                    "privacy": "local_only" if str(r["privacy_tier"] or "") == "local_only" else "shareable",
                    "verified": bool(
                        str(r["authority"] or "") == "user_confirmed" or str(r["trust_level"] or "") == "user_direct"
                    ),
                    "project": str(r["project"]) if r["project"] else None,
                    "primary_source": dec_primary_sources.get(did),
                    "usage_count": 0,
                    "last_used_at": None,
                    "created_at": int(r["created_at"] or 0),
                    "updated_at": int(r["updated_at"] or 0),
                    "revision": int(r["revision"] or 1),
                    "evidence_count": dec_ev_counts.get(did, 0),
                    "is_manual_only": False,
                }
            )
        merged_feed.sort(
            key=lambda it: (int(it["updated_at"] or it["created_at"] or 0), int(it["created_at"] or 0), str(it["id"])),
            reverse=True,
        )
        recent_feed = merged_feed[:30]

    recent_recalls: list[dict[str, Any]] = []
    for r in recalled_mem_rows:
        recent_recalls.append(
            {
                "source": "local",
                "agent": "",
                "memory_id": str(r["id"]),
                "target_type": "memory",
                "kind": str(r["kind"] or "fact"),
                "title": str(r["title"] or ""),
                "body": str(r["body"] or ""),
                "project": str(r["project"]) if r["project"] else None,
                "usage_count": int(r["usage_count"] or 0),
                "count": 1,
                "ts_ms": int(r["last_used_at"]),
            }
        )

    if "remote_mcp_audit" in tables:
        ra_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(remote_mcp_audit)").fetchall()}
        if "ts_ms" in ra_cols:
            ag_expr = "COALESCE(agent_label, '')" if "agent_label" in ra_cols else "''"
            tool_expr = "COALESCE(tool, 'recall_memory')" if "tool" in ra_cols else "'recall_memory'"
            cnt_expr = "COALESCE(result_count, 0)" if "result_count" in ra_cols else "CAST(0 AS INTEGER)"
            st_cond = "WHERE status = 'ok'" if "status" in ra_cols else ""
            for ar in conn.execute(
                f"""SELECT ts_ms, {ag_expr} AS agent_label, {tool_expr} AS tool, {cnt_expr} AS result_count
                    FROM remote_mcp_audit
                    {st_cond}
                    ORDER BY ts_ms DESC
                    LIMIT 4"""
            ).fetchall():
                recent_recalls.append(
                    {
                        "source": "remote_mcp",
                        "agent": str(ar["agent_label"] or "云端 Agent"),
                        "tool": str(ar["tool"] or "recall_memory"),
                        "memory_id": "",
                        "target_type": "remote",
                        "kind": "",
                        "title": "",
                        "body": "",
                        "project": None,
                        "usage_count": 0,
                        "count": int(ar["result_count"] or 0),
                        "ts_ms": int(ar["ts_ms"] or 0),
                    }
                )

    if data_dir is not None:
        with contextlib.suppress(Exception):
            if audit_file_path(data_dir).is_file():
                for ar in read_remote_audit(data_dir, limit=8):
                    if ar.get("status") != "ok":
                        continue
                    tool_name = str(ar.get("tool") or "")
                    if tool_name not in {"recall_memory", "search_knowledge_vault", "expand_evidence"}:
                        continue
                    recent_recalls.append(
                        {
                            "source": "remote_mcp",
                            "agent": str(ar.get("agent_label") or "云端 Agent"),
                            "tool": tool_name,
                            "memory_id": "",
                            "target_type": "remote",
                            "kind": "",
                            "title": "",
                            "body": "",
                            "project": None,
                            "usage_count": 0,
                            "count": int(ar.get("result_count") or 0),
                            "ts_ms": int(ar.get("ts_ms") or 0),
                        }
                    )

    recent_recalls.sort(key=lambda it: int(it.get("ts_ms") or 0), reverse=True)
    recent_recalls = recent_recalls[:4]

    # ---------------- 2. 7-Day Rhythm, Streak, Links & Active Sources ----------------
    day_specs: list[tuple[datetime.date, int, int, bool]] = []
    for offset in range(6, -1, -1):
        d = today - datetime.timedelta(days=offset)
        ds, de = _local_day_bounds_ms(d, tz)
        day_specs.append((d, ds, de, offset == 0))

    raw_counts = [0] * 7
    streak_days = 0
    active_sources_count = 0

    if "raw_events" in tables:
        r_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(raw_events)").fetchall()}
        if "t_start" in r_cols:
            del_cond = "deleted = 0 AND " if "deleted" in r_cols else ""
            for idx, (_, ds, de, _) in enumerate(day_specs):
                row = conn.execute(
                    f"SELECT COUNT(*) FROM raw_events WHERE {del_cond}t_start >= ? AND t_start < ?",
                    (ds, de),
                ).fetchone()
                raw_counts[idx] = int(row[0] or 0) if row is not None else 0

            if "source" in r_cols:
                win7_start_ms = day_specs[0][1]
                win7_end_ms = day_specs[-1][2]
                src_row = conn.execute(
                    f"""SELECT COUNT(DISTINCT source)
                        FROM raw_events
                        WHERE {del_cond}t_start >= ? AND t_start < ?
                          AND source IS NOT NULL AND TRIM(source) != ''""",
                    (win7_start_ms, win7_end_ms),
                ).fetchone()
                active_sources_count = int(src_row[0] or 0) if src_row is not None else 0

            # Compute consecutive local calendar days up through today (with yesterday grace if today == 0)
            streak_broken = False
            for back in range(7):
                cnt = raw_counts[6 - back]
                if cnt > 0:
                    streak_days += 1
                elif back == 0:
                    continue
                else:
                    streak_broken = True
                    break

            if not streak_broken:
                for back in range(7, 366):
                    d = today - datetime.timedelta(days=back)
                    ds, de = _local_day_bounds_ms(d, tz)
                    hit = conn.execute(
                        f"SELECT 1 FROM raw_events WHERE {del_cond}t_start >= ? AND t_start < ? LIMIT 1",
                        (ds, de),
                    ).fetchone()
                    if hit is not None:
                        streak_days += 1
                    else:
                        break

    max_day_cnt = max(raw_counts) if raw_counts else 0
    days: list[dict[str, Any]] = []
    for (d, _, _, is_today), cnt in zip(day_specs, raw_counts, strict=True):
        level = 0 if (cnt <= 0 or max_day_cnt <= 0) else max(1, min(5, math.ceil((cnt / max_day_cnt) * 5)))
        days.append(
            {
                "day_key": d.isoformat(),
                "label": "今" if is_today else _WEEKDAY_LABELS_ZH[d.weekday()],
                "count": cnt,
                "level": level,
                "is_today": is_today,
            }
        )

    links_total = 0
    if "links" in tables:
        link_row = conn.execute("SELECT COUNT(*) FROM links").fetchone()
        links_total = int(link_row[0] or 0) if link_row is not None else 0

    return {
        "recall": {
            "total_recalls": total_recalls,
            "used_this_week": used_this_week,
            "used_this_week_memories": used_this_week,
            "new_this_week_memories": new_this_week,
            "active_memories": memories_count + decisions_count,
            "memories_count": memories_count,
            "decisions_count": decisions_count,
            "top_memory": top_memory,
        },
        "rhythm": {
            "streak_days": streak_days,
            "days": days,
            "links_total": links_total,
            "active_sources_count": active_sources_count,
        },
        "echoes": echoes,
        "recent_memories": recent_memories,
        "recent_feed": recent_feed,
        "recent_recalls": recent_recalls,
    }


def build_dream_router(store: HubStore) -> APIRouter:
    """Expose `/api/v1/dream/*` and `/api/v1/today/pulse` endpoints cleanly decoupled from legacy routes."""
    router = APIRouter()
    run_lock = threading.Lock()
    state: dict[str, Any] = {"running": False, "last_result": None}
    pulse_ro: dict[str, Any] = {
        "lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
    }

    def _close_pulse_ro_locked() -> None:
        old = pulse_ro["conn"]
        pulse_ro["conn"] = None
        pulse_ro["inode"] = None
        pulse_ro["cache_key"] = None
        pulse_ro["cache_data"] = None
        if old is not None:
            with contextlib.suppress(Exception):
                old.close()

    # Auto-install `app.rawmemory.dream.plist` once on macOS startup when enabled=True so fresh
    # app-owned desktop installs activate nightly AutoDream scheduling out of the box.
    if (
        platform.system() == "Darwin"
        and os.environ.get("RAW_MEMORY_DISABLE_WARMUP") != "1"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        def _auto_sync_dream_plist() -> None:
            with contextlib.suppress(Exception):
                cfg_now = load_dream_config(store.data_dir)
                if not bool(cfg_now.get("enabled", True)):
                    return
                plist_path = Path.home() / "Library" / "LaunchAgents" / "app.rawmemory.dream.plist"
                if not plist_path.is_file():
                    _try_sync_launchagent(store.data_dir, cfg_now)

        threading.Thread(
            target=_auto_sync_dream_plist, name="raw-memory-dream-plist-sync", daemon=True
        ).start()

    @router.get("/api/v1/today/pulse")
    def get_today_pulse() -> dict[str, Any]:
        if getattr(store, "in_memory", False):
            with store._tx(False) as conn:
                return compute_today_pulse(conn, data_dir=store.data_dir)

        db_path = store.data_dir / "hub.sqlite3"
        audit_path = audit_file_path(store.data_dir)
        now_local = datetime.datetime.now().astimezone()
        md_sig = md_memory_dir_signature(store.data_dir)
        with pulse_ro["lock"]:
            try:
                st = db_path.stat()
            except OSError:
                _close_pulse_ro_locked()
                return _empty_today_pulse(now_local)
            try:
                st_a = audit_path.stat()
                audit_sig = (int(st_a.st_mtime_ns), int(st_a.st_size))
            except OSError:
                audit_sig = (0, 0)

            inode = (int(st.st_dev), int(st.st_ino))
            for attempt in range(2):
                try:
                    if pulse_ro["conn"] is None or pulse_ro["inode"] != inode:
                        _close_pulse_ro_locked()
                        conn = sqlite3.connect(
                            f"file:{db_path}?mode=ro",
                            uri=True,
                            check_same_thread=False,
                            timeout=1.0,
                        )
                        conn.row_factory = sqlite3.Row
                        conn.execute("PRAGMA query_only = ON")
                        conn.execute("PRAGMA temp_store = MEMORY")
                        conn.execute("PRAGMA cache_size = -16000")
                        pulse_ro["conn"] = conn
                        pulse_ro["inode"] = inode

                    conn = pulse_ro["conn"]
                    dv_row = conn.execute("PRAGMA data_version").fetchone()
                    dv = int(dv_row[0]) if dv_row is not None else 0
                    day_key = now_local.date().isoformat()
                    cache_key = (inode, dv, day_key, now_local.hour, audit_sig, md_sig)
                    if pulse_ro["cache_key"] == cache_key and pulse_ro["cache_data"] is not None:
                        return pulse_ro["cache_data"]

                    in_tx = False
                    dv_snap = dv
                    try:
                        conn.execute("BEGIN")
                        in_tx = True
                        dv_snap_row = conn.execute("PRAGMA data_version").fetchone()
                        if dv_snap_row is not None:
                            dv_snap = int(dv_snap_row[0])
                        data = compute_today_pulse(
                            conn,
                            now_dt=now_local,
                            data_dir=store.data_dir,
                        )
                    finally:
                        if in_tx:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("COMMIT")
                    pulse_ro["cache_key"] = (inode, dv_snap, day_key, now_local.hour, audit_sig, md_sig)
                    pulse_ro["cache_data"] = data
                    return data
                except sqlite3.Error:
                    _close_pulse_ro_locked()
                    if attempt == 1:
                        return _empty_today_pulse(now_local)
            return _empty_today_pulse(now_local)

    @router.get("/api/v1/dream/config")
    def get_dream_config() -> dict[str, Any]:
        cfg = load_dream_config(store.data_dir)
        latest = store.get_latest_dream_run()
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        runners = detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky)
        skill = load_curator_skill(store.data_dir)
        return {
            "config": cfg,
            "runners": runners,
            "curator_skill": {
                "name": skill["name"],
                "version": skill["version"],
                "source_path": skill["source_path"],
                "is_user_override": skill["is_user_override"],
                "default_goal": skill["default_goal"],
                "model_policy": skill["model_policy"],
            },
            "scheduler": _scheduler_snapshot(store.data_dir, cfg),
            "latest_run": latest,
            "latest_succeeded_run": latest_ok,
            "running_now": bool(state["running"]),
            "last_manual_result": state["last_result"],
        }

    @router.get("/api/v1/dream/skill")
    def get_dream_skill() -> dict[str, Any]:
        skill = load_curator_skill(store.data_dir)
        return {"ok": True, "skill": skill}

    @router.post("/api/v1/dream/skill")
    def post_dream_skill(body: DreamSkillSaveIn) -> dict[str, Any]:
        try:
            skill = save_curator_skill(store.data_dir, body.markdown)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {"ok": True, "skill": skill}

    @router.post("/api/v1/dream/skill/reset")
    def post_dream_skill_reset() -> dict[str, Any]:
        skill = reset_curator_skill(store.data_dir)
        return {"ok": True, "skill": skill}

    @router.post("/api/v1/dream/config")
    def update_dream_config(body: DreamConfigPatchIn) -> dict[str, Any]:
        patch = body.model_dump(exclude_none=True)
        cfg = save_dream_config(store.data_dir, patch)
        synced = _try_sync_launchagent(store.data_dir, cfg)
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        runners = detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky)
        return {
            "ok": True,
            "config": cfg,
            "runners": runners,
            "scheduler": _scheduler_snapshot(store.data_dir, cfg),
            "launchagent_synced": synced,
        }

    @router.get("/api/v1/dream/runners")
    def get_dream_runners() -> dict[str, Any]:
        cfg = load_dream_config(store.data_dir)
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        return detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky)

    @router.get("/api/v1/dream/runs")
    def get_dream_runs(limit: int = Query(default=15, ge=1, le=50)) -> dict[str, Any]:
        return {
            "runs": store.list_dream_runs(limit=limit),
            "running_now": bool(state["running"]),
            "last_manual_result": state["last_result"],
        }

    @router.post("/api/v1/dream/run-now")
    def post_dream_run_now(body: DreamRunNowIn | None = None) -> dict[str, Any]:
        req = body or DreamRunNowIn()
        if req.dry_run:
            return run_daily_dream(
                store,
                trigger="manual",
                if_due=False,
                force=req.force,
                dry_run=True,
                target_date=req.date,
                runner_override=req.runner,
                goal=req.goal,
            )

        with run_lock:
            if state["running"]:
                return {
                    "ok": True,
                    "accepted": False,
                    "status": "already_running",
                    "message": "AutoDream 正在整理中，请稍候片刻…",
                }
            state["running"] = True
            state["last_result"] = None

        def _worker() -> None:
            try:
                res = run_daily_dream(
                    store,
                    trigger="manual",
                    if_due=False,
                    force=req.force,
                    dry_run=False,
                    target_date=req.date,
                    runner_override=req.runner,
                    goal=req.goal,
                )
                state["last_result"] = res
            except Exception as exc:
                state["last_result"] = {"ok": False, "status": "failed", "message": str(exc)[:300]}
            finally:
                with contextlib.suppress(Exception), run_lock:
                    state["running"] = False

        t = threading.Thread(target=_worker, name="raw-memory-dream-run-now", daemon=True)
        t.start()
        return {
            "ok": True,
            "accepted": True,
            "status": "running",
            "message": "已启动后台记忆整理，完成后主 Feed 会自动刷新。",
        }

    @router.get("/api/v1/dream/lifecycle")
    def get_dream_lifecycle(
        expiring_days: int = Query(default=7, ge=1, le=90),
        recent_days: int = Query(default=30, ge=1, le=365),
    ) -> dict[str, Any]:
        return store.get_memory_lifecycle_summary(
            expiring_within_days=expiring_days,
            recent_days=recent_days,
            agent=True,
        )

    @router.post("/api/v1/dream/lifecycle/sweep")
    def post_dream_lifecycle_sweep(body: DreamLifecycleSweepIn | None = None) -> dict[str, Any]:
        req = body or DreamLifecycleSweepIn()
        return store.sweep_memory_lifecycle(
            dry_run=req.dry_run,
            record_diffs=not req.dry_run,
            include_local_only=False,
            auto_promote_procedural=req.auto_promote_procedural,
            max_unused_days=req.max_unused_days,
            actor="workbench:lifecycle",
        )

    @router.post("/api/v1/dream/lifecycle/extend")
    def post_dream_lifecycle_extend(body: DreamLifecycleExtendIn) -> dict[str, Any]:
        try:
            res = store.extend_or_restore_memory(
                body.memory_id,
                extend_days=body.extend_days,
                clear_ttl=body.clear_ttl,
                restore=body.restore,
                actor="owner",
            )
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        return {
            **res,
            "lifecycle": store.get_memory_lifecycle_summary(agent=True),
        }

    @router.post("/api/v1/dream/lifecycle/promote")
    def post_dream_lifecycle_promote(body: DreamLifecyclePromoteIn) -> dict[str, Any]:
        try:
            res = store.promote_procedural_memory(
                body.memory_id,
                promote=body.promote,
                dry_run=body.dry_run,
                actor="owner",
            )
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        return {
            **res,
            "lifecycle": store.get_memory_lifecycle_summary(agent=True),
        }

    return router
