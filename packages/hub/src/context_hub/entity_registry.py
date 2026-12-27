"""Structured, fail-closed Project & Person Entity Registry (`entity_registry.json`).

Upgrades legacy `<data_dir>/project_aliases.json` into an auditable local registry while
staying 100% backward compatible with existing `project_aliases.json` files:
  - **Project Mapping**: brand names, internal codenames, Git repo slugs (`owner/repo`),
    domains, issue prefixes (`REC-`), local workspace/vault paths, regex patterns, and
    cycle-safe `parent_project` hierarchies -> canonical `project_id`.
  - **Conservative Person Identity**: multi-platform emails, platform-scoped handles,
    and explicitly confirmed aliases -> canonical `person:<slug>` with strict anti-overmerge
    safeguards (`blocked_aliases`, `do_not_merge`, ambiguity detection, human confirm/split).
  - **Fail-Closed Atomic I/O**: refuses symlinks, uses `read_json_dict_safe` (creating
    `*.corrupt-<ts>` backups on malformed JSON), and writes via `exclusive_file_lock` +
    `atomic_write_json` (`0o600`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from .atomic_io import atomic_write_json, exclusive_file_lock, read_json_dict_safe
from .models import now_ms

REGISTRY_SCHEMA_VERSION = 1
_MAX_AUDIT_ENTRIES = 100

_SELF_ACTOR_TOKENS = frozenset({"self", "owner", "me", "person:self"})
_GENERIC_ACTOR_TOKENS = frozenset(
    {
        "",
        "user",
        "assistant",
        "system",
        "unknown",
        "bot",
        "ai",
        "agent",
        "subagent",
        "automation",
        "worker",
        "coordinator",
        "verifier",
        "reviewer",
        "planner",
        "orchestrator",
        "external_agent",
        "everyone",
        "all",
        "channel",
        "here",
        "admin",
        "moderator",
        "noreply",
        "no-reply",
        "donotreply",
        "do-not-reply",
        "codex",
        "claude",
        "gemini",
        "antigravity",
        "cursor",
        "copilot",
        "anonymous",
        "guest",
        "none",
        "null",
    }
)
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_ISSUE_KEY_PREFIX_RE = re.compile(r"^([A-Za-z]{2,12})(?:-\d{1,7}|-)?$")
_REPO_PAIR_RE = re.compile(r"^(?:repo:)?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?$")
_DOMAIN_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def normalize_person_id(value: str | None) -> str | None:
    """Normalize a person identifier into canonical `person:<slug>` form."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.casefold().startswith("person:"):
        raw = raw[len("person:") :].strip()
    slug = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", raw).strip("-.").casefold()
    if not slug or slug in _GENERIC_ACTOR_TOKENS:
        return None
    return f"person:{slug[:64]}"


def normalize_email(value: str | None) -> str | None:
    """Normalize an email address; ignore noreply / malformed addresses."""
    raw = str(value or "").strip().strip("<>\"'").casefold()
    if raw.startswith("mailto:"):
        raw = raw[len("mailto:") :].strip()
    if raw.startswith("email:"):
        raw = raw[len("email:") :].strip()
    if not raw or not _EMAIL_RE.match(raw):
        return None
    local_part = raw.split("@", 1)[0]
    if local_part in {"noreply", "no-reply", "donotreply", "do-not-reply", "notifications"}:
        return None
    return raw


def normalize_platform(value: str | None) -> str | None:
    """Normalize a platform / channel namespace identifier."""
    raw = str(value or "").strip().casefold()
    if not raw:
        return None
    cleaned = re.sub(r"[^a-z0-9._-]+", "", raw).strip(".-")
    return cleaned[:48] or None


def normalize_handle(value: str | None) -> str | None:
    """Normalize a platform handle (strip leading `@`, lowercase)."""
    raw = str(value or "").strip()
    if raw.startswith("@"):
        raw = raw[1:].strip()
    low = raw.casefold()
    if not low or low in _GENERIC_ACTOR_TOKENS or low in _SELF_ACTOR_TOKENS:
        return None
    return low[:96]


def normalize_alias_token(value: str | None) -> str | None:
    """Normalize a display name or alias token for case-insensitive matching."""
    raw = re.sub(r"\s+", " ", str(value or "").strip()).casefold()
    if raw.startswith("@"):
        raw = raw[1:].strip()
    if not raw or len(raw) < 2:
        return None
    if raw in _GENERIC_ACTOR_TOKENS or raw in _SELF_ACTOR_TOKENS:
        return None
    return raw[:120]


def normalize_issue_prefix(value: str | None) -> str | None:
    """Normalize an issue tracker prefix such as `REC-` or `REC-123` -> `REC`."""
    raw = str(value or "").strip()
    if raw.casefold().startswith(("issue:", "work_item:")):
        raw = raw.split(":", 1)[1].strip()
    m = _ISSUE_KEY_PREFIX_RE.match(raw)
    if not m:
        return None
    return m.group(1).upper()


def normalize_domain_host(value: str | None) -> str | None:
    """Extract normalized lowercase domain host without leading `www.`."""
    raw = str(value or "").strip().casefold()
    if not raw:
        return None
    if raw.startswith("domain:"):
        raw = raw[len("domain:") :].strip()
    if "://" in raw:
        try:
            parts = urlsplit(raw)
        except ValueError:
            return None
        host = (parts.hostname or "").casefold()
    else:
        host = raw.split("/", 1)[0].split(":", 1)[0].strip()
    if host.startswith("www."):
        host = host[4:]
    if not host or not _DOMAIN_HOST_RE.match(host):
        return None
    return host


def normalize_repo_ref(value: str | None) -> tuple[str | None, str | None]:
    """Return `(full_owner_repo, bare_repo_name)` in normalized lowercase form."""
    raw = str(value or "").strip()
    if not raw:
        return None, None
    if "://" in raw:
        try:
            parts = urlsplit(raw)
        except ValueError:
            return None, None
        segs = [s for s in parts.path.split("/") if s]
        if len(segs) >= 2:
            owner = segs[0].casefold()
            repo = segs[1].removesuffix(".git").casefold()
            if owner and repo:
                return f"{owner}/{repo}", repo
        return None, None
    m = _REPO_PAIR_RE.match(raw)
    if m:
        owner = m.group(1).casefold()
        repo = m.group(2).casefold()
        return f"{owner}/{repo}", repo
    cleaned = raw.removeprefix("repo:").removesuffix(".git").strip("/").casefold()
    if cleaned and "/" not in cleaned and re.match(r"^[a-z0-9_.-]{2,80}$", cleaned):
        return None, cleaned
    return None, None


def normalize_path_prefix(value: str | None) -> str | None:
    """Normalize a local directory / vault path prefix for deterministic prefix matching."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.startswith("file://"):
        parsed = urlsplit(raw)
        if parsed.netloc not in ("", "localhost"):
            return None
        raw = unquote(parsed.path)
    if raw.startswith("path:"):
        raw = raw[len("path:") :].strip()
    if raw.startswith("~"):
        try:
            raw = str(Path(raw).expanduser())
        except RuntimeError:
            return None
    norm = raw.replace("\\", "/")
    while "//" in norm:
        norm = norm.replace("//", "/")
    norm = norm.rstrip("/")
    if not norm or norm == "/":
        return None
    return norm.casefold()


def _normalize_project_key(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.casefold().startswith("project:"):
        raw = raw[len("project:") :].strip()
    cleaned = re.sub(r"[^\w\u4e00-\u9fff.-]+", "-", raw).strip("-.").casefold()
    return cleaned[:64] or None


def _dedupe_strs(values: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for val in values or []:
        s = str(val or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _safe_read_json_no_symlink(
    path: Path | None, *, read_only: bool = False,
) -> tuple[dict[str, Any] | None, bool]:
    """Reject symlinks and avoid backup writes when reading a snapshot."""
    if path is None:
        return None, False
    target = Path(path).expanduser()
    if target.is_symlink():
        return None, True
    return read_json_dict_safe(target, backup_invalid=not read_only)


@dataclass
class ProjectRegistryEntry:
    project_id: str
    display_name: str = ""
    parent_project: str | None = None
    aliases: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    issue_prefixes: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)
    patterns: list[str] = field(default_factory=list)
    notes: str = ""
    confirmed: bool = True
    updated_at_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_name": self.display_name or self.project_id,
            "parent_project": self.parent_project,
            "aliases": list(self.aliases),
            "repos": list(self.repos),
            "domains": list(self.domains),
            "issue_prefixes": list(self.issue_prefixes),
            "paths": list(self.paths),
            "patterns": list(self.patterns),
            "notes": self.notes,
            "confirmed": bool(self.confirmed),
            "updated_at_ms": int(self.updated_at_ms or 0),
        }


@dataclass
class PersonRegistryEntry:
    person_id: str
    display_name: str = ""
    role: str = ""
    emails: list[str] = field(default_factory=list)
    handles: dict[str, list[str]] = field(default_factory=dict)
    aliases: list[str] = field(default_factory=list)
    blocked_aliases: list[str] = field(default_factory=list)
    do_not_merge: list[str] = field(default_factory=list)
    confirmed: bool = True
    audit_log: list[dict[str, Any]] = field(default_factory=list)
    updated_at_ms: int = 0

    def to_dict(self, *, include_audit: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "display_name": self.display_name or self.person_id.removeprefix("person:"),
            "role": self.role,
            "emails": list(self.emails),
            "handles": {k: list(v) for k, v in sorted(self.handles.items()) if v},
            "aliases": list(self.aliases),
            "blocked_aliases": list(self.blocked_aliases),
            "do_not_merge": list(self.do_not_merge),
            "confirmed": bool(self.confirmed),
            "updated_at_ms": int(self.updated_at_ms or 0),
        }
        if include_audit:
            out["audit_log"] = list(self.audit_log[-_MAX_AUDIT_ENTRIES:])
        return out


PersonResolutionStatus = Literal["resolved", "self", "scoped", "ambiguous", "unconfirmed", "ignored"]


@dataclass(frozen=True)
class PersonResolution:
    person_id: str | None
    scoped_key: str | None
    status: PersonResolutionStatus
    match_kind: str
    confidence: float
    confirmed: bool
    display_name: str = ""
    candidates: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "person_id": self.person_id,
            "scoped_key": self.scoped_key,
            "status": self.status,
            "match_kind": self.match_kind,
            "confidence": self.confidence,
            "confirmed": self.confirmed,
            "display_name": self.display_name,
            "candidates": list(self.candidates),
        }


class EntityRegistry:
    """Fail-closed local registry for canonical Project Mapping & conservative Person Identity."""

    def __init__(
        self,
        data_dir: Path | None = None,
        *,
        registry_file: Path | None = None,
        legacy_alias_file: Path | None = None,
        read_only: bool = False,
    ) -> None:
        self._read_only = read_only
        base = Path(data_dir).expanduser() if data_dir is not None else None
        if registry_file is not None:
            self.registry_path: Path | None = Path(registry_file).expanduser()
        elif base is not None:
            self.registry_path = base / "entity_registry.json"
        elif legacy_alias_file is not None:
            self.registry_path = Path(legacy_alias_file).expanduser().parent / "entity_registry.json"
        else:
            self.registry_path = None

        if legacy_alias_file is not None:
            self.legacy_alias_path: Path | None = Path(legacy_alias_file).expanduser()
        elif base is not None:
            self.legacy_alias_path = base / "project_aliases.json"
        elif self.registry_path is not None:
            self.legacy_alias_path = self.registry_path.parent / "project_aliases.json"
        else:
            self.legacy_alias_path = None

        self.corrupt_files: list[str] = []
        self._projects: dict[str, ProjectRegistryEntry] = {}
        self._persons: dict[str, PersonRegistryEntry] = {}

        # Legacy & compiled project lookup indexes
        self._legacy_aliases: dict[str, str] = {}
        self._legacy_patterns: list[tuple[re.Pattern[str], str]] = []
        self._legacy_hierarchy: dict[str, str] = {}

        self._proj_alias_map: dict[str, set[str]] = {}
        self._proj_repo_full_map: dict[str, set[str]] = {}
        self._proj_repo_bare_map: dict[str, set[str]] = {}
        self._proj_domain_map: dict[str, set[str]] = {}
        self._proj_issue_prefix_map: dict[str, set[str]] = {}
        self._proj_path_rules: list[tuple[str, str]] = []
        self._proj_patterns: list[tuple[re.Pattern[str], str]] = []
        self._proj_hierarchy: dict[str, str] = {}

        # Conservative person lookup indexes
        self._person_email_map: dict[str, set[str]] = {}
        self._person_handle_map: dict[tuple[str, str], set[str]] = {}
        self._person_alias_map: dict[str, set[str]] = {}

        self.reload()

    def reload(self) -> None:
        """Reload both legacy `project_aliases.json` and `entity_registry.json` fail-closed."""
        self.corrupt_files = []
        self._projects = {}
        self._persons = {}
        self._legacy_aliases = {}
        self._legacy_patterns = []
        self._legacy_hierarchy = {}

        legacy_data, legacy_corrupt = _safe_read_json_no_symlink(
            self.legacy_alias_path, read_only=self._read_only
        )
        if legacy_corrupt and self.legacy_alias_path is not None:
            self.corrupt_files.append(str(self.legacy_alias_path))
        if isinstance(legacy_data, dict):
            self._load_legacy_project_aliases(legacy_data)

        reg_data, reg_corrupt = _safe_read_json_no_symlink(
            self.registry_path, read_only=self._read_only
        )
        if reg_corrupt and self.registry_path is not None:
            self.corrupt_files.append(str(self.registry_path))
        if isinstance(reg_data, dict):
            self._load_structured_registry(reg_data)

        self._rebuild_indexes()

    def _load_legacy_project_aliases(self, data: dict[str, Any]) -> None:
        raw_aliases = data.get("aliases") if isinstance(data.get("aliases"), dict) else data
        for k, v in raw_aliases.items():
            if k in {"patterns", "hierarchy", "schema_version", "projects", "persons"}:
                continue
            if isinstance(k, str) and isinstance(v, str):
                nk = _normalize_project_key(k) or k.strip().casefold()
                nv = _normalize_project_key(v)
                if nk and nv:
                    self._legacy_aliases[nk] = nv
                    raw_low = k.strip().casefold()
                    if raw_low:
                        self._legacy_aliases[raw_low] = nv

        raw_patterns = data.get("patterns")
        if isinstance(raw_patterns, list):
            for item in raw_patterns:
                if not isinstance(item, dict):
                    continue
                pat = item.get("match")
                target = item.get("target")
                if isinstance(pat, str) and isinstance(target, str):
                    nt = _normalize_project_key(target)
                    if nt:
                        try:
                            self._legacy_patterns.append((re.compile(pat, re.I), nt))
                        except re.error:
                            continue

        raw_hierarchy = data.get("hierarchy")
        if isinstance(raw_hierarchy, dict):
            for child_raw, parent_raw in raw_hierarchy.items():
                if not isinstance(child_raw, str) or not isinstance(parent_raw, str):
                    continue
                c_norm = _normalize_project_key(child_raw) or child_raw.strip().casefold()
                p_norm = _normalize_project_key(parent_raw) or parent_raw.strip().casefold()
                if c_norm and p_norm and c_norm != p_norm:
                    self._legacy_hierarchy[c_norm] = p_norm

    def _load_structured_registry(self, data: dict[str, Any]) -> None:
        raw_projects = data.get("projects")
        if isinstance(raw_projects, dict):
            for raw_pid, spec in raw_projects.items():
                if not isinstance(raw_pid, str) or not isinstance(spec, dict):
                    continue
                pid = _normalize_project_key(raw_pid)
                if not pid:
                    continue
                parent = _normalize_project_key(spec.get("parent_project"))
                if parent == pid:
                    parent = None
                entry = ProjectRegistryEntry(
                    project_id=pid,
                    display_name=str(spec.get("display_name") or "").strip() or pid,
                    parent_project=parent,
                    aliases=_dedupe_strs(spec.get("aliases") if isinstance(spec.get("aliases"), list) else []),
                    repos=_dedupe_strs(spec.get("repos") if isinstance(spec.get("repos"), list) else []),
                    domains=_dedupe_strs(spec.get("domains") if isinstance(spec.get("domains"), list) else []),
                    issue_prefixes=_dedupe_strs(
                        [
                            p
                            for x in (spec.get("issue_prefixes") if isinstance(spec.get("issue_prefixes"), list) else [])
                            if (p := normalize_issue_prefix(str(x)))
                        ]
                    ),
                    paths=_dedupe_strs(spec.get("paths") if isinstance(spec.get("paths"), list) else []),
                    patterns=_dedupe_strs(spec.get("patterns") if isinstance(spec.get("patterns"), list) else []),
                    notes=str(spec.get("notes") or "").strip(),
                    confirmed=bool(spec.get("confirmed", True)),
                    updated_at_ms=int(spec.get("updated_at_ms") or 0),
                )
                self._projects[pid] = entry

        raw_persons = data.get("persons")
        if isinstance(raw_persons, dict):
            for raw_id, spec in raw_persons.items():
                if not isinstance(raw_id, str) or not isinstance(spec, dict):
                    continue
                pid = normalize_person_id(raw_id)
                if not pid:
                    continue
                handles_in = spec.get("handles") if isinstance(spec.get("handles"), dict) else {}
                norm_handles: dict[str, list[str]] = {}
                for plat_raw, vals in handles_in.items():
                    plat = normalize_platform(str(plat_raw))
                    if not plat:
                        continue
                    items = vals if isinstance(vals, list) else [vals]
                    cleaned = _dedupe_strs(
                        [h for item in items if (h := normalize_handle(str(item)))]
                    )
                    if cleaned:
                        norm_handles[plat] = cleaned
                audit_raw = spec.get("audit_log") if isinstance(spec.get("audit_log"), list) else []
                audit_clean = [a for a in audit_raw if isinstance(a, dict)][-_MAX_AUDIT_ENTRIES:]
                entry = PersonRegistryEntry(
                    person_id=pid,
                    display_name=str(spec.get("display_name") or "").strip() or pid.removeprefix("person:"),
                    role=str(spec.get("role") or "").strip(),
                    emails=_dedupe_strs(
                        [e for x in (spec.get("emails") if isinstance(spec.get("emails"), list) else []) if (e := normalize_email(str(x)))]
                    ),
                    handles=norm_handles,
                    aliases=_dedupe_strs(spec.get("aliases") if isinstance(spec.get("aliases"), list) else []),
                    blocked_aliases=_dedupe_strs(
                        spec.get("blocked_aliases") if isinstance(spec.get("blocked_aliases"), list) else []
                    ),
                    do_not_merge=_dedupe_strs(
                        [
                            d
                            for x in (spec.get("do_not_merge") if isinstance(spec.get("do_not_merge"), list) else [])
                            if (d := normalize_person_id(str(x))) and d != pid
                        ]
                    ),
                    confirmed=bool(spec.get("confirmed", True)),
                    audit_log=audit_clean,
                    updated_at_ms=int(spec.get("updated_at_ms") or 0),
                )
                self._persons[pid] = entry

    def _rebuild_indexes(self) -> None:
        self._proj_alias_map = {}
        self._proj_repo_full_map = {}
        self._proj_repo_bare_map = {}
        self._proj_domain_map = {}
        self._proj_issue_prefix_map = {}
        self._proj_path_rules = []
        self._proj_patterns = []
        self._proj_hierarchy = {}

        # Structured project entries take priority for alias collisions over legacy aliases.
        for pid, entry in self._projects.items():
            for raw_alias in [pid, entry.display_name, *entry.aliases]:
                if not raw_alias:
                    continue
                low = raw_alias.strip().casefold()
                norm = _normalize_project_key(raw_alias)
                if low:
                    self._proj_alias_map.setdefault(low, set()).add(pid)
                if norm:
                    self._proj_alias_map.setdefault(norm, set()).add(pid)

            for raw_repo in entry.repos:
                full_ref, bare_ref = normalize_repo_ref(raw_repo)
                if full_ref:
                    self._proj_repo_full_map.setdefault(full_ref, set()).add(pid)
                if bare_ref:
                    self._proj_repo_bare_map.setdefault(bare_ref, set()).add(pid)

            for raw_domain in entry.domains:
                host = normalize_domain_host(raw_domain)
                if host:
                    self._proj_domain_map.setdefault(host, set()).add(pid)

            for raw_pref in entry.issue_prefixes:
                pref = normalize_issue_prefix(raw_pref)
                if pref:
                    self._proj_issue_prefix_map.setdefault(pref, set()).add(pid)

            for raw_path in entry.paths:
                np = normalize_path_prefix(raw_path)
                if np:
                    self._proj_path_rules.append((np, pid))

            for pat in entry.patterns:
                try:
                    self._proj_patterns.append((re.compile(pat, re.I), pid))
                except re.error:
                    continue

        # Layer legacy patterns after structured patterns
        self._proj_patterns.extend(self._legacy_patterns)

        # Longest path prefix wins; drop exact-prefix collisions that point to different projects.
        path_targets: dict[str, set[str]] = {}
        for np, pid in self._proj_path_rules:
            path_targets.setdefault(np, set()).add(pid)
        self._proj_path_rules = sorted(
            [(np, next(iter(pids))) for np, pids in path_targets.items() if len(pids) == 1],
            key=lambda kv: len(kv[0]),
            reverse=True,
        )

        # Build cycle-safe project hierarchy (structured overrides legacy)
        pending_edges: dict[str, str] = {}
        for c_raw, p_raw in self._legacy_hierarchy.items():
            c_norm = self.resolve_project_alias(c_raw) or c_raw
            p_norm = self.resolve_project_alias(p_raw) or p_raw
            if c_norm and p_norm and c_norm != p_norm:
                pending_edges[c_norm] = p_norm
        for pid, entry in self._projects.items():
            if entry.parent_project:
                p_norm = self.resolve_project_alias(entry.parent_project) or entry.parent_project
                if p_norm != pid:
                    pending_edges[pid] = p_norm
        for c_slug, p_slug in pending_edges.items():
            seen = {c_slug}
            curr: str | None = p_slug
            acyclic = True
            while curr:
                if curr in seen:
                    acyclic = False
                    break
                seen.add(curr)
                curr = pending_edges.get(curr)
            if acyclic:
                self._proj_hierarchy[c_slug] = p_slug

        # Person lookup indexes (strictly tracking ambiguity via sets!)
        self._person_email_map = {}
        self._person_handle_map = {}
        self._person_alias_map = {}
        for pid, person in self._persons.items():
            blocked = {
                tok
                for raw_b in person.blocked_aliases
                if (tok := normalize_alias_token(raw_b))
            }
            for email in person.emails:
                ne = normalize_email(email)
                if ne:
                    self._person_email_map.setdefault(ne, set()).add(pid)
            for plat, handles in person.handles.items():
                np = normalize_platform(plat)
                if not np:
                    continue
                for h in handles:
                    nh = normalize_handle(h)
                    if nh:
                        self._person_handle_map.setdefault((np, nh), set()).add(pid)
            for raw_name in [person.display_name, *person.aliases]:
                tok = normalize_alias_token(raw_name)
                if tok and tok not in blocked:
                    self._person_alias_map.setdefault(tok, set()).add(pid)

    # ------------------------------------------------------------------
    # Project Resolution Helpers
    # ------------------------------------------------------------------
    def list_projects(self) -> dict[str, dict[str, Any]]:
        return {pid: entry.to_dict() for pid, entry in sorted(self._projects.items())}

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        key = self.resolve_project_alias(project_id) or _normalize_project_key(project_id)
        if not key or key not in self._projects:
            return None
        return {"project_id": key, **self._projects[key].to_dict()}

    def resolve_project_by_repo(self, value: str | None) -> str | None:
        full_ref, bare_ref = normalize_repo_ref(value)
        if full_ref:
            hits = self._proj_repo_full_map.get(full_ref)
            if hits and len(hits) == 1:
                return next(iter(hits))
        if bare_ref:
            hits = self._proj_repo_bare_map.get(bare_ref)
            if hits and len(hits) == 1:
                return next(iter(hits))
        return None

    def resolve_project_by_domain(self, value: str | None) -> str | None:
        host = normalize_domain_host(value)
        if not host:
            return None
        # Exact domain match first
        exact = self._proj_domain_map.get(host)
        if exact and len(exact) == 1:
            return next(iter(exact))
        # Walk parent domain suffixes (e.g. app.cobalt.example.com -> cobalt.example.com)
        labels = host.split(".")
        for idx in range(1, len(labels) - 1):
            suffix = ".".join(labels[idx:])
            hits = self._proj_domain_map.get(suffix)
            if hits and len(hits) == 1:
                return next(iter(hits))
        return None

    def resolve_project_by_issue(self, value: str | None) -> str | None:
        pref = normalize_issue_prefix(value)
        if not pref:
            return None
        hits = self._proj_issue_prefix_map.get(pref)
        if hits and len(hits) == 1:
            return next(iter(hits))
        return None

    def resolve_project_by_path(self, raw_path: str | None) -> str | None:
        norm = normalize_path_prefix(raw_path)
        if not norm:
            return None
        for prefix, pid in self._proj_path_rules:
            if norm == prefix or norm.startswith(prefix + "/"):
                return pid
        return None

    def resolve_project_alias(self, raw: str | None) -> str | None:
        """Resolve a brand name, codename, repo, domain, issue prefix, or pattern to canonical `project_id`."""
        text = str(raw or "").strip()
        if not text:
            return None
        low = text.casefold()
        norm = _normalize_project_key(text)

        # 1. Structured aliases (exact lower or slug) when unambiguous
        for key in (low, norm):
            if not key:
                continue
            hits = self._proj_alias_map.get(key)
            if hits and len(hits) == 1:
                return next(iter(hits))

        # 2. Legacy exact aliases
        for key in (low, norm):
            if key and key in self._legacy_aliases:
                target = self._legacy_aliases[key]
                # Follow one hop into structured registry if aliased again
                if target in self._projects:
                    return target
                hits = self._proj_alias_map.get(target)
                if hits and len(hits) == 1:
                    return next(iter(hits))
                return target

        # 3. Structured repo / domain / issue prefix direct match
        if ("/" in text or text.casefold().startswith("repo:")) and (
            repo_hit := self.resolve_project_by_repo(text)
        ):
            return repo_hit
        if ("." in text or "://" in text or text.casefold().startswith("domain:")) and (
            dom_hit := self.resolve_project_by_domain(text)
        ):
            return dom_hit
        if (text.endswith("-") or "-" in text or text.isupper()) and (
            iss_hit := self.resolve_project_by_issue(text)
        ):
            return iss_hit

        # 4. Regex patterns (structured first, then legacy)
        for regex, target in self._proj_patterns:
            if regex.match(low) or (norm and regex.match(norm)):
                return target

        return None

    def parent_of(self, slug: str | None) -> str | None:
        if not slug:
            return None
        norm = self.resolve_project_alias(slug) or _normalize_project_key(slug) or slug.strip().casefold()
        return self._proj_hierarchy.get(norm)

    def children_of(self, slug: str | None) -> list[str]:
        if not slug:
            return []
        norm = self.resolve_project_alias(slug) or _normalize_project_key(slug) or slug.strip().casefold()
        return sorted(c for c, p in self._proj_hierarchy.items() if p == norm)

    def ancestors_of(self, slug: str | None) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        curr = (
            self.resolve_project_alias(slug) or _normalize_project_key(slug) or slug.strip().casefold()
            if slug
            else None
        )
        if curr:
            seen.add(curr)
        while curr:
            parent = self._proj_hierarchy.get(curr)
            if not parent or parent in seen:
                break
            out.append(parent)
            seen.add(parent)
            curr = parent
        return out

    def hierarchy_map(self) -> dict[str, str]:
        return dict(self._proj_hierarchy)

    # ------------------------------------------------------------------
    # Conservative Person Identity Resolution
    # ------------------------------------------------------------------
    def list_persons(self, *, include_audit: bool = False) -> dict[str, dict[str, Any]]:
        return {
            pid: entry.to_dict(include_audit=include_audit)
            for pid, entry in sorted(self._persons.items())
        }

    def get_person(self, person_id: str, *, include_audit: bool = True) -> dict[str, Any] | None:
        pid = normalize_person_id(person_id)
        if not pid or pid not in self._persons:
            return None
        return {"person_id": pid, **self._persons[pid].to_dict(include_audit=include_audit)}

    def are_do_not_merge(self, person_a: str, person_b: str) -> bool:
        pa = normalize_person_id(person_a)
        pb = normalize_person_id(person_b)
        if not pa or not pb or pa == pb:
            return False
        ea = self._persons.get(pa)
        eb = self._persons.get(pb)
        return bool(
            (ea and pb in ea.do_not_merge)
            or (eb and pa in eb.do_not_merge)
        )

    def resolve_person(
        self,
        *,
        person_id: str | None = None,
        email: str | None = None,
        platform: str | None = None,
        handle: str | None = None,
        display_name: str | None = None,
        source: str | None = None,
        allow_unconfirmed: bool = False,
    ) -> PersonResolution:
        """Conservatively resolve person signals into a canonical `person:<slug>` or safe scoped ref.

        Anti-overmerge guarantees:
          - Generic system/bot tokens return `status='ignored'`.
          - Conflicting signals (e.g. email matches Person A while alias/handle matches Person B)
            NEVER guess or merge; they return `status='ambiguous'` with `person_id=None`.
          - Shared aliases across multiple registered persons return `status='ambiguous'`.
          - Unregistered bare display names stay channel-scoped (`person_ref:mention:<source>:<name>`)
            and NEVER auto-merge across channels.
        """
        # Handle direct self cues cleanly
        raw_signals = [person_id, handle, display_name]
        non_empty = [str(x).strip().casefold() for x in raw_signals if str(x or "").strip()]
        if non_empty and all(s in _SELF_ACTOR_TOKENS for s in non_empty) and not email:
            self_entry = self._persons.get("person:self")
            return PersonResolution(
                person_id="person:self",
                scoped_key="person:self",
                status="self",
                match_kind="self",
                confidence=1.0,
                confirmed=True,
                display_name=self_entry.display_name if self_entry else "Self",
            )

        # Allow callers to pass an email or `handle:platform:user` inside display_name/handle/person_id
        eff_email = normalize_email(email)
        eff_platform = normalize_platform(platform or source)
        eff_handle = normalize_handle(handle)
        eff_name = display_name

        if not eff_email:
            for cand in (person_id, handle, display_name):
                if isinstance(cand, str) and "@" in cand and not cand.strip().startswith("@"):
                    parsed = normalize_email(cand)
                    if parsed:
                        eff_email = parsed
                        if cand is display_name:
                            eff_name = None
                        if cand is handle:
                            eff_handle = None
                        break

        if not eff_handle and isinstance(person_id, str) and person_id.casefold().startswith("handle:"):
            parts = person_id.split(":", 2)
            if len(parts) == 3:
                eff_platform = normalize_platform(parts[1]) or eff_platform
                eff_handle = normalize_handle(parts[2])
                person_id = None

        # Collect candidate sets from each independent signal so conflicting signals fail closed!
        signal_hits: list[tuple[str, float, set[str]]] = []
        norm_pid = normalize_person_id(person_id) if person_id else None
        unmatched_pid = bool(person_id and (not norm_pid or norm_pid not in self._persons))
        unmatched_email = bool(eff_email and eff_email not in self._person_email_map)
        unmatched_handle = bool(
            eff_platform and eff_handle and (eff_platform, eff_handle) not in self._person_handle_map
        )

        if norm_pid and norm_pid in self._persons:
            signal_hits.append(("canonical_id", 1.0, {norm_pid}))

        if eff_email:
            e_hits = self._person_email_map.get(eff_email)
            if e_hits:
                signal_hits.append(("email", 0.98, set(e_hits)))

        if eff_platform and eff_handle:
            h_hits = self._person_handle_map.get((eff_platform, eff_handle))
            if h_hits:
                signal_hits.append(("platform_handle", 0.96, set(h_hits)))

        alias_tok = normalize_alias_token(eff_name)
        if alias_tok:
            a_hits = self._person_alias_map.get(alias_tok)
            if a_hits:
                signal_hits.append(("alias", 0.85, set(a_hits)))

        if signal_hits:
            # Check for ambiguity within any signal or contradiction across signals.
            strong_sets = [cands for kind, _, cands in signal_hits if kind != "alias"]
            all_sets = [cands for _, _, cands in signal_hits]
            union_all: set[str] = set().union(*all_sets)

            # Anti-overmerge guard: never fall back to an alias-only match when an explicit
            # unregistered strong identifier (person_id, email, or platform handle) was supplied!
            if not strong_sets and (unmatched_pid or unmatched_email or unmatched_handle):
                if unmatched_email and eff_email:
                    return PersonResolution(
                        person_id=None,
                        scoped_key=f"person_ref:email:{eff_email}",
                        status="scoped",
                        match_kind="scoped_email_unregistered",
                        confidence=0.90,
                        confirmed=False,
                        display_name=str(eff_name or eff_email).strip(),
                        candidates=tuple(sorted(union_all)),
                    )
                if unmatched_handle and eff_platform and eff_handle:
                    return PersonResolution(
                        person_id=None,
                        scoped_key=f"person_ref:handle:{eff_platform}:{eff_handle}",
                        status="scoped",
                        match_kind="scoped_handle_unregistered",
                        confidence=0.85,
                        confirmed=False,
                        display_name=str(eff_name or f"@{eff_handle}").strip(),
                        candidates=tuple(sorted(union_all)),
                    )
                return PersonResolution(
                    person_id=None,
                    scoped_key=f"person_ambiguous:{norm_pid or alias_tok or 'unregistered'}",
                    status="ambiguous",
                    match_kind="unregistered_person_id",
                    confidence=0.0,
                    confirmed=False,
                    candidates=tuple(sorted(union_all)),
                )

            # If any single strong signal is ambiguous (>1 person), refuse to merge.
            for kind, _, cands in signal_hits:
                if kind in {"canonical_id", "email", "platform_handle"} and len(cands) > 1:
                    return PersonResolution(
                        person_id=None,
                        scoped_key=f"person_ambiguous:{eff_email or eff_handle or 'multi'}",
                        status="ambiguous",
                        match_kind=f"ambiguous_{kind}",
                        confidence=0.0,
                        confirmed=False,
                        candidates=tuple(sorted(cands)),
                    )

            # Check intersection across all matched signals.
            inter_all: set[str] = set.intersection(*all_sets)

            if len(inter_all) == 1:
                winner = next(iter(inter_all))
                best_kind, best_conf = max(
                    ((k, c) for k, c, _ in signal_hits),
                    key=lambda kc: kc[1],
                )
                entry = self._persons[winner]
                # If a different handle on the same platform is already registered on this person,
                # treat the unregistered handle as conflicting rather than silently merging.
                if (
                    unmatched_handle
                    and eff_platform
                    and eff_handle
                    and eff_platform in entry.handles
                    and eff_handle not in entry.handles[eff_platform]
                ):
                    return PersonResolution(
                        person_id=None,
                        scoped_key=f"person_ambiguous:{eff_platform}:{eff_handle}",
                        status="ambiguous",
                        match_kind="conflicting_platform_handle",
                        confidence=0.0,
                        confirmed=False,
                        candidates=(winner,),
                    )
                if not entry.confirmed and not allow_unconfirmed and best_kind == "alias":
                    return PersonResolution(
                        person_id=None,
                        scoped_key=f"person_unconfirmed:{winner.removeprefix('person:')}",
                        status="unconfirmed",
                        match_kind="unconfirmed_alias",
                        confidence=0.60,
                        confirmed=False,
                        display_name=entry.display_name,
                        candidates=(winner,),
                    )
                return PersonResolution(
                    person_id=winner,
                    scoped_key=winner,
                    status="resolved",
                    match_kind=best_kind,
                    confidence=best_conf,
                    confirmed=entry.confirmed,
                    display_name=entry.display_name,
                )

            # If strong signals contradict each other OR strong signal contradicts alias -> ambiguous!
            if len(strong_sets) >= 2:
                inter_strong = set.intersection(*strong_sets)
                if len(inter_strong) != 1:
                    return PersonResolution(
                        person_id=None,
                        scoped_key=f"person_ambiguous:{eff_email or eff_handle or alias_tok or 'conflict'}",
                        status="ambiguous",
                        match_kind="conflicting_signals",
                        confidence=0.0,
                        confirmed=False,
                        candidates=tuple(sorted(union_all)),
                    )

            # Strong signal matched 1 person, alias matched different person(s) -> do NOT blindly merge!
            if strong_sets and not inter_all:
                return PersonResolution(
                    person_id=None,
                    scoped_key=f"person_ambiguous:{eff_email or eff_handle or alias_tok or 'conflict'}",
                    status="ambiguous",
                    match_kind="conflicting_signals",
                    confidence=0.0,
                    confirmed=False,
                    candidates=tuple(sorted(union_all)),
                )

            # Alias-only match with >1 candidates -> strictly refuse to merge!
            return PersonResolution(
                person_id=None,
                scoped_key=f"person_ambiguous:{alias_tok or 'multi'}",
                status="ambiguous",
                match_kind="ambiguous_alias",
                confidence=0.0,
                confirmed=False,
                candidates=tuple(sorted(union_all)),
            )

        # No registered person matched -> return safe scoped identity without cross-channel auto-merging!
        if eff_email:
            return PersonResolution(
                person_id=None,
                scoped_key=f"person_ref:email:{eff_email}",
                status="scoped",
                match_kind="scoped_email",
                confidence=0.90,
                confirmed=False,
                display_name=str(eff_name or eff_email).strip(),
            )
        if eff_platform and eff_handle:
            return PersonResolution(
                person_id=None,
                scoped_key=f"person_ref:handle:{eff_platform}:{eff_handle}",
                status="scoped",
                match_kind="scoped_handle",
                confidence=0.85,
                confirmed=False,
                display_name=str(eff_name or f"@{eff_handle}").strip(),
            )
        if alias_tok:
            chan = normalize_platform(source or platform) or "unknown"
            return PersonResolution(
                person_id=None,
                scoped_key=f"person_ref:mention:{chan}:{alias_tok}",
                status="unconfirmed",
                match_kind="channel_mention",
                confidence=0.40,
                confirmed=False,
                display_name=str(eff_name or alias_tok).strip(),
            )
        return PersonResolution(
            person_id=None,
            scoped_key=None,
            status="ignored",
            match_kind="generic_ignored",
            confidence=0.0,
            confirmed=False,
        )

    # ------------------------------------------------------------------
    # Auditable Owner Mutations (Atomic + File-Locked)
    # ------------------------------------------------------------------
    def _save_locked(self) -> None:
        if self.registry_path is None:
            raise ValueError("EntityRegistry has no registry_path configured")
        if self.registry_path.is_symlink():
            raise ValueError("Refusing to write symlinked entity_registry.json")
        payload = {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "updated_at_ms": now_ms(),
            "projects": {pid: entry.to_dict() for pid, entry in sorted(self._projects.items())},
            "persons": {pid: entry.to_dict(include_audit=True) for pid, entry in sorted(self._persons.items())},
        }
        atomic_write_json(self.registry_path, payload, mode=0o600)

    def _mutate(self, fn):
        if self.registry_path is None:
            raise ValueError("EntityRegistry has no registry_path configured")
        self.registry_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = self.registry_path.parent / ".entity_registry.lock"
        with exclusive_file_lock(lock_path):
            self.reload()
            if str(self.registry_path) in self.corrupt_files:
                raise ValueError(
                    f"Refusing to overwrite corrupt or symlinked registry file: {self.registry_path}"
                )
            result = fn()
            self._rebuild_indexes()
            self._save_locked()
            return result

    def upsert_project(
        self,
        project_id: str,
        *,
        display_name: str | None = None,
        parent_project: str | None = None,
        aliases: list[str] | None = None,
        repos: list[str] | None = None,
        domains: list[str] | None = None,
        issue_prefixes: list[str] | None = None,
        paths: list[str] | None = None,
        patterns: list[str] | None = None,
        notes: str | None = None,
        confirmed: bool = True,
        merge: bool = True,
    ) -> dict[str, Any]:
        """Create or update a structured project entry in `entity_registry.json`."""
        pid = _normalize_project_key(project_id)
        if not pid:
            raise ValueError(f"Invalid canonical project_id: {project_id!r}")

        def _apply() -> dict[str, Any]:
            existing = self._projects.get(pid) if merge else None
            p_parent = (
                _normalize_project_key(parent_project)
                if parent_project is not None
                else (existing.parent_project if existing else None)
            )
            if p_parent == pid:
                p_parent = None

            def _combine(old: list[str], new: list[str] | None) -> list[str]:
                if new is None:
                    return list(old)
                return _dedupe_strs([*old, *new] if merge else list(new))

            clean_prefixes = (
                [p for x in issue_prefixes if (p := normalize_issue_prefix(x))]
                if issue_prefixes is not None
                else None
            )
            entry = ProjectRegistryEntry(
                project_id=pid,
                display_name=(
                    display_name.strip()
                    if display_name is not None and display_name.strip()
                    else (existing.display_name if existing else pid)
                ),
                parent_project=p_parent,
                aliases=_combine(existing.aliases if existing else [], aliases),
                repos=_combine(existing.repos if existing else [], repos),
                domains=_combine(existing.domains if existing else [], domains),
                issue_prefixes=_combine(existing.issue_prefixes if existing else [], clean_prefixes),
                paths=_combine(existing.paths if existing else [], paths),
                patterns=_combine(existing.patterns if existing else [], patterns),
                notes=notes.strip() if notes is not None else (existing.notes if existing else ""),
                confirmed=bool(confirmed),
                updated_at_ms=now_ms(),
            )
            self._projects[pid] = entry
            return {"project_id": pid, **entry.to_dict()}

        return self._mutate(_apply)

    def upsert_person(
        self,
        person_id: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        emails: list[str] | None = None,
        handles: dict[str, list[str]] | None = None,
        aliases: list[str] | None = None,
        blocked_aliases: list[str] | None = None,
        do_not_merge: list[str] | None = None,
        confirmed: bool = True,
        merge: bool = True,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Create or update a person identity entry in `entity_registry.json`."""
        pid = normalize_person_id(person_id)
        if not pid:
            raise ValueError(f"Invalid person_id: {person_id!r}")

        def _apply() -> dict[str, Any]:
            existing = self._persons.get(pid) if merge else None
            ts = now_ms()
            new_emails = (
                _dedupe_strs(
                    [
                        *(existing.emails if existing else []),
                        *[e for x in emails if (e := normalize_email(x))],
                    ]
                    if merge
                    else [e for x in emails if (e := normalize_email(x))]
                )
                if emails is not None
                else list(existing.emails if existing else [])
            )
            new_handles: dict[str, list[str]] = (
                {k: list(v) for k, v in existing.handles.items()}
                if (existing and merge)
                else {}
            )
            if handles is not None:
                for plat_raw, vals in handles.items():
                    plat = normalize_platform(plat_raw)
                    if not plat:
                        continue
                    cleaned = [h for x in vals if (h := normalize_handle(x))]
                    if cleaned:
                        new_handles[plat] = _dedupe_strs([*new_handles.get(plat, []), *cleaned])

            # Reject accidental assignment of an identifier owned by a `do_not_merge` person (symmetrically)!
            existing_dnm = set(existing.do_not_merge if existing else [])
            if do_not_merge is not None:
                for other in do_not_merge:
                    norm_other = normalize_person_id(other)
                    if norm_other and norm_other != pid:
                        existing_dnm.add(norm_other)
            for other_pid, other in self._persons.items():
                if other_pid == pid:
                    continue
                if other_pid not in existing_dnm and pid not in other.do_not_merge:
                    continue
                if set(new_emails) & set(other.emails):
                    raise ValueError(
                        f"Cannot bind email shared with do_not_merge person {other_pid}"
                    )
                for plat, hlist in new_handles.items():
                    if set(hlist) & set(other.handles.get(plat, [])):
                        raise ValueError(
                            f"Cannot bind {plat} handle shared with do_not_merge person {other_pid}"
                        )

            new_aliases = (
                _dedupe_strs([*(existing.aliases if existing else []), *aliases] if merge else list(aliases))
                if aliases is not None
                else list(existing.aliases if existing else [])
            )
            new_blocked = (
                _dedupe_strs(
                    [*(existing.blocked_aliases if existing else []), *blocked_aliases]
                    if merge
                    else list(blocked_aliases)
                )
                if blocked_aliases is not None
                else list(existing.blocked_aliases if existing else [])
            )
            audit = list(existing.audit_log if existing else [])
            audit.append(
                {
                    "at_ms": ts,
                    "action": "upsert_person",
                    "by": actor,
                    "confirmed": bool(confirmed),
                }
            )
            entry = PersonRegistryEntry(
                person_id=pid,
                display_name=(
                    display_name.strip()
                    if display_name is not None and display_name.strip()
                    else (existing.display_name if existing else pid.removeprefix("person:"))
                ),
                role=role.strip() if role is not None else (existing.role if existing else ""),
                emails=new_emails,
                handles=new_handles,
                aliases=new_aliases,
                blocked_aliases=new_blocked,
                do_not_merge=sorted(existing_dnm),
                confirmed=bool(confirmed),
                audit_log=audit[-_MAX_AUDIT_ENTRIES:],
                updated_at_ms=ts,
            )
            self._persons[pid] = entry
            return {"person_id": pid, **entry.to_dict(include_audit=True)}

        return self._mutate(_apply)

    def confirm_person_alias(
        self,
        person_id: str,
        *,
        alias: str | None = None,
        email: str | None = None,
        platform: str | None = None,
        handle: str | None = None,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Explicitly confirm a person identity and optionally attach an alias, email, or handle."""
        pid = normalize_person_id(person_id)
        if not pid:
            raise ValueError(f"Invalid person_id: {person_id!r}")

        def _apply() -> dict[str, Any]:
            ts = now_ms()
            entry = self._persons.get(pid)
            if entry is None:
                entry = PersonRegistryEntry(
                    person_id=pid,
                    display_name=pid.removeprefix("person:"),
                    confirmed=True,
                    updated_at_ms=ts,
                )
                self._persons[pid] = entry

            details: list[str] = []
            if email:
                ne = normalize_email(email)
                if not ne:
                    raise ValueError(f"Invalid email: {email!r}")
                for other_pid, other in self._persons.items():
                    if other_pid != pid and (
                        other_pid in entry.do_not_merge or pid in other.do_not_merge
                    ) and ne in other.emails:
                        raise ValueError(f"Email conflict with do_not_merge person {other_pid}")
                if ne not in entry.emails:
                    entry.emails.append(ne)
                details.append(f"email:{ne}")

            if platform or handle:
                np = normalize_platform(platform)
                nh = normalize_handle(handle)
                if not np or not nh:
                    raise ValueError("Both valid platform and handle are required")
                for other_pid, other in self._persons.items():
                    if other_pid != pid and (
                        other_pid in entry.do_not_merge or pid in other.do_not_merge
                    ) and nh in other.handles.get(np, []):
                        raise ValueError(f"Handle conflict with do_not_merge person {other_pid}")
                cur = entry.handles.setdefault(np, [])
                if nh not in cur:
                    cur.append(nh)
                details.append(f"handle:{np}:{nh}")

            if alias:
                clean_a = alias.strip()
                norm_a = normalize_alias_token(clean_a)
                if not norm_a:
                    raise ValueError(f"Invalid alias: {alias!r}")
                if clean_a not in entry.aliases:
                    entry.aliases.append(clean_a)
                entry.blocked_aliases = [
                    b for b in entry.blocked_aliases if normalize_alias_token(b) != norm_a
                ]
                details.append(f"alias:{clean_a}")

            entry.confirmed = True
            entry.updated_at_ms = ts
            entry.audit_log.append(
                {
                    "at_ms": ts,
                    "action": "confirm",
                    "by": actor,
                    "detail": ", ".join(details) or "confirmed",
                }
            )
            entry.audit_log = entry.audit_log[-_MAX_AUDIT_ENTRIES:]
            return {"person_id": pid, **entry.to_dict(include_audit=True)}

        return self._mutate(_apply)

    def split_person_alias(
        self,
        person_id: str,
        *,
        new_person_id: str,
        display_name: str = "",
        aliases: list[str] | None = None,
        emails: list[str] | None = None,
        handles: dict[str, list[str]] | None = None,
        mark_do_not_merge: bool = True,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Split mistakenly grouped identifiers off `person_id` into `new_person_id` with audit trail."""
        src_pid = normalize_person_id(person_id)
        dst_pid = normalize_person_id(new_person_id)
        if not src_pid or not dst_pid or src_pid == dst_pid:
            raise ValueError("Distinct valid person_id and new_person_id are required")

        def _apply() -> dict[str, Any]:
            ts = now_ms()
            src = self._persons.get(src_pid)
            if src is None:
                raise KeyError(f"Person not found: {src_pid}")

            move_emails = {e for x in (emails or []) if (e := normalize_email(x))}
            move_aliases_raw = _dedupe_strs(aliases or [])
            move_aliases_norm = {t for x in move_aliases_raw if (t := normalize_alias_token(x))}
            move_handles: dict[str, set[str]] = {}
            for plat_raw, vals in (handles or {}).items():
                plat = normalize_platform(plat_raw)
                if not plat:
                    continue
                cleaned = {h for x in vals if (h := normalize_handle(x))}
                if cleaned:
                    move_handles[plat] = cleaned

            # Strip moved identifiers from source person and block moved aliases on source
            if move_emails:
                src.emails = [e for e in src.emails if e not in move_emails]
            if move_handles:
                for plat, hset in move_handles.items():
                    if plat in src.handles:
                        remaining = [h for h in src.handles[plat] if h not in hset]
                        if remaining:
                            src.handles[plat] = remaining
                        else:
                            src.handles.pop(plat, None)
            if move_aliases_norm:
                src.aliases = [
                    a for a in src.aliases if normalize_alias_token(a) not in move_aliases_norm
                ]
                src.blocked_aliases = _dedupe_strs([*src.blocked_aliases, *move_aliases_raw])

            dst = self._persons.get(dst_pid)
            if dst is None:
                dst = PersonRegistryEntry(
                    person_id=dst_pid,
                    display_name=display_name.strip() or dst_pid.removeprefix("person:"),
                    confirmed=True,
                    updated_at_ms=ts,
                )
                self._persons[dst_pid] = dst
            elif display_name.strip():
                dst.display_name = display_name.strip()

            if move_emails:
                dst.emails = _dedupe_strs([*dst.emails, *sorted(move_emails)])
            for plat, hset in move_handles.items():
                dst.handles[plat] = _dedupe_strs([*dst.handles.get(plat, []), *sorted(hset)])
            if move_aliases_raw:
                dst.aliases = _dedupe_strs([*dst.aliases, *move_aliases_raw])

            if mark_do_not_merge:
                src.do_not_merge = _dedupe_strs([*src.do_not_merge, dst_pid])
                dst.do_not_merge = _dedupe_strs([*dst.do_not_merge, src_pid])

            src.updated_at_ms = ts
            dst.updated_at_ms = ts
            src.audit_log.append(
                {
                    "at_ms": ts,
                    "action": "split_out",
                    "by": actor,
                    "detail": f"split to {dst_pid}",
                }
            )
            dst.audit_log.append(
                {
                    "at_ms": ts,
                    "action": "split_from",
                    "by": actor,
                    "detail": f"split from {src_pid}",
                }
            )
            src.audit_log = src.audit_log[-_MAX_AUDIT_ENTRIES:]
            dst.audit_log = dst.audit_log[-_MAX_AUDIT_ENTRIES:]
            return {
                "source_person": {"person_id": src_pid, **src.to_dict(include_audit=True)},
                "new_person": {"person_id": dst_pid, **dst.to_dict(include_audit=True)},
            }

        return self._mutate(_apply)

    def mark_do_not_merge(
        self,
        person_a: str,
        person_b: str,
        *,
        actor: str = "owner",
    ) -> dict[str, Any]:
        """Record a mutual `do_not_merge` boundary between two person entries."""
        pa = normalize_person_id(person_a)
        pb = normalize_person_id(person_b)
        if not pa or not pb or pa == pb:
            raise ValueError("Two distinct valid person IDs are required")

        def _apply() -> dict[str, Any]:
            ts = now_ms()
            for pid, other in ((pa, pb), (pb, pa)):
                entry = self._persons.get(pid)
                if entry is None:
                    entry = PersonRegistryEntry(
                        person_id=pid,
                        display_name=pid.removeprefix("person:"),
                        confirmed=True,
                        updated_at_ms=ts,
                    )
                    self._persons[pid] = entry
                entry.do_not_merge = _dedupe_strs([*entry.do_not_merge, other])
                entry.updated_at_ms = ts
                entry.audit_log.append(
                    {
                        "at_ms": ts,
                        "action": "do_not_merge",
                        "by": actor,
                        "detail": other,
                    }
                )
                entry.audit_log = entry.audit_log[-_MAX_AUDIT_ENTRIES:]
            return {"pair": [pa, pb], "do_not_merge": True}

        return self._mutate(_apply)

    def export_summary(self, *, include_audit: bool = False) -> dict[str, Any]:
        return {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "registry_path": str(self.registry_path) if self.registry_path else None,
            "legacy_alias_path": str(self.legacy_alias_path) if self.legacy_alias_path else None,
            "corrupt_files": list(self.corrupt_files),
            "projects_count": len(self._projects),
            "legacy_aliases_count": len(self._legacy_aliases),
            "persons_count": len(self._persons),
            "projects": self.list_projects(),
            "persons": self.list_persons(include_audit=include_audit),
        }
