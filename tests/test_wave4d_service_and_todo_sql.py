"""Wave 4D-3 regressions: Collector doctor/service SQL + HTTP/file hardening & Todo watermark SQL."""

from __future__ import annotations

import http.server
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from context_collectors import service as service_mod
from context_hub import todo_routing
from context_hub.context_changes import Cursor
from context_hub.context_stream import public_id
from context_hub.models import RawEventIn, now_ms
from context_hub.session_host import Unavailable
from context_hub.store import HubStore
from context_hub.todo_inventory import InventoryScope
from context_hub.todo_model import Board


def _ingest(
    store: HubStore,
    *,
    source: str,
    kind: str,
    source_id: str,
    t_start: int,
    project: str | None = None,
    privacy_tier: str = "shareable",
    connector: str = "test-conn",
    device_id: str | None = "mac-1",
    context: dict[str, Any] | None = None,
) -> str:
    ev = RawEventIn(
        source=source,
        kind=kind,
        t_start=t_start,
        t_end=t_start,
        actor="self",
        project=project,
        content={"title": f"{source}:{source_id}", "text": f"event body {source_id}"},
        context=context or {},
        provenance={"connector": connector, "source_id": source_id, "device_id": device_id},
        privacy={"tier": privacy_tier},
    )
    res = store.ingest_event(ev)
    return str(res["event"]["id"])


class _HealthTestServer:
    """Minimal loopback HTTP server for testing health-probe redirects and oversize responses."""

    def __init__(self, *, mode: str = "ok", body_bytes: bytes | None = None) -> None:
        self.mode = mode
        self.body_bytes = body_bytes
        self.paths_hit: list[str] = []
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self) -> _HealthTestServer:
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.paths_hit.append(self.path)
                if outer.mode == "redirect_same":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{outer.port}/redirected-target")
                    self.end_headers()
                    return
                if outer.mode == "redirect_external":
                    self.send_response(302)
                    self.send_header("Location", "http://example.invalid/evil")
                    self.end_headers()
                    return
                if outer.mode == "oversize":
                    payload = outer.body_bytes or (b'{"status":"ok","pad":"' + (b"x" * 1024) + b'"}')
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = outer.body_bytes or json.dumps(
                    {"status": "ok", "engine_host_mode": "app-owned"}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 1. service.py — _hub_inventory covering-index SQL & symlink guard
# ---------------------------------------------------------------------------


def test_hub_inventory_small_and_large_covering_index_parity_and_eqp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    now = now_ms()
    try:
        _ingest(store, source="browser", kind="page_visit", source_id="b1", t_start=now - 5000)
        _ingest(store, source="browser", kind="page_visit", source_id="b2", t_start=now - 4000, privacy_tier="local_only")
        _ingest(store, source="browser", kind="bookmark", source_id="b3", t_start=now - 3000)
        _ingest(store, source="ai_chat", kind="turn", source_id="a1", t_start=now - 2000)
        _ingest(store, source="wechat", kind="message", source_id="w1", t_start=now - 1000, privacy_tier="local_only")
        _ingest(store, source="vault", kind="vault_receipt", source_id="v1", t_start=now - 900, privacy_tier="redacted")
        del_id = _ingest(store, source="ai_chat", kind="turn", source_id="a_del", t_start=now - 800)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (del_id,))
            conn.execute(
                """INSERT INTO episodes
                   (id, title, summary, overview, project, primary_source, t_start, t_end, status,
                    boundary_reason, entities_json, privacy_tier, markdown_path, curated_by, revision, created_at, updated_at)
                   VALUES ('ep_1', 'Ep', 'Sum', '', NULL, 'browser', ?, ?, 'curated', 'session', '[]', 'shareable', NULL, NULL, 1, ?, ?)""",
                (now - 5000, now - 1000, now, now),
            )
            expected_episodes = int(conn.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])
    finally:
        store.close()

    # Small DB mode: full exact kinds across all sources
    small_inv = service_mod._hub_inventory(hub_dir)
    assert small_inv["db_exists"] is True
    assert small_inv["episodes"] == expected_episodes
    assert "kinds_omitted_sources" not in small_inv
    assert small_inv["by_source"]["browser"] == {
        "total": 3,
        "shareable": 2,
        "local_only": 1,
        "redacted": 0,
        "kinds": {"bookmark": 1, "page_visit": 2},
    }
    assert small_inv["by_source"]["ai_chat"] == {
        "total": 1,
        "shareable": 1,
        "local_only": 0,
        "redacted": 0,
        "kinds": {"turn": 1},
    }
    assert small_inv["by_source"]["wechat"]["local_only"] == 1
    assert small_inv["by_source"]["vault"]["redacted"] == 1

    # Large DB covering-index mode: zero heap scans, exact totals/tiers for all sources + exact browser kinds
    monkeypatch.setattr(service_mod, "_HUB_INVENTORY_FULL_KIND_MAX_ROWS", 2)
    large_inv = service_mod._hub_inventory(hub_dir)
    assert large_inv["db_exists"] is True
    assert large_inv["episodes"] == expected_episodes
    assert large_inv["kinds_omitted_sources"] == ["ai_chat", "vault", "wechat"]
    for src, small_entry in small_inv["by_source"].items():
        large_entry = large_inv["by_source"][src]
        for key in ("total", "shareable", "local_only", "redacted"):
            assert large_entry[key] == small_entry[key], f"Mismatch on {src}.{key}"
    assert large_inv["by_source"]["browser"]["kinds"] == {"bookmark": 1, "page_visit": 2}
    assert large_inv["by_source"]["ai_chat"]["kinds"] == {}

    # Verify EXPLAIN QUERY PLAN uses covering indexes with ZERO temp B-trees
    conn = sqlite3.connect(f"{(hub_dir / 'hub.sqlite3').resolve().as_uri()}?mode=ro", uri=True)
    try:
        eqp_sp = " | ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT source, privacy_tier, COUNT(*) AS cnt
                   FROM raw_events WHERE deleted = 0
                   GROUP BY source, privacy_tier
                   ORDER BY source, privacy_tier"""
            ).fetchall()
        )
        assert "COVERING INDEX idx_raw_active_source_health" in eqp_sp
        assert "TEMP B-TREE" not in eqp_sp

        eqp_br = " | ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT kind, COUNT(*) AS cnt
                   FROM raw_events
                   WHERE deleted = 0 AND source = 'browser'
                   GROUP BY kind
                   ORDER BY kind"""
            ).fetchall()
        )
        assert "COVERING INDEX idx_raw_active_browser_breakdown_cov" in eqp_br
        assert "TEMP B-TREE" not in eqp_br

        eqp_ep = " | ".join(
            str(r[3])
            for r in conn.execute("EXPLAIN QUERY PLAN SELECT COUNT(*) AS cnt FROM episodes").fetchall()
        )
        assert "COVERING INDEX" in eqp_ep
    finally:
        conn.close()

    # Symlinked hub.sqlite3 is rejected fail-closed
    sym_dir = tmp_path / "sym_hub"
    sym_dir.mkdir()
    (sym_dir / "hub.sqlite3").symlink_to(hub_dir / "hub.sqlite3")
    assert service_mod._hub_inventory(sym_dir)["db_exists"] is False


# ---------------------------------------------------------------------------
# 2. service.py — _probe_workbench_health no-redirect & bounded read
# ---------------------------------------------------------------------------


def test_probe_workbench_health_refuses_redirects_oversize_and_invalid_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Poison proxies to ensure health probe still bypasses system proxies on loopback
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")

    # 1. Valid health payload succeeds
    with _HealthTestServer(mode="ok") as srv:
        res = service_mod._probe_workbench_health(srv.port)
        assert res["reachable"] is True
        assert res["status"] == 200
        assert res["payload"]["engine_host_mode"] == "app-owned"

    # 2. Redirect to same loopback port is refused (never hits /redirected-target)
    with _HealthTestServer(mode="redirect_same") as srv:
        res = service_mod._probe_workbench_health(srv.port)
        assert res["reachable"] is False
        assert "redirect" in res["error"].lower()
        assert "/redirected-target" not in srv.paths_hit

    # 3. Redirect to external host is refused
    with _HealthTestServer(mode="redirect_external") as srv:
        res = service_mod._probe_workbench_health(srv.port)
        assert res["reachable"] is False
        assert "redirect" in res["error"].lower()

    # 4. Oversized response body is rejected before OOM
    monkeypatch.setattr(service_mod, "_MAX_HEALTH_RESPONSE_BYTES", 128)
    with _HealthTestServer(mode="oversize") as srv:
        res = service_mod._probe_workbench_health(srv.port)
        assert res["reachable"] is False
        assert "exceeds maximum size" in res["error"].lower()

    # 5. Invalid ports rejected cleanly
    for bad_port in (0, -1, 70000, "not-a-port"):
        res = service_mod._probe_workbench_health(bad_port)  # type: ignore[arg-type]
        assert res["reachable"] is False


# ---------------------------------------------------------------------------
# 3. service.py — O_NOFOLLOW / FIFO / regular-file / size-cap guards
# ---------------------------------------------------------------------------


def test_service_local_file_reads_refuse_symlinks_fifos_and_oversized_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_mod, "_MAX_MANIFEST_BYTES", 256)
    monkeypatch.setattr(service_mod, "_MAX_LOCK_FILE_BYTES", 128)

    # -- _discover_installed_plugins --
    data_dir = tmp_path / "data"
    plugins_dir = data_dir / "plugins"
    plugins_dir.mkdir(parents=True)

    # Valid plugin
    good = plugins_dir / "good-plugin"
    good.mkdir()
    (good / "manifest.json").write_text(
        json.dumps({"id": "com.example.good", "name": "Good", "version": "1.0.0", "source_namespace": "demo.good"}),
        encoding="utf-8",
    )

    # Symlinked manifest.json
    outside_secret = tmp_path / "outside.json"
    outside_secret.write_text(json.dumps({"id": "leaked", "name": "Leaked"}), encoding="utf-8")
    sym_manifest_plugin = plugins_dir / "sym-manifest"
    sym_manifest_plugin.mkdir()
    (sym_manifest_plugin / "manifest.json").symlink_to(outside_secret)

    # Symlinked plugin directory
    outside_dir = tmp_path / "outside_plugin_dir"
    outside_dir.mkdir()
    (outside_dir / "manifest.json").write_text(json.dumps({"id": "outside-dir"}), encoding="utf-8")
    (plugins_dir / "sym-dir").symlink_to(outside_dir)

    # Oversized manifest.json
    big_plugin = plugins_dir / "big-plugin"
    big_plugin.mkdir()
    (big_plugin / "manifest.json").write_text(
        json.dumps({"id": "big", "pad": "x" * 1024}), encoding="utf-8"
    )

    # FIFO manifest.json (would hang indefinitely without O_NONBLOCK / S_ISREG)
    fifo_plugin = plugins_dir / "fifo-plugin"
    fifo_plugin.mkdir()
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo_plugin / "manifest.json")

    t0 = time.perf_counter()
    discovered = service_mod._discover_installed_plugins(data_dir)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 2000.0
    assert [p["id"] for p in discovered] == ["com.example.good"]

    # Symlinked plugins/ root returns empty
    sym_data = tmp_path / "sym_data"
    sym_data.mkdir()
    (sym_data / "plugins").symlink_to(plugins_dir)
    assert service_mod._discover_installed_plugins(sym_data) == []

    # -- _discover_extension_artifacts --
    # Redirect __file__ so repo lookup falls through to data_dir staged extension
    fake_service_file = tmp_path / "isolated_pkg" / "service.py"
    fake_service_file.parent.mkdir()
    fake_service_file.write_text("", encoding="utf-8")
    monkeypatch.setattr(service_mod, "__file__", str(fake_service_file))

    ext_dist = data_dir / "extensions" / "browser" / "dist"
    ext_dist.mkdir(parents=True)
    (ext_dist / "background.js").write_text("console.log('ok');", encoding="utf-8")
    (ext_dist / "manifest.json").write_text(json.dumps({"version": "2.3.4"}), encoding="utf-8")
    art_ok = service_mod._discover_extension_artifacts(data_dir)
    assert art_ok["found"] is True
    assert art_ok["built"] is True
    assert art_ok["version"] == "2.3.4"

    # Non-dict JSON in manifest.json does not raise AttributeError
    (ext_dist / "manifest.json").write_text("[1, 2, 3]", encoding="utf-8")
    art_list = service_mod._discover_extension_artifacts(data_dir)
    assert art_list["version"] is None

    # Oversized manifest.json does not OOM and yields version=None
    (ext_dist / "manifest.json").write_text(json.dumps({"version": "9", "pad": "y" * 1024}), encoding="utf-8")
    assert service_mod._discover_extension_artifacts(data_dir)["version"] is None

    # Symlinked manifest.json rejected
    (ext_dist / "manifest.json").unlink()
    (ext_dist / "manifest.json").symlink_to(outside_secret)
    art_sym = service_mod._discover_extension_artifacts(data_dir)
    assert art_sym["built"] is False
    assert art_sym["version"] is None

    # FIFO manifest.json does not hang
    if hasattr(os, "mkfifo"):
        (ext_dist / "manifest.json").unlink()
        os.mkfifo(ext_dist / "manifest.json")
        t0 = time.perf_counter()
        art_fifo = service_mod._discover_extension_artifacts(data_dir)
        assert (time.perf_counter() - t0) < 2.0
        assert art_fifo["built"] is False
        assert art_fifo["version"] is None

    # -- _is_dream_run_active --
    lock_dir = tmp_path / "lock_data"
    lock_dir.mkdir()
    (lock_dir / "dream.lock").symlink_to(outside_secret)
    assert service_mod._is_dream_run_active(lock_dir) is False
    (lock_dir / "dream.lock").unlink()
    if hasattr(os, "mkfifo"):
        os.mkfifo(lock_dir / "dream.lock")
        t0 = time.perf_counter()
        assert service_mod._is_dream_run_active(lock_dir) is False
        assert (time.perf_counter() - t0) < 2.0
        (lock_dir / "dream.lock").unlink()
    # Oversized regular dream.lock falls back cleanly without OOM
    (lock_dir / "dream.lock").write_text(json.dumps({"pid": 0, "pad": "z" * 1024}), encoding="utf-8")
    assert service_mod._is_dream_run_active(lock_dir) is True  # fresh mtime fallback


# ---------------------------------------------------------------------------
# 4. todo_routing.py — inventory_watermark & watermark SQL soundness + bounds
# ---------------------------------------------------------------------------


def _make_board(conn: sqlite3.Connection, since_ms: int) -> Board:
    token = Cursor(conn, InventoryScope(since_ms=since_ms).signature())
    cursor = token.encode(phase="ready", seq=token.high)
    return Board(schema_version=1, since_ms=since_ms, as_of_ms=now_ms(), cursor=cursor, more=False)


def test_inventory_watermark_soundness_across_all_mutation_paths(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub")
    now = now_ms()
    since_ms = now - 30 * 86_400_000
    try:
        # Seed baseline events
        ev_alpha = _ingest(store, source="ai_chat", kind="turn", source_id="s1:1", t_start=now - 50_000, project="alpha")
        ev_beta = _ingest(store, source="ai_chat", kind="turn", source_id="s2:1", t_start=now - 40_000, project="beta")
        ev_priv = _ingest(
            store,
            source="ai_chat",
            kind="turn",
            source_id="s3:1",
            t_start=now - 30_000,
            project="alpha",
            privacy_tier="local_only",
        )
        ev_del = _ingest(store, source="wechat", kind="message", source_id="w1", t_start=now - 20_000, project="alpha")

        with store.read_snapshot() as conn:
            board0 = _make_board(conn, since_ms)
            # 1. Zero-delta fast path
            assert todo_routing.inventory_watermark(conn, board0, "alpha") >= 0
            assert todo_routing.inventory_watermark(conn, board0, None) >= 0

        # 2. Passive sensors (browser, window, clipboard, location) are ignored
        for i, src in enumerate(("browser", "window", "clipboard", "location")):
            _ingest(store, source=src, kind="page_visit", source_id=f"p{i}", t_start=now - 10_000, project="alpha")
        with store.read_snapshot() as conn:
            assert todo_routing.inventory_watermark(conn, board0, "alpha") > 0
            assert todo_routing.inventory_watermark(conn, board0, None) > 0

        # 3. Old human-channel insert (t_start < since_ms) is ignored
        _ingest(store, source="ai_chat", kind="turn", source_id="old1", t_start=since_ms - 10_000, project="alpha")
        with store.read_snapshot() as conn:
            assert todo_routing.inventory_watermark(conn, board0, "alpha") > 0
            assert todo_routing.inventory_watermark(conn, board0, None) > 0

        # 4. Different-project insert does NOT invalidate 'alpha', DOES invalidate cross-project (None)
        _ingest(store, source="ai_chat", kind="turn", source_id="beta2", t_start=now - 5_000, project="beta")
        with store.read_snapshot() as conn:
            assert todo_routing.inventory_watermark(conn, board0, "alpha") > 0
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board0, None)
            board1 = _make_board(conn, since_ms)

        # 5. Unattributed insert (project=None) invalidates BOTH specific project and cross-project
        _ingest(store, source="wechat", kind="message", source_id="unattr1", t_start=now - 4_000, project=None)
        with store.read_snapshot() as conn:
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board1, "alpha")
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board1, None)
            board2 = _make_board(conn, since_ms)

        # 6. Move event OUT of 'alpha' -> 'beta' (caught via c.old_* for alpha, r.* for beta)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET project = 'beta' WHERE id = ?", (ev_alpha,))
        with store.read_snapshot() as conn:
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board2, "alpha")
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board2, "beta")
            assert todo_routing.inventory_watermark(conn, board2, "gamma") > 0
            board3 = _make_board(conn, since_ms)

        # 7. Move event INTO 'alpha' from 'beta' (old_* has beta, r.* has alpha)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET project = 'alpha' WHERE id = ?", (ev_beta,))
        with store.read_snapshot() as conn:
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board3, "alpha")
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board3, "beta")
            assert todo_routing.inventory_watermark(conn, board3, "gamma") > 0
            board4 = _make_board(conn, since_ms)

        # 8. Privacy promotion local_only -> shareable (old_* is NULL, r.* catches it)
        store.update_raw_privacy(ev_priv, "shareable")
        with store.read_snapshot() as conn:
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board4, "alpha")
            assert todo_routing.inventory_watermark(conn, board4, "gamma") > 0
            board5 = _make_board(conn, since_ms)

        # 9. Soft delete (deleted=0 -> deleted=1, caught via c.old_*)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (ev_del,))
        with store.read_snapshot() as conn:
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board5, "alpha")
            assert todo_routing.inventory_watermark(conn, board5, "gamma") > 0
            board6 = _make_board(conn, since_ms)

        # 10. Baseline older than board.cursor still invalidates on intervening changes
        with store.read_snapshot() as conn:
            assert todo_routing.inventory_watermark(conn, board6, "alpha") > 0
            with pytest.raises(Unavailable, match="new_context"):
                todo_routing.inventory_watermark(conn, board6, "alpha", baseline=board4.cursor or "")
    finally:
        store.close()


def test_inventory_watermark_passive_covering_bypass_and_failsafe_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HubStore(tmp_path / "hub")
    now = now_ms()
    since_ms = now - 30 * 86_400_000
    try:
        with store.read_snapshot() as conn:
            board0 = _make_board(conn, since_ms)

        # Insert 12 passive browser rows (> raw lookup cap of 4, <= change scan cap of 30)
        for i in range(12):
            _ingest(store, source="browser", kind="page_visit", source_id=f"br{i}", t_start=now - 1000 + i)

        monkeypatch.setattr(todo_routing, "_WATERMARK_MAX_CHANGE_SCAN", 30)
        monkeypatch.setattr(todo_routing, "_WATERMARK_MAX_RAW_LOOKUPS", 4)

        with store.read_snapshot() as conn:
            # All 12 passive rows filtered by covering index `idx_raw_citation_state` -> still clean!
            assert todo_routing.inventory_watermark(conn, board0, "alpha") > 0

            # Verify EXPLAIN QUERY PLAN uses covering index idx_raw_citation_state for Stage 3 filter
            eqp = " | ".join(
                str(r[3])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT c.raw_id
                       FROM context_changes c
                       LEFT JOIN raw_events r0 ON r0.id = c.raw_id AND r0.deleted = 0
                       WHERE c.seq > 0
                         AND (r0.source IS NULL OR r0.source NOT IN ('browser', 'window', 'clipboard', 'location'))
                       ORDER BY c.seq DESC
                       LIMIT 5"""
                ).fetchall()
            )
            assert "COVERING INDEX idx_raw_citation_state" in eqp

        # Exceeding _WATERMARK_MAX_RAW_LOOKUPS (5 non-passive rows in other project > cap 4) fails safe
        for i in range(5):
            _ingest(
                store,
                source="ai_chat",
                kind="turn",
                source_id=f"other{i}",
                t_start=now - 500 + i,
                project="other",
            )
        with store.read_snapshot() as conn, pytest.raises(Unavailable, match="new_context"):
            todo_routing.inventory_watermark(conn, board0, "alpha")

        # Exceeding _WATERMARK_MAX_CHANGE_SCAN fails safe even if all changes are passive
        monkeypatch.setattr(todo_routing, "_WATERMARK_MAX_CHANGE_SCAN", 10)
        monkeypatch.setattr(todo_routing, "_WATERMARK_MAX_RAW_LOOKUPS", 100)
        with store.read_snapshot() as conn, pytest.raises(Unavailable, match="new_context"):
            todo_routing.inventory_watermark(conn, board0, "alpha")
    finally:
        store.close()


def test_watermark_thread_check_uses_source_session_index_and_detects_cross_project_sibling(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path / "hub")
    now = now_ms()
    since_ms = now - 30 * 86_400_000
    try:
        ev1 = _ingest(
            store,
            source="ai_chat",
            kind="turn",
            source_id="sess-x:1",
            t_start=now - 20_000,
            project="alpha",
            connector="claude-code",
            device_id="mac-1",
            context={"session_id": "sess-x", "provider": "claude", "role": "user", "cwd": "/repo"},
        )
        handle1 = public_id(ev1)
        with store.read_snapshot() as conn:
            board = _make_board(conn, since_ms)
            # Clean thread -> passes
            assert todo_routing.watermark(conn, board, "alpha", evidence=[handle1]) >= 0

            # Verify EXPLAIN QUERY PLAN uses idx_raw_source_session (NOT idx_raw_device_interval)
            eqp = " | ".join(
                str(r[3])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT 1 FROM json_each(?) i CROSS JOIN raw_events e ON e.id=i.value
                       CROSS JOIN raw_events r ON r.source='ai_chat'
                         AND json_extract(r.event_json,'$.context.session_id')=json_extract(e.event_json,'$.context.session_id')
                         AND r.connector=e.connector AND +r.device_id IS e.device_id
                       WHERE e.source='ai_chat' AND e.project=? AND r.project IS NOT e.project
                         AND +r.t_start>=e.t_start AND json_extract(e.event_json,'$.context.session_id')!=''
                       LIMIT 1""",
                    (json.dumps([ev1]), "alpha"),
                ).fetchall()
            )
            assert "idx_raw_source_session" in eqp
            assert "idx_raw_device_interval" not in eqp

        # Later message in the same session moves to another project -> must raise thread_restricted
        _ingest(
            store,
            source="ai_chat",
            kind="turn",
            source_id="sess-x:2",
            t_start=now - 10_000,
            project="beta",
            connector="claude-code",
            device_id="mac-1",
            context={"session_id": "sess-x", "provider": "claude", "role": "assistant", "cwd": "/repo"},
        )
        with store.read_snapshot() as conn:
            board2 = _make_board(conn, since_ms)
            with pytest.raises(Unavailable, match="thread_restricted"):
                todo_routing.watermark(conn, board2, "alpha", evidence=[handle1])
    finally:
        store.close()
