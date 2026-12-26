"""Idempotent mobile feedback. Keep replay state in the same transaction as the change."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_json
from .cloud_files import safe_directory
from .mobile_grounding import commitment_versions
from .mobile_publish import assert_no_symlink
from .mobile_queue import archive_request, queue_files, read_envelope, request_id
from .models import now_ms
from .store import HubStore, HubStoreError
from .voice_privacy import restrict_recording


def _remember(store: HubStore, path: Path, data: dict[str, Any], digest: str) -> str:
    key = request_id(path, data, "request_id")
    fields = [data.get(k) for k in ("title", "body", "source_quote")]
    if any(not isinstance(v, str) or not v.strip() for v in fields):
        raise ValueError("Missing note or original quote")
    title, body, quote = (v.strip() for v in fields)
    if len(title) > 240 or len(body) > 32_000:
        raise ValueError("Oversized mobile note")
    if not isinstance(data.get("project"), (str, type(None))) or data.get("kind", "manual") not in (
        "manual",
        "fact",
        "preference",
        "commitment",
        "person",
    ):
        raise ValueError("Unsupported mobile note")
    from .md_memory_bridge import is_markdown_memory_active, remember_to_markdown

    marker = f"mobile_req:{key}"
    # For remember, the subject already is the request ID. Store the digest
    # as the deduplication key. Old receipts lack proof of the bytes received.
    binding = f"sha256:{digest}"
    md_active = is_markdown_memory_active(store.data_dir)
    with store.batch_write(), store._tx(True) as conn:
        prior = conn.execute(
            "SELECT request_id FROM mobile_receipts WHERE operation='remember' AND subject=?",
            (key,),
        ).fetchone()
        if prior is None:
            # Include tombstones from previous exports so deleting a note stays effective.
            old = conn.execute(
                """SELECT 1 FROM memories m, json_each(m.tags_json) tag
                   WHERE tag.value=? LIMIT 1""",
                (marker,),
            ).fetchone()
            if old is not None:
                return "remember_conflicts"
            if md_active:
                remember_to_markdown(
                    store,
                    title=title,
                    body=body,
                    source_quote=quote,
                    kind=data.get("kind", "manual"),
                    project=data.get("project") or None,
                    tags=["mobile", marker],
                    author="mobile-companion",
                )
            else:
                store.remember_from_agent(
                    title=title,
                    body=body,
                    source_quote=quote,
                    kind=data.get("kind", "manual"),
                    project=data.get("project") or None,
                    tags=["mobile", marker],
                    author="mobile-companion",
                    allow_local_only=False,
                )
            conn.execute(
                "INSERT INTO mobile_receipts VALUES ('remember',?,?,?)", (key, now_ms(), binding)
            )
        elif prior[0] != binding:
            return "remember_conflicts"
    # Acknowledgements deliberately carry no user text.
    receipt = path.parent.parent / "remember_receipts" / path.name
    assert_no_symlink(receipt)
    atomic_write_json(
        receipt,
        {
            "request_id": key,
            "request_sha256": digest,
            "status": "received",
            "completed_at_ms": now_ms(),
        },
    )
    return "remember_duplicates_skipped" if prior is not None else "remembered"


def _markdown_card_revision(card: Any) -> int:
    return int(
        hashlib.sha256(
            f"{card.id}|{card.updated_at}|{card.title}|{card.body}".encode(
                "utf-8", errors="ignore"
            )
        ).hexdigest()[:8],
        16,
    )


def _is_permanent_request_rejection(store: HubStore, exc: HubStoreError) -> bool:
    """Return True for deterministic per-request 400/403 content or policy rejections."""
    if store.read_only or exc.status not in (400, 403):
        return False
    msg = str(exc).lower()
    return not ("symlink" in msg or "read-only" in msg or "read only" in msg)


def _quarantine_or_record(report: dict[str, Any], folder: str, path: Path) -> None:
    try:
        archive_request(path, failed=True)
        report["quarantined_malformed"] += 1
    except (HubStoreError, OSError) as exc:
        report["ok"] = False
        report["errors"].append(f"{folder}:{type(exc).__name__}")


def _ack(store: HubStore, path: Path, data: dict[str, Any]) -> str:
    key = request_id(path, data, "ack_id")
    mid = data.get("memory_id")
    completed = data.get("completed")
    sent = data.get("created_at_ms", 0)
    if not isinstance(mid, str) or not mid.strip() or not isinstance(completed, bool):
        raise ValueError("Invalid commitment change")
    if type(sent) is not int or sent < 0 or sent > now_ms() + 300_000:
        raise ValueError("Invalid mobile clock")
    if "target_version" not in data:
        # A pre-versioning phone cannot prove which revision the user saw.
        return "commitments_ignored"
    version = data["target_version"]
    if not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version) or not sent:
        raise ValueError("Invalid commitment version")
    from .evidence_visibility import has_private_evidence
    from .md_memory import ARCHIVE_DIR, MarkdownMemoryStore, _is_expired_date
    from .md_memory_bridge import is_markdown_memory_active, memory_root_dir

    md_active = is_markdown_memory_active(store.data_dir)
    with store._tx(True) as conn:
        if md_active:
            ms = MarkdownMemoryStore(memory_root_dir(store.data_dir))
            try:
                card = ms.get_card(mid)
            except ValueError:
                card = None
            ev_ids = (
                [str(e).strip() for e in card.evidence_ids if str(e).strip()]
                if card is not None
                else []
            )
            if (
                card is None
                or card.rel_path.startswith(f"{ARCHIVE_DIR}/")
                or card.status != "active"
                or card.kind != "commitment"
                or str(card.privacy_tier or "").strip().lower() == "local_only"
                or _is_expired_date(card.expires_at)
                or not ev_ids
                or has_private_evidence(conn, ev_ids)
            ):
                return "commitments_ignored"
            rev_int = _markdown_card_revision(card)
            card_dict = {
                "id": card.id,
                "title": card.title,
                "body": card.body or card.summary,
                "kind": card.kind,
                "project": card.project,
                "tags": list(card.tags),
                "evidence_ids": ev_ids,
                "revision": rev_int,
            }
            current = commitment_versions(conn, [card_dict]).get(card.id)
            if current is None:
                return "commitments_ignored"
            if version != current.target_version or (sent, key) <= (
                current.applied_at_ms,
                current.applied_ack_id,
            ):
                return "commitments_ignored"
            if not conn.execute(
                "INSERT OR IGNORE INTO mobile_receipts VALUES ('ack_id',?,?,?)", (key, sent, mid)
            ).rowcount:
                return "commitments_ignored"
            new_tags = [t for t in card.tags if str(t).lower() != "completed"]
            if completed:
                if len(new_tags) >= 12:
                    new_tags = new_tags[:11]
                new_tags.append("completed")
            updated_card = ms.upsert_card(
                title=card.title,
                body=card.body or card.summary,
                kind=card.kind,
                scope=card.scope,
                project=card.project,
                status=card.status,
                as_of=card.as_of or None,
                expires_at=card.expires_at,
                summary=card.summary or None,
                tags=new_tags,
                author=card.author or "owner",
                evidence_ids=ev_ids,
                privacy_tier=card.privacy_tier or "shareable",
                preload_in_toc=card.preload_in_toc,
                card_id=card.id,
                rel_path=card.rel_path,
                expected_sha256=card.sha256 or None,
                reindex=True,
            )
            new_rev_int = _markdown_card_revision(updated_card)
            conn.execute(
                "INSERT OR REPLACE INTO mobile_receipts VALUES ('ack',?,?,?)", (mid, sent, key)
            )
            md_head_payload = json.dumps(
                {
                    "base_revision": current.base_revision,
                    "last_revision": new_rev_int,
                    "target_version": version,
                },
                separators=(",", ":"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO mobile_receipts VALUES ('md_head',?,?,?)",
                (mid, sent, md_head_payload),
            )
            # Mirror into mobile_commitment_heads only when a parent SQLite memories row exists
            # (mobile_commitment_heads.memory_id has REFERENCES memories(id) ON DELETE CASCADE).
            if conn.execute("SELECT 1 FROM memories WHERE id=?", (mid,)).fetchone():
                conn.execute(
                    "INSERT OR REPLACE INTO mobile_commitment_heads VALUES (?,?,?,?)",
                    (mid, current.base_revision, new_rev_int, version),
                )
            return "commitments_acked"
        active = store._active_memory_sql(conn)
        row = conn.execute(
            f"SELECT * FROM memories WHERE id=? AND kind='commitment' AND {active}", (mid,)
        ).fetchone()
        if not row:
            return "commitments_ignored"
        current = commitment_versions(conn, [store._memory_dict(conn, row)]).get(mid)
        if current is None:
            return "commitments_ignored"
        if version != current.target_version or (sent, key) <= (
            current.applied_at_ms,
            current.applied_ack_id,
        ):
            return "commitments_ignored"
        if not conn.execute(
            "INSERT OR IGNORE INTO mobile_receipts VALUES ('ack_id',?,?,?)", (key, sent, mid)
        ).rowcount:
            return "commitments_ignored"
        tags = [t for t in json.loads(row["tags_json"]) if str(t).lower() != "completed"]
        if completed:
            tags.append("completed")
        conn.execute(
            "UPDATE memories SET tags_json=?,updated_at=?,revision=revision+1 WHERE id=?",
            (json.dumps(tags, ensure_ascii=False), now_ms(), mid),
        )
        conn.execute(
            "INSERT OR REPLACE INTO mobile_receipts VALUES ('ack',?,?,?)", (mid, sent, key)
        )
        conn.execute(
            "INSERT OR REPLACE INTO mobile_commitment_heads VALUES (?,?,?,?)",
            (mid, current.base_revision, row["revision"] + 1, version),
        )
    return "commitments_acked"


def _privatize(store: HubStore, path: Path, data: dict[str, Any]) -> str:
    key = request_id(path, data, "override_id")
    seg = data.get("segment_id")
    if not isinstance(seg, str) or not seg.strip() or data.get("privacy_tier") != "local_only":
        raise ValueError("Only local-only downgrades are allowed")
    if len(seg.strip()) > 512 or "\0" in seg:
        raise ValueError("Invalid recording identity")
    if not restrict_recording(store, seg.strip(), key):
        return "privacy_pending_segment"
    return "privacy_downgraded"


def _privacy_receipt(path: Path, data: dict[str, Any]) -> None:
    """Acknowledge only a committed restriction, with no transcript or recording ID."""
    dest = path.parent.parent / "privacy_receipts" / path.name
    assert_no_symlink(dest)
    subject = path.stem + "\0" + data["segment_id"].strip().lower()
    atomic_write_json(
        dest,
        {
            "request_id": path.stem,
            "status": "restricted",
            "target_sha256": hashlib.sha256(subject.encode("utf-8")).hexdigest(),
            "completed_at_ms": now_ms(),
        },
    )


def process_mobile_feedback_queues(store: HubStore, bridge_dir: Path | str) -> dict[str, Any]:
    root = Path(bridge_dir).expanduser()
    report: dict[str, Any] = {
        "ok": True,
        "bridge_dir": str(root),
        "remembered": 0,
        "remember_conflicts": 0,
        "remember_duplicates_skipped": 0,
        "commitments_acked": 0,
        "commitments_ignored": 0,
        "privacy_downgraded": 0,
        "privacy_pending_segment": 0,
        "quarantined_malformed": 0,
        "errors": [],
    }
    assert_no_symlink(root)
    if not safe_directory(root):
        return report
    # Apply privacy before responding to any requests about the affected material.
    for folder, handler in (
        ("privacy_overrides", _privatize),
        ("commitment_acks", _ack),
        ("remember_queue", None),
    ):
        directory = root / folder
        for subdir in ("failed", "processed"):
            assert_no_symlink(directory / subdir)
        for path in queue_files(directory):
            try:
                data, digest = read_envelope(path)
                outcome = (
                    handler(store, path, data) if handler else _remember(store, path, data, digest)
                )
                report[outcome] += 1
                if outcome == "privacy_downgraded":
                    _privacy_receipt(path, data)
                if outcome == "remember_conflicts":
                    report["remember_duplicates_skipped"] += 1
                    archive_request(path, failed=True)
                elif outcome != "privacy_pending_segment":
                    archive_request(path)
            except HubStoreError as exc:
                if _is_permanent_request_rejection(store, exc):
                    _quarantine_or_record(report, folder, path)
                else:
                    report["ok"] = False
                    report["errors"].append(f"{folder}:{type(exc).__name__}")
            except (OSError, sqlite3.Error) as exc:
                report["ok"] = False
                report["errors"].append(f"{folder}:{type(exc).__name__}")
            except (ValueError, TypeError, OverflowError, RecursionError):
                _quarantine_or_record(report, folder, path)
            except Exception as exc:
                report["ok"] = False
                report["errors"].append(f"{folder}:{type(exc).__name__}")
    return report
