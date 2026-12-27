"""Probe the file store without importing the Markdown parser or starting a writer."""

import os
import re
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


def _sync_parent(path: Path) -> None:
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def markdown_withdrawal_pending(data_dir: Path | str) -> bool:
    """The zero-SQLite hook must not read cached summaries while evidence is being scrubbed."""
    return _receipt(data_dir, _PENDING)


def mark_withdrawal_pending(data_dir: Path) -> None:
    """Publish a content-free fence under the Hub write transaction, before committing revocation."""
    if not markdown_withdrawal_pending(data_dir):
        atomic_write_text(data_dir / _PENDING, "withdrawal-v1\n", mode=0o600)
        _sync_parent(data_dir)


def clear_withdrawal_pending(data_dir: Path) -> None:
    """Caller holds the Hub write lock and has checked that no ticket remains."""
    path = data_dir / _PENDING
    if local_file_stat(path) is not None:
        path.unlink(missing_ok=True)


def markdown_memory_unavailable(data_dir: Path | str) -> bool:
    """An established file library must be restored, never repopulated from old rows."""
    root = memory_root_dir(data_dir)
    if root.is_symlink():
        return True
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
def publishing_markdown_owner(data_dir: Path | str, *, stage: Path | None = None) -> Iterator[None]:
    """Pin ownership before publishing a verified library. Roll back only our own failed claim."""
    path = Path(data_dir).expanduser() / _OWNER
    # Prepare the claim in the private sibling before linking it into place.
    # A crashed publisher can only be rolled back if the very same unrenamed
    # stage and its hard-linked claim survive. No private content in receipts.
    claim = None
    if stage is not None:
        if (stage.parent.parent.resolve() != path.parent.resolve()
                or not re.fullmatch(r"\.memory-(?:migrate|upgrade)-[a-z0-9_]+", stage.parent.name)
                or stage.name != "memory" or stage.is_symlink() or not stage.is_dir()):
            raise ValueError("Unsafe Markdown publication stage")
        info = stage.lstat()
        claim = stage.parent / ".cutover"
        atomic_write_text(claim, f"markdown-v1\n{stage.parent.name}\n{info.st_dev}:{info.st_ino}\n", mode=0o600)
    try:
        if claim is not None:
            os.link(claim, path, follow_symlinks=False)
            created = claim.lstat()
        else:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            created = os.fstat(fd)
    except FileExistsError:
        if claim is not None:
            raise FileExistsError("A Markdown library was registered during migration") from None
        if markdown_memory_unavailable(data_dir):
            raise ValueError("Restore the original Markdown memory directory and its manifest first") from None
        yield
        return
    try:
        if claim is None:
            with os.fdopen(fd, "wb") as receipt:
                receipt.write(b"markdown-v1\n")
                receipt.flush()
                os.fsync(receipt.fileno())
        _sync_parent(path.parent)
        yield
        _sync_parent(path.parent)
    except BaseException:
        try:
            if (stage is None or stage.is_dir()) and os.path.samestat(path.lstat(), created):
                path.unlink()
        except OSError:
            pass  # A failed rollback must prefer unavailable files over retired data.
        raise


def recover_unpublished_markdown(data_dir: Path) -> None:
    """On writable startup under the SQLite writer lock, recover a crash before rename only."""
    path = data_dir / _OWNER
    info = local_file_stat(path)
    if not info or info.st_nlink != 2 or info.st_size > 256:
        return
    try:
        match = re.fullmatch(
            r"markdown-v1\n(\.memory-(?:migrate|upgrade)-[a-z0-9_]+)\n(\d+):(\d+)\n", path.read_text("ascii"),
        )
        if not match:
            return
        folder = data_dir / match[1]
        target = memory_root_dir(data_dir)
        if folder.is_symlink() or target.is_symlink() or (target.exists() and any(target.iterdir())):
            return
        stage = (folder / "memory").lstat()
        if (stat.S_ISDIR(stage.st_mode) and (stage.st_dev, stage.st_ino) == (int(match[2]), int(match[3]))
                and os.path.samestat((folder / ".cutover").lstat(), info)
                and os.path.samestat(path.lstat(), info)):
            path.unlink()
            _sync_parent(data_dir)
    except (OSError, UnicodeError):
        return  # Never infer that a finished migration can be replayed.


def register_managed_markdown(data_dir: Path | str) -> None:
    """On writable product startup, adopt an existing managed library exactly once."""
    root = memory_root_dir(data_dir)
    if _bound(data_dir) or root.is_symlink():
        return
    if not _receipt(root, MANIFEST_FILENAME):
        toc = root / "MEMORY.md"
        if not local_file_stat(toc):
            return
        with toc.open("rb") as fh:
            if b"type: memory_index" not in fh.read(200):
                return  # Handwritten directories need no generated manifest.
    with publishing_markdown_owner(data_dir):
        pass


def is_markdown_memory_active(data_dir: Path | str) -> bool:
    """Check the authoritative backend, even while its files are temporarily unavailable."""
    if _bound(data_dir) or markdown_withdrawal_pending(data_dir):
        return True
    mem_dir = memory_root_dir(data_dir)
    if mem_dir.is_symlink():
        return True  # An unsafe pre-receipt location must not activate retired SQL either.
    if not mem_dir.is_dir():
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
