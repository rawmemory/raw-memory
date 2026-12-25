"""Local archive imports and owner-only comparisons against independent evidence."""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from context_collectors.ai_chat.archive import MAX_UPLOAD_BYTES, parse_web_archive
from context_collectors.ai_chat.coverage import archive_coverage, parse_coverage_file
from context_collectors.ai_chat.web_capture import save_turns
from context_collectors.ai_chat.web_previews import read_preview
from context_hub.atomic_io import ensure_valid_tempdir
from context_hub.dream_runner import is_capture_privacy_paused
from context_hub.store import HubStore, HubStoreError


def install_ai_capture(router: APIRouter, store: HubStore, invalidate: Callable[[], None]) -> None:
    @router.get("/api/channels/ai_chat/preview/{event_id}/{position}")
    def thumbnail(request: Request, event_id: str, position: int) -> Response:
        # Reject cross-origin resource requests.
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
