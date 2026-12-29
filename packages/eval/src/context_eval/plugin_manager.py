"""Platform-neutral Connector Plugin Protocol v1 & Local Plugin Manager for Raw Memory.

Decouples third-party platform integrations (IM clients, social feeds, note apps, etc.)
from the core Raw Memory engine — similar to Magpie / Raycast / Obsidian community plugins:
  - Installed plugins live under `<data_dir>/plugins/<plugin_id>/` with a strict `manifest.json`.
  - Plugins push events strictly via the local open bus (`POST /api/v2/events/batch`).
  - Core NEVER bundles third-party platform code, trademarks, or hardcoded registry URLs.
  - Supports 3 user installation flows (`.rmplugin`/`.zip` upload, local folder, URL/Git/Community Registry)
    plus built-in authoring tools (`scaffold`, `validate`, `pack` -> `.rmplugin` + SHA-256 + registry PR entry).
"""

from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import hmac
import http.client
import io
import ipaddress
import json
import math
import os
import platform
import re
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from context_collectors.registry import (
    BUILTIN_MODULES_CONFIG_FILENAME as BUILTIN_MODULES_CONFIG_FILENAME,
)
from context_collectors.registry import (
    builtin_modules_config_path as builtin_modules_config_path,
)
from context_collectors.registry import (
    get_builtin_module_specs,
    is_builtin_module_enabled,
    load_builtin_modules_config,
)
from context_collectors.registry import (
    set_builtin_module_config as set_builtin_module_config,
)
from context_hub.atomic_io import atomic_write_json, ensure_valid_tempdir, read_json_dict_safe
from context_hub.delivery_witness import observe_delivery
from context_hub.dream_runner import is_capture_privacy_paused
from context_hub.models import now_ms

from . import plugin_receipts

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
SOURCE_NS_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
ENV_KEY_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
DEFAULT_OFFICIAL_REGISTRY_URL = "https://rawmemory.app/registry.json"
REGISTRY_FETCH_TIMEOUT_SEC = 5.0
REGISTRY_FETCH_RETRY_COUNT = 1
REGISTRY_FETCH_RETRY_BACKOFF_SEC = 0.35
REGISTRY_CACHE_MAX_ENTRIES = 32
REGISTRY_STALE_MAX_AGE_SEC = 24 * 60 * 60.0
_REGISTRY_RETRYABLE_HTTP_CODES = frozenset({429, 502, 503, 504})
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB
MAX_ARCHIVE_FILES = 2000
MAX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024  # 150 MB
MAX_MANIFEST_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_REGISTRY_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_PLUGIN_HTTP_REDIRECTS = 5
MAX_PLUGIN_URL_LENGTH = 2048
MAX_CHECKPOINT_COPY_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_ARCHIVE_MEMBER_BYTES = MAX_UNCOMPRESSED_BYTES
_ZIP_READ_CHUNK_BYTES = 65536
_SCAFFOLD_HTTP_MAX_RESPONSE_BYTES = 8 * 1024 * 1024  # 8 MiB
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WK_NET = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_COMPAT_NET = ipaddress.ip_network("::/96")
_BLOCKED_PLUGIN_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
    }
)
_PRIVATE_PLUGIN_HOST_SUFFIXES: tuple[str, ...] = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".corp",
    ".intranet",
    ".arpa",
    ".localdomain",
)
_SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "proxy-authorization", "cookie"}
)
_PLUGIN_COPY_IGNORE_NAMES: frozenset[str] = frozenset(
    {".git", ".build", "__pycache__", "dist", ".DS_Store"}
)
_SAFE_GIT_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
)
_ORIG_URLOPEN = urllib.request.urlopen
_ORIG_GETADDRINFO = socket.getaddrinfo
DEFAULT_PLUGIN_SYNC_COOLDOWN_S = 900.0  # 15 minutes
DAEMON_RESTART_BACKOFF_SCHEDULE_S: tuple[float, ...] = (0.0, 60.0, 180.0, 600.0, 900.0)
DAEMON_RESTART_WINDOW_S = 3600.0
DAEMON_HEALTHY_RESET_S = 300.0
PLUGIN_LOG_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB active + single .1 backup (<= 8 MiB total)

ACTIVE_CORE_NAMESPACES = frozenset(
    {"browser", "clipboard", "window", "ai_chat", "voice", "vault", "notes.manual"}
)
BUILTIN_OFFICIAL_NAMESPACES = frozenset(
    {"calendar.local", "notes.obsidian", "dev.github"}
)
SYNC_ACTION_IDS: tuple[str, ...] = ("sync", "sync_now", "sync_once")
# Inbox imports are manual only. Include their receipts in health without
# turning the action into a background capture source.
DELIVERY_ACTION_IDS = (*SYNC_ACTION_IDS, "sync_inbox")
# Manual diagnostic / permission-check probes never drive scheduled sync cycles.
DIAGNOSTIC_PROBE_ACTION_IDS: frozenset[str] = frozenset(
    {
        "check_permissions",
        "request_permissions",
    }
)
NON_OK_ACTION_STATUSES = frozenset(
    {
        "error",
        "failed",
        "auth_required",
        "cli_missing",
        "not_configured",
        "permission_required",
        "needs_permission",
        "permission_denied",
        "timeout",
        "degraded",
        "exec_error",
    }
)


def capture_counters(raw: Any) -> dict[str, int]:
    """Copy only optional counts and observation times, never plugin text or identifiers."""
    if not isinstance(raw, dict):
        return {}
    fields = ("eligible", "fetched", "limited", "last_complete_ms", "first_incomplete_ms")
    return {k: raw[k] for k in fields if type(raw.get(k)) is int and 0 <= raw[k] < 2**53}


def _coerce_ts_ms(value: Any) -> int:
    """Coerce a positive millisecond epoch timestamp safely (rejecting booleans/non-positives)."""
    if isinstance(value, bool):
        return 0
    try:
        ts = int(value)
    except (TypeError, ValueError):
        return 0
    return ts if ts > 0 else 0


def is_daemon_only_plugin(
    *,
    daemon_configured: bool,
    sync_interval_seconds: Any,
    has_sync_action: bool,
) -> bool:
    """Return True iff a connector plugin runs via a background daemon without a scheduled sync loop."""
    return bool(daemon_configured) and sync_interval_seconds is None and not bool(has_sync_action)


def is_last_run_superseded(
    last_run: dict[str, Any] | None,
    *,
    installed_at_ms: int = 0,
    sync_interval_seconds: Any = None,
    has_sync_action: bool = False,
    daemon_status: dict[str, Any] | None = None,
) -> bool:
    """Return True iff `last_run` is stale/superseded and must not override effective plugin health.

    Platform-neutral rules:
    1. Pre-install staleness (all plugins): any `last_run` with `0 < at_ms < installed_at_ms`
       predates the current install/upgrade/reinstall and is superseded.
    2. Running daemon-only plugin (`daemon_status.configured == True`, `daemon_status.running == True`,
       `sync_interval_seconds is None`, and no scheduled sync action): a non-OK manual diagnostic
       permission probe (`check_permissions` / `request_permissions`, `trigger != "scheduled"`)
       must not override an actively running healthy daemon into degraded/warn. Genuine post-install
       delivery/sync failures and stopped daemons (`running == False`) are never suppressed.
    """
    if not isinstance(last_run, dict):
        return False
    inst_ms = _coerce_ts_ms(installed_at_ms)
    run_ms = _coerce_ts_ms(last_run.get("at_ms"))
    if inst_ms > 0 and run_ms > 0 and run_ms < inst_ms:
        return True

    dstat = daemon_status if isinstance(daemon_status, dict) else {}
    if (
        is_daemon_only_plugin(
            daemon_configured=bool(dstat.get("configured")),
            sync_interval_seconds=sync_interval_seconds,
            has_sync_action=has_sync_action,
        )
        and bool(dstat.get("running"))
    ):
        action = str(last_run.get("action") or "").strip().lower()
        trigger = str(last_run.get("trigger") or "").strip().lower()
        status = str(last_run.get("status") or "").strip().lower()
        is_non_ok = last_run.get("ok") is False or status in NON_OK_ACTION_STATUSES
        if is_non_ok and action in DIAGNOSTIC_PROBE_ACTION_IDS and trigger != "scheduled":
            return True
    return False


def resolve_effective_last_run(
    last_run: dict[str, Any] | None,
    *,
    installed_at_ms: int = 0,
    sync_interval_seconds: Any = None,
    has_sync_action: bool = False,
    daemon_status: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return `last_run` if still effective, or `None` when stale/superseded."""
    if not isinstance(last_run, dict):
        return None
    if is_last_run_superseded(
        last_run,
        installed_at_ms=installed_at_ms,
        sync_interval_seconds=sync_interval_seconds,
        has_sync_action=has_sync_action,
        daemon_status=daemon_status,
    ):
        return None
    return last_run
_GRACEFUL_SIGTERM_RETURN_CODES = frozenset({-15, 143})
_SAFE_PLUGIN_ENV_KEYS: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LC_MESSAGES",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
    "VIRTUAL_ENV",
    "SYSTEMROOT",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
)
_BLOCKED_ENV_PREFIXES: tuple[str, ...] = (
    "OPENAI_",
    "ANTHROPIC_",
    "AWS_",
    "GEMINI_",
    "GOOGLE_API_",
    "AZURE_OPENAI_",
    "GH_",
    "GITHUB_",
    "SLACK_",
    "LINEAR_",
    "STRIPE_",
    "VAULT_",
)
_BLOCKED_ENV_SUBSTRINGS: tuple[str, ...] = (
    "SECRET",
    "TOKEN",
    "API_KEY",
    "APIKEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "AUTH_HEADER",
    "COOKIE",
)


class PendingChatMigration(ValueError):
    """Only the owning connector can validate the former shared chat policy."""


class RegistryUpstreamError(ValueError):
    """Upstream network/HTTP failure while fetching a remote community registry catalog.

    Subclasses `ValueError` so existing callers/tests catching `ValueError` remain compatible,
    while exposing an HTTP proxy status code (`502`, `503`, or `504`) for Workbench routes.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        allow_stale_fallback: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.allow_stale_fallback = bool(allow_stale_fallback)


def _registry_sleep(seconds: float) -> None:
    """Patchable sleep helper for bounded registry fetch retries."""
    if seconds > 0:
        time.sleep(seconds)


class _PluginDNSLookupError(urllib.error.URLError):
    """Transient DNS lookup failure for a syntactically valid public plugin/registry hostname."""


def _is_public_routable_ip(raw_ip: str) -> bool:
    """Return True iff `raw_ip` is a globally routable public IPv4/IPv6 address (fail-closed)."""
    if not isinstance(raw_ip, str) or not raw_ip or "%" in raw_ip:
        return False
    try:
        ip = ipaddress.ip_address(raw_ip)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_routable_ip(str(ip.ipv4_mapped))
        if ip.sixtofour is not None:
            return _is_public_routable_ip(str(ip.sixtofour))
        if ip.teredo is not None:
            srv, cli = ip.teredo
            return _is_public_routable_ip(str(srv)) and _is_public_routable_ip(str(cli))
        if ip in _NAT64_LOCAL_NET or ip in _IPV4_COMPAT_NET or ip.is_site_local:
            return False
        if ip in _NAT64_WK_NET:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            return _is_public_routable_ip(str(embedded_v4))
    elif ip in _CGNAT_NET:
        return False
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return False
    return bool(ip.is_global)


def _plugin_url_origin(url: str) -> tuple[str, str, int] | None:
    """Return canonical `(scheme, host, port)` origin tuple for an HTTP(S) URL."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    eff_port = port if port is not None else (443 if scheme == "https" else 80)
    return scheme, host, eff_port


def _validate_public_plugin_url(url: str, *, resolve_dns: bool = True) -> tuple[str, list[str]]:
    """Fail-closed SSRF guard for remote plugin archives, Git repos, and community registries.

    Enforces strictly public `https://` (port 443, no userinfo/control chars/backslashes, no
    loopback/RFC1918/link-local/IMDS/CGNAT/ULA/IPv6-mapped/NAT64/6to4/Teredo/obfuscated-IP
    targets) and resolves DNS to verify every returned address is globally routable.
    """
    if not isinstance(url, str):
        raise ValueError("URL must be a string")
    u = url.strip()
    if not u or len(u) > MAX_PLUGIN_URL_LENGTH:
        raise ValueError("Invalid remote plugin URL")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in u):
        raise ValueError("Remote plugin URL must not contain whitespace or control characters")
    try:
        parsed = urllib.parse.urlsplit(u)
    except ValueError as exc:
        raise ValueError("Invalid remote plugin URL") from exc
    if parsed.scheme.lower() != "https":
        raise ValueError("Only https:// URLs are allowed for remote plugin resources")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Remote plugin URL must not contain embedded credentials")
    if "\\" in parsed.netloc or "\\" in u.split("?", 1)[0].split("#", 1)[0]:
        raise ValueError("Remote plugin URL contains forbidden backslash characters")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Remote plugin URL has an invalid port") from exc
    if port not in (None, 443):
        raise ValueError("Remote plugin URL must use the standard HTTPS port (443)")

    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or "%" in raw_host or len(raw_host) > 253:
        raise ValueError("Remote plugin URL has an invalid host")

    if ":" in raw_host:
        try:
            ip_obj = ipaddress.ip_address(raw_host)
        except ValueError as exc:
            raise ValueError(f"Invalid IPv6 host in URL: {raw_host}") from exc
        if not _is_public_routable_ip(str(ip_obj)):
            raise ValueError(f"Blocked non-public IP address: {raw_host}")
        return u, [str(ip_obj)]

    try:
        ascii_host = raw_host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise ValueError(f"Invalid hostname in URL: {raw_host}") from exc
    norm_host = ascii_host.rstrip(".")
    if not norm_host or len(norm_host) > 253:
        raise ValueError("Remote plugin URL has an invalid host")

    try:
        ip_obj = ipaddress.ip_address(norm_host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None:
        if not _is_public_routable_ip(str(ip_obj)):
            raise ValueError(f"Blocked non-public IP address: {norm_host}")
        return u, [str(ip_obj)]

    # Reject obfuscated non-canonical IPv4 literals (decimal, octal, hex, short forms like 127.1).
    try:
        socket.inet_aton(norm_host)
    except OSError:
        pass
    else:
        raise ValueError(f"Blocked non-canonical IP literal host: {norm_host}")

    labels = norm_host.split(".")
    if (
        len(labels) < 2
        or norm_host in _BLOCKED_PLUGIN_HOSTS
        or any(norm_host.endswith(sfx) for sfx in _PRIVATE_PLUGIN_HOST_SUFFIXES)
        or labels[-1].isdigit()
        or any(not _HOST_LABEL_RE.match(lbl) for lbl in labels)
    ):
        raise ValueError(f"Blocked private or non-public host: {norm_host}")

    if not resolve_dns:
        return u, []

    try:
        infos = socket.getaddrinfo(norm_host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as exc:
        raise _PluginDNSLookupError(f"Failed to resolve host '{norm_host}': {exc}") from exc

    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            addr = sockaddr[0]
            if addr not in ips:
                ips.append(addr)
    if not ips:
        raise _PluginDNSLookupError(f"No DNS records for host '{norm_host}'")
    for addr in ips:
        if not _is_public_routable_ip(addr):
            raise ValueError(f"Blocked host '{norm_host}' resolving to non-public IP address")
    return u, ips


class _PinnedPluginHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to pre-validated public IP(s) to prevent DNS-rebinding TOCTOU."""

    def __init__(self, host: str, *args: Any, pinned_ips: tuple[str, ...], **kwargs: Any) -> None:
        super().__init__(host, *args, **kwargs)
        self._pinned_ips = pinned_ips

    def connect(self) -> None:
        if getattr(self, "_tunnel_host", None):
            # Explicit user-configured HTTPS proxy: host was already SSRF+DNS validated before tunnel.
            super().connect()
            return
        last_err: OSError | None = None
        for ip in self._pinned_ips:
            raw_sock: socket.socket | None = None
            try:
                raw_sock = socket.create_connection((ip, self.port), self.timeout, self.source_address)
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
                return
            except OSError as exc:
                if raw_sock is not None:
                    with contextlib.suppress(OSError):
                        raw_sock.close()
                last_err = exc
            except BaseException:
                if raw_sock is not None:
                    with contextlib.suppress(OSError):
                        raw_sock.close()
                raise
        raise last_err or OSError("Failed to connect to validated public IP")


class _PinnedPluginHTTPSHandler(urllib.request.HTTPSHandler):
    """HTTPS handler connecting strictly to pre-validated public IPs with full TLS verification."""

    def __init__(self) -> None:
        super().__init__(context=ssl.create_default_context())

    def https_open(self, req: urllib.request.Request) -> Any:
        pinned = getattr(req, "_rm_pinned_ips", None)
        if not pinned:
            _, pinned = _validate_public_plugin_url(req.full_url, resolve_dns=True)
        pinned_tuple = tuple(pinned)

        def _factory(host: str, **kwargs: Any) -> _PinnedPluginHTTPSConnection:
            return _PinnedPluginHTTPSConnection(host, pinned_ips=pinned_tuple, **kwargs)

        return self.do_open(_factory, req)


class _SafePluginRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler validating every hop against public HTTPS SSRF rules."""

    max_redirections = MAX_PLUGIN_HTTP_REDIRECTS

    def __init__(self, *, max_redirects: int = MAX_PLUGIN_HTTP_REDIRECTS) -> None:
        super().__init__()
        self.max_redirections = max(0, int(max_redirects))

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        if not isinstance(newurl, str) or not newurl.strip():
            with contextlib.suppress(Exception):
                if fp is not None:
                    fp.close()
            raise ValueError("Blocked redirect with empty Location")
        if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in newurl):
            with contextlib.suppress(Exception):
                if fp is not None:
                    fp.close()
            raise ValueError("Blocked redirect containing whitespace or control characters")
        hops = int(getattr(req, "_rm_redirect_hops", 0)) + 1
        if hops > self.max_redirections:
            with contextlib.suppress(Exception):
                if fp is not None:
                    fp.close()
            raise ValueError(f"Too many redirects (max {self.max_redirections})")
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        try:
            _, hop_ips = _validate_public_plugin_url(resolved, resolve_dns=True)
        except BaseException:
            with contextlib.suppress(Exception):
                if fp is not None:
                    fp.close()
            raise
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None:
            if _plugin_url_origin(req.full_url) != _plugin_url_origin(resolved):
                for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                    for key in list(hdr_map.keys()):
                        if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                            hdr_map.pop(key, None)
            new_req._rm_pinned_ips = hop_ips  # type: ignore[attr-defined]
            new_req._rm_redirect_hops = hops  # type: ignore[attr-defined]
        return new_req

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        raw_loc = headers.get("location") if headers is not None else None
        if raw_loc is None:
            return None
        if not isinstance(raw_loc, str) or not raw_loc.strip():
            with contextlib.suppress(Exception):
                fp.close()
            raise ValueError("Blocked redirect with empty Location")
        raw_loc_stripped = raw_loc.strip()
        if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw_loc_stripped):
            with contextlib.suppress(Exception):
                fp.close()
            raise ValueError("Blocked redirect containing whitespace or control characters")
        resolved = urllib.parse.urljoin(req.full_url, raw_loc_stripped)
        new_req = self.redirect_request(req, fp, code, msg, headers, resolved)
        with contextlib.suppress(Exception):
            fp.close()
        if new_req is None:
            return None
        return self.parent.open(new_req, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _https_only_proxies() -> dict[str, str]:
    raw = urllib.request.getproxies()
    https_proxy = raw.get("https")
    if isinstance(https_proxy, str) and https_proxy.strip():
        return {"https": https_proxy.strip()}
    return {}


def _build_safe_plugin_opener() -> urllib.request.OpenerDirector:
    """Build a strict HTTPS-only OpenerDirector (no HTTP/file/FTP/data handlers)."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(_https_only_proxies()),
        _PinnedPluginHTTPSHandler(),
        _SafePluginRedirectHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.UnknownHandler(),
    ):
        opener.add_handler(handler)
    return opener


def _open_safe_public_https(req: urllib.request.Request, *, timeout: float) -> Any:
    """Validate public HTTPS SSRF rules, pin DNS IPs, and open with safe redirect handling."""
    urlopen_patched = urllib.request.urlopen is not _ORIG_URLOPEN
    dns_patched = socket.getaddrinfo is not _ORIG_GETADDRINFO
    should_resolve_dns = (not urlopen_patched) or dns_patched
    _, pinned_ips = _validate_public_plugin_url(req.full_url, resolve_dns=should_resolve_dns)
    if urlopen_patched:
        return urllib.request.urlopen(req, timeout=timeout)
    req._rm_pinned_ips = pinned_ips  # type: ignore[attr-defined]
    req._rm_redirect_hops = 0  # type: ignore[attr-defined]
    return _build_safe_plugin_opener().open(req, timeout=timeout)


def _read_http_response_bounded(
    resp: Any,
    *,
    max_bytes: int,
    deadline: float | None = None,
    label: str = "HTTP response",
) -> bytes:
    """Read an HTTP response in bounded chunks, rejecting payloads > `max_bytes` fail-closed."""
    limit = max(1, int(max_bytes))
    headers = getattr(resp, "headers", None)
    if headers is not None and hasattr(headers, "get"):
        raw_cl = headers.get("Content-Length")
        if raw_cl is not None:
            try:
                parsed_cl = int(str(raw_cl).strip())
            except (TypeError, ValueError):
                parsed_cl = None
            if parsed_cl is not None and parsed_cl > limit:
                raise ValueError(f"{label} exceeds maximum size ({limit} bytes)")
    chunks: list[bytes] = []
    total = 0
    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError(f"{label} download timed out")
        to_read = min(_ZIP_READ_CHUNK_BYTES, limit - total + 1)
        try:
            chunk = resp.read(to_read)
        except TypeError:
            if total != 0:
                raise
            chunk = resp.read()
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise ValueError(f"Expected bytes while reading {label}") from None
            if len(chunk) > limit:
                raise ValueError(f"{label} exceeds maximum size ({limit} bytes)") from None
            return bytes(chunk)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):
            raise ValueError(f"Expected bytes while reading {label}")
        total += len(chunk)
        if total > limit:
            raise ValueError(f"{label} exceeds maximum size ({limit} bytes)")
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def _read_local_file_bounded(path: Path, *, max_bytes: int, label: str = "file") -> bytes:
    """Read a regular local file via `O_NOFOLLOW | O_NONBLOCK` with a hard byte cap."""
    limit = max(1, int(max_bytes))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label} must be a regular file: {path.name}")
        if st.st_size > limit:
            raise ValueError(f"{label} exceeds maximum size ({limit} bytes)")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    chunks: list[bytes] = []
    total = 0
    with fh:
        while True:
            to_read = min(_ZIP_READ_CHUNK_BYTES, limit - total + 1)
            chunk = fh.read(to_read)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise ValueError(f"{label} exceeds maximum size ({limit} bytes)")
            chunks.append(chunk)
    return b"".join(chunks)


def _build_hardened_git_env(source_env: dict[str, str] | None = None) -> dict[str, str]:
    """Construct a secret-scrubbed, non-interactive environment for `git clone`."""
    src = os.environ if source_env is None else source_env
    env: dict[str, str] = {k: src[k] for k in _SAFE_GIT_ENV_KEYS if k in src}
    for tmp_key in ("TMPDIR", "TEMP", "TMP"):
        raw_tmp = env.get(tmp_key)
        if raw_tmp and (not os.path.isdir(raw_tmp) or not os.access(raw_tmp, os.W_OK | os.X_OK)):
            env.pop(tmp_key, None)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ALLOW_PROTOCOL": "https",
            "GCM_INTERACTIVE": "never",
        }
    )
    return env


def _build_hardened_git_clone_cmd(url: str, clone_dir: Path) -> list[str]:
    """Build an argument-injection-proof, protocol/hook/symlink-hardened `git clone` argv."""
    return [
        "git",
        "-c",
        "protocol.file.allow=never",
        "-c",
        "protocol.allow=user",
        "-c",
        "protocol.https.allow=always",
        "-c",
        "protocol.http.allow=never",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "protocol.ssh.allow=never",
        "-c",
        "protocol.git.allow=never",
        "-c",
        "core.symlinks=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.sshCommand=/bin/false",
        "-c",
        "http.followRedirects=false",
        "-c",
        "credential.helper=",
        "-c",
        "submodule.recurse=false",
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--no-recurse-submodules",
        "--",
        url,
        str(clone_dir),
    ]


def _classify_registry_upstream_error(exc: Exception) -> tuple[RegistryUpstreamError, bool]:
    """Classify an upstream registry fetch exception into `(typed_error, retryable)`."""
    if isinstance(exc, TimeoutError) or getattr(exc, "errno", None) == errno.ETIMEDOUT:
        return (
            RegistryUpstreamError(
                f"社区目录请求超时（>{int(REGISTRY_FETCH_TIMEOUT_SEC)} 秒），请检查网络连接或稍后重试",
                status_code=504,
                allow_stale_fallback=True,
            ),
            True,
        )
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        reason = str(getattr(exc, "reason", "") or "").strip()
        with contextlib.suppress(Exception):
            exc.close()
        detail = f"HTTP {code}: {reason}" if reason else f"HTTP {code}"
        status_code = 503 if code in (503, 429) else 502
        retryable = code in _REGISTRY_RETRYABLE_HTTP_CODES
        allow_stale = retryable or code >= 500
        return (
            RegistryUpstreamError(
                f"无法获取社区目录（{detail}），请检查网络或地址是否正确",
                status_code=status_code,
                allow_stale_fallback=allow_stale,
            ),
            retryable,
        )
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, TimeoutError) or getattr(reason, "errno", None) == errno.ETIMEDOUT:
            return (
                RegistryUpstreamError(
                    f"社区目录请求超时（>{int(REGISTRY_FETCH_TIMEOUT_SEC)} 秒），请检查网络连接或稍后重试",
                    status_code=504,
                    allow_stale_fallback=True,
                ),
                True,
            )
        return (
            RegistryUpstreamError(
                f"无法获取社区目录（{reason}），请检查网络或地址是否正确",
                status_code=502,
                allow_stale_fallback=True,
            ),
            True,
        )
    return (
        RegistryUpstreamError(
            f"获取社区目录失败：{exc}",
            status_code=502,
            allow_stale_fallback=True,
        ),
        True,
    )


def _public_run_summary(run: dict[str, Any] | None) -> dict[str, Any] | None:
    if not run:
        return None
    counters = {
        "at_ms", "ok", "created", "updated", "existing", "returncode", "duration_ms",
        "last_success_at_ms", "consecutive_failures", "consecutive_degraded",
        "last_interrupted_at_ms", "last_interrupted_returncode", "interrupted",
    }
    safe = {key: value for key, value in run.items() if key in counters and isinstance(value, (bool, int))}
    status = str(run.get("status") or "")
    if status in NON_OK_ACTION_STATUSES or status in {"ok", "interrupted", "success"}:
        safe["status"] = status
    return safe


def _sensitive_setting(field: dict[str, Any]) -> bool:
    """Existing manifests may predate the explicit write-only field marker."""
    if field.get("secret") or field.get("type") == "password":
        return True
    label = str(field.get("label") or "")
    key = re.sub(r"[^A-Za-z0-9]", "", str(field.get("key") or "")).upper()
    return any(part in key for part in (
        "PASSWORD", "PASSWD", "PASSPHRASE", "SECRET", "APIKEY", "ACCESSKEY", "PRIVATEKEY",
        "TOKEN", "CREDENTIAL", "COOKIE", "AUTHORIZATION", "AUTHHEADER", "BEARER", "SESSIONKEY",
    )) or bool(re.search(r"密码|口令|密钥|私钥|凭据|令牌|password|passphrase|secret|api[ _-]?key|access[ _-]?token", label, re.I))


def _sensitive_keys(manifest: dict[str, Any]) -> set[str]:
    schema = manifest.get("settings_schema")
    if not isinstance(schema, list):
        return set()
    return {
        f["key"] for f in schema
        if isinstance(f, dict) and isinstance(f.get("key"), str) and _sensitive_setting(f)
    }


def _sensitive_config(config: dict[str, Any] | None) -> bool:
    return any(_sensitive_setting({"key": key}) for key in (config or {}))


def public_plugin_manifest(manifest: dict[str, Any], config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Only the presence of a stored credential may reach the browser, never its current/default value."""
    private = _sensitive_keys(manifest)
    if not private and not _sensitive_config(config):
        return manifest
    schema = []
    for field in manifest.get("settings_schema") or []:
        if not isinstance(field, dict):
            continue
        key = field.get("key")
        if isinstance(key, str) and key in private:
            field = {
                "key": key, "type": "password", "secret": True, "label": field.get("label") or key,
                "default": None, "options": [], "configured": bool((config or {}).get(key)),
            }
        schema.append(field)
    result = {**manifest, "settings_schema": schema}
    # A third-party launcher may include credentials in command arguments.
    for key in ("daemon", "actions"):
        records = result.get(key)
        if isinstance(records, dict):
            result[key] = {k: v for k, v in records.items() if k not in ("command", "args")}
        elif isinstance(records, list):
            result[key] = [{k: v for k, v in a.items() if k not in ("command", "args")}
                           for a in records if isinstance(a, dict)]
    return result


def _public_config(manifest: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    # Runtime configurations may also contain credentials no longer present in the manifest.
    # Only declared simple control values participate in the public settings form.
    private = _sensitive_keys(manifest)
    keys = {field["key"] for field in manifest["settings_schema"]} - private
    return {
        key: value for key, value in config.items() if key in keys and (
            value is None or isinstance(value, (str, bool, int, float))
            or (isinstance(value, list) and all(isinstance(item, str) for item in value))
        )
    }


class PluginSettingField(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    key: str = Field(..., min_length=1, max_length=80)
    type: Literal["boolean", "string", "text", "string_list", "select", "password"] = "boolean"
    secret: bool = False
    label: str = Field(..., min_length=1, max_length=160)
    description: str = Field(default="", max_length=400)
    default: Any = None
    group: str = Field(default="采集设置", max_length=80)
    options: list[dict[str, str]] = Field(default_factory=list)


class PluginDaemonSpec(BaseModel):
    command: list[str] = Field(..., min_length=1, max_length=8)
    args: list[str] = Field(default_factory=list, max_length=32)
    permissions_hint: str = Field(default="", max_length=400)
    auto_start: bool = False


class PluginActionSpec(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    label: str = Field(..., min_length=1, max_length=80)
    description: str = Field(default="", max_length=240)
    command: list[str] = Field(..., min_length=1, max_length=8)
    args: list[str] = Field(default_factory=list, max_length=32)


_LEGACY_SAFE_CONFIG_FILES: frozenset[str] = frozenset(
    {
        # Legacy v0.4.x chat connector manifests share this exact allowlist path.
        "inbox/chat/chat_allowlist.json",
    }
)
# Published v0.4.0–v0.4.6 chat connectors bumped schema_version to 2 before
# migrating config_file into plugin_configs/ in v0.4.7. Keep core strictly
# platform-neutral (zero vendor names) while confining the v2 compatibility
# exception strictly to pre-0.4.7 chat/im_threads connector manifests.
_LEGACY_V2_CHAT_MIN_VERSION = (0, 4, 0)
_LEGACY_V2_CHAT_MAX_EXCLUSIVE_VERSION = (0, 4, 7)


def _is_legacy_v2_chat_manifest(
    *,
    version: str | None,
    icon: str | None,
    ui_views: list[str] | tuple[str, ...] | None,
) -> bool:
    if icon != "chat":
        return False
    if not ui_views or "im_threads" not in ui_views:
        return False
    ver_str = version.strip().lstrip("vV") if isinstance(version, str) else ""
    if not ver_str:
        return False
    try:
        parsed = Version(ver_str)
    except InvalidVersion:
        return False
    if parsed.epoch != 0:
        return False
    release_triplet = (parsed.major, parsed.minor, parsed.micro)
    return _LEGACY_V2_CHAT_MIN_VERSION <= release_triplet < _LEGACY_V2_CHAT_MAX_EXCLUSIVE_VERSION


def _is_legacy_safe_config_file(
    raw_parts: list[str],
    norm_posix: str,
    *,
    schema_version: int,
    version: str | None = None,
    icon: str | None = None,
    ui_views: list[str] | tuple[str, ...] | None = None,
) -> bool:
    if raw_parts != norm_posix.split("/") or norm_posix not in _LEGACY_SAFE_CONFIG_FILES:
        return False
    if schema_version == 1:
        return True
    if schema_version == 2:
        return _is_legacy_v2_chat_manifest(version=version, icon=icon, ui_views=ui_views)
    return False


def _separate_extension(item: dict[str, Any]) -> bool:
    """Keep live chat/desktop feed bridges independent, including legacy catalogs."""
    views = item.get("ui_views") or []
    capabilities = item.get("capabilities") or []
    return bool(
        item.get("separate_extension") is True
        or ("im_threads" in views and ("social_feed" in views or "live_daemon" in capabilities))
    )


class ConnectorManifest(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    schema_version: Literal[1, 2] = 1
    id: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    version: str = Field(default="0.1.0", min_length=1, max_length=40)
    author: str = Field(default="Community", max_length=120)
    license: str = Field(default="MIT", max_length=60)
    homepage: str = Field(default="", max_length=400)
    repository: str = Field(default="", max_length=400)
    description: str = Field(default="", max_length=600)
    disclaimer: str = Field(default="", max_length=800)
    source_namespace: str = Field(..., min_length=2, max_length=100)
    icon: Literal["chat", "rss", "globe", "mail", "calendar", "doc", "tasks", "code", "plug"] = "plug"
    # The fallback only applies to an unversioned third-party manifest that
    # declared no audience. New scaffolds explicitly require device support.
    default_privacy: Literal["local_only", "redacted", "shareable"] = "local_only"
    default_device_bound: bool = Field(default=False, strict=True)
    separate_extension: bool = Field(default=False, strict=True)
    consumption_mode: Literal["narrative", "live_state", "hybrid"] = "narrative"
    default_ttl_hours: int | None = Field(default=None, ge=1, le=2160)
    max_body_chars: int = Field(default=32768, ge=512, le=2 * 1024 * 1024)
    rate_cap_per_sync: int = Field(default=500, ge=10, le=10000)
    ui_views: list[
        Literal["im_threads", "social_feed", "article_reader", "other_feeds", "raw_stream", "status_only"]
    ] = Field(default_factory=lambda: ["raw_stream"])
    surface_labels: dict[str, str] = Field(default_factory=dict)
    capabilities: list[str] = Field(default_factory=list)
    platforms: list[str] = Field(default_factory=lambda: ["darwin", "linux", "win32"])
    config_file: str = Field(default="", max_length=200)
    settings_schema: list[PluginSettingField] = Field(default_factory=list)
    daemon: PluginDaemonSpec | None = None
    actions: list[PluginActionSpec] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list, max_length=16)
    sync_interval_seconds: int | None = Field(default=None, ge=60, le=86400)
    replaces: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("id")
    @classmethod
    def _check_id(cls, v: str) -> str:
        s = v.strip().lower()
        if not PLUGIN_ID_RE.match(s):
            raise ValueError(f"Invalid plugin id '{v}': use lowercase letters, digits, '.', '-', '_'")
        return s

    @field_validator("replaces", mode="before")
    @classmethod
    def _check_replaces(cls, v: Any) -> list[str]:
        if v is None:
            return []
        raw_items = [v] if isinstance(v, str) else list(v)
        out: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            s = str(item or "").strip().lower()
            if not s:
                continue
            if not PLUGIN_ID_RE.match(s):
                raise ValueError(
                    f"Invalid replaces plugin id '{item}': use lowercase letters, digits, '.', '-', '_'"
                )
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    @field_validator("source_namespace")
    @classmethod
    def _check_source(cls, v: str) -> str:
        s = v.strip().lower()
        if not SOURCE_NS_RE.match(s):
            raise ValueError(
                f"Invalid source_namespace '{v}': expected lowercase identifier or 'a.b' namespace"
            )
        return s

    @field_validator("config_file")
    @classmethod
    def _check_config_file(cls, v: str, info: ValidationInfo) -> str:
        s = v.strip()
        if not s:
            return ""
        if "\x00" in s or "\\" in s:
            raise ValueError("config_file must be a safe POSIX relative path inside 'plugin_configs/'")
        raw_parts = s.split("/")
        p = Path(s)
        if p.is_absolute() or any(part in {"", ".", ".."} for part in raw_parts) or any(
            part in {"", ".", ".."} for part in p.parts
        ):
            raise ValueError("config_file must be a safe relative path inside 'plugin_configs/' without '..'")
        norm = p.as_posix()
        raw_sv = info.data.get("schema_version")
        schema_ver = raw_sv if isinstance(raw_sv, int) and not isinstance(raw_sv, bool) else 0
        raw_ver = info.data.get("version")
        raw_icon = info.data.get("icon")
        raw_views = info.data.get("ui_views")
        if _is_legacy_safe_config_file(
            raw_parts,
            norm,
            schema_version=schema_ver,
            version=raw_ver if isinstance(raw_ver, str) else None,
            icon=raw_icon if isinstance(raw_icon, str) else None,
            ui_views=raw_views if isinstance(raw_views, (list, tuple)) else None,
        ):
            return norm
        if len(raw_parts) < 2 or raw_parts[0] != "plugin_configs":
            raise ValueError(
                "config_file must stay strictly inside 'plugin_configs/' (e.g. 'plugin_configs/<plugin_id>.json')"
            )
        return norm


def _safe_rel_path(member: str) -> Path:
    """Reject Zip-Slip absolute paths or '..' segments."""
    norm = member.replace("\\", "/").lstrip("/")
    p = Path(norm)
    if not norm or p.is_absolute() or ".." in p.parts:
        raise ValueError(f"Unsafe archive path: {member}")
    return p


def is_blocked_plugin_env_key(key: str) -> bool:
    """Return True if an environment variable name is a sensitive secret/token that must never leak to plugins."""
    up = (key or "").strip().upper()
    if not up:
        return True
    if any(up.startswith(pfx) for pfx in _BLOCKED_ENV_PREFIXES):
        return True
    return any(sub in up for sub in _BLOCKED_ENV_SUBSTRINGS)


def build_sanitized_plugin_env(
    *,
    data_dir: Path,
    workbench_url: str,
    plugin_dir: Path,
    config_path: Path,
    state_dir: Path | None = None,
    plugin_privacy: str | None = None,
    plugin_device_bound: bool = False,
    passthrough_keys: list[str] | None = None,
    extra: dict[str, str] | None = None,
    source_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct a strict allowlist + proxy-preserving subprocess environment for connector plugins.

    Never passes unrelated host API keys, tokens, or credentials (`OPENAI_*`, `ANTHROPIC_*`,
    `AWS_*`, `*_TOKEN`, `*_SECRET`, `*_API_KEY`) into community plugin processes — even if listed
    in `manifest.env_passthrough`.
    """
    src = os.environ if source_env is None else source_env
    env: dict[str, str] = {k: src[k] for k in _SAFE_PLUGIN_ENV_KEYS if k in src}
    for tmp_key in ("TMPDIR", "TEMP", "TMP"):
        raw_tmp = env.get(tmp_key)
        if raw_tmp and (not os.path.isdir(raw_tmp) or not os.access(raw_tmp, os.W_OK | os.X_OK)):
            env.pop(tmp_key, None)
    for raw_k in passthrough_keys or []:
        k = str(raw_k or "").strip()
        if not k or not ENV_KEY_NAME_RE.match(k) or is_blocked_plugin_env_key(k):
            continue
        if k in src:
            env[k] = src[k]
    env.update(
        {
            "RAW_MEMORY_DATA_DIR": str(data_dir),
            "RAW_MEMORY_WORKBENCH_URL": workbench_url.rstrip("/"),
            "RAW_MEMORY_PLUGIN_DIR": str(plugin_dir),
            "RAW_MEMORY_PLUGIN_CONFIG": str(config_path),
            "PYTHONUNBUFFERED": "1",
        }
    )
    if state_dir is not None:
        env["RAW_MEMORY_PLUGIN_STATE_DIR"] = str(state_dir)
    if extra:
        for k, v in extra.items():
            if not is_blocked_plugin_env_key(k):
                env[str(k)] = str(v)
    # Host-owned settings cannot be shadowed by a passthrough or fixture.
    env.pop("RAW_MEMORY_PLUGIN_PRIVACY", None)
    env.pop("RAW_MEMORY_PLUGIN_DEVICE_BOUND", None)
    if plugin_privacy in {"local_only", "redacted", "shareable"}:
        env["RAW_MEMORY_PLUGIN_PRIVACY"] = plugin_privacy
    if plugin_device_bound:
        env["RAW_MEMORY_PLUGIN_DEVICE_BOUND"] = "1"
    return env


def is_plugin_privacy_paused(data_dir: Path) -> bool:
    """Return True when global capture privacy pause is active (`<data_dir>/privacy_pause.json`).

    Supports both `{"paused_until_ms": ...}` (macOS native app & collectors) and
    `{"paused": true, "until_ms": ...}` (AutoDream). Fails closed on corrupt JSON.
    """
    pause_path = Path(data_dir).expanduser() / "privacy_pause.json"
    if not pause_path.is_file():
        return False
    data, corrupt = read_json_dict_safe(pause_path)
    if corrupt or not isinstance(data, dict):
        return True
    now = now_ms()
    paused_until = data.get("paused_until_ms")
    if paused_until is not None:
        with contextlib.suppress(TypeError, ValueError):
            if int(paused_until) > now:
                return True
    if bool(data.get("paused")):
        until_ms = data.get("until_ms")
        if until_ms is None:
            return True
        with contextlib.suppress(TypeError, ValueError):
            return int(until_ms) > now
        return True
    return False


def list_builtin_modules_state(
    data_dir: Path,
    *,
    counts_map: dict[str, dict[str, Any]] | None = None,
    installed_plugins: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Build unified status list of all official built-in modules (`tier == 'builtin'`)."""
    cfg, corrupt = load_builtin_modules_config(data_dir)
    modules_cfg = cfg.get("modules") or {}
    legacy_by_source: dict[str, dict[str, Any]] = {}
    for pl in installed_plugins or []:
        src = str(pl.get("source_namespace") or "")
        if src and src not in legacy_by_source:
            legacy_by_source[src] = pl

    out: list[dict[str, Any]] = []
    for sp in get_builtin_module_specs():
        src = str(sp["source"])
        mod_cfg = modules_cfg.get(src) or {}
        toggleable = bool(sp.get("toggleable", False))
        if corrupt and toggleable:
            enabled = False
        elif toggleable and "enabled" in mod_cfg:
            enabled = bool(mod_cfg["enabled"])
        else:
            enabled = bool(sp.get("default_enabled", True))
        legacy_pl = legacy_by_source.get(src)
        legacy_sync_act: dict[str, Any] | None = None
        if isinstance(legacy_pl, dict):
            acts = legacy_pl.get("actions") or []
            for aid in SYNC_ACTION_IDS:
                legacy_sync_act = next((a for a in acts if isinstance(a, dict) and a.get("id") == aid), None)
                if legacy_sync_act is not None:
                    break
        effective_privacy = str(
            mod_cfg.get("privacy_tier")
            or (legacy_pl.get("effective_privacy") if isinstance(legacy_pl, dict) else None)
            or sp.get("default_privacy")
            or "shareable"
        )
        raw_counts = (counts_map or {}).get(src) or {}
        counts = {
            "total": int(raw_counts.get("total") or 0),
            "shareable": int(raw_counts.get("shareable") or 0),
            "local_only": int(raw_counts.get("local_only") or 0),
            "last_t_start": int(raw_counts.get("last_t_start") or 0),
        }
        out.append(
            {
                **sp,
                "tier": "builtin",
                "builtin_official": sp.get("category") == "builtin_official",
                "enabled": enabled,
                "toggleable": toggleable,
                "effective_privacy": effective_privacy,
                "privacy_override": mod_cfg.get("privacy_tier"),
                "counts": counts,
                "reconciled_legacy_plugin": legacy_pl is not None,
                "legacy_plugin_id": legacy_pl.get("id") if isinstance(legacy_pl, dict) else None,
                "legacy_plugin_version": legacy_pl.get("version") if isinstance(legacy_pl, dict) else None,
                "legacy_sync_action_id": legacy_sync_act.get("id") if isinstance(legacy_sync_act, dict) else None,
                "legacy_sync_action_label": legacy_sync_act.get("label") if isinstance(legacy_sync_act, dict) else None,
                "updated_at_ms": int(mod_cfg.get("updated_at_ms") or 0),
            }
        )
    return out, corrupt


def _normalize_expected_sha256(expected_sha256: str | None) -> str | None:
    if expected_sha256 is None:
        return None
    s = expected_sha256.strip().lower()
    if not s:
        return None
    if s.startswith("sha256:"):
        s = s[7:].strip()
    if not SHA256_HEX_RE.match(s):
        raise ValueError("Invalid expected_sha256: expected a 64-character lowercase hex SHA-256 digest")
    return s


def parse_action_stdout_report(stdout: str) -> dict[str, Any] | None:
    """Parse structured JSON summary printed by connector plugin sync actions."""
    text = (stdout or "").strip()
    if not text:
        return None
    candidates = [text]
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if lines:
        candidates.extend(reversed(lines[-6:]))
    for cand in candidates:
        if not (cand.startswith("{") and cand.endswith("}")):
            continue
        try:
            obj = json.loads(cand)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict) and (
            "status" in obj or "ingest" in obj or "notes" in obj or "created" in obj or "error" in obj
        ):
            return obj
    return None


def _reap_if_child(pid: int) -> None:
    """Non-blocking waitpid to reap an exited direct child daemon (prevents zombie false-alive)."""
    if pid <= 0 or not hasattr(os, "waitpid"):
        return
    with contextlib.suppress(ChildProcessError, OSError):
        os.waitpid(pid, os.WNOHANG)


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    _reap_if_child(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _verify_pid_matches_plugin(
    pid: int,
    *,
    plugin_id: str,
    plugin_dir: Path,
    expected_cmd: list[str] | None = None,
) -> bool | None:
    """Verify via OS process table that `pid` actually belongs to this plugin (prevents PID-reuse mis-kills).

    Returns:
      - True: process is alive and confirmed to belong to this plugin.
      - False: process is dead OR confirmed to be an unrelated process.
      - None: process is alive, but OS inspection failed/timed out (indeterminate; callers MUST NOT unlink PID file).
    """
    if not _pid_is_alive(pid):
        return False
    if platform.system().lower() not in {"darwin", "linux"} or not shutil.which("ps"):
        return True
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=,command="],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except Exception:
        return None if _pid_is_alive(pid) else False
    if proc.returncode != 0:
        return None if _pid_is_alive(pid) else False
    raw_line = (proc.stdout or "").strip()
    if not raw_line:
        return None if _pid_is_alive(pid) else False
    parts = raw_line.split(None, 1)
    proc_stat = parts[0] if parts else ""
    if proc_stat.startswith("Z"):
        return False
    cmdline = parts[1].strip() if len(parts) > 1 else ""
    if not cmdline:
        return None if _pid_is_alive(pid) else False
    cmdline_low = cmdline.lower()
    if str(plugin_dir).lower() in cmdline_low or plugin_id.lower() in cmdline_low:
        return True
    if expected_cmd:
        exe_name = Path(expected_cmd[0]).name.lower()
        exe_stem = Path(expected_cmd[0]).stem.lower()
        # Check whether an explicit distinctive argument (e.g. script path or marker) AND executable family match
        non_flag_args = [a for a in expected_cmd[1:] if len(a) >= 4 and not a.startswith("-")]
        if (
            non_flag_args
            and any(a.lower() in cmdline_low for a in non_flag_args)
            and (not exe_stem or exe_stem in cmdline_low or exe_name in cmdline_low or "python" in cmdline_low)
        ):
            return True
        if (
            exe_name
            and exe_name not in {"python", "python3", "sh", "bash", "zsh", "node", "env"}
            and exe_name in cmdline_low
        ):
            return True
    return False


def _pid_matches_plugin(
    pid: int,
    *,
    plugin_id: str,
    plugin_dir: Path,
    expected_cmd: list[str] | None = None,
) -> bool:
    """Boolean wrapper around `_verify_pid_matches_plugin` (returns True only when positively verified)."""
    return _verify_pid_matches_plugin(
        pid,
        plugin_id=plugin_id,
        plugin_dir=plugin_dir,
        expected_cmd=expected_cmd,
    ) is True


def _platform_key() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "darwin"
    if sys_name == "windows":
        return "win32"
    return "linux"


class PluginManager:
    """Manages community Connector plugins under `<data_dir>/plugins/`."""

    def __init__(self, data_dir: Path) -> None:
        self.root = Path(data_dir).expanduser()
        self.plugins_dir = self.root / "plugins"
        self.plugin_state_root = self.root / "plugin_state"
        self.logs_dir = self.root / "logs"
        self.state_path = self.plugins_dir / "plugins_state.json"
        self._state_lock = threading.RLock()
        self._action_locks_guard = threading.Lock()
        self._action_locks: dict[str, threading.Lock] = {}
        self._daemon_locks_guard = threading.Lock()
        self._daemon_locks: dict[str, threading.RLock] = {}
        self._log_locks_guard = threading.Lock()
        self._log_locks: dict[str, threading.Lock] = {}
        self._scheduler_lock = threading.Lock()
        self._scheduler_stop: threading.Event | None = None
        self._scheduler_thread: threading.Thread | None = None
        self._scheduler_last_cycle_ms: int = 0
        self._scheduler_last_summary: dict[str, Any] | None = None
        self._daemon_supervision_lock = threading.Lock()
        self._daemon_supervision: dict[str, dict[str, Any]] = {}
        self._registry_disk_lru: dict[str, float] = {}

    def _ensure_dirs(self) -> None:
        self.plugins_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.plugin_state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _action_lock(self, plugin_id: str) -> threading.Lock:
        with self._action_locks_guard:
            lock = self._action_locks.get(plugin_id)
            if lock is None:
                lock = threading.Lock()
                self._action_locks[plugin_id] = lock
            return lock

    def _daemon_lock(self, plugin_id: str) -> threading.RLock:
        with self._daemon_locks_guard:
            lock = self._daemon_locks.get(plugin_id)
            if lock is None:
                lock = threading.RLock()
                self._daemon_locks[plugin_id] = lock
            return lock

    def _log_lock(self, plugin_id: str) -> threading.Lock:
        with self._log_locks_guard:
            lock = self._log_locks.get(plugin_id)
            if lock is None:
                lock = threading.Lock()
                self._log_locks[plugin_id] = lock
            return lock

    def _load_state(self, *, read_only: bool = False) -> dict[str, Any]:
        default: dict[str, Any] = {
            "enabled": {},
            "meta": {},
            "registries": [],
            "last_runs": {},
            "last_syncs": {},
            "privacy_overrides": {},
            "daemon_desired": {},
            "_corrupt": False,
        }
        with self._state_lock:
            if not self.state_path.is_file():
                return default
            obj, is_corrupt = read_json_dict_safe(self.state_path, backup_invalid=not read_only)
            if is_corrupt or not isinstance(obj, dict):
                return {**default, "_corrupt": True}
            runs = dict(obj.get("last_runs") or {})
            syncs = dict(obj.get("last_syncs") or {})
            # Older hosts treated a clean process exit with no configured
            # source as a successful delivery. Correct the view on read.
            for history in (runs, syncs):
                for record in history.values():
                    if (isinstance(record, dict) and record.get("status") == "not_configured"
                            and record.get("ok") is True):
                        record["ok"] = False
                        if record.get("action") in DELIVERY_ACTION_IDS:
                            record["consecutive_failures"] = max(1, self._nonneg_int(record.get("consecutive_failures")))
                            if record.get("last_success_at_ms") == record.get("at_ms"):
                                record.pop("last_success_at_ms", None)
            # Retain the most recent real sync from pre-v2. A settings check
            # must not move the delivery clock or clear a failure.
            for plugin_id, record in runs.items():
                if isinstance(record, dict) and record.get("action") in DELIVERY_ACTION_IDS:
                    syncs.setdefault(plugin_id, plugin_receipts.without_capture(record))
            raw_desired = obj.get("daemon_desired")
            daemon_desired = (
                {str(k): v for k, v in raw_desired.items() if isinstance(v, bool)}
                if isinstance(raw_desired, dict)
                else {}
            )
            return {
                "enabled": dict(obj.get("enabled") or {}),
                "meta": dict(obj.get("meta") or {}),
                "registries": list(obj.get("registries") or []),
                "last_runs": runs,
                "last_syncs": syncs,
                "privacy_overrides": dict(obj.get("privacy_overrides") or {}),
                "daemon_desired": daemon_desired,
                "_corrupt": False,
            }

    def get_plugin_privacy_override(
        self,
        plugin_id: str,
        *,
        state: dict[str, Any] | None = None,
    ) -> Literal["local_only", "redacted", "shareable"] | None:
        st = state if state is not None else self._load_state()
        if st.get("_corrupt"):
            return None
        val = str((st.get("privacy_overrides") or {}).get(plugin_id) or "").strip().lower()
        if val in ("local_only", "redacted", "shareable"):
            return val  # type: ignore[return-value]
        return None

    def set_plugin_privacy_override(
        self,
        plugin_id: str,
        tier: Literal["local_only", "redacted", "shareable"] | None,
    ) -> dict[str, Any]:
        pdir = self._plugin_dir(plugin_id)
        self._load_manifest(pdir)
        if tier is not None and tier not in ("local_only", "redacted", "shareable"):
            raise ValueError(f"Invalid privacy tier: {tier!r}")
        with self._state_lock:
            state = self._load_state()
            overrides = dict(state.get("privacy_overrides") or {})
            if tier is None:
                overrides.pop(plugin_id, None)
            else:
                overrides[plugin_id] = tier
            if overrides != state["privacy_overrides"]:
                self._invalidate_capture(state, plugin_id)
            state["privacy_overrides"] = overrides
            self._save_state(state)
        return self.get_plugin(plugin_id)

    def get_effective_privacy(
        self,
        manifest: ConnectorManifest,
        *,
        state: dict[str, Any] | None = None,
    ) -> Literal["local_only", "redacted", "shareable"]:
        override = self.get_plugin_privacy_override(manifest.id, state=state)
        if override is not None:
            return override
        return manifest.default_privacy

    @staticmethod
    def _capture_paused(manifest: ConnectorManifest, state: dict[str, Any]) -> bool:
        previous = (state.get("privacy_overrides") or {}).get(manifest.id)
        return manifest.default_device_bound and previous not in (None, "shareable")

    def _is_enabled(
        self, plugin_id: str, state: dict[str, Any] | None = None, *, manifest: ConnectorManifest | None = None
    ) -> bool:
        st = state if state is not None else self._load_state()
        if st.get("_corrupt"):
            return False
        if manifest is not None and self._capture_paused(manifest, st):
            return False
        return bool(st["enabled"].get(plugin_id, False))

    def _save_state(self, state: dict[str, Any]) -> None:
        with self._state_lock:
            self._ensure_dirs()
            clean = {k: v for k, v in state.items() if not k.startswith("_")}
            atomic_write_json(self.state_path, clean, mode=0o600)

    def _set_daemon_desired(self, plugin_id: str, desired: bool | None) -> None:
        with self._state_lock:
            state = self._load_state()
            if state.get("_corrupt"):
                return
            desired_map = dict(state.get("daemon_desired") or {})
            if desired is None:
                desired_map.pop(plugin_id, None)
            else:
                desired_map[plugin_id] = bool(desired)
            state["daemon_desired"] = desired_map
            self._save_state(state)

    def _reset_daemon_backoff(self, plugin_id: str) -> None:
        with self._daemon_supervision_lock:
            self._daemon_supervision.pop(plugin_id, None)

    @staticmethod
    def _is_daemon_desired(manifest: ConnectorManifest, state: dict[str, Any]) -> bool:
        if manifest.daemon is None:
            return False
        desired_map = state.get("daemon_desired") or {}
        if manifest.id in desired_map and isinstance(desired_map[manifest.id], bool):
            return desired_map[manifest.id]
        return bool(manifest.daemon.auto_start)

    @staticmethod
    def _nonneg_int(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        try:
            return max(0, int(value))
        except (TypeError, ValueError, OverflowError):
            return 0

    @staticmethod
    def _is_graceful_sigterm_record(record: dict[str, Any]) -> bool:
        """Return True iff `record` represents a clean SIGTERM interruption (never a timeout)."""
        if bool(record.get("timed_out")):
            return False
        rec_status = str(record.get("status") or "").strip().lower()
        if rec_status == "timeout":
            return False
        rec_rc = record.get("returncode")
        if (
            isinstance(rec_rc, int)
            and not isinstance(rec_rc, bool)
            and rec_rc in _GRACEFUL_SIGTERM_RETURN_CODES
        ):
            return True
        return rec_status == "interrupted"

    @staticmethod
    def _invalidate_capture(state: dict, plugin_id: str) -> None:
        sync = state["last_syncs"].get(plugin_id)
        if isinstance(sync, dict) and "capture_revision" in sync:
            state["last_syncs"][plugin_id] = {
                **plugin_receipts.without_capture(sync), "capture_revision": "",
            }

    def _capture_context(
        self, manifest: ConnectorManifest, state: dict[str, Any]
    ) -> tuple[str, int, str]:
        """Bind an observation to this installation, public policy and config revision.

        File metadata detects scope edits without reading or hashing credentials.
        Never migrate configs, make backups or probe a live source on this path.
        """
        pid, source = manifest.id, manifest.source_namespace
        if is_capture_privacy_paused(self.root, read_only=True):
            return "paused", 0, ""
        if state.get("_corrupt") or self.plugins_dir.is_symlink() or self._plugin_dir(pid).is_symlink():
            return "unknown", 0, ""
        if self._capture_paused(manifest, state):
            return "paused", 0, ""
        if state["enabled"].get(pid) is not True:
            return "disabled", 0, ""
        override = state.get("privacy_overrides", {}).get(pid)
        if override not in (None, "local_only", "redacted", "shareable"):
            return "unknown", 0, ""
        module = {}
        if source in BUILTIN_OFFICIAL_NAMESPACES:
            config, corrupt = load_builtin_modules_config(self.root, read_only=True)
            if corrupt:
                return "unknown", 0, ""
            module = config["modules"].get(source, {})
            if not is_builtin_module_enabled(self.root, source, read_only=True):
                return "disabled", 0, ""
            if manifest.default_device_bound and module.get("privacy_tier") not in (None, "shareable"):
                return "paused", 0, ""
        installed = state.get("meta", {}).get(pid, {}).get("installed_at_ms", 0)
        if not plugin_receipts.count(installed):
            return "unknown", 0, ""
        if not installed:
            # Some pre-versioned installations have no installation time.
            # Expose their legacy status but never assign them a new receipt.
            return "", 0, ""

        def revision(path: Path) -> tuple[int, ...] | None:
            try:
                st = path.lstat()
            except FileNotFoundError:
                return None
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("Invalid file type")
            return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size

        parts = [
            pid, source, manifest.version, installed, override, module,
            revision(self._plugin_dir(pid) / "manifest.json"),
            revision(self.resolve_config_path(manifest)),
            revision(self.root / "privacy_pause.json"),
        ]
        return "", installed, hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()

    def read_capture_receipt(
        self, plugin_id: str, *, source: str, now: int | None = None
    ) -> dict[str, Any]:
        """Read only the owner's latest applicable delivery observation."""
        try:
            pdir = self._plugin_dir(plugin_id)
            if self.plugins_dir.is_symlink() or pdir.is_symlink():
                return {"status": "unknown"}
            manifest = self._load_manifest(pdir)
            if manifest.id != plugin_id or source != manifest.source_namespace:
                return {"status": "unknown"}
            state, corrupt = read_json_dict_safe(self.state_path, backup_invalid=False)
            if corrupt or not state:
                return {"status": "unknown"}
            blocked, installed, stamp = self._capture_context(manifest, state)
            if blocked:
                return {"status": blocked}
            run = state.get("last_syncs", {}).get(plugin_id)
            if run is None:
                old = state.get("last_runs", {}).get(plugin_id)
                if not isinstance(old, dict) or old.get("action") not in DELIVERY_ACTION_IDS:
                    return {"status": "no_run"}
                run = plugin_receipts.without_capture(old)
            if not isinstance(run, dict) or run.get("action") not in DELIVERY_ACTION_IDS:
                return {"status": "unknown"}
            if not stamp and "capture_receipt" in run:
                return {"status": "stale"}
            if not any(a.id == run["action"] for a in manifest.actions):
                return {"status": "stale"}
            return plugin_receipts.project(
                run, revision=stamp, installed=installed, now=now_ms() if now is None else now,
            )
        except (OSError, AttributeError, KeyError, ValueError, TypeError, RecursionError):
            return {"status": "unknown"}

    def _record_last_run(
        self, plugin_id: str, record: dict[str, Any], *,
        capture: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_record = dict(record)
        is_interrupted = self._is_graceful_sigterm_record(clean_record)
        rec_rc = clean_record.get("returncode")
        with self._state_lock:
            state = self._load_state()
            if state.get("_corrupt"):
                return clean_record
            if clean_record.get("action") in DELIVERY_ACTION_IDS:
                previous = state["last_syncs"].get(plugin_id)
                previous = previous if isinstance(previous, dict) else {}
                rec_ok = bool(clean_record.get("ok"))
                rec_status = str(
                    clean_record.get("status") or ("ok" if rec_ok else "error")
                ).strip().lower()
                if "consecutive_failures" in previous:
                    prev_failures = self._nonneg_int(previous.get("consecutive_failures"))
                elif previous and not bool(previous.get("ok", True)):
                    prev_failures = 1
                else:
                    prev_failures = 0
                if "consecutive_degraded" in previous:
                    prev_degraded = self._nonneg_int(previous.get("consecutive_degraded"))
                elif (
                    previous
                    and not bool(previous.get("ok", True))
                    and str(previous.get("status") or "").strip().lower() == "degraded"
                ):
                    prev_degraded = 1
                else:
                    prev_degraded = 0
                if is_interrupted:
                    interrupted_at_ms = clean_record.get("at_ms") or now_ms()
                    if previous:
                        preserved = {
                            **previous,
                            "consecutive_failures": prev_failures,
                            "consecutive_degraded": prev_degraded,
                            "last_interrupted_at_ms": interrupted_at_ms,
                            "last_interrupted_action": clean_record.get("action"),
                        }
                        if isinstance(rec_rc, int) and not isinstance(rec_rc, bool):
                            preserved["last_interrupted_returncode"] = rec_rc
                        preserved = plugin_receipts.without_capture(preserved)
                        state.setdefault("last_runs", {})[plugin_id] = preserved
                        state["last_syncs"][plugin_id] = preserved
                        self._save_state(state)
                        return preserved
                    # First-ever sync interrupted during graceful shutdown: do not poison health state.
                    return {
                        **clean_record,
                        "ok": False,
                        "status": "interrupted",
                        "interrupted": True,
                        "last_interrupted_at_ms": interrupted_at_ms,
                        "consecutive_failures": 0,
                        "consecutive_degraded": 0,
                    }
                if rec_ok:
                    consecutive_failures = 0
                    consecutive_degraded = 0
                else:
                    consecutive_failures = prev_failures + 1
                    consecutive_degraded = (prev_degraded + 1) if rec_status == "degraded" else 0
                last_success = (
                    previous.get("at_ms") if previous.get("ok") else previous.get("last_success_at_ms")
                )
                # A recovery clears the run. Do not guess earlier failures from a counter
                # when upgrading a state file that had no first-failure timestamp.
                first_failure = None
                if not rec_ok:
                    if prev_failures:
                        first_failure = _coerce_ts_ms(previous.get("first_failure_at_ms"))
                    first_failure = first_failure or clean_record.get("at_ms")
                enriched = {
                    **clean_record,
                    "first_failure_at_ms": first_failure,
                    "last_success_at_ms": clean_record.get("at_ms") if rec_ok else last_success,
                    "consecutive_failures": consecutive_failures,
                    "consecutive_degraded": consecutive_degraded,
                }
                state.setdefault("last_runs", {})[plugin_id] = enriched
                sync = enriched
                if capture:
                    # A concurrent reinstall or change of scope invalidates
                    # even a perfectly balanced acknowledgement.
                    stamp = ""
                    with contextlib.suppress(OSError, AttributeError, KeyError, ValueError, TypeError):
                        manifest = self._load_manifest(self._plugin_dir(plugin_id))
                        _, installed, stamp = self._capture_context(manifest, state)
                    if stamp and stamp == capture["capture_revision"]:
                        sync = plugin_receipts.with_gap(
                            {**enriched, **capture}, previous,
                            revision=stamp, installed=installed,
                        )
                    else:
                        sync = {**enriched, "capture_revision": ""}
                state["last_syncs"][plugin_id] = sync
                self._save_state(state)
                return enriched
            if is_interrupted:
                interrupted_at_ms = clean_record.get("at_ms") or now_ms()
                prev_run = (state.get("last_runs") or {}).get(plugin_id)
                if isinstance(prev_run, dict):
                    preserved_run = {
                        **prev_run,
                        "last_interrupted_at_ms": interrupted_at_ms,
                        "last_interrupted_action": clean_record.get("action"),
                    }
                    if isinstance(rec_rc, int) and not isinstance(rec_rc, bool):
                        preserved_run["last_interrupted_returncode"] = rec_rc
                    state.setdefault("last_runs", {})[plugin_id] = preserved_run
                    self._save_state(state)
                    return preserved_run
                return {
                    **clean_record,
                    "ok": False,
                    "status": "interrupted",
                    "interrupted": True,
                    "last_interrupted_at_ms": interrupted_at_ms,
                }
            state.setdefault("last_runs", {})[plugin_id] = clean_record
            self._save_state(state)
            return clean_record

    def _assert_safe_plugin_log_paths(self, plugin_id: str) -> tuple[Path, Path]:
        if self.logs_dir.is_symlink():
            raise OSError(f"Refusing symlink logs directory: {self.logs_dir}")
        log_path = self._log_file(plugin_id)
        backup_path = log_path.with_name(f"{log_path.name}.1")
        if log_path.is_symlink():
            raise OSError(f"Refusing symlink plugin log file: {log_path.name}")
        try:
            bst = backup_path.lstat()
            if stat.S_ISLNK(bst.st_mode) or not stat.S_ISREG(bst.st_mode):
                raise OSError(f"Refusing unsafe plugin backup log file: {backup_path.name}")
        except FileNotFoundError:
            pass
        return log_path, backup_path

    @staticmethod
    def _copy_fd_tail_to_backup(
        src_fd: int,
        total_size: int,
        max_bytes: int,
        backup_path: Path,
    ) -> None:
        """Copy up to the newest `max_bytes` from `src_fd` into `backup_path` atomically (mode 0o600)."""
        copy_len = min(max(0, int(total_size)), max(1, int(max_bytes)))
        start_offset = max(0, int(total_size) - copy_len)
        os.lseek(src_fd, start_offset, os.SEEK_SET)
        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix=f".{backup_path.name}.",
            suffix=".tmp",
            dir=str(backup_path.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            try:
                remaining = copy_len
                while remaining > 0:
                    chunk = os.read(src_fd, min(65536, remaining))
                    if not chunk:
                        break
                    view = memoryview(chunk)
                    written = 0
                    while written < len(chunk):
                        written += os.write(tmp_fd, view[written:])
                    remaining -= len(chunk)
                with contextlib.suppress(OSError):
                    os.fchmod(tmp_fd, 0o600)
                os.fsync(tmp_fd)
            finally:
                os.close(tmp_fd)
            try:
                bst = backup_path.lstat()
                if stat.S_ISLNK(bst.st_mode) or not stat.S_ISREG(bst.st_mode):
                    raise OSError(f"Refusing unsafe plugin backup log file: {backup_path.name}")
            except FileNotFoundError:
                pass
            os.replace(tmp_path, backup_path)
            with contextlib.suppress(OSError):
                os.chmod(backup_path, 0o600)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def _rotate_plugin_log_locked(
        self,
        plugin_id: str,
        *,
        max_bytes: int | None = None,
        copy_truncate: bool | None = None,
    ) -> bool:
        limit = max(1, int(PLUGIN_LOG_MAX_BYTES if max_bytes is None else max_bytes))
        log_path, backup_path = self._assert_safe_plugin_log_paths(plugin_id)
        try:
            st = log_path.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Refusing non-regular plugin log file: {log_path.name}")
        if st.st_size < limit:
            return False

        if copy_truncate is None:
            _, daemon_alive = self.read_daemon_pid_fast(plugin_id)
            use_copy_truncate = daemon_alive
        else:
            use_copy_truncate = bool(copy_truncate)

        if use_copy_truncate:
            flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(log_path), flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise OSError(f"Refusing non-regular plugin log file: {log_path.name}")
                if fst.st_size < limit:
                    return False
                self._copy_fd_tail_to_backup(fd, fst.st_size, limit, backup_path)
                os.ftruncate(fd, 0)
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
                return True
            finally:
                os.close(fd)

        # No daemon holds an open FD: cap giant legacy files to `limit` or rename atomically.
        if st.st_size > limit * 2:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(log_path), flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    raise OSError(f"Refusing non-regular plugin log file: {log_path.name}")
                self._copy_fd_tail_to_backup(fd, fst.st_size, limit, backup_path)
            finally:
                os.close(fd)
            if log_path.is_symlink():
                raise OSError(f"Refusing symlink plugin log file: {log_path.name}")
            log_path.unlink(missing_ok=True)
            return True

        os.replace(log_path, backup_path)
        with contextlib.suppress(OSError):
            os.chmod(backup_path, 0o600)
        return True

    def rotate_plugin_log_if_needed(
        self,
        plugin_id: str,
        *,
        max_bytes: int | None = None,
        copy_truncate: bool | None = None,
    ) -> bool:
        """Rotate `plugin_<id>.log` to `.1` (0o600, symlink-refusing) when size >= `max_bytes`."""
        with self._log_lock(plugin_id):
            return self._rotate_plugin_log_locked(
                plugin_id,
                max_bytes=max_bytes,
                copy_truncate=copy_truncate,
            )

    def _open_plugin_log_append_locked(
        self,
        plugin_id: str,
        *,
        max_bytes: int | None = None,
        copy_truncate: bool | None = None,
    ) -> Any:
        if self.logs_dir.is_symlink():
            raise OSError(f"Refusing symlink logs directory: {self.logs_dir}")
        self.logs_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._rotate_plugin_log_locked(
            plugin_id,
            max_bytes=max_bytes,
            copy_truncate=copy_truncate,
        )
        log_path, _ = self._assert_safe_plugin_log_paths(plugin_id)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(log_path), flags, 0o600)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise OSError(f"Refusing non-regular plugin log file: {log_path.name}")
            with contextlib.suppress(OSError):
                os.fchmod(fd, 0o600)
            return os.fdopen(fd, "a", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise

    def _append_plugin_log(self, plugin_id: str, message: str) -> None:
        with contextlib.suppress(OSError, ValueError), self._log_lock(plugin_id):
            ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            clean = message.replace("\r", " ").strip()
            if len(clean) > 1200:
                clean = clean[:1200] + "..."
            with self._open_plugin_log_append_locked(plugin_id, copy_truncate=None) as fh:
                fh.write(f"[{ts}] {clean}\n")

    def resolve_state_dir(self, plugin_id: str, *, create: bool = True) -> Path:
        if not PLUGIN_ID_RE.match(plugin_id):
            raise ValueError(f"Invalid plugin id: {plugin_id}")
        sdir = self.plugin_state_root / plugin_id
        if create:
            sdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return sdir

    def _plugin_dir(self, plugin_id: str) -> Path:
        if not PLUGIN_ID_RE.match(plugin_id):
            raise ValueError(f"Invalid plugin id: {plugin_id}")
        return self.plugins_dir / plugin_id

    def _load_manifest(self, plugin_dir: Path) -> ConnectorManifest:
        mpath = plugin_dir / "manifest.json"
        try:
            raw = _read_local_file_bounded(
                mpath,
                max_bytes=MAX_MANIFEST_BYTES,
                label="manifest.json",
            )
        except FileNotFoundError as exc:
            raise FileNotFoundError(f"manifest.json not found in {plugin_dir}") from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                real_root = os.path.realpath(plugin_dir)
                real_target = os.path.realpath(mpath)
                try:
                    escaped = os.path.commonpath([real_root, real_target]) != real_root
                except ValueError:
                    escaped = True
                if escaped:
                    raise ValueError("Symlink escapes plugin directory: manifest.json") from exc
                raise ValueError("Symlinks are not allowed in plugin directory: manifest.json") from exc
            raise
        data = json.loads(raw.decode("utf-8"))
        return ConnectorManifest.model_validate(data)

    def resolve_config_path(self, manifest: ConnectorManifest) -> Path:
        if manifest.config_file:
            raw = manifest.config_file.strip()
            raw_parts = raw.split("/")
            p = Path(raw)
            if (
                "\x00" in raw
                or "\\" in raw
                or p.is_absolute()
                or any(part in {"", ".", ".."} for part in raw_parts)
                or any(part in {"", ".", ".."} for part in p.parts)
            ):
                raise ValueError(
                    f"Unsafe config_file '{manifest.config_file}': must stay strictly inside 'plugin_configs/'"
                )
            norm = p.as_posix()
            if _is_legacy_safe_config_file(
                raw_parts,
                norm,
                schema_version=manifest.schema_version,
                version=manifest.version,
                icon=manifest.icon,
                ui_views=manifest.ui_views,
            ):
                cur = self.root
                for part in p.parts:
                    cur = cur / part
                    if cur.is_symlink():
                        raise ValueError(f"Unsafe symlink in legacy plugin config path: {cur.name}")
                resolved_root = self.root.resolve()
                resolved_target = (self.root / p).resolve()
                if resolved_target != (resolved_root / p):
                    raise ValueError(f"Legacy plugin config path escapes data root: {manifest.config_file}")
                return self.root / p
            if len(raw_parts) < 2 or raw_parts[0] != "plugin_configs":
                raise ValueError(
                    f"Unsafe config_file '{manifest.config_file}': must stay strictly inside 'plugin_configs/'"
                )
            base_dir = self.root / "plugin_configs"
            if base_dir.is_symlink():
                raise ValueError("Unsafe symlink detected for 'plugin_configs' directory")
            resolved_base = base_dir.resolve()
            target = self.root / p
        else:
            base_dir = self.root / "plugin_configs"
            if base_dir.is_symlink():
                raise ValueError("Unsafe symlink detected for 'plugin_configs' directory")
            resolved_base = base_dir.resolve()
            target = base_dir / f"{manifest.id}.json"

        rel_to_base = target.relative_to(base_dir)
        cur = base_dir
        for part in rel_to_base.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Unsafe symlink in plugin config path: {cur.name}")

        resolved_target = target.resolve()
        try:
            resolved_target.relative_to(resolved_base)
        except ValueError as exc:
            raise ValueError(
                f"Plugin config path escapes 'plugin_configs/': {manifest.config_file}"
            ) from exc
        if resolved_target == resolved_base:
            raise ValueError("Plugin config path must name a file inside 'plugin_configs/'")
        return target

    def _migrate_legacy_config_if_needed(self, manifest: ConnectorManifest, pdir: Path | None = None) -> Path:
        cfg_path = self.resolve_config_path(manifest)
        if manifest.config_file or cfg_path.is_file():
            return cfg_path
        legacy_dir = pdir if pdir is not None else self._plugin_dir(manifest.id)
        legacy_path = legacy_dir / "config.json"
        if legacy_path.is_file():
            raw, is_corrupt = read_json_dict_safe(legacy_path, backup_invalid=False)
            if is_corrupt:
                raise ValueError("Cannot migrate an unreadable connector configuration")
            if not is_corrupt and isinstance(raw, dict):
                cfg_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                atomic_write_json(cfg_path, raw, mode=0o600)
        return cfg_path

    def get_config(self, plugin_id: str) -> dict[str, Any]:
        pdir = self._plugin_dir(plugin_id)
        manifest = self._load_manifest(pdir)
        cfg_path = self._migrate_legacy_config_if_needed(manifest, pdir)
        defaults = {f.key: f.default for f in manifest.settings_schema if f.default is not None}
        if not cfg_path.is_file():
            return defaults
        raw, _ = read_json_dict_safe(cfg_path, backup_invalid=False)
        if isinstance(raw, dict):
            return {**defaults, **raw}
        return defaults

    def _pending_chat_migration(self, manifest: ConnectorManifest) -> bool:
        # Never copy the shared file into an arbitrary connector based on a claimed
        # icon, ID or namespace. The helper validates and migrates it on first use.
        if not (
            manifest.schema_version == 2 and manifest.icon == "chat"
            and "im_threads" in manifest.ui_views
            and ("live_daemon" in manifest.capabilities or "social_feed" in manifest.ui_views)
            and manifest.config_file == f"plugin_configs/{manifest.id}.json"
        ):
            return False
        canonical = self.resolve_config_path(manifest)
        try:
            return not stat.S_ISREG(canonical.lstat().st_mode)
        except FileNotFoundError:
            pass
        except OSError:
            return True
        for legacy in _LEGACY_SAFE_CONFIG_FILES:
            candidate = self.root
            try:
                for part in Path(legacy).parts:
                    candidate /= part
                    if stat.S_ISLNK(candidate.lstat().st_mode):
                        return True
                return True
            except FileNotFoundError:
                continue
            except OSError:
                return True
        return False

    def public_config(self, plugin_id: str) -> dict[str, Any]:
        manifest = self._load_manifest(self._plugin_dir(plugin_id))
        if self._pending_chat_migration(manifest):
            raise PendingChatMigration
        return _public_config(manifest.model_dump(), self.get_config(plugin_id))

    def save_config(
        self, plugin_id: str, updates: dict[str, Any], *, clear_secrets: list[str] | None = None
    ) -> dict[str, Any]:
        # Read/merge/write under the same per-plugin lock as activation and replacement.
        with self._daemon_lock(plugin_id):
            return self._save_config_locked(plugin_id, updates, clear_secrets or [])

    def _save_config_locked(
        self, plugin_id: str, updates: dict[str, Any], clear_secrets: list[str]
    ) -> dict[str, Any]:
        pdir = self._plugin_dir(plugin_id)
        manifest = self._load_manifest(pdir)
        if self._pending_chat_migration(manifest):
            raise PendingChatMigration
        private = _sensitive_keys(manifest.model_dump())
        clear = set(clear_secrets)
        if clear - private:
            raise ValueError("Only credential settings can be cleared")
        changes = {}
        for key, value in updates.items():
            if key in private or _sensitive_setting({"key": key}):
                if value is None or (isinstance(value, str) and not value.strip()):
                    continue
                if not isinstance(value, str) or key in clear:
                    raise ValueError("Invalid credential change")
            changes[key] = value
        cfg_path = self._migrate_legacy_config_if_needed(manifest, pdir)
        cfg_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        existing, corrupt = read_json_dict_safe(cfg_path, backup_invalid=False)
        if corrupt:
            raise ValueError("Cannot replace an unreadable connector configuration")
        merged = {**(existing or {}), **changes}
        for key in clear:
            # An explicit empty override prevents a credential default from reappearing.
            merged[key] = ""
        if any(
            action.command == ["python3", "{plugin_dir}/scripts/bundled_sync.py"]
            for action in manifest.actions
        ):
            # Generic settings edits must obey the same scope as first-time setup.
            from .bundled_scope import PREFIX, normalize_scope

            merged = normalize_scope(manifest.id.removeprefix(PREFIX), merged, self.root)
        atomic_write_json(cfg_path, merged, mode=0o600)
        return _public_config(manifest.model_dump(), merged)

    def _pid_file(self, plugin_id: str) -> Path:
        return self._plugin_dir(plugin_id) / ".daemon.pid"

    def _read_pid_record_full(self, plugin_id: str) -> tuple[int | None, list[str] | None, int | None]:
        pid_path = self._pid_file(plugin_id)
        try:
            raw_bytes = _read_local_file_bounded(pid_path, max_bytes=65_536, label=".daemon.pid")
            raw = raw_bytes.decode("utf-8").strip()
            if not raw:
                return None, None, None
            if raw.startswith("{"):
                rec = json.loads(raw)
                pid = int(rec.get("pid") or 0)
                cmd = rec.get("cmd")
                started_at_ms = _coerce_ts_ms(rec.get("started_at_ms"))
                return (
                    (pid if pid > 0 else None),
                    (list(cmd) if isinstance(cmd, list) else None),
                    (started_at_ms if started_at_ms > 0 else None),
                )
            pid = int(raw)
            return (pid if pid > 0 else None), None, None
        except (OSError, ValueError, TypeError):
            return None, None, None

    def _read_pid_record(self, plugin_id: str) -> tuple[int | None, list[str] | None]:
        pid, cmd, _ = self._read_pid_record_full(plugin_id)
        return pid, cmd

    def _read_daemon_health_doc(self, plugin_id: str) -> dict[str, Any] | None:
        """Side-effect-free, symlink-safe read of `plugin_state/<plugin_id>/daemon_health.json`."""
        if not PLUGIN_ID_RE.match(plugin_id):
            return None
        state_root = self.plugin_state_root
        pdir = state_root / plugin_id
        hpath = pdir / "daemon_health.json"
        if state_root.is_symlink() or pdir.is_symlink() or hpath.is_symlink():
            return None
        try:
            raw_bytes = _read_local_file_bounded(hpath, max_bytes=65_536, label="daemon_health.json")
            parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except (OSError, ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _log_file(self, plugin_id: str) -> Path:
        if not PLUGIN_ID_RE.match(plugin_id):
            raise ValueError(f"Invalid plugin id: {plugin_id}")
        return self.logs_dir / f"plugin_{plugin_id}.log"

    def read_daemon_pid_fast(self, plugin_id: str) -> tuple[int | None, bool]:
        """Side-effect-free, zero-fork liveness probe for monitoring endpoints (never unlinks PID files)."""
        pid, _ = self._read_pid_record(plugin_id)
        if pid is None:
            return None, False
        alive = _pid_is_alive(pid)
        return (pid if alive else None), alive

    def daemon_status(self, plugin_id: str, *, cleanup_stale: bool = True) -> dict[str, Any]:
        pdir = self._plugin_dir(plugin_id)
        if not pdir.is_dir():
            return {"configured": False, "running": False, "pid": None}
        manifest = self._load_manifest(pdir)
        if manifest.daemon is None:
            return {"configured": False, "running": False, "pid": None}
        pid_path = self._pid_file(plugin_id)
        pid, recorded_cmd, started_at_ms = self._read_pid_record_full(plugin_id)
        running = False
        if pid is not None:
            expected_cmd = recorded_cmd or [*manifest.daemon.command, *manifest.daemon.args]
            verdict = _verify_pid_matches_plugin(
                pid,
                plugin_id=plugin_id,
                plugin_dir=pdir,
                expected_cmd=expected_cmd,
            )
            if verdict is True or verdict is None:
                # True = verified alive; None = process alive but `ps` timed out -> never delete live PID file
                running = True
            else:
                if cleanup_stale:
                    cur_pid, _ = self._read_pid_record(plugin_id)
                    if cur_pid == pid:
                        pid_path.unlink(missing_ok=True)
                pid = None
                started_at_ms = None
        return {
            "configured": True,
            "running": running,
            "pid": pid,
            "started_at_ms": started_at_ms if running else None,
            "log_path": str(self._log_file(plugin_id)),
            "permissions_hint": manifest.daemon.permissions_hint,
        }

    def _resolve_command_tokens(
        self,
        plugin_dir: Path,
        manifest: ConnectorManifest,
        tokens: list[str],
        *,
        workbench_url: str,
        state_dir: Path | None = None,
    ) -> list[str]:
        cfg_path = self.resolve_config_path(manifest)
        resolved_state = state_dir if state_dir is not None else self.resolve_state_dir(manifest.id, create=True)
        subs = {
            "{plugin_dir}": str(plugin_dir),
            "{data_dir}": str(self.root),
            "{workbench_url}": workbench_url.rstrip("/"),
            "{config_path}": str(cfg_path),
            "{state_dir}": str(resolved_state),
            "{source_namespace}": manifest.source_namespace,
        }
        resolved: list[str] = []
        for idx, tok in enumerate(tokens):
            val = tok
            for k, v in subs.items():
                val = val.replace(k, v)
            if idx == 0:
                # Bundled scripts are stdlib-only and must also run without
                # system Python or the Xcode command line tools on a new Mac.
                if val == "python3" and tokens[1:2] in (
                    ["{plugin_dir}/scripts/bundled_sync.py"], ["scripts/bundled_sync.py"],
                ):
                    val = sys.executable
                rel_cand = plugin_dir / val
                if not Path(val).is_absolute() and rel_cand.exists():
                    val = str(rel_cand)
            resolved.append(val)
        return resolved

    def start_daemon(
        self,
        plugin_id: str,
        *,
        workbench_url: str = "http://127.0.0.1:8765",
        record_desired: bool = True,
    ) -> dict[str, Any]:
        with self._daemon_lock(plugin_id):
            self._ensure_dirs()
            pdir = self._plugin_dir(plugin_id)
            manifest = self._load_manifest(pdir)
            if not self._is_enabled(plugin_id, manifest=manifest):
                raise PermissionError(f"Plugin '{plugin_id}' is disabled; enable it before starting its daemon")
            if manifest.daemon is None:
                raise ValueError(f"Plugin '{plugin_id}' does not declare a background daemon")
            st = self.daemon_status(plugin_id)
            if st["running"]:
                with contextlib.suppress(OSError):
                    self.rotate_plugin_log_if_needed(plugin_id, copy_truncate=True)
                if record_desired:
                    self._set_daemon_desired(plugin_id, True)
                    self._reset_daemon_backoff(plugin_id)
                return {"ok": True, "already_running": True, **st}

            cfg_path = self._migrate_legacy_config_if_needed(manifest, pdir)
            state_dir = self.resolve_state_dir(manifest.id, create=True)
            cmd = self._resolve_command_tokens(
                pdir,
                manifest,
                [*manifest.daemon.command, *manifest.daemon.args],
                workbench_url=workbench_url,
                state_dir=state_dir,
            )
            exe = Path(cmd[0])
            if exe.is_file() and not exe.is_symlink() and not os.access(exe, os.X_OK):
                open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with contextlib.suppress(OSError):
                    exe_fd = os.open(str(exe), open_flags)
                    try:
                        exe_st = os.fstat(exe_fd)
                        if stat.S_ISREG(exe_st.st_mode):
                            os.fchmod(
                                exe_fd,
                                (stat.S_IMODE(exe_st.st_mode) & 0o777) | stat.S_IXUSR | stat.S_IXGRP,
                            )
                    finally:
                        os.close(exe_fd)
            if not (exe.is_file() or shutil.which(cmd[0])):
                raise FileNotFoundError(
                    f"Plugin daemon executable not found: {cmd[0]} (build or install plugin binary first)"
                )

            env = build_sanitized_plugin_env(
                data_dir=self.root,
                workbench_url=workbench_url,
                plugin_dir=pdir,
                config_path=cfg_path,
                state_dir=state_dir,
                plugin_privacy=self.get_effective_privacy(manifest),
                plugin_device_bound=manifest.default_device_bound,
                passthrough_keys=manifest.env_passthrough,
            )
            with self._log_lock(plugin_id), self._open_plugin_log_append_locked(
                plugin_id,
                copy_truncate=False,
            ) as log_fh:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(pdir),
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    env=env,
                    start_new_session=True,
                )
            atomic_write_json(
                self._pid_file(plugin_id),
                {"pid": proc.pid, "cmd": cmd, "started_at_ms": now_ms()},
                mode=0o600,
            )
            if record_desired:
                self._set_daemon_desired(plugin_id, True)
                self._reset_daemon_backoff(plugin_id)
            return {"ok": True, "already_running": False, **self.daemon_status(plugin_id)}

    def stop_daemon(
        self,
        plugin_id: str,
        *,
        grace_s: float = 2.0,
        kill_grace_s: float = 1.0,
        clear_desired: bool = True,
    ) -> dict[str, Any]:
        with self._daemon_lock(plugin_id):
            pdir = self._plugin_dir(plugin_id)
            pid_path = self._pid_file(plugin_id)
            stopped_pid: int | None = None
            still_alive = False
            forced_kill = False
            pid, recorded_cmd = self._read_pid_record(plugin_id)
            if pid is not None:
                expected_cmd = recorded_cmd
                if expected_cmd is None and pdir.is_dir():
                    with contextlib.suppress(Exception):
                        manifest = self._load_manifest(pdir)
                        if manifest.daemon is not None:
                            expected_cmd = [*manifest.daemon.command, *manifest.daemon.args]
                verdict = _verify_pid_matches_plugin(
                    pid,
                    plugin_id=plugin_id,
                    plugin_dir=pdir,
                    expected_cmd=expected_cmd,
                )
                if verdict is True:
                    with contextlib.suppress(OSError):
                        os.kill(pid, signal.SIGTERM)
                    deadline = time.monotonic() + max(0.05, float(grace_s))
                    while time.monotonic() < deadline and _pid_is_alive(pid):
                        time.sleep(0.05)
                    if _pid_is_alive(pid):
                        recheck = _verify_pid_matches_plugin(
                            pid,
                            plugin_id=plugin_id,
                            plugin_dir=pdir,
                            expected_cmd=expected_cmd,
                        )
                        if recheck is True and hasattr(signal, "SIGKILL"):
                            forced_kill = True
                            with contextlib.suppress(OSError):
                                os.kill(pid, signal.SIGKILL)
                            kill_deadline = time.monotonic() + max(0.05, float(kill_grace_s))
                            while time.monotonic() < kill_deadline and _pid_is_alive(pid):
                                time.sleep(0.05)
                    if _pid_is_alive(pid):
                        still_alive = True
                    else:
                        stopped_pid = pid
                elif verdict is None:
                    still_alive = True
            if still_alive:
                return {
                    "ok": False,
                    "error": "Timed out waiting for plugin daemon to exit",
                    "stopped_pid": None,
                    "forced_kill": forced_kill,
                    **self.daemon_status(plugin_id, cleanup_stale=False),
                }
            cur_pid, _ = self._read_pid_record(plugin_id)
            if cur_pid == pid or pid is None:
                pid_path.unlink(missing_ok=True)
            if clear_desired:
                self._set_daemon_desired(plugin_id, False)
                self._reset_daemon_backoff(plugin_id)
            return {
                "ok": True,
                "stopped_pid": stopped_pid,
                "forced_kill": forced_kill,
                **self.daemon_status(plugin_id, cleanup_stale=False),
            }

    def run_action(
        self,
        plugin_id: str,
        action_id: str,
        *,
        workbench_url: str = "http://127.0.0.1:8765",
        timeout_s: float = 30.0,
        trigger: str = "manual",
        skip_if_busy: bool = False,
    ) -> dict[str, Any]:
        pdir = self._plugin_dir(plugin_id)
        manifest = self._load_manifest(pdir)
        if not self._is_enabled(plugin_id, manifest=manifest):
            raise PermissionError(f"Plugin '{plugin_id}' is disabled; enable it before running actions")
        if (
            manifest.source_namespace in BUILTIN_OFFICIAL_NAMESPACES
            and not is_builtin_module_enabled(self.root, manifest.source_namespace)
        ):
            raise PermissionError(
                f"Built-in module '{manifest.source_namespace}' is disabled; enable it before running actions"
            )
        act = next((a for a in manifest.actions if a.id == action_id), None)
        if act is None:
            raise KeyError(f"Unknown action '{action_id}' for plugin '{plugin_id}'")

        lock = self._action_lock(plugin_id)
        if skip_if_busy:
            if not lock.acquire(blocking=False):
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "busy",
                    "action_id": action_id,
                    "status": "busy",
                    "notes": [],
                }
        else:
            lock.acquire()

        try:
            cfg_path = self._migrate_legacy_config_if_needed(manifest, pdir)
            runtime_config, corrupt = read_json_dict_safe(cfg_path, backup_invalid=False)
            private_output = corrupt or bool(_sensitive_keys(manifest.model_dump())) or _sensitive_config(runtime_config)
            state_dir = self.resolve_state_dir(manifest.id, create=True)
            cmd = self._resolve_command_tokens(
                pdir,
                manifest,
                [*act.command, *act.args],
                workbench_url=workbench_url,
                state_dir=state_dir,
            )
            env = build_sanitized_plugin_env(
                data_dir=self.root,
                workbench_url=workbench_url,
                plugin_dir=pdir,
                config_path=cfg_path,
                state_dir=state_dir,
                plugin_privacy=self.get_effective_privacy(manifest),
                plugin_device_bound=manifest.default_device_bound,
                passthrough_keys=manifest.env_passthrough,
            )

            delivery = action_id in DELIVERY_ACTION_IDS
            capture: dict[str, Any] = {}
            if delivery and not corrupt:
                # Legacy connectors can run without receipt support. A missing
                # scope or an unreadable setting must never certify their run.
                with contextlib.suppress(OSError, AttributeError, KeyError, ValueError, TypeError):
                    _, _, stamp = self._capture_context(manifest, self._load_state(read_only=True))
                    if stamp:
                        capture["capture_revision"] = stamp
            watch = (observe_delivery(self.root, manifest.source_namespace, manifest.id, env)
                     if delivery else contextlib.nullcontext())
            run_tag = None
            t0 = time.monotonic()
            try:
                with watch as observed:
                    run_tag = env.get("RAW_MEMORY_CAPTURE_RUN") if delivery else None
                    proc = subprocess.run(
                        cmd,
                        cwd=str(pdir),
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        env=env,
                        check=False,
                    )
            except subprocess.TimeoutExpired as exc:
                dur_ms = int((time.monotonic() - t0) * 1000)
                raw_out = exc.stdout if isinstance(exc.stdout, str) else ((exc.stdout or b"").decode("utf-8", errors="replace"))
                raw_err = exc.stderr if isinstance(exc.stderr, str) else ((exc.stderr or b"").decode("utf-8", errors="replace"))
                if (private_output or "capture_receipt" in raw_out
                        or (run_tag and (run_tag in raw_out or run_tag in raw_err))):
                    raw_out = raw_err = ""
                notes = [f"Action '{action_id}' timed out after {timeout_s:.0f}s"]
                last_run = {
                    "at_ms": now_ms(),
                    "action": action_id,
                    "ok": False,
                    "status": "timeout",
                    "created": 0,
                    "updated": 0,
                    "existing": 0,
                    "notes": notes,
                    "returncode": 124,
                    "duration_ms": dur_ms,
                    "trigger": trigger,
                }
                last_run = self._record_last_run(plugin_id, last_run, capture=capture)
                self._append_plugin_log(
                    plugin_id,
                    f"action={action_id} trigger={trigger} status=timeout rc=124 dur={dur_ms}ms note={notes[0]}",
                )
                return {
                    "ok": False,
                    "action_id": action_id,
                    "returncode": 124,
                    "status": "timeout",
                    "notes": notes,
                    "ingest": {},
                    "created": 0,
                    "updated": 0,
                    "existing": 0,
                    "last_run": _public_run_summary(last_run) if private_output else last_run,
                    "stdout": raw_out[-4000:],
                    "stderr": raw_err[-2000:],
                }
            except (OSError, UnicodeError) as exc:
                if isinstance(exc, UnicodeError) or (run_tag and run_tag in str(exc)):
                    private_output = True
                dur_ms = int((time.monotonic() - t0) * 1000)
                notes = ["启动失败。请检查连接器配置。"] if private_output else [f"Failed to execute action '{action_id}': {exc}"]
                last_run = {
                    "at_ms": now_ms(),
                    "action": action_id,
                    "ok": False,
                    "status": "exec_error",
                    "created": 0,
                    "updated": 0,
                    "existing": 0,
                    "notes": notes,
                    "returncode": 127,
                    "duration_ms": dur_ms,
                    "trigger": trigger,
                }
                last_run = self._record_last_run(plugin_id, last_run, capture=capture)
                self._append_plugin_log(
                    plugin_id,
                    f"action={action_id} trigger={trigger} status=exec_error rc=127 dur={dur_ms}ms err={notes[0]}",
                )
                return {
                    "ok": False,
                    "action_id": action_id,
                    "returncode": 127,
                    "status": "exec_error",
                    "notes": notes,
                    "ingest": {},
                    "created": 0,
                    "updated": 0,
                    "existing": 0,
                    "last_run": _public_run_summary(last_run) if private_output else last_run,
                    "stdout": "",
                    "stderr": "" if private_output else str(exc)[:2000],
                }

            dur_ms = int((time.monotonic() - t0) * 1000)
            stdout_full = proc.stdout or ""
            stderr_full = proc.stderr or ""
            if run_tag and (run_tag in stdout_full or run_tag in stderr_full):
                private_output = True
            parsed = parse_action_stdout_report(stdout_full)
            parsed_status = str((parsed or {}).get("status") or "").strip().lower()
            ingest_raw = (parsed or {}).get("ingest")
            ingest = dict(ingest_raw) if isinstance(ingest_raw, dict) else {}

            is_sigterm_interrupted = (
                proc.returncode in _GRACEFUL_SIGTERM_RETURN_CODES and parsed_status != "timeout"
            )
            if is_sigterm_interrupted:
                status = "interrupted"
                ok = False
            elif proc.returncode != 0:
                status = parsed_status if parsed_status in NON_OK_ACTION_STATUSES else "error"
                ok = False
            else:
                status = parsed_status or "ok"
                ok = status not in NON_OK_ACTION_STATUSES

            notes: list[str] = []
            raw_notes = (parsed or {}).get("notes")
            if isinstance(raw_notes, list):
                for item in raw_notes:
                    txt = str(item or "").strip()
                    if txt and txt not in notes:
                        notes.append(txt[:300])
            elif isinstance(raw_notes, str) and raw_notes.strip():
                notes.append(raw_notes.strip()[:300])
            for extra_key in ("error", "message"):
                extra_val = str((parsed or {}).get(extra_key) or "").strip()
                if extra_val and (not ok or extra_key == "error") and extra_val not in notes:
                    notes.append(extra_val[:300])
            if not ok and not notes and stderr_full.strip():
                notes.append(stderr_full.strip().splitlines()[-1][:300])
            if is_sigterm_interrupted and not notes:
                notes.append("Interrupted by graceful shutdown (SIGTERM)")
            # Validate before credential-bearing plugins lose all raw output.
            # Never forward the JSON envelope, even when it failed validation.
            if "capture_receipt" in (parsed or {}) or "capture_receipt" in stdout_full:
                receipt = plugin_receipts.parse_receipt(
                    stdout_full, plugin_id=plugin_id, source=manifest.source_namespace,
                )
                if receipt is None or proc.returncode != 0 or not capture or observed is None:
                    if capture and proc.returncode == 0 and (ok or status == "degraded"):
                        capture["capture_invalid"] = True
                    private_output = True
                else:
                    verification = observed.result(receipt)
                    capture["delivery_verification"] = verification
                    if verification in ("matched", "unobserved"):
                        capture.update(
                            capture_receipt=receipt, submitted=receipt["submitted"],
                            deleted_skipped=receipt["deleted_skipped"],
                        )
                    else:
                        capture["capture_invalid"] = True
                    stdout_full = stderr_full = ""
                    ingest = {k: v for k, v in ingest.items()
                              if k in (*plugin_receipts.TOTALS, "batches") and plugin_receipts.count(v)}
            if private_output:
                # Generic plugins can accidentally print their config in errors, notes and subprocess output.
                notes = []
                stderr_full = stdout_full = ""
                if status not in NON_OK_ACTION_STATUSES and status not in {"ok", "success", "interrupted"}:
                    status = "ok" if ok else "error"
                ingest = {k: v for k, v in ingest.items()
                          if k in {"created", "existing", "updated", "deleted_skipped"} and plugin_receipts.count(v)}
                parsed = {k: v for k, v in (parsed or {}).items()
                          if k in {"created", "existing", "updated"} and plugin_receipts.count(v)}

            created = self._nonneg_int(ingest.get("created") or (parsed or {}).get("created"))
            updated = self._nonneg_int(ingest.get("updated") or (parsed or {}).get("updated"))
            existing = self._nonneg_int(ingest.get("existing") or (parsed or {}).get("existing"))

            last_run = {
                "at_ms": now_ms(),
                "action": action_id,
                "ok": ok,
                "status": status,
                "created": created,
                "updated": updated,
                "existing": existing,
                "notes": notes[:6],
                "returncode": proc.returncode,
                "duration_ms": dur_ms,
                "trigger": trigger,
            }
            metrics = capture_counters((parsed or {}).get("capture_health"))
            if metrics and action_id in DELIVERY_ACTION_IDS:
                last_run["capture_health"] = metrics
            last_run = self._record_last_run(plugin_id, last_run, capture=capture)

            log_parts = [
                f"action={action_id}",
                f"trigger={trigger}",
                f"ok={ok}",
                f"status={status}",
                f"rc={proc.returncode}",
                f"created={created}",
                f"updated={updated}",
                f"dur={dur_ms}ms",
            ]
            if notes:
                log_parts.append(f"note={notes[0][:240]}")
            if stderr_full.strip():
                err_snip = " | ".join(ln.strip() for ln in stderr_full.strip().splitlines()[-3:])[:320]
                log_parts.append(f"stderr={err_snip}")
            self._append_plugin_log(plugin_id, " ".join(log_parts))

            return {
                "ok": ok,
                "action_id": action_id,
                "returncode": proc.returncode,
                "status": status,
                "interrupted": is_sigterm_interrupted,
                "notes": notes[:6],
                "ingest": ingest,
                "created": created,
                "updated": updated,
                "existing": existing,
                "last_run": _public_run_summary(last_run) if private_output else last_run,
                "stdout": stdout_full[-4000:],
                "stderr": stderr_full[-2000:],
            }
        finally:
            lock.release()

    @staticmethod
    def find_sync_action(manifest: ConnectorManifest) -> PluginActionSpec | None:
        for aid in SYNC_ACTION_IDS:
            for act in manifest.actions:
                if act.id == aid:
                    return act
        return None

    def bootstrap_auto_start_daemons(
        self,
        *,
        workbench_url: str = "http://127.0.0.1:8765",
        respect_privacy_pause: bool = True,
        apply_backoff: bool = False,
        now_monotonic: float | None = None,
    ) -> dict[str, Any]:
        """Start or supervise enabled plugin daemons configured with `auto_start` or user-desired running state."""
        if respect_privacy_pause and is_plugin_privacy_paused(self.root):
            return {
                "skipped": True,
                "reason": "privacy_paused",
                "started": [],
                "already_running": [],
                "backed_off": [],
                "errors": [],
            }
        state = self._load_state()
        if state.get("_corrupt") or not self.plugins_dir.is_dir():
            return {
                "skipped": bool(state.get("_corrupt")),
                "reason": "corrupt_state" if state.get("_corrupt") else "no_plugins",
                "started": [],
                "already_running": [],
                "backed_off": [],
                "errors": [],
            }
        started: list[str] = []
        already_running: list[str] = []
        backed_off: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        cur_plat = _platform_key()
        now_m = time.monotonic() if now_monotonic is None else float(now_monotonic)
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or not (entry / "manifest.json").is_file():
                continue
            try:
                manifest = self._load_manifest(entry)
            except Exception:
                continue
            if cur_plat not in manifest.platforms:
                continue
            dlock = self._daemon_lock(manifest.id)
            if not dlock.acquire(blocking=False):
                continue
            try:
                if respect_privacy_pause and is_plugin_privacy_paused(self.root):
                    break
                fresh_state = self._load_state()
                if fresh_state.get("_corrupt"):
                    break
                if not self._is_enabled(manifest.id, fresh_state, manifest=manifest):
                    continue
                if (
                    manifest.source_namespace in BUILTIN_OFFICIAL_NAMESPACES
                    and not is_builtin_module_enabled(self.root, manifest.source_namespace)
                ):
                    continue
                if not self._is_daemon_desired(manifest, fresh_state):
                    continue
                st = self.daemon_status(manifest.id)
                if st.get("running"):
                    with contextlib.suppress(OSError):
                        self.rotate_plugin_log_if_needed(manifest.id, copy_truncate=True)
                    with self._daemon_supervision_lock:
                        sup = self._daemon_supervision.get(manifest.id)
                        if (
                            sup
                            and sup.get("last_start_mono", 0.0) > 0.0
                            and (now_m - float(sup["last_start_mono"])) >= DAEMON_HEALTHY_RESET_S
                        ):
                            sup["restart_times"] = []
                            sup["backoff_logged_at"] = None
                    already_running.append(manifest.id)
                    continue

                skip_for_backoff = False
                retry_after_s = 0.0
                should_log_backoff = False
                if apply_backoff:
                    with self._daemon_supervision_lock:
                        sup = self._daemon_supervision.setdefault(
                            manifest.id,
                            {"restart_times": [], "last_start_mono": 0.0, "backoff_logged_at": None},
                        )
                        recent = [
                            t for t in sup["restart_times"] if (now_m - float(t)) < DAEMON_RESTART_WINDOW_S
                        ]
                        sup["restart_times"] = recent
                        if recent:
                            idx = min(len(recent), len(DAEMON_RESTART_BACKOFF_SCHEDULE_S) - 1)
                            wait_s = DAEMON_RESTART_BACKOFF_SCHEDULE_S[idx]
                            elapsed = now_m - float(recent[-1])
                            if elapsed < wait_s:
                                skip_for_backoff = True
                                retry_after_s = round(wait_s - elapsed, 1)
                                if sup.get("backoff_logged_at") != recent[-1]:
                                    sup["backoff_logged_at"] = recent[-1]
                                    should_log_backoff = True
                if skip_for_backoff:
                    backed_off.append({"plugin_id": manifest.id, "retry_after_s": retry_after_s})
                    if should_log_backoff:
                        self._append_plugin_log(
                            manifest.id,
                            f"daemon_restart_backoff retry_after_s={retry_after_s}",
                        )
                    continue

                res = self.start_daemon(
                    manifest.id,
                    workbench_url=workbench_url,
                    record_desired=False,
                )
                if res.get("already_running"):
                    already_running.append(manifest.id)
                else:
                    with self._daemon_supervision_lock:
                        sup = self._daemon_supervision.setdefault(
                            manifest.id,
                            {"restart_times": [], "last_start_mono": 0.0, "backoff_logged_at": None},
                        )
                        recent = [
                            t for t in sup["restart_times"] if (now_m - float(t)) < DAEMON_RESTART_WINDOW_S
                        ]
                        recent.append(now_m)
                        sup["restart_times"] = recent
                        sup["last_start_mono"] = now_m
                        sup["backoff_logged_at"] = None
                    started.append(manifest.id)
            except Exception as exc:
                with self._daemon_supervision_lock:
                    sup = self._daemon_supervision.setdefault(
                        manifest.id,
                        {"restart_times": [], "last_start_mono": 0.0, "backoff_logged_at": None},
                    )
                    recent = [
                        t for t in sup["restart_times"] if (now_m - float(t)) < DAEMON_RESTART_WINDOW_S
                    ]
                    recent.append(now_m)
                    sup["restart_times"] = recent
                    sup["backoff_logged_at"] = None
                message = "连接器未能启动，请检查安装和配置。" if _sensitive_keys(manifest.model_dump()) else str(exc)
                errors.append({"plugin_id": manifest.id, "error": message})
                self._append_plugin_log(manifest.id, f"auto_start_failed err={message}")
            finally:
                dlock.release()
        return {
            "skipped": False,
            "started": started,
            "already_running": already_running,
            "backed_off": backed_off,
            "errors": errors,
        }

    def run_scheduled_sync_cycle(
        self,
        *,
        workbench_url: str = "http://127.0.0.1:8765",
        respect_privacy_pause: bool = True,
        default_cooldown_s: float = DEFAULT_PLUGIN_SYNC_COOLDOWN_S,
        action_timeout_s: float = 30.0,
        force: bool = False,
        include_auto_start_daemons: bool = False,
        now_ts_ms: int | None = None,
    ) -> dict[str, Any]:
        """Run one bounded, single-flight scheduled sync pass across enabled action-based plugins."""
        if respect_privacy_pause and is_plugin_privacy_paused(self.root):
            summary: dict[str, Any] = {
                "skipped": True,
                "reason": "privacy_paused",
                "ran": [],
                "skipped_plugins": [],
                "daemons": None,
                "ran_count": 0,
            }
            self._scheduler_last_cycle_ms = now_ts_ms if now_ts_ms is not None else now_ms()
            self._scheduler_last_summary = summary
            return summary

        daemons_res = (
            self.bootstrap_auto_start_daemons(
                workbench_url=workbench_url,
                respect_privacy_pause=respect_privacy_pause,
            )
            if include_auto_start_daemons
            else None
        )

        state = self._load_state()
        if state.get("_corrupt") or not self.plugins_dir.is_dir():
            summary = {
                "skipped": bool(state.get("_corrupt")),
                "reason": "corrupt_state" if state.get("_corrupt") else "no_plugins",
                "ran": [],
                "skipped_plugins": [],
                "daemons": daemons_res,
                "ran_count": 0,
            }
            self._scheduler_last_cycle_ms = now_ts_ms if now_ts_ms is not None else now_ms()
            self._scheduler_last_summary = summary
            return summary

        ran: list[dict[str, Any]] = []
        skipped_plugins: list[dict[str, Any]] = []
        cur_plat = _platform_key()
        cur_ms = now_ts_ms if now_ts_ms is not None else now_ms()

        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or not (entry / "manifest.json").is_file():
                continue
            try:
                manifest = self._load_manifest(entry)
            except Exception:
                continue
            if not self._is_enabled(manifest.id, state, manifest=manifest):
                continue
            if (
                manifest.source_namespace in BUILTIN_OFFICIAL_NAMESPACES
                and not is_builtin_module_enabled(self.root, manifest.source_namespace)
            ):
                skipped_plugins.append({"plugin_id": manifest.id, "reason": "builtin_module_disabled"})
                continue
            if cur_plat not in manifest.platforms:
                skipped_plugins.append({"plugin_id": manifest.id, "reason": "unsupported_platform"})
                continue
            sync_act = self.find_sync_action(manifest)
            if sync_act is None:
                continue

            cfg = self.get_config(manifest.id)
            if cfg.get("enabled_auto_sync") is False:
                skipped_plugins.append({"plugin_id": manifest.id, "reason": "auto_sync_disabled"})
                continue

            cooldown_s = float(default_cooldown_s)
            cfg_interval = cfg.get("sync_interval_seconds")
            if cfg_interval is not None:
                with contextlib.suppress(TypeError, ValueError):
                    parsed_iv = float(cfg_interval)
                    if parsed_iv >= 60.0:
                        cooldown_s = min(86400.0, parsed_iv)
            elif manifest.sync_interval_seconds is not None:
                cooldown_s = float(manifest.sync_interval_seconds)

            last_run = (state.get("last_syncs") or {}).get(manifest.id)
            last_at_ms = last_run.get("at_ms") if isinstance(last_run, dict) else 0
            if type(last_at_ms) is not int or last_at_ms > cur_ms:
                last_at_ms = 0
            if not force and last_at_ms > 0 and (cur_ms - last_at_ms) < int(cooldown_s * 1000):
                skipped_plugins.append({"plugin_id": manifest.id, "reason": "cooldown"})
                continue

            if respect_privacy_pause and is_plugin_privacy_paused(self.root):
                skipped_plugins.append({"plugin_id": manifest.id, "reason": "privacy_paused"})
                break

            res = self.run_action(
                manifest.id,
                sync_act.id,
                workbench_url=workbench_url,
                timeout_s=action_timeout_s,
                trigger="scheduled",
                skip_if_busy=True,
            )
            if res.get("skipped"):
                skipped_plugins.append({"plugin_id": manifest.id, "reason": str(res.get("reason") or "busy")})
            else:
                ran.append(
                    {
                        "plugin_id": manifest.id,
                        "action_id": sync_act.id,
                        "ok": bool(res.get("ok")),
                        "status": str(res.get("status") or ""),
                        "created": int(res.get("created") or 0),
                        "notes": list(res.get("notes") or []),
                    }
                )

        summary = {
            "skipped": False,
            "ran": ran,
            "skipped_plugins": skipped_plugins,
            "daemons": daemons_res,
            "ran_count": len(ran),
        }
        self._scheduler_last_cycle_ms = now_ms()
        self._scheduler_last_summary = summary
        return summary

    def start_background_scheduler(
        self,
        *,
        workbench_url: str = "http://127.0.0.1:8765",
        poll_interval_s: float = 60.0,
        cooldown_s: float = DEFAULT_PLUGIN_SYNC_COOLDOWN_S,
        action_timeout_s: float = 30.0,
        initial_delay_s: float = 5.0,
        respect_privacy_pause: bool = True,
    ) -> dict[str, Any]:
        """Start an idempotent background daemon thread for `auto_start` daemons and scheduled plugin syncs."""
        with self._scheduler_lock:
            if self._scheduler_thread is not None and self._scheduler_thread.is_alive():
                return {"running": True, "already_running": True}
            stop_ev = threading.Event()
            self._scheduler_stop = stop_ev

            def _loop() -> None:
                if initial_delay_s > 0 and stop_ev.wait(initial_delay_s):
                    return
                bootstrapped = False
                while not stop_ev.is_set():
                    try:
                        d_res = self.bootstrap_auto_start_daemons(
                            workbench_url=workbench_url,
                            respect_privacy_pause=respect_privacy_pause,
                            apply_backoff=bootstrapped,
                        )
                        if not d_res.get("skipped"):
                            bootstrapped = True
                        self.run_scheduled_sync_cycle(
                            workbench_url=workbench_url,
                            respect_privacy_pause=respect_privacy_pause,
                            default_cooldown_s=cooldown_s,
                            action_timeout_s=action_timeout_s,
                        )
                    except Exception:
                        pass
                    if stop_ev.wait(max(0.05, float(poll_interval_s))):
                        break

            thread = threading.Thread(
                target=_loop,
                name=f"rm-plugin-sched-{self.root.name}",
                daemon=True,
            )
            self._scheduler_thread = thread
            thread.start()
            return {"running": True, "already_running": False}

    def stop_background_scheduler(self, timeout_s: float = 5.0) -> dict[str, Any]:
        with self._scheduler_lock:
            stop_ev = self._scheduler_stop
            thread = self._scheduler_thread
        if stop_ev is not None:
            stop_ev.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.1, float(timeout_s)))
        alive = bool(thread is not None and thread.is_alive())
        if not alive:
            with self._scheduler_lock:
                if self._scheduler_thread is thread:
                    self._scheduler_thread = None
                    self._scheduler_stop = None
        return {"running": alive, "stopped": not alive}

    def scheduler_status(self) -> dict[str, Any]:
        with self._scheduler_lock:
            running = bool(self._scheduler_thread is not None and self._scheduler_thread.is_alive())
        return {
            "running": running,
            "last_cycle_at_ms": self._scheduler_last_cycle_ms,
            "last_cycle_summary": self._scheduler_last_summary,
        }

    def _source_event_counts(self) -> dict[str, dict[str, int]]:
        db_path = self.root / "hub.sqlite3"
        out: dict[str, dict[str, int]] = {}
        if not db_path.is_file():
            return out
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            conn.execute("PRAGMA query_only = ON")
            for src, total, shareable, local_only in conn.execute(
                """SELECT source,
                          COUNT(*) AS total,
                          SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                          SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only
                   FROM raw_events
                   WHERE deleted = 0
                   GROUP BY source"""
            ).fetchall():
                out[str(src)] = {
                    "total": int(total or 0),
                    "shareable": int(shareable or 0),
                    "local_only": int(local_only or 0),
                }
        finally:
            conn.close()
        return out

    @staticmethod
    def _read_log_tail(path: Path, *, max_lines: int = 25, max_bytes: int = 16384) -> str:
        try:
            if path.is_symlink():
                return ""
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(path), flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    return ""
                fh = os.fdopen(fd, "rb")
            except BaseException:
                os.close(fd)
                raise
            with fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size <= 0:
                    return ""
                offset = max(0, size - max_bytes)
                fh.seek(offset)
                chunk = fh.read(max_bytes)
            text = chunk.decode("utf-8", errors="replace")
            lines = text.splitlines()
            if offset > 0 and len(lines) > 1:
                lines = lines[1:]
            return "\n".join(lines[-max_lines:])
        except OSError:
            return ""

    def _serialize_plugin(
        self,
        pdir: Path,
        manifest: ConnectorManifest,
        state: dict[str, Any],
        counts_map: dict[str, dict[str, int]],
    ) -> dict[str, Any]:
        enabled = self._is_enabled(manifest.id, state, manifest=manifest)
        meta = state["meta"].get(manifest.id) or {}
        installed_at_ms = _coerce_ts_ms(meta.get("installed_at_ms"))
        raw_last_run = (state.get("last_runs") or {}).get(manifest.id)
        dstat = self.daemon_status(manifest.id, cleanup_stale=False)
        has_sync_action = self.find_sync_action(manifest) is not None
        last_run = resolve_effective_last_run(
            raw_last_run if isinstance(raw_last_run, dict) else None,
            installed_at_ms=installed_at_ms,
            sync_interval_seconds=manifest.sync_interval_seconds,
            has_sync_action=has_sync_action,
            daemon_status=dstat,
        )
        raw = manifest.model_dump()
        migration_pending = self._pending_chat_migration(manifest)
        config = {} if migration_pending else self.get_config(manifest.id)
        sensitive = migration_pending or bool(_sensitive_keys(raw)) or _sensitive_config(config)
        lpath = self._log_file(manifest.id)
        log_tail = self._read_log_tail(lpath, max_lines=25) if not sensitive and lpath.is_file() else ""
        privacy_override = self.get_plugin_privacy_override(manifest.id, state=state)
        effective_privacy = privacy_override or manifest.default_privacy
        builtin_promoted = manifest.source_namespace in BUILTIN_OFFICIAL_NAMESPACES
        return {
            **public_plugin_manifest(raw, config),
            "separate_extension": _separate_extension(raw),
            "capture_paused": self._capture_paused(manifest, state),
            "enabled": enabled,
            "tier": "builtin_legacy_plugin" if builtin_promoted else "community",
            "builtin_promoted": builtin_promoted,
            "privacy_override": privacy_override,
            "effective_privacy": effective_privacy,
            "install_dir": str(pdir),
            "config_path": str(self.resolve_config_path(manifest)),
            "state_dir": str(self.resolve_state_dir(manifest.id, create=False)),
            "config_migration_pending": migration_pending,
            "config": {} if migration_pending else _public_config(raw, config),
            "daemon_status": dstat,
            "last_run": (_public_run_summary(last_run) if sensitive
                         else plugin_receipts.without_capture(last_run)),
            "log_tail": log_tail,
            "counts": counts_map.get(manifest.source_namespace, {"total": 0, "shareable": 0, "local_only": 0}),
            "platform_supported": _platform_key() in manifest.platforms,
            "installed_at_ms": installed_at_ms,
            "origin": str(meta.get("origin") or "local"),
            "sha256": str(meta.get("sha256") or ""),
            "sha256_verified": bool(meta.get("sha256_verified", False)),
            "replaced_plugins": list(meta.get("replaced_plugins") or []),
        }

    def list_plugins_detailed(
        self,
        *,
        counts_map: dict[str, dict[str, int]] | None = None,
    ) -> dict[str, Any]:
        """List installed valid plugins alongside any directories with corrupt/invalid manifests."""
        if not self.plugins_dir.is_dir():
            return {"plugins": [], "broken_plugins": []}
        state = self._load_state()
        eff_counts = counts_map if counts_map is not None else self._source_event_counts()
        plugins: list[dict[str, Any]] = []
        broken: list[dict[str, Any]] = []
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                manifest = self._load_manifest(entry)
                plugins.append(self._serialize_plugin(entry, manifest, state, eff_counts))
            except Exception as exc:
                broken.append(
                    {
                        "id": entry.name,
                        "install_dir": str(entry),
                        "error": str(exc)[:300],
                    }
                )
        return {"plugins": plugins, "broken_plugins": broken}

    def list_plugins(
        self,
        *,
        counts_map: dict[str, dict[str, int]] | None = None,
    ) -> list[dict[str, Any]]:
        return list(self.list_plugins_detailed(counts_map=counts_map)["plugins"])

    def list_capture_sources(self, *, read_only: bool = False) -> list[dict[str, Any]]:
        """Private input to the owner snapshot. Do not return raw heartbeats via an API."""
        sources = (
            self.list_plugins_health_summary(read_only=True)
            if read_only else self.list_plugins_health_summary()
        )
        for plugin in sources:
            if (plugin.get("daemon_status") or {}).get("configured"):
                plugin["sensor_status"] = self._read_daemon_health_doc(plugin["id"])
        return sources

    def list_plugins_health_summary(self, *, read_only: bool = False) -> list[dict[str, Any]]:
        """Lightweight plugin metadata for Context Health (zero SQLite scans, subprocess forks, or log reads)."""
        if not self.plugins_dir.is_dir():
            return []
        state = self._load_state(read_only=True) if read_only else self._load_state()
        if read_only and state.get("_corrupt"):
            raise ValueError("Unreadable plugin state")
        last_runs = state.get("last_syncs") or {}
        meta_map = state.get("meta") or {}
        # The owner monitor checks the shared pause itself. Avoid writing a
        # backup when polling and skip the unrelated stopped-daemon diagnosis.
        privacy_paused = read_only or is_plugin_privacy_paused(self.root)
        degraded_dh_statuses = {"degraded", "error", "failed", "permission_required", "unhealthy"}
        ok_dh_statuses = {"ok", "healthy", "running"}
        plugins: list[dict[str, Any]] = []
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                manifest = self._load_manifest(entry)
            except Exception:
                continue
            if read_only and type(state["enabled"].get(manifest.id, False)) is not bool:
                raise ValueError("Invalid plugin setting")
            enabled = self._is_enabled(manifest.id, state, manifest=manifest)
            privacy_override = self.get_plugin_privacy_override(manifest.id, state=state)
            meta = meta_map.get(manifest.id) or {}
            installed_at_ms = _coerce_ts_ms(meta.get("installed_at_ms"))
            has_sync_action = self.find_sync_action(manifest) is not None
            daemon_configured = manifest.daemon is not None
            is_daemon_only = is_daemon_only_plugin(
                daemon_configured=daemon_configured,
                sync_interval_seconds=manifest.sync_interval_seconds,
                has_sync_action=has_sync_action,
            )
            daemon_running = False
            daemon_started_at_ms: int | None = None
            if daemon_configured:
                _, daemon_running = self.read_daemon_pid_fast(manifest.id)
                if daemon_running:
                    _, _, daemon_started_at_ms = self._read_pid_record_full(manifest.id)
            dstat_fast: dict[str, Any] = (
                {
                    "configured": True,
                    "running": daemon_running,
                    "started_at_ms": daemon_started_at_ms if daemon_running else None,
                }
                if daemon_configured
                else {"configured": False, "running": False}
            )
            raw_last_run = last_runs.get(manifest.id)
            last_run = resolve_effective_last_run(
                raw_last_run if isinstance(raw_last_run, dict) else None,
                installed_at_ms=installed_at_ms,
                sync_interval_seconds=manifest.sync_interval_seconds,
                has_sync_action=has_sync_action,
                daemon_status=dstat_fast,
            )
            item: dict[str, Any] = {
                "id": manifest.id,
                "name": manifest.name,
                "source_namespace": manifest.source_namespace,
                "schema_version": manifest.schema_version,
                "consumption_mode": manifest.consumption_mode,
                "default_privacy": manifest.default_privacy,
                "default_device_bound": manifest.default_device_bound,
                "separate_extension": _separate_extension(manifest.model_dump()),
                "capture_paused": self._capture_paused(manifest, state),
                "effective_privacy": privacy_override or manifest.default_privacy,
                "enabled": enabled,
                "installed_at_ms": installed_at_ms,
                "sync_interval_seconds": manifest.sync_interval_seconds,
                "daemon_status": dstat_fast,
                "last_run": (_public_run_summary(last_run) if _sensitive_keys(manifest.model_dump())
                             else plugin_receipts.without_capture(last_run)),
            }
            if enabled and is_daemon_only and not daemon_running and not privacy_paused:
                existing_dh = self._read_daemon_health_doc(manifest.id)
                existing_status = (
                    str(existing_dh.get("status") or "").strip().lower()
                    if isinstance(existing_dh, dict)
                    else ""
                )
                existing_err = (
                    str(existing_dh.get("last_error_code") or "").strip()
                    if isinstance(existing_dh, dict)
                    else ""
                )
                existing_paused = bool(
                    isinstance(existing_dh, dict)
                    and (bool(existing_dh.get("paused", False)) or existing_status == "paused")
                )
                already_degraded = bool(
                    existing_status in degraded_dh_statuses
                    or (existing_err and existing_status not in ok_dh_statuses)
                )
                if not existing_paused and not already_degraded:
                    item["daemon_health"] = {
                        "status": "degraded",
                        "last_error_code": "daemon_not_running",
                    }
            plugins.append(item)
        return plugins

    def get_plugin(self, plugin_id: str) -> dict[str, Any]:
        pdir = self._plugin_dir(plugin_id)
        manifest = self._load_manifest(pdir)
        state = self._load_state()
        counts_map = self._source_event_counts()
        return self._serialize_plugin(pdir, manifest, state, counts_map)

    def get_plugin_by_source(self, source_namespace: str) -> dict[str, Any] | None:
        for p in self.list_plugins():
            if p["source_namespace"] == source_namespace:
                return p
        return None

    def source_label_map(self) -> dict[str, str]:
        """Fast manifest-only map `{source_namespace: display_name}` with zero SQLite queries."""
        if not self.plugins_dir.is_dir():
            return {}
        out: dict[str, str] = {}
        for child in sorted(self.plugins_dir.iterdir()):
            mpath = child / "manifest.json"
            if not child.is_dir() or child.is_symlink():
                continue
            with contextlib.suppress(OSError, ValueError):
                raw_bytes = _read_local_file_bounded(
                    mpath,
                    max_bytes=MAX_MANIFEST_BYTES,
                    label="manifest.json",
                )
                raw = json.loads(raw_bytes.decode("utf-8"))
                ns = str(raw.get("source_namespace") or "").strip().lower()
                name = str(raw.get("name") or "").strip()
                if ns and name:
                    out[ns] = name
        return out

    def set_enabled(
        self, plugin_id: str, enabled: bool, *, resume_capture: bool = False
    ) -> dict[str, Any]:
        with self._daemon_lock(plugin_id):
            pdir = self._plugin_dir(plugin_id)
            manifest = self._load_manifest(pdir)
            if not enabled:
                stop_res = self.stop_daemon(plugin_id, clear_desired=False)
                if not stop_res.get("ok"):
                    raise RuntimeError(
                        str(stop_res.get("error") or f"Failed to stop running daemon for plugin '{plugin_id}'")
                    )
            with self._state_lock:
                state = self._load_state()
                if enabled and self._capture_paused(manifest, state):
                    if resume_capture is not True:
                        raise ValueError("Capture is paused. Confirm resuming capture on this Mac.")
                    state["privacy_overrides"].pop(plugin_id, None)
                state["enabled"][plugin_id] = bool(enabled)
                if not enabled:
                    self._invalidate_capture(state, plugin_id)
                    # Revert to manifest default upon future re-enable (auto_start=True resumes, auto_start=False stays off).
                    state.setdefault("daemon_desired", {}).pop(plugin_id, None)
                self._save_state(state)
            if not enabled:
                self._reset_daemon_backoff(plugin_id)
        return self.get_plugin(plugin_id)

    def uninstall_plugin(self, plugin_id: str) -> dict[str, Any]:
        with self._daemon_lock(plugin_id):
            pdir = self._plugin_dir(plugin_id)
            if pdir.is_symlink():
                raise ValueError(f"Refusing to uninstall symlink plugin directory: {plugin_id}")
            if not pdir.is_dir():
                raise FileNotFoundError(f"Plugin '{plugin_id}' is not installed")
            stop_res = self.stop_daemon(plugin_id)
            if not stop_res.get("ok"):
                raise RuntimeError(
                    str(stop_res.get("error") or f"Refusing to uninstall '{plugin_id}': daemon process is still alive")
                )
            shutil.rmtree(pdir)
            with self._state_lock:
                state = self._load_state()
                state["enabled"].pop(plugin_id, None)
                state["meta"].pop(plugin_id, None)
                state.setdefault("last_runs", {}).pop(plugin_id, None)
                state.setdefault("last_syncs", {}).pop(plugin_id, None)
                state.setdefault("privacy_overrides", {}).pop(plugin_id, None)
                state.setdefault("daemon_desired", {}).pop(plugin_id, None)
                self._save_state(state)
            self._reset_daemon_backoff(plugin_id)
        return {"ok": True, "uninstalled": plugin_id}

    @staticmethod
    def _can_replace_installed_plugin(
        incoming: ConnectorManifest,
        installed: ConnectorManifest,
    ) -> bool:
        """Return True iff `incoming` is an authorized same-namespace replacement for `installed`.

        Authorized cases (strictly scoped to the identical `source_namespace` and never allowing
        schema-version downgrades `incoming.schema_version < installed.schema_version`):
          1. Explicit `replaces` metadata in `incoming.replaces` naming `installed.id`.
          2. Same-family legacy schema upgrade (`installed.schema_version < incoming.schema_version`)
             where `incoming.id` is a canonical specialization of `installed.id` for the same
             namespace category (e.g. `<legacy_id>-<ns_prefix>` or `<legacy_id>-v<schema_version>`).

        Unrelated plugins claiming the same namespace are strictly rejected.
        """
        if incoming.id == installed.id or incoming.source_namespace != installed.source_namespace:
            return False
        if incoming.schema_version < installed.schema_version:
            return False
        if installed.id in incoming.replaces:
            return True
        if installed.schema_version < incoming.schema_version:
            ns_prefix = incoming.source_namespace.split(".", 1)[0]
            allowed_evolved_ids = {
                f"{installed.id}-{ns_prefix}",
                f"{installed.id}-v{incoming.schema_version}",
            }
            if incoming.id in allowed_evolved_ids:
                return True
        return False

    def _check_namespace_allowed(
        self,
        manifest: ConnectorManifest,
        *,
        check_installed_conflicts: bool = True,
    ) -> list[tuple[Path, ConnectorManifest]]:
        if manifest.source_namespace in ACTIVE_CORE_NAMESPACES:
            raise ValueError(
                f"source_namespace '{manifest.source_namespace}' conflicts with an active built-in core channel"
            )
        superseded: list[tuple[Path, ConnectorManifest]] = []
        if not check_installed_conflicts or not self.plugins_dir.is_dir():
            return superseded
        for entry in sorted(self.plugins_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            mpath = entry / "manifest.json"
            if not mpath.is_file():
                continue
            try:
                other = self._load_manifest(entry)
            except Exception:
                continue
            if other.id != manifest.id and other.source_namespace == manifest.source_namespace:
                if self._can_replace_installed_plugin(manifest, other):
                    superseded.append((entry, other))
                else:
                    raise ValueError(
                        f"source_namespace '{manifest.source_namespace}' is already claimed by installed plugin '{other.id}'"
                    )
        return superseded

    @contextlib.contextmanager
    def _installation_locks(
        self, manifest: ConnectorManifest, origin: str, digest: str = ""
    ) -> Iterator[list[tuple[Path, ConnectorManifest]]]:
        from .bundled_connectors import BUNDLED_SOURCES, is_reviewed_bundle

        # Lock the canonical owner even for an alias that claims its source.
        # A bundled activation may finish between preflight and lock acquisition.
        owners = {
            pid for pid, source in BUNDLED_SOURCES.items()
            if pid == manifest.id or source == manifest.source_namespace
        }
        reviewed = origin.startswith("bundled:")
        if reviewed and (origin != f"bundled:{manifest.version}" or not is_reviewed_bundle(manifest, digest)):
            raise ValueError("随应用提供的连接器未通过校验。")

        def preflight() -> list[tuple[Path, ConnectorManifest]]:
            if owners and not reviewed:
                state = self._load_state()
                for pid in owners:
                    meta = state["meta"].get(pid, {})
                    if state["_corrupt"] or not isinstance(meta, dict):
                        raise ValueError("随应用提供的连接器状态不可用，请先检查配置。")
                    if str(meta.get("origin", "")).startswith("bundled:"):
                        raise ValueError("该来源由随应用提供的连接器管理，请在连接器目录中设置。")
            return self._check_namespace_allowed(manifest)

        lock_ids = owners | {manifest.id} | {m.id for _, m in preflight()}
        with contextlib.ExitStack() as locks:
            for pid in sorted(lock_ids):
                locks.enter_context(self._daemon_lock(pid))
            superseded = preflight()
            for pid in sorted({m.id for _, m in superseded} - lock_ids):
                locks.enter_context(self._daemon_lock(pid))
            yield superseded

    @staticmethod
    def _preserve_upgrade_artifacts(backup_dir: Path | None, target_dir: Path) -> None:
        """Carry forward plugin-local runtime watermarks (e.g. `checkpoint.json`) across upgrades."""
        if backup_dir is None or backup_dir.is_symlink() or not backup_dir.is_dir():
            return
        old_ckpt = backup_dir / "checkpoint.json"
        new_ckpt = target_dir / "checkpoint.json"
        if os.path.lexists(new_ckpt) or old_ckpt.is_symlink():
            return
        open_ro = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            src_fd = os.open(str(old_ckpt), open_ro)
        except OSError:
            return
        try:
            fst = os.fstat(src_fd)
            if not stat.S_ISREG(fst.st_mode) or fst.st_size > MAX_CHECKPOINT_COPY_BYTES:
                return
            src_fh = os.fdopen(src_fd, "rb")
            src_fd = -1
            open_wo = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            dst_fd = os.open(str(new_ckpt), open_wo, 0o600)
            try:
                dst_fh = os.fdopen(dst_fd, "wb")
                dst_fd = -1
                with src_fh, dst_fh:
                    copied = 0
                    while True:
                        chunk = src_fh.read(min(_ZIP_READ_CHUNK_BYTES, MAX_CHECKPOINT_COPY_BYTES - copied + 1))
                        if not chunk:
                            break
                        copied += len(chunk)
                        if copied > MAX_CHECKPOINT_COPY_BYTES:
                            raise ValueError("checkpoint.json exceeds maximum copy size")
                        dst_fh.write(chunk)
                    dst_fh.flush()
                    with contextlib.suppress(OSError):
                        os.fchmod(dst_fh.fileno(), stat.S_IMODE(fst.st_mode) & 0o777)
            except BaseException:
                if dst_fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(dst_fd)
                with contextlib.suppress(OSError):
                    new_ckpt.unlink(missing_ok=True)
                with contextlib.suppress(Exception):
                    src_fh.close()
        finally:
            if src_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(src_fd)

    @staticmethod
    def _safe_copy_state_tree(src_root: Path, dst_root: Path) -> None:
        """Recursively copy regular files & directories from `src_root` into `dst_root`.

        Walks strictly without following symlinks (`lstat`, `O_NOFOLLOW`), verifies `realpath`
        containment inside `src_root`, skips any symlinks or non-regular files (FIFOs/sockets/
        devices), tracks `(st_dev, st_ino)` to prevent directory cycles, and never overwrites
        existing destination entries.
        """
        try:
            root_st = os.lstat(src_root)
        except OSError:
            return
        if not stat.S_ISDIR(root_st.st_mode):
            return
        if os.path.islink(dst_root):
            return
        real_src_root = os.path.realpath(src_root)
        real_dst_root = os.path.realpath(dst_root)
        if real_src_root == real_dst_root:
            return
        visited_dirs: set[tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}

        def _is_contained(path_str: str) -> bool:
            real_p = os.path.realpath(path_str)
            try:
                return os.path.commonpath([real_src_root, real_p]) == real_src_root
            except ValueError:
                return False

        def _copy_dir(cur_src: Path, cur_dst: Path) -> None:
            try:
                with os.scandir(cur_src) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                return
            for entry in entries:
                src_path = Path(entry.path)
                if os.path.islink(src_path):
                    continue
                try:
                    st = os.lstat(src_path)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                if not _is_contained(entry.path):
                    continue
                dst_path = cur_dst / entry.name
                if os.path.lexists(dst_path):
                    continue
                if stat.S_ISREG(st.st_mode):
                    cur_dst.mkdir(parents=True, exist_ok=True, mode=0o700)
                    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    try:
                        fd = os.open(str(src_path), open_flags)
                    except OSError:
                        continue
                    try:
                        fst = os.fstat(fd)
                        if not stat.S_ISREG(fst.st_mode):
                            continue
                        with os.fdopen(fd, "rb") as src_fh:
                            fd = -1
                            with dst_path.open("wb") as dst_fh:
                                shutil.copyfileobj(src_fh, dst_fh, length=65536)
                        with contextlib.suppress(OSError):
                            os.chmod(dst_path, stat.S_IMODE(fst.st_mode))
                    finally:
                        if fd >= 0:
                            os.close(fd)
                elif stat.S_ISDIR(st.st_mode):
                    dir_key = (st.st_dev, st.st_ino)
                    if dir_key in visited_dirs:
                        continue
                    visited_dirs.add(dir_key)
                    dst_path.mkdir(parents=True, exist_ok=True, mode=0o700)
                    _copy_dir(src_path, dst_path)

        _copy_dir(src_root, dst_root)

    def _migrate_superseded_plugin_data(
        self,
        manifest: ConnectorManifest,
        legacy_manifest: ConnectorManifest,
        legacy_backup_dir: Path,
        target_dir: Path,
    ) -> None:
        """Carry over user config, runtime state, and local checkpoints from a replaced legacy plugin.

        Copies non-destructively so original `plugin_configs/<legacy_id>.json` and
        `plugin_state/<legacy_id>/` stay intact on disk as backups.
        """
        self._preserve_upgrade_artifacts(legacy_backup_dir, target_dir)

        new_cfg_path = self.resolve_config_path(manifest)
        if not new_cfg_path.is_file():
            cfg_candidates: list[Path] = []
            with contextlib.suppress(ValueError):
                legacy_cfg = self.resolve_config_path(legacy_manifest)
                if legacy_cfg.resolve() != new_cfg_path.resolve():
                    cfg_candidates.append(legacy_cfg)
            cfg_candidates.append(legacy_backup_dir / "config.json")
            for cand in cfg_candidates:
                if not cand.is_file() or cand.is_symlink():
                    continue
                raw_cfg, is_corrupt = read_json_dict_safe(cand)
                if not is_corrupt and isinstance(raw_cfg, dict):
                    new_cfg_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    atomic_write_json(new_cfg_path, raw_cfg, mode=0o600)
                    break

        legacy_state_dir = self.resolve_state_dir(legacy_manifest.id, create=False)
        new_state_dir = self.resolve_state_dir(manifest.id, create=True)
        if (
            legacy_state_dir.is_dir()
            and not legacy_state_dir.is_symlink()
            and legacy_state_dir.resolve() != new_state_dir.resolve()
        ):
            self._safe_copy_state_tree(legacy_state_dir, new_state_dir)

    def _commit_installed_state(
        self,
        manifest: ConnectorManifest,
        *,
        origin: str,
        sha256: str,
        sha256_verified: bool,
        superseded: list[ConnectorManifest],
    ) -> None:
        replaced_ids = [m.id for m in superseded]
        with self._state_lock:
            state = self._load_state()
            overrides = dict(state.get("privacy_overrides") or {})
            for legacy in superseded:
                if manifest.id not in overrides and legacy.id in overrides:
                    overrides[manifest.id] = overrides[legacy.id]
                state["enabled"].pop(legacy.id, None)
                state["meta"].pop(legacy.id, None)
                state.setdefault("last_runs", {}).pop(legacy.id, None)
                state.setdefault("last_syncs", {}).pop(legacy.id, None)
                overrides.pop(legacy.id, None)
                state.setdefault("daemon_desired", {}).pop(legacy.id, None)
            state["privacy_overrides"] = overrides
            # An update cannot undo a pause. Desktop feed bridges also need a
            # separate activation after installation, regardless of transport.
            was_enabled = state["enabled"].get(manifest.id)
            state["enabled"][manifest.id] = (
                bool(was_enabled) if was_enabled is not None
                else not _separate_extension(manifest.model_dump())
            )
            # Clear stale pre-install / pre-upgrade run & sync telemetry (including streak counters)
            # so failures from a prior version or install never haunt a freshly installed plugin.
            state.setdefault("last_runs", {}).pop(manifest.id, None)
            state.setdefault("last_syncs", {}).pop(manifest.id, None)
            meta_entry: dict[str, Any] = {
                "installed_at_ms": now_ms(),
                "origin": origin,
                "sha256": sha256,
                "sha256_verified": sha256_verified,
            }
            if replaced_ids:
                meta_entry["replaced_plugins"] = replaced_ids
            state["meta"][manifest.id] = meta_entry
            self._save_state(state)
        for legacy in superseded:
            self._reset_daemon_backoff(legacy.id)
        self._reset_daemon_backoff(manifest.id)
        if replaced_ids:
            self._append_plugin_log(
                manifest.id,
                f"upgraded namespace '{manifest.source_namespace}' replacing legacy plugin(s): {', '.join(replaced_ids)}",
            )

    @staticmethod
    def _read_zip_member_bounded(
        zf: zipfile.ZipFile,
        member: zipfile.ZipInfo,
        *,
        max_bytes: int,
        label: str = "archive member",
    ) -> bytes:
        """Stream-decompress a ZIP member with a hard cap independent of spoofed ZIP headers."""
        limit = max(0, int(max_bytes))
        chunks: list[bytes] = []
        total = 0
        with zf.open(member, "r") as fh:
            while True:
                to_read = min(_ZIP_READ_CHUNK_BYTES, limit - total + 1)
                chunk = fh.read(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise ValueError(
                        f"Plugin {label} exceeds maximum uncompressed size ({limit} bytes)"
                    )
                chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _read_local_archive_bounded(path: Path, *, max_bytes: int) -> bytes:
        """Read a local `.rmplugin`/`.zip` regular file without following symlinks or OOMing."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Plugin archive must be a regular file: {path.name}")
            if st.st_size > max_bytes:
                raise ValueError(f"Plugin package exceeds {max_bytes // (1024 * 1024)} MB limit")
            fh = os.fdopen(fd, "rb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        chunks: list[bytes] = []
        total = 0
        with fh:
            while True:
                to_read = min(_ZIP_READ_CHUNK_BYTES, max_bytes - total + 1)
                chunk = fh.read(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Plugin package exceeds {max_bytes // (1024 * 1024)} MB limit")
                chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _read_local_registry_bounded(path: Path, *, max_bytes: int = MAX_REGISTRY_BYTES) -> bytes:
        """Read a local `.json` registry file via `O_NOFOLLOW | O_NONBLOCK`, rejecting symlinks/FIFOs/oversize."""
        if path.suffix.lower() != ".json":
            raise ValueError("Registry must be an https:// URL or local .json file path")
        try:
            return _read_local_file_bounded(path, max_bytes=max_bytes, label="Community registry")
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(f"Refusing symlink registry file: {path.name}") from exc
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                raise ValueError("Registry must be an https:// URL or local .json file path") from exc
            raise ValueError(f"Unable to read local registry file: {path.name}") from exc

    @staticmethod
    def _validate_plugin_tree_safe(
        src_root: Path,
        *,
        ignore_names: frozenset[str] = _PLUGIN_COPY_IGNORE_NAMES,
        ignore_pyc: bool = True,
    ) -> None:
        """Walk `src_root` without following symlinks and reject any symlink or non-regular entry."""
        real_src_root = os.path.realpath(src_root)
        root_st = os.lstat(src_root)
        if not stat.S_ISDIR(root_st.st_mode):
            raise FileNotFoundError(f"Plugin directory not found: {src_root}")
        visited_dirs: set[tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}

        def _walk(cur_dir: Path, rel_prefix: Path) -> None:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                if entry.name in ignore_names or (ignore_pyc and entry.name.endswith(".pyc")):
                    continue
                rel = rel_prefix / entry.name
                rel_posix = rel.as_posix()
                st = os.lstat(entry.path)
                if stat.S_ISLNK(st.st_mode):
                    real_target = os.path.realpath(entry.path)
                    try:
                        escaped = os.path.commonpath([real_src_root, real_target]) != real_src_root
                    except ValueError:
                        escaped = True
                    if escaped:
                        raise ValueError(f"Symlink escapes plugin directory: {rel_posix}")
                    raise ValueError(f"Symlinks are not allowed in plugin directory: {rel_posix}")
                real_entry = os.path.realpath(entry.path)
                try:
                    contained = os.path.commonpath([real_src_root, real_entry]) == real_src_root
                except ValueError:
                    contained = False
                if not contained:
                    raise ValueError(f"Path escapes plugin directory: {rel_posix}")
                if stat.S_ISDIR(st.st_mode):
                    dir_key = (st.st_dev, st.st_ino)
                    if dir_key in visited_dirs:
                        raise ValueError(f"Directory cycle detected in plugin directory: {rel_posix}")
                    visited_dirs.add(dir_key)
                    _walk(Path(entry.path), rel)
                elif not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Non-regular file is not allowed in plugin directory: {rel_posix}")

        _walk(src_root, Path())

    @staticmethod
    def _safe_copy_plugin_tree(
        src_root: Path,
        dst_root: Path,
        *,
        ignore_names: frozenset[str] = _PLUGIN_COPY_IGNORE_NAMES,
        ignore_pyc: bool = True,
    ) -> None:
        """TOCTOU-hardened recursive copy of a plugin source tree into `dst_root`.

        Replaces `shutil.copytree` + path-based `chmod`:
          - Never follows symlinks (`lstat`, `O_NOFOLLOW | O_NONBLOCK`, `fstat` `S_ISREG`).
          - Rejects ALL symlinks (reporting `escapes plugin directory` if pointing outside `src_root`)
            and all non-regular files (FIFOs/sockets/devices).
          - Verifies `realpath` containment inside `src_root` and prevents directory cycles.
          - Enforces `MAX_ARCHIVE_FILES` and `MAX_UNCOMPRESSED_BYTES` caps.
          - Applies executable bits via `os.fchmod(dst_fd, ...)` on open destination descriptors.
        """
        max_files = max(1, int(MAX_ARCHIVE_FILES))
        max_bytes = max(1, int(MAX_UNCOMPRESSED_BYTES))
        root_st = os.lstat(src_root)
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise ValueError(f"Plugin source must be a regular directory: {src_root.name}")
        real_src_root = os.path.realpath(src_root)
        dst_root.mkdir(parents=True, exist_ok=True)
        visited_dirs: set[tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}
        file_count = 0
        copied_bytes = 0
        open_ro = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        open_wo = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)

        def _copy_dir(cur_src: Path, cur_dst: Path, rel_prefix: Path) -> None:
            nonlocal file_count, copied_bytes
            with os.scandir(cur_src) as it:
                entries = sorted(it, key=lambda e: e.name)
            for entry in entries:
                if entry.name in ignore_names or (ignore_pyc and entry.name.endswith(".pyc")):
                    continue
                rel = rel_prefix / entry.name
                rel_posix = rel.as_posix()
                src_path = Path(entry.path)
                st = os.lstat(src_path)
                if stat.S_ISLNK(st.st_mode):
                    real_target = os.path.realpath(src_path)
                    try:
                        escaped = os.path.commonpath([real_src_root, real_target]) != real_src_root
                    except ValueError:
                        escaped = True
                    if escaped:
                        raise ValueError(f"Symlink escapes plugin directory: {rel_posix}")
                    raise ValueError(f"Symlinks are not allowed in plugin directory: {rel_posix}")
                real_entry = os.path.realpath(src_path)
                try:
                    contained = os.path.commonpath([real_src_root, real_entry]) == real_src_root
                except ValueError:
                    contained = False
                if not contained:
                    raise ValueError(f"Path escapes plugin directory: {rel_posix}")
                dst_path = cur_dst / entry.name
                if stat.S_ISDIR(st.st_mode):
                    dir_key = (st.st_dev, st.st_ino)
                    if dir_key in visited_dirs:
                        raise ValueError(f"Directory cycle detected in plugin directory: {rel_posix}")
                    visited_dirs.add(dir_key)
                    dst_path.mkdir(parents=False, exist_ok=False)
                    _copy_dir(src_path, dst_path, rel)
                elif stat.S_ISREG(st.st_mode):
                    file_count += 1
                    if file_count > max_files:
                        raise ValueError(f"Plugin directory exceeds maximum file count ({max_files})")
                    try:
                        src_fd = os.open(str(src_path), open_ro)
                    except OSError as exc:
                        if exc.errno == errno.ELOOP:
                            raise ValueError(
                                f"Symlink escapes plugin directory: {rel_posix}"
                            ) from exc
                        raise
                    dst_fd = -1
                    try:
                        fst = os.fstat(src_fd)
                        if not stat.S_ISREG(fst.st_mode):
                            raise ValueError(
                                f"Non-regular file is not allowed in plugin directory: {rel_posix}"
                            )
                        mode = stat.S_IMODE(fst.st_mode) & 0o777
                        if (len(rel.parts) >= 2 and rel.parts[-2] == "bin") or src_path.suffix == ".sh":
                            mode |= stat.S_IXUSR | stat.S_IXGRP
                        dst_fd = os.open(str(dst_path), open_wo, 0o600)
                        src_fh = os.fdopen(src_fd, "rb")
                        src_fd = -1
                        dst_fh = os.fdopen(dst_fd, "wb")
                        dst_fd = -1
                        with src_fh, dst_fh:
                            while True:
                                remaining = max_bytes - copied_bytes
                                to_read = min(_ZIP_READ_CHUNK_BYTES, remaining + 1)
                                chunk = src_fh.read(to_read)
                                if not chunk:
                                    break
                                copied_bytes += len(chunk)
                                if copied_bytes > max_bytes:
                                    raise ValueError(
                                        f"Plugin directory exceeds maximum size ({max_bytes // (1024 * 1024)} MB)"
                                    )
                                dst_fh.write(chunk)
                            dst_fh.flush()
                            with contextlib.suppress(OSError):
                                os.fchmod(dst_fh.fileno(), mode)
                    finally:
                        if src_fd >= 0:
                            with contextlib.suppress(OSError):
                                os.close(src_fd)
                        if dst_fd >= 0:
                            with contextlib.suppress(OSError):
                                os.close(dst_fd)
                else:
                    raise ValueError(
                        f"Non-regular file is not allowed in plugin directory: {rel_posix}"
                    )

        _copy_dir(src_root, dst_root, Path())

    def install_from_zip_bytes(
        self,
        raw_bytes: bytes,
        *,
        origin: str = "upload",
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        if len(raw_bytes) > MAX_UPLOAD_BYTES:
            raise ValueError(f"Plugin package exceeds {MAX_UPLOAD_BYTES // (1024 * 1024)} MB limit")
        norm_expected = _normalize_expected_sha256(expected_sha256)
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        if norm_expected is not None and not hmac.compare_digest(sha256, norm_expected):
            raise ValueError(
                f"Plugin archive SHA-256 mismatch: expected {norm_expected[:16]}..., got {sha256[:16]}..."
            )
        max_uncompressed = max(1, int(MAX_UNCOMPRESSED_BYTES))
        max_member_bytes = min(max(1, int(MAX_ARCHIVE_MEMBER_BYTES)), max_uncompressed)
        max_manifest_bytes = min(max(1, int(MAX_MANIFEST_BYTES)), max_member_bytes)
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            infos = [info for info in zf.infolist() if info.filename and not info.filename.startswith("__MACOSX/")]
            if not infos:
                raise ValueError("Empty plugin archive")
            file_count = 0
            declared_uncompressed = 0
            root_manifests: list[zipfile.ZipInfo] = []
            top_manifests: list[zipfile.ZipInfo] = []
            for info in infos:
                _safe_rel_path(info.filename)
                ext_mode = (info.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(ext_mode):
                    raise ValueError(f"Symlink entries are not allowed in plugin archives: {info.filename}")
                if not info.filename.endswith("/"):
                    file_count += 1
                    if file_count > MAX_ARCHIVE_FILES:
                        raise ValueError(f"Plugin archive exceeds maximum file count ({MAX_ARCHIVE_FILES})")
                    declared_uncompressed += max(0, int(info.file_size))
                    if declared_uncompressed > max_uncompressed:
                        raise ValueError(
                            f"Plugin archive exceeds maximum uncompressed size ({max_uncompressed // (1024 * 1024)} MB)"
                        )
                    if info.filename == "manifest.json":
                        root_manifests.append(info)
                    elif info.filename.endswith("/manifest.json") and info.filename.count("/") == 1:
                        top_manifests.append(info)

            # Locate manifest.json at archive root or inside a single top-level directory
            strip_prefix = ""
            if root_manifests:
                if len(root_manifests) > 1:
                    raise ValueError("Plugin archive contains duplicate manifest.json entries")
                manifest_info = root_manifests[0]
            else:
                if not top_manifests:
                    raise ValueError("Archive does not contain a root manifest.json")
                if len(top_manifests) > 1:
                    raise ValueError("Plugin archive contains duplicate manifest.json entries")
                manifest_info = top_manifests[0]
                strip_prefix = manifest_info.filename.rsplit("manifest.json", 1)[0]

            manifest_raw = self._read_zip_member_bounded(
                zf,
                manifest_info,
                max_bytes=max_manifest_bytes,
                label="manifest.json",
            )

            manifest = ConnectorManifest.model_validate(json.loads(manifest_raw.decode("utf-8")))
            self._ensure_dirs()
            target_dir = self._plugin_dir(manifest.id)
            if target_dir.is_symlink():
                raise ValueError(f"Refusing symlink plugin install directory: {manifest.id}")
            with self._installation_locks(manifest, origin, sha256) as superseded:
                if target_dir.is_dir():
                    stop_res = self.stop_daemon(manifest.id, clear_desired=False)
                    if not stop_res.get("ok"):
                        raise RuntimeError(
                            str(stop_res.get("error") or f"Failed to stop running daemon before upgrading '{manifest.id}'")
                        )
                    self._migrate_legacy_config_if_needed(manifest, target_dir)
                for _, legacy_manifest in superseded:
                    stop_leg = self.stop_daemon(legacy_manifest.id, clear_desired=False)
                    if not stop_leg.get("ok"):
                        raise RuntimeError(
                            str(
                                stop_leg.get("error")
                                or f"Failed to stop running daemon for legacy plugin '{legacy_manifest.id}' before replacement"
                            )
                        )

                ensure_valid_tempdir()
                with tempfile.TemporaryDirectory(prefix="rm_plug_ext_") as tmp:
                    stage = Path(tmp) / manifest.id
                    stage.mkdir(parents=True, exist_ok=True)
                    extracted_bytes = 0
                    seen_rel_paths: set[Path] = set()
                    for info in infos:
                        name = info.filename
                        if strip_prefix:
                            if not name.startswith(strip_prefix):
                                continue
                            rel_str = name[len(strip_prefix):]
                        else:
                            rel_str = name
                        if not rel_str or rel_str.endswith("/"):
                            continue
                        rel = _safe_rel_path(rel_str)
                        if rel in seen_rel_paths:
                            raise ValueError(f"Plugin archive contains duplicate member path: {rel.as_posix()}")
                        seen_rel_paths.add(rel)
                        member_cap = max_manifest_bytes if rel == Path("manifest.json") else max_member_bytes
                        dst = stage / rel
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        member_bytes = 0
                        open_wo = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                        dst_fd = os.open(str(dst), open_wo, 0o600)
                        try:
                            dst_fh = os.fdopen(dst_fd, "wb")
                            dst_fd = -1
                            with zf.open(info, "r") as src_fh, dst_fh:
                                while True:
                                    remaining_total = max_uncompressed - extracted_bytes
                                    remaining_member = member_cap - member_bytes
                                    to_read = min(
                                        _ZIP_READ_CHUNK_BYTES, min(remaining_total, remaining_member) + 1
                                    )
                                    chunk = src_fh.read(to_read)
                                    if not chunk:
                                        break
                                    member_bytes += len(chunk)
                                    extracted_bytes += len(chunk)
                                    if member_bytes > member_cap:
                                        raise ValueError(
                                            f"Plugin member '{rel.as_posix()}' exceeds maximum uncompressed size ({member_cap} bytes)"
                                        )
                                    if extracted_bytes > max_uncompressed:
                                        raise ValueError(
                                            f"Plugin archive exceeds maximum uncompressed size ({max_uncompressed // (1024 * 1024)} MB)"
                                        )
                                    dst_fh.write(chunk)
                                dst_fh.flush()
                                unix_mode = (info.external_attr >> 16) & 0o777
                                file_mode = (stat.S_IMODE(os.fstat(dst_fh.fileno()).st_mode) & 0o777) | 0o600
                                if unix_mode & 0o111 or (rel.parts and rel.parts[0] == "bin") or rel.suffix == ".sh":
                                    file_mode |= stat.S_IXUSR | stat.S_IXGRP
                                with contextlib.suppress(OSError):
                                    os.fchmod(dst_fh.fileno(), file_mode)
                        finally:
                            if dst_fd >= 0:
                                with contextlib.suppress(OSError):
                                    os.close(dst_fd)

                    # Safe rollback-protected swap into plugins/<id> (and backup of any replaced legacy plugin)
                    ts_bak = now_ms()
                    backup_dir: Path | None = None
                    legacy_backups: list[tuple[Path, Path, ConnectorManifest]] = []
                    if target_dir.exists():
                        backup_dir = target_dir.with_name(f".{manifest.id}.bak-{ts_bak}")
                        target_dir.rename(backup_dir)
                    try:
                        for legacy_dir, legacy_manifest in superseded:
                            if legacy_dir.exists():
                                leg_bak = legacy_dir.with_name(f".{legacy_manifest.id}.replaced-bak-{ts_bak}")
                                legacy_dir.rename(leg_bak)
                                legacy_backups.append((legacy_dir, leg_bak, legacy_manifest))
                        shutil.move(str(stage), str(target_dir))
                        self._preserve_upgrade_artifacts(backup_dir, target_dir)
                        for _, leg_bak, legacy_manifest in legacy_backups:
                            self._migrate_superseded_plugin_data(manifest, legacy_manifest, leg_bak, target_dir)
                    except Exception:
                        if target_dir.exists():
                            shutil.rmtree(target_dir, ignore_errors=True)
                        if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                            backup_dir.rename(target_dir)
                        for legacy_dir, leg_bak, _ in reversed(legacy_backups):
                            if leg_bak.exists() and not legacy_dir.exists():
                                leg_bak.rename(legacy_dir)
                        raise
                    if backup_dir is not None and backup_dir.exists():
                        shutil.rmtree(backup_dir, ignore_errors=True)
                    for _, leg_bak, _ in legacy_backups:
                        if leg_bak.exists():
                            shutil.rmtree(leg_bak, ignore_errors=True)

                self.resolve_state_dir(manifest.id, create=True)
                self._commit_installed_state(
                    manifest,
                    origin=origin,
                    sha256=sha256,
                    sha256_verified=bool(norm_expected),
                    superseded=[m for _, m in superseded],
                )
        return self.get_plugin(manifest.id)

    def install_from_local_dir(self, source_dir: Path, *, origin: str | None = None) -> dict[str, Any]:
        raw_src = Path(source_dir).expanduser()
        if raw_src.is_symlink():
            raise ValueError(f"Refusing symlink plugin directory: {raw_src.name}")
        src = raw_src.resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"Plugin directory not found: {src}")
        manifest = self._load_manifest(src)
        self._ensure_dirs()
        target_dir = self._plugin_dir(manifest.id)
        if target_dir.is_symlink():
            raise ValueError(f"Refusing symlink plugin install directory: {manifest.id}")
        with self._installation_locks(manifest, origin or "") as superseded:
            if target_dir.resolve() == src:
                self._validate_plugin_tree_safe(src)
                for _, legacy_manifest in superseded:
                    stop_leg = self.stop_daemon(legacy_manifest.id, clear_desired=False)
                    if not stop_leg.get("ok"):
                        raise RuntimeError(
                            str(
                                stop_leg.get("error")
                                or f"Failed to stop running daemon for legacy plugin '{legacy_manifest.id}' before replacement"
                            )
                        )
                ts_bak = now_ms()
                legacy_backups_in_place: list[tuple[Path, Path, ConnectorManifest]] = []
                try:
                    for legacy_dir, legacy_manifest in superseded:
                        if legacy_dir.exists():
                            leg_bak = legacy_dir.with_name(f".{legacy_manifest.id}.replaced-bak-{ts_bak}")
                            legacy_dir.rename(leg_bak)
                            legacy_backups_in_place.append((legacy_dir, leg_bak, legacy_manifest))
                    self._migrate_legacy_config_if_needed(manifest, target_dir)
                    for _, leg_bak, legacy_manifest in legacy_backups_in_place:
                        self._migrate_superseded_plugin_data(manifest, legacy_manifest, leg_bak, target_dir)
                except Exception:
                    for legacy_dir, leg_bak, _ in reversed(legacy_backups_in_place):
                        if leg_bak.exists() and not legacy_dir.exists():
                            leg_bak.rename(legacy_dir)
                    raise
                for _, leg_bak, _ in legacy_backups_in_place:
                    if leg_bak.exists():
                        shutil.rmtree(leg_bak, ignore_errors=True)
                self.resolve_state_dir(manifest.id, create=True)
                self._commit_installed_state(
                    manifest,
                    origin=origin or "local",
                    sha256="",
                    sha256_verified=False,
                    superseded=[m for _, m in superseded],
                )
                return self.get_plugin(manifest.id)

            if target_dir.is_dir():
                stop_res = self.stop_daemon(manifest.id, clear_desired=False)
                if not stop_res.get("ok"):
                    raise RuntimeError(
                        str(stop_res.get("error") or f"Failed to stop running daemon before upgrading '{manifest.id}'")
                    )
                self._migrate_legacy_config_if_needed(manifest, target_dir)
            for _, legacy_manifest in superseded:
                stop_leg = self.stop_daemon(legacy_manifest.id, clear_desired=False)
                if not stop_leg.get("ok"):
                    raise RuntimeError(
                        str(
                            stop_leg.get("error")
                            or f"Failed to stop running daemon for legacy plugin '{legacy_manifest.id}' before replacement"
                        )
                    )

            ensure_valid_tempdir()
            with tempfile.TemporaryDirectory(prefix="rm_plug_local_") as tmp:
                stage = Path(tmp) / manifest.id
                self._safe_copy_plugin_tree(src, stage)

                ts_bak = now_ms()
                backup_dir: Path | None = None
                legacy_backups: list[tuple[Path, Path, ConnectorManifest]] = []
                if target_dir.exists():
                    backup_dir = target_dir.with_name(f".{manifest.id}.bak-{ts_bak}")
                    target_dir.rename(backup_dir)
                try:
                    for legacy_dir, legacy_manifest in superseded:
                        if legacy_dir.exists():
                            leg_bak = legacy_dir.with_name(f".{legacy_manifest.id}.replaced-bak-{ts_bak}")
                            legacy_dir.rename(leg_bak)
                            legacy_backups.append((legacy_dir, leg_bak, legacy_manifest))
                    shutil.move(str(stage), str(target_dir))
                    self._preserve_upgrade_artifacts(backup_dir, target_dir)
                    for _, leg_bak, legacy_manifest in legacy_backups:
                        self._migrate_superseded_plugin_data(manifest, legacy_manifest, leg_bak, target_dir)
                except Exception:
                    if target_dir.exists():
                        shutil.rmtree(target_dir, ignore_errors=True)
                    if backup_dir is not None and backup_dir.exists() and not target_dir.exists():
                        backup_dir.rename(target_dir)
                    for legacy_dir, leg_bak, _ in reversed(legacy_backups):
                        if leg_bak.exists() and not legacy_dir.exists():
                            leg_bak.rename(legacy_dir)
                    raise
                if backup_dir is not None and backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                for _, leg_bak, _ in legacy_backups:
                    if leg_bak.exists():
                        shutil.rmtree(leg_bak, ignore_errors=True)

            self.resolve_state_dir(manifest.id, create=True)
            self._commit_installed_state(
                manifest,
                origin=origin or str(src),
                sha256="",
                sha256_verified=False,
                superseded=[m for _, m in superseded],
            )
        return self.get_plugin(manifest.id)

    def install_from_url(
        self,
        url: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        u = (url or "").strip()
        if not u:
            raise ValueError("URL is required")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in u):
            raise ValueError("Invalid URL or path: control characters are not allowed")
        norm_expected = _normalize_expected_sha256(expected_sha256)

        if not _URI_SCHEME_RE.match(u):
            # Local path convenience (directory or .rmplugin/.zip regular file)
            local_p = Path(u).expanduser()
            if local_p.is_symlink():
                if local_p.suffix.lower() in {".rmplugin", ".zip"}:
                    return self.install_from_zip_bytes(
                        self._read_local_archive_bounded(local_p, max_bytes=MAX_UPLOAD_BYTES),
                        origin=str(local_p),
                        expected_sha256=norm_expected,
                    )
                raise ValueError(f"Refusing symlink plugin path: {local_p.name}")
            if local_p.is_dir():
                if norm_expected is not None:
                    raise ValueError(
                        "expected_sha256 can only be verified for .rmplugin/.zip archives, not directories"
                    )
                return self.install_from_local_dir(local_p, origin=str(local_p))
            if (local_p.is_file() or os.path.lexists(local_p)) and local_p.suffix.lower() in {".rmplugin", ".zip"}:
                return self.install_from_zip_bytes(
                    self._read_local_archive_bounded(local_p, max_bytes=MAX_UPLOAD_BYTES),
                    origin=str(local_p),
                    expected_sha256=norm_expected,
                )
            raise ValueError("Only https:// URLs or existing local directory/.rmplugin paths are supported")

        # Remote URL: fail-closed public HTTPS SSRF validation before any download or git clone
        _validate_public_plugin_url(u, resolve_dns=False)
        parsed_path = urllib.parse.urlsplit(u).path.lower()
        if parsed_path.endswith((".rmplugin", ".zip")):
            req = urllib.request.Request(u, headers={"User-Agent": "RawMemory-PluginHost/1.0"})
            deadline = time.monotonic() + 30.0
            with _open_safe_public_https(req, timeout=30.0) as resp:
                raw = _read_http_response_bounded(
                    resp,
                    max_bytes=MAX_UPLOAD_BYTES,
                    deadline=deadline,
                    label="Plugin package",
                )
            return self.install_from_zip_bytes(raw, origin=u, expected_sha256=norm_expected)

        if norm_expected is not None:
            raise ValueError("expected_sha256 can only be verified for .rmplugin/.zip archive URLs, not Git repositories")

        # Treat as Git repository URL: validate host & resolved public IPs before spawning git
        _validate_public_plugin_url(u, resolve_dns=True)
        if not shutil.which("git"):
            raise RuntimeError("git is required to install plugins from a Git repository URL")
        ensure_valid_tempdir()
        with tempfile.TemporaryDirectory(prefix="rm_plug_git_") as tmp:
            clone_dir = Path(tmp) / "repo"
            proc = subprocess.run(
                _build_hardened_git_clone_cmd(u, clone_dir),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=45.0,
                env=_build_hardened_git_env(),
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"git clone failed: {(proc.stderr or proc.stdout).strip()[:300]}")
            return self.install_from_local_dir(clone_dir, origin=u)

    # ---------------- Community Registry Subscriptions (Magpie / Obsidian Style) ----------------
    def list_registries(self) -> list[dict[str, Any]]:
        return list(self._load_state().get("registries") or [])

    @staticmethod
    def suggested_registries() -> list[dict[str, str]]:
        return [
            {
                "name": "Raw Memory 官方社区目录",
                "url": DEFAULT_OFFICIAL_REGISTRY_URL,
                "description": "官方维护的开源社区连接器目录",
            }
        ]

    def add_registry(self, url: str, name: str = "") -> dict[str, Any]:
        u = url.strip()
        if not u:
            raise ValueError("Registry URL is required")
        catalog = self.fetch_registry_catalog(u)
        reg_name = name.strip() or str(catalog.get("name") or u)
        state = self._load_state()
        regs = [r for r in state["registries"] if r.get("url") != u]
        entry = {
            "url": u,
            "name": reg_name,
            "description": str(catalog.get("description") or ""),
            "plugin_count": len(catalog.get("plugins") or []),
            "added_at_ms": now_ms(),
        }
        regs.append(entry)
        state["registries"] = regs
        self._save_state(state)
        return {"ok": True, "registry": entry, "catalog": catalog}

    def remove_registry(self, url: str) -> dict[str, Any]:
        state = self._load_state()
        state["registries"] = [r for r in state["registries"] if r.get("url") != url]
        self._save_state(state)
        return {"ok": True, "registries": state["registries"]}

    _REGISTRY_CACHE_LOCK = threading.Lock()
    _REGISTRY_DISK_CACHE_LOCK = threading.Lock()
    _REGISTRY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
    _REGISTRY_CACHE_LRU: dict[str, float] = {}
    _REGISTRY_CACHE_LIVE: set[str] = set()
    _REGISTRY_CACHE_TTL_SEC = 300.0
    _REGISTRY_STALE_MAX_AGE_SEC = REGISTRY_STALE_MAX_AGE_SEC
    _REGISTRY_CACHE_MAX_ENTRIES = REGISTRY_CACHE_MAX_ENTRIES
    _REGISTRY_RETRY_COUNT = REGISTRY_FETCH_RETRY_COUNT
    _REGISTRY_RETRY_BACKOFF_SEC = REGISTRY_FETCH_RETRY_BACKOFF_SEC

    @staticmethod
    def _registry_cache_key(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def _registry_disk_cache_path(self) -> Path:
        return self.root / "runtime" / "registry_catalog_cache.json"

    @staticmethod
    def _is_valid_registry_catalog(obj: Any) -> bool:
        return isinstance(obj, dict) and isinstance(obj.get("plugins"), list)

    @staticmethod
    def _parse_disk_cache_entry(
        raw_entry: Any, *, expected_url: str | None = None
    ) -> tuple[float, float, dict[str, Any]] | None:
        if not isinstance(raw_entry, dict):
            return None
        entry_url = raw_entry.get("url")
        if not isinstance(entry_url, str) or not entry_url:
            return None
        if expected_url is not None and entry_url != expected_url:
            return None
        fetched_at = raw_entry.get("fetched_at")
        if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
            return None
        fetched_f = float(fetched_at)
        if not math.isfinite(fetched_f) or fetched_f <= 0:
            return None
        last_used_raw = raw_entry.get("last_used_at", fetched_f)
        if isinstance(last_used_raw, bool) or not isinstance(last_used_raw, (int, float)):
            last_used_f = fetched_f
        else:
            last_used_f = float(last_used_raw)
            if not math.isfinite(last_used_f) or last_used_f <= 0:
                last_used_f = fetched_f
        catalog = raw_entry.get("catalog")
        if not PluginManager._is_valid_registry_catalog(catalog):
            return None
        return fetched_f, last_used_f, copy.deepcopy(catalog)

    def _read_registry_disk_cache_entry(self, url: str) -> tuple[float, dict[str, Any]] | None:
        cache_path = self._registry_disk_cache_path()
        key = self._registry_cache_key(url)
        with self._REGISTRY_DISK_CACHE_LOCK:
            data, corrupt = read_json_dict_safe(cache_path, backup_invalid=True)
        if corrupt or not isinstance(data, dict):
            return None
        entries = data.get("entries")
        if not isinstance(entries, dict):
            return None
        parsed = self._parse_disk_cache_entry(entries.get(key), expected_url=url)
        if parsed is None:
            return None
        fetched_at, _last_used, catalog = parsed
        return fetched_at, catalog

    def _touch_registry_disk_cache_lru(self, url: str, *, now_wall: float) -> None:
        key = self._registry_cache_key(url)
        with self._REGISTRY_DISK_CACHE_LOCK:
            self._registry_disk_lru[key] = now_wall

    def _write_registry_disk_cache_entry(self, url: str, catalog: dict[str, Any], *, now_wall: float) -> None:
        cache_path = self._registry_disk_cache_path()
        key = self._registry_cache_key(url)
        max_entries = max(1, int(self._REGISTRY_CACHE_MAX_ENTRIES))
        with self._REGISTRY_DISK_CACHE_LOCK:
            data, corrupt = read_json_dict_safe(cache_path, backup_invalid=True)
            raw_entries = (
                data.get("entries")
                if (not corrupt and isinstance(data, dict) and isinstance(data.get("entries"), dict))
                else {}
            )
            cleaned: dict[str, dict[str, Any]] = {}
            for k, raw_item in raw_entries.items():
                if not isinstance(k, str):
                    continue
                parsed = self._parse_disk_cache_entry(raw_item)
                if parsed is None:
                    continue
                fetched_f, last_used_f, item_catalog = parsed
                mem_touch = self._registry_disk_lru.get(k)
                if mem_touch is not None and mem_touch > last_used_f:
                    last_used_f = mem_touch
                cleaned[k] = {
                    "url": str(raw_item["url"]),
                    "fetched_at": fetched_f,
                    "last_used_at": last_used_f,
                    "catalog": item_catalog,
                }
            cleaned.pop(key, None)
            cleaned[key] = {
                "url": url,
                "fetched_at": now_wall,
                "last_used_at": now_wall,
                "catalog": copy.deepcopy(catalog),
            }
            self._registry_disk_lru[key] = now_wall
            while len(cleaned) > max_entries:
                oldest_k = min(
                    cleaned,
                    key=lambda k: (float(cleaned[k]["last_used_at"]), float(cleaned[k]["fetched_at"])),
                )
                cleaned.pop(oldest_k, None)
                self._registry_disk_lru.pop(oldest_k, None)
            payload = {
                "schema_version": 1,
                "entries": cleaned,
            }
            with contextlib.suppress(OSError):
                atomic_write_json(cache_path, payload, mode=0o600)

    def _store_memory_registry_cache(
        self,
        url: str,
        catalog: dict[str, Any],
        *,
        mono_ts: float,
        lru_ts: float,
        from_live: bool,
    ) -> None:
        max_entries = max(1, int(self._REGISTRY_CACHE_MAX_ENTRIES))
        with self._REGISTRY_CACHE_LOCK:
            if len(self._REGISTRY_CACHE) >= max_entries and url not in self._REGISTRY_CACHE:
                oldest_key = min(
                    self._REGISTRY_CACHE,
                    key=lambda k: self._REGISTRY_CACHE_LRU.get(k, self._REGISTRY_CACHE[k][0]),
                )
                self._REGISTRY_CACHE.pop(oldest_key, None)
                self._REGISTRY_CACHE_LRU.pop(oldest_key, None)
                self._REGISTRY_CACHE_LIVE.discard(oldest_key)
            self._REGISTRY_CACHE.pop(url, None)
            self._REGISTRY_CACHE[url] = (mono_ts, copy.deepcopy(catalog))
            self._REGISTRY_CACHE_LRU[url] = lru_ts
            if from_live:
                self._REGISTRY_CACHE_LIVE.add(url)
            else:
                self._REGISTRY_CACHE_LIVE.discard(url)

    def _fetch_remote_registry_json(self, url: str) -> dict[str, Any]:
        _validate_public_plugin_url(url, resolve_dns=False)
        req = urllib.request.Request(url, headers={"User-Agent": "RawMemory-PluginHost/1.0"})
        max_attempts = 1 + max(0, int(self._REGISTRY_RETRY_COUNT))
        raw_bytes: bytes | None = None
        for attempt in range(max_attempts):
            try:
                deadline = time.monotonic() + float(REGISTRY_FETCH_TIMEOUT_SEC)
                with _open_safe_public_https(req, timeout=REGISTRY_FETCH_TIMEOUT_SEC) as resp:
                    raw_bytes = _read_http_response_bounded(
                        resp,
                        max_bytes=MAX_REGISTRY_BYTES,
                        deadline=deadline,
                        label="Community registry",
                    )
                break
            except (TimeoutError, urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                typed_err, retryable = _classify_registry_upstream_error(exc)
                if retryable and attempt + 1 < max_attempts:
                    _registry_sleep(float(self._REGISTRY_RETRY_BACKOFF_SEC))
                    continue
                raise typed_err from exc
        if raw_bytes is None:
            raise RegistryUpstreamError("获取社区目录失败：空响应", status_code=502)
        try:
            obj = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid community registry JSON: {exc}") from exc
        if not self._is_valid_registry_catalog(obj):
            raise ValueError("Invalid community registry JSON: expected object with 'plugins' array")
        return obj

    def _sync_registry_metadata_if_subscribed(self, url: str, catalog: dict[str, Any]) -> None:
        """Keep cached `plugin_count` / description fresh in `plugins_state.json` for subscribed registries."""
        new_count = len(catalog.get("plugins") or [])
        new_desc = str(catalog.get("description") or "")
        with self._state_lock:
            state = self._load_state()
            if state.get("_corrupt"):
                return
            changed = False
            for reg in state.get("registries") or []:
                if not isinstance(reg, dict) or reg.get("url") != url:
                    continue
                if int(reg.get("plugin_count") or 0) != new_count:
                    reg["plugin_count"] = new_count
                    changed = True
                if new_desc and not reg.get("description"):
                    reg["description"] = new_desc
                    changed = True
            if changed:
                self._save_state(state)

    def fetch_registry_catalog(self, url: str, *, force_refresh: bool = False) -> dict[str, Any]:
        catalog = self._registry_snapshot(url, force_refresh=force_refresh)
        for item in catalog.get("plugins") or []:
            if not isinstance(item, dict):
                continue
            for key in ("config", "log_tail", "last_run"):
                item.pop(key, None)
            if _separate_extension(item):
                item["separate_extension"] = True
            if not isinstance(item.get("settings_schema"), list):
                item.pop("settings_schema", None)
            elif item.get("settings_schema"):
                item.update(public_plugin_manifest(item))
        return catalog

    def _registry_snapshot(self, url: str, *, force_refresh: bool = False) -> dict[str, Any]:
        u = (url or "").strip()
        if not u:
            raise ValueError("Registry must be an https:// URL or local .json file path")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in u):
            raise ValueError("Invalid community registry URL")
        if not _URI_SCHEME_RE.match(u):
            p = Path(u).expanduser()
            raw_bytes = self._read_local_registry_bounded(p, max_bytes=MAX_REGISTRY_BYTES)
            try:
                obj = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f"Invalid community registry JSON: {exc}") from exc
            if not self._is_valid_registry_catalog(obj):
                raise ValueError("Invalid community registry JSON: expected object with 'plugins' array")
            self._sync_registry_metadata_if_subscribed(u, obj)
            return obj

        _validate_public_plugin_url(u, resolve_dns=False)

        now_mono = time.monotonic()
        now_wall = time.time()
        mem_entry: tuple[float, dict[str, Any]] | None = None
        mem_fresh = False
        mem_stale_ok = False
        mem_from_live = False
        mem_hit: dict[str, Any] | None = None
        with self._REGISTRY_CACHE_LOCK:
            mem_entry = self._REGISTRY_CACHE.get(u)
            if mem_entry is not None:
                mem_age = max(0.0, now_mono - mem_entry[0])
                mem_fresh = mem_age < self._REGISTRY_CACHE_TTL_SEC
                mem_stale_ok = mem_age <= self._REGISTRY_STALE_MAX_AGE_SEC
                mem_from_live = u in self._REGISTRY_CACHE_LIVE
                if not force_refresh and mem_fresh:
                    self._REGISTRY_CACHE_LRU[u] = now_mono
                    mem_hit = copy.deepcopy(mem_entry[1])

        if mem_hit is not None:
            self._touch_registry_disk_cache_lru(u, now_wall=now_wall)
            self._sync_registry_metadata_if_subscribed(u, mem_hit)
            return mem_hit

        disk_entry: tuple[float, dict[str, Any]] | None = None
        disk_fresh = False
        disk_stale_ok = False
        if not force_refresh:
            disk_entry = self._read_registry_disk_cache_entry(u)
            if disk_entry is not None:
                disk_age = now_wall - disk_entry[0]
                disk_fresh = -5.0 <= disk_age < self._REGISTRY_CACHE_TTL_SEC
                disk_stale_ok = -5.0 <= disk_age <= self._REGISTRY_STALE_MAX_AGE_SEC
                if disk_fresh:
                    adjusted_mono = now_mono - max(0.0, disk_age)
                    self._store_memory_registry_cache(
                        u,
                        disk_entry[1],
                        mono_ts=adjusted_mono,
                        lru_ts=now_mono,
                        from_live=False,
                    )
                    self._touch_registry_disk_cache_lru(u, now_wall=now_wall)
                    self._sync_registry_metadata_if_subscribed(u, disk_entry[1])
                    return copy.deepcopy(disk_entry[1])

        try:
            obj = self._fetch_remote_registry_json(u)
        except RegistryUpstreamError as exc:
            if exc.allow_stale_fallback:
                if force_refresh:
                    if mem_entry is not None and mem_fresh and mem_from_live:
                        self._sync_registry_metadata_if_subscribed(u, mem_entry[1])
                        return copy.deepcopy(mem_entry[1])
                else:
                    if mem_entry is not None and mem_stale_ok:
                        self._sync_registry_metadata_if_subscribed(u, mem_entry[1])
                        return copy.deepcopy(mem_entry[1])
                    if disk_entry is not None and disk_stale_ok:
                        self._touch_registry_disk_cache_lru(u, now_wall=now_wall)
                        self._sync_registry_metadata_if_subscribed(u, disk_entry[1])
                        return copy.deepcopy(disk_entry[1])
            raise

        fetched_mono = time.monotonic()
        fetched_wall = time.time()
        self._store_memory_registry_cache(
            u,
            obj,
            mono_ts=fetched_mono,
            lru_ts=fetched_mono,
            from_live=True,
        )
        self._write_registry_disk_cache_entry(u, obj, now_wall=fetched_wall)
        self._sync_registry_metadata_if_subscribed(u, obj)
        return copy.deepcopy(obj)

    # ---------------- Authoring, Validation & Packaging Tools ("插件上传方法") ----------------
    @staticmethod
    def validate_plugin_dir(source_dir: Path) -> dict[str, Any]:
        raw_src = Path(source_dir).expanduser()
        if raw_src.is_symlink():
            return {"ok": False, "errors": [f"插件目录不能是符号链接：{raw_src.name}"], "warnings": [], "manifest": None}
        src = raw_src.resolve()
        errors: list[str] = []
        warnings: list[str] = []
        manifest_dict: dict[str, Any] | None = None
        if not src.is_dir():
            return {"ok": False, "errors": [f"目录不存在：{src}"], "warnings": [], "manifest": None}
        mpath = src / "manifest.json"
        try:
            manifest_raw = _read_local_file_bounded(
                mpath,
                max_bytes=MAX_MANIFEST_BYTES,
                label="manifest.json",
            )
        except FileNotFoundError:
            return {"ok": False, "errors": ["根目录缺少 manifest.json"], "warnings": [], "manifest": None}
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return {"ok": False, "errors": ["manifest.json 不能是符号链接"], "warnings": [], "manifest": None}
            return {"ok": False, "errors": [str(exc)], "warnings": [], "manifest": None}
        except ValueError as exc:
            return {"ok": False, "errors": [str(exc)], "warnings": [], "manifest": None}
        try:
            manifest = ConnectorManifest.model_validate(json.loads(manifest_raw.decode("utf-8")))
            manifest_dict = manifest.model_dump()
            if manifest.source_namespace in ACTIVE_CORE_NAMESPACES:
                errors.append(
                    f"source_namespace '{manifest.source_namespace}' conflicts with an active built-in core channel"
                )
            if manifest.config_file:
                raw_cfg = manifest.config_file.strip()
                raw_cfg_parts = raw_cfg.split("/")
                cfg_p = Path(raw_cfg)
                cfg_norm = cfg_p.as_posix()
                if (
                    "\x00" in raw_cfg
                    or "\\" in raw_cfg
                    or cfg_p.is_absolute()
                    or any(part in {"", ".", ".."} for part in raw_cfg_parts)
                    or any(part in {"", ".", ".."} for part in cfg_p.parts)
                    or (
                        not _is_legacy_safe_config_file(
                            raw_cfg_parts,
                            cfg_norm,
                            schema_version=manifest.schema_version,
                            version=manifest.version,
                            icon=manifest.icon,
                            ui_views=manifest.ui_views,
                        )
                        and (len(raw_cfg_parts) < 2 or raw_cfg_parts[0] != "plugin_configs")
                    )
                ):
                    errors.append(
                        f"config_file '{manifest.config_file}' must stay strictly inside 'plugin_configs/'"
                    )
            if not manifest.disclaimer:
                warnings.append("建议在 manifest.json 中填写 disclaimer（社区免责声明）")
            if manifest.daemon:
                cmd0 = manifest.daemon.command[0]
                if not Path(cmd0).is_absolute() and not shutil.which(cmd0) and not (src / cmd0).exists():
                    warnings.append(f"daemon 可执行文件尚未构建：{cmd0}")
            for act in manifest.actions:
                cmd0 = act.command[0]
                if not Path(cmd0).is_absolute() and not shutil.which(cmd0) and not (src / cmd0).exists():
                    warnings.append(f"action '{act.id}' 依赖脚本/命令尚未找到：{cmd0}")
        except Exception as exc:
            errors.append(str(exc))
        return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "manifest": manifest_dict}

    @staticmethod
    def verify_plugin(
        source_dir: Path,
        *,
        run_fixture_sync: bool = True,
        timeout_s: float = 25.0,
    ) -> dict[str, Any]:
        """Run full Plugin Protocol v2 static, security, signal-hygiene & sandbox conformance verification."""
        from .plugin_conformance import verify_plugin_conformance

        return verify_plugin_conformance(
            source_dir,
            run_fixture_sync=run_fixture_sync,
            timeout_s=timeout_s,
        )

    @staticmethod
    def pack_plugin_dir(source_dir: Path, out_dir: Path | None = None) -> dict[str, Any]:
        raw_src = Path(source_dir).expanduser()
        if raw_src.is_symlink():
            raise ValueError(f"Refusing symlink plugin directory: {raw_src.name}")
        src = raw_src.resolve()
        check = PluginManager.validate_plugin_dir(src)
        if not check["ok"] or not check["manifest"]:
            raise ValueError("; ".join(check["errors"]) or "Invalid plugin directory")
        manifest = ConnectorManifest.model_validate(check["manifest"])
        target_out = Path(out_dir).expanduser().resolve() if out_dir else (src / "dist")
        target_out.mkdir(parents=True, exist_ok=True)
        pkg_name = f"{manifest.id}-v{manifest.version}.rmplugin"
        pkg_path = target_out / pkg_name

        skip_dirs = frozenset({".git", ".build", "__pycache__", "dist", ".pytest_cache", "node_modules", ".DS_Store"})
        real_src_root = os.path.realpath(src)
        root_st = os.lstat(src)
        visited_dirs: set[tuple[int, int]] = {(root_st.st_dev, root_st.st_ino)}
        max_files = max(1, int(MAX_ARCHIVE_FILES))
        max_bytes = max(1, int(MAX_UNCOMPRESSED_BYTES))
        file_count = 0
        total_bytes = 0
        open_ro = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

        try:
            with zipfile.ZipFile(pkg_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                def _pack_dir(cur_dir: Path, rel_prefix: Path) -> None:
                    nonlocal file_count, total_bytes
                    with os.scandir(cur_dir) as it:
                        entries = sorted(it, key=lambda e: e.name)
                    for entry in entries:
                        if entry.name in skip_dirs:
                            continue
                        rel = rel_prefix / entry.name
                        rel_posix = rel.as_posix()
                        item = Path(entry.path)
                        st = os.lstat(item)
                        if stat.S_ISLNK(st.st_mode):
                            real_target = os.path.realpath(item)
                            try:
                                escaped = os.path.commonpath([real_src_root, real_target]) != real_src_root
                            except ValueError:
                                escaped = True
                            if escaped:
                                raise ValueError(f"Symlink escapes plugin directory: {rel_posix}")
                            raise ValueError(f"Symlinks are not allowed in plugin directory: {rel_posix}")
                        real_entry = os.path.realpath(item)
                        try:
                            contained = os.path.commonpath([real_src_root, real_entry]) == real_src_root
                        except ValueError:
                            contained = False
                        if not contained:
                            raise ValueError(f"Path escapes plugin directory: {rel_posix}")
                        if stat.S_ISDIR(st.st_mode):
                            dir_key = (st.st_dev, st.st_ino)
                            if dir_key in visited_dirs:
                                raise ValueError(f"Directory cycle detected in plugin directory: {rel_posix}")
                            visited_dirs.add(dir_key)
                            _pack_dir(item, rel)
                        elif stat.S_ISREG(st.st_mode):
                            file_count += 1
                            if file_count > max_files:
                                raise ValueError(f"Plugin directory exceeds maximum file count ({max_files})")
                            try:
                                fd = os.open(str(item), open_ro)
                            except OSError as exc:
                                if exc.errno == errno.ELOOP:
                                    raise ValueError(f"Symlink escapes plugin directory: {rel_posix}") from exc
                                raise
                            try:
                                fst = os.fstat(fd)
                                if not stat.S_ISREG(fst.st_mode):
                                    raise ValueError(
                                        f"Non-regular file is not allowed in plugin directory: {rel_posix}"
                                    )
                                fh = os.fdopen(fd, "rb")
                                fd = -1
                                chunks: list[bytes] = []
                                with fh:
                                    while True:
                                        remaining = max_bytes - total_bytes
                                        chunk = fh.read(min(_ZIP_READ_CHUNK_BYTES, remaining + 1))
                                        if not chunk:
                                            break
                                        total_bytes += len(chunk)
                                        if total_bytes > max_bytes:
                                            raise ValueError(
                                                f"Plugin directory exceeds maximum size ({max_bytes // (1024 * 1024)} MB)"
                                            )
                                        chunks.append(chunk)
                                mode = stat.S_IMODE(fst.st_mode) & 0o777
                                if (rel.parts and rel.parts[0] == "bin") or item.suffix == ".sh":
                                    mode |= 0o111
                                zinfo = zipfile.ZipInfo(rel_posix)
                                zinfo.external_attr = (mode & 0xFFFF) << 16
                                zf.writestr(zinfo, b"".join(chunks))
                            finally:
                                if fd >= 0:
                                    with contextlib.suppress(OSError):
                                        os.close(fd)
                        else:
                            raise ValueError(
                                f"Non-regular file is not allowed in plugin directory: {rel_posix}"
                            )

                _pack_dir(src, Path())
        except BaseException:
            with contextlib.suppress(OSError):
                pkg_path.unlink(missing_ok=True)
            raise

        raw_bytes = pkg_path.read_bytes()
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        repo = manifest.repository or f"https://github.com/<your-handle>/{manifest.id}"
        download_url = f"{repo.rstrip('/')}/releases/download/v{manifest.version}/{pkg_name}"
        registry_entry = {
            "id": manifest.id,
            "name": manifest.name,
            "version": manifest.version,
            "author": manifest.author,
            "description": manifest.description,
            "disclaimer": manifest.disclaimer,
            "source_namespace": manifest.source_namespace,
            "icon": manifest.icon,
            "default_privacy": manifest.default_privacy,
            "default_device_bound": manifest.default_device_bound,
            "consumption_mode": manifest.consumption_mode,
            "separate_extension": _separate_extension(manifest.model_dump()),
            "ui_views": manifest.ui_views,
            "platforms": manifest.platforms,
            "repository": repo,
            "download_url": download_url,
            "sha256": sha256,
            **({"replaces": list(manifest.replaces)} if manifest.replaces else {}),
        }
        (target_out / "registry-entry.json").write_text(
            json.dumps(registry_entry, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return {
            "ok": True,
            "package_path": str(pkg_path),
            "package_name": pkg_name,
            "bytes": len(raw_bytes),
            "sha256": sha256,
            "registry_entry": registry_entry,
            "warnings": check["warnings"],
        }

    @staticmethod
    def scaffold_plugin(
        target_dir: Path,
        *,
        plugin_id: str,
        name: str,
        source_namespace: str,
        author: str = "Community Author",
    ) -> dict[str, Any]:
        manifest = ConnectorManifest(
            id=plugin_id,
            name=name,
            version="0.1.0",
            author=author,
            description=f"社区连接器：{name}，通过本地 HTTP 协议将上下文写入 Raw Memory。",
            disclaimer="本插件为社区独立维护的非官方连接器，与原平台无任何官方关联。",
            source_namespace=source_namespace,
            icon="plug",
            default_privacy="shareable",
            default_device_bound=True,
            ui_views=["im_threads"],
            capabilities=["paste_import", "archive_import"],
            settings_schema=[
                PluginSettingField(key="custom_tag", type="string", label="自定义标签", default=""),
                PluginSettingField(
                    key="enabled_auto_sync",
                    type="boolean",
                    label="启用自动同步",
                    description="启用后，手动连接的本机 Agent 可使用新采集的记录",
                    default=False,
                )
            ],
            actions=[
                PluginActionSpec(
                    id="sync_once",
                    label="运行一次示例同步",
                    description="向本地 Raw Memory 总线推送一条示例事件",
                    command=["python3", "scripts/sync.py", "--endpoint", "{workbench_url}/api/v2/events/batch"],
                )
            ],
        )
        dst = Path(target_dir).expanduser().resolve()
        (dst / "scripts").mkdir(parents=True, exist_ok=True)
        (dst / "fixtures").mkdir(parents=True, exist_ok=True)
        (dst / "manifest.json").write_text(
            json.dumps(manifest.model_dump(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        fixture_sample = [
            {
                "source_id": "demo-sample-1",
                "t_start": 1700000000000,
                "actor": "demo",
                "title": f"{manifest.name} 示例",
                "text": "这是一条通过标准 Connector 协议推送的幂等示例事件。",
                "session_id": "demo_session_1",
                "session_name": "示例会话",
            }
        ]
        (dst / "fixtures" / "sample.json").write_text(
            json.dumps(fixture_sample, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        sync_py = f'''#!/usr/bin/env python3
"""Minimal idempotent starter connector pushing events to Raw Memory's open local bus."""
import argparse
import ipaddress
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def _is_loopback_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {{"http", "https"}}:
        return False
    host = (parsed.hostname or "").strip().lower()
    if host in {{"localhost", "localhost."}}:
        return True
    if ":" in host and "%" in host:
        host = urllib.parse.unquote(host)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(
        ip.is_loopback
        or (isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped and ip.ipv4_mapped.is_loopback)
    )


class _LoopbackOnlyRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_loopback_url(resolved):
            raise urllib.error.HTTPError(
                resolved, code, "Refusing non-loopback redirect", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _load_sample_items() -> list[dict]:
    plugin_dir = Path(os.environ.get("RAW_MEMORY_PLUGIN_DIR") or Path(__file__).resolve().parent.parent)
    fixture_dir = Path(os.environ.get("RAW_MEMORY_FIXTURE_DIR") or (plugin_dir / "fixtures"))
    sample_file = fixture_dir / "sample.json"
    if sample_file.is_file():
        data = json.loads(sample_file.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
    return [
        {{
            "source_id": "demo-sample-1",
            "t_start": 1700000000000,
            "actor": "demo",
            "title": {json.dumps(manifest.name + " 示例", ensure_ascii=False)},
            "text": "这是一条通过标准 Connector 协议推送的幂等示例事件。",
            "session_id": "demo_session_1",
            "session_name": "示例会话",
        }}
    ]


def main() -> None:
    parser = argparse.ArgumentParser()
    default_wb = os.environ.get("RAW_MEMORY_WORKBENCH_URL", "http://127.0.0.1:8765").rstrip("/")
    parser.add_argument("--endpoint", default=f"{{default_wb}}/api/v2/events/batch")
    args = parser.parse_args()
    items = _load_sample_items()
    events = [
        {{
            "source": "{manifest.source_namespace}",
            "kind": "message",
            "t_start": int(item.get("t_start") or 1700000000000),
            "actor": str(item.get("actor") or "demo"),
            "content": {{
                "title": str(item.get("title") or {json.dumps(manifest.name + " 示例", ensure_ascii=False)}),
                "text": str(item.get("text") or ""),
            }},
            "context": {{
                "session_id": str(item.get("session_id") or "demo_session_1"),
                "session_name": str(item.get("session_name") or "示例会话"),
            }},
            "provenance": {{
                "connector": "{manifest.id}",
                "source_id": str(item.get("source_id") or "demo-sample-1"),
            }},
            "privacy": {{"tier": "{manifest.default_privacy}", "device_bound": True}},
        }}
        for item in items
    ]
    req = urllib.request.Request(
        args.endpoint,
        data=json.dumps({{"events": events}}, ensure_ascii=False).encode("utf-8"),
        headers={{"Content-Type": "application/json"}},
        method="POST",
    )
    if _is_loopback_url(args.endpoint):
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({{}}), _LoopbackOnlyRedirect()
        )
        health_url = urllib.parse.urljoin(args.endpoint, "/api/v2/health")
        with opener.open(health_url, timeout=10) as health:
            if json.load(health).get("device_bound_supported") is not True:
                raise SystemExit("Update Raw Memory before running this connector")
        resp_cm = opener.open(req, timeout=10)
    else:
        raise SystemExit("Use a Raw Memory endpoint on this Mac")
    with resp_cm as resp:
        raw_resp = resp.read({_SCAFFOLD_HTTP_MAX_RESPONSE_BYTES + 1})
        if len(raw_resp) > {_SCAFFOLD_HTTP_MAX_RESPONSE_BYTES}:
            raise ValueError("Hub response exceeds maximum size")
        ingest = json.loads(raw_resp.decode("utf-8"))
    summary = {{
        "plugin_id": "{manifest.id}",
        "source_namespace": "{manifest.source_namespace}",
        "mode": "fixture" if os.environ.get("RAW_MEMORY_CONFORMANCE_FIXTURE") else "live",
        "status": "ok",
        "ingest": ingest,
    }}
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
'''
        sync_path = dst / "scripts" / "sync.py"
        sync_path.write_text(sync_py, encoding="utf-8")
        sync_path.chmod(0o755)
        (dst / "README.md").write_text(
            f"# {manifest.name} (`{manifest.id}`)\n\n"
            f"> {manifest.disclaimer}\n\n"
            "## 安装使用\n"
            "1. 打开 Raw Memory 客户端 → 左侧栏「连接器」→「安装插件」\n"
            "2. 拖入 `.rmplugin` 包，或粘贴本仓库 Git URL / 本地目录路径即可安装。\n\n"
            "## 打包与上传到社区市场\n"
            "1. 在 Raw Memory「连接器 → 开发与上传插件」里校验并一键打包生成 `.rmplugin` 与 `registry-entry.json`；\n"
            "2. 在你的独立 GitHub 仓库创建 Release 并上传 `.rmplugin` 文件；\n"
            "3. 将 `registry-entry.json` 提交 PR 到社区连接器目录仓库即可供其他用户一键订阅安装。\n",
            encoding="utf-8",
        )
        return {"ok": True, "plugin_dir": str(dst), "manifest": manifest.model_dump()}
