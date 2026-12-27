"""L0 Immutable Append-Only Raw Event Archive (HPI-inspired replayable storage)."""

from __future__ import annotations

import contextlib
import datetime
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from .atomic_io import backup_corrupt_file
from .context_changes import digest

REVISION = "_raw_memory_revision"

_VALID_PRIVACY_TIERS: frozenset[str] = frozenset({"shareable", "redacted", "local_only"})
PRIVACY_OVERRIDES_COMPACT_MIN_BYTES = 2 * 1024 * 1024  # 2 MiB
PRIVACY_OVERRIDES_COMPACT_MIN_DUP_RATIO = 0.20  # compact when >= 20% entries are superseded duplicates
PRIVACY_OVERRIDES_COMPACT_RECHECK_GROWTH_BYTES = 512 * 1024  # amortize auto-compact checks across bulk appends

_PRIVACY_LOCK_REGISTRY_GUARD = threading.Lock()
_PRIVACY_THREAD_LOCKS: dict[str, threading.Lock] = {}
_SAFE_SOURCE_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DARWIN_SYSTEM_SYMLINK_DIRS: frozenset[Path] = frozenset({Path("/tmp"), Path("/var"), Path("/etc")})


def _is_os_root_symlink(path: Path) -> bool:
    return sys.platform == "darwin" and path in _DARWIN_SYSTEM_SYMLINK_DIRS


def _safe_source_component(source: str) -> str:
    """Return a strict single-component filename prefix safe against traversal, NUL, and dotfile collisions."""
    if not isinstance(source, str):
        raise ValueError(f"Raw log source must be a string, got {type(source).__name__}")
    cleaned = source.replace("\x00", "_").replace("/", "_").replace("\\", "_")
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = _SAFE_SOURCE_BAD_RE.sub("_", cleaned)
    cleaned = re.sub(r"\.{2,}", "_", cleaned)
    cleaned = cleaned.rstrip(".")
    if not cleaned or not cleaned.strip("._-"):
        cleaned = "unknown"
    elif cleaned.startswith("."):
        cleaned = "src_" + cleaned.lstrip(".")
    elif cleaned.startswith("_"):
        # Never collide with internal `_tombstones.jsonl` / `_privacy_overrides.jsonl`
        # or get skipped by `iter_events()` / `ordered_replay()`'s `startswith("_")` filter.
        cleaned = "src" + cleaned
    if len(cleaned) > 128:
        digest_suffix = hashlib.sha256(source.encode("utf-8", errors="replace")).hexdigest()[:12]
        cleaned = f"{cleaned[:115].rstrip('.')}_{digest_suffix}"
    if (
        not cleaned
        or cleaned in {".", ".."}
        or cleaned.startswith(".")
        or cleaned.startswith("_")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
    ):
        raise ValueError(f"Unsafe raw log source component: {source!r}")
    return cleaned


def _chmod_dir_0700(directory: Path) -> None:
    """Tighten directory permissions to 0o700 without following symlinks."""
    if os.name != "posix":
        return
    dir_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        dfd = os.open(str(directory), dir_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Symlinked raw log directory is forbidden: {directory}") from exc
        if exc.errno == errno.ENOTDIR:
            raise ValueError(f"Non-directory raw log path is forbidden: {directory}") from exc
        raise
    try:
        fst = os.fstat(dfd)
        if not stat.S_ISDIR(fst.st_mode):
            raise ValueError(f"Non-directory raw log path is forbidden: {directory}")
        if stat.S_IMODE(fst.st_mode) != 0o700:
            os.fchmod(dfd, 0o700)
    finally:
        os.close(dfd)


def _open_regular_readonly(path: Path, *, binary: bool = False) -> BinaryIO | TextIO:
    """Open a verified regular file read-only with O_NOFOLLOW | O_NONBLOCK (fails closed on symlinks/FIFOs)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Symlinked raw log file is forbidden: {path}") from exc
        if exc.errno in (errno.EISDIR, errno.ENXIO):
            raise ValueError(f"Non-regular raw log file is forbidden: {path}") from exc
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError(f"Non-regular raw log file is forbidden: {path}")
        if binary:
            return os.fdopen(fd, "rb")
        return os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def _privacy_thread_lock(lock_path: Path) -> threading.Lock:
    key = os.path.abspath(str(lock_path))
    with _PRIVACY_LOCK_REGISTRY_GUARD:
        lock = _PRIVACY_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PRIVACY_THREAD_LOCKS[key] = lock
        return lock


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
            self._ensure_safe_dir(self.root)
        self.tombstones_path = self.root / "_tombstones.jsonl"
        self.privacy_overrides_path = self.root / "_privacy_overrides.jsonl"
        self.privacy_overrides_lock_path = self.root / "._privacy_overrides.lock"
        self._last_compact_checked_size = 0

    def _assert_safe_parent_of_root(self) -> None:
        """Refuse symlinked immediate/nearest existing parent directory of `self.root`."""
        cur = self.root.parent
        while cur != cur.parent:
            if _is_os_root_symlink(cur):
                return
            try:
                st = cur.lstat()
            except FileNotFoundError:
                cur = cur.parent
                continue
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlinked raw log parent directory is forbidden: {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"Non-directory raw log parent is forbidden: {cur}")
            return

    def _assert_safe_dir_chain(self, directory: Path, *, allow_missing: bool = False) -> None:
        """Refuse symlinks on root's parent, root itself, and every subdirectory under root."""
        self._assert_safe_parent_of_root()
        try:
            root_st = self.root.lstat()
        except FileNotFoundError:
            if allow_missing:
                return
            raise
        if stat.S_ISLNK(root_st.st_mode):
            raise ValueError(f"Symlinked raw log root is forbidden: {self.root}")
        if not stat.S_ISDIR(root_st.st_mode):
            raise ValueError(f"Non-directory raw log root is forbidden: {self.root}")
        if directory == self.root:
            return
        try:
            rel = directory.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Escaped raw log directory is forbidden: {directory}") from exc
        cur = self.root
        for part in rel.parts:
            cur = cur / part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                if allow_missing:
                    return
                raise
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlinked raw log directory is forbidden: {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"Non-directory raw log path is forbidden: {cur}")

    def _ensure_safe_dir(self, directory: Path) -> None:
        """Ensure `self.root` and every subdirectory down to `directory` exist as real 0o700 dirs."""
        self._assert_safe_parent_of_root()
        try:
            root_st = self.root.lstat()
        except FileNotFoundError:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            root_st = self.root.lstat()
        if stat.S_ISLNK(root_st.st_mode):
            raise ValueError(f"Symlinked raw log root is forbidden: {self.root}")
        if not stat.S_ISDIR(root_st.st_mode):
            raise ValueError(f"Non-directory raw log root is forbidden: {self.root}")
        _chmod_dir_0700(self.root)
        if directory == self.root:
            return
        try:
            rel = directory.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"Escaped raw log directory is forbidden: {directory}") from exc
        cur = self.root
        for part in rel.parts:
            cur = cur / part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(cur, 0o700)
                st = cur.lstat()
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"Symlinked raw log directory is forbidden: {cur}")
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError(f"Non-directory raw log path is forbidden: {cur}")
            _chmod_dir_0700(cur)

    def _bucket_path(self, source: str, t_start_ms: int) -> Path:
        dt = datetime.datetime.fromtimestamp(max(0, t_start_ms) / 1000.0, tz=datetime.UTC)
        safe_source = _safe_source_component(source)
        folder = self.root / f"{dt.year:04d}" / f"{dt.month:02d}" / f"{dt.day:02d}"
        self._ensure_safe_dir(folder)
        dest = folder / f"{safe_source}.jsonl"
        if dest.parent != folder:
            raise ValueError(f"Escaped raw log bucket path is forbidden: {dest}")
        return dest

    def append(self, event: dict[str, Any]) -> Path:
        path = self._bucket_path(event["source"], int(event["t_start"]))
        line = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
        self._append_line_0600(path, line, label="raw")
        return path

    def _assert_safe_log_file(self, path: Path, label: str) -> None:
        self._assert_safe_dir_chain(path.parent, allow_missing=True)
        if path.is_symlink():
            raise ValueError(f"Symlinked {label} log is forbidden: {path}")

    @contextmanager
    def _privacy_overrides_lock(self) -> Iterator[None]:
        self._assert_safe_dir_chain(self.root, allow_missing=True)
        if self.privacy_overrides_lock_path.is_symlink():
            raise ValueError(
                f"Symlinked privacy overrides lock is forbidden: {self.privacy_overrides_lock_path}"
            )
        tlock = _privacy_thread_lock(self.privacy_overrides_lock_path)
        with tlock:
            self._ensure_safe_dir(self.root)
            if self.privacy_overrides_lock_path.is_symlink():
                raise ValueError(
                    f"Symlinked privacy overrides lock is forbidden: {self.privacy_overrides_lock_path}"
                )
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            try:
                fd = os.open(str(self.privacy_overrides_lock_path), flags, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError(
                        f"Symlinked privacy overrides lock is forbidden: {self.privacy_overrides_lock_path}"
                    ) from exc
                if exc.errno in (errno.EISDIR, errno.ENXIO):
                    raise ValueError(
                        f"Non-regular privacy overrides lock is forbidden: {self.privacy_overrides_lock_path}"
                    ) from exc
                raise
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError(
                        f"Non-regular privacy overrides lock is forbidden: {self.privacy_overrides_lock_path}"
                    )
                if fst.st_nlink != 1:
                    raise ValueError("Unsafe privacy overrides lock")
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX)
                else:
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    if os.name == "posix":
                        import fcntl

                        with contextlib.suppress(OSError):
                            fcntl.flock(fd, fcntl.LOCK_UN)
                    else:
                        import msvcrt

                        with contextlib.suppress(OSError):
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)

    def _append_line_0600(self, path: Path, line: str, *, label: str = "raw") -> int:
        encoded = line.encode("utf-8")
        tlock = _privacy_thread_lock(path)
        with tlock:
            self._ensure_safe_dir(path.parent)
            if path.is_symlink():
                raise ValueError(f"Symlinked {label} log is forbidden: {path}")
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | os.O_APPEND
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_NONBLOCK", 0)
            )
            try:
                fd = os.open(str(path), flags, 0o600)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ValueError(f"Symlinked {label} log is forbidden: {path}") from exc
                if exc.errno in (errno.EISDIR, errno.ENXIO):
                    raise ValueError(f"Non-regular {label} log is forbidden: {path}") from exc
                raise
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ValueError(f"Non-regular {label} log is forbidden: {path}")
                if fst.st_nlink != 1:
                    raise ValueError(f"Unsafe {label} archive file")
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX)
                else:
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                try:
                    # Check the actual descriptor after taking the cross-process
                    # lock. A concurrent writer may have appended or crashed.
                    info = os.fstat(fd)
                    if info.st_nlink != 1:
                        raise ValueError(f"Unsafe {label} archive file")
                    if info.st_size:
                        os.lseek(fd, -1, os.SEEK_END)
                        if os.read(fd, 1) != b"\n":
                            raise ValueError("Incomplete archive tail")
                    if os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o600:
                        os.fchmod(fd, 0o600)
                    view = memoryview(encoded)
                    written = 0
                    total = len(encoded)
                    while written < total:
                        n = os.write(fd, view[written:])
                        if n <= 0:
                            raise OSError(f"Short write appending {label} log: {path}")
                        written += n
                    os.fsync(fd)
                    return int(os.fstat(fd).st_size)
                finally:
                    if os.name == "posix":
                        import fcntl

                        with contextlib.suppress(OSError):
                            fcntl.flock(fd, fcntl.LOCK_UN)
                    else:
                        import msvcrt

                        with contextlib.suppress(OSError):
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            finally:
                os.close(fd)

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
        auto_compact: bool = True,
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
        with self._privacy_overrides_lock():
            self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
            cur_size = self._append_line_0600(self.privacy_overrides_path, line)
            recheck_growth = min(
                PRIVACY_OVERRIDES_COMPACT_RECHECK_GROWTH_BYTES,
                max(1, PRIVACY_OVERRIDES_COMPACT_MIN_BYTES // 4),
            )
            if (
                auto_compact
                and cur_size >= PRIVACY_OVERRIDES_COMPACT_MIN_BYTES
                and (cur_size - self._last_compact_checked_size) >= recheck_growth
            ):
                with contextlib.suppress(OSError, ValueError, TypeError, RecursionError):
                    self._compact_privacy_overrides_locked(
                        min_bytes=PRIVACY_OVERRIDES_COMPACT_MIN_BYTES,
                        min_duplicate_ratio=PRIVACY_OVERRIDES_COMPACT_MIN_DUP_RATIO,
                        force=False,
                    )

    @staticmethod
    def _records(path: Path) -> Iterator[dict[str, Any]]:
        # Never commit a partial replay or silently forget a withdrawal.
        fh = _open_regular_readonly(path, binary=False)
        assert not isinstance(fh, bytes)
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
        ids: set[str] = set()
        try:
            for record in self._records(self.tombstones_path):
                if type(record.get("deleted_at")) is not int:
                    raise ValueError("Invalid deletion time in _tombstones.jsonl")
                ids.add(record["id"])
        except FileNotFoundError:
            return set()
        return ids

    def privacy_overrides(self) -> dict[str, dict[str, Any]]:
        """Read latest durable privacy override per event ID (fail-closed on corruption)."""
        self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
        try:
            return self._read_privacy_overrides()
        except FileNotFoundError:
            return {}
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

    def _compact_privacy_overrides_locked(
        self,
        *,
        min_bytes: int | None = None,
        min_duplicate_ratio: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
        try:
            st = self.privacy_overrides_path.lstat()
        except FileNotFoundError:
            self._last_compact_checked_size = 0
            return {
                "compacted": False,
                "reason": "missing",
                "bytes_before": 0,
                "bytes_after": 0,
                "bytes_reclaimed": 0,
                "lines_before": 0,
                "lines_after": 0,
                "duplicates_removed": 0,
                "duplicate_ratio": 0.0,
            }
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(
                f"Non-regular privacy overrides log is forbidden: {self.privacy_overrides_path}"
            )
        bytes_before = int(st.st_size)
        threshold_bytes = max(
            0,
            int(PRIVACY_OVERRIDES_COMPACT_MIN_BYTES if min_bytes is None else min_bytes),
        )
        threshold_ratio = max(
            0.0,
            min(
                1.0,
                float(
                    PRIVACY_OVERRIDES_COMPACT_MIN_DUP_RATIO
                    if min_duplicate_ratio is None
                    else min_duplicate_ratio
                ),
            ),
        )

        if not force and bytes_before < threshold_bytes:
            self._last_compact_checked_size = bytes_before
            return {
                "compacted": False,
                "reason": "below_size_threshold",
                "bytes_before": bytes_before,
                "bytes_after": bytes_before,
                "bytes_reclaimed": 0,
                "lines_before": 0,
                "lines_after": 0,
                "duplicates_removed": 0,
                "duplicate_ratio": 0.0,
            }

        lines_before = 0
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
            lines_before += 1
            rid = record["id"]
            # Preserve exact last-write-wins semantics and move latest write to the tail.
            latest.pop(rid, None)
            latest[rid] = {
                "tier": tier,
                "updated_at": updated_at,
                "lock": lock_val,
            }

        if not latest:
            raise ValueError("Empty privacy override log")

        lines_after = len(latest)
        duplicates_removed = lines_before - lines_after
        duplicate_ratio = (duplicates_removed / lines_before) if lines_before > 0 else 0.0

        if duplicates_removed <= 0:
            self._last_compact_checked_size = bytes_before
            return {
                "compacted": False,
                "reason": "already_compact",
                "bytes_before": bytes_before,
                "bytes_after": bytes_before,
                "bytes_reclaimed": 0,
                "lines_before": lines_before,
                "lines_after": lines_after,
                "duplicates_removed": 0,
                "duplicate_ratio": 0.0,
            }

        if not force and duplicate_ratio < threshold_ratio:
            self._last_compact_checked_size = bytes_before
            return {
                "compacted": False,
                "reason": "below_duplicate_ratio",
                "bytes_before": bytes_before,
                "bytes_after": bytes_before,
                "bytes_reclaimed": 0,
                "lines_before": lines_before,
                "lines_after": lines_after,
                "duplicates_removed": 0,
                "duplicate_ratio": round(duplicate_ratio, 4),
            }

        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.privacy_overrides_path.name}.",
            suffix=".tmp",
            dir=str(self.root),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for rid, ov in latest.items():
                    out_entry: dict[str, Any] = {
                        "id": rid,
                        "tier": ov["tier"],
                        "updated_at": ov["updated_at"],
                    }
                    if ov["lock"] is not None:
                        out_entry["lock"] = ov["lock"]
                    fh.write(json.dumps(out_entry, ensure_ascii=False, separators=(",", ":")) + "\n")
                fh.flush()
                with contextlib.suppress(OSError):
                    os.fchmod(fh.fileno(), 0o600)
                os.fsync(fh.fileno())
            self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
            os.replace(tmp_path, self.privacy_overrides_path)
            with contextlib.suppress(OSError):
                os.chmod(self.privacy_overrides_path, 0o600)
            with contextlib.suppress(OSError):
                dir_fd = os.open(
                    str(self.root),
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0),
                )
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

        bytes_after = int(self.privacy_overrides_path.lstat().st_size)
        self._last_compact_checked_size = bytes_after
        return {
            "compacted": True,
            "reason": "compacted",
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
            "bytes_reclaimed": max(0, bytes_before - bytes_after),
            "lines_before": lines_before,
            "lines_after": lines_after,
            "duplicates_removed": duplicates_removed,
            "duplicate_ratio": round(duplicate_ratio, 4),
        }

    def compact_privacy_overrides(
        self,
        *,
        min_bytes: int | None = None,
        min_duplicate_ratio: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        """Atomically deduplicate `_privacy_overrides.jsonl` keeping the latest entry per raw_id."""
        self._assert_safe_log_file(self.privacy_overrides_path, "privacy overrides")
        if not self.privacy_overrides_path.exists():
            self._last_compact_checked_size = 0
            return {
                "compacted": False,
                "reason": "missing",
                "bytes_before": 0,
                "bytes_after": 0,
                "bytes_reclaimed": 0,
                "lines_before": 0,
                "lines_after": 0,
                "duplicates_removed": 0,
                "duplicate_ratio": 0.0,
            }
        with self._privacy_overrides_lock():
            return self._compact_privacy_overrides_locked(
                min_bytes=min_bytes,
                min_duplicate_ratio=min_duplicate_ratio,
                force=force,
            )

    def _iter_bucket_paths(self) -> list[Path]:
        """Collect all event `.jsonl` bucket paths under `self.root`, refusing any symlinked dir or file."""
        self._assert_safe_dir_chain(self.root, allow_missing=True)
        if not self.root.exists():
            return []
        root_resolved = self.root.resolve()
        found: list[Path] = []
        stack: list[Path] = [self.root]
        while stack:
            cur_dir = stack.pop()
            with os.scandir(cur_dir) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    if entry.is_symlink():
                        if entry.name.endswith(".jsonl") or entry.is_dir(follow_symlinks=True):
                            raise ValueError(
                                f"Symlinked or escaped raw log file is forbidden: {entry_path}"
                            )
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry_path)
                        continue
                    if entry.name.endswith(".jsonl") and not entry.name.startswith("_"):
                        if not entry_path.resolve().is_relative_to(root_resolved):
                            raise ValueError(
                                f"Symlinked or escaped raw log file is forbidden: {entry_path}"
                            )
                        found.append(entry_path)
        found.sort()
        return found

    def iter_events(self, *, tombstones: set[str] | None = None) -> Iterator[dict[str, Any]]:
        """Stream all non-tombstoned raw events in chronological file order for L1 rebuild."""
        self._assert_safe_dir_chain(self.root, allow_missing=True)
        if tombstones is None:
            tombstones = self.deleted_ids()
        for path in self._iter_bucket_paths():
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
        self._assert_safe_dir_chain(self.root, allow_missing=True)
        if not self.root.exists():
            return
        root = self.root.resolve()

        def open_bucket(path: Path) -> BinaryIO:
            self._assert_safe_dir_chain(path.parent, allow_missing=False)
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError(f"Symlinked or escaped raw log file is forbidden: {path}")
            fh = _open_regular_readonly(path, binary=True)
            return fh  # type: ignore[return-value]

        conn.execute("""CREATE TEMP TABLE replay_order(
            file INTEGER, offset INTEGER, hash BLOB, rev INTEGER, observed INTEGER,
            rid TEXT, identity TEXT, restricted INTEGER)""")
        paths = self._iter_bucket_paths()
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


def compact_privacy_overrides(
    data_dir: Path | str,
    *,
    min_bytes: int | None = None,
    min_duplicate_ratio: float | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Atomically compact `<data_dir>/raw/_privacy_overrides.jsonl` keeping latest entry per raw_id.

    Also accepts a `raw/` directory directly when it contains `_privacy_overrides.jsonl`.
    Symlink-refusing, fail-closed on corruption, lock-serialized with `record_privacy_override`,
    and preserves `0o600` permissions via sibling temp file + `fsync` + `os.replace`.
    """
    base = Path(data_dir).expanduser()
    if base.is_symlink():
        raise ValueError(f"Symlinked data directory is forbidden: {base}")
    raw_child = base / "raw"
    if (
        not raw_child.exists()
        and not raw_child.is_symlink()
        and (
            (base / "_privacy_overrides.jsonl").exists()
            or (base / "_privacy_overrides.jsonl").is_symlink()
        )
    ):
        raw_root = base
    else:
        raw_root = raw_child
    raw_log = RawLog(raw_root, create=False)
    return raw_log.compact_privacy_overrides(
        min_bytes=min_bytes,
        min_duplicate_ratio=min_duplicate_ratio,
        force=force,
    )
