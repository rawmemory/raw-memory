"""Wave 3A Workbench Backend Parity, `sessions/known` Perf, `/api/plugins` Cold-Cache, & Legacy Plugin Upgrade Tests."""

from __future__ import annotations

import base64
import io
import json
import shutil
import sqlite3
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import context_eval.workbench_channels_vault as wcv
from context_eval.plugin_manager import PluginManager
from context_eval.workbench import create_workbench_app
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _zip_dir_bytes(src_dir: Path) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for item in sorted(src_dir.rglob("*")):
            if item.is_file():
                zf.write(item, arcname=str(item.relative_to(src_dir)))
    return buf.getvalue()


def _write_plugin(
    target_dir: Path,
    *,
    plugin_id: str,
    name: str,
    source_namespace: str,
    schema_version: int = 1,
    version: str = "0.1.0",
    replaces: list[str] | None = None,
    daemon: dict[str, Any] | None = None,
) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema_version": schema_version,
        "id": plugin_id,
        "name": name,
        "version": version,
        "author": "Test Community",
        "source_namespace": source_namespace,
        "icon": "chat",
        "default_privacy": "local_only",
        "ui_views": ["im_threads"],
        "platforms": ["darwin", "linux", "win32"],
    }
    if replaces is not None:
        manifest["replaces"] = replaces
    if daemon is not None:
        manifest["daemon"] = daemon
    (target_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target_dir


def _seed_raw(
    store: HubStore,
    *,
    source: str,
    source_id: str,
    text: str = "Substantive context payload for Wave 3A testing.",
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


# ==============================================================================
# C2: GET /api/channels/chat/sessions/known perf, SQL index seek, cache & parity
# ==============================================================================


def test_sessions_known_uses_targeted_index_seek_and_skips_non_session_sources(tmp_path: Path) -> None:
    """Verify `_discover_im_session_sources` skips non-session plugin sources and uses index seeks."""
    hub_dir = tmp_path / "hub_c2_plan"
    store = HubStore(hub_dir)
    ts = now_ms()

    # Seed core events + non-session plugin events (notes.obsidian, calendar.local)
    _seed_raw(store, source="browser", source_id="br-1", kind="page_visit", t_start=ts - 5000)
    _seed_raw(store, source="window", source_id="win-1", kind="window_focus", t_start=ts - 4000)
    _seed_raw(store, source="notes.obsidian", source_id="obs-1", kind="note", t_start=ts - 3000)
    _seed_raw(store, source="calendar.local", source_id="cal-1", kind="calendar_event", t_start=ts - 2000)

    # Seed string-session IM source + numeric-session IM source
    _seed_raw(
        store,
        source="im.demo",
        source_id="im-str-1",
        t_start=ts - 1500,
        context={"session_id": "sess_str_1", "session_name": "Alpha Team", "is_group": True},
    )
    _seed_raw(
        store,
        source="im.num",
        source_id="im-num-1",
        t_start=ts - 1000,
        context={"session_id": 98765, "session_name": "Numeric Chat", "is_group": False},
    )

    db_path = hub_dir / "hub.sqlite3"
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        str_sources, mixed_sources = wcv._discover_im_session_sources(conn)
        assert str_sources == ["im.demo"]
        assert mixed_sources == ["im.num"]
        assert "notes.obsidian" not in str_sources and "notes.obsidian" not in mixed_sources
        assert "calendar.local" not in str_sources and "calendar.local" not in mixed_sources

        # Verify SQLite executes targeted index seek (NOT a full index/table scan across browser/obsidian rows)
        plan_text = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT json_extract(event_json, '$.context.session_id') AS sid, source, COUNT(*)
                   FROM raw_events
                   WHERE deleted = 0
                     AND source IN ('im.demo')
                     AND kind NOT IN ('moment_post', 'article_read', 'favorite_item', 'channel_video', 'miniprogram_view')
                     AND json_extract(event_json, '$.context.session_id') > ''
                     AND json_extract(event_json, '$.context.article_id') IS NULL
                   GROUP BY source, sid"""
            ).fetchall()
        )
        assert "SEARCH raw_events USING INDEX idx_raw_source_session" in plan_text, plan_text
        assert "USE TEMP B-TREE FOR GROUP BY" not in plan_text, plan_text
    finally:
        conn.close()

    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
        r_all = client.get("/api/channels/chat/sessions/known")
        assert r_all.status_code == 200
        body = r_all.json()
        assert body["count"] == 2
        by_sid = {s["session_id"]: s for s in body["sessions"]}
        assert set(by_sid) == {"sess_str_1", "98765"}
        assert by_sid["sess_str_1"]["session_name"] == "Alpha Team"
        assert by_sid["sess_str_1"]["source"] == "im.demo"
        assert by_sid["98765"]["source"] == "im.num"

        # Source filtering + exact schema preserved
        r_demo = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r_demo.status_code == 200
        assert r_demo.json()["count"] == 1
        assert r_demo.json()["sessions"][0]["session_id"] == "sess_str_1"


def test_sessions_known_cache_survives_core_ingests_and_invalidates_on_im_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify C2: core ingests never trigger full IM rescans, while IM ingests/mutations stay immediately fresh."""
    hub_dir = tmp_path / "hub_c2_cache"
    store = HubStore(hub_dir)
    ts = now_ms()
    _seed_raw(
        store,
        source="im.demo",
        source_id="im-init-1",
        t_start=ts - 10_000,
        privacy_tier="local_only",
        context={"session_id": "sess_a", "session_name": "Project Room", "is_group": True},
    )

    orig_get = wcv._get_im_sessions_by_key
    calls = {"count": 0}

    def _spy_get(*args: Any, **kwargs: Any) -> dict[tuple[str, str], dict[str, Any]]:
        calls["count"] += 1
        return orig_get(*args, **kwargs)

    monkeypatch.setattr(wcv, "_get_im_sessions_by_key", _spy_get)
    wcv._invalidate_im_sessions_cache(hub_dir / "hub.sqlite3")

    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
        # 1. Cold call populates cache (1 call)
        r1 = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r1.status_code == 200
        assert r1.json()["count"] == 1
        assert calls["count"] == 1

        # 2. Repeated poll with unchanged DB -> 0 recomputes
        r2 = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r2.status_code == 200
        assert r2.json()["count"] == 1
        assert calls["count"] == 1

        # 3. High-frequency core ingest via POST /api/v2/events/batch (browser + window)
        #    MUST NOT invalidate `_IM_SESSIONS_CACHE` or trigger recompute on `sessions/known`!
        r_batch_core = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "browser",
                        "kind": "page_visit",
                        "t_start": ts - 2000,
                        "actor": "owner",
                        "content": {
                            "url": "https://example.com/docs",
                            "title": "Docs",
                            "text": "Reading API reference documentation.",
                        },
                        "context": {"url": "https://example.com/docs"},
                        "provenance": {"connector": "browser-history", "source_id": "br-live-1"},
                        "privacy": {"tier": "shareable"},
                    },
                    {
                        "source": "window",
                        "kind": "window_focus",
                        "t_start": ts - 1500,
                        "actor": "owner",
                        "content": {"title": "Editor", "text": "Focused IDE editor window."},
                        "context": {"app_name": "Code"},
                        "provenance": {"connector": "native-focus", "source_id": "win-live-1"},
                        "privacy": {"tier": "shareable"},
                    },
                ]
            },
        )
        assert r_batch_core.status_code == 201
        assert r_batch_core.json()["created"] == 2

        r3 = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r3.status_code == 200
        assert r3.json()["count"] == 1
        assert calls["count"] == 1, "Core browser/window ingest should NOT force IM sessions rebuild"

        # 4. External direct SQLite core write also bypasses IM rebuild via O(1) delta guard
        _seed_raw(store, source="clipboard", source_id="clip-direct-1", kind="copy", t_start=ts - 1200)
        r4 = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r4.status_code == 200
        assert calls["count"] == 1

        # 5. Append-only IM ingest via POST /api/v2/events/batch IMMEDIATELY surfaces new session
        #    while keeping global `_IM_SESSIONS_CACHE` warm for O(delta) merge!
        r_batch_im = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "im.demo",
                        "kind": "message",
                        "t_start": ts - 900,
                        "actor": "Bob",
                        "content": {"title": "New Room", "text": "Launching Wave 3A backend parity."},
                        "context": {"session_id": "sess_b", "session_name": "Launch Room", "is_group": True},
                        "provenance": {"connector": "rawmemory-connector-demo", "source_id": "im-live-2"},
                        "privacy": {"tier": "local_only"},
                    }
                ]
            },
        )
        assert r_batch_im.status_code == 201
        cache_key = (str((hub_dir / "hub.sqlite3").resolve()), "")
        with wcv._IM_SESSIONS_CACHE_LOCK:
            assert cache_key in wcv._IM_SESSIONS_CACHE, "Append-only IM ingest should retain incremental cache"

        r5 = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r5.status_code == 200
        assert {s["session_id"] for s in r5.json()["sessions"]} == {"sess_a", "sess_b"}
        assert calls["count"] == 2

        # 6. Direct SQLite IM write (external collector / test) is detected immediately with zero staleness
        ev_c_id = _seed_raw(
            store,
            source="im.demo",
            source_id="im-direct-3",
            t_start=ts - 500,
            privacy_tier="local_only",
            context={"session_id": "sess_c", "session_name": "Direct Room", "is_group": False},
        )
        r6 = client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"})
        assert r6.status_code == 200
        assert {s["session_id"] for s in r6.json()["sessions"]} == {"sess_a", "sess_b", "sess_c"}

        # A stale grant cannot mutate existing records. Project edits and store changes refresh the cache.
        r_allow = client.post(
            "/api/channels/chat/allowlist",
            json={"session_id": "sess_a", "allow": True, "tier": "shareable", "source": "im.demo"},
        )
        assert r_allow.status_code == 410
        assert client.post("/api/channels/chat/project", json={
            "session_ids": ["sess_a"], "source": "im.demo", "project": "new-project",
        }).status_code == 200
        s_map = {s["session_id"]: s for s in client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"}).json()["sessions"]}
        assert s_map["sess_a"]["privacy_tier"] == "local_only"
        assert s_map["sess_a"]["project"] == "new-project"

        store.update_raw_privacy(ev_c_id, "shareable")
        s_map2 = {s["session_id"]: s for s in client.get("/api/channels/chat/sessions/known", params={"source": "im.demo"}).json()["sessions"]}
        assert s_map2["sess_c"]["privacy_tier"] == "shareable"

        # 8. LocalhostSecurityMiddleware auth still enforces loopback-only access
        assert (
            client.get("/api/channels/chat/sessions/known", headers={"Origin": "https://evil.example"}).status_code
            == 403
        )
        assert (
            client.get(
                "/api/channels/chat/sessions/known",
                headers={"Origin": "chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
            ).status_code
            == 403
        )


# ==============================================================================
# C5: GET /api/plugins cold-cache non-zero counts
# ==============================================================================


def test_api_plugins_cold_cache_populates_accurate_builtin_and_plugin_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify C5: cold GET /api/plugins (before /api/channels/status) returns real counts, never zeros."""
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_c5"
    store = HubStore(hub_dir)
    ts = now_ms()

    _seed_raw(store, source="browser", source_id="b-1", kind="page_visit", t_start=ts - 5000, privacy_tier="shareable")
    _seed_raw(store, source="browser", source_id="b-2", kind="page_visit", t_start=ts - 4000, privacy_tier="local_only")
    _seed_raw(store, source="calendar.local", source_id="c-1", kind="calendar_event", t_start=ts - 3000, privacy_tier="shareable")
    _seed_raw(store, source="notes.obsidian", source_id="o-1", kind="note", t_start=ts - 2000, privacy_tier="shareable")
    _seed_raw(store, source="im.demo", source_id="im-1", kind="message", t_start=ts - 1000, privacy_tier="shareable")

    pm = PluginManager(hub_dir)
    demo_src = _write_plugin(
        tmp_path / "demo_src",
        plugin_id="rawmemory-connector-demo",
        name="Demo Connector",
        source_namespace="im.demo",
    )
    pm.install_from_local_dir(demo_src)

    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
        # Cold request directly to /api/plugins (channels_ro_db["cache_data"] is None!)
        r_cold = client.get("/api/plugins")
        assert r_cold.status_code == 200
        payload = r_cold.json()

        bm_by_src = {m["source"]: m for m in payload["builtin_modules"]}
        assert bm_by_src["browser"]["counts"] == {
            "total": 2,
            "shareable": 1,
            "local_only": 1,
            "last_t_start": ts - 4000,
        }
        assert bm_by_src["calendar.local"]["counts"] == {
            "total": 1,
            "shareable": 1,
            "local_only": 0,
            "last_t_start": ts - 3000,
        }
        assert bm_by_src["notes.obsidian"]["counts"] == {
            "total": 1,
            "shareable": 1,
            "local_only": 0,
            "last_t_start": ts - 2000,
        }

        pl_demo = next(p for p in payload["plugins"] if p["id"] == "rawmemory-connector-demo")
        assert pl_demo["counts"] == {"total": 1, "shareable": 1, "local_only": 0}

        # After POST /api/v2/events/batch invalidates caches, /api/plugins MUST reflect updated counts immediately
        r_ing = client.post(
            "/api/v2/events/batch",
            json={
                "events": [
                    {
                        "source": "browser",
                        "kind": "page_visit",
                        "t_start": ts - 500,
                        "actor": "owner",
                        "content": {
                            "url": "https://example.com/fresh",
                            "title": "Fresh Visit",
                            "text": "Newly ingested browser event payload.",
                        },
                        "context": {"url": "https://example.com/fresh"},
                        "provenance": {"connector": "browser-history", "source_id": "b-3"},
                        "privacy": {"tier": "shareable"},
                    }
                ]
            },
        )
        assert r_ing.status_code == 201

        r_after = client.get("/api/plugins")
        assert r_after.status_code == 200
        bm_after = {m["source"]: m for m in r_after.json()["builtin_modules"]}
        assert bm_after["browser"]["counts"]["total"] == 3
        assert bm_after["browser"]["counts"]["shareable"] == 2
        assert bm_after["browser"]["counts"]["last_t_start"] == ts - 500

        # Toggling a built-in module must also keep accurate counts in its response
        r_tog = client.post("/api/channels/builtin-modules", json={"source": "notes.obsidian", "enabled": False})
        assert r_tog.status_code == 200
        tog_by_src = {m["source"]: m for m in r_tog.json()["builtin_modules"]}
        assert tog_by_src["browser"]["counts"]["total"] == 3
        assert tog_by_src["notes.obsidian"]["counts"]["total"] == 1


# ==============================================================================
# UI-P1-1: Cross-Tab Truth Parity on /api/channels/warehouse-summary
# ==============================================================================


def test_warehouse_summary_markdown_first_distilled_memories_parity(tmp_path: Path) -> None:
    """Verify Warehouse `distilled_memories` matches Today `active_memories` & Memory `active` in Markdown-First mode."""
    hub_dir = tmp_path / "hub_parity_md"
    store = HubStore(hub_dir)
    ts = now_ms()
    ev_id = _seed_raw(store, source="browser", source_id="b-md-1", kind="page_visit", t_start=ts - 1000)

    # Seed 8 legacy SQLite memories that intentionally diverge from Markdown-First active cards
    for i in range(8):
        store.save_manual_memory(
            MemoryCurationIn(
                title=f"Legacy SQLite Memory {i}",
                body=f"SQLite legacy memory body {i}",
                kind="fact",
                scope="global",
                evidence_ids=[ev_id],
            ),
            author="owner",
            allow_local_only=True,
            sync_md=False,
        )

    # Initialize Markdown-First memory store with exact mix of active / needs_review / expired / archived cards
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    ms.upsert_card(title="Pref 1", body="Always run ruff.", kind="preference", scope="global", status="active")
    ms.upsert_card(title="Fact 1", body="Project uses FastAPI.", kind="fact", scope="project", project="alpha", status="active")
    ms.upsert_card(title="Workflow 1", body="Use worktrees.", kind="workflow", scope="global", status="active")
    ms.upsert_card(title="Dec 1", body="Adopt Markdown-First.", kind="decision", scope="project", project="alpha", status="active")
    ms.upsert_card(title="Dec 2", body="Isolate connectors.", kind="decision", scope="global", status="active")
    # Non-active / excluded cards (must NOT inflate active counts!)
    ms.upsert_card(title="Pending 1", body="Needs review.", kind="fact", scope="global", status="needs_review")
    ms.upsert_card(title="Expired 1", body="Old card.", kind="fact", scope="global", status="active", expires_at="2020-01-01")
    to_arch = ms.upsert_card(title="Archived 1", body="Retired.", kind="fact", scope="global", status="active")
    ms.archive_card(to_arch.id, status="archived", reason="superseded")

    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
        wh = client.get("/api/channels/warehouse-summary").json()
        today = client.get("/api/v1/today/pulse").json()
        md_idx = client.get("/api/v2/md-memory/index").json()

        assert wh["distilled_memories"] == 5
        assert today["recall"]["active_memories"] == 5
        assert "active_cards: 5" in md_idx["memory_md"]

        # Adding a new Markdown card without touching SQLite invalidates warehouse cache signature
        ms.upsert_card(title="Pref 2", body="Prefer deterministic tests.", kind="preference", scope="global", status="active")
        wh_stale = client.get("/api/channels/warehouse-summary").json()
        assert wh_stale["cache_state"] == "stale"
        wh_refreshed = client.get("/api/channels/warehouse-summary?refresh=true").json()
        today_refreshed = client.get("/api/v1/today/pulse").json()
        md_idx_refreshed = client.get("/api/v2/md-memory/index").json()
        assert wh_refreshed["distilled_memories"] == 6
        assert today_refreshed["recall"]["active_memories"] == 6
        assert "active_cards: 6" in md_idx_refreshed["memory_md"]


def test_warehouse_summary_streak_days_matches_today_pulse_beyond_90_days(tmp_path: Path) -> None:
    """Verify Warehouse `streak_days` matches `workbench_dream.compute_today_pulse` beyond 90 days & with grace rules."""
    # Case 1: 125 consecutive days ending today (> old 90-day cap!), gap on day 125, older event on day 130
    hub_125 = tmp_path / "hub_streak_125"
    store_125 = HubStore(hub_125)
    now_local = datetime.now().astimezone()
    today_date = now_local.date()
    tz = now_local.tzinfo

    def _noon_ms(days_back: int) -> int:
        d = today_date - timedelta(days=days_back)
        return int(datetime(d.year, d.month, d.day, 12, 0, tzinfo=tz).timestamp() * 1000)

    conn = sqlite3.connect(str(hub_125 / "hub.sqlite3"))
    rows = []
    for back in [*range(125), 130]:
        t = _noon_ms(back)
        rows.append(
            (
                f"ev_s_{back}",
                "browser",
                "browser-mv3",
                f"sid_{back}",
                "page_visit",
                t,
                t,
                t,
                "owner",
                "",
                "shareable",
                f"Day {back}",
                "Substantive daily browsing activity for streak verification.",
                58,
                "{}",
                0,
                1,
                t,
                t,
            )
        )
    conn.executemany(
        """INSERT INTO raw_events
           (id, source, connector, source_id, kind, t_start, t_end, t_observed,
            actor, project, privacy_tier, title, body_text, body_char_len,
            event_json, deleted, revision, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows,
    )
    conn.commit()
    conn.close()
    store_125.close()

    with TestClient(create_workbench_app(hub_125, enable_plugin_scheduler=False)) as client:
        wh = client.get("/api/channels/warehouse-summary?refresh=true").json()
        today = client.get("/api/v1/today/pulse").json()
        assert today["rhythm"]["streak_days"] == 125
        assert wh["streak_days"] == 125

    # Case 2: Yesterday grace (0 events today, 105 consecutive days from yesterday back)
    hub_grace = tmp_path / "hub_streak_grace"
    store_grace = HubStore(hub_grace)
    conn2 = sqlite3.connect(str(hub_grace / "hub.sqlite3"))
    rows2 = []
    for back in range(1, 106):
        t = _noon_ms(back)
        rows2.append(
            (
                f"ev_g_{back}",
                "window",
                "native-focus",
                f"gid_{back}",
                "window_focus",
                t,
                t,
                t,
                "owner",
                "",
                "shareable",
                f"Day {back}",
                "Window focus event for yesterday-grace streak parity.",
                53,
                "{}",
                0,
                1,
                t,
                t,
            )
        )
    conn2.executemany(
        """INSERT INTO raw_events
           (id, source, connector, source_id, kind, t_start, t_end, t_observed,
            actor, project, privacy_tier, title, body_text, body_char_len,
            event_json, deleted, revision, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        rows2,
    )
    conn2.commit()
    conn2.close()
    store_grace.close()

    with TestClient(create_workbench_app(hub_grace, enable_plugin_scheduler=False)) as client:
        wh2 = client.get("/api/channels/warehouse-summary?refresh=true").json()
        today2 = client.get("/api/v1/today/pulse").json()
        assert today2["rhythm"]["streak_days"] == 105
        assert wh2["streak_days"] == 105

    # Case 3: Broken streak (0 today, 0 yesterday, 1 event 2 days ago) -> both 0
    hub_zero = tmp_path / "hub_streak_zero"
    store_zero = HubStore(hub_zero)
    _seed_raw(store_zero, source="browser", source_id="z-2", kind="page_visit", t_start=_noon_ms(2))
    store_zero.close()
    with TestClient(create_workbench_app(hub_zero, enable_plugin_scheduler=False)) as client:
        wh3 = client.get("/api/channels/warehouse-summary?refresh=true").json()
        today3 = client.get("/api/v1/today/pulse").json()
        assert today3["rhythm"]["streak_days"] == 0
        assert wh3["streak_days"] == 0


# ==============================================================================
# C8: Smooth rawmemory-connector-lark -> rawmemory-connector-lark-im Migration
# ==============================================================================


def test_legacy_lark_to_lark_im_upgrade_migration_via_zip_and_local_dir(tmp_path: Path) -> None:
    """Verify C8: installing schema_version=2 `rawmemory-connector-lark-im` smoothly replaces legacy v1 `rawmemory-connector-lark`."""
    hub_dir = tmp_path / "hub_c8_zip"
    HubStore(hub_dir)
    pm = PluginManager(hub_dir)

    legacy_src = _write_plugin(
        tmp_path / "src_lark_v1",
        plugin_id="rawmemory-connector-lark",
        name="Legacy Lark Connector",
        source_namespace="im.lark",
        schema_version=1,
        version="0.1.0",
        daemon={
            "command": [sys.executable, "-c", "import time; time.sleep(60)"],
            "args": [],
            "auto_start": False,
        },
    )
    pm.install_from_local_dir(legacy_src)
    pm.save_config("rawmemory-connector-lark", {"workspace_filter": "eng", "sync_groups": True})
    pm.set_plugin_privacy_override("rawmemory-connector-lark", "shareable")
    (pm._plugin_dir("rawmemory-connector-lark") / "checkpoint.json").write_text(
        json.dumps({"cursor": "ckpt_lark_001"}),
        encoding="utf-8",
    )
    legacy_state = pm.resolve_state_dir("rawmemory-connector-lark", create=True)
    (legacy_state / "sync_cursor.json").write_text(json.dumps({"seq": 42}), encoding="utf-8")

    # Start legacy daemon to confirm replacement cleanly stops it before swapping
    d_start = pm.start_daemon("rawmemory-connector-lark")
    assert d_start["running"] is True

    # Build v2 `rawmemory-connector-lark-im` WITHOUT needing explicit `replaces`
    v2_src = _write_plugin(
        tmp_path / "src_lark_im_v2",
        plugin_id="rawmemory-connector-lark-im",
        name="Lark IM Connector",
        source_namespace="im.lark",
        schema_version=2,
        version="0.2.0",
    )
    v2_zip = _zip_dir_bytes(v2_src)

    try:
        with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as client:
            r_up = client.post(
                "/api/plugins/install/upload",
                json={
                    "filename": "rawmemory-connector-lark-im-v0.2.0.rmplugin",
                    "content_b64": base64.b64encode(v2_zip).decode("ascii"),
                },
            )
            assert r_up.status_code == 200, r_up.text
            installed = r_up.json()["plugin"]
    finally:
        # Defensive cleanup if test assertion failed before stop
        with pytest.MonkeyPatch.context():
            if pm._plugin_dir("rawmemory-connector-lark").is_dir():
                pm.stop_daemon("rawmemory-connector-lark")

    assert installed["id"] == "rawmemory-connector-lark-im"
    assert installed["schema_version"] == 2
    assert installed["source_namespace"] == "im.lark"
    assert installed["enabled"] is True
    assert installed["effective_privacy"] == "shareable"
    assert installed["privacy_override"] == "shareable"
    assert installed["replaced_plugins"] == ["rawmemory-connector-lark"]

    # Legacy directory removed; no stray dot-backup dirs remain in plugins/
    assert not pm._plugin_dir("rawmemory-connector-lark").exists()
    assert pm._plugin_dir("rawmemory-connector-lark-im").is_dir()
    assert not [p for p in pm.plugins_dir.iterdir() if p.name.startswith(".")]

    # Legacy state cleaned from plugins_state.json
    st = pm._load_state()
    assert "rawmemory-connector-lark" not in st["enabled"]
    assert "rawmemory-connector-lark" not in st["meta"]
    assert "rawmemory-connector-lark" not in st["privacy_overrides"]

    # Config, checkpoint, and state dir carried forward while original legacy files stay backed up on disk
    assert pm.get_config("rawmemory-connector-lark-im")["workspace_filter"] == "eng"
    assert (hub_dir / "plugin_configs" / "rawmemory-connector-lark.json").is_file()
    assert json.loads((pm._plugin_dir("rawmemory-connector-lark-im") / "checkpoint.json").read_text()) == {
        "cursor": "ckpt_lark_001"
    }
    new_state = pm.resolve_state_dir("rawmemory-connector-lark-im", create=False)
    assert json.loads((new_state / "sync_cursor.json").read_text()) == {"seq": 42}
    assert (legacy_state / "sync_cursor.json").is_file()

    # Also verify explicit `replaces` via `install_from_local_dir` for arbitrary legacy ID rename
    hub_dir2 = tmp_path / "hub_c8_replaces"
    HubStore(hub_dir2)
    pm2 = PluginManager(hub_dir2)
    old_custom = _write_plugin(
        tmp_path / "src_old_custom",
        plugin_id="legacy-chat-bridge",
        name="Legacy Chat Bridge",
        source_namespace="im.acme",
        schema_version=1,
    )
    pm2.install_from_local_dir(old_custom)
    pm2.save_config("legacy-chat-bridge", {"tenant": "acme-corp"})

    new_custom = _write_plugin(
        tmp_path / "src_new_custom",
        plugin_id="modern-acme-im",
        name="Modern Acme IM",
        source_namespace="im.acme",
        schema_version=2,
        replaces=["legacy-chat-bridge"],
    )
    upgraded = pm2.install_from_local_dir(new_custom)
    assert upgraded["id"] == "modern-acme-im"
    assert upgraded["replaced_plugins"] == ["legacy-chat-bridge"]
    assert not pm2._plugin_dir("legacy-chat-bridge").exists()
    assert pm2.get_config("modern-acme-im")["tenant"] == "acme-corp"


def test_unrelated_namespace_collisions_and_downgrades_strictly_rejected(tmp_path: Path) -> None:
    """Verify C8 guardrails: unrelated plugins, same-schema collisions, downgrades, and core namespaces are rejected."""
    hub_dir = tmp_path / "hub_c8_reject"
    HubStore(hub_dir)
    pm = PluginManager(hub_dir)

    # 1. Install legacy v1 `rawmemory-connector-lark` on `im.lark`
    v1_lark = _write_plugin(
        tmp_path / "v1_lark",
        plugin_id="rawmemory-connector-lark",
        name="Legacy Lark",
        source_namespace="im.lark",
        schema_version=1,
    )
    pm.install_from_local_dir(v1_lark)

    # 2. Unrelated v2 plugin claiming `im.lark` without `replaces` MUST be rejected
    hijacker = _write_plugin(
        tmp_path / "hijacker",
        plugin_id="unrelated-im-plugin",
        name="Unrelated IM",
        source_namespace="im.lark",
        schema_version=2,
    )
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_local_dir(hijacker)
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_zip_bytes(_zip_dir_bytes(hijacker))

    # 3. Same-prefix but unrelated suffix (`-evil`) at v2 without `replaces` MUST be rejected
    bad_suffix = _write_plugin(
        tmp_path / "bad_suffix",
        plugin_id="rawmemory-connector-lark-evil",
        name="Bad Suffix",
        source_namespace="im.lark",
        schema_version=2,
    )
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_local_dir(bad_suffix)

    # 4. Upgrade legitimately to `rawmemory-connector-lark-im` (v2), then attempt downgrade back to v1 -> REJECTED!
    v2_lark_im = _write_plugin(
        tmp_path / "v2_lark_im",
        plugin_id="rawmemory-connector-lark-im",
        name="Lark IM",
        source_namespace="im.lark",
        schema_version=2,
    )
    pm.install_from_local_dir(v2_lark_im)
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_local_dir(v1_lark)

    # 4b. Downgrade (v1 -> v2) MUST remain rejected even when v1 explicitly declares `replaces=[v2_id]`!
    v1_lark_replaces_v2 = _write_plugin(
        tmp_path / "v1_lark_replaces_v2",
        plugin_id="rawmemory-connector-lark-downgrade",
        name="Legacy Downgrade Attempt",
        source_namespace="im.lark",
        schema_version=1,
        replaces=["rawmemory-connector-lark-im"],
    )
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_local_dir(v1_lark_replaces_v2)
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_zip_bytes(_zip_dir_bytes(v1_lark_replaces_v2))
    assert pm._plugin_dir("rawmemory-connector-lark-im").is_dir()
    assert not pm._plugin_dir("rawmemory-connector-lark-downgrade").exists()

    # 5. Same schema_version (v2 -> v2) without explicit `replaces` MUST be rejected
    v2_alpha = _write_plugin(
        tmp_path / "v2_alpha",
        plugin_id="rawmemory-connector-alpha",
        name="Alpha v2",
        source_namespace="im.alpha",
        schema_version=2,
    )
    pm.install_from_local_dir(v2_alpha)
    v2_alpha_im = _write_plugin(
        tmp_path / "v2_alpha_im",
        plugin_id="rawmemory-connector-alpha-im",
        name="Alpha IM v2",
        source_namespace="im.alpha",
        schema_version=2,
    )
    with pytest.raises(ValueError, match="already claimed"):
        pm.install_from_local_dir(v2_alpha_im)

    # 6. Cross-namespace `replaces` NEVER touches a plugin on a different namespace
    other_ns = _write_plugin(
        tmp_path / "other_ns",
        plugin_id="notes-plugin-other",
        name="Other Notes",
        source_namespace="notes.custom",
        schema_version=2,
        replaces=["rawmemory-connector-lark-im"],
    )
    pm.install_from_local_dir(other_ns)
    assert pm._plugin_dir("rawmemory-connector-lark-im").is_dir()

    # 7. Active core namespace collision is ALWAYS rejected even with schema_version=2 & replaces
    core_hijack = _write_plugin(
        tmp_path / "core_hijack",
        plugin_id="fake-browser-v2",
        name="Fake Browser",
        source_namespace="browser",
        schema_version=2,
        replaces=["browser"],
    )
    with pytest.raises(ValueError, match="conflicts with an active built-in core channel"):
        pm.install_from_local_dir(core_hijack)


def test_legacy_replacement_rolls_back_cleanly_on_swap_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify C8 rollback safety: if swap fails mid-migration, legacy plugin directory & state stay intact."""
    hub_dir = tmp_path / "hub_c8_rollback"
    HubStore(hub_dir)
    pm = PluginManager(hub_dir)

    v1_src = _write_plugin(
        tmp_path / "rb_v1",
        plugin_id="rawmemory-connector-lark",
        name="Legacy Lark",
        source_namespace="im.lark",
        schema_version=1,
    )
    pm.install_from_local_dir(v1_src)
    (pm._plugin_dir("rawmemory-connector-lark") / "checkpoint.json").write_text('{"seq": 99}', encoding="utf-8")

    v2_src = _write_plugin(
        tmp_path / "rb_v2",
        plugin_id="rawmemory-connector-lark-im",
        name="Lark IM",
        source_namespace="im.lark",
        schema_version=2,
    )

    def _boom_move(*_args: Any, **_kwargs: Any) -> str:
        raise OSError("Simulated disk full during swap")

    monkeypatch.setattr(shutil, "move", _boom_move)
    with pytest.raises(OSError, match="Simulated disk full"):
        pm.install_from_local_dir(v2_src)

    # Legacy plugin MUST be completely restored and still usable!
    assert pm._plugin_dir("rawmemory-connector-lark").is_dir()
    assert not pm._plugin_dir("rawmemory-connector-lark-im").exists()
    assert json.loads((pm._plugin_dir("rawmemory-connector-lark") / "checkpoint.json").read_text()) == {"seq": 99}
    assert pm.get_plugin("rawmemory-connector-lark")["enabled"] is True
    assert not [p for p in pm.plugins_dir.iterdir() if p.name.startswith(".")]
