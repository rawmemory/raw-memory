"""Resolve change receipts against the live evidence-checked document, including undo."""

from __future__ import annotations

import json
from typing import Any

from .evidence_visibility import has_private_evidence
from .md_memory import MarkdownCard, MarkdownConflictError
from .models import now_ms


def resolve(row: Any, cards: dict[str, Any]) -> dict[str, Any] | None:
    """A feed entry can hold an identifier and fingerprint, never a fallback body."""
    card = cards.get(row["target_id"])
    if (
        not card or card.kind in {"project", "user_profile"}
        or (card.kind == "decision") != (row["target_kind"] == "decision")
        or not row["dream_run_key"].startswith("md_")
        or row["after_snapshot"] != card.sha256
        or card.status != "active"
    ):
        return None
    item = dict(row)
    item.update(
        title=card.title, summary=card.summary, before_snapshot="", after_snapshot="",
        evidence_ids_json=json.dumps(card.evidence_ids), joined_memory_kind=card.kind,
        joined_memory_body=card.body, joined_memory_privacy=card.privacy_tier,
        joined_memory_project=card.project, joined_decision_body=card.body,
        joined_decision_privacy=card.privacy_tier, joined_decision_project=card.project,
    )
    return item


def archived_version(conn: Any, draft: Any, target_id: str, pointer: str) -> MarkdownCard:
    backup_id, _, sha = pointer.partition("/")
    before = draft.ms.get_card(backup_id) if backup_id and sha else None
    if (
        not before or before.id != backup_id or before.sha256 != sha or before.status != "archived"
        or not before.rel_path.startswith("archive/") or before.kind in {"project", "user_profile", "decision"}
        or before.superseded_by != target_id or not before.available()
        or (before.evidence_ids and has_private_evidence(conn, before.evidence_ids))
    ):
        raise MarkdownConflictError("This earlier version is missing or no longer available")
    return before


def _contents(card: MarkdownCard) -> dict[str, Any]:
    return {
        "title": card.title, "body": card.body, "kind": card.kind, "scope": card.scope,
        "project": card.project, "as_of": card.as_of, "tags": card.tags, "summary": card.summary,
        "valid_at_ms": card.valid_at_ms, "expires_at": card.expires_at, "expires_at_ms": card.expires_at_ms,
        "evidence_ids": card.evidence_ids, "privacy_tier": card.privacy_tier,
        "preload_in_toc": card.preload_in_toc, "reindex": False,
    }


def replace_version(draft: Any, card: MarkdownCard, source: MarkdownCard) -> MarkdownCard:
    if card.kind == "decision" or source.project != card.project:
        raise MarkdownConflictError("Cannot replace this version across projects or decision chains")
    return draft.ms.upsert_card(
        **_contents(source), card_id=card.id, author="owner", expected_sha256=card.sha256,
    )


def action(store: Any, key: str, *, annotation: str | None = None) -> dict[str, Any]:
    from .store import HubStoreError

    with store._curation_write() as (conn, draft):
        row = conn.execute("SELECT * FROM dream_diffs WHERE id=?", (key,)).fetchone()
        if not row:
            raise HubStoreError("Dream diff not found", 404)
        if row["status"] == "reverted" and annotation is None:
            return {"ok": True, "action_taken": "already_reverted", "diff": {"id": key, "status": "reverted"}}
        cards = {c.id: c for c in store._markdown_cards(conn)}
        item = resolve(row, cards)
        if not item or row["status"] == "reverted":
            raise MarkdownConflictError("The memory changed or its sources are unavailable. Refresh the feed.")
        card = cards[row["target_id"]]
        now = now_ms()
        if annotation is not None:
            manifest = draft.ms.load_manifest()
            manifest["entries"][card.rel_path]["manual_edited"] = True
            draft.ms._save_manifest(manifest)
            draft.changed.append(card.rel_path)
            conn.execute(
                "UPDATE dream_diffs SET status='annotated', user_annotation=?, annotated_at=? WHERE id=?",
                (annotation[:1000], now, key),
            )
            item.update(status="annotated", user_annotation=annotation[:1000], annotated_at=now)
            return store._dream_diff_dict(conn, item, primary_sources={})
        if row["change_type"] == "added":
            is_decision = card.kind == "decision"
            changed = draft.ms.archive_card(
                card.id, status="retracted" if is_decision else "archived",
                expected_sha256=card.sha256, reindex=False,
            )
            pointer = changed.sha256
            result = "retracted_added_decision" if is_decision else "deleted_added_memory"
        elif row["change_type"] == "updated":
            before = archived_version(conn, draft, card.id, row["before_snapshot"])
            # Undo must survive a restart without ever copying the newer body into SQL.
            newer = draft.ms.upsert_card(
                **_contents(card), author=card.author, superseded_by=card.id, status="archived",
            )
            draft.changed.append(newer.rel_path)
            changed = replace_version(draft, card, before)
            pointer = f"{changed.sha256}/{newer.id}/{newer.sha256}"
            result = "restored_previous_memory_body"
        else:
            raise MarkdownConflictError("This change cannot be reverted")
        draft.changed.append(changed.rel_path)
        conn.execute(
            "UPDATE dream_diffs SET status='reverted', reverted_at=?, after_snapshot=? WHERE id=?",
            (now, pointer, key),
        )
        return {
            "ok": True, "action_taken": result, "sha256": changed.sha256,
            "diff": {"id": key, "status": "reverted", "reverted_at": now, "target_id": card.id},
        }
