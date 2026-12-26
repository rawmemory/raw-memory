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


def _extract_host_only(raw_host: str) -> str:
    h = raw_host.strip().lower()
    if not h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        return h[1:end] if end != -1 else h
    if ":" in h:
        return h.rsplit(":", 1)[0]
    return h


def _is_loopback_origin(origin: str) -> bool:
    try:
        parsed = urlparse(origin)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


class LocalhostSecurityMiddleware(BaseHTTPMiddleware):
    """Fail-closed Host and Origin guard for localhost-only FastAPI services."""

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[override]
        raw_host = request.headers.get("host") or ""
        if raw_host:
            host = _extract_host_only(raw_host)
            if host not in _ALLOWED_HOSTS:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden Host header (localhost DNS rebinding protection)"},
                )

        origin = request.headers.get("origin")
        path = request.url.path
        if path.startswith("/api/"):
            sec_fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
            if origin is not None:
                clean_origin = origin.strip()
                if clean_origin.lower() == "null":
                    return JSONResponse(
                        status_code=403,
                        content={"detail": "Forbidden Origin: null on localhost API"},
                    )
                if _is_loopback_origin(clean_origin):
                    return await call_next(request)
                if _EXTENSION_ORIGIN_RE.match(clean_origin):
                    method = request.method.upper()
                    if method == "OPTIONS":
                        req_method = (request.headers.get("access-control-request-method") or "").strip().upper()
                        if req_method:
                            if (req_method, path) in _EXTENSION_ALLOWED_ENDPOINTS:
                                return await call_next(request)
                        elif path in _EXTENSION_ALLOWED_PATHS:
                            return await call_next(request)
                    elif (method, path) in _EXTENSION_ALLOWED_ENDPOINTS:
                        return await call_next(request)
                    return JSONResponse(
                        status_code=403,
                        content={
                            "detail": "Browser extension origin is restricted to minimal MV3 capture endpoints"
                        },
                    )
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden cross-origin request to localhost API"},
                )
            if sec_fetch_site == "cross-site":
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Forbidden cross-site request to localhost API"},
                )

        return await call_next(request)
