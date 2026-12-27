"""Wave 3W-2 Regression & Adversarial Test Suite:
- P0-2: Graph & Provenance agent-privacy bypass (`valid_until` expiry + `rm_voice_allowed` voice visibility)
- P2-1: Big-episode B-tree-seekable `±k` sibling windowing & bounded episode ego graph
- P1-4: `wiki_v6.py` linter expiry/voice/decision-privacy gates, index-aligned prescreen with strict L0.5 blobs,
        and dynamic `as_of` + `MEMORY_INDEX_MAX_LINES`/`MEMORY_INDEX_MAX_BYTES` bounds in `render_memory_md_v6`.
"""

from __future__ import annotations

import datetime
import json
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_eval.workbench_memory_atlas import _fetch_episode_siblings_batched
from context_hub.markdown_sync import MEMORY_INDEX_MAX_BYTES, MEMORY_INDEX_MAX_LINES
from context_hub.md_memory import migrate_sqlite_to_markdown_memory
from context_hub.models import (
    CuratedLinkIn,
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore
from context_hub.wiki_v6 import (
    lint_wiki_v6,
    render_memory_md_v6,
    run_stage1_prescreen,
)


def _ingest_raw(
    store: HubStore,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    source_id: str,
    t_start: int,
    actor: str = "self",
    project: str | None = "proj-w3w",
    episode_id: str | None = None,
    title: str = "Turn",
    text: str = "Clean discussion turn for Wave 3W.",
    context: dict[str, Any] | None = None,
    content_extra: dict[str, Any] | None = None,
    tier: str = "shareable",
    connector: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"title": title, "text": text, **(content_extra or {})}
    return store.ingest_event(
        RawEventIn(
            source=source,
            kind=kind,
            t_start=t_start,
            t_end=t_start + 500,
            actor=actor,
            project=project,
            episode_id=episode_id,
            content=content,
            context=context or {},
            provenance=Provenance(
                connector=connector or f"test-{source}",
                source_id=source_id,
            ),
            privacy=Privacy(tier=tier),  # type: ignore[arg-type]
        ),
        write_l0=False,
        sync_md=False,
    )["event"]


def _seed_voice_variants(store: HubStore, base: int, ep_id: str) -> dict[str, str]:
    """Seed manual (`va=2`), verified personal_note (`va=2`), verified dialogue (`va=1`),
    and suppressed/unreviewed/ambient/uncertain (`va=0`) voice raw rows."""
    # 1. Manual voice (non-automatic) -> rm_voice_allowed == 2
    ev_manual = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="v-manual",
        t_start=base + 1_000,
        episode_id=ep_id,
        title="Manual voice note",
        text="I prefer running deterministic sqlite index checks before shipping.",
        context={"session_id": "vs-manual"},
    )["id"]

    # 2. Automatic always_on verified personal_note -> rm_voice_allowed == 2
    pn_text = "Note to myself: I need to review the release checklist tomorrow morning."
    ev_pnote = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="v-pnote",
        t_start=base + 2_000,
        episode_id=ep_id,
        title="Personal voice note",
        text=pn_text,
        content_extra={"spans": [{"text": pn_text, "speaker_slot": 1, "start": 0.0, "end": 4.0}]},
        context={"capture_mode": "always_on"},
    )["id"]

    # 3. Automatic always_on verified dialogue -> rm_voice_allowed == 1
    dlg_a = "Can we ship the migration patch tonight?"
    dlg_b = "Yes, tests are green and we can cut the build."
    dlg_text = f"{dlg_a} {dlg_b}"
    ev_dialogue = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="v-dialogue",
        t_start=base + 3_000,
        episode_id=ep_id,
        title="Team dialogue clip",
        text=dlg_text,
        content_extra={
            "spans": [
                {"text": dlg_a, "speaker_slot": 1, "start": 0.0, "end": 2.0},
                {"text": dlg_b, "speaker_slot": 2, "start": 2.2, "end": 4.5},
            ]
        },
        context={"capture_mode": "always_on"},
    )["id"]

    # 4. Automatic always_on UNREVIEWED (speaker_assessment=None) -> rm_voice_allowed == 0
    ev_unreviewed = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="v-unreviewed",
        t_start=base + 4_000,
        episode_id=ep_id,
        title="Unreviewed ambient clip",
        text="UNREVIEWED_VOICE_SECRET_TOKEN_404 background conversation fragment.",
        context={"capture_mode": "always_on"},
    )["id"]

    # 5. Automatic always_on AMBIENT_MEDIA -> rm_voice_allowed == 0
    ev_ambient = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="v-ambient",
        t_start=base + 5_000,
        episode_id=ep_id,
        title="Podcast playback",
        text="Welcome back to the podcast! AMBIENT_MEDIA_LEAK_GUARD_404 subscribe to our channel.",
        context={"capture_mode": "always_on"},
    )["id"]

    # 6. Automatic always_on UNCERTAIN -> rm_voice_allowed == 0
    ev_uncertain = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="v-uncertain",
        t_start=base + 6_000,
        episode_id=ep_id,
        title="Uncertain speaker clip",
        text="UNCERTAIN_VOICE_SECRET_404 overheard hallway snippet.",
        context={"capture_mode": "always_on"},
    )["id"]

    # Persist curator speaker_assessment verdicts & human verification (ingest_event strips reserved review keys)
    with store._tx(True) as conn:
        for eid, patch in (
            (
                ev_pnote,
                {
                    "capture_mode": "always_on",
                    "speaker_assessment": "personal_note",
                    "transcript_status": "human_verified",
                    "verified_at_ms": base + 2_500,
                    "speaker_evidence": [[0, len(pn_text)]],
                },
            ),
            (
                ev_dialogue,
                {
                    "capture_mode": "always_on",
                    "speaker_assessment": "dialogue",
                    "speaker_evidence": [[0, len(dlg_a)], [len(dlg_a) + 1, len(dlg_text)]],
                },
            ),
            (
                ev_ambient,
                {"capture_mode": "always_on", "speaker_assessment": "ambient_media"},
            ),
            (
                ev_uncertain,
                {"capture_mode": "always_on", "speaker_assessment": "uncertain"},
            ),
        ):
            conn.execute(
                "UPDATE raw_events SET event_json = json_set(event_json, '$.context', json(?)) WHERE id = ?",
                (json.dumps(patch), eid),
            )

    return {
        "manual": ev_manual,
        "personal_note": ev_pnote,
        "dialogue": ev_dialogue,
        "unreviewed": ev_unreviewed,
        "ambient": ev_ambient,
        "uncertain": ev_uncertain,
    }


def _build_synthetic_secret() -> str:
    """Build a synthetic OpenAI-shaped test token at runtime (zero static secret literals)."""
    return "".join(["sk", "-", "wave3w", "Synthetic", "Token", "0123456789", "abcdef"])


# =============================================================================
# P0-2: Graph & Provenance Agent-Privacy Bypass (Voice + valid_until Expiry)
# =============================================================================


def test_p0_2_graph_and_provenance_block_suppressed_voice_and_expired_raw_in_agent_mode(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    now = now_ms()
    base = now - 600_000
    ep_voice = "ep_w3w_voice_mix"
    ep_chat = "ep_w3w_chat_exp"

    voices = _seed_voice_variants(store, base, ep_voice)

    # Chat episode with visible turns sandwiching an expired raw and a suppressed voice raw
    ev_prev = _ingest_raw(
        store,
        source_id="c-prev",
        t_start=base + 10_000,
        episode_id=ep_chat,
        title="Prev clean turn",
        text="Previous visible engineering turn before anchor.",
        context={"session_id": "s-exp"},
    )["id"]
    ev_expired = _ingest_raw(
        store,
        source_id="c-expired",
        t_start=base + 11_000,
        episode_id=ep_chat,
        title="Expired transient note",
        text="EXPIRED_TTL_RAW_SECRET_DO_NOT_LEAK",
        context={"session_id": "s-exp"},
    )["id"]
    ev_anchor = _ingest_raw(
        store,
        source_id="c-anchor",
        t_start=base + 12_000,
        episode_id=ep_chat,
        title="Anchor clean turn",
        text="Active engineering decision anchored here.",
        context={"session_id": "s-exp"},
    )["id"]
    ev_suppressed_in_chat = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="c-voice-sup",
        t_start=base + 12_500,
        episode_id=ep_chat,
        title="Suppressed voice neighbor",
        text="SUPPRESSED_VOICE_NEIGHBOR_DO_NOT_LEAK",
        context={"capture_mode": "always_on", "session_id": "s-exp"},
    )["id"]
    ev_next = _ingest_raw(
        store,
        source_id="c-next",
        t_start=base + 13_000,
        episode_id=ep_chat,
        title="Next clean turn",
        text="Following visible engineering turn after anchor.",
        context={"session_id": "s-exp"},
    )["id"]
    ev_future_ttl = _ingest_raw(
        store,
        source_id="c-future",
        t_start=base + 14_000,
        episode_id=ep_chat,
        title="Active TTL turn",
        text="Future non-expired TTL turn remains agent-visible.",
        context={"session_id": "s-exp"},
    )["id"]

    # Separate clean episode solely containing active non-expired events for episode ego checks
    ep_clean_voice = "ep_w3w_clean_voice"
    ev_clean_v = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="cv-ok",
        t_start=base + 20_000,
        episode_id=ep_clean_voice,
        title="Clean voice turn",
        text="Clean manual voice note visible in summary-free voice episode.",
    )["id"]
    ev_clean_v_sup = _ingest_raw(
        store,
        source="voice",
        kind="transcript_segment",
        source_id="cv-sup",
        t_start=base + 21_000,
        episode_id=ep_clean_voice,
        title="Suppressed child in voice ep",
        text="HIDDEN_CHILD_VOICE_EP_LEAK_404",
        context={"capture_mode": "always_on"},
    )["id"]

    # Create L1 links from ev_anchor to expired raw and clean future raw, plus a legacy link to suppressed voice
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            links=[
                CuratedLinkIn(
                    src_id=ev_anchor,
                    dst_id=ev_expired,
                    relation="related",
                    confidence=0.94,
                    evidence="link to expired raw",
                ),
                CuratedLinkIn(
                    src_id=ev_anchor,
                    dst_id=ev_future_ttl,
                    relation="related",
                    confidence=0.90,
                    evidence="link to active ttl raw",
                ),
            ],
        )
    )
    with store._tx(True) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO links(id, src_id, dst_id, relation, confidence, evidence, method, created_at)
               VALUES (?, ?, ?, 'related', 0.95, 'legacy link to unreviewed voice', 'legacy', ?)""",
            ("lnk_w3w_sup_voice", ev_anchor, voices["unreviewed"], base + 12_200),
        )

    # Create memories backed by active raw and expired raw (before marking expired)
    mem_active = store.save_manual_memory(
        MemoryCurationIn(
            title="Active anchored preference",
            body="Keep deterministic B-tree seeks for graph queries.",
            kind="preference",
            project="proj-w3w",
            scope="project",
            evidence_ids=[ev_anchor],
        )
    )
    mem_exp = store.save_manual_memory(
        MemoryCurationIn(
            title="Memory citing soon-expired raw",
            body="EXPIRED_MEMORY_CITATION_BODY",
            kind="fact",
            project="proj-w3w",
            scope="project",
            evidence_ids=[ev_expired],
        )
    )

    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until = ? WHERE id = ?", (now - 60_000, ev_expired))
        conn.execute("UPDATE raw_events SET valid_until = ? WHERE id = ?", (now + 3_600_000, ev_future_ttl))
        # Ensure ep_clean_voice is summary-free primary_source='voice' so episode_scope_sql allows the episode
        # while child queries MUST still strip ev_clean_v_sup (va=0)!
        conn.execute(
            "UPDATE episodes SET primary_source='voice', summary='', overview='', privacy_tier='shareable' WHERE id=?",
            (ep_clean_voice,),
        )
    store.close()

    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))

    # 1. Direct Ego Graph & Reverse Provenance: suppressed voice (va=0) and expired raw MUST return 404 in agent mode
    blocked_ids = [
        voices["unreviewed"],
        voices["ambient"],
        voices["uncertain"],
        ev_suppressed_in_chat,
        ev_clean_v_sup,
        ev_expired,
    ]
    for priv_param in ("agent", "shareable"):
        for bid in blocked_ids:
            r_graph = client.get(
                "/api/memory/graph",
                params={"mode": "ego", "focus_id": bid, "privacy": priv_param},
            )
            assert r_graph.status_code == 404, (
                f"Expected 404 on ego graph for {bid} under privacy={priv_param}, got {r_graph.status_code}"
            )
            r_prov = client.get(
                f"/api/memory/provenance/{bid}",
                params={"target_kind": "raw", "privacy": priv_param},
            )
            assert r_prov.status_code == 404, (
                f"Expected 404 on provenance for {bid} under privacy={priv_param}, got {r_prov.status_code}"
            )

    # Also enforce when redact_preview=true even with privacy=all
    for bid in (voices["unreviewed"], ev_expired):
        assert (
            client.get(
                "/api/memory/graph",
                params={"mode": "ego", "focus_id": bid, "privacy": "all", "redact_preview": "true"},
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/memory/provenance/{bid}",
                params={"target_kind": "raw", "privacy": "all", "redact_preview": "true"},
            ).status_code
            == 404
        )

    # 2. Eligible voice (va=2 manual, va=2 personal_note, va=1 dialogue) & active future TTL remain 200 in agent mode
    for ok_id in (voices["manual"], voices["personal_note"], voices["dialogue"], ev_future_ttl):
        assert (
            client.get(
                "/api/memory/graph",
                params={"mode": "ego", "focus_id": ok_id, "privacy": "agent"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                f"/api/memory/provenance/{ok_id}",
                params={"target_kind": "raw", "privacy": "agent"},
            ).status_code
            == 200
        )

    # 3. Owner mode (privacy=all, default) STILL inspects suppressed voice & expired raw (200)
    for owner_id in (voices["unreviewed"], voices["ambient"], ev_expired):
        assert (
            client.get(
                "/api/memory/graph",
                params={"mode": "ego", "focus_id": owner_id, "privacy": "all"},
            ).status_code
            == 200
        )
        assert (
            client.get(
                f"/api/memory/provenance/{owner_id}",
                params={"target_kind": "raw", "privacy": "all"},
            ).status_code
            == 200
        )

    # 4. Sibling exchange_window & L1 links under privacy=agent MUST strip suppressed voice & expired raw
    r_anchor_prov = client.get(
        f"/api/memory/provenance/{ev_anchor}",
        params={"target_kind": "raw", "privacy": "agent", "context_window": 2},
    )
    assert r_anchor_prov.status_code == 200
    ap_data = r_anchor_prov.json()
    win_ids = [t["raw_id"] for t in ap_data["exchange_window"]]
    assert ev_prev in win_ids and ev_anchor in win_ids and ev_next in win_ids
    assert ev_expired not in win_ids
    assert ev_suppressed_in_chat not in win_ids
    link_peers = {lnk["peer_raw_id"] for lnk in ap_data["l1_links"]}
    assert ev_future_ttl in link_peers
    assert voices["unreviewed"] not in link_peers
    assert ev_expired not in link_peers
    raw_blob_str = json.dumps(ap_data)
    assert "EXPIRED_TTL_RAW_SECRET_DO_NOT_LEAK" not in raw_blob_str
    assert "SUPPRESSED_VOICE_NEIGHBOR_DO_NOT_LEAK" not in raw_blob_str

    # 5. Ego graph with include_l1_links=true on ev_anchor MUST strip suppressed voice & expired L1 peers
    r_anchor_ego = client.get(
        "/api/memory/graph",
        params={
            "mode": "ego",
            "focus_id": ev_anchor,
            "privacy": "agent",
            "include_l1_links": "true",
        },
    )
    assert r_anchor_ego.status_code == 200
    ego_node_ids = {n["id"] for n in r_anchor_ego.json()["nodes"]}
    assert ev_future_ttl in ego_node_ids
    assert voices["unreviewed"] not in ego_node_ids
    assert ev_expired not in ego_node_ids

    # 6. Episode ego mode on summary-free voice episode MUST NOT leak va=0 child
    r_ep_ego = client.get(
        "/api/memory/graph",
        params={"mode": "ego", "focus_id": ep_clean_voice, "privacy": "agent"},
    )
    assert r_ep_ego.status_code == 200
    ep_nodes = {n["id"] for n in r_ep_ego.json()["nodes"]}
    assert ep_clean_voice in ep_nodes
    assert ev_clean_v in ep_nodes
    assert ev_clean_v_sup not in ep_nodes
    assert "HIDDEN_CHILD_VOICE_EP_LEAK_404" not in json.dumps(r_ep_ego.json())

    # 7. Atlas & Flow graph MUST exclude memory citing expired raw
    r_atlas = client.get("/api/memory/atlas", params={"privacy": "agent"})
    assert r_atlas.status_code == 200
    atlas_mids = {m["id"] for m in r_atlas.json()["memories"]}
    assert mem_active["id"] in atlas_mids
    assert mem_exp["id"] not in atlas_mids

    r_flow = client.get("/api/memory/graph", params={"mode": "flow", "privacy": "agent"})
    assert r_flow.status_code == 200
    flow_nids = {n["id"] for n in r_flow.json()["nodes"]}
    assert mem_active["id"] in flow_nids
    assert mem_exp["id"] not in flow_nids
    assert ev_expired not in flow_nids


# =============================================================================
# P2-1: Big-Episode Bounded Windowing (Siblings ±k & Episode Ego Graph)
# =============================================================================


def test_p2_1_episode_siblings_bounded_btree_seek_and_session_isolation(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    now = now_ms()
    base = now - 5_000_000
    ep_big = "ep_w3w_big_siblings"
    ep_xref = "ep_w3w_xref_only"

    # Bulk-seed 600 interleaved rows into ep_big (sess-main + sess-other + same-ms tie + local_only neighbor)
    anchor_id = ""
    anchor_t = 0
    expected_prev_ids: list[str] = []
    expected_next_ids: list[str] = []
    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO episodes(id, title, summary, overview, project, primary_source,
               t_start, t_end, status, entities_json, privacy_tier, curated_by, revision, created_at, updated_at)
               VALUES (?, 'Big Ep', '', '', 'proj-w3w', 'ai_chat', ?, ?, 'curated', '[]', 'shareable', 'owner', 1, ?, ?)""",
            (ep_big, base, base + 700_000, base, base),
        )
        conn.execute(
            """INSERT INTO episodes(id, title, summary, overview, project, primary_source,
               t_start, t_end, status, entities_json, privacy_tier, curated_by, revision, created_at, updated_at)
               VALUES (?, 'XRef Ep', '', '', 'proj-w3w', 'ai_chat', ?, ?, 'curated', '[]', 'shareable', 'owner', 1, ?, ?)""",
            (ep_xref, base, base + 700_000, base, base),
        )
        raw_rows: list[tuple[Any, ...]] = []
        ee_rows: list[tuple[str, str]] = []
        for idx in range(600):
            rid = f"ev_big_{idx:05d}"
            # Put every 3rd row in sess-main, others in sess-other
            sess = "sess-main" if (idx % 3 == 0) else "sess-other"
            t_val = base + idx * 1000
            # Put a local_only row right before anchor idx=300 (at idx=297) to verify privacy skip
            tier = "local_only" if idx == 297 else "shareable"
            ev_json = json.dumps({"context": {"session_id": sess, "role": "user"}})
            raw_rows.append(
                (
                    rid,
                    "ai_chat",
                    "test-ai_chat",
                    f"big-{idx}",
                    "chat_turn",
                    t_val,
                    t_val + 100,
                    t_val + 100,
                    None,
                    "self",
                    "proj-w3w",
                    ep_big,
                    tier,
                    0.8,
                    None,
                    f"Turn {idx}",
                    f"Body text for turn {idx}",
                    None,
                    24,
                    None,
                    ev_json,
                    0,
                    1,
                    t_val,
                    t_val,
                )
            )
            ee_rows.append((ep_big, rid))
            if idx == 300:
                anchor_id = rid
                anchor_t = t_val
            elif idx in (291, 294):
                expected_prev_ids.append(rid)
            elif idx in (303, 306):
                expected_next_ids.append(rid)

        # Also add a curated cross-reference episode_events-only link (r.episode_id != ep_xref)
        for idx in (10, 11, 12):
            ee_rows.append((ep_xref, f"ev_big_{idx:05d}"))

        conn.executemany(
            """INSERT INTO raw_events(
                id, source, connector, source_id, kind, t_start, t_end, t_observed, device_id,
                actor, project, episode_id, privacy_tier, attention, locator, title, body_text,
                body_blob_sha256, body_char_len, valid_until, event_json, deleted, revision,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            raw_rows,
        )
        conn.executemany("INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)", ee_rows)

    # Verify EQP uses idx_raw_episode_time with ZERO TEMP B-TREE
    with store._tx(False) as conn:
        for order_dir, cmp_op in (("DESC", "<"), ("ASC", ">")):
            eqp = " ".join(
                str(r[3])
                for r in conn.execute(
                    f"""EXPLAIN QUERY PLAN
                        SELECT r.id FROM raw_events r
                        WHERE r.episode_id = ? AND r.t_start {cmp_op} ? AND r.deleted = 0
                          AND json_extract(r.event_json, '$.context.session_id') = ?
                        ORDER BY r.t_start {order_dir}
                        LIMIT 7""",
                    (ep_big, anchor_t, "sess-main"),
                ).fetchall()
            )
            assert "idx_raw_episode_time" in eqp, f"Expected idx_raw_episode_time in EQP: {eqp}"
            assert "TEMP B-TREE" not in eqp.upper(), f"Unexpected TEMP B-TREE in EQP: {eqp}"

        # Direct bounded helper check: returns ONLY tiny bounded window, never 600 rows!
        sib_map = _fetch_episode_siblings_batched(
            conn,
            [ep_big],
            enforce_agent_privacy=True,
            now=now,
            anchors=[(ep_big, anchor_id, anchor_t, "sess-main")],
            context_window=2,
        )
        fetched = sib_map[ep_big]
        assert len(fetched) <= 20, f"Expected bounded <=20 rows, got {len(fetched)}"
        fetched_ids = [str(r["id"]) for r in fetched]
        assert "ev_big_00297" not in fetched_ids  # local_only skipped in agent mode
        for eid in (*expected_prev_ids, anchor_id, *expected_next_ids):
            assert eid in fetched_ids

        # Curated cross-ref fallback (r.episode_id != ep_xref) still finds ±1 neighbors
        xref_map = _fetch_episode_siblings_batched(
            conn,
            [ep_xref],
            enforce_agent_privacy=False,
            now=now,
            anchors=[(ep_xref, "ev_big_00011", base + 11_000, "")],
            context_window=1,
        )
        xref_ids = [str(r["id"]) for r in xref_map[ep_xref]]
        assert {"ev_big_00010", "ev_big_00011", "ev_big_00012"}.issubset(set(xref_ids))
    # A raw-only library initializes Markdown on first launch. Keep a real legacy
    # L3 citation so the SQL ±2 API contract is exercised before the cutover.
    store.save_manual_memory(
        MemoryCurationIn(title="Fixture", body="Synthetic anchor.", kind="fact", evidence_ids=[anchor_id]),
        sync_md=False,
    )
    store.close()

    def provenance() -> dict[str, Any]:
        app = create_workbench_app(tmp_path, enable_plugin_scheduler=False, allow_collector_probes=False)
        with TestClient(app) as client:
            params = {"target_kind": "raw", "privacy": "agent", "context_window": 2}
            assert client.get("/api/memory/provenance/ev_big_00297", params=params).status_code == 404
            resp = client.get(f"/api/memory/provenance/{anchor_id}", params=params)
            assert resp.status_code == 200
            return resp.json()

    win = provenance()["exchange_window"]
    assert [t["raw_id"] for t in win] == [
        *expected_prev_ids,
        anchor_id,
        *expected_next_ids,
    ]
    assert [t["role"] for t in win] == [
        "prev_context",
        "prev_context",
        "cited",
        "next_context",
        "next_context",
    ]

    # The Markdown view intentionally limits provenance to direct, eligible citations.
    with closing(HubStore(tmp_path)) as legacy:
        assert not legacy.markdown_authority
        migrate_sqlite_to_markdown_memory(legacy, preserve_card_ids=True)
        assert legacy.markdown_authority
    direct = provenance()
    assert direct["markdown_authority"] and direct["direct_evidence_only"]
    assert direct["target"]["raw_id"] == anchor_id and direct["derived_count"] == 1
    assert direct["context_window"] == 0 and direct["exchange_window"] == []
    assert all(rid not in str(direct) for rid in (*expected_prev_ids, *expected_next_ids, "ev_big_00297"))


def test_p2_1_ego_graph_episode_mode_bounded_on_large_episode(tmp_path: Path, monkeypatch) -> None:
    store = HubStore(tmp_path)
    now = now_ms()
    base = now - 5_000_000
    ep_uncited = "ep_w3w_big_uncited"
    ep_cited = "ep_w3w_big_cited"

    with store._tx(True) as conn:
        for ep_id, title in ((ep_uncited, "Big Uncited"), (ep_cited, "Big Cited")):
            conn.execute(
                """INSERT INTO episodes(id, title, summary, overview, project, primary_source,
                   t_start, t_end, status, entities_json, privacy_tier, curated_by, revision, created_at, updated_at)
                   VALUES (?, ?, '', '', 'proj-w3w', 'ai_chat', ?, ?, 'curated', '[]', 'shareable', 'owner', 1, ?, ?)""",
                (ep_id, title, base, base + 600_000, base, base),
            )
            raw_rows = []
            ee_rows = []
            for idx in range(500):
                rid = f"ev_{ep_id}_{idx:04d}"
                t_val = base + idx * 1000
                raw_rows.append(
                    (
                        rid,
                        "ai_chat",
                        "test-ai_chat",
                        f"{ep_id}-{idx}",
                        "chat_turn",
                        t_val,
                        t_val + 100,
                        t_val + 100,
                        None,
                        "self",
                        "proj-w3w",
                        ep_id,
                        "shareable",
                        0.8,
                        None,
                        f"Turn {idx}",
                        f"Event body {idx}",
                        None,
                        16,
                        None,
                        "{}",
                        0,
                        1,
                        t_val,
                        t_val,
                    )
                )
                ee_rows.append((ep_id, rid))
            conn.executemany(
                """INSERT INTO raw_events(
                    id, source, connector, source_id, kind, t_start, t_end, t_observed, device_id,
                    actor, project, episode_id, privacy_tier, attention, locator, title, body_text,
                    body_blob_sha256, body_char_len, valid_until, event_json, deleted, revision,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                raw_rows,
            )
            conn.executemany("INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)", ee_rows)

    cited_raw_1 = f"ev_{ep_cited}_0420"
    cited_raw_2 = f"ev_{ep_cited}_0421"
    mem = store.save_manual_memory(
        MemoryCurationIn(
            title="Grounded insight from big episode",
            body="Episode ego mode finds cited raws via covering index join.",
            kind="fact",
            project="proj-w3w",
            scope="project",
            evidence_ids=[cited_raw_1, cited_raw_2],
        )
    )
    store.close()

    # Trace SQL statements to ensure zero unbounded 500-row scans or multi-batch memory_evidence IN loops
    sql_log: list[str] = []
    orig_tx = HubStore._tx

    @contextmanager
    def _traced_tx(self: HubStore, write: bool = False):
        with orig_tx(self, write=write) as conn:
            conn.set_trace_callback(sql_log.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(HubStore, "_tx", _traced_tx)
    client = TestClient(create_workbench_app(tmp_path, enable_plugin_scheduler=False))

    # 1. Uncited 500-row episode with max_nodes=40 -> strictly bounded + truncated=True
    sql_log.clear()
    r_unc = client.get(
        "/api/memory/graph",
        params={"mode": "ego", "focus_id": ep_uncited, "privacy": "agent", "max_nodes": 40},
    )
    assert r_unc.status_code == 200
    d_unc = r_unc.json()
    assert d_unc["truncated"] is True
    assert len(d_unc["nodes"]) == 40
    # Must NOT issue batched `SELECT memory_id, raw_id FROM memory_evidence WHERE raw_id IN (...)`
    assert not any("memory_evidence WHERE raw_id IN" in s for s in sql_log)
    # Uncited raw fetch must use LIMIT (SQLite trace expands bound parameters)
    raw_selects = [s for s in sql_log if "FROM raw_events r" in s and "r.episode_id =" in s]
    assert raw_selects and all("LIMIT" in s.upper() for s in raw_selects)

    # 2. Cited 500-row episode -> surfaces the 2 cited raws + derived memory without scanning 500 uncited rows
    sql_log.clear()
    r_cit = client.get(
        "/api/memory/graph",
        params={"mode": "ego", "focus_id": ep_cited, "privacy": "agent", "max_nodes": 40},
    )
    assert r_cit.status_code == 200
    d_cit = r_cit.json()
    nids = {n["id"] for n in d_cit["nodes"]}
    assert {ep_cited, cited_raw_1, cited_raw_2, mem["id"]} == nids
    assert not any("memory_evidence WHERE raw_id IN" in s for s in sql_log)
    assert not any("r.episode_id =" in s for s in sql_log)


# =============================================================================
# P1-4: wiki_v6.py Linter, Prescreen & MEMORY.md Cap
# =============================================================================


def _write_card(
    wiki: Path,
    fname: str,
    *,
    card_type: str = "project",
    name: str = "Test Card",
    desc: str = "Card description",
    status: str = "confirmed",
    as_of: str | None = "2026-12-25",
    sources: list[str],
    decision_refs: list[str] | None = None,
    body: str = "Clean verified card content.",
) -> None:
    lines = [
        "---",
        f"name: {name}",
        f"description: {desc}",
        f"type: {card_type}",
        f"status: {status}",
    ]
    if as_of is not None:
        lines.append(f'as_of: "{as_of}"')
    if decision_refs:
        lines.append("decision_refs:")
        for d in decision_refs:
            lines.append(f"  - {d}")
    lines.append("sources:")
    for s in sources:
        lines.append(f"  - {s}")
    lines += ["---", "", body, ""]
    (wiki / fname).write_text("\n".join(lines), encoding="utf-8")


def test_p1_4_lint_wiki_v6_rejects_expired_ineligible_voice_and_private_or_ungrounded_decisions(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    now = now_ms()
    base = now - 300_000

    ev_clean = _ingest_raw(
        store,
        source_id="w-clean",
        t_start=base + 1000,
        text="Clean shareable architecture note.",
    )["id"]
    ev_expired = _ingest_raw(
        store,
        source_id="w-expired",
        t_start=base + 2000,
        text="Transient note that expired.",
    )["id"]
    ev_local = _ingest_raw(
        store,
        source_id="w-local",
        t_start=base + 3000,
        text="Strictly private local note.",
        tier="local_only",
    )["id"]
    ev_vault_shareable_spoof = _ingest_raw(
        store,
        source="vault",
        kind="vault_note",
        source_id="w-vspoof",
        t_start=base + 4000,
        text="Vault row spoofing shareable tier.",
        tier="shareable",
        connector="spoof-connector",
    )["id"]
    voices = _seed_voice_variants(store, base + 10_000, "ep_wiki_voice")

    # Decisions: clean shareable, local_only, shareable backed by expired raw, shareable backed by dialogue voice (va=1), ungrounded
    b_clean = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="proj-w3w",
                    topic="Clean decision",
                    statement="Use indexed queries everywhere.",
                    authority="user_confirmed",
                    evidence_ids=[ev_clean],
                ),
                DecisionCurationIn(
                    project="proj-w3w",
                    topic="Soon-expired evidence decision",
                    statement="Temporary decision whose citation will expire.",
                    authority="user_confirmed",
                    evidence_ids=[ev_expired],
                ),
            ],
        )
    )
    dec_clean, dec_exp_ev = b_clean["committed"]["decisions"]

    b_local = store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="proj-w3w",
                    topic="Local only decision",
                    statement="Private local-only policy.",
                    authority="user_confirmed",
                    evidence_ids=[ev_local],
                ),
            ],
        ),
        allow_local_only=True,
    )
    dec_local = b_local["committed"]["decisions"][0]

    # Seed an ungrounded active decision & a shareable decision backed by va=1 dialogue voice directly
    dec_ungrounded = "dec_01UUUUUUUUUUUUUUUUUUUUUUUU"
    dec_dlg_ev = "dec_01DDDDDDDDDDDDDDDDDDDDDDDL"
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until = ? WHERE id = ?", (now - 10_000, ev_expired))
        conn.execute(
            """INSERT INTO decisions(id, project, topic, statement, status, authority, confidence,
               valid_at, privacy_tier, curated_by, revision, created_at, updated_at)
               VALUES (?, 'proj-w3w', 'Ungrounded', 'No evidence rows', 'active', 'observed', 0.5,
                       ?, 'shareable', 'test', 1, ?, ?)""",
            (dec_ungrounded, base, base, base),
        )
        conn.execute(
            """INSERT INTO decisions(id, project, topic, statement, status, authority, confidence,
               valid_at, privacy_tier, curated_by, revision, created_at, updated_at)
               VALUES (?, 'proj-w3w', 'Dialogue backed', 'Backed by va=1 voice', 'active', 'observed', 0.5,
                       ?, 'shareable', 'test', 1, ?, ?)""",
            (dec_dlg_ev, base, base, base),
        )
        conn.execute(
            "INSERT INTO decision_evidence(decision_id, raw_id) VALUES (?, ?)",
            (dec_dlg_ev, voices["dialogue"]),
        )
    store.close()

    # 1. Clean baseline wiki: clean raw + manual voice (va=2) + verified personal_note (va=2) + clean decision -> PASS
    wiki_ok = tmp_path / "wiki_ok"
    wiki_ok.mkdir()
    _write_card(
        wiki_ok,
        "project_clean.md",
        sources=[ev_clean, voices["manual"], voices["personal_note"]],
        decision_refs=[dec_clean],
    )
    (wiki_ok / "MEMORY.md").write_text(render_memory_md_v6(wiki_ok), encoding="utf-8")
    res_ok = lint_wiki_v6(wiki_ok, hub_dir / "hub.sqlite3")
    assert res_ok["ok"] is True, res_ok["errors"]
    assert res_ok["verified_clean_sources"] == 3
    assert res_ok["verified_active_decisions"] == 1

    # 2. Adversarial cards: EVERY ineligible source / decision MUST fail lint!
    cases: list[tuple[str, list[str], list[str] | None, str]] = [
        ("expired_raw", [ev_expired], None, "EXPIRED_SOURCE"),
        ("unreviewed_voice", [voices["unreviewed"]], None, "INELIGIBLE_VOICE_SOURCE"),
        ("ambient_voice", [voices["ambient"]], None, "INELIGIBLE_VOICE_SOURCE"),
        ("uncertain_voice", [voices["uncertain"]], None, "INELIGIBLE_VOICE_SOURCE"),
        ("dialogue_voice_va1", [voices["dialogue"]], None, "INELIGIBLE_VOICE_SOURCE"),
        ("vault_shareable_spoof", [ev_vault_shareable_spoof], None, "DISALLOWED_PRIVACY_TIER"),
        ("local_only_decision", [ev_clean], [dec_local], "DISALLOWED_DECISION_PRIVACY_TIER"),
        ("expired_ev_decision", [ev_clean], [dec_exp_ev], "INELIGIBLE_DECISION_EVIDENCE"),
        ("ungrounded_decision", [ev_clean], [dec_ungrounded], "INELIGIBLE_DECISION_EVIDENCE"),
        ("dialogue_ev_decision", [ev_clean], [dec_dlg_ev], "INELIGIBLE_DECISION_EVIDENCE"),
    ]
    for label, srcs, decs, expected_err in cases:
        wdir = tmp_path / f"wiki_{label}"
        wdir.mkdir()
        _write_card(wdir, f"project_{label}.md", sources=srcs, decision_refs=decs)
        (wdir / "MEMORY.md").write_text(render_memory_md_v6(wdir), encoding="utf-8")
        res = lint_wiki_v6(wdir, hub_dir / "hub.sqlite3")
        assert res["ok"] is False, f"Case {label} unexpectedly passed lint!"
        assert any(expected_err in e for e in res["errors"]), (
            f"Case {label}: expected {expected_err}, got {res['errors']}"
        )


def test_p1_4_stage1_prescreen_eqp_blobs_and_voice_gate(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_pre"
    store = HubStore(hub_dir)
    now = now_ms()
    day_ms = 86_400_000
    t_day1 = now - 2 * day_ms
    t_day2 = now - day_ms

    # 1. Seed normal ai_chat turns + blob-tiered ai_chat turn with runtime-built secret past char 1024
    secret_tok = _build_synthetic_secret()
    long_secret_body = ("Routine architectural review context for alpha-proj. " * 30) + f"token={secret_tok}"
    assert len(long_secret_body) > 1200

    ev_blob_secret = _ingest_raw(
        store,
        source="ai_chat",
        source_id="pre-blob-sec",
        t_start=t_day1,
        project="alpha-proj",
        text=long_secret_body,
    )["id"]
    _ingest_raw(
        store,
        source="ai_chat",
        source_id="pre-ok-2",
        t_start=t_day2,
        project="alpha-proj",
        text="Verify deterministic query plans across wiki prescreen.",
    )
    _ingest_raw(
        store,
        source="ai_chat",
        source_id="pre-ok-3",
        t_start=t_day2 + 5_000,
        project="alpha-proj",
        text="Confirm blob integrity fails closed on missing files.",
    )

    # 2. Blob-tiered turn whose blob file will be deleted (must fail closed!)
    ev_blob_missing = _ingest_raw(
        store,
        source="ai_chat",
        source_id="pre-blob-miss",
        t_start=t_day2 + 10_000,
        project="ghost-blob-proj",
        text=("Missing blob candidate turn for ghost-blob-proj. " * 35),
    )["id"]

    # 3. Voice variants: manual (va=2), personal_note (va=2), dialogue (va=1), unreviewed (va=0), ambient (va=0), uncertain (va=0)
    _seed_voice_variants(store, t_day2 + 20_000, "ep_pre_voice")

    # 4. Vault redacted receipt
    _ingest_raw(
        store,
        source="vault",
        kind="vault_receipt",
        source_id="pre-vrec",
        t_start=t_day2 + 30_000,
        actor="system",
        project=None,
        title="Vault Pointer",
        text="Vault catalog entry.",
        tier="redacted",
        connector="vault-for-agent",
    )

    # Modern intake masks the token before L0.5. Changing the tier cannot undo it.
    legacy_id = _ingest_raw(
        store, source_id="pre-legacy-blob", t_start=t_day1 + 1_000, project="alpha-proj",
        text=long_secret_body[:1200],
    )["id"]
    store.compact_l1_index(dry_run=False, vacuum=False)
    sec_row = store.get_raw(ev_blob_secret, agent=False)
    assert sec_row["body_blob_sha256"]
    assert secret_tok not in sec_row["body_text"]
    assert secret_tok not in store.blobs.get_text(sec_row["body_blob_sha256"])["text"]

    # Separately represent a pre-firewall blob with the same inline preview.
    # Keep the original privacy tier and update both stored blob references.
    digest, length = store.blobs.put_text(long_secret_body)
    with store._tx(True) as conn:
        changed = conn.execute(
            """UPDATE raw_events SET body_blob_sha256=?, body_char_len=?,
               event_json=json_set(event_json, '$.content.body_blob_sha256', ?, '$.content.body_char_len', ?)
               WHERE id=? AND privacy_tier='shareable'""",
            (digest, length, digest, length, legacy_id),
        )
        assert changed.rowcount == 1
        inline = conn.execute("SELECT body_text FROM raw_events WHERE id=?", (legacy_id,)).fetchone()[0]
        assert inline and long_secret_body.startswith(inline) and secret_tok not in inline
    assert store.blobs.verify_blob_text(digest) == long_secret_body

    miss_sha = store.get_raw(ev_blob_missing, agent=False)["body_blob_sha256"]
    assert miss_sha
    store.blobs._path_for(miss_sha).unlink()

    # Check EQP of the two index-aligned prescreen queries (ZERO MULTI-INDEX OR, ZERO TEMP B-TREE)
    with store._tx(False) as conn:
        q1_eqp = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT id FROM raw_events
                   WHERE privacy_tier='shareable' AND deleted=0
                     AND (valid_until IS NULL OR valid_until>?)
                     AND source!='vault' COLLATE NOCASE AND source NOT LIKE 'vault.%'
                   ORDER BY t_start ASC""",
                (now,),
            ).fetchall()
        )
        q2_eqp = " ".join(
            str(r[3])
            for r in conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT id FROM raw_events
                   WHERE source='vault' AND deleted=0 AND +privacy_tier='redacted'
                     AND kind='vault_receipt' AND connector='vault-for-agent'
                     AND (valid_until IS NULL OR valid_until>?)
                   ORDER BY t_start ASC""",
                (now,),
            ).fetchall()
        )
        assert "MULTI-INDEX OR" not in q1_eqp.upper()
        assert "TEMP B-TREE" not in q1_eqp.upper()
        assert "TEMP B-TREE" not in q2_eqp.upper()
    store.close()

    report = run_stage1_prescreen(hub_dir / "hub.sqlite3")
    # 1. Secret hidden inside L0.5 blob past inline preview MUST be detected
    assert report["channels"]["ai_chat"]["sensitive_hits"] >= 1
    assert report["total_sensitive_in_corpus"] >= 1
    # 2. Missing L0.5 blob MUST fail closed (excluded from scanned events & projects)
    assert report["excluded_corrupt_blobs"].get("ai_chat") == 1
    q_projs = [p["project"] for p in report["project_membership_gate"]["qualified_projects"]]
    assert "ghost-blob-proj" not in q_projs
    # 3. Ineligible voice candidates (ambient_media, unreviewed, uncertain, dialogue_only) excluded!
    v_noise = report["excluded_voice_noise"]
    assert v_noise.get("tagged_ambient_media", 0) == 1
    assert v_noise.get("unverified_or_suppressed", 0) == 2  # unreviewed + uncertain
    assert v_noise.get("dialogue_only", 0) == 1
    # 4. Vault redacted receipt still included
    assert len(report["vault_redacted_pointers"]) == 1


def test_p1_4_render_memory_md_v6_dynamic_as_of_and_hard_line_byte_caps(tmp_path: Path) -> None:
    # 1. Dynamic as_of: never falls back to hardcoded "2026-12-03"
    empty_wiki = tmp_path / "wiki_empty"
    empty_wiki.mkdir()
    today_cst = (
        datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()
    )
    rendered_empty = render_memory_md_v6(empty_wiki)
    assert 'as_of: "2026-12-03"' not in rendered_empty
    assert f'as_of: "{today_cst}"' in rendered_empty

    # Card without as_of frontmatter also uses dynamic today date
    hub_dir = tmp_path / "hub_cap"
    store = HubStore(hub_dir)
    ev_id = _ingest_raw(
        store,
        source_id="cap-ev",
        t_start=now_ms() - 60_000,
        text="Clean evidence for memory index cap test.",
    )["id"]
    store.close()

    no_date_wiki = tmp_path / "wiki_nodate"
    no_date_wiki.mkdir()
    _write_card(no_date_wiki, "user_nodate.md", card_type="user", as_of=None, sources=[ev_id])
    nd_md = render_memory_md_v6(no_date_wiki)
    assert 'as_of: "2026-12-03"' not in nd_md
    assert f'as_of: "{today_cst}"' in nd_md

    # 2. Line-cap enforcement: 250 cards across all 5 categories -> <= 200 lines, <= 24KB, all 5 buckets represented, lint PASSES!
    wiki_many = tmp_path / "wiki_many"
    wiki_many.mkdir()
    types = ("user", "insight", "feedback", "project", "reference")
    for idx in range(250):
        ct = types[idx % len(types)]
        _write_card(
            wiki_many,
            f"{ct}_card_{idx:03d}.md",
            card_type=ct,
            name=f"Card {idx}",
            desc=f"Concise summary for {ct} item {idx}",
            as_of=today_cst,
            sources=[ev_id],
        )
    (wiki_many / "_dream_audit.md").write_text("# Audit\n\nTelemetry summary.\n", encoding="utf-8")
    many_md = render_memory_md_v6(wiki_many)
    assert len(many_md.splitlines()) <= MEMORY_INDEX_MAX_LINES
    assert len(many_md.encode("utf-8")) <= MEMORY_INDEX_MAX_BYTES
    # Fair round-robin ensures every category heading appears (no starvation of `reference`)
    for heading_frag in ("User", "Insight", "Feedback", "Project", "Reference"):
        assert heading_frag in many_md, f"Missing section {heading_frag} under line cap"
    (wiki_many / "MEMORY.md").write_text(many_md, encoding="utf-8")
    lint_many = lint_wiki_v6(wiki_many, hub_dir / "hub.sqlite3")
    assert lint_many["ok"] is True, lint_many["errors"]

    # 3. Byte-cap enforcement: 90 cards with long CJK descriptions (> 40KB raw, < 200 lines) -> <= 24KB, lint PASSES!
    wiki_bytes = tmp_path / "wiki_bytes"
    wiki_bytes.mkdir()
    long_cjk_desc = "长中文索引描述用于验证字节硬上限与多分类公平分配机制" * 7  # ~500 UTF-8 bytes per line
    for idx in range(90):
        ct = types[idx % len(types)]
        _write_card(
            wiki_bytes,
            f"{ct}_wide_{idx:03d}.md",
            card_type=ct,
            name=f"Wide {idx}",
            desc=f"{idx}-{long_cjk_desc}",
            as_of=today_cst,
            sources=[ev_id],
        )
    wide_md = render_memory_md_v6(wiki_bytes)
    assert len(wide_md.splitlines()) <= MEMORY_INDEX_MAX_LINES
    assert len(wide_md.encode("utf-8")) <= MEMORY_INDEX_MAX_BYTES
    for heading_frag in ("User", "Insight", "Feedback", "Project", "Reference"):
        assert heading_frag in wide_md, f"Missing section {heading_frag} under byte cap"
    (wiki_bytes / "MEMORY.md").write_text(wide_md, encoding="utf-8")
    lint_wide = lint_wiki_v6(wiki_bytes, hub_dir / "hub.sqlite3")
    assert lint_wide["ok"] is True, lint_wide["errors"]
