"""Recheck source permissions whenever a derivative crosses an outbound boundary."""

from __future__ import annotations

import json
import sqlite3
from enum import IntEnum
from pathlib import Path
from typing import Any

from .audio_narrative import classify_ambient_media_signal
from .blob_store import BlobStore
from .delivery import portable_sql
from .models import now_ms
from .privacy import redact_sensitive_text
from .speaker_review import supported_assessment


def blob_store_for_conn(conn: sqlite3.Connection | None) -> BlobStore | None:
    """Derive a non-creating BlobStore from a SQLite connection (file-backed or in-memory)."""
    if conn is None:
        return None
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                return BlobStore(Path(str(row[2])).parent / "blobs", create=False)
    except sqlite3.Error:
        pass
    try:
        root_row = conn.execute("SELECT rm_blob_root()").fetchone()
        if root_row and root_row[0]:
            return BlobStore(Path(str(root_row[0])), create=False)
    except sqlite3.Error:
        pass
    return None


def has_raw_blob_col(conn: sqlite3.Connection) -> bool:
    """Check whether `raw_events` exposes the `body_blob_sha256` column (legacy DB safe)."""
    try:
        return any(
            str(r[1]) == "body_blob_sha256"
            for r in conn.execute("PRAGMA table_info(raw_events)").fetchall()
        )
    except sqlite3.Error:
        return False


def _extract_blob_sha(
    body_blob_sha256: str | None = None,
    event_json: str | dict[str, Any] | None = None,
) -> str:
    digest = str(body_blob_sha256 or "").strip()
    if digest:
        return digest
    if event_json is None:
        return ""
    try:
        obj = json.loads(event_json) if isinstance(event_json, str) else event_json
    except (TypeError, ValueError):
        return ""
    if not isinstance(obj, dict):
        return ""
    content = obj.get("content")
    if isinstance(content, dict):
        return str(content.get("body_blob_sha256") or "").strip()
    return ""


def resolve_raw_body(
    body_text: str | None,
    body_blob_sha256: str | None = None,
    blobs: BlobStore | Path | str | None = None,
    *,
    event_json: str | dict[str, Any] | None = None,
    strict: bool = False,
) -> str | None:
    """Resolve full verbatim raw body from L0.5 blob store when tiered, else inline `body_text`.

    When `strict=True` and a blob digest is present alongside a `BlobStore`, returns `None` if
    the blob file is missing, symlinked, or fails SHA-256 verification (fail closed).
    """
    inline = str(body_text or "")
    digest = _extract_blob_sha(body_blob_sha256, event_json)
    if not digest or blobs is None:
        return inline
    store_obj = blobs if isinstance(blobs, BlobStore) else BlobStore(Path(blobs), create=False)
    verified = store_obj.verify_blob_text(digest)
    if verified is not None:
        return verified
    if strict:
        return None
    return inline


def resolve_row_body(
    row: sqlite3.Row | dict[str, Any],
    blobs: BlobStore | Path | str | None = None,
    *,
    conn: sqlite3.Connection | None = None,
    strict: bool = False,
) -> str | None:
    """Resolve full body text from a `raw_events` row or dict, reading L0.5 blobs when present."""
    keys = set(row.keys())
    body_text = row["body_text"] if "body_text" in keys else ""
    blob_sha = row["body_blob_sha256"] if "body_blob_sha256" in keys else None
    ev_json = row["event_json"] if "event_json" in keys else None
    eff_blobs = blobs if blobs is not None else blob_store_for_conn(conn)
    return resolve_raw_body(
        body_text,
        blob_sha,
        eff_blobs,
        event_json=ev_json,
        strict=strict,
    )


def ordinary_source(value: Any) -> bool:
    """The reserved Vault namespace is only accessible through its typed catalog."""
    return str(value or "").strip().partition(".")[0].casefold() != "vault"


def raw_scope_sql(alias: str = "", *, at_ms: int | None = None) -> str:
    """Scope on top of deleted=0. Explicit history can omit the active-time bound."""
    if alias and not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    prefix = f"{alias}." if alias else ""
    # Keep the ID/source/time range as the driving index. On a legacy
    # database without ANALYZE, an IN over multiple tiers otherwise makes
    # SQLite read the whole corpus for each small batch of graph hits.
    filters = [
        f"+{prefix}privacy_tier IN ('shareable','redacted')",
        f"{prefix}source!='vault' COLLATE NOCASE",
        f"{prefix}source NOT LIKE 'vault.%'",
    ]
    if at_ms is not None:
        filters.append(f"({prefix}valid_until IS NULL OR {prefix}valid_until>{int(at_ms)})")
    return " AND ".join(filters)


def episode_scope_sql(alias: str = "episodes", *, at_ms: int | None = None) -> str:
    """A legacy summary cannot identify which sentences came from a blocked source."""
    return evidence_sql("episode", alias, at_ms=at_ms)


def link_scope_sql(*, history: bool = False) -> str:
    """Only related() rechecks historical eligibility before returning each neighbor."""
    scope = raw_scope_sql("target", at_ms=None if history else now_ms())
    return " AND ".join(
        f"EXISTS (SELECT 1 FROM raw_events target WHERE target.id=links.{key} "
        f"AND target.deleted=0 AND {scope} "
        "AND (target.source!='voice' OR rm_voice_allowed(target.event_json,target.body_text,target.privacy_tier)>=1))"
        for key in ("src_id", "dst_id")
    )


def eligible_voice(
    row: sqlite3.Row | dict[str, Any],
    *,
    purpose: str = "memory",
    blobs: BlobStore | Path | str | None = None,
) -> dict[str, Any] | None:
    try:
        payload = json.loads(row["event_json"])
        ctx = payload.get("context", {})
    except (TypeError, ValueError, AttributeError):
        return None
    if not isinstance(ctx, dict) or row["privacy_tier"] not in {"shareable", "redacted"}:
        return None
    keys = set(row.keys())
    blob_sha = row["body_blob_sha256"] if "body_blob_sha256" in keys else None
    digest = _extract_blob_sha(blob_sha, payload)
    if digest and blobs is not None:
        full_text = resolve_raw_body(row["body_text"], digest, blobs, event_json=payload, strict=True)
        if full_text is None:
            return None
    else:
        full_text = str(row["body_text"] or "")
    voice = {"body_text": full_text, "context": ctx}
    if not supported_assessment(payload, full_text, purpose=purpose):
        return None
    if classify_ambient_media_signal(voice)["is_low_signal"]:
        return None
    return ctx


def _voice_allowed(
    event_json: str | None,
    text: str | None,
    tier: str,
    body_blob_sha256: str | None = None,
    *,
    blobs: BlobStore | Path | str | None = None,
) -> int:
    row: dict[str, Any] = {
        "event_json": event_json,
        "body_text": text,
        "privacy_tier": tier,
    }
    if body_blob_sha256:
        row["body_blob_sha256"] = body_blob_sha256
    if eligible_voice(row, blobs=blobs) is not None:
        return 2
    ctx = eligible_voice(row, purpose="moment", blobs=blobs)
    if ctx is not None and ctx.get("speaker_assessment") == "dialogue":
        return 1
    return 0


def _voice_in_index(
    event_json: str | None,
    text: str | None,
    tier: str,
    body_blob_sha256: str | None = None,
    *,
    blobs: BlobStore | Path | str | None = None,
) -> int:
    row: dict[str, Any] = {
        "event_json": event_json,
        "body_text": text,
        "privacy_tier": tier,
    }
    if body_blob_sha256:
        row["body_blob_sha256"] = body_blob_sha256
    return int(eligible_voice(row, purpose="index", blobs=blobs) is not None)


def is_voice_recall_eligible(
    row: sqlite3.Row | dict[str, Any],
    *,
    blobs: BlobStore | Path | str | None = None,
) -> bool:
    """Return True iff a voice row is visible for agent recall (manual, personal_note, or dialogue)."""
    keys = set(row.keys())
    return (
        _voice_allowed(
            row["event_json"] if "event_json" in keys else None,
            row["body_text"] if "body_text" in keys else None,
            str(row["privacy_tier"] if "privacy_tier" in keys else ""),
            row["body_blob_sha256"] if "body_blob_sha256" in keys else None,
            blobs=blobs,
        )
        >= 1
    )


def register_evidence_policy(
    conn: sqlite3.Connection,
    *,
    blobs: BlobStore | Path | str | None = None,
) -> None:
    eff_blobs: BlobStore | None
    if isinstance(blobs, BlobStore):
        eff_blobs = blobs
    elif blobs is not None:
        eff_blobs = BlobStore(Path(blobs), create=False)
    else:
        eff_blobs = blob_store_for_conn(conn)

    def _allowed_3(event_json: str | None, text: str | None, tier: str) -> int:
        return _voice_allowed(event_json, text, tier, blobs=eff_blobs)

    def _allowed_4(
        event_json: str | None, text: str | None, tier: str, blob_sha: str | None
    ) -> int:
        return _voice_allowed(event_json, text, tier, blob_sha, blobs=eff_blobs)

    def _in_index_3(event_json: str | None, text: str | None, tier: str) -> int:
        return _voice_in_index(event_json, text, tier, blobs=eff_blobs)

    def _in_index_4(
        event_json: str | None, text: str | None, tier: str, blob_sha: str | None
    ) -> int:
        return _voice_in_index(event_json, text, tier, blob_sha, blobs=eff_blobs)

    blob_root_str = str(eff_blobs.root) if eff_blobs is not None else ""
    conn.create_function("rm_voice_allowed", 3, _allowed_3, deterministic=True)
    conn.create_function("rm_voice_allowed", 4, _allowed_4, deterministic=True)
    conn.create_function("rm_voice_in_index", 3, _in_index_3, deterministic=True)
    conn.create_function("rm_voice_in_index", 4, _in_index_4, deterministic=True)
    conn.create_function("rm_blob_root", 0, lambda: blob_root_str, deterministic=True)


def lookup_only_ids(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> set[str]:
    """Full collections can keep inferred tasks. Their MEMORY.md must not preload them."""
    ids = {eid for item in items for eid in item.get("evidence_ids", [])}
    if not ids:
        return set()
    voice_pred = (
        "rm_voice_in_index(r.event_json,r.body_text,r.privacy_tier,r.body_blob_sha256)"
        if has_raw_blob_col(conn)
        else "rm_voice_in_index(r.event_json,r.body_text,r.privacy_tier)"
    )
    blocked = {
        row[0]
        for row in conn.execute(
            f"""SELECT r.id FROM json_each(?) x CROSS JOIN raw_events r
               WHERE r.id=x.value AND r.source='voice'
               AND NOT {voice_pred}""",
            (json.dumps(sorted(ids)),),
        )
    }
    return {
        m["id"] for m in items if not blocked.isdisjoint(m.get("evidence_ids", []))
    }


class Withheld(IntEnum):
    """MAX over citations assigns one reason per derivative, most serious first."""

    VISIBLE = 0
    CATALOG = 1
    EXPIRED = 2
    VOICE = 3
    RESTRICTED = 4


def citation_reason_sql(
    at_ms: int,
    *,
    for_index: bool = False,
    dialogue_fact_owner: str | None = None,
    voice_episode_owner: str | None = None,
) -> str:
    """Requires a LEFT JOIN on raw_events AS premise. Missing is restricted."""
    if for_index:
        voice_ok = "rm_voice_in_index(premise.event_json,premise.body_text,premise.privacy_tier)"
    elif dialogue_fact_owner:
        if not dialogue_fact_owner.isidentifier():
            raise ValueError("Invalid SQL alias")
        # rm_voice_allowed returns 2 for full memory eligibility, 1 for verified dialogue facts, 0 otherwise.
        # Only base-DDL columns (`kind`, `needs_review`, `origin`, `curated_by`) are referenced so
        # legacy pre-migration read-only databases remain queryable.
        voice_ok = (
            "rm_voice_allowed(premise.event_json,premise.body_text,premise.privacy_tier)>="
            f"(CASE WHEN {dialogue_fact_owner}.kind='fact' AND {dialogue_fact_owner}.needs_review=0 "
            f"AND {dialogue_fact_owner}.origin='manual' "
            f"AND LOWER(COALESCE({dialogue_fact_owner}.curated_by,''))='owner' THEN 1 ELSE 2 END)"
        )
    elif voice_episode_owner:
        if not voice_episode_owner.isidentifier():
            raise ValueError("Invalid SQL alias")
        # Summary-free primary_source='voice' episodes cannot leak suppressed clips through a
        # free-form summary/overview; their non-voice privacy/deletion/vault/expiry checks still
        # apply across every child while voice eligibility is enforced via an EXISTS(va>=1) gate
        # and per-child filtering on outbound reads.
        voice_ok = (
            f"({voice_episode_owner}.primary_source='voice' "
            f"AND TRIM(COALESCE({voice_episode_owner}.summary,''))='' "
            f"AND TRIM(COALESCE({voice_episode_owner}.overview,''))='') "
            "OR rm_voice_allowed(premise.event_json,premise.body_text,premise.privacy_tier)>=2"
        )
    else:
        voice_ok = "rm_voice_allowed(premise.event_json,premise.body_text,premise.privacy_tier)>=2"
    return f"""CASE
        WHEN premise.id IS NULL OR COALESCE(premise.deleted,1)!=0
             OR COALESCE(premise.privacy_tier,'') NOT IN ('shareable','redacted')
             OR NOT {portable_sql('premise')}
             THEN {int(Withheld.RESTRICTED)}
        WHEN premise.source='vault' COLLATE NOCASE AND premise.kind='vault_receipt'
             AND premise.connector='vault-for-agent' AND premise.privacy_tier='redacted'
             THEN {int(Withheld.CATALOG)}
        WHEN premise.source='vault' COLLATE NOCASE OR premise.source LIKE 'vault.%'
             THEN {int(Withheld.RESTRICTED)}
        WHEN premise.valid_until<={int(at_ms)} THEN {int(Withheld.EXPIRED)}
        WHEN premise.source='voice' THEN CASE
             WHEN {voice_ok}
             THEN 0 ELSE {int(Withheld.VOICE)} END
        ELSE 0 END"""


def evidence_sql(
    kind: str, alias: str = "", *, at_ms: int | None = None, for_index: bool = False
) -> str:
    """An artifact is visible only if every source can currently be used.

    Correlate on the indexed artifact ID. Never collect the entire raw corpus
    or drop a candidate after it has already consumed a slot in a ranked page.
    The voice predicate only reads the larger JSON payload on voice rows.
    """
    table, links = {
        "decision": ("decisions", "decision_evidence"),
        "memory": ("memories", "memory_evidence"),
        "episode": ("episodes", "episode_events"),
    }[kind]
    if alias and not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    owner = alias or table
    # A source can stay accessible after the owner has rejected a claim.
    # Historical successors remain navigable, explicit removals do not.
    if kind == "episode":
        # Check the original membership, before any deleted events are
        # suppressed in the display record. A summary can still quote them.
        retained = (
            f"{owner}.privacy_tier IN ('shareable','redacted') "
            f"AND {owner}.primary_source!='vault' COLLATE NOCASE "
            f"AND {owner}.primary_source NOT LIKE 'vault.%'"
        )
    else:
        retained = f"{owner}.deleted=0" if kind == "memory" else f"{owner}.status!='retracted'"
    now = now_ms() if at_ms is None else int(at_ms)
    link = f"citation.{kind}_id={owner}.id"
    # Keep the active predicate on the LEFT JOIN. This lets SQLite seek the
    # small metadata index while a tombstone still counts as a missing source
    # and blocks the entire artifact. Older read-only stores use the ID index.
    reason_sql = citation_reason_sql(
        now,
        for_index=for_index,
        dialogue_fact_owner=owner if (kind == "memory" and not for_index) else None,
        voice_episode_owner=owner if (kind == "episode" and not for_index) else None,
    )
    voice_ep_exists = ""
    if kind == "episode" and not for_index:
        # CROSS JOIN locks the correlated EXISTS to `episode_events` first so SQLite
        # never reorders it to scan all voice rows via `idx_raw_warehouse_stats`.
        voice_ep_exists = (
            f" AND (NOT ({owner}.primary_source='voice' "
            f"AND TRIM(COALESCE({owner}.summary,''))='' "
            f"AND TRIM(COALESCE({owner}.overview,''))='') "
            f"OR EXISTS ("
            f"SELECT 1 FROM {links} citation "
            f"CROSS JOIN raw_events premise ON premise.id=citation.raw_id AND premise.deleted=0 "
            f"WHERE {link} AND premise.source='voice' "
            f"AND rm_voice_allowed(premise.event_json,premise.body_text,premise.privacy_tier)>=1"
            f"))"
        )
    return f"""({retained} AND EXISTS (SELECT 1 FROM {links} citation WHERE {link})
        AND NOT EXISTS (
            SELECT 1 FROM {links} citation
            LEFT JOIN raw_events premise ON premise.id=citation.raw_id AND premise.deleted=0
            WHERE {link} AND ({reason_sql})!=0
        ){voice_ep_exists})"""


def hide_withheld_successors(conn: sqlite3.Connection, items: list[dict[str, Any]]) -> None:
    """Filter successor IDs as a batch without changing the owner's history."""
    pointers = {item["superseded_by"] for item in items if item.get("superseded_by")}
    if not pointers:
        return
    visible = {
        row[0]
        for row in conn.execute(
            f"""SELECT d.id FROM json_each(?) p CROSS JOIN decisions d
                  WHERE d.id=p.value AND d.privacy_tier IN ('shareable','redacted')
                  AND d.authority='user_confirmed' AND d.valid_at<=?
                  AND {evidence_sql('decision', 'd')}""",
            (json.dumps(sorted(pointers)), now_ms()),
        )
    }
    hidden = pointers - visible
    for item in items:
        if item.get("superseded_by") in hidden:
            item["superseded_by"] = None


def has_private_evidence(
    conn: sqlite3.Connection, ev_ids: list[str], *, allow_dialogue_fact: bool = False
) -> bool:
    """Reject the entire derivative if a citation is absent, expired, private, noisy or revoked."""
    if (
        not isinstance(ev_ids, list)
        or not ev_ids
        or any(not isinstance(i, str) or not i.strip() for i in ev_ids)
    ):
        return True
    refs = set(ev_ids)
    return not refs.issubset(
        _visible_evidence_ids(conn, refs, allow_dialogue_fact=allow_dialogue_fact)
    )


def _visible_evidence_ids(
    conn: sqlite3.Connection, ids: set[str], *, allow_dialogue_fact: bool = False
) -> set[str]:
    source = sorted(ids)
    allowed: set[str] = set()
    eff_blobs = blob_store_for_conn(conn)
    has_blob = has_raw_blob_col(conn)
    blob_col_sql = (
        ", CASE WHEN r.source='voice' THEN r.body_blob_sha256 END AS body_blob_sha256"
        if has_blob
        else ""
    )
    for start in range(0, len(source), 250):
        chunk = source[start : start + 250]
        # A long IN list plus privacy predicates can make SQLite walk the entire
        # visibility index. Drive a point lookup per citation, even without ANALYZE.
        rows = conn.execute(
            f"""SELECT r.id, r.source, r.privacy_tier,
                      CASE WHEN r.source='voice' THEN r.event_json END AS event_json,
                      CASE WHEN r.source='voice' THEN r.body_text END AS body_text{blob_col_sql}
               FROM json_each(?) AS refs CROSS JOIN raw_events AS r
               WHERE r.id=refs.value AND r.deleted=0
                 AND r.privacy_tier IN ('shareable','redacted') AND {portable_sql('r')}
                 AND r.source!='vault' COLLATE NOCASE AND r.source NOT LIKE 'vault.%'
                 AND (r.valid_until IS NULL OR r.valid_until>?)""",
            (json.dumps(chunk), now_ms()),
        ).fetchall()
        for row in rows:
            blob_sha = row["body_blob_sha256"] if has_blob else None
            if (
                row["source"] != "voice"
                or _voice_allowed(
                    row["event_json"],
                    row["body_text"],
                    row["privacy_tier"],
                    blob_sha,
                    blobs=eff_blobs,
                )
                >= (1 if allow_dialogue_fact else 2)
            ):
                allowed.add(row["id"])
    return allowed


def visible_event_links(conn: sqlite3.Connection, source: str, links: Any) -> list[dict]:
    """Check embedded producer links in bounded ID batches, including the source."""
    if not isinstance(links, list):
        return []
    valid = [link for link in links if isinstance(link, dict) and isinstance(link.get("target_id"), str)]
    ids = {link["target_id"] for link in valid}
    allowed = _visible_evidence_ids(conn, ids | {source}, allow_dialogue_fact=True)
    return [link for link in valid if link["target_id"] in allowed] if source in allowed else []


def visible_profiles(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Profile text is not attributed per sentence. One withheld citation hides the row.

    Deliberately entered owner settings predate citations. An agent-generated
    summary, a malformed citation list or even one invalid ID cannot use that exception.
    """
    candidates: list[tuple[sqlite3.Row, set[str]]] = []
    ids: set[str] = set()
    for row in rows:
        if "needs_review" in set(row.keys()) and row["needs_review"]:
            continue
        try:
            refs = json.loads(row["evidence_ids_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(refs, list) or any(not isinstance(r, str) or not r.strip() for r in refs):
            continue
        if not refs and str(row["updated_by"] or "").casefold() not in {"owner", "manual"}:
            continue
        ids.update(refs)
        candidates.append((row, set(refs)))
    allowed = _visible_evidence_ids(conn, ids)
    return [row for row, refs in candidates if refs <= allowed]


def withheld_project_refs(
    conn: sqlite3.Connection, slugs: set[str], *, check_profiles: bool = True,
    markdown_withheld: set[str] | None = None,
) -> set[str]:
    """Hide hierarchy / focus pointers to private-only projects in a bounded batch.

    Unknown projects are valid manual settings. Do not turn this into a full scan
    of raw_events on each recall.

    A verified Markdown snapshot, including an empty withheld set, replaces
    all legacy profile, memory and decision checks. L0 and episodes stay live.
    """
    if not slugs:
        return set()
    names = json.dumps(sorted(slugs))
    hidden: set[str] = set()
    if markdown_withheld is not None:
        hidden = slugs.intersection(markdown_withheld)
    elif check_profiles:
        profiles = conn.execute(
            "SELECT * FROM project_profiles "
            "WHERE project IN (SELECT value FROM json_each(?))",
            (names,),
        ).fetchall()
        hidden = {r["project"] for r in profiles} - {
            r["project"] for r in visible_profiles(conn, profiles)
        }
    # A derivative may outlive its citations. Check their current visibility
    # at the same instant as direct evidence, only for the requested projects.
    now = now_ms()
    clauses = {
        "raw_events": "deleted=0 AND source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%' "
        f"AND {portable_sql('raw_events')} "
        "AND (valid_until IS NULL OR valid_until>:now) "
        "AND (source!='voice' OR rm_voice_allowed(event_json,body_text,privacy_tier)>=2)",
        "episodes": episode_scope_sql(at_ms=now),
    }
    if markdown_withheld is None:
        clauses["decisions"] = "status='active' AND " + evidence_sql("decision", at_ms=now)
        clauses["memories"] = "needs_review=0 AND " + evidence_sql("memory", at_ms=now)
    any_seen = " OR ".join(
        f"EXISTS(SELECT 1 FROM {table} WHERE project=p.name)" for table in clauses
    )
    visible = " OR ".join(
        f"EXISTS(SELECT 1 FROM {table} WHERE project=p.name "
        f"AND privacy_tier IN ('redacted','shareable') AND {condition})"
        for table, condition in clauses.items()
    )
    hidden.update(
        r[0]
        for r in conn.execute(
            "WITH p(name) AS (SELECT value FROM json_each(:slugs)) "
            f"SELECT name FROM p WHERE NOT ({visible}) AND ({any_seen})",
            {"slugs": names, "now": now},
        )
    )
    return hidden


def safe_text(value: Any) -> str:
    return redact_sensitive_text(str(value or ""))[0]


def screened_rows(
    rows: list[sqlite3.Row] | list[dict[str, Any]],
    *,
    review_voice: bool = False,
    blobs: BlobStore | Path | str | None = None,
) -> list[Any]:
    """Apply identical voice policy before sampling in daily and historical curation."""
    purpose = "review" if review_voice else "memory"
    return [
        row
        for row in rows
        if row["source"] != "voice" or eligible_voice(row, purpose=purpose, blobs=blobs) is not None
    ]


def voice_event(
    row: sqlite3.Row | dict[str, Any],
    *,
    blobs: BlobStore | Path | str | None = None,
) -> dict[str, Any] | None:
    ctx = eligible_voice(row, purpose="moment", blobs=blobs)
    if ctx is None:
        return None
    payload = json.loads(row["event_json"])
    content = payload.get("content")
    spans = content.get("spans") if isinstance(content, dict) else None
    full_body = resolve_row_body(row, blobs) or ""
    return {
        "id": row["id"],
        "source_id": str(row["source_id"] or ""),
        "t_start": row["t_start"],
        "t_end": row["t_end"],
        "body_text": full_body,
        "context": ctx,
        "spans": spans if isinstance(spans, list) else [],
        "privacy_tier": row["privacy_tier"],
    }


def curation_rows(
    conn: sqlite3.Connection,
    episode_id: str,
    *,
    allow_local_only: bool = False,
    review_voice: bool = False,
) -> list[Any]:
    """Screen evidence before selecting the head, corrections and final feedback.

    A LIMIT on ascending rows discarded the user's last word on long sessions.
    Read one episode at a time. Fetch metadata for voice, screen frames and normalized chat replies.
    A curated cross-reference still counts for withdrawal, but is not a second
    observation. Only the source episode may supply a fresh sample. For older
    events without a source episode, use one stable linked episode.
    """
    privacy = "" if allow_local_only else "AND r.privacy_tier IN ('redacted','shareable')"
    has_blob = has_raw_blob_col(conn)
    eff_blobs = blob_store_for_conn(conn)
    blob_col_sql = ", r.body_blob_sha256" if has_blob else ""
    ai_chat_json_cond = (
        "(r.source='ai_chat' AND (r.body_text GLOB '[QA]: *' OR r.body_blob_sha256 IS NOT NULL))"
        if has_blob
        else "(r.source='ai_chat' AND r.body_text GLOB '[QA]: *')"
    )
    rows = conn.execute(
        f"""SELECT r.id, r.source, r.kind, r.actor, r.title, r.body_text{blob_col_sql}, r.t_start,
                   r.privacy_tier, r.episode_id, CASE WHEN r.source='voice'
                     OR r.kind IN ('ocr','chat_ocr','screen_ocr','visible_message')
                     OR {ai_chat_json_cond} THEN r.event_json END AS event_json
            FROM episode_events ee CROSS JOIN raw_events r ON r.id = ee.raw_id
            WHERE ee.episode_id = ? AND r.deleted = 0 AND r.source != 'vault' AND r.source NOT LIKE 'vault.%'
              AND (r.episode_id = ee.episode_id OR (COALESCE(r.episode_id,'')='' AND ee.episode_id=(
                  SELECT MIN(s.episode_id) FROM episode_events s WHERE s.raw_id=r.id
              )))
              AND (r.valid_until IS NULL OR r.valid_until > ?) {privacy}
            ORDER BY +r.t_start ASC, r.rowid ASC""",
        (episode_id, now_ms()),
    ).fetchall()
    screened = screened_rows(rows, review_voice=review_voice, blobs=eff_blobs)
    if not has_blob or eff_blobs is None:
        return screened
    hydrated: list[Any] = []
    for row in screened:
        blob_sha = row["body_blob_sha256"]
        if blob_sha:
            full_text = resolve_raw_body(
                row["body_text"],
                blob_sha,
                eff_blobs,
                event_json=row["event_json"],
            )
            if full_text != row["body_text"]:
                item = dict(row)
                item["body_text"] = full_text
                hydrated.append(item)
                continue
        hydrated.append(row)
    return hydrated


def unchanged_index_inputs(
    conn: sqlite3.Connection, kind: str, versions: dict[str, tuple[int, int]]
) -> set[str]:
    """Recheck content revisions and visibility under the final writer lock."""
    if kind == "raw":
        table, scope = "raw_events", "deleted=0 AND " + raw_scope_sql()
    else:
        table, scope = "episodes", episode_scope_sql()
    ids = list(versions)
    current: set[str] = set()
    for start in range(0, len(ids), 500):
        rows = conn.execute(
            f"""SELECT id, revision, updated_at FROM {table}
                WHERE id IN (SELECT value FROM json_each(?)) AND {scope}""",
            (json.dumps(ids[start:start + 500]),),
        )
        current.update(
            r["id"] for r in rows
            if versions.get(r["id"]) == (r["revision"], r["updated_at"])
        )
    return current
