"""Workbench Open Skills Library & First-Run Onboarding Router.

Provides:
- Open Skills Library API (`/api/v1/skills*`):
  - Lists all built-in Raw Memory Skills + unlimited user custom Skills stored under
    `<data_dir>/skills/<slug>/SKILL.md` (zero vendor lock-in: 1-click Copy Markdown, Download `.md`,
    Create/Import external `SKILL.md`, Edit with strict YAML validation, Reset built-in, Sync to connected Agents).
- First-Run Onboarding API (`/api/v1/onboarding/*`):
  - Persists onboarding progress (`onboarding_state.json`) atomically.
  - Auto-completes for existing users (who already have active memories or connected AI clients)
    so upgrading never interrupts them, while remaining re-openable anytime from the sidebar footer.
  - Zero-input cold start in Onboarding UI reuses REC-265 agent memory import and one-click extraction;
    `/api/v1/onboarding/quick-intro` is retained solely for backward API compatibility.
"""

from __future__ import annotations

import contextlib
import inspect
import re
import sqlite3
import threading
import time
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from context_hub import aggregate_changes
from context_hub.atomic_io import atomic_write_json, read_json_dict_safe
from context_hub.curation_rules import (
    delete_custom_skill,
    get_skill_entry,
    list_all_skills,
    load_curator_skill,
    parse_skill_frontmatter,
    reset_builtin_skill,
    save_skill_entry,
    validate_skill_slug,
)
from context_hub.dream_runner import (
    detect_dream_runners,
    load_dream_config,
    resolve_cli_model_for_stage,
)
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.models import now_ms
from context_hub.store import HubStore

from .agent_connect import (
    _check_skill_targets,
    _install_skills,
    client_specs,
    get_agent_pause_state,
    get_agents_connect_status,
    invalidate_agents_connect_cache,
)
from .workbench_md_memory import md_memory_dir_signature

_ONBOARDING_FULL_RECONCILE_TTL_SEC = 600.0
_ONBOARDING_MAX_DELTA_ROWS = 50_000


def _call_compat(fn: Any, *args: Any, **kwargs: Any) -> Any:
    params = inspect.signature(fn).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _skills_and_dream_sig(data_dir: Path) -> tuple[Any, ...]:
    sdir = data_dir / "skills"
    sdir_sig = _stat_sig(sdir)
    entries: list[tuple[str, tuple[int, int] | None]] = []
    if sdir_sig is not None:
        with contextlib.suppress(OSError):
            for entry in sorted(sdir.iterdir()):
                if entry.is_dir():
                    entries.append((entry.name, _stat_sig(entry / "SKILL.md")))
    return (
        sdir_sig,
        tuple(entries),
        _stat_sig(data_dir / "dream_config.json"),
    )

ONBOARDING_STATE_FILENAME = "onboarding_state.json"

# Maps each built-in Skill ID to the installed skill folder names written to external Agent clients
_SKILL_ID_TO_AGENT_INSTALL_NAMES: dict[str, tuple[str, ...]] = {
    "raw-memory": ("raw-memory", "raw-memory-recall"),
    "context-curator": ("raw-memory-curator", "context-curator"),
    "raw-memory-knowledge": ("raw-memory-knowledge",),
    "raw-memory-feedback": ("raw-memory-feedback",),
}


class SkillCreateIn(BaseModel):
    slug: str | None = Field(default=None, max_length=64)
    markdown: str = Field(..., min_length=10, max_length=64_000)


class SkillUpdateIn(BaseModel):
    expected_markdown: str | None = Field(default=None, max_length=256 * 1024)
    markdown: str = Field(..., min_length=10, max_length=64_000)


class SkillSyncAgentsIn(BaseModel):
    slug: str | None = Field(default=None, max_length=64)


class OnboardingStatePatchIn(BaseModel):
    completed: bool | None = None
    dismissed: bool | None = None
    current_step: int | None = Field(default=None, ge=1, le=4)


class OnboardingQuickIntroIn(BaseModel):
    role: str = Field(default="", max_length=240)
    preferences: str = Field(default="", max_length=600)
    projects: str = Field(default="", max_length=400)


def _onboarding_state_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / ONBOARDING_STATE_FILENAME


def _load_raw_onboarding_state(data_dir: Path) -> dict[str, Any]:
    raw, _ = read_json_dict_safe(_onboarding_state_path(data_dir))
    raw = raw if isinstance(raw, dict) else {}
    step = 1
    try:
        step = max(1, min(4, int(raw.get("current_step") or 1)))
    except (TypeError, ValueError):
        step = 1
    return {
        "completed": bool(raw.get("completed", False)),
        "dismissed": bool(raw.get("dismissed", False)),
        "current_step": step,
        "updated_at_ms": int(raw.get("updated_at_ms") or 0),
        "explicitly_saved": _onboarding_state_path(data_dir).is_file(),
    }


def _save_raw_onboarding_state(data_dir: Path, patch: dict[str, Any]) -> dict[str, Any]:
    cur = _load_raw_onboarding_state(data_dir)
    if "completed" in patch and patch["completed"] is not None:
        cur["completed"] = bool(patch["completed"])
    if "dismissed" in patch and patch["dismissed"] is not None:
        cur["dismissed"] = bool(patch["dismissed"])
    if "current_step" in patch and patch["current_step"] is not None:
        cur["current_step"] = max(1, min(4, int(patch["current_step"])))
    cur["updated_at_ms"] = now_ms()
    to_write = {
        "completed": cur["completed"],
        "dismissed": cur["dismissed"],
        "current_step": cur["current_step"],
        "updated_at_ms": cur["updated_at_ms"],
    }
    atomic_write_json(_onboarding_state_path(data_dir), to_write, mode=0o600)
    return {**to_write, "explicitly_saved": True}


def _derive_slug_from_markdown(raw_markdown: str, explicit_slug: str | None) -> str:
    # Always validate YAML frontmatter strictly first so syntax errors are never masked
    meta, _ = parse_skill_frontmatter(raw_markdown, strict=True)
    if explicit_slug and explicit_slug.strip():
        return validate_skill_slug(explicit_slug)
    name_val = str(meta.get("name") or "").strip().lower()
    if name_val:
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", name_val).strip("-_")[:48]
        if cleaned and cleaned[0].isalnum():
            return validate_skill_slug(cleaned)
    raise ValueError("请提供 Skill 标识（或在 YAML frontmatter 中写明英文 `name:`）")


def _compute_synced_clients_map(
    data_dir: Path,
    *,
    store: HubStore | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Inspect connected local AI clients to see which Skills are currently installed & up to date."""
    try:
        st = _call_compat(
            get_agents_connect_status,
            data_dir,
            store=store,
            include_visibility=False,
            include_dream_status=False,
            include_snippets=False,
            include_token_bill=False,
        )
    except Exception:
        return {}, []
    clients = st.get("clients") if isinstance(st.get("clients"), list) else []
    by_skill: dict[str, list[dict[str, Any]]] = {}
    connected_summary: list[dict[str, Any]] = []
    for c in clients:
        if not isinstance(c, dict) or not c.get("connected"):
            continue
        layers = c.get("layers") if isinstance(c.get("layers"), dict) else {}
        sk_layer = layers.get("skills") if isinstance(layers.get("skills"), dict) else {}
        installed_names = set(sk_layer.get("installed_names") or [])
        if sk_layer.get("cli_skill_installed"):
            installed_names.add("raw-memory")
        up_to_date = bool(sk_layer.get("up_to_date", True))
        c_brief = {
            "id": str(c.get("id") or ""),
            "name": str(c.get("name") or c.get("id") or ""),
            "mode": str(sk_layer.get("mode") or "single"),
            "up_to_date": up_to_date,
        }
        connected_summary.append(c_brief)
        for sid, match_names in _SKILL_ID_TO_AGENT_INSTALL_NAMES.items():
            if any(m in installed_names for m in match_names):
                by_skill.setdefault(sid, []).append(c_brief)
    return by_skill, connected_summary


def build_skills_and_onboarding_router(
    *,
    root: Path,
    store: HubStore,
    knowledge_store: Any = None,
) -> APIRouter:
    router = APIRouter()
    skills_meta_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "sig": None,
        "data": None,
    }

    def _invalidate_skills_meta_cache() -> None:
        with skills_meta_cache["lock"]:
            skills_meta_cache["sig"] = None
            skills_meta_cache["data"] = None

    # ==================== Open Skills Library API ====================
    @router.get("/api/v1/skills")
    def get_skills_library() -> dict[str, Any]:
        items = list_all_skills(root)
        synced_map, connected_clients = _compute_synced_clients_map(root, store=store)
        cfg = load_dream_config(root)
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        detect = detect_dream_runners(root, config=cfg, preferred_sticky_runner=sticky)
        active_runner = str(detect.get("active_runner") or detect.get("recommended_runner") or "")
        curator_item = next((x for x in items if x.get("id") == "context-curator"), None)
        curator_policy = (curator_item or {}).get("model_policy") if isinstance(curator_item, dict) else {}
        default_route = str((curator_policy or {}).get("default_route") or "cloud_lightweight").strip().lower()
        model_tier = str(cfg.get("model_tier") or "cloud_lightweight").strip().lower()
        is_strong_priority = (default_route == "strong") or (model_tier == "standard")

        active_light = ""
        active_primary = ""
        if active_runner and active_runner != "manual":
            r_map = {r["kind"]: r for r in (detect.get("runners") or []) if isinstance(r, dict)}
            r_exe = str((r_map.get(active_runner) or {}).get("executable") or "")
            if is_strong_priority:
                mdl_strong, _ = resolve_cli_model_for_stage(
                    active_runner,
                    stage="strong",
                    config=cfg,
                    executable=r_exe,
                    data_dir=root,
                    allow_probe=False,
                )
                active_primary = mdl_strong or ""
                active_light = ""
            else:
                mdl, _ = resolve_cli_model_for_stage(
                    active_runner,
                    stage="lightweight",
                    config=cfg,
                    executable=r_exe,
                    data_dir=root,
                    allow_probe=False,
                )
                active_light = mdl or ""
                active_primary = active_light

        enriched: list[dict[str, Any]] = []
        for sk in items:
            sid = sk["id"]
            sk_copy = {
                **sk,
                "synced_clients": synced_map.get(sid, []),
                "can_reset": sk["kind"] == "builtin" and bool(sk.get("is_user_override")),
                "can_delete": sk["kind"] == "custom",
            }
            if sid == "context-curator":
                sk_copy["resolved_lightweight_model"] = active_light
                if active_primary:
                    sk_copy["resolved_primary_model"] = active_primary
            enriched.append(sk_copy)

        return {
            "ok": True,
            "skills_dir": str(root / "skills"),
            "builtin_count": sum(1 for x in enriched if x["kind"] == "builtin"),
            "custom_count": sum(1 for x in enriched if x["kind"] == "custom"),
            "connected_clients": connected_clients,
            "items": enriched,
        }

    @router.post("/api/v1/skills")
    def create_custom_skill(body: SkillCreateIn) -> dict[str, Any]:
        try:
            slug = _derive_slug_from_markdown(body.markdown, body.slug)
            saved = save_skill_entry(root, slug, body.markdown, create_only=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        _invalidate_skills_meta_cache()
        return {"ok": True, "skill": saved}

    @router.put("/api/v1/skills/{skill_id}")
    def update_skill(skill_id: str, body: SkillUpdateIn) -> dict[str, Any]:
        try:
            if body.expected_markdown is not None:
                current = get_skill_entry(skill_id, root)
                if current is None or current.get("raw_markdown") != body.expected_markdown:
                    raise HTTPException(status_code=409, detail="文件已更改或移除。请复制草稿，再刷新核对。")
            saved = save_skill_entry(root, skill_id, body.markdown, create_only=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        _invalidate_skills_meta_cache()
        return {"ok": True, "skill": saved}

    @router.post("/api/v1/skills/{skill_id}/reset")
    def reset_skill(skill_id: str) -> dict[str, Any]:
        try:
            entry = reset_builtin_skill(root, skill_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        _invalidate_skills_meta_cache()
        return {"ok": True, "skill": entry}

    @router.delete("/api/v1/skills/{skill_id}")
    def remove_custom_skill(skill_id: str) -> dict[str, Any]:
        try:
            deleted = delete_custom_skill(root, skill_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if not deleted:
            raise HTTPException(status_code=404, detail="未找到该自定义 Skill")
        _invalidate_skills_meta_cache()
        return {"ok": True, "deleted": skill_id}

    @router.get("/api/v1/skills/{skill_id}/download")
    def download_skill_markdown(skill_id: str) -> Response:
        try:
            entry = get_skill_entry(skill_id, root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if entry is None:
            raise HTTPException(status_code=404, detail="未找到该 Skill")
        filename = f"{entry['id']}-SKILL.md"
        return Response(
            content=str(entry.get("raw_markdown") or ""),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.post("/api/v1/skills/sync-agents")
    def sync_skills_to_agents(body: SkillSyncAgentsIn | None = None) -> dict[str, Any]:
        """Re-write up-to-date Raw Memory SKILL.md files to every currently connected local AI client."""
        pause_state = get_agent_pause_state(root)
        if pause_state.get("recovery_required"):
            raise HTTPException(
                status_code=409,
                detail="Agent pause snapshot invalid. Restore a verified backup before changing client settings.",
            )
        if pause_state.get("paused"):
            raise HTTPException(
                status_code=423,
                detail="Agent access is paused. Resume before changing injection settings.",
            )
        requested_slug = str(body.slug or "").strip().lower() if (body and body.slug) else ""
        home = Path.home()
        st = _call_compat(
            get_agents_connect_status,
            root,
            home_dir=home,
            store=store,
            include_visibility=False,
            include_dream_status=False,
            include_snippets=False,
            include_token_bill=False,
        )
        clients = st.get("clients") if isinstance(st.get("clients"), list) else []
        spec_by_id = {s.id: s for s in client_specs(home)}
        targets: list[tuple[str, Any, str]] = []
        for c in clients:
            if not isinstance(c, dict) or not c.get("connected"):
                continue
            cid = str(c.get("id") or "")
            spec = spec_by_id.get(cid)
            if spec is None or not spec.rel_skills_dir:
                continue
            layers = c.get("layers") if isinstance(c.get("layers"), dict) else {}
            sk_layer = layers.get("skills") if isinstance(layers.get("skills"), dict) else {}
            raw_mode = str(sk_layer.get("mode") or "single").strip().lower()
            if raw_mode == "none":
                continue
            # Preserve single CLI skill for "single"/"mixed"; sync 4-skill bundle only for "all"/"partial"
            eff_mode = "all" if raw_mode in {"all", "partial"} else "single"
            targets.append((cid, spec, eff_mode))

        try:
            for _cid, spec, _eff_mode in targets:
                _check_skill_targets(spec, home, root, installing=True)
            synced: list[dict[str, Any]] = []
            for cid, spec, eff_mode in targets:
                written = _install_skills(spec, home_dir=home, skills_mode=eff_mode, data_dir=root)
                synced.append({"id": cid, "name": spec.name, "mode": eff_mode, "skills": written})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        if synced:
            invalidate_agents_connect_cache()

        single_mode_agents = sum(1 for item in synced if item["mode"] == "single")
        all_mode_agents = sum(1 for item in synced if item["mode"] == "all")
        written_names: set[str] = {
            str(nm) for item in synced for nm in (item.get("skills") or []) if str(nm)
        }
        synced_slugs: list[str] = []
        for sid, match_names in _SKILL_ID_TO_AGENT_INSTALL_NAMES.items():
            if any(m in written_names for m in match_names):
                synced_slugs.append(sid)
        requested_slug_synced: bool | None = None
        if requested_slug:
            match_names = _SKILL_ID_TO_AGENT_INSTALL_NAMES.get(requested_slug, (requested_slug,))
            requested_slug_synced = any(m in written_names for m in match_names)

        if not synced:
            msg = "当前暂无支持 Skill 同步的已连接本机 AI 客户端（可一键复制 Markdown 粘贴给任意 AI）"
        elif requested_slug and requested_slug_synced is False and single_mode_agents > 0:
            msg = f"已同步 raw-memory 到 {single_mode_agents} 个单 Skill 模式 AI 客户端（{requested_slug} 仅在本机生效）"
        else:
            msg = f"已将最新 Skill 同步到 {len(synced)} 个已连接 AI 客户端"

        return {
            "ok": True,
            "synced_count": len(synced),
            "single_mode_agents": single_mode_agents,
            "all_mode_agents": all_mode_agents,
            "synced_slugs": synced_slugs,
            "requested_slug_synced": requested_slug_synced,
            "synced": synced,
            "message": msg,
        }

    # ==================== First-Run Onboarding API ====================
    # Dedicated lock-isolated RO SQLite connection + incremental raw_events source counts,
    # md_sig-validated Markdown card counts, and stat-validated skills/dream metadata.
    onboarding_ro: dict[str, Any] = {
        "lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "by_source": None,
        "max_rowid": 0,
        "full_reconciled_at": 0.0,
        "mem_counts": (0, 0),
    }
    md_counts_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "sig": None,
        "counts": (0, 0),
    }

    def _close_onboarding_ro_locked() -> None:
        old = onboarding_ro["conn"]
        onboarding_ro["conn"] = None
        onboarding_ro["inode"] = None
        onboarding_ro["cache_key"] = None
        onboarding_ro["by_source"] = None
        onboarding_ro["max_rowid"] = 0
        onboarding_ro["full_reconciled_at"] = 0.0
        if old is not None:
            with contextlib.suppress(Exception):
                old.close()

    def _read_db_counts(
        *, need_sql_memories: bool, force_refresh: bool = False
    ) -> tuple[int, int, int, int, int]:
        """Return (active_memories, active_decisions, total_events, ai_chat_events, active_sources)."""
        if getattr(store, "in_memory", False):
            with store._tx(write=False) as conn:
                am = 0
                ad = 0
                if need_sql_memories:
                    row_m = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted = 0").fetchone()
                    am = int(row_m[0]) if row_m else 0
                    row_d = conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'active'").fetchone()
                    ad = int(row_d[0]) if row_d else 0
                by_src = {
                    r[0]: int(r[1] or 0)
                    for r in conn.execute(
                        "SELECT source, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY source"
                    ).fetchall()
                }
                total_ev = sum(by_src.values())
                ai_ev = int(by_src.get("ai_chat") or 0)
                active_src = sum(1 for k, v in by_src.items() if k is not None and v > 0)
                return am, ad, total_ev, ai_ev, active_src

        db_path = root / "hub.sqlite3"
        with onboarding_ro["lock"]:
            try:
                st = db_path.stat()
            except OSError:
                _close_onboarding_ro_locked()
                raise HTTPException(503, "onboarding_data_unavailable") from None

            inode = (int(st.st_dev), int(st.st_ino))
            for attempt in range(2):
                try:
                    if onboarding_ro["conn"] is None or onboarding_ro["inode"] != inode:
                        _close_onboarding_ro_locked()
                        conn = sqlite3.connect(
                            f"file:{db_path}?mode=ro",
                            uri=True,
                            check_same_thread=False,
                            timeout=1.0,
                        )
                        conn.execute("PRAGMA query_only = ON")
                        conn.execute("PRAGMA temp_store = MEMORY")
                        conn.execute("PRAGMA cache_size = -16000")
                        onboarding_ro["conn"] = conn
                        onboarding_ro["inode"] = inode

                    conn = onboarding_ro["conn"]
                    dv_row = conn.execute("PRAGMA data_version").fetchone()
                    dv = int(dv_row[0]) if dv_row is not None else 0
                    cache_key = (inode, dv, need_sql_memories)
                    if (
                        not force_refresh
                        and onboarding_ro["cache_key"] == cache_key
                        and isinstance(onboarding_ro["by_source"], dict)
                    ):
                        by_src = onboarding_ro["by_source"]
                        am, ad = onboarding_ro["mem_counts"]
                        total_ev = sum(by_src.values())
                        ai_ev = int(by_src.get("ai_chat") or 0)
                        active_src = sum(1 for k, v in by_src.items() if k is not None and v > 0)
                        return am, ad, total_ev, ai_ev, active_src

                    in_tx = False
                    snap_dv = dv
                    now_mono = time.monotonic()
                    am = 0
                    ad = 0
                    try:
                        conn.execute("BEGIN")
                        in_tx = True
                        dv2 = conn.execute("PRAGMA data_version").fetchone()
                        if dv2 is not None:
                            snap_dv = int(dv2[0])
                        if need_sql_memories:
                            row_m = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted = 0").fetchone()
                            am = int(row_m[0]) if row_m else 0
                            row_d = conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'active'").fetchone()
                            ad = int(row_d[0]) if row_d else 0

                        max_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                        cur_max_rowid = int(max_row[0] or 0) if max_row is not None else 0
                        raw_revision = aggregate_changes.revision(conn, "raw_events")
                        prev_by_src = onboarding_ro["by_source"]
                        prev_max_rowid = int(onboarding_ro["max_rowid"] or 0)
                        prev_full_at = float(onboarding_ro["full_reconciled_at"] or 0.0)
                        can_incremental = (
                            not force_refresh
                            and raw_revision is not None
                            and raw_revision == onboarding_ro.get("raw_revision")
                            and isinstance(prev_by_src, dict)
                            and prev_max_rowid > 0
                            and cur_max_rowid >= prev_max_rowid
                            and (cur_max_rowid - prev_max_rowid) <= _ONBOARDING_MAX_DELTA_ROWS
                            and (now_mono - prev_full_at) < _ONBOARDING_FULL_RECONCILE_TTL_SEC
                        )
                        if can_incremental:
                            by_src = dict(prev_by_src)
                            full_reconciled_at = prev_full_at
                            for src_val, cnt_val in conn.execute(
                                """SELECT source, COUNT(*)
                                   FROM raw_events NOT INDEXED
                                   WHERE rowid > ? AND deleted = 0
                                   GROUP BY source""",
                                (prev_max_rowid,),
                            ).fetchall():
                                by_src[src_val] = by_src.get(src_val, 0) + int(cnt_val or 0)
                        else:
                            by_src = {
                                r[0]: int(r[1] or 0)
                                for r in conn.execute(
                                    "SELECT source, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY source"
                                ).fetchall()
                            }
                            full_reconciled_at = now_mono
                    finally:
                        if in_tx:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("COMMIT")

                    onboarding_ro["cache_key"] = (inode, snap_dv, need_sql_memories)
                    onboarding_ro["by_source"] = by_src
                    onboarding_ro["raw_revision"] = raw_revision
                    onboarding_ro["max_rowid"] = cur_max_rowid
                    onboarding_ro["full_reconciled_at"] = full_reconciled_at
                    onboarding_ro["mem_counts"] = (am, ad)
                    total_ev = sum(by_src.values())
                    ai_ev = int(by_src.get("ai_chat") or 0)
                    active_src = sum(1 for k, v in by_src.items() if k is not None and v > 0)
                    return am, ad, total_ev, ai_ev, active_src
                except sqlite3.Error:
                    _close_onboarding_ro_locked()
                    if attempt == 1:
                        raise HTTPException(503, "onboarding_data_unavailable") from None
        raise HTTPException(503, "onboarding_data_unavailable")

    def _read_md_counts_cached(*, force_refresh: bool = False) -> tuple[int, int]:
        # Card expiration follows the local calendar even without a file edit.
        sig = (date.today(), md_memory_dir_signature(root))
        with md_counts_cache["lock"]:
            if not force_refresh and md_counts_cache["sig"] == sig:
                return md_counts_cache["counts"]
            try:
                md_cards = MarkdownMemoryStore(memory_root_dir(root)).list_cards(
                    include_archived=False, include_expired=False
                )
            except (ValueError, OSError):
                # A failed read cannot establish first-run eligibility.
                md_counts_cache["sig"] = None
                raise HTTPException(503, "onboarding_data_unavailable") from None
            dec_cnt = sum(1 for c in md_cards if c.kind == "decision")
            mem_cnt = len(md_cards) - dec_cnt
            md_counts_cache["sig"] = sig
            md_counts_cache["counts"] = (mem_cnt, dec_cnt)
        return mem_cnt, dec_cnt

    def _read_skills_meta_cached(*, force_refresh: bool = False) -> tuple[int, str, str]:
        sig = _skills_and_dream_sig(root)
        with skills_meta_cache["lock"]:
            if not force_refresh and skills_meta_cache["sig"] == sig and skills_meta_cache["data"] is not None:
                return skills_meta_cache["data"]
        curator_sk = load_curator_skill(root)
        skills_all = list_all_skills(root)
        dream_cfg = load_dream_config(root)
        data = (
            len(skills_all),
            str(dream_cfg.get("extraction_goal") or curator_sk.get("default_goal") or ""),
            str((curator_sk.get("model_policy") or {}).get("default_route") or "cloud_lightweight"),
        )
        with skills_meta_cache["lock"]:
            skills_meta_cache["sig"] = sig
            skills_meta_cache["data"] = data
        return data

    @router.get("/api/v1/onboarding/state")
    def get_onboarding_state(refresh: bool = False) -> dict[str, Any]:
        if refresh:
            invalidate_agents_connect_cache()
        persisted = _load_raw_onboarding_state(root)
        md_active = is_markdown_memory_active(root)

        sql_mem, sql_dec, total_events, ai_chat_events, active_sources = _read_db_counts(
            need_sql_memories=not md_active,
            force_refresh=refresh,
        )
        if md_active:
            active_memories, active_decisions = _read_md_counts_cached(force_refresh=refresh)
        else:
            active_memories = sql_mem
            active_decisions = sql_dec

        connected_agents = 0
        detected_agents = 0
        try:
            ag_st = _call_compat(
                get_agents_connect_status,
                root,
                store=store,
                include_visibility=False,
                include_dream_status=False,
                include_snippets=False,
                include_token_bill=False,
            )
            connected_agents = int(ag_st.get("connected_count") or 0)
            detected_agents = int(ag_st.get("installed_count") or 0)
        except Exception:
            pass

        vault_bound = False
        if knowledge_store is not None:
            try:
                vcfg = knowledge_store.get_vault_config() if hasattr(knowledge_store, "get_vault_config") else {}
                vault_bound = bool(vcfg and vcfg.get("vault_path"))
            except Exception:
                vault_bound = False

        skills_count, curator_default_goal, curator_route = _read_skills_meta_cached(force_refresh=refresh)

        # Smart non-intrusive existing-user guard:
        # Never auto-pop onboarding for pre-existing users who already have active memories or connected agents,
        # while allowing brand-new users mid-flow (`explicitly_saved == True`) to complete Steps 3 -> 4 cleanly.
        is_existing_user = (active_memories > 0 or active_decisions > 0 or connected_agents > 0)
        effective_completed = bool(persisted["completed"] or (is_existing_user and not persisted["explicitly_saved"]))
        should_auto_show = (not effective_completed) and (not persisted["dismissed"])

        return {
            "ok": True,
            "completed": effective_completed,
            "dismissed": bool(persisted["dismissed"]),
            "current_step": int(persisted["current_step"]),
            "should_auto_show": should_auto_show,
            "summary": {
                "markdown_active": md_active,
                "active_memories": active_memories,
                "active_decisions": active_decisions,
                "total_events": total_events,
                "ai_chat_events": ai_chat_events,
                "active_sources": active_sources,
                "connected_agents": connected_agents,
                "detected_agents": detected_agents,
                "vault_bound": vault_bound,
                "skills_count": skills_count,
                "curator_default_goal": curator_default_goal,
                "curator_route": curator_route,
            },
        }

    @router.post("/api/v1/onboarding/state")
    def post_onboarding_state(body: OnboardingStatePatchIn) -> dict[str, Any]:
        saved = _save_raw_onboarding_state(root, body.model_dump(exclude_none=True))
        return {"ok": True, **saved}

    @router.post("/api/v1/onboarding/quick-intro")
    def post_onboarding_quick_intro(body: OnboardingQuickIntroIn) -> dict[str, Any]:
        """Seed 1-3 real, evidence-backed personal memories from a 20-second onboarding self-intro."""
        role = body.role.strip()
        prefs = body.preferences.strip()
        projs = body.projects.strip()
        if not (role or prefs or projs):
            raise HTTPException(status_code=400, detail="至少填写一项（角色、偏好或当前项目）即可生成首批记忆")

        created: list[dict[str, Any]] = []
        if role:
            res = store.remember_from_agent(
                title="当前身份与关注方向",
                body=role,
                kind="fact",
                source_quote=f"首次引导自述 · 职业与角色：{role}",
                author="onboarding:user",
                tags=["onboarding"],
            )
            created.append(res.get("memory") or res)
        if prefs:
            res = store.remember_from_agent(
                title="协作与回答偏好",
                body=prefs,
                kind="preference",
                source_quote=f"首次引导自述 · 与 AI 协作偏好：{prefs}",
                author="onboarding:user",
                tags=["onboarding"],
            )
            created.append(res.get("memory") or res)
        if projs:
            res = store.remember_from_agent(
                title="当前重点推进项目",
                body=projs,
                kind="workflow",
                source_quote=f"首次引导自述 · 当前重点项目：{projs}",
                author="onboarding:user",
                tags=["onboarding"],
            )
            created.append(res.get("memory") or res)

        return {
            "ok": True,
            "created_count": len(created),
            "memories": created,
        }

    return router
