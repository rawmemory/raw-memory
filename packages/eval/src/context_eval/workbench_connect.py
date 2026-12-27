"""FastAPI Router for the Context <-> Agent Connect Hub (`/api/v1/connect/*`).

Unifies three surfaces for the Raw Memory Workbench UI:
  1. Context Sources + Local Agent summary (`GET /api/v1/connect/overview`,
     `POST /api/v1/connect/local/install-all`)
  2. Managed Cloud Remote MCP & Tunnel lifecycle (`GET /api/v1/connect/remote/status`,
     `POST /api/v1/connect/remote/start`, `POST /api/v1/connect/remote/stop`,
     `POST /api/v1/connect/remote/token`, `DELETE /api/v1/connect/remote/grants/{grant_id}`,
     `GET /api/v1/connect/remote/audit`)
  3. Portable Context Brief Exporter for closed/non-MCP cloud bots (`POST /api/v1/connect/brief/export`)

100% platform-neutral core: zero third-party IM brand names, zero personal PII/paths.
"""

from __future__ import annotations

import contextlib
import inspect
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictBool

from context_hub import aggregate_changes
from context_hub.agent_memory_import import (
    discover_agent_memories,
    import_agent_memories,
)
from context_hub.knowledge_vault import KnowledgeVaultManager, _resolve_vault_root
from context_hub.remote_mcp import (
    DEFAULT_REMOTE_MCP_PORT,
    build_portable_context_brief,
    get_remote_mcp_controller,
    read_remote_audit,
)
from context_hub.store import HubStore
from context_vault import VaultStore, default_vault_dir

from . import agent_connect as _agent_connect_mod
from .agent_connect import (
    _UNSET,
    DEFAULT_CHANNEL_MODE,
    DEFAULT_MCP_PROFILE,
    _require_editable,
    get_agents_connect_status,
    get_client_injection_preview,
    install_agent_mcp,
    invalidate_agents_connect_cache,
    pause_all_agent_injections,
    resume_all_agent_injections,
    set_agent_client_layers,
    slim_down_agent_client,
    slim_down_all_agents,
)
from .plugin_manager import PluginManager

# Strictly platform-neutral source labels
_CORE_SOURCE_LABELS: dict[str, str] = {
    "ai_chat": "AI 对话",
    "browser": "浏览器",
    "clipboard": "剪贴板",
    "voice": "语音记录",
    "window": "窗口焦点",
    "calendar": "日历日程",
    "notes": "本地笔记",
    "notes.manual": "手动记录",
    "agent.memory": "外部 Agent 记忆",
}

_CONNECTOR_SOURCE_LABELS: dict[str, str] = {
    "notes.obsidian": "Obsidian",
    "calendar.local": "日历日程",
    "dev.github": "GitHub",
    "dev.git": "Git",
    "email.local": "邮件",
    "tasks.local": "待办事项",
    "location": "位置轨迹",
}

CLOUD_AGENT_PRESETS: list[dict[str, Any]] = [
    {
        "id": "grok",
        "name": "Grok / Grok Bot",
        "vendor": "xAI",
        "protocol": "remote_mcp",
        "setup_url": "https://grok.com/connectors",
        "default_scopes": ["memories:read", "knowledge:read"],
        "steps": [
            "开启上方云端 Remote MCP 入口并复制 HTTPS `/mcp` 地址，点击生成 Grok 专属 Token。",
            "打开 grok.com/connectors 添加自定义 MCP Server，填入 `/mcp` 地址与 Bearer Token 即可使用。",
        ],
    },
    {
        "id": "meta_muse",
        "name": "Meta Muse",
        "vendor": "Meta",
        "protocol": "remote_mcp",
        "setup_url": "",
        "default_scopes": ["memories:read", "knowledge:read"],
        "steps": [
            "启动云端 Remote MCP 入口并生成 Meta Muse 专属 Token（仅开放 shareable 记忆与知识库）。",
            "在 Meta Muse 的 Remote MCP / Custom Tool 设置中粘贴 `/mcp` 地址与 Authorization Bearer Token。",
        ],
    },
    {
        "id": "claude_ai",
        "name": "Claude.ai (Web / iOS)",
        "vendor": "Anthropic",
        "protocol": "remote_mcp",
        "setup_url": "https://claude.ai/settings/connectors",
        "default_scopes": ["memories:read", "knowledge:read", "memories:write"],
        "steps": [
            "通过 Cloudflare Tunnel、Tailscale Funnel 或自定义 HTTPS 域名启动云端入口。",
            "前往 claude.ai/settings/connectors 添加自定义远程连接器，粘贴 `/mcp` 地址并完成 OAuth 2.1 授权（或粘贴专属 Token）。",
        ],
    },
    {
        "id": "chatgpt",
        "name": "ChatGPT Connectors",
        "vendor": "OpenAI",
        "protocol": "remote_mcp",
        "setup_url": "https://chatgpt.com/#settings/Connectors",
        "default_scopes": ["memories:read", "knowledge:read"],
        "steps": [
            "启动 HTTPS 云端入口并复制 `/mcp` 地址。",
            "打开 chatgpt.com/#settings/Connectors 新增 MCP Connector，完成 OAuth 2.1 授权或填入 Bearer Token。",
        ],
    },
    {
        "id": "instinct",
        "name": "Instinct",
        "vendor": "Instinct",
        "protocol": "portable_brief",
        "setup_url": "",
        "default_scopes": ["memories:read", "knowledge:read"],
        "steps": [
            "切换到「便携投喂」标签页，选择 Instinct 与预算（精简 1.5k / 完整 4k）。",
            "点击一键生成并复制已脱敏的 shareable 上下文简报，直接粘贴到 Instinct 长期记忆或系统上下文。",
        ],
    },
    {
        "id": "custom",
        "name": "Custom Remote MCP",
        "vendor": "MCP 2025-03-26",
        "protocol": "remote_mcp",
        "setup_url": "",
        "default_scopes": ["memories:read", "knowledge:read"],
        "steps": [
            "启动云端 Remote MCP 服务，获取 Streamable HTTP `/mcp` 地址。",
            "在任意支持 MCP 2025-03-26 Streamable HTTP + OAuth 2.1 / Bearer 的云端 Agent 中接入。",
        ],
    },
]


class LocalInstallAllIn(BaseModel):
    mode: str = DEFAULT_CHANNEL_MODE
    profile: str | None = None


class LocalSlimDownIn(BaseModel):
    client_id: str | None = Field(default=None, max_length=64)
    all: bool = False


class LocalLayersIn(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=64)
    mcp_profile: Literal["brief", "lite", "compact", "full", "curator"] | None = None
    rule: bool | None = None
    skills_mode: Literal["none", "single", "all"] | None = None
    hook: bool | None = None


class RemoteStartIn(BaseModel):
    tunnel_mode: Literal["none", "cloudflared", "tailscale", "custom"] = "none"
    custom_public_url: str = Field(default="", max_length=512)
    port: int | None = Field(default=None, ge=0, le=65535)


class RemoteTokenIn(BaseModel):
    label: str = Field(default="Cloud Agent", min_length=1, max_length=120)
    client_preset: str = Field(default="custom", max_length=64)
    scopes: list[str] | None = None


class BriefExportIn(BaseModel):
    preset: Literal["compact", "full"] = "compact"
    max_tokens: int | None = Field(default=None, ge=300, le=12000)
    project: str | None = Field(default=None, max_length=160)
    target_agent: str = Field(default="instinct", max_length=64)
    format: Literal["markdown", "agents_md", "interoperable"] = "markdown"


class AgentMemoryImportIn(BaseModel):
    authorized: StrictBool = False
    source_keys: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=200
    )


_SOURCES_FULL_RECONCILE_TTL_SEC = 600.0
_SOURCES_MAX_DELTA_ROWS = 50_000
_KV_COUNT_TTL_SEC = 15.0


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


def _vault_t1_files_sig(data_dir: Path) -> tuple[Any, ...]:
    vdir = default_vault_dir(data_dir)
    return (
        _stat_sig(vdir / "vault.sqlite3"),
        _stat_sig(vdir / "vault.sqlite3-wal"),
    )


def _wiki_dir_sig(vroot: Path) -> tuple[Any, ...]:
    """Fast (~0.1ms) mtime signature of the vault wiki directory tree for instant invalidation."""
    wiki_dir = vroot / "wiki"
    top_sig = _stat_sig(wiki_dir)
    if top_sig is None:
        return (_stat_sig(vroot),)
    sub_sigs: list[tuple[str, tuple[int, int] | None]] = []
    with contextlib.suppress(OSError), os.scandir(wiki_dir) as entries:
        folders = sorted(
            entry.name for entry in entries
            if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)
        )
        for name in folders[:24]:
            sub_sigs.append((name, _stat_sig(wiki_dir / name)))
    return (top_sig, tuple(sub_sigs))


def _count_knowledge_vault_pages_fast(data_dir: Path, vroot: Path) -> int:
    """Count Knowledge Vault wiki pages without scanning pending raw files or parsing Markdown bodies."""
    kv_mgr = KnowledgeVaultManager(data_dir)
    collect_fn = getattr(kv_mgr, "_collect_vault_markdown_entries", None)
    if callable(collect_fn):
        return len(collect_fn(vroot.resolve()))
    kv_counts = kv_mgr.get_lightweight_counts(vroot)
    return int(kv_counts.get("page_count") or 0)


def _resolve_workbench_url(request: Request) -> str:
    host = (request.headers.get("host") or "").strip()
    if host:
        scheme = request.url.scheme or "http"
        return f"{scheme}://{host}".rstrip("/")
    return "http://127.0.0.1:8765"


def _count_vault_t1_fields_readonly(data_dir: Path) -> int | None:
    """Count T1 `agent_readable` projected fields without unlocking or writing audit rows."""
    try:
        vstore = VaultStore(default_vault_dir(data_dir))
        if not vstore.is_initialized():
            return 0
        with vstore._tx(False) as conn:
            row = conn.execute(
                """SELECT COUNT(*)
                   FROM vault_agent_readable a
                   JOIN vault_records r ON r.id = a.record_id
                   WHERE r.deleted = 0"""
            ).fetchone()
            return int(row[0] or 0) if row else 0
    except Exception:
        return None


def _build_sources_summary(
    data_dir: Path,
    store: HubStore | None = None,
    *,
    by_source: dict[str, int] | None = None,
    plugin_labels: dict[str, str] | None = None,
    kv_count: int | None = None,
    t1_count: int | None = None,
) -> dict[str, Any]:
    if by_source is None:
        if store is not None:
            stats = store.stats()
            by_source = {str(k): int(v or 0) for k, v in (stats.get("by_source") or {}).items()}
            total_events = int(stats.get("raw_total") or 0)
        else:
            by_source = {}
            total_events = 0
    else:
        total_events = sum(int(v or 0) for v in by_source.values())

    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for src_id, label in _CORE_SOURCE_LABELS.items():
        cnt = int(by_source.get(src_id) or 0)
        items.append(
            {
                "id": src_id,
                "label": label,
                "active": cnt > 0,
                "count": cnt,
            }
        )
        seen_ids.add(src_id)

    # Include any additional non-vault connector sources neutrally
    eff_plugin_labels: dict[str, str] = {}
    if plugin_labels is not None:
        eff_plugin_labels = plugin_labels
    else:
        with contextlib.suppress(Exception):
            eff_plugin_labels = PluginManager(data_dir).source_label_map()
    for src_id, cnt in sorted(by_source.items()):
        if src_id in seen_ids or src_id == "vault":
            continue
        c_val = int(cnt or 0)
        if c_val <= 0:
            continue
        friendly_label = (
            _CONNECTOR_SOURCE_LABELS.get(src_id)
            or eff_plugin_labels.get(src_id)
            or src_id.replace("_", " ").replace(".", " · ")
        )
        items.append(
            {
                "id": src_id,
                "label": friendly_label,
                "active": True,
                "count": c_val,
            }
        )
        seen_ids.add(src_id)

    # Knowledge Vault summary
    if kv_count is None:
        eff_kv_count = 0
        with contextlib.suppress(Exception):
            kv_mgr = KnowledgeVaultManager(data_dir, hub_store=store)
            cfg = kv_mgr.get_config()
            vroot = _resolve_vault_root(cfg.get("vault_path") or "")
            if vroot is not None:
                eff_kv_count = _count_knowledge_vault_pages_fast(data_dir, vroot)
    else:
        eff_kv_count = int(kv_count)
    items.append(
        {
            "id": "knowledge_vault",
            "label": "知识库",
            "active": eff_kv_count > 0,
            "count": eff_kv_count,
        }
    )

    # Vault T1 (agent_readable) summary — strictly non-secret count
    eff_t1_count = (_count_vault_t1_fields_readonly(data_dir) or 0) if t1_count is None else int(t1_count)
    items.append(
        {
            "id": "vault_t1",
            "label": "Vault T1 资料",
            "active": eff_t1_count > 0,
            "count": eff_t1_count,
        }
    )

    active_count = sum(1 for it in items if it["active"])
    return {
        "active_count": active_count,
        "total_events": total_events,
        "items": items,
    }


def _fallback_install_all_detected(
    data_dir: Path,
    *,
    workbench_url: str,
    home_dir: Path | None = None,
    mode: str = DEFAULT_CHANNEL_MODE,
    profile: str | None = None,
) -> dict[str, Any]:
    """Install all detected local Agent clients cleanly even before `install_all_detected_agents` lands."""
    _require_editable(data_dir)
    status = _call_compat(
        get_agents_connect_status,
        data_dir,
        workbench_url=workbench_url,
        home_dir=home_dir,
        profile=profile or DEFAULT_MCP_PROFILE,
    )
    installed_ids: list[str] = []
    skipped_ids: list[str] = []
    errors: list[dict[str, str]] = []

    for client in status.get("clients") or []:
        cid = str(client.get("id") or "")
        if not cid:
            continue
        detected = bool(client.get("detected") if "detected" in client else client.get("installed"))
        connected = bool(client.get("connected"))
        needs_upgrade = bool(
            client.get("needs_upgrade")
            if "needs_upgrade" in client
            else (connected and not bool(client.get("up_to_date")))
        )
        if not detected:
            skipped_ids.append(cid)
            continue
        mcp = (client.get("layers") or {}).get("mcp") or {}
        if mcp.get("disabled") or (connected and not needs_upgrade):
            skipped_ids.append(cid)
            continue
        try:
            _call_compat(
                install_agent_mcp,
                cid,
                data_dir=data_dir,
                workbench_url=workbench_url,
                home_dir=home_dir,
                mode=mode,
                profile=profile,
            )
            installed_ids.append(cid)
        except Exception as exc:
            errors.append({"client_id": cid, "error": str(exc)})

    return {
        "ok": len(errors) == 0,
        "installed_count": len(installed_ids),
        "installed_ids": installed_ids,
        "skipped_ids": skipped_ids,
        "errors": errors,
    }


def build_connect_router(data_dir: Path, *, home_dir: Path | None = None) -> APIRouter:
    """Create the `/api/v1/connect/*` FastAPI APIRouter for Context <-> Agent Connect Hub."""
    root = Path(data_dir).expanduser()
    controller = get_remote_mcp_controller(root)
    router = APIRouter()

    # Dedicated lock-isolated read-only SQLite connection + incremental by-source cache.
    # Never opens a RW HubStore or calls full `store.stats()` (which scans 1.88M links + 11k blobs).
    sources_ro: dict[str, Any] = {
        "lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "by_source": None,
        "max_rowid": 0,
        "full_reconciled_at": 0.0,
    }
    plugin_labels_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "sig": None,
        "labels": {},
    }
    t1_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "sig": None,
        "count": 0,
    }
    kv_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "cfg_sig": None,
        "vroot_str": "",
        "wiki_sig": None,
        "count": 0,
        "ts": 0.0,
        "refreshing": False,
        "generation": 0,
    }

    def _close_sources_ro_locked() -> None:
        old = sources_ro["conn"]
        sources_ro["conn"] = None
        sources_ro["inode"] = None
        sources_ro["cache_key"] = None
        sources_ro["by_source"] = None
        sources_ro["max_rowid"] = 0
        sources_ro["full_reconciled_at"] = 0.0
        if old is not None:
            with contextlib.suppress(Exception):
                old.close()

    def _invalidate_connect_caches() -> None:
        invalidate_agents_connect_cache()
        with sources_ro["lock"]:
            sources_ro["cache_key"] = None
            sources_ro["by_source"] = None
            sources_ro["max_rowid"] = 0
            sources_ro["full_reconciled_at"] = 0.0
        with plugin_labels_cache["lock"]:
            plugin_labels_cache["sig"] = None
        with t1_cache["lock"]:
            t1_cache["sig"] = None
        with kv_cache["lock"]:
            kv_cache["generation"] += 1
            kv_cache["ts"] = 0.0
            kv_cache["cfg_sig"] = None
            kv_cache["wiki_sig"] = None

    def _read_by_source_ro(*, force_refresh: bool = False) -> dict[str, int]:
        db_path = root / "hub.sqlite3"
        with sources_ro["lock"]:
            try:
                st = db_path.stat()
            except OSError:
                _close_sources_ro_locked()
                return {}

            inode = (int(st.st_dev), int(st.st_ino))
            for attempt in range(2):
                try:
                    if sources_ro["conn"] is None or sources_ro["inode"] != inode:
                        _close_sources_ro_locked()
                        conn = sqlite3.connect(
                            f"file:{db_path}?mode=ro",
                            uri=True,
                            check_same_thread=False,
                            timeout=1.0,
                        )
                        conn.execute("PRAGMA query_only = ON")
                        conn.execute("PRAGMA temp_store = MEMORY")
                        conn.execute("PRAGMA cache_size = -16000")
                        sources_ro["conn"] = conn
                        sources_ro["inode"] = inode

                    conn = sources_ro["conn"]
                    dv_row = conn.execute("PRAGMA data_version").fetchone()
                    dv = int(dv_row[0]) if dv_row is not None else 0
                    cache_key = (inode, dv)
                    if (
                        not force_refresh
                        and sources_ro["cache_key"] == cache_key
                        and isinstance(sources_ro["by_source"], dict)
                    ):
                        return dict(sources_ro["by_source"])

                    in_tx = False
                    snap_dv = dv
                    now_mono = time.monotonic()
                    try:
                        conn.execute("BEGIN")
                        in_tx = True
                        dv2 = conn.execute("PRAGMA data_version").fetchone()
                        if dv2 is not None:
                            snap_dv = int(dv2[0])
                        tbl = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='raw_events'"
                        ).fetchone()
                        raw_revision = aggregate_changes.revision(conn, "raw_events")
                        if tbl is None:
                            by_source: dict[str, int] = {}
                            cur_max_rowid = 0
                            full_reconciled_at = now_mono
                        else:
                            max_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                            cur_max_rowid = int(max_row[0] or 0) if max_row is not None else 0
                            prev_by_source = sources_ro["by_source"]
                            prev_max_rowid = int(sources_ro["max_rowid"] or 0)
                            prev_full_at = float(sources_ro["full_reconciled_at"] or 0.0)
                            can_incremental = (
                                not force_refresh
                                and raw_revision is not None
                                and raw_revision == sources_ro.get("raw_revision")
                                and isinstance(prev_by_source, dict)
                                and prev_max_rowid > 0
                                and cur_max_rowid >= prev_max_rowid
                                and (cur_max_rowid - prev_max_rowid) <= _SOURCES_MAX_DELTA_ROWS
                                and (now_mono - prev_full_at) < _SOURCES_FULL_RECONCILE_TTL_SEC
                            )
                            if can_incremental:
                                by_source = dict(prev_by_source)
                                full_reconciled_at = prev_full_at
                                for src_val, cnt_val in conn.execute(
                                    """SELECT source, COUNT(*)
                                       FROM raw_events NOT INDEXED
                                       WHERE rowid > ? AND deleted = 0
                                       GROUP BY source""",
                                    (prev_max_rowid,),
                                ).fetchall():
                                    if src_val is None:
                                        continue
                                    s_key = str(src_val)
                                    by_source[s_key] = by_source.get(s_key, 0) + int(cnt_val or 0)
                            else:
                                by_source = {
                                    str(r[0]): int(r[1] or 0)
                                    for r in conn.execute(
                                        "SELECT source, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY source"
                                    ).fetchall()
                                    if r[0] is not None
                                }
                                full_reconciled_at = now_mono
                    finally:
                        if in_tx:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("COMMIT")

                    sources_ro["cache_key"] = (inode, snap_dv)
                    sources_ro["by_source"] = dict(by_source)
                    sources_ro["raw_revision"] = raw_revision
                    sources_ro["max_rowid"] = cur_max_rowid
                    sources_ro["full_reconciled_at"] = full_reconciled_at
                    return by_source
                except sqlite3.Error:
                    _close_sources_ro_locked()
                    if attempt == 1:
                        return {}
        return {}

    def _get_plugin_labels_cached(*, force_refresh: bool = False) -> dict[str, str]:
        pdir = root / "plugins"
        dir_sig = _stat_sig(pdir)
        manifest_sigs: list[tuple[str, tuple[int, int] | None]] = []
        if dir_sig is not None:
            with contextlib.suppress(OSError):
                for entry in sorted(pdir.iterdir()):
                    if entry.is_dir():
                        msig = _stat_sig(entry / "manifest.json")
                        if msig is not None:
                            manifest_sigs.append((entry.name, msig))
        sig = (dir_sig, tuple(manifest_sigs))
        with plugin_labels_cache["lock"]:
            if not force_refresh and plugin_labels_cache["sig"] == sig:
                return dict(plugin_labels_cache["labels"])
            try:
                labels = PluginManager(root).source_label_map()
            except Exception:
                plugin_labels_cache["sig"] = None
                return {}
            plugin_labels_cache["sig"] = sig
            plugin_labels_cache["labels"] = dict(labels)
        return labels

    def _get_vault_t1_count_cached(*, force_refresh: bool = False) -> int:
        sig = _vault_t1_files_sig(root)
        with t1_cache["lock"]:
            if not force_refresh and t1_cache["sig"] == sig:
                return int(t1_cache["count"])
            cnt = _count_vault_t1_fields_readonly(root)
            if cnt is None:
                t1_cache["sig"] = None
                return 0
            t1_cache["sig"] = sig
            t1_cache["count"] = cnt
        return cnt

    def _get_kv_page_count_cached(*, force_refresh: bool = False) -> int:
        cfg_path = root / "knowledge_vault_config.json"
        cfg_sig = _stat_sig(cfg_path)
        now_t = time.monotonic()

        with kv_cache["lock"]:
            cached_cfg_sig = kv_cache["cfg_sig"]
            cached_vroot_str = str(kv_cache["vroot_str"] or "")
            cached_wiki_sig = kv_cache["wiki_sig"]
            cached_cnt = int(kv_cache["count"])
            cached_ts = float(kv_cache["ts"])
            cached_generation = kv_cache["generation"]

        cached = not force_refresh and cached_cfg_sig == cfg_sig and cached_ts > 0.0
        if cached and not cached_vroot_str and (now_t - cached_ts) < _KV_COUNT_TTL_SEC:
            return 0
        if cached and cached_vroot_str:
            vroot_cached = Path(cached_vroot_str)
            cur_wiki_sig = _wiki_dir_sig(vroot_cached)
            if cur_wiki_sig == cached_wiki_sig:
                if (now_t - cached_ts) < _KV_COUNT_TTL_SEC:
                    return cached_cnt
                # Stale-while-revalidate when only TTL elapsed and wiki dir mtimes match
                should_spawn = False
                with kv_cache["lock"]:
                    if not kv_cache["refreshing"] and kv_cache["generation"] == cached_generation:
                        kv_cache["refreshing"] = True
                        should_spawn = True
                if should_spawn:
                    def _bg_refresh(vr: Path, csig: Any, wsig: Any) -> None:
                        try:
                            fresh = _count_knowledge_vault_pages_fast(root, vr)
                            with kv_cache["lock"]:
                                if (
                                    kv_cache["generation"] == cached_generation
                                    and kv_cache["cfg_sig"] == csig
                                    and kv_cache["vroot_str"] == str(vr)
                                ):
                                    kv_cache["count"] = fresh
                                    kv_cache["wiki_sig"] = wsig
                                    kv_cache["ts"] = time.monotonic()
                        except Exception:
                            # Keep the previous valid count and back off for
                            # one TTL. Never overwrite a newer foreground read.
                            with kv_cache["lock"]:
                                if kv_cache["generation"] == cached_generation:
                                    kv_cache["ts"] = time.monotonic()
                        finally:
                            with kv_cache["lock"]:
                                kv_cache["refreshing"] = False

                    threading.Thread(
                        target=_bg_refresh,
                        args=(vroot_cached, cfg_sig, cur_wiki_sig),
                        name="connect-kv-count-refresh",
                        daemon=True,
                    ).start()
                return cached_cnt

        kv_count = 0
        vroot_str = ""
        wiki_sig: Any = None
        with kv_cache["lock"]:
            kv_cache["generation"] += 1
            generation = kv_cache["generation"]
            kv_cache["ts"] = 0.0
        try:
            kv_mgr = KnowledgeVaultManager(root)
            cfg = kv_mgr.get_config()
            vroot = _resolve_vault_root(cfg.get("vault_path") or "")
            if vroot is not None:
                vroot_str = str(vroot)
                wiki_sig = _wiki_dir_sig(vroot)
                kv_count = _count_knowledge_vault_pages_fast(root, vroot)
        except Exception:
            return 0
        with kv_cache["lock"]:
            if kv_cache["generation"] != generation:
                return kv_count
            kv_cache["cfg_sig"] = cfg_sig
            kv_cache["vroot_str"] = vroot_str
            kv_cache["wiki_sig"] = wiki_sig
            kv_cache["count"] = kv_count
            kv_cache["ts"] = time.monotonic()
        return kv_count

    @router.get("/api/v1/connect/overview")
    def connect_overview(request: Request, refresh: bool = False) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        if refresh:
            invalidate_agents_connect_cache()
        by_source = _read_by_source_ro(force_refresh=refresh)
        sources = _build_sources_summary(
            root,
            by_source=by_source,
            plugin_labels=_get_plugin_labels_cached(force_refresh=refresh),
            kv_count=_get_kv_page_count_cached(force_refresh=refresh),
            t1_count=_get_vault_t1_count_cached(force_refresh=refresh),
        )
        local_raw = _call_compat(
            get_agents_connect_status,
            root,
            workbench_url=wb_url,
            home_dir=home_dir,
            include_visibility=False,
            include_dream_status=False,
            include_snippets=False,
        )

        clients = list(local_raw.get("clients") or [])
        normalized_clients: list[dict[str, Any]] = []
        for c in clients:
            c_copy = dict(c)
            detected = bool(c_copy.get("detected") if "detected" in c_copy else c_copy.get("installed"))
            connected = bool(c_copy.get("connected"))
            needs_upgrade = bool(
                c_copy.get("needs_upgrade")
                if "needs_upgrade" in c_copy
                else (connected and not bool(c_copy.get("up_to_date")))
            )
            c_copy["detected"] = detected
            c_copy["needs_upgrade"] = needs_upgrade
            if "scope_summary" not in c_copy:
                c_copy["scope_summary"] = "记忆 + 知识库 + Vault T1"
            normalized_clients.append(c_copy)

        connected_names = [
            str(c.get("name") or c.get("id")) for c in normalized_clients if c.get("connected")
        ]
        detected_count = sum(1 for c in normalized_clients if c["detected"])
        connected_count = len(connected_names)

        total_startup_tokens = int(
            local_raw.get("total_startup_tokens")
            if "total_startup_tokens" in local_raw
            else sum(
                int((c.get("token_bill") or {}).get("startup_tokens") or 0)
                for c in normalized_clients
            )
        )
        legacy_4layer_count = int(
            local_raw.get("legacy_4layer_count")
            if "legacy_4layer_count" in local_raw
            else sum(
                1
                for c in normalized_clients
                if (c.get("token_bill") or {}).get("is_legacy_4layer")
            )
        )

        remote_status = controller.status(audit_limit=20)
        return {
            "ok": True,
            "sources": sources,
            "local": {
                "connected_count": connected_count,
                "detected_count": detected_count,
                "total_count": len(normalized_clients),
                "connected_names": connected_names,
                "paused": bool(local_raw.get("paused")),
                "pause_recovery_required": bool(local_raw.get("pause_recovery_required")),
                "paused_at_ms": local_raw.get("paused_at_ms"),
                "paused_client_count": int(local_raw.get("paused_client_count") or 0),
                "total_startup_tokens": total_startup_tokens,
                "legacy_4layer_count": legacy_4layer_count,
                "clients": normalized_clients,
            },
            "remote": remote_status,
            "cloud_presets": CLOUD_AGENT_PRESETS,
        }

    @router.post("/api/v1/connect/local/install-all")
    def connect_local_install_all(
        request: Request,
        body: LocalInstallAllIn | None = None,
    ) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        mode = (body.mode if body is not None else DEFAULT_CHANNEL_MODE) or DEFAULT_CHANNEL_MODE
        prof = body.profile if body is not None else None
        try:
            _require_editable(root)
            install_all_fn = getattr(_agent_connect_mod, "install_all_detected_agents", None)
            if callable(install_all_fn):
                res = _call_compat(
                    install_all_fn,
                    data_dir=root,
                    home_dir=home_dir,
                    mode=mode,
                    profile=prof,
                    workbench_url=wb_url,
                )
                invalidate_agents_connect_cache()
                if isinstance(res, dict):
                    return {"ok": True, **res}
            out = _fallback_install_all_detected(
                root,
                workbench_url=wb_url,
                home_dir=home_dir,
                mode=mode,
                profile=prof,
            )
            invalidate_agents_connect_cache()
            return out
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/connect/local/pause")
    def connect_local_pause(request: Request) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        try:
            res = pause_all_agent_injections(
                root,
                home_dir=home_dir,
                workbench_url=wb_url,
            )
            invalidate_agents_connect_cache()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/connect/local/resume")
    def connect_local_resume(request: Request) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        try:
            res = resume_all_agent_injections(
                root,
                home_dir=home_dir,
                workbench_url=wb_url,
            )
            invalidate_agents_connect_cache()
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/connect/local/slim-down")
    def connect_local_slim_down(
        request: Request,
        body: LocalSlimDownIn | None = None,
    ) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        req = body if body is not None else LocalSlimDownIn(all=True)
        try:
            if req.client_id and not req.all:
                res = slim_down_agent_client(
                    req.client_id,
                    data_dir=root,
                    home_dir=home_dir,
                    workbench_url=wb_url,
                )
            else:
                res = slim_down_all_agents(
                    root,
                    home_dir=home_dir,
                    workbench_url=wb_url,
                )
            invalidate_agents_connect_cache()
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/connect/local/layers")
    def connect_local_layers(
        request: Request,
        body: LocalLayersIn,
    ) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        mcp_arg = body.mcp_profile if "mcp_profile" in body.model_fields_set else _UNSET
        try:
            res = set_agent_client_layers(
                body.client_id,
                data_dir=root,
                home_dir=home_dir,
                workbench_url=wb_url,
                mcp_profile=mcp_arg,
                rule=body.rule,
                skills_mode=body.skills_mode,
                hook=body.hook,
            )
            invalidate_agents_connect_cache()
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/v1/connect/local/{client_id}/verify")
    def verify_local_connection(client_id: str, request: Request) -> dict[str, Any]:
        from .agent_probe import verify_agent_client

        try:
            return verify_agent_client(
                client_id, data_dir=root, home_dir=home_dir, workbench_url=_resolve_workbench_url(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown client") from exc

    @router.get("/api/v1/connect/local/{client_id}/injection-preview")
    def connect_local_injection_preview(client_id: str, request: Request) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        try:
            return get_client_injection_preview(
                client_id,
                data_dir=root,
                home_dir=home_dir,
                workbench_url=wb_url,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/v1/connect/remote/status")
    def connect_remote_status() -> dict[str, Any]:
        st = controller.status(audit_limit=20)
        return {"ok": True, **st, "status": st}

    @router.post("/api/v1/connect/remote/start")
    def connect_remote_start(body: RemoteStartIn | None = None) -> dict[str, Any]:
        req = body if body is not None else RemoteStartIn()
        try:
            st = controller.start(
                tunnel_mode=req.tunnel_mode,
                custom_public_url=req.custom_public_url,
                port=req.port,
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "status": st}

    @router.post("/api/v1/connect/remote/stop")
    def connect_remote_stop() -> dict[str, Any]:
        st = controller.stop()
        return {"ok": True, "status": st}

    @router.post("/api/v1/connect/remote/token")
    def connect_remote_token(body: RemoteTokenIn) -> dict[str, Any]:
        try:
            plaintext_token, grant_meta = controller.grant_store.create_static_grant(
                label=body.label,
                client_preset=body.client_preset,
                scopes=body.scopes,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        st = controller.status(audit_limit=0)
        endpoint_url = (
            st["mcp_endpoint_url"]
            if st["running"] and st["mcp_endpoint_url"]
            else f"http://127.0.0.1:{st['port'] or DEFAULT_REMOTE_MCP_PORT}/mcp"
        )
        return {
            "ok": True,
            "token": plaintext_token,
            "grant": grant_meta,
            "mcp_endpoint_url": endpoint_url,
        }

    @router.delete("/api/v1/connect/remote/grants/{grant_id}")
    def connect_remote_revoke_grant(grant_id: str) -> dict[str, Any]:
        revoked = controller.grant_store.revoke_grant(grant_id)
        if not revoked:
            raise HTTPException(status_code=404, detail=f"Grant not found: {grant_id}")
        return {"ok": True, "revoked_id": grant_id}

    @router.get("/api/v1/connect/remote/audit")
    def connect_remote_audit(limit: int = 30) -> dict[str, Any]:
        rows = read_remote_audit(root, limit=limit)
        return {"ok": True, "items": rows, "audit": rows, "count": len(rows)}

    @router.post("/api/v1/connect/brief/export")
    def connect_brief_export(body: BriefExportIn | None = None) -> dict[str, Any]:
        req = body if body is not None else BriefExportIn()
        return build_portable_context_brief(
            root,
            preset=req.preset,
            max_tokens=req.max_tokens,
            project=req.project,
            target_agent=req.target_agent,
            format=req.format,
        )

    @router.get("/api/v1/connect/agent-memories/discover")
    def connect_agent_memories_discover() -> JSONResponse:
        store = HubStore(root)
        try:
            payload = discover_agent_memories(store, home_dir=home_dir)
        finally:
            store.close()
        _invalidate_connect_caches()
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.post("/api/v1/connect/agent-memories/import")
    def connect_agent_memories_import(body: AgentMemoryImportIn) -> JSONResponse:
        if not body.authorized:
            raise HTTPException(
                status_code=400,
                detail="需要先获得你的明确授权（authorized=true）才能导入外部 Agent 记忆。",
            )
        if not body.source_keys:
            raise HTTPException(
                status_code=400,
                detail="请至少选择一个已发现的 Agent 记忆来源。",
            )
        store = HubStore(root)
        try:
            payload = import_agent_memories(
                store,
                source_keys=body.source_keys,
                authorized=body.authorized,
                home_dir=home_dir,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            store.close()
        _invalidate_connect_caches()
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    return router
