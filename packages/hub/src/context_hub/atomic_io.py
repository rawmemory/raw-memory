"""Atomic file persistence & fail-closed JSON helpers shared across Raw Memory packages.

Follows the fail-closed rule:
  - A failed read or JSON parse NEVER silently means "empty" and NEVER blindly overwrites
    the user's original file without first copying it aside as `<name>.corrupt-<epoch>`.
  - Writes go to a sibling temporary file, flush + fsync, chmod, and `os.replace` so
    concurrent background readers (Swift daemons, collectors, MCP servers) never observe
    half-written JSON.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """Lock a stable sibling while a queue or PID file may be replaced."""
    with path.open("a+b") as lock:
        if os.name == "posix":
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        else:
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        yield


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


def backup_corrupt_file(path: Path) -> Path | None:
    """Copy a malformed file aside before any writer can clobber it."""
    target = Path(path).expanduser()
    try:
        st = target.lstat()
        if not stat.S_ISREG(st.st_mode):
            return None
        # One private copy per file revision, including repeated background reads.
        backup = target.with_name(f"{target.name}.corrupt-{st.st_mtime_ns}")
        if backup.is_symlink():
            return None
        if backup.is_file():
            return backup
        with target.open("rb") as source:
            if not os.path.samestat(st, os.fstat(source.fileno())):
                return None
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as dest:
                    shutil.copyfileobj(source, dest)
                    dest.flush()
                    os.fsync(dest.fileno())
            except OSError:
                backup.unlink(missing_ok=True)
                raise
        return backup
    except OSError:
        return None


def read_json_dict_safe(
    path: Path | None, *, backup_invalid: bool = True,
) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object safely.

    A strictly read-only caller can skip the backup and must still fail closed.

    Returns `(data, is_corrupt)`:
      - File absent -> `(None, False)`
      - Valid JSON object -> `(dict, False)`
      - Unreadable or malformed JSON -> copies file aside via `backup_corrupt_file` and returns `(None, True)`
    """
    if path is None:
        return None, False
    target = Path(path).expanduser()
    try:
        if not stat.S_ISREG(target.lstat().st_mode):
            return None, True
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw, False
    except (OSError, ValueError, RecursionError):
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

