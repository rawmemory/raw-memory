"""Describe what one browser record establishes, after the caller checks visibility.

Never infer text provenance from length, human intent from telemetry, or a shared
visit from two matching URLs. Only opaque identifiers and a closed vocabulary
are added to the context stream. The local owner can open the source separately.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Collection
from typing import Any

from .browser_ingest import (
    FEED_REACTIONS,
    ITEM_TYPES,
    NOTE_TARGETS,
    OBJECT_KINDS,
    OBJECT_REACTIONS,
    OBJECT_SOURCES,
    REACTION_EVIDENCE,
)
from .models import now_ms

_BROWSERS = {
    "chrome",
    "arc",
    "ego-lite",
    "ego",
    "brave",
    "edge",
    "dia",
    "comet",
    "vivaldi",
    "opera",
    "chromium",
    "safari",
    "firefox",
    "zen",
    "google chrome",
    "microsoft edge",
}
_SNAPSHOTS = {
    "dom",
    "native_document",
    "embedded_markdown",
    "alternate_markdown",
    "json_ld",
    "metadata",
    "empty",
}
_ACTIONS = {"link_click", "button_click", "control_click", "scroll", "submit", "foreground"}


def digest(*parts: Any) -> str:
    return hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()


def _number(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else None


def _choice(value: Any, values: Collection[str]) -> str:
    return value if isinstance(value, str) and value in values else "unknown"


def browser_evidence(event: dict[str, Any]) -> dict[str, Any]:
    ctx = event.get("context")
    if not isinstance(ctx, dict):
        ctx = {}
    prov = event.get("provenance")
    connector = str(prov.get("connector") or "") if isinstance(prov, dict) else ""
    kind = str(event.get("kind") or "")
    extension = connector == "browser-mv3"
    history = connector.startswith("read-for-agent/")
    method = "mv3" if extension else "history" if history else "unknown"
    source, action = "unknown", "none"
    if extension:
        if kind in ("page_pin", "page_read"):
            source = _choice(ctx.get("content_source"), _SNAPSHOTS)
            if kind == "page_pin":
                action = "pin"
        elif kind == "content_note":
            source = _choice(ctx.get("content_source"), {"dom", "selection", "metadata"})
            action = _choice(ctx.get("action"), {"note"})
        elif kind == "excerpt":
            source = "selection"
            action = {
                "implicit_copy": "copy_event",
                "implicit_selection": "selection",
                "active_selection": "clip",
            }.get(str(ctx.get("capture_trigger")), "unknown")
        elif kind == "page_activity":
            source = "none"
            action = _choice(ctx.get("action"), _ACTIONS)
        elif kind in ("feed_view", "object_view"):
            source = _choice(ctx.get("content_source"), {"dom", "none"})
        elif kind in ("feed_reaction", "object_action"):
            source = "none"
            action = _choice(ctx.get("reaction"), OBJECT_REACTIONS if kind == "object_action" else FEED_REACTIONS)
        elif kind in ("link_follow", "reading_progress", "media_progress"):
            source = "none"
            if kind == "link_follow":
                action = "link_follow"
    elif history:
        if kind in ("bookmark", "bookmark_change", "bookmark_reconcile", "search_query"):
            source = "metadata_only"
        elif kind == "page_visit":
            source = _choice(ctx.get("content_source"), {"metadata_only", "public_refetch"})

    profile = ctx.get("profile_ref")
    namespace = [event.get("device_id"), method, profile]

    def opaque(key: str) -> str | None:
        value = ctx.get(key)
        if isinstance(value, str) and value and method != "unknown":
            return digest("browser-v1", namespace, key, value)
        return None

    page = opaque("page_ref")
    visit = ctx.get("visit_id")

    def visit_ref(identity: Any, start: Any) -> str | None:
        if not page or not (type(identity) is int or isinstance(identity, str) and identity):
            return None
        # Native counters can be reused after history is cleared. MV3 start
        # times differ between the snapshot and the actions of a single visit.
        return digest("visit-v1", namespace, page, identity, start if history else None)

    visits = ctx.get("visits")
    parts = []
    if history and isinstance(visits, list):
        for item in visits[:32]:
            if not isinstance(item, dict) or (start := _number(item.get("t_start"))) is None:
                continue
            if ref := visit_ref(item.get("visit_id"), start):
                parts.append(
                    {
                        "visit_ref": ref,
                        "t_start": start,
                        "history_duration_ms": _number(item.get("dwell_ms")) or None,
                    }
                )
    dwell = _number(ctx.get("dwell_ms"))
    foreground = extension and ctx.get("duration_source") == "foreground" and dwell is not None
    historical = history and ctx.get("duration_source") == "visit_duration" and bool(dwell)
    depth = ctx.get("scroll_depth")
    name = _choice(str(ctx.get("browser") or "").lower(), _BROWSERS)
    identity = (
        "profile"
        if history
        else "user_label"
        if extension and ctx.get("browser_source") == "user_label"
        else "unknown"
    )
    details: dict[str, Any] = {}
    if history and kind == "search_query":
        details["search_source"] = _choice(ctx.get("search_source"), {
            "url", "keyword_search_terms", "content_annotations",
        })
    if extension and kind in ("page_read", "page_pin", "feed_view", "object_view", "content_note"):
        for key in ("word_count", "han_chars", "latin_words", "original_chars"):
            if (n := _number(ctx.get(key))) is not None:
                details[key] = n
    if extension and kind == "content_note":
        details["note_target"] = _choice(ctx.get("note_target"), NOTE_TARGETS)
        if ctx.get("item_ref"):
            details["item_ref"] = opaque("item_ref")
    if extension and kind == "reading_progress":
        details["boundary"] = _choice(ctx.get("boundary"), {
            "checkpoint", "hidden", "idle", "blur", "route", "pagehide", "suspended",
        })
        details["focus_count"] = _number(ctx.get("focus_count"))
        size = ctx.get("article_estimate")
        if isinstance(size, dict):
            details["article_estimate"] = {
                "han_chars": _number(size.get("han_chars")),
                "latin_words": _number(size.get("latin_words")),
                "observed_at_ms": _number(size.get("observed_at_ms")),
                "truncated": size.get("truncated") is True,
            }
        coverage = ctx.get("viewport_coverage")
        if ctx.get("scrollable") is True and type(coverage) in (int, float) and 0 <= coverage <= 1:
            details["viewport_coverage"] = coverage
    if extension and kind in ("feed_view", "feed_reaction", *OBJECT_KINDS):
        details["item_ref"] = opaque("item_ref")
        if kind in OBJECT_KINDS:
            details["item_type"] = _choice(ctx.get("item_type"), ITEM_TYPES)
            details["object_source"] = _choice(ctx.get("object_source"), OBJECT_SOURCES)
        if kind in ("feed_view", "object_view"):
            details["item_visible_ms"] = _number(ctx.get("item_visible_ms"))
            details["item_published_at_ms"] = _number(ctx.get("item_published_at_ms"))
        elif kind == "media_progress":
            for key in ("played_ms", "playback_ms", "duration_ms"):
                if (ms := _number(ctx.get(key))) is not None:
                    details[key] = ms
        else:
            details["reaction_evidence"] = _choice(ctx.get("reaction_evidence"), REACTION_EVIDENCE)
    if extension and kind == "link_follow":
        details["target_match"] = _choice(ctx.get("target_match"), {"href", "expanded"})
        details["navigation_source"] = _choice(ctx.get("navigation_source"), {"same_tab", "opener_tab"})
        if ctx.get("from_visit") and ctx.get("from_page"):
            from_page = digest("browser-v1", namespace, "page_ref", ctx["from_page"])
            details["from_visit_ref"] = digest("visit-v1", namespace, from_page, ctx["from_visit"], None)
        if ctx.get("from_item"):
            details["from_item_ref"] = digest("browser-v1", namespace, "item_ref", ctx["from_item"])
    if history and kind in ("bookmark", "bookmark_change", "bookmark_reconcile"):
        key = prov.get("source_id") if kind == "bookmark" else ctx.get("bookmark_ref")
        if key:
            details["bookmark_ref"] = digest("bookmark-v1", namespace, key)
        if kind == "bookmark_reconcile":
            details["bookmark_state"] = _choice(ctx.get("bookmark_state"), {"present", "absent"})
        if kind == "bookmark_change":
            details["bookmark_change"] = _choice(ctx.get("bookmark_change"), {"added", "removed", "moved", "edited"})
    return {
        **details,
        "capture_method": method,
        "browser": name if identity != "unknown" else "unknown",
        "browser_source": identity if name != "unknown" else "unknown",
        "engine": _choice(ctx.get("engine"), {"chromium", "safari", "firefox"}),
        "profile_ref": opaque("profile_ref"),
        "window_ref": opaque("window_ref") if extension else None,
        "tab_ref": opaque("tab_ref") if extension else None,
        "document_ref": opaque("document_ref") if extension else None,
        "page_ref": page,
        "visit_ref": None if parts else visit_ref(visit, event.get("t_start")),
        **({"visits": parts} if parts else {}),
        "synced_visit": ctx.get("synced_visit")
        if history and type(ctx.get("synced_visit")) is bool
        else None,
        "content_source": source,
        "content_observed_at_ms": _number(ctx.get("content_observed_at_ms")),
        "truncated": ctx.get("truncated") if type(ctx.get("truncated")) is bool else None,
        "action": action,
        "action_source": _choice(
            ctx.get("action_source"),
            {
                "extension_command",
                "trusted_event",
                "viewport",
                "focus_gate",
                "selection_observed",
            },
        )
        if extension and action != "none"
        else None,
        "capture_seq": _number(ctx.get("capture_seq")) if extension else None,
        "duration_source": "foreground"
        if foreground
        else "visit_duration"
        if historical
        else "unknown",
        "foreground_ms": dwell if foreground else None,
        "history_duration_ms": dwell if historical else None,
        "scroll_depth": depth
        if extension
        and ctx.get("scrollable") is True
        and type(depth) in (int, float)
        and 0 <= depth <= 1
        else None,
    }

def _owner_records(conn: sqlite3.Connection, connector: str, keys: list[str]):
    if not keys:
        return
    for row in conn.execute(
        f"""SELECT id, source_id, event_json, privacy_tier FROM raw_events
            WHERE source='browser' AND connector=? AND deleted=0
            AND (valid_until IS NULL OR valid_until>?)
            AND source_id IN ({','.join('?' for _ in keys)})""",
        [connector, now_ms(), *keys],
    ):
        try:
            rec = json.loads(row[2])
        except (ValueError, TypeError):
            continue
        if isinstance(rec, dict):
            if connector == "browser-mv3" and row[3] != "local_only":
                privacy = rec.get("privacy")
                if not isinstance(privacy, dict) or privacy.get("device_bound") is not True:
                    continue
            yield row[0], row[1], rec


def owner_visit_details(
    conn: sqlite3.Connection, records: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Local UI only. Bounded indexed lookups for siblings across list pages.

    Never feed this projection back into a raw event, export or agent response.
    Match the opaque, scoped visit, never URL or time proximity.
    """
    parents: dict[str, dict[str, Any]] = {}
    result: dict[str, dict[str, Any]] = {}
    views: dict[str, list[tuple[str, str, str, tuple | None]]] = {}
    bookmarks: dict[str, dict[str, list[tuple[str, str]]]] = {}

    def identity(ctx: dict[str, Any]) -> tuple:
        return ctx.get("item_type"), ctx.get("object_source"), ctx.get("item_url")

    def want_item(sid: str, rec: dict[str, Any], ev: dict[str, Any]) -> None:
        ctx = rec.get("context") or {}
        seq = _number(ctx.get("view_seq"))
        item = ev.get("from_item_ref") or ev.get("item_ref")
        visit = ev.get("from_visit_ref") or ev.get("visit_ref")
        key = ctx.get("from_visit") or ctx.get("visit_id")
        if ev.get("profile_ref") and seq and item and visit and isinstance(key, str):
            # A navigation may start at either kind of card. Only accept a unique match.
            link = rec["kind"] == "link_follow"
            expected = None if link else identity(ctx)
            if link or rec["kind"] == "feed_reaction":
                views.setdefault(f"mv3:{key}#view-{seq}", []).append((sid, item, visit, expected))
            if link or rec["kind"] in OBJECT_KINDS:
                views.setdefault(f"mv3:{key}#object-{seq}", []).append((sid, item, visit, expected))

    for rec in records:
        prov = rec.get("provenance") or {}
        sid = prov.get("source_id")
        connector = prov.get("connector")
        if not isinstance(sid, str) or not isinstance(connector, str):
            continue
        if rec.get("kind") in ("bookmark_change", "bookmark_reconcile") and connector.startswith("read-for-agent/"):
            key = (rec.get("context") or {}).get("bookmark_ref")
            ref = browser_evidence(rec).get("bookmark_ref")
            if isinstance(key, str) and ref:
                bookmarks.setdefault(connector, {}).setdefault(key, []).append((sid, ref))
        if connector != "browser-mv3" or not sid.startswith("mv3:"):
            continue
        if rec.get("kind") in ("feed_reaction", "link_follow", "object_action", "media_progress"):
            ev = browser_evidence(rec)
            if rec["kind"] == "link_follow":
                result.setdefault(sid, {})["incoming"] = {
                    **ev, "source_url": (rec.get("content") or {}).get("source_url"),
                }
            want_item(sid, rec, ev)
        elif rec.get("kind") == "page_read" and "#" not in sid:
            ev = browser_evidence(rec)
            if ev["visit_ref"] and ev["profile_ref"]:
                parents[sid] = ev

    keys = [sid + suffix for sid in parents for suffix in ("#reading", "#follow")]
    for rid, sid, sibling in _owner_records(conn, "browser-mv3", keys):
        ev = browser_evidence(sibling)
        parent = sid.partition("#")[0]
        original = parents[parent]
        if ev["visit_ref"] != original["visit_ref"] or any(
            original.get(k) and original[k] != ev.get(k) for k in ("document_ref", "tab_ref")
        ):
            continue
        if sibling["kind"] == "reading_progress":
            # A very recent page upgrade may be newer than the last checkpoint.
            if (ev["foreground_ms"] or 0) < (original["foreground_ms"] or 0):
                continue
            progress = {k: ev[k] for k in (
                "foreground_ms", "scroll_depth", "boundary", "focus_count", "viewport_coverage"
            ) if k in ev}
            result.setdefault(parent, {})["progress"] = {**progress, "id": rid}
        elif sibling["kind"] == "link_follow":
            info = {k: ev[k] for k in ("from_visit_ref", "from_item_ref", "target_match", "navigation_source") if k in ev}
            result.setdefault(parent, {})["incoming"] = {
                **info, "id": rid, "source_url": sibling["content"].get("source_url"),
            }
            want_item(parent, sibling, ev)

    # Titles live in the original record only. Withdrawing the item removes the
    # preview from all reactions and follows, including those on a different page.
    for rid, key, rec in _owner_records(conn, "browser-mv3", list(views)):
        ev = browser_evidence(rec)
        if rec.get("kind") != ("object_view" if "#object-" in key else "feed_view"):
            continue
        content = rec.get("content") or {}
        for sid, item, visit, expected in views[key]:
            if (ev.get("item_ref") == item and ev["visit_ref"] == visit
                    and (expected is None or identity(rec["context"]) == expected)):
                details = result.setdefault(sid, {})
                if "item" in details:
                    del details["item"]  # Both indexed candidates matched a link. Do not guess.
                    continue
                details["item"] = {
                    "id": rid, "url": rec["context"].get("item_url"),
                    "title": _item_preview(content, rec["kind"] == "object_view"),
                }
    for connector, refs in bookmarks.items():
        for rid, key, rec in _owner_records(conn, connector, list(refs)):
            if rec.get("kind") != "bookmark":
                continue
            ref = browser_evidence(rec).get("bookmark_ref")
            for sid, expected in refs[key]:
                if ref == expected:
                    result.setdefault(sid, {})["bookmark"] = {
                        "id": rid, "title": rec["content"].get("title"), "url": rec["content"].get("url_norm"),
                        "folder": rec["context"].get("folder"),
                    }
    return result


def _item_preview(content: dict[str, Any], generic: bool) -> str:
    text = str(content.get("text") or "")[:160]
    if generic:
        # Many cards repeat the heading at the beginning of their summary.
        # Keep the original DOM excerpt intact for evidence and indexing.
        text = re.sub(r"^(.{3,64}?) (?=\1)", "", text, count=1)
    return " · ".join(filter(None, [str(content.get("author") or "")[:96], text[:80]]))


def owner_browser_target(
    kind: str, content: dict[str, Any], ctx: dict[str, Any], details: dict[str, Any], title: str, url: str,
) -> tuple[str, str]:
    """Resolve the display target of an owner-visible record without rewriting L0."""
    if kind in OBJECT_KINDS or (kind in ("feed_view", "feed_reaction", "content_note") and ctx.get("item_url")):
        label = (details.get("item") or {}).get("title") or _item_preview(content, kind in OBJECT_KINDS)
        fallback = "信息流条目" if kind not in OBJECT_KINDS else "页面内条目"
        return label or fallback, ctx.get("item_url") or url
    if kind in ("link_follow", "reading_progress"):
        return url, url
    if kind in ("bookmark_change", "bookmark_reconcile") and (bookmark := details.get("bookmark")):
        return bookmark.get("title") or title, bookmark.get("url") or url
    return title, url


def display_dwell(evidence: dict[str, Any], details: dict[str, Any]) -> int:
    if evidence.get("reaction_evidence") or evidence.get("action") == "note":
        return 0
    if "playback_ms" in evidence:
        return evidence["playback_ms"] or 0
    if "item_visible_ms" in evidence:
        return evidence["item_visible_ms"] or 0
    progress = details.get("progress") or {}
    return progress.get("foreground_ms") or evidence["foreground_ms"] or evidence["history_duration_ms"] or 0
