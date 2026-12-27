"""Focus for Agent — Window Focus & Active Dwell Collector (ActivityWatch + Native macOS).

Captures focused application & window dwell blocks with strict privacy filtering:
  1. ActivityWatch local REST bridge (`http://127.0.0.1:5600`) when installed & running.
  2. Native zero-dependency macOS frontmost-window sampler (`osascript` + `ioreg` HIDIdleTime)
     with session coalescing so rapid Alt-Tab switches never spam Raw Memory.
  3. Filter credential, financial and private windows before storing anything.
     New focus records are for manually connected agents on this device.
"""

from __future__ import annotations

import datetime
import errno
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from context_hub.cloud_files import is_placeholder
from context_hub.models import RawEventIn, now_ms
from context_hub.privacy import detect_secrets, sanitize_origin_path_url

from .runtime import (
    CheckpointBackend,
    HubSink,
    SyncReport,
    default_device_id,
    is_loopback_url,
    open_loopback_aware,
    read_bounded_response,
)

MAX_ACTIVITYWATCH_RESPONSE_BYTES: int = 16 * 1024 * 1024  # 16 MiB
MAX_WINDOW_SAMPLE_LOG_BYTES: int = 32 * 1024 * 1024  # 32 MiB cap for local JSONL sample spool
_SAMPLE_LOG_READ_CHUNK_BYTES: int = 256 * 1024
_ACTIVITYWATCH_ALLOWED_HOSTS_ENV = "CONTEXT_ACTIVITYWATCH_ALLOWED_HOSTS"

_MAX_GAP_MS = 45_000


def _read_window_sample_log(
    path: Path, *, max_bytes: int = MAX_WINDOW_SAMPLE_LOG_BYTES
) -> str:
    """Read a regular non-symlink window sample log with O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC and byte cap."""
    cap = max(1, int(max_bytes))
    lst = path.stat(follow_symlinks=False)
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"Refusing symlinked window sample log: {path.name}")
    if not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.EINVAL, f"Refusing non-regular window sample log: {path.name}")
    if is_placeholder(path, lst):
        raise OSError(errno.EAGAIN, f"Refusing cloud placeholder window sample log: {path.name}")
    if lst.st_size > cap:
        raise ValueError(
            f"Window sample log exceeds maximum allowed size ({cap} bytes): {path.name}"
        )

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular window sample log: {path.name}")
        if is_placeholder(path, st):
            raise OSError(
                errno.EAGAIN, f"Refusing cloud placeholder window sample log: {path.name}"
            )
        if st.st_size > cap:
            raise ValueError(
                f"Window sample log exceeds maximum allowed size ({cap} bytes): {path.name}"
            )
        fh = os.fdopen(fd, "rb")
        fd = -1
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)

    chunks: list[bytes] = []
    total = 0
    with fh:
        while True:
            remaining = (cap + 1) - total
            if remaining <= 0:
                raise ValueError(
                    f"Window sample log exceeds maximum allowed size ({cap} bytes): {path.name}"
                )
            chunk = fh.read(min(_SAMPLE_LOG_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise ValueError(
                    f"Window sample log exceeds maximum allowed size ({cap} bytes): {path.name}"
                )
            chunks.append(chunk)
    return b"".join(chunks).decode("utf-8")

_BLOCKED_APP_TOKENS = (
    "1password",
    "bitwarden",
    "keychain",
    "keepass",
    "lastpass",
    "dashlane",
    "keepersecurity",
    "enpass",
    "protonpass",
    "passwords",
    "loginwindow",
    "screensaver",
    "securityagent",
    "authagent",
    "usernotificationcenter",
    "notificationcenter",
    "controlcenter",
    "coreservicesuiagent",
    "coreautha",
    "localauthentication.uiagent",
    "universalcontrol",
    "com.apple.dock",
    "com.apple.spotlight",
    "com.apple.windowmanager",
    "com.apple.systemuiserver",
)
_BLOCKED_EXACT_APP_NAMES = frozenset(
    {
        "dock",
        "spotlight",
        "windowmanager",
        "systemuiserver",
        "coreauthui",
    }
)
_BLOCKED_TITLE_TOKENS = (
    "incognito",
    "inprivate",
    "private browsing",
    "无痕",
    "隐私浏览",
    "password",
    "密码",
    "passkey",
    "私钥",
    "助记词",
    "seed phrase",
    "验证码",
    "verification code",
    "sign-in code",
    "one-time code",
    "passcode",
)
_CREDENTIAL_TITLE = re.compile(
    r"\b(?:(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|authorization)\s*[:=]"
    r"|bearer\s+[a-z0-9._-]{12,}|otp\b.{0,16}\d{4,8}\b)"
)
_FINANCIAL_APPS = ("bank", "wallet", "银行", "钱包", "ledger live", "trezor", "metamask")
_LEGACY_RESTRICTED_APPS = (
    "mail",
    "outlook",
    "messages",
    "messenger",
    "chat",
)
_IDE_APPS = frozenset(
    {
        "code",
        "visual studio code",
        "cursor",
        "xcode",
        "antigravity",
        "windsurf",
        "zed",
        "pycharm",
        "intellij idea",
        "goland",
    }
)
_HID_IDLE_RE = re.compile(r'"HIDIdleTime"\s*=\s*(\d+)')
_HOME_USER_RE = re.compile(r"^/Users/[^/]+(?P<rest>/.*)?$")
_DOC_EXT_RE = re.compile(r"^[a-z0-9]{1,16}$")
_SENSITIVE_DOC_FILENAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials",
        "vault.sqlite3",
        "login data",
        "cookies",
        "keychain.db",
        "login.keychain-db",
    }
)
_SENSITIVE_DOC_EXTENSIONS = frozenset(
    {
        "pem",
        "key",
        "p12",
        "pfx",
        "kdbx",
        "keychain",
        "keychain-db",
        "1pux",
        "opvault",
    }
)
_SENSITIVE_DOC_PATH_SEGMENTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        "keychains",
        "passwords",
        "secrets",
        "credentials",
    }
)
_SENSITIVE_DOC_URL_DOMAINS = (
    "1password.com",
    "bitwarden.com",
    "lastpass.com",
    "dashlane.com",
    "keepersecurity.com",
    "pass.proton.me",
)
_GENERIC_PATH_DIRS = frozenset(
    {
        "",
        "/",
        "~",
        "users",
        "home",
        "desktop",
        "documents",
        "downloads",
        "library",
        "applications",
        "movies",
        "music",
        "pictures",
        "public",
        "mobile documents",
        "com~apple~clouddocs",
        "icloud drive",
        "src",
        "source",
        "sources",
        "packages",
        "package",
        "pkg",
        "lib",
        "app",
        "apps",
        "docs",
        "doc",
        "tests",
        "test",
        "scripts",
        "bin",
        "dist",
        "build",
        "out",
        "assets",
        "resources",
        "native",
        "web",
        "frontend",
        "backend",
        "server",
        "client",
        "internal",
        "cmd",
        "config",
        "configs",
        "data",
        "tmp",
        "private",
        "var",
        "etc",
        "opt",
        "usr",
        "volumes",
        "projects",
        "project",
        "code",
        "dev",
        "developer",
        "workspace",
        "workspaces",
        "work",
        "repos",
        "repo",
        "git",
        "github",
        "gitlab",
        "worktrees",
        ".worktrees",
        "orca",
    }
)
_PROJECT_CONTAINER_DIRS = frozenset(
    {
        "workspaces",
        "workspace",
        "projects",
        "project",
        "repos",
        "repo",
        "code",
        "developer",
        "dev",
        "github",
        "gitlab",
        "work",
    }
)


def _infer_project_from_doc_path(norm_path: str) -> str:
    """Infer a candidate project/workspace name from a sanitized normalized path (`~/...`)."""
    if not norm_path or norm_path.startswith(("http://", "https://")):
        return ""
    parts = [p for p in norm_path.split("/") if p]
    if len(parts) < 2:
        return ""
    dir_parts = parts[:-1]  # exclude filename
    # Priority 1: folder immediately after a known workspace/repo container
    for idx, seg in enumerate(dir_parts[:-1]):
        if seg.casefold() in _PROJECT_CONTAINER_DIRS:
            cand = dir_parts[idx + 1].strip()
            if cand and not cand.startswith(".") and cand.casefold() not in _GENERIC_PATH_DIRS:
                return cand[:80]
    # Priority 2: closest non-generic parent directory (skipping src/packages/docs/etc.)
    for seg in reversed(dir_parts):
        clean = seg.strip()
        if not clean or clean.startswith("."):
            continue
        if clean.casefold() not in _GENERIC_PATH_DIRS:
            return clean[:80]
    return ""


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def is_sensitive_document_name(name: str) -> bool:
    """Return True if a standalone filename looks like a secret, key, credential, or keychain."""
    cleaned = name.strip()
    if not cleaned or _has_control_chars(cleaned):
        return True
    low = cleaned.lower()
    if (
        low in _SENSITIVE_DOC_FILENAMES
        or low in _SENSITIVE_DOC_PATH_SEGMENTS
        or low.startswith(".env.")
        or low.endswith(".env")
        or "password" in low
        or "secret" in low
        or "credential" in low
    ):
        return True
    if "." in cleaned and not cleaned.startswith("."):
        raw_ext = cleaned.rsplit(".", 1)[-1].lower()
        if raw_ext in _SENSITIVE_DOC_EXTENSIONS:
            return True
    elif cleaned.startswith(".") and cleaned.lstrip(".").lower() in _SENSITIVE_DOC_EXTENSIONS:
        return True
    return False


def sanitize_ax_document(raw: str | None) -> dict[str, str] | None:
    """Sanitize a macOS Accessibility `AXDocument` string (`file://`, POSIX path, or `http(s)://`).

    Fail-closed on sensitive files, credentials, keychains, private temp directories, and
    web password-manager domains. Replaces `/Users/<name>/` with `~/` to avoid leaking OS usernames.
    """
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or _has_control_chars(s) or len(s) > 4096:
        return None

    low = s.lower()
    if low.startswith(("http://", "https://")):
        sanitized = sanitize_origin_path_url(s)
        if not sanitized:
            return None
        parsed = urllib.parse.urlsplit(sanitized)
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or any(host == d or host.endswith("." + d) for d in _SENSITIVE_DOC_URL_DOMAINS):
            return None
        path_segs = [urllib.parse.unquote(seg).strip() for seg in (parsed.path or "").split("/") if seg]
        if any(_has_control_chars(seg) or is_sensitive_document_name(seg) for seg in path_segs):
            return None
        doc_name = path_segs[-1][:160] if path_segs else host[:160]
        ext = ""
        if "." in doc_name:
            cand_ext = doc_name.rsplit(".", 1)[-1].lower()
            if _DOC_EXT_RE.fullmatch(cand_ext):
                ext = cand_ext
        return {
            "document_path": sanitized[:320],
            "document_name": doc_name,
            "document_ext": ext,
            "document_project": "",
        }

    # file:// URI or bare POSIX path
    if low.startswith("file://"):
        try:
            parsed = urllib.parse.urlsplit(s)
        except ValueError:
            return None
        path_str = urllib.parse.unquote(parsed.path or "")
    elif s.startswith(("/", "~/")):
        path_str = urllib.parse.unquote(s.split("?", 1)[0].split("#", 1)[0])
    else:
        return None

    # Validate decoded path AFTER percent-decoding so %00 / %0A / trailing %20 cannot bypass rules.
    if _has_control_chars(path_str):
        return None
    path_str = re.sub(r"/{2,}", "/", path_str.strip()).rstrip("/")
    if not path_str or path_str in {"/", "~"}:
        return None

    # Normalize home prefix to ~/ so local OS usernames never leak
    home_str = str(Path.home()).rstrip("/")
    if home_str and (path_str == home_str or path_str.startswith(home_str + "/")):
        norm_path = "~" + path_str[len(home_str) :]
    else:
        m_home = _HOME_USER_RE.match(path_str)
        norm_path = "~" + (m_home.group("rest") or "") if m_home else path_str

    # Reject ephemeral system temp / keychain / secret locations fail-closed
    norm_low = norm_path.lower()
    if norm_low.startswith(("/private/var/folders/", "/var/folders/", "/tmp/", "/private/tmp/")):
        return None
    segs = [seg.strip() for seg in norm_path.split("/") if seg.strip()]
    if not segs:
        return None
    # Check ALL segments including the leaf so opening Finder on ~/.ssh or ~/.aws fails closed.
    if any(seg.lower() in _SENSITIVE_DOC_PATH_SEGMENTS for seg in segs):
        return None
    filename = segs[-1]
    if is_sensitive_document_name(filename):
        return None
    ext = ""
    if "." in filename and not filename.startswith("."):
        cand_ext = filename.rsplit(".", 1)[-1].lower()
        if _DOC_EXT_RE.fullmatch(cand_ext):
            ext = cand_ext

    return {
        "document_path": norm_path[:320],
        "document_name": filename[:160],
        "document_ext": ext,
        "document_project": _infer_project_from_doc_path(norm_path),
    }


def is_macos_screen_locked() -> bool:
    """Return True when the macOS user session screen is currently locked (non-blocking)."""
    if platform.system() != "Darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        cg_path = ctypes.util.find_library("CoreGraphics")
        cf_path = ctypes.util.find_library("CoreFoundation")
        if not cg_path or not cf_path:
            return False
        cg = ctypes.CDLL(cg_path)
        cf = ctypes.CDLL(cf_path)
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        cf.CFDictionaryGetValue.restype = ctypes.c_void_p
        cf.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
        cf.CFBooleanGetValue.restype = ctypes.c_bool
        cf.CFGetTypeID.argtypes = [ctypes.c_void_p]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFBooleanGetTypeID.restype = ctypes.c_ulong
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        session_dict = cg.CGSessionCopyCurrentDictionary()
        if not session_dict:
            return False
        key_ref = cf.CFStringCreateWithCString(None, b"CGSSessionScreenIsLocked", 0x08000100)
        try:
            if not key_ref:
                return False
            val_ref = cf.CFDictionaryGetValue(session_dict, key_ref)
            if not val_ref:
                return False
            if cf.CFGetTypeID(val_ref) == cf.CFBooleanGetTypeID():
                return bool(cf.CFBooleanGetValue(val_ref))
            return False
        finally:
            if key_ref:
                cf.CFRelease(key_ref)
            cf.CFRelease(session_dict)
    except Exception:  # noqa: BLE001
        return False


@dataclass(slots=True)
class WindowSample:
    app_name: str
    app_bundle: str
    window_title: str
    t_start: int
    t_end: int
    idle_seconds: float = 0.0
    source_kind: str = "macos_native"
    idle_ms: int = 0
    document_path: str = ""
    document_name: str = ""
    document_ext: str = ""
    document_project: str = ""
    flickers_skipped: int = 0
    from_app: str = ""
    from_window_title: str = ""
    from_document: str = ""
    accessibility_trusted: bool | None = None
    # Open sessions and pre-upgrade sample spools must keep their original scope.
    legacy_capture: bool = False
    # A one-way bucket key for the local bridge cursor only. Never emitted in an event.
    aw_bucket: str = ""

    def without_denied_labels(self) -> WindowSample:
        """Never checkpoint or emit stale AX labels after an explicit denial."""
        if self.accessibility_trusted is not False:
            return self
        return replace(
            self, window_title="", document_path="", document_name="", document_ext="",
            document_project="", from_app="", from_window_title="", from_document="",
        )

    @property
    def wall_dwell_ms(self) -> int:
        return max(0, self.t_end - self.t_start)

    @property
    def active_dwell_ms(self) -> int:
        wall = self.wall_dwell_ms
        return max(0, wall - min(wall, max(0, self.idle_ms)))

    @property
    def dwell_ms(self) -> int:
        return self.active_dwell_ms


def is_blocked_window(app_name: str, app_bundle: str, title: str) -> bool:
    """Return True if the window belongs to a password manager, lock screen, system overlay daemon, or private browsing."""
    if app_name.strip().casefold() in _BLOCKED_EXACT_APP_NAMES:
        return True
    app_low = f"{app_name} {app_bundle}".casefold()
    if any(tok in app_low for tok in _BLOCKED_APP_TOKENS + _FINANCIAL_APPS):
        return True
    title_low = title.casefold()
    return (
        any(tok in title_low for tok in _BLOCKED_TITLE_TOKENS)
        or bool(_CREDENTIAL_TITLE.search(title_low))
        or bool(detect_secrets(title))
    )


def privacy_for_window(app_name: str, app_bundle: str, *, legacy: bool = False) -> dict[str, Any]:
    app_low = f"{app_name} {app_bundle}".casefold()
    if is_blocked_window(app_name, app_bundle, "") or (
        legacy and any(tok in app_low for tok in _LEGACY_RESTRICTED_APPS)
    ):
        return {"tier": "local_only", "locked": True, "pii_tags": ["sensitive_app"]}
    if legacy:
        return {"tier": "shareable", "pii_tags": []}
    return {"tier": "shareable", "locked": True, "device_bound": True, "pii_tags": []}


def infer_project_from_window(
    app_name: str,
    title: str,
    *,
    document_path: str | None = None,
    document_project: str | None = None,
) -> str | None:
    """Infer a candidate workspace/project slug from `AXDocument` path or IDE window title."""
    if document_project and document_project.strip():
        return document_project.strip()[:80]
    if document_path and document_path.strip():
        inferred = _infer_project_from_doc_path(document_path.strip())
        if inferred:
            return inferred
    if not title.strip():
        return None
    if app_name.strip().casefold() not in _IDE_APPS:
        return None
    # Common patterns: "file.py — project-name — Cursor" or "project-name — file.swift"
    parts = [p.strip() for p in re.split(r"\s+[—–-]\s+", title) if p.strip()]
    if len(parts) >= 2:
        # Filter out the IDE name itself if trailing
        filtered = [p for p in parts if p.casefold() not in _IDE_APPS]
        if len(filtered) >= 2:
            # Usually second-to-last or last segment is the workspace folder name
            cand = filtered[-1]
            if "." not in cand or "/" in cand:
                return cand.split("/")[-1][:80]
        if filtered:
            cand = filtered[0]
            if "." not in cand:
                return cand[:80]
    return None


def sample_macos_idle_seconds() -> float:
    """Query macOS HID idle time in seconds via `ioreg` (returns 0.0 on non-macOS or error)."""
    if platform.system() != "Darwin":
        return 0.0
    try:
        proc = subprocess.run(
            ["ioreg", "-c", "IOHIDSystem"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        m = _HID_IDLE_RE.search(proc.stdout)
        if m:
            return int(m.group(1)) / 1_000_000_000.0
    except (OSError, subprocess.SubprocessError):
        pass
    return 0.0


def sample_macos_active_window() -> WindowSample | None:
    """Sample frontmost macOS app, window title, and standard `AXDocument` URL via `osascript`."""
    if platform.system() != "Darwin":
        return None
    if is_macos_screen_locked():
        return None
    idle = sample_macos_idle_seconds()
    script = (
        'tell application "System Events"\n'
        "  set frontApp to first application process whose frontmost is true\n"
        "  set appName to name of frontApp\n"
        '  set bundleId to ""\n'
        "  try\n"
        "    set bundleId to bundle identifier of frontApp\n"
        "  end try\n"
        '  set winTitle to ""\n'
        '  set axDoc to ""\n'
        '  set axStatus to "unknown"\n'
        "  try\n"
        '    set focusedControl to value of attribute "AXFocusedUIElement" of frontApp\n'
        '    set controlRole to value of attribute "AXSubrole" of focusedControl\n'
        '    if controlRole is "AXSecureTextField" then return ""\n'
        "  end try\n"
        "  try\n"
        "    set fw to front window of frontApp\n"
        "    set candidateTitle to name of fw\n"
        "    if candidateTitle is not missing value then\n"
        "      set winTitle to candidateTitle as text\n"
        '      set axStatus to "read"\n'
        "      try\n"
        '        set docVal to value of attribute "AXDocument" of fw\n'
        "        if docVal is not missing value then set axDoc to docVal as text\n"
        "      on error number docError\n"
        '        if docError is -25211 then set axStatus to "denied"\n'
        "      end try\n"
        "    end if\n"
        "  on error number windowError\n"
        '    if windowError is -25211 then set axStatus to "denied"\n'
        "  end try\n"
        '  return axStatus & "\t" & appName & "\t" & bundleId & "\t" & winTitle & "\t" & axDoc\n'
        "end tell"
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=2.5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    parts = proc.stdout.rstrip("\r\n").split("\t")
    if len(parts) != 5:
        return None
    ax_status, app_name, app_bundle, win_title, raw_doc = (value.strip() for value in parts)
    if not app_name or ax_status not in {"read", "denied", "unknown"}:
        return None
    # Fail closed on blocked windows BEFORE exposing any title or AXDocument metadata
    if is_blocked_window(app_name, app_bundle, win_title):
        return None
    # Only an explicit kAXErrorAPIDisabled (-25211) identifies denial. Missing
    # windows and generic Automation errors are not evidence that AX is disabled.
    trusted = {"read": True, "denied": False, "unknown": None}[ax_status]
    if trusted is not True:
        win_title = raw_doc = ""
    doc_meta = sanitize_ax_document(raw_doc) if raw_doc else None
    ts = now_ms()
    return WindowSample(
        app_name=app_name,
        app_bundle=app_bundle,
        window_title=win_title,
        t_start=ts,
        t_end=ts,
        idle_seconds=idle,
        source_kind="macos_native",
        accessibility_trusted=trusted,
        document_path=(doc_meta or {}).get("document_path", ""),
        document_name=(doc_meta or {}).get("document_name", ""),
        document_ext=(doc_meta or {}).get("document_ext", ""),
        document_project=(doc_meta or {}).get("document_project", ""),
    )


def _parse_iso_ms(raw: str) -> int:
    cleaned = raw.strip().replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.UTC)
    return int(dt.timestamp() * 1000)


def _parse_allowed_activitywatch_hosts(allowed_hosts: Iterable[str] | None = None) -> frozenset[str]:
    hosts: set[str] = set()
    if allowed_hosts is not None:
        for h in allowed_hosts:
            cleaned = str(h or "").strip().lower().rstrip(".")
            if cleaned:
                hosts.add(cleaned)
    raw_env = os.environ.get(_ACTIVITYWATCH_ALLOWED_HOSTS_ENV, "")
    for part in raw_env.split(","):
        cleaned = part.strip().lower().rstrip(".")
        if cleaned:
            hosts.add(cleaned)
    return frozenset(hosts)


def _validate_activitywatch_base_url(
    base_url: str,
    *,
    allowed_hosts: Iterable[str] | None = None,
) -> tuple[str, bool]:
    """Validate ActivityWatch `base_url` against file:// and remote SSRF attacks.

    Allows loopback HTTP(S) endpoints by default. Non-loopback hosts are rejected
    unless explicitly allowlisted AND using `https://`.
    """
    if not isinstance(base_url, str) or not base_url.strip():
        raise ValueError("ActivityWatch base_url must be a non-empty URL")
    cleaned = base_url.strip()
    if any(ch in cleaned for ch in "\r\n\x00"):
        raise ValueError("ActivityWatch base_url contains forbidden control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported ActivityWatch URL scheme: {scheme or '<missing>'}")
    if parsed.username or parsed.password:
        raise ValueError("ActivityWatch base_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("ActivityWatch base_url must not contain query or fragment")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("ActivityWatch base_url must include a hostname")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("ActivityWatch base_url has an invalid port") from exc

    normalized = cleaned.rstrip("/")
    if is_loopback_url(normalized):
        return normalized, True

    allowlist = _parse_allowed_activitywatch_hosts(allowed_hosts)
    if host.rstrip(".") not in allowlist:
        raise ValueError(
            "ActivityWatch base_url must target loopback unless host is explicitly allowlisted"
        )
    if scheme != "https":
        raise ValueError("Allowlisted remote ActivityWatch base_url must use https://")
    return normalized, False


class _AllowlistedActivityWatchRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce HTTPS-only redirects strictly within explicitly allowlisted ActivityWatch hosts."""

    def __init__(self, allowed_hosts: frozenset[str]) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if any(ch in resolved for ch in "\r\n\x00"):
            raise urllib.error.HTTPError(
                resolved, code, "Refusing malformed ActivityWatch redirect", headers, fp
            )
        parsed = urllib.parse.urlsplit(resolved)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if (
            parsed.scheme.lower() != "https"
            or not host
            or parsed.username
            or parsed.password
            or is_loopback_url(resolved)
            or host not in self._allowed_hosts
        ):
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Refusing ActivityWatch redirect outside HTTPS allowlist",
                headers,
                fp,
            )
        try:
            new_port = parsed.port or 443
        except ValueError as exc:
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Refusing malformed ActivityWatch redirect port",
                headers,
                fp,
            ) from exc
        orig = urllib.parse.urlsplit(req.full_url)
        orig_port = orig.port or (443 if orig.scheme.lower() == "https" else 80)
        has_auth = any(k.lower() == "authorization" for k, _ in req.header_items())
        if has_auth and (
            (orig.hostname or "").strip().lower().rstrip("."),
            orig_port,
        ) != (host, new_port):
            raise urllib.error.HTTPError(
                resolved,
                code,
                "Refusing cross-origin Authorization redirect",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_activitywatch_url(
    req_or_url: str | urllib.request.Request,
    *,
    timeout: float,
    is_loopback: bool,
    allowed_hosts: Iterable[str] | None = None,
) -> Any:
    if is_loopback:
        return open_loopback_aware(req_or_url, timeout=timeout, loopback_only=True)
    allowlist = _parse_allowed_activitywatch_hosts(allowed_hosts)
    opener = urllib.request.build_opener(_AllowlistedActivityWatchRedirectHandler(allowlist))
    return opener.open(req_or_url, timeout=timeout)


def fetch_activitywatch_window_samples(
    *,
    base_url: str = "http://127.0.0.1:5600",
    since_ms: int = 0,
    resume_from_ms: dict[str, int] | None = None,
    limit: int = 500,
    timeout: float = 2.0,
    allowed_hosts: Iterable[str] | None = None,
    max_response_bytes: int = MAX_ACTIVITYWATCH_RESPONSE_BYTES,
) -> list[WindowSample]:
    """Pull window focus events from a local ActivityWatch server if running."""
    base, is_loopback = _validate_activitywatch_base_url(base_url, allowed_hosts=allowed_hosts)
    eff_limit = max(1, int(limit))
    eff_max_bytes = max(1, int(max_response_bytes))
    req = urllib.request.Request(f"{base}/api/0/buckets/", method="GET")
    with _open_activitywatch_url(
        req, timeout=timeout, is_loopback=is_loopback, allowed_hosts=allowed_hosts
    ) as resp:
        buckets = json.loads(
            read_bounded_response(resp, max_bytes=eff_max_bytes).decode("utf-8")
        )
    if not isinstance(buckets, dict):
        return []

    win_buckets = [
        bid
        for bid, meta in buckets.items()
        if isinstance(bid, str)
        and bid.strip()
        and bid.strip() not in {".", ".."}
        and isinstance(meta, dict)
        and (meta.get("type") == "currentwindow" or bid.startswith("aw-watcher-window"))
    ]
    samples: list[WindowSample] = []
    for bid in win_buckets:
        key = hashlib.sha256(bid.encode()).hexdigest()[:24]
        # A server may implement the start bound exclusively. Overlap a millisecond,
        # then discard any earlier (potentially clipped) record in the response.
        resume = (resume_from_ms or {}).get(key)
        start_ms = since_ms if resume is None else max(0, resume - 1)
        encoded_bid = urllib.parse.quote(bid, safe="")
        url = f"{base}/api/0/buckets/{encoded_bid}/events?limit={eff_limit}"
        if start_ms > 0:
            iso = datetime.datetime.fromtimestamp(
                start_ms / 1000.0, tz=datetime.UTC
            ).isoformat()
            url += f"&start={urllib.parse.quote(iso, safe='')}"
        with _open_activitywatch_url(
            url, timeout=timeout, is_loopback=is_loopback, allowed_hosts=allowed_hosts
        ) as resp:
            events = json.loads(
                read_bounded_response(resp, max_bytes=eff_max_bytes).decode("utf-8")
            )
        if not isinstance(events, list):
            continue
        for ev in events:
            if not isinstance(ev, dict):
                continue
            ts_str = str(ev.get("timestamp") or "")
            if not ts_str:
                continue
            try:
                t_start = _parse_iso_ms(ts_str)
            except ValueError:
                continue
            if resume is not None and t_start < resume:
                continue
            dur_ms = int(float(ev.get("duration") or 0.0) * 1000)
            data = ev.get("data") or {}
            app_name = str(data.get("app") or "").strip()
            title = str(data.get("title") or "").strip()
            if not app_name:
                continue
            samples.append(
                WindowSample(
                    app_name=app_name,
                    app_bundle="",
                    window_title=title,
                    t_start=t_start,
                    t_end=t_start + max(0, dur_ms),
                    source_kind="activitywatch",
                    aw_bucket=key,
                )
            )
    samples.sort(key=lambda s: s.t_start)
    return samples


def _sample_identity(sample: WindowSample) -> tuple[str, str, str, bool, bool | None]:
    return (sample.app_name, sample.window_title, sample.document_path, sample.legacy_capture, sample.accessibility_trusted)


def _clone_sample(s: WindowSample) -> WindowSample:
    return WindowSample(
        app_name=s.app_name,
        app_bundle=s.app_bundle,
        window_title=s.window_title,
        t_start=s.t_start,
        t_end=s.t_end,
        idle_seconds=s.idle_seconds,
        source_kind=s.source_kind,
        idle_ms=max(0, int(s.idle_ms)),
        document_path=s.document_path,
        document_name=s.document_name,
        document_ext=s.document_ext,
        document_project=s.document_project,
        flickers_skipped=max(0, int(s.flickers_skipped)),
        from_app=s.from_app,
        from_window_title=s.from_window_title,
        from_document=s.from_document,
        accessibility_trusted=s.accessibility_trusted,
        legacy_capture=s.legacy_capture,
    )


def _can_link_window(app_name: str, app_bundle: str) -> bool:
    # A new capture grant does not grant cross-window disclosure of mail or chat titles.
    return privacy_for_window(app_name, app_bundle, legacy=True)["tier"] == "shareable"


def coalesce_window_samples(
    samples: list[WindowSample],
    *,
    max_gap_ms: int = _MAX_GAP_MS,
    min_dwell_ms: int = 10_000,
    flicker_max_ms: int = 2_000,
) -> list[WindowSample]:
    """Merge identical consecutive window samples, collapse Cmd+Tab flickers, and preserve switch trails."""
    if not samples:
        return []
    ordered = sorted(samples, key=lambda s: (s.t_start, s.t_end))
    # Pass 1: filter blocked/AFK windows and coalesce adjacent identical (app, title, document) segments.
    # Never merge across an intervening blocked window (e.g. password manager) or pure-idle AFK stretch.
    merged: list[tuple[WindowSample, bool]] = []
    interrupted = False
    for s in ordered:
        if is_blocked_window(s.app_name, s.app_bundle, s.window_title):
            interrupted = True
            continue
        # Check exclusions against the original title first. Do not use stale
        # metadata as a grouping key or a transition label after a denial.
        s = s.without_denied_labels()
        if s.wall_dwell_ms > 0 and s.active_dwell_ms == 0:
            interrupted = True
            continue
        if (
            not interrupted
            and merged
            and _sample_identity(merged[-1][0]) == _sample_identity(s)
            and s.t_start - merged[-1][0].t_end <= max_gap_ms
        ):
            prev_s = merged[-1][0]
            prev_s.t_end = max(prev_s.t_end, s.t_end)
            prev_s.idle_ms += max(0, int(s.idle_ms))
            prev_s.flickers_skipped += max(0, int(s.flickers_skipped))
            if not prev_s.app_bundle and s.app_bundle:
                prev_s.app_bundle = s.app_bundle
            if not prev_s.document_name and s.document_name:
                prev_s.document_name = s.document_name
            if not prev_s.document_ext and s.document_ext:
                prev_s.document_ext = s.document_ext
            if not prev_s.document_project and s.document_project:
                prev_s.document_project = s.document_project
        else:
            merged.append((_clone_sample(s), interrupted))
            interrupted = False

    # Pass 2: collapse high-frequency Cmd+Tab flickers (< min_dwell_ms) without fragmenting
    # continuous focus blocks (A -> flicker -> A) and while preserving cross-app switch trails (A -> B).
    bridge_flicker_budget_ms = max(flicker_max_ms * 3, min_dwell_ms)
    collapsed: list[WindowSample] = []
    pending_flickers: list[WindowSample] = []
    pending_interrupted = False
    for seg, had_interrupt in merged:
        if had_interrupt or (collapsed and collapsed[-1].accessibility_trusted is not seg.accessibility_trusted):
            pending_interrupted = True
        if seg.active_dwell_ms < min_dwell_ms:
            pending_flickers.append(seg)
            continue

        if pending_flickers:
            flicker_span_ms = sum(f.wall_dwell_ms for f in pending_flickers)
            if (
                not pending_interrupted
                and collapsed
                and _sample_identity(collapsed[-1]) == _sample_identity(seg)
                and (seg.t_start - collapsed[-1].t_end) <= max_gap_ms
                and flicker_span_ms <= bridge_flicker_budget_ms
            ):
                # Re-join uninterrupted focus across brief Cmd+Tab bounce; count away gap as idle_ms
                away_gap = max(0, seg.t_start - collapsed[-1].t_end)
                collapsed[-1].t_end = max(collapsed[-1].t_end, seg.t_end)
                collapsed[-1].idle_ms += seg.idle_ms + away_gap
                collapsed[-1].flickers_skipped += len(pending_flickers) + seg.flickers_skipped
                pending_flickers.clear()
                pending_interrupted = False
                continue
            seg.flickers_skipped += len(pending_flickers)
            pending_flickers.clear()

        # Also re-merge if consecutive surviving segments share identity within max_gap_ms without interruption
        if (
            not pending_interrupted
            and collapsed
            and _sample_identity(collapsed[-1]) == _sample_identity(seg)
            and (seg.t_start - collapsed[-1].t_end) <= max_gap_ms
        ):
            collapsed[-1].t_end = max(collapsed[-1].t_end, seg.t_end)
            collapsed[-1].idle_ms += seg.idle_ms
            collapsed[-1].flickers_skipped += seg.flickers_skipped
            continue

        if collapsed and not seg.from_app:
            prev_stable = collapsed[-1]
            # Fail-closed privacy: never leak a blocked or local_only window into a shareable window event
            if (
                prev_stable.accessibility_trusted is seg.accessibility_trusted
                and not is_blocked_window(prev_stable.app_name, prev_stable.app_bundle, prev_stable.window_title)
                and _can_link_window(prev_stable.app_name, prev_stable.app_bundle)
            ):
                seg.from_app = prev_stable.app_name
                seg.from_window_title = prev_stable.window_title[:240]
                seg.from_document = prev_stable.document_name[:160]

        pending_interrupted = False
        collapsed.append(seg)

    return [m for m in collapsed if m.active_dwell_ms >= min_dwell_ms]


def sample_to_raw_event(sample: WindowSample, *, device_id: str | None = None) -> RawEventIn:
    """Convert a coalesced `WindowSample` into a `RawEventIn` (`source='window'`)."""
    if is_blocked_window(sample.app_name, sample.app_bundle, sample.window_title):
        raise ValueError("Window excluded from capture")
    sample = sample.without_denied_labels()
    dev = device_id or default_device_id()
    doc_label = sample.document_name.strip()
    if sample.window_title:
        title = f"{sample.app_name}: {sample.window_title}"
    elif doc_label:
        title = f"{sample.app_name}: {doc_label}"
    else:
        title = sample.app_name
    project = infer_project_from_window(
        sample.app_name,
        sample.window_title,
        document_path=sample.document_path or None,
        document_project=sample.document_project or None,
    )
    active_ms = sample.active_dwell_ms
    wall_ms = sample.wall_dwell_ms
    idle_ms = max(0, wall_ms - active_ms)
    dwell_sec = round(active_ms / 1000.0, 1)
    source_id = hashlib.sha256(
        f"{sample.source_kind}:{sample.app_name}:{sample.window_title}:{sample.document_path}:{sample.t_start}".encode()
    ).hexdigest()[:24]
    attention = min(1.0, round(0.3 + min(active_ms, 600_000) / 800_000, 3))
    doc_suffix = f" · doc={doc_label}" if doc_label and doc_label not in sample.window_title else ""
    idle_suffix = f", idle {round(idle_ms / 1000.0, 1)}s" if idle_ms >= 1000 else ""
    context: dict[str, Any] = {
        "app_name": sample.app_name,
        "app_bundle": sample.app_bundle,
        "window_title": sample.window_title[:240],
        "dwell_ms": active_ms,
        "active_dwell_ms": active_ms,
        "idle_ms": idle_ms,
        "wall_dwell_ms": wall_ms,
        "capture_backend": sample.source_kind,
    }
    if sample.document_name:
        context["document_name"] = sample.document_name[:160]
    if sample.document_path:
        context["document_path"] = sample.document_path[:320]
    if sample.document_ext:
        context["document_ext"] = sample.document_ext[:16]
    if sample.flickers_skipped > 0:
        context["flickers_skipped"] = int(sample.flickers_skipped)
    # A window can be withdrawn independently. Never spool a previous
    # window's labels on this event, even when both are currently public.
    if sample.accessibility_trusted is not None:
        context["accessibility_trusted"] = bool(sample.accessibility_trusted)
        context["window_title_status"] = (
            "permission_denied" if not sample.accessibility_trusted else "present" if sample.window_title else "empty"
        )

    summary_target = f"{sample.app_name} ({doc_label})" if doc_label else sample.app_name
    return RawEventIn(
        source="window",
        kind="window_focus",
        t_start=sample.t_start,
        t_end=max(sample.t_start, sample.t_end),
        actor="self",
        device_id=dev,
        project=project,
        attention=attention,
        content={
            "title": title[:240],
            "text": f"[{sample.app_name}] {sample.window_title}{doc_suffix} (focus {dwell_sec}s{idle_suffix})".strip(),
            "summary": f"Focused {summary_target} for {dwell_sec}s",
        },
        context=context,
        provenance={
            "connector": f"focus-for-agent/{sample.source_kind}",
            "source_id": source_id,
            "locator": f"window://{sample.app_bundle or sample.app_name}#{sample.t_start}",
        },
        privacy=privacy_for_window(sample.app_name, sample.app_bundle, legacy=sample.legacy_capture),
    )


class WindowFocusCollector:
    """Focus for Agent collector supporting ActivityWatch + native macOS sampling."""

    name = "window"
    source = "window"

    def __init__(
        self,
        *,
        activitywatch_url: str = "http://127.0.0.1:5600",
        min_dwell_ms: int = 10_000,
        max_open_session_ms: int = 300_000,
        max_idle_seconds: float = 120.0,
        idle_pause_seconds: float = 30.0,
        flicker_max_ms: int = 2_000,
        native_sampler: Any | None = None,
        screen_lock_checker: Callable[[], bool] | None = None,
        sample_log_path: Path | None = None,
        allowed_activitywatch_hosts: Iterable[str] | None = None,
    ):
        self.activitywatch_url = activitywatch_url.rstrip("/")
        self._allowed_activitywatch_hosts = allowed_activitywatch_hosts
        self.min_dwell_ms = max(0, min_dwell_ms)
        self.max_open_session_ms = max(self.min_dwell_ms, max_open_session_ms)
        self.max_idle_seconds = max_idle_seconds
        self.idle_pause_seconds = max(5.0, min(idle_pause_seconds, max_idle_seconds))
        self.flicker_max_ms = max(0, flicker_max_ms)
        self._native_sampler = native_sampler or sample_macos_active_window
        self._screen_lock_checker = screen_lock_checker or is_macos_screen_locked
        self._sample_log_path = sample_log_path

    def _activitywatch_available(self) -> bool:
        try:
            base, is_loopback = _validate_activitywatch_base_url(
                self.activitywatch_url,
                allowed_hosts=self._allowed_activitywatch_hosts,
            )
            with _open_activitywatch_url(
                f"{base}/api/0/info",
                timeout=1.0,
                is_loopback=is_loopback,
                allowed_hosts=self._allowed_activitywatch_hosts,
            ) as r:
                return r.status == 200
        except (OSError, urllib.error.URLError, ValueError):
            return False

    def doctor(self) -> dict[str, Any]:
        aw_ok = self._activitywatch_available()
        native_sample = None
        screen_locked = False
        if platform.system() == "Darwin":
            screen_locked = bool(self._screen_lock_checker())
            if not screen_locked:
                native_sample = self._native_sampler()
        return {
            "collector": self.name,
            "source": self.source,
            "available": aw_ok or native_sample is not None or screen_locked,
            "activitywatch_reachable": aw_ok,
            "activitywatch_url": self.activitywatch_url,
            "native_macos_available": native_sample is not None,
            "accessibility_trusted": native_sample.accessibility_trusted if native_sample else None,
            "native_sample_app": native_sample.app_name if native_sample else None,
            "native_sample_document": native_sample.document_name if (native_sample and native_sample.document_name) else None,
            "screen_locked": screen_locked,
        }

    @staticmethod
    def _prev_dict_to_sample(prev: dict[str, Any], *, custom_end_ms: int | None = None) -> WindowSample:
        t_start = int(prev.get("t_start") or 0)
        t_end = int(custom_end_ms if custom_end_ms is not None else (prev.get("t_end") or t_start))
        if t_end < t_start:
            t_end = t_start
        return WindowSample(
            app_name=str(prev.get("app_name") or ""),
            app_bundle=str(prev.get("app_bundle") or ""),
            window_title=str(prev.get("window_title") or ""),
            t_start=t_start,
            t_end=t_end,
            idle_ms=max(0, int(prev.get("idle_ms") or 0)),
            document_path=str(prev.get("document_path") or ""),
            document_name=str(prev.get("document_name") or ""),
            document_ext=str(prev.get("document_ext") or ""),
            document_project=str(prev.get("document_project") or ""),
            flickers_skipped=max(0, int(prev.get("flickers_skipped") or 0)),
            from_app=str(prev.get("from_app") or ""),
            from_window_title=str(prev.get("from_window_title") or ""),
            from_document=str(prev.get("from_document") or ""),
            source_kind="macos_native",
            legacy_capture=prev.get("device_bound") is not True,
            accessibility_trusted=(
                prev["accessibility_trusted"] if isinstance(prev.get("accessibility_trusted"), bool) else None
            ),
        )

    @staticmethod
    def _new_open_session(
        cur: WindowSample,
        *,
        t_start: int | None = None,
        prev_stable: dict[str, Any] | None = None,
        flickers_skipped: int = 0,
    ) -> dict[str, Any]:
        from_app = ""
        from_title = ""
        from_doc = ""
        if isinstance(prev_stable, dict) and prev_stable.get("app_name"):
            prev_app = str(prev_stable.get("app_name") or "")
            prev_bundle = str(prev_stable.get("app_bundle") or "")
            prev_title = str(prev_stable.get("window_title") or "")
            prev_doc = str(prev_stable.get("document_name") or "")
            same_as_prev = (
                prev_app == cur.app_name
                and prev_title == cur.window_title
                and prev_doc == cur.document_name
            )
            if (
                not same_as_prev
                and not is_blocked_window(prev_app, prev_bundle, prev_title)
                and _can_link_window(prev_app, prev_bundle)
            ):
                from_app = prev_app[:120]
                from_title = prev_title[:240]
                from_doc = prev_doc[:160]
        return {
            "app_name": cur.app_name,
            "device_bound": True,
            "app_bundle": cur.app_bundle,
            "window_title": cur.window_title,
            "accessibility_trusted": cur.accessibility_trusted,
            "document_path": cur.document_path,
            "document_name": cur.document_name,
            "document_ext": cur.document_ext,
            "document_project": cur.document_project,
            "t_start": t_start if t_start is not None else cur.t_start,
            "t_end": cur.t_end,
            "idle_ms": 0,
            "last_idle_sec": float(cur.idle_seconds),
            "flickers_skipped": max(0, int(flickers_skipped)),
            "from_app": from_app,
            "from_window_title": from_title,
            "from_document": from_doc,
        }

    def _activitywatch_tail(self, cursor: dict[str, Any]) -> tuple[list[WindowSample], dict[str, Any]]:
        """Re-read the mutable tail of each watcher. Commit its cursor only after delivery."""
        buckets = dict(cursor.get("buckets") or {})
        high_water = int(cursor.get("last_ts_ms") or 0)
        # Legacy cursors held only an end time. Revisit the server's latest page once
        # to recover an overlapping long-running event, without importing older history.
        legacy_end = high_water if not buckets else 0
        starts = {k: v["resume_ms"] for k, v in buckets.items()}
        samples = fetch_activitywatch_window_samples(
            base_url=self.activitywatch_url,
            since_ms=max(0, min(starts.values(), default=0) - 1),
            resume_from_ms=starts,
            allowed_hosts=self._allowed_activitywatch_hosts,
        )
        by_bucket: dict[str, list[WindowSample]] = {}
        for s in samples:
            if s.t_end >= legacy_end:
                by_bucket.setdefault(s.aw_bucket, []).append(s)
        if not by_bucket:
            return [], {}

        changed: list[WindowSample] = []
        for key, rows in by_bucket.items():
            rows.sort(key=lambda s: (s.t_start, s.t_end))
            high_water = max(high_water, max(s.t_end for s in rows))
            merged = coalesce_window_samples(
                rows, min_dwell_ms=self.min_dwell_ms, flicker_max_ms=self.flicker_max_ms,
            )
            # Preserve the start of the last stable block for A → flicker → A.
            # When nothing yet meets the threshold, adjoining short fragments of
            # the current focus may still qualify together on the next poll.
            resume = rows[-1].t_start
            if merged and resume - merged[-1].t_end <= _MAX_GAP_MS:
                resume = merged[-1].t_start
            else:
                for prev in reversed(rows[:-1]):
                    if _sample_identity(prev) != _sample_identity(rows[-1]) or resume - prev.t_end > _MAX_GAP_MS:
                        break
                    resume = prev.t_start
            sent = buckets.get(key, {}).get("sent", [])
            tail = []
            for s in merged:
                signature = hashlib.sha256(
                    repr((_sample_identity(s), s.t_start, s.t_end, s.active_dwell_ms)).encode()
                ).hexdigest()[:24]
                if signature not in sent:
                    changed.append(s)
                if s.t_start >= resume:
                    tail.append(signature)
            buckets[key] = {"resume_ms": resume, "sent": tail}
        return changed, {"last_ts_ms": high_water, "buckets": buckets}

    def sync(self, sink: HubSink, checkpoints: CheckpointBackend) -> SyncReport:
        report = SyncReport(collector=self.name, source=self.source)
        samples: list[WindowSample] = []

        # A transient delivery failure must leave both native and bridge intervals retryable.
        pending: dict[str, dict[str, Any]] = {}

        def stage(key: str, *, cursor: dict[str, Any]) -> None:
            pending[key] = cursor

        # 1. ActivityWatch bridge if running locally
        aw_changes: list[WindowSample] = []
        aw_has_samples = False
        if self._activitywatch_available():
            report.sources_scanned += 1
            cp = checkpoints.get(self.name, f"aw:{self.activitywatch_url}")
            previous = (cp or {}).get("cursor") or {}
            try:
                aw_changes, updated = self._activitywatch_tail(previous)
                if updated:
                    # A stopped watcher can keep serving stale history. Let native
                    # sampling resume once that tail is unchanged and no longer live.
                    aw_has_samples = bool(
                        aw_changes or updated != previous
                        or updated["last_ts_ms"] >= now_ms() - self.max_open_session_ms
                    )
                    if updated != previous:
                        stage(f"aw:{self.activitywatch_url}", cursor=updated)
                    report.watermark = str(updated["last_ts_ms"])
            except (OSError, urllib.error.URLError, ValueError) as exc:
                report.skipped_errors += 1
                report.errors.append(f"activitywatch: {exc}")

        # 2. Optional JSONL sample spool or single native macOS point sample
        sample_log_present = False
        if self._sample_log_path is not None:
            sample_log_text: str | None = None
            try:
                sample_log_text = _read_window_sample_log(
                    self._sample_log_path,
                    max_bytes=MAX_WINDOW_SAMPLE_LOG_BYTES,
                )
                sample_log_present = True
            except FileNotFoundError:
                sample_log_present = False
            except (OSError, ValueError) as exc:
                sample_log_present = True
                report.sources_scanned += 1
                report.skipped_errors += 1
                report.errors.append(f"sample_log: {exc}")
            if sample_log_text is not None:
                report.sources_scanned += 1
                for line in sample_log_text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if not isinstance(obj, dict):
                            raise ValueError("Invalid window sample")
                        trusted = obj.get("accessibility_trusted")
                        if obj.get("window_title_status") in ("permission_denied", "access_revoked"):
                            trusted = False
                        elif trusted is not None and not isinstance(trusted, bool):
                            raise ValueError("Invalid window permission")
                        raw_doc = obj.get("document_url") or obj.get("ax_document") or obj.get("document_path")
                        raw_doc_str = str(raw_doc).strip() if raw_doc is not None else ""
                        doc_meta = sanitize_ax_document(raw_doc_str) if raw_doc_str else None
                        # Fail-closed: if a path/URL was supplied and rejected by sanitize_ax_document,
                        # NEVER fall back to unsanitized document_name/ext/project fields!
                        if raw_doc_str and doc_meta is None:
                            doc_path = doc_name = doc_ext = doc_proj = ""
                        else:
                            doc_path = (doc_meta or {}).get("document_path", "")
                            cand_name = (doc_meta or {}).get("document_name") or str(obj.get("document_name") or "").strip()
                            doc_name = "" if (cand_name and is_sensitive_document_name(cand_name)) else cand_name[:160]
                            doc_ext = (doc_meta or {}).get("document_ext") or (
                                str(obj.get("document_ext") or "").strip()[:16] if doc_name else ""
                            )
                            doc_proj = (doc_meta or {}).get("document_project") or (
                                str(obj.get("document_project") or "").strip()[:80] if doc_name else ""
                            )
                        samples.append(
                            WindowSample(
                                app_name=str(obj["app_name"]),
                                app_bundle=str(obj.get("app_bundle") or ""),
                                window_title=str(obj.get("window_title") or ""),
                                t_start=int(obj["t_start"]),
                                t_end=int(obj.get("t_end") or obj["t_start"]),
                                idle_seconds=float(obj.get("idle_seconds") or 0.0),
                                idle_ms=max(0, int(obj.get("idle_ms") or 0)),
                                document_path=doc_path,
                                document_name=doc_name,
                                document_ext=doc_ext,
                                document_project=doc_proj,
                                source_kind=str(obj.get("source_kind") or "macos_native"),
                                legacy_capture=obj.get("device_bound") is not True,
                                accessibility_trusted=trusted,
                            )
                        )
                    except (ValueError, KeyError, TypeError, OverflowError):
                        report.skipped_errors += 1
        if not sample_log_present and not aw_has_samples and platform.system() == "Darwin":
            report.sources_scanned += 1
            cp = checkpoints.get(self.name, "macos_native:active")
            cursor = dict((cp or {}).get("cursor") or {})
            prev = cursor.get("open_session")
            prev_stable = cursor.get("prev_stable")
            pending_flickers = int(cursor.get("pending_flickers") or 0)

            locked = bool(self._screen_lock_checker())
            cur = None if locked else self._native_sampler()
            if cur is not None and cur.accessibility_trusted is False:
                report.status = "degraded"
                report.message = "macOS Accessibility denied. Only app-level focus is available."
                cur = (
                    None if is_blocked_window(cur.app_name, cur.app_bundle, cur.window_title)
                    else cur.without_denied_labels()
                )

            if cur and is_blocked_window(cur.app_name, cur.app_bundle, cur.window_title):
                cur = None
            if locked or cur is None or cur.idle_seconds > self.max_idle_seconds:
                # Screen lock or AFK threshold reached: flush any open session truncated at last real input
                # and clear prev_stable so multi-hour sleep/lock breaks do not leak stale trails.
                if isinstance(prev, dict):
                    end_ms = int(prev.get("t_end") or 0)
                    if cur is not None and cur.idle_seconds > self.max_idle_seconds:
                        last_active = cur.t_start - int(cur.idle_seconds * 1000)
                        end_ms = min(max(end_ms, last_active), cur.t_start)
                    flushed = self._prev_dict_to_sample(prev, custom_end_ms=end_ms)
                    samples.append(flushed)
                    stage(
                        "macos_native:active",
                        cursor={
                            "open_session": None,
                            "prev_stable": None,
                            "pending_flickers": 0,
                        },
                    )
                elif prev_stable is not None or pending_flickers:
                    stage(
                        "macos_native:active",
                        cursor={
                            "open_session": None,
                            "prev_stable": None,
                            "pending_flickers": 0,
                        },
                    )
            else:
                same_window = (
                    isinstance(prev, dict)
                    and prev.get("device_bound") is True
                    and prev.get("app_name") == cur.app_name
                    and prev.get("window_title") == cur.window_title
                    and prev.get("accessibility_trusted") is cur.accessibility_trusted
                    and str(prev.get("document_path") or "") == cur.document_path
                    and cur.t_start - int(prev.get("t_end") or 0) <= 90_000
                )
                if same_window and isinstance(prev, dict):
                    prev_end = int(prev.get("t_end") or cur.t_start)
                    dt_ms = max(0, cur.t_end - prev_end)
                    prev_idle_sec = float(prev.get("last_idle_sec") or 0.0)
                    # Accumulate idle pauses beyond idle_pause_seconds without double-counting
                    if cur.idle_seconds >= self.idle_pause_seconds:
                        if prev_idle_sec < self.idle_pause_seconds:
                            delta_idle_ms = min(
                                dt_ms,
                                int((cur.idle_seconds - self.idle_pause_seconds) * 1000),
                            )
                        elif cur.idle_seconds >= prev_idle_sec:
                            delta_idle_ms = min(
                                dt_ms,
                                int((cur.idle_seconds - prev_idle_sec) * 1000),
                            )
                        else:
                            delta_idle_ms = 0
                        prev["idle_ms"] = int(prev.get("idle_ms") or 0) + max(0, delta_idle_ms)
                    prev["t_end"] = cur.t_end
                    prev["last_idle_sec"] = float(cur.idle_seconds)

                    if int(prev["t_end"]) - int(prev.get("t_start") or 0) >= self.max_open_session_ms:
                        flushed = self._prev_dict_to_sample(prev)
                        samples.append(flushed)
                        if (
                            flushed.active_dwell_ms >= self.min_dwell_ms
                            and not is_blocked_window(flushed.app_name, flushed.app_bundle, flushed.window_title)
                        ):
                            prev_stable = {
                                "app_name": flushed.app_name,
                                "app_bundle": flushed.app_bundle,
                                "window_title": flushed.window_title,
                                "document_name": flushed.document_name,
                            }
                        prev = self._new_open_session(cur, t_start=cur.t_end, prev_stable=None)
                    stage(
                        "macos_native:active",
                        cursor={
                            "open_session": prev,
                            "prev_stable": prev_stable,
                            "pending_flickers": 0,
                        },
                    )
                else:
                    if isinstance(prev, dict):
                        flushed = self._prev_dict_to_sample(prev)
                        if (
                            flushed.active_dwell_ms >= self.min_dwell_ms
                            and not is_blocked_window(flushed.app_name, flushed.app_bundle, flushed.window_title)
                        ):
                            samples.append(flushed)
                            prev_stable = {
                                "app_name": flushed.app_name,
                                "app_bundle": flushed.app_bundle,
                                "window_title": flushed.window_title,
                                "document_name": flushed.document_name,
                            }
                            pending_flickers = 0
                        else:
                            # Sub-threshold switch (e.g. brief Cmd+Tab pass-through); preserve chain count
                            pending_flickers += 1 + flushed.flickers_skipped
                    if isinstance(prev, dict) and prev.get("accessibility_trusted") is not cur.accessibility_trusted:
                        prev_stable = None
                        pending_flickers = 0
                    new_open = self._new_open_session(
                        cur,
                        prev_stable=prev_stable,
                        flickers_skipped=pending_flickers,
                    )
                    stage(
                        "macos_native:active",
                        cursor={
                            "open_session": new_open,
                            "prev_stable": prev_stable,
                            "pending_flickers": 0,
                        },
                    )

        coalesced = coalesce_window_samples(
            samples,
            min_dwell_ms=self.min_dwell_ms,
            flicker_max_ms=self.flicker_max_ms,
        )
        coalesced.extend(aw_changes)
        if coalesced:
            events = [sample_to_raw_event(s) for s in coalesced]
            res = sink.emit_batch(self.name, events)
            report.record_batch(res, len(events))
            report.watermark = str(max(int(report.watermark or 0), max(s.t_end for s in coalesced)))
        elif report.sources_scanned == 0:
            report.status = "unconfigured"
            report.message = "Neither ActivityWatch nor native macOS window sampler is available"
        for key, value in pending.items():
            checkpoints.put(self.name, key, cursor=value)
        return report
