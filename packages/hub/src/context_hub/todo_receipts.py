"""Permission-bound text artifacts. Exit and acceptance are not completion."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .context_changes import digest
from .context_stream import RawContext
from .models import now_ms
from .privacy import detect_secrets, redact_sensitive_text
from .session_host import Receipt
from .store import HubStore, HubStoreError
from .todo_model import Attempt, Task
from .todo_routing import indexed_anchor

_CONNECTOR = "todo-result/v1"
_CLAIM = re.compile(
    r"^(?:done|completed|finished|success|ok|好(?:的|了)?|收到|(?:任务)?已?(?:经)?(?:完成|处理|交付|提交|成功)(?:了|完毕)?)[.。！!\s]*$",
    re.I,
)
_QUESTION = re.compile(r"问句|疑问句|question(?:\s+only)?\b", re.I)
_ENGLISH_QUESTION = re.compile(
    r"英[文语](?:的)?(?:一般|特殊)?(?:疑)?问句|\benglish\s+question\b|\bquestion\s+in\s+english\b",
    re.I,
)
_SINGLE = re.compile(r"只保留|一[句条个]|只要|仅[限返回]|只输出|\b(?:only|single|one)\b", re.I)


def validate(text: str, view: dict[str, Any]) -> str:
    if not text or _CLAIM.fullmatch(text):
        return "no_artifact"
    if len(text) > 16000 or detect_secrets(text) or "<raw_memory_todo_dispatch" in text:
        return "unsafe_artifact"
    if re.match(r"^(?:BLOCKED\b|无法继续|需要你先|未能完成)", text, re.I):
        return "needs_input"
    criteria = " ".join((view["next_step"], view["acceptance"]))
    if (
        _QUESTION.search(criteria)
        and _SINGLE.search(criteria)
        and (
            len(re.findall(r"[?？]", text)) != 1
            or not text.endswith(("?", "？"))
            or "\n" in text
            or re.match(r"^(?:\d+[.、)]|[-*] )", text)
            # Reject a wholly non-Latin answer to an explicitly English
            # question task. The owner still judges meaning and fluency.
            or (_ENGLISH_QUESTION.search(criteria) and not re.search(r"[A-Za-z]{2,}", text))
        )
    ):
        return "format_mismatch"
    return ""


def record_result(
    hub: HubStore, task: Task, attempt: Attempt, receipt: Receipt, view: dict[str, Any]
) -> None:
    """One immutable local-only receipt per dispatch. Never replace an old result."""
    if attempt.artifact_id or not receipt.artifact or not receipt.accepted:
        return
    text = receipt.artifact.strip()
    reason = validate(text, view)
    if reason:
        attempt.status = "blocked"
        attempt.reason = reason
    if reason in {"no_artifact", "unsafe_artifact"}:
        return
    safe = redact_sensitive_text(text)[0]
    with hub.batch_write(), hub._tx(False) as conn:
        row = conn.execute(
            """SELECT * FROM raw_events WHERE source='actions.local' AND connector=? AND source_id=?""",
            (_CONNECTOR, attempt.dispatch),
        ).fetchone()
        if row:
            if (
                row["deleted"]
                or row["privacy_tier"] != "local_only"
                or digest(hub._resolve_full_body(row)) != digest(safe)
                or json.loads(row["event_json"]).get("context", {}).get("todo_id") != task.id
            ):
                raise HubStoreError("Conflicting receipt", 409)
            rid = row["id"]
        else:
            result = hub.ingest_event(
                dict(
                    source="actions.local",
                    kind="task_receipt",
                    actor="automation",
                    t_start=now_ms(),
                    privacy={"tier": "local_only", "locked": True},
                    content={"title": "Task result", "text": safe},
                    context={
                        "todo_id": task.id,
                        "version": attempt.version,
                        "dispatch": attempt.dispatch,
                        "thread_id": receipt.thread,
                        "origin": "automation",
                        "status": attempt.status,
                    },
                    provenance={"connector": _CONNECTOR, "source_id": attempt.dispatch},
                )
            )
            rid = result["event"]["id"]
    attempt.artifact_id = rid
    attempt.artifact_hash = digest(safe)


def premises_current(stream: RawContext, conn: sqlite3.Connection, attempt: Attempt) -> bool:
    """An open target pin alone cannot authorize a restricted native history."""
    rows = stream.current(attempt.premises, excerpt=1)
    if len(rows) != len(attempt.premises):
        return False
    if attempt.fresh:
        return True
    row = rows.get(attempt.target_id)
    if not row:
        return False
    try:
        anchor, stamp = indexed_anchor(
            conn, row["project"], attempt.target_id, provider=attempt.host, connector=row["connector"],
        )
    except HubStoreError:
        return False
    return stamp == attempt.target_stamp and anchor.session == attempt.thread


def result_view(
    stream: RawContext, conn: sqlite3.Connection, attempt: Attempt, task_id: str
) -> dict[str, Any]:
    """Render only for the local owner while all input and output grants still hold."""
    result = attempt.model_dump(
        include={
            "dispatch",
            "version",
            "created",
            "updated",
            "accepted",
            "superseded",
            "host",
            "status",
            "reason",
            "fresh",
            "thread",
        }
    )
    if not premises_current(stream, conn, attempt):
        return {**result, "thread": "", "unavailable": True}
    if not attempt.artifact_id:
        return result
    row = conn.execute(
        """SELECT * FROM raw_events WHERE id=? AND source='actions.local'
           AND kind='task_receipt' AND connector=? AND source_id=? AND deleted=0
           AND privacy_tier='local_only' AND (valid_until IS NULL OR valid_until>?)""",
        (attempt.artifact_id, _CONNECTOR, attempt.dispatch, now_ms()),
    ).fetchone()
    if row:
        try:
            text = stream.store._resolve_full_body(row)
            ctx = json.loads(row["event_json"]).get("context", {})
            if (
                ctx.get("todo_id") == task_id
                and ctx.get("dispatch") == attempt.dispatch
                and ctx.get("thread_id") == attempt.thread
                and digest(text) == attempt.artifact_hash
            ):
                return {**result, "artifact_id": attempt.artifact_id, "artifact": text}
        except (ValueError, AttributeError, OSError):
            pass
    return {**result, "unavailable": True}
