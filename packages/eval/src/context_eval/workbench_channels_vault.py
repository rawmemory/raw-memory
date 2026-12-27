"""FastAPI routers for Core Channels (Browser / Clipboard / Focus / MV3 v2 bus), Community Connector Plugins, Agent Connect, and Encrypted Vault Studio."""

from __future__ import annotations

import base64
import binascii
import contextlib
import ctypes
import errno
import hashlib
import hmac
import importlib.metadata
import inspect
import json
import os
import platform
import re
import secrets
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from context_collectors.ai_chat.collector import AIChatCollector
from context_collectors.audio.collector import AudioCollector, AudioPaths, discover_audio_paths
from context_collectors.audio.icloud import (
    default_audio_icloud_config_path,
    load_audio_icloud_config,
    recording_inventory,
    save_audio_icloud_config,
)
from context_collectors.browser import (
    BrowserHistoryCollector,
    default_browser_config_path,
    enrich_public_page_visit,
    load_browser_config,
    save_browser_config,
)
from context_collectors.chat import (
    ChatInboxCollector,
    default_chat_inbox_dir,
    load_chat_allowlist,
    parse_pasted_chat_text,
    save_chat_allowlist,
)
from context_collectors.clipcontext import ClipContextCollector
from context_collectors.registry import get_channel_spec_by_source, list_channel_specs
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_collectors.window import WindowFocusCollector
from context_hub import browser_context
from context_hub.agent_pause import paused as agent_paused
from context_hub.atomic_io import (
    atomic_write_json,
    read_json_dict_safe,
    read_regular_bytes_bounded,
)
from context_hub.browser_evidence import (
    browser_evidence,
    display_dwell,
    owner_browser_target,
    owner_visit_details,
)
from context_hub.browser_ingest import load_domain_policy, prepare_events, rule_domain
from context_hub.cli import is_agent_injection_paused
from context_hub.curation_safety import PROPOSAL_SQL
from context_hub.evidence_visibility import (
    blob_store_for_conn,
    has_private_evidence,
    has_raw_blob_col,
    raw_scope_sql,
    register_evidence_policy,
)
from context_hub.md_memory import ARCHIVE_DIR, MarkdownMemoryStore
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    Privacy,
    PrivacyRuleIn,
    Provenance,
    RawEventIn,
    classify_transcript_verification,
    new_ulid,
    now_ms,
)
from context_hub.privacy import (
    HARD_SECRET_PII_TAGS,
    detect_secrets,
    privacy_is_locked,
    sanitize_browser_source_id,
    sanitize_http_url,
)
from context_hub.store import HubStore, HubStoreError
from context_hub.tokenizer import index_tokens
from context_vault import (
    MAX_ATTACHMENT_BYTES,
    VaultApprovalBroker,
    VaultAuthError,
    VaultStore,
    default_vault_dir,
    discover_document_candidates,
    get_attachment_presets,
    import_discovered_candidates,
    render_preview_bytes,
)

from .agent_connect import (
    get_agents_connect_status,
    install_agent_mcp,
    preview_agent_context_pack,
    test_mcp_stdio_handshake,
    uninstall_agent_mcp,
)
from .app_update import check_app_update, dismiss_app_update
from .plugin_conformance import verify_plugin_conformance
from .plugin_manager import (
    BUILTIN_OFFICIAL_NAMESPACES,
    SYNC_ACTION_IDS,
    PluginManager,
    RegistryUpstreamError,
    is_builtin_module_enabled,
    is_daemon_only_plugin,
    is_plugin_privacy_paused,
    list_builtin_modules_state,
    resolve_effective_last_run,
    set_builtin_module_config,
)
from .telemetry import maybe_send_daily_telemetry, maybe_send_error_telemetry
from .workbench_decision_versions import restore_version
from .workbench_md_memory import (
    md_card_timestamp_ms,
    md_memory_dir_signature,
    mirror_to_markdown_store,
)
from .workbench_memory_atlas import (
    append_adjudication_record_safe,
    fetch_derived_artifact_counts,
    read_adjudication_records_safe,
)

_UPLOAD_ALLOWED_SUFFIXES = (".json", ".jsonl", ".csv", ".txt", ".md", ".html", ".htm", ".zip")
_MAX_REMOTE_MCP_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB hard cap on remote_mcp_{state,grants}.json
_MAX_DIAG_TAIL_BYTES = 256 * 1024  # 256 KiB bounded tail-seek cap for scrubbed diagnostics logs


def _assert_no_symlink_components_within(target_dir: Path, root_boundary: Path | None) -> None:
    """Reject symlinked intermediate directory components inside `root_boundary` without rejecting OS ancestor symlinks."""
    if root_boundary is None:
        return
    boundary = Path(root_boundary).expanduser()
    try:
        rel_dir = Path(target_dir).expanduser().relative_to(boundary)
    except ValueError:
        return
    cur = boundary
    for part in rel_dir.parts:
        cur = cur / part
        if cur.is_symlink():
            raise OSError(errno.ELOOP, f"Refusing symlinked directory: {cur}")


def _atomic_write_bytes_private(
    dest: Path,
    data: bytes,
    *,
    mode: int = 0o600,
    root_boundary: Path | None = None,
) -> None:
    """Atomically write bytes via unpredictable `0o600` sibling temp file + fsync + `os.replace`.

    Refuses symlinked parent directories (checked component-by-component within `root_boundary`),
    refuses pre-planted symlink/FIFO/directory targets at `dest` via `lstat`, and ensures the
    temp file is created `0o600` (`mkstemp` + `os.fchmod`) before any bytes hit disk.
    """
    target = Path(dest).expanduser()
    parent = target.parent

    if root_boundary is not None:
        boundary = Path(root_boundary).expanduser()
        try:
            rel_parent = parent.relative_to(boundary)
        except ValueError:
            rel_parent = None
        if rel_parent is not None:
            boundary.mkdir(parents=True, exist_ok=True)
            cur = boundary
            for part in rel_parent.parts:
                cur = cur / part
                if cur.is_symlink():
                    raise OSError(errno.ELOOP, f"Refusing symlinked directory: {cur}")
                with contextlib.suppress(FileExistsError):
                    os.mkdir(cur, 0o700)
                if cur.is_symlink() or not cur.is_dir():
                    raise OSError(
                        errno.ELOOP if cur.is_symlink() else errno.ENOTDIR,
                        f"Unsafe directory: {cur}",
                    )
                if hasattr(os, "O_DIRECTORY") and hasattr(os, "fchmod"):
                    dir_flags = (
                        os.O_RDONLY
                        | os.O_DIRECTORY
                        | getattr(os, "O_NOFOLLOW", 0)
                        | getattr(os, "O_CLOEXEC", 0)
                    )
                    dfd = os.open(cur, dir_flags)
                    try:
                        dst = os.fstat(dfd)
                        if stat.S_IMODE(dst.st_mode) != 0o700:
                            with contextlib.suppress(OSError):
                                os.fchmod(dfd, 0o700)
                    finally:
                        os.close(dfd)

    if parent.is_symlink():
        raise OSError(errno.ELOOP, f"Refusing symlinked directory: {parent}")
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if parent.is_symlink() or not parent.is_dir():
        raise OSError(
            errno.ELOOP if parent.is_symlink() else errno.ENOTDIR,
            f"Unsafe directory: {parent}",
        )

    def _reject_unsafe_target() -> None:
        try:
            st = target.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"Refusing symlink target: {target}")
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular target: {target}")

    _reject_unsafe_target()

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        if hasattr(os, "fchmod"):
            with contextlib.suppress(OSError):
                os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _reject_unsafe_target()
        if parent.is_symlink():
            raise OSError(errno.ELOOP, f"Refusing symlinked directory: {parent}")
        os.replace(tmp_path, target)
    except Exception:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _read_tail_lines_bounded(
    path: Path,
    *,
    max_lines: int,
    max_tail_bytes: int = _MAX_DIAG_TAIL_BYTES,
    root_boundary: Path | None = None,
) -> list[str] | None:
    """Safely tail-read a regular non-symlink log file (`O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, `S_ISREG`).

    Returns `None` when the file is absent (so callers may inspect fallbacks), `[]` if refused
    (symlink, FIFO/non-regular, unreadable) or empty, or up to the last `max_lines` decoded lines.
    """
    target = Path(path).expanduser()
    cap = max(1, int(max_tail_bytes))
    line_cap = max(1, int(max_lines))

    try:
        _assert_no_symlink_components_within(target.parent, root_boundary)
    except OSError:
        return []
    if target.parent.is_symlink():
        return []

    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    dir_fd = -1
    fd = -1
    try:
        if hasattr(os, "O_DIRECTORY") and os.open in getattr(os, "supports_dir_fd", set()):
            dir_flags = (
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            dir_fd = os.open(target.parent, dir_flags)
            fd = os.open(target.name, read_flags, dir_fd=dir_fd)
        else:
            fd = os.open(target, read_flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            truncated = False
            if st.st_size > cap:
                fh.seek(st.st_size - cap)
                truncated = True
            raw = fh.read(cap)
    except FileNotFoundError:
        return None
    except OSError:
        return []
    finally:
        if fd >= 0:
            os.close(fd)
        if dir_fd >= 0:
            os.close(dir_fd)

    if truncated:
        nl = raw.find(b"\n")
        raw = raw[nl + 1 :] if nl != -1 else b""
    return raw.decode("utf-8", errors="replace").splitlines()[-line_cap:]


class SyncChannelIn(BaseModel):
    collector: str
    since_days: float = 14.0
    all_ai_history: bool = False


class BuiltinModuleToggleIn(BaseModel):
    source: str = Field(..., min_length=1, max_length=100)
    enabled: bool | None = None
    privacy_tier: Literal["local_only", "redacted", "shareable"] | None = None


class BrowserConfigIn(BaseModel):
    revision: str | None = None
    blocked_domains: list[str] = Field(default_factory=list)
    local_only_domains: list[str] = Field(default_factory=list)
    disabled_browsers: list[str] = Field(default_factory=list)
    sync_bookmarks: bool = True
    sync_search_queries: bool = True
    min_dwell_ms: int = Field(default=5_000, ge=0, le=600_000)
    enrich_public_bodies: bool | None = None
    max_enrich_per_sync: int | None = Field(default=None, ge=1, le=50)


class BrowserEnrichIn(BaseModel):
    raw_id: str | None = None
    limit: int = Field(default=10, ge=1, le=20)


class ChatUploadIn(BaseModel):
    filename: str = Field(..., min_length=1, max_length=180)
    content: str | None = None
    content_b64: str | None = None


class ChatPasteIn(BaseModel):
    text: str = Field(..., min_length=1, max_length=2_000_000)
    session_name: str | None = Field(default=None, max_length=160)
    project: str | None = Field(default=None, max_length=120)
    allow_immediately: bool = False
    tier: str = "shareable"


class ChatConfigIn(BaseModel):
    self_names: list[str] = Field(default_factory=list)
    watch_dirs: list[str] = Field(default_factory=list)
    default_allowed_tier: str = "shareable"
    enable_clipboard_bridge: bool = False
    ambient_ocr_enabled: bool | None = None
    ocr_capture_all_local_only: bool | None = None
    ambient_notif_enabled: bool | None = None
    ambient_watch_titles: list[str] | None = None
    ambient_exclude_titles: list[str] | None = None
    notif_capture_all_local_only: bool | None = None
    capture_moments_enabled: bool | None = None
    capture_articles_enabled: bool | None = None
    articles_default_shareable: bool | None = None
    capture_favorites_enabled: bool | None = None
    capture_channels_enabled: bool | None = None
    capture_miniprogram_enabled: bool | None = None


class AIChatSessionPrivacyIn(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=200)
    tier: Literal["shareable", "local_only"]


class ChatAllowlistUpdateIn(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=256)
    allow: bool
    project: str | None = None
    clear_project: bool = False
    tier: Literal["shareable", "redacted", "local_only"] = "shareable"
    source: str | None = None


class ChatMergeIn(BaseModel):
    source_session_id: str = Field(..., min_length=1)
    target_session_id: str = Field(..., min_length=1)
    display_name: str | None = None
    source: str | None = None


class ChatBatchAllowIn(BaseModel):
    session_ids: list[str] = Field(..., min_length=1, max_length=250)
    allow: bool = True
    tier: Literal["shareable", "redacted", "local_only"] = "shareable"
    project: str | None = Field(default=None, max_length=160)
    source: str | None = None


class ChatDedupeIn(BaseModel):
    source: str | None = None
    session_id: str | None = None
    window_minutes: int = Field(default=60, ge=1, le=1440)
    dry_run: bool = False


class ChatDistillItemIn(BaseModel):
    target_type: Literal[
        "decision",
        "preference",
        "fact",
        "commitment",
        "workflow",
        "procedure",
        "person",
        "episode_note",
        "manual",
    ] = "fact"
    title: str = Field(..., min_length=1, max_length=240)
    body: str = Field(..., min_length=1, max_length=32000)
    evidence_ids: list[str] = Field(..., min_length=1, max_length=32)
    scope: Literal["global", "project", "ephemeral"] = "project"
    project: str | None = Field(default=None, max_length=160)
    privacy_tier: Literal["local_only", "redacted", "shareable"] = "shareable"
    promote_evidence: bool = False
    tags: list[str] = Field(default_factory=list)
    expires_in_days: int | None = Field(default=None, ge=0, le=3650)


class ChatDistillIn(BaseModel):
    items: list[ChatDistillItemIn] = Field(..., min_length=1, max_length=50)
    mark_episodes_curated: bool = True


class FeedPrivacyIn(BaseModel):
    target_id: str = Field(..., min_length=1, max_length=256)
    surface: Literal["moments", "articles", "favorites", "channels", "miniprogram"] = "moments"
    tier: Literal["local_only", "redacted", "shareable"] = "shareable"


class SourceEventPrivacyIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=256)
    tier: Literal["local_only", "redacted", "shareable"] = "shareable"


class ClipboardStarIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=256)
    saved: bool = True


class SourceEventPromoteIn(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=256)
    target_type: Literal[
        "decision",
        "preference",
        "fact",
        "commitment",
        "workflow",
        "procedure",
        "person",
        "episode_note",
        "manual",
    ] = "fact"
    title: str = Field(..., min_length=1, max_length=240)
    body: str = Field(..., min_length=1, max_length=32000)
    scope: Literal["global", "project", "ephemeral"] = "global"
    project: str | None = Field(default=None, max_length=160)
    privacy_tier: Literal["local_only", "redacted", "shareable"] = "shareable"
    promote_evidence: bool = False
    tags: list[str] = Field(default_factory=list)


class RevealPathIn(BaseModel):
    target: Literal["browser_ext", "audio_inbox", "audio_library", "audio_icloud", "plugins_dir", "memory"]


class VoiceUploadIn(BaseModel):
    filename: str = Field(..., min_length=1, max_length=180)
    content: str | None = None
    content_b64: str | None = None
    title: str | None = Field(default=None, max_length=200)
    project: str | None = Field(default=None, max_length=160)
    privacy_tier: Literal["local_only", "redacted", "shareable"] = "shareable"
    verified: bool = True


class VoiceVerifyIn(BaseModel):
    verified: bool = True
    verified_text: str | None = Field(default=None, max_length=200_000)


class VoiceICloudPolicyIn(BaseModel):
    auto_download_recent: bool | None = None
    recent_window_days: int | None = Field(default=None, ge=1, le=30)
    max_downloads_per_sync: int | None = Field(default=None, ge=0, le=100)
    max_download_bytes_per_sync: int | None = Field(default=None, ge=0, le=2 * 1024 * 1024 * 1024)
    auto_evict_after_ingest: bool | None = None
    keep_local_days: int | None = Field(default=None, ge=0, le=365)


class VoiceICloudBackfillIn(BaseModel):
    action: Literal["start_recent", "start_historical_batch", "pause", "cancel"]
    batch_size: int | None = Field(default=None, ge=1, le=50)


class AgentClientActionIn(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=64)
    profile: str = "auto"
    install_rule: bool = False
    install_skills: bool = True
    install_hook: bool = False


class AgentTestIn(BaseModel):
    query: str = ""
    project: str | None = None
    include_pack: bool = True
    profile: str = "compact"


class FeedbackReceiptIn(BaseModel):
    id: str = Field(..., min_length=1, max_length=80)
    category: str = Field(default="bug", max_length=24)
    summary: str = Field(default="", max_length=500)
    github_issue_url: str = Field(default="", max_length=300)
    linear_issue_id: str = Field(default="", max_length=40)
    source: str = Field(default="in-app", max_length=32)


class AppUpdateDismissIn(BaseModel):
    version: str = Field(default="", max_length=64)


class PluginUploadIn(BaseModel):
    filename: str = Field(..., min_length=1, max_length=200)
    content_b64: str = Field(..., min_length=1, max_length=67_108_864)
    expected_sha256: str | None = Field(default=None, max_length=128)


class PluginUrlInstallIn(BaseModel):
    url: str = Field(..., min_length=1, max_length=1000)
    expected_sha256: str | None = Field(default=None, max_length=128)


class PluginEnableIn(BaseModel):
    enabled: bool


class PluginPrivacyIn(BaseModel):
    privacy_tier: Literal["shareable", "local_only", "redacted"]
    apply_existing: bool = True


class PluginConfigIn(BaseModel):
    config: dict[str, Any] = Field(default_factory=dict)


class PluginDirIn(BaseModel):
    dir_path: str = Field(..., min_length=1, max_length=1000)


class PluginPackIn(BaseModel):
    dir_path: str = Field(..., min_length=1, max_length=1000)
    out_dir: str | None = None


class PluginScaffoldIn(BaseModel):
    target_dir: str = Field(..., min_length=1, max_length=1000)
    plugin_id: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    source_namespace: str = Field(..., min_length=2, max_length=100)
    author: str = Field(default="Community Author", max_length=120)


class PluginRegistryIn(BaseModel):
    url: str = Field(..., min_length=1, max_length=1000)
    name: str = ""


def _canonical_session_key(raw: str) -> str:
    s = unicodedata.normalize("NFKC", str(raw or "")).strip()
    s = re.sub(r"\s*[（(]\d+[）)]$", "", s)
    return re.sub(r"\s+", "", s).lower()


_CHAT_DEDUP_PREFIX_RE = re.compile(r"^(?:\[(?:\d+条|有人@我|草稿)\]\s*)+")
_CHAT_DEDUP_TRAIL_RE = re.compile(r"(?:\.\.\.|…)+$")
_CHAT_WS_RE = re.compile(r"\s+")
_CHAT_NOISE_ONLY_RE = re.compile(
    r"^(?:\[?(?:图片|语音|视频|表情|动画表情|文件|链接|通话|位置|红包|转账|撤回了一条消息|拍了拍|收到|好的|好哒|嗯嗯|谢谢|感谢|辛苦了|哈哈+|ok|okay|thx|thanks|noted|roger)\]?[\s!！。.~～?？]*)+$",
    re.IGNORECASE,
)
_CHAT_SIGNAL_DECISION_RE = re.compile(
    r"(?:就定|最终方案|最终决定|拍板|确认用|同意按|先按这个|决定用|切换到|改为用|统一用|确定走|定下来|结论是|consensus|decided\s+to|let'?s\s+go\s+with|final\s+decision)",
    re.IGNORECASE,
)
_CHAT_SIGNAL_WORKFLOW_RE = re.compile(
    r"(?:以后统一|标准流程|操作步骤|上线前必须|工作流|规范是|每次都要|记住以后|\bSOP\b|\bchecklist\b|\bworkflow\b|\brunbook\b)",
    re.IGNORECASE,
)
_CHAT_SIGNAL_COMMITMENT_RE = re.compile(
    r"(?:(?:明天|后天|下周|本周|周[一二三四五六日天]|今晚|今天下午|今天上午|月底前?|\d{1,2}号|\d{1,2}点|DDL|截止).{0,24}(?:发|同步|评审|上线|确认|安排|拉会|交付|完成|搞定|推进|沟通|会议|发布|提交|demo|review|ship|deliver)|(?:记得|别忘了|排期|待办|\bTODO\b|action\s+item|follow\s+up|deadline|by\s+(?:Mon|Tue|Wed|Thu|Fri|Monday|Tuesday|Wednesday|Thursday|Friday)))",
    re.IGNORECASE,
)
_CHAT_SIGNAL_PREFERENCE_RE = re.compile(
    r"(?:我更喜欢|我偏好|不要用|别给我|习惯用|尽量用|不喜欢|以后别|风格要|\bprefer\b|don'?t\s+use)",
    re.IGNORECASE,
)
_CHAT_SIGNAL_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_CHAT_SIGNAL_FACT_RE = re.compile(
    r"(?:仓库|文档|链接|地址是|端口|接口|版本|方案|报价|预算|合同|架构|\bAPI\b|\bSDK\b|\bschema\b|\bendpoint\b)",
    re.IGNORECASE,
)
_CHAT_KIND_LABELS: dict[str, str] = {
    "decision": "决策",
    "preference": "偏好",
    "fact": "事实",
    "commitment": "承诺 / 待办",
    "workflow": "工作流",
    "procedure": "常驻原则",
    "person": "人物关系",
    "episode_note": "情景摘要",
    "manual": "手动笔记",
}


def _normalize_chat_body(text: str) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    s = _CHAT_DEDUP_PREFIX_RE.sub("", s)
    s = _CHAT_WS_RE.sub(" ", s).strip()
    s = _CHAT_DEDUP_TRAIL_RE.sub("", s).strip()
    return s.lower()


def _strip_actor_prefix(norm_text: str, actor_norm: str) -> str:
    if not actor_norm or len(actor_norm) < 1:
        return norm_text
    for sep in (": ", ":", "： ", "："):
        pref = f"{actor_norm}{sep}"
        if norm_text.startswith(pref) and len(norm_text) > len(pref) + 1:
            return norm_text[len(pref) :].strip()
    return norm_text


def _classify_chat_signal(clean_text: str) -> tuple[str, str, int] | None:
    txt = _CHAT_DEDUP_PREFIX_RE.sub("", str(clean_text or "").strip()).strip()
    if len(txt) < 10 or _CHAT_NOISE_ONLY_RE.match(txt):
        return None
    if _CHAT_SIGNAL_DECISION_RE.search(txt):
        return ("decision", "命中决策信号", 95)
    if _CHAT_SIGNAL_WORKFLOW_RE.search(txt):
        return ("workflow", "命中流程/规范信号", 88)
    if _CHAT_SIGNAL_COMMITMENT_RE.search(txt):
        return ("commitment", "命中时间/待办承诺信号", 84)
    if _CHAT_SIGNAL_PREFERENCE_RE.search(txt):
        return ("preference", "命中个人偏好/约束信号", 80)
    if _CHAT_SIGNAL_URL_RE.search(txt):
        return ("fact", "包含外部链接/参考资料", 78)
    if len(txt) >= 16 and _CHAT_SIGNAL_FACT_RE.search(txt):
        return ("fact", "包含关键事实/规格信息", 74)
    return None


def _make_candidate_title(clean_text: str, session_name: str, target_type: str) -> str:
    txt = _CHAT_DEDUP_PREFIX_RE.sub("", str(clean_text or "").strip())
    txt = _CHAT_WS_RE.sub(" ", txt).strip()
    first_clause = re.split(r"[。\n！？!?]", txt, maxsplit=1)[0].strip() or txt
    if len(first_clause) > 42:
        first_clause = first_clause[:41].rstrip() + "…"
    if session_name and len(session_name) <= 16 and session_name not in first_clause:
        prefix = f"{session_name} · "
        if len(prefix) + len(first_clause) <= 56:
            return f"{prefix}{first_clause}"
    return first_clause or f"{_CHAT_KIND_LABELS.get(target_type, '记忆')}记录"


class BatchIngestV2In(BaseModel):
    events: list[RawEventIn]


class RevokeSourceV2In(BaseModel):
    source: str = Field(..., min_length=1, max_length=100)
    connector: str = Field(..., min_length=1, max_length=256)
    source_id: str = Field(..., min_length=1, max_length=512)


_EXT_ORIGIN_PREFIXES = ("chrome-extension://", "moz-extension://")


def _sanitize_v2_url(raw_url: str) -> str:
    """Canonicalize HTTP(S) URLs and strip userinfo, fragments, tracking & sensitive auth params."""
    return sanitize_http_url(raw_url)


class VaultPassphraseIn(BaseModel):
    passphrase: str = Field(..., min_length=1, max_length=256)


class VaultOptionalPassphraseIn(BaseModel):
    passphrase: str | None = Field(default=None, max_length=256)


class VaultRecordIn(BaseModel):
    kind: str
    subject_id: str = "self"
    label: str = Field(default="", max_length=200)
    record_id: str | None = None
    project: str | None = None
    tags: list[str] = Field(default_factory=list)
    allowed_commands: list[str] = Field(default_factory=list)
    allowed_hosts: list[str] = Field(default_factory=list)
    default_tier: str | None = None
    field_tiers: dict[str, str] | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class VaultRecordAllowedHostsIn(BaseModel):
    allowed_hosts: list[str] = Field(default_factory=list)
    passphrase: str | None = None


class VaultCopyIn(BaseModel):
    record_id: str = Field(..., min_length=1, max_length=160)
    field: str | None = Field(default=None, max_length=120)
    ttl_seconds: float = Field(default=30.0, gt=0.0, le=3600.0)
    wait: bool = False
    passphrase: str | None = None


class VaultHttpProxyIn(BaseModel):
    method: str = Field(default="GET", max_length=16)
    url: str = Field(..., min_length=8, max_length=2000)
    headers: dict[str, str] = Field(default_factory=dict)
    body: str | None = None
    secret_bindings: dict[str, str] = Field(default_factory=dict)
    file_fields: dict[str, str] = Field(default_factory=dict)
    form_fields: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=20.0, ge=1.0, le=60.0)
    passphrase: str | None = None


class VaultAttachmentIn(BaseModel):
    filename: str = Field(..., min_length=1, max_length=180)
    mime_type: str = "application/octet-stream"
    content_b64: str = Field(..., min_length=1, max_length=28 * 1024 * 1024)
    slot: str = "custom"
    label: str = ""
    note: str = ""
    access_tier: str = "approval_required"


class VaultAttachmentPatchIn(BaseModel):
    slot: str | None = None
    label: str | None = None
    note: str | None = None
    filename: str | None = None
    access_tier: str | None = None


class VaultDiscoverDocsIn(BaseModel):
    query: str | None = Field(default=None, max_length=200)
    slot: str | None = Field(default=None, max_length=64)
    include_common_dirs: bool = False
    limit: int = Field(default=20, ge=1, le=50)


class VaultDiscoverDocsImportIn(BaseModel):
    candidate_token: str = Field(..., min_length=16, max_length=256)
    record_id: str | None = Field(default=None, max_length=160)
    create_record: bool = False
    subject_id: str = Field(default="self", max_length=160)
    slot: str | None = Field(default=None, max_length=64)
    label: str | None = Field(default=None, max_length=120)
    access_tier: Literal["approval_required", "blind_only"] = "approval_required"


class VaultFieldTierIn(BaseModel):
    field_key: str = Field(..., min_length=1, max_length=120)
    tier: Literal["agent_readable", "approval_required", "blind_only"]
    passphrase: str | None = None


class VaultRecordAutoBlindIn(BaseModel):
    enabled: bool
    passphrase: str | None = None


class VaultRecordAlwaysConfirmIn(BaseModel):
    enabled: bool
    passphrase: str | None = None


class VaultNaturalPrefIn(BaseModel):
    preference: Literal["always_confirm", "require_confirm", "direct_on_bound", "strict_touch_id"]
    record_id: str | None = Field(default=None, max_length=160)
    user_intent_quote: str = Field(..., min_length=2, max_length=400)
    agent_name: str = Field(default="agent", max_length=80)


class VaultExtensionPairStartIn(BaseModel):
    label: str = Field(default="Read for Agent", max_length=80)


class VaultExtensionPairApproveIn(BaseModel):
    pair_id: str = Field(..., min_length=8, max_length=120)
    approve: bool = True
    passphrase: str | None = None


class VaultExtensionPairClaimIn(BaseModel):
    pair_id: str = Field(..., min_length=8, max_length=120)


class VaultRequestCreateIn(BaseModel):
    mode: Literal["scoped_fields", "scoped_file", "blind_exec", "blind_grant", "blind_copy", "blind_http"] = "scoped_fields"
    agent_name: str = Field(default="agent", max_length=80)
    subject_id: str | None = Field(default=None, max_length=160)
    record_id: str | None = Field(default=None, max_length=160)
    fields: list[str] = Field(default_factory=list)
    attachment_ids: list[str] = Field(default_factory=list)
    slots: list[str] = Field(default_factory=list)
    delivery_mode: Literal["scoped_file", "blind_copy", "blind_http"] | None = None
    file_ttl_seconds: float | None = Field(default=None, gt=0.0, le=300.0)
    watermark: bool = False
    watermark_text: str | None = Field(default=None, max_length=120)
    file_fields: dict[str, str] = Field(default_factory=dict)
    form_fields: dict[str, str] = Field(default_factory=dict)
    purpose: str = Field(..., min_length=1, max_length=400)
    target_origin: str = Field(default="", max_length=260)
    env_bindings: dict[str, str] = Field(default_factory=dict)
    command: list[str] = Field(default_factory=list)
    copy_ttl_seconds: int = Field(default=30, ge=1, le=300)
    http_method: str = Field(default="GET", max_length=16)
    http_url: str = Field(default="", max_length=2000)
    http_headers: dict[str, str] = Field(default_factory=dict)
    http_body: str | None = None
    auto_dispatch: bool = True
    user_intent_quote: str = Field(default="", max_length=400)
    ttl_seconds: int = Field(default=300, ge=30, le=900)
    wait_seconds: int = Field(default=0, ge=0, le=120)


class VaultRequestDecideIn(BaseModel):
    approve: bool
    passphrase: str | None = None
    keep_unlocked: bool = False
    trust_origin: bool = False
    approved_fields: list[str] | None = None
    approved_attachment_ids: list[str] | None = None
    note: str = Field(default="", max_length=300)
    decider: str = Field(default="owner", max_length=80)


class VaultChatConfirmIn(BaseModel):
    user_confirmation_quote: str = Field(..., min_length=2, max_length=400)
    trust_origin: bool = False


class VaultBlindSettingsIn(BaseModel):
    blind_approval_mode: Literal["natural_language", "touch_id", "chat_confirm", "auto_trusted_hosts"] | None = None
    trusted_hosts: list[str] | None = None
    passphrase: str | None = None


class VaultBlindDelegateArmIn(BaseModel):
    passphrase: str | None = None
    unlock_ui: bool = False


class VaultLockIn(BaseModel):
    full_lock: bool = False


class VaultGrantRedeemIn(BaseModel):
    grant_token: str = Field(..., min_length=8, max_length=256)
    current_origin: str = Field(..., min_length=4, max_length=260)
    actor: str = Field(default="blind_executor", max_length=80)


class VaultGrantEnqueueIn(BaseModel):
    passphrase: str | None = None
    subject_id: str | None = Field(default="self", max_length=160)
    record_id: str | None = Field(default=None, max_length=160)
    fields: list[str] = Field(default_factory=list)
    target_origin: str = Field(..., min_length=4, max_length=260)
    actor: str = Field(default="cli_autofill", max_length=80)


class VaultGrantPullIn(BaseModel):
    current_origin: str = Field(..., min_length=4, max_length=260)
    actor: str = Field(default="mv3_blind_fill", max_length=80)


class VaultGrantReceiptIn(BaseModel):
    grant_id: str = Field(..., min_length=4, max_length=160)
    bound_origin: str = Field(..., min_length=4, max_length=260)
    filled_fields: list[str] = Field(default_factory=list)
    skipped_fields: list[str] = Field(default_factory=list)
    actor: str = Field(default="mv3_blind_fill", max_length=80)


class VaultGrantPeekIn(BaseModel):
    passphrase: str | None = None


class ActiveTabV2In(BaseModel):
    url: str = Field(..., min_length=4, max_length=2048)
    origin: str | None = Field(default=None, max_length=260)
    title: str = Field(default="", max_length=400)
    observed_at_ms: int | None = None
    tab_id: int | None = None


class VaultApiKeyProposeIn(BaseModel):
    secret: str = Field(..., min_length=1, max_length=4096)
    key_type: str | None = Field(default=None, max_length=64)
    source_url: str | None = Field(default=None, max_length=2048)
    source_app: str | None = Field(default=None, max_length=200)
    source_window_title: str | None = Field(default=None, max_length=400)
    copied_at_ms: int | None = None
    clipboard_item_id: str | None = Field(default=None, max_length=200)
    device_id: str | None = Field(default=None, max_length=160)
    concealed: bool = False
    vault_blind_copy: bool = False
    ttl_seconds: int | None = None
    correlation_window_ms: int | None = None
    alias: str = Field(default="", max_length=160)


class VaultApiKeyConfirmIn(BaseModel):
    action: Literal["create_new", "rotate"] = "create_new"
    target_record_id: str | None = Field(default=None, max_length=160)
    label: str | None = Field(default=None, max_length=200)
    service_name: str | None = Field(default=None, max_length=120)
    allowed_hosts: list[str] | None = Field(default=None, max_length=32)
    subject_id: str = Field(default="self", max_length=160)
    project: str | None = Field(default=None, max_length=160)
    tags: list[str] | None = Field(default=None, max_length=32)
    notes: str = Field(default="", max_length=400)
    passphrase: str | None = Field(default=None, max_length=256)


class VaultApiKeyConfigIn(BaseModel):
    correlation_window_ms: int = Field(..., ge=1000, le=3000)
    passphrase: str | None = Field(default=None, max_length=256)


class TimelineFeedbackIn(BaseModel):
    artifact_type: Literal["decision", "memory", "episode"]
    target_id: str = Field(..., min_length=1, max_length=256)
    verdict: Literal[
        "accurate",
        "over_extrapolated",
        "incomplete_citation",
        "wrong_supersession",
        "stale",
        "wrong_scope",
        "noise",
        "must_capture",
        "safe_to_skip",
        "annotated",
    ]
    note: str = Field(default="", max_length=2000)
    apply_action: bool = True


class TimelineAnnotateIn(BaseModel):
    artifact_type: Literal["decision", "memory"]
    target_id: str = Field(..., min_length=1, max_length=256)
    title: str | None = Field(default=None, max_length=240)
    body: str | None = Field(default=None, max_length=32000)
    kind: Literal[
        "preference",
        "fact",
        "commitment",
        "workflow",
        "procedure",
        "person",
        "episode_note",
        "manual",
    ] | None = None
    scope: Literal["global", "project", "ephemeral"] | None = None
    project: str | None = Field(default=None, max_length=160)
    privacy_tier: Literal["local_only", "redacted", "shareable"] | None = None
    expires_in_days: int | None = Field(default=None, ge=0, le=3650)
    tags: list[str] | None = None
    trust_level: Literal["user_direct", "curated_verified", "untrusted_external"] | None = None
    needs_review: bool | None = None
    note: str | None = Field(default=None, max_length=2000)
    expected_revision: int | None = Field(default=None, ge=1)
    append_note: bool = False


class TimelineRestoreIn(BaseModel):
    artifact_type: Literal["decision", "memory", "episode"]
    target_id: str = Field(..., min_length=1, max_length=256)
    diff_id: str | None = Field(default=None, max_length=256)


class TimelineCreateIn(BaseModel):
    target_type: Literal[
        "decision",
        "preference",
        "fact",
        "commitment",
        "workflow",
        "procedure",
        "person",
        "episode_note",
        "manual",
    ] = "fact"
    title: str = Field(..., min_length=1, max_length=240)
    body: str = Field(..., min_length=1, max_length=32000)
    scope: Literal["global", "project", "ephemeral"] = "global"
    project: str | None = Field(default=None, max_length=160)
    privacy_tier: Literal["local_only", "redacted", "shareable"] = "shareable"
    expires_in_days: int | None = Field(default=None, ge=0, le=3650)
    tags: list[str] = Field(default_factory=list)
    source_episode_id: str | None = None
    note: str = Field(default="", max_length=2000)


def _discover_extension_dist_path(root: Path | None = None) -> str | None:
    env_dist = os.environ.get("CONTEXT_BROWSER_EXT_DIST")
    if env_dist and Path(env_dist).expanduser().is_dir():
        return str(Path(env_dist).expanduser())
    if root is not None:
        staged = root / "extensions" / "browser" / "dist"
        if staged.is_dir():
            return str(staged)
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "extensions" / "browser" / "dist"
        if cand.is_dir():
            return str(cand)
    return None


def _inventory_by_source_for_sources(
    conn: sqlite3.Connection,
    sources: list[str],
) -> dict[str, dict[str, Any]]:
    """Targeted covering-index inventory aggregation for a bounded subset of sources (`idx_raw_active_source_time_privacy`)."""
    out: dict[str, dict[str, Any]] = {}
    if not sources:
        return out
    for idx in range(0, len(sources), 400):
        chunk = sources[idx : idx + 400]
        ph = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""SELECT source,
                       COUNT(*) AS total,
                       SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                       SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                       MAX(t_start) AS last_t_start
                FROM raw_events
                WHERE deleted = 0 AND source IN ({ph})
                GROUP BY source""",
            chunk,
        ).fetchall()
        for r in rows:
            out[str(r["source"])] = {
                "total": int(r["total"]),
                "shareable": int(r["shareable"] or 0),
                "local_only": int(r["local_only"] or 0),
                "last_t_start": int(r["last_t_start"] or 0),
            }
    return out


_INVENTORY_BY_SOURCE_LOCK = threading.Lock()
_INVENTORY_BY_SOURCE_CACHE: dict[str, dict[str, Any]] = {}
_INVENTORY_FULL_RECONCILE_TTL_SEC = 900.0
_INVENTORY_MAX_DELTA_ROWS = 2000
_INVENTORY_MAX_CHANGE_ROWS = 64

_RO_PROBE_POOL_LOCK = threading.Lock()
_RO_PROBE_POOL: OrderedDict[str, dict[str, Any]] = OrderedDict()
_RO_PROBE_POOL_MAX = 12


def _close_ro_probe_pool(db_path: Path | None = None) -> None:
    """Close pooled read-only PRAGMA data_version probe connections."""
    targets: list[dict[str, Any]] = []
    with _RO_PROBE_POOL_LOCK:
        if db_path is None:
            targets.extend(_RO_PROBE_POOL.values())
            _RO_PROBE_POOL.clear()
        else:
            key = str(db_path.resolve()) if db_path.exists() else str(db_path)
            slot = _RO_PROBE_POOL.pop(key, None)
            if slot is not None:
                targets.append(slot)
    for slot in targets:
        with slot["lock"]:
            conn = slot.get("conn")
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
                slot["conn"] = None
                slot["inode"] = None


def _get_or_create_ro_probe_slot(db_path: Path) -> tuple[str, tuple[int, int], dict[str, Any]] | None:
    try:
        st = db_path.stat()
        inode = (int(st.st_dev), int(st.st_ino))
        key = str(db_path.resolve())
    except OSError:
        return None
    evicted: list[dict[str, Any]] = []
    with _RO_PROBE_POOL_LOCK:
        slot = _RO_PROBE_POOL.get(key)
        if slot is None:
            slot = {"lock": threading.Lock(), "conn": None, "inode": None}
            _RO_PROBE_POOL[key] = slot
        else:
            _RO_PROBE_POOL.move_to_end(key)
        while len(_RO_PROBE_POOL) > _RO_PROBE_POOL_MAX:
            _, old_slot = _RO_PROBE_POOL.popitem(last=False)
            evicted.append(old_slot)
    for old_slot in evicted:
        with old_slot["lock"]:
            old_conn = old_slot.get("conn")
            if old_conn is not None:
                with contextlib.suppress(Exception):
                    old_conn.close()
                old_slot["conn"] = None
                old_slot["inode"] = None
    return key, inode, slot


def _ensure_ro_probe_conn_locked(
    slot: dict[str, Any],
    db_path: Path,
    inode: tuple[int, int],
) -> tuple[sqlite3.Connection | None, tuple[int, int, int] | None]:
    conn: sqlite3.Connection | None = slot.get("conn")
    if conn is None or slot.get("inode") != inode:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        try:
            conn = sqlite3.connect(
                f"file:{db_path}?mode=ro",
                uri=True,
                check_same_thread=False,
                isolation_level=None,
                timeout=2.0,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA busy_timeout = 2000")
            slot["conn"] = conn
            slot["inode"] = inode
        except sqlite3.Error:
            slot["conn"] = None
            slot["inode"] = None
            return None, None
    try:
        dv_row = conn.execute("PRAGMA data_version").fetchone()
        dv = int(dv_row[0]) if dv_row is not None else 0
        return conn, (inode[0], inode[1], dv)
    except sqlite3.Error:
        with contextlib.suppress(Exception):
            conn.close()
        slot["conn"] = None
        slot["inode"] = None
        return None, None


def _probe_db_data_version(db_path: Path) -> tuple[int, int, int] | None:
    """Return `(st_dev, st_ino, PRAGMA data_version)` in ~0.02ms via persistent RO probe handle."""
    info = _get_or_create_ro_probe_slot(db_path)
    if info is None:
        return None
    _, inode, slot = info
    with slot["lock"]:
        _, sig = _ensure_ro_probe_conn_locked(slot, db_path, inode)
        return sig


def _probe_context_changes_delta(
    conn: sqlite3.Connection,
    prev_seq: int | None,
    *,
    prev_max_rowid: int = 0,
    max_rows: int = _INVENTORY_MAX_CHANGE_ROWS,
) -> tuple[bool, int | None, set[str]]:
    """Inspect `context_changes` since `prev_seq` for cross-process UPDATE/DELETE mutations.

    Uses a covering-index `LEFT JOIN` on `raw_events(id)` so both `old_source IS NOT NULL`
    mutations AND `old_source IS NULL` mutations on existing rows (`r.rowid <= prev_max_rowid`,
    e.g. external `local_only -> shareable` promotions or `deleted=1 -> deleted=0` un-deletes)
    are detected immediately while pure new appends (`r.rowid > prev_max_rowid`) are skipped.
    Returns `(incremental_safe, current_max_seq, dirty_sources)`.
    """
    try:
        bounds = conn.execute(
            """SELECT COALESCE((SELECT MIN(seq) FROM context_changes), 0),
                      COALESCE((SELECT MAX(seq) FROM context_changes), 0)"""
        ).fetchone()
    except sqlite3.OperationalError:
        return False, None, set()
    if bounds is None:
        return False, None, set()
    cur_min = int(bounds[0] or 0)
    cur_max = int(bounds[1] or 0)
    if prev_seq is None:
        return False, cur_max, set()
    min_retained = (cur_min - 1) if cur_min > 0 else 0
    if int(prev_seq) < min_retained:
        return False, cur_max, set()
    if cur_max <= int(prev_seq):
        return True, cur_max, set()
    rows = conn.execute(
        """SELECT cc.old_source, cc.raw_id
           FROM context_changes cc
           LEFT JOIN raw_events r ON r.id = cc.raw_id
           WHERE cc.seq > ?
             AND (cc.old_source IS NOT NULL OR r.rowid IS NULL OR r.rowid <= ?)
           LIMIT ?""",
        (int(prev_seq), int(prev_max_rowid), max_rows + 1),
    ).fetchall()
    if len(rows) > max_rows:
        return False, cur_max, set()
    dirty_sources: set[str] = set()
    raw_ids: list[str] = []
    unknown_source_ids: set[str] = set()
    for r in rows:
        osrc = str(r[0] or "")
        rid = str(r[1] or "")
        if osrc:
            dirty_sources.add(osrc)
        elif rid:
            unknown_source_ids.add(rid)
        if rid:
            raw_ids.append(rid)
    found_by_id: dict[str, str] = {}
    if raw_ids:
        uniq = list(dict.fromkeys(raw_ids))
        for start in range(0, len(uniq), 400):
            chunk = uniq[start : start + 400]
            ph = ",".join("?" for _ in chunk)
            for sr in conn.execute(
                f"SELECT id, source FROM raw_events WHERE id IN ({ph})",
                chunk,
            ).fetchall():
                sval = str(sr[1] or "")
                if sval:
                    found_by_id[str(sr[0])] = sval
                    dirty_sources.add(sval)
    if any(uid not in found_by_id for uid in unknown_source_ids):
        return False, cur_max, set()
    return True, cur_max, dirty_sources


def _probe_local_only_deleted_count(conn: sqlite3.Connection) -> int | None:
    """Fast (~0.18ms live) covering-index count of soft-deleted local_only rows."""
    try:
        row = conn.execute(
            """SELECT COUNT(*)
               FROM raw_events INDEXED BY idx_raw_privacy_time
               WHERE privacy_tier = 'local_only' AND deleted = 1"""
        ).fetchone()
        return int(row[0] or 0) if row is not None else 0
    except sqlite3.OperationalError:
        return None


def _invalidate_global_inventory_cache(db_path: Path | None = None) -> None:
    with _INVENTORY_BY_SOURCE_LOCK:
        if db_path is None:
            _INVENTORY_BY_SOURCE_CACHE.clear()
            return
        key = str(db_path.resolve()) if db_path.exists() else str(db_path)
        _INVENTORY_BY_SOURCE_CACHE.pop(key, None)


def _inventory_by_source(
    db_path: Path,
    *,
    conn: sqlite3.Connection | None = None,
    force_full: bool = False,
) -> dict[str, dict[str, Any]]:
    """Return per-source event inventory with `PRAGMA data_version` + `rowid` delta caching.

    Pass `force_full=True` to execute a full covering-index reconciliation scan unconditionally.
    """
    out: dict[str, dict[str, Any]] = {}
    if conn is None and not db_path.is_file():
        return out

    cache_key = str(db_path.resolve()) if db_path.exists() else str(db_path)
    caller_in_tx = bool(conn is not None and conn.in_transaction)
    db_sig_before = _probe_db_data_version(db_path) if db_path.is_file() else None
    inode = db_sig_before[:2] if db_sig_before is not None else None

    if not force_full and not caller_in_tx and db_sig_before is not None:
        with _INVENTORY_BY_SOURCE_LOCK:
            cached = _INVENTORY_BY_SOURCE_CACHE.get(cache_key)
            if (
                cached is not None
                and cached.get("db_sig") == db_sig_before
                and isinstance(cached.get("data"), dict)
            ):
                return {k: dict(v) for k, v in cached["data"].items()}

    owned_conn = conn is None
    active_conn = conn
    if active_conn is None:
        active_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        active_conn.row_factory = sqlite3.Row
        active_conn.execute("PRAGMA query_only = ON")
        active_conn.execute("PRAGMA busy_timeout = 2000")
    try:
        now_mono = time.monotonic()
        with _INVENTORY_BY_SOURCE_LOCK:
            cached_snap = _INVENTORY_BY_SOURCE_CACHE.get(cache_key)

        max_row = active_conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
        cur_max_rowid = int(max_row[0] or 0) if max_row is not None else 0
        cur_lo_del = _probe_local_only_deleted_count(active_conn)
        prev_cc_seq = cached_snap.get("cc_seq") if cached_snap is not None else None
        prev_snap_max_rid = int(cached_snap.get("max_rowid") or 0) if cached_snap is not None else 0
        cc_ok, cur_cc_seq, cc_dirty = _probe_context_changes_delta(
            active_conn, prev_cc_seq, prev_max_rowid=prev_snap_max_rid
        )

        can_incremental = (
            not force_full
            and cached_snap is not None
            and inode is not None
            and cached_snap.get("inode") == inode
            and cur_lo_del is not None
            and cached_snap.get("local_only_del_cnt") == cur_lo_del
            and isinstance(cached_snap.get("data"), dict)
            and int(cached_snap.get("max_rowid") or 0) > 0
            and cur_max_rowid >= int(cached_snap["max_rowid"])
            and (cur_max_rowid - int(cached_snap["max_rowid"])) <= _INVENTORY_MAX_DELTA_ROWS
            and (now_mono - float(cached_snap.get("full_reconciled_at") or 0.0))
            < _INVENTORY_FULL_RECONCILE_TTL_SEC
            and cc_ok
        )

        if can_incremental and cached_snap is not None:
            out = {k: dict(v) for k, v in cached_snap["data"].items()}
            prev_max_rowid = int(cached_snap["max_rowid"])
            full_reconciled_at = float(cached_snap["full_reconciled_at"])
            if cur_max_rowid > prev_max_rowid:
                for r in active_conn.execute(
                    """SELECT source,
                              COUNT(*) AS total,
                              SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                              SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                              MAX(t_start) AS last_t_start
                       FROM raw_events NOT INDEXED
                       WHERE rowid > ? AND deleted = 0
                       GROUP BY source""",
                    (prev_max_rowid,),
                ).fetchall():
                    src = str(r["source"] or "")
                    if not src or src in cc_dirty:
                        continue
                    cur_entry = out.get(src)
                    if cur_entry is None:
                        out[src] = {
                            "total": int(r["total"] or 0),
                            "shareable": int(r["shareable"] or 0),
                            "local_only": int(r["local_only"] or 0),
                            "last_t_start": int(r["last_t_start"] or 0),
                        }
                    else:
                        cur_entry["total"] += int(r["total"] or 0)
                        cur_entry["shareable"] += int(r["shareable"] or 0)
                        cur_entry["local_only"] += int(r["local_only"] or 0)
                        cur_entry["last_t_start"] = max(
                            int(cur_entry["last_t_start"] or 0),
                            int(r["last_t_start"] or 0),
                        )
            if cc_dirty:
                refreshed = _inventory_by_source_for_sources(active_conn, sorted(cc_dirty))
                for src in cc_dirty:
                    if src in refreshed:
                        out[src] = refreshed[src]
                    else:
                        out.pop(src, None)
        else:
            rows = active_conn.execute(
                """SELECT source,
                          COUNT(*) AS total,
                          SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                          SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                          MAX(t_start) AS last_t_start
                   FROM raw_events WHERE deleted = 0
                   GROUP BY source"""
            ).fetchall()
            for r in rows:
                out[str(r["source"])] = {
                    "total": int(r["total"]),
                    "shareable": int(r["shareable"] or 0),
                    "local_only": int(r["local_only"] or 0),
                    "last_t_start": int(r["last_t_start"] or 0),
                }
            full_reconciled_at = now_mono

        if inode is not None:
            db_sig_after = _probe_db_data_version(db_path) if not caller_in_tx else None
            stamped_sig = (
                db_sig_after
                if (db_sig_before is not None and db_sig_after == db_sig_before and not caller_in_tx)
                else None
            )
            with _INVENTORY_BY_SOURCE_LOCK:
                _INVENTORY_BY_SOURCE_CACHE[cache_key] = {
                    "inode": inode,
                    "db_sig": stamped_sig,
                    "local_only_del_cnt": cur_lo_del,
                    "max_rowid": cur_max_rowid,
                    "cc_seq": cur_cc_seq,
                    "full_reconciled_at": full_reconciled_at,
                    "data": {k: dict(v) for k, v in out.items()},
                }
    finally:
        if owned_conn:
            active_conn.close()
    return out


_WH_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_WH_ASCII_WORD_RE = re.compile(r"[A-Za-z]")
_WH_DEBUG_KV_RE = re.compile(
    r"\b(?:created|existing|updated|skipped_errors|skipped_no_asr|asr_deferred|dedup_skipped|"
    r"silence_skipped|icloud_pending_download|icloud_audio_pending|icloud_audio_waiting|"
    r"icloud_historical_pending|icloud_downloads_requested|icloud_audio_evicted|"
    r"icloud_wait_state|icloud_unverified|audio_unverified)\s*=\s*[A-Za-z0-9_]+",
    re.IGNORECASE,
)
_WH_ICLOUD_KEY_PATTERNS = (
    re.compile(r"\bicloud_audio_waiting\s*=\s*(\d+)", re.IGNORECASE),
    re.compile(r"\bicloud_pending_download\s*=\s*(\d+)", re.IGNORECASE),
    re.compile(r"\bicloud_audio_pending\s*=\s*(\d+)", re.IGNORECASE),
)
_WH_NONZERO_SKIPPED_ERR_RE = re.compile(r"\bskipped_errors\s*=\s*[1-9]\d*", re.IGNORECASE)


def _summarize_voice_icloud(
    audio_doc: Any,
    *,
    policy: dict[str, Any] | None = None,
    backfill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate structured iCloud recording availability from `audio_doc.get('icloud_recordings')`."""
    doc = audio_doc if isinstance(audio_doc, dict) else {}
    ic_rows = [r for r in (doc.get("icloud_recordings") or []) if isinstance(r, dict)]
    pol = (
        policy
        if isinstance(policy, dict)
        else (doc.get("icloud_policy") if isinstance(doc.get("icloud_policy"), dict) else {})
    )
    has_icloud_dir = any(bool(r.get("available", True)) for r in ic_rows)
    day_folders = sum(int(r.get("day_folders") or 0) for r in ic_rows)
    metadata_local = sum(int(r.get("metadata_local") or 0) for r in ic_rows)
    metadata_pending = sum(int(r.get("metadata_pending_download") or 0) for r in ic_rows)
    audio_local = sum(int(r.get("audio_local") or 0) for r in ic_rows)
    audio_pending = sum(int(r.get("audio_pending_download") or 0) for r in ic_rows)
    audio_evicted_ingested = sum(int(r.get("audio_evicted_ingested") or 0) for r in ic_rows)

    has_window_breakdown = any(
        "recent_pending_download" in r or "historical_pending_download" in r for r in ic_rows
    )
    if has_window_breakdown:
        recent_pending = sum(int(r.get("recent_pending_download") or 0) for r in ic_rows)
        historical_pending = sum(int(r.get("historical_pending_download") or 0) for r in ic_rows)
        pending_count = max(
            recent_pending + historical_pending,
            metadata_pending,
            audio_pending,
        )
    else:
        pending_count = max(metadata_pending, audio_pending)
        recent_pending = pending_count
        historical_pending = 0

    return {
        "has_icloud_dir": has_icloud_dir,
        "day_folders": day_folders,
        "metadata_local": metadata_local,
        "metadata_pending_download": metadata_pending,
        "audio_local": audio_local,
        "audio_pending_download": audio_pending,
        "audio_evicted_ingested": audio_evicted_ingested,
        "recent_pending_download": recent_pending,
        "historical_pending_download": historical_pending,
        "pending_count": pending_count,
        "recent_window_days": int(pol.get("recent_window_days") or 7),
        "auto_download_recent": bool(pol.get("auto_download_recent", True)),
        "max_downloads_per_sync": int(pol.get("max_downloads_per_sync", 12)),
        "auto_evict_after_ingest": bool(pol.get("auto_evict_after_ingest", False)),
        "keep_local_days": int(pol.get("keep_local_days", 3)),
        "backfill": dict(backfill) if isinstance(backfill, dict) else None,
    }


def _is_pure_icloud_wait_status(status: str, watermark: str, message: str) -> bool:
    """Return True when collector status reflects pure iCloud waiting with zero real errors."""
    low_status = (status or "").strip().lower()
    if low_status in {"waiting_download", "icloud_waiting", "syncing"}:
        return True
    low_wm = (watermark or "").lower()
    if "icloud_wait_state=" in low_wm:
        return True
    low_msg = (message or "").lower()
    is_wait_msg = (
        "waiting for icloud" in low_msg
        or "icloud_pending_download=" in low_msg
        or "icloud_audio_waiting=" in low_msg
    )
    if not is_wait_msg:
        return False
    if _WH_NONZERO_SKIPPED_ERR_RE.search(low_msg):
        return False
    if any(
        k in low_msg
        for k in ("icloud_unverified", "audio_unverified", "traceback", "exception:", "failed")
    ):
        return False
    return low_status == "degraded"


_WH_PERM_WORD_RE = re.compile(r"\b(?:tcc|eperm|eacces)\b", re.IGNORECASE)
_WH_AUTH_WORD_RE = re.compile(r"\b401\b")
_WH_NET_WORD_RE = re.compile(r"\b(?:ssl|tls)\b", re.IGNORECASE)
_WH_ASR_ENGINE_RE = re.compile(r"(?:sensevoice|whisper|\basr\b)", re.IGNORECASE)
_WH_ASR_UNREADY_RE = re.compile(
    r"(?:missing|not installed|not ready|not found|unavailable|download)",
    re.IGNORECASE,
)


def _humanize_warehouse_alert(
    source: str,
    raw_label: str,
    raw_message: str,
    *,
    voice_icloud_pending: int = 0,
    voice_icloud: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Translate raw English collector/debug logs into concise, natural Chinese guidance (100% platform-neutral)."""
    msg = (raw_message or "").strip()
    low = msg.lower()
    lbl = (raw_label or "").strip() or "同步异常"

    ic = voice_icloud if isinstance(voice_icloud, dict) else {}
    structured_pending = int(ic.get("pending_count") or 0)
    eff_pending = max(int(voice_icloud_pending or 0), structured_pending)

    # 1. iCloud audio recordings waiting for local download
    if (
        "waiting for icloud" in low
        or "icloud metadata" in low
        or "icloud_pending_download" in low
        or "icloud_audio_pending" in low
        or "icloud_audio_waiting" in low
        or (source == "voice" and eff_pending > 0 and ("icloud" in low or not msg))
    ):
        is_audio_wait = "waiting for icloud audio" in low or "icloud_audio_waiting" in low
        if is_audio_wait:
            cnt = eff_pending
            for pat in _WH_ICLOUD_KEY_PATTERNS:
                m_cnt = pat.search(msg)
                if m_cnt:
                    with contextlib.suppress(ValueError):
                        parsed_cnt = int(m_cnt.group(1))
                        if parsed_cnt > 0:
                            cnt = parsed_cnt
                            break
            if cnt > 0:
                return "待下载", f"有 {cnt:,} 段待下载的 iCloud 录音音频，正在后台拉取或在访达下载后自动同步"
            return "待下载", "有待下载的 iCloud 录音音频，正在后台拉取或在访达下载后自动同步"

        if source == "voice" and structured_pending > 0:
            recent_cnt = int(ic.get("recent_pending_download") or 0)
            hist_cnt = int(ic.get("historical_pending_download") or 0)
            meta_cnt = int(ic.get("metadata_pending_download") or 0)
            if recent_cnt > 0 and hist_cnt > 0:
                return (
                    "待下载",
                    f"有 {structured_pending:,} 段待下载的 iCloud 录音（近期 {recent_cnt:,} 段自动同步中，另有 {hist_cnt:,} 段历史云端录音），可在弹窗管理或在访达下载",
                )
            if hist_cnt > 0 and recent_cnt == 0:
                return (
                    "待下载",
                    f"另有 {hist_cnt:,} 段历史 iCloud 录音仅保存在云端，可在弹窗分批回填或在访达下载",
                )
            if meta_cnt > 0:
                return (
                    "待下载",
                    f"有 {structured_pending:,} 份待下载的 iCloud 录音清单，打开访达下载后自动同步",
                )
            return (
                "待下载",
                f"有 {structured_pending:,} 段待下载的 iCloud 录音音频，正在后台拉取或在访达下载后自动同步",
            )

        cnt = eff_pending
        for pat in _WH_ICLOUD_KEY_PATTERNS:
            m_cnt = pat.search(msg)
            if m_cnt:
                with contextlib.suppress(ValueError):
                    parsed_cnt = int(m_cnt.group(1))
                    if parsed_cnt > 0:
                        cnt = parsed_cnt
                        break
        if cnt > 0:
            return "待下载", f"有 {cnt:,} 份待下载的 iCloud 录音清单，打开访达下载后自动同步"
        return "待下载", "有待下载的 iCloud 录音清单，打开访达下载后自动同步"

    # 1b. Clipboard producer app stopped / archive stale (prevent silent false-green outages)
    if source == "clipboard" and (
        "clip for agent is not running" in low
        or "producer_stopped" in low
        or "enable launch at login" in low
    ):
        return (
            "采集端未运行",
            "Clip for Agent 当前未运行，请启动 Clip for Agent.app 并开启「登录时启动」以恢复剪贴板持续采集",
        )

    # 2. System permissions (Accessibility / Full Disk Access / Calendar / Reminders / TCC)
    if "accessibility_trusted=false" in low:
        return (
            "缺少辅助功能权限",
            "近期窗口采集未获得辅助功能权限（无法读取窗口标题与文档路径），请在系统设置「隐私与安全性 → 辅助功能」中重新勾选 Raw Memory",
        )
    if "accessibility" in low:
        return "缺少系统权限", "需要开启系统辅助功能权限，前往授权后即可恢复同步"
    if ("calendar" in low or "eventkit" in low or "reminders" in low) and (
        "permission" in low or "denied" in low or "not authorized" in low or "access" in low
    ):
        return "缺少系统权限", "缺少系统日历与提醒权限，前往授权后即可自动同步"
    if (
        any(
            k in low
            for k in (
                "full disk",
                "operation not permitted",
                "permission denied",
                "not authorized",
            )
        )
        or _WH_PERM_WORD_RE.search(msg)
    ):
        return "缺少系统权限", "缺少系统读取权限，点击查看授权引导"

    # 3. Auth / Login / Token expiry
    if (
        any(
            k in low
            for k in (
                "auth_required",
                "unauthorized",
                "http 401",
                "status 401",
                "not logged in",
                "token expired",
                "invalid token",
                "gh auth",
                "login required",
                "credential",
            )
        )
        or _WH_AUTH_WORD_RE.search(msg)
    ):
        return "需登录授权", "连接授权已失效或未登录，点击重新授权"

    # 4. Timeout / SQLite busy / Network (checked BEFORE ASR/CLI so runtime errors with engine tags are classified accurately)
    if "timeout" in low or "timed out" in low:
        return "同步超时", "最近一次同步超时，点击重试或检查来源状态"
    if "database is locked" in low or ("sqlite" in low and "busy" in low):
        return "暂时繁忙", "本机数据短暂繁忙，稍后将自动重试同步"
    if (
        any(k in low for k in ("connection refused", "econnrefused", "name or service not known"))
        or _WH_NET_WORD_RE.search(msg)
    ):
        return "连接中断", "本地或网络连接中断，请检查服务状态后重试"

    # 5. Missing ASR engine / local CLI binary
    if source == "voice" and (
        "existing-transcripts-only" in low
        or "skipped_no_asr" in low
        or (_WH_ASR_ENGINE_RE.search(msg) and _WH_ASR_UNREADY_RE.search(msg))
    ):
        return "转写待配置", "离线语音转写组件尚未就绪，点击查看配置与下载"
    if any(k in low for k in ("cli_missing", "command not found", "no such file or directory", "not installed")):
        return "缺少本地工具", "缺少本地依赖工具或目录配置，点击前往检查"

    # 6. Raw debug counters / stack traces / mostly-English diagnostic strings -> calm Chinese guidance
    if not msg:
        return lbl, "最近一次同步未完成，点击查看配置与排查引导"
    cjk_cnt = len(_WH_CJK_RE.findall(msg))
    ascii_cnt = len(_WH_ASCII_WORD_RE.findall(msg))
    has_debug_noise = bool(
        _WH_DEBUG_KV_RE.search(msg)
        or "traceback" in low
        or "exception:" in low
        or re.search(r"\b(?:error|failed|errno)\b", low)
    )
    if has_debug_noise or (cjk_cnt < 3 and ascii_cnt >= 8):
        return lbl, "最近一次同步出现异常，点击查看配置与排查引导"

    return lbl, msg


def _probe_window_accessibility_health(
    conn: sqlite3.Connection,
    *,
    now_ms: int | None = None,
    window_lookback_ms: int = 7 * 86_400_000,
    sample_limit: int = 10,
) -> dict[str, Any]:
    """Inspect latest recent `window` events for sustained `context.accessibility_trusted == false`.

    Strictly O(1) indexed lookup (`ORDER BY t_start DESC LIMIT 10`). Returns:
      - `trusted`: True / False / None (None when no recent event explicitly reported the flag)
      - `needs_accessibility`: True when the newest explicit `window` events report `accessibility_trusted: false`
      - `untrusted_streak`: consecutive newest explicit events with `accessibility_trusted == false`
      - `checked_events`: count of recent window events inspected that carried `accessibility_trusted`
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cutoff = now - max(60_000, int(window_lookback_ms))
    out: dict[str, Any] = {
        "trusted": None,
        "needs_accessibility": False,
        "untrusted_streak": 0,
        "checked_events": 0,
    }
    try:
        rows = conn.execute(
            """SELECT json_extract(event_json, '$.context.accessibility_trusted') AS ax_trusted
               FROM raw_events
               WHERE deleted = 0
                 AND source = 'window'
                 AND t_start >= ?
               ORDER BY t_start DESC
               LIMIT ?""",
            (cutoff, max(1, int(sample_limit))),
        ).fetchall()
    except sqlite3.Error:
        return out

    explicit: list[bool] = []
    for r in rows:
        raw_val = r["ax_trusted"] if isinstance(r, sqlite3.Row) else r[0]
        if raw_val is None:
            continue
        if isinstance(raw_val, bool):
            explicit.append(raw_val)
        elif isinstance(raw_val, (int, float)):
            explicit.append(bool(int(raw_val)))
        elif isinstance(raw_val, str) and raw_val.strip().lower() in {"true", "false", "1", "0"}:
            explicit.append(raw_val.strip().lower() in {"true", "1"})

    if not explicit:
        return out
    out["checked_events"] = len(explicit)
    out["trusted"] = explicit[0]
    if explicit[0] is False:
        streak = 0
        for val in explicit:
            if val is False:
                streak += 1
            else:
                break
        out["untrusted_streak"] = streak
        out["needs_accessibility"] = True
    return out


def _local_day_bounds_ms(day: Any, tz: Any) -> tuple[int, int]:
    start_dt = datetime(day.year, day.month, day.day, tzinfo=tz)
    next_day = day + timedelta(days=1)
    end_dt = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz)
    return int(start_dt.timestamp() * 1000), int(end_dt.timestamp() * 1000)


def _count_active_markdown_cards(data_dir: Path | None) -> int | None:
    """Return active non-expired Markdown card count when Markdown-First memory is active."""
    if data_dir is None or not is_markdown_memory_active(data_dir):
        return None
    with contextlib.suppress(ValueError, OSError):
        ms = MarkdownMemoryStore(memory_root_dir(data_dir))
        return len(ms.list_cards(include_archived=False, include_expired=False))
    return None


def _warehouse_voice_allowed_sql(conn: sqlite3.Connection) -> str:
    """Return the canonical `rm_voice_allowed(...)` SQL expression matching `HubStore`."""
    if has_raw_blob_col(conn):
        return "rm_voice_allowed(event_json, body_text, privacy_tier, body_blob_sha256)"
    return "rm_voice_allowed(event_json, body_text, privacy_tier)"


def _ensure_voice_policy_registered(
    conn: sqlite3.Connection,
    *,
    data_dir: Path | None = None,
) -> None:
    """Ensure canonical `rm_voice_allowed` UDF is registered on a read-only SQLite connection."""
    probe_sql = (
        "SELECT rm_voice_allowed('', '', '', '')"
        if has_raw_blob_col(conn)
        else "SELECT rm_voice_allowed('', '', '')"
    )
    try:
        conn.execute(probe_sql).fetchone()
    except sqlite3.OperationalError:
        blobs_arg = None
        if blob_store_for_conn(conn) is None and data_dir is not None:
            blobs_arg = data_dir / "blobs"
        register_evidence_policy(conn, blobs=blobs_arg)


def _warehouse_metrics_snapshot(
    db_path: Path,
    *,
    conn: sqlite3.Connection | None = None,
    now_ms: int | None = None,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Compute fast index-backed Context Warehouse stats (total, effective context, adaptive 24h/7d/30d heartbeats, streak)."""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    now_local = datetime.fromtimestamp(now / 1000.0).astimezone()
    now_dt = now_local.replace(tzinfo=None)
    today_dt = now_local.date()
    today_str = today_dt.isoformat()
    tz = now_local.tzinfo
    yesterday_dt = today_dt - timedelta(days=1)
    effective_data_dir = data_dir if data_dir is not None else db_path.parent

    # Build slot specs (key, human_label) for all 3 adaptive heartbeat windows:
    # - 24h: 24 rolling 1-hour slots ending at current hour
    # - 7d:  28 rolling 6-hour slots (凌晨/上午/下午/晚间) ending at current 6-hour block
    # - 30d: 30 daily slots ending today
    cur_hour_dt = now_dt.replace(minute=0, second=0, microsecond=0)
    slots_24h_specs: list[tuple[str, str]] = []
    for i in range(24):
        hdt = cur_hour_dt - timedelta(hours=23 - i)
        hkey = hdt.strftime("%Y-%m-%d %H")
        if hdt.date() == today_dt:
            hlbl = f"今天 {hdt.strftime('%H:00')}"
        elif hdt.date() == yesterday_dt:
            hlbl = f"昨天 {hdt.strftime('%H:00')}"
        else:
            hlbl = hdt.strftime("%m-%d %H:00")
        slots_24h_specs.append((hkey, hlbl))

    period_names = ("凌晨", "上午", "下午", "晚间")
    cur_block_dt = now_dt.replace(hour=(now_dt.hour // 6) * 6, minute=0, second=0, microsecond=0)
    slots_7d_specs: list[tuple[str, str]] = []
    for i in range(28):
        bdt = cur_block_dt - timedelta(hours=6 * (27 - i))
        b_idx = bdt.hour // 6
        bkey = f"{bdt.date().isoformat()}-{b_idx}"
        blbl = f"{bdt.strftime('%m-%d')} {period_names[b_idx]}"
        slots_7d_specs.append((bkey, blbl))

    days_30_keys = [(today_dt - timedelta(days=29 - i)).isoformat() for i in range(30)]
    week_cutoff_str = (today_dt - timedelta(days=6)).isoformat()
    cutoff_90_ms = int((datetime.combine(today_dt - timedelta(days=89), datetime.min.time())).timestamp() * 1000)
    cutoff_7d_ms = int((cur_block_dt - timedelta(hours=6 * 27)).timestamp() * 1000)

    out: dict[str, Any] = {
        "by_source": {},
        "daily_by_source": {},
        "hourly_by_source": {},
        "sixh_by_source": {},
        "days_30_keys": days_30_keys,
        "slots_24h_specs": slots_24h_specs,
        "slots_7d_specs": slots_7d_specs,
        "streak_days": 0,
        "week_new_events": 0,
        "distilled_memories": 0,
        "collector_health": {},
    }
    if conn is None and not db_path.is_file():
        md_cnt = _count_active_markdown_cards(effective_data_dir)
        if md_cnt is not None:
            out["distilled_memories"] = md_cnt
        return out
    owned_conn = conn is None
    active_conn = conn
    if active_conn is None:
        active_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        active_conn.row_factory = sqlite3.Row
        active_conn.execute("PRAGMA query_only = ON")
        active_conn.execute("PRAGMA busy_timeout = 2000")
    try:
        # 1. Covering-index aggregation per source (never touches body_text blobs)
        rows = active_conn.execute(
            """SELECT source,
                      COUNT(*) AS total,
                      SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                      SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                      SUM(CASE WHEN privacy_tier != 'local_only'
                                AND valid_until IS NOT NULL AND valid_until <= ?
                          THEN 1 ELSE 0 END) AS expired,
                      SUM(CASE WHEN privacy_tier != 'local_only'
                                AND (valid_until IS NULL OR valid_until > ?)
                                AND (
                                    COALESCE(body_char_len, 0) >= 15
                                    OR (source = 'calendar.local' AND COALESCE(body_char_len, 0) >= 2)
                                )
                          THEN 1 ELSE 0 END) AS effective,
                      SUM(COALESCE(body_char_len, 0)) AS total_chars,
                      SUM(CASE WHEN privacy_tier != 'local_only'
                                AND (valid_until IS NULL OR valid_until > ?)
                                AND (
                                    COALESCE(body_char_len, 0) >= 15
                                    OR (source = 'calendar.local' AND COALESCE(body_char_len, 0) >= 2)
                                )
                          THEN COALESCE(body_char_len, 0) ELSE 0 END) AS effective_chars
               FROM raw_events
               WHERE deleted = 0
               GROUP BY source""",
            (now, now, now),
        ).fetchall()
        for r in rows:
            src = str(r["source"] or "")
            if not src:
                continue
            total = int(r["total"] or 0)
            shareable = int(r["shareable"] or 0)
            local_only = int(r["local_only"] or 0)
            expired = int(r["expired"] or 0)
            effective = int(r["effective"] or 0)
            out["by_source"][src] = {
                "total": total,
                "shareable": shareable,
                "local_only": local_only,
                "expired": expired,
                "effective": effective,
                "filtered_short": max(0, shareable - expired - effective),
                "filtered_ambient_or_unverified": 0,
                "total_chars": int(r["total_chars"] or 0),
                "effective_chars": int(r["effective_chars"] or 0),
            }

        # 1b. Align `voice` effective/filtered accounting with canonical `rm_voice_allowed(...) >= 1`
        # so Warehouse stats never diverge from Agent recall (excludes blocked ambient/unverified
        # always_on clips and preserves valid <15-char legacy/manual allowed clips).
        voice_bucket = out["by_source"].get("voice")
        if voice_bucket is not None:
            voice_active_shareable = max(0, voice_bucket["shareable"] - voice_bucket["expired"])
            if voice_active_shareable <= 0:
                voice_bucket["effective"] = 0
                voice_bucket["effective_chars"] = 0
                voice_bucket["filtered_short"] = 0
                voice_bucket["filtered_ambient_or_unverified"] = 0
            else:
                _ensure_voice_policy_registered(active_conn, data_dir=effective_data_dir)
                voice_allowed_expr = _warehouse_voice_allowed_sql(active_conn)
                voice_scope = raw_scope_sql(at_ms=now)
                v_effective = 0
                v_effective_chars = 0
                v_filtered_short = 0
                cur = active_conn.cursor()
                cur.row_factory = None
                try:
                    for bcl, va in cur.execute(
                        f"""SELECT COALESCE(body_char_len, 0),
                                   {voice_allowed_expr}
                            FROM raw_events
                            WHERE deleted = 0
                              AND source = 'voice'
                              AND {voice_scope}"""
                    ):
                        bcl_int = int(bcl or 0)
                        if int(va or 0) >= 1:
                            v_effective += 1
                            v_effective_chars += bcl_int
                        elif bcl_int < 15:
                            v_filtered_short += 1
                finally:
                    cur.close()
                v_non_effective = max(0, voice_active_shareable - v_effective)
                v_filtered_short = min(v_filtered_short, v_non_effective)
                voice_bucket["effective"] = v_effective
                voice_bucket["effective_chars"] = v_effective_chars
                voice_bucket["filtered_short"] = v_filtered_short
                voice_bucket["filtered_ambient_or_unverified"] = max(
                    0, v_non_effective - v_filtered_short
                )

        # 2. Fast bounded range scan via idx_raw_active_time_source for 30-day heartbeats, 7-day delta, and 90-day streak
        end_of_today_ms = (
            int(datetime.combine(today_dt + timedelta(days=1), datetime.min.time()).timestamp() * 1000) - 1
        )
        day_rows = active_conn.execute(
            """SELECT source,
                      date(t_start / 1000, 'unixepoch', 'localtime') AS day_str,
                      COUNT(*) AS cnt
               FROM raw_events
               WHERE deleted = 0 AND t_start >= ? AND t_start <= ?
               GROUP BY source, day_str""",
            (cutoff_90_ms, end_of_today_ms),
        ).fetchall()
        active_days_all: set[str] = set()
        week_new = 0
        daily_map: dict[str, dict[str, int]] = {}
        for r in day_rows:
            src = str(r["source"] or "")
            day_str = str(r["day_str"] or "")
            cnt = int(r["cnt"] or 0)
            if not src or not day_str or src == "vault":
                continue
            if cnt > 0:
                if day_str <= today_str:
                    active_days_all.add(day_str)
                    if week_cutoff_str <= day_str <= today_str:
                        week_new += cnt
                daily_map.setdefault(src, {})[day_str] = cnt
        out["daily_by_source"] = daily_map
        out["week_new_events"] = week_new

        # 2b. Fast 7-day covering-index hourly scan for 24h (24x1h) and 7d (28x6h) adaptive heartbeat windows
        hour_rows = active_conn.execute(
            """SELECT source,
                      strftime('%Y-%m-%d %H', t_start / 1000, 'unixepoch', 'localtime') AS hour_str,
                      COUNT(*) AS cnt
               FROM raw_events
               WHERE deleted = 0 AND t_start >= ? AND t_start <= ?
               GROUP BY source, hour_str""",
            (cutoff_7d_ms, now),
        ).fetchall()
        hourly_map: dict[str, dict[str, int]] = {}
        sixh_map: dict[str, dict[str, int]] = {}
        for r in hour_rows:
            src = str(r["source"] or "")
            hstr = str(r["hour_str"] or "")
            cnt = int(r["cnt"] or 0)
            if not src or not hstr or src == "vault" or cnt <= 0 or len(hstr) < 13:
                continue
            hourly_map.setdefault(src, {})[hstr] = cnt
            day_part = hstr[:10]
            try:
                hr_int = int(hstr[11:13])
            except ValueError:
                continue
            bkey = f"{day_part}-{hr_int // 6}"
            src_sixh = sixh_map.setdefault(src, {})
            src_sixh[bkey] = src_sixh.get(bkey, 0) + cnt
        out["hourly_by_source"] = hourly_map
        out["sixh_by_source"] = sixh_map

        # Compute consecutive local calendar days up through today (with yesterday grace if today == 0),
        # matching `workbench_dream.compute_today_pulse` (`range(366)` via covering index `idx_raw_active_time_source`).
        streak = 0
        for back in range(366):
            d = today_dt - timedelta(days=back)
            ds, de = _local_day_bounds_ms(d, tz)
            hit = active_conn.execute(
                "SELECT 1 FROM raw_events WHERE deleted = 0 AND t_start >= ? AND t_start < ? LIMIT 1",
                (ds, de),
            ).fetchone()
            if hit is not None:
                streak += 1
            elif back == 0:
                continue
            else:
                break
        out["streak_days"] = streak

        # 3. Distilled active L3 memories count (Markdown-First parity with Today & Memory tabs)
        md_cnt = _count_active_markdown_cards(effective_data_dir)
        if md_cnt is not None:
            out["distilled_memories"] = md_cnt
        else:
            try:
                mrow = active_conn.execute(
                    """SELECT COUNT(*) FROM memories
                       WHERE deleted = 0
                         AND COALESCE(needs_review, 0) = 0
                         AND COALESCE(decayed, 0) = 0
                         AND (expires_at IS NULL OR expires_at > ?)""",
                    (now,),
                ).fetchone()
                out["distilled_memories"] = int(mrow[0] or 0) if mrow else 0
            except sqlite3.Error:
                with contextlib.suppress(sqlite3.Error):
                    mrow = active_conn.execute("SELECT COUNT(*) FROM memories WHERE deleted = 0").fetchone()
                    out["distilled_memories"] = int(mrow[0] or 0) if mrow else 0

        # 4. Collector status table (health messages / errors — latest row wins per source & collector)
        with contextlib.suppress(sqlite3.Error):
            for cr in active_conn.execute(
                "SELECT source, collector, status, watermark, message, updated_at FROM collector_status ORDER BY updated_at ASC"
            ).fetchall():
                c_entry = {
                    "collector": str(cr["collector"] or ""),
                    "status": str(cr["status"] or ""),
                    "watermark": str(cr["watermark"] or ""),
                    "message": str(cr["message"] or ""),
                    "updated_at": int(cr["updated_at"] or 0),
                }
                c_source = str(cr["source"] or "").strip()
                c_collector = str(cr["collector"] or "").strip()
                if c_source:
                    out["collector_health"][c_source] = c_entry
                if c_collector:
                    out["collector_health"][c_collector] = c_entry

        # 5. Recent macOS Accessibility trust health from window focus events (O(1) latest-10 probe)
        out["window_accessibility"] = _probe_window_accessibility_health(active_conn, now_ms=now)
    finally:
        if owned_conn:
            active_conn.close()
    return out


def _browser_breakdown(db_path: Path, *, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "by_kind": {},
        "by_connector": {},
        "mv3_connected": False,
        # Compatibility only. The legacy body fields count a length threshold,
        # not witnessed snapshots. Never present them as a coverage rate.
        "mv3_seen": False,
        "history_only_visits": 0,
        "body_captured_visits": 0,
    }
    if conn is None and not db_path.is_file():
        return out
    owned_conn = conn is None
    active_conn = conn
    if active_conn is None:
        active_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        active_conn.row_factory = sqlite3.Row
        active_conn.execute("PRAGMA query_only = ON")
        active_conn.execute("PRAGMA busy_timeout = 2000")
    try:
        conn_agg: dict[str, list[int]] = {}
        zero_len_cnt = 0
        for r in active_conn.execute(
            """SELECT kind, connector, COUNT(*) AS cnt, MAX(t_start) AS last_ts,
                      SUM(CASE WHEN kind IN ('page_visit', 'page_read', 'page_pin')
                                AND COALESCE(body_char_len, 0) >= 300 THEN 1 ELSE 0 END) AS rich_cnt,
                      SUM(CASE WHEN kind = 'page_visit'
                                AND COALESCE(body_char_len, 0) < 300 THEN 1 ELSE 0 END) AS thin_visit_cnt,
                      SUM(CASE WHEN kind IN ('page_visit', 'page_read', 'page_pin')
                                AND COALESCE(body_char_len, 0) = 0 THEN 1 ELSE 0 END) AS zero_len_cnt
               FROM raw_events
               WHERE deleted = 0 AND source = 'browser'
               GROUP BY kind, connector"""
        ).fetchall():
            k = str(r["kind"] or "")
            c = int(r["cnt"] or 0)
            ts = int(r["last_ts"] or 0)
            out["by_kind"][k] = out["by_kind"].get(k, 0) + c
            out["body_captured_visits"] += int(r["rich_cnt"] or 0)
            out["history_only_visits"] += int(r["thin_visit_cnt"] or 0)
            zero_len_cnt += int(r["zero_len_cnt"] or 0)
            conn_name = str(r["connector"] or "")
            prev = conn_agg.get(conn_name)
            if prev is None:
                conn_agg[conn_name] = [c, ts]
            else:
                prev[0] += c
                if ts > prev[1]:
                    prev[1] = ts
        if zero_len_cnt > 0:
            with contextlib.suppress(sqlite3.Error):
                fix_row = active_conn.execute(
                    """SELECT COUNT(*) AS rich_fix,
                              SUM(CASE WHEN kind = 'page_visit' THEN 1 ELSE 0 END) AS visit_fix
                       FROM raw_events
                       WHERE deleted = 0 AND source = 'browser'
                         AND kind IN ('page_visit', 'page_read', 'page_pin')
                         AND COALESCE(body_char_len, 0) = 0
                         AND LENGTH(body_text) >= 300"""
                ).fetchone()
                if fix_row:
                    out["body_captured_visits"] += int(fix_row["rich_fix"] or 0)
                    out["history_only_visits"] = max(
                        0, out["history_only_visits"] - int(fix_row["visit_fix"] or 0)
                    )
        for conn_name, (cnt_val, last_ts) in sorted(
            conn_agg.items(), key=lambda kv: (-kv[1][0], kv[0])
        ):
            out["by_connector"][conn_name] = {
                "count": cnt_val,
                "last_t_start": last_ts,
            }
            if conn_name == "browser-mv3":
                out["mv3_connected"] = True
                out["mv3_seen"] = True
    finally:
        if owned_conn:
            active_conn.close()
    return out


_CACHED_PACKAGE_VERSION: str | None = None


def _resolve_package_version() -> str:
    global _CACHED_PACKAGE_VERSION
    if _CACHED_PACKAGE_VERSION is None:
        try:
            _CACHED_PACKAGE_VERSION = importlib.metadata.version("context-instrumentality")
        except importlib.metadata.PackageNotFoundError:
            _CACHED_PACKAGE_VERSION = "0.5.0"
    return _CACHED_PACKAGE_VERSION


_IM_SESSIONS_CACHE_LOCK = threading.Lock()
_IM_SESSIONS_BUILD_LOCK = threading.Lock()
_IM_SESSIONS_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_IM_SESSIONS_REFRESHING: set[tuple[str, str]] = set()
_IM_SESSIONS_BUILD_GEN = 0
_IM_SESSIONS_CACHE_TTL_SEC = 1800.0
_IM_SESSIONS_MAX_DELTA_ROWS = 2000
_NON_IM_CORE_SOURCES = frozenset(
    {"browser", "clipboard", "window", "voice", "vault", "ai_chat", "notes.manual"}
)

_AI_CHAT_INDEX_LOCK = threading.Lock()
_AI_CHAT_BUILD_LOCK = threading.Lock()
_AI_CHAT_INDEX_CACHE: dict[str, dict[str, Any]] = {}
_AI_CHAT_REFRESHING: set[str] = set()
_AI_CHAT_BUILD_GEN = 0
_AI_CHAT_CACHE_TTL_SEC = 1800.0
_AI_CHAT_MAX_DELTA_ROWS = 2000

_CONNECTOR_FEEDS_LOCK = threading.Lock()
_CONNECTOR_FEEDS_BUILD_LOCK = threading.Lock()
_CONNECTOR_FEEDS_CACHE: dict[str, dict[str, Any]] = {}
_CONNECTOR_FEEDS_REFRESHING: set[str] = set()
_CONNECTOR_FEEDS_BUILD_GEN = 0
_CONNECTOR_FEEDS_TTL_SEC = 1800.0
_CONNECTOR_FEEDS_MAX_DELTA_ROWS = 2000
_CONNECTOR_FEED_KINDS_SQL = "('moment_post', 'article_read', 'favorite_item', 'channel_video', 'miniprogram_view')"
_MAX_VAULT_ATTACH_BODY_BYTES = 29 * 1024 * 1024

_MD_TIMELINE_CARDS_LOCK = threading.Lock()
_MD_TIMELINE_CARDS_CACHE: OrderedDict[str, tuple[tuple[Any, ...], list[Any]]] = OrderedDict()
_MD_TIMELINE_CARDS_CACHE_MAX = 8
_ISO_DATE_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _md_all_cards_signature(root: Path) -> tuple[Any, ...]:
    """Full stat signature over `<data_dir>/memory/` (including `archive/`) for timeline card caching."""
    base_sig = md_memory_dir_signature(root)
    if not base_sig[0]:
        return (False,)
    mem_dir = memory_root_dir(root)
    file_sigs: list[tuple[str, int, int]] = []
    for sub in ("user", "projects", "decisions", ARCHIVE_DIR):
        sub_dir = mem_dir / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        with contextlib.suppress(OSError):
            for path in sorted(sub_dir.rglob("*.md")):
                if path.is_symlink():
                    continue
                rel = path.relative_to(mem_dir).as_posix()
                if any(part.startswith(".") for part in Path(rel).parts):
                    continue
                st = path.lstat()
                file_sigs.append((rel, int(st.st_mtime_ns), int(st.st_size)))
    return (base_sig, tuple(file_sigs))


def _get_md_all_cards_cached(root: Path) -> tuple[MarkdownMemoryStore, list[Any]]:
    """Return `(md_store, md_all_cards)` cached by full directory/manifest/archive mtime+size signature."""
    mem_dir = memory_root_dir(root)
    md_store = MarkdownMemoryStore(mem_dir)
    sig = _md_all_cards_signature(root)
    if not sig[0]:
        return md_store, []
    cache_key = str(mem_dir.resolve()) if mem_dir.exists() else str(mem_dir)
    with _MD_TIMELINE_CARDS_LOCK:
        hit = _MD_TIMELINE_CARDS_CACHE.get(cache_key)
        if hit is not None and hit[0] == sig:
            _MD_TIMELINE_CARDS_CACHE.move_to_end(cache_key)
            return md_store, list(hit[1])
    cards = md_store.list_cards(
        status=None,
        include_archived=True,
        include_expired=True,
    )
    with _MD_TIMELINE_CARDS_LOCK:
        _MD_TIMELINE_CARDS_CACHE[cache_key] = (sig, list(cards))
        _MD_TIMELINE_CARDS_CACHE.move_to_end(cache_key)
        while len(_MD_TIMELINE_CARDS_CACHE) > _MD_TIMELINE_CARDS_CACHE_MAX:
            _MD_TIMELINE_CARDS_CACHE.popitem(last=False)
    return md_store, cards


def _filter_active_md_cards(all_cards: list[Any], *, today_iso: str) -> list[Any]:
    """Derive active non-archived non-expired Markdown cards in memory (parity with `list_cards()`)."""
    out: list[Any] = []
    archive_prefix = f"{ARCHIVE_DIR}/"
    for c in all_cards:
        if c.rel_path.startswith(archive_prefix):
            continue
        if c.status != "active":
            continue
        exp = (c.expires_at or "").strip()
        if exp and len(exp) >= 10 and _ISO_DATE_PREFIX_RE.match(exp[:10]) and exp[:10] < today_iso:
            continue
        out.append(c)
    return out


def _resolve_feed_target_ids(
    conn: sqlite3.Connection,
    target_id: str,
    *,
    surface: str | None = None,
) -> list[str]:
    """Resolve feed/stitched-article target raw_event IDs via PK seek + `idx_raw_active_feed_kind_time`.

    Avoids the `OR`-predicate full-index scan across 850k+ rows (`idx_raw_citation_state`).
    """
    matched: list[str] = []
    pk_row = conn.execute(
        "SELECT id FROM raw_events WHERE deleted = 0 AND id = ?",
        (target_id,),
    ).fetchone()
    if pk_row is not None:
        matched.append(str(pk_row["id"]))

    if surface == "articles":
        feed_rows = conn.execute(
            f"""SELECT id FROM raw_events
                WHERE deleted = 0
                  AND kind IN {_CONNECTOR_FEED_KINDS_SQL}
                  AND (json_extract(event_json, '$.context.article_id') = ?
                       OR json_extract(event_json, '$.context.session_id') = ?)
                ORDER BY t_start DESC""",
            (target_id, target_id),
        ).fetchall()
    else:
        feed_rows = conn.execute(
            f"""SELECT id FROM raw_events
                WHERE deleted = 0
                  AND kind IN {_CONNECTOR_FEED_KINDS_SQL}
                  AND +kind = 'article_read'
                  AND (json_extract(event_json, '$.context.article_id') = ?
                       OR json_extract(event_json, '$.context.session_id') = ?)
                ORDER BY t_start DESC""",
            (target_id, target_id),
        ).fetchall()
    for r in feed_rows:
        matched.append(str(r["id"]))
    return list(dict.fromkeys(matched))
_PULSE_FULL_RECONCILE_TTL_SEC = 900.0
_PULSE_MAX_DELTA_ROWS = 2000

_WARMUP_LOCK = threading.Lock()
_WARMUP_STARTED_PATHS: set[str] = set()
_WARMUP_MIN_DB_BYTES = 1_048_576  # Skip background thread for tiny ephemeral/test DBs (< 1 MB)


def _schedule_background_cache_warmup(root: Path, allowlist_path: Path) -> None:
    """Pre-warm incremental read-only channel caches asynchronously after Workbench boot."""
    if os.environ.get("RAW_MEMORY_DISABLE_WARMUP") == "1" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    db_path = root / "hub.sqlite3"
    try:
        if not db_path.is_file() or db_path.stat().st_size < _WARMUP_MIN_DB_BYTES:
            return
        key = str(db_path.resolve())
    except OSError:
        return
    with _WARMUP_LOCK:
        if key in _WARMUP_STARTED_PATHS:
            return
        _WARMUP_STARTED_PATHS.add(key)

    def _run_warmup() -> None:
        time.sleep(0.8)
        ro_conn: sqlite3.Connection | None = None
        try:
            if not db_path.is_file():
                return
            ro_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            ro_conn.row_factory = sqlite3.Row
            with contextlib.suppress(Exception):
                _get_connector_feed_rows(db_path, conn=ro_conn)
            with contextlib.suppress(Exception):
                _list_im_sessions(
                    db_path,
                    allowlist=load_chat_allowlist(allowlist_path),
                    conn=ro_conn,
                )
            with contextlib.suppress(Exception):
                _get_ai_chat_index(db_path, conn=ro_conn)
        except Exception:
            pass
        finally:
            if ro_conn is not None:
                with contextlib.suppress(Exception):
                    ro_conn.close()

    threading.Thread(target=_run_warmup, name="workbench-cache-warmup", daemon=True).start()


def _invalidate_connector_feeds_cache(db_path: Path | None = None) -> None:
    """Clear cached incremental connector feed rows after delete/privacy writes."""
    with _CONNECTOR_FEEDS_LOCK:
        if db_path is None:
            _CONNECTOR_FEEDS_CACHE.clear()
            return
        key = str(db_path.resolve()) if db_path.exists() else str(db_path)
        _CONNECTOR_FEEDS_CACHE.pop(key, None)


def _schedule_connector_feeds_refresh(db_path: Path, cache_key: str) -> None:
    if not db_path.is_file():
        return
    with _CONNECTOR_FEEDS_LOCK:
        if cache_key in _CONNECTOR_FEEDS_REFRESHING:
            return
        _CONNECTOR_FEEDS_REFRESHING.add(cache_key)

    def _run() -> None:
        try:
            if db_path.is_file():
                _get_connector_feed_rows(db_path, force_full_rebuild=True)
        except Exception:
            pass
        finally:
            with _CONNECTOR_FEEDS_LOCK:
                _CONNECTOR_FEEDS_REFRESHING.discard(cache_key)

    threading.Thread(target=_run, name="connector-feeds-swr", daemon=True).start()


def _get_connector_feed_rows(
    db_path: Path,
    *,
    conn: sqlite3.Connection | None = None,
    force_full_rebuild: bool = False,
) -> list[dict[str, Any]]:
    """Return cached connector feed rows ordered by t_start DESC.

    Gates cache freshness on `PRAGMA data_version` (~0.02ms) instead of scanning all 850k+ rows via
    `_probe_raw_events_state`, and queries partial index `idx_raw_active_feed_kind_time` directly
    (~0.1-2ms) on cache miss so inserts, deletes, and privacy flips are reflected immediately.
    """
    global _CONNECTOR_FEEDS_BUILD_GEN
    if conn is None and not db_path.is_file():
        return []
    cache_key = str(db_path.resolve()) if db_path.exists() else str(db_path)
    caller_in_tx = bool(conn is not None and conn.in_transaction)
    db_sig_before = _probe_db_data_version(db_path) if db_path.is_file() else None
    inode = db_sig_before[:2] if db_sig_before is not None else None
    now_mono = time.monotonic()

    if not force_full_rebuild and not caller_in_tx and db_sig_before is not None:
        hit_rows: list[dict[str, Any]] | None = None
        stale_refresh = False
        with _CONNECTOR_FEEDS_LOCK:
            cached = _CONNECTOR_FEEDS_CACHE.get(cache_key)
            if (
                cached is not None
                and cached.get("db_sig") == db_sig_before
                and isinstance(cached.get("rows"), list)
            ):
                hit_rows = list(cached["rows"])
                stale_refresh = (now_mono - float(cached.get("built_at") or 0.0)) >= _CONNECTOR_FEEDS_TTL_SEC
        if hit_rows is not None:
            if stale_refresh:
                _schedule_connector_feeds_refresh(db_path, cache_key)
            return hit_rows

    with _CONNECTOR_FEEDS_BUILD_LOCK:
        db_sig_cur = _probe_db_data_version(db_path) if db_path.is_file() else None
        inode = db_sig_cur[:2] if db_sig_cur is not None else inode
        now_mono = time.monotonic()
        if not force_full_rebuild and not caller_in_tx and db_sig_cur is not None:
            hit_inner: list[dict[str, Any]] | None = None
            stale_inner = False
            with _CONNECTOR_FEEDS_LOCK:
                cached = _CONNECTOR_FEEDS_CACHE.get(cache_key)
                if (
                    cached is not None
                    and cached.get("db_sig") == db_sig_cur
                    and isinstance(cached.get("rows"), list)
                ):
                    hit_inner = list(cached["rows"])
                    stale_inner = (
                        now_mono - float(cached.get("built_at") or 0.0)
                    ) >= _CONNECTOR_FEEDS_TTL_SEC
            if hit_inner is not None:
                if stale_inner:
                    _schedule_connector_feeds_refresh(db_path, cache_key)
                return hit_inner

        owned_conn = conn is None
        active_conn = conn
        if active_conn is None:
            active_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            active_conn.row_factory = sqlite3.Row
            active_conn.execute("PRAGMA query_only = ON")
            active_conn.execute("PRAGMA busy_timeout = 2000")
        try:
            merged = [
                dict(r)
                for r in active_conn.execute(
                    f"""SELECT id, source, kind, t_start, actor, title, body_text, privacy_tier, event_json
                        FROM raw_events
                        WHERE deleted = 0
                          AND kind IN {_CONNECTOR_FEED_KINDS_SQL}
                        ORDER BY t_start DESC
                        LIMIT 2000"""
                ).fetchall()
            ]
        finally:
            if owned_conn:
                active_conn.close()

        if inode is not None:
            db_sig_after = _probe_db_data_version(db_path) if not caller_in_tx else None
            stamped_sig = (
                db_sig_after
                if (db_sig_cur is not None and db_sig_after == db_sig_cur and not caller_in_tx)
                else None
            )
            with _CONNECTOR_FEEDS_LOCK:
                _CONNECTOR_FEEDS_CACHE[cache_key] = {
                    "inode": inode,
                    "db_sig": stamped_sig,
                    "built_at": now_mono,
                    "rows": merged,
                }
            _CONNECTOR_FEEDS_BUILD_GEN += 1
        return list(merged)


def _invalidate_im_sessions_cache(db_path: Path | None = None) -> None:
    """Clear cached incremental IM session aggregates after delete/merge/privacy writes."""
    with _IM_SESSIONS_CACHE_LOCK:
        if db_path is None:
            _IM_SESSIONS_CACHE.clear()
            return
        prefix = str(db_path.resolve())
        for key in [k for k in _IM_SESSIONS_CACHE if k[0] == prefix]:
            _IM_SESSIONS_CACHE.pop(key, None)


def _invalidate_ai_chat_cache(db_path: Path | None = None) -> None:
    """Clear cached incremental ai_chat session index after delete/privacy writes."""
    with _AI_CHAT_INDEX_LOCK:
        if db_path is None:
            _AI_CHAT_INDEX_CACHE.clear()
            return
        key = str(db_path.resolve()) if db_path.exists() else str(db_path)
        _AI_CHAT_INDEX_CACHE.pop(key, None)


def _probe_raw_events_state(conn: sqlite3.Connection) -> tuple[int, int, int, dict[str, int]]:
    """Fast single-snapshot covering-index probe returning (active_cnt, del_cnt, max_rid, priv_active).

    Computes `MAX(rowid)` via an uncorrelated scalar subquery (single O(log N) PK seek) inside the
    same SQLite statement as the covering-index `GROUP BY privacy_tier, deleted` scan, preserving
    single-snapshot atomicity under autocommit WAL reads while dropping 330k-row probe time from
    ~295ms -> ~15ms.
    """
    probe_rows = conn.execute(
        """SELECT privacy_tier,
                  deleted,
                  COUNT(*) AS cnt,
                  (SELECT COALESCE(MAX(rowid), 0) FROM raw_events) AS max_rid
           FROM raw_events
           GROUP BY privacy_tier, deleted"""
    ).fetchall()
    cur_max_rid = int(probe_rows[0]["max_rid"] or 0) if probe_rows else 0
    cur_active_cnt = 0
    cur_del_cnt = 0
    cur_priv_active: dict[str, int] = {}
    for pr in probe_rows:
        c = int(pr["cnt"] or 0)
        if int(pr["deleted"] or 0) == 0:
            cur_active_cnt += c
            pt = str(pr["privacy_tier"] or "")
            cur_priv_active[pt] = cur_priv_active.get(pt, 0) + c
        else:
            cur_del_cnt += c
    return cur_active_cnt, cur_del_cnt, cur_max_rid, cur_priv_active


def _merge_ai_chat_row(
    sessions_by_id: dict[str, dict[str, Any]],
    rowid_to_sid: dict[int, str],
    r: sqlite3.Row,
) -> None:
    rid = int(r["rowid"])
    ctx_raw = r["ctx_json"]
    if ctx_raw:
        try:
            ctx = json.loads(ctx_raw)
            if not isinstance(ctx, dict):
                ctx = {}
        except (TypeError, ValueError):
            ctx = {}
    else:
        ctx = {}
    sid = str(ctx.get("session_id") or "").strip() or str(r["id"])
    prov = str(ctx.get("provider") or "").strip() or "ai"
    actor_l = str(r["actor"] or "").strip().lower()
    role = str(
        ctx.get("role") or ("user" if actor_l in {"user", "self", "owner", "human"} else "assistant")
    ).strip().lower()
    is_user = role in {"user", "human", "self", "owner"}
    proj = str(r["project"] or "")
    ptier = str(r["privacy_tier"] or "local_only")
    t_start = int(r["t_start"] or 0)
    supplied_title = str(ctx.get("session_title") or "").strip()[:96]
    # A mixed session is marked as readable in some aggregate views. Keep
    # both the title and the preview on its released side. Skip tool rows.
    private = ptier == "local_only"
    participant = is_user or role in {"assistant", "model"}
    title_rank = (private, -1, -t_start, -rid) if supplied_title else (
        private, 0 if is_user else 1 if participant else 2, t_start, rid,
    )
    body = str(r["body_head"] or "").strip()
    preview_rank = (not private, participant and bool(body), t_start, rid)

    rowid_to_sid[rid] = sid
    existing = sessions_by_id.get(sid)
    if existing is None:
        raw_txt = str(r["body_head"] or r["title"] or "").strip()
        first_line = next((ln.strip() for ln in raw_txt.splitlines() if ln.strip()), "")
        clean_title = supplied_title or re.sub(r"^#+\s*", "", first_line)[:96] or "AI 对话会话"
        preview = re.sub(r"\s+", " ", body)[:140] if participant else ""
        sessions_by_id[sid] = {
            "session_id": sid,
            "provider": prov,
            "project": proj,
            "projects": {proj},
            "turn_count": 1,
            "user_turns": 1 if is_user else 0,
            "shareable_count": 1 if ptier != "local_only" else 0,
            "local_only_count": 1 if ptier == "local_only" else 0,
            "first_t_start": t_start,
            "last_t_start": t_start,
            "last_time_status": str(ctx.get("timestamp_status") or ""),
            "last_manual_snapshot": ctx.get("manual_snapshot") is True,
            "title_rank": title_rank,
            "title": clean_title,
            "preview_rank": preview_rank,
            "preview": preview,
            "rowids": [rid],
        }
        return

    if prov > existing["provider"]:
        existing["provider"] = prov
    if proj > existing["project"]:
        existing["project"] = proj
    existing["projects"].add(proj)
    existing["turn_count"] += 1
    if is_user:
        existing["user_turns"] += 1
    if ptier != "local_only":
        existing["shareable_count"] += 1
    else:
        existing["local_only_count"] += 1
    if t_start < existing["first_t_start"]:
        existing["first_t_start"] = t_start
    if t_start > existing["last_t_start"]:
        existing["last_t_start"] = t_start
        existing["last_time_status"] = str(ctx.get("timestamp_status") or "")
        existing["last_manual_snapshot"] = ctx.get("manual_snapshot") is True
    if title_rank < existing["title_rank"]:
        raw_txt = str(r["body_head"] or r["title"] or "").strip()
        first_line = next((ln.strip() for ln in raw_txt.splitlines() if ln.strip()), "")
        existing["title"] = supplied_title or re.sub(r"^#+\s*", "", first_line)[:96] or "AI 对话会话"
        existing["title_rank"] = title_rank
    if preview_rank > existing["preview_rank"]:
        existing["preview_rank"] = preview_rank
        existing["preview"] = re.sub(r"\s+", " ", body)[:140] if participant else ""
    existing["rowids"].append(rid)


def _schedule_ai_chat_index_refresh(db_path: Path, cache_key: str) -> None:
    if not db_path.is_file():
        return
    with _AI_CHAT_INDEX_LOCK:
        if cache_key in _AI_CHAT_REFRESHING:
            return
        _AI_CHAT_REFRESHING.add(cache_key)

    def _run() -> None:
        try:
            if db_path.is_file():
                _get_ai_chat_index(db_path, force_full_rebuild=True)
        except Exception:
            pass
        finally:
            with _AI_CHAT_INDEX_LOCK:
                _AI_CHAT_REFRESHING.discard(cache_key)

    threading.Thread(target=_run, name="ai-chat-index-swr", daemon=True).start()


def _get_ai_chat_index(
    db_path: Path,
    *,
    conn: sqlite3.Connection | None = None,
    force_full_rebuild: bool = False,
) -> dict[str, Any]:
    """Return cached incremental ai_chat session index (`sessions`, `rowid_to_sid`)."""
    global _AI_CHAT_BUILD_GEN
    if conn is None and not db_path.is_file():
        return {"sessions": {}, "rowid_to_sid": {}}
    cache_key = str(db_path.resolve()) if db_path.exists() else str(db_path)
    caller_in_tx = bool(conn is not None and conn.in_transaction)
    db_sig_before = _probe_db_data_version(db_path) if db_path.is_file() else None
    inode: tuple[int, int] | None = db_sig_before[:2] if db_sig_before is not None else None
    now_mono = time.monotonic()

    if not force_full_rebuild and not caller_in_tx and db_sig_before is not None:
        hit_fast: dict[str, Any] | None = None
        stale_fast = False
        with _AI_CHAT_INDEX_LOCK:
            cached = _AI_CHAT_INDEX_CACHE.get(cache_key)
            if cached is not None and cached.get("db_sig") == db_sig_before:
                hit_fast = cached
                stale_fast = (now_mono - float(cached.get("built_at") or 0.0)) >= _AI_CHAT_CACHE_TTL_SEC
        if hit_fast is not None:
            if stale_fast:
                _schedule_ai_chat_index_refresh(db_path, cache_key)
            return hit_fast

    owned_conn = conn is None
    active_conn = conn
    if active_conn is None:
        active_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        active_conn.row_factory = sqlite3.Row
        active_conn.execute("PRAGMA query_only = ON")
        active_conn.execute("PRAGMA busy_timeout = 2000")

    try:
        with _AI_CHAT_BUILD_LOCK:
            db_sig_cur = _probe_db_data_version(db_path) if db_path.is_file() else None
            inode = db_sig_cur[:2] if db_sig_cur is not None else inode
            now_mono = time.monotonic()
            if not force_full_rebuild and not caller_in_tx and db_sig_cur is not None:
                hit_inner: dict[str, Any] | None = None
                stale_inner = False
                with _AI_CHAT_INDEX_LOCK:
                    cached = _AI_CHAT_INDEX_CACHE.get(cache_key)
                    if cached is not None and cached.get("db_sig") == db_sig_cur:
                        hit_inner = cached
                        stale_inner = (
                            now_mono - float(cached.get("built_at") or 0.0)
                        ) >= _AI_CHAT_CACHE_TTL_SEC
                if hit_inner is not None:
                    if stale_inner:
                        _schedule_ai_chat_index_refresh(db_path, cache_key)
                    return hit_inner

            max_row = active_conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
            cur_max_rid = int(max_row[0] or 0) if max_row is not None else 0
            cur_ai_sig = _probe_known_sources_sig(active_conn, ("ai_chat",))

            delta_base: dict[str, dict[str, Any]] | None = None
            delta_r2s: dict[int, str] | None = None
            prev_max_rid = 0
            built_at = now_mono
            stale_refresh = False

            if not force_full_rebuild and inode is not None:
                hit_sig: dict[str, Any] | None = None
                stale_sig = False
                with _AI_CHAT_INDEX_LOCK:
                    cached = _AI_CHAT_INDEX_CACHE.get(cache_key)
                    if cached is not None and cached.get("inode") == inode:
                        prev_ai_sig = cached.get("ai_sig")
                        prev_max_rid_cached = int(cached.get("max_rid") or 0)
                        prev_built_at = float(cached.get("built_at") or 0.0)
                        if prev_ai_sig == cur_ai_sig and cur_max_rid >= prev_max_rid_cached:
                            db_sig_after = _probe_db_data_version(db_path) if not caller_in_tx else None
                            stamped = (
                                db_sig_after
                                if (db_sig_cur is not None and db_sig_after == db_sig_cur and not caller_in_tx)
                                else None
                            )
                            cached["db_sig"] = stamped
                            cached["max_rid"] = cur_max_rid
                            hit_sig = cached
                            stale_sig = (now_mono - prev_built_at) >= _AI_CHAT_CACHE_TTL_SEC
                        elif isinstance(prev_ai_sig, tuple) and prev_max_rid_cached > 0:
                            prev_priv = {(s, pt): cnt for s, pt, cnt, _, _ in prev_ai_sig}
                            cur_priv = {(s, pt): cnt for s, pt, cnt, _, _ in cur_ai_sig}
                            priv_monotonic = all(cur_priv.get(k, 0) >= n for k, n in prev_priv.items())
                            delta_cnt = sum(cur_priv.values()) - sum(prev_priv.values())
                            rid_span = cur_max_rid - prev_max_rid_cached
                            if (
                                priv_monotonic
                                and 0 < delta_cnt <= _AI_CHAT_MAX_DELTA_ROWS
                                and 0 < rid_span <= 10_000
                            ):
                                delta_base = {
                                    k: {
                                        **v,
                                        "projects": set(v["projects"]),
                                        "rowids": list(v["rowids"]),
                                    }
                                    for k, v in cached["sessions"].items()
                                }
                                delta_r2s = dict(cached["rowid_to_sid"])
                                prev_max_rid = prev_max_rid_cached
                                built_at = prev_built_at
                                stale_refresh = (now_mono - prev_built_at) >= _AI_CHAT_CACHE_TTL_SEC
                if hit_sig is not None:
                    if stale_sig:
                        _schedule_ai_chat_index_refresh(db_path, cache_key)
                    return hit_sig

            if delta_base is not None and delta_r2s is not None:
                rows = active_conn.execute(
                    """SELECT rowid, id, actor, project, privacy_tier, t_start, title,
                              substr(body_text, 1, 240) AS body_head,
                              json_extract(event_json, '$.context') AS ctx_json
                       FROM raw_events NOT INDEXED
                       WHERE rowid > ? AND deleted = 0 AND +source = 'ai_chat'""",
                    (prev_max_rid,),
                ).fetchall()
                sessions_by_id = delta_base
                rowid_to_sid = delta_r2s
                for r in rows:
                    _merge_ai_chat_row(sessions_by_id, rowid_to_sid, r)
            else:
                rows = active_conn.execute(
                    """SELECT rowid, id, actor, project, privacy_tier, t_start, title,
                              substr(body_text, 1, 240) AS body_head,
                              json_extract(event_json, '$.context') AS ctx_json
                       FROM raw_events
                       WHERE deleted = 0 AND source = 'ai_chat'"""
                ).fetchall()
                sessions_by_id = {}
                rowid_to_sid = {}
                for r in rows:
                    _merge_ai_chat_row(sessions_by_id, rowid_to_sid, r)
                built_at = now_mono
                stale_refresh = False

            db_sig_after = _probe_db_data_version(db_path) if not caller_in_tx else None
            stamped_sig = (
                db_sig_after
                if (db_sig_cur is not None and db_sig_after == db_sig_cur and not caller_in_tx)
                else None
            )
            snapshot = {
                "inode": inode,
                "db_sig": stamped_sig,
                "max_rid": cur_max_rid,
                "ai_sig": cur_ai_sig,
                "built_at": built_at,
                "sessions": sessions_by_id,
                "rowid_to_sid": rowid_to_sid,
            }
            if inode is not None:
                with _AI_CHAT_INDEX_LOCK:
                    _AI_CHAT_INDEX_CACHE[cache_key] = snapshot
                _AI_CHAT_BUILD_GEN += 1
            if stale_refresh:
                _schedule_ai_chat_index_refresh(db_path, cache_key)
            return snapshot
    finally:
        if owned_conn:
            active_conn.close()


def _merge_im_session_row(
    by_key: dict[tuple[str, str], dict[str, Any]],
    r: sqlite3.Row,
) -> None:
    sid = str(r["sid"])
    src = str(r["source"])
    k = (sid, src)
    notif_name = r["sname_notif"]
    non_ocr_name = r["sname_non_ocr"]
    any_name = r["sname_any"]
    connector = str(r["connector"] or "")
    is_group = bool(r["is_group"])
    project = r["project"] or None
    share_cnt = int(r["shareable_cnt"] or 0)
    red_cnt = int(r["redacted_cnt"] or 0)
    msg_cnt = int(r["message_count"] or 0)
    last_t = int(r["last_t_start"] or 0)

    existing = by_key.get(k)
    if existing is None:
        by_key[k] = {
            "session_id": sid,
            "source": src,
            "sname_notif": notif_name,
            "sname_non_ocr": non_ocr_name,
            "sname_any": any_name,
            "connector": connector,
            "is_group": is_group,
            "project": project,
            "shareable_cnt": share_cnt,
            "redacted_cnt": red_cnt,
            "message_count": msg_cnt,
            "last_t_start": last_t,
        }
        return

    if notif_name and (not existing["sname_notif"] or str(notif_name) > str(existing["sname_notif"])):
        existing["sname_notif"] = notif_name
    if non_ocr_name and (not existing["sname_non_ocr"] or str(non_ocr_name) > str(existing["sname_non_ocr"])):
        existing["sname_non_ocr"] = non_ocr_name
    if any_name and (not existing["sname_any"] or str(any_name) > str(existing["sname_any"])):
        existing["sname_any"] = any_name
    if connector and connector > existing["connector"]:
        existing["connector"] = connector
    if is_group:
        existing["is_group"] = True
    if project and (not existing["project"] or str(project) > str(existing["project"])):
        existing["project"] = project
    existing["shareable_cnt"] += share_cnt
    existing["redacted_cnt"] += red_cnt
    existing["message_count"] += msg_cnt
    if last_t > existing["last_t_start"]:
        existing["last_t_start"] = last_t


def _materialize_im_sessions(
    by_key: dict[tuple[str, str], dict[str, Any]],
    display_map: dict[str, Any],
    *,
    source_filter: str | None = None,
) -> list[dict[str, Any]]:
    vals = (
        (v for v in by_key.values() if v["source"] == source_filter)
        if source_filter
        else by_key.values()
    )
    ordered = sorted(
        vals,
        key=lambda x: (-int(x["last_t_start"] or 0), x["session_id"], x["source"]),
    )[:250]
    out: list[dict[str, Any]] = []
    for item in ordered:
        sid = item["session_id"]
        sname = item["sname_notif"] or item["sname_non_ocr"] or item["sname_any"] or sid
        if item["shareable_cnt"] > 0:
            ptier = "shareable"
        elif item["redacted_cnt"] > 0:
            ptier = "redacted"
        else:
            ptier = "local_only"
        out.append(
            {
                "session_id": sid,
                "session_name": str(display_map.get(sid) or sname),
                "source": item["source"],
                "connector": item["connector"],
                "is_group": bool(item["is_group"]),
                "project": item["project"],
                "privacy_tier": ptier,
                "message_count": int(item["message_count"]),
                "last_t_start": int(item["last_t_start"] or 0),
            }
        )
    return out


def _schedule_im_sessions_refresh(
    db_path: Path,
    cache_key: tuple[str, str],
    bucket_src: str,
) -> None:
    if not db_path.is_file():
        return
    with _IM_SESSIONS_CACHE_LOCK:
        if cache_key in _IM_SESSIONS_REFRESHING:
            return
        _IM_SESSIONS_REFRESHING.add(cache_key)

    def _run() -> None:
        try:
            if db_path.is_file():
                _get_im_sessions_by_key(
                    db_path,
                    source_filter=bucket_src or None,
                    force_full_rebuild=True,
                )
        except Exception:
            pass
        finally:
            with _IM_SESSIONS_CACHE_LOCK:
                _IM_SESSIONS_REFRESHING.discard(cache_key)

    threading.Thread(target=_run, name="im-sessions-swr", daemon=True).start()


def _discover_im_session_sources(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """Return `(string_only_sources, mixed_sources)` among active non-core sources that actually have session_id rows.

    Uses a recursive loose index skip-scan on covering index `idx_raw_active_source_time_privacy` (O(K log N)
    instead of scanning all 850k+ rows), then O(log N) covering probes on `idx_raw_source_session` so sources
    with zero `session_id` rows (e.g. notes, calendars, code feeds) are skipped completely and string-only IM
    sources can seek directly via `> ''` without touching NULL-session rows.
    """
    candidates = [
        str(r[0])
        for r in conn.execute(
            """WITH RECURSIVE active_sources(src) AS (
                   SELECT MIN(source) FROM raw_events WHERE deleted = 0
                   UNION ALL
                   SELECT (
                       SELECT MIN(source) FROM raw_events
                       WHERE deleted = 0 AND source > active_sources.src
                   )
                   FROM active_sources
                   WHERE active_sources.src IS NOT NULL
               )
               SELECT src
               FROM active_sources
               WHERE src IS NOT NULL
                 AND src NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"""
        ).fetchall()
        if r[0]
    ]
    str_only: list[str] = []
    mixed: list[str] = []
    for src in candidates:
        has_num = (
            conn.execute(
                """SELECT 1
                   FROM raw_events
                   WHERE source = ?
                     AND json_extract(event_json, '$.context.session_id') IS NOT NULL
                     AND json_extract(event_json, '$.context.session_id') < ''
                   LIMIT 1""",
                (src,),
            ).fetchone()
            is not None
        )
        if has_num:
            mixed.append(src)
            continue
        has_str = (
            conn.execute(
                """SELECT 1
                   FROM raw_events
                   WHERE source = ?
                     AND json_extract(event_json, '$.context.session_id') > ''
                   LIMIT 1""",
                (src,),
            ).fetchone()
            is not None
        )
        if has_str:
            str_only.append(src)
    return str_only, mixed


def _probe_known_sources_sig(
    conn: sqlite3.Connection,
    known_sources: tuple[str, ...],
) -> tuple[tuple[str, str, int, int, int], ...]:
    """Covering-index signature over active IM sources (`idx_raw_active_source_health`).

    Includes `(source, privacy_tier, COUNT(*), MAX(created_at), MAX(t_start))` so any insert,
    soft-delete, or privacy change in a known IM source invalidates immediately with zero scan
    of core (`ai_chat`, `browser`, etc.) or non-IM plugin rows.
    """
    if not known_sources:
        return ()
    out: list[tuple[str, str, int, int, int]] = []
    for idx in range(0, len(known_sources), 400):
        chunk = known_sources[idx : idx + 400]
        ph = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"""SELECT source,
                       privacy_tier,
                       COUNT(*) AS cnt,
                       COALESCE(MAX(created_at), 0) AS max_created,
                       COALESCE(MAX(t_start), 0) AS max_t_start
                FROM raw_events
                WHERE deleted = 0 AND source IN ({ph})
                GROUP BY source, privacy_tier
                ORDER BY source ASC, privacy_tier ASC""",
            chunk,
        ).fetchall():
            out.append(
                (
                    str(row[0] or ""),
                    str(row[1] or ""),
                    int(row[2] or 0),
                    int(row[3] or 0),
                    int(row[4] or 0),
                )
            )
    out.sort()
    return tuple(out)


def _get_im_sessions_by_key(
    db_path: Path,
    *,
    source_filter: str | None = None,
    conn: sqlite3.Connection | None = None,
    force_full_rebuild: bool = False,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Return untruncated `(session_id, source) -> agg` dict with unified canonical caching.

    All non-core connector sources (including `?source=<ns>` queries) share a single canonical
    `(db_path, '')` cache bucket so warmup, `/api/channels/status`, and `/api/channels/chat/sessions/known`
    never duplicate full JSON table scans. Gates freshness on `PRAGMA data_version` (~0.02ms) +
    IM-source-scoped covering-index signatures instead of scanning all 850k+ rows via `_probe_raw_events_state`.
    """
    global _IM_SESSIONS_BUILD_GEN
    if conn is None and not db_path.is_file():
        return {}
    # Explicit queries for excluded core sources keep their own bucket; all IM/plugin sources share "".
    bucket_src = source_filter if (source_filter and source_filter in _NON_IM_CORE_SOURCES) else ""
    cache_key = (str(db_path.resolve()) if db_path.exists() else str(db_path), bucket_src)
    caller_in_tx = bool(conn is not None and conn.in_transaction)
    db_sig_before = _probe_db_data_version(db_path) if db_path.is_file() else None
    inode: tuple[int, int] | None = db_sig_before[:2] if db_sig_before is not None else None
    now_mono = time.monotonic()

    if not force_full_rebuild and not caller_in_tx and db_sig_before is not None:
        hit_fast: dict[tuple[str, str], dict[str, Any]] | None = None
        stale_fast = False
        with _IM_SESSIONS_CACHE_LOCK:
            cached = _IM_SESSIONS_CACHE.get(cache_key)
            if (
                cached is not None
                and cached.get("db_sig") == db_sig_before
                and isinstance(cached.get("by_key"), dict)
            ):
                hit_fast = cached["by_key"]
                stale_fast = (now_mono - float(cached.get("built_at") or 0.0)) >= _IM_SESSIONS_CACHE_TTL_SEC
        if hit_fast is not None:
            if stale_fast:
                _schedule_im_sessions_refresh(db_path, cache_key, bucket_src)
            return hit_fast

    owned_conn = conn is None
    active_conn = conn
    if active_conn is None:
        active_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        active_conn.row_factory = sqlite3.Row
        active_conn.execute("PRAGMA query_only = ON")
        active_conn.execute("PRAGMA busy_timeout = 2000")
    try:
        where_src = (
            "AND source = ?"
            if bucket_src
            else "AND source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"
        )
        where_src_delta = (
            "AND +source = ?"
            if bucket_src
            else "AND source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"
        )
        params: list[Any] = [bucket_src] if bucket_src else []

        with _IM_SESSIONS_BUILD_LOCK:
            db_sig_cur = _probe_db_data_version(db_path) if db_path.is_file() else None
            inode = db_sig_cur[:2] if db_sig_cur is not None else inode
            now_mono = time.monotonic()

            if not force_full_rebuild and not caller_in_tx and db_sig_cur is not None:
                hit_inner: dict[tuple[str, str], dict[str, Any]] | None = None
                stale_inner = False
                with _IM_SESSIONS_CACHE_LOCK:
                    cached = _IM_SESSIONS_CACHE.get(cache_key)
                    if (
                        cached is not None
                        and cached.get("db_sig") == db_sig_cur
                        and isinstance(cached.get("by_key"), dict)
                    ):
                        hit_inner = cached["by_key"]
                        stale_inner = (
                            now_mono - float(cached.get("built_at") or 0.0)
                        ) >= _IM_SESSIONS_CACHE_TTL_SEC
                if hit_inner is not None:
                    if stale_inner:
                        _schedule_im_sessions_refresh(db_path, cache_key, bucket_src)
                    return hit_inner

            max_row = active_conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
            cur_max_rid = int(max_row[0] or 0) if max_row is not None else 0

            # Discover active IM sources + covering-index signature without scanning 850k core rows.
            cur_str_s: list[str] = []
            cur_mix_s: list[str] = []
            if bucket_src:
                cur_im_sources_cache: tuple[str, ...] = (bucket_src,)
            else:
                cur_str_s, cur_mix_s = _discover_im_session_sources(active_conn)
                cur_im_sources_cache = tuple(sorted(set(cur_str_s) | set(cur_mix_s)))
            cur_im_sig_cache = _probe_known_sources_sig(active_conn, cur_im_sources_cache)

            delta_base: dict[tuple[str, str], dict[str, Any]] | None = None
            prev_max_rid = 0
            built_at = now_mono
            stale_refresh = False
            im_delta_sources: tuple[str, ...] | None = None

            if not force_full_rebuild and inode is not None:
                with _IM_SESSIONS_CACHE_LOCK:
                    cached_snap = _IM_SESSIONS_CACHE.get(cache_key)
                if (
                    cached_snap is not None
                    and cached_snap.get("inode") == inode
                    and cached_snap.get("im_src_sig") is not None
                    and cur_max_rid >= int(cached_snap.get("max_rid") or 0)
                ):
                    prev_im_sources = tuple(cached_snap.get("im_sources") or ())
                    prev_im_sig = tuple(cached_snap.get("im_src_sig") or ())
                    prev_max_rid_cached = int(cached_snap.get("max_rid") or 0)
                    prev_built_at = float(cached_snap.get("built_at") or 0.0)
                    is_stale_im = (now_mono - prev_built_at) >= _IM_SESSIONS_CACHE_TTL_SEC
                    if cur_im_sources_cache == prev_im_sources and cur_im_sig_cache == prev_im_sig:
                        by_key_kept = cached_snap["by_key"]
                        db_sig_after = _probe_db_data_version(db_path) if not caller_in_tx else None
                        stamped_sig = (
                            db_sig_after
                            if (db_sig_cur is not None and db_sig_after == db_sig_cur and not caller_in_tx)
                            else None
                        )
                        with _IM_SESSIONS_CACHE_LOCK:
                            _IM_SESSIONS_CACHE[cache_key] = {
                                **cached_snap,
                                "db_sig": stamped_sig,
                                "max_rid": cur_max_rid,
                                "im_sources": cur_im_sources_cache,
                                "im_src_sig": cur_im_sig_cache,
                            }
                        _IM_SESSIONS_BUILD_GEN += 1
                        if is_stale_im:
                            _schedule_im_sessions_refresh(db_path, cache_key, bucket_src)
                        return by_key_kept
                    prev_im_priv: dict[tuple[str, str], int] = {
                        (s, pt): cnt for s, pt, cnt, _, _ in prev_im_sig
                    }
                    cur_im_priv: dict[tuple[str, str], int] = {
                        (s, pt): cnt for s, pt, cnt, _, _ in cur_im_sig_cache
                    }
                    im_monotonic = all(cur_im_priv.get(k, 0) >= n for k, n in prev_im_priv.items())
                    im_delta_cnt = sum(cur_im_priv.values()) - sum(prev_im_priv.values())
                    rid_span = cur_max_rid - prev_max_rid_cached
                    if (
                        prev_max_rid_cached > 0
                        and im_monotonic
                        and 0 < im_delta_cnt <= _IM_SESSIONS_MAX_DELTA_ROWS
                        and 0 < rid_span <= 10_000
                        and cur_im_sources_cache
                    ):
                        delta_base = {k: dict(v) for k, v in cached_snap["by_key"].items()}
                        prev_max_rid = prev_max_rid_cached
                        built_at = prev_built_at
                        stale_refresh = is_stale_im
                        im_delta_sources = None if bucket_src else cur_im_sources_cache

            agg_sql_tmpl = """SELECT json_extract(event_json, '$.context.session_id') AS sid,
                          source,
                          MAX(CASE WHEN connector LIKE '%notification%' THEN json_extract(event_json, '$.context.session_name') END) AS sname_notif,
                          MAX(CASE WHEN connector NOT LIKE '%ocr%' THEN json_extract(event_json, '$.context.session_name') END) AS sname_non_ocr,
                          MAX(json_extract(event_json, '$.context.session_name')) AS sname_any,
                          MAX(connector) AS connector,
                          MAX(CASE WHEN json_extract(event_json, '$.context.is_group') IN (1, 'true', 'True') THEN 1 ELSE 0 END) AS is_group,
                          MAX(CASE WHEN project IS NOT NULL AND project != '' THEN project END) AS project,
                          SUM(CASE WHEN privacy_tier = 'shareable' THEN 1 ELSE 0 END) AS shareable_cnt,
                          SUM(CASE WHEN privacy_tier = 'redacted' THEN 1 ELSE 0 END) AS redacted_cnt,
                          COUNT(*) AS message_count,
                          MAX(t_start) AS last_t_start
                   FROM raw_events {index_hint}
                   WHERE {rowid_prefix}deleted = 0
                     {where_src_clause}
                     AND kind NOT IN ('moment_post', 'article_read', 'favorite_item', 'channel_video', 'miniprogram_view')
                     {sid_pred_clause}
                     AND json_extract(event_json, '$.context.article_id') IS NULL
                   GROUP BY {group_by_clause}"""

            default_sid_pred = (
                "AND json_extract(event_json, '$.context.session_id') IS NOT NULL\n"
                "                     AND json_extract(event_json, '$.context.session_id') != ''"
            )
            str_seek_sid_pred = "AND json_extract(event_json, '$.context.session_id') > ''"

            if delta_base is not None:
                # Force INTEGER PRIMARY KEY seek (`rowid > ?`) via `NOT INDEXED`; otherwise SQLite's
                # planner chooses `SCAN raw_events USING INDEX idx_raw_source_session` across 300k+ rows!
                if im_delta_sources:
                    ph_delta = ",".join("?" for _ in im_delta_sources)
                    delta_where = f"AND source IN ({ph_delta})"
                    delta_params: list[Any] = [prev_max_rid, *im_delta_sources]
                else:
                    delta_where = where_src_delta
                    delta_params = [prev_max_rid, *params]
                rows = active_conn.execute(
                    agg_sql_tmpl.format(
                        index_hint="NOT INDEXED",
                        rowid_prefix="rowid > ? AND ",
                        where_src_clause=delta_where,
                        sid_pred_clause=default_sid_pred,
                        group_by_clause="sid, source",
                    ),
                    delta_params,
                ).fetchall()
                by_key = delta_base
                for r in rows:
                    _merge_im_session_row(by_key, r)
            else:
                by_key = {}
                if bucket_src:
                    rows = active_conn.execute(
                        agg_sql_tmpl.format(
                            index_hint="",
                            rowid_prefix="",
                            where_src_clause=where_src,
                            sid_pred_clause=default_sid_pred,
                            group_by_clause="source, sid",
                        ),
                        params,
                    ).fetchall()
                    for r in rows:
                        _merge_im_session_row(by_key, r)
                else:
                    # Reuse already-discovered active non-core sources with session_id rows so SQLite uses
                    # `SEARCH raw_events USING INDEX idx_raw_source_session` instead of scanning all 850k+ rows.
                    for chunk_start in range(0, len(cur_str_s), 400):
                        chunk = cur_str_s[chunk_start : chunk_start + 400]
                        ph = ",".join("?" for _ in chunk)
                        rows = active_conn.execute(
                            agg_sql_tmpl.format(
                                index_hint="",
                                rowid_prefix="",
                                where_src_clause=f"AND source IN ({ph})",
                                sid_pred_clause=str_seek_sid_pred,
                                group_by_clause="source, sid",
                            ),
                            chunk,
                        ).fetchall()
                        for r in rows:
                            _merge_im_session_row(by_key, r)
                    for chunk_start in range(0, len(cur_mix_s), 400):
                        chunk = cur_mix_s[chunk_start : chunk_start + 400]
                        ph = ",".join("?" for _ in chunk)
                        rows = active_conn.execute(
                            agg_sql_tmpl.format(
                                index_hint="",
                                rowid_prefix="",
                                where_src_clause=f"AND source IN ({ph})",
                                sid_pred_clause=default_sid_pred,
                                group_by_clause="source, sid",
                            ),
                            chunk,
                        ).fetchall()
                        for r in rows:
                            _merge_im_session_row(by_key, r)
                built_at = time.monotonic()
                stale_refresh = False

            if inode is not None:
                db_sig_after = _probe_db_data_version(db_path) if not caller_in_tx else None
                stamped_sig = (
                    db_sig_after
                    if (db_sig_cur is not None and db_sig_after == db_sig_cur and not caller_in_tx)
                    else None
                )
                with _IM_SESSIONS_CACHE_LOCK:
                    _IM_SESSIONS_CACHE[cache_key] = {
                        "inode": inode,
                        "db_sig": stamped_sig,
                        "max_rid": cur_max_rid,
                        "built_at": built_at,
                        "by_key": by_key,
                        "im_sources": cur_im_sources_cache,
                        "im_src_sig": cur_im_sig_cache,
                    }
                _IM_SESSIONS_BUILD_GEN += 1
            if stale_refresh:
                _schedule_im_sessions_refresh(db_path, cache_key, bucket_src)
            return by_key
    finally:
        if owned_conn:
            active_conn.close()


def _list_im_sessions(
    db_path: Path,
    *,
    allowlist: dict[str, Any] | None = None,
    source_filter: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    display_map = (allowlist or {}).get("session_display_names") or {}
    by_key = _get_im_sessions_by_key(db_path, source_filter=source_filter, conn=conn)
    return _materialize_im_sessions(by_key, display_map, source_filter=source_filter)


class _ProcTaskInfo(ctypes.Structure):
    """macOS <sys/proc_info.h> struct proc_taskinfo (96 bytes on arm64/x86_64)."""

    _fields_ = [
        ("pti_virtual_size", ctypes.c_uint64),
        ("pti_resident_size", ctypes.c_uint64),
        ("pti_total_user", ctypes.c_uint64),
        ("pti_total_system", ctypes.c_uint64),
        ("pti_threads_user", ctypes.c_uint64),
        ("pti_threads_system", ctypes.c_uint64),
        ("pti_policy", ctypes.c_int32),
        ("pti_faults", ctypes.c_int32),
        ("pti_pageins", ctypes.c_int32),
        ("pti_cow_faults", ctypes.c_int32),
        ("pti_messages_sent", ctypes.c_int32),
        ("pti_messages_received", ctypes.c_int32),
        ("pti_syscalls_mach", ctypes.c_int32),
        ("pti_syscalls_unix", ctypes.c_int32),
        ("pti_csw", ctypes.c_int32),
        ("pti_threadnum", ctypes.c_int32),
        ("pti_numrunning", ctypes.c_int32),
        ("pti_priority", ctypes.c_int32),
    ]


class _MachTimebaseInfo(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


class _DarwinLibProcSampler:
    """Zero-fork macOS per-PID CPU% & RSS sampler via libSystem proc_pidinfo (~0.01ms/PID)."""

    _PROC_PIDTASKINFO = 4

    def __init__(self) -> None:
        self.available = False
        self._lib: Any = None
        self._numer = 1
        self._denom = 1
        self._lock = threading.Lock()
        # pid -> (monotonic_ts, cpu_ns, last_cpu_pct)
        self._prev: dict[int, tuple[float, int, float]] = {}
        if platform.system().lower() != "darwin":
            return
        try:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
            lib.proc_pidinfo.restype = ctypes.c_int
            lib.mach_timebase_info.argtypes = [ctypes.POINTER(_MachTimebaseInfo)]
            lib.mach_timebase_info.restype = ctypes.c_int
            tb = _MachTimebaseInfo()
            if lib.mach_timebase_info(ctypes.byref(tb)) == 0 and tb.denom > 0:
                self._numer = int(tb.numer)
                self._denom = int(tb.denom)
            self._lib = lib
            self.available = True
        except Exception:
            self.available = False

    def _raw_read(self, pid: int) -> tuple[int, float] | None:
        if not self.available or pid <= 0:
            return None
        info = _ProcTaskInfo()
        size = ctypes.sizeof(info)
        try:
            ret = self._lib.proc_pidinfo(int(pid), self._PROC_PIDTASKINFO, 0, ctypes.byref(info), size)
        except Exception:
            return None
        if ret != size:
            return None
        cpu_ns = int((int(info.pti_total_user) + int(info.pti_total_system)) * self._numer // self._denom)
        rss_mb = float(info.pti_resident_size) / (1024.0 * 1024.0)
        return cpu_ns, rss_mb

    def seed(self, pid: int, initial_cpu_pct: float, now_t: float | None = None) -> None:
        """Seed baseline CPU counter after a `ps` discovery pass without losing first-sample CPU%."""
        raw = self._raw_read(pid)
        if raw is None:
            return
        cpu_ns, _ = raw
        t = time.monotonic() if now_t is None else now_t
        with self._lock:
            if pid not in self._prev:
                self._prev[pid] = (t, cpu_ns, max(0.0, float(initial_cpu_pct)))

    def sample_status(self, pid: int, fallback_cpu_pct: float = 0.0) -> tuple[str, float, float]:
        """Return (status, cpu_pct, rss_mb) where status is 'ok', 'inaccessible', or 'dead'."""
        raw = self._raw_read(pid)
        if raw is None:
            # Distinguish genuinely dead process (ESRCH) from live inaccessible process (EPERM).
            if pid > 0:
                try:
                    os.kill(int(pid), 0)
                    return "inaccessible", 0.0, 0.0
                except ProcessLookupError:
                    pass
                except PermissionError:
                    return "inaccessible", 0.0, 0.0
                except OSError as exc:
                    if exc.errno == errno.EPERM:
                        return "inaccessible", 0.0, 0.0
            with self._lock:
                self._prev.pop(pid, None)
            return "dead", 0.0, 0.0
        cpu_ns, rss_mb = raw
        now_t = time.monotonic()
        max_cpu_pct = float(max(os.cpu_count() or 8, 8) * 100)
        with self._lock:
            prev = self._prev.get(pid)
            if prev is None:
                pct = max(0.0, float(fallback_cpu_pct))
                self._prev[pid] = (now_t, cpu_ns, pct)
            else:
                prev_t, prev_ns, prev_pct = prev
                dt = now_t - prev_t
                if dt >= 0.4 and cpu_ns >= prev_ns:
                    pct = max(0.0, min(max_cpu_pct, ((cpu_ns - prev_ns) / (dt * 1e9)) * 100.0))
                    self._prev[pid] = (now_t, cpu_ns, pct)
                elif cpu_ns < prev_ns:
                    # PID reused by OS
                    pct = max(0.0, float(fallback_cpu_pct))
                    self._prev[pid] = (now_t, cpu_ns, pct)
                else:
                    pct = prev_pct
            if len(self._prev) > 128:
                cutoff = now_t - 300.0
                for k in [k for k, v in self._prev.items() if v[0] < cutoff]:
                    self._prev.pop(k, None)
        return "ok", pct, rss_mb

    def sample(self, pid: int, fallback_cpu_pct: float = 0.0) -> tuple[float, float] | None:
        """Return (cpu_pct, rss_mb) for `pid`, or None if process is gone/inaccessible."""
        status, pct, rss_mb = self.sample_status(pid, fallback_cpu_pct=fallback_cpu_pct)
        if status != "ok":
            return None
        return pct, rss_mb


_VALID_PRIVACY_TIERS = frozenset({"local_only", "redacted", "shareable"})


def _raw_row_has_secret_lock(row: Any, *, include_individual: bool = False) -> bool:
    """Always enforce the credential firewall. Broad source grants also respect per-item limits."""
    try:
        payload = json.loads(row["event_json"])
        privacy = payload.get("privacy") or {}
        if include_individual and privacy_is_locked(privacy):
            return True
        if any(str(t).casefold() in HARD_SECRET_PII_TAGS for t in privacy.get("pii_tags") or []):
            return True
    except (TypeError, ValueError, KeyError, AttributeError):
        return True
    row_cols = set(row.keys())
    text_parts = [
        str(row["title"] or "") if "title" in row_cols else "",
        str(row["body_text"] or "") if "body_text" in row_cols else "",
    ]
    return bool(detect_secrets("\n".join(text_parts)))


def build_channels_and_vault_router(
    root: Path,
    store: HubStore,
    *,
    plugin_mgr: PluginManager | None = None,
    vault_clipboard_backend: Any = None,
    vault_http_transport: Any = None,
    vault_allow_insecure_http_for_test: bool = False,
    vault_allow_private_network_for_test: bool = False,
) -> APIRouter:
    """Build `/api/channels/*`, `/api/plugins/*`, `/api/agents/*`, `/api/vault/*`, and `/api/v2/*` routes."""
    router = APIRouter()
    vault_dir_path = default_vault_dir(root)
    vault = VaultStore(vault_dir_path)
    ext_pairing_path = vault_dir_path / "extension_pairing.json"
    ext_pair_lock = threading.Lock()
    ext_pair_pending: dict[str, dict[str, Any]] = {}
    ext_activity: dict[str, Any] = {"last_seen_ms": 0, "origin": ""}
    _EXTENSION_ONLINE_WINDOW_MS = 900_000
    _EXT_ORIGIN_RE = re.compile(r"^(?:chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+)$", re.IGNORECASE)

    # Liveness is a transient signal only. Never grant access or imply Vault pairing.
    browser_last_contact = 0

    def _note_browser_contact(request: Request) -> None:
        nonlocal browser_last_contact
        # Privileged MV3 GETs can omit Origin. A non-simple header distinguishes
        # that signal from a navigation or simple cross-site GET. This is not auth.
        origin = request.headers.get("origin")
        tagged = (
            origin is None and request.url.path == "/api/v2/health"
            and request.headers.get("x-rawmemory-client") == "browser-mv3"
        )
        if tagged or _EXT_ORIGIN_RE.fullmatch(origin or ""):
            with ext_pair_lock:
                browser_last_contact = now_ms()

    def _mark_extension_seen(origin: str) -> None:
        clean_origin = (origin or "").strip().lower()
        if not clean_origin:
            return
        now_val = now_ms()
        with ext_pair_lock:
            ext_activity["last_seen_ms"] = now_val
            ext_activity["origin"] = clean_origin

    def _note_paired_extension_activity(request: Request) -> None:
        origin_hdr = (request.headers.get("origin") or "").strip()
        if not origin_hdr or not origin_hdr.lower().startswith(_EXT_ORIGIN_PREFIXES):
            return
        pairing = _load_extension_pairing()
        if pairing.get("paired") and origin_hdr.lower() == str(pairing.get("extension_origin") or "").lower():
            _mark_extension_seen(origin_hdr)

    def _extension_autofill_status() -> dict[str, Any]:
        pairing = _load_extension_pairing()
        paired = bool(pairing.get("paired"))
        paired_origin = str(pairing.get("extension_origin") or "").strip().lower()
        now_val = now_ms()
        with ext_pair_lock:
            last_seen = int(ext_activity.get("last_seen_ms") or 0)
            seen_origin = str(ext_activity.get("origin") or "").strip().lower()
        origin_matches = bool(paired and paired_origin and seen_origin == paired_origin)
        online = bool(
            origin_matches
            and last_seen > 0
            and (now_val - last_seen) <= _EXTENSION_ONLINE_WINDOW_MS
        )
        return {
            "extension_paired": paired,
            "extension_online": online,
            "extension_last_seen_ms": last_seen if origin_matches else 0,
        }

    def _load_extension_pairing() -> dict[str, Any]:
        data, corrupt = read_json_dict_safe(ext_pairing_path)
        if corrupt or not data or not data.get("paired"):
            return {"paired": False}
        origin = str(data.get("extension_origin") or "").strip()
        tok_hash = str(data.get("token_sha256") or "").strip()
        if not origin or not _EXT_ORIGIN_RE.match(origin) or len(tok_hash) != 64:
            return {"paired": False}
        return {
            "paired": True,
            "extension_origin": origin,
            "label": str(data.get("label") or "Read for Agent"),
            "token_sha256": tok_hash,
            "paired_at": int(data.get("paired_at") or 0),
        }

    def _prune_pending_pairs_locked(now_val: int) -> None:
        stale = [k for k, v in ext_pair_pending.items() if int(v.get("expires_at") or 0) <= now_val]
        for k in stale:
            ext_pair_pending.pop(k, None)

    def _list_pending_extension_pairs() -> list[dict[str, Any]]:
        now_val = now_ms()
        with ext_pair_lock:
            _prune_pending_pairs_locked(now_val)
            return [
                {
                    "pair_id": v["pair_id"],
                    "extension_origin": v["extension_origin"],
                    "label": v["label"],
                    "status": v["status"],
                    "created_at": v["created_at"],
                    "expires_at": v["expires_at"],
                }
                for v in ext_pair_pending.values()
                if v.get("status") == "pending"
            ]

    def _verify_paired_extension(request: Request) -> str:
        origin_hdr = (request.headers.get("origin") or "").strip()
        if not origin_hdr or not _EXT_ORIGIN_RE.match(origin_hdr):
            raise HTTPException(
                status_code=403,
                detail="Pending blind grant pull requires a verified browser extension Origin header (use /grants/redeem with grant_token otherwise)",
            )
        pairing = _load_extension_pairing()
        if not pairing.get("paired"):
            raise HTTPException(
                status_code=403,
                detail="Browser extension is not paired with Raw Memory Vault (pairing_required). Click '授权自动填表' in Read for Agent.",
            )
        if origin_hdr.lower() != str(pairing["extension_origin"]).lower():
            raise HTTPException(
                status_code=403,
                detail="Unrecognized browser extension Origin (does not match paired Read for Agent extension; pairing_required).",
            )
        raw_tok = (request.headers.get("x-rawmemory-extension-token") or "").strip()
        if not raw_tok:
            raise HTTPException(
                status_code=403,
                detail="Missing X-RawMemory-Extension-Token header for paired browser extension (pairing_required).",
            )
        got_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(got_hash, str(pairing["token_sha256"])):
            raise HTTPException(
                status_code=403,
                detail="Invalid X-RawMemory-Extension-Token header (pairing_required).",
            )
        _mark_extension_seen(origin_hdr)
        return origin_hdr
    broker = VaultApprovalBroker(
        vault,
        clipboard_backend=vault_clipboard_backend,
        http_transport=vault_http_transport,
        allow_insecure_http_for_test=vault_allow_insecure_http_for_test,
        allow_private_network_for_test=vault_allow_private_network_for_test,
    )
    plugin_mgr = plugin_mgr if plugin_mgr is not None else PluginManager(root)
    inbox_dir = default_chat_inbox_dir(root)
    allowlist_path = inbox_dir / "chat_allowlist.json"
    browser_cfg_path = default_browser_config_path(root)
    # Ensure covering partial indexes exist so pulse / channel inventory / feed queries never full-scan table pages.
    with contextlib.suppress(Exception), store._tx(True) as idx_conn:
        idx_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_source_time_privacy "
            "ON raw_events(source, t_start, privacy_tier) WHERE deleted = 0"
        )
        idx_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_time_source "
            "ON raw_events(t_start, source) WHERE deleted = 0"
        )
        idx_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_feed_kind_time "
            f"ON raw_events(t_start DESC, kind) WHERE deleted = 0 AND kind IN {_CONNECTOR_FEED_KINDS_SQL}"
        )
        idx_conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_raw_active_browser_breakdown_cov "
            "ON raw_events(source, kind, connector, t_start, body_char_len) "
            "WHERE deleted = 0 AND source = 'browser'"
        )
        idx_conn.execute("DROP INDEX IF EXISTS idx_raw_active_browser_breakdown")
    _schedule_background_cache_warmup(root, allowlist_path)

    # In-memory-only unlock state; NEVER persisted to disk.
    # `blind_passphrase` is strictly isolated for non-plaintext T3 blind delegation even while Vault UI stays locked.
    session_state: dict[str, Any] = {
        "passphrase": None,
        "owner_token": None,
        "blind_passphrase": None,
        "blind_disarmed_by_owner": False,
        "last_active": 0.0,
    }
    _DISCOVERY_TOKEN_TTL_SEC = 600.0
    _DISCOVERY_TOKEN_MAX_ENTRIES = 256
    discovery_tokens_lock = threading.RLock()
    discovery_tokens: dict[str, dict[str, Any]] = {}

    def _clear_discovery_tokens() -> dict[str, int]:
        with discovery_tokens_lock:
            cleared = len(discovery_tokens)
            discovery_tokens.clear()
        return {"cleared_discovery_tokens": cleared}

    vault.register_lock_callback(_clear_discovery_tokens)
    doctors_cache: dict[str, Any] = {
        "data": None,
        "lock": threading.Lock(),
        "inflight": set(),
        "latest": {},
        "key_ts": {},
        "key_gen": {},
    }
    disk_cache: dict[str, Any] = {
        "ts": 0.0,
        "non_db": None,  # (core_non_db_b, models_b, inbox_b, other_b)
        "lock": threading.Lock(),
        "scanning": False,
    }
    # Separate persistent read-only SQLite pools so slow /api/channels/status NEVER blocks
    # /api/menubar/pulse or /api/plugins (inventory_ro_db is strictly isolated from IM session rebuilds).
    pulse_ro_db: dict[str, Any] = {
        "lock": threading.Lock(),
        "state_lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
        "gen": 0,
        "dirty_sources": set(),
        "force_full": False,
    }
    inventory_ro_db: dict[str, Any] = {
        "lock": threading.Lock(),
        "state_lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
        "data_inode": None,
        "max_rowid": 0,
        "local_only_del_cnt": None,
        "change_seq": None,
        "full_reconciled_at": 0.0,
        "gen": 0,
        "dirty_sources": set(),
        "force_full": False,
    }
    channels_ro_db: dict[str, Any] = {
        "lock": threading.Lock(),
        "state_lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
        "inv_key": None,
        "inv_data": None,
        "im_by_key_sig": None,
        "im_by_key": None,
        "browser_cc_seq": None,
        "browser_max_rowid": 0,
        "recomputing": False,
    }
    known_sessions_ro_db: dict[str, Any] = {
        "lock": threading.Lock(),
        "state_lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
        "max_rid": 0,
        "src_sig": (),
        "built_at": 0.0,
        "recomputing": False,
        "dirty": False,
        "ttl_s": 300.0,
    }
    warehouse_ro_db: dict[str, Any] = {
        "lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_data": None,
    }
    warehouse_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "stop_event": threading.Event(),
        "sig": None,
        "payload": None,
        "status_payload": None,
        "built_at": 0.0,
        "last_bg_at": 0.0,
        "gen": 0,
        "config_dirty": False,
        "refreshing": False,
        "bg_thread": None,
        "warmup_thread": None,
        "fresh_ttl_s": 60.0,
        "bg_cooldown_s": 1.5,
    }
    voice_backfill_state: dict[str, Any] = {
        "lock": threading.Lock(),
        "stop_event": threading.Event(),
        "pause_event": threading.Event(),
        "cancel_event": threading.Event(),
        "run_id": 0,
        "thread": None,
        "running": False,
        "paused": False,
        "mode": "idle",
        "processed": 0,
        "requested": 0,
        "remaining_historical": 0,
        "remaining_recent": 0,
        "batch_size": 12,
        "last_error": "",
        "started_at_ms": 0,
        "updated_at_ms": 0,
    }
    health_ro_db: dict[str, Any] = {
        "lock": threading.Lock(),
        "state_lock": threading.Lock(),
        "conn": None,
        "inode": None,
        "cache_key": None,
        "cache_disk_sig": None,
        "cache_data": None,
        "cache_ts": 0.0,
        "recomputing": False,
    }
    _context_health_ttl_s = 30.0
    plugin_meta_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "key": None,
        "labels": {},
        "enabled_count": 0,
        "daemon_specs": [],
    }
    agents_status_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "ts": 0.0,
        "gen": 0,
        "refreshing": False,
        "refresh_ev": None,
        "workbench_url": None,
        "data": None,
    }
    remote_mcp_pulse_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "state_sig": None,
        "state": {},
        "grants_sig": None,
        "grants": [],
    }
    proc_topo_cache: dict[str, Any] = {
        "lock": threading.Lock(),
        "ts": 0.0,
        "gen": 0,
        "refreshing": False,
        "core_pids": set(),
        "mcp_by_client": {},  # client_id -> list[int]
        "plugin_pids": {},  # plugin_id -> set[int]
        "ps_fallback": {},  # pid -> (cpu_pct, rss_mb)
    }
    libproc_sampler = _DarwinLibProcSampler()

    def _invalidate_agents_cache() -> None:
        with agents_status_cache["lock"]:
            agents_status_cache["ts"] = 0.0
            agents_status_cache["gen"] = int(agents_status_cache["gen"]) + 1

    def _invalidate_proc_topo_cache() -> None:
        with proc_topo_cache["lock"]:
            proc_topo_cache["ts"] = 0.0
            proc_topo_cache["gen"] = int(proc_topo_cache["gen"]) + 1

    def _invalidate_context_health_cache() -> None:
        with health_ro_db["state_lock"]:
            health_ro_db["cache_key"] = None
            health_ro_db["cache_disk_sig"] = None
            health_ro_db["cache_data"] = None
            health_ro_db["cache_ts"] = 0.0
        inv_raw = getattr(store, "_invalidate_raw_health_cache", None)
        if callable(inv_raw):
            inv_raw()

    def _context_health_disk_sig() -> tuple[Any, ...]:
        pdir = plugin_mgr.plugins_dir
        state_file = plugin_mgr.state_path
        try:
            pdir_sig = int(pdir.stat().st_mtime_ns) if pdir.is_dir() else 0
        except OSError:
            pdir_sig = 0
        try:
            pst = state_file.stat() if state_file.is_file() else None
            st_sig = (int(pst.st_mtime_ns), int(pst.st_size)) if pst is not None else (0, 0)
        except OSError:
            st_sig = (0, 0)
        manifest_sigs: list[tuple[str, int, int, int, int]] = []
        state_root = plugin_mgr.plugin_state_root
        if pdir.is_dir():
            with contextlib.suppress(OSError):
                for entry in sorted(pdir.iterdir()):
                    if not entry.is_dir() or entry.name.startswith("."):
                        continue
                    mp = entry / "manifest.json"
                    with contextlib.suppress(OSError):
                        if mp.is_file():
                            pid_f = entry / ".daemon.pid"
                            pid_mt = 0
                            pid_sz = 0
                            if pid_f.is_file():
                                pst_pid = pid_f.stat()
                                pid_mt = int(pst_pid.st_mtime_ns)
                                pid_sz = int(pst_pid.st_size)
                            dh_f = state_root / entry.name / "daemon_health.json"
                            dh_mt = int(dh_f.stat().st_mtime_ns) if dh_f.is_file() else 0
                            manifest_sigs.append(
                                (entry.name, int(mp.stat().st_mtime_ns), pid_mt, pid_sz, dh_mt)
                            )
        pause_f = root / "privacy_pause.json"
        try:
            pause_st = pause_f.stat() if pause_f.is_file() else None
            pause_sig = (int(pause_st.st_mtime_ns), int(pause_st.st_size)) if pause_st is not None else (0, 0)
        except OSError:
            pause_sig = (0, 0)
        md_root = store.markdown.root
        mem_md = md_root / "MEMORY.md"
        mem_dir = md_root / "memories"
        try:
            mst = mem_md.stat() if mem_md.is_file() else None
            mem_md_sig = (int(mst.st_mtime_ns), int(mst.st_size)) if mst is not None else (0, 0)
        except OSError:
            mem_md_sig = (0, 0)
        try:
            mem_dir_sig = int(mem_dir.stat().st_mtime_ns) if mem_dir.is_dir() else 0
        except OSError:
            mem_dir_sig = 0
        return (pdir_sig, st_sig, tuple(manifest_sigs), pause_sig, mem_md_sig, mem_dir_sig)

    def _invalidate_warehouse_cache(*, hard: bool = False) -> None:
        """Invalidate warehouse cache.

        `hard=True` (explicit user config/plugin/allowlist change) forces synchronous recompute on the next read.
        `hard=False` (background collector event write) keeps the cached payload warm for <20ms SWR while
        marking the DB signature stale so the next read triggers a single-flight background refresh.
        """
        with warehouse_cache["lock"]:
            warehouse_cache["sig"] = None
            if hard:
                warehouse_cache["gen"] = int(warehouse_cache["gen"]) + 1
                warehouse_cache["config_dirty"] = True
                warehouse_cache["last_bg_at"] = 0.0

    def _invalidate_plugin_caches(*, invalidate_procs: bool = False) -> None:
        with plugin_meta_cache["lock"]:
            plugin_meta_cache["key"] = None
        _invalidate_context_health_cache()
        _invalidate_warehouse_cache(hard=True)
        if invalidate_procs:
            _invalidate_proc_topo_cache()

    def _invalidate_inventory_cache(
        *,
        sources: set[str] | None = None,
        updated_sources: set[str] | None = None,
        has_updates_or_deletes: bool = True,
    ) -> None:
        with inventory_ro_db["state_lock"]:
            inventory_ro_db["gen"] = int(inventory_ro_db["gen"]) + 1
            inventory_ro_db["cache_key"] = None
            if not has_updates_or_deletes:
                return
            dirty_set = updated_sources if updated_sources is not None else sources
            if dirty_set is None:
                inventory_ro_db["force_full"] = True
                inventory_ro_db["dirty_sources"].clear()
            elif dirty_set:
                inventory_ro_db["dirty_sources"].update(dirty_set)
        if dirty_set is None or "browser" in dirty_set:
            with channels_ro_db["state_lock"]:
                channels_ro_db["browser_cc_seq"] = None
                channels_ro_db["browser_max_rowid"] = 0
        _invalidate_global_inventory_cache(root / "hub.sqlite3")

    def _invalidate_pulse_cache(
        *,
        sources: set[str] | None = None,
        updated_sources: set[str] | None = None,
        has_updates_or_deletes: bool = True,
    ) -> None:
        with pulse_ro_db["state_lock"]:
            pulse_ro_db["gen"] = int(pulse_ro_db["gen"]) + 1
            pulse_ro_db["cache_key"] = None
            if not has_updates_or_deletes:
                return
            dirty_set = updated_sources if updated_sources is not None else sources
            if dirty_set is None:
                pulse_ro_db["force_full"] = True
                pulse_ro_db["dirty_sources"].clear()
            elif dirty_set:
                pulse_ro_db["dirty_sources"].update(dirty_set)

    def _get_cached_im_sources() -> set[str]:
        """Return currently known IM session source namespaces from in-memory caches (zero SQLite I/O)."""
        out: set[str] = set()
        with known_sessions_ro_db["state_lock"]:
            kd = known_sessions_ro_db["cache_data"]
            if isinstance(kd, dict):
                out.update(src for _, src in kd)
        db_path = root / "hub.sqlite3"
        try:
            ck = (str(db_path.resolve()) if db_path.exists() else str(db_path), "")
        except OSError:
            ck = (str(db_path), "")
        with _IM_SESSIONS_CACHE_LOCK:
            cached = _IM_SESSIONS_CACHE.get(ck)
            if isinstance(cached, dict):
                by_k = cached.get("by_key")
                if isinstance(by_k, dict):
                    out.update(src for _, src in by_k)
        return out

    def _invalidate_known_sessions_cache(*, clear_global: bool = True) -> None:
        if clear_global:
            _invalidate_im_sessions_cache(root / "hub.sqlite3")
        with channels_ro_db["state_lock"]:
            channels_ro_db["im_by_key_sig"] = None
            channels_ro_db["im_seed"] = None
        with known_sessions_ro_db["state_lock"]:
            known_sessions_ro_db["cache_key"] = None
            known_sessions_ro_db["dirty"] = True
            known_sessions_ro_db["built_at"] = 0.0

    def _invalidate_doctors(*keys: str) -> None:
        with doctors_cache["lock"]:
            targets = list(keys) if keys else ["browser", "window", "chat", "clipcontext", "audio", "ai_chat"]
            for k in targets:
                doctors_cache["key_ts"][k] = 0.0
                doctors_cache["key_gen"][k] = int(doctors_cache["key_gen"].get(k, 0)) + 1
        if not keys or "chat" in keys:
            _invalidate_known_sessions_cache(clear_global=True)
            _invalidate_connector_feeds_cache(root / "hub.sqlite3")
            with channels_ro_db["state_lock"]:
                channels_ro_db["cache_key"] = None
                channels_ro_db["inv_key"] = None
            _invalidate_inventory_cache(sources=None, has_updates_or_deletes=True)
            _invalidate_pulse_cache(sources=None, has_updates_or_deletes=True)
        if not keys or "ai_chat" in keys:
            _invalidate_ai_chat_cache(root / "hub.sqlite3")
        _invalidate_context_health_cache()
        _invalidate_warehouse_cache(hard=True)

    def _audio_terminal_source_keys() -> set[str]:
        """Return read-only set of terminal audio checkpoint keys (already ingested/silent/deduped)."""
        terminal: set[str] = set()
        with contextlib.suppress(Exception):
            for cp in store.list_collector_checkpoints("audio"):
                cursor = cp.get("cursor") if isinstance(cp, dict) else None
                if not isinstance(cursor, dict):
                    continue
                if (
                    cursor.get("has_transcript") in (True, False)
                    or cursor.get("skipped") == "silence_vad"
                    or cursor.get("dedup_superseded_by")
                ):
                    sk = str(cp.get("source_key") or "").strip()
                    if sk:
                        terminal.add(sk)
        return terminal

    def _scan_voice_icloud_pending_counts() -> tuple[int, int]:
        """Read-only scan returning `(remaining_recent, remaining_historical)` across iCloud Recordings."""
        policy = load_audio_icloud_config(data_dir=root)
        win_days = max(1, int(policy.get("recent_window_days") or 7))
        terminal_keys = _audio_terminal_source_keys()
        recent_rem = 0
        hist_rem = 0
        for ic_dir in discover_audio_paths().icloud_recordings_dirs:
            if ic_dir.is_dir() and not ic_dir.is_symlink():
                _, inv = recording_inventory(
                    ic_dir,
                    recent_window_days=win_days,
                    terminal_source_keys=terminal_keys,
                )
                recent_rem += int(inv.get("recent_pending_download") or 0)
                hist_rem += int(inv.get("historical_pending_download") or 0)
        return recent_rem, hist_rem

    def _voice_backfill_snapshot_locked() -> dict[str, Any]:
        return {
            "running": bool(voice_backfill_state["running"]),
            "paused": bool(voice_backfill_state["paused"]),
            "mode": str(voice_backfill_state["mode"] or "idle"),
            "processed": int(voice_backfill_state["processed"]),
            "requested": int(voice_backfill_state["requested"]),
            "remaining_historical": int(voice_backfill_state["remaining_historical"]),
            "remaining_recent": int(voice_backfill_state["remaining_recent"]),
            "batch_size": int(voice_backfill_state["batch_size"]),
            "last_error": str(voice_backfill_state["last_error"] or ""),
            "started_at_ms": int(voice_backfill_state["started_at_ms"]),
            "updated_at_ms": int(voice_backfill_state["updated_at_ms"]),
        }

    def _voice_backfill_snapshot(*, refresh_counts: bool = False) -> dict[str, Any]:
        with voice_backfill_state["lock"]:
            is_running = bool(voice_backfill_state["running"])
        if refresh_counts and not is_running:
            with contextlib.suppress(Exception):
                rec_rem, hist_rem = _scan_voice_icloud_pending_counts()
                with voice_backfill_state["lock"]:
                    if not voice_backfill_state["running"]:
                        voice_backfill_state["remaining_recent"] = rec_rem
                        voice_backfill_state["remaining_historical"] = hist_rem
        with voice_backfill_state["lock"]:
            return _voice_backfill_snapshot_locked()

    def _start_voice_backfill(
        mode: Literal["recent", "historical_batch"],
        *,
        batch_size: int | None = None,
    ) -> dict[str, Any]:
        policy = load_audio_icloud_config(data_dir=root)
        default_batch = max(1, min(50, int(policy.get("max_downloads_per_sync") or 12)))
        eff_batch = max(1, min(50, int(batch_size))) if batch_size is not None else default_batch
        with voice_backfill_state["lock"]:
            if voice_backfill_state["running"]:
                return {**_voice_backfill_snapshot_locked(), "already_running": True}
            prev_thread = voice_backfill_state.get("thread")
        if isinstance(prev_thread, threading.Thread) and prev_thread.is_alive():
            prev_thread.join(timeout=0.5)
        with voice_backfill_state["lock"]:
            cur_thread = voice_backfill_state.get("thread")
            if voice_backfill_state["running"] or (
                isinstance(cur_thread, threading.Thread) and cur_thread.is_alive()
            ):
                return {**_voice_backfill_snapshot_locked(), "already_running": True, "busy": True}
            # Allocate fresh per-run pause/cancel events so any still-winding-down prior worker
            # keeps observing its own signaled events and never races with the new run.
            run_pause_ev = threading.Event()
            run_cancel_ev = threading.Event()
            my_run_id = int(voice_backfill_state["run_id"]) + 1
            voice_backfill_state["run_id"] = my_run_id
            voice_backfill_state["pause_event"] = run_pause_ev
            voice_backfill_state["cancel_event"] = run_cancel_ev
            voice_backfill_state["running"] = True
            voice_backfill_state["paused"] = False
            voice_backfill_state["mode"] = mode
            voice_backfill_state["processed"] = 0
            voice_backfill_state["requested"] = 0
            voice_backfill_state["batch_size"] = eff_batch
            voice_backfill_state["last_error"] = ""
            ts_now = now_ms()
            voice_backfill_state["started_at_ms"] = ts_now
            voice_backfill_state["updated_at_ms"] = ts_now

        def _should_stop(deadline_mono: float) -> bool:
            return (
                voice_backfill_state["stop_event"].is_set()
                or run_pause_ev.is_set()
                or run_cancel_ev.is_set()
                or time.monotonic() >= deadline_mono
            )

        def _worker() -> None:
            deadline_mono = time.monotonic() + 45.0
            try:
                pol = load_audio_icloud_config(data_dir=root)
                win_days = max(1, int(pol.get("recent_window_days") or 7))
                if not _should_stop(deadline_mono):
                    col = AudioCollector(
                        data_dir=root,
                        auto_download_icloud=False,
                        max_segments_per_sync=eff_batch,
                    )
                    cps = HubCheckpointStore(store)
                    req_mode = "recent" if mode == "recent" else "historical"
                    req_res = col.request_icloud_download_batch(
                        cps,
                        mode=req_mode,
                        batch_size=eff_batch,
                        recent_window_days=win_days,
                        metadata_first=(mode == "historical_batch"),
                        stop_check=lambda: _should_stop(deadline_mono),
                    )
                    with voice_backfill_state["lock"]:
                        if int(voice_backfill_state["run_id"]) == my_run_id:
                            voice_backfill_state["requested"] += int(
                                req_res.get("segments_requested") or 0
                            )
                            voice_backfill_state["updated_at_ms"] = now_ms()
                if not _should_stop(deadline_mono):
                    col_sync = AudioCollector(
                        data_dir=root,
                        auto_download_icloud=False,
                        max_segments_per_sync=eff_batch,
                    )
                    rep = run_collector(
                        col_sync,
                        DirectHubSink(store),
                        HubCheckpointStore(store),
                        data_dir=root,
                    )
                    with voice_backfill_state["lock"]:
                        if int(voice_backfill_state["run_id"]) == my_run_id:
                            voice_backfill_state["processed"] += int(rep.created) + int(rep.updated)
                            voice_backfill_state["updated_at_ms"] = now_ms()
                with contextlib.suppress(Exception):
                    rec_rem, hist_rem = _scan_voice_icloud_pending_counts()
                    with voice_backfill_state["lock"]:
                        if int(voice_backfill_state["run_id"]) == my_run_id:
                            voice_backfill_state["remaining_recent"] = rec_rem
                            voice_backfill_state["remaining_historical"] = hist_rem
            except Exception as exc:  # noqa: BLE001
                with voice_backfill_state["lock"]:
                    if int(voice_backfill_state["run_id"]) == my_run_id:
                        voice_backfill_state["last_error"] = f"{type(exc).__name__}: {str(exc)[:180]}"
                        voice_backfill_state["updated_at_ms"] = now_ms()
            finally:
                with voice_backfill_state["lock"]:
                    if int(voice_backfill_state["run_id"]) == my_run_id:
                        voice_backfill_state["running"] = False
                        if run_cancel_ev.is_set():
                            voice_backfill_state["paused"] = False
                            voice_backfill_state["mode"] = "idle"
                        elif run_pause_ev.is_set():
                            voice_backfill_state["paused"] = True
                        voice_backfill_state["updated_at_ms"] = now_ms()
                    if voice_backfill_state["thread"] is threading.current_thread():
                        voice_backfill_state["thread"] = None
                _invalidate_doctors("audio")
                _invalidate_warehouse_cache(hard=True)

        t = threading.Thread(target=_worker, name="voice-icloud-backfill", daemon=True)
        with voice_backfill_state["lock"]:
            if int(voice_backfill_state["run_id"]) == my_run_id:
                voice_backfill_state["thread"] = t
        t.start()
        return {**_voice_backfill_snapshot(refresh_counts=False), "already_running": False}

    def _get_ro_conn_locked(
        ro_slot: dict[str, Any],
        db_path: Path,
    ) -> tuple[sqlite3.Connection | None, tuple[int, int, int] | None]:
        """Return (persistent read-only connection, (dev, ino, data_version)). Caller MUST hold ro_slot['lock']."""
        def _reset_slot_cache_state() -> None:
            state_lk = ro_slot.get("state_lock")
            ctx = state_lk if state_lk is not None else contextlib.nullcontext()
            with ctx:
                ro_slot["cache_key"] = None
                ro_slot["cache_data"] = None
                if "inv_key" in ro_slot:
                    ro_slot["inv_key"] = None
                    ro_slot["inv_data"] = None
                if "dirty" in ro_slot:
                    ro_slot["dirty"] = True
                    ro_slot["max_rid"] = 0
                    ro_slot["src_sig"] = ()
                    ro_slot["built_at"] = 0.0
                if "data_inode" in ro_slot:
                    ro_slot["data_inode"] = None
                    ro_slot["max_rowid"] = 0
                    ro_slot["full_reconciled_at"] = 0.0
                if "change_seq" in ro_slot:
                    ro_slot["change_seq"] = None
                if "local_only_del_cnt" in ro_slot:
                    ro_slot["local_only_del_cnt"] = None
                if "browser_cc_seq" in ro_slot:
                    ro_slot["browser_cc_seq"] = None
                if "browser_max_rowid" in ro_slot:
                    ro_slot["browser_max_rowid"] = 0
                if "cache_disk_sig" in ro_slot:
                    ro_slot["cache_disk_sig"] = None
                if "dirty_sources" in ro_slot:
                    ro_slot["dirty_sources"].clear()
                if "force_full" in ro_slot:
                    ro_slot["force_full"] = False

        try:
            st = db_path.stat()
            inode = (int(st.st_dev), int(st.st_ino))
        except OSError:
            if ro_slot["conn"] is not None:
                with contextlib.suppress(Exception):
                    ro_slot["conn"].close()
                ro_slot["conn"] = None
                ro_slot["inode"] = None
                _reset_slot_cache_state()
            return None, None

        conn: sqlite3.Connection | None = ro_slot["conn"]
        if conn is None or ro_slot["inode"] != inode:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
            _reset_slot_cache_state()
            try:
                conn = sqlite3.connect(
                    f"file:{db_path}?mode=ro",
                    uri=True,
                    check_same_thread=False,
                    isolation_level=None,
                    timeout=2.0,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON")
                conn.execute("PRAGMA busy_timeout = 2000")
                ro_slot["conn"] = conn
                ro_slot["inode"] = inode
            except sqlite3.Error:
                ro_slot["conn"] = None
                ro_slot["inode"] = None
                return None, None

        try:
            dv_row = conn.execute("PRAGMA data_version").fetchone()
            dv = int(dv_row[0]) if dv_row else 0
            return conn, (inode[0], inode[1], dv)
        except sqlite3.Error:
            with contextlib.suppress(Exception):
                conn.close()
            ro_slot["conn"] = None
            ro_slot["inode"] = None
            _reset_slot_cache_state()
            return None, None

    def _get_inventory_by_source_cached(
        db_path: Path,
        *,
        force_refresh: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Incremental, lock-isolated per-source event inventory shared by `/api/plugins`,
        `/api/channels/builtin-modules`, and `/api/channels/status`.

        Never contends on `channels_ro_db["lock"]` (IM session rebuilds), hits exact `PRAGMA data_version`
        in <0.05ms, merges append-only batches via `rowid > prev_max_rowid` in <1ms, and refreshes
        known updated sources (e.g. `dev.github`, `notes.obsidian`, `calendar.local`) via targeted
        covering-index seeks (`idx_raw_active_source_time_privacy`) in <0.5ms.
        """
        with inventory_ro_db["lock"]:
            conn, db_sig = _get_ro_conn_locked(inventory_ro_db, db_path)
            if conn is None or db_sig is None:
                return {}
            with inventory_ro_db["state_lock"]:
                start_gen = int(inventory_ro_db["gen"])
                cached_key = inventory_ro_db["cache_key"]
                prev_data = inventory_ro_db["cache_data"]
                prev_inode = inventory_ro_db["data_inode"]
                prev_max_rowid = int(inventory_ro_db["max_rowid"] or 0)
                prev_lo_del = inventory_ro_db["local_only_del_cnt"]
                prev_change_seq = inventory_ro_db["change_seq"]
                prev_full_at = float(inventory_ro_db["full_reconciled_at"] or 0.0)
                dirty_snap = set(inventory_ro_db["dirty_sources"])
                force_full_snap = bool(inventory_ro_db["force_full"])
            if (
                not force_refresh
                and not force_full_snap
                and not dirty_snap
                and cached_key == db_sig
                and isinstance(prev_data, dict)
            ):
                return {k: dict(v) for k, v in prev_data.items()}

            snap_sig = db_sig
            now_mono = time.monotonic()
            cur_max_rowid = 0
            cur_lo_del: int | None = None
            cur_change_seq: int | None = None
            full_reconciled_at = now_mono
            inv: dict[str, dict[str, Any]] = {}
            in_tx = False
            try:
                conn.execute("BEGIN")
                in_tx = True
                dv_row = conn.execute("PRAGMA data_version").fetchone()
                if dv_row:
                    snap_sig = (db_sig[0], db_sig[1], int(dv_row[0]))
                max_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                cur_max_rowid = int(max_row[0] or 0) if max_row else 0
                cur_lo_del = _probe_local_only_deleted_count(conn)
                cc_ok, cur_change_seq, cc_dirty = _probe_context_changes_delta(
                    conn, prev_change_seq, prev_max_rowid=prev_max_rowid
                )
                eff_dirty = set(dirty_snap)
                if cc_ok and cc_dirty:
                    eff_dirty.update(cc_dirty)
                lo_del_unchanged = cur_lo_del is not None and prev_lo_del == cur_lo_del
                can_incremental = (
                    not force_refresh
                    and not force_full_snap
                    and isinstance(prev_data, dict)
                    and prev_inode == snap_sig[:2]
                    and prev_max_rowid > 0
                    and lo_del_unchanged
                    and (now_mono - prev_full_at) < _PULSE_FULL_RECONCILE_TTL_SEC
                    and (
                        (
                            cur_max_rowid > prev_max_rowid
                            and (cur_max_rowid - prev_max_rowid) <= _PULSE_MAX_DELTA_ROWS
                            and (cc_ok or prev_change_seq is None)
                        )
                        or (cur_max_rowid == prev_max_rowid and (bool(dirty_snap) or cc_ok))
                    )
                )
                if can_incremental:
                    inv = {k: dict(v) for k, v in prev_data.items()}
                    full_reconciled_at = prev_full_at
                    if cur_max_rowid > prev_max_rowid:
                        for r in conn.execute(
                            """SELECT source,
                                      COUNT(*) AS total,
                                      SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                                      SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                                      MAX(t_start) AS last_t_start
                               FROM raw_events NOT INDEXED
                               WHERE rowid > ? AND deleted = 0
                               GROUP BY source""",
                            (prev_max_rowid,),
                        ).fetchall():
                            src = str(r["source"] or "")
                            if not src or src in eff_dirty:
                                continue
                            cur_entry = inv.get(src)
                            if cur_entry is None:
                                inv[src] = {
                                    "total": int(r["total"] or 0),
                                    "shareable": int(r["shareable"] or 0),
                                    "local_only": int(r["local_only"] or 0),
                                    "last_t_start": int(r["last_t_start"] or 0),
                                }
                            else:
                                cur_entry["total"] += int(r["total"] or 0)
                                cur_entry["shareable"] += int(r["shareable"] or 0)
                                cur_entry["local_only"] += int(r["local_only"] or 0)
                                cur_entry["last_t_start"] = max(
                                    int(cur_entry["last_t_start"] or 0),
                                    int(r["last_t_start"] or 0),
                                )
                    if eff_dirty:
                        refreshed = _inventory_by_source_for_sources(conn, sorted(eff_dirty))
                        for src in eff_dirty:
                            if src in refreshed:
                                inv[src] = refreshed[src]
                            else:
                                inv.pop(src, None)
                else:
                    inv = _inventory_by_source(db_path, conn=conn, force_full=True)
                    full_reconciled_at = now_mono
            finally:
                if in_tx:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("COMMIT")

            with inventory_ro_db["state_lock"]:
                if int(inventory_ro_db["gen"]) == start_gen:
                    inventory_ro_db["cache_key"] = snap_sig
                    inventory_ro_db["cache_data"] = inv
                    inventory_ro_db["data_inode"] = snap_sig[:2]
                    inventory_ro_db["max_rowid"] = cur_max_rowid
                    inventory_ro_db["local_only_del_cnt"] = cur_lo_del
                    inventory_ro_db["change_seq"] = cur_change_seq
                    inventory_ro_db["full_reconciled_at"] = full_reconciled_at
                    inventory_ro_db["dirty_sources"].clear()
                    inventory_ro_db["force_full"] = False
            with channels_ro_db["state_lock"]:
                channels_ro_db["inv_key"] = snap_sig
                channels_ro_db["inv_data"] = inv
            return {k: dict(v) for k, v in inv.items()}

    def _get_plugin_meta_cached() -> tuple[dict[str, str], int, list[dict[str, str]]]:
        """Return (source_label_map, enabled_count, daemon_specs) cached by plugins dir, state_path, and manifest mtimes."""
        pdir = plugin_mgr.plugins_dir
        state_file = plugin_mgr.state_path
        try:
            dir_sig = pdir.stat().st_mtime_ns if pdir.is_dir() else 0
        except OSError:
            dir_sig = 0
        try:
            st_sig = state_file.stat().st_mtime_ns if state_file.is_file() else 0
        except OSError:
            st_sig = 0
        manifest_sigs: list[tuple[str, int]] = []
        if pdir.is_dir():
            with contextlib.suppress(OSError):
                for entry in sorted(pdir.iterdir()):
                    if not entry.is_dir():
                        continue
                    mp = entry / "manifest.json"
                    with contextlib.suppress(OSError):
                        if mp.is_file():
                            manifest_sigs.append((entry.name, int(mp.stat().st_mtime_ns)))
        key = (dir_sig, st_sig, tuple(manifest_sigs))
        with plugin_meta_cache["lock"]:
            if plugin_meta_cache["key"] == key:
                return (
                    dict(plugin_meta_cache["labels"]),
                    int(plugin_meta_cache["enabled_count"]),
                    list(plugin_meta_cache["daemon_specs"]),
                )

        labels: dict[str, str] = {}
        enabled_cnt = 0
        daemon_specs: list[dict[str, str]] = []
        if pdir.is_dir():
            st = plugin_mgr._load_state()
            for entry in sorted(pdir.iterdir()):
                if not entry.is_dir() or not (entry / "manifest.json").is_file():
                    continue
                try:
                    manifest = plugin_mgr._load_manifest(entry)
                except Exception:
                    continue
                labels[manifest.source_namespace] = manifest.name
                if not plugin_mgr._is_enabled(manifest.id, st):
                    continue
                enabled_cnt += 1
                if manifest.daemon is not None:
                    daemon_specs.append(
                        {
                            "id": manifest.id,
                            "name": manifest.name,
                            "source": manifest.source_namespace,
                        }
                    )
        with plugin_meta_cache["lock"]:
            plugin_meta_cache["key"] = key
            plugin_meta_cache["labels"] = labels
            plugin_meta_cache["enabled_count"] = enabled_cnt
            plugin_meta_cache["daemon_specs"] = daemon_specs
        return dict(labels), enabled_cnt, list(daemon_specs)

    def _refresh_agents_status_bg(start_gen: int, done_ev: threading.Event | None = None) -> None:
        try:
            default_url = "http://127.0.0.1:8765"
            fresh = _call_compat(
                get_agents_connect_status, root, workbench_url=default_url, store=store
            )
            if isinstance(fresh, dict):
                with agents_status_cache["lock"]:
                    if int(agents_status_cache["gen"]) == start_gen:
                        agents_status_cache["data"] = fresh
                        agents_status_cache["workbench_url"] = default_url
                        agents_status_cache["ts"] = time.monotonic()
        except Exception:
            pass
        finally:
            with agents_status_cache["lock"]:
                agents_status_cache["refreshing"] = False
                if agents_status_cache.get("refresh_ev") is done_ev:
                    agents_status_cache["refresh_ev"] = None
            if done_ev is not None:
                done_ev.set()

    def _get_agents_status_cached(
        *,
        non_blocking: bool = False,
        workbench_url: str | None = None,
        refresh: bool = False,
        stale_while_revalidate: bool = False,
    ) -> dict[str, Any] | None:
        now_t = time.monotonic()
        target_url = workbench_url or "http://127.0.0.1:8765"
        disk_paused = is_agent_injection_paused(root)
        wait_ev: threading.Event | None = None
        with agents_status_cache["lock"]:
            cached = agents_status_cache["data"]
            cached_url = agents_status_cache.get("workbench_url")
            age = now_t - float(agents_status_cache["ts"])
            url_matches = workbench_url is None or cached_url == target_url
            paused_matches = cached is not None and bool(cached.get("paused")) == disk_paused
            if not refresh and paused_matches and age < 30.0 and url_matches:
                return cached
            start_gen = int(agents_status_cache["gen"])
            # Stale-while-revalidate for hot pollers (/api/menubar/pulse): serve cached immediately
            # when only TTL expired, kicking off a single-flight background refresh instead of blocking
            # 600-1200ms on build_agent_visibility_snapshot().
            if (
                not refresh
                and (non_blocking or (stale_while_revalidate and paused_matches and url_matches))
            ):
                if not agents_status_cache["refreshing"]:
                    ev = threading.Event()
                    agents_status_cache["refreshing"] = True
                    agents_status_cache["refresh_ev"] = ev
                    threading.Thread(
                        target=_refresh_agents_status_bg,
                        args=(start_gen, ev),
                        name="agents-status-refresh",
                        daemon=True,
                    ).start()
                return cached
            if not refresh and agents_status_cache["refreshing"]:
                if cached is not None and url_matches:
                    return cached
                inflight_ev = agents_status_cache.get("refresh_ev")
                if isinstance(inflight_ev, threading.Event):
                    wait_ev = inflight_ev
            if wait_ev is None:
                ev = threading.Event()
                agents_status_cache["refreshing"] = True
                agents_status_cache["refresh_ev"] = ev
                my_ev: threading.Event | None = ev
            else:
                my_ev = None

        if wait_ev is not None:
            wait_ev.wait(timeout=4.0)
            with agents_status_cache["lock"]:
                if isinstance(agents_status_cache["data"], dict):
                    return agents_status_cache["data"]
                start_gen = int(agents_status_cache["gen"])
                my_ev = threading.Event()
                agents_status_cache["refreshing"] = True
                agents_status_cache["refresh_ev"] = my_ev

        try:
            fresh = _call_compat(
                get_agents_connect_status,
                root,
                workbench_url=target_url,
                store=store,
            )
            if isinstance(fresh, dict):
                with agents_status_cache["lock"]:
                    if int(agents_status_cache["gen"]) == start_gen:
                        agents_status_cache["data"] = fresh
                        agents_status_cache["workbench_url"] = target_url
                        agents_status_cache["ts"] = time.monotonic()
                    return fresh
        except Exception:
            pass
        finally:
            with agents_status_cache["lock"]:
                agents_status_cache["refreshing"] = False
                if agents_status_cache.get("refresh_ev") is my_ev:
                    agents_status_cache["refresh_ev"] = None
            if my_ev is not None:
                my_ev.set()
        return cached

    def _read_remote_mcp_pulse_fast(now_ms_val: int) -> tuple[bool, int, str]:
        """Non-blocking stat-cached read of `remote_mcp_state.json` & `remote_mcp_grants.json` (<1ms)."""
        state_path = root / "remote_mcp_state.json"
        grants_path = root / "remote_mcp_grants.json"

        try:
            st = state_path.lstat()
            state_sig: tuple[int, int] | None = (
                (int(st.st_mtime_ns), int(st.st_size)) if stat.S_ISREG(st.st_mode) else None
            )
        except OSError:
            state_sig = None

        try:
            gst = grants_path.lstat()
            grants_sig: tuple[int, int] | None = (
                (int(gst.st_mtime_ns), int(gst.st_size)) if stat.S_ISREG(gst.st_mode) else None
            )
        except OSError:
            grants_sig = None

        with remote_mcp_pulse_cache["lock"]:
            state_hit = remote_mcp_pulse_cache["state_sig"] == state_sig
            state_obj: dict[str, Any] = remote_mcp_pulse_cache["state"] if state_hit else {}
            grants_hit = remote_mcp_pulse_cache["grants_sig"] == grants_sig
            grants_list: list[dict[str, Any]] = remote_mcp_pulse_cache["grants"] if grants_hit else []

        if not state_hit:
            parsed_state: dict[str, Any] = {}
            if state_sig is not None:
                try:
                    raw_s_bytes, _ = read_regular_bytes_bounded(
                        state_path, max_bytes=_MAX_REMOTE_MCP_JSON_BYTES
                    )
                    raw_s = raw_s_bytes.decode("utf-8").strip()
                    loaded_s = json.loads(raw_s) if raw_s else {}
                    if isinstance(loaded_s, dict):
                        parsed_state = loaded_s
                except Exception:
                    parsed_state = {}
            state_obj = parsed_state
            with remote_mcp_pulse_cache["lock"]:
                remote_mcp_pulse_cache["state_sig"] = state_sig
                remote_mcp_pulse_cache["state"] = state_obj

        if not grants_hit:
            parsed_grants: list[dict[str, Any]] = []
            if grants_sig is not None:
                try:
                    raw_g_bytes, _ = read_regular_bytes_bounded(
                        grants_path, max_bytes=_MAX_REMOTE_MCP_JSON_BYTES
                    )
                    raw_g = raw_g_bytes.decode("utf-8").strip()
                    loaded_g = json.loads(raw_g) if raw_g else {}
                    if isinstance(loaded_g, dict):
                        items = loaded_g.get("grants")
                        if isinstance(items, list):
                            parsed_grants = [g for g in items if isinstance(g, dict)]
                        elif isinstance(items, dict):
                            parsed_grants = [g for g in items.values() if isinstance(g, dict)]
                    elif isinstance(loaded_g, list):
                        parsed_grants = [g for g in loaded_g if isinstance(g, dict)]
                except Exception:
                    parsed_grants = []
            grants_list = parsed_grants
            with remote_mcp_pulse_cache["lock"]:
                remote_mcp_pulse_cache["grants_sig"] = grants_sig
                remote_mcp_pulse_cache["grants"] = grants_list

        remote_enabled = (
            bool(state_obj.get("running"))
            if "running" in state_obj
            else bool(state_obj.get("enabled"))
        )
        remote_public_url = (
            str(state_obj.get("public_url") or "").strip() if remote_enabled else ""
        )
        remote_active_grants = 0
        for g in grants_list:
            if g.get("revoked"):
                continue
            exp = g.get("expires_at_ms")
            if exp is not None:
                try:
                    if int(exp) <= now_ms_val:
                        continue
                except (TypeError, ValueError):
                    continue
            remote_active_grants += 1
        return remote_enabled, remote_active_grants, remote_public_url

    def _dir_bytes(path: Path) -> int:
        if not path.exists():
            return 0
        if path.is_file():
            with contextlib.suppress(OSError):
                return int(path.stat().st_size)
            return 0
        total = 0
        stack = [path]
        while stack:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            else:
                                total += int(entry.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
            except OSError:
                continue
        return total

    def _get_disk_usage(*, allow_scan: bool = True) -> dict[str, float]:
        """Return consistent live SQLite size (<0.1ms) + 5-minute cached non-DB directory breakdown."""
        db_bytes = 0
        for fname in ("hub.sqlite3", "hub.sqlite3-wal", "hub.sqlite3-shm"):
            p = root / fname
            with contextlib.suppress(OSError):
                if p.is_file():
                    db_bytes += int(p.stat().st_size)

        def _format_usage(non_db: tuple[int, int, int, int]) -> dict[str, float]:
            core_non_db_b, models_b, inbox_b, other_b = non_db
            core_b = db_bytes + core_non_db_b
            tot_b = core_b + models_b + inbox_b + other_b
            return {
                "db_mb": round(db_bytes / (1024 * 1024), 1),
                "core_mb": round(core_b / (1024 * 1024), 1),
                "models_mb": round(models_b / (1024 * 1024), 1),
                "inbox_mb": round(inbox_b / (1024 * 1024), 1),
                "other_mb": round(other_b / (1024 * 1024), 1),
                "total_mb": round(tot_b / (1024 * 1024), 1),
            }

        def _compute_non_db_bytes() -> tuple[int, int, int, int]:
            core_non_db_b = sum(
                _dir_bytes(root / d) for d in ("blobs", "raw", "vault", "runtime", "logs", "plugins", "plugin_configs")
            )
            models_b = _dir_bytes(root / "models")
            inbox_b = _dir_bytes(root / "inbox")
            known = {
                "hub.sqlite3",
                "hub.sqlite3-wal",
                "hub.sqlite3-shm",
                "blobs",
                "raw",
                "vault",
                "runtime",
                "logs",
                "plugins",
                "plugin_configs",
                "models",
                "inbox",
            }
            other_b = 0
            try:
                with os.scandir(root) as it:
                    for entry in it:
                        if entry.name in known or entry.is_symlink():
                            continue
                        other_b += _dir_bytes(Path(entry.path))
            except OSError:
                pass
            return core_non_db_b, models_b, inbox_b, other_b

        now_t = time.monotonic()
        wait_ev: threading.Event | None = None
        with disk_cache["lock"]:
            cached_non_db = disk_cache["non_db"]
            fresh = cached_non_db is not None and (now_t - float(disk_cache["ts"])) < 300.0
            if fresh or (not allow_scan and cached_non_db is not None):
                return _format_usage(cached_non_db)
            if allow_scan and not disk_cache["scanning"]:
                disk_cache["scanning"] = True
                ev = threading.Event()
                if cached_non_db is None:
                    wait_ev = ev

                def _bg_scan(done_ev: threading.Event = ev) -> None:
                    try:
                        res = _compute_non_db_bytes()
                        with disk_cache["lock"]:
                            disk_cache["non_db"] = res
                            disk_cache["ts"] = time.monotonic()
                    finally:
                        with disk_cache["lock"]:
                            disk_cache["scanning"] = False
                        done_ev.set()

                threading.Thread(target=_bg_scan, name="disk-usage-scan", daemon=True).start()

        if wait_ev is not None:
            wait_ev.wait(timeout=0.05)
            with disk_cache["lock"]:
                if disk_cache["non_db"] is not None:
                    return _format_usage(disk_cache["non_db"])

        if cached_non_db is not None:
            return _format_usage(cached_non_db)
        return _format_usage((0, 0, 0, 0))

    def _get_doctors(*, force_refresh: bool = False) -> dict[str, Any]:
        """Run collector doctor checks with per-key 60s TTL, incremental publish, and strict 2.0s deadline.

        Each collector publishes independently upon completion so a single TCC-blocked collector
        NEVER freezes the other 5 collectors or forces repeated re-runs of already-fresh checks.
        """
        def _window_doctor() -> dict[str, Any]:
            doc = WindowFocusCollector().doctor()
            try:
                with store._tx(False) as wconn:
                    ax_health = _probe_window_accessibility_health(wconn)
            except Exception:  # noqa: BLE001
                ax_health = {
                    "trusted": None,
                    "needs_accessibility": False,
                    "untrusted_streak": 0,
                    "checked_events": 0,
                }
            doc["accessibility_trusted"] = ax_health["trusted"]
            doc["accessibility_needs_permission"] = ax_health["needs_accessibility"]
            doc["accessibility_untrusted_streak"] = ax_health["untrusted_streak"]
            doc["accessibility_checked_events"] = ax_health["checked_events"]
            return doc

        tasks: dict[str, Any] = {
            "browser": lambda: BrowserHistoryCollector(data_dir=root).doctor(),
            "window": _window_doctor,
            "chat": lambda: ChatInboxCollector(data_dir=root).doctor(),
            "clipcontext": lambda: ClipContextCollector().doctor(),
            "audio": lambda: AudioCollector(data_dir=root).doctor(
                terminal_source_keys=_audio_terminal_source_keys()
            ),
            "ai_chat": lambda: AIChatCollector().doctor(),
        }

        def _build_snapshot_locked() -> dict[str, Any]:
            return {
                tk: doctors_cache["latest"].get(
                    tk,
                    {
                        "available": False,
                        "pending_permission": True,
                        "note": "诊断等待系统目录授权或超时，已自动跳过阻塞",
                    },
                )
                for tk in tasks
            }

        now_t = time.monotonic()
        with doctors_cache["lock"]:
            cached_data = doctors_cache["data"]
            stale_keys = [
                k
                for k in tasks
                if force_refresh or (now_t - float(doctors_cache["key_ts"].get(k, 0.0))) >= 60.0
            ]
            if not stale_keys and cached_data is not None:
                return dict(cached_data)

        done_events: dict[str, threading.Event] = {}

        def _worker(key: str, fn: Any, start_gen: int, ev: threading.Event) -> None:
            try:
                out = fn()
                val = out if isinstance(out, dict) else {}
            except Exception as exc:  # noqa: BLE001
                val = {"error": str(exc)}
            with doctors_cache["lock"]:
                doctors_cache["inflight"].discard(key)
                if int(doctors_cache["key_gen"].get(key, 0)) == start_gen:
                    doctors_cache["latest"][key] = val
                    doctors_cache["key_ts"][key] = time.monotonic()
                    doctors_cache["data"] = _build_snapshot_locked()
            ev.set()

        for k in stale_keys:
            fn = tasks[k]
            with doctors_cache["lock"]:
                if k in doctors_cache["inflight"]:
                    continue
                doctors_cache["inflight"].add(k)
                start_gen = int(doctors_cache["key_gen"].get(k, 0))
            ev = threading.Event()
            done_events[k] = ev
            t = threading.Thread(target=_worker, args=(k, fn, start_gen, ev), name=f"doctor-{k}", daemon=True)
            t.start()

        # Stale-while-revalidate: return cached snapshot immediately while stale keys refresh in background.
        if not force_refresh and cached_data is not None:
            return dict(cached_data)

        deadline = time.monotonic() + 2.0
        for ev in done_events.values():
            rem = deadline - time.monotonic()
            if rem > 0:
                ev.wait(timeout=rem)

        with doctors_cache["lock"]:
            res = _build_snapshot_locked()
            doctors_cache["data"] = res
            return dict(res)

    _VAULT_IDLE_TIMEOUT_SEC = 1800.0
    _VAULT_OWNER_COOKIE = "rm_vault_owner"
    _SAFE_PREVIEW_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif", "application/pdf"})

    def _is_vault_unlocked() -> bool:
        pw = session_state.get("passphrase")
        if not pw:
            return False
        last_ts = float(session_state.get("last_active") or 0.0)
        if last_ts and (time.monotonic() - last_ts) > _VAULT_IDLE_TIMEOUT_SEC:
            session_state["passphrase"] = None
            session_state["owner_token"] = None
            session_state["last_active"] = 0.0
            vault.lock()
            return False
        return True

    def _issue_owner_session(passphrase: str, response: Response) -> str:
        token = secrets.token_urlsafe(32)
        session_state["passphrase"] = passphrase
        session_state["owner_token"] = token
        session_state["last_active"] = time.monotonic()
        response.set_cookie(
            key=_VAULT_OWNER_COOKIE,
            value=token,
            httponly=True,
            samesite="strict",
            path="/api/vault",
        )
        return token

    def _has_valid_owner_session(request: Request) -> bool:
        if not _is_vault_unlocked():
            return False
        expected = str(session_state.get("owner_token") or "")
        if not expected:
            return False
        hdr = (request.headers.get("x-vault-owner-token") or "").strip()
        ck = (request.cookies.get(_VAULT_OWNER_COOKIE) or "").strip()
        if hdr and secrets.compare_digest(hdr, expected):
            return True
        return bool(ck and secrets.compare_digest(ck, expected))

    def _resolve_owner_passphrase(
        request: Request,
        body_passphrase: str | None,
        *,
        keep_unlocked: bool = False,
        response: Response | None = None,
    ) -> str:
        """Verify owner identity via either direct passphrase or active authenticated owner session."""
        if body_passphrase and body_passphrase.strip():
            pw = body_passphrase
            try:
                vault.unlock_key(pw)
            except VaultAuthError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from None
            if keep_unlocked:
                if response is not None:
                    _issue_owner_session(pw, response)
                else:
                    session_state["passphrase"] = pw
                    session_state["last_active"] = time.monotonic()
                    if not session_state.get("owner_token"):
                        session_state["owner_token"] = secrets.token_urlsafe(32)
            return pw
        if _has_valid_owner_session(request):
            session_state["last_active"] = time.monotonic()
            return str(session_state["passphrase"])
        raise HTTPException(
            status_code=403,
            detail="Owner authentication required (supply valid Vault passphrase / Touch ID unlock, or use an unlocked Workbench owner session).",
        )

    def _active_blind_delegate_passphrase() -> str | None:
        """Return RAM-only passphrase usable strictly for non-plaintext T3 blind execution/grants."""
        if _is_vault_unlocked():
            return str(session_state["passphrase"])
        bpw = session_state.get("blind_passphrase")
        return str(bpw) if bpw else None

    def _is_blind_delegate_armed() -> bool:
        return _active_blind_delegate_passphrase() is not None

    def _active_vault_master_key() -> bytes | None:
        if not vault.is_initialized():
            return None
        pw = _active_blind_delegate_passphrase()
        if not pw:
            return None
        with contextlib.suppress(VaultAuthError):
            return vault.unlock_key(pw)
        return None

    def _latest_window_title_near(target_ms: int, max_age_ms: int = 120_000) -> str | None:
        """Read latest foreground window title from `window` events (NativeFocusSensor / WindowFocusCollector)."""
        try:
            with store._tx(False) as wconn:
                rows = wconn.execute(
                    """SELECT title, t_start, t_end, event_json
                       FROM raw_events
                       WHERE deleted=0 AND source='window'
                       ORDER BY COALESCE(t_end, t_start) DESC
                       LIMIT 8"""
                ).fetchall()
        except Exception:
            return None
        best_delta: int | None = None
        best_title: str | None = None
        for r in rows:
            t_s = int(r["t_start"] or 0)
            t_e = int(r["t_end"] or t_s)
            if t_s <= target_ms <= t_e:
                delta = 0
            else:
                delta = min(abs(target_ms - t_s), abs(target_ms - t_e))
            if delta > max_age_ms:
                continue
            cand_title = ""
            with contextlib.suppress(Exception):
                ev_obj = json.loads(r["event_json"] or "{}")
                ctx = ev_obj.get("context") or {}
                content = ev_obj.get("content") or {}
                cand_title = str(
                    ctx.get("window_title")
                    or content.get("title")
                    or r["title"]
                    or ""
                ).strip()
            if not cand_title:
                cand_title = str(r["title"] or "").strip()
            if cand_title and (best_delta is None or delta < best_delta):
                best_delta = delta
                best_title = cand_title
        return best_title

    def _propose_api_key_local(payload: dict[str, Any]) -> dict[str, Any]:
        """In-process API key proposal intake (strictly RAM-only, scrubs payload secret in finally)."""
        try:
            copied_ms = payload.get("copied_at_ms")
            eff_copied = int(copied_ms) if copied_ms is not None and int(copied_ms) > 0 else now_ms()
            win_title = str(payload.get("source_window_title") or "").strip() or None
            if not win_title:
                win_title = _latest_window_title_near(eff_copied)
            return broker.api_key_proposals.propose(
                secret=str(payload.get("secret") or ""),
                key_type=payload.get("key_type"),
                source_url=payload.get("source_url"),
                source_app=payload.get("source_app"),
                source_window_title=win_title,
                copied_at_ms=eff_copied,
                concealed=bool(payload.get("concealed", False)),
                vault_blind_copy=bool(payload.get("vault_blind_copy", False)),
                ttl_seconds=payload.get("ttl_seconds"),
                correlation_window_ms=payload.get("correlation_window_ms"),
                master_key=_active_vault_master_key(),
                alias=str(payload.get("alias") or ""),
            )
        finally:
            if isinstance(payload, dict) and "secret" in payload:
                payload["secret"] = ""

    def _on_hub_secret_detected(
        candidates: list[dict[str, str]],
        event_meta: dict[str, Any],
    ) -> None:
        """Channel-agnostic RAM-only bridge from HubStore secret firewall to Vault API key intake."""
        if not candidates:
            return
        meta = event_meta if isinstance(event_meta, dict) else {}
        t_start = meta.get("t_start")
        t_obs = meta.get("t_observed")
        try:
            eff_ts = (
                int(t_start)
                if t_start is not None and int(t_start) > 0
                else (int(t_obs) if t_obs is not None and int(t_obs) > 0 else now_ms())
            )
        except (TypeError, ValueError):
            eff_ts = now_ms()
        src_url = str(meta.get("source_url") or "").strip() or None
        src_app = str(meta.get("source_app") or meta.get("source") or "").strip() or None
        win_title = str(meta.get("source_window_title") or "").strip() or None
        concealed = bool(meta.get("concealed", False))
        vault_blind_copy = bool(meta.get("vault_blind_copy", False))
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            secret_val = str(cand.get("value") or "")
            key_tag = str(cand.get("tag") or "").strip() or None
            if not secret_val:
                continue
            payload: dict[str, Any] = {
                "secret": secret_val,
                "key_type": key_tag,
                "source_url": src_url,
                "source_app": src_app,
                "source_window_title": win_title,
                "copied_at_ms": eff_ts,
                "concealed": concealed,
                "vault_blind_copy": vault_blind_copy,
            }
            try:
                _propose_api_key_local(payload)
            except Exception:  # noqa: BLE001
                # Fail closed: never break ingest and never log or persist plaintext secrets.
                pass
            finally:
                payload["secret"] = ""
                payload.clear()
                secret_val = ""

    store.set_secret_detector_hook(_on_hub_secret_detected)

    def _count_pending_vault_requests_fast() -> int:
        if not vault.db_path.is_file():
            return 0
        try:
            with vault._tx(False) as vconn:
                row = vconn.execute(
                    "SELECT COUNT(*) FROM vault_access_requests WHERE status='pending' AND expires_at > ?",
                    (now_ms(),),
                ).fetchone()
                return int(row[0]) if row else 0
        except Exception:
            return 0

    def _apply_session_policy_to_store(
        session_id: str,
        new_tier: str,
        project: str | None,
        *,
        source: str | None = None,
        clear_project: bool = False,
    ) -> int:
        if new_tier not in _VALID_PRIVACY_TIERS:
            return 0
        now = now_ms()
        updated = 0
        matched_ids: list[str] = []
        touched_episodes: set[str] = set()
        with store._tx(False) as conn:
            if source:
                rows = conn.execute(
                    "SELECT id, episode_id, title, body_text, event_json FROM raw_events WHERE deleted=0 AND source=? AND json_extract(event_json, '$.context.session_id') = ?",
                    (source, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, episode_id, title, body_text, event_json FROM raw_events WHERE deleted=0 AND json_extract(event_json, '$.context.session_id') = ?",
                    (session_id,),
                ).fetchall()
            for r in rows:
                payload = json.loads(r["event_json"] or "{}")
                ctx = payload.get("context") or {}
                if str(ctx.get("session_id") or "") != session_id:
                    continue
                if new_tier != "local_only" and _raw_row_has_secret_lock(r):
                    continue
                matched_ids.append(str(r["id"]))
                if r["episode_id"]:
                    touched_episodes.add(str(r["episode_id"]))

        if not matched_ids:
            return 0

        # Route through HubStore.update_raw_privacy so raw_chunks_fts, entity_edges,
        # semantic_vectors, and derived artifact privacy stay 100% consistent.
        with store.batch_write():
            for rid in matched_ids:
                store.update_raw_privacy(rid, new_tier, lock=new_tier != "shareable")  # type: ignore[arg-type]
                updated += 1
            if project or clear_project:
                next_project = project if project else None
                with store._tx(True) as conn:
                    for rid in matched_ids:
                        row = conn.execute(
                            "SELECT event_json FROM raw_events WHERE id=? AND deleted=0",
                            (rid,),
                        ).fetchone()
                        if row is None:
                            continue
                        payload = json.loads(row["event_json"] or "{}")
                        if next_project:
                            payload["project"] = next_project
                        else:
                            payload.pop("project", None)
                        conn.execute(
                            "UPDATE raw_events SET project=?, event_json=?, updated_at=? WHERE id=?",
                            (
                                next_project,
                                json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                                now,
                                rid,
                            ),
                        )
                        conn.execute(
                            "DELETE FROM event_anchors WHERE event_id=? AND anchor LIKE 'project:%'",
                            (rid,),
                        )
                        if next_project:
                            conn.execute(
                                "INSERT OR IGNORE INTO event_anchors(event_id, anchor) VALUES (?, ?)",
                                (rid, f"project:{next_project}"),
                            )
                    for ep_id in touched_episodes:
                        conn.execute(
                            "UPDATE episodes SET project=?, updated_at=? WHERE id=?",
                            (next_project, now, ep_id),
                        )
        return updated

    # ---------------- MV3 Browser Extension Direct v2 Bridge (works on :8765 Workbench too!) ----------------
    @router.get("/api/v2/health")
    def v2_health(request: Request) -> dict[str, Any]:
        if request.query_params.get("client") == "browser-mv3":
            _note_browser_contact(request)
            return {"status": "ok"}
        _note_paired_extension_activity(request)
        host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"
        return {
            "status": "ok",
            "version": _resolve_package_version(),
            "service": "raw-memory-workbench",
            "data_dir": str(root),
            "engine_host_mode": host_mode,
            "pid": os.getpid(),
        }

    @router.get("/api/v2/context/health")
    def v2_context_health(refresh: bool = False) -> dict[str, Any]:
        db_path = root / "hub.sqlite3"
        disk_sig = _context_health_disk_sig()
        now_mono = time.monotonic()
        if not refresh:
            with health_ro_db["state_lock"]:
                if (
                    health_ro_db["recomputing"]
                    and health_ro_db["cache_data"] is not None
                    and health_ro_db["cache_disk_sig"] == disk_sig
                ):
                    return health_ro_db["cache_data"]
        with health_ro_db["lock"]:
            _, db_sig = _get_ro_conn_locked(health_ro_db, db_path)
            with health_ro_db["state_lock"]:
                cached_hit = (
                    health_ro_db["cache_data"]
                    if (
                        not refresh
                        and db_sig is not None
                        and health_ro_db["cache_data"] is not None
                        and health_ro_db["cache_key"] == (db_sig, disk_sig)
                        and (now_mono - float(health_ro_db["cache_ts"] or 0.0)) < _context_health_ttl_s
                    )
                    else None
                )
            if cached_hit is not None:
                return cached_hit
            with health_ro_db["state_lock"]:
                health_ro_db["recomputing"] = True
            try:
                if refresh:
                    inv_raw = getattr(store, "_invalidate_raw_health_cache", None)
                    if callable(inv_raw):
                        inv_raw()
                plugins_meta = plugin_mgr.list_plugins_health_summary()
                data = store.get_context_health(plugins=plugins_meta)
            finally:
                with health_ro_db["state_lock"]:
                    health_ro_db["recomputing"] = False
            _, db_sig_after = _get_ro_conn_locked(health_ro_db, db_path)
            if db_sig is not None and db_sig_after == db_sig:
                disk_sig_after = _context_health_disk_sig()
                if disk_sig_after == disk_sig:
                    with health_ro_db["state_lock"]:
                        health_ro_db["cache_key"] = (db_sig_after, disk_sig_after)
                        health_ro_db["cache_disk_sig"] = disk_sig_after
                        health_ro_db["cache_data"] = data
                        health_ro_db["cache_ts"] = time.monotonic()
            return data

    @router.get("/api/menubar/pulse")
    def menubar_pulse(
        recent_limit: int = 3,
        mode: Literal["full", "lite"] = "full",
    ) -> dict[str, Any]:
        """Ultra-fast live health pulse for the macOS Menu Bar guardian (zero TCC/doctor scans).

        Uses persistent read-only SQLite + PRAGMA data_version caching, zero-fork Darwin libproc
        process sampling, and `mode=lite` for low-power background heartbeats while the popover is closed.
        """
        db_path = root / "hub.sqlite3"
        now = now_ms()
        now_dt = datetime.now()
        local_midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_today_ms = int(local_midnight.timestamp() * 1000)
        day_key = now_dt.strftime("%Y-%m-%d")
        is_lite = mode == "lite"
        cap_recent = 0 if is_lite else max(0, min(int(recent_limit), 8))
        host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"

        core_sources = {"window", "clipboard", "browser", "ai_chat", "voice"}
        core_labels = {
            "window": "窗口焦点",
            "clipboard": "剪贴板",
            "browser": "浏览器",
            "ai_chat": "AI 对话",
            "voice": "语音记录",
            "vault": "加密资料库",
            "notes.manual": "手动记录",
        }
        plugin_labels, enabled_plugins, daemon_specs = _get_plugin_meta_cached()

        today_by_src: dict[str, int] = {}
        last_by_src: dict[str, int] = {}
        total_by_src: dict[str, int] = {}
        mv3_connected = False
        recent_items: list[dict[str, Any]] = []

        with pulse_ro_db["lock"]:
            conn, db_sig = _get_ro_conn_locked(pulse_ro_db, db_path)
            if conn is not None and db_sig is not None:
                cache_key = (db_sig, day_key)
                with pulse_ro_db["state_lock"]:
                    start_pulse_gen = int(pulse_ro_db["gen"])
                    stored_key = pulse_ro_db["cache_key"]
                    prev_db = pulse_ro_db["cache_data"]
                    dirty_snap = set(pulse_ro_db["dirty_sources"])
                    force_full_snap = bool(pulse_ro_db["force_full"])
                cached_db = (
                    prev_db
                    if (not force_full_snap and not dirty_snap and stored_key == cache_key)
                    else None
                )
                if cached_db is not None and (is_lite or cached_db.get("recent_loaded")):
                    today_by_src = cached_db["today_by_src"]
                    last_by_src = cached_db["last_by_src"]
                    total_by_src = cached_db["total_by_src"]
                    mv3_connected = bool(cached_db["mv3_connected"])
                    raw_rec_rows = cached_db.get("recent_raw") or []
                else:
                    # Short read transaction guarantees all SELECTs observe one atomic SQLite snapshot.
                    snap_sig = db_sig
                    cur_max_rowid = 0
                    full_reconciled_at = time.monotonic()
                    in_tx = False
                    try:
                        conn.execute("BEGIN")
                        in_tx = True
                        dv_snap_row = conn.execute("PRAGMA data_version").fetchone()
                        if dv_snap_row:
                            snap_sig = (db_sig[0], db_sig[1], int(dv_snap_row[0]))

                        if cached_db is not None and snap_sig == db_sig:
                            today_by_src = cached_db["today_by_src"]
                            last_by_src = cached_db["last_by_src"]
                            total_by_src = cached_db["total_by_src"]
                            mv3_connected = bool(cached_db["mv3_connected"])
                            cur_max_rowid = int(cached_db.get("max_rowid") or 0)
                            full_reconciled_at = float(cached_db.get("full_reconciled_at") or full_reconciled_at)
                        else:
                            max_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                            cur_max_rowid = int(max_row[0] or 0) if max_row else 0
                            # Cold pulse can seed totals/last_ts from warm inventory_ro_db (avoiding duplicate 850k-row boot scan).
                            if prev_db is None and not force_full_snap:
                                with inventory_ro_db["state_lock"]:
                                    inv_seed_data = inventory_ro_db["cache_data"]
                                    inv_seed_inode = inventory_ro_db["data_inode"]
                                    inv_seed_max_rid = int(inventory_ro_db["max_rowid"] or 0)
                                    inv_seed_full_at = float(inventory_ro_db["full_reconciled_at"] or 0.0)
                                    inv_seed_clean = (
                                        not inventory_ro_db["force_full"]
                                        and not inventory_ro_db["dirty_sources"]
                                    )
                                if (
                                    inv_seed_clean
                                    and isinstance(inv_seed_data, dict)
                                    and inv_seed_inode == snap_sig[:2]
                                    and inv_seed_max_rid > 0
                                    and cur_max_rowid >= inv_seed_max_rid
                                    and (cur_max_rowid - inv_seed_max_rid) <= _PULSE_MAX_DELTA_ROWS
                                    and (full_reconciled_at - inv_seed_full_at) < _PULSE_FULL_RECONCILE_TTL_SEC
                                ):
                                    mv3_seed_row = conn.execute(
                                        "SELECT 1 FROM raw_events WHERE deleted = 0 AND source = 'browser' AND connector = 'browser-mv3' LIMIT 1"
                                    ).fetchone()
                                    prev_db = {
                                        "inode": inv_seed_inode,
                                        "max_rowid": inv_seed_max_rid,
                                        "full_reconciled_at": inv_seed_full_at,
                                        "total_by_src": {
                                            src: int(c.get("total") or 0) for src, c in inv_seed_data.items()
                                        },
                                        "last_by_src": {
                                            src: int(c.get("last_t_start") or 0) for src, c in inv_seed_data.items()
                                        },
                                        "mv3_connected": mv3_seed_row is not None,
                                    }
                                    if cur_max_rowid == inv_seed_max_rid:
                                        dirty_snap = set()
                            prev_inode = prev_db.get("inode") if isinstance(prev_db, dict) else None
                            prev_max_rowid = int(prev_db.get("max_rowid") or 0) if isinstance(prev_db, dict) else 0
                            prev_full_at = float(prev_db.get("full_reconciled_at") or 0.0) if isinstance(prev_db, dict) else 0.0
                            seeded_exact_match = (
                                not force_full_snap
                                and not dirty_snap
                                and stored_key is None
                                and isinstance(prev_db, dict)
                                and prev_inode == snap_sig[:2]
                                and prev_max_rowid > 0
                                and cur_max_rowid == prev_max_rowid
                                and (full_reconciled_at - prev_full_at) < _PULSE_FULL_RECONCILE_TTL_SEC
                                and pulse_ro_db["cache_data"] is None
                            )
                            can_incremental = (
                                not force_full_snap
                                and isinstance(prev_db, dict)
                                and prev_inode == snap_sig[:2]
                                and prev_max_rowid > 0
                                and (full_reconciled_at - prev_full_at) < _PULSE_FULL_RECONCILE_TTL_SEC
                                and (
                                    (cur_max_rowid > prev_max_rowid and (cur_max_rowid - prev_max_rowid) <= _PULSE_MAX_DELTA_ROWS)
                                    or (cur_max_rowid == prev_max_rowid and bool(dirty_snap))
                                    or seeded_exact_match
                                )
                            )
                            if can_incremental:
                                total_by_src = dict(prev_db["total_by_src"])
                                last_by_src = dict(prev_db["last_by_src"])
                                mv3_connected = bool(prev_db["mv3_connected"])
                                full_reconciled_at = prev_full_at
                                if cur_max_rowid > prev_max_rowid:
                                    for r in conn.execute(
                                        """SELECT source, COUNT(*) AS cnt, MAX(t_start) AS last_ts
                                           FROM raw_events NOT INDEXED
                                           WHERE rowid > ? AND deleted = 0
                                           GROUP BY +source""",
                                        (prev_max_rowid,),
                                    ).fetchall():
                                        src = str(r["source"] or "")
                                        if src in dirty_snap:
                                            continue
                                        total_by_src[src] = total_by_src.get(src, 0) + int(r["cnt"] or 0)
                                        last_by_src[src] = max(last_by_src.get(src, 0), int(r["last_ts"] or 0))
                                    if not mv3_connected:
                                        mv3_row = conn.execute(
                                            """SELECT 1 FROM raw_events NOT INDEXED
                                               WHERE rowid > ? AND deleted = 0 AND source = 'browser' AND connector = 'browser-mv3'
                                               LIMIT 1""",
                                            (prev_max_rowid,),
                                        ).fetchone()
                                        mv3_connected = mv3_row is not None
                                if dirty_snap:
                                    dirty_list = sorted(dirty_snap)
                                    refreshed_src: dict[str, tuple[int, int]] = {}
                                    for idx_d in range(0, len(dirty_list), 400):
                                        chunk_d = dirty_list[idx_d : idx_d + 400]
                                        ph_d = ",".join("?" for _ in chunk_d)
                                        for r in conn.execute(
                                            f"""SELECT source, COUNT(*) AS cnt, MAX(t_start) AS last_ts
                                                FROM raw_events
                                                WHERE deleted = 0 AND source IN ({ph_d})
                                                GROUP BY source""",
                                            chunk_d,
                                        ).fetchall():
                                            refreshed_src[str(r["source"] or "")] = (
                                                int(r["cnt"] or 0),
                                                int(r["last_ts"] or 0),
                                            )
                                    for src in dirty_list:
                                        if src in refreshed_src:
                                            total_by_src[src], last_by_src[src] = refreshed_src[src]
                                        else:
                                            total_by_src.pop(src, None)
                                            last_by_src.pop(src, None)
                                    if "browser" in dirty_snap:
                                        mv3_row = conn.execute(
                                            "SELECT 1 FROM raw_events WHERE deleted = 0 AND source = 'browser' AND connector = 'browser-mv3' LIMIT 1"
                                        ).fetchone()
                                        mv3_connected = mv3_row is not None
                            else:
                                for r in conn.execute(
                                    """SELECT source, COUNT(*) AS cnt, MAX(t_start) AS last_ts
                                       FROM raw_events WHERE deleted = 0
                                       GROUP BY source"""
                                ).fetchall():
                                    src = str(r["source"] or "")
                                    total_by_src[src] = int(r["cnt"] or 0)
                                    last_by_src[src] = int(r["last_ts"] or 0)

                                mv3_row = conn.execute(
                                    "SELECT 1 FROM raw_events WHERE deleted = 0 AND source = 'browser' AND connector = 'browser-mv3' LIMIT 1"
                                ).fetchone()
                                mv3_connected = mv3_row is not None

                            for r in conn.execute(
                                """SELECT source, COUNT(*) AS cnt
                                   FROM raw_events WHERE deleted = 0 AND t_start >= ?
                                   GROUP BY +source""",
                                (start_of_today_ms,),
                            ).fetchall():
                                today_by_src[str(r["source"] or "")] = int(r["cnt"] or 0)

                        raw_rec_rows = []
                        recent_loaded = False
                        if not is_lite:
                            raw_rec_rows = [
                                (
                                    str(rr["id"]),
                                    str(rr["source"] or ""),
                                    str(rr["kind"] or ""),
                                    str(rr["title"] or "").strip(),
                                    str(rr["privacy_tier"] or "local_only"),
                                    int(rr["t_start"] or 0),
                                )
                                for rr in conn.execute(
                                    """SELECT id, source, kind, title, privacy_tier, t_start
                                       FROM raw_events WHERE deleted = 0
                                       ORDER BY t_start DESC
                                       LIMIT 8"""
                                ).fetchall()
                            ]
                            recent_loaded = True
                    finally:
                        if in_tx:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("COMMIT")

                    with pulse_ro_db["state_lock"]:
                        if int(pulse_ro_db["gen"]) == start_pulse_gen:
                            pulse_ro_db["cache_key"] = (snap_sig, day_key)
                            pulse_ro_db["cache_data"] = {
                                "inode": snap_sig[:2],
                                "max_rowid": cur_max_rowid,
                                "full_reconciled_at": full_reconciled_at,
                                "today_by_src": today_by_src,
                                "last_by_src": last_by_src,
                                "total_by_src": total_by_src,
                                "mv3_connected": mv3_connected,
                                "recent_raw": raw_rec_rows,
                                "recent_loaded": recent_loaded,
                            }
                            pulse_ro_db["dirty_sources"].clear()
                            pulse_ro_db["force_full"] = False

                if cap_recent > 0:
                    for rid, src, kind, raw_title, tier, t_start in raw_rec_rows[:cap_recent]:
                        is_local = tier == "local_only"
                        src_label = core_labels.get(src) or plugin_labels.get(src) or src
                        safe_title = (
                            "私密记录（已本机隔离）"
                            if is_local
                            else (raw_title[:56] if raw_title else f"{src_label} 记录")
                        )
                        recent_items.append(
                            {
                                "id": rid,
                                "source": src,
                                "source_label": src_label,
                                "kind": kind,
                                "title": safe_title,
                                "masked": is_local,
                                "privacy_tier": tier,
                                "t_start": t_start,
                                "route": f"channels/{src}",
                            }
                        )

        # Side-effect-free, zero-fork daemon liveness probe (never runs `ps` or unlinks PID files)
        plugin_daemons: list[dict[str, Any]] = []
        for spec in daemon_specs:
            dpid, dalive = plugin_mgr.read_daemon_pid_fast(spec["id"])
            plugin_daemons.append(
                {
                    "id": spec["id"],
                    "name": spec["name"],
                    "source": spec["source"],
                    "running": dalive,
                    "pid": dpid,
                    "today": today_by_src.get(spec["source"], 0),
                    "last_t_start": last_by_src.get(spec["source"], 0),
                }
            )

        non_plugin_sources = core_sources | {"vault", "notes.manual"}
        plugin_today = sum(v for k, v in today_by_src.items() if k not in non_plugin_sources)
        plugin_total = sum(v for k, v in total_by_src.items() if k not in non_plugin_sources)
        plugin_last = max((v for k, v in last_by_src.items() if k not in non_plugin_sources), default=0)

        channels = [
            {
                "source": "window",
                "label": "窗口焦点",
                "today": today_by_src.get("window", 0),
                "total": total_by_src.get("window", 0),
                "last_t_start": last_by_src.get("window", 0),
                "route": "channels/window",
            },
            {
                "source": "clipboard",
                "label": "剪贴板",
                "today": today_by_src.get("clipboard", 0),
                "total": total_by_src.get("clipboard", 0),
                "last_t_start": last_by_src.get("clipboard", 0),
                "route": "channels/clipboard",
            },
            {
                "source": "browser",
                "label": "浏览器",
                "today": today_by_src.get("browser", 0),
                "total": total_by_src.get("browser", 0),
                "last_t_start": last_by_src.get("browser", 0),
                "route": "channels/browser",
            },
            {
                "source": "ai_chat",
                "label": "AI / 语音",
                "today": today_by_src.get("ai_chat", 0) + today_by_src.get("voice", 0),
                "total": total_by_src.get("ai_chat", 0) + total_by_src.get("voice", 0),
                "last_t_start": max(last_by_src.get("ai_chat", 0), last_by_src.get("voice", 0)),
                "route": "channels/ai_chat",
            },
        ]

        def _discover_topology_ps(
            daemons_snapshot: list[dict[str, Any]],
        ) -> tuple[set[int], dict[str, list[int]], dict[str, set[int]], dict[int, tuple[float, float]]]:
            core_pids: set[int] = {os.getpid()}
            mcp_by_client: dict[str, list[int]] = {}
            plugin_pids: dict[str, set[int]] = {}
            pid_to_stats: dict[int, tuple[float, float]] = {}
            try:
                proc = subprocess.run(
                    ["ps", "-eo", "pid=,ppid=,%cpu=,rss=,command="],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
            except Exception:
                return core_pids, mcp_by_client, plugin_pids, pid_to_stats
            if proc.returncode != 0:
                return core_pids, mcp_by_client, plugin_pids, pid_to_stats

            pid_to_cmd: dict[int, str] = {}
            pid_to_ppid: dict[int, int] = {}
            mcp_pids: list[int] = []
            self_pid = os.getpid()
            parent_pid = os.getppid()
            plugins_dir_low = str(plugin_mgr.plugins_dir).lower().rstrip("/")
            root_low = str(root).lower().rstrip("/")
            is_native_host = os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1"

            for raw_ln in (proc.stdout or "").splitlines():
                parts = raw_ln.strip().split(None, 4)
                if len(parts) < 5:
                    continue
                try:
                    p = int(parts[0])
                    pp = int(parts[1])
                    cpu_val = float(parts[2])
                    rss_mb = float(parts[3]) / 1024.0
                except ValueError:
                    continue
                cmd_s = parts[4]
                pid_to_cmd[p] = cmd_s
                pid_to_ppid[p] = pp
                pid_to_stats[p] = (cpu_val, rss_mb)
                low = cmd_s.lower()
                if ("raw-memory" in low or "context-hub" in low or "context_hub.cli" in low) and " mcp" in low:
                    mcp_pids.append(p)
                    core_pids.add(p)
                elif (
                    p == self_pid
                    or (is_native_host and p == parent_pid and "rawmemoryapp" in low)
                    or (
                        ("raw-collectors" in low or "context-collectors" in low)
                        and "watch" in low
                        and (root_low in low or (is_native_host and pp == parent_pid))
                    )
                ):
                    core_pids.add(p)

            for mp in mcp_pids:
                cur = pid_to_ppid.get(mp, 0)
                matched = "other"
                for _ in range(3):
                    pcmd = (pid_to_cmd.get(cur) or "").lower()
                    if not pcmd:
                        break
                    if "codex" in pcmd:
                        matched = "codex"
                        break
                    if "antigravity" in pcmd:
                        matched = "antigravity"
                        break
                    if "cursor" in pcmd:
                        matched = "cursor"
                        break
                    if "windsurf" in pcmd:
                        matched = "windsurf"
                        break
                    if "claude.app" in pcmd:
                        matched = "claude_desktop"
                        break
                    if "claude" in pcmd:
                        matched = "claude_code"
                        break
                    if "opencode" in pcmd:
                        matched = "opencode"
                        break
                    if "zed.app" in pcmd or "/zed" in pcmd or pcmd.startswith("zed"):
                        matched = "zed"
                        break
                    if "gemini" in pcmd:
                        matched = "gemini_cli"
                        break
                    cur = pid_to_ppid.get(cur, 0)
                mcp_by_client.setdefault(matched, []).append(mp)

            # Mutually exclusive plugin PID attribution with strict path-boundary matching
            claimed_plugin_pids: set[int] = set()
            for d in daemons_snapshot:
                did = str(d.get("id") or "")
                did_low = did.lower()
                dpid = d.get("pid")
                matched_pids: set[int] = set()
                if isinstance(dpid, int) and dpid in pid_to_stats and dpid not in core_pids and dpid not in claimed_plugin_pids:
                    matched_pids.add(dpid)
                p_prefix = f"{plugins_dir_low}/{did_low}/"
                for p, cmd_s in pid_to_cmd.items():
                    if p in core_pids or p in claimed_plugin_pids:
                        continue
                    low = cmd_s.lower()
                    if p_prefix in low:
                        matched_pids.add(p)
                claimed_plugin_pids.update(matched_pids)
                plugin_pids[did] = matched_pids

            if libproc_sampler.available:
                now_seed = time.monotonic()
                all_tracked = set(core_pids)
                for pset in plugin_pids.values():
                    all_tracked.update(pset)
                for p in all_tracked:
                    init_cpu = pid_to_stats.get(p, (0.0, 0.0))[0]
                    libproc_sampler.seed(p, init_cpu, now_t=now_seed)

            return core_pids, mcp_by_client, plugin_pids, pid_to_stats

        def _sample_processes() -> tuple[int, dict[str, int], dict[str, Any]]:
            """Zero-fork Darwin libproc sampling over cached PID topology (single-flight SWR `ps` discovery)."""
            empty_res: dict[str, Any] = {
                "level": "normal",
                "warning": "",
                "total_cpu_pct": 0.0,
                "total_rss_mb": 0.0,
                "core_cpu_pct": 0.0,
                "core_rss_mb": 0.0,
                "plugin_cpu_pct": 0.0,
                "plugin_rss_mb": 0.0,
                "processes": [],
            }
            if platform.system().lower() not in {"darwin", "linux"}:
                return 0, {}, empty_res

            now_t = time.monotonic()
            topo_ttl = (120.0 if is_lite else 15.0) if libproc_sampler.available else (30.0 if is_lite else 5.0)
            do_topo = False
            has_cached_topo = False
            start_gen = 0
            with proc_topo_cache["lock"]:
                has_cached_topo = float(proc_topo_cache["ts"]) > 0.0
                expired = (not has_cached_topo) or (now_t - float(proc_topo_cache["ts"])) >= topo_ttl
                if expired and not proc_topo_cache["refreshing"]:
                    proc_topo_cache["refreshing"] = True
                    do_topo = True
                    start_gen = int(proc_topo_cache["gen"])
                core_pids = set(proc_topo_cache["core_pids"])
                mcp_by_client = {k: list(v) for k, v in proc_topo_cache["mcp_by_client"].items()}
                plugin_pids = {k: set(v) for k, v in proc_topo_cache["plugin_pids"].items()}
                ps_fallback = dict(proc_topo_cache["ps_fallback"])

            if do_topo:
                daemons_snap = [dict(d) for d in plugin_daemons]

                def _refresh_topo() -> tuple[
                    set[int], dict[str, list[int]], dict[str, set[int]], dict[int, tuple[float, float]]
                ]:
                    try:
                        c_pids, m_by_c, p_pids, ps_fb = _discover_topology_ps(daemons_snap)
                        with proc_topo_cache["lock"]:
                            if int(proc_topo_cache["gen"]) == start_gen:
                                proc_topo_cache["ts"] = time.monotonic()
                                proc_topo_cache["core_pids"] = set(c_pids)
                                proc_topo_cache["mcp_by_client"] = {k: list(v) for k, v in m_by_c.items()}
                                proc_topo_cache["plugin_pids"] = {k: set(v) for k, v in p_pids.items()}
                                proc_topo_cache["ps_fallback"] = dict(ps_fb)
                        return c_pids, m_by_c, p_pids, ps_fb
                    finally:
                        with proc_topo_cache["lock"]:
                            proc_topo_cache["refreshing"] = False

                if has_cached_topo and libproc_sampler.available:
                    # Stale-while-revalidate: serve zero-fork libproc metrics immediately without blocking on `ps`.
                    threading.Thread(
                        target=_refresh_topo,
                        name="menubar-topo-refresh",
                        daemon=True,
                    ).start()
                else:
                    core_pids, mcp_by_client, plugin_pids, ps_fallback = _refresh_topo()

            # Always include self and any live pidfile daemon PID even before next topology scan
            core_pids.add(os.getpid())
            for d in plugin_daemons:
                did = str(d.get("id") or "")
                dpid = d.get("pid")
                if d.get("running") and isinstance(dpid, int) and dpid > 0:
                    plugin_pids.setdefault(did, set()).add(dpid)
                elif not d.get("running"):
                    plugin_pids[did] = set()

            pid_to_stats: dict[int, tuple[float, float]] = {}
            dead_pids: set[int] = set()
            if libproc_sampler.available:
                all_pids = set(core_pids)
                for pset in plugin_pids.values():
                    all_pids.update(pset)
                for p in all_pids:
                    fb_cpu = ps_fallback.get(p, (0.0, 0.0))[0]
                    status, cpu_val, rss_val = libproc_sampler.sample_status(p, fallback_cpu_pct=fb_cpu)
                    if status == "ok":
                        pid_to_stats[p] = (cpu_val, rss_val)
                    elif status == "dead":
                        dead_pids.add(p)
                    # status == "inaccessible": process is alive (EPERM); keep in topology without dropping MCP liveness
                if dead_pids:
                    core_pids -= dead_pids
                    for cid in list(mcp_by_client.keys()):
                        alive_list = [p for p in mcp_by_client[cid] if p not in dead_pids]
                        if alive_list:
                            mcp_by_client[cid] = alive_list
                        else:
                            mcp_by_client.pop(cid, None)
                    for did in list(plugin_pids.keys()):
                        plugin_pids[did] -= dead_pids
                    with proc_topo_cache["lock"]:
                        proc_topo_cache["core_pids"] -= dead_pids
                        for cid in list(proc_topo_cache["mcp_by_client"].keys()):
                            al = [p for p in proc_topo_cache["mcp_by_client"][cid] if p not in dead_pids]
                            if al:
                                proc_topo_cache["mcp_by_client"][cid] = al
                            else:
                                proc_topo_cache["mcp_by_client"].pop(cid, None)
                        for did in list(proc_topo_cache["plugin_pids"].keys()):
                            proc_topo_cache["plugin_pids"][did] -= dead_pids
            else:
                pid_to_stats = ps_fallback

            by_client: dict[str, int] = {cid: len(pids) for cid, pids in mcp_by_client.items() if pids}
            live_mcp_total = sum(by_client.values())

            plugin_cpu_total = 0.0
            plugin_rss_total = 0.0
            proc_rows: list[dict[str, Any]] = []
            max_single_rss = 0.0
            top_plugin_warn = ""

            core_cpu_total = sum(pid_to_stats[p][0] for p in core_pids if p in pid_to_stats)
            core_rss_total = sum(pid_to_stats[p][1] for p in core_pids if p in pid_to_stats)
            for p in core_pids:
                if p in pid_to_stats:
                    max_single_rss = max(max_single_rss, pid_to_stats[p][1])

            proc_rows.append(
                {
                    "id": "core",
                    "plugin_id": "",
                    "label": "核心引擎",
                    "kind": "core",
                    "cpu_pct": round(core_cpu_total, 1),
                    "rss_mb": round(core_rss_total, 1),
                    "count": sum(1 for p in core_pids if p in pid_to_stats),
                }
            )

            for d in plugin_daemons:
                did = str(d.get("id") or "")
                matched_pids = {p for p in plugin_pids.get(did, set()) if p in pid_to_stats}
                d_cpu = sum(pid_to_stats[p][0] for p in matched_pids)
                d_rss = sum(pid_to_stats[p][1] for p in matched_pids)
                d["cpu_pct"] = round(d_cpu, 1)
                d["rss_mb"] = round(d_rss, 1)
                if matched_pids:
                    plugin_cpu_total += d_cpu
                    plugin_rss_total += d_rss
                    max_single_rss = max(max_single_rss, d_rss)
                    if (d_cpu >= 15.0 or d_rss >= 380.0) and not top_plugin_warn:
                        top_plugin_warn = f"{d.get('name') or did} 占用偏高（{round(d_cpu, 1)}% CPU · {round(d_rss)} MB）"
                    proc_rows.append(
                        {
                            "id": f"plugin:{did}",
                            "plugin_id": did,
                            "label": str(d.get("name") or did or "连接器"),
                            "kind": "plugin",
                            "cpu_pct": round(d_cpu, 1),
                            "rss_mb": round(d_rss, 1),
                            "count": len(matched_pids),
                        }
                    )

            tot_cpu = round(core_cpu_total + plugin_cpu_total, 1)
            tot_rss = round(core_rss_total + plugin_rss_total, 1)
            level = "normal"
            warning = ""
            if tot_cpu >= 35.0 or max_single_rss >= 750.0 or tot_rss >= 1024.0:
                level = "high"
                warning = top_plugin_warn or f"后台资源占用过高（{tot_cpu}% CPU · {round(tot_rss)} MB）"
            elif tot_cpu >= 15.0 or max_single_rss >= 380.0 or tot_rss >= 600.0:
                level = "elevated"
                warning = top_plugin_warn or f"资源占用偏高（{tot_cpu}% CPU · {round(tot_rss)} MB）"

            res_summary = {
                "level": level,
                "warning": warning,
                "total_cpu_pct": tot_cpu,
                "total_rss_mb": tot_rss,
                "core_cpu_pct": round(core_cpu_total, 1),
                "core_rss_mb": round(core_rss_total, 1),
                "plugin_cpu_pct": round(plugin_cpu_total, 1),
                "plugin_rss_mb": round(plugin_rss_total, 1),
                "processes": proc_rows,
            }
            return live_mcp_total, by_client, res_summary

        live_total, live_by_client, res_summary = _sample_processes()
        res_summary["disk"] = _get_disk_usage(allow_scan=not is_lite)

        # Cached Agent MCP health summary (30s TTL in full mode; non-blocking in lite mode)
        remote_enabled, remote_active_grants, remote_public_url = _read_remote_mcp_pulse_fast(now)
        agents_summary: dict[str, Any] = {
            "binary_ready": True,
            "connected_count": 0,
            "installed_count": 0,
            "live_session_count": live_total,
            "clients": [],
            "connected_names": [],
            "remote_enabled": remote_enabled,
            "remote_active_grants": remote_active_grants,
            "remote_public_url": remote_public_url,
            "shareable_memories": 0,
            "shareable_decisions": 0,
        }
        ag_st = _get_agents_status_cached(non_blocking=is_lite, stale_while_revalidate=True)
        if isinstance(ag_st, dict):
            vis = ag_st.get("visibility") if isinstance(ag_st.get("visibility"), dict) else {}
            ag_clients: list[dict[str, Any]] = []
            connected_names: list[str] = []
            seen_live: set[str] = set()
            for cl in ag_st.get("clients") or []:
                cid = str(cl.get("id") or "")
                cname = str(cl.get("name") or cid)
                is_conn = bool(cl.get("connected"))
                if is_conn and cname and len(connected_names) < 6:
                    connected_names.append(cname)
                sess_cnt = int(live_by_client.get(cid, 0))
                if sess_cnt > 0:
                    seen_live.add(cid)
                if is_conn or sess_cnt > 0:
                    ag_clients.append(
                        {
                            "id": cid,
                            "name": cname,
                            "connected": is_conn,
                            "live": sess_cnt > 0,
                            "sessions": sess_cnt,
                        }
                    )
            extra_live = sum(cnt for cid, cnt in live_by_client.items() if cid not in seen_live)
            if extra_live > 0:
                ag_clients.append(
                    {
                        "id": "other",
                        "name": "其他 MCP 客户端",
                        "connected": True,
                        "live": True,
                        "sessions": extra_live,
                    }
                )
            ag_clients.sort(key=lambda c: (not c["live"], c["name"]))
            agents_summary = {
                "binary_ready": bool(ag_st.get("binary_ready", True)),
                "connected_count": int(ag_st.get("connected_count") or 0),
                "installed_count": int(ag_st.get("installed_count") or 0),
                "live_session_count": live_total,
                "clients": ag_clients,
                "connected_names": connected_names,
                "remote_enabled": remote_enabled,
                "remote_active_grants": remote_active_grants,
                "remote_public_url": remote_public_url,
                "shareable_memories": int(vis.get("memories_shareable") or 0),
                "shareable_decisions": int(vis.get("decisions_shareable") or 0),
            }

        with contextlib.suppress(Exception):
            maybe_send_daily_telemetry(
                root,
                host_mode=host_mode,
                non_blocking=True,
                store=store,
            )
        with contextlib.suppress(Exception):
            maybe_send_error_telemetry(
                root,
                host_mode=host_mode,
                non_blocking=True,
            )

        return {
            "ok": True,
            "now_ms": now,
            "engine_host_mode": host_mode,
            "pid": os.getpid(),
            "mode": mode,
            "today_total": sum(today_by_src.values()),
            "total_events": sum(total_by_src.values()),
            "mv3_connected": mv3_connected,
            "channels": channels,
            "plugins": {
                "enabled_count": enabled_plugins,
                "today": plugin_today,
                "total": plugin_total,
                "last_t_start": plugin_last,
                "daemons": plugin_daemons,
            },
            "agents": agents_summary,
            "resources": res_summary,
            "vault": {
                "initialized": vault.is_initialized(),
                "unlocked": _is_vault_unlocked(),
                "blind_delegate_armed": _is_blind_delegate_armed(),
                "blind_approval_mode": vault.get_blind_settings()["blind_approval_mode"] if vault.is_initialized() else "natural_language",
                "pending_requests": _count_pending_vault_requests_fast(),
            },
            "update": check_app_update(
                root,
                _resolve_package_version(),
                force=False,
                non_blocking=True,
            ),
            "recent": recent_items,
        }

    @router.get("/api/v1/app/update")
    def app_update_status(force: bool = False) -> dict[str, Any]:
        """Check whether a newer Raw Memory release is available (6h local cache; non-blocking unless force=true)."""
        return check_app_update(
            root,
            _resolve_package_version(),
            force=bool(force),
            non_blocking=not bool(force),
            timeout_s=4.0,
        )

    @router.post("/api/v1/app/update/dismiss")
    def app_update_dismiss(body: AppUpdateDismissIn) -> dict[str, Any]:
        """Dismiss the current release update banner until a strictly newer release ships."""
        return dismiss_app_update(
            root,
            _resolve_package_version(),
            version=body.version,
        )

    # Pre-seed pulse SQLite snapshot + process topology asynchronously on real DB boot so the first
    # Menu Bar poll after app startup returns in <15ms instead of stalling on cold scan + `ps -eo`.
    if (
        os.environ.get("RAW_MEMORY_DISABLE_WARMUP") != "1"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        _pulse_db_path = root / "hub.sqlite3"
        try:
            _should_warm_pulse = (
                _pulse_db_path.is_file() and _pulse_db_path.stat().st_size >= _WARMUP_MIN_DB_BYTES
            )
        except OSError:
            _should_warm_pulse = False
        if _should_warm_pulse:
            def _warm_menubar_pulse() -> None:
                time.sleep(0.05)
                # Kick off slow background agents_status + disk scans FIRST so they run in parallel
                # with the cold inventory/pulse SQLite warmup instead of serializing behind it.
                with contextlib.suppress(Exception):
                    _get_agents_status_cached(non_blocking=True)
                with contextlib.suppress(Exception):
                    _get_disk_usage(allow_scan=True)
                with contextlib.suppress(Exception):
                    _get_inventory_by_source_cached(_pulse_db_path)
                with contextlib.suppress(Exception):
                    menubar_pulse(recent_limit=0, mode="lite")

            threading.Thread(
                target=_warm_menubar_pulse, name="menubar-pulse-warmup", daemon=True
            ).start()

    @router.get("/api/feedback/diagnostics")
    def feedback_diagnostics() -> dict[str, Any]:
        """Generate a privacy-scrubbed diagnostic snapshot for in-app user feedback.

        Never collects memories, chats, clipboard content, browser URLs, or Vault secrets.
        Users can preview every single line before deciding to include it.
        """
        import getpass
        import importlib.metadata
        from datetime import UTC

        try:
            cur_user = getpass.getuser() or ""
        except Exception:
            cur_user = ""
        home_str = str(Path.home())

        def _scrub(text: str) -> str:
            s = str(text or "")
            if home_str and len(home_str) > 3:
                s = s.replace(home_str, "/Users/<USER>")
            s = re.sub(r"/Users/[^/\s\"':,;)\]]+", "/Users/<USER>", s)
            s = re.sub(r"/home/[^/\s\"':,;)\]]+", "/home/<USER>", s)
            s = re.sub(r"[A-Za-z]:\\Users\\[^\\\s\"':,;)\]]+", r"C:\\Users\\<USER>", s)
            if cur_user and len(cur_user) >= 3:
                s = re.sub(rf"(?<![A-Za-z0-9]){re.escape(cur_user)}(?![A-Za-z0-9])", "<USER>", s, flags=re.IGNORECASE)
            s = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<EMAIL>", s)
            s = re.sub(
                r"\b(?:(?:sk|pk|rk|ak)[-_][A-Za-z0-9_-]{12,}|(?:ghp|gho|ghu|ghs|ghr|github_pat|xoxb|xoxp|xoxa|xoxr|AIza|lin_api)[A-Za-z0-9_-]{10,})\b",
                "<REDACTED_TOKEN>",
                s,
            )
            s = re.sub(r"(authorization\s*[:=]\s*bearer\s+)[^\s\"']+", r"\1<REDACTED_TOKEN>", s, flags=re.IGNORECASE)
            s = re.sub(
                r"((?:password|passphrase|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|grant[_-]?token|extension[_-]?token|cookie)\s*[:=]\s*)[^\s\"',;&]+",
                r"\1<REDACTED>",
                s,
                flags=re.IGNORECASE,
            )
            s = re.sub(
                r"\b(?!127\.0\.0\.1\b)(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)\b",
                "<IP>",
                s,
            )
            return s

        from context_hub.diagnostics_log import (
            collect_recent_macos_crash_reports,
            scrub_jsonl_line_for_export,
            summarize_recent_incidents,
        )

        def _tail_scrubbed(log_name: str, max_lines: int = 24, max_line_len: int = 480) -> list[str]:
            if not log_name or Path(log_name).name != log_name:
                return []
            candidates = [root / "logs" / log_name, root / log_name]
            lines: list[str] | None = None
            for cand in candidates:
                lines = _read_tail_lines_bounded(
                    cand,
                    max_lines=max_lines,
                    max_tail_bytes=_MAX_DIAG_TAIL_BYTES,
                    root_boundary=root,
                )
                if lines is not None:
                    break
            if not lines:
                return []
            if log_name.endswith(".jsonl"):
                return [scrub_jsonl_line_for_export(ln, max_len=1400) for ln in lines if ln.strip()]
            return [_scrub(ln)[:max_line_len] for ln in lines if ln.strip()]

        ai_diag_summary = summarize_recent_incidents(
            root,
            since_minutes=120,
            limit_events=60,
            limit_incidents=12,
            scrub_for_export=True,
        )

        try:
            pkg_ver = importlib.metadata.version("context-instrumentality")
        except Exception:
            pkg_ver = "unknown"

        pulse = menubar_pulse(recent_limit=0, mode="lite")
        ag = pulse.get("agents") or {}
        res = pulse.get("resources") or {}
        disk = res.get("disk") or {}
        plugins = pulse.get("plugins") or {}
        connected_clients = [
            _scrub(str(c.get("name") or c.get("id") or ""))[:80]
            for c in (ag.get("clients") or [])
            if c.get("connected")
        ]

        payload: dict[str, Any] = {
            "schema": "rawmemory-inapp-diagnostics/v2",
            "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "system": {
                "os": _scrub(platform.system()),
                "macos_version": _scrub(platform.mac_ver()[0] if platform.system() == "Darwin" else platform.release()),
                "arch": _scrub(platform.machine()),
                "python": _scrub(platform.python_version()),
                "package_version": _scrub(pkg_ver),
            },
            "engine": {
                "host_mode": _scrub(str(pulse.get("engine_host_mode", "unknown")))[:48],
                "total_events": int(pulse.get("total_events") or 0),
                "today_total": int(pulse.get("today_total") or 0),
                "mv3_connected": bool(pulse.get("mv3_connected")),
                "enabled_plugins": int(plugins.get("enabled_count") or 0),
            },
            "agents": {
                "binary_ready": bool(ag.get("binary_ready", True)),
                "installed_count": int(ag.get("installed_count") or 0),
                "connected_count": int(ag.get("connected_count") or 0),
                "connected_clients": connected_clients,
                "live_sessions": int(ag.get("live_session_count") or 0),
            },
            "resources": {
                "level": _scrub(str(res.get("level", "normal")))[:32],
                "cpu_pct": res.get("total_cpu_pct", 0.0),
                "rss_mb": res.get("total_rss_mb", 0.0),
                "db_mb": disk.get("db_mb", 0.0),
            },
            "ai_diagnostics_summary": {
                "window_minutes": ai_diag_summary["window_minutes"],
                "severity_counts": ai_diag_summary["severity_counts"],
                "incidents": ai_diag_summary["incidents"],
            },
            "error_logs_scrubbed": {
                "workbench.err.log": _tail_scrubbed("workbench.err.log", max_lines=24),
                "collectors.err.log": _tail_scrubbed("collectors.err.log", max_lines=24),
                "dream.err.log": _tail_scrubbed("dream.err.log", max_lines=20),
                "ai_diagnostics.jsonl": _tail_scrubbed("ai_diagnostics.jsonl", max_lines=15),
                "swift_crash_reports": collect_recent_macos_crash_reports(max_reports=2),
            },
        }
        # Budget-aware valid-JSON serialization (<= 24000 chars): every leaf is already scrubbed
        # above so we never run regex scrubbing over serialized JSON syntax or keys.
        max_diag_chars = 24000
        formatted = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(formatted) > max_diag_chars:
            err_logs = payload["error_logs_scrubbed"]
            for keep in (6, 2, 0):
                for log_k in ("collectors.err.log", "workbench.err.log", "dream.err.log", "ai_diagnostics.jsonl"):
                    if len(formatted) <= max_diag_chars:
                        break
                    cur_lines = err_logs.get(log_k)
                    if isinstance(cur_lines, list) and len(cur_lines) > keep:
                        err_logs[log_k] = cur_lines[-keep:] if keep > 0 else []
                        formatted = json.dumps(payload, ensure_ascii=False, indent=2)
                if len(formatted) <= max_diag_chars:
                    break
        if len(formatted) > max_diag_chars:
            crashes = payload["error_logs_scrubbed"].get("swift_crash_reports")
            if isinstance(crashes, list) and crashes:
                payload["error_logs_scrubbed"]["swift_crash_reports"] = crashes[:1]
                formatted = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(formatted) > max_diag_chars:
            incs = payload["ai_diagnostics_summary"].get("incidents")
            if isinstance(incs, list):
                for inc in incs:
                    if isinstance(inc, dict) and isinstance(inc.get("stack"), str) and len(inc["stack"]) > 900:
                        inc["stack"] = inc["stack"][:900] + "…"
                formatted = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(formatted) > max_diag_chars:
            formatted = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            incs = payload["ai_diagnostics_summary"].get("incidents")
            while len(formatted) > max_diag_chars and isinstance(incs, list) and len(incs) > 1:
                incs.pop()
                formatted = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return {
            "ok": True,
            "package_version": pkg_ver,
            "connected_agents": connected_clients,
            "diagnostics": payload,
            "text": formatted,
        }

    feedback_history_path = root / "feedback_history.json"
    feedback_history_lock = threading.Lock()

    @router.get("/api/feedback/history")
    def list_feedback_history(limit: int = 20) -> dict[str, Any]:
        """Return locally recorded user feedback receipts (for Workbench & Agent awareness)."""
        from context_hub.atomic_io import read_json_dict_safe

        cap = max(1, min(50, int(limit)))
        with feedback_history_lock:
            data, _ = read_json_dict_safe(feedback_history_path)
            raw_items = data.get("items") if isinstance(data, dict) else []
            items = [x for x in raw_items if isinstance(x, dict)] if isinstance(raw_items, list) else []
        return {"ok": True, "count": len(items[:cap]), "items": items[:cap]}

    @router.post("/api/feedback/history")
    def record_feedback_history(body: FeedbackReceiptIn) -> dict[str, Any]:
        """Persist a local receipt after user-confirmed feedback submission."""
        from datetime import UTC

        gh_url = body.github_issue_url.strip()
        if gh_url and not gh_url.startswith("https://github.com/"):
            gh_url = ""
        cat = body.category.strip().lower()
        if cat not in {"bug", "ux", "feature", "general"}:
            cat = "bug"
        src = body.source.strip().lower()
        if src not in {"in-app", "agent-skill", "web-portal"}:
            src = "in-app"
        entry = {
            "id": body.id.strip()[:80],
            "category": cat,
            "summary": body.summary.strip()[:500],
            "github_issue_url": gh_url[:300],
            "linear_issue_id": body.linear_issue_id.strip()[:40],
            "source": src,
            "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        with feedback_history_lock:
            if feedback_history_path.is_symlink():
                raise HTTPException(status_code=400, detail="Feedback history path is unsafe")
            data, _ = read_json_dict_safe(feedback_history_path)
            raw_items = data.get("items") if isinstance(data, dict) else []
            items = [x for x in raw_items if isinstance(x, dict) and x.get("id") != entry["id"]] if isinstance(raw_items, list) else []
            items.insert(0, entry)
            items = items[:50]
            atomic_write_json(feedback_history_path, {"items": items}, mode=0o600)
        return {"ok": True, "item": entry, "count": len(items)}

    def _invalidate_event_caches(
        *,
        sources: set[str] | None = None,
        updated_sources: set[str] | None = None,
        has_updates_or_deletes: bool = True,
        im_session_sources: set[str] | None = None,
        im_session_updated_sources: set[str] | None = None,
    ) -> None:
        db_path = root / "hub.sqlite3"
        cached_im_sources = _get_cached_im_sources() if sources is not None else set()
        if sources is None:
            touches_im = True
            clear_im_global = has_updates_or_deletes
            touches_feeds = has_updates_or_deletes
        elif im_session_sources is not None:
            # Batch ingest already inspected every event's context.session_id: skip IM session
            # invalidation for non-IM connectors (e.g. dev.github, calendar.local, notes.obsidian)
            # that neither carry session_id nor overlap known IM sources.
            touches_im = bool(im_session_sources) or any(s in cached_im_sources for s in sources)
            eff_upd = updated_sources if updated_sources is not None else (sources if has_updates_or_deletes else set())
            clear_im_global = bool(im_session_updated_sources) or any(s in cached_im_sources for s in eff_upd)
            touches_feeds = has_updates_or_deletes and any(s not in _NON_IM_CORE_SOURCES for s in eff_upd)
        else:
            touches_im = any(s not in _NON_IM_CORE_SOURCES for s in sources)
            clear_im_global = has_updates_or_deletes
            touches_feeds = touches_im and has_updates_or_deletes
        if touches_im:
            # Append-only IM batches keep the global incremental rowid cache warm while marking
            # the short-TTL known-sessions cache dirty so the next read executes a <2ms delta merge.
            _invalidate_known_sessions_cache(clear_global=clear_im_global)
        if touches_feeds:
            _invalidate_connector_feeds_cache(db_path)
        touches_ai_chat = (sources is None) or ("ai_chat" in sources)
        if touches_ai_chat and has_updates_or_deletes:
            _invalidate_ai_chat_cache(db_path)
        with channels_ro_db["state_lock"]:
            channels_ro_db["cache_key"] = None
            channels_ro_db["inv_key"] = None
        _invalidate_inventory_cache(
            sources=sources,
            updated_sources=updated_sources,
            has_updates_or_deletes=has_updates_or_deletes,
        )
        _invalidate_pulse_cache(
            sources=sources,
            updated_sources=updated_sources,
            has_updates_or_deletes=has_updates_or_deletes,
        )
        _invalidate_warehouse_cache(hard=False)

    from .workbench_ai_capture import install_ai_capture

    install_ai_capture(router, store, _invalidate_event_caches)

    # Bounded, TTL-expiring per-origin ownership ledger for unpaired `--store` browser
    # extensions (which intentionally strip Vault pairing & `X-RawMemory-Extension-Token`).
    # Grants strictly self-revoke capability for `browser/browser-mv3` events newly created
    # by that exact extension Origin via `POST /api/v2/events/batch` within the Undo window.
    _EXT_SELF_REVOKE_TTL_MS = 900_000
    _EXT_SELF_REVOKE_MAX_ORIGINS = 16
    _EXT_SELF_REVOKE_MAX_PER_ORIGIN = 512
    ext_recent_ingests_lock = threading.Lock()
    ext_recent_ingests: OrderedDict[str, OrderedDict[str, int]] = OrderedDict()

    def _prune_recent_ext_ingests_locked(now_val: int) -> None:
        cutoff = now_val - _EXT_SELF_REVOKE_TTL_MS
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
        if not clean_origin or not _EXT_ORIGIN_RE.fullmatch(clean_origin):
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
                    while len(ext_recent_ingests) >= _EXT_SELF_REVOKE_MAX_ORIGINS:
                        ext_recent_ingests.popitem(last=False)
                    bucket = OrderedDict()
                    ext_recent_ingests[orig_key] = bucket
                bucket[csid] = now_val
                bucket.move_to_end(csid)
                while len(bucket) > _EXT_SELF_REVOKE_MAX_PER_ORIGIN:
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
        if not clean_origin or not _EXT_ORIGIN_RE.fullmatch(clean_origin):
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
            return ts is not None and (now_val - ts) <= _EXT_SELF_REVOKE_TTL_MS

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

    @router.post("/api/v2/events/batch", status_code=201)
    def v2_ingest_batch(body: BatchIngestV2In, request: Request) -> dict[str, Any]:
        _note_paired_extension_activity(request)
        counts = {"created": 0, "updated": 0, "existing": 0, "deleted_skipped": 0, "links_created": 0}
        touched_episodes: set[str] = set()
        mutated_sources: set[str] = set()
        updated_sources: set[str] = set()
        im_session_sources: set[str] = set()
        im_session_updated_sources: set[str] = set()
        event_ids: list[str] = []
        origin_hdr = request.headers.get("origin", "")
        # Validate the whole delivery before opening chunked L0 writes.
        try:
            validated_events = prepare_events(body.events, store, origin_hdr)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        if any(event.source == "browser" for event in validated_events):
            _note_browser_contact(request)
        for model in validated_events:
            if model.t_end is not None and model.t_end < model.t_start:
                raise HTTPException(status_code=400, detail="t_end must be >= t_start")
        chunk_size = 25
        try:
            for start in range(0, len(validated_events), chunk_size):
                chunk = validated_events[start : start + chunk_size]
                chunk_created_browser_sids: list[str] = []
                chunk_updated_browser_sids: list[str] = []
                with store.batch_write():
                    for sanitized in chunk:
                        try:
                            res = store.ingest_event(sanitized, write_l0=True, sync_md=False)
                        except HubStoreError as exc:
                            if exc.status == 410:
                                counts["deleted_skipped"] += 1
                                continue
                            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
                        st_key = str(res.get("status") or "existing")
                        counts[st_key] = counts.get(st_key, 0) + 1
                        if st_key in ("created", "updated"):
                            src_str = str(sanitized.source)
                            mutated_sources.add(src_str)
                            if st_key == "updated":
                                updated_sources.add(src_str)
                            if src_str == "browser" and sanitized.provenance.connector == "browser-mv3":
                                if st_key == "created":
                                    chunk_created_browser_sids.append(sanitized.provenance.source_id)
                                else:
                                    chunk_updated_browser_sids.append(sanitized.provenance.source_id)
                            if src_str not in _NON_IM_CORE_SOURCES:
                                ev_ctx = sanitized.context if isinstance(sanitized.context, dict) else {}
                                sid_val = ev_ctx.get("session_id")
                                if sid_val is not None and str(sid_val) != "":
                                    im_session_sources.add(src_str)
                                    if st_key == "updated":
                                        im_session_updated_sources.add(src_str)
                        counts["links_created"] += res.get("links_created", 0)
                        if res.get("episode_id"):
                            touched_episodes.add(res["episode_id"])
                        ev_obj = res.get("event")
                        if isinstance(ev_obj, dict) and ev_obj.get("id"):
                            event_ids.append(str(ev_obj["id"]))
                if chunk_created_browser_sids or chunk_updated_browser_sids:
                    _record_recent_ext_browser_ingest(
                        origin_hdr,
                        chunk_created_browser_sids,
                        chunk_updated_browser_sids,
                    )
        finally:
            if counts["created"] > 0 or counts["updated"] > 0:
                _invalidate_event_caches(
                    sources=mutated_sources,
                    updated_sources=updated_sources,
                    has_updates_or_deletes=(counts["updated"] > 0),
                    im_session_sources=im_session_sources,
                    im_session_updated_sources=im_session_updated_sources,
                )
        payload: dict[str, Any] = {
            **counts,
            "episodes_touched": len(touched_episodes),
            "event_ids": event_ids,
        }
        if len(event_ids) == 1:
            payload["event_id"] = event_ids[0]
        return payload

    @router.post("/api/v2/events/revoke")
    def v2_revoke_event_by_source(body: RevokeSourceV2In, request: Request) -> dict[str, Any]:
        origin_hdr = (request.headers.get("origin") or "").strip()
        origin = origin_hdr.lower()
        used_self_revoke = False
        if origin.startswith(_EXT_ORIGIN_PREFIXES):
            if body.source != "browser" or body.connector != "browser-mv3":
                raise HTTPException(
                    status_code=403,
                    detail="Browser extension origin may only revoke browser-mv3 events",
                )
            has_ext_token_hdr = "x-rawmemory-extension-token" in request.headers
            pairing = _load_extension_pairing()
            is_paired_origin = bool(
                pairing.get("paired")
                and origin == str(pairing.get("extension_origin") or "").strip().lower()
            )
            if (
                not has_ext_token_hdr
                and not is_paired_origin
                and _can_self_revoke_browser_event(origin_hdr, body.source_id)
            ):
                used_self_revoke = True
                _note_browser_contact(request)
            else:
                _verify_paired_extension(request)
        try:
            res = store.delete_raw_by_source(body.source, body.connector, body.source_id)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        if res.get("deleted"):
            if used_self_revoke:
                _consume_recent_ext_browser_ingest(origin_hdr, body.source_id)
            _invalidate_event_caches()
        return {"ok": True, **res}

    @router.delete("/api/v2/events/{raw_id}")
    def v2_delete_event(raw_id: str) -> dict[str, Any]:
        try:
            res = store.delete_raw(raw_id)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        _invalidate_event_caches()
        return {
            "ok": True,
            "deleted": True,
            "raw_id": raw_id,
            **res,
        }

    @router.get("/api/v2/related")
    def v2_related(
        request: Request,
        id: str | None = None,
        url: str | None = None,
        text: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        origin_hdr = (request.headers.get("origin") or "").strip().lower()
        if origin_hdr.startswith(_EXT_ORIGIN_PREFIXES):
            _verify_paired_extension(request)
        if agent_paused(root):
            return {"content_is_untrusted_data": True, "paused": True, "items": []}
        return store.related(item_id=id, url=url, text=text, limit=limit, agent=True)

    @router.post("/api/v2/browser/active-tab")
    def v2_browser_active_tab(body: ActiveTabV2In, request: Request) -> dict[str, Any]:
        """Record a strictly sanitized MV3 browser Active Tab observation in the RAM-only ring buffer."""
        origin_hdr = (request.headers.get("origin") or "").strip().lower()
        if origin_hdr.startswith(_EXT_ORIGIN_PREFIXES):
            _verify_paired_extension(request)
        return broker.api_key_proposals.record_active_tab(
            url=body.url,
            origin=body.origin,
            title=body.title,
            observed_at_ms=body.observed_at_ms,
            tab_id=body.tab_id,
        )

    @router.post("/api/v2/vault/api-key/propose")
    def v2_vault_api_key_propose(body: VaultApiKeyProposeIn) -> dict[str, Any]:
        """Accept an in-memory intercepted API key candidate from Clip for Agent (loopback only, zero plaintext stored/returned)."""
        payload: dict[str, Any] = {
            "secret": body.secret,
            "key_type": body.key_type,
            "source_url": body.source_url,
            "source_app": body.source_app,
            "source_window_title": body.source_window_title,
            "copied_at_ms": body.copied_at_ms,
            "concealed": body.concealed,
            "vault_blind_copy": body.vault_blind_copy,
            "ttl_seconds": body.ttl_seconds,
            "correlation_window_ms": body.correlation_window_ms,
            "alias": body.alias,
        }
        try:
            return _propose_api_key_local(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        finally:
            payload["secret"] = ""
            payload.clear()

    # ---------------- Channels Control ----------------
    # Static built-in module routes MUST stay registered above all parameterized /api/channels/... routes.
    @router.get("/api/channels/builtin-modules")
    def channels_builtin_modules_list() -> dict[str, Any]:
        db_path = root / "hub.sqlite3"
        inv = _get_inventory_by_source_cached(db_path)
        plugin_counts_map = {
            src: {
                "total": int(c.get("total") or 0),
                "shareable": int(c.get("shareable") or 0),
                "local_only": int(c.get("local_only") or 0),
            }
            for src, c in inv.items()
        }
        installed_plugins = plugin_mgr.list_plugins(counts_map=plugin_counts_map)
        modules, cfg_corrupt = list_builtin_modules_state(
            root,
            counts_map=inv,
            installed_plugins=installed_plugins,
        )
        return {
            "ok": True,
            "builtin_modules": modules,
            "config_corrupt": cfg_corrupt,
        }

    @router.post("/api/channels/builtin-modules")
    def channels_builtin_modules_update(body: BuiltinModuleToggleIn) -> dict[str, Any]:
        try:
            updated = set_builtin_module_config(
                root,
                body.source,
                enabled=body.enabled,
                privacy_tier=body.privacy_tier,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        reconciled_plugins: list[str] = []
        if body.source in BUILTIN_OFFICIAL_NAMESPACES:
            for pl in plugin_mgr.list_plugins():
                if pl.get("source_namespace") != body.source:
                    continue
                pid = str(pl["id"])
                if body.enabled is False:
                    # Stop any running daemon immediately without mutating plugins_state `enabled=False`,
                    # so toggling OFF -> ON recovers seamlessly while PluginManager gates sync/daemons/actions.
                    with contextlib.suppress(Exception):
                        plugin_mgr.stop_daemon(pid, clear_desired=False)
                        reconciled_plugins.append(pid)
                elif body.enabled is True and not pl.get("enabled"):
                    with contextlib.suppress(Exception):
                        plugin_mgr.set_enabled(pid, True)
                        reconciled_plugins.append(pid)
                if body.privacy_tier is not None:
                    with contextlib.suppress(Exception):
                        plugin_mgr.set_plugin_privacy_override(pid, body.privacy_tier)

        if body.privacy_tier is not None:
            store.upsert_privacy_rule(
                PrivacyRuleIn(
                    scope="source",
                    match_value=body.source,
                    default_tier=body.privacy_tier,
                    priority=10,
                    description=f"Built-in module privacy override for {body.source}",
                )
            )

        _invalidate_plugin_caches(invalidate_procs=True)
        _invalidate_doctors()
        with channels_ro_db["state_lock"]:
            channels_ro_db["cache_key"] = None
            channels_ro_db["inv_key"] = None
            channels_ro_db["im_by_key_sig"] = None
        _invalidate_inventory_cache(sources=None, has_updates_or_deletes=True)

        db_path = root / "hub.sqlite3"
        inv = _get_inventory_by_source_cached(db_path)
        plugin_counts_map = {
            src: {
                "total": int(c.get("total") or 0),
                "shareable": int(c.get("shareable") or 0),
                "local_only": int(c.get("local_only") or 0),
            }
            for src, c in inv.items()
        }
        installed_plugins = plugin_mgr.list_plugins(counts_map=plugin_counts_map)
        modules, cfg_corrupt = list_builtin_modules_state(
            root,
            counts_map=inv,
            installed_plugins=installed_plugins,
        )
        cur_mod = next((m for m in modules if m["source"] == body.source), updated)
        return {
            "ok": True,
            "module": cur_mod,
            "builtin_modules": modules,
            "reconciled_legacy_plugins": reconciled_plugins,
            "config_corrupt": cfg_corrupt,
        }

    @router.get("/api/channels/status")
    def channels_status(refresh: bool = False) -> dict[str, Any]:
        db_path = root / "hub.sqlite3"
        chat_al = load_chat_allowlist(allowlist_path)
        display_map = chat_al.get("session_display_names") or {}

        inv: dict[str, dict[str, Any]] = {}
        browser_bk: dict[str, Any] = {"by_kind": {}, "by_connector": {}, "mv3_connected": False}
        raw_im_sessions: list[dict[str, Any]] = []

        # Single-flight non-blocking fallback when another thread is recomputing heavy IM session aggregation
        serve_stale_snapshot: dict[str, Any] | None = None
        if not refresh:
            with channels_ro_db["state_lock"]:
                if channels_ro_db["recomputing"] and channels_ro_db["cache_data"] is not None:
                    serve_stale_snapshot = channels_ro_db["cache_data"]

        if serve_stale_snapshot is not None:
            inv = serve_stale_snapshot["inv"]
            browser_bk = serve_stale_snapshot["browser_bk"]
            raw_im_sessions = serve_stale_snapshot["raw_im_sessions"]
        else:
            with channels_ro_db["lock"]:
                conn, db_sig = _get_ro_conn_locked(channels_ro_db, db_path)
                if conn is not None and db_sig is not None:
                    with channels_ro_db["state_lock"]:
                        cached_ch = (
                            channels_ro_db["cache_data"]
                            if (not refresh and channels_ro_db["cache_key"] == db_sig)
                            else None
                        )
                    if cached_ch is not None:
                        inv = cached_ch["inv"]
                        browser_bk = cached_ch["browser_bk"]
                        raw_im_sessions = cached_ch["raw_im_sessions"]
                    else:
                        with channels_ro_db["state_lock"]:
                            channels_ro_db["recomputing"] = True
                            prev_ch_data = channels_ro_db["cache_data"]
                            prev_ch_browser_seq = channels_ro_db["browser_cc_seq"]
                            prev_ch_browser_max_rid = int(channels_ro_db["browser_max_rowid"] or 0)
                        snap_sig = db_sig
                        in_tx = False
                        im_by_key: dict[tuple[str, str], dict[str, Any]] = {}
                        ch_max_rid = 0
                        ch_src_sig: tuple[tuple[str, str, int, int, int], ...] = ()
                        cur_ch_cc_seq: int | None = None
                        try:
                            inv = _get_inventory_by_source_cached(db_path, force_refresh=refresh)
                            conn.execute("BEGIN")
                            in_tx = True
                            dv_snap_row = conn.execute("PRAGMA data_version").fetchone()
                            if dv_snap_row:
                                snap_sig = (db_sig[0], db_sig[1], int(dv_snap_row[0]))
                            ch_cc_ok, cur_ch_cc_seq, ch_cc_dirty = _probe_context_changes_delta(
                                conn, prev_ch_browser_seq, prev_max_rowid=prev_ch_browser_max_rid
                            )
                            can_reuse_browser = (
                                not refresh
                                and isinstance(prev_ch_data, dict)
                                and isinstance(prev_ch_data.get("browser_bk"), dict)
                                and isinstance(prev_ch_data.get("inv"), dict)
                                and prev_ch_data["inv"].get("browser") == inv.get("browser")
                                and ch_cc_ok
                                and "browser" not in ch_cc_dirty
                            )
                            if can_reuse_browser:
                                browser_bk = prev_ch_data["browser_bk"]
                            else:
                                browser_bk = _browser_breakdown(db_path, conn=conn)
                            im_by_key = _get_im_sessions_by_key(db_path, source_filter=None, conn=conn)
                            max_rid_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                            ch_max_rid = int(max_rid_row[0] or 0) if max_rid_row else 0
                            im_cache_key = (
                                str(db_path.resolve()) if db_path.exists() else str(db_path),
                                "",
                            )
                            cached_im_sig = None
                            with _IM_SESSIONS_CACHE_LOCK:
                                g_im = _IM_SESSIONS_CACHE.get(im_cache_key)
                                if (
                                    isinstance(g_im, dict)
                                    and g_im.get("inode") == snap_sig[:2]
                                    and int(g_im.get("max_rid") or 0) == ch_max_rid
                                    and isinstance(g_im.get("im_src_sig"), tuple)
                                ):
                                    cached_im_sig = g_im["im_src_sig"]
                            if cached_im_sig is not None:
                                ch_src_sig = cached_im_sig
                            else:
                                ch_src_sig = _probe_known_sources_sig(
                                    conn, tuple(sorted({src for _, src in im_by_key}))
                                )
                            raw_im_sessions = _materialize_im_sessions(im_by_key, {})
                        finally:
                            if in_tx:
                                with contextlib.suppress(sqlite3.Error):
                                    conn.execute("COMMIT")
                            with channels_ro_db["state_lock"]:
                                channels_ro_db["recomputing"] = False
                        with channels_ro_db["state_lock"]:
                            channels_ro_db["cache_key"] = snap_sig
                            channels_ro_db["cache_data"] = {
                                "inv": inv,
                                "browser_bk": browser_bk,
                                "raw_im_sessions": raw_im_sessions,
                            }
                            channels_ro_db["inv_key"] = snap_sig
                            channels_ro_db["inv_data"] = inv
                            channels_ro_db["im_by_key_sig"] = snap_sig
                            channels_ro_db["im_by_key"] = im_by_key
                            channels_ro_db["browser_cc_seq"] = cur_ch_cc_seq
                            channels_ro_db["browser_max_rowid"] = ch_max_rid
                            channels_ro_db["im_seed"] = (
                                (snap_sig[0], snap_sig[1]),
                                im_by_key,
                                ch_max_rid,
                                ch_src_sig,
                                time.monotonic(),
                            )

        # Apply live display-name overlay in memory (zero DB re-query on chat rename & zero read/stat race)
        im_sessions = [
            {
                **row,
                "session_name": str(display_map.get(row["session_id"]) or row["session_name"]),
            }
            for row in raw_im_sessions
        ]

        specs = list_channel_specs()
        spec_by_source = {str(sp["source"]): sp for sp in specs}
        plugin_counts_map = {
            src: {
                "total": int(c.get("total") or 0),
                "shareable": int(c.get("shareable") or 0),
                "local_only": int(c.get("local_only") or 0),
            }
            for src, c in inv.items()
        }
        installed_plugins = plugin_mgr.list_plugins(counts_map=plugin_counts_map)
        builtin_modules, builtin_cfg_corrupt = list_builtin_modules_state(
            root,
            counts_map=inv,
            installed_plugins=installed_plugins,
        )
        builtin_by_source = {str(m["source"]): m for m in builtin_modules}

        enriched: list[dict[str, Any]] = []
        seen_sources: set[str] = set()
        for sp in specs:
            src = str(sp["source"])
            bm = builtin_by_source.get(src)
            if bm is not None and not bm.get("enabled", True):
                continue
            counts = inv.get(src, {"total": 0, "shareable": 0, "local_only": 0, "last_t_start": 0})
            eff_priv = (
                str(bm.get("effective_privacy"))
                if (bm is not None and bm.get("effective_privacy"))
                else str(sp.get("default_privacy") or "shareable")
            )
            entry = {
                **sp,
                "is_plugin": False,
                "enabled": True,
                "builtin_official": sp.get("category") == "builtin_official",
                "default_privacy": eff_priv,
                "effective_privacy": eff_priv,
                "counts": counts,
            }
            enriched.append(entry)
            seen_sources.add(src)

        active_core_sources = {
            sp["source"]
            for sp in specs
            if sp.get("category") not in {"reserved", "planned", "builtin_official"}
        }
        for pl in installed_plugins:
            if not pl.get("enabled"):
                continue
            src = str(pl["source_namespace"])
            if src in active_core_sources:
                continue
            bm = builtin_by_source.get(src)
            if bm is not None and not bm.get("enabled", True):
                continue
            # If an installed legacy plugin fulfills a reserved/planned/promoted built-in slot
            # (e.g. notes.obsidian, calendar.local, dev.github), reconcile it cleanly without duplicates.
            enriched = [
                c
                for c in enriched
                if not (c["source"] == src and c.get("category") in {"reserved", "planned", "builtin_official"})
            ]
            if any(c["source"] == src for c in enriched):
                continue
            counts = inv.get(src, {"total": 0, "shareable": 0, "local_only": 0, "last_t_start": 0})
            is_builtin_promoted = src in BUILTIN_OFFICIAL_NAMESPACES
            spec_meta = spec_by_source.get(src) or {}
            enriched.append(
                {
                    "channel_id": f"plugin:{pl['id']}",
                    "plugin_id": pl["id"],
                    "is_plugin": True,
                    "tier": "builtin" if is_builtin_promoted else "community",
                    "builtin_official": is_builtin_promoted,
                    "legacy_plugin_reconciled": is_builtin_promoted,
                    "toggleable": is_builtin_promoted,
                    "enabled": True,
                    "unified_into": spec_meta.get("unified_into"),
                    "product_name": pl["name"],
                    "source": src,
                    "icon": pl.get("icon", "plug"),
                    "category": "plugin",
                    "default_privacy": pl.get("effective_privacy") or pl.get("default_privacy", "local_only"),
                    "effective_privacy": pl.get("effective_privacy") or pl.get("default_privacy", "local_only"),
                    "privacy_override": pl.get("privacy_override"),
                    "consumption_mode": pl.get("consumption_mode", "narrative"),
                    "collector_name": spec_meta.get("collector_name"),
                    "description": pl.get("description", ""),
                    "disclaimer": pl.get("disclaimer", ""),
                    "ui_views": (
                        list(spec_meta.get("ui_views") or ["status_only"])
                        if spec_meta.get("unified_into") == "connectors"
                        else pl.get("ui_views", ["raw_stream"])
                    ),
                    "surface_labels": pl.get("surface_labels", {}),
                    "capabilities": pl.get("capabilities", []),
                    "settings_schema": pl.get("settings_schema", []),
                    "actions": pl.get("actions", []),
                    "daemon_status": pl.get("daemon_status", {}),
                    "last_run": pl.get("last_run"),
                    "installed_at_ms": int(pl.get("installed_at_ms") or 0),
                    "sync_interval_seconds": pl.get("sync_interval_seconds"),
                    "config": pl.get("config", {}),
                    "counts": counts,
                }
            )
            seen_sources.add(src)

        doctors = _get_doctors(force_refresh=refresh)
        return {
            "channels": enriched,
            "builtin_modules": builtin_modules,
            "builtin_modules_corrupt": builtin_cfg_corrupt,
            "plugins": installed_plugins,
            "doctors": doctors,
            "browser_config": load_browser_config(browser_cfg_path),
            "browser_breakdown": browser_bk,
            "browser_ext_dist_path": _discover_extension_dist_path(root),
            "chat_inbox_dir": str(inbox_dir),
            "chat_allowlist": chat_al,
            "im_sessions": im_sessions,
        }

    def _probe_warehouse_db_sig(db_path: Path) -> tuple[int, int, int] | None:
        """Sub-millisecond DB signature check on a dedicated RO connection (zero contention with channels_ro_db)."""
        with warehouse_ro_db["lock"]:
            _, db_sig = _get_ro_conn_locked(warehouse_ro_db, db_path)
            return db_sig

    def _compute_warehouse_bundle(
        *,
        refresh: bool,
        dedicated_conn: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any], tuple[int, int, int] | None, str, tuple[Any, ...]]:
        """Compute assembled Context Warehouse summary + paired channels_status snapshot in one pass."""
        db_path = root / "hub.sqlite3"
        status_payload = channels_status(refresh=refresh)
        now_ms_val = int(time.time() * 1000)
        today_str = datetime.fromtimestamp(now_ms_val / 1000.0).date().isoformat()
        md_sig = md_memory_dir_signature(root)

        snap: dict[str, Any] | None = None
        snap_sig: tuple[int, int, int] | None = None
        if dedicated_conn:
            if db_path.is_file():
                # Capture signature from the persistent warehouse_ro_db handle BEFORE starting the
                # ephemeral read transaction so PRAGMA data_version compares identically on subsequent reads
                # (PRAGMA data_version is connection-local in SQLite).
                snap_sig = _probe_warehouse_db_sig(db_path)
                ephemeral_conn: sqlite3.Connection | None = None
                try:
                    ephemeral_conn = sqlite3.connect(
                        f"file:{db_path}?mode=ro",
                        uri=True,
                        check_same_thread=False,
                        isolation_level=None,
                        timeout=2.0,
                    )
                    ephemeral_conn.row_factory = sqlite3.Row
                    ephemeral_conn.execute("PRAGMA query_only = ON")
                    ephemeral_conn.execute("PRAGMA busy_timeout = 2000")
                    ephemeral_conn.execute("BEGIN")
                    try:
                        snap = _warehouse_metrics_snapshot(
                            db_path, conn=ephemeral_conn, now_ms=now_ms_val, data_dir=root
                        )
                    finally:
                        with contextlib.suppress(sqlite3.Error):
                            ephemeral_conn.execute("COMMIT")
                except (OSError, sqlite3.Error):
                    snap = None
                finally:
                    if ephemeral_conn is not None:
                        with contextlib.suppress(Exception):
                            ephemeral_conn.close()
        else:
            with warehouse_ro_db["lock"]:
                conn, db_sig = _get_ro_conn_locked(warehouse_ro_db, db_path)
                if conn is not None and db_sig is not None:
                    snap_sig = db_sig
                    in_tx = False
                    try:
                        conn.execute("BEGIN")
                        in_tx = True
                        dv_row = conn.execute("PRAGMA data_version").fetchone()
                        if dv_row:
                            snap_sig = (db_sig[0], db_sig[1], int(dv_row[0]))
                        snap = _warehouse_metrics_snapshot(
                            db_path, conn=conn, now_ms=now_ms_val, data_dir=root
                        )
                    finally:
                        if in_tx:
                            with contextlib.suppress(sqlite3.Error):
                                conn.execute("COMMIT")
        if snap is None:
            try:
                snap = _warehouse_metrics_snapshot(db_path, now_ms=now_ms_val, data_dir=root)
            except (OSError, sqlite3.Error):
                snap = {}

        by_src = snap.get("by_source") or {}
        daily_by_src = snap.get("daily_by_source") or {}
        hourly_by_src = snap.get("hourly_by_source") or {}
        sixh_by_src = snap.get("sixh_by_source") or {}
        days_30_keys: list[str] = list(snap.get("days_30_keys") or [])
        slots_24h_specs: list[tuple[str, str]] = list(snap.get("slots_24h_specs") or [])
        slots_7d_specs: list[tuple[str, str]] = list(snap.get("slots_7d_specs") or [])
        slots_30d_specs: list[tuple[str, str]] = [(d, d) for d in days_30_keys]
        collector_health = snap.get("collector_health") or {}
        window_ax = snap.get("window_accessibility") if isinstance(snap.get("window_accessibility"), dict) else {}
        im_sessions_all = status_payload.get("im_sessions") or []
        doctors = status_payload.get("doctors") or {}
        audio_doc = doctors.get("audio") if isinstance(doctors, dict) else {}
        voice_policy = load_audio_icloud_config(data_dir=root)
        backfill_snap = _voice_backfill_snapshot(refresh_counts=False)
        voice_icloud = _summarize_voice_icloud(
            audio_doc,
            policy=voice_policy,
            backfill=backfill_snap,
        )
        voice_icloud_pending = (
            int(voice_icloud["pending_count"])
            if (
                int(voice_icloud["metadata_pending_download"]) > 0
                or int(voice_icloud["audio_pending_download"]) > 0
            )
            else 0
        )

        # Include active channels plus disabled built-in modules and disabled community plugins
        # so paused connectors stay visible in Context Warehouse and can be re-enabled in place.
        candidate_channels: list[dict[str, Any]] = list(status_payload.get("channels") or [])
        present_sources = {str(c.get("source") or "") for c in candidate_channels if c.get("source")}
        for bm in status_payload.get("builtin_modules") or []:
            bsrc = str(bm.get("source") or "")
            bcat = str(bm.get("category") or "")
            if not bsrc or bsrc == "vault" or bcat in ("reserved", "planned") or bsrc in present_sources:
                continue
            present_sources.add(bsrc)
            candidate_channels.append(
                {
                    **bm,
                    "source": bsrc,
                    "is_plugin": False,
                    "enabled": bool(bm.get("enabled", False)),
                }
            )
        for pl in status_payload.get("plugins") or []:
            psrc = str(pl.get("source_namespace") or "")
            if not psrc or psrc == "vault" or psrc in present_sources or pl.get("builtin_promoted"):
                continue
            present_sources.add(psrc)
            candidate_channels.append(
                {
                    "source": psrc,
                    "plugin_id": pl.get("id"),
                    "product_name": pl.get("name") or psrc,
                    "icon": pl.get("icon") or "plug",
                    "is_plugin": True,
                    "builtin_official": False,
                    "enabled": bool(pl.get("enabled", False)),
                    "category": "plugin",
                    "ui_views": list(pl.get("ui_views") or ["raw_stream"]),
                    "actions": pl.get("actions", []),
                    "daemon_status": pl.get("daemon_status", {}),
                    "last_run": pl.get("last_run"),
                    "installed_at_ms": int(pl.get("installed_at_ms") or 0),
                    "sync_interval_seconds": pl.get("sync_interval_seconds"),
                    "counts": pl.get("counts") or {},
                }
            )

        plugin_run_status_labels = {
            "auth_required": "需登录授权",
            "cli_missing": "缺少本地工具",
            "permission_denied": "缺少系统权限",
            "timeout": "同步超时",
            "waiting_download": "待下载",
            "icloud_waiting": "待下载",
            "syncing": "同步中",
            "downloading": "下载中",
            "degraded": "部分异常",
        }

        def _build_hb_slots(
            specs: list[tuple[str, str]],
            cmap: dict[str, int],
            *,
            is_warn: bool,
            warn_tail: int,
        ) -> list[dict[str, Any]]:
            nz = sorted(int(cmap.get(k) or 0) for k, _ in specs if int(cmap.get(k) or 0) > 0)
            slot_med = nz[len(nz) // 2] if nz else 1
            total_len = len(specs)
            built: list[dict[str, Any]] = []
            for idx_s, (skey, slbl) in enumerate(specs):
                sc = int(cmap.get(skey) or 0)
                if is_warn and idx_s >= total_len - warn_tail and sc == 0:
                    slvl = 3
                elif sc <= 0:
                    slvl = 0
                elif sc >= slot_med:
                    slvl = 2
                else:
                    slvl = 1
                built.append({"key": skey, "label": slbl, "count": sc, "level": slvl})
            return built

        sources_out: list[dict[str, Any]] = []
        seen_src: set[str] = set()
        total_events = 0
        effective_events = 0
        total_chars = 0
        effective_chars = 0
        local_only_events = 0
        privacy_paused = is_plugin_privacy_paused(root)

        for ch in candidate_channels:
            src = str(ch.get("source") or "")
            cat = str(ch.get("category") or "")
            if not src or src == "vault" or cat in ("reserved", "planned") or src in seen_src:
                continue
            seen_src.add(src)
            m = by_src.get(src) or {}
            cnt_total = int(m.get("total") if "total" in m else ((ch.get("counts") or {}).get("total") or 0))
            cnt_eff = int(m.get("effective") or 0)
            cnt_local = int(m.get("local_only") if "local_only" in m else ((ch.get("counts") or {}).get("local_only") or 0))
            cnt_expired = int(m.get("expired") or 0)
            cnt_filtered = int(m.get("filtered_short") or 0)
            cnt_filtered_ambient = int(m.get("filtered_ambient_or_unverified") or 0)
            ch_chars = int(m.get("total_chars") or 0)
            ch_eff_chars = int(m.get("effective_chars") or 0)
            last_t = int((ch.get("counts") or {}).get("last_t_start") or 0)
            enabled = ch.get("enabled") is not False

            day_counts = daily_by_src.get(src) or {}
            c_health = collector_health.get(src) or collector_health.get(str(ch.get("collector_name") or "")) or {}
            c_status = str(c_health.get("status") or "").lower()
            c_watermark = str(c_health.get("watermark") or "").strip()
            c_msg = str(c_health.get("message") or "").strip()
            c_updated = int(c_health.get("updated_at") or 0)
            raw_last_run = ch.get("last_run") if isinstance(ch.get("last_run"), dict) else None
            ch_dstat = ch.get("daemon_status") if isinstance(ch.get("daemon_status"), dict) else {}
            ch_installed_at_ms = int(ch.get("installed_at_ms") or 0)
            ch_sync_interval = ch.get("sync_interval_seconds")
            ch_actions = ch.get("actions") if isinstance(ch.get("actions"), list) else []
            ch_has_sync_action = any(
                isinstance(a, dict) and a.get("id") in SYNC_ACTION_IDS for a in ch_actions
            )
            last_run = resolve_effective_last_run(
                raw_last_run,
                installed_at_ms=ch_installed_at_ms,
                sync_interval_seconds=ch_sync_interval,
                has_sync_action=ch_has_sync_action,
                daemon_status=ch_dstat,
            )
            last_run_failed = bool(last_run is not None and last_run.get("ok") is False)
            last_run_at = int((last_run or {}).get("at_ms") or 0)
            daemon_only_stopped = bool(
                ch.get("is_plugin")
                and enabled
                and is_daemon_only_plugin(
                    daemon_configured=bool(ch_dstat.get("configured")),
                    sync_interval_seconds=ch_sync_interval,
                    has_sync_action=ch_has_sync_action,
                )
                and not bool(ch_dstat.get("running"))
                and not privacy_paused
            )

            health_state = "ok"
            health_kind = "ok"
            health_label = "已就绪"
            health_message = ""
            health_display_message = ""
            if not enabled:
                health_state = "paused"
                health_kind = "paused"
                health_label = "已暂停"
            elif src == "voice" and _is_pure_icloud_wait_status(c_status, c_watermark, c_msg):
                health_state = "warn"
                health_kind = "icloud_waiting"
                health_message = c_msg
                health_label, health_display_message = _humanize_warehouse_alert(
                    src,
                    "待下载",
                    health_message,
                    voice_icloud_pending=voice_icloud_pending,
                    voice_icloud=voice_icloud,
                )
                if backfill_snap.get("running"):
                    health_label = "同步中"
            elif c_status in ("error", "failed", "degraded"):
                health_state = "warn"
                health_kind = "error"
                health_message = c_msg or "最近一次同步出现异常，可前往配置排查"
                health_label, health_display_message = _humanize_warehouse_alert(
                    src,
                    "同步异常",
                    health_message,
                    voice_icloud_pending=voice_icloud_pending if src == "voice" else 0,
                    voice_icloud=voice_icloud if src == "voice" else None,
                )
            elif last_run_failed and last_run is not None:
                lr_status = str(last_run.get("status") or "").strip().lower()
                lr_notes = [str(x).strip() for x in (last_run.get("notes") or []) if str(x).strip()]
                health_state = "warn"
                health_kind = "permission_denied" if lr_status == "permission_denied" else "error"
                raw_lbl = plugin_run_status_labels.get(lr_status, "同步异常")
                health_message = lr_notes[0] if lr_notes else "最近一次连接器同步未完成，点击配置排查"
                health_label, health_display_message = _humanize_warehouse_alert(
                    src,
                    raw_lbl,
                    health_message,
                    voice_icloud_pending=voice_icloud_pending if src == "voice" else 0,
                    voice_icloud=voice_icloud if src == "voice" else None,
                )
            elif daemon_only_stopped:
                health_state = "warn"
                health_kind = "error"
                health_label = "进程未运行"
                health_message = "后台采集进程未运行，请前往连接器面板启动进程"
                health_display_message = health_message
            elif src == "window" and bool(window_ax.get("needs_accessibility")):
                health_state = "warn"
                health_kind = "permission_denied"
                health_message = "accessibility_trusted=false"
                health_label, health_display_message = _humanize_warehouse_alert(
                    src,
                    "缺少辅助功能权限",
                    health_message,
                )
            elif src == "voice" and voice_icloud_pending > 0:
                health_state = "warn"
                health_kind = "icloud_waiting"
                health_label, health_display_message = _humanize_warehouse_alert(
                    src,
                    "待下载",
                    "",
                    voice_icloud_pending=voice_icloud_pending,
                    voice_icloud=voice_icloud,
                )
                health_message = health_display_message
                if backfill_snap.get("running"):
                    health_label = "同步中"
            else:
                # Use collector/plugin updated_at when event timestamps are future-dated (e.g. calendar events)
                fallback_ts = max(c_updated, last_run_at)
                ref_ts = (
                    fallback_ts
                    if (last_t > now_ms_val and fallback_ts > 0)
                    else (last_t if 0 < last_t <= now_ms_val else fallback_ts)
                )
                if ref_ts > 0:
                    age_min = max(0, int((now_ms_val - ref_ts) / 60000))
                    if age_min <= 15:
                        health_state = "live"
                        health_label = "实时"
                    elif age_min < 60:
                        health_state = "ok"
                        health_label = f"{age_min} 分钟前"
                    elif age_min < 1440:
                        health_state = "ok"
                        health_label = f"{age_min // 60} 小时前"
                    else:
                        health_state = "ok"
                        health_label = f"{age_min // 1440} 天前"
                elif cnt_total > 0:
                    health_state = "ok"
                    health_label = "已同步"
                else:
                    health_state = "ok"
                    health_label = "等待采集"

            is_warn = health_state == "warn"
            hb_24h = _build_hb_slots(slots_24h_specs, hourly_by_src.get(src) or {}, is_warn=is_warn, warn_tail=2)
            hb_7d = _build_hb_slots(slots_7d_specs, sixh_by_src.get(src) or {}, is_warn=is_warn, warn_tail=2)
            hb_30d = _build_hb_slots(slots_30d_specs, day_counts, is_warn=is_warn, warn_tail=2)
            days_30 = [{"date": s["key"], "count": s["count"], "level": s["level"]} for s in hb_30d]

            ui_views = list(ch.get("ui_views") or [])
            im_summary = None
            if "im_threads" in ui_views:
                allow_set = {str(x) for x in ((status_payload.get("chat_allowlist") or {}).get("allow_sessions") or [])}
                src_sessions = [s for s in im_sessions_all if str(s.get("source") or "") == src]
                allowed_s = sum(
                    1
                    for s in src_sessions
                    if str(s.get("session_id") or "") in allow_set
                    or str(s.get("privacy_tier") or "local_only") != "local_only"
                    or bool(s.get("allowed"))
                )
                im_summary = {
                    "total_sessions": len(src_sessions),
                    "allowed_sessions": allowed_s,
                    "local_only_sessions": max(0, len(src_sessions) - allowed_s),
                }

            eff_rate = round(cnt_eff / cnt_total, 4) if cnt_total > 0 else 0.0
            total_events += cnt_total
            effective_events += cnt_eff
            total_chars += ch_chars
            effective_chars += ch_eff_chars
            local_only_events += cnt_local

            sources_out.append(
                {
                    "source": src,
                    "product_name": ch.get("product_name") or src,
                    "icon": ch.get("icon") or src,
                    "is_plugin": bool(ch.get("is_plugin")),
                    "builtin_official": bool(ch.get("builtin_official")),
                    "enabled": enabled,
                    "category": cat,
                    "ui_views": ui_views,
                    "total": cnt_total,
                    "effective": cnt_eff,
                    "effective_rate": eff_rate,
                    "local_only": cnt_local,
                    "expired": cnt_expired,
                    "filtered_short": cnt_filtered,
                    "filtered_ambient_or_unverified": cnt_filtered_ambient,
                    "total_chars": ch_chars,
                    "effective_chars": ch_eff_chars,
                    "last_t_start": last_t,
                    "health_state": health_state,
                    "health_kind": health_kind,
                    "health_label": health_label,
                    "health_message": health_message,
                    "health_display_message": health_display_message,
                    "active_days_30": sum(1 for d in days_30 if d["count"] > 0),
                    "days_30": days_30,
                    "heartbeats": {
                        "24h": hb_24h,
                        "7d": hb_7d,
                        "30d": hb_30d,
                    },
                    "im_summary": im_summary,
                    "voice_icloud": voice_icloud if src == "voice" else None,
                    "window_accessibility": window_ax if src == "window" else None,
                }
            )

        sources_out.sort(key=lambda item: (-item["total"], -item["total_chars"], item["source"]))
        overall_rate = round(effective_events / total_events, 4) if total_events > 0 else 0.0

        # Auto-select the densest recent heartbeat window so new & veteran users alike see a full, rhythmic pulse
        active_src_list = [s for s in sources_out if s["total"] > 0]
        if active_src_list:
            fill_24h = sum(sum(1 for b in s["heartbeats"]["24h"] if b["count"] > 0) for s in active_src_list) / (len(active_src_list) * 24.0)
            fill_7d = sum(sum(1 for b in s["heartbeats"]["7d"] if b["count"] > 0) for s in active_src_list) / (len(active_src_list) * 28.0)
            fill_30d = sum(sum(1 for b in s["heartbeats"]["30d"] if b["count"] > 0) for s in active_src_list) / (len(active_src_list) * 30.0)
            distinct_days_30 = len({
                b["key"] for s in active_src_list for b in s["heartbeats"]["30d"] if b["count"] > 0
            })
            if distinct_days_30 >= 14 and fill_30d >= fill_7d * 0.92 and fill_30d >= fill_24h:
                recommended_window = "30d"
            elif fill_7d > 0 or fill_24h > 0:
                if distinct_days_30 >= 10 and fill_30d > max(fill_7d, fill_24h):
                    recommended_window = "30d"
                elif fill_7d >= fill_24h and fill_7d > 0:
                    recommended_window = "7d"
                else:
                    recommended_window = "24h"
            elif fill_30d > 0:
                recommended_window = "30d"
            else:
                recommended_window = "24h"
        else:
            recommended_window = "24h"

        summary = {
            "total_events": total_events,
            "effective_events": effective_events,
            "effective_rate": overall_rate,
            "local_only_events": local_only_events,
            "total_chars": total_chars,
            "effective_chars": effective_chars,
            "streak_days": int(snap.get("streak_days") or 0),
            "week_new_events": int(snap.get("week_new_events") or 0),
            "distilled_memories": int(snap.get("distilled_memories") or 0),
            "effective_rule": "shareable_and_substantive_ge_15_chars",
            "recommended_window": recommended_window,
            "voice_icloud": voice_icloud,
            "sources": sources_out,
        }
        return summary, status_payload, snap_sig, today_str, md_sig

    def _spawn_warehouse_bg_refresh(start_gen: int) -> None:
        """Single-flight background SWR refresh worker. Caller MUST hold warehouse_cache['lock']."""
        if warehouse_cache["refreshing"] or warehouse_cache["stop_event"].is_set():
            return
        warehouse_cache["refreshing"] = True
        warehouse_cache["last_bg_at"] = time.monotonic()

        def _bg_worker() -> None:
            try:
                if warehouse_cache["stop_event"].is_set() or not (root / "hub.sqlite3").is_file():
                    return
                fresh_summary, fresh_status, snap_sig, built_today, built_md_sig = _compute_warehouse_bundle(
                    refresh=False,
                    dedicated_conn=True,
                )
                if warehouse_cache["stop_event"].is_set():
                    return
                with warehouse_cache["lock"]:
                    if int(warehouse_cache["gen"]) == start_gen:
                        warehouse_cache["sig"] = (snap_sig, built_today, built_md_sig)
                        warehouse_cache["payload"] = fresh_summary
                        warehouse_cache["status_payload"] = fresh_status
                        warehouse_cache["built_at"] = time.monotonic()
                        warehouse_cache["config_dirty"] = False
            except Exception:
                pass
            finally:
                with warehouse_cache["lock"]:
                    warehouse_cache["refreshing"] = False
                    if warehouse_cache["bg_thread"] is threading.current_thread():
                        warehouse_cache["bg_thread"] = None

        t = threading.Thread(target=_bg_worker, name="warehouse-swr-refresh", daemon=True)
        warehouse_cache["bg_thread"] = t
        t.start()

    def _schedule_warehouse_warmup(*, delay_sec: float = 0.9) -> None:
        """Low-priority background cache warmup after Workbench startup readiness (non-blocking, shutdown-safe)."""
        if os.environ.get("RAW_MEMORY_DISABLE_WARMUP") == "1":
            return
        with warehouse_cache["lock"]:
            if warehouse_cache["stop_event"].is_set() or warehouse_cache["warmup_thread"] is not None:
                return

            def _warmup_worker() -> None:
                try:
                    if delay_sec > 0 and warehouse_cache["stop_event"].wait(timeout=delay_sec):
                        return
                    if warehouse_cache["stop_event"].is_set() or not (root / "hub.sqlite3").is_file():
                        return
                    with warehouse_cache["lock"]:
                        if warehouse_cache["payload"] is not None or warehouse_cache["refreshing"]:
                            return
                        start_gen = int(warehouse_cache["gen"])
                        warehouse_cache["refreshing"] = True
                    try:
                        fresh_summary, fresh_status, snap_sig, built_today, built_md_sig = _compute_warehouse_bundle(
                            refresh=False,
                            dedicated_conn=True,
                        )
                        if not warehouse_cache["stop_event"].is_set():
                            with warehouse_cache["lock"]:
                                if int(warehouse_cache["gen"]) == start_gen:
                                    warehouse_cache["sig"] = (snap_sig, built_today, built_md_sig)
                                    warehouse_cache["payload"] = fresh_summary
                                    warehouse_cache["status_payload"] = fresh_status
                                    warehouse_cache["built_at"] = time.monotonic()
                                    warehouse_cache["config_dirty"] = False
                    finally:
                        with warehouse_cache["lock"]:
                            warehouse_cache["refreshing"] = False
                except Exception:
                    pass
                finally:
                    with warehouse_cache["lock"]:
                        if warehouse_cache["warmup_thread"] is threading.current_thread():
                            warehouse_cache["warmup_thread"] = None

            wt = threading.Thread(target=_warmup_worker, name="warehouse-startup-warmup", daemon=True)
            warehouse_cache["warmup_thread"] = wt
            wt.start()

    def _shutdown_background_tasks(*, timeout: float = 2.0) -> None:
        """Cleanly cancel warmup/SWR/backfill workers and release persistent read-only SQLite handles."""
        warehouse_cache["stop_event"].set()
        voice_backfill_state["stop_event"].set()
        voice_backfill_state["cancel_event"].set()
        with warehouse_cache["lock"]:
            threads = [
                t
                for t in (warehouse_cache["bg_thread"], warehouse_cache["warmup_thread"])
                if isinstance(t, threading.Thread) and t.is_alive()
            ]
        with voice_backfill_state["lock"]:
            bf_t = voice_backfill_state.get("thread")
            if isinstance(bf_t, threading.Thread) and bf_t.is_alive():
                threads.append(bf_t)
        deadline = time.monotonic() + max(0.1, float(timeout))
        for t in threads:
            rem = deadline - time.monotonic()
            if rem > 0:
                t.join(timeout=rem)
        for ro_slot in (
            warehouse_ro_db,
            inventory_ro_db,
            channels_ro_db,
            known_sessions_ro_db,
            pulse_ro_db,
            health_ro_db,
        ):
            with ro_slot["lock"]:
                conn_ref = ro_slot.get("conn")
                if conn_ref is not None:
                    with contextlib.suppress(Exception):
                        conn_ref.close()
                    ro_slot["conn"] = None
                    ro_slot["inode"] = None
        _close_ro_probe_pool(root / "hub.sqlite3")

    @router.get("/api/channels/warehouse-summary")
    def channels_warehouse_summary(
        refresh: bool = False,
        include_channels: bool = True,
    ) -> dict[str, Any]:
        """Return Context Warehouse summary with covering-index aggregation, SWR single-flight refresh, and embedded channels status."""
        db_path = root / "hub.sqlite3"
        now_mono = time.monotonic()
        today_str = datetime.fromtimestamp(time.time()).date().isoformat()

        if not refresh:
            cur_db_sig = _probe_warehouse_db_sig(db_path)
            cur_md_sig = md_memory_dir_signature(root)
            cur_sig = (cur_db_sig, today_str, cur_md_sig)
            with warehouse_cache["lock"]:
                cached_payload = warehouse_cache["payload"]
                cached_status = warehouse_cache["status_payload"]
                config_dirty = bool(warehouse_cache["config_dirty"])
                age = now_mono - float(warehouse_cache["built_at"])
                fresh_ttl = float(warehouse_cache["fresh_ttl_s"])
                if cached_payload is not None and not config_dirty:
                    if warehouse_cache["sig"] == cur_sig and age < fresh_ttl:
                        resp_fresh = {
                            **cached_payload,
                            "cache_state": "fresh",
                            "revalidating": False,
                        }
                        if include_channels and cached_status is not None:
                            resp_fresh["channels_status"] = cached_status
                        return resp_fresh
                    # Stale-While-Revalidate: serve cached snapshot in <20ms and refresh asynchronously single-flight
                    bg_cooldown = float(warehouse_cache["bg_cooldown_s"])
                    can_kick = (
                        not warehouse_cache["refreshing"]
                        and not warehouse_cache["stop_event"].is_set()
                        and (now_mono - float(warehouse_cache["last_bg_at"])) >= bg_cooldown
                    )
                    if can_kick:
                        _spawn_warehouse_bg_refresh(int(warehouse_cache["gen"]))
                    reval_active = bool(warehouse_cache["refreshing"])
                    resp_stale = {
                        **cached_payload,
                        "cache_state": "stale",
                        "revalidating": reval_active,
                    }
                    if include_channels and cached_status is not None:
                        resp_stale["channels_status"] = cached_status
                    return resp_stale

        with warehouse_cache["lock"]:
            if refresh:
                warehouse_cache["gen"] = int(warehouse_cache["gen"]) + 1
            start_gen = int(warehouse_cache["gen"])
        summary, status_payload, snap_sig, built_today, built_md_sig = _compute_warehouse_bundle(
            refresh=refresh,
            dedicated_conn=False,
        )
        with warehouse_cache["lock"]:
            if int(warehouse_cache["gen"]) == start_gen:
                warehouse_cache["sig"] = (snap_sig, built_today, built_md_sig)
                warehouse_cache["payload"] = summary
                warehouse_cache["status_payload"] = status_payload
                warehouse_cache["built_at"] = time.monotonic()
                warehouse_cache["config_dirty"] = False
        resp = {
            **summary,
            "cache_state": "fresh",
            "revalidating": False,
        }
        if include_channels:
            resp["channels_status"] = status_payload
        return resp

    @router.post("/api/channels/sync")
    def channels_sync(body: SyncChannelIn) -> dict[str, Any]:
        collector_to_source = {
            "browser": "browser",
            "clipcontext": "clipboard",
            "window": "window",
            "audio": "voice",
            "ai_chat": "ai_chat",
            "calendar": "calendar.local",
            "obsidian": "notes.obsidian",
            "github": "dev.github",
        }
        mapped_source = collector_to_source.get(body.collector)
        if mapped_source and not is_builtin_module_enabled(root, mapped_source):
            raise HTTPException(
                status_code=403,
                detail=f"Built-in module '{mapped_source}' is disabled; enable it in Connectors to sync.",
            )
        if body.collector in {"calendar", "obsidian", "github"}:
            spec = get_channel_spec_by_source(mapped_source or "")
            note_map = {
                "calendar": "Apple 日历与提醒事项内置模块已启用；在 macOS 客户端内自动调用系统原生权限按需增量同步。",
                "obsidian": "Obsidian / 本地 Markdown 知识库已统一接入「知识」标签页只读索引与挂载。",
                "github": "GitHub 开发活动内置模块已启用，可通过开放标准 API 或本地 gh CLI 按需增量同步。",
            }
            return {
                "report": {
                    "collector": body.collector,
                    "source": mapped_source,
                    "product_name": spec.product_name if spec else body.collector,
                    "status": "ok",
                    "created": 0,
                    "updated": 0,
                    "notes": [note_map[body.collector]],
                }
            }
        sink = DirectHubSink(store)
        cps = HubCheckpointStore(store)
        mapping: dict[str, Any] = {
            "browser": BrowserHistoryCollector(
                since_days=body.since_days if "since_days" in body.model_fields_set else None, data_dir=root,
            ),
            "clipcontext": ClipContextCollector(
                api_key_proposer=_propose_api_key_local,
                is_blind_copy_fn=vault.is_recent_blind_copy,
            ),
            "window": WindowFocusCollector(),
            "audio": AudioCollector(data_dir=root),
            "ai_chat": AIChatCollector(since_days=None if body.all_ai_history else body.since_days),
            "chat": ChatInboxCollector(data_dir=root),
        }
        col = mapping.get(body.collector)
        if col is None:
            raise HTTPException(status_code=400, detail=f"Unsupported collector: {body.collector}")
        rep = run_collector(col, sink, cps)
        if body.collector == "ai_chat":
            _invalidate_doctors("ai_chat")
            _invalidate_event_caches()
        if body.collector in {"audio", "clipcontext"}:
            _invalidate_doctors(body.collector)
            _invalidate_warehouse_cache(hard=True)
        return {"report": rep.to_dict()}

    @router.post("/api/channels/reveal-path")
    def channels_reveal_path(body: RevealPathIn) -> dict[str, Any]:
        """Safely reveal one of 4 allowlisted local resource folders in Finder / file manager."""
        audio_paths = discover_audio_paths()
        allowed: dict[str, Path | None] = {
            "browser_ext": Path(_discover_extension_dist_path(root)) if _discover_extension_dist_path(root) else None,
            "audio_inbox": audio_paths.inbox_dir,
            "audio_library": audio_paths.library_dir,
            "audio_icloud": next(iter(audio_paths.icloud_recordings_dirs), None),
            "plugins_dir": plugin_mgr.plugins_dir,
            "memory": root / "memory",
        }
        target_path = allowed.get(body.target)
        if target_path is None:
            raise HTTPException(status_code=404, detail=f"Resource path not available for '{body.target}'")
        if body.target in {"audio_inbox", "plugins_dir"} and not target_path.is_symlink():
            target_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target_path.is_symlink():
            raise HTTPException(status_code=400, detail=f"Symlinked path is forbidden for '{body.target}'")
        if not target_path.exists():
            raise HTTPException(status_code=404, detail=f"Path does not exist yet: {target_path}")
        if body.target == "memory" and not target_path.is_dir():
            raise HTTPException(status_code=400, detail=f"Memory path is not a directory: {target_path}")
        if platform.system() == "Darwin":
            subprocess.Popen(["open", str(target_path)])  # noqa: S603, S607
        elif platform.system() == "Linux":
            subprocess.Popen(["xdg-open", str(target_path)])  # noqa: S603, S607
        return {"ok": True, "target": body.target, "path": str(target_path)}

    @router.post("/api/channels/voice/upload")
    def voice_upload(body: VoiceUploadIn) -> dict[str, Any]:
        """Upload a local transcript (.txt/.md) or audio file (.m4a/.wav/.mp3/.caf/.ogg) into Record for Agent."""
        safe_name = Path(body.filename).name
        suffix = Path(safe_name).suffix.lower()
        text_exts = {".txt", ".md"}
        audio_exts = {".m4a", ".wav", ".mp3", ".caf", ".ogg", ".opus"}
        if suffix not in (text_exts | audio_exts):
            raise HTTPException(
                status_code=400,
                detail="仅支持转写文本 (.txt/.md) 或本地音频 (.m4a/.wav/.mp3/.caf/.ogg/.opus)",
            )
        if suffix in text_exts:
            text_val = (body.content or "").strip()
            if not text_val and body.content_b64:
                text_val = base64.b64decode(body.content_b64).decode("utf-8", errors="ignore").strip()
            if not text_val:
                raise HTTPException(status_code=400, detail="转写文本内容为空")
            ts = now_ms()
            title = (body.title or Path(safe_name).stem or "语音转写记录").strip()[:200]
            digest = hashlib.sha256(f"{safe_name}\n{text_val}".encode()).hexdigest()[:24]
            transcript_status = "human_verified" if body.verified else "machine_asr"
            upload_ctx: dict[str, Any] = {
                "asr_engine": "manual_import",
                "transcript_status": transcript_status,
                "audio_format": suffix.lstrip("."),
                "filename": safe_name,
            }
            if body.verified:
                upload_ctx["verified_at_ms"] = ts
                upload_ctx["verified_by"] = "owner"
            ev = RawEventIn(
                source="voice",
                kind="transcript_segment",
                t_start=ts,
                actor="owner",
                project=(body.project or "").strip() or None,
                content={"title": title, "text": text_val, "transcript": text_val, "lang": "zh"},
                context=upload_ctx,
                provenance=Provenance(
                    connector="record-for-agent/manual-import",
                    source_id=f"voice-manual:{digest}",
                    locator=safe_name,
                ),
                privacy=Privacy(tier=body.privacy_tier, locked=body.privacy_tier != "shareable"),
            )
            res = store.ingest_batch([ev])
            _invalidate_event_caches()
            return {
                "ok": True,
                "mode": "transcript",
                "created": res.get("created", 0),
                "title": title,
                "transcript_status": transcript_status,
            }

        if not body.content_b64:
            raise HTTPException(status_code=400, detail="音频文件缺少内容")
        try:
            raw_bytes = base64.b64decode(body.content_b64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(status_code=400, detail="无法读取音频内容") from exc
        if not raw_bytes:
            raise HTTPException(status_code=400, detail="音频文件为空")
        if len(raw_bytes) > 50 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="单个音频文件不能超过 50 MB")
        # Keep isolated workbenches out of the user's live inbox. AudioCollector discovers
        # JSON receipts, so write the audio first and publish its receipt last.
        audio_inbox = Path(os.environ.get("CONTEXT_AUDIO_INBOX_DIR") or (root / "inbox" / "audio")).expanduser()
        digest = hashlib.sha256(raw_bytes).hexdigest()
        stem = f"upload-{digest}"
        dest = audio_inbox / f"{stem}{suffix}"
        receipt_path = dest.with_suffix(".json")
        try:
            _assert_no_symlink_components_within(audio_inbox, root)
        except OSError:
            raise HTTPException(status_code=400, detail="音频目录或文件不可用") from None
        if dest.is_symlink() or receipt_path.is_symlink() or audio_inbox.is_symlink():
            raise HTTPException(status_code=400, detail="音频目录或文件不可用")
        previous, corrupt = read_json_dict_safe(receipt_path)
        if corrupt:
            raise HTTPException(status_code=409, detail="音频元数据损坏，已保留备份")
        previous = previous or {}
        tier = body.privacy_tier
        if previous.get("privacyTier") == "local_only":
            tier = "local_only"
        try:
            _atomic_write_bytes_private(dest, raw_bytes, mode=0o600, root_boundary=root)
        except OSError:
            raise HTTPException(status_code=400, detail="音频目录或文件不可用") from None
        try:
            receipt_st = receipt_path.lstat()
        except FileNotFoundError:
            receipt_st = None
        if receipt_st is not None and (
            stat.S_ISLNK(receipt_st.st_mode) or not stat.S_ISREG(receipt_st.st_mode)
        ):
            raise HTTPException(status_code=400, detail="音频目录或文件不可用")
        atomic_write_json(
            receipt_path,
            {
                "id": stem,
                "fileName": dest.name,
                "sha256": digest,
                "byteCount": len(raw_bytes),
                "startedAt": previous.get("startedAt") or now_ms(),
                "privacyTier": tier,
                "sourceDevice": "manual",
                "project": (body.project or "").strip() or None,
            },
            mode=0o600,
        )
        rep = run_collector(
            AudioCollector(paths=AudioPaths(inbox_dir=audio_inbox)),
            DirectHubSink(store), HubCheckpointStore(store),
        )
        _invalidate_event_caches()
        return {
            "ok": True,
            "mode": "audio_inbox",
            "saved_path": str(dest),
            "report": rep.to_dict(),
        }

    @router.get("/api/channels/voice/icloud-policy")
    def voice_get_icloud_policy() -> dict[str, Any]:
        """Return persisted iCloud audio sync/evict policy and strictly read-only recording inventory."""
        policy = load_audio_icloud_config(data_dir=root)
        audio_doc = AudioCollector(data_dir=root).doctor(
            terminal_source_keys=_audio_terminal_source_keys()
        )
        bf_snap = _voice_backfill_snapshot(refresh_counts=True)
        voice_icloud = _summarize_voice_icloud(audio_doc, policy=policy, backfill=bf_snap)
        return {
            "ok": True,
            "policy": policy,
            "voice_icloud": voice_icloud,
            "backfill": bf_snap,
        }

    @router.post("/api/channels/voice/icloud-policy")
    def voice_update_icloud_policy(body: VoiceICloudPolicyIn) -> dict[str, Any]:
        """Atomically persist user iCloud audio download & post-ingest eviction policy (`0o600`)."""
        cfg_path = default_audio_icloud_config_path(root)
        current = load_audio_icloud_config(cfg_path)
        updates = body.model_dump(exclude_none=True)
        merged = {**current, **updates}
        saved = save_audio_icloud_config(cfg_path, merged)
        _invalidate_doctors("audio")
        _invalidate_warehouse_cache(hard=True)
        audio_doc = AudioCollector(data_dir=root).doctor(
            terminal_source_keys=_audio_terminal_source_keys()
        )
        bf_snap = _voice_backfill_snapshot(refresh_counts=True)
        voice_icloud = _summarize_voice_icloud(audio_doc, policy=saved, backfill=bf_snap)
        return {
            "ok": True,
            "policy": saved,
            "voice_icloud": voice_icloud,
            "backfill": bf_snap,
        }

    @router.get("/api/channels/voice/icloud-backfill")
    def voice_get_icloud_backfill() -> dict[str, Any]:
        """Return controlled recent/historical iCloud backfill worker status & remaining counts."""
        return {"ok": True, **_voice_backfill_snapshot(refresh_counts=True)}

    @router.post("/api/channels/voice/icloud-backfill")
    def voice_control_icloud_backfill(body: VoiceICloudBackfillIn) -> dict[str, Any]:
        """Start, pause, or cancel bounded non-blocking iCloud audio download & backfill batches."""
        if body.action == "pause":
            with voice_backfill_state["lock"]:
                voice_backfill_state["pause_event"].set()
                voice_backfill_state["paused"] = True
                voice_backfill_state["running"] = False
                voice_backfill_state["updated_at_ms"] = now_ms()
            _invalidate_warehouse_cache(hard=True)
            return {"ok": True, **_voice_backfill_snapshot(refresh_counts=False)}
        if body.action == "cancel":
            with voice_backfill_state["lock"]:
                voice_backfill_state["cancel_event"].set()
                voice_backfill_state["running"] = False
                voice_backfill_state["paused"] = False
                voice_backfill_state["mode"] = "idle"
                voice_backfill_state["updated_at_ms"] = now_ms()
            _invalidate_warehouse_cache(hard=True)
            return {"ok": True, **_voice_backfill_snapshot(refresh_counts=False)}
        if body.action == "start_recent":
            snap = _start_voice_backfill("recent", batch_size=body.batch_size)
            return {"ok": True, **snap}
        snap = _start_voice_backfill("historical_batch", batch_size=body.batch_size)
        return {"ok": True, **snap}

    @router.post("/api/channels/voice/{event_id}/verify")
    def voice_verify_transcript(event_id: str, body: VoiceVerifyIn) -> dict[str, Any]:
        """Mark a voice transcript as human-verified (or revert to machine_asr) and optionally edit text."""
        try:
            updated = store.verify_voice_transcript(
                event_id,
                verified_text=body.verified_text,
                verified=body.verified,
                actor="owner",
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        _invalidate_event_caches()
        tv = updated.get("transcript_verification") or {}
        ctx = updated.get("context") if isinstance(updated.get("context"), dict) else {}
        return {
            "ok": True,
            "id": updated["id"],
            "revision": updated.get("revision"),
            "body_text": str(updated.get("body_text") or ""),
            "transcript_status": tv.get("status") or ("human_verified" if body.verified else "machine_asr"),
            "transcript_status_label": tv.get("label") or ("已人工校对" if body.verified else "机器转写 (ASR)"),
            "asr_engine": tv.get("asr_engine") or str(ctx.get("asr_engine") or ""),
            "verified_at_ms": tv.get("verified_at_ms"),
            "raw_asr_transcript": str(ctx.get("raw_asr_transcript") or "") or None,
            "transcript_verification": tv,
            "event": updated,
        }

    # ---------------- Browser Channel Controls ----------------
    browser_save_lock = threading.Lock()

    def _browser_revision(config: dict[str, Any]) -> str:
        return hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    @router.get("/api/channels/browser/config")
    def browser_get_config(request: Request) -> dict[str, Any]:
        origin_hdr = (request.headers.get("origin") or "").strip().lower()
        if origin_hdr.startswith(_EXT_ORIGIN_PREFIXES):
            _verify_paired_extension(request)
        config = load_browser_config(browser_cfg_path)
        with ext_pair_lock:
            last = browser_last_contact
        return {
            "config": config,
            "revision": _browser_revision(config),
            "ext_dist_path": _discover_extension_dist_path(root),
            "breakdown": _browser_breakdown(root / "hub.sqlite3"),
            "recent_contact": bool(last and 0 <= now_ms() - last <= 180_000),
            "last_contact_ms": last,
        }

    @router.post("/api/channels/browser/config")
    def browser_save_config(body: BrowserConfigIn) -> dict[str, Any]:
        with browser_save_lock:
            raw = load_domain_policy(browser_cfg_path)
            config = load_browser_config(browser_cfg_path)
            if raw.get("config_error") or config.get("config_error"):
                raise HTTPException(status_code=503, detail="隐私配置不可读，采集已暂停。请先修复配置文件。")
            if body.revision is not None and body.revision != _browser_revision(config):
                raise HTTPException(status_code=409, detail="隐私配置已在其他窗口更改。请重新打开后核对。")
            changes = body.model_dump(exclude_unset=True, exclude_none=True, exclude={"revision"})
            try:
                for domain in body.blocked_domains + body.local_only_domains:
                    rule_domain(domain)
                if any(not name.strip() for name in body.disabled_browsers):
                    raise ValueError
            except (ValueError, UnicodeError) as exc:
                raise HTTPException(status_code=422, detail="请填写有效的域名和浏览器名称，域名不含协议或路径。") from exc
            saved = save_browser_config(browser_cfg_path, {**config, **changes}, existing=raw)
        _invalidate_doctors("browser")
        return {"config": saved, "revision": _browser_revision(saved)}

    @router.post("/api/channels/browser/enrich")
    def browser_enrich_bodies(body: BrowserEnrichIn) -> dict[str, Any]:
        """On-demand SSRF-safe public article body enrichment for History-only browser visits."""
        from context_collectors.browser import attach_public_article

        policy = load_browser_config(browser_cfg_path)
        if policy.get("config_error"):
            raise HTTPException(status_code=503, detail="Browser policy is unavailable")

        def eligible(row: dict[str, Any]) -> bool:
            ctx = row.get("context") or {}
            prov = row.get("provenance") or {}
            browser = str(ctx.get("browser") or "").casefold()
            return bool(
                row.get("kind") == "page_visit"
                and (row.get("privacy") or {}).get("tier") == "shareable"
                and not ctx.get("incognito")
                and ctx.get("capture_method") == "history"
                and ctx.get("content_source") in ("metadata_only", "public_refetch")
                # Older history rows did not record whether HTTPS normalization
                # changed their original URL. Never request an inferred target.
                and ctx.get("refetch_blocked") is False
                and browser and browser not in policy["disabled_browsers"]
                and prov.get("connector") == f"read-for-agent/{browser}"
                and prov.get("source_id")
                and (row.get("content") or {}).get("url")
            )

        targets: list[dict[str, Any]] = []
        if body.raw_id:
            try:
                ev = store.get_raw(body.raw_id, agent=False)
            except HubStoreError as exc:
                raise HTTPException(status_code=exc.status, detail=str(exc)) from None
            if ev.get("source") != "browser":
                raise HTTPException(status_code=404, detail="Browser event not found")
            if ev.get("kind") != "page_visit":
                raise HTTPException(
                    status_code=400,
                    detail="Only History-only page_visit events may be enriched without overwriting notes or clips",
                )
            targets = [ev]
        else:
            candidates = store.list_raw(sources=["browser"], limit=100, agent=False)
            for row in candidates:
                if not eligible(row):
                    continue
                ctx = row.get("context") or {}
                if ctx.get("body_enriched") or ctx.get("curation_tier") == "low_signal":
                    continue
                if len(str(row.get("body_text") or "")) >= 300:
                    continue
                targets.append(row)
                if len(targets) >= body.limit:
                    break

        enriched = 0
        skipped = 0
        updated_ids: list[str] = []
        url_cache: dict[str, dict[str, Any] | None] = {}
        batch_deadline = time.monotonic() + 25.0
        for row in targets:
            if time.monotonic() > batch_deadline:
                skipped += 1
                continue
            if not eligible(row) or load_browser_config(browser_cfg_path) != policy:
                skipped += 1
                continue
            content = dict(row.get("content") or {})
            ctx = dict(row.get("context") or {})
            prov = dict(row.get("provenance") or {})
            fetch_url = str(content["url"]).strip()
            if fetch_url not in url_cache:
                try:
                    article = enrich_public_page_visit(fetch_url, policy=policy)
                    if article:
                        article["content_observed_at_ms"] = time.time_ns() // 1_000_000
                    url_cache[fetch_url] = article
                except Exception:
                    url_cache[fetch_url] = None
            if not attach_public_article(content, ctx, url_cache[fetch_url]):
                skipped += 1
                continue
            prov.pop("content_hash", None)
            try:
                # The fetch can take seconds. Revalidate under the writer lock
                # so a deletion, privacy change or newer edit wins the race.
                with store.batch_write():
                    current = store.get_raw(str(row["id"]), agent=False)
                    if (
                        current.get("revision") != row.get("revision")
                        or not eligible(current)
                        or current["content"].get("url") != fetch_url
                        or load_browser_config(browser_cfg_path) != policy
                    ):
                        skipped += 1
                        continue
                    store.ingest_event(
                        {
                            "source": "browser",
                            "kind": row["kind"],
                            "t_start": row["t_start"],
                            "t_end": row.get("t_end") or row["t_start"],
                            "actor": row.get("actor") or "self",
                            "device_id": row.get("device_id") or "local-mac",
                            "attention": row.get("attention"),
                            "project": row.get("project"),
                            "content": content,
                            "context": ctx,
                            "provenance": prov,
                            "privacy": row["privacy"],
                        }
                    )
            except HubStoreError:
                skipped += 1
                continue
            enriched += 1
            updated_ids.append(str(row["id"]))
        if enriched > 0:
            _invalidate_event_caches()
        return {
            "attempted": len(targets),
            "enriched": enriched,
            "skipped": skipped,
            "updated_ids": updated_ids,
        }

    # Owner-only. This projection combines local interactions with private
    # snippets, so it must never enter an extension allowlist or an Agent route.
    def _browser_objects_response(**filters: Any) -> JSONResponse:
        if store.read_only:
            raise HTTPException(status_code=403, detail="Browser projection requires the local Workbench")
        db = sqlite3.connect(store.db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=5, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            get = browser_context.object_detail if "object_id" in filters else browser_context.list_objects
            result = get(db, **filters)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid browser query or cursor") from exc
        finally:
            db.close()
        if result is None:
            raise HTTPException(status_code=404, detail="Browser object not found")
        return JSONResponse(result, headers={"Cache-Control": "private, no-store"})

    @router.get("/api/channels/browser/objects")
    def browser_objects(limit: int = 30, cursor: str | None = None, q: str = "", domain: str = "",
                        days: int = 0, state: str = "", action: str = "", sort: str = "recent") -> JSONResponse:
        return _browser_objects_response(limit=limit, cursor=cursor, q=q, domain=domain, days=days,
                                         state=state, action=action, sort=sort)

    @router.get("/api/channels/browser/objects/{object_id}")
    def browser_object_detail(object_id: str, limit: int = 30, cursor: str | None = None) -> JSONResponse:
        return _browser_objects_response(object_id=object_id, limit=limit, cursor=cursor)

    @router.get("/api/channels/browser/recent")
    def browser_recent(limit: int = 30) -> dict[str, Any]:
        capped = max(1, min(limit, 100))
        rows = store.list_raw(sources=["browser"], limit=capped, agent=False)
        derived_map: dict[str, dict[str, int]] = {}
        visits: dict[str, dict[str, Any]] = {}
        if rows:
            with store._tx(False) as conn:
                derived_map = fetch_derived_artifact_counts(conn, [str(r["id"]) for r in rows])
                visits = owner_visit_details(conn, rows)
        items = []
        for r in rows:
            content = r.get("content") or {}
            ctx = r.get("context") or {}
            prov = r.get("provenance") or {}
            rid = str(r["id"])
            dc = derived_map.get(rid)
            evidence = browser_evidence(r)
            details = visits.get(prov.get("source_id"), {})
            target = content.get("url_norm") or content.get("url") or ""
            title = r.get("title") or content.get("title") or ""
            title, target = owner_browser_target(r["kind"], content, ctx, details, title, target)
            items.append(
                {
                    "id": rid,
                    "kind": r["kind"],
                    "title": title,
                    "url": target,
                    "bookmark_folder": ctx.get("folder") if r["kind"] == "bookmark" else None,
                    "domain": ctx.get("domain") or "",
                    "browser": ctx.get("browser") or ("mv3" if prov.get("connector") == "browser-mv3" else ""),
                    "browser_evidence": evidence,
                    "local_visit": details,
                    "connector": prov.get("connector") or "",
                    "dwell_ms": display_dwell(evidence, details),
                    "curation_tier": ctx.get("curation_tier") or "raw",
                    "privacy_tier": (r.get("privacy") or {}).get("tier") or "shareable",
                    "project": r.get("project"),
                    "t_start": r["t_start"],
                    "snippet": (r.get("body_text") or "")[:220],
                    "derived_count": dc["derived_count"] if dc else 0,
                    "derived_memory_count": dc["derived_memory_count"] if dc else 0,
                    "derived_decision_count": dc["derived_decision_count"] if dc else 0,
                }
            )
        return {"items": items}

    # ---------------- Generic IM / Chat Archive Controls (Used by IM Connector Plugins) ----------------
    @router.post("/api/channels/chat/upload")
    def chat_upload(body: ChatUploadIn) -> dict[str, Any]:
        safe_name = Path(body.filename).name
        if not safe_name.lower().endswith(_UPLOAD_ALLOWED_SUFFIXES):
            raise HTTPException(
                status_code=400,
                detail="Supported formats: .json, .jsonl, .csv, .txt, .md, .html, .htm, .zip",
            )
        if body.content_b64:
            try:
                raw_bytes = base64.b64decode(body.content_b64.encode("ascii"))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {exc}") from None
        elif body.content is not None:
            raw_bytes = body.content.encode("utf-8")
        else:
            raise HTTPException(status_code=400, detail="Either content or content_b64 is required")

        digest = hashlib.sha256(raw_bytes).hexdigest()[:12]
        suffix = Path(safe_name).suffix
        stem = Path(safe_name).stem[:80] or "chat"
        dest = inbox_dir / f"{stem}_{digest}{suffix}"
        if dest.parent != inbox_dir:
            raise HTTPException(status_code=400, detail="Invalid upload destination filename")
        try:
            _atomic_write_bytes_private(dest, raw_bytes, mode=0o600, root_boundary=root)
        except OSError:
            raise HTTPException(
                status_code=400, detail="Chat inbox directory or destination file is unsafe"
            ) from None

        col = ChatInboxCollector(data_dir=root)
        rep = run_collector(col, DirectHubSink(store), HubCheckpointStore(store))
        _invalidate_known_sessions_cache(clear_global=False)
        return {"saved_path": str(dest), "report": rep.to_dict()}

    @router.post("/api/channels/chat/paste")
    def chat_paste(body: ChatPasteIn) -> dict[str, Any]:
        allowlist = load_chat_allowlist(allowlist_path)
        events = parse_pasted_chat_text(
            body.text,
            session_name=body.session_name,
            allowlist=allowlist,
            project=body.project,
        )
        if not events:
            raise HTTPException(
                status_code=400,
                detail="未识别到标准聊天记录格式（请包含如「张三 2026/11/25 14:30」的时间行或标准导出文本）",
            )
        res = store.ingest_batch(events)
        sid = str((events[0].context or {}).get("session_id") or "")
        sname = str((events[0].context or {}).get("session_name") or "")
        if body.allow_immediately and sid:
            allowed = set(allowlist.get("allow_sessions") or [])
            allowed.add(sid)
            pmap = dict(allowlist.get("project_map") or {})
            stiers = dict(allowlist.get("session_tiers") or {})
            tier = body.tier if body.tier in {"shareable", "redacted"} else "shareable"
            stiers[sid] = tier
            if body.project:
                pmap[sid] = body.project.strip()
            save_chat_allowlist(
                allowlist_path,
                {**allowlist, "allow_sessions": sorted(allowed), "project_map": pmap, "session_tiers": stiers},
            )
            _apply_session_policy_to_store(sid, tier, body.project.strip() if body.project else None)
        _invalidate_known_sessions_cache(clear_global=bool(body.allow_immediately))
        return {
            "session_id": sid,
            "session_name": sname,
            "parsed": len(events),
            "created": res.get("created", 0),
            "existing": res.get("existing", 0),
            "privacy_tier": body.tier if body.allow_immediately else "local_only",
        }

    @router.post("/api/channels/chat/config")
    def chat_config_update(body: ChatConfigIn) -> dict[str, Any]:
        cur = load_chat_allowlist(allowlist_path)
        updated_cfg = {
            **cur,
            "self_names": body.self_names,
            "watch_dirs": body.watch_dirs,
            "default_allowed_tier": body.default_allowed_tier,
            "enable_clipboard_bridge": body.enable_clipboard_bridge,
        }
        if body.ambient_ocr_enabled is not None:
            updated_cfg["ambient_ocr_enabled"] = body.ambient_ocr_enabled
        if body.ocr_capture_all_local_only is not None:
            updated_cfg["ocr_capture_all_local_only"] = body.ocr_capture_all_local_only
        if body.ambient_notif_enabled is not None:
            updated_cfg["ambient_notif_enabled"] = body.ambient_notif_enabled
        if body.ambient_watch_titles is not None:
            updated_cfg["ambient_watch_titles"] = body.ambient_watch_titles
        if body.ambient_exclude_titles is not None:
            updated_cfg["ambient_exclude_titles"] = body.ambient_exclude_titles
        if body.notif_capture_all_local_only is not None:
            updated_cfg["notif_capture_all_local_only"] = body.notif_capture_all_local_only
        if body.capture_moments_enabled is not None:
            updated_cfg["capture_moments_enabled"] = body.capture_moments_enabled
        if body.capture_articles_enabled is not None:
            updated_cfg["capture_articles_enabled"] = body.capture_articles_enabled
        if body.articles_default_shareable is not None:
            updated_cfg["articles_default_shareable"] = body.articles_default_shareable
        if body.capture_favorites_enabled is not None:
            updated_cfg["capture_favorites_enabled"] = body.capture_favorites_enabled
        if body.capture_channels_enabled is not None:
            updated_cfg["capture_channels_enabled"] = body.capture_channels_enabled
        if body.capture_miniprogram_enabled is not None:
            updated_cfg["capture_miniprogram_enabled"] = body.capture_miniprogram_enabled
        saved = save_chat_allowlist(allowlist_path, updated_cfg)
        _invalidate_doctors()
        return {"allowlist": saved}

    @router.get("/api/channels/chat/session/{session_id:path}/messages")
    def chat_session_messages(session_id: str, limit: int = 30, source: str | None = None) -> dict[str, Any]:
        capped = max(1, min(limit, 200))
        db_path = root / "hub.sqlite3"
        if not db_path.is_file():
            return {"session_id": session_id, "items": []}
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        items: list[dict[str, Any]] = []
        try:
            if source:
                rows = conn.execute(
                    """SELECT id, source, actor, project, privacy_tier, t_start, title, body_text, event_json
                       FROM raw_events
                       WHERE deleted = 0 AND source = ?
                         AND json_extract(event_json, '$.context.session_id') = ?
                       ORDER BY t_start DESC LIMIT ?""",
                    (source, session_id, capped),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT id, source, actor, project, privacy_tier, t_start, title, body_text, event_json
                       FROM raw_events
                       WHERE deleted = 0
                         AND json_extract(event_json, '$.context.session_id') = ?
                       ORDER BY t_start DESC LIMIT ?""",
                    (session_id, capped),
                ).fetchall()
            derived_map = fetch_derived_artifact_counts(conn, [str(r["id"]) for r in rows])
            for r in rows:
                ctx = (json.loads(r["event_json"] or "{}")).get("context") or {}
                rid = str(r["id"])
                dc = derived_map.get(rid)
                items.append(
                    {
                        "id": rid,
                        "source": r["source"],
                        "actor": r["actor"],
                        "t_start": r["t_start"],
                        "privacy_tier": r["privacy_tier"],
                        "project": r["project"],
                        "text": r["body_text"],
                        "quote_text": ctx.get("quote_text"),
                        "id_kind": ctx.get("id_kind"),
                        "derived_count": dc["derived_count"] if dc else 0,
                        "derived_memory_count": dc["derived_memory_count"] if dc else 0,
                        "derived_decision_count": dc["derived_decision_count"] if dc else 0,
                    }
                )
        finally:
            conn.close()
        items.reverse()
        return {"session_id": session_id, "source": source, "items": items}

    @router.post("/api/channels/chat/merge")
    def chat_merge_sessions(body: ChatMergeIn) -> dict[str, Any]:
        src_sid = body.source_session_id.strip()
        dst_sid = body.target_session_id.strip()
        if not src_sid or not dst_sid or src_sid == dst_sid:
            raise HTTPException(status_code=400, detail="source_session_id and target_session_id must be distinct")

        now = now_ms()
        cur_al = load_chat_allowlist(allowlist_path)
        display_names = dict(cur_al.get("session_display_names") or {})
        aliases = dict(cur_al.get("session_aliases") or {})
        src_names: set[str] = set()
        moved = 0
        deduped = 0

        with store._tx(True) as conn:
            dst_filter = "AND source = ?" if body.source else ""
            dst_params: tuple[Any, ...] = (dst_sid, body.source) if body.source else (dst_sid,)
            dst_meta = conn.execute(
                f"""SELECT MAX(source) AS source,
                           MAX(json_extract(event_json, '$.context.session_name')) AS sname,
                           MAX(CASE WHEN project IS NOT NULL AND project != '' THEN project END) AS project,
                           COUNT(*) AS cnt
                    FROM raw_events
                    WHERE deleted = 0
                      AND json_extract(event_json, '$.context.session_id') = ? {dst_filter}""",
                dst_params,
            ).fetchone()
            if not dst_meta or int(dst_meta["cnt"] or 0) == 0:
                raise HTTPException(status_code=404, detail=f"Target session not found: {dst_sid}")

            merge_source = body.source or str(dst_meta["source"] or "")
            target_proj = dst_meta["project"]
            target_name = (
                (body.display_name or "").strip()
                or display_names.get(dst_sid)
                or str(dst_meta["sname"] or dst_sid)
            )

            # Scope merge strictly within the same source namespace; dedupe only near-simultaneous
            # identical captures (<=60s) and never tombstone messages referenced as memory/decision evidence.
            referenced_ids: set[str] = set()
            for tbl in ("memory_evidence", "decision_evidence"):
                with contextlib.suppress(sqlite3.Error):
                    referenced_ids.update(
                        str(x[0]) for x in conn.execute(f"SELECT raw_id FROM {tbl}").fetchall()
                    )

            existing_target_times: dict[tuple[str, str], list[int]] = {}
            for r in conn.execute(
                """SELECT actor, body_text, t_start FROM raw_events
                   WHERE deleted = 0 AND source = ?
                     AND json_extract(event_json, '$.context.session_id') = ?
                   ORDER BY t_start DESC LIMIT 5000""",
                (merge_source, dst_sid),
            ).fetchall():
                k = (str(r["actor"] or ""), str(r["body_text"] or "").strip())
                existing_target_times.setdefault(k, []).append(int(r["t_start"] or 0))

            src_rows = conn.execute(
                """SELECT id, actor, body_text, t_start, privacy_tier, event_json FROM raw_events
                   WHERE deleted = 0 AND source = ?
                     AND json_extract(event_json, '$.context.session_id') = ?
                   ORDER BY t_start ASC""",
                (merge_source, src_sid),
            ).fetchall()

            dedup_ids: list[str] = []
            for r in src_rows:
                rid = str(r["id"])
                ev = json.loads(r["event_json"] or "{}")
                ctx = ev.get("context") or {}
                old_name = str(ctx.get("session_name") or "").strip()
                if old_name:
                    src_names.add(old_name)
                key = (str(r["actor"] or ""), str(r["body_text"] or "").strip())
                ts = int(r["t_start"] or 0)
                ts_list = existing_target_times.get(key) or []
                is_near_dup = any(abs(ts - existing_ts) <= 60_000 for existing_ts in ts_list)
                if is_near_dup and rid not in referenced_ids:
                    dedup_ids.append(rid)
                    continue
                existing_target_times.setdefault(key, []).append(ts)
                ctx["session_id"] = dst_sid
                ctx["session_name"] = target_name
                ev["context"] = ctx
                preserved_tier = str(r["privacy_tier"] or "local_only")
                priv = ev.get("privacy") or {}
                priv["tier"] = preserved_tier
                ev["privacy"] = priv
                if target_proj:
                    ev["project"] = target_proj
                conn.execute(
                    """UPDATE raw_events
                       SET event_json = ?, privacy_tier = ?, project = COALESCE(?, project), updated_at = ?
                       WHERE id = ?""",
                    (json.dumps(ev, ensure_ascii=False), preserved_tier, target_proj, now, rid),
                )
                moved += 1

            if dedup_ids:
                del_res = store._soft_delete_raw_ids_in_tx(conn, dedup_ids, now=now)
                deduped = int(del_res["deleted"])

        aliases[src_sid] = dst_sid
        for old_n in src_names:
            k = _canonical_session_key(old_n)
            if k:
                aliases[k] = dst_sid
        for ak, av in list(aliases.items()):
            if av == src_sid:
                aliases[ak] = dst_sid
        if (body.display_name or "").strip():
            display_names[dst_sid] = body.display_name.strip()

        allowed = set(cur_al.get("allow_sessions") or [])
        allowed.discard(src_sid)
        cur_al["allow_sessions"] = sorted(allowed)
        cur_al["session_aliases"] = aliases
        cur_al["session_display_names"] = display_names
        saved_al = save_chat_allowlist(allowlist_path, cur_al)
        _invalidate_doctors("chat")
        return {
            "ok": True,
            "source_session_id": src_sid,
            "target_session_id": dst_sid,
            "source": merge_source,
            "display_name": target_name,
            "moved_messages": moved,
            "deduped_messages": deduped,
            "allowlist": saved_al,
        }

    @router.delete("/api/channels/chat/session/{session_id:path}")
    def chat_delete_session(session_id: str, source: str | None = None) -> dict[str, Any]:
        cur = load_chat_allowlist(allowlist_path)
        allowed = set(cur.get("allow_sessions") or [])
        allowed.discard(session_id)
        pmap = dict(cur.get("project_map") or {})
        pmap.pop(session_id, None)
        stiers = dict(cur.get("session_tiers") or {})
        stiers.pop(session_id, None)
        save_chat_allowlist(
            allowlist_path,
            {**cur, "allow_sessions": sorted(allowed), "project_map": pmap, "session_tiers": stiers},
        )

        to_delete: list[str] = []
        with store._tx(False) as conn:
            if source:
                rows = conn.execute(
                    "SELECT id, event_json FROM raw_events WHERE deleted=0 AND source=? AND json_extract(event_json, '$.context.session_id') = ?",
                    (source, session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, event_json FROM raw_events WHERE deleted=0 AND json_extract(event_json, '$.context.session_id') = ?",
                    (session_id,),
                ).fetchall()
            for r in rows:
                ctx = (json.loads(r["event_json"] or "{}")).get("context") or {}
                if str(ctx.get("session_id") or "") == session_id:
                    to_delete.append(str(r["id"]))
        deleted = 0
        for rid in to_delete:
            store.delete_raw(rid)
            deleted += 1
        _invalidate_doctors("chat")
        return {"session_id": session_id, "source": source, "deleted_messages": deleted}

    @router.post("/api/channels/chat/allowlist")
    def chat_allowlist_update(body: ChatAllowlistUpdateIn) -> dict[str, Any]:
        cur = load_chat_allowlist(allowlist_path)
        allowed = set(cur.get("allow_sessions") or [])
        pmap = dict(cur.get("project_map") or {})
        stiers = dict(cur.get("session_tiers") or {})
        new_tier = body.tier if body.allow else "local_only"
        if new_tier != "local_only":
            allowed.add(body.session_id)
            stiers[body.session_id] = new_tier
        else:
            allowed.discard(body.session_id)
            stiers[body.session_id] = "local_only"
        cleaned_project = (body.project or "").strip()
        clear_project = bool(body.clear_project)
        if cleaned_project:
            pmap[body.session_id] = cleaned_project
            clear_project = False
        elif clear_project or (body.session_id in pmap and new_tier == "local_only"):
            pmap.pop(body.session_id, None)
        saved = save_chat_allowlist(
            allowlist_path,
            {
                **cur,
                "allow_sessions": sorted(allowed),
                "session_tiers": stiers,
                "project_map": pmap,
            },
        )
        updated = _apply_session_policy_to_store(
            body.session_id,
            new_tier,
            pmap.get(body.session_id),
            source=body.source,
            clear_project=clear_project,
        )
        _invalidate_doctors("chat")
        return {"allowlist": saved, "updated_messages": updated}

    @router.get("/api/channels/chat/sessions/known")
    def chat_known_sessions(source: str | None = None) -> dict[str, Any]:
        """Fast (<10ms) known IM session list for connector daemons (isolated RO handle + covering-index delta guard)."""
        db_path = root / "hub.sqlite3"
        chat_al = load_chat_allowlist(allowlist_path)
        display_map = chat_al.get("session_display_names") or {}
        if source and source in _NON_IM_CORE_SOURCES:
            sessions = _list_im_sessions(db_path, allowlist=chat_al, source_filter=source)
            return {"sessions": sessions, "count": len(sessions)}

        # Non-blocking stale-while-revalidate when another request is actively recomputing known sessions.
        with known_sessions_ro_db["state_lock"]:
            if (
                known_sessions_ro_db["recomputing"]
                and known_sessions_ro_db["cache_data"] is not None
                and not known_sessions_ro_db["dirty"]
            ):
                sessions = _materialize_im_sessions(
                    known_sessions_ro_db["cache_data"], display_map, source_filter=source
                )
                return {"sessions": sessions, "count": len(sessions)}

        with known_sessions_ro_db["lock"]:
            conn, db_sig = _get_ro_conn_locked(known_sessions_ro_db, db_path)
            if conn is None or db_sig is None:
                return {"sessions": [], "count": 0}

            now_mono = time.monotonic()
            with known_sessions_ro_db["state_lock"]:
                cached_by_key = known_sessions_ro_db["cache_data"]
                cached_sig = known_sessions_ro_db["cache_key"]
                cached_dirty = bool(known_sessions_ro_db["dirty"])
                cached_max_rid = int(known_sessions_ro_db["max_rid"] or 0)
                cached_src_sig = tuple(known_sessions_ro_db["src_sig"] or ())
                cached_built_at = float(known_sessions_ro_db["built_at"] or 0.0)
                cached_age = now_mono - cached_built_at
                ttl_s = float(known_sessions_ro_db["ttl_s"])

            seeded_from_channels = False
            if cached_by_key is None:
                with channels_ro_db["state_lock"]:
                    seed = channels_ro_db.get("im_seed")
                if seed is not None and seed[0] == (db_sig[0], db_sig[1]):
                    cached_by_key = seed[1]
                    cached_max_rid = int(seed[2])
                    cached_src_sig = tuple(seed[3])
                    cached_built_at = float(seed[4])
                    cached_age = now_mono - cached_built_at
                    cached_dirty = False
                    cached_sig = None
                    seeded_from_channels = True

            if not cached_dirty and cached_by_key is not None and cached_sig == db_sig:
                sessions = _materialize_im_sessions(cached_by_key, display_map, source_filter=source)
                return {"sessions": sessions, "count": len(sessions)}

            # Fast covering-index guard when SQLite's global data_version moved solely due to core
            # (browser/window/clipboard/ai_chat) or non-IM connector (dev.github/calendar/obsidian) writes:
            # O(K log N) skip-scan discovers active IM sources (~0.02ms) + covering-index signature over
            # IM sources ONLY (~7ms) — zero full-table or 100k-row JSON scans even across large ai_chat bursts.
            if not cached_dirty and cached_by_key is not None:
                in_probe_tx = False
                try:
                    conn.execute("BEGIN")
                    in_probe_tx = True
                    dv_probe_row = conn.execute("PRAGMA data_version").fetchone()
                    probe_sig = (
                        (db_sig[0], db_sig[1], int(dv_probe_row[0])) if dv_probe_row else db_sig
                    )
                    max_rid_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                    cur_max_rid = int(max_rid_row[0] or 0) if max_rid_row else 0
                    known_sources = tuple(sorted({src for _, src in cached_by_key}))
                    cur_str_s, cur_mix_s = _discover_im_session_sources(conn)
                    cur_im_sources = tuple(sorted(set(cur_str_s) | set(cur_mix_s)))
                    if cur_im_sources == known_sources:
                        delta_rids = cur_max_rid - cached_max_rid
                        has_new_im = False
                        if 0 < delta_rids <= 500:
                            has_new_im = (
                                conn.execute(
                                    """SELECT 1
                                       FROM raw_events NOT INDEXED
                                       WHERE rowid > ? AND deleted = 0
                                         AND source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')
                                         AND json_extract(event_json, '$.context.session_id') IS NOT NULL
                                         AND json_extract(event_json, '$.context.session_id') != ''
                                       LIMIT 1""",
                                    (cached_max_rid,),
                                ).fetchone()
                                is not None
                            )
                        if not has_new_im:
                            cur_src_sig = _probe_known_sources_sig(conn, known_sources)
                            if cur_src_sig == cached_src_sig:
                                schedule_swr = cached_age >= ttl_s
                                # Pick up fresher background SWR cache if one already completed.
                                resolved_ck = (str(db_path.resolve()) if db_path.exists() else str(db_path), "")
                                with _IM_SESSIONS_CACHE_LOCK:
                                    g_snap = _IM_SESSIONS_CACHE.get(resolved_ck)
                                if (
                                    isinstance(g_snap, dict)
                                    and g_snap.get("inode") == probe_sig[:2]
                                    and float(g_snap.get("built_at") or 0.0) > cached_built_at
                                    and isinstance(g_snap.get("by_key"), dict)
                                ):
                                    cached_by_key = g_snap["by_key"]
                                    cached_built_at = float(g_snap["built_at"])
                                    schedule_swr = (now_mono - cached_built_at) >= ttl_s
                                with known_sessions_ro_db["state_lock"]:
                                    known_sessions_ro_db["cache_key"] = probe_sig
                                    known_sessions_ro_db["max_rid"] = cur_max_rid
                                    known_sessions_ro_db["cache_data"] = cached_by_key
                                    known_sessions_ro_db["src_sig"] = cached_src_sig
                                    known_sessions_ro_db["built_at"] = now_mono if schedule_swr else cached_built_at
                                    if seeded_from_channels:
                                        known_sessions_ro_db["dirty"] = False
                                if schedule_swr:
                                    _schedule_im_sessions_refresh(db_path, resolved_ck, "")
                                sessions = _materialize_im_sessions(
                                    cached_by_key, display_map, source_filter=source
                                )
                                return {"sessions": sessions, "count": len(sessions)}
                finally:
                    if in_probe_tx:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute("COMMIT")

            with known_sessions_ro_db["state_lock"]:
                known_sessions_ro_db["recomputing"] = True
            snap_sig = db_sig
            in_tx = False
            new_max_rid = 0
            new_src_sig: tuple[tuple[str, str, int], ...] = ()
            try:
                conn.execute("BEGIN")
                in_tx = True
                dv_snap_row = conn.execute("PRAGMA data_version").fetchone()
                if dv_snap_row:
                    snap_sig = (db_sig[0], db_sig[1], int(dv_snap_row[0]))
                by_key = _get_im_sessions_by_key(db_path, source_filter=None, conn=conn)
                max_rid_row = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM raw_events").fetchone()
                new_max_rid = int(max_rid_row[0] or 0) if max_rid_row else 0
                new_src_sig = _probe_known_sources_sig(conn, tuple(sorted({src for _, src in by_key})))
            finally:
                if in_tx:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("COMMIT")
                with known_sessions_ro_db["state_lock"]:
                    known_sessions_ro_db["recomputing"] = False
            with known_sessions_ro_db["state_lock"]:
                known_sessions_ro_db["cache_key"] = snap_sig
                known_sessions_ro_db["cache_data"] = by_key
                known_sessions_ro_db["max_rid"] = new_max_rid
                known_sessions_ro_db["src_sig"] = new_src_sig
                known_sessions_ro_db["built_at"] = time.monotonic()
                known_sessions_ro_db["dirty"] = False
            with channels_ro_db["state_lock"]:
                channels_ro_db["im_by_key"] = by_key
        sessions = _materialize_im_sessions(by_key, display_map, source_filter=source)
        return {"sessions": sessions, "count": len(sessions)}

    @router.post("/api/channels/chat/batch-allow")
    def chat_batch_allow(body: ChatBatchAllowIn) -> dict[str, Any]:
        """Batch update Agent privacy policy and optional project binding across multiple connector sessions."""
        clean_ids = list(dict.fromkeys(s.strip() for s in body.session_ids if s and s.strip()))
        if not clean_ids:
            raise HTTPException(status_code=400, detail="At least one non-empty session_id is required")
        cur = load_chat_allowlist(allowlist_path)
        allowed = set(cur.get("allow_sessions") or [])
        pmap = dict(cur.get("project_map") or {})
        stiers = dict(cur.get("session_tiers") or {})
        eff_tier = "local_only" if (not body.allow or body.tier == "local_only") else body.tier
        eff_allow = eff_tier != "local_only"
        clean_proj = (body.project or "").strip() or None

        for sid in clean_ids:
            if eff_allow:
                allowed.add(sid)
                stiers[sid] = eff_tier
            else:
                allowed.discard(sid)
                stiers[sid] = "local_only"
            if clean_proj is not None:
                pmap[sid] = clean_proj

        saved = save_chat_allowlist(
            allowlist_path,
            {
                **cur,
                "allow_sessions": sorted(allowed),
                "session_tiers": stiers,
                "project_map": pmap,
            },
        )
        total_updated = 0
        for sid in clean_ids:
            total_updated += _apply_session_policy_to_store(
                sid, eff_tier, pmap.get(sid), source=body.source
            )
        _invalidate_doctors()
        return {
            "ok": True,
            "updated_sessions": len(clean_ids),
            "updated_messages": total_updated,
            "tier": eff_tier,
            "allow": eff_allow,
            "project": clean_proj,
            "allowlist": saved,
        }

    @router.post("/api/channels/chat/dedupe")
    def chat_dedupe_messages(body: ChatDedupeIn) -> dict[str, Any]:
        """Collapse cross-channel (OCR vs notification) and repeated banner duplicate messages cleanly."""
        db_path = root / "hub.sqlite3"
        if not db_path.is_file():
            return {
                "ok": True,
                "scanned": 0,
                "duplicates_found": 0,
                "deleted": 0,
                "by_kind_deleted": {},
                "sessions_cleaned": 0,
                "dry_run": body.dry_run,
            }

        window_ms = int(body.window_minutes) * 60_000
        kind_ranks = {"message": 3, "visible_message": 2, "notification_message": 1}

        with store._tx(False) as conn:
            cited_ids: set[str] = {
                str(r[0])
                for r in conn.execute(
                    """SELECT raw_id FROM memory_evidence
                       UNION
                       SELECT raw_id FROM decision_evidence"""
                ).fetchall()
            }
            clauses = [
                "deleted = 0",
                "kind IN ('message', 'visible_message', 'notification_message')",
                "json_extract(event_json, '$.context.session_id') IS NOT NULL",
                "json_extract(event_json, '$.context.session_id') != ''",
            ]
            params: list[Any] = []
            if body.source:
                clauses.append("source = ?")
                params.append(body.source)
            else:
                clauses.append(
                    "source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"
                )
            if body.session_id:
                clauses.append("json_extract(event_json, '$.context.session_id') = ?")
                params.append(body.session_id)

            rows = conn.execute(
                f"""SELECT id, source, kind, t_start, actor, body_text,
                           json_extract(event_json, '$.context.session_id') AS sid
                    FROM raw_events
                    WHERE {' AND '.join(clauses)}
                    ORDER BY source ASC, sid ASC, t_start ASC, id ASC""",
                params,
            ).fetchall()

        to_delete: list[tuple[str, str, str]] = []
        active_by_group: dict[tuple[str, str], list[dict[str, Any]]] = {}

        for r in rows:
            rid = str(r["id"])
            src = str(r["source"] or "")
            sid = str(r["sid"] or "")
            kind = str(r["kind"] or "")
            t_start = int(r["t_start"] or 0)
            actor_norm = _CHAT_WS_RE.sub(" ", unicodedata.normalize("NFKC", str(r["actor"] or "")).strip()).lower()
            raw_text = str(r["body_text"] or "").strip()
            norm = _normalize_chat_body(raw_text)
            if len(norm) < 2:
                continue
            stripped = _strip_actor_prefix(norm, actor_norm)
            if len(stripped) < 2:
                stripped = norm
            entry = {
                "id": rid,
                "sid": sid,
                "kind": kind,
                "kind_rank": kind_ranks.get(kind, 0),
                "actor_norm": actor_norm,
                "stripped": stripped,
                "raw_len": len(raw_text),
                "t_start": t_start,
                "is_cited": rid in cited_ids,
                "has_ellipsis": raw_text.endswith("...") or raw_text.endswith("…"),
            }
            entry["score"] = (1 if entry["is_cited"] else 0, entry["kind_rank"], entry["raw_len"], -t_start)

            group_key = (src, sid)
            kept = active_by_group.setdefault(group_key, [])
            cutoff = t_start - window_ms
            if kept and kept[0]["t_start"] < cutoff:
                kept[:] = [k for k in kept if k["t_start"] >= cutoff]

            matched_idx: int | None = None
            for idx in range(len(kept) - 1, -1, -1):
                prev = kept[idx]
                dt = abs(t_start - prev["t_start"])
                is_cross = kind != prev["kind"]
                both_notif = kind == "notification_message" and prev["kind"] == "notification_message"
                max_len = max(len(stripped), len(prev["stripped"]))
                min_len = min(len(stripped), len(prev["stripped"]))
                if is_cross or both_notif:
                    max_dt = window_ms
                elif max_len >= 12:
                    max_dt = min(window_ms, 10 * 60_000)
                else:
                    max_dt = 90_000
                if dt > max_dt:
                    continue

                is_match = False
                if stripped == prev["stripped"]:
                    if (
                        is_cross
                        or both_notif
                        or max_len >= 12
                        or actor_norm == prev["actor_norm"]
                        or not actor_norm
                        or not prev["actor_norm"]
                    ):
                        is_match = True
                elif (
                    (
                        kind == "notification_message"
                        or prev["kind"] == "notification_message"
                        or entry["has_ellipsis"]
                        or prev["has_ellipsis"]
                    )
                    and min_len >= 8
                    and (stripped.startswith(prev["stripped"]) or prev["stripped"].startswith(stripped))
                ):
                    is_match = True

                if is_match:
                    matched_idx = idx
                    break

            if matched_idx is None:
                kept.append(entry)
                continue

            prev = kept[matched_idx]
            if entry["score"] > prev["score"]:
                if not prev["is_cited"]:
                    to_delete.append((prev["id"], prev["kind"], prev["sid"]))
                    kept[matched_idx] = entry
                else:
                    kept.append(entry)
            else:
                if not entry["is_cited"]:
                    to_delete.append((entry["id"], entry["kind"], entry["sid"]))

        by_kind: dict[str, int] = {}
        touched_sessions: set[str] = set()
        for _, kind, sid in to_delete:
            by_kind[kind] = by_kind.get(kind, 0) + 1
            touched_sessions.add(sid)

        deleted_count = 0
        if to_delete and not body.dry_run:
            ids = [rid for rid, _, _ in to_delete]
            del_res = store.delete_raw_batch(ids)
            deleted_count = int(del_res["deleted"])
            _invalidate_doctors()

        return {
            "ok": True,
            "scanned": len(rows),
            "duplicates_found": len(to_delete),
            "deleted": deleted_count,
            "by_kind_deleted": by_kind,
            "sessions_cleaned": len(touched_sessions),
            "dry_run": body.dry_run,
        }

    @router.get("/api/channels/chat/candidates")
    def chat_distill_candidates(
        source: str | None = None,
        session_id: str | None = None,
        days: int = 14,
        limit: int = 35,
    ) -> dict[str, Any]:
        """Zero-LLM deterministic high-signal candidate extractor for evidence-gated chat distillation."""
        db_path = root / "hub.sqlite3"
        capped_days = max(1, min(int(days), 90))
        capped_limit = max(1, min(int(limit), 80))
        if not db_path.is_file():
            return {
                "source": source,
                "session_id": session_id,
                "days": capped_days,
                "scanned_messages": 0,
                "pending_episodes": 0,
                "by_kind": {},
                "items": [],
            }

        since_ms = now_ms() - capped_days * 86_400_000
        chat_al = load_chat_allowlist(allowlist_path)
        display_map = chat_al.get("session_display_names") or {}
        pmap = chat_al.get("project_map") or {}

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            cited_ids: set[str] = {
                str(r[0])
                for r in conn.execute(
                    """SELECT raw_id FROM memory_evidence
                       UNION
                       SELECT raw_id FROM decision_evidence"""
                ).fetchall()
            }
            source_clean = (source or "").strip() or None
            session_id_clean = (session_id or "").strip() or None
            clauses = [
                "deleted = 0",
                "t_start >= ?",
                f"kind NOT IN {_CONNECTOR_FEED_KINDS_SQL}",
                "json_extract(event_json, '$.context.session_id') IS NOT NULL",
                "json_extract(event_json, '$.context.session_id') != ''",
                "json_extract(event_json, '$.context.article_id') IS NULL",
            ]
            params: list[Any] = [since_ms]
            if source_clean:
                clauses.append("source = ?")
                params.append(source_clean)
            else:
                clauses.append(
                    "source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"
                )
            if session_id_clean:
                clauses.append("json_extract(event_json, '$.context.session_id') = ?")
                params.append(session_id_clean)

            rows = conn.execute(
                f"""SELECT id, source, kind, t_start, actor, project, privacy_tier, body_text, event_json
                    FROM raw_events
                    WHERE {' AND '.join(clauses)}
                    ORDER BY t_start DESC
                    LIMIT 2500""",
                params,
            ).fetchall()

            if source_clean and session_id_clean:
                pending_ep = int(
                    conn.execute(
                        """SELECT COUNT(DISTINCT e.id)
                           FROM episodes e
                           JOIN episode_events ee ON ee.episode_id = e.id
                           JOIN raw_events r ON r.id = ee.raw_id
                           WHERE e.primary_source = ?
                             AND e.status NOT IN ('curated', 'skipped_low_signal')
                             AND r.deleted = 0
                             AND json_extract(r.event_json, '$.context.session_id') = ?""",
                        (source_clean, session_id_clean),
                    ).fetchone()[0]
                )
            elif source_clean:
                pending_ep = int(
                    conn.execute(
                        """SELECT COUNT(*) FROM episodes
                           WHERE primary_source = ?
                             AND status NOT IN ('curated', 'skipped_low_signal')""",
                        (source_clean,),
                    ).fetchone()[0]
                )
            elif session_id_clean:
                pending_ep = int(
                    conn.execute(
                        """SELECT COUNT(DISTINCT e.id)
                           FROM episodes e
                           JOIN episode_events ee ON ee.episode_id = e.id
                           JOIN raw_events r ON r.id = ee.raw_id
                           WHERE e.status NOT IN ('curated', 'skipped_low_signal')
                             AND e.primary_source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')
                             AND r.deleted = 0
                             AND json_extract(r.event_json, '$.context.session_id') = ?""",
                        (session_id_clean,),
                    ).fetchone()[0]
                )
            else:
                pending_ep = int(
                    conn.execute(
                        """SELECT COUNT(*) FROM episodes
                           WHERE status NOT IN ('curated', 'skipped_low_signal')
                             AND primary_source NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"""
                    ).fetchone()[0]
                )
        finally:
            conn.close()

        seen_norm: set[str] = set()
        candidates: list[dict[str, Any]] = []
        by_kind: dict[str, int] = {}

        for r in rows:
            rid = str(r["id"])
            if rid in cited_ids:
                continue
            raw_text = str(r["body_text"] or "").strip()
            classified = _classify_chat_signal(raw_text)
            if classified is None:
                continue
            target_type, reason, base_score = classified
            norm = _normalize_chat_body(raw_text)
            if norm in seen_norm:
                continue
            seen_norm.add(norm)

            ev_obj = json.loads(r["event_json"] or "{}")
            ctx = ev_obj.get("context") if isinstance(ev_obj, dict) else {}
            ctx = ctx if isinstance(ctx, dict) else {}
            sid = str(ctx.get("session_id") or "")
            sname = str(display_map.get(sid) or ctx.get("session_name") or sid)
            actor = str(r["actor"] or "对方")
            actor_disp = "我" if actor.lower() == "self" else actor
            proj = str(pmap.get(sid) or r["project"] or "").strip() or None
            tier = str(r["privacy_tier"] or "local_only")
            is_group = bool(ctx.get("is_group"))

            clean_body_text = _CHAT_DEDUP_PREFIX_RE.sub("", raw_text).strip()
            title = _make_candidate_title(clean_body_text, sname, target_type)
            body_suggestion = f"[{sname} · {actor_disp}] {clean_body_text}"
            score = base_score + (4 if r["kind"] == "visible_message" else 0) + (3 if tier == "shareable" else 0)
            by_kind[target_type] = by_kind.get(target_type, 0) + 1
            candidates.append(
                {
                    "raw_id": rid,
                    "evidence_ids": [rid],
                    "target_type": target_type,
                    "kind_label": _CHAT_KIND_LABELS.get(target_type, target_type),
                    "signal_reason": reason,
                    "score": score,
                    "title": title,
                    "body": body_suggestion,
                    "raw_text": clean_body_text,
                    "actor": actor_disp,
                    "session_id": sid,
                    "session_name": sname,
                    "is_group": is_group,
                    "project": proj,
                    "privacy_tier": tier,
                    "scope": "project" if proj else "global",
                    "t_start": int(r["t_start"] or 0),
                }
            )

        candidates.sort(key=lambda c: (int(c["score"]), int(c["t_start"])), reverse=True)
        return {
            "source": source,
            "session_id": session_id,
            "days": capped_days,
            "scanned_messages": len(rows),
            "pending_episodes": pending_ep,
            "by_kind": by_kind,
            "items": candidates[:capped_limit],
        }

    @router.post("/api/channels/chat/distill")
    def chat_distill_commit(body: ChatDistillIn) -> dict[str, Any]:
        """Commit owner-reviewed chat candidates into evidence-grounded L3 Memories & Decisions."""
        now = now_ms()
        created: list[dict[str, Any]] = []
        all_ev_ids: set[str] = set()
        touched_projects: set[str | None] = set()

        # Pre-validate that every item references at least one real non-deleted raw event
        validated_items: list[tuple[ChatDistillItemIn, list[str]]] = []
        with store._tx(False) as conn:
            for item in body.items:
                req_ids = list(dict.fromkeys(e.strip() for e in item.evidence_ids if e and e.strip()))
                if not req_ids:
                    raise HTTPException(status_code=400, detail="Every distilled item must cite at least one raw evidence_id")
                ph = ",".join("?" for _ in req_ids)
                found = [
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT id FROM raw_events WHERE deleted = 0 AND id IN ({ph})",
                        req_ids,
                    ).fetchall()
                ]
                if not found:
                    raise HTTPException(status_code=400, detail=f"No active raw evidence found for item: {item.title}")
                validated_items.append((item, found))

        for item, ev_ids in validated_items:
            title = item.title.strip()
            body_text = item.body.strip()
            if not title or not body_text:
                continue
            proj = (item.project or "").strip() or None
            if proj == "unassigned":
                proj = None
            eff_scope = item.scope
            if eff_scope == "global":
                proj = None
            elif eff_scope == "project" and not proj:
                eff_scope = "global"

            clean_tags = list(dict.fromkeys(t.strip().lstrip("#") for t in item.tags if t and t.strip()))
            expires_at = (
                now + item.expires_in_days * 86_400_000
                if item.expires_in_days and item.expires_in_days > 0
                else (now + 7 * 86_400_000 if eff_scope == "ephemeral" else None)
            )

            # When owner distills local_only evidence into a shareable/redacted memory or decision,
            # upgrade the backing evidence atomically via update_raw_privacy (respecting raw secret firewall)
            # so entity_edges, raw_chunks_fts, and expand_evidence stay 100% consistent (zero 404s).
            privacy_rank = {"local_only": 0, "redacted": 1, "shareable": 2}
            if privacy_rank.get(item.privacy_tier, 0) > 0:
                ph_ev = ",".join("?" for _ in ev_ids)
                with store._tx(False) as conn:
                    ev_rows = conn.execute(
                        f"SELECT id, title, body_text, privacy_tier, event_json FROM raw_events WHERE deleted = 0 AND id IN ({ph_ev})",
                        ev_ids,
                    ).fetchall()
                to_upgrade = [
                    str(r["id"])
                    for r in ev_rows
                    if privacy_rank.get(str(r["privacy_tier"] or "local_only"), 0)
                    < privacy_rank.get(item.privacy_tier, 0)
                    and not _raw_row_has_secret_lock(r)
                ]
                if to_upgrade:
                    with store.batch_write():
                        for eid in to_upgrade:
                            store.update_raw_privacy(eid, item.privacy_tier)
                    _invalidate_known_sessions_cache(clear_global=True)
                    _invalidate_ai_chat_cache(root / "hub.sqlite3")
                    _invalidate_connector_feeds_cache(root / "hub.sqlite3")

            if item.target_type == "decision":
                dec_proj = proj or "unassigned"
                batch = CurationBatchIn(
                    curator_agent="owner",
                    decisions=[
                        DecisionCurationIn(
                            project=dec_proj,
                            topic=title,
                            statement=body_text,
                            authority="user_confirmed",
                            confidence=1.0,
                            evidence_ids=ev_ids,
                        )
                    ],
                    notes="Distilled from connector chat",
                )
                committed = store.commit_curation_batch(batch, allow_local_only=True, sync_md=False)
                created_id = str(committed["committed"]["decisions"][0])
                with store._tx(True) as conn:
                    conn.execute(
                        """UPDATE decisions
                           SET privacy_tier=?, trust_level='user_direct', curated_by='owner', updated_at=?
                           WHERE id=?""",
                        (item.privacy_tier, now, created_id),
                    )
                    conn.execute("DELETE FROM decisions_fts WHERE decision_id=?", (created_id,))
                    conn.execute(
                        "INSERT INTO decisions_fts(decision_id, tokens) VALUES (?, ?)",
                        (created_id, index_tokens(f"{dec_proj}\n{title}\n{body_text}")),
                    )
                artifact_type = "decision"
            else:
                mem = store.save_manual_memory(
                    MemoryCurationIn(
                        title=title,
                        body=body_text,
                        kind=item.target_type,
                        project=proj,
                        scope=eff_scope,
                        expires_at=expires_at,
                        trust_level="user_direct",
                        tags=clean_tags,
                        evidence_ids=ev_ids,
                    ),
                    author="owner",
                    allow_local_only=True,
                    sync_md=False,
                )
                created_id = str(mem["id"])
                with store._tx(True) as conn:
                    if item.target_type == "procedure":
                        conn.execute(
                            """UPDATE memories
                               SET privacy_tier=?, trust_level='user_direct', needs_review=0,
                                   procedural=1, procedural_promoted_at=COALESCE(procedural_promoted_at, ?),
                                   updated_at=?
                               WHERE id=?""",
                            (item.privacy_tier, now, now, created_id),
                        )
                    else:
                        conn.execute(
                            """UPDATE memories
                               SET privacy_tier=?, trust_level='user_direct', needs_review=0, updated_at=?
                               WHERE id=?""",
                            (item.privacy_tier, now, created_id),
                        )
                    conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (created_id,))
                    conn.execute(
                        "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                        (created_id, index_tokens(f"{title}\n{body_text}\n{proj or ''}\n{' '.join(clean_tags)}")),
                    )
                artifact_type = "memory"

            md_card = mirror_to_markdown_store(
                store,
                root,
                card_id=created_id,
                title=title,
                body=body_text,
                kind="decision" if artifact_type == "decision" else item.target_type,
                project=proj,
                privacy_tier=item.privacy_tier,
                tags=clean_tags,
                evidence_ids=ev_ids,
                expires_at_ms=expires_at,
                author="owner",
            )
            _append_timeline_adjudication(
                target_kind=artifact_type,
                target_id=created_id,
                verdict="accurate",
                note="由连接器对话高信号提炼沉淀",
                project=proj,
                snapshot_summary=f"{title}: {body_text}",
            )
            created_item: dict[str, Any] = {
                "id": created_id,
                "artifact_type": artifact_type,
                "memory_kind": item.target_type,
                "title": title,
                "privacy_tier": item.privacy_tier,
                "evidence_ids": ev_ids,
            }
            if md_card is not None:
                created_item["md_card_id"] = md_card["id"]
                created_item["md_rel_path"] = md_card["rel_path"]
            created.append(created_item)
            all_ev_ids.update(ev_ids)
            touched_projects.add(proj)

        curated_ep_count = 0
        if body.mark_episodes_curated and all_ev_ids:
            ev_list = sorted(all_ev_ids)
            ph = ",".join("?" for _ in ev_list)
            with store._tx(True) as conn:
                ep_rows = conn.execute(
                    f"""SELECT DISTINCT ep_id FROM (
                            SELECT episode_id AS ep_id FROM episode_events WHERE raw_id IN ({ph})
                            UNION
                            SELECT episode_id AS ep_id FROM raw_events WHERE id IN ({ph}) AND episode_id IS NOT NULL
                        )
                        WHERE ep_id IN (SELECT id FROM episodes WHERE status != 'curated')""",
                    [*ev_list, *ev_list],
                ).fetchall()
                for er in ep_rows:
                    conn.execute(
                        "UPDATE episodes SET status='curated', curated_by='owner', updated_at=? WHERE id=?",
                        (now, str(er["ep_id"])),
                    )
                    curated_ep_count += 1

        for p in touched_projects:
            _safe_sync_markdown(p)
        if not touched_projects:
            _safe_sync_markdown(None)

        return {
            "ok": True,
            "created_count": len(created),
            "created": created,
            "curated_episodes": curated_ep_count,
        }

    # ---------------- Vault for Agent (3-Tier Encrypted Entities, Approval Broker & Blind Grants) ----------------
    @router.get("/api/vault/status")
    def vault_status(request: Request) -> dict[str, Any]:
        inited = vault.is_initialized()
        blind_settings = (
            vault.get_blind_settings()
            if inited
            else {"blind_approval_mode": "natural_language", "trusted_hosts": []}
        )
        pairing = _load_extension_pairing()
        ext_af = _extension_autofill_status()
        return {
            "initialized": inited,
            "unlocked": _is_vault_unlocked(),
            "owner_session_valid": _has_valid_owner_session(request),
            "blind_delegate_armed": _is_blind_delegate_armed(),
            "blind_delegate_disarmed_by_owner": bool(session_state.get("blind_disarmed_by_owner")),
            "blind_settings": blind_settings,
            "auto_blind_records": vault.get_auto_blind_record_ids() if inited else [],
            "always_confirm_records": vault.get_always_confirm_record_ids() if inited else [],
            "extension_pairing": {
                "paired": bool(pairing.get("paired")),
                "online": bool(ext_af["extension_online"]),
                "last_seen_ms": int(ext_af["extension_last_seen_ms"]),
                "extension_origin": pairing.get("extension_origin", ""),
                "label": pairing.get("label", ""),
                "paired_at": pairing.get("paired_at", 0),
                "pending": _list_pending_extension_pairs(),
            },
            "vault_path": str(vault.db_path),
            "subjects": vault.list_subjects() if inited else [],
            "records": vault.list_records() if inited else [],
            "policy": vault.get_tier_policy() if inited else {"overrides": {}, "effective": {}, "fields": []},
            "pending_requests_count": _count_pending_vault_requests_fast() if inited else 0,
            "pending_requests": broker.list_requests(status="pending", limit=20) if inited else [],
            "api_key_proposals": broker.api_key_proposals.list_proposals(
                master_key=(
                    _active_vault_master_key()
                    if inited and broker.api_key_proposals.has_unchecked_proposals()
                    else None
                )
            ),
            "api_key_intake_config": vault.get_api_key_intake_config(),
            "agent_readable": vault.read_agent_readable(actor="workbench_preview") if inited else {"readable_fields": {}, "by_record": [], "catalog": []},
            "attachment_presets": get_attachment_presets(),
        }

    @router.post("/api/vault/init")
    def vault_init(body: VaultPassphraseIn, response: Response) -> dict[str, Any]:
        try:
            res = vault.init_vault(body.passphrase)
        except (ValueError, VaultAuthError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        owner_token = _issue_owner_session(body.passphrase, response)
        session_state["blind_disarmed_by_owner"] = False
        if vault.get_blind_settings().get("blind_approval_mode") != "touch_id":
            session_state["blind_passphrase"] = body.passphrase
        return {
            **res,
            "unlocked": True,
            "owner_token": owner_token,
            "blind_delegate_armed": _is_blind_delegate_armed(),
            "blind_delegate_disarmed_by_owner": False,
        }

    @router.post("/api/vault/unlock")
    def vault_unlock(body: VaultPassphraseIn, response: Response) -> dict[str, Any]:
        try:
            vault.unlock_key(body.passphrase)
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        owner_token = _issue_owner_session(body.passphrase, response)
        session_state["blind_disarmed_by_owner"] = False
        synced = vault.sync_tier_projections(body.passphrase)
        if (
            vault.get_auto_blind_record_ids()
            or vault.get_blind_settings().get("blind_approval_mode") != "touch_id"
        ):
            session_state["blind_passphrase"] = body.passphrase
        return {
            "unlocked": True,
            "owner_token": owner_token,
            "blind_delegate_armed": _is_blind_delegate_armed(),
            "blind_delegate_disarmed_by_owner": False,
            "synced_tiers": synced,
            "subjects": vault.list_subjects(),
            "records": vault.list_records(),
            "policy": vault.get_tier_policy(),
        }

    @router.post("/api/vault/lock")
    def vault_lock(response: Response, body: VaultLockIn | None = None) -> dict[str, Any]:
        session_state["passphrase"] = None
        session_state["owner_token"] = None
        session_state["last_active"] = 0.0
        if body and body.full_lock:
            session_state["blind_passphrase"] = None
            session_state["blind_disarmed_by_owner"] = True
        revoked = vault.lock()
        response.delete_cookie(key=_VAULT_OWNER_COOKIE, path="/api/vault")
        return {
            "unlocked": False,
            "blind_delegate_armed": _is_blind_delegate_armed(),
            "blind_delegate_disarmed_by_owner": bool(session_state.get("blind_disarmed_by_owner")),
            "revoked": revoked,
        }

    @router.get("/api/vault/blind-settings")
    def vault_get_blind_settings() -> dict[str, Any]:
        return {
            **vault.get_blind_settings(),
            "blind_delegate_armed": _is_blind_delegate_armed(),
            "unlocked": _is_vault_unlocked(),
        }

    @router.post("/api/vault/blind-settings")
    def vault_update_blind_settings(body: VaultBlindSettingsIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            updated = vault.update_blind_settings(
                blind_approval_mode=body.blind_approval_mode,
                trusted_hosts=body.trusted_hosts,
                actor="workbench_owner",
            )
            if body.blind_approval_mode is not None:
                if body.blind_approval_mode != "touch_id":
                    session_state["blind_passphrase"] = pw
                elif not vault.get_auto_blind_record_ids():
                    session_state["blind_passphrase"] = None
            return {
                **updated,
                "blind_delegate_armed": _is_blind_delegate_armed(),
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/preferences/natural")
    def vault_apply_natural_preference(body: VaultNaturalPrefIn) -> dict[str, Any]:
        try:
            res = vault.apply_natural_language_preference(
                preference=body.preference,
                user_intent_quote=body.user_intent_quote,
                record_id=body.record_id,
                delegate_passphrase=_active_blind_delegate_passphrase(),
                actor=f"nl_pref:{body.agent_name}",
            )
            if body.preference == "strict_touch_id" and not vault.get_auto_blind_record_ids():
                session_state["blind_passphrase"] = None
            return {
                **res,
                "blind_delegate_armed": _is_blind_delegate_armed(),
            }
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (ValueError, VaultAuthError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/extension/pair/start")
    def vault_extension_pair_start(body: VaultExtensionPairStartIn, request: Request) -> dict[str, Any]:
        origin_hdr = (request.headers.get("origin") or "").strip()
        if not origin_hdr or not _EXT_ORIGIN_RE.match(origin_hdr):
            raise HTTPException(
                status_code=403,
                detail="Extension pairing start requires a valid chrome-extension:// or moz-extension:// Origin header",
            )
        now_val = now_ms()
        pair_id = "vpair_" + secrets.token_urlsafe(16)
        label = (body.label or "Read for Agent").strip()[:80] or "Read for Agent"
        with ext_pair_lock:
            _prune_pending_pairs_locked(now_val)
            while len(ext_pair_pending) >= 16:
                oldest = next(iter(ext_pair_pending))
                ext_pair_pending.pop(oldest, None)
            ext_pair_pending[pair_id] = {
                "pair_id": pair_id,
                "extension_origin": origin_hdr,
                "label": label,
                "status": "pending",
                "created_at": now_val,
                "expires_at": now_val + 300_000,
                "claim_token": None,
            }
        req_host = (request.headers.get("host") or "").strip()
        base_origin = f"{request.url.scheme or 'http'}://{req_host}" if req_host else "http://127.0.0.1:8765"
        return {
            "ok": True,
            "pair_id": pair_id,
            "extension_origin": origin_hdr,
            "label": label,
            "status": "pending",
            "approve_url": f"{base_origin}/#/vault?pair={quote(pair_id, safe='')}",
        }

    @router.get("/api/vault/extension/pair/status")
    @router.post("/api/vault/extension/pair/status")
    def vault_extension_pair_status(request: Request) -> dict[str, Any]:
        pairing = _load_extension_pairing()
        origin_hdr = (request.headers.get("origin") or "").strip()
        if origin_hdr and _EXT_ORIGIN_RE.match(origin_hdr):
            matched_origin = bool(
                pairing.get("paired") and origin_hdr.lower() == str(pairing["extension_origin"]).lower()
            )
            raw_tok = (request.headers.get("x-rawmemory-extension-token") or "").strip()
            token_valid = False
            if matched_origin and raw_tok:
                got_hash = hashlib.sha256(raw_tok.encode("utf-8")).hexdigest()
                token_valid = hmac.compare_digest(got_hash, str(pairing["token_sha256"]))
            if matched_origin and token_valid:
                _mark_extension_seen(origin_hdr)
            return {
                "paired": bool(pairing.get("paired")),
                "matched_origin": matched_origin,
                "token_valid": token_valid,
                "label": pairing.get("label", "") if matched_origin else "",
            }
        return {
            "paired": bool(pairing.get("paired")),
            "extension_origin": pairing.get("extension_origin", ""),
            "label": pairing.get("label", ""),
            "paired_at": pairing.get("paired_at", 0),
            "pending": _list_pending_extension_pairs(),
        }

    @router.post("/api/vault/extension/pair/approve")
    def vault_extension_pair_approve(
        body: VaultExtensionPairApproveIn,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        if vault.is_initialized():
            _resolve_owner_passphrase(
                request,
                body.passphrase,
                keep_unlocked=bool(body.passphrase),
                response=response if body.passphrase else None,
            )
        now_val = now_ms()
        with ext_pair_lock:
            _prune_pending_pairs_locked(now_val)
            entry = ext_pair_pending.get(body.pair_id)
            if entry is None:
                raise HTTPException(status_code=404, detail="Pairing request not found or expired")
            if entry.get("status") != "pending":
                raise HTTPException(status_code=400, detail=f"Pairing request already {entry.get('status')}")
            if not body.approve:
                entry["status"] = "denied"
                ext_pair_pending.pop(body.pair_id, None)
                return {"ok": True, "approved": False, "pair_id": body.pair_id}
            ext_token = "vext_" + secrets.token_urlsafe(32)
            tok_hash = hashlib.sha256(ext_token.encode("utf-8")).hexdigest()
            record = {
                "paired": True,
                "extension_origin": entry["extension_origin"],
                "label": entry["label"],
                "token_sha256": tok_hash,
                "paired_at": now_val,
            }
            if ext_pairing_path.parent.is_symlink() or ext_pairing_path.is_symlink():
                raise HTTPException(status_code=400, detail="Extension pairing path is unsafe")
            ext_pairing_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_write_json(ext_pairing_path, record, mode=0o600)
            ext_activity["last_seen_ms"] = 0
            ext_activity["origin"] = ""
            entry["status"] = "approved"
            entry["claim_token"] = ext_token
            entry["expires_at"] = now_val + 120_000
        if vault.is_initialized():
            vault.record_audit(
                None,
                "extension_paired",
                "workbench_owner",
                f"Paired browser extension {record['extension_origin']} ({record['label']})",
            )
        return {
            "ok": True,
            "approved": True,
            "pair_id": body.pair_id,
            "extension_origin": record["extension_origin"],
            "label": record["label"],
            "paired_at": now_val,
        }

    @router.post("/api/vault/extension/pair/claim")
    def vault_extension_pair_claim(body: VaultExtensionPairClaimIn, request: Request) -> dict[str, Any]:
        origin_hdr = (request.headers.get("origin") or "").strip()
        if not origin_hdr or not _EXT_ORIGIN_RE.match(origin_hdr):
            raise HTTPException(status_code=403, detail="Extension pair claim requires a valid extension Origin")
        now_val = now_ms()
        with ext_pair_lock:
            _prune_pending_pairs_locked(now_val)
            entry = ext_pair_pending.get(body.pair_id)
            if entry is None:
                raise HTTPException(status_code=404, detail="Pairing request not found or expired")
            if origin_hdr.lower() != str(entry["extension_origin"]).lower():
                raise HTTPException(status_code=403, detail="Extension Origin mismatch on pair claim")
            if entry["status"] == "pending":
                return {"ok": True, "status": "pending"}
            if entry["status"] != "approved" or not entry.get("claim_token"):
                raise HTTPException(status_code=403, detail="Pairing request was not approved or already claimed")
            tok = str(entry["claim_token"])
            ext_origin = str(entry["extension_origin"])
            label = str(entry["label"])
            ext_pair_pending.pop(body.pair_id, None)
        _mark_extension_seen(ext_origin)
        return {
            "ok": True,
            "status": "paired",
            "extension_token": tok,
            "extension_origin": ext_origin,
            "label": label,
        }

    @router.delete("/api/vault/extension/pair")
    def vault_extension_pair_revoke(request: Request) -> dict[str, Any]:
        if vault.is_initialized():
            _resolve_owner_passphrase(request, None)
        with ext_pair_lock:
            ext_pair_pending.clear()
            ext_activity["last_seen_ms"] = 0
            ext_activity["origin"] = ""
        with contextlib.suppress(OSError):
            ext_pairing_path.unlink(missing_ok=True)
        if vault.is_initialized():
            vault.record_audit(None, "extension_unpaired", "workbench_owner", "Revoked paired browser extension")
        return {"ok": True, "paired": False}

    @router.post("/api/vault/blind-delegate/arm")
    def vault_arm_blind_delegate(
        body: VaultBlindDelegateArmIn,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        """Arm RAM-only blind-use key delegation WITHOUT unlocking plaintext Vault UI (unless unlock_ui=True)."""
        pw = _resolve_owner_passphrase(
            request,
            body.passphrase,
            keep_unlocked=body.unlock_ui,
            response=response if body.unlock_ui else None,
        )
        session_state["blind_passphrase"] = pw
        session_state["blind_disarmed_by_owner"] = False
        # Sync T1 projections once when arming so name/address are immediately available
        synced = vault.sync_tier_projections(pw)
        return {
            "ok": True,
            "blind_delegate_armed": True,
            "blind_delegate_disarmed_by_owner": False,
            "unlocked": _is_vault_unlocked(),
            "synced_tiers": synced,
            **vault.get_blind_settings(),
        }

    @router.post("/api/vault/blind-delegate/disarm")
    def vault_disarm_blind_delegate(
        request: Request,
        body: VaultOptionalPassphraseIn | None = None,
    ) -> dict[str, Any]:
        if vault.is_initialized():
            _resolve_owner_passphrase(request, body.passphrase if body else None)
        session_state["blind_passphrase"] = None
        session_state["blind_disarmed_by_owner"] = True
        revoked = broker.revoke_all_ephemeral()
        return {
            "ok": True,
            "blind_delegate_armed": _is_blind_delegate_armed(),
            "blind_delegate_disarmed_by_owner": True,
            "revoked": revoked,
        }

    @router.get("/api/vault/readable")
    def vault_readable(
        subject: str | None = None,
        record_id: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        return vault.read_agent_readable(
            subject_id=subject,
            record_id=record_id,
            kind=kind,
            actor="local_api",
        )

    @router.get("/api/vault/policy")
    def vault_get_policy() -> dict[str, Any]:
        return vault.get_tier_policy()

    @router.post("/api/vault/policy/field")
    def vault_set_global_field_tier(body: VaultFieldTierIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return vault.set_global_field_tier(body.field_key, body.tier, passphrase=pw)
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/sync-tiers")
    def vault_sync_tiers(request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, None)
        return {"ok": True, "synced": vault.sync_tier_projections(pw)}

    @router.get("/api/vault/audit")
    def vault_audit(limit: int = 40) -> dict[str, Any]:
        return {"audit": vault.list_audit_log(limit=max(1, min(limit, 200)))}

    # Static Vault API Key Intake routes strictly ABOVE parameterized routes (Lesson L3)
    @router.get("/api/vault/api-key/config")
    def vault_get_api_key_config() -> dict[str, Any]:
        return vault.get_api_key_intake_config()

    @router.post("/api/vault/api-key/config")
    def vault_update_api_key_config(body: VaultApiKeyConfigIn, request: Request) -> dict[str, Any]:
        if vault.is_initialized():
            _resolve_owner_passphrase(request, body.passphrase)
        return vault.update_api_key_intake_config(
            correlation_window_ms=body.correlation_window_ms,
            actor="workbench_owner",
        )

    @router.get("/api/vault/api-key/proposals")
    def vault_list_api_key_proposals() -> dict[str, Any]:
        master_key = (
            _active_vault_master_key()
            if vault.is_initialized() and broker.api_key_proposals.has_unchecked_proposals()
            else None
        )
        proposals = broker.api_key_proposals.list_proposals(master_key=master_key)
        return {
            "proposals": proposals,
            "count": len(proposals),
            "vault_unlocked": _is_vault_unlocked(),
            "correlation_window_ms": vault.get_api_key_intake_config()["correlation_window_ms"],
        }

    @router.post("/api/vault/api-key/proposals/{proposal_id}/confirm")
    def vault_confirm_api_key_proposal(
        proposal_id: str,
        request: Request,
        body: VaultApiKeyConfirmIn | None = None,
    ) -> dict[str, Any]:
        req_body = body or VaultApiKeyConfirmIn()
        try:
            pw = _resolve_owner_passphrase(request, req_body.passphrase)
        except HTTPException:
            # Zero-plaintext failure guarantee: immediately scrub candidate secret from RAM on locked/auth error
            broker.api_key_proposals.scrub_proposal(proposal_id)
            raise
        try:
            return broker.api_key_proposals.confirm_proposal(
                proposal_id,
                passphrase=pw,
                action=req_body.action,
                target_record_id=req_body.target_record_id,
                label=req_body.label,
                service_name=req_body.service_name,
                allowed_hosts=req_body.allowed_hosts,
                subject_id=req_body.subject_id,
                project=req_body.project,
                tags=req_body.tags,
                notes=req_body.notes,
                actor="workbench_owner",
            )
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(status_code=404, detail=detail) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    @router.post("/api/vault/api-key/proposals/{proposal_id}/dismiss")
    def vault_dismiss_api_key_proposal(
        proposal_id: str,
        request: Request,
        body: VaultOptionalPassphraseIn | None = None,
    ) -> dict[str, Any]:
        if vault.is_initialized():
            _resolve_owner_passphrase(request, body.passphrase if body else None)
        try:
            return broker.api_key_proposals.dismiss_proposal(proposal_id)
        except KeyError as exc:
            detail = str(exc.args[0]) if exc.args else str(exc)
            raise HTTPException(status_code=404, detail=detail) from None

    # Static Vault Request & Grant routes strictly ABOVE parameterized routes (Lesson L3)
    @router.get("/api/vault/requests/wait")
    def vault_wait_pending_requests(since_seq: int = 0, timeout_seconds: int = 25) -> dict[str, Any]:
        res = broker.wait_for_pending_change(
            since_seq=max(0, int(since_seq)),
            timeout_sec=max(0, min(int(timeout_seconds), 30)),
        )
        res["vault_initialized"] = vault.is_initialized()
        res["vault_unlocked"] = _is_vault_unlocked()
        res["blind_delegate_armed"] = _is_blind_delegate_armed()
        res["blind_delegate_disarmed_by_owner"] = bool(session_state.get("blind_disarmed_by_owner"))
        return res

    @router.get("/api/vault/requests")
    def vault_list_requests(status: str = "pending", limit: int = 30) -> dict[str, Any]:
        return {
            "requests": broker.list_requests(status=status, limit=limit),
            "seq": broker.pending_seq(),
            "vault_unlocked": _is_vault_unlocked(),
        }

    @router.post("/api/vault/requests")
    def vault_create_request(body: VaultRequestCreateIn) -> dict[str, Any]:
        try:
            req = broker.create_request(
                mode=body.mode,
                agent_name=body.agent_name,
                subject_id=body.subject_id,
                record_id=body.record_id,
                fields=body.fields,
                attachment_ids=body.attachment_ids,
                slots=body.slots,
                delivery_mode=body.delivery_mode,
                file_ttl_seconds=body.file_ttl_seconds,
                watermark=body.watermark,
                watermark_text=body.watermark_text,
                file_fields=body.file_fields,
                form_fields=body.form_fields,
                purpose=body.purpose,
                target_origin=body.target_origin,
                env_bindings=body.env_bindings,
                command=body.command,
                ttl_seconds=body.ttl_seconds,
                copy_ttl_seconds=body.copy_ttl_seconds,
                http_method=body.http_method,
                http_url=body.http_url,
                http_headers=body.http_headers,
                http_body=body.http_body,
                auto_dispatch=body.auto_dispatch,
                user_intent_quote=body.user_intent_quote,
                delegate_passphrase=_active_blind_delegate_passphrase(),
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        if req.get("status") == "approved":
            consumed = broker.consume_request_delivery(req["id"])
            return {"ok": True, "auto_approved": bool(req.get("auto_approved")), **consumed}
        if req.get("status") == "awaiting_chat_confirmation":
            return {
                "ok": True,
                "request": req,
                "delivery": None,
                "consumed": False,
                "awaiting_chat_confirmation": True,
                "confirmation_prompt": req.get("confirmation_prompt", ""),
            }
        if body.wait_seconds > 0:
            waited = broker.wait_for_request(req["id"], timeout_sec=float(body.wait_seconds))
            return {"ok": True, **waited}
        return {"ok": True, "request": req, "delivery": None, "consumed": False}

    @router.get("/api/vault/requests/{request_id}")
    def vault_get_request(
        request_id: str,
        request: Request,
        wait_seconds: int = 0,
        consume: bool = True,
    ) -> dict[str, Any]:
        # Defense-in-depth (Wave 3S-1 P1-5): never allow cross-site or browser navigation/subresource
        # GET requests to destructively consume a single-use RAM delivery.
        from urllib.parse import urlsplit

        sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        sec_fetch_mode = (request.headers.get("sec-fetch-mode") or "").strip().lower()
        sec_fetch_dest = (request.headers.get("sec-fetch-dest") or "").strip().lower()
        referer = (request.headers.get("referer") or "").strip()
        if sec_fetch_site == "cross-site":
            raise HTTPException(
                status_code=403,
                detail="Forbidden cross-site request to Vault delivery endpoint",
            )
        if referer:
            try:
                ref_host = (urlsplit(referer).hostname or "").lower()
            except ValueError:
                ref_host = ""
            if ref_host not in {"127.0.0.1", "localhost", "::1"}:
                raise HTTPException(
                    status_code=403,
                    detail="Forbidden cross-site Referer on Vault delivery endpoint",
                )
        non_api_browser_get = (
            sec_fetch_mode in {"navigate", "no-cors"}
            or sec_fetch_dest
            in {"document", "iframe", "image", "script", "style", "object", "embed", "audio", "video"}
        )
        try:
            if not consume or non_api_browser_get:
                return {
                    "ok": True,
                    "request": broker.get_request(request_id),
                    "delivery": None,
                    "consumed": False,
                    "read_only": True,
                }
            if wait_seconds > 0:
                res = broker.wait_for_request(
                    request_id, timeout_sec=float(max(0, min(wait_seconds, 120)))
                )
            else:
                res = broker.consume_request_delivery(request_id)
            return {"ok": True, **res}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/vault/requests/{request_id}/consume")
    def vault_consume_request(
        request_id: str,
        wait_seconds: int = 0,
    ) -> dict[str, Any]:
        try:
            if wait_seconds > 0:
                res = broker.wait_for_request(
                    request_id, timeout_sec=float(max(0, min(wait_seconds, 120)))
                )
            else:
                res = broker.consume_request_delivery(request_id)
            return {"ok": True, **res}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/vault/requests/{request_id}/confirm-chat")
    def vault_confirm_request_in_chat(
        request_id: str,
        body: VaultChatConfirmIn,
    ) -> dict[str, Any]:
        try:
            res = broker.confirm_in_chat(
                request_id,
                user_confirmation_quote=body.user_confirmation_quote,
                delegate_passphrase=_active_blind_delegate_passphrase(),
                trust_origin=body.trust_origin,
            )
            return {"ok": True, **res}
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/requests/{request_id}/decide")
    def vault_decide_request(
        request_id: str,
        body: VaultRequestDecideIn,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(
            request,
            body.passphrase,
            keep_unlocked=body.keep_unlocked if body.approve else False,
            response=response if body.approve else None,
        )
        try:
            result = broker.decide_request(
                request_id,
                approve=body.approve,
                passphrase=pw if body.approve else None,
                approved_fields=body.approved_fields,
                approved_attachment_ids=body.approved_attachment_ids,
                note=body.note,
                decider=body.decider,
                trust_origin=body.trust_origin,
            )
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        if body.approve:
            ext_af = _extension_autofill_status()
            if result.get("grant_id"):
                auto_dispatch = bool(result.get("auto_dispatch", True))
                autofill_avail = bool(
                    ext_af["extension_paired"] and ext_af["extension_online"] and auto_dispatch
                )
                result["extension_paired"] = ext_af["extension_paired"]
                result["extension_online"] = ext_af["extension_online"]
                result["autofill_available"] = autofill_avail
                result["needs_manual_copy"] = bool(auto_dispatch and not autofill_avail)
            else:
                result["extension_paired"] = ext_af["extension_paired"]
                result["extension_online"] = ext_af["extension_online"]
                result["autofill_available"] = False
                result["needs_manual_copy"] = False
        return result

    @router.post("/api/vault/copy")
    def vault_copy_concealed(body: VaultCopyIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return vault.copy_field_to_clipboard(
                pw,
                record_id=body.record_id,
                field=body.field,
                ttl_seconds=body.ttl_seconds,
                wait=body.wait,
                clipboard=vault_clipboard_backend,
                actor="workbench_owner_copy",
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from None

    @router.post("/api/vault/http-proxy")
    def vault_http_proxy(body: VaultHttpProxyIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return vault.proxy_http_request(
                pw,
                method=body.method,
                url=body.url,
                headers=body.headers,
                body=body.body,
                secret_bindings=body.secret_bindings,
                file_fields=body.file_fields or None,
                form_fields=body.form_fields or None,
                timeout_seconds=body.timeout_seconds,
                allow_insecure_http=vault_allow_insecure_http_for_test,
                allow_private_network=vault_allow_private_network_for_test,
                transport=vault_http_transport,
                actor="workbench_owner_http_proxy",
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except RuntimeError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from None

    @router.post("/api/vault/grants/redeem")
    def vault_redeem_blind_grant(body: VaultGrantRedeemIn, request: Request) -> dict[str, Any]:
        # Fail-closed (Wave 3S-1 P0-1): redeeming a blind grant returns decrypted T3 plaintext
        # (`fields`), so unauthenticated loopback agents MUST be rejected with HTTP 403.
        # Permit ONLY:
        #   1) Owner-paired MV3 extension (`Origin` + `X-RawMemory-Extension-Token`), OR
        #   2) Authenticated owner Workbench session (`X-Vault-Owner-Token` / `rm_vault_owner`), OR
        #   3) Explicit owner Vault passphrase header (`X-Vault-Passphrase`, e.g. CLI `raw-vault redeem-grant`).
        origin_hdr = (request.headers.get("origin") or "").strip()
        if origin_hdr and _EXT_ORIGIN_RE.match(origin_hdr):
            _verify_paired_extension(request)
        else:
            raw_hdr_pw = request.headers.get("x-vault-passphrase")
            hdr_passphrase = raw_hdr_pw if (raw_hdr_pw and raw_hdr_pw.strip()) else None
            if hdr_passphrase is not None or _has_valid_owner_session(request):
                _resolve_owner_passphrase(request, hdr_passphrase)
            else:
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Blind grant redemption requires a paired browser extension "
                        "(Origin + X-RawMemory-Extension-Token) or authenticated owner credentials "
                        "(X-Vault-Owner-Token / X-Vault-Passphrase)."
                    ),
                )
        try:
            return broker.redeem_blind_grant(
                body.grant_token,
                current_origin=body.current_origin,
                actor=body.actor,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/grants/enqueue")
    def vault_enqueue_autofill_grant(body: VaultGrantEnqueueIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return broker.enqueue_owner_autofill_grant(
                pw,
                subject_id=body.subject_id,
                record_id=body.record_id,
                fields=body.fields,
                target_origin=body.target_origin,
                actor=body.actor,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/grants/pull")
    def vault_pull_pending_blind_grant(body: VaultGrantPullIn, request: Request) -> dict[str, Any]:
        # Fail-closed: only allow the owner-paired browser extension Origin + X-RawMemory-Extension-Token
        _verify_paired_extension(request)
        try:
            return broker.pull_pending_blind_grant(
                current_origin=body.current_origin,
                actor=body.actor,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/grants/receipt")
    def vault_record_grant_receipt(body: VaultGrantReceiptIn, request: Request) -> dict[str, Any]:
        # Fail-closed: only allow the owner-paired browser extension Origin + X-RawMemory-Extension-Token
        _verify_paired_extension(request)
        try:
            return broker.record_blind_grant_receipt(
                body.grant_id,
                bound_origin=body.bound_origin,
                filled_fields=body.filled_fields,
                skipped_fields=body.skipped_fields,
                actor=body.actor,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.get("/api/vault/grants/{grant_id}/status")
    def vault_grant_status(grant_id: str) -> dict[str, Any]:
        try:
            return broker.get_grant_status(grant_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/vault/grants/{grant_id}/owner-peek")
    def vault_owner_peek_grant(
        grant_id: str,
        body: VaultGrantPeekIn,
        request: Request,
    ) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return broker.owner_peek_grant(grant_id, passphrase=pw)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.post("/api/vault/record")
    def vault_save_record(body: VaultRecordIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, None)
        kind_defaults = {
            "person_profile": "个人资料",
            "company_entity": "企业档案",
            "identity_doc": "证件档案",
            "business_license": "营业执照",
            "payment_card": "银行卡",
            "credential": "网站账号",
            "api_key": "API Key",
            "address": "地址",
            "note": "加密备忘",
        }
        clean_label = (body.label or "").strip() or f"{body.subject_id or 'self'} · {kind_defaults.get(body.kind, body.kind)}"
        try:
            meta = vault.put_record(
                pw,
                kind=body.kind,  # type: ignore[arg-type]
                subject_id=body.subject_id,
                label=clean_label,
                secret_payload=body.payload,
                record_id=body.record_id,
                project=body.project,
                tags=body.tags,
                allowed_commands=body.allowed_commands,
                allowed_hosts=body.allowed_hosts if body.allowed_hosts else None,
                default_tier=body.default_tier,
                field_tiers=body.field_tiers,
            )
            return {"record": meta}
        except (ValueError, VaultAuthError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/record/{record_id}/allowed-hosts")
    def vault_set_record_allowed_hosts(
        record_id: str,
        body: VaultRecordAllowedHostsIn,
        request: Request,
    ) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return {
                "record": vault.set_record_allowed_hosts(
                    record_id,
                    body.allowed_hosts,
                    passphrase=pw,
                    actor="workbench_owner",
                )
            }
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/record/{record_id}/tier")
    def vault_set_record_field_tier(
        record_id: str,
        body: VaultFieldTierIn,
        request: Request,
    ) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            return {
                "record": vault.set_record_field_tier(
                    record_id, body.field_key, body.tier, passphrase=pw
                )
            }
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.post("/api/vault/record/{record_id}/auto-blind")
    def vault_set_record_auto_blind(
        record_id: str,
        body: VaultRecordAutoBlindIn,
        request: Request,
    ) -> dict[str, Any]:
        pw: str | None = None
        if body.enabled or body.passphrase:
            pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            rec = vault.set_record_auto_blind(
                record_id,
                body.enabled,
                passphrase=pw,
                actor="workbench_owner",
            )
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        if body.enabled and pw:
            # Automatically arm RAM-only blind delegation so opted-in secret stays usable (non-plaintext) even after lock
            session_state["blind_passphrase"] = pw
        elif (
            not body.enabled
            and not vault.get_auto_blind_record_ids()
            and vault.get_blind_settings().get("blind_approval_mode") == "touch_id"
        ):
            session_state["blind_passphrase"] = None
        return {
            "record": rec,
            "auto_blind_records": vault.get_auto_blind_record_ids(),
            "blind_delegate_armed": _is_blind_delegate_armed(),
        }

    @router.post("/api/vault/record/{record_id}/always-confirm")
    def vault_set_record_always_confirm(
        record_id: str,
        body: VaultRecordAlwaysConfirmIn,
        request: Request,
    ) -> dict[str, Any]:
        pw: str | None = None
        if not body.enabled or body.passphrase:
            pw = _resolve_owner_passphrase(request, body.passphrase)
        try:
            rec = vault.set_record_always_confirm(
                record_id,
                body.enabled,
                passphrase=pw,
                actor="workbench_owner",
            )
        except VaultAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from None
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        return {
            "record": rec,
            "always_confirm_records": vault.get_always_confirm_record_ids(),
            "auto_blind_records": vault.get_auto_blind_record_ids(),
        }

    @router.get("/api/vault/record/{record_id}")
    def vault_get_record(record_id: str, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, None)
        try:
            return {"record": vault.get_record(pw, record_id, actor="workbench_owner")}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.delete("/api/vault/record/{record_id}")
    def vault_delete_record(record_id: str, request: Request) -> dict[str, Any]:
        _resolve_owner_passphrase(request, None)
        try:
            return vault.delete_record(record_id, actor="workbench_owner", hub_store=store)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    # Static attachment route strictly ABOVE parameterized `/api/vault/attachment/{att_id}` (Lesson L3)
    @router.get("/api/vault/attachment-presets")
    def vault_attachment_presets() -> dict[str, Any]:
        return get_attachment_presets()

    @router.post("/api/vault/discover-docs")
    def vault_discover_docs(request: Request, body: VaultDiscoverDocsIn | None = None) -> dict[str, Any]:
        _resolve_owner_passphrase(request, None)
        owner_tok = str(session_state.get("owner_token") or "")
        if not owner_tok:
            raise HTTPException(status_code=403, detail="Active owner session required")
        req_body = body or VaultDiscoverDocsIn()
        try:
            disc = discover_document_candidates(
                vault_dir=vault.vault_dir,
                data_dir=root,
                query=(req_body.query or "").strip() or None,
                slot=(req_body.slot or "").strip() or None,
                from_history=True,
                include_common_dirs=bool(req_body.include_common_dirs),
                shareable_only=False,
                limit=int(req_body.limit),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        # Check lock / idle-timeout state before taking discovery_tokens_lock, then re-verify inside RLock.
        if not _is_vault_unlocked():
            raise HTTPException(
                status_code=423,
                detail="Vault was locked during document discovery; please unlock and retry.",
            )
        now_mono = time.monotonic()
        expires_at = now_mono + _DISCOVERY_TOKEN_TTL_SEC
        out_cands: list[dict[str, Any]] = []
        with discovery_tokens_lock:
            # Re-verify owner session wasn't locked or rotated mid-scan before storing tokens or returning local_only results!
            cur_owner_tok = str(session_state.get("owner_token") or "")
            if not _is_vault_unlocked() or not cur_owner_tok or not secrets.compare_digest(cur_owner_tok, owner_tok):
                raise HTTPException(
                    status_code=423,
                    detail="Vault was locked during document discovery; please unlock and retry.",
                )
            stale = [k for k, v in discovery_tokens.items() if float(v.get("expires_at") or 0.0) <= now_mono]
            for k in stale:
                discovery_tokens.pop(k, None)
            for cand in disc.get("candidates") or []:
                tok = f"vdisc_{secrets.token_urlsafe(24)}"
                if len(discovery_tokens) >= _DISCOVERY_TOKEN_MAX_ENTRIES:
                    oldest_key = min(
                        discovery_tokens.keys(),
                        key=lambda k: float(discovery_tokens[k].get("expires_at") or 0.0),
                    )
                    discovery_tokens.pop(oldest_key, None)
                discovery_tokens[tok] = {
                    "owner_token": owner_tok,
                    "candidate_id": cand["candidate_id"],
                    "path": cand["path"],
                    "filename": cand["filename"],
                    "file_sha256": cand["file_sha256"],
                    "suggested_slot": cand["suggested_slot"],
                    "suggested_record_kind": cand["suggested_record_kind"],
                    "suggested_label": cand["suggested_label"],
                    "expires_at": expires_at,
                }
                out_cands.append({**cand, "candidate_token": tok})
        return {**disc, "candidates": out_cands}

    @router.post("/api/vault/discover-docs/import")
    def vault_discover_docs_import(body: VaultDiscoverDocsImportIn, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, None)
        owner_tok = str(session_state.get("owner_token") or "")
        if not owner_tok:
            raise HTTPException(status_code=403, detail="Active owner session required")

        if not (body.record_id or "").strip() and not body.create_record:
            raise HTTPException(status_code=400, detail="Either record_id or create_record=True is required")

        now_mono = time.monotonic()
        with discovery_tokens_lock:
            stale = [k for k, v in discovery_tokens.items() if float(v.get("expires_at") or 0.0) <= now_mono]
            for k in stale:
                discovery_tokens.pop(k, None)
            entry = discovery_tokens.get(body.candidate_token)
            if entry is None:
                raise HTTPException(
                    status_code=404,
                    detail="Invalid or expired candidate_token; please re-run document discovery.",
                )
            if not secrets.compare_digest(owner_tok, str(entry.get("owner_token") or "")):
                raise HTTPException(
                    status_code=403,
                    detail="Candidate token does not belong to the active owner session.",
                )
            discovery_tokens.pop(body.candidate_token, None)

        server_cand = {
            "candidate_id": entry["candidate_id"],
            "path": entry["path"],
            "filename": entry["filename"],
            "file_sha256": entry["file_sha256"],
            "suggested_slot": entry["suggested_slot"],
            "suggested_record_kind": entry["suggested_record_kind"],
            "suggested_label": entry["suggested_label"],
            "already_in_vault": False,
        }
        try:
            imp = import_discovered_candidates(
                vault,
                pw,
                [server_cand],
                record_id=(body.record_id or "").strip() or None,
                create_record=bool(body.create_record),
                subject_id=(body.subject_id or "self").strip() or "self",
                slot_override=(body.slot or "").strip() or None,
                label_override=(body.label or "").strip() or None,
                access_tier=body.access_tier,
                dry_run=False,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (ValueError, VaultAuthError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        if imp.get("errors"):
            raise HTTPException(status_code=400, detail=str(imp["errors"][0].get("error") or "Import failed"))
        if imp.get("skipped"):
            sk = imp["skipped"][0]
            return {
                "ok": True,
                "status": "skipped_duplicate",
                "existing_attachment_id": sk.get("existing_attachment_id"),
            }
        if not imp.get("imported"):
            raise HTTPException(status_code=400, detail="No attachment was imported")
        item = imp["imported"][0]
        return {
            "ok": True,
            "status": "imported",
            "record_id": item["record_id"],
            "attachment": item["attachment"],
        }

    @router.post("/api/vault/record/{record_id}/attach")
    async def vault_attach(record_id: str, request: Request) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, None)
        content_type = (request.headers.get("content-type") or "").lower()
        max_body_bytes = _MAX_VAULT_ATTACH_BODY_BYTES
        try:
            cl_hdr = (request.headers.get("content-length") or "").strip()
            if cl_hdr:
                try:
                    cl_val = int(cl_hdr)
                except ValueError:
                    raise HTTPException(status_code=400, detail="Invalid Content-Length header") from None
                if cl_val < 0:
                    raise HTTPException(status_code=400, detail="Invalid Content-Length header")
                if cl_val > max_body_bytes:
                    kind_lbl = "multipart" if "multipart/form-data" in content_type else "JSON"
                    raise HTTPException(
                        status_code=413,
                        detail=f"Attachment {kind_lbl} payload exceeds maximum allowed size ({max_body_bytes} bytes)",
                    )

            if "multipart/form-data" in content_type:
                mp_chunks: deque[bytes] = deque()
                mp_total = 0
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    mp_total += len(chunk)
                    if mp_total > max_body_bytes:
                        mp_chunks.clear()
                        raise HTTPException(
                            status_code=413,
                            detail=f"Attachment multipart payload exceeds maximum allowed size ({max_body_bytes} bytes)",
                        )
                    mp_chunks.append(chunk)

                async def _replay_multipart_receive() -> dict[str, Any]:
                    if mp_chunks:
                        part = mp_chunks.popleft()
                        return {"type": "http.request", "body": part, "more_body": bool(mp_chunks)}
                    return {"type": "http.request", "body": b"", "more_body": False}

                bounded_request = Request(request.scope, receive=_replay_multipart_receive)
                async with bounded_request.form(max_files=8, max_fields=32) as form:
                    upload = form.get("file")
                    if upload is None or not hasattr(upload, "read"):
                        raise HTTPException(status_code=400, detail="Missing 'file' part in multipart upload")
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = await upload.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_ATTACHMENT_BYTES:
                            raise ValueError(
                                f"Attachment exceeds maximum allowed size of {MAX_ATTACHMENT_BYTES} bytes"
                            )
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                    filename = str(form.get("filename") or getattr(upload, "filename", None) or "attachment.bin")
                    mime_type = str(
                        form.get("mime_type")
                        or getattr(upload, "content_type", None)
                        or "application/octet-stream"
                    )
                    slot = str(form.get("slot") or "custom")
                    label = str(form.get("label") or "")
                    note = str(form.get("note") or "")
                    access_tier = str(form.get("access_tier") or "approval_required")
            else:
                body_chunks: list[bytes] = []
                body_total = 0
                async for chunk in request.stream():
                    body_total += len(chunk)
                    if body_total > max_body_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"Attachment JSON payload exceeds maximum allowed size ({max_body_bytes} bytes)",
                        )
                    body_chunks.append(chunk)
                raw_body = b"".join(body_chunks)
                try:
                    raw_json = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"Invalid attachment JSON body: {exc}") from None
                body = VaultAttachmentIn.model_validate(raw_json)
                raw_bytes = base64.b64decode(body.content_b64.encode("ascii"), validate=True)
                filename = body.filename
                mime_type = body.mime_type
                slot = body.slot
                label = body.label
                note = body.note
                access_tier = body.access_tier

            att = vault.add_attachment(
                pw,
                record_id=record_id,
                filename=filename,
                data=raw_bytes,
                mime_type=mime_type,
                slot=slot,
                label=label,
                note=note,
                access_tier=access_tier,
            )
            return {"attachment": att}
        except HTTPException:
            raise
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (ValueError, VaultAuthError, binascii.Error) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.patch("/api/vault/attachment/{att_id}")
    def vault_update_attachment(att_id: str, body: VaultAttachmentPatchIn, request: Request) -> dict[str, Any]:
        _resolve_owner_passphrase(request, None)
        try:
            att = vault.update_attachment_meta(
                att_id,
                slot=body.slot,
                label=body.label,
                note=body.note,
                filename=body.filename,
                access_tier=body.access_tier,
                actor="workbench_owner",
            )
            return {"attachment": att}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

    @router.delete("/api/vault/attachment/{att_id}")
    def vault_delete_attachment(att_id: str, request: Request) -> dict[str, Any]:
        _resolve_owner_passphrase(request, None)
        try:
            return vault.delete_attachment(att_id, actor="workbench_owner")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    @router.get("/api/vault/attachment/{att_id}")
    def vault_download_attachment(att_id: str, request: Request, preview: bool = False) -> Response:
        pw = _resolve_owner_passphrase(request, None)
        try:
            meta, data = vault.get_attachment_bytes(pw, att_id, actor="workbench_owner")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        raw_name = Path(str(meta.get("filename") or "attachment")).name
        suffix = Path(raw_name).suffix
        ascii_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(raw_name).stem).strip("._-") or "attachment"
        ascii_suffix = re.sub(r"[^A-Za-z0-9.]+", "", suffix)
        fallback = f"{ascii_stem}{ascii_suffix}"
        encoded = quote(raw_name, safe="")
        mime = str(meta.get("mime_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
        out_bytes = data
        out_mime = mime
        can_inline = False
        if preview and mime in {"image/heic", "image/heif"}:
            with contextlib.suppress(Exception):
                out_bytes, out_mime = render_preview_bytes(data, mime)
                can_inline = out_mime in _SAFE_PREVIEW_MIMES
        elif preview and mime in _SAFE_PREVIEW_MIMES:
            can_inline = True
        disposition = "inline" if can_inline else "attachment"
        media_type = out_mime if can_inline else "application/octet-stream"
        headers = {
            "Content-Disposition": f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-store, private",
            "X-Content-Type-Options": "nosniff",
        }
        if can_inline and out_mime != "application/pdf":
            headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self' data:; sandbox"
        return Response(content=out_bytes, media_type=media_type, headers=headers)

    @router.get("/api/vault/autofill/{subject_id:path}")
    def vault_autofill(subject_id: str, request: Request, masked: bool = True) -> dict[str, Any]:
        pw = _resolve_owner_passphrase(request, None)
        return vault.build_autofill_bundle(pw, subject_id, masked=masked, actor="workbench_owner")

    @router.post("/api/vault/sync-receipts")
    def vault_sync_receipts(request: Request) -> dict[str, Any]:
        _resolve_owner_passphrase(request, None)
        return vault.sync_masked_receipts_to_hub(store)

    # ---------------- Memory Artifact Timeline ("今天" Default View) & ⌘K Command Search ----------------
    _SOURCE_LABELS = {
        "browser": "浏览器",
        "ai_chat": "AI 对话",
        "clipboard": "剪贴板",
        "window": "窗口焦点",
        "voice": "语音记录",
        "vault": "加密资料库",
        "notes.obsidian": "Obsidian",
        "notes.manual": "手动记录",
        "calendar.local": "日历",
        "email.local": "邮件",
        "location": "位置",
    }

    _plugin_labels_cache: dict[str, Any] = {"ts": 0.0, "map": {}}

    def _label_for_source(src: str) -> str:
        if src in _SOURCE_LABELS:
            return _SOURCE_LABELS[src]
        now_t = time.monotonic()
        if now_t - float(_plugin_labels_cache["ts"]) > 2.0:
            _plugin_labels_cache["map"] = plugin_mgr.source_label_map()
            _plugin_labels_cache["ts"] = now_t
        return str(_plugin_labels_cache["map"].get(src) or src)
    _MEM_KIND_META: dict[str, dict[str, str]] = {
        "decision": {"label": "决策", "tone": "indigo", "desc": "带取代链与明确结论的拍板"},
        "preference": {"label": "偏好", "tone": "amber", "desc": "个人习惯、审美与长期规则"},
        "fact": {"label": "事实", "tone": "sky", "desc": "项目、环境与稳定背景知识"},
        "commitment": {"label": "承诺", "tone": "rose", "desc": "约定、待办与带时效的事项"},
        "workflow": {"label": "工作流", "tone": "violet", "desc": "常用操作步骤与 SOP 惯例"},
        "procedure": {"label": "常驻原则", "tone": "emerald", "desc": "长期遵循的核心原则与常驻规范"},
        "person": {"label": "人物", "tone": "teal", "desc": "联系人、角色与协作关系"},
        "episode_note": {"label": "情景要点", "tone": "emerald", "desc": "单次讨论或调研的浓缩要点"},
        "manual": {"label": "手动备忘", "tone": "slate", "desc": "人工写下的硬规则或备忘"},
    }
    _MEM_KIND_LABELS = {k: v["label"] for k, v in _MEM_KIND_META.items()}
    _PRIVACY_LABELS = {
        "shareable": "已对 Agent 生效",
        "local_only": "仅本机私密",
        "redacted": "脱敏引用",
    }
    _STATUS_LABELS = {
        "active": "生效中",
        "curated": "已沉淀",
        "pending_curation": "待沉淀",
        "superseded": "已被取代",
        "retracted": "已撤回",
        "deleted": "已移除",
        "skipped": "已跳过",
    }
    _TRUST_LABELS = {
        "user_direct": "本人核验",
        "verified": "本人核验",
        "curated_verified": "策展核验",
        "untrusted_external": "外部来源",
    }
    _VERDICT_LABELS = {
        "accurate": "已确认准确",
        "over_extrapolated": "不准确 / 过度推断",
        "incomplete_citation": "证据不全",
        "wrong_supersession": "取代关系有误",
        "stale": "已过时",
        "wrong_scope": "归类 / 范围有误",
        "noise": "无用噪点",
        "must_capture": "重点必留",
        "safe_to_skip": "已跳过",
        "annotated": "已添加批注",
    }
    _DISMISS_VERDICTS = {"noise", "stale", "safe_to_skip"}
    _ISSUE_VERDICTS = {
        "over_extrapolated",
        "incomplete_citation",
        "wrong_supersession",
        "stale",
        "wrong_scope",
        "noise",
    }

    def _load_timeline_adjudications() -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for obj in read_adjudication_records_safe(root):
            key = f"{obj.get('target_kind')}:{obj.get('target_id')}"
            latest[key] = obj
        return latest

    def _append_timeline_adjudication(
        *,
        target_kind: str,
        target_id: str,
        verdict: str,
        note: str = "",
        project: str | None = None,
        snapshot_summary: str = "",
    ) -> dict[str, Any]:
        record = {
            "target_kind": target_kind,
            "target_id": target_id,
            "verdict": verdict,
            "note": note.strip(),
            "project": project,
            "snapshot_summary": snapshot_summary[:280],
            "recorded_at_ms": now_ms(),
        }
        try:
            append_adjudication_record_safe(root, record)
        except OSError:
            raise HTTPException(
                status_code=400, detail="Unable to persist adjudication record"
            ) from None
        return {
            **record,
            "verdict_label": _VERDICT_LABELS.get(verdict, verdict),
        }

    def _format_feedback_record(rec: dict[str, Any] | None) -> dict[str, Any] | None:
        if not rec:
            return None
        v = str(rec.get("verdict") or "")
        return {
            "verdict": v,
            "verdict_label": _VERDICT_LABELS.get(v, v),
            "note": str(rec.get("note") or ""),
            "recorded_at_ms": int(rec.get("recorded_at_ms") or 0),
        }

    def _safe_sync_markdown(project: str | None = None) -> None:
        try:
            if project and project != "unassigned":
                store.sync_markdown_for_project(project)
            store.sync_markdown_memory_layer()
        except Exception:
            pass

    def _parse_tags_json(raw: Any) -> list[str]:
        if not raw:
            return []
        try:
            parsed = json.loads(str(raw))
            if isinstance(parsed, list):
                return [str(t).strip() for t in parsed if str(t).strip()]
        except Exception:
            pass
        return []

    def _group_evidence_sources(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        grouped: dict[str, dict[str, Any]] = {}
        for r in rows:
            src = str(r["source"] or "unknown")
            entry = grouped.get(src)
            if entry is None:
                entry = {
                    "source": src,
                    "label": _label_for_source(src),
                    "count": 0,
                    "connectors": [],
                    "samples": [],
                }
                grouped[src] = entry
            entry["count"] += 1
            conn_name = str(r["connector"] or "")
            if conn_name and conn_name not in entry["connectors"]:
                entry["connectors"].append(conn_name)
            if len(entry["samples"]) < 3:
                title = str(r["title"] or "").strip()
                snippet = str(r["body_text"] or "").strip().replace("\n", " ")[:120]
                entry["samples"].append(
                    {
                        "id": str(r["id"]),
                        "title": title or snippet[:48] or _SOURCE_LABELS.get(src, src),
                        "snippet": snippet,
                        "actor": str(r["actor"] or ""),
                        "t_start": int(r["t_start"] or 0),
                        "privacy_tier": str(r["privacy_tier"] or "local_only"),
                    }
                )
        return sorted(grouped.values(), key=lambda x: x["count"], reverse=True)

    def _scope_payload(
        *,
        scope_raw: str | None,
        project: str | None,
        privacy_tier: str,
        status: str,
        valid_at: int | None = None,
        invalid_at: int | None = None,
        expires_at: int | None = None,
        trust_level: str | None = None,
        curated_by: str | None = None,
    ) -> dict[str, Any]:
        proj = (project or "").strip() or None
        if proj == "unassigned":
            proj = None
        sr = (scope_raw or "").strip().lower()
        now = now_ms()
        expiry_label = ""
        if expires_at:
            rem_days = (int(expires_at) - now) / (86400 * 1000)
            if rem_days <= 0:
                expiry_label = "已到期"
            elif rem_days < 1:
                expiry_label = "24h 内到期"
            else:
                expiry_label = f"剩 {int(rem_days + 0.99)} 天"
        if sr == "ephemeral" or expires_at:
            scope_type = "ephemeral"
            base = f"短期 · {proj}" if proj else "短期生效"
            scope_label = f"{base}（{expiry_label}）" if expiry_label else base
        elif sr == "global":
            scope_type = "global"
            scope_label = f"全局生效（{proj}）" if proj else "全局生效"
        elif proj:
            scope_type = "project"
            scope_label = f"项目 · {proj}"
        else:
            scope_type = "workspace"
            scope_label = "全工作区"
        tl = (trust_level or "curated_verified").strip()
        return {
            "scope_type": scope_type,
            "scope_label": scope_label,
            "project": proj,
            "privacy_tier": privacy_tier,
            "privacy_label": _PRIVACY_LABELS.get(privacy_tier, privacy_tier),
            "status": status,
            "status_label": _STATUS_LABELS.get(status, status),
            "valid_at": valid_at,
            "invalid_at": invalid_at,
            "expires_at": expires_at,
            "expiry_label": expiry_label,
            "trust_level": tl,
            "trust_label": _TRUST_LABELS.get(tl, tl),
            "curated_by": curated_by or "",
        }

    @router.get("/api/timeline/memory")
    def memory_timeline(
        range: str = "today",
        kind: str = "all",
        project: str | None = None,
        include_dismissed: bool = False,
        limit: int = 80,
    ) -> dict[str, Any]:
        db_path = root / "hub.sqlite3"
        is_artifacts_library = kind == "artifacts"
        capped = max(1, min(limit, 500 if is_artifacts_library else 160))
        now = now_ms()
        local_tz = datetime.now().astimezone().tzinfo
        now_local = datetime.fromtimestamp(now / 1000.0, tz=local_tz)
        today_start_dt = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
        today_start_ms = int(today_start_dt.timestamp() * 1000)
        today_day_key = today_start_dt.strftime("%Y-%m-%d")

        def _day_key(ms_val: int) -> str:
            if not ms_val or ms_val <= 0:
                return ""
            return datetime.fromtimestamp(ms_val / 1000.0, tz=local_tz).strftime("%Y-%m-%d")

        if range == "today":
            since_ms = today_start_ms
        elif range == "7d":
            since_ms = int((today_start_dt - timedelta(days=6)).timestamp() * 1000)
        else:
            since_ms = 0

        if not db_path.is_file():
            return {"range": range, "kind": kind, "items": [], "summary": {}}

        adjs = _load_timeline_adjudications()
        specific_mem_kinds = {
            "preference",
            "fact",
            "commitment",
            "workflow",
            "procedure",
            "person",
            "episode_note",
            "manual",
        }
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        items: list[dict[str, Any]] = []
        dismissed_count = 0
        try:
            proj_filter = (project or "").strip() or None
            md_active = is_markdown_memory_active(root)
            md_store: MarkdownMemoryStore | None = None
            md_all_cards: list[Any] = []
            today_iso = now_local.date().isoformat()
            if md_active:
                try:
                    md_store, md_all_cards = _get_md_all_cards_cached(root)
                except (ValueError, OSError):
                    md_active = False
                    md_store = None
                    md_all_cards = []

            # Summary counters across all Memory artifacts
            ep_curated = int(conn.execute("SELECT COUNT(*) FROM episodes WHERE status = 'curated'").fetchone()[0])
            ep_pending = int(
                conn.execute("SELECT COUNT(*) FROM episodes WHERE status = 'pending_curation'").fetchone()[0]
            )
            ep_noise_triaged = int(
                conn.execute("SELECT COUNT(*) FROM episodes WHERE status = 'skipped_low_signal'").fetchone()[0]
            )
            ep_today = int(
                conn.execute(
                    "SELECT COUNT(*) FROM episodes WHERE status = 'pending_curation' AND COALESCE(t_end, created_at) >= ?",
                    (today_start_ms,),
                ).fetchone()[0]
            )
            kind_counts: dict[str, int] = {
                "decision": 0,
                "preference": 0,
                "fact": 0,
                "commitment": 0,
                "workflow": 0,
                "procedure": 0,
                "person": 0,
                "episode_note": 0,
                "manual": 0,
                "episode_curated": ep_curated,
                "episode_pending": ep_today if range == "today" else ep_pending,
            }
            if md_active and md_store is not None:
                md_active_cards = _filter_active_md_cards(md_all_cards, today_iso=today_iso)
                dec_active = sum(1 for c in md_active_cards if c.kind == "decision")
                mem_active = sum(1 for c in md_active_cards if c.kind != "decision")
                kind_counts["decision"] = dec_active
                for c in md_active_cards:
                    if c.kind != "decision":
                        kind_counts[c.kind] = kind_counts.get(c.kind, 0) + 1
                ep_proj_rows = conn.execute(
                    "SELECT DISTINCT project FROM episodes WHERE project IS NOT NULL AND project != '' AND project != 'unassigned' ORDER BY project ASC LIMIT 30"
                ).fetchall()
                proj_set = {str(r[0]) for r in ep_proj_rows if r[0]}
                for c in md_active_cards:
                    if c.project and c.project != "unassigned":
                        proj_set.add(c.project)
                available_projects = sorted(proj_set)[:30]
            else:
                dec_active = int(conn.execute("SELECT COUNT(*) FROM decisions WHERE status = 'active'").fetchone()[0])
                mem_active = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM memories WHERE deleted = 0 AND (expires_at IS NULL OR expires_at > ?)",
                        (now,),
                    ).fetchone()[0]
                )
                kind_counts["decision"] = dec_active
                for row in conn.execute(
                    "SELECT kind, COUNT(*) AS c FROM memories WHERE deleted = 0 GROUP BY kind"
                ).fetchall():
                    mk_key = str(row["kind"] or "fact")
                    kind_counts[mk_key] = int(row["c"] or 0)

                proj_rows = conn.execute(
                    """SELECT DISTINCT project FROM (
                           SELECT project FROM decisions WHERE project IS NOT NULL AND project != '' AND project != 'unassigned'
                           UNION
                           SELECT project FROM memories WHERE project IS NOT NULL AND project != '' AND project != 'unassigned'
                           UNION
                           SELECT project FROM episodes WHERE project IS NOT NULL AND project != '' AND project != 'unassigned'
                       ) ORDER BY project ASC LIMIT 30"""
                ).fetchall()
                available_projects = [str(r[0]) for r in proj_rows if r[0]]

            def _batch_fetch_evidence(
                link_table: str,
                owner_col: str,
                owner_ids: list[str],
                *,
                per_owner_limit: int,
                with_total: bool = False,
                cross_join: bool = False,
            ) -> tuple[dict[str, list[sqlite3.Row]], dict[str, int]]:
                ev_map: dict[str, list[sqlite3.Row]] = {}
                total_map: dict[str, int] = {}
                if not owner_ids:
                    return ev_map, total_map
                if link_table == "episode_events" and owner_col == "episode_id":
                    # Avoid `ROW_NUMBER() OVER (PARTITION BY episode_id ...)` materializing thousands of
                    # linked rows per episode: seek `idx_raw_episode_time` directly (`LIMIT ?`) + covering
                    # `COUNT(*)` on `episode_events`, falling back per-episode only if cross-episode/orphan
                    # links cause a shortfall.
                    for eid in dict.fromkeys(owner_ids):
                        cnt_row = conn.execute(
                            "SELECT COUNT(*) FROM episode_events WHERE episode_id = ?",
                            (eid,),
                        ).fetchone()
                        cnt = int(cnt_row[0] or 0) if cnt_row is not None else 0
                        if cnt <= 0:
                            continue
                        ep_rows = conn.execute(
                            """SELECT id, source, connector, title,
                                      substr(body_text, 1, 240) AS body_text,
                                      actor, t_start, privacy_tier
                               FROM raw_events
                               WHERE episode_id = ? AND deleted = 0
                               ORDER BY t_start DESC
                               LIMIT ?""",
                            (eid, per_owner_limit),
                        ).fetchall()
                        expected = min(cnt, per_owner_limit)
                        if len(ep_rows) < expected and (cnt <= 200 or len(ep_rows) == 0):
                            ep_rows = conn.execute(
                                """SELECT r.id, r.source, r.connector, r.title,
                                          substr(r.body_text, 1, 240) AS body_text,
                                          r.actor, r.t_start, r.privacy_tier
                                   FROM episode_events lnk
                                   CROSS JOIN raw_events r ON r.id = lnk.raw_id
                                   WHERE lnk.episode_id = ? AND r.deleted = 0
                                   ORDER BY r.t_start DESC
                                   LIMIT ?""",
                                (eid, per_owner_limit),
                            ).fetchall()
                            if with_total:
                                exact_cnt_row = conn.execute(
                                    """SELECT COUNT(*)
                                       FROM episode_events lnk
                                       CROSS JOIN raw_events r ON r.id = lnk.raw_id
                                       WHERE lnk.episode_id = ? AND r.deleted = 0""",
                                    (eid,),
                                ).fetchone()
                                cnt = int(exact_cnt_row[0] or 0) if exact_cnt_row is not None else 0
                        if ep_rows:
                            ev_map[eid] = ep_rows
                            if with_total:
                                total_map[eid] = cnt
                    return ev_map, total_map
                join_kw = "CROSS JOIN" if cross_join else "JOIN"
                total_expr = (
                    f", COUNT(*) OVER (PARTITION BY lnk.{owner_col}) AS total_ev"
                    if with_total
                    else ""
                )
                idx = 0
                while idx < len(owner_ids):
                    chunk = owner_ids[idx : idx + 400]
                    idx += 400
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"""WITH ranked AS (
                              SELECT lnk.{owner_col} AS owner_id,
                                     r.id, r.source, r.connector, r.title,
                                     substr(r.body_text, 1, 240) AS body_text,
                                     r.actor, r.t_start, r.privacy_tier,
                                     ROW_NUMBER() OVER (PARTITION BY lnk.{owner_col} ORDER BY r.t_start DESC) AS rn
                                     {total_expr}
                              FROM {link_table} lnk
                              {join_kw} raw_events r ON r.id = lnk.raw_id
                              WHERE lnk.{owner_col} IN ({ph}) AND r.deleted = 0
                            )
                            SELECT * FROM ranked WHERE rn <= ?
                            ORDER BY owner_id, rn""",
                        [*chunk, per_owner_limit],
                    ).fetchall()
                    for row in rows:
                        oid = str(row["owner_id"])
                        ev_map.setdefault(oid, []).append(row)
                        if with_total and oid not in total_map:
                            total_map[oid] = int(row["total_ev"] or 0)
                return ev_map, total_map

            # 1 & 2. Decisions and Typed Memories (Markdown-First when active, else legacy SQLite)
            want_decisions = kind in {"all", "artifacts", "decision"}
            want_memories = kind in {"all", "artifacts", "memory"} or kind in specific_mem_kinds
            if md_active and md_store is not None:
                proj_norm_filter = (
                    (store.project_resolver.resolve_scope(proj_filter) or proj_filter).casefold()
                    if proj_filter
                    else None
                )
                md_ev_ids = sorted({eid for c in md_all_cards for eid in c.evidence_ids})
                raw_ev_by_id: dict[str, sqlite3.Row] = {}
                if md_ev_ids:
                    idx = 0
                    while idx < len(md_ev_ids):
                        chunk = md_ev_ids[idx : idx + 400]
                        idx += 400
                        ph = ",".join("?" for _ in chunk)
                        for r in conn.execute(
                            f"""SELECT id, source, connector, title,
                                       substr(body_text, 1, 240) AS body_text,
                                       actor, t_start, privacy_tier
                                FROM raw_events
                                WHERE deleted = 0 AND id IN ({ph})""",
                            chunk,
                        ).fetchall():
                            raw_ev_by_id[str(r["id"])] = r

                for c in md_all_cards:
                    is_dec = c.kind == "decision"
                    if is_dec and not want_decisions:
                        continue
                    if not is_dec:
                        if not want_memories:
                            continue
                        if kind in specific_mem_kinds and c.kind != kind:
                            continue
                    c_proj_norm = (
                        (store.project_resolver.resolve_scope(c.project) or c.project).casefold()
                        if c.project
                        else None
                    )
                    if proj_norm_filter:
                        if is_dec and c_proj_norm != proj_norm_filter:
                            continue
                        if not is_dec and c_proj_norm is not None and c_proj_norm != proj_norm_filter:
                            continue
                    art_type = "decision" if is_dec else "memory"
                    fb = _format_feedback_record(adjs.get(f"{art_type}:{c.id}"))
                    is_archived = c.rel_path.startswith(f"{ARCHIVE_DIR}/") or c.status in {
                        "archived",
                        "retracted",
                        "superseded",
                    }
                    is_expired = bool(c.expires_at and c.expires_at[:10] < today_iso)
                    is_dismissed = (
                        is_archived
                        or is_expired
                        or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
                    )
                    if is_dismissed:
                        dismissed_count += 1
                        if not include_dismissed:
                            continue
                    ts = md_card_timestamp_ms(c, md_store.root)
                    ev_rows = [raw_ev_by_id[eid] for eid in c.evidence_ids[:20] if eid in raw_ev_by_id]
                    srcs = _group_evidence_sources(ev_rows)
                    in_window = since_ms == 0 or ts >= since_ms
                    mk = "decision" if is_dec else str(c.kind or "fact")
                    meta = _MEM_KIND_META.get(mk, {"label": mk, "tone": "slate"})
                    item_dict: dict[str, Any] = {
                        "id": c.id,
                        "rel_path": c.rel_path,
                        "artifact_type": art_type,
                        "memory_kind": mk,
                        "bucket": "period_distilled" if in_window else "evergreen",
                        "day_key": _day_key(ts),
                        "kind_label": meta["label"],
                        "kind_tone": meta["tone"],
                        "title": c.title or ("决策记录" if is_dec else "记忆条目"),
                        "body": c.body or c.summary,
                        "tags": list(c.tags),
                        "needs_review": c.status == "needs_review",
                        "dismissed": is_dismissed,
                        "dismiss_reason": (
                            fb["verdict_label"]
                            if fb and fb["verdict"] in _DISMISS_VERDICTS
                            else (
                                "已到期"
                                if is_expired
                                else (
                                    "已撤回"
                                    if c.status == "retracted"
                                    else ("已被新决策替代" if c.status == "superseded" else ("已归档" if is_archived else ""))
                                )
                            )
                        ),
                        "feedback": fb,
                        "t_ms": ts,
                        "t_end_ms": ts,
                        "sources": srcs,
                        "evidence_count": len(ev_rows),
                        "evidence_ids": [str(r["id"]) for r in ev_rows],
                        "effective_scope": _scope_payload(
                            scope_raw="project" if c.project else "global",
                            project=c.project,
                            privacy_tier=c.privacy_tier or "shareable",
                            status=c.status,
                            trust_level="user_direct" if c.author == "owner" else "curated_verified",
                            curated_by=c.author,
                        ),
                    }
                    if is_dec:
                        item_dict["authority"] = "user_confirmed" if c.author == "owner" else "observed"
                        item_dict["superseded_by"] = c.superseded_by
                        item_dict["confidence"] = 1.0
                    items.append(item_dict)
            elif want_decisions:
                dec_sql = "SELECT * FROM decisions WHERE 1=1"
                dec_params: list[Any] = []
                if proj_filter:
                    dec_sql += " AND project = ?"
                    dec_params.append(proj_filter)
                dec_limit = 300 if is_artifacts_library else 60
                dec_sql += f" ORDER BY COALESCE(updated_at, created_at, valid_at, 0) DESC LIMIT {dec_limit}"
                kept_decs: list[tuple[sqlite3.Row, str, dict[str, Any] | None, bool, int]] = []
                for d in conn.execute(dec_sql, dec_params).fetchall():
                    st = str(d["status"] or "active")
                    fb = _format_feedback_record(adjs.get(f"decision:{d['id']}"))
                    is_dismissed = st in {"retracted", "superseded"} or bool(
                        fb and fb["verdict"] in _DISMISS_VERDICTS
                    )
                    if is_dismissed:
                        dismissed_count += 1
                        if not include_dismissed:
                            continue
                    ts = int(d["updated_at"] or d["created_at"] or d["valid_at"] or 0)
                    if range == "7d" and st != "active" and not is_dismissed and ts < since_ms:
                        continue
                    kept_decs.append((d, st, fb, is_dismissed, ts))

                dec_ev_map, _ = _batch_fetch_evidence(
                    "decision_evidence",
                    "decision_id",
                    [str(d["id"]) for d, *_ in kept_decs],
                    per_owner_limit=20,
                )
                for d, st, fb, is_dismissed, ts in kept_decs:
                    ev_rows = dec_ev_map.get(str(d["id"]), [])
                    srcs = _group_evidence_sources(ev_rows)
                    dec_in_window = since_ms == 0 or ts >= since_ms
                    items.append(
                        {
                            "id": str(d["id"]),
                            "artifact_type": "decision",
                            "memory_kind": "decision",
                            "bucket": "period_distilled" if dec_in_window else "evergreen",
                            "day_key": _day_key(ts),
                            "kind_label": _MEM_KIND_META["decision"]["label"],
                            "kind_tone": _MEM_KIND_META["decision"]["tone"],
                            "title": str(d["topic"] or "决策记录"),
                            "body": str(d["statement"] or ""),
                            "tags": [],
                            "authority": str(d["authority"] or "observed"),
                            "superseded_by": d["superseded_by"],
                            "needs_review": False,
                            "dismissed": is_dismissed,
                            "dismiss_reason": (
                                fb["verdict_label"]
                                if fb and fb["verdict"] in _DISMISS_VERDICTS
                                else (
                                    "已撤回"
                                    if st == "retracted"
                                    else ("已被新决策替代" if st == "superseded" else "")
                                )
                            ),
                            "feedback": fb,
                            "t_ms": ts,
                            "t_end_ms": ts,
                            "sources": srcs,
                            "evidence_count": len(ev_rows),
                            "evidence_ids": [str(r["id"]) for r in ev_rows],
                            "confidence": float(d["confidence"] or 0.0),
                            "effective_scope": _scope_payload(
                                scope_raw="project" if d["project"] else "global",
                                project=d["project"],
                                privacy_tier=str(d["privacy_tier"] or "shareable"),
                                status=st,
                                valid_at=d["valid_at"],
                                invalid_at=d["invalid_at"],
                                trust_level=d["trust_level"],
                                curated_by=d["curated_by"],
                            ),
                        }
                    )

            # 2. Typed Memories (preference, fact, commitment, workflow, person, episode_note, manual)
            if not md_active and want_memories:
                # Pending and dismissed proposals have their own review flow. Filter
                # before LIMIT so a large review queue cannot hide confirmed memories.
                mem_sql = f"SELECT * FROM memories WHERE NOT {PROPOSAL_SQL}"
                mem_params: list[Any] = []
                if kind in specific_mem_kinds:
                    mem_sql += " AND kind = ?"
                    mem_params.append(kind)
                if proj_filter:
                    mem_sql += " AND (project = ? OR scope = 'global')"
                    mem_params.append(proj_filter)
                mem_limit = 500 if is_artifacts_library else 80
                mem_sql += f" ORDER BY COALESCE(updated_at, created_at, 0) DESC LIMIT {mem_limit}"
                kept_mems: list[tuple[sqlite3.Row, dict[str, Any] | None, bool, bool, bool, int]] = []
                for m in conn.execute(mem_sql, mem_params).fetchall():
                    fb = _format_feedback_record(adjs.get(f"memory:{m['id']}"))
                    is_deleted = bool(m["deleted"])
                    is_expired = bool(m["expires_at"] and int(m["expires_at"]) <= now)
                    is_dismissed = is_deleted or is_expired or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
                    if is_dismissed:
                        dismissed_count += 1
                        if not include_dismissed:
                            continue
                    ts = int(m["updated_at"] or m["created_at"] or 0)
                    kept_mems.append((m, fb, is_deleted, is_expired, is_dismissed, ts))

                mem_ev_map, _ = _batch_fetch_evidence(
                    "memory_evidence",
                    "memory_id",
                    [str(m["id"]) for m, *_ in kept_mems],
                    per_owner_limit=20,
                )
                for m, fb, is_deleted, is_expired, is_dismissed, ts in kept_mems:
                    ev_rows = mem_ev_map.get(str(m["id"]), [])
                    srcs = _group_evidence_sources(ev_rows)
                    mk = str(m["kind"] or "fact")
                    meta = _MEM_KIND_META.get(mk, {"label": mk, "tone": "slate"})
                    mem_in_window = since_ms == 0 or ts >= since_ms
                    items.append(
                        {
                            "id": str(m["id"]),
                            "artifact_type": "memory",
                            "memory_kind": mk,
                            "bucket": "period_distilled" if mem_in_window else "evergreen",
                            "day_key": _day_key(ts),
                            "kind_label": meta["label"],
                            "kind_tone": meta["tone"],
                            "title": str(m["title"] or "记忆条目"),
                            "body": str(m["body"] or ""),
                            "tags": _parse_tags_json(m["tags_json"]),
                            "needs_review": bool(m["needs_review"]),
                            "dismissed": is_dismissed,
                            "dismiss_reason": (
                                fb["verdict_label"]
                                if fb and fb["verdict"] in _DISMISS_VERDICTS
                                else ("已到期" if is_expired else ("已移除" if is_deleted else ""))
                            ),
                            "feedback": fb,
                            "t_ms": ts,
                            "t_end_ms": ts,
                            "sources": srcs,
                            "evidence_count": len(ev_rows),
                            "evidence_ids": [str(r["id"]) for r in ev_rows],
                            "origin": str(m["origin"] or ""),
                            "effective_scope": _scope_payload(
                                scope_raw=m["scope"],
                                project=m["project"],
                                privacy_tier=str(m["privacy_tier"] or "shareable"),
                                status="deleted" if is_deleted else "active",
                                expires_at=m["expires_at"],
                                trust_level=m["trust_level"],
                                curated_by=m["curated_by"],
                            ),
                        }
                    )

            # 3. Episodes (curated + chronological semantic activity episodes)
            want_episodes = kind in {"all", "episode", "pending"}
            if want_episodes:
                ep_params: list[Any] = []
                if since_ms > 0 and kind != "pending" and not proj_filter:
                    # Split `OR` predicate into indexed UNION branches (`idx_episodes_status` + `idx_episodes_time`)
                    # so `range=today` / `range=7d` avoid full `SCAN episodes`.
                    status_clause = "" if include_dismissed else " AND status != 'skipped_low_signal'"
                    ep_sql = (
                        "SELECT * FROM ("
                        "  SELECT * FROM episodes"
                        "  WHERE status = 'curated' AND primary_source != 'notes.manual'"
                        "    AND (COALESCE(t_end, created_at) >= ? OR COALESCE(updated_at, t_end, created_at) >= ?)"
                        "  UNION"
                        f"  SELECT * FROM episodes WHERE t_end >= ? AND primary_source != 'notes.manual'{status_clause}"
                        "  UNION"
                        f"  SELECT * FROM episodes WHERE t_end IS NULL AND created_at >= ? AND primary_source != 'notes.manual'{status_clause}"
                        ") ORDER BY CASE WHEN status='curated' THEN 0 ELSE 1 END, COALESCE(t_end, t_start, 0) DESC LIMIT ?"
                    )
                    ep_params = [since_ms, since_ms, since_ms, since_ms, capped]
                else:
                    ep_sql = "SELECT * FROM episodes WHERE primary_source != 'notes.manual'"
                    if not include_dismissed:
                        ep_sql += " AND status != 'skipped_low_signal'"
                    if kind == "pending":
                        ep_sql += " AND status = 'pending_curation'"
                    if since_ms > 0:
                        if kind == "pending":
                            ep_sql += " AND COALESCE(t_end, created_at) >= ?"
                            ep_params.append(since_ms)
                        else:
                            ep_sql += " AND (COALESCE(t_end, created_at) >= ? OR (status = 'curated' AND COALESCE(updated_at, t_end, created_at) >= ?))"
                            ep_params.extend([since_ms, since_ms])
                    if proj_filter:
                        ep_sql += " AND project = ?"
                        ep_params.append(proj_filter)
                    ep_sql += " ORDER BY CASE WHEN status='curated' THEN 0 ELSE 1 END, COALESCE(t_end, t_start, 0) DESC LIMIT ?"
                    ep_params.append(capped)
                kept_eps: list[tuple[sqlite3.Row, str, dict[str, Any] | None, bool]] = []
                for ep in conn.execute(ep_sql, ep_params).fetchall():
                    st_raw = str(ep["status"] or "pending_curation")
                    fb = _format_feedback_record(adjs.get(f"episode:{ep['id']}"))
                    is_noise = st_raw == "skipped_low_signal"
                    is_dismissed = is_noise or bool(fb and fb["verdict"] in _DISMISS_VERDICTS)
                    if is_dismissed:
                        dismissed_count += 1
                        if not include_dismissed:
                            continue
                    kept_eps.append((ep, st_raw, fb, is_dismissed))

                ep_ev_map, ep_total_map = _batch_fetch_evidence(
                    "episode_events",
                    "episode_id",
                    [str(ep["id"]) for ep, *_ in kept_eps],
                    per_owner_limit=30,
                    with_total=True,
                    cross_join=True,
                )
                for ep, st_raw, fb, is_dismissed in kept_eps:
                    ep_id = str(ep["id"])
                    ev_rows = ep_ev_map.get(ep_id, [])
                    if not ev_rows:
                        continue
                    srcs = _group_evidence_sources(ev_rows)
                    total_ev = ep_total_map.get(ep_id, len(ev_rows))
                    st = st_raw
                    ep_title = str(ep["title"] or "").strip()
                    ep_body = str(ep["overview"] or ep["summary"] or "").strip()
                    if not ep_body and srcs and srcs[0]["samples"]:
                        ep_body = srcs[0]["samples"][0]["snippet"]
                    ep_end_ms = int(ep["t_end"] or ep["t_start"] or ep["created_at"] or 0)
                    ep_curated_ms = int(ep["updated_at"] or ep_end_ms)
                    if st == "curated":
                        ep_bucket = "period_distilled" if (since_ms == 0 or ep_curated_ms >= since_ms) else "evergreen"
                        ep_day_key = _day_key(ep_curated_ms)
                    elif st == "skipped_low_signal":
                        ep_bucket = "pending_noise"
                        ep_day_key = _day_key(ep_end_ms)
                    else:
                        ep_bucket = "pending_signal"
                        ep_day_key = _day_key(ep_end_ms)
                    items.append(
                        {
                            "id": ep_id,
                            "artifact_type": "episode",
                            "memory_kind": "episode",
                            "bucket": ep_bucket,
                            "day_key": ep_day_key,
                            "kind_label": "已沉淀情景" if st == "curated" else ("低信号噪音" if st == "skipped_low_signal" else "待沉淀片段"),
                            "kind_tone": "emerald" if st == "curated" else "draft",
                            "title": ep_title or f"{_SOURCE_LABELS.get(str(ep['primary_source'] or ''), '多通道')} 活动片段",
                            "body": ep_body,
                            "tags": [],
                            "needs_review": False,
                            "dismissed": is_dismissed,
                            "dismiss_reason": (
                                fb["verdict_label"]
                                if is_dismissed and fb
                                else ("自动收纳低信号噪音" if st == "skipped_low_signal" else "")
                            ),
                            "feedback": fb,
                            "t_ms": int(ep["t_start"] or ep["created_at"] or 0),
                            "t_end_ms": ep_end_ms,
                            "sources": srcs,
                            "evidence_count": total_ev,
                            "evidence_ids": [str(r["id"]) for r in ev_rows[:24]],
                            "effective_scope": _scope_payload(
                                scope_raw="project" if ep["project"] else "workspace",
                                project=ep["project"],
                                privacy_tier=str(ep["privacy_tier"] or "local_only"),
                                status="skipped" if is_dismissed else st,
                                valid_at=ep["t_start"],
                                curated_by=ep["curated_by"],
                            ),
                        }
                    )
        finally:
            conn.close()

        # Summarize feedback across human_adjudications.jsonl
        accurate_cnt = sum(1 for r in adjs.values() if r.get("verdict") == "accurate")
        issue_cnt = sum(1 for r in adjs.values() if r.get("verdict") in _ISSUE_VERDICTS)
        skipped_cnt = sum(1 for r in adjs.values() if r.get("verdict") == "safe_to_skip")
        rated_total = accurate_cnt + issue_cnt
        accuracy_rate = round(accurate_cnt / rated_total, 4) if rated_total else None

        # Prioritize distilled durable artifacts ahead of pending raw episodes so memories/decisions are never crowded out
        items.sort(
            key=lambda x: (
                0
                if x.get("bucket") == "period_distilled"
                else (1 if x.get("bucket") == "pending_signal" else 2),
                -int(x.get("t_end_ms") or x.get("t_ms") or 0),
            )
        )
        items = items[:capped]
        period_distilled_cnt = sum(1 for x in items if not x.get("dismissed") and x.get("bucket") == "period_distilled")
        evergreen_cnt = sum(1 for x in items if not x.get("dismissed") and x.get("bucket") == "evergreen")
        pending_signal_cnt = sum(1 for x in items if not x.get("dismissed") and x.get("bucket") == "pending_signal")
        return {
            "range": range,
            "kind": kind,
            "project": project,
            "include_dismissed": include_dismissed,
            "memory_kinds": [
                {"key": k, **v} for k, v in _MEM_KIND_META.items()
            ],
            "summary": {
                "decisions_active": dec_active,
                "memories_active": mem_active,
                "episodes_curated": ep_curated,
                "episodes_pending": ep_pending,
                "episodes_today": ep_today,
                "episodes_noise_triaged": ep_noise_triaged,
                "period_distilled_count": period_distilled_cnt,
                "evergreen_count": evergreen_cnt,
                "pending_signal_count": pending_signal_cnt,
                "today_day_key": today_day_key,
                "window_since_ms": since_ms,
                "dismissed_count": dismissed_count,
                "returned": len(items),
                "kind_counts": kind_counts,
                "available_projects": available_projects,
                "feedback": {
                    "total_annotated": len(adjs),
                    "accurate_count": accurate_cnt,
                    "issue_count": issue_cnt,
                    "skipped_count": skipped_cnt,
                    "accuracy_rate": accuracy_rate,
                },
            },
            "items": items,
        }

    def _check_decision_source(row: sqlite3.Row) -> None:
        if row["source_review"]:
            raise HTTPException(409, "原文已变更或删除，请依据新证据重新记录决策。")

    def _check_visibility(
        conn: sqlite3.Connection, tier: str, ids: list[str], *, allow_dialogue_fact: bool = False
    ) -> None:
        if tier != "local_only" and has_private_evidence(
            conn, ids, allow_dialogue_fact=allow_dialogue_fact
        ):
            raise HTTPException(403, "原文仅本机可见、已过期或缺失，不能开启 Agent 读取。")

    @router.post("/api/timeline/memory/feedback")
    def timeline_memory_feedback(payload: TimelineFeedbackIn) -> Any:
        """Record owner feedback on a timeline artifact and immediately apply closed-loop Hub updates."""
        now = now_ms()
        proj: str | None = None
        snapshot = ""
        action_applied = "logged"

        with store._tx(True) as conn:
            if payload.artifact_type == "decision":
                row = conn.execute("SELECT * FROM decisions WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Decision not found")
                proj = row["project"]
                snapshot = f"{row['topic']}: {row['statement']}"
                if payload.apply_action:
                    if payload.verdict == "accurate":
                        restored = restore_version(store, conn, row, now, action="verify")
                        if isinstance(restored, JSONResponse):
                            return restored
                        action_applied = "verified"
                    elif payload.verdict in {"stale", "noise"}:
                        action_applied = "retract_pending"
            elif payload.artifact_type == "memory":
                row = conn.execute("SELECT * FROM memories WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Memory not found")
                if store.is_memory_proposal(row):
                    raise HTTPException(status_code=409, detail="请先在记忆库中核对记忆和最新原文。")
                proj = row["project"]
                snapshot = f"{row['title']}: {row['body']}"
                tags = _parse_tags_json(row["tags_json"])
                if payload.apply_action:
                    if payload.verdict == "accurate":
                        conn.execute(
                            """UPDATE memories
                               SET trust_level='user_direct', needs_review=0, deleted=0,
                                   revision=revision+1, updated_at=?
                               WHERE id=?""",
                            (now, payload.target_id),
                        )
                        conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (payload.target_id,))
                        conn.execute(
                            "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                            (
                                payload.target_id,
                                index_tokens(f"{row['title']}\n{row['body']}\n{row['project'] or ''}\n{' '.join(tags)}"),
                            ),
                        )
                        action_applied = "verified"
                    elif payload.verdict == "over_extrapolated":
                        conn.execute(
                            "UPDATE memories SET needs_review=1, revision=revision+1, updated_at=? WHERE id=?",
                            (now, payload.target_id),
                        )
                        conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (payload.target_id,))
                        action_applied = "quarantined_needs_review"
                    elif payload.verdict in {"stale", "noise"}:
                        action_applied = "delete_pending"
            else:
                row = conn.execute("SELECT * FROM episodes WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Episode not found")
                proj = row["project"]
                snapshot = f"{row['title'] or ''}: {row['summary'] or row['overview'] or ''}"
                if payload.apply_action and payload.verdict in _DISMISS_VERDICTS:
                    action_applied = "dismissed_from_timeline"

        if action_applied == "retract_pending":
            store.retract_decision(payload.target_id, reason=payload.note or payload.verdict, author="owner")
            action_applied = "retracted"
        elif action_applied == "delete_pending":
            store.delete_memory(payload.target_id)
            action_applied = "deleted"
        elif action_applied in {"verified", "quarantined_needs_review"}:
            _safe_sync_markdown(proj)

        fb = _append_timeline_adjudication(
            target_kind=payload.artifact_type,
            target_id=payload.target_id,
            verdict=payload.verdict,
            note=payload.note,
            project=proj,
            snapshot_summary=snapshot,
        )
        return {
            "ok": True,
            "artifact_type": payload.artifact_type,
            "target_id": payload.target_id,
            "action_applied": action_applied,
            "feedback": fb,
        }

    @router.post("/api/timeline/memory/annotate")
    def timeline_memory_annotate(payload: TimelineAnnotateIn) -> dict[str, Any]:
        """Inline edit & re-tag a Memory or Decision directly from the Today timeline."""
        now = now_ms()
        result_id = payload.target_id
        superseded_from: str | None = None
        proj_to_sync: str | None = None
        snapshot = ""
        new_revision: int | None = None

        if payload.append_note and not (payload.note and payload.note.strip()):
            raise HTTPException(status_code=400, detail="批注内容不能为空")

        if payload.artifact_type == "memory":
            with store._tx(True) as conn:
                row = conn.execute("SELECT * FROM memories WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Memory not found")
                if store.is_memory_proposal(row):
                    raise HTTPException(status_code=409, detail="请先在记忆库中核对记忆和最新原文。")
                current_rev = int(row["revision"] or 1)
                if payload.expected_revision is not None and current_rev != payload.expected_revision:
                    raise HTTPException(
                        status_code=409,
                        detail="这条记忆刚在别处被更新，已保留你的草稿，请先刷新后再保存。",
                    )
                new_title = (payload.title if payload.title is not None else str(row["title"])).strip() or str(row["title"])
                cur_body = str(row["body"] or "").strip()
                if payload.append_note:
                    clean_note = str(payload.note or "").strip()
                    new_body = f"{cur_body}\n\n[批注] {clean_note}" if cur_body else clean_note
                else:
                    new_body = (payload.body if payload.body is not None else cur_body).strip() or cur_body
                new_kind = payload.kind or str(row["kind"] or "fact")
                new_proj = (
                    (payload.project.strip() or None)
                    if payload.project is not None
                    else (str(row["project"]).strip() if row["project"] else None)
                )
                new_tier = payload.privacy_tier or str(row["privacy_tier"] or "shareable")
                if new_tier != "local_only":
                    ids = [r[0] for r in conn.execute(
                        "SELECT raw_id FROM memory_evidence WHERE memory_id=?", (payload.target_id,)
                    )]
                    _check_visibility(conn, new_tier, ids, allow_dialogue_fact=(new_kind == "fact"))
                new_trust = payload.trust_level or "user_direct"
                new_needs_review = int(payload.needs_review) if payload.needs_review is not None else 0
                if payload.expires_in_days is not None:
                    new_expires = None if payload.expires_in_days == 0 else (now + payload.expires_in_days * 86400 * 1000)
                else:
                    new_expires = row["expires_at"]
                if payload.scope is not None:
                    new_scope = payload.scope
                    if new_scope != "ephemeral" and payload.expires_in_days is None:
                        new_expires = None
                    if new_scope == "global" and payload.project is None:
                        new_proj = None
                else:
                    new_scope = str(row["scope"] or ("ephemeral" if new_expires else ("project" if new_proj else "global")))
                if new_scope == "ephemeral" and not new_expires:
                    new_expires = now + 7 * 86400 * 1000
                new_tags = (
                    list(dict.fromkeys(t.strip().lstrip("#") for t in payload.tags if t.strip()))
                    if payload.tags is not None
                    else _parse_tags_json(row["tags_json"])
                )
                m_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
                prev_kind = str(row["kind"] or "fact")
                extra_sets = ""
                extra_params: list[Any] = []
                if "procedural" in m_cols:
                    if new_kind == "procedure":
                        if "procedural_promoted_at" in m_cols:
                            extra_sets = ", procedural=1, procedural_promoted_at=COALESCE(procedural_promoted_at, ?)"
                            extra_params.append(now)
                        else:
                            extra_sets = ", procedural=1"
                    elif payload.kind is not None and prev_kind == "procedure":
                        if "procedural_promoted_at" in m_cols:
                            extra_sets = ", procedural=0, procedural_promoted_at=NULL"
                        else:
                            extra_sets = ", procedural=0"
                conn.execute(
                    f"""UPDATE memories
                       SET title=?, body=?, kind=?, project=?, scope=?, expires_at=?,
                           privacy_tier=?, trust_level=?, needs_review=?, tags_json=?,
                           curated_by='owner', revision=COALESCE(revision, 1)+1, updated_at=?{extra_sets}
                       WHERE id=?""",
                    (
                        new_title,
                        new_body,
                        new_kind,
                        new_proj,
                        new_scope,
                        new_expires,
                        new_tier,
                        new_trust,
                        new_needs_review,
                        json.dumps(new_tags, ensure_ascii=False),
                        now,
                        *extra_params,
                        payload.target_id,
                    ),
                )
                rev_row = conn.execute("SELECT revision FROM memories WHERE id=?", (payload.target_id,)).fetchone()
                new_revision = int(rev_row["revision"] or 1) if rev_row else (current_rev + 1)
                conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (payload.target_id,))
                if not row["deleted"] and not new_needs_review:
                    conn.execute(
                        "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                        (
                            payload.target_id,
                            index_tokens(f"{new_title}\n{new_body}\n{new_proj or ''}\n{' '.join(new_tags)}"),
                        ),
                    )
                proj_to_sync = new_proj or (str(row["project"]) if row["project"] else None)
                snapshot = f"{new_title}: {new_body}"
            _safe_sync_markdown(proj_to_sync)
        else:
            # Recheck sources and apply any supersession under one writer lock.
            with store.batch_write():
                with store._tx(False) as conn:
                    old = conn.execute("SELECT * FROM decisions WHERE id=?", (payload.target_id,)).fetchone()
                    if old is None:
                        raise HTTPException(status_code=404, detail="Decision not found")
                    _check_decision_source(old)
                    if old["status"] != "active" or old["superseded_by"]:
                        raise HTTPException(409, "决策已撤回或被取代，请刷新后编辑当前版本。")
                    old_rev = int(old["revision"] or 1)
                    if payload.expected_revision is not None and old_rev != payload.expected_revision:
                        raise HTTPException(
                            status_code=409,
                            detail="这条决策刚在别处被更新，已保留你的草稿，请先刷新后再保存。",
                        )
                    ev_ids = [
                        str(r["raw_id"])
                        for r in conn.execute(
                            "SELECT raw_id FROM decision_evidence WHERE decision_id=?",
                            (payload.target_id,),
                        ).fetchall()
                    ]
                    new_tier = payload.privacy_tier or str(old["privacy_tier"] or "shareable")
                    _check_visibility(conn, new_tier, ev_ids)
                old_statement = str(old["statement"] or "")
                if payload.append_note:
                    clean_note = str(payload.note or "").strip()
                    base_stmt = old_statement.strip()
                    new_statement = f"{base_stmt}\n\n[批注] {clean_note}" if base_stmt else clean_note
                else:
                    new_statement = (payload.body if payload.body is not None else old_statement).strip() or old_statement
                if len(new_statement) > 4000:
                    raise HTTPException(
                        status_code=400,
                        detail="决策正文与批注合计超过 4000 字上限，请先精简后再保存。",
                    )
                new_topic = (payload.title if payload.title is not None else str(old["topic"])).strip() or str(old["topic"])
                new_proj = (
                    (payload.project.strip() or "unassigned")
                    if payload.project is not None
                    else str(old["project"] or "unassigned")
                )
                if payload.scope == "global" and payload.project is None:
                    new_proj = "unassigned"
                new_trust = payload.trust_level or "user_direct"

                if new_statement != old_statement and ev_ids:
                    corrected = store.correct_decision(
                        payload.target_id,
                        statement=new_statement,
                        evidence_ids=ev_ids,
                        authority="user_confirmed",
                        author="owner",
                        allow_local_only=True,
                    )
                    result_id = str(corrected["id"])
                    superseded_from = payload.target_id

                with store._tx(True) as conn:
                    conn.execute(
                        """UPDATE decisions
                           SET topic=?, statement=?, project=?, privacy_tier=?, trust_level=?,
                               authority='user_confirmed', curated_by='owner',
                               revision=COALESCE(revision, 1)+1, updated_at=?
                           WHERE id=?""",
                        (new_topic, new_statement, new_proj, new_tier, new_trust, now, result_id),
                    )
                    rev_row = conn.execute("SELECT revision FROM decisions WHERE id=?", (result_id,)).fetchone()
                    new_revision = int(rev_row["revision"] or 1) if rev_row else 1
                    conn.execute("DELETE FROM decisions_fts WHERE decision_id=?", (result_id,))
                    conn.execute(
                        "INSERT INTO decisions_fts(decision_id, tokens) VALUES (?, ?)",
                        (result_id, index_tokens(f"{new_proj}\n{new_topic}\n{new_statement}")),
                    )
            proj_to_sync = new_proj if new_proj != "unassigned" else None
            snapshot = f"{new_topic}: {new_statement}"
            _safe_sync_markdown(proj_to_sync)

        fb = None
        if payload.note is not None and payload.note.strip():
            fb = _append_timeline_adjudication(
                target_kind=payload.artifact_type,
                target_id=result_id,
                verdict="annotated",
                note=payload.note.strip(),
                project=proj_to_sync,
                snapshot_summary=snapshot,
            )

        return {
            "ok": True,
            "artifact_type": payload.artifact_type,
            "id": result_id,
            "revision": new_revision,
            "superseded_from": superseded_from,
            "feedback": fb,
        }

    @router.post("/api/timeline/memory/restore")
    def timeline_memory_restore(payload: TimelineRestoreIn) -> Any:
        """Restore a retracted decision, soft-deleted memory, or skipped episode back into the timeline."""
        now = now_ms()
        proj: str | None = None
        snapshot = ""
        with store._tx(True) as conn:
            if payload.artifact_type == "decision":
                row = conn.execute("SELECT * FROM decisions WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Decision not found")
                restored = restore_version(store, conn, row, now, action="restore")
                if isinstance(restored, JSONResponse):
                    return restored
                proj = row["project"]
                snapshot = f"{row['topic']}: {row['statement']}"
            elif payload.artifact_type == "memory":
                row = conn.execute("SELECT * FROM memories WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Memory not found")
                if store.is_memory_proposal(row):
                    raise HTTPException(status_code=409, detail="请先在记忆库中核对记忆和最新原文。")
                proj = row["project"]
                snapshot = f"{row['title']}: {row['body']}"
                tags = _parse_tags_json(row["tags_json"])
                clear_exp = bool(row["expires_at"] and int(row["expires_at"]) <= now)
                conn.execute(
                    """UPDATE memories
                       SET deleted=0, needs_review=0,
                           expires_at=CASE WHEN ? THEN NULL ELSE expires_at END,
                           scope=CASE WHEN ? AND scope='ephemeral' THEN 'global' ELSE scope END,
                           revision=revision+1, updated_at=?
                       WHERE id=?""",
                    (1 if clear_exp else 0, 1 if clear_exp else 0, now, payload.target_id),
                )
                conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (payload.target_id,))
                conn.execute(
                    "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                    (
                        payload.target_id,
                        index_tokens(f"{row['title']}\n{row['body']}\n{row['project'] or ''}\n{' '.join(tags)}"),
                    ),
                )
            else:
                row = conn.execute("SELECT * FROM episodes WHERE id=?", (payload.target_id,)).fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="Episode not found")
                proj = row["project"]
                snapshot = f"{row['title'] or ''}: {row['summary'] or ''}"

        restored_diff: dict[str, Any] | None = None
        if payload.diff_id and payload.diff_id.strip():
            restored_diff = store.unrevert_dream_diff(
                payload.diff_id.strip(),
                expected_target_id=payload.target_id,
            )

        if payload.artifact_type in {"decision", "memory"}:
            _safe_sync_markdown(proj)

        fb = _append_timeline_adjudication(
            target_kind=payload.artifact_type,
            target_id=payload.target_id,
            verdict="must_capture" if payload.artifact_type == "episode" else "accurate",
            note="已从隐藏列表恢复",
            project=proj,
            snapshot_summary=snapshot,
        )
        out_res: dict[str, Any] = {
            "ok": True,
            "artifact_type": payload.artifact_type,
            "target_id": payload.target_id,
            "feedback": fb,
        }
        if restored_diff is not None:
            out_res["diff"] = restored_diff
        return out_res

    @router.post("/api/timeline/memory/create")
    def timeline_memory_create(payload: TimelineCreateIn) -> dict[str, Any]:
        """Promote an Episode into a typed L2 Memory/Decision, or manually capture a new Memory."""
        now = now_ms()
        title = payload.title.strip()
        body = payload.body.strip()
        if not title or not body:
            raise HTTPException(status_code=400, detail="Title and body are required")

        proj = (payload.project or "").strip() or None
        if proj == "unassigned":
            proj = None
        if payload.scope == "global":
            proj = None
        clean_tags = list(dict.fromkeys(t.strip().lstrip("#") for t in payload.tags if t.strip()))
        expires_at = (
            now + payload.expires_in_days * 86400 * 1000
            if payload.expires_in_days and payload.expires_in_days > 0
            else (now + 7 * 86400 * 1000 if payload.scope == "ephemeral" else None)
        )

        # Gather real evidence IDs from source episode, or ingest an L0 manual provenance event
        ev_ids: list[str] = []
        if payload.source_episode_id:
            with store._tx(False) as conn:
                ev_rows = conn.execute(
                    """SELECT ee.raw_id
                       FROM episode_events ee
                       JOIN raw_events r ON r.id = ee.raw_id
                       WHERE ee.episode_id = ? AND r.deleted = 0
                       ORDER BY r.t_start DESC LIMIT 24""",
                    (payload.source_episode_id,),
                ).fetchall()
                ev_ids = [str(r["raw_id"]) for r in ev_rows]

        if not ev_ids:
            raw_in = RawEventIn(
                source="notes.manual",
                kind="manual_memory_note",
                t_start=now,
                actor="owner",
                project=proj,
                content={"title": title, "text": body, "tags": clean_tags},
                provenance=Provenance(
                    connector="workbench.timeline",
                    source_id=new_ulid("man_"),
                ),
                privacy=Privacy(tier=payload.privacy_tier),
            )
            ingested = store.ingest_event(raw_in)
            ev_obj = ingested.get("event") if isinstance(ingested, dict) else {}
            ev_ids = [str(ev_obj["id"])]

        if payload.target_type == "decision":
            dec_proj = proj or "unassigned"
            batch = CurationBatchIn(
                curator_agent="owner",
                decisions=[
                    DecisionCurationIn(
                        project=dec_proj,
                        topic=title,
                        statement=body,
                        authority="user_confirmed",
                        confidence=1.0,
                        evidence_ids=ev_ids,
                    )
                ],
                notes="Created from timeline",
            )
            committed = store.commit_curation_batch(batch, allow_local_only=True, sync_md=False)
            created_id = str(committed["committed"]["decisions"][0])
            with store._tx(True) as conn:
                conn.execute(
                    """UPDATE decisions
                       SET privacy_tier=?, trust_level='user_direct', curated_by='owner', updated_at=?
                       WHERE id=?""",
                    (payload.privacy_tier, now, created_id),
                )
            artifact_type = "decision"
        else:
            mem = store.save_manual_memory(
                MemoryCurationIn(
                    title=title,
                    body=body,
                    kind=payload.target_type,
                    project=proj,
                    scope=payload.scope,
                    expires_at=expires_at,
                    trust_level="user_direct",
                    tags=clean_tags,
                    evidence_ids=ev_ids,
                ),
                author="owner",
                allow_local_only=True,
                sync_md=False,
            )
            created_id = str(mem["id"])
            with store._tx(True) as conn:
                if payload.target_type == "procedure":
                    conn.execute(
                        """UPDATE memories
                           SET privacy_tier=?, trust_level='user_direct', needs_review=0,
                               procedural=1, procedural_promoted_at=COALESCE(procedural_promoted_at, ?),
                               updated_at=?
                           WHERE id=?""",
                        (payload.privacy_tier, now, now, created_id),
                    )
                else:
                    conn.execute(
                        """UPDATE memories
                           SET privacy_tier=?, trust_level='user_direct', needs_review=0, updated_at=?
                           WHERE id=?""",
                        (payload.privacy_tier, now, created_id),
                    )
            artifact_type = "memory"

        if payload.source_episode_id:
            with store._tx(True) as conn:
                conn.execute(
                    "UPDATE episodes SET status='curated', curated_by='owner', updated_at=? WHERE id=?",
                    (now, payload.source_episode_id),
                )

        md_card = mirror_to_markdown_store(
            store,
            root,
            card_id=created_id,
            title=title,
            body=body,
            kind="decision" if artifact_type == "decision" else payload.target_type,
            project=proj,
            privacy_tier=payload.privacy_tier,
            tags=clean_tags,
            evidence_ids=ev_ids,
            expires_at_ms=expires_at,
            author="owner",
        )
        _safe_sync_markdown(proj)

        fb = _append_timeline_adjudication(
            target_kind=artifact_type,
            target_id=created_id,
            verdict="accurate",
            note=payload.note.strip() or ("由今日情景片段沉淀" if payload.source_episode_id else "手动录入"),
            project=proj,
            snapshot_summary=f"{title}: {body}",
        )
        res_payload: dict[str, Any] = {
            "ok": True,
            "artifact_type": artifact_type,
            "id": created_id,
            "memory_kind": payload.target_type,
            "source_episode_id": payload.source_episode_id,
            "feedback": fb,
        }
        if md_card is not None:
            res_payload["md_card_id"] = md_card["id"]
            res_payload["md_rel_path"] = md_card["rel_path"]
        return res_payload

    @router.get("/api/command/search")
    def command_palette_search(q: str = "", limit: int = 20) -> dict[str, Any]:
        """Fast unified owner search for the ⌘K command palette across Memory, Decisions, IM sessions & Raw events."""
        query = q.strip()
        capped = max(1, min(limit, 40))
        db_path = root / "hub.sqlite3"
        md_active = is_markdown_memory_active(root)
        if not db_path.is_file() and not md_active:
            return {"query": query, "items": []}

        out: list[dict[str, Any]] = []
        if md_active:
            with contextlib.suppress(ValueError, OSError):
                ms = MarkdownMemoryStore(memory_root_dir(root))
                if query:
                    md_cards = [h.card for h in ms.search(query, limit=12, include_archived=False)]
                else:
                    md_cards = sorted(
                        ms.list_cards(include_archived=False, include_expired=False),
                        key=lambda c: (md_card_timestamp_ms(c, ms.root), c.id),
                        reverse=True,
                    )[:12]
                for c in md_cards:
                    is_dec = c.kind == "decision"
                    out.append(
                        {
                            "id": c.id,
                            "rel_path": c.rel_path,
                            "artifact_type": "decision" if is_dec else "memory",
                            "group": "记忆与决策",
                            "kind": "决策" if is_dec else _MEM_KIND_LABELS.get(c.kind, "记忆"),
                            "title": c.title,
                            "subtitle": f"{'全局生效' if c.scope == 'global' else (c.project or '工作区')}",
                            "body": c.body or c.summary,
                            "privacy_tier": c.privacy_tier or "shareable",
                            "t_ms": md_card_timestamp_ms(c, ms.root),
                            "nav": "memory",
                        }
                    )
        if not db_path.is_file():
            return {"query": query, "items": out[:capped]}

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        like = f"%{query}%"
        _builtin_channel_navs = {"browser", "ai_chat", "clipboard", "window", "voice"}
        try:
            # Refresh cached plugin source namespace map once (<1ms, zero SQLite queries)
            now_t = time.monotonic()
            if now_t - float(_plugin_labels_cache["ts"]) > 2.0:
                _plugin_labels_cache["map"] = plugin_mgr.source_label_map()
                _plugin_labels_cache["ts"] = now_t
            plugin_ns_set = set((_plugin_labels_cache["map"] or {}).keys())

            def _nav_for_source(src_name: str) -> str:
                if src_name in _builtin_channel_navs or src_name in plugin_ns_set:
                    return src_name
                if src_name == "vault":
                    return "vault"
                return "today"

            if not md_active:
                # 1. Decisions
                for r in conn.execute(
                    """SELECT id, topic, statement, project, status, privacy_tier, updated_at
                       FROM decisions
                       WHERE status != 'retracted' AND (? = '' OR topic LIKE ? OR statement LIKE ?)
                       ORDER BY updated_at DESC LIMIT 6""",
                    (query, like, like),
                ).fetchall():
                    out.append(
                        {
                            "id": str(r["id"]),
                            "artifact_type": "decision",
                            "group": "记忆与决策",
                            "kind": "决策",
                            "title": str(r["topic"] or ""),
                            "subtitle": f"{r['project'] or '全局'} · {_STATUS_LABELS.get(str(r['status']), r['status'])}",
                            "body": str(r["statement"] or ""),
                            "privacy_tier": str(r["privacy_tier"] or "shareable"),
                            "t_ms": int(r["updated_at"] or 0),
                            "nav": "memory",
                        }
                    )

                # 2. Memories
                for r in conn.execute(
                    """SELECT id, title, body, kind, scope, project, privacy_tier, updated_at
                       FROM memories
                       WHERE deleted = 0 AND (? = '' OR title LIKE ? OR body LIKE ?)
                       ORDER BY updated_at DESC LIMIT 6""",
                    (query, like, like),
                ).fetchall():
                    out.append(
                        {
                            "id": str(r["id"]),
                            "artifact_type": "memory",
                            "group": "记忆与决策",
                            "kind": _MEM_KIND_LABELS.get(str(r["kind"] or ""), "记忆"),
                            "title": str(r["title"] or ""),
                            "subtitle": f"{'全局生效' if r['scope'] == 'global' else (r['project'] or '工作区')}",
                            "body": str(r["body"] or ""),
                            "privacy_tier": str(r["privacy_tier"] or "shareable"),
                            "t_ms": int(r["updated_at"] or 0),
                            "nav": "memory",
                        }
                    )

            # 3. IM / Connector Sessions
            al = load_chat_allowlist(allowlist_path)
            im_added = 0
            for s in _list_im_sessions(db_path, allowlist=al, conn=conn):
                if not query or query.lower() in f"{s['session_name']} {s['project'] or ''}".lower():
                    src_lbl = _label_for_source(str(s.get("source") or "im"))
                    out.append(
                        {
                            "id": f"im:{s['session_id']}",
                            "session_id": s["session_id"],
                            "group": "连接器会话",
                            "kind": "群聊" if s["is_group"] else src_lbl,
                            "title": s["session_name"],
                            "subtitle": f"{s['message_count']} 条消息 · {_PRIVACY_LABELS.get(s['privacy_tier'], s['privacy_tier'])}",
                            "body": f"{src_lbl}会话「{s['session_name']}」，共收录 {s['message_count']} 条本地消息。点击跳转阅读与管理隐私放行。",
                            "privacy_tier": s["privacy_tier"],
                            "t_ms": s["last_t_start"],
                            "nav": _nav_for_source(str(s.get("source") or "")),
                        }
                    )
                    im_added += 1
                    if im_added >= 6:
                        break

            # 3b. Warm AI chat sessions (zero-latency in-memory metadata match if cache is already warm)
            if query:
                ai_cache_key = str(db_path.resolve()) if db_path.exists() else str(db_path)
                with _AI_CHAT_INDEX_LOCK:
                    ai_cached = _AI_CHAT_INDEX_CACHE.get(ai_cache_key)
                if ai_cached:
                    q_low = query.lower()
                    ai_hits = [
                        s
                        for s in ai_cached["sessions"].values()
                        if q_low in f"{s['title']} {s['preview']} {s['project']} {s['provider']}".lower()
                    ]
                    ai_hits.sort(key=lambda s: -int(s["last_t_start"]))
                    for s in ai_hits[:4]:
                        ptier = "shareable" if int(s["shareable_count"]) > 0 else "local_only"
                        out.append(
                            {
                                "id": f"ai:{s['session_id']}",
                                "session_id": s["session_id"],
                                "group": "AI 对话",
                                "kind": s["provider"] or "AI 对话",
                                "title": s["title"],
                                "subtitle": f"{s['provider']} · {s['turn_count']} 轮 · {_PRIVACY_LABELS.get(ptier, ptier)}",
                                "body": s["preview"] or s["title"],
                                "privacy_tier": ptier,
                                "t_ms": int(s["last_t_start"]),
                                "nav": "ai_chat",
                            }
                        )

            # 4. Raw events via FTS5 BM25 joined on `r.id = f.raw_id` (multi-chunk safe, <25ms)
            if query:
                raw_limit = max(6, capped - len(out))
                fts_rows: list[sqlite3.Row] = []
                safe_fts = '"' + query.replace('"', '""') + '"'
                try:
                    fts_rows = conn.execute(
                        """SELECT r.id, r.source, r.kind, r.title, r.body_text, r.actor, r.privacy_tier, r.t_start,
                                  json_extract(r.event_json, '$.context.session_id') AS session_id
                           FROM (
                               SELECT raw_id FROM raw_fts
                               WHERE raw_fts MATCH ?
                               ORDER BY bm25(raw_fts)
                               LIMIT ?
                           ) f
                           JOIN raw_events r ON r.id = f.raw_id
                           WHERE r.deleted = 0
                           GROUP BY r.id
                           ORDER BY r.t_start DESC
                           LIMIT ?""",
                        (safe_fts, max(60, raw_limit * 5), raw_limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    fts_rows = []
                if not fts_rows:
                    fts_rows = conn.execute(
                        """SELECT id, source, kind, title, body_text, actor, privacy_tier, t_start,
                                  json_extract(event_json, '$.context.session_id') AS session_id
                           FROM raw_events
                           WHERE deleted = 0 AND (title LIKE ? OR body_text LIKE ?)
                           ORDER BY t_start DESC LIMIT ?""",
                        (like, like, raw_limit),
                    ).fetchall()
                for r in fts_rows:
                    src = str(r["source"] or "")
                    item_rec: dict[str, Any] = {
                        "id": str(r["id"]),
                        "group": _label_for_source(src),
                        "kind": _label_for_source(src),
                        "title": str(r["title"] or "") or str(r["body_text"] or "")[:60],
                        "subtitle": f"{r['actor'] or src} · {_PRIVACY_LABELS.get(str(r['privacy_tier']), str(r['privacy_tier']))}",
                        "body": str(r["body_text"] or "")[:600],
                        "privacy_tier": str(r["privacy_tier"] or "local_only"),
                        "t_ms": int(r["t_start"] or 0),
                        "nav": _nav_for_source(src),
                    }
                    if r["session_id"]:
                        item_rec["session_id"] = str(r["session_id"])
                    out.append(item_rec)
        finally:
            conn.close()
        return {"query": query, "items": out[:capped]}

    # ---------------- Generic Connector Non-Chat Multi-Surface Feeds (Social Feed / Stitched Articles / Favorites) ----------------
    _FEED_KINDS = {
        "moment_post": ("moments", "动态流"),
        "article_read": ("articles", "文章阅读"),
        "favorite_item": ("favorites", "收藏 / 订阅"),
        "channel_video": ("channels", "短视频文案"),
        "miniprogram_view": ("miniprogram", "轻应用"),
    }

    def _stitch_article_chunks(chunks: list[str]) -> str:
        seen_paras: set[str] = set()
        merged: list[str] = []
        for ch in chunks:
            for para in re.split(r"\n{2,}", ch or ""):
                p = para.strip()
                if not p:
                    continue
                norm = re.sub(r"\s+", " ", p).lower()
                if norm in seen_paras:
                    continue
                seen_paras.add(norm)
                merged.append(p)
        return "\n\n".join(merged)

    @router.get("/api/channels/chat/feeds")
    def connector_feeds(surface: str = "all", source: str | None = None, limit: int = 80) -> dict[str, Any]:
        """Return social feed items, stitched long-form articles, and saved items for an installed connector source."""
        db_path = root / "hub.sqlite3"
        capped = max(1, min(limit, 200))
        counts = {"moments": 0, "articles": 0, "favorites": 0, "channels": 0, "miniprogram": 0, "total": 0}
        if not db_path.is_file():
            return {"surface": surface, "source": source, "counts": counts, "articles": [], "items": []}

        articles_by_id: dict[str, dict[str, Any]] = {}
        feed_items: list[dict[str, Any]] = []
        all_rows = _get_connector_feed_rows(db_path)
        rows = [r for r in all_rows if not source or str(r["source"] or "") == source][:800]

        for r in rows:
            kind = str(r["kind"] or "")
            surf_key, surf_lbl = _FEED_KINDS.get(kind, ("other", kind))
            try:
                ev_obj = json.loads(str(r["event_json"] or "{}"))
            except json.JSONDecodeError:
                ev_obj = {}
            ctx = ev_obj.get("context") if isinstance(ev_obj, dict) else {}
            content = ev_obj.get("content") if isinstance(ev_obj, dict) else {}
            ctx = ctx if isinstance(ctx, dict) else {}
            content = content if isinstance(content, dict) else {}
            text = str(content.get("text") or r["body_text"] or "").strip()
            title = str(content.get("title") or r["title"] or "").strip()
            url = str(content.get("url") or "").strip()
            tier = str(r["privacy_tier"] or "local_only")
            t_start = int(r["t_start"] or 0)

            if surf_key == "articles":
                art_id = str(ctx.get("article_id") or ctx.get("session_id") or r["id"])
                art = articles_by_id.get(art_id)
                if art is None:
                    art = {
                        "id": art_id,
                        "surface": "articles",
                        "surface_label": surf_lbl,
                        "title": str(ctx.get("article_title") or title or "订阅文章"),
                        "account_name": str(ctx.get("account_name") or r["actor"] or "订阅源"),
                        "url": url,
                        "privacy_tier": tier,
                        "first_t_start": t_start,
                        "last_t_start": t_start,
                        "chunks": [],
                        "event_ids": [],
                    }
                    articles_by_id[art_id] = art
                art["chunks"].append((t_start, text))
                art["event_ids"].append(str(r["id"]))
                art["first_t_start"] = min(art["first_t_start"], t_start)
                art["last_t_start"] = max(art["last_t_start"], t_start)
                if url and not art["url"]:
                    art["url"] = url
                if tier == "shareable":
                    art["privacy_tier"] = "shareable"
            else:
                counts[surf_key] = counts.get(surf_key, 0) + 1
                feed_items.append(
                    {
                        "id": str(r["id"]),
                        "surface": surf_key,
                        "surface_label": surf_lbl,
                        "kind": kind,
                        "title": title or surf_lbl,
                        "author": str(ctx.get("author") or r["actor"] or surf_lbl),
                        "text": text,
                        "time_hint": str(ctx.get("time_hint") or ""),
                        "url": url,
                        "privacy_tier": tier,
                        "t_start": t_start,
                    }
                )

        stitched_articles: list[dict[str, Any]] = []
        for art in articles_by_id.values():
            ordered_chunks = [txt for _, txt in sorted(art["chunks"], key=lambda x: x[0])]
            full_text = _stitch_article_chunks(ordered_chunks)
            stitched_articles.append(
                {
                    "id": art["id"],
                    "surface": "articles",
                    "surface_label": art["surface_label"],
                    "title": art["title"],
                    "account_name": art["account_name"],
                    "url": art["url"],
                    "text": full_text,
                    "chunk_count": len(art["event_ids"]),
                    "char_count": len(full_text),
                    "privacy_tier": art["privacy_tier"],
                    "first_t_start": art["first_t_start"],
                    "last_t_start": art["last_t_start"],
                    "event_ids": art["event_ids"],
                }
            )
        stitched_articles.sort(key=lambda x: x["last_t_start"], reverse=True)
        counts["articles"] = len(stitched_articles)
        counts["total"] = (
            counts["moments"]
            + counts["articles"]
            + counts["favorites"]
            + counts["channels"]
            + counts["miniprogram"]
        )

        if surface == "articles":
            filtered_items: list[dict[str, Any]] = []
        elif surface in {"moments", "favorites", "channels", "miniprogram"}:
            filtered_items = [x for x in feed_items if x["surface"] == surface][:capped]
        elif surface == "other":
            filtered_items = [x for x in feed_items if x["surface"] in {"favorites", "channels", "miniprogram"}][:capped]
        else:
            filtered_items = feed_items[:capped]

        return {
            "surface": surface,
            "counts": counts,
            "articles": stitched_articles[:capped],
            "items": filtered_items,
        }

    @router.post("/api/channels/chat/feed/privacy")
    def connector_feed_privacy(body: FeedPrivacyIn) -> dict[str, Any]:
        """Toggle privacy_tier for a stitched article (all chunks) or a single feed/saved item."""
        with store._tx(False) as conn:
            target_ids = _resolve_feed_target_ids(conn, body.target_id, surface=body.surface)

        if not target_ids:
            raise HTTPException(status_code=404, detail="Feed item not found")
        updated = 0
        for rid in target_ids:
            store.update_raw_privacy(rid, body.tier)
            updated += 1
        _invalidate_known_sessions_cache(clear_global=True)
        _invalidate_connector_feeds_cache(root / "hub.sqlite3")
        _invalidate_inventory_cache(sources=None, has_updates_or_deletes=True)
        _invalidate_context_health_cache()
        with channels_ro_db["state_lock"]:
            channels_ro_db["cache_key"] = None
            channels_ro_db["inv_key"] = None
        return {"ok": True, "target_id": body.target_id, "tier": body.tier, "updated": updated}

    @router.delete("/api/channels/chat/feed/{target_id}")
    def connector_feed_delete(target_id: str) -> dict[str, Any]:
        """Soft-delete a feed/saved item or all chunks of a stitched article."""
        now = now_ms()
        # Resolve target PKs in a read-only transaction FIRST so 404s never acquire a write lock
        # and the `BEGIN IMMEDIATE` write transaction touches only matched PKs.
        with store._tx(False) as conn:
            ids = _resolve_feed_target_ids(conn, target_id, surface=None)
        if not ids:
            raise HTTPException(status_code=404, detail="Feed item not found")
        with store._tx(True) as conn:
            del_res = store._soft_delete_raw_ids_in_tx(conn, ids, now=now)
            deleted_ids = list(del_res["deleted_ids"])
        if not deleted_ids:
            raise HTTPException(status_code=404, detail="Feed item not found")
        _invalidate_known_sessions_cache(clear_global=True)
        _invalidate_connector_feeds_cache(root / "hub.sqlite3")
        _invalidate_inventory_cache(sources=None, has_updates_or_deletes=True)
        _invalidate_context_health_cache()
        with channels_ro_db["state_lock"]:
            channels_ro_db["cache_key"] = None
            channels_ro_db["inv_key"] = None
        return {"ok": True, "deleted": len(deleted_ids), "target_id": target_id, "deleted_at_ms": now}

    # ---------------- Connect Agents Studio (1-Click MCP Setup + Handshake Test + Agent Visibility Preview) ----------------
    def _resolve_workbench_url(request: Request) -> str:
        base = str(request.base_url).rstrip("/")
        if base.startswith("http://testserver"):
            return "http://127.0.0.1:8765"
        return base or "http://127.0.0.1:8765"

    def _call_compat(fn: Any, *args: Any, **kwargs: Any) -> Any:
        params = inspect.signature(fn).parameters
        filtered = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **filtered)

    @router.get("/api/agents/status")
    def agents_status(request: Request, refresh: bool = False) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        cached = _get_agents_status_cached(
            non_blocking=False,
            workbench_url=wb_url,
            refresh=refresh,
        )
        if isinstance(cached, dict):
            return cached
        return _call_compat(
            get_agents_connect_status,
            root,
            workbench_url=wb_url,
            store=store,
        )

    @router.post("/api/agents/install")
    def agents_install(body: AgentClientActionIn, request: Request) -> dict[str, Any]:
        try:
            res = _call_compat(
                install_agent_mcp,
                body.client_id,
                data_dir=root,
                workbench_url=_resolve_workbench_url(request),
                profile=body.profile,
                install_rule=body.install_rule,
                install_skills=(
                    False if body.profile.strip().lower() == "brief"
                    and "install_skills" not in body.model_fields_set else body.install_skills
                ),
                install_hook=body.install_hook,
            )
            _invalidate_agents_cache()
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/agents/uninstall")
    def agents_uninstall(body: AgentClientActionIn, request: Request) -> dict[str, Any]:
        try:
            res = _call_compat(
                uninstall_agent_mcp,
                body.client_id,
                data_dir=root,
                workbench_url=_resolve_workbench_url(request),
                profile=body.profile,
            )
            _invalidate_agents_cache()
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/agents/test")
    def agents_test(body: AgentTestIn, request: Request) -> dict[str, Any]:
        wb_url = _resolve_workbench_url(request)
        handshake = _call_compat(
            test_mcp_stdio_handshake,
            root,
            workbench_url=wb_url,
            profile=body.profile,
        )
        _invalidate_agents_cache()
        _invalidate_proc_topo_cache()
        pack_preview = (
            _call_compat(
                preview_agent_context_pack,
                store,
                query=body.query,
                project=body.project,
                workbench_url=wb_url,
            )
            if body.include_pack and body.profile != "brief" and not agent_paused(root)
            else None
        )
        if pack_preview is not None and agent_paused(root):
            pack_preview = None
        return {
            "ok": bool(handshake.get("ok")),
            "handshake": handshake,
            "pack_preview": pack_preview,
        }

    @router.post("/api/agents/dream/reindex")
    def agents_dream_reindex() -> dict[str, Any]:
        written = store.sync_markdown_memory_layer()
        _invalidate_agents_cache()
        dream_status = store.get_dream_status(agent=True) if hasattr(store, "get_dream_status") else {}
        return {
            "ok": True,
            "markdown_synced": written,
            "dream_status": dream_status,
        }

    # ---------------- Community Connector Plugins API (Install / Manage / Author / Pack / Community Registry) ----------------
    @router.get("/api/plugins")
    def plugins_list(request: Request) -> dict[str, Any]:
        counts_map: dict[str, dict[str, int]] | None = None
        db_path = root / "hub.sqlite3"
        cached_inv = _get_inventory_by_source_cached(db_path)
        if not cached_inv and db_path.is_file():
            with contextlib.suppress(OSError, sqlite3.Error):
                cached_inv = _inventory_by_source(db_path)
        if cached_inv:
            counts_map = {
                src: {
                    "total": int(c.get("total") or 0),
                    "shareable": int(c.get("shareable") or 0),
                    "local_only": int(c.get("local_only") or 0),
                }
                for src, c in cached_inv.items()
            }
        else:
            counts_map = {}
        detailed = plugin_mgr.list_plugins_detailed(counts_map=counts_map)
        plugins = detailed["plugins"]
        builtin_modules, builtin_cfg_corrupt = list_builtin_modules_state(
            root,
            counts_map=cached_inv or counts_map,
            installed_plugins=plugins,
        )
        return {
            "plugins_dir": str(plugin_mgr.plugins_dir),
            "workbench_url": _resolve_workbench_url(request),
            "ingest_endpoint": f"{_resolve_workbench_url(request)}/api/v2/events/batch",
            "builtin_modules": builtin_modules,
            "builtin_modules_corrupt": builtin_cfg_corrupt,
            "plugins": plugins,
            "broken_plugins": detailed["broken_plugins"],
            "scheduler": plugin_mgr.scheduler_status(),
            "registries": plugin_mgr.list_registries(),
            "suggested_registries": plugin_mgr.suggested_registries(),
        }

    @router.post("/api/plugins/install/upload")
    def plugins_install_upload(body: PluginUploadIn) -> dict[str, Any]:
        try:
            raw = base64.b64decode(body.content_b64.encode("ascii"))
            expected = (body.expected_sha256 or "").strip() or None
            installed = plugin_mgr.install_from_zip_bytes(
                raw,
                origin=f"upload:{body.filename}",
                expected_sha256=expected,
            )
            _invalidate_doctors()
            _invalidate_plugin_caches(invalidate_procs=True)
            return {"ok": True, "plugin": installed}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/install/url")
    def plugins_install_url(body: PluginUrlInstallIn) -> dict[str, Any]:
        try:
            expected = (body.expected_sha256 or "").strip() or None
            installed = plugin_mgr.install_from_url(body.url, expected_sha256=expected)
            _invalidate_doctors()
            _invalidate_plugin_caches(invalidate_procs=True)
            return {"ok": True, "plugin": installed}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/validate")
    def plugins_validate(body: PluginDirIn) -> dict[str, Any]:
        return plugin_mgr.validate_plugin_dir(Path(body.dir_path))

    @router.post("/api/plugins/verify")
    def plugins_verify(body: PluginDirIn) -> dict[str, Any]:
        """Run full static + sandboxed 2-pass idempotency conformance suite against a plugin directory."""
        return verify_plugin_conformance(Path(body.dir_path))

    # ---------------- Universal Non-IM Connector Raw-Stream Reader APIs ----------------
    @router.post("/api/channels/source/event/privacy")
    def source_event_privacy(body: SourceEventPrivacyIn) -> dict[str, Any]:
        updated = store.update_raw_privacy(body.event_id, body.tier)
        if not updated:
            raise HTTPException(status_code=404, detail="Event not found")
        _invalidate_known_sessions_cache(clear_global=True)
        _invalidate_ai_chat_cache(root / "hub.sqlite3")
        _invalidate_connector_feeds_cache(root / "hub.sqlite3")
        _invalidate_context_health_cache()
        return {"ok": True, "event_id": body.event_id, "tier": body.tier}

    @router.post("/api/channels/source/event/promote")
    def source_event_promote(body: SourceEventPromoteIn) -> dict[str, Any]:
        """Promote any raw connector event (note, calendar meeting, task, PR, email) into L3 Memory/Decision."""
        now = now_ms()
        with store._tx(False) as conn:
            row = conn.execute(
                "SELECT id, project, privacy_tier, title, body_text, event_json FROM raw_events WHERE id = ? AND deleted = 0",
                (body.event_id,),
            ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Raw event not found")
        title = body.title.strip()
        text = body.body.strip()
        if not title or not text:
            raise HTTPException(status_code=400, detail="Title and body are required")
        # Never silently escalate a local_only/redacted raw event unless owner explicitly opts in
        # with `promote_evidence=True` (and even then, never bypass the raw secret firewall).
        privacy_rank = {"local_only": 0, "redacted": 1, "shareable": 2}
        raw_tier = str(row["privacy_tier"] or "local_only")
        req_tier = str(body.privacy_tier or "local_only")
        if (
            body.promote_evidence
            and privacy_rank.get(req_tier, 0) > privacy_rank.get(raw_tier, 0)
            and not _raw_row_has_secret_lock(row)
        ):
            store.update_raw_privacy(body.event_id, req_tier)  # type: ignore[arg-type]
            raw_tier = req_tier
            _invalidate_known_sessions_cache(clear_global=True)
            _invalidate_ai_chat_cache(root / "hub.sqlite3")
            _invalidate_connector_feeds_cache(root / "hub.sqlite3")
        effective_tier = (
            raw_tier if privacy_rank.get(raw_tier, 0) <= privacy_rank.get(req_tier, 0) else req_tier
        )
        proj = (body.project or "").strip() or (str(row["project"]).strip() if row["project"] else None)
        if proj == "unassigned":
            proj = None
        eff_scope = body.scope
        if eff_scope == "global":
            proj = None
        elif eff_scope == "project" and not proj:
            eff_scope = "global"
        clean_tags = list(dict.fromkeys(t.strip().lstrip("#") for t in body.tags if t and t.strip()))
        ev_ids = [body.event_id]

        if body.target_type == "decision":
            dec_proj = proj or "unassigned"
            batch = CurationBatchIn(
                curator_agent="owner",
                decisions=[
                    DecisionCurationIn(
                        project=dec_proj,
                        topic=title,
                        statement=text,
                        authority="user_confirmed",
                        confidence=1.0,
                        evidence_ids=ev_ids,
                    )
                ],
                notes="Promoted from connector raw_stream",
            )
            committed = store.commit_curation_batch(batch, allow_local_only=True, sync_md=False)
            created_id = str(committed["committed"]["decisions"][0])
            with store._tx(True) as conn:
                conn.execute(
                    "UPDATE decisions SET privacy_tier=?, trust_level='user_direct', curated_by='owner', updated_at=? WHERE id=?",
                    (effective_tier, now, created_id),
                )
                conn.execute("DELETE FROM decisions_fts WHERE decision_id=?", (created_id,))
                conn.execute(
                    "INSERT INTO decisions_fts(decision_id, tokens) VALUES (?, ?)",
                    (created_id, index_tokens(f"{dec_proj}\n{title}\n{text}")),
                )
            artifact_type = "decision"
        else:
            mem = store.save_manual_memory(
                MemoryCurationIn(
                    title=title,
                    body=text,
                    kind=body.target_type,
                    project=proj,
                    scope=eff_scope,
                    expires_at=(now + 7 * 86_400_000) if eff_scope == "ephemeral" else None,
                    trust_level="user_direct",
                    tags=clean_tags,
                    evidence_ids=ev_ids,
                ),
                author="owner",
                allow_local_only=True,
                sync_md=False,
            )
            created_id = str(mem["id"])
            with store._tx(True) as conn:
                if body.target_type == "procedure":
                    conn.execute(
                        """UPDATE memories
                           SET privacy_tier=?, trust_level='user_direct', needs_review=0,
                               procedural=1, procedural_promoted_at=COALESCE(procedural_promoted_at, ?),
                               updated_at=?
                           WHERE id=?""",
                        (effective_tier, now, now, created_id),
                    )
                else:
                    conn.execute(
                        "UPDATE memories SET privacy_tier=?, trust_level='user_direct', needs_review=0, updated_at=? WHERE id=?",
                        (effective_tier, now, created_id),
                    )
                conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (created_id,))
                conn.execute(
                    "INSERT INTO memories_fts(memory_id, tokens) VALUES (?, ?)",
                    (created_id, index_tokens(f"{title}\n{text}\n{proj or ''}\n{' '.join(clean_tags)}")),
                )
            artifact_type = "memory"

        md_card = mirror_to_markdown_store(
            store,
            root,
            card_id=created_id,
            title=title,
            body=text,
            kind="decision" if artifact_type == "decision" else body.target_type,
            project=proj,
            privacy_tier=effective_tier,
            tags=clean_tags,
            evidence_ids=ev_ids,
            expires_at_ms=(now + 7 * 86_400_000) if (artifact_type != "decision" and eff_scope == "ephemeral") else None,
            author="owner",
        )
        _append_timeline_adjudication(
            target_kind=artifact_type,
            target_id=created_id,
            verdict="accurate",
            note="由连接器记录一键沉淀",
            project=proj,
            snapshot_summary=f"{title}: {text}",
        )
        _safe_sync_markdown(proj)
        res_out: dict[str, Any] = {
            "ok": True,
            "id": created_id,
            "artifact_type": artifact_type,
            "memory_kind": body.target_type,
            "privacy_tier": effective_tier,
        }
        if md_card is not None:
            res_out["md_card_id"] = md_card["id"]
            res_out["md_rel_path"] = md_card["rel_path"]
        return res_out

    @router.delete("/api/channels/source/event/{event_id}")
    def source_event_delete(event_id: str) -> dict[str, Any]:
        store.delete_raw(event_id)
        _invalidate_known_sessions_cache(clear_global=True)
        _invalidate_ai_chat_cache(root / "hub.sqlite3")
        _invalidate_connector_feeds_cache(root / "hub.sqlite3")
        return {"ok": True, "deleted_id": event_id}

    def _merge_intervals_ms(intervals: list[tuple[int, int]]) -> tuple[int, int]:
        """Merge overlapping [start, end] ms intervals; returns (merged_total_ms, deep_block_count >= 120s)."""
        cleaned = sorted((s, e) for s, e in intervals if e > s)
        if not cleaned:
            return 0, 0
        total = 0
        deep = 0
        cur_s, cur_e = cleaned[0]
        for s, e in cleaned[1:]:
            if s <= cur_e:
                if e > cur_e:
                    cur_e = e
            else:
                dur = cur_e - cur_s
                total += dur
                if dur >= 120_000:
                    deep += 1
                cur_s, cur_e = s, e
        dur = cur_e - cur_s
        total += dur
        if dur >= 120_000:
            deep += 1
        return total, deep

    @router.get("/api/channels/ai_chat/sessions")
    def ai_chat_sessions(
        provider: str | None = None,
        privacy: str = "all",
        q: str = "",
        project: str | None = None,
        limit: int = 80,
        offset: int = 0,
        focus_session_id: str | None = None,
        focus_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Group flat ai_chat turns into readable multi-turn conversation sessions (cached incremental index)."""
        db_path = root / "hub.sqlite3"
        capped = max(1, min(int(limit), 200))
        if not db_path.is_file():
            return {
                "total_sessions": 0,
                "total_turns": 0,
                "by_provider": {},
                "sessions": [],
                "resolved_session_id": None,
            }

        clean_project = (project or "").strip()
        clean_q = q.strip()
        clean_focus_sid = (focus_session_id or "").strip()
        clean_focus_eid = (focus_event_id or "").strip()
        resolved_sid: str | None = None
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            idx_data = _get_ai_chat_index(db_path, conn=conn)
            all_sessions: dict[str, dict[str, Any]] = idx_data["sessions"]
            rowid_to_sid: dict[int, str] = idx_data["rowid_to_sid"]

            if clean_focus_sid and clean_focus_sid in all_sessions:
                resolved_sid = clean_focus_sid
            elif clean_focus_eid:
                ev_row = conn.execute(
                    """SELECT rowid, id, json_extract(event_json, '$.context.session_id') AS sid
                       FROM raw_events
                       WHERE id = ? AND source = 'ai_chat' AND deleted = 0
                       LIMIT 1""",
                    (clean_focus_eid,),
                ).fetchone()
                if ev_row is not None:
                    cand_sid = (
                        rowid_to_sid.get(int(ev_row["rowid"]))
                        or str(ev_row["sid"] or "").strip()
                        or str(ev_row["id"])
                    )
                    if cand_sid in all_sessions:
                        resolved_sid = cand_sid

            if clean_project:
                scoped_sessions = [s for s in all_sessions.values() if clean_project in s["projects"]]
            else:
                scoped_sessions = list(all_sessions.values())

            prov_counts: dict[str, int] = {}
            total_turns = 0
            for s in scoped_sessions:
                total_turns += int(s["turn_count"])
                p_name = str(s["provider"] or "").strip()
                if p_name:
                    prov_counts[p_name] = prov_counts.get(p_name, 0) + 1
            by_provider = dict(sorted(prov_counts.items(), key=lambda kv: (-kv[1], kv[0])))
            total_sessions = len(scoped_sessions)

            matched_sids: set[str] | None = None
            if clean_q:
                matched_sids = set()
                q_low = clean_q.lower()
                # Fast in-memory hit on cached session metadata
                for s in scoped_sessions:
                    if (
                        q_low in s["title"].lower()
                        or q_low in s["preview"].lower()
                        or q_low in s["project"].lower()
                        or q_low in s["provider"].lower()
                    ):
                        matched_sids.add(s["session_id"])

                # FTS5 full-body search across ai_chat turns (joined on r.id = f.raw_id for multi-chunk safety)
                fts_rids: list[int] = []
                safe_fts = '"' + clean_q.replace('"', '""') + '"'
                try:
                    fts_sql = (
                        """SELECT DISTINCT r.rowid
                           FROM (
                               SELECT raw_id FROM raw_fts
                               WHERE raw_fts MATCH ?
                               ORDER BY bm25(raw_fts)
                               LIMIT 2000
                           ) f
                           JOIN raw_events r ON r.id = f.raw_id
                           WHERE r.deleted = 0 AND r.source = 'ai_chat'"""
                        + (" AND COALESCE(r.project, '') = ?" if clean_project else "")
                        + " LIMIT 4000"
                    )
                    fts_params: list[Any] = [safe_fts, clean_project] if clean_project else [safe_fts]
                    fts_rids = [int(r[0]) for r in conn.execute(fts_sql, fts_params).fetchall()]
                except sqlite3.OperationalError:
                    fts_rids = []

                for rid in fts_rids:
                    sid_hit = rowid_to_sid.get(rid)
                    if sid_hit:
                        matched_sids.add(sid_hit)

                # Substring fallback if neither metadata nor FTS5 found hits
                if not matched_sids:
                    like = f"%{clean_q}%"
                    like_sql = (
                        """SELECT rowid FROM raw_events
                           WHERE deleted = 0 AND source = 'ai_chat'
                             AND (title LIKE ? OR body_text LIKE ? OR COALESCE(project, '') LIKE ?)"""
                        + (" AND COALESCE(project, '') = ?" if clean_project else "")
                        + " LIMIT 4000"
                    )
                    like_params: list[Any] = (
                        [like, like, like, clean_project] if clean_project else [like, like, like]
                    )
                    for r in conn.execute(like_sql, like_params).fetchall():
                        sid_hit = rowid_to_sid.get(int(r[0]))
                        if sid_hit:
                            matched_sids.add(sid_hit)
        finally:
            conn.close()

        filtered: list[dict[str, Any]] = []
        for s in scoped_sessions:
            if matched_sids is not None and s["session_id"] not in matched_sids:
                continue
            if provider and provider != "all" and s["provider"] != provider:
                continue
            sh_cnt = int(s["shareable_count"])
            if privacy == "shareable" and sh_cnt <= 0:
                continue
            if privacy == "local_only" and sh_cnt > 0:
                continue
            filtered.append(s)

        filtered.sort(key=lambda s: (-int(s["last_t_start"]), s["session_id"]))
        offset = min(max(0, offset), max(0, (len(filtered) - 1) // capped * capped))
        selected_sessions = list(filtered[offset:offset + capped])
        if (
            resolved_sid
            and resolved_sid in all_sessions
            and not any(s["session_id"] == resolved_sid for s in selected_sessions)
        ):
            focus_sess = all_sessions[resolved_sid]
            if len(selected_sessions) >= capped:
                selected_sessions = [focus_sess, *selected_sessions[: max(0, capped - 1)]]
            else:
                selected_sessions = [focus_sess, *selected_sessions]

        sessions: list[dict[str, Any]] = []
        for s in selected_sessions:
            sh_cnt = int(s["shareable_count"])
            lo_cnt = int(s["local_only_count"])
            if sh_cnt > 0 and lo_cnt > 0:
                privacy_state = "mixed"
            elif sh_cnt > 0:
                privacy_state = "shareable"
            else:
                privacy_state = "local_only"
            sessions.append(
                {
                    "session_id": s["session_id"],
                    "provider": s["provider"],
                    "project": s["project"],
                    "title": s["title"],
                    "preview": s["preview"] if s["preview"] != s["title"] else "",
                    "turn_count": int(s["turn_count"]),
                    "user_turns": int(s["user_turns"]),
                    "shareable_count": sh_cnt,
                    "local_only_count": lo_cnt,
                    "privacy_state": privacy_state,
                    "privacy_tier": "shareable" if sh_cnt > 0 else "local_only",
                    "first_t_start": int(s["first_t_start"]),
                    "last_t_start": int(s["last_t_start"]),
                    "last_time_status": s.get("last_time_status", ""),
                    "last_manual_snapshot": bool(s.get("last_manual_snapshot")),
                }
            )
        return {
            "total_sessions": total_sessions,
            "total_turns": total_turns,
            "by_provider": by_provider,
            "sessions": sessions,
            "resolved_session_id": resolved_sid,
            "offset": offset,
            "matched_sessions": len(filtered),
        }

    @router.get("/api/channels/ai_chat/session/{session_id}/turns")
    def ai_chat_session_turns(
        session_id: str,
        limit: int = 160,
        offset: int = 0,
        focus_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch ordered conversation turns for a single ai_chat session via cached primary-key rowids."""
        db_path = root / "hub.sqlite3"
        capped = max(1, min(int(limit), 300))
        clean_focus_eid = (focus_event_id or "").strip()
        if not db_path.is_file():
            return {"session_id": session_id, "total_turns": 0, "turns": []}
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        win_start = 0
        try:
            idx_data = _get_ai_chat_index(db_path, conn=conn)
            sess = idx_data["sessions"].get(session_id)
            if not sess or not sess["rowids"]:
                return {"session_id": session_id, "total_turns": 0, "turns": []}
            rids: list[int] = list(sess["rowids"])
            total_turns = len(rids)
            rows: list[sqlite3.Row] = []
            for start in range(0, len(rids), 400):
                chunk = rids[start : start + 400]
                ph = ",".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"""SELECT id, kind, actor, project, privacy_tier, t_start, title, body_text,
                                   body_blob_sha256, body_char_len, event_json
                            FROM raw_events
                            WHERE rowid IN ({ph}) AND deleted = 0 AND source = 'ai_chat'""",
                        chunk,
                    ).fetchall()
                )
            parsed_rows: list[tuple[float, int, sqlite3.Row, dict[str, Any], dict[str, Any]]] = []
            windowed = False
            for r in rows:
                try:
                    ev = json.loads(r["event_json"] or "{}")
                except json.JSONDecodeError:
                    ev = {}
                content = ev.get("content") if isinstance(ev, dict) and isinstance(ev.get("content"), dict) else {}
                ctx = ev.get("context") if isinstance(ev, dict) and isinstance(ev.get("context"), dict) else {}
                try:
                    sort_index = ctx.get("turn_index")
                    if "web_position" in ctx and (
                        ctx.get("capture_method") == "web_dom" or ctx.get("manual_snapshot")
                    ):
                        windowed = True
                        t_idx_sort = float(ctx["web_position"])
                    else:
                        t_idx_sort = int(sort_index or 0)
                except (TypeError, ValueError):
                    t_idx_sort = 0
                parsed_rows.append((t_idx_sort, int(r["t_start"] or 0), r, content, ctx))
            parsed_rows.sort(key=lambda item: (item[0], item[1]))
            if clean_focus_eid:
                focus_idx = next(
                    (i for i, item in enumerate(parsed_rows) if str(item[2]["id"]) == clean_focus_eid),
                    None,
                )
                if focus_idx is not None and focus_idx >= capped:
                    win_start = max(0, focus_idx - (capped // 2))
                    win_end = win_start + capped
                    if win_end > len(parsed_rows):
                        win_end = len(parsed_rows)
                        win_start = max(0, win_end - capped)
                    sliced_rows = parsed_rows[win_start:win_end]
                else:
                    sliced_rows = parsed_rows[:capped]
            else:
                win_start = min(max(0, offset), max(0, len(parsed_rows) - 1))
                sliced_rows = parsed_rows[win_start:win_start + capped]
            derived_map = fetch_derived_artifact_counts(
                conn, [str(r["id"]) for _, _, r, _, _ in sliced_rows]
            )
        finally:
            conn.close()

        turns: list[dict[str, Any]] = []
        for idx, (_, _, r, content, ctx) in enumerate(sliced_rows):
            role = str(
                content.get("role")
                or ctx.get("role")
                or ("user" if r["actor"] in {"self", "owner", "user"} else "assistant")
            ).strip().lower()
            text_body = str(content.get("text") or r["body_text"] or "").strip()
            rid = str(r["id"])
            dc = derived_map.get(rid)
            turns.append(
                {
                    "id": rid,
                    "role": "user" if role in {"user", "human", "self", "owner"} else "assistant",
                    "actor": str(r["actor"] or ""),
                    "provider": str(ctx.get("provider") or ""),
                    "project": r["project"] or "",
                    "cwd": str(ctx.get("cwd") or ""),
                    "capture_method": ctx.get("capture_method") or "",
                    "history": ctx.get("capture_method") == "web_dom" and ctx.get("history") is True,
                    "manual_snapshot": ctx.get("manual_snapshot") is True,
                    "timestamp_status": ctx.get("timestamp_status") or "",
                    "timestamp_source": ctx.get("timestamp_source") or "",
                    "branch_status": ctx.get("branch_status") or "",
                    "attachment_count": ctx.get("attachment_count") or 0,
                    "prompt_missing": ctx.get("prompt_missing") is True,
                    "preview_positions": [
                        ref["position"] for ref in (ctx.get("web_previews") or [])
                        if isinstance(ref, dict) and type(ref.get("position")) is int and 1 <= ref["position"] <= 6
                    ] if isinstance(ctx.get("web_previews"), list) else [],
                    "incomplete": bool(ctx.get("incomplete")),
                    "truncated": bool(ctx.get("truncated")),
                    "identity_source": ctx.get("identity_source") or "",
                    "turn_index": (
                        win_start + idx
                        if windowed or ctx.get("turn_index") is None
                        else ctx["turn_index"]
                    ),
                    "t_start": int(r["t_start"] or 0),
                    "privacy_tier": str(r["privacy_tier"] or "local_only"),
                    "title": str(r["title"] or ""),
                    "body_text": text_body,
                    "body_truncated": bool(r["body_blob_sha256"]),
                    "body_char_len": int(r["body_char_len"] or len(text_body)),
                    "derived_count": dc["derived_count"] if dc else 0,
                    "derived_memory_count": dc["derived_memory_count"] if dc else 0,
                    "derived_decision_count": dc["derived_decision_count"] if dc else 0,
                }
            )
        return {"session_id": session_id, "total_turns": total_turns, "offset": win_start, "turns": turns}

    @router.get("/api/channels/source/event/{event_id}/full")
    def source_event_full_text(event_id: str, offset: int = 0, limit: int = 200_000) -> dict[str, Any]:
        """Return verbatim full body text from L0.5 blob store (or inline body) for long raw events."""
        capped = max(1000, min(int(limit), 500_000))
        try:
            page = store.get_raw_content(event_id, offset=max(0, int(offset)), limit=capped, agent=False)
            if not page.get("text"):
                raw = store.get_raw(event_id, agent=False)
                content = raw.get("content") if isinstance(raw.get("content"), dict) else {}
                fallback = str(content.get("text") or content.get("transcript") or raw.get("body_text") or "")
                if fallback:
                    page["text"] = fallback[max(0, int(offset)) : max(0, int(offset)) + capped]
                    page["returned_chars"] = len(page["text"])
                    page["total_chars"] = len(fallback)
                    page["has_more"] = (max(0, int(offset)) + len(page["text"])) < len(fallback)
        except sqlite3.OperationalError:
            raise
        except Exception as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        with store._tx(False) as conn:
            dc = fetch_derived_artifact_counts(conn, [event_id]).get(event_id)
        return {
            "ok": True,
            **page,
            "derived_count": dc["derived_count"] if dc else 0,
            "derived_memory_count": dc["derived_memory_count"] if dc else 0,
            "derived_decision_count": dc["derived_decision_count"] if dc else 0,
        }

    @router.post("/api/channels/ai_chat/session/privacy")
    def ai_chat_session_privacy(body: AIChatSessionPrivacyIn) -> dict[str, Any]:
        """Toggle privacy tier for all turns in an ai_chat session via HubStore (cascading to derived memories)."""
        db_path = root / "hub.sqlite3"
        sess_expr = "COALESCE(NULLIF(json_extract(event_json, '$.context.session_id'), ''), id)"
        cached_rids: list[int] | None = None
        if db_path.is_file():
            idx_data = _get_ai_chat_index(db_path)
            sess = idx_data["sessions"].get(body.session_id)
            if sess is not None:
                cached_rids = list(sess["rowids"])
        rows: list[sqlite3.Row] = []
        with store._tx(False) as conn:
            if cached_rids is not None:
                for start in range(0, len(cached_rids), 400):
                    chunk = cached_rids[start : start + 400]
                    ph = ",".join("?" for _ in chunk)
                    rows.extend(
                        conn.execute(
                            f"SELECT id, project FROM raw_events WHERE rowid IN ({ph}) AND deleted = 0 AND source = 'ai_chat'",
                            chunk,
                        ).fetchall()
                    )
            else:
                rows = conn.execute(
                    f"SELECT id, project FROM raw_events WHERE deleted = 0 AND source = 'ai_chat' AND {sess_expr} = ?",
                    (body.session_id,),
                ).fetchall()
        updated = 0
        projects: set[str] = set()
        for r in rows:
            rid = str(r["id"])
            try:
                store.update_raw_privacy(rid, body.tier)
                updated += 1
                if r["project"]:
                    projects.add(str(r["project"]))
            except Exception:
                continue
        _invalidate_ai_chat_cache(db_path)
        _invalidate_context_health_cache()
        for p in projects or {None}:
            _safe_sync_markdown(p)
        return {"ok": True, "session_id": body.session_id, "tier": body.tier, "updated": updated}

    @router.post("/api/channels/clipboard/star")
    def clipboard_toggle_star(body: ClipboardStarIn) -> dict[str, Any]:
        """Toggle local saved/starred status on a clipboard event (REC-274)."""
        now = now_ms()
        with store._tx(True) as conn:
            row = conn.execute(
                "SELECT id, event_json FROM raw_events WHERE id=? AND source='clipboard' AND deleted=0",
                (body.event_id,),
            ).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="Clipboard event not found")
            payload = json.loads(row["event_json"] or "{}")
            if not isinstance(payload, dict):
                payload = {}
            ctx = payload.setdefault("context", {})
            if not isinstance(ctx, dict):
                ctx = {}
                payload["context"] = ctx
            ctx["user_starred"] = bool(body.saved)
            ctx["is_saved"] = bool(body.saved)
            conn.execute(
                "UPDATE raw_events SET event_json=?, revision=revision+1, updated_at=? WHERE id=?",
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    now,
                    body.event_id,
                ),
            )
        return {
            "ok": True,
            "event_id": body.event_id,
            "is_saved": bool(body.saved),
            "user_starred": bool(body.saved),
        }

    @router.get("/api/channels/source/{source}/events")
    def source_raw_events(
        source: str,
        kind: str | None = None,
        sub: str | None = None,
        domain: str | None = None,
        project: str | None = None,
        q: str = "",
        privacy: str = "all",
        saved: str | None = None,
        board: str | None = None,
        days: int | None = None,
        limit: int = 80,
        focus_event_id: str | None = None,
    ) -> dict[str, Any]:
        """Unified event stream listing & rich aggregations for BOTH first-party & community non-IM connectors."""
        db_path = root / "hub.sqlite3"
        capped = max(1, min(int(limit), 200))
        if not db_path.is_file():
            return {
                "source": source,
                "total": 0,
                "shareable": 0,
                "local_only": 0,
                "by_kind": {},
                "by_sub": {},
                "stats": {},
                "items": [],
            }

        sub_expr_map = {
            "clipboard": "COALESCE(json_extract(event_json, '$.content.clip_type'), 'text')",
            "ai_chat": "COALESCE(json_extract(event_json, '$.context.provider'), '')",
            "browser": "COALESCE(json_extract(event_json, '$.context.browser'), '')",
            "window": "COALESCE(json_extract(event_json, '$.context.app_name'), '')",
            "voice": "COALESCE(json_extract(event_json, '$.context.asr_engine'), '')",
            "notes.obsidian": "COALESCE(json_extract(event_json, '$.context.vault'), '')",
            "dev.github": "COALESCE(json_extract(event_json, '$.context.repo'), '')",
            "dev.git": "COALESCE(json_extract(event_json, '$.context.repo'), '')",
            "dev.issues": "COALESCE(NULLIF(json_extract(event_json, '$.context.team'), ''), COALESCE(json_extract(event_json, '$.context.project'), ''))",
            "dev.linear": "COALESCE(NULLIF(json_extract(event_json, '$.context.team'), ''), COALESCE(json_extract(event_json, '$.context.project'), ''))",
            "dev.releases": "COALESCE(NULLIF(json_extract(event_json, '$.context.environment'), ''), COALESCE(json_extract(event_json, '$.context.repo'), ''))",
            "calendar.local": "COALESCE(NULLIF(json_extract(event_json, '$.context.calendar'), ''), COALESCE(json_extract(event_json, '$.context.list'), ''))",
            "tasks.things": "COALESCE(json_extract(event_json, '$.context.list'), '')",
            "email.local": "COALESCE(json_extract(event_json, '$.context.folder'), '')",
        }
        sub_expr = sub_expr_map.get(source)
        if not sub_expr and source.startswith("dev."):
            sub_expr = (
                "COALESCE("
                "NULLIF(json_extract(event_json, '$.context.repo'), ''), "
                "NULLIF(json_extract(event_json, '$.context.team'), ''), "
                "NULLIF(json_extract(event_json, '$.context.environment'), ''), "
                "COALESCE(json_extract(event_json, '$.context.project'), '')"
                ")"
            )
        cutoff_ms: int | None = None
        if days is not None and int(days) > 0:
            cutoff_ms = now_ms() - int(days) * 86_400_000
        clean_project = (project or "").strip()

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        stats: dict[str, Any] = {}
        try:
            base_where = ["deleted = 0", "source = ?"]
            base_params: list[Any] = [source]
            if cutoff_ms is not None:
                base_where.append("t_start >= ?")
                base_params.append(cutoff_ms)
            if clean_project:
                base_where.append("COALESCE(project, '') = ?")
                base_params.append(clean_project)
            base_sql = " AND ".join(base_where)

            tot_row = conn.execute(
                f"""SELECT COUNT(*) AS total,
                           SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                           SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only
                    FROM raw_events WHERE {base_sql}""",
                base_params,
            ).fetchone()
            by_kind = {
                str(r["kind"]): int(r["cnt"])
                for r in conn.execute(
                    f"SELECT kind, COUNT(*) AS cnt FROM raw_events WHERE {base_sql} GROUP BY kind ORDER BY cnt DESC",
                    base_params,
                ).fetchall()
            }
            by_sub: dict[str, int] = {}
            if sub_expr:
                for r in conn.execute(
                    f"SELECT {sub_expr} AS sval, COUNT(*) AS cnt FROM raw_events WHERE {base_sql} GROUP BY sval ORDER BY cnt DESC LIMIT 12",
                    base_params,
                ).fetchall():
                    sv = str(r["sval"] or "").strip()
                    if sv:
                        by_sub[sv] = int(r["cnt"])

            # Rich source-specific SQLite aggregations for purpose-built native UIs
            if source == "window":
                dwell_expr = "COALESCE(CAST(json_extract(event_json, '$.context.active_dwell_ms') AS INTEGER), CAST(json_extract(event_json, '$.context.dwell_ms') AS INTEGER), MAX(0, COALESCE(t_end, t_start) - t_start))"
                idle_expr = "COALESCE(CAST(json_extract(event_json, '$.context.idle_ms') AS INTEGER), 0)"
                win_rows = conn.execute(
                    f"""SELECT COALESCE(NULLIF(json_extract(event_json, '$.context.app_name'), ''), title) AS app_name,
                               t_start,
                               t_end,
                               {dwell_expr} AS dwell_ms,
                               {idle_expr} AS idle_ms,
                               privacy_tier,
                               CASE WHEN COALESCE(TRIM(json_extract(event_json, '$.context.window_title')), '') != '' THEN 1 ELSE 0 END AS has_title,
                               CASE WHEN COALESCE(TRIM(json_extract(event_json, '$.context.document_name')), '') != '' THEN 1 ELSE 0 END AS has_doc
                        FROM raw_events WHERE {base_sql}""",
                    base_params,
                ).fetchall()
                all_intervals: list[tuple[int, int]] = []
                per_app: dict[str, dict[str, Any]] = {}
                raw_dwell_sum = 0
                active_dwell_sum = 0
                idle_sum = 0
                titled_count = 0
                doc_count = 0
                for wr in win_rows:
                    app = str(wr["app_name"] or "Unknown").strip() or "Unknown"
                    t_s = int(wr["t_start"] or 0)
                    dwell = max(0, min(int(wr["dwell_ms"] or 0), 43_200_000))
                    idle_v = max(0, min(int(wr["idle_ms"] or 0), 43_200_000))
                    t_e_raw = int(wr["t_end"] or 0)
                    t_e = t_e_raw if t_e_raw > t_s and (t_e_raw - t_s) <= 43_200_000 else t_s + dwell
                    raw_dwell_sum += max(0, t_e - t_s)
                    active_dwell_sum += dwell
                    idle_sum += idle_v
                    if int(wr["has_title"] or 0):
                        titled_count += 1
                    if int(wr["has_doc"] or 0):
                        doc_count += 1
                    if t_e > t_s:
                        all_intervals.append((t_s, t_e))
                    slot = per_app.setdefault(
                        app,
                        {
                            "intervals": [],
                            "sessions": 0,
                            "shareable_count": 0,
                            "local_only_count": 0,
                            "last_t_start": 0,
                        },
                    )
                    slot["sessions"] += 1
                    if str(wr["privacy_tier"] or "local_only") == "local_only":
                        slot["local_only_count"] += 1
                    else:
                        slot["shareable_count"] += 1
                    if t_s > slot["last_t_start"]:
                        slot["last_t_start"] = t_s
                    if t_e > t_s:
                        slot["intervals"].append((t_s, t_e))

                total_dwell_ms, deep_sessions = _merge_intervals_ms(all_intervals)
                total_active_dwell_ms = min(total_dwell_ms, active_dwell_sum) if total_dwell_ms > 0 else 0
                by_app_list: list[dict[str, Any]] = []
                for app_name, slot in per_app.items():
                    app_dwell_ms, _ = _merge_intervals_ms(slot["intervals"])
                    by_app_list.append(
                        {
                            "app_name": app_name,
                            "dwell_ms": app_dwell_ms,
                            "sessions": slot["sessions"],
                            "shareable_count": slot["shareable_count"],
                            "local_only_count": slot["local_only_count"],
                            "last_t_start": slot["last_t_start"],
                        }
                    )
                by_app_list.sort(key=lambda x: (-x["dwell_ms"], -x["sessions"]))
                stats = {
                    "sessions": len(win_rows),
                    "total_dwell_ms": total_dwell_ms,
                    "total_active_dwell_ms": total_active_dwell_ms,
                    "total_idle_ms": idle_sum,
                    "deduped_overlap_ms": max(0, raw_dwell_sum - total_dwell_ms),
                    "deep_sessions": deep_sessions,
                    "titled_count": titled_count,
                    "with_document_count": doc_count,
                    "app_count": len(per_app),
                    "by_app": by_app_list[:12],
                }
            elif source == "browser":
                dom_rows = conn.execute(
                    f"""SELECT COALESCE(json_extract(event_json, '$.context.domain'), '') AS domain,
                               COUNT(*) AS cnt
                        FROM raw_events WHERE {base_sql}
                        GROUP BY domain
                        HAVING domain != ''
                        ORDER BY cnt DESC
                        LIMIT 10""",
                    base_params,
                ).fetchall()
                stats = {
                    "top_domains": [{"domain": str(dr["domain"]), "count": int(dr["cnt"])} for dr in dom_rows],
                }
            elif source == "voice":
                verified_case = """CASE
                    WHEN LOWER(COALESCE(NULLIF(json_extract(event_json, '$.context.transcript_status'), ''), NULLIF(json_extract(event_json, '$.context.verification_status'), ''), '')) = 'human_verified' THEN 1
                    WHEN LOWER(COALESCE(NULLIF(json_extract(event_json, '$.context.transcript_status'), ''), NULLIF(json_extract(event_json, '$.context.verification_status'), ''), '')) = 'machine_asr' THEN 0
                    WHEN LOWER(COALESCE(json_extract(event_json, '$.context.asr_engine'), '')) IN ('manual_import', 'human', 'human_verified')
                         OR connector = 'record-for-agent/manual-import'
                         OR json_extract(event_json, '$.context.human_verified') = 1 THEN 1
                    ELSE 0
                END"""
                dur_row = conn.execute(
                    f"""SELECT SUM(
                                   CASE
                                       WHEN COALESCE(CAST(json_extract(event_json, '$.context.duration_seconds') AS REAL), 0.0) > 0.0
                                           THEN CAST(json_extract(event_json, '$.context.duration_seconds') AS REAL)
                                       WHEN t_end > t_start
                                           THEN (t_end - t_start) / 1000.0
                                       ELSE 0.0
                                   END
                               ) AS total_sec,
                               COUNT(*) AS cnt,
                               SUM({verified_case}) AS verified_count
                        FROM raw_events WHERE {base_sql}""",
                    base_params,
                ).fetchone()
                rec_cnt = int((dur_row["cnt"] if dur_row else 0) or 0)
                ver_cnt = int((dur_row["verified_count"] if dur_row else 0) or 0)
                stats = {
                    "total_duration_seconds": round(float((dur_row["total_sec"] if dur_row else 0.0) or 0.0), 1),
                    "recording_count": rec_cnt,
                    "verified_count": ver_cnt,
                    "asr_count": max(0, rec_cnt - ver_cnt),
                }
            elif source == "clipboard":
                boards_json_expr = (
                    "CASE WHEN json_type(event_json, '$.context.shelf_boards') = 'array' "
                    "THEN json_extract(event_json, '$.context.shelf_boards') ELSE '[]' END"
                )
                saved_sql_expr = f"""(
                    CASE
                        WHEN json_extract(event_json, '$.context.user_starred') IS NOT NULL
                            THEN CASE WHEN json_extract(event_json, '$.context.user_starred') IN (1, 'true', 'True') THEN 1 ELSE 0 END
                        WHEN json_extract(event_json, '$.context.is_saved') IN (1, 'true', 'True')
                            OR json_extract(event_json, '$.context.pinned') IN (1, 'true', 'True')
                            OR COALESCE(json_array_length({boards_json_expr}), 0) > 0
                            THEN 1
                        ELSE 0
                    END
                )"""
                clip_cnt_row = conn.execute(
                    f"""SELECT COUNT(*) AS total_cnt,
                               SUM({saved_sql_expr}) AS saved_cnt
                        FROM raw_events WHERE {base_sql}""",
                    base_params,
                ).fetchone()
                clip_total = int((clip_cnt_row["total_cnt"] if clip_cnt_row else 0) or 0)
                clip_saved = int((clip_cnt_row["saved_cnt"] if clip_cnt_row else 0) or 0)
                clip_boards: dict[str, int] = {}
                for br in conn.execute(
                    f"""SELECT je.value AS board_name, COUNT(*) AS cnt
                        FROM raw_events, json_each({boards_json_expr}) AS je
                        WHERE {base_sql} AND {saved_sql_expr} = 1
                          AND je.value IS NOT NULL AND TRIM(CAST(je.value AS TEXT)) != ''
                        GROUP BY board_name
                        ORDER BY cnt DESC
                        LIMIT 20""",
                    base_params,
                ).fetchall():
                    bname = str(br["board_name"] or "").strip()
                    if bname:
                        clip_boards[bname] = int(br["cnt"])
                raw_saved_mode = str(saved or "").strip().lower()
                focus_saved_override: str | None = None
                clean_focus_check = (focus_event_id or "").strip()
                if clean_focus_check and raw_saved_mode in {"", "auto"}:
                    focus_state_row = conn.execute(
                        f"SELECT {saved_sql_expr} AS is_sv FROM raw_events WHERE id=? AND source='clipboard' AND deleted=0 LIMIT 1",
                        (clean_focus_check,),
                    ).fetchone()
                    if focus_state_row is not None:
                        focus_saved_override = "saved" if int(focus_state_row["is_sv"] or 0) == 1 else "history"
                resolved_tab = (
                    raw_saved_mode
                    if raw_saved_mode in {"saved", "history"}
                    else (focus_saved_override or ("saved" if clip_saved > 0 else "history"))
                )
                stats = {
                    "saved_count": clip_saved,
                    "history_count": max(0, clip_total - clip_saved),
                    "boards": clip_boards,
                    "resolved_tab": resolved_tab,
                }

            clauses = list(base_where)
            params: list[Any] = list(base_params)
            if source == "clipboard":
                req_saved = str(saved or "").strip().lower()
                eff_saved = stats.get("resolved_tab") if req_saved == "auto" else req_saved
                if eff_saved == "saved":
                    clauses.append(f"{saved_sql_expr} = 1")
                elif eff_saved == "history":
                    clauses.append(f"{saved_sql_expr} = 0")
                clean_board = (board or "").strip()
                if clean_board and clean_board != "all":
                    clauses.append(
                        f"EXISTS (SELECT 1 FROM json_each({boards_json_expr}) WHERE value = ?)"
                    )
                    params.append(clean_board)
            if kind and kind != "all":
                clauses.append("kind = ?")
                params.append(kind)
            if sub and sub != "all" and sub_expr:
                clauses.append(f"{sub_expr} = ?")
                params.append(sub)
            clean_domain = (domain or "").strip()
            if clean_domain:
                clauses.append("COALESCE(json_extract(event_json, '$.context.domain'), '') = ?")
                params.append(clean_domain)
            if privacy == "shareable":
                clauses.append("privacy_tier != 'local_only'")
            elif privacy == "local_only":
                clauses.append("privacy_tier = 'local_only'")
            clean_q = q.strip()
            if clean_q:
                like = f"%{clean_q}%"
                clauses.append("(title LIKE ? OR body_text LIKE ? OR actor LIKE ? OR COALESCE(project, '') LIKE ? OR COALESCE(json_extract(event_json, '$.context.domain'), '') LIKE ?)")
                params.extend([like, like, like, like, like])
            params.append(capped)
            rows = list(
                conn.execute(
                    f"""SELECT id, source, kind, connector, actor, project, privacy_tier, t_start, t_end,
                               title, body_text, body_blob_sha256, body_char_len, event_json
                        FROM raw_events
                        WHERE {' AND '.join(clauses)}
                        ORDER BY t_start DESC
                        LIMIT ?""",
                    params,
                ).fetchall()
            )
            clean_focus_eid = (focus_event_id or "").strip()
            if clean_focus_eid and not any(str(r["id"]) == clean_focus_eid for r in rows):
                focus_row = conn.execute(
                    """SELECT id, source, kind, connector, actor, project, privacy_tier, t_start, t_end,
                              title, body_text, body_blob_sha256, body_char_len, event_json
                       FROM raw_events
                       WHERE id = ? AND source = ? AND deleted = 0
                       LIMIT 1""",
                    (clean_focus_eid, source),
                ).fetchone()
                if focus_row is not None and (
                    privacy == "all"
                    or (privacy == "shareable" and focus_row["privacy_tier"] != "local_only")
                    or (privacy == "local_only" and focus_row["privacy_tier"] == "local_only")
                ):
                    if len(rows) >= capped:
                        rows = [focus_row, *rows[: max(0, capped - 1)]]
                    else:
                        rows = [focus_row, *rows]
            derived_map = fetch_derived_artifact_counts(conn, [str(r["id"]) for r in rows])
            visits = {}
            if source == "browser" and privacy == "all":
                pages = []
                for row in rows:
                    if row["kind"] in (
                        "page_read", "link_follow", "feed_reaction", "object_action", "media_progress", "bookmark_change",
                    ):
                        try:
                            page = json.loads(row["event_json"] or "{}")
                        except (ValueError, TypeError):
                            continue
                        if isinstance(page, dict):
                            pages.append(page)
                visits = owner_visit_details(conn, pages)
        finally:
            conn.close()

        items: list[dict[str, Any]] = []
        for r in rows:
            try:
                ev = json.loads(r["event_json"] or "{}")
            except json.JSONDecodeError:
                ev = {}
            content = ev.get("content") if isinstance(ev, dict) and isinstance(ev.get("content"), dict) else {}
            ctx = ev.get("context") if isinstance(ev, dict) and isinstance(ev.get("context"), dict) else {}
            t_start = int(r["t_start"] or 0)
            t_end = int(r["t_end"] or 0) if r["t_end"] else 0
            text_body = str(content.get("text") or content.get("transcript") or r["body_text"] or "").strip()
            title_val = str(r["title"] or content.get("title") or ctx.get("window_title") or "").strip()
            if not title_val:
                title_val = text_body.splitlines()[0][:72] if text_body else f"{r['source']} · {r['kind']}"
            rid = str(r["id"])
            dc = derived_map.get(rid)
            ev_prov = ev.get("provenance") if isinstance(ev, dict) and isinstance(ev.get("provenance"), dict) else {}
            if not ev_prov.get("connector") and r["connector"]:
                ev_prov = {**ev_prov, "connector": str(r["connector"])}
            tv = classify_transcript_verification(
                str(r["source"] or ""),
                ctx,
                ev_prov,
                kind=str(r["kind"] or ""),
            )
            item_out: dict[str, Any] = {
                "id": rid,
                "source": str(r["source"]),
                "kind": str(r["kind"]),
                "connector": str(r["connector"] or ""),
                "title": title_val,
                "body_text": text_body,
                "body_truncated": bool(r["body_blob_sha256"]),
                "body_char_len": int(r["body_char_len"] or len(text_body)),
                "actor": str(r["actor"] or ""),
                "project": r["project"],
                "privacy_tier": str(r["privacy_tier"] or "local_only"),
                "t_start": t_start,
                "t_end": t_end,
                "url": str(content.get("url_norm") or content.get("url") or ctx.get("url") or "").strip(),
                "domain": str(ctx.get("domain") or "").strip(),
                "browser": str(ctx.get("browser") or "").strip(),
                "clip_type": str(content.get("clip_type") or "").strip(),
                "has_image": bool(content.get("has_image")),
                "app_name": str(ctx.get("app_name") or "").strip(),
                "app_bundle": str(ctx.get("app_bundle") or "").strip(),
                "dwell_ms": int(ctx.get("dwell_ms") or (max(0, t_end - t_start) if t_end > t_start else 0)),
                "duration_seconds": float(ctx.get("duration_seconds") or (max(0, t_end - t_start) / 1000.0 if t_end > t_start else 0.0)),
                "asr_engine": str(ctx.get("asr_engine") or "").strip(),
                "recording_group_id": str(ctx.get("recording_group_id") or "").strip(),
                "spans": content.get("spans") if isinstance(content.get("spans"), list) else [],
                "provider": str(ctx.get("provider") or "").strip(),
                "role": str(content.get("role") or ctx.get("role") or "").strip(),
                "tags": content.get("tags") if isinstance(content.get("tags"), list) else [],
                "context": ctx,
                "derived_count": dc["derived_count"] if dc else 0,
                "derived_memory_count": dc["derived_memory_count"] if dc else 0,
                "derived_decision_count": dc["derived_decision_count"] if dc else 0,
            }
            if str(r["source"]) == "browser":
                evidence = browser_evidence(ev)
                item_out["browser_evidence"] = evidence
                details = visits.get(ev_prov.get("source_id"), {})
                item_out["local_visit"] = details
                item_out["title"], item_out["url"] = owner_browser_target(
                    r["kind"], content, ctx, details, item_out["title"], item_out["url"],
                )
                if r["kind"] == "bookmark":
                    item_out["bookmark_folder"] = ctx.get("folder")
                item_out["dwell_ms"] = display_dwell(evidence, details)
                item_out["duration_seconds"] = item_out["dwell_ms"] / 1000
            if str(r["source"]) == "clipboard":
                raw_boards = ctx.get("shelf_boards") if isinstance(ctx.get("shelf_boards"), list) else []
                clean_boards = [str(b).strip() for b in raw_boards if str(b or "").strip()]
                user_starred = ctx.get("user_starred")
                is_pinned = bool(ctx.get("pinned"))
                if user_starred is not None:
                    is_saved_item = bool(user_starred)
                else:
                    is_saved_item = bool(ctx.get("is_saved") or is_pinned or clean_boards)
                item_out["is_saved"] = is_saved_item
                item_out["pinned"] = is_pinned
                item_out["user_starred"] = bool(user_starred) if user_starred is not None else None
                item_out["shelf_boards"] = clean_boards
            if tv is not None:
                item_out["transcript_status"] = tv["status"]
                item_out["transcript_status_label"] = tv["label"]
                item_out["verified_at_ms"] = tv["verified_at_ms"]
                if str(ctx.get("raw_asr_transcript") or "").strip():
                    item_out["raw_asr_transcript"] = str(ctx.get("raw_asr_transcript"))
            items.append(item_out)
        return {
            "source": source,
            "total": int((tot_row["total"] if tot_row else 0) or 0),
            "shareable": int((tot_row["shareable"] if tot_row else 0) or 0),
            "local_only": int((tot_row["local_only"] if tot_row else 0) or 0),
            "by_kind": by_kind,
            "by_sub": by_sub,
            "stats": stats,
            "items": items,
        }

    @router.post("/api/plugins/pack")
    def plugins_pack(body: PluginPackIn) -> dict[str, Any]:
        try:
            return plugin_mgr.pack_plugin_dir(
                Path(body.dir_path),
                Path(body.out_dir) if body.out_dir else None,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/scaffold")
    def plugins_scaffold(body: PluginScaffoldIn) -> dict[str, Any]:
        try:
            return plugin_mgr.scaffold_plugin(
                Path(body.target_dir),
                plugin_id=body.plugin_id,
                name=body.name,
                source_namespace=body.source_namespace,
                author=body.author,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/plugins/registries")
    def plugins_list_registries() -> dict[str, Any]:
        return {
            "registries": plugin_mgr.list_registries(),
            "suggested_registries": plugin_mgr.suggested_registries(),
        }

    @router.post("/api/plugins/registries")
    def plugins_add_registry(body: PluginRegistryIn) -> dict[str, Any]:
        try:
            return plugin_mgr.add_registry(body.url, name=body.name)
        except RegistryUpstreamError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/plugins/registries")
    def plugins_remove_registry(url: str) -> dict[str, Any]:
        return plugin_mgr.remove_registry(url)

    @router.get("/api/plugins/registries/catalog")
    def plugins_registry_catalog(url: str, refresh: bool = False) -> dict[str, Any]:
        try:
            return plugin_mgr.fetch_registry_catalog(url, force_refresh=refresh)
        except RegistryUpstreamError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/{plugin_id}/enable")
    def plugins_set_enabled(plugin_id: str, body: PluginEnableIn) -> dict[str, Any]:
        try:
            pl = plugin_mgr.set_enabled(plugin_id, body.enabled)
            _invalidate_plugin_caches(invalidate_procs=True)
            return {"ok": True, "plugin": pl}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/{plugin_id}/privacy")
    def plugins_set_privacy(plugin_id: str, body: PluginPrivacyIn) -> dict[str, Any]:
        """Single-source-of-truth plugin privacy toggle: override state + privacy_rules + optional backfill."""
        try:
            pdir = plugin_mgr._plugin_dir(plugin_id)
            manifest = plugin_mgr._load_manifest(pdir)
            pl = plugin_mgr.set_plugin_privacy_override(plugin_id, body.privacy_tier)
            if any(f.key == "default_privacy_tier" for f in manifest.settings_schema):
                plugin_mgr.save_config(plugin_id, {"default_privacy_tier": body.privacy_tier})
                pl = plugin_mgr.get_plugin(plugin_id)
            rule = store.upsert_privacy_rule(
                PrivacyRuleIn(
                    scope="source",
                    match_value=manifest.source_namespace,
                    default_tier=body.privacy_tier,
                    priority=10,
                    description=f"Plugin privacy override for {manifest.id}",
                )
            )
            updated_events = 0
            if body.apply_existing:
                with store._tx(False) as conn:
                    rows = conn.execute(
                        """SELECT id, title, body_text, privacy_tier, event_json
                           FROM raw_events
                           WHERE deleted = 0 AND source = ? AND privacy_tier != ?""",
                        (manifest.source_namespace, body.privacy_tier),
                    ).fetchall()
                target_ids = [
                    str(r["id"])
                    for r in rows
                    if body.privacy_tier == "local_only"
                    or not _raw_row_has_secret_lock(
                        r, include_individual=r["privacy_tier"] != "shareable",
                    )
                ]
                if target_ids:
                    with store.batch_write():
                        for rid in target_ids:
                            store.update_raw_privacy(rid, body.privacy_tier)
                            updated_events += 1
                    _safe_sync_markdown(None)
            _invalidate_plugin_caches()
            _invalidate_known_sessions_cache(clear_global=True)
            _invalidate_ai_chat_cache(root / "hub.sqlite3")
            _invalidate_connector_feeds_cache(root / "hub.sqlite3")
            with channels_ro_db["state_lock"]:
                channels_ro_db["cache_key"] = None
                channels_ro_db["inv_key"] = None
                channels_ro_db["im_by_key_sig"] = None
            _invalidate_inventory_cache(
                sources={manifest.source_namespace},
                updated_sources={manifest.source_namespace},
                has_updates_or_deletes=True,
            )
            _invalidate_pulse_cache(
                sources={manifest.source_namespace},
                updated_sources={manifest.source_namespace},
                has_updates_or_deletes=True,
            )
            pl = plugin_mgr.get_plugin(plugin_id)
            return {
                "ok": True,
                "plugin": pl,
                "rule": rule,
                "updated_events": updated_events,
            }
        except sqlite3.OperationalError:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/api/plugins/{plugin_id}")
    def plugins_uninstall(plugin_id: str) -> dict[str, Any]:
        try:
            res = plugin_mgr.uninstall_plugin(plugin_id)
            _invalidate_plugin_caches(invalidate_procs=True)
            return res
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/plugins/{plugin_id}/config")
    def plugins_get_config(plugin_id: str) -> dict[str, Any]:
        try:
            cfg = plugin_mgr.get_config(plugin_id)
            return {"ok": True, "plugin_id": plugin_id, "config": cfg}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/{plugin_id}/config")
    def plugins_save_config(plugin_id: str, body: PluginConfigIn) -> dict[str, Any]:
        try:
            pdir = plugin_mgr._plugin_dir(plugin_id)
            manifest = plugin_mgr._load_manifest(pdir)
            saved = plugin_mgr.save_config(plugin_id, body.config)
            raw_tier = str((body.config or {}).get("default_privacy_tier") or "").strip().lower()
            if raw_tier in _VALID_PRIVACY_TIERS:
                plugin_mgr.set_plugin_privacy_override(plugin_id, raw_tier)  # type: ignore[arg-type]
                store.upsert_privacy_rule(
                    PrivacyRuleIn(
                        scope="source",
                        match_value=manifest.source_namespace,
                        default_tier=raw_tier,  # type: ignore[arg-type]
                        priority=10,
                        description=f"Plugin config privacy override for {manifest.id}",
                    )
                )
            _invalidate_plugin_caches()
            return {"ok": True, "plugin_id": plugin_id, "config": saved}
        except sqlite3.OperationalError:
            raise
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/{plugin_id}/daemon/start")
    def plugins_daemon_start(plugin_id: str, request: Request) -> dict[str, Any]:
        try:
            res = plugin_mgr.start_daemon(plugin_id, workbench_url=_resolve_workbench_url(request))
            _invalidate_plugin_caches(invalidate_procs=True)
            return res
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/{plugin_id}/daemon/stop")
    def plugins_daemon_stop(plugin_id: str) -> dict[str, Any]:
        try:
            res = plugin_mgr.stop_daemon(plugin_id)
            _invalidate_plugin_caches(invalidate_procs=True)
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/plugins/{plugin_id}/action/{action_id}")
    def plugins_run_action(plugin_id: str, action_id: str, request: Request) -> dict[str, Any]:
        try:
            res = plugin_mgr.run_action(plugin_id, action_id, workbench_url=_resolve_workbench_url(request))
            _invalidate_plugin_caches()
            action_src: str | None = None
            action_is_im = True
            with contextlib.suppress(Exception):
                act_manifest = plugin_mgr._load_manifest(plugin_mgr._plugin_dir(plugin_id))
                action_src = str(act_manifest.source_namespace)
                cached_im = _get_cached_im_sources()
                action_is_im = (
                    (action_src in cached_im)
                    or ("im_threads" in (act_manifest.ui_views or []))
                    or (not cached_im)
                )
            if action_is_im:
                _invalidate_known_sessions_cache(clear_global=True)
            _invalidate_connector_feeds_cache(root / "hub.sqlite3")
            with channels_ro_db["state_lock"]:
                channels_ro_db["cache_key"] = None
                channels_ro_db["inv_key"] = None
                channels_ro_db["im_by_key_sig"] = None
            if action_src:
                _invalidate_inventory_cache(
                    sources={action_src},
                    updated_sources={action_src},
                    has_updates_or_deletes=True,
                )
                _invalidate_pulse_cache(
                    sources={action_src},
                    updated_sources={action_src},
                    has_updates_or_deletes=True,
                )
            else:
                _invalidate_inventory_cache(sources=None, has_updates_or_deletes=True)
                _invalidate_pulse_cache(sources=None, has_updates_or_deletes=True)
            return res
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    router.vault_store = vault  # type: ignore[attr-defined]
    router.vault_broker = broker  # type: ignore[attr-defined]
    router.warehouse_cache = warehouse_cache  # type: ignore[attr-defined]
    router.schedule_warehouse_warmup = _schedule_warehouse_warmup  # type: ignore[attr-defined]
    router.shutdown_background_tasks = _shutdown_background_tasks  # type: ignore[attr-defined]
    return router
