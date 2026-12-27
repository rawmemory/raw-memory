"""Deterministic, human-readable Project Attribution & Slug Normalization.

Replaces opaque `workspace/<uuid>` hashes, OS/toolchain paths, `$HOME/.git` accidents,
and temporary git worktree slugs with clean canonical project names via:
1. Local git root & worktree parent-repo detection (strictly stopping below `$HOME`).
2. Ignored system/toolchain path filtering (Xcode, `/Library`, `/usr`, `.gemini`, etc.).
3. Structured project mappings in `<data_dir>/entity_registry.json` (brand names,
   codenames, Git repos, domains, issue prefixes, local paths, regex patterns &
   hierarchy) with seamless backward-compatible fallback to `<data_dir>/project_aliases.json`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .atomic_io import read_regular_bytes_bounded
from .entity_registry import EntityRegistry

_MAX_GIT_POINTER_BYTES = 8 * 1024  # 8 KiB hard cap for `.git` worktree pointer files

_GENERIC_DIRS = {
    "",
    "/",
    "users",
    "home",
    "desktop",
    "downloads",
    "documents",
    "tmp",
    "var",
    "private",
    "work",
    "workspace",
    "workspaces",
    "projects",
    "repos",
    "src",
    "code",
    "dev",
    "developer",
    "chatgpt",
    "google",
    "lib",
    "usr",
    "bin",
    "sbin",
    "etc",
    "opt",
    "data",
    "应用",
    "applications",
    "library",
    "volumes",
    "contents",
    "resources",
    "build",
    "dist",
    "venv",
    ".venv",
    "scratch",
    "logs",
    "homebrew",
    "growth",
    "node_modules",
    "application",
    "app",
    "root",
    "testbed",
    "solution",
    "output",
    "outputs",
    "out",
    "input",
    "inputs",
    "img",
    "images",
    "assets",
    "artifacts",
    "tests",
    "test",
    "scripts",
    "docs",
    "config",
    "configs",
    "temp",
    "cache",
    "post",
    "posts",
    "reviews",
    "agent",
    "agents",
    "launchagents",
    "launchdaemons",
    "sessions",
    "session",
    "new-chat",
    "chat",
    "chats",
    "hi",
    "hello",
    "cl",
    "trash",
    ".trash",
    "sleepimage",
    "caches",
    "preferences",
    "containers",
    "macbook",
    "macbook-air",
    "macbook-pro",
    "imac",
    "mac-mini",
    "mac-studio",
    "localhost",
    "default",
    "untitled",
    "unassigned",
    "null",
    "none",
    "undefined",
}

_IGNORED_PATH_MARKERS = (
    ".app/contents/",
    "/system/library/",
    "/library/developer/",
    "/library/application support/",
    "/usr/lib/",
    "/usr/local/",
    "/opt/homebrew/",
    "/.agents/",
    "/.config/orca/",
    "/.gemini/antigravity/brain/",
    "/.gemini/config/",
    "/.gemini/skills/",
    "/.gemini/tmp/",
    "/.codex/sessions/",
    "/.codex/skills/",
    "/.codex/plugins/",
    "/.claude/projects/",
    "/.claude/skills/",
    "/.claude/plugins/",
    "/.local/share/context-hub-v2/",
    "/node_modules/",
)

_GITHUB_REPO_RE = re.compile(
    r"https?://(?:www\.)?(?:github\.com|gitlab\.com)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)"
)
_OPAQUE_PROJECT_RE = re.compile(r"^(?:workspace|unassigned|project)/[0-9a-f-]{16,}$", re.I)
_HEX_FRAGMENT_RE = re.compile(r"^(?:[0-9a-f]{2,12}|[0-9a-f]{6,8}-[0-9a-f]{1,6})$", re.I)
_LONG_HEX_OR_UUID_RE = re.compile(
    r"^(?:[0-9a-f]{12,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.I,
)
_DARWIN_TEMP_SLUG_RE = re.compile(r"^_[a-z0-9_]{10,}$|^[a-z0-9_]*_c0000gn$", re.I)
_NOISE_FILE_EXT_RE = re.compile(
    r"\.(?:err|log|out|tmp|plist|sqlite|sqlite3|db|sock|pid|lock|bak|swp)$",
    re.I,
)


def is_noise_project_slug(value: str | None) -> bool:
    """Return True when a slug is an OS/toolchain/temp/chat-placeholder artifact rather than a real project."""
    raw = str(value or "").strip().lower()
    if not raw:
        return True
    cleaned = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", raw).strip("-.")
    if not cleaned or cleaned in _GENERIC_DIRS:
        return True
    if len(cleaned) == 1 and cleaned.isascii():
        return True
    if _OPAQUE_PROJECT_RE.match(raw):
        return True
    if _NOISE_FILE_EXT_RE.search(cleaned):
        return True
    if _DARWIN_TEMP_SLUG_RE.match(cleaned):
        return True
    if _LONG_HEX_OR_UUID_RE.match(cleaned) and any(ch.isdigit() for ch in cleaned):
        return True
    return bool(_HEX_FRAGMENT_RE.match(cleaned) and any(ch.isdigit() for ch in cleaned))


def _is_user_home_dir(path: Path) -> bool:
    """Return True if path is `/` or `/Users` or `/Users/<user>` or `/home/<user>` or `$HOME`."""
    try:
        resolved = path.resolve()
        home_resolved = Path.home().resolve()
        if resolved == home_resolved:
            return True
    except OSError:
        pass
    parts = [p for p in path.parts if p not in ("/", "\\")]
    if len(parts) <= 1:
        return True
    return len(parts) == 2 and parts[0].lower() in ("users", "home")


def _is_ignored_system_path(text: str) -> bool:
    low = text.replace("\\", "/").lower()
    low_dir = f"{low.rstrip('/')}/"
    if any(marker in low_dir for marker in _IGNORED_PATH_MARKERS):
        return True
    return low_dir.startswith(("/system/", "/usr/", "/opt/", "/applications/", "/bin/", "/sbin/"))


def _resolve_worktree_parent_repo(git_file: Path) -> str | None:
    """If `.git` is a git worktree pointer file, return the main repository directory name."""
    try:
        raw, _st = read_regular_bytes_bounded(git_file, max_bytes=_MAX_GIT_POINTER_BYTES)
        first_line = raw.decode("utf-8", errors="ignore").splitlines()[0].strip()
    except (OSError, ValueError, IndexError):
        return None
    if not first_line.lower().startswith("gitdir:"):
        return None
    gitdir = Path(first_line.split(":", 1)[1].strip())
    if not gitdir.is_absolute():
        gitdir = (git_file.parent / gitdir).resolve()
    parts = list(gitdir.parts)
    for idx, part in enumerate(parts):
        if part == ".git" and idx >= 1:
            return normalize_project_slug(parts[idx - 1])
    return None


def _local_home_username() -> str:
    return Path.home().name.strip().lower()


def normalize_project_slug(value: str, *, allow_home_username: bool = False) -> str | None:
    """Normalize an arbitrary project string into a clean, readable canonical slug."""
    raw = value.strip()
    if not raw or _OPAQUE_PROJECT_RE.match(raw):
        return None
    # Strip trailing .git or leading project:/repo: prefix
    if raw.startswith("project:"):
        raw = raw[len("project:") :]
    elif raw.startswith("repo:"):
        raw = raw.split("/")[-1]
    if raw.endswith(".git"):
        raw = raw[:-4]
    cleaned = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", raw).strip("-.").lower()
    if not cleaned or is_noise_project_slug(cleaned):
        return None
    if not allow_home_username and cleaned == _local_home_username():
        return None
    return cleaned[:64]


def project_from_path(raw_path: str | None) -> str | None:
    """Extract a readable project slug from a local directory path or `file://` URI."""
    if not raw_path or not isinstance(raw_path, str):
        return None
    text = raw_path.strip()
    if not text:
        return None
    if text.startswith("file://"):
        parsed = urlsplit(text)
        if parsed.netloc not in ("", "localhost"):
            return None
        text = unquote(parsed.path)

    if _is_ignored_system_path(text):
        return None

    p = Path(text)
    if _is_user_home_dir(p):
        return None

    # If the path exists locally on disk, walk upward to find the nearest git repo root,
    # strictly stopping BEFORE `$HOME` so a dotfiles `~/.git` never hijacks unrelated projects.
    try:
        if p.exists():
            curr = p if p.is_dir() else p.parent
            for _ in range(6):
                if _is_user_home_dir(curr):
                    break
                dot_git = curr / ".git"
                if not dot_git.is_symlink() and dot_git.is_file():
                    wt_parent = _resolve_worktree_parent_repo(dot_git)
                    if wt_parent:
                        return wt_parent
                if dot_git.exists():
                    slug = normalize_project_slug(curr.name)
                    if slug:
                        return slug
                if curr.parent == curr:
                    break
                curr = curr.parent
    except OSError:
        pass

    # Fallback: take the last non-generic path component (ignoring user home segment)
    parts = [part for part in p.parts if part and part not in ("/", "\\")]
    home_name = _local_home_username()
    for idx in range(len(parts) - 1, -1, -1):
        part = parts[idx]
        if idx == 1 and parts[0].lower() in ("users", "home"):
            continue
        # Skip filenames with extensions when a parent folder exists (except meaningful document stems)
        if "." in part and len(parts) > 1 and not part.startswith("."):
            suffix = Path(part).suffix.lower()
            stem = Path(part).stem
            # Keep meaningful project-like document stems only if parent is generic (e.g. Growth/my-product-playbook.md)
            if suffix in {".md", ".markdown", ".pdf", ".doc", ".docx", ".txt"} and len(stem) >= 6:
                parent_slug = normalize_project_slug(parts[idx - 1]) if idx > 0 else None
                if parent_slug is None:
                    stem_slug = normalize_project_slug(stem)
                    if stem_slug:
                        return stem_slug
            continue
        if part.strip().lower() == home_name and idx > 1 and parts[idx - 1].lower() == "obsidian":
            return "obsidian"
        slug = normalize_project_slug(part)
        if slug:
            return slug
    return None


def project_from_url(url: str | None) -> str | None:
    """Derive a canonical project slug from a GitHub/GitLab repository URL."""
    if not url or not isinstance(url, str):
        return None
    m = _GITHUB_REPO_RE.search(url)
    if m:
        return normalize_project_slug(m.group(2))
    return None


class ProjectResolver:
    """Resolves canonical project names from explicit metadata, paths, URLs, anchors, aliases & registry."""

    def __init__(
        self,
        alias_file: Path | None = None,
        *,
        registry: EntityRegistry | None = None,
        registry_file: Path | None = None,
    ):
        self.alias_file = alias_file
        if registry is not None:
            self.registry = registry
            if self.alias_file is None:
                self.alias_file = registry.legacy_alias_path
        else:
            self.registry = EntityRegistry(
                registry_file=registry_file,
                legacy_alias_file=alias_file,
            )
        self._aliases: dict[str, str] = {}
        self._patterns: list[tuple[re.Pattern[str], str]] = []
        self._hierarchy: dict[str, str] = {}
        self._sync_mirrors()

    def _sync_mirrors(self) -> None:
        self._aliases = dict(self.registry._legacy_aliases)
        for alias_key, targets in self.registry._proj_alias_map.items():
            if len(targets) == 1:
                self._aliases[alias_key] = next(iter(targets))
        self._patterns = list(self.registry._proj_patterns)
        self._hierarchy = self.registry.hierarchy_map()

    def reload_aliases(self) -> None:
        self.registry.reload()
        self._sync_mirrors()

    def parent_of(self, slug: str | None) -> str | None:
        """Return configured canonical parent project slug (if any)."""
        if not slug:
            return None
        return self.registry.parent_of(slug)

    def children_of(self, slug: str | None) -> list[str]:
        """Return sorted direct child project slugs configured under `slug`."""
        if not slug:
            return []
        return self.registry.children_of(slug)

    def ancestors_of(self, slug: str | None) -> list[str]:
        """Return cycle-safe ancestor chain `[parent, grandparent, ...]`."""
        if not slug:
            return []
        return self.registry.ancestors_of(slug)

    def hierarchy_map(self) -> dict[str, str]:
        """Return a copy of `{child_slug: parent_slug}` mappings."""
        return self.registry.hierarchy_map()

    def apply_alias(self, slug: str | None) -> str | None:
        if not slug:
            return None
        resolved = self.registry.resolve_project_alias(slug)
        if resolved:
            return resolved
        return slug

    def _apply_alias(self, slug: str | None) -> str | None:
        return self.apply_alias(slug)

    def resolve_scope(self, project: str | None) -> str | None:
        """Keep an explicit filter even when it is too generic for automatic attribution."""
        requested = (project or "").strip()
        if not requested:
            return None
        if reg_hit := self.registry.resolve_project_alias(requested):
            return reg_hit
        if reg_path := self.registry.resolve_project_by_path(requested):
            return reg_path
        return self.resolve({"project": requested}) or requested

    def resolve(
        self,
        event: dict[str, Any],
        anchors: list[str] | None = None,
        *,
        prefer_path: bool = False,
        resolve_path: Callable[[str | None], str | None] = project_from_path,
    ) -> str | None:
        context = event.get("context") or {}
        content = event.get("content") or {}

        def _from_paths() -> str | None:
            for cand in (
                context.get("cwd"),
                context.get("workspace"),
                context.get("workspace_path"),
                context.get("repo_root"),
            ):
                if isinstance(cand, str) and cand.strip():
                    if reg_path := self.registry.resolve_project_by_path(cand):
                        return reg_path
                    from_p = resolve_path(cand)
                    if from_p:
                        return self._apply_alias(from_p)
            for cand in (
                context.get("vault_path"),
                context.get("file_path"),
                context.get("doc_path"),
            ):
                if isinstance(cand, str) and cand.strip():
                    if reg_path := self.registry.resolve_project_by_path(cand):
                        return reg_path
                    # Avoid letting relative doc paths (e.g. "specs/auth.md") clobber explicit project slugs.
                    if cand.strip().startswith(("/", "~", "file://")):
                        from_p = resolve_path(cand)
                        if from_p:
                            return self._apply_alias(from_p)
            return None

        def _from_explicit() -> str | None:
            for cand in (
                event.get("project"),
                context.get("project"),
                event.get("project_hint"),
                context.get("project_hint"),
            ):
                if isinstance(cand, str) and cand.strip():
                    if reg_hit := self.registry.resolve_project_alias(cand):
                        return reg_hit
                    if cand.startswith(("/", "~", "file://")):
                        if reg_path := self.registry.resolve_project_by_path(cand):
                            return reg_path
                        from_p = resolve_path(cand)
                        if from_p:
                            return self._apply_alias(from_p)
                    slug = normalize_project_slug(cand)
                    if slug:
                        return self._apply_alias(slug)
            return None

        if prefer_path:
            # Used during project reconciliation so a stale/polluted stored slug (e.g. from ~/.git)
            # yields to the real underlying cwd/repo path when available.
            if resolved := _from_paths():
                return resolved
            if resolved := _from_explicit():
                return resolved
        else:
            if resolved := _from_explicit():
                return resolved
            if resolved := _from_paths():
                return resolved

        # 3. URL / locator / explicit repo / domain / issue key hints
        for cand in (
            content.get("url_norm"),
            content.get("url"),
            content.get("source_url"),
            context.get("source_url"),
            (event.get("provenance") or {}).get("locator"),
        ):
            if isinstance(cand, str) and cand.strip():
                if reg_repo := self.registry.resolve_project_by_repo(cand):
                    return reg_repo
                if reg_dom := self.registry.resolve_project_by_domain(cand):
                    return reg_dom
                from_u = project_from_url(cand)
                if from_u:
                    return self._apply_alias(from_u)

        for repo_cand in (context.get("repo"), context.get("repository")):
            if isinstance(repo_cand, str) and repo_cand.strip():
                if reg_repo := self.registry.resolve_project_by_repo(repo_cand):
                    return reg_repo
                slug = normalize_project_slug(f"repo:{repo_cand}")
                if slug:
                    return self._apply_alias(slug)

        for iss_cand in (
            context.get("issue_key"),
            context.get("work_item_key"),
            context.get("work_item_id"),
            context.get("ticket_id"),
            context.get("linked_issue"),
            context.get("identifier"),
        ):
            if (
                isinstance(iss_cand, str)
                and iss_cand.strip()
                and (reg_iss := self.registry.resolve_project_by_issue(iss_cand))
            ):
                return reg_iss

        if (
            isinstance(context.get("domain"), str)
            and context["domain"].strip()
            and (reg_dom := self.registry.resolve_project_by_domain(context["domain"]))
        ):
            return reg_dom

        # 4. Anchors (`repo:` / `pr:` -> `issue:` / `work_item:` -> `domain:` -> `project:` -> `path:`)
        anchor_list = anchors or []
        for anchor in anchor_list:
            if anchor.startswith("repo:"):
                if reg_repo := self.registry.resolve_project_by_repo(anchor):
                    return reg_repo
                slug = normalize_project_slug(anchor)
                if slug:
                    return self._apply_alias(slug)
            elif anchor.startswith("pr:"):
                repo_part = anchor[len("pr:") :].split("#", 1)[0]
                if reg_repo := self.registry.resolve_project_by_repo(repo_part):
                    return reg_repo
                slug = normalize_project_slug(f"repo:{repo_part}")
                if slug:
                    return self._apply_alias(slug)
        for anchor in anchor_list:
            if anchor.startswith(("issue:", "work_item:")) and (
                reg_iss := self.registry.resolve_project_by_issue(anchor)
            ):
                return reg_iss
        for anchor in anchor_list:
            if anchor.startswith("domain:") and (
                reg_dom := self.registry.resolve_project_by_domain(anchor)
            ):
                return reg_dom
        for anchor in anchor_list:
            if anchor.startswith("project:"):
                raw_p = anchor[len("project:") :]
                if reg_hit := self.registry.resolve_project_alias(raw_p):
                    return reg_hit
                slug = normalize_project_slug(anchor)
                if slug:
                    return self._apply_alias(slug)
            elif anchor.startswith("path:"):
                raw_path = anchor[len("path:") :]
                if reg_path := self.registry.resolve_project_by_path(raw_path):
                    return reg_path
                from_p = resolve_path(raw_path)
                if from_p:
                    return self._apply_alias(from_p)

        return None
