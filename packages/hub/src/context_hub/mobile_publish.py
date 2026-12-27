"""Publish only locally owned snapshot files. A cloud manifest is never a deletion list."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_json, backup_corrupt_file, exclusive_file_lock
from .cloud_files import is_placeholder, local_file_stat
from .md_memory import MarkdownFileReadError, read_regular_text_bounded
from .store import HubStoreError

_MANIFEST = "snapshot_manifest.json"
_MAX_METADATA_BYTES = 2 * 1024 * 1024
_STATE_SCHEMA_VERSION = 1
DEFAULT_HYDRATE_TIMEOUT_SECONDS = 10.0
_FINGERPRINT_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_OUTPUT = re.compile(
    r"(?:MEMORY\.md|memory_v2\.json|mobile_fts\.sqlite|snapshot_manifest\.json|"
    r"people/[\w-]+\.md|timeline/\d{4}-\d{2}-\d{2}\.json)"
)
_PUBLISH_THREAD_LOCKS_GUARD = threading.Lock()
_PUBLISH_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _cloud_placeholder_error(name: str) -> HubStoreError:
    """Return a 409 error tagged as a transient owned SF_DATALESS placeholder hydration delay."""
    err = HubStoreError(
        f"Unmanaged or unavailable mobile file (cloud placeholder hydrating): {name}", 409
    )
    err.transient_cloud_placeholder = True  # type: ignore[attr-defined]
    return err


def _is_transient_cloud_io_errno(err_no: int | None) -> bool:
    return err_no in {
        errno.EAGAIN,
        getattr(errno, "EWOULDBLOCK", -1),
        getattr(errno, "ETIMEDOUT", -1),
        errno.ENXIO,
        errno.EIO,
    }


def assert_no_symlink(path: Path) -> None:
    if any(p.is_symlink() for p in (*reversed(path.parents), path)):
        raise HubStoreError("Refusing to follow symlink in mobile path", 400)


def export_receipt_key(out: Path) -> str:
    """Return deterministic SHA-256 key identifying a validated export destination."""
    assert_no_symlink(out)
    return hashlib.sha256(str(out.resolve()).encode()).hexdigest()


def local_sync_state_path(data_dir: Path, out: Path) -> Path:
    """Return local sync state sidecar path (`{key}.state.json`) outside cloud storage."""
    return Path(data_dir).expanduser() / "mobile_exports" / f"{export_receipt_key(out)}.state.json"


@contextmanager
def mobile_publish_lock(data_dir: Path, resolved_out: Path) -> Iterator[None]:
    """Serialize concurrent mobile publishes and state updates per destination without locking SQLite."""
    key = hashlib.sha256(str(resolved_out).encode()).hexdigest()
    exports_dir = Path(data_dir).expanduser() / "mobile_exports"
    lock_path = exports_dir / f"{key}.lock"
    assert_no_symlink(lock_path)
    exports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_key = str(lock_path.resolve(strict=False))
    with _PUBLISH_THREAD_LOCKS_GUARD:
        tlock = _PUBLISH_THREAD_LOCKS.get(lock_key)
        if tlock is None:
            tlock = threading.Lock()
            _PUBLISH_THREAD_LOCKS[lock_key] = tlock
    with tlock:
        assert_no_symlink(lock_path)
        with exclusive_file_lock(lock_path):
            yield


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
    if check_regular_single_link:
        try:
            pre_info = path.stat(follow_symlinks=False)
        except OSError as exc:
            if _is_transient_cloud_io_errno(exc.errno) and _is_icloud_drive_path(path):
                raise _cloud_placeholder_error(path.name) from exc
            raise HubStoreError(f"Unmanaged or unavailable mobile file: {path.name}", 409) from exc
        if not stat.S_ISREG(pre_info.st_mode) or pre_info.st_nlink != 1:
            raise HubStoreError(f"Unmanaged or unavailable mobile file: {path.name}", 409)
        if is_placeholder(path, pre_info):
            if _is_icloud_drive_path(path):
                raise _cloud_placeholder_error(path.name)
            raise HubStoreError(f"Unmanaged or unavailable mobile file: {path.name}", 409)
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
            raise HubStoreError("Refusing to follow symlink in mobile path", 400) from exc
        if check_regular_single_link and _is_transient_cloud_io_errno(exc.errno) and _is_icloud_drive_path(path):
            raise _cloud_placeholder_error(path.name) from exc
        raise
    try:
        if check_regular_single_link:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {path.name}", 409)
            if is_placeholder(path, info):
                if _is_icloud_drive_path(path):
                    raise _cloud_placeholder_error(path.name)
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {path.name}", 409)
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            return hashlib.file_digest(fh, "sha256").hexdigest()
    except OSError as exc:
        if check_regular_single_link and _is_transient_cloud_io_errno(exc.errno) and _is_icloud_drive_path(path):
            raise _cloud_placeholder_error(path.name) from exc
        raise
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
            timeout=max(0.2, min(5.0, float(timeout_seconds))),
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
    if not already_requested and not _kick_brctl_download(brctl, path, min(2.0, remaining)):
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


def _is_non_negative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _load_receipt(data_dir: Path, out: Path) -> tuple[Path, dict[str, list[str]]]:
    key = export_receipt_key(out)
    receipt = Path(data_dir).expanduser() / "mobile_exports" / f"{key}.json"
    assert_no_symlink(receipt)
    prior: dict[str, list[str]] = {}
    try:
        receipt_text = read_regular_text_bounded(
            receipt,
            max_bytes=_MAX_METADATA_BYTES,
            errors="strict",
        )
    except FileNotFoundError:
        receipt_text = None
    except MarkdownFileReadError as exc:
        if exc.reason == "symlink":
            raise HubStoreError("Refusing to follow symlink in mobile path", 400) from exc
        raise HubStoreError("Malformed local mobile export receipt", 409) from exc
    except UnicodeDecodeError as exc:
        raise HubStoreError("Malformed local mobile export receipt", 409) from exc
    if receipt_text is not None:
        try:
            prior = json.loads(receipt_text)
        except (ValueError, RecursionError) as exc:
            raise HubStoreError("Malformed local mobile export receipt", 409) from exc
        if not isinstance(prior, dict) or any(not isinstance(v, list) for v in prior.values()):
            raise HubStoreError("Malformed local mobile export receipt", 409)
    return receipt, prior


def load_local_sync_state(data_dir: Path, out: Path) -> dict[str, Any] | None:
    """Read local sync state (`{key}.state.json`) fail-closed without touching cloud files."""
    state_path = local_sync_state_path(data_dir, out)
    assert_no_symlink(state_path)
    try:
        raw_text = read_regular_text_bounded(
            state_path,
            max_bytes=_MAX_METADATA_BYTES,
            reject_placeholder=True,
            errors="strict",
        )
    except FileNotFoundError:
        return None
    except MarkdownFileReadError as exc:
        if exc.reason == "symlink":
            raise HubStoreError("Refusing to follow symlink in mobile path", 400) from exc
        raise HubStoreError("Malformed local mobile sync state", 409) from exc
    except UnicodeDecodeError:
        backup_corrupt_file(state_path)
        return None
    try:
        doc = json.loads(raw_text)
    except (ValueError, RecursionError):
        backup_corrupt_file(state_path)
        return None
    if not isinstance(doc, dict) or doc.get("schema_version") != _STATE_SCHEMA_VERSION:
        backup_corrupt_file(state_path)
        return None

    fp = doc.get("content_fingerprint")
    if fp is not None and (not isinstance(fp, str) or not _FINGERPRINT_HEX_RE.fullmatch(fp)):
        fp = None

    raw_sizes = doc.get("expected_file_sizes")
    expected_sizes: dict[str, int] | None = None
    if isinstance(raw_sizes, dict) and all(
        isinstance(k, str) and bool(_OUTPUT.fullmatch(k)) and _is_non_negative_int(v)
        for k, v in raw_sizes.items()
    ):
        expected_sizes = dict(raw_sizes)

    published_at_ms = doc.get("published_at_ms")
    last_checked_at_ms = doc.get("last_checked_at_ms")
    checked_manifest_mtime_ms = doc.get("checked_manifest_mtime_ms")
    hydration_deferred_at_ms = doc.get("hydration_deferred_at_ms")
    hydration_deferred_count = doc.get("hydration_deferred_count")

    return {
        "schema_version": _STATE_SCHEMA_VERSION,
        "content_fingerprint": fp,
        "expected_file_sizes": expected_sizes,
        "published_at_ms": published_at_ms if _is_non_negative_int(published_at_ms) else None,
        "last_checked_at_ms": (
            last_checked_at_ms if _is_non_negative_int(last_checked_at_ms) else None
        ),
        "checked_manifest_mtime_ms": (
            checked_manifest_mtime_ms
            if _is_non_negative_int(checked_manifest_mtime_ms)
            else None
        ),
        "hydration_pending": bool(doc.get("hydration_pending") is True),
        "hydration_deferred_at_ms": (
            hydration_deferred_at_ms
            if _is_non_negative_int(hydration_deferred_at_ms)
            else None
        ),
        "hydration_deferred_count": (
            hydration_deferred_count if _is_non_negative_int(hydration_deferred_count) else 0
        ),
    }


def save_local_sync_state(data_dir: Path, out: Path, state: dict[str, Any]) -> None:
    """Atomically persist local sync state (`0o600`) with symlink and non-regular guards."""
    state_path = local_sync_state_path(data_dir, out)
    assert_no_symlink(state_path)
    try:
        info = state_path.stat(follow_symlinks=False)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise HubStoreError("Malformed local mobile sync state", 409) from exc
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise HubStoreError("Malformed local mobile sync state", 409)
    atomic_write_json(state_path, {"schema_version": _STATE_SCHEMA_VERSION, **state})


def record_published_sync_state(
    data_dir: Path,
    out: Path,
    *,
    content_fingerprint: str,
    file_sizes: dict[str, int],
    published_at_ms: int,
) -> None:
    """Record the last published logical content fingerprint and expected file sizes locally."""
    save_local_sync_state(
        data_dir,
        out,
        {
            "content_fingerprint": content_fingerprint,
            "expected_file_sizes": dict(file_sizes),
            "published_at_ms": max(0, int(published_at_ms)),
            "last_checked_at_ms": None,
            "checked_manifest_mtime_ms": None,
            "hydration_pending": False,
            "hydration_deferred_at_ms": None,
            "hydration_deferred_count": 0,
        },
    )


def record_noop_check_sync_state(
    data_dir: Path,
    out: Path,
    *,
    checked_at_ms: int,
    manifest_mtime_ms: int,
    expected_content_fingerprint: str | None = None,
) -> None:
    """Update local freshness checkpoint after an unchanged snapshot no-op verification."""
    existing = load_local_sync_state(data_dir, out)
    if existing is None:
        return
    if (
        expected_content_fingerprint is not None
        and existing.get("content_fingerprint") != expected_content_fingerprint
    ):
        return
    updated = dict(existing)
    updated["last_checked_at_ms"] = max(0, int(checked_at_ms))
    updated["checked_manifest_mtime_ms"] = max(0, int(manifest_mtime_ms))
    updated["hydration_pending"] = False
    updated["hydration_deferred_at_ms"] = None
    updated["hydration_deferred_count"] = 0
    save_local_sync_state(data_dir, out, updated)


def record_hydration_deferred_sync_state(
    data_dir: Path,
    out: Path,
    *,
    deferred_at_ms: int,
    attempt_started_at_ms: int | None = None,
) -> None:
    """Mark hydration pending so the next watch tick picks up the hydrated file without waiting 5 min."""
    existing = load_local_sync_state(data_dir, out)
    if (
        existing is not None
        and attempt_started_at_ms is not None
        and isinstance(existing.get("published_at_ms"), int)
        and existing["published_at_ms"] >= attempt_started_at_ms
    ):
        # A concurrent publish completed after this deferred attempt began; do not re-arm pending.
        return
    base = dict(existing) if existing is not None else {
        "content_fingerprint": None,
        "expected_file_sizes": None,
        "published_at_ms": None,
        "last_checked_at_ms": None,
        "checked_manifest_mtime_ms": None,
        "hydration_deferred_count": 0,
    }
    base["hydration_pending"] = True
    base["hydration_deferred_at_ms"] = max(0, int(deferred_at_ms))
    base["hydration_deferred_count"] = int(base.get("hydration_deferred_count") or 0) + 1
    save_local_sync_state(data_dir, out, base)


def check_unchanged_snapshot_destination(
    data_dir: Path,
    out: Path,
    content_fingerprint: str,
) -> int | None:
    """Return manifest mtime (ms) iff destination matches `content_fingerprint` with zero cloud hydration.

    Preserves all fail-closed safety invariants:
    - Raises 400 on symlinks and 409 on malformed receipts or externally edited materialized files.
    - Returns None (requiring full publish) if receipt/state is missing, receipt has an unfinished
      2-hash journal, fingerprint differs, any owned file is missing/hardlinked/wrong-size, or a
      non-iCloud placeholder is encountered.
    """
    if not isinstance(content_fingerprint, str) or not _FINGERPRINT_HEX_RE.fullmatch(
        content_fingerprint
    ):
        return None
    _, prior = _load_receipt(data_dir, out)
    if not prior or _MANIFEST not in prior:
        return None
    if any(len(digests) != 1 for digests in prior.values()):
        return None
    state = load_local_sync_state(data_dir, out)
    if not state or state.get("content_fingerprint") != content_fingerprint:
        return None
    expected_sizes = state.get("expected_file_sizes")
    if not isinstance(expected_sizes, dict) or set(expected_sizes) != set(prior):
        return None

    manifest_mtime_ms: int | None = None
    for name in sorted(prior):
        if not _OUTPUT.fullmatch(name):
            raise HubStoreError("Invalid mobile export filename", 400)
        dest = out / name
        assert_no_symlink(dest)
        try:
            raw_info = dest.stat(follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409) from exc
        if (
            dest.name.endswith(".icloud")
            or not stat.S_ISREG(raw_info.st_mode)
            or raw_info.st_nlink != 1
        ):
            return None
        expected_size = expected_sizes.get(name)
        if type(expected_size) is not int or raw_info.st_size != expected_size:
            return None
        if is_placeholder(dest, raw_info):
            if not _is_icloud_drive_path(dest):
                return None
        else:
            try:
                digest = _sha(dest, check_regular_single_link=True)
            except HubStoreError as exc:
                is_transient_ph = bool(getattr(exc, "transient_cloud_placeholder", False))
                if not (is_transient_ph and _is_icloud_drive_path(dest)):
                    raise
                try:
                    post_info = dest.stat(follow_symlinks=False)
                except OSError:
                    return None
                if (
                    dest.name.endswith(".icloud")
                    or not stat.S_ISREG(post_info.st_mode)
                    or post_info.st_nlink != 1
                    or post_info.st_size != expected_size
                    or not is_placeholder(dest, post_info)
                ):
                    return None
                raw_info = post_info
            else:
                if digest not in prior[name]:
                    raise HubStoreError(f"Mobile file edited outside Raw Memory: {name}", 409)
        if name == _MANIFEST:
            manifest_mtime_ms = int(raw_info.st_mtime * 1000)
    return manifest_mtime_ms


def _load_receipt_and_plan(
    data_dir: Path, stage: Path, out: Path
) -> tuple[Path, dict[str, list[str]], dict[str, str], dict[str, int]]:
    receipt, prior = _load_receipt(data_dir, out)
    manifest_text = read_regular_text_bounded(
        stage / _MANIFEST,
        root=stage,
        max_bytes=_MAX_METADATA_BYTES,
        errors="strict",
    )
    doc = json.loads(manifest_text)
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


def _hydrate_targets(targets: list[Path], *, deadline: float) -> dict[Path, os.stat_result | None]:
    """Boundedly hydrate one or more owned SF_DATALESS iCloud files under a shared deadline."""
    if not targets:
        return {}
    if time.monotonic() >= deadline:
        results_expired: dict[Path, os.stat_result | None] = {}
        for dest in targets:
            assert_no_symlink(dest)
            results_expired[dest] = local_file_stat(dest)
        return results_expired
    use_parallel_kick = (
        len(targets) > 1 and _materialize_owned_cloud_file is _DEFAULT_MATERIALIZE_OWNED_CLOUD_FILE
    )
    kicked: set[Path] = set()
    attempted: set[Path] = set()
    if use_parallel_kick:
        brctl = _resolve_brctl()
        if brctl:
            for dest in targets:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                attempted.add(dest)
                if _kick_brctl_download(brctl, dest, min(2.0, rem)):
                    kicked.add(dest)

    results: dict[Path, os.stat_result | None] = {}
    for dest in targets:
        if time.monotonic() >= deadline:
            assert_no_symlink(dest)
            results[dest] = local_file_stat(dest)
            continue
        if use_parallel_kick:
            if dest in attempted and dest not in kicked:
                assert_no_symlink(dest)
                results[dest] = local_file_stat(dest)
            else:
                results[dest] = _materialize_owned_cloud_file(
                    dest, deadline=deadline, already_requested=(dest in kicked)
                )
        else:
            results[dest] = _materialize_owned_cloud_file(dest, deadline=deadline)
    return results


def prewarm_owned_cloud_files(
    data_dir: Path,
    stage: Path,
    out: Path,
    *,
    timeout_seconds: float = DEFAULT_HYDRATE_TIMEOUT_SECONDS,
    deadline: float | None = None,
) -> int:
    """Hydrate changed/stale owned SF_DATALESS files in parallel before publishing."""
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

    effective_deadline = (
        float(deadline) if deadline is not None else (time.monotonic() + max(0.5, float(timeout_seconds)))
    )
    results = _hydrate_targets(targets, deadline=effective_deadline)
    return sum(1 for info in results.values() if info is not None)


def publish_snapshot(
    data_dir: Path,
    stage: Path,
    out: Path,
    *,
    allow_hydrate: bool = True,
    hydrate_timeout_seconds: float = DEFAULT_HYDRATE_TIMEOUT_SECONDS,
    hydrate_deadline: float | None = None,
    before_publish: Callable[[], None] | None = None,
    before_manifest: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Validate all destinations first. Keep a local receipt to recover interrupted publishes."""
    receipt, prior, current, current_bytes = _load_receipt_and_plan(data_dir, stage, out)
    touched = set(prior) | set(current)
    stale = set(prior) - set(current)
    changed = set(current)
    fallback_deadline = (
        float(hydrate_deadline)
        if hydrate_deadline is not None
        else (time.monotonic() + max(0.5, float(hydrate_timeout_seconds)))
    )
    existing_to_hash: list[tuple[str, Path]] = []
    dataless_targets: list[tuple[str, Path]] = []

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
            if not allow_hydrate:
                if _is_icloud_drive_path(dest):
                    raise _cloud_placeholder_error(name)
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409)
            dataless_targets.append((name, dest))
        existing_to_hash.append((name, dest))

    if dataless_targets:
        hydrated_map = _hydrate_targets(
            [dest for _, dest in dataless_targets],
            deadline=fallback_deadline,
        )
        for name, dest in dataless_targets:
            info = hydrated_map.get(dest)
            if info is None:
                if _is_icloud_drive_path(dest):
                    raise _cloud_placeholder_error(name)
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409)
            if info.st_nlink != 1:
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409)

    for name, dest in existing_to_hash:
        assert_no_symlink(dest)
        try:
            digest = _sha(dest, check_regular_single_link=True)
        except HubStoreError as exc:
            is_transient_ph = bool(getattr(exc, "transient_cloud_placeholder", False))
            if not (allow_hydrate and is_transient_ph and time.monotonic() < fallback_deadline):
                raise
            # File Provider may re-evict an owned file between hydration and hash verification
            # under disk pressure; attempt one bounded re-materialization before bubbling 409.
            retry_info = _hydrate_targets([dest], deadline=fallback_deadline).get(dest)
            if retry_info is None:
                raise _cloud_placeholder_error(name) from exc
            if retry_info.st_nlink != 1:
                raise HubStoreError(f"Unmanaged or unavailable mobile file: {name}", 409) from exc
            assert_no_symlink(dest)
            digest = _sha(dest, check_regular_single_link=True)
        if digest not in prior[name]:
            raise HubStoreError(f"Mobile file edited outside Raw Memory: {name}", 409)
        if digest == current.get(name):
            changed.discard(name)

    if before_publish is not None:
        before_publish()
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
        if before_manifest is not None:
            before_manifest()
        _copy_atomic(stage / _MANIFEST, out / _MANIFEST)
    atomic_write_json(receipt, {name: [value] for name, value in current.items()})
    return {
        "output_dir": str(out),
        "manifest_path": str(out / _MANIFEST),
        "files_written": len(changed),
        "files_pruned": len(stale),
    }
