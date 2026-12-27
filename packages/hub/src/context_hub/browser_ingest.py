"""Validation shared by the browser collector, Workbench and standalone Hub."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

from .atomic_io import backup_corrupt_file, read_json_dict_safe
from .cloud_files import local_file_stat, safe_directory
from .models import Privacy, RawEventIn
from .privacy import sanitize_browser_source_id, sanitize_http_url, sanitize_raw_event_urls

if TYPE_CHECKING:
    from .store import HubStore


EXTENSION_ORIGINS = ("chrome-extension://", "moz-extension://")
_TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_SUFFIX = {"page_read": "", "page_pin": r"#pin-[\w-]+", "excerpt": r"#(?:ex|clip)-[\w-]+", "page_activity": r"#act-[\w-]+"}
OBJECT_KINDS = ("object_view", "object_action", "media_progress")
ITEM_TYPES = ("post", "comment", "article", "product", "video", "audio")
OBJECT_SOURCES = ("permalink", "identifier", "local")
FEED_REACTIONS = ("like", "unlike", "save", "unsave", "repost", "unrepost", "upvote", "unupvote")
OBJECT_REACTIONS = (*FEED_REACTIONS, "downvote", "undownvote", "follow", "unfollow")
REACTION_EVIDENCE = ("ui_transition", "rolled_back", "unconfirmed")
NOTE_TARGETS = ("page", "selection", "post")
_OBSERVATIONS = {
    "content_note": r"#note-[1-9]\d{0,15}",
    "object_view": r"#object-[1-9]\d{0,15}", "object_action": r"#interaction-[1-9]\d{0,15}",
    "media_progress": r"#media-[1-9]\d{0,15}",
    "reading_progress": r"#reading", "feed_view": r"#view-[1-9]\d{0,15}",
    "feed_reaction": r"#reaction-[1-9]\d{0,15}", "link_follow": r"#follow",
}
_SUFFIX.update(_OBSERVATIONS)
_ACTIONS = frozenset({"link_click", "button_click", "control_click", "scroll", "submit", "foreground"})


def observation_only(source: str, kind: str) -> bool:
    """No topic, project or episode can be inferred from these local signals."""
    return source == "browser" and (kind in _OBSERVATIONS or kind in ("bookmark_change", "bookmark_reconcile"))


def load_domain_policy(path: Path | None, *, read_only: bool = False) -> dict[str, Any]:
    """Missing means default policy. Read-only checks never back up or open cloud stubs."""
    if path is None:
        return {}
    error = {"config_error": True}
    try:
        path = path.expanduser()
        path.lstat()
        if read_only and (not safe_directory(path.parent) or local_file_stat(path) is None):
            return error
        if not path.is_file():
            return error
    except FileNotFoundError:
        return {}
    except OSError:
        return error
    raw, corrupt = read_json_dict_safe(path, backup_invalid=not read_only)
    if corrupt or raw is None:
        return error
    try:
        for key in ("blocked_domains", "local_only_domains", "disabled_browsers"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError
            if key != "disabled_browsers":
                for rule in values:
                    rule_domain(rule)
        for key in ("sync_bookmarks", "sync_search_queries", "enrich_public_bodies"):
            if key in raw and not isinstance(raw[key], bool):
                raise ValueError
        for key in ("min_dwell_ms", "max_enrich_per_sync", "enrich_timeout_s", "enrich_batch_timeout_s"):
            if key in raw:
                value = raw[key]
                if isinstance(value, bool) or not math.isfinite(float(value)):
                    raise ValueError
                if key in ("min_dwell_ms", "max_enrich_per_sync"):
                    int(value)
    except (TypeError, ValueError, OverflowError):
        if not read_only:
            backup_corrupt_file(path)
        return error
    # Read older user restrictions as exclusions. Never import their content
    # under a broader default, including via alternate/markdown source URLs.
    if raw.get("local_only_domains"):
        raw["blocked_domains"] = sorted(set(raw.get("blocked_domains", [])) | set(raw["local_only_domains"]))
        raw.pop("local_only_domains")
    return raw


def rule_domain(rule: str) -> str:
    value = rule.strip().casefold().removeprefix("*.").strip(".")
    if not value or re.search(r"[\s\\%/?#@*]", value):
        raise ValueError("Invalid browser domain rule")
    parts = urlsplit("//" + value)
    if not parts.hostname or parts.port == 0:
        raise ValueError("Invalid browser domain rule")
    domain = parts.hostname.rstrip(".").encode("idna").decode("ascii")
    if ":" not in domain and not re.fullmatch(r"[a-z0-9_-]+(?:[.][a-z0-9_-]+)*", domain):
        raise ValueError("Invalid browser domain rule")
    return domain


def host_matches_rule(host: str, rule: str) -> bool:
    try:
        host = host.strip().casefold().rstrip(".").encode("idna").decode("ascii")
        domain = rule_domain(rule)
    except ValueError:
        return False
    # Browser canonical URLs lose a leading www. Preserve an explicit rule for it.
    return host == domain or host == domain.removeprefix("www.") or host.endswith("." + domain)


def _reject(message: str, status: int = 400) -> NoReturn:
    # Keep the policy reader usable by the collector without initializing the store.
    from .store import HubStoreError

    raise HubStoreError(message, status)


def _http_host(value: Any) -> str:
    if isinstance(value, str):
        try:
            parts = urlsplit(value)
            host = parts.hostname
            if (parts.scheme in {"http", "https"} and host and parts.port != 0
                    and not re.search(r"[\s\\%]", host)):
                return host
        except ValueError:
            pass
    _reject("Invalid browser URL")


def _is_capture(ev: RawEventIn) -> bool:
    return ev.source == "browser" and ev.provenance.connector == "browser-mv3"


def undo_binding(origin: str, token: str | None) -> str | None:
    """Derive a delete-only receipt. Never store the install secret in evidence or logs."""
    origin = origin.strip().lower()
    if not re.fullmatch(r"chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+", origin):
        return None
    if not token or not re.fullmatch(r"[a-f0-9]{64}", token):
        return None
    return hashlib.sha256(f"browser-undo-v1\0{origin}\0{token}".encode("ascii")).hexdigest()


REVERSIBLE_KINDS = ("excerpt", "page_pin", "content_note")


def legacy_undo_origin(headers: Mapping[str, str], pairing: Callable[[], dict[str, Any]]) -> str:
    """Only legacy, unpaired extension builds get a short, process-local undo window."""
    if "x-rawmemory-revoke-token" in headers or "x-rawmemory-extension-token" in headers:
        return ""
    origin = headers.get("origin", "").strip().lower()
    if not re.fullmatch(r"chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+", origin):
        return ""
    state = pairing()
    if state.get("paired") and origin == str(state.get("extension_origin") or "").strip().lower():
        return ""
    return origin


class RecentBrowserUndo:
    """Remember exact inserts until their short undo window closes, never updates or replays."""

    TTL_MS = 900_000
    MAX_ORIGINS = 16
    MAX_PER_ORIGIN = 512

    def __init__(self, clock: Callable[[], int]):
        self._clock = clock
        self._lock = threading.Lock()
        self._recent: OrderedDict[str, OrderedDict[str, tuple[int, str]]] = OrderedDict()

    def record(self, origin: str, created: list[tuple[str, str]]) -> None:
        if not origin or not created:
            return
        with self._lock:
            now = self._clock()
            for key, bucket in list(self._recent.items()):
                while bucket:
                    stamp, _ = next(iter(bucket.values()))
                    if 0 <= now - stamp < self.TTL_MS:
                        break
                    bucket.popitem(last=False)
                if not bucket:
                    del self._recent[key]
            bucket = self._recent.setdefault(origin, OrderedDict())
            for source_id, raw_id in created:
                sid = sanitize_browser_source_id(source_id)
                if sid and raw_id:
                    bucket[sid] = (now, raw_id)
                    bucket.move_to_end(sid)
            while len(bucket) > self.MAX_PER_ORIGIN:
                bucket.popitem(last=False)
            self._recent.move_to_end(origin)
            while len(self._recent) > self.MAX_ORIGINS:
                self._recent.popitem(last=False)

    def undo(self, store: HubStore, origin: str, source_id: str) -> dict[str, Any] | None:
        if not origin:
            return None
        sid = sanitize_browser_source_id(source_id)
        with self._lock:
            entry = self._recent.get(origin, {}).get(sid)
            if not entry or not 0 <= self._clock() - entry[0] < self.TTL_MS:
                return None
        # Check the original, unmodified row in the write transaction. A write
        # failure leaves the short retry window intact. Never hold a lock across SQL.
        result = store.undo_recent_browser_capture(source_id, entry[1])
        with self._lock:
            bucket = self._recent.get(origin)
            if bucket and bucket.get(sid) == entry:
                bucket.pop(sid)
                if not bucket:
                    del self._recent[origin]
        return result


def pending_undo_key(binding: str, source_id: str) -> str | None:
    """Identify one in-flight, versioned action without retaining URLs or a reusable credential."""
    visit, sep, suffix = source_id.partition("#")
    if not sep or not visit.startswith("mv3:") or not _TOKEN.fullmatch(visit[4:]):
        return None
    if not any(re.fullmatch(_SUFFIX[kind], "#" + suffix, re.ASCII) for kind in REVERSIBLE_KINDS):
        return None
    return hashlib.sha256(f"{binding}\0{source_id}".encode("ascii")).hexdigest()


def _observation_access(ev: RawEventIn) -> Privacy:
    # The new companion records the grant at capture, before any offline
    # queueing. Preserve explicit restrictions and pre-upgrade observations.
    access = ev.privacy
    if access.tier == "shareable" and access.device_bound is True and access.locked is True:
        return access
    return access.model_copy(update={"tier": "local_only", "locked": True})


def _activity(ev: RawEventIn) -> RawEventIn:
    ctx = ev.context
    action = ctx.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        _reject("Unknown browser action")
    expected_source = {"foreground": "focus_gate", "scroll": "viewport"}.get(action, "trusted_event")
    if ctx.get("action_source", expected_source) != expected_source:
        _reject("Inconsistent browser action source")
    allowed = {
        "capture_method", "engine", "browser", "browser_source", "domain", "profile_ref", "tab_ref", "window_ref",
        "document_ref", "page_ref", "visit_id", "capture_seq", "duration_source", "action",
        "action_source", "dwell_ms", "scroll_depth", "scrollable", "parent_source_id",
        "word_count", "curation_tier", "content_source",
    }
    if (ctx.keys() - allowed or ev.content.keys() - {"url", "url_norm", "title", "text"}
            or ev.content.get("text") or ev.content.get("title")):
        _reject("Browser actions cannot contain page text or field values")
    url = ev.content["url"].partition("?")[0]
    return ev.model_copy(update={
        "content": {"url": url, "url_norm": url, "title": "", "text": ""},
        "provenance": ev.provenance.model_copy(update={"locator": url}),
        "privacy": _observation_access(ev),
    })


def _item_identity(ev: RawEventIn, allowed: set[str], content: dict[str, str]) -> None:
    """Validate one item without assuming the page URL identifies the item."""
    ctx = ev.context
    generic = ev.kind in OBJECT_KINDS
    allowed.update(("item_ref", "item_url"))
    if not isinstance(ctx.get("item_ref"), str) or not re.fullmatch(r"[0-9a-f]{16}", ctx["item_ref"]):
        _reject("Invalid item reference")
    if generic:
        allowed.update(("item_type", "object_source"))
        if (ctx.get("item_type") not in ITEM_TYPES or ctx.get("object_source") not in OBJECT_SOURCES
                or (ctx["object_source"] == "permalink") != ("item_url" in ctx)):
            _reject("Invalid object identity")
    if not generic or "item_url" in ctx:
        item_url = ctx.get("item_url")
        if (_http_host(item_url) != _http_host(content["url"]) or len(item_url) > 2048
                or item_url != sanitize_http_url(item_url).partition("?")[0]):
            _reject("Invalid item permalink")


def _note(ev: RawEventIn, allowed: set[str], content: dict[str, str]) -> None:
    """An explicit local endorsement carries its own snapshot, never a platform action."""
    ctx = ev.context
    target, source = ctx.get("note_target"), ctx.get("content_source")
    allowed.update(("action", "action_source", "note_target", "truncated", "content_observed_at_ms"))
    if (ev.actor != "self" or ev.t_start != ev.t_end
            or ev.provenance.source_id != f"mv3:{ctx['visit_id']}#note-{ctx['capture_seq']}"
            or ctx.get("action") != "note" or ctx.get("action_source") != "extension_command"
            or target not in NOTE_TARGETS or source not in ("dom", "selection", "metadata")
            or (target == "selection") != (source == "selection")
            or not {"truncated", "content_observed_at_ms", "word_count", "scroll_depth"} <= ctx.keys()
            or ctx["content_observed_at_ms"] > ev.t_start):
        _reject("Invalid note command")
    if target == "post" or (target == "selection" and ("item_ref" in ctx or "item_url" in ctx)):
        _item_identity(ev, allowed, content)
    title, text, author = ev.content.get("title"), ev.content.get("text"), ev.content.get("author", "")
    if (not isinstance(title, str) or len(title) > 512 or not isinstance(text, str) or len(text) > 4096
            or not isinstance(author, str) or len(author) > 96
            or (source == "selection" and not text.strip()) or (source == "metadata" and text)):
        _reject("Invalid note snapshot")
    content.update(title=title, text=text, author=author)


def _item_observation(ev: RawEventIn, allowed: set[str], content: dict[str, str]) -> None:
    _item_identity(ev, allowed, content)
    ctx = ev.context
    generic = ev.kind in OBJECT_KINDS
    assert ev.t_end is not None
    elapsed = ev.t_end - ev.t_start
    if ev.kind in ("feed_reaction", "object_action"):
        allowed.update(("reaction", "reaction_evidence"))
        if (ctx.get("reaction") not in (OBJECT_REACTIONS if generic else FEED_REACTIONS)
                or ctx.get("reaction_evidence") not in REACTION_EVIDENCE
                or elapsed > (10_000 if generic else 5000)):
            _reject("Invalid interaction transition")
    elif ev.kind == "media_progress":
        allowed.update(("played_ms", "playback_ms", "duration_ms"))
        # Playback rate affects media time, not elapsed foreground wall time.
        if (ctx["item_type"] not in ("video", "audio")
                or any(type(ctx.get(k)) is not int or not 1 <= ctx[k] <= 2**53 - 1
                       for k in ("played_ms", "playback_ms", "duration_ms") if k != "duration_ms" or k in ctx)
                or ctx["playback_ms"] > min(ctx["dwell_ms"], elapsed) + 1):
            _reject("Invalid media progress")
    else:
        allowed.update(("item_visible_ms", "item_published_at_ms", "content_observed_at_ms",
                        "han_chars", "latin_words", "truncated"))
        text, author = ev.content.get("text"), ev.content.get("author", "")
        title = ev.content.get("title", "")
        # A trusted interaction can snapshot a card before the first measured
        # interval. Its permalink and #view-N were checked above. A later
        # checkpoint extends that same record without fabricating dwell here.
        if (not isinstance(title, str) or len(title) > (160 if generic else 0)
                or not isinstance(text, str) or len(text) > (512 if generic else 4096) or not isinstance(author, str)
                or len(author) > 96 or ctx.get("content_source") not in ("dom", "none")
                or type(ctx.get("item_visible_ms")) is not int or ctx["item_visible_ms"] < 0
                or ctx["item_visible_ms"] != elapsed or ctx["item_visible_ms"] > ctx["dwell_ms"] + 1):
            _reject("Invalid item observation")
        content.update(title=title, text=text, author=author)


def _observation(ev: RawEventIn) -> RawEventIn:
    """Small, typed, permanently local payloads. Reject arbitrary DOM fields."""
    ctx = ev.context
    allowed = {
        "capture_method", "engine", "browser", "browser_source", "domain", "profile_ref", "tab_ref", "window_ref",
        "document_ref", "page_ref", "visit_id", "capture_seq", "duration_source", "dwell_ms",
        "scroll_depth", "parent_source_id", "word_count", "curation_tier", "content_source",
    }
    url = ev.content["url"].partition("?")[0]
    content = {"url": url, "url_norm": url, "title": "", "text": ""}
    if (ev.t_end is None or ev.t_start < 0 or ev.t_end < ev.t_start
            or ctx.get("parent_source_id") != "mv3:" + ctx["visit_id"]
            or ctx.get("curation_tier") != "raw" or "dwell_ms" not in ctx
            or ctx.get("engine") != "chromium" or len(url) > 8192
            or len(str(ctx.get("browser", ""))) > 64):
        _reject("Invalid observation metadata")
    if ev.kind not in ("feed_view", "object_view", "content_note") and (
            ev.content.get("text") or ev.content.get("title") or ctx.get("content_source") != "none"):
        _reject("Unexpected browser observation content")
    if ev.kind != "link_follow" and ctx.get("duration_source") != "foreground":
        _reject("Expected a foreground observation")
    if ev.kind == "content_note":
        _note(ev, allowed, content)
    elif ev.kind == "reading_progress":
        allowed.update(("boundary", "focus_count", "viewport_coverage", "scrollable", "article_estimate"))
        if "article_estimate" in ctx:
            size = ctx["article_estimate"]
            if (not isinstance(size, dict)
                    or size.keys() != {"han_chars", "latin_words", "truncated", "observed_at_ms"}
                    or type(size["truncated"]) is not bool
                    or any(type(size[k]) is not int or not 0 <= size[k] <= 64_000 for k in ("han_chars", "latin_words"))
                    or type(size["observed_at_ms"]) is not int
                    or not ev.t_start <= size["observed_at_ms"] <= ev.t_end):
                _reject("Invalid article size estimate")
        if (ctx.get("boundary") not in ("checkpoint", "hidden", "idle", "blur", "route", "pagehide", "suspended")
                or type(ctx.get("focus_count")) is not int or not 1 <= ctx["focus_count"] <= 2**31
                or not isinstance(ctx.get("scrollable"), bool)
                or ctx["dwell_ms"] > ev.t_end - ev.t_start + 1):
            _reject("Invalid reading interval")
        if "viewport_coverage" in ctx and (not ctx["scrollable"]
                or type(ctx["viewport_coverage"]) not in (int, float) or not 0 <= ctx["viewport_coverage"] <= 1):
            _reject("Invalid reading coverage")
    elif ev.kind == "link_follow":
        allowed.update(("from_visit", "from_page", "from_item", "navigation_source", "clicked_at_ms", "target_match"))
        source_url = ev.content.get("source_url")
        _http_host(source_url)
        if (any(not isinstance(ctx.get(k), str) or not _TOKEN.fullmatch(ctx[k])
                for k in ("from_visit", "from_page", "from_item") if k != "from_item" or k in ctx)
                or ctx["from_visit"] == ctx["visit_id"] or ctx["from_page"] == ctx["page_ref"]
                or ctx.get("navigation_source") not in ("same_tab", "opener_tab")
                or ctx.get("target_match") not in ("href", "expanded")
                or ctx.get("duration_source") != "unknown" or ctx["dwell_ms"] != 0
                or type(ctx.get("clicked_at_ms")) is not int
                or not 0 <= ev.t_start - ctx["clicked_at_ms"] <= 12_000):
            _reject("Invalid navigation observation")
        content["source_url"] = sanitize_http_url(source_url).partition("?")[0]
    else:
        _item_observation(ev, allowed, content)
    if "view_seq" in ctx:
        if (ev.kind not in ("feed_reaction", "link_follow", "object_action", "media_progress")
                or not (ctx.get("from_item") or ctx.get("item_ref"))
                or type(ctx["view_seq"]) is not int or not 1 <= ctx["view_seq"] <= 2**53 - 1):
            _reject("Invalid item view reference")
        allowed.add("view_seq")
    if ctx.keys() - allowed or ev.content.keys() - content.keys():
        _reject("Unexpected observation fields")
    return ev.model_copy(update={
        "content": content,
        "provenance": ev.provenance.model_copy(update={"locator": url}),
        "privacy": _observation_access(ev),
    })


def validate_capture(ev: RawEventIn) -> RawEventIn:
    """Validate the versioned transport. Accept previous extension spools as legacy."""
    ctx = ev.context
    prov = ev.provenance
    if not _is_capture(ev):
        if ev.source == "browser" and (ev.kind == "page_activity" or ev.kind in _OBSERVATIONS or ctx.get("capture_method") == "mv3"):
            _reject("Invalid browser capture source")
        return ev
    excerpts = ev.content.get("excerpts", [])
    if not isinstance(excerpts, list) or not all(isinstance(item, dict) for item in excerpts):
        _reject("Invalid browser excerpts")
    if not (prov.source_id.startswith("mv3:") or ev.kind == "page_activity" or ev.kind in _OBSERVATIONS
            or "capture_method" in ctx or "capture_seq" in ctx or "page_ref" in ctx):
        return ev
    visit = ctx.get("visit_id")
    seq = ctx.get("capture_seq")
    if (ctx.get("capture_method") != "mv3" or ev.kind not in _SUFFIX
            or any(not isinstance(v, str) or not _TOKEN.fullmatch(v) for v in (visit, ctx.get("page_ref")))
            or type(seq) is not int or not 1 <= seq <= 2**53 - 1):
        _reject("Invalid browser visit, sequence or page identity")
    parent = f"mv3:{visit}"
    if (not re.fullmatch(re.escape(parent) + _SUFFIX[ev.kind], prov.source_id, re.ASCII)
            or ctx.get("parent_source_id", parent) != parent):
        _reject("Browser event does not belong to the declared visit")
    url = ev.content.get("url")
    # Owner filters must resolve to the measured URL, never a sender label.
    host = _http_host(url).lower().rstrip(".")
    if ctx.get("domain") != host:
        ctx = {**ctx, "domain": host}
        ev = ev.model_copy(update={"context": ctx})
    if ev.content.get("url_norm") != url or (prov.locator and prov.locator != url):
        _reject("Inconsistent browser page URL")
    for key in ("profile_ref", "tab_ref", "window_ref", "document_ref"):
        if key in ctx and (not isinstance(ctx[key], str) or not _TOKEN.fullmatch(ctx[key])):
            _reject("Invalid browser reference")
    for key in ("word_count", "dwell_ms", "original_chars", "content_observed_at_ms",
                "han_chars", "latin_words", "item_published_at_ms"):
        if key in ctx and (type(ctx[key]) is not int or not 0 <= ctx[key] <= 2**53 - 1):
            _reject("Invalid browser observation")
    if "scroll_depth" in ctx and (type(ctx["scroll_depth"]) not in (int, float) or not 0 <= ctx["scroll_depth"] <= 1):
        _reject("Invalid browser scroll depth")
    if any(key in ctx and not isinstance(ctx[key], bool) for key in ("truncated", "scrollable")):
        _reject("Invalid browser observation flag")
    if ev.t_end is not None and ev.t_end < ev.t_start:
        _reject("t_end must be >= t_start")
    if "browser_source" in ctx and (ctx["browser_source"] != "user_label" or not isinstance(ctx.get("browser"), str)):
        _reject("Invalid browser label source")
    if ev.kind == "page_activity":
        return _activity(ev)
    if ev.kind in _OBSERVATIONS:
        return _observation(ev)
    if "action" in ctx:
        _reject("Only browser activity events can carry actions")
    return ev


def prepare_events(events: list[RawEventIn], store: HubStore, origin: str) -> list[RawEventIn]:
    """Preflight an entire HTTP delivery before appending anything to L0."""
    extension = origin.strip().lower().startswith(EXTENSION_ORIGINS)
    policy: dict[str, Any] | None = None
    prepared = []
    visits: dict[str, tuple[str, str]] = {}
    captures: dict[str, RawEventIn] = {}
    for raw in events:
        if extension and (
            not _is_capture(raw) or raw.kind not in _SUFFIX or raw.actor not in (None, "self")
            or raw.id is not None or raw.episode_id is not None or raw.links or raw.anchors
            or raw.project or raw.location or raw.provenance.extra or raw.provenance.content_hash
            or raw.content.get("body_blob_sha256") or raw.context.get("project")
            or raw.context.get("consumption_mode") or raw.context.get("session_id")
        ):
            _reject("Extension origins can only submit browser captures", 403)
        ev = sanitize_raw_event_urls(raw)
        if _is_capture(ev):
            if policy is None:
                policy = load_domain_policy(store.data_dir / "browser_config.json")
            if policy.get("config_error"):
                _reject("Browser policy is unavailable", 503)
            hosts = {_http_host(raw.content.get("url")), _http_host(ev.content.get("url_norm"))}
            for value in (raw.content.get("source_url"), raw.context.get("item_url"), raw.context.get("markdown_source_url"),
                          raw.context.get("source_url"), raw.provenance.locator):
                if value:
                    hosts.add(_http_host(value))
            if ev.content["url_norm"] != ev.content["url"]:
                _reject("Inconsistent browser page URL")
            if any(host_matches_rule(host, rule) for host in hosts for rule in policy.get("blocked_domains", [])):
                _reject("Browser capture is blocked by domain policy", 403)
        ev = validate_capture(ev)
        if _is_capture(ev) and ev.context.get("capture_method") == "mv3":
            binding = (ev.context["page_ref"], ev.content["url"].partition("?")[0])
            if visits.setdefault(ev.context["visit_id"], binding) != binding:
                _reject("Visit already belongs to a different page", 409)
            previous = captures.setdefault(ev.provenance.source_id, ev)
            if previous is not ev:
                is_older_delivery(previous.model_dump(), ev.model_dump())
        prepared.append(ev)
    # Multi-item batches can span multiple write transactions. Catch conflicts
    # against committed pages before writing the first chunk. The writer always
    # repeats these checks under its own lock in case another request intervened.
    if len(events) > 1 and captures:
        with store.read_snapshot() as conn:
            for source_id, ev in captures.items():
                old = conn.execute(
                    """SELECT event_json FROM raw_events WHERE source='browser'
                       AND connector='browser-mv3' AND source_id=? AND deleted=0""",
                    (source_id,),
                ).fetchone()
                if old:
                    is_older_delivery(json.loads(old[0]), ev.model_dump())
                else:
                    check_visit(conn, ev.model_dump())
    return prepared


def check_visit(conn: sqlite3.Connection, event: dict[str, Any]) -> None:
    """Bind related records even when an action reaches the Hub before the page."""
    ctx = event["context"]
    parent = f"mv3:{ctx['visit_id']}"
    # '#' precedes '$'. The provenance index bounds this to a single visit,
    # including its child records, without prefix matches on longer visit IDs.
    sibling = conn.execute(
        """SELECT json_extract(event_json,'$.context.page_ref'), json_extract(event_json,'$.content.url')
           FROM raw_events WHERE source='browser' AND connector='browser-mv3'
           AND source_id>=? AND source_id<? AND deleted=0 LIMIT 1""",
        (parent, parent + "$"),
    ).fetchone()
    if sibling and (sibling[0] != ctx["page_ref"] or (
        sibling[1] and sibling[1].partition("?")[0] != event["content"]["url"].partition("?")[0]
    )):
        _reject("Visit already belongs to a different page", 409)


def is_older_delivery(old: dict[str, Any], event: dict[str, Any]) -> bool:
    previous, current = old["context"], event["context"]
    if (old["kind"] != event["kind"] or old["content"].get("url_norm") != event["content"]["url_norm"]
            or any(previous.get(key) != current.get(key) for key in ("visit_id", "page_ref", "action"))
            or any(previous[key] != current[key] for key in ("profile_ref", "tab_ref", "document_ref")
                   if key in previous and key in current)):
        _reject("Browser capture identity conflict", 409)
    if event["kind"] in ("feed_view", "reading_progress", "object_view"):
        if (old["t_start"] != event["t_start"]
                or any(previous.get(k) != current.get(k) for k in ("item_ref", "item_url", "item_type", "object_source"))):
            _reject("Observation identity conflict", 409)
        if current["capture_seq"] > previous["capture_seq"] and (
            event["t_end"] < old["t_end"] or current["dwell_ms"] < previous["dwell_ms"]
            or current.get("focus_count", 0) < previous.get("focus_count", 0)
        ):
            _reject("Regressing browser observation", 409)
        return current["capture_seq"] <= previous["capture_seq"]
    if event["kind"] == "content_note" and (
        old["t_start"] != event["t_start"]
        or any(previous.get(k) != current.get(k) for k in ("note_target", "item_ref", "item_url", "content_source"))
        or any(old["content"].get(k) != event["content"].get(k) for k in ("title", "text", "author"))
    ):
        _reject("Immutable browser note conflict", 409)
    if event["kind"] in ("feed_reaction", "object_action", "media_progress") and (
        old["t_start"] != event["t_start"] or old["t_end"] != event["t_end"]
        or any(previous.get(k) != current.get(k) for k in (
            "item_type", "object_source", "reaction_evidence", "played_ms", "playback_ms", "duration_ms",
        ))
    ):
        _reject("Immutable browser observation conflict", 409)
    if event["kind"] in ("feed_reaction", "link_follow", "object_action", "media_progress") and any(
        previous.get(k) != current.get(k) for k in (
            "item_ref", "item_url", "view_seq", "reaction", "from_visit", "from_page", "from_item",
            "navigation_source", "target_match", "clicked_at_ms",
        )
    ):
        _reject("Immutable browser observation conflict", 409)
    # Pins, excerpts, navigations and interactions are immutable observations.
    return event["kind"] != "page_read" or current["capture_seq"] <= previous["capture_seq"]


def restrict_bookmark_observation(conn: sqlite3.Connection, event: dict[str, Any], now: int) -> None:
    """A URL-free change receipt cannot outlive a restriction on its source."""
    ctx = event["context"]
    bookmark = ctx.get("bookmark_ref")
    profile = ctx.get("profile_ref")
    if isinstance(bookmark, str) and bookmark and isinstance(profile, str) and profile:
        parent = conn.execute(
            """SELECT valid_until FROM raw_events WHERE source='browser' AND kind='bookmark'
            AND connector=? AND source_id=? AND device_id=? AND deleted=0
            AND (valid_until IS NULL OR valid_until>?) AND privacy_tier='shareable'
            AND json_extract(event_json, '$.context.profile_ref')=?
            AND json_extract(event_json, '$.context.page_ref')=?""",
            (event["provenance"]["connector"], bookmark, event.get("device_id"), now, profile, ctx.get("page_ref")),
        ).fetchone()
        if parent:
            if parent[0] is not None:
                current = event.get("valid_until") or ctx.get("valid_until")
                event["valid_until"] = min(current, parent[0]) if isinstance(current, int) and current > 0 else parent[0]
            return
    event["privacy"].update(tier="local_only", locked=True)


def inherit_daily_search_policy(
    conn: sqlite3.Connection, event: dict[str, Any], *, reuse_source_id: bool = True,
) -> None:
    """Respect tombstones and audience choices on legacy per-day search rows."""
    from .models import strictest_tier
    from .replay_guards import deleted

    prov = event["provenance"]
    ctx = event["context"]
    match = re.fullmatch(r"([0-9a-f]{24}):v(-?[0-9]+)", prov["source_id"])
    if not match or ctx.get("capture_method") != "history" or str(ctx.get("visit_id")) != match[2]:
        return
    legacy_id = match[1]
    prior = conn.execute(
        """SELECT t_start,deleted,privacy_tier,event_json FROM raw_events
           WHERE source='browser' AND connector=? AND source_id=? AND kind='search_query'""",
        (prov["connector"], legacy_id),
    ).fetchone()
    legacy = {**event, "provenance": {**prov, "source_id": legacy_id}}
    if (prior and prior["deleted"]) or deleted(conn, legacy):
        _reject("Source record was deleted", 410)
    if prior is None:
        return
    privacy = event["privacy"]
    tier = strictest_tier([privacy["tier"], prior["privacy_tier"]])
    if tier != "shareable":
        privacy.update(tier=tier, locked=True)
    if not reuse_source_id:
        # Already archived visits have their own immutable identities and citations.
        return
    # Reuse the old identity for the original observation. Match timestamp
    # only on legacy records which predate visit IDs.
    old = json.loads(prior["event_json"]).get("context") or {}
    if old.get("visit_id") in (None, ctx["visit_id"]) and prior["t_start"] == event["t_start"]:
        prov["source_id"] = legacy_id
