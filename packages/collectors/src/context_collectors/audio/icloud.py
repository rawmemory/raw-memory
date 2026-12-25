"""Inventory and integrity checks for native, day-partitioned Recordings folders."""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from context_hub.atomic_io import atomic_write_json, read_json_dict_safe
from context_hub.cloud_files import is_placeholder, local_file_stat, safe_directory

_DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DEFAULT_AUDIO_ICLOUD_CONFIG: dict[str, Any] = {
    "auto_download_recent": True,
    "recent_window_days": 7,
    "max_downloads_per_sync": 12,
    "max_download_bytes_per_sync": 0,
    "auto_evict_after_ingest": False,
    "keep_local_days": 3,
}


def default_audio_icloud_config_path(data_dir: Path | None = None) -> Path:
    """Return `<data_dir>/audio_icloud_config.json`."""
    if data_dir is not None:
        root = Path(data_dir)
    else:
        env_dir = os.environ.get("CONTEXT_HUB_DATA_DIR", "").strip()
        root = Path(env_dir) if env_dir else (Path.home() / ".local" / "share" / "context-hub-v2")
    return root.expanduser() / "audio_icloud_config.json"


def _coerce_int(value: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (ValueError, TypeError):
        return default
    return max(lo, min(hi, parsed))


def normalize_audio_icloud_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and clamp user iCloud audio policy settings."""
    src = raw if isinstance(raw, dict) else {}
    auto_dl = src.get("auto_download_recent", DEFAULT_AUDIO_ICLOUD_CONFIG["auto_download_recent"])
    auto_evict = src.get(
        "auto_evict_after_ingest", DEFAULT_AUDIO_ICLOUD_CONFIG["auto_evict_after_ingest"]
    )
    return {
        "auto_download_recent": bool(auto_dl) if isinstance(auto_dl, bool) else True,
        "recent_window_days": _coerce_int(src.get("recent_window_days"), 7, 1, 30),
        "max_downloads_per_sync": _coerce_int(src.get("max_downloads_per_sync"), 12, 0, 100),
        "max_download_bytes_per_sync": _coerce_int(
            src.get("max_download_bytes_per_sync"), 0, 0, 2 * 1024 * 1024 * 1024
        ),
        "auto_evict_after_ingest": bool(auto_evict) if isinstance(auto_evict, bool) else False,
        "keep_local_days": _coerce_int(src.get("keep_local_days"), 3, 0, 365),
    }


def load_audio_icloud_config(
    path: Path | None = None,
    *,
    data_dir: Path | None = None,
    backup_invalid: bool = True,
) -> dict[str, Any]:
    """Load `<data_dir>/audio_icloud_config.json` with fail-closed corrupt JSON handling."""
    target = (
        Path(path).expanduser()
        if path is not None
        else (default_audio_icloud_config_path(data_dir) if data_dir is not None else None)
    )
    if target is None:
        return dict(DEFAULT_AUDIO_ICLOUD_CONFIG)
    raw, is_corrupt = read_json_dict_safe(target, backup_invalid=backup_invalid)
    if is_corrupt:
        # Fail closed on unreadable/corrupt/non-regular/symlinked config: never auto-download or auto-evict blindly.
        return {
            **DEFAULT_AUDIO_ICLOUD_CONFIG,
            "auto_download_recent": False,
            "auto_evict_after_ingest": False,
        }
    if raw is None:
        return dict(DEFAULT_AUDIO_ICLOUD_CONFIG)
    return normalize_audio_icloud_config(raw)


def save_audio_icloud_config(path: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Atomically persist `audio_icloud_config.json` with mode `0o600`."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    normalized = normalize_audio_icloud_config(config)
    atomic_write_json(target, normalized, mode=0o600)
    return normalized


def is_macos_icloud_path(path: Path) -> bool:
    """Return True when `path` sits inside macOS's native iCloud Drive Mobile Documents root."""
    if sys.platform != "darwin":
        return False
    parts = path.expanduser().parts
    for idx in range(len(parts) - 1):
        if parts[idx] == "Library" and parts[idx + 1] == "Mobile Documents":
            return True
    return False


def _canonical_placeholder_name(name: str) -> str:
    if name.endswith(".icloud"):
        core = name.removesuffix(".icloud")
        return core[1:] if core.startswith(".") else core
    return name


def pending_download_groups(
    root: Path,
    *,
    max_day_age_days: int | None = 7,
    min_day_age_days: int | None = None,
    today: datetime.date | None = None,
) -> list[tuple[Path, list[Path]]]:
    """Return `(canonical_meta_path, placeholder_paths)` ordered newest-day, newest-segment first.

    Purely metadata-based: never opens any file and rejects symlinked roots/directories/files.
    `max_day_age_days` limits to days >= `today - max_day_age_days` (recent window).
    `min_day_age_days` limits to days < `today - min_day_age_days` (historical backlog).
    """
    if not safe_directory(root):
        return []
    ref_day = today or datetime.date.today()
    recent_cutoff: datetime.date | None = None
    if max_day_age_days is not None:
        if max_day_age_days <= 0:
            return []
        recent_cutoff = ref_day - datetime.timedelta(days=max_day_age_days)
    hist_cutoff: datetime.date | None = None
    if min_day_age_days is not None:
        hist_cutoff = ref_day - datetime.timedelta(days=max(0, int(min_day_age_days)))
    try:
        folders = sorted(root.iterdir(), reverse=True)
    except OSError:
        return []

    groups: list[tuple[Path, list[Path]]] = []
    for day in folders:
        if day.name.startswith(".") or day.is_symlink() or not day.is_dir():
            continue
        if recent_cutoff is not None or hist_cutoff is not None:
            if not _DAY_DIR_RE.match(day.name):
                continue
            try:
                day_date = datetime.date.fromisoformat(day.name)
            except ValueError:
                continue
            if recent_cutoff is not None and day_date < recent_cutoff:
                continue
            if hist_cutoff is not None and day_date >= hist_cutoff:
                continue
        try:
            entries = sorted(day.iterdir(), reverse=True)
        except OSError:
            continue
        by_stem: dict[str, list[Path]] = {}
        for p in entries:
            if p.name.startswith(".") and not p.name.endswith(".icloud"):
                continue
            canon = _canonical_placeholder_name(p.name)
            ext = Path(canon).suffix.lower()
            if ext not in {".json", ".m4a", ".caf"}:
                continue
            try:
                info = p.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or not is_placeholder(p, info):
                continue
            stem = Path(canon).stem
            by_stem.setdefault(stem, []).append(p)
        for stem in sorted(by_stem.keys(), reverse=True):
            items = by_stem[stem]
            # Order metadata sidecar before sibling audio inside the same segment group
            items.sort(key=lambda item: (0 if _canonical_placeholder_name(item.name).endswith(".json") else 1, item.name))
            groups.append((day / f"{stem}.json", items))
    return groups


def has_pending_sibling_audio(meta_path: Path) -> bool:
    """Return True if a non-symlink sibling audio file exists as a cloud placeholder."""
    parent = meta_path.parent
    stem = meta_path.stem
    for name in (f"{stem}.m4a", f"{stem}.caf", f".{stem}.m4a.icloud", f".{stem}.caf.icloud"):
        cand = parent / name
        try:
            info = cand.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and is_placeholder(cand, info):
            return True
    return False


def request_icloud_downloads(paths: list[Path], root: Path, *, timeout_s: float = 10.0) -> int:
    """Ask macOS `brctl download` asynchronously to materialize bounded verified iCloud files.

    Never blocks waiting for network transfer (`brctl download` returns in ~20-80ms after
    scheduling background downloads with File Provider / bird). Refuses symlinks, `..`
    traversal, and paths outside `root/<day>/<file>`.
    """
    if not paths or ".." in root.parts:
        return 0
    abs_root = Path(os.path.abspath(root))
    if not safe_directory(abs_root):
        return 0
    try:
        resolved_root = abs_root.resolve(strict=True)
    except OSError:
        return 0
    brctl = shutil.which("brctl") or ("/usr/bin/brctl" if os.access("/usr/bin/brctl", os.X_OK) else None)
    if not brctl:
        return 0
    verified: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if ".." in p.parts or p.name in {"", ".", ".."} or p.is_symlink():
            continue
        day = p.parent
        if (
            day.name in {"", ".", ".."}
            or day.name.startswith(".")
            or day.parent != root
            or day.is_symlink()
            or not day.is_dir()
        ):
            continue
        abs_p = os.path.abspath(p)
        if abs_p in seen:
            continue
        try:
            info = Path(abs_p).stat(follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            resolved_p = Path(abs_p).resolve(strict=True)
        except OSError:
            continue
        if resolved_p.parent.parent != resolved_root:
            continue
        seen.add(abs_p)
        verified.append(abs_p)
    if not verified:
        return 0

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    try:
        proc = subprocess.run(
            [brctl, "download", "--", *verified],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode == 0:
            return len(verified)
    except (OSError, subprocess.SubprocessError):
        return 0

    if len(verified) <= 1:
        return 0

    # Batch call failed fast (e.g. one `.icloud` stub materialized/vanished mid-flight);
    # fall back per-path within the remaining timeout budget so healthy entries still drain.
    succeeded = 0
    for target in verified:
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            break
        try:
            one = subprocess.run(
                [brctl, "download", "--", target],
                capture_output=True,
                text=True,
                timeout=min(remaining, 3.0),
                check=False,
            )
            if one.returncode == 0:
                succeeded += 1
        except (OSError, subprocess.SubprocessError):
            continue
    return succeeded


def evict_ingested_icloud_audio(
    paths: list[Path],
    root: Path,
    *,
    timeout_s: float = 10.0,
    require_icloud_root: bool = True,
) -> int:
    """Release local disk copies of verified-ingested iCloud audio via `brctl evict`.

    Safety invariants:
      - Strictly enforces `safe_directory(root)` and non-symlink checks on root, day folder, and file.
      - Strictly limits targets to materialized `.m4a`/`.caf` files inside `root/YYYY-MM-DD/`.
      - Refuses non-iCloud local directories when `require_icloud_root=True` (never deletes local files).
      - Never calls `unlink()` / `os.remove()`; uses timeout-bounded `brctl evict` only.
    """
    if not paths or ".." in root.parts:
        return 0
    abs_root = Path(os.path.abspath(root))
    if not safe_directory(abs_root):
        return 0
    if require_icloud_root and not is_macos_icloud_path(abs_root):
        return 0
    try:
        resolved_root = abs_root.resolve(strict=True)
    except OSError:
        return 0
    brctl = shutil.which("brctl") or ("/usr/bin/brctl" if os.access("/usr/bin/brctl", os.X_OK) else None)
    if not brctl:
        return 0

    verified: list[str] = []
    seen: set[str] = set()
    for p in paths:
        if (
            ".." in p.parts
            or p.name in {"", ".", ".."}
            or p.name.startswith(".")
            or p.name.endswith(".icloud")
            or p.is_symlink()
        ):
            continue
        if p.suffix.lower() not in {".m4a", ".caf"}:
            continue
        day = p.parent
        if (
            not _DAY_DIR_RE.match(day.name)
            or day.parent != root
            or day.is_symlink()
            or not day.is_dir()
        ):
            continue
        try:
            datetime.date.fromisoformat(day.name)
        except ValueError:
            continue
        abs_p = os.path.abspath(p)
        if abs_p in seen:
            continue
        cand = Path(abs_p)
        # Only evict materialized ordinary local files (skip already-dataless stubs)
        if local_file_stat(cand) is None:
            continue
        try:
            resolved_p = cand.resolve(strict=True)
        except OSError:
            continue
        if resolved_p.parent.parent != resolved_root:
            continue
        seen.add(abs_p)
        verified.append(abs_p)
    if not verified:
        return 0

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    try:
        proc = subprocess.run(
            [brctl, "evict", "--", *verified],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if proc.returncode == 0:
            return len(verified)
    except (OSError, subprocess.SubprocessError):
        return 0

    if len(verified) <= 1:
        return 0

    succeeded = 0
    for target in verified:
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            break
        try:
            one = subprocess.run(
                [brctl, "evict", "--", target],
                capture_output=True,
                text=True,
                timeout=min(remaining, 3.0),
                check=False,
            )
            if one.returncode == 0:
                succeeded += 1
        except (OSError, subprocess.SubprocessError):
            continue
    return succeeded


def is_day_in_recent_window(
    day_name: str,
    recent_window_days: int | None,
    *,
    today: datetime.date | None = None,
) -> bool:
    """Return True when `day_name` (`YYYY-MM-DD`) lies inside `recent_window_days`.

    - `None`: every valid `YYYY-MM-DD` folder is considered recent.
    - `<= 0`: no folder is considered recent.
    - `> 0`: `day_date >= ref_day - timedelta(days=win_days)`.
    """
    if not _DAY_DIR_RE.match(day_name):
        return False
    try:
        day_date = datetime.date.fromisoformat(day_name)
    except ValueError:
        return False
    if recent_window_days is None:
        return True
    win_days = int(recent_window_days)
    if win_days <= 0:
        return False
    ref_day = today or datetime.date.today()
    return day_date >= ref_day - datetime.timedelta(days=win_days)


def recording_inventory(
    root: Path,
    *,
    recent_window_days: int | None = 7,
    today: datetime.date | None = None,
    terminal_source_keys: set[str] | None = None,
) -> tuple[list[Path], dict[str, int]]:
    """Return resident sidecars (newest day first) and aggregate availability, without file reads.

    When `terminal_source_keys` is supplied (read-only checkpoint keys for already-ingested,
    silence-skipped, or dedup-superseded segments), evicted placeholders belonging to those
    completed segments are counted under `audio_evicted_ingested` instead of actionable
    pending downloads so post-ingest eviction never leaves permanent false-yellow backlog.
    """
    counts: Counter[str] = Counter(
        day_folders=0,
        metadata_pending_download=0,
        audio_pending_download=0,
        metadata_local=0,
        audio_local=0,
        audio_evicted_ingested=0,
        recent_metadata_pending_download=0,
        recent_audio_pending_download=0,
        recent_pending_download=0,
        historical_metadata_pending_download=0,
        historical_audio_pending_download=0,
        historical_pending_download=0,
    )
    sidecars = []
    if root.is_symlink() or not root.is_dir():
        return [], dict(counts)
    ref_day = today or datetime.date.today()
    try:
        folders = sorted(root.iterdir(), reverse=True)
    except OSError:
        counts["unreadable"] += 1
        return [], dict(counts)
    for day in folders:
        if day.name.startswith(".") or day.is_symlink() or not day.is_dir():
            continue
        counts["day_folders"] += 1
        is_recent = is_day_in_recent_window(day.name, recent_window_days, today=ref_day)
        try:
            paths = sorted(day.iterdir())
        except OSError:
            counts["unreadable"] += 1
            continue
        pending_stems: set[str] = set()
        for p in paths:
            if p.name.startswith(".") and not p.name.endswith(".icloud"):
                continue
            canon = _canonical_placeholder_name(p.name)
            ext = Path(canon).suffix.lower()
            if ext not in {".json", ".m4a", ".caf"}:
                continue
            try:
                info = p.stat(follow_symlinks=False)
            except OSError:
                counts["unreadable"] += 1
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            group = "metadata" if ext == ".json" else "audio"
            pending = is_placeholder(p, info)
            if pending:
                stem = Path(canon).stem
                source_key = f"icloud:{root}/{day.name}/{stem}.json"
                if terminal_source_keys and source_key in terminal_source_keys:
                    if group == "audio":
                        counts["audio_evicted_ingested"] += 1
                    continue
                counts[f"{group}_pending_download"] += 1
                pending_stems.add(stem)
                prefix = "recent_" if is_recent else "historical_"
                counts[f"{prefix}{group}_pending_download"] += 1
            else:
                counts[f"{group}_local"] += 1
                if group == "metadata":
                    sidecars.append(p)
        if pending_stems:
            counts["recent_pending_download" if is_recent else "historical_pending_download"] += len(
                pending_stems
            )
    return sidecars, dict(counts)


INBOX_AUDIO_SUFFIXES = (".m4a", ".caf", ".wav", ".mp3", ".ogg", ".opus")


def inbox_outcome(cursor: dict[str, Any]) -> bool | None:
    """A negative result is final only after a completed transcription pass."""
    has_text = cursor.get("has_transcript")
    if has_text is True or (has_text is False and cursor.get("asr_done") is True):
        return has_text
    return None


def sibling_assets(
    meta: Path, *, inbox: bool = False, file_name: str | None = None,
) -> dict[str, list[int]]:
    """Sidecar-only checkpoints miss late downloads, transcript corrections and re-evictions."""
    result: dict[str, list[int]] = {}
    allowed_audio = INBOX_AUDIO_SUFFIXES if inbox else (".m4a", ".caf")
    for ext in INBOX_AUDIO_SUFFIXES if inbox else (".txt", ".m4a", ".caf"):
        info = local_file_stat(meta.with_suffix(ext))
        if info is not None:
            result[ext] = [info.st_ino, info.st_size, info.st_mtime_ns]
    if file_name:
        base = Path(str(file_name)).name
        ext = Path(base).suffix.lower()
        if base and not base.startswith(".") and ext in allowed_audio:
            cand = meta.parent / base
            if cand != meta.with_suffix(ext):
                info = local_file_stat(cand)
                if info is not None:
                    result[ext] = [info.st_ino, info.st_size, info.st_mtime_ns]
    return result


def _sha256(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{64}", value):
        return value.lower()
    return None


def _byte_count(value: Any) -> int | None:
    return value if type(value) is int and 0 < value < (1 << 63) else None


def receipt_fields(manifest: dict[str, Any], *, verified: bool = False) -> dict[str, Any]:
    """Only the playback artifact can be checked here. Its pre-transcode parent is declared."""
    fields: dict[str, Any] = {}
    if digest := _sha256(manifest.get("sha256")):
        fields["audio_sha256"] = digest
        fields["audio_verification"] = "sha256_verified" if verified else "manifest_only"
    if size := _byte_count(manifest.get("byteCount")):
        fields["audio_bytes"] = size
    if original := _sha256(manifest.get("sourceSHA256")):
        fields["source_audio_sha256"] = original
        fields["source_audio_verification"] = "manifest_only"
        if original_size := _byte_count(manifest.get("originalByteCount")):
            fields["source_audio_bytes"] = original_size
    return fields


def _revision(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def same_revision(path: Path, expected: os.stat_result) -> bool:
    latest = local_file_stat(path)
    return latest is not None and _revision(latest) == _revision(expected)


@dataclass(frozen=True)
class AudioCheck:
    path: Path | None
    revision: tuple[int, ...] = ()
    verified: bool = False

    def current(self) -> bool:
        """Files may be evicted or replaced while the transcriber runs."""
        if self.path is None:
            return True
        info = local_file_stat(self.path)
        return info is not None and _revision(info) == self.revision


def check_audio_file(path: Path | None, manifest: dict[str, Any]) -> AudioCheck | None:
    """Accept text-only delivery without claiming a local check. Reject partial native audio."""
    if path is None:
        return AudioCheck(None)
    info = local_file_stat(path)
    if not info or info.st_size <= 0:
        return None
    revision = _revision(info)
    expected = _sha256(manifest.get("sha256"))
    native = str(manifest.get("schemaVersion", 1)).strip() != "1"
    if not expected:
        # Old companions also emitted short, non-cryptographic identifiers.
        if native or len(str(manifest.get("sha256") or "")) >= 64:
            return None
        return AudioCheck(path, revision)
    if (native or "byteCount" in manifest) and _byte_count(manifest.get("byteCount")) != info.st_size:
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if _revision(os.fstat(stream.fileno())) != revision:
                return None
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                return None
    except OSError:
        return None
    check = AudioCheck(path, revision, verified=True)
    return check if check.current() else None


def audio_matches_manifest(path: Path, manifest: dict[str, Any]) -> bool:
    """Compatibility predicate for callers that do not consume verification details."""
    return check_audio_file(path, manifest) is not None
