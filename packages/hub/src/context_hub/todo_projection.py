"""Reconstruct a current task from pinned, visible evidence on every read."""

from __future__ import annotations

from typing import Any

from .context_changes import digest
from .models import now_ms
from .todo_model import CLOSED, Signal, Task
from .todo_signals import content


def _text(body: str, span: list[int]) -> str:
    return body[span[0] : span[1]]


def _excerpt(item: dict[str, Any], s: Signal) -> dict[str, Any]:
    body = content(item)
    return {
        "id": s.id,
        "ref": s.ref,
        "stamp": s.stamp,
        "slot": s.slot,
        "at": s.at,
        "kind": s.kind,
        "event": s.event,
        "source": item["source"],
        "record_kind": item["kind"],
        "role": item["role"],
        "owner": s.owner,
        "project": item["project"],
        "inferred": item["project_inferred"],
        "session_id": item["session_id"],
        "session_ref": item["session_ref"],
        "workspace_ref": item["workspace_ref"],
        "provider": item["provider"],
        "quote": _text(body, s.quote),
        "fields": {k: _text(body, v) for k, v in s.spans.items()},
        "mode": s.mode,
        "tentative": s.tentative,
        "related": [
            {**p.model_dump(), "contradicts": p.ref in s.contradictions} for p in s.related
        ],
    }


def verified(task: Task, records: dict[str, dict[str, Any]]) -> bool:
    return all(
        p.id in records and p.stamp == records[p.id]["stamp"] and p.ref == records[p.id]["ref"]
        for s in task.signals
        for p in [s, *s.related]
    )


def unlisted(task: Task) -> str:
    if task.manual or task.attempts or any(s.mode != "rule" for s in task.signals):
        return ""
    if not task.signals and task.history and task.history[-1].op == "reclassified":
        return "reclassified"
    # An already listed item stays visible for repair even if the remaining
    # evidence looks like an isolated question. A lead stays out of the list.
    if task.withheld and (not task.withheld_lead or not task.signals):
        return task.withheld_lead
    if not task.signals:
        return ""
    if all(s.event == "question" for s in task.signals) and len({s.ref for s in task.signals}) == 1:
        return "not_repeated"
    authored = [s for s in task.signals if s.speaker != "agent"]
    if not authored:
        return "report_only"
    if all(s.kind == "change" and s.event == "wait" and s.speaker == "self" for s in authored):
        return "hold_only"
    return ""


def project_task(
    task: Task, records: dict[str, dict[str, Any]], *, detail: bool = False
) -> dict[str, Any]:
    """No hidden premise can confer title, deadline, target, or action rights."""
    base = {
        "id": task.id,
        "version": task.version,
        "changed": task.changed,
        "manual": task.manual,
        "busy": task.busy(),
        "conflicts": sorted(set(task.unresolved.values()) - {task.id}),
        "progress": "",
        "owner": "unknown",
        "project": "",
        "due": "",
        "due_ms": None,
        "proposed_ms": None,
        "elapsed": False,
        "due_origin": None,
        "trigger": "",
        "deliverable": "",
        "next_step": "",
        "acceptance": "",
        "title": "",
        "latest": "",
        "last_ms": 0,
        "reason": "",
        "kinds": [],
        "evidence_count": len(task.pins()),
        "can_dispatch": False,
        "status": "verify",
        "unavailable": False,
        "needs_review": False,
        "show_revision": False,
    }
    if detail:
        base.update(history=[h.model_dump() for h in task.history], evidence=[], attempts=[])
    if task.manual == "merged":
        return {**base, "status": "merged", "merged_into": task.merged_into}
    reason = unlisted(task)
    if not task.signals or not verified(task, records) or task.withheld:
        if detail:
            # Keep still-verifiable quotes accessible for a deliberate repair.
            base["evidence"] = [
                _excerpt(records[s.id], s)
                for s in task.signals
                if all(
                    p.id in records
                    and p.stamp == records[p.id]["stamp"]
                    and p.ref == records[p.id]["ref"]
                    for p in [s, *s.related]
                )
            ]
        return {
            **base,
            "unavailable": True,
            "title": "依据已变更或不可用",
            "reason": reason or "evidence_changed",
            "status": "signal" if reason else task.manual if task.manual in CLOSED else "verify",
            "needs_review": True,
            "missing": len(task.withheld) + len(task.signals) - len(base.get("evidence", [])),
        }
    signals = sorted(task.signals, key=lambda s: (s.at, s.ref, s.quote[0], s.mode))
    seen = set(task.reviewed_slots)
    quotes = [_excerpt(records[s.id], s) for s in signals]
    for s, q in zip(signals, quotes, strict=True):
        if s.outcome:
            reply = records[s.related[0].id]
            body = content(reply)
            q["response"] = {
                "outcome": s.outcome,
                "at": reply["t_start"],
                "quote": _text(body, s.response_span),
                "partial": s.response_span != [0, len(body)]
                or reply.get("next_offset") is not None,
            }
        if detail and s.mode == "proposal":
            for link in q["related"]:
                related = records[link["id"]]
                body = content(related)
                link.update(
                    at=related["t_start"],
                    role=related["role"],
                    source=related["source"],
                    project=related["project"],
                    quote=body[:480],
                    partial=len(body) > 480 or related.get("next_offset") is not None,
                )
    if detail:
        base.update(evidence=quotes)
    if reason:
        return {**base, "status": "signal", "reason": reason}
    anchor = next(
        (
            q
            for q in quotes
            if q["event"] in {"promise", "request", "schedule", "proposal", "decision"}
            and q["role"] != "agent"
        ),
        quotes[0],
    )
    kinds = {s.kind for s in signals}
    if any(
        s.outcome in {"reported_delivery", "blocked", "decision"} or (i > 0 and s.event == "wait")
        for i, s in enumerate(signals)
    ):
        kinds.add("change")
    base.update(
        title=anchor["fields"]["title"][:180],
        project=anchor["project"],
        next_step=anchor["fields"]["next_step"][:600],
        latest=quotes[-1]["quote"][:350],
        last_ms=signals[-1].at,
        reason=signals[-1].event,
        kinds=sorted(kinds),
        proposer=anchor["role"],
        anchor_id=anchor["id"],
    )
    closed = ""
    waiting = review = delivered = False
    condition_ms = 0
    previous = None
    explicit_requests = {
        q["quote"]
        for q in quotes
        if q["event"] == "request"
        and q["role"] == "self"
        and q["owner"] == "agent"
        and not q["tentative"]
        and q["mode"] == "rule"
    }
    for s, q in zip(signals, quotes, strict=True):
        fields = q["fields"]
        # Explicitly disclosed owner corrections take precedence. A new,
        # unresolved contradictory claim freezes a dispatch until reviewed.
        checked = s.slot in seen
        unresolved = (s.tentative or s.mode == "proposal" or q["inferred"]) and not checked
        if (
            s.event == "request"
            and s.mode == "rule"
            and q["record_kind"] == "issue"
            and not q["inferred"]
            and q["quote"] in explicit_requests
        ):
            # A verbatim issue mirror is evidence, not a second assignment.
            continue
        if s.mode == "proposal" and not checked:
            review = True
            continue
        if (
            previous
            and previous.at == s.at
            and previous.ref != s.ref
            and previous.event != s.event
            and not checked
        ):
            review = True
        previous = s
        if s.event == "question":
            if not checked:
                review = True
            continue
        if s.event == "acknowledged":
            if not closed:
                base["progress"] = "reported_received"
            continue
        if s.event == "delivery":
            if not closed and not checked:
                delivered = True
                base["progress"] = "reported_delivery"
            continue
        if s.event in {"confirmed", "cancel"}:
            if unresolved or q["role"] != "self" or digest(s.slot, s.stamp) in task.unresolved:
                review = review or not checked
            elif not checked:
                closed = "cancelled" if s.event == "cancel" else "done"
            continue
        if closed:
            # A later report or repeated plan never reopens an accepted close.
            continue
        if s.event == "wait":
            base.update(
                trigger=fields.get("trigger") or q["quote"],
                due="",
                due_ms=None,
                due_origin=None,
                next_step=fields.get("next_step", q["quote"])[:600],
            )
            waiting = True
            delivered = False
            condition_ms = s.at
        elif s.event == "amend":
            base.update(due="", due_ms=None, trigger="", due_origin=None)
            delivered = False
            waiting = False
            condition_ms = s.at
        elif s.event == "proposal" and base["owner"] != "unknown":
            continue
        if unresolved:
            review = True
        if s.owner != "unknown" and not unresolved:
            if base["owner"] not in ("unknown", s.owner) and not checked:
                review = True
            base["owner"] = s.owner
        if s.event in {"promise", "request", "schedule", "amend", "decision"} and (
            not waiting or checked
        ):
            base["next_step"] = fields.get("next_step", q["quote"])[:600]
        if "deliverable" in fields:
            base["deliverable"] = fields["deliverable"][:240]
        if "acceptance" in fields:
            base["acceptance"] = fields["acceptance"][:500]
        if s.event == "schedule" and q["source"] == "calendar.local":
            calendar = records[s.id]
            if q["record_kind"] == "reminder" and not calendar.get("has_due_date"):
                continue
            if unresolved:
                base["proposed_ms"] = s.at
                continue
            if calendar.get("all_day") and calendar.get("start_local_date"):
                base.update(due=calendar["start_local_date"], due_origin=s.at)
            else:
                base.update(due_ms=s.at, due_origin=s.at)
            if q["record_kind"] == "calendar_event" and calendar["t_end"] <= now_ms():
                base["elapsed"] = True
        elif (
            fields.get("due")
            and not waiting
            and not unresolved
            and (not condition_ms or s.event == "amend")
        ):
            if base["due"] and fields["due"] != base["due"] and s.event != "amend" and not checked:
                review = True
            base.update(due=fields["due"], due_origin=s.at)
    changes = task.edited.model_dump(exclude_none=True)
    if task.unresolved:
        base.update(due="", trigger="", due_origin=None, due_ms=None)
        waiting = delivered = False
    if "due" in changes or "trigger" in changes:
        base.update(due="", trigger="", due_ms=None, due_origin=None, proposed_ms=None)
        waiting = bool(changes.get("trigger"))
    base.update(changes)
    if task.manual == "taken":
        base["owner"] = "self"
    if task.manual in CLOSED:
        closed = task.manual
    if task.manual == "waiting":
        waiting = True
    if closed or waiting:
        base.update(due="", due_origin=None, due_ms=None, proposed_ms=None)
    if closed:
        base["trigger"] = ""
    # A superseded appointment remains visible in its dated source, but must
    # not look current in the heading or instructions when the user scans.
    if anchor.get("fields", {}).get("due") and anchor["fields"]["due"] != base["due"]:
        for name in ("title", "next_step"):
            if name not in changes and base[name] == anchor["fields"][name][: len(base[name])]:
                base[name] = base[name].replace(anchor["fields"]["due"], "", 1).strip()
    review = review or task.needs_review
    if task.manual == "taken" and not closed:
        waiting = delivered = False
    current = next((a for a in reversed(task.attempts) if not a.superseded), None)
    latest = signals[-1]
    if (
        latest.outcome
        and latest.slot not in seen
        and not waiting
        and not closed
        and latest.event in {"promise", "request", "decision", "amend", "proposal"}
    ):
        response = quotes[-1]["response"]
        if latest.outcome != "response" or response["quote"].lower().strip(" 。.!！") not in {
            "ok",
            "收到",
            "好的",
            "明白",
            "好",
            "了解",
        }:
            base.update(
                progress=latest.outcome,
                latest=response["quote"],
                reason=latest.outcome,
                last_ms=response["at"],
            )
        if latest.outcome == "reported_delivery":
            delivered = True
        elif latest.outcome in {"decision", "blocked"} or latest.owner == "agent":
            review = True
    if current:
        base["progress"] = current.status
        delivered = current.status == "review"
    owner = base["owner"]
    if closed:
        status = closed
    elif review:
        status = "verify"
    elif base["elapsed"] and not task.manual:
        status = "elapsed"
    elif delivered:
        # A historical claim has no dispatch receipt and no verified artifact.
        status = "review" if current and current.status == "review" else "reported"
    elif waiting or owner == "other":
        status = "waiting"
    else:
        status = owner if owner in {"self", "agent"} else "verify"
    if (
        not closed
        and current
        and current.status in {"sent", "accepted", "running", "unknown", "blocked"}
    ):
        status = current.status
    # Keep the original title for search and handoff. Only promote a
    # complete, unambiguous owner revision ahead of it in the workbench.
    current_quote = quotes[-1]
    base.update(
        show_revision=bool(
            status in {"agent", "self", "waiting", "sent", "accepted", "running", "blocked", "review"}
            and not review
            and current_quote is not anchor
            and current_quote["role"] == "self"
            and latest.event in {"amend", "wait"}
            and latest.mode == "rule"
            and not latest.tentative
            and not current_quote["inferred"]
            and not {"title", "next_step", "trigger"} & changes.keys()
            and base["next_step"] != base["title"]
            and base["next_step"] == current_quote["quote"]
            and 0 < len(base["next_step"]) <= 150
        ),
        status=status,
        needs_review=review
        or status == "reported"
        or (owner == "unknown" and not closed and not waiting),
        can_dispatch=bool(
            status in {"agent", "blocked"}
            and owner == "agent"
            and not review
            and not task.busy()
            and base["project"]
            and base["next_step"]
            and task.manual != "taken"
        ),
    )
    return base
