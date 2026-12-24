"""Owner-facing projection of the collector's offline source comparisons."""

from __future__ import annotations

from typing import Literal

from context_hub.store import HubStore
from context_hub.todo_model import Record


class CompareSource(Record):
    collector: Literal["browser", "ai_chat", "voice", "clipboard"]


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
    "ai_chat": ("owner_unmatched", "subagent_unmatched"),
    "voice": ("no_transcript", "legacy", "legacy_without_text", "missing_asset_signature"),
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


def compare(hub: HubStore, source: str) -> dict:
    """Only named counts cross the boundary. Never forward an exception or a file label."""
    from context_collectors.capture_audit import compare_capture

    try:
        result = compare_capture(hub.data_dir, source, days=_WINDOWS[source], settle_minutes=10)
        status = result["status"]
        if status in ("disabled_or_paused", "archive_unavailable", "comparison_failed"):
            return {"status": status}
        if (
            status not in ("compared", "partial", "no_comparable_source")
            or result["collector"] != source
        ):
            raise ValueError
        stats = _numbers(result["sources"], _FLAGS + _FIELDS[source])
        if status == "no_comparable_source":
            return {"status": status, "sources": stats}
        if not stats.get("compared"):
            raise ValueError
        counts = _counts(result["counts"])
        projection = {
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
        return projection
    except Exception:
        return {"status": "comparison_failed"}
