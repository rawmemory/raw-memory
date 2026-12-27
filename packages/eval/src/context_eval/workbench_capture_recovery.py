"""Owner-only, read-only interpretation of capture settings and short-lived sensor signals."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from context_collectors.registry import get_channel_spec_by_source, load_builtin_modules_config
from context_hub.dream_runner import is_capture_privacy_paused

from .workbench_ai_capture import extension_approval_status

# A stale or inconsistent heartbeat does not describe present permissions. A successful
# observer registration does not prove a notification has been delivered.
_HEARTBEAT_TTL = 120_000
_NOTIF_STATES = frozenset(
    {
        "starting",
        "disabled",
        "paused",
        "no_scope",
        "accessibility_denied",
        "center_unavailable",
        "registration_failed",
        "attached",
    }
)


def _notification_status(plugin: dict, end: int) -> dict[str, Any] | None:
    doc = plugin.get("sensor_status")
    if not isinstance(doc, dict) or not ("notif_attached" in doc or "notif_state" in doc):
        return None
    if plugin.get("enabled") is not True:
        return {"state": "disabled"}
    heartbeat = doc.get("heartbeat_at_ms")
    daemon = plugin.get("daemon_status") or {}
    starts = [
        value
        for value in (
            daemon.get("started_at_ms"),
            plugin.get("installed_at_ms"),
            doc.get("started_at_ms"),
        )
        if type(value) is int and value > 0
    ]
    started = max(starts, default=0)
    if (
        type(heartbeat) is not int
        or not 0 <= end - heartbeat < _HEARTBEAT_TTL
        or heartbeat < started
        or daemon.get("running") is False
    ):
        return {"state": "stale"}
    state = doc.get("notif_state")
    trust = doc.get("accessibility_trusted")
    if doc.get("paused") is True:
        state = "paused"
    elif trust is False and state not in ("disabled", "paused", "no_scope", "starting"):
        state = "accessibility_denied"
    elif not isinstance(state, str) or state not in _NOTIF_STATES:
        if "notif_state" not in doc and doc.get("notif_attached") is False:
            state = "detached"
        else:
            # Older helpers reported attachment even when every AX registration failed.
            state = "unverified"
    elif state == "attached":
        count = doc.get("notif_subscription_count")
        if (
            trust is not True
            or doc.get("notif_attached") is not True
            or type(count) is not int
            or not 1 <= count <= 3
        ):
            state = "unverified"
    result = {"state": state, "heartbeat_ms": heartbeat}
    since = doc.get("notif_unavailable_since_ms")
    if state in {"accessibility_denied", "center_unavailable", "registration_failed"} and (
        type(since) is int and 0 < since <= heartbeat and since >= started
    ):
        result["since_ms"] = since
    return result


def capture_conditions(root: Path, plugins: list[dict], end: int) -> dict:
    config, corrupt = load_builtin_modules_config(root, read_only=True)
    paused = is_capture_privacy_paused(root, read_only=True)

    def module(key: str) -> str:
        if corrupt:
            return "unavailable"
        spec = get_channel_spec_by_source(key)
        if spec is None:
            return "unavailable"
        active = config["modules"].get(key, {}).get("enabled", spec.default_enabled)
        if not active:
            return "disabled"
        return "paused" if paused else "enabled"

    receiver = module("ai_chat")
    if receiver == "enabled":
        receiver = extension_approval_status(root)
    notifications = []
    for plugin in plugins:
        status = _notification_status(plugin, end)
        if status:
            if paused and status["state"] not in ("disabled", "no_scope"):
                status = {"state": "paused"}
            notifications.append({"source": plugin["source_namespace"], **status})
    return {
        "window": module("window"),
        "browser": module("browser"),
        "notifications": notifications,
        "web": receiver,
    }
