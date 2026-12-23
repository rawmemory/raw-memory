"""Markdown-First Consumer Bridge (Phase 2 · REC-306).

Connects all Raw Memory consumers (`hook-context`, CLI `recall`/`remember`/`expand`, MCP
`recall_memory`/`remember`/`expand_evidence`/`consolidate_memory`, and atomic L0 withdrawal
queue) directly to `<data_dir>/memory/` (`plan-d-shallow`) as the single source of truth.

Design guarantees:
- Zero SQLite open on `hook-context` when `<data_dir>/memory/MEMORY.md` is present (< 1ms).
- Strict outbound redaction (`redact_sensitive_text` / `redact_agent_payload`) on every
  agent-facing read and write response, even for externally edited plain-Markdown files.
- Strict L0 provenance, privacy, and voice-review enforcement on `remember`: pre-validates
  all Markdown invariants before ingesting `source_quote`, rejects `local_only`/secret quotes,
  and validates `replace_memory_id` targets atomically.
- Bounded token budgets on `recall_markdown_memory` and `render_markdown_hook_context`.
"""

from __future__ import annotations

import contextlib
import hashlib
from pathlib import Path
from typing import Any

from .curation_safety import review_bound_sources
from .evidence_visibility import has_private_evidence, ordinary_source
from .md_memory import (
    ACTIVE_DIRS,
    ARCHIVE_DIR,
    MEMORY_TOC_MAX_LINES,
    VALID_KINDS,
    MarkdownCard,
    MarkdownMemoryStore,
    _assert_no_raw_ev_ids,
    _assert_no_secrets,
    _is_expired_date,
    _safe_project_slug,
)
from .models import RawEventIn, now_ms
from .privacy import detect_outbound_sensitive, redact_agent_payload, redact_sensitive_text
from .project_resolver import normalize_project_slug
from .speaker_review import spoken_notes, unconfirmed_words
from .voice_calendar import date_conflicts


def memory_root_dir(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / "memory"


def is_markdown_memory_active(data_dir: Path | str) -> bool:
    """Return True iff `<data_dir>/memory/` is a real (non-symlink) initialized plan-d-shallow store."""
    mem_dir = memory_root_dir(data_dir)
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return False
    toc = mem_dir / "MEMORY.md"
    if toc.is_file() and not toc.is_symlink():
        return True
    manifest = mem_dir / ".raw-memory-manifest.json"
    if manifest.is_file() and not manifest.is_symlink():
        return True
    for sub in ACTIVE_DIRS:
        sub_dir = mem_dir / sub
        if (
            sub_dir.is_dir()
            and not sub_dir.is_symlink()
            and any(p.is_file() and not p.is_symlink() for p in sub_dir.rglob("*.md"))
        ):
            return True
    return False


def _infer_md_project_from_cwd(ms: MarkdownMemoryStore, cwd: Path | str | None) -> str | None:
    if cwd is None:
        return None
    try:
        cur = Path(cwd).expanduser().resolve()
    except OSError:
        return None
    proj_dir = ms.root / "projects"
    if not proj_dir.is_dir() or proj_dir.is_symlink():
        return None
    known = {
        p.name.casefold(): p.name
        for p in proj_dir.iterdir()
        if p.is_dir() and not p.is_symlink()
    }
    if not known:
        return None
    for cand_path in (cur, *cur.parents[:4]):
        name = cand_path.name.strip()
        if not name:
            continue
        for key in (name.casefold(), (normalize_project_slug(name) or "").casefold()):
            if key and key in known:
                return known[key]
    return None


def _truncate_utf8_line(line: str, max_bytes: int) -> str:
    raw = line.encode("utf-8")
    if len(raw) <= max_bytes:
        return line
    if max_bytes <= 1:
        return ""
    clipped = raw[: max_bytes - 1].decode("utf-8", errors="ignore").rstrip()
    return clipped + "…" if clipped else ""


def _truncate_hook_markdown(
    text: str,
    *,
    max_lines: int = MEMORY_TOC_MAX_LINES,
    max_bytes: int = 12_000,
    max_tokens: int | None = None,
) -> str:
    """Enforce deterministic line, byte, and rough token caps on SessionStart hook output."""
    eff_lines = max(10, int(max_lines))
    eff_bytes = max(256, int(max_bytes))
    if max_tokens is not None and int(max_tokens) > 0:
        eff_bytes = min(eff_bytes, max(256, int(max_tokens) * 3))

    lines = text.splitlines()[:eff_lines]
    kept: list[str] = []
    byte_total = 0
    for line in lines:
        add = len((line + "\n").encode("utf-8"))
        if byte_total + add > eff_bytes:
            if not kept:
                clipped = _truncate_utf8_line(line, eff_bytes - 1)
                if clipped:
                    kept.append(clipped)
            break
        kept.append(line)
        byte_total += add
    if not kept:
        return ""
    return "\n".join(kept).rstrip() + "\n"


def render_markdown_hook_context(
    data_dir: Path | str,
    *,
    max_lines: int = MEMORY_TOC_MAX_LINES,
    max_bytes: int = 12_000,
    project: str | None = None,
    cwd: Path | str | None = None,
    auto_project: bool = False,
    max_tokens: int | None = None,
) -> str:
    """Zero-SQLite SessionStart hook renderer reading `<data_dir>/memory/MEMORY.md` directly."""
    mem_dir = memory_root_dir(data_dir)
    if not is_markdown_memory_active(data_dir):
        return ""
    try:
        ms = MarkdownMemoryStore(mem_dir)
        toc_path = ms.toc_path
        if toc_path.is_symlink():
            return ""
        if toc_path.is_file():
            toc_text = toc_path.read_text(encoding="utf-8", errors="replace")
        else:
            toc_text = ms.render_memory_toc(max_lines=min(MEMORY_TOC_MAX_LINES, max_lines))
    except (ValueError, OSError):
        return ""

    eff_project = (project or "").strip() or None
    if eff_project is None and (cwd is not None or auto_project):
        target_cwd = Path(cwd) if cwd is not None else Path.cwd()
        eff_project = _infer_md_project_from_cwd(ms, target_cwd)

    proj_block_lines: list[str] = []
    if eff_project:
        try:
            proj_cards = ms.list_cards(project=eff_project, kind="project")
        except (ValueError, OSError):
            proj_cards = []
        if proj_cards:
            readme = proj_cards[0]
            rel_hint = f"memory/{readme.rel_path}"
            proj_block_lines = [
                "",
                f"## Active Project Context (`{readme.project or eff_project}`)",
                f"- Source: `{rel_hint}`",
            ]
            if readme.summary:
                proj_block_lines.append(f"- Summary: {readme.summary}")

    eff_lines = max(10, int(max_lines))
    toc_lines = toc_text.rstrip().splitlines()
    if proj_block_lines:
        reserve = len(proj_block_lines)
        base_cap = max(6, eff_lines - reserve)
        combined = "\n".join([*toc_lines[:base_cap], *proj_block_lines])
    else:
        combined = "\n".join(toc_lines)

    # Always redact outbound text so accidental external secret edits never enter agent prompts.
    safe_text, _ = redact_sensitive_text(combined)
    return _truncate_hook_markdown(
        safe_text,
        max_lines=eff_lines,
        max_bytes=max_bytes,
        max_tokens=max_tokens,
    )


def _card_to_recall_dict(
    card: MarkdownCard,
    *,
    score: float | None = None,
    max_body_chars: int = 600,
) -> dict[str, Any]:
    body_text = card.body or ""
    truncated = len(body_text) > max_body_chars
    clipped_body = (
        body_text[: max(40, max_body_chars - 1)].rstrip() + "…" if truncated else body_text
    )
    item: dict[str, Any] = {
        "id": card.id,
        "rel_path": card.rel_path,
        "title": card.title,
        "summary": card.summary,
        "body": clipped_body,
        "body_truncated": truncated,
        "kind": card.kind,
        "scope": card.scope,
        "project": card.project,
        "status": card.status,
        "as_of": card.as_of,
        "updated_at": card.updated_at,
        "tags": list(card.tags),
        "author": card.author,
        "evidence_ids": list(card.evidence_ids),
        "storage": "markdown-first",
    }
    if score is not None:
        item["score"] = round(float(score), 4)
    return item


def recall_markdown_memory(
    data_dir: Path | str,
    *,
    query: str | None = None,
    project: str | None = None,
    scope: str = "auto",
    limit: int = 8,
    max_tokens: int = 1000,
) -> dict[str, Any]:
    """Read bounded durable memories, decisions, user profile, and project READMEs directly from `memory/`."""
    mem_dir = memory_root_dir(data_dir)
    if not is_markdown_memory_active(data_dir):
        return {}
    try:
        ms = MarkdownMemoryStore(mem_dir)
    except ValueError:
        return {}

    q_str = (query or "").strip()
    p_str = (project or "").strip() or None
    cap = max(1, min(int(limit), 20))
    char_budget = max(600, min(int(max_tokens or 1000) * 3, 12_000))
    per_card_cap = max(180, min(600, char_budget // max(2, min(cap, 6))))

    user_prof_card = ms.get_card("user/profile.md")
    if user_prof_card is not None and (
        user_prof_card.status != "active" or _is_expired_date(user_prof_card.expires_at)
    ):
        user_prof_card = None

    proj_readme_card: MarkdownCard | None = None
    if p_str:
        p_cards = ms.list_cards(project=p_str, kind="project")
        proj_readme_card = p_cards[0] if p_cards else None

    raw_cards: list[tuple[MarkdownCard, float | None]] = []
    if q_str:
        hits = ms.search(q_str, project=p_str, limit=cap, include_archived=False)
        raw_cards = [(h.card, h.score) for h in hits]
        if p_str and len(raw_cards) < cap:
            seen_ids = {c.id for c, _ in raw_cards}
            for h in ms.search(q_str, project=None, limit=cap, include_archived=False):
                if h.card.project is None and h.card.id not in seen_ids:
                    raw_cards.append((h.card, h.score))
                    seen_ids.add(h.card.id)
                    if len(raw_cards) >= cap:
                        break
    elif p_str or scope == "project":
        raw_cards = [(c, None) for c in ms.list_cards(project=p_str)[:cap]]
    else:
        raw_cards = [(c, None) for c in ms.list_cards()[:cap]]

    used_chars = 0
    matched_cards: list[dict[str, Any]] = []
    for card, sc_val in raw_cards:
        d = _card_to_recall_dict(card, score=sc_val, max_body_chars=per_card_cap)
        cost = len(d["title"]) + len(d["body"]) + len(d["summary"]) + 80
        if matched_cards and used_chars + cost > char_budget:
            break
        matched_cards.append(d)
        used_chars += cost

    active_projects = [
        {
            "project": c.project,
            "title": c.title,
            "summary": c.summary,
            "rel_path": c.rel_path,
        }
        for c in ms.list_cards(kind="project")
    ]

    profile_cap = max(240, min(800, char_budget // 3))
    payload: dict[str, Any] = {
        "layout": "plan-d-shallow",
        "root": str(ms.root),
        "memory_index_path": str(ms.toc_path),
        "cards": matched_cards,
        "projects": active_projects[:20],
        "user_profile": (
            _card_to_recall_dict(user_prof_card, max_body_chars=profile_cap)
            if user_prof_card
            else None
        ),
        "project_readme": (
            _card_to_recall_dict(proj_readme_card, max_body_chars=profile_cap)
            if proj_readme_card
            else None
        ),
    }
    return redact_agent_payload(payload)


def remember_to_markdown(
    store: Any,
    *,
    title: str,
    body: str,
    kind: str = "preference",
    project: str | None = None,
    tags: list[str] | None = None,
    evidence_ids: list[str] | None = None,
    source_quote: str | None = None,
    replace_memory_id: str | None = None,
    author: str = "agent",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Write a durable memory directly into `<data_dir>/memory/` with L0 provenance & full safety checks."""
    from .store import HubStoreError

    clean_title = (title or "").strip()
    clean_body = (body or "").strip()
    if not clean_title or not clean_body:
        raise HubStoreError("Both `title` and `body` are required", 400)

    clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
    quote = (source_quote or "").strip() or None
    ev_ids = [str(e).strip() for e in (evidence_ids or []) if str(e).strip()]

    # Pre-validate ALL Markdown invariants BEFORE writing anything to L0 or disk (also runs in dry_run).
    try:
        _assert_no_secrets(clean_title, clean_body, *clean_tags)
        _assert_no_raw_ev_ids(clean_title, clean_body, *clean_tags)
    except ValueError as exc:
        raise HubStoreError(str(exc), 400) from exc

    if not ev_ids:
        if not quote:
            raise HubStoreError(
                "Provide either existing `evidence_ids` or the user's verbatim `source_quote` "
                "so Raw Memory can record an immutable L0 evidence entry.",
                400,
            )
        if detect_outbound_sensitive(quote):
            raise HubStoreError(
                "Blocked outbound sensitive/secret content in `source_quote`; store secrets in Vault instead.",
                403,
            )

    mem_dir = memory_root_dir(store.data_dir)
    try:
        ms = MarkdownMemoryStore(mem_dir)
    except ValueError as exc:
        raise HubStoreError(str(exc), 400) from exc

    replace_id = (replace_memory_id or "").strip() or None
    prev_card: MarkdownCard | None = None
    if replace_id:
        try:
            prev_card = ms.get_card(replace_id)
        except ValueError as exc:
            raise HubStoreError(f"Invalid replace_memory_id: {exc}", 400) from exc
        if prev_card is None:
            raise HubStoreError(f"Target memory card not found for replace_memory_id={replace_id!r}", 404)
        if prev_card.rel_path.startswith(f"{ARCHIVE_DIR}/") or prev_card.status != "active":
            raise HubStoreError(
                f"Cannot replace inactive or unreviewed card ({prev_card.status}): {replace_id}",
                409,
            )
        if prev_card.evidence_ids:
            with store._tx(False) as conn:
                if has_private_evidence(conn, prev_card.evidence_ids):
                    raise HubStoreError(
                        "Cannot replace a memory card whose underlying evidence is restricted or expired",
                        403,
                    )

    raw_proj = (project or "").strip() or None
    norm_proj: str | None = None
    if raw_proj:
        resolved = store.project_resolver.resolve_scope(raw_proj)
        cand_proj = resolved or raw_proj
        try:
            norm_proj = _safe_project_slug(cand_proj)
        except ValueError as exc:
            raise HubStoreError(str(exc), 400) from exc
    elif prev_card is not None and prev_card.project:
        try:
            norm_proj = _safe_project_slug(prev_card.project)
        except ValueError:
            norm_proj = None

    if ev_ids:
        with store._tx(False) as conn:
            if has_private_evidence(conn, ev_ids):
                raise HubStoreError(
                    "One or more evidence_ids are missing, restricted (local_only), expired, or vault-reserved",
                    403,
                )
            refs = set(ev_ids)
            if review_bound_sources(conn, refs):
                raise HubStoreError("Use fresh evidence to revise a reviewed source", 409)
            notes = spoken_notes(conn, refs)
            if replace_id and notes:
                raise HubStoreError(
                    "Replacing a memory from automatic voice requires owner confirmation",
                    409,
                )
            if notes and unconfirmed_words(notes, ev_ids, clean_body):
                raise HubStoreError("Voice memory must match the reviewed utterance", 409)
            if date_conflicts(conn, [(ev_ids, clean_title, clean_body)]):
                raise HubStoreError("Memory date is not supported by the recording", 409)

    # Pre-write similarity search across active Markdown cards
    hits = ms.search(f"{clean_title} {clean_body}", project=norm_proj, limit=5)
    similar_existing = [
        {
            "id": h.card.id,
            "rel_path": h.card.rel_path,
            "title": h.card.title,
            "summary": h.card.summary,
            "kind": h.card.kind,
            "project": h.card.project,
            "score": h.score,
        }
        for h in hits
        if h.card.id != replace_id and h.score >= 3.0
    ][:4]

    kind_map = {
        "procedure": "workflow",
        "entity": "fact",
        "episode_note": "fact",
    }
    norm_kind = kind_map.get((kind or "preference").strip().lower(), (kind or "preference").strip().lower())
    if norm_kind not in VALID_KINDS:
        norm_kind = "manual"

    conflict_hint = (
        "Found potentially overlapping existing Markdown cards in `similar_existing`. "
        "Pass `replace_memory_id=<id>` to supersede and archive the outdated card."
        if similar_existing
        else ""
    )

    if dry_run:
        return redact_agent_payload(
            {
                "dry_run": True,
                "storage": "markdown-first",
                "would_save": {
                    "title": clean_title,
                    "body": clean_body,
                    "kind": norm_kind,
                    "project": norm_proj,
                    "scope": "project" if norm_proj else "global",
                    "tags": clean_tags,
                    "evidence_ids": ev_ids,
                    "source_quote": quote,
                    "replace_memory_id": replace_id,
                },
                "similar_existing": similar_existing,
                "conflict_hint": conflict_hint,
            }
        )

    auto_ev_id: str | None = None
    with store._memory_change():
        if not ev_ids:
            assert quote is not None
            quote_hash = hashlib.sha256(
                f"{norm_proj or 'global'}|{clean_title}|{quote}".encode("utf-8", errors="ignore")
            ).hexdigest()[:20]
            ingested = store.ingest_event(
                RawEventIn(
                    source="notes.manual",
                    kind="agent_memory_quote",
                    t_start=now_ms(),
                    actor="self",
                    project=norm_proj,
                    content={"title": clean_title[:160], "text": quote},
                    provenance={"connector": "mcp-remember", "source_id": f"quote-{quote_hash}"},
                    privacy={"tier": "shareable"},
                )
            )
            auto_ev_id = str(ingested["event"]["id"])
            with store._tx(False) as conn:
                if has_private_evidence(conn, [auto_ev_id]):
                    # Privacy policy locked the quote to local_only — roll back & reject.
                    with contextlib.suppress(Exception):
                        store.delete_raw(auto_ev_id)
                    raise HubStoreError(
                        "Source quote was restricted to local_only by privacy rules and cannot be saved to shared memory.",
                        403,
                    )
            ev_ids = [auto_ev_id]

        try:
            saved = ms.upsert_card(
                title=clean_title,
                body=clean_body,
                kind=norm_kind,
                scope="project" if norm_proj else "global",
                project=norm_proj,
                tags=clean_tags,
                author=author or "agent",
                evidence_ids=ev_ids,
                supersedes=replace_id,
                reindex=True,
            )
        except ValueError as exc:
            if auto_ev_id:
                with contextlib.suppress(Exception):
                    store.delete_raw(auto_ev_id)
            raise HubStoreError(str(exc), 400) from exc

    replaced_id: str | None = None
    if replace_id:
        old_card = ms.get_card(replace_id)
        if old_card is not None and old_card.rel_path.startswith(f"{ARCHIVE_DIR}/"):
            replaced_id = old_card.id

    similar_other = [m for m in similar_existing if m["id"] != saved.id]
    return redact_agent_payload(
        {
            "memory": saved.to_dict(),
            "rel_path": saved.rel_path,
            "memory_file": str(ms.root / saved.rel_path),
            "auto_created_evidence_id": auto_ev_id,
            "replaced_memory_id": replaced_id,
            "similar_existing": similar_other,
            "conflict_hint": conflict_hint if similar_other else "",
            "storage": "markdown-first",
        }
    )


def expand_markdown_card(
    store: Any | None,
    item_id: str,
    *,
    data_dir: Path | str | None = None,
    limit: int = 4000,
    context_before: int = 1,
    context_after: int = 1,
) -> dict[str, Any] | None:
    """Drill down from a Markdown card ID or rel_path into full Markdown + verified L0 evidence."""
    from .store import HubStoreError

    root = data_dir if data_dir is not None else (store.data_dir if store is not None else None)
    if root is None or not is_markdown_memory_active(root):
        return None
    ms = MarkdownMemoryStore(memory_root_dir(root))
    try:
        card = ms.get_card(item_id)
    except ValueError:
        return None
    if card is None:
        return None

    # Block unreviewed or expired cards in agent expand mode.
    if card.status == "needs_review" or _is_expired_date(card.expires_at):
        raise HubStoreError(
            "Markdown card is pending review or expired and cannot be expanded in agent mode",
            403,
        )

    # Verify all cited L0 evidence IDs are currently shareable, non-vault, non-deleted, and non-expired.
    if store is not None and card.evidence_ids:
        with store._tx(False) as conn:
            if has_private_evidence(conn, card.evidence_ids):
                raise HubStoreError(
                    "Record is privacy-protected or expired and cannot be expanded in agent mode",
                    403,
                )

    resolved_evidence: list[dict[str, Any]] = []
    if store is not None:
        for eid in card.evidence_ids[:8]:
            with contextlib.suppress(Exception):
                ev_res = store.expand(
                    eid,
                    kind="raw",
                    level="raw",
                    offset=0,
                    limit=min(limit, 2000),
                    agent=True,
                )
                rec = ev_res.get("record")
                if isinstance(rec, dict) and (
                    not ordinary_source(rec.get("source"))
                    or str(rec.get("privacy_tier") or "").strip().lower() == "local_only"
                ):
                    continue
                if context_before > 0 or context_after > 0:
                    with contextlib.suppress(Exception):
                        ev_res["exchange_window"] = store.get_evidence_context_window(
                            eid, before=context_before, after=context_after, agent=True
                        )
                resolved_evidence.append(ev_res)

    return redact_agent_payload(
        {
            "kind": "markdown_card",
            "storage": "markdown-first",
            "record": card.to_dict(),
            "rel_path": card.rel_path,
            "memory_file": str(ms.root / card.rel_path),
            "evidence_ids": list(card.evidence_ids),
            "evidence": resolved_evidence,
        }
    )


def sync_l0_withdrawal_to_markdown(
    data_dir: Path | str,
    raw_ids: set[str] | list[str],
) -> dict[str, Any] | None:
    """Explicitly propagate L0 withdrawals into `<data_dir>/memory/` (never silently suppresses errors)."""
    if not raw_ids or not is_markdown_memory_active(data_dir):
        return None
    return MarkdownMemoryStore(memory_root_dir(data_dir)).withdraw_evidence(raw_ids)
