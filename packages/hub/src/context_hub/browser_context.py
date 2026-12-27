"""Local browser objects, derived from evidence without changing raw records.

Only the Workbench owner can use this projection. Its disposable index contains
identifiers and measurements, never titles, bodies, URLs, form fields or labels.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import sqlite3
import stat
import threading
from collections import OrderedDict, defaultdict
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .blob_store import (
    FTS_CHUNK_SIZE,
    MAX_BLOB_FTS_CHUNKS,
    MAX_FTS_CHUNKS_PER_EVENT,
    BlobStore,
)
from .browser_discovery import signal as _browser_signal
from .browser_evidence import browser_evidence, digest
from .browser_ingest import OBJECT_KINDS, observation_only
from .browser_quality import preview
from .models import now_ms
from .privacy import redact_sensitive_text, scrub_inline_urls
from .tokenizer import _CJK_RUN, _WORD_RUN, _en_stem, extract_salient_query_units, normalize_text

_VIEW = ("object_view", "feed_view")
_ITEM = (*OBJECT_KINDS, "feed_view", "feed_reaction")
_RELATIONS = {
    "liked": ("like", "unlike"), "saved": ("save", "unsave"), "reposted": ("repost", "unrepost"),
    "upvoted": ("upvote", "unupvote"), "downvoted": ("downvote", "undownvote"),
    "followed": ("follow", "unfollow"), "bookmarked": ("added", "removed"), "noted": ("note",),
    "pinned": ("pin",), "clipped": ("clip",),
}
_CHANGES = {verb: (relation, index == 0) for relation, verbs in _RELATIONS.items()
            for index, verb in enumerate(verbs)}
_EVIDENCE = {"bookmark": "snapshot", "bookmark_change": "snapshot_diff", "content_note": "extension_command"}
_KINDS = {*_ITEM, "page_read", "page_pin", "page_visit", "excerpt", "content_note", "page_activity", "reading_progress",
          "link_follow", "bookmark", "bookmark_change", "bookmark_reconcile", "search_query"}
_J = dict[str, Any]


def _key(*parts: Any) -> str:
    # Local, opaque 128-bit join keys keep compound indexes small. Full
    # evidence, profile and visit identifiers stay on the original records.
    return digest(*parts)[:32]


def _url(raw: Any) -> str:
    if isinstance(raw, str):
        try:
            u = urlsplit(raw)
            if u.scheme in ("http", "https") and u.hostname and not u.username and not u.password:
                return raw
        except ValueError:
            pass
    return ""


def _on_item(event: _J) -> bool:
    # Selected text can belong to a specific post or to the page itself.
    return event["kind"] in _ITEM or (event["kind"] == "content_note" and "item_ref" in event["context"])


def _strings(event: _J) -> _J:
    ctx, content = event["context"], event["content"]
    page = _url(content.get("url_norm") or content.get("url"))
    item = _on_item(event)
    url = _url(ctx.get("item_url")) if item else page
    if item and url and urlsplit(url).hostname != urlsplit(page).hostname:
        url = ""
    title, text = preview(event["kind"], ctx, content)
    return {
        "title": title,
        "author": str(content.get("author") or "")[:96],
        "text": text,
        "url": url, "page_url": page, "domain": (urlsplit(url or page).hostname or "").rstrip("."),
    }


def _identity(event: _J, ev: _J, raw_id: str) -> tuple[str, str, str]:
    """Never equate history and extension visits or merge by a title or timestamp."""
    kind = event["kind"]
    ctx = event["context"]
    profile, visit = ev["profile_ref"], ev["visit_ref"]
    scope = profile or visit or raw_id
    if _on_item(event):
        source = ev.get("object_source", "permalink")
        item_type = ev.get("item_type", "post")
        href = _url(ctx.get("item_url")) if source == "permalink" else ""
        scope = (visit or raw_id) if source == "local" else scope
        page = urlsplit(_url(event["content"].get("url_norm")))
        key = [page.scheme, page.netloc.lower(), ev.get("item_ref") or raw_id, href]
    elif kind in ("bookmark", "bookmark_change", "bookmark_reconcile"):
        source, item_type, key = "identifier", "bookmark", ev.get("bookmark_ref") or raw_id
    else:
        source = "page"
        item_type = "search" if kind == "search_query" else "page"
        key = ev["page_ref"] or raw_id
    return _key("object-v1", scope, item_type, source, key), item_type, source


def _fact(row: sqlite3.Row) -> tuple | None:
    event = json.loads(row["event_json"])
    kind, rid = row["kind"], row["id"]
    if kind not in _KINDS or event.get("kind") != kind:
        return None
    ev = browser_evidence(event)
    if ev["capture_method"] == "unknown" or (_on_item(event) and not ev.get("item_ref")):
        return None
    if kind == "content_note" and (ev["action"] != "note" or ev["action_source"] != "extension_command"):
        return None
    oid, item_type, _ = _identity(event, ev, rid)
    info = _strings(event)
    if kind in ("page_visit", "page_read") and not info["title"] and not info["text"]:
        # A placeholder contributes no exposure, but a scoped MV3 visit
        # can still be the exact origin of a separate link observation.
        binding = None
        if ev["capture_method"] == "mv3" and ev["profile_ref"] and ev["visit_ref"]:
            binding = _key("page-visit", ev["visit_ref"])
        return rid, oid, kind, None, None, None, binding, row["valid_until"], None, 0
    action = ev.get("bookmark_change") or ev["action"]
    if action in ("unknown", "none"):
        action = ""
    # A real body beats a title; neither can be displaced by a loading
    # screen, even after a long visit or a late metadata-only update.
    fields_mask = int(bool(info["title"])) + 2 * int(bool(info["text"]))
    priority = (8 if info["text"] else 4 if info["title"] else int(bool(info["url"])))
    if (kind == "excerpt" or ev.get("note_target") == "selection") and info["text"]:
        # Keep a full article as the preview if it survives alongside a clip.
        priority = 6
    elif fields_mask:
        priority += int(bool(info["title"])) + int(bool(info["author"]))
        priority += int(bool(ev.get("item_published_at_ms")))
    elif info["author"]:
        priority += 1
    ctx = event["context"]
    binding = None
    seq = ctx.get("view_seq")
    if ev["profile_ref"]:
        if kind in _VIEW and ev["visit_ref"]:
            match = re.fullmatch(r"mv3:([\w-]+)#(?:view|object)-([1-9]\d*)", row["source_id"])
            if match and match[1] == ctx.get("visit_id"):
                seq = int(match[2])
                binding = _key(ev["visit_ref"], ev["item_ref"], seq)
        elif kind == "link_follow" and ev.get("from_visit_ref") and ev.get("from_item_ref") and ctx.get("view_seq"):
            binding = _key(ev["from_visit_ref"], ev["from_item_ref"], ctx["view_seq"])
        elif kind == "link_follow" and ev.get("from_visit_ref") and not ev.get("from_item_ref"):
            binding = _key("page-visit", ev["from_visit_ref"])
        elif item_type == "page" and ev["visit_ref"] and ev["capture_method"] == "mv3":
            binding = _key("page-visit", ev["visit_ref"])
    # Only fields used across multiple events belong in the index.
    # Resolve the chosen snapshot's remaining fields once, at display time.
    meta = {"rank": priority, "domain_key": _key(info["domain"]) if info["domain"] else None}
    if ev["visit_ref"]:
        meta["visit_ref"] = ev["visit_ref"][:32]
    if kind in ("page_pin", "excerpt") and ev.get("action_source") == "extension_command":
        meta["action_source"] = "extension_command"
    if kind == "bookmark_reconcile":
        fields = ("bookmark_state",)
    elif kind == "content_note":
        # A right-click is a deliberate mark. It does not measure exposure,
        # prove a platform reaction, or supply the page clock for a post.
        fields = ("note_target",)
    elif kind in _ITEM:
        if type(seq) is int and seq > 0 and ev["profile_ref"] and ev["visit_ref"]:
            meta["seq"] = seq
        fields = ("reaction_evidence", "played_ms", "playback_ms", "duration_ms")
    else:
        fields = ("visits", "history_duration_ms", "foreground_ms", "scroll_depth", "viewport_coverage",
                  "focus_count", "article_estimate")
    meta.update((k, ev[k]) for k in fields if ev.get(k) is not None)
    if "visits" in meta:
        meta["visits"] = [part["visit_ref"][:32] for part in meta["visits"]]
    return rid, oid, kind, row["t_start"], row["t_end"], action, binding, row["valid_until"], _encoded(meta), fields_mask


def _encoded(obj: _J) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _summarize(rows: list[sqlite3.Row]) -> tuple:
    # Rows are sorted by physical action start, never delivery/checkpoint order.
    states: _J = {}
    visits: set[str] = set()
    ends: dict[str, int] = {}
    foreground: dict[str, int] = {}
    focuses: dict[str, int] = {}
    estimate = None
    view_ms = count = wall = played = duration = history = 0
    scroll = coverage = None
    last_action = None
    best_rank = -1
    latest = 0
    # Match a reaction only to its own exposure, never to a plausible
    # earlier view of the same post. Deliveries may arrive out of order.
    exposures = set()
    reactions = []
    interaction = None
    for row in rows:
        meta = json.loads(row["meta"])
        rid, kind, at, end, verb = (row[k] for k in ("raw_id", "kind", "at_ms", "end_ms", "action"))
        outgoing = row["outgoing"]
        if outgoing:
            latest = max(latest, at)
            continue
        latest = max(latest, end)
        if meta["rank"] >= best_rank:
            best_rank, best_id, best = meta["rank"], rid, meta
        visit = meta.get("visit_ref")
        if visit:
            visits.add(visit)
        visits.update(meta.get("visits", ()))
        if kind in ("object_action", "feed_reaction"):
            interaction = "reaction"
            reactions.append((kind == "object_action", visit, meta.get("seq")))
        elif kind in ("bookmark", "bookmark_change", "search_query", "page_pin", "excerpt", "content_note"):
            interaction = kind
        elif kind == "media_progress" and meta.get("playback_ms"):
            interaction = "playback"
        if kind in _VIEW:
            if meta.get("seq") and meta["rank"] >= 4:
                exposures.add((kind == "object_view", visit, meta["seq"]))
            count += 1
            # Overlapping representations of the same item in one visit
            # should not double-count foreground time.
            key = visit or rid
            view_ms += max(0, end - max(at, ends.get(key, 0)))
            ends[key] = max(ends.get(key, 0), end)
        elif kind == "media_progress":
            wall += meta.get("playback_ms", 0)
            played += meta.get("played_ms", 0)
            duration = meta.get("duration_ms", duration)
        elif kind not in _ITEM:
            if visit and "foreground_ms" in meta:
                foreground[visit] = max(foreground.get(visit, 0), meta["foreground_ms"])
            if visit and "focus_count" in meta:
                focuses[visit] = max(focuses.get(visit, 0), meta["focus_count"])
            if meta.get("article_estimate"):
                estimate = meta["article_estimate"]
            if "scroll_depth" in meta:
                scroll = max(scroll or 0, meta["scroll_depth"])
            if "viewport_coverage" in meta:
                coverage = max(coverage or 0, meta["viewport_coverage"])
            history += meta.get("history_duration_ms", 0)
        # The initial native snapshot establishes presence, never a new
        # click. Subsequent diffs are observations and may be sync-driven.
        if kind == "bookmark":
            states.setdefault("bookmarked", {"value": True, "observed_at_ms": at, "evidence_id": rid,
                                               "evidence": "snapshot"})
        if kind == "bookmark_reconcile":
            value = {"present": True, "absent": False}.get(meta.get("bookmark_state"))
            states["bookmarked"] = {"value": value, "observed_at_ms": at, "evidence_id": rid,
                                    "evidence": "snapshot_resume"}
            continue
        if not verb or kind == "link_follow":
            continue
        evidence = _EVIDENCE.get(kind, meta.get("action_source") or meta.get("reaction_evidence", "observed"))
        last_action = {"action": verb, "at_ms": at, "evidence": evidence, "evidence_id": rid}
        if verb in _CHANGES:
            field, value = _CHANGES[verb]
            prev = states.get(field)
            # A rollback does not establish a new state or prove a prior one.
            if evidence == "rolled_back":
                continue
            if evidence not in ("ui_transition", "snapshot_diff", "extension_command") or (
                prev and prev["observed_at_ms"] == at and prev["value"] != value
            ):
                value = None
            states[field] = {"value": value, "observed_at_ms": at, "evidence_id": rid, "evidence": evidence}
            if field == "noted":
                states[field]["note_target"] = meta["note_target"]
            if value and field in ("upvoted", "downvoted"):
                opposite = "downvoted" if field == "upvoted" else "upvoted"
                other = states.get(opposite)
                if other and other["value"] is True:
                    # A vote change alone cannot prove how a second control
                    # resolved, especially when the UI updated both at once.
                    if other["observed_at_ms"] == at:
                        states[field].update(value=None, evidence="conflict")
                    other.update(value=None, observed_at_ms=at, evidence_id=rid, evidence="conflict")
    attention = {
        "visible_ms": view_ms, "visits": len(visits), "views": count, "foreground_ms": sum(foreground.values()),
        "history_ms": history, "playback_ms": wall, "played_ms": played, "duration_ms": duration or None,
        "article_estimate": estimate, "focus_count": sum(focuses.values()) or None,
        "scroll_depth": scroll, "viewport_coverage": coverage,
    }
    pointers = [best_id, rows[-1]["raw_id"]]
    if last_action:
        pointers.append(last_action["evidence_id"])
    pointers.extend(v["evidence_id"] for v in states.values())
    if interaction:
        level, reason = 2, interaction
    elif best_rank >= 8:
        level, reason = 2, "body"
    elif best_rank >= 4:
        level, reason = 1, "title"
    else:
        level, reason = 0, "navigation_or_empty"
    linked = sum(target in exposures for target in reactions)
    summary = {
        "first_seen_ms": rows[0]["at_ms"], "last_seen_ms": latest, "attention": attention,
        "relationship": states, "last_action": last_action, "history_count": len(rows),
        "evidence_ids": list(dict.fromkeys(pointers)), "privacy_tier": "local_only",
    }
    return (rows[0]["oid"], latest, max(view_ms, attention["foreground_ms"], wall), best_id,
            best.get("domain_key"), _encoded(summary), level, reason, count, len(reactions), linked)


# Install only after first use. The collection path never parses JSON for this
# index. Revisions / withdrawals queue a single id in the same transaction.
_DDL = (
    "CREATE TABLE IF NOT EXISTS browser_dirty (id TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS browser_fact (
        raw_id TEXT PRIMARY KEY, oid TEXT NOT NULL, kind TEXT NOT NULL, at_ms INTEGER, end_ms INTEGER,
        action TEXT, binding TEXT, expires INTEGER, meta TEXT, fields INTEGER, origin TEXT)""",
    "CREATE INDEX IF NOT EXISTS b_fact_oid ON browser_fact(oid,at_ms,raw_id)",
    "CREATE INDEX IF NOT EXISTS b_fact_origin ON browser_fact(origin,at_ms,raw_id) WHERE origin IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS b_fact_bind ON browser_fact(binding) WHERE binding IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS b_fact_expires ON browser_fact(expires) WHERE expires IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS browser_object (
        oid TEXT PRIMARY KEY, latest INTEGER, attention INTEGER, best_id TEXT, domain_key TEXT, summary TEXT,
        level INTEGER, reason TEXT, views INTEGER, eligible INTEGER, linked INTEGER)""",
    "CREATE INDEX IF NOT EXISTS b_object_time ON browser_object(level DESC,latest DESC,oid DESC) WHERE best_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS b_object_attention ON browser_object(level DESC,attention DESC,oid DESC) WHERE best_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS b_object_domain ON browser_object(domain_key,level DESC,latest DESC,oid DESC) WHERE best_id IS NOT NULL",
    """CREATE TABLE browser_quality_v3 (
        hidden_objects INTEGER, title_only_objects INTEGER, content_objects INTEGER,
        views INTEGER, merged_views INTEGER, eligible_actions INTEGER, linked_actions INTEGER)""",
    "INSERT INTO browser_quality_v3 VALUES(0,0,0,0,0,0,0)",
    *(
        f"""CREATE TRIGGER IF NOT EXISTS browser_dirty_{op} AFTER {op} ON raw_events
            WHEN {condition} BEGIN
            INSERT INTO browser_dirty(id) VALUES({alias}.id) ON CONFLICT DO NOTHING;
            END"""
        for op, alias, condition in (
            ("insert", "new", "new.source='browser' AND new.deleted=0"),
            ("update", "new", "new.source='browser' OR old.source='browser'"),
            ("delete", "old", "old.source='browser'"),
        )
    ),
)
_VERSION = "browser_quality_v3"
_BATCH = 500


def _refresh(conn: sqlite3.Connection, now: int) -> None:
    changed = {r[0] for r in conn.execute("SELECT id FROM browser_dirty LIMIT ?", (_BATCH,))}
    changed.update(r[0] for r in conn.execute(
        "SELECT raw_id FROM browser_fact WHERE expires <= ? LIMIT ?", (now, _BATCH),
    ))
    if not changed:
        return
    ids = json.dumps(list(changed))
    affected: set[str] = set()
    bindings: set[str] = set()
    for oid, binding, origin in conn.execute(
        "SELECT oid,binding,origin FROM browser_fact WHERE raw_id IN (SELECT value FROM json_each(?))", (ids,),
    ):
        affected.add(oid)
        if origin:
            affected.add(origin)
        if binding:
            bindings.add(binding)
    facts = []
    # Keep the batch as the outer relation. A source-first plan scans every
    # browser event even when only one checkpoint changed.
    for row in conn.execute(
        """SELECT r.id,r.kind,r.source_id,r.t_start,r.t_end,r.event_json,r.valid_until
             FROM json_each(?) j CROSS JOIN raw_events r ON r.id=j.value
            WHERE r.source='browser' AND r.deleted=0 AND (r.valid_until IS NULL OR r.valid_until>?)""", (ids, now),
    ):
        fact = _fact(row)
        if fact:
            facts.append(fact)
            affected.add(fact[1])
            if fact[6]:
                bindings.add(fact[6])
    conn.execute("DELETE FROM browser_fact WHERE raw_id IN (SELECT value FROM json_each(?))", (ids,))
    conn.executemany(
        "INSERT INTO browser_fact VALUES(?,?,?,?,?,?,?,?,?,?,NULL)", facts,
    )
    # Navigation belongs to the destination and, if unambiguous, the exact
    # originating exposure. Repair both ends on late delivery or withdrawal.
    if bindings:
        keys = json.dumps(list(bindings))
        links = conn.execute(
            """SELECT raw_id,binding,origin,oid FROM browser_fact
               WHERE binding IN (SELECT value FROM json_each(?)) AND kind='link_follow'""", (keys,),
        ).fetchall()
        if links:
            origins = dict(conn.execute(
                """SELECT binding,min(oid) FROM browser_fact
                   WHERE binding IN (SELECT value FROM json_each(?)) AND kind!='link_follow'
                   GROUP BY binding HAVING count(DISTINCT oid)=1""", (keys,),
            ))
            for rid, key, before, destination in links:
                after = origins.get(key)
                if after == destination:
                    after = None  # one evidence row for a same-page navigation
                if before != after:
                    affected.update(v for v in (before, after) if v)
                    conn.execute("UPDATE browser_fact SET origin=? WHERE raw_id=?", (after, rid))
    keys = json.dumps(list(affected))
    groups = defaultdict(list)
    empty = set()
    for row in conn.execute(
        """SELECT oid,raw_id,kind,at_ms,end_ms,action,meta,0 AS outgoing FROM browser_fact
           WHERE oid IN (SELECT value FROM json_each(?))
           UNION ALL
           SELECT origin,raw_id,kind,at_ms,end_ms,action,meta,1 FROM browser_fact
           WHERE origin IN (SELECT value FROM json_each(?))
           ORDER BY 1,4,2""", (keys, keys),
    ):
        if row["meta"] is None:
            empty.add(row["oid"])
        else:
            groups[row["oid"]].append(row)
    # Update the counters in the same transaction, only for touched objects.
    # Polling the owner list must never require a full scan of the archive.
    delta = [0] * 7

    def adjust(level, views, eligible, linked, sign):
        delta[level] += sign
        delta[3] += sign * views
        delta[4] += sign * max(0, views - 1)
        delta[5] += sign * eligible
        delta[6] += sign * linked

    for row in conn.execute(
        "SELECT level,views,eligible,linked FROM browser_object WHERE oid IN (SELECT value FROM json_each(?))", (keys,)
    ):
        adjust(*row, -1)
    conn.execute("DELETE FROM browser_object WHERE oid IN (SELECT value FROM json_each(?))", (keys,))
    summaries = []
    for oid, rows in groups.items():
        if oid in empty and all(r["outgoing"] for r in rows):
            continue  # An outbound link has no content for its source page.
        summaries.append(_summarize(rows))
        empty.discard(oid)
    summaries.extend((oid, None, None, None, None, None, 0, None, 0, 0, 0) for oid in empty)
    for summary in summaries:
        adjust(summary[6], *summary[8:], 1)
    conn.executemany("INSERT INTO browser_object VALUES(?,?,?,?,?,?,?,?,?,?,?)", summaries)
    conn.execute("""UPDATE browser_quality_v3 SET hidden_objects=hidden_objects+?,
        title_only_objects=title_only_objects+?, content_objects=content_objects+?, views=views+?,
        merged_views=merged_views+?, eligible_actions=eligible_actions+?, linked_actions=linked_actions+?""", delta)
    conn.execute("DELETE FROM browser_dirty WHERE id IN (SELECT value FROM json_each(?))", (ids,))


def _installed(conn: sqlite3.Connection) -> str | None:
    # A downgrade can rebuild v2 and leave stale v3 counters. Prefer v2 then.
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('browser_quality_v2', ?) ORDER BY name LIMIT 1",
        (_VERSION,),
    ).fetchone()
    return row[0] if row else None


def _pending(conn: sqlite3.Connection, now: int) -> bool:
    return bool(conn.execute("SELECT 1 FROM browser_dirty LIMIT 1").fetchone()
                or conn.execute("SELECT 1 FROM browser_fact WHERE expires <= ? LIMIT 1", (now,)).fetchone())


def _snapshot(conn: sqlite3.Connection, query):
    """Return a consistent snapshot, releasing the writer between backfill chunks.

    An idle read acquires no write lock. Check invalidations inside the same
    snapshot as the result so a concurrent delete cannot leave a stale preview.
    """
    now = now_ms()
    if conn.in_transaction:
        raise ValueError("A dedicated autocommit connection is required")
    while True:
        with conn:
            conn.execute("BEGIN")
            if _installed(conn) == _VERSION and not _pending(conn, now):
                return query()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            version = _installed(conn)
            if version == "browser_quality_v2":
                # Only visits previously credited with text can change grade.
                # Keep pending invalidations and reuse the normal bounded refresh.
                conn.execute("DROP TABLE IF EXISTS browser_quality_v3")
                conn.execute("ALTER TABLE browser_quality_v2 RENAME TO browser_quality_v3")
                conn.execute("""INSERT OR IGNORE INTO browser_dirty(id)
                                SELECT raw_id FROM browser_fact WHERE kind='page_visit' AND (fields & 2) != 0""")
            elif not version:
                # Previous releases had no quality columns. Rebuild only
                # disposable projections from live raw evidence on first use.
                conn.execute("DROP TABLE IF EXISTS browser_object")
                conn.execute("DROP TABLE IF EXISTS browser_fact")
                for statement in _DDL:
                    conn.execute(statement)
                conn.execute(
                    """INSERT OR IGNORE INTO browser_dirty(id)
                       SELECT id FROM raw_events WHERE source='browser' AND deleted=0"""
                )
            _refresh(conn, now)


def _decode(cursor: str | None, key: str) -> tuple[int, str] | None:
    if not cursor:
        return None
    parts = cursor.split(".")
    if (len(parts) != 3 or parts[0] != key or not re.fullmatch(r"[0-9]{1,18}", parts[1])
            or not re.fullmatch(r"[\w-]{1,128}", parts[2])):
        raise ValueError("Invalid browser cursor")
    return int(parts[1]), parts[2]


def _blobs_for_conn(conn: sqlite3.Connection) -> BlobStore | None:
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                return BlobStore(Path(str(row[2])).parent / "blobs", create=False)
    except (sqlite3.Error, OSError, ValueError):
        return None
    return None


def _public(row: sqlite3.Row) -> _J:
    summary = json.loads(row["summary"])
    raw = json.loads(row["event_json"])
    info = _strings(raw)
    if not info["title"]:
        info["title"] = re.sub(r"^(.{3,64}?) (?=\1)", "", info["text"], count=1)[:100]
    for key in _RELATIONS:
        summary["relationship"].setdefault(key, {"value": None, "observed_at_ms": None, "evidence_id": None,
                                                  "evidence": None})
    ev = browser_evidence(raw)
    _, item_type, source = _identity(raw, ev, row["best_id"])
    summary["attention"].update({k: ev.get(k) for k in ("word_count", "han_chars", "latin_words")})
    cols = row.keys()
    body_char_len = int(row["body_char_len"] or 0) if "body_char_len" in cols else 0
    has_blob = bool(str(row["body_blob_sha256"] or "").strip()) if "body_blob_sha256" in cols else False
    full_len = max(body_char_len, len(str(raw["content"].get("text") or "")))
    return {
        **{k: ev.get(k) for k in ("profile_ref", "browser", "engine", "capture_method")},
        "type": item_type, "object_source": source,
        "quality": {"level": ("hidden", "title_only", "content" if row["reason"] == "body" else "action")[row["level"]],
                    "reason": row["reason"]},
        **summary, **info, "id": row["oid"], "content_evidence_id": row["best_id"],
        "truncated": ev.get("truncated", False) or full_len > 512 or (has_blob and body_char_len == 0),
        "page_ref": ev.get("page_ref"), "published_at_ms": ev.get("item_published_at_ms"),
    }


_ALNUM_RUN = re.compile(r"[a-z0-9]+")
_RAW_FTS_CHAR_CAP = MAX_FTS_CHUNKS_PER_EVENT * FTS_CHUNK_SIZE
_RAW_CHUNKS_CHAR_CAP = MAX_BLOB_FTS_CHUNKS * FTS_CHUNK_SIZE
_FTS_DIRECT_CAP = 4500
_OBS_AUTHOR_ITEM_KINDS_SQL = (
    "('object_view', 'object_action', 'media_progress', 'feed_view', "
    "'feed_reaction', 'page_read', 'content_note', 'page_pin', 'excerpt')"
)
_OBS_LOCATOR_KINDS_SQL = (
    "('object_view', 'object_action', 'media_progress', 'feed_view', "
    "'feed_reaction', 'content_note', 'reading_progress', 'link_follow', "
    "'bookmark_change', 'bookmark_reconcile')"
)
_OBS_SIDE_KINDS_SQL = (
    "('object_view', 'object_action', 'media_progress', 'feed_view', "
    "'feed_reaction', 'page_read', 'content_note', 'page_pin', 'excerpt', "
    "'reading_progress', 'link_follow', 'bookmark_change', 'bookmark_reconcile')"
)
_NO_JSON_META_KINDS_SQL = (
    "('page_visit', 'search_query', 'bookmark', 'reading_progress', "
    "'link_follow', 'bookmark_change', 'bookmark_reconcile', 'page_activity')"
)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False


def _browser_fts_query(q: str) -> str:
    """Build a sanitized FTS5 AND query aligned with `tokenizer.index_tokens()`.

    Returns `""` for punctuation-only, non-ASCII/non-CJK, or 1-char ASCII queries
    so callers cleanly fall back to bounded SQL verification without FTS errors.
    """
    norm = normalize_text(q).strip()
    if not norm:
        return ""
    clauses: list[str] = []
    seen: set[str] = set()
    for match in _CJK_RUN.finditer(norm):
        run = match.group(0)
        if len(run) == 1:
            expr = f'"{run}"'
            if expr not in seen:
                seen.add(expr)
                clauses.append(expr)
        else:
            for idx in range(len(run) - 1):
                expr = f'"{run[idx : idx + 2]}"'
                if expr not in seen:
                    seen.add(expr)
                    clauses.append(expr)

    alnum_matches = list(_ALNUM_RUN.finditer(norm))
    has_strong_clause = bool(clauses) or any(len(m.group(0)) >= 2 for m in alnum_matches)
    for match in alnum_matches:
        tok = match.group(0)
        at_start = match.start() == 0
        at_end = match.end() == len(norm)
        if len(tok) == 1 and (at_start or at_end):
            if has_strong_clause:
                continue
            return ""
        expr = f'"{tok}"*' if (at_end and len(tok) >= 2) else f'"{tok}"'
        if expr not in seen:
            seen.add(expr)
            clauses.append(expr)
    if not clauses:
        return ""
    return " AND ".join(clauses[:32])


def _blob_matches_query(
    blobs: BlobStore | None,
    sha: str,
    q_low: str,
    blob_cache: dict[str, bool],
) -> bool:
    """Fail-closed on-demand SHA-256 blob verification for a single candidate digest."""
    if blobs is None or not sha:
        return False
    cached = blob_cache.get(sha)
    if cached is not None:
        return cached
    verified = blobs.verify_blob_text(sha)
    matched = verified is not None and q_low in verified.lower()
    blob_cache[sha] = matched
    return matched


def _browser_fts_side_oids(
    conn: sqlite3.Connection,
    *,
    q: str,
    q_low: str,
    fts_expr: str,
    blobs: BlobStore | None,
    blob_cache: dict[str, bool],
) -> tuple[set[str], set[str]]:
    """Collect exact-matched `side_oids` and candidate `chunk_oids` not covered by `raw_fts`.

    Returns `(exact_side_oids, chunk_candidate_oids)`:
      - `exact_side_oids`: already verified matches for `content.author`, `context.item_url`,
        observation-only `locator`, enriched `page_visit` authors, and uncovered over-length
        L0.5 blobs (`local_only` > 57.6k chars or any tier > 614.4k chars).
      - `chunk_candidate_oids`: browser objects with `body_char_len > 57.6k` (`shareable`) whose
        `raw_chunks_fts` entries matched `fts_expr`, intersected via `raw_fts_rowids` without
        ever scanning `raw_chunks_fts_content` across non-browser channels.
    """
    side_oids: set[str] = set()
    chunk_cand_oids: set[str] = set()

    if q_low.isascii():
        obs_sql = f"""
            SELECT DISTINCT f.oid
            FROM raw_events x
            CROSS JOIN browser_fact f ON f.raw_id = x.id
            WHERE x.deleted = 0 AND x.source = 'browser'
              AND x.kind IN {_OBS_SIDE_KINDS_SQL}
              AND f.meta IS NOT NULL
              AND (
                  (x.kind IN {_OBS_LOCATOR_KINDS_SQL}
                   AND instr(lower(COALESCE(x.locator, '')), lower(?)) > 0)
                  OR (x.kind IN {_OBS_AUTHOR_ITEM_KINDS_SQL}
                      AND instr(lower(COALESCE(x.event_json, '')), lower(?)) > 0
                      AND (
                          instr(lower(COALESCE(json_extract(x.event_json, '$.content.author'), '')), lower(?)) > 0
                          OR instr(lower(COALESCE(json_extract(x.event_json, '$.context.item_url'), '')), lower(?)) > 0
                      ))
              )
        """
        obs_args: tuple[Any, ...] = (q, q, q, q)
    else:
        obs_sql = f"""
            SELECT DISTINCT f.oid
            FROM raw_events x
            CROSS JOIN browser_fact f ON f.raw_id = x.id
            WHERE x.deleted = 0 AND x.source = 'browser'
              AND x.kind IN {_OBS_SIDE_KINDS_SQL}
              AND f.meta IS NOT NULL
              AND (
                  (x.kind IN {_OBS_LOCATOR_KINDS_SQL}
                   AND instr(lower(COALESCE(x.locator, '')), lower(?)) > 0)
                  OR (x.kind IN {_OBS_AUTHOR_ITEM_KINDS_SQL}
                      AND (
                          instr(lower(COALESCE(json_extract(x.event_json, '$.content.author'), '')), lower(?)) > 0
                          OR instr(lower(COALESCE(json_extract(x.event_json, '$.context.item_url'), '')), lower(?)) > 0
                      ))
              )
        """
        obs_args = (q, q, q)
    for row in conn.execute(obs_sql, obs_args).fetchall():
        side_oids.add(str(row["oid"]))

    # Single covering-index pass over `idx_raw_active_browser_breakdown_cov` for:
    #   (a) enriched/non-history `page_visit` rows that may carry `content.author`
    #   (b) over-length browser rows (`body_char_len > 57,600`) beyond `raw_fts` truncation.
    cov_rows = conn.execute(
        """
        SELECT f.oid, f.raw_id, cov.kind, cov.body_char_len
        FROM (
            SELECT r.id, r.kind, r.body_char_len
            FROM raw_events r
            WHERE r.deleted = 0 AND r.source = 'browser'
              AND (
                  r.body_char_len > ?
                  OR (r.kind = 'page_visit'
                      AND (r.connector NOT LIKE 'read-for-agent/%' OR r.body_char_len > 512))
              )
        ) cov
        CROSS JOIN browser_fact f ON f.raw_id = cov.id
        WHERE f.meta IS NOT NULL AND (f.fields & 2) != 0
        """,
        (_RAW_FTS_CHAR_CAP,),
    ).fetchall()
    if not cov_rows:
        return side_oids, chunk_cand_oids

    pv_ids = [str(r["raw_id"]) for r in cov_rows if str(r["kind"]) == "page_visit"]
    if pv_ids:
        pv_author_cond = (
            "instr(lower(COALESCE(x.event_json, '')), lower(?)) > 0 "
            "AND instr(lower(COALESCE(json_extract(x.event_json, '$.content.author'), '')), lower(?)) > 0"
            if q_low.isascii()
            else "instr(lower(COALESCE(json_extract(x.event_json, '$.content.author'), '')), lower(?)) > 0"
        )
        pv_args: tuple[Any, ...] = (json.dumps(pv_ids), q, q) if q_low.isascii() else (json.dumps(pv_ids), q)
        for row in conn.execute(
            f"""
            SELECT DISTINCT f.oid
            FROM json_each(?) j
            CROSS JOIN browser_fact f ON f.raw_id = j.value
            CROSS JOIN raw_events x ON x.id = j.value
            WHERE x.deleted = 0 AND x.source = 'browser' AND {pv_author_cond}
            """,
            pv_args,
        ).fetchall():
            side_oids.add(str(row["oid"]))

    long_ids = [str(r["raw_id"]) for r in cov_rows if int(r["body_char_len"] or 0) > _RAW_FTS_CHAR_CAP]
    if long_ids:
        long_meta = conn.execute(
            """
            SELECT f.oid, x.id, x.privacy_tier, x.body_char_len, x.body_blob_sha256
            FROM json_each(?) j
            CROSS JOIN browser_fact f ON f.raw_id = j.value
            CROSS JOIN raw_events x ON x.id = j.value
            WHERE x.deleted = 0 AND x.source = 'browser'
              AND NULLIF(x.body_blob_sha256, '') IS NOT NULL
            """,
            (json.dumps(long_ids),),
        ).fetchall()
        has_chunks_fts = _has_table(conn, "raw_chunks_fts")
        has_rowid_map = has_chunks_fts and _has_table(conn, "raw_fts_rowids")
        chunk_check_pairs: list[tuple[str, str]] = []
        direct_blob_pairs: list[tuple[str, str]] = []
        for lm in long_meta:
            oid = str(lm["oid"])
            if oid in side_oids:
                continue
            tier = str(lm["privacy_tier"] or "")
            clen = int(lm["body_char_len"] or 0)
            sha = str(lm["body_blob_sha256"] or "")
            if has_chunks_fts and tier != "local_only" and clen <= _RAW_CHUNKS_CHAR_CAP:
                chunk_check_pairs.append((str(lm["id"]), oid))
            else:
                direct_blob_pairs.append((oid, sha))

        if chunk_check_pairs:
            # Intersect only these few (> 57.6k) shareable browser rows against `raw_chunks_fts`
            # using `raw_fts_rowids` (zero `raw_chunks_fts_content` reads).
            if has_rowid_map:
                pair_rids = [rid for rid, _ in chunk_check_pairs]
                rid_to_oid = dict(chunk_check_pairs)
                tracked = conn.execute(
                    """
                    SELECT m.raw_id, m.fts_rowid
                    FROM json_each(?) j
                    CROSS JOIN raw_fts_rowids m ON m.raw_id = j.value AND m.tbl = 'raw_chunks_fts'
                    """,
                    (json.dumps(pair_rids),),
                ).fetchall()
                if tracked:
                    chunk_rowid_to_oid: dict[int, str] = {
                        int(t["fts_rowid"]): rid_to_oid[str(t["raw_id"])] for t in tracked
                    }
                    try:
                        for mr in conn.execute(
                            "SELECT rowid FROM raw_chunks_fts WHERE raw_chunks_fts MATCH ?",
                            (fts_expr,),
                        ).fetchall():
                            hit_oid = chunk_rowid_to_oid.get(int(mr[0]))
                            if hit_oid is not None:
                                chunk_cand_oids.add(hit_oid)
                    except sqlite3.OperationalError:
                        chunk_cand_oids.update(oid for _, oid in chunk_check_pairs)
                else:
                    chunk_cand_oids.update(oid for _, oid in chunk_check_pairs)
            else:
                chunk_cand_oids.update(oid for _, oid in chunk_check_pairs)

        if blobs is not None:
            for oid, sha in direct_blob_pairs:
                if oid not in side_oids and _blob_matches_query(blobs, sha, q_low, blob_cache):
                    side_oids.add(oid)

    return side_oids, chunk_cand_oids


def _batch_verify_oids(
    conn: sqlite3.Connection,
    oids: list[str],
    *,
    q: str,
    q_low: str,
    blobs: BlobStore | None,
    blob_cache: dict[str, bool],
) -> set[str]:
    """Batch inline substring check + lazy fail-closed SHA-256 blob verification for bounded `oids`."""
    if not oids:
        return set()
    oids_json = json.dumps(oids)
    matched = {
        str(r["oid"])
        for r in conn.execute(
            f"""
            SELECT DISTINCT f.oid
            FROM json_each(?) j
            CROSS JOIN browser_fact f ON f.oid = j.value
            CROSS JOIN raw_events x ON x.id = f.raw_id
            WHERE f.meta IS NOT NULL AND x.deleted = 0 AND x.source = 'browser' AND (
                (f.fields & 1 AND instr(lower(x.title), lower(?))) OR
                (f.fields & 2 AND instr(lower(x.body_text), lower(?))) OR
                instr(lower(x.locator), lower(?)) OR
                ((f.kind NOT IN {_NO_JSON_META_KINDS_SQL} OR (f.fields & 2) != 0)
                 AND (instr(lower(json_extract(x.event_json, '$.content.author')), lower(?)) OR
                      instr(lower(json_extract(x.event_json, '$.context.item_url')), lower(?)))))
            """,
            (oids_json, q, q, q, q, q),
        ).fetchall()
    }
    if blobs is not None and len(matched) < len(oids):
        remaining = [oid for oid in oids if oid not in matched]
        for br in conn.execute(
            """
            SELECT DISTINCT f.oid, x.body_blob_sha256
            FROM json_each(?) j
            CROSS JOIN browser_fact f ON f.oid = j.value
            CROSS JOIN raw_events x ON x.id = f.raw_id
            WHERE f.meta IS NOT NULL AND (f.fields & 2) != 0
              AND x.deleted = 0 AND x.source = 'browser'
              AND NULLIF(x.body_blob_sha256, '') IS NOT NULL
            """,
            (json.dumps(remaining),),
        ).fetchall():
            oid = str(br["oid"])
            if oid in matched:
                continue
            if _blob_matches_query(blobs, str(br["body_blob_sha256"]), q_low, blob_cache):
                matched.add(oid)
    return matched


def _hydrate_object_rows(
    conn: sqlite3.Connection,
    ordered_oids: list[str],
) -> list[sqlite3.Row]:
    """Fetch full `browser_object` + `raw_events` payload ONLY for the final winning `oid`s."""
    if not ordered_oids:
        return []
    rows = conn.execute(
        """
        SELECT o.*, r.event_json, r.body_blob_sha256, r.body_char_len
        FROM json_each(?) j
        CROSS JOIN browser_object o ON o.oid = j.value
        CROSS JOIN raw_events r ON r.id = o.best_id
        WHERE o.best_id IS NOT NULL AND r.deleted = 0 AND r.source = 'browser'
        """,
        (json.dumps(ordered_oids),),
    ).fetchall()
    by_oid = {str(r["oid"]): r for r in rows}
    return [by_oid[oid] for oid in ordered_oids if oid in by_oid]


def _search_object_rows(
    conn: sqlite3.Connection,
    *,
    q: str,
    col: str,
    where: list[str],
    args: list[Any],
    limit: int,
    blobs: BlobStore | None,
) -> list[sqlite3.Row]:
    """Indexed FTS5-backed text search over `browser_object` without full scans or disk-wide blob sweeps."""
    target = limit + 1
    q_low = q.lower()
    blob_cache: dict[str, bool] = {}
    where_sql = " AND ".join(where)
    fts_expr = _browser_fts_query(q)

    has_raw_fts = bool(fts_expr) and _has_table(conn, "raw_fts")
    if has_raw_fts:
        has_raw_fts = conn.execute("SELECT 1 FROM raw_fts LIMIT 1").fetchone() is not None

    fts_rowids: set[int] | None = None
    if has_raw_fts:
        try:
            fts_rowids = {
                int(r[0])
                for r in conn.execute(
                    "SELECT rowid FROM raw_fts WHERE raw_fts MATCH ?",
                    (fts_expr,),
                ).fetchall()
            }
        except sqlite3.OperationalError:
            fts_rowids = None

    if fts_rowids is not None:
        side_oids, chunk_cand_oids = _browser_fts_side_oids(
            conn,
            q=q,
            q_low=q_low,
            fts_expr=fts_expr,
            blobs=blobs,
            blob_cache=blob_cache,
        )
        if not fts_rowids and not side_oids and not chunk_cand_oids:
            return []

        if len(fts_rowids) <= _FTS_DIRECT_CAP:
            cand_oids = set(side_oids) | set(chunk_cand_oids)
            if fts_rowids:
                if _has_table(conn, "raw_fts_content"):
                    for row in conn.execute(
                        """
                        SELECT DISTINCT f.oid
                        FROM json_each(?) j
                        CROSS JOIN raw_fts_content c ON c.id = j.value
                        CROSS JOIN browser_fact f ON f.raw_id = c.c0
                        WHERE f.meta IS NOT NULL
                        """,
                        (json.dumps(sorted(fts_rowids)),),
                    ).fetchall():
                        cand_oids.add(str(row["oid"]))
                else:
                    for row in conn.execute(
                        """
                        SELECT DISTINCT f.oid
                        FROM raw_fts ft
                        CROSS JOIN browser_fact f ON f.raw_id = ft.raw_id
                        WHERE raw_fts MATCH ? AND f.meta IS NOT NULL
                        """,
                        (fts_expr,),
                    ).fetchall():
                        cand_oids.add(str(row["oid"]))
            if not cand_oids:
                return []
            # Select ONLY key columns while filtering + sorting; hydrate `event_json` for <= target winners.
            ordered_oids = [
                str(row["oid"])
                for row in conn.execute(
                    f"""
                    SELECT o.oid
                    FROM json_each(?) j
                    CROSS JOIN browser_object o ON o.oid = j.value
                    CROSS JOIN raw_events r ON r.id = o.best_id
                    WHERE {where_sql}
                    ORDER BY o.level DESC, o.{col} DESC, o.oid DESC
                    """,
                    (json.dumps(sorted(cand_oids)), *args),
                ).fetchall()
            ]
            winning_oids: list[str] = []
            verify_batch_size = max(target, 64)
            for idx in range(0, len(ordered_oids), verify_batch_size):
                chunk = ordered_oids[idx : idx + verify_batch_size]
                to_verify = [oid for oid in chunk if oid not in side_oids]
                verified = _batch_verify_oids(
                    conn, to_verify, q=q, q_low=q_low, blobs=blobs, blob_cache=blob_cache
                )
                for oid in chunk:
                    if oid in side_oids or oid in verified:
                        winning_oids.append(oid)
                        if len(winning_oids) >= target:
                            return _hydrate_object_rows(conn, winning_oids)
            return _hydrate_object_rows(conn, winning_oids)

        # High-frequency term path (> _FTS_DIRECT_CAP FTS postings): stream `browser_object`
        # key columns via covering `idx_raw_citation_state` (zero `r.event_json` reads) and
        # intersect against `fts_rowids` via covering `raw_fts_rowids`.
        has_rowid_map = (
            _has_table(conn, "raw_fts_rowids")
            and conn.execute("SELECT 1 FROM raw_fts_rowids LIMIT 1").fetchone() is not None
        )
        if has_rowid_map:
            winning_oids = []
            last_key: tuple[int, int, str] | None = None
            batch_size = 256
            always_cand = side_oids | chunk_cand_oids
            while len(winning_oids) < target:
                if last_key is None:
                    batch = conn.execute(
                        f"""
                        SELECT o.oid, o.level, o.{col}
                        FROM browser_object o
                        CROSS JOIN raw_events r ON r.id = o.best_id
                        WHERE {where_sql}
                        ORDER BY o.level DESC, o.{col} DESC, o.oid DESC
                        LIMIT ?
                        """,
                        (*args, batch_size),
                    ).fetchall()
                else:
                    batch = conn.execute(
                        f"""
                        SELECT o.oid, o.level, o.{col}
                        FROM browser_object o
                        CROSS JOIN raw_events r ON r.id = o.best_id
                        WHERE {where_sql} AND (o.level, o.{col}, o.oid) < (?, ?, ?)
                        ORDER BY o.level DESC, o.{col} DESC, o.oid DESC
                        LIMIT ?
                        """,
                        (*args, *last_key, batch_size),
                    ).fetchall()
                if not batch:
                    break
                tail_row = batch[-1]
                last_key = (int(tail_row["level"]), int(tail_row[col]), str(tail_row["oid"]))
                batch_oids = [str(r["oid"]) for r in batch]
                hit_oids: set[str] = {oid for oid in batch_oids if oid in always_cand}
                for fr in conn.execute(
                    """
                    SELECT f.oid, m.fts_rowid
                    FROM json_each(?) j
                    CROSS JOIN browser_fact f ON f.oid = j.value
                    CROSS JOIN raw_fts_rowids m ON m.raw_id = f.raw_id AND m.tbl = 'raw_fts'
                    WHERE f.meta IS NOT NULL
                    """,
                    (json.dumps(batch_oids),),
                ).fetchall():
                    if int(fr["fts_rowid"]) in fts_rowids:
                        hit_oids.add(str(fr["oid"]))
                need_verify = [oid for oid in batch_oids if oid in hit_oids and oid not in side_oids]
                verified = _batch_verify_oids(
                    conn, need_verify, q=q, q_low=q_low, blobs=blobs, blob_cache=blob_cache
                )
                for oid in batch_oids:
                    if oid not in hit_oids:
                        continue
                    if oid in side_oids or oid in verified:
                        winning_oids.append(oid)
                        if len(winning_oids) >= target:
                            break
                if len(batch) < batch_size:
                    break
                batch_size = min(1024, batch_size * 2)
            return _hydrate_object_rows(conn, winning_oids)

    # Bounded streaming fallback (punctuation-only / 1-char ASCII / non-FTS DBs):
    # streams key columns only, evaluates inline predicates per batch, and verifies blobs lazily.
    winning_oids = []
    last_key = None
    batch_size = 256
    while len(winning_oids) < target:
        if last_key is None:
            batch = conn.execute(
                f"""
                SELECT o.oid, o.level, o.{col}
                FROM browser_object o
                CROSS JOIN raw_events r ON r.id = o.best_id
                WHERE {where_sql}
                ORDER BY o.level DESC, o.{col} DESC, o.oid DESC
                LIMIT ?
                """,
                (*args, batch_size),
            ).fetchall()
        else:
            batch = conn.execute(
                f"""
                SELECT o.oid, o.level, o.{col}
                FROM browser_object o
                CROSS JOIN raw_events r ON r.id = o.best_id
                WHERE {where_sql} AND (o.level, o.{col}, o.oid) < (?, ?, ?)
                ORDER BY o.level DESC, o.{col} DESC, o.oid DESC
                LIMIT ?
                """,
                (*args, *last_key, batch_size),
            ).fetchall()
        if not batch:
            break
        tail_row = batch[-1]
        last_key = (int(tail_row["level"]), int(tail_row[col]), str(tail_row["oid"]))
        batch_oids = [str(r["oid"]) for r in batch]
        verified = _batch_verify_oids(
            conn, batch_oids, q=q, q_low=q_low, blobs=blobs, blob_cache=blob_cache
        )
        for oid in batch_oids:
            if oid in verified:
                winning_oids.append(oid)
                if len(winning_oids) >= target:
                    break
        if len(batch) < batch_size:
            break
        batch_size = min(1024, batch_size * 2)
    return _hydrate_object_rows(conn, winning_oids)


def list_objects(
    conn: sqlite3.Connection, *, limit: int = 30, cursor: str | None = None, q: str = "", domain: str = "",
    days: int = 0, state: str = "", action: str = "", sort: str = "recent",
) -> _J:
    """Objects with matching activity, plus their full surviving observed state."""
    if not 1 <= limit <= 100 or not 0 <= days <= 36500 or len(q) > 256 or len(domain) > 255:
        raise ValueError("Invalid browser query bounds")
    if sort not in ("recent", "attention") or (action and not re.fullmatch(r"[a-z_]{1,32}", action)):
        raise ValueError("Invalid browser filter")
    col = "latest" if sort == "recent" else "attention"
    q = q.strip()
    key = digest("clean-v3", q, domain, days, state, action, sort)[:16]
    # A deliberate navigation/activity lookup can inspect otherwise hidden
    # steps. Free text never promotes an empty visit to content.
    include_steps = action in ("link_follow", "link_click", "button_click", "control_click",
                               "submit", "scroll", "foreground")
    minimum = 0 if include_steps else 1 if q else 2
    where, args = ["o.best_id IS NOT NULL", "r.deleted=0", "r.source='browser'", "o.level>=?"], [minimum]
    if cursor:
        grade, _, suffix = cursor.partition(".")
        bounds = _decode(suffix, key)
        if grade not in ("0", "1", "2") or int(grade) < minimum or not bounds:
            raise ValueError("Invalid browser cursor")
        where.append(f"(o.level,o.{col},o.oid) < (?,?,?)")
        args.extend((int(grade), *bounds))
    since = now_ms() - days * 86_400_000 if days else 0
    if days:
        where.append("o.latest>=?")
        args.append(since)
    if domain:
        where.append("o.domain_key=?")
        args.append(_key(domain.strip().lower().rstrip(".")))
    if state in _RELATIONS:
        where.append("json_extract(o.summary,?)=1")
        args.append("$.relationship." + state + ".value")
    elif state in ("unconfirmed", "rolled_back"):
        where.append("json_extract(o.summary,'$.last_action.evidence')=?")
        args.append(state)
    elif state:
        raise ValueError("Invalid browser state")
    if action:
        target = "(a.oid=o.oid OR a.origin=o.oid)" if action == "link_follow" else "a.oid=o.oid"
        where.append(f"EXISTS (SELECT 1 FROM browser_fact a WHERE {target} AND a.at_ms>=? AND a.action=?)")
        args.extend((since, action))

    def load():
        if q:
            rows = _search_object_rows(
                conn,
                q=q,
                col=col,
                where=where,
                args=args,
                limit=limit,
                blobs=_blobs_for_conn(conn),
            )
        else:
            rows = conn.execute(
                f"""
                SELECT o.*,r.event_json,r.body_blob_sha256,r.body_char_len
                FROM browser_object o JOIN raw_events r ON r.id=o.best_id
                WHERE {' AND '.join(where)} ORDER BY o.level DESC,o.{col} DESC,o.oid DESC LIMIT ?""",
                (*args, limit + 1),
            ).fetchall()
        tail = rows[limit - 1] if len(rows) > limit else None
        quality = dict(conn.execute("SELECT * FROM browser_quality_v3").fetchone())
        quality["total_objects"] = sum(quality[k] for k in ("hidden_objects", "title_only_objects", "content_objects"))
        return {"items": [_public(r) for r in rows[:limit]], "content_is_untrusted_data": True, "quality": quality,
                "next_cursor": f"{tail['level']}.{key}.{tail[col]}.{tail['oid']}" if tail else None}

    return _snapshot(conn, load)


def object_detail(
    conn: sqlite3.Connection, object_id: str, *, limit: int = 30, cursor: str | None = None,
) -> _J | None:
    if not 1 <= limit <= 100:
        raise ValueError("Invalid browser page size")
    key = digest("history", object_id)[:16]
    bounds = _decode(cursor, key)

    def load():
        blobs = _blobs_for_conn(conn)
        summary = conn.execute(
            """SELECT o.*,r.event_json,r.body_blob_sha256,r.body_char_len
               FROM browser_object o JOIN raw_events r ON r.id=o.best_id
               WHERE o.oid=? AND r.deleted=0 AND r.source='browser'""", (object_id,),
        ).fetchone()
        if not summary:
            return None
        cutoff = bounds or (2**63 - 1, "")
        rows = conn.execute(
            """SELECT f.*,r.event_json,r.body_blob_sha256,r.body_char_len FROM (
                 SELECT * FROM browser_fact WHERE oid=? AND meta IS NOT NULL AND (at_ms,raw_id)<(?,?)
                 UNION ALL
                 SELECT * FROM browser_fact WHERE origin=? AND (at_ms,raw_id)<(?,?)
               ) f JOIN raw_events r ON r.id=f.raw_id
               WHERE r.deleted=0 AND r.source='browser' ORDER BY f.at_ms DESC,f.raw_id DESC LIMIT ?""",
            (object_id, *cutoff, object_id, *cutoff, limit + 1),
        ).fetchall()
        history = []
        for r in rows[:limit]:
            event = json.loads(r["event_json"])
            ev = browser_evidence(event)
            info = _strings(event)
            if r["kind"] == "content_note":
                # Keep the full marked passage available on demand even when
                # another observation supplies the object's list preview.
                info["note_target"] = ev.get("note_target")
                if info["note_target"] == "selection":
                    sha = str(r["body_blob_sha256"] or "").strip()
                    resolved_text: str | None = None
                    if sha and blobs is not None:
                        try:
                            resolved_text = str(blobs.get_text(sha, offset=0, limit=4096).get("text") or "")
                        except (FileNotFoundError, ValueError, OSError, UnicodeDecodeError):
                            resolved_text = None
                    info["text"] = (
                        resolved_text
                        if resolved_text is not None
                        else str(event["content"].get("text") or "")[:4096]
                    )
            history.append({
                **info, "kind": r["kind"], "evidence_id": r["raw_id"],
                "at_ms": r["at_ms"], "end_ms": r["end_ms"], "action": r["action"] or None,
                "evidence": _EVIDENCE.get(r["kind"], ev.get("reaction_evidence") or ev.get("action_source")),
                "action_source": ev.get("action_source"),
                "visible_ms": ev.get("item_visible_ms"),
                "source_object_id": r["origin"], "target_object_id": r["oid"] if r["kind"] == "link_follow" else None,
                "direction": ("outgoing" if r["origin"] == object_id else "incoming")
                if r["kind"] == "link_follow" else None,
                "source_url": _url(event["content"].get("source_url")),
                "foreground_ms": None if r["kind"] in (*_ITEM, "content_note") else ev.get("foreground_ms"),
                **{k: ev.get(k) for k in ("playback_ms", "played_ms", "duration_ms", "visit_ref", "from_visit_ref",
                                         "scroll_depth", "viewport_coverage", "word_count",
                                         "history_duration_ms", "browser", "profile_ref", "window_ref", "tab_ref",
                                         "focus_count", "article_estimate", "content_observed_at_ms", "content_source",
                                         "page_ref", "item_published_at_ms", "truncated")},
            })
        tail = rows[limit - 1] if len(rows) > limit else None
        return {"item": _public(summary), "history": history, "content_is_untrusted_data": True,
                "next_cursor": f"{key}.{tail['at_ms']}.{tail['raw_id']}" if tail else None}

    return _snapshot(conn, load)


_AGENT_HIGH_SIGNAL_KINDS = ("page_pin", "excerpt", "bookmark", "page_read", "page_visit")
_AGENT_DELIBERATE_KINDS = frozenset({"page_pin", "excerpt", "bookmark"})
_AGENT_TRACKER_RE = re.compile(r"\b([A-Za-z]{2,10}-\d{1,6})\b")
_AGENT_PR_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+)\b")
_AGENT_DOMAIN_RE = re.compile(r"\b([a-z0-9][a-z0-9-]{1,}\.[a-z]{2,}(?:\.[a-z]{2,})?)\b")
_AGENT_ZH_GLUE_PHRASES: tuple[str, ...] = (
    "是不是", "有没有", "为什么", "怎么样", "的时候", "里面有", "告诉我",
    "关于", "有关", "针对", "之前", "上次", "刚才", "刚刚", "最近", "请问", "帮我",
    "记得", "说过", "说了", "说说", "提到", "提过", "写过", "看过", "读过", "聊过",
    "问过", "做过", "里面", "什么", "怎么", "如何", "哪些", "哪个",
)
_AGENT_GENERIC_ZH = frozenset(
    {
        "语音", "录音", "笔记", "文档", "记录", "聊天", "对话", "消息", "网页", "页面",
        "链接", "文章", "邮件", "会议", "日程", "日历", "记忆", "卡片", "摘要", "内容",
        "信息", "资料", "文件", "代码", "项目", "问题", "方案", "思路", "计划", "建议",
        "结论", "结果", "原因", "细节", "情况", "方式", "方法", "流程", "步骤", "规则",
        "原则", "标准", "规范", "策略", "机制", "模式", "架构", "设计", "开发", "实现",
        "功能", "系统", "产品", "工具", "平台", "服务", "接口", "版本", "更新", "进度",
        "状态", "任务", "目标", "需求", "阶段", "结构", "配置", "设置", "测试", "评测",
        "数据", "用户", "界面", "性能", "优化", "模型", "讨论", "反思", "思考", "总结",
        "复盘", "整理", "分析", "研究", "调研", "对比", "选择", "决策", "决定", "看法",
        "观点", "想法", "经验", "重点", "核心", "关键", "主要", "工作", "日常", "通用",
        "默认", "基础", "历史", "当前", "最新", "最终", "时间", "今天", "昨天", "事情",
        "东西", "浏览器", "进展",
    }
)
_AGENT_GENERIC_EN = frozenset(
    {
        "page", "site", "web", "link", "url", "article", "doc", "docs", "note", "notes",
        "file", "files", "chat", "voice", "audio", "meeting", "calendar", "email", "mail",
        "message", "clipboard", "memory", "card", "cards", "project", "projects", "item",
        "items", "task", "tasks", "issue", "issues", "status", "state", "latest", "recent",
        "update", "updates", "check", "summary", "discuss", "discussed", "discussion",
        "thought", "thoughts", "plan", "plans", "design", "system", "feature", "features",
        "code", "test", "tests", "review", "help", "find", "show", "list", "context",
        "data", "info", "detail", "details", "work", "working", "rule", "rules", "config",
        "setting", "settings", "version", "release", "build", "deploy", "change", "changes",
        "current", "today", "yesterday", "week", "month", "year", "user", "users", "team",
        "app", "tool", "tools", "service", "services", "api", "model", "mode", "type",
        "format", "output", "input", "result", "results", "error", "errors", "fix", "bug",
        "log", "logs", "report", "spec", "guide", "readme", "history", "record", "records",
        "session", "sessions", "agent", "agents", "ai", "ui", "pr", "ci", "os", "db", "io",
        "id", "ok", "vs", "v1", "v2",
    }
)
_AGENT_PLATFORM_EN = frozenset(
    {
        "obsidian", "github", "gitlab", "chrome", "safari", "firefox", "browser", "vscode",
        "cursor", "xcode", "slack", "discord", "notion",
        "linear", "jira", "figma", "twitter", "youtube", "reddit", "google", "apple",
        "macos", "ios", "android", "iphone", "mac", "linux", "python", "swift",
        "typescript", "javascript", "rust", "claude", "codex", "chatgpt", "openai",
        "gemini", "llm", "mcp", "cli",
    }
)


def _clean_browser_query(q_raw: str) -> str:
    cleaned = q_raw
    for phrase in _AGENT_ZH_GLUE_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned if cleaned else q_raw


def _extract_en_token_set(norm_text: str) -> set[str]:
    tokens: set[str] = set()
    for match in _WORD_RUN.finditer(norm_text):
        word = match.group(0).strip(".-_")
        if not word:
            continue
        tokens.add(word)
        stem = _en_stem(word)
        if len(stem) >= 3:
            tokens.add(stem)
        if any(sep in word for sep in (".", "-", "_")):
            for sub in re.split(r"[._-]+", word):
                if sub:
                    tokens.add(sub)
                    sub_stem = _en_stem(sub)
                    if len(sub_stem) >= 3:
                        tokens.add(sub_stem)
    return tokens


def _ascii_bounded_in(needle: str, haystack: str) -> bool:
    if not needle or not haystack or needle not in haystack:
        return False
    if all(ord(ch) < 128 for ch in needle):
        return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", haystack) is not None
    return True


def _generic_zh_char_mask(val: str, generic_set: frozenset[str]) -> list[bool]:
    mask = [False] * len(val)
    for idx in range(len(val)):
        for span in (2, 3):
            if idx + span <= len(val) and val[idx : idx + span] in generic_set:
                for pos in range(idx, idx + span):
                    mask[pos] = True
    return mask


def _score_zh_unit_in_text(
    val: str,
    bgs: tuple[str, ...],
    norm_text: str,
    generic_set: frozenset[str],
) -> tuple[float, bool]:
    """Return `(matched_ratio, exact_or_strong_hit)` while rejecting weak 1-bigram noise."""
    if not norm_text:
        return 0.0, False
    if val in norm_text:
        return 1.0, True
    if len(bgs) < 2:
        return 0.0, False
    hits = [bg in norm_text for bg in bgs]
    bg_hits = sum(1 for h in hits if h)
    # A single 2-char bigram out of a >=3-char CJK chunk is noise — reject outright.
    if bg_hits < 2:
        return 0.0, False
    mask = _generic_zh_char_mask(val, generic_set)
    spec_bg_hits = sum(
        1 for i, h in enumerate(hits) if h and not (mask[i] and mask[i + 1])
    )
    if spec_bg_hits < 1:
        return 0.0, False
    max_contig = 0
    cur_contig = 0
    for h in hits:
        if h:
            cur_contig += 1
            if cur_contig > max_contig:
                max_contig = cur_contig
        else:
            cur_contig = 0
    ratio = bg_hits / len(bgs)
    if ratio >= 0.45 or (max_contig >= 2 and spec_bg_hits >= 2):
        return min(1.0, ratio), (ratio >= 0.60 or (max_contig >= 2 and spec_bg_hits >= 2))
    return 0.0, False


def _score_en_unit_in_set(
    val: str,
    stem: str,
    doc_en: AbstractSet[str],
    doc_prefix4: AbstractSet[str] | None = None,
) -> bool:
    if val in doc_en or stem in doc_en:
        return True
    if len(stem) >= 4 and (doc_prefix4 is None or stem[:4] in doc_prefix4):
        for tok in doc_en:
            if (tok.startswith(stem) and len(tok) - len(stem) <= 4) or (
                stem.startswith(tok) and len(tok) >= 4 and len(stem) - len(tok) <= 4
            ):
                return True
    if "-" in val or "_" in val:
        parts = [p for p in re.split(r"[-_]", val) if len(p) >= 2]
        if parts and all(p in doc_en or _en_stem(p) in doc_en for p in parts):
            return True
    return False


def _prepare_browser_query_profile(q_raw: str, project: str | None) -> dict[str, Any]:
    q_norm = normalize_text(q_raw).strip()
    cleaned = _clean_browser_query(q_raw)
    raw_units = extract_salient_query_units(cleaned, project=project)
    non_zh1 = [u for u in raw_units if u[0] != "zh1"]
    active_units = non_zh1 if non_zh1 else raw_units

    cues: list[str] = []
    for m in _AGENT_TRACKER_RE.findall(q_raw):
        cues.append(normalize_text(m).strip())
    for m in _AGENT_PR_RE.findall(q_raw):
        cues.append(normalize_text(m).strip())
    for m in _AGENT_DOMAIN_RE.findall(q_raw.lower()):
        cues.append(normalize_text(m).strip())
    cues = list(dict.fromkeys(c for c in cues if c))

    unit_specs: list[tuple[str, str, str | tuple[str, ...], bool, bool]] = []
    for kind, val, aux in active_units:
        if kind == "zh1":
            unit_specs.append((kind, val, aux, False, False))
        elif kind == "en":
            assert isinstance(aux, str)
            has_id_shape = any(ch.isdigit() for ch in val) or ("-" in val) or ("_" in val) or ("." in val)
            is_spec = has_id_shape or (
                len(val) >= 2 and val not in _AGENT_GENERIC_EN and aux not in _AGENT_GENERIC_EN
            )
            is_platform = (not has_id_shape) and (val in _AGENT_PLATFORM_EN or aux in _AGENT_PLATFORM_EN)
            unit_specs.append((kind, val, aux, is_spec, is_platform))
        else:
            if len(val) == 2:
                is_spec = val not in _AGENT_GENERIC_ZH
            else:
                mask = _generic_zh_char_mask(val, _AGENT_GENERIC_ZH)
                is_spec = (val not in _AGENT_GENERIC_ZH) and (not all(mask))
            unit_specs.append((kind, val, aux, is_spec, False))

    return {
        "q_norm": q_norm,
        "cues": cues,
        "units": unit_specs,
        "spec_total": sum(1 for _, _, _, sp, _ in unit_specs if sp),
        "non_platform_spec_total": sum(1 for _, _, _, sp, plat in unit_specs if sp and not plat),
        "all_total": len(unit_specs),
    }


def _score_browser_item_salience(
    profile: dict[str, Any],
    *,
    title_dom: str = "",
    extra_hay: str = "",
    precomputed: tuple[
        str, str, str, frozenset[str], frozenset[str], frozenset[str], frozenset[str]
    ] | None = None,
) -> tuple[bool, float, bool]:
    """Evaluate `(admitted, normalized_relevance_score, strong_match)` for one browser object."""
    q_norm = profile["q_norm"]
    cues: list[str] = profile["cues"]
    units = profile["units"]
    spec_total: int = profile["spec_total"]
    non_platform_spec_total: int = profile["non_platform_spec_total"]
    all_total: int = profile["all_total"]

    if precomputed is not None:
        title_norm, extra_norm, all_norm, title_en, all_en, title_p4, all_p4 = precomputed
    else:
        title_norm = normalize_text(title_dom)
        extra_norm = normalize_text(extra_hay)
        all_norm = f"{title_norm}\n{extra_norm}"
        title_en = frozenset(_extract_en_token_set(title_norm))
        all_en = title_en | frozenset(_extract_en_token_set(extra_norm))
        title_p4 = None
        all_p4 = None

    has_cue_title = any(_ascii_bounded_in(c, title_norm) for c in cues)
    has_cue_any = has_cue_title or any(_ascii_bounded_in(c, extra_norm) for c in cues)

    has_phrase_title = len(q_norm) >= 2 and _ascii_bounded_in(q_norm, title_norm)
    has_phrase_any = has_phrase_title or (len(q_norm) >= 2 and _ascii_bounded_in(q_norm, extra_norm))

    spec_matched = 0.0
    spec_title_matched = 0.0
    spec_non_platform_matched = 0.0
    all_matched = 0.0
    title_matched = 0.0

    for kind, val, aux, is_spec, is_platform in units:
        t_val = 0.0
        a_val = 0.0
        if kind == "en":
            assert isinstance(aux, str)
            if _score_en_unit_in_set(val, aux, title_en, title_p4):
                t_val = 1.0
                a_val = 1.0
            elif _score_en_unit_in_set(val, aux, all_en, all_p4):
                a_val = 0.85
        elif kind == "zh":
            assert isinstance(aux, tuple)
            t_r, _ = _score_zh_unit_in_text(val, aux, title_norm, _AGENT_GENERIC_ZH)
            a_r, _ = _score_zh_unit_in_text(val, aux, all_norm, _AGENT_GENERIC_ZH)
            t_val = t_r
            a_val = max(t_r, a_r * 0.9 if t_r == 0.0 else a_r)
        else:
            if val in title_norm:
                t_val = 1.0
                a_val = 1.0
            elif val in extra_norm:
                a_val = 0.7

        all_matched += a_val
        title_matched += t_val
        if is_spec:
            spec_matched += a_val
            spec_title_matched += t_val
            if not is_platform:
                spec_non_platform_matched += a_val

    spec_cov = (spec_matched / spec_total) if spec_total > 0 else (all_matched / max(1, all_total))
    all_cov = all_matched / max(1, all_total)

    if has_cue_any or has_phrase_any:
        admitted = True
    elif spec_total == 1:
        admitted = spec_matched >= 0.70
    elif spec_total == 2:
        admitted = (spec_matched >= 1.40) or (
            non_platform_spec_total == 1 and spec_non_platform_matched >= 0.80
        )
    elif spec_total >= 3:
        admitted = (
            spec_matched >= 1.50
            and spec_cov >= 0.35
            and (non_platform_spec_total == 0 or spec_non_platform_matched >= 0.75)
        )
    else:
        admitted = all_matched >= 1.0 and all_cov >= 0.50 and title_matched >= 0.70

    if not admitted:
        return False, 0.0, False

    raw_rel = (
        0.40 * min(1.0, spec_cov)
        + 0.15 * min(1.0, all_cov)
        + 0.25 * min(1.0, title_matched / max(1.0, min(2.0, float(spec_total or all_total or 1))))
        + (0.35 if has_cue_title else (0.20 if has_cue_any else 0.0))
        + (0.25 if has_phrase_title else (0.12 if has_phrase_any else 0.0))
    )
    # Strictly differentiate title/domain hits from body/snippet-only hits so title matches
    # always outrank newer snippet-only mentions when scores are high.
    has_title_hit = bool(has_cue_title or has_phrase_title or title_matched > 0.0)
    cap_rel = 1.0 if has_title_hit else 0.85
    rel_score = round(min(cap_rel, max(0.0, raw_rel)), 3)
    strong_match = bool(
        has_cue_any
        or has_phrase_any
        or (spec_total == 1 and spec_title_matched >= 0.75)
        or (non_platform_spec_total == 1 and spec_title_matched >= 0.75 and spec_non_platform_matched >= 0.80)
        or (
            spec_total >= 2
            and spec_matched >= 1.50
            and (non_platform_spec_total == 0 or spec_non_platform_matched >= 0.75)
            and (spec_cov >= 0.50 or spec_title_matched >= 1.0)
        )
        or (spec_total == 0 and all_cov >= 0.75 and title_matched >= 1.0)
    )
    return True, rel_score, strong_match


_ENCODED_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+%40[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _clean_agent_text(value: Any, max_len: int) -> str:
    safe = re.sub(r"/(?:Users|home)/[^/\s]+", "/<home>", str(value or ""))
    text = " ".join(redact_sensitive_text(safe)[0].split())
    return text if len(text) <= max_len else text[: max_len - 1].rstrip() + "…"


def _clean_agent_domain(value: Any, max_len: int = 96) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    cleaned = " ".join(redact_sensitive_text(raw)[0].split())
    return cleaned[:max_len]


def _clean_agent_url(value: Any, max_len: int = 320) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    scrubbed = scrub_inline_urls(raw)
    scrubbed = _ENCODED_EMAIL_RE.sub("[REDACTED:email]", scrubbed)
    scrubbed = re.sub(r"/(?:Users|home)/[^/\s]+", "/<home>", scrubbed)
    cleaned = " ".join(redact_sensitive_text(scrubbed)[0].split())
    return cleaned[:max_len]


def _has_blob_column(conn: sqlite3.Connection) -> bool:
    try:
        return any(str(r[1]) == "body_blob_sha256" for r in conn.execute("PRAGMA table_info(raw_events)").fetchall())
    except sqlite3.Error:
        return False


def _has_index(conn: sqlite3.Connection, name: str) -> bool:
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (name,),
            ).fetchone()
            is not None
        )
    except sqlite3.Error:
        return False


_AGENT_DELIBERATE_KINDS_ORDERED: tuple[str, ...] = (
    "page_pin",
    "excerpt",
    "bookmark",
    "page_read",
)


def _build_high_signal_queries(
    conn: sqlite3.Connection,
    *,
    project: str | None,
    days: int,
    cur_ms: int,
    scan_cap: int,
    has_blob: bool,
    exclude_inferred_project: bool,
) -> tuple[tuple[str, tuple[Any, ...]], tuple[str, tuple[Any, ...]]]:
    """Build index-backed deliberate + page_visit recall queries without `idx_raw_privacy_time` scans."""
    target_idx = (
        "idx_raw_browser_shareable_proj_kind_time"
        if project
        else "idx_raw_browser_shareable_kind_time"
    )
    use_partial_idx = _has_index(conn, target_idx)
    use_agent_stats_fallback = (
        not use_partial_idx
        and bool(project)
        and _has_index(conn, "idx_raw_project_active_agent_stats")
    )

    # Keep exact unmodified partial-index predicate columns when the partial index exists.
    # On legacy unmigrated read-only DBs, guard against SQLite choosing `idx_raw_privacy_time`.
    priv_pred = (
        "r.privacy_tier = 'shareable'"
        if (use_partial_idx or use_agent_stats_fallback)
        else "+r.privacy_tier = 'shareable'"
    )
    base_where = [
        "r.deleted = 0",
        "r.source = 'browser'",
        priv_pred,
        "(r.valid_until IS NULL OR r.valid_until > ?)",
    ]
    base_args: list[Any] = [cur_ms]
    inferred_guard_sql = ""
    if project:
        base_where.append("r.project = ?")
        base_where.append("r.project IS NOT NULL")
        base_args.append(project)
        if exclude_inferred_project:
            inferred_guard_sql = (
                " AND (CASE WHEN json_valid(r.event_json) "
                "THEN COALESCE(json_extract(r.event_json, '$.context.project_inferred'), 0) "
                "ELSE 1 END) = 0"
            )
    if days > 0:
        base_where.append("r.t_start >= ?")
        base_args.append(cur_ms - int(days) * 86_400_000)

    where_sql = " AND ".join(base_where)
    order_sql = (
        "ORDER BY +r.t_start DESC, r.id DESC"
        if use_agent_stats_fallback
        else "ORDER BY r.t_start DESC, r.id DESC"
    )

    if use_partial_idx:
        # Equality per deliberate kind lets SQLite seek `(kind, t_start DESC, id DESC)` or
        # `(project, kind, t_start DESC, id DESC)` with zero TEMP B-TREE and never touch `idx_raw_privacy_time`.
        delib_branches = []
        delib_params: list[Any] = []
        for kind_lit in _AGENT_DELIBERATE_KINDS_ORDERED:
            delib_branches.append(
                f"SELECT * FROM (SELECT r.* FROM raw_events r "
                f"WHERE {where_sql} AND r.kind = '{kind_lit}'{inferred_guard_sql} "
                f"ORDER BY r.t_start DESC, r.id DESC LIMIT ?)"
            )
            delib_params.extend(base_args)
            delib_params.append(scan_cap)
        delib_sql = " UNION ALL ".join(delib_branches)
        delib_query = (delib_sql, tuple(delib_params))
    else:
        delib_sql = (
            f"SELECT r.* FROM raw_events r "
            f"WHERE {where_sql} AND r.kind IN ('page_pin', 'excerpt', 'bookmark', 'page_read')"
            f"{inferred_guard_sql} "
            f"{order_sql} LIMIT ?"
        )
        delib_query = (delib_sql, (*base_args, scan_cap))

    # History collectors (`read-for-agent/*`) never emit `content.excerpts`; short-circuiting on
    # inline `connector` avoids deserializing column 21 (`event_json` overflow pages) on tens of
    # thousands of metadata-only `page_visit` stubs, and running `visit_stub_guard` before
    # `inferred_guard_sql` avoids JSON parsing on rejected stubs when filtering by project.
    excerpt_guard = "(r.connector NOT LIKE 'read-for-agent/%' AND instr(r.event_json, '\"excerpts\"') > 0)"
    visit_stub_guard = (
        "(NULLIF(r.body_blob_sha256, '') IS NOT NULL "
        "OR r.body_text NOT IN (r.title || char(10) || COALESCE(r.locator, ''), COALESCE(r.locator, '')) "
        f"OR {excerpt_guard})"
        if has_blob
        else "(r.body_text NOT IN (r.title || char(10) || COALESCE(r.locator, ''), COALESCE(r.locator, '')) "
        f"OR {excerpt_guard})"
    )
    visit_sql = (
        f"SELECT r.* FROM raw_events r "
        f"WHERE {where_sql} AND r.kind = 'page_visit' AND {visit_stub_guard}{inferred_guard_sql} "
        f"{order_sql} LIMIT ?"
    )
    visit_query = (visit_sql, (*base_args, scan_cap))
    return delib_query, visit_query


_HIGH_SIGNAL_RECALL_CACHE_MAX = 64
_HIGH_SIGNAL_RECALL_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class _HighSignalCandidate:
    object_id: str
    item_type: str
    signal_kind: str
    is_deliberate: bool
    title: str
    snippet: str
    project: str | None
    domain: str
    url: str
    last_seen_ms: int
    visit_count: int
    evidence_id: str
    evidence_ids: tuple[str, ...]
    stamp: str | None
    proj_hay: str
    title_norm: str
    extra_norm: str
    all_norm: str
    title_en: frozenset[str]
    all_en: frozenset[str]
    title_p4: frozenset[str]
    all_p4: frozenset[str]


@dataclass(frozen=True)
class _HighSignalCacheEntry:
    db_token: tuple[Any, ...]
    built_cur_ms: int
    earliest_valid_until_ms: int | None
    min_t_start_ms: int | None
    blob_sigs: tuple[tuple[str, tuple[int, int, int, int, int] | None], ...]
    candidates: tuple[_HighSignalCandidate, ...]


_HIGH_SIGNAL_RECALL_CACHE: OrderedDict[tuple[Any, ...], _HighSignalCacheEntry] = OrderedDict()


def clear_high_signal_recall_cache() -> None:
    """Clear the bounded high-signal browser recall candidate LRU cache."""
    with _HIGH_SIGNAL_RECALL_CACHE_LOCK:
        _HIGH_SIGNAL_RECALL_CACHE.clear()


def _pread_bytes(fd: int, length: int, offset: int) -> bytes:
    if length <= 0:
        return b""
    if hasattr(os, "pread"):
        return os.pread(fd, length, offset)
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, length)


def _regular_file_sig_nofollow(
    path: str,
    *,
    head_start: int = 0,
    head_len: int = 0,
    tail_len: int = 0,
    include_inode_mtime: bool = True,
    treat_empty_as_absent: bool = False,
) -> tuple[Any, ...] | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return ("nonreg", int(st.st_mode))
        if treat_empty_as_absent and st.st_size == 0:
            return None
        head = _pread_bytes(fd, head_len, head_start) if (head_len > 0 and st.st_size > head_start) else b""
        tail = (
            _pread_bytes(fd, min(tail_len, st.st_size), max(0, st.st_size - tail_len))
            if (tail_len > 0 and st.st_size > 0)
            else b""
        )
        if include_inode_mtime:
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, head, tail)
        return (st.st_size, head, tail)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return ("oserr", int(exc.errno or errno.EIO))
    finally:
        if fd >= 0:
            os.close(fd)


def _file_token_for_conn(conn: sqlite3.Connection, db_resolved: str) -> tuple[Any, ...] | None:
    """Compute `(schema_version, db_sig, wal_sig, shm_sig)` for an already-resolved file DB."""
    try:
        sv = int(conn.execute("PRAGMA schema_version").fetchone()[0] or 0)
    except sqlite3.Error:
        return None
    db_sig = _regular_file_sig_nofollow(
        db_resolved,
        head_start=24,
        head_len=20,
        include_inode_mtime=True,
    )
    if db_sig is None or (db_sig and isinstance(db_sig[0], str)):
        return None
    wal_sig = _regular_file_sig_nofollow(
        f"{db_resolved}-wal",
        head_start=0,
        head_len=32,
        tail_len=32,
        include_inode_mtime=True,
        treat_empty_as_absent=True,
    )
    if wal_sig is not None and isinstance(wal_sig[0], str):
        return None
    shm_sig = _regular_file_sig_nofollow(
        f"{db_resolved}-shm",
        head_start=0,
        head_len=48,
        include_inode_mtime=False,
    )
    if shm_sig is not None and isinstance(shm_sig[0], str):
        return None
    return (sv, db_sig, wal_sig, shm_sig)


def _open_fresh_ro_conn(db_resolved: str) -> sqlite3.Connection | None:
    """Open a short-lived autocommit `?mode=ro` connection whose WAL read-mark is guaranteed current."""
    ro: sqlite3.Connection | None = None
    try:
        ro = sqlite3.connect(
            f"{Path(db_resolved).as_uri()}?mode=ro",
            uri=True,
            isolation_level=None,
            timeout=5.0,
        )
        ro.row_factory = sqlite3.Row
        ro.execute("PRAGMA query_only=ON")
        ro.execute("PRAGMA busy_timeout=5000")
        ro.execute("PRAGMA temp_store=MEMORY")
        return ro
    except sqlite3.Error:
        if ro is not None:
            with contextlib.suppress(sqlite3.Error):
                ro.close()
        return None


def _conn_db_identity_and_token(
    conn: sqlite3.Connection,
) -> tuple[str | None, tuple[Any, ...] | None, bool]:
    """Return `(resolved_db_path, db_change_token, is_pinned_ro_tx)` for file-backed SQLite connections.

    - In-memory DBs or non-`query_only` transactions (`in_transaction and not query_only`) bypass
      the shared cache completely (`(None, None, False)`).
    - Read-only snapshot transactions (`in_transaction and query_only`, e.g. `HubStore.read_snapshot()`)
      return `is_pinned_ro_tx=True` so callers may read warm cache hits, but on cache miss MUST
      populate via a fresh autocommit `?mode=ro` connection rather than `conn`'s potentially older
      WAL read-mark (preventing pre-revocation `V1` rows from poisoning `V2` cache entries).
    """
    try:
        db_raw = ""
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main":
                db_raw = str(row[2] or "")
                break
        if not db_raw:
            return None, None, False
        query_only = int(conn.execute("PRAGMA query_only").fetchone()[0] or 0)
        if conn.in_transaction and not query_only:
            return None, None, False
        is_pinned_ro_tx = bool(conn.in_transaction and query_only)
    except sqlite3.Error:
        return None, None, False

    try:
        db_resolved = str(Path(db_raw).resolve())
    except OSError:
        return None, None, False

    tok = _file_token_for_conn(conn, db_resolved)
    if tok is None:
        return None, None, False
    return db_resolved, tok, is_pinned_ro_tx


def _blob_lstat_sig(blobs: BlobStore | None, sha: str) -> tuple[int, int, int, int, int] | None:
    if blobs is None or not sha:
        return None
    path_fn = getattr(blobs, "_path_for", None)
    if not callable(path_fn):
        return None
    try:
        bp = path_fn(sha)
        st = os.lstat(bp)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (int(st.st_mode), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns), int(st.st_ctime_ns))
    except (OSError, ValueError):
        return None


def _blob_sigs_valid(
    blobs: BlobStore | None,
    blob_sigs: tuple[tuple[str, tuple[int, int, int, int, int] | None], ...],
) -> bool:
    if not blob_sigs:
        return True
    return all(_blob_lstat_sig(blobs, sha) == expected for sha, expected in blob_sigs)


def _blobs_identity(blobs: BlobStore | None) -> str | None:
    if blobs is None:
        return None
    root = getattr(blobs, "root", None)
    if root is None:
        return f"obj:{id(blobs)}"
    try:
        return str(Path(root).resolve())
    except OSError:
        return str(root)


def _load_high_signal_candidates(
    conn: sqlite3.Connection,
    *,
    project: str | None,
    eff_days: int,
    cur_ms: int,
    scan_cap: int,
    eff_blobs: BlobStore | None,
    exclude_inferred_project: bool,
    include_stamp: bool,
) -> tuple[_HighSignalCandidate, ...]:
    db_id, db_tok_before, is_pinned_ro_tx = _conn_db_identity_and_token(conn)
    cache_key: tuple[Any, ...] | None = None
    if db_id is not None and db_tok_before is not None:
        cache_key = (
            db_id,
            _blobs_identity(eff_blobs),
            project,
            eff_days,
            scan_cap,
            bool(exclude_inferred_project),
            bool(include_stamp),
        )
        with _HIGH_SIGNAL_RECALL_CACHE_LOCK:
            cached = _HIGH_SIGNAL_RECALL_CACHE.get(cache_key)
            if cached is not None:
                _HIGH_SIGNAL_RECALL_CACHE.move_to_end(cache_key)
        if cached is not None and cached.db_token == db_tok_before and cur_ms >= cached.built_cur_ms:
            not_expired = (
                cached.earliest_valid_until_ms is None or cur_ms < cached.earliest_valid_until_ms
            )
            in_days_window = (
                eff_days <= 0
                or cached.min_t_start_ms is None
                or (cur_ms - eff_days * 86_400_000) <= cached.min_t_start_ms
            )
            if not_expired and in_days_window and _blob_sigs_valid(eff_blobs, cached.blob_sigs):
                return cached.candidates

    fresh_ro: sqlite3.Connection | None = None
    query_conn = conn
    store_tok_before: tuple[Any, ...] | None = db_tok_before
    if is_pinned_ro_tx and db_id is not None:
        # Never populate the shared cache from rows queried on a pinned `read_snapshot()` whose
        # WAL read-mark may predate concurrent revocations. Query a fresh autocommit `?mode=ro`
        # connection between `fresh_tok_before` and `fresh_tok_after`, falling back to uncached
        # `conn` if opening `?mode=ro` fails.
        store_tok_before = None
        fresh_ro = _open_fresh_ro_conn(db_id)
        if fresh_ro is not None:
            fresh_tok = _file_token_for_conn(fresh_ro, db_id)
            if fresh_tok is not None:
                query_conn = fresh_ro
                store_tok_before = fresh_tok
            else:
                with contextlib.suppress(sqlite3.Error):
                    fresh_ro.close()
                fresh_ro = None

    try:
        has_blob = _has_blob_column(query_conn)
        # Split deliberate/full-read kinds from page_visit so noisy history stubs never starve pins/bookmarks/excerpts.
        (delib_sql, delib_args), (visit_sql, visit_args) = _build_high_signal_queries(
            query_conn,
            project=project,
            days=eff_days,
            cur_ms=cur_ms,
            scan_cap=scan_cap,
            has_blob=has_blob,
            exclude_inferred_project=exclude_inferred_project,
        )
        deliberate_rows = query_conn.execute(delib_sql, delib_args).fetchall()
        if len(deliberate_rows) > 1:
            deliberate_rows = sorted(
                deliberate_rows,
                key=lambda r: (int(r["t_start"] or 0), str(r["id"])),
                reverse=True,
            )[:scan_cap]
        visit_rows = query_conn.execute(visit_sql, visit_args).fetchall()
        store_tok_after = (
            _file_token_for_conn(query_conn, db_id)
            if (cache_key is not None and db_id is not None and store_tok_before is not None)
            else None
        )
    finally:
        if fresh_ro is not None:
            with contextlib.suppress(sqlite3.Error):
                fresh_ro.close()

    seen_raw_ids: set[str] = set()
    rows: list[sqlite3.Row] = []
    earliest_valid_until_ms: int | None = None
    min_t_start_ms: int | None = None
    for r in (*deliberate_rows, *visit_rows):
        rid = str(r["id"])
        if rid not in seen_raw_ids:
            seen_raw_ids.add(rid)
            rows.append(r)
            t_s = int(r["t_start"] or 0)
            if min_t_start_ms is None or t_s < min_t_start_ms:
                min_t_start_ms = t_s
            raw_vu = r["valid_until"]
            if raw_vu is not None:
                vu_i = int(raw_vu)
                if earliest_valid_until_ms is None or vu_i < earliest_valid_until_ms:
                    earliest_valid_until_ms = vu_i

    if include_stamp:
        from .context_stream import event_stamp, public_id
    else:
        event_stamp = None
        public_id = None

    blob_sig_map: dict[str, tuple[int, int, int, int, int] | None] = {}
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        kind = str(row["kind"] or "")
        if kind not in _AGENT_HIGH_SIGNAL_KINDS or observation_only("browser", kind):
            continue
        try:
            event = json.loads(row["event_json"] or "{}")
        except (TypeError, ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("kind") != kind:
            continue
        ctx = event.get("context")
        content = event.get("content")
        if not isinstance(ctx, dict) or not isinstance(content, dict):
            continue
        if ctx.get("needs_review"):
            continue
        if exclude_inferred_project and project and ctx.get("project_inferred"):
            continue

        # Fail closed on missing/corrupt/symlinked L0.5 blobs.
        blob_text: str | None = None
        blob_sha = str(row["body_blob_sha256"] or "").strip() if has_blob else ""
        if blob_sha and eff_blobs is not None:
            if blob_sha not in blob_sig_map:
                blob_sig_map[blob_sha] = _blob_lstat_sig(eff_blobs, blob_sha)
            blob_text = eff_blobs.verify_blob_text(blob_sha)
            if blob_text is None:
                continue

        ev = browser_evidence(event)
        info = _strings(event)
        title_str = info["title"]
        text_str = info["text"]

        # Extract excerpt fallback when `content.text` is empty but explicit excerpts exist.
        if not text_str and isinstance(content.get("excerpts"), list):
            for ex_item in content["excerpts"]:
                if isinstance(ex_item, dict) and isinstance(ex_item.get("text"), str) and ex_item["text"].strip():
                    text_str = ex_item["text"].strip()[:512]
                    break
        if not text_str and blob_text:
            text_str = blob_text.strip()[:512]

        is_deliberate = kind in _AGENT_DELIBERATE_KINDS
        if is_deliberate:
            if not title_str and not text_str:
                continue
        else:
            if _browser_signal(event) < 2 or not text_str:
                continue

        if ev["capture_method"] != "unknown":
            oid, item_type, _ = _identity(event, ev, str(row["id"]))
        else:
            item_type = "bookmark" if kind == "bookmark" else "page"
            norm_u = info["url"] or info["page_url"] or _url(row["locator"])
            oid = _key("shareable-object-v1", item_type, norm_u or str(row["id"]))

        # Rank snapshots so deliberate actions & substantive bodies win over sparser duplicates.
        rank = (10 if is_deliberate and text_str else 8 if text_str else 6 if is_deliberate else 0)
        rank += int(bool(title_str))
        groups[oid].append(
            {
                "row": row,
                "oid": oid,
                "item_type": item_type,
                "kind": kind,
                "is_deliberate": is_deliberate,
                "rank": rank,
                "t_start": int(row["t_start"] or 0),
                "t_end": int(row["t_end"] or row["t_start"] or 0),
                "title": title_str,
                "text": text_str,
                "blob_text": blob_text or "",
                "author": info["author"],
                "url": info["url"] or info["page_url"] or _url(row["locator"]),
                "domain": info["domain"],
                "project": None if (exclude_inferred_project and ctx.get("project_inferred")) else row["project"],
            }
        )

    candidates: list[_HighSignalCandidate] = []
    for oid, members in groups.items():
        members.sort(key=lambda m: (m["rank"], m["t_end"], m["t_start"], str(m["row"]["id"])), reverse=True)
        best = members[0]
        latest_ms = max(max(m["t_end"], m["t_start"]) for m in members)
        best_row = best["row"]
        best_id = str(best_row["id"])
        clean_title = _clean_agent_text(best["title"] or best["text"][:96], 112)
        if not clean_title:
            continue
        clean_snippet = _clean_agent_text(best["text"], 180)
        if clean_snippet == clean_title:
            clean_snippet = ""
        clean_project = _clean_agent_text(best["project"], 64) if best["project"] else None
        domain = _clean_agent_domain(best["domain"], 96)
        safe_url = _clean_agent_url(best["url"], 320)
        clean_author = _clean_agent_text(best["author"], 64) if best["author"] else ""
        clean_blob = _clean_agent_text(best["blob_text"][:1600], 1600) if best["blob_text"] else ""

        stamp_val: str | None = None
        if include_stamp and event_stamp is not None:
            try:
                stamp_val = event_stamp(best_row)
            except Exception:
                continue

        # Pre-compute redacted-only scoring surfaces so warm queries never re-redact or re-tokenize.
        proj_hay = " ".join(
            part for part in (clean_title, domain, clean_project or "", clean_snippet) if part
        ).casefold()
        title_dom = f"{clean_title} {domain} {clean_project or ''}"
        extra_hay = " ".join(
            part for part in (clean_snippet, safe_url, clean_author, clean_blob) if part
        )
        title_norm = normalize_text(title_dom)
        extra_norm = normalize_text(extra_hay)
        all_norm = f"{title_norm}\n{extra_norm}"
        title_en = frozenset(_extract_en_token_set(title_norm))
        all_en = title_en | frozenset(_extract_en_token_set(extra_norm))
        title_p4 = frozenset(tok[:4] for tok in title_en if len(tok) >= 4)
        all_p4 = title_p4 | frozenset(tok[:4] for tok in all_en if len(tok) >= 4)

        shareable_eids = list(dict.fromkeys([best_id, *(str(m["row"]["id"]) for m in members)]))[:4]
        ev_id = public_id(best_id) if (include_stamp and public_id is not None) else best_id
        ev_ids = tuple(
            public_id(e) if (include_stamp and public_id is not None) else e for e in shareable_eids
        )
        candidates.append(
            _HighSignalCandidate(
                object_id=oid,
                item_type=best["item_type"],
                signal_kind=best["kind"],
                is_deliberate=bool(best["is_deliberate"]),
                title=clean_title,
                snippet=clean_snippet,
                project=clean_project,
                domain=domain,
                url=safe_url,
                last_seen_ms=latest_ms,
                visit_count=len(members),
                evidence_id=ev_id,
                evidence_ids=ev_ids,
                stamp=stamp_val,
                proj_hay=proj_hay,
                title_norm=title_norm,
                extra_norm=extra_norm,
                all_norm=all_norm,
                title_en=title_en,
                all_en=all_en,
                title_p4=title_p4,
                all_p4=all_p4,
            )
        )

    cand_tuple = tuple(candidates)
    if (
        cache_key is not None
        and store_tok_before is not None
        and store_tok_after == store_tok_before
    ):
        entry = _HighSignalCacheEntry(
            db_token=store_tok_before,
            built_cur_ms=cur_ms,
            earliest_valid_until_ms=earliest_valid_until_ms,
            min_t_start_ms=min_t_start_ms,
            blob_sigs=tuple(sorted(blob_sig_map.items())),
            candidates=cand_tuple,
        )
        with _HIGH_SIGNAL_RECALL_CACHE_LOCK:
            _HIGH_SIGNAL_RECALL_CACHE[cache_key] = entry
            _HIGH_SIGNAL_RECALL_CACHE.move_to_end(cache_key)
            while len(_HIGH_SIGNAL_RECALL_CACHE) > _HIGH_SIGNAL_RECALL_CACHE_MAX:
                _HIGH_SIGNAL_RECALL_CACHE.popitem(last=False)
    return cand_tuple


def recall_high_signal_objects(
    conn: sqlite3.Connection,
    *,
    query: str | None = None,
    project: str | None = None,
    limit: int = 4,
    days: int = 30,
    now: int | None = None,
    blobs: BlobStore | None = None,
    exclude_inferred_project: bool = False,
    match_projected_only: bool = False,
    include_stamp: bool = False,
) -> list[_J]:
    """Read-only, strictly `shareable`-only projection of high-signal browser objects for Agent recall.

    Hard invariants:
      - 100% READ-ONLY: never acquires write locks, never runs DDL or mutates `browser_*` tables.
      - Strictly `privacy_tier = 'shareable'`, `deleted = 0`, non-expired (`valid_until IS NULL OR valid_until > now`),
        and excludes all `observation_only` kinds (`object_view`, `object_action`, `content_note`, etc.).
      - Never reads owner-only `browser_object.summary` (which may aggregate `local_only` events).
      - Filters out placeholders (`Loading…`, `请稍候…`) and bare `title\\nurl` metadata-only history stubs.
    """
    eff_limit = max(1, min(int(limit or 4), 12))
    cur_ms = int(now) if now is not None else now_ms()
    q_raw = (query or "").strip()
    q_low = q_raw.casefold()
    query_profile = _prepare_browser_query_profile(q_raw, project) if (q_low and not match_projected_only) else None

    eff_blobs = blobs if blobs is not None else _blobs_for_conn(conn)
    eff_days = int(days) if int(days) > 0 else 0
    scan_cap = max(80, eff_limit * 25)

    candidates = _load_high_signal_candidates(
        conn,
        project=project,
        eff_days=eff_days,
        cur_ms=cur_ms,
        scan_cap=scan_cap,
        eff_blobs=eff_blobs,
        exclude_inferred_project=exclude_inferred_project,
        include_stamp=include_stamp,
    )
    if not candidates:
        return []

    scored: list[tuple[tuple[int, float, int, int, int], _J]] = []
    for cand in candidates:
        rel_score = 0.0
        strong_match = False
        if q_low:
            if match_projected_only:
                if q_low not in cand.proj_hay:
                    continue
                rel_score = 1.0
                strong_match = True
            else:
                assert query_profile is not None
                admitted, rel_score, strong_match = _score_browser_item_salience(
                    query_profile,
                    precomputed=(
                        cand.title_norm,
                        cand.extra_norm,
                        cand.all_norm,
                        cand.title_en,
                        cand.all_en,
                        cand.title_p4,
                        cand.all_p4,
                    ),
                )
                if not admitted:
                    continue

        # Return fresh defensive copies so callers can never mutate cached candidate state.
        item: _J = {
            "object_id": cand.object_id,
            "type": cand.item_type,
            "signal_kind": cand.signal_kind,
            "quality": "action" if cand.is_deliberate else "content",
            "title": cand.title,
            "url": cand.url,
            "domain": cand.domain,
            "last_seen_ms": cand.last_seen_ms,
            "visit_count": cand.visit_count,
            "evidence_id": cand.evidence_id,
            "evidence_ids": list(cand.evidence_ids),
        }
        if cand.snippet:
            item["snippet"] = cand.snippet
        if cand.project:
            item["project"] = cand.project
        if q_low:
            item["relevance_score"] = rel_score
            item["strong_match"] = strong_match
        if include_stamp and cand.stamp is not None:
            item["stamp"] = cand.stamp

        scored.append(
            (
                (1 if strong_match else 0, rel_score, 1 if cand.is_deliberate else 0, cand.last_seen_ms, cand.visit_count),
                item,
            )
        )

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:eff_limit]]
