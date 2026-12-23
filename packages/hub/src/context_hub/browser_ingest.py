"""Validation shared by the browser collector, Workbench and standalone Hub."""

from __future__ import annotations

import json
import math
import re
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

from .atomic_io import backup_corrupt_file, read_json_dict_safe
from .models import RawEventIn
from .privacy import sanitize_raw_event_urls

if TYPE_CHECKING:
    from .store import HubStore


EXTENSION_ORIGINS = ("chrome-extension://", "moz-extension://")
_TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_SUFFIX = {"page_read": "", "page_pin": r"#pin-[\w-]+", "excerpt": r"#(?:ex|clip)-[\w-]+", "page_activity": r"#act-[\w-]+"}
_ACTIONS = frozenset({"link_click", "button_click", "control_click", "scroll", "submit", "foreground"})


def load_domain_policy(path: Path | None) -> dict[str, Any]:
    """Missing means default policy. Damaged or unreadable never means unblocked."""
    if path is None:
        return {}
    error = {"config_error": True}
    try:
        path = path.expanduser()
        path.lstat()
        if not path.is_file():
            return error
    except FileNotFoundError:
        return {}
    except OSError:
        return error
    raw, corrupt = read_json_dict_safe(path)
    if corrupt or raw is None:
        return error
    try:
        for key in ("blocked_domains", "local_only_domains", "disabled_browsers"):
            values = raw.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError
            if key != "disabled_browsers":
                for rule in values:
                    _rule_domain(rule)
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
        backup_corrupt_file(path)
        return error
    return raw


def _rule_domain(rule: str) -> str:
    value = rule.strip().casefold().removeprefix("*.").strip(".")
    if not value or re.search(r"[\s\\%/?#@*]", value):
        raise ValueError("Invalid browser domain rule")
    parts = urlsplit("//" + value)
    if not parts.hostname or parts.port == 0:
        raise ValueError("Invalid browser domain rule")
    return parts.hostname.rstrip(".").encode("idna").decode("ascii")


def host_matches_rule(host: str, rule: str) -> bool:
    try:
        host = host.strip().casefold().rstrip(".").encode("idna").decode("ascii")
        domain = _rule_domain(rule)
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


def _activity(ev: RawEventIn) -> RawEventIn:
    ctx = ev.context
    action = ctx.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        _reject("Unknown browser action")
    expected_source = {"foreground": "focus_gate", "scroll": "viewport"}.get(action, "trusted_event")
    if ctx.get("action_source", expected_source) != expected_source:
        _reject("Inconsistent browser action source")
    allowed = {
        "capture_method", "engine", "browser", "browser_source", "profile_ref", "tab_ref", "window_ref",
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
        "privacy": ev.privacy.model_copy(update={"tier": "local_only", "locked": True}),
    })


def validate_capture(ev: RawEventIn) -> RawEventIn:
    """Validate the versioned transport. Accept previous extension spools as legacy."""
    ctx = ev.context
    prov = ev.provenance
    if not _is_capture(ev):
        if ev.source == "browser" and (ev.kind == "page_activity" or ctx.get("capture_method") == "mv3"):
            _reject("Invalid browser capture source")
        return ev
    excerpts = ev.content.get("excerpts", [])
    if not isinstance(excerpts, list) or not all(isinstance(item, dict) for item in excerpts):
        _reject("Invalid browser excerpts")
    if not (prov.source_id.startswith("mv3:") or ev.kind == "page_activity"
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
    _http_host(url)
    if ev.content.get("url_norm") != url or (prov.locator and prov.locator != url):
        _reject("Inconsistent browser page URL")
    for key in ("profile_ref", "tab_ref", "window_ref", "document_ref"):
        if key in ctx and (not isinstance(ctx[key], str) or not _TOKEN.fullmatch(ctx[key])):
            _reject("Invalid browser reference")
    for key in ("word_count", "dwell_ms", "original_chars", "content_observed_at_ms"):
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
            for value in (raw.content.get("source_url"), raw.context.get("markdown_source_url"),
                          raw.context.get("source_url"), raw.provenance.locator):
                if value:
                    hosts.add(_http_host(value))
            if ev.content["url_norm"] != ev.content["url"]:
                _reject("Inconsistent browser page URL")
            if any(host_matches_rule(host, rule) for host in hosts for rule in policy.get("blocked_domains", [])):
                _reject("Browser capture is blocked by domain policy", 403)
            if any(host_matches_rule(host, rule) for host in hosts for rule in policy.get("local_only_domains", [])):
                tags = list(dict.fromkeys([*ev.privacy.pii_tags, "user_local_only_domain"]))
                privacy = ev.privacy.model_copy(update={"tier": "local_only", "locked": True, "pii_tags": tags})
                ev = ev.model_copy(update={"privacy": privacy})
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
    # Only a page snapshot evolves. Pins, excerpts and actions are individual observations.
    return event["kind"] != "page_read" or current["capture_seq"] <= previous["capture_seq"]
