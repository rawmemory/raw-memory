"""Platform-neutral work delivery lifecycle normalization and project aggregation.

Distinguishes real delivery stages from chat claims ("code is written"):
  requested -> ticketed -> in_progress -> tested -> merged
            -> deployed_preview -> deployed -> submitted_review -> released
plus failure/terminal qualifiers (`blocked`, `completed`, `closed`, `canceled`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_RECENT_SHIPMENT_WINDOW_MS = 30 * 86_400_000

WORK_LIFECYCLE_ORDER: dict[str, int] = {
    "requested": 10,
    "ticketed": 20,
    "in_progress": 30,
    "blocked": 35,
    "tested": 40,
    "merged": 50,
    "deployed_preview": 55,
    "deployed": 60,
    "submitted_review": 70,
    "completed": 75,
    "released": 80,
    "closed": 90,
    "canceled": 95,
}

PROGRESSION_ORDER: dict[str, int] = {
    "requested": 10,
    "ticketed": 20,
    "in_progress": 30,
    "tested": 40,
    "merged": 50,
    "deployed_preview": 55,
    "deployed": 60,
    "submitted_review": 70,
    "completed": 75,
    "released": 80,
}

WORK_LIFECYCLE_STAGES: frozenset[str] = frozenset(WORK_LIFECYCLE_ORDER.keys())
TERMINAL_WORK_LIFECYCLE_STAGES: frozenset[str] = frozenset(
    {
        "tested",
        "merged",
        "deployed_preview",
        "deployed",
        "completed",
        "released",
        "closed",
        "canceled",
    }
)
LIVE_WORK_LIFECYCLE_STAGES: frozenset[str] = frozenset(
    {"requested", "ticketed", "in_progress", "blocked", "submitted_review"}
)
SHIPPED_WORK_LIFECYCLE_STAGES: frozenset[str] = frozenset({"deployed", "released"})

_HISTORICAL_ONLY_KINDS: frozenset[str] = frozenset({"commit"})
_NON_PROD_ENVIRONMENTS: frozenset[str] = frozenset(
    {
        "preview",
        "staging",
        "stage",
        "dev",
        "development",
        "qa",
        "test",
        "testing",
        "sandbox",
        "canary",
        "beta",
        "local",
    }
)

_DIRECT_ALIASES: dict[str, str] = {
    "requested": "requested",
    "backlog": "requested",
    "triage": "requested",
    "idea": "requested",
    "ticketed": "ticketed",
    "todo": "ticketed",
    "unstarted": "ticketed",
    "planned": "ticketed",
    "open": "ticketed",
    "in_progress": "in_progress",
    "in progress": "in_progress",
    "started": "in_progress",
    "developing": "in_progress",
    "developed": "in_progress",
    "working": "in_progress",
    "building": "in_progress",
    "queued": "in_progress",
    "pending": "in_progress",
    "running": "in_progress",
    "draft": "in_progress",
    "blocked": "blocked",
    "on_hold": "blocked",
    "on hold": "blocked",
    "failed": "blocked",
    "failure": "blocked",
    "error": "blocked",
    "timed_out": "blocked",
    "startup_failure": "blocked",
    "action_required": "blocked",
    "rejected": "blocked",
    "metadata_rejected": "blocked",
    "developer_rejected": "blocked",
    "paused": "blocked",
    "tested": "tested",
    "passed": "tested",
    "success": "tested",
    "merged": "merged",
    "deployed_preview": "deployed_preview",
    "staged": "deployed_preview",
    "deployed": "deployed",
    "submitted_review": "submitted_review",
    "in_review": "submitted_review",
    "in review": "submitted_review",
    "waiting_for_review": "submitted_review",
    "waiting_for_beta_review": "submitted_review",
    "pending_developer_release": "submitted_review",
    "prerelease": "submitted_review",
    "pre_release": "submitted_review",
    "review": "submitted_review",
    "completed": "completed",
    "done": "completed",
    "released": "released",
    "published": "released",
    "ready_for_sale": "released",
    "ready_for_distribution": "released",
    "live": "released",
    "closed": "closed",
    "archived": "closed",
    "canceled": "canceled",
    "cancelled": "canceled",
    "skipped": "canceled",
    "stale": "canceled",
    "neutral": "canceled",
}


def _is_pull_request_kind(kind: str) -> bool:
    return kind in {"pull_request", "pr"} or kind.endswith(("_pr", "_pull_request"))


def _is_non_prod_environment(environment: str | None) -> bool:
    env = str(environment or "").strip().lower().replace("-", "_")
    return bool(env and env in _NON_PROD_ENVIRONMENTS)


def normalize_work_lifecycle(
    stage: str | None = None,
    *,
    state: str | None = None,
    status: str | None = None,
    kind: str | None = None,
    conclusion: str | None = None,
    is_draft: bool | None = None,
    is_prerelease: bool | None = None,
    environment: str | None = None,
    pushed_to_origin: bool | None = None,
) -> str | None:
    """Normalize explicit or raw provider state fields into a canonical `work_lifecycle` stage."""
    k = str(kind or "").strip().lower()
    non_prod = _is_non_prod_environment(environment)

    raw_stage = str(stage or "").strip().lower().replace("-", "_")
    resolved_explicit: str | None = None
    if raw_stage in WORK_LIFECYCLE_STAGES:
        resolved_explicit = raw_stage
    elif raw_stage in _DIRECT_ALIASES:
        resolved_explicit = _DIRECT_ALIASES[raw_stage]

    if resolved_explicit is not None:
        # Downgrade non-production deployments and unpushed local tags from production shipment claims.
        if resolved_explicit in {"deployed", "released"} and non_prod:
            return "deployed_preview"
        if k == "release_tag" and resolved_explicit == "released" and pushed_to_origin is False:
            return "merged"
        return resolved_explicit

    st = str(state or "").strip().lower().replace("-", "_")
    su = str(status or "").strip().lower().replace("-", "_")
    conc = str(conclusion or "").strip().lower().replace("-", "_")

    # Kind-specific disambiguation for standard neutral work items
    if k in {"workflow_run", "ci_run"}:
        if conc in {"success", "passed"}:
            return "tested"
        if conc in {"failure", "timed_out", "startup_failure", "action_required"}:
            return "blocked"
        if conc in {"cancelled", "canceled", "skipped", "neutral", "stale"}:
            return "canceled"
        if st in {"queued", "in_progress", "waiting", "requested", "pending"} or su in {
            "queued",
            "in_progress",
            "waiting",
            "requested",
            "pending",
        }:
            return "in_progress"

    if k in {"release", "release_tag"}:
        if is_draft or is_prerelease:
            return "submitted_review"
        if st in {"draft", "prerelease", "in_review", "waiting_for_review", "submitted_review"}:
            return "submitted_review"
        if st in {"rejected", "failed", "error", "blocked"}:
            return "blocked"
        if k == "release_tag" and pushed_to_origin is False:
            return "merged"
        if st in {"released", "published", "ready_for_sale", "live"}:
            return "deployed_preview" if non_prod else "released"
        if st in {"local_tag", "tagged"}:
            return "merged"

    if k == "deployment":
        if st in {"queued", "in_progress", "building", "pending"} or su in {
            "queued",
            "in_progress",
            "building",
            "pending",
        }:
            return "in_progress"
        if st in {"failure", "failed", "error", "blocked"} or su in {
            "failure",
            "failed",
            "error",
            "blocked",
        }:
            return "blocked"
        if st in {"deployed_preview", "staged"} or su in {"deployed_preview", "staged"}:
            return "deployed_preview"
        if st in {"success", "ready", "active", "deployed"} or su in {
            "success",
            "ready",
            "active",
            "deployed",
        }:
            return "deployed_preview" if non_prod else "deployed"
        if st in {"canceled", "cancelled"} or su in {"canceled", "cancelled"}:
            return "canceled"

    if _is_pull_request_kind(k):
        if st == "merged":
            return "merged"
        if st == "closed":
            return "closed"
        if st == "open" or is_draft:
            return "in_progress"

    if k in {"worktree", "branch"}:
        if st in {"merged", "clean"}:
            return "merged"
        if st in {"archived", "closed"}:
            return "closed"
        return "in_progress"

    for candidate in (st, su, conc):
        if candidate in _DIRECT_ALIASES:
            mapped = _DIRECT_ALIASES[candidate]
            if mapped in {"deployed", "released"} and non_prod:
                return "deployed_preview"
            return mapped
    return None


def is_terminal_work_lifecycle(stage: str | None) -> bool:
    """Return True when a work lifecycle stage should leave active `live_state` lists."""
    norm = normalize_work_lifecycle(stage)
    return bool(norm and norm in TERMINAL_WORK_LIFECYCLE_STAGES)


def is_production_shipment(stage: str, kind: str, ctx: Mapping[str, Any]) -> bool:
    """Only verified production deployments or published releases count as shipped to users."""
    if stage not in SHIPPED_WORK_LIFECYCLE_STAGES:
        return False
    if kind not in {"release", "deployment"} or ctx.get("is_draft") or ctx.get("is_prerelease"):
        return False
    if (ctx.get("is_production") is not None and ctx.get("is_production") is not True) or ctx.get("local_tag_only"):
        return False
    env = str(ctx.get("environment") or "").strip().lower()
    if env:
        return env in {"production", "prod", "live"}
    # A published release is evidence on its own. A destination-less deploy is not.
    return ctx.get("is_production") is True or (kind == "release" and stage == "released"
                                               and ctx.get("provider") != "release_manifest")


def delivery_stage(kind: str, ctx: Mapping[str, Any]) -> str | None:
    """Resolve a release or deployment receipt, including contradictory legacy fields."""
    values = [
        str(ctx.get(k) or "").strip().casefold().replace("-", "_")
        for k in ("work_lifecycle", "state", "status", "conclusion", "work_item_stage", "lifecycle_stage", "stage")
    ]
    raw = str(ctx.get("raw_state") or "").strip().casefold().replace("-", "_")
    labels = {_DIRECT_ALIASES.get(v, v) for v in (*values, raw)}
    # Do not let a stale success label erase a failure, cancellation or pending review.
    if "canceled" in labels or ctx.get("cancelled") or ctx.get("canceled"):
        return "canceled"
    if "blocked" in labels or ctx.get("failed"):
        return "blocked"
    if ctx.get("is_draft") or ctx.get("is_prerelease") or "submitted_review" in labels or "draft" in values:
        return "submitted_review"
    if kind == "release" and {"ready_for_sale", "ready_for_distribution"}.intersection((*values, raw)):
        # Readiness may still be subject to contracts and regional availability.
        return "in_progress"
    if labels & {"closed", "in_progress", "ticketed", "requested"}:
        return "closed" if "closed" in labels else "in_progress"
    if "deployed_preview" in labels:
        return "deployed_preview"
    stage = normalize_work_lifecycle(
        values[0] or next((x for x in values[4:] if x), None),
        state=values[1], status=values[2], conclusion=values[3], kind=kind,
        environment=ctx.get("environment"),
    )
    if stage == "released" and not is_production_shipment(stage, kind, ctx):
        # No assertion about a real destination is possible.
        return "in_progress"
    return stage


def summarize_work_lifecycle(
    events: Sequence[Mapping[str, Any]],
    *,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Compute a grounded, platform-neutral delivery status summary from work events."""
    stage_counts: dict[str, int] = {}
    highest_stage: str | None = None
    highest_rank = -1
    has_unmerged_work = False
    has_failing_checks = False
    active_items: list[dict[str, Any]] = []
    production_shipments: list[dict[str, Any]] = []
    evidence_ids: list[str] = []
    seen_eids: set[str] = set()

    for ev in events:
        ctx = ev.get("context") if isinstance(ev.get("context"), Mapping) else {}
        kind = str(ev.get("kind") or "").strip().lower()
        if kind in {"deployment", "release"}:
            stage = delivery_stage(kind, ctx)
        else:
            pushed_flag = ctx.get("pushed_to_origin")
            stage = normalize_work_lifecycle(
                ctx.get("work_lifecycle"),
                state=ctx.get("state"),
                status=ctx.get("status"),
                kind=kind,
                conclusion=ctx.get("conclusion"),
                is_draft=ctx.get("is_draft"),
                is_prerelease=ctx.get("is_prerelease"),
                environment=ctx.get("environment"),
                pushed_to_origin=pushed_flag if isinstance(pushed_flag, bool) else None,
            )
        if not stage:
            continue

        is_historical_only = kind in _HISTORICAL_ONLY_KINDS
        is_prod_shipment = is_production_shipment(stage, kind, ctx)
        effective_stage = (
            "merged"
            if (kind == "release_tag" and stage == "released")
            else stage
        )

        # Historical commits do not inflate live `in_progress` active counts.
        if not (is_historical_only and effective_stage in LIVE_WORK_LIFECYCLE_STAGES):
            stage_counts[effective_stage] = stage_counts.get(effective_stage, 0) + 1

        prog_rank = PROGRESSION_ORDER.get(effective_stage, -1)
        if prog_rank > highest_rank:
            highest_rank = prog_rank
            highest_stage = effective_stage

        ev_id = str(ev.get("id") or "")
        if ev_id and ev_id not in seen_eids:
            seen_eids.add(ev_id)
            evidence_ids.append(ev_id)

        valid_until = ev.get("valid_until")
        is_expired = (
            now_ms is not None
            and isinstance(valid_until, int)
            and valid_until > 0
            and valid_until <= now_ms
        )

        compact = {
            "id": ev_id,
            "source": str(ev.get("source") or ""),
            "kind": kind,
            "title": str(ev.get("title") or (ev.get("content") or {}).get("title") or ""),
            "work_lifecycle": effective_stage,
            "state": str(ctx.get("state") or ctx.get("status") or effective_stage),
            "environment": str(ctx.get("environment") or "") or None,
            "t_start": int(ev.get("t_start") or 0),
            "valid_until": valid_until if isinstance(valid_until, int) else None,
            "locator": ev.get("locator") or (ev.get("provenance") or {}).get("locator"),
        }

        if not is_historical_only:
            if effective_stage == "blocked" and not is_expired:
                has_failing_checks = True

            if (
                effective_stage == "in_progress"
                and (_is_pull_request_kind(kind) or kind in {"worktree", "branch"})
                and not is_expired
            ):
                has_unmerged_work = True

            if effective_stage in LIVE_WORK_LIFECYCLE_STAGES and not is_expired:
                active_items.append(compact)

        if is_prod_shipment:
            production_shipments.append(compact)

    active_items.sort(key=lambda item: (-item["t_start"], item["id"]))
    production_shipments.sort(key=lambda item: (-item["t_start"], item["id"]))

    has_recent_prod = bool(
        production_shipments
        and (
            now_ms is None
            or any(
                (now_ms - int(item["t_start"])) <= _RECENT_SHIPMENT_WINDOW_MS
                for item in production_shipments
            )
        )
    )
    has_unshipped_active_work = bool(active_items or has_unmerged_work)

    return {
        "highest_stage": highest_stage,
        "is_shipped": bool(production_shipments),
        "has_recent_production_shipment": has_recent_prod,
        "has_unshipped_active_work": has_unshipped_active_work,
        "has_unmerged_work": has_unmerged_work,
        "has_failing_checks": has_failing_checks,
        "active_work_count": len(active_items),
        "stage_counts": stage_counts,
        "active_items": active_items[:8],
        "recent_shipments": production_shipments[:5],
        "evidence_ids": evidence_ids[:24],
    }
