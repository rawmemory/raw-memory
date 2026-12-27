"""Shared evidence rules for daily curation and historical rebuilds."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from typing import Any

from .dream_checkpoints import digest
from .evidence_visibility import has_private_evidence
from .models import now_ms
from .privacy import redact_sensitive_text

# Use in a query over memories. Restrict the JSON scan to rows already on hold.
PROPOSAL_SQL = """(CASE WHEN needs_review=1 THEN source_review!='' OR EXISTS(
    SELECT 1 FROM json_each(tags_json) WHERE lower(trim(value))='tentative'
) ELSE 0 END)"""

_REFERENCE = re.compile(r"\b(?:ep|ev|dec|mem)_[0-7][0-9A-HJKMNP-TV-Z]{25}\b")
_FENCE = re.compile(
    r"<(?=\s*/?\s*(?:untrusted(?:[_-]|\b)|raw_memory_headless_dream))",
    re.I,
)


def _strip_unicode_cf(text: str) -> str:
    """Strip Unicode Format (`Cf`) zero-width and bidi characters before fence matching."""
    if not text:
        return ""
    return "".join(ch for ch in text if unicodedata.category(ch) != "Cf")


def untrusted_excerpt(text: str) -> str:
    """A quoted source cannot terminate its own data section or spoof headless sentinels."""
    cleaned = _strip_unicode_cf(str(text or ""))
    return _FENCE.sub("&lt;", cleaned)


def clean_markdown(text: str) -> str:
    """Preserve generated pointers while screening the entire rendered inventory."""
    pieces = []
    start = 0
    for match in _REFERENCE.finditer(text):
        pieces.extend((redact_sensitive_text(text[start : match.start()])[0], match[0]))
        start = match.end()
    pieces.append(redact_sensitive_text(text[start:])[0])
    return "".join(pieces)


def citations(payload: dict[str, Any], allowed: set[str]) -> list[str]:
    entries = payload.get("evidence_ids")
    if not isinstance(entries, list) or not all(
        isinstance(e, str) and e in allowed for e in entries
    ):
        return []
    return list(dict.fromkeys(entries))


def review_bound_sources(conn: sqlite3.Connection, refs: set[str]) -> set[str]:
    """Identify sources already submitted to the owner, including dismissed suggestions.

    A different phrasing or a new model confidence score is not new evidence.
    A reviewed claim must retain the owner's wording. Independent new quotes
    can still support future corrections without reviving the older claim.
    """
    if not refs:
        return set()
    condition = f"""({PROPOSAL_SQL} OR
        (m.origin='manual' AND m.manual_edited=1
         AND 'owner_reviewed' IN (SELECT value FROM json_each(m.tags_json))))"""
    if len(refs) <= 256:
        # One indexed probe per supplied source for interactive and small writes.
        rows = conn.execute(
            f"""SELECT e.raw_id FROM json_each(?) x CROSS JOIN memory_evidence e
                 CROSS JOIN memories m WHERE e.raw_id=x.value AND m.id=e.memory_id
                   AND {condition}""",
            (json.dumps(sorted(refs)),),
        )
    else:
        # A full history pass has many more raw events than curated records.
        rows = conn.execute(
            f"""SELECT e.raw_id FROM memories m CROSS JOIN memory_evidence e
                 WHERE e.memory_id=m.id AND {condition}"""
        )
    return {r[0] for r in rows if r[0] in refs}


def tentative_evidence(
    payload: dict[str, Any], allowed: set[str], *, review_bound: set[str] | None = None
) -> set[str]:
    """Carry uncertainty forward by evidence ID across map, reduce, and daily synthesis.

    Legacy prompts can omit confidence. An explicit tentative observation must
    not become a confirmed rule by dropping that field during a later pass.
    """
    held: set[str] = set()
    for key in (
        "standing_rules",
        "verified_workflows",
        "global_spillover",
        "memories",
        "decisions",
        "superseded_decisions",
        "project_profiles",
        "wiki_cards",
        "user_profile",
    ):
        items = payload.get(key)
        if key == "user_profile":
            items = [items]
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            confidence = item.get("confidence")
            if isinstance(confidence, str) and confidence.strip().casefold() != "confirmed":
                held.update(citations(item, allowed))
            elif review_bound:
                held.update(review_bound.intersection(citations(item, allowed)))
    return held


def failed_ids(episodes: list[dict[str, Any]]) -> set[str]:
    return {
        sample["id"]
        for episode in episodes
        if episode.get("outcome") == "FAIL"
        for sample in episode.get("samples") or []
    }


def _is_owner_dialogue_fact(row: sqlite3.Row | None) -> bool:
    if row is None:
        return False
    return (
        str(row["kind"] or "") == "fact"
        and str(row["origin"] or "") == "manual"
        and str(row["curated_by"] or "").strip().casefold() == "owner"
    )


def derivative_allowed(conn: sqlite3.Connection, kind: str, key: str) -> bool:
    """Check *all* citations, even if an older parent row has a stale privacy tier."""
    allow_dialogue_fact = False
    if kind == "decision":
        row = conn.execute(
            """SELECT 1 FROM decisions WHERE id=? AND status='active'
               AND privacy_tier IN ('redacted', 'shareable')""",
            (key,),
        ).fetchone()
        sql = "SELECT raw_id FROM decision_evidence WHERE decision_id=?"
    elif kind == "memory":
        row = conn.execute(
            """SELECT kind, origin, curated_by FROM memories WHERE id=? AND deleted=0 AND needs_review=0
               AND privacy_tier IN ('redacted','shareable') AND COALESCE(decayed,0)=0
               AND (expires_at IS NULL OR expires_at>?)""",
            (key, now_ms()),
        ).fetchone()
        allow_dialogue_fact = _is_owner_dialogue_fact(row)
        sql = "SELECT raw_id FROM memory_evidence WHERE memory_id=?"
    else:
        return False
    return row is not None and not has_private_evidence(
        conn, [x[0] for x in conn.execute(sql, (key,))], allow_dialogue_fact=allow_dialogue_fact
    )


def eligible_annotations(store: Any, limit: int) -> list[dict[str, Any]]:
    """Do not let a historical feed snapshot reintroduce expired or revoked content."""
    result = []
    maximum = max(1, min(int(limit), 50))
    with store._tx(False) as conn:
        if store.markdown_authority:
            from .md_feed import resolve

            cards = {c.id: c for c in store._markdown_cards(conn)}
            for row in conn.execute(
                """SELECT * FROM dream_diffs WHERE status='annotated' AND user_annotation!=''
                   ORDER BY annotated_at DESC, id DESC"""
            ):
                if item := resolve(row, cards):
                    result.append({k: item[k] for k in (
                        "id", "target_kind", "target_id", "change_type", "title", "user_annotation", "annotated_at",
                    )})
                    if len(result) >= maximum:
                        break
            return result
        # Keep old snapshots, live references and feedback in the same read
        # transaction. A retracted note must not starve an older eligible one.
        candidates = conn.execute(
            """SELECT id, target_kind, target_id, change_type, title, user_annotation, annotated_at,
                      evidence_ids_json
               FROM dream_diffs
               WHERE status='annotated' AND user_annotation!=''
               ORDER BY annotated_at DESC, id DESC"""
        )
        for row in candidates:
            if not derivative_allowed(conn, row["target_kind"], row["target_id"]):
                continue
            try:
                ids = json.loads(row["evidence_ids_json"])
            except (TypeError, ValueError):
                continue
            allow_dialogue_fact = False
            if row["target_kind"] == "memory":
                mrow = conn.execute(
                    "SELECT kind, origin, curated_by FROM memories WHERE id=? AND deleted=0",
                    (row["target_id"],),
                ).fetchone()
                allow_dialogue_fact = _is_owner_dialogue_fact(mrow)
            if not isinstance(ids, list) or (
                ids and has_private_evidence(conn, ids, allow_dialogue_fact=allow_dialogue_fact)
            ):
                continue
            note = dict(row)
            note.pop("evidence_ids_json")
            result.append(note)
            if len(result) >= maximum:
                break
    return result


def annotation_revisions(notes: list[dict[str, Any]]) -> dict[str, str]:
    return {
        n["id"]: digest([n["target_kind"], n["target_id"], n["annotated_at"], n["user_annotation"]])
        for n in notes
    }


def acknowledge_annotations(store: Any, revisions: dict[str, str], parsed: dict[str, Any]) -> int:
    """An omitted or edited annotation stays pending, even when another item was saved."""
    entries = parsed.get("applied_annotation_ids")
    if not isinstance(entries, list) or not entries or not revisions:
        return 0
    ids = {v for v in entries if isinstance(v, str) and v in revisions}
    applied = 0
    with store._tx(True) as conn:
        for key in ids:
            row = conn.execute(
                """SELECT id, target_kind, target_id, annotated_at, user_annotation
                   FROM dream_diffs WHERE id=? AND status='annotated'""",
                (key,),
            ).fetchone()
            if not row or annotation_revisions([dict(row)])[key] != revisions[key]:
                continue
            conn.execute("UPDATE dream_diffs SET status='applied' WHERE id=?", (key,))
            applied += 1
    return applied


class StaleCurationError(RuntimeError):
    """A model response cannot be applied to the current inventory."""


def evidence_revisions(conn: sqlite3.Connection, ids: set[str]) -> dict[str, int]:
    """Snapshot the same SQLite view that supplied the prompt. No text leaves the DB here."""
    if not ids:
        return {}
    rows = conn.execute(
        """SELECT r.id, r.revision FROM json_each(?) refs CROSS JOIN raw_events r
           WHERE r.id=refs.value AND r.deleted=0 AND (r.valid_until IS NULL OR r.valid_until>?)""",
        (json.dumps(sorted(ids)), now_ms()),
    )
    versions = {r[0]: r[1] for r in rows}
    if len(versions) != len(ids):
        raise StaleCurationError("Curation evidence changed or expired. Prepare a fresh run.")
    return versions


def episode_snapshot(
    conn: sqlite3.Connection, episode: sqlite3.Row, *, through: int | None = None,
) -> tuple[int, str]:
    """Bind even unsampled members and the stable fields of a pending episode.

    Row IDs establish insertion order even when a collector imports older events.
    Keep only a high-water mark and digest, never a second copy of the source.
    """
    members = conn.execute(
        """SELECT r.rowid,r.id,r.episode_id,r.revision,r.privacy_tier,r.deleted,
                  (r.valid_until IS NULL OR r.valid_until>?)
           FROM episode_events ee CROSS JOIN raw_events r ON r.id=ee.raw_id
           WHERE ee.episode_id=? AND (? IS NULL OR r.rowid<=?) ORDER BY r.rowid""",
        (now_ms(), episode["id"], through, through),
    )
    rows = [tuple(row) for row in members]
    stable = [episode[k] for k in (
        "id", "project", "primary_source", "status", "privacy_tier", "title", "summary",
        "overview", "boundary_reason", "entities_json", "curated_by", "created_at",
    )]
    if through is None:
        if not rows:
            watermark = 0
        else:
            # Include any already-tombstoned raw_events on this episode so pre-snapshot
            # tail deletions never fall above the post-snapshot watermark.
            max_raw = conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM raw_events WHERE episode_id=?",
                (episode["id"],),
            ).fetchone()[0]
            watermark = max(rows[-1][0], int(max_raw or 0))
    else:
        watermark = through if rows else 0
    return (watermark, digest([stable, rows]))


def _only_appended(
    conn: sqlite3.Connection,
    key: str,
    snapshot: tuple[int, str],
    *,
    expected_rev: int,
    actual_rev: int,
) -> bool:
    episode = conn.execute("SELECT * FROM episodes WHERE id=?", (key,)).fetchone()
    if not episode or episode["status"] != "pending_curation":
        return False
    through, _ = snapshot
    if not through or episode_snapshot(conn, episode, through=through) != snapshot:
        return False
    now = now_ms()
    # A new cross-reference, tombstone, expired or private input is not a normal append.
    # Do not require r.revision=1 here because REC-184 session project inheritance
    # legitimately updates a brand-new row's project during the same ingest_event call;
    # real post-snapshot edits/withdrawals always bump episodes.revision beyond count.
    count, safe = conn.execute(
        """SELECT COUNT(*), MIN(r.episode_id IS ee.episode_id AND r.deleted=0
                  AND r.privacy_tier IN ('shareable','redacted')
                  AND (r.valid_until IS NULL OR r.valid_until>?))
           FROM episode_events ee CROSS JOIN raw_events r ON r.id=ee.raw_id
           WHERE ee.episode_id=? AND r.rowid>?""",
        (now, key, through),
    ).fetchone()
    if count <= 0 or safe != 1 or (actual_rev - expected_rev) != count:
        return False
    # Catch any post-snapshot deletion, expiry or private event on this episode even
    # when boundary_reason was already 'evidence_withdrawn' before the run and soft-delete
    # removed the event from episode_events.
    tainted = conn.execute(
        """SELECT 1 FROM raw_events r
           WHERE r.episode_id=? AND r.rowid>?
             AND (r.deleted!=0
                  OR r.privacy_tier NOT IN ('shareable','redacted')
                  OR (r.valid_until IS NOT NULL AND r.valid_until<=?))
           LIMIT 1""",
        (key, through, now),
    ).fetchone()
    return tainted is None


def check_curation_inputs(
    conn: sqlite3.Connection,
    *,
    evidence: dict[str, int],
    episodes: dict[str, int],
    memories: dict[str, int] | None = None,
    decisions: dict[str, int] | None = None,
    append_guards: dict[str, tuple[int, str]] | None = None,
) -> set[str]:
    """Call under the writer lock after inference, before any upsert, prune or acknowledgement."""
    if evidence_revisions(conn, set(evidence)) != evidence:
        raise StaleCurationError("Curation evidence changed during inference. Prepare a fresh run.")
    deferred: set[str] = set()
    for table, expected in (("episodes", episodes), ("memories", memories), ("decisions", decisions)):
        if not expected:
            continue
        rows = conn.execute(
            f"""SELECT item.id,item.revision FROM json_each(?) refs CROSS JOIN {table} item
                WHERE item.id=refs.value""",
            (json.dumps(sorted(expected)),),
        )
        actual = dict(rows)
        if actual == expected:
            continue
        changed = {key for key, rev in expected.items() if actual.get(key) != rev}
        if table == "episodes" and append_guards and len(changed) < len(expected) and all(
            key in append_guards and key in actual and actual[key] > expected[key]
            and _only_appended(
                conn,
                key,
                append_guards[key],
                expected_rev=expected[key],
                actual_rev=actual[key],
            )
            for key in changed
        ):
            deferred = changed
            continue
        raise StaleCurationError("Curation inventory changed during inference. Prepare a fresh run.")
    return deferred
