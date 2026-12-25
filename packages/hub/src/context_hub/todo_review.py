"""Owner inspection of deferred evidence. Read and promote by exact pins only."""

from __future__ import annotations

import re
from collections import Counter
from itertools import batched
from typing import Any

from .context_changes import digest
from .store import HubStoreError
from .todo_board import TodoBoard
from .todo_model import Board, Lead, Pin, Task
from .todo_projection import unlisted
from .todo_signals import Suggestion, content, propose


def _key(lead: Lead) -> str:
    return digest(lead.model_dump())


def _excerpt(text: str, limit: int, pattern: re.Pattern[str] | None) -> str:
    """Keep the selected span verbatim so it can be flagged without retyping."""
    match = pattern.search(text) if pattern else None
    start = min(max(0, len(text) - limit), max(0, match.start() - 40)) if match else 0
    return text[start : start + limit]


def _queue(board: Board, suggestions: tuple[Lead, ...]) -> dict[str, tuple[Lead, str]]:
    used: set[str] = set()
    queue = {ref: (lead, "") for ref, lead in board.deferred.items()}
    for task in board.tasks.values():
        reason = unlisted(task)
        if not reason or task.withheld:
            used.update(p.ref for s in task.signals for p in (s, *s.related))
            used.update(task.withheld)
            continue
        for s in task.signals:
            lead = Lead(
                id=s.id,
                ref=s.ref,
                stamp=s.stamp,
                at=s.at,
                kind=s.kind,
                reason={"not_repeated": "question", "hold_only": "hold", "report_only": "report"}[reason],
                reply=s.related[0] if s.outcome else None,
            )
            queue[s.ref] = (lead, task.id)
    for lead in suggestions:
        if lead.reason != "independent" or lead.at < board.since_ms:
            continue
        previous = queue.get(lead.ref)
        # An optional second reader may rank an existing signal. It may not
        # replace a fresh local pin, attach another project or create authority.
        if previous:
            current, tid = previous
            if (current.id, current.stamp) == (lead.id, lead.stamp) and (
                not current.reply or current.reply == lead.reply
            ):
                queue[lead.ref] = (lead, tid)
        else:
            queue[lead.ref] = (lead, "")
    return {
        _key(v): (v, tid)
        for ref, (v, tid) in queue.items()
        if ref not in used and (not v.reply or v.reply.ref not in used)
    }


class Review:
    """No independent hints are enabled by default. Resolve again for each read."""

    def __init__(self, todos: TodoBoard, hints: tuple[Lead, ...] = ()):
        self.todos = todos
        self.hints = hints

    def _resolve(self, board: Board, leads: list[Lead]) -> dict:
        pins = {p.id: p.stamp for lead in leads for p in (lead, lead.reply) if p}
        records = self.todos.stream.current(pins, excerpt=32000)
        result = {}
        for lead in leads:
            item = records.get(lead.id)
            if (
                not item
                or item.get("tool_activity")
                or item["ref"] != lead.ref
                or item["stamp"] != lead.stamp
                or item["t_start"] != lead.at
                or lead.at < board.since_ms
            ):
                continue
            if lead.reply:
                p = lead.reply
                reply = records.get(p.id)
                if (
                    not reply
                    or reply.get("tool_activity")
                    or reply["ref"] != p.ref
                    or reply["stamp"] != p.stamp
                    or reply["project"] != item["project"]
                    or not item["session_ref"]
                    or reply["session_ref"] != item["session_ref"]
                    or reply["role"] != "agent"
                    or reply["t_start"] < item["t_start"]
                ):
                    continue
            result[_key(lead)] = (item, records.get(lead.reply.id) if lead.reply else None)
        return result

    def page(
        self,
        group: str = "",
        offset: int = 0,
        limit: int = 10,
        *,
        query: str = "",
        project: str = "",
        kind: str = "",
    ) -> dict[str, Any]:
        if (
            group not in {"", "question", "hold", "long", "report", "independent"}
            or kind not in {"", "commitment", "project", "recurring", "change"}
            or len(query) > 120
            or len(project) > 500
            or (project and not project.strip())
            or offset < 0
            or not 1 <= limit <= 25
        ):
            raise HubStoreError("Invalid review range")
        board = self.todos.file.read()
        queue = _queue(board, self.hints)
        candidates = [x for x, _ in queue.values() if not kind or x.kind == kind]
        query = query.strip()
        scope = self.todos.hub.project_resolver.resolve_scope(project)
        pattern = re.compile(re.escape(query), re.I) if query else None
        excluded = clipped = 0
        if scope or pattern:
            # Never save a separate search index of private or expired snippets.
            # Re-read the result page afterwards to catch mid-search revocations.
            matched = []
            for portion in batched(candidates, 80):
                docs = self._resolve(board, list(portion))
                excluded += len(portion) - len(docs)
                for lead in portion:
                    if _key(lead) not in docs:
                        continue
                    item, reply = docs[_key(lead)]
                    if scope and (
                        item["project"] != scope
                        or item["project_inferred"]
                        or (reply and reply["project_inferred"])
                    ):
                        continue
                    if pattern:
                        if any(x and x.get("next_offset") is not None for x in (item, reply)):
                            clipped += 1
                        if not any(
                            pattern.search(s)
                            for s in (
                                item["project"],
                                item["source"],
                                content(item),
                                content(reply) if reply else "",
                            )
                        ):
                            continue
                    matched.append(lead)
            candidates = matched
        counts = Counter(x.reason for x in candidates)
        rows = sorted(
            (x for x in candidates if not group or x.reason == group),
            key=lambda x: (x.at, x.ref),
            reverse=True,
        )
        batch = rows[offset : offset + limit]
        resolved = self._resolve(board, batch)
        items = []
        for lead in batch:
            key = _key(lead)
            if key not in resolved:
                continue
            item, reply = resolved[key]
            items.append(
                dict(
                    key=key,
                    source=item["source"],
                    role=item["role"],
                    project=item["project"],
                    reason=lead.reason,
                    at=lead.at,
                    kind=lead.kind,
                    text=_excerpt(content(item), 220, pattern),
                    answer=_excerpt(content(reply), 240, pattern) if reply else "",
                    partial=len(content(item)) > 220 or item.get("next_offset") is not None,
                )
            )
        return dict(
            counts=counts,
            total=len(rows),
            offset=offset,
            items=items,
            unavailable=len(batch) - len(items),
            excluded=excluded,
            clipped=clipped,
            content_is_untrusted_data=True,
        )

    def detail(self, key: str, offset: int = 0, answer: bool = False) -> dict[str, Any]:
        board = self.todos.file.read()
        pair = _queue(board, self.hints).get(key)
        with self.todos.hub.read_snapshot():
            if not pair or key not in self._resolve(board, [pair[0]]):
                raise HubStoreError("Review evidence changed or unavailable", 409)
            lead = pair[0]
            pin = lead.reply if answer else lead
            if not pin:
                raise HubStoreError("Evidence unavailable", 404)
            return self.todos.stream.expand(pin.id, stamp=pin.stamp, offset=offset)

    def flag(self, key: str, quote: str) -> dict[str, Any]:
        """A person can ask to verify a lead. This grants no execution rights."""
        self.todos._writable()
        with self.todos.file.change() as board, self.todos.hub.read_snapshot():
            pair = _queue(board, self.hints).get(key)
            if not pair:
                raise HubStoreError("Review changed", 409)
            lead, tid = pair
            docs = self._resolve(board, [lead])
            if key not in docs:
                raise HubStoreError("Review evidence changed or unavailable", 409)
            if tid:
                task = board.tasks[tid]
                if self.todos.detail(tid, task=task)["unavailable"]:
                    raise HubStoreError("Evidence unavailable", 409)
            else:
                item, _ = docs[key]
                signal = propose(
                    item,
                    Suggestion(
                        evidence=Pin(id=lead.id, stamp=lead.stamp, ref=lead.ref),
                        kind=lead.kind or "project",
                        event="proposal",
                        quote=quote,
                        supporting=[lead.reply] if lead.reply else [],
                    ),
                )
                task = Task(signals=[signal])
                board.tasks[task.id] = task
            task.manual = "open"
            task.needs_review = True
            task.touch("flagged")
            return {"id": task.id, "version": task.version}
