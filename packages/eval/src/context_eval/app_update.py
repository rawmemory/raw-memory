"""Privacy-first local-cached release update checker for Raw Memory.app & Workbench.

Checks the official edge release manifest (`RELEASE_MANIFEST.json`) with a
GitHub Releases fallback using a plain read-only GET (zero user/device IDs).
Results are cached atomically on disk for 6 hours and refreshed in a single-flight
background thread when called in `non_blocking=True` mode so `/api/menubar/pulse`
never blocks on network I/O.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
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
MAX_VERSION_LEN = 64
MAX_UPDATE_RESPONSE_BYTES = 256 * 1024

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
_SAFE_VERSION_RE = re.compile(
    r"^[vV]?\d+\.\d+(?:\.\d+)?"
    r"(?:[-._]?(?:alpha|beta|rc|dev|a|b)[-._]?\d+)?"
    r"(?:\+[A-Za-z0-9.-]+)?\Z"
)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1"})
_GITHUB_CDN_HOSTS = frozenset(
    {
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_SAFE_FRAGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+\Z")

_REFRESH_LOCK = threading.Lock()
_IN_FLIGHT_KEYS: set[str] = set()


def _is_valid_version(raw: Any) -> bool:
    """Validate strict SemVer/PEP 440 version string (<= 64 chars, zero control chars)."""
    if not isinstance(raw, str):
        return False
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return False
    text = raw.strip(" ")
    if not text or len(text) > MAX_VERSION_LEN:
        return False
    return bool(_SAFE_VERSION_RE.fullmatch(text)) and parse_version_tuple(text) is not None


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


def _parse_safe_url(url: Any) -> tuple[urllib.parse.ParseResult, str, int | None] | None:
    """Parse and pre-validate a URL, rejecting control chars, whitespace, backslashes, userinfo, and invalid ports."""
    if not isinstance(url, str):
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        return None
    raw = url.strip(" ")
    if not raw or len(raw) > 2048:
        return None
    if "\\" in raw or any(ch.isspace() for ch in raw):
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
        port = parsed.port
    except ValueError:
        return None
    if parsed.username or parsed.password or "@" in parsed.netloc:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None
    return parsed, host, port


def _has_safe_path_segments(
    path: str,
    *,
    required_prefix: tuple[str, ...] = (),
    min_segments: int = 0,
) -> bool:
    """Ensure a URL path has no traversal (`..`/`.`), backslashes, or control chars even after repeated unquoting."""
    if not path or not path.startswith("/"):
        return False
    current = path
    for _ in range(3):
        if "\\" in current or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in current):
            return False
        trimmed = current.lstrip("/")
        if trimmed.endswith("/"):
            trimmed = trimmed[:-1]
        segments = trimmed.split("/") if trimmed else []
        if len(segments) < max(len(required_prefix), min_segments):
            return False
        if required_prefix and tuple(segments[: len(required_prefix)]) != required_prefix:
            return False
        if any(not seg or seg in (".", "..") for seg in segments):
            return False
        decoded = urllib.parse.unquote(current)
        if decoded == current:
            break
        current = decoded
    else:
        return False
    return True


def _is_loopback_url(url: str) -> bool:
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, _ = info
    return parsed.scheme in ("http", "https") and host in _LOOPBACK_HOSTS and not parsed.fragment


def _is_rawmemory_github_url(url: str) -> bool:
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    return (
        parsed.scheme == "https"
        and port in (None, 443)
        and host == "github.com"
        and not parsed.fragment
        and _has_safe_path_segments(parsed.path, required_prefix=("rawmemory",), min_segments=2)
    )


def _is_github_cdn_url(url: str) -> bool:
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    return (
        parsed.scheme == "https"
        and port in (None, 443)
        and host in _GITHUB_CDN_HOSTS
        and not parsed.fragment
        and _has_safe_path_segments(parsed.path, min_segments=1)
    )


def _is_allowed_update_url(url: str, *, allow_loopback: bool = True) -> bool:
    """Validate that an update-check URL targets official HTTPS release hosts (or explicit loopback)."""
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    if parsed.fragment:
        return False
    if host in _LOOPBACK_HOSTS:
        return allow_loopback and parsed.scheme in ("http", "https")
    if parsed.scheme != "https" or port not in (None, 443):
        return False
    if host == "rawmemory.app":
        return _has_safe_path_segments(parsed.path, min_segments=1)
    if host == "api.github.com":
        return _has_safe_path_segments(
            parsed.path,
            required_prefix=("repos", "rawmemory"),
            min_segments=3,
        )
    if host in ("github.com", "raw.githubusercontent.com"):
        return _has_safe_path_segments(
            parsed.path,
            required_prefix=("rawmemory",),
            min_segments=2,
        )
    return False


class _ValidatedUpdateRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler blocking scheme downgrades and untrusted hosts."""

    def __init__(self, validator: Callable[[str, str], bool]) -> None:
        super().__init__()
        self._validator = validator

    def redirect_request(  # noqa: D102
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not self._validator(req.full_url, resolved):
            raise urllib.error.URLError("Blocked untrusted redirect")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _http_get_json(url: str, timeout_s: float = 5.0) -> dict[str, Any] | None:
    if not _is_allowed_update_url(url, allow_loopback=True):
        return None
    allow_loopback = _is_loopback_url(url)
    saw_github_hop = [_is_rawmemory_github_url(url)]

    def _redirect_allowed(from_url: str, to_url: str) -> bool:
        src_info = _parse_safe_url(from_url)
        dst_info = _parse_safe_url(to_url)
        if src_info is None or dst_info is None:
            return False
        # Never allow HTTPS -> HTTP scheme downgrade.
        if src_info[0].scheme == "https" and dst_info[0].scheme != "https":
            return False
        if _is_rawmemory_github_url(from_url):
            saw_github_hop[0] = True
        if _is_allowed_update_url(to_url, allow_loopback=allow_loopback):
            if _is_rawmemory_github_url(to_url):
                saw_github_hop[0] = True
            return True
        return (
            saw_github_hop[0]
            and (_is_rawmemory_github_url(from_url) or _is_github_cdn_url(from_url))
            and _is_github_cdn_url(to_url)
        )

    handlers: list[Any] = [_ValidatedUpdateRedirectHandler(_redirect_allowed)]
    if allow_loopback:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "raw-memory-updater/1.0",
        },
        method="GET",
    )
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            if getattr(resp, "status", 200) >= 400:
                return None
            raw_bytes = resp.read(MAX_UPDATE_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_UPDATE_RESPONSE_BYTES:
                return None
            raw = raw_bytes.decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ValueError, OSError):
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


_UNSAFE_URL_CHARS = frozenset("@<>\"'`\\")


def _sanitize_release_url(raw: Any) -> str:
    if not isinstance(raw, str):
        return DEFAULT_RELEASE_PAGE_URL
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch in _UNSAFE_URL_CHARS for ch in raw):
        return DEFAULT_RELEASE_PAGE_URL
    url = raw.strip(" ")
    info = _parse_safe_url(url)
    if info is None:
        return DEFAULT_RELEASE_PAGE_URL
    parsed, host, port = info
    if parsed.scheme != "https" or port not in (None, 443) or parsed.query:
        return DEFAULT_RELEASE_PAGE_URL
    if parsed.fragment and not _SAFE_FRAGMENT_RE.fullmatch(parsed.fragment):
        return DEFAULT_RELEASE_PAGE_URL
    if host == "rawmemory.app" and _has_safe_path_segments(parsed.path, min_segments=1):
        return url
    if host == "github.com" and _has_safe_path_segments(
        parsed.path,
        required_prefix=("rawmemory",),
        min_segments=2,
    ):
        return url
    return DEFAULT_RELEASE_PAGE_URL


def is_standalone_runtime() -> bool:
    """The signed app includes a marker even when opened outside the native host."""
    return (Path(sys.prefix) / ".raw-memory-bundled").is_file()


def _extract_from_manifest(doc: dict[str, Any]) -> dict[str, Any] | None:
    raw_tag = doc.get("release_tag") or doc.get("latest_version")
    if not _is_valid_version(raw_tag):
        return None
    tag = str(raw_tag).strip(" ")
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
    raw_tag = doc.get("tag_name")
    if not _is_valid_version(raw_tag):
        return None
    tag = str(raw_tag).strip(" ")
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


def _cache_checked_at_ms(cache: dict[str, Any]) -> int:
    """Invalid timestamps must not break either the UI or the refresh decision."""
    try:
        return max(0, int(cache.get("checked_at_ms") or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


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
    raw_latest = cache.get("latest_version")
    latest = raw_latest.strip(" ") if _is_valid_version(raw_latest) else ""
    raw_dismissed = cache.get("dismissed_version")
    dismissed_ver = raw_dismissed.strip(" ") if _is_valid_version(raw_dismissed) else ""
    checked_at_ms = _cache_checked_at_ms(cache)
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
    checked_at_ms = _cache_checked_at_ms(cache)
    is_fresh = checked_at_ms > 0 and 0 <= now_ms - checked_at_ms < CACHE_TTL_MS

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
    raw_target: Any = version if (version is not None and version != "") else cache.get("latest_version")
    if _is_valid_version(raw_target):
        cache["dismissed_version"] = str(raw_target).strip(" ")
        _write_cache_atomic(data_dir, cache)
    return _build_response(current_version, cache, offline=False)
