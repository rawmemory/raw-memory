"""Do not upgrade an observed choice into an owner's decision between model stages."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .curation_safety import citations
from .models import DecisionAuthority


def authority(item: dict[str, Any]) -> DecisionAuthority:
    # Older prompts omit authority. Explicit null, malformed or unfamiliar
    # labels must never fall through to the model's user_confirmed default.
    value = item.get("authority", "user_confirmed")
    if value == "user_confirmed":
        return "user_confirmed"
    if value == "assistant_suggested":
        return "assistant_suggested"
    return "observed"


def least_authority(labels: Iterable[DecisionAuthority]) -> DecisionAuthority:
    result: DecisionAuthority = "user_confirmed"
    for label in labels:
        if label == "assistant_suggested":
            return label
        if label == "observed":
            result = label
    return result


def review_sources(payloads: Iterable[dict[str, Any]], allowed: set[str]) -> dict[str, DecisionAuthority]:
    """Carry the least permissive authority for each source through consolidation."""
    result: dict[str, DecisionAuthority] = {}
    for payload in payloads:
        for group in ("candidate_decisions", "decisions", "superseded_decisions", "_epoch_decisions"):
            items = payload.get(group)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or (label := authority(item)) == "user_confirmed":
                    continue
                for ref in citations(item, allowed):
                    result[ref] = least_authority((result.get(ref, label), label))
    return result
