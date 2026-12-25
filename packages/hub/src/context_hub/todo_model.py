"""Local application state. Keep evidence handles and spans, not another corpus."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .atomic_io import atomic_write_text, backup_corrupt_file, exclusive_file_lock
from .models import new_ulid, now_ms
from .store import HubStoreError

Kind = Literal["commitment", "project", "recurring", "change"]
Owner = Literal["self", "agent", "other", "unknown"]
Event = Literal[
    "promise",
    "request",
    "schedule",
    "wait",
    "question",
    "proposal",
    "amend",
    "cancel",
    "delivery",
    "confirmed",
    "acknowledged",
    "decision",
]
FieldName = Literal["title", "next_step", "due", "trigger", "deliverable", "acceptance"]
Progress = Literal[
    "sent", "accepted", "running", "blocked", "unknown", "review", "rejected", "approved"
]
ACTIVE = frozenset({"sent", "accepted", "running", "unknown"})
CLOSED = frozenset({"done", "cancelled", "ignored", "merged"})
KINDS = ("commitment", "project", "recurring", "change")


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Pin(Record):
    id: str = Field(min_length=1, max_length=140)
    ref: str = Field(pattern="^[0-9a-f]{64}$")
    stamp: str = Field(pattern="^[0-9a-f]{64}$")


class Lead(Pin):
    """Unadjudicated reference. Never a deadline, an owner or authority to act."""

    at: int
    reason: Literal["long", "question", "report", "hold", "independent"]
    kind: Kind | None = None
    reply: Pin | None = None


class Signal(Pin):
    """Offsets are into the redacted, author-projected L0 evidence."""

    slot: str
    key: str
    at: int
    kind: Kind
    event: Event
    owner: Owner
    # Evidence for each field is an exact interval, not a generated paraphrase.
    spans: dict[FieldName, list[int]]
    quote: list[int]
    mode: Literal["rule", "proposal", "reviewed"] = "rule"
    tentative: bool = False
    facet: str = ""
    actor: str = ""
    speaker: str = ""
    project_key: str = ""
    calendar_anchor: str = ""
    loose: bool = False
    # Bind cross-source relationships to all premises cited by the reviewer.
    related: list[Pin] = Field(default_factory=list)
    contradictions: list[str] = Field(default_factory=list)
    outcome: Literal["", "response", "reported_delivery", "decision", "blocked"] = ""
    response_span: list[int] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_offsets(self):
        if self.outcome and (not self.related or not self.response_span):
            raise ValueError("Answer requires evidence")
        for pair in [
            self.quote,
            *self.spans.values(),
            *([self.response_span] if self.outcome else []),
        ]:
            if len(pair) != 2 or not 0 <= pair[0] < pair[1] <= 32000:
                raise ValueError("Invalid evidence range")
        return self


class Attempt(Record):
    dispatch: str
    pid: int
    version: int
    created: int
    target_id: str
    target_stamp: str
    host: str
    fresh: bool
    thread: str
    prompt_hash: str
    target_fingerprint: str
    cursor: str
    status: Progress = "sent"
    updated: int = Field(default_factory=now_ms)
    accepted: bool = False
    superseded: bool = False
    reason: str = ""
    artifact_id: str = ""
    artifact_hash: str = ""
    # Even superseded evidence must stay valid before rendering old deliverables.
    premises: dict[str, str] = Field(default_factory=dict)


class Action(Record):
    op: str
    at: int
    version: int
    ref: str = ""


class Edits(Record):
    title: str | None = Field(default=None, max_length=180)
    project: str | None = Field(default=None, max_length=120)
    owner: Owner | None = None
    due: str | None = Field(default=None, max_length=100)
    trigger: str | None = Field(default=None, max_length=180)
    deliverable: str | None = Field(default=None, max_length=240)
    next_step: str | None = Field(default=None, max_length=600)
    acceptance: str | None = Field(default=None, max_length=500)


class Task(Record):
    id: str = Field(default_factory=lambda: new_ulid("todo_"))
    version: int = 0
    changed: int = Field(default_factory=now_ms)
    signals: list[Signal] = Field(default_factory=list)
    # Withheld records are represented only by reference hashes. Do not undo a
    # cancellation or reinstall an old date when a later decision disappears.
    withheld: list[str] = Field(default_factory=list)
    # Losing an unconfirmed lead must not create a task. Once the last pin
    # is withdrawn its former classification cannot be inferred from text.
    withheld_lead: Literal["", "not_repeated", "report_only", "hold_only"] = ""
    manual: Literal["", "taken", "open", "done", "cancelled", "ignored", "merged", "waiting"] = ""
    edited: Edits = Field(default_factory=Edits)
    history: list[Action] = Field(default_factory=list)
    merged_into: str = ""
    merged_slots: list[str] = Field(default_factory=list)
    attempts: list[Attempt] = Field(default_factory=list)
    reviewed_through: int = 0
    reviewed_slots: list[str] = Field(default_factory=list)
    # A possible conflict is a pointer to a separate task, never a silent merge.
    unresolved: dict[str, str] = Field(default_factory=dict)
    acknowledged_changes: list[str] = Field(default_factory=list)
    # Explicitly accepted corrections and decisions take precedence over imports.
    needs_review: bool = False

    def touch(self, op: str, ref: str = "", *, invalidate: bool = True) -> None:
        self.version += 1
        self.changed = now_ms()
        self.history.append(Action(op=op, at=self.changed, version=self.version, ref=ref))
        if invalidate:
            for attempt in self.attempts:
                if attempt.status in ACTIVE or attempt.status == "review":
                    attempt.superseded = True

    def pins(self) -> dict[str, str]:
        return {p.id: p.stamp for s in self.signals for p in [s, *s.related]}

    def busy(self) -> bool:
        return any(a.status in ACTIVE for a in self.attempts)


class Batch(Record):
    at: int
    phase: str
    count: int = 0
    first_ms: int | None = None
    last_ms: int | None = None
    withdrawn: int = 0
    channels: dict[str, int] = Field(default_factory=dict)
    counts: dict[str, int] = Field(default_factory=dict)
    skipped: dict[str, int] = Field(default_factory=dict)
    checkpoint: str = ""


class Board(Record):
    schema_version: Literal[1]
    since_ms: int
    cursor: str | None = None
    more: bool = True
    as_of_ms: int = 0
    processed: int = 0
    totals: dict[str, int] = Field(default_factory=dict)
    batches: list[Batch] = Field(default_factory=list)
    tasks: dict[str, Task] = Field(default_factory=dict)
    # Rebuild or manual refresh never drops owner state. Track vanished evidence
    # until reaching the end of the replacement scan.
    missing: list[str] = Field(default_factory=list)
    gaps: dict[str, str] = Field(default_factory=dict)
    deferred: dict[str, Lead] = Field(default_factory=dict)
    generation: int = 0

    @model_validator(mode="after")
    def check_keys(self):
        seen = set()
        dispatches = set()
        for key, task in self.tasks.items():
            if (
                task.id != key
                or task.version < 1
                or task.merged_into
                and task.merged_into not in self.tasks
            ):
                raise ValueError("Invalid task identity")
            for a in task.attempts:
                if a.dispatch in dispatches or (a.status == "review" and not a.artifact_id):
                    raise ValueError("Invalid dispatch identity or missing receipt")
                dispatches.add(a.dispatch)
            for s in task.signals:
                if s.slot in seen:
                    raise ValueError("Conflicting signal identity")
                seen.add(s.slot)
        return self


class TransientBoard:
    """Single reader, one snapshot. Never persist handles, spans or a cursor."""

    def __init__(self, since_ms: int):
        self._board = Board(schema_version=1, since_ms=since_ms)

    def read(self) -> Board:
        return self._board

    @contextmanager
    def change(self) -> Iterator[Board]:
        next_state = self._board.model_copy(deep=True)
        yield next_state
        next_state.generation += 1
        self._board = Board.model_validate(next_state.model_dump(exclude_none=True))


class BoardFile:
    """One locked atomic transition for proposals, corrections and checkpoint."""

    def __init__(self, root: Path):
        self.folder = root / "todos"
        self.path = self.folder / "board.json"
        self.lock = self.folder / "board.lock"

    def _safe(self) -> None:
        if any(p.is_symlink() for p in (self.folder, self.path, self.lock)):
            raise HubStoreError("Unsafe task state path", 409)

    def read(self, *, backup_invalid: bool = True) -> Board:
        self._safe()
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return Board(schema_version=1, since_ms=max(0, now_ms() - 30 * 86400000))
        except OSError as exc:
            raise HubStoreError("Task state unavailable", 503) from exc
        try:
            board = Board.model_validate_json(raw)
            if not (set(Board.model_fields) - {"cursor", "deferred"}) <= board.model_fields_set:
                raise ValueError("Incomplete task state")
            return board
        except (ValidationError, ValueError, RecursionError):
            if backup_invalid:
                backup_corrupt_file(self.path)
            raise HubStoreError("Task state invalid. Recovery required.", 409) from None

    @contextmanager
    def change(self) -> Iterator[Board]:
        self._safe()
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with exclusive_file_lock(self.lock):
            os.chmod(self.lock, 0o600)
            board = self.read()
            yield board
            board.generation += 1
            encoded = board.model_dump_json(exclude_none=True)
            Board.model_validate_json(encoded)
            atomic_write_text(self.path, encoded + "\n", mode=0o600)
