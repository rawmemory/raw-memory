"""Tests for AI-First JSONL Diagnostics, Workbench Error/Slow Telemetry & Collector Watch Deduplication (REC-124)."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient

from context_collectors.cli import make_watch_tick_logger
from context_collectors.runtime import SyncReport
from context_eval.cli import main as eval_cli_main
from context_eval.workbench import create_workbench_app
from context_hub.diagnostics_log import (
    DiagnosticsLogger,
    diagnostics_log_path,
    normalize_api_path,
    read_recent_diagnostics,
    scrub_diagnostic_text,
    summarize_recent_incidents,
)
from context_hub.store import HubStore


def test_diagnostics_scrubber_and_path_normalizer() -> None:
    raw = (
        "Failed opening /Users/alice/Library/Safari/History.db\n"
        "email=alice@example.com token=ghp_1234567890abcdefghij "
        "Authorization: Bearer supersecret999 password=my-pass ip=10.20.30.40 loopback=127.0.0.1"
    )
    cleaned = scrub_diagnostic_text(raw)
    assert "\n" not in cleaned
    assert "/Users/alice" not in cleaned
    assert "alice@example.com" not in cleaned
    assert "ghp_1234567890abcdefghij" not in cleaned
    assert "supersecret999" not in cleaned
    assert "my-pass" not in cleaned
    assert "10.20.30.40" not in cleaned
    assert "127.0.0.1" in cleaned
    assert "<EMAIL>" in cleaned
    assert "<REDACTED_TOKEN>" in cleaned
    assert "<REDACTED>" in cleaned
    assert "<IP>" in cleaned

    assert normalize_api_path("/api/v1/feed/memory-diffs/diff_01M93EBZR5THAJFKG170MZ9SW1/revert") == (
        "/api/v1/feed/memory-diffs/{id}/revert"
    )
    assert normalize_api_path("/api/memories/mem_01M93EBRA1XX6FM0SMHTFH84R5") == "/api/memories/{id}"
    assert normalize_api_path("/api/items/12345/status?secret=abc") == "/api/items/{id}/status"


def test_diagnostics_logger_rotation_dedup_and_incident_summary(tmp_path: Path) -> None:
    logger = DiagnosticsLogger(tmp_path, component="collectors", max_bytes=32 * 1024)

    # First occurrence emits immediately; duplicate inside cooldown is suppressed and rolled up later.
    e1 = logger.emit_deduped(
        "browser:safari:perm",
        "collector_warn",
        cooldown_seconds=0.05,
        severity="warn",
        signature="browser|ok|safari_perm",
        detail="safari:Default: [Errno 1] Operation not permitted: '/Users/bob/Library/Safari/History.db'",
    )
    assert e1 is not None
    assert "/Users/bob" not in e1["detail"]
    assert logger.emit_deduped(
        "browser:safari:perm",
        "collector_warn",
        cooldown_seconds=0.05,
        severity="warn",
        signature="browser|ok|safari_perm",
        detail="repeat",
    ) is None
    assert logger.emit_deduped(
        "browser:safari:perm",
        "collector_warn",
        cooldown_seconds=0.05,
        severity="warn",
        signature="browser|ok|safari_perm",
        detail="repeat",
    ) is None

    time.sleep(0.06)
    e2 = logger.emit_deduped(
        "browser:safari:perm",
        "collector_warn",
        cooldown_seconds=0.05,
        severity="warn",
        signature="browser|ok|safari_perm",
        detail="safari:Default: [Errno 1] Operation not permitted",
    )
    assert e2 is not None
    assert e2["suppressed_repeats"] == 2

    summary = summarize_recent_incidents(tmp_path, since_minutes=15)
    assert summary["incident_count"] == 1
    assert summary["incidents"][0]["count"] == 4  # 1 initial + 1 rollup + 2 suppressed repeats

    # Trigger log rotation when exceeding max_bytes
    for i in range(180):
        logger.emit("bulk_warn", severity="warn", detail=f"payload-{i}-" + ("x" * 200))
    log_file = diagnostics_log_path(tmp_path)
    backup_file = log_file.with_name(log_file.name + ".1")
    assert log_file.is_file()
    assert backup_file.is_file()


def test_workbench_diagnostics_middleware_and_endpoints(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_diag"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # Fast 200 health call should NOT spam ai_diagnostics.jsonl
    assert client.get("/api/v2/health").status_code == 200
    assert read_recent_diagnostics(hub_dir, since_minutes=15) == []

    # 404 on a feed diff revert MUST be logged with normalized path and scrubbed detail
    r404 = client.post(
        "/api/v1/feed/memory-diffs/diff_01M93EBZR5THAJFKG170MZ9SW1/revert?token=ghp_1234567890abcdefghij",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r404.status_code == 404
    events = read_recent_diagnostics(hub_dir, since_minutes=15, component="workbench")
    assert len(events) == 1
    ev = events[0]
    assert ev["ev"] == "http_4xx"
    assert ev["status"] == 404
    assert ev["path"] == "/api/v1/feed/memory-diffs/{id}/revert"
    assert "ghp_1234567890abcdefghij" not in json.dumps(ev)
    assert ev["q_keys"] == ["token"]
    assert "Dream diff not found" in ev["detail"]

    # Client-side error ingestion scrubs PII and surfaces in /api/diagnostics/recent
    r_ui = client.post(
        "/api/diagnostics/client-error",
        json={
            "kind": "toast_error",
            "message": "撤销失败：Memory not found for /Users/carol/db email=carol@example.com",
            "tab": "today",
            "route": "/api/v1/feed/memory-diffs/diff_01M93EBZR5THAJFKG170MZ9SW1/revert",
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_ui.status_code == 200
    assert r_ui.json()["ok"] is True

    r_recent = client.get("/api/diagnostics/recent?minutes=15", headers={"Origin": "http://127.0.0.1:8765"})
    assert r_recent.status_code == 200
    rec = r_recent.json()
    assert rec["total_events"] >= 2
    dumped = json.dumps(rec, ensure_ascii=False)
    assert "/Users/carol" not in dumped
    assert "carol@example.com" not in dumped

    # /api/feedback/diagnostics reads from logs/ directory AND includes ai_diagnostics_summary
    logs_dir = hub_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "collectors.err.log").write_text(
        "2026-12-06T02:00:00Z [watch] browser:ok(+0,err=1) /Users/dave/Library/Safari/History.db\n",
        encoding="utf-8",
    )
    r_fb = client.get("/api/feedback/diagnostics", headers={"Origin": "http://127.0.0.1:8765"})
    assert r_fb.status_code == 200
    fb_payload = r_fb.json()["diagnostics"]
    assert fb_payload["error_logs_scrubbed"]["collectors.err.log"]
    assert "/Users/dave" not in r_fb.json()["text"]
    assert fb_payload["error_logs_scrubbed"]["ai_diagnostics.jsonl"]
    assert fb_payload["ai_diagnostics_summary"]["incidents"]


def test_collector_watch_logger_dedupes_persistent_errors_and_emits_detail(tmp_path: Path) -> None:
    buf = io.StringIO()
    on_tick = make_watch_tick_logger(tmp_path, stream=buf, heartbeat_seconds=600.0)

    rep_ok = SyncReport(collector="ai_chat", source="ai_chat", status="ok", created=0, duration_ms=12)
    rep_err = SyncReport(
        collector="browser",
        source="browser",
        status="ok",
        created=0,
        skipped_errors=1,
        duration_ms=9,
        errors=["safari:Default: [Errno 1] Operation not permitted: '/Users/eve/Library/Safari/History.db'"],
    )

    # Three identical ticks -> only 1 stderr line and 1 JSONL line (no 30s spam)
    on_tick([rep_ok, rep_err])
    on_tick([rep_ok, rep_err])
    on_tick([rep_ok, rep_err])

    lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 1
    assert "Operation not permitted" in lines[0]
    assert "/Users/eve" not in lines[0]

    events = read_recent_diagnostics(tmp_path, since_minutes=15, component="collectors")
    assert len(events) == 1
    assert events[0]["ev"] == "collector_warn"
    assert events[0]["collector"] == "browser"
    assert "Operation not permitted" in events[0]["detail"]
    assert "/Users/eve" not in events[0]["detail"]

    # New activity immediately prints a fresh line with suppressed_idle count
    rep_new = SyncReport(collector="ai_chat", source="ai_chat", status="ok", created=3, duration_ms=20)
    on_tick([rep_new, rep_err])
    lines2 = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    assert len(lines2) == 2
    assert "suppressed_idle=2" in lines2[1]


def test_eval_cli_diagnostics_tail(tmp_path: Path, capsys) -> None:
    logger = DiagnosticsLogger(tmp_path, component="workbench")
    logger.emit(
        "http_slow",
        severity="warn",
        signature="POST|/api/v1/feed/memory-diffs/{id}/revert|200",
        detail="slow_api>500ms",
        dur_ms=20120.5,
        extra={"path": "/api/v1/feed/memory-diffs/{id}/revert", "status": 200},
    )
    rc = eval_cli_main(["diagnostics-tail", "--data-dir", str(tmp_path), "--minutes", "15", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["incident_count"] == 1
    assert out["incidents"][0]["max_dur_ms"] == 20120.5


def test_local_verbose_mode_for_owner_while_protecting_secrets_vault_and_exports(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_verbose"
    HubStore(hub_dir)

    # 1. Malformed diagnostics_config.json fails closed to False with .corrupt-* backup
    cfg_path = hub_dir / "diagnostics_config.json"
    cfg_path.write_text("{broken json", encoding="utf-8")
    from context_hub.diagnostics_log import is_local_verbose_enabled

    assert is_local_verbose_enabled(hub_dir) is False
    assert list(hub_dir.glob("diagnostics_config.json.corrupt-*"))

    # 2. Explicit owner opt-in enables rich local diagnostics on non-Vault routes
    cfg_path.write_text(json.dumps({"local_verbose": True}), encoding="utf-8")
    assert is_local_verbose_enabled(hub_dir) is True

    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    r404 = client.post(
        "/api/v1/feed/memory-diffs/diff_01M93EBZR5THAJFKG170MZ9SW1/revert?project=rawmemory&token=ghp_1234567890abcdefghij",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r404.status_code == 404

    # Vault route MUST still strictly scrub even when local_verbose=True
    r_vault = client.get(
        "/api/vault/records/vrec_12345678?secret=topsecret123",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_vault.status_code >= 400

    # Local client error with local path & email + hard token
    client.post(
        "/api/diagnostics/client-error",
        json={
            "kind": "toast_error",
            "message": "Failed opening /Users/owner123/project email=owner@example.com token=ghp_1234567890abcdefghij",
            "tab": "today",
            "route": "/api/v1/feed/memory-diffs/diff_01M93EBZR5THAJFKG170MZ9SW1/revert",
        },
        headers={"Origin": "http://127.0.0.1:8765"},
    )

    events = read_recent_diagnostics(hub_dir, since_minutes=15)
    by_path = {e.get("path"): e for e in events}

    # Non-Vault route keeps raw_path and non-secret q_params locally, but redacts token!
    diff_ev = by_path["/api/v1/feed/memory-diffs/{id}/revert"]
    if diff_ev["comp"] != "workbench":
        diff_ev = next(e for e in events if e["comp"] == "workbench" and e["path"] == "/api/v1/feed/memory-diffs/{id}/revert")
    assert diff_ev["mode"] == "local_verbose"
    assert diff_ev["raw_path"] == "/api/v1/feed/memory-diffs/diff_01M93EBZR5THAJFKG170MZ9SW1/revert"
    assert diff_ev["q_params"]["project"] == "rawmemory"
    assert diff_ev["q_params"]["token"] == "<REDACTED>"
    assert "ghp_1234567890abcdefghij" not in json.dumps(diff_ev)

    # Vault route MUST NOT record mode=local_verbose, raw_path, or q_params
    vault_ev = next(e for e in events if str(e.get("path") or "").startswith("/api/vault/"))
    assert "mode" not in vault_ev
    assert "raw_path" not in vault_ev
    assert "q_params" not in vault_ev
    assert "topsecret123" not in json.dumps(vault_ev)

    # UI event keeps local path & email locally, but redacts hard token
    ui_ev = next(e for e in events if e["comp"] == "workbench_ui")
    assert "/Users/owner123/project" in ui_ev["detail"]
    assert "owner@example.com" in ui_ev["detail"]
    assert "ghp_1234567890abcdefghij" not in ui_ev["detail"]

    # Outbound /api/feedback/diagnostics MUST still force full privacy scrubbing!
    fb = client.get("/api/feedback/diagnostics", headers={"Origin": "http://127.0.0.1:8765"})
    assert fb.status_code == 200
    fb_text = fb.json()["text"]
    assert "/Users/owner123" not in fb_text
    assert "owner@example.com" not in fb_text
    assert "raw_path" not in fb_text
    assert "q_params" not in fb_text
    assert "ghp_1234567890abcdefghij" not in fb_text


def test_long_poll_wait_endpoint_does_not_emit_false_slow_alert(tmp_path: Path, monkeypatch) -> None:
    hub_dir = tmp_path / "hub_long_poll"
    HubStore(hub_dir)
    # Lower slow threshold aggressively (150ms) so a normal 1s long-poll would falsely fire without grace
    monkeypatch.setenv("RAW_MEMORY_DIAG_SLOW_MS", "150")
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    r_wait = client.get(
        "/api/vault/requests/wait?timeout_seconds=1&since_seq=0",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_wait.status_code == 200
    assert read_recent_diagnostics(hub_dir, since_minutes=15, component="workbench") == []

    # Errors (>=400) on the long-poll path must still be recorded (also exercises ValueError fallback)
    r_bad = client.get(
        "/api/vault/requests/wait?timeout_seconds=invalid&since_seq=0",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_bad.status_code == 422
    events = read_recent_diagnostics(hub_dir, since_minutes=15, component="workbench")
    assert any(
        e.get("ev") == "http_4xx"
        and e.get("status") == 422
        and e.get("path") == "/api/vault/requests/wait"
        for e in events
    )


def test_im_sessions_incremental_cache_handles_append_privacy_and_delete(tmp_path: Path) -> None:
    from context_eval.workbench_channels_vault import (
        _invalidate_im_sessions_cache,
        _list_im_sessions,
    )
    from context_hub.models import RawEventIn, now_ms

    hub_dir = tmp_path / "hub_sessions_cache"
    store = HubStore(hub_dir)
    db_path = hub_dir / "hub.sqlite3"
    _invalidate_im_sessions_cache(db_path)

    base_t = now_ms() - 60_000

    def _add_msg(sid: str, sname: str, idx: int, tier: str = "local_only", dt: int = 0) -> str:
        res = store.ingest_event(
            RawEventIn(
                source="chat.demo",
                kind="message",
                t_start=base_t + dt,
                t_end=base_t + dt,
                actor="peer",
                privacy={"tier": tier},
                content={"title": sname, "text": f"hello {sid} #{idx}"},
                context={"session_id": sid, "session_name": sname, "is_group": idx % 2 == 0},
                provenance={"connector": "demo-chat", "source_id": f"{sid}-{idx}"},
            )
        )
        return str(res["event"]["id"])

    ev_a1 = _add_msg("sess_alpha", "Alpha Room", 1, tier="local_only", dt=1000)
    _add_msg("sess_beta", "Beta Room", 1, tier="shareable", dt=2000)

    # 1. Cold build + warm cache hit return identical sessions
    cold = _list_im_sessions(db_path, source_filter="chat.demo")
    warm = _list_im_sessions(db_path, source_filter="chat.demo")
    assert cold == warm
    by_id = {s["session_id"]: s for s in cold}
    assert by_id["sess_alpha"]["message_count"] == 1
    assert by_id["sess_alpha"]["privacy_tier"] == "local_only"
    assert by_id["sess_beta"]["message_count"] == 1
    assert by_id["sess_beta"]["privacy_tier"] == "shareable"

    # 2. Append-only delta merges cleanly into existing session + adds new session
    _add_msg("sess_alpha", "Alpha Room", 2, tier="local_only", dt=5000)
    _add_msg("sess_gamma", "Gamma Room", 1, tier="redacted", dt=6000)
    after_append = _list_im_sessions(db_path, source_filter="chat.demo")
    by_id_app = {s["session_id"]: s for s in after_append}
    assert by_id_app["sess_alpha"]["message_count"] == 2
    assert by_id_app["sess_alpha"]["last_t_start"] == base_t + 5000
    assert by_id_app["sess_gamma"]["message_count"] == 1
    assert by_id_app["sess_gamma"]["privacy_tier"] == "redacted"

    # 3. Privacy tier change is detected automatically by covering-index probe (even without manual invalidate)
    store.update_raw_privacy(ev_a1, "shareable")
    after_priv = {s["session_id"]: s for s in _list_im_sessions(db_path, source_filter="chat.demo")}
    assert after_priv["sess_alpha"]["privacy_tier"] == "shareable"

    # 4. Soft-delete is detected automatically by covering-index probe
    store.delete_raw(ev_a1)
    after_del = {s["session_id"]: s for s in _list_im_sessions(db_path, source_filter="chat.demo")}
    assert after_del["sess_alpha"]["message_count"] == 1
    assert after_del["sess_alpha"]["privacy_tier"] == "local_only"

    # 5. Workbench endpoint /api/channels/chat/sessions/known reflects exact live state
    client = TestClient(create_workbench_app(hub_dir))
    r_known = client.get("/api/channels/chat/sessions/known?source=chat.demo")
    assert r_known.status_code == 200
    known_ids = {s["session_id"] for s in r_known.json()["sessions"]}
    assert known_ids == {"sess_alpha", "sess_beta", "sess_gamma"}


def test_ai_chat_sessions_incremental_cache_turns_search_privacy_and_delete(tmp_path: Path) -> None:
    from context_eval.workbench_channels_vault import _invalidate_ai_chat_cache
    from context_hub.models import RawEventIn, now_ms

    hub_dir = tmp_path / "hub_ai_chat_cache"
    store = HubStore(hub_dir)
    _invalidate_ai_chat_cache(hub_dir / "hub.sqlite3")
    base_t = now_ms() - 120_000

    def _add_turn(
        sid: str,
        idx: int,
        role: str,
        text: str,
        *,
        provider: str = "codex",
        project: str = "proj-alpha",
        tier: str = "local_only",
        dt: int = 0,
    ) -> str:
        res = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="turn",
                t_start=base_t + dt,
                t_end=base_t + dt,
                actor="self" if role == "user" else provider,
                project=project,
                privacy={"tier": tier},
                content={"title": f"turn-{idx}", "text": text, "role": role},
                context={"session_id": sid, "provider": provider, "role": role, "turn_index": idx},
                provenance={"connector": "ai_chat", "source_id": f"{sid}-{idx}-{dt}"},
            )
        )
        return str(res["event"]["id"])

    ev_s1_0 = _add_turn("ai_sess_1", 0, "user", "Build a fast incremental session index", dt=1000, tier="local_only")
    _add_turn("ai_sess_1", 1, "assistant", "Use covering index probe plus rowid delta", dt=2000, tier="local_only")
    _add_turn("ai_sess_2", 0, "user", "Review SQLite WAL checkpoint config", provider="cursor", project="proj-beta", dt=3000, tier="shareable")

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Cold + warm hit match identically
    r_cold = client.get("/api/channels/ai_chat/sessions")
    r_warm = client.get("/api/channels/ai_chat/sessions")
    assert r_cold.status_code == 200 and r_warm.status_code == 200
    assert r_cold.json() == r_warm.json()
    d0 = r_warm.json()
    assert d0["total_sessions"] == 2
    assert d0["total_turns"] == 3
    assert d0["by_provider"] == {"codex": 1, "cursor": 1}
    by_sid = {s["session_id"]: s for s in d0["sessions"]}
    assert by_sid["ai_sess_1"]["title"].startswith("Build a fast incremental session index")
    assert by_sid["ai_sess_1"]["privacy_state"] == "local_only"
    assert by_sid["ai_sess_1"]["turn_count"] == 2
    assert by_sid["ai_sess_1"]["user_turns"] == 1
    assert by_sid["ai_sess_1"]["preview"] == "Use covering index probe plus rowid delta"
    assert by_sid["ai_sess_2"]["preview"] != by_sid["ai_sess_2"]["title"]

    # 2. Append-only delta merges new turn into ai_sess_1 (becoming mixed) & adds ai_sess_3
    _add_turn("ai_sess_1", 2, "assistant", "UniqueTokenDeltaXYZ verified cleanly", dt=8000, tier="shareable")
    _add_turn("ai_sess_3", 0, "user", "Draft release notes", provider="codex", project="proj-alpha", dt=9000, tier="shareable")
    d1 = client.get("/api/channels/ai_chat/sessions").json()
    assert d1["total_sessions"] == 3
    assert d1["total_turns"] == 5
    by_sid1 = {s["session_id"]: s for s in d1["sessions"]}
    assert by_sid1["ai_sess_1"]["turn_count"] == 3
    assert by_sid1["ai_sess_1"]["privacy_state"] == "mixed"
    assert by_sid1["ai_sess_1"]["last_t_start"] == base_t + 8000
    assert by_sid1["ai_sess_1"]["title"] == "UniqueTokenDeltaXYZ verified cleanly"
    assert not by_sid1["ai_sess_1"]["preview"]
    assert "ai_sess_3" in by_sid1

    # 3. FTS5 search & mid-word substring fallback preserve full session stats
    r_fts = client.get("/api/channels/ai_chat/sessions", params={"q": "UniqueTokenDeltaXYZ"}).json()
    assert [s["session_id"] for s in r_fts["sessions"]] == ["ai_sess_1"]
    assert r_fts["sessions"][0]["turn_count"] == 3
    assert r_fts["sessions"][0]["privacy_state"] == "mixed"

    r_sub = client.get("/api/channels/ai_chat/sessions", params={"q": "TokenDelta"}).json()
    assert [s["session_id"] for s in r_sub["sessions"]] == ["ai_sess_1"]

    # 4. Single-session turns lookup uses cached rowids in order & handles unknown session cleanly
    r_turns = client.get("/api/channels/ai_chat/session/ai_sess_1/turns")
    assert r_turns.status_code == 200
    turns_body = r_turns.json()
    assert turns_body["total_turns"] == 3
    assert [t["turn_index"] for t in turns_body["turns"]] == [0, 1, 2]
    assert turns_body["turns"][0]["role"] == "user"
    assert client.get("/api/channels/ai_chat/session/nonexistent_sid/turns").json()["total_turns"] == 0

    # 5. Session privacy toggle invalidates cache and immediately reflects new state
    r_priv = client.post(
        "/api/channels/ai_chat/session/privacy",
        json={"session_id": "ai_sess_1", "tier": "shareable"},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r_priv.status_code == 200
    assert r_priv.json()["updated"] == 3
    by_sid2 = {s["session_id"]: s for s in client.get("/api/channels/ai_chat/sessions").json()["sessions"]}
    assert by_sid2["ai_sess_1"]["privacy_state"] == "shareable"
    assert by_sid2["ai_sess_1"]["title"] == "Build a fast incremental session index"
    assert by_sid2["ai_sess_1"]["preview"] == "UniqueTokenDeltaXYZ verified cleanly"

    # 6. External soft-delete is detected automatically by covering-index probe
    store.delete_raw(ev_s1_0)
    by_sid3 = {s["session_id"]: s for s in client.get("/api/channels/ai_chat/sessions").json()["sessions"]}
    assert by_sid3["ai_sess_1"]["turn_count"] == 2

    # 7. Late backfill, private material and tool output do not displace the visible latest reply.
    _add_turn("ai_sess_1", 3, "assistant", "Earlier backfill", dt=5100, tier="shareable")
    _add_turn("ai_sess_1", 4, "tool", "Internal tool log", dt=11000, tier="shareable")
    _add_turn("ai_sess_1", 5, "user", "Owner-only draft", dt=12000, tier="local_only")
    rows = client.get("/api/channels/ai_chat/sessions").json()["sessions"]
    assert rows[0]["privacy_state"] == "mixed" and rows[0]["title"] == "Use covering index probe plus rowid delta"
    assert rows[0]["preview"] == "UniqueTokenDeltaXYZ verified cleanly"
    _invalidate_ai_chat_cache(hub_dir / "hub.sqlite3")
    assert rows == client.get("/api/channels/ai_chat/sessions").json()["sessions"]


def test_command_palette_and_ai_chat_fts_survive_multichunk_rowid_drift_and_route_nav(tmp_path: Path) -> None:
    from context_hub.models import MemoryCurationIn, RawEventIn, now_ms

    hub_dir = tmp_path / "hub_fts_drift"
    store = HubStore(hub_dir)
    base_t = now_ms() - 60_000

    # 1. Seed a long multi-chunk raw event first so raw_fts.rowid deliberately diverges from raw_events.rowid
    long_chunks = "\n\n".join(f"Paragraph {i}: filler documentation text about architecture." for i in range(260))
    store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=base_t,
            t_end=base_t,
            actor="self",
            privacy={"tier": "shareable"},
            content={"title": "Long Spec", "text": long_chunks},
            provenance={"connector": "browser", "source_id": "drift-long-1"},
        )
    )
    # Decoy row sitting at raw_events.rowid = 2
    store.ingest_event(
        RawEventIn(
            source="clipboard",
            kind="clip",
            t_start=base_t + 1000,
            t_end=base_t + 1000,
            actor="self",
            privacy={"tier": "shareable"},
            content={"title": "Unrelated Clip", "text": "completely unrelated grocery note"},
            provenance={"connector": "clipboard", "source_id": "drift-decoy-1"},
        )
    )
    # Target ai_chat turn containing unique token after multi-chunk rowid drift
    ev_target = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="turn",
            t_start=base_t + 2000,
            t_end=base_t + 2000,
            actor="self",
            project="proj-drift",
            privacy={"tier": "shareable"},
            content={"title": "Beacon Thread", "text": "Investigate ZirconiumBeaconToken latency", "role": "user"},
            context={"session_id": "sess_beacon", "provider": "codex", "role": "user", "turn_index": 0},
            provenance={"connector": "ai_chat", "source_id": "drift-ai-1"},
        )
    )
    store.save_manual_memory(
        MemoryCurationIn(
            title="ZirconiumBeaconToken Guideline",
            body="Always verify FTS joins via raw_id.",
            kind="workflow",
            project="proj-drift",
            evidence_ids=[ev_target["event"]["id"]],
        )
    )

    client = TestClient(create_workbench_app(hub_dir))

    # Command palette must hit the real target event & memory, never the decoy row, with accurate nav targets
    r_cmd = client.get("/api/command/search", params={"q": "ZirconiumBeaconToken", "limit": 20})
    assert r_cmd.status_code == 200
    items = r_cmd.json()["items"]
    assert all("Unrelated Clip" not in it["title"] for it in items)
    mem_hits = [it for it in items if it["group"] == "记忆与决策"]
    assert mem_hits and mem_hits[0]["nav"] == "memory"
    ai_hits = [it for it in items if it["nav"] == "ai_chat"]
    assert ai_hits and ai_hits[0].get("session_id") == "sess_beacon"
    assert "ZirconiumBeaconToken" in ai_hits[0]["body"]

    # AI chat keyword search must also find sess_beacon accurately across drifted FTS rowids
    r_ai = client.get("/api/channels/ai_chat/sessions", params={"q": "ZirconiumBeaconToken"})
    assert r_ai.status_code == 200
    assert [s["session_id"] for s in r_ai.json()["sessions"]] == ["sess_beacon"]


def test_render_safe_markdown_tables_and_h4_h6_xss_safe() -> None:
    import subprocess

    core_js = (
        Path(__file__).resolve().parents[1]
        / "packages"
        / "eval"
        / "src"
        / "context_eval"
        / "workbench_assets"
        / "core.js"
    )
    script = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(core_js))}, 'utf8');
const ctx = {{ window: {{}}, document: {{}}, localStorage: {{ getItem: () => null, setItem: () => {{}} }} }};
vm.createContext(ctx);
// Extract esc + markdown helpers cleanly
const start = src.indexOf('function esc(');
const escEnd = src.indexOf('\\nfunction ', start + 1);
const mdStart = src.indexOf('function _mdInline(');
const mdEnd = src.indexOf('function channelIconSvg(');
vm.runInContext(src.slice(start, escEnd) + '\\n' + src.slice(mdStart, mdEnd), ctx);

const sample = [
  '#### Section Four',
  '##### Section Five',
  '| Metric | Before | After |',
  '| :--- | :---: | ---: |',
  '| Latency | 1200ms | **20ms** |',
  '| XSS | <script>alert(1)</script> | `safe` |',
].join('\\n');
const html = ctx.renderSafeMarkdown(sample);
console.log(html);
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    out = res.stdout
    assert "<h4>Section Four</h4>" in out
    assert "<h5>Section Five</h5>" in out
    assert '<div class="md-table-wrap"><table><thead><tr>' in out
    assert '<th style="text-align:center;">Before</th>' in out
    assert '<th style="text-align:right;">After</th>' in out
    assert "<strong>20ms</strong>" in out
    assert "<code>safe</code>" in out
    assert "<script>" not in out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out


def test_connector_feeds_incremental_cache_handles_append_privacy_and_delete(tmp_path: Path) -> None:
    from context_eval.workbench_channels_vault import _invalidate_connector_feeds_cache
    from context_hub.models import RawEventIn, now_ms

    hub_dir = tmp_path / "hub_feeds_cache"
    store = HubStore(hub_dir)
    _invalidate_connector_feeds_cache(hub_dir / "hub.sqlite3")
    base_t = now_ms() - 90_000

    def _add_feed(kind: str, sid: str, text: str, *, tier: str = "local_only", dt: int = 0, art_id: str | None = None) -> str:
        ctx: dict[str, str] = {"author": "author_a"}
        if art_id:
            ctx["article_id"] = art_id
            ctx["article_title"] = "Architecture Deep Dive"
        res = store.ingest_event(
            RawEventIn(
                source="chat.feed_demo",
                kind=kind,
                t_start=base_t + dt,
                t_end=base_t + dt,
                actor="author_a",
                privacy={"tier": tier},
                content={"title": f"title-{sid}", "text": text},
                context=ctx,
                provenance={"connector": "demo-feed", "source_id": sid},
            )
        )
        return str(res["event"]["id"])

    ev_m1 = _add_feed("moment_post", "m1", "First moment post", tier="local_only", dt=1000)
    _add_feed("article_read", "a1", "Part one paragraph.", tier="local_only", dt=2000, art_id="art_demo_1")
    # Non-feed row should be ignored
    _add_feed("message", "msg1", "Regular chat message", tier="local_only", dt=2500)

    client = TestClient(create_workbench_app(hub_dir))

    # 1. Cold + warm cache return identical payload
    r_cold = client.get("/api/channels/chat/feeds", params={"source": "chat.feed_demo"})
    r_warm = client.get("/api/channels/chat/feeds", params={"source": "chat.feed_demo"})
    assert r_cold.status_code == 200 and r_warm.status_code == 200
    assert r_cold.json() == r_warm.json()
    d0 = r_warm.json()
    assert d0["counts"]["moments"] == 1
    assert d0["counts"]["articles"] == 1
    assert d0["counts"]["total"] == 2
    assert d0["articles"][0]["chunk_count"] == 1

    # 2. Append-only delta adds a favorite_item + second article chunk
    _add_feed("favorite_item", "f1", "Saved reference link", tier="shareable", dt=5000)
    _add_feed("article_read", "a2", "Part two paragraph.", tier="shareable", dt=6000, art_id="art_demo_1")
    d1 = client.get("/api/channels/chat/feeds", params={"source": "chat.feed_demo"}).json()
    assert d1["counts"]["favorites"] == 1
    assert d1["counts"]["total"] == 3
    assert d1["articles"][0]["chunk_count"] == 2
    assert "Part two paragraph." in d1["articles"][0]["text"]
    assert d1["articles"][0]["privacy_tier"] == "shareable"

    # 3. Privacy flip detected automatically by covering-index probe
    store.update_raw_privacy(ev_m1, "shareable")
    d2 = client.get("/api/channels/chat/feeds", params={"source": "chat.feed_demo", "surface": "moments"}).json()
    assert d2["items"][0]["privacy_tier"] == "shareable"

    # 4. Soft-delete detected automatically by covering-index probe
    store.delete_raw(ev_m1)
    d3 = client.get("/api/channels/chat/feeds", params={"source": "chat.feed_demo"}).json()
    assert d3["counts"]["moments"] == 0
    assert d3["counts"]["total"] == 2


def test_fidelity_inspector_targeted_fetch_preserves_quotes_and_exchange_window(tmp_path: Path) -> None:
    from context_eval.fidelity import inspect_compression_fidelity
    from context_hub.models import CurationBatchIn, DecisionCurationIn, RawEventIn, now_ms

    hub_dir = tmp_path / "hub_fidelity_fast"
    store = HubStore(hub_dir)
    base_t = now_ms() - 60_000

    # Seed unrelated filler events that must not slow down or pollute fidelity inspection
    for i in range(25):
        store.ingest_event(
            RawEventIn(
                source="browser",
                kind="page_visit",
                t_start=base_t + i * 100,
                t_end=base_t + i * 100,
                actor="self",
                privacy={"tier": "shareable"},
                content={"title": f"Filler {i}", "text": f"Unrelated browsing page {i}"},
                provenance={"connector": "browser", "source_id": f"fill-{i}"},
            )
        )

    # Seed a 3-turn ai_chat exchange inside the same episode
    turns = []
    for idx, (actor, role, txt) in enumerate(
        [
            ("self", "user", "Should we enable SQLite WAL mode for local storage v2.4?"),
            ("codex", "assistant", "Yes, SQLite WAL mode v2.4 improves concurrent reader throughput."),
            ("self", "user", "Confirmed, keep SQLite WAL mode v2.4 enabled by default."),
        ]
    ):
        ev = store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="turn",
                t_start=base_t + 10_000 + idx * 1000,
                t_end=base_t + 10_000 + idx * 1000,
                actor=actor,
                project="proj-fid",
                privacy={"tier": "shareable"},
                content={"title": f"turn-{idx}", "text": txt, "role": role},
                context={"session_id": "fid_sess_1", "provider": "codex", "role": role, "turn_index": idx},
                provenance={"connector": "ai_chat", "source_id": f"fid-turn-{idx}"},
            )
        )
        turns.append(ev["event"]["id"])

    ep_id = store.get_raw(turns[1], agent=True)["episode_id"]
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            episode_ids=[ep_id] if ep_id else [],
            decisions=[
                DecisionCurationIn(
                    project="proj-fid",
                    topic="storage_wal_mode",
                    statement="Keep SQLite WAL mode v2.4 enabled by default.",
                    evidence_ids=[turns[1], turns[2]],
                )
            ],
        )
    )

    rep = inspect_compression_fidelity(hub_dir, include_quotes=True, project="proj-fid")
    assert rep.avg_claim_support_rate == 1.0
    assert len(rep.items) == 1
    q0 = rep.items[0].evidence_quotes[0]
    assert q0["raw_id"] == turns[1]
    roles = [w["role"] for w in q0["exchange_window"]]
    assert roles == ["prev_context", "cited", "next_context"]


def test_memory_library_artifacts_kind_never_truncated_by_episodes_and_hides_superseded(
    tmp_path: Path,
) -> None:
    from context_hub.models import (
        CurationBatchIn,
        DecisionCurationIn,
        MemoryCurationIn,
        RawEventIn,
        now_ms,
    )

    hub_dir = tmp_path / "hub_mem_library"
    store = HubStore(hub_dir)
    old_t = now_ms() - 86_400_000 * 10

    ev_old = store.ingest_event(
        RawEventIn(
            source="notes.markdown",
            kind="note",
            t_start=old_t,
            t_end=old_t,
            actor="self",
            project="proj-lib",
            privacy={"tier": "shareable"},
            content={"title": "Old Architecture Note", "text": "Use deterministic local indexes."},
            provenance={"connector": "notes", "source_id": "old-note-1"},
        )
    )["event"]["id"]

    # Create an initial decision, then supersede it so 1 superseded + 1 active decision exist
    b1 = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="proj-lib",
                    topic="cache_engine",
                    statement="Initial cache engine draft v1.",
                    evidence_ids=[ev_old],
                    valid_at=old_t,
                )
            ],
            memories=[
                MemoryCurationIn(
                    kind="preference",
                    scope="global",
                    title="Older Durable Preference",
                    body="Always preserve older durable memories regardless of episode count.",
                    evidence_ids=[ev_old],
                )
            ],
        )
    )
    old_dec_id = b1["committed"]["decisions"][0]
    old_mem_id = b1["committed"]["memories"][0]
    b2 = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="proj-lib",
                    topic="cache_engine",
                    statement="Final cache engine v2 superseding v1.",
                    supersedes_decision_id=old_dec_id,
                    evidence_ids=[ev_old],
                    valid_at=old_t + 1000,
                )
            ],
        )
    )
    new_dec_id = b2["committed"]["decisions"][0]

    # Backdate old decision/memory timestamps and insert 170 newer pending episodes
    with store._tx(True) as conn:
        conn.execute("UPDATE decisions SET created_at=?, updated_at=?", (old_t, old_t))
        conn.execute("UPDATE memories SET created_at=?, updated_at=?", (old_t, old_t))
        recent_base = now_ms() - 10_000
        ep_rows = [
            (
                f"ep_flood_{i:03d}",
                recent_base + i,
                recent_base + i,
                "browser",
                "proj-lib",
                f"Pending Episode {i}",
                "",
                "pending_curation",
                "shareable",
                recent_base + i,
                recent_base + i,
            )
            for i in range(170)
        ]
        conn.executemany(
            """INSERT INTO episodes(
                   id, t_start, t_end, primary_source, project, title, summary,
                   status, privacy_tier, created_at, updated_at
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ep_rows,
        )

    client = TestClient(create_workbench_app(hub_dir))

    # 1. kind=artifacts returns 100% active decisions + memories with zero episodes and zero truncation
    r_art = client.get("/api/timeline/memory?range=all&kind=artifacts&limit=500")
    assert r_art.status_code == 200
    art_data = r_art.json()
    art_items = art_data["items"]
    assert all(x["artifact_type"] in {"decision", "memory"} for x in art_items)
    art_ids = {x["id"] for x in art_items}
    assert new_dec_id in art_ids
    assert old_mem_id in art_ids
    assert old_dec_id not in art_ids  # superseded hidden by default
    assert len(art_items) == (
        art_data["summary"]["decisions_active"] + art_data["summary"]["memories_active"]
    )

    # 2. include_dismissed=true reveals superseded decision with clear reason
    r_inc = client.get(
        "/api/timeline/memory?range=all&kind=artifacts&limit=500&include_dismissed=true"
    )
    assert r_inc.status_code == 200
    inc_by_id = {x["id"]: x for x in r_inc.json()["items"]}
    assert old_dec_id in inc_by_id
    assert inc_by_id[old_dec_id]["dismissed"] is True
    assert inc_by_id[old_dec_id]["dismiss_reason"] == "已被新决策替代"

    # 3. Even kind=all with 170 newer episodes does not crowd out formal period_distilled items
    r_all = client.get("/api/timeline/memory?range=all&kind=all&limit=160")
    assert r_all.status_code == 200
    all_ids = {x["id"] for x in r_all.json()["items"]}
    assert new_dec_id in all_ids
    assert old_mem_id in all_ids


def test_connector_feeds_partial_index_used_by_sqlite_planner(tmp_path: Path) -> None:
    import sqlite3

    from context_eval.workbench_channels_vault import _CONNECTOR_FEED_KINDS_SQL

    hub_dir = tmp_path / "hub_feed_idx"
    HubStore(hub_dir)
    create_workbench_app(hub_dir)

    conn = sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True)
    try:
        idx_names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='raw_events'"
            ).fetchall()
        }
        assert "idx_raw_active_feed_kind_time" in idx_names

        plan = " ".join(
            str(r[3])
            for r in conn.execute(
                f"""EXPLAIN QUERY PLAN
                    SELECT id, source, kind, t_start
                    FROM raw_events
                    WHERE deleted = 0 AND kind IN {_CONNECTOR_FEED_KINDS_SQL}
                    ORDER BY t_start DESC LIMIT 2000"""
            ).fetchall()
        )
        assert "idx_raw_active_feed_kind_time" in plan
    finally:
        conn.close()


def test_debug_query_single_search_returns_pack_superseded_and_raw_hits(
    tmp_path: Path, monkeypatch
) -> None:
    from context_hub.models import CurationBatchIn, DecisionCurationIn, RawEventIn, now_ms

    hub_dir = tmp_path / "hub_debug_single"
    store = HubStore(hub_dir)
    t0 = now_ms() - 5000
    ev_id = store.ingest_event(
        RawEventIn(
            source="notes.markdown",
            kind="note",
            t_start=t0,
            t_end=t0,
            actor="self",
            project="proj-dbg",
            privacy={"tier": "shareable"},
            content={
                "title": "QuartzRouter Deployment Spec",
                "text": "QuartzRouter uses deterministic single-pass routing v2.",
            },
            provenance={"connector": "notes", "source_id": "qr-1"},
        )
    )["event"]["id"]

    b1 = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="proj-dbg",
                    topic="quartz_router_mode",
                    statement="QuartzRouter uses legacy dual-pass routing v1.",
                    evidence_ids=[ev_id],
                    valid_at=t0,
                )
            ],
        )
    )
    old_dec = b1["committed"]["decisions"][0]
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="proj-dbg",
                    topic="quartz_router_mode",
                    statement="QuartzRouter uses deterministic single-pass routing v2.",
                    supersedes_decision_id=old_dec,
                    evidence_ids=[ev_id],
                    valid_at=t0 + 1000,
                )
            ],
        )
    )

    call_count = 0
    orig_impl = HubStore._search_context_impl

    def _counting_impl(self, *args, **kwargs):
        nonlocal call_count
        call_count += 1
        return orig_impl(self, *args, **kwargs)

    monkeypatch.setattr(HubStore, "_search_context_impl", _counting_impl)

    client = TestClient(create_workbench_app(hub_dir))
    r = client.post(
        "/api/debug/query",
        json={"query": "QuartzRouter single-pass routing", "max_tokens": 1200, "limit": 10},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r.status_code == 200
    data = r.json()
    assert call_count == 1
    assert data["pack"]["active_decisions"]
    assert any(h["id"] == ev_id for h in data["raw_search_hits"])


def test_agent_visibility_grouped_query_and_status_cache_and_browser_covering_index(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    from context_eval import workbench_channels_vault as wcv
    from context_eval.agent_connect import build_agent_visibility_snapshot
    from context_hub.models import RawEventIn, now_ms

    hub_dir = tmp_path / "hub_vis_and_browser_idx"
    store = HubStore(hub_dir)
    base_t = now_ms() - 60_000
    events = [
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=base_t + 1000,
            t_end=base_t + 1000,
            actor="self",
            privacy={"tier": "shareable"},
            content={"title": "Docs", "text": "Docs page"},
            provenance={"connector": "browser-history", "source_id": "b1"},
        ),
        RawEventIn(
            source="browser",
            kind="clip_selection",
            t_start=base_t + 2000,
            t_end=base_t + 2000,
            actor="self",
            privacy={"tier": "local_only"},
            content={"title": "Clip", "text": "Clipped text"},
            provenance={"connector": "browser-mv3", "source_id": "b2"},
        ),
        RawEventIn(
            source="notes.markdown",
            kind="note",
            t_start=base_t + 3000,
            t_end=base_t + 3000,
            actor="self",
            privacy={"tier": "shareable"},
            content={"title": "Note A", "text": "Connector shareable"},
            provenance={"connector": "notes-plugin", "source_id": "n1"},
        ),
        RawEventIn(
            source="chat.demo",
            kind="message",
            t_start=base_t + 4000,
            t_end=base_t + 4000,
            actor="peer",
            privacy={"tier": "local_only"},
            content={"title": "DM", "text": "Connector local"},
            provenance={"connector": "demo-chat", "source_id": "c1"},
        ),
    ]
    for ev in events:
        store.ingest_event(ev, write_l0=False)

    # 1. Single grouped query produces exact shareable/local & connector counts
    vis = build_agent_visibility_snapshot(hub_dir)
    assert vis["raw_shareable"] == 2
    assert vis["raw_local_only"] == 2
    assert vis["connector_shareable"] == 1
    assert vis["connector_local_only"] == 1

    # 2. Browser covering index exists & eliminates temp B-tree sort in _browser_breakdown()
    create_workbench_app(hub_dir)
    conn = sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True)
    try:
        plan = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT kind, connector, COUNT(*) AS cnt, MAX(t_start) AS last_ts
                   FROM raw_events
                   WHERE deleted = 0 AND source = 'browser'
                   GROUP BY kind, connector"""
            ).fetchall()
        )
        assert "idx_raw_active_browser_breakdown" in plan
        assert "COVERING INDEX" in plan
    finally:
        conn.close()

    bk = wcv._browser_breakdown(hub_dir / "hub.sqlite3")
    assert bk["by_kind"] == {"page_visit": 1, "clip_selection": 1}
    assert bk["by_connector"]["browser-mv3"]["count"] == 1
    assert bk["by_connector"]["browser-history"]["count"] == 1
    assert bk["mv3_connected"] is True

    # 3. /api/agents/status reuses cache on repeat calls and bypasses on refresh=true
    calls = 0
    orig_status = wcv.get_agents_connect_status

    def _counting_status(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_status(*args, **kwargs)

    monkeypatch.setattr(wcv, "get_agents_connect_status", _counting_status)
    client = TestClient(create_workbench_app(hub_dir))
    r1 = client.get("/api/agents/status")
    r2 = client.get("/api/agents/status")
    assert r1.status_code == 200 and r2.status_code == 200
    assert calls == 1
    r3 = client.get("/api/agents/status?refresh=true")
    assert r3.status_code == 200
    assert calls == 2


def test_rec136_unified_im_cache_plugin_counts_tail_log_and_pulse_plan(
    tmp_path: Path, monkeypatch
) -> None:
    """REC-136: verify unified IM cache, plugin counts reuse + tail-seek log, and pulse today_by_src plan."""
    import sqlite3

    from context_eval import workbench_channels_vault as wcv
    from context_eval.plugin_manager import PluginManager
    from context_hub.models import RawEventIn, now_ms

    hub_dir = tmp_path / "hub_rec136"
    store = HubStore(hub_dir)
    db_path = hub_dir / "hub.sqlite3"
    wcv._invalidate_im_sessions_cache(db_path)

    base_t = now_ms() - 30_000
    for src, sid, sname, dt in (
        ("chat.alpha", "s_a1", "Alpha Room", 1000),
        ("chat.beta", "s_b1", "Beta Room", 2000),
    ):
        store.ingest_event(
            RawEventIn(
                source=src,
                kind="message",
                t_start=base_t + dt,
                t_end=base_t + dt,
                actor="peer",
                privacy={"tier": "local_only"},
                content={"title": sname, "text": f"msg in {sname}"},
                context={"session_id": sid, "session_name": sname, "is_group": False},
                provenance={"connector": f"{src}-conn", "source_id": f"{sid}-1"},
            ),
            write_l0=False,
        )

    client = TestClient(create_workbench_app(hub_dir))

    # 1. pulse today_by_src query plan uses range SEARCH on idx_raw_active_time_source (GROUP BY +source)
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        plan = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT source, COUNT(*) AS cnt
                   FROM raw_events WHERE deleted = 0 AND t_start >= ?
                   GROUP BY +source""",
                (base_t,),
            ).fetchall()
        )
        assert "idx_raw_active_time_source" in plan
        assert "SEARCH" in plan
    finally:
        conn.close()

    # 2. Unified canonical IM cache serves ?source=<ns> without creating duplicate cache buckets
    all_sess = wcv._list_im_sessions(db_path)
    assert {s["session_id"] for s in all_sess} == {"s_a1", "s_b1"}
    alpha_sess = wcv._list_im_sessions(db_path, source_filter="chat.alpha")
    beta_sess = wcv._list_im_sessions(db_path, source_filter="chat.beta")
    assert [s["session_id"] for s in alpha_sess] == ["s_a1"]
    assert [s["session_id"] for s in beta_sess] == ["s_b1"]
    resolved_prefix = str(db_path.resolve())
    with wcv._IM_SESSIONS_CACHE_LOCK:
        buckets = [k[1] for k in wcv._IM_SESSIONS_CACHE if k[0] == resolved_prefix]
    assert buckets == [""]

    # 3. /api/channels/chat/sessions/known reuses channels_ro_db snapshot on repeat calls & refreshes on write
    r_st = client.get("/api/channels/status")
    assert r_st.status_code == 200
    orig_get_by_key = wcv._get_im_sessions_by_key
    by_key_calls = 0

    def _counting_get_by_key(*args, **kwargs):
        nonlocal by_key_calls
        by_key_calls += 1
        return orig_get_by_key(*args, **kwargs)

    monkeypatch.setattr(wcv, "_get_im_sessions_by_key", _counting_get_by_key)
    r_k1 = client.get("/api/channels/chat/sessions/known?source=chat.alpha")
    assert r_k1.status_code == 200
    assert [s["session_id"] for s in r_k1.json()["sessions"]] == ["s_a1"]
    assert by_key_calls == 0  # Zero DB scan: served straight from channels_ro_db PRAGMA data_version cache

    # Insert a new session -> PRAGMA data_version bumps -> known endpoint reflects it automatically
    store.ingest_event(
        RawEventIn(
            source="chat.alpha",
            kind="message",
            t_start=base_t + 5000,
            t_end=base_t + 5000,
            actor="peer",
            privacy={"tier": "shareable"},
            content={"title": "Alpha 2", "text": "fresh msg"},
            context={"session_id": "s_a2", "session_name": "Alpha Two", "is_group": True},
            provenance={"connector": "chat.alpha-conn", "source_id": "s_a2-1"},
        ),
        write_l0=False,
    )
    r_k2 = client.get("/api/channels/chat/sessions/known?source=chat.alpha")
    assert r_k2.status_code == 200
    assert {s["session_id"] for s in r_k2.json()["sessions"]} == {"s_a1", "s_a2"}
    assert by_key_calls == 1

    # 4. PluginManager._read_log_tail handles large logs in O(1) tail seek & channels_status skips _source_event_counts
    big_log = tmp_path / "big_plugin.log"
    big_log.write_text("\n".join(f"line-{i:04d}-" + ("x" * 120) for i in range(600)) + "\n", encoding="utf-8")
    tail = PluginManager._read_log_tail(big_log, max_lines=25, max_bytes=16384)
    tail_lines = tail.splitlines()
    assert len(tail_lines) == 25
    assert tail_lines[0].startswith("line-0575-")
    assert tail_lines[-1].startswith("line-0599-")

    def _forbid_redundant_counts(self):
        raise AssertionError("PluginManager._source_event_counts should not run inside /api/channels/status")

    monkeypatch.setattr(PluginManager, "_source_event_counts", _forbid_redundant_counts)
    r_st2 = client.get("/api/channels/status?refresh=true")
    assert r_st2.status_code == 200


def test_rec138_timeline_batched_evidence_registry_ttl_cache_and_plugins_reuse(
    tmp_path: Path, monkeypatch
) -> None:
    """REC-138: verify batched timeline evidence + exact >30 episode counts, registry TTL/fallback, and /api/plugins reuse."""
    import io
    import urllib.error
    import urllib.request

    from context_eval.plugin_manager import PluginManager
    from context_hub.models import (
        CurationBatchIn,
        DecisionCurationIn,
        MemoryCurationIn,
        RawEventIn,
        now_ms,
    )

    hub_dir = tmp_path / "hub_rec138"
    store = HubStore(hub_dir)
    base_t = now_ms() - 60_000

    # Create 35 raw events in one episode to verify window COUNT(*) returns exact 35 while samples cap at 30
    raw_ids: list[str] = []
    for i in range(35):
        res = store.ingest_event(
            RawEventIn(
                source="browser",
                kind="page_visit",
                t_start=base_t + i * 1000,
                t_end=base_t + i * 1000,
                actor="self",
                privacy={"tier": "shareable"},
                content={"title": f"Doc {i}", "text": f"Long body #{i} " + ("abc " * 200)},
                provenance={"connector": "browser-history", "source_id": f"rec138-ev-{i}"},
            ),
            write_l0=False,
        )
        raw_ids.append(str(res["event"]["id"]))

    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO episodes (id, title, summary, overview, primary_source, privacy_tier,
                                     status, t_start, t_end, created_at, updated_at)
               VALUES ('ep_rec138', 'Big Episode', 'Summary', 'Overview', 'browser', 'shareable',
                       'pending_curation', ?, ?, ?, ?)""",
            (base_t, base_t + 34_000, base_t, base_t + 34_000),
        )
        conn.executemany(
            "INSERT INTO episode_events (episode_id, raw_id) VALUES ('ep_rec138', ?)",
            [(rid,) for rid in raw_ids],
        )

    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="owner",
            memories=[
                MemoryCurationIn(
                    kind="preference",
                    title="Pref A",
                    body="Prefer concise answers",
                    scope="global",
                    privacy_tier="shareable",
                    evidence_ids=[raw_ids[0], raw_ids[1]],
                )
            ],
            decisions=[
                DecisionCurationIn(
                    project="proj-rec138",
                    topic="dec_rec138",
                    statement="Batch evidence queries cleanly",
                    privacy_tier="shareable",
                    evidence_ids=[raw_ids[2]],
                    valid_at=base_t,
                )
            ],
        )
    )

    client = TestClient(create_workbench_app(hub_dir))
    r_tl = client.get("/api/timeline/memory?range=all&kind=all&limit=80")
    assert r_tl.status_code == 200
    items = r_tl.json()["items"]
    by_id = {it["id"]: it for it in items}
    assert "ep_rec138" in by_id
    assert by_id["ep_rec138"]["evidence_count"] == 35
    assert len(by_id["ep_rec138"]["evidence_ids"]) == 24
    dec_item = next(it for it in items if it["artifact_type"] == "decision")
    mem_item = next(it for it in items if it["artifact_type"] == "memory")
    assert dec_item["evidence_count"] == 1
    assert mem_item["evidence_count"] == 2

    # 2. Registry catalog HTTP TTL cache + refresh=true bypass + stale fallback on network outage
    with PluginManager._REGISTRY_CACHE_LOCK:
        PluginManager._REGISTRY_CACHE.clear()
    fetch_calls = 0
    fail_mode = {"fail": False}

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def _fake_urlopen(req, timeout=15.0):
        nonlocal fetch_calls
        fetch_calls += 1
        if fail_mode["fail"]:
            raise urllib.error.URLError("offline")
        payload = json.dumps({"name": "Demo", "plugins": [{"id": f"p-{fetch_calls}"}]}).encode("utf-8")
        return _FakeResp(payload)

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    reg_url = "https://registry.example.test/rec138/registry.json"
    c1 = client.get(f"/api/plugins/registries/catalog?url={reg_url}")
    c2 = client.get(f"/api/plugins/registries/catalog?url={reg_url}")
    assert c1.status_code == 200 and c2.status_code == 200
    assert fetch_calls == 1
    assert c2.json()["plugins"][0]["id"] == "p-1"

    # Explicit refresh=true bypasses TTL cache
    c3 = client.get(f"/api/plugins/registries/catalog?url={reg_url}&refresh=true")
    assert c3.status_code == 200
    assert fetch_calls == 2
    assert c3.json()["plugins"][0]["id"] == "p-2"

    # Network error during refresh gracefully serves cached catalog instead of failing 400
    fail_mode["fail"] = True
    c4 = client.get(f"/api/plugins/registries/catalog?url={reg_url}&refresh=true")
    assert c4.status_code == 200
    assert c4.json()["plugins"][0]["id"] == "p-2"

    # 3. GET /api/plugins reuses cached channels_ro_db inventory without calling _source_event_counts
    assert client.get("/api/channels/status").status_code == 200

    def _forbid_plugin_counts(self):
        raise AssertionError("PluginManager._source_event_counts should not run when channels_ro_db cache is warm")

    monkeypatch.setattr(PluginManager, "_source_event_counts", _forbid_plugin_counts)
    r_pl = client.get("/api/plugins")
    assert r_pl.status_code == 200


def test_rec141_swr_cache_refresh_and_menubar_pulse_incremental_delta(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3
    import time

    import context_eval.workbench_channels_vault as wcv
    from context_hub.models import RawEventIn, now_ms

    hub_dir = tmp_path / "hub_rec141"
    store = HubStore(hub_dir)
    t0 = now_ms()
    store.ingest_event(
        RawEventIn(
            source="demo.im",
            kind="message",
            t_start=t0,
            t_end=t0,
            actor="peer",
            context={"session_id": "room-1", "session_name": "Room One"},
            content={"title": "Hello", "text": "Initial message"},
            provenance={"connector": "demo-im-plugin", "source_id": "rec141-m1"},
        )
    )
    ev_chat = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=t0 + 1000,
            t_end=t0 + 1000,
            actor="self",
            context={"session_id": "chat-1", "provider": "codex", "role": "user"},
            content={"title": "Prompt", "text": "Check incremental pulse"},
            provenance={"connector": "codex", "source_id": "rec141-c1"},
        )
    )

    db_path = hub_dir / "hub.sqlite3"
    wcv._invalidate_im_sessions_cache(db_path)

    # 1. Cold build uses PRAGMA data_version + IM-scoped signature (ZERO full-table _probe_raw_events_state calls)
    probe_calls = 0
    orig_probe = wcv._probe_raw_events_state

    def _counting_probe(conn):
        nonlocal probe_calls
        probe_calls += 1
        return orig_probe(conn)

    monkeypatch.setattr(wcv, "_probe_raw_events_state", _counting_probe)
    by_key = wcv._get_im_sessions_by_key(db_path)
    assert ("room-1", "demo.im") in by_key
    assert probe_calls == 0

    # 2. Stale TTL triggers non-blocking SWR background refresh instead of foreground full scan
    # Compute relative to time.monotonic() so freshly-booted Linux CI VMs (uptime < 1800s) still trip TTL.
    cache_key = (str(db_path.resolve()), "")
    with wcv._IM_SESSIONS_CACHE_LOCK:
        wcv._IM_SESSIONS_CACHE[cache_key]["built_at"] = (
            time.monotonic() - wcv._IM_SESSIONS_CACHE_TTL_SEC - 10.0
        )

    scheduled: list[tuple[str, str]] = []
    monkeypatch.setattr(
        wcv,
        "_schedule_im_sessions_refresh",
        lambda _p, ck, _b: scheduled.append(ck),
    )

    probe_calls = 0
    by_key_hit = wcv._get_im_sessions_by_key(db_path)
    assert ("room-1", "demo.im") in by_key_hit
    assert probe_calls == 0
    assert scheduled == [cache_key]

    # Delta append while TTL is stale merges incrementally + schedules background refresh (0 full-table probes)
    store.ingest_event(
        RawEventIn(
            source="demo.im",
            kind="message",
            t_start=t0 + 2000,
            t_end=t0 + 2000,
            actor="peer",
            context={"session_id": "room-2", "session_name": "Room Two"},
            content={"title": "Hi", "text": "Second room message"},
            provenance={"connector": "demo-im-plugin", "source_id": "rec141-m2"},
        )
    )
    scheduled.clear()
    probe_calls = 0
    by_key_delta = wcv._get_im_sessions_by_key(db_path)
    assert ("room-2", "demo.im") in by_key_delta
    assert probe_calls == 0
    assert scheduled == [cache_key]

    # 3. /api/menubar/pulse incremental append fast-path + exact delete reconciliation
    client = TestClient(create_workbench_app(hub_dir))
    p1 = client.get("/api/menubar/pulse?mode=lite").json()
    ch1 = {c["source"]: c["total"] for c in p1["channels"]}
    assert ch1["ai_chat"] == 1
    assert ch1["browser"] == 0
    assert p1["mv3_connected"] is False

    # Monotonic append updates counts + mv3_connected incrementally
    store.ingest_event(
        RawEventIn(
            source="browser",
            kind="page_visit",
            t_start=t0 + 3000,
            t_end=t0 + 3000,
            content={"title": "Docs", "text": "https://example.test/docs"},
            provenance={"connector": "browser-mv3", "source_id": "rec141-b1"},
        )
    )
    p2 = client.get("/api/menubar/pulse?mode=lite").json()
    ch2 = {c["source"]: c["total"] for c in p2["channels"]}
    assert ch2["browser"] == 1
    assert p2["mv3_connected"] is True

    # Soft delete (cur_max_rowid == prev_max_rowid) triggers full reconcile immediately
    with sqlite3.connect(db_path) as wconn:
        wconn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (ev_chat["event"]["id"],))
        wconn.commit()
    p3 = client.get("/api/menubar/pulse?mode=lite").json()
    ch3 = {c["source"]: c["total"] for c in p3["channels"]}
    assert ch3["ai_chat"] == 0
    assert ch3["browser"] == 1
    store.close()


def test_rec141_browser_collector_suppresses_safari_permission_error_when_other_browsers_ok(
    tmp_path: Path, monkeypatch
) -> None:
    import errno
    import sqlite3

    from context_collectors.browser import BrowserHistoryCollector, BrowserProfileSource
    from context_collectors.runtime import DirectHubSink, HubCheckpointStore

    chrome_db = tmp_path / "ChromeHistory"
    with sqlite3.connect(chrome_db) as conn:
        conn.execute(
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER)"
        )
        conn.execute(
            "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, transition INTEGER, visit_duration INTEGER)"
        )
        conn.commit()

    safari_db = tmp_path / "SafariHistory.db"
    safari_db.write_bytes(b"placeholder")

    def _deny_safari(self, src, since_ms, *, policy):
        raise PermissionError(errno.EPERM, "Operation not permitted", str(src.db_path))

    monkeypatch.setattr(BrowserHistoryCollector, "_read_safari", _deny_safari)

    hub_dir = tmp_path / "hub_browser"
    store = HubStore(hub_dir)
    sink = DirectHubSink(store)
    checkpoints = HubCheckpointStore(store)

    chrome_src = BrowserProfileSource(browser="chrome", engine="chromium", profile="Default", db_path=chrome_db)
    safari_src = BrowserProfileSource(browser="safari", engine="safari", profile="Default", db_path=safari_db)

    # Case A: Chrome readable + Safari TCC denied -> clean ok report with zero error spam
    col_mixed = BrowserHistoryCollector(sources=[chrome_src, safari_src], data_dir=hub_dir)
    rep_mixed = col_mixed.sync(sink, checkpoints)
    assert rep_mixed.status == "ok"
    assert rep_mixed.skipped_errors == 0
    assert rep_mixed.errors == []

    # Case B: Safari-only & TCC denied -> properly degraded with permission error surfaced
    col_only_safari = BrowserHistoryCollector(sources=[safari_src], data_dir=hub_dir)
    rep_safari_only = col_only_safari.sync(sink, checkpoints)
    assert rep_safari_only.status == "degraded"
    assert rep_safari_only.skipped_errors == 1
    assert any("Operation not permitted" in e for e in rep_safari_only.errors)
    store.close()









