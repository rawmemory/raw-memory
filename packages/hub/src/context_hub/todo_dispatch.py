"""Confirm once, record before delivery, reconcile uncertainty without sending again."""

from __future__ import annotations

import os
import secrets
import sqlite3
import threading
from dataclasses import dataclass, replace
from typing import Any

from .context_changes import digest
from .models import new_ulid, now_ms
from .privacy import redact_sensitive_text
from .session_host import Receipt, SessionHost, Target, Unavailable
from .store import HubStoreError
from .todo_board import TodoBoard, get_task
from .todo_model import ACTIVE, Attempt, Board, Task
from .todo_receipts import premises_current, record_result, result_view
from .todo_routing import NEW, material, options, resolve, watermark

_PENDING = frozenset({"sent", "accepted", "running"})
_FLIGHTS: set[str] = set()
_LOCK = threading.RLock()


@dataclass(frozen=True)
class Preview:
    task_id: str
    version: int
    dispatch: str
    expires: int
    handle: str
    stamp: str
    fingerprint: str
    prompt_hash: str
    cursor: str


def _find(task: Task, dispatch: str) -> Attempt:
    for attempt in task.attempts:
        if attempt.dispatch == dispatch:
            return attempt
    raise Unavailable("unknown_dispatch")


def _alive(attempt: Attempt) -> bool:
    if attempt.pid == os.getpid():
        with _LOCK:
            return attempt.dispatch in _FLIGHTS
    if attempt.pid <= 0 or os.name != "posix":
        return False
    try:
        os.kill(attempt.pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _present(preview: Preview, status: str) -> dict[str, Any]:
    return {"id": preview.task_id, "dispatch": preview.dispatch, "status": status}


class Handoffs:
    def __init__(self, todos: TodoBoard, host: SessionHost):
        self.todos = todos
        self.hub = todos.hub
        self.host = host
        self.pending: dict[str, Preview] = {}

    def recover(self) -> None:
        """Mark abandoned reservations unknown. Never launch a worker on startup."""
        if self.hub.read_only or not self.todos.file.path.exists():
            return
        if not any(
            a.status in _PENDING and not _alive(a)
            for t in self.todos.file.read().tasks.values()
            for a in t.attempts
        ):
            return
        with self.todos.file.change() as board:
            for task in board.tasks.values():
                for a in task.attempts:
                    if a.status in _PENDING and not _alive(a):
                        a.status = "unknown"
                        a.pid = 0
                        a.reason = "interrupted"
                        a.updated = now_ms()
                        task.touch("unknown", a.dispatch, invalidate=False)

    def detail(self, task_id: str) -> dict[str, Any]:
        board = self.todos.file.read()
        task = get_task(board, task_id)
        with self.hub.read_snapshot() as conn:
            view = self.todos.detail(task.id, task=task)
            view["attempts"] = [
                result_view(self.todos.stream, conn, a, task.id) for a in task.attempts
            ]
            if board.more:
                view["can_dispatch"] = False
            view["targets"] = (
                options(conn, self.host, view) if view["can_dispatch"] else {"items": []}
            )
            return view

    def targets(self, task_id: str, offset: int = 0) -> dict[str, Any]:
        board = self.todos.file.read()
        if board.more:
            raise Unavailable("inventory_incomplete")
        task = get_task(board, task_id)
        with self.hub.read_snapshot() as conn:
            view = self.todos.detail(task_id, task=task)
            if not view["can_dispatch"]:
                raise Unavailable("not_assignable")
            return options(conn, self.host, view, offset=offset)

    def _check(
        self,
        board: Board,
        task: Task,
        dispatch: str,
        handle: str,
        *,
        reserved: bool = False,
        baseline: str = "",
    ) -> tuple[Target, str, str]:
        with self.hub.read_snapshot() as conn:
            view = self.todos.detail(task.id, task=task)
            if view["unavailable"] or (not reserved and not view["can_dispatch"]):
                raise Unavailable("not_assignable")
            project = view["project"]
            watermark(conn, board, project, baseline=baseline, evidence=task.pins())
            if any(
                x["project"] and x["project"] != project and not x["inferred"]
                for x in view["evidence"]
            ):
                raise Unavailable("wrong_project")
            anchor, stamp = resolve(conn, self.host, project, handle)
            if handle != NEW and any(
                a.dispatch != dispatch and a.thread == anchor.session and a.status in ACTIVE
                for t in board.tasks.values()
                for a in t.attempts
            ):
                raise Unavailable("thread_busy")
            target = self.host.prepare(anchor, fresh=handle == NEW)
            if target.fresh != (handle == NEW) or target.anchor != anchor:
                raise Unavailable("identity_mismatch")
            return target, stamp, material(dispatch, target, view)

    def preview(self, task_id: str, version: int, handle: str) -> dict[str, Any]:
        self.todos._writable()
        board = self.todos.file.read()
        task = get_task(board, task_id, version)
        dispatch = new_ulid("run_")
        target, stamp, prompt = self._check(board, task, dispatch, handle)
        now = now_ms()
        preview = Preview(
            task.id,
            version,
            dispatch,
            now + 180000,
            handle,
            stamp,
            target.fingerprint,
            digest(prompt),
            board.cursor or "",
        )
        nonce = secrets.token_urlsafe(32)
        with _LOCK:
            self.pending = {k: v for k, v in self.pending.items() if v.expires > now}
            if len(self.pending) >= 100:
                raise Unavailable("preview_limit")
            self.pending[nonce] = preview
        return {
            **_present(preview, "preview"),
            "version": version,
            "expires": preview.expires,
            "token": nonce,
            "target": {
                "project": target.anchor.project,
                "workspace": redact_sensitive_text(target.anchor.workspace)[0],
                "session_id": target.thread,
                "new": target.fresh,
                "host": target.label,
            },
            "material": prompt,
            "content_is_untrusted_data": True,
        }

    def discard(self, task_id: str, token: str) -> None:
        with _LOCK:
            item = self.pending.get(token)
            if item and item.task_id == task_id:
                self.pending.pop(token, None)

    def _verify(
        self, board: Board, task: Task, p: Preview, *, reserved: bool = False
    ) -> tuple[Target, str]:
        if p.expires <= now_ms():
            raise Unavailable("preview_expired")
        target, stamp, prompt = self._check(
            board, task, p.dispatch, p.handle, reserved=reserved, baseline=p.cursor
        )
        if (
            target.fingerprint != p.fingerprint
            or stamp != p.stamp
            or digest(prompt) != p.prompt_hash
        ):
            raise Unavailable("preview_changed")
        return target, prompt

    def confirm(
        self, task_id: str, token: str, dispatch: str, *, inline: bool = False
    ) -> dict[str, Any]:
        """Only the local owner's confirmation route may call this method."""
        self.todos._writable()
        with _LOCK:
            p = self.pending.get(token)
        if not p or task_id != p.task_id or dispatch != p.dispatch:
            raise Unavailable("preview_expired")
        reserved = False
        try:
            with self.todos.file.change() as board:
                task = get_task(board, task_id)
                for prior in task.attempts:
                    if prior.dispatch == dispatch:
                        return _present(p, prior.status)
                get_task(board, task_id, p.version)
                target, _ = self._verify(board, task, p)
                premises = task.pins()
                if p.stamp:
                    premises[p.handle] = p.stamp
                with _LOCK:
                    if self.pending.get(token) != p:
                        raise Unavailable("preview_expired")
                    _FLIGHTS.add(dispatch)
                    reserved = True
                task.attempts.append(
                    Attempt(
                        dispatch=dispatch,
                        version=task.version,
                        created=now_ms(),
                        pid=os.getpid(),
                        target_id=p.handle,
                        target_stamp=p.stamp,
                        target_fingerprint=p.fingerprint,
                        cursor=p.cursor,
                        host=self.host.provider,
                        fresh=target.fresh,
                        thread=target.thread,
                        prompt_hash=p.prompt_hash,
                        premises=premises,
                    )
                )
                task.touch("sent", dispatch, invalidate=False)
            if inline:
                self._work(p)
            else:
                thread = threading.Thread(
                    target=self._work, args=(p,), name="confirmed-todo", daemon=True
                )
                thread.start()
            return _present(p, "sent")
        except BaseException:
            if reserved:
                with _LOCK:
                    _FLIGHTS.discard(dispatch)
            self.discard(task_id, token)
            raise

    def _progress(self, p: Preview, status: str, thread: str) -> bool:
        with self.todos.file.change() as board:
            task = get_task(board, p.task_id)
            a = _find(task, p.dispatch)
            if a.superseded or (a.thread and a.thread != thread) or not thread:
                return False
            if (a.status, status) not in {("sent", "accepted"), ("accepted", "running")}:
                return False
            a.thread = thread
            a.status = status
            a.accepted = True
            a.updated = now_ms()
            task.touch(status, p.dispatch, invalidate=False)
            return True

    def _work(self, p: Preview) -> None:
        launched = False
        try:
            try:
                with self.todos.file.change() as board:
                    task = get_task(board, p.task_id, p.version + 1)
                    attempt = _find(task, p.dispatch)
                    if attempt.superseded or attempt.status != "sent":
                        raise Unavailable("task_changed")
                    target, prompt = self._verify(board, task, p, reserved=True)
                launched = True
                receipt = self.host.deliver(
                    target,
                    p.dispatch,
                    prompt,
                    lambda state, tid: self._progress(p, state, tid),
                )
                if receipt.dispatch != p.dispatch:
                    receipt = Receipt(p.dispatch, "", "unknown", reason="unverified_receipt")
            except Exception as exc:
                reason = (
                    str(exc)
                    if isinstance(exc, Unavailable)
                    else "interrupted"
                    if launched
                    else "task_changed"
                )
                receipt = Receipt(
                    p.dispatch, "", "unknown" if launched else "blocked", reason=reason
                )
            self._finish(p.task_id, receipt)
        finally:
            with _LOCK:
                _FLIGHTS.discard(p.dispatch)

    def _finish(self, task_id: str, receipt: Receipt, *, reconcile: bool = False) -> None:
        with self.todos.file.change() as board:
            task = get_task(board, task_id)
            a = _find(task, receipt.dispatch)
            if a.status not in _PENDING and not (reconcile and a.status == "unknown"):
                return
            if (a.thread and receipt.thread and a.thread != receipt.thread) or (
                receipt.status == "returned"
                and (
                    not receipt.accepted
                    or not receipt.thread
                    or not receipt.artifact
                    or (not a.accepted and not reconcile)
                )
            ):
                receipt = Receipt(a.dispatch, a.thread, "unknown", a.accepted, "unverified_receipt")
            a.status = "review" if receipt.status == "returned" else receipt.status
            a.pid = 0
            a.updated = now_ms()
            a.accepted = a.accepted or receipt.accepted
            a.thread = a.thread or receipt.thread
            a.reason = receipt.reason
            with self.hub.read_snapshot() as conn:
                view = self.todos.detail(task.id, task=task)
                if view["unavailable"] or not premises_current(self.todos.stream, conn, a):
                    a.superseded = True
                    a.reason = "evidence_changed"
                    if a.status == "review":
                        a.status = "blocked"
                else:
                    try:
                        watermark(conn, board, view["project"], baseline=a.cursor, evidence=a.premises)
                    except Unavailable:
                        a.superseded = True
                        task.needs_review = True
                        a.reason = "new_context"
            if a.status == "review" and a.reason != "evidence_changed":
                try:
                    record_result(self.hub, task, a, receipt, view)
                except (OSError, HubStoreError, ValueError, sqlite3.Error):
                    a.status = "unknown"
                    a.reason = "result_unavailable"
            task.touch(
                "historical_receipt" if a.superseded else a.status, a.dispatch, invalidate=False
            )

    def reconcile(self, task_id: str, dispatch: str, version: int) -> dict[str, Any]:
        """Read the original trace. There is deliberately no send path here."""
        self.todos._writable()
        task = get_task(self.todos.file.read(), task_id, version)
        a = _find(task, dispatch)
        if a.status != "unknown" or _alive(a) or not a.thread:
            raise Unavailable("no_receipt")
        with self.hub.read_snapshot() as conn:
            if len(self.todos.stream.current(a.premises, excerpt=1)) != len(a.premises):
                raise Unavailable("evidence_changed")
            view = self.todos.detail(task.id, task=task)
            anchor, stamp = resolve(conn, self.host, view["project"], a.target_id)
            if stamp != a.target_stamp or a.host != self.host.provider:
                raise Unavailable("target_unavailable")
            if a.fresh:
                # Verify the original isolated workspace before binding the
                # returned thread. Resumed logs change as new turns are added.
                target = self.host.prepare(anchor, fresh=True)
                if not target.fresh or target.anchor != anchor or target.fingerprint != a.target_fingerprint:
                    raise Unavailable("target_unavailable")
                anchor = replace(anchor, session=a.thread, origin="automation")
        receipt = self.host.reconcile(anchor, dispatch, a.prompt_hash)
        if receipt.dispatch != dispatch or receipt.thread != a.thread:
            raise Unavailable("unverified_receipt")
        self._finish(task.id, receipt, reconcile=True)
        return self.detail(task.id)

    def settle(self, task_id: str, dispatch: str, version: int) -> dict[str, Any]:
        """Owner checked the host independently and wants to release an unknown run."""
        self.todos._writable()
        with self.todos.file.change() as board:
            task = get_task(board, task_id, version)
            attempt = _find(task, dispatch)
            if attempt.status != "unknown" or _alive(attempt):
                raise Unavailable("no_receipt")
            attempt.status = "blocked"
            attempt.reason = "owner_stopped"
            attempt.superseded = True
            attempt.updated = now_ms()
            task.needs_review = True
            task.touch("owner_stopped", dispatch, invalidate=False)
        return self.detail(task_id)
