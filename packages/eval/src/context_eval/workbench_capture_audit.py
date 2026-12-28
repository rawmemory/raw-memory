"""Owner-facing projection of the collector's offline source comparisons."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import model_validator

from context_collectors.capture_conversations import (
    INDEX_ONLY_BUCKETS,
    ChatProvider,
    verify_index_only_counts,
)
from context_hub.store import HubStore
from context_hub.todo_model import Record


class CompareSource(Record):
    collector: Literal["browser", "ai_chat", "voice", "clipboard"]
    provider: ChatProvider | None = None

    @model_validator(mode="after")
    def single_conversation_provider(self) -> Self:
        if "provider" in self.model_fields_set and (self.provider is None or self.collector != "ai_chat"):
            raise ValueError("A provider is only valid for a local conversation check")
        return self


_WINDOWS = {"browser": 7, "ai_chat": 30, "voice": 90, "clipboard": 90}
_BUCKETS = ("eligible", "matched", "time_only", "unmatched", "deleted")
_FLAGS = (
    "compared",
    "untracked",
    "pending_or_changed",
    "changed_during_read",
    "incomplete_read",
    "read_errors",
    "truncated",
    "malformed_lines",
    "invalid_times",
    "backlog",
    "duplicate",
)
_FIELDS = {
    "browser": ("profiles", "distinct_visits", "any_matched_visits", "fully_matched_visits"),
    "ai_chat": (
        "owner_unmatched", "subagent_unmatched", "pending_bodies", "identity_conflicts",
        "fully_matched", "role_matched", "body_matched", "time_matched",
        "order_compared", "order_matched", "reused_steps",
        "indexed_only_turns", *INDEX_ONLY_BUCKETS, "indexed_only_enrolled_session",
    ),
    "voice": (
        "missing_inbox", "no_transcript", "legacy", "legacy_without_text", "missing_asset_signature",
        "identity_conflicts",
    ),
    "clipboard": ("manifest_age_minutes", "chunks", "filtered"),
}


def capture_windows(hub: HubStore, enabled: bool) -> dict[str, int]:
    """Never discover this computer's sources while inspecting a sample or another archive."""
    if not enabled or hub.in_memory:
        return {}
    from context_hub.mcp_server import default_data_dir

    root = hub.data_dir
    try:
        if root == default_data_dir() and root == root.resolve(strict=True):
            return dict(_WINDOWS)
    except (OSError, RuntimeError):
        pass
    return {}


def _numbers(raw: dict, keys: tuple[str, ...]) -> dict[str, int]:
    values = {key: raw[key] for key in keys if key in raw}
    if any(type(n) is not int or not 0 <= n < 2**53 for n in values.values()):
        raise ValueError
    return values


def _counts(raw: dict) -> dict[str, int]:
    values = _numbers(raw, _BUCKETS)
    if values["eligible"] != sum(values[k] for k in _BUCKETS[1:]):
        raise ValueError
    return values


def _verify_fidelity(stats: dict, matched: int) -> None:
    exact = stats["fully_matched"]
    parts = [stats[k] for k in ("role_matched", "body_matched", "time_matched")]
    if not sum(parts) - 2 * matched <= exact <= min(parts) <= max(parts) <= matched:
        raise ValueError
    if not stats["order_matched"] <= stats["order_compared"] <= matched:
        raise ValueError


def _voice_history(raw: dict) -> dict[str, int]:
    buckets = (
        "invalid", "duplicate", "conflicts", "unknown", "superseded", "silence", "no_transcript", "eligible",
    )
    outcomes = ("matched", "unmatched", "deleted")
    stats = _numbers(raw, buckets + outcomes + ("checked", "truncated"))
    if (
        stats["truncated"] > 1
        or stats["checked"] != sum(stats[k] for k in buckets)
        or stats["eligible"] != sum(stats[k] for k in outcomes)
    ):
        raise ValueError
    return stats


def compare(hub: HubStore, source: str, provider: ChatProvider | None = None) -> dict:
    """Only named counts cross the boundary. Never forward an exception or a file label."""
    from context_collectors.capture_audit import compare_capture
    from context_collectors.capture_browser_gaps import GAP_HINTS

    try:
        options = {"provider": provider} if provider is not None else {}
        result = compare_capture(hub.data_dir, source, days=_WINDOWS[source], settle_minutes=10, **options)
        status = result["status"]
        if status in ("disabled_or_paused", "archive_unavailable", "comparison_failed"):
            return {"status": status}
        if (
            status not in ("compared", "partial", "no_comparable_source")
            or result["collector"] != source
        ):
            raise ValueError
        verify = source == "ai_chat" and (provider is not None or "provider" in result)
        if verify and result.get("provider") != (provider or "codex"):
            raise ValueError
        stats = _numbers(result["sources"], _FLAGS + _FIELDS[source])
        if source == "ai_chat":
            verify_index_only_counts(stats)
            if status == "compared" and stats.get("indexed_only_turns"):
                status = "partial"
        extra = {}
        if source == "voice" and "cloud_receipts" in result:
            extra["cloud_receipts"] = _voice_history(result["cloud_receipts"])
        if status == "no_comparable_source":
            return {"status": status, "sources": stats, **extra}
        if not stats.get("compared"):
            raise ValueError
        counts = _counts(result["counts"])
        if verify:
            _verify_fidelity(stats, counts["matched"])
        projection = {
            **extra,
            "status": status,
            "counts": counts,
            "sources": stats,
            "through_ms": _numbers(result, ("through_ms",))["through_ms"],
        }
        if source == "browser":
            kinds = {k: _counts(result["by_kind"][k]) for k in ("page_visit", "search_query")}
            if any(sum(group[k] for group in kinds.values()) != counts[k] for k in _BUCKETS):
                raise ValueError
            projection["by_kind"] = kinds
            if "gap_hints" in result:
                hints = {}
                for kind, keys in GAP_HINTS.items():
                    raw = result["gap_hints"][kind]
                    if not isinstance(raw, dict):
                        raise ValueError
                    part = _numbers(raw, keys)
                    outstanding = kinds[kind]["unmatched"] + kinds[kind]["time_only"]
                    if len(part) != len(keys) or sum(part.values()) != outstanding:
                        raise ValueError
                    hints[kind] = part
                projection["gap_hints"] = hints
            if "by_search_source" in result:
                origins = {
                    key: _counts(result["by_search_source"][key])
                    for key in ("url", "keyword_search_terms", "content_annotations")
                }
                if any(sum(part[k] for part in origins.values()) != kinds["search_query"][k] for k in _BUCKETS):
                    raise ValueError
                projection["by_search_source"] = origins
        return projection
    except Exception:
        return {"status": "comparison_failed"}
