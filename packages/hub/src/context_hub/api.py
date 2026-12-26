"""FastAPI HTTP API for Context Hub v2."""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import stat
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from .agent_pause import paused, paused_result
from .atomic_io import atomic_write_text, read_json_dict_safe
from .browser_ingest import EXTENSION_ORIGINS, prepare_events
from .context_http import check_query
from .context_stream import RawContext, Scope
from .curation_rules import (
    build_curator_prompt,
    load_curation_rules,
    load_curator_skill,
    reset_curator_skill,
    save_curator_skill,
)
from .diagnostics_log import normalize_api_path, scrub_diagnostic_text
from .dream_runner import (
    compute_next_scheduled_run_ms,
    detect_dream_runners,
    is_capture_privacy_paused,
    load_dream_config,
    run_daily_dream,
    save_dream_config,
)
from .evidence_visibility import has_private_evidence
from .models import (
    CollectorStatusIn,
    CurationBatchIn,
    MemoryCurationIn,
    PrivacyRuleIn,
    PrivacyTier,
    RawEventIn,
    now_ms,
)
from .privacy import redact_agent_payload, sanitize_browser_source_id
from .store import HubStore, HubStoreError

logger = logging.getLogger(__name__)

_RETIRED_WEB_SPA_NOTICE: dict[str, str] = {
    "service": "Context Hub v2",
    "message": "Legacy web/ SPA has been retired. Launch the local Workbench with `uv run raw-memory-eval workbench --port 8765`.",
    "docs": "/docs",
}

_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver", "testclient"})
_RAW_MEMORY_LOOPBACK_PORTS = frozenset({8765, 8741})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DISALLOWED_SIMPLE_CONTENT_TYPES = frozenset(
    {
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    }
)
_MAX_MARKDOWN_FILE_BYTES = 2 * 1024 * 1024
_EXTENSION_ORIGIN_RE = re.compile(
    r"^(?:chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+)$", re.I
)
_EXTENSION_ALLOWED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v2/health"),
        ("POST", "/api/v2/events"),
        ("POST", "/api/v2/events/batch"),
        ("POST", "/api/v2/events/revoke"),
    }
)


def _extract_host_and_port(raw_host: str) -> tuple[str, int | None] | None:
    """Parse an HTTP Host header into `(host, port)`. Returns `None` on malformed host/port."""
    h = raw_host.strip().lower()
    if not h:
        return ("", None)
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None
        host = h[1:end]
        rest = h[end + 1 :]
        if not rest:
            return (host, None)
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
        if not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None
    if ":" in h:
        if h.count(":") > 1:
            return None
        host, port_str = h.split(":", 1)
        if not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None
    return (h, None)


def _extract_host_only(raw_host: str) -> str:
    parsed = _extract_host_and_port(raw_host)
    return parsed[0] if parsed is not None else ""


def _is_loopback_origin(
    origin: str,
    *,
    host_name: str = "",
    host_port: int | None = None,
    scheme: str = "http",
    allowed_default_ports: frozenset[int] = _RAW_MEMORY_LOOPBACK_PORTS,
) -> bool:
    try:
        parsed = urlparse(origin)
        origin_port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        return False
    origin_host = (parsed.hostname or "").lower()
    if origin_host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    effective_origin_port = (
        origin_port if origin_port is not None else (443 if parsed.scheme == "https" else 80)
    )
    if host_port is not None:
        return effective_origin_port == host_port or (
            host_port in allowed_default_ports and effective_origin_port in allowed_default_ports
        )
    if host_name in {"", "testserver", "testclient"}:
        return effective_origin_port in allowed_default_ports
    default_host_port = 443 if scheme == "https" else 80
    return effective_origin_port == default_host_port


def _is_disallowed_simple_content_type(method: str, raw_content_type: str) -> bool:
    if method not in _MUTATING_METHODS:
        return False
    media_type = raw_content_type.split(";", 1)[0].strip().lower()
    return media_type in _DISALLOWED_SIMPLE_CONTENT_TYPES


class LocalhostSecurityMiddleware(BaseHTTPMiddleware):
    """Self-contained fail-closed Host, Origin & Content-Type guard for standalone Hub HTTP API (L5)."""

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[override]
        raw_host = request.headers.get("host") or ""
        host_name = ""
        host_port: int | None = None
        if raw_host:
            parsed_host = _extract_host_and_port(raw_host)
            if parsed_host is None or parsed_host[0] not in _ALLOWED_HOSTS:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden Host header (localhost DNS rebinding protection)"},
                )
            host_name, host_port = parsed_host

        path = request.url.path
        origin = request.headers.get("origin")
        if path.startswith("/api/"):
            method = request.method.upper()
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if origin is not None:
                clean_origin = origin.strip()
                if clean_origin.lower() == "null":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden Origin: null on localhost API"},
                    )
                if _is_loopback_origin(
                    clean_origin,
                    host_name=host_name,
                    host_port=host_port,
                    scheme=request.url.scheme,
                ):
                    pass
                elif _EXTENSION_ORIGIN_RE.match(clean_origin):
                    if method == "OPTIONS":
                        req_method = (
                            (request.headers.get("access-control-request-method") or "")
                            .strip()
                            .upper()
                        )
                        if (req_method, path) not in _EXTENSION_ALLOWED_ENDPOINTS:
                            return JSONResponse(
                                status_code=403,
                                content={
                                    "detail": "Browser extension origin is restricted to minimal capture/ingest endpoints"
                                },
                            )
                    elif (method, path) not in _EXTENSION_ALLOWED_ENDPOINTS:
                        return JSONResponse(
                            status_code=403,
                            content={
                                "detail": "Browser extension origin is restricted to minimal capture/ingest endpoints"
                            },
                        )
                else:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden cross-origin request to localhost API"},
                    )
            elif sec_fetch_site == "cross-site":
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden cross-site request to localhost API"},
                )

            if _is_disallowed_simple_content_type(
                method,
                request.headers.get("content-type") or "",
            ):
                return JSONResponse(
                    status_code=415,
                    content={"detail": "Unsupported Content-Type on mutating localhost API endpoint"},
                )

        return await call_next(request)


class PrivacyUpdateBody(BaseModel):
    tier: PrivacyTier


class DecisionCorrectBody(BaseModel):
    statement: str = Field(..., min_length=1, max_length=16_000)
    evidence_ids: list[str] = Field(..., max_length=200)
    authority: str = Field(default="user_confirmed", max_length=64)


class FeedDiffAnnotateBody(BaseModel):
    annotation: str = Field(..., max_length=4_000)


class DreamConfigBody(BaseModel):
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
    openai_compat: dict[str, Any] | None = None


class DreamRunBody(BaseModel):
    date: str | None = None
    runner: str | None = None
    goal: str | None = None
    force: bool = True
    dry_run: bool = False


class DreamSkillSaveBody(BaseModel):
    markdown: str = Field(..., min_length=10, max_length=64_000)


class DreamLifecycleExtendBody(BaseModel):
    memory_id: str = Field(..., min_length=1, max_length=128)
    extend_days: int | None = Field(default=None, ge=1, le=3650)
    clear_ttl: bool = False
    restore: bool = True


class DreamLifecyclePromoteBody(BaseModel):
    memory_id: str = Field(..., min_length=1, max_length=128)
    promote: bool = True
    dry_run: bool = False


class DreamLifecycleSweepBody(BaseModel):
    dry_run: bool = False
    auto_promote_procedural: bool = False
    max_unused_days: int = Field(default=30, ge=1, le=365)


class BatchIngestBody(BaseModel):
    events: list[RawEventIn] = Field(..., max_length=500)


class RevokeSourceBody(BaseModel):
    source: str = Field(..., min_length=1, max_length=128)
    connector: str = Field(..., min_length=1, max_length=256)
    source_id: str = Field(..., min_length=1, max_length=2048)


def _load_or_create_token(data_dir: Path, name: str) -> str:
    path = data_dir / f"{name}.token"
    if path.is_file() and not path.is_symlink():
        return path.read_text(encoding="ascii").strip()
    token = secrets.token_urlsafe(32)
    atomic_write_text(path, token, mode=0o600)
    return token


def seed_demo_data(store: HubStore) -> dict[str, Any]:
    """Populate a realistic multi-channel synthetic scenario to showcase L0-L4 & Agent-as-Curator."""
    base = now_ms() - 40 * 60 * 1000
    events = [
        RawEventIn(
            id="ev_demo_voice_01",
            source="voice",
            kind="transcript_segment",
            t_start=base,
            t_end=base + 45_000,
            actor="self",
            device_id="apple-watch-ultra",
            project="context-os",
            content={
                "title": "散步灵感 · 整理算力架构讨论",
                "text": "我们不要在 Hub 里内置付费 API Key 跑摘要，改成 Agent-as-Curator，直接让用户已有的 Antigravity、Codex 或 WorkBuddy 来拉队列按规则整理。",
                "lang": "zh",
            },
            provenance={
                "connector": "record-for-agent",
                "source_id": "demo-rec-001",
                "locator": "record-for-agent://demo-rec-001#t=0,45",
            },
            privacy={"tier": "shareable"},
        ),
        RawEventIn(
            id="ev_demo_browser_01",
            source="browser",
            kind="page_read",
            t_start=base + 8 * 60 * 1000,
            t_end=base + 14 * 60 * 1000,
            actor="self",
            device_id="macbook-pro",
            project="context-os",
            content={
                "title": "Defuddle + SQLite FTS5 个人上下文管线设计参考",
                "url": "https://github.com/kepano/defuddle?utm_source=demo",
                "text": "Defuddle extracts clean Markdown preserving code fences and math. Combine with SQLite FTS5 trigram/bigram indexing for millisecond local search: uv run context-hub serve --port 8741",
                "summary": "使用 Defuddle 抽取干净网页正文并结合 SQLite FTS5 做本地毫秒级检索。",
            },
            context={"dwell_ms": 360_000, "scroll_depth": 0.88, "curation_tier": "auto_curated"},
            provenance={
                "connector": "browser-mv3",
                "source_id": "demo-page-defuddle",
                "locator": "https://github.com/kepano/defuddle",
            },
            privacy={"tier": "shareable"},
        ),
        RawEventIn(
            id="ev_demo_clip_01",
            source="clipboard",
            kind="copy",
            t_start=base + 12 * 60 * 1000,
            t_end=base + 12 * 60 * 1000,
            actor="self",
            device_id="macbook-pro",
            project="context-os",
            content={
                "title": "uv run context-hub serve --port 8741",
                "text": "uv run context-hub serve --port 8741",
            },
            context={"app_bundle": "com.google.Chrome"},
            provenance={
                "connector": "clipcontext",
                "source_id": "demo-clip-001",
                "locator": "Raw/chunks/00000000.json#item=demo-clip-001",
            },
            privacy={"tier": "shareable"},
        ),
        RawEventIn(
            id="ev_demo_chat_01",
            source="ai_chat",
            kind="chat_turn",
            t_start=base + 18 * 60 * 1000,
            t_end=base + 18 * 60 * 1000,
            actor="self",
            device_id="macbook-pro",
            project="context-os",
            content={
                "role": "user",
                "title": "确认社区消息渠道与 Context Vault 都留在主线",
                "text": "确认：社区消息连接器渠道和 Context Vault 都是 Context 补全计划的主线核心部分，另外整理模型改用 Agent-as-Curator 复用 Antigravity/Codex/WorkBuddy 算力。",
            },
            provenance={
                "connector": "chat-history/antigravity",
                "source_id": "demo-chat-turn-001",
                "locator": "antigravity://session-demo#turn=1",
            },
            privacy={"tier": "shareable"},
        ),
        RawEventIn(
            id="ev_demo_team_msg_01",
            source="chat.team",
            kind="message",
            t_start=base + 25 * 60 * 1000,
            t_end=base + 25 * 60 * 1000,
            actor="colleague_lin",
            device_id="macbook-pro",
            project="context-os",
            content={
                "title": "产品研发群 · 团队消息讨论",
                "text": "周五前把 SenseVoice-Small 本地中文转写接入 Hub 测一下“蓝鲸”那句样本，顺便看看 Vault 代理能不能回传脱敏正文。",
            },
            provenance={
                "connector": "team-chat-plugin",
                "source_id": "demo-chat-001",
                "locator": "chat://product-group#msg=001",
            },
            privacy={"tier": "shareable"},
        ),
    ]
    ingest_res = store.ingest_batch(events)

    # Seed one initial decision & supersede it to demonstrate bi-temporal evolution
    ep_list = store.list_episodes(project="context-os", limit=5)
    target_ep = ep_list[0]["id"] if ep_list else None
    if target_ep and not store.list_decisions(project="context-os"):
        initial = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="antigravity-demo",
                decisions=[
                    {
                        "project": "context-os",
                        "topic": "记忆整理算力策略",
                        "statement": "旧方案：在 Hub 服务端内置本地 Ollama 或外部 LLM API Key 自动跑摘要。",
                        "authority": "assistant_suggested",
                        "valid_at": base - 3_600_000,
                        "evidence_ids": ["ev_demo_voice_01"],
                    }
                ],
                notes="Initial baseline before user confirmation",
            ),
            allow_local_only=True,
        )
        old_dec_id = initial["committed"]["decisions"][0]
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="antigravity-demo",
                decisions=[
                    {
                        "project": "context-os",
                        "topic": "记忆整理算力策略",
                        "statement": "采用 Agent-as-Curator 范式：由用户已有 Agent（Antigravity / Codex / WorkBuddy）拉取队列、按显式规则整理并经强校验回写。",
                        "authority": "user_confirmed",
                        "valid_at": base + 18 * 60 * 1000,
                        "supersedes_decision_id": old_dec_id,
                        "evidence_ids": ["ev_demo_voice_01", "ev_demo_chat_01"],
                    },
                    {
                        "project": "context-os",
                        "topic": "主线模块范围",
                        "statement": "社区消息渠道插件与 Context Vault v2 均为 Context 补全计划核心主线，统一纳入 Workbench 与主仓架构。",
                        "authority": "user_confirmed",
                        "valid_at": base + 18 * 60 * 1000,
                        "evidence_ids": ["ev_demo_chat_01"],
                    },
                ],
                memories=[
                    {
                        "title": "跨渠道整理防幻觉底线",
                        "body": "每条摘要与决策必须绑定真实 Raw evidence_ids，且自动继承关联证据中最严格的隐私等级。",
                        "kind": "fact",
                        "project": "context-os",
                        "tags": ["architecture", "curation", "privacy"],
                        "evidence_ids": ["ev_demo_voice_01", "ev_demo_browser_01"],
                    }
                ],
                notes="Demo seed curation showing bi-temporal decision evolution",
            ),
            allow_local_only=True,
        )
        # Keep the episode pending_curation so the user can also test live Agent Curation right away!
    return {"seeded": ingest_res, "pending_episode": target_ep}


def create_app(
    data_dir: Path,
    *,
    allow_loopback_owner: bool = True,
) -> FastAPI:
    store = HubStore(data_dir)
    owner_token = _load_or_create_token(data_dir, "owner")
    agent_token = _load_or_create_token(data_dir, "agent")

    app = FastAPI(title="Context Hub v2", version="0.2.0")
    app.state.store = store
    app.state.owner_token = owner_token
    app.state.agent_token = agent_token

    # Register CORSMiddleware first so LocalhostSecurityMiddleware wraps it outermost
    # and blocks DNS rebinding, Origin: null, external origins, and unauthorized extension
    # preflights BEFORE any CORS headers can be attached.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8741",
            "http://localhost:8741",
        ],
        allow_origin_regex=r"^(chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+)$",
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Accept", "X-RawMemory-Extension-Token"],
    )
    app.add_middleware(LocalhostSecurityMiddleware)

    @app.exception_handler(RequestValidationError)
    async def _sanitized_validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Strip `input` and `ctx` so malformed requests never echo raw secrets or payloads in 422 responses.
        safe_errors = [
            {
                "type": str(err.get("type") or "value_error"),
                "loc": list(err.get("loc") or ()),
                "msg": str(err.get("msg") or "Invalid input"),
            }
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": safe_errors})

    @app.exception_handler(HubStoreError)
    async def _store_error(_: Request, exc: HubStoreError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"error": str(exc)})

    @app.exception_handler(sqlite3.OperationalError)
    async def _sqlite_operational_error_handler(
        request: Request, exc: sqlite3.OperationalError
    ) -> JSONResponse:
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return JSONResponse(
                status_code=503,
                content={"detail": "database_busy", "retryable": True},
                headers={"Retry-After": "2"},
            )
        logger.error(
            "Unhandled sqlite3.OperationalError on %s %s: %s",
            request.method,
            normalize_api_path(request.url.path),
            scrub_diagnostic_text(str(exc), max_len=240),
        )
        return JSONResponse(status_code=500, content={"detail": "database_error"})

    # Bounded, TTL-expiring per-origin ownership ledger for unpaired `--store` browser
    # extensions (mirroring Workbench Wave 3U-6). Grants strictly self-revoke capability
    # for `browser/browser-mv3` events newly created by that exact extension Origin via
    # `POST /api/v2/events` or `POST /api/v2/events/batch` within the 15-minute Undo window.
    _ext_self_revoke_ttl_ms = 900_000
    _ext_self_revoke_max_origins = 16
    _ext_self_revoke_max_per_origin = 512
    ext_recent_ingests_lock = threading.Lock()
    ext_recent_ingests: OrderedDict[str, OrderedDict[str, int]] = OrderedDict()
    ext_pairing_path = Path(data_dir).expanduser() / "vault" / "extension_pairing.json"

    def _prune_recent_ext_ingests_locked(now_val: int) -> None:
        cutoff = now_val - _ext_self_revoke_ttl_ms
        empty_origins: list[str] = []
        for orig_key, bucket in ext_recent_ingests.items():
            while bucket:
                oldest_sid, oldest_ts = next(iter(bucket.items()))
                if oldest_ts >= cutoff:
                    break
                bucket.pop(oldest_sid, None)
            if not bucket:
                empty_origins.append(orig_key)
        for orig_key in empty_origins:
            ext_recent_ingests.pop(orig_key, None)

    def _record_recent_ext_browser_ingest(
        origin_hdr: str,
        created_sids: list[str],
        updated_sids: list[str],
    ) -> None:
        clean_origin = (origin_hdr or "").strip()
        if not clean_origin or not _EXTENSION_ORIGIN_RE.fullmatch(clean_origin):
            return
        if not created_sids and not updated_sids:
            return
        orig_key = clean_origin.lower()
        now_val = now_ms()
        with ext_recent_ingests_lock:
            _prune_recent_ext_ingests_locked(now_val)
            for sid in created_sids:
                csid = sanitize_browser_source_id(str(sid or "")).strip()
                if not csid:
                    continue
                bucket = ext_recent_ingests.get(orig_key)
                if bucket is None:
                    while len(ext_recent_ingests) >= _ext_self_revoke_max_origins:
                        ext_recent_ingests.popitem(last=False)
                    bucket = OrderedDict()
                    ext_recent_ingests[orig_key] = bucket
                bucket[csid] = now_val
                bucket.move_to_end(csid)
                while len(bucket) > _ext_self_revoke_max_per_origin:
                    bucket.popitem(last=False)
                ext_recent_ingests.move_to_end(orig_key)
            # Updates refresh TTL ONLY for the origin that already created the source_id
            # (never transfer or hijack ownership of pre-existing or another origin's events).
            bucket = ext_recent_ingests.get(orig_key)
            if bucket is not None:
                for sid in updated_sids:
                    csid = sanitize_browser_source_id(str(sid or "")).strip()
                    if csid and csid in bucket:
                        bucket[csid] = now_val
                        bucket.move_to_end(csid)
                        ext_recent_ingests.move_to_end(orig_key)

    def _can_self_revoke_browser_event(origin_hdr: str, source_id: str) -> bool:
        clean_origin = (origin_hdr or "").strip()
        if not clean_origin or not _EXTENSION_ORIGIN_RE.fullmatch(clean_origin):
            return False
        csid = sanitize_browser_source_id(str(source_id or "")).strip()
        if not csid:
            return False
        now_val = now_ms()
        with ext_recent_ingests_lock:
            _prune_recent_ext_ingests_locked(now_val)
            bucket = ext_recent_ingests.get(clean_origin.lower())
            if not bucket:
                return False
            ts = bucket.get(csid)
            return ts is not None and (now_val - ts) <= _ext_self_revoke_ttl_ms

    def _consume_recent_ext_browser_ingest(origin_hdr: str, source_id: str) -> None:
        clean_origin = (origin_hdr or "").strip()
        if not clean_origin:
            return
        csid = sanitize_browser_source_id(str(source_id or "")).strip()
        if not csid:
            return
        orig_key = clean_origin.lower()
        with ext_recent_ingests_lock:
            bucket = ext_recent_ingests.get(orig_key)
            if bucket is not None:
                bucket.pop(csid, None)
                if not bucket:
                    ext_recent_ingests.pop(orig_key, None)

    def _load_extension_pairing() -> dict[str, Any]:
        if ext_pairing_path.is_symlink():
            return {"paired": False}
        data, corrupt = read_json_dict_safe(ext_pairing_path)
        if corrupt or not data or not data.get("paired"):
            return {"paired": False}
        origin = str(data.get("extension_origin") or "").strip()
        tok_hash = str(data.get("token_sha256") or "").strip()
        if not origin or not _EXTENSION_ORIGIN_RE.fullmatch(origin) or len(tok_hash) != 64:
            return {"paired": False}
        return {
            "paired": True,
            "extension_origin": origin,
            "token_sha256": tok_hash,
        }

    def _verify_paired_extension(request: Request) -> str:
        origin_hdr = (request.headers.get("origin") or "").strip()
        if not origin_hdr or not _EXTENSION_ORIGIN_RE.fullmatch(origin_hdr):
            raise HTTPException(
                status_code=403,
                detail="Extension revoke requires a verified browser extension Origin header",
            )
        pairing = _load_extension_pairing()
        if not pairing.get("paired"):
            raise HTTPException(
                status_code=403,
                detail="Browser extension is not paired and does not own this browser capture",
            )
        if origin_hdr.lower() != str(pairing["extension_origin"]).lower():
            raise HTTPException(
                status_code=403,
                detail="Unrecognized browser extension Origin (does not match paired extension)",
            )
        raw_tok = (request.headers.get("x-rawmemory-extension-token") or "").strip()
        if not raw_tok:
            raise HTTPException(
                status_code=403,
                detail="Missing X-RawMemory-Extension-Token header for paired browser extension",
            )
        got_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(got_hash, str(pairing["token_sha256"])):
            raise HTTPException(
                status_code=403,
                detail="Invalid X-RawMemory-Extension-Token header",
            )
        return origin_hdr

    def resolve_role(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> str:
        if authorization is not None and authorization.strip():
            if authorization.startswith("Bearer "):
                token = authorization[7:].strip()
                if hmac.compare_digest(token, owner_token):
                    return "owner"
                if hmac.compare_digest(token, agent_token):
                    return "agent"
            raise HTTPException(status_code=401, detail="Invalid bearer token")
        origin = request.headers.get("origin")
        if origin is not None:
            parsed_host = _extract_host_and_port(request.headers.get("host") or "")
            if parsed_host is None:
                raise HTTPException(status_code=403, detail="Forbidden Host header")
            host_name, host_port = parsed_host
            if not _is_loopback_origin(
                origin.strip(),
                host_name=host_name,
                host_port=host_port,
                scheme=request.url.scheme,
            ):
                raise HTTPException(status_code=401, detail="Bearer token required")
        client_host = request.client.host if request.client else ""
        if allow_loopback_owner and client_host in ("127.0.0.1", "::1", "testclient", "localhost"):
            return "owner"
        raise HTTPException(status_code=401, detail="Bearer token required")

    def view(payload: dict[str, Any], role: str) -> dict[str, Any]:
        return redact_agent_payload(payload) if role == "agent" else payload

    def require_owner(role: str = Depends(resolve_role)) -> str:
        if role != "owner":
            raise HTTPException(status_code=403, detail="Owner privileges required")
        return role

    def require_owner_or_extension(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> str:
        if authorization is not None and authorization.strip():
            role = resolve_role(request, authorization)
            if role != "owner":
                raise HTTPException(status_code=403, detail="Owner privileges required")
            return role
        origin = request.headers.get("origin")
        if origin is not None and _EXTENSION_ORIGIN_RE.fullmatch(origin.strip()):
            client_host = request.client.host if request.client else ""
            if allow_loopback_owner and client_host in ("127.0.0.1", "::1", "testclient", "localhost"):
                return "extension"
            raise HTTPException(status_code=401, detail="Bearer token required")
        role = resolve_role(request, authorization)
        if role != "owner":
            raise HTTPException(status_code=403, detail="Owner privileges required")
        return role

    def guard_agent_write(role: str) -> None:
        if role == "agent" and paused(data_dir):
            raise HTTPException(status_code=423, detail="Agent access is paused")

    # ---------------- Health & Stats ----------------
    @app.get("/api/v2/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "version": "0.2.0", "data_dir": str(data_dir)}

    @app.get("/api/v2/context/health")
    def context_health(role: str = Depends(resolve_role)) -> dict[str, Any]:
        return context_read(role, lambda: view(store.get_context_health(), role))

    def context_read(role: str, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        # A scan or blob read may finish after the owner has paused delivery.
        if role == "agent" and paused(data_dir):
            return paused_result()
        result = read()
        return paused_result() if role == "agent" and paused(data_dir) else result

    @app.get("/api/v2/context/coverage")
    def context_coverage(
        request: Request, days: int = 30, role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        check_query(request, "days")
        return context_read(role, lambda: RawContext(store).coverage(days=days, owner=role == "owner"))

    @app.get("/api/v2/context/timeline")
    def context_timeline(
        request: Request,
        project: str | None = None,
        session_id: str | None = None,
        source: str | None = None,
        query: str | None = None,
        since_ms: int = 0,
        until_ms: int | None = None,
        cursor: str | None = None,
        limit: int = 40,
        excerpt: int = 500,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        check_query(request, "project", "session_id", "source", "query", "since_ms", "until_ms",
                    "cursor", "limit", "excerpt")
        if cursor is not None and not cursor.strip():
            raise HTTPException(422, "Omit the cursor to start a new timeline")
        return context_read(role, lambda: RawContext(store).page(
            Scope(since_ms, until_ms, project, source, session_id, query),
            cursor=cursor, limit=limit, excerpt=excerpt,
        ))

    @app.get("/api/v2/context/evidence/{raw_id}")
    def context_evidence(
        request: Request,
        raw_id: str, stamp: str | None = None, offset: int = 0, limit: int = 4000,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        check_query(request, "stamp", "offset", "limit")
        return context_read(role, lambda: RawContext(store).expand(raw_id, stamp=stamp, offset=offset, limit=limit))

    @app.get("/api/v2/context/exchange/{raw_id}")
    def context_exchange(
        request: Request,
        raw_id: str, stamp: str, excerpt: int = 1200,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        from .context_exchange import exchange

        check_query(request, "stamp", "excerpt")
        return context_read(role, lambda: exchange(RawContext(store), raw_id, stamp, excerpt))

    @app.get("/api/v2/context/around/{raw_id}")
    def context_around(
        request: Request,
        raw_id: str, stamp: str, radius: int = 3, excerpt: int = 600,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        from .context_exchange import around

        check_query(request, "stamp", "radius", "excerpt")
        return context_read(role, lambda: around(RawContext(store), raw_id, stamp, radius=radius, excerpt=excerpt))

    @app.get("/api/v2/stats")
    def stats(role: str = Depends(resolve_role)) -> dict[str, Any]:
        return {**store.stats(), "role": role}

    # ---------------- Raw Events ----------------
    @app.get("/api/v2/events")
    def list_events(
        q: str = Query(default="", max_length=2000),
        source: Annotated[list[str] | None, Query()] = None,
        project: str | None = None,
        episode_id: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0, le=100_000),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        return context_read(
            role,
            lambda: view(
                {
                    "items": store.list_raw(
                        q=q,
                        sources=source,
                        project=project,
                        episode_id=episode_id,
                        since_ms=since_ms,
                        until_ms=until_ms,
                        limit=limit,
                        offset=offset,
                        agent=(role == "agent"),
                    )
                },
                role,
            ),
        )

    @app.post("/api/v2/events", status_code=201)
    def create_event(
        event: RawEventIn,
        request: Request,
        role: str = Depends(require_owner_or_extension),
    ) -> dict[str, Any]:
        origin_hdr = request.headers.get("origin", "")
        validated = prepare_events([event], store, origin_hdr)
        res = store.ingest_event(validated[0])
        if (
            role == "extension"
            and validated[0].source == "browser"
            and validated[0].provenance.connector == "browser-mv3"
        ):
            st_key = str(res.get("status") or "")
            if st_key == "created":
                _record_recent_ext_browser_ingest(origin_hdr, [validated[0].provenance.source_id], [])
            elif st_key == "updated":
                _record_recent_ext_browser_ingest(origin_hdr, [], [validated[0].provenance.source_id])
        return res

    @app.post("/api/v2/events/batch", status_code=201)
    def create_events_batch(
        body: BatchIngestBody,
        request: Request,
        role: str = Depends(require_owner_or_extension),
    ) -> dict[str, Any]:
        origin_hdr = request.headers.get("origin", "")
        validated = prepare_events(body.events, store, origin_hdr)
        if role != "extension":
            return store.ingest_batch(validated)
        counts = {"created": 0, "updated": 0, "existing": 0, "deleted_skipped": 0, "links_created": 0}
        touched_episodes: set[str] = set()
        created_browser_sids: list[str] = []
        updated_browser_sids: list[str] = []
        for item in validated:
            try:
                res = store.ingest_event(item, write_l0=True, sync_md=False)
            except HubStoreError as exc:
                if exc.status == 410:
                    counts["deleted_skipped"] += 1
                    continue
                raise
            st_key = str(res.get("status") or "existing")
            counts[st_key] = counts.get(st_key, 0) + 1
            counts["links_created"] += res.get("links_created", 0)
            if res.get("episode_id"):
                touched_episodes.add(res["episode_id"])
            if (
                st_key in ("created", "updated")
                and item.source == "browser"
                and item.provenance.connector == "browser-mv3"
            ):
                if st_key == "created":
                    created_browser_sids.append(item.provenance.source_id)
                else:
                    updated_browser_sids.append(item.provenance.source_id)
        if created_browser_sids or updated_browser_sids:
            _record_recent_ext_browser_ingest(origin_hdr, created_browser_sids, updated_browser_sids)
        return {**counts, "episodes_touched": len(touched_episodes)}

    @app.get("/api/v2/events/{raw_id}")
    def get_event(raw_id: str, role: str = Depends(resolve_role)) -> dict[str, Any]:
        return context_read(role, lambda: view(store.get_raw(raw_id, agent=(role == "agent")), role))

    @app.get("/api/v2/events/{raw_id}/content")
    def get_event_content(
        raw_id: str,
        offset: int = Query(default=0, ge=0, le=10_000_000),
        limit: int = Query(default=8000, ge=1, le=200_000),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        return context_read(
            role,
            lambda: view(
                store.get_raw_content(raw_id, offset=offset, limit=limit, agent=(role == "agent")),
                role,
            ),
        )

    @app.post("/api/v2/events/revoke")
    def revoke_event_by_source(
        body: RevokeSourceBody,
        request: Request,
        role: str = Depends(require_owner_or_extension),
    ) -> dict[str, Any]:
        origin_hdr = (request.headers.get("origin") or "").strip()
        origin_low = origin_hdr.lower()
        used_self_revoke = False
        if role == "extension" or origin_low.startswith(EXTENSION_ORIGINS):
            if body.source != "browser" or body.connector != "browser-mv3":
                raise HTTPException(
                    status_code=403,
                    detail="Extension origins can only revoke browser captures",
                )
            has_ext_token_hdr = "x-rawmemory-extension-token" in request.headers
            pairing = _load_extension_pairing()
            is_paired_origin = bool(
                pairing.get("paired")
                and origin_low == str(pairing.get("extension_origin") or "").strip().lower()
            )
            if (
                not has_ext_token_hdr
                and not is_paired_origin
                and _can_self_revoke_browser_event(origin_hdr, body.source_id)
            ):
                used_self_revoke = True
            else:
                _verify_paired_extension(request)
        res = store.delete_raw_by_source(body.source, body.connector, body.source_id)
        if used_self_revoke and res.get("deleted"):
            _consume_recent_ext_browser_ingest(origin_hdr, body.source_id)
        return res

    @app.patch("/api/v2/events/{raw_id}/privacy")
    def patch_event_privacy(
        raw_id: str,
        body: PrivacyUpdateBody,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        return store.update_raw_privacy(raw_id, body.tier)

    @app.delete("/api/v2/events/{raw_id}")
    def delete_event(raw_id: str, _: str = Depends(require_owner)) -> dict[str, Any]:
        return store.delete_raw(raw_id)

    # ---------------- Episodes ----------------
    @app.get("/api/v2/episodes")
    def list_episodes(
        project: str | None = None,
        status: str | None = None,
        source: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=100_000),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        return context_read(
            role,
            lambda: view(
                {
                    "items": store.list_episodes(
                        project=project,
                        status=status,
                        source=source,
                        since_ms=since_ms,
                        until_ms=until_ms,
                        limit=limit,
                        offset=offset,
                        agent=(role == "agent"),
                    )
                },
                role,
            ),
        )

    @app.get("/api/v2/episodes/{episode_id}")
    def get_episode(episode_id: str, role: str = Depends(resolve_role)) -> dict[str, Any]:
        return context_read(role, lambda: view(store.get_episode(episode_id, agent=(role == "agent")), role))

    # ---------------- Decisions & Projects ----------------
    @app.get("/api/v2/projects")
    def list_projects(role: str = Depends(resolve_role)) -> dict[str, Any]:
        return context_read(role, lambda: view({"items": store.list_projects(agent=(role == "agent"))}, role))

    @app.get("/api/v2/projects/{project}/state")
    def project_state(
        project: str,
        include_history: bool = True,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        return context_read(
            role,
            lambda: view(
                store.get_project_state(
                    project, include_history=include_history, agent=(role == "agent")
                ),
                role,
            ),
        )

    @app.get("/api/v2/decisions")
    def list_decisions(
        project: str | None = None,
        status: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        def _read_decisions() -> dict[str, Any]:
            from .md_memory import MarkdownMemoryStore, _is_expired_date
            from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

            if is_markdown_memory_active(data_dir):
                if status is not None and status.strip().lower() not in ("", "active"):
                    return view({"items": [], "storage": "markdown-first"}, role)
                ms = MarkdownMemoryStore(memory_root_dir(data_dir))
                resolved_proj = store.project_resolver.resolve_scope(project) if project else None
                cards = ms.list_cards(project=resolved_proj, kind="decision")
                items: list[dict[str, Any]] = []
                with store._tx(False) as conn:
                    for c in cards:
                        if c.status != "active" or _is_expired_date(c.expires_at):
                            continue
                        if role == "agent" and (
                            c.privacy_tier == "local_only"
                            or (c.evidence_ids and has_private_evidence(conn, c.evidence_ids))
                        ):
                            continue
                        d = c.to_dict()
                        d["topic"] = c.title
                        d["statement"] = c.body or c.summary
                        d["storage"] = "markdown-first"
                        d.setdefault("privacy_tier", "shareable")
                        items.append(d)
                return view({"items": items[: max(1, limit)], "storage": "markdown-first"}, role)

            return view(
                {
                    "items": store.list_decisions(
                        project=project, status=status, limit=limit, agent=(role == "agent")
                    )
                },
                role,
            )

        return context_read(role, _read_decisions)

    @app.post("/api/v2/decisions/{decision_id}/correct")
    def correct_decision(
        decision_id: str,
        body: DecisionCorrectBody,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        guard_agent_write(role)
        result = store.correct_decision(
            decision_id,
            statement=body.statement,
            evidence_ids=body.evidence_ids,
            authority=body.authority,
            author=role,
            allow_local_only=(role == "owner"),
        )
        return paused_result() if role == "agent" and paused(data_dir) else view(result, role)

    # ---------------- Memories ----------------
    @app.get("/api/v2/memories")
    def list_memories(
        q: str = Query(default="", max_length=2000),
        project: str | None = None,
        kind: str | None = None,
        limit: int = Query(default=50, ge=1, le=500),
        offset: int = Query(default=0, ge=0, le=100_000),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        def _read_memories() -> dict[str, Any]:
            from .md_memory import MarkdownMemoryStore, _is_expired_date
            from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

            if is_markdown_memory_active(data_dir):
                ms = MarkdownMemoryStore(memory_root_dir(data_dir))
                resolved_proj = store.project_resolver.resolve_scope(project) if project else None
                q_str = (q or "").strip()
                if q_str:
                    cards = [
                        h.card
                        for h in ms.search(
                            q_str,
                            project=resolved_proj,
                            limit=max(1, min(offset + limit + 20, 200)),
                            include_archived=False,
                        )
                    ]
                else:
                    cards = ms.list_cards(project=resolved_proj, kind=kind)
                if kind:
                    cards = [c for c in cards if c.kind == kind]
                items: list[dict[str, Any]] = []
                with store._tx(False) as conn:
                    for c in cards:
                        if c.status != "active" or _is_expired_date(c.expires_at):
                            continue
                        if role == "agent" and c.evidence_ids and has_private_evidence(conn, c.evidence_ids):
                            continue
                        d = c.to_dict()
                        d["storage"] = "markdown-first"
                        d.setdefault("privacy_tier", "shareable")
                        items.append(d)
                paged = items[max(0, offset) : max(0, offset) + max(1, limit)]
                return view({"items": paged, "storage": "markdown-first"}, role)

            return view(
                {
                    "items": store.list_memories(
                        q=q, project=project, kind=kind, limit=limit, offset=offset, agent=(role == "agent")
                    )
                },
                role,
            )

        return context_read(role, _read_memories)

    @app.post("/api/v2/memories", status_code=201)
    def create_memory(
        body: MemoryCurationIn,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        guard_agent_write(role)
        from .md_memory_bridge import is_markdown_memory_active, remember_to_markdown

        if is_markdown_memory_active(data_dir):
            saved = remember_to_markdown(
                store,
                title=body.title,
                body=body.body,
                kind=body.kind,
                project=body.project,
                tags=body.tags,
                evidence_ids=body.evidence_ids,
                author=role,
            )
            return paused_result() if role == "agent" and paused(data_dir) else view(saved, role)
        saved_sql = store.save_manual_memory(body, author=role, allow_local_only=(role == "owner"))
        return paused_result() if role == "agent" and paused(data_dir) else view(saved_sql, role)

    # ---------------- Unified Hybrid Search & Related ----------------
    @app.get("/api/v2/search")
    def search(
        q: str = Query(default="", max_length=2000),
        source: Annotated[list[str] | None, Query()] = None,
        project: str | None = None,
        since_ms: int | None = None,
        until_ms: int | None = None,
        limit: int = Query(default=15, ge=1, le=200),
        max_tokens: int = Query(default=3000, ge=100, le=32_000),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        return context_read(
            role,
            lambda: view(
                store.search_context(
                    q,
                    sources=source,
                    project=project,
                    since_ms=since_ms,
                    until_ms=until_ms,
                    limit=limit,
                    agent=(role == "agent"),
                    max_tokens=max_tokens,
                ),
                role,
            ),
        )

    @app.get("/api/v2/related")
    def get_related(
        id: str | None = None,
        url: str | None = None,
        text: str | None = Query(default=None, max_length=4000),
        limit: int = Query(default=15, ge=1, le=200),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        return context_read(
            role,
            lambda: view(
                store.related(item_id=id, url=url, text=text, limit=limit, agent=(role == "agent")),
                role,
            ),
        )

    @app.get("/api/v2/context-pack")
    def context_pack(
        request: Request,
        q: str | None = Query(default=None, max_length=2000),
        project: str | None = None,
        minutes: int = Query(default=240, ge=1, le=43_200),
        max_tokens: int = Query(default=2500, ge=100, le=32_000),
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        def _read_pack() -> dict[str, Any]:
            from .md_memory_bridge import is_markdown_memory_active, recall_markdown_memory

            base = str(request.base_url).rstrip("/")
            pack = store.get_context_pack(
                query=q,
                project=project,
                minutes=minutes,
                max_tokens=max_tokens,
                agent=(role == "agent"),
                workbench_base_url=base,
            )
            if is_markdown_memory_active(data_dir) and not pack.get("vault_catalog_only"):
                resolved_proj = store.project_resolver.resolve_scope(project) if project else None
                md_pack = recall_markdown_memory(
                    data_dir,
                    query=(q or "").strip() or None,
                    project=resolved_proj,
                    limit=8,
                    max_tokens=max_tokens,
                )
                md_cards = list(md_pack.get("cards") or [])
                if role == "agent" and md_cards:
                    with store._tx(False) as conn:
                        md_cards = [
                            c
                            for c in md_cards
                            if not (c.get("evidence_ids") and has_private_evidence(conn, c["evidence_ids"]))
                        ]
                md_pack["cards"] = md_cards
                pack["markdown_memory"] = md_pack
                md_decisions = [c for c in md_cards if c.get("kind") == "decision"]
                md_memories = [c for c in md_cards if c.get("kind") != "decision"]
                pack["memories"] = md_memories
                pack["active_decisions"] = md_decisions
                for legacy_md_key in ("rendered_markdown", "stable_prefix_markdown", "dynamic_tail_markdown"):
                    pack.pop(legacy_md_key, None)
            return view(pack, role)

        return context_read(role, _read_pack)

    # ---------------- Agent-as-Curator Endpoints ----------------
    @app.get("/api/v2/curation/rules")
    def curation_rules(role: str = Depends(resolve_role)) -> dict[str, Any]:
        def _read_rules() -> dict[str, Any]:
            rules = dict(load_curation_rules(store.data_dir))
            if role == "agent":
                rules.pop("source_path", None)
            return view(
                {
                    **rules,
                    "prompts": {
                        "antigravity": build_curator_prompt(curator_agent="antigravity"),
                        "codex": build_curator_prompt(curator_agent="codex"),
                        "workbuddy": build_curator_prompt(curator_agent="workbuddy"),
                    },
                },
                role,
            )

        return context_read(role, _read_rules)

    @app.get("/api/v2/curation/queue")
    def curation_queue(
        limit: int = Query(default=5, ge=1, le=100),
        project: str | None = None,
        source: str | None = None,
        include_local_only: bool = False,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        allow_local = include_local_only and role == "owner"
        return context_read(
            role,
            lambda: view(
                store.get_curation_queue(
                    limit=limit, project=project, source=source, include_local_only=allow_local
                ),
                role,
            ),
        )

    @app.post("/api/v2/curation/commit")
    def curation_commit(
        batch: CurationBatchIn,
        role: str = Depends(resolve_role),
    ) -> dict[str, Any]:
        guard_agent_write(role)
        committed = store.commit_curation_batch(batch, allow_local_only=(role == "owner"))
        return paused_result() if role == "agent" and paused(data_dir) else view(committed, role)

    # ---------------- Markdown Artifacts ----------------
    @app.get("/api/v2/markdown")
    def list_markdown(_: str = Depends(require_owner)) -> dict[str, Any]:
        from .md_memory import MarkdownMemoryStore
        from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

        if is_markdown_memory_active(data_dir):
            ms = MarkdownMemoryStore(memory_root_dir(data_dir))
            files: list[dict[str, Any]] = []
            for p in sorted(ms.root.rglob("*.md")):
                if p.is_symlink() or not p.is_file():
                    continue
                rel = p.relative_to(ms.root).as_posix()
                st = p.stat()
                files.append({"path": rel, "size": st.st_size, "mtime_ms": int(st.st_mtime * 1000)})
            return {"root": str(ms.root), "storage": "markdown-first", "items": files}
        return {"root": str(store.markdown.root), "items": store.markdown.list_files()}

    @app.get("/api/v2/markdown/file")
    def read_markdown(path: str, _: str = Depends(require_owner)) -> PlainTextResponse:
        from .md_memory import MarkdownMemoryStore
        from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

        rel = (path or "").strip().lstrip("/")
        if (
            not rel
            or ".." in Path(rel).parts
            or Path(rel).is_absolute()
            or not rel.lower().endswith(".md")
        ):
            raise HTTPException(status_code=400, detail="Invalid markdown path")

        if is_markdown_memory_active(data_dir):
            ms = MarkdownMemoryStore(memory_root_dir(data_dir))
            root_resolved = ms.root.resolve()
            target = ms.root / rel
            cur_part = ms.root
            for part in Path(rel).parts:
                cur_part = cur_part / part
                if cur_part.is_symlink():
                    raise HTTPException(status_code=400, detail="Invalid markdown path")
            try:
                target_resolved = target.resolve()
                target_resolved.relative_to(root_resolved)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid markdown path") from None
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(target_resolved, flags)
            except FileNotFoundError:
                raise HTTPException(status_code=404, detail=f"Markdown file not found: {rel}") from None
            except OSError:
                raise HTTPException(status_code=400, detail="Invalid markdown path") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise HTTPException(status_code=404, detail=f"Markdown file not found: {rel}")
                if st.st_size > _MAX_MARKDOWN_FILE_BYTES:
                    raise HTTPException(status_code=413, detail="Markdown file exceeds maximum allowed size")
                with os.fdopen(fd, "rb") as fh:
                    fd = -1
                    raw_bytes = fh.read(_MAX_MARKDOWN_FILE_BYTES + 1)
                if len(raw_bytes) > _MAX_MARKDOWN_FILE_BYTES:
                    raise HTTPException(status_code=413, detail="Markdown file exceeds maximum allowed size")
            finally:
                if fd >= 0:
                    os.close(fd)
            try:
                content = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                raise HTTPException(status_code=400, detail="Invalid UTF-8 markdown file") from None
            return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")
        try:
            content = store.markdown.read_file(rel)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        if len(content.encode("utf-8")) > _MAX_MARKDOWN_FILE_BYTES:
            raise HTTPException(status_code=413, detail="Markdown file exceeds maximum allowed size")
        return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")

    # ---------------- Privacy Rules & Collectors ----------------
    @app.get("/api/v2/privacy/rules")
    def list_rules(_: str = Depends(require_owner)) -> dict[str, Any]:
        return {"items": store.list_privacy_rules()}

    @app.post("/api/v2/privacy/rules")
    def save_rule(rule: PrivacyRuleIn, _: str = Depends(require_owner)) -> dict[str, Any]:
        return store.upsert_privacy_rule(rule)

    @app.delete("/api/v2/privacy/rules/{rule_id}")
    def delete_rule(rule_id: str, _: str = Depends(require_owner)) -> dict[str, Any]:
        return store.delete_privacy_rule(rule_id)

    @app.get("/api/v2/collectors/status")
    def collectors_status(_: str = Depends(require_owner)) -> dict[str, Any]:
        return {"items": store.list_collector_statuses()}

    @app.get("/api/v2/collectors/checkpoints")
    def collectors_checkpoints(
        collector: str | None = None,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        return {"items": store.list_collector_checkpoints(collector)}

    @app.post("/api/v2/collectors/status")
    def update_collector(
        body: CollectorStatusIn, _: str = Depends(require_owner)
    ) -> dict[str, Any]:
        return store.update_collector_status(body)

    @app.post("/api/v2/maintenance/sync-memory")
    def sync_memory_layer(_: str = Depends(require_owner)) -> dict[str, Any]:
        return {"written": store.sync_markdown_memory_layer()}

    @app.post("/api/v2/demo/seed")
    def demo_seed(_: str = Depends(require_owner)) -> dict[str, Any]:
        return seed_demo_data(store)

    @app.post("/api/v2/maintenance/rebuild")
    def rebuild(_: str = Depends(require_owner)) -> dict[str, Any]:
        return store.rebuild_from_l0()

    # ---------------- Periodic Main Feed Memory Diffs (Opt-out + One-line Annotate) ----------------
    @app.get("/api/v1/feed/memory-diffs")
    def feed_memory_diffs(
        limit_batches: int = Query(default=10, ge=1, le=30),
        include_reverted: bool = Query(default=False),
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        return store.list_dream_diffs(
            limit_batches=limit_batches,
            include_reverted=include_reverted,
        )

    @app.post("/api/v1/feed/memory-diffs/{diff_id}/annotate")
    def feed_memory_diff_annotate(
        diff_id: str,
        body: FeedDiffAnnotateBody,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        try:
            diff = store.annotate_dream_diff(diff_id, body.annotation)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        return {"ok": True, "diff": diff}

    @app.post("/api/v1/feed/memory-diffs/{diff_id}/revert")
    def feed_memory_diff_revert(
        diff_id: str,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        try:
            return store.revert_dream_diff(diff_id)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None

    # ---------------- Scheduled AutoDream Control API (REC-122) ----------------
    @app.get("/api/v1/dream/config")
    def dream_get_config(_: str = Depends(require_owner)) -> dict[str, Any]:
        cfg = load_dream_config(store.data_dir)
        skill = load_curator_skill(store.data_dir)
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        return {
            "config": cfg,
            "runners": detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky),
            "curator_skill": {
                "name": skill["name"],
                "version": skill["version"],
                "source_path": skill["source_path"],
                "is_user_override": skill["is_user_override"],
                "default_goal": skill["default_goal"],
                "model_policy": skill["model_policy"],
            },
            "scheduler": {
                "enabled": bool(cfg.get("enabled", True)),
                "schedule_label": f"{int(cfg.get('schedule_hour', 23)):02d}:{int(cfg.get('schedule_minute', 30)):02d}",
                "next_scheduled_run_ms": compute_next_scheduled_run_ms(cfg),
                "privacy_paused": is_capture_privacy_paused(store.data_dir),
            },
            "latest_run": store.get_latest_dream_run(),
            "latest_succeeded_run": latest_ok,
        }

    @app.get("/api/v1/dream/skill")
    def dream_get_skill(_: str = Depends(require_owner)) -> dict[str, Any]:
        return {"ok": True, "skill": load_curator_skill(store.data_dir)}

    @app.post("/api/v1/dream/skill")
    def dream_save_skill(
        body: DreamSkillSaveBody,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        try:
            skill = save_curator_skill(store.data_dir, body.markdown)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {"ok": True, "skill": skill}

    @app.post("/api/v1/dream/skill/reset")
    def dream_reset_skill(_: str = Depends(require_owner)) -> dict[str, Any]:
        return {"ok": True, "skill": reset_curator_skill(store.data_dir)}

    @app.post("/api/v1/dream/config")
    def dream_update_config(
        body: DreamConfigBody,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        cfg = save_dream_config(store.data_dir, body.model_dump(exclude_none=True))
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        return {
            "ok": True,
            "config": cfg,
            "runners": detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky),
            "next_scheduled_run_ms": compute_next_scheduled_run_ms(cfg),
        }

    @app.get("/api/v1/dream/runners")
    def dream_get_runners(_: str = Depends(require_owner)) -> dict[str, Any]:
        cfg = load_dream_config(store.data_dir)
        latest_ok = store.get_latest_dream_run(status="succeeded")
        sticky = str(latest_ok.get("runner_kind") or "") if latest_ok else None
        return detect_dream_runners(store.data_dir, config=cfg, preferred_sticky_runner=sticky)

    @app.get("/api/v1/dream/runs")
    def dream_get_runs(
        limit: int = Query(default=15, ge=1, le=50),
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        return {"runs": store.list_dream_runs(limit=limit)}

    @app.post("/api/v1/dream/run-now")
    def dream_post_run_now(
        body: DreamRunBody | None = None,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        req = body or DreamRunBody()
        return run_daily_dream(
            store,
            trigger="manual",
            if_due=False,
            force=req.force,
            dry_run=req.dry_run,
            target_date=req.date,
            runner_override=req.runner,
            goal=req.goal,
            max_stale_retries=1,
        )

    @app.get("/api/v1/dream/lifecycle")
    def dream_get_lifecycle(
        expiring_days: int = Query(default=7, ge=1, le=90),
        recent_days: int = Query(default=30, ge=1, le=365),
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        return store.get_memory_lifecycle_summary(
            expiring_within_days=expiring_days,
            recent_days=recent_days,
            agent=True,
        )

    @app.post("/api/v1/dream/lifecycle/sweep")
    def dream_post_lifecycle_sweep(
        body: DreamLifecycleSweepBody | None = None,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        req = body or DreamLifecycleSweepBody()
        return store.sweep_memory_lifecycle(
            dry_run=req.dry_run,
            record_diffs=not req.dry_run,
            include_local_only=False,
            auto_promote_procedural=req.auto_promote_procedural,
            max_unused_days=req.max_unused_days,
            actor="hub:lifecycle",
        )

    @app.post("/api/v1/dream/lifecycle/extend")
    def dream_post_lifecycle_extend(
        body: DreamLifecycleExtendBody,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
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
        return {**res, "lifecycle": store.get_memory_lifecycle_summary(agent=True)}

    @app.post("/api/v1/dream/lifecycle/promote")
    def dream_post_lifecycle_promote(
        body: DreamLifecyclePromoteBody,
        _: str = Depends(require_owner),
    ) -> dict[str, Any]:
        try:
            res = store.promote_procedural_memory(
                body.memory_id,
                promote=body.promote,
                dry_run=body.dry_run,
                actor="owner",
            )
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        return {**res, "lifecycle": store.get_memory_lifecycle_summary(agent=True)}

    # ---------------- Retired Legacy Static Workbench ----------------
    @app.get("/{full_path:path}")
    def serve_workbench(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Unknown API endpoint")
        return JSONResponse(dict(_RETIRED_WEB_SPA_NOTICE))

    return app
