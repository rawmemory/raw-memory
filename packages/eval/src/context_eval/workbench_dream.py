"""Standalone FastAPI router for Scheduled Daily AutoDream Control & Telemetry (REC-122)."""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import math
import os
import platform
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from context_hub import aggregate_changes
from context_hub.atomic_io import exclusive_file_lock
from context_hub.curation_rules import (
    load_curator_skill,
    reset_curator_skill,
    save_curator_skill,
)
from context_hub.dream_runner import (
    compute_next_scheduled_run_ms,
    detect_dream_runners,
    dream_config_path,
    is_capture_privacy_paused,
    load_dream_config,
    run_daily_dream,
    save_dream_config,
)
from context_hub.mcp_server import default_data_dir
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import (
    _filter_l0_visible_cards,
    is_markdown_memory_active,
    memory_root_dir,
)
from context_hub.remote_mcp import audit_file_path, read_remote_audit
from context_hub.store import HubStore, HubStoreError

from .workbench_md_memory import md_card_timestamp_ms, md_memory_dir_signature


class DreamOpenAICompatIn(BaseModel):
    base_url: str | None = None
    model: str | None = None
    api_key_env: str | None = None


class DreamConfigPatchIn(BaseModel):
    schedule_action: Literal["enable", "pause", "reschedule"] | None = None
    schedule_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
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


def _desktop_runtime() -> bool:
    # A damaged bundle must not turn into an external-engine installation.
    root = Path(sys.prefix)
    return root.parts[-3:] == ("Contents", "Resources", "runtime") and root.parents[2].suffix == ".app"


def _app_schedule(data_dir: Path, cfg: dict[str, Any]) -> tuple[Path | None, str, str]:
    from context_collectors.service import app_dream_state

    from .desktop_setup import _app_runtime_bin

    runtime = None
    state = "unavailable"
    stamp = None
    try:
        runtime = _app_runtime_bin()
        if runtime is not None:
            state = app_dream_state(data_dir, runtime, cfg)
        path = dream_config_path(data_dir)
        if path.exists():
            info = path.lstat()
            stamp = (info.st_ino, info.st_mtime_ns)
    except (ValueError, OSError, RuntimeError):
        state = "unavailable"
    revision = json.dumps([str(data_dir), str(runtime), state, cfg, stamp], sort_keys=True)
    return runtime, state, hashlib.sha256(revision.encode()).hexdigest()


def _update_app_dream(data_dir: Path, body: DreamConfigPatchIn, patch: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    from context_collectors.service import DreamScheduleError, update_app_dream_schedule

    action = body.schedule_action
    try:
        lock = data_dir / ".dream-settings.lock"
        if lock.is_symlink() or (lock.exists() and not lock.is_file()):
            raise HTTPException(409, "请先检查整理设置锁文件。")
        with exclusive_file_lock(lock):
            current = load_dream_config(data_dir)
            runtime, state, revision = _app_schedule(data_dir, current)
            if (action or body.schedule_revision) and body.schedule_revision != revision:
                raise HTTPException(409, "整理设置已在其他窗口更改，请刷新后重新确认。")
            if dream_config_path(data_dir).is_symlink():
                raise HTTPException(409, "请先检查整理设置文件。")
            if not action:
                # Older Workbench forms post the entire config on every save.
                for key in ("enabled", "schedule_hour", "schedule_minute"):
                    patch.pop(key, None)
                return (save_dream_config(data_dir, patch) if patch else current), False
            if runtime is None or state not in {"off", "configured"}:
                raise HTTPException(409, "无法确认任务归属，请在原安装版本中管理定时整理。")
            if (action == "enable") != (state == "off") or body.enabled is not (action != "pause"):
                raise HTTPException(409, "定时状态已变化，请刷新后重新确认。")
            if action == "pause":
                patch.pop("schedule_hour", None)
                patch.pop("schedule_minute", None)
            else:
                candidate = {**current, **patch}
                if action == "reschedule" and all(
                    candidate[k] == current[k] for k in ("schedule_hour", "schedule_minute")
                ):
                    raise HTTPException(409, "请选择新的定时时间。")
                if "openai_compat" in patch:
                    candidate["openai_compat"] = {**current.get("openai_compat", {}), **patch["openai_compat"]}
                if not detect_dream_runners(data_dir, config=candidate)["has_automated_runner"]:
                    raise HTTPException(409, "请先手动连接可用于整理的助手，或选择已配置的模型。")
            return update_app_dream_schedule(data_dir, runtime, current, patch, action), True
    except DreamScheduleError as exc:
        raise HTTPException(409, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "无法保存整理设置，请检查本机文件权限。") from exc


def _scheduler_snapshot(data_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    plist_path = Path.home() / "Library" / "LaunchAgents" / "app.rawmemory.dream.plist"
    host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"
    app = {}
    if _desktop_runtime():
        _, state, revision = _app_schedule(data_dir, cfg)
        app = {"app_schedule": state, "schedule_revision": revision}
        cfg = {**cfg, "enabled": state == "configured"}
    return {
        **app,
        "platform": platform.system(),
        "engine_host_mode": host_mode,
        "launchagent_installed": cfg["enabled"] if app else plist_path.is_file(),
        "launchagent_plist": str(plist_path),
        "enabled": bool(cfg.get("enabled", True)),
        "schedule_label": f"{int(cfg.get('schedule_hour', 23)):02d}:{int(cfg.get('schedule_minute', 30)):02d}",
        "next_scheduled_run_ms": compute_next_scheduled_run_ms(cfg),
        "privacy_paused": is_capture_privacy_paused(data_dir),
    }


def _try_sync_launchagent(data_dir: Path, cfg: dict[str, Any]) -> dict[str, Any] | None:
    if _desktop_runtime() or platform.system() != "Darwin":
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
_LINKS_EXACT_INLINE_THRESHOLD = 50_000
_LINKS_RECONCILE_TTL_SEC = 300.0
_LINKS_MAX_DELTA_ROWS = 50_000
_RHYTHM_RECONCILE_TTL_SEC = 600.0
_RHYTHM_MAX_DELTA_ROWS = 50_000


def _is_constant_offset_window(today: datetime.date, tz: datetime.tzinfo | None) -> bool:
    """Return True if local UTC offset is invariant across the 366-day streak lookback window."""
    if tz is None or isinstance(tz, datetime.timezone):
        return True
    base_off = datetime.datetime(today.year, today.month, today.day, tzinfo=tz).utcoffset()
    for back in range(15, 367, 15):
        d = today - datetime.timedelta(days=back)
        if datetime.datetime(d.year, d.month, d.day, tzinfo=tz).utcoffset() != base_off:
            return False
    return True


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
    links_total_override: int | None = None,
    md_cards_override: list[tuple[Any, int]] | None = None,
    _md_deadlines: list[int] | None = None,
    rhythm_override: dict[str, Any] | None = None,
    _rhythm_meta_out: dict[str, Any] | None = None,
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
        entries = ms.load_manifest()["entries"]
        if md_cards_override is not None:
            card_entries = list(md_cards_override)
        else:
            md_cards = ms.list_cards(status="active", include_expired=True)
            card_entries = sorted(
                ((c, md_card_timestamp_ms(c, ms.root)) for c in md_cards),
                key=lambda pair: (pair[1], pair[0].id),
                reverse=True,
            )
        # Reusing parsed files must never reuse a grant or extend a validity window.
        if _md_deadlines is not None:
            _md_deadlines.extend(
                deadline for c, _ in card_entries for deadline in (c.expires_at_ms, c.valid_at_ms)
                if deadline and deadline > now_ts_ms
            )
        visible = _filter_l0_visible_cards(
            data_dir, [c for c, _ in card_entries if c.kind not in {"project", "user_profile"}
                       and c.status == "active" and c.available()], conn=conn,
        )
        times = {c.rel_path: ts for c, ts in card_entries}
        card_entries = [(c, times[c.rel_path]) for c in visible]
        all_ev_ids = sorted({eid for c, _ in card_entries for eid in c.evidence_ids})
        ev_source_by_id: dict[str, str] = {}
        if all_ev_ids and "raw_events" in tables:
            for idx in range(0, len(all_ev_ids), 400):
                chunk = all_ev_ids[idx : idx + 400]
                ph = ",".join("?" for _ in chunk)
                for er in conn.execute(
                    f"SELECT id, source, valid_until FROM raw_events WHERE deleted = 0 AND id IN ({ph})",
                    chunk,
                ).fetchall():
                    if _md_deadlines is not None and er["valid_until"] is not None:
                        _md_deadlines.append(int(er["valid_until"]))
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

        def _version(c: Any) -> dict[str, Any]:
            entry = entries.get(c.rel_path, {})
            return {
                "sha256": c.sha256, "privacy": c.privacy_tier,
                "revision": entry.get("revision") or entry.get("sqlite_revision") or 1,
            }

        if mem_entries:
            top_c, top_ts = mem_entries[0]
            top_memory = {
                "id": top_c.id,
                **_version(top_c),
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
                    **_version(c),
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
                    **_version(c),
                    "verified": c.author == "owner",
                    "primary_source": primary_src,
                    "usage_count": 0,
                    "last_used_at": None,
                    "created_at": ts,
                    "updated_at": ts,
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
                    **_version(c),
                    "verified": c.author == "owner",
                    "project": c.project,
                    "primary_source": primary_src,
                    "usage_count": 0,
                    "last_used_at": None,
                    "created_at": ts,
                    "updated_at": ts,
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

    if rhythm_override is not None:
        raw_counts = [int(x) for x in rhythm_override["raw_counts"]]
        streak_days = int(rhythm_override["streak_days"])
        active_sources_count = int(rhythm_override["active_sources_count"])
    elif "raw_events" in tables:
        r_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(raw_events)").fetchall()}
        if "t_start" in r_cols:
            del_cond = "deleted = 0 AND " if "deleted" in r_cols else ""
            win7_start_ms = day_specs[0][1]
            win7_end_ms = day_specs[-1][2]
            active_sources_set: set[str] = set()
            sum_exprs = ", ".join(
                "COALESCE(SUM(CASE WHEN t_start >= ? AND t_start < ? THEN 1 ELSE 0 END), 0)"
                for _ in day_specs
            )
            bounds_params: list[int] = []
            for _, ds, de, _ in day_specs:
                bounds_params.extend((ds, de))

            if "source" in r_cols:
                for grp_row in conn.execute(
                    f"""SELECT source, {sum_exprs}
                        FROM raw_events
                        WHERE {del_cond}t_start >= ? AND t_start < ?
                        GROUP BY source""",
                    [*bounds_params, win7_start_ms, win7_end_ms],
                ).fetchall():
                    src_val = grp_row[0]
                    if src_val is not None:
                        src_s = str(src_val).strip()
                        if src_s:
                            active_sources_set.add(src_s)
                    for idx in range(7):
                        raw_counts[idx] += int(grp_row[idx + 1] or 0)
                active_sources_count = len(active_sources_set)
            else:
                cnt_row = conn.execute(
                    f"""SELECT {sum_exprs}
                        FROM raw_events
                        WHERE {del_cond}t_start >= ? AND t_start < ?""",
                    [*bounds_params, win7_start_ms, win7_end_ms],
                ).fetchone()
                if cnt_row is not None:
                    for idx in range(7):
                        raw_counts[idx] = int(cnt_row[idx] or 0)

            # Compute consecutive local calendar days up through today (with yesterday grace if today == 0)
            streak_ending_yesterday = 0
            streak_broken = False
            for back in range(1, 7):
                if raw_counts[6 - back] > 0:
                    streak_ending_yesterday += 1
                else:
                    streak_broken = True
                    break

            if not streak_broken:
                if _is_constant_offset_window(today, tz):
                    d7_s, d7_e = _local_day_bounds_ms(today - datetime.timedelta(days=7), tz)
                    rec_row = conn.execute(
                        f"""WITH RECURSIVE walk(step, ds, de) AS (
                                SELECT 0, ?, ?
                                WHERE EXISTS (
                                    SELECT 1 FROM raw_events
                                    WHERE {del_cond}t_start >= ? AND t_start < ?
                                )
                                UNION ALL
                                SELECT step + 1, ds - 86400000, ds
                                FROM walk
                                WHERE step < 358
                                  AND EXISTS (
                                      SELECT 1 FROM raw_events
                                      WHERE {del_cond}t_start >= ds - 86400000 AND t_start < ds
                                  )
                            )
                            SELECT COUNT(*) FROM walk""",
                        (d7_s, d7_e, d7_s, d7_e),
                    ).fetchone()
                    if rec_row is not None:
                        streak_ending_yesterday += int(rec_row[0] or 0)
                else:
                    for back in range(7, 366):
                        d = today - datetime.timedelta(days=back)
                        ds, de = _local_day_bounds_ms(d, tz)
                        hit = conn.execute(
                            f"SELECT 1 FROM raw_events WHERE {del_cond}t_start >= ? AND t_start < ? LIMIT 1",
                            (ds, de),
                        ).fetchone()
                        if hit is not None:
                            streak_ending_yesterday += 1
                        else:
                            break

            streak_days = streak_ending_yesterday + (1 if raw_counts[6] > 0 else 0)
            if _rhythm_meta_out is not None:
                _rhythm_meta_out.update(
                    {
                        "day_key": today.isoformat(),
                        "tz_offset_sec": int(now_local.utcoffset().total_seconds())
                        if now_local.utcoffset() is not None
                        else 0,
                        "past6_counts": list(raw_counts[:6]),
                        "today_count": int(raw_counts[6]),
                        "streak_ending_yesterday": int(streak_ending_yesterday),
                        "active_sources_set": active_sources_set,
                        "today_start_ms": int(day_specs[6][1]),
                        "today_end_ms": int(day_specs[6][2]),
                        "has_source_col": "source" in r_cols,
                    }
                )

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

    if links_total_override is not None:
        links_total = int(links_total_override)
    else:
        links_total = 0
        if "links" in tables:
            link_row = conn.execute("SELECT COUNT(*) FROM links").fetchone()
            links_total = int(link_row[0] or 0) if link_row is not None else 0

    return {
        "recall": {
            # Active Markdown cards do not inherit retired SQL usage counters.
            "total_recalls": None if md_active and memories_count + decisions_count else total_recalls,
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
    state: dict[str, Any] = {"running": False, "last_result": None, "request": None}

    def _manual_progress() -> dict[str, Any]:
        # One snapshot binds poll results to the click that initiated a run.
        with run_lock:
            return {
                "running_now": bool(state["running"]),
                "last_manual_result": state["last_result"],
                "manual_request_id": state["request"],
            }

    @router.get("/api/v1/dream/manual-progress")
    def manual_progress() -> dict[str, Any]:
        """Poll the originating request without re-probing clients or returning model output."""
        snapshot = _manual_progress()
        result = snapshot.pop("last_manual_result") or {}
        run = result.get("run") or {}
        return {
            **snapshot,
            "status": result.get("status"),
            "memories_added": int(run.get("memories_added") or 0),
            "decisions_added": int(run.get("decisions_added") or 0),
        }

    pulse_ro: dict[str, Any] = {
        "lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
        "md_sig": None,
        "md_cards": None,
        "md_deadline": None,
        "rhythm_inode": None,
        "rhythm_max_rowid": 0,
        "rhythm_reconciled_at": 0.0,
        "rhythm_meta": None,
        "links_inode": None,
        "links_revision": None,
        "links_generation": 0,
        "links_count": None,
        "links_max_rowid": 0,
        "links_reconciled_at": 0.0,
        "links_refreshing": False,
        "links_refresh_ev": None,
    }

    def _close_pulse_ro_locked() -> None:
        old = pulse_ro["conn"]
        pulse_ro["conn"] = None
        pulse_ro["inode"] = None
        pulse_ro["cache_key"] = None
        pulse_ro["cache_data"] = None
        pulse_ro["rhythm_inode"] = None
        pulse_ro["rhythm_max_rowid"] = 0
        pulse_ro["rhythm_reconciled_at"] = 0.0
        pulse_ro["rhythm_meta"] = None
        pulse_ro["links_inode"] = None
        pulse_ro["links_revision"] = None
        pulse_ro["links_generation"] += 1
        pulse_ro["links_count"] = None
        pulse_ro["links_max_rowid"] = 0
        pulse_ro["links_reconciled_at"] = 0.0
        if old is not None:
            with contextlib.suppress(Exception):
                old.close()

    def _spawn_links_reconcile_bg(
        db_path: Path, expected_inode: tuple[int, int], done_ev: threading.Event | None = None
    ) -> None:
        """Compute exact `SELECT COUNT(*) FROM links` on a dedicated RO connection without holding `pulse_ro["lock"]`."""
        generation = pulse_ro["links_generation"]

        def _worker() -> None:
            try:
                st_now = db_path.stat()
                cur_inode = (int(st_now.st_dev), int(st_now.st_ino))
                if cur_inode != expected_inode:
                    return
                bg_conn = sqlite3.connect(
                    f"file:{db_path}?mode=ro",
                    uri=True,
                    check_same_thread=False,
                    timeout=2.0,
                )
                try:
                    bg_conn.execute("PRAGMA query_only = ON")
                    bg_conn.execute("PRAGMA temp_store = MEMORY")
                    bg_conn.execute("PRAGMA cache_size = -16000")
                    bg_conn.execute("BEGIN")
                    try:
                        snap_revision = aggregate_changes.revision(bg_conn, "links")
                        has_tbl = bg_conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='links'"
                        ).fetchone()
                        if has_tbl is None:
                            exact_cnt, snap_max_rid = 0, 0
                        else:
                            mr = bg_conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM links").fetchone()
                            snap_max_rid = int(mr[0] or 0) if mr is not None else 0
                            cr = bg_conn.execute("SELECT COUNT(*) FROM links").fetchone()
                            exact_cnt = int(cr[0] or 0) if cr is not None else 0
                    finally:
                        with contextlib.suppress(sqlite3.Error):
                            bg_conn.execute("COMMIT")
                finally:
                    with contextlib.suppress(Exception):
                        bg_conn.close()

                with pulse_ro["lock"]:
                    if (
                        pulse_ro["links_generation"] == generation
                        and pulse_ro["inode"] in (None, expected_inode)
                    ):
                        changed = (
                            pulse_ro["links_count"] != exact_cnt
                            or int(pulse_ro["links_max_rowid"] or 0) != snap_max_rid
                        )
                        pulse_ro["links_inode"] = expected_inode
                        pulse_ro["links_revision"] = snap_revision
                        pulse_ro["links_count"] = exact_cnt
                        pulse_ro["links_max_rowid"] = snap_max_rid
                        pulse_ro["links_reconciled_at"] = time.monotonic()
                        if changed:
                            pulse_ro["cache_key"] = None
                            pulse_ro["cache_data"] = None
            except (OSError, sqlite3.Error):
                pass
            finally:
                with pulse_ro["lock"]:
                    if pulse_ro.get("links_refresh_ev") is done_ev:
                        pulse_ro["links_refreshing"] = False
                        pulse_ro["links_refresh_ev"] = None
                if done_ev is not None:
                    done_ev.set()

        threading.Thread(
            target=_worker,
            name="raw-memory-pulse-links-reconcile",
            daemon=True,
        ).start()

    def _resolve_links_total_locked(
        conn: sqlite3.Connection,
        db_path: Path,
        inode: tuple[int, int],
        now_mono: float,
        *,
        force_refresh: bool = False,
    ) -> int:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='links'"
        ).fetchone()
        if has_tbl is None:
            return 0
        mr = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM links").fetchone()
        cur_max_rid = int(mr[0] or 0) if mr is not None else 0
        revision = aggregate_changes.revision(conn, "links")
        # An older warmup or TTL worker cannot publish over this newer read.
        pulse_ro["links_generation"] += 1
        prev_cnt = pulse_ro["links_count"]
        prev_max_rid = int(pulse_ro["links_max_rowid"] or 0)
        prev_inode = pulse_ro["links_inode"]
        prev_rec_at = float(pulse_ro["links_reconciled_at"] or 0.0)

        if (
            not force_refresh
            and cur_max_rid > _LINKS_EXACT_INLINE_THRESHOLD
            and revision is not None
            and revision == pulse_ro["links_revision"]
            and prev_inode == inode
            and prev_cnt is not None
            and cur_max_rid >= prev_max_rid
        ):
            delta_span = cur_max_rid - prev_max_rid
            if delta_span <= _LINKS_MAX_DELTA_ROWS:
                if delta_span > 0:
                    dr = conn.execute(
                        "SELECT COUNT(*) FROM links WHERE rowid > ?",
                        (prev_max_rid,),
                    ).fetchone()
                    new_cnt = int(prev_cnt) + (int(dr[0] or 0) if dr is not None else 0)
                else:
                    new_cnt = int(prev_cnt)
                pulse_ro["links_count"] = new_cnt
                pulse_ro["links_max_rowid"] = cur_max_rid
                if (now_mono - prev_rec_at) >= _LINKS_RECONCILE_TTL_SEC and not pulse_ro["links_refreshing"]:
                    ev = threading.Event()
                    pulse_ro["links_refreshing"] = True
                    pulse_ro["links_refresh_ev"] = ev
                    _spawn_links_reconcile_bg(db_path, inode, ev)
                return new_cnt

        # Manual refresh, delete, backfill, cold start or legacy read-only archive.
        cr = conn.execute("SELECT COUNT(*) FROM links").fetchone()
        cnt = int(cr[0] or 0) if cr is not None else 0
        pulse_ro["links_inode"] = inode
        pulse_ro["links_revision"] = revision
        pulse_ro["links_count"] = cnt
        pulse_ro["links_max_rowid"] = cur_max_rid
        pulse_ro["links_reconciled_at"] = now_mono
        return cnt

    def _try_incremental_rhythm_locked(
        conn: sqlite3.Connection,
        inode: tuple[int, int],
        now_local: datetime.datetime,
        now_mono: float,
        *,
        raw_revision: tuple[int, int] | None,
        meta_out: dict[str, Any],
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any] | None, int]:
        """Try O(delta) append-only rhythm update for today's raw_events; returns (rhythm_override, cur_max_raw_rowid)."""
        has_raw = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_events'"
        ).fetchone()
        if has_raw is None:
            return None, 0
        mr = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
        cur_max_rid = int(mr[0] or 0) if mr is not None else 0

        meta = pulse_ro["rhythm_meta"]
        prev_max_rid = int(pulse_ro["rhythm_max_rowid"] or 0)
        prev_rec_at = float(pulse_ro["rhythm_reconciled_at"] or 0.0)
        day_key = now_local.date().isoformat()
        tz_off_sec = int(now_local.utcoffset().total_seconds()) if now_local.utcoffset() is not None else 0

        if (
            force_refresh
            or pulse_ro["rhythm_inode"] != inode
            or not isinstance(meta, dict)
            or raw_revision is None
            or raw_revision != meta.get("raw_revision")
            or meta.get("day_key") != day_key
            or meta.get("tz_offset_sec") != tz_off_sec
            or prev_max_rid <= 0
            or cur_max_rid < prev_max_rid
            or (cur_max_rid - prev_max_rid) > _RHYTHM_MAX_DELTA_ROWS
            or (now_mono - prev_rec_at) >= _RHYTHM_RECONCILE_TTL_SEC
        ):
            return None, cur_max_rid

        today_start_ms = int(meta["today_start_ms"])
        today_end_ms = int(meta["today_end_ms"])
        has_source_col = bool(meta.get("has_source_col", True))

        r_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(raw_events)").fetchall()}
        del_cond = "AND deleted = 0" if "deleted" in r_cols else ""
        if has_source_col:
            delta_rows = conn.execute(
                f"SELECT t_start, source FROM raw_events NOT INDEXED WHERE rowid > ? {del_cond}",
                (prev_max_rid,),
            ).fetchall()
        else:
            delta_rows = conn.execute(
                f"SELECT t_start, NULL AS source FROM raw_events NOT INDEXED WHERE rowid > ? {del_cond}",
                (prev_max_rid,),
            ).fetchall()

        today_delta = 0
        new_sources: set[str] = set()
        for dr in delta_rows:
            ts_val = dr[0]
            if ts_val is None:
                continue
            ts_int = int(ts_val)
            if ts_int < today_start_ms:
                # Backfilled historical event before today -> do clean fast recompute
                return None, cur_max_rid
            if ts_int < today_end_ms:
                today_delta += 1
                if has_source_col and dr[1] is not None:
                    s = str(dr[1]).strip()
                    if s:
                        new_sources.add(s)

        today_count = int(meta["today_count"]) + today_delta
        past6 = list(meta["past6_counts"])
        sources_set = set(meta["active_sources_set"]) | new_sources
        streak_ending_yesterday = int(meta["streak_ending_yesterday"])
        streak_days = streak_ending_yesterday + (1 if today_count > 0 else 0)

        meta_out.update(meta, today_count=today_count, active_sources_set=sources_set)
        return (
            {
                "raw_counts": [*past6, today_count],
                "streak_days": streak_days,
                "active_sources_count": len(sources_set) if has_source_col else 0,
            },
            cur_max_rid,
        )

    # Background warmup of exact `links` count on live non-pytest startup so even the
    # first browser GET `/api/v1/today/pulse` hits the O(1) incremental links cache (<10ms).
    if (
        not getattr(store, "in_memory", False)
        and os.environ.get("RAW_MEMORY_DISABLE_WARMUP") != "1"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        _boot_db_path = store.data_dir / "hub.sqlite3"
        try:
            _boot_st = _boot_db_path.stat()
            _boot_inode = (int(_boot_st.st_dev), int(_boot_st.st_ino))
            _boot_ev = threading.Event()
            with pulse_ro["lock"]:
                pulse_ro["links_refreshing"] = True
                pulse_ro["links_refresh_ev"] = _boot_ev
            _spawn_links_reconcile_bg(_boot_db_path, _boot_inode, _boot_ev)
        except OSError:
            pass

    # Auto-install `app.rawmemory.dream.plist` once on macOS startup when enabled=True so fresh
    # app-owned desktop installs activate nightly AutoDream scheduling out of the box.
    if (
        platform.system() == "Darwin"
        and not _desktop_runtime()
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
    def get_today_pulse(refresh: bool = False) -> dict[str, Any]:
        if getattr(store, "in_memory", False):
            with store._tx(False) as conn:
                return compute_today_pulse(conn, data_dir=store.data_dir)

        db_path = store.data_dir / "hub.sqlite3"
        audit_path = audit_file_path(store.data_dir)
        now_local = datetime.datetime.now().astimezone()
        md_sig = (now_local.date(), md_memory_dir_signature(store.data_dir))
        # If startup warmup is currently scanning `links` on a cold DB, coalesce onto its
        # completion outside `pulse_ro["lock"]` so we never run two simultaneous 1.88M-row scans.
        wait_boot_ev: threading.Event | None = None
        with pulse_ro["lock"]:
            if pulse_ro["links_count"] is None and isinstance(pulse_ro.get("links_refresh_ev"), threading.Event):
                wait_boot_ev = pulse_ro["links_refresh_ev"]
        if wait_boot_ev is not None:
            wait_boot_ev.wait(timeout=3.0)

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
                        # Preserve background-warmed links count if inode matches
                        warm_links_ok = pulse_ro["links_inode"] == inode and pulse_ro["links_count"] is not None
                        saved_links = (
                            (
                                pulse_ro["links_inode"],
                                pulse_ro["links_revision"],
                                pulse_ro["links_count"],
                                pulse_ro["links_max_rowid"],
                                pulse_ro["links_reconciled_at"],
                            )
                            if warm_links_ok
                            else None
                        )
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
                        if saved_links is not None:
                            (
                                pulse_ro["links_inode"],
                                pulse_ro["links_revision"],
                                pulse_ro["links_count"],
                                pulse_ro["links_max_rowid"],
                                pulse_ro["links_reconciled_at"],
                            ) = saved_links

                    conn = pulse_ro["conn"]
                    dv_row = conn.execute("PRAGMA data_version").fetchone()
                    dv = int(dv_row[0]) if dv_row is not None else 0
                    day_key = now_local.date().isoformat()
                    cache_key = (inode, dv, day_key, now_local.hour, audit_sig, md_sig)
                    deadline = pulse_ro["md_deadline"]
                    if (
                        not refresh and pulse_ro["cache_key"] == cache_key and pulse_ro["cache_data"] is not None
                        and (deadline is None or int(now_local.timestamp() * 1000) < deadline)
                    ):
                        return pulse_ro["cache_data"]

                    # Reuse parsed Markdown memory cards across DB data_version bumps when `.md` files are untouched.
                    md_cards_cached: list[tuple[Any, int]] | None = None
                    if is_markdown_memory_active(store.data_dir):
                        if not refresh and pulse_ro["md_sig"] == md_sig and pulse_ro["md_cards"] is not None:
                            md_cards_cached = pulse_ro["md_cards"]
                        else:
                            ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
                            md_cards_raw = ms.list_cards(status="active", include_expired=True)
                            md_cards_cached = sorted(
                                ((c, md_card_timestamp_ms(c, ms.root)) for c in md_cards_raw),
                                key=lambda pair: (pair[1], pair[0].id),
                                reverse=True,
                            )
                            pulse_ro["md_sig"] = md_sig
                            pulse_ro["md_cards"] = md_cards_cached
                    else:
                        pulse_ro["md_sig"] = None
                        pulse_ro["md_cards"] = None

                    in_tx = False
                    dv_snap = dv
                    now_mono = time.monotonic()
                    try:
                        conn.execute("BEGIN")
                        in_tx = True
                        dv_snap_row = conn.execute("PRAGMA data_version").fetchone()
                        if dv_snap_row is not None:
                            dv_snap = int(dv_snap_row[0])
                        links_total_val = _resolve_links_total_locked(
                            conn,
                            db_path,
                            inode,
                            now_mono,
                            force_refresh=refresh,
                        )
                        raw_revision = aggregate_changes.revision(conn, "raw_events")
                        rhythm_meta_out: dict[str, Any] = {}
                        rhythm_override, cur_max_raw_rid = _try_incremental_rhythm_locked(
                            conn,
                            inode,
                            now_local,
                            now_mono,
                            raw_revision=raw_revision,
                            meta_out=rhythm_meta_out,
                            force_refresh=refresh,
                        )
                        deadlines: list[int] = []
                        data = compute_today_pulse(
                            conn,
                            now_dt=now_local,
                            data_dir=store.data_dir,
                            links_total_override=links_total_val,
                            md_cards_override=md_cards_cached,
                            _md_deadlines=deadlines,
                            rhythm_override=rhythm_override,
                            _rhythm_meta_out=rhythm_meta_out if rhythm_override is None else None,
                        )
                        if rhythm_meta_out:
                            rhythm_meta_out["raw_revision"] = raw_revision
                            pulse_ro["rhythm_inode"] = inode
                            pulse_ro["rhythm_max_rowid"] = cur_max_raw_rid
                            if rhythm_override is None:
                                pulse_ro["rhythm_reconciled_at"] = now_mono
                            pulse_ro["rhythm_meta"] = rhythm_meta_out
                    finally:
                        if in_tx:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("COMMIT")
                    pulse_ro["cache_key"] = (inode, dv_snap, day_key, now_local.hour, audit_sig, md_sig)
                    pulse_ro["cache_data"] = data
                    pulse_ro["md_deadline"] = min(deadlines, default=None)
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
        scheduler = _scheduler_snapshot(store.data_dir, cfg)
        return {
            "config": {**cfg, "enabled": scheduler["enabled"]},
            "runners": runners,
            "curator_skill": {
                "name": skill["name"],
                "version": skill["version"],
                "source_path": skill["source_path"],
                "is_user_override": skill["is_user_override"],
                "default_goal": skill["default_goal"],
                "model_policy": skill["model_policy"],
            },
            "scheduler": scheduler,
            "latest_run": latest,
            "latest_succeeded_run": latest_ok,
            **_manual_progress(),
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
        patch = body.model_dump(exclude_none=True, exclude={"schedule_action", "schedule_revision"})
        if _desktop_runtime():
            cfg, changed = _update_app_dream(store.data_dir, body, patch)
            synced = {"loaded": cfg["enabled"], "enabled": cfg["enabled"]} if changed else None
        else:
            cfg = save_dream_config(store.data_dir, patch)
            synced = _try_sync_launchagent(store.data_dir, cfg)
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        runners = detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky)
        scheduler = _scheduler_snapshot(store.data_dir, cfg)
        return {
            "ok": True,
            "config": {**cfg, "enabled": scheduler["enabled"]},
            "runners": runners,
            "scheduler": scheduler,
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
            **_manual_progress(),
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
            request_id = secrets.token_urlsafe(16)
            state["running"] = True
            state["request"] = request_id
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
            except Exception:
                # Adapter exceptions may include sensitive material.
                res = {"ok": False, "status": "failed", "message": "整理中断，请检查模型设置和授权范围。"}
            with run_lock:
                state["last_result"] = res
                state["running"] = False

        t = threading.Thread(target=_worker, name="raw-memory-dream-run-now", daemon=True)
        try:
            t.start()
        except RuntimeError:
            with run_lock:
                state["running"] = False
            raise HTTPException(503, "dream_start_failed") from None
        return {
            "ok": True,
            "accepted": True,
            "manual_request_id": request_id,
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
