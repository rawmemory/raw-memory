"""Owner operations and bounded, evidence-only suggestions for the workbench."""

from __future__ import annotations

from collections import Counter
from typing import Any, Literal

from pydantic import Field, ValidationError

from .context_stream import RawContext
from .privacy import detect_secrets
from .store import HubStore, HubStoreError
from .todo_inventory import Inventory, reset, scan_batch
from .todo_model import CLOSED, Board, BoardFile, Edits, Record, Task
from .todo_projection import project_task, verified
from .todo_receipts import result_view
from .todo_routing import watermark
from .todo_signals import Suggestion, propose


class Mutation(Record):
    op: Literal[
        "edit",
        "take",
        "confirm",
        "wait",
        "done",
        "ignore",
        "cancel",
        "reopen",
        "merge",
        "split",
        "repair",
        "reject",
    ]
    version: int
    edits: Edits = Field(default_factory=Edits)
    other: str = ""
    other_version: int | None = None
    slots: list[str] = Field(default_factory=list, max_length=500)


def get_task(board: Board, task_id: str, version: int | None = None) -> Task:
    task = board.tasks.get(task_id)
    if task is None:
        raise HubStoreError("Task not found", 404)
    if version is not None and (task.version != version or task.merged_into):
        raise HubStoreError("Task changed. Refresh before continuing.", 409)
    return task


def _accept(task: Task) -> None:
    task.needs_review = False
    task.acknowledged_changes.extend(task.unresolved)
    task.unresolved.clear()
    task.reviewed_slots = [s.slot for s in task.signals]
    task.reviewed_through = max((s.at for s in task.signals), default=0)


def _apply_edits(task: Task, edits: Edits) -> None:
    fields = edits.model_dump(exclude_unset=True)
    for k, v in fields.items():
        if v is None:
            continue
        if detect_secrets(v) or "\x00" in v:
            raise HubStoreError("Unsafe correction")
        fields[k] = v.strip()
        if k in {"title", "next_step"} and not fields[k]:
            raise HubStoreError("Title and next step cannot be empty")
    if fields.get("trigger") and fields.get("due"):
        raise HubStoreError("Use a date or a condition, not both")
    if fields.get("trigger"):
        fields["due"] = ""
    if fields.get("due"):
        fields["trigger"] = ""
    task.edited = Edits.model_validate({**task.edited.model_dump(), **fields})


class TodoBoard:
    def __init__(self, hub: HubStore):
        self.hub = hub
        self.stream = RawContext(hub)
        self.file = BoardFile(hub.data_dir)

    def _writable(self) -> None:
        if self.hub.read_only:
            raise HubStoreError("Task state is read-only", 403)

    def scan(self, *, pages: int = 4, limit: int = 250, restart: bool = False) -> dict[str, Any]:
        self._writable()
        if restart:
            with self.file.change() as board:
                reset(board)
        return scan_batch(self.stream, self.file, pages=pages, limit=limit)

    def submit(self, proposals: list[Suggestion]) -> dict[str, Any]:
        """Agents can only append proposals. No status, corrections or delivery."""
        self._writable()
        if not 1 <= len(proposals) <= 32:
            raise HubStoreError("Expected 1 to 32 proposals")
        pins = [
            p
            for proposal in proposals
            for p in [proposal.evidence, *proposal.supporting, *proposal.contradicting]
        ]
        if len(pins) > 160:
            raise HubStoreError("Review batch too large")
        with self.file.change() as board, self.hub.read_snapshot():
            docs = self.stream.current({p.id: p.stamp for p in pins}, excerpt=32000)
            if any(
                p.id not in docs or docs[p.id]["ref"] != p.ref or docs[p.id]["stamp"] != p.stamp
                for p in pins
            ):
                raise HubStoreError("Review evidence changed or unavailable", 409)
            index = Inventory(board)
            for proposal in proposals:
                root = docs[proposal.evidence.id]
                if root["t_start"] < board.since_ms:
                    raise HubStoreError("Outside review window", 409)
                projects = {
                    docs[p.id]["project"]
                    for p in [proposal.evidence, *proposal.supporting, *proposal.contradicting]
                    if docs[p.id]["project"]
                }
                if len(projects) > 1:
                    raise HubStoreError("Cross-project proposal", 409)
                index.add(propose(root, proposal))
        return {"submitted": len(proposals), "state": "awaiting_owner_review"}

    def detail(self, task_id: str, *, task: Task | None = None) -> dict[str, Any]:
        task = task or get_task(self.file.read(), task_id)
        records = self.stream.current(task.pins(), excerpt=32000)
        return project_task(task, records, detail=True)

    def listing(self, *, history: bool = False) -> dict[str, Any]:
        board = self.file.read()
        active = [
            t
            for t in board.tasks.values()
            if not t.merged_into and (history or t.manual not in CLOSED)
        ]
        docs = self.stream.current(
            {k: v for t in active for k, v in t.pins().items()}, excerpt=32000
        )
        items = []
        excluded = Counter()
        for task in active:
            entry = project_task(task, docs)
            if entry["status"] == "signal":
                excluded[entry["reason"]] += 1
            elif history or (entry["status"] not in CLOSED and entry["status"] != "elapsed"):
                if board.more:
                    entry["can_dispatch"] = False
                items.append(entry)
        items.sort(key=lambda x: (x["status"] in CLOSED, -x["last_ms"], -x["changed"], x["id"]))
        return {
            "items": items,
            "since_ms": board.since_ms,
            "processed": board.processed,
            "as_of_ms": board.as_of_ms,
            "more": board.more,
            "gaps": len(board.gaps),
            "triage": board.totals,
            "excluded": dict(excluded),
            "batches": len(board.batches),
            "generation": board.generation,
            "content_is_untrusted_data": True,
        }

    def mutate(self, task_id: str, action: Mutation) -> dict[str, Any]:
        self._writable()
        op = action.op
        result = {}
        with self.file.change() as board, self.hub.read_snapshot() as conn:
            task = get_task(board, task_id, action.version)
            records = self.stream.current(task.pins(), excerpt=32000)
            view = project_task(task, records)
            restricted = view["unavailable"]
            if restricted and op not in {"repair", "ignore", "cancel"}:
                raise HubStoreError(
                    "Evidence unavailable. Refresh and review remaining sources.", 409
                )
            if (task.manual in CLOSED or view["status"] in CLOSED) and op not in {
                "reopen",
                "repair",
                "ignore",
            }:
                raise HubStoreError("Closed task. Reopen it explicitly.", 409)
            if (
                op in {"merge", "split", "reopen", "confirm", "repair", "wait", "done", "reject"}
                and task.busy()
            ):
                raise HubStoreError("Check dispatch receipt first", 409)
            if op in {"edit", "confirm", "reopen", "wait", "take", "repair"}:
                if op == "repair":
                    if not task.withheld or not task.signals or not verified(task, records):
                        raise HubStoreError("No verified replacement evidence", 409)
                    task.withheld = []
                    task.withheld_lead = ""
                    task.edited = Edits()
                    task.needs_review = True
                _apply_edits(task, action.edits)
                if op in {"edit", "confirm"} and task.manual == "waiting" and task.edited.trigger == "":
                    task.manual = "open"
            if op == "take":
                task.manual = "taken"
                task.edited.owner = "self"
                _accept(task)
            elif op == "edit":
                if action.edits.owner and task.manual == "taken" and action.edits.owner != "self":
                    task.manual = "open"
            elif op == "wait":
                if not project_task(task, records)["trigger"]:
                    raise HubStoreError("Waiting condition required")
                task.manual = "waiting"
                _accept(task)
            elif op in {"done", "cancel", "ignore"}:
                task.manual = {"done": "done", "ignore": "ignored", "cancel": "cancelled"}[op]
                if op == "done":
                    attempt = next((a for a in reversed(task.attempts) if not a.superseded), None)
                    if attempt and attempt.status == "review":
                        watermark(conn, board, view["project"], evidence=attempt.premises)
                        if not result_view(self.stream, conn, attempt, task.id).get("artifact"):
                            raise HubStoreError("Result unavailable. Review again.", 409)
                        attempt.status = "approved"
            elif op == "reject":
                attempt = next((a for a in reversed(task.attempts) if not a.superseded), None)
                if not attempt or attempt.status != "review":
                    raise HubStoreError("No current result to return", 409)
                attempt.status = "rejected"
                task.manual = "open"
                _accept(task)
            elif op in {"reopen", "confirm"}:
                if op == "reopen":
                    task.manual = "open"
                    for a in task.attempts:
                        a.superseded = True
                if action.edits.owner == "agent" and task.manual in {"taken", "waiting"}:
                    task.manual = "open"
                _accept(task)
            elif op == "merge":
                if not action.other or action.other == task.id or action.other_version is None:
                    raise HubStoreError("Choose a different task and version")
                other = get_task(board, action.other, action.other_version)
                other_view = self.detail(other.id, task=other)
                if (
                    other.busy()
                    or other_view["unavailable"]
                    or other_view["status"] in CLOSED
                    or other_view["project"] != view["project"]
                ):
                    raise HubStoreError(
                        "Merge targets must be visible, open and in the same project", 409
                    )
                other.merged_slots = [s.slot for s in other.signals]
                task.signals.extend(other.signals)
                other.signals = []
                other.merged_into = task_id
                other.manual = "merged"
                other.touch("merged", task_id)
                task.needs_review = True
            elif op == "split":
                selected = set(action.slots)
                parts = [s for s in task.signals if s.slot in selected]
                if not parts or len(parts) != len(selected) or len(task.signals) == len(parts):
                    raise HubStoreError("Split requires a nonempty proper subset of the evidence")
                task.signals = [s for s in task.signals if s.slot not in selected]
                restored = next(
                    (
                        t
                        for t in board.tasks.values()
                        if t.merged_into == task.id and set(t.merged_slots) == selected
                    ),
                    None,
                )
                other = restored or Task()
                other.manual = "open"
                other.merged_into = ""
                other.merged_slots = []
                other.signals = parts
                other.needs_review = task.needs_review = True
                other.touch("split_from", task.id)
                board.tasks[other.id] = other
                result["other"] = other.id
            task.touch(op, action.other)
            result.update(id=task.id, version=task.version)
        return result


def agent_proposals(store: HubStore, values: list[dict[str, Any]]) -> dict[str, Any]:
    try:
        suggestions = [Suggestion.model_validate(v) for v in values]
    except ValidationError:
        raise HubStoreError("Invalid proposal schema", 400) from None
    return TodoBoard(store).submit(suggestions)
