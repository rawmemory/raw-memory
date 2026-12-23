"""Describe what one browser record establishes, after the caller checks visibility.

Never infer text provenance from length, human intent from telemetry, or a shared
visit from two matching URLs. Only opaque identifiers and a closed vocabulary
are added to the context stream. The local owner can open the source separately.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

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


def _choice(value: Any, values: set[str]) -> str:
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
    elif history:
        if kind in ("bookmark", "search_query"):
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
    return {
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
