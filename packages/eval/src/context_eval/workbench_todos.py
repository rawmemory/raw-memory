"""Same-origin owner UI. The Agent API deliberately has no dispatch endpoints."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from threading import Event, Lock
from typing import Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field, field_validator

from context_collectors.capture_audit import stop_comparison_on
from context_hub.agent_pause import paused
from context_hub.context_audit import report
from context_hub.context_brief import build_brief, read_citation
from context_hub.context_exchange import around, exchange
from context_hub.context_http import check_query
from context_hub.dream_runner import is_capture_privacy_paused
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_attention import recent_reviews
from context_hub.todo_board import Mutation, TodoBoard, get_task
from context_hub.todo_dispatch import Handoffs
from context_hub.todo_model import Lead, Pin, Record
from context_hub.todo_review import Review
from context_hub.todo_sources import Sources

from . import workbench_capture_alerts, workbench_capture_health
from . import workbench_capture_audit as capture
from .bundled_connectors import BUNDLED_SOURCE_LABELS
from .codex_resume import CodexResume
from .plugin_manager import PluginManager


class Scan(Record):
    restart: bool = False


class Flag(Record):
    quote: str = Field(default="", max_length=1200)


class Lookup(Record):
    query: str = Field(min_length=1, max_length=120)
    mine: bool = True
    cursor: str = Field(default="", max_length=4096)
    limit: int = Field(default=10, ge=1, le=25)


class ReviewScope(Record):
    project: str | None = Field(default=None, min_length=1, max_length=500)


class BriefScope(Record):
    project: str = Field(min_length=1, max_length=500)


class BriefCitation(Record):
    project: str | None = Field(default=None, min_length=1, max_length=500)
    id: str = Field(min_length=1, max_length=140)
    stamp: str = Field(pattern="^[0-9a-f]{64}$")
    offset: int = Field(default=0, ge=0)


class InspectSource(Record):
    pin: Pin
    offset: int = Field(default=0, ge=0)
    nearby: bool = False


class FlagSource(Flag):
    pin: Pin


class LeadSearch(Record):
    group: str = Field(default="", max_length=20)
    offset: int = Field(default=0, ge=0)
    query: str = Field(default="", max_length=120)
    project: str = Field(default="", max_length=500)
    kind: str = Field(default="", max_length=20)


class Select(Record):
    version: int
    handle: str = Field(min_length=1, max_length=140)


class Ticket(Record):
    token: str = Field(min_length=32, max_length=100)


class Confirm(Ticket):
    dispatch: str = Field(min_length=1, max_length=100)
    approved: bool

    @field_validator("approved")
    @classmethod
    def explicit_confirmation(cls, approved: bool) -> bool:
        if approved is not True:
            raise ValueError("Confirmation required")
        return approved


class Account(Record):
    version: int
    dispatch: str = Field(min_length=1, max_length=100)
    checked_by_owner: bool = False


def _local(request: Request, response: Response) -> Iterator[None]:
    client = request.client
    origin = request.headers.get("origin")
    expected = f"{request.url.scheme}://{request.headers.get('host', '')}"
    if (
        not client
        or client.host not in {"127.0.0.1", "::1", "localhost", "testclient"}
        or request.headers.get("x-raw-memory-workbench") != "todos"
        or (origin is not None and origin != expected)
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or request.headers.get("authorization")
        or (
            request.method != "GET"
            and (
                origin != expected
                or request.headers.get("content-type", "").split(";")[0].strip()
                != "application/json"
            )
        )
    ):
        raise HTTPException(403, "Open the list in the local Workbench")
    response.headers["Cache-Control"] = "no-store"
    if request.method == "POST":
        check_query(request)
    try:
        yield
    except HubStoreError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except OSError:
        raise HTTPException(503, "Task state unavailable") from None


def service(store: HubStore) -> Handoffs:
    return Handoffs(
        TodoBoard(store), CodexResume(workspaces=store.data_dir / "todos" / "workspaces")
    )


def build_todo_router(
    handoff: Handoffs, *, hints: tuple[Lead, ...] = (), source_checks: bool = False,
    plugins: PluginManager | None = None,
) -> APIRouter:
    api = APIRouter(prefix="/api/todos", dependencies=[Depends(_local)])
    todos = handoff.todos
    review = Review(todos, hints)
    sources = Sources(todos)
    audit_lock = Lock()

    @api.get("")
    def listing(request: Request, history: bool = False) -> dict[str, Any]:
        check_query(request, "history")
        return handoff.listing(history=history)

    def day_tasks(project: str | None = None) -> dict[str, Any]:
        # Entering Today must not run Handoffs.listing's interrupted-job
        # recovery or expose target sessions, private quotes or other projects.
        root = todos.hub.data_dir

        def blocked() -> bool:
            return paused(root) or is_capture_privacy_paused(root, read_only=True)

        if blocked():
            return {"paused": True, "items": []}
        board = todos.listing()
        visible = [
            item for item in board["items"]
            if item["owner"] == "self" and item["status"] == "self"
            and (project is None or item["project"] == project)
            and not any(item.get(k) for k in ("needs_review", "unavailable", "busy", "conflicts"))
            and item["evidence_count"] > 0
        ]
        visible.sort(key=lambda item: (item.get("due_ms") or float("inf"), -item["last_ms"]))
        columns = (
            "id", "version", "title", "owner", "status", "project", "due_ms", "due", "trigger",
            "evidence_count", "show_revision", "next_step", "last_ms",
        )
        if blocked():
            return {"paused": True, "items": []}
        return {
            "as_of_ms": board["as_of_ms"], "more": board["more"], "gaps": bool(board["gaps"]),
            "items": [{k: item[k] for k in columns} for item in visible[:5]],
        }

    @api.get("/day")
    def day(request: Request) -> dict[str, Any]:
        check_query(request)
        return day_tasks()

    @api.post("/day")
    def project_day(body: BriefScope) -> dict[str, Any]:
        return day_tasks(body.project)

    @api.post("/reviews")
    def reviews(body: ReviewScope) -> dict[str, Any]:
        return recent_reviews(todos, project=body.project, owner=True)

    @api.get("/brief")
    def brief(
        request: Request, project: str | None = Query(default=None, min_length=1, max_length=500),
    ) -> dict[str, Any]:
        check_query(request, "project")
        return build_brief(todos.hub, project=project, max_tokens=2000)

    @api.post("/brief")
    def project_brief(body: BriefScope) -> dict[str, Any]:
        # The project stays in the request body and out of URLs and logs.
        return build_brief(todos.hub, project=body.project, max_tokens=2000)

    @api.post("/brief/read")
    def brief_read(body: BriefCitation) -> dict[str, Any]:
        return read_citation(todos.hub, body.id, body.stamp, offset=body.offset, project=body.project)

    def coverage_labels(result: dict[str, Any]) -> dict[str, Any]:
        # Label only channels already returned for this scope. A connector
        # sharing just the namespace must retain its own identity.
        for row in result["channels"]:
            if label := BUNDLED_SOURCE_LABELS.get((row["connector"], row["source"])):
                row["source_label"] = label
        return result

    @api.get("/coverage")
    def coverage(request: Request) -> dict[str, Any]:
        check_query(request)
        result = coverage_labels(todos.stream.coverage(owner=True))
        return {**result, "capture_windows": capture.capture_windows(todos.hub, source_checks)}

    @api.post("/coverage")
    def project_coverage(body: BriefScope) -> dict[str, Any]:
        # Only the evidence visible in this project. No device-wide
        # collector activity, exclusions, batch metadata or audit controls.
        return coverage_labels(todos.stream.coverage(project=body.project))

    @api.get("/batches")
    def batches(request: Request, offset: int = 0, limit: int = 30) -> dict[str, Any]:
        check_query(request, "offset", "limit")
        if offset < 0 or not 1 <= limit <= 100:
            raise HTTPException(400, "Invalid batch range")
        board = todos.file.read()
        return {
            "items": [
                b.model_dump() for b in list(reversed(board.batches))[offset : offset + limit]
            ],
            "total": len(board.batches),
        }

    @api.post("/scan")
    def scan(body: Scan) -> dict[str, Any]:
        return todos.scan(pages=8, restart=body.restart)

    @api.get("/leads")
    def leads(request: Request, group: str = "", offset: int = 0, limit: int = 10) -> dict[str, Any]:
        check_query(request, "group", "offset", "limit")
        return review.page(group, offset, limit)

    @api.post("/leads/search")
    def search_leads(body: LeadSearch) -> dict[str, Any]:
        # Keep user search terms out of URLs, histories and access logs.
        return review.page(**body.model_dump())

    @api.get("/leads/{key}")
    def lead_detail(request: Request, key: str, offset: int = 0, answer: bool = False) -> dict[str, Any]:
        check_query(request, "offset", "answer")
        return review.detail(key, offset, answer)

    @api.post("/leads/{key}/flag")
    def flag(key: str, body: Flag) -> dict[str, Any]:
        return review.flag(key, body.quote)

    async def read_until_disconnect(
        request: Request, read: Callable[[Event], dict[str, Any]]
    ) -> dict[str, Any]:
        stopped = Event()

        async def listen(*, task_status: anyio.abc.TaskStatus[None]) -> None:
            # Both endpoints take no unconsumed request data. Wait for
            # disconnect without another timer, job ID or cancellation API.
            try:
                task_status.started()
                while (await request.receive())["type"] != "http.disconnect":
                    # A replayed body frame is not a disconnect. Do not spin
                    # on middleware that keeps returning the completed body.
                    await anyio.sleep(0.05)
            finally:
                stopped.set()

        def run() -> dict[str, Any] | None:
            # Keep ownership with the worker even if its awaiting task exits.
            if not audit_lock.acquire(blocking=False):
                return None
            try:
                return read(stopped)
            finally:
                audit_lock.release()

        async with anyio.create_task_group() as group:
            await group.start(listen)
            try:
                result = await anyio.to_thread.run_sync(run)
            finally:
                group.cancel_scope.cancel()
        if result is None:
            raise HTTPException(409, "audit_busy")
        return result

    alert_lock = Lock()

    @api.get("/sources/alerts")
    def source_alerts(request: Request) -> dict[str, int | bool]:
        check_query(request)
        if todos.hub.in_memory or not alert_lock.acquire(timeout=0.25):
            raise HTTPException(503, "Capture check unavailable")
        try:
            path = todos.hub.db_path
            installed = []
            if plugins and not is_capture_privacy_paused(path.parent, read_only=True):
                installed = plugins.list_capture_sources(read_only=True)
            return workbench_capture_alerts.summary(path, now_ms(), installed)
        except (sqlite3.Error, ValueError, TypeError, KeyError, OSError, AttributeError, OverflowError):
            raise HTTPException(503, "Capture check unavailable") from None
        finally:
            alert_lock.release()

    @api.get("/sources/health")
    async def source_health(request: Request) -> dict[str, Any]:
        check_query(request)

        def read(stopped: Event) -> dict[str, Any]:
            if todos.hub.in_memory:
                return {"unavailable": True}
            try:
                installed = plugins.list_capture_sources() if plugins else []
                data = workbench_capture_health.snapshot(
                    todos.hub.db_path, now_ms(), plugins=installed, stopped=stopped,
                )
                data["capture_windows"] = capture.capture_windows(todos.hub, source_checks)
                return data
            except (sqlite3.Error, ValueError, TypeError, IndexError, OSError):
                # Return no partial counters and no details about the local database.
                return {"unavailable": True}

        result = await read_until_disconnect(request, read)
        if result.get("unavailable"):
            raise HTTPException(503, "Snapshot unavailable")
        return result

    @api.post("/sources/audit")
    def audit_sources(body: Record) -> dict[str, Any]:
        # No caller-controlled path, arbitrary range, or background job.
        if not audit_lock.acquire(blocking=False):
            raise HTTPException(409, "audit_busy")
        try:
            if todos.hub.in_memory:
                return {"status": "unavailable", "capture_completeness": "unknown"}
            end = now_ms()
            return report(todos.hub.data_dir, max(0, end - 30 * 86400000), end)
        finally:
            audit_lock.release()

    @api.post("/sources/compare")
    async def compare_source(request: Request, body: capture.CompareSource) -> dict[str, Any]:
        if body.collector not in capture.capture_windows(todos.hub, source_checks):
            raise HTTPException(403, "Unavailable for this archive")

        def read(stopped: Event) -> dict[str, Any]:
            with stop_comparison_on(stopped):
                return capture.compare(todos.hub, body.collector, body.provider)

        return await read_until_disconnect(request, read)

    @api.post("/sources/search")
    def search_sources(body: Lookup) -> dict[str, Any]:
        return sources.search(**body.model_dump())

    @api.post("/sources/read")
    def read_source(body: InspectSource) -> dict[str, Any]:
        return sources.inspect(body.pin, body.nearby, body.offset)

    @api.post("/sources/flag")
    def flag_source(body: FlagSource) -> dict[str, Any]:
        return sources.flag(body.pin, body.quote)

    @api.get("/{task_id}")
    def detail(request: Request, task_id: str) -> dict[str, Any]:
        check_query(request)
        return handoff.detail(task_id)

    @api.get("/{task_id}/targets")
    def targets(request: Request, task_id: str, offset: int = 0) -> dict[str, Any]:
        check_query(request, "offset")
        return handoff.targets(task_id, offset)

    @api.get("/{task_id}/evidence")
    def evidence(
        request: Request,
        task_id: str,
        handle: str,
        stamp: str,
        offset: int = 0,
        paired: bool = False,
        nearby: bool = False,
    ) -> dict[str, Any]:
        check_query(request, "handle", "stamp", "offset", "paired", "nearby")
        if (paired and nearby) or ((paired or nearby) and offset):
            raise HTTPException(422, "Choose one evidence view. Only plain text supports an offset")
        task = get_task(todos.file.read(), task_id)
        if task.pins().get(handle) != stamp:
            raise HTTPException(409, "Evidence changed")
        if nearby:
            return around(todos.stream, handle, stamp, radius=4, excerpt=1200)
        if paired:
            return exchange(todos.stream, handle, stamp)
        return todos.stream.expand(handle, stamp=stamp, offset=offset)

    @api.post("/{task_id}/action")
    def action(task_id: str, body: Mutation) -> dict[str, Any]:
        return todos.mutate(task_id, body)

    @api.post("/{task_id}/preview")
    def preview(task_id: str, body: Select) -> dict[str, Any]:
        return handoff.preview(task_id, body.version, body.handle)

    @api.post("/{task_id}/discard")
    def discard(task_id: str, body: Ticket) -> dict[str, bool]:
        handoff.discard(task_id, body.token)
        return {"discarded": True}

    @api.post("/{task_id}/confirm")
    def confirm(task_id: str, body: Confirm) -> dict[str, Any]:
        return handoff.confirm(task_id, body.token, body.dispatch)

    @api.post("/{task_id}/reconcile")
    def reconcile(task_id: str, body: Account) -> dict[str, Any]:
        if body.checked_by_owner:
            return handoff.settle(task_id, body.dispatch, body.version)
        return handoff.reconcile(task_id, body.dispatch, body.version)

    return api
