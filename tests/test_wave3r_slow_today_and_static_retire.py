"""Wave 3R-1 Regression Suite: Slow Today/Connect/Onboarding APIs (P2-4) & Retired Legacy `static/` Route (P2-5).

Guards:
1. P2-5: `packages/hub/src/context_hub/api.py` NEVER serves stale `static/index.html` or `static/assets/*`
   even when untracked legacy bundle files exist on disk; always returns the canonical retirement JSON notice.
2. P2-4 (`/api/v1/connect/overview`): lock-isolated RO SQLite connection, zero RW `HubStore(root)` or
   `store.stats()` / `build_agent_visibility_snapshot()` / `get_dream_status()` scans, incremental `rowid`
   delta + instant invalidation on deletes, Knowledge Vault page edits, Vault T1 writes, and agent mutations.
3. P2-4 (`/api/v1/onboarding/state`): lock-isolated RO SQLite connection (zero writer `_tx` contention),
   single covering-index `GROUP BY source` + incremental delta, lightweight `get_agents_connect_status`
   (zero visibility/dream/mcp-token-bill overhead), `md_sig`-keyed Markdown memory cache, stat-keyed skills
   metadata cache, and instant reflection of every mutation.
4. P2-4 (`/api/v1/today/pulse`): `WITH RECURSIVE` streak lookback (fixed-offset + DST fallback parity),
   combined single-scan 7-day + active-sources query, incremental `links` counter with background SWR
   reconciliation, incremental append-only today rhythm, and `md_sig`-cached Markdown card parsing across
   `PRAGMA data_version` bumps.
5. `agent_connect`: file-stat-fingerprinted client scan cache + incremental `build_agent_visibility_snapshot`.
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import sqlite3
import statistics
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import context_eval.agent_connect as ac
import context_eval.workbench_connect as wconn
import context_eval.workbench_dream as wdream
import context_eval.workbench_skills_onboarding as wso
import context_hub.api as hub_api
from context_eval.workbench import create_workbench_app
from context_eval.workbench_connect import build_connect_router
from context_eval.workbench_dream import build_dream_router, compute_today_pulse
from context_eval.workbench_skills_onboarding import build_skills_and_onboarding_router
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore
from context_vault import VaultStore, default_vault_dir


def _seed_raw(
    store: HubStore,
    *,
    source: str,
    source_id: str,
    text: str = "Substantive context payload for Wave 3R tests.",
    kind: str = "message",
    t_start: int | None = None,
    privacy_tier: str = "shareable",
    project: str | None = "wave3r",
) -> str:
    ts = int(t_start if t_start is not None else now_ms())
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=ts,
            t_end=ts,
            actor="user",
            project=project,
            content={"title": source_id, "text": text},
            provenance=Provenance(connector=f"conn-{source}", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),  # type: ignore[arg-type]
        )
    )
    return str(res["event"]["id"])


def _day_midday_ms(day: datetime.date, tz: datetime.tzinfo | None) -> int:
    dt = datetime.datetime(day.year, day.month, day.day, 12, 0, tzinfo=tz)
    return int(dt.timestamp() * 1000)


class _ReadOnlyStoreStub:
    """Minimal store stub that raises if any disk-backed endpoint touches the writer `_tx` lock."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.in_memory = False

    def _tx(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Endpoint MUST NOT acquire writer store._tx on disk DB")

    def stats(self) -> dict[str, Any]:
        raise AssertionError("Endpoint MUST NOT invoke expensive HubStore.stats()")

    def get_dream_status(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Endpoint MUST NOT invoke HubStore.get_dream_status()")


# ==============================================================================
# 1. P2-5: Retired legacy `static/` route never serves stale bundles on disk
# ==============================================================================


def test_retired_static_route_ignores_stale_bundle_files_on_disk(tmp_path: Path) -> None:
    """Even if stale `static/index.html` + `static/assets/index-D6EgagMq.js` exist adjacent to `api.py`,
    `create_app` must ALWAYS return the canonical retirement JSON notice and never mount `/assets`.
    """
    api_src = Path(hub_api.__file__).resolve()
    src_text = api_src.read_text(encoding="utf-8")
    assert "StaticFiles" not in src_text
    assert "FileResponse" not in src_text
    assert "STATIC_DIR" not in src_text

    # Stage an isolated package copy next to real stale `static/` artifacts on disk (never mutating repo tree)
    fake_pkg_dir = tmp_path / "fake_context_hub"
    fake_static_assets = fake_pkg_dir / "static" / "assets"
    fake_static_assets.mkdir(parents=True)
    (fake_pkg_dir / "static" / "index.html").write_text(
        '<!doctype html><html><body><script src="/assets/index-D6EgagMq.js"></script>STALE_SPA</body></html>',
        encoding="utf-8",
    )
    (fake_static_assets / "index-D6EgagMq.js").write_text(
        "console.log('STALE_LEGACY_BUNDLE');",
        encoding="utf-8",
    )
    staged_api_path = fake_pkg_dir / "api.py"
    staged_api_path.write_text(src_text, encoding="utf-8")

    spec = importlib.util.spec_from_file_location(
        "context_hub._w3r_isolated_api",
        staged_api_path,
        submodule_search_locations=None,
    )
    assert spec is not None and spec.loader is not None
    isolated_api = importlib.util.module_from_spec(spec)
    # Bind package name so relative imports (`from .store import ...`) resolve to real `context_hub`
    isolated_api.__package__ = "context_hub"
    spec.loader.exec_module(isolated_api)

    hub_dir = tmp_path / "hub_retire"
    app = isolated_api.create_app(data_dir=hub_dir)
    # Zero StaticFiles mount on `/assets`
    assert not any(getattr(r, "path", None) == "/assets" for r in app.routes)

    with TestClient(app) as client:
        for path in ("/", "/dashboard", "/assets/index-D6EgagMq.js", "/memories/42"):
            resp = client.get(path)
            assert resp.status_code == 200, path
            assert "application/json" in resp.headers.get("content-type", "")
            data = resp.json()
            assert data["service"] == "Context Hub v2"
            assert "Legacy web/ SPA has been retired" in data["message"]
            assert data["docs"] == "/docs"
            assert "STALE_SPA" not in resp.text
            assert "STALE_LEGACY_BUNDLE" not in resp.text

        # Unknown `/api/*` still returns 404 JSON
        r_api_404 = client.get("/api/does-not-exist")
        assert r_api_404.status_code == 404
        assert r_api_404.json()["detail"] == "Unknown API endpoint"

        # OpenAPI docs route remains intact
        r_docs = client.get("/docs")
        assert r_docs.status_code == 200


# ==============================================================================
# 2. P2-4: `/api/v1/connect/overview` fast path, covering index, & freshness
# ==============================================================================


def test_connect_overview_ro_incremental_and_fresh_across_all_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `/api/v1/connect/overview`:
    - NEVER instantiates a RW `HubStore` or calls `HubStore.stats()`, `build_agent_visibility_snapshot()`,
      or `HubStore.get_dream_status()`.
    - Uses covering index `idx_raw_active_source_time_privacy` for active per-source counts.
    - Reflects append-only inserts, soft-deletes, Knowledge Vault page additions, Vault T1 writes,
      API local-agent mutations, and direct on-disk client config edits immediately with zero staleness.
    """
    hub_dir = tmp_path / "hub_connect"
    fake_home = tmp_path / "home_connect"
    (fake_home / ".cursor").mkdir(parents=True)
    store = HubStore(hub_dir)
    ts = now_ms()

    ev_br = _seed_raw(store, source="browser", source_id="b-1", kind="page_visit", t_start=ts - 5000)
    _seed_raw(store, source="ai_chat", source_id="c-1", kind="chat_turn", t_start=ts - 4000)

    # Seed Knowledge Vault with 1 wiki page
    kv_root = tmp_path / "my_vault"
    (kv_root / "wiki" / "concepts").mkdir(parents=True)
    (kv_root / "wiki" / "concepts" / "alpha.md").write_text("# Alpha\n", encoding="utf-8")
    KnowledgeVaultManager(hub_dir).update_config({"vault_path": str(kv_root)})

    # Seed Vault T1 projected field
    vault_pw = "TestPassphrase#Wave3R!"
    vstore = VaultStore(default_vault_dir(hub_dir))
    vstore.init_vault(vault_pw)
    vstore.put_record(
        vault_pw,
        kind="personal_profile",
        label="Owner Profile",
        secret_payload={"display_name": "Alex"},
        field_tiers={"display_name": "agent_readable"},
    )

    # Verify covering index plan on `raw_events`
    ro = sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True)
    try:
        plan = " | ".join(
            str(r[3])
            for r in ro.execute(
                "EXPLAIN QUERY PLAN SELECT source, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY source"
            ).fetchall()
        )
        assert "USING COVERING INDEX idx_raw_active_source" in plan, plan
    finally:
        ro.close()

    # Forbid slow paths during GET /api/v1/connect/overview
    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Forbidden slow scan called by /api/v1/connect/overview")

    monkeypatch.setattr(HubStore, "stats", _boom)
    monkeypatch.setattr(HubStore, "get_dream_status", _boom)
    monkeypatch.setattr(ac, "build_agent_visibility_snapshot", _boom)
    monkeypatch.setattr(wconn, "HubStore", _boom)
    ac.invalidate_agents_connect_cache()

    app = FastAPI()
    app.include_router(build_connect_router(hub_dir, home_dir=fake_home))

    with TestClient(app) as client:
        r0 = client.get("/api/v1/connect/overview")
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["ok"] is True
        assert d0["sources"]["total_events"] == 2
        items0 = {it["id"]: it for it in d0["sources"]["items"]}
        assert items0["browser"]["count"] == 1
        assert items0["ai_chat"]["count"] == 1
        assert items0["knowledge_vault"]["count"] == 1
        assert items0["vault_t1"]["count"] == 1
        assert d0["local"]["detected_count"] == 1
        assert d0["local"]["connected_count"] == 0

        # Warm calls should be well under 20ms
        warm_ms = []
        for _ in range(3):
            t0 = time.perf_counter()
            rw = client.get("/api/v1/connect/overview")
            warm_ms.append((time.perf_counter() - t0) * 1000.0)
            assert rw.status_code == 200
        assert statistics.median(warm_ms) < 25.0, f"Warm connect/overview too slow: {warm_ms}"

        # 1. Append-only insert increments via O(delta) rowid > prev_max_rowid
        _seed_raw(store, source="dev.github", source_id="g-1", kind="issue", t_start=ts - 2000)
        d1 = client.get("/api/v1/connect/overview").json()
        assert d1["sources"]["total_events"] == 3
        items1 = {it["id"]: it for it in d1["sources"]["items"]}
        assert items1["dev.github"]["count"] == 1

        # 2. Soft-delete (`deleted = 1`) immediately reconciles downward
        store.delete_raw(ev_br)
        d2 = client.get("/api/v1/connect/overview").json()
        assert d2["sources"]["total_events"] == 2
        items2 = {it["id"]: it for it in d2["sources"]["items"]}
        assert items2["browser"]["count"] == 0

        # 3. Adding a Knowledge Vault wiki page immediately updates `knowledge_vault` count
        (kv_root / "wiki" / "concepts" / "beta.md").write_text("# Beta\n", encoding="utf-8")
        d3 = client.get("/api/v1/connect/overview").json()
        items3 = {it["id"]: it for it in d3["sources"]["items"]}
        assert items3["knowledge_vault"]["count"] == 2

        # 4. Adding a Vault T1 field immediately updates `vault_t1` count
        vstore.put_record(
            vault_pw,
            kind="personal_profile",
            label="Work Profile",
            secret_payload={"role": "Engineer"},
            field_tiers={"role": "agent_readable"},
        )
        d4 = client.get("/api/v1/connect/overview").json()
        items4 = {it["id"]: it for it in d4["sources"]["items"]}
        assert items4["vault_t1"]["count"] == 2

        # 5. API local agent install + pause + resume immediately reflect
        r_inst = client.post("/api/v1/connect/local/install-all", json={"profile": "lite"})
        assert r_inst.status_code == 200
        assert "cursor" in r_inst.json()["installed_ids"]
        d5 = client.get("/api/v1/connect/overview").json()
        assert d5["local"]["connected_count"] == 1

        r_pause = client.post("/api/v1/connect/local/pause")
        assert r_pause.status_code == 200
        d6 = client.get("/api/v1/connect/overview").json()
        assert d6["local"]["paused"] is True
        assert d6["local"]["connected_count"] == 0

        r_res = client.post("/api/v1/connect/local/resume")
        assert r_res.status_code == 200
        d7 = client.get("/api/v1/connect/overview").json()
        assert d7["local"]["paused"] is False
        assert d7["local"]["connected_count"] == 1

        # 6. Direct out-of-band on-disk edit to `~/.cursor/mcp.json` invalidates via stat fingerprint
        cursor_cfg = fake_home / ".cursor" / "mcp.json"
        cursor_cfg.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        d8 = client.get("/api/v1/connect/overview").json()
        assert d8["local"]["connected_count"] == 0

        # 7. Explicit `?refresh=true` returns fresh 200
        r_ref = client.get("/api/v1/connect/overview", params={"refresh": "true"})
        assert r_ref.status_code == 200
        assert r_ref.json()["sources"]["total_events"] == 2

    store.close()


# ==============================================================================
# 3. P2-4: `/api/v1/onboarding/state` lock isolation & instant freshness
# ==============================================================================


def test_onboarding_state_zero_writer_lock_lightweight_agents_and_freshness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `/api/v1/onboarding/state`:
    - NEVER acquires `store._tx` on disk-backed DBs (uses dedicated RO SQLite connection).
    - NEVER triggers `build_agent_visibility_snapshot`, `get_dream_status`, or `measure_mcp_profile_tokens`.
    - Reflects append-only inserts, soft-deletes, Markdown card create/archive, and skill CRUD immediately.
    """
    hub_dir = tmp_path / "hub_onboard"
    fake_home = tmp_path / "home_onboard"
    (fake_home / ".cursor").mkdir(parents=True)
    store = HubStore(hub_dir)
    ts = now_ms()

    ev_chat = _seed_raw(store, source="ai_chat", source_id="chat-1", kind="chat_turn", t_start=ts - 5000)
    ev_br = _seed_raw(store, source="browser", source_id="br-1", kind="page_visit", t_start=ts - 4000)

    # Activate Markdown-First memory layer (citing ev_br so deleting ev_chat later leaves card intact,
    # and we also test evidence withdrawal explicitly)
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    ms.upsert_card(
        title="Prefer uv",
        body="Use uv for Python tests.",
        kind="preference",
        scope="global",
        evidence_ids=[ev_br],
    )

    def _boom(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Forbidden heavy helper called by /api/v1/onboarding/state")

    monkeypatch.setattr(ac, "build_agent_visibility_snapshot", _boom)
    monkeypatch.setattr(ac, "measure_mcp_profile_tokens", _boom)
    # Scope real `get_agents_connect_status` to fake_home so host machine agents don't leak into test
    orig_get_agents = ac.get_agents_connect_status
    monkeypatch.setattr(
        wso,
        "get_agents_connect_status",
        lambda d, **kw: orig_get_agents(d, **{**kw, "home_dir": fake_home}),
    )
    ac.invalidate_agents_connect_cache()

    ro_stub = _ReadOnlyStoreStub(hub_dir)
    app = FastAPI()
    app.include_router(
        build_skills_and_onboarding_router(root=hub_dir, store=ro_stub, knowledge_store=None)  # type: ignore[arg-type]
    )

    with TestClient(app) as client:
        r0 = client.get("/api/v1/onboarding/state")
        assert r0.status_code == 200
        s0 = r0.json()["summary"]
        assert s0["total_events"] == 2
        assert s0["ai_chat_events"] == 1
        assert s0["active_sources"] == 2
        assert s0["active_memories"] == 1
        assert s0["active_decisions"] == 0
        assert s0["detected_agents"] == 1
        assert s0["connected_agents"] == 0
        base_skills = s0["skills_count"]
        assert base_skills >= 4

        # Warm calls should be well under 20ms
        warm_ms = []
        for _ in range(3):
            t0 = time.perf_counter()
            rw = client.get("/api/v1/onboarding/state")
            warm_ms.append((time.perf_counter() - t0) * 1000.0)
            assert rw.status_code == 200
        assert statistics.median(warm_ms) < 25.0, f"Warm onboarding/state too slow: {warm_ms}"

        # 1. Append-only ai_chat + new source increment via rowid delta
        _seed_raw(store, source="ai_chat", source_id="chat-2", kind="chat_turn", t_start=ts - 2000)
        _seed_raw(store, source="dev.github", source_id="gh-1", kind="issue", t_start=ts - 1000)
        s1 = client.get("/api/v1/onboarding/state").json()["summary"]
        assert s1["total_events"] == 4
        assert s1["ai_chat_events"] == 2
        assert s1["active_sources"] == 3

        # 2. Soft-delete immediately reconciles counts down
        store.delete_raw(ev_chat)
        s2 = client.get("/api/v1/onboarding/state").json()["summary"]
        assert s2["total_events"] == 3
        assert s2["ai_chat_events"] == 1

        # 3. Adding a decision card in Markdown immediately updates active_decisions
        ms.upsert_card(
            title="Use SQLite RO connections",
            body="All read-heavy dashboard endpoints use query_only RO connections.",
            kind="decision",
            scope="global",
        )
        s3 = client.get("/api/v1/onboarding/state").json()["summary"]
        assert s3["active_memories"] == 1
        assert s3["active_decisions"] == 1

        # 4. Creating & deleting a custom skill immediately updates skills_count
        custom_md = "---\nname: wave3r-custom\ndescription: Custom test skill\n---\n\n# Wave3R\n"
        assert client.post("/api/v1/skills", json={"markdown": custom_md}).status_code == 200
        assert client.get("/api/v1/onboarding/state").json()["summary"]["skills_count"] == base_skills + 1
        assert client.delete("/api/v1/skills/wave3r-custom").status_code == 200
        assert client.get("/api/v1/onboarding/state").json()["summary"]["skills_count"] == base_skills

        # 5. Installing an agent immediately updates connected_agents (and GET still skips measure_mcp_profile_tokens!)
        with monkeypatch.context() as mp_install:
            mp_install.setattr(ac, "measure_mcp_profile_tokens", ac._ORIG_MEASURE_MCP_PROFILE_TOKENS)
            ac.install_agent_mcp("cursor", data_dir=hub_dir, home_dir=fake_home, profile="lite")
        s5 = client.get("/api/v1/onboarding/state").json()["summary"]
        assert s5["connected_agents"] == 1

        # 6. Explicit `?refresh=true` works cleanly
        assert client.get("/api/v1/onboarding/state", params={"refresh": "true"}).status_code == 200

    store.close()


# ==============================================================================
# 4. P2-4: `/api/v1/today/pulse` recursive streak, DST parity, & incremental caches
# ==============================================================================


def test_today_pulse_recursive_streak_dst_parity_and_covering_plans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `compute_today_pulse` produces identical 40-day streaks across fixed-offset (`WITH RECURSIVE`)
    and non-constant DST loop fallback paths, using covering index `idx_raw_active_time_source`.
    """
    hub_dir = tmp_path / "hub_streak_dst"
    store = HubStore(hub_dir)

    # Pick a date 10 days after US spring-forward (2026-03-08) so a 40-day lookback crosses a real DST boundary!
    la_tz = ZoneInfo("America/Los_Angeles")
    now_dst = datetime.datetime(2026, 3, 18, 15, 0, tzinfo=la_tz)
    now_local = datetime.datetime(2026, 3, 18, 15, 0).astimezone()
    local_tz = now_local.tzinfo

    assert wdream._is_constant_offset_window(now_local.date(), local_tz) is True
    assert wdream._is_constant_offset_window(now_dst.date(), now_dst.tzinfo) is False

    # Seed 40 consecutive days ending on 2026-03-18 in local tz (with a gap at day 40, plus an older event at day 45)
    with store._tx(True) as conn:
        rows = []
        for back in [*range(0, 40), 45]:
            d = now_local.date() - datetime.timedelta(days=back)
            ts = _day_midday_ms(d, local_tz)
            src = ("ai_chat", "browser", "window")[back % 3]
            rows.append(
                (
                    f"ev_s_{back}",
                    src,
                    "test",
                    f"s_{back}",
                    "note",
                    ts,
                    ts,
                    ts,
                    "dev",
                    "user",
                    "proj",
                    None,
                    "shareable",
                    1.0,
                    None,
                    f"T {back}",
                    f"Body {back}",
                    None,
                    10,
                    "",
                    "{}",
                    0,
                    1,
                    ts,
                    ts,
                )
            )
        conn.executemany(
            """INSERT INTO raw_events
               (id, source, connector, source_id, kind, t_start, t_end, t_observed, device_id,
                actor, project, episode_id, privacy_tier, attention, curation_tier, title, body_text,
                body_blob_sha256, body_char_len, locator, event_json, deleted, revision, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )

    ro = sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True)
    ro.row_factory = sqlite3.Row
    try:
        # 1. Fixed-offset `WITH RECURSIVE` fast path
        p_recursive = compute_today_pulse(ro, now_dt=now_local, data_dir=hub_dir)
        # 2. Exact day-by-day fallback path (used for DST tzinfo)
        monkeypatch.setattr(wdream, "_is_constant_offset_window", lambda *_a, **_kw: False)
        p_fallback = compute_today_pulse(ro, now_dt=now_local, data_dir=hub_dir)

        assert p_recursive["rhythm"]["streak_days"] == 40
        assert p_fallback["rhythm"]["streak_days"] == 40
        assert p_recursive["rhythm"]["active_sources_count"] == 3
        assert p_fallback["rhythm"]["active_sources_count"] == 3
        assert p_recursive["rhythm"]["days"] == p_fallback["rhythm"]["days"]
        assert sum(d["count"] for d in p_recursive["rhythm"]["days"]) == 7

        # Verify EXPLAIN QUERY PLAN for recursive streak uses covering index
        d7_s, d7_e = wdream._local_day_bounds_ms(now_local.date() - datetime.timedelta(days=7), local_tz)
        rec_plan = " | ".join(
            str(r[3])
            for r in ro.execute(
                """EXPLAIN QUERY PLAN
                   WITH RECURSIVE walk(step, ds, de) AS (
                       SELECT 0, ?, ?
                       WHERE EXISTS (SELECT 1 FROM raw_events WHERE deleted = 0 AND t_start >= ? AND t_start < ?)
                       UNION ALL
                       SELECT step + 1, ds - 86400000, ds
                       FROM walk
                       WHERE step < 358
                         AND EXISTS (SELECT 1 FROM raw_events WHERE deleted = 0 AND t_start >= ds - 86400000 AND t_start < ds)
                   )
                   SELECT COUNT(*) FROM walk""",
                (d7_s, d7_e, d7_s, d7_e),
            ).fetchall()
        )
        assert "USING COVERING INDEX idx_raw_active_time_source" in rec_plan, rec_plan
        assert "SCAN raw_events" not in rec_plan, rec_plan
    finally:
        ro.close()
    store.close()


def test_today_pulse_incremental_links_rhythm_md_cache_and_swr_reconcile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `/api/v1/today/pulse` on a simulated huge-DB links threshold:
    1) Tracks `links_total` incrementally via `rowid > prev_max_rowid` on inserts without full `COUNT(*)`,
    2) Reconciles tail deletes immediately and middle-row deletes via SWR background reconcile on TTL expiry,
    3) Updates today's rhythm & active_sources incrementally on append-only writes without re-parsing
       unchanged Markdown memory cards,
    4) Immediately reflects backfills, soft-deletes breaking streak, and Markdown card edits.
    """
    hub_dir = tmp_path / "hub_pulse_inc"
    store = HubStore(hub_dir)
    now_local = datetime.datetime.now().astimezone()
    today = now_local.date()
    tz = now_local.tzinfo
    now_ts = int(now_local.timestamp() * 1000)

    # Seed 5 consecutive days of raw_events (today - 4 .. today) and 25 links
    ev_ids: list[str] = []
    for back in range(4, -1, -1):
        d = today - datetime.timedelta(days=back)
        eid = _seed_raw(
            store,
            source="ai_chat" if back % 2 == 0 else "browser",
            source_id=f"d-{back}",
            t_start=_day_midday_ms(d, tz),
        )
        ev_ids.append(eid)

    with store._tx(True) as conn:
        conn.executemany(
            """INSERT INTO links (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
               VALUES (?, ?, ?, ?, 0.9, '', 'test', ?)""",
            [(f"lnk_{i}", ev_ids[0], ev_ids[1], f"rel_{i}", now_ts) for i in range(25)],
        )
        base_links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])

    # Activate Markdown memory with 1 card and spy on `MarkdownMemoryStore.list_cards`
    ms = MarkdownMemoryStore(memory_root_dir(hub_dir))
    ms.upsert_card(
        title="Stay fast",
        body="Avoid full table scans on hot endpoints.",
        kind="preference",
        scope="global",
        evidence_ids=[ev_ids[-1]],
    )
    md_parse_calls = {"count": 0}
    orig_list_cards = MarkdownMemoryStore.list_cards

    def _spy_list_cards(self: MarkdownMemoryStore, *args: Any, **kwargs: Any) -> Any:
        md_parse_calls["count"] += 1
        return orig_list_cards(self, *args, **kwargs)

    monkeypatch.setattr(MarkdownMemoryStore, "list_cards", _spy_list_cards)
    # Lower huge-DB links threshold to 10 so our 25-link test DB exercises the exact huge-DB incremental & SWR paths!
    monkeypatch.setattr(wdream, "_LINKS_EXACT_INLINE_THRESHOLD", 10)

    # Controllable monotonic clock for deterministic SWR reconcile test
    real_monotonic = time.monotonic
    clock_offset = {"sec": 0.0}
    monkeypatch.setattr(wdream.time, "monotonic", lambda: real_monotonic() + clock_offset["sec"])

    ro_stub = _ReadOnlyStoreStub(hub_dir)
    app = FastAPI()
    app.include_router(build_dream_router(ro_stub))  # type: ignore[arg-type]

    with TestClient(app) as client:
        # 1. Cold call seeds exact links, streak=5, active_sources=2, parses MD once
        p0 = client.get("/api/v1/today/pulse").json()
        assert p0["rhythm"]["links_total"] == base_links
        assert p0["rhythm"]["streak_days"] == 5
        assert p0["rhythm"]["active_sources_count"] == 2
        assert p0["rhythm"]["days"][-1]["count"] == 1
        assert p0["recall"]["active_memories"] == 1
        assert md_parse_calls["count"] == 1

        # 2. Append 3 new links + 2 new today raw_events (new source `dev.github`):
        #    PRAGMA data_version bumps, yet MD cards MUST NOT be re-parsed!
        with store._tx(True) as conn:
            conn.executemany(
                """INSERT INTO links (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
                   VALUES (?, ?, ?, ?, 0.9, '', 'test', ?)""",
                [(f"lnk_new_{i}", ev_ids[1], ev_ids[2], f"rel_new_{i}", now_ts) for i in range(3)],
            )
        _seed_raw(store, source="dev.github", source_id="gh-today-1", t_start=_day_midday_ms(today, tz) + 1000)
        _seed_raw(store, source="dev.github", source_id="gh-today-2", t_start=_day_midday_ms(today, tz) + 2000)
        with store._tx(False) as conn:
            after_add_links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])

        p1 = client.get("/api/v1/today/pulse").json()
        assert p1["rhythm"]["links_total"] == after_add_links
        assert p1["rhythm"]["streak_days"] == 5
        assert p1["rhythm"]["days"][-1]["count"] == 3
        assert p1["rhythm"]["active_sources_count"] == 3
        assert md_parse_calls["count"] == 1, "Unchanged MD dir must not be re-parsed on DB data_version bump"

        # 3. Historical backfill (2 days ago) immediately updates that historical day bucket without MD re-parse
        d2 = today - datetime.timedelta(days=2)
        _seed_raw(store, source="clipboard", source_id="clip-backfill", t_start=_day_midday_ms(d2, tz) + 500)
        p2 = client.get("/api/v1/today/pulse").json()
        assert p2["rhythm"]["days"][-3]["count"] == 2
        assert p2["rhythm"]["active_sources_count"] == 4
        assert md_parse_calls["count"] == 1

        # 4. Middle-row link delete + TTL expiry triggers background SWR reconcile without blocking,
        #    and invalidates `pulse_ro["cache_key"]`/`cache_data` so a NORMAL GET (unchanged data_version,
        #    without `refresh=true`) immediately serves the reconciled `links_total`!
        with store._tx(True) as conn:
            conn.execute("DELETE FROM links WHERE id IN ('lnk_0', 'lnk_1')")
            expected_after_mid_del = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
        clock_offset["sec"] = 400.0
        # Trigger dv bump via SWR; first call returns quickly and kicks off bg reconcile
        p3 = client.get("/api/v1/today/pulse").json()
        assert p3["rhythm"]["links_total"] in (expected_after_mid_del, expected_after_mid_del + 2)
        # Poll NORMAL GET `/api/v1/today/pulse` (NO `refresh=true`, unchanged `data_version`) until bg finishes
        deadline = real_monotonic() + 2.0
        observed = p3["rhythm"]["links_total"]
        while real_monotonic() < deadline and observed != expected_after_mid_del:
            time.sleep(0.02)
            observed = client.get("/api/v1/today/pulse").json()["rhythm"]["links_total"]
        assert observed == expected_after_mid_del, (
            f"Normal GET /api/v1/today/pulse stayed stale after bg links reconcile (expected {expected_after_mid_del}, got {observed})"
        )
        assert md_parse_calls["count"] == 1

        # 4b. Also guard explicit `?refresh=true` before TTL expiry -> normal GET (unchanged dv) converges!
        with store._tx(True) as conn:
            conn.execute("DELETE FROM links WHERE id IN ('lnk_2', 'lnk_3')")
            expected_after_mid_del2 = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
        # Populate `cache_data` at the new `dv` (still stale by +2 before reconcile)
        stale_before_ref = client.get("/api/v1/today/pulse").json()["rhythm"]["links_total"]
        assert stale_before_ref == expected_after_mid_del2 + 2
        # Explicit refresh spawns background reconcile without bumping DB `data_version`
        assert client.get("/api/v1/today/pulse", params={"refresh": "true"}).status_code == 200
        deadline2 = real_monotonic() + 2.0
        observed2 = stale_before_ref
        while real_monotonic() < deadline2 and observed2 != expected_after_mid_del2:
            time.sleep(0.02)
            observed2 = client.get("/api/v1/today/pulse").json()["rhythm"]["links_total"]
        assert observed2 == expected_after_mid_del2, (
            f"Normal GET stayed trapped behind stale cache_data after refresh bg reconcile (expected {expected_after_mid_del2}, got {observed2})"
        )

        # 5. Tail link delete (`cur_max_rid < prev_max_rid`) immediately recounts downward
        with store._tx(True) as conn:
            tail_id = conn.execute("SELECT id FROM links ORDER BY rowid DESC LIMIT 1").fetchone()[0]
            conn.execute("DELETE FROM links WHERE id = ?", (tail_id,))
            expected_after_tail_del = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
        p4 = client.get("/api/v1/today/pulse").json()
        assert p4["rhythm"]["links_total"] == expected_after_tail_del

        # 6. Soft-deleting yesterday's raw_events immediately drops streak to 1 (today only)
        y_start, y_end = wdream._local_day_bounds_ms(today - datetime.timedelta(days=1), tz)
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted = 1 WHERE t_start >= ? AND t_start < ?", (y_start, y_end))
        p5 = client.get("/api/v1/today/pulse").json()
        assert p5["rhythm"]["streak_days"] == 1

        # 7. Adding a new Markdown card changes `md_sig` and triggers exactly one MD re-parse
        parses_before_md_edit = md_parse_calls["count"]
        ms.upsert_card(
            title="New card",
            body="Markdown card change must invalidate cached MD cards immediately.",
            kind="fact",
            scope="global",
        )
        p6 = client.get("/api/v1/today/pulse").json()
        assert p6["recall"]["active_memories"] == 2
        assert md_parse_calls["count"] == parses_before_md_edit + 1

    store.close()


def test_today_pulse_boot_warmup_single_flight_on_ro_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify boot links warmup runs cleanly on a read-only store stub and coalesces with first GET."""
    hub_dir = tmp_path / "hub_boot_warm"
    store = HubStore(hub_dir)
    ts = now_ms()
    e1 = _seed_raw(store, source="browser", source_id="b1", t_start=ts - 1000)
    e2 = _seed_raw(store, source="ai_chat", source_id="a1", t_start=ts - 500)
    with store._tx(True) as conn:
        conn.executemany(
            """INSERT INTO links (id, src_id, dst_id, relation, confidence, evidence, method, created_at)
               VALUES (?, ?, ?, ?, 0.9, '', 'test', ?)""",
            [(f"bl_{i}", e1, e2, f"r_{i}", ts) for i in range(15)],
        )
        expected_links = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
    store.close()

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("RAW_MEMORY_DISABLE_WARMUP", raising=False)
    monkeypatch.setattr(wdream, "_LINKS_EXACT_INLINE_THRESHOLD", 5)

    ro_stub = _ReadOnlyStoreStub(hub_dir)
    app = FastAPI()
    app.include_router(build_dream_router(ro_stub))  # type: ignore[arg-type]

    with TestClient(app) as client:
        r = client.get("/api/v1/today/pulse")
        assert r.status_code == 200
        assert r.json()["rhythm"]["links_total"] == expected_links


# ==============================================================================
# 5. `agent_connect`: client scan fingerprint cache & incremental visibility
# ==============================================================================


def test_agent_connect_visibility_incremental_and_client_fingerprint_invalidation(
    tmp_path: Path,
) -> None:
    """Verify `build_agent_visibility_snapshot` stays exact across inserts, soft-deletes,
    privacy flips, and DB removal; and `get_agents_connect_status` reflects on-disk edits immediately.
    """
    hub_dir = tmp_path / "hub_vis"
    fake_home = tmp_path / "home_vis"
    (fake_home / ".cursor").mkdir(parents=True)
    store = HubStore(hub_dir)
    ts = now_ms()

    ev_pub = _seed_raw(store, source="browser", source_id="b1", t_start=ts - 5000, privacy_tier="shareable")
    ev_conn = _seed_raw(store, source="dev.github", source_id="g1", t_start=ts - 4000, privacy_tier="local_only")

    ac.invalidate_agents_connect_cache()
    v0 = ac.build_agent_visibility_snapshot(hub_dir)
    assert v0["raw_shareable"] == 1
    assert v0["raw_local_only"] == 1
    assert v0["connector_shareable"] == 0
    assert v0["connector_local_only"] == 1

    # Append-only insert (incremental rowid > prev_max_rowid)
    _seed_raw(store, source="dev.github", source_id="g2", t_start=ts - 3000, privacy_tier="shareable")
    v1 = ac.build_agent_visibility_snapshot(hub_dir)
    assert v1["raw_shareable"] == 2
    assert v1["raw_local_only"] == 1
    assert v1["connector_shareable"] == 1
    assert v1["connector_local_only"] == 1

    # Soft-delete + privacy flip (same max_rowid -> exact reconcile)
    store.delete_raw(ev_pub)
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET privacy_tier = 'shareable' WHERE id = ?", (ev_conn,))
    v2 = ac.build_agent_visibility_snapshot(hub_dir)
    assert v2["raw_shareable"] == 2
    assert v2["raw_local_only"] == 0
    assert v2["connector_shareable"] == 2
    assert v2["connector_local_only"] == 0

    # Memory addition reflects immediately
    store.save_manual_memory(
        MemoryCurationIn(
            title="Vis test",
            body="Visibility snapshot tracks memories accurately.",
            kind="fact",
            project="wave3r",
            evidence_ids=[ev_conn],
        )
    )
    v3 = ac.build_agent_visibility_snapshot(hub_dir)
    assert v3["memories_shareable"] == 1

    # Client scan cache: lightweight flags work, and direct disk edit invalidates immediately
    st0 = ac.get_agents_connect_status(
        hub_dir,
        home_dir=fake_home,
        include_visibility=False,
        include_dream_status=False,
        include_snippets=False,
    )
    assert st0["visibility"] == {}
    assert st0["dream_status"] == {}
    assert st0["connected_count"] == 0

    ac.install_agent_mcp("cursor", data_dir=hub_dir, home_dir=fake_home, profile="lite")
    st1 = ac.get_agents_connect_status(
        hub_dir,
        home_dir=fake_home,
        include_visibility=False,
        include_dream_status=False,
        include_snippets=False,
    )
    assert st1["connected_count"] == 1

    # Direct file edit outside API invalidates fingerprint cache immediately
    (fake_home / ".cursor" / "mcp.json").write_text("{}", encoding="utf-8")
    st2 = ac.get_agents_connect_status(
        hub_dir,
        home_dir=fake_home,
        include_visibility=False,
        include_dream_status=False,
        include_snippets=False,
    )
    assert st2["connected_count"] == 0

    # Full Workbench app smoke check across all 3 endpoints
    with TestClient(create_workbench_app(hub_dir, enable_plugin_scheduler=False)) as wb:
        assert wb.get("/api/v1/connect/overview").status_code == 200
        assert wb.get("/api/v1/onboarding/state").status_code == 200
        assert wb.get("/api/v1/today/pulse").status_code == 200

    store.close()
    # Removing DB cleanly resets visibility snapshot to zeros without crashing
    (hub_dir / "hub.sqlite3").unlink()
    v_gone = ac.build_agent_visibility_snapshot(hub_dir)
    assert v_gone["raw_shareable"] == 0
    assert v_gone["memories_shareable"] == 0
