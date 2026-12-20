"""Tests for REC-269 opt-in privacy-compliant anonymous telemetry (client, API, MCP counter & UI)."""

from __future__ import annotations

import http.server
import json
import socketserver
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_eval.telemetry import (
    build_daily_telemetry_payload,
    load_telemetry_config,
    maybe_send_daily_telemetry,
    telemetry_config_path,
    update_telemetry_config,
)
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.diagnostics_log import DiagnosticsLogger
from context_hub.mcp_server import build_mcp_server
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


class _MockTelemetryServer:
    def __init__(self) -> None:
        self.received: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> _MockTelemetryServer:
        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                with parent._lock:
                    parent.received.append(json.loads(raw))
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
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
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{int(self._server.server_address[1])}/api/telemetry/daily"

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


def test_telemetry_fail_closed_defaults_corrupt_backup_and_dnt_guard(tmp_path: Path, monkeypatch) -> None:
    # 1. Brand new install is disabled and NEVER sends anything
    with _MockTelemetryServer() as srv:
        assert maybe_send_daily_telemetry(tmp_path, non_blocking=False, endpoint_url=srv.url) is False
        assert srv.received == []

    # 2. Malformed telemetry_config.json fails closed to enabled=False with .corrupt-* backup
    cfg_path = telemetry_config_path(tmp_path)
    cfg_path.write_text("{broken json", encoding="utf-8")
    loaded = load_telemetry_config(tmp_path)
    assert loaded["enabled"] is False
    assert list(tmp_path.glob("telemetry_config.json.corrupt-*"))

    # 3. Opt-in generates random UUIDv4 and sends once per day; second send same day is skipped
    with _MockTelemetryServer() as srv:
        cfg = update_telemetry_config(tmp_path, enabled=True)
        assert cfg["enabled"] is True
        assert uuid.UUID(cfg["install_id"]).version == 4

        assert maybe_send_daily_telemetry(tmp_path, non_blocking=False, endpoint_url=srv.url) is True
        assert len(srv.received) == 1
        assert srv.received[0]["schema"] == "rm-telemetry/v1"
        assert srv.received[0]["install_id"] == cfg["install_id"]

        # Same day again -> skipped (at most 1 POST/day)
        assert maybe_send_daily_telemetry(tmp_path, non_blocking=False, endpoint_url=srv.url) is False
        assert len(srv.received) == 1

        # Rotating random ID generates a fresh UUIDv4
        rotated = update_telemetry_config(tmp_path, reset_id=True)
        assert rotated["install_id"] != cfg["install_id"]
        assert uuid.UUID(rotated["install_id"]).version == 4

        # DO_NOT_TRACK=1 hard-blocks sending even when enabled & force=True
        monkeypatch.setenv("DO_NOT_TRACK", "1")
        assert maybe_send_daily_telemetry(tmp_path, non_blocking=False, force=True, endpoint_url=srv.url) is False
        assert len(srv.received) == 1


def test_telemetry_payload_allowlist_mcp_counters_and_api_security(tmp_path: Path, monkeypatch) -> None:
    hub_dir = tmp_path / "hub_tel"
    store = HubStore(hub_dir)
    now = now_ms()
    # Seed private events with sensitive prose & third-party-like source name
    store.ingest_event(
        RawEventIn(
            source="chat.custom_private",
            kind="message",
            t_start=now,
            t_end=now,
            actor="self",
            project="SecretProjectAlpha",
            privacy={"tier": "local_only"},
            content={"title": "Top Secret", "text": "alice@example.com /Users/alice/secret.txt"},
            provenance={"connector": "custom", "source_id": "s1"},
        )
    )
    DiagnosticsLogger(hub_dir, component="workbench").emit("http_5xx", severity="error", detail="boom")

    # Exercise MCP tool call -> increments anonymous integer counter without storing query text
    mcp = build_mcp_server(store, profile="lite")
    recall_tool = mcp._tool_manager.get_tool("recall")
    assert recall_tool is not None
    recall_tool.fn(query="super private secret query")

    monkeypatch.setattr(
        "context_eval.telemetry.get_agents_connect_status",
        lambda *_a, **_kw: {"clients": [{"id": "claude_code", "connected": True}, {"id": "codex", "connected": True}]},
    )

    payload = build_daily_telemetry_payload(hub_dir, host_mode="app-owned", preview=True)
    dumped = json.dumps(payload, ensure_ascii=False)
    assert payload["events_today"] == 1
    assert payload["mcp_recalls_today"] == 1
    assert payload["error_count_today"] == 1
    assert payload["active_sources"] == ["connector"]  # never leaks raw third-party source name
    assert payload["connected_agent_kinds"] == ["claude_code", "codex"]
    for forbidden in ("SecretProjectAlpha", "alice@example.com", "/Users/alice", "super private", "custom_private"):
        assert forbidden not in dumped

    # API routes enforce loopback security & support status/preview/toggle/reset
    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
    ext_origin = "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    assert client.get("/api/v1/telemetry/status", headers={"Origin": ext_origin}).status_code == 403
    assert client.post("/api/v1/telemetry/config", json={"enabled": True}, headers={"Origin": ext_origin}).status_code == 403

    st0 = client.get("/api/v1/telemetry/status", headers={"Origin": "http://127.0.0.1:8765"}).json()
    assert st0["ok"] is True
    assert st0["enabled"] is False
    assert "rm-telemetry/v1" in st0["preview_json"]

    st1 = client.post(
        "/api/v1/telemetry/config",
        json={"enabled": True},
        headers={"Origin": "http://127.0.0.1:8765"},
    ).json()
    assert st1["enabled"] is True
    assert uuid.UUID(st1["install_id"]).version == 4

    st2 = client.post(
        "/api/v1/telemetry/config",
        json={"enabled": False},
        headers={"Origin": "http://127.0.0.1:8765"},
    ).json()
    assert st2["enabled"] is False
    assert st2["install_id"] == ""


def test_telemetry_modal_and_onboarding_step4_jsdom(tmp_path: Path) -> None:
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
    html_path = tmp_path / "wb_tel.html"
    html_path.write_text(html, encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const html = fs.readFileSync(process.argv[1], 'utf8');
const errs = [];
const posted = [];
const telPayload = {
  ok: true,
  enabled: false,
  configured_enabled: false,
  decided: false,
  env_disabled: false,
  should_show_upgrade_invite: true,
  install_id: "",
  last_sent_day: "",
  preview_json: JSON.stringify({ schema: "rm-telemetry/v1", events_today: 7 }, null, 2),
};
const dom = new JSDOM(html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => errs.push(String(e.message || e)));
    win.addEventListener('unhandledrejection', (e) => errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.fetch = async (url, init) => {
      const u = String(url);
      if (u.includes('/api/v1/telemetry/config')) {
        const body = JSON.parse(init.body || '{}');
        posted.push(body);
        telPayload.enabled = Boolean(body.enabled);
        telPayload.configured_enabled = Boolean(body.enabled);
        return { ok: true, status: 200, json: async () => ({ ...telPayload }) };
      }
      if (u.includes('/api/v1/telemetry/status')) {
        return { ok: true, status: 200, json: async () => ({ ...telPayload }) };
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
  await w.openTelemetryModal();
  if (w.document.querySelector('[data-testid="telemetry-preview-json"]')) {
    throw new Error('telemetry preview JSON should start collapsed by default');
  }
  const toggleBtn = w.document.querySelector('[data-testid="telemetry-toggle-preview"]');
  if (!toggleBtn) throw new Error('missing telemetry preview toggle button');
  toggleBtn.click();
  const pre = w.document.querySelector('[data-testid="telemetry-preview-json"]');
  if (!pre || !pre.textContent.includes('rm-telemetry/v1')) throw new Error('missing telemetry preview JSON');
  w.closeTelemetryModal();
  await w.openOnboardingOverlay(4);
  const card = w.document.querySelector('[data-testid="onboarding-telemetry-card"]');
  if (!card) throw new Error('missing onboarding telemetry card');
  const yesBtn = card.querySelector('[data-choice="yes"]');
  yesBtn.click();
  await w.finishOnboardingFlow();
  if (!posted.some((p) => p.enabled === true)) throw new Error('onboarding choice was not persisted');
  if (errs.length) throw new Error('JS errors: ' + errs.join('; '));
  console.log('OK');
})().catch((e) => { console.error(e); process.exit(1); });
"""
    res = subprocess.run(
        ["node", "-e", script, str(html_path)],
        env={**dict(__import__("os").environ), "NODE_PATH": str(jsdom_dir)},
        capture_output=True,
        text=True,
        timeout=20.0,
    )
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert "OK" in res.stdout


def test_telemetry_async_opt_out_race_never_resurrects_config(tmp_path: Path) -> None:
    """Opting out while a daily POST is in flight must never resurrect enabled=True."""
    req_arrived = threading.Event()
    allow_reply = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            req_arrived.set()
            allow_reply.wait(timeout=3.0)
            body = json.dumps({"ok": True}).encode("utf-8")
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
        url = f"http://127.0.0.1:{int(srv.server_address[1])}/api/telemetry/daily"
        update_telemetry_config(tmp_path, enabled=True)
        assert maybe_send_daily_telemetry(tmp_path, non_blocking=True, force=True, endpoint_url=url) is True
        assert req_arrived.wait(timeout=3.0)

        # User opts out while POST is mid-flight
        off = update_telemetry_config(tmp_path, enabled=False)
        assert off["enabled"] is False
        assert off["install_id"] == ""

        # Let background POST finish and wait briefly for worker exit
        allow_reply.set()
        from context_eval import telemetry as tel_mod

        key = str(tmp_path.resolve())
        for _ in range(60):
            if key not in tel_mod._IN_FLIGHT_KEYS:
                break
            __import__("time").sleep(0.05)

        final_cfg = load_telemetry_config(tmp_path)
        assert final_cfg["enabled"] is False
        assert final_cfg["install_id"] == ""
        assert final_cfg["last_sent_day"] == ""
    finally:
        allow_reply.set()
        srv.shutdown()
        srv.server_close()


def test_telemetry_source_agent_normalization_preview_flag_and_corrupt_throttle(
    tmp_path: Path, monkeypatch
) -> None:
    hub_dir = tmp_path / "hub_norm"
    store = HubStore(hub_dir)
    now = now_ms()
    for idx, src in enumerate(("voice", "notes.obsidian", "calendar.local", "notes.apple")):
        store.ingest_event(
            RawEventIn(
                source=src,
                kind="item",
                t_start=now,
                t_end=now,
                actor="self",
                privacy={"tier": "local_only"},
                content={"title": "t", "text": "body"},
                provenance={"connector": "test", "source_id": f"s{idx}"},
            )
        )
    monkeypatch.setattr(
        "context_eval.telemetry.get_agents_connect_status",
        lambda *_a, **_kw: {"clients": [{"id": "zed", "connected": True}]},
    )
    payload = build_daily_telemetry_payload(hub_dir, host_mode="standalone", preview=True, store=store)
    assert payload["active_sources"] == ["audio", "calendar", "notes", "obsidian"]
    assert payload["connected_agent_kinds"] == ["zed"]

    # preview=0 skips heavy build_daily_telemetry_payload
    called = {"n": 0}
    orig_build = __import__("context_eval.telemetry", fromlist=["build_daily_telemetry_payload"]).build_daily_telemetry_payload

    def _counting_build(*a: Any, **kw: Any) -> dict[str, Any]:
        called["n"] += 1
        return orig_build(*a, **kw)

    monkeypatch.setattr("context_eval.telemetry.build_daily_telemetry_payload", _counting_build)
    client = TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False))
    lite = client.get("/api/v1/telemetry/status?preview=0", headers={"Origin": "http://127.0.0.1:8765"}).json()
    assert lite["ok"] is True
    assert lite["preview_payload"] is None
    assert lite["preview_json"] == ""
    assert called["n"] == 0

    full = client.get("/api/v1/telemetry/status?preview=1", headers={"Origin": "http://127.0.0.1:8765"}).json()
    assert full["preview_payload"]["schema"] == "rm-telemetry/v1"
    assert called["n"] == 1

    # Corrupt telemetry_config.json polled repeatedly in non-blocking mode only produces 1 backup inside cooldown
    bad_dir = tmp_path / "corrupt_throttle"
    bad_dir.mkdir()
    telemetry_config_path(bad_dir).write_text("{corrupt", encoding="utf-8")
    for _ in range(5):
        assert maybe_send_daily_telemetry(bad_dir, non_blocking=True, endpoint_url="http://127.0.0.1:9/noop") is False
    assert len(list(bad_dir.glob("telemetry_config.json.corrupt-*"))) == 1
