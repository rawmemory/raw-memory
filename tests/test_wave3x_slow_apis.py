"""Wave 3X-1 regression, EQP, parity, concurrency & multipart DoS tests.

Covers:
1. [P0] Chat feed privacy & delete 2-query PK + `idx_raw_active_feed_kind_time` lookup
   (eliminates 24-39s full scan and avoids holding `BEGIN IMMEDIATE` across lookups).
2. [P1] `/api/timeline/memory` per-episode `idx_raw_episode_time` seek + cross-episode fallback,
   Markdown card directory-signature cache (eliminating duplicate disk scan), and indexed `ep_sql`.
3. [P1] Elimination of `_probe_raw_events_state` from `_get_connector_feed_rows`,
   `_get_im_sessions_by_key`, and `_get_ai_chat_index` via `PRAGMA data_version` gating.
4. [P1] Incremental `rowid > max_rowid` delta + `context_changes` + `local_only` delete guards
   in `HubStore.get_context_health`, `_inventory_by_source`, `_get_inventory_by_source_cached`,
   `/api/channels/status`, plus single-parse `live_state.active_counts` exact SQL parity.
5. [P1 #693 P1-5] Strict `Content-Length` + streamed body size cap (`<= 29 MiB`) returning 413
   BEFORE Starlette `Request.form()` parses or spools multipart vault attachment uploads.
"""

from __future__ import annotations

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

import context_eval.workbench_channels_vault as wcv
from context_eval.workbench import create_workbench_app
from context_hub import live_state
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import memory_root_dir
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seed_event(
    store: HubStore,
    *,
    source: str,
    kind: str,
    source_id: str,
    t_start: int,
    t_end: int | None = None,
    title: str = "Title",
    text: str = "Substantive body text for regression testing.",
    actor: str = "owner",
    tier: str = "shareable",
    connector: str = "test-conn",
    context: dict[str, Any] | None = None,
    project: str | None = None,
    valid_until: int | None = None,
) -> str:
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=t_start,
            t_end=t_end if t_end is not None else t_start + 1000,
            actor=actor,
            project=project,
            valid_until=valid_until,
            privacy={"tier": tier},
            content={"title": title, "text": text},
            context=context or {},
            provenance={"connector": connector, "source_id": source_id},
        ),
        write_l0=False,
        sync_md=False,
    )
    return str(res["event"]["id"])


def _minimal_png() -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
        b"\x00\x00\x00\x00IEND\xaeB`\x82"
    )


# ---------------------------------------------------------------------------
# 1. [P0] Chat Feed Privacy & Delete Lookup EQP + Pre-Write-Lock Resolution
# ---------------------------------------------------------------------------


def test_p0_chat_feed_lookup_uses_pk_and_partial_feed_index_and_avoids_write_lock_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_feed_p0"
    store = HubStore(hub_dir)
    ts = now_ms()

    # Seed unrelated filler events plus stitched article chunks + moment
    for i in range(40):
        _seed_event(
            store,
            source="browser",
            kind="page_visit",
            source_id=f"filler-{i}",
            t_start=ts - 100_000 + i * 100,
            text=f"Unrelated filler page visit {i}",
        )

    art_id = "art_w3x_001"
    a1 = _seed_event(
        store,
        source="wechat",
        kind="article_read",
        source_id="art-c1",
        t_start=ts - 5000,
        text="Chunk one content.",
        tier="shareable",
        context={"article_id": art_id, "article_title": "Wave 3X Article"},
    )
    a2 = _seed_event(
        store,
        source="wechat",
        kind="article_read",
        source_id="art-c2",
        t_start=ts - 4000,
        text="Chunk two content.",
        tier="shareable",
        context={"article_id": art_id, "article_title": "Wave 3X Article"},
    )
    mom_id = _seed_event(
        store,
        source="wechat",
        kind="moment_post",
        source_id="mom-1",
        t_start=ts - 3000,
        text="A moment post.",
        tier="local_only",
    )

    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)

    # Verify EQP on both lookup queries uses PK + idx_raw_active_feed_kind_time (NEVER idx_raw_citation_state)
    with sqlite3.connect(f"file:{hub_dir / 'hub.sqlite3'}?mode=ro", uri=True) as ro:
        ro.row_factory = sqlite3.Row
        pk_eqp = [
            str(r["detail"])
            for r in ro.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM raw_events WHERE deleted = 0 AND id = ?",
                (mom_id,),
            ).fetchall()
        ]
        assert any("SEARCH raw_events" in d and "id=?" in d for d in pk_eqp), pk_eqp

        for extra_kind in ("", " AND +kind = 'article_read'"):
            feed_eqp = [
                str(r["detail"])
                for r in ro.execute(
                    f"""EXPLAIN QUERY PLAN SELECT id FROM raw_events
                        WHERE deleted = 0
                          AND kind IN {wcv._CONNECTOR_FEED_KINDS_SQL}
                          {extra_kind}
                          AND (json_extract(event_json, '$.context.article_id') = ?
                               OR json_extract(event_json, '$.context.session_id') = ?)
                        ORDER BY t_start DESC""",
                    (art_id, art_id),
                ).fetchall()
            ]
            assert any("idx_raw_active_feed_kind_time" in d for d in feed_eqp), feed_eqp
            assert not any("idx_raw_citation_state" in d for d in feed_eqp), feed_eqp

        assert set(wcv._resolve_feed_target_ids(ro, art_id, surface="articles")) == {a1, a2}
        assert wcv._resolve_feed_target_ids(ro, mom_id, surface="moments") == [mom_id]

    # Track HubStore._tx(write=...) calls to prove DELETE 404 NEVER acquires write lock
    tx_calls: list[bool] = []
    orig_tx = HubStore._tx

    def _spy_tx(self: HubStore, write: bool = False, *, batch: bool = False):
        tx_calls.append(bool(write))
        return orig_tx(self, write, batch=batch)

    monkeypatch.setattr(HubStore, "_tx", _spy_tx)

    with TestClient(app) as client:
        # 404 delete MUST NOT acquire BEGIN IMMEDIATE write lock!
        tx_calls.clear()
        r_404 = client.delete("/api/channels/chat/feed/does_not_exist_target")
        assert r_404.status_code == 404
        assert tx_calls == [False], f"404 delete should only read-lookup, got tx_calls={tx_calls}"

        # Stale clients cannot mutate an entire feed through the retired route.
        before = client.get("/api/channels/chat/feeds").json()["articles"]
        tx_calls.clear()
        r_priv = client.post(
            "/api/channels/chat/feed/privacy",
            json={"target_id": art_id, "surface": "articles", "tier": "local_only"},
        )
        assert r_priv.status_code == 410
        assert True not in tx_calls
        assert client.get("/api/channels/chat/feeds").json()["articles"] == before

        # Delete stitched article resolves in RO tx first, then deletes matched PKs in write tx
        tx_calls.clear()
        r_del = client.delete(f"/api/channels/chat/feed/{art_id}")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] == 2
        assert tx_calls[0] is False and True in tx_calls

        # Feed count & moment state stay accurate
        feeds_after_del = client.get("/api/channels/chat/feeds").json()
        assert feeds_after_del["counts"]["articles"] == 0
        assert feeds_after_del["counts"]["moments"] == 1

        # Deleting single moment by PK works
        r_del_m = client.delete(f"/api/channels/chat/feed/{mom_id}")
        assert r_del_m.status_code == 200
        assert r_del_m.json()["deleted"] == 1
        assert client.get("/api/channels/chat/feeds").json()["counts"]["total"] == 0
    store.close()


# ---------------------------------------------------------------------------
# 2. [P1] /api/timeline/memory — Evidence Seek, MD Card Cache, Indexed ep_sql
# ---------------------------------------------------------------------------


def test_p1_timeline_memory_episode_seek_md_cache_and_ep_sql_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_timeline_p1"
    store = HubStore(hub_dir)
    ts = now_ms()

    # Seed an episode with 36 events to verify LIMIT 30 + exact total evidence_count + DESC ordering
    ev_ids: list[str] = []
    for i in range(36):
        ev_ids.append(
            _seed_event(
                store,
                source="browser",
                kind="page_visit",
                source_id=f"ep-big-{i}",
                t_start=ts - 60_000 + i * 1000,
                title=f"Big Ep Page {i}",
                text=f"Body for big episode page {i}",
            )
        )

    # Also seed a cross-episode link (raw_events.episode_id != episode_events.episode_id)
    cross_ev = _seed_event(
        store,
        source="clipboard",
        kind="copy",
        source_id="cross-ev-1",
        t_start=ts - 10_000,
        title="Cross Episode Snippet",
        text="Cross-linked evidence text",
    )
    null_ev = _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        source_id="null-tend-ev",
        t_start=ts - 5_000,
        title="Null t_end turn",
        text="Turn in null t_end episode",
    )
    old_ts = ts - 10 * 86_400_000
    cur_ev = _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        source_id="cur-old-ev",
        t_start=old_ts,
        title="Old curated turn",
        text="Curated today from 10 days ago",
    )
    cross_ep_id = "ep_cross_link_test"
    skipped_ep_id = "ep_skipped_low_sig"
    old_pending_ep_id = "ep_old_pending"
    curated_old_ep_id = "ep_curated_recent_upd"
    with store._tx(True) as conn:
        # Put all 36 browser events into one dedicated episode
        big_ep_id = "ep_big_36"
        conn.execute(
            """INSERT INTO episodes (id, primary_source, status, privacy_tier, t_start, t_end, created_at, updated_at, title, summary)
               VALUES (?, 'browser', 'pending_curation', 'shareable', ?, ?, ?, ?, 'Big 36 Episode', 'Overview 36')""",
            (big_ep_id, ts - 60_000, ts - 25_000, ts - 60_000, ts - 25_000),
        )
        for eid in ev_ids:
            conn.execute("UPDATE raw_events SET episode_id = ? WHERE id = ?", (big_ep_id, eid))
            conn.execute("DELETE FROM episode_events WHERE raw_id = ?", (eid,))
            conn.execute(
                "INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)", (big_ep_id, eid)
            )

        # Cross-episode where raw_events.episode_id points elsewhere, only episode_events links it
        conn.execute(
            """INSERT INTO episodes (id, primary_source, status, privacy_tier, t_start, t_end, created_at, updated_at, title, summary)
               VALUES (?, 'clipboard', 'pending_curation', 'shareable', ?, ?, ?, ?, 'Cross Link Ep', 'Cross summary')""",
            (cross_ep_id, ts - 11_000, ts - 9_000, ts - 11_000, ts - 9_000),
        )
        conn.execute(
            "INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)", (cross_ep_id, cross_ev)
        )

        # Skipped low-signal episode today (excluded unless include_dismissed=True)
        conn.execute(
            """INSERT INTO episodes (id, primary_source, status, privacy_tier, t_start, t_end, created_at, updated_at, title, summary)
               VALUES (?, 'ai_chat', 'skipped_low_signal', 'shareable', ?, ?, ?, ?, 'Skipped Ep', 'Noise summary')""",
            (skipped_ep_id, ts - 5_000, ts - 4_000, ts - 5_000, ts - 4_000),
        )
        conn.execute("UPDATE raw_events SET episode_id = ? WHERE id = ?", (skipped_ep_id, null_ev))
        conn.execute("DELETE FROM episode_events WHERE raw_id = ?", (null_ev,))
        conn.execute(
            "INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)",
            (skipped_ep_id, null_ev),
        )

        # Old pending episode (10 days ago, must NOT appear in range=today)
        conn.execute(
            """INSERT INTO episodes (id, primary_source, status, privacy_tier, t_start, t_end, created_at, updated_at, title, summary)
               VALUES (?, 'ai_chat', 'pending_curation', 'shareable', ?, ?, ?, ?, 'Old Pending Ep', 'Old summary')""",
            (old_pending_ep_id, old_ts, old_ts, old_ts, old_ts),
        )

        # Curated episode with old t_end (10 days ago) but updated_at today (must appear via curated branch)
        conn.execute(
            """INSERT INTO episodes (id, primary_source, status, privacy_tier, t_start, t_end, created_at, updated_at, title, summary)
               VALUES (?, 'ai_chat', 'curated', 'shareable', ?, ?, ?, ?, 'Curated Today Ep', 'Curated summary')""",
            (curated_old_ep_id, old_ts, old_ts, old_ts, ts - 2_000),
        )
        conn.execute("UPDATE raw_events SET episode_id = ? WHERE id = ?", (curated_old_ep_id, cur_ev))
        conn.execute("DELETE FROM episode_events WHERE raw_id = ?", (cur_ev,))
        conn.execute(
            "INSERT INTO episode_events (episode_id, raw_id) VALUES (?, ?)",
            (curated_old_ep_id, cur_ev),
        )

    # Set up Markdown-First memory store with active, expired, archived, and decision cards
    mem_dir = memory_root_dir(hub_dir)
    md_store = MarkdownMemoryStore(mem_dir)
    md_store.upsert_card(
        title="Active Fact Card",
        body="Active fact content.",
        kind="fact",
        scope="global",
        status="active",
    )
    md_store.upsert_card(
        title="Active Decision Card",
        body="We chose SQLite partial indexes.",
        kind="decision",
        scope="project",
        project="demo-proj",
        status="active",
    )
    md_store.upsert_card(
        title="Expired Card",
        body="Should not count as active.",
        kind="fact",
        scope="global",
        status="active",
        expires_at="2020-01-01",
    )
    arch = md_store.upsert_card(
        title="Archived Card",
        body="Archived content.",
        kind="preference",
        scope="global",
        status="active",
    )
    md_store.archive_card(arch.id, status="archived")

    # Spy on MarkdownMemoryStore.list_cards to verify single disk scan + warm cache hit!
    list_calls = {"n": 0}
    orig_list_cards = MarkdownMemoryStore.list_cards

    def _spy_list_cards(self: MarkdownMemoryStore, *args: Any, **kwargs: Any):
        list_calls["n"] += 1
        return orig_list_cards(self, *args, **kwargs)

    monkeypatch.setattr(MarkdownMemoryStore, "list_cards", _spy_list_cards)

    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        r1 = client.get("/api/timeline/memory", params={"range": "today", "kind": "all", "limit": 80})
        assert r1.status_code == 200
        d1 = r1.json()
        # Cold request scans Markdown disk AT MOST ONCE (not twice!)
        assert list_calls["n"] == 1, f"Expected 1 list_cards scan on cold call, got {list_calls['n']}"

        # Warm request hits full directory signature cache (0 additional disk scans!)
        r2 = client.get("/api/timeline/memory", params={"range": "today", "kind": "all", "limit": 80})
        assert r2.status_code == 200
        assert list_calls["n"] == 1, f"Expected 0 extra list_cards scans on warm call, got {list_calls['n']}"
        assert r2.json() == d1

        # Verify summary counts match active-only filtering (1 active decision, 1 active fact; expired/archived excluded)
        assert d1["summary"]["decisions_active"] == 1
        assert d1["summary"]["memories_active"] == 1
        assert d1["summary"]["kind_counts"]["decision"] == 1
        assert d1["summary"]["kind_counts"]["fact"] == 1
        assert d1["summary"]["kind_counts"]["preference"] == 0

        items_by_id = {it["id"]: it for it in d1["items"]}
        assert big_ep_id in items_by_id
        big_ep = items_by_id[big_ep_id]
        assert big_ep["evidence_count"] == 36
        assert big_ep["sources"][0]["count"] == 30
        assert len(big_ep["evidence_ids"]) == 24
        # Top evidence_ids must be the 24 NEWEST events (DESC order)
        assert big_ep["evidence_ids"][0] == ev_ids[-1]
        assert big_ep["evidence_ids"][-1] == ev_ids[-24]

        # Cross-episode link and curated-today old episode MUST appear; skipped/old pending excluded
        assert cross_ep_id in items_by_id
        assert items_by_id[cross_ep_id]["evidence_ids"] == [cross_ev]
        assert curated_old_ep_id in items_by_id
        assert skipped_ep_id not in items_by_id
        assert old_pending_ep_id not in items_by_id

        # include_dismissed=True includes skipped_low_signal episode
        r_inc = client.get(
            "/api/timeline/memory",
            params={"range": "today", "kind": "all", "include_dismissed": "true", "limit": 80},
        )
        assert r_inc.status_code == 200
        assert skipped_ep_id in {it["id"] for it in r_inc.json()["items"]}

        # Mutating a card on disk invalidates the signature cache immediately
        md_store.upsert_card(
            title="New Active Preference",
            body="Prefer fast indexed seeks.",
            kind="preference",
            scope="global",
            status="active",
        )
        r3 = client.get("/api/timeline/memory", params={"range": "today", "kind": "all", "limit": 80})
        assert r3.status_code == 200
        assert list_calls["n"] == 2
        assert r3.json()["summary"]["memories_active"] == 2
        assert r3.json()["summary"]["kind_counts"]["preference"] == 1
    store.close()


def test_timeline_refreshes_preserved_mtime_and_scheduled_cards(tmp_path, monkeypatch):
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    root = tmp_path / "timeline"
    store = HubStore(root, initialize_memory=True)
    store.close()
    ms = MarkdownMemoryStore(memory_root_dir(root))
    original = ms.upsert_card(kind="fact", title="Draft", body="OLD EDITION")
    start = now_ms() + 60_000
    ms.upsert_card(kind="fact", title="Scheduled", body="LATER EDITION", valid_at_ms=start)
    monkeypatch.setattr("context_hub.md_memory.now_ms", lambda: start - 1)
    app = create_workbench_app(root, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        def timeline():
            response = client.get("/api/timeline/memory", params={"range": "all", "kind": "all"})
            assert response.status_code == 200
            return response.json()

        cold = timeline()
        assert cold["summary"]["memories_active"] == 1
        assert "OLD EDITION" in str(cold) and "LATER EDITION" not in str(cold)
        monkeypatch.setattr("context_hub.md_memory.now_ms", lambda: start)
        assert timeline()["summary"]["memories_active"] == 2

        path = ms.root / original.rel_path
        st = path.stat()
        path.write_bytes(path.read_bytes().replace(b"OLD EDITION", b"NEW EDITION"))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        refreshed = timeline()
        assert "NEW EDITION" in str(refreshed) and "OLD EDITION" not in str(refreshed)
        assert "LATER EDITION" in str(refreshed)


# ---------------------------------------------------------------------------
# 3. [P1] Zero `_probe_raw_events_state` in Feeds, IM Sessions & AI Chat Index
# ---------------------------------------------------------------------------


def test_p1_feeds_im_sessions_and_ai_chat_never_call_full_table_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_no_probe"
    store = HubStore(hub_dir)
    ts = now_ms()

    mom1 = _seed_event(
        store,
        source="im.demo",
        kind="moment_post",
        source_id="m1",
        t_start=ts - 5000,
        text="Moment 1",
        tier="local_only",
    )
    im1 = _seed_event(
        store,
        source="im.demo",
        kind="message",
        source_id="msg-1",
        t_start=ts - 4000,
        text="Hello from Alice",
        tier="shareable",
        context={"session_id": "sess_alice", "session_name": "Alice"},
    )
    _seed_event(
        store,
        source="ai_chat",
        kind="chat_turn",
        source_id="turn-1",
        t_start=ts - 3000,
        text="First AI turn",
        tier="shareable",
        context={"session_id": "ai_sess_1", "provider": "codex", "role": "user"},
    )

    def _forbid_probe(*_args: Any, **_kwargs: Any):
        raise AssertionError("_probe_raw_events_state must NEVER be called on hot paths")

    monkeypatch.setattr(wcv, "_probe_raw_events_state", _forbid_probe)

    db_path = hub_dir / "hub.sqlite3"
    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        # 1. Feeds cold + warm + append + privacy flip + delete (0 calls to _probe_raw_events_state)
        f1 = client.get("/api/channels/chat/feeds").json()
        f2 = client.get("/api/channels/chat/feeds").json()
        assert f1 == f2 and f1["counts"]["moments"] == 1

        _seed_event(
            store,
            source="im.demo",
            kind="favorite_item",
            source_id="fav-1",
            t_start=ts - 2000,
            text="Saved favorite",
            tier="shareable",
        )
        f3 = client.get("/api/channels/chat/feeds").json()
        assert f3["counts"]["favorites"] == 1 and f3["counts"]["total"] == 2

        store.update_raw_privacy(mom1, "shareable")
        f4 = client.get("/api/channels/chat/feeds", params={"surface": "moments"}).json()
        assert f4["items"][0]["privacy_tier"] == "shareable"

        store.delete_raw(mom1)
        f5 = client.get("/api/channels/chat/feeds").json()
        assert f5["counts"]["moments"] == 0 and f5["counts"]["total"] == 1

        # 2. IM sessions & /api/channels/status (0 calls to _probe_raw_events_state)
        st1 = client.get("/api/channels/status").json()
        assert [s["session_id"] for s in st1["im_sessions"]] == ["sess_alice"]

        # Non-IM write (browser) keeps IM session aggregates intact without full IM rebuild
        _seed_event(
            store,
            source="browser",
            kind="page_visit",
            source_id="b-non-im",
            t_start=ts - 1500,
            text="Browser visit",
        )
        st2 = client.get("/api/channels/status").json()
        assert [s["session_id"] for s in st2["im_sessions"]] == ["sess_alice"]

        # Append-only IM write merges incrementally
        _seed_event(
            store,
            source="im.demo",
            kind="message",
            source_id="msg-2",
            t_start=ts - 1000,
            text="Hello from Bob",
            tier="shareable",
            context={"session_id": "sess_bob", "session_name": "Bob"},
        )
        st3 = client.get("/api/channels/status").json()
        assert {s["session_id"] for s in st3["im_sessions"]} == {"sess_alice", "sess_bob"}

        # Soft-deleting IM event reconciles accurately
        store.delete_raw(im1)
        st4 = client.get("/api/channels/status").json()
        assert [s["session_id"] for s in st4["im_sessions"]] == ["sess_bob"]

        # 3. AI chat index cold + warm + append (0 calls to _probe_raw_events_state)
        ai1 = wcv._get_ai_chat_index(db_path)
        ai2 = wcv._get_ai_chat_index(db_path)
        assert "ai_sess_1" in ai1["sessions"] and ai1["sessions"].keys() == ai2["sessions"].keys()
        _seed_event(
            store,
            source="ai_chat",
            kind="chat_turn",
            source_id="turn-2",
            t_start=ts - 500,
            text="Second AI turn",
            tier="shareable",
            context={"session_id": "ai_sess_2", "provider": "codex", "role": "user"},
        )
        ai3 = wcv._get_ai_chat_index(db_path)
        assert {"ai_sess_1", "ai_sess_2"}.issubset(ai3["sessions"].keys())
    store.close()


# ---------------------------------------------------------------------------
# 4. [P1] Health Incremental Delta, Inventory Delta, live_state & Concurrency
# ---------------------------------------------------------------------------


def test_p1_context_health_and_inventory_incremental_delta_and_external_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_inc_delta"
    store = HubStore(hub_dir)
    ext_store = HubStore(hub_dir)  # Simulates external collector / second HubStore handle
    ts = now_ms()

    b1 = _seed_event(store, source="browser", kind="page_visit", source_id="b1", t_start=ts - 5000, tier="shareable")
    lo1 = _seed_event(store, source="clipboard", kind="copy", source_id="c1", t_start=ts - 4000, tier="local_only")
    _seed_event(store, source="dev.github", kind="issue", source_id="g1", t_start=ts - 3000, tier="shareable")

    # 1. Cold health populates incremental cache; append-only write uses delta path (exact parity)
    h1 = store.get_context_health(now_ms=ts)
    assert h1["dimensions"]["ingestion"]["metrics"]["total_events"] == 3
    assert store._health_raw_cache is not None
    full_ts_1 = store._health_raw_cache["full_reconciled_at"]

    # Append via external store -> incremental rowid delta (full_reconciled_at stays unchanged!)
    _seed_event(ext_store, source="browser", kind="page_visit", source_id="b2", t_start=ts - 2000, tier="shareable")
    h2 = store.get_context_health(now_ms=ts)
    assert h2["dimensions"]["ingestion"]["metrics"]["total_events"] == 4
    assert h2["by_source"]["browser"]["raw_total"] == 2
    assert store._health_raw_cache["full_reconciled_at"] == full_ts_1

    # Non-raw_events external write (e.g. collector_checkpoints) does NOT trigger full rebuild!
    with sqlite3.connect(str(hub_dir / "hub.sqlite3")) as wconn:
        wconn.execute(
            "INSERT OR REPLACE INTO collector_checkpoints (collector, source_key, cursor_json, updated_at) VALUES ('browser', 'k1', '{}', ?)",
            (ts,),
        )
        wconn.commit()
    h2b = store.get_context_health(now_ms=ts)
    assert h2b["dimensions"]["ingestion"]["metrics"]["total_events"] == 4
    assert store._health_raw_cache["full_reconciled_at"] == full_ts_1

    # External shareable soft-delete caught via context_changes targeted refresh (exact parity)
    ext_store.delete_raw(b1)
    h3 = store.get_context_health(now_ms=ts)
    assert h3["by_source"]["browser"]["raw_total"] == 1
    assert h3["dimensions"]["ingestion"]["metrics"]["total_events"] == 3

    # External local_only soft-delete via raw SQL (bypassing HubStore!) caught via idx_raw_privacy_time
    with sqlite3.connect(str(hub_dir / "hub.sqlite3")) as wconn:
        wconn.execute("UPDATE raw_events SET deleted = 1 WHERE id = ?", (lo1,))
        wconn.commit()
    h4 = store.get_context_health(now_ms=ts)
    h4_force = store.get_context_health(now_ms=ts, force_refresh=True)
    assert h4["by_source"].get("clipboard", {}).get("raw_total", 0) == 0
    assert h4["dimensions"]["ingestion"]["metrics"]["total_events"] == 2
    assert h4["by_source"] == h4_force["by_source"]

    # 2. Direct _inventory_by_source incremental delta + parity + checkpoint tick skips full scan
    db_path = hub_dir / "hub.sqlite3"
    inv1 = wcv._inventory_by_source(db_path)
    assert inv1["browser"]["total"] == 1
    _seed_event(ext_store, source="browser", kind="page_visit", source_id="b3", t_start=ts - 1000, tier="shareable")
    inv2 = wcv._inventory_by_source(db_path)
    inv2_full = wcv._inventory_by_source(db_path, force_full=True)
    assert inv2 == inv2_full and inv2["browser"]["total"] == 2

    # 3. /api/channels/status does NOT trigger full inventory scan on external collector_checkpoints tick
    full_inv_calls = {"n": 0}
    orig_inv = wcv._inventory_by_source

    def _spy_inv(*args: Any, **kwargs: Any):
        full_inv_calls["n"] += 1
        return orig_inv(*args, **kwargs)

    monkeypatch.setattr(wcv, "_inventory_by_source", _spy_inv)
    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/api/channels/status").status_code == 200
        assert full_inv_calls["n"] == 1
        # Simulate external 60s collector_checkpoints write (bumps PRAGMA data_version, max_rowid unchanged)
        with sqlite3.connect(str(db_path)) as wconn:
            wconn.execute(
                "INSERT OR REPLACE INTO collector_checkpoints (collector, source_key, cursor_json, updated_at) VALUES ('window', 'tick', '{}', ?)",
                (ts + 100,),
            )
            wconn.commit()
        assert client.get("/api/channels/status").status_code == 200
        assert full_inv_calls["n"] == 1, "External checkpoint tick must NOT trigger full 865k inventory scan"

        # Concurrent single-flight /api/v2/context/health + /api/channels/chat/feeds stability
        assert client.get("/api/v2/context/health").status_code == 200

        def _worker(idx: int) -> int:
            if idx % 2 == 0:
                return client.get("/api/v2/context/health").status_code
            return client.get("/api/channels/chat/feeds").status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(_worker, range(18)))
        assert all(code == 200 for code in statuses)

        # 4. External local_only -> shareable promotion & deleted=1 -> deleted=0 un-delete
        #    MUST invalidate incremental caches immediately across get_context_health,
        #    _inventory_by_source, and /api/channels/status (_get_inventory_by_source_cached)!
        lo_promo_id = _seed_event(
            ext_store,
            source="clipboard",
            kind="copy",
            source_id="c-promo-ext",
            t_start=ts + 200,
            tier="local_only",
        )
        sh_undel_id = _seed_event(
            ext_store,
            source="browser",
            kind="page_visit",
            source_id="b-undel-ext",
            t_start=ts + 300,
            tier="shareable",
        )
        ext_store.delete_raw(sh_undel_id)

        # Warm all three incremental caches before external raw-SQL mutations
        h_pre = store.get_context_health(now_ms=ts + 400)
        inv_pre = wcv._inventory_by_source(db_path)
        st_pre = client.get("/api/channels/status").json()
        clip_pre = next(c for c in st_pre["channels"] if c["source"] == "clipboard")["counts"]
        br_pre = next(c for c in st_pre["channels"] if c["source"] == "browser")["counts"]
        assert h_pre["by_source"]["clipboard"]["shareable_total"] == 0
        assert h_pre["by_source"]["clipboard"]["local_only_total"] == 1
        assert inv_pre["clipboard"]["shareable"] == 0 and inv_pre["clipboard"]["local_only"] == 1
        assert clip_pre["shareable"] == 0 and clip_pre["local_only"] == 1
        br_total_before = br_pre["total"]

        # 4a. External raw-SQL local_only -> shareable promotion (emits context_changes with old_source=NULL!)
        with sqlite3.connect(str(db_path)) as wconn:
            wconn.execute("UPDATE raw_events SET privacy_tier = 'shareable' WHERE id = ?", (lo_promo_id,))
            wconn.commit()

        h_promo = store.get_context_health(now_ms=ts + 500)
        h_promo_full = store.get_context_health(now_ms=ts + 500, force_refresh=True)
        assert h_promo["by_source"]["clipboard"]["shareable_total"] == 1
        assert h_promo["by_source"]["clipboard"]["local_only_total"] == 0
        assert h_promo["by_source"] == h_promo_full["by_source"]

        inv_promo = wcv._inventory_by_source(db_path)
        inv_promo_full = wcv._inventory_by_source(db_path, force_full=True)
        assert inv_promo["clipboard"]["shareable"] == 1 and inv_promo["clipboard"]["local_only"] == 0
        assert inv_promo == inv_promo_full

        st_promo = client.get("/api/channels/status").json()
        clip_promo = next(c for c in st_promo["channels"] if c["source"] == "clipboard")["counts"]
        assert clip_promo["shareable"] == 1 and clip_promo["local_only"] == 0

        # 4b. External raw-SQL deleted=1 -> deleted=0 un-delete on shareable row (emits old_source=NULL!)
        with sqlite3.connect(str(db_path)) as wconn:
            wconn.execute("UPDATE raw_events SET deleted = 0 WHERE id = ?", (sh_undel_id,))
            wconn.commit()

        h_undel = store.get_context_health(now_ms=ts + 600)
        h_undel_full = store.get_context_health(now_ms=ts + 600, force_refresh=True)
        assert h_undel["by_source"]["browser"]["raw_total"] == br_total_before + 1
        assert h_undel["by_source"]["browser"]["shareable_total"] == br_pre["shareable"] + 1
        assert h_undel["by_source"] == h_undel_full["by_source"]

        inv_undel = wcv._inventory_by_source(db_path)
        inv_undel_full = wcv._inventory_by_source(db_path, force_full=True)
        assert inv_undel["browser"]["total"] == br_total_before + 1
        assert inv_undel == inv_undel_full

        st_undel = client.get("/api/channels/status").json()
        br_undel = next(c for c in st_undel["channels"] if c["source"] == "browser")["counts"]
        assert br_undel["total"] == br_total_before + 1
        assert br_undel["shareable"] == br_pre["shareable"] + 1

        # 4c. Verify covering-index EQP on context_changes LEFT JOIN raw_events
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as ro:
            eqp = [
                str(r[3])
                for r in ro.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT cc.old_source, cc.raw_id
                       FROM context_changes cc
                       LEFT JOIN raw_events r ON r.id = cc.raw_id
                       WHERE cc.seq > ?
                         AND (cc.old_source IS NOT NULL OR r.rowid IS NULL OR r.rowid <= ?)
                       LIMIT ?""",
                    (0, 10, 65),
                ).fetchall()
            ]
            assert any("COVERING INDEX" in d and "raw_events" in d for d in eqp), eqp

    ext_store.close()
    store.close()


def test_p1_live_state_active_counts_matches_sql_scope_across_edge_cases(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_live_parity"
    store = HubStore(hub_dir)
    now = now_ms()
    day = 86_400_000

    # Seed diverse live_state rows covering every SQL branch and edge case
    _seed_event(
        store, source="dev.github", kind="issue", source_id="gh-open", t_start=now - day,
        context={"state": "open"},
    )
    _seed_event(
        store, source="dev.github", kind="pull_request", source_id="gh-merged", t_start=now - day,
        context={"state": "merged"},
    )
    _seed_event(
        store, source="dev.github", kind="star", source_id="gh-star", t_start=now - day,
        context={"state": "open"}, valid_until=now + day,
    )
    _seed_event(
        store, source="dev.github", kind="deployment", source_id="gh-dep-blocked", t_start=now - day,
        context={"state": "completed", "conclusion": "failure", "work_lifecycle": "blocked"},
        valid_until=now + day,
    )
    _seed_event(
        store, source="dev.github", kind="release", source_id="gh-rel-done", t_start=now - day,
        context={"state": "published", "work_lifecycle": "released"},
        valid_until=now + day,
    )
    _seed_event(
        store, source="calendar.local", kind="calendar_event", source_id="cal-up",
        t_start=now + 3600_000, t_end=now + 7200_000, context={"state": "confirmed"},
    )
    _seed_event(
        store, source="calendar.local", kind="calendar_event", source_id="cal-declined",
        t_start=now + 3600_000, t_end=now + 7200_000, context={"state": "confirmed", "self_rsvp_status": "declined"},
    )
    _seed_event(
        store, source="calendar.local", kind="calendar_event", source_id="cal-far",
        t_start=now + 20 * day, t_end=now + 21 * day, valid_until=now + 22 * day,
        context={"state": "confirmed"},
    )
    _seed_event(
        store, source="tasks.demo", kind="task", source_id="task-active",
        t_start=now, valid_until=now + 5 * day, context={"status": "in_progress"},
    )
    _seed_event(
        store, source="tasks.demo", kind="task", source_id="task-done",
        t_start=now, valid_until=now + 5 * day, context={"status": "  Done "},
    )
    _seed_event(
        store, source="tasks.demo", kind="task", source_id="task-private",
        t_start=now, valid_until=now + 5 * day, tier="local_only", context={"status": "open"},
    )
    # Legacy row with NULL valid_until column and string valid_until inside JSON + NULL event_json row
    legacy_str = _seed_event(
        store, source="dev.github", kind="issue", source_id="gh-leg-str", t_start=now - day,
        context={"state": "open", "valid_until": f"  {now + 50_000}ms"},
    )
    legacy_null_json = _seed_event(
        store, source="dev.github", kind="issue", source_id="gh-null-json", t_start=now - day,
        context={"state": "open"},
    )
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until = NULL WHERE id = ?", (legacy_str,))
        conn.execute("UPDATE raw_events SET event_json = NULL WHERE id = ?", (legacy_null_json,))

    with store._tx(False) as conn:
        for test_now in (now - day, now, now + 60_000, now + 6 * day):
            sql, args = live_state._scope(conn, test_now)
            sql_counts = dict(
                conn.execute(sql + " SELECT source, COUNT(*) FROM active GROUP BY source", args)
            )
            py_counts = live_state.active_counts(conn, test_now)
            assert py_counts == sql_counts, f"Mismatch at now={test_now}: py={py_counts} vs sql={sql_counts}"
    store.close()


# ---------------------------------------------------------------------------
# 5. [P1 #693 P1-5] Unbounded Multipart Attachment Upload DoS Guard (413)
# ---------------------------------------------------------------------------


def test_p1_5_vault_multipart_attachment_enforces_content_length_and_stream_cap_before_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RAW_MEMORY_DISABLE_WARMUP", "1")
    hub_dir = tmp_path / "hub_vault_mp_cap"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir, enable_plugin_scheduler=False)

    with TestClient(app) as client:
        pw = "W3xVaultCapTest!2026"
        assert client.post("/api/vault/init", json={"passphrase": pw}).status_code == 200
        rec_id = client.post(
            "/api/vault/record",
            json={"subject_id": "self", "kind": "identity_doc", "label": "Cap Test", "payload": {}},
        ).json()["record"]["id"]

        # Track Starlette Request._get_form invocations to prove oversized payloads NEVER reach form parser
        form_calls = {"n": 0}
        orig_get_form = StarletteRequest._get_form

        async def _spy_get_form(self: StarletteRequest, *args: Any, **kwargs: Any):
            form_calls["n"] += 1
            return await orig_get_form(self, *args, **kwargs)

        monkeypatch.setattr(StarletteRequest, "_get_form", _spy_get_form)

        # 1. Declared oversized Content-Length (> 29 MiB) on multipart -> immediate 413, 0 form() calls
        r_decl = client.post(
            f"/api/vault/record/{rec_id}/attach",
            content=b"--b\r\n--b--\r\n",
            headers={
                "Content-Type": "multipart/form-data; boundary=b",
                "Content-Length": str(30 * 1024 * 1024),
            },
        )
        assert r_decl.status_code == 413
        assert form_calls["n"] == 0, "Starlette form parser must NOT run on oversized Content-Length"

        # 2. Invalid / negative Content-Length -> 400, 0 form() calls
        r_bad_cl = client.post(
            f"/api/vault/record/{rec_id}/attach",
            content=b"--b\r\n--b--\r\n",
            headers={
                "Content-Type": "multipart/form-data; boundary=b",
                "Content-Length": "-42",
            },
        )
        assert r_bad_cl.status_code == 400
        assert form_calls["n"] == 0

        # 3. Streamed chunked multipart upload exceeding cap (NO Content-Length header!) -> 413, 0 form() calls
        monkeypatch.setattr(wcv, "_MAX_VAULT_ATTACH_BODY_BYTES", 16 * 1024)

        def _chunked_oversized_multipart():
            yield b"--boundary3x\r\n"
            yield b'Content-Disposition: form-data; name="file"; filename="big.png"\r\n'
            yield b"Content-Type: image/png\r\n\r\n"
            yield b"\x89PNG\r\n\x1a\n"
            for _ in range(10):
                yield b"A" * 4096
            yield b"\r\n--boundary3x--\r\n"

        r_stream = client.post(
            f"/api/vault/record/{rec_id}/attach",
            content=_chunked_oversized_multipart(),
            headers={"Content-Type": "multipart/form-data; boundary=boundary3x"},
        )
        assert r_stream.status_code == 413
        assert form_calls["n"] == 0, "Starlette form parser must NOT spool oversized chunked multipart stream"

        # 4. Spoofed small Content-Length with oversized actual body -> 413, 0 form() calls
        big_body = (
            b'--boundary3x\r\nContent-Disposition: form-data; name="file"; filename="spoof.png"\r\n'
            b"Content-Type: image/png\r\n\r\n" + (b"B" * (20 * 1024)) + b"\r\n--boundary3x--\r\n"
        )
        r_spoof = client.post(
            f"/api/vault/record/{rec_id}/attach",
            content=big_body,
            headers={
                "Content-Type": "multipart/form-data; boundary=boundary3x",
                "Content-Length": "128",
            },
        )
        assert r_spoof.status_code == 413
        assert form_calls["n"] == 0

        # 5. Valid small PNG multipart upload under cap succeeds with 200 and parses cleanly!
        r_ok = client.post(
            f"/api/vault/record/{rec_id}/attach",
            files={"file": ("valid.png", _minimal_png(), "image/png")},
            data={"slot": "custom", "label": "Valid PNG"},
        )
        assert r_ok.status_code == 200
        assert form_calls["n"] == 1
        assert r_ok.json()["attachment"]["filename"] == "valid.png"
