"""Privacy-first local-cached release update checker for Raw Memory.app & Workbench.

Checks the official edge release manifest (`RELEASE_MANIFEST.json`) with a
GitHub Releases fallback using a plain read-only GET (zero user/device IDs).
Results are cached atomically on disk for 6 hours and refreshed in a single-flight
background thread when called in `non_blocking=True` mode so `/api/menubar/pulse`
never blocks on network I/O.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from context_hub.atomic_io import read_json_dict_safe

DEFAULT_MANIFEST_URL = "https://rawmemory.app/install-assets/RELEASE_MANIFEST.json"
DEFAULT_GITHUB_LATEST_URL = (
    "https://api.github.com/repos/rawmemory/raw-memory/releases/latest"
)
DEFAULT_RELEASE_PAGE_URL = "https://rawmemory.app/beta"
# Compatibility for clients that display this field. Never relay a manifest or
# cached command to the clipboard. The only suggested operation is a read check.
DEFAULT_INSTALL_COMMAND = "raw-memory upgrade --check"
STANDALONE_PAGE = "https://rawmemory.app/zh/beta#standalone"
CACHE_TTL_MS = 6 * 3600 * 1000  # 6 hours
CACHE_FILENAME = "update_check_cache.json"

_STAGE_RANK = {
    "dev": -1,
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "rc": 2,
    "final": 3,
}

_VERSION_RE = re.compile(
    r"^\s*v?"
    r"(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?"
    r"(?:[-._]?(?P<stage>alpha|beta|rc|dev|a|b)[-._]?(?P<pre>\d+)?)?"
    r"(?:\+.*)?\s*$",
    re.IGNORECASE,
)

_REFRESH_LOCK = threading.Lock()
_IN_FLIGHT_KEYS: set[str] = set()


def parse_version_tuple(raw: str | None) -> tuple[int, int, int, int, int] | None:
    """Parse PEP 440 or SemVer release tags into a comparable 5-tuple.

    Examples:
        `0.5.0b4` == `v0.5.0-beta.4` -> `(0, 5, 0, 1, 4)`
        `v0.5.0-beta.5`              -> `(0, 5, 0, 1, 5)`
        `v0.5.0`                     -> `(0, 5, 0, 3, 0)`
    """
    text = str(raw or "").strip()
    if not text:
        return None
    m = _VERSION_RE.match(text)
    if not m:
        return None
    major = int(m.group("major"))
    minor = int(m.group("minor"))
    patch = int(m.group("patch") or 0)
    stage_raw = (m.group("stage") or "").lower()
    if stage_raw:
        stage_rank = _STAGE_RANK.get(stage_raw, 1)
        pre_num = int(m.group("pre") or 0)
    else:
        stage_rank = _STAGE_RANK["final"]
        pre_num = 0
    return (major, minor, patch, stage_rank, pre_num)


def is_newer_version(current: str | None, latest: str | None) -> bool:
    """Return True iff `latest` is strictly newer than `current`."""
    cur_t = parse_version_tuple(current)
    lat_t = parse_version_tuple(latest)
    if cur_t is None or lat_t is None:
        return False
    return lat_t > cur_t


def _cache_path(data_dir: Path) -> Path:
    return Path(data_dir) / CACHE_FILENAME


def _read_cache(data_dir: Path) -> dict[str, Any]:
    path = _cache_path(data_dir)
    raw, corrupt = read_json_dict_safe(path)
    if corrupt or not isinstance(raw, dict):
        return {}
    return raw


def _write_cache_atomic(data_dir: Path, payload: dict[str, Any]) -> None:
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    path = _cache_path(root)
    fd, tmp_name = tempfile.mkstemp(prefix=".update_cache.", suffix=".tmp", dir=str(root))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _http_get_json(url: str, timeout_s: float = 5.0) -> dict[str, Any] | None:
    if not url or not (url.startswith("https://") or url.startswith("http://127.0.0.1") or url.startswith("http://localhost")):
        return None
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "raw-memory-updater/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 200) >= 400:
                return None
            raw = resp.read(256 * 1024).decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def _summarize_release_notes(text: str, max_chars: int = 240) -> str:
    lines: list[str] = []
    in_fence = False
    for ln in str(text or "").splitlines():
        clean = ln.strip()
        if clean.startswith("```") or clean.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not clean or clean.startswith("#") or clean.startswith("---"):
            continue
        clean = re.sub(r"^[-*•]\s*", "", clean)
        clean = re.sub(r"`([^`]+)`", r"\1", clean)
        clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", clean)
        if clean:
            lines.append(clean)
        if len(lines) >= 2:
            break
    joined = " · ".join(lines).strip()
    if len(joined) > max_chars:
        return joined[: max_chars - 1].rstrip() + "…"
    return joined


_SAFE_RELEASE_URL_PREFIXES = (
    "https://rawmemory.app/",
    "https://github.com/rawmemory/",
)


def _sanitize_release_url(raw: Any) -> str:
    url = str(raw or "").strip()
    if any(url.startswith(prefix) for prefix in _SAFE_RELEASE_URL_PREFIXES):
        return url
    return DEFAULT_RELEASE_PAGE_URL


def is_standalone_runtime() -> bool:
    """The signed app includes a marker even when opened outside the native host."""
    return (Path(sys.prefix) / ".raw-memory-bundled").is_file()


def _extract_from_manifest(doc: dict[str, Any]) -> dict[str, Any] | None:
    tag = str(doc.get("release_tag") or doc.get("latest_version") or "").strip()
    if not tag or parse_version_tuple(tag) is None:
        return None
    notes = str(doc.get("release_notes") or doc.get("summary") or "").strip()
    if not notes and isinstance(doc.get("assets"), list):
        for asset in doc["assets"]:
            if isinstance(asset, dict) and asset.get("kind") == "python_wheel":
                notes = str(asset.get("description") or "").strip()
                break
    return {
        "latest_version": tag,
        "release_notes": _summarize_release_notes(notes),
        "release_url": _sanitize_release_url(doc.get("release_url") or doc.get("beta_portal_url")),
        "install_command": DEFAULT_INSTALL_COMMAND,
        "source": "manifest",
    }


def _extract_from_github(doc: dict[str, Any]) -> dict[str, Any] | None:
    tag = str(doc.get("tag_name") or "").strip()
    if not tag or parse_version_tuple(tag) is None:
        return None
    return {
        "latest_version": tag,
        "release_notes": _summarize_release_notes(str(doc.get("body") or doc.get("name") or "")),
        "release_url": _sanitize_release_url(doc.get("html_url")),
        "install_command": DEFAULT_INSTALL_COMMAND,
        "source": "github",
    }


def _fetch_remote_release_info(
    *,
    manifest_url: str | None = None,
    github_url: str | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    m_url = (manifest_url or os.environ.get("RAWMEMORY_UPDATE_MANIFEST_URL") or DEFAULT_MANIFEST_URL).strip()
    doc = _http_get_json(m_url, timeout_s=timeout_s)
    if doc:
        parsed = _extract_from_manifest(doc)
        if parsed:
            return parsed

    if github_url is not None:
        g_url = github_url.strip()
    elif manifest_url or os.environ.get("RAWMEMORY_UPDATE_MANIFEST_URL"):
        g_url = (os.environ.get("RAWMEMORY_UPDATE_GITHUB_URL") or "").strip()
    else:
        g_url = (os.environ.get("RAWMEMORY_UPDATE_GITHUB_URL") or DEFAULT_GITHUB_LATEST_URL).strip()

    if g_url:
        gh_doc = _http_get_json(g_url, timeout_s=timeout_s)
        if gh_doc:
            parsed = _extract_from_github(gh_doc)
            if parsed:
                return parsed
    return None


def _build_response(
    current_version: str,
    cache: dict[str, Any],
    *,
    offline: bool = False,
) -> dict[str, Any]:
    standalone = is_standalone_runtime()
    # A shared data directory may contain another installation's CLI release cache.
    if standalone:
        cache = {}
    latest = str(cache.get("latest_version") or "").strip()
    dismissed_ver = str(cache.get("dismissed_version") or "").strip()
    checked_at_ms = int(cache.get("checked_at_ms") or 0)
    avail = is_newer_version(current_version, latest) if latest else False
    is_dismissed = bool(
        avail
        and dismissed_ver
        and (dismissed_ver == latest or not is_newer_version(dismissed_ver, latest))
    )
    return {
        "ok": True,
        "current_version": str(current_version or ""),
        "latest_version": latest,
        "update_available": avail,
        "dismissed": is_dismissed,
        "dismissed_version": dismissed_ver,
        "release_notes": str(cache.get("release_notes") or ""),
        "release_url": STANDALONE_PAGE if standalone else _sanitize_release_url(cache.get("release_url")),
        "install_command": "" if standalone else DEFAULT_INSTALL_COMMAND,
        "install_channel": "standalone" if standalone else "cli",
        "check_disabled": standalone or os.environ.get("RAWMEMORY_UPDATE_CHECK_DISABLED") == "1",
        "checked_at_ms": checked_at_ms,
        "checked": checked_at_ms > 0,
        "source": str(cache.get("source") or ""),
        "offline": bool(offline),
    }


def _refresh_cache_sync(
    data_dir: Path,
    *,
    manifest_url: str | None = None,
    github_url: str | None = None,
    timeout_s: float = 5.0,
) -> tuple[dict[str, Any], bool]:
    existing = _read_cache(data_dir)
    fetched = _fetch_remote_release_info(
        manifest_url=manifest_url,
        github_url=github_url,
        timeout_s=timeout_s,
    )
    now_ms = int(time.time() * 1000)
    if fetched is None:
        return existing, True
    merged = {
        **existing,
        **fetched,
        "checked_at_ms": now_ms,
    }
    with contextlib.suppress(OSError):
        _write_cache_atomic(data_dir, merged)
    return merged, False


def _trigger_background_refresh(
    data_dir: Path,
    *,
    manifest_url: str | None = None,
    github_url: str | None = None,
    timeout_s: float = 5.0,
) -> None:
    key = str(Path(data_dir).resolve())
    with _REFRESH_LOCK:
        if key in _IN_FLIGHT_KEYS:
            return
        _IN_FLIGHT_KEYS.add(key)

    def _worker() -> None:
        try:
            _refresh_cache_sync(
                data_dir,
                manifest_url=manifest_url,
                github_url=github_url,
                timeout_s=timeout_s,
            )
        finally:
            with _REFRESH_LOCK:
                _IN_FLIGHT_KEYS.discard(key)

    threading.Thread(target=_worker, name="rawmemory-update-check", daemon=True).start()


def check_app_update(
    data_dir: Path,
    current_version: str,
    *,
    force: bool = False,
    non_blocking: bool = False,
    manifest_url: str | None = None,
    github_url: str | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Check whether a newer Raw Memory release is available.

    - Respects `RAWMEMORY_UPDATE_CHECK_DISABLED=1`.
    - Returns cached data immediately when within `CACHE_TTL_MS` (6h) unless `force=True`.
    - When `non_blocking=True` and cache is stale/empty, spawns a single-flight background
      refresh thread and returns immediately (guaranteed fast for `/api/menubar/pulse`).
    """
    if is_standalone_runtime():
        return _build_response(current_version, {})
    cache = _read_cache(data_dir)
    if os.environ.get("RAWMEMORY_UPDATE_CHECK_DISABLED") == "1":
        return _build_response(current_version, cache, offline=False)

    has_explicit_test_source = bool(
        manifest_url
        or github_url
        or os.environ.get("RAWMEMORY_UPDATE_MANIFEST_URL")
        or os.environ.get("RAWMEMORY_UPDATE_GITHUB_URL")
    )
    if os.environ.get("PYTEST_CURRENT_TEST") and not has_explicit_test_source and not force:
        return _build_response(current_version, cache, offline=False)

    now_ms = int(time.time() * 1000)
    checked_at_ms = int(cache.get("checked_at_ms") or 0)
    is_fresh = checked_at_ms > 0 and (now_ms - checked_at_ms) < CACHE_TTL_MS

    if not force and is_fresh:
        return _build_response(current_version, cache, offline=False)

    if non_blocking and not force:
        _trigger_background_refresh(
            data_dir,
            manifest_url=manifest_url,
            github_url=github_url,
            timeout_s=timeout_s,
        )
        return _build_response(current_version, cache, offline=False)

    updated_cache, offline = _refresh_cache_sync(
        data_dir,
        manifest_url=manifest_url,
        github_url=github_url,
        timeout_s=timeout_s,
    )
    return _build_response(current_version, updated_cache, offline=offline)


def dismiss_app_update(
    data_dir: Path,
    current_version: str,
    version: str | None = None,
) -> dict[str, Any]:
    """Persist dismissal for a specific release version (re-alerts on newer versions)."""
    if is_standalone_runtime():
        return _build_response(current_version, {})
    cache = _read_cache(data_dir)
    target = str(version or cache.get("latest_version") or "").strip()
    if target:
        cache["dismissed_version"] = target
        _write_cache_atomic(data_dir, cache)
    return _build_response(current_version, cache, offline=False)
