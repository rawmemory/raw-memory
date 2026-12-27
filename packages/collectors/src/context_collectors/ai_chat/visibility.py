"""Explicit visibility metadata only. Never infer privacy from message text or a title."""

from __future__ import annotations

from typing import Any

_PRIVATE_FLAGS = (
    "private", "is_private", "is_private_chat", "isPrivate", "isPrivateChat",
    "temporary", "temporary_chat", "is_temporary", "is_temporary_chat", "isTemporary", "isTemporaryChat",
    "incognito", "is_incognito", "isIncognito",
)
_HIDDEN_FLAGS = ("hidden", "is_hidden", "isHidden", "is_visually_hidden_from_conversation")
_PRIVATE = ("private", "incognito", "temporary", "excluded", "local_only")
_INTERNAL = ("hidden", "internal", "analysis", "reasoning")
_VISIBILITY_KEYS = frozenset((*_HIDDEN_FLAGS, *_PRIVATE_FLAGS, "privacy", "visibility", "channel", "phase"))


def _private(item: dict) -> bool:
    privacy = item.get("privacy")
    if isinstance(privacy, dict):
        if privacy.get("locked") or privacy.get("private"):
            return True
        privacy = privacy.get("tier")
    return (
        privacy in _PRIVATE
        or item.get("visibility") in _PRIVATE
        or any(item.get(key) for key in _PRIVATE_FLAGS)
    )


def private_record(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    metadata = item.get("metadata")
    return _private(item) or (isinstance(metadata, dict) and _private(metadata))


def hidden_message(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    for group in (item, item.get("metadata")):
        if isinstance(group, dict) and not _VISIBILITY_KEYS.isdisjoint(group) and (
            _private(group)
            or group.get("visibility") in _INTERNAL
            or group.get("channel") in _INTERNAL
            or group.get("phase") in _INTERNAL
            or any(group.get(key) for key in _HIDDEN_FLAGS)
        ):
            return True
    return False


def visible_sql(column: str) -> str:
    """Apply the same flags inside SQLite before projecting any transcript text."""
    if column not in ("m.data", "p.data"):
        raise ValueError("unknown transcript column")

    def values(*keys: str) -> str:
        paths = ", ".join(f"'{root}{key}'" for root in ("$.", "$.metadata.") for key in keys)
        return f"json_each(json_extract({column},{paths}))"

    flags = values(*_PRIVATE_FLAGS, *_HIDDEN_FLAGS, "privacy.locked", "privacy.private")
    labels = values("privacy", "privacy.tier", "visibility", "channel", "phase")
    blocked = ", ".join(f"'{v}'" for v in (*_PRIVATE, *_INTERNAL))
    return (
        f"NOT EXISTS (SELECT 1 FROM {flags} WHERE value IS NOT NULL AND value NOT IN (0, ''))"
        f" AND NOT EXISTS (SELECT 1 FROM {labels} WHERE value IN ({blocked}))"
    )
