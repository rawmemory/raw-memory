"""Discover and import long-term & project memories from other local AI Agents (REC-265).

Design invariants:
  - 100% platform-neutral, read-only on external Agent files (never modifies source files).
  - Strictly distinguishes long-term / project memory stores from raw chat logs
    (never scans `*.jsonl`, `sessions/`, `brain/`, or transcript dumps).
  - Anti-echo: strips Raw Memory managed rule blocks and skips Raw Memory's own hub/skill files.
  - Explicit authorization required for import; server re-discovers and resolves `source_keys`
    locally (never accepts arbitrary client filesystem paths).
  - L0-first provenance: every imported entry writes an immutable L0 `agent.memory` record
    preserving source agent, original project, file timestamp, and locator before L3 storage.
  - Idempotent dedup: repeated imports return `skipped` without creating duplicates.
  - Safe conflict handling: conflicts with existing/user-confirmed memories are stored as
    `needs_review=1` (`tentative`, `import_conflict`) without overwriting confirmed memories.
  - External provenance integrity: imported entries use `origin="curated"`,
    `trust_level="untrusted_external"`, `manual_edited=0`, and `curated_by="agent-import:<id>"`
    so other Agents' inferences are never auto-marked as owner-confirmed.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .atomic_io import read_regular_bytes_bounded
from .models import MemoryCurationIn, MemoryKind, Privacy, Provenance, RawEventIn, now_ms
from .privacy import detect_outbound_sensitive, redact_sensitive_text
from .store import HubStore

MemoryTier = Literal["long_term", "project", "rules"]

_MAX_FILE_BYTES = 512 * 1024  # 512 KiB safety cap per memory file
_MAX_READ_BYTES = 4 * 1024 * 1024  # 4 MiB hard cap on bounded O_NOFOLLOW reads
_MAX_ENTRIES_PER_SOURCE = 60
_MAX_TOTAL_SOURCES = 200
_MIN_BODY_CHARS = 12

_RAW_MEMORY_RULE_RE = re.compile(
    r"<!--\s*>>>\s*raw-memory\s+rule\s*>>>\s*-->.*?<!--\s*<<<\s*raw-memory\s+rule\s*<<<\s*-->",
    re.S | re.I,
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.S)
_MD_LINK_BULLET_RE = re.compile(
    r"^\s*[-*+]\s+\[([^\]]+)\]\(([^)]+\.md(?:#[^)]*)?)\)(?:\s*[—–\-:]\s*(.*))?$"
)
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*$")
_SECRET_FILENAME_RE = re.compile(
    r"^(?:\.env(?:\..*|$)|.*(?:secret|token|credential|password|passwd|private[_-]?key).*|id_(?:rsa|ed25519|ecdsa).*|.*\.(?:pem|key|p12|pfx|keystore))$",
    re.I,
)
_SENSITIVE_DOT_PARTS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".docker",
        ".netrc",
        ".npmrc",
        ".pypirc",
    }
)
_RAW_CHAT_DIR_NAMES = frozenset(
    {
        "sessions",
        "session",
        "transcripts",
        "transcript",
        "brain",
        "conversations",
        "chats",
        "chat-scratch",
        "logs",
        "cache",
        "node_modules",
        ".git",
    }
)
_GENERIC_PATH_SEGMENTS = frozenset(
    {
        "users",
        "home",
        "downloads",
        "desktop",
        "documents",
        "developer",
        "projects",
        "project",
        "workspace",
        "workspaces",
        "repos",
        "repo",
        "src",
        "code",
        "work",
        "github",
        "gitlab",
        "dev",
        "library",
        "application support",
    }
)

_TIER_ORDER: dict[MemoryTier, int] = {"long_term": 0, "project": 1, "rules": 2}
_TIER_LABELS: dict[MemoryTier, str] = {
    "long_term": "长期记忆",
    "project": "项目记忆",
    "rules": "全局规则",
}

_AGENT_LABELS: dict[str, str] = {
    "claude_code": "Claude Code",
    "codex": "Codex",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "windsurf": "Windsurf",
    "gemini_cli": "Gemini CLI",
    "opencode": "OpenCode",
    "workbuddy": "WorkBuddy",
    "deepseek_harness": "DeepSeek Harness",
}

_AGENT_DETECT_REL: dict[str, tuple[str, ...]] = {
    "claude_code": (".claude", ".claude.json"),
    "codex": (".codex", ".codex/config.toml"),
    "antigravity": (".gemini/antigravity", ".gemini/antigravity/mcp_config.json"),
    "cursor": (".cursor", ".cursor/mcp.json"),
    "windsurf": (".codeium/windsurf", ".codeium/windsurf/mcp_config.json"),
    "gemini_cli": (".gemini/settings.json", ".gemini/skills", ".gemini/oauth_creds.json"),
    "opencode": (".config/opencode", ".config/opencode/opencode.json"),
    "workbuddy": (".workbuddy", "Library/Application Support/WorkBuddy AI"),
    "deepseek_harness": (".dsh",),
}


@dataclass(frozen=True)
class ParsedMemoryEntry:
    title: str
    body: str
    kind: MemoryKind
    project: str | None
    section: str
    updated_at_ms: int
    raw_text: str
    fingerprint: str


@dataclass
class DiscoveredMemorySource:
    source_key: str
    agent_id: str
    agent_name: str
    memory_tier: MemoryTier
    project: str | None
    display_path: str
    canonical_path: Path
    title: str
    updated_at_ms: int
    size_bytes: int
    content_sha256: str
    entries: list[ParsedMemoryEntry] = field(default_factory=list)


def _norm_compare(text: str) -> str:
    return re.sub(r"[\s\-_:/·•,，.。;；!！?？`'\"()（）\[\]【】]+", "", (text or "").lower())


def _safe_tilde_path(path: Path, home_dir: Path) -> str:
    try:
        rel = path.resolve().relative_to(home_dir.resolve())
        return f"~/{rel.as_posix()}"
    except ValueError:
        return path.name


def _is_within_allowed_roots(path: Path, allowed_roots: list[Path]) -> bool:
    try:
        real = Path(os.path.realpath(path))
    except OSError:
        return False
    for root in allowed_roots:
        try:
            real.relative_to(Path(os.path.realpath(root)))
            return True
        except ValueError:
            continue
    return False


def _is_raw_memory_owned_path(real_path: Path, hub_root: Path | None) -> bool:
    if hub_root is not None:
        try:
            real_path.relative_to(Path(os.path.realpath(hub_root)))
            return True
        except ValueError:
            pass
    parts_lower = [p.lower() for p in real_path.parts]
    if any(p == "raw-memory" or p.startswith("raw-memory-") for p in parts_lower) and (
        "skills" in parts_lower or real_path.name.upper() == "SKILL.MD"
    ):
        return True
    return any(p in _RAW_CHAT_DIR_NAMES for p in parts_lower)


def _is_safe_memory_file(
    path: Path,
    *,
    allowed_roots: list[Path],
    hub_root: Path | None,
) -> tuple[bool, Path | None]:
    if not path.is_file():
        return False, None
    try:
        real = Path(os.path.realpath(path))
    except OSError:
        return False, None
    if not real.is_file():
        return False, None
    if not _is_within_allowed_roots(real, allowed_roots):
        return False, None
    if _is_raw_memory_owned_path(real, hub_root):
        return False, None
    if any(p.lower() in _SENSITIVE_DOT_PARTS for p in real.parts):
        return False, None
    if _SECRET_FILENAME_RE.match(path.name) or _SECRET_FILENAME_RE.match(real.name):
        return False, None
    try:
        st = real.stat()
    except OSError:
        return False, None
    if st.st_size <= 0 or st.st_size > _MAX_FILE_BYTES:
        return False, None
    return True, real


def _read_text_utf8(path: Path, *, max_bytes: int = _MAX_READ_BYTES) -> str | None:
    try:
        raw, _st = read_regular_bytes_bounded(path, max_bytes=max_bytes)
    except (OSError, ValueError):
        return None
    if b"\x00" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _parse_simple_frontmatter(text: str) -> tuple[dict[str, str], str]:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        key = k.strip().lower()
        val = v.strip().strip('"').strip("'")
        if key and val:
            meta[key] = val
    return meta, text[m.end() :]


def _infer_kind(frontmatter_type: str, title: str, body: str) -> MemoryKind:
    ft = (frontmatter_type or "").strip().lower()
    if ft in {"user", "preference", "preferences", "style"}:
        return "preference"
    if ft in {"feedback", "workflow", "rule", "rules"}:
        return "workflow"
    if ft in {"procedure", "runbook", "playbook"}:
        return "procedure"
    if ft in {"commitment", "todo", "plan"}:
        return "commitment"
    if ft in {"person", "contact"}:
        return "person"
    if ft in {"project", "reference", "fact", "decision"}:
        return "fact"

    probe = f"{title} {body[:260]}".lower()
    if any(
        kw in probe
        for kw in ("偏好", "喜欢", "风格", "语气", "习惯", "prefer", "preference", "tone", "concise")
    ):
        return "preference"
    if any(
        kw in probe
        for kw in ("工作流", "流程", "步骤", "规范", "规则", "不要", "必须", "always ", "never ", "workflow", "before committing")
    ):
        return "workflow"
    if any(kw in probe for kw in ("待办", "计划", "截止", "deadline", "milestone", "todo")):
        return "commitment"
    return "fact"


def _clean_markdown_text(text: str) -> str:
    cleaned = _RAW_MEMORY_RULE_RE.sub("", text or "")
    cleaned = _HTML_COMMENT_RE.sub("", cleaned)
    return cleaned.strip()


def _decode_claude_project_slug(slug: str, known_projects: set[str], home_username: str) -> str | None:
    raw = (slug or "").strip().strip("-")
    if not raw:
        return None
    slug_norm = re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")

    # Match longest known Raw Memory project first so multi-word slugs stay accurate
    best_match: str | None = None
    for proj in sorted(known_projects, key=len, reverse=True):
        p_norm = re.sub(r"[^a-z0-9]+", "-", proj.lower()).strip("-")
        if p_norm and (slug_norm == p_norm or slug_norm.endswith(f"-{p_norm}")):
            best_match = proj
            break
    if best_match:
        return best_match

    # Strip leading -Users-<username>- / -home-<username>- prefixes cleanly
    parts = [p for p in raw.split("-") if p]
    idx = 0
    if len(parts) >= 2 and parts[0].lower() in {"users", "home"}:
        idx = 2
        if home_username and parts[1].lower() == home_username.lower():
            idx = 2
    while idx < len(parts) and parts[idx].lower() in _GENERIC_PATH_SEGMENTS:
        idx += 1
    tail = parts[idx:] if idx < len(parts) else parts[-2:]
    if not tail:
        return None
    candidate = "-".join(tail[-3:] if len(tail) > 3 else tail).strip("-")
    if not candidate or candidate.lower() == home_username.lower():
        return None
    return candidate[:120]


def _entry_fingerprint(agent_id: str, project: str | None, title: str, body: str) -> str:
    payload = f"{agent_id}|{(project or '').strip().lower()}|{_norm_compare(title)}|{_norm_compare(body)}"
    return hashlib.sha256(payload.encode("utf-8", errors="ignore")).hexdigest()[:24]


def _sanitize_project_name(raw: str | None) -> str | None:
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", (raw or "").strip()).strip()
    if not s or "/" in s or "\\" in s or ".." in s:
        return None
    return s[:120]


_MD_DASH_SECRET_SEP_RE = re.compile(
    r"(?i)((?:\b|(?<=_))(?:api[\s_-]?(?:key|token)|(?:aws[\s_-]?)?(?:client[\s_-]?)?secret(?:[\s_-]?(?:access[\s_-]?)?key)?|"
    r"(?:access|refresh|auth|bearer|id)[\s_-]?token|(?:access|private)[\s_-]?key|pass(?:word|wd)))"
    r"[ \t]*+(?:—|–|->|=>|-(?=[ \t]+))[ \t]*+"
)


def _normalize_md_table_rows(text: str) -> str:
    """Strictly O(n) Markdown table normalizer converting 2+ column rows into adjacent `col_i: col_{i+1}` pairs."""
    out: list[str] = []
    for ln in text.splitlines():
        stripped = ln.strip()
        if stripped.startswith("|") and stripped.count("|") >= 2:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            pairs = [
                f"{cells[i]}: {cells[i + 1]}"
                for i in range(len(cells) - 1)
                if cells[i] and cells[i + 1]
            ]
            if pairs:
                out.extend(pairs)
                continue
        out.append(ln)
    return "\n".join(out)


def _strip_md_for_secret_scan(text: str) -> str:
    cleaned = text or ""
    # Remove Markdown code-fence lines without destroying inner tokens
    cleaned = re.sub(r"(?m)^[ \t]*+```[^\r\n]*+\r?\n?", "", cleaned)
    # Strip emphasis/backticks/strikethrough and ONLY boundary underscores (preserve internal token underscores like ghp_...)
    cleaned = re.sub(r"[*`~]+", "", cleaned)
    cleaned = re.sub(r"(?<!\w)_+|_+(?!\w)", "", cleaned)
    # Strip chained blockquote (with or without space) & list markers cleanly in O(n)
    cleaned = re.sub(r"(?m)^[ \t]*+(?:>++[ \t]*+|[-*+][ \t]++)++", "", cleaned)
    # Normalize 2+ column Markdown table rows "| key | value | ..." -> "key: value"
    cleaned = _normalize_md_table_rows(cleaned)
    # Collapse blank lines so "api_key:\n\n<secret>" and fenced blocks stay adjacent for scanning
    cleaned = re.sub(r"\r?\n(?:[ \t]*+\r?\n)+", "\n", cleaned)
    # Normalize dash/arrow separators after credential labels ("api_key — <val>" -> "api_key: <val>")
    cleaned = _MD_DASH_SECRET_SEP_RE.sub(r"\1: ", cleaned)
    return cleaned


def _entry_has_sensitive_secret(entry: ParsedMemoryEntry) -> bool:
    norm_title = _strip_md_for_secret_scan(entry.title).strip()
    norm_body = _strip_md_for_secret_scan(entry.body).strip()
    probes = (
        entry.title,
        entry.body,
        entry.raw_text,
        f"{entry.title}: {entry.body}",
        entry.project or "",
        entry.section or "",
        f"{norm_title}: {norm_body}" if (norm_title or norm_body) else "",
    )
    for p in probes:
        if not p:
            continue
        if detect_outbound_sensitive(p):
            return True
        norm = _strip_md_for_secret_scan(p)
        if norm != p and detect_outbound_sensitive(norm):
            return True
    return False


def _safe_blocked_title(entry: ParsedMemoryEntry) -> str:
    """Return a strictly secret-free label for blocked entries (never leak truncated raw entry titles)."""
    sec = (entry.section or "").strip()
    if sec and not detect_outbound_sensitive(sec) and not detect_outbound_sensitive(_strip_md_for_secret_scan(sec)):
        return _redact_preview_str(sec, max_len=100)
    return "[已拦截敏感条目]"


def _redact_preview_str(text: str, *, max_len: int = 100) -> str:
    redacted, _ = redact_sensitive_text(text or "")
    return redacted[:max_len]


def _parse_markdown_entries(
    raw_content: str,
    *,
    agent_id: str,
    default_title: str,
    project: str | None,
    updated_at_ms: int,
    sibling_md_names: set[str] | None = None,
) -> list[ParsedMemoryEntry]:
    meta, body_after_fm = _parse_simple_frontmatter(raw_content)
    cleaned = _clean_markdown_text(body_after_fm)
    if not cleaned:
        return []

    siblings_lower = {s.lower() for s in (sibling_md_names or set())}
    fm_type = meta.get("type", "")
    fm_name = meta.get("name") or meta.get("title") or ""
    fm_desc = meta.get("description") or ""
    fm_project = _sanitize_project_name(meta.get("project")) or _sanitize_project_name(project)

    # Filter out pure index links pointing to sibling memory files already scanned directly
    kept_lines: list[str] = []
    for line in cleaned.splitlines():
        m_link = _MD_LINK_BULLET_RE.match(line)
        if m_link and siblings_lower:
            target_file = m_link.group(2).split("#", 1)[0].strip()
            if Path(target_file).name.lower() in siblings_lower:
                continue
        kept_lines.append(line)
    filtered_text = "\n".join(kept_lines).strip()
    if not filtered_text:
        return []

    # Single-topic file with explicit frontmatter name/description and no multiple H2 sections
    h2_matches = [m for m in re.finditer(r"(?m)^##\s+.+$", filtered_text)]
    if fm_name and len(h2_matches) <= 1 and len(filtered_text) <= 4000:
        title = fm_name.strip()[:200]
        body = filtered_text
        if fm_desc and fm_desc.lower() not in body.lower():
            body = f"{fm_desc.strip()}\n\n{body}"
        if len(body.strip()) < _MIN_BODY_CHARS:
            return []
        fp = _entry_fingerprint(agent_id, fm_project, title, body)
        return [
            ParsedMemoryEntry(
                title=title,
                body=body[:6000],
                kind=_infer_kind(fm_type, title, body),
                project=fm_project,
                section=title,
                updated_at_ms=updated_at_ms,
                raw_text=filtered_text[:6000],
                fingerprint=fp,
            )
        ]

    # Split multi-section markdown into structured entries by headings (or cohesive bullets)
    sections: list[tuple[str, list[str]]] = []
    cur_heading = fm_name or default_title
    cur_lines: list[str] = []
    in_code_fence = False

    for line in filtered_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            cur_lines.append(line)
            continue
        if not in_code_fence:
            hm = _HEADING_RE.match(stripped)
            if hm:
                if cur_lines:
                    sections.append((cur_heading, cur_lines))
                    cur_lines = []
                level = len(hm.group(1))
                heading_txt = hm.group(2).strip()
                if level == 1 and not sections and not fm_name:
                    cur_heading = heading_txt
                else:
                    cur_heading = heading_txt
                continue
        cur_lines.append(line)
    if cur_lines:
        sections.append((cur_heading, cur_lines))

    entries: list[ParsedMemoryEntry] = []
    seen_fps: set[str] = set()
    for sec_title, lines in sections:
        block = "\n".join(lines).strip()
        if len(block) < _MIN_BODY_CHARS:
            continue
        # If a single section is a flat list of distinct memory bullets (e.g. "## Preferences"),
        # emit individual bullets when there are multiple substantive bullets without code fences.
        raw_non_empty = [ln for ln in lines if ln.strip()]
        bullet_lines = [ln.strip() for ln in raw_non_empty]
        is_pure_bullets = (
            len(bullet_lines) >= 2
            and len(bullet_lines) <= 25
            and "```" not in block
            and not any(ln[:1].isspace() for ln in raw_non_empty)
            and all(re.match(r"^[-*+]\s+", ln) for ln in bullet_lines)
        )
        if is_pure_bullets:
            for bl in bullet_lines:
                item_text = re.sub(r"^[-*+]\s+", "", bl).strip()
                if len(item_text) < _MIN_BODY_CHARS:
                    continue
                # Split "**Label**: detail" or "Label: detail" for clean title
                m_bold = re.match(r"^\*\*(.+?)\*\*\s*[:：\-—]?\s*(.*)$", item_text)
                if m_bold and m_bold.group(2).strip():
                    e_title = m_bold.group(1).strip()[:200]
                    e_body = m_bold.group(2).strip()
                else:
                    e_title = (
                        f"{sec_title}：{item_text[:72]}"
                        if sec_title and sec_title != default_title
                        else item_text[:96]
                    )[:200]
                    e_body = item_text
                fp = _entry_fingerprint(agent_id, fm_project, e_title, e_body)
                if fp in seen_fps:
                    continue
                seen_fps.add(fp)
                entries.append(
                    ParsedMemoryEntry(
                        title=e_title,
                        body=e_body[:6000],
                        kind=_infer_kind(fm_type, e_title, e_body),
                        project=fm_project,
                        section=sec_title,
                        updated_at_ms=updated_at_ms,
                        raw_text=bl[:6000],
                        fingerprint=fp,
                    )
                )
                if len(entries) >= _MAX_ENTRIES_PER_SOURCE:
                    return entries
        else:
            e_title = (sec_title or default_title).strip()[:200]
            e_body = block[:6000]
            fp = _entry_fingerprint(agent_id, fm_project, e_title, e_body)
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            entries.append(
                ParsedMemoryEntry(
                    title=e_title,
                    body=e_body,
                    kind=_infer_kind(fm_type, e_title, e_body),
                    project=fm_project,
                    section=sec_title,
                    updated_at_ms=updated_at_ms,
                    raw_text=f"## {e_title}\n\n{e_body}"[:6000],
                    fingerprint=fp,
                )
            )
            if len(entries) >= _MAX_ENTRIES_PER_SOURCE:
                return entries
    return entries


def _is_agent_installed(agent_id: str, home_dir: Path) -> bool:
    return any((home_dir / rel).exists() for rel in _AGENT_DETECT_REL.get(agent_id, ()))


def _make_source_key(agent_id: str, canonical_path: Path) -> str:
    digest = hashlib.sha256(f"{agent_id}|{canonical_path.as_posix()}".encode()).hexdigest()[:16]
    return f"agsrc_{digest}"


def _build_source(
    *,
    agent_id: str,
    memory_tier: MemoryTier,
    path: Path,
    project: str | None,
    title_hint: str,
    home_dir: Path,
    allowed_roots: list[Path],
    hub_root: Path | None,
    seen_realpaths: set[str],
    sibling_md_names: set[str] | None = None,
) -> DiscoveredMemorySource | None:
    ok, real = _is_safe_memory_file(path, allowed_roots=allowed_roots, hub_root=hub_root)
    if not ok or real is None:
        return None
    real_key = real.as_posix()
    if real_key in seen_realpaths:
        return None
    content = _read_text_utf8(real, max_bytes=_MAX_FILE_BYTES)
    if content is None:
        return None
    try:
        st = real.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    updated_at_ms = int(st.st_mtime * 1000)
    entries = _parse_markdown_entries(
        content,
        agent_id=agent_id,
        default_title=title_hint or real.stem,
        project=project,
        updated_at_ms=updated_at_ms,
        sibling_md_names=sibling_md_names,
    )
    if not entries:
        return None
    seen_realpaths.add(real_key)
    content_sha = hashlib.sha256(content.encode("utf-8", errors="ignore")).hexdigest()
    return DiscoveredMemorySource(
        source_key=_make_source_key(agent_id, real),
        agent_id=agent_id,
        agent_name=_AGENT_LABELS.get(agent_id, agent_id),
        memory_tier=memory_tier,
        project=project,
        display_path=_safe_tilde_path(real, home_dir),
        canonical_path=real,
        title=title_hint or real.stem,
        updated_at_ms=updated_at_ms,
        size_bytes=int(st.st_size),
        content_sha256=content_sha,
        entries=entries,
    )


def _scan_markdown_dir(
    directory: Path,
    *,
    agent_id: str,
    memory_tier: MemoryTier,
    project: str | None,
    home_dir: Path,
    allowed_roots: list[Path],
    hub_root: Path | None,
    seen_realpaths: set[str],
    exclude_names: set[str] | None = None,
    extensions: tuple[str, ...] = (".md", ".mdc"),
) -> list[DiscoveredMemorySource]:
    if not directory.is_dir():
        return []
    excl = {n.lower() for n in (exclude_names or set())}
    try:
        candidates = sorted(
            [
                p
                for p in directory.iterdir()
                if p.is_file()
                and p.suffix.lower() in extensions
                and p.name.lower() not in excl
            ],
            key=lambda p: (0 if p.name.upper() != "MEMORY.MD" else 1, p.name.lower()),
        )
    except OSError:
        return []

    non_index_names = {p.name for p in candidates if p.name.upper() != "MEMORY.MD"}
    out: list[DiscoveredMemorySource] = []
    for fp in candidates:
        sibs = non_index_names if fp.name.upper() == "MEMORY.MD" else None
        src = _build_source(
            agent_id=agent_id,
            memory_tier=memory_tier,
            path=fp,
            project=project,
            title_hint=f"{project} · {fp.stem}" if project else fp.stem,
            home_dir=home_dir,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
            sibling_md_names=sibs,
        )
        if src is not None:
            out.append(src)
    return out


def _scan_antigravity_knowledge(
    knowledge_root: Path,
    *,
    home_dir: Path,
    allowed_roots: list[Path],
    hub_root: Path | None,
    seen_realpaths: set[str],
) -> list[DiscoveredMemorySource]:
    if not knowledge_root.is_dir():
        return []
    out: list[DiscoveredMemorySource] = []
    try:
        ki_dirs = sorted([d for d in knowledge_root.iterdir() if d.is_dir()], key=lambda d: d.name.lower())
    except OSError:
        return []
    for ki_dir in ki_dirs[:40]:
        meta_path = ki_dir / "metadata.json"
        ki_title = _redact_preview_str(ki_dir.name, max_len=80)
        ok_meta, real_meta = _is_safe_memory_file(
            meta_path, allowed_roots=allowed_roots, hub_root=hub_root
        )
        if ok_meta and real_meta is not None:
            raw_meta = _read_text_utf8(real_meta, max_bytes=_MAX_FILE_BYTES)
            if raw_meta:
                try:
                    parsed = json.loads(raw_meta)
                    if isinstance(parsed, dict) and parsed.get("title"):
                        cand = _redact_preview_str(str(parsed["title"]).strip(), max_len=80)
                        if cand:
                            ki_title = cand
                except json.JSONDecodeError:
                    pass
        art_dir = ki_dir / "artifacts"
        if art_dir.is_dir():
            out.extend(
                _scan_markdown_dir(
                    art_dir,
                    agent_id="antigravity",
                    memory_tier="long_term",
                    project=None,
                    home_dir=home_dir,
                    allowed_roots=allowed_roots,
                    hub_root=hub_root,
                    seen_realpaths=seen_realpaths,
                )
            )
            for s in out:
                if s.canonical_path.parent == art_dir.resolve() and s.title == s.canonical_path.stem:
                    s.title = f"{ki_title} · {s.canonical_path.stem}"
    return out


def _discover_sources_raw(
    *,
    home_dir: Path,
    hub_root: Path | None = None,
    known_projects: set[str] | None = None,
    extra_project_dirs: list[Path] | None = None,
) -> list[DiscoveredMemorySource]:
    home = home_dir.expanduser().resolve()
    allowed_roots: list[Path] = [home]
    for pdir in extra_project_dirs or []:
        try:
            allowed_roots.append(pdir.expanduser().resolve())
        except OSError:
            continue

    known = known_projects or set()
    home_user = home.name
    seen_realpaths: set[str] = set()
    sources: list[DiscoveredMemorySource] = []

    def _add(item: DiscoveredMemorySource | None) -> None:
        if item is not None and len(sources) < _MAX_TOTAL_SOURCES:
            sources.append(item)

    def _extend(items: list[DiscoveredMemorySource]) -> None:
        for item in items:
            _add(item)

    # 1. Claude Code: ~/.claude/projects/*/memory/*.md (project long-term memory) + ~/.claude/CLAUDE.md
    claude_projects = home / ".claude" / "projects"
    if claude_projects.is_dir():
        try:
            proj_dirs = sorted(
                [d for d in claude_projects.iterdir() if d.is_dir()],
                key=lambda d: d.name.lower(),
            )
        except OSError:
            proj_dirs = []
        for pdir in proj_dirs[:80]:
            mem_dir = pdir / "memory"
            if not mem_dir.is_dir():
                continue
            proj_name = _decode_claude_project_slug(pdir.name, known, home_user)
            _extend(
                _scan_markdown_dir(
                    mem_dir,
                    agent_id="claude_code",
                    memory_tier="project" if proj_name else "long_term",
                    project=proj_name,
                    home_dir=home,
                    allowed_roots=allowed_roots,
                    hub_root=hub_root,
                    seen_realpaths=seen_realpaths,
                )
            )
    _extend(
        _scan_markdown_dir(
            home / ".claude" / "memories",
            agent_id="claude_code",
            memory_tier="long_term",
            project=None,
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    _add(
        _build_source(
            agent_id="claude_code",
            memory_tier="rules",
            path=home / ".claude" / "CLAUDE.md",
            project=None,
            title_hint="Claude Code 全局记忆 (CLAUDE.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )

    # 2. Codex: ~/.codex/memories/*.md, ~/.codex/memory/*.md, ~/.codex/MEMORY.md, ~/.codex/AGENTS*.md
    for rel_dir in (".codex/memories", ".codex/memory"):
        _extend(
            _scan_markdown_dir(
                home / rel_dir,
                agent_id="codex",
                memory_tier="long_term",
                project=None,
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
            )
        )
    _add(
        _build_source(
            agent_id="codex",
            memory_tier="long_term",
            path=home / ".codex" / "MEMORY.md",
            project=None,
            title_hint="Codex 长期记忆 (MEMORY.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    for rel_rule, label in (
        (".codex/AGENTS.md", "Codex 全局偏好 (AGENTS.md)"),
        (".codex/AGENTS.override.md", "Codex 全局覆盖规则 (AGENTS.override.md)"),
    ):
        _add(
            _build_source(
                agent_id="codex",
                memory_tier="rules",
                path=home / rel_rule,
                project=None,
                title_hint=label,
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
            )
        )

    # 3. Antigravity: ~/.gemini/antigravity/memories/*.md + knowledge/*/artifacts/*.md + ~/.gemini/GEMINI.md
    _extend(
        _scan_markdown_dir(
            home / ".gemini" / "antigravity" / "memories",
            agent_id="antigravity",
            memory_tier="long_term",
            project=None,
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    _add(
        _build_source(
            agent_id="antigravity",
            memory_tier="long_term",
            path=home / ".gemini" / "antigravity" / "MEMORY.md",
            project=None,
            title_hint="Antigravity 长期记忆 (MEMORY.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    _extend(
        _scan_antigravity_knowledge(
            home / ".gemini" / "antigravity" / "knowledge",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    gemini_rule_owner = "antigravity" if _is_agent_installed("antigravity", home) else "gemini_cli"
    _add(
        _build_source(
            agent_id=gemini_rule_owner,
            memory_tier="rules",
            path=home / ".gemini" / "GEMINI.md",
            project=None,
            title_hint=f"{_AGENT_LABELS[gemini_rule_owner]} 全局规则 (GEMINI.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )

    # 4. Cursor: ~/.cursor/memories/*.md + ~/.cursor/rules/*.{mdc,md}
    _extend(
        _scan_markdown_dir(
            home / ".cursor" / "memories",
            agent_id="cursor",
            memory_tier="long_term",
            project=None,
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    _add(
        _build_source(
            agent_id="cursor",
            memory_tier="long_term",
            path=home / ".cursor" / "MEMORY.md",
            project=None,
            title_hint="Cursor 长期记忆 (MEMORY.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    _extend(
        _scan_markdown_dir(
            home / ".cursor" / "rules",
            agent_id="cursor",
            memory_tier="rules",
            project=None,
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
            extensions=(".mdc", ".md"),
        )
    )

    # 5. Windsurf: ~/.codeium/windsurf/memories/*.md
    _extend(
        _scan_markdown_dir(
            home / ".codeium" / "windsurf" / "memories",
            agent_id="windsurf",
            memory_tier="long_term",
            project=None,
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
            exclude_names={"global_rules.md"},
        )
    )
    _add(
        _build_source(
            agent_id="windsurf",
            memory_tier="rules",
            path=home / ".codeium" / "windsurf" / "memories" / "global_rules.md",
            project=None,
            title_hint="Windsurf 全局规则 (global_rules.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )

    # 6. Gemini CLI: ~/.gemini/memories/*.md + ~/.gemini/MEMORY.md
    _extend(
        _scan_markdown_dir(
            home / ".gemini" / "memories",
            agent_id="gemini_cli",
            memory_tier="long_term",
            project=None,
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )
    _add(
        _build_source(
            agent_id="gemini_cli",
            memory_tier="long_term",
            path=home / ".gemini" / "MEMORY.md",
            project=None,
            title_hint="Gemini CLI 长期记忆 (MEMORY.md)",
            home_dir=home,
            allowed_roots=allowed_roots,
            hub_root=hub_root,
            seen_realpaths=seen_realpaths,
        )
    )

    # 7. OpenCode / WorkBuddy / DeepSeek Harness
    for agent_id, base_rel in (
        ("opencode", ".config/opencode"),
        ("workbuddy", ".workbuddy"),
        ("deepseek_harness", ".dsh"),
    ):
        base = home / base_rel
        _extend(
            _scan_markdown_dir(
                base / "memories",
                agent_id=agent_id,
                memory_tier="long_term",
                project=None,
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
            )
        )
        _add(
            _build_source(
                agent_id=agent_id,
                memory_tier="long_term",
                path=base / "MEMORY.md",
                project=None,
                title_hint=f"{_AGENT_LABELS[agent_id]} 长期记忆 (MEMORY.md)",
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
            )
        )
        _add(
            _build_source(
                agent_id=agent_id,
                memory_tier="rules",
                path=base / "AGENTS.md",
                project=None,
                title_hint=f"{_AGENT_LABELS[agent_id]} 全局规则 (AGENTS.md)",
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
            )
        )

    # 8. Optional explicit project directories (never blind full-disk scans)
    for pdir in extra_project_dirs or []:
        try:
            resolved_proj = pdir.expanduser().resolve()
        except OSError:
            continue
        if not resolved_proj.is_dir():
            continue
        pname = resolved_proj.name[:120]
        _add(
            _build_source(
                agent_id="claude_code",
                memory_tier="project",
                path=resolved_proj / "CLAUDE.local.md",
                project=pname,
                title_hint=f"{pname} · CLAUDE.local.md",
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
            )
        )
        _extend(
            _scan_markdown_dir(
                resolved_proj / ".cursor" / "rules",
                agent_id="cursor",
                memory_tier="project",
                project=pname,
                home_dir=home,
                allowed_roots=allowed_roots,
                hub_root=hub_root,
                seen_realpaths=seen_realpaths,
                extensions=(".mdc", ".md"),
            )
        )

    # Priority order: long_term > project > rules, then newest updated first
    sources.sort(key=lambda s: (_TIER_ORDER[s.memory_tier], -s.updated_at_ms, s.agent_id, s.display_path))
    return sources


def _load_existing_memory_snapshot(
    store: HubStore,
) -> tuple[set[str], set[str], set[tuple[str, str, str]], list[dict[str, Any]]]:
    """Read existing memories & imported/dismissed source_ids for fast dedup + conflict detection."""
    imported_source_ids: set[str] = set()
    dismissed_source_ids: set[str] = set()
    exact_keys: set[tuple[str, str, str]] = set()
    active_memories: list[dict[str, Any]] = []
    now_val = now_ms()

    with store._tx(False) as conn:
        for r in conn.execute(
            """SELECT r.source_id,
                      r.deleted AS raw_deleted,
                      MAX(CASE WHEN m.id IS NOT NULL AND m.deleted = 0 THEN 1 ELSE 0 END) AS has_live_mem,
                      MAX(CASE WHEN m.id IS NOT NULL AND m.deleted = 1 THEN 1 ELSE 0 END) AS has_deleted_mem
                 FROM raw_events r
                 LEFT JOIN memory_evidence me ON me.raw_id = r.id
                 LEFT JOIN memories m ON m.id = me.memory_id
                WHERE r.source = 'agent.memory' AND COALESCE(r.source_id, '') != ''
                GROUP BY r.source_id, r.deleted"""
        ):
            sid = str(r["source_id"])
            if not int(r["raw_deleted"] or 0) and int(r["has_live_mem"] or 0):
                imported_source_ids.add(sid)
            elif int(r["raw_deleted"] or 0) or int(r["has_deleted_mem"] or 0):
                dismissed_source_ids.add(sid)

        m_cols = store._memory_columns(conn)
        has_manual_edited = "manual_edited" in m_cols
        has_trust = "trust_level" in m_cols
        has_decayed = "decayed" in m_cols
        has_expires = "expires_at" in m_cols
        rows = conn.execute(
            f"""SELECT id, title, body, kind, project, origin, curated_by, needs_review,
                       {"manual_edited" if has_manual_edited else "0 AS manual_edited"},
                       {"trust_level" if has_trust else "'user_direct' AS trust_level"},
                       {"COALESCE(decayed, 0)" if has_decayed else "0"} AS decayed,
                       {"expires_at" if has_expires else "NULL"} AS expires_at
                  FROM memories
                 WHERE deleted = 0"""
        ).fetchall()
        for r in rows:
            proj_k = (str(r["project"] or "").strip().lower())
            exact_keys.add((proj_k, _norm_compare(r["title"]), _norm_compare(r["body"])))
            is_expired = r["expires_at"] is not None and int(r["expires_at"]) <= now_val
            if not int(r["needs_review"] or 0) and not int(r["decayed"] or 0) and not is_expired:
                title = str(r["title"] or "")
                body = str(r["body"] or "")
                active_memories.append(
                    {
                        "id": str(r["id"]),
                        "title": title,
                        "body": body,
                        "project": proj_k,
                        "origin": str(r["origin"] or ""),
                        "curated_by": str(r["curated_by"] or ""),
                        "user_confirmed": bool(
                            int(r["manual_edited"] or 0) == 1
                            or str(r["origin"] or "") == "manual"
                            or str(r["trust_level"] or "") == "user_direct"
                        ),
                        "norm_title": _norm_compare(title),
                        "title_tokens": store._conflict_topic_tokens(title),
                        "body_tokens": store._conflict_topic_tokens(f"{title} {body}"),
                        "polarity": store._text_polarity(f"{title} {body}"),
                    }
                )
    from .md_memory import ARCHIVE_DIR, MarkdownMemoryStore, _is_expired_date
    from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

    if is_markdown_memory_active(store.data_dir):
        ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
        seen_active_ids = {str(m["id"]) for m in active_memories}
        for card in ms.list_cards():
            if (
                card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                or card.status != "active"
                or _is_expired_date(card.expires_at)
            ):
                continue
            proj_k = str(card.project or "").strip().lower()
            exact_keys.add((proj_k, _norm_compare(card.title), _norm_compare(card.body)))
            if card.id not in seen_active_ids:
                seen_active_ids.add(card.id)
                active_memories.append(
                    {
                        "id": card.id,
                        "title": card.title,
                        "body": card.body,
                        "project": proj_k,
                        "origin": "markdown",
                        "curated_by": str(card.author or "owner"),
                        "user_confirmed": str(card.author or "").lower() in {"owner", "user", "manual"},
                        "norm_title": _norm_compare(card.title),
                        "title_tokens": store._conflict_topic_tokens(card.title),
                        "body_tokens": store._conflict_topic_tokens(f"{card.title} {card.body}"),
                        "polarity": store._text_polarity(f"{card.title} {card.body}"),
                    }
                )
    return imported_source_ids, dismissed_source_ids, exact_keys, active_memories


def _find_conflicts(
    store: HubStore,
    entry: ParsedMemoryEntry,
    *,
    agent_id: str,
    active_memories: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Detect conflicts against existing active memories in the same scope without mutating them."""
    proj_k = (entry.project or "").strip().lower()
    e_norm_title = _norm_compare(entry.title)
    e_title_toks = store._conflict_topic_tokens(entry.title)
    e_body_toks = store._conflict_topic_tokens(f"{entry.title} {entry.body}")
    e_pol = store._text_polarity(f"{entry.title} {entry.body}")
    curated_tag = f"agent-import:{agent_id}"

    conflicts: list[dict[str, Any]] = []
    for existing in active_memories:
        if existing["project"] != proj_k:
            continue
        union_b = e_body_toks | existing["body_tokens"]
        shared_b = e_body_toks & existing["body_tokens"]
        jaccard = (len(shared_b) / len(union_b)) if union_b else 0.0

        t_shared = e_title_toks & existing["title_tokens"]
        t_union = e_title_toks | existing["title_tokens"]
        t_sim = (len(t_shared) / len(t_union)) if t_union else 0.0

        exact_title = bool(e_norm_title and e_norm_title == existing["norm_title"])
        opposite_pol = (e_pol == "pos" and existing["polarity"] == "neg") or (
            e_pol == "neg" and existing["polarity"] == "pos"
        )
        different_source = existing["curated_by"] != curated_tag

        reason = ""
        if opposite_pol and (
            exact_title
            or len(t_shared) >= 2
            or t_sim >= 0.45
            or len(shared_b) >= 3
            or jaccard >= 0.30
        ):
            reason = "与已有记忆存在反向表述"
        elif exact_title and jaccard < 0.75:
            reason = "同名记忆内容不一致"
        elif (existing["user_confirmed"] or different_source) and len(shared_b) >= 3 and jaccard >= 0.55:
            reason = "与已有确认记忆或其他来源主题重叠"
        if reason:
            conflicts.append(
                {
                    "id": existing["id"],
                    "title": existing["title"],
                    "user_confirmed": existing["user_confirmed"],
                    "curated_by": existing["curated_by"],
                    "reason": reason,
                }
            )
    return conflicts[:5]


def discover_agent_memories(
    store: HubStore,
    *,
    home_dir: Path | None = None,
    extra_project_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Read-only scan of other local Agents' long-term & project memory files."""
    home = (home_dir or Path.home()).expanduser().resolve()
    known_projects: set[str] = set()
    try:
        for p in store.list_projects(agent=False):
            name = str(p.get("project") or p.get("name") or "").strip()
            if name and name != "unassigned":
                known_projects.add(name)
    except Exception:
        known_projects = set()

    raw_sources = _discover_sources_raw(
        home_dir=home,
        hub_root=getattr(store, "data_dir", None),
        known_projects=known_projects,
        extra_project_dirs=extra_project_dirs,
    )
    imported_sids, dismissed_sids, exact_keys, _ = _load_existing_memory_snapshot(store)
    handled_sids = imported_sids | dismissed_sids

    agent_buckets: dict[str, dict[str, Any]] = {}
    for aid, aname in _AGENT_LABELS.items():
        agent_buckets[aid] = {
            "agent_id": aid,
            "agent_name": aname,
            "installed": _is_agent_installed(aid, home),
            "source_count": 0,
            "entry_count": 0,
            "new_entry_count": 0,
            "tiers": [],
        }

    serialized_sources: list[dict[str, Any]] = []
    total_entries = 0
    total_new = 0
    total_already = 0

    for src in raw_sources:
        already_cnt = 0
        sample_titles: list[str] = []
        for entry in src.entries:
            sid = f"agmem:{src.agent_id}:{entry.fingerprint}"
            ekey = ((entry.project or "").strip().lower(), _norm_compare(entry.title), _norm_compare(entry.body))
            if sid in handled_sids or ekey in exact_keys:
                already_cnt += 1
            if len(sample_titles) < 3 and not _entry_has_sensitive_secret(entry):
                sample_titles.append(_redact_preview_str(entry.title, max_len=100))
        entry_cnt = len(src.entries)
        new_cnt = max(0, entry_cnt - already_cnt)
        total_entries += entry_cnt
        total_new += new_cnt
        total_already += already_cnt

        bucket = agent_buckets[src.agent_id]
        bucket["installed"] = True
        bucket["source_count"] += 1
        bucket["entry_count"] += entry_cnt
        bucket["new_entry_count"] += new_cnt
        if src.memory_tier not in bucket["tiers"]:
            bucket["tiers"].append(src.memory_tier)

        serialized_sources.append(
            {
                "source_key": src.source_key,
                "agent_id": src.agent_id,
                "agent_name": src.agent_name,
                "memory_tier": src.memory_tier,
                "tier_label": _TIER_LABELS[src.memory_tier],
                "project": src.project,
                "display_path": src.display_path,
                "title": src.title,
                "entry_count": entry_cnt,
                "already_imported_count": already_cnt,
                "new_entry_count": new_cnt,
                "updated_at_ms": src.updated_at_ms,
                "size_bytes": src.size_bytes,
                "sample_titles": sample_titles,
            }
        )

    agents_list = [
        b for b in agent_buckets.values() if b["source_count"] > 0 or b["installed"]
    ]
    agents_list.sort(key=lambda b: (-b["source_count"], -int(b["installed"]), b["agent_name"]))

    return {
        "ok": True,
        "scanned_at_ms": now_ms(),
        "agents": agents_list,
        "sources": serialized_sources,
        "totals": {
            "agents_with_memories": sum(1 for b in agents_list if b["source_count"] > 0),
            "sources": len(serialized_sources),
            "entries": total_entries,
            "new_entries": total_new,
            "already_imported": total_already,
        },
        "read_only_guarantee": True,
    }


def import_agent_memories(
    store: HubStore,
    *,
    source_keys: list[str],
    authorized: bool,
    home_dir: Path | None = None,
    extra_project_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Import authorized external Agent memory sources with provenance, dedup & conflict gating."""
    if not authorized:
        raise ValueError("Explicit user authorization (`authorized=true`) is required before importing.")
    wanted_keys = list(dict.fromkeys(str(k).strip() for k in source_keys if str(k).strip()))
    if not wanted_keys:
        raise ValueError("Select at least one discovered memory source to import.")
    wanted_set = set(wanted_keys)

    home = (home_dir or Path.home()).expanduser().resolve()
    known_projects: set[str] = set()
    try:
        for p in store.list_projects(agent=False):
            name = str(p.get("project") or p.get("name") or "").strip()
            if name and name != "unassigned":
                known_projects.add(name)
    except Exception:
        known_projects = set()

    raw_sources = _discover_sources_raw(
        home_dir=home,
        hub_root=getattr(store, "data_dir", None),
        known_projects=known_projects,
        extra_project_dirs=extra_project_dirs,
    )
    by_key = {s.source_key: s for s in raw_sources}

    imported_sids, dismissed_sids, exact_keys, active_memories = _load_existing_memory_snapshot(store)

    counts = {"added": 0, "skipped": 0, "conflict": 0, "failed": 0}
    results: list[dict[str, Any]] = []
    sources_processed = 0
    touched_projects: set[str | None] = set()

    for key in wanted_keys:
        if key not in by_key:
            counts["failed"] += 1
            results.append(
                {
                    "status": "failed",
                    "source_key": key,
                    "agent_id": "",
                    "agent_name": "",
                    "display_path": "",
                    "project": None,
                    "title": key,
                    "kind": "fact",
                    "memory_id": None,
                    "evidence_id": None,
                    "needs_review": False,
                    "conflicts_with": [],
                    "reason": "source_not_found",
                    "detail": "未找到该来源，可能已被移动或超出允许范围。",
                }
            )

    selected_sources = [by_key[k] for k in wanted_keys if k in by_key]
    seen_batch_keys: set[str] = set()

    for src in selected_sources:
        if src.source_key in seen_batch_keys:
            continue
        seen_batch_keys.add(src.source_key)
        sources_processed += 1

        for entry in src.entries:
            sid = f"agmem:{src.agent_id}:{entry.fingerprint}"
            ekey = ((entry.project or "").strip().lower(), _norm_compare(entry.title), _norm_compare(entry.body))

            # 1. Fail-closed secret check: never import raw API keys/passwords into memories
            if _entry_has_sensitive_secret(entry):
                counts["failed"] += 1
                results.append(
                    {
                        "status": "failed",
                        "source_key": src.source_key,
                        "agent_id": src.agent_id,
                        "agent_name": src.agent_name,
                        "display_path": src.display_path,
                        "project": entry.project,
                        "title": _safe_blocked_title(entry),
                        "kind": entry.kind,
                        "memory_id": None,
                        "evidence_id": None,
                        "needs_review": False,
                        "conflicts_with": [],
                        "reason": "sensitive_secret_detected",
                        "detail": "检测到疑似密钥或凭据，已阻止导入；建议改存到加密资料库 (Vault)。",
                    }
                )
                continue

            # 2. Idempotent dedup: repeated import, previously dismissed, or identical content -> skipped
            if sid in imported_sids or sid in dismissed_sids or ekey in exact_keys:
                counts["skipped"] += 1
                skip_reason = (
                    "previously_dismissed"
                    if sid in dismissed_sids and sid not in imported_sids
                    else ("already_imported" if sid in imported_sids else "duplicate_content")
                )
                skip_detail = (
                    "此前已移除/放弃过该导入条目，已跳过（不再重复恢复）。"
                    if skip_reason == "previously_dismissed"
                    else "已存在相同记忆，已跳过（不重复创建）。"
                )
                results.append(
                    {
                        "status": "skipped",
                        "source_key": src.source_key,
                        "agent_id": src.agent_id,
                        "agent_name": src.agent_name,
                        "display_path": src.display_path,
                        "project": entry.project,
                        "title": entry.title,
                        "kind": entry.kind,
                        "memory_id": None,
                        "evidence_id": None,
                        "needs_review": False,
                        "conflicts_with": [],
                        "reason": skip_reason,
                        "detail": skip_detail,
                    }
                )
                continue

            # 3. Conflict check against active memories (never overwrite user-confirmed content)
            conflicts = _find_conflicts(
                store,
                entry,
                agent_id=src.agent_id,
                active_memories=active_memories,
            )
            is_conflict = bool(conflicts)

            try:
                # 4. Ingest immutable L0 provenance record first
                ingested = store.ingest_event(
                    RawEventIn(
                        source="agent.memory",
                        kind="external_agent_memory",
                        t_start=entry.updated_at_ms or now_ms(),
                        actor="external_agent",
                        project=entry.project,
                        content={
                            "title": entry.title[:200],
                            "text": entry.raw_text,
                            "summary": entry.body[:280],
                        },
                        context={
                            "source_agent": src.agent_id,
                            "source_agent_name": src.agent_name,
                            "memory_tier": src.memory_tier,
                            "source_section": entry.section,
                            "original_project": entry.project,
                            "original_updated_at_ms": entry.updated_at_ms,
                            "external_agent_inference": True,
                        },
                        provenance=Provenance(
                            connector=f"agent-memory-import:{src.agent_id}",
                            source_id=sid,
                            source_hash=src.content_sha256,
                            content_hash=entry.fingerprint,
                            locator=src.display_path,
                            extra={
                                "source_agent": src.agent_id,
                                "source_agent_name": src.agent_name,
                                "source_tier": src.memory_tier,
                                "source_section": entry.section,
                                "original_project": entry.project,
                                "original_updated_at_ms": entry.updated_at_ms,
                            },
                        ),
                        privacy=Privacy(tier="shareable"),
                    )
                )
                ev_id = str(ingested["event"]["id"])
                resolved_project = ingested["event"].get("project") or entry.project

                tags = [
                    f"agent:{src.agent_id}",
                    f"agent_tier:{src.memory_tier}",
                ]
                if is_conflict:
                    tags.extend(["tentative", "import_conflict"])

                mem_in = MemoryCurationIn(
                    title=entry.title[:240],
                    body=entry.body[:32000],
                    kind=entry.kind,
                    project=resolved_project,
                    scope="project" if resolved_project else "global",
                    trust_level="untrusted_external",
                    tags=tags,
                    evidence_ids=[ev_id],
                )
                with store._tx(True) as conn:
                    mem_id = store._save_memory_tx(
                        conn,
                        mem_in,
                        origin="curated",
                        curated_by=f"agent-import:{src.agent_id}",
                        allow_local_only=True,
                        now=now_ms(),
                    )
                    saved_row = conn.execute(
                        "SELECT needs_review FROM memories WHERE id=?", (mem_id,)
                    ).fetchone()
                    saved_needs_review = bool(saved_row["needs_review"]) if saved_row else is_conflict

                from .md_memory import VALID_KINDS, MarkdownMemoryStore
                from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

                if is_markdown_memory_active(store.data_dir):
                    ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
                    md_kind = entry.kind if entry.kind in VALID_KINDS else "fact"
                    with contextlib.suppress(ValueError, OSError):
                        ms.upsert_card(
                            title=entry.title[:240],
                            body=entry.body[:32000],
                            kind=md_kind,
                            scope="project" if resolved_project else "global",
                            project=resolved_project,
                            tags=tags,
                            author=f"agent-import:{src.agent_id}",
                            evidence_ids=[ev_id],
                            card_id=mem_id,
                            status="needs_review" if (is_conflict or saved_needs_review) else "active",
                            reindex=True,
                        )

                imported_sids.add(sid)
                exact_keys.add(ekey)
                touched_projects.add(resolved_project)

                if is_conflict:
                    counts["conflict"] += 1
                    results.append(
                        {
                            "status": "conflict",
                            "source_key": src.source_key,
                            "agent_id": src.agent_id,
                            "agent_name": src.agent_name,
                            "display_path": src.display_path,
                            "project": resolved_project,
                            "title": entry.title,
                            "kind": entry.kind,
                            "memory_id": mem_id,
                            "evidence_id": ev_id,
                            "needs_review": True,
                            "conflicts_with": conflicts,
                            "reason": conflicts[0]["reason"],
                            "detail": "与已有记忆存在冲突，已标为待核对，未覆盖原内容。",
                        }
                    )
                else:
                    # Add to in-memory active index so later sources in the same batch detect cross-agent conflicts!
                    if not saved_needs_review:
                        active_memories.append(
                            {
                                "id": mem_id,
                                "title": entry.title,
                                "body": entry.body,
                                "project": (resolved_project or "").strip().lower(),
                                "origin": "curated",
                                "curated_by": f"agent-import:{src.agent_id}",
                                "user_confirmed": False,
                                "norm_title": _norm_compare(entry.title),
                                "title_tokens": store._conflict_topic_tokens(entry.title),
                                "body_tokens": store._conflict_topic_tokens(f"{entry.title} {entry.body}"),
                                "polarity": store._text_polarity(f"{entry.title} {entry.body}"),
                            }
                        )
                    counts["added"] += 1
                    results.append(
                        {
                            "status": "added",
                            "source_key": src.source_key,
                            "agent_id": src.agent_id,
                            "agent_name": src.agent_name,
                            "display_path": src.display_path,
                            "project": resolved_project,
                            "title": entry.title,
                            "kind": entry.kind,
                            "memory_id": mem_id,
                            "evidence_id": ev_id,
                            "needs_review": saved_needs_review,
                            "conflicts_with": [],
                            "reason": "quarantined_untrusted" if saved_needs_review else "imported",
                            "detail": (
                                "已导入但检测到潜在提示注入，已转入待核对队列。"
                                if saved_needs_review
                                else f"已导入（保留「{src.agent_name}」外部来源标记，未自动视为本人确认）。"
                            ),
                        }
                    )
            except Exception as exc:
                counts["failed"] += 1
                results.append(
                    {
                        "status": "failed",
                        "source_key": src.source_key,
                        "agent_id": src.agent_id,
                        "agent_name": src.agent_name,
                        "display_path": src.display_path,
                        "project": entry.project,
                        "title": entry.title,
                        "kind": entry.kind,
                        "memory_id": None,
                        "evidence_id": None,
                        "needs_review": False,
                        "conflicts_with": [],
                        "reason": "import_error",
                        "detail": str(exc)[:240],
                    }
                )

    if touched_projects:
        for proj in touched_projects:
            with contextlib.suppress(Exception):
                store._sync_curated_change(proj)

    return {
        "ok": True,
        "summary": {
            "added": counts["added"],
            "skipped": counts["skipped"],
            "conflict": counts["conflict"],
            "failed": counts["failed"],
            "total_entries": sum(counts.values()),
            "sources_processed": sources_processed,
            "requested_sources": len(wanted_set),
        },
        "results": results,
    }
