"""Match a child process's claims to completed Hub batches in this process.

The random tag correlates one invocation. It never grants access. A standalone
Hub in another process (or a client without the header) cannot provide this
check. No identifiers, events or tags are persisted here.
"""
from __future__ import annotations

import os
import secrets
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

from .models import RawEventIn

HEADER = "X-Raw-Memory-Run"
_ENV = "RAW_MEMORY_CAPTURE_RUN"
_OUTCOMES = ("created", "updated", "existing", "deleted_skipped")
_LOCK = threading.Lock()
_ACTIVE: dict[str, _Observation] = {}


class _Observation:
    def __init__(self, root: Path, source: str, connector: str):
        self.scope = (os.path.realpath(root), source, connector)
        self.totals = dict.fromkeys((*_OUTCOMES, "submitted"), 0)
        self.invalid = False
        self.closed = False

    def result(self, receipt: Mapping[str, object]) -> str:
        if not self.closed:
            return "unobserved"
        if self.invalid:
            return "mismatch"
        if not self.totals["submitted"]:
            return "unobserved"
        if any(type(receipt.get(k)) is not int or receipt[k] != v for k, v in self.totals.items()):
            return "mismatch"
        return "matched"


@contextmanager
def observe_delivery(root: Path, source: str, connector: str, env: dict[str, str]) -> Iterator[_Observation]:
    run = secrets.token_hex(16)
    observation = _Observation(root, source, connector)
    with _LOCK:
        _ACTIVE[run] = observation
    env[_ENV] = run
    try:
        yield observation
    finally:
        env.pop(_ENV, None)
        with _LOCK:
            del _ACTIVE[run]
            observation.closed = True


def record_batch(run: str | None, root: Path, events: Sequence[RawEventIn], counts: Mapping[str, object]) -> None:
    """Only called *after* validation and commit. Never affect the provider's acknowledgement."""
    if not run or len(run) != 32:
        return
    with _LOCK:
        current = _ACTIVE.get(run)
    if current is None:
        return
    path, source, connector = current.scope
    try:
        outcomes = {k: counts.get(k) for k in _OUTCOMES}
        valid = (
            os.path.realpath(root) == path
            and all(e.source == source and e.provenance.connector == connector for e in events)
            and all(type(v) is int and v >= 0 for v in outcomes.values())
            and sum(outcomes.values()) == len(events)
        )
    except (OSError, ValueError, TypeError, AttributeError):
        valid = False
    with _LOCK:
        if _ACTIVE.get(run) is not current:
            return
        if not valid:
            current.invalid = True
            return
        current.totals["submitted"] += len(events)
        for k, v in outcomes.items():
            current.totals[k] += v
