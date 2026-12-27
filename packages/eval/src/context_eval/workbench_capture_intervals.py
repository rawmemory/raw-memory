"""Bounded observation windows for the owner, without content or inferred losses."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from typing import Any, NamedTuple

HISTORY_DAYS = 30
TITLE_THRESHOLD = 10
_LIMIT = 24
_PEERS = {"notification_message": "visible_message", "page_read": "page_visit"}


class _Bucket(NamedTuple):
    first: int
    last: int
    count: int


class CaptureIntervals:
    """Consume the active subset of the health queries, without another database scan."""

    def __init__(self) -> None:
        self._days: dict[tuple[str, str], dict[int, _Bucket]] = {}
        self._last_title: int | None = None
        self._blank: dict[str, Any] | None = None
        # Keep one extra to distinguish a complete result from a clipped history.
        self._titles: deque[dict[str, Any]] = deque(maxlen=_LIMIT + 1)

    def title(self, at: int, present: bool, denied: bool) -> None:
        """Consume in event order, with readable titles first at tied timestamps."""
        if present:
            if self._blank and self._blank["count"] >= TITLE_THRESHOLD:
                self._titles.append({**self._blank, "resumed_ms": at})
            self._blank = None
            self._last_title = at
            return
        if self._last_title == at:
            return
        if self._blank is None:
            self._blank = {
                "source": "window",
                "kind": "window_focus",
                "reason": "title_empty",
                "prior_good_ms": self._last_title,
                "start_ms": at,
                "count": 0,
                "resumed_ms": None,
            }
        self._blank["count"] += 1
        self._blank["last_ms"] = at
        if denied:
            self._blank["reason"] = "title_denied"
            self._blank.setdefault("first_denied_ms", at)

    def bucket(self, source: str, kind: str, day: int, first: int, last: int, count: int) -> None:
        if source == "other" or (kind not in _PEERS and kind not in _PEERS.values()):
            return
        by_day = self._days.setdefault((source, kind), {})
        # Different connector groups can roll up to the same registered source.
        if old := by_day.get(day):
            first, last, count = min(old.first, first), max(old.last, last), old.count + count
        by_day[day] = _Bucket(first, last, count)

    def _peers(self) -> Iterator[dict[str, Any]]:
        for (source, kind), target in self._days.items():
            if kind not in _PEERS or len(target) < 3:
                continue
            peer = self._days.get((source, _PEERS[kind]), {})
            # Only start after three earlier active target days. An idle day
            # ends a run even if no target evidence has returned yet.
            day = sorted(target)[2] + 1
            while day < HISTORY_DAYS:
                start = day
                while day in peer and day not in target:
                    day += 1
                if day - start >= 2:
                    yield {
                        "source": source,
                        "kind": kind,
                        "reason": "peer_only",
                        "start_ms": peer[start].first,
                        "last_ms": peer[day - 1].last,
                        "count": sum(peer[i].count for i in range(start, day)),
                        "resumed_ms": min(
                            (b.first for i, b in target.items() if i >= day), default=None
                        ),
                    }
                day += 1

    def report(self) -> dict[str, Any]:
        rows = list(self._titles)
        if self._blank and self._blank["count"] >= TITLE_THRESHOLD:
            rows.append(self._blank)
        rows.extend(self._peers())
        rows.sort(key=lambda r: (-r["last_ms"], -r["start_ms"], r["source"], r["kind"]))
        return {"intervals": rows[:_LIMIT], "intervals_truncated": len(rows) > _LIMIT}
