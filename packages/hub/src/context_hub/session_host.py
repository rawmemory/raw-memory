"""Boundaries for a local, explicitly confirmed text-only session continuation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from .store import HubStoreError

Progress = Callable[[str, str], bool]


class Unavailable(HubStoreError):
    """Stable, non-sensitive reason a target could not be verified."""

    def __init__(self, reason: str):
        super().__init__(reason, 409)


@dataclass(frozen=True)
class Anchor:
    """Routing fields from the collector, never free-form client input."""

    provider: str
    connector: str
    session: str
    workspace: str
    device: str
    project: str
    origin: str
    child: bool = False


@dataclass(frozen=True)
class Target:
    anchor: Anchor
    fresh: bool
    fingerprint: str
    label: str

    @property
    def thread(self) -> str:
        return "" if self.fresh else self.anchor.session


@dataclass(frozen=True)
class Receipt:
    dispatch: str
    thread: str
    status: Literal["returned", "blocked", "unknown"]
    accepted: bool = False
    reason: str = ""
    artifact: str = ""


def marker(dispatch: str) -> str:
    return "<raw_memory_todo_dispatch id=" + dispatch + ">"


class SessionHost(Protocol):
    provider: str
    connector: str

    def new_anchor(self, project: str) -> Anchor: ...

    def prepare(self, anchor: Anchor, *, fresh: bool = False) -> Target: ...

    def deliver(
        self, target: Target, dispatch: str, prompt: str, progress: Progress
    ) -> Receipt: ...

    def reconcile(self, anchor: Anchor, dispatch: str, prompt_hash: str) -> Receipt: ...
