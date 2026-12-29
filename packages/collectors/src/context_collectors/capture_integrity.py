"""Local owner audit of one explicitly named source and connector.

Event time, the most recent action and the upstream snapshot are three
different clocks. Never make a denominator from the index or a sync summary.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from context_hub.agent_pause import paused
from context_hub.cloud_files import safe_directory
from context_hub.evidence_visibility import ordinary_source

from . import capture_audit as audit
from . import capture_chain, capture_manifest
from .capture_coverage import _check_selection


def _delivery(root: Path, source: str, connector: str) -> dict:
    from context_eval.plugin_manager import ACTIVE_CORE_NAMESPACES, PLUGIN_ID_RE, PluginManager

    _check_selection(root, source)
    if paused(root):
        raise audit._Blocked
    if source in ACTIVE_CORE_NAMESPACES:
        return {"status": "native"}
    if not PLUGIN_ID_RE.fullmatch(connector):
        raise audit._Blocked
    view = PluginManager(root).read_capture_receipt(connector, source=source)
    if view["status"] in ("paused", "disabled", "unknown"):
        raise audit._Blocked
    return view


def _classify(reference: dict, storage: dict, delivery: dict) -> dict:
    """Classify support independently of success. A complete list can expose losses."""
    basis = "inventory"
    if "capture_receipt" in delivery:
        basis = "process"
    if reference["status"] != "not_supplied":
        basis = "external_list" if (
            reference["declared_complete"] and reference["listed"] == reference["declared_total"]
            and reference["expected"] > 0 and not reference["counts"]["duplicate_reference"]
        ) else "partial_list"
    issues = []
    if reference["status"] == "not_supplied":
        issues.append("no_external_reference")
    elif reference["status"] != "observed_match":
        issues.append("reference_review")
    if storage["status"] != "observed_match":
        issues.append("storage_review")
    if delivery["status"] != "native":
        if delivery["status"] != "reported":
            issues.append("latest_run_review")
        if delivery.get("delivery_verification") != "matched":
            issues.append("delivery_unverified")
    return {
        "status": "review" if issues else "observed_match",
        "basis": basis,
        "issues": issues,
        "source_comparison": reference,
        "storage": storage,
        "latest_action": delivery,
        # Retrieval requires a separately authorized probe. No audit reads on behalf of an Agent.
        "agent_retrieval": "not_probed",
    }


def report(root: Path, *, source: str, connector: str, since_ms: int, through_ms: int,
           reference: Path | None = None) -> dict:
    """Never run the connector or derive an input path from untrusted reference content."""
    now = time.time_ns() // 1_000_000
    if (not isinstance(source, str) or len(source) > 100
            or not re.fullmatch(r"[a-z][a-z0-9_-]*(?:\.[a-z][a-z0-9_-]*)*", source)
            or not ordinary_source(source) or not isinstance(connector, str)
            or not 1 <= len(connector) <= 256 or connector.strip() != connector
            or type(since_ms) is not int or type(through_ms) is not int
            or not 0 < since_ms <= through_ms <= now or through_ms - since_ms > 90 * audit.DAY):
        return {"status": "invalid_request"}
    try:
        if not safe_directory(root) or not audit._available_database(root / "hub.sqlite3"):
            return {"status": "archive_unavailable"}
        delivery = _delivery(root, source, connector)
        if reference is not None:
            try:
                doc, stamp = capture_manifest._load(reference, now)
            except (OSError, ValueError, RecursionError):
                return {"status": "invalid_reference"}
            if (doc["source"], doc["connector"], doc["since_ms"], doc["through_ms"]) != (
                source, connector, since_ms, through_ms
            ):
                return {"status": "reference_scope_mismatch"}

        with audit._read_index(root) as db:
            generation = db.execute("PRAGMA data_version").fetchone()[0]
            storage = capture_chain.report(root, source=source, connector=connector,
                                           since_ms=since_ms, through_ms=through_ms)
            if storage["status"] not in {"observed_match", "review"}:
                return {"status": storage["status"]}
            comparison = {"status": "not_supplied"}
            if reference is not None:
                _check_selection(root, source)
                db.execute("BEGIN")
                comparison = capture_manifest._compare(
                    db, root, doc, time.time_ns() // 1_000_000, include_missing_time=True,
                )
                db.rollback()
                if comparison["status"] not in {"observed_match", "review"}:
                    return {"status": comparison["status"]}
                if not safe_directory(reference.parent) or stamp != capture_manifest._fingerprint(reference):
                    return {"status": "reference_changed"}
            if delivery != _delivery(root, source, connector):
                return {"status": "scope_changed"}
            if generation != db.execute("PRAGMA data_version").fetchone()[0]:
                return {"status": "archive_changed"}
        return _classify(comparison, storage, delivery)
    except audit._Blocked:
        return {"status": "disabled_or_paused"}
    except Exception:
        return {"status": "comparison_failed"}


def run(args, root: Path) -> int:
    if args.hub_url or args.workbench_url or args.token:
        result = {"status": "local_only"}
    else:
        result = report(root, source=args.source, connector=args.connector, since_ms=args.since_ms,
                        through_ms=args.through_ms, reference=args.reference)
    print(json.dumps(result, sort_keys=True))
    return {"observed_match": 0, "review": 1}.get(result["status"], 2)
