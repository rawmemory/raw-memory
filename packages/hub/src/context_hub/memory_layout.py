"""Probe the file store without importing the Markdown parser or starting a writer."""

from pathlib import Path

ACTIVE_DIRS: tuple[str, ...] = ("user", "projects", "decisions")


def memory_root_dir(data_dir: Path | str) -> Path:
    return Path(data_dir).expanduser() / "memory"


def is_markdown_memory_active(data_dir: Path | str) -> bool:
    """Return True iff `<data_dir>/memory/` is a real (non-symlink) initialized plan-d-shallow store."""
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
