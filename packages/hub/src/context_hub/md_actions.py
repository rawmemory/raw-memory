"""Owner actions on an initialized Markdown library, sharing the curation transaction."""

from __future__ import annotations

from typing import Any

from .evidence_visibility import has_private_evidence
from .md_curation import _project, protected
from .md_memory import MarkdownConflictError, _ms_to_date
from .md_memory_bridge import _map_sqlite_memory_kind
from .models import MemoryCurationIn, now_ms


def _get(draft, conn, key: str, *, decision: bool, owner: bool, revision: int | None = None):
    from .store import HubStoreError

    card = draft.ms.get_card(key)
    if not card or card.id != key or decision != (card.kind == "decision") or card.kind in {"project", "user_profile"}:
        raise HubStoreError("Markdown target not found", 404)
    entry = draft.ms.load_manifest()["entries"].get(card.rel_path, {})
    if card.status != "active" or card.rel_path.startswith("archive/"):
        raise MarkdownConflictError("The card is already archived or still awaiting review")
    if not owner and protected(card, entry):
        raise MarkdownConflictError("An agent cannot change an owner-edited card")
    if revision is not None and revision != (entry.get("revision") or entry.get("sqlite_revision") or 1):
        raise MarkdownConflictError("Memory revision conflict")
    if card.evidence_ids and has_private_evidence(conn, card.evidence_ids):
        raise HubStoreError("The prior evidence is no longer available", 403)
    return card


def save(store, model: MemoryCurationIn, *, author: str, owner: bool) -> dict[str, Any]:
    from .store import HubStoreError

    with store._curation_write() as (conn, draft):
        if not owner:
            result = store.commit_curation_batch(
                {"curator_agent": author, "memories": [model]}, allow_local_only=False,
            )["committed"]
            if not result["memories"] or result.get("pending_review"):
                return {"needs_review": bool(result.get("pending_review")), "committed": result}
            card = draft.ms.get_card(result["memories"][0])
        else:
            ids, tier = store._verify_evidence_ids(conn, model.evidence_ids, allow_local_only=False)
            if has_private_evidence(conn, ids):
                raise HubStoreError("The evidence is no longer available", 403)
            old = _get(draft, conn, model.id, decision=False, owner=True, revision=model.expected_revision) if model.id else None
            card = draft.ms.upsert_card(
                title=model.title, body=model.body, kind=_map_sqlite_memory_kind(model.kind),
                project=_project(model.project), author="owner", tags=model.tags,
                privacy_tier=tier, evidence_ids=ids, card_id=model.id,
                expected_sha256=old.sha256 if old else None,
                expires_at=_ms_to_date(model.expires_at) if model.expires_at is not None else None,
                expires_at_ms=model.expires_at, reindex=False,
            )
            draft.changed.append(card.rel_path)
        entry = draft.ms.load_manifest()["entries"][card.rel_path]
        return {
            **card.to_dict(), "revision": entry["revision"], "updated_at": now_ms(),
            "needs_review": False, "manual_edited": owner, "origin": "manual" if owner else "curated",
            "expires_at": card.expires_at_ms, "curated_by": author, "storage": "markdown",
        }


def correct(store, key: str, *, statement: str, evidence_ids: list[str], authority: str, author: str, owner: bool):
    from .store import HubStoreError

    with store._curation_write() as (conn, draft):
        old = _get(draft, conn, key, decision=True, owner=owner)
        if not owner:
            committed = store.commit_curation_batch({
                "curator_agent": author,
                "decisions": [{
                    "topic": old.title, "project": old.project or "global", "statement": statement,
                    "evidence_ids": evidence_ids, "authority": authority, "supersedes_decision_id": key,
                }],
            })["committed"]
            if not committed["decisions"]:
                raise MarkdownConflictError("This decision already exists")
            card = draft.ms.get_card(committed["decisions"][0])
        else:
            ids, tier = store._verify_evidence_ids(conn, evidence_ids, allow_local_only=False)
            if has_private_evidence(conn, ids):
                raise HubStoreError("The evidence is no longer available", 403)
            card = draft.ms.upsert_card(
                title=old.title, body=statement, kind="decision", project=old.project, author="owner",
                evidence_ids=ids, privacy_tier=tier, tags=[authority], supersedes=old.id,
                valid_at_ms=now_ms(), reindex=False,
            )
            draft.changed.append(card.rel_path)
        return {
            **card.to_dict(), "revision": 1, "statement": card.body, "topic": card.title,
            "authority": authority, "valid_at": card.valid_at_ms, "storage": "markdown",
        }


def archive(store, key: str, *, decision: bool, owner: bool) -> None:
    with store._curation_write() as (conn, draft):
        old = _get(draft, conn, key, decision=decision, owner=owner)
        card = draft.ms.archive_card(
            old.id, status="retracted" if decision else "archived",
            expected_sha256=old.sha256, reindex=False,
        )
        draft.changed.append(card.rel_path)
