"""Wave 3M-3 Slow API Root-Cause Regression, EXPLAIN QUERY PLAN, Concurrency, & Latency Guard Tests.

Guards the three hot endpoints diagnosed on the live 9.2 GB DB:
1. `GET /api/channels/chat/sessions/known` (loose index skip-scan, covering-index IM sig, non-IM batch isolation)
2. `GET /api/plugins` (lock-isolated `inventory_ro_db`, incremental `rowid` delta & targeted dirty-source refresh)
3. `GET /api/menubar/pulse` (append/dirty-source incremental preservation + stale-while-revalidate agents status)
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import context_eval.workbench_channels_vault as wcv
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _seed_raw(
    store: HubStore,
    *,
    source: str,
    source_id: str,
    text: str = "Substantive context payload for Wave 3M perf tests.",
    kind: str = "message",
    t_start: int | None = None,
    actor: str = "Alice",
    privacy_tier: str = "shareable",
    context: dict[str, Any] | None = None,
    connector: str | None = None,
    project: str | None = None,
) -> str:
    ts = int(t_start if t_start is not None else now_ms())
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=ts,
            t_end=ts,
            actor=actor,
            project=project,
            content={"title": source_id, "text": text},
            context=context or {},
            provenance=Provenance(connector=connector or f"conn-{source}", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),  # type: ignore[arg-type]
        )
    )
    return str(res["event"]["id"])


def _write_plugin(
    target_dir: Path,
    *,
    plugin_id: str,
    name: str,
    source_namespace: str,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 1,
        "id": plugin_id,
        "name": name,
        "version": "0.1.0",
        "author": "Test Community",
        "source_namespace": source_namespace,
        "icon": "chat",
        "default_privacy": "local_only",
        "ui_views": ["im_threads"],
        "platforms": ["darwin", "linux", "win32"],
    }
    (target_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target_dir


# ==============================================================================
# 1. SQLite EXPLAIN QUERY PLAN guards (skip-scan, covering IM sig, targeted inv)
# ==============================================================================


def test_wave3m_sql_query_plans_use_skip_scan_and_covering_indexes(tmp_path: Path) -> None:
    """Verify O(K log N) skip-scan for source discovery and covering-index seeks for IM sig & dirty inventory."""
    hub_dir = tmp_path / "hub_w3m_plans"
    store = HubStore(hub_dir)
    ts = now_ms()

    _seed_raw(store, source="browser", source_id="b1", kind="page_visit", t_start=ts - 5000)
    _seed_raw(store, source="ai_chat", source_id="a1", kind="chat_turn", t_start=ts - 4000)
    _seed_raw(store, source="dev.github", source_id="g1", kind="issue", t_start=ts - 3000)
    _seed_raw(store, source="notes.obsidian", source_id="o1", kind="note", t_start=ts - 2500)
    _seed_raw(store, source="calendar.local", source_id="c1", kind="calendar_event", t_start=ts - 2000)
    _seed_raw(
        store,
        source="im.chat",
        source_id="w1",
        t_start=ts - 1500,
        privacy_tier="local_only",
        context={"session_id": "room_alpha", "session_name": "Alpha Room", "is_group": True},
    )
    _seed_raw(
        store,
        source="im.num",
        source_id="n1",
        t_start=ts - 1000,
        privacy_tier="shareable",
        context={"session_id": 424242, "session_name": "Numeric Room", "is_group": False},
    )

    db_path = hub_dir / "hub.sqlite3"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # 1a. Loose index skip-scan for non-core source discovery (zero full-index scan!)
        skip_plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   WITH RECURSIVE active_sources(src) AS (
                       SELECT MIN(source) FROM raw_events WHERE deleted = 0
                       UNION ALL
                       SELECT (
                           SELECT MIN(source) FROM raw_events
                           WHERE deleted = 0 AND source > active_sources.src
                       )
                       FROM active_sources
                       WHERE active_sources.src IS NOT NULL
                   )
                   SELECT src FROM active_sources
                   WHERE src IS NOT NULL
                     AND src NOT IN ('browser', 'clipboard', 'window', 'voice', 'vault', 'ai_chat', 'notes.manual')"""
            ).fetchall()
        )
        assert "SEARCH raw_events USING COVERING INDEX " in skip_plan, skip_plan
        assert "(source>?)" in skip_plan, skip_plan
        assert "SCAN raw_events" not in skip_plan, skip_plan

        str_sources, mixed_sources = wcv._discover_im_session_sources(conn)
        assert str_sources == ["im.chat"]
        assert mixed_sources == ["im.num"]

        # 1b. Covering-index signature over known IM sources (`idx_raw_active_source_health`)
        sig_plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT source, privacy_tier, COUNT(*) AS cnt,
                          COALESCE(MAX(created_at), 0) AS max_created,
                          COALESCE(MAX(t_start), 0) AS max_t_start
                   FROM raw_events
                   WHERE deleted = 0 AND source IN ('im.chat')
                   GROUP BY source, privacy_tier
                   ORDER BY source ASC, privacy_tier ASC"""
            ).fetchall()
        )
        assert "SEARCH raw_events USING COVERING INDEX idx_raw_active_source_health" in sig_plan, sig_plan
        assert "SCAN raw_events" not in sig_plan, sig_plan

        sig_before = wcv._probe_known_sources_sig(conn, ("im.chat",))
        assert len(sig_before) == 1
        assert sig_before[0][:3] == ("im.chat", "local_only", 1)

        # 1c. Targeted single-source inventory refresh uses covering index seek
        inv_plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT source,
                          COUNT(*) AS total,
                          SUM(CASE WHEN privacy_tier != 'local_only' THEN 1 ELSE 0 END) AS shareable,
                          SUM(CASE WHEN privacy_tier = 'local_only' THEN 1 ELSE 0 END) AS local_only,
                          MAX(t_start) AS last_t_start
                   FROM raw_events
                   WHERE deleted = 0 AND source IN ('dev.github')
                   GROUP BY source"""
            ).fetchall()
        )
        assert "SEARCH raw_events USING COVERING INDEX " in inv_plan, inv_plan
        assert "(source=?)" in inv_plan, inv_plan
        assert "SCAN raw_events" not in inv_plan, inv_plan

        targeted = wcv._inventory_by_source_for_sources(conn, ["dev.github"])
        assert targeted["dev.github"]["total"] == 1
        assert targeted["dev.github"]["shareable"] == 1
    finally:
        conn.close()
    store.close()


# ==============================================================================
# 2. GET /api/channels/chat/sessions/known: non-IM update & core churn isolation
# ==============================================================================


def test_sessions_known_survives_non_im_plugin_updates_and_core_deletes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Updating dev.github / calendar.local / notes.obsidian (even with updated>0) or deleting core rows
    must NEVER wipe `_IM_SESSIONS_CACHE` or force a full IM rescan, while real IM changes reflect immediately.
    """
    hub_dir = tmp_path / "hub_w3m_known"
    store = HubStore(hub_dir)
    ts = now_ms()

    br_id = _seed_raw(store, source="browser", source_id="br-1", kind="page_visit", t_start=ts - 10_000)
    _seed_raw(store, source="dev.github", source_id="gh-pr-1", kind="pull_request", t_start=ts - 9000)
    _seed_raw(store, source="notes.obsidian", source_id="obs-1", kind="note", t_start=ts - 8000)
    _seed_raw(store, source="calendar.local", source_id="cal-1", kind="calendar_event", t_start=ts - 7000)
    _seed_raw(
        store,
        source="im.chat",
        source_id="wx-1",
        t_start=ts - 6000,
        privacy_tier="local_only",
        context={"session_id": "wx_room_1", "session_name": "Core Team", "is_group": True},
    )

    orig_get = wcv._get_im_sessions_by_key
    get_calls = {"count": 0}

    def _spy_get(*args: Any, **kwargs: Any) -> dict[tuple[str, str], dict[str, Any]]:
        get_calls["count"] += 1
        return orig_get(*args, **kwargs)

    monkeypatch.setattr(wcv, "_get_im_sessions_by_key", _spy_get)
    db_path = hub_dir / "hub.sqlite3"
    wcv._invalidate_im_sessions_cache(db_path)

    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
        # 1. Cold load populates cache once
        r0 = client.get("/api/channels/chat/sessions/known", params={"source": "im.chat"})
        assert r0.status_code == 200
        assert r0.json()["count"] == 1
        assert get_calls["count"] == 1

        cache_key = (str(db_path.resolve()), "")
        with wcv._IM_SESSIONS_CACHE_LOCK:
            assert cache_key in wcv._IM_SESSIONS_CACHE

        # 2. Periodic non-IM connector syncs with `updated > 0` (the exact 15m live trigger from github/obsidian/calendar!)
        r_gh_upd = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "dev.github",
                        "kind": "pull_request",
                        "t_start": ts - 5000,
                        "actor": "octocat",
                        "content": {"title": "PR #121 updated", "text": "Updated review status on PR #121."},
                        "context": {"repo": "rawmemory/core", "number": 121},
                        "provenance": {"connector": "conn-dev.github", "source_id": "gh-pr-1"},
                        "privacy": {"tier": "shareable"},
                    },
                    {
                        "source": "notes.obsidian",
                        "kind": "note",
                        "t_start": ts - 4500,
                        "actor": "owner",
                        "content": {"title": "Note updated", "text": "Edited markdown note content."},
                        "context": {"vault": "main"},
                        "provenance": {"connector": "conn-notes.obsidian", "source_id": "obs-1"},
                        "privacy": {"tier": "shareable"},
                    },
                    {
                        "source": "calendar.local",
                        "kind": "calendar_event",
                        "t_start": ts - 4000,
                        "actor": "owner",
                        "content": {"title": "Standup", "text": "Rescheduled standup meeting."},
                        "context": {"calendar": "Work"},
                        "provenance": {"connector": "conn-calendar.local", "source_id": "cal-1"},
                        "privacy": {"tier": "shareable"},
                    },
                ]
            },
        )
        assert r_gh_upd.status_code == 201
        assert r_gh_upd.json()["updated"] == 3

        # Global `_IM_SESSIONS_CACHE` must stay warm AND `sessions/known` must NOT call `_get_im_sessions_by_key`!
        with wcv._IM_SESSIONS_CACHE_LOCK:
            assert cache_key in wcv._IM_SESSIONS_CACHE, "Non-IM plugin updates must NOT nuke _IM_SESSIONS_CACHE"

        r1 = client.get("/api/channels/chat/sessions/known", params={"source": "im.chat"})
        assert r1.status_code == 200
        assert r1.json()["count"] == 1
        assert get_calls["count"] == 1, "Non-IM connector updates must bypass full IM rebuild via covering guard"

        # 3. Direct SQLite browser soft-delete + ai_chat inserts must STILL hit covering guard without rebuild
        store.delete_raw(br_id)
        for idx in range(5):
            _seed_raw(store, source="ai_chat", source_id=f"chat-burst-{idx}", kind="chat_turn", t_start=ts - 3000 + idx)

        r2 = client.get("/api/channels/chat/sessions/known", params={"source": "im.chat"})
        assert r2.status_code == 200
        assert r2.json()["count"] == 1
        assert get_calls["count"] == 1, "Core delete + ai_chat burst must NOT trigger IM rebuild"

        # 4. Append-only new IM message via HTTP immediately surfaces (while keeping global cache incremental!)
        r_wx_new = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "im.chat",
                        "kind": "message",
                        "t_start": ts - 2000,
                        "actor": "Bob",
                        "content": {"title": "Ping", "text": "Hello from room 2."},
                        "context": {"session_id": "wx_room_2", "session_name": "Design Sync", "is_group": True},
                        "provenance": {"connector": "conn-im.chat", "source_id": "wx-2"},
                        "privacy": {"tier": "local_only"},
                    }
                ]
            },
        )
        assert r_wx_new.status_code == 201
        with wcv._IM_SESSIONS_CACHE_LOCK:
            assert cache_key in wcv._IM_SESSIONS_CACHE, "Append-only IM batch must retain incremental cache"

        r3 = client.get("/api/channels/chat/sessions/known", params={"source": "im.chat"})
        assert r3.status_code == 200
        assert {s["session_id"] for s in r3.json()["sessions"]} == {"wx_room_1", "wx_room_2"}
        assert get_calls["count"] == 2

        # A renamed IM session invalidates the cache without widening its original access.
        r_wx_upd = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "im.chat",
                        "kind": "message",
                        "t_start": ts - 1500,
                        "actor": "Bob",
                        "content": {"title": "Ping", "text": "Hello from renamed room 2."},
                        "context": {"session_id": "wx_room_2", "session_name": "Design Sync v2", "is_group": True},
                        "provenance": {"connector": "conn-im.chat", "source_id": "wx-2"},
                        "privacy": {"tier": "shareable"},
                    }
                ]
            },
        )
        assert r_wx_upd.status_code == 201
        assert r_wx_upd.json()["updated"] == 1

        r4 = client.get("/api/channels/chat/sessions/known", params={"source": "im.chat"})
        assert r4.status_code == 200
        by_sid = {s["session_id"]: s for s in r4.json()["sessions"]}
        assert by_sid["wx_room_2"]["session_name"] == "Design Sync v2"
        assert by_sid["wx_room_2"]["privacy_tier"] == "local_only"
        restricted = next(row for row in store.list_raw(agent=False) if row["source"] == "im.chat"
                          and row["context"]["session_id"] == "wx_room_2")
        assert restricted["privacy"]["tier"] == "local_only"
        assert restricted["privacy"]["locked"] is True
        assert not any(row["id"] == restricted["id"] for row in store.list_raw(agent=True))

        # 6. Brand-new IM source arriving on a previously non-IM source immediately surfaces
        r_new_src = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "im.slack",
                        "kind": "message",
                        "t_start": ts - 500,
                        "actor": "Carol",
                        "content": {"title": "Slack", "text": "New connector session."},
                        "context": {"session_id": "C001", "session_name": "#eng", "is_group": True},
                        "provenance": {"connector": "conn-im.slack", "source_id": "sl-1"},
                        "privacy": {"tier": "shareable"},
                    }
                ]
            },
        )
        assert r_new_src.status_code == 201
        r5 = client.get("/api/channels/chat/sessions/known")
        assert r5.status_code == 200
        assert {s["source"] for s in r5.json()["sessions"]} == {"im.chat", "im.slack"}
        new = next(row for row in store.list_raw(agent=True) if row["source"] == "im.slack")
        assert new["privacy"]["tier"] == "shareable" and new["privacy"]["device_bound"] is True


# ==============================================================================
# 3. GET /api/plugins: lock isolation from channels/status + incremental inventory
# ==============================================================================


def test_api_plugins_never_blocks_on_channels_status_and_uses_incremental_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `/api/plugins`:
    1) NEVER stalls waiting on `channels_ro_db["lock"]` while `/api/channels/status` rebuilds IM sessions, and
    2) Updates counts incrementally on append-only & targeted single-source updates without full table rescans.
    """
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_w3m_plugins"
    store = HubStore(hub_dir)
    ts = now_ms()

    br_id = _seed_raw(store, source="browser", source_id="b-1", kind="page_visit", t_start=ts - 5000, privacy_tier="shareable")
    _seed_raw(store, source="dev.github", source_id="g-1", kind="issue", t_start=ts - 4000, privacy_tier="local_only")
    _seed_raw(
        store,
        source="im.demo",
        source_id="im-1",
        t_start=ts - 3000,
        privacy_tier="shareable",
        context={"session_id": "s1", "session_name": "Demo Chat"},
    )

    pm = PluginManager(hub_dir)
    demo_src = _write_plugin(
        tmp_path / "demo_src",
        plugin_id="rawmemory-connector-demo",
        name="Demo Connector",
        source_namespace="im.demo",
    )
    pm.install_from_local_dir(demo_src)

    # 3A. Concurrency lock-isolation test: stall `/api/channels/status` inside `_get_im_sessions_by_key`
    #     and prove cold `/api/plugins` finishes immediately without waiting for `channels_ro_db["lock"]`.
    entered_im = threading.Event()
    release_im = threading.Event()
    orig_get_im = wcv._get_im_sessions_by_key

    def _blocking_im(*args: Any, **kwargs: Any) -> dict[tuple[str, str], dict[str, Any]]:
        entered_im.set()
        release_im.wait(timeout=5.0)
        return orig_get_im(*args, **kwargs)

    full_inv_calls = {"count": 0}
    orig_inv = wcv._inventory_by_source

    def _spy_inv(*args: Any, **kwargs: Any) -> dict[str, dict[str, Any]]:
        full_inv_calls["count"] += 1
        return orig_inv(*args, **kwargs)

    monkeypatch.setattr(wcv, "_get_im_sessions_by_key", _blocking_im)
    monkeypatch.setattr(wcv, "_inventory_by_source", _spy_inv)

    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        ch_result: dict[str, Any] = {}

        def _call_channels() -> None:
            ch_result["resp"] = client.get("/api/channels/status")

        t_ch = threading.Thread(target=_call_channels, daemon=True)
        t_ch.start()
        assert entered_im.wait(timeout=3.0), "channels/status did not reach IM session rebuild"

        # While channels/status is holding `channels_ro_db["lock"]`, `/api/plugins` must return fast!
        t0 = time.perf_counter()
        r_pl = client.get("/api/plugins")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        release_im.set()
        t_ch.join(timeout=5.0)

        assert r_pl.status_code == 200
        assert elapsed_ms < 500.0, f"/api/plugins stalled behind channels/status ({elapsed_ms:.1f}ms)"
        assert ch_result["resp"].status_code == 200
        bm = {m["source"]: m for m in r_pl.json()["builtin_modules"]}
        assert bm["browser"]["counts"]["total"] == 1
        assert bm["dev.github"]["counts"] == {
            "total": 1,
            "shareable": 0,
            "local_only": 1,
            "last_t_start": ts - 4000,
        }
        assert full_inv_calls["count"] == 1, "Cold channels/status + /api/plugins should share 1 full inventory scan"

        # Restore normal IM function for subsequent checks
        monkeypatch.setattr(wcv, "_get_im_sessions_by_key", orig_get_im)

        # 3B. Append-only batch uses O(delta) `rowid > prev_max_rowid` (ZERO additional full scans!)
        r_append = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "browser",
                        "kind": "page_visit",
                        "t_start": ts - 1000,
                        "actor": "owner",
                        "content": {"url": "https://example.test/a", "title": "A", "text": "Fresh visit A."},
                        "context": {"url": "https://example.test/a"},
                        "provenance": {"connector": "browser-mv3", "source_id": "b-2"},
                        "privacy": {"tier": "shareable"},
                    }
                ]
            },
        )
        assert r_append.status_code == 201
        r_pl2 = client.get("/api/plugins")
        assert r_pl2.status_code == 200
        bm2 = {m["source"]: m for m in r_pl2.json()["builtin_modules"]}
        assert bm2["browser"]["counts"]["total"] == 2
        assert bm2["browser"]["counts"]["shareable"] == 2
        assert bm2["browser"]["counts"]["last_t_start"] == ts - 1000
        assert full_inv_calls["count"] == 1, "Append-only batch must NOT trigger full inventory scan"

        # 3C. Single-source update (`dev.github` privacy_tier flip) uses targeted covering seek (ZERO full scans!)
        r_upd = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "dev.github",
                        "kind": "issue",
                        "t_start": ts - 500,
                        "actor": "owner",
                        "content": {"title": "Issue 1", "text": "Updated GitHub issue payload."},
                        "context": {"repo": "rawmemory/core"},
                        "provenance": {"connector": "conn-dev.github", "source_id": "g-1"},
                        "privacy": {"tier": "shareable"},
                    }
                ]
            },
        )
        assert r_upd.status_code == 201
        assert r_upd.json()["updated"] == 1
        r_pl3 = client.get("/api/plugins")
        assert r_pl3.status_code == 200
        bm3 = {m["source"]: m for m in r_pl3.json()["builtin_modules"]}
        assert bm3["dev.github"]["counts"]["total"] == 1
        assert bm3["dev.github"]["counts"]["shareable"] == 1
        assert bm3["dev.github"]["counts"]["local_only"] == 0
        assert bm3["dev.github"]["counts"]["last_t_start"] == ts - 500
        assert full_inv_calls["count"] == 1, "Targeted single-source update must NOT trigger full inventory scan"

        # 3D. Explicit DELETE triggers exact full reconcile with zero staleness
        r_del = client.delete(f"/api/v2/events/{br_id}")
        assert r_del.status_code == 200
        r_pl4 = client.get("/api/plugins")
        assert r_pl4.status_code == 200
        bm4 = {m["source"]: m for m in r_pl4.json()["builtin_modules"]}
        assert bm4["browser"]["counts"]["total"] == 1
        assert full_inv_calls["count"] == 2


# ==============================================================================
# 4. GET /api/menubar/pulse: incremental preservation + SWR agents status
# ==============================================================================


def test_menubar_pulse_incremental_batch_and_swr_agents_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `/api/menubar/pulse`:
    1) Keeps incremental counts warm across HTTP batch appends & single-source updates (zero full wipe),
    2) Serves stale-while-revalidate cached agents status when TTL (>30s) expires in `mode="full"`,
       never blocking the menu bar popover on slow `get_agents_connect_status` scans, and
    3) Reconciles immediately on explicit deletes.
    """
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_w3m_pulse"
    store = HubStore(hub_dir)
    ts = now_ms()

    b1_id = _seed_raw(store, source="browser", source_id="pb-1", kind="page_visit", t_start=ts - 5000)
    _seed_raw(store, source="dev.github", source_id="pg-1", kind="issue", t_start=ts - 4000)

    agent_calls = {"count": 0}
    bg_refresh_done = threading.Event()

    def _fake_agents_status(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        agent_calls["count"] += 1
        call_no = agent_calls["count"]
        if call_no >= 2:
            # Simulate slow 350ms visibility SQL scan on TTL refresh
            time.sleep(0.35)
            bg_refresh_done.set()
        return {
            "binary_ready": True,
            "paused": False,
            "connected_count": call_no,
            "installed_count": 3,
            "clients": [
                {"id": "claude_code", "name": "Claude Code", "connected": True},
            ],
            "visibility": {"memories_shareable": 10 + call_no, "decisions_shareable": 2},
        }

    monkeypatch.setattr(wcv, "get_agents_connect_status", _fake_agents_status)

    # Control monotonic clock for deterministic >30s TTL expiry without real sleep
    real_monotonic = time.monotonic
    clock_offset = {"sec": 0.0}
    monkeypatch.setattr(wcv.time, "monotonic", lambda: real_monotonic() + clock_offset["sec"])

    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
        # 1. Cold `mode="full"` populates agents synchronously
        p0 = client.get("/api/menubar/pulse", params={"recent_limit": 2, "mode": "full"})
        assert p0.status_code == 200
        d0 = p0.json()
        assert d0["total_events"] == 2
        assert d0["mv3_connected"] is False
        assert d0["agents"]["connected_count"] == 1
        assert agent_calls["count"] == 1

        # 2. HTTP append-only batch (browser-mv3) + targeted dev.github update reflect immediately
        r_b = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "browser",
                        "kind": "page_visit",
                        "t_start": ts - 1000,
                        "actor": "owner",
                        "content": {"url": "https://example.test/mv3", "title": "MV3", "text": "MV3 visit."},
                        "context": {"url": "https://example.test/mv3"},
                        "provenance": {"connector": "browser-mv3", "source_id": "pb-2"},
                        "privacy": {"tier": "shareable"},
                    },
                    {
                        "source": "dev.github",
                        "kind": "issue",
                        "t_start": ts - 500,
                        "actor": "owner",
                        "content": {"title": "Updated issue", "text": "Updated GitHub issue text."},
                        "context": {"repo": "rawmemory/core"},
                        "provenance": {"connector": "conn-dev.github", "source_id": "pg-1"},
                        "privacy": {"tier": "shareable"},
                    },
                ]
            },
        )
        assert r_b.status_code == 201
        assert r_b.json()["created"] == 1
        assert r_b.json()["updated"] == 1

        p1 = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"}).json()
        assert p1["total_events"] == 3
        assert p1["mv3_connected"] is True
        assert p1["plugins"]["total"] == 1
        assert p1["plugins"]["last_t_start"] == ts - 500

        # 3. Advance clock past 30s agents_status_cache TTL: `mode="full"` MUST return via SWR (<150ms)
        #    instead of blocking 350ms on `_fake_agents_status`!
        clock_offset["sec"] = 45.0
        t0 = time.perf_counter()
        p2 = client.get("/api/menubar/pulse", params={"recent_limit": 2, "mode": "full"})
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert p2.status_code == 200
        assert elapsed_ms < 200.0, f"menubar/pulse blocked on stale agents_status refresh ({elapsed_ms:.1f}ms)"
        assert p2.json()["agents"]["connected_count"] == 1

        # Background refresh completes and subsequent poll serves fresh connected_count=2
        assert bg_refresh_done.wait(timeout=3.0), "Background agents_status SWR refresh did not complete"
        # Small yield so thread finishes storing under lock after setting event
        deadline = real_monotonic() + 1.0
        while real_monotonic() < deadline:
            p3 = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"}).json()
            if p3["agents"]["connected_count"] == 2:
                break
            time.sleep(0.02)
        assert p3["agents"]["connected_count"] == 2

        # 4. Explicit DELETE immediately reconciles total_events down to 2
        assert client.delete(f"/api/v2/events/{b1_id}").status_code == 200
        p4 = client.get("/api/menubar/pulse", params={"recent_limit": 0, "mode": "lite"}).json()
        assert p4["total_events"] == 2
