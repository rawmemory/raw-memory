"""Owner-only, bounded observations from connector delivery actions.

A matching summary is a connector's claim about one run. It cannot establish
source coverage, recover lost events or authorize access to an event.
"""

from __future__ import annotations

import json
from typing import Any

MAX_AGE_MS = 48 * 60 * 60 * 1000
TOTALS = ("submitted", "created", "updated", "existing", "deleted_skipped")
_STAGES = ("discovered", "read", "parsed")
_INCOMPLETE = ("pending", "failed", "unavailable", "truncated")
_COUNTS = frozenset((*TOTALS, *_STAGES, *_INCOMPLETE, "filtered", "excluded"))
_LIMITS = frozenset({
    "source_cap", "cloud_placeholder", "pagination", "unreadable",
    "time_budget", "partial", "content_truncated",
})
_PRIVATE = frozenset({
    "capture_receipt", "capture_invalid", "capture_revision", "gap_since_ms",
    "submitted", "deleted_skipped", "delivery_verification",
})


def without_capture(run: dict | None) -> dict | None:
    """Keep private metadata out of the general health and last action surfaces."""
    return {k: v for k, v in run.items() if k not in _PRIVATE} if run else run


def count(value: Any) -> bool:
    return type(value) is int and 0 <= value < 2**53


def _receipt_valid(receipt: Any, ingest: Any) -> bool:
    if not isinstance(receipt, dict) or not isinstance(ingest, dict):
        return False
    if receipt.get("schema") != "capture-receipt-v1" or receipt.get("scope") not in (
        "incremental", "snapshot", "sample",
    ):
        return False
    if receipt.keys() - _COUNTS - {"schema", "scope", "limits"}:
        return False
    if any(not count(receipt[k]) for k in receipt.keys() & _COUNTS):
        return False
    if any(not count(ingest.get(k)) or receipt.get(k) != ingest[k] for k in TOTALS):
        return False
    if sum(receipt[k] for k in TOTALS[1:]) != receipt["submitted"]:
        return False
    stages = [receipt[k] for k in _STAGES if k in receipt]
    if stages != sorted(stages, reverse=True):
        return False
    limits = receipt.get("limits", [])
    return (
        isinstance(limits, list) and len(limits) <= len(_LIMITS)
        and all(isinstance(item, str) and item in _LIMITS for item in limits)
        and len(set(limits)) == len(limits)
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate summary field")
    return obj


def parse_receipt(stdout: str, *, plugin_id: str, source: str) -> dict | None:
    """Require a single unambiguous summary, even when legacy logging is permissive."""
    if len(stdout) > 65536:
        return None
    try:
        report = json.loads(stdout, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        return None
    if not isinstance(report, dict) or (
        report.get("plugin_id", plugin_id) != plugin_id
        or report.get("source_namespace", source) != source
        or report.get("mode", "live") != "live"
        or report.get("status") not in ("ok", "success", "degraded")
        or report.get("error") or report.get("errors") or report.get("ok", True) is not True
    ):
        return None
    receipt, ingest = report.get("capture_receipt"), report.get("ingest")
    if not _receipt_valid(receipt, ingest):
        return None
    if (
        (report["status"] == "degraded" and "partial" not in receipt.get("limits", []))
        or ingest.get("ok", True) is not True
        or ingest.get("status", "ok") not in ("ok", "success")
        or ingest.get("error") or ingest.get("errors")
        or any(ingest.get(k) for k in ("failed", "rejected", "dropped", "spooled"))
        or any(k in report and (not count(report[k]) or report[k] != receipt[k]) for k in TOTALS)
        or ("accepted" in ingest and (
            not count(ingest["accepted"]) or ingest["accepted"] != receipt["submitted"]
        ))
    ):
        return None
    return receipt


def _signals(receipt: dict) -> set[str]:
    signals = set(receipt.get("limits", []))
    signals.update(k for k in _INCOMPLETE if receipt.get(k))
    if receipt["scope"] == "sample":
        signals.add("sample")
    return signals


def project(run: dict, *, revision: str, installed: int, now: int) -> dict:
    """Validate on every read, including state written by prior host versions."""
    at = run.get("at_ms")
    if not count(at) or not 0 < at <= now:
        return {"status": "invalid"}
    if at < installed or ("capture_revision" in run and run["capture_revision"] != revision):
        return {"status": "stale"}
    if "last_interrupted_at_ms" in run:
        at = run["last_interrupted_at_ms"]
        if not count(at) or not run["at_ms"] <= at <= now:
            return {"status": "invalid"}
        return {"status": "interrupted" if now - at <= MAX_AGE_MS else "stale", "at_ms": at}
    result: dict[str, Any] = {"at_ms": at}
    if now - at > MAX_AGE_MS:
        return {**result, "status": "stale"}
    verification = run.get("delivery_verification")
    if verification == "mismatch":
        return {**result, "status": "invalid", "delivery_verification": "mismatch"}
    if run.get("capture_invalid"):
        return {**result, "status": "invalid"}
    if "capture_receipt" not in run:
        if (run.get("status") == "degraded" and count(run.get("returncode"))
                and run["returncode"] == 0 and not run.get("timed_out")):
            result.update(status="legacy", limited=True)
        else:
            result["status"] = "failed" if run.get("ok") is False else "legacy"
    else:
        receipt = run["capture_receipt"]
        status = run.get("status")
        if (
            run.get("capture_revision") != revision
            or verification not in ("matched", "unobserved")
            or (verification == "matched" and not run.get("submitted"))
            or not _receipt_valid(receipt, run)
            or not count(run.get("returncode")) or run["returncode"] != 0
            or status not in ("ok", "success", "degraded")
            or run.get("ok") is not (status != "degraded")
            or (status == "degraded" and "partial" not in receipt.get("limits", []))
            or run.get("timed_out") or run.get("interrupted")
        ):
            return {**result, "status": "invalid"}
        result["status"] = "limited" if _signals(receipt) else "reported"
        result["capture_receipt"] = receipt
        result["delivery_verification"] = verification
    gap = run.get("gap_since_ms")
    if (result["status"] in ("failed", "limited") and run.get("capture_revision") == revision
            and count(gap) and max(installed, 1, now - MAX_AGE_MS) <= gap <= at):
        result["gap_since_ms"] = gap
    return result


def with_gap(run: dict, previous: dict, *, revision: str, installed: int) -> dict:
    """Continue only a recent, comparable run of the same observed limitation."""
    at = run["at_ms"]
    current = project(run, revision=revision, installed=installed, now=at)
    if current["status"] not in ("limited", "failed"):
        return run
    earlier = project(previous, revision=revision, installed=installed, now=at)
    since = at
    if (earlier["status"] == current["status"] and "gap_since_ms" in earlier
            and run["action"] == previous.get("action")):
        if current["status"] == "failed":
            if run.get("status") == previous.get("status"):
                since = earlier["gap_since_ms"]
        else:
            old, new = earlier["capture_receipt"], current["capture_receipt"]
            if old["scope"] == new["scope"] and _signals(old) == _signals(new):
                since = earlier["gap_since_ms"]
    return {**run, "gap_since_ms": since}
