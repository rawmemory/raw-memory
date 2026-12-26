"""Probe the file store without importing the Markdown parser or starting a writer."""

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .atomic_io import atomic_write_text
from .cloud_files import is_placeholder, local_file_stat

ACTIVE_DIRS: tuple[str, ...] = ("user", "projects", "decisions")
MANIFEST_FILENAME = ".raw-memory-manifest.json"
_OWNER = ".raw-memory-markdown-v1"
_PENDING = ".raw-memory-withdrawing-v1"


def memory_root_dir(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / "memory"


def _receipt(data_dir: Path | str, name: str) -> bool:
    # The receipt lives outside the directory that can go offline. An unreadable
    # receipt must never enable a fallback to retired SQLite memories.
    try:
        (Path(data_dir).expanduser() / name).lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _bound(data_dir: Path | str) -> bool:
    return _receipt(data_dir, _OWNER)


def markdown_withdrawal_pending(data_dir: Path | str) -> bool:
    """The zero-SQLite hook must not read cached summaries while evidence is being scrubbed."""
    return _receipt(data_dir, _PENDING)


def mark_withdrawal_pending(data_dir: Path) -> None:
    """Publish a content-free fence under the Hub write transaction, before committing revocation."""
    if not markdown_withdrawal_pending(data_dir):
        atomic_write_text(data_dir / _PENDING, "withdrawal-v1\n", mode=0o600)


def clear_withdrawal_pending(data_dir: Path) -> None:
    """Caller holds the Hub write lock and has checked that no ticket remains."""
    path = data_dir / _PENDING
    if local_file_stat(path) is not None:
        path.unlink(missing_ok=True)


def markdown_memory_unavailable(data_dir: Path | str) -> bool:
    """An established file library must be restored, never repopulated from old rows."""
    root = memory_root_dir(data_dir)
    if not _bound(root.parent):
        return False
    if local_file_stat(root.parent / _OWNER) is None:
        return True
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or is_placeholder(root, info):
            return True
    except OSError:
        return True
    manifest = local_file_stat(root / MANIFEST_FILENAME)
    return manifest is None or not manifest.st_size


@contextmanager
def publishing_markdown_owner(data_dir: Path | str) -> Iterator[None]:
    """Pin ownership before publishing a verified library. Roll back only our own failed claim."""
    path = Path(data_dir).expanduser() / _OWNER
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if markdown_memory_unavailable(data_dir):
            raise ValueError("Restore the original Markdown memory directory and its manifest first") from None
        yield
        return
    created = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as receipt:
            receipt.write(b"markdown-v1\n")
            receipt.flush()
            os.fsync(receipt.fileno())
        yield
    except BaseException:
        try:
            if os.path.samestat(path.lstat(), created):
                path.unlink()
        except OSError:
            pass  # A failed rollback must prefer unavailable files over retired data.
        raise


def register_managed_markdown(data_dir: Path | str) -> None:
    """On writable product startup, adopt an existing managed library exactly once."""
    root = memory_root_dir(data_dir)
    if _bound(data_dir) or root.is_symlink() or not local_file_stat(root / MANIFEST_FILENAME):
        return
    with publishing_markdown_owner(data_dir):
        pass


def is_markdown_memory_active(data_dir: Path | str) -> bool:
    """Check the authoritative backend, even while its files are temporarily unavailable."""
    if _bound(data_dir) or markdown_withdrawal_pending(data_dir):
        return True
    mem_dir = memory_root_dir(data_dir)
    if mem_dir.is_symlink() or not mem_dir.is_dir():
        return False
    toc = mem_dir / "MEMORY.md"
    if toc.is_file() and not toc.is_symlink():
        return True
    manifest = mem_dir / ".raw-memory-manifest.json"
    if manifest.is_file() and not manifest.is_symlink():
        return True
    for sub in ACTIVE_DIRS:
        sub_dir = mem_dir / sub
        if (
            sub_dir.is_dir()
            and not sub_dir.is_symlink()
            and any(p.is_file() and not p.is_symlink() for p in sub_dir.rglob("*.md"))
        ):
            return True
    return False
