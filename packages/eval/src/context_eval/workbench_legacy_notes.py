"""Owner-initiated review of original notes from mixed, pre-cutover libraries.

An old timeline could create a manual note after Markdown was enabled. Older
file deletions left no receipt, so absence *never* proves it should be imported.
No agent or normal read uses the retired memory tables. The explicit owner
review uses those tables only to disqualify changed, expired or withdrawn
sources and recover their scope. Text and tags come from the original event.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from context_hub.md_curation import _project
from context_hub.md_memory import (
    MarkdownMemoryStore,
    _assert_no_raw_ev_ids,
    _assert_no_secrets,
    _ms_to_date,
    _sha256_text,
)
from context_hub.md_memory_bridge import _map_sqlite_memory_kind
from context_hub.memory_layout import (
    is_markdown_memory_active,
    markdown_memory_unavailable,
    markdown_withdrawal_pending,
    memory_root_dir,
)
from context_hub.models import now_ms
from context_hub.store import HubStore

from . import workbench_owner_memory as owner

_PREFIX = "/api/v2/md-memory/legacy-notes"
_PAGE = 8
_TTL = 600
# Native file-backed manual writes carry a device binding. They are never part
# of this check, including after an external file edit or a file deletion.
_ORIGINALS = """
    SELECT r.id, r.updated_at FROM raw_events r
    WHERE r.source='notes.manual' AND r.kind='manual_memory_note' AND r.actor='owner'
      AND r.connector='workbench.timeline' AND r.source_id LIKE 'man_%'
      AND r.deleted=0 AND r.privacy_tier IN ('shareable','redacted')
      AND (r.valid_until IS NULL OR r.valid_until>?)
      AND CASE WHEN json_valid(r.event_json)
          THEN json_extract(r.event_json,'$.privacy.device_bound') IS NOT 1
            AND json_extract(r.event_json,'$.privacy.locked') IS NOT 1 ELSE 0 END
    ORDER BY r.t_start DESC, r.id
"""


class _Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")
    confirm: StrictBool
    action: Literal["save", "dismiss"]


@dataclass(frozen=True)
class _Ref:
    source: str
    digest: str
    deadline: float


def _blocked(code: str = "preview_changed") -> HTTPException:
    return HTTPException(409, {"code": code})


def _ignored(manifest: dict[str, Any]) -> set[str]:
    ignored = set(manifest.get("reviewed_note_hashes", []))
    ignored.update(manifest.get("dismissed_source_hashes", []))
    for entry in manifest["entries"].values():
        ignored.update(_sha256_text(key) for key in entry.get("evidence_ids", []))
    return ignored


def _may_have_notes(conn: sqlite3.Connection, ms: MarkdownMemoryStore, checked: set[tuple[str, int]]) -> bool:
    """Only a neutral entry point, never a count or title from the former ledger."""
    try:
        if ms.manifest_path.is_symlink() or not ms.manifest_path.is_file():
            return False
        manifest = ms.load_manifest()
        if manifest.get("migrated_at_ms"):
            return False
        ignored = _ignored(manifest)
        return any(
            _sha256_text(ref) not in ignored and (_sha256_text(ref), updated) not in checked
            for ref, updated in conn.execute(_ORIGINALS, (now_ms(),))
        )
    except (OSError, ValueError, sqlite3.Error):
        return False


def _exclusions(ms: MarkdownMemoryStore) -> tuple[set[str], set[str]]:
    manifest = ms.load_manifest()
    if manifest.get("migrated_at_ms"):
        raise _blocked("not_applicable")
    blocked = _ignored(manifest)
    seen = set(manifest.get("deleted_ids", [])) | set(manifest.get("migrated_deduped_ids", []))
    for entry in manifest["entries"].values():
        seen.update(entry.get(k) for k in ("id", "supersedes", "superseded_by"))
        for field in ("folded_memory_ids", "folded_decision_ids"):
            if not isinstance(entry.get(field, []), list):
                raise _blocked("unavailable")
            seen.update(entry.get(field, []))
    for card in ms._scan_all_cards(include_archived=True, manifest=manifest):
        seen.update((card.id, card.supersedes, card.superseded_by))
        blocked.update(_sha256_text(key) for key in card.evidence_ids)
    return seen, blocked


def _eligible(conn: sqlite3.Connection, ref: str, seen: set[str]) -> dict[str, Any] | None:
    """Require a unique, still eligible original assertion matching the note verbatim."""
    row = conn.execute(
        """SELECT id, title, body_text, event_json, project, source_id, t_start, privacy_tier, valid_until
           FROM raw_events WHERE id=? AND source='notes.manual' AND kind='manual_memory_note'
             AND actor='owner' AND connector='workbench.timeline' AND deleted=0 AND body_blob_sha256 IS NULL
             AND privacy_tier IN ('shareable','redacted') AND (valid_until IS NULL OR valid_until>?)""",
        (ref, now_ms()),
    ).fetchone()
    if not row or not re.fullmatch(r"man_[0-9A-HJKMNP-TV-Z]{26}", row["source_id"]):
        return None
    links = conn.execute(
        """SELECT memory_id, 'memory' FROM memory_evidence WHERE raw_id=?
           UNION ALL SELECT decision_id, 'decision' FROM decision_evidence WHERE raw_id=? LIMIT 2""",
        (ref, ref),
    ).fetchall()
    if len(links) != 1:
        return None
    key, family = links[0]
    if key in seen or not re.fullmatch(
        ("mem_" if family == "memory" else "dec_") + r"[0-9A-HJKMNP-TV-Z]{26}", key
    ):
        return None
    args = (key, row["title"], row["body_text"], row["project"], row["privacy_tier"], now_ms())
    if family == "memory":
        meta = conn.execute(
            """SELECT kind,expires_at,tags_json,created_at FROM memories
               WHERE id=? AND title=? AND body=? AND project IS ? AND privacy_tier=?
                 AND (expires_at IS NULL OR expires_at>?) AND needs_review=0 AND deleted=0
                 AND kind IN ('preference','fact','commitment','workflow','procedure','person','episode_note','manual')
                 AND origin='manual' AND curated_by='owner' AND revision=1 AND trust_level='user_direct'
                 AND manual_edited=0 AND decayed=0 AND source_review=''
                 AND (SELECT COUNT(*) FROM memory_evidence WHERE memory_id=memories.id)=1""", args,
        ).fetchone()
    else:
        meta = conn.execute(
            """SELECT 'decision',invalid_at,NULL,valid_at FROM decisions
               WHERE id=? AND topic=? AND statement=? AND project=COALESCE(?, 'unassigned') AND privacy_tier=?
                 AND valid_at<=? AND status='active' AND invalid_at IS NULL AND superseded_by IS NULL
                 AND authority='user_confirmed' AND curated_by='owner' AND trust_level='user_direct'
                 AND revision=1 AND source_review=''
                 AND (SELECT COUNT(*) FROM decision_evidence WHERE decision_id=decisions.id)=1""", args,
        ).fetchone()
    if not meta:
        return None
    try:
        event = json.loads(row["event_json"])
        privacy = event["privacy"]
        content = event["content"]
        tags = content.get("tags", [])
        if (
            event.get("id") != ref or event.get("source") != "notes.manual"
            or event.get("kind") != "manual_memory_note" or event.get("actor") != "owner"
            or event["provenance"].get("connector") != "workbench.timeline"
            or event["provenance"].get("source_id") != row["source_id"]
            or event.get("project") != row["project"] or event.get("t_start") != row["t_start"]
            or privacy.get("device_bound") not in (None, False) or privacy.get("tier") != row["privacy_tier"]
            or content.get("text") != row["body_text"] or content.get("title") != row["title"]
            or not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)
            or (family == "memory" and tags != json.loads(meta[2]))
        ):
            return None
        tier = owner._verified_tier(conn, [ref])
        project = _project(row["project"])
        fields = [row["title"], row["body_text"], project or "", *tags]
        _assert_no_secrets(*fields)
        _assert_no_raw_ev_ids(*fields)
    except (ValueError, TypeError, KeyError, AttributeError, HTTPException):
        return None
    deadlines = [t for t in (meta[1], row["valid_until"]) if t is not None]
    return {
        "id": key, "kind": _map_sqlite_memory_kind(meta[0]), "title": row["title"],
        "body": row["body_text"], "tags": tags, "project": project, "privacy_tier": tier,
        "created_at": meta[3], "expires_at": min(deadlines, default=None),
    }


def _digest(note: dict[str, Any], ms: MarkdownMemoryStore) -> str:
    data = json.dumps(note, sort_keys=True, ensure_ascii=False)
    return _sha256_text(data + "\n" + ms.manifest_path.read_text(encoding="utf-8"))


def register_legacy_notes(
    router: APIRouter, *, store: HubStore, root: Path,
) -> Callable[[sqlite3.Connection, MarkdownMemoryStore], bool]:
    guard = threading.Lock()
    pending: dict[str, _Ref] = {}
    # Keep an empty review quiet for this session without writing to disk or
    # consulting the retired ledger on every index read. Never use this as authority.
    checked_sources: set[tuple[str, int]] = set()

    @contextmanager
    def checked():
        if not guard.acquire(blocking=False):
            raise _blocked("busy")
        try:
            ms = MarkdownMemoryStore(memory_root_dir(root))
            if (store.in_memory or store.read_only or not is_markdown_memory_active(root)
                    or markdown_memory_unavailable(root) or markdown_withdrawal_pending(root)
                    or not ms.manifest_path.is_file() or ms.manifest_path.is_symlink()):
                raise _blocked("not_applicable")
            yield ms
        except (OSError, sqlite3.Error, ValueError):
            raise _blocked("unavailable") from None
        finally:
            guard.release()

    @router.post(_PREFIX + "/preview")
    def preview(response: Response, offset: int = Query(default=0, ge=0)) -> dict[str, Any]:
        response.headers["Cache-Control"] = "no-store"
        with checked() as ms, store._tx(False) as conn:
            seen, ignored = _exclusions(ms)
            items = []
            for ref, updated in conn.execute(_ORIGINALS, (now_ms(),)):
                if _sha256_text(ref) in ignored:
                    continue
                note = _eligible(conn, ref, seen)
                if not note:
                    if len(checked_sources) < 4096:
                        checked_sources.add((_sha256_text(ref), updated))
                    continue
                if offset:
                    offset -= 1
                    continue
                if len(items) == _PAGE:
                    return {"items": items, "more": True}
                token = secrets.token_urlsafe(24)
                while len(pending) >= 128:
                    pending.pop(next(iter(pending)))
                pending[token] = _Ref(ref, _digest(note, ms), time.monotonic() + _TTL)
                items.append({**{k: v for k, v in note.items() if k != "id"}, "preview_id": token})
            return {"items": items, "more": False}

    @router.post(_PREFIX + "/confirm")
    def confirm(choice: _Choice) -> dict[str, Any]:
        if not choice.confirm:
            raise HTTPException(400, {"code": "confirmation_required"})
        with checked():
            ref = pending.pop(choice.preview_id, None)
            if not ref or ref.deadline <= time.monotonic():
                raise _blocked("preview_expired")
            with owner.write(store) as (conn, draft):
                ms = draft.ms
                seen, ignored = _exclusions(ms)
                receipt = _sha256_text(ref.source)
                note = None if receipt in ignored else _eligible(conn, ref.source, seen)
                if not note or _digest(note, ms) != ref.digest:
                    raise _blocked()
                if choice.action == "save":
                    expires = note["expires_at"]
                    card = ms.upsert_card(
                        card_id=note["id"], title=note["title"], body=note["body"], kind=note["kind"],
                        project=note["project"], tags=note["tags"], author="owner",
                        evidence_ids=[ref.source], privacy_tier=note["privacy_tier"],
                        as_of=_ms_to_date(note["created_at"]),
                        valid_at_ms=note["created_at"] if note["kind"] == "decision" else None,
                        expires_at_ms=expires, expires_at=_ms_to_date(expires) if expires else None,
                        reindex=False,
                    )
                    draft.changed.append(card.rel_path)
                manifest = ms.load_manifest()
                receipt_key = "reviewed_note_hashes" if choice.action == "save" else "dismissed_source_hashes"
                manifest.setdefault(receipt_key, []).append(receipt)
                ms._save_manifest(manifest)
            pending.clear()
            return {"ok": True, "saved": choice.action == "save"}

    return lambda conn, ms: _may_have_notes(conn, ms, checked_sources)
