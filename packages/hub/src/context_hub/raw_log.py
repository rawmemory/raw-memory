"""L0 Immutable Append-Only Raw Event Archive (HPI-inspired replayable storage)."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

from .atomic_io import backup_corrupt_file
from .context_changes import digest

REVISION = "_raw_memory_revision"

_VALID_PRIVACY_TIERS: frozenset[str] = frozenset({"shareable", "redacted", "local_only"})


def native_key(event: dict[str, Any]) -> str:
    prov = event.get("provenance") or {}
    return digest(event.get("source"), prov.get("connector"), prov.get("source_id"))


class RawLog:
    """Append-only raw JSONL archive partitioned by UTC date and source channel.

    Together with `_tombstones.jsonl` (deletions) and `_privacy_overrides.jsonl`
    (privacy tier mutations), `raw/` is 100% file-authoritative so disposable L1
    retrieval caches (`hub.sqlite3`) can be rebuilt cleanly without losing any
    deletion or privacy restriction.
    """

    def __init__(self, root: Path, *, create: bool = True):
        self.root = Path(root)
        if create:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.tombstones_path = self.root / "_tombstones.jsonl"
        self.privacy_overrides_path = self.root / "_privacy_overrides.jsonl"

    def _bucket_path(self, source: str, t_start_ms: int) -> Path:
        dt = datetime.datetime.fromtimestamp(max(0, t_start_ms) / 1000.0, tz=datetime.UTC)
        safe_source = source.replace("/", "_").replace("..", "_")
        folder = self.root
        if folder.is_symlink():
            raise ValueError("Symlinked raw log root is forbidden")
        for component in (f"{dt.year:04d}", f"{dt.month:02d}", f"{dt.day:02d}"):
            folder /= component
            if folder.is_symlink():
                raise ValueError("Symlinked raw bucket is forbidden")
            folder.mkdir(exist_ok=True, mode=0o700)
        return folder / f"{safe_source}.jsonl"

    def append(self, event: dict[str, Any]) -> Path:
        path = self._bucket_path(event["source"], int(event["t_start"]))
        line = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        self._assert_safe_log_file(path, "event")
        self._append_line_0600(path, line)
        return path

    def _assert_safe_log_file(self, path: Path, label: str) -> None:
        if self.root.is_symlink():
            raise ValueError(f"Symlinked raw log root is forbidden: {self.root}")
        if path.is_symlink():
            raise ValueError(f"Symlinked {label} log is forbidden: {path}")

    def _append_line_0600(self, path: Path, line: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NONBLOCK", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Unsafe archive file")
            # A crashed append must not swallow the next valid event or
            # withdrawal by concatenating two records onto a single line.
            if info.st_size:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    raise ValueError("Incomplete archive tail")
            os.fchmod(fd, 0o600)
            fh = os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())

    def record_tombstone(self, event_id: str, deleted_at_ms: int) -> None:
        self._assert_safe_log_file(self.tombstones_path, "tombstones")
        entry = {"id": event_id, "deleted_at": int(deleted_at_ms)}
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._append_line_0600(self.tombstones_path, line)

    def record_privacy_override(
        self,
        event_id: str,
        privacy_tier: str,
        updated_at_ms: int,
        *,
        lock: bool | None = None,
    ) -> None:
        """Append a durable L0 privacy tier mutation so L1 rebuilds preserve all restrictions."""
        tier = str(privacy_tier or "").strip().lower()
        if tier not in _VALID_PRIVACY_TIERS:
            raise ValueError(f"Invalid privacy_tier for L0 override ledger: {privacy_tier!r}")
        if not isinstance(event_id, str) or not event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
        entry: dict[str, Any] = {
            "id": event_id.strip(),
            "tier": tier,
            "updated_at": int(updated_at_ms),
        }
        if lock is not None:
            entry["lock"] = bool(lock)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        self._append_line_0600(self.privacy_overrides_path, line)

    @staticmethod
    def _records(path: Path) -> Iterator[dict[str, Any]]:
        # Never commit a partial replay or silently forget a withdrawal.
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags)
        try:
            fh = os.fdopen(fd, "r", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            for number, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError as exc:
                    raise ValueError(f"Invalid JSON at {path.name}:{number}") from exc
                if (
                    not isinstance(record, dict)
                    or not isinstance(record.get("id"), str)
                    or not record["id"]
                ):
                    raise ValueError(f"Missing record ID at {path.name}:{number}")
                yield record

    def deleted_ids(self) -> set[str]:
        self._assert_safe_log_file(self.tombstones_path, "tombstones")
        if not self.tombstones_path.exists():
            return set()
        ids: set[str] = set()
        for record in self._records(self.tombstones_path):
            if type(record.get("deleted_at")) is not int:
                raise ValueError("Invalid deletion time in _tombstones.jsonl")
            ids.add(record["id"])
        return ids

    def privacy_overrides(self) -> dict[str, dict[str, Any]]:
        """Read latest durable privacy override per event ID (fail-closed on corruption)."""
        self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
        if not self.privacy_overrides_path.exists():
            return {}
        try:
            return self._read_privacy_overrides()
        except (ValueError, TypeError, RecursionError) as exc:
            backup_corrupt_file(self.privacy_overrides_path)
            raise ValueError(f"{exc}. Recovery stopped.") from exc

    def _read_privacy_overrides(self) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for record in self._records(self.privacy_overrides_path):
            tier = record.get("tier")
            updated_at = record.get("updated_at")
            if not isinstance(tier, str) or tier not in _VALID_PRIVACY_TIERS:
                raise ValueError("Invalid privacy tier in _privacy_overrides.jsonl")
            if type(updated_at) is not int:
                raise ValueError("Invalid updated_at time in _privacy_overrides.jsonl")
            lock_val = record.get("lock")
            if lock_val is not None and not isinstance(lock_val, bool):
                raise ValueError("Invalid lock flag in _privacy_overrides.jsonl")
            latest[record["id"]] = {
                "tier": tier,
                "updated_at": updated_at,
                "lock": lock_val,
            }
        if not latest:
            raise ValueError("Empty privacy override log")
        return latest

    def iter_events(self, *, tombstones: set[str] | None = None) -> Iterator[dict[str, Any]]:
        """Stream all non-tombstoned raw events in chronological file order for L1 rebuild."""
        if self.root.is_symlink():
            raise ValueError(f"Symlinked raw log root is forbidden: {self.root}")
        if tombstones is None:
            tombstones = self.deleted_ids()
        root_resolved = self.root.resolve()
        for path in sorted(self.root.rglob("*.jsonl")):
            if path.name.startswith("_"):
                continue
            if path.is_symlink() or not path.resolve().is_relative_to(root_resolved):
                raise ValueError(f"Symlinked or escaped raw log file is forbidden: {path}")
            for event in self._records(path):
                if event["id"] not in tombstones:
                    yield event

    def ordered_replay(
        self,
        conn: sqlite3.Connection,
        *,
        indexed: Callable[[sqlite3.Connection], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Replay editions in write order even after moving to another date bucket.

        A backwards reschedule puts the newest line in an earlier file. Use
        a disposable index of offsets and digests, never a second body store.
        Older logs lack edition numbers and use observation time then file order.
        """
        if self.root.is_symlink():
            raise ValueError(f"Symlinked raw log root is forbidden: {self.root}")
        root = self.root.resolve()

        def open_bucket(path: Path) -> BinaryIO:
            if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.is_file():
                raise ValueError(f"Symlinked or escaped raw log file is forbidden: {path}")
            return os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb")

        conn.execute("""CREATE TEMP TABLE replay_order(
            file INTEGER, offset INTEGER, hash BLOB, rev INTEGER, observed INTEGER,
            rid TEXT, identity TEXT, restricted INTEGER)""")
        paths = [p for p in sorted(self.root.rglob("*.jsonl")) if not p.name.startswith("_")]
        opened: dict[int, BinaryIO] = {}
        try:
            for index, path in enumerate(paths):
                with open_bucket(path) as fh:
                    n = 0
                    while True:
                        position = fh.tell()
                        line = fh.readline()
                        if not line:
                            break
                        n += 1
                        if not line.strip():
                            continue
                        try:
                            ev = json.loads(line)
                            if not isinstance(ev.get("id"), str) or not ev["id"]:
                                raise ValueError
                            extra = ev.get("provenance", {}).get("extra") or {}
                            rev = extra.get(REVISION, 0)
                            observed = ev.get("t_observed") or 0
                            if type(rev) is not int or rev < 0 or type(observed) is not int:
                                raise ValueError
                            privacy = ev.get("privacy") or {}
                            conn.execute(
                                "INSERT INTO replay_order VALUES(?,?,?,?,?,?,?,?)",
                                (
                                    index,
                                    position,
                                    hashlib.sha256(line).digest(),
                                    rev,
                                    observed,
                                    ev["id"],
                                    native_key(ev),
                                    privacy.get("tier") != "shareable",
                                ),
                            )
                        except (ValueError, TypeError, AttributeError, OverflowError) as exc:
                            raise ValueError(f"Invalid record at {path.name}:{n}") from exc
            if indexed:
                indexed(conn)
            for index, position, checksum in conn.execute(
                "SELECT file,offset,hash FROM replay_order ORDER BY rev,observed,rowid"
            ):
                if index not in opened:
                    if len(opened) >= 16:
                        opened.pop(next(iter(opened))).close()
                    opened[index] = open_bucket(paths[index])
                fh = opened[index]
                fh.seek(position)
                line = fh.readline()
                if hashlib.sha256(line).digest() != checksum:
                    raise ValueError("Archive changed during recovery")
                yield json.loads(line)
        finally:
            for fp in opened.values():
                fp.close()
            conn.execute("DROP TABLE temp.replay_order")
