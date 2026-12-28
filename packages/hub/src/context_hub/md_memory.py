"""Plan-D-Shallow Pure Markdown Memory Engine (Phase 1 · REC-305).

Makes `<data_dir>/memory/` the single, zero-SQLite source of truth for durable personal
memory, decisions, and project profiles:

    memory/
    ├── MEMORY.md                   # Hot TOC (hard-capped <= 200 lines, zero ev_... IDs)
    ├── .raw-memory-manifest.json   # Externalized evidence_ids, SHA-256 & privacy metadata
    ├── .md_memory.lock             # Advisory fcntl lock serializing concurrent writers
    ├── user/                       # profile.md + global preferences / workflows / facts
    ├── projects/<slug>/README.md   # 1-hop canonical project hub (overview, decisions, rules)
    ├── decisions/                  # Standalone cross-project bi-temporal decisions
    └── archive/                    # Physically isolated superseded / retracted / archived cards

Design invariants:
- Zero SQLite reads or writes for Memory operations.
- Fail-closed privacy: `local_only` items, Vault raw events, raw `ev_...` IDs, and
  unredacted secrets are hard-blocked; `withdraw_evidence()` scrubs withdrawn `raw_ids`
  across both active and archived entries and replaces derived prose with a retraction notice.
- Bi-temporal safety: superseding or retracting a card physically moves it into `archive/`
  and removes it from `MEMORY.md` and default recall (eliminating flat-MD stale leaks).
- External-edit friendly: plain Markdown files written directly by external editors or agents
  (even without frontmatter) are discovered intact without overwrite; programmatic updates
  support `expected_sha256` optimistic concurrency conflict detection (`409`).
"""

from __future__ import annotations

import contextlib
import datetime
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
from collections import OrderedDict, defaultdict
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import yaml

from .atomic_io import (
    atomic_write_json,
    atomic_write_text,
    backup_corrupt_file,
    exclusive_file_lock,
    read_json_dict_safe,
)
from .bilingual import bilingual_concept_ids
from .cloud_files import is_placeholder, local_file_stat
from .evidence_visibility import (
    evidence_sql,
    hide_withheld_successors,
    lookup_only_ids,
    ordinary_source,
    visible_profiles,
    withheld_project_refs,
)
from .memory_layout import (
    ACTIVE_DIRS,
    MANIFEST_FILENAME,
    is_markdown_memory_active,
    markdown_memory_unavailable,
    markdown_withdrawal_pending,
    publishing_markdown_owner,
)
from .models import new_ulid, now_ms
from .privacy import detect_outbound_sensitive, redact_sensitive_text
from .project_resolver import normalize_project_slug
from .tokenizer import extract_salient_query_units, normalize_text, score_query_salience

MEMORY_TOC_MAX_LINES = 200
MAX_MARKDOWN_CARD_BYTES = 1 * 1024 * 1024
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
LOCK_FILENAME = ".md_memory.lock"
MANIFEST_SCHEMA_VERSION = 1
LAYOUT_VERSION = "plan-d-shallow"

ARCHIVE_DIR = "archive"
ALLOWED_TOP_DIRS: frozenset[str] = frozenset((*ACTIVE_DIRS, ARCHIVE_DIR))
VALID_KINDS: frozenset[str] = frozenset(
    {
        "preference",
        "workflow",
        "fact",
        "commitment",
        "person",
        "decision",
        "project",
        "user_profile",
        "manual",
    }
)
VALID_STATUSES: frozenset[str] = frozenset(
    {"active", "superseded", "retracted", "archived", "needs_review"}
)
INACTIVE_STATUSES: frozenset[str] = frozenset({"superseded", "retracted", "archived"})

_UNSET_STR = "__unset__"
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n([^\r\n\s].*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_H1_RE = re.compile(r"^\s*#\s+(.+?)\s*$", re.MULTILINE)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_RAW_EV_ID_RE = re.compile(r"\bev_[0-9A-Z]{20,}\b")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,79}$")


class MarkdownConflictError(RuntimeError):
    """Raised when a card on disk changed since the caller read `expected_sha256`."""

    status_code = 409


class MarkdownFileReadError(ValueError):
    """Raised when a bounded O_NOFOLLOW + S_ISREG read refuses a symlink, FIFO, or oversized file."""

    def __init__(self, message: str, *, reason: str = "os_error") -> None:
        super().__init__(message)
        self.reason = reason


def _map_open_oserror(exc: OSError, name: str) -> Exception:
    if exc.errno == errno.ENOENT:
        return exc
    symlink_errnos = {errno.ELOOP}
    if hasattr(errno, "EMLINK"):
        symlink_errnos.add(errno.EMLINK)
    if exc.errno in symlink_errnos:
        return MarkdownFileReadError(f"Symlink refused while reading {name}", reason="symlink")
    if exc.errno in {errno.EISDIR, errno.ENOTDIR, getattr(errno, "EOPNOTSUPP", -1)}:
        return MarkdownFileReadError(f"Non-regular file refused: {name}", reason="non_regular")
    return MarkdownFileReadError(f"Unable to safely read {name}: {exc.strerror or exc}", reason="os_error")


def read_regular_bytes_bounded(
    path: Path,
    *,
    max_bytes: int = MAX_MARKDOWN_CARD_BYTES,
    root: Path | None = None,
    reject_placeholder: bool = False,
) -> bytes:
    """Atomically read a regular non-symlink file with O_NOFOLLOW, O_NONBLOCK, S_ISREG, and a hard byte cap.

    When ``root`` is provided, traverses each path segment from ``root`` using ``dir_fd`` with
    ``O_DIRECTORY | O_NOFOLLOW`` so neither intermediate directories nor the leaf can be swapped
    via symlink TOCTOU. Never blocks on FIFOs and never allocates more than ``max_bytes + 1`` bytes.
    """
    cap = max(0, int(max_bytes))
    target = Path(path)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    o_directory = getattr(os, "O_DIRECTORY", 0)
    o_cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flags = os.O_RDONLY | o_directory | o_nofollow | o_cloexec
    file_flags = os.O_RDONLY | o_nofollow | o_nonblock | o_cloexec

    dir_fd: int | None = None
    fd = -1
    try:
        if root is not None:
            root_path = Path(root)
            try:
                rel = target.relative_to(root_path)
            except ValueError as exc:
                raise MarkdownFileReadError(
                    f"Path escapes allowed root directory: {target.name}",
                    reason="path_escape",
                ) from exc
            if not rel.parts or any(part in {"", ".", ".."} for part in rel.parts):
                raise MarkdownFileReadError(
                    f"Invalid relative path: {target.name}",
                    reason="path_escape",
                )
            try:
                cur_fd = os.open(str(root_path), dir_flags)
            except OSError as exc:
                if exc.errno == errno.ENOTDIR:
                    with contextlib.suppress(OSError):
                        if stat.S_ISLNK(root_path.lstat().st_mode):
                            raise MarkdownFileReadError(
                                f"Symlink refused while reading {root_path.name or root_path}",
                                reason="symlink",
                            ) from exc
                mapped = _map_open_oserror(exc, root_path.name or str(root_path))
                if mapped is exc:
                    raise
                raise mapped from exc
            dir_fd = cur_fd
            for part in rel.parts[:-1]:
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
                except OSError as exc:
                    if exc.errno == errno.ENOTDIR:
                        with contextlib.suppress(OSError):
                            if stat.S_ISLNK(
                                os.stat(part, dir_fd=dir_fd, follow_symlinks=False).st_mode
                            ):
                                raise MarkdownFileReadError(
                                    f"Symlink refused while reading {part}",
                                    reason="symlink",
                                ) from exc
                    mapped = _map_open_oserror(exc, part)
                    if mapped is exc:
                        raise
                    raise mapped from exc
                os.close(dir_fd)
                dir_fd = next_fd
            leaf = rel.parts[-1]
            if reject_placeholder:
                if leaf.endswith(".icloud"):
                    raise MarkdownFileReadError(
                        f"Cloud placeholder refused: {leaf}", reason="placeholder"
                    )
                try:
                    pre_st = os.stat(leaf, dir_fd=dir_fd, follow_symlinks=False)
                except OSError as exc:
                    mapped = _map_open_oserror(exc, leaf)
                    if mapped is exc:
                        raise
                    raise mapped from exc
                if not stat.S_ISREG(pre_st.st_mode):
                    reason = "symlink" if stat.S_ISLNK(pre_st.st_mode) else "non_regular"
                    raise MarkdownFileReadError(f"Non-regular file refused: {leaf}", reason=reason)
                if is_placeholder(target, pre_st):
                    raise MarkdownFileReadError(
                        f"Cloud placeholder refused: {leaf}", reason="placeholder"
                    )
            try:
                fd = os.open(leaf, file_flags, dir_fd=dir_fd)
            except OSError as exc:
                mapped = _map_open_oserror(exc, leaf)
                if mapped is exc:
                    raise
                raise mapped from exc
        else:
            if reject_placeholder:
                if target.name.endswith(".icloud"):
                    raise MarkdownFileReadError(
                        f"Cloud placeholder refused: {target.name}", reason="placeholder"
                    )
                try:
                    pre_st = target.stat(follow_symlinks=False)
                except OSError as exc:
                    mapped = _map_open_oserror(exc, target.name)
                    if mapped is exc:
                        raise
                    raise mapped from exc
                if not stat.S_ISREG(pre_st.st_mode):
                    reason = "symlink" if stat.S_ISLNK(pre_st.st_mode) else "non_regular"
                    raise MarkdownFileReadError(
                        f"Non-regular file refused: {target.name}", reason=reason
                    )
                if is_placeholder(target, pre_st):
                    raise MarkdownFileReadError(
                        f"Cloud placeholder refused: {target.name}", reason="placeholder"
                    )
            try:
                fd = os.open(str(target), file_flags)
            except OSError as exc:
                mapped = _map_open_oserror(exc, target.name)
                if mapped is exc:
                    raise
                raise mapped from exc

        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MarkdownFileReadError(
                f"Non-regular file refused: {target.name}", reason="non_regular"
            )
        if reject_placeholder and is_placeholder(target, st):
            raise MarkdownFileReadError(
                f"Cloud placeholder refused: {target.name}", reason="placeholder"
            )
        if st.st_size > cap:
            raise MarkdownFileReadError(
                f"File exceeds {cap}-byte limit: {target.name}", reason="oversized"
            )

        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            while True:
                remaining = (cap + 1) - total
                if remaining <= 0:
                    raise MarkdownFileReadError(
                        f"File exceeds {cap}-byte limit: {target.name}", reason="oversized"
                    )
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                total += len(chunk)
                if total > cap:
                    raise MarkdownFileReadError(
                        f"File exceeds {cap}-byte limit: {target.name}", reason="oversized"
                    )
                chunks.append(chunk)
        return b"".join(chunks)
    finally:
        if fd >= 0:
            os.close(fd)
        if dir_fd is not None:
            os.close(dir_fd)


def read_regular_text_bounded(
    path: Path,
    *,
    max_bytes: int = MAX_MARKDOWN_CARD_BYTES,
    root: Path | None = None,
    reject_placeholder: bool = False,
    encoding: str = "utf-8",
    errors: str = "replace",
) -> str:
    """Decode bytes returned by ``read_regular_bytes_bounded`` as text."""
    raw = read_regular_bytes_bounded(
        path,
        max_bytes=max_bytes,
        root=root,
        reject_placeholder=reject_placeholder,
    )
    return raw.decode(encoding, errors=errors)


@dataclass(slots=True)
class MarkdownCard:
    id: str
    rel_path: str
    title: str
    body: str
    kind: str = "fact"
    scope: str = "global"
    project: str | None = None
    status: str = "active"
    as_of: str = ""
    updated_at: str = ""
    supersedes: str | None = None
    superseded_by: str | None = None
    expires_at: str | None = None
    summary: str = ""
    tags: list[str] = field(default_factory=list)
    author: str = "owner"
    evidence_ids: list[str] = field(default_factory=list)
    privacy_tier: str = "shareable"
    preload_in_toc: bool = True
    sha256: str = ""
    has_frontmatter: bool = True
    valid_at_ms: int | None = None
    expires_at_ms: int | None = None
    binding_missing: bool = False

    def available(
        self, *, today: str | None = None, include_expired: bool = False, allow_local_only: bool = False,
        include_scheduled: bool = False, include_unbound: bool = False,
    ) -> bool:
        """Apply declared access and precision of the Markdown validity dates."""
        if self.binding_missing and not include_unbound:
            return False
        if not allow_local_only and self.privacy_tier not in {"shareable", "redacted"}:
            return False
        ref = today or _today_iso()
        if not include_scheduled:
            if self.valid_at_ms is not None:
                if self.valid_at_ms > now_ms():
                    return False
            elif self.as_of and _ISO_DATE_RE.match(self.as_of) and self.as_of > ref:
                return False
        return include_expired or not self.expired(today=ref)

    def expired(self, *, today: str | None = None) -> bool:
        # Older mirrors printed a UTC day next to the precise receipt. Comparing
        # both independently can expire the card early at local midnight.
        if self.expires_at_ms is not None:
            return self.expires_at_ms <= now_ms()
        return _is_expired_date(self.expires_at, today=today)

    def current_focus(self) -> MarkdownCard | None:
        """Strip technical expiry annotations and elapsed items from retrieved profile text."""
        if self.kind != "user_profile" or " <!-- until-ms=" not in self.body:
            return self
        lines = []
        for line in self.body.splitlines():
            if expiry := re.search(r" <!-- until-ms=(\d+) -->$", line):
                if int(expiry[1]) <= now_ms():
                    continue
                line = line[:expiry.start()]
            lines.append(line)
        summary = next((line[2:] for line in lines if line.startswith("- ")), "")
        body = "\n".join(lines).rstrip().removesuffix("## Current Focus").rstrip()
        return replace(self, body=body, summary=_one_line(summary, 100)) if summary else None

    def for_project(self, project: str | None) -> MarkdownCard | None:
        """Scope a read without rewriting the owner's file or disclosing another focus."""
        target = _norm_project_key(project)
        if not target:
            return self
        if self.project or self.scope == "project":
            return self if _norm_project_key(self.project) == target else None
        if self.kind != "user_profile" or "## Current Focus" not in self.body:
            return self
        # _render_user_profile_body writes project-scoped focus as '- (slug) ...'.
        lines = []
        focus = skip = False
        for line in self.body.splitlines():
            if line.startswith("#"):
                focus = line.strip() == "## Current Focus"
                skip = False
            if focus and line.startswith("- "):
                tag = re.match(r"^- \(([^)]+)\) ", line)
                skip = bool(tag and _norm_project_key(tag[1]) != target)
            if not skip:
                lines.append(line)
        body = "\n".join(lines).strip().removesuffix("## Current Focus").rstrip()
        summary = next((ln[2:] for ln in lines if ln.startswith("- ")), "")
        return replace(self, body=body, summary=_one_line(summary, 100)) if summary else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rel_path": self.rel_path,
            "title": self.title,
            "body": self.body,
            "kind": self.kind,
            "scope": self.scope,
            "project": self.project,
            "status": self.status,
            "as_of": self.as_of,
            "updated_at": self.updated_at,
            "supersedes": self.supersedes,
            "superseded_by": self.superseded_by,
            "expires_at": self.expires_at,
            "summary": self.summary,
            "tags": list(self.tags),
            "author": self.author,
            "evidence_ids": [] if self.binding_missing else list(self.evidence_ids),
            **({"binding_missing": True} if self.binding_missing else {}),
            "privacy_tier": self.privacy_tier,
            "preload_in_toc": self.preload_in_toc,
            "sha256": self.sha256,
            "has_frontmatter": self.has_frontmatter,
        }


@dataclass(slots=True)
class MarkdownSearchHit:
    card: MarkdownCard
    score: float
    matched_terms: list[str] = field(default_factory=list)
    cross_language_match: bool = False


_FileStatSig = tuple[int, int, int, int]  # (st_mtime_ns, st_ctime_ns, st_size, st_ino)
_ManifestSig = _FileStatSig | None
_DirFileSig = tuple[str, int, int, int, int]  # (rel_path, st_mtime_ns, st_ctime_ns, st_size, st_ino)
_DirScanSignature = tuple[_ManifestSig, tuple[_DirFileSig, ...]]
_UNSAFE_MANIFEST = object()


@dataclass(slots=True)
class _ScanCacheEntry:
    signature: _DirScanSignature
    cards: tuple[MarkdownCard, ...]
    by_rel: dict[str, tuple[_FileStatSig, MarkdownCard]]


@dataclass(slots=True)
class _SingleCardCacheEntry:
    manifest_sig: _ManifestSig
    file_sig: _FileStatSig
    card: MarkdownCard


_SCAN_CACHE_MAX_ENTRIES = 64
_SINGLE_CARD_CACHE_MAX_ENTRIES = 256
_SCAN_CACHE_LOCK = threading.RLock()
_SCAN_CACHE: OrderedDict[tuple[str, bool], _ScanCacheEntry] = OrderedDict()
_SINGLE_CARD_CACHE: OrderedDict[tuple[str, str], _SingleCardCacheEntry] = OrderedDict()


_READ_CARDS: ContextVar[dict[tuple[str, bool], _ScanCacheEntry] | None] = ContextVar(
    "markdown_read_cards", default=None,
)


@contextlib.contextmanager
def markdown_read_scope():
    """Share parsed originals across one recall, never visibility decisions or response data."""
    token = _READ_CARDS.set({})
    try:
        yield
    finally:
        _READ_CARDS.reset(token)


def _clone_card(card: MarkdownCard) -> MarkdownCard:
    """Return a defensive copy of a cached MarkdownCard so callers cannot mutate cache state."""
    return replace(card, tags=list(card.tags), evidence_ids=list(card.evidence_ids))


def _invalidate_root_scan_cache(root: Path | str) -> None:
    """Clear all cached scans and single-card entries for `root`."""
    root_key = str(Path(root))
    with _SCAN_CACHE_LOCK:
        _SCAN_CACHE.pop((root_key, False), None)
        _SCAN_CACHE.pop((root_key, True), None)
        for k in [k for k in _SINGLE_CARD_CACHE if k[0] == root_key]:
            _SINGLE_CARD_CACHE.pop(k, None)


def _today_iso() -> str:
    return datetime.datetime.now().astimezone().date().isoformat()


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def toc_rows_digest(text: str) -> str:
    """Bind generated summaries to their library while preserving appended owner notes."""
    return _sha256_text("\n".join(line for line in text.splitlines() if line.startswith("- [")))


def _slugify(text: str, max_len: int = 48, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", (text or "").strip().lower())
    cleaned = re.sub(r"[_-]+", "_", cleaned).strip("_-")
    if not cleaned:
        return fallback
    return cleaned[:max_len].strip("_-") or fallback


def _safe_project_slug(project: str) -> str:
    raw = (project or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or "\x00" in raw:
        raise ValueError(f"Invalid project slug: {project!r}")
    norm = normalize_project_slug(raw) or raw.lower()
    if not norm or "/" in norm or "\\" in norm or ".." in norm or norm in {".", ".."}:
        raise ValueError(f"Unsafe project slug: {project!r}")
    if not _SAFE_SEGMENT_RE.match(norm):
        norm = _slugify(norm, max_len=64, fallback="")
        if not norm or not _SAFE_SEGMENT_RE.match(norm):
            raise ValueError(f"Invalid project slug: {project!r}")
    return norm


def _migrate_project_slug(raw_project: str | None) -> str | None:
    """Convert a legacy SQLite project string into a safe directory slug without dropping scope."""
    raw = (raw_project or "").strip()
    if not raw or raw.lower() in {"global", "none", "null"}:
        return None
    try:
        return _safe_project_slug(raw)
    except ValueError:
        cleaned = re.sub(r"[^A-Za-z0-9\u4e00-\u9fff._-]+", "-", raw.lower()).strip("._-")
        cleaned = re.sub(r"-{2,}", "-", cleaned)[:64].strip("._-")
        if not cleaned:
            return None
        try:
            return _safe_project_slug(cleaned)
        except ValueError:
            return None


def _norm_project_key(project: str | None) -> str | None:
    """Consistent, non-dropping project filter key (never silently returns None for generic slugs)."""
    raw = (project or "").strip()
    if not raw:
        return None
    norm = normalize_project_slug(raw)
    if norm:
        return norm
    return raw.casefold()


_BACKTICK_RUN_RE = re.compile(r"`+")


def _find_unclosed_backtick_run(text: str) -> tuple[int, int] | None:
    """Return `(start_index, run_len)` of an unclosed Markdown code-span backtick run, else None."""
    open_idx = -1
    open_len = 0
    for m in _BACKTICK_RUN_RE.finditer(text):
        run_len = m.end() - m.start()
        if open_len == 0:
            open_idx = m.start()
            open_len = run_len
        elif run_len == open_len:
            open_idx = -1
            open_len = 0
    if open_len > 0:
        return open_idx, open_len
    return None


def _strip_unclosed_backtick(text: str) -> str:
    """Remove any unmatched backtick delimiter so Markdown inline code stays balanced."""
    cur = text
    for _ in range(4):
        unclosed = _find_unclosed_backtick_run(cur)
        if unclosed is None:
            return cur
        idx, run_len = unclosed
        cur = cur[:idx] + cur[idx + run_len :]
    return cur.replace("`", "")


def _one_line(text: str, max_len: int = 100) -> str:
    flat = re.sub(r"\s+", " ", (text or "").strip())
    flat = re.sub(r"^[#>*\-•\s]+", "", flat).strip()
    cap = max(1, int(max_len))
    if len(flat) <= cap:
        return _strip_unclosed_backtick(flat)
    cut = flat[: max(1, cap - 1)].rstrip()
    unclosed = _find_unclosed_backtick_run(cut)
    if unclosed is None:
        return cut + "…"
    open_idx, open_len = unclosed
    before = cut[:open_idx]
    inner = cut[open_idx + open_len :]
    max_inner_len = cap - open_idx - (2 * open_len) - 1
    if max_inner_len >= 1 and inner.strip():
        inner_trimmed = inner[:max_inner_len].rstrip("`").rstrip()
        if inner_trimmed:
            candidate = f"{before}{'`' * open_len}{inner_trimmed}{'`' * open_len}…"
            if len(candidate) <= cap and _find_unclosed_backtick_run(candidate) is None:
                return candidate
    before_clean = before.rstrip()
    if before_clean:
        candidate = before_clean + "…"
        if len(candidate) <= cap and _find_unclosed_backtick_run(candidate) is None:
            return candidate
    fallback = _strip_unclosed_backtick(cut)[: max(1, cap - 1)].rstrip()
    return _strip_unclosed_backtick(fallback) + "…"


def _strip_html_comments(text: str) -> str:
    """Remove HTML comments (including unclosed `<!--` and stray `-->`) in strict O(N) time."""
    if "<!--" not in text and "-->" not in text:
        return text
    parts: list[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        start = text.find("<!--", pos)
        if start == -1:
            parts.append(text[pos:])
            break
        if start > pos:
            parts.append(text[pos:start])
        # Emit a space separator so adjacent fragments like `<!<!--x-->--` can never re-form `<!--`.
        parts.append(" ")
        end = text.find("-->", start + 4)
        if end == -1:
            break
        pos = end + 3
    return "".join(parts).replace("<!--", "").replace("-->", "")


def _encode_toc_link_path(rel_path: str) -> str:
    """Percent-encode parentheses, brackets, angle brackets, `%`, and whitespace in TOC link URLs."""
    out: list[str] = []
    for ch in rel_path:
        if ch in {"%", "(", ")", "<", ">", "[", "]"} or ch.isspace():
            out.append(quote(ch, safe=""))
        else:
            out.append(ch)
    return "".join(out)


def _is_local_only_card(card: MarkdownCard) -> bool:
    """Return True when a card is restricted (`local_only` or any non-shareable privacy tier)."""
    return str(card.privacy_tier or "").strip().lower() not in {"shareable", "redacted"}


def _toc_safe_text(text: str, max_len: int) -> str:
    """Sanitize card title/summary for `MEMORY.md` so embedded links/comments/secrets/ev_IDs never break lint."""
    cleaned = _strip_html_comments(str(text or ""))
    cleaned = _RAW_EV_ID_RE.sub("", cleaned)
    cleaned, _ = redact_sensitive_text(cleaned)
    # Collapse fenced code markers (```+) into single inline backtick so a TOC line never opens a fence
    cleaned = re.sub(r"`{3,}", "`", cleaned)
    # Flatten Markdown links [label](target) -> label
    for _ in range(3):
        updated = _MD_LINK_RE.sub(r"\1", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = cleaned.replace("[", "(").replace("]", ")")
    cleaned = _strip_html_comments(cleaned)
    return _one_line(cleaned, max_len)


def _dedupe_norm(text: str) -> str:
    return re.sub(r"[^\w+#]+", " ", (text or "").casefold()).strip()[:180]


def _is_expired_date(expires_at: str | None, *, today: str | None = None) -> bool:
    exp = (expires_at or "").strip()
    if not exp or not _ISO_DATE_RE.match(exp[:10]):
        return False
    ref = today or _today_iso()
    return exp[:10] < ref


def _assert_no_secrets(*texts: str) -> None:
    for txt in texts:
        if not txt:
            continue
        hits = detect_outbound_sensitive(txt)
        if hits:
            kinds = ", ".join(
                sorted({str(h.get("kind") if isinstance(h, dict) else h) for h in hits})
            )
            raise ValueError(
                f"Blocked outbound sensitive/secret content ({kinds}) from shared Markdown memory."
            )


def _assert_no_raw_ev_ids(*texts: str) -> None:
    for txt in texts:
        if txt and _RAW_EV_ID_RE.search(txt):
            raise ValueError(
                "Raw L0 evidence IDs (ev_...) are forbidden inside shared Markdown files; "
                "pass them via `evidence_ids` so they stay in `.raw-memory-manifest.json`."
            )


def _assert_shareable_tier(privacy_tier: str | None) -> str:
    tier = (privacy_tier or "shareable").strip().lower()
    if tier == "local_only":
        raise ValueError("local_only content is forbidden inside shared memory/ directory")
    if tier not in {"shareable", "redacted"}:
        raise ValueError(f"Unsupported privacy_tier for Markdown memory: {privacy_tier!r}")
    return tier


class InvalidMarkdownCitations(ValueError):
    """A broken source binding must never be interpreted as a new uncited note."""


def _validated_citations(entry: Any) -> list[str]:
    if not isinstance(entry, dict):
        raise InvalidMarkdownCitations("Malformed Markdown card entry")
    if "evidence_ids" not in entry and any(key in entry for key in ("sha256", "file_native", "sqlite_mirror")):
        raise InvalidMarkdownCitations("Missing Markdown evidence binding")
    refs = entry.get("evidence_ids", [])
    if not isinstance(refs, list) or any(not isinstance(ref, str) or not ref.strip() for ref in refs):
        raise InvalidMarkdownCitations("Malformed Markdown evidence binding")
    return [ref.strip() for ref in refs]


def _evidence_digest(card_id: str, refs: list[str]) -> str:
    """Stable across edits and reference ordering. Never put raw IDs in Markdown."""
    payload = json.dumps(
        ["evidence-v1", card_id, sorted(set(refs))], ensure_ascii=True, separators=(",", ":"),
    )
    # A run of 11 decimal digits in a long hex string may resemble a phone
    # number. Group the digest instead of weakening the Markdown privacy scan.
    return hashlib.sha256(payload.encode("utf-8")).digest().hex("-", 4)


def manifest_evidence_matches(entry: dict[str, Any]) -> bool:
    """Check a cached receipt without another directory walk. Older ones need a full read."""
    try:
        refs = _validated_citations(entry)
    except InvalidMarkdownCitations:
        return False
    cid = entry.get("id")
    return ("evidence_ids" in entry and isinstance(cid, str) and bool(cid)
            and entry.get("evidence_digest") == _evidence_digest(cid, refs))


_GENERATED_FIELDS = frozenset({"id", "title", "kind", "scope", "status", "as_of", "updated_at", "summary", "author"})


def _damaged_generated_header(text: str) -> bool:
    """A broken first YAML block is not an independent note. Ignore examples in prose."""
    if not re.match(r"\A\ufeff?---[ \t]*\r?\nid:[ \t]", text):
        return False
    fields = set()
    for line in text.splitlines()[1:]:
        if not line.strip() or line.strip() == "---" or line.startswith(("```", "~~~")):
            break
        key, sep, _ = line.partition(":")
        if sep:
            fields.add(key)
    return fields >= _GENERATED_FIELDS or fields >= {"requires_evidence", "evidence_digest"}


def _binding_missing(meta: dict[str, Any], entry: dict[str, Any], refs: list[str]) -> bool:
    """A copied card must not inherit a different file's receipts at the same path."""
    if "evidence_digest" in entry and not manifest_evidence_matches(entry):
        return True
    if "requires_evidence" in meta or "evidence_digest" in meta:
        required = meta.get("requires_evidence")
        if type(required) is not bool or required != bool(refs):
            return True
        if required:
            if not isinstance(meta.get("id"), str) or meta.get("evidence_digest") != _evidence_digest(meta["id"], refs):
                return True
        elif "evidence_digest" in meta:
            return True
    elif meta.keys() >= _GENERATED_FIELDS:
        # Older generated cards, including owner notes, had identical headers
        # with or without citations. Only the matching original entry can tell.
        if "evidence_ids" not in entry:
            return True
    else:
        # Ordinary handwritten Markdown needs no manifest.
        return False
    return bool(entry) and entry.get("id") != meta.get("id")


def _parse_markdown_document(
    raw_text: str,
    *,
    rel_path: str,
    manifest_entry: dict[str, Any] | None = None,
) -> MarkdownCard:
    """Parse managed OR externally authored Markdown card without clobbering user files."""
    sha = _sha256_text(raw_text)
    meta: dict[str, Any] = {}
    body = raw_text
    has_fm = False

    m = _FRONTMATTER_RE.match(raw_text)
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
            if isinstance(loaded, dict):
                meta = loaded
                body = raw_text[m.end() :].lstrip("\r\n")
                has_fm = True
        except (yaml.YAMLError, RecursionError):
            meta = {}
            body = raw_text
            has_fm = False

    parts = Path(rel_path).parts
    top_dir = parts[0] if parts else ""
    stem = Path(rel_path).stem

    # Infer directory defaults for plain external Markdown files
    inferred_project: str | None = None
    if top_dir == "projects" and len(parts) >= 2:
        inferred_project = parts[1]
        inferred_kind = "project" if Path(rel_path).name.lower() == "readme.md" else "fact"
        inferred_scope = "project"
    elif top_dir == "decisions":
        inferred_kind = "decision"
        inferred_scope = "global"
    elif top_dir == "user" and stem.lower() == "profile":
        inferred_kind = "user_profile"
        inferred_scope = "global"
    else:
        inferred_kind = "fact"
        inferred_scope = "global"

    inferred_status = "archived" if top_dir == ARCHIVE_DIR else "active"

    # Extract title from frontmatter -> first H1 -> filename stem
    title_raw = meta.get("title")
    title = str(title_raw).strip() if title_raw is not None and str(title_raw).strip() else ""
    if not title:
        h1 = _H1_RE.search(body)
        if h1:
            title = h1.group(1).strip()
        elif inferred_project and inferred_kind == "project":
            title = inferred_project
        else:
            title = stem.replace("_", " ").replace("-", " ").strip() or rel_path

    # Summary from frontmatter -> first non-heading body line
    summary_raw = meta.get("summary")
    summary = str(summary_raw).strip() if summary_raw is not None and str(summary_raw).strip() else ""
    if not summary:
        for line in body.splitlines():
            s = line.strip()
            if not s or s.startswith("#") or s.startswith("---"):
                continue
            summary = _one_line(s, 100)
            break
    if not summary:
        summary = _one_line(title, 100)

    m_entry = manifest_entry if isinstance(manifest_entry, dict) else {}
    card_id = str(meta.get("id") or m_entry.get("id") or "").strip()
    if not card_id:
        card_id = f"ext_{_sha256_text(rel_path)[:12]}"

    kind = str(meta.get("kind") or m_entry.get("kind") or inferred_kind).strip().lower()
    if kind not in VALID_KINDS:
        kind = inferred_kind

    project_raw = meta.get("project") if "project" in meta else inferred_project
    if isinstance(project_raw, bool):
        project = None
    elif isinstance(project_raw, (str, int)) and str(project_raw).strip():
        project = str(project_raw).strip()
    else:
        project = None
    if project and project.lower() in {"global", "none", "null"}:
        project = None

    scope = str(meta.get("scope") or ("project" if project else inferred_scope)).strip().lower()
    if scope not in {"global", "project"}:
        scope = "project" if project else "global"

    status = str(meta.get("status") or inferred_status).strip().lower()
    if status not in VALID_STATUSES:
        status = inferred_status
    if top_dir == ARCHIVE_DIR and status == "active":
        status = "archived"

    as_of_raw = meta.get("as_of")
    as_of = str(as_of_raw).strip()[:10] if as_of_raw is not None and not isinstance(as_of_raw, bool) else ""
    updated_raw = meta.get("updated_at") if "updated_at" in meta else m_entry.get("updated_at")
    updated_at = str(updated_raw).strip() if updated_raw is not None and not isinstance(updated_raw, bool) else ""
    supersedes_raw = meta.get("supersedes") if "supersedes" in meta else m_entry.get("supersedes")
    supersedes = str(supersedes_raw).strip() if isinstance(supersedes_raw, str) and supersedes_raw.strip() else None
    superseded_by_raw = meta.get("superseded_by") if "superseded_by" in meta else m_entry.get("superseded_by")
    superseded_by = (
        str(superseded_by_raw).strip()
        if isinstance(superseded_by_raw, str) and superseded_by_raw.strip()
        else None
    )
    expires_raw = meta.get("expires_at")
    expires_at = (
        str(expires_raw).strip()[:10]
        if isinstance(expires_raw, (str, datetime.date)) and not isinstance(expires_raw, bool) and str(expires_raw).strip()
        else None
    )
    tags_raw = meta.get("tags")
    tags = (
        [
            str(t).strip()
            for t in tags_raw
            if t is not None and not isinstance(t, bool) and str(t).strip()
        ][:12]
        if isinstance(tags_raw, list)
        else []
    )
    author_raw = meta.get("author")
    author = (
        str(author_raw).strip()
        if author_raw is not None and not isinstance(author_raw, bool) and str(author_raw).strip()
        else ("owner" if has_fm else "external")
    )
    evidence_ids = _validated_citations(m_entry)
    # Either declaration can restrict access. Missing fields on legacy/plain
    # Markdown remain shareable, while unknown explicit tiers fail closed.
    tiers = {
        str(source["privacy_tier"]).strip().lower()
        for source in (meta, m_entry) if "privacy_tier" in source
    }
    # New cards are self-contained down to the millisecond. Older imports
    # retained the exact timestamp in their migration receipt.
    start = meta.get("valid_at_ms", m_entry.get("sqlite_valid_at_ms"))
    end = meta.get("expires_at_ms", m_entry.get("sqlite_expires_at_ms"))
    malformed_time = any(value is not None and type(value) is not int for value in (start, end))
    if tiers - {"shareable", "redacted"} or malformed_time:
        privacy_tier = "local_only"
    else:
        privacy_tier = "redacted" if "redacted" in tiers else "shareable"
    preload_raw = m_entry.get("preload_in_toc")
    preload_in_toc = True if preload_raw is None else bool(preload_raw)
    if "lookup_only" in {t.casefold() for t in tags}:
        preload_in_toc = False

    return MarkdownCard(
        id=card_id,
        rel_path=rel_path,
        title=title,
        body=body.strip(),
        kind=kind,
        scope=scope,
        project=project,
        status=status,
        as_of=as_of,
        updated_at=updated_at,
        supersedes=supersedes,
        superseded_by=superseded_by,
        expires_at=expires_at,
        summary=summary,
        tags=tags,
        author=author,
        evidence_ids=evidence_ids,
        binding_missing=(
            _binding_missing(meta, m_entry, evidence_ids)
            or (not has_fm and _damaged_generated_header(raw_text))
        ),
        privacy_tier=privacy_tier,
        preload_in_toc=preload_in_toc,
        sha256=sha,
        has_frontmatter=has_fm,
        valid_at_ms=start if not malformed_time else None,
        expires_at_ms=end if not malformed_time else None,
    )


def _render_card_markdown(card: MarkdownCard) -> str:
    """Serialize a MarkdownCard into clean YAML frontmatter + Markdown body (zero ev_... IDs)."""
    fm: dict[str, Any] = {
        "id": card.id,
        "title": card.title,
        "kind": card.kind,
        "scope": card.scope,
    }
    if card.project:
        fm["project"] = card.project
    fm["status"] = card.status
    if card.as_of:
        fm["as_of"] = card.as_of
    if card.updated_at:
        fm["updated_at"] = card.updated_at
    if card.supersedes:
        fm["supersedes"] = card.supersedes
    if card.superseded_by:
        fm["superseded_by"] = card.superseded_by
    if card.expires_at:
        fm["expires_at"] = card.expires_at
    if card.valid_at_ms is not None:
        fm["valid_at_ms"] = card.valid_at_ms
    if card.expires_at_ms is not None:
        fm["expires_at_ms"] = card.expires_at_ms
    if card.summary:
        fm["summary"] = _one_line(card.summary, 110)
    if card.tags:
        fm["tags"] = list(dict.fromkeys(card.tags))
    if card.author:
        fm["author"] = card.author
    # Make the dependency portable without embedding raw IDs or evidence.
    fm["requires_evidence"] = bool(card.evidence_ids) or card.binding_missing
    if card.evidence_ids:
        fm["evidence_digest"] = _evidence_digest(card.id, card.evidence_ids)

    dumped = yaml.safe_dump(
        fm,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1000,
    ).strip()
    body_clean = (card.body or "").strip()
    return f"---\n{dumped}\n---\n\n{body_clean}\n"


def _owner_edit_shape(before: MarkdownCard, after: MarkdownCard) -> str:
    """A bounded description of a Workbench edit, never the diff or its text."""
    old, new = before.body.strip(), after.body.strip()
    if old == new:
        return "retitled" if before.title != after.title else ""
    bullet = r"(?m)^\s*(?:[-*+]|\d+[.)])\s+\S"
    was_list, is_list = (len(re.findall(bullet, text)) >= 2 for text in (old, new))
    if was_list != is_list:
        return "list" if is_list else "prose"
    if len(old) - len(new) >= 24 and len(new) * 3 <= len(old) * 2:
        return "shortened"
    return "revised"


def _manifest_entry_for_card(card: MarkdownCard) -> dict[str, Any]:
    return {
        "id": card.id,
        "kind": card.kind,
        "status": card.status,
        "sha256": card.sha256,
        "evidence_ids": list(dict.fromkeys(card.evidence_ids)),
        "evidence_digest": _evidence_digest(card.id, card.evidence_ids),
        "privacy_tier": card.privacy_tier,
        "preload_in_toc": bool(card.preload_in_toc),
        "supersedes": card.supersedes,
        "superseded_by": card.superseded_by,
        "updated_at": card.updated_at,
    }


class WithdrawalDeferred(ValueError):
    """Keep the cleanup ticket until the original files have returned."""


class MarkdownMemoryStore:
    """Zero-SQLite File-First Markdown Memory Store implementing `plan-d-shallow`."""

    # Only the unpublished, initially empty migration stage uses this insert-only index.
    # Live libraries always read the current files, including external owner edits.
    _migration_batch: tuple[dict[str, Any], set[str]] | None = None

    def __init__(self, root_dir: Path | str, *, _withdrawal_worker: bool = False) -> None:
        raw = Path(root_dir).expanduser()
        if raw.is_symlink():
            raise ValueError(f"Symlinked memory directory is forbidden: {raw}")
        self.root = raw.resolve()
        self._withdrawal_worker = _withdrawal_worker

    @property
    def manifest_path(self) -> Path:
        return self.root / MANIFEST_FILENAME

    @property
    def toc_path(self) -> Path:
        return self.root / "MEMORY.md"

    @property
    def lock_path(self) -> Path:
        return self.root / LOCK_FILENAME

    def _offline(self) -> bool:
        return self.root.name == "memory" and (
            markdown_memory_unavailable(self.root.parent)
            or (not self._withdrawal_worker and markdown_withdrawal_pending(self.root.parent))
        )

    def _ensure_layout(self) -> None:
        if self._offline():
            raise ValueError("Restore the original Markdown memory directory and its manifest first")
        if self.root.is_symlink():
            raise ValueError(f"Symlinked memory directory is forbidden: {self.root}")
        if self.root.exists() and not self.root.is_dir():
            raise ValueError(f"Memory root exists and is not a directory: {self.root}")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        for sub in (*ACTIVE_DIRS, ARCHIVE_DIR):
            d = self.root / sub
            if d.is_symlink():
                raise ValueError(f"Symlinked memory subdirectory is forbidden: {d}")
            d.mkdir(parents=True, exist_ok=True, mode=0o700)

    @contextlib.contextmanager
    def _writer_lock(self):
        self._ensure_layout()
        if self.lock_path.is_symlink():
            raise ValueError(f"Symlinked memory lock file is forbidden: {self.lock_path}")
        with exclusive_file_lock(self.lock_path):
            if self._offline():
                raise ValueError("Markdown memory went offline while waiting for the writer lock")
            try:
                yield
            finally:
                self._invalidate_scan_cache()

    def _invalidate_scan_cache(self) -> None:
        """Invalidate cached directory scans and single-card reads for this store."""
        _invalidate_root_scan_cache(self.root)

    def _manifest_stat_sig(self) -> Any:
        try:
            mst = os.lstat(self.manifest_path)
        except FileNotFoundError:
            return None
        except OSError:
            return _UNSAFE_MANIFEST
        if not stat.S_ISREG(mst.st_mode) or mst.st_size > MAX_MANIFEST_BYTES:
            return _UNSAFE_MANIFEST
        return (mst.st_mtime_ns, mst.st_ctime_ns, mst.st_size, mst.st_ino)

    def _scan_dir_stats(
        self,
        *,
        include_archived: bool = False,
    ) -> tuple[_DirScanSignature, list[tuple[str, Path, _FileStatSig]]] | None:
        """Collect stat-only `(manifest_sig, file_sigs)` and card paths without reading file bytes."""
        try:
            root_st = os.lstat(self.root)
        except OSError:
            return None
        if not stat.S_ISDIR(root_st.st_mode):
            return None

        manifest_sig = self._manifest_stat_sig()
        if manifest_sig is _UNSAFE_MANIFEST:
            return None

        subdirs = (*ACTIVE_DIRS, ARCHIVE_DIR) if include_archived else ACTIVE_DIRS
        collected: list[tuple[str, Path, _FileStatSig]] = []

        def _walk_sub(dir_path: Path, rel_prefix: str, bucket: list[tuple[str, Path, _FileStatSig]]) -> None:
            try:
                with os.scandir(dir_path) as it:
                    entries = list(it)
            except OSError:
                return
            for entry in entries:
                name = entry.name
                if name.startswith("."):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                mode = st.st_mode
                if stat.S_ISLNK(mode):
                    continue
                rel_posix = f"{rel_prefix}/{name}"
                if stat.S_ISDIR(mode):
                    _walk_sub(dir_path / name, rel_posix, bucket)
                elif stat.S_ISREG(mode) and name.endswith(".md"):
                    bucket.append(
                        (
                            rel_posix,
                            dir_path / name,
                            (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino),
                        )
                    )

        for sub in subdirs:
            base = self.root / sub
            try:
                base_st = os.lstat(base)
            except OSError:
                continue
            if not stat.S_ISDIR(base_st.st_mode):
                continue
            bucket: list[tuple[str, Path, _FileStatSig]] = []
            _walk_sub(base, sub, bucket)
            bucket.sort(key=lambda item: item[0])
            collected.extend(bucket)

        file_sigs = tuple(
            (rel, f_sig[0], f_sig[1], f_sig[2], f_sig[3]) for rel, _, f_sig in collected
        )
        return (manifest_sig, file_sigs), collected

    def _dir_scan_signature(self, *, include_archived: bool = False) -> _DirScanSignature | None:
        """Compute stat-only directory + manifest signature without reading card bytes."""
        scanned = self._scan_dir_stats(include_archived=include_archived)
        return scanned[0] if scanned is not None else None

    def _resolve_safe_rel(self, rel_path: str) -> tuple[str, Path]:
        if not rel_path or "\x00" in rel_path or rel_path.startswith(("/", "\\")):
            raise ValueError(f"Unsafe relative memory path: {rel_path!r}")
        p = Path(rel_path)
        if p.is_absolute() or ".." in p.parts:
            raise ValueError(f"Path traversal forbidden: {rel_path!r}")
        if len(p.parts) < 2 or p.parts[0] not in ALLOWED_TOP_DIRS:
            raise ValueError(
                f"Card path must live under one of {sorted(ALLOWED_TOP_DIRS)}: {rel_path!r}"
            )
        if any(part.startswith(".") for part in p.parts):
            raise ValueError(f"Hidden path segment forbidden inside memory/: {rel_path!r}")
        norm_rel = p.as_posix()
        if not norm_rel.endswith(".md"):
            raise ValueError(f"Memory card path must end with .md: {rel_path!r}")
        target = self.root / p
        cur = self.root
        for part in p.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Symlink component forbidden inside memory/: {norm_rel}")
        resolved = target.resolve(strict=False)
        if not resolved.is_relative_to(self.root):
            raise ValueError(f"Resolved path escapes memory root: {rel_path!r}")
        return norm_rel, target

    def load_manifest(self) -> dict[str, Any]:
        """Load `.raw-memory-manifest.json` fail-closed (never silently reset corrupt JSON)."""
        if self.manifest_path.is_symlink():
            raise ValueError("Symlinked memory manifest is forbidden")
        try:
            if self._offline():
                raise FileNotFoundError
            raw_text = read_regular_text_bounded(
                self.manifest_path,
                root=self.root,
                max_bytes=MAX_MANIFEST_BYTES,
                errors="strict",
            )
        except FileNotFoundError:
            return {
                "schema_version": MANIFEST_SCHEMA_VERSION,
                "layout": LAYOUT_VERSION,
                "updated_at": _now_iso(),
                "entries": {},
            }
        except MarkdownFileReadError as exc:
            if exc.reason == "symlink":
                raise ValueError("Symlinked memory manifest is forbidden") from exc
            raise ValueError(f"Unreadable memory manifest: {exc}") from exc
        except UnicodeDecodeError as exc:
            backup_corrupt_file(self.manifest_path)
            raise ValueError(
                f"Corrupt memory manifest backed up beside {self.manifest_path}; inspect before mutating."
            ) from exc

        try:
            data = json.loads(raw_text)
        except (ValueError, RecursionError) as exc:
            backup_corrupt_file(self.manifest_path)
            raise ValueError(
                f"Corrupt memory manifest backed up beside {self.manifest_path}; inspect before mutating."
            ) from exc
        if not isinstance(data, dict):
            backup_corrupt_file(self.manifest_path)
            raise ValueError(
                f"Corrupt memory manifest backed up beside {self.manifest_path}; inspect before mutating."
            )
        entries = data.get("entries")
        if not isinstance(entries, dict):
            raise ValueError("Malformed memory manifest: 'entries' must be an object")
        for entry in entries.values():
            _validated_citations(entry)
        out: dict[str, Any] = {
            "schema_version": int(data.get("schema_version") or MANIFEST_SCHEMA_VERSION),
            "layout": str(data.get("layout") or LAYOUT_VERSION),
            "updated_at": str(data.get("updated_at") or ""),
            "entries": dict(entries),
        }
        if isinstance(data.get("toc_rows_sha256"), str):
            out["toc_rows_sha256"] = data["toc_rows_sha256"]
        raw_deleted = data.get("deleted_ids")
        dismissed = data.get("dismissed_source_hashes")
        if dismissed is not None:
            if not isinstance(dismissed, list) or not all(
                isinstance(item, str) and re.fullmatch("[0-9a-f]{64}", item) for item in dismissed
            ):
                raise ValueError("Invalid dismissed Markdown source receipts")
            out["dismissed_source_hashes"] = list(dict.fromkeys(dismissed))
        if "reviewed_note_hashes" in data:
            reviewed = data["reviewed_note_hashes"]
            if not isinstance(reviewed, list) or not all(
                isinstance(item, str) and re.fullmatch("[0-9a-f]{64}", item) for item in reviewed
            ):
                raise ValueError("Invalid owner note review receipts")
            out["reviewed_note_hashes"] = list(dict.fromkeys(reviewed))
        if isinstance(raw_deleted, list):
            cleaned_del = [str(x).strip() for x in raw_deleted if isinstance(x, str) and str(x).strip()]
            if cleaned_del:
                out["deleted_ids"] = list(dict.fromkeys(cleaned_del))[-5000:]
        raw_mig_ts = data.get("migrated_at_ms")
        if isinstance(raw_mig_ts, (int, float)) and not isinstance(raw_mig_ts, bool) and int(raw_mig_ts) > 0:
            out["migrated_at_ms"] = int(raw_mig_ts)
        raw_mig_dedup = data.get("migrated_deduped_ids")
        if isinstance(raw_mig_dedup, list):
            cleaned_dedup = [str(x).strip() for x in raw_mig_dedup if isinstance(x, str) and str(x).strip()]
            if cleaned_dedup:
                out["migrated_deduped_ids"] = list(dict.fromkeys(cleaned_dedup))[-5000:]
        return out

    def _save_manifest(self, manifest: dict[str, Any]) -> None:
        if self._offline():
            raise ValueError("Markdown memory is offline")
        if self.manifest_path.is_symlink():
            raise ValueError("Symlinked memory manifest is forbidden")
        manifest["schema_version"] = MANIFEST_SCHEMA_VERSION
        manifest["layout"] = LAYOUT_VERSION
        manifest["updated_at"] = _now_iso()
        atomic_write_json(self.manifest_path, manifest, mode=0o600)
        self._invalidate_scan_cache()

    def _iter_card_files(self, *, include_archived: bool = False) -> list[tuple[str, Path]]:
        if self._offline() or not self.root.is_dir():
            return []
        subdirs = (*ACTIVE_DIRS, ARCHIVE_DIR) if include_archived else ACTIVE_DIRS
        found: list[tuple[str, Path]] = []
        for sub in subdirs:
            base = self.root / sub
            if not base.is_dir() or base.is_symlink():
                continue
            for path in sorted(base.rglob("*.md")):
                if path.is_symlink() or not path.is_file():
                    continue
                rel_parts = path.relative_to(self.root).parts
                if any(part.startswith(".") for part in rel_parts):
                    continue
                # Reject any file under an intermediate symlinked directory
                cur = self.root
                has_sym = False
                for part in rel_parts:
                    cur = cur / part
                    if cur.is_symlink():
                        has_sym = True
                        break
                if has_sym:
                    continue
                found.append((Path(*rel_parts).as_posix(), path))
        return found

    def read_current_cards(self, *, include_archived: bool = False) -> list[MarkdownCard]:
        """Reuse a verified scan during recall, including across relation and profile requests."""
        scope = _READ_CARDS.get()
        if scope is None or "_iter_card_files" in self.__dict__:
            return self._scan_all_cards(include_archived=include_archived)
        if self._offline():
            return []
        key = (str(self.root), include_archived)
        previous = scope.get(key)
        if previous is not None and previous.signature == self._dir_scan_signature(include_archived=include_archived):
            return [_clone_card(c) for c in previous.cards]
        cards = self._scan_all_cards(include_archived=include_archived)
        with _SCAN_CACHE_LOCK:
            entry = _SCAN_CACHE.get(key)
            if entry is not None:
                scope[key] = entry
        return cards

    def _scan_all_cards(
        self,
        *,
        include_archived: bool = False,
        manifest: dict[str, Any] | None = None,
    ) -> list[MarkdownCard]:
        if self._offline():
            return []
        can_use_cache = manifest is None and "_iter_card_files" not in self.__dict__
        if can_use_cache:
            scanned = self._scan_dir_stats(include_archived=include_archived)
            if scanned is not None:
                sig, file_entries = scanned
                cache_key = (str(self.root), bool(include_archived))
                with _SCAN_CACHE_LOCK:
                    cached = _SCAN_CACHE.get(cache_key)
                    if cached is not None and cached.signature == sig:
                        _SCAN_CACHE.move_to_end(cache_key)
                        return [_clone_card(c) for c in cached.cards]

                man = self.load_manifest()
                entries = man.get("entries") or {}
                f_sig_by_rel = {rel: f_sig for rel, _, f_sig in file_entries}
                cards: list[MarkdownCard] = []
                by_rel: dict[str, tuple[_FileStatSig, MarkdownCard]] = {}
                for rel, path in self._iter_card_files(include_archived=include_archived):
                    try:
                        raw_text = read_regular_text_bounded(
                            path,
                            root=self.root,
                            max_bytes=MAX_MARKDOWN_CARD_BYTES,
                        )
                    except (MarkdownFileReadError, OSError):
                        continue
                    card = _parse_markdown_document(
                        raw_text,
                        rel_path=rel,
                        manifest_entry=entries.get(rel),
                    )
                    cards.append(card)
                    f_sig = f_sig_by_rel.get(rel)
                    if f_sig is not None:
                        by_rel[rel] = (f_sig, card)

                cache_entry = _ScanCacheEntry(
                    signature=sig,
                    cards=tuple(cards),
                    by_rel=by_rel,
                )
                with _SCAN_CACHE_LOCK:
                    _SCAN_CACHE[cache_key] = cache_entry
                    _SCAN_CACHE.move_to_end(cache_key)
                    while len(_SCAN_CACHE) > _SCAN_CACHE_MAX_ENTRIES:
                        _SCAN_CACHE.popitem(last=False)
                return [_clone_card(c) for c in cards]

        man = manifest if manifest is not None else self.load_manifest()
        entries = man.get("entries") or {}
        cards_uncached: list[MarkdownCard] = []
        for rel, path in self._iter_card_files(include_archived=include_archived):
            try:
                raw_text = read_regular_text_bounded(
                    path,
                    root=self.root,
                    max_bytes=MAX_MARKDOWN_CARD_BYTES,
                )
            except (MarkdownFileReadError, OSError):
                continue
            cards_uncached.append(
                _parse_markdown_document(
                    raw_text,
                    rel_path=rel,
                    manifest_entry=entries.get(rel),
                )
            )
        return cards_uncached

    def get_card(self, card_id_or_path: str) -> MarkdownCard | None:
        if self._offline():
            return None
        key = (card_id_or_path or "").strip()
        if not key:
            return None
        if "/" in key or "\\" in key or ".." in key or key.endswith(".md"):
            rel, target = self._resolve_safe_rel(key)
            try:
                root_ok = stat.S_ISDIR(os.lstat(self.root).st_mode)
            except OSError:
                root_ok = False
            manifest_sig = self._manifest_stat_sig() if root_ok else _UNSAFE_MANIFEST
            file_sig: _FileStatSig | None = None
            if manifest_sig is not _UNSAFE_MANIFEST:
                root_key = str(self.root)
                try:
                    st = os.lstat(target)
                except FileNotFoundError:
                    with _SCAN_CACHE_LOCK:
                        for arch_flag in (False, True):
                            scan_entry = _SCAN_CACHE.get((root_key, arch_flag))
                            if scan_entry is not None and scan_entry.signature[0] == manifest_sig:
                                return None
                    st = None
                except OSError:
                    st = None
                if st is not None and stat.S_ISREG(st.st_mode) and st.st_size <= MAX_MARKDOWN_CARD_BYTES:
                    file_sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
                    with _SCAN_CACHE_LOCK:
                        for arch_flag in (False, True):
                            scan_entry = _SCAN_CACHE.get((root_key, arch_flag))
                            if scan_entry is not None and scan_entry.signature[0] == manifest_sig:
                                hit = scan_entry.by_rel.get(rel)
                                if hit is not None and hit[0] == file_sig:
                                    return _clone_card(hit[1])
                        single_key = (root_key, rel)
                        single_entry = _SINGLE_CARD_CACHE.get(single_key)
                        if (
                            single_entry is not None
                            and single_entry.manifest_sig == manifest_sig
                            and single_entry.file_sig == file_sig
                        ):
                            _SINGLE_CARD_CACHE.move_to_end(single_key)
                            return _clone_card(single_entry.card)

            man = self.load_manifest()
            try:
                raw_text = read_regular_text_bounded(
                    target,
                    root=self.root,
                    max_bytes=MAX_MARKDOWN_CARD_BYTES,
                )
            except FileNotFoundError:
                return None
            card = _parse_markdown_document(
                raw_text,
                rel_path=rel,
                manifest_entry=(man.get("entries") or {}).get(rel),
            )
            if manifest_sig is not _UNSAFE_MANIFEST and file_sig is not None:
                single_key = (str(self.root), rel)
                with _SCAN_CACHE_LOCK:
                    _SINGLE_CARD_CACHE[single_key] = _SingleCardCacheEntry(
                        manifest_sig=manifest_sig,
                        file_sig=file_sig,
                        card=card,
                    )
                    _SINGLE_CARD_CACHE.move_to_end(single_key)
                    while len(_SINGLE_CARD_CACHE) > _SINGLE_CARD_CACHE_MAX_ENTRIES:
                        _SINGLE_CARD_CACHE.popitem(last=False)
            return _clone_card(card)
        for card in self._scan_all_cards(include_archived=True):
            if card.id == key:
                return card
        return None

    def list_cards(
        self,
        *,
        kind: str | None = None,
        project: str | None = None,
        status: str | None = "__default__",
        include_archived: bool = False,
        include_expired: bool = False,
        allow_local_only: bool = False,
        include_unbound: bool = False,
        include_scheduled: bool = False,
    ) -> list[MarkdownCard]:
        effective_status: str | None = (
            (None if include_archived else "active") if status == "__default__" else status
        )
        want_archive = include_archived or (
            effective_status is not None and effective_status in INACTIVE_STATUSES
        )
        cards = self.read_current_cards(include_archived=want_archive)
        today = _today_iso()
        proj_filter = _norm_project_key(project)
        out: list[MarkdownCard] = []
        for card in cards:
            if not want_archive and card.rel_path.startswith(f"{ARCHIVE_DIR}/"):
                continue
            if effective_status is not None and card.status != effective_status:
                continue
            # An explicit status is a lifecycle inventory (including scheduled
            # active rows). Default listing, search and prompt injection are as of now.
            if not card.available(
                today=today, include_expired=include_expired, allow_local_only=allow_local_only,
                include_scheduled=include_scheduled or status == "active", include_unbound=include_unbound,
            ):
                continue
            if kind is not None and card.kind != kind.strip().lower():
                continue
            if proj_filter is not None and _norm_project_key(card.project) != proj_filter:
                continue
            if not include_expired:
                card = card.current_focus()
                if card is None:
                    continue
            out.append(card)
        out.sort(key=lambda c: (c.rel_path, c.id))
        return out

    def search(
        self,
        query: str,
        *,
        project: str | None = None,
        kind: str | None = None,
        limit: int = 10,
        include_archived: bool = False,
        cross_language: bool = False,
        allow_local_only: bool = False,
        _candidates: list[MarkdownCard] | None = None,
    ) -> list[MarkdownSearchHit]:
        """Stopword-aware EN/CJK salience-ranked search across pure Markdown cards."""
        q_raw = (query or "").strip()
        if not q_raw:
            return []
        units = extract_salient_query_units(q_raw, project=project)
        q_norm = normalize_text(q_raw).strip()
        # A project slug, tag or a single translated generic word is never
        # enough. Keep this opt-in for recall, away from write-time deduplication.
        is_zh = any(unit[0] == "zh" for unit in units)
        concepts = (
            bilingual_concept_ids(q_raw, language="zh" if is_zh else "en")
            if cross_language else set()
        )

        # A targeted MCP recall has already listed active cards for this root.
        # Reuse the parse only if the directory AND manifest still match, then
        # apply current validity, privacy and focus again under the caller's scope.
        if self._offline():
            return []
        if _candidates is None and not include_archived and "_iter_card_files" not in self.__dict__:
            with _SCAN_CACHE_LOCK:
                cached = _SCAN_CACHE.get((str(self.root), False))
            if cached is not None and cached.signature == self._dir_scan_signature():
                _candidates = [
                    active for card in cached.cards
                    if (active := _clone_card(card).current_focus()) is not None
                ]
        if _candidates is None:
            candidates = self.list_cards(
                kind=kind,
                project=project,
                include_archived=include_archived,
                include_expired=False,
                allow_local_only=allow_local_only,
            )
        else:
            today = _today_iso()
            proj_filter = _norm_project_key(project)
            kind_filter = kind.strip().lower() if kind is not None else None
            candidates = [
                card
                for card in _candidates
                if card.available(today=today, allow_local_only=allow_local_only)
                and (include_archived or (not card.rel_path.startswith(f"{ARCHIVE_DIR}/") and card.status == "active"))
                and (kind_filter is None or card.kind == kind_filter)
                and (proj_filter is None or _norm_project_key(card.project) == proj_filter)
            ]
        hits: list[MarkdownSearchHit] = []
        for card in candidates:
            if not include_archived and card.status != "active":
                continue

            t_m, _, t_cov, t_exact = score_query_salience(units, title=card.title)
            s_m, _, s_cov, s_exact = score_query_salience(units, body=card.summary)
            meta_txt = f"{card.project or ''} {' '.join(card.tags)}"
            m_m, _, _, m_exact = score_query_salience(units, body=meta_txt)
            b_m, _, b_cov, b_exact = score_query_salience(units, body=card.body)
            _, _, all_cov, all_exact = score_query_salience(
                units, title=card.title, body=f"{card.summary}\n{meta_txt}\n{card.body}"
            )

            score = (
                (t_m * 4.0)
                + (s_m * 2.5)
                + (m_m * 2.0)
                + (b_m * 1.0)
                + (all_cov * 3.0)
                + (t_cov * 2.0)
                + (s_cov * 1.0)
                + (b_cov * 0.5)
            )
            if q_norm:
                if q_norm in normalize_text(card.title):
                    score += 6.0
                elif q_norm in normalize_text(card.summary):
                    score += 3.0
                elif q_norm in normalize_text(card.body):
                    score += 1.5

            translated = (
                len(concepts) >= 2
                and card.kind not in {"user_profile", "project"}
                and concepts <= bilingual_concept_ids(
                    f"{card.title}\n{card.body}", language="en" if is_zh else "zh"
                )
            )
            if translated:
                # Backfill at the weight of a single body hit. Literal matches
                # retain their original ranking and salience checks.
                score = max(score, 1.0)
            if score <= 0.0:
                continue

            doc_all = normalize_text(f"{card.title}\n{card.summary}\n{meta_txt}\n{card.body}")
            matched_terms = [
                val
                for _, val, aux in units
                if val in doc_all or (isinstance(aux, str) and aux in doc_all)
            ]
            exact_total = max(all_exact, t_exact, s_exact, m_exact, b_exact)
            hits.append(
                MarkdownSearchHit(
                    card=card,
                    score=round(score + (0.25 * exact_total), 4),
                    matched_terms=list(dict.fromkeys(matched_terms)),
                    cross_language_match=translated,
                )
            )

        hits.sort(key=lambda h: (-h.score, -len(h.matched_terms), h.card.rel_path))
        return hits[: max(1, int(limit))]

    def _allocate_rel_path(
        self,
        *,
        kind: str,
        scope: str,
        project: str | None,
        title: str,
        explicit_rel_path: str | None = None,
        existing_id: str | None = None,
    ) -> str:
        if explicit_rel_path:
            rel, _ = self._resolve_safe_rel(explicit_rel_path)
            return rel
        if kind == "user_profile":
            return "user/profile.md"
        if project:
            pslug = _safe_project_slug(project)
            if kind == "project":
                return f"projects/{pslug}/README.md"
            slug = _slugify(title, max_len=48, fallback="note")
            base = f"projects/{pslug}/{slug}.md"
        elif kind == "decision":
            slug = _slugify(title, max_len=48, fallback="decision")
            base = f"decisions/{slug}.md"
        else:
            slug = _slugify(title, max_len=48, fallback="note")
            base = f"user/{slug}.md"

        norm_base, target = self._resolve_safe_rel(base)
        try:
            existing_raw = read_regular_text_bounded(
                target,
                root=self.root,
                max_bytes=MAX_MARKDOWN_CARD_BYTES,
            )
        except FileNotFoundError:
            return norm_base
        except MarkdownFileReadError as exc:
            if exc.reason == "symlink":
                raise
            existing_raw = None
        if existing_raw is not None:
            existing = _parse_markdown_document(existing_raw, rel_path=norm_base)
            if existing_id and existing.id == existing_id:
                return norm_base
        stem = Path(norm_base).stem
        parent = Path(norm_base).parent.as_posix()
        for n in range(2, 1000):
            cand = f"{parent}/{stem}_{n}.md"
            cand_norm, cand_target = self._resolve_safe_rel(cand)
            if not cand_target.exists() and not cand_target.is_symlink():
                return cand_norm
        raise RuntimeError(f"Unable to allocate unique filename under {parent}")

    def _archive_rel_path(self, old_card: MarkdownCard) -> str:
        prefix = (old_card.as_of or _today_iso())[:7]
        if not re.match(r"^\d{4}-\d{2}$", prefix):
            prefix = _today_iso()[:7]
        stem = _slugify(old_card.title or Path(old_card.rel_path).stem, max_len=48, fallback="card")
        base = f"{ARCHIVE_DIR}/{prefix}_{stem}.md"
        norm_base, base_target = self._resolve_safe_rel(base)
        if not base_target.exists() and not base_target.is_symlink():
            return norm_base
        for n in range(2, 1000):
            cand = f"{ARCHIVE_DIR}/{prefix}_{stem}_{n}.md"
            norm_cand, cand_target = self._resolve_safe_rel(cand)
            if not cand_target.exists() and not cand_target.is_symlink():
                return norm_cand
        raise RuntimeError("Unable to allocate unique archive filename")

    def _move_to_archive_locked(
        self,
        manifest: dict[str, Any],
        old_card: MarkdownCard,
        *,
        new_status: str,
        superseded_by: str | None = None,
        reason: str | None = None,
        scrub_body: bool = False,
    ) -> MarkdownCard:
        if new_status not in INACTIVE_STATUSES:
            raise ValueError(f"Invalid archive status: {new_status!r}")
        if old_card.binding_missing:
            if scrub_body:
                raise WithdrawalDeferred("Restore the matching Markdown manifest to complete withdrawal")
            raise MarkdownConflictError("Restore the original Markdown manifest before archiving this card")
        now_s = _now_iso()
        prev_entry = manifest.get("entries", {}).get(old_card.rel_path)
        prev_entry_dict = prev_entry if isinstance(prev_entry, dict) else {}
        sanitized_reason = _sanitize_migrated_text(reason or "") if reason else ""

        def _safe_meta_opt(val: str | None) -> str | None:
            if not val:
                return None
            if detect_outbound_sensitive(val) or _RAW_EV_ID_RE.search(val):
                return None
            return val

        def _build_candidate(do_scrub: bool) -> tuple[str, Path, MarkdownCard, str]:
            if do_scrub:
                stem_tag = "retracted" if new_status == "retracted" else new_status
                if (
                    old_card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                    and f"{stem_tag}_{old_card.id}".lower() in Path(old_card.rel_path).stem.lower()
                ):
                    cand_rel = old_card.rel_path
                else:
                    stub = MarkdownCard(
                        id=old_card.id,
                        rel_path=old_card.rel_path,
                        title=f"{stem_tag}_{old_card.id}",
                        body="",
                        as_of=old_card.as_of,
                    )
                    cand_rel = self._archive_rel_path(stub)
            elif old_card.rel_path.startswith(f"{ARCHIVE_DIR}/"):
                cand_rel = old_card.rel_path
            else:
                cand_rel = self._archive_rel_path(old_card)
            cand_rel, cand_target = self._resolve_safe_rel(cand_rel)
            if do_scrub:
                if scrub_body or new_status == "retracted":
                    clean_reason = sanitized_reason or "Source L0 evidence withdrawn or restricted"
                    body = f"> Retracted ({_today_iso()}): Derived content removed ({clean_reason})."
                    summary = f"Retracted ({clean_reason})"
                    title = f"Retracted card ({old_card.id})"
                else:
                    clean_reason = sanitized_reason or "Sensitive content scrubbed during archival"
                    label = new_status.capitalize()
                    body = f"> {label} ({_today_iso()}): Derived content scrubbed during archival ({clean_reason})."
                    summary = f"{label} ({clean_reason})"
                    title = f"{label} card ({old_card.id})"
                eff_tags: list[str] = []
                eff_author = _sanitize_migrated_text(old_card.author or "") or "owner"
                eff_proj = _safe_meta_opt(old_card.project)
                eff_supersedes = _safe_meta_opt(old_card.supersedes)
                eff_superseded_by = _safe_meta_opt(superseded_by or old_card.superseded_by)
            else:
                body = old_card.body
                summary = old_card.summary
                title = old_card.title
                if sanitized_reason:
                    note = f"\n\n> Status note ({_today_iso()}): {sanitized_reason}"
                    if sanitized_reason not in body:
                        body = (body + note).strip()
                eff_tags = list(old_card.tags)
                eff_author = old_card.author
                eff_proj = old_card.project
                eff_supersedes = old_card.supersedes
                eff_superseded_by = superseded_by or old_card.superseded_by

            cand = MarkdownCard(
                id=old_card.id,
                rel_path=cand_rel,
                title=title,
                body=body,
                kind=old_card.kind,
                scope=old_card.scope,
                project=eff_proj,
                status=new_status,
                as_of=old_card.as_of or _today_iso(),
                updated_at=now_s,
                supersedes=eff_supersedes,
                superseded_by=eff_superseded_by,
                expires_at=old_card.expires_at,
                valid_at_ms=old_card.valid_at_ms,
                expires_at_ms=old_card.expires_at_ms,
                summary=summary,
                tags=eff_tags,
                author=eff_author,
                evidence_ids=list(old_card.evidence_ids),
                privacy_tier=old_card.privacy_tier,
                preload_in_toc=False,
            )
            return cand_rel, cand_target, cand, _render_card_markdown(cand)

        arch_rel, arch_target, updated, rendered = _build_candidate(scrub_body)
        try:
            _assert_no_secrets(rendered)
            _assert_no_raw_ev_ids(rendered)
        except ValueError:
            if scrub_body:
                raise
            # Auto-fallback to scrubbed archive when existing on-disk content fails outbound
            # secret/raw-ID validation, preventing a single card from aborting batch sync/reindex.
            arch_rel, arch_target, updated, rendered = _build_candidate(True)
            _assert_no_secrets(rendered)
            _assert_no_raw_ev_ids(rendered)

        updated.sha256 = _sha256_text(rendered)
        atomic_write_text(arch_target, rendered, mode=0o600)

        if old_card.rel_path != arch_rel:
            old_path = self.root / old_card.rel_path
            if old_path.is_file() and not old_path.is_symlink():
                old_path.unlink()
            manifest["entries"].pop(old_card.rel_path, None)

        arch_entry = _manifest_entry_for_card(updated)
        for keep_key in ("folded_memory_ids", "folded_decision_ids", "file_native", "manual_edited"):
            if keep_key in prev_entry_dict:
                arch_entry[keep_key] = prev_entry_dict[keep_key]
        arch_entry["revision"] = int(prev_entry_dict.get("revision") or prev_entry_dict.get("sqlite_revision") or 1) + 1
        if old_card.status == "needs_review" or prev_entry_dict.get("review_bound"):
            arch_entry["review_bound"] = True
        manifest["entries"][arch_rel] = arch_entry
        self._invalidate_scan_cache()
        return updated

    def upsert_card(
        self,
        *,
        title: str,
        body: str,
        kind: str = "fact",
        scope: str = "global",
        project: str | None = None,
        status: str = "active",
        as_of: str | None = None,
        expires_at: str | None = _UNSET_STR,
        valid_at_ms: int | None = None,
        expires_at_ms: int | None = None,
        summary: str | None = None,
        tags: list[str] | None = None,
        author: str = "owner",
        evidence_ids: list[str] | None = None,
        privacy_tier: str = "shareable",
        preload_in_toc: bool | None = None,
        card_id: str | None = None,
        rel_path: str | None = None,
        supersedes: str | None = None,
        supersedes_sha256: str | None = None,
        superseded_by: str | None = None,
        expected_sha256: str | None = None,
        workbench_edit: bool = False,
        reindex: bool = True,
    ) -> MarkdownCard:
        clean_title = (title or "").strip()
        clean_body = (body or "").strip()
        if not clean_title:
            raise ValueError("Card title must not be empty")
        if not clean_body:
            raise ValueError("Card body must not be empty")

        tier = _assert_shareable_tier(privacy_tier)
        clean_summary = _one_line(summary or clean_body.splitlines()[0], 110)

        norm_kind = (kind or "fact").strip().lower()
        if norm_kind not in VALID_KINDS:
            raise ValueError(f"Unsupported card kind: {kind!r}")
        norm_status = (status or "active").strip().lower()
        if norm_status not in VALID_STATUSES:
            raise ValueError(f"Unsupported card status: {status!r}")
        norm_proj = _safe_project_slug(project) if project and project.strip() else None
        norm_scope = "project" if norm_proj else (scope or "global").strip().lower()
        if norm_scope not in {"global", "project"}:
            norm_scope = "project" if norm_proj else "global"

        with self._writer_lock():
            batch = self._migration_batch
            manifest = batch[0] if batch is not None else self.load_manifest()
            by_id: MarkdownCard | None = None
            by_path: MarkdownCard | None = None

            if batch is not None:
                if not card_id or card_id in batch[1] or supersedes or reindex:
                    raise MarkdownConflictError("Expected a unique new card in the migration stage")
                batch[1].add(card_id)
            elif card_id:
                for c in self._scan_all_cards(include_archived=True, manifest=manifest):
                    if c.id == card_id:
                        by_id = c
                        break

            lookup_rel = rel_path
            if lookup_rel is None:
                if norm_kind == "user_profile":
                    lookup_rel = "user/profile.md"
                elif norm_kind == "project" and norm_proj:
                    lookup_rel = f"projects/{norm_proj}/README.md"
            if lookup_rel is not None:
                safe_r, target_p = self._resolve_safe_rel(lookup_rel)
                try:
                    existing_raw = read_regular_text_bounded(
                        target_p,
                        root=self.root,
                        max_bytes=MAX_MARKDOWN_CARD_BYTES,
                    )
                except FileNotFoundError:
                    existing_raw = None
                if existing_raw is not None:
                    by_path = _parse_markdown_document(
                        existing_raw,
                        rel_path=safe_r,
                        manifest_entry=(manifest.get("entries") or {}).get(safe_r),
                    )

            if by_id is not None and by_path is not None and by_id.rel_path != by_path.rel_path:
                raise MarkdownConflictError(
                    f"Target path {by_path.rel_path} belongs to another card ({by_path.id}), "
                    f"conflicting with requested card_id={card_id}"
                )
            existing = by_id or by_path
            if existing is not None and existing.binding_missing:
                raise MarkdownConflictError("Restore the original Markdown manifest before editing this card")
            if batch is not None and existing is not None:
                raise MarkdownConflictError("A staged card would replace another file")

            # The body editor omits summary. Refresh a generated first line
            # after corrections, but preserve independently written summaries.
            if workbench_edit and existing and summary is None:
                first_line = _one_line((existing.body.strip() or " ").splitlines()[0], 110)
                if existing.summary != first_line:
                    clean_summary = existing.summary
            if expected_sha256 is not None:
                if existing is None:
                    raise MarkdownConflictError("Target card no longer exists on disk")
                if existing.sha256 != expected_sha256:
                    raise MarkdownConflictError(
                        f"Card {existing.rel_path} was modified externally "
                        f"(expected {expected_sha256[:12]}, got {existing.sha256[:12]})"
                    )

            prefix = "dec_" if norm_kind == "decision" else ("proj_" if norm_kind == "project" else "mem_")
            eff_id = card_id or (existing.id if existing is not None else new_ulid(prefix))
            target_rel = (
                existing.rel_path
                if (
                    existing is not None
                    and rel_path is None
                    and not existing.rel_path.startswith(f"{ARCHIVE_DIR}/")
                )
                else self._allocate_rel_path(
                    kind=norm_kind,
                    scope=norm_scope,
                    project=norm_proj,
                    title=clean_title,
                    explicit_rel_path=rel_path,
                    existing_id=eff_id,
                )
            )
            if norm_status in INACTIVE_STATUSES and not target_rel.startswith(f"{ARCHIVE_DIR}/"):
                stub = MarkdownCard(
                    id=eff_id,
                    rel_path=target_rel,
                    title=clean_title,
                    body=clean_body,
                    as_of=(as_of or _today_iso())[:10],
                )
                target_rel = self._archive_rel_path(stub)

            target_rel, target_file = self._resolve_safe_rel(target_rel)
            now_s = _now_iso()

            if evidence_ids is None:
                eff_evs = list(existing.evidence_ids) if existing else []
            else:
                eff_evs = list(
                    dict.fromkeys(str(e).strip() for e in evidence_ids if str(e).strip())
                )
            if tags is None:
                eff_tags = list(existing.tags) if existing else []
            else:
                eff_tags = list(dict.fromkeys(str(t).strip() for t in tags if str(t).strip()))[:12]

            if expires_at == _UNSET_STR:
                old_target_for_exp: MarkdownCard | None = None
                if existing is None and supersedes:
                    for c in self._scan_all_cards(include_archived=True, manifest=manifest):
                        if c.id == supersedes or c.rel_path == supersedes:
                            old_target_for_exp = c
                            break
                eff_expires = (
                    existing.expires_at
                    if existing is not None
                    else (old_target_for_exp.expires_at if old_target_for_exp is not None else None)
                )
            else:
                eff_expires = expires_at[:10] if expires_at else None

            eff_preload = (
                bool(preload_in_toc)
                if preload_in_toc is not None
                else (existing.preload_in_toc if existing is not None else True)
            )

            card = MarkdownCard(
                id=eff_id,
                rel_path=target_rel,
                title=clean_title,
                body=clean_body,
                kind=norm_kind,
                scope=norm_scope,
                project=norm_proj,
                status=norm_status,
                as_of=(as_of or (existing.as_of if existing else "") or _today_iso())[:10],
                updated_at=now_s,
                supersedes=supersedes or (existing.supersedes if existing else None),
                superseded_by=superseded_by or (existing.superseded_by if existing else None),
                expires_at=eff_expires,
                valid_at_ms=(
                    existing.valid_at_ms if existing and valid_at_ms is None else valid_at_ms
                ),
                expires_at_ms=(
                    existing.expires_at_ms if existing and expires_at == _UNSET_STR and expires_at_ms is None
                    else expires_at_ms
                ),
                summary=clean_summary,
                tags=eff_tags,
                author=(author or "owner").strip(),
                evidence_ids=eff_evs,
                privacy_tier=tier,
                preload_in_toc=eff_preload,
            )

            # Validate full rendered Markdown BEFORE mutating disk or archiving superseded targets.
            rendered = _render_card_markdown(card)
            _assert_no_secrets(rendered)
            _assert_no_raw_ev_ids(rendered)
            card.sha256 = _sha256_text(rendered)

            # Bi-temporal supersession: physically move the superseded card to archive/ first.
            if supersedes:
                old_target: MarkdownCard | None = None
                for c in self._scan_all_cards(include_archived=True, manifest=manifest):
                    if c.id == supersedes or c.rel_path == supersedes:
                        old_target = c
                        break
                if supersedes_sha256 is not None and (
                    not old_target or old_target.sha256 != supersedes_sha256 or not old_target.available()
                    or old_target.status != "active" or old_target.project != norm_proj or old_target.kind != norm_kind
                ):
                    raise MarkdownConflictError("Superseded card changed, is unavailable, or has a different scope")
                if old_target is not None and old_target.id != eff_id:
                    self._move_to_archive_locked(
                        manifest,
                        old_target,
                        new_status="superseded",
                        superseded_by=eff_id,
                    )

            atomic_write_text(target_file, rendered, mode=0o600)

            previous = manifest["entries"].get(existing.rel_path, {}) if existing else {}
            if existing is not None and existing.rel_path != target_rel:
                old_p = self.root / existing.rel_path
                if old_p.is_file() and not old_p.is_symlink():
                    old_p.unlink()
                manifest["entries"].pop(existing.rel_path, None)

            new_ent = _manifest_entry_for_card(card)
            if existing is not None:
                new_ent["revision"] = int(previous.get("revision") or previous.get("sqlite_revision") or 1) + 1
                for key in ("file_native", "folded_memory_ids", "folded_decision_ids"):
                    if key in previous:
                        new_ent[key] = previous[key]
            else:
                new_ent["revision"] = 1
            if card.status == "needs_review" or previous.get("review_bound") or (
                existing and existing.status == "needs_review"
            ):
                new_ent["review_bound"] = True
            if card.author.strip().casefold() in {"owner", "manual", "external"}:
                new_ent["manual_edited"] = True
            if (
                workbench_edit and existing and card.author == "owner"
                and existing.status == card.status == "active"
                and existing.project == card.project and existing.kind == card.kind
                and existing.evidence_ids == card.evidence_ids
            ):
                shape = _owner_edit_shape(existing, card)
                if not shape and previous.get("sha256") == existing.sha256:
                    shape = previous.get("owner_edit_shape")
                if shape:
                    new_ent["owner_edit_shape"] = shape
            manifest["entries"][target_rel] = new_ent
            if batch is None:
                self._save_manifest(manifest)
            if reindex:
                self._reindex_toc_locked(manifest)
            return card

    def upsert_project_readme(
        self,
        *,
        project: str,
        display_name: str | None = None,
        summary: str = "",
        parent_project: str | None = None,
        repos: list[str] | None = None,
        domains: list[str] | None = None,
        status_pointers: list[dict[str, str]] | None = None,
        decisions: list[str] | None = None,
        rules: list[str] | None = None,
        tech_notes: list[str] | None = None,
        evidence_ids: list[str] | None = None,
        privacy_tier: str = "shareable",
        as_of: str | None = None,
        expires_at_ms: int | None = None,
        preload_in_toc: bool | None = None,
        author: str = "owner",
        expected_sha256: str | None = None,
        reindex: bool = True,
    ) -> MarkdownCard:
        pslug = _safe_project_slug(project)
        title = (display_name or pslug).strip()
        body_text, clean_summary = _render_project_readme_body(
            project=pslug,
            display_name=title,
            summary=summary,
            parent_project=parent_project,
            repos=repos,
            domains=domains,
            status_pointers=status_pointers,
            decisions=decisions,
            rules=rules,
            tech_notes=tech_notes,
        )

        return self.upsert_card(
            card_id=f"proj_{pslug}",
            rel_path=f"projects/{pslug}/README.md",
            title=title,
            body=body_text,
            kind="project",
            scope="project",
            project=pslug,
            status="active",
            as_of=as_of,
            expires_at_ms=expires_at_ms,
            preload_in_toc=preload_in_toc,
            summary=clean_summary,
            author=author,
            evidence_ids=evidence_ids,
            privacy_tier=privacy_tier,
            expected_sha256=expected_sha256,
            reindex=reindex,
        )

    def archive_card(
        self,
        card_id_or_path: str,
        *,
        status: str = "archived",
        superseded_by: str | None = None,
        reason: str | None = None,
        expected_sha256: str | None = None,
        reindex: bool = True,
    ) -> MarkdownCard:
        if reason and reason.strip():
            _assert_no_secrets(reason)
            _assert_no_raw_ev_ids(reason)
        with self._writer_lock():
            manifest = self.load_manifest()
            card = self.get_card(card_id_or_path)
            if card is None:
                raise KeyError(f"Memory card not found: {card_id_or_path}")
            if expected_sha256 is not None and card.sha256 != expected_sha256:
                raise MarkdownConflictError(f"Card {card.rel_path} was modified externally")
            moved = self._move_to_archive_locked(
                manifest,
                card,
                new_status=status,
                superseded_by=superseded_by,
                reason=reason,
            )
            self._save_manifest(manifest)
            if reindex:
                self._reindex_toc_locked(manifest)
            return moved

    def retract_card(
        self,
        card_id_or_path: str,
        *,
        reason: str | None = None,
        expected_sha256: str | None = None,
    ) -> MarkdownCard:
        return self.archive_card(
            card_id_or_path,
            status="retracted",
            reason=reason,
            expected_sha256=expected_sha256,
        )

    def delete_card(
        self,
        card_id_or_path: str,
        *,
        expected_sha256: str | None = None,
    ) -> bool:
        with self._writer_lock():
            manifest = self.load_manifest()
            card = self.get_card(card_id_or_path)
            if card is None:
                return False
            if expected_sha256 is not None and card.sha256 != expected_sha256:
                raise MarkdownConflictError(f"Card {card.rel_path} was modified externally")
            target = self.root / card.rel_path
            if target.is_file() and not target.is_symlink():
                target.unlink()
            prior = manifest["entries"].pop(card.rel_path, {})
            if card.status == "needs_review" or prior.get("review_bound"):
                hits = set(manifest.get("dismissed_source_hashes") or ())
                hits.update(_sha256_text(eid) for eid in card.evidence_ids)
                manifest["dismissed_source_hashes"] = sorted(hits)
            if card.id:
                del_ids = list(manifest.get("deleted_ids") or [])
                if card.id not in del_ids:
                    del_ids.append(card.id)
                manifest["deleted_ids"] = del_ids[-5000:]
            self._save_manifest(manifest)
            self._reindex_toc_locked(manifest)
            return True

    def withdraw_evidence(self, raw_ids: set[str] | list[str]) -> dict[str, Any]:
        """Retract & scrub any active OR archived card citing withdrawn/deleted/local_only L0 IDs."""
        targets = {str(r).strip() for r in raw_ids if str(r).strip()}
        if targets and self._offline():
            raise WithdrawalDeferred("Restore the Markdown library to complete evidence withdrawal")
        if not targets or not self.root.is_dir():
            return {"archived_ids": [], "archived_paths": [], "scrubbed_archived_ids": []}
        archived_ids: list[str] = []
        archived_paths: list[str] = []
        scrubbed_archived_ids: list[str] = []
        changed = False
        with self._writer_lock():
            manifest = self.load_manifest()
            # A cloud provider can evict a single folder or card while leaving
            # the manifest available. Never discard its evidence binding.
            for rel, entry in manifest["entries"].items():
                if not targets.intersection(entry.get("evidence_ids") or []):
                    continue
                _, path = self._resolve_safe_rel(rel)
                if local_file_stat(path) is None:
                    raise WithdrawalDeferred("Restore missing Markdown cards to finish withdrawal")
            all_cards = self._scan_all_cards(include_archived=True, manifest=manifest)
            for card in all_cards:
                if not targets.intersection(card.evidence_ids):
                    continue
                was_archived = card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                card.evidence_ids = [e for e in card.evidence_ids if e not in targets]
                moved = self._move_to_archive_locked(
                    manifest,
                    card,
                    new_status="retracted",
                    reason="Source L0 evidence withdrawn or restricted",
                    scrub_body=True,
                )
                changed = True
                if was_archived:
                    scrubbed_archived_ids.append(moved.id)
                else:
                    archived_ids.append(moved.id)
                    archived_paths.append(moved.rel_path)

            if changed:
                self._save_manifest(manifest)
            # Rebuild on retry even if a prior process scrubbed the files and
            # committed the manifest but crashed before replacing MEMORY.md.
            if changed or (self._withdrawal_worker and local_file_stat(self.toc_path) is not None
                           and "type: memory_index" in self.toc_path.read_text(encoding="utf-8")[:200]):
                self._reindex_toc_locked(manifest)
        return {
            "archived_ids": archived_ids,
            "archived_paths": archived_paths,
            "scrubbed_archived_ids": scrubbed_archived_ids,
        }

    def render_memory_toc(
        self,
        *,
        max_lines: int = MEMORY_TOC_MAX_LINES,
        manifest: dict[str, Any] | None = None,
        project: str | None = None,
        allow_local_only: bool = False,
        cards: list[MarkdownCard] | None = None,
    ) -> str:
        """Render Prompt-Cache-stable `MEMORY.md` strictly capped at `<= max_lines` (default 200)."""
        cap = max(20, min(int(max_lines), 200))
        # Callers may already have checked evidence against a single snapshot.
        # Even an empty checked list is final: never rescan and reintroduce a card.
        all_cards = cards if cards is not None else self._scan_all_cards(include_archived=True, manifest=manifest)
        today = _today_iso()

        active_user: list[MarkdownCard] = []
        active_projects: list[MarkdownCard] = []
        active_decisions: list[MarkdownCard] = []
        archived_count = 0
        pending_count = 0
        lookup_only_count = 0

        for card in all_cards:
            current = card.current_focus()
            c = current.for_project(project) if current else None
            if c is None or c.binding_missing or (not allow_local_only and _is_local_only_card(c)):
                continue
            if c.rel_path.startswith(f"{ARCHIVE_DIR}/") or c.status in INACTIVE_STATUSES:
                archived_count += 1
                continue
            if c.status == "needs_review":
                pending_count += 1
                continue
            if c.status != "active" or not c.available(today=today, allow_local_only=allow_local_only):
                continue
            if not c.preload_in_toc:
                lookup_only_count += 1
                continue
            if c.kind == "project" and Path(c.rel_path).name.lower() == "readme.md":
                active_projects.append(c)
            elif c.rel_path.startswith("decisions/") or c.kind == "decision":
                active_decisions.append(c)
            else:
                active_user.append(c)

        active_user.sort(key=lambda c: (0 if c.rel_path.lower() == "user/profile.md" else 1, c.rel_path))
        active_projects.sort(key=lambda c: c.rel_path)
        active_decisions.sort(key=lambda c: c.rel_path)

        total_active = len(active_user) + len(active_projects) + len(active_decisions) + lookup_only_count
        header = [
            "---",
            "type: memory_index",
            f"layout: {LAYOUT_VERSION}",
            f'as_of: "{today}"',
            f"active_cards: {total_active}",
            f"projects: {len(active_projects)}",
            f"archived: {archived_count}",
            "---",
            "",
            "# Memory",
            "",
            "> Shared Markdown memory index (`plan-d-shallow`). Open linked files directly; L0 provenance lives in `.raw-memory-manifest.json`.",
        ]

        sections: list[tuple[str, list[MarkdownCard], int]] = [
            ("## Projects", active_projects, 12),
            ("## User & Rules", active_user, 10),
            ("## Decisions", active_decisions, 8),
        ]
        non_empty_secs = [s for s in sections if s[1]]

        # Reserve 2 lines for optional footer; greedily assign quotas within exact cap budget.
        budget_total = max(0, cap - len(header) - 2)
        quotas: dict[str, int] = {h: 0 for h, _, _ in non_empty_secs}
        used = 0
        # Pass 1: give each non-empty section 1 heading + 1 item (3 lines) if budget allows
        for heading, items, pref in non_empty_secs:
            if used + 3 <= budget_total and items and pref > 0:
                quotas[heading] = 1
                used += 3
        # Pass 2: grow up to preferred quota fairly
        progressed = True
        while progressed and used < budget_total:
            progressed = False
            for heading, items, pref in non_empty_secs:
                if quotas[heading] > 0 and quotas[heading] < min(len(items), pref) and used < budget_total:
                    quotas[heading] += 1
                    used += 1
                    progressed = True
        # Pass 3: redistribute spare lines to sections with more cards
        progressed = True
        while progressed and used < budget_total:
            progressed = False
            for heading, items, _ in non_empty_secs:
                if quotas[heading] > 0 and quotas[heading] < len(items) and used < budget_total:
                    quotas[heading] += 1
                    used += 1
                    progressed = True

        body_lines: list[str] = []
        overflow = lookup_only_count
        for heading, items, _ in non_empty_secs:
            take = quotas.get(heading, 0)
            if take <= 0:
                overflow += len(items)
                continue
            body_lines.extend(["", heading])
            for c in items[:take]:
                label = _toc_safe_text(c.title, 48) or _toc_safe_text(Path(c.rel_path).stem, 48) or "card"
                desc = _toc_safe_text(c.summary or c.title, 76) or label
                safe_rel = _encode_toc_link_path(c.rel_path)
                body_lines.append(f"- [{label}]({safe_rel}) — {desc}")
            overflow += max(0, len(items) - take)

        lines = [*header, *body_lines]
        footer_parts: list[str] = []
        if overflow > 0:
            footer_parts.append(f"+{overflow} more active cards in `user/`, `projects/`, `decisions/`")
        if pending_count > 0:
            footer_parts.append(f"{pending_count} pending review")
        if footer_parts and len(lines) + 2 <= cap:
            lines.extend(["", f"> {' · '.join(footer_parts)}."])

        lines = lines[:cap]
        return "\n".join(lines).rstrip() + "\n"

    def _reindex_toc_locked(self, manifest: dict[str, Any]) -> str:
        if self.toc_path.is_symlink():
            raise ValueError(f"Symlinked MEMORY.md is forbidden: {self.toc_path}")
        entries = manifest.setdefault("entries", {})
        present_rels: set[str] = set()
        indexed_at = now_ms()
        for rel, path in self._iter_card_files(include_archived=True):
            try:
                raw_text = read_regular_text_bounded(
                    path,
                    root=self.root,
                    max_bytes=MAX_MARKDOWN_CARD_BYTES,
                )
            except (MarkdownFileReadError, OSError):
                continue
            present_rels.add(rel)
            parsed = _parse_markdown_document(raw_text, rel_path=rel, manifest_entry=entries.get(rel))
            if parsed.binding_missing:
                # An empty entry could certify a legacy card as uncited on the next read.
                # Keep the file and any existing receipt untouched for owner recovery.
                continue
            prev = entries.get(rel) if isinstance(entries.get(rel), dict) else {}
            # A cached summary can become stale before the calendar day changes.
            deadlines = [parsed.expires_at_ms] if parsed.expires_at_ms else []
            if parsed.kind == "user_profile":
                deadlines.extend(int(end) for end in re.findall(r" <!-- until-ms=(\d{1,19}) -->$", parsed.body, re.M))
            new_entry: dict[str, Any] = {
                "next_expiry_ms": min((end for end in deadlines if end > indexed_at), default=None),
                "id": parsed.id,
                "kind": parsed.kind,
                "status": parsed.status,
                "sha256": parsed.sha256,
                "evidence_ids": list(prev.get("evidence_ids") or parsed.evidence_ids),
                "evidence_digest": _evidence_digest(parsed.id, parsed.evidence_ids),
                "privacy_tier": parsed.privacy_tier,
                "preload_in_toc": bool(
                    prev.get("preload_in_toc") if "preload_in_toc" in prev else parsed.preload_in_toc
                ),
                "supersedes": parsed.supersedes,
                "superseded_by": parsed.superseded_by,
                "updated_at": parsed.updated_at or str(prev.get("updated_at") or _now_iso()),
            }
            for mirror_key in (
                "review_bound",
                "file_native",
                "revision",
                "sqlite_mirror",
                "sqlite_revision",
                "sqlite_mirror_sha256",
                "sqlite_valid_at_ms",
                "sqlite_expires_at_ms",
                "manual_edited",
                "folded_memory_ids",
                "folded_decision_ids",
            ):
                if mirror_key in prev:
                    new_entry[mirror_key] = prev[mirror_key]
            if prev.get("sha256") and prev.get("sha256") != parsed.sha256:
                new_entry["manual_edited"] = True
            elif prev.get("sha256") == parsed.sha256 and prev.get("owner_edit_shape"):
                new_entry["owner_edit_shape"] = prev["owner_edit_shape"]
            entries[rel] = new_entry
        for stale in list(entries.keys()):
            if stale not in present_rels:
                entries.pop(stale, None)
        rendered = self.render_memory_toc(manifest=manifest)
        manifest["toc_rows_sha256"] = toc_rows_digest(rendered)
        self._save_manifest(manifest)
        atomic_write_text(self.toc_path, rendered, mode=0o600)
        self._invalidate_scan_cache()
        return rendered

    def reindex_toc(self) -> str:
        """Scan `memory/` (preserving all external edits byte-for-byte) and regenerate `MEMORY.md`."""
        with self._writer_lock():
            manifest = self.load_manifest()
            return self._reindex_toc_locked(manifest)

    def lint(self, *, l0_db_path: Path | str | None = None) -> dict[str, Any]:
        """Validate structure, links, bi-temporal hygiene, secret firewall, symlinks, and L0 provenance."""
        errors: list[str] = []
        warnings: list[str] = []

        if not self.root.is_dir():
            return {"ok": False, "errors": [f"Missing memory directory: {self.root}"], "warnings": []}

        # 1. Symlink, non-regular file & size scan across entire memory/ tree (including root control files)
        for p in self.root.rglob("*"):
            rel_p = p.relative_to(self.root)
            if p.is_symlink():
                errors.append(f"Forbidden symlink inside memory/: {rel_p}")
                continue
            try:
                st = p.lstat()
            except OSError as exc:
                errors.append(f"Unreadable entry inside memory/: {rel_p} ({exc})")
                continue
            if not stat.S_ISDIR(st.st_mode) and not stat.S_ISREG(st.st_mode):
                errors.append(f"Forbidden non-regular file inside memory/: {rel_p}")
            elif (
                stat.S_ISREG(st.st_mode)
                and p.suffix.lower() == ".md"
                and st.st_size > MAX_MARKDOWN_CARD_BYTES
            ):
                errors.append(
                    f"Markdown file exceeds {MAX_MARKDOWN_CARD_BYTES}-byte limit: {rel_p}"
                )
        if self.lock_path.is_symlink():
            errors.append(f"Forbidden symlink lock file: {LOCK_FILENAME}")

        # 2. Manifest fail-closed validation
        manifest: dict[str, Any] | None = None
        try:
            manifest = self.load_manifest()
        except ValueError as exc:
            errors.append(str(exc))

        # 3. MEMORY.md cap, raw ID hygiene, secret firewall, and link integrity
        toc_lines_count = 0
        if self.toc_path.is_symlink():
            errors.append("Forbidden symlink MEMORY.md")
        else:
            toc_text: str | None = None
            try:
                toc_text = read_regular_text_bounded(
                    self.toc_path,
                    root=self.root,
                    max_bytes=MAX_MARKDOWN_CARD_BYTES,
                )
            except FileNotFoundError:
                errors.append("Missing MEMORY.md")
            except (MarkdownFileReadError, OSError) as exc:
                errors.append(f"Unreadable MEMORY.md: {exc}")
            if toc_text is not None:
                toc_lines = toc_text.splitlines()
                toc_lines_count = len(toc_lines)
                if toc_lines_count > MEMORY_TOC_MAX_LINES:
                    errors.append(
                        f"MEMORY.md exceeds {MEMORY_TOC_MAX_LINES}-line cap ({toc_lines_count} lines)"
                    )
                if _RAW_EV_ID_RE.search(toc_text):
                    errors.append("Raw evidence ID (ev_...) leaked into MEMORY.md")
                if detect_outbound_sensitive(toc_text):
                    errors.append("Sensitive/secret token detected in MEMORY.md")
                for _, target_rel in _MD_LINK_RE.findall(toc_text):
                    if target_rel.startswith(("http://", "https://", "#")):
                        continue
                    decoded_rel = unquote(target_rel) if "%" in target_rel else target_rel
                    try:
                        norm_rel, target_file = self._resolve_safe_rel(decoded_rel)
                    except ValueError as exc:
                        errors.append(f"Unsafe link in MEMORY.md: {exc}")
                        continue
                    if not target_file.is_file():
                        errors.append(f"Broken link in MEMORY.md: {norm_rel}")
                    elif norm_rel.startswith(f"{ARCHIVE_DIR}/"):
                        errors.append(f"Archived card linked in MEMORY.md: {norm_rel}")

        # 4. Card-level bi-temporal, raw ev_... ID & secret hygiene
        active_cards = 0
        archived_cards = 0
        if manifest is not None:
            manifest_tier_flagged: set[str] = set()
            for rel, ent in (manifest.get("entries") or {}).items():
                if isinstance(ent, dict):
                    tier = str(ent.get("privacy_tier") or "shareable").strip().lower()
                    if tier not in {"shareable", "redacted"}:
                        errors.append(f"Forbidden manifest privacy_tier ({tier}) for {rel}")
                        manifest_tier_flagged.add(rel)

            cards = self._scan_all_cards(include_archived=True, manifest=manifest)
            today = _today_iso()
            for card in cards:
                if card.binding_missing:
                    errors.append(f"Missing or mismatched Markdown evidence binding: {card.rel_path}")
                if _is_local_only_card(card) and card.rel_path not in manifest_tier_flagged:
                    errors.append(f"Forbidden privacy_tier ({card.privacy_tier}) in {card.rel_path}")
                in_archive = card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                if in_archive:
                    archived_cards += 1
                else:
                    active_cards += 1
                    if card.status in INACTIVE_STATUSES:
                        errors.append(
                            f"Inactive card ({card.status}) left outside archive/: {card.rel_path}"
                        )
                    if card.status == "active" and card.expired(today=today):
                        warnings.append(f"Expired active card pending cleanup: {card.rel_path}")
                try:
                    raw_txt = read_regular_text_bounded(
                        self.root / card.rel_path,
                        root=self.root,
                        max_bytes=MAX_MARKDOWN_CARD_BYTES,
                    )
                except (MarkdownFileReadError, OSError) as exc:
                    errors.append(f"Unreadable memory card {card.rel_path}: {exc}")
                    continue
                if detect_outbound_sensitive(raw_txt):
                    errors.append(f"Sensitive/secret token detected in {card.rel_path}")
                if _RAW_EV_ID_RE.search(raw_txt):
                    errors.append(f"Raw evidence ID (ev_...) leaked into {card.rel_path}")

            # 5. Optional L0 SQLite provenance & privacy check (fail-closed if path explicitly passed)
            if l0_db_path is not None:
                db_file = Path(l0_db_path).expanduser()
                if db_file.is_symlink():
                    errors.append(f"Forbidden symlink L0 database for provenance check: {db_file}")
                elif not db_file.is_file():
                    errors.append(f"Missing L0 database for provenance check: {db_file}")
                else:
                    uri = f"{db_file.resolve().as_uri()}?mode=ro"
                    try:
                        con = sqlite3.connect(uri, uri=True, timeout=15)
                        try:
                            now_t = now_ms()
                            active_ev_refs: set[str] = set()
                            all_ev_refs: set[str] = set()
                            for rel, ent in (manifest.get("entries") or {}).items():
                                if not isinstance(ent, dict):
                                    continue
                                is_live = not rel.startswith(f"{ARCHIVE_DIR}/") and (
                                    str(ent.get("status") or "active") in {"active", "needs_review"}
                                )
                                for eid in ent.get("evidence_ids") or []:
                                    if isinstance(eid, str) and eid.strip():
                                        s_eid = eid.strip()
                                        all_ev_refs.add(s_eid)
                                        if is_live:
                                            active_ev_refs.add(s_eid)
                            ref_list = sorted(all_ev_refs)
                            if ref_list:
                                found_map: dict[str, tuple[str, str, int, int | None]] = {}
                                for i in range(0, len(ref_list), 500):
                                    ch = ref_list[i : i + 500]
                                    ph = ",".join("?" for _ in ch)
                                    for rid, src, tier, deleted, valid_until in con.execute(
                                        f"SELECT id, source, privacy_tier, deleted, valid_until "
                                        f"FROM raw_events WHERE id IN ({ph})",
                                        ch,
                                    ).fetchall():
                                        found_map[str(rid)] = (
                                            str(src or ""),
                                            str(tier or ""),
                                            int(deleted or 0),
                                            valid_until,
                                        )
                                for eid in ref_list:
                                    row = found_map.get(eid)
                                    if row is None:
                                        if eid in active_ev_refs:
                                            errors.append(f"Missing L0 evidence_id in manifest: {eid}")
                                    else:
                                        src, tier, deleted, valid_until = row
                                        if not ordinary_source(src):
                                            errors.append(
                                                f"Privacy leak: reserved vault source in manifest: {eid}"
                                            )
                                        elif tier not in {"shareable", "redacted"}:
                                            errors.append(
                                                f"Privacy leak: non-shareable ({tier}) evidence_id in manifest: {eid}"
                                            )
                                        elif eid in active_ev_refs and deleted != 0:
                                            errors.append(f"Deleted L0 evidence_id still cited: {eid}")
                                        elif (
                                            eid in active_ev_refs
                                            and valid_until is not None
                                            and int(valid_until) <= now_t
                                        ):
                                            errors.append(f"Expired L0 evidence_id still cited: {eid}")
                        finally:
                            con.close()
                    except sqlite3.Error as exc:
                        errors.append(f"Unable to read L0 database for provenance check: {exc}")

        return {
            "ok": not errors,
            "errors": errors,
            "warnings": warnings,
            "memory_md_lines": toc_lines_count,
            "active_cards": active_cards,
            "archived_cards": archived_cards,
        }


def _sanitize_migrated_text(text: str, *, preserve_spacing: bool = False) -> str:
    """Redact accidental secret patterns and raw ev_... IDs from legacy SQLite rows."""
    cleaned, _ = redact_sensitive_text(text or "")
    cleaned = _RAW_EV_ID_RE.sub("", cleaned)
    if preserve_spacing:
        return cleaned.strip()
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _format_bullet_body(text: str) -> str:
    """Format potentially multi-line prose cleanly inside a Markdown list item."""
    lines = [ln.rstrip() for ln in (text or "").strip().splitlines()]
    if not lines:
        return ""
    if len(lines) == 1:
        return lines[0]
    first = lines[0]
    rest = [f"  {ln}" if ln.strip() else "" for ln in lines[1:]]
    return "\n".join([first, *rest]).rstrip()


def _is_focus_item_expired(item: dict[str, Any], *, at_ms: int) -> bool:
    """Return True iff a `dynamic_focus` dict carries an expired `expires_at` (epoch ms or ISO date)."""
    exp = item.get("expires_at")
    if exp is None:
        return False
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return int(exp) <= at_ms
    s = str(exp).strip()
    if not s:
        return False
    try:
        return int(s) <= at_ms
    except ValueError:
        return _is_expired_date(s)


def _render_user_profile_body(
    user_prof: dict[str, Any],
    *,
    at_ms: int,
    retain_expiry: bool = False,
) -> tuple[str, str]:
    """Render canonical `(body, summary)` for `user/profile.md` preserving static traits & active dynamic focus."""
    traits = [
        _sanitize_migrated_text(str(t))
        for t in (user_prof.get("static_traits") or [])
        if _sanitize_migrated_text(str(t))
    ]
    active_focus: list[str] = []
    for item in user_prof.get("dynamic_focus") or []:
        if not isinstance(item, dict):
            continue
        if _is_focus_item_expired(item, at_ms=at_ms):
            continue
        raw_txt = item.get("text") or item.get("topic") or item.get("summary") or ""
        ftxt = _sanitize_migrated_text(str(raw_txt))
        if not ftxt:
            continue
        fproj = _migrate_project_slug(str(item.get("project") or "")) if item.get("project") else None
        if retain_expiry and item.get("expires_at") is not None:
            expiry = item["expires_at"]
            try:
                if isinstance(expiry, str) and _ISO_DATE_RE.fullmatch(expiry):
                    next_day = datetime.date.fromisoformat(expiry) + datetime.timedelta(days=1)
                    deadline = int(datetime.datetime.combine(next_day, datetime.time()).timestamp() * 1000)
                else:
                    deadline = int(expiry)
            except (ValueError, TypeError, OSError, OverflowError):
                # An unreadable legacy deadline must never become a permanent focus.
                continue
            if deadline <= at_ms:
                continue
            ftxt = " ".join(ftxt.splitlines()) + f" <!-- until-ms={deadline} -->"
        active_focus.append(f"({fproj}) {ftxt}" if fproj else ftxt)

    body_lines: list[str] = []
    if traits or active_focus:
        body_lines.append("# User Profile")
        if traits:
            body_lines.extend(
                ["", "## Core Traits & Principles", "", *[f"- {_format_bullet_body(t)}" for t in traits]]
            )
        if active_focus:
            body_lines.extend(
                ["", "## Current Focus", "", *[f"- {_format_bullet_body(f)}" for f in active_focus]]
            )
    body = "\n".join(body_lines).strip()
    summary_src = traits[0] if traits else (active_focus[0] if active_focus else "Personal profile & working traits")
    return body, _one_line(summary_src.split(" <!-- until-ms=", 1)[0], 100)


def _render_project_readme_body(
    *,
    project: str,
    display_name: str | None = None,
    summary: str = "",
    parent_project: str | None = None,
    repos: list[str] | None = None,
    domains: list[str] | None = None,
    status_pointers: list[dict[str, str]] | None = None,
    decisions: list[str] | None = None,
    rules: list[str] | None = None,
    tech_notes: list[str] | None = None,
) -> tuple[str, str]:
    """Losslessly render canonical `(body, summary)` for `projects/<slug>/README.md`."""
    pslug = _safe_project_slug(project)
    title = (display_name or pslug).strip()
    overview = (summary or f"Project workspace for {title}.").strip()
    body_parts: list[str] = [f"# {title}", "", overview]

    meta_lines: list[str] = []
    if parent_project:
        meta_lines.append(f"- **Parent Project**: `{_safe_project_slug(parent_project)}`")
    clean_repos = [str(r).strip() for r in (repos or []) if str(r).strip()]
    if clean_repos:
        meta_lines.append(f"- **Repos**: {', '.join(f'`{r}`' for r in clean_repos)}")
    clean_domains = [str(d).strip() for d in (domains or []) if str(d).strip()]
    if clean_domains:
        meta_lines.append(f"- **Domains**: {', '.join(f'`{d}`' for d in clean_domains)}")
    if meta_lines:
        body_parts.extend(["", "## Metadata", "", *meta_lines])

    clean_decs = [str(d).strip() for d in (decisions or []) if str(d).strip()]
    if clean_decs:
        body_parts.extend(["", "## Active Decisions", "", *[f"- {d}" for d in clean_decs]])

    clean_rules = [str(r).strip() for r in (rules or []) if str(r).strip()]
    if clean_rules:
        body_parts.extend(["", "## Standing Rules & Workflows", "", *[f"- {r}" for r in clean_rules]])

    clean_notes = [str(n).strip() for n in (tech_notes or []) if str(n).strip()]
    if clean_notes:
        body_parts.extend(["", "## Technical Notes", "", *[f"- {n}" for n in clean_notes]])

    clean_ptrs = [
        sp
        for sp in (status_pointers or [])
        if isinstance(sp, dict) and str(sp.get("label") or "").strip()
    ]
    if clean_ptrs:
        body_parts.extend(
            [
                "",
                "## Live Verification Pointers",
                "",
                *[
                    f"- **{str(sp['label']).strip()}**: {str(sp.get('how_to_check') or '').strip()}"
                    for sp in clean_ptrs
                ],
            ]
        )

    return "\n".join(body_parts).strip(), _one_line(overview, 100)


def _extract_markdown_section_bullets(body: str, heading: str) -> list[str]:
    """Extract top-level bullet items under a `## <heading>` section (preserving multi-line continuations)."""
    if not body:
        return []
    target = heading.strip().casefold()
    in_section = False
    bullets: list[str] = []
    cur: list[str] = []

    def _flush() -> None:
        if cur:
            joined = "\n".join(cur).strip()
            if joined:
                bullets.append(joined)
            cur.clear()

    for line in body.splitlines():
        stripped = line.strip()
        if re.match(r"^##\s+", stripped):
            sec_title = re.sub(r"^##\s+", "", stripped).strip().casefold()
            if in_section:
                _flush()
                break
            if sec_title == target:
                in_section = True
            continue
        if not in_section:
            continue
        if line.startswith("- ") or line.startswith("* "):
            _flush()
            cur.append(line[2:].rstrip())
        elif cur and (line.startswith("  ") or not stripped):
            cur.append(line.rstrip())
    if in_section:
        _flush()
    return bullets


def _ms_to_date(ms: Any) -> str:
    """Render a Markdown display date on the same local calendar as _today_iso."""
    try:
        val = int(ms)
    except (TypeError, ValueError):
        return _today_iso()
    if val <= 0:
        return _today_iso()
    return datetime.datetime.fromtimestamp(val / 1000.0).date().isoformat()


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _load_user_profile_from_conn(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Read agent-visible user_profile='self' inside an existing read snapshot."""
    cols = _table_columns(conn, "user_profiles")
    if not cols:
        return None
    row = conn.execute(
        "SELECT * FROM user_profiles WHERE profile_key = 'self'"
    ).fetchone()
    if row is None:
        return None
    if not visible_profiles(conn, [row]):
        return None
    static_traits = json.loads(row["static_traits_json"] or "[]")
    dynamic_focus = json.loads(row["dynamic_focus_json"] or "[]")
    focus_projects = {
        str(item.get("project") or "").strip()
        for item in dynamic_focus
        if isinstance(item, dict) and str(item.get("project") or "").strip()
    }
    hidden_focus_projs = withheld_project_refs(conn, focus_projects) if focus_projects else set()
    filtered_focus: list[dict[str, Any]] = []
    for item in dynamic_focus:
        if not isinstance(item, dict):
            continue
        proj = str(item.get("project") or "").strip()
        if proj and proj in hidden_focus_projs:
            continue
        filtered_focus.append(item)
    return {
        "static_traits": static_traits if isinstance(static_traits, list) else [],
        "dynamic_focus": filtered_focus,
        "evidence_ids": json.loads(row["evidence_ids_json"] or "[]"),
        "updated_at": row["updated_at"] if "updated_at" in cols else None,
        "updated_by": str(row["updated_by"] or "") if "updated_by" in cols else "",
    }


def _migration_location(data_dir: Path, target: Path, *, force: bool) -> tuple[bool, tuple[int, int] | None]:
    """Pin an empty cutover location or an independent export. Never replace authoritative files."""
    base = data_dir.resolve()
    resolved = target.resolve()
    if target.is_symlink() or (base / "memory").is_symlink():
        raise ValueError("Symlinked migration targets are forbidden")
    if resolved.exists() and any(resolved.samefile(parent) for parent in (base, *base.parents)):
        raise ValueError("The migration target cannot contain the source library")
    # realpath preserves the spelling of existing components on case-insensitive
    # APFS. Compare the actual directory, including aliased ancestor names.
    rel = next((resolved.relative_to(parent).parts for parent in resolved.parents
                if parent.is_dir() and parent.samefile(base)), ())
    owner = resolved == base / "memory"
    if rel and rel[0].casefold() in {
        "memory", "raw", "blobs", "backups", "markdown", "vault", "dream_runs", "hub.sqlite3",
    } and not owner:
        raise ValueError("The target overlaps a protected library directory")
    if markdown_memory_unavailable(base) or markdown_withdrawal_pending(base):
        raise ValueError("Cannot migrate again while the active Markdown library is offline")
    if is_markdown_memory_active(base):
        raise FileExistsError("Markdown already owns this library. The retired database cannot be reimported.")
    if force and owner:
        raise ValueError("--force is only available for an independent export directory")
    if force and (base / "backups").is_symlink():
        raise ValueError("Symlinked backup directories are forbidden")
    if not target.exists():
        return owner, None
    if not target.is_dir():
        raise ValueError("The migration target is not a directory")
    if force and any(p.name != LOCK_FILENAME for p in target.iterdir()):
        # A mistaken --output-dir must never move an unrelated notes folder,
        # a second Hub's live library or an export with an unreadable receipt.
        manifest = target / MANIFEST_FILENAME
        if (local_file_stat(manifest) is None or local_file_stat(target / "MEMORY.md") is None
                or (target.name.casefold() == "memory" and (
                    (target.parent / "hub.sqlite3").exists() or is_markdown_memory_active(target.parent)
                ))):
            raise ValueError("--force requires a prior independent Markdown export")
        receipt, corrupt = read_json_dict_safe(manifest, backup_invalid=False, max_bytes=MAX_MANIFEST_BYTES)
        if (corrupt or not receipt or receipt.get("layout") != LAYOUT_VERSION
                or type(receipt.get("migrated_at_ms")) is not int or not isinstance(receipt.get("entries"), dict)):
            raise ValueError("Cannot verify the previous Markdown export")
    stat_result = target.lstat()
    return owner, (stat_result.st_dev, stat_result.st_ino)


def migrate_sqlite_to_markdown_memory(
    store: Any,
    *,
    output_dir: Path | str | None = None,
    dry_run: bool = False,
    force: bool = False,
    preserve_card_ids: bool = False,
) -> dict[str, Any]:
    """Losslessly migrate active shareable SQLite L3 memories/decisions/profiles into `plan-d-shallow` `memory/`.

    Strictly read-only against `hub.sqlite3` inside a single read snapshot. Excludes all `local_only`,
    Vault, deleted, expired, retracted, and evidence-withdrawn items. Deduplicates identical active
    decision statements (preferring project-scoped copies) and isolates superseded history under `archive/`.
    Workbench cutovers set preserve_card_ids to keep even identical records individually editable
    with their evidence, owner, scope and expiry. Their plan digest is for server-side comparison only.
    """
    if preserve_card_ids and force:
        raise ValueError("An in-place cutover cannot replace existing files")
    target_dir = (
        Path(output_dir).expanduser()
        if output_dir is not None
        else Path(store.data_dir).expanduser() / "memory"
    )
    source_root = Path(store.data_dir).expanduser()
    initial = _migration_location(source_root, target_dir, force=force)
    owner_target, _ = initial
    destination = target_dir.resolve()

    backup_dir: Path | None = None
    if not dry_run and not force and target_dir.exists() and any(target_dir.iterdir()):
        raise FileExistsError(
            f"Target memory directory already exists and is non-empty: {target_dir}. "
            "Choose a new directory for an independent export."
        )

    at_ms = now_ms()
    excluded_local_only = 0
    deduped_decisions = 0
    deduped_memories = 0
    deduped_ids: list[str] = []
    project_names: dict[str, str] = {}

    def project_slug(name: str) -> str | None:
        slug = _migrate_project_slug(name)
        if preserve_card_ids:
            normalized = name.strip().casefold()
            if (not slug and normalized not in {"global", ""}) or (
                slug and project_names.setdefault(slug, normalized) != normalized
            ):
                raise MarkdownConflictError("Ambiguous project scope in the original library")
        return slug

    snapshot_ctx = (
        store.read_snapshot() if hasattr(store, "read_snapshot") else store._tx(False)
    )
    with snapshot_ctx as conn:
        mem_cols = _table_columns(conn, "memories")
        prof_cols = _table_columns(conn, "project_profiles")
        dec_cols = _table_columns(conn, "decisions")
        mem_rev = "revision" if "revision" in mem_cols else "1 AS revision"
        dec_rev = "revision" if "revision" in dec_cols else "1 AS revision"
        dec_author = "curated_by" if "curated_by" in dec_cols else "'owner' AS curated_by"
        if preserve_card_ids:
            source_rows = sum(
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("memories", "decisions", "project_profiles", "user_profiles")
            )

        excluded_local_only += int(
            conn.execute(
                "SELECT COUNT(*) FROM memories WHERE deleted = 0 AND privacy_tier = 'local_only'"
            ).fetchone()[0]
        )
        excluded_local_only += int(
            conn.execute(
                "SELECT COUNT(*) FROM decisions WHERE privacy_tier = 'local_only'"
            ).fetchone()[0]
        )

        # 1. User profile (same snapshot, agent-visible only)
        user_prof = _load_user_profile_from_conn(conn)
        if user_prof and not _render_user_profile_body(user_prof, at_ms=at_ms, retain_expiry=True)[0]:
            user_prof = None

        # 2. Project profiles (agent-visible only + private parent_project scrubbed)
        raw_profiles = visible_profiles(
            conn,
            conn.execute("SELECT * FROM project_profiles ORDER BY project ASC").fetchall(),
        )
        has_parent_col = "parent_project" in prof_cols
        parent_candidates = {
            str(pr["parent_project"]).strip()
            for pr in raw_profiles
            if has_parent_col and pr["parent_project"] and str(pr["parent_project"]).strip()
        }
        hidden_parents = (
            withheld_project_refs(conn, parent_candidates) if parent_candidates else set()
        )
        profiles_by_slug: dict[str, dict[str, Any]] = {}
        for pr in raw_profiles:
            slug = project_slug(str(pr["project"]))
            if not slug:
                continue
            evs = [str(e) for e in json.loads(pr["evidence_ids_json"] or "[]") if str(e).strip()]
            raw_parent = (
                str(pr["parent_project"]).strip()
                if has_parent_col and pr["parent_project"]
                else None
            )
            parent_slug = (
                None
                if (not raw_parent or raw_parent in hidden_parents)
                else _migrate_project_slug(raw_parent)
            )
            profiles_by_slug[slug] = {
                "project": slug,
                "display_name": str(pr["display_name"] or slug).strip(),
                "parent_project": parent_slug,
                "summary": str(pr["summary"] or "").strip(),
                "repos": json.loads(pr["repos_json"] or "[]"),
                "domains": json.loads(pr["domains_json"] or "[]"),
                "status_pointers": json.loads(pr["status_pointers_json"] or "[]"),
                "tech_notes": json.loads(pr["tech_notes_json"] or "[]"),
                "evidence_ids": evs,
                "updated_at": pr["updated_at"],
                "owner": "updated_by" not in prof_cols or str(pr["updated_by"] or "").casefold() in {"owner", "manual"},
            }

        # 3. Active & pending-review shareable memories (schema-safe for pre-migration read-only DBs)
        sel_manual = "COALESCE(manual_edited, 0) AS manual_edited" if "manual_edited" in mem_cols else "0 AS manual_edited"
        sel_scope = "COALESCE(scope, 'global') AS scope" if "scope" in mem_cols else "'global' AS scope"
        sel_exp = "expires_at" if "expires_at" in mem_cols else "NULL AS expires_at"
        where_decayed = "AND COALESCE(decayed, 0) = 0" if "decayed" in mem_cols else ""
        where_exp = "AND (expires_at IS NULL OR expires_at > ?)" if "expires_at" in mem_cols else ""
        mem_params: tuple[Any, ...] = (at_ms,) if "expires_at" in mem_cols else ()

        mem_rows = conn.execute(
            f"""SELECT id, title, body, kind, project, origin, tags_json, privacy_tier, {mem_rev},
                       needs_review, {sel_manual}, {sel_scope}, {sel_exp}, created_at, updated_at
                FROM memories
                WHERE deleted = 0 AND privacy_tier IN ('shareable', 'redacted')
                  {where_decayed}
                  {where_exp}
                  AND {evidence_sql('memory', at_ms=at_ms)}
                ORDER BY manual_edited DESC, updated_at DESC, id ASC""",
            mem_params,
        ).fetchall()
        mem_evs_map: dict[str, list[str]] = defaultdict(list)
        if mem_rows:
            mids = [str(r["id"]) for r in mem_rows]
            for i in range(0, len(mids), 500):
                ch = mids[i : i + 500]
                ph = ",".join("?" for _ in ch)
                for mid, rid in conn.execute(
                    f"""SELECT me.memory_id, me.raw_id
                        FROM memory_evidence me
                        JOIN raw_events r ON r.id = me.raw_id
                        WHERE me.memory_id IN ({ph})
                          AND r.deleted = 0 AND r.privacy_tier IN ('shareable', 'redacted')
                          AND r.source != 'vault' COLLATE NOCASE AND r.source NOT LIKE 'vault.%'
                          AND (r.valid_until IS NULL OR r.valid_until > ?)
                        ORDER BY me.memory_id, me.raw_id""",
                    [*ch, at_ms],
                ).fetchall():
                    mem_evs_map[str(mid)].append(str(rid))

        # Respect voice lookup-only preload policy (inferred voice tasks stay searchable, not in MEMORY.md)
        voice_lookup_items = [
            {"id": str(r["id"]), "evidence_ids": mem_evs_map.get(str(r["id"]), [])}
            for r in mem_rows
        ]
        lookup_only_mem_ids = lookup_only_ids(conn, voice_lookup_items)

        # 4. Shareable decisions (active + superseded for archive; retracted excluded per visibility policy)
        dec_rows = conn.execute(
            f"""SELECT id, project, topic, statement, status, authority, valid_at, invalid_at,
                       superseded_by, privacy_tier, updated_at, {dec_author}, {dec_rev}
                FROM decisions
                WHERE privacy_tier IN ('shareable', 'redacted')
                  AND valid_at <= {int(at_ms)}
                  AND (status != 'active' OR invalid_at IS NULL OR invalid_at > {int(at_ms)})
                  AND {evidence_sql('decision', at_ms=at_ms)}
                ORDER BY CASE WHEN status = 'active' THEN 0 ELSE 1 END,
                         CASE WHEN lower(coalesce(project, 'global')) != 'global' THEN 0 ELSE 1 END,
                         valid_at DESC, id ASC"""
        ).fetchall()
        dec_evs_map: dict[str, list[str]] = defaultdict(list)
        if dec_rows:
            dids = [str(r["id"]) for r in dec_rows]
            for i in range(0, len(dids), 500):
                ch = dids[i : i + 500]
                ph = ",".join("?" for _ in ch)
                for did, rid in conn.execute(
                    f"""SELECT de.decision_id, de.raw_id
                        FROM decision_evidence de
                        JOIN raw_events r ON r.id = de.raw_id
                        WHERE de.decision_id IN ({ph})
                          AND r.deleted = 0 AND r.privacy_tier IN ('shareable', 'redacted')
                          AND r.source != 'vault' COLLATE NOCASE AND r.source NOT LIKE 'vault.%'
                          AND (r.valid_until IS NULL OR r.valid_until > ?)
                        ORDER BY de.decision_id, de.raw_id""",
                    [*ch, at_ms],
                ).fetchall():
                    dec_evs_map[str(did)].append(str(rid))

        voice_lookup_dec_items = [
            {"id": str(r["id"]), "evidence_ids": dec_evs_map.get(str(r["id"]), [])}
            for r in dec_rows
        ]
        lookup_only_dec_ids = lookup_only_ids(conn, voice_lookup_dec_items)

        # Keep the strictest linked tier and deadline even in zero-database startup context.
        linked: dict[str, tuple[str, int | None]] = {}
        if preserve_card_ids:
            profiles = [*profiles_by_slug.values(), *([user_prof] if user_prof else [])]
            references = {ref for group in (mem_evs_map, dec_evs_map) for refs in group.values() for ref in refs}
            references.update(ref for p in profiles for ref in p["evidence_ids"])
            linked = {
                row[0]: (row[1], row[2]) for row in conn.execute(
                    "SELECT r.id, r.privacy_tier, r.valid_until FROM json_each(?) x CROSS JOIN raw_events r WHERE r.id=x.value",
                    (json.dumps(sorted(references)),),
                )
            }
            held_profiles = lookup_only_ids(conn, [
                {"id": str(i), "evidence_ids": profile["evidence_ids"]} for i, profile in enumerate(profiles)
            ])
            for i, profile in enumerate(profiles):
                profile["preload_in_toc"] = str(i) not in held_profiles

        # Deduplicate active decisions ONLY on identical normalized statement (never by topic alone!).
        active_project_decs: dict[str, list[dict[str, Any]]] = defaultdict(list)
        active_global_decs: list[dict[str, Any]] = []
        pending_decs: list[dict[str, Any]] = []
        archived_decs: list[dict[str, Any]] = []
        seen_active_dec_stmts: set[str] = set()

        for dr in dec_rows:
            did = str(dr["id"])
            evs = list(dict.fromkeys(dec_evs_map.get(did, [])))
            if not evs:
                continue
            stmt = _sanitize_migrated_text(str(dr["statement"] or ""), preserve_spacing=preserve_card_ids)
            if not stmt:
                continue
            topic = _sanitize_migrated_text(str(dr["topic"] or "")) or "decision"
            proj_slug = project_slug(str(dr["project"] or ""))
            tier = str(dr["privacy_tier"] or "shareable").strip().lower()
            if tier not in {"shareable", "redacted"}:
                tier = "shareable"
            rec = {
                "id": did,
                "authority": str(dr["authority"] or "observed"),
                "project": proj_slug,
                "topic": topic,
                "statement": stmt,
                "status": str(dr["status"] or "active"),
                "as_of": _ms_to_date(dr["valid_at"] or dr["updated_at"]),
                "valid_at_ms": dr["valid_at"],
                "expires_at_ms": dr["invalid_at"] if dr["status"] == "active" else None,
                "author": "owner" if str(dr["curated_by"] or "").casefold() in {"owner", "manual"} else "migrated",
                "revision": dr["revision"],
                "updated_at": dr["updated_at"],
                "superseded_by": str(dr["superseded_by"]).strip() if dr["superseded_by"] else None,
                "privacy_tier": tier,
                "preload_in_toc": did not in lookup_only_dec_ids,
                "evidence_ids": evs,
            }
            if rec["status"] != "active":
                archived_decs.append(rec)
                continue
            if rec["authority"] != "user_confirmed":
                pending_decs.append(rec)
                continue
            if preserve_card_ids:
                active_global_decs.append(rec)
                continue
            stmt_norm = " ".join(stmt.casefold().split())
            if stmt_norm and stmt_norm in seen_active_dec_stmts:
                deduped_decisions += 1
                deduped_ids.append(did)
                continue
            if stmt_norm:
                seen_active_dec_stmts.add(stmt_norm)
            if proj_slug:
                active_project_decs[proj_slug].append(rec)
            else:
                active_global_decs.append(rec)

        # Scrub any private/withheld successor pointers on archived decisions inside the same snapshot.
        hide_withheld_successors(conn, archived_decs)

    # Bucket shareable memories: project memories fold into project README when project is set,
    # global memories become clean user/<slug>.md cards, pending-review keeps scope/project & status=needs_review.
    active_global_mems: list[dict[str, Any]] = []
    pending_mems: list[dict[str, Any]] = []
    project_mems: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_mem_keys: set[tuple[str, str, str]] = set()

    for mr in mem_rows:
        mid = str(mr["id"])
        evs = list(dict.fromkeys(mem_evs_map.get(mid, [])))
        if not evs:
            continue
        title = _sanitize_migrated_text(str(mr["title"] or ""))
        body = _sanitize_migrated_text(str(mr["body"] or ""), preserve_spacing=preserve_card_ids)
        if not title or not body:
            continue
        proj_slug = project_slug(str(mr["project"] or ""))
        if preserve_card_ids and mr["scope"] == "project" and not proj_slug:
            raise MarkdownConflictError("Missing project scope in the original library")
        scope = "project" if proj_slug else "global"
        norm_key = (proj_slug or "global", title, body)
        if not preserve_card_ids and int(mr["needs_review"] or 0) == 0:
            if norm_key in seen_mem_keys:
                deduped_memories += 1
                deduped_ids.append(mid)
                continue
            seen_mem_keys.add(norm_key)

        raw_tags = json.loads(mr["tags_json"] or "[]")
        tags = [
            _sanitize_migrated_text(str(t))
            for t in (raw_tags if isinstance(raw_tags, list) else [])
            if t is not None and _sanitize_migrated_text(str(t))
        ]
        exp_iso = _ms_to_date(mr["expires_at"]) if mr["expires_at"] else None
        tier = str(mr["privacy_tier"] or "shareable").strip().lower()
        if tier not in {"shareable", "redacted"}:
            tier = "shareable"
        rec = {
            "id": mid,
            "title": title,
            "body": body,
            "kind": "workflow" if mr["kind"] == "procedure" else str(mr["kind"] or "fact").strip().lower(),
            "scope": scope,
            "project": proj_slug,
            "as_of": _ms_to_date(mr["updated_at"] or mr["created_at"]),
            "expires_at": exp_iso,
            "expires_at_ms": mr["expires_at"],
            "revision": mr["revision"],
            "updated_at": mr["updated_at"],
            "tags": tags,
            "author": "owner" if (mr["origin"] == "manual" or mr["manual_edited"]) else "migrated",
            "needs_review": bool(mr["needs_review"]),
            "privacy_tier": tier,
            "preload_in_toc": mid not in lookup_only_mem_ids,
            "evidence_ids": evs,
        }
        if rec["needs_review"]:
            pending_mems.append(rec)
        elif proj_slug and not preserve_card_ids:
            project_mems[proj_slug].append(rec)
        else:
            active_global_mems.append(rec)

    all_project_slugs = sorted(
        set(profiles_by_slug.keys()) | set(active_project_decs.keys()) | set(project_mems.keys())
    )

    counts = {
        "user_profile": 1 if user_prof else 0,
        "global_memories": len(active_global_mems),
        "pending_review_memories": len(pending_mems),
        "projects": len(all_project_slugs),
        "project_decisions_folded": sum(len(v) for v in active_project_decs.values()),
        "project_memories_folded": sum(len(v) for v in project_mems.values()),
        "global_decisions": len(active_global_decs),
        "pending_review_decisions": len(pending_decs),
        "archived_decisions": len(archived_decs),
        "excluded_local_only": excluded_local_only,
        "deduped_decisions": deduped_decisions,
        "deduped_memories": deduped_memories,
    }

    plan: dict[str, Any] = {}
    if preserve_card_ids:
        all_records = [*active_global_mems, *pending_mems, *active_global_decs, *pending_decs, *archived_decs]
        for record in [*all_records, *profiles]:
            deadlines = [record["expires_at_ms"]] if record.get("expires_at_ms") else []
            for ref in record["evidence_ids"]:
                source_tier, source_end = linked[ref]
                if source_tier == "redacted":
                    record["privacy_tier"] = "redacted"
                if source_end is not None:
                    deadlines.append(source_end)
            if deadlines:
                record["expires_at_ms"] = min(deadlines)
                record["expires_at"] = _ms_to_date(record["expires_at_ms"])
        record_revisions = {record["id"]: record["revision"] for record in all_records}
        if len(record_revisions) != len(all_records):
            raise MarkdownConflictError("Duplicate card identifiers in the original library")
        counts["project_memories"] = sum(bool(m["project"]) for m in active_global_mems)
        counts["global_memories"] -= counts["project_memories"]
        counts["project_decisions"] = sum(bool(d["project"]) for d in active_global_decs)
        counts["global_decisions"] -= counts["project_decisions"]
        counts["source_rows"] = source_rows
        counts["cards"] = len(all_records) + counts["user_profile"] + counts["projects"]
        counts["left_in_place"] = source_rows - counts["cards"]
        plan["plan_sha256"] = _sha256_text(json.dumps(
            [counts, all_records, profiles_by_slug, user_prof,
             _render_user_profile_body(user_prof, at_ms=at_ms, retain_expiry=True) if user_prof else None],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ))
    elif owner_target:
        # The programmatic legacy mirror entry point still folds project cards.
        # Detect a concurrent edit there as well as on the interactive path.
        plan["plan_sha256"] = _sha256_text(json.dumps(
            [counts, active_global_mems, pending_mems, project_mems, active_global_decs,
             active_project_decs, pending_decs, archived_decs, profiles_by_slug, user_prof],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ))

    if dry_run:
        return {
            **plan,
            "ok": True,
            "dry_run": True,
            "output_dir": str(target_dir),
            "counts": counts,
        }

    # Build completely inside a private staging directory, verify lint, then atomically publish!
    target_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".memory-migrate-", dir=str(target_dir.parent)) as tmp_raw:
        stage_dir = Path(tmp_raw) / "memory"
        if stage_dir.exists() or stage_dir.is_symlink():
            raise FileExistsError("Expected an empty migration stage")
        ms = MarkdownMemoryStore(stage_dir)
        ms._migration_batch = (ms.load_manifest(), set())

        # 1. User profile
        migrated_mirror_rels: dict[str, dict[str, Any]] = {}
        if user_prof:
            up_body, up_summary = _render_user_profile_body(user_prof, at_ms=at_ms, retain_expiry=True)
            prof_evs = [str(e) for e in (user_prof.get("evidence_ids") or []) if str(e).strip()]
            if up_body:
                up_card = ms.upsert_card(
                    card_id="user_profile",
                    rel_path="user/profile.md",
                    title="个人画像" if preserve_card_ids else "User Profile",
                    body=up_body,
                    kind="user_profile",
                    scope="global",
                    summary=up_summary,
                    author=str(user_prof.get("updated_by") or "owner"),
                    evidence_ids=prof_evs,
                    privacy_tier=user_prof.get("privacy_tier", "shareable"),
                    expires_at_ms=user_prof.get("expires_at_ms"),
                    preload_in_toc=user_prof.get("preload_in_toc", True),
                    reindex=False,
                )
                up_rev = int(
                    hashlib.sha256(f"{up_body}\0{up_summary}\0{','.join(prof_evs)}".encode()).hexdigest()[:8],
                    16,
                )
                migrated_mirror_rels[up_card.rel_path] = {
                    "sqlite_mirror": True,
                    "sqlite_revision": up_rev,
                    "sqlite_mirror_sha256": up_card.sha256,
                    "manual_edited": False,
                }

        # 2. Global memories
        for rec in active_global_mems:
            gm_card = ms.upsert_card(
                card_id=rec["id"],
                title=rec["title"],
                body=rec["body"],
                kind=rec["kind"] if rec["kind"] in VALID_KINDS else "fact",
                scope=rec["scope"],
                project=rec["project"],
                status="active",
                as_of=rec["as_of"],
                expires_at=rec["expires_at"],
                expires_at_ms=rec["expires_at_ms"],
                tags=rec["tags"],
                author=rec["author"],
                evidence_ids=rec["evidence_ids"],
                privacy_tier=rec["privacy_tier"],
                preload_in_toc=rec["preload_in_toc"],
                reindex=False,
            )
            if rec["author"] == "migrated":
                migrated_mirror_rels[gm_card.rel_path] = {
                    "sqlite_mirror": True,
                    "sqlite_mirror_sha256": gm_card.sha256,
                    "manual_edited": False,
                }

        # 3. Pending review memories (preserve scope & project; excluded from MEMORY.md)
        for rec in pending_mems:
            ms.upsert_card(
                card_id=rec["id"],
                title=rec["title"],
                body=rec["body"],
                kind=rec["kind"] if rec["kind"] in VALID_KINDS else "fact",
                scope=rec["scope"],
                project=rec["project"],
                status="needs_review",
                as_of=rec["as_of"],
                expires_at=rec["expires_at"],
                expires_at_ms=rec["expires_at_ms"],
                tags=rec["tags"],
                author=rec["author"],
                evidence_ids=rec["evidence_ids"],
                privacy_tier=rec["privacy_tier"],
                preload_in_toc=False,
                reindex=False,
            )

        # 4. Canonical 1-hop Project READMEs (Profile + Project Decisions + Project Memories)
        for pslug in all_project_slugs:
            prof = profiles_by_slug.get(pslug) or {}
            pdecs = active_project_decs.get(pslug) or []
            pmems = project_mems.get(pslug) or []
            dec_lines = [
                f"**{d['topic']}** ({d['as_of']}): {_format_bullet_body(d['statement'])}"
                for d in pdecs
            ]
            rule_lines = [
                f"**{m['title']}** ({m['kind']}): {_format_bullet_body(m['body'])}"
                for m in pmems
            ]
            ev_union = list(
                dict.fromkeys(
                    [
                        *(prof.get("evidence_ids") or []),
                        *(e for d in pdecs for e in d["evidence_ids"]),
                        *(e for m in pmems for e in m["evidence_ids"]),
                    ]
                )
            )
            fallback_summary = (
                pdecs[0]["statement"]
                if pdecs
                else (pmems[0]["title"] if pmems else str(prof.get("display_name") or pslug))
            )
            summary = _sanitize_migrated_text(str(prof.get("summary") or fallback_summary))
            display = _sanitize_migrated_text(str(prof.get("display_name") or pslug)) or pslug
            sanitized_ptrs = [
                {
                    "label": _sanitize_migrated_text(str(sp.get("label") or "")),
                    "how_to_check": _sanitize_migrated_text(str(sp.get("how_to_check") or "")),
                }
                for sp in (prof.get("status_pointers") or [])
                if isinstance(sp, dict) and _sanitize_migrated_text(str(sp.get("label") or ""))
            ]
            proj_tier = (
                "redacted"
                if any(x.get("privacy_tier") == "redacted" for x in (*pdecs, *pmems))
                else "shareable"
            )
            proj_card = ms.upsert_project_readme(
                project=pslug,
                display_name=display,
                summary=summary or f"Project workspace for {display}.",
                parent_project=prof.get("parent_project"),
                repos=[_sanitize_migrated_text(str(r)) for r in (prof.get("repos") or [])],
                domains=[_sanitize_migrated_text(str(d)) for d in (prof.get("domains") or [])],
                status_pointers=sanitized_ptrs,
                decisions=dec_lines,
                rules=rule_lines,
                tech_notes=[_sanitize_migrated_text(str(n)) for n in (prof.get("tech_notes") or [])],
                evidence_ids=ev_union,
                privacy_tier=prof.get("privacy_tier", proj_tier),
                expires_at_ms=prof.get("expires_at_ms"),
                preload_in_toc=prof.get("preload_in_toc", True),
                author="owner" if preserve_card_ids and prof.get("owner") else "migrated",
                reindex=False,
            )
            pp_rev = int(
                hashlib.sha256(f"{display}\0{proj_card.body}\0{','.join(ev_union)}".encode()).hexdigest()[:8],
                16,
            )
            migrated_mirror_rels[proj_card.rel_path] = {
                "sqlite_mirror": True,
                "sqlite_revision": pp_rev,
                "sqlite_mirror_sha256": proj_card.sha256,
                "manual_edited": False,
                "folded_memory_ids": [m["id"] for m in pmems],
                "folded_decision_ids": [d["id"] for d in pdecs],
            }

        # 5. Keep unconfirmed assertions out of project summaries and agent context.
        for rec in [*active_global_decs, *pending_decs]:
            gd_card = ms.upsert_card(
                card_id=rec["id"],
                title=rec["topic"],
                body=rec["statement"],
                kind="decision",
                scope="project" if rec["project"] else "global",
                project=rec["project"],
                status="active" if rec["authority"] == "user_confirmed" else "needs_review",
                tags=[rec["authority"]],
                as_of=rec["as_of"],
                valid_at_ms=rec["valid_at_ms"],
                expires_at_ms=rec["expires_at_ms"],
                summary=_one_line(rec["statement"], 100),
                author=rec["author"],
                evidence_ids=rec["evidence_ids"],
                privacy_tier=rec["privacy_tier"],
                preload_in_toc=rec["preload_in_toc"],
                reindex=False,
            )
            migrated_mirror_rels[gd_card.rel_path] = {
                "sqlite_mirror": True,
                "sqlite_mirror_sha256": gd_card.sha256,
                "manual_edited": False,
            }

        # 6. Historical superseded decisions -> physically isolated in archive/
        for rec in archived_decs:
            st_val = rec["status"] if rec["status"] in INACTIVE_STATUSES else "archived"
            ms.upsert_card(
                card_id=rec["id"],
                title=f"{rec['project'] or 'global'}_{rec['topic']}",
                body=rec["statement"],
                kind="decision",
                scope="project" if rec["project"] else "global",
                project=rec["project"],
                status=st_val,
                as_of=rec["as_of"],
                valid_at_ms=rec["valid_at_ms"],
                superseded_by=rec["superseded_by"],
                summary=_one_line(rec["statement"], 100),
                author=rec["author"],
                evidence_ids=rec["evidence_ids"],
                privacy_tier=rec["privacy_tier"],
                preload_in_toc=False,
                reindex=False,
            )

        with ms._writer_lock():
            st_manifest = ms._migration_batch[0]
            ms._migration_batch = None
            st_manifest["migrated_at_ms"] = at_ms
            if deduped_ids:
                st_manifest["migrated_deduped_ids"] = list(dict.fromkeys(deduped_ids))[-5000:]
            if preserve_card_ids:
                entries = st_manifest["entries"]
                if len(entries) != counts["cards"] or not record_revisions.keys() <= {
                    ent["id"] for ent in entries.values()
                }:
                    raise MarkdownConflictError("The staged card identities do not match the original library")
                for ent in entries.values():
                    ent["file_native"] = True
                    ent["revision"] = record_revisions.get(ent["id"]) or 1
            else:
                for rel, meta_updates in migrated_mirror_rels.items():
                    ent = st_manifest.get("entries", {}).get(rel)
                    if isinstance(ent, dict):
                        ent.update(meta_updates)
            ms._save_manifest(st_manifest)
            ms._reindex_toc_locked(st_manifest)
        l0_path = None if getattr(store, "in_memory", False) else Path(store.db_path)
        lint_res = ms.lint(l0_db_path=l0_path)
        if not lint_res["ok"]:
            raise RuntimeError(f"Migrated Markdown memory failed strict lint: {lint_res['errors']}")

        # Coordinate lock and rollback-safe swap when replacing an existing directory.
        def _verify_location() -> None:
            if (target_dir.resolve() != destination
                    or _migration_location(source_root, target_dir, force=force) != initial):
                raise FileExistsError("Target changed during migration")

        def _swap_into_place() -> None:
            nonlocal backup_dir
            if target_dir.is_symlink() or (target_dir.exists() and not target_dir.is_dir()):
                raise FileExistsError("Target memory path changed during migration")
            if not force:
                # A same-volume rename cannot overwrite a non-empty directory, even if
                # a writer creates a file immediately after the initial preflight.
                stage_dir.rename(target_dir)
                return
            non_lock_items = (
                [p for p in target_dir.iterdir() if p.name != LOCK_FILENAME]
                if target_dir.exists()
                else []
            )
            if non_lock_items:
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                b_root = Path(store.data_dir).expanduser() / "backups"
                if b_root.is_symlink():
                    raise ValueError("Symlinked backup directories are forbidden")
                b_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                if b_root.is_symlink() or b_root.stat().st_dev != target_dir.stat().st_dev:
                    raise ValueError("Backup and export must be on the same local volume")
                cand = b_root / f"memory-pre-migrate-{stamp}"
                n = 2
                while cand.exists() or cand.is_symlink():
                    cand = b_root / f"memory-pre-migrate-{stamp}-{n}"
                    n += 1
                _verify_location()
                target_dir.rename(cand)
                backup_dir = cand
            elif target_dir.exists():
                lock_f = target_dir / LOCK_FILENAME
                if lock_f.exists() and not lock_f.is_symlink():
                    with contextlib.suppress(OSError):
                        lock_f.unlink()
                target_dir.rmdir()
            try:
                stage_dir.rename(target_dir)
            except BaseException:
                if backup_dir is not None:
                    try:
                        if target_dir.exists() or target_dir.is_symlink() or target_dir.resolve() != destination:
                            raise FileExistsError("Export location changed during rollback")
                        backup_dir.rename(target_dir)
                    except OSError as exc:
                        raise MarkdownConflictError(
                            f"Export interrupted. Previous files preserved in {backup_dir}"
                        ) from exc
                raise

        with contextlib.ExitStack() as stack:
            # Serialize cutover with writers in other processes. A legacy edit
            # during staging invalidates the preview instead of being lost.
            if owner_target and not getattr(store, "in_memory", False):
                db = Path(store.db_path).absolute()
                if db.is_symlink() or not db.is_file():
                    raise ValueError("The original library database is unavailable")
                fence = stack.enter_context(contextlib.closing(sqlite3.connect(
                    db.as_uri() + "?mode=rw", uri=True, timeout=1, isolation_level=None,
                )))
                try:
                    fence.execute("BEGIN IMMEDIATE")
                except sqlite3.Error as exc:
                    raise MarkdownConflictError("Library busy, retry migration") from exc
                fresh = migrate_sqlite_to_markdown_memory(store, dry_run=True, preserve_card_ids=preserve_card_ids)
                if fresh["plan_sha256"] != plan["plan_sha256"]:
                    raise MarkdownConflictError("Library changed during migration")
            _verify_location()
            if owner_target:
                stack.enter_context(publishing_markdown_owner(store.data_dir, stage=stage_dir))
            if force and target_dir.is_dir():
                t_lock = target_dir / LOCK_FILENAME
                if t_lock.is_symlink():
                    raise ValueError(f"Symlinked lock file inside target memory directory: {t_lock}")
                with exclusive_file_lock(t_lock):
                    _verify_location()
                    _swap_into_place()
            else:
                _swap_into_place()
        _invalidate_root_scan_cache(target_dir.resolve())

    return {
        **plan,
        "ok": True,
        "dry_run": False,
        "output_dir": str(target_dir),
        "backup_dir": str(backup_dir) if backup_dir else None,
        "counts": counts,
        "lint": lint_res,
    }


def _path_size_bytes(path: Path) -> tuple[int, int]:
    """Return `(file_count, total_bytes)` without following symlinks."""
    if path.is_symlink():
        return 0, 0
    if path.is_file():
        try:
            return 1, path.stat().st_size
        except OSError:
            return 1, 0
    if not path.is_dir():
        return 0, 0
    files = 0
    total = 0
    for p in path.rglob("*"):
        if p.is_symlink() or not p.is_file():
            continue
        files += 1
        with contextlib.suppress(OSError):
            total += p.stat().st_size
    return files, total


_KC_SIDECAR_SUFFIXES = ("", "-wal", "-shm", "-journal")
_KC_EMPTY_TABLES = ("knowledge_cards", "knowledge_items", "knowledge_links")


def _kc_tables_are_empty(con: sqlite3.Connection) -> bool:
    """Return True strictly when `knowledge_cards` exists and all knowledge tables have 0 rows."""
    tables = {
        str(r[0])
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "knowledge_cards" not in tables:
        return False
    for tbl in _KC_EMPTY_TABLES:
        if tbl in tables and int(con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]) > 0:
            return False
    return True


def _inspect_empty_knowledge_cards_db_ro(db_path: Path) -> tuple[bool, str]:
    """Read-only check for dry-run cleanup: fail closed on active WAL/SHM/journal or non-empty tables."""
    journal_p = db_path.parent / f"{db_path.name}-journal"
    wal_p = db_path.parent / f"{db_path.name}-wal"
    shm_p = db_path.parent / f"{db_path.name}-shm"
    if journal_p.exists() or shm_p.exists():
        return False, "active_wal_or_journal"
    if wal_p.exists():
        try:
            if wal_p.stat().st_size > 0:
                return False, "active_wal_or_journal"
        except OSError:
            return False, "active_wal_or_journal"
    uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.5)
        try:
            if not _kc_tables_are_empty(con):
                return False, "non_empty_or_unreadable"
            return True, "empty"
        finally:
            con.close()
    except sqlite3.Error:
        return False, "non_empty_or_unreadable"


def _lock_empty_knowledge_cards_db(db_path: Path) -> tuple[sqlite3.Connection | None, str]:
    """Checkpoint WAL, acquire EXCLUSIVE lock, and re-verify 0 rows across all knowledge tables.

    Caller owns closing the returned connection when non-None.
    """
    journal_p = db_path.parent / f"{db_path.name}-journal"
    wal_p = db_path.parent / f"{db_path.name}-wal"
    if journal_p.exists():
        return None, "active_wal_or_journal"
    uri = f"{db_path.resolve().as_uri()}?mode=rw"
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=0.5, isolation_level=None)
        chk = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if chk is not None and int(chk[0]) != 0:
            con.close()
            return None, "db_busy_or_active_wal"
        con.execute("BEGIN EXCLUSIVE")
        if journal_p.exists():
            con.execute("ROLLBACK")
            con.close()
            return None, "active_wal_or_journal"
        if wal_p.exists():
            try:
                if wal_p.stat().st_size > 0:
                    con.execute("ROLLBACK")
                    con.close()
                    return None, "db_busy_or_active_wal"
            except OSError:
                con.execute("ROLLBACK")
                con.close()
                return None, "db_busy_or_active_wal"
        if not _kc_tables_are_empty(con):
            con.execute("ROLLBACK")
            con.close()
            return None, "non_empty_or_unreadable"
        return con, "empty"
    except sqlite3.OperationalError:
        if con is not None:
            with contextlib.suppress(sqlite3.Error):
                con.execute("ROLLBACK")
            with contextlib.suppress(sqlite3.Error):
                con.close()
        return None, "db_busy_or_active_wal"
    except sqlite3.Error:
        if con is not None:
            with contextlib.suppress(sqlite3.Error):
                con.execute("ROLLBACK")
            with contextlib.suppress(sqlite3.Error):
                con.close()
        return None, "non_empty_or_unreadable"


def _close_kc_lock(con: sqlite3.Connection | None) -> None:
    if con is None:
        return
    with contextlib.suppress(sqlite3.Error):
        con.execute("ROLLBACK")
    with contextlib.suppress(sqlite3.Error):
        con.close()


def cleanup_legacy_artifacts(
    data_dir: Path | str,
    *,
    dry_run: bool = True,
    check_l0: bool = True,
) -> dict[str, Any]:
    """Safely archive & remove deprecated dual-projection `markdown/` and empty `knowledge_cards.sqlite3`.

    Fail-closed prerequisites:
    - `<data_dir>` and `<data_dir>/memory/` MUST exist (non-symlink) and pass strict `lint()`.
    - When `check_l0=True`, `<data_dir>/hub.sqlite3` MUST exist (non-symlink) and pass L0 provenance lint.
    - Never touches `hub.sqlite3`, `raw/`, `blobs/`, `vault/`, `memory/`, or non-empty/busy `knowledge_cards.sqlite3`.
    - Moves removed artifacts into `<data_dir>/backups/legacy-cleanup-<timestamp>/` with rollback on partial failure.
    """
    root = Path(data_dir).expanduser()
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"Invalid Hub data directory: {root}")
    mem_dir = root / "memory"
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        raise ValueError(f"Markdown-First memory directory is not initialized: {mem_dir}")

    ms = MarkdownMemoryStore(mem_dir)
    db_path = root / "hub.sqlite3"
    if check_l0:
        if db_path.is_symlink():
            raise ValueError(f"Symlinked L0 database is forbidden: {db_path}")
        l0_check: Path | None = db_path
    else:
        l0_check = None
    lint_res = ms.lint(l0_db_path=l0_check)
    if not lint_res["ok"]:
        raise RuntimeError(
            f"Refusing legacy cleanup because memory/ failed lint: {lint_res['errors']}"
        )

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    legacy_md = root / "markdown"
    if legacy_md.is_symlink():
        skipped.append({"path": str(legacy_md), "reason": "symlink_refused"})
    elif legacy_md.is_dir():
        f_cnt, b_cnt = _path_size_bytes(legacy_md)
        candidates.append(
            {
                "kind": "legacy_markdown_projection",
                "path": str(legacy_md),
                "files": f_cnt,
                "bytes": b_cnt,
            }
        )

    kc_db = root / "knowledge_cards.sqlite3"
    kc_sidecars = [root / f"knowledge_cards.sqlite3{s}" for s in _KC_SIDECAR_SUFFIXES]
    kc_con: sqlite3.Connection | None = None
    try:
        if any(p.is_symlink() for p in kc_sidecars):
            skipped.append({"path": str(kc_db), "reason": "symlink_refused"})
        elif kc_db.is_file():
            if dry_run:
                is_empty, reason = _inspect_empty_knowledge_cards_db_ro(kc_db)
            else:
                kc_con, reason = _lock_empty_knowledge_cards_db(kc_db)
                is_empty = kc_con is not None
            if is_empty:
                for suffix in ("", "-wal", "-shm"):
                    p = root / f"knowledge_cards.sqlite3{suffix}"
                    if p.is_file() and not p.is_symlink():
                        f_cnt, b_cnt = _path_size_bytes(p)
                        candidates.append(
                            {
                                "kind": "empty_knowledge_cards_db",
                                "path": str(p),
                                "files": f_cnt,
                                "bytes": b_cnt,
                            }
                        )
            else:
                skipped.append({"path": str(kc_db), "reason": reason})

        total_bytes = sum(int(c["bytes"]) for c in candidates)
        total_files = sum(int(c["files"]) for c in candidates)

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "backup_dir": None,
                "candidates": candidates,
                "skipped": skipped,
                "reclaimable_files": total_files,
                "reclaimable_bytes": total_bytes,
                "lint": lint_res,
            }

        if not candidates:
            return {
                "ok": True,
                "dry_run": False,
                "backup_dir": None,
                "moved": [],
                "skipped": skipped,
                "reclaimed_files": 0,
                "reclaimed_bytes": 0,
                "lint": lint_res,
            }

        b_root = root / "backups"
        if b_root.is_symlink():
            raise ValueError(f"Symlinked backups directory is forbidden: {b_root}")
        if b_root.exists() and not b_root.is_dir():
            raise ValueError(f"Backups path exists and is not a directory: {b_root}")
        b_root.mkdir(parents=True, exist_ok=True, mode=0o700)

        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_dir: Path | None = None
        for n in range(1, 1000):
            suffix = "" if n == 1 else f"-{n}"
            cand = b_root / f"legacy-cleanup-{stamp}{suffix}"
            if cand.is_symlink():
                continue
            try:
                cand.mkdir(parents=False, exist_ok=False, mode=0o700)
                backup_dir = cand
                break
            except FileExistsError:
                continue
        if backup_dir is None:
            raise RuntimeError("Unable to allocate unique legacy cleanup backup directory")

        moved: list[dict[str, Any]] = []
        moved_pairs: list[tuple[Path, Path]] = []
        try:
            for item in candidates:
                src = Path(item["path"])
                if src.is_symlink() or not src.exists():
                    continue
                dst = backup_dir / src.name
                shutil.move(str(src), str(dst))
                moved_pairs.append((src, dst))
                moved.append({**item, "backup_path": str(dst)})
                # Release EXCLUSIVE lock right after moving the main SQLite file so
                # sidecar cleanup runs against the detached file descriptor.
                if kc_con is not None and src == kc_db:
                    _close_kc_lock(kc_con)
                    kc_con = None
        except Exception:
            _close_kc_lock(kc_con)
            kc_con = None
            for src, dst in reversed(moved_pairs):
                if dst.exists() and not src.exists():
                    with contextlib.suppress(Exception):
                        shutil.move(str(dst), str(src))
            with contextlib.suppress(OSError):
                backup_dir.rmdir()
            raise

        if not moved:
            with contextlib.suppress(OSError):
                backup_dir.rmdir()
            backup_dir = None

        return {
            "ok": True,
            "dry_run": False,
            "backup_dir": str(backup_dir) if backup_dir else None,
            "moved": moved,
            "skipped": skipped,
            "reclaimed_files": sum(int(m["files"]) for m in moved),
            "reclaimed_bytes": sum(int(m["bytes"]) for m in moved),
            "lint": lint_res,
        }
    finally:
        _close_kc_lock(kc_con)
