"""Workbench FastAPI Router & Lightweight Background Idle/Nightly Closing Scheduler for Knowledge Cards (`REC-207` / `REC-208` / `REC-209`).

Route ordering obeys `LESSONS.md` L3 strictly: every static path (`/status`, `/config`, `/search`,
`/candidates`, `/scan`, `/generate`) is registered BEFORE parameterized `/cards/{card_id}` routes.
"""

from __future__ import annotations

import datetime
import threading
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from context_hub.dream_runner import detect_dream_runners, load_dream_config
from context_hub.knowledge_cards import (
    KnowledgeCardStore,
    load_knowledge_config,
    save_knowledge_config,
)
from context_hub.knowledge_vault import KnowledgeVaultManager, _resolve_vault_root
from context_hub.store import HubStore


class KnowledgeConfigPatchIn(BaseModel):
    enabled: bool | None = None
    idle_minutes: int | None = Field(default=None, ge=5, le=180)
    nightly_hour: int | None = Field(default=None, ge=0, le=23)
    nightly_minute: int | None = Field(default=None, ge=0, le=59)
    min_events_to_draft: int | None = Field(default=None, ge=1, le=10)
    lookback_hours: int | None = Field(default=None, ge=6, le=720)
    max_cards_per_scan: int | None = Field(default=None, ge=1, le=40)
    max_pending_drafts: int | None = Field(default=None, ge=3, le=50)
    daily_llm_budget: int | None = Field(default=None, ge=1, le=30)
    batch_size: int | None = Field(default=None, ge=1, le=6)
    include_ai_chat: bool | None = None
    include_voice_clusters: bool | None = None
    include_browser_reads: bool | None = None
    browser_min_chars: int | None = Field(default=None, ge=200, le=3000)
    runner_mode: str | None = None
    git_auto_commit: bool | None = None


class KnowledgeScanIn(BaseModel):
    trigger_reason: Literal["idle_timeout", "nightly", "manual"] = "idle_timeout"
    use_runner: bool = True
    max_cards: int | None = Field(default=None, ge=1, le=40)
    allow_local_only: bool | None = None


class KnowledgeGenerateIn(BaseModel):
    episode_id: str | None = None
    session_id: str | None = None
    voice_cluster_id: str | None = None
    raw_id: str | None = None
    trigger_reason: Literal["idle_timeout", "nightly", "manual"] = "manual"
    use_runner: bool = True
    allow_local_only: bool | None = None


class KnowledgePruneIn(BaseModel):
    drop_deterministic_drafts: bool = False
    drop_all_untouched_drafts: bool = False
    drop_all_drafts: bool = False


class VaultConfigPatchIn(BaseModel):
    vault_path: str | None = None
    extra_note_paths: list[str] | None = None
    trigger_mode: Literal["manual", "daily", "weekly", "idle"] | None = None
    schedule_hour: int | None = Field(default=None, ge=0, le=23)
    schedule_minute: int | None = Field(default=None, ge=0, le=59)
    schedule_weekday: int | None = Field(default=None, ge=0, le=6)
    idle_min_items: int | None = Field(default=None, ge=1, le=30)
    runner_mode: str | None = None
    daily_llm_budget: int | None = Field(default=None, ge=1, le=20)
    auto_git_commit: bool | None = None
    mcp_recall_enabled: bool | None = None
    open_mode: Literal["default", "obsidian", "reveal"] | None = None


class VaultInitIn(BaseModel):
    target_dir: str


class VaultStageIn(BaseModel):
    episode_id: str | None = None
    session_id: str | None = None
    voice_cluster_id: str | None = None
    raw_id: str | None = None
    allow_local_only: bool = False
    trigger_ingest: bool = False


class VaultTriggerIn(BaseModel):
    action: Literal["ingest", "compile", "lint"] = "ingest"
    target_paths: list[str] | None = None
    trigger_source: Literal["manual", "scheduled", "idle"] = "manual"
    dry_run: bool = False


class VaultOpenIn(BaseModel):
    rel_path: str = ""
    mode: Literal["auto", "obsidian", "default", "reveal"] = "auto"


class KnowledgeItemsPatchIn(BaseModel):
    item_states: dict[str, Literal["accepted", "dismissed", "pending"]] | None = None
    item_notes: dict[str, str] | None = None
    item_titles: dict[str, str] | None = None
    title: str | None = None
    conclusion: str | None = None
    user_note: str | None = None
    project: str | None = None


class KnowledgeArchiveIn(BaseModel):
    accepted_item_ids: list[str] | None = None
    dismissed_item_ids: list[str] | None = None
    title: str | None = None
    conclusion: str | None = None
    user_note: str | None = None
    project: str | None = None
    sync_to_ai: bool = False
    force_overwrite_md: bool = False


class KnowledgeBackgroundScheduler:
    """Lightweight daemon thread checking idle/nightly closing & scheduled Vault Agent triggers (disabled in pytest)."""

    def __init__(
        self,
        kstore: KnowledgeCardStore,
        *,
        vault_manager: KnowledgeVaultManager | None = None,
        poll_interval_seconds: int = 180,
        enable_legacy_cards_daemon: bool = False,
    ):
        self.kstore = kstore
        self.vault_manager = vault_manager
        self.poll_interval_seconds = max(30, int(poll_interval_seconds))
        self.enable_legacy_cards_daemon = bool(enable_legacy_cards_daemon)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_nightly_day: str = ""
        self._last_sweep_at: int = 0
        self._last_vault_daily_day: str = ""
        self._last_vault_weekly_key: str = ""
        self._last_vault_idle_at: float = 0.0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="rawmemory-knowledge-closing",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _tick_vault_trigger(self) -> None:
        if self.vault_manager is None:
            return
        vcfg = self.vault_manager.get_config()
        mode = str(vcfg.get("trigger_mode") or "manual")
        if mode == "manual" or not str(vcfg.get("vault_path") or "").strip():
            return
        budget = self.vault_manager.get_daily_trigger_budget()
        if budget["remaining"] <= 0:
            return
        now_dt = datetime.datetime.now().astimezone()
        day_key = now_dt.strftime("%Y-%m-%d")
        due_time = now_dt.hour > int(vcfg["schedule_hour"]) or (
            now_dt.hour == int(vcfg["schedule_hour"]) and now_dt.minute >= int(vcfg["schedule_minute"])
        )
        if mode == "daily" and due_time and self._last_vault_daily_day != day_key:
            ov = self.vault_manager.get_overview()
            self._last_vault_daily_day = day_key
            if ov.get("configured") and int(ov.get("pending_vault_total") or 0) > 0:
                self.vault_manager.trigger_vault_agent(action="ingest", trigger_source="scheduled")
        elif mode == "weekly" and now_dt.weekday() == int(vcfg["schedule_weekday"]) and due_time:
            week_key = now_dt.strftime("%Y-W%W")
            if self._last_vault_weekly_key != week_key:
                ov = self.vault_manager.get_overview()
                self._last_vault_weekly_key = week_key
                if ov.get("configured") and int(ov.get("pending_vault_total") or 0) > 0:
                    self.vault_manager.trigger_vault_agent(action="compile", trigger_source="scheduled")
        elif mode == "idle" and (time.monotonic() - self._last_vault_idle_at) >= 1800.0:
            ov = self.vault_manager.get_overview()
            if ov.get("configured") and int(ov.get("pending_vault_total") or 0) >= int(vcfg.get("idle_min_items", 3)):
                self._last_vault_idle_at = time.monotonic()
                self.vault_manager.trigger_vault_agent(action="ingest", trigger_source="idle")

    def _tick_legacy_cards(self) -> None:
        if not self.enable_legacy_cards_daemon:
            return
        cfg = load_knowledge_config(self.kstore.root)
        if not cfg.get("enabled", True):
            return
        now_dt = datetime.datetime.now().astimezone()
        day_key = now_dt.strftime("%Y-%m-%d")
        nightly_due = (
            self._last_nightly_day != day_key
            and (
                now_dt.hour > int(cfg["nightly_hour"])
                or (
                    now_dt.hour == int(cfg["nightly_hour"])
                    and now_dt.minute >= int(cfg["nightly_minute"])
                )
            )
        )
        if nightly_due:
            self._last_nightly_day = day_key
            self.kstore.scan_closed_contexts(
                trigger_reason="nightly",
                use_runner=(cfg.get("runner_mode", "auto") != "deterministic"),
                max_cards=min(4, int(cfg.get("max_cards_per_scan", 6))),
            )
        else:
            self.kstore.scan_closed_contexts(
                trigger_reason="idle_timeout",
                use_runner=(cfg.get("runner_mode", "auto") != "deterministic"),
                max_cards=min(3, int(cfg.get("max_cards_per_scan", 6))),
            )
        self._last_sweep_at = int(time.time() * 1000)

    def _loop(self) -> None:
        # Short initial delay so workbench startup stays instant
        if self._stop.wait(12.0):
            return
        while not self._stop.is_set():
            try:
                self._tick_legacy_cards()
                self._tick_vault_trigger()
            except Exception:
                pass
            if self._stop.wait(float(self.poll_interval_seconds)):
                break


def build_knowledge_router(
    *,
    store: HubStore,
    root: Path,
) -> tuple[APIRouter, KnowledgeCardStore, KnowledgeBackgroundScheduler]:
    """Create the `/api/v1/knowledge/*` FastAPI APIRouter and scheduler."""
    router = APIRouter(tags=["knowledge-cards"])
    kstore = KnowledgeCardStore(root, hub_store=store)
    vault_mgr = KnowledgeVaultManager(root, kstore=kstore)
    scheduler = KnowledgeBackgroundScheduler(kstore, vault_manager=vault_mgr)

    # ---- Static routes MUST stay above parameterized `/cards/{card_id}` routes (LESSONS L3) ----

    @router.get("/api/v1/knowledge/status")
    def get_knowledge_status() -> dict[str, Any]:
        st = kstore.get_status()
        dream_cfg = load_dream_config(root)
        runners = detect_dream_runners(root, config=dream_cfg)
        vcfg = vault_mgr.get_config()
        vault_root = _resolve_vault_root(str(vcfg.get("vault_path") or ""))
        st["runners"] = {
            "has_automated_runner": bool(runners.get("has_automated_runner")),
            "active_runner": runners.get("active_runner"),
        }
        vault_info: dict[str, Any] = {
            "configured": vault_root is not None,
            "vault_path": str(vcfg.get("vault_path") or ""),
            "trigger_mode": str(vcfg.get("trigger_mode") or "manual"),
        }
        if vault_root is not None:
            vault_info.update(vault_mgr.get_lightweight_counts(vault_root))
        st["vault"] = vault_info
        return st

    @router.get("/api/v1/knowledge/config")
    def get_knowledge_config() -> dict[str, Any]:
        return {"config": load_knowledge_config(root)}

    @router.post("/api/v1/knowledge/config")
    def post_knowledge_config(body: KnowledgeConfigPatchIn) -> dict[str, Any]:
        patch = {k: v for k, v in body.model_dump().items() if v is not None}
        cfg = save_knowledge_config(root, patch)
        return {"ok": True, "config": cfg}

    @router.get("/api/v1/knowledge/search")
    def search_knowledge_cards(
        q: str = Query(default=""),
        status: Literal["all", "draft", "archived"] = Query(default="all"),
        project: str | None = Query(default=None),
        source: str | None = Query(default=None),
        strength: Literal["strong", "weak"] | None = Query(default=None),
        days: int | None = Query(default=None, ge=1, le=3650),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        return kstore.search_cards(
            q=q,
            status=status,
            project=project,
            source=source,
            strength=strength,
            days=days,
            limit=limit,
            offset=offset,
        )

    @router.get("/api/v1/knowledge/candidates")
    def list_knowledge_candidates(
        limit: int = Query(default=24, ge=1, le=80),
        lookback_hours: int | None = Query(default=None, ge=1, le=720),
        include_drafted: bool = Query(default=False),
        allow_local_only: bool | None = Query(default=None),
    ) -> dict[str, Any]:
        # REC-319 Shift-Left Privacy: fail closed — `local_only` rows never enter knowledge cards via API.
        _ = allow_local_only
        items = kstore.list_candidate_contexts(
            limit=limit,
            lookback_hours=lookback_hours,
            include_drafted=include_drafted,
            allow_local_only=False,
        )
        return {"total": len(items), "items": items}

    @router.post("/api/v1/knowledge/scan")
    def scan_knowledge_contexts(body: KnowledgeScanIn | None = None) -> dict[str, Any]:
        req = body or KnowledgeScanIn()
        return kstore.scan_closed_contexts(
            trigger_reason=req.trigger_reason,
            use_runner=req.use_runner,
            max_cards=req.max_cards,
            allow_local_only=False,
        )

    @router.post("/api/v1/knowledge/generate")
    def generate_knowledge_card(body: KnowledgeGenerateIn) -> dict[str, Any]:
        if not (body.episode_id or body.session_id or body.voice_cluster_id or body.raw_id):
            raise HTTPException(
                status_code=400,
                detail="episode_id, session_id, voice_cluster_id, or raw_id is required",
            )
        res = kstore.generate_card_for_source(
            episode_id=body.episode_id,
            session_id=body.session_id,
            voice_cluster_id=body.voice_cluster_id,
            raw_id=body.raw_id,
            trigger_reason=body.trigger_reason,
            use_runner=body.use_runner,
            allow_local_only=False,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=404, detail=str(res.get("error") or "No eligible context found"))
        return res

    @router.get("/api/v1/knowledge/private-channels")
    def list_knowledge_private_channels(
        lookback_days: int = Query(default=14, ge=1, le=90),
        limit: int = Query(default=40, ge=1, le=80),
    ) -> dict[str, Any]:
        # REC-319 Shift-Left Privacy: secondary release of private/local_only channels is removed.
        _ = (lookback_days, limit)
        return {"total": 0, "items": []}

    @router.post("/api/v1/knowledge/prune-drafts")
    def prune_knowledge_drafts(body: KnowledgePruneIn | None = None) -> dict[str, Any]:
        req = body or KnowledgePruneIn()
        return kstore.prune_noisy_drafts(
            drop_deterministic_drafts=req.drop_deterministic_drafts,
            drop_all_untouched_drafts=req.drop_all_untouched_drafts,
            drop_all_drafts=req.drop_all_drafts,
        )

    # ---- User-Owned Wiki Vault & Agent Trigger Routes (static, strictly above `/cards/{card_id}`) ----

    @router.get("/api/v1/knowledge/vault/overview")
    def get_knowledge_vault_overview(
        q: str = Query(default=""),
        category: Literal["all", "concept", "map", "connection", "note"] = Query(default="all"),
    ) -> dict[str, Any]:
        return vault_mgr.get_overview(query=q, category=category)

    @router.get("/api/v1/knowledge/vault/page")
    def get_knowledge_vault_page(
        path: str = Query(min_length=1),
        full: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return vault_mgr.get_page_summary(path, full=full)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/vault/config")
    def post_knowledge_vault_config(body: VaultConfigPatchIn) -> dict[str, Any]:
        patch = {k: v for k, v in body.model_dump().items() if v is not None}
        try:
            cfg = vault_mgr.update_config(patch)
            return {"ok": True, "config": cfg}
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/vault/init")
    def post_knowledge_vault_init(body: VaultInitIn) -> dict[str, Any]:
        try:
            return vault_mgr.init_vault_skeleton(body.target_dir)
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/vault/stage")
    def post_knowledge_vault_stage(body: VaultStageIn) -> dict[str, Any]:
        try:
            staged = vault_mgr.stage_context_to_vault(
                episode_id=body.episode_id,
                session_id=body.session_id,
                voice_cluster_id=body.voice_cluster_id,
                raw_id=body.raw_id,
                allow_local_only=body.allow_local_only,
            )
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if body.trigger_ingest and staged.get("rel_path"):
            trig = vault_mgr.trigger_vault_agent(
                action="ingest",
                target_paths=[str(staged["rel_path"])],
                trigger_source="manual",
            )
            return {"ok": True, "staged": staged, "trigger": trig}
        return {"ok": True, "staged": staged}

    @router.post("/api/v1/knowledge/vault/trigger")
    def post_knowledge_vault_trigger(body: VaultTriggerIn | None = None) -> dict[str, Any]:
        req = body or VaultTriggerIn()
        try:
            return vault_mgr.trigger_vault_agent(
                action=req.action,
                target_paths=req.target_paths,
                trigger_source=req.trigger_source,
                dry_run=req.dry_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/vault/open")
    def post_knowledge_vault_open(body: VaultOpenIn | None = None) -> dict[str, Any]:
        req = body or VaultOpenIn()
        try:
            return vault_mgr.open_vault_file(rel_path=req.rel_path, mode=req.mode)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    # ---- Parameterized card routes ----

    @router.get("/api/v1/knowledge/cards/{card_id}")
    def get_knowledge_card(card_id: str) -> dict[str, Any]:
        card = kstore.get_card(card_id)
        if card is None:
            raise HTTPException(status_code=404, detail=f"Knowledge card not found: {card_id}")
        return {"card": card}

    @router.get("/api/v1/knowledge/cards/{card_id}/ego")
    def get_knowledge_card_ego(
        card_id: str,
        max_per_side: int = Query(default=4, ge=1, le=5),
    ) -> dict[str, Any]:
        ego = kstore.get_ego_graph(card_id, max_per_side=max_per_side)
        if ego is None:
            raise HTTPException(status_code=404, detail=f"Knowledge card not found: {card_id}")
        return ego

    @router.get("/api/v1/knowledge/cards/{card_id}/evidence/{item_id}")
    def get_knowledge_item_evidence(card_id: str, item_id: str) -> dict[str, Any]:
        try:
            return kstore.get_item_evidence(card_id, item_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/cards/{card_id}/items")
    def patch_knowledge_card_items(card_id: str, body: KnowledgeItemsPatchIn) -> dict[str, Any]:
        try:
            card = kstore.update_card_items(
                card_id,
                item_states=body.item_states,
                item_notes=body.item_notes,
                item_titles=body.item_titles,
                title=body.title,
                conclusion=body.conclusion,
                user_note=body.user_note,
                project=body.project,
            )
            return {"ok": True, "card": card}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/cards/{card_id}/archive")
    def archive_knowledge_card(card_id: str, body: KnowledgeArchiveIn | None = None) -> dict[str, Any]:
        req = body or KnowledgeArchiveIn()
        try:
            return kstore.archive_card(
                card_id,
                accepted_item_ids=req.accepted_item_ids,
                dismissed_item_ids=req.dismissed_item_ids,
                title=req.title,
                conclusion=req.conclusion,
                user_note=req.user_note,
                project=req.project,
                sync_to_ai=req.sync_to_ai,
                force_overwrite_md=req.force_overwrite_md,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/cards/{card_id}/resynthesize")
    def resynthesize_knowledge_card(card_id: str) -> dict[str, Any]:
        try:
            res = kstore.resynthesize_card(card_id)
            if not res.get("ok"):
                raise HTTPException(status_code=400, detail=str(res.get("error") or "重新提炼失败"))
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/v1/knowledge/cards/{card_id}/reopen")
    def reopen_knowledge_card(card_id: str) -> dict[str, Any]:
        try:
            card = kstore.reopen_card(card_id)
            return {"ok": True, "card": card}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.delete("/api/v1/knowledge/cards/{card_id}")
    def delete_knowledge_card(card_id: str) -> dict[str, Any]:
        try:
            return kstore.dismiss_card(card_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    return router, kstore, scheduler
