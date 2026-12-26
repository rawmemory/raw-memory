"""Resilient Collector Runtime: Checkpoints, Incremental JSONL Tailing, Spooling & Sinks.

Design goals:
- Incremental O(1) skip for unchanged files via `(inode, size, mtime_ns)`.
- Byte-offset newline-bounded tailing for append-only JSONL logs (never advances past
  a half-written trailing line, automatically recovers on file rotation/truncation).
- Safe read-only SQLite access with `SQLITE_BUSY` retry so host apps are never locked.
- Durable offline spool (`spool/<collector>.jsonl`) when HTTP Hub is temporarily down.
- Strict per-source error isolation and structured health telemetry into `collector_status`.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from typing import Any, Protocol

from context_hub.atomic_io import atomic_write_text, exclusive_file_lock
from context_hub.models import CollectorStatusIn, RawEventIn, now_ms
from context_hub.store import HubStore

from .registry import is_builtin_module_enabled


def _url_origin_tuple(url: str) -> tuple[str, str, int] | None:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    effective_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, host, effective_port


def is_loopback_url(url: str) -> bool:
    """Return True when `url` is an `http`/`https` URL targeting a local loopback host."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in {"localhost", "localhost."}:
        return True
    if ":" in host and "%" in host:
        # Handle RFC 6874 percent-encoded IPv6 zone IDs ([::1%25lo0]) while letting
        # ipaddress.ip_address reject empty or malformed zones ([::1%], [::1%a%b]).
        host = urllib.parse.unquote(host)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    return isinstance(ip, ipaddress.IPv6Address) and bool(
        ip.ipv4_mapped is not None and ip.ipv4_mapped.is_loopback
    )


class _LoopbackOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects off loopback or across origins when Authorization headers are present."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not is_loopback_url(resolved):
            raise urllib.error.HTTPError(
                resolved, code, "Refusing non-loopback redirect", headers, fp
            )
        if req.has_header("Authorization") and _url_origin_tuple(req.full_url) != _url_origin_tuple(
            resolved
        ):
            raise urllib.error.HTTPError(
                resolved, code, "Refusing cross-origin Authorization redirect", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _SafeExternalRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse non-HTTP(S) redirects and cross-origin Authorization leaks on external URLs."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if any(ch in resolved for ch in "\r\n\x00") or _url_origin_tuple(resolved) is None:
            raise urllib.error.HTTPError(
                resolved, code, "Refusing non-HTTP(S) redirect", headers, fp
            )
        if req.has_header("Authorization") and _url_origin_tuple(req.full_url) != _url_origin_tuple(
            resolved
        ):
            raise urllib.error.HTTPError(
                resolved, code, "Refusing cross-origin Authorization redirect", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_DIRECT_LOOPBACK_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _LoopbackOnlyRedirectHandler(),
)
_ORIG_URLOPEN = urllib.request.urlopen

MAX_HUB_HTTP_RESPONSE_BYTES: int = 8 * 1024 * 1024  # 8 MiB
MAX_SPOOL_BYTES: int = 32 * 1024 * 1024  # 32 MiB per collector offline spool
MAX_SPOOL_LINE_BYTES: int = 4 * 1024 * 1024  # 4 MiB per spooled event line
MIN_SPOOL_FREE_DISK_BYTES: int = 256 * 1024 * 1024  # 256 MiB free-disk floor before spool append
_SPOOL_DRAIN_BATCH_MAX_BYTES: int = 8 * 1024 * 1024  # 8 MiB per drained batch
_SPOOL_ATOMIC_HEADROOM_BYTES: int = 1024 * 1024  # 1 MiB headroom above remaining size for atomic swap
DEFAULT_JSONL_MAX_LINE_BYTES: int = 4 * 1024 * 1024  # 4 MiB per JSONL line
DEFAULT_JSONL_MAX_BATCH_BYTES: int = 32 * 1024 * 1024  # 32 MiB per incremental JSONL batch
_STREAM_CHUNK_BYTES: int = 65536


def _validate_http_url(url: str) -> str:
    """Validate that `url` is a well-formed `http://` or `https://` URL without control chars."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL must be a non-empty http:// or https:// string")
    if any(ch in url for ch in "\r\n\x00"):
        raise ValueError("URL contains forbidden control characters")
    if _url_origin_tuple(url) is None:
        raise ValueError("Only valid http:// and https:// URLs are allowed")
    return url


def read_bounded_response(
    resp: Any,
    *,
    max_bytes: int = MAX_HUB_HTTP_RESPONSE_BYTES,
    chunk_size: int = _STREAM_CHUNK_BYTES,
) -> bytes:
    """Read an HTTP response body in bounded chunks, aborting before OOM if `max_bytes` is exceeded."""
    limit = max(1, int(max_bytes))
    step = max(1, int(chunk_size))
    chunks: list[bytes] = []
    total = 0
    while True:
        to_read = min(step, limit - total + 1)
        try:
            chunk = resp.read(to_read)
        except TypeError:
            if total != 0:
                raise
            chunk = resp.read()
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise ValueError("Expected bytes from HTTP response stream") from None
            if len(chunk) > limit:
                raise ValueError(f"HTTP response exceeds maximum size ({limit} bytes)") from None
            return bytes(chunk)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            raise ValueError("Expected bytes from HTTP response stream")
        total += len(chunk)
        if total > limit:
            raise ValueError(f"HTTP response exceeds maximum size ({limit} bytes)")
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def open_loopback_aware(
    req_or_url: str | urllib.request.Request,
    *,
    timeout: float,
    loopback_only: bool = False,
) -> Any:
    """Validate HTTP(S) URLs, bypass proxies for loopback, and guard against unsafe redirects."""
    raw_url = (
        req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else req_or_url
    )
    _validate_http_url(raw_url)
    if is_loopback_url(raw_url):
        return _DIRECT_LOOPBACK_OPENER.open(req_or_url, timeout=timeout)
    if loopback_only:
        raise ValueError("Refusing non-loopback URL")
    if urllib.request.urlopen is _ORIG_URLOPEN:
        return urllib.request.build_opener(_SafeExternalRedirectHandler()).open(
            req_or_url, timeout=timeout
        )
    return urllib.request.urlopen(req_or_url, timeout=timeout)


def default_device_id() -> str:
    return os.environ.get("CONTEXT_HUB_DEVICE_ID") or socket.gethostname().split(".")[0] or "mac-local"


@dataclass
class SyncReport:
    collector: str
    source: str
    status: str = "ok"
    sources_scanned: int = 0
    sources_unchanged: int = 0
    events_emitted: int = 0
    created: int = 0
    existing: int = 0
    revoked: int = 0
    skipped_errors: int = 0
    spooled: int = 0
    spool_drained: int = 0
    duration_ms: int = 0
    watermark: str | None = None
    message: str = ""
    errors: list[str] = field(default_factory=list)
    error_frames: list[str] = field(default_factory=list)
    updated: int = 0
    deleted_skipped: int = 0

    @staticmethod
    def complete(receipt: Any, expected: int, *, allow_spool: bool = True) -> bool:
        """Advance cursors only on complete delivery or confirmed durable local custody."""
        if type(expected) is not int or expected < 0:
            return False
        if not isinstance(receipt, dict) or receipt.get("ok", True) is not True:
            return False
        if receipt.get("status", "ok") not in ("ok", "success"):
            return False
        if any(receipt.get(k) for k in ("error", "errors", "failed", "rejected", "dropped")):
            return False
        if not allow_spool and receipt.get("spooled"):
            return False
        for key in ("submitted", "accepted"):
            if key in receipt and (type(receipt[key]) is not int or receipt[key] != expected):
                return False
        counts = [receipt.get(k, 0) for k in ("created", "updated", "existing", "deleted_skipped", "spooled")]
        return all(type(n) is int and n >= 0 for n in counts) and sum(counts) == expected

    def record_batch(self, receipt: dict[str, int], expected: int) -> None:
        if not self.complete(receipt, expected):
            raise OSError("Incomplete collector batch receipt")
        self.events_emitted += expected
        self.add_receipt(receipt)

    def add_receipt(self, receipt: dict[str, int]) -> None:
        self.created += receipt.get("created", 0)
        self.updated += receipt.get("updated", 0)
        self.existing += receipt.get("existing", 0)
        self.deleted_skipped += receipt.get("deleted_skipped", 0)
        self.spooled += receipt.get("spooled", 0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "collector": self.collector,
            "source": self.source,
            "status": self.status,
            "sources_scanned": self.sources_scanned,
            "sources_unchanged": self.sources_unchanged,
            "events_emitted": self.events_emitted,
            "created": self.created,
            "updated": self.updated,
            "deleted_skipped": self.deleted_skipped,
            "existing": self.existing,
            "revoked": self.revoked,
            "skipped_errors": self.skipped_errors,
            "spooled": self.spooled,
            "spool_drained": self.spool_drained,
            "duration_ms": self.duration_ms,
            "watermark": self.watermark,
            "message": self.message,
            "errors": self.errors[:20],
        }


class CheckpointBackend(Protocol):
    def get(self, collector: str, source_key: str) -> dict[str, Any] | None: ...

    def put(
        self,
        collector: str,
        source_key: str,
        *,
        device_id: str = "",
        inode: int = 0,
        file_size: int = 0,
        mtime_ns: int = 0,
        byte_offset: int = 0,
        content_sha256: str = "",
        cursor: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


_CHECKPOINT_STATS_FAST_SQL = """
    SELECT source_key, device_id, inode, file_size, mtime_ns, byte_offset, content_sha256, updated_at,
           json_type(cursor_json, '$.boundary') IS NOT NULL,
           COALESCE(CAST(json_extract(cursor_json, '$.malformed') AS INTEGER), 0),
           CASE WHEN json_type(cursor_json, '$.revisions') = 'object' THEN 1 ELSE 0 END
    FROM collector_checkpoints
    WHERE collector = ?
"""

_CHECKPOINT_STATS_SAFE_SQL = """
    SELECT source_key, device_id, inode, file_size, mtime_ns, byte_offset, content_sha256, updated_at,
           CASE WHEN valid THEN json_type(cursor_json, '$.boundary') IS NOT NULL ELSE 0 END,
           CASE WHEN valid THEN COALESCE(CAST(json_extract(cursor_json, '$.malformed') AS INTEGER), 0) ELSE 0 END,
           CASE WHEN valid AND json_type(cursor_json, '$.revisions') = 'object' THEN 1 ELSE 0 END
    FROM (
        SELECT source_key, device_id, inode, file_size, mtime_ns, byte_offset, content_sha256, updated_at,
               cursor_json, json_valid(cursor_json) AS valid
        FROM collector_checkpoints
        WHERE collector = ?
    )
"""


def _query_checkpoint_stats(conn: sqlite3.Connection, collector: str) -> dict[str, dict[str, Any]]:
    """Fetch scalar stat columns + lightweight SQL JSON flags without transferring `cursor_json`."""
    cur = conn.cursor()
    cur.row_factory = None
    try:
        try:
            rows = cur.execute(_CHECKPOINT_STATS_FAST_SQL, (collector,)).fetchall()
        except sqlite3.OperationalError:
            rows = cur.execute(_CHECKPOINT_STATS_SAFE_SQL, (collector,)).fetchall()
    finally:
        cur.close()
    return {
        row[0]: {
            "source_key": row[0],
            "device_id": row[1],
            "inode": row[2],
            "file_size": row[3],
            "mtime_ns": row[4],
            "byte_offset": row[5],
            "content_sha256": row[6],
            "updated_at": row[7],
            "has_boundary": bool(row[8]),
            "malformed": int(row[9] or 0),
            "has_revisions": bool(row[10]),
        }
        for row in rows
    }


def _stats_from_full_checkpoints(full: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for source_key, cp in full.items():
        cursor = cp.get("cursor")
        has_boundary = isinstance(cursor, dict) and "boundary" in cursor
        malformed = int((cursor.get("malformed") if isinstance(cursor, dict) else 0) or 0)
        has_revisions = isinstance(cursor.get("revisions"), dict) if isinstance(cursor, dict) else False
        out[source_key] = {
            "source_key": source_key,
            "device_id": str(cp.get("device_id") or ""),
            "inode": int(cp.get("inode") or 0),
            "file_size": int(cp.get("file_size") or 0),
            "mtime_ns": int(cp.get("mtime_ns") or 0),
            "byte_offset": int(cp.get("byte_offset") or 0),
            "content_sha256": str(cp.get("content_sha256") or ""),
            "updated_at": int(cp.get("updated_at") or 0),
            "has_boundary": has_boundary,
            "malformed": malformed,
            "has_revisions": has_revisions,
        }
    return out


class HubCheckpointStore:
    """Stores collector checkpoints directly inside `HubStore`'s WAL SQLite DB."""

    def __init__(self, store: HubStore):
        self.store = store

    def get(self, collector: str, source_key: str) -> dict[str, Any] | None:
        return self.store.get_collector_checkpoint(collector, source_key)

    def get_all(self, collector: str) -> dict[str, dict[str, Any]]:
        return {cp["source_key"]: cp for cp in self.store.list_collector_checkpoints(collector)}

    def get_all_stats(self, collector: str) -> dict[str, dict[str, Any]]:
        """Return lightweight stat columns & SQL JSON flags without transferring or parsing `cursor_json`."""
        try:
            with self.store._tx(False) as conn:
                return _query_checkpoint_stats(conn, collector)
        except sqlite3.OperationalError:
            return _stats_from_full_checkpoints(self.get_all(collector))

    def put(
        self,
        collector: str,
        source_key: str,
        *,
        device_id: str = "",
        inode: int = 0,
        file_size: int = 0,
        mtime_ns: int = 0,
        byte_offset: int = 0,
        content_sha256: str = "",
        cursor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.store.set_collector_checkpoint(
            collector,
            source_key,
            device_id=device_id,
            inode=inode,
            file_size=file_size,
            mtime_ns=mtime_ns,
            byte_offset=byte_offset,
            content_sha256=content_sha256,
            cursor=cursor,
        )

    def delete_many(self, collector: str, source_keys: list[str]) -> int:
        """Delete a bounded batch of checkpoints for `collector` without modifying `HubStore` schema."""
        if getattr(self.store, "read_only", False):
            return 0
        keys = [k for k in dict.fromkeys(source_keys) if isinstance(k, str) and k]
        if not keys:
            return 0
        deleted = 0
        with self.store._tx(True) as conn:
            for idx in range(0, len(keys), 200):
                chunk = keys[idx : idx + 200]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM collector_checkpoints WHERE collector=? AND source_key IN ({placeholders})",
                    [collector, *chunk],
                )
                if cur.rowcount and cur.rowcount > 0:
                    deleted += int(cur.rowcount)
        return deleted


class StandaloneCheckpointStore:
    """Standalone SQLite checkpoint store for remote/HTTP-mode collectors."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS collector_checkpoints (
                    collector TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    device_id TEXT NOT NULL DEFAULT '',
                    inode INTEGER NOT NULL DEFAULT 0,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    mtime_ns INTEGER NOT NULL DEFAULT 0,
                    byte_offset INTEGER NOT NULL DEFAULT 0,
                    content_sha256 TEXT NOT NULL DEFAULT '',
                    cursor_json TEXT NOT NULL DEFAULT '{}',
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY(collector, source_key)
                )"""
            )
        finally:
            conn.close()

    def get(self, collector: str, source_key: str) -> dict[str, Any] | None:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM collector_checkpoints WHERE collector=? AND source_key=?",
                (collector, source_key),
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["cursor"] = json.loads(out.pop("cursor_json") or "{}")
            return out
        finally:
            conn.close()

    def get_all(self, collector: str) -> dict[str, dict[str, Any]]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT * FROM collector_checkpoints WHERE collector=?",
                (collector,),
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for row in rows:
                item = dict(row)
                item["cursor"] = json.loads(item.pop("cursor_json") or "{}")
                out[item["source_key"]] = item
            return out
        finally:
            conn.close()

    def get_all_stats(self, collector: str) -> dict[str, dict[str, Any]]:
        """Return lightweight stat columns & SQL JSON flags without transferring or parsing `cursor_json`."""
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        try:
            return _query_checkpoint_stats(conn, collector)
        except sqlite3.OperationalError:
            return _stats_from_full_checkpoints(self.get_all(collector))
        finally:
            conn.close()

    def put(
        self,
        collector: str,
        source_key: str,
        *,
        device_id: str = "",
        inode: int = 0,
        file_size: int = 0,
        mtime_ns: int = 0,
        byte_offset: int = 0,
        content_sha256: str = "",
        cursor: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = now_ms()
        cursor_json = json.dumps(cursor or {}, ensure_ascii=False, sort_keys=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                """INSERT INTO collector_checkpoints
                   (collector, source_key, device_id, inode, file_size, mtime_ns,
                    byte_offset, content_sha256, cursor_json, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(collector, source_key) DO UPDATE SET
                     device_id=excluded.device_id,
                     inode=excluded.inode,
                     file_size=excluded.file_size,
                     mtime_ns=excluded.mtime_ns,
                     byte_offset=excluded.byte_offset,
                     content_sha256=excluded.content_sha256,
                     cursor_json=excluded.cursor_json,
                     updated_at=excluded.updated_at""",
                (
                    collector,
                    source_key,
                    device_id,
                    inode,
                    file_size,
                    mtime_ns,
                    byte_offset,
                    content_sha256,
                    cursor_json,
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM collector_checkpoints WHERE collector=? AND source_key=?",
                (collector, source_key),
            ).fetchone()
            out = dict(row)
            out["cursor"] = json.loads(out.pop("cursor_json") or "{}")
            return out
        finally:
            conn.close()

    def delete_many(self, collector: str, source_keys: list[str]) -> int:
        """Delete a bounded batch of checkpoints for `collector` from the standalone SQLite store."""
        keys = [k for k in dict.fromkeys(source_keys) if isinstance(k, str) and k]
        if not keys:
            return 0
        deleted = 0
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        try:
            for idx in range(0, len(keys), 200):
                chunk = keys[idx : idx + 200]
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"DELETE FROM collector_checkpoints WHERE collector=? AND source_key IN ({placeholders})",
                    [collector, *chunk],
                )
                if cur.rowcount and cur.rowcount > 0:
                    deleted += int(cur.rowcount)
            conn.commit()
            return deleted
        finally:
            conn.close()


class HubSink(Protocol):
    def emit_batch(self, collector: str, events: list[RawEventIn]) -> dict[str, int]: ...

    def revoke(self, source: str, connector: str, source_id: str) -> bool: ...

    def report_status(self, status_in: CollectorStatusIn) -> None: ...

    def drain_spool(self, collector: str) -> int: ...


class DirectHubSink:
    """In-process local sink writing directly into `HubStore` (zero HTTP overhead)."""

    def __init__(self, store: HubStore):
        self.store = store

    def emit_batch(self, collector: str, events: list[RawEventIn]) -> dict[str, int]:
        if not events:
            return {"created": 0, "updated": 0, "existing": 0, "deleted_skipped": 0, "spooled": 0}
        res = self.store.ingest_batch(events)
        if not SyncReport.complete(res, len(events), allow_spool=False):
            raise OSError("Incomplete local Hub receipt")
        return {
            "created": int(res.get("created", 0)),
            "updated": int(res.get("updated", 0)),
            "deleted_skipped": int(res.get("deleted_skipped", 0)),
            "existing": int(res.get("existing", 0)),
            "spooled": 0,
        }

    def revoke(self, source: str, connector: str, source_id: str) -> bool:
        res = self.store.delete_raw_by_source(source, connector, source_id)
        return bool(res.get("deleted"))

    def report_status(self, status_in: CollectorStatusIn) -> None:
        self.store.update_collector_status(status_in)

    def drain_spool(self, collector: str) -> int:
        return 0


class HttpHubSink:
    """HTTP sink pushing batches to a running Hub server with automatic offline spooling."""

    def __init__(
        self,
        hub_url: str,
        *,
        owner_token: str | None = None,
        spool_dir: Path | None = None,
        batch_size: int = 100,
        timeout_seconds: float = 15.0,
        max_spool_bytes: int | None = None,
        min_free_disk_bytes: int | None = None,
    ):
        self.hub_url = hub_url.rstrip("/")
        self.owner_token = owner_token
        self.spool_dir = spool_dir
        self.batch_size = max(1, min(batch_size, 500))
        self.timeout_seconds = timeout_seconds
        self._max_spool_bytes = (
            max(1, int(max_spool_bytes)) if max_spool_bytes is not None else None
        )
        self._min_free_disk_bytes = (
            max(0, int(min_free_disk_bytes)) if min_free_disk_bytes is not None else None
        )
        if self.spool_dir is not None:
            self.spool_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _effective_max_spool_bytes(self) -> int:
        return (
            self._max_spool_bytes
            if self._max_spool_bytes is not None
            else max(1, int(MAX_SPOOL_BYTES))
        )

    def _effective_min_free_disk_bytes(self) -> int:
        return (
            self._min_free_disk_bytes
            if self._min_free_disk_bytes is not None
            else max(0, int(MIN_SPOOL_FREE_DISK_BYTES))
        )

    def _request_json(self, method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.owner_token:
            headers["Authorization"] = f"Bearer {self.owner_token}"
        req = urllib.request.Request(
            f"{self.hub_url}{path}", data=body, headers=headers, method=method
        )
        with open_loopback_aware(req, timeout=self.timeout_seconds) as resp:
            raw = read_bounded_response(
                resp, max_bytes=MAX_HUB_HTTP_RESPONSE_BYTES
            ).decode("utf-8")
            return json.loads(raw) if raw else {}

    def _spool_path(self, collector: str) -> Path | None:
        if self.spool_dir is None:
            return None
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in collector)
        return self.spool_dir / f"{safe}.jsonl"

    @staticmethod
    def _has_queue_bytes(path: Path | None) -> bool:
        if path is None:
            return False
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Unsafe offline queue path")
        return st.st_size > 0

    def has_pending(self, collector: str, *, validate: bool = False) -> bool:
        with self._queue(collector) as path:
            if not self._has_queue_bytes(path):
                return False
            assert path is not None
            if validate:
                self._validate_queue_stream(path)
            return True

    @contextmanager
    def _queue(self, collector: str) -> Iterator[Path | None]:
        """Serialize drain/append across watcher and manual sync, including atomic replacement."""
        path = self._spool_path(collector)
        if path is None:
            yield None
            return
        with exclusive_file_lock(path.with_suffix(".lock")):
            if path.is_symlink():
                raise OSError("Unsafe offline queue path")
            yield path

    @staticmethod
    def _validate_queue_line(raw_line: bytes) -> str:
        if len(raw_line) > MAX_SPOOL_LINE_BYTES:
            raise ValueError("Invalid offline queue, original preserved")
        try:
            text = raw_line.rstrip(b"\n").decode("utf-8")
        except UnicodeError:
            raise ValueError("Invalid offline queue, original preserved") from None
        if not text.strip():
            return ""
        try:
            RawEventIn.model_validate_json(text)
        except ValueError:
            raise ValueError("Invalid offline queue, original preserved") from None
        return text

    @classmethod
    def _validate_queue_stream(cls, path: Path) -> int:
        """Stream-validate every line in `path` using O(1) RAM without modifying the file."""
        count = 0
        with _open_regular_readonly(path) as (fh, _st):
            while True:
                raw_line = fh.readline(MAX_SPOOL_LINE_BYTES + 1)
                if not raw_line:
                    break
                if len(raw_line) > MAX_SPOOL_LINE_BYTES:
                    raise ValueError("Invalid offline queue, original preserved")
                if cls._validate_queue_line(raw_line):
                    count += 1
        return count

    @classmethod
    def _validate_trailing_record(cls, path: Path) -> None:
        """Validate ONLY the final non-LF-terminated record in O(1) instead of reloading the spool."""
        with _open_regular_readonly(path) as (fh, st):
            size = st.st_size
            if size <= 0:
                return
            scan_bytes = min(size, MAX_SPOOL_LINE_BYTES + 1)
            fh.seek(size - scan_bytes)
            tail = fh.read(scan_bytes)
            nl_idx = tail.rfind(b"\n")
            if nl_idx >= 0:
                last_line = tail[nl_idx + 1 :]
            else:
                if scan_bytes < size:
                    raise ValueError("Invalid offline queue, original preserved")
                last_line = tail
            if last_line.strip():
                cls._validate_queue_line(last_line)

    @classmethod
    def _queued(cls, path: Path) -> list[str]:
        # U+2028 is valid inside a JSON string. Only LF separates records.
        lines: list[str] = []
        with _open_regular_readonly(path) as (fh, _st):
            while True:
                raw_line = fh.readline(MAX_SPOOL_LINE_BYTES + 1)
                if not raw_line:
                    break
                if len(raw_line) > MAX_SPOOL_LINE_BYTES:
                    raise ValueError("Invalid offline queue, original preserved")
                validated = cls._validate_queue_line(raw_line)
                if validated:
                    lines.append(validated)
        return lines

    def _append_queue(self, path: Path, events: list[RawEventIn]) -> None:
        # A valid last record without LF must not merge with the next JSON
        # object. A torn record is never silently overwritten or skipped.
        separator = False
        current_size = 0
        try:
            with _open_regular_readonly(path) as (old, st):
                current_size = st.st_size
                if current_size > 0:
                    old.seek(-1, os.SEEK_END)
                    separator = old.read(1) != b"\n"
        except FileNotFoundError:
            current_size = 0
            separator = False
        if separator:
            self._validate_trailing_record(path)

        serialized = "".join(
            json.dumps(ev.model_dump(exclude_none=True), ensure_ascii=False) + "\n"
            for ev in events
        )
        if separator:
            serialized = "\n" + serialized
        payload_bytes = serialized.encode("utf-8")

        max_spool = self._effective_max_spool_bytes()
        if current_size + len(payload_bytes) > max_spool:
            raise OSError(
                errno.ENOSPC,
                f"Offline spool exceeds maximum size ({max_spool} bytes)",
            )
        min_free = self._effective_min_free_disk_bytes()
        free_bytes = shutil.disk_usage(path.parent).free
        if free_bytes < min_free + len(payload_bytes):
            raise OSError(
                errno.ENOSPC,
                "Insufficient free disk space for offline spool",
            )

        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            st_out = os.fstat(fd)
            if not stat.S_ISREG(st_out.st_mode):
                raise OSError("Unsafe offline queue path")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "ab")
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise
        with fh:
            fh.write(payload_bytes)
            fh.flush()
            os.fsync(fh.fileno())

    @staticmethod
    def _clear_queue_file(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:
            pass
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("Unsafe offline queue path")
            os.ftruncate(fd, 0)
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _rewrite_queue_inplace(path: Path, data: bytes) -> None:
        """Shrink/overwrite `path` in place without allocating a 2x temp file on ENOSPC."""
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError("Unsafe offline queue path")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            os.lseek(fd, 0, os.SEEK_SET)
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(errno.EIO, "Short write during in-place spool compaction")
                written += n
            os.ftruncate(fd, len(data))
            os.fsync(fd)
        finally:
            os.close(fd)

    @classmethod
    def _compact_queue_prefix(cls, path: Path, consumed_offset: int) -> None:
        """Drop `[0:consumed_offset]` from `path`, falling back to 0-extra-byte in-place shift on ENOSPC."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Unsafe offline queue path")
        if consumed_offset <= 0:
            return
        if consumed_offset >= st.st_size:
            cls._clear_queue_file(path)
            return
        remaining = st.st_size - consumed_offset

        # Prefer crash-atomic temp-file swap when disk has clear headroom.
        use_atomic = False
        with suppress(OSError):
            use_atomic = shutil.disk_usage(path.parent).free >= (
                remaining + _SPOOL_ATOMIC_HEADROOM_BYTES
            )
        if use_atomic:
            tmp_path: Path | None = None
            try:
                tmp_fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
                )
                tmp_path = Path(tmp_name)
                try:
                    if hasattr(os, "fchmod"):
                        os.fchmod(tmp_fd, 0o600)
                    dst_fh = os.fdopen(tmp_fd, "wb")
                except BaseException:
                    with suppress(OSError):
                        os.close(tmp_fd)
                    raise
                with _open_regular_readonly(path) as (src_fh, _src_st), dst_fh:
                    src_fh.seek(consumed_offset)
                    while True:
                        chunk = src_fh.read(_STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    os.fsync(dst_fh.fileno())
                os.replace(tmp_path, path)
                tmp_path = None
                return
            except OSError as exc:
                if tmp_path is not None:
                    with suppress(OSError):
                        tmp_path.unlink(missing_ok=True)
                if exc.errno != errno.ENOSPC:
                    raise

        # Zero-extra-space in-place forward shift: read_pos >= write_pos so overlap is safe.
        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError("Unsafe offline queue path")
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            read_pos = consumed_offset
            write_pos = 0
            while read_pos < fst.st_size:
                os.lseek(fd, read_pos, os.SEEK_SET)
                buf = os.read(fd, _STREAM_CHUNK_BYTES)
                if not buf:
                    break
                os.lseek(fd, write_pos, os.SEEK_SET)
                view = memoryview(buf)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError(errno.EIO, "Short write during in-place spool compaction")
                    written += n
                read_pos += len(buf)
                write_pos += len(buf)
            os.ftruncate(fd, write_pos)
            os.fsync(fd)
        finally:
            os.close(fd)

    @classmethod
    def _replace_queue(cls, path: Path, lines: list[str]) -> None:
        if not lines:
            cls._clear_queue_file(path)
            return
        content = "\n".join(lines) + "\n"
        encoded = content.encode("utf-8")
        current_size = 0
        with suppress(OSError):
            st = os.lstat(path)
            if stat.S_ISREG(st.st_mode):
                current_size = st.st_size
        use_atomic = True
        with suppress(OSError):
            if (
                current_size >= len(encoded)
                and shutil.disk_usage(path.parent).free < len(encoded) + _SPOOL_ATOMIC_HEADROOM_BYTES
            ):
                use_atomic = False
        if use_atomic:
            try:
                atomic_write_text(path, content, mode=0o600)
                return
            except OSError as exc:
                if exc.errno != errno.ENOSPC or current_size < len(encoded):
                    raise
        cls._rewrite_queue_inplace(path, encoded)

    def _post_events(self, events: list[dict[str, Any]]) -> dict[str, int]:
        res = self._request_json("POST", "/api/v2/events/batch", {"events": events})
        if not isinstance(res, dict) or res.get("ok") is False:
            raise OSError("Invalid Hub receipt")
        if not SyncReport.complete(res, len(events), allow_spool=False):
            raise OSError("Incomplete Hub batch receipt")
        return {k: res.get(k, 0) for k in ("created", "updated", "existing", "deleted_skipped")}

    def drain_spool(self, collector: str) -> int:
        return self.replay_spool(collector)[0]

    def _stream_drain_queue(self, path: Path) -> int:
        """Stream-drain `path` in bounded batches with O(batch_size) RAM and ENOSPC-safe compaction."""
        drained = 0
        consumed_offset = 0
        eof_reached = False
        validation_error: ValueError | None = None

        with _open_regular_readonly(path) as (fh, st):
            if st.st_size <= 0:
                eof_reached = True
            else:
                while True:
                    batch_events: list[dict[str, Any]] = []
                    batch_bytes = 0
                    batch_end_offset = consumed_offset
                    hit_eof = False
                    while len(batch_events) < self.batch_size:
                        raw_line = fh.readline(MAX_SPOOL_LINE_BYTES + 1)
                        if not raw_line:
                            hit_eof = True
                            break
                        if len(raw_line) > MAX_SPOOL_LINE_BYTES:
                            validation_error = ValueError(
                                "Invalid offline queue, original preserved"
                            )
                            break
                        try:
                            validated = self._validate_queue_line(raw_line)
                        except ValueError as exc:
                            validation_error = exc
                            break
                        batch_end_offset += len(raw_line)
                        if not validated:
                            continue
                        batch_events.append(json.loads(validated))
                        batch_bytes += len(raw_line)
                        if batch_bytes >= _SPOOL_DRAIN_BATCH_MAX_BYTES:
                            break

                    if validation_error is not None:
                        break
                    if not batch_events:
                        if hit_eof:
                            consumed_offset = batch_end_offset
                            eof_reached = True
                        break
                    try:
                        self._post_events(batch_events)
                    except (OSError, ValueError, HTTPException):
                        break
                    drained += len(batch_events)
                    consumed_offset = batch_end_offset
                    if hit_eof:
                        eof_reached = True
                        break

        if eof_reached:
            self._clear_queue_file(path)
        elif consumed_offset > 0:
            self._compact_queue_prefix(path, consumed_offset)
        if validation_error is not None:
            raise validation_error
        return drained

    def replay_spool(
        self, collector: str, prepare: Callable[[], Callable[[dict[str, Any]], bool]] | None = None,
    ) -> tuple[int, int]:
        """Return accepted and withdrawn counts. Reconcile every queued ID under the lock."""
        with self._queue(collector) as path:
            if not self._has_queue_bytes(path):
                return 0, 0
            assert path is not None
            if prepare is None:
                return self._stream_drain_queue(path), 0
            lines = self._queued(path)
            revoked = 0
            is_current = prepare()
            # A crash may leave a durable queue but no checkpoint. There
            # may even have been a successful POST with a lost reply.
            # Keep the original until the Hub confirms each withdrawal.
            keep = []
            stale = set()
            for line in lines:
                event = json.loads(line)
                if is_current(event):
                    keep.append(line)
                else:
                    prov = event["provenance"]
                    stale.add((event["source"], prov["connector"], prov["source_id"]))
            for key in sorted(stale):
                revoked += int(self._post_withdrawal(*key))
            if stale:
                self._replace_queue(path, keep)
                lines = keep
            drained = 0
            for idx in range(0, len(lines), self.batch_size):
                chunk = [json.loads(line) for line in lines[idx : idx + self.batch_size]]
                try:
                    self._post_events(chunk)
                except (OSError, ValueError, HTTPException):
                    break
                drained += len(chunk)
            if drained or not lines:
                self._replace_queue(path, lines[drained:])
            return drained, revoked

    def emit_batch(self, collector: str, events: list[RawEventIn]) -> dict[str, int]:
        totals = {"created": 0, "updated": 0, "existing": 0, "deleted_skipped": 0, "spooled": 0}
        if not events:
            return totals
        with self._queue(collector) as path:
            for idx in range(0, len(events), self.batch_size):
                # Never deliver a correction ahead of its older offline edition.
                if not self._has_queue_bytes(path):
                    chunk = events[idx : idx + self.batch_size]
                    try:
                        counts = self._post_events([ev.model_dump(exclude_none=True) for ev in chunk])
                    except (OSError, ValueError, HTTPException):
                        if path is None:
                            raise
                    else:
                        for key, count in counts.items():
                            totals[key] += count
                        continue
                # A checkpoint may advance only after durable local custody.
                self._append_queue(path, events[idx:])
                totals["spooled"] = len(events) - idx
                break
        return totals

    def revoke(self, source: str, connector: str, source_id: str) -> bool:
        return bool(self.revoke_many(source, connector, [source_id]))

    def _post_withdrawal(self, source: str, connector: str, source_id: str) -> bool:
        res = self._request_json(
            "POST",
            "/api/v2/events/revoke",
            {"source": source, "connector": connector, "source_id": source_id},
        )
        if not isinstance(res, dict) or res.get("ok") is False or type(res.get("deleted")) is not bool:
            raise OSError("Invalid Hub withdrawal receipt")
        return res["deleted"]

    def revoke_many(self, source: str, connector: str, source_ids: list[str]) -> int:
        # Remove all local copies before the first network attempt. A failed
        # withdrawal leaves the source checkpoint in place for retry.
        ids = set(source_ids)
        with self._queue(connector) as path:
            if self._has_queue_bytes(path):
                assert path is not None
                lines = self._queued(path)
                keep = []
                for line in lines:
                    event = json.loads(line)
                    prov = event["provenance"]
                    if (
                        event.get("source") != source
                        or prov.get("connector") != connector
                        or prov.get("source_id") not in ids
                    ):
                        keep.append(line)
                if len(keep) != len(lines):
                    self._replace_queue(path, keep)
            return sum(self._post_withdrawal(source, connector, key) for key in source_ids)

    def report_status(self, status_in: CollectorStatusIn) -> None:
        with suppress(OSError, ValueError, HTTPException):
            self._request_json(
                "POST", "/api/v2/collectors/status", status_in.model_dump(exclude_none=True)
            )


# ----------------------------------------------------------------------
# File & SQLite Reliability Utilities
# ----------------------------------------------------------------------
@contextmanager
def open_readonly_sqlite(path: Path, *, retries: int = 3) -> Iterator[sqlite3.Connection]:
    """Open an external app's SQLite DB strictly read-only with transient busy backoff."""
    resolved = path.resolve(strict=True)
    uri = resolved.as_uri() + "?mode=ro"
    attempts = max(1, retries)
    for attempt in range(attempts):
        conn = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("BEGIN")
            # BEGIN is deferred. Establish a snapshot while a retry is safe.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            if attempt + 1 == attempts or not any(s in str(exc).lower() for s in ("locked", "busy")):
                raise
            time.sleep(0.15 * (attempt + 1))
            continue
        # A caller may already have emitted rows. Never re-enter its body.
        try:
            yield conn
        finally:
            conn.close()
        return


_ZSTD_WAIT_TIMEOUT_SECONDS = 10.0
_ZSTD_KILL_WAIT_TIMEOUT_SECONDS = 2.0


@contextmanager
def _open_regular_readonly(path: Path) -> Iterator[tuple[Any, os.stat_result]]:
    """Open a local regular file read-only without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular file: {path.name}")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    with fh:
        yield fh, st


@contextmanager
def open_maybe_zstd(
    path: Path,
    *,
    wait_timeout: float = _ZSTD_WAIT_TIMEOUT_SECONDS,
    kill_timeout: float = _ZSTD_KILL_WAIT_TIMEOUT_SECONDS,
    allow_early_close: bool = False,
) -> Iterator[Any]:
    if path.suffix not in {".zst", ".zstd"}:
        with _open_regular_readonly(path) as (fh, _st):
            yield fh
        return
    with _open_regular_readonly(path) as (src, _st):
        proc = subprocess.Popen(
            ["zstd", "-dc"], stdin=src, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        assert proc.stdout is not None
        try:
            yield proc.stdout
            if allow_early_close and proc.stdout.closed:
                return
            try:
                rc = proc.wait(timeout=wait_timeout)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired, OSError):
                    proc.wait(timeout=kill_timeout)
                raise
            if rc != 0:
                raise ValueError(f"Incomplete or invalid zstd stream: {path}")
        finally:
            with suppress(OSError):
                proc.stdout.close()
            if proc.poll() is None:
                with suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=kill_timeout)
                except subprocess.TimeoutExpired:
                    with suppress(OSError):
                        proc.kill()
                    with suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=kill_timeout)


@dataclass
class IncrementalJsonlBatch:
    records: list[tuple[int, dict[str, Any]]]
    next_offset: int
    next_line_no: int
    inode: int
    file_size: int
    mtime_ns: int
    unchanged: bool = False
    rotated: bool = False
    skipped_errors: int = 0
    batch_limit_reached: bool = False


def _discard_oversized_line(
    stream: Any,
    initial_bytes: int,
    *,
    discard_cap: int,
) -> tuple[int, bool, bool]:
    """Consume remainder of an oversized line in bounded chunks.

    Returns `(total_bytes, found_newline, exceeded_cap)`.
    """
    consumed = initial_bytes
    while consumed <= discard_cap:
        step = min(_STREAM_CHUNK_BYTES, discard_cap - consumed + 1)
        more = stream.readline(step)
        if not more:
            return consumed, False, False
        consumed += len(more)
        if more.endswith(b"\n"):
            return consumed, True, False
    return consumed, False, True


def read_incremental_jsonl(
    path: Path,
    checkpoint: dict[str, Any] | None = None,
    *,
    max_lines: int = 5000,
    max_line_bytes: int = DEFAULT_JSONL_MAX_LINE_BYTES,
    max_batch_bytes: int = DEFAULT_JSONL_MAX_BATCH_BYTES,
) -> IncrementalJsonlBatch:
    """Read only newly appended complete newline-terminated JSONL objects from `path`.

    Guarantees:
    - Refuses symlinks, FIFOs, and non-regular files (`O_NOFOLLOW | O_NONBLOCK` + `S_ISREG`).
    - O(1) stat skip if `(inode, size, mtime_ns)` match checkpoint.
    - Never advances past a partially written trailing line lacking `\\n`.
    - Enforces `max_lines`, `max_line_bytes`, and `max_batch_bytes` on both plain and `.zst`/`.zstd`.
    - Detects rotation/truncation (`inode` change or `size < byte_offset`) and cleanly
      re-reads from offset 0.
    - Isolates individual malformed or oversized JSON lines (`skipped_errors`) instead of aborting.
    """
    eff_max_lines = max(1, int(max_lines))
    eff_max_line_bytes = max(1, int(max_line_bytes))
    eff_max_batch_bytes = max(1, int(max_batch_bytes))
    oversized_discard_cap = max(eff_max_batch_bytes, eff_max_line_bytes * 4)

    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(errno.EINVAL, f"Refusing non-regular file: {path.name}")
    inode = st.st_ino
    size = st.st_size
    mtime_ns = st.st_mtime_ns

    cp_inode = int((checkpoint or {}).get("inode") or 0)
    cp_size = int((checkpoint or {}).get("file_size") or 0)
    cp_mtime = int((checkpoint or {}).get("mtime_ns") or 0)
    cp_offset = int((checkpoint or {}).get("byte_offset") or 0)
    cp_cursor = (checkpoint or {}).get("cursor") or {}
    cp_line_no = int(cp_cursor.get("line_no") or 0)

    if checkpoint and cp_inode == inode and cp_size == size and cp_mtime == mtime_ns and cp_offset == size:
        return IncrementalJsonlBatch(
            records=[],
            next_offset=cp_offset,
            next_line_no=cp_line_no,
            inode=inode,
            file_size=size,
            mtime_ns=mtime_ns,
            unchanged=True,
        )

    # Compressed files cannot seek by compressed byte offset cleanly; re-read on mtime/size change
    if path.suffix in {".zst", ".zstd"}:
        if checkpoint and cp_inode == inode and cp_size == size and cp_mtime == mtime_ns:
            return IncrementalJsonlBatch(
                records=[],
                next_offset=size,
                next_line_no=cp_line_no,
                inode=inode,
                file_size=size,
                mtime_ns=mtime_ns,
                unchanged=True,
            )
        records: list[tuple[int, dict[str, Any]]] = []
        skipped = 0
        line_no = 0
        bytes_read = 0
        batch_limit_reached = False
        with open_maybe_zstd(path, allow_early_close=True) as stream:
            while True:
                if len(records) >= eff_max_lines or bytes_read >= eff_max_batch_bytes:
                    batch_limit_reached = True
                    stream.close()
                    break
                raw_line = stream.readline(eff_max_line_bytes + 1)
                if not raw_line:
                    break
                if len(raw_line) > eff_max_line_bytes:
                    if raw_line.endswith(b"\n"):
                        consumed = len(raw_line)
                        exceeded_cap = False
                    else:
                        consumed, _found_nl, exceeded_cap = _discard_oversized_line(
                            stream,
                            len(raw_line),
                            discard_cap=max(1, eff_max_batch_bytes - bytes_read),
                        )
                    bytes_read += consumed
                    line_no += 1
                    skipped += 1
                    if exceeded_cap or bytes_read >= eff_max_batch_bytes:
                        batch_limit_reached = True
                        stream.close()
                        break
                    continue
                if (records or skipped) and bytes_read + len(raw_line) > eff_max_batch_bytes:
                    batch_limit_reached = True
                    stream.close()
                    break
                bytes_read += len(raw_line)
                line_no += 1
                if not raw_line.strip():
                    continue
                try:
                    obj = json.loads(raw_line)
                except (ValueError, UnicodeError):
                    skipped += 1
                    continue
                if isinstance(obj, dict):
                    records.append((line_no, obj))
        return IncrementalJsonlBatch(
            records=records,
            next_offset=size,
            next_line_no=line_no,
            inode=inode,
            file_size=size,
            mtime_ns=mtime_ns,
            unchanged=False,
            rotated=bool(checkpoint),
            skipped_errors=skipped,
            batch_limit_reached=batch_limit_reached,
        )

    records = []
    skipped = 0
    bytes_read = 0
    batch_limit_reached = False
    with _open_regular_readonly(path) as (fh, opened_st):
        inode = opened_st.st_ino
        size = opened_st.st_size
        mtime_ns = opened_st.st_mtime_ns
        rotated = False
        start_offset = cp_offset
        line_no = cp_line_no
        if not checkpoint or cp_inode != inode or size < cp_offset:
            rotated = bool(checkpoint)
            start_offset = 0
            line_no = 0
        cursor_offset = start_offset
        fh.seek(start_offset)
        while True:
            if len(records) >= eff_max_lines or bytes_read >= eff_max_batch_bytes:
                batch_limit_reached = cursor_offset < size
                break
            raw_line = fh.readline(eff_max_line_bytes + 1)
            if not raw_line:
                break
            if len(raw_line) > eff_max_line_bytes:
                if raw_line.endswith(b"\n"):
                    consumed = len(raw_line)
                    found_nl = True
                    exceeded_cap = False
                else:
                    consumed, found_nl, exceeded_cap = _discard_oversized_line(
                        fh,
                        len(raw_line),
                        discard_cap=oversized_discard_cap,
                    )
                if exceeded_cap:
                    raise ValueError(
                        f"JSONL line exceeds maximum size ({eff_max_line_bytes} bytes) without newline"
                    )
                if not found_nl:
                    # Guard against partial concurrent writes even on oversized trailing lines.
                    break
                cursor_offset += consumed
                bytes_read += consumed
                line_no += 1
                skipped += 1
                continue
            # Guard against partial concurrent writes: only commit complete newline-terminated lines
            if not raw_line.endswith(b"\n"):
                break
            if (records or skipped) and bytes_read + len(raw_line) > eff_max_batch_bytes:
                batch_limit_reached = True
                break
            cursor_offset += len(raw_line)
            bytes_read += len(raw_line)
            line_no += 1
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line)
            except (ValueError, UnicodeError):
                skipped += 1
                continue
            if isinstance(obj, dict):
                records.append((line_no, obj))

    return IncrementalJsonlBatch(
        records=records,
        next_offset=cursor_offset,
        next_line_no=line_no,
        inode=inode,
        file_size=size,
        mtime_ns=mtime_ns,
        unchanged=False,
        rotated=rotated,
        skipped_errors=skipped,
        batch_limit_reached=batch_limit_reached,
    )


class Collector(Protocol):
    name: str
    source: str

    def doctor(self) -> dict[str, Any]: ...

    def sync(self, sink: HubSink, checkpoints: CheckpointBackend) -> SyncReport: ...


_REPORT_STATUS_ERROR_LAST_LOG: dict[str, float] = {}
_REPORT_STATUS_ERROR_COOLDOWN_SECONDS = 300.0
WATCH_HISTORY_MAXLEN = 64


def run_collector(
    collector: Collector,
    sink: HubSink,
    checkpoints: CheckpointBackend,
    *,
    data_dir: Path | None = None,
) -> SyncReport:
    """Execute one collector pass with error isolation, built-in toggle gating, spool drain, and health telemetry."""
    eff_data_dir = data_dir if data_dir is not None else (getattr(sink.store, "data_dir", None) if isinstance(sink, DirectHubSink) else None)
    if eff_data_dir is not None and not is_builtin_module_enabled(eff_data_dir, collector.source):
        return SyncReport(
            collector=collector.name,
            source=collector.source,
            status="skipped",
            message="builtin_module_disabled",
        )
    started = time.perf_counter()
    drained = 0
    try:
        # A source with withdrawals must reconcile against its current snapshot
        # first. Otherwise reconnecting can publish already withdrawn events.
        reconcile = getattr(collector, "replay_validator", None) if isinstance(sink, HttpHubSink) else None
        if reconcile:
            pending = sink.has_pending(collector.name, validate=True)
        else:
            drained = sink.drain_spool(collector.name)
        report = collector.sync(sink, checkpoints)
        if reconcile and pending and report.status == "ok":
            drained, withdrawn = sink.replay_spool(collector.name, lambda: reconcile(checkpoints))
            report.revoked += withdrawn
            if withdrawn:
                report.message = f"{report.message}; offline withdrawals={withdrawn}".strip("; ")
        report.spool_drained = drained
        report.duration_ms = round((time.perf_counter() - started) * 1000)
        backlog = sink.has_pending(collector.name) if isinstance(sink, HttpHubSink) else report.spooled > 0
        if backlog and report.status in {"idle", "ok"}:
            report.status = "degraded"
            detail = f"spooled {report.spooled} events offline" if report.spooled else "offline delivery pending"
            report.message = f"{report.message}; {detail}".strip("; ")
    except Exception as exc:  # noqa: BLE001
        from context_hub.diagnostics_log import compact_traceback_frames

        report = SyncReport(
            collector=collector.name,
            source=collector.source,
            status="error",
            spool_drained=drained,
            duration_ms=round((time.perf_counter() - started) * 1000),
            message=f"{type(exc).__name__}: {exc}",
            errors=[f"{type(exc).__name__}: {exc}"],
            error_frames=compact_traceback_frames(exc, max_frames=16, scrub=True),
        )

    try:
        sink.report_status(
            CollectorStatusIn(
                collector=collector.name,
                source=collector.source,  # type: ignore[arg-type]
                status=report.status,  # type: ignore[arg-type]
                items_synced=report.created + report.updated,
                watermark=report.watermark,
                message=report.message or f"created={report.created}, updated={report.updated}, existing={report.existing}, errors={report.skipped_errors}",
            )
        )
    except Exception as exc:  # noqa: BLE001
        now_mono = time.monotonic()
        last_logged = _REPORT_STATUS_ERROR_LAST_LOG.get(collector.name)
        if last_logged is None or (now_mono - last_logged) >= _REPORT_STATUS_ERROR_COOLDOWN_SECONDS:
            _REPORT_STATUS_ERROR_LAST_LOG[collector.name] = now_mono
            with suppress(OSError):
                print(
                    f"[collector:{collector.name}] report_status skipped ({type(exc).__name__})",
                    file=sys.stderr,
                    flush=True,
                )
    return report


def is_privacy_paused(data_dir: Path) -> bool:
    """Return True when Raw Memory privacy pause is currently active via `<data_dir>/privacy_pause.json`."""
    from context_hub.dream_runner import is_capture_privacy_paused

    return is_capture_privacy_paused(data_dir)


def watch_collectors(
    collectors: list[Collector],
    sink: HubSink,
    checkpoints: CheckpointBackend,
    *,
    interval_seconds: float = 30.0,
    max_ticks: int | None = None,
    on_tick: Any = None,
    fast_tick_fn: Any = None,
    fast_interval_seconds: float = 3.0,
    pause_check: Any = None,
    data_dir: Path | None = None,
) -> list[list[SyncReport]]:
    """Run collectors in a resilient daemon loop with clean SIGINT/SIGTERM handling."""
    stop = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
    except ValueError:
        # Running inside a non-main thread (e.g. test harness)
        old_int = old_term = None

    # Bound in-memory tick history in continuous daemon mode (`max_ticks is None`) so
    # long-lived watchers never accumulate unbounded SyncReport/traceback objects in RAM.
    history: list[list[SyncReport]] | deque[list[SyncReport]] = (
        [] if max_ticks is not None else deque(maxlen=WATCH_HISTORY_MAXLEN)
    )
    ticks = 0
    fast_step = max(1.0, fast_interval_seconds)
    try:
        while not stop:
            paused = False
            if pause_check is not None:
                with suppress(Exception):
                    paused = bool(pause_check())
            if paused:
                tick_reports = [
                    SyncReport(
                        collector=col.name,
                        source=col.source,
                        status="skipped",
                        message="privacy_pause_active",
                    )
                    for col in collectors
                ]
            else:
                eff_data_dir = data_dir if data_dir is not None else (getattr(sink.store, "data_dir", None) if isinstance(sink, DirectHubSink) else None)
                tick_reports = []
                for col in collectors:
                    if eff_data_dir is not None and not is_builtin_module_enabled(eff_data_dir, col.source):
                        tick_reports.append(
                            SyncReport(
                                collector=col.name,
                                source=col.source,
                                status="skipped",
                                message="builtin_module_disabled",
                            )
                        )
                    else:
                        tick_reports.append(run_collector(col, sink, checkpoints, data_dir=eff_data_dir))
            history.append(tick_reports)
            ticks += 1
            if on_tick is not None:
                on_tick(tick_reports)
            if max_ticks is not None and ticks >= max_ticks:
                break
            now_mono = time.monotonic()
            deadline = now_mono + max(0.5, interval_seconds)
            next_fast = now_mono + fast_step
            while not stop and time.monotonic() < deadline:
                cur_mono = time.monotonic()
                if fast_tick_fn is not None and cur_mono >= next_fast:
                    fast_paused = False
                    if pause_check is not None:
                        with suppress(Exception):
                            fast_paused = bool(pause_check())
                    if not fast_paused:
                        with suppress(Exception):
                            fast_tick_fn()
                    next_fast = time.monotonic() + fast_step
                time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
    finally:
        if old_int is not None:
            signal.signal(signal.SIGINT, old_int)
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)
    return list(history)
