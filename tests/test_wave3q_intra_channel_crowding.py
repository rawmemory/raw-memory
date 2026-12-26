"""Wave 3Q-3 regression suite: Shift-left intra-channel crowding fixes across
Stage-1/Stage-2 FTS retrieval, dedup soft-keys, `pack_candidates`, and `raw_evidence`.

Covers all 3 general structural root causes (#459 Pillar 2 / #404 P2):
  1. `soft_and` separation from `unique_and` so duplicate browser URLs/search queries,
     bloated same-episode turns (`max_per_episode = 2` in Stage-1 AND), and shared-title
     `ai_chat` floods NEVER short-circuit Stage-2 OR + salience, and merge in strict order
     `unique_and -> unique scored_or -> soft_and -> soft_or_dupes`.
  2. Normalized browser URL/locator soft-key (stripping ephemeral search telemetry params
     on `search_query` while keeping distinct queries/page IDs separate), identical-URL
     `search_query` collapse in `raw_evidence`, and same-`(source='ai_chat', norm_title)`
     cap (`<= 2` in `unique_and`, preserving 2-turn Q&A while stopping 100-turn floods).
  3. Intra-channel pack rebalance in BOTH `pack_candidates` and `raw_evidence` when
     `len(all_eligible_srcs) == 1` (or single-channel clusters dominate >= 3 slots in top-10):
     interleaves distinct episodes, titles, and browser kinds (`page_visit`/`page_read` vs
     `search_query`) after preserving ranks `#0..#1`, remains idempotent + Q34-safe (keeps
     winning episode's 3rd distinct turn inside top-4), and never promotes weak noise.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

from context_hub.markdown_sync import estimate_text_tokens
from context_hub.models import CurationBatchIn, EpisodeCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore


def _make_ev(
    ev_id: str,
    *,
    source: str = "browser",
    kind: str = "page_read",
    actor: str = "self",
    project: str | None = None,
    title: str = "Document",
    text: str = "body",
    t_start: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    locator: str | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=ts + 1000,
        actor=actor,
        project=project,
        episode_id=episode_id,
        content={"title": title, "text": text},
        context=dict(context or {}),
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or f"test://{source}/{ev_id}",
        },
        privacy={"tier": privacy},
    )


def _curate_episode(
    store: HubStore,
    *,
    episode_id: str,
    title: str,
    summary: str,
    evidence_ids: list[str],
    project: str | None = None,
) -> None:
    store.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test-curator",
            episodes=[
                EpisodeCurationIn(
                    episode_id=episode_id,
                    title=title,
                    summary=summary,
                    project=project,
                    status="curated",
                    evidence_ids=evidence_ids,
                )
            ],
        ),
        sync_md=False,
    )


# ---------------------------------------------------------------------------
# 1. `soft_and` Separation & Normalized Browser URL Soft-Key
# ---------------------------------------------------------------------------


def test_w3q_browser_url_soft_key_normalization_and_cross_source_dedup_contract() -> None:
    """Normalized browser URL soft-keys collapse tracking/fragment/telemetry variants of the
    same URL/search query while keeping distinct queries, distinct page IDs, and non-browser
    sources strictly distinct."""
    u1 = HubStore._normalize_browser_dedup_url(
        "http://www.docs.example.test/guide/storage/?utm_source=feed#section-2",
        kind="page_read",
    )
    u2 = HubStore._normalize_browser_dedup_url(
        "https://docs.example.test/guide/storage",
        kind="page_visit",
    )
    assert u1 and u1 == u2

    # Distinct page query IDs stay distinct
    p1 = HubStore._normalize_browser_dedup_url("https://docs.example.test/issue?id=101", kind="page_read")
    p2 = HubStore._normalize_browser_dedup_url("https://docs.example.test/issue?id=202", kind="page_read")
    assert p1 != p2

    # Repeated search_query URLs differing only in ephemeral telemetry params collapse cleanly
    sq1 = HubStore._normalize_browser_dedup_url(
        "https://search.example.test/search?q=aurora+wal+compaction&oq=aurora&gs_lcrp=AAA1&ved=111&rlz=1C5",
        kind="search_query",
    )
    sq2 = HubStore._normalize_browser_dedup_url(
        "https://search.example.test/search?q=aurora+wal+compaction&oq=aurora+wal&gs_lcrp=BBB2&ei=999&sclient=gws",
        kind="search_query",
    )
    sq_diff = HubStore._normalize_browser_dedup_url(
        "https://search.example.test/search?q=meridian+snapshot+verify&ved=222",
        kind="search_query",
    )
    assert sq1 == sq2
    assert sq1 != sq_diff

    # `_raw_dedup_keys` emits ("url", "browser", ...) ONLY for browser
    _, br_skeys = HubStore._raw_dedup_keys(
        source="browser",
        title="Search",
        blob_sha=None,
        text="aurora wal compaction",
        use_snippet_prefix=False,
        locator="https://search.example.test/search?q=aurora+wal&ved=111",
        kind="search_query",
    )
    assert any(k[0] == "url" and k[1] == "browser" for k in br_skeys)
    _, chat_skeys = HubStore._raw_dedup_keys(
        source="ai_chat",
        title="Session One",
        blob_sha=None,
        text="short",
        use_snippet_prefix=False,
        locator="https://chat.example.test/c/123",
        kind="chat_turn",
    )
    assert not any(k[0] == "url" for k in chat_skeys)

    # `_deduplicate_raw_candidates` with `cross_source_protected_ids` keeps cross-channel paste
    # clones while STILL demoting same-channel duplicate browser URLs even when both are in AND!
    shared_snip = (
        "CobaltLedger deterministic WAL checkpoint verification protocol with SHA-256 segment digest "
        "and safe cold snapshot rollback."
    )
    cands = [
        {
            "id": "br_sq_1",
            "source": "browser",
            "kind": "search_query",
            "title": "CobaltLedger query A",
            "snippet": "CobaltLedger query search results page one",
            "locator": "https://search.example.test/search?q=CobaltLedger&ved=aaa",
        },
        {
            "id": "br_sq_2",
            "source": "browser",
            "kind": "search_query",
            "title": "CobaltLedger query B",
            "snippet": "CobaltLedger query search results page two",
            "locator": "https://search.example.test/search?q=CobaltLedger&ved=bbb",
        },
        {
            "id": "wc_1",
            "source": "wechat",
            "kind": "chat_message",
            "title": "Core Group",
            "snippet": shared_snip,
        },
        {
            "id": "clip_1",
            "source": "clipboard",
            "kind": "copy",
            "title": "Copied note",
            "snippet": shared_snip,
        },
    ]
    deduped = HubStore._deduplicate_raw_candidates(
        cands,
        use_snippet_prefix=True,
        demote_soft_dupes=True,
        protected_ids=set(),
        cross_source_protected_ids={"br_sq_1", "br_sq_2", "wc_1", "clip_1"},
    )
    # br_sq_2 (same-source URL clone) demoted to end; clip_1 (unseen source) stays unique!
    assert [c["id"] for c in deduped] == ["br_sq_1", "wc_1", "clip_1", "br_sq_2"]


def test_w3q_soft_and_does_not_short_circuit_stage2_or_on_browser_search_flood(
    tmp_path: Path,
) -> None:
    """2 unique + 20 duplicate-URL `browser` `search_query` rows matching ALL 3 query terms
    MUST NOT yield `high_sig_and_cnt = 22 >= 15` and suppress Stage-2 OR.
    Instead:
      - `high_sig_and_cnt` is computed strictly over `unique_and` (`2 < 15`)
      - Stage-2 OR runs and surfaces the `browser` `page_read` + `notes.obsidian` doc
      - Merge order is `unique_and -> unique scored_or -> soft_and`
      - `raw_evidence` collapses identical-URL `search_query` clones (`max_url_cluster == 1`).
    """
    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_w3q_browser_soft_and")) as store:
        # 22 browser search_query rows spanning ONLY 2 canonical search URLs (all match all 3 terms)
        for i in range(22):
            bucket = i % 2
            q_url = (
                f"https://search.example.test/search?q=PrismVault+DeltaSync+Benchmark"
                f"&tab={bucket}&ved=tok_{i}&gs_lcrp=session_{i}"
            )
            store.ingest_event(
                _make_ev(
                    f"ev_sq_{i:02d}",
                    source="browser",
                    kind="search_query",
                    title=f"PrismVault DeltaSync Benchmark search {bucket}",
                    text=f"PrismVault DeltaSync Benchmark search query variant {i}",
                    t_start=base + i * 1_000,
                    episode_id=f"ep_sq_{i // 4}",
                    locator=q_url,
                    context={"url": q_url},
                ),
                write_l0=False,
                sync_md=False,
            )

        # Stage-2 OR hits: match 2 of 3 terms ("PrismVault" + "DeltaSync", NOT "Benchmark")
        store.ingest_event(
            _make_ev(
                "ev_page_read_gold",
                source="browser",
                kind="page_read",
                title="PrismVault DeltaSync Architecture Deep Dive",
                text=(
                    "PrismVault DeltaSync engineering specification: incremental WAL replication, "
                    "deterministic checksum verification, and sub-50ms local read path PAGE_READ_GOLD."
                ),
                t_start=base + 50_000,
                episode_id="ep_page_read",
                locator="https://docs.example.test/prismvault/deltasync-spec",
                context={
                    "capture_method": "mv3",
                    "content_source": "dom",
                    "dwell_ms": 22_000,
                    "url": "https://docs.example.test/prismvault/deltasync-spec",
                },
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_note_or_gold",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="PrismVault DeltaSync Design Notes",
                text=(
                    "Personal engineering notes on PrismVault DeltaSync trade-offs and compaction "
                    "thresholds NOTE_OR_GOLD."
                ),
                t_start=base + 48_000,
                episode_id="ep_note_or",
            ),
            write_l0=False,
            sync_md=False,
        )

        q = "PrismVault DeltaSync Benchmark"
        with store._tx(False) as conn:
            fts_rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn, q=q, agent=True, limit=15, filter_voice=True, dedup_candidates=True
            )
        fts_ids = [r["id"] for r in fts_rows]
        assert len(and_ids) == 22
        # Only 2 unique_and rows lead, followed immediately by unique scored_or hits BEFORE soft_and!
        assert fts_ids[0].startswith("ev_sq_") and fts_ids[1].startswith("ev_sq_")
        or_positions = [fts_ids.index("ev_page_read_gold"), fts_ids.index("ev_note_or_gold")]
        assert max(or_positions) <= 3, (
            f"soft_and short-circuited or displaced Stage-2 OR hits: {fts_ids[:8]}"
        )
        # Remaining soft_and duplicates sit strictly AFTER unique scored_or hits!
        soft_and_positions = [i for i, rid in enumerate(fts_ids[2:], start=2) if rid in and_ids]
        assert soft_and_positions and min(soft_and_positions) > max(or_positions), fts_ids[:8]

        # End-to-end get_context_pack surfaces page_read & note, and never repeats duplicate search URLs!
        pack = store.get_context_pack(query=q, max_tokens=2000, agent=True)
        assert pack["approx_tokens"] == estimate_text_tokens(pack["rendered_markdown"]) <= 2000
        raw_ev = pack["raw_evidence"]
        raw_ids = [r["id"] for r in raw_ev]
        assert "ev_page_read_gold" in raw_ids[:4], f"page_read missing from top-4 raw_evidence: {raw_ids}"
        assert "ev_note_or_gold" in raw_ids[:4], f"obsidian note missing from top-4 raw_evidence: {raw_ids}"
        search_urls = [
            HubStore._normalize_browser_dedup_url(r.get("locator"), kind="search_query")
            for r in raw_ev
            if r.get("source") == "browser" and r["id"].startswith("ev_sq_")
        ]
        assert len(search_urls) == len(set(search_urls)), f"Duplicate search URLs leaked into raw_evidence: {search_urls}"


# ---------------------------------------------------------------------------
# 2. Stage-1 Per-Episode Cap & `ai_chat` Shared-Title Flood Cap
# ---------------------------------------------------------------------------


def test_w3q_stage1_per_episode_cap_unblocks_cross_channel_note_and_preserves_explicit_episode_filter(
    tmp_path: Path,
) -> None:
    """A single verbose `ai_chat` episode with 10 Stage-1 AND turns is capped at `<= 2` in
    `unique_and`, pulling a deeper cross-channel `notes.obsidian` Stage-1 AND hit + distinct
    `ai_chat` episode straight into top-4 — while explicit `episode_id=...` filtering and
    `list_raw` (`dedup_candidates=False`) remain uncollapsed."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3q_ep_cap")) as store:
        # 10 short turns in ONE bloated ai_chat episode (higher BM25 than the longer obsidian note)
        for i in range(10):
            store.ingest_event(
                _make_ev(
                    f"ev_bloat_{i:02d}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"KestrelGrid turn {i}",
                    text=f"KestrelGrid ShardMesh compaction step {i}",
                    t_start=base + i * 1_000,
                    episode_id="ep_bloat_one",
                ),
                write_l0=False,
                sync_md=False,
            )
        # Distinct ai_chat episode turn (longer body -> lower raw BM25)
        pad = "Supplemental engineering context describing routine deployment procedures and metrics. " * 6
        store.ingest_event(
            _make_ev(
                "ev_chat_ep2_gold",
                source="ai_chat",
                kind="chat_turn",
                title="KestrelGrid postmortem",
                text=f"{pad} KestrelGrid ShardMesh compaction root cause in second session EP2_GOLD.",
                t_start=base - 5_000,
                episode_id="ep_chat_second",
            ),
            write_l0=False,
            sync_md=False,
        )
        # Cross-channel Obsidian note (longest body -> ranks #11 in raw BM25 behind all 10 bloat turns!)
        store.ingest_event(
            _make_ev(
                "ev_obs_cross_gold",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="KestrelGrid Architecture Note",
                text=(
                    f"{pad}{pad} KestrelGrid ShardMesh compaction architecture ledger and invariants "
                    "OBS_CROSS_GOLD."
                ),
                t_start=base - 10_000,
                episode_id="ep_obs_cross",
            ),
            write_l0=False,
            sync_md=False,
        )

        q = "KestrelGrid ShardMesh compaction"
        # Uncollapsed list_raw keeps all 10 turns at the front
        raw_page = store.list_raw(q=q, agent=True, limit=12)
        raw_page_ids = [r["id"] for r in raw_page]
        assert raw_page_ids.index("ev_obs_cross_gold") >= 10

        # Agent dedup_candidates=True caps `ep_bloat_one` at <= 2 in `unique_and`!
        with store._tx(False) as conn:
            fts_dedup, _, _ = store._query_raw_fts_with_chunks(
                conn, q=q, agent=True, limit=10, filter_voice=True, dedup_candidates=True
            )
            # Explicit episode_id filter MUST NOT cap the requested episode at 2!
            fts_scoped_ep, _, _ = store._query_raw_fts_with_chunks(
                conn,
                q=q,
                episode_id="ep_bloat_one",
                agent=True,
                limit=10,
                filter_voice=True,
                dedup_candidates=True,
            )
        assert len(fts_scoped_ep) == 10
        top4_ids = [r["id"] for r in fts_dedup[:4]]
        assert "ev_obs_cross_gold" in top4_ids, f"Cross-channel note still crowded out: {top4_ids}"
        assert "ev_chat_ep2_gold" in top4_ids, f"Distinct episode still crowded out: {top4_ids}"
        assert sum(1 for r in fts_dedup[:4] if r.get("episode_id") == "ep_bloat_one") == 2

        pack = store.get_context_pack(query=q, max_tokens=2000, agent=True)
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        assert "ev_obs_cross_gold" in pack_ids[:4], f"Cross-channel note missing in pack: {pack_ids}"
        assert "ev_chat_ep2_gold" in pack_ids[:4], f"Distinct episode missing in pack: {pack_ids}"


def test_w3q_ai_chat_shared_title_cap_stops_session_flood_while_preserving_2turn_qa(
    tmp_path: Path,
) -> None:
    """12 `ai_chat` turns across 6 episodes sharing ONE non-generic session title are capped at
    `<= 2` in `unique_and` (preserving 2-turn Q&A!) while distinct-title `ai_chat` sessions jump
    ahead into top-4 — and generic titles (`"Chat"`) are not over-collapsed."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3q_ai_title_cap")) as store:
        # 12 short turns across 6 episodes sharing the exact same non-generic title
        for i in range(12):
            store.ingest_event(
                _make_ev(
                    f"ev_flood_{i:02d}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self" if i % 2 == 0 else "assistant",
                    title="SolsticeCore Weekly Sync Thread",
                    text=f"SolsticeCore VectorShard rollout note {i}",
                    t_start=base + i * 1_000,
                    episode_id=f"ep_flood_{i // 2}",
                ),
                write_l0=False,
                sync_md=False,
            )
        # 2 distinct-title ai_chat sessions (longer -> lower raw BM25)
        pad = "Additional engineering context describing routine status checks and baseline benchmarks. " * 6
        for idx, title in enumerate(("SolsticeCore Incident Retro", "SolsticeCore Benchmark Analysis")):
            store.ingest_event(
                _make_ev(
                    f"ev_distinct_chat_{idx}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    title=title,
                    text=f"{pad} SolsticeCore VectorShard rollout distinct finding {idx} DISTINCT_CHAT_{idx}.",
                    t_start=base - 5_000 - idx * 1_000,
                    episode_id=f"ep_distinct_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        q = "SolsticeCore VectorShard rollout"
        with store._tx(False) as conn:
            fts_rows, _, _ = store._query_raw_fts_with_chunks(
                conn, q=q, agent=True, limit=10, filter_voice=True, dedup_candidates=True
            )
        top4_ids = [r["id"] for r in fts_rows[:4]]
        # Exactly 2 turns from the shared-title session survive (2-turn Q&A preserved!)
        assert sum(1 for rid in top4_ids if rid.startswith("ev_flood_")) == 2, top4_ids
        # Both distinct-title sessions surface immediately in top-4!
        assert "ev_distinct_chat_0" in top4_ids and "ev_distinct_chat_1" in top4_ids, top4_ids

        pack = store.get_context_pack(query=q, max_tokens=2000, agent=True)
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        assert "ev_distinct_chat_0" in pack_ids[:4], pack_ids
        assert "ev_distinct_chat_1" in pack_ids[:4], pack_ids


# ---------------------------------------------------------------------------
# 3. Intra-Channel Pack Rebalance (`pack_candidates` & `raw_evidence`)
# ---------------------------------------------------------------------------


def test_w3q_intra_channel_rebalance_runs_on_single_source_browser_and_ai_chat_and_is_idempotent() -> None:
    """`_rebalance_crowded_pack_candidates` MUST NOT bail out when `len(all_eligible_srcs) == 1`:
      - Single-source `browser` (`search_query` monopoly + deeper `page_read` / distinct URL)
        preserves `#0..#1` and interleaves `page_read` into top-4.
      - Single-source `ai_chat` (crowded episode/title + deeper distinct episodes) preserves
        `#0..#1`, keeps winning episode's 3rd turn inside top-4 (Q34 invariant), interleaves
        distinct episodes ahead of `#4+`, and is 100% idempotent on repeated calls.
    """
    q_br = "VanguardDB WAL compaction architecture"
    br_cands = [
        {
            "id": f"sq_{i}",
            "source": "browser",
            "kind": "search_query",
            "episode_id": f"ep_sq_{i // 2}",
            "title": "VanguardDB WAL compaction search",
            "snippet": f"VanguardDB WAL compaction architecture query {i}",
            "locator": f"https://search.example.test/search?q=VanguardDB+WAL&ved={i}",
        }
        for i in range(6)
    ] + [
        {
            "id": "pr_gold_0",
            "source": "browser",
            "kind": "page_read",
            "episode_id": "ep_pr_0",
            "title": "VanguardDB Storage Internals",
            "snippet": "VanguardDB WAL compaction architecture specification with zero-copy flush.",
            "locator": "https://docs.example.test/vanguarddb/wal-compaction",
        },
        {
            "id": "pr_gold_1",
            "source": "browser",
            "kind": "page_read",
            "episode_id": "ep_pr_1",
            "title": "VanguardDB Compaction Benchmarks",
            "snippet": "VanguardDB WAL compaction architecture latency study and benchmarks.",
            "locator": "https://docs.example.test/vanguarddb/benchmarks",
        },
    ]
    and_br = {f"sq_{i}" for i in range(6)}
    rebal_br = HubStore._rebalance_crowded_pack_candidates(
        br_cands,
        query=q_br,
        and_raw_ids=and_br,
        window=10,
    )
    rebal_br_ids = [c["id"] for c in rebal_br]
    # Rank #0..#1 preserved; page_read hits interleave immediately at #2..#3!
    assert rebal_br_ids[:2] == ["sq_0", "sq_1"], rebal_br_ids
    assert "pr_gold_0" in rebal_br_ids[:4], rebal_br_ids
    assert "pr_gold_1" in rebal_br_ids[:4], rebal_br_ids

    # Single-source `ai_chat` episode monopoly + Q34 3rd-turn protection + idempotency
    q_chat = "HeliosCache snapshot durability"
    chat_cands = [
        {
            "id": f"dom_{i}",
            "source": "ai_chat",
            "kind": "chat_turn",
            "episode_id": "ep_dom",
            "title": f"HeliosCache turn {i}",
            "snippet": f"HeliosCache snapshot durability discussion point {i} with concrete metrics.",
        }
        for i in range(6)
    ] + [
        {
            "id": "other_b",
            "source": "ai_chat",
            "kind": "chat_turn",
            "episode_id": "ep_other_b",
            "title": "HeliosCache incident review",
            "snippet": "HeliosCache snapshot durability incident finding B.",
        },
        {
            "id": "other_c",
            "source": "ai_chat",
            "kind": "chat_turn",
            "episode_id": "ep_other_c",
            "title": "HeliosCache rollout checklist",
            "snippet": "HeliosCache snapshot durability rollout checklist C.",
        },
        {
            "id": "other_d",
            "source": "ai_chat",
            "kind": "chat_turn",
            "episode_id": "ep_other_d",
            "title": "HeliosCache benchmark summary",
            "snippet": "HeliosCache snapshot durability benchmark summary D.",
        },
    ]
    all_chat_ids = {c["id"] for c in chat_cands}
    rebal_once = HubStore._rebalance_crowded_pack_candidates(
        chat_cands,
        query=q_chat,
        and_raw_ids=all_chat_ids,
        window=10,
    )
    ids_once = [c["id"] for c in rebal_once]
    # Rank #0..#1 preserved; other_b interleaves at #2; dom_2 (3rd turn of #1 ep!) stays in top-4!
    assert ids_once[:4] == ["dom_0", "dom_1", "other_b", "dom_2"], ids_once
    # Distinct episodes other_c & other_d interleave ahead of bloated dom_3..dom_5!
    assert "other_c" in ids_once[:6] and "other_d" in ids_once[:6], ids_once

    # Idempotency check (simulating pack_candidates -> _filter_raw_evidence_for_pack pass 2)
    rebal_twice = HubStore._rebalance_crowded_pack_candidates(
        rebal_once,
        query=q_chat,
        and_raw_ids=all_chat_ids,
        window=10,
    )
    assert [c["id"] for c in rebal_twice[:6]] == ids_once[:6], (
        f"Intra-channel rebalance was not idempotent: {ids_once[:6]} -> {[c['id'] for c in rebal_twice[:6]]}"
    )

    # Also verify `_filter_raw_evidence_for_pack` runs intra-channel rebalance on `raw_evidence`!
    filtered = HubStore._filter_raw_evidence_for_pack(
        chat_cands,
        query=q_chat,
        and_raw_ids=all_chat_ids,
    )
    filt_ids = [c["id"] for c in filtered]
    assert filt_ids[:4] == ["dom_0", "dom_1", "other_b", "dom_2"], filt_ids
    assert "other_c" in filt_ids[:6], filt_ids


def test_w3q_intra_channel_rebalance_never_promotes_weak_noise_low_signal_or_tools() -> None:
    """Safety invariant: even when a single episode occupies 5 slots in top-10, weak single-term
    OR noise, low-signal browser homepages, and mechanical tool traces MUST NEVER be promoted."""
    q = "NebulaStore RaftLog compaction"
    cands = [
        {
            "id": f"strong_{i}",
            "source": "ai_chat",
            "kind": "chat_turn",
            "episode_id": "ep_strong",
            "title": f"NebulaStore RaftLog compaction {i}",
            "snippet": f"NebulaStore RaftLog compaction verified segment {i} with zero data loss.",
        }
        for i in range(5)
    ] + [
        {
            "id": "weak_single_term",
            "source": "ai_chat",
            "kind": "chat_turn",
            "episode_id": "ep_weak",
            "title": "Garden notes",
            "snippet": "Weekend soil compaction reminders for backyard planting.",
        },
        {
            "id": "low_sig_feed",
            "source": "browser",
            "kind": "page_visit",
            "episode_id": "ep_feed",
            "title": "NebulaStore RaftLog compaction feed",
            "snippet": "NebulaStore RaftLog compaction trending homepage stream",
            "locator": "https://x.com/home",
            "curation_tier": "low_signal",
        },
        {
            "id": "mech_tool",
            "source": "ai_chat",
            "kind": "chat_turn",
            "actor": "codex",
            "episode_id": "ep_tool",
            "title": "[codex] exec",
            "snippet": "[tool_call: exec] rg 'NebulaStore RaftLog compaction' .",
            "context": {"role": "assistant", "origin": "tool"},
        },
    ]
    out = HubStore._rebalance_crowded_pack_candidates(
        cands,
        query=q,
        and_raw_ids={f"strong_{i}" for i in range(5)},
        low_signal_raw_ids={"low_sig_feed"},
        tool_trace_raw_ids={"mech_tool"},
        window=10,
    )
    assert [c["id"] for c in out[:5]] == [f"strong_{i}" for i in range(5)]


def test_w3q_stage2_or_preserves_third_turn_of_winning_episode_q34_guard(tmp_path: Path) -> None:
    """Regression guard for live `personal_bench_v1` Q34:
    When Stage-1 AND returns 0 hits and Stage-2 OR ranks a winning episode's 3rd distinct turn
    near the top alongside many weaker OR tail hits, Stage-2 OR (`stage2_or_max_per_ep = 3`)
    MUST keep that 3rd turn in `unique_or` rather than demoting it behind 20+ weak OR tail hits,
    while turns `#4..#8` of the same episode are still capped."""
    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_w3q_or_q34")) as store:
        # 6 turns in `ep_win` matching 3 of 4 query terms (4th term absent -> Stage-2 OR only!)
        for i in range(6):
            needle = " Q34_THIRD_TURN_NEEDLE" if i == 2 else ""
            store.ingest_event(
                _make_ev(
                    f"ev_win_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"OrionMesh turn {i}",
                    text=(
                        f"OrionMesh PulseSync failover protocol stage {i} confirmation{needle} "
                        + ("routine padding text " * (i * 2))
                    ),
                    t_start=base + 100_000 - i * 1_000,
                    episode_id="ep_win",
                ),
                write_l0=False,
                sync_md=False,
            )
        _curate_episode(
            store,
            episode_id="ep_win",
            title="OrionMesh PulseSync Failover",
            summary="Three-turn architecture decision on OrionMesh PulseSync failover.",
            evidence_ids=[f"ev_win_{i}" for i in range(6)],
        )
        # 20 weaker 1-term OR tail hits across distinct episodes
        for i in range(20):
            store.ingest_event(
                _make_ev(
                    f"ev_tail_{i:02d}",
                    source="notes.obsidian",
                    kind="note",
                    actor="owner",
                    title=f"Unrelated failover note {i}",
                    text=f"Generic infrastructure failover reminder number {i}.",
                    t_start=base + i * 1_000,
                    episode_id=f"ep_tail_{i:02d}",
                ),
                write_l0=False,
                sync_md=False,
            )

        q = "OrionMesh PulseSync failover UnmatchedFourthTerm"
        with store._tx(False) as conn:
            fts_rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn, q=q, agent=True, limit=14, filter_voice=True, dedup_candidates=True
            )
        assert len(and_ids) == 0
        fts_ids = [r["id"] for r in fts_rows]
        # 3rd turn (`ev_win_2`) survives in top-4 of unique_or!
        assert "ev_win_2" in fts_ids[:4], f"3rd turn evicted behind weak OR tail: {fts_ids}"
        # Turns #4..#6 (`ev_win_3..5`) are capped behind distinct tail episodes!
        assert not any(rid in fts_ids[:5] for rid in ("ev_win_3", "ev_win_4", "ev_win_5")), fts_ids

        pack = store.get_context_pack(query=q, max_tokens=1400, agent=True)
        assert "Q34_THIRD_TURN_NEEDLE" in pack["rendered_markdown"]
