"""Structured views of the human-editable profile documents. No second copy of their text."""

from __future__ import annotations

import re
from typing import Any

from .md_curation import MarkdownDraft, _project, protected
from .md_memory import (
    MarkdownCard,
    MarkdownConflictError,
    _extract_markdown_section_bullets,
    _render_user_profile_body,
)
from .md_memory_bridge import _parse_iso_to_ms
from .models import ProjectProfileIn, UserProfileIn, now_ms


def profile_view(card: MarkdownCard, *, include_expired: bool = False) -> dict[str, Any]:
    def bullets(heading: str) -> list[str]:
        return _extract_markdown_section_bullets(card.body, heading)

    def metadata(name: str) -> list[str]:
        for item in bullets("Metadata"):
            if item.startswith(f"**{name}**:"):
                return re.findall(r"`([^`]+)`", item)
        return []

    updated = _parse_iso_to_ms(card.updated_at) or 0
    result: dict[str, Any] = {
        "updated_by": card.author, "updated_at": updated, "evidence_ids": card.evidence_ids,
        "needs_review": card.status == "needs_review",
    }
    if card.kind == "project":
        intro = re.sub(r"^# [^\n]*\n+", "", card.body).split("\n## ", 1)[0].strip()
        pointers = []
        for item in bullets("Live Verification Pointers"):
            if match := re.match(r"^\*\*(.*?)\*\*:\s*(.*)$", item, re.S):
                pointers.append({"label": match[1], "how_to_check": match[2]})
        result.update(
            project=card.project, display_name=card.title, summary=intro or card.summary,
            parent_project=next(iter(metadata("Parent Project")), None),
            repos=metadata("Repos"), domains=metadata("Domains"),
            status_pointers=pointers, tech_notes=bullets("Technical Notes"), children=[],
        )
    else:
        focus = []
        for text in bullets("Current Focus"):
            project = None
            if tag := re.match(r"^\(([^)]+)\) (.*)$", text, re.S):
                project, text = tag.groups()
            expires = None
            if expiry := re.search(r" <!-- until-ms=(\d+) -->$", text):
                expires = int(expiry[1])
                if not include_expired and expires <= now_ms():
                    continue
                text = text[:expiry.start()]
            focus.append({"text": text, "project": project, "expires_at": expires, "updated_at": updated})
        result.update(profile_key="self", static_traits=bullets("Core Traits & Principles"), dynamic_focus=focus)
    return result


def write_profile(
    draft: MarkdownDraft, data: ProjectProfileIn | UserProfileIn, *,
    automated: bool, visible: Any,
) -> dict[str, Any]:
    is_project = isinstance(data, ProjectProfileIn)
    project = _project(data.project) if is_project else None
    if (is_project and not project) or (not is_project and data.profile_key.strip() != "self"):
        raise ValueError("Invalid Markdown profile scope")
    rel = f"projects/{project}/README.md" if is_project else "user/profile.md"
    key = f"proj_{project}" if is_project else "user_profile"
    old = draft.ms.get_card(rel)
    by_id = draft.ms.get_card(key)
    if by_id and by_id.rel_path != rel:
        raise MarkdownConflictError("Profile was moved or archived")
    meta = draft.ms.load_manifest()["entries"].get(rel, {})
    if old and automated and (protected(old, meta) or not visible(old)):
        return {"skipped": "protected_profile"}
    if old and (old.project != project or old.kind != ("project" if is_project else "user_profile")):
        raise MarkdownConflictError("Profile path is occupied by another card")
    ids = list(data.evidence_ids)
    options = dict(
        author=data.updated_by, expected_sha256=old.sha256 if old else None, reindex=False,
    )
    if is_project:
        current = profile_view(old) if old else {}
        decisions = _extract_markdown_section_bullets(old.body, "Active Decisions") if old else []
        rules = _extract_markdown_section_bullets(old.body, "Standing Rules & Workflows") if old else []
        if old and automated:
            ids = list(dict.fromkeys([*ids, *old.evidence_ids]))
        card = draft.ms.upsert_project_readme(
            project=project, display_name=data.display_name, summary=data.summary,
            # An explicit empty value clears a withheld parent. Only an
            # omitted relationship may preserve a previously entered one.
            parent_project=data.parent_project if data.parent_project is not None else current.get("parent_project"),
            repos=data.repos or current.get("repos"), domains=data.domains or current.get("domains"),
            status_pointers=[x.model_dump() for x in data.status_pointers] or current.get("status_pointers"),
            decisions=decisions, rules=rules, tech_notes=data.tech_notes or current.get("tech_notes"),
            evidence_ids=ids, **options,
        )
        if any(meta.get(k) for k in ("folded_memory_ids", "folded_decision_ids")):
            man = draft.ms.load_manifest()
            for k in ("folded_memory_ids", "folded_decision_ids"):
                if meta.get(k):
                    man["entries"][card.rel_path][k] = meta[k]
            draft.ms._save_manifest(man)
    else:
        content = data.model_dump()
        body, summary = _render_user_profile_body(content, at_ms=now_ms(), retain_expiry=True)
        if not body:
            return {"skipped": "empty_profile"}
        card = draft.ms.upsert_card(
            title="User Profile", body=body, summary=summary, kind="user_profile", card_id=key,
            rel_path=rel, evidence_ids=ids, **options,
        )
    draft.changed.append(card.rel_path)
    return profile_view(card)
