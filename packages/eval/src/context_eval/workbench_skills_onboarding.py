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

import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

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
    DEFAULT_AGENT_CLIENTS,
    _install_skills,
    get_agents_connect_status,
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
        st = get_agents_connect_status(data_dir, store=store)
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
        return {"ok": True, "skill": saved}

    @router.put("/api/v1/skills/{skill_id}")
    def update_skill(skill_id: str, body: SkillUpdateIn) -> dict[str, Any]:
        try:
            saved = save_skill_entry(root, skill_id, body.markdown, create_only=False)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {"ok": True, "skill": saved}

    @router.post("/api/v1/skills/{skill_id}/reset")
    def reset_skill(skill_id: str) -> dict[str, Any]:
        try:
            entry = reset_builtin_skill(root, skill_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {"ok": True, "skill": entry}

    @router.delete("/api/v1/skills/{skill_id}")
    def remove_custom_skill(skill_id: str) -> dict[str, Any]:
        try:
            deleted = delete_custom_skill(root, skill_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if not deleted:
            raise HTTPException(status_code=404, detail="未找到该自定义 Skill")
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
        requested_slug = str(body.slug or "").strip().lower() if (body and body.slug) else ""
        home = Path.home()
        st = get_agents_connect_status(root, home_dir=home, store=store)
        clients = st.get("clients") if isinstance(st.get("clients"), list) else []
        spec_by_id = {s.id: s for s in DEFAULT_AGENT_CLIENTS}
        synced: list[dict[str, Any]] = []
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
            written = _install_skills(spec, home_dir=home, skills_mode=eff_mode, data_dir=root)
            synced.append({"id": cid, "name": spec.name, "mode": eff_mode, "skills": written})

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
    @router.get("/api/v1/onboarding/state")
    def get_onboarding_state() -> dict[str, Any]:
        persisted = _load_raw_onboarding_state(root)
        active_memories = 0
        active_decisions = 0
        ai_chat_events = 0
        total_events = 0
        active_sources = 0
        md_active = is_markdown_memory_active(root)
        active_memories = 0
        active_decisions = 0
        if md_active:
            try:
                md_cards = MarkdownMemoryStore(memory_root_dir(root)).list_cards(
                    include_archived=False, include_expired=False
                )
                active_decisions = sum(1 for c in md_cards if c.kind == "decision")
                active_memories = sum(1 for c in md_cards if c.kind != "decision")
            except (ValueError, OSError):
                active_memories = 0
                active_decisions = 0

        with store._tx(write=False) as conn:
            if not md_active:
                row_m = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted = 0").fetchone()
                active_memories = int(row_m[0]) if row_m else 0
                row_d = conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'active'").fetchone()
                active_decisions = int(row_d[0]) if row_d else 0
            row_e = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()
            total_events = int(row_e[0]) if row_e else 0
            row_ai = conn.execute("SELECT COUNT(*) FROM raw_events WHERE source = 'ai_chat'").fetchone()
            ai_chat_events = int(row_ai[0]) if row_ai else 0
            row_src = conn.execute("SELECT COUNT(DISTINCT source) FROM raw_events").fetchone()
            active_sources = int(row_src[0]) if row_src else 0

        connected_agents = 0
        detected_agents = 0
        try:
            ag_st = get_agents_connect_status(root, store=store)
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

        curator_sk = load_curator_skill(root)
        skills_all = list_all_skills(root)
        dream_cfg = load_dream_config(root)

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
                "active_memories": active_memories,
                "active_decisions": active_decisions,
                "total_events": total_events,
                "ai_chat_events": ai_chat_events,
                "active_sources": active_sources,
                "connected_agents": connected_agents,
                "detected_agents": detected_agents,
                "vault_bound": vault_bound,
                "skills_count": len(skills_all),
                "curator_default_goal": str(dream_cfg.get("extraction_goal") or curator_sk.get("default_goal") or ""),
                "curator_route": str((curator_sk.get("model_policy") or {}).get("default_route") or "cloud_lightweight"),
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
