"""Tests for REC-295: opt-in scrubbed bug/crash stack auto-reporting, dual sub-toggles & UX redo."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import re
import socketserver
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_collectors.cli import make_watch_tick_logger
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_eval import telemetry as tel_mod
from context_eval.telemetry import (
    DEFAULT_TELEMETRY_ERRORS_URL,
    MAX_ERROR_PAYLOAD_BYTES,
    MAX_ERRORS_PER_BATCH,
    MAX_UNIQUE_SIGNATURES_PER_DAY,
    build_error_telemetry_payload,
    collect_scrubbed_error_candidates,
    load_telemetry_config,
    load_telemetry_error_ledger,
    maybe_send_daily_telemetry,
    maybe_send_error_telemetry,
    resolve_telemetry_errors_url,
    telemetry_config_path,
    telemetry_error_ledger_path,
    update_telemetry_config,
)
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.diagnostics_log import DIAGNOSTICS_CONFIG_FILENAME, DiagnosticsLogger
from context_hub.mcp_server import build_mcp_server
from context_hub.store import HubStore


class _MockTelemetryEdgeServer:
    """Loopback HTTP server capturing both `/api/telemetry/daily` and `/api/telemetry/errors`."""

    def __init__(self, *, status_code: int = 200) -> None:
        self.daily: list[dict[str, Any]] = []
        self.errors: list[dict[str, Any]] = []
        self.raw_error_bodies: list[bytes] = []
        self.status_code = status_code
        self._lock = threading.Lock()
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _MockTelemetryEdgeServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                parsed = json.loads(raw.decode("utf-8", errors="replace"))
                with parent._lock:
                    if self.path.endswith("/errors"):
                        parent.errors.append(parsed)
                        parent.raw_error_bodies.append(raw)
                    else:
                        parent.daily.append(parsed)
                body = json.dumps({"ok": 200 <= parent.status_code < 300}).encode("utf-8")
                self.send_response(parent.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        socketserver.TCPServer.allow_reuse_address = True
        self._server = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{int(self._server.server_address[1])}"

    @property
    def daily_url(self) -> str:
        return f"{self.base_url}/api/telemetry/daily"

    @property
    def errors_url(self) -> str:
        return f"{self.base_url}/api/telemetry/errors"

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def _write_sample_ips(reports_dir: Path, *, user_path: str = "/Users/alice/src/AppState.swift") -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    header = json.dumps({
        "app_name": "RawMemoryApp",
        "timestamp": "2026-12-20 15:00:00 +0800",
        "app_version": "0.5.0b8",
    })
    body = json.dumps({
        "captureTime": "2026-12-20 15:00:00 +0800",
        "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
        "termination": {"namespace": "SIGNAL", "indicator": "Segmentation fault: 11"},
        "faultingThread": 0,
        "usedImages": [{"name": "RawMemoryApp"}],
        "threads": [{
            "frames": [{
                "imageIndex": 0,
                "symbol": "WorkbenchWebView.Coordinator.reload()",
                "sourceFile": user_path,
                "sourceLine": 211,
            }]
        }],
    })
    path = reports_dir / "RawMemoryApp-2026-12-20-150000.ips"
    path.write_text(header + "\n" + body, encoding="utf-8")
    return path


def test_fail_closed_zero_outbound_for_disabled_dnt_pytest_and_corrupt(tmp_path: Path, monkeypatch) -> None:
    hub_dir = tmp_path / "hub_closed"
    hub_dir.mkdir()
    crash_dir = tmp_path / "crashes"
    _write_sample_ips(crash_dir)
    DiagnosticsLogger(hub_dir, component="workbench").emit(
        "http_exception",
        severity="error",
        detail="ValueError: failed",
        extra={"path": "/api/test", "status": 500, "exc": "ValueError", "frames": ["context_eval/workbench.py:12:f"]},
    )

    with _MockTelemetryEdgeServer() as srv:
        # 1. Fresh install -> 0 outbound for BOTH daily and errors
        assert maybe_send_daily_telemetry(hub_dir, non_blocking=False, endpoint_url=srv.daily_url) is False
        assert maybe_send_error_telemetry(
            hub_dir, non_blocking=False, endpoint_url=srv.errors_url, crash_reports_dir=crash_dir
        ) is False
        assert srv.daily == [] and srv.errors == []

        # 2. Malformed config & ledger fail closed with .corrupt-* backups
        telemetry_config_path(hub_dir).write_text("{corrupt", encoding="utf-8")
        telemetry_error_ledger_path(hub_dir).write_text("{corrupt-ledger", encoding="utf-8")
        cfg = load_telemetry_config(hub_dir)
        assert cfg["enabled"] is False
        assert cfg["usage_stats"] is False
        assert cfg["auto_error_reports"] is False
        assert list(hub_dir.glob("telemetry_config.json.corrupt-*"))
        ledger = load_telemetry_error_ledger(hub_dir)
        assert ledger["sent_today"] == 0
        assert list(hub_dir.glob("telemetry_error_ledger.json.corrupt-*"))

        # 3. Enable ONLY usage_stats (auto_error_reports=False) -> daily sends, errors stay silent
        update_telemetry_config(hub_dir, enabled=True, usage_stats=True, auto_error_reports=False)
        assert maybe_send_daily_telemetry(hub_dir, non_blocking=False, endpoint_url=srv.daily_url) is True
        assert maybe_send_error_telemetry(
            hub_dir, non_blocking=False, force=True, endpoint_url=srv.errors_url, crash_reports_dir=crash_dir
        ) is False
        assert len(srv.daily) == 1
        assert srv.errors == []

        # 4. Flip sub-toggles: usage_stats=False, auto_error_reports=True -> errors send, daily stays silent
        update_telemetry_config(hub_dir, usage_stats=False, auto_error_reports=True)
        assert maybe_send_daily_telemetry(hub_dir, non_blocking=False, force=True, endpoint_url=srv.daily_url) is False
        assert maybe_send_error_telemetry(
            hub_dir, non_blocking=False, force=True, endpoint_url=srv.errors_url, crash_reports_dir=crash_dir
        ) is True
        assert len(srv.daily) == 1
        assert len(srv.errors) == 1

        # 5. DO_NOT_TRACK=1 hard-blocks both
        monkeypatch.setenv("DO_NOT_TRACK", "1")
        update_telemetry_config(hub_dir, usage_stats=True, auto_error_reports=True, reset_id=True)
        assert maybe_send_daily_telemetry(hub_dir, non_blocking=False, force=True, endpoint_url=srv.daily_url) is False
        assert maybe_send_error_telemetry(
            hub_dir, non_blocking=False, force=True, endpoint_url=srv.errors_url, crash_reports_dir=crash_dir
        ) is False
        assert len(srv.daily) == 1 and len(srv.errors) == 1
        monkeypatch.delenv("DO_NOT_TRACK", raising=False)

        # 6. RAWMEMORY_TELEMETRY_DISABLED=1 hard-blocks both
        monkeypatch.setenv("RAWMEMORY_TELEMETRY_DISABLED", "1")
        assert maybe_send_daily_telemetry(hub_dir, non_blocking=False, force=True, endpoint_url=srv.daily_url) is False
        assert maybe_send_error_telemetry(
            hub_dir, non_blocking=False, force=True, endpoint_url=srv.errors_url, crash_reports_dir=crash_dir
        ) is False
        assert len(srv.daily) == 1 and len(srv.errors) == 1
        monkeypatch.delenv("RAWMEMORY_TELEMETRY_DISABLED", raising=False)

    # 7. PYTEST_CURRENT_TEST without explicit endpoint NEVER hits network
    monkeypatch.delenv("RAWMEMORY_TELEMETRY_URL", raising=False)
    monkeypatch.delenv("RAWMEMORY_TELEMETRY_ERRORS_URL", raising=False)
    called = {"n": 0}
    monkeypatch.setattr(tel_mod, "_post_telemetry_json", lambda *_a, **_kw: (called.__setitem__("n", called["n"] + 1) or (True, "http_200")))
    assert maybe_send_daily_telemetry(hub_dir, non_blocking=False, force=True) is False
    assert maybe_send_error_telemetry(hub_dir, non_blocking=False, force=True, crash_reports_dir=crash_dir) is False
    assert called["n"] == 0


def test_errors_url_sibling_derivation_and_backward_compat_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("RAWMEMORY_TELEMETRY_URL", raising=False)
    monkeypatch.delenv("RAWMEMORY_TELEMETRY_ERRORS_URL", raising=False)
    assert resolve_telemetry_errors_url() == DEFAULT_TELEMETRY_ERRORS_URL

    monkeypatch.setenv("RAWMEMORY_TELEMETRY_URL", "http://127.0.0.1:9999/api/telemetry/daily")
    assert resolve_telemetry_errors_url() == "http://127.0.0.1:9999/api/telemetry/errors"

    monkeypatch.setenv("RAWMEMORY_TELEMETRY_ERRORS_URL", "http://127.0.0.1:8888/custom/errors")
    assert resolve_telemetry_errors_url() == "http://127.0.0.1:8888/custom/errors"

    # Legacy REC-269 opted-in config (without sub-toggle keys) defaults both sub-toggles to True
    legacy_id = str(uuid.uuid4())
    telemetry_config_path(tmp_path).write_text(
        json.dumps({"enabled": True, "decided": True, "install_id": legacy_id}),
        encoding="utf-8",
    )
    loaded = load_telemetry_config(tmp_path)
    assert loaded["enabled"] is True
    assert loaded["usage_stats"] is True
    assert loaded["auto_error_reports"] is True


def test_all_error_sources_wire_contract_dedup_caps_backoff_and_reset(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_all_sources"
    store = HubStore(hub_dir)
    crash_dir = tmp_path / "crashes"
    _write_sample_ips(crash_dir)

    # 1. Collector error (with frames)
    class _BrokenCollector:
        name = "browser"
        source = "browser"

        def doctor(self) -> dict[str, Any]:
            return {"ok": True}

        def sync(self, sink: Any, checkpoints: Any) -> Any:
            raise ValueError("corrupt sqlite header in browser store")

    col_rep = run_collector(_BrokenCollector(), DirectHubSink(store), HubCheckpointStore(store))
    make_watch_tick_logger(hub_dir)([col_rep])

    # 2. MCP tool exception (with frames)
    mcp = build_mcp_server(store, profile="lite")
    orig_rem = store.remember_from_agent

    def _boom_mcp(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("mcp lock timeout")

    store.remember_from_agent = _boom_mcp  # type: ignore[method-assign]
    try:
        with contextlib.suppress(RuntimeError):
            mcp._tool_manager.get_tool("remember").fn(title="t", body="b", quote="q")
    finally:
        store.remember_from_agent = orig_rem  # type: ignore[method-assign]

    # 3. AutoDream error
    DiagnosticsLogger(hub_dir, component="autodream").emit(
        "autodream_runtime_error",
        severity="error",
        detail="RuntimeError: dream runner exited with code 2",
        extra={
            "path": "autodream/runtime_error",
            "exc": "RuntimeError",
            "frames": ["context_hub/dream_runner.py:4959:run_daily_dream"],
        },
    )

    # 4. Backend HTTP 500 + Frontend client-error + Native webview_process_terminated
    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)

    @app.get("/api/test-boom-500")
    def _boom_500() -> dict[str, Any]:
        raise KeyError("missing_cache_slot")

    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/api/test-boom-500", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 500

    # Localhost security guard on /api/v1/telemetry/client-error
    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert client.post(
        "/api/v1/telemetry/client-error",
        json={"component": "frontend", "event": "js_uncaught_error", "message": "x"},
        headers={"Origin": ext_origin},
    ).status_code == 403

    r_fe = client.post(
        "/api/v1/telemetry/client-error",
        json={
            "component": "frontend",
            "event": "js_uncaught_error",
            "severity": "error",
            "error_type": "TypeError",
            "message": "TypeError: Cannot read properties of undefined (reading 'items')",
            "route": "/#memory",
            "stack": "TypeError: boom\n    at renderAtlas (http://127.0.0.1:8765/assets/memory_atlas.js:120:9)",
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_fe.status_code == 200
    assert r_fe.json()["queued_for_upload"] is False  # still disabled!

    r_nat = client.post(
        "/api/v1/telemetry/client-error",
        json={
            "component": "native",
            "event": "webview_process_terminated",
            "severity": "critical",
            "error_type": "WKWebViewProcessTerminated",
            "message": "WKWebView WebContent process terminated unexpectedly",
            "route": "native/webview",
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_nat.status_code == 200

    # Opt-in & send via mock server
    cfg = update_telemetry_config(hub_dir, enabled=True)
    with _MockTelemetryEdgeServer() as srv:
        assert maybe_send_error_telemetry(
            hub_dir,
            host_mode="app-owned",
            non_blocking=False,
            endpoint_url=srv.errors_url,
            crash_reports_dir=crash_dir,
        ) is True
        assert len(srv.errors) == 1
        assert len(srv.raw_error_bodies[0]) <= MAX_ERROR_PAYLOAD_BYTES

        payload = srv.errors[0]
        assert payload["schema"] == "rm-telemetry-error/v1"
        assert payload["install_id"] == cfg["install_id"]
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", payload["day"])
        assert payload["host_mode"] == "app-owned"
        errs = payload["errors"]
        assert len(errs) >= 6

        events_seen = {e["event"] for e in errs}
        comps_seen = {e["component"] for e in errs}
        assert {"http_500", "js_uncaught_error", "collector_error", "mcp_error", "dream_error", "macos_crash", "webview_process_terminated"}.issubset(events_seen)
        assert {"workbench", "frontend", "collector", "mcp", "dream", "native"}.issubset(comps_seen)

        for item in errs:
            assert re.match(r"^[0-9a-f]{12,32}$", item["signature"])
            assert item["severity"] in {"error", "critical"}
            assert len(item["message"]) <= 300
            assert len(item["route"]) <= 120
            assert len(item["stack"]) <= 2400
            assert item["count"] >= 1
            assert item["first_seen_ts"].endswith("Z")
            assert item["last_seen_ts"].endswith("Z")

        # 24h dedup: calling again immediately sends 0 new batches
        assert maybe_send_error_telemetry(
            hub_dir,
            host_mode="app-owned",
            non_blocking=False,
            endpoint_url=srv.errors_url,
            crash_reports_dir=crash_dir,
        ) is False
        assert len(srv.errors) == 1

        # Status endpoint reports errors_sent_today & real error_preview
        st = client.get("/api/v1/telemetry/status?preview=1", headers={"Origin": "http://127.0.0.1:8765"}).json()
        assert st["errors_sent_today"] == len(errs)
        assert st["last_error_sent_at_ms"] > 0
        assert st["last_error_status"] == "http_200"
        assert st["usage_stats"] is True
        assert st["auto_error_reports"] is True
        assert st["effective_error_reports_enabled"] is True
        assert st["preview"]["schema"] == "rm-telemetry/v1"
        assert st["error_preview"]["schema"] == "rm-telemetry-error/v1"
        assert st["error_preview_is_sample"] is False

        # reset_id rotates install_id AND clears dedup ledger so errors can send under new ID
        rotated = update_telemetry_config(hub_dir, reset_id=True)
        assert rotated["install_id"] != cfg["install_id"]
        assert load_telemetry_error_ledger(hub_dir)["signatures"] == {}
        assert maybe_send_error_telemetry(
            hub_dir,
            host_mode="app-owned",
            non_blocking=False,
            endpoint_url=srv.errors_url,
            crash_reports_dir=crash_dir,
        ) is True
        assert len(srv.errors) == 2
        assert srv.errors[1]["install_id"] == rotated["install_id"]


def test_batch_cap_daily_cap_payload_16k_cap_and_silent_backoff(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_caps"
    hub_dir.mkdir()
    update_telemetry_config(hub_dir, enabled=True)

    diag = DiagnosticsLogger(hub_dir, component="workbench")
    # Emit 25 distinct signatures with large stacks
    big_frames = [f"context_eval/workbench.py:{100 + j}:frame_handler_segment_{j}" for j in range(18)]
    for i in range(25):
        diag.emit(
            "http_exception",
            severity="error",
            signature=f"sig_{i}",
            detail=f"ValueError: distinct_failure_case_{i} " + ("detail_" * 30),
            extra={"path": f"/api/v1/case_{i}", "status": 500, "exc": "ValueError", "frames": big_frames},
        )

    # Verify single payload builder strictly caps <= 10 items and <= 16,384 bytes
    cands = collect_scrubbed_error_candidates(hub_dir)
    assert len(cands) == 25
    huge_payload = build_error_telemetry_payload(hub_dir, cands)
    assert len(huge_payload["errors"]) <= MAX_ERRORS_PER_BATCH
    assert len(json.dumps(huge_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_ERROR_PAYLOAD_BYTES

    # Send repeatedly -> daily cap stops at MAX_UNIQUE_SIGNATURES_PER_DAY (20)
    with _MockTelemetryEdgeServer() as srv:
        total_sent = 0
        for _ in range(5):
            ok = maybe_send_error_telemetry(hub_dir, non_blocking=False, endpoint_url=srv.errors_url)
            if not ok:
                break
        for batch in srv.errors:
            assert len(batch["errors"]) <= MAX_ERRORS_PER_BATCH
            total_sent += len(batch["errors"])
        for raw_b in srv.raw_error_bodies:
            assert len(raw_b) <= MAX_ERROR_PAYLOAD_BYTES
        assert total_sent == MAX_UNIQUE_SIGNATURES_PER_DAY
        assert load_telemetry_error_ledger(hub_dir)["sent_today"] == MAX_UNIQUE_SIGNATURES_PER_DAY

    # Silent backoff on offline / 503 failure
    backoff_dir = tmp_path / "hub_backoff"
    backoff_dir.mkdir()
    update_telemetry_config(backoff_dir, enabled=True)
    DiagnosticsLogger(backoff_dir, component="workbench").emit(
        "http_exception", severity="error", detail="RuntimeError: boom", extra={"path": "/api/x", "status": 500}
    )
    with _MockTelemetryEdgeServer(status_code=503) as failing_srv:
        assert maybe_send_error_telemetry(backoff_dir, non_blocking=False, endpoint_url=failing_srv.errors_url) is False
        assert len(failing_srv.errors) == 1
        led = load_telemetry_error_ledger(backoff_dir)
        assert led["consecutive_failures"] == 1
        assert led["backoff_until_ms"] > int(time.time() * 1000)
        # Immediate non-forced retry respects silent backoff -> 0 extra POSTs
        assert maybe_send_error_telemetry(backoff_dir, non_blocking=False, endpoint_url=failing_srv.errors_url) is False
        assert len(failing_srv.errors) == 1


_VOLATILE_TELEMETRY_METADATA_KEYS = frozenset({
    "install_id",
    "signature",
    "ts",
    "ts_ms",
    "first_seen_ts",
    "last_seen_ts",
    "last_sent_at_ms",
    "last_error_sent_at_ms",
    "day",
    "install_cohort_day",
    "last_sent_day",
})


def _strip_volatile_telemetry_metadata(obj: Any) -> Any:
    """Recursively remove volatile timestamp/hash/UUID metadata keys before short-digit substring checks."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if k in _VOLATILE_TELEMETRY_METADATA_KEYS:
                continue
            if k in {"preview_json", "error_preview_json"} and isinstance(v, str) and v.strip():
                cleaned[k] = _strip_volatile_telemetry_metadata(json.loads(v))
            else:
                cleaned[k] = _strip_volatile_telemetry_metadata(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_volatile_telemetry_metadata(item) for item in obj]
    return obj


def test_adversarial_privacy_redaction_even_under_local_verbose(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_adversarial"
    hub_dir.mkdir()
    # Explicitly turn ON local_verbose=True! Outbound error telemetry MUST STILL scrub 100%!
    (hub_dir / DIAGNOSTICS_CONFIG_FILENAME).write_text(json.dumps({"local_verbose": True}), encoding="utf-8")
    # Seed an installed third-party plugin folder
    (hub_dir / "plugins" / "my_private_im_plugin").mkdir(parents=True)

    diag = DiagnosticsLogger(hub_dir, component="workbench")
    # Emit twice so count=2 deterministically places this rich adversarial record inside
    # `error_preview.errors` (top-2 slice) regardless of 1-second timestamp boundaries.
    for _ in range(2):
        diag.emit(
            "http_exception",
            severity="error",
            detail=(
                "RuntimeError reading /Users/alice/Documents/diary.md /home/bob/key.txt C:\\Users\\carol\\id.txt "
                "owner=alice.private@example.com sk-proj-secret1234567890abcdef ghp_1234567890abcdefghij "
                "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk12345 "
                "password=SuperSecret99 password=\"MyTopSecret99\" secret='PrivateValue123' cvv=842 "
                '{"password": "JsonPassword77", "api_key": "raw-key-value-abc", "token": "JsonTok88", "query": "my private diary"} '
                "ip=203.0.113.42 https://private.corp.example/doc?tok=xyz "
                'query="my private salary negotiation notes" '
                '"This is a very long personal memory diary sentence that must never leave the device at all"'
            ),
            extra={
                "path": "/api/v1/memory/mem_9999",
                "raw_path": "/api/v1/memory/mem_9999?q=my_medical_diagnosis",
                "q_params": {"q": "my_medical_diagnosis"},
                "status": 500,
                "exc": "RuntimeError",
                "frames": [
                    "/Users/alice/code/plugins/my_private_im_plugin/sync.py:88:pull",
                    "context_eval/workbench.py:102:handle",
                ],
            },
        )
    # Vault error with sensitive fields
    diag.emit(
        "http_5xx",
        severity="error",
        detail="Vault decrypt error card_number=4111222233334444 holder=Alice Smith",
        extra={
            "path": "/api/vault/items/vrec_deadbeef",
            "raw_path": "/api/vault/items/vrec_deadbeef?reveal=1",
            "status": 500,
            "exc": "VaultError",
            "stack": (
                "VaultError: failed card_number=4111222233334444 holder=Alice Smith\n"
                "context_vault/store.py:210:decrypt_record"
            ),
        },
    )
    # Third-party collector error
    DiagnosticsLogger(hub_dir, component="collectors").emit(
        "collector_error",
        severity="error",
        detail="chat.my_private_im_plugin failed syncing /Users/alice/private.db",
        extra={
            "collector": "my_private_im_plugin",
            "source": "chat.my_private_im_plugin",
            "frames": ["/Users/alice/plugins/my_private_im_plugin/driver.py:44:sync"],
        },
    )

    update_telemetry_config(hub_dir, enabled=True)
    with _MockTelemetryEdgeServer() as srv:
        assert maybe_send_error_telemetry(hub_dir, non_blocking=False, endpoint_url=srv.errors_url) is True
        assert len(srv.errors) == 1
        outbound_obj = srv.errors[0]
        dumped = json.dumps(outbound_obj, ensure_ascii=False)

    # Also inspect GET /api/v1/telemetry/status?preview=1
    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
    status_obj = client.get(
        "/api/v1/telemetry/status?preview=1",
        headers={"Origin": "http://127.0.0.1:8765"},
    ).json()
    status_dumped = json.dumps(status_obj, ensure_ascii=False)

    forbidden_literals = (
        "/Users/alice",
        "/home/bob",
        "C:\\Users\\carol",
        "alice.private@example.com",
        "sk-proj-secret1234567890abcdef",
        "ghp_1234567890abcdefghij",
        "eyJhbGciOiJIUzI1NiJ9",
        "SuperSecret99",
        "MyTopSecret99",
        "PrivateValue123",
        "JsonPassword77",
        "raw-key-value-abc",
        "JsonTok88",
        "my private diary",
        "cvv=842",
        "203.0.113.42",
        "private.corp.example",
        "raw_path",
        "q_params",
        "my_medical_diagnosis",
        "salary negotiation",
        "very long personal memory diary",
        "4111222233334444",
        "Alice Smith",
        "vrec_deadbeef",
        "my_private_im_plugin",
    )
    for blob_name, blob, raw_obj in (
        ("outbound_error_payload", dumped, outbound_obj),
        ("status_preview", status_dumped, status_obj),
    ):
        for secret in forbidden_literals:
            assert secret not in blob, f"Privacy leak in {blob_name}: found forbidden literal {secret!r}"
        # Strip volatile timestamp/hash/UUID metadata before scanning for the 3-digit CVV
        # so random UUIDs, epoch-ms timestamps, or SHA-256 signatures containing "842" never flake.
        stable_blob = json.dumps(_strip_volatile_telemetry_metadata(raw_obj), ensure_ascii=False)
        assert "842" not in stable_blob, f"Privacy leak in {blob_name}: found raw CVV digits '842'"

    # Explicitly verify the redacted CVV marker is present in both outbound and preview surfaces
    assert any("cvv=<REDACTED>" in str(err.get("message") or "") for err in outbound_obj["errors"])
    assert any(
        "cvv=<REDACTED>" in str(err.get("message") or "")
        for err in status_obj["error_preview"]["errors"]
    )
    assert "cvv=<REDACTED>" in status_obj["error_preview_json"]

    # Verify benign JS/JSON syntax prose (`unexpected token: EOF`) is preserved intact while secrets are redacted
    from context_eval.telemetry import scrub_error_telemetry_text

    assert scrub_error_telemetry_text("SyntaxError: unexpected token: EOF") == "SyntaxError: unexpected token: EOF"


def test_client_error_rate_limit_and_native_swift_hook_guards(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_rl"
    HubStore(hub_dir)
    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))

    # Rate limit triggers 429 cleanly after 30 reqs/min
    statuses = []
    for i in range(32):
        r = client.post(
            "/api/v1/telemetry/client-error",
            json={"component": "frontend", "event": "js_uncaught_error", "message": f"err {i}"},
            headers={"Origin": "http://127.0.0.1:8765"},
        )
        statuses.append(r.status_code)
    assert statuses[:30] == [200] * 30
    assert 429 in statuses[30:]

    # Native Swift hook contract guards
    repo_root = Path(__file__).resolve().parents[1]
    crash_swift = (repo_root / "native/RawMemoryApp/Sources/RawMemoryApp/CrashAndFeedbackManager.swift").read_text(encoding="utf-8")
    wb_swift = (repo_root / "native/RawMemoryApp/Sources/RawMemoryApp/WorkbenchWebView.swift").read_text(encoding="utf-8")
    eng_swift = (repo_root / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift").read_text(encoding="utf-8")
    assert "isAutoErrorTelemetryOptedIn()" in crash_swift
    assert "reportNativeErrorToLocalTelemetry(" in crash_swift
    assert "/api/v1/telemetry/client-error" in crash_swift
    assert "connectionProxyDictionary = [:]" in crash_swift
    assert '"already_recorded": alreadyRecorded' in crash_swift
    assert "webview_process_terminated" in wb_swift
    assert "alreadyRecorded: true" in wb_swift
    assert "alreadyRecorded: true" in eng_swift


def test_single_write_no_split_signatures_and_pytest_host_crash_isolation(tmp_path: Path, monkeypatch) -> None:
    """1 frontend error + 1 webview crash + 1 collectors crash must produce exactly 3 candidates with count == 1."""
    hub_dir = tmp_path / "hub_single_write"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    client = TestClient(app)

    # Ensure host ~/Library/Logs/DiagnosticReports is NEVER scanned when crash_reports_dir is None under pytest
    host_called = {"n": 0}
    monkeypatch.setattr(
        tel_mod,
        "collect_recent_macos_crash_reports",
        lambda *_a, **_kw: (host_called.__setitem__("n", host_called["n"] + 1) or []),
    )

    # 1. Opted-in frontend error hits ONLY /api/v1/telemetry/client-error (already_recorded=False)
    r1 = client.post(
        "/api/v1/telemetry/client-error",
        json={
            "component": "frontend",
            "event": "js_uncaught_error",
            "severity": "error",
            "error_type": "TypeError",
            "message": "TypeError: single frontend failure",
            "route": "/#today",
            "stack": "TypeError: x\n    at render (http://127.0.0.1:8765/assets/core.js:10:2)",
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r1.status_code == 200 and r1.json()["recorded"] is True

    # 2. Native WebView termination: local CrashAndFeedbackManager.recordEvent + already_recorded=True handoff
    DiagnosticsLogger(hub_dir, component="macos_app").emit(
        "webview_process_terminated",
        severity="error",
        detail="WKWebView WebContent process terminated unexpectedly",
        extra={"path": "native/webview", "exc": "WKWebViewProcessTerminated", "crit": True},
    )
    r2 = client.post(
        "/api/v1/telemetry/client-error",
        json={
            "component": "native",
            "event": "webview_process_terminated",
            "severity": "critical",
            "error_type": "WKWebViewProcessTerminated",
            "message": "WKWebView WebContent process terminated unexpectedly",
            "route": "native/webview",
            "already_recorded": True,
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r2.status_code == 200 and r2.json()["recorded"] is False

    # 3. Native collectors circuit-open: local recordEvent + already_recorded=True handoff
    DiagnosticsLogger(hub_dir, component="macos_app").emit(
        "macos_crash",
        severity="error",
        detail="collectors exited unexpectedly (status=1, reason=1); circuit breaker open",
        extra={"path": "native/collectors_supervisor", "exc": "CollectorsCircuitOpen", "crit": True},
    )
    r3 = client.post(
        "/api/v1/telemetry/client-error",
        json={
            "component": "native",
            "event": "macos_crash",
            "severity": "critical",
            "error_type": "CollectorsCircuitOpen",
            "message": "collectors exited unexpectedly (status=1, reason=1); circuit breaker open",
            "route": "native/collectors_supervisor",
            "already_recorded": True,
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r3.status_code == 200 and r3.json()["recorded"] is False

    cands = collect_scrubbed_error_candidates(hub_dir)
    assert host_called["n"] == 0, "pytest must not scan host ~/Library/Logs/DiagnosticReports when crash_reports_dir is None"
    assert len(cands) == 3, f"expected 3 candidates (no split signatures), got {len(cands)}: {cands}"
    assert all(c["count"] == 1 for c in cands), f"expected count == 1 for every single error, got {[c['count'] for c in cands]}"
    assert {(c["component"], c["event"], c["error_type"], c["route"]) for c in cands} == {
        ("frontend", "js_uncaught_error", "TypeError", "/"),
        ("native", "webview_process_terminated", "WKWebViewProcessTerminated", "native/webview"),
        ("native", "macos_crash", "CollectorsCircuitOpen", "native/collectors_supervisor"),
    }


def test_rec295_modal_onboarding_and_frontend_error_listener_jsdom(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    jsdom_dir = repo_root / "extensions" / "browser" / "node_modules"
    if not (jsdom_dir / "jsdom").is_dir():
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=repo_root, text=True, capture_output=True, check=True, timeout=5,
        )
        jsdom_dir = Path(common.stdout.strip()).parent / "extensions" / "browser" / "node_modules"
    assert (jsdom_dir / "jsdom").is_dir()

    html = _render_workbench_html()
    html_path = tmp_path / "wb_rec295.html"
    html_path.write_text(html, encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[1], 'utf8');
const errs = [];
const configPosts = [];
const clientErrPosts = [];
const diagErrPosts = [];
const telState = {
  ok: true,
  enabled: false,
  configured_enabled: false,
  usage_stats: false,
  auto_error_reports: false,
  effective_usage_stats_enabled: false,
  effective_error_reports_enabled: false,
  decided: false,
  env_disabled: false,
  should_show_upgrade_invite: true,
  install_id: "",
  last_sent_day: "",
  errors_sent_today: 0,
  preview_json: JSON.stringify({ schema: "rm-telemetry/v1", events_today: 12 }, null, 2),
  error_preview_json: JSON.stringify({ schema: "rm-telemetry-error/v1", errors: [{ event: "http_500", stack: "context_eval/workbench.py:10:f" }] }, null, 2),
  error_preview_is_sample: true,
};
const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.fetch = async (url, init) => {
      const u = String(url);
      if (u.includes('/api/v1/telemetry/client-error')) {
        clientErrPosts.push(JSON.parse(init.body || '{}'));
        return { ok: true, status: 200, json: async () => ({ ok: true, recorded: true, queued_for_upload: true }) };
      }
      if (u.includes('/api/diagnostics/client-error')) {
        diagErrPosts.push(JSON.parse(init.body || '{}'));
        return { ok: true, status: 200, json: async () => ({ ok: true, recorded: true }) };
      }
      if (u.includes('/api/v1/telemetry/config')) {
        const body = JSON.parse(init.body || '{}');
        configPosts.push(body);
        if (win.__failTelemetry) return { ok: false, status: 503, json: async () => ({ ok: false }) };
        if (typeof body.enabled === 'boolean') {
          telState.enabled = body.enabled;
          telState.configured_enabled = body.enabled;
          telState.usage_stats = body.enabled ? (body.usage_stats !== false) : false;
          telState.auto_error_reports = body.enabled ? (body.auto_error_reports !== false) : false;
          telState.install_id = body.enabled ? '11111111-1111-4111-8111-111111111111' : '';
        }
        if (typeof body.usage_stats === 'boolean' && telState.configured_enabled) {
          telState.usage_stats = body.usage_stats;
        }
        if (typeof body.auto_error_reports === 'boolean' && telState.configured_enabled) {
          telState.auto_error_reports = body.auto_error_reports;
        }
        if (body.reset_id && telState.configured_enabled) {
          telState.install_id = '22222222-2222-4222-8222-222222222222';
        }
        telState.effective_usage_stats_enabled = telState.enabled && telState.usage_stats;
        telState.effective_error_reports_enabled = telState.enabled && telState.auto_error_reports;
        return { ok: true, status: 200, json: async () => ({ ...telState }) };
      }
      if (u.includes('/api/v1/telemetry/status')) {
        return { ok: true, status: 200, json: async () => ({ ...telState }) };
      }
      if (u.includes('/api/v1/onboarding/state')) {
        return { ok: true, status: 200, json: async () => ({ ok: true, completed: false, dismissed: false, current_step: 4, should_auto_show: false, summary: { total_events: 0, active_memories: 0, skills_count: 5 } }) };
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, items: [], clients: [], channels: [], memories: [] }) };
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;

  // 1. Modal title drops narrow "(匿名统计)"
  const titleText = doc.getElementById('telemetryModalTitle').textContent.trim();
  if (titleText !== '用户体验改进计划') throw new Error('unexpected modal title: ' + titleText);

  // 2. Frontend error listener MUST NOT post to /api/v1/telemetry/client-error while disabled
  w.eval('STATE.telemetry = ' + JSON.stringify(telState) + ';');
  w.dispatchEvent(new w.ErrorEvent('error', { message: 'TypeError: disabled probe', filename: 'core.js', lineno: 10 }));
  const rejDisabled = new w.Event('unhandledrejection');
  rejDisabled.reason = new w.Error('DisabledRejectionError: noop');
  w.dispatchEvent(rejDisabled);
  await new Promise((r) => setTimeout(r, 20));
  if (clientErrPosts.length !== 0) throw new Error('sent client error while disabled!');

  // 3. Disabled modal: collapsed preview by default + correct primary/secondary CTAs
  await w.openTelemetryModal();
  if (w.eval('TELEMETRY_UI.showPreview') !== false) throw new Error('showPreview must default false');
  if (doc.querySelector('[data-testid="telemetry-preview-json"]')) throw new Error('preview should be collapsed initially');
  const joinBtn = doc.querySelector('[data-testid="telemetry-join-btn"]');
  const declineBtn = doc.querySelector('[data-testid="telemetry-decline-btn"]');
  if (!joinBtn || !joinBtn.textContent.includes('加入体验改进计划')) throw new Error('missing join primary CTA');
  if (!declineBtn || !declineBtn.textContent.includes('暂不参与')) throw new Error('missing decline secondary CTA');

  // 4. Expand preview & switch grouped tabs (usage <-> error)
  doc.querySelector('[data-testid="telemetry-toggle-preview"]').click();
  const usagePre = doc.querySelector('[data-testid="telemetry-preview-json"]');
  if (!usagePre || !usagePre.textContent.includes('rm-telemetry/v1')) throw new Error('usage sample missing');
  doc.querySelector('[data-testid="telemetry-preview-tab-error"]').click();
  const errPre = doc.querySelector('[data-testid="telemetry-error-preview-json"]');
  if (!errPre || !errPre.textContent.includes('rm-telemetry-error/v1')) throw new Error('error stack sample missing');

  // 5. Click Join (re-query after preview toggle re-rendered DOM) -> saves enabled+usage_stats+auto_error_reports and closes modal
  doc.querySelector('[data-testid="telemetry-join-btn"]').click();
  await new Promise((r) => setTimeout(r, 30));
  if (!configPosts.some((p) => p.enabled === true && p.usage_stats === true && p.auto_error_reports === true)) {
    throw new Error('join did not enable both sub-toggles');
  }
  if (!doc.getElementById('telemetryModal').classList.contains('hidden')) {
    throw new Error('modal should close after joining');
  }

  // 6. Frontend error + unhandledrejection listeners NOW post scrubbed errors ONLY to /api/v1/telemetry/client-error (no 2x diag double-post!)
  const diagCountBefore = diagErrPosts.length;
  w.dispatchEvent(new w.ErrorEvent('error', {
    message: 'ReferenceError: boom for /Users/alice/secret.js alice@example.com',
    filename: 'http://127.0.0.1:8765/assets/core.js?token=abc',
    lineno: 42,
  }));
  const rejEnabled = new w.Event('unhandledrejection');
  rejEnabled.reason = new w.Error('SyntaxError: bad payload sk-proj-secret1234567890abcdef');
  w.dispatchEvent(rejEnabled);
  await new Promise((r) => setTimeout(r, 30));
  if (clientErrPosts.length !== 2) throw new Error('expected 2 telemetry client-error posts when opted in, got ' + clientErrPosts.length);
  if (diagErrPosts.length !== diagCountBefore) throw new Error('opted-in frontend error double-posted to /api/diagnostics/client-error!');
  if (clientErrPosts[0].message.includes('/Users/alice') || clientErrPosts[0].message.includes('alice@example.com')) {
    throw new Error('client error payload leaked PII before send');
  }
  if (clientErrPosts[1].event !== 'js_unhandled_rejection' || clientErrPosts[1].message.includes('sk-proj-secret')) {
    throw new Error('unhandledrejection payload invalid or leaked token');
  }

  // 7. Re-open modal in enabled state: dual sub-toggles, reset ID, leave, done button
  await w.openTelemetryModal();
  if (!doc.querySelector('[data-testid="telemetry-modal-enabled"]')) throw new Error('expected enabled modal view');
  const swUsage = doc.querySelector('[data-testid="telemetry-toggle-usage"]');
  const swErr = doc.querySelector('[data-testid="telemetry-toggle-error-reports"]');
  const resetBtn = doc.querySelector('[data-testid="telemetry-reset-id-btn"]');
  const leaveBtn = doc.querySelector('[data-testid="telemetry-leave-btn"]');
  const doneBtn = doc.querySelector('[data-testid="telemetry-done-btn"]');
  if (!swUsage || !swErr || !resetBtn || !leaveBtn || !doneBtn) throw new Error('missing enabled controls');
  swErr.click();
  await new Promise((r) => setTimeout(r, 25));
  if (!configPosts.some((p) => p.auto_error_reports === false)) throw new Error('error reports sub-toggle failed');
  doc.querySelector('[data-testid="telemetry-reset-id-btn"]').click();
  await new Promise((r) => setTimeout(r, 25));
  if (!configPosts.some((p) => p.reset_id === true)) throw new Error('reset_id failed');
  w.closeTelemetryModal();

  // 8. Onboarding Step 4 card: never pre-checked & mentions both usage stats and bug/crash stacks
  w.eval('ONBOARDING_STATE.telemetryChoice = null;');
  telState.decided = false;
  telState.enabled = false;
  telState.configured_enabled = false;
  await w.openOnboardingOverlay(4);
  const card = doc.querySelector('[data-testid="onboarding-telemetry-card"]');
  if (!card) throw new Error('missing onboarding telemetry card');
  if (!['脱敏错误报告', '崩溃时的调用栈', '匿名使用统计', '默认关闭'].every(s => card.textContent.includes(s))) {
    throw new Error('onboarding card copy missing dual capabilities');
  }
  if (card.textContent.includes('纯离线')) throw new Error('declining telemetry does not disable hosted agents');
  const yesBtn = card.querySelector('[data-choice="yes"]');
  if (yesBtn.classList.contains('md-btn--filled')) throw new Error('onboarding telemetry must NEVER be pre-checked');

  // A saved, partial choice must survive reopening and completing the wizard.
  w.closeOnboardingOverlay();
  Object.assign(telState, {decided:true, configured_enabled:true, enabled:true,
    usage_stats:true, auto_error_reports:false, env_disabled:false});
  const beforePosts = configPosts.length;
  const reopen = async () => {
    await w.openOnboardingOverlay(4);
    await new Promise((r)=>setTimeout(r,40));
  };
  const getOb = (sel) => doc.querySelector('#onboardingOverlay ' + sel);
  await reopen();
  if (!getOb('[data-testid="onboarding-telemetry-card"]').textContent.includes('目前仅发送使用统计'))
    throw new Error('Mixed telemetry configuration should be visible');
  await w.finishOnboardingFlow();
  if (configPosts.length !== beforePosts || telState.auto_error_reports)
    throw new Error('Reopening onboarding silently opted into crash reports');

  await reopen();
  const preview = getOb('[data-ob-action="toggle-telemetry-preview"]');
  preview.click();
  if (getOb('[data-ob-action="toggle-telemetry-preview"]').getAttribute('aria-expanded') !== 'true')
    throw new Error('Unannounced telemetry preview');
  const pickNo = () => {
    const no = getOb('[data-choice="no"]');
    no.focus();
    no.click();
    if (doc.activeElement !== getOb('[data-choice="no"]') || doc.activeElement.getAttribute('aria-pressed') !== 'true')
      throw new Error('Declining telemetry lost the selected button or keyboard focus');
  };
  pickNo();
  w.closeOnboardingOverlay();
  await reopen();
  await w.finishOnboardingFlow();
  if (configPosts.length !== beforePosts) throw new Error('Discarded opt-out replayed on reopen');

  await reopen();
  pickNo();
  w.__failTelemetry = true;
  await w.finishOnboardingFlow();
  if (!getOb('[data-testid="onboarding-telemetry-card"] [role="alert"]'))
    throw new Error('Failed write should leave wizard open and explain the error');
  w.__failTelemetry = false;
  await Promise.all([w.finishOnboardingFlow(), w.finishOnboardingFlow()]);
  if (configPosts.length !== beforePosts + 2 || telState.configured_enabled || telState.auto_error_reports)
    throw new Error('Retry must apply the choice once');
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    res = subprocess.run(
        ["node", "-e", script, str(html_path)],
        env={**os.environ, "NODE_PATH": str(jsdom_dir)},
        capture_output=True,
        text=True,
        timeout=25.0,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "OK" in res.stdout


def test_error_telemetry_async_opt_out_race_never_resurrects_state(tmp_path: Path) -> None:
    """Opting out while an error-report POST is in flight must never resurrect enabled state or ledger."""
    req_arrived = threading.Event()
    allow_reply = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            req_arrived.set()
            allow_reply.wait(timeout=3.0)
            body = json.dumps({"ok": True, "accepted": 1}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.TCPServer(("127.0.0.1", 0), SlowHandler)
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    try:
        url = f"http://127.0.0.1:{int(srv.server_address[1])}/api/telemetry/errors"
        DiagnosticsLogger(tmp_path, component="workbench").emit(
            "http_exception",
            severity="error",
            detail="RuntimeError: race test",
            extra={"path": "/api/race", "status": 500, "exc": "RuntimeError"},
        )
        update_telemetry_config(tmp_path, enabled=True)
        assert maybe_send_error_telemetry(tmp_path, non_blocking=True, force=True, endpoint_url=url) is True
        assert req_arrived.wait(timeout=3.0)

        off = update_telemetry_config(tmp_path, enabled=False)
        assert off["enabled"] is False
        assert off["auto_error_reports"] is False
        assert off["install_id"] == ""

        allow_reply.set()
        key = str(tmp_path.resolve())
        for _ in range(60):
            if key not in tel_mod._ERROR_IN_FLIGHT_KEYS:
                break
            time.sleep(0.05)

        final_cfg = load_telemetry_config(tmp_path)
        assert final_cfg["enabled"] is False
        assert final_cfg["auto_error_reports"] is False
        assert final_cfg["install_id"] == ""
        assert final_cfg["last_error_sent_at_ms"] == 0
        assert not telemetry_error_ledger_path(tmp_path).exists()
    finally:
        allow_reply.set()
        srv.shutdown()
        srv.server_close()

