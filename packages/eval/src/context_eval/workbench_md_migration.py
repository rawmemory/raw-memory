"""Explicit owner-only cutover from an existing SQLite library to Markdown files."""

from __future__ import annotations

import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from context_hub.md_memory import MarkdownConflictError, migrate_sqlite_to_markdown_memory
from context_hub.memory_layout import (
    is_markdown_memory_active,
    markdown_memory_unavailable,
    memory_root_dir,
    publishing_markdown_owner,
)
from context_hub.store import HubStore

_PREFIX = "/api/v2/md-memory/migration"
_MAX_AGE_SECONDS = 600


class _PreviewRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")


class _Confirmation(_PreviewRef):
    confirm: StrictBool
    allow_empty: StrictBool = False


@dataclass(frozen=True)
class _Preview:
    digest: str
    deadline: float
    database: tuple[int, int]
    target: tuple[int, int] | None
    empty: bool


def _blocked(code: str, status: int = 409) -> HTTPException:
    return HTTPException(status, {"code": code})


def _identity(path: Path) -> tuple[int, int]:
    record = path.lstat()
    return record.st_dev, record.st_ino


def _locations(store: HubStore, root: Path) -> tuple[tuple[int, int], tuple[int, int] | None]:
    db = root / "hub.sqlite3"
    if store.in_memory or store.read_only or Path(store.db_path) != db or db.is_symlink() or not db.is_file():
        raise _blocked("database_unavailable")
    target = memory_root_dir(root)
    if markdown_memory_unavailable(root):
        raise _blocked("memory_unavailable")
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise _blocked("folder_conflict")
    if target.is_dir() and any(target.iterdir()):
        raise _blocked("already_enabled" if is_markdown_memory_active(root) else "folder_conflict")
    return _identity(db), _identity(target) if target.exists() else None


def _inspect(store: HubStore) -> dict[str, Any]:
    return migrate_sqlite_to_markdown_memory(store, dry_run=True, preserve_card_ids=True)


def _publish(store: HubStore, root: Path, preview: _Preview) -> dict[str, Any]:
    locations = (preview.database, preview.target)
    if _locations(store, root) != locations:
        raise _blocked("preview_changed")
    # All expensive file creation and strict evidence lint happen in a private sibling.
    # No staging directory or lock is created inside the owner's destination.
    with tempfile.TemporaryDirectory(prefix=".memory-upgrade-", dir=root) as folder:
        stage = Path(folder) / "memory"
        result = migrate_sqlite_to_markdown_memory(store, output_dir=stage, preserve_card_ids=True)
        if result["plan_sha256"] != preview.digest:
            raise _blocked("preview_changed")
        if not result.get("ok") or not result.get("lint", {}).get("ok"):
            raise _blocked("verification_failed")

        # A reserved SQLite lock fences legacy writers, including those in other processes,
        # during the final fresh snapshot and rename. Never update or clone the original DB.
        uri = Path(store.db_path).absolute().as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5, isolation_level=None)) as fence:
            fence.execute("BEGIN IMMEDIATE")
            if _inspect(store)["plan_sha256"] != preview.digest or _locations(store, root) != locations:
                raise _blocked("preview_changed")
            try:
                # rename on one volume refuses a nonempty destination, including late owner edits.
                with publishing_markdown_owner(root, stage=stage):
                    stage.rename(memory_root_dir(root))
            except OSError:
                if memory_root_dir(root).exists() or memory_root_dir(root).is_symlink():
                    raise _blocked("folder_conflict") from None
                raise
        return result["counts"]


def register_memory_migration(router: APIRouter, *, store: HubStore, root: Path) -> None:
    pending: dict[str, _Preview] = {}
    guard = threading.Lock()

    @contextmanager
    def exclusive():
        if not guard.acquire(blocking=False):
            raise _blocked("busy")
        try:
            yield
        except HTTPException:
            raise
        except MarkdownConflictError:
            raise _blocked("ambiguous_records") from None
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise _blocked("busy") from None
            raise _blocked("database_unavailable") from None
        except OSError:
            raise _blocked("storage_unavailable") from None
        except Exception:
            # No SQL values, paths, evidence identifiers or exception text in the UI.
            raise _blocked("verification_failed") from None
        finally:
            guard.release()

    @router.post(_PREFIX + "/preview")
    def preview_migration() -> dict[str, Any]:
        with exclusive():
            database, target = _locations(store, root)
            result = _inspect(store)
            counts = result["counts"]
            if not counts["source_rows"]:
                raise _blocked("empty_library")
            key = secrets.token_urlsafe(24)
            now = time.monotonic()
            for old in list(pending):
                if pending[old].deadline <= now or len(pending) >= 16:
                    pending.pop(old)
            pending[key] = _Preview(
                result["plan_sha256"], now + _MAX_AGE_SECONDS, database, target, not counts["cards"],
            )
            return {"ok": True, "preview_id": key, "counts": counts}

    @router.post(_PREFIX + "/cancel")
    def cancel_migration(body: _PreviewRef) -> dict[str, Any]:
        with exclusive():
            pending.pop(body.preview_id, None)
            return {"ok": True}

    @router.post(_PREFIX + "/confirm")
    def confirm_migration(body: _Confirmation) -> dict[str, Any]:
        if not body.confirm:
            raise _blocked("confirmation_required", 400)
        with exclusive():
            preview = pending.pop(body.preview_id, None)
            if not preview or preview.deadline <= time.monotonic():
                raise _blocked("preview_expired")
            if preview.empty and not body.allow_empty:
                raise _blocked("empty_confirmation_required", 400)
            counts = _publish(store, root, preview)
            pending.clear()
            return {"ok": True, "enabled": True, "counts": counts}
