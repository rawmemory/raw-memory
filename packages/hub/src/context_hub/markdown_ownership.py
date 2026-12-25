"""Keep exported pages distinct from owner notes that share the same filename.

The checksum detects edits. It is not an authorization token. A new page records
it inside the file so moving or syncing the folder does not lose that history.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

FIELD = "raw_memory_sha256"
BLANK = "v1_" + "0" * 64
_KEYS = {
    "project": "project",
    "episode": "id",
    "daily": "date",
    "memory_view": "category",
}
# A plain note with a common YAML field like "type: project" is insufficient.
_REQUIRED_FIELDS = {
    "project": {"project", "active_decisions", "episodes", "memories"},
    "episode": {"id", "privacy_tier", "primary_source", "revision", "evidence_count"},
    "daily": {"date", "episodes", "decisions"},
    "memory_view": {"category", "count"},
    "memory_index": {"max_lines", "pending_curation_episodes", "active_decisions", "memories"},
}


def identity(metadata: dict[str, Any]) -> dict[str, str]:
    key = _KEYS.get(metadata["type"])
    return {key: str(metadata[key])} if key else {}


def seal(text: str) -> str | None:
    """Checksum the final capped rendering, keeping its length and line count."""
    prefix = f"\n{FIELD}: "
    marker = prefix + BLANK + "\n"
    header, delimiter, _ = text.partition("\n---\n")
    if not delimiter or marker not in header + "\n" or len(header.encode("utf-8")) > 65520:
        return None
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text.replace(marker, f"{prefix}v1_{digest}\n", 1)


def matches(path: Path, kind: str, fields: dict[str, str]) -> bool:
    import yaml

    try:
        if not path.is_file() or path.is_symlink() or kind not in _REQUIRED_FIELDS:
            return False
        with path.open("rb") as source:
            head = source.read(65536)
            if not head.startswith(b"---\n") or b"\n---\n" not in head[4:]:
                return False
            header = head[4:].split(b"\n---\n", 1)[0]
            meta = yaml.safe_load(header.decode("utf-8"))
            if not isinstance(meta, dict) or meta.get("type") != kind:
                return False
            if not all(str(meta.get(k)) == v for k, v in fields.items()):
                return False
            # Legacy exports have no proof that the owner left the body unchanged.
            if not _REQUIRED_FIELDS[kind].issubset(meta) or FIELD not in meta:
                return False
            stamp = str(meta[FIELD])
            if not re.fullmatch(r"v1_[0-9a-f]{64}", stamp):
                return False
            prefix = f"\n{FIELD}: ".encode()
            marker = prefix + stamp.encode() + b"\n"
            if marker not in b"\n" + header + b"\n":
                return False
            digest = hashlib.sha256(head.replace(marker, prefix + BLANK.encode() + b"\n", 1))
            for block in iter(lambda: source.read(65536), b""):
                digest.update(block)
            return digest.hexdigest() == stamp[3:]
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        return False


def file_version(path: Path) -> tuple[int, int, int, int] | None:
    """Detect a concurrent editor saving between the ownership check and publication."""
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_ctime_ns
