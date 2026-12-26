"""Safe, SHA-256-verified self-upgrade engine and non-blocking CLI update notifier.

Reuses the official `RELEASE_MANIFEST.json` contract and `update_check_cache.json`
from `context_eval.app_update`. Never executes unverified remote shell scripts,
never writes update notices to `stdout`, and stays strictly silent for `mcp`,
`hook-context`, `serve`, `--json`, and non-TTY/agent subprocesses.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import http.client
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

from context_eval.app_update import (
    DEFAULT_INSTALL_COMMAND,
    DEFAULT_MANIFEST_URL,
    DEFAULT_RELEASE_PAGE_URL,
    _build_response,
    _read_cache,
    _sanitize_release_url,
    _summarize_release_notes,
    _write_cache_atomic,
    is_newer_version,
    is_standalone_runtime,
    parse_version_tuple,
)

from .atomic_io import ensure_valid_tempdir, exclusive_file_lock
from .diagnostics_log import package_version

MAX_MANIFEST_BYTES = 512 * 1024
MAX_ASSET_BYTES = 256 * 1024 * 1024  # 256 MiB hard safety cap per artifact
MAX_EXTRACT_BYTES = 128 * 1024 * 1024  # 128 MiB uncompressed cap for MV3 ZIP
MAX_ARCHIVE_MEMBERS = 4096
DOWNLOAD_CHUNK_BYTES = 64 * 1024

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,160}$")
_SAFE_DIST_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
_SAFE_VERSION_TAG_RE = re.compile(
    r"^[vV]?\d+\.\d+(?:\.\d+)?"
    r"(?:[-._]?(?:alpha|beta|rc|dev|a|b)[-._]?\d+)?"
    r"(?:\+[A-Za-z0-9.-]{1,64})?$"
)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_UNSAFE_TERM_CHARS_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]"
)

_EXPECTED_KIND_SUFFIXES: dict[str, str] = {
    "python_wheel": ".whl",
    "browser_mv3_zip": ".zip",
    "macos_desktop_dmg": ".dmg",
}
_CLI_BIN_NAMES = ("raw-memory", "raw-memory-eval", "raw-collectors", "raw-vault")
CANONICAL_MACOS_BUNDLE_IDS = frozenset(
    {
        "app.rawmemory.desktop",
        "app.rawmemory.desktop.standalone",
    }
)
REQUIRED_MACOS_ENTITLEMENTS = (
    "com.apple.security.personal-information.calendars",
    "com.apple.security.automation.apple-events",
)
MAX_INFO_PLIST_BYTES = 1024 * 1024  # 1 MiB cap for app Info.plist

_ALLOWED_REMOTE_MANIFEST_HOSTS = frozenset(
    {
        "rawmemory.app",
        "github.com",
        "raw.githubusercontent.com",
    }
)
_GITHUB_CDN_HOSTS = frozenset(
    {
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_ALLOWED_REMOTE_ASSET_HOSTS = frozenset(
    {
        "rawmemory.app",
        "github.com",
        *_GITHUB_CDN_HOSTS,
    }
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

SILENT_UPDATE_NOTICE_COMMANDS = frozenset(
    {
        "mcp",
        "hook-context",
        "serve",
        "upgrade",
        "curate-prompt",
        "dream-prompt",
        "mobile-bridge",
    }
)


def sanitize_terminal_text(text: Any, *, max_chars: int = 512) -> str:
    """Strip ANSI escape sequences, C0/C1 control chars, and Unicode BiDi overrides."""
    s = str(text or "")
    s = _ANSI_OSC_RE.sub("", s)
    s = _ANSI_CSI_RE.sub("", s)
    s = _ANSI_ESC_RE.sub("", s)
    s = _UNSAFE_TERM_CHARS_RE.sub(" ", s)
    s = " ".join(s.split())
    if max_chars > 0 and len(s) > max_chars:
        return s[: max_chars - 1].rstrip() + "…"
    return s


def is_safe_version_tag(raw: Any) -> bool:
    """Verify a version tag is printable, bounded, and parseable without control chars."""
    text = str(raw or "").strip()
    if not text or len(text) > 96:
        return False
    return bool(_SAFE_VERSION_TAG_RE.match(text)) and parse_version_tuple(text) is not None


class UpgradeError(RuntimeError):
    """Fail-closed upgrade error carrying a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        safe_msg = sanitize_terminal_text(message, max_chars=800)
        super().__init__(safe_msg)
        self.code = code
        self.message = safe_msg


def _parse_safe_url(url: str) -> tuple[urllib.parse.ParseResult, str, int | None] | None:
    """Parse and pre-validate a URL, rejecting control chars, whitespace, backslashes, userinfo, fragments, and bad ports."""
    raw = str(url or "").strip()
    if not raw or len(raw) > 2048:
        return None
    if "\\" in raw or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        return None
    try:
        parsed = urllib.parse.urlparse(raw)
        port = parsed.port
    except ValueError:
        return None
    if parsed.username or parsed.password or parsed.fragment or "@" in parsed.netloc:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None
    return parsed, host, port


def _is_safe_rawmemory_github_path(path: str) -> bool:
    """Ensure a GitHub path stays strictly under `/rawmemory/<repo>/...` even after repeated URL decoding."""
    if not path or not path.startswith("/rawmemory/"):
        return False
    current = path
    for _ in range(3):
        if "\\" in current or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in current):
            return False
        trimmed = current.lstrip("/")
        if trimmed.endswith("/"):
            trimmed = trimmed[:-1]
        segments = trimmed.split("/") if trimmed else []
        if len(segments) < 2 or segments[0] != "rawmemory":
            return False
        if any(not seg or seg in (".", "..") for seg in segments):
            return False
        decoded = urllib.parse.unquote(current)
        if decoded == current:
            break
        current = decoded
    else:
        # Did not converge to a validated fixed point within 3 rounds -> fail closed.
        return False
    return True


def _is_loopback_url(url: str) -> bool:
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, _ = info
    return parsed.scheme in ("http", "https") and host in _LOOPBACK_HOSTS


def _is_rawmemory_github_url(url: str) -> bool:
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    return (
        parsed.scheme == "https"
        and port in (None, 443)
        and host == "github.com"
        and _is_safe_rawmemory_github_path(parsed.path)
    )


def _is_github_cdn_url(url: str) -> bool:
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    return parsed.scheme == "https" and port in (None, 443) and host in _GITHUB_CDN_HOSTS


def is_allowed_manifest_url(url: str, *, allow_loopback: bool = True) -> bool:
    """Validate that a manifest URL targets official HTTPS hosts (or loopback test servers)."""
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    if host in _LOOPBACK_HOSTS:
        return allow_loopback and parsed.scheme in ("http", "https")
    if parsed.scheme != "https" or port not in (None, 443):
        return False
    if host not in _ALLOWED_REMOTE_MANIFEST_HOSTS:
        return False
    if host in ("github.com", "raw.githubusercontent.com"):
        return _is_safe_rawmemory_github_path(parsed.path)
    return True


def is_allowed_asset_url(url: str, *, allow_loopback: bool = False) -> bool:
    """Validate that an asset download URL targets official release hosts (or loopback in tests)."""
    info = _parse_safe_url(url)
    if info is None:
        return False
    parsed, host, port = info
    if host in _LOOPBACK_HOSTS:
        return allow_loopback and parsed.scheme in ("http", "https")
    if parsed.scheme != "https" or port not in (None, 443):
        return False
    if host not in _ALLOWED_REMOTE_ASSET_HOSTS:
        return False
    if host == "github.com":
        return _is_safe_rawmemory_github_path(parsed.path)
    return True


class _ValidatedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed HTTP redirect handler that re-validates every redirect destination."""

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
            raise UpgradeError(
                "UNTRUSTED_REDIRECT",
                f"Blocked redirect to untrusted URL: {sanitize_terminal_text(resolved, max_chars=240)}",
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _open_validated(
    url: str,
    *,
    initial_validator: Callable[[str], bool],
    redirect_validator: Callable[[str, str], bool] | None = None,
    accept: str,
    timeout_s: float,
) -> Any:
    if not initial_validator(url):
        raise UpgradeError(
            "UNTRUSTED_URL",
            f"Refused untrusted release URL: {sanitize_terminal_text(url, max_chars=240)}",
        )
    redir_check = redirect_validator or (lambda _src, dst: initial_validator(dst))
    handlers: list[Any] = [_ValidatedRedirectHandler(redir_check)]
    if _is_loopback_url(url):
        # Never route loopback test/local requests through system HTTP proxies.
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": f"raw-memory-cli/{package_version()}",
        },
        method="GET",
    )
    return opener.open(req, timeout=timeout_s)


def _read_bounded_bytes(resp: Any, *, max_bytes: int, dest_file: Path | None = None) -> tuple[bytes | None, str, int]:
    """Stream response bytes with a hard size limit, optionally writing to `dest_file`."""
    content_length = resp.headers.get("Content-Length")
    if content_length:
        try:
            if int(content_length) > max_bytes:
                raise UpgradeError(
                    "ASSET_TOO_LARGE",
                    f"Artifact exceeds maximum allowed size ({max_bytes} bytes).",
                )
        except ValueError:
            pass

    hasher = hashlib.sha256()
    total = 0
    chunks: list[bytes] = []
    fh = dest_file.open("wb") if dest_file is not None else None
    try:
        while True:
            chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise UpgradeError(
                    "ASSET_TOO_LARGE",
                    f"Artifact stream exceeded maximum allowed size ({max_bytes} bytes).",
                )
            hasher.update(chunk)
            if fh is not None:
                fh.write(chunk)
            else:
                chunks.append(chunk)
        if fh is not None:
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        if fh is not None:
            fh.close()
    return (None if dest_file is not None else b"".join(chunks)), hasher.hexdigest(), total


def _is_compatible_macos_dmg(filename: str) -> tuple[bool, str | None]:
    """Return `(compatible, skip_reason)` for a macOS DMG filename on the current host."""
    if sys.platform != "darwin":
        return False, "non_macos"
    arch = platform.machine().lower()
    lower = filename.lower()
    if any(tok in lower for tok in ("arm64", "aarch64")) and arch != "arm64":
        return False, f"arch_mismatch:{arch}"
    if any(tok in lower for tok in ("x86_64", "amd64", "intel")) and arch not in ("x86_64", "amd64"):
        return False, f"arch_mismatch:{arch}"
    return True, None


def _parse_manifest_document(
    doc: dict[str, Any],
    *,
    allow_loopback_assets: bool,
    local_dir: Path | None,
) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise UpgradeError("INVALID_MANIFEST", "Release manifest must be a JSON object.")
    tag = str(doc.get("release_tag") or doc.get("latest_version") or "").strip()
    if not is_safe_version_tag(tag):
        raise UpgradeError(
            "INVALID_MANIFEST",
            f"Invalid or missing release_tag: {sanitize_terminal_text(tag, max_chars=80)!r}",
        )

    raw_assets = doc.get("assets")
    if not isinstance(raw_assets, list):
        raise UpgradeError("INVALID_MANIFEST", "Release manifest is missing 'assets' list.")

    assets_by_kind: dict[str, dict[str, Any]] = {}
    seen_filenames: set[str] = set()
    for entry in raw_assets:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "").strip()
        filename = str(entry.get("filename") or "").strip()
        sha256 = str(entry.get("sha256") or "").strip().lower()
        dl_url = str(entry.get("release_download_url") or "").strip()
        if not kind:
            continue
        if not filename or not _SAFE_FILENAME_RE.match(filename):
            raise UpgradeError(
                "INVALID_FILENAME",
                f"Manifest asset '{kind}' has an unsafe or missing filename: {filename!r}",
            )
        expected_suffix = _EXPECTED_KIND_SUFFIXES.get(kind)
        if expected_suffix and not filename.lower().endswith(expected_suffix):
            raise UpgradeError(
                "INVALID_FILENAME",
                f"Manifest asset '{kind}' filename '{filename}' must end with '{expected_suffix}'.",
            )
        if filename in seen_filenames:
            raise UpgradeError(
                "DUPLICATE_FILENAME",
                f"Release manifest declares duplicate asset filename: '{filename}'.",
            )
        seen_filenames.add(filename)

        if not _SHA256_RE.match(sha256):
            raise UpgradeError(
                "MISSING_CHECKSUM",
                f"Manifest asset '{filename}' is missing a valid 64-char SHA-256 checksum.",
            )
        if local_dir is None and not is_allowed_asset_url(
            dl_url, allow_loopback=allow_loopback_assets
        ):
            raise UpgradeError(
                "UNTRUSTED_ASSET_URL",
                f"Asset '{filename}' points to untrusted URL: {dl_url}",
            )
        size_raw = entry.get("bytes")
        size_bytes = (
            int(size_raw)
            if isinstance(size_raw, int) and not isinstance(size_raw, bool) and size_raw > 0
            else None
        )
        if size_bytes is not None and size_bytes > MAX_ASSET_BYTES:
            raise UpgradeError("ASSET_TOO_LARGE", f"Asset '{filename}' exceeds size cap.")
        assets_by_kind[kind] = {
            "kind": kind,
            "filename": filename,
            "sha256": sha256,
            "release_download_url": dl_url,
            "bytes": size_bytes,
            "description": sanitize_terminal_text(entry.get("description") or "", max_chars=240),
        }

    if "python_wheel" not in assets_by_kind:
        raise UpgradeError(
            "MISSING_WHEEL_ASSET",
            "Release manifest does not contain a verified 'python_wheel' asset.",
        )

    notes_clean = sanitize_terminal_text(
        _summarize_release_notes(str(doc.get("release_notes") or doc.get("summary") or "")),
        max_chars=240,
    )
    return {
        "release_tag": tag,
        "release_notes": notes_clean,
        "release_url": _sanitize_release_url(
            doc.get("release_url") or doc.get("beta_portal_url") or DEFAULT_RELEASE_PAGE_URL
        ),
        "assets": assets_by_kind,
        "allow_loopback_assets": allow_loopback_assets,
        "source": "local_dir" if local_dir is not None else "manifest",
    }


def _open_local_regular_file(path: Path, *, max_bytes: int, missing_code: str) -> tuple[int, os.stat_result]:
    """Open a local regular file once with `O_NOFOLLOW`, rejecting symlinks, FIFOs, and oversized files."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError as exc:
        raise UpgradeError(missing_code, f"Local file not found: {path}") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise UpgradeError("UNSAFE_SYMLINK", f"Refusing symlinked local file: {path}") from exc
        raise UpgradeError(missing_code, f"Unable to open local file {path}: {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise UpgradeError("UNSAFE_LOCAL_FILE", f"Refusing non-regular local file: {path}")
        if st.st_size > max_bytes:
            raise UpgradeError(
                "ASSET_TOO_LARGE",
                f"Local file exceeds maximum allowed size ({max_bytes} bytes): {path}",
            )
    except Exception:
        os.close(fd)
        raise
    return fd, st


def fetch_release_manifest(
    *,
    manifest_url: str | None = None,
    local_dir: Path | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Load and strictly validate `RELEASE_MANIFEST.json` from local dir or HTTPS."""
    if local_dir is not None:
        base = Path(local_dir).expanduser().resolve()
        manifest_path = base / "RELEASE_MANIFEST.json"
        fd, _ = _open_local_regular_file(
            manifest_path,
            max_bytes=MAX_MANIFEST_BYTES,
            missing_code="MISSING_MANIFEST",
        )
        try:
            with os.fdopen(fd, "rb") as fh:
                raw_bytes = fh.read(MAX_MANIFEST_BYTES + 1)
        except OSError as exc:
            raise UpgradeError("INVALID_MANIFEST", f"Failed to read {manifest_path}: {exc}") from exc
        if len(raw_bytes) > MAX_MANIFEST_BYTES:
            raise UpgradeError(
                "ASSET_TOO_LARGE",
                f"Local manifest exceeds maximum allowed size ({MAX_MANIFEST_BYTES} bytes).",
            )
        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise UpgradeError("INVALID_MANIFEST", f"Failed to parse {manifest_path}: {exc}") from exc
        return _parse_manifest_document(doc, allow_loopback_assets=False, local_dir=base)

    url = (
        manifest_url
        or os.environ.get("RAWMEMORY_UPDATE_MANIFEST_URL")
        or DEFAULT_MANIFEST_URL
    ).strip()
    if not is_allowed_manifest_url(url, allow_loopback=True):
        raise UpgradeError("UNTRUSTED_MANIFEST_URL", f"Refused untrusted manifest URL: {url}")

    allow_loopback = _is_loopback_url(url)
    saw_github_hop = [_is_rawmemory_github_url(url)]

    def _initial_manifest_validator(target_url: str) -> bool:
        return is_allowed_manifest_url(target_url, allow_loopback=allow_loopback)

    def _redirect_manifest_validator(from_url: str, to_url: str) -> bool:
        if _is_rawmemory_github_url(from_url):
            saw_github_hop[0] = True
        if is_allowed_manifest_url(to_url, allow_loopback=allow_loopback):
            if _is_rawmemory_github_url(to_url):
                saw_github_hop[0] = True
            return True
        # GitHub Releases manifest URLs 302-redirect to GitHub release CDN hosts.
        return (
            saw_github_hop[0]
            and (_is_rawmemory_github_url(from_url) or _is_github_cdn_url(from_url))
            and _is_github_cdn_url(to_url)
        )

    try:
        with _open_validated(
            url,
            initial_validator=_initial_manifest_validator,
            redirect_validator=_redirect_manifest_validator,
            accept="application/json",
            timeout_s=timeout_s,
        ) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                raise UpgradeError("MANIFEST_HTTP_ERROR", f"Manifest fetch failed (HTTP {status}).")
            raw_bytes, _, _ = _read_bounded_bytes(resp, max_bytes=MAX_MANIFEST_BYTES)
    except UpgradeError:
        raise
    except urllib.error.HTTPError as exc:
        raise UpgradeError("MANIFEST_HTTP_ERROR", f"Manifest fetch failed (HTTP {exc.code}).") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise UpgradeError("NETWORK_ERROR", f"Unable to fetch release manifest from {url}: {exc}") from exc

    try:
        doc = json.loads((raw_bytes or b"").decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpgradeError("INVALID_MANIFEST", f"Release manifest is not valid JSON: {exc}") from exc

    return _parse_manifest_document(doc, allow_loopback_assets=allow_loopback, local_dir=None)


def _acquire_verified_asset(
    asset: dict[str, Any],
    staging_dir: Path,
    *,
    local_dir: Path | None,
    allow_loopback: bool,
    timeout_s: float = 60.0,
) -> Path:
    """Fetch (or stream-copy from `local_dir`) an artifact and enforce exact SHA-256 verification."""
    kind = str(asset.get("kind") or "asset")
    filename = str(asset["filename"])
    expected_sha = str(asset["sha256"]).lower()
    if not _SAFE_FILENAME_RE.match(filename):
        raise UpgradeError("INVALID_FILENAME", f"Unsafe asset filename: {filename!r}")

    kind_dir = staging_dir / re.sub(r"[^A-Za-z0-9._-]+", "_", kind)
    kind_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = kind_dir / filename
    part = kind_dir / f".{filename}.part"

    if local_dir is not None:
        base = Path(local_dir).expanduser().resolve()
        candidate = base / filename
        if candidate.parent.resolve() != base:
            raise UpgradeError("INVALID_FILENAME", f"Local artifact escapes local_dir: {filename!r}")
        fd, _ = _open_local_regular_file(
            candidate,
            max_bytes=MAX_ASSET_BYTES,
            missing_code="MISSING_LOCAL_ASSET",
        )
        hasher = hashlib.sha256()
        total = 0
        try:
            with os.fdopen(fd, "rb") as src, part.open("wb") as dst:
                while True:
                    chunk = src.read(DOWNLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_ASSET_BYTES:
                        raise UpgradeError(
                            "ASSET_TOO_LARGE",
                            f"Local artifact exceeded size cap ({MAX_ASSET_BYTES} bytes): {filename}",
                        )
                    hasher.update(chunk)
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
        except UpgradeError:
            with contextlib.suppress(OSError):
                part.unlink()
            raise
        except OSError as exc:
            with contextlib.suppress(OSError):
                part.unlink()
            raise UpgradeError("LOCAL_ASSET_READ_ERROR", f"Failed reading local artifact {filename}: {exc}") from exc

        actual_sha = hasher.hexdigest()
        if not hmac.compare_digest(actual_sha.lower(), expected_sha):
            with contextlib.suppress(OSError):
                part.unlink()
            raise UpgradeError(
                "SHA256_MISMATCH",
                f"SHA-256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}",
            )
        os.replace(part, dest)
        return dest

    url = str(asset["release_download_url"])

    def _validator(target_url: str) -> bool:
        return is_allowed_asset_url(target_url, allow_loopback=allow_loopback)

    try:
        with _open_validated(
            url,
            initial_validator=_validator,
            accept="application/octet-stream",
            timeout_s=timeout_s,
        ) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                raise UpgradeError("DOWNLOAD_HTTP_ERROR", f"Download failed for {filename} (HTTP {status}).")
            _, actual_sha, _ = _read_bounded_bytes(resp, max_bytes=MAX_ASSET_BYTES, dest_file=part)
    except UpgradeError:
        with contextlib.suppress(OSError):
            part.unlink()
        raise
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(OSError):
            part.unlink()
        raise UpgradeError("DOWNLOAD_HTTP_ERROR", f"Download failed for {filename} (HTTP {exc.code}).") from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        with contextlib.suppress(OSError):
            part.unlink()
        raise UpgradeError("DOWNLOAD_ERROR", f"Failed to download {filename}: {exc}") from exc

    if not hmac.compare_digest(actual_sha.lower(), expected_sha):
        with contextlib.suppress(OSError):
            part.unlink()
        raise UpgradeError(
            "SHA256_MISMATCH",
            f"SHA-256 mismatch for {filename}: expected {expected_sha}, got {actual_sha}",
        )
    os.replace(part, dest)
    return dest


def _remove_path(path: Path) -> None:
    """Safely remove a symlink, regular file, or directory tree without raising."""
    if not os.path.lexists(path):
        return
    with contextlib.suppress(OSError):
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            shutil.rmtree(path, ignore_errors=True)


def _backup_sqlite_if_exists(data_dir: Path, release_tag: str) -> Path | None:
    """Create a transactionally consistent, owner-only (0o600) online backup of `hub.sqlite3`."""
    root = Path(data_dir).expanduser().resolve()
    db_path = root / "hub.sqlite3"
    if not db_path.is_file():
        return None
    backups_dir = root / "backups"
    try:
        backups_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(backups_dir, 0o700)
    except OSError as exc:
        raise UpgradeError("BACKUP_FAILED", f"Failed to prepare backup directory {backups_dir}: {exc}") from exc

    safe_tag = re.sub(r"[^A-Za-z0-9._-]+", "_", release_tag).strip("_") or "release"
    ts = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{secrets.token_hex(2)}"
    backup_path = backups_dir / f"hub.sqlite3.pre-upgrade-{safe_tag}-{ts}"

    tmp_path: Path | None = None
    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=".hub.sqlite3.pre-upgrade.",
            suffix=".tmp",
            dir=str(backups_dir),
        )
        tmp_path = Path(tmp_name)
        os.chmod(tmp_path, 0o600)
        os.close(fd)

        src_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        src = sqlite3.connect(src_uri, uri=True, timeout=15.0)
        dst = sqlite3.connect(str(tmp_path), timeout=15.0)
        src.backup(dst, pages=256, sleep=0.05)
        dst.commit()
        dst.close()
        dst = None
        src.close()
        src = None
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, backup_path)
        tmp_path = None
        return backup_path
    except (sqlite3.Error, OSError) as exc:
        raise UpgradeError("BACKUP_FAILED", f"Failed to back up hub.sqlite3 before upgrade: {exc}") from exc
    finally:
        if dst is not None:
            with contextlib.suppress(sqlite3.Error):
                dst.close()
        if src is not None:
            with contextlib.suppress(sqlite3.Error):
                src.close()
        if tmp_path is not None:
            _remove_path(tmp_path)


def _find_uv() -> str | None:
    """Locate `uv` via PATH or standard user/Homebrew install locations."""
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "uv",
        Path.home() / ".cargo" / "bin" / "uv",
        Path("/opt/homebrew/bin/uv"),
        Path("/usr/local/bin/uv"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


# The installer keeps its bootstrap outside PATH. Never infer trust from a local
# executable's name, an adjacent sidecar or a previously successful installation.
_PRIVATE_UV_VERSION = "0.14.0"
_PRIVATE_UV_SHA256 = {
    "arm64": "3442c0f9e86bdf9bbbe8f8d4cabf52162716644c322886ef75235bc216882f6a",
    "x86_64": "f4a05091babd76679eadf6c83b51aab487f28af7a9f8e2e54fa4cb0ba1f6b51a",
}


def _verified_private_uv(data_dir: Path) -> str | None:
    runtime = data_dir / "runtime"
    folder = runtime / f".rawmemory-uv-{_PRIVATE_UV_VERSION}"
    candidate = folder / "uv"
    if not os.path.lexists(folder):
        return None
    expected = _PRIVATE_UV_SHA256.get(platform.machine())
    if not expected or runtime.is_symlink() or folder.is_symlink():
        raise UpgradeError("UNSAFE_PRIVATE_UV", "Invalid private uv directory or architecture.")
    fd, _ = _open_local_regular_file(candidate, max_bytes=50_000_000, missing_code="INVALID_PRIVATE_UV")
    with os.fdopen(fd, "rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if not hmac.compare_digest(expected, actual) or not os.access(candidate, os.X_OK):
        raise UpgradeError("INVALID_PRIVATE_UV", "Private uv verification failed. Check the installation.")
    return str(candidate)


def _resolve_target_python(data_dir: Path) -> tuple[Path, bool]:
    """Return `(absolute_python_executable, is_isolated_runtime)` for wheel installation."""
    root = Path(data_dir).expanduser().resolve()
    runtime_py = root / "runtime" / "bin" / "python"
    if runtime_py.is_file() and os.access(runtime_py, os.X_OK):
        return runtime_py, True
    if sys.prefix != sys.base_prefix and Path(sys.executable).is_file():
        return Path(sys.executable).resolve(), False
    raise UpgradeError(
        "NO_ISOLATED_RUNTIME",
        (
            f"No isolated Raw Memory runtime found at {runtime_py} and current Python is not a virtualenv. "
            "For a standalone app, check the signed Mac release at https://rawmemory.app/beta. "
            "For a CLI installation, follow https://rawmemory.app/agent-install.md."
        ),
    )


def _wheel_dist_name(wheel_path: Path) -> str | None:
    stem = wheel_path.name.split("-", 1)[0].strip().replace("_", "-")
    if stem and _SAFE_DIST_NAME_RE.match(stem):
        return stem
    return None


def _install_python_wheel(
    wheel_path: Path,
    *,
    data_dir: Path,
    bin_dir: Path | None = None,
    offline: bool = False,
    reinstall: bool = False,
) -> dict[str, Any]:
    root = Path(data_dir).expanduser().resolve()
    target_py, is_isolated = _resolve_target_python(root)
    uv_bin = _find_uv()
    if is_isolated and (not uv_bin or Path(uv_bin).resolve().is_relative_to(root / "runtime")):
        uv_bin = _verified_private_uv(root) or uv_bin
    env = os.environ.copy()
    dist_name = _wheel_dist_name(wheel_path)
    if uv_bin:
        if is_isolated:
            env.setdefault("UV_LINK_MODE", "copy")
        cmd = [uv_bin, "pip", "install", "--python", str(target_py)]
        if offline:
            cmd.extend(["--offline", "--no-deps"])
        if dist_name:
            cmd.extend(["--reinstall-package", dist_name])
        elif offline or reinstall:
            cmd.append("--reinstall")
        cmd.extend(["--only-binary", ":all:", str(wheel_path)])
    else:
        cmd = [str(target_py), "-m", "pip", "install"]
        if offline:
            cmd.extend(["--no-deps", "--force-reinstall"])
        elif reinstall:
            cmd.extend(["--upgrade", "--no-deps", "--force-reinstall"])
        else:
            cmd.append("--upgrade")
        cmd.extend(["--only-binary", ":all:", str(wheel_path)])

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=300)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise UpgradeError("WHEEL_INSTALL_FAILED", f"Wheel installer execution failed: {exc}") from exc
    if res.returncode != 0:
        detail = sanitize_terminal_text((res.stderr or res.stdout or "").strip()[-600:], max_chars=500)
        raise UpgradeError("WHEEL_INSTALL_FAILED", f"Wheel installation failed (exit {res.returncode}): {detail}")

    symlinks_updated: list[str] = []
    if is_isolated:
        runtime_bin = root / "runtime" / "bin"
        target_bin_dir = (bin_dir or (Path.home() / ".local" / "bin")).expanduser().resolve()
        for bin_name in _CLI_BIN_NAMES:
            runtime_cli = runtime_bin / bin_name
            if not runtime_cli.is_file():
                continue
            target_bin_dir.mkdir(parents=True, exist_ok=True)
            link_path = target_bin_dir / bin_name
            if link_path.is_symlink() or not os.path.lexists(link_path):
                tmp_link = target_bin_dir / f".{bin_name}.tmp.{os.getpid()}.{secrets.token_hex(3)}"
                _remove_path(tmp_link)
                os.symlink(runtime_cli, tmp_link)
                os.replace(tmp_link, link_path)
                symlinks_updated.append(str(link_path))

    primary_symlink = next((p for p in symlinks_updated if Path(p).name == "raw-memory"), None)
    return {
        "python": str(target_py),
        "isolated_runtime": is_isolated,
        "installer": "uv" if uv_bin else "pip",
        "symlink": primary_symlink,
        "symlinks": symlinks_updated,
    }


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    """Extract a ZIP archive safely, blocking zip-slip traversal, special files, symlinks, and zip bombs."""
    dest_root = dest_dir.resolve()
    total_extracted = 0
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise UpgradeError(
                    "UNSAFE_ARCHIVE",
                    f"Archive contains too many entries ({len(infos)} > {MAX_ARCHIVE_MEMBERS}).",
                )
            for info in infos:
                mode = info.external_attr >> 16
                file_type = stat.S_IFMT(mode)
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise UpgradeError(
                        "UNSAFE_ARCHIVE",
                        f"Refusing special/symlink entry inside archive: {info.filename}",
                    )
                member_path = Path(info.filename)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise UpgradeError("UNSAFE_ARCHIVE", f"Refusing unsafe path inside archive: {info.filename}")
                target = (dest_root / member_path).resolve()
                if target != dest_root and dest_root not in target.parents:
                    raise UpgradeError("UNSAFE_ARCHIVE", f"Archive member escapes target dir: {info.filename}")
                if not info.is_dir() and target == dest_root:
                    raise UpgradeError("UNSAFE_ARCHIVE", f"Refusing root-overwriting entry: {info.filename}")

            for info in infos:
                target = (dest_root / Path(info.filename)).resolve()
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    while True:
                        chunk = src.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        total_extracted += len(chunk)
                        if total_extracted > MAX_EXTRACT_BYTES:
                            raise UpgradeError(
                                "UNSAFE_ARCHIVE",
                                f"Archive uncompressed content exceeded {MAX_EXTRACT_BYTES} bytes.",
                            )
                        dst.write(chunk)
    except UpgradeError:
        raise
    except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError) as exc:
        raise UpgradeError("UNSAFE_ARCHIVE", f"Failed to extract archive {zip_path.name}: {exc}") from exc


def _stage_browser_mv3_zip(zip_path: Path, *, data_dir: Path) -> dict[str, Any]:
    """Extract and validate a Browser MV3 ZIP into a same-volume staging directory without mutating live `dist/`."""
    ext_parent = Path(data_dir).expanduser().resolve() / "extensions" / "browser"
    ext_parent.mkdir(parents=True, exist_ok=True)
    target_dist = ext_parent / "dist"
    uniq = f"{int(time.time() * 1000)}-{os.getpid()}-{secrets.token_hex(4)}"
    staging = ext_parent / f".dist.staging-{uniq}"
    backup = ext_parent / f".dist.bak-{uniq}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        _safe_extract_zip(zip_path, staging)
        # Support archives that wrap contents inside a single top-level `dist/` folder
        extracted_dist = staging / "dist"
        source_dir = (
            extracted_dist
            if (
                extracted_dist.is_dir()
                and not extracted_dist.is_symlink()
                and (extracted_dist / "manifest.json").is_file()
            )
            else staging
        )
        manifest_file = source_dir / "manifest.json"
        if not manifest_file.is_file() or manifest_file.is_symlink():
            raise UpgradeError(
                "INVALID_ARCHIVE",
                f"Browser MV3 archive '{zip_path.name}' is missing a regular manifest.json.",
            )
    except Exception:
        _remove_path(staging)
        raise
    return {
        "target_dist": target_dist,
        "staging": staging,
        "source_dir": source_dir,
        "backup": backup,
        "had_previous": False,
        "swapped": False,
    }


def _rollback_staged_browser_mv3(staged: dict[str, Any]) -> None:
    """Restore previous `extensions/browser/dist` (or remove newly created `dist`) on swap/commit failure."""
    target_dist: Path = staged["target_dist"]
    backup: Path = staged["backup"]
    if staged.get("swapped") and os.path.lexists(target_dist):
        _remove_path(target_dist)
        staged["swapped"] = False
    if staged.get("had_previous") and os.path.lexists(backup) and not os.path.lexists(target_dist):
        with contextlib.suppress(OSError):
            os.replace(backup, target_dist)


def _cleanup_staged_browser_mv3(staged: dict[str, Any]) -> None:
    _remove_path(staged["staging"])
    _remove_path(staged["backup"])


def _activate_staged_browser_mv3(staged: dict[str, Any]) -> dict[str, Any]:
    """Atomically swap a pre-staged, verified MV3 directory into live `extensions/browser/dist`."""
    target_dist: Path = staged["target_dist"]
    source_dir: Path = staged["source_dir"]
    backup: Path = staged["backup"]
    if os.path.lexists(target_dist):
        os.replace(target_dist, backup)
        staged["had_previous"] = True
    try:
        os.replace(source_dir, target_dist)
        staged["swapped"] = True
    except Exception:
        _rollback_staged_browser_mv3(staged)
        raise
    return {"path": str(target_dist)}


def _install_browser_mv3_zip(zip_path: Path, *, data_dir: Path) -> dict[str, Any]:
    staged = _stage_browser_mv3_zip(zip_path, data_dir=data_dir)
    try:
        return _activate_staged_browser_mv3(staged)
    finally:
        _cleanup_staged_browser_mv3(staged)


def _verify_macos_app_bundle_id(app_bundle: Path) -> str:
    """Verify `Contents/Info.plist` is a regular plist with Raw Memory's canonical `CFBundleIdentifier`."""
    info_plist = app_bundle / "Contents" / "Info.plist"
    fd, _ = _open_local_regular_file(
        info_plist,
        max_bytes=MAX_INFO_PLIST_BYTES,
        missing_code="INVALID_DMG",
    )
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_INFO_PLIST_BYTES + 1)
    except OSError as exc:
        raise UpgradeError("INVALID_APP_BUNDLE", f"Failed to read {info_plist}: {exc}") from exc
    if len(raw) > MAX_INFO_PLIST_BYTES:
        raise UpgradeError("INVALID_APP_BUNDLE", f"Info.plist exceeds size cap in {app_bundle.name}")
    try:
        info = plistlib.loads(raw)
    except Exception as exc:
        raise UpgradeError(
            "INVALID_APP_BUNDLE",
            f"Malformed Info.plist in {app_bundle.name}: {exc}",
        ) from exc
    bundle_id = info.get("CFBundleIdentifier") if isinstance(info, dict) else None
    if not isinstance(bundle_id, str) or bundle_id not in CANONICAL_MACOS_BUNDLE_IDS:
        raise UpgradeError(
            "INVALID_APP_BUNDLE",
            f"Unexpected CFBundleIdentifier in {app_bundle.name}: {bundle_id!r}",
        )
    return bundle_id


def _verify_macos_app_signature_and_entitlements(staging_app: Path) -> None:
    """Verify strict deep codesign integrity and required embedded macOS entitlements."""
    try:
        verify = subprocess.run(
            ["codesign", "--verify", "--deep", "--strict", str(staging_app)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise UpgradeError("INVALID_APP_SIGNATURE", f"Unable to verify app signature: {exc}") from exc
    if verify.returncode != 0:
        raise UpgradeError(
            "INVALID_APP_SIGNATURE",
            f"Staged Raw Memory.app failed codesign verification: {(verify.stderr or verify.stdout).strip()}",
        )

    try:
        ent_res = subprocess.run(
            ["codesign", "-d", "--entitlements", "-", "--xml", str(staging_app)],
            capture_output=True,
            timeout=15,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise UpgradeError(
            "INVALID_APP_ENTITLEMENTS",
            f"Unable to inspect app entitlements: {exc}",
        ) from exc
    if ent_res.returncode != 0:
        err_txt = (
            ent_res.stderr.decode("utf-8", errors="replace")
            if isinstance(ent_res.stderr, bytes)
            else str(ent_res.stderr or "")
        )
        raise UpgradeError(
            "INVALID_APP_ENTITLEMENTS",
            f"Failed to read embedded entitlements from Raw Memory.app: {err_txt.strip()}",
        )
    raw_ent = (
        ent_res.stdout
        if isinstance(ent_res.stdout, bytes)
        else str(ent_res.stdout or "").encode("utf-8")
    )
    xml_idx = raw_ent.find(b"<?xml")
    if xml_idx > 0:
        raw_ent = raw_ent[xml_idx:]
    if not raw_ent.strip():
        raise UpgradeError(
            "INVALID_APP_ENTITLEMENTS",
            "Staged Raw Memory.app has no embedded entitlements.",
        )
    try:
        ent_plist = plistlib.loads(raw_ent)
    except Exception as exc:
        raise UpgradeError(
            "INVALID_APP_ENTITLEMENTS",
            f"Malformed embedded entitlements plist in Raw Memory.app: {exc}",
        ) from exc
    missing = [
        key
        for key in REQUIRED_MACOS_ENTITLEMENTS
        if not isinstance(ent_plist, dict) or ent_plist.get(key) is not True
    ]
    if missing:
        raise UpgradeError(
            "INVALID_APP_ENTITLEMENTS",
            f"Staged Raw Memory.app missing required entitlements: {', '.join(missing)}",
        )


def _stage_and_verify_macos_dmg(
    dmg_path: Path,
    *,
    apps_dir: Path | None = None,
) -> dict[str, Any]:
    """Mount verified macOS DMG, copy `Raw Memory.app` to staging, and verify Bundle ID, signature, and entitlements."""
    compatible, skip_reason = _is_compatible_macos_dmg(dmg_path.name)
    if not compatible:
        return {"skipped": True, "reason": skip_reason or "incompatible"}

    target_apps = (apps_dir or Path("/Applications")).expanduser()
    if apps_dir is None and not os.access(target_apps, os.W_OK):
        target_apps = Path.home() / "Applications"
    try:
        target_apps.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpgradeError("APP_INSTALL_FAILED", f"Cannot create Applications directory {target_apps}: {exc}") from exc

    app_dest = target_apps / "Raw Memory.app"
    uniq = f"{int(time.time() * 1000)}-{os.getpid()}-{secrets.token_hex(4)}"
    staging_app = target_apps / f".Raw Memory.app.staging-{uniq}"
    backup_app = target_apps / f".Raw Memory.app.bak-{uniq}"

    try:
        ensure_valid_tempdir()
        with tempfile.TemporaryDirectory(prefix="rawmemory-dmg-mnt-") as mnt_str:
            mnt_dir = Path(mnt_str)
            try:
                attach = subprocess.run(
                    [
                        "hdiutil",
                        "attach",
                        "-nobrowse",
                        "-noautoopen",
                        "-readonly",
                        "-mountpoint",
                        str(mnt_dir),
                        str(dmg_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                raise UpgradeError("DMG_MOUNT_FAILED", f"Failed to mount {dmg_path.name}: {exc}") from exc
            if attach.returncode != 0:
                raise UpgradeError(
                    "DMG_MOUNT_FAILED",
                    f"Failed to mount {dmg_path.name}: {(attach.stderr or attach.stdout).strip()}",
                )
            try:
                src_app = mnt_dir / "Raw Memory.app"
                info_plist = src_app / "Contents" / "Info.plist"
                if (
                    src_app.is_symlink()
                    or not src_app.is_dir()
                    or info_plist.is_symlink()
                    or not info_plist.is_file()
                ):
                    raise UpgradeError("INVALID_DMG", f"'Raw Memory.app' not found inside {dmg_path.name}")

                _verify_macos_app_bundle_id(src_app)

                try:
                    ditto = subprocess.run(
                        ["ditto", str(src_app), str(staging_app)],
                        capture_output=True,
                        text=True,
                        timeout=120,
                    )
                except (subprocess.TimeoutExpired, OSError) as exc:
                    raise UpgradeError("APP_COPY_FAILED", f"Failed to stage Raw Memory.app: {exc}") from exc
                if ditto.returncode != 0:
                    raise UpgradeError(
                        "APP_COPY_FAILED",
                        f"Failed to stage Raw Memory.app: {(ditto.stderr or ditto.stdout).strip()}",
                    )
            finally:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                    subprocess.run(
                        ["hdiutil", "detach", str(mnt_dir), "-force"],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )

        # Strip quarantine and verify Bundle ID, signature, and entitlements BEFORE touching any live install.
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            subprocess.run(
                ["xattr", "-dr", "com.apple.quarantine", str(staging_app)],
                capture_output=True,
                text=True,
                timeout=15,
            )
        bundle_id = _verify_macos_app_bundle_id(staging_app)
        _verify_macos_app_signature_and_entitlements(staging_app)
    except Exception:
        _remove_path(staging_app)
        raise

    return {
        "skipped": False,
        "target_apps": target_apps,
        "app_dest": app_dest,
        "staging_app": staging_app,
        "backup_app": backup_app,
        "bundle_id": bundle_id,
    }


def _cleanup_staged_macos_app(staged: dict[str, Any]) -> None:
    if staged.get("skipped"):
        return
    _remove_path(staged["staging_app"])
    _remove_path(staged["backup_app"])


def _activate_staged_macos_app(
    staged: dict[str, Any],
    *,
    relaunch: bool = True,
) -> dict[str, Any]:
    """Atomically swap a pre-verified staged `Raw Memory.app` into Applications and optionally relaunch."""
    if staged.get("skipped"):
        return {"skipped": True, "reason": staged.get("reason") or "incompatible"}

    target_apps: Path = staged["target_apps"]
    app_dest: Path = staged["app_dest"]
    staging_app: Path = staged["staging_app"]
    backup_app: Path = staged["backup_app"]

    # Only quit a live desktop app when replacing the real /Applications or ~/Applications install
    # AND only when RawMemoryApp is actually running.
    is_live_system_apps = target_apps.resolve() in {
        Path("/Applications").resolve(),
        (Path.home() / "Applications").resolve(),
    }
    if is_live_system_apps:
        is_running = False
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            is_running = (
                subprocess.run(["pgrep", "-x", "RawMemoryApp"], capture_output=True, text=True, timeout=5).returncode
                == 0
            )
        if is_running:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                subprocess.run(
                    ["osascript", "-e", 'quit app "Raw Memory"'],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            time.sleep(1.0)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                if (
                    subprocess.run(
                        ["pgrep", "-x", "RawMemoryApp"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    ).returncode
                    == 0
                ):
                    subprocess.run(["pkill", "-x", "RawMemoryApp"], capture_output=True, text=True, timeout=5)
                    time.sleep(0.5)

    if os.path.lexists(app_dest):
        os.replace(app_dest, backup_app)
    try:
        os.replace(staging_app, app_dest)
    except Exception:
        if os.path.lexists(backup_app) and not os.path.lexists(app_dest):
            with contextlib.suppress(OSError):
                os.replace(backup_app, app_dest)
        raise

    with contextlib.suppress(OSError):
        os.utime(app_dest, None)

    launched = False
    if relaunch:
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            launch_res = subprocess.run(
                ["open", "-a", str(app_dest)],
                capture_output=True,
                text=True,
                timeout=15,
            )
            launched = launch_res.returncode == 0

    return {
        "skipped": False,
        "app_path": str(app_dest),
        "launched": launched,
        "bundle_id": staged.get("bundle_id"),
    }


def _install_macos_dmg(
    dmg_path: Path,
    *,
    apps_dir: Path | None = None,
    relaunch: bool = True,
) -> dict[str, Any]:
    """Mount verified macOS DMG, verify bundle ID/signature/entitlements, atomically replace `Raw Memory.app`, and optionally relaunch."""
    staged = _stage_and_verify_macos_dmg(dmg_path, apps_dir=apps_dir)
    try:
        return _activate_staged_macos_app(staged, relaunch=relaunch)
    finally:
        _cleanup_staged_macos_app(staged)


def run_cli_upgrade(
    data_dir: Path,
    *,
    current_version: str | None = None,
    check_only: bool = False,
    dry_run: bool = False,
    force: bool = False,
    skip_app: bool = False,
    no_launch: bool = False,
    apps_dir: Path | None = None,
    bin_dir: Path | None = None,
    local_dir: Path | None = None,
    manifest_url: str | None = None,
    prefetched_manifest: dict[str, Any] | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Check, plan, or execute a SHA-256-verified Raw Memory upgrade."""
    if is_standalone_runtime():
        raise UpgradeError(
            "STANDALONE_RUNTIME",
            "Review the signed standalone Mac release at https://rawmemory.app/zh/beta#standalone.",
        )
    cur_ver = str(current_version or package_version()).strip()
    root = Path(data_dir).expanduser().resolve()
    manifest = (
        prefetched_manifest
        if prefetched_manifest is not None
        else fetch_release_manifest(
            manifest_url=manifest_url,
            local_dir=local_dir,
            timeout_s=min(timeout_s, 15.0),
        )
    )
    target_tag = manifest["release_tag"]
    update_available = is_newer_version(cur_ver, target_tag)
    assets = manifest["assets"]

    dmg_asset = assets.get("macos_desktop_dmg")
    dmg_compatible = bool(dmg_asset and _is_compatible_macos_dmg(dmg_asset["filename"])[0])
    will_install_app = bool(not skip_app and dmg_compatible)
    will_install_ext = "browser_mv3_zip" in assets
    planned_assets = [assets["python_wheel"]]
    if will_install_ext:
        planned_assets.append(assets["browser_mv3_zip"])
    if will_install_app and dmg_asset is not None:
        planned_assets.append(dmg_asset)

    base_result: dict[str, Any] = {
        "ok": True,
        "current_version": cur_ver,
        "latest_version": target_tag,
        "update_available": update_available,
        "release_notes": manifest["release_notes"],
        "release_url": manifest["release_url"],
        "source": manifest["source"],
        "planned_assets": [
            {"kind": a["kind"], "filename": a["filename"], "sha256": a["sha256"]}
            for a in planned_assets
        ],
    }

    if check_only:
        return {**base_result, "action": "check"}

    if not update_available and not force:
        return {**base_result, "action": "up_to_date", "upgraded": False}

    if dry_run:
        return {**base_result, "action": "dry_run", "upgraded": False}

    results: dict[str, Any] = {}
    backup_path: Path | None = None
    ensure_valid_tempdir()
    with tempfile.TemporaryDirectory(prefix="rawmemory-upgrade-") as tmp_str:
        staging = Path(tmp_str)
        wheel_file = _acquire_verified_asset(
            assets["python_wheel"],
            staging,
            local_dir=local_dir,
            allow_loopback=manifest["allow_loopback_assets"],
            timeout_s=timeout_s,
        )
        ext_file = (
            _acquire_verified_asset(
                assets["browser_mv3_zip"],
                staging,
                local_dir=local_dir,
                allow_loopback=manifest["allow_loopback_assets"],
                timeout_s=timeout_s,
            )
            if will_install_ext
            else None
        )
        dmg_file = (
            _acquire_verified_asset(
                assets["macos_desktop_dmg"],
                staging,
                local_dir=local_dir,
                allow_loopback=manifest["allow_loopback_assets"],
                timeout_s=max(timeout_s, 120.0),
            )
            if will_install_app
            else None
        )

        # All artifacts passed SHA-256 verification before any live state (including backups/) is mutated.
        root.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(root / ".upgrade.lock"):
            staged_ext: dict[str, Any] | None = None
            staged_app: dict[str, Any] | None = None
            try:
                # Phase 1: Pre-stage & verify MV3 archive and macOS DMG (mount, ditto,
                # CFBundleIdentifier, codesign, entitlements) BEFORE mutating backups,
                # live runtime venv, browser extension dist, or Raw Memory.app.
                if ext_file is not None:
                    staged_ext = _stage_browser_mv3_zip(ext_file, data_dir=root)
                if dmg_file is not None:
                    staged_app = _stage_and_verify_macos_dmg(dmg_file, apps_dir=apps_dir)

                # Phase 2: Commit verified components with cross-component rollback on swap failure.
                backup_path = _backup_sqlite_if_exists(root, target_tag)
                results["wheel"] = _install_python_wheel(
                    wheel_file,
                    data_dir=root,
                    bin_dir=bin_dir,
                    offline=local_dir is not None,
                    reinstall=force and not update_available,
                )
                try:
                    if staged_ext is not None:
                        results["browser_extension"] = _activate_staged_browser_mv3(staged_ext)
                    if staged_app is not None:
                        results["macos_app"] = _activate_staged_macos_app(
                            staged_app,
                            relaunch=not no_launch,
                        )
                except Exception:
                    if staged_ext is not None:
                        _rollback_staged_browser_mv3(staged_ext)
                    raise
            finally:
                if staged_app is not None:
                    _cleanup_staged_macos_app(staged_app)
                if staged_ext is not None:
                    _cleanup_staged_browser_mv3(staged_ext)

            # Refresh local update cache (merging existing keys) so CLI & menu bar reflect the upgrade
            with contextlib.suppress(OSError):
                existing_cache = _read_cache(root)
                _write_cache_atomic(
                    root,
                    {
                        **existing_cache,
                        "latest_version": target_tag,
                        "release_notes": manifest["release_notes"],
                        "release_url": manifest["release_url"],
                        "install_command": DEFAULT_INSTALL_COMMAND,
                        "source": manifest["source"],
                        "checked_at_ms": int(time.time() * 1000),
                    },
                )

    return {
        **base_result,
        "action": "upgraded",
        "upgraded": True,
        "backup_path": str(backup_path) if backup_path else None,
        "components": results,
    }


def maybe_emit_cli_update_notice(
    command: str | None,
    data_dir: Path,
    *,
    as_json: bool = False,
    current_version: str | None = None,
    stderr: TextIO | None = None,
    force_tty: bool = False,
) -> bool:
    """Emit a single-line non-blocking cache-only update notice to `stderr` for interactive human runs.

    Strictly suppressed for protocol/machine commands (`mcp`, `hook-context`, `serve`,
    `upgrade`, `curate-prompt`, `dream-prompt`, `mobile-bridge`), `--json`, CI environments,
    explicit opt-out env vars, and any non-TTY `stderr` (such as agent/bridge subprocesses).
    Never writes to `stdout`, never performs network I/O, and never spawns background threads.
    """
    if not command or command in SILENT_UPDATE_NOTICE_COMMANDS:
        return False
    if as_json:
        return False
    if (
        os.environ.get("RAWMEMORY_UPDATE_CHECK_DISABLED") == "1"
        or os.environ.get("RAWMEMORY_NO_UPDATE_NOTIFIER") == "1"
        or bool(os.environ.get("CI"))
    ):
        return False

    stream = stderr if stderr is not None else sys.stderr
    if stream is None:
        return False
    if not force_tty:
        try:
            if not getattr(stream, "isatty", lambda: False)():
                return False
        except Exception:
            return False

    try:
        cur_ver = sanitize_terminal_text(current_version or package_version(), max_chars=96)
        cache = _read_cache(Path(data_dir).expanduser())
        info = _build_response(cur_ver, cache, offline=False)
    except Exception:
        return False

    if not info.get("update_available") or info.get("dismissed"):
        return False
    latest = str(info.get("latest_version") or "").strip()
    if not is_safe_version_tag(latest):
        return False

    try:
        stream.write(
            f"[raw-memory] Update available: {cur_ver} -> {latest} · Run: raw-memory upgrade\n"
        )
        stream.flush()
        return True
    except OSError:
        return False
