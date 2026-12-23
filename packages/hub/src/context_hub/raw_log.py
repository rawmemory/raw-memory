"""L0 Immutable Append-Only Raw Event Archive (HPI-inspired replayable storage)."""

from __future__ import annotations

import datetime
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

_VALID_PRIVACY_TIERS: frozenset[str] = frozenset({"shareable", "redacted", "local_only"})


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
        folder = self.root / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{dt.day:02d}"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        return folder / f"{safe_source}.jsonl"

    def append(self, event: dict[str, Any]) -> Path:
        path = self._bucket_path(event["source"], int(event["t_start"]))
        line = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return path

    def _assert_safe_log_file(self, path: Path, label: str) -> None:
        if self.root.is_symlink():
            raise ValueError(f"Symlinked raw log root is forbidden: {self.root}")
        if path.is_symlink():
            raise ValueError(f"Symlinked {label} log is forbidden: {path}")

    def _append_line_0600(self, path: Path, line: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(str(path), flags, 0o600)
        try:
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
                if not isinstance(record, dict) or not isinstance(record.get("id"), str) or not record["id"]:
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
        latest: dict[str, dict[str, Any]] = {}
        for record in self._records(self.privacy_overrides_path):
            tier = record.get("tier")
            updated_at = record.get("updated_at")
            if tier not in _VALID_PRIVACY_TIERS:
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
