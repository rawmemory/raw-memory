"""Workbench FastAPI router for Main Feed Periodic Memory Diffs (REC-117 / REC-205).

Exposes Opt-out periodic Dream diff cards with one-line natural-language annotation,
one-click revert, and lightweight atomic daily review acknowledgment state
(`today_review_state.json`, zero SQLite migrations), cleanly decoupled from
Vault/Channel routers.
"""

from __future__ import annotations

import errno
import stat
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from context_hub.atomic_io import atomic_write_json, read_json_dict_safe
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

_REVIEW_STATE_FILENAME = "today_review_state.json"
_MAX_REVIEW_STATE_BYTES = 1 * 1024 * 1024  # 1 MiB
_MAX_ACK_IDS = 500
_REVIEW_STATE_LOCK = threading.Lock()


class FeedDiffAnnotateIn(BaseModel):
    annotation: str = Field(min_length=1, max_length=1000)


class FeedDiffAckIn(BaseModel):
    through_ms: int | None = Field(default=None, ge=0)
    ids: list[str] | None = Field(default=None, max_length=2000)
    reset: bool = False
    previous_through_ms: int | None = Field(default=None, ge=0)
    previous_ids: list[str] | None = Field(default=None, max_length=2000)


def _normalize_ack_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen: dict[str, None] = {}
    for item in raw:
        s = str(item or "").strip()
        if not s:
            continue
        if s in seen:
            del seen[s]
        seen[s] = None
    out = list(seen.keys())
    if len(out) > _MAX_ACK_IDS:
        out = out[-_MAX_ACK_IDS:]
    return out


def _review_state_path(store: HubStore) -> Path:
    return Path(store.data_dir) / _REVIEW_STATE_FILENAME


def _load_review_state(store: HubStore) -> dict[str, Any]:
    path = _review_state_path(store)
    raw, corrupt = read_json_dict_safe(path, max_bytes=_MAX_REVIEW_STATE_BYTES)
    if corrupt or not isinstance(raw, dict):
        return {"acknowledged_through_ms": 0, "acknowledged_ids": []}
    try:
        through_ms = max(0, int(raw.get("acknowledged_through_ms") or 0))
    except (TypeError, ValueError):
        through_ms = 0
    return {
        "acknowledged_through_ms": through_ms,
        "acknowledged_ids": _normalize_ack_ids(raw.get("acknowledged_ids")),
    }


def _save_review_state(
    store: HubStore,
    *,
    acknowledged_through_ms: int,
    acknowledged_ids: list[str],
) -> dict[str, Any]:
    state = {
        "acknowledged_through_ms": max(0, int(acknowledged_through_ms)),
        "acknowledged_ids": _normalize_ack_ids(acknowledged_ids),
    }
    path = _review_state_path(store)
    try:
        st = path.lstat()
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"Refusing symlinked review state file: {path}")
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular review state file: {path}")
    atomic_write_json(path, state, mode=0o600)
    return state


def build_feed_diffs_router(store: HubStore) -> APIRouter:
    router = APIRouter(tags=["feed-memory-diffs"])

    @router.get("/api/v1/feed/memory-diffs")
    def list_feed_memory_diffs(
        limit_batches: int = Query(default=10, ge=1, le=30),
        include_reverted: bool = Query(default=False),
    ) -> dict[str, Any]:
        data = store.list_dream_diffs(
            limit_batches=limit_batches,
            include_reverted=include_reverted,
        )
        with _REVIEW_STATE_LOCK:
            state = _load_review_state(store)
        ack_through_ms = int(state["acknowledged_through_ms"])
        ack_ids = list(state["acknowledged_ids"])
        ack_id_set = set(ack_ids)

        unread_count = 0
        for batch in data.get("batches") or []:
            for item in batch.get("items") or []:
                item_id = str(item.get("id") or "")
                item_ts = int(item.get("created_at") or 0)
                is_reverted = str(item.get("status") or "") == "reverted"
                is_ack = (item_id in ack_id_set) or (
                    ack_through_ms > 0 and item_ts <= ack_through_ms
                )
                item["reviewed"] = bool(is_ack or is_reverted)
                if not is_reverted and not is_ack:
                    unread_count += 1

        data["acknowledged_through_ms"] = ack_through_ms
        data["acknowledged_ids"] = ack_ids
        data["unread_count"] = unread_count
        return data

    @router.post("/api/v1/feed/memory-diffs/ack")
    def ack_feed_memory_diffs(
        body: FeedDiffAckIn | None = None,
    ) -> dict[str, Any]:
        req = body or FeedDiffAckIn()
        with _REVIEW_STATE_LOCK:
            prev = _load_review_state(store)
            prev_through = int(prev["acknowledged_through_ms"])
            prev_ids = list(prev["acknowledged_ids"])

            if req.reset:
                new_through = (
                    max(0, int(req.previous_through_ms))
                    if req.previous_through_ms is not None
                    else 0
                )
                new_ids = _normalize_ack_ids(req.previous_ids or [])
            else:
                new_through = prev_through
                incoming_ids = _normalize_ack_ids(req.ids or []) if req.ids is not None else []
                if req.through_ms is not None:
                    new_through = max(prev_through, int(req.through_ms))
                elif not incoming_ids:
                    new_through = max(prev_through, now_ms())
                new_ids = _normalize_ack_ids([*prev_ids, *incoming_ids])

            try:
                saved = _save_review_state(
                    store,
                    acknowledged_through_ms=new_through,
                    acknowledged_ids=new_ids,
                )
            except OSError as exc:
                if exc.errno in {errno.ELOOP, errno.EINVAL}:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                raise

        return {
            "ok": True,
            "acknowledged_through_ms": saved["acknowledged_through_ms"],
            "acknowledged_ids": saved["acknowledged_ids"],
            "previous_through_ms": prev_through,
            "previous_ids": prev_ids,
        }

    @router.post("/api/v1/feed/memory-diffs/{diff_id}/annotate")
    def annotate_feed_memory_diff(
        diff_id: str,
        body: FeedDiffAnnotateIn,
    ) -> dict[str, Any]:
        try:
            diff = store.annotate_dream_diff(diff_id, body.annotation)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None
        return {"ok": True, "diff": diff}

    @router.post("/api/v1/feed/memory-diffs/{diff_id}/revert")
    def revert_feed_memory_diff(diff_id: str) -> dict[str, Any]:
        try:
            return store.revert_dream_diff(diff_id)
        except HubStoreError as exc:
            raise HTTPException(status_code=exc.status, detail=str(exc)) from None

    return router
