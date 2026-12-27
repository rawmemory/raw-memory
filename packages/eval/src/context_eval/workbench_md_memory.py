"""Workbench Pure-Markdown Memory API Router (Phase 2 · REC-306).

Exposes direct read/write/edit/archive/delete/reindex/reveal endpoints over
`<data_dir>/memory/` (`plan-d-shallow`) for the Desktop Workbench (`Raw Memory.app`).
All mutations enforce `expected_sha256` optimistic concurrency (`409`), secret firewall,
raw `ev_...` hygiene, L0 privacy validation, symlink blocking, and loopback-only security.
"""

from __future__ import annotations

import contextlib
import datetime
import os
import platform
import sqlite3
import stat
import subprocess
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from context_hub.evidence_visibility import (
    _visible_evidence_ids,
    has_private_evidence,
    ordinary_source,
)
from context_hub.md_memory import (
    ARCHIVE_DIR,
    MAX_MARKDOWN_CARD_BYTES,
    MEMORY_TOC_MAX_LINES,
    VALID_KINDS,
    MarkdownCard,
    MarkdownConflictError,
    MarkdownFileReadError,
    MarkdownMemoryStore,
    read_regular_text_bounded,
)
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.memory_layout import markdown_memory_unavailable, markdown_withdrawal_pending
from context_hub.privacy import redact_sensitive_text
from context_hub.store import HubStore

from .workbench_legacy_notes import register_legacy_notes
from .workbench_md_migration import register_memory_migration


class MdCardCreateIn(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=32_000)
    kind: str = Field(default="preference", max_length=32)
    project: str | None = Field(default=None, max_length=120)
    status: Literal["active", "needs_review"] = "active"
    summary: str | None = Field(default=None, max_length=240)
    tags: list[str] = Field(default_factory=list)
    expires_at: str | None = Field(default=None, max_length=20)
    evidence_ids: list[str] = Field(default_factory=list)
    supersedes: str | None = Field(default=None, max_length=120)
    expected_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class MdCardUpdateIn(BaseModel):
    card_id: str | None = Field(default=None, max_length=120)
    rel_path: str | None = Field(default=None, max_length=240)
    title: str = Field(..., min_length=1, max_length=200)
    body: str = Field(..., min_length=1, max_length=32_000)
    kind: str | None = Field(default=None, max_length=32)
    project: str | None = Field(default=None, max_length=120)
    status: Literal["active", "needs_review", "archived", "superseded", "retracted"] | None = None
    summary: str | None = Field(default=None, max_length=240)
    tags: list[str] | None = None
    expires_at: str | None = Field(default="__unset__", max_length=20)
    expected_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class MdCardArchiveIn(BaseModel):
    card_id_or_path: str = Field(..., min_length=1, max_length=240)
    status: Literal["archived", "retracted", "superseded"] = "archived"
    reason: str | None = Field(default=None, max_length=400)
    expected_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class MdCardDeleteIn(BaseModel):
    card_id_or_path: str = Field(..., min_length=1, max_length=240)
    expected_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class MdRevealIn(BaseModel):
    rel_path: str | None = Field(default=None, max_length=240)
    mode: Literal["finder", "editor"] = "finder"


def md_memory_dir_signature(root: Path) -> tuple[bool, int, int, int, int, int, int]:
    """Lightweight stat signature over `<data_dir>/memory/` for read-cache invalidation."""
    if not is_markdown_memory_active(root):
        return (False, 0, 0, 0, 0, 0, 0)
    mem_dir = memory_root_dir(root)
    toc_m, toc_s = 0, 0
    man_m, man_s = 0, 0
    max_m, cnt = 0, 0
    with contextlib.suppress(OSError):
        st = (mem_dir / "MEMORY.md").lstat()
        toc_m, toc_s = int(st.st_mtime_ns), int(st.st_size)
    with contextlib.suppress(OSError):
        st = (mem_dir / ".raw-memory-manifest.json").lstat()
        man_m, man_s = int(st.st_mtime_ns), int(st.st_size)
    for sub in ("user", "projects", "decisions", ARCHIVE_DIR):
        sub_dir = mem_dir / sub
        if not sub_dir.is_dir() or sub_dir.is_symlink():
            continue
        with contextlib.suppress(OSError):
            for p in sub_dir.rglob("*.md"):
                if p.is_symlink():
                    continue
                st = p.lstat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                cnt += 1
                m_ns = int(st.st_mtime_ns)
                if m_ns > max_m:
                    max_m = m_ns
    return (True, toc_m, toc_s, man_m, man_s, max_m, cnt)


def md_card_timestamp_ms(card: MarkdownCard, mem_root: Path | None = None) -> int:
    """Resolve a Markdown card's update timestamp in epoch milliseconds."""
    raw_upd = (card.updated_at or "").strip()
    if raw_upd:
        with contextlib.suppress(ValueError):
            dt = datetime.datetime.fromisoformat(raw_upd.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.UTC)
            return int(dt.timestamp() * 1000)
    raw_asof = (card.as_of or "").strip()
    if raw_asof:
        with contextlib.suppress(ValueError):
            d = datetime.date.fromisoformat(raw_asof[:10])
            dt = datetime.datetime(d.year, d.month, d.day, tzinfo=datetime.UTC)
            return int(dt.timestamp() * 1000)
    if mem_root is not None:
        with contextlib.suppress(OSError):
            st = (mem_root / card.rel_path).lstat()
            return int(st.st_mtime * 1000)
    return 0


def mirror_to_markdown_store(
    store: HubStore,
    root: Path,
    *,
    title: str,
    body: str,
    kind: str,
    card_id: str | None = None,
    project: str | None = None,
    privacy_tier: str = "shareable",
    tags: list[str] | None = None,
    evidence_ids: list[str] | None = None,
    expires_at_ms: int | None = None,
    author: str = "owner",
) -> dict[str, Any] | None:
    """Mirror a shareable/redacted owner-promoted memory or decision into MarkdownMemoryStore when active."""
    if not is_markdown_memory_active(root):
        return None
    tier = (privacy_tier or "local_only").strip().lower()
    if tier not in {"shareable", "redacted"}:
        return None
    clean_evs = [str(e).strip() for e in (evidence_ids or []) if str(e).strip()]
    if clean_evs:
        with store._tx(False) as conn:
            if has_private_evidence(conn, clean_evs):
                return None

    kind_map = {
        "procedure": "workflow",
        "entity": "fact",
        "episode_note": "fact",
    }
    raw_kind = (kind or "fact").strip().lower()
    norm_kind = kind_map.get(raw_kind, raw_kind)
    if norm_kind not in VALID_KINDS:
        norm_kind = "manual"

    norm_proj: str | None = None
    raw_proj = (project or "").strip()
    if raw_proj and raw_proj.lower() not in {"global", "none", "null", "unassigned"}:
        resolved = store.project_resolver.resolve_scope(raw_proj)
        norm_proj = (resolved or raw_proj).strip() or None

    exp_iso: str | None = None
    if expires_at_ms is not None and int(expires_at_ms) > 0:
        with contextlib.suppress(OSError, OverflowError, ValueError):
            exp_iso = (
                datetime.datetime.fromtimestamp(int(expires_at_ms) / 1000.0, tz=datetime.UTC)
                .date()
                .isoformat()
            )

    try:
        ms = MarkdownMemoryStore(memory_root_dir(root))
        card = ms.upsert_card(
            title=title,
            body=body,
            kind=norm_kind,
            scope="project" if norm_proj else "global",
            project=norm_proj,
            status="active",
            expires_at=exp_iso,
            tags=list(tags or []),
            author=author or "owner",
            evidence_ids=clean_evs,
            privacy_tier=tier,
            card_id=card_id,
            reindex=True,
        )
        return card.to_dict()
    except (ValueError, OSError):
        return None


def _validate_iso_date_opt(value: str | None, *, allow_unset: bool = False) -> str | None:
    if value is None:
        return None
    if allow_unset and value == "__unset__":
        return "__unset__"
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.date.fromisoformat(cleaned[:10])
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid expires_at date {value!r}; expected ISO YYYY-MM-DD",
        ) from exc
    if cleaned != parsed.isoformat():
        raise HTTPException(
            status_code=400,
            detail=f"Invalid expires_at date {value!r}; expected ISO YYYY-MM-DD",
        )
    return parsed.isoformat()


def _resolve_evidence_summaries(
    store: HubStore, evidence_ids: list[str], *, expand: str | None = None,
) -> list[dict[str, Any]]:
    if not evidence_ids:
        return []
    out: list[dict[str, Any]] = []
    with store._tx(False) as conn:
        allowed = _visible_evidence_ids(conn, set(evidence_ids[:12]))
        for eid in evidence_ids[:12]:
            row = conn.execute(
                "SELECT id, source, kind, actor, title, body_text, body_blob_sha256, t_start, privacy_tier, project, deleted "
                "FROM raw_events WHERE id = ?",
                (eid,),
            ).fetchone()
            if row is None:
                out.append({"id": eid, "missing": True})
                continue
            src = str(row["source"] or "")
            tier = str(row["privacy_tier"] or "local_only")
            is_deleted = bool(row["deleted"])
            if is_deleted:
                out.append({"id": str(row["id"]), "deleted": True})
                continue
            if eid not in allowed or not ordinary_source(src) or tier not in {"shareable", "redacted"}:
                out.append({"id": str(row["id"]), "restricted": True})
                continue
            safe_title, _ = redact_sensitive_text(str(row["title"] or ""))
            expanded = expand == eid
            source = str(row["body_text"] or "")
            if expanded and row["body_blob_sha256"]:
                full = store.blobs.verify_blob_text(row["body_blob_sha256"])
                if full is None:
                    out.append({"id": eid, "missing": True})
                    continue
                source = full
            limit = 12_000 if expanded else 280
            safe_snip_full, _ = redact_sensitive_text(source[:limit + 1024])
            safe_snip = safe_snip_full[:limit]
            out.append(
                {
                    "id": str(row["id"]),
                    "source": src,
                    "kind": str(row["kind"] or ""),
                    "actor": str(row["actor"] or ""),
                    "title": safe_title,
                    "snippet": safe_snip,
                    "expanded": expanded,
                    "truncated": bool((row["body_blob_sha256"] and not expanded)
                                      or len(source) > limit + 1024 or len(safe_snip_full) > limit),
                    "t_start": row["t_start"],
                    "privacy_tier": tier,
                    "project": row["project"],
                    "deleted": False,
                }
            )
    return out


def _validate_reveal_target(mem_root: Path, target: Path, *, expect_file: bool) -> Path:
    """Verify `target` and every parent under `mem_root` via lstat (no symlinks, strict containment)."""
    try:
        root_st = mem_root.lstat()
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=404, detail=f"Memory directory does not exist yet: {mem_root}"
        ) from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid memory directory: {exc}") from exc
    if stat.S_ISLNK(root_st.st_mode):
        raise HTTPException(status_code=400, detail=f"Symlinked memory directory is forbidden: {mem_root}")
    if not stat.S_ISDIR(root_st.st_mode):
        raise HTTPException(status_code=400, detail=f"Memory path is not a directory: {mem_root}")

    try:
        resolved_root = mem_root.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(status_code=404, detail=f"Memory directory unavailable: {mem_root}") from exc

    try:
        rel = target.relative_to(mem_root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Target escapes memory root") from exc

    cur = mem_root
    parts = rel.parts
    for idx, part in enumerate(parts):
        cur = cur / part
        try:
            st = cur.lstat()
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"File not found: {rel.as_posix()}") from exc
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Unable to inspect path: {exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise HTTPException(
                status_code=400,
                detail=f"Symlink component forbidden inside memory/: {rel.as_posix()}",
            )
        is_leaf = idx == len(parts) - 1
        if not is_leaf and not stat.S_ISDIR(st.st_mode):
            raise HTTPException(
                status_code=400,
                detail=f"Non-directory parent forbidden inside memory/: {rel.as_posix()}",
            )
        if is_leaf:
            if expect_file and not stat.S_ISREG(st.st_mode):
                raise HTTPException(
                    status_code=400,
                    detail=f"Non-regular file forbidden inside memory/: {rel.as_posix()}",
                )
            if not expect_file and not stat.S_ISDIR(st.st_mode):
                raise HTTPException(
                    status_code=400,
                    detail=f"Expected directory inside memory/: {rel.as_posix()}",
                )

    try:
        resolved_target = target.resolve(strict=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"File not found: {rel.as_posix()}") from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"Unable to resolve target: {exc}") from exc

    if not resolved_target.is_relative_to(resolved_root):
        raise HTTPException(status_code=400, detail="Resolved path escapes memory root")
    if str(resolved_target).startswith("-"):
        raise HTTPException(status_code=400, detail="Unsafe reveal path")
    return resolved_target


def build_md_memory_router(*, store: HubStore, root: Path) -> APIRouter:
    """Create the Pure-Markdown Memory (`plan-d-shallow`) APIRouter."""
    router = APIRouter(tags=["md-memory"])
    root_path = Path(root).expanduser()
    register_memory_migration(router, store=store, root=root_path)
    may_have_legacy_notes = register_legacy_notes(router, store=store, root=root_path)

    def _offline_index() -> dict[str, Any]:
        return {
            "enabled": True,
            "unavailable": True,
            "reason": "memory_unavailable",
            "migration_available": False,
            "layout": "plan-d-shallow",
            "root": str(memory_root_dir(root_path)),
            "memory_md": "",
            "memory_md_lines": 0,
            "memory_md_cap": MEMORY_TOC_MAX_LINES,
            "active_cards": 0,
            "archived_cards": 0,
            "pending_review": 0,
            "lint": None,
            "groups": {"user": [], "projects": [], "decisions": [], "archive": []},
            "counts": {"active": 0, "archived": 0, "pending_review": 0, "projects": 0},
        }

    def _unavailable() -> bool:
        if markdown_memory_unavailable(root_path):
            return True
        if not markdown_withdrawal_pending(root_path):
            return False
        if not store.read_only:
            from context_hub.evidence_withdrawal import flush_updates

            try:
                flush_updates(store)
            except (OSError, ValueError, sqlite3.Error):
                return True
        return markdown_withdrawal_pending(root_path) or markdown_memory_unavailable(root_path)

    def _store(*, probe: bool = False) -> MarkdownMemoryStore:
        if _unavailable():
            raise HTTPException(status_code=409, detail="记忆目录暂不可用。请恢复原来的 memory 文件夹及其中的索引文件，再重试。")
        try:
            if not probe and not is_markdown_memory_active(root_path):
                raise HTTPException(status_code=409, detail="请先将现有记忆迁移到 Markdown。")
            return MarkdownMemoryStore(memory_root_dir(root_path))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/api/v2/md-memory/status")
    def md_memory_status(
        check_l0: bool = Query(default=False), health_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        unavailable = _unavailable()
        if health_only:
            # Returning to the window must not lint and parse the whole library.
            return {
                "enabled": is_markdown_memory_active(root_path),
                "unavailable": unavailable,
                "root": str(memory_root_dir(root_path)),
                **({"reason": "memory_unavailable"} if unavailable else {}),
            }
        if unavailable:
            return _offline_index()
        ms = _store(probe=True)
        enabled = is_markdown_memory_active(root_path)
        if not enabled:
            return {
                "enabled": False,
                "layout": "plan-d-shallow",
                "root": str(ms.root),
                "memory_md_lines": 0,
                "memory_md_cap": MEMORY_TOC_MAX_LINES,
                "active_cards": 0,
                "archived_cards": 0,
                "pending_review": 0,
                "lint": None,
            }
        l0_path = (
            Path(store.db_path)
            if (check_l0 and not getattr(store, "in_memory", False) and Path(store.db_path).is_file())
            else None
        )
        lint_res = ms.lint(l0_db_path=l0_path)
        pending = len(ms.list_cards(status="needs_review"))
        return {
            "enabled": True,
            "layout": "plan-d-shallow",
            "root": str(ms.root),
            "memory_md_lines": lint_res.get("memory_md_lines", 0),
            "memory_md_cap": MEMORY_TOC_MAX_LINES,
            "active_cards": lint_res.get("active_cards", 0),
            "archived_cards": lint_res.get("archived_cards", 0),
            "pending_review": pending,
            "lint": lint_res,
        }

    @router.get("/api/v2/md-memory/index")
    def md_memory_index(include_archived: bool = Query(default=True)) -> dict[str, Any]:
        if _unavailable():
            return _offline_index()
        enabled = is_markdown_memory_active(root_path)
        if not enabled:
            return {
                "enabled": False,
                "migration_available": not store.in_memory and not store.read_only,
                "root": str(memory_root_dir(root_path)),
                "memory_md": "",
                "memory_md_lines": 0,
                "groups": {"user": [], "projects": [], "decisions": [], "archive": []},
                "counts": {"active": 0, "archived": 0, "pending_review": 0, "projects": 0},
            }
        ms = _store()
        try:
            toc_text = read_regular_text_bounded(
                ms.toc_path,
                root=ms.root,
                max_bytes=MAX_MARKDOWN_CARD_BYTES,
                encoding="utf-8",
                errors="replace",
            )
        except (FileNotFoundError, MarkdownFileReadError):
            toc_text = ms.render_memory_toc()
        try:
            cards = ms.list_cards(include_archived=include_archived, include_expired=True, include_unbound=True)
        except ValueError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        groups: dict[str, list[dict[str, Any]]] = {
            "user": [],
            "projects": [],
            "decisions": [],
            "archive": [],
        }
        active_cnt = 0
        archived_cnt = 0
        pending_cnt = 0
        proj_cnt = 0
        cited = {ref for c in cards for ref in c.evidence_ids}
        with store._tx(False) as conn:
            eligible = _visible_evidence_ids(conn, cited) if cited else set()
            review_available = not (store.in_memory or store.read_only) and may_have_legacy_notes(conn, ms)
        for c in cards:
            restricted = c.binding_missing or not set(c.evidence_ids).issubset(eligible)
            active = c.status == "active" and c.available() and not restricted
            item = {
                "id": c.id,
                "rel_path": c.rel_path,
                "title": c.title,
                "summary": c.summary,
                "kind": c.kind,
                "scope": c.scope,
                "project": c.project,
                "status": c.status,
                "as_of": c.as_of,
                "updated_at": c.updated_at,
                "tags": list(c.tags),
                "author": c.author,
                "evidence_count": 0 if c.binding_missing else len(c.evidence_ids),
                "binding_missing": c.binding_missing,
                "agent_visible": active,
                "evidence_withheld": restricted,
                "expired": not c.available(include_scheduled=True) and c.available(include_expired=True, include_scheduled=True),
                "expires_at": c.expires_at,
                "sha256": c.sha256,
                "has_frontmatter": c.has_frontmatter,
            }
            if c.rel_path.startswith(f"{ARCHIVE_DIR}/"):
                groups["archive"].append(item)
                archived_cnt += 1
            elif c.rel_path.startswith("projects/"):
                groups["projects"].append(item)
                if active:
                    active_cnt += 1
                    if c.kind == "project":
                        proj_cnt += 1
                elif c.status == "needs_review" and not c.binding_missing:
                    pending_cnt += 1
            elif c.rel_path.startswith("decisions/"):
                groups["decisions"].append(item)
                if active:
                    active_cnt += 1
                elif c.status == "needs_review" and not c.binding_missing:
                    pending_cnt += 1
            else:
                groups["user"].append(item)
                if active:
                    active_cnt += 1
                elif c.status == "needs_review" and not c.binding_missing:
                    pending_cnt += 1

        return {
            "enabled": True,
            "legacy_notes_available": review_available,
            "layout": "plan-d-shallow",
            "root": str(ms.root),
            "memory_md": toc_text,
            "memory_md_lines": len(toc_text.splitlines()),
            "memory_md_cap": MEMORY_TOC_MAX_LINES,
            "groups": groups,
            "counts": {
                "active": active_cnt,
                "archived": archived_cnt,
                "pending_review": pending_cnt,
                "projects": proj_cnt,
            },
        }

    @router.get("/api/v2/md-memory/cards")
    def md_memory_list_cards(
        q: str = Query(default=""),
        project: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        status: str | None = Query(default=None),
        include_archived: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        ms = _store()
        if not is_markdown_memory_active(root_path):
            return {"enabled": False, "items": [], "total": 0}
        try:
            if q.strip():
                hits = ms.search(
                    q.strip(),
                    project=project,
                    kind=kind,
                    limit=limit * 2 if status else limit,
                    include_archived=include_archived
                    or (status is not None and status.strip().lower() != "active"),
                )
                if status:
                    st_norm = status.strip().lower()
                    hits = [h for h in hits if h.card.status == st_norm]
                items = [{**h.card.to_dict(), "score": h.score} for h in hits[:limit]]
            else:
                cards = ms.list_cards(
                    kind=kind,
                    project=project,
                    status=status if status is not None else "__default__",
                    include_archived=include_archived,
                )
                items = [c.to_dict() for c in cards[:limit]]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"enabled": True, "items": items, "total": len(items)}

    @router.get("/api/v2/md-memory/card")
    def md_memory_get_card(
        path: str | None = Query(default=None),
        id: str | None = Query(default=None),
        expand_evidence: str | None = Query(default=None, max_length=256),
        expected_sha256: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    ) -> dict[str, Any]:
        key = (path or id or "").strip()
        if not key:
            raise HTTPException(status_code=400, detail="Provide `path` or `id`")
        ms = _store()
        try:
            card = ms.get_card(key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if card is None:
            raise HTTPException(status_code=404, detail=f"Markdown card not found: {key}")
        raw_file = ms.root / card.rel_path
        refs = [] if card.binding_missing else card.evidence_ids
        if expand_evidence:
            if expected_sha256 != card.sha256:
                raise HTTPException(status_code=409, detail="文件已更新，请重新读取。")
            if expand_evidence not in refs[:12]:
                raise HTTPException(status_code=404, detail="未找到关联依据。")
        with store._tx(False) as conn:
            restricted = card.binding_missing or bool(refs and has_private_evidence(conn, refs))
        try:
            markdown_raw = read_regular_text_bounded(
                raw_file,
                root=ms.root,
                max_bytes=MAX_MARKDOWN_CARD_BYTES,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError:
            markdown_raw = ""
        except MarkdownFileReadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "card": {
                **card.to_dict(),
                "evidence_withheld": restricted,
                "can_activate": not restricted and card.available(),
                "agent_visible": not restricted and card.available() and card.status == "active",
                "expired": not card.available(include_scheduled=True) and card.available(include_expired=True, include_scheduled=True),
            },
            "markdown_raw": markdown_raw,
            "abs_path": str(raw_file),
            "evidence": _resolve_evidence_summaries(store, refs, expand=expand_evidence),
        }

    @router.post("/api/v2/md-memory/cards", status_code=201)
    def md_memory_create_card(body: MdCardCreateIn) -> dict[str, Any]:
        ms = _store()
        valid_exp = _validate_iso_date_opt(body.expires_at, allow_unset=False)
        if body.kind in {"user_profile", "project"}:
            raise HTTPException(status_code=400, detail="请通过档案编辑入口修改现有档案。")
        if body.supersedes and not body.expected_sha256:
            raise HTTPException(status_code=409, detail="缺少上一版本的文件校验值。")
        clean_evs = [str(e).strip() for e in (body.evidence_ids or []) if str(e).strip()]
        if clean_evs:
            with store._tx(False) as conn:
                if has_private_evidence(conn, clean_evs):
                    raise HTTPException(
                        status_code=403,
                        detail="Evidence IDs must reference active shareable non-vault L0 events",
                    )
        try:
            card = ms.upsert_card(
                title=body.title,
                body=body.body,
                kind=body.kind,
                scope="project" if (body.project or "").strip() else "global",
                project=body.project,
                status=body.status,
                summary=body.summary,
                tags=body.tags,
                expires_at=valid_exp,
                author="owner",
                evidence_ids=clean_evs,
                supersedes=body.supersedes,
                supersedes_sha256=body.expected_sha256,
                reindex=True,
            )
        except MarkdownConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "card": card.to_dict()}

    @router.put("/api/v2/md-memory/card")
    def md_memory_update_card(body: MdCardUpdateIn) -> dict[str, Any]:
        if not body.card_id and not body.rel_path:
            raise HTTPException(status_code=400, detail="Provide `card_id` or `rel_path`")
        ms = _store()
        valid_exp = _validate_iso_date_opt(body.expires_at, allow_unset=True)
        try:
            existing = ms.get_card(body.card_id or body.rel_path or "")
            if existing is None:
                raise HTTPException(status_code=404, detail="Markdown card not found")
            if existing.rel_path != (body.rel_path or existing.rel_path):
                raise HTTPException(status_code=409, detail="文件已移动，请刷新后重试。")
            eff_proj = body.project if body.project is not None else existing.project
            eff_status = body.status or existing.status
            if eff_status == "active":
                if existing.privacy_tier not in {"shareable", "redacted"}:
                    raise HTTPException(status_code=403, detail="受限记忆不能开放给 Agent。")
                with store._tx(False) as conn:
                    if existing.evidence_ids and has_private_evidence(conn, existing.evidence_ids):
                        raise HTTPException(status_code=403, detail="依据已失效或受限，无法设为生效。")
                if existing.status != "active" and not existing.available():
                    raise HTTPException(status_code=409, detail="记忆尚未生效或已过期。")
            tags = body.tags
            if existing.status == "needs_review" and eff_status == "active":
                tags = ["owner_reviewed", *[t for t in (tags if tags is not None else existing.tags)
                                             if t.strip().lower() not in {"tentative", "owner_reviewed"}]]
                if existing.kind == "decision":
                    tags = ["user_confirmed", *[t for t in tags if t.strip().lower() not in {
                        "user_confirmed", "observed", "assistant_suggested",
                    }]]
            # When restoring an archived card to an active status without an explicit non-archive target path,
            # pass rel_path=None so upsert_card allocates a clean active path outside archive/.
            if (
                existing.rel_path.startswith(f"{ARCHIVE_DIR}/")
                and eff_status in {"active", "needs_review"}
                and (not body.rel_path or body.rel_path.startswith(f"{ARCHIVE_DIR}/"))
            ):
                target_rel = None
            else:
                target_rel = body.rel_path or existing.rel_path

            eff_summary = body.summary if body.summary is not None else existing.summary
            card = ms.upsert_card(
                card_id=existing.id,
                rel_path=target_rel,
                title=body.title,
                body=body.body,
                kind=body.kind or existing.kind,
                scope="project" if (eff_proj or "").strip() else "global",
                project=eff_proj,
                status=eff_status,
                summary=eff_summary,
                tags=tags,
                privacy_tier=existing.privacy_tier,
                expires_at=valid_exp,
                author="owner",
                expected_sha256=body.expected_sha256,
                reindex=True,
            )
        except MarkdownConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "card": card.to_dict()}

    @router.post("/api/v2/md-memory/card/archive")
    def md_memory_archive_card(body: MdCardArchiveIn) -> dict[str, Any]:
        ms = _store()
        try:
            moved = ms.archive_card(
                body.card_id_or_path,
                status=body.status,
                reason=body.reason,
                expected_sha256=body.expected_sha256,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except MarkdownConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "card": moved.to_dict()}

    @router.delete("/api/v2/md-memory/card")
    def md_memory_delete_card(body: MdCardDeleteIn) -> dict[str, Any]:
        ms = _store()
        try:
            deleted = ms.delete_card(
                body.card_id_or_path,
                expected_sha256=body.expected_sha256,
            )
        except MarkdownConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not deleted:
            raise HTTPException(status_code=404, detail="Markdown card not found")
        return {"ok": True, "deleted": True}

    @router.post("/api/v2/md-memory/reindex")
    def md_memory_reindex() -> dict[str, Any]:
        ms = _store()
        try:
            rendered = ms.reindex_toc()
            l0_path = (
                None if getattr(store, "in_memory", False) or not Path(store.db_path).is_file() else Path(store.db_path)
            )
            lint_res = ms.lint(l0_db_path=l0_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "memory_md": rendered,
            "memory_md_lines": len(rendered.splitlines()),
            "lint": lint_res,
        }

    @router.post("/api/v2/md-memory/reveal")
    def md_memory_reveal(body: MdRevealIn) -> dict[str, Any]:
        ms = _store()
        expect_file = False
        candidate = ms.root
        if body.rel_path:
            rel = body.rel_path.strip()
            if rel == "MEMORY.md":
                candidate = ms.toc_path
                expect_file = True
            else:
                try:
                    _, resolved_file = ms._resolve_safe_rel(rel)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                candidate = resolved_file
                expect_file = True

        target = _validate_reveal_target(ms.root, candidate, expect_file=expect_file)

        if not os.environ.get("PYTEST_CURRENT_TEST"):
            if platform.system() == "Darwin":
                cmd = (
                    ["open", "-R", "--", str(target)]
                    if (body.mode == "finder" and expect_file)
                    else ["open", "--", str(target)]
                )
                with contextlib.suppress(OSError):
                    subprocess.Popen(  # noqa: S603
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                    )
            elif platform.system() == "Linux":
                with contextlib.suppress(OSError):
                    subprocess.Popen(  # noqa: S603, S607
                        ["xdg-open", str(target.parent if expect_file else target)],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                    )
        return {"ok": True, "path": str(target), "mode": body.mode}

    return router
