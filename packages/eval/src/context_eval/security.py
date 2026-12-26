"""Localhost security middleware protecting the Workbench API from DNS rebinding & cross-origin requests.

Defends against two real-world browser threats against loopback services:
  1. DNS Rebinding (`Host: attacker.com:8765` resolving to `127.0.0.1`): rejects any request
     whose Host header is not an explicit loopback host (`127.0.0.1`, `localhost`, `::1`, or
     Starlette/FastAPI `testserver`/`testclient`).
  2. Cross-Origin & Sandboxed-iframe `Origin: null` attacks: rejects `Origin: null` and any
     non-loopback `Origin` on `/api/*`, while allowing browser extension origins
     (`chrome-extension://`, `moz-extension://`) strictly on the minimal MV3 capture endpoints
     (health, batch ingest, related recall, and read-only browser capture config).
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver", "testclient"})
_RAW_MEMORY_LOOPBACK_PORTS = frozenset({8765, 8741})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_DISALLOWED_SIMPLE_CONTENT_TYPES = frozenset(
    {
        "text/plain",
        "application/x-www-form-urlencoded",
        "multipart/form-data",
    }
)
_MULTIPART_ALLOWED_PATH_RE = re.compile(r"^/api/vault/record/[^/]+/attach$")
_EXTENSION_ORIGIN_RE = re.compile(r"^(?:chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+)$", re.I)
# Minimal MV3 browser extension capability allowlist: (HTTP method, exact path).
# Explicitly excludes `/api/channels/browser/recent` (local_only history), `/api/vault/status`,
# `/api/vault/requests`, `DELETE /api/v2/events/{raw_id}`, and config write endpoints.
# `/api/v2/events/revoke` is further restricted in the handler to `source=="browser"` and
# `connector=="browser-mv3"` when called from an extension Origin. `/api/vault/grants/redeem`
# requires a paired browser extension (`Origin` + `X-RawMemory-Extension-Token`) or an
# authenticated owner session / passphrase header in addition to the single-use `grant_token`.
_EXTENSION_ALLOWED_ENDPOINTS: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/v2/health"),
        ("POST", "/api/v2/events/batch"),
        ("POST", "/api/v2/ai-chat/capture"),
        ("POST", "/api/v2/events/revoke"),
        ("POST", "/api/v2/browser/active-tab"),
        ("GET", "/api/v2/related"),
        ("POST", "/api/v2/related"),
        ("GET", "/api/channels/browser/config"),
        ("POST", "/api/vault/grants/redeem"),
        ("POST", "/api/vault/grants/pull"),
        ("POST", "/api/vault/grants/receipt"),
        ("POST", "/api/vault/extension/pair/start"),
        ("POST", "/api/vault/extension/pair/claim"),
        ("GET", "/api/vault/extension/pair/status"),
        ("POST", "/api/vault/extension/pair/status"),
    }
)
_EXTENSION_ALLOWED_PATHS: frozenset[str] = frozenset(p for _, p in _EXTENSION_ALLOWED_ENDPOINTS)


def _extract_host_and_port(raw_host: str) -> tuple[str, int | None] | None:
    """Parse an HTTP Host header into `(host, port)`. Returns `None` on malformed host/port."""
    h = raw_host.strip().lower()
    if not h:
        return ("", None)
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None
        host = h[1:end]
        rest = h[end + 1 :]
        if not rest:
            return (host, None)
        if not rest.startswith(":"):
            return None
        port_str = rest[1:]
        if not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None
    if ":" in h:
        if h.count(":") > 1:
            return None
        host, port_str = h.split(":", 1)
        if not port_str.isdigit():
            return None
        port = int(port_str)
        return (host, port) if 1 <= port <= 65535 else None
    return (h, None)


def _extract_host_only(raw_host: str) -> str:
    parsed = _extract_host_and_port(raw_host)
    return parsed[0] if parsed is not None else ""


def _is_loopback_origin(
    origin: str,
    *,
    host_name: str = "",
    host_port: int | None = None,
    scheme: str = "http",
    allowed_default_ports: frozenset[int] = _RAW_MEMORY_LOOPBACK_PORTS,
) -> bool:
    try:
        parsed = urlparse(origin)
        origin_port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        return False
    origin_host = (parsed.hostname or "").lower()
    if origin_host not in {"127.0.0.1", "localhost", "::1"}:
        return False
    effective_origin_port = origin_port if origin_port is not None else (443 if parsed.scheme == "https" else 80)
    if host_port is not None:
        return effective_origin_port == host_port or (
            host_port in allowed_default_ports and effective_origin_port in allowed_default_ports
        )
    if host_name in {"", "testserver", "testclient"}:
        return effective_origin_port in allowed_default_ports
    default_host_port = 443 if scheme == "https" else 80
    return effective_origin_port == default_host_port


def _is_disallowed_simple_content_type(method: str, path: str, raw_content_type: str) -> bool:
    if method not in _MUTATING_METHODS:
        return False
    media_type = raw_content_type.split(";", 1)[0].strip().lower()
    if media_type not in _DISALLOWED_SIMPLE_CONTENT_TYPES:
        return False
    return not (
        media_type == "multipart/form-data"
        and method == "POST"
        and _MULTIPART_ALLOWED_PATH_RE.fullmatch(path)
    )


class LocalhostSecurityMiddleware(BaseHTTPMiddleware):
    """Fail-closed Host, Origin, and Content-Type guard for localhost-only FastAPI services."""

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[override]
        raw_host = request.headers.get("host") or ""
        host_name = ""
        host_port: int | None = None
        if raw_host:
            parsed_host = _extract_host_and_port(raw_host)
            if parsed_host is None or parsed_host[0] not in _ALLOWED_HOSTS:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden Host header (localhost DNS rebinding protection)"},
                )
            host_name, host_port = parsed_host

        origin = request.headers.get("origin")
        path = request.url.path
        if path.startswith("/api/"):
            method = request.method.upper()
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if origin is not None:
                clean_origin = origin.strip()
                if clean_origin.lower() == "null":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden Origin: null on localhost API"},
                    )
                if _is_loopback_origin(
                    clean_origin,
                    host_name=host_name,
                    host_port=host_port,
                    scheme=request.url.scheme,
                ):
                    pass
                elif _EXTENSION_ORIGIN_RE.match(clean_origin):
                    if method == "OPTIONS":
                        req_method = (request.headers.get("access-control-request-method") or "").strip().upper()
                        if req_method:
                            if (req_method, path) not in _EXTENSION_ALLOWED_ENDPOINTS:
                                return JSONResponse(
                                    status_code=403,
                                    content={
                                        "detail": "Browser extension origin is restricted to minimal MV3 capture endpoints"
                                    },
                                )
                        elif path not in _EXTENSION_ALLOWED_PATHS:
                            return JSONResponse(
                                status_code=403,
                                content={
                                    "detail": "Browser extension origin is restricted to minimal MV3 capture endpoints"
                                },
                            )
                    elif (method, path) not in _EXTENSION_ALLOWED_ENDPOINTS:
                        return JSONResponse(
                            status_code=403,
                            content={
                                "detail": "Browser extension origin is restricted to minimal MV3 capture endpoints"
                            },
                        )
                else:
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden cross-origin request to localhost API"},
                    )
            elif sec_fetch_site == "cross-site":
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden cross-site request to localhost API"},
                )

            if _is_disallowed_simple_content_type(
                method,
                path,
                request.headers.get("content-type") or "",
            ):
                return JSONResponse(
                    status_code=415,
                    content={"detail": "Unsupported Content-Type on mutating localhost API endpoint"},
                )

        return await call_next(request)
