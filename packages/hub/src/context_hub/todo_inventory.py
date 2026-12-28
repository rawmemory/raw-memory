"""Resumable 30-day first pass and version-aware application of L0 changes."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from . import context_stream
from .context_changes import digest
from .context_exchange import around, exchanges
from .context_stream import RawContext, Scope
from .models import now_ms
from .store import HubStoreError
from .todo_model import Batch, Board, BoardFile, Lead, Pin, Signal, Task, TransientBoard
from .todo_projection import unlisted
from .todo_signals import extract, refers_back, with_response

REPLY_VIEW = "reply-reasons-v4"
SIGNAL_VIEW = "action-boundaries-v2"


class InventoryScope(Scope):
    """Change the derived inventory independently of all raw reader cursors."""

    def signature(self) -> str:
        return digest(super().signature(), REPLY_VIEW, SIGNAL_VIEW, context_stream.AUTHORSHIP_VIEW)


def _increment(counts: dict[str, int], key: str) -> None:
    counts[key] = counts.get(key, 0) + 1


def _compatible(group: list[Signal], signal: Signal) -> bool:
    facets = {s.facet for s in group if s.facet}
    if signal.facet and facets and signal.facet not in facets:
        return False
    if signal.event in {"promise", "request", "schedule"} and signal.owner != "unknown":
        owners = {
            s.owner
            for s in group
            if s.owner != "unknown" and s.event in {"promise", "request", "schedule"}
        }
        if owners and signal.owner not in owners:
            return False
        if signal.owner == "other" and any(
            s.actor != signal.actor for s in group if s.owner == "other"
        ):
            return False
    return True


class Inventory:
    """Within a batch retain exact identity, including user-directed splits."""

    def __init__(self, board: Board, *, refreshed: set[tuple[str, str, str]] | None = None):
        self.board = board
        self.refreshed = refreshed or set()
        self.slots: dict[str, Task] = {}
        self.keys: dict[str, set[str]] = defaultdict(set)
        self.references: dict[str, set[str]] = defaultdict(set)
        for task in board.tasks.values():
            for signal in task.signals:
                self.index(task, signal)
            for ref in task.withheld:
                self.references[ref].add(task.id)

    def index(self, task: Task, signal: Signal) -> None:
        self.slots[signal.slot] = task
        self.keys[signal.key].add(task.id)
        for pin in [signal, *signal.related]:
            self.references[pin.ref].add(task.id)

    def _select(self, s: Signal) -> Task:
        if s.slot in self.slots:
            return self.slots[s.slot]
        restored = [
            self.board.tasks[k]
            for k in self.references[s.ref]
            if s.ref in self.board.tasks[k].withheld
        ]
        if len(restored) == 1:
            return restored[0]
        possibilities = []
        for key in self.keys[s.key]:
            task = self.board.tasks[key]
            family = [row for row in task.signals if row.key == s.key]
            if family and _compatible(family, s):
                possibilities.append(task)
        if len(possibilities) == 1:
            return possibilities[0]
        task = Task(needs_review=bool(possibilities))
        self.board.tasks[task.id] = task
        return task

    def add(self, s: Signal) -> Task:
        task = self._select(s)
        for prior in task.signals:
            if prior.slot == s.slot:
                if prior == s:
                    return task
                if s.mode == "proposal":
                    raise HubStoreError("A proposal already occupies this evidence span", 409)
                task.signals.remove(prior)
                task.needs_review = True
                if prior.slot in task.reviewed_slots:
                    task.reviewed_slots.remove(prior.slot)
                break
        if s.ref in task.withheld:
            task.withheld.remove(s.ref)
            if not task.withheld:
                task.withheld_lead = ""
            task.needs_review = True
        if task.edited.model_dump(exclude_none=True) and s.event in {
            "wait",
            "amend",
            "cancel",
            "confirmed",
            "decision",
        }:
            task.needs_review = True
        task.signals.append(s)
        self.index(task, s)
        task.touch("proposal" if s.mode == "proposal" else "observed", s.ref)
        return task

    def apply(self, ref: str, stamp: str | None, signals: list[Signal]) -> None:
        """A change in visibility invalidates every dependent claim, even a secondary pin."""
        new = {s.slot for s in signals}
        affected = list(self.references.get(ref, ()))
        for tid in affected:
            task = self.board.tasks[tid]
            removed = []
            for s in task.signals:
                if s.ref == ref and (s.slot in new or (s.mode != "rule" and s.stamp == stamp)):
                    continue
                if s.ref == ref:
                    removed.append(s)
                elif any(p.ref == ref and p.stamp != stamp for p in s.related) and (
                    s.mode != "rule" or not stamp or (s.slot, ref, stamp) not in self.refreshed
                ):
                    # The same batch can visit a revised reply before its
                    # question. Keep the old pin until add() replaces the
                    # exact slot with the rechecked pair, requiring review.
                    removed.append(s)
            if not removed:
                continue
            if not task.withheld:
                task.withheld_lead = unlisted(task)
            for s in removed:
                task.signals.remove(s)
                if s.slot in task.reviewed_slots:
                    task.reviewed_slots.remove(s.slot)
            if ref not in task.withheld:
                task.withheld.append(ref)
            task.needs_review = True
            # A classifier upgrade can disqualify an unchanged, untouched
            # single-rule candidate. Keep its audit trail without turning it
            # into an empty review card. Never hide real evidence loss.
            reclassified = (
                task.version == 1 and not task.signals and not signals
                and not task.unresolved and not self.board.gaps.get(ref)
                and len(removed) == 1 and removed[0].mode == "rule"
                and removed[0].event in {"promise", "request"}
                and removed[0].ref == ref and removed[0].stamp == stamp
                and not removed[0].related
            )
            change = "withdrawn" if stamp is None else "revised"
            task.touch("reclassified" if reclassified else change, ref)
        for s in signals:
            self.add(s)


def reset(board: Board) -> None:
    board.missing = sorted(
        {p.ref for t in board.tasks.values() for s in t.signals for p in [s, *s.related]}
    )
    board.cursor = None
    board.more = True
    board.as_of_ms = 0
    board.processed = 0
    board.gaps.clear()
    board.deferred.clear()
    board.totals.clear()
    board.batches.clear()


def _follow_up(
    stream: RawContext, ask: dict[str, Any], rows: list[Signal], since: int
) -> list[str]:
    """A short deictic change can qualify only the immediately preceding ask.

    No authority follows from inferred adjacency. Require another review for
    execution or closure. Waiting conservatively suppresses an obsolete date.
    """
    if not refers_back(ask, rows):
        return []
    signal = rows[0]
    signal.tentative = True
    try:
        neighbors = around(stream, ask["id"], ask["stamp"], radius=6, excerpt=2600)
    except HubStoreError:
        return []
    previous = []
    for item in neighbors["items"]:
        if item["id"] == ask["id"]:
            break
        if item["role"] == "self":
            previous.append(item)
    if not previous:
        return []
    row = previous[-1]
    if (
        row["t_start"] < since
        or ask["t_start"] - row["t_start"] > 2 * 86400000
        or row["session_ref"] != ask["session_ref"]
        or row["actor_ref"] != ask["actor_ref"]
        or ask["project_inferred"]
        or row["project_inferred"]
    ):
        return []
    prior, _ = extract(row)
    if not prior:
        return []
    if len({(p.key, p.facet) for p in prior}) != 1 or not _compatible(prior, signal):
        return [row["ref"]]
    if not any(
        p.event in {"promise", "schedule", "request", "decision"} and not p.tentative for p in prior
    ):
        return []
    signal.key = prior[0].key
    signal.loose = False
    signal.related.append(Pin(id=row["id"], ref=row["ref"], stamp=row["stamp"]))
    if signal.event == "wait":
        signal.tentative = False
    return []


def guard_ambiguous_changes(board: Board) -> None:
    """Freeze possible targets, never guess which deliverable was cancelled.

    Re-evaluate after each batch so late backfills work in either order.
    Unnamed short reversals are warnings only for nearby work in the same
    confirmed project. Named changes apply only to their own reference.
    """
    projects = defaultdict(list)
    families = defaultdict(list)
    calendars = defaultdict(set)
    changes = []
    for task in board.tasks.values():
        if task.merged_into or task.manual in {"cancelled", "done", "ignored"}:
            continue
        for row in task.signals:
            if row.mode != "rule" or not row.project_key:
                continue
            if row.event in {"promise", "request", "schedule", "decision"}:
                if row.calendar_anchor:
                    calendars[row.calendar_anchor].add(task.id)
                families[row.key].append((task.id, row))
                projects[row.project_key].append((task.id, row))
            elif row.event in {"cancel", "wait", "amend", "confirmed"}:
                changes.append((task, row))
    for origin, row in changes:
        if row.loose:
            if row.event == "confirmed":
                continue
            targets = {
                tid
                for tid, s in projects[row.project_key]
                if 0 <= row.at - s.at <= 2 * 86400000
                and tid != origin.id
                and (not row.facet or not s.facet or row.facet == s.facet)
            }
        else:
            targets = {
                tid
                for tid, s in families[row.key]
                if s.at <= row.at and (not row.facet or not s.facet or row.facet == s.facet)
            }
            if len(targets) >= 2:
                targets.add(origin.id)
            else:
                targets.clear()
            # A meeting's scheduled start is not the time its invitation
            # was seen. Flag exact ticket conflicts, never merge appointments.
            if row.event in {"cancel", "wait", "amend"}:
                targets.update(calendars.get(row.key, set()) - {origin.id})
        for tid in sorted(targets):
            t = board.tasks[tid]
            marker = digest(row.slot, row.stamp)
            if marker in t.acknowledged_changes or marker in t.unresolved:
                continue
            t.unresolved[marker] = origin.id
            t.needs_review = True
            t.touch("unresolved_change", marker)


def scan_batch(
    stream: RawContext, state: BoardFile | TransientBoard, *, pages: int = 4, limit: int = 250
) -> dict[str, Any]:
    """Scan without holding the file lock. Commit all observations and cursor together."""
    if not 1 <= pages <= 20:
        raise HubStoreError("Invalid batch size")
    start = state.read()
    cursor = start.cursor
    scope = InventoryScope(since_ms=start.since_ms)
    batches = []
    changes = []
    conversation = {}
    deferred = {}
    for _ in range(pages):
        try:
            page = stream.page(scope, cursor=cursor, limit=limit, excerpt=4000)
        except HubStoreError as exc:
            if not cursor or exc.status != 409 or "cursor" not in str(exc):
                raise
            with state.change() as board:
                if start.cursor != board.cursor:
                    raise HubStoreError("Inventory advanced. Refresh.", 409) from None
                reset(board)
            return {"more": True, "reset": True, "processed": 0}
        cursor = page["cursor"]
        batch = Batch(
            at=now_ms(),
            phase=page["phase"],
            count=len(page["items"]),
            withdrawn=len(page["withdrawn_refs"]),
            checkpoint=digest(cursor),
        )
        for ref in page["withdrawn_refs"]:
            changes.append((ref, None, [], None))
            deferred[ref] = None
        for item in page["items"]:
            if (
                item["source"] == "ai_chat"
                and item["session_ref"]
                and (
                    item["role"] == "self"
                    or (page["phase"] != "initial" and (
                        item["wire_role"] == "assistant" or item.get("tool_activity")
                    ))
                )
            ):
                conversation[item["id"]] = item["stamp"]
            t = item["t_start"]
            batch.first_ms = min(t, batch.first_ms) if batch.first_ms is not None else t
            batch.last_ms = max(t, batch.last_ms) if batch.last_ms is not None else t
            _increment(batch.channels, item["source"])
            signals, reason = extract(item)
            deferred[item["ref"]] = (
                Lead(id=item["id"], stamp=item["stamp"], ref=item["ref"], at=t, reason="long")
                if reason == "needs_long_review"
                else None
            )
            if reason:
                _increment(batch.skipped, reason)
            for s in signals:
                _increment(batch.counts, s.kind)
            changes.append((item["ref"], item["stamp"], signals, item.get("gap")))
        batches.append(batch)
        more = page["has_more"] or page["phase"] == "initial"
        # Drain a delta after the last initial page to catch interference.
        if not more:
            break
    # A late answer may change a much earlier request. Revisit both ends,
    # including when the request is on a different page of the initial scan.
    paired = {}
    ambiguous = set()
    for ask, answer in exchanges(
        stream,
        conversation,
        revisit_neighbors=any(b.phase != "initial" and b.count for b in batches),
    ):
        if ask["t_start"] < start.since_ms:
            continue
        found, _ = extract(ask)
        found = with_response(ask, answer, found)
        ambiguous.update(_follow_up(stream, ask, found, start.since_ms))
        paired[ask["ref"]] = (ask["ref"], ask["stamp"], found, None)
    changes = [entry for entry in changes if entry[0] not in paired] + list(paired.values())
    with state.change() as board:
        if start.cursor != board.cursor or (board.cursor and start.since_ms != board.since_ms):
            raise HubStoreError("Inventory advanced. Refresh.", 409)
        if not board.cursor:
            board.since_ms = start.since_ms
        refreshed = {
            (s.slot, p.ref, p.stamp)
            for _, _, signals, _ in paired.values()
            for s in signals
            for p in s.related
        }
        index = Inventory(board, refreshed=refreshed)
        for ref, lead in deferred.items():
            if lead is None:
                board.deferred.pop(ref, None)
            else:
                board.deferred[ref] = lead
        missing = set(board.missing)
        for ref, stamp, signals, gap in changes:
            missing.discard(ref)
            if gap:
                board.gaps[ref] = gap
            else:
                board.gaps.pop(ref, None)
            index.apply(ref, stamp, signals)
        for ref in ambiguous:
            for tid in index.references.get(ref, ()):
                task = board.tasks[tid]
                if not task.needs_review and not task.reviewed_slots:
                    task.needs_review = True
                    task.touch("ambiguous_change", ref)
        if not more:
            for ref in missing:
                index.apply(ref, None, [])
            missing.clear()
        guard_ambiguous_changes(board)
        board.missing = sorted(missing)
        board.more = more
        board.cursor = cursor
        board.as_of_ms = page["as_of_ms"]
        for batch in batches:
            if batch.count or batch.withdrawn or not board.batches:
                board.batches.append(batch)
                board.processed += batch.count
                for k, v in batch.skipped.items():
                    board.totals[k] = board.totals.get(k, 0) + v
        return {
            "more": more,
            "processed": board.processed,
            "as_of_ms": board.as_of_ms,
            "batches": [x.model_dump() for x in batches],
            "gaps": len(board.gaps),
        }
