"""Scope checks shared by Workbench and the bundled Python 3.9+ sync processes."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

PREFIX = "rawmemory-connector-"


def _switch(key: str, label: str, default: bool = False) -> dict:
    return {"key": key, "label": label, "type": "boolean", "default": default}


def _items(key: str, label: str, hint: str, *, required: bool = False) -> dict:
    return {
        "key": key,
        "label": label,
        "type": "string_list",
        "default": [],
        "required": required,
        "placeholder": hint,
        "description": "每行一项。目录请填写完整路径。" if key in PATHS else "每行一项。",
    }


PATHS = {
    "ics_dirs",
    "watch_paths",
    "vault_paths",
    "download_vault_paths",
    "repo_paths",
    "mail_dirs",
    "manifest_dirs",
    "export_dirs",
}
# These are choices of what to collect. They never supply credentials, a command, or a Hub URL.
FIELDS = {
    "apple-calendar": [
        _switch("use_apple_calendar_jxa", "读取 Apple 日历", True),
        _switch("include_reminders", "同时读取 Apple 提醒事项"),
        _items("exclude_calendars", "排除的日历名称", "私人日历"),
        _items("ics_dirs", "另选 .ics 文件目录", "~/Exports/Calendar"),
    ],
    "obsidian": [
        _items("vault_paths", "笔记库目录", "~/Notes/Work", required=True),
        _items("exclude_folders", "额外排除的文件夹", "Private"),
        _items("download_vault_paths", "允许分批下载云端 Markdown 的已选库（可留空，每轮最多 3 篇）", "~/Notes/Work"),
    ],
    "github": [
        _switch("sync_prs", "我提交或评审的合并请求", True),
        _switch("sync_issues", "我创建的议题", True),
        _switch("sync_commits", "我提交的代码记录"),
        _switch("sync_stars", "我收藏的仓库"),
        _items("commit_repos", "补采默认分支所有作者近 30 天的提交（最多 8 个仓库）", "owner/repo"),
        _items("repos", "额外读取工作流和发布记录的仓库", "owner/repo"),
    ],
    "filesystem": [
        _items("watch_paths", "收录目录", "~/Documents/Project", required=True),
        _items("exclude_folders", "额外排除的子目录", "Private"),
        _switch("extract_text_preview", "提取文档正文预览"),
    ],
    "git-local": [
        _items("repo_paths", "Git 仓库根目录", "~/Projects/example", required=True),
        _switch("sync_commits", "近期提交", True),
        _switch("sync_worktrees", "分支与工作树状态", True),
        _switch("sync_tags", "本地标签"),
    ],
    "linear": [
        {
            "key": "auth_mode",
            "label": "读取方式",
            "type": "select",
            "default": "linear_cli",
            "options": [
                {"value": "linear_cli", "label": "已登录的 Linear CLI"},
                {"value": "export_only", "label": "本地 JSON 导出"},
            ],
        },
        _items("team_keys", "仅收录指定团队的事项", "ENG"),
        _items("export_dirs", "JSON 导出目录（选择本地导出时必填）", "~/Exports/Linear"),
        _switch("sync_projects", "同时读取项目与里程碑"),
    ],
    "releases": [
        _items("manifest_dirs", "本地发布清单目录", "~/Exports/Releases"),
        _items("repos", "GitHub 部署所在仓库", "owner/repo"),
        _items("vercel_projects", "Vercel 项目", "example-app"),
        _items("asc_apps", "App Store Connect 应用 ID", "123456789"),
    ],
    "mail": [
        _items("mail_dirs", "邮件导出目录（.eml 或 .mbox）", "~/Exports/Mail"),
        _switch("enable_gmail_api", "直连已单独授权的 Gmail API，最近 14 天，仅本人可见"),
        _switch("enable_gmail_cli", "使用旧版 Gmail CLI 读取最近 14 天邮件"),
        _switch("enable_lark_mail_cli", "读取已登录的飞书邮箱最近 14 天邮件"),
    ],
    "lark-calendar": [
        _switch("sync_calendar", "读取我的飞书日历", True),
        _switch("sync_tasks", "同时读取我的任务"),
        _items(
            "calendar_ids",
            "指定日历 ID（留空使用主日历）",
            "feishu.cn_example@group.calendar.feishu.cn",
        ),
    ],
    "lark-docs": [
        _switch("sync_edited_docs", "我近期编辑的文档", True),
        _switch("sync_commented_docs", "我近期评论的文档"),
        _switch("sync_opened_docs", "我近期访问的文档"),
        _items("wiki_space_ids", "额外收录的知识库 ID", "123456789"),
        _switch("fetch_doc_body", "提取所选文档的正文"),
    ],
    "lark-im": [
        _items("allow_chat_ids", "只收录这些飞书会话 ID", "oc_example", required=True),
        _items("exclude_chat_ids", "排除的会话 ID（优先）", "oc_excluded"),
        _switch("exclude_muted", "跳过免打扰会话", True),
        _switch("include_thread_replies", "同时读取所选会话的话题回复"),
    ],
    "lark-meetings": [
        _switch("include_participants", "参会人名单"),
        _switch("include_notes", "会议笔记"),
        _switch("include_minutes", "会议纪要"),
        _switch("include_transcript", "逐字稿（需同时勾选会议纪要）"),
    ],
    "things": [
        _switch("include_completed", "同时读取已完成的任务"),
        _switch("include_canceled", "同时读取已取消的任务"),
    ],
}

# These values are applied at every run even if the settings file was edited outside Workbench.
FIXED = {
    "git-local": {"scan_roots": []},
    "linear": {"sync_issues": True},
    "lark-calendar": {"include_related_tasks": False, "include_declined_events": False},
    "lark-docs": {"include_my_library": False},
    "lark-im": {"include_reactions": False},
    "things": {"use_jxa": True},
    "mail": {"gmail_cli_path": ""},
}
ANY_OF = {
    "apple-calendar": ("use_apple_calendar_jxa", "include_reminders", "ics_dirs"),
    "github": ("sync_prs", "sync_issues", "sync_commits", "sync_stars", "repos", "commit_repos"),
    "git-local": ("sync_commits", "sync_tags", "sync_worktrees"),
    "releases": ("manifest_dirs", "repos", "vercel_projects", "asc_apps"),
    "mail": ("mail_dirs", "enable_gmail_cli", "enable_gmail_api", "enable_lark_mail_cli"),
    "lark-calendar": ("sync_calendar", "sync_tasks"),
    "lark-docs": ("sync_edited_docs", "sync_commented_docs", "sync_opened_docs", "wiki_space_ids"),
}
_PATTERNS = {
    "commit_repos": r"[a-zA-Z0-9][a-zA-Z0-9_.-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*",
    "allow_chat_ids": r"oc_[a-zA-Z0-9_-]+",
    "exclude_chat_ids": r"oc_[a-zA-Z0-9_-]+",
    "repos": r"[a-zA-Z0-9][a-zA-Z0-9_.-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*",
    "team_keys": r"[a-zA-Z0-9][a-zA-Z0-9_-]*",
    "vercel_projects": r"[a-zA-Z0-9][a-zA-Z0-9_.-]*",
    "asc_apps": r"[0-9]+",
    "calendar_ids": r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*",
    "wiki_space_ids": r"[0-9]+",
}


class ScopeError(ValueError):
    """An actionable field key, never its submitted value."""

    def __init__(self, key: str):
        self.key = key
        super().__init__("invalid_scope")


def _directory(value: str, key: str, data_dir: Path) -> str:
    if not value.startswith(("/", "~/")) and not (os.name == "nt" and Path(value).is_absolute()):
        raise ScopeError(key)
    path = Path(value).expanduser()
    home = Path.home().resolve()
    try:
        if ".." in path.parts or path.is_symlink():
            raise ScopeError(key)
        if any(
            part.is_symlink() and part not in (Path("/tmp"), Path("/var")) for part in path.parents
        ):
            raise ScopeError(key)
        path = path.resolve(strict=True)
        protected = [home, data_dir.resolve()]
        if (
            not path.is_dir()
            or len(path.parts) < 3
            or any(path == p or path in p.parents for p in protected)
            or protected[1] in path.parents
            or any(
                s.lower()
                in {
                    ".ssh",
                    ".gnupg",
                    ".aws",
                    ".kube",
                    ".git",
                    ".codex",
                    ".config",
                    "keychains",
                    "group containers",
                    "containers",
                }
                for s in path.parts
            )
        ):
            raise ScopeError(key)
        # The app-specific iCloud container is below Library. Only accept
        # a named vault there, never its parent or arbitrary app containers.
        library = home / "Library"
        cloud = library / "Mobile Documents"
        if library == path or library in path.parents:
            marker = path / ".obsidian"
            if (
                key not in ("vault_paths", "download_vault_paths")
                or not any(
                    base in path.parents
                    for base in (cloud / "iCloud~md~obsidian" / "Documents", cloud / "com~apple~CloudDocs")
                )
                or marker.is_symlink()
                or not marker.is_dir()
            ):
                raise ScopeError(key)
        if any(
            p == path or p in path.parents
            for p in (
                Path("/System"),
                Path("/Library"),
                Path("/etc").resolve(),
                Path("/private/var/db"),
                Path("/Applications"),
            )
        ):
            raise ScopeError(key)
        if key == "repo_paths" and (not (path / ".git").exists() or (path / ".git").is_symlink()):
            raise ScopeError(key)
    except (OSError, RuntimeError) as exc:
        raise ScopeError(key) from exc
    return str(path)


def normalize_scope(slug: str, raw: dict[str, Any], data_dir: Path) -> dict:
    if slug not in FIELDS or not isinstance(raw, dict):
        raise ScopeError("config")
    fields = FIELDS[slug]
    if set(raw) - {f["key"] for f in fields}:
        raise ScopeError("config")
    out = {}
    for f in fields:
        key = f["key"]
        value = raw.get(key, f["default"])
        if f["type"] == "boolean":
            if type(value) is not bool:
                raise ScopeError(key)
        elif f["type"] == "select":
            if value not in [opt["value"] for opt in f["options"]]:
                raise ScopeError(key)
        else:
            if isinstance(value, str):
                value = re.split(r"[\n,]", value.strip()) if value.strip() else []
            if not isinstance(value, list) or len(value) > 100 or (not value and f.get("required")):
                raise ScopeError(key)
            values = []
            for item in value:
                if (
                    not isinstance(item, str)
                    or not item.strip()
                    or len(item) > 1024
                    or re.search(r"[\x00-\x1f\x7f]", item)
                ):
                    raise ScopeError(key)
                item = item.strip()
                if key in PATHS:
                    item = _directory(item, key, data_dir)
                elif key in _PATTERNS and not re.fullmatch(_PATTERNS[key], item):
                    raise ScopeError(key)
                if item not in values:
                    values.append(item)
            value = values
        out[key] = value
    if slug in ANY_OF and not any(out[k] for k in ANY_OF[slug]):
        raise ScopeError(ANY_OF[slug][0])
    if slug == "obsidian":
        if not set(out["download_vault_paths"]) <= set(out["vault_paths"]):
            raise ScopeError("download_vault_paths")
        if not out["download_vault_paths"]:
            del out["download_vault_paths"]
    if slug == "github":
        if len(out["commit_repos"]) > 8 or any(
            repo.lower().endswith(".git") for repo in out["commit_repos"]
        ):
            raise ScopeError("commit_repos")
        if not out["commit_repos"]:
            del out["commit_repos"]
    if slug == "mail":
        if out["enable_gmail_api"] and out["enable_gmail_cli"]:
            raise ScopeError("enable_gmail_api")
        if not out["enable_gmail_api"]:
            # Preserve the exact pre-API approval shape, including on reinstall.
            del out["enable_gmail_api"]
    if slug == "linear" and (out["auth_mode"] == "export_only") != bool(out["export_dirs"]):
        raise ScopeError("export_dirs")
    if slug == "lark-im" and not set(out["allow_chat_ids"]) - set(out["exclude_chat_ids"]):
        raise ScopeError("allow_chat_ids")
    if slug == "lark-calendar" and out["calendar_ids"] and not out["sync_calendar"]:
        raise ScopeError("calendar_ids")
    if slug == "lark-meetings" and out["include_transcript"] and not out["include_minutes"]:
        raise ScopeError("include_minutes")
    if slug == "things" and sys.platform != "darwin":
        raise ScopeError("platform")
    if (
        slug == "apple-calendar"
        and sys.platform != "darwin"
        and (out["use_apple_calendar_jxa"] or out["include_reminders"])
    ):
        raise ScopeError("platform")
    return out


def runtime_options(slug: str, approved: dict, defaults: dict) -> dict:
    cfg = {**defaults, **approved, **FIXED.get(slug, {})}
    if slug in {"obsidian", "filesystem"}:
        cfg["exclude_folders"] = sorted(
            set(defaults.get("exclude_folders", [])) | set(approved["exclude_folders"])
        )
    if slug == "github":
        cfg["commit_repos"] = approved.get("commit_repos", [])
        cfg.update(sync_workflows=bool(cfg["repos"]), sync_releases=bool(cfg["repos"]))
    if slug == "obsidian":
        cfg["download_vault_paths"] = approved.get("download_vault_paths", [])
    if slug == "mail":
        cfg.update(
            enable_gmail_api=approved.get("enable_gmail_api") is True,
            days_back="14",
            gmail_query="newer_than:14d -in:trash -in:spam",
        )
    if slug == "lark-docs":
        cfg["sync_wiki_spaces"] = bool(cfg["wiki_space_ids"])
    if slug == "releases":
        cfg.update(
            sync_github_deployments=bool(cfg["repos"]),
            sync_vercel=bool(cfg["vercel_projects"]),
            sync_appstore_connect=bool(cfg["asc_apps"]),
            sync_release_manifests=bool(cfg["manifest_dirs"]),
        )
    return cfg


def _controls(read_regular, path: Path, *, missing=None) -> dict:
    if path.parent.is_symlink() or path.is_symlink():
        raise ScopeError("config")
    data = read_regular(path)
    if data is None and missing is not None:
        return missing
    parsed = json.loads(data)
    if not isinstance(parsed, dict):
        raise ScopeError("config")
    return parsed


def _require_enabled(read_regular, data_dir: Path, plugin_id: str, source: str) -> None:
    state = _controls(read_regular, data_dir / "plugins" / "plugins_state.json")
    overrides = state.get("privacy_overrides", {})
    if state["enabled"].get(plugin_id) is not True or overrides.get(plugin_id) not in (
        None,
        "shareable",
    ):
        raise ScopeError("config")
    if source in {"calendar.local", "dev.github", "notes.obsidian"}:
        modules = _controls(
            read_regular, data_dir / "builtin_modules_config.json", missing={"modules": {}}
        )
        current = modules["modules"].get(source, {})
        if current.get("enabled", True) is not True or current.get("privacy_tier") not in (
            None,
            "shareable",
        ):
            raise ScopeError("config")


def guarded_runtime(base, read_regular, error):
    """Installed next to the connector SDK, with no imports from the desktop application."""

    class ScopedRuntime(base):
        _approved = None

        def ensure_active(self) -> None:
            super().ensure_active()
            slug = self.plugin_id.removeprefix(PREFIX)
            try:
                _require_enabled(read_regular, self.data_dir, self.plugin_id, self.source_namespace)
                raw = _controls(read_regular, self.config_path)
                required = {f["key"] for f in FIELDS[slug]}
                optional = {
                    "mail": "enable_gmail_api",
                    "obsidian": "download_vault_paths",
                    "github": "commit_repos",
                }.get(slug)
                if optional and optional not in raw:
                    required.remove(optional)
                if set(raw) != required:
                    raise ScopeError("config")
                checked = normalize_scope(slug, raw, self.data_dir)
                if self._approved is not None and self._approved != checked:
                    raise ScopeError("config")
            except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
                raise error("privacy_review_required") from None
            self._approved = checked

        def load_config(self, defaults: dict) -> dict:
            self.ensure_active()
            return runtime_options(self.plugin_id.removeprefix(PREFIX), self._approved, defaults)

    return ScopedRuntime
