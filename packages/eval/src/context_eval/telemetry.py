"""Privacy-compliant opt-in Experience Improvement Program telemetry & scrubbed error reporting (REC-269 / REC-295).

Hard privacy invariants:
- Fail-closed default: disabled until the user explicitly opts in (`enabled=True`).
- Zero hardware/account/username hashing: `install_id` is a random local UUIDv4 generated
  only upon opt-in and rotatable or erasable at any time.
- Respects `DO_NOT_TRACK=1`, `RAWMEMORY_TELEMETRY_DISABLED=1`, and `PYTEST_CURRENT_TEST` unconditionally.
- Dual fine-grained sub-toggles (`usage_stats` & `auto_error_reports`), both enabled on opt-in
  and independently controllable afterward.
- Strict allowlisted numeric/enum daily heartbeat (`rm-telemetry/v1`) AND strictly scrubbed,
  deduplicated, rate-limited error/crash stack reports (`rm-telemetry-error/v1`, <= 16 KiB).
- Mandatory full scrubbing red line: even if local `local_verbose=True`, outbound error reports
  ALWAYS strip `raw_path`, `q_params`, home paths, OS usernames, emails, API tokens/Bearer/KV
  secrets, non-loopback IPs, external URLs, memory/chat prose, Vault data, and third-party
  plugin/connector names (normalized to `"connector"`).
- Full local plaintext JSON previews (`GET /api/v1/telemetry/status?preview=1`) show both usage
  stats and scrubbed error stack samples.
- Strictly non-blocking daemon threads with silent backoff on offline/network errors.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from context_hub.atomic_io import atomic_write_json, read_json_dict_safe
from context_hub.diagnostics_log import (
    BUILTIN_SAFE_CONNECTOR_NAMES,
    DiagnosticsLogger,
    _scrub_event_for_export,
    collect_recent_macos_crash_reports,
    normalize_api_path,
    package_version,
    read_mcp_daily_counters,
    read_recent_diagnostics,
    scrub_diagnostic_text,
    scrub_stack_text,
    scrub_third_party_connector_names,
)

from .agent_connect import get_agents_connect_status

DEFAULT_TELEMETRY_URL = "https://rawmemory.app/api/telemetry/daily"
DEFAULT_TELEMETRY_ERRORS_URL = "https://rawmemory.app/api/telemetry/errors"
TELEMETRY_CONFIG_FILENAME = "telemetry_config.json"
TELEMETRY_ERROR_LEDGER_FILENAME = "telemetry_error_ledger.json"

MAX_ERRORS_PER_BATCH = 10
MAX_UNIQUE_SIGNATURES_PER_DAY = 20
MAX_ERROR_PAYLOAD_BYTES = 16384
SIGNATURE_DEDUP_WINDOW_MS = 24 * 60 * 60 * 1000
CLIENT_ERROR_RATE_LIMIT_PER_MIN = 30

_ALLOW_SOURCES = frozenset({
    "ai_chat",
    "browser",
    "clipboard",
    "window",
    "audio",
    "calendar",
    "obsidian",
    "github",
    "notes",
    "connector",
    "manual",
})
_ALLOW_AGENTS = frozenset({
    "claude_code",
    "codex",
    "antigravity",
    "cursor",
    "windsurf",
    "gemini_cli",
    "opencode",
    "workbuddy",
    "deepseek_harness",
    "qclaw",
    "claude_desktop",
    "vscode",
    "zed",
    "other",
})
_ALLOW_HOST_MODES = frozenset({"app-owned", "launchagent", "standalone", "cli", "unknown"})
_ALLOW_OS = frozenset({"Darwin", "Linux", "Windows"})
_ALLOW_ARCH = frozenset({"arm64", "x86_64", "aarch64", "amd64"})
_ALLOW_ERROR_COMPONENTS = frozenset({
    "workbench",
    "frontend",
    "collector",
    "mcp",
    "dream",
    "native",
    "vault",
    "hub",
    "unknown",
})
_ALLOW_ERROR_SEVERITIES = frozenset({"error", "critical"})
_ALLOW_BUILTIN_CHANNELS = frozenset({
    "status",
    "warehouse-summary",
    "reveal-path",
    "browser",
    "voice",
    "audio",
    "ai_chat",
    "clipboard",
    "calendar",
    "focus",
    "chat",
    "obsidian",
    "github",
    "notes",
    "connector",
})
_UPLOADABLE_DIAG_EVENTS = frozenset({
    "http_exception",
    "http_5xx",
    "http_500",
    "window_error",
    "js_uncaught_error",
    "unhandled_rejection",
    "js_unhandled_rejection",
    "fetch_error",
    "collector_error",
    "mcp_tool_exception",
    "mcp_error",
    "autodream_failed",
    "autodream_runtime_error",
    "autodream_exception",
    "dream_error",
    "uncaught_nsexception",
    "macos_crash",
    "webview_terminated",
    "webview_process_terminated",
    "native_fatal_error",
    "owned_process_crash",
})

_FILE_URI_RE = re.compile(r"file://[^\s\"'<>)\]]+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_PROSE_KV_RE = re.compile(
    r"([\"']?\b(?:query|quote|text|content|body|title|memory|transcript|prompt|message_text|snippet|vault_value|field_value)\b[\"']?\s*[:=]\s*)(?!<REDACTED(?:_TEXT)?>)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s\"',;&}\]]+)",
    re.IGNORECASE,
)
_LONG_QUOTED_RE = re.compile(r"([\"'])([^\"'\n]{48,})\1")
_SAFE_CODE_PATH_RE = re.compile(
    r"(?:context_hub/|context_eval/|context_collectors/|context_vault/|/assets/[A-Za-z0-9_.-]+\.js|RawMemoryApp)",
    re.IGNORECASE,
)
_ERROR_TYPE_PREFIX_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Fault|Crash|Failure|Timeout))\b")
_VAULT_FRAME_LINE_RE = re.compile(
    r"^(?:File\s+\"|at\s+|.*:\d+:[A-Za-z0-9_<>.]+|<handled by |.+ · .+)",
)

_SEND_LOCK = threading.Lock()
_IN_FLIGHT_KEYS: set[str] = set()
_LAST_CHECK_MONO: dict[str, float] = {}
_CHECK_COOLDOWN_S = 60.0

_ERROR_SEND_LOCK = threading.Lock()
_ERROR_IN_FLIGHT_KEYS: set[str] = set()
_ERROR_LAST_CHECK_MONO: dict[str, float] = {}
_ERROR_CHECK_COOLDOWN_S = 30.0

_CONFIG_LOCK = threading.RLock()
_ERROR_LEDGER_LOCK = threading.RLock()


class TelemetryConfigPatchIn(BaseModel):
    enabled: bool | None = None
    usage_stats: bool | None = None
    auto_error_reports: bool | None = None
    invite_dismissed: bool | None = None
    reset_id: bool = False
    send_now: bool = False


class TelemetryClientErrorIn(BaseModel):
    component: str = Field(default="frontend", max_length=32)
    event: str = Field(default="js_uncaught_error", max_length=64)
    severity: Literal["error", "critical"] = "error"
    error_type: str = Field(default="", max_length=80)
    message: str = Field(min_length=1, max_length=1000)
    route: str = Field(default="", max_length=240)
    status: int | None = Field(default=None, ge=0, le=599)
    stack: str = Field(default="", max_length=4000)
    source: str = Field(default="", max_length=240)
    lineno: int | None = None
    colno: int | None = None
    tab: str = Field(default="", max_length=64)
    already_recorded: bool = False


def telemetry_config_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / TELEMETRY_CONFIG_FILENAME


def telemetry_error_ledger_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / TELEMETRY_ERROR_LEDGER_FILENAME


def resolve_telemetry_errors_url(endpoint_url: str | None = None) -> str:
    """Resolve `/api/telemetry/errors` URL, deriving sibling path from `RAWMEMORY_TELEMETRY_URL` if set."""
    explicit = str(endpoint_url or "").strip()
    if explicit:
        return explicit
    env_err = os.environ.get("RAWMEMORY_TELEMETRY_ERRORS_URL", "").strip()
    if env_err:
        return env_err
    env_daily = os.environ.get("RAWMEMORY_TELEMETRY_URL", "").strip().rstrip("/")
    if env_daily.endswith("/api/telemetry/daily"):
        return env_daily[: -len("/api/telemetry/daily")] + "/api/telemetry/errors"
    return DEFAULT_TELEMETRY_ERRORS_URL


def _has_explicit_error_test_endpoint(endpoint_url: str | None = None) -> bool:
    if str(endpoint_url or "").strip():
        return True
    if os.environ.get("RAWMEMORY_TELEMETRY_ERRORS_URL", "").strip():
        return True
    env_daily = os.environ.get("RAWMEMORY_TELEMETRY_URL", "").strip().rstrip("/")
    return env_daily.endswith("/api/telemetry/daily")


def is_telemetry_env_disabled() -> bool:
    for key in ("RAWMEMORY_TELEMETRY_DISABLED", "DO_NOT_TRACK"):
        raw = os.environ.get(key, "").strip().lower()
        if raw in {"1", "true", "yes", "on"}:
            return True
    return False


def _utc_today_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_iso_utc(raw_ts: Any, fallback_iso: str) -> str:
    s = str(raw_ts or "").strip()
    if not s:
        return fallback_iso
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)}T{m.group(2)}Z"
    return fallback_iso


def _day_start_ms_utc(day_str: str) -> int:
    dt = datetime.strptime(day_str, "%Y-%m-%d").replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _valid_uuid4(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    try:
        u = uuid.UUID(s)
        return str(u) if u.version == 4 else ""
    except ValueError:
        return ""


def _default_telemetry_config(*, corrupt: bool = False) -> dict[str, Any]:
    return {
        "enabled": False,
        "usage_stats": False,
        "auto_error_reports": False,
        "decided": False,
        "invite_dismissed": False,
        "install_id": "",
        "install_cohort_day": "",
        "last_sent_day": "",
        "last_sent_at_ms": 0,
        "last_status": "corrupt_reset" if corrupt else "",
        "last_error_sent_at_ms": 0,
        "last_error_status": "corrupt_reset" if corrupt else "",
    }


def load_telemetry_config(data_dir: Path) -> dict[str, Any]:
    """Read telemetry_config.json atomically and fail closed on missing or corrupt JSON."""
    path = telemetry_config_path(data_dir)
    with _CONFIG_LOCK:
        raw, corrupt = read_json_dict_safe(path)
    if corrupt or not isinstance(raw, dict):
        return _default_telemetry_config(corrupt=bool(corrupt))
    enabled = raw.get("enabled") is True
    # Backward compat: opted-in configs created before REC-295 lack sub-toggle keys -> default True when enabled.
    usage_stats = (raw.get("usage_stats") is not False) if enabled else (raw.get("usage_stats") is True)
    auto_error_reports = (
        (raw.get("auto_error_reports") is not False)
        if enabled
        else (raw.get("auto_error_reports") is True)
    )
    return {
        "enabled": enabled,
        "usage_stats": usage_stats,
        "auto_error_reports": auto_error_reports,
        "decided": raw.get("decided") is True,
        "invite_dismissed": raw.get("invite_dismissed") is True,
        "install_id": _valid_uuid4(raw.get("install_id")),
        "install_cohort_day": str(raw.get("install_cohort_day") or "").strip()[:10],
        "last_sent_day": str(raw.get("last_sent_day") or "").strip()[:10],
        "last_sent_at_ms": int(raw.get("last_sent_at_ms") or 0),
        "last_status": str(raw.get("last_status") or "").strip()[:64],
        "last_error_sent_at_ms": int(raw.get("last_error_sent_at_ms") or 0),
        "last_error_status": str(raw.get("last_error_status") or "").strip()[:64],
    }


def save_telemetry_config(data_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    path = telemetry_config_path(data_dir)
    enabled = cfg.get("enabled") is True
    clean = {
        "enabled": enabled,
        "usage_stats": bool(cfg.get("usage_stats")) if enabled else False,
        "auto_error_reports": bool(cfg.get("auto_error_reports")) if enabled else False,
        "decided": cfg.get("decided") is True,
        "invite_dismissed": cfg.get("invite_dismissed") is True,
        "install_id": _valid_uuid4(cfg.get("install_id")) if enabled else "",
        "install_cohort_day": str(cfg.get("install_cohort_day") or "").strip()[:10],
        "last_sent_day": str(cfg.get("last_sent_day") or "").strip()[:10],
        "last_sent_at_ms": int(cfg.get("last_sent_at_ms") or 0),
        "last_status": str(cfg.get("last_status") or "").strip()[:64],
        "last_error_sent_at_ms": int(cfg.get("last_error_sent_at_ms") or 0),
        "last_error_status": str(cfg.get("last_error_status") or "").strip()[:64],
    }
    with _CONFIG_LOCK:
        atomic_write_json(path, clean, mode=0o600)
    return clean


def _empty_error_ledger(day: str | None = None) -> dict[str, Any]:
    return {
        "day": day or _utc_today_str(),
        "sent_today": 0,
        "signatures": {},
        "backoff_until_ms": 0,
        "consecutive_failures": 0,
    }


def load_telemetry_error_ledger(data_dir: Path) -> dict[str, Any]:
    """Read local sent-error dedup ledger atomically, failing closed with `.corrupt-*` backup."""
    path = telemetry_error_ledger_path(data_dir)
    today = _utc_today_str()
    with _ERROR_LEDGER_LOCK:
        raw, corrupt = read_json_dict_safe(path)
    if corrupt or not isinstance(raw, dict):
        return _empty_error_ledger(today)
    day = str(raw.get("day") or "").strip()[:10] or today
    sent_today = max(0, int(raw.get("sent_today") or 0)) if day == today else 0
    raw_sigs = raw.get("signatures") if isinstance(raw.get("signatures"), dict) else {}
    now_ms = int(time.time() * 1000)
    sigs: dict[str, dict[str, Any]] = {}
    for sig, meta in raw_sigs.items():
        if not isinstance(meta, dict):
            continue
        clean_sig = str(sig or "").strip().lower()
        if not re.match(r"^[a-z0-9]{12,32}$", clean_sig):
            continue
        sent_at = int(meta.get("sent_at_ms") or 0)
        if sent_at > 0 and (now_ms - sent_at) < (48 * 3600 * 1000):
            sigs[clean_sig] = {
                "sent_at_ms": sent_at,
                "day": str(meta.get("day") or day)[:10],
                "count": max(1, int(meta.get("count") or 1)),
            }
    return {
        "day": today,
        "sent_today": sent_today,
        "signatures": sigs,
        "backoff_until_ms": max(0, int(raw.get("backoff_until_ms") or 0)),
        "consecutive_failures": max(0, int(raw.get("consecutive_failures") or 0)),
    }


def save_telemetry_error_ledger(data_dir: Path, ledger: dict[str, Any]) -> dict[str, Any]:
    path = telemetry_error_ledger_path(data_dir)
    today = _utc_today_str()
    clean = {
        "day": str(ledger.get("day") or today)[:10],
        "sent_today": max(0, int(ledger.get("sent_today") or 0)),
        "signatures": ledger.get("signatures") if isinstance(ledger.get("signatures"), dict) else {},
        "backoff_until_ms": max(0, int(ledger.get("backoff_until_ms") or 0)),
        "consecutive_failures": max(0, int(ledger.get("consecutive_failures") or 0)),
    }
    with _ERROR_LEDGER_LOCK:
        atomic_write_json(path, clean, mode=0o600)
    return clean


def clear_telemetry_error_ledger(data_dir: Path, *, unlink: bool = False) -> None:
    path = telemetry_error_ledger_path(data_dir)
    with _ERROR_LEDGER_LOCK:
        if unlink:
            with contextlib.suppress(OSError):
                if path.exists():
                    path.unlink()
        else:
            with contextlib.suppress(OSError):
                atomic_write_json(path, _empty_error_ledger(), mode=0o600)


def update_telemetry_config(
    data_dir: Path,
    *,
    enabled: bool | None = None,
    usage_stats: bool | None = None,
    auto_error_reports: bool | None = None,
    invite_dismissed: bool | None = None,
    reset_id: bool = False,
) -> dict[str, Any]:
    """Update opt-in state, dual sub-toggles, dismissal, or rotate random install_id atomically."""
    with _CONFIG_LOCK:
        cfg = load_telemetry_config(data_dir)
        was_enabled = bool(cfg["enabled"])
        today = _utc_today_str()
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
            cfg["decided"] = True
            cfg["invite_dismissed"] = True
            if cfg["enabled"]:
                if not was_enabled:
                    cfg["usage_stats"] = True if usage_stats is None else bool(usage_stats)
                    cfg["auto_error_reports"] = True if auto_error_reports is None else bool(auto_error_reports)
                if not cfg["install_id"]:
                    cfg["install_id"] = str(uuid.uuid4())
                if not cfg["install_cohort_day"]:
                    cfg["install_cohort_day"] = today
            else:
                cfg["usage_stats"] = False
                cfg["auto_error_reports"] = False
                cfg["install_id"] = ""
                cfg["last_status"] = "disabled"
                cfg["last_error_status"] = "disabled"
                clear_telemetry_error_ledger(data_dir, unlink=True)

        if cfg["enabled"]:
            if usage_stats is not None:
                cfg["usage_stats"] = bool(usage_stats)
            if auto_error_reports is not None:
                cfg["auto_error_reports"] = bool(auto_error_reports)

        if invite_dismissed is not None:
            cfg["invite_dismissed"] = bool(invite_dismissed)

        if reset_id:
            if cfg["enabled"]:
                cfg["install_id"] = str(uuid.uuid4())
                cfg["install_cohort_day"] = today
                cfg["last_sent_day"] = ""
                cfg["last_status"] = "id_rotated"
                cfg["last_error_status"] = "id_rotated"
                clear_telemetry_error_ledger(data_dir, unlink=False)
            else:
                cfg["install_id"] = ""
                clear_telemetry_error_ledger(data_dir, unlink=True)

        return save_telemetry_config(data_dir, cfg)


def _normalize_source_enum(raw_source: str) -> str:
    s = str(raw_source or "").strip().lower()
    if s in _ALLOW_SOURCES:
        return s
    if s == "voice" or s.startswith(("voice.", "audio.")):
        return "audio"
    if s == "notes.obsidian" or s.startswith("obsidian."):
        return "obsidian"
    if s == "calendar.local" or s.startswith("calendar."):
        return "calendar"
    if s.startswith("notes."):
        return "notes"
    if s.startswith("github."):
        return "github"
    if s.startswith("browser."):
        return "browser"
    return "connector"


def _normalize_agent_enum(raw_id: str) -> str:
    a = str(raw_id or "").strip().lower().replace("-", "_")
    if a in _ALLOW_AGENTS:
        return a
    return "other"


def _os_major_version() -> str:
    sys_name = platform.system()
    if sys_name == "Darwin":
        ver = platform.mac_ver()[0] or ""
        parts = [p for p in ver.split(".") if p.isdigit()]
        if len(parts) >= 2:
            return f"{parts[0]}.{parts[1]}"
        return parts[0] if parts else ""
    rel = platform.release() or ""
    return rel.split(".", 1)[0][:8]


def _query_hub_daily_counts(data_dir: Path, day_start_ms: int) -> tuple[int, list[str], bool]:
    db_path = Path(data_dir).expanduser() / "hub.sqlite3"
    if not db_path.is_file():
        return 0, [], False
    events_today = 0
    sources: set[str] = set()
    dream_ran = False
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM raw_events WHERE deleted = 0 AND t_start >= ?",
                (day_start_ms,),
            ).fetchone()
            events_today = int(row[0]) if row else 0
            for (src,) in conn.execute(
                "SELECT DISTINCT source FROM raw_events WHERE deleted = 0 AND t_start >= ? LIMIT 32",
                (day_start_ms,),
            ).fetchall():
                if src:
                    sources.add(_normalize_source_enum(str(src)))
            with contextlib.suppress(sqlite3.Error):
                d_row = conn.execute(
                    "SELECT 1 FROM dream_runs WHERE started_at >= ? AND status = 'succeeded' LIMIT 1",
                    (day_start_ms,),
                ).fetchone()
                dream_ran = d_row is not None
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return events_today, sorted(sources)[:12], dream_ran


def _query_knowledge_cards_today(data_dir: Path, day_start_ms: int) -> int:
    kdb = Path(data_dir).expanduser() / "knowledge_cards.sqlite3"
    if not kdb.is_file():
        return 0
    try:
        conn = sqlite3.connect(f"file:{kdb}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM knowledge_cards WHERE created_at >= ?",
                (day_start_ms,),
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def build_daily_telemetry_payload(
    data_dir: Path,
    *,
    host_mode: str = "unknown",
    preview: bool = False,
    store: Any = None,
) -> dict[str, Any]:
    """Assemble the exact strict-allowlist `rm-telemetry/v1` JSON payload."""
    root = Path(data_dir).expanduser()
    cfg = load_telemetry_config(root)
    today = _utc_today_str()
    day_start = _day_start_ms_utc(today)

    events_today, active_sources, dream_ran_today = _query_hub_daily_counts(root, day_start)
    mcp_counts = read_mcp_daily_counters(root, day=today)
    knowledge_today = _query_knowledge_cards_today(root, day_start)
    vault_enabled = (root / "vault" / "vault.sqlite3").is_file()

    err_events = read_recent_diagnostics(root, since_minutes=24 * 60, limit=250, severity="error")
    error_count_today = sum(1 for e in err_events if int(e.get("ts_ms") or 0) >= day_start)

    connected_agents: set[str] = set()
    with contextlib.suppress(Exception):
        ag_st = get_agents_connect_status(root, store=store)
        for c in (ag_st.get("clients") or []):
            if isinstance(c, dict) and c.get("connected"):
                connected_agents.add(_normalize_agent_enum(str(c.get("id") or "")))

    sys_name = platform.system()
    arch_name = platform.machine()
    hmode = str(host_mode or "unknown").strip().lower()
    install_id = cfg["install_id"] or ("<generated-random-uuidv4-on-opt-in>" if preview else "")
    cohort_day = cfg["install_cohort_day"] or today

    return {
        "schema": "rm-telemetry/v1",
        "install_id": install_id,
        "day": today,
        "install_cohort_day": cohort_day,
        "app_version": package_version(),
        "os": sys_name if sys_name in _ALLOW_OS else "other",
        "os_major": _os_major_version(),
        "arch": arch_name if arch_name in _ALLOW_ARCH else "other",
        "host_mode": hmode if hmode in _ALLOW_HOST_MODES else "unknown",
        "events_today": max(0, int(events_today)),
        "mcp_recalls_today": max(0, int(mcp_counts["mcp_recalls"])),
        "mcp_remembers_today": max(0, int(mcp_counts["mcp_remembers"])),
        "active_sources": active_sources,
        "connected_agent_kinds": sorted(connected_agents)[:16],
        "dream_ran_today": bool(dream_ran_today),
        "vault_enabled": bool(vault_enabled),
        "knowledge_cards_today": max(0, int(knowledge_today)),
        "error_count_today": max(0, int(error_count_today)),
    }


# ==================== Scrubbed Error & Crash Auto-Reporting Pipeline (REC-295) ====================


def _collect_installed_third_party_plugin_names(data_dir: Path) -> set[str]:
    names: set[str] = set()
    plugins_dir = Path(data_dir).expanduser() / "plugins"
    if not plugins_dir.is_dir():
        return names
    with contextlib.suppress(OSError):
        for child in plugins_dir.iterdir():
            if child.name.startswith("."):
                continue
            stem = child.stem if child.is_file() else child.name
            if len(stem) >= 3 and stem.lower() not in BUILTIN_SAFE_CONNECTOR_NAMES and stem.lower() not in {
                "state",
                "registry",
                "registries",
            }:
                names.add(stem)
    state_raw, corrupt = read_json_dict_safe(plugins_dir / "state.json")
    if not corrupt and isinstance(state_raw, dict):
        for bucket_key in ("enabled", "plugins", "installed"):
            bucket = state_raw.get(bucket_key)
            if isinstance(bucket, dict):
                for pid in bucket:
                    s = str(pid or "").strip()
                    if len(s) >= 3 and s.lower() not in BUILTIN_SAFE_CONNECTOR_NAMES:
                        names.add(s)
    return names


def _scrub_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    low = raw.lower()
    if low.startswith(("http://127.0.0.1", "http://localhost", "https://rawmemory.app")):
        return raw.split("?", 1)[0].split("#", 1)[0]
    return "<URL>"


def _scrub_long_quoted_match(match: re.Match[str]) -> str:
    quote, inner = match.group(1), match.group(2)
    if _SAFE_CODE_PATH_RE.search(inner):
        return match.group(0)
    return f"{quote}<REDACTED_TEXT>{quote}"


def scrub_error_telemetry_text(
    text: Any,
    *,
    data_dir: Path | None = None,
    extra_connector_names: set[str] | list[str] | tuple[str, ...] = (),
    max_len: int = 300,
) -> str:
    """Enforce mandatory full outbound scrubbing for error telemetry text (even if local_verbose=True)."""
    s = str(text or "")
    if not s:
        return ""
    if data_dir is not None:
        root_str = str(Path(data_dir).expanduser())
        if len(root_str) > 4:
            s = s.replace(root_str, "<DATA_DIR>")
    s = _FILE_URI_RE.sub("file://<REDACTED>", s)
    s = _URL_RE.sub(_scrub_url_match, s)
    s = _PROSE_KV_RE.sub(r"\1<REDACTED>", s)
    s = scrub_diagnostic_text(s, max_len=0)
    s = scrub_third_party_connector_names(s, extra_names=extra_connector_names)
    s = _LONG_QUOTED_RE.sub(_scrub_long_quoted_match, s)
    if max_len > 0 and len(s) > max_len:
        s = s[: max_len - 1] + "…"
    return s


def scrub_error_telemetry_stack(
    raw_stack: Any = "",
    *,
    frames: list[Any] | None = None,
    data_dir: Path | None = None,
    extra_connector_names: set[str] | list[str] | tuple[str, ...] = (),
    is_vault: bool = False,
    max_len: int = 2400,
    max_lines: int = 24,
) -> str:
    """Scrub a stack trace or frame list strictly for outbound `rm-telemetry-error/v1`."""
    lines: list[str] = []
    if frames:
        for fr in frames[:max_lines]:
            t = str(fr or "").strip()
            if t:
                lines.append(t)
    elif raw_stack:
        base = scrub_stack_text(raw_stack, max_len=max_len * 2, max_lines=max_lines, secrets_only=False)
        for ln in base.splitlines():
            t = ln.strip()
            if t:
                lines.append(t)

    cleaned: list[str] = []
    for ln in lines:
        if is_vault and not _VAULT_FRAME_LINE_RE.match(ln):
            continue
        sc = scrub_error_telemetry_text(
            ln,
            data_dir=data_dir,
            extra_connector_names=extra_connector_names,
            max_len=220,
        )
        if sc:
            cleaned.append(sc)
        if len(cleaned) >= max_lines:
            break
    joined = "\n".join(cleaned)
    if max_len > 0 and len(joined) > max_len:
        joined = joined[: max_len - 1] + "…"
    return joined


def _map_error_component(raw_comp: Any, *, route: str = "") -> str:
    r = str(route or "").strip().lower()
    if r.startswith(("/api/vault", "/api/v2/vault", "mcp://vault_")):
        return "vault"
    c = str(raw_comp or "").strip().lower()
    if c in _ALLOW_ERROR_COMPONENTS:
        return c
    if c in {"workbench_ui", "ui", "browser_ui"}:
        return "frontend"
    if c in {"collectors", "collector_runtime"}:
        return "collector"
    if c in {"autodream", "dream_runner", "voice_fast_path"}:
        return "dream"
    if c in {"macos_app", "swift", "webview"}:
        return "native"
    if c in {"mcp_vault", "context_vault"}:
        return "vault"
    if c in {"context_hub", "store"}:
        return "hub"
    return "unknown"


def _map_error_event(raw_ev: Any, *, component: str = "unknown", status: int = 0) -> str:
    ev = str(raw_ev or "").strip().lower()
    mapping = {
        "http_exception": "http_500",
        "http_5xx": "http_500",
        "http_500": "http_500",
        "window_error": "js_uncaught_error",
        "js_uncaught_error": "js_uncaught_error",
        "unhandled_rejection": "js_unhandled_rejection",
        "js_unhandled_rejection": "js_unhandled_rejection",
        "collector_error": "collector_error",
        "mcp_tool_exception": "mcp_error",
        "mcp_error": "mcp_error",
        "autodream_failed": "dream_error",
        "autodream_runtime_error": "dream_error",
        "autodream_exception": "dream_error",
        "dream_error": "dream_error",
        "uncaught_nsexception": "macos_crash",
        "macos_crash": "macos_crash",
        "owned_process_crash": "macos_crash",
        "native_fatal_error": "macos_crash",
        "webview_terminated": "webview_process_terminated",
        "webview_process_terminated": "webview_process_terminated",
    }
    if ev in mapping:
        return mapping[ev]
    if ev == "fetch_error" and status >= 500:
        return "http_500"
    if component == "native":
        return "macos_crash"
    if component == "collector":
        return "collector_error"
    if component == "mcp":
        return "mcp_error"
    if component == "dream":
        return "dream_error"
    clean = re.sub(r"[^a-z0-9_]+", "_", ev).strip("_")[:48]
    return clean or "runtime_error"


def _normalize_error_route(
    raw_route: Any,
    *,
    component: str,
    data_dir: Path | None = None,
    extra_connector_names: set[str] | list[str] | tuple[str, ...] = (),
) -> str:
    s = str(raw_route or "").strip()
    if not s:
        return ""
    s = s.split("?", 1)[0].split("#", 1)[0]
    if s.startswith("/"):
        s = normalize_api_path(s)
        parts = s.split("/")
        if len(parts) >= 4 and parts[1] == "api" and parts[2] == "plugins" and parts[3] not in {"", "registries", "{id}"}:
            parts[3] = "{id}"
            s = "/".join(parts)
        elif len(parts) >= 4 and parts[1] == "api" and parts[2] == "channels" and parts[3].lower() not in _ALLOW_BUILTIN_CHANNELS:
            parts[3] = "connector"
            s = "/".join(parts)
    elif s.startswith("collector/"):
        col = s.split("/", 1)[1].strip().lower()
        s = f"collector/{_normalize_source_enum(col)}"
    elif component == "collector" and "/" not in s:
        s = f"collector/{_normalize_source_enum(s)}"
    return scrub_error_telemetry_text(
        s,
        data_dir=data_dir,
        extra_connector_names=extra_connector_names,
        max_len=120,
    )


def _extract_error_type(
    raw_exc: Any,
    detail: str,
    *,
    event: str,
    status: int = 0,
    data_dir: Path | None = None,
    extra_connector_names: set[str] | list[str] | tuple[str, ...] = (),
) -> str:
    cand = str(raw_exc or "").strip()
    if not cand and detail:
        m = _ERROR_TYPE_PREFIX_RE.match(detail.strip())
        if m:
            cand = m.group(1)
    if not cand:
        if event == "http_500" or status >= 500:
            cand = f"HTTP{status or 500}"
        elif event == "webview_process_terminated":
            cand = "WKWebViewProcessTerminated"
        elif event == "macos_crash":
            cand = "MacOSCrash"
        elif event == "js_unhandled_rejection":
            cand = "UnhandledRejection"
        elif event == "js_uncaught_error":
            cand = "JavaScriptError"
        elif event == "collector_error":
            cand = "CollectorError"
        elif event == "mcp_error":
            cand = "MCPError"
        elif event == "dream_error":
            cand = "DreamError"
        else:
            cand = "RuntimeError"
    cleaned = scrub_error_telemetry_text(
        cand,
        data_dir=data_dir,
        extra_connector_names=extra_connector_names,
        max_len=64,
    )
    safe = re.sub(r"[^A-Za-z0-9_.:/\- ]+", "", cleaned).strip()[:64]
    return safe or "RuntimeError"


def _compute_error_signature(
    *,
    component: str,
    event: str,
    error_type: str,
    route: str,
    stack: str,
    message: str,
) -> str:
    top_frame = ""
    if stack:
        for ln in stack.splitlines():
            t = ln.strip()
            if t and not t.startswith("<handled by"):
                top_frame = t[:120]
                break
    anchor = top_frame or re.sub(r"\d+", "N", message[:80])
    canonical = f"{component}|{event}|{error_type}|{route}|{anchor}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _normalize_diag_event_to_telemetry_error(
    raw_ev: dict[str, Any],
    *,
    data_dir: Path,
    installed_plugins: set[str],
    now_iso: str,
) -> dict[str, Any] | None:
    """Convert one `ai_diagnostics.jsonl` record into a strictly scrubbed `rm-telemetry-error/v1` item."""
    sev_raw = str(raw_ev.get("sev") or "").strip().lower()
    if sev_raw not in {"error", "critical"}:
        return None
    ev_name = str(raw_ev.get("ev") or "").strip().lower()
    if ev_name not in _UPLOADABLE_DIAG_EVENTS:
        return None
    status_val = int(raw_ev.get("status") or 0) if str(raw_ev.get("status") or "").isdigit() else 0
    if ev_name == "fetch_error" and status_val < 500:
        return None

    # Gather any event-specific unknown collector/plugin identifiers BEFORE export scrubbing strips context
    extra_names: set[str] = set(installed_plugins)
    for fk in ("collector", "source", "plugin", "plugin_id"):
        v = str(raw_ev.get(fk) or "").strip()
        if v and v.lower() not in BUILTIN_SAFE_CONNECTOR_NAMES:
            extra_names.add(v)
            if "." in v:
                for seg in v.split("."):
                    if len(seg) >= 3 and seg.lower() not in BUILTIN_SAFE_CONNECTOR_NAMES:
                        extra_names.add(seg)

    # Mandatory export scrub first (strips raw_path, q_params, mode even when local_verbose=True)
    exported = _scrub_event_for_export(raw_ev)

    raw_route = str(exported.get("path") or "")
    if not raw_route and exported.get("collector"):
        raw_route = f"collector/{exported.get('collector')}"
    elif not raw_route and exported.get("tab"):
        raw_route = f"ui/{exported.get('tab')}"

    component = _map_error_component(exported.get("comp"), route=raw_route)
    event = _map_error_event(ev_name, component=component, status=status_val)
    is_vault = component == "vault" or raw_route.lower().startswith(("/api/vault", "/api/v2/vault", "mcp://vault_"))
    route = _normalize_error_route(
        raw_route,
        component=component,
        data_dir=data_dir,
        extra_connector_names=extra_names,
    )

    raw_detail = str(exported.get("detail") or "")
    error_type = _extract_error_type(
        exported.get("exc"),
        raw_detail,
        event=event,
        status=status_val,
        data_dir=data_dir,
        extra_connector_names=extra_names,
    )

    if is_vault:
        message = (
            f"HTTP {status_val} on {route or '/api/vault'}"
            if status_val >= 400
            else f"{error_type} in {route or 'vault'}"
        )
    else:
        message = scrub_error_telemetry_text(
            raw_detail or f"{error_type} ({event})",
            data_dir=data_dir,
            extra_connector_names=extra_names,
            max_len=300,
        )
        if not message:
            message = f"{error_type} ({event})"

    frames = exported.get("frames") if isinstance(exported.get("frames"), list) else None
    raw_stack = exported.get("stack") if isinstance(exported.get("stack"), str) else ""
    stack = scrub_error_telemetry_stack(
        raw_stack,
        frames=frames,
        data_dir=data_dir,
        extra_connector_names=extra_names,
        is_vault=is_vault,
        max_len=2400,
    )
    if not stack and exported.get("source"):
        src_clean = scrub_error_telemetry_text(
            exported.get("source"),
            data_dir=data_dir,
            extra_connector_names=extra_names,
            max_len=180,
        )
        ln = exported.get("lineno")
        col = exported.get("colno")
        loc = f"{src_clean}:{ln}:{col}" if ln is not None and col is not None else (f"{src_clean}:{ln}" if ln is not None else src_clean)
        stack = loc[:2400]

    severity = (
        "critical"
        if sev_raw == "critical"
        or raw_ev.get("crit") is True
        or event in {"macos_crash", "webview_process_terminated"}
        else "error"
    )
    ts_iso = _normalize_iso_utc(exported.get("ts"), now_iso)
    count = 1 + max(0, int(exported.get("suppressed_repeats") or 0))
    signature = _compute_error_signature(
        component=component,
        event=event,
        error_type=error_type,
        route=route,
        stack=stack,
        message=message,
    )
    return {
        "signature": signature,
        "component": component,
        "event": event,
        "severity": severity,
        "error_type": error_type,
        "message": message[:300],
        "route": route[:120],
        "status": status_val if 100 <= status_val <= 599 else None,
        "count": min(10000, max(1, count)),
        "first_seen_ts": ts_iso,
        "last_seen_ts": ts_iso,
        "stack": stack[:2400],
    }


def _normalize_crash_report_to_telemetry_error(
    report: dict[str, Any],
    *,
    data_dir: Path,
    installed_plugins: set[str],
    now_iso: str,
) -> dict[str, Any]:
    exc_str = scrub_error_telemetry_text(
        report.get("exception") or "MacOSCrash",
        data_dir=data_dir,
        extra_connector_names=installed_plugins,
        max_len=64,
    )
    term_str = scrub_error_telemetry_text(
        report.get("termination") or "",
        data_dir=data_dir,
        extra_connector_names=installed_plugins,
        max_len=200,
    )
    msg_parts = [p for p in (exc_str, term_str) if p]
    message = scrub_error_telemetry_text(
        " · ".join(msg_parts) or "macOS native crash report",
        data_dir=data_dir,
        extra_connector_names=installed_plugins,
        max_len=300,
    )
    frames = report.get("frames") if isinstance(report.get("frames"), list) else []
    stack = scrub_error_telemetry_stack(
        frames=frames,
        data_dir=data_dir,
        extra_connector_names=installed_plugins,
        max_len=2400,
    )
    error_type = (exc_str.split()[0] if exc_str else "MacOSCrash")[:64]
    ts_iso = _normalize_iso_utc(report.get("timestamp"), now_iso)
    route = "native/macos_crash"
    signature = _compute_error_signature(
        component="native",
        event="macos_crash",
        error_type=error_type,
        route=route,
        stack=stack,
        message=message,
    )
    return {
        "signature": signature,
        "component": "native",
        "event": "macos_crash",
        "severity": "critical",
        "error_type": error_type,
        "message": message,
        "route": route,
        "status": None,
        "count": 1,
        "first_seen_ts": ts_iso,
        "last_seen_ts": ts_iso,
        "stack": stack,
    }


def collect_scrubbed_error_candidates(
    data_dir: Path,
    *,
    since_hours: int = 24,
    crash_reports_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect, strictly scrub, and signature-aggregate recent error & crash candidates."""
    root = Path(data_dir).expanduser()
    now_iso = _utc_now_iso()
    installed_plugins = _collect_installed_third_party_plugin_names(root)

    raw_events = read_recent_diagnostics(
        root,
        since_minutes=max(1, int(since_hours)) * 60,
        limit=300,
        severity="error",
    )
    grouped: dict[str, dict[str, Any]] = {}

    def _merge(item: dict[str, Any]) -> None:
        sig = item["signature"]
        existing = grouped.get(sig)
        if existing is None:
            grouped[sig] = item
            return
        existing["count"] = min(10000, int(existing["count"]) + int(item["count"]))
        if item["first_seen_ts"] < existing["first_seen_ts"]:
            existing["first_seen_ts"] = item["first_seen_ts"]
        if item["last_seen_ts"] > existing["last_seen_ts"]:
            existing["last_seen_ts"] = item["last_seen_ts"]
        if item["severity"] == "critical":
            existing["severity"] = "critical"
        if len(item.get("stack") or "") > len(existing.get("stack") or ""):
            existing["stack"] = item["stack"]

    for ev in raw_events:
        norm = _normalize_diag_event_to_telemetry_error(
            ev,
            data_dir=root,
            installed_plugins=installed_plugins,
            now_iso=now_iso,
        )
        if norm is not None:
            _merge(norm)

    if crash_reports_dir is not None or not os.environ.get("PYTEST_CURRENT_TEST"):
        with contextlib.suppress(Exception):
            for cr in collect_recent_macos_crash_reports(
                max_reports=3,
                max_age_hours=float(max(1, int(since_hours))),
                reports_dir=crash_reports_dir,
            ):
                _merge(
                    _normalize_crash_report_to_telemetry_error(
                        cr,
                        data_dir=root,
                        installed_plugins=installed_plugins,
                        now_iso=now_iso,
                    )
                )

    items = list(grouped.values())
    items.sort(
        key=lambda e: (
            0 if e.get("severity") == "critical" else 1,
            -int(e.get("count") or 1),
            str(e.get("last_seen_ts") or ""),
        )
    )
    return items


def _fit_error_payload_budget(
    envelope_base: dict[str, Any],
    errors: list[dict[str, Any]],
    *,
    max_bytes: int = MAX_ERROR_PAYLOAD_BYTES,
) -> dict[str, Any]:
    """Ensure the serialized UTF-8 `rm-telemetry-error/v1` payload never exceeds `max_bytes` (16 KiB)."""
    chosen = [dict(e) for e in errors[:MAX_ERRORS_PER_BATCH]]
    payload = {**envelope_base, "errors": chosen}

    def _size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if _size(payload) <= max_bytes:
        return payload

    # Pass 1: progressively drop trailing errors until payload fits
    while len(chosen) > 1 and _size(payload) > max_bytes:
        chosen.pop()
        payload["errors"] = chosen

    # Pass 2: if a single error still exceeds max_bytes, trim its stack cleanly
    if chosen and _size(payload) > max_bytes:
        for stack_cap in (1600, 900, 400, 120, 0):
            chosen[0]["stack"] = chosen[0].get("stack", "")[:stack_cap]
            if _size(payload) <= max_bytes:
                break
    return payload


def build_error_telemetry_payload(
    data_dir: Path,
    errors: list[dict[str, Any]],
    *,
    host_mode: str = "unknown",
    preview: bool = False,
    install_id_override: str | None = None,
) -> dict[str, Any]:
    """Assemble a strict `rm-telemetry-error/v1` JSON payload bounded to <= 16,384 bytes."""
    root = Path(data_dir).expanduser()
    cfg = load_telemetry_config(root)
    today = _utc_today_str()
    sys_name = platform.system()
    arch_name = platform.machine()
    hmode = str(host_mode or "unknown").strip().lower()
    install_id = (
        install_id_override
        if install_id_override is not None
        else (cfg["install_id"] or ("<generated-random-uuidv4-on-opt-in>" if preview else ""))
    )
    base = {
        "schema": "rm-telemetry-error/v1",
        "install_id": install_id,
        "day": today,
        "app_version": package_version(),
        "os": sys_name if sys_name in _ALLOW_OS else "other",
        "os_major": _os_major_version(),
        "arch": arch_name if arch_name in _ALLOW_ARCH else "other",
        "host_mode": hmode if hmode in _ALLOW_HOST_MODES else "unknown",
    }
    return _fit_error_payload_budget(base, errors, max_bytes=MAX_ERROR_PAYLOAD_BYTES)


def build_error_telemetry_preview(
    data_dir: Path,
    *,
    host_mode: str = "unknown",
    crash_reports_dir: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """Build a plaintext preview for `rm-telemetry-error/v1`, returning `(payload, is_sample)`."""
    root = Path(data_dir).expanduser()
    recent = collect_scrubbed_error_candidates(
        root,
        since_hours=24,
        crash_reports_dir=crash_reports_dir,
    )
    if recent:
        return (
            build_error_telemetry_payload(root, recent[:2], host_mode=host_mode, preview=True),
            False,
        )
    now_iso = _utc_now_iso()
    sample_stack = (
        "context_eval/workbench.py:214:handle_request\n"
        "context_hub/store.py:512:query_recent"
    )
    sample_err = {
        "signature": _compute_error_signature(
            component="workbench",
            event="http_500",
            error_type="ValueError",
            route="/api/v1/example/{id}",
            stack=sample_stack,
            message="Example scrubbed error summary (paths, usernames & tokens removed)",
        ),
        "component": "workbench",
        "event": "http_500",
        "severity": "error",
        "error_type": "ValueError",
        "message": "Example scrubbed error summary (paths, usernames & tokens removed)",
        "route": "/api/v1/example/{id}",
        "status": 500,
        "count": 1,
        "first_seen_ts": now_iso,
        "last_seen_ts": now_iso,
        "stack": sample_stack,
    }
    return (
        build_error_telemetry_payload(root, [sample_err], host_mode=host_mode, preview=True),
        True,
    )


MAX_TELEMETRY_HTTP_RESPONSE_BYTES: int = 64 * 1024  # 64 KiB cap for telemetry HTTP responses
_TELEMETRY_STREAM_CHUNK_BYTES: int = 16384


class _NoTelemetryRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _validate_telemetry_url(url: str) -> tuple[bool, bool]:
    """Validate telemetry endpoint URL and return `(is_valid, is_loopback)`.

    Allows strict `https://` endpoints and loopback `http://` endpoints (`127.0.0.1`,
    `localhost`, `[::1]`) for local test servers, blocking prefix spoofing and non-HTTP schemes.
    """
    if not isinstance(url, str) or not url.strip():
        return False, False
    if any(ch in url for ch in "\r\n\x00\\") or any(ch.isspace() for ch in url):
        return False, False
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return False, False
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or port == 0:
        return False, False
    if parsed.username is not None or parsed.password is not None:
        return False, False
    is_loopback = (
        re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?", parsed.netloc, re.I)
        is not None
    )
    if parsed.scheme == "https":
        return True, is_loopback
    return is_loopback, is_loopback


def _read_bounded_telemetry_body(
    resp: Any,
    *,
    max_bytes: int = MAX_TELEMETRY_HTTP_RESPONSE_BYTES,
) -> bytes:
    """Read telemetry HTTP response body with a strict upper bound to prevent OOM."""
    limit = max(1, int(max_bytes))
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        content_length = headers.get("Content-Length")
        if content_length is not None:
            with contextlib.suppress(TypeError, ValueError):
                if int(content_length) > limit:
                    raise ValueError(f"Telemetry response exceeds maximum size ({limit} bytes)")
    chunks: list[bytes] = []
    total = 0
    while True:
        to_read = min(_TELEMETRY_STREAM_CHUNK_BYTES, limit - total + 1)
        try:
            chunk = resp.read(to_read)
        except TypeError:
            if total != 0:
                raise
            chunk = resp.read()
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise ValueError("Expected bytes from telemetry response") from None
            if len(chunk) > limit:
                raise ValueError(f"Telemetry response exceeds maximum size ({limit} bytes)") from None
            return bytes(chunk)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            raise ValueError("Expected bytes from telemetry response")
        total += len(chunk)
        if total > limit:
            raise ValueError(f"Telemetry response exceeds maximum size ({limit} bytes)")
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def _post_telemetry_json(url: str, payload: dict[str, Any], timeout_s: float = 5.0) -> tuple[bool, str]:
    valid, is_loopback = _validate_telemetry_url(url)
    if not valid:
        return False, "invalid_endpoint"
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "raw-memory-telemetry/1.0",
        },
        method="POST",
    )
    handlers: list[Any] = [_NoTelemetryRedirect()]
    if is_loopback:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            _read_bounded_telemetry_body(resp, max_bytes=MAX_TELEMETRY_HTTP_RESPONSE_BYTES)
            code = int(getattr(resp, "status", 200))
            if 200 <= code < 300:
                return True, f"http_{code}"
            return False, f"http_{code}"
    except urllib.error.HTTPError as exc:
        code = int(getattr(exc, "code", 0) or 0)
        with contextlib.suppress(Exception):
            exc.close()
        if 300 <= code < 400:
            return False, f"redirect_blocked_{code}"
        return False, f"http_{code}" if code else "offline"
    except ValueError as exc:
        if "exceeds maximum size" in str(exc):
            return False, "response_too_large"
        return False, "offline"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, "offline"


def _send_daily_sync(
    data_dir: Path,
    *,
    host_mode: str = "unknown",
    endpoint_url: str | None = None,
    timeout_s: float = 5.0,
    store: Any = None,
) -> bool:
    root = Path(data_dir).expanduser()
    with _CONFIG_LOCK:
        cfg = load_telemetry_config(root)
        if not cfg["enabled"] or not cfg["usage_stats"] or is_telemetry_env_disabled():
            return False
        if not cfg["install_id"]:
            cfg["install_id"] = str(uuid.uuid4())
            if not cfg["install_cohort_day"]:
                cfg["install_cohort_day"] = _utc_today_str()
            cfg = save_telemetry_config(root, cfg)
        sent_id = cfg["install_id"]

    payload = build_daily_telemetry_payload(root, host_mode=host_mode, preview=False, store=store)
    if not payload.get("install_id") or payload["install_id"] != sent_id:
        return False
    url = (endpoint_url or os.environ.get("RAWMEMORY_TELEMETRY_URL") or DEFAULT_TELEMETRY_URL).strip()
    ok, status_label = _post_telemetry_json(url, payload, timeout_s=timeout_s)
    # Re-check current config under lock so an in-flight POST can never resurrect a disabled or rotated state.
    with _CONFIG_LOCK:
        latest = load_telemetry_config(root)
        if (
            not latest["enabled"]
            or not latest["usage_stats"]
            or latest["install_id"] != sent_id
            or is_telemetry_env_disabled()
        ):
            return False
        latest["last_status"] = status_label
        if ok:
            latest["last_sent_day"] = payload["day"]
            latest["last_sent_at_ms"] = int(time.time() * 1000)
        with contextlib.suppress(OSError):
            save_telemetry_config(root, latest)
    return ok


def maybe_send_daily_telemetry(
    data_dir: Path,
    *,
    host_mode: str = "unknown",
    non_blocking: bool = True,
    force: bool = False,
    endpoint_url: str | None = None,
    timeout_s: float = 5.0,
    store: Any = None,
) -> bool:
    """Send at most one anonymous daily heartbeat if explicitly opted in. Never blocks `/api/menubar/pulse`."""
    if is_telemetry_env_disabled():
        return False
    has_explicit_test_ep = bool(endpoint_url or os.environ.get("RAWMEMORY_TELEMETRY_URL"))
    if os.environ.get("PYTEST_CURRENT_TEST") and not has_explicit_test_ep:
        return False

    root = Path(data_dir).expanduser()
    key = str(root.resolve())
    if non_blocking and not force:
        now_mono = time.monotonic()
        with _SEND_LOCK:
            last_check = _LAST_CHECK_MONO.get(key)
            if last_check is not None and (now_mono - last_check) < _CHECK_COOLDOWN_S:
                return False
            _LAST_CHECK_MONO[key] = now_mono

    cfg = load_telemetry_config(root)
    if not cfg["enabled"] or not cfg["usage_stats"]:
        return False

    today = _utc_today_str()
    if not force and cfg["last_sent_day"] == today:
        return False

    if not non_blocking:
        return _send_daily_sync(root, host_mode=host_mode, endpoint_url=endpoint_url, timeout_s=timeout_s, store=store)

    with _SEND_LOCK:
        if key in _IN_FLIGHT_KEYS:
            return False
        _IN_FLIGHT_KEYS.add(key)

    def _worker() -> None:
        try:
            _send_daily_sync(root, host_mode=host_mode, endpoint_url=endpoint_url, timeout_s=timeout_s, store=store)
        finally:
            with _SEND_LOCK:
                _IN_FLIGHT_KEYS.discard(key)

    threading.Thread(target=_worker, name="rawmemory-daily-telemetry", daemon=True).start()
    return True


def _send_errors_sync(
    data_dir: Path,
    *,
    host_mode: str = "unknown",
    force: bool = False,
    endpoint_url: str | None = None,
    timeout_s: float = 5.0,
    crash_reports_dir: Path | None = None,
) -> bool:
    root = Path(data_dir).expanduser()
    now_ms = int(time.time() * 1000)
    with _CONFIG_LOCK:
        cfg = load_telemetry_config(root)
        if not cfg["enabled"] or not cfg["auto_error_reports"] or is_telemetry_env_disabled():
            return False
        if not cfg["install_id"]:
            cfg["install_id"] = str(uuid.uuid4())
            if not cfg["install_cohort_day"]:
                cfg["install_cohort_day"] = _utc_today_str()
            cfg = save_telemetry_config(root, cfg)
        sent_id = cfg["install_id"]

    ledger = load_telemetry_error_ledger(root)
    if not force and int(ledger.get("backoff_until_ms") or 0) > now_ms:
        return False
    remaining_today = max(0, MAX_UNIQUE_SIGNATURES_PER_DAY - int(ledger.get("sent_today") or 0))
    if remaining_today <= 0:
        return False

    candidates = collect_scrubbed_error_candidates(
        root,
        since_hours=24,
        crash_reports_dir=crash_reports_dir,
    )
    if not candidates:
        return False

    sent_sigs = ledger.get("signatures") or {}
    unsent: list[dict[str, Any]] = []
    for item in candidates:
        sig = item["signature"]
        prev = sent_sigs.get(sig)
        if prev and (now_ms - int(prev.get("sent_at_ms") or 0)) < SIGNATURE_DEDUP_WINDOW_MS:
            continue
        unsent.append(item)
        if len(unsent) >= min(MAX_ERRORS_PER_BATCH, remaining_today):
            break

    if not unsent:
        return False

    payload = build_error_telemetry_payload(
        root,
        unsent,
        host_mode=host_mode,
        preview=False,
        install_id_override=sent_id,
    )
    if not payload.get("install_id") or not payload.get("errors"):
        return False

    url = resolve_telemetry_errors_url(endpoint_url)
    ok, status_label = _post_telemetry_json(url, payload, timeout_s=timeout_s)

    # Re-check config under lock AND update error ledger inside `_CONFIG_LOCK` (matching lock order
    # of `update_telemetry_config`) so opting out or rotating ID mid-flight can never resurrect a ledger file.
    with _CONFIG_LOCK:
        latest = load_telemetry_config(root)
        if (
            not latest["enabled"]
            or not latest["auto_error_reports"]
            or latest["install_id"] != sent_id
            or is_telemetry_env_disabled()
        ):
            return False
        latest["last_error_status"] = status_label
        done_ms = int(time.time() * 1000)
        if ok:
            latest["last_error_sent_at_ms"] = done_ms
        with contextlib.suppress(OSError):
            save_telemetry_config(root, latest)

        with _ERROR_LEDGER_LOCK:
            fresh_ledger = load_telemetry_error_ledger(root)
            if ok:
                today = _utc_today_str()
                sent_list = payload.get("errors") or []
                for err_item in sent_list:
                    sig = str(err_item.get("signature") or "")
                    if sig:
                        fresh_ledger["signatures"][sig] = {
                            "sent_at_ms": done_ms,
                            "day": today,
                            "count": int(err_item.get("count") or 1),
                        }
                fresh_ledger["sent_today"] = int(fresh_ledger.get("sent_today") or 0) + len(sent_list)
                fresh_ledger["consecutive_failures"] = 0
                fresh_ledger["backoff_until_ms"] = 0
            else:
                fails = int(fresh_ledger.get("consecutive_failures") or 0) + 1
                delay_s = min(1800, 60 * (2 ** min(5, fails - 1)))
                fresh_ledger["consecutive_failures"] = fails
                fresh_ledger["backoff_until_ms"] = done_ms + delay_s * 1000
            with contextlib.suppress(OSError):
                save_telemetry_error_ledger(root, fresh_ledger)
    return ok


def maybe_send_error_telemetry(
    data_dir: Path,
    *,
    host_mode: str = "unknown",
    non_blocking: bool = True,
    force: bool = False,
    bypass_cooldown: bool = False,
    endpoint_url: str | None = None,
    timeout_s: float = 5.0,
    crash_reports_dir: Path | None = None,
) -> bool:
    """Send deduplicated, rate-limited, strictly scrubbed error reports if explicitly opted in."""
    if is_telemetry_env_disabled():
        return False
    if os.environ.get("PYTEST_CURRENT_TEST") and not _has_explicit_error_test_endpoint(endpoint_url):
        return False

    root = Path(data_dir).expanduser()
    key = str(root.resolve())
    if non_blocking and not force and not bypass_cooldown:
        now_mono = time.monotonic()
        with _ERROR_SEND_LOCK:
            last_check = _ERROR_LAST_CHECK_MONO.get(key)
            if last_check is not None and (now_mono - last_check) < _ERROR_CHECK_COOLDOWN_S:
                return False
            _ERROR_LAST_CHECK_MONO[key] = now_mono

    cfg = load_telemetry_config(root)
    if not cfg["enabled"] or not cfg["auto_error_reports"]:
        return False

    if not non_blocking:
        return _send_errors_sync(
            root,
            host_mode=host_mode,
            force=force,
            endpoint_url=endpoint_url,
            timeout_s=timeout_s,
            crash_reports_dir=crash_reports_dir,
        )

    with _ERROR_SEND_LOCK:
        if key in _ERROR_IN_FLIGHT_KEYS:
            return False
        _ERROR_IN_FLIGHT_KEYS.add(key)

    def _worker() -> None:
        try:
            _send_errors_sync(
                root,
                host_mode=host_mode,
                force=force,
                endpoint_url=endpoint_url,
                timeout_s=timeout_s,
                crash_reports_dir=crash_reports_dir,
            )
        finally:
            with _ERROR_SEND_LOCK:
                _ERROR_IN_FLIGHT_KEYS.discard(key)

    threading.Thread(target=_worker, name="rawmemory-error-telemetry", daemon=True).start()
    return True


def _is_existing_upgraded_user(data_dir: Path, store: Any) -> bool:
    """Return True when the user already completed onboarding or has existing memories/events."""
    ob_cfg, corrupt = read_json_dict_safe(Path(data_dir) / "onboarding_state.json")
    if not corrupt and isinstance(ob_cfg, dict) and ob_cfg.get("completed") is True:
        return True
    if store is not None:
        with contextlib.suppress(Exception), store._tx(write=False) as conn:
            row_m = conn.execute("SELECT COUNT(*) FROM memories WHERE deleted = 0").fetchone()
            if row_m and int(row_m[0]) > 0:
                return True
            row_e = conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()
            if row_e and int(row_e[0]) >= 5:
                return True
    return False


def build_telemetry_router(*, root: Path, store: Any = None) -> APIRouter:
    """Expose loopback-only opt-in telemetry settings, client error intake & plaintext JSON preview routes."""
    router = APIRouter(tags=["telemetry"])
    rate_lock = threading.Lock()
    client_error_timestamps: deque[float] = deque()
    diag_loggers: dict[str, DiagnosticsLogger] = {}

    def _get_diag_logger(comp: str) -> DiagnosticsLogger:
        with rate_lock:
            lg = diag_loggers.get(comp)
            if lg is None:
                lg = DiagnosticsLogger(root, component=comp)
                diag_loggers[comp] = lg
            return lg

    def _current_host_mode() -> str:
        return "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"

    def _status_response(*, include_preview: bool = True) -> dict[str, Any]:
        cfg = load_telemetry_config(root)
        ledger = load_telemetry_error_ledger(root)
        env_disabled = is_telemetry_env_disabled()
        host_mode = _current_host_mode()
        preview_payload = (
            build_daily_telemetry_payload(root, host_mode=host_mode, preview=True, store=store)
            if include_preview
            else None
        )
        error_preview_payload: dict[str, Any] | None = None
        error_preview_is_sample = False
        if include_preview:
            error_preview_payload, error_preview_is_sample = build_error_telemetry_preview(
                root,
                host_mode=host_mode,
            )
        existing_user = _is_existing_upgraded_user(root, store)
        should_show_upgrade_invite = (
            existing_user
            and (not cfg["enabled"])
            and (not cfg["decided"])
            and (not cfg["invite_dismissed"])
            and (not env_disabled)
        )
        effective_enabled = bool(cfg["enabled"] and not env_disabled)
        effective_usage = bool(effective_enabled and cfg["usage_stats"])
        effective_errors = bool(effective_enabled and cfg["auto_error_reports"])
        return {
            "ok": True,
            "enabled": effective_enabled,
            "configured_enabled": bool(cfg["enabled"]),
            "usage_stats": bool(cfg["usage_stats"]),
            "auto_error_reports": bool(cfg["auto_error_reports"]),
            "effective_usage_stats_enabled": effective_usage,
            "effective_error_reports_enabled": effective_errors,
            "decided": bool(cfg["decided"]),
            "invite_dismissed": bool(cfg["invite_dismissed"]),
            "env_disabled": env_disabled,
            "should_show_upgrade_invite": should_show_upgrade_invite,
            "install_id": cfg["install_id"],
            "install_cohort_day": cfg["install_cohort_day"],
            "last_sent_day": cfg["last_sent_day"],
            "last_sent_at_ms": cfg["last_sent_at_ms"],
            "last_status": cfg["last_status"],
            "last_error_sent_at_ms": cfg["last_error_sent_at_ms"],
            "last_error_status": cfg["last_error_status"],
            "errors_sent_today": int(ledger.get("sent_today") or 0),
            "endpoint": (os.environ.get("RAWMEMORY_TELEMETRY_URL") or DEFAULT_TELEMETRY_URL).strip(),
            "errors_endpoint": resolve_telemetry_errors_url(),
            "preview": preview_payload,
            "preview_payload": preview_payload,
            "preview_json": json.dumps(preview_payload, ensure_ascii=False, indent=2) if preview_payload is not None else "",
            "error_preview": error_preview_payload,
            "error_preview_json": (
                json.dumps(error_preview_payload, ensure_ascii=False, indent=2)
                if error_preview_payload is not None
                else ""
            ),
            "error_preview_is_sample": error_preview_is_sample,
        }

    @router.get("/api/v1/telemetry/status")
    def get_telemetry_status(preview: bool = True) -> dict[str, Any]:
        return _status_response(include_preview=preview)

    @router.post("/api/v1/telemetry/config")
    def post_telemetry_config(body: TelemetryConfigPatchIn) -> dict[str, Any]:
        cfg = update_telemetry_config(
            root,
            enabled=body.enabled,
            usage_stats=body.usage_stats,
            auto_error_reports=body.auto_error_reports,
            invite_dismissed=body.invite_dismissed,
            reset_id=body.reset_id,
        )
        host_mode = _current_host_mode()
        if cfg["enabled"] and cfg["usage_stats"] and (body.send_now or body.enabled is True or body.usage_stats is True):
            maybe_send_daily_telemetry(
                root,
                host_mode=host_mode,
                non_blocking=True,
                force=bool(body.send_now),
                store=store,
            )
        if cfg["enabled"] and cfg["auto_error_reports"] and (
            body.send_now or body.enabled is True or body.auto_error_reports is True
        ):
            maybe_send_error_telemetry(
                root,
                host_mode=host_mode,
                non_blocking=True,
                force=bool(body.send_now),
            )
        return _status_response(include_preview=True)

    @router.post("/api/v1/telemetry/client-error")
    def post_telemetry_client_error(body: TelemetryClientErrorIn) -> dict[str, Any]:
        now_mono = time.monotonic()
        with rate_lock:
            while client_error_timestamps and (now_mono - client_error_timestamps[0]) > 60.0:
                client_error_timestamps.popleft()
            if len(client_error_timestamps) >= CLIENT_ERROR_RATE_LIMIT_PER_MIN:
                raise HTTPException(status_code=429, detail="Too many client error reports")
            client_error_timestamps.append(now_mono)

        installed_plugins = _collect_installed_third_party_plugin_names(root)
        component = _map_error_component(body.component, route=body.route)
        status_val = int(body.status) if body.status is not None else 0
        event = _map_error_event(body.event, component=component, status=status_val)
        is_vault = component == "vault" or str(body.route or "").strip().lower().startswith(
            ("/api/vault", "/api/v2/vault", "mcp://vault_")
        )
        route = _normalize_error_route(
            body.route or (f"ui/{body.tab}" if body.tab else ""),
            component=component,
            data_dir=root,
            extra_connector_names=installed_plugins,
        )
        error_type = _extract_error_type(
            body.error_type,
            body.message,
            event=event,
            status=status_val,
            data_dir=root,
            extra_connector_names=installed_plugins,
        )
        message = (
            (f"HTTP {status_val} on {route or '/api/vault'}" if status_val >= 400 else f"{error_type} in {route or 'vault'}")
            if is_vault
            else scrub_error_telemetry_text(
                body.message,
                data_dir=root,
                extra_connector_names=installed_plugins,
                max_len=300,
            )
        )
        stack = scrub_error_telemetry_stack(
            body.stack,
            data_dir=root,
            extra_connector_names=installed_plugins,
            is_vault=is_vault,
            max_len=2400,
        )
        source_clean = scrub_error_telemetry_text(
            body.source,
            data_dir=root,
            extra_connector_names=installed_plugins,
            max_len=160,
        )
        signature = _compute_error_signature(
            component=component,
            event=event,
            error_type=error_type,
            route=route,
            stack=stack,
            message=message,
        )

        # Record scrubbed diagnostic locally unless the caller already wrote the canonical JSONL record
        # (e.g. native macOS `CrashAndFeedbackManager.recordEvent` before loopback handoff).
        recorded: dict[str, Any] | None = None
        if not body.already_recorded:
            diag_comp = "macos_app" if component == "native" else ("workbench_ui" if component == "frontend" else component)
            diag_logger = _get_diag_logger(diag_comp)
            recorded = diag_logger.emit_deduped(
                signature,
                event,
                cooldown_seconds=15.0,
                severity="error",
                signature=signature,
                detail=message,
                force_strict_scrub=True,
                extra={
                    "path": route or None,
                    "exc": error_type,
                    "status": status_val or None,
                    "stack": stack or None,
                    "source": source_clean or None,
                    "lineno": body.lineno,
                    "colno": body.colno,
                    "tab": scrub_diagnostic_text(body.tab, max_len=48) or None,
                    "crit": True if body.severity == "critical" else None,
                },
            )

        cfg = load_telemetry_config(root)
        can_upload = bool(cfg["enabled"] and cfg["auto_error_reports"] and not is_telemetry_env_disabled())
        queued = False
        if can_upload:
            queued = maybe_send_error_telemetry(
                root,
                host_mode=_current_host_mode(),
                non_blocking=True,
                bypass_cooldown=True,
            )
        return {
            "ok": True,
            "recorded": recorded is not None,
            "queued_for_upload": queued,
            "signature": signature,
        }

    return router
