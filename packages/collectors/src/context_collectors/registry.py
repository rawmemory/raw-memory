"""Extensible Channel Registry for Raw Memory & the `X for Agent` product family.

Explicitly reserves canonical source namespaces, default privacy tiers, and collector slots
so new personal context channels can be plugged in without schema migrations or privacy drift.
"""

from __future__ import annotations

import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from context_hub.atomic_io import atomic_write_json, backup_corrupt_file, read_json_dict_safe
from context_hub.models import now_ms


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    channel_id: str
    product_name: str
    source: str
    category: str  # "active" | "ready" | "builtin_official" | "reserved"
    default_privacy: str  # "shareable" | "redacted" | "local_only"
    collector_name: str | None
    description: str
    tier: str = "builtin"  # "builtin" | "reserved"
    toggleable: bool = False
    default_enabled: bool = True
    unified_into: str | None = None
    consumption_mode: str = "narrative"  # "narrative" | "live_state" | "hybrid"
    icon: str = ""
    ui_views: tuple[str, ...] = ("raw_stream",)


BUILTIN_OFFICIAL_MODULE_SOURCES: frozenset[str] = frozenset(
    {"calendar.local", "notes.obsidian", "dev.github"}
)
BUILTIN_CORE_SOURCES: frozenset[str] = frozenset(
    {"browser", "ai_chat", "clipboard", "window", "voice", "vault"}
)
BUILTIN_MODULES_CONFIG_FILENAME = "builtin_modules_config.json"
_VALID_PRIVACY_TIERS = frozenset({"local_only", "redacted", "shareable"})
_BUILTIN_CFG_LOCK = threading.Lock()


CHANNEL_REGISTRY: tuple[ChannelSpec, ...] = (
    ChannelSpec(
        channel_id="ai_chat",
        product_name="AI Session Collector",
        source="ai_chat",
        category="active",
        default_privacy="shareable",
        collector_name="ai_chat",
        description="Incremental local AI transcripts and offline archive import",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        consumption_mode="narrative",
        icon="ai_chat",
    ),
    ChannelSpec(
        channel_id="clipboard",
        product_name="Clip for Agent",
        source="clipboard",
        category="active",
        default_privacy="shareable",
        collector_name="clipcontext",
        description="macOS clipboard collector with lossless PNG compaction, Chromium source-URL anchors, and revocation sync",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        consumption_mode="narrative",
        icon="clipboard",
    ),
    ChannelSpec(
        channel_id="voice",
        product_name="Record for Agent",
        source="voice",
        category="active",
        default_privacy="shareable",
        collector_name="audio",
        description="Apple Watch / iPhone audio library with local SenseVoice-Small + Silero-VAD offline transcription",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        consumption_mode="narrative",
        icon="voice",
    ),
    ChannelSpec(
        channel_id="browser",
        product_name="Read for Agent",
        source="browser",
        category="active",
        default_privacy="shareable",
        collector_name="browser",
        description="Lock-free multi-browser history, search queries & bookmarks (Chrome/Arc/Ego Lite/Brave/Edge/Safari/Firefox) + MV3 Defuddle Markdown, append-only highlights & Promnesia sidebar",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        consumption_mode="narrative",
        icon="browser",
    ),
    ChannelSpec(
        channel_id="vault",
        product_name="Vault for Agent",
        source="vault",
        category="active",
        default_privacy="redacted",
        collector_name=None,
        description="Isolated AES-256-GCM encrypted store for Self/Partner/Company profiles, ID docs, Business Licenses, autofill fields & API keys (syncs masked pointers only)",
        tier="builtin",
        toggleable=False,
        default_enabled=True,
        consumption_mode="live_state",
        icon="vault",
    ),
    ChannelSpec(
        channel_id="window",
        product_name="Focus for Agent",
        source="window",
        category="ready",
        default_privacy="shareable",
        collector_name="window",
        description="Native macOS frontmost-window focus & ActivityWatch bridge with dwell coalescing & password/incognito blocking",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        consumption_mode="narrative",
        icon="window",
    ),
    ChannelSpec(
        channel_id="calendar",
        product_name="Apple 日历与提醒事项",
        source="calendar.local",
        category="builtin_official",
        default_privacy="shareable",
        collector_name="calendar",
        description="官方内置系统日历与提醒事项只读同步，采用系统原生权限按需增量读取日程与待办",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        unified_into=None,
        consumption_mode="live_state",
        icon="calendar",
    ),
    ChannelSpec(
        channel_id="notes_obsidian",
        product_name="Obsidian / 本地 Markdown 知识库",
        source="notes.obsidian",
        category="builtin_official",
        default_privacy="shareable",
        collector_name="obsidian",
        description="官方内置本地 Markdown 与 Obsidian 知识库只读索引与挂载，统一收敛至「知识」标签页",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        unified_into="knowledge",
        consumption_mode="narrative",
        icon="doc",
    ),
    ChannelSpec(
        channel_id="github",
        product_name="GitHub 开发活动",
        source="dev.github",
        category="builtin_official",
        default_privacy="shareable",
        collector_name="github",
        description="官方内置开放标准 API 与 gh CLI 集成，只读同步 PR、Issue 与代码提交活动",
        tier="builtin",
        toggleable=True,
        default_enabled=True,
        unified_into="connectors",
        consumption_mode="hybrid",
        icon="code",
        ui_views=("status_only",),
    ),
    ChannelSpec(
        channel_id="git_local",
        product_name="Local Git Activity (Reserved)",
        source="dev.git",
        category="reserved",
        default_privacy="shareable",
        collector_name=None,
        description="Reserved channel for read-only local Git repositories, branches, worktrees, commits & tags",
        tier="reserved",
        toggleable=False,
        default_enabled=False,
        consumption_mode="hybrid",
        icon="code",
    ),
    ChannelSpec(
        channel_id="issue_tracker",
        product_name="Issue & Project Tracker (Reserved)",
        source="dev.issues",
        category="reserved",
        default_privacy="shareable",
        collector_name=None,
        description="Reserved channel for issue tracker tickets, projects, milestones & work lifecycle transitions",
        tier="reserved",
        toggleable=False,
        default_enabled=False,
        consumption_mode="hybrid",
        icon="tasks",
    ),
    ChannelSpec(
        channel_id="linear",
        product_name="Project Issues & Milestones (Reserved)",
        source="dev.linear",
        category="reserved",
        default_privacy="shareable",
        collector_name=None,
        description="Reserved channel for issue, project & milestone lifecycle tracking (aligned with dev.issues)",
        tier="reserved",
        toggleable=False,
        default_enabled=False,
        consumption_mode="hybrid",
        icon="tasks",
    ),
    ChannelSpec(
        channel_id="releases",
        product_name="Builds, Deployments & Releases (Reserved)",
        source="dev.releases",
        category="reserved",
        default_privacy="shareable",
        collector_name=None,
        description="Reserved channel for CI/CD runs, deployments, review submissions & release availability",
        tier="reserved",
        toggleable=False,
        default_enabled=False,
        consumption_mode="hybrid",
        icon="code",
    ),
    ChannelSpec(
        channel_id="email",
        product_name="Mail for Agent (Reserved)",
        source="email.local",
        category="reserved",
        default_privacy="local_only",
        collector_name=None,
        description="Reserved channel for local Mail / IMAP / JMAP threads (strict local_only default)",
        tier="reserved",
        toggleable=False,
        default_enabled=False,
        consumption_mode="narrative",
        icon="mail",
    ),
    ChannelSpec(
        channel_id="location",
        product_name="Location for Agent (Reserved)",
        source="location",
        category="reserved",
        default_privacy="local_only",
        collector_name=None,
        description="Reserved channel for Overland / local dwell-place clustering (strict local_only default)",
        tier="reserved",
        toggleable=False,
        default_enabled=False,
        consumption_mode="narrative",
        icon="globe",
    ),
)


def _spec_to_dict(spec: ChannelSpec) -> dict[str, Any]:
    d = asdict(spec)
    d["ui_views"] = list(spec.ui_views)
    return d


def list_channel_specs() -> list[dict[str, Any]]:
    return [_spec_to_dict(spec) for spec in CHANNEL_REGISTRY]


def get_channel_spec_by_source(source: str) -> ChannelSpec | None:
    target = str(source or "").strip()
    for spec in CHANNEL_REGISTRY:
        if spec.source == target:
            return spec
    return None


def get_builtin_module_specs() -> list[dict[str, Any]]:
    """Return all official built-in channel & promoted official module specs (`tier == 'builtin'`)."""
    return [_spec_to_dict(spec) for spec in CHANNEL_REGISTRY if spec.tier == "builtin"]


def builtin_modules_config_path(data_dir: Path) -> Path:
    return Path(data_dir).expanduser() / BUILTIN_MODULES_CONFIG_FILENAME


def load_builtin_modules_config(data_dir: Path, *, read_only: bool = False) -> tuple[dict[str, Any], bool]:
    """Load persisted built-in module toggle & privacy state fail-closed via `atomic_io`.

    Returns `(config_dict, is_corrupt)`. Corrupt JSON is copied aside (`*.corrupt-*`)
    and NEVER silently overwritten on read.
    """
    cfg_path = builtin_modules_config_path(data_dir)
    raw, corrupt = read_json_dict_safe(cfg_path, backup_invalid=not read_only)
    if raw is None and not corrupt:
        return {"schema_version": 1, "modules": {}}, False
    modules_raw = (raw or {}).get("modules")
    if corrupt or not isinstance(modules_raw, dict) or any(
        not isinstance(item, dict)
        or ("enabled" in item and type(item["enabled"]) is not bool)
        or ("privacy_tier" in item and (
            not isinstance(item["privacy_tier"], str) or item["privacy_tier"] not in _VALID_PRIVACY_TIERS
        ))
        for item in modules_raw.values()
    ):
        if not corrupt and not read_only:
            backup_corrupt_file(cfg_path)
        return {"schema_version": 1, "modules": {}, "_corrupt": True}, True
    modules = {
        src: {k: v for k, v in item.items() if k in {"enabled", "privacy_tier"}
              or (k == "updated_at_ms" and type(v) is int)}
        for src, item in modules_raw.items()
    }
    return {"schema_version": 1, "modules": modules}, False


def is_builtin_module_enabled(data_dir: Path, source: str, *, read_only: bool = False) -> bool:
    """Return True if a built-in module is enabled; fails closed on corrupt config for toggleable modules."""
    spec = get_channel_spec_by_source(source)
    if spec is None or spec.tier != "builtin":
        return True
    if not spec.toggleable:
        return True
    cfg, corrupt = load_builtin_modules_config(data_dir, read_only=read_only)
    if corrupt:
        return False
    mod_entry = (cfg.get("modules") or {}).get(spec.source)
    if isinstance(mod_entry, dict) and "enabled" in mod_entry:
        return bool(mod_entry["enabled"])
    return bool(spec.default_enabled)


def set_builtin_module_config(
    data_dir: Path,
    source: str,
    *,
    enabled: bool | None = None,
    privacy_tier: str | None = None,
) -> dict[str, Any]:
    """Atomically persist built-in module enabled / privacy preference."""
    spec = get_channel_spec_by_source(source)
    if spec is None or spec.tier != "builtin":
        raise ValueError(f"Unknown built-in module source: '{source}'")
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("Expected a boolean module toggle")
    if enabled is False and not spec.toggleable:
        raise ValueError(f"Built-in core module '{source}' cannot be disabled")
    if privacy_tier is not None and privacy_tier not in _VALID_PRIVACY_TIERS:
        raise ValueError(f"Invalid privacy_tier: '{privacy_tier}'")

    cfg_path = builtin_modules_config_path(data_dir)
    with _BUILTIN_CFG_LOCK:
        cfg, corrupt = load_builtin_modules_config(data_dir)
        if corrupt:
            raise ValueError("Invalid module policy. Restore the saved configuration before updating it.")
        modules = dict(cfg.get("modules") or {})
        cur = dict(modules.get(spec.source) or {})
        if enabled is not None:
            cur["enabled"] = bool(enabled)
        if privacy_tier is not None:
            cur["privacy_tier"] = privacy_tier
        cur["updated_at_ms"] = now_ms()
        modules[spec.source] = cur
        payload = {
            "schema_version": 1,
            "updated_at_ms": cur["updated_at_ms"],
            "modules": modules,
        }
        atomic_write_json(cfg_path, payload, mode=0o600)
    return {
        "source": spec.source,
        "enabled": bool(cur.get("enabled", spec.default_enabled)),
        "privacy_tier": str(cur.get("privacy_tier") or spec.default_privacy),
        "updated_at_ms": int(cur["updated_at_ms"]),
    }
