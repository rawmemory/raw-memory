"""Look beyond extracted tasks and optional proposals, without auto-assigning."""

from __future__ import annotations

from typing import Any

from .context_exchange import around
from .context_mentions import literal, mentions
from .store import HubStoreError
from .todo_board import TodoBoard
from .todo_model import Board, Pin, Task
from .todo_projection import unlisted
from .todo_review import _excerpt
from .todo_signals import Suggestion, content, propose


def _linked(board: Board, ref: str) -> list[Task]:
    return [
        task
        for task in board.tasks.values()
        if not task.merged_into
        and (
            ref in task.withheld
            or any(p.ref == ref for signal in task.signals for p in (signal, *signal.related))
        )
    ]


def _quotable(item: dict[str, Any]) -> bool:
    return (
        item["role"] in {"self", "agent", "other", "transcript"}
        and not item.get("tool_activity")
        and item["wire_role"] not in {"system", "tool", "developer"}
        and len(content(item)) >= 3
    )


class Sources:
    def __init__(self, todos: TodoBoard):
        self.todos = todos

    def search(self, query: str, mine: bool = True, cursor: str = "", limit: int = 10) -> dict:
        board = self.todos.file.read()
        if board.more:
            raise HubStoreError("inventory_incomplete", 409)
        page = mentions(
            self.todos.stream, query, mine=mine, cursor=cursor, since_ms=board.since_ms, limit=limit
        )
        rows = page.pop("items")
        current = self.todos.stream.current({x["id"]: x["stamp"] for x in rows}, excerpt=32000)
        pattern = literal(query.strip())
        items = []
        for row in rows:
            item = current.get(row["id"])
            if not item or item["ref"] != row["ref"]:
                page["unreadable"] += 1
                continue
            linked = _linked(board, row["ref"])
            shown = [t.id for t in linked if not unlisted(t)]
            quotable = (
                _quotable(item)
                and not shown
                and len(linked) <= 1
                and not any(t.withheld for t in linked)
            )
            authored = content(item)
            quote = _excerpt(authored, 225, pattern) if quotable else ""
            # Keep matches in a wrapper or a long tail separate from a quote
            # the user can actually add. Never substitute an unrelated prefix.
            if "text" in row["matches"] and not pattern.search(authored):
                quote = ""
            items.append(
                dict(
                    pin={k: row[k] for k in ("id", "ref", "stamp")},
                    at=item["t_start"],
                    source=item["source"],
                    role=item["role"],
                    project=item["project"],
                    inferred=item["project_inferred"],
                    matches=row["matches"],
                    excerpt=row["excerpt"],
                    offset=row["offset"],
                    title=item["title"] if "title" in row["matches"] else "",
                    nearby=bool(
                        item["source"] == "ai_chat"
                        and item["session_ref"]
                        and item["role"] in {"self", "agent"}
                    ),
                    quote=quote,
                    reuse=bool(quote and linked),
                    tasks=shown,
                )
            )
        return {**page, "items": items}

    def _current(self, board: Board, pin: Pin) -> dict:
        item = self.todos.stream.current({pin.id: pin.stamp}, excerpt=32000).get(pin.id)
        if not item or item["ref"] != pin.ref or item["t_start"] < board.since_ms:
            raise HubStoreError("Review evidence changed or unavailable", 409)
        return item

    def inspect(self, pin: Pin, nearby: bool = False, offset: int = 0) -> dict:
        board = self.todos.file.read()
        with self.todos.hub.read_snapshot():
            self._current(board, pin)
            if nearby:
                return around(self.todos.stream, pin.id, pin.stamp, radius=4, excerpt=1200)
            return self.todos.stream.expand(pin.id, stamp=pin.stamp, offset=offset)

    def flag(self, pin: Pin, quote: str) -> dict:
        self.todos._writable()
        with self.todos.file.change() as board, self.todos.hub.read_snapshot():
            item = self._current(board, pin)
            linked = _linked(board, pin.ref)
            if board.more or not _quotable(item) or len(linked) > 1:
                raise HubStoreError("Review changed", 409)
            signal = propose(
                item, Suggestion(evidence=pin, quote=quote, kind="project", event="proposal")
            )
            if linked:
                task = linked[0]
                if not unlisted(task) or self.todos.detail(task.id, task=task)["unavailable"]:
                    raise HubStoreError("Review changed", 409)
            else:
                task = Task(signals=[signal])
                board.tasks[task.id] = task
            task.manual = "open"
            task.needs_review = True
            task.touch("flagged")
            return {"id": task.id, "version": task.version}
