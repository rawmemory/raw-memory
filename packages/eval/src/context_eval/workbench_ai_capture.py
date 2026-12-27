"""Owner-only local archive import and a write-only web AI extension channel."""

from __future__ import annotations

import re
import sqlite3
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from context_collectors.ai_chat.archive import MAX_UPLOAD_BYTES, parse_web_archive
from context_collectors.ai_chat.coverage import archive_coverage, parse_coverage_file
from context_collectors.ai_chat.web_capture import (
    WebObservation,
    check_site,
    save_turns,
    web_events,
)
from context_collectors.ai_chat.web_previews import read_preview
from context_collectors.registry import is_builtin_module_enabled
from context_hub.atomic_io import (
    atomic_write_json,
    backup_corrupt_file,
    ensure_valid_tempdir,
    read_json_dict_safe,
)
from context_hub.dream_runner import is_capture_privacy_paused
from context_hub.store import HubStore, HubStoreError

_ID = re.compile(r"[a-p]{32}")
_MAX_CAPTURE_BYTES = 2_000_000


class ExtensionChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    extension_id: str


def extension_approval_status(root: Path) -> str:
    """Check local approval without returning the extension ID or triggering a backup."""
    config, broken = read_json_dict_safe(root / "ai_web_capture.json", backup_invalid=False)
    if broken:
        return "unavailable"
    if config is None:
        return "unpaired"
    value = config.get("extension_id")
    if value == "":
        return "unpaired"
    return "approved" if isinstance(value, str) and _ID.fullmatch(value) else "unavailable"


def install_ai_capture(router: APIRouter, store: HubStore, invalidate: Callable[[], None]) -> None:
    policy = store.data_dir / "ai_web_capture.json"

    def approved_id() -> str:
        config, broken = read_json_dict_safe(policy)
        if not broken and config is None and not policy.exists():
            return ""
        if config is not None:
            value = config.get("extension_id")
            if isinstance(value, str) and (not value or _ID.fullmatch(value)):
                return value
            backup_corrupt_file(policy)
        raise HTTPException(503, "AI capture settings unavailable")

    @router.get("/api/channels/ai_chat/extension")
    def connection() -> dict:
        return {"extension_id": approved_id()}

    @router.post("/api/channels/ai_chat/extension")
    def configure(choice: ExtensionChoice) -> dict:
        # Owner UI only. This allowlist confers no read access or Vault grants.
        if choice.extension_id and not _ID.fullmatch(choice.extension_id):
            raise HTTPException(400, "Invalid extension ID")
        # An explicit owner write can repair a backed-up corrupt file.
        with suppress(HTTPException):
            approved_id()
        atomic_write_json(policy, choice.model_dump())
        return connection()

    def require_extension(request: Request) -> None:
        permitted = approved_id()
        if not permitted or request.headers.get("origin") != "chrome-extension://" + permitted:
            raise HTTPException(403, "AI extension approval required")
        if is_capture_privacy_paused(store.data_dir):
            raise HTTPException(423, "Capture paused")
        if not is_builtin_module_enabled(store.data_dir, "ai_chat"):
            raise HTTPException(403, "AI chat capture disabled")

    def deliver(request: Request, payload: bytes) -> dict:
        require_extension(request)
        try:
            observation = WebObservation.model_validate_json(payload)
            check_site(store, observation)
            latest = request.headers.get("x-rm-ai-last-observed")
            if latest is not None and not re.fullmatch(r"[1-9][0-9]{0,14}", latest):
                raise ValueError("Invalid observation time")
            previews: dict[str, bytes] = {}
            events = web_events(
                observation, previews=previews, last_observed=int(latest) if latest else None
            )
            if not events:
                raise HTTPException(422, "Empty AI observation")
            counts = save_turns(store, events, previews=previews)
        except HubStoreError as exc:
            raise HTTPException(exc.status, "AI observation rejected") from None
        except (ValueError, ValidationError, RecursionError):
            raise HTTPException(422, "Invalid AI observation") from None
        finally:
            invalidate()
        if counts.get("conflicts"):
            raise HTTPException(409, "Conflicting message identity")
        # History needs an aggregate gap signal, never individual stored IDs,
        # matches or per-message reasons. A duplicate is a successful receipt.
        retained = (
            sum(counts.get(k, 0) for k in ("created", "updated", "existing"))
            if observation.history
            else len(events)
        )
        return {
            "accepted": len(observation.turns),
            "filtered": len(observation.turns) - retained,
        }

    @router.get("/api/channels/ai_chat/preview/{event_id}/{position}")
    def thumbnail(request: Request, event_id: str, position: int) -> Response:
        # Keep the write-only extension and cross-site resource requests out.
        if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
            raise HTTPException(403)
        try:
            png = read_preview(store, event_id, position)
        except HubStoreError as exc:
            raise HTTPException(exc.status, "Image preview unavailable") from None
        return Response(
            png,
            media_type="image/png",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'none'",
            },
        )

    @router.post("/api/v2/ai-chat/capture")
    async def capture(request: Request) -> dict:
        require_extension(request)
        if request.headers.get("x-rm-ai") == "check":
            return {"ready": True}
        if (
            request.headers.get("content-type", "").split(";")[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415)
        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > _MAX_CAPTURE_BYTES:
                raise HTTPException(413)
            buf.extend(chunk)
        return await run_in_threadpool(deliver, request, bytes(buf))

    def process_file(path: Path, compare: bool) -> dict:
        try:
            result = parse_coverage_file(path) if compare else parse_web_archive(path)
        except (ValueError, OSError, RecursionError, OverflowError):
            raise HTTPException(
                422,
                "无法识别核对文件，请检查格式、重复项和文件大小。"
                if compare
                else "请使用官方 JSON、ZIP 或手动保存的对话 JSON。独立清单仅供核对。",
            ) from None
        if compare:
            try:
                return archive_coverage(store, result)
            except (sqlite3.Error, HubStoreError, OSError, ValueError, TypeError, KeyError):
                raise HTTPException(503, "无法读取本机网页记录，未进行核对。") from None
        try:
            counts = save_turns(store, result.events)
        except HubStoreError as exc:
            raise HTTPException(exc.status, "部分写入可能已完成，可以安全重试") from None
        finally:
            invalidate()
        return {
            "providers": result.providers,
            "files": result.files,
            "sessions": result.sessions,
            "turns": len(result.events),
            "warnings": dict(result.warnings),
            **counts,
        }

    async def read_archive(request: Request, *, compare: bool) -> dict:
        if not compare and is_capture_privacy_paused(store.data_dir):
            raise HTTPException(423, "采集已暂停，恢复后可重试导入。")
        if request.headers.get("content-type", "").split(";")[0] != "application/octet-stream":
            raise HTTPException(415)
        ensure_valid_tempdir()
        with tempfile.TemporaryDirectory(prefix="rm-ai-import-") as directory:
            path = Path(directory) / "conversations.json"
            size = 0
            with path.open("xb") as output:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, "归档超过 128 MiB")
                    output.write(chunk)
            return await run_in_threadpool(process_file, path, compare)

    @router.post("/api/channels/ai_chat/archive/coverage")
    async def compare_archive(request: Request) -> dict:
        return await read_archive(request, compare=True)

    @router.post("/api/channels/ai_chat/archive")
    async def upload(request: Request) -> dict:
        return await read_archive(request, compare=False)
