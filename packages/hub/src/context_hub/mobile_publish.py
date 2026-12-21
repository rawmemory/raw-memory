"""Publish only locally owned snapshot files. A cloud manifest is never a deletion list."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_json
from .cloud_files import is_placeholder, local_file_stat
from .store import HubStoreError

_MANIFEST = "snapshot_manifest.json"
_OUTPUT = re.compile(
    r"(?:MEMORY\.md|memory_v2\.json|mobile_fts\.sqlite|snapshot_manifest\.json|"
    r"people/[\w-]+\.md|timeline/\d{4}-\d{2}-\d{2}\.json)"
)


def assert_no_symlink(path: Path) -> None:
    if any(p.is_symlink() for p in (*reversed(path.parents), path)):
        raise HubStoreError("Refusing to follow symlink in mobile path", 400)


def _copy_atomic(src: Path, dest: Path) -> None:
    assert_no_symlink(dest)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".rmsync-")
    try:
        with os.fdopen(fd, "wb") as out, src.open("rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, dest)
    finally:
        Path(name).unlink(missing_ok=True)


def _sha(path: Path, *, check_regular_single_link: bool = False) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        if check_regular_single_link:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {path.name}", 409)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return hashlib.file_digest(fh, "sha256").hexdigest()
    finally:
        if fd >= 0:
            os.close(fd)


def _icloud_drive_root() -> Path | None:
    if sys.platform != "darwin":
        return None
    try:
        return (Path.home() / "Library" / "Mobile Documents").resolve()
    except OSError:
        return None


def _is_icloud_drive_path(path: Path) -> bool:
    root = _icloud_drive_root()
    if root is None:
        return False
    try:
        parent = path.parent.resolve()
    except OSError:
        return False
    return parent.is_relative_to(root) and parent != root


def _resolve_brctl() -> str | None:
    if sys.platform != "darwin":
        return None
    if os.access("/usr/bin/brctl", os.X_OK):
        return "/usr/bin/brctl"
    return shutil.which("brctl")


def _kick_brctl_download(brctl: str, path: Path, timeout_seconds: float) -> bool:
    """Issue a single bounded `brctl download` call for a validated iCloud Drive target."""
    assert_no_symlink(path)
    resolved_target = path.parent.resolve() / path.name
    try:
        proc = subprocess.run(
            [brctl, "download", "--", str(resolved_target)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(0.5, timeout_seconds),
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _materialize_owned_cloud_file(
    path: Path,
    *,
    timeout_seconds: float = 5.0,
    deadline: float | None = None,
    already_requested: bool = False,
) -> os.stat_result | None:
    """Boundedly hydrate an owned SF_DATALESS file in macOS iCloud Drive under a shared deadline."""
    assert_no_symlink(path)
    if not _is_icloud_drive_path(path):
        return None
    existing = local_file_stat(path)
    if existing is not None:
        return existing
    brctl = _resolve_brctl()
    if not brctl:
        return None
    effective_deadline = (
        float(deadline) if deadline is not None else (time.monotonic() + max(0.5, float(timeout_seconds)))
    )
    remaining = effective_deadline - time.monotonic()
    if remaining <= 0:
        return local_file_stat(path)
    if not already_requested and not _kick_brctl_download(brctl, path, remaining):
        assert_no_symlink(path)
        return local_file_stat(path)
    while True:
        assert_no_symlink(path)
        info = local_file_stat(path)
        if info is not None:
            return info
        if time.monotonic() >= effective_deadline:
            return None
        time.sleep(min(0.1, max(0.01, effective_deadline - time.monotonic())))


_DEFAULT_MATERIALIZE_OWNED_CLOUD_FILE = _materialize_owned_cloud_file


def _load_receipt_and_plan(
    data_dir: Path, stage: Path, out: Path
) -> tuple[Path, dict[str, list[str]], dict[str, str], dict[str, int]]:
    assert_no_symlink(out)
    key = hashlib.sha256(str(out.resolve()).encode()).hexdigest()
    receipt = data_dir / "mobile_exports" / f"{key}.json"
    assert_no_symlink(receipt)
    prior: dict[str, list[str]] = {}
    if receipt.exists():
        prior = json.loads(receipt.read_text("utf-8"))
        if not isinstance(prior, dict) or any(not isinstance(v, list) for v in prior.values()):
            raise HubStoreError("Malformed local mobile export receipt", 409)
    doc = json.loads((stage / _MANIFEST).read_text("utf-8"))
    current = {item["path"]: item["sha256"] for item in doc["files"]}
    current[_MANIFEST] = _sha(stage / _MANIFEST)
    current_bytes: dict[str, int] = {
        item["path"]: int(item["bytes"])
        for item in doc["files"]
        if isinstance(item.get("bytes"), int)
    }
    current_bytes[_MANIFEST] = (stage / _MANIFEST).stat().st_size
    return receipt, prior, current, current_bytes


def _can_skip_unchanged_dataless(
    dest: Path,
    raw_info: os.stat_result,
    name: str,
    prior: dict[str, list[str]],
    current: dict[str, str],
    current_bytes: dict[str, int],
) -> bool:
    """Allow skipping hydration only for unchanged owned iCloud files whose logical size matches."""
    return (
        name in prior
        and name in current
        and len(prior[name]) == 1
        and current[name] == prior[name][0]
        and raw_info.st_size == current_bytes.get(name)
        and _is_icloud_drive_path(dest)
    )


def prewarm_owned_cloud_files(
    data_dir: Path,
    stage: Path,
    out: Path,
    *,
    timeout_seconds: float = 15.0,
) -> int:
    """Hydrate changed/stale owned SF_DATALESS files in parallel BEFORE acquiring HubStore's write lock."""
    if not _is_icloud_drive_path(out / _MANIFEST):
        return 0
    _, prior, current, current_bytes = _load_receipt_and_plan(data_dir, stage, out)
    if not prior:
        return 0
    targets: list[Path] = []
    for name in sorted(set(prior) | set(current)):
        if name not in prior or not _OUTPUT.fullmatch(name):
            continue
        dest = out / name
        assert_no_symlink(dest)
        try:
            raw_info = dest.stat(follow_symlinks=False)
        except OSError:
            continue
        if (
            dest.name.endswith(".icloud")
            or not stat.S_ISREG(raw_info.st_mode)
            or raw_info.st_nlink != 1
            or not is_placeholder(dest, raw_info)
        ):
            continue
        if _can_skip_unchanged_dataless(dest, raw_info, name, prior, current, current_bytes):
            continue
        targets.append(dest)
    if not targets:
        return 0

    deadline = time.monotonic() + max(0.5, float(timeout_seconds))
    use_parallel_kick = (
        len(targets) > 1 and _materialize_owned_cloud_file is _DEFAULT_MATERIALIZE_OWNED_CLOUD_FILE
    )
    kicked: set[Path] = set()
    if use_parallel_kick:
        brctl = _resolve_brctl()
        if brctl:
            for dest in targets:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                if _kick_brctl_download(brctl, dest, min(2.0, rem)):
                    kicked.add(dest)

    warmed = 0
    for dest in targets:
        if time.monotonic() >= deadline:
            break
        if use_parallel_kick:
            info = _materialize_owned_cloud_file(
                dest, deadline=deadline, already_requested=(dest in kicked)
            )
        else:
            info = _materialize_owned_cloud_file(dest, deadline=deadline)
        if info is not None:
            warmed += 1
    return warmed


def publish_snapshot(
    data_dir: Path,
    stage: Path,
    out: Path,
    *,
    allow_hydrate: bool = True,
) -> dict[str, Any]:
    """Validate all destinations first. Keep a local receipt to recover interrupted publishes."""
    receipt, prior, current, current_bytes = _load_receipt_and_plan(data_dir, stage, out)
    touched = set(prior) | set(current)
    stale = set(prior) - set(current)
    changed = set(current)
    fallback_deadline = time.monotonic() + 5.0
    for name in sorted(touched):
        if not _OUTPUT.fullmatch(name):
            raise HubStoreError("Invalid mobile export filename", 400)
        dest = out / name
        assert_no_symlink(dest)
        try:
            raw_info = dest.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409) from exc
        if (
            dest.name.endswith(".icloud")
            or not stat.S_ISREG(raw_info.st_mode)
            or raw_info.st_nlink != 1
            or name not in prior
        ):
            raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409)
        if is_placeholder(dest, raw_info):
            if _can_skip_unchanged_dataless(dest, raw_info, name, prior, current, current_bytes):
                # Owned iCloud file has identical receipt digest & logical byte size; leave
                # File Provider's dataless cache untouched rather than thrashing downloads.
                changed.discard(name)
                continue
            info = _materialize_owned_cloud_file(dest, deadline=fallback_deadline) if allow_hydrate else None
            if not info or info.st_nlink != 1:
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409)
        assert_no_symlink(dest)
        digest = _sha(dest, check_regular_single_link=True)
        if digest not in prior[name]:
            raise HubStoreError(f"Mobile file edited outside Raw Memory: {name}", 409)
        if digest == current.get(name):
            changed.discard(name)
    out.mkdir(parents=True, mode=0o700, exist_ok=True)
    journal = {k: list(dict.fromkeys([*prior.get(k, []), v])) for k, v in current.items()}
    atomic_write_json(receipt, {**prior, **journal})
    for name in sorted(stale):
        target = out / name
        assert_no_symlink(target)
        target.unlink(missing_ok=True)
    for name in sorted(changed - {_MANIFEST}):
        _copy_atomic(stage / name, out / name)
    if _MANIFEST in changed:
        _copy_atomic(stage / _MANIFEST, out / _MANIFEST)
    atomic_write_json(receipt, {name: [value] for name, value in current.items()})
    return {
        "output_dir": str(out),
        "manifest_path": str(out / _MANIFEST),
        "files_written": len(changed),
        "files_pruned": len(stale),
    }
