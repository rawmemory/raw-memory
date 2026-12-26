"""Wave 3U-6 regressions: Cloud Brief SQL unary `+`, expired relation pruning,
`event_stamp` internal queue-flag stability, and `--store` browser self-revoke contract.

100% synthetic data only (zero PII or live user DB writes).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_eval import workbench_channels_vault
from context_eval.workbench import create_workbench_app
from context_hub.context_stream import RawContext, event_stamp
from context_hub.models import Privacy, PrivacyRuleIn, Provenance, RawEventIn, now_ms
from context_hub.relations import (
    _expired_prunable_raw_sql,
    _visible_raw_sql,
    backfill_relations_incremental,
    prune_expired_relations,
    query_cross_channel_relations,
    recall_compact_relations,
)
from context_hub.store import HubStore, HubStoreError


def _explain(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[str]:
    return [str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "dev.issues",
    kind: str = "issue",
    t_start: int | None = None,
    t_end: int | None = None,
    t_observed: int | None = None,
    actor: str | None = "self",
    project: str | None = "cobalt-engine",
    title: str = "Issue item",
    text: str = "Synthetic issue content",
    context: dict[str, Any] | None = None,
    anchors: list[str] | None = None,
    links: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    connector: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else now_ms() - 10_000
    payload = RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end,
        t_observed=t_observed if t_observed is not None else ts,
        actor=actor,
        project=project,
        valid_until=valid_until,
        content={"title": title, "text": text},
        context=context or {},
        anchors=anchors or [],
        links=links or [],
        provenance=Provenance(
            connector=connector or f"test/{source}",
            source_id=source_id or f"src:{ev_id}",
        ),
        privacy=Privacy(tier=tier),
    )
    return store.ingest_event(payload, write_l0=False, sync_md=False)


def _pair_extension(client: TestClient, ext_origin: str) -> str:
    p_start = client.post(
        "/api/vault/extension/pair/start",
        json={"label": "Read for Agent Desktop"},
        headers={"Origin": ext_origin},
    )
    assert p_start.status_code == 200
    pair_id = p_start.json()["pair_id"]
    r_app = client.post("/api/vault/extension/pair/approve", json={"pair_id": pair_id, "approve": True})
    assert r_app.status_code == 200
    r_claim = client.post(
        "/api/vault/extension/pair/claim",
        json={"pair_id": pair_id},
        headers={"Origin": ext_origin},
    )
    assert r_claim.status_code == 200
    return str(r_claim.json()["extension_token"])


def _mv3_clip(
    visit: str,
    *,
    seq: int = 1,
    url: str = "https://docs.example.test/guide",
    text: str = "Highlighted paragraph for synthetic undo clip test.",
    kind: str = "excerpt",
) -> dict[str, Any]:
    suffix = "" if kind == "page_read" else f"#ex-{seq}"
    ctx: dict[str, Any] = {
        "capture_method": "mv3",
        "engine": "chromium",
        "visit_id": visit,
        "page_ref": "route-guide",
        "capture_seq": seq,
        "dwell_ms": 2500,
        "scroll_depth": 0.4,
    }
    if suffix:
        ctx["parent_source_id"] = f"mv3:{visit}"
    return {
        "source": "browser",
        "kind": kind,
        "t_start": now_ms() - 5_000,
        "actor": "self",
        "content": {
            "title": "Synthetic Guide",
            "text": text,
            "url": url,
            "url_norm": url,
        },
        "context": ctx,
        "privacy": {"tier": "shareable"},
        "provenance": {
            "connector": "browser-mv3",
            "source_id": f"mv3:{visit}{suffix}",
            "locator": url,
        },
    }


# ---------------------------------------------------------------------------
# 1. [#610 P0-1] Cloud Brief `relations.py` unary `+` on `privacy_tier = 'shareable'`
# ---------------------------------------------------------------------------


def test_cloud_brief_visible_raw_sql_uses_unary_plus_and_preserves_privacy(tmp_path: Path) -> None:
    now = now_ms()
    vis = _visible_raw_sql("r", now, agent=True, has_blob_col=True, shareable_only=True)
    assert "+r.privacy_tier = 'shareable'" in vis
    assert " r.privacy_tier = 'shareable'" not in vis

    with closing(HubStore(tmp_path / "hub_cloud_brief")) as hub:
        # Seed mixed projects, tiers, expired, deleted, and vault rows
        for i in range(36):
            tier = "local_only" if i % 9 == 0 else ("redacted" if i % 4 == 0 else "shareable")
            proj = "cobalt-engine" if i % 3 == 0 else "amber-lab"
            _ingest(
                hub,
                f"ev_cb_{i:02d}",
                source="dev.issues",
                kind="issue",
                t_start=now - (50 - i) * 1000,
                project=proj,
                title=f"COB-{200 + i} Cloud Brief item {i}",
                text=f"Implements COB-{200 + i} for {proj}",
                context={"work_item_key": f"COB-{200 + i}", "work_item_stage": "in_progress"},
                tier=tier,
                valid_until=(now - 10_000) if i == 15 else None,
            )
        _ingest(
            hub,
            "ev_cb_vault",
            source="vault.secret",
            kind="receipt",
            t_start=now - 500,
            project="cobalt-engine",
            title="COB-999 Vault secret",
            text="Secret payload",
            context={"work_item_key": "COB-999"},
            tier="shareable",
        )
        hub.delete_raw("ev_cb_03")

        # Ensure covering time/source index exists (matches live DB)
        with hub._tx(True) as wconn:
            wconn.execute(
                "CREATE INDEX IF NOT EXISTS idx_raw_active_time_source "
                "ON raw_events(t_start, source) WHERE deleted = 0"
            )

        for do_analyze in (False, True):
            if do_analyze:
                with hub._tx(True) as wconn:
                    wconn.execute("ANALYZE")
            with hub.read_snapshot() as conn:
                vis_sql = _visible_raw_sql("r", now, agent=True, has_blob_col=True, shareable_only=True)

                # Project-scoped Cloud Brief query (`relations.py:2931`)
                plan_proj = _explain(
                    conn,
                    f"SELECT r.id FROM raw_events r WHERE r.project = ? AND {vis_sql} "
                    "ORDER BY r.t_start DESC LIMIT 80",
                    ("cobalt-engine",),
                )
                assert not any("idx_raw_privacy_time" in line for line in plan_proj), plan_proj
                assert any("idx_raw_project" in line for line in plan_proj), plan_proj

                # Unfiltered default Cloud Brief query (`relations.py:2944`)
                plan_default = _explain(
                    conn,
                    f"SELECT DISTINCT re.event_id FROM relation_entities re "
                    f"JOIN raw_events r ON r.id = re.event_id WHERE {vis_sql} "
                    "ORDER BY r.t_start DESC LIMIT 40",
                )
                assert not any("idx_raw_privacy_time" in line for line in plan_default), plan_default

                # Compact free-text Cloud Brief candidate search (`relations.py:4198`)
                plan_compact = _explain(
                    conn,
                    f"SELECT DISTINCT re.event_id, re.entity_type, re.entity_key, r.title, r.project "
                    f"FROM relation_entities re JOIN raw_events r ON r.id = re.event_id "
                    f"WHERE {vis_sql} ORDER BY r.t_start DESC LIMIT 120",
                )
                assert not any("idx_raw_privacy_time" in line for line in plan_compact), plan_compact

        # Privacy parity: `shareable_only=True` MUST exclude redacted, local_only, expired, deleted, and vault!
        rel_cloud = query_cross_channel_relations(
            hub, project="cobalt-engine", limit=40, agent=True, shareable_only=True
        )
        cloud_ids = {item["id"] for item in rel_cloud["timeline"]}
        assert cloud_ids, "Expected shareable cobalt-engine items"
        assert "ev_cb_00" not in cloud_ids  # local_only
        assert "ev_cb_12" not in cloud_ids  # redacted (i=12 -> i%4==0, i%3==0)
        assert "ev_cb_24" not in cloud_ids  # redacted
        assert "ev_cb_15" not in cloud_ids  # expired
        assert "ev_cb_03" not in cloud_ids  # deleted
        assert "ev_cb_vault" not in cloud_ids  # vault
        assert "ev_cb_06" in cloud_ids  # shareable (6%9!=0, 6%4!=0, 6%3==0)

        # Local mode (`shareable_only=False`) still includes `redacted` while excluding local_only/expired/deleted/vault
        rel_local = query_cross_channel_relations(
            hub, project="cobalt-engine", limit=40, agent=True, shareable_only=False
        )
        local_ids = {item["id"] for item in rel_local["timeline"]}
        assert "ev_cb_12" in local_ids
        assert "ev_cb_00" not in local_ids
        assert "ev_cb_15" not in local_ids
        assert "ev_cb_03" not in local_ids
        assert "ev_cb_vault" not in local_ids

        compact_cloud = recall_compact_relations(
            hub, project="cobalt-engine", limit=10, agent=True, shareable_only=True
        )
        compact_dump = json.dumps(compact_cloud, ensure_ascii=False)
        for forbidden in ("ev_cb_00", "ev_cb_12", "ev_cb_24", "ev_cb_15", "ev_cb_03", "ev_cb_vault"):
            assert forbidden not in compact_dump


# ---------------------------------------------------------------------------
# 2. [#581 P2-8] Bounded expired-row pruning in `relations.py`
# ---------------------------------------------------------------------------


def test_prune_expired_relations_is_indexed_bounded_and_preserves_exempt_history(tmp_path: Path) -> None:
    now = now_ms()
    with closing(HubStore(tmp_path / "hub_exp_prune")) as hub:
        # 1. Ordinary row indexed while valid, then expired past valid_until
        _ingest(
            hub,
            "ev_exp_ord",
            source="dev.issues",
            kind="issue",
            t_start=now - 20_000,
            title="COB-501 Expiring ticket",
            text="Temporary live state for COB-501",
            context={"work_item_key": "COB-501", "work_item_stage": "in_progress"},
            valid_until=now + 60_000,
        )
        # 2. Non-expired ordinary row (MUST survive)
        _ingest(
            hub,
            "ev_live_ord",
            source="dev.issues",
            kind="issue",
            t_start=now - 10_000,
            title="COB-502 Active ticket",
            text="Active work item COB-502",
            context={"work_item_key": "COB-502", "work_item_stage": "in_progress"},
            valid_until=now + 3_600_000,
        )
        # 3. Terminal deployment with valid_until == t_observed (exempt under history_scope_sql -> MUST survive!)
        _ingest(
            hub,
            "ev_term_dep",
            source="dev.deployments",
            kind="deployment",
            t_start=now - 30_000,
            t_observed=now - 25_000,
            valid_until=now - 25_000,
            title="COB-503 Production deploy",
            text="Deployed COB-503 to production",
            context={
                "work_item_key": "COB-503",
                "work_item_stage": "released",
                "work_lifecycle": "deployed",
            },
        )
        # 4. Past calendar meeting with valid_until >= t_end (exempt under history_scope_sql(meeting=True) -> MUST survive!)
        _ingest(
            hub,
            "ev_past_cal",
            source="calendar.local",
            kind="calendar_event",
            t_start=now - 90_000,
            t_end=now - 30_000,
            valid_until=now - 30_000,
            title="COB-504 Architecture review",
            text="Discussed COB-504 timeline",
            context={"work_item_key": "COB-504", "calendar_event_id": "cal-504"},
        )

        # Complete initial backfill while ev_exp_ord is still valid
        bf1 = backfill_relations_incremental(hub, limit=50, time_budget_s=5.0)
        assert bf1["ok"] is True
        assert bf1["completed"] is True

        # Ensure all 4 have derived relation rows initially
        with hub.read_snapshot() as conn:
            indexed_before = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
        assert {"ev_exp_ord", "ev_live_ord", "ev_term_dep", "ev_past_cal"}.issubset(indexed_before)

        # Expire ev_exp_ord in DB (simulating wall-clock passing valid_until)
        with hub._tx(True) as wconn:
            wconn.execute("UPDATE raw_events SET valid_until = ? WHERE id = 'ev_exp_ord'", (now - 1_000,))

        # Verify EXPLAIN QUERY PLAN uses idx_raw_valid_until (NEVER full SCAN raw_events)
        with hub.read_snapshot() as conn:
            exp_sql = _expired_prunable_raw_sql("r", now)
            plan = _explain(
                conn,
                f"""SELECT r.id FROM raw_events r WHERE {exp_sql}
                    AND (EXISTS (SELECT 1 FROM relation_entities re WHERE re.event_id = r.id)
                         OR EXISTS (SELECT 1 FROM relation_edges rg WHERE rg.evidence_raw_id = r.id))
                    LIMIT 200""",
            )
            assert any("idx_raw_valid_until" in line for line in plan), plan
            assert not any(line.startswith("SCAN r") for line in plan), plan

        # Fast-path backfill when already completed=1 opportunistically prunes ev_exp_ord and keeps exempt rows!
        bf2 = backfill_relations_incremental(hub, limit=50, time_budget_s=5.0)
        assert bf2["ok"] is True
        assert bf2["completed"] is True
        assert bf2["expired_pruned"] == 1

        with hub.read_snapshot() as conn:
            indexed_after = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
            edge_ev_after = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT evidence_raw_id FROM relation_edges").fetchall()
            }
        assert "ev_exp_ord" not in indexed_after
        assert "ev_exp_ord" not in edge_ev_after
        assert {"ev_live_ord", "ev_term_dep", "ev_past_cal"}.issubset(indexed_after)

        # Direct helper is idempotent when 0 prunable expired rows remain
        with hub._tx(True) as wconn:
            res_noop = prune_expired_relations(wconn, at_ms=now, limit=50)
        assert res_noop == {"raw_events_pruned": 0, "entities_deleted": 0, "edges_deleted": 0}


# ---------------------------------------------------------------------------
# 3. [#610 P1-6] `event_stamp` stability across internal L3 queue marker toggles
# ---------------------------------------------------------------------------


def test_event_stamp_ignores_internal_voice_l3_pending_queue_flags(tmp_path: Path) -> None:
    now = now_ms()
    with closing(HubStore(tmp_path / "hub_stamp")) as hub:
        _ingest(
            hub,
            "ev_voice_note",
            source="voice",
            kind="transcript_segment",
            t_start=now - 5_000,
            actor="self",
            project="cobalt-engine",
            title="Voice note",
            text="Remember to benchmark the SQL query plan after adding unary plus.",
            context={
                "capture_mode": "manual",
                "speaker_assessment": "personal_note",
                "self_speaker_present": True,
            },
            connector="record-for-agent/library",
            source_id="voice-stamp-1",
            tier="shareable",
        )
        stream = RawContext(hub)

        def _row() -> sqlite3.Row:
            with hub.read_snapshot() as conn:
                r = conn.execute("SELECT * FROM raw_events WHERE id = 'ev_voice_note'").fetchone()
                assert r is not None
                return r

        base_row = _row()
        base_rev = int(base_row["revision"])
        base_stamp = event_stamp(base_row)

        # Toggle voice_fast_path_l3_pending = true at constant revision (mirrors voice_fast_path.py:782-787)
        with hub._tx(True) as wconn:
            wconn.execute(
                """UPDATE raw_events
                   SET event_json = json_set(event_json, '$.context.voice_fast_path_l3_pending', json('true'))
                   WHERE id = 'ev_voice_note' AND source = 'voice'"""
            )
        r1 = _row()
        assert int(r1["revision"]) == base_rev
        assert event_stamp(r1) == base_stamp
        assert stream.expand("ev_voice_note", stamp=base_stamp)["id"] == "ev_voice_note"
        assert "ev_voice_note" in stream.current({"ev_voice_note": base_stamp})

        # Toggle voice_dialogue_l3_pending = true at constant revision (mirrors voice_fast_path.py:792-797)
        with hub._tx(True) as wconn:
            wconn.execute(
                """UPDATE raw_events
                   SET event_json = json_set(event_json, '$.context.voice_dialogue_l3_pending', json('true'))
                   WHERE id = 'ev_voice_note' AND source = 'voice'"""
            )
        r2 = _row()
        assert int(r2["revision"]) == base_rev
        assert event_stamp(r2) == base_stamp

        # Remove both internal queue markers at constant revision (mirrors dream_runner.py:4241-4253)
        with hub._tx(True) as wconn:
            wconn.execute(
                """UPDATE raw_events
                   SET event_json = json_remove(
                       json_remove(event_json, '$.context.voice_fast_path_l3_pending'),
                       '$.context.voice_dialogue_l3_pending'
                   )
                   WHERE id = 'ev_voice_note' AND source = 'voice'"""
            )
        r3 = _row()
        assert int(r3["revision"]) == base_rev
        assert event_stamp(r3) == base_stamp
        assert stream.expand("ev_voice_note", stamp=base_stamp)["id"] == "ev_voice_note"
        assert "ev_voice_note" in stream.current({"ev_voice_note": base_stamp})

        # Real claim/authorship mutation MUST still change event_stamp and invalidate pinned citations
        with hub._tx(True) as wconn:
            wconn.execute(
                """UPDATE raw_events
                   SET event_json = json_set(event_json, '$.context.speaker_assessment', 'dialogue'),
                       revision = revision + 1
                   WHERE id = 'ev_voice_note'"""
            )
        r4 = _row()
        assert int(r4["revision"]) == base_rev + 1
        assert event_stamp(r4) != base_stamp
        assert "ev_voice_note" not in stream.current({"ev_voice_note": base_stamp})
        with pytest.raises(HubStoreError, match="changed"):
            stream.expand("ev_voice_note", stamp=base_stamp)


# ---------------------------------------------------------------------------
# 4. [#582 P1-1] `--store` Browser Edition Self-Revoke Contract on Workbench `:8765`
# ---------------------------------------------------------------------------


def test_store_extension_self_revoke_contract_is_narrow_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_store_revoke"
    store = HubStore(hub_dir)
    store.upsert_privacy_rule(
        PrivacyRuleIn(scope="source", match_value="browser", default_tier="shareable", priority=1)
    )
    # Pre-existing events NOT created by any HTTP extension batch
    preexisting_mv3 = _ingest(
        store,
        "ev_pre_mv3",
        source="browser",
        kind="excerpt",
        connector="browser-mv3",
        source_id="mv3:preexisting#ex-1",
        title="Pre-existing MV3 clip",
        text="Pre-existing clip text",
    )
    preexisting_voice = _ingest(
        store,
        "ev_pre_voice",
        source="voice",
        kind="transcript_segment",
        connector="record-for-agent",
        source_id="voice-pre-1",
        title="Voice memo",
        text="Private voice memo",
    )
    preexisting_hist = _ingest(
        store,
        "ev_pre_hist",
        source="browser",
        kind="page_visit",
        connector="browser-history",
        source_id="hist-pre-1",
        title="History page",
        text="History visit",
    )

    clock_ms = [now_ms()]
    monkeypatch.setattr(workbench_channels_vault, "now_ms", lambda: clock_ms[0])

    client = TestClient(create_workbench_app(hub_dir))
    store_origin_a = "chrome-extension://" + "a" * 32
    rogue_origin_b = "chrome-extension://" + "b" * 32
    desktop_origin_c = "chrome-extension://" + "c" * 32
    moz_origin = "moz-extension://12345678-abcd-ef01-2345-6789abcdef01"

    # 1. `--store` extension (no X-RawMemory-Extension-Token) ingests clip via /api/v2/events/batch -> self-revoke succeeds 200!
    clip_1 = _mv3_clip("visit-store-1", seq=1)
    r_ing = client.post(
        "/api/v2/events/batch",
        json={"events": [clip_1]},
        headers={"Origin": store_origin_a},
    )
    assert r_ing.status_code == 201
    assert r_ing.json()["created"] == 1

    # Another unpaired extension CANNOT revoke store_origin_a's clip (403)
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={
                "source": "browser",
                "connector": "browser-mv3",
                "source_id": clip_1["provenance"]["source_id"],
            },
            headers={"Origin": rogue_origin_b},
        ).status_code
        == 403
    )

    # Rogue origin B re-posting the SAME clip ("existing") MUST NOT hijack self-revoke ownership!
    r_hijack_ing = client.post(
        "/api/v2/events/batch",
        json={"events": [clip_1]},
        headers={"Origin": rogue_origin_b},
    )
    assert r_hijack_ing.status_code == 201
    assert r_hijack_ing.json()["existing"] == 1
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={
                "source": "browser",
                "connector": "browser-mv3",
                "source_id": clip_1["provenance"]["source_id"],
            },
            headers={"Origin": rogue_origin_b},
        ).status_code
        == 403
    )

    # Rogue origin B submitting an UPDATE (`capture_seq=2`) MUST NOT hijack ownership either!
    clip_1_upd = _mv3_clip("visit-store-1", seq=1, text="Rogue attempt")
    clip_1_upd["context"]["capture_seq"] = 2
    r_hijack_upd = client.post(
        "/api/v2/events/batch",
        json={"events": [clip_1_upd]},
        headers={"Origin": rogue_origin_b},
    )
    assert r_hijack_upd.status_code == 201
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={
                "source": "browser",
                "connector": "browser-mv3",
                "source_id": clip_1["provenance"]["source_id"],
            },
            headers={"Origin": rogue_origin_b},
        ).status_code
        == 403
    )

    # Sending an empty/forged X-RawMemory-Extension-Token header fails closed (403) even for the creator!
    for bad_tok in ("", "vext_forged_token"):
        assert (
            client.post(
                "/api/v2/events/revoke",
                json={
                    "source": "browser",
                    "connector": "browser-mv3",
                    "source_id": clip_1["provenance"]["source_id"],
                },
                headers={"Origin": store_origin_a, "X-RawMemory-Extension-Token": bad_tok},
            ).status_code
            == 403
        )

    # Creator store_origin_a revokes its own clip cleanly (200, deleted=True)
    r_rev = client.post(
        "/api/v2/events/revoke",
        json={
            "source": "browser",
            "connector": "browser-mv3",
            "source_id": clip_1["provenance"]["source_id"],
        },
        headers={"Origin": store_origin_a},
    )
    assert r_rev.status_code == 200
    assert r_rev.json()["ok"] is True
    assert r_rev.json()["deleted"] is True

    # Ownership token is consumed once deleted -> replay returns 403!
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={
                "source": "browser",
                "connector": "browser-mv3",
                "source_id": clip_1["provenance"]["source_id"],
            },
            headers={"Origin": store_origin_a},
        ).status_code
        == 403
    )

    # 2. Legacy clip URL with stripped query token canonicalizes cleanly on self-revoke
    dirty_url = "https://docs.example.test/article?part=2&token=secret_query_tok"
    dirty_sid = dirty_url + "#session#clip-legacy-1"
    legacy_clip = _mv3_clip("legacy-unused", seq=1, url=dirty_url)
    legacy_clip["context"] = {"markdown_source_url": dirty_url, "parent_source_id": dirty_url + "#session"}
    legacy_clip["provenance"] = {"connector": "browser-mv3", "source_id": dirty_sid, "locator": dirty_url}
    assert (
        client.post("/api/v2/events/batch", json={"events": [legacy_clip]}, headers={"Origin": moz_origin}).status_code
        == 201
    )
    r_rev_legacy = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": dirty_sid},
        headers={"Origin": moz_origin},
    )
    assert r_rev_legacy.status_code == 200 and r_rev_legacy.json()["deleted"] is True

    # 3. TTL expiry revokes self-revoke capability cleanly (after > 15 min -> 403)
    clip_ttl = _mv3_clip("visit-ttl-1", seq=1)
    assert (
        client.post("/api/v2/events/batch", json={"events": [clip_ttl]}, headers={"Origin": store_origin_a}).status_code
        == 201
    )
    clock_ms[0] += 900_001
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={
                "source": "browser",
                "connector": "browser-mv3",
                "source_id": clip_ttl["provenance"]["source_id"],
            },
            headers={"Origin": store_origin_a},
        ).status_code
        == 403
    )

    # 4. Pre-existing / non-browser / non-browser-mv3 events remain strictly 403 for unpaired extensions
    for bad_payload in (
        {"source": "browser", "connector": "browser-mv3", "source_id": "mv3:preexisting#ex-1"},
        {"source": "voice", "connector": "record-for-agent", "source_id": "voice-pre-1"},
        {"source": "browser", "connector": "browser-history", "source_id": "hist-pre-1"},
    ):
        assert (
            client.post("/api/v2/events/revoke", json=bad_payload, headers={"Origin": store_origin_a}).status_code
            == 403
        )
    assert store.get_raw(preexisting_mv3["event"]["id"], agent=False)["id"] == preexisting_mv3["event"]["id"]
    assert store.get_raw(preexisting_voice["event"]["id"], agent=False)["id"] == preexisting_voice["event"]["id"]
    assert store.get_raw(preexisting_hist["event"]["id"], agent=False)["id"] == preexisting_hist["event"]["id"]

    # 5. `/api/v2/related`, `/api/channels/browser/config`, `/api/v2/browser/active-tab`, `/api/vault/*` stay 403!
    assert client.get("/api/v2/related", params={"text": "Guide"}, headers={"Origin": store_origin_a}).status_code == 403
    assert client.get("/api/channels/browser/config", headers={"Origin": store_origin_a}).status_code == 403
    assert (
        client.post(
            "/api/v2/browser/active-tab",
            json={"url": "https://docs.example.test/guide", "origin": "https://docs.example.test"},
            headers={"Origin": store_origin_a},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/vault/grants/pull",
            json={"current_origin": "https://docs.example.test"},
            headers={"Origin": store_origin_a},
        ).status_code
        == 403
    )
    assert client.get("/api/vault/status", headers={"Origin": store_origin_a}).status_code == 403

    # 6. Paired desktop extension MUST still present valid X-RawMemory-Extension-Token (no tokenless downgrade!)
    ext_tok = _pair_extension(client, desktop_origin_c)
    clip_desk = _mv3_clip("visit-desk-1", seq=1)
    assert (
        client.post(
            "/api/v2/events/batch",
            json={"events": [clip_desk]},
            headers={"Origin": desktop_origin_c, "X-RawMemory-Extension-Token": ext_tok},
        ).status_code
        == 201
    )
    # Without token -> 403 even on its own newly-created clip
    assert (
        client.post(
            "/api/v2/events/revoke",
            json={
                "source": "browser",
                "connector": "browser-mv3",
                "source_id": clip_desk["provenance"]["source_id"],
            },
            headers={"Origin": desktop_origin_c},
        ).status_code
        == 403
    )
    # With valid paired token -> 200 (works for both newly-created and pre-existing browser-mv3 events)
    paired_hdrs = {"Origin": desktop_origin_c, "X-RawMemory-Extension-Token": ext_tok}
    r_desk_ok = client.post(
        "/api/v2/events/revoke",
        json={
            "source": "browser",
            "connector": "browser-mv3",
            "source_id": clip_desk["provenance"]["source_id"],
        },
        headers=paired_hdrs,
    )
    assert r_desk_ok.status_code == 200 and r_desk_ok.json()["deleted"] is True
    r_pre_ok = client.post(
        "/api/v2/events/revoke",
        json={"source": "browser", "connector": "browser-mv3", "source_id": "mv3:preexisting#ex-1"},
        headers=paired_hdrs,
    )
    assert r_pre_ok.status_code == 200 and r_pre_ok.json()["deleted"] is True

    # External & null origins remain strictly 403
    for bad_origin in ("https://evil.example", "null", "chrome-extension://short"):
        assert (
            client.post(
                "/api/v2/events/revoke",
                json={"source": "browser", "connector": "browser-mv3", "source_id": "mv3:anything"},
                headers={"Origin": bad_origin},
            ).status_code
            == 403
        )
