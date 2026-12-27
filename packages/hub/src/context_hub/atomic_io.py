"""Atomic file persistence & fail-closed JSON helpers shared across Raw Memory packages.

Follows the fail-closed rule:
  - A failed read or JSON parse NEVER silently means "empty" and NEVER blindly overwrites
    the user's original file without first copying it aside as `<name>.corrupt-<epoch>`.
  - Writes go to a sibling temporary file, flush + fsync, chmod, and `os.replace` so
    concurrent background readers (Swift daemons, collectors, MCP servers) never observe
    half-written JSON.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

DEFAULT_MAX_CORRUPT_BACKUP_BYTES = 16 * 1024 * 1024  # 16 MiB
DEFAULT_MAX_JSON_DICT_BYTES = 8 * 1024 * 1024  # 8 MiB
_COPY_CHUNK_BYTES = 64 * 1024


def read_regular_bytes_bounded(path: Path, *, max_bytes: int) -> tuple[bytes, os.stat_result]:
    """Open a regular non-symlink file once with `O_NOFOLLOW | O_NONBLOCK`, verify `S_ISREG`, and enforce `max_bytes`.

    Raises:
      - `FileNotFoundError`: path does not exist
      - `OSError`: symlink (`ELOOP`), non-regular file (`EINVAL`, e.g. FIFO/dir/socket), or I/O error
      - `ValueError`: file exceeds `max_bytes`
    """
    target = Path(path).expanduser()
    cap = max(0, int(max_bytes))
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(target, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular file: {target}")
        if st.st_size > cap:
            raise ValueError(f"File exceeds maximum allowed size ({cap} bytes): {target}")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(cap + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > cap:
        raise ValueError(f"File exceeds maximum allowed size ({cap} bytes): {target}")
    return raw, st


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """Lock a stable regular sibling file (`O_NOFOLLOW | O_NONBLOCK`, `0o600`) while targets may be replaced."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(target, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular lock file: {target}")
        if hasattr(os, "fchmod") and stat.S_IMODE(st.st_mode) != 0o600:
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
        lock = os.fdopen(fd, "r+b")
        fd = -1
    finally:
        if fd >= 0:
            os.close(fd)

    with lock:
        if os.name == "posix":
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        else:
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> None:
    """Atomically write UTF-8 text via sibling temp file + fsync + os.replace."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, data: Any, *, mode: int | None = 0o600) -> None:
    """Atomically serialize JSON with trailing newline via temp file + fsync + os.replace."""
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload, mode=mode)


def backup_corrupt_file(
    path: Path, *, max_bytes: int = DEFAULT_MAX_CORRUPT_BACKUP_BYTES,
) -> Path | None:
    """Copy a malformed regular file aside (`O_NOFOLLOW | O_NONBLOCK`, `0o600`, bounded copy)."""
    target = Path(path).expanduser()
    cap = max(1, int(max_bytes))
    read_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    write_flags = (
        os.O_CREAT
        | os.O_EXCL
        | os.O_WRONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    src_fd = -1
    dest_fd = -1
    backup: Path | None = None
    created_backup = False
    try:
        src_fd = os.open(target, read_flags)
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > cap:
            return None
        # One private copy per file revision, including repeated background reads.
        backup = target.with_name(f"{target.name}.corrupt-{st.st_mtime_ns}")
        try:
            dest_fd = os.open(backup, write_flags, 0o600)
            created_backup = True
        except FileExistsError:
            try:
                bst = backup.lstat()
            except OSError:
                return None
            return backup if stat.S_ISREG(bst.st_mode) else None
        if hasattr(os, "fchmod"):
            dest_st = os.fstat(dest_fd)
            if stat.S_IMODE(dest_st.st_mode) != 0o600:
                with contextlib.suppress(OSError):
                    os.fchmod(dest_fd, 0o600)
        with os.fdopen(src_fd, "rb") as source:
            src_fd = -1
            with os.fdopen(dest_fd, "wb") as dest:
                dest_fd = -1
                copied = 0
                while True:
                    remaining = cap - copied
                    chunk = source.read(min(_COPY_CHUNK_BYTES, remaining + 1))
                    if not chunk:
                        break
                    copied += len(chunk)
                    if copied > cap:
                        raise OSError(errno.EFBIG, "Corrupt file exceeded backup byte cap")
                    dest.write(chunk)
                dest.flush()
                os.fsync(dest.fileno())
        return backup
    except OSError:
        if created_backup and backup is not None:
            with contextlib.suppress(OSError):
                backup.unlink(missing_ok=True)
        return None
    finally:
        if dest_fd >= 0:
            os.close(dest_fd)
        if src_fd >= 0:
            os.close(src_fd)


def read_json_dict_safe(
    path: Path | None,
    *,
    backup_invalid: bool = True,
    max_bytes: int = DEFAULT_MAX_JSON_DICT_BYTES,
) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object safely via a single `O_NOFOLLOW | O_NONBLOCK` + `S_ISREG` bounded read.

    A strictly read-only caller can skip the backup and must still fail closed.

    Returns `(data, is_corrupt)`:
      - File absent -> `(None, False)`
      - Valid JSON object -> `(dict, False)`
      - Symlink, FIFO/non-regular, oversized, unreadable, or malformed JSON -> `(None, True)`
        (malformed regular files within `max_bytes` are copied aside via `backup_corrupt_file`)
    """
    if path is None:
        return None, False
    target = Path(path).expanduser()
    cap = max(1, int(max_bytes))
    try:
        raw_bytes, _st = read_regular_bytes_bounded(target, max_bytes=cap)
    except FileNotFoundError:
        return None, False
    except (OSError, ValueError):
        return None, True
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
        if isinstance(raw, dict):
            return raw, False
    except (UnicodeDecodeError, ValueError, RecursionError):
        pass
    if backup_invalid:
        backup_corrupt_file(target)
    return None, True


def ensure_valid_tempdir() -> str:
    """Self-heal vanished or unwritable TMPDIR/TEMP/TMP so long-running daemons never crash on tempfile calls.

    Background LaunchAgents or menu-bar child processes can inherit an ephemeral session TMPDIR
    that is later deleted. Checks Python's cached `tempfile.tempdir` and temp env vars, removes
    any invalid entries, and returns a verified writable directory.
    """
    cached = tempfile.tempdir
    if cached is not None and (not os.path.isdir(cached) or not os.access(cached, os.W_OK | os.X_OK)):
        tempfile.tempdir = None
    for var in ("TMPDIR", "TEMP", "TMP"):
        raw = os.environ.get(var)
        if raw and (not os.path.isdir(raw) or not os.access(raw, os.W_OK | os.X_OK)):
            os.environ.pop(var, None)
            tempfile.tempdir = None
    return tempfile.gettempdir()

