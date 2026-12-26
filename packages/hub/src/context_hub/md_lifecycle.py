"""Read-only lifecycle suggestions for verified Markdown cards, never the retired mirror."""

from __future__ import annotations

import datetime as dt
import json
from typing import TYPE_CHECKING, Any

from .md_memory_bridge import _parse_iso_to_ms

if TYPE_CHECKING:
    import sqlite3

    from .md_memory import MarkdownCard
    from .store import HubStore

_DAY = 86_400_000


def _deadline(card: MarkdownCard) -> int | None:
    # A date-only card remains usable through that local day, including across DST.
    deadline = card.expires_at_ms
    if card.expires_at:
        try:
            following_day = dt.date.fromisoformat(card.expires_at[:10]) + dt.timedelta(days=1)
            boundary = int(dt.datetime.combine(following_day, dt.time()).timestamp() * 1000)
        except (ValueError, OverflowError, OSError):
            return 0
        deadline = boundary if deadline is None else min(boundary, deadline)
    return deadline


def _link(item: dict[str, Any]) -> dict[str, str]:
    return {"id": item["id"], "sha256": item["sha256"], "rel_path": item["rel_path"]}


class LifecycleInventory:
    """One file scan and one evidence date lookup for the whole maintenance panel."""

    def __init__(self, store: HubStore, conn: sqlite3.Connection, at_ms: int):
        self.store = store
        self.now = at_ms
        cards = [
            card for card in store._markdown_cards(conn)
            if card.kind not in {"project", "user_profile"} and card.rel_path != "user/profile.md"
        ]
        # _markdown_cards already applies visibility and withdrawal checks. Only
        # fetch dates by exact id, and recheck any caller-supplied future cutoff.
        refs = {key for card in cards for key in card.evidence_ids}
        self.dates = {
            row[0]: store._utc_day_str(row[1])
            for row in conn.execute(
                """SELECT r.id, r.t_start FROM json_each(?) AS ids CROSS JOIN raw_events AS r
                   WHERE r.id=ids.value AND (r.valid_until IS NULL OR r.valid_until>?)""",
                (json.dumps(sorted(refs)), at_ms),
            )
        } if refs else {}
        self.memories: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        for card in cards:
            deadline = _deadline(card)
            if deadline is not None and deadline <= at_ms:
                continue
            if any(key not in self.dates for key in card.evidence_ids):
                continue
            item = {
                "id": card.id, "title": card.title, "kind": card.kind, "body": card.body,
                "project": card.project, "scope": card.scope, "privacy_tier": card.privacy_tier,
                "sha256": card.sha256, "rel_path": card.rel_path, "expires_at": deadline,
                "updated_at": _parse_iso_to_ms(card.updated_at) or _parse_iso_to_ms(card.as_of) or 0,
                "evidence_ids": list(dict.fromkeys(card.evidence_ids)),
                "procedural": card.kind in {"workflow", "procedure"},
            }
            if card.kind == "decision":
                self.decisions.append({**item, "topic": card.title, "statement": card.body})
            else:
                self.memories.append(item)
        for group in (self.memories, self.decisions):
            group.sort(key=lambda m: (-m["updated_at"], m["id"]))

    def conflicts(self, limit: int) -> list[dict[str, Any]]:
        memories, decisions = self.memories[:120], self.decisions[:80]
        matches = self.store._compare_conflict_candidates(memories, decisions, limit)
        by_id = {x["id"]: x for x in (*memories, *decisions)}
        for match in matches:
            for part in (match["item_a"], match["item_b"]):
                part.update(_link(by_id[part["id"]]))
        return matches

    def _procedural_items(self, *, include_promoted: bool):
        for item in self.memories:
            if item["kind"] not in self.store._PROCEDURAL_ELIGIBLE_KINDS:
                continue
            if item["expires_at"] is not None or item["scope"] == "ephemeral":
                continue
            if item["procedural"] and not include_promoted:
                continue
            refs = item["evidence_ids"]
            days = sorted({self.dates[key] for key in refs})
            yield {
                **_link(item), "memory_id": item["id"], "title": item["title"], "body": item["body"],
                "project": item["project"], "scope": item["scope"], "kind": item["kind"],
                "privacy_tier": item["privacy_tier"], "procedural": item["procedural"],
                "procedural_promoted_at": None, "usage_count": 0, "evidence_ids": refs[:10],
                "distinct_evidence_count": len(refs), "distinct_days": len(days), "evidence_days": days,
            }

    def candidates(
        self, req_days: int, req_evs: int, *, include_promoted: bool = False, limit: int = 20,
    ) -> list[dict[str, Any]]:
        items = []
        for item in self._procedural_items(include_promoted=include_promoted):
            days, count = item["distinct_days"], item["distinct_evidence_count"]
            if days >= req_days and count >= req_evs:
                items.append({**item, "qualified": True, "reason": f"跨 {days} 天由 {count} 条独立证据印证"})
        items.sort(key=lambda item: (-item["distinct_days"], -item["distinct_evidence_count"], item["id"]))
        return items[:limit]

    def summary(self, soon_cutoff: int, req_days: int, req_evs: int) -> dict[str, Any]:
        soon = sorted(
            (m for m in self.memories if m["expires_at"] is not None and m["expires_at"] <= soon_cutoff),
            key=lambda item: item["expires_at"],
        )
        expiring = []
        for item in soon[:30]:
            remaining = item["expires_at"] - self.now
            expiring.append({
                **_link(item), "title": item["title"], "body": item["body"][:200], "kind": item["kind"],
                "project": item["project"], "scope": item["scope"], "expires_at": item["expires_at"],
                "hours_remaining": round(remaining / 3_600_000, 1), "days_remaining": (remaining + _DAY - 1) // _DAY,
                "evidence_ids": item["evidence_ids"],
            })
        workflows = [
            {**m, "body": m["body"][:240]} for m in self._procedural_items(include_promoted=True)
            if m["procedural"]
        ][:30]
        sections = {
            "expiring_soon": expiring,
            # Never revive retired text in an Agent response. The owner can still inspect the file archive.
            "expired_recent": [],
            "conflict_candidates": self.conflicts(15),
            "procedural_candidates": self.candidates(max(1, int(req_days)), max(1, int(req_evs))),
            "procedural_active": workflows,
        }
        return {"storage": "markdown", **sections, "counts": {k: len(v) for k, v in sections.items()}}
