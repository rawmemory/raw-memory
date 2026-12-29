"""Built-in connector catalog. Listing never installs a connector or probes a source."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from context_collectors.registry import load_builtin_modules_config
from context_hub.atomic_io import read_json_dict_safe

from . import bundled_scope as scope
from .plugin_manager import BUILTIN_OFFICIAL_NAMESPACES, ConnectorManifest, PluginManager

ASSETS = Path(__file__).with_name("connector_assets")
SCOPE_SOURCE = Path(scope.__file__)
# The approved list is exhaustive. A new file can never register a new source.
_LABELS = {
    "apple-calendar": (
        "Apple 日历与提醒事项",
        "calendar.local",
        "读取选定的日历、提醒事项或 .ics 日程。",
        "系统日历和提醒事项分别需要 macOS 授权。",
        "可关闭系统读取，只选 .ics 导出目录。",
    ),
    "obsidian": (
        "Obsidian",
        "notes.obsidian",
        "索引指定笔记库中的 Markdown 文档。",
        "仅需对指定目录的读取权限。",
        "只读取指定库。默认跳过云端占位文件，另选允许下载的库后分批补采。",
    ),
    "github": (
        "GitHub",
        "dev.github",
        "收录我的代码协作活动与所选仓库的发布动态。",
        "使用已登录的 GitHub CLI（gh）。",
        "个人活动按账号读取。全员提交、工作流与发布记录分别指定仓库。",
    ),
    "filesystem": (
        "本地文件",
        "files.local",
        "跟踪指定目录中的文档及版本变化。",
        "仅需对指定目录的读取权限。",
        "默认只读文件信息，正文预览需另行勾选。",
    ),
    "git-local": (
        "本地 Git",
        "dev.git",
        "读取选定仓库的分支、工作树与提交活动。",
        "需要本机 Git 和仓库读取权限。",
        "仅填写仓库根目录，工作树状态可涉及该仓库关联的其他目录。",
    ),
    "linear": (
        "Linear",
        "dev.linear",
        "收录工作区事项及项目进展。",
        "使用已登录的 Linear CLI 或已导出的 JSON。",
        "CLI 读取当前账号可访问的事项，团队标识可过滤入库范围。",
    ),
    "releases": (
        "应用发布",
        "dev.releases",
        "汇集部署、审核及版本发布记录。",
        "使用本地发布清单或已登录的 gh、vercel、asc 命令行工具。",
        "至少指定一个清单目录、仓库、项目或应用。",
    ),
    "mail": (
        "邮件",
        "email.local",
        "整理邮件往来、回复状态及附件信息。",
        "选择导出目录或已授权的邮箱。直连 Gmail 需事先通过 gcloud 单独配置只读授权。",
        "Gmail 两种方式只能选一种。API 直连邮件仅本人可见。不会自动登录或扫描 Apple Mail。",
    ),
    "lark-calendar": (
        "飞书日历与任务",
        "calendar.lark",
        "收录近期日程和任务状态。",
        "需要本机飞书 CLI 的日历或任务读取授权。",
        "默认读取主日历，任务需另行勾选。",
    ),
    "lark-docs": (
        "飞书文档",
        "docs.lark",
        "收录近期文档活动及选定的知识库。",
        "需要本机飞书 CLI 的文档或知识库读取授权。",
        "默认只收录近期编辑过的文档信息，正文需另行勾选。",
    ),
    "lark-im": (
        "飞书消息",
        "im.lark",
        "收录明确选中的私聊或群聊消息。",
        "需要本机飞书 CLI 的用户身份与消息读取授权。",
        "仅对指定会话读取消息，排除名单优先。请先确认有权收录。",
    ),
    "lark-meetings": (
        "飞书会议",
        "meetings.lark",
        "整理近期已结束的会议。",
        "需要本机飞书 CLI 的会议读取授权，会议材料可能需要额外权限。",
        "默认只读取会议信息。收录参会人和会议内容前，请确认已有授权。",
    ),
    "things": (
        "Things 3",
        "tasks.things",
        "读取本机 Things 3 中的任务、计划和截止日期。",
        "需要 macOS、Things 3 和系统自动化授权。",
        "默认读取未完成任务，不访问应用数据库。",
    ),
}


# Available even when a package is temporarily unreadable. Do not derive this
# ownership index from a community catalog or an installed manifest.
BUNDLED_SOURCES = {scope.PREFIX + slug: info[1] for slug, info in _LABELS.items()}
BUNDLED_SOURCE_LABELS = {
    (scope.PREFIX + slug, info[1]): info[0] for slug, info in _LABELS.items()
}


class BundleError(Exception):
    def __init__(self, code: str, status: int = 409, field: str = ""):
        super().__init__(code)
        self.code = code
        self.status = status
        self.field = field


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _manifest(slug: str, metadata: bytes) -> dict:
    name, source, description, permission, hint = _LABELS[slug]
    item = json.loads(metadata)
    if item["id"] != scope.PREFIX + slug or item["source_namespace"] != source:
        raise BundleError("bundle_invalid", 503)
    fields = [
        {
            "description": "",
            "required": False,
            "secret": False,
            "placeholder": "",
            "options": [],
            **f,
        }
        for f in scope.FIELDS[slug]
    ]
    access = (
        "其余符合条件的新记录可供你手动连接的本机 Agent 使用。"
        if slug == "mail"
        else "新收录内容仅供你手动连接的本机 Agent 使用。"
    )
    return {
        **item,
        "name": name,
        "description": description,
        "disclaimer": f"{permission}{hint}{access}",
        "default_privacy": "shareable",
        "default_device_bound": True,
        "platforms": ["darwin"] if slug == "things" else item["platforms"],
        "settings_schema": fields,
        "actions": [
            {
                "id": "sync",
                "label": "立即同步",
                "description": "按已确认的范围同步。",
                "command": ["python3", "{plugin_dir}/scripts/bundled_sync.py"],
            }
        ],
    }


def assemble_bundle(slug: str, files: dict[str, bytes], scope_source: bytes) -> bytes:
    """Recreate a byte-identical archive from reviewable first-party and MIT source files."""
    manifest = _manifest(slug, files[f"{slug}.json"])
    parts = {
        "LICENSE": files["LICENSE"],
        "manifest.json": json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode(),
        "scripts/bundled_scope.py": scope_source,
        "scripts/bundled_sync.py": files[f"{slug}.py.txt"],
        "scripts/rm_plugin_sdk.py": files["rm_plugin_sdk.py.txt"],
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, data in parts.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, data)
    return output.getvalue()


def _asset(name: str, lock: dict) -> bytes:
    path = ASSETS / name
    if path.is_symlink() or not path.is_file():
        raise BundleError("bundle_invalid", 503)
    data = path.read_bytes()
    if _digest(data) != lock["files"][name]:
        raise BundleError("bundle_invalid", 503)
    return data


def _lock() -> dict:
    try:
        path = ASSETS / "lock.json"
        if ASSETS.is_symlink() or path.is_symlink() or SCOPE_SOURCE.is_symlink():
            raise BundleError("bundle_invalid", 503)
        lock = json.loads(path.read_bytes())
        if set(lock["packages"]) != set(_LABELS) or lock["scope_sha256"] != _digest(
            SCOPE_SOURCE.read_bytes()
        ):
            raise BundleError("bundle_invalid", 503)
        return lock
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise BundleError("bundle_invalid", 503) from exc


def _archive(slug: str, lock: dict) -> tuple[bytes, str]:
    names = ("LICENSE", "rm_plugin_sdk.py.txt", f"{slug}.json", f"{slug}.py.txt")
    files = {name: _asset(name, lock) for name in names}
    blob = assemble_bundle(slug, files, SCOPE_SOURCE.read_bytes())
    digest = lock["packages"][slug]
    if _digest(blob) != digest:
        raise BundleError("bundle_invalid", 503)
    return blob, digest


def is_reviewed_bundle(manifest: ConnectorManifest, digest: str) -> bool:
    if not digest or BUNDLED_SOURCES.get(manifest.id) != manifest.source_namespace:
        return False
    try:
        return digest == _lock()["packages"][manifest.id.removeprefix(scope.PREFIX)]
    except BundleError:
        return False


def _installed(manager: PluginManager) -> dict[str, set[str]]:
    sources: dict[str, set[str]] = {}
    root = manager.plugins_dir
    if root.is_symlink() or manager.state_path.is_symlink():
        raise BundleError("invalid_plugin_state")
    if root.is_dir():
        for path in root.iterdir():
            if path.name.startswith(".") or path.is_symlink() or not path.is_dir():
                continue
            manifest = path / "manifest.json"
            if manifest.is_symlink() or not manifest.is_file():
                continue
            try:
                m = manager._load_manifest(path)
            except (ValueError, OSError):
                continue
            sources.setdefault(m.source_namespace, set()).add(path.name)
    return sources


def list_bundled(manager: PluginManager) -> list[dict[str, Any]]:
    lock = _lock()
    already = _installed(manager)
    state, corrupt = read_json_dict_safe(manager.state_path, backup_invalid=False)
    state = state or {}
    enabled = state.get("enabled", {})
    overrides = state.get("privacy_overrides", {})
    if (
        corrupt
        or not isinstance(enabled, dict)
        or not isinstance(overrides, dict)
        or any(type(value) is not bool for value in enabled.values())
    ):
        raise BundleError("invalid_plugin_state")
    modules, broken = load_builtin_modules_config(manager.root, read_only=True)
    items = []
    for slug, (_, source, _, permission, hint) in _LABELS.items():
        m = _manifest(slug, _asset(f"{slug}.json", lock))
        pid = m["id"]
        builtin = source in BUILTIN_OFFICIAL_NAMESPACES
        module = modules.get("modules", {}).get(source, {})
        module_disabled = builtin and (
            broken
            or module.get("enabled") is False
            or module.get("privacy_tier") not in (None, "shareable")
        )
        registered = already.get(source, set())
        installed = pid in registered
        occupied = manager.plugins_dir / pid
        conflict = bool(registered - {pid}) or (
            not installed and (occupied.exists() or occupied.is_symlink())
        )
        paused = overrides.get(pid) not in (None, "shareable") or (
            not installed and enabled.get(pid) is False
        )
        supported = sys.platform in m["platforms"]
        items.append(
            {
                **{
                    key: m[key]
                    for key in (
                        "id",
                        "name",
                        "source_namespace",
                        "icon",
                        "description",
                        "settings_schema",
                        "default_device_bound",
                        "version",
                    )
                },
                "installed": installed,
                "enabled": installed
                and enabled.get(pid) is True
                and not module_disabled
                and not paused,
                "conflict": conflict,
                "builtin": builtin,
                "permission_hint": permission,
                "scope_hint": hint,
                "module_disabled": module_disabled,
                "available": supported and not conflict and not paused and not module_disabled,
            }
        )
    return sorted(items, key=lambda item: not item["installed"])


def _save_scope(path: Path, data: bytes) -> bool:
    """Persist a complete scope before enabling. Never replace an existing owner file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".bundled-") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
        try:
            os.link(handle.name, path)
        except FileExistsError as exc:
            # An uninstall retains user data. A fresh confirmation may reuse the
            # identical settings, but cannot erase an exclusion or a legacy override.
            if path.is_symlink() or not path.is_file():
                raise BundleError("existing_config") from exc
            saved, corrupt = read_json_dict_safe(path, backup_invalid=False)
            if corrupt or json.dumps(saved, ensure_ascii=False, sort_keys=True).encode() != data:
                raise BundleError("existing_config") from exc
            return False
    return True


def connect_bundled(manager: PluginManager, plugin_id: str, config: dict) -> dict:
    if (
        not plugin_id.startswith(scope.PREFIX)
        or plugin_id.removeprefix(scope.PREFIX) not in _LABELS
    ):
        raise BundleError("unknown_connector", 404)
    slug = plugin_id.removeprefix(scope.PREFIX)
    lock = _lock()
    raw, digest = _archive(slug, lock)
    manifest = ConnectorManifest.model_validate(_manifest(slug, _asset(f"{slug}.json", lock)))
    # Exclude installers and action execution until both scope and enabled state are durable.
    with manager._daemon_lock(plugin_id), manager._action_lock(plugin_id):
        entry = next(item for item in list_bundled(manager) if item["id"] == plugin_id)
        if entry["conflict"] or entry["installed"]:
            raise BundleError("already_installed" if entry["installed"] else "namespace_conflict")
        if not entry["available"]:
            raise BundleError(
                "module_disabled" if entry["module_disabled"] else "connector_unavailable"
            )
        try:
            approved = scope.normalize_scope(slug, config, manager.root)
        except scope.ScopeError as exc:
            raise BundleError("invalid_scope", 422, exc.key) from exc
        path = manager.resolve_config_path(manifest)
        data = json.dumps(approved, ensure_ascii=False, sort_keys=True).encode()
        created = _save_scope(path, data)
        try:
            manager.install_from_zip_bytes(
                raw, origin=f"bundled:{manifest.version}", expected_sha256=digest
            )
        except Exception:
            # Never overwrite an owner's pre-existing scope or erase concurrent changes.
            if created and not path.is_symlink() and path.is_file() and path.read_bytes() == data:
                path.unlink()
            raise
    return {
        "ok": True,
        "id": plugin_id,
        "source_namespace": manifest.source_namespace,
        "installed": True,
        "enabled": True,
    }
