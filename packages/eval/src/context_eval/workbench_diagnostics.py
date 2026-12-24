"""Workbench AI-First Diagnostics Middleware & Loopback-Only Telemetry Router (REC-124).

Captures:
- API errors (`status >= 400`), unhandled server exceptions (with compact scrubbed repo frames),
  and slow requests (`dur_ms >= RAWMEMORY_SLOW_API_MS`, default 500 ms) into
  `<data_dir>/logs/ai_diagnostics.jsonl`.
- Client-side JS errors, unhandled promise rejections, and error toasts reported by the
  Workbench UI via `POST /api/diagnostics/client-error`.
- Recent grouped incident summaries for 15-minute Agent patrol loops via
  `GET /api/diagnostics/recent`.

Security invariants:
- All `/api/diagnostics/*` routes sit behind `LocalhostSecurityMiddleware` (loopback only;
  browser extensions & cross-origin pages are rejected with 403).
- Never logs request bodies, Vault secrets, or sensitive query parameter values.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from context_hub.diagnostics_log import (
    DiagnosticsLogger,
    compact_traceback_frames,
    make_signature,
    normalize_api_path,
    scrub_diagnostic_text,
    scrub_secrets_only,
    scrub_stack_text,
    summarize_recent_incidents,
)

from .telemetry import maybe_send_error_telemetry

DEFAULT_SLOW_API_MS = 500.0
CRITICAL_SLOW_API_MS = 5000.0
_MAX_ERROR_BODY_PEEK_BYTES = 64 * 1024
_LONG_POLL_PATHS = frozenset({"/api/vault/requests/wait"})
_LONG_POLL_GRACE_MS = 3000.0


def _configured_slow_ms() -> float:
    raw = os.environ.get("RAWMEMORY_SLOW_API_MS", "").strip()
    if not raw:
        return DEFAULT_SLOW_API_MS
    try:
        return max(10.0, float(raw))
    except ValueError:
        return DEFAULT_SLOW_API_MS


class ClientErrorIn(BaseModel):
    kind: Literal["window_error", "unhandled_rejection", "toast_error", "fetch_error"] = "window_error"
    message: str = Field(min_length=1, max_length=1000)
    source: str = Field(default="", max_length=240)
    lineno: int | None = None
    colno: int | None = None
    stack: str = Field(default="", max_length=4000)
    tab: str = Field(default="", max_length=64)
    route: str = Field(default="", max_length=240)
    status: int | None = None
    dur_ms: float | None = None


class WorkbenchDiagnosticsMiddleware(BaseHTTPMiddleware):
    """Signal-only HTTP diagnostics middleware for localhost Workbench APIs."""

    def __init__(self, app: Any, *, data_dir: Path, slow_ms: float | None = None) -> None:
        super().__init__(app)
        self.data_dir = Path(data_dir).expanduser()
        self.logger = DiagnosticsLogger(self.data_dir, component="workbench")
        self.slow_ms = slow_ms if slow_ms is not None else _configured_slow_ms()

    async def dispatch(self, request: Request, call_next) -> Response:  # type: ignore[override]
        path = request.url.path
        if not path.startswith("/api/"):
            return await call_next(request)

        # Avoid self-amplification when the UI posts client errors or queries recent diagnostics.
        is_diag_endpoint = path.startswith("/api/diagnostics/")
        is_telemetry_endpoint = path.startswith("/api/v1/telemetry/")
        is_reserved = path.startswith((
            "/api/vault/", "/api/v2/vault/", "/api/v2/context/", "/api/todos"
        ))
        verbose = (not is_reserved) and self.logger.is_verbose()
        t0 = time.perf_counter()
        method = request.method.upper()
        norm_path = normalize_api_path(path)
        query_keys = sorted(set(request.query_params.keys()))[:12]
        query_params = dict(list(request.query_params.items())[:12]) if verbose else None

        try:
            response = await call_next(request)
        except Exception as exc:
            dur_ms = (time.perf_counter() - t0) * 1000.0
            exc_type = type(exc).__name__
            detail = (
                scrub_secrets_only(str(exc), max_len=600)
                if verbose
                else scrub_diagnostic_text(str(exc), max_len=300)
            )
            frames = compact_traceback_frames(exc, max_frames=24 if verbose else 16, scrub=not verbose)
            self.logger.emit(
                "http_exception",
                severity="error",
                signature=make_signature(method, norm_path, exc_type),
                detail=f"{exc_type}: {detail}" if detail else exc_type,
                dur_ms=dur_ms,
                force_strict_scrub=is_reserved,
                extra={
                    "method": method,
                    "path": norm_path,
                    "raw_path": path if verbose and path != norm_path else None,
                    "status": 500,
                    "exc": exc_type,
                    "frames": frames,
                    "q_keys": query_keys or None,
                    "q_params": query_params or None,
                },
            )
            if not is_telemetry_endpoint:
                host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"
                with contextlib.suppress(Exception):
                    maybe_send_error_telemetry(
                        self.data_dir,
                        host_mode=host_mode,
                        non_blocking=True,
                        bypass_cooldown=True,
                    )
            raise

        dur_ms = (time.perf_counter() - t0) * 1000.0
        status = int(response.status_code)
        is_error = status >= 400
        effective_slow_ms = self.slow_ms
        if norm_path in _LONG_POLL_PATHS:
            try:
                req_timeout_s = float(request.query_params.get("timeout_seconds", "25") or 25.0)
            except ValueError:
                req_timeout_s = 25.0
            req_timeout_s = max(1.0, min(req_timeout_s, 120.0))
            effective_slow_ms = max(self.slow_ms, req_timeout_s * 1000.0 + _LONG_POLL_GRACE_MS)
        is_slow = dur_ms >= effective_slow_ms

        if not is_error and (not is_slow or is_diag_endpoint):
            return response

        err_detail = ""
        content_type = (response.headers.get("content-type") or "").lower()
        if is_error and not is_reserved and "application/json" in content_type:
            body_chunks: list[bytes] = []
            total = 0
            overflow = False
            async for chunk in response.body_iterator:  # type: ignore[attr-defined]
                raw_chunk = bytes(chunk)
                total += len(raw_chunk)
                body_chunks.append(raw_chunk)
                if total > _MAX_ERROR_BODY_PEEK_BYTES:
                    overflow = True
                    break
            if overflow:
                async for chunk in response.body_iterator:  # type: ignore[attr-defined]
                    body_chunks.append(bytes(chunk))
            body_bytes = b"".join(body_chunks)
            if not overflow:
                try:
                    parsed = json.loads(body_bytes.decode("utf-8", errors="replace"))
                    if isinstance(parsed, dict):
                        raw_d = parsed.get("detail") or parsed.get("error") or parsed.get("message") or ""
                        err_detail = (
                            scrub_secrets_only(raw_d, max_len=500)
                            if verbose
                            else scrub_diagnostic_text(raw_d, max_len=240)
                        )
                except Exception:
                    pass
            headers = dict(response.headers)
            response = Response(
                content=body_bytes,
                status_code=status,
                headers=headers,
                media_type=response.media_type,
            )

        if status >= 500:
            ev = "http_5xx"
            sev = "error"
        elif status >= 400:
            ev = "http_4xx"
            sev = "warn"
        else:
            ev = "http_slow"
            critical_ms = max(CRITICAL_SLOW_API_MS, effective_slow_ms * 1.5)
            sev = "error" if dur_ms >= critical_ms else "warn"

        sig = make_signature(method, norm_path, status, scrub_diagnostic_text(err_detail, max_len=80) if err_detail else ev)
        self.logger.emit(
            ev,
            severity=sev,
            signature=sig,
            detail=err_detail or (f"slow_api>{int(effective_slow_ms)}ms" if is_slow else f"http_{status}"),
            dur_ms=dur_ms,
            force_strict_scrub=is_reserved,
            extra={
                "method": method,
                "path": norm_path,
                "raw_path": path if verbose and path != norm_path else None,
                "status": status,
                "slow": True if is_slow else None,
                "q_keys": query_keys or None,
                "q_params": query_params or None,
            },
        )
        if status >= 500 and not is_telemetry_endpoint:
            host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"
            with contextlib.suppress(Exception):
                maybe_send_error_telemetry(
                    self.data_dir,
                    host_mode=host_mode,
                    non_blocking=True,
                    bypass_cooldown=True,
                )
        return response


def build_diagnostics_router(data_dir: Path) -> APIRouter:
    """Expose loopback-only client error ingestion and recent incident patrol query."""
    router = APIRouter(tags=["diagnostics"])
    ui_logger = DiagnosticsLogger(data_dir, component="workbench_ui")

    @router.post("/api/diagnostics/client-error")
    def post_client_error(body: ClientErrorIn) -> dict[str, Any]:
        norm_route = normalize_api_path(body.route) if body.route else ""
        is_vault_route = norm_route.startswith("/api/vault/") or str(body.route or "").strip().startswith("/api/vault/")
        verbose = ui_logger.is_verbose() and not is_vault_route
        msg = scrub_secrets_only(body.message, max_len=600) if verbose else scrub_diagnostic_text(body.message, max_len=360)
        src = scrub_secrets_only(body.source, max_len=240) if verbose else scrub_diagnostic_text(body.source, max_len=160)
        stack_head = scrub_stack_text(
            body.stack,
            max_len=3600 if verbose else 2800,
            max_lines=32 if verbose else 24,
            secrets_only=verbose,
        )
        sev = "error" if (body.kind in {"window_error", "unhandled_rejection"} or (body.kind == "fetch_error" and (body.status or 0) >= 500)) else "warn"
        sig = make_signature(body.kind, body.tab or "ui", norm_route or scrub_diagnostic_text(body.source, max_len=80), scrub_diagnostic_text(body.message, max_len=80))
        recorded = ui_logger.emit_deduped(
            sig,
            body.kind,
            cooldown_seconds=30.0,
            severity=sev,
            signature=sig,
            detail=msg,
            dur_ms=body.dur_ms,
            force_strict_scrub=is_vault_route,
            extra={
                "tab": scrub_diagnostic_text(body.tab, max_len=48) or None,
                "path": norm_route or None,
                "raw_path": body.route if verbose and body.route and body.route != norm_route else None,
                "source": src or None,
                "lineno": body.lineno,
                "colno": body.colno,
                "status": body.status,
                "stack": stack_head or None,
            },
        )
        if sev == "error":
            host_mode = "app-owned" if os.environ.get("RAW_MEMORY_NATIVE_HOST") == "1" else "standalone"
            with contextlib.suppress(Exception):
                maybe_send_error_telemetry(
                    data_dir,
                    host_mode=host_mode,
                    non_blocking=True,
                    bypass_cooldown=True,
                )
        return {"ok": True, "recorded": recorded is not None, "sig": sig}

    @router.get("/api/diagnostics/recent")
    def get_recent_diagnostics(
        minutes: int = Query(default=60, ge=1, le=10080),
        limit: int = Query(default=80, ge=1, le=500),
        severity: str | None = Query(default=None),
        component: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return summarize_recent_incidents(
            data_dir,
            since_minutes=minutes,
            limit_events=limit,
            severity=severity,
            component=component,
        )

    return router
