"""Workbench owner actions for an initialized file-backed memory library.

A single curation draft couples evidence validation, card writes and episode
receipts. Never amend source grants or fall back to the legacy artifact tables.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from context_hub import md_feed
from context_hub.evidence_visibility import (
    blob_store_for_conn,
    has_private_evidence,
    resolve_row_body,
)
from context_hub.md_curation import MarkdownDraft, _project
from context_hub.md_memory import (
    ARCHIVE_DIR,
    MarkdownCard,
    MarkdownMemoryStore,
    _assert_no_raw_ev_ids,
    _assert_no_secrets,
    _ms_to_date,
)
from context_hub.md_memory_bridge import _map_sqlite_memory_kind, memory_root_dir
from context_hub.models import (
    MemoryCurationIn,
    Privacy,
    Provenance,
    RawEventIn,
    new_ulid,
    now_ms,
    strictest_tier,
)
from context_hub.privacy import HARD_SECRET_PII_TAGS, detect_secrets, privacy_is_locked
from context_hub.store import HubStore, HubStoreError

if TYPE_CHECKING:
    from .workbench_channels_vault import (
        ChatDistillItemIn,
        SourceEventPromoteIn,
        TimelineAnnotateIn,
        TimelineCreateIn,
        TimelineFeedbackIn,
        TimelineRestoreIn,
    )


def raw_row_has_secret_lock(row: Any, *, include_individual: bool = False) -> bool:
    """Always enforce the credential firewall. Broad source grants also respect per-item limits."""
    try:
        payload = json.loads(row["event_json"])
        privacy = payload.get("privacy") or {}
        if include_individual and privacy_is_locked(privacy):
            return True
        if any(str(t).casefold() in HARD_SECRET_PII_TAGS for t in privacy.get("pii_tags") or []):
            return True
    except (TypeError, ValueError, KeyError, AttributeError):
        return True
    row_cols = set(row.keys())
    text_parts = [
        str(row["title"] or "") if "title" in row_cols else "",
        str(row["body_text"] or "") if "body_text" in row_cols else "",
    ]
    return bool(detect_secrets("\n".join(text_parts)))


def active(store: HubStore) -> bool:
    try:
        return store.markdown_authority
    except (HubStoreError, ValueError, OSError) as exc:
        raise HTTPException(409, "记忆库暂不可用，请检查目录后重试。") from exc


def cited_ids(store: HubStore, conn: sqlite3.Connection) -> set[str]:
    """Protect all cited sources, including archives and pending owner reviews."""
    if not active(store):
        return {str(row[0]) for row in conn.execute(
            "SELECT raw_id FROM memory_evidence UNION SELECT raw_id FROM decision_evidence"
        )}
    try:
        manifest = MarkdownMemoryStore(memory_root_dir(store.data_dir)).load_manifest()
        return {key for entry in manifest["entries"].values() for key in entry.get("evidence_ids") or []}
    except (ValueError, OSError) as exc:
        raise HTTPException(409, "暂时无法核对记忆引用，请检查记忆库后重试。") from exc


@contextmanager
def legacy_write(store: HubStore):
    """Keep legacy edits and related SQL changes on the same side of an owner cutover."""
    try:
        with store.batch_write(), store._legacy_memory_write() as conn:
            yield conn
    except HubStoreError as exc:
        if exc.status != 409:
            raise
        raise HTTPException(409, "记忆库已变化，请刷新后重新核对。") from None


@contextmanager
def write(store: HubStore):
    try:
        with store._curation_write() as (conn, draft):
            if draft is None:
                raise HTTPException(409, "记忆库已切换，请刷新后重试。")
            yield conn, draft
    except HubStoreError as exc:
        errors = {
            400: "内容或引用无效，请检查是否包含敏感信息。",
            403: "原文不可用，请先核对来源权限与有效期。",
            404: "记忆已移除，请刷新。",
            409: "记忆库已变化，请刷新后重新核对。",
        }
        raise HTTPException(exc.status, errors.get(exc.status, "记忆库未能保存本次更改。")) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "记忆库写入失败，请检查磁盘与权限后重试。") from exc


def _shared(tier: str | None) -> None:
    if tier == "local_only":
        raise HTTPException(403, "这条记录受保护，无法写入记忆库。请核对原文或选择其他记录。")


def _verified_tier(conn: sqlite3.Connection, ids: list[str]) -> str:
    if has_private_evidence(conn, ids):
        raise HTTPException(403, "原文属于旧版受限记录、已过期或已撤回。请到「渠道」核对原文，移除不可用的引用后重试。")
    rows = conn.execute(
        """SELECT privacy_tier, title, body_text, event_json, body_blob_sha256
           FROM raw_events WHERE id IN (SELECT value FROM json_each(?))""",
        (json.dumps(ids),),
    )
    blobs = blob_store_for_conn(conn)
    tiers = []
    for row in rows:
        if row["body_blob_sha256"]:
            full = resolve_row_body(row, blobs, strict=True)
            if full is None:
                raise HTTPException(403, "原文附件暂不可用，请先在「渠道」核对原文。")
            row = {**dict(row), "body_text": full}
        if raw_row_has_secret_lock(row, include_individual=True):
            raise HTTPException(403, "原文受保护，请核对原文或选择其他记录。")
        tiers.append(row["privacy_tier"])
    return strictest_tier(tiers)


def legacy_tier(conn: sqlite3.Connection, ids: list[str], requested: str) -> str:
    """A local SQL artifact may remain private. Publication always rechecks the whole source set."""
    if requested != "local_only":
        return strictest_tier([requested, _verified_tier(conn, ids)])
    count = conn.execute(
        """SELECT COUNT(*) FROM raw_events WHERE id IN (SELECT value FROM json_each(?))
           AND deleted=0 AND (valid_until IS NULL OR valid_until>?)
           AND source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%'""",
        (json.dumps(ids), now_ms()),
    ).fetchone()[0]
    if not ids or count != len(set(ids)):
        raise HTTPException(403, "原文已过期、已撤回或缺失，请先核对来源。")
    return requested


def episode_evidence(
    conn: sqlite3.Connection, key: str, requested: str,
) -> tuple[list[str], str | None, str]:
    episode = conn.execute("SELECT privacy_tier, project, status FROM episodes WHERE id=?", (key,)).fetchone()
    if not episode:
        raise HTTPException(404, "找不到原情景，请刷新。")
    if episode["status"] not in {"pending_curation", "manual", "curated"}:
        raise HTTPException(409, "情景已隐藏，请先在时间流核对原文。")
    if requested != "local_only":
        _shared(episode["privacy_tier"])
    ids = [row[0] for row in conn.execute(
        """SELECT raw_id FROM episode_events WHERE episode_id=?
           UNION SELECT id FROM raw_events WHERE episode_id=? LIMIT 257""", (key, key)
    )]
    if not ids or len(ids) > 256:
        raise HTTPException(409, "情景没有原文或引用过多，请先选取具体记录。")
    return ids, episode["project"], strictest_tier([requested, episode["privacy_tier"]])


def _expiry(days: int | None, scope: str | None) -> int | None:
    ttl = days or (7 if scope == "ephemeral" else 0)
    return now_ms() + ttl * 86_400_000 if ttl else None


def _tags(values: list[str]) -> list[str]:
    tags = list(dict.fromkeys(t.strip().lstrip("#") for t in values if t.strip().lstrip("#")))
    if len(tags) > 12:
        raise HTTPException(400, "最多可添加 12 个标签。")
    return tags


def _version(draft: MarkdownDraft, card: MarkdownCard) -> dict[str, Any]:
    entry = draft.ms.load_manifest()["entries"].get(card.rel_path, {})
    return {
        "id": card.id,
        "artifact_type": "decision" if card.kind == "decision" else "memory",
        "md_card_id": card.id,
        "md_rel_path": card.rel_path,
        "sha256": card.sha256,
        "revision": entry.get("revision") or entry.get("sqlite_revision") or 1,
        "privacy_tier": card.privacy_tier,
        "storage": "markdown",
    }


def create(
    store: HubStore, conn: sqlite3.Connection, draft: MarkdownDraft,
    item: TimelineCreateIn | SourceEventPromoteIn | ChatDistillItemIn,
) -> dict[str, Any]:
    _shared(item.privacy_tier)
    title, body = item.title.strip(), item.body.strip()
    if not title or not body:
        raise HTTPException(400, "标题和正文不能为空。")
    tags = _tags(item.tags)
    note = getattr(item, "note", "")
    _assert_no_secrets(title, body, note, *tags)
    _assert_no_raw_ev_ids(title, body, note, *tags)
    episode_id = getattr(item, "source_episode_id", None)
    project = (item.project or "").strip()
    requested = item.privacy_tier
    if episode_id is not None:
        ids, source_project, requested = episode_evidence(conn, episode_id, requested)
        project = project or source_project
    elif hasattr(item, "event_id"):
        ids = [item.event_id]
        row = conn.execute("SELECT project FROM raw_events WHERE id=?", (item.event_id,)).fetchone()
        if not row:
            raise HTTPException(404, "找不到原文，请刷新。")
        project = project or row["project"]
    elif hasattr(item, "evidence_ids"):
        ids = list(dict.fromkeys(e.strip() for e in item.evidence_ids))
    else:
        ids = []
    project = _project(None if item.scope == "global" or project == "unassigned" else project)
    if not ids:
        raw = store.ingest_event(RawEventIn(
            source="notes.manual", kind="manual_memory_note", actor="owner", t_start=now_ms(),
            project=project, content={"title": title, "text": body, "tags": tags},
            provenance=Provenance(connector="workbench.timeline", source_id=new_ulid("man_")),
            privacy=Privacy(tier=item.privacy_tier, device_bound=True),
        ))
        if not (raw.get("event") or {}).get("id"):
            raise HTTPException(403, "原文未能保存，请核对采集权限。")
        ids = [raw["event"]["id"]]
    source_tier = _verified_tier(conn, ids)
    tier = strictest_tier([source_tier, requested])
    expiry = _expiry(getattr(item, "expires_in_days", None), item.scope)
    if item.target_type != "decision" and tier == source_tier:
        saved = store.save_manual_memory(MemoryCurationIn(
            title=title, body=body, kind=item.target_type, scope=item.scope, project=project,
            tags=tags, expires_at=expiry, evidence_ids=ids,
        ), author="owner", sync_md=False)
        card = draft.ms.get_card(saved["id"])
    else:
        # Decisions and an explicitly stricter redaction need the file API.
        card = draft.ms.upsert_card(
            title=title, body=body, kind=_map_sqlite_memory_kind(item.target_type),
            project=project, tags=tags, author="owner", privacy_tier=tier, evidence_ids=ids,
            expires_at=_ms_to_date(expiry) if expiry else None, expires_at_ms=expiry,
            valid_at_ms=now_ms() if item.target_type == "decision" else None, reindex=False,
        )
        draft.changed.append(card.rel_path)
    if not card:
        raise HTTPException(409, "记忆未能写入，请刷新后重试。")
    if episode_id is not None:
        conn.execute(
            "UPDATE episodes SET status='curated', curated_by='owner', updated_at=? WHERE id=?",
            (now_ms(), episode_id),
        )
    return {
        **_version(draft, card), "title": title, "project": project,
        "memory_kind": item.target_type, "evidence_ids": ids,
    }


def mark_curated(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> int:
    refs = {key for item in items for key in item["evidence_ids"]}
    return conn.execute(
        """UPDATE episodes SET status='curated', curated_by='owner', updated_at=?
           WHERE status='pending_curation' AND privacy_tier IN ('redacted','shareable')
           AND id IN (
             SELECT episode_id FROM episode_events WHERE raw_id IN (SELECT value FROM json_each(?))
             UNION SELECT episode_id FROM raw_events WHERE id IN (SELECT value FROM json_each(?))
           )""",
        (now_ms(), json.dumps(sorted(refs)), json.dumps(sorted(refs))),
    ).rowcount


def _target(
    conn: sqlite3.Connection, draft: MarkdownDraft,
    item: TimelineAnnotateIn | TimelineRestoreIn | TimelineFeedbackIn, *, restore: bool = False,
) -> tuple[MarkdownCard, str]:
    card = draft.ms.get_card(item.target_id)
    if (not card or card.id != item.target_id or card.kind in {"project", "user_profile"}
            or (card.kind == "decision") != (item.artifact_type == "decision")):
        raise HTTPException(404, "找不到这条记忆，请刷新。")
    if not item.expected_sha256 or item.expected_sha256 != card.sha256:
        raise HTTPException(409, "记忆版本已变化，请刷新后重新核对。")
    revision = getattr(item, "expected_revision", None)
    if revision is not None and revision != _version(draft, card)["revision"]:
        raise HTTPException(409, "记忆版本已变化，请刷新后重新核对。")
    if not card.available() or card.superseded_by or card.status == "superseded":
        raise HTTPException(409, "记忆已失效或被新版本取代，请核对最新记录。")
    if "tentative" in {tag.casefold() for tag in card.tags}:
        raise HTTPException(409, "请先在记忆库中核对待确认的记忆与原文。")
    archived = card.rel_path.startswith(f"{ARCHIVE_DIR}/")
    if restore:
        if not archived or card.status not in {"archived", "retracted"}:
            raise HTTPException(409, "只能恢复已归档或撤回的记忆。")
    elif archived or card.status not in {"active", "needs_review"}:
        raise HTTPException(409, "记忆已归档，请先恢复。")
    note = getattr(item, "note", "") or ""
    _assert_no_secrets(note)
    _assert_no_raw_ev_ids(note)
    source = _verified_tier(conn, card.evidence_ids) if card.evidence_ids else card.privacy_tier
    return card, source


def _edit(
    store: HubStore, draft: MarkdownDraft, card: MarkdownCard, source: str, *,
    changes: TimelineAnnotateIn | None = None, status: str = "active", restore: bool = False,
) -> MarkdownCard:
    title, body, kind, tags = card.title, card.body, card.kind, card.tags
    project, expiry, date = card.project, card.expires_at_ms, card.expires_at
    tier = strictest_tier([source, card.privacy_tier])
    if changes:
        _shared(changes.privacy_tier)
        if changes.privacy_tier:
            if changes.privacy_tier == "shareable" and tier == "redacted":
                raise HTTPException(403, "这条记忆仅允许脱敏使用，请保留脱敏范围。")
            tier = strictest_tier([tier, changes.privacy_tier])
        if changes.trust_level not in {None, "user_direct"}:
            raise HTTPException(400, "手动编辑仅支持本人确认的记忆。")
        if changes.title is not None:
            title = changes.title.strip()
        if changes.body is not None:
            body = changes.body.strip()
        if changes.append_note:
            body = f"{body}\n\n[批注] {(changes.note or '').strip()}"
        if not title or not body or len(body) > 32000:
            raise HTTPException(400, "标题和正文不能为空，正文最多 32000 字。")
        if changes.kind and card.kind != "decision":
            kind = _map_sqlite_memory_kind(changes.kind)
        if changes.tags is not None:
            tags = _tags(changes.tags)
        if changes.scope == "global":
            project = None
        elif changes.project is not None:
            project = _project(changes.project)
        if changes.scope == "project" and not project:
            raise HTTPException(400, "请选择一个项目。")
        if changes.expires_in_days is not None or changes.scope == "ephemeral":
            expiry = _expiry(changes.expires_in_days, changes.scope)
            date = _ms_to_date(expiry) if expiry else None
        if changes.needs_review is not None:
            status = "needs_review" if changes.needs_review else "active"
    successor = kind == "decision" and (body != card.body or title != card.title)
    if (
        successor and card.evidence_ids and title == card.title and project == card.project
        and not tags and tier == source and not date and not expiry
        and card.status == status == "active" and card.preload_in_toc
    ):
        result = store.correct_decision(
            card.id, statement=body, evidence_ids=card.evidence_ids, author="owner",
        )
        return draft.ms.get_card(result["id"])
    edited = draft.ms.upsert_card(
        card_id=None if successor else card.id, supersedes=card.id if successor else None,
        expected_sha256=None if successor else card.sha256,
        supersedes_sha256=card.sha256 if successor else None,
        title=title, body=body, kind=kind, tags=tags, status=status,
        summary=card.summary if body == card.body else None, project=project, author="owner",
        evidence_ids=card.evidence_ids, privacy_tier=tier, expires_at=date, expires_at_ms=expiry,
        valid_at_ms=now_ms() if successor else card.valid_at_ms,
        preload_in_toc=True if restore else card.preload_in_toc, reindex=False,
    )
    draft.changed.append(edited.rel_path)
    return edited


def annotate(store: HubStore, item: TimelineAnnotateIn) -> dict[str, Any]:
    with write(store) as (conn, draft):
        card, source = _target(conn, draft, item)
        edited = _edit(store, draft, card, source, changes=item, status=card.status)
        return {
            **_version(draft, edited), "project": edited.project,
            "superseded_from": card.id if edited.id != card.id else None,
        }


def feedback(store: HubStore, item: TimelineFeedbackIn) -> dict[str, Any]:
    with write(store) as (conn, draft):
        card, source = _target(conn, draft, item)
        action = "logged"
        if item.apply_action and item.verdict in {"noise", "stale"}:
            decision = card.kind == "decision"
            if card.status == "needs_review":
                card = draft.ms.archive_card(
                    card.id, status="retracted" if decision else "archived",
                    expected_sha256=card.sha256, reindex=False,
                )
                draft.changed.append(card.rel_path)
            elif decision:
                store.retract_decision(card.id, author="owner", reason=item.verdict)
            else:
                store.delete_memory(card.id, sync_md=False)
            card = draft.ms.get_card(card.id)
            action = "retracted" if decision else "deleted"
        elif item.apply_action and item.verdict in {"accurate", "over_extrapolated"}:
            review = item.verdict == "over_extrapolated"
            card = _edit(store, draft, card, source, status="needs_review" if review else "active")
            action = "quarantined_needs_review" if review else "verified"
        return {**_version(draft, card), "project": card.project, "action_applied": action}


def restore(store: HubStore, item: TimelineRestoreIn) -> dict[str, Any]:
    with write(store) as (conn, draft):
        update_pointer = ""
        if item.diff_id:
            row = conn.execute(
                """SELECT change_type, after_snapshot FROM dream_diffs
                   WHERE id=? AND target_id=? AND target_kind=? AND status='reverted'
                     AND change_type IN ('added','updated') AND substr(dream_run_key,1,3)='md_'""",
                (item.diff_id, item.target_id, item.artifact_type),
            ).fetchone()
            if not row:
                raise HTTPException(409, "找不到对应的已撤销变更，请刷新。")
            sha, _, update_pointer = row["after_snapshot"].partition("/")
            if sha != item.expected_sha256 or bool(update_pointer) != (row["change_type"] == "updated"):
                raise HTTPException(409, "变更记录已不匹配，请刷新。")
        card, source = _target(conn, draft, item, restore=not update_pointer)
        if update_pointer:
            newer = md_feed.archived_version(conn, draft, card.id, update_pointer)
            if newer.evidence_ids:
                tier = _verified_tier(conn, newer.evidence_ids)
                newer.privacy_tier = strictest_tier([tier, newer.privacy_tier])
            restored = md_feed.replace_version(draft, card, newer)
            draft.changed.append(restored.rel_path)
        else:
            restored = _edit(store, draft, card, source, restore=True)
        result = {**_version(draft, restored), "project": restored.project}
        if item.diff_id:
            # Refresh the pointer without loading a stale SQL body or touching another receipt.
            changed = conn.execute(
                """UPDATE dream_diffs SET status='pending', reverted_at=NULL, after_snapshot=?
                   WHERE id=? AND target_id=? AND target_kind=? AND status='reverted'
                     AND change_type IN ('added','updated') AND substr(dream_run_key,1,3)='md_'""",
                (restored.sha256, item.diff_id, restored.id, item.artifact_type),
            ).rowcount
            if changed != 1:
                raise HTTPException(409, "变更记录已不匹配，请刷新。")
            result["diff"] = {"id": item.diff_id, "target_id": restored.id, "status": "pending"}
        return result
