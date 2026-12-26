"""Regression tests for REC-250: loopback HTTP proxy bypass across collectors/service/plugins
and fail-closed WAL freshness for BrowserCollector.
"""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from context_collectors.browser import (
    BrowserHistoryCollector,
    BrowserProfileSource,
    _db_freshness_signature,
)
from context_collectors.runtime import (
    DirectHubSink,
    HttpHubSink,
    HubCheckpointStore,
    is_loopback_url,
    open_loopback_aware,
    run_collector,
)
from context_collectors.service import _probe_workbench_health
from context_collectors.window import WindowFocusCollector, fetch_activitywatch_window_samples
from context_eval.plugin_manager import PluginManager
from context_hub.models import RawEventIn
from context_hub.store import HubStore

_CHROMIUM_EPOCH_OFFSET_MS = 11_644_473_600_000


class _LoopbackServer:
    def __init__(self) -> None:
        self.received_paths: list[str] = []
        self.received_payloads: list[dict[str, Any]] = []
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                parent.received_paths.append(self.path)
                if self.path == "/redirect-external":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/steal")
                    self.end_headers()
                    return
                if self.path == "/redirect-other-port":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/steal-auth")
                    self.end_headers()
                    return
                if self.path == "/api/v2/health":
                    body = {"status": "ok", "version": "test", "device_bound_supported": True}
                elif self.path == "/api/0/info":
                    body = {"hostname": "localhost"}
                elif self.path == "/api/0/buckets/":
                    body = {"aw-watcher-window_local": {"type": "currentwindow"}}
                elif self.path.startswith("/api/0/buckets/aw-watcher-window_local/events"):
                    body = [
                        {
                            "timestamp": "2026-12-14T04:30:00Z",
                            "duration": 15.0,
                            "data": {"app": "Code", "title": "main.py"},
                        }
                    ]
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_POST(self) -> None:  # noqa: N802
                parent.received_paths.append(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                parent.received_payloads.append(payload)
                count = len(payload.get("events") or [])
                encoded = json.dumps({"created": count, "existing": 0}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _LoopbackServer:
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def test_is_loopback_url_handles_ipv4_ipv6_localhost_and_rejects_spoofs() -> None:
    for ok_url in (
        "http://127.0.0.1:8765/api/v2/health",
        "http://127.0.0.42:8765/api/v2/events/batch",
        "http://localhost:8765/api/v2/health",
        "http://LOCALHOST.:8765/api/v2/health",
        "http://[::1]:8765/api/v2/health",
        "http://[::1%lo0]:8765/api/v2/health",
        "http://[::1%25lo0]:8765/api/v2/health",
        "http://[::ffff:127.0.0.1]:8765/api/v2/health",
        "https://127.0.0.1:8766/health",
    ):
        assert is_loopback_url(ok_url), f"Expected loopback for {ok_url}"

    for non_loopback in (
        "https://example.com/api",
        "http://127.0.0.1.nip.io:8765/api/v2/health",
        "http://127.0.0.1.:8765/api/v2/health",
        "http://localhost..:8765/api/v2/health",
        "http://sub.localhost:8765/api/v2/health",
        "http://192.168.1.10:8765/api/v2/health",
        "file://localhost/etc/passwd",
        "ftp://127.0.0.1/pub",
        "//localhost:8765/api",
        "http://[::1/bad",
        "http://[::1%]:8765/api",
        "http://[::1%a%b]:8765/api",
        "not-a-url",
    ):
        assert not is_loopback_url(non_loopback), f"Expected non-loopback for {non_loopback}"


def test_loopback_http_calls_bypass_broken_env_proxies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Poison every proxy env var to an unreachable dead port to verify loopback bypasses proxies.
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    with _LoopbackServer() as srv:
        # 1. Service health probe
        health = _probe_workbench_health(srv.port)
        assert health["reachable"] is True
        assert health["status"] == 200

        # 2. HttpHubSink batch ingest
        sink = HttpHubSink(srv.base_url, spool_dir=tmp_path / "spool", timeout_seconds=3.0)
        ev = RawEventIn(
            source="notes.manual",
            kind="note",
            t_start=int(time.time() * 1000),
            t_end=int(time.time() * 1000),
            actor="self",
            content={"title": "Proxy test", "text": "Loopback bypass works"},
            provenance={"connector": "test", "source_id": "proxy-test-1"},
        )
        receipt = sink.emit_batch("test", [ev])
        assert receipt["created"] == 1
        assert receipt["spooled"] == 0

        # 3. WindowCollector ActivityWatch info & samples
        wc = WindowFocusCollector(activitywatch_url=srv.base_url)
        assert wc._activitywatch_available() is True
        samples = fetch_activitywatch_window_samples(base_url=srv.base_url, timeout=3.0)
        assert len(samples) == 1
        assert samples[0].app_name == "Code"

        # 4. Scaffolded community plugin `scripts/sync.py` also bypasses broken env proxies
        scaffold_dir = tmp_path / "scaffold"
        PluginManager.scaffold_plugin(
            scaffold_dir,
            plugin_id="com.example.loopback-demo",
            name="Loopback Demo",
            source_namespace="demo.loopback",
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(scaffold_dir / "scripts" / "sync.py"),
                "--endpoint",
                f"{srv.base_url}/api/v2/events/batch",
            ],
            env={**os.environ, "RAW_MEMORY_CONFORMANCE_FIXTURE": "1"},
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        out = json.loads(proc.stdout)
        assert out["status"] == "ok"
        assert out["ingest"]["created"] >= 1

        # 5. Loopback opener refuses off-loopback redirects and cross-origin Authorization redirects.
        with pytest.raises(urllib.error.HTTPError, match="Refusing non-loopback redirect"):
            open_loopback_aware(f"{srv.base_url}/redirect-external", timeout=3.0)
        auth_req = urllib.request.Request(
            f"{srv.base_url}/redirect-other-port",
            headers={"Authorization": "Bearer secret-owner-token"},
        )
        with pytest.raises(urllib.error.HTTPError, match="Refusing cross-origin Authorization redirect"):
            open_loopback_aware(auth_req, timeout=3.0)

        # 6. Scaffolded plugin keeps system proxy for non-loopback endpoints:
        # pointing HTTP_PROXY at srv.base_url must route the external request through the proxy.
        proxy_env = {
            **os.environ,
            "HTTP_PROXY": srv.base_url,
            "http_proxy": srv.base_url,
            "RAW_MEMORY_CONFORMANCE_FIXTURE": "1",
        }
        proc_ext = subprocess.run(
            [
                sys.executable,
                str(scaffold_dir / "scripts" / "sync.py"),
                "--endpoint",
                "http://example.invalid/api/v2/events/batch",
            ],
            env=proxy_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert proc_ext.returncode == 0, (proc_ext.stdout, proc_ext.stderr)
        assert "http://example.invalid/api/v2/events/batch" in srv.received_paths

    # Non-loopback URLs still delegate to standard urllib.request.urlopen (preserving system proxy support).
    seen_non_loopback: list[str] = []

    def _fake_urlopen(req_or_url: Any, timeout: float = 10.0) -> Any:
        seen_non_loopback.append(
            req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
        )
        return "delegated"

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    assert open_loopback_aware("https://example.com/feed", timeout=2.0) == "delegated"
    assert seen_non_loopback == ["https://example.com/feed"]


def _unix_ms_to_chromium_us(ms: int) -> int:
    return (ms + _CHROMIUM_EPOCH_OFFSET_MS) * 1000


def test_browser_wal_freshness_handles_empty_wal_and_fails_closed_without_re_emitting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "History"
    now_ms = int(time.time() * 1000)
    t1 = now_ms - 60_000
    t2 = now_ms - 30_000

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER)"
    )
    conn.execute(
        "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER)"
    )
    conn.execute(
        "INSERT INTO urls VALUES (1, 'https://docs.example.org/guide', 'Engineering Guide', 2, ?)",
        (_unix_ms_to_chromium_us(t1) + 456,),
    )
    conn.execute(
        "INSERT INTO visits VALUES (1, 1, ?, 20000000, 0)",
        (_unix_ms_to_chromium_us(t1) + 456,),
    )
    conn.commit()
    conn.close()

    wal_path = Path(f"{db_path}-wal")
    wal_path.write_bytes(b"")

    src = BrowserProfileSource(
        browser="chrome",
        engine="chromium",
        profile="Default",
        db_path=db_path,
    )
    col = BrowserHistoryCollector(sources=[src], since_days=7.0, data_dir=tmp_path / "cfg_dir")
    store = HubStore(tmp_path / "hub_browser")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    # Pass 1: 0-byte -wal is ignored, visit 1 (with sub-ms +456us) ingested cleanly.
    rep1 = run_collector(col, sink, cps)
    assert rep1.status == "ok"
    assert rep1.created == 1

    # Pass 2: unchanged -> fast O(1) skip.
    rep2 = run_collector(col, sink, cps)
    assert rep2.status == "ok"
    assert rep2.sources_unchanged == 1

    # Simulate unreadable -wal sidecar: doctor stays readable=True, sync fails closed (never skips),
    # and sub-ms precision prevents re-emitting visit 1!
    real_stat = os.stat

    def _deny_wal(target: Any, *args: Any, **kwargs: Any) -> Any:
        if str(target) == str(wal_path):
            raise PermissionError("simulated browser wal stat error")
        return real_stat(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", _deny_wal)
    assert _db_freshness_signature(db_path) is None
    doc = col.doctor()
    assert doc["available"] is True
    assert doc["profiles"][0]["readable"] is True

    rep3 = run_collector(col, sink, cps)
    assert rep3.status == "ok"
    assert rep3.sources_unchanged == 0
    assert rep3.events_emitted == 0

    # Add a 2nd visit (with sub-ms +789us) while -wal stat fails: ingested ONCE, no re-emission on next tick.
    conn2 = sqlite3.connect(db_path)
    conn2.execute(
        "INSERT INTO urls VALUES (2, 'https://docs.example.org/wal', 'WAL Architecture', 1, ?)",
        (_unix_ms_to_chromium_us(t2) + 789,),
    )
    conn2.execute(
        "INSERT INTO visits VALUES (2, 2, ?, 25000000, 0)",
        (_unix_ms_to_chromium_us(t2) + 789,),
    )
    conn2.commit()
    conn2.close()

    rep4 = run_collector(col, sink, cps)
    assert rep4.status == "ok"
    assert rep4.events_emitted == 1
    assert rep4.created == 1

    rep5 = run_collector(col, sink, cps)
    assert rep5.status == "ok"
    assert rep5.sources_unchanged == 0
    assert rep5.events_emitted == 0


def test_browser_wal_copy_failure_does_not_freeze_unread_wal_checkpoint(
    tmp_path: Path,
) -> None:
    """When os.stat(wal) succeeds (dir +x) but copying -wal fails (chmod 0000), sync must fail closed
    and capture the uncheckpointed WAL visit once -wal becomes readable again.
    """
    db_path = tmp_path / "History"
    now_ms = int(time.time() * 1000)
    t1 = now_ms - 60_000
    t2 = now_ms - 15_000

    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute(
        "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER)"
    )
    conn.execute(
        "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER, transition INTEGER)"
    )
    conn.execute(
        "INSERT INTO urls VALUES (1, 'https://docs.example.org/base', 'Base Visit', 1, ?)",
        (_unix_ms_to_chromium_us(t1) + 123,),
    )
    conn.execute(
        "INSERT INTO visits VALUES (1, 1, ?, 20000000, 0)",
        (_unix_ms_to_chromium_us(t1) + 123,),
    )
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    src = BrowserProfileSource(
        browser="chrome",
        engine="chromium",
        profile="Default",
        db_path=db_path,
    )
    col = BrowserHistoryCollector(sources=[src], since_days=7.0, data_dir=tmp_path / "cfg_wal")
    store = HubStore(tmp_path / "hub_wal_copy")
    sink = DirectHubSink(store)
    cps = HubCheckpointStore(store)

    rep1 = run_collector(col, sink, cps)
    assert rep1.created == 1

    # Write visit 2 strictly into uncheckpointed -wal while keeping connection open.
    conn.execute(
        "INSERT INTO urls VALUES (2, 'https://docs.example.org/uncheckpointed', 'WAL Only Visit', 1, ?)",
        (_unix_ms_to_chromium_us(t2) + 654,),
    )
    conn.execute(
        "INSERT INTO visits VALUES (2, 2, ?, 25000000, 0)",
        (_unix_ms_to_chromium_us(t2) + 654,),
    )
    conn.commit()

    wal_path = Path(f"{db_path}-wal")
    assert wal_path.is_file() and wal_path.stat().st_size > 0

    try:
        # os.stat(wal) STILL succeeds (dir has +x), but copy2(wal) fails with PermissionError.
        wal_path.chmod(0o000)
        assert _db_freshness_signature(db_path) is not None
        rep2 = run_collector(col, sink, cps)
        assert rep2.status == "ok"
        assert rep2.created == 0
    finally:
        wal_path.chmod(0o600)

    # Once -wal is readable again, checkpoint must NOT have frozen the unread WAL signature!
    rep3 = run_collector(col, sink, cps)
    conn.close()
    assert rep3.status == "ok"
    assert rep3.created == 1
    assert rep3.sources_unchanged == 0
