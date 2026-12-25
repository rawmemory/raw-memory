"""Wave 3C Recall Ranking & FTS Root-Cause Fixes (W3C-2, W3C-3, W3C-4).

Covers:
  - W3C-2: Proportional `raw_reserve` in `_search_context_impl` (removes `min(480, ...)` ceiling)
  - W3C-3: Project-scoped `get_context_pack` query-matched prioritization, boilerplate capping,
           assistant drill-down priority, and raw budget protection (`Q16` regression)
  - W3C-4: Single canonical `raw_fts` row per `raw_id` (chunks live in `raw_chunks_fts`),
           legacy multi-row DB compatibility, blob-backed salience resolution, mild per-source
           diversity in unfiltered OR-backfill & `get_context_pack` (`Q27`/`Q34`), and safely
           broadened `voice_recall` intent triggers without false-positive scans.
"""

from __future__ import annotations

from pathlib import Path

from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    DynamicFocusItem,
    MemoryCurationIn,
    ProjectProfileIn,
    RawEventIn,
    UserProfileIn,
    now_ms,
)
from context_hub.store import HubStore
from context_hub.voice_recall import is_voice_recall_query, rank_voice_windows


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = None,
    title: str = "Note",
    text: str = "body",
    t_start: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict | None = None,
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
        context=context or {},
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or f"test://{source}/{ev_id}",
        },
        privacy={"tier": privacy},
    )


# ---------------------------------------------------------------------------
# W3C-2: Remove hard `raw_reserve = min(480, ...)` ceiling in `_search_context_impl`
# ---------------------------------------------------------------------------


def test_w3c2_search_context_large_budget_scales_raw_reserve_beyond_480(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_w3c2")
    try:
        base = now_ms() - 600_000
        raw_ids: list[str] = []
        for i in range(12):
            body = (
                f"HyperionCluster shard-{i:02d} replication topology notes: "
                f"checkpoint cadence, raft lease renewal, and storage verification detail {i}. "
                + ("Additional operational telemetry and benchmark commentary. " * 3)
            )
            ev = _make_ev(
                f"ev_hyp_{i:02d}",
                source="notes.obsidian" if i % 2 == 0 else "ai_chat",
                kind="note" if i % 2 == 0 else "chat_turn",
                project="hyperion",
                title=f"HyperionCluster Architecture Log {i:02d}",
                text=body,
                t_start=base + i * 5_000,
                episode_id=f"ep_hyp_{i:02d}",
            )
            store.ingest_event(ev, write_l0=False, sync_md=False)
            raw_ids.append(f"ev_hyp_{i:02d}")

        # Seed heavy decisions + memories matching the same query so decisions/memories/episodes
        # compete aggressively for budget.
        decisions = [
            DecisionCurationIn(
                project="hyperion",
                topic=f"HyperionCluster Policy {i:02d}",
                statement=(
                    f"HyperionCluster operational decision {i:02d}: keep deterministic WAL sync, "
                    f"bounded snapshot retention, and strict leader-lease fencing across cluster nodes."
                ),
                authority="user_confirmed",
                evidence_ids=[raw_ids[i]],
            )
            for i in range(12)
        ]
        memories = [
            MemoryCurationIn(
                title=f"HyperionCluster Durable Memory {i:02d}",
                body=(
                    f"HyperionCluster durable note {i:02d}: remember cluster rebalance invariants, "
                    f"compaction throttling, and replica verification workflow before cutover."
                ),
                kind="fact",
                project="hyperion",
                evidence_ids=[raw_ids[i]],
            )
            for i in range(10)
        ]
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test-curator",
                decisions=decisions,
                memories=memories,
            ),
            sync_md=False,
        )

        # With max_tokens=8000 and limit=15, raw_reserve scales proportionally (~35% = 2800 tok)
        # instead of being capped at 480 tokens (~2 raw items).
        res = store.search_context("HyperionCluster", limit=15, max_tokens=8000, agent=True)
        assert len(res["raw_matches"]) >= 6, (
            f"Expected >=6 raw hits under max_tokens=8000, got {len(res['raw_matches'])}"
        )
        assert res["approx_tokens"] <= 8000

        # Decisions alone (when memories & episodes are absent or filtered out) also respect ep_budget.
        res_small = store.search_context("HyperionCluster", limit=15, max_tokens=3000, agent=True)
        assert len(res_small["raw_matches"]) >= 3
        assert res_small["approx_tokens"] <= 3000
    finally:
        store.close()


# ---------------------------------------------------------------------------
# W3C-3: Project-scoped `get_context_pack` relevance, boilerplate cap & raw budget (`Q16`)
# ---------------------------------------------------------------------------


def test_w3c3_project_scoped_pack_caps_boilerplate_and_recalls_gold_assistant_turn(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path / "hub_w3c3")
    try:
        now = now_ms()
        store.upsert_user_profile(
            UserProfileIn(
                static_traits=["Local-first storage engineer", "Prefers reproducible benchmarks"],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="Stabilize retrieval ranking for proj-q16",
                        project="proj-q16",
                        expires_at=now + 86_400_000,
                    )
                ],
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="proj-q16",
                display_name="Project Q16",
                summary="Tiered local memory and archive indexing engine.",
            )
        )

        # 10 alphabetically-leading boilerplate decisions + 5 boilerplate memories
        seed_ev = store.ingest_event(
            _make_ev(
                "ev_q16_seed",
                source="notes.manual",
                kind="note",
                project="proj-q16",
                title="Project Setup",
                text="Baseline project setup log for proj-q16.",
                t_start=now - 500_000,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        boilerplate_decs = [
            DecisionCurationIn(
                project="proj-q16",
                topic=f"aa-boilerplate-policy-{i:02d}",
                statement=(
                    f"Standard project governance boilerplate rule {i:02d}: keep formatting "
                    f"consistent across modules, tag pull requests, and log release notes."
                ),
                authority="user_confirmed",
                evidence_ids=[seed_ev],
            )
            for i in range(10)
        ]
        # 1 query-matched decision sorting LAST alphabetically ("zz-...")
        matched_dec = DecisionCurationIn(
            project="proj-q16",
            topic="zz-cold-archive-retention",
            statement="冷热日志归档默认保留 30 天热索引，冷归档写入不可变分片目录。",
            authority="user_confirmed",
            evidence_ids=[seed_ev],
        )
        boilerplate_mems = [
            MemoryCurationIn(
                title=f"AA Boilerplate Memory {i:02d}",
                body=f"Routine project convention memo {i:02d} unrelated to archive tiering.",
                kind="fact",
                project="proj-q16",
                evidence_ids=[seed_ev],
            )
            for i in range(5)
        ]
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test-curator",
                decisions=[*boilerplate_decs, matched_dec],
                memories=boilerplate_mems,
            ),
            sync_md=False,
        )

        # Seed 3 high-salience user/note turns + 1 gold assistant turn (all matching query tokens)
        for i in range(3):
            store.ingest_event(
                _make_ev(
                    f"ev_q16_user_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    project="proj-q16",
                    title=f"User question {i} about 分层存储方案处理冷热日志归档",
                    text=(
                        f"讨论轮次 {i}：请给一个分层存储方案处理冷热日志归档的落地建议，"
                        "特别是分层存储方案处理冷热日志归档时如何控制磁盘成本与查询延迟？"
                    ),
                    t_start=now - 200_000 + i * 10_000,
                    episode_id=f"ep_q16_u_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        gold_asst_id = store.ingest_event(
            _make_ev(
                "ev_q16_gold_asst",
                source="ai_chat",
                kind="chat_turn",
                actor="assistant",
                project="proj-q16",
                title="Assistant recommendation on 分层存储方案处理冷热日志归档",
                text=(
                    "针对分层存储方案处理冷热日志归档，建议采用三级分层：热层使用 SQLite WAL 保留 30 天索引，"
                    "温层使用按内容哈希命名的 Zstd 压缩 Blob，冷层采用月度 Parquet 归档并附带 SHA-256 校验清单。"
                ),
                t_start=now - 150_000,
                episode_id="ep_q16_asst",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        # 1. Assistant recall drill-down query under compact 1200-token budget (`Q16` scenario)
        q_asst = "你之前建议用什么分层存储方案处理冷热日志归档？"
        pack = store.get_context_pack(
            query=q_asst,
            project="proj-q16",
            max_tokens=1200,
            agent=True,
        )
        assert pack["approx_tokens"] <= 1200
        raw_ids = [r["id"] for r in pack["raw_evidence"]]
        assert gold_asst_id in raw_ids, f"Gold assistant turn evicted from pack raw_evidence: {raw_ids}"
        assert raw_ids[0] == gold_asst_id, f"Expected gold assistant turn ranked first, got: {raw_ids}"
        assert len(pack["raw_evidence"]) >= 3, (
            f"Project-scoped raw_evidence starved to {len(pack['raw_evidence'])} slot(s)"
        )
        assert "Zstd" in pack["rendered_markdown"]
        # Query-matched decision ("zz-cold-archive-retention") is prioritized over "aa-boilerplate-*"
        dec_topics = [d["topic"] for d in pack["active_decisions"]]
        assert dec_topics and dec_topics[0] == "zz-cold-archive-retention"
        # Unmatched boilerplate decisions are strictly capped (never flooding 5+ items!)
        unmatched_decs = [t for t in dec_topics if t.startswith("aa-boilerplate-")]
        assert len(unmatched_decs) <= 2

        # 2. Non-assistant project-scoped query with high-salience raw hits also gets >=2 raw slots
        pack_non_asst = store.get_context_pack(
            query="分层存储方案处理冷热日志归档",
            project="proj-q16",
            max_tokens=1200,
            agent=True,
        )
        assert pack_non_asst["approx_tokens"] <= 1200
        assert len(pack_non_asst["raw_evidence"]) >= 2
        assert pack_non_asst["active_decisions"][0]["topic"] == "zz-cold-archive-retention"

        # 3. Prompt-cache stability for two unrelated no-raw project queries stays byte-identical
        p_cache_1 = store.get_context_pack(
            query="completely unrelated nonexistent token alpha",
            project="proj-q16",
            max_tokens=2500,
            agent=True,
        )
        p_cache_2 = store.get_context_pack(
            query="completely unrelated nonexistent token beta",
            project="proj-q16",
            max_tokens=2500,
            agent=True,
        )
        assert p_cache_1["stable_prefix_markdown"] == p_cache_2["stable_prefix_markdown"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# W3C-4A: Single canonical `raw_fts` row + N `raw_chunks_fts` rows & legacy compat
# ---------------------------------------------------------------------------


def test_w3c4_chunked_25kb_doc_indexes_1_raw_fts_row_and_n_chunks_fts_rows(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_w3c4_fts")
    try:
        now = now_ms()
        # Construct a >25 KB Obsidian note with distinct terms in head & deep tail
        head = "# 跨端记忆检索深度调研\n核心架构代号 SolsticeArchA 用于桌面端事件汇总。\n\n"
        filler = "常规背景段落：描述本地存储索引结构、增量同步机制与常规性能监控指标。\n\n" * 680
        tail = "\n## 尾部关键发现\n深层结论代号 MeridianTailB 指出单行文档索引可彻底消除槽位膨胀。\n"
        body_25kb = head + filler + tail
        assert len(body_25kb.encode("utf-8")) > 25_000
        assert len(body_25kb) > INLINE_BODY_LIMIT

        ev_id = store.ingest_event(
            _make_ev(
                "ev_obs_25kb",
                source="notes.obsidian",
                kind="note",
                project="research-kb",
                title="跨端记忆检索深度调研",
                text=body_25kb,
                t_start=now - 10_000,
            )
        )["event"]["id"]

        # Verify 1 canonical row in `raw_fts` + N chunk rows in `raw_chunks_fts` + exact rowid tracking
        with store._tx(False) as conn:
            fts_cnt = conn.execute(
                "SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (ev_id,)
            ).fetchone()[0]
            fts_tracked = conn.execute(
                "SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                (ev_id,),
            ).fetchone()[0]
            chunks_cnt = conn.execute(
                "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_id,)
            ).fetchone()[0]
            chunks_tracked = conn.execute(
                "SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_chunks_fts'",
                (ev_id,),
            ).fetchone()[0]
        assert fts_cnt == 1, f"Expected 1 canonical raw_fts row, got {fts_cnt}"
        assert fts_tracked == 1
        assert chunks_cnt >= 20, f"Expected >=20 raw_chunks_fts rows for 25KB doc, got {chunks_cnt}"
        assert chunks_tracked == chunks_cnt

        # Cross-section AND query (term in head + term at char >20k) hits cleanly via canonical raw_fts!
        hits_and = store.list_raw(q="SolsticeArchA MeridianTailB", agent=True)
        assert [h["id"] for h in hits_and] == [ev_id]

        # Local-only 25KB doc: 1 raw_fts row, 0 raw_chunks_fts rows, owner-searchable past char 10k,
        # strictly hidden from agent=True.
        priv_body = (
            "私有文档开头摘要。\n\n"
            + ("常规私人记录段落，无特殊检索词。\n\n" * 680)
            + "绝密尾段标记 ObsidianVaultSecretC99。\n"
        )
        priv_id = store.ingest_event(
            _make_ev(
                "ev_obs_priv_25kb",
                source="notes.obsidian",
                kind="note",
                project="research-kb",
                title="私有长文",
                text=priv_body,
                t_start=now - 5_000,
                privacy="local_only",
            )
        )["event"]["id"]
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (priv_id,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (priv_id,)).fetchone()[0] == 0
        assert store.list_raw(q="ObsidianVaultSecretC99", agent=True) == []
        assert [h["id"] for h in store.list_raw(q="ObsidianVaultSecretC99", agent=False)] == [priv_id]

        # L0 rebuild keeps exactly 1 raw_fts row + N raw_chunks_fts rows for shareable 25KB doc
        store.rebuild_from_l0()
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (ev_id,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (ev_id,)).fetchone()[0] == chunks_cnt
            assert conn.execute("SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (priv_id,)).fetchone()[0] == 0

        # Simulate legacy multi-row `raw_fts` DB without `raw_fts_rowids`: search dedups cleanly
        # and delete scrubs every legacy row with zero orphans.
        legacy_id = store.ingest_event(
            _make_ev(
                "ev_legacy_multi",
                source="notes.obsidian",
                kind="note",
                project="research-kb",
                title="Legacy Multi Row",
                text="LegacyMultiTokenZ1 alpha beta",
                t_start=now - 1_000,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        with store._tx(True) as conn:
            for k in range(4):
                conn.execute(
                    "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                    (legacy_id, f"legacymultitokenz1 dup{k}"),
                )
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=?", (legacy_id,))
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (legacy_id,)).fetchone()[0] == 5

        deduped = store.list_raw(q="LegacyMultiTokenZ1", agent=True)
        assert [h["id"] for h in deduped] == [legacy_id]

        store.delete_raw(legacy_id)
        with store._tx(False) as conn:
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (legacy_id,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM raw_fts_rowids WHERE raw_id=?", (legacy_id,)).fetchone()[0] == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# W3C-4B & W3C-4C: Source diversity under 50 `ai_chat` distractors vs 2 Obsidian hits
#                  + blob-backed salience resolution without chunk hints (`Q27` / `Q34`)
# ---------------------------------------------------------------------------


def test_w3c4_source_diversity_prevents_50_ai_chat_distractors_crowding_out_obsidian_hits(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path / "hub_w3c4_div")
    try:
        base = now_ms() - 900_000
        # 50 short `ai_chat` turns that all strongly match partial OR query terms ("AuroraSync", "DeltaPipeline")
        # so short-doc BM25 strongly favors `ai_chat`.
        for i in range(50):
            store.ingest_event(
                _make_ev(
                    f"ev_chat_dist_{i:02d}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    title=f"AuroraSync DeltaPipeline chat {i:02d}",
                    text=f"AuroraSync DeltaPipeline AuroraSync DeltaPipeline quick chat mention {i:02d}.",
                    t_start=base + i * 1000,
                    episode_id=f"ep_chat_d_{i:02d}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # 2 long 25 KB `notes.obsidian` docs with query terms buried deep past the 512-char head
        filler = "常规产品调研背景记录与通用基础设施说明，无特殊检索词。\n\n" * 620
        obs_ids: list[str] = []
        for idx, extra in enumerate(("ZenithProtocol", "QuartzBridge")):
            obs_text = (
                f"# 长篇专题笔记 {idx}\n开头摘要与常规目录说明。\n\n"
                + filler
                + f"\n## 关键结论\nAuroraSync 与 DeltaPipeline 联动 {extra} 完成多端同步架构。\n"
            )
            assert len(obs_text.encode("utf-8")) > 25_000
            oid = store.ingest_event(
                _make_ev(
                    f"ev_obs_gold_{idx}",
                    source="notes.obsidian",
                    kind="note",
                    actor="self",
                    title=f"长篇架构专题笔记 {idx}",
                    text=obs_text,
                    t_start=base - 10_000 - idx * 1000,
                    episode_id=f"ep_obs_g_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )["event"]["id"]
            obs_ids.append(oid)

        # Compact L1 index so Obsidian rows have only a 512-char `body_text` head (blob-backed)
        store.compact_l1_index(dry_run=False, vacuum=False)
        for oid in obs_ids:
            assert len(store.get_raw(oid, agent=False)["body_text"]) == 512

        # Unfiltered multi-concept OR query (none of the docs contains all 5 terms -> Stage 2 OR)
        q = "AuroraSync DeltaPipeline ZenithProtocol QuartzBridge UnmatchedAnchorToken"
        raw_top = store.list_raw(q=q, agent=True, limit=10)
        top4_ids = [r["id"] for r in raw_top[:4]]
        top4_sources = [r["source"] for r in raw_top[:4]]
        assert any(oid in top4_ids for oid in obs_ids), (
            f"Expected Obsidian hit in top-4 under 50 ai_chat distractors, got {top4_ids} ({top4_sources})"
        )
        assert top4_sources.count("ai_chat") <= 2, (
            f"Expected mild per-source cap (<=2 ai_chat in top-4), got {top4_sources}"
        )

        # Full `get_context_pack` under compact 1200-token budget also surfaces Obsidian hit(s)
        # with exact deep blob offsets!
        pack = store.get_context_pack(query=q, max_tokens=1200, agent=True)
        assert pack["approx_tokens"] <= 1200
        pack_raw_ids = [r["id"] for r in pack["raw_evidence"]]
        pack_sources = [r["source"] for r in pack["raw_evidence"]]
        assert any(oid in pack_raw_ids for oid in obs_ids), (
            f"Obsidian gold hit crowded out of get_context_pack raw_evidence: {pack_raw_ids} ({pack_sources})"
        )
        obs_in_pack = [r for r in pack["raw_evidence"] if r["id"] in obs_ids]
        assert any(r["offset"] > 512 for r in obs_in_pack)
    finally:
        store.close()


def test_w3c4_source_diversity_never_promotes_weak_or_low_signal_distractor(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_w3c4_guard")
    try:
        base = now_ms() - 300_000
        # 4 strong `ai_chat` hits matching 3 of 4 query terms
        for i in range(4):
            store.ingest_event(
                _make_ev(
                    f"ev_strong_chat_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"Strong Chat {i}",
                    text=f"KestrelEngine NimbusRouter CobaltCache strong technical analysis {i}.",
                    t_start=base + i * 1000,
                    episode_id=f"ep_sc_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )
        # 1 weak Obsidian note matching only 1 of 4 terms (salience ratio 1/3 = 0.33 < 0.65)
        store.ingest_event(
            _make_ev(
                "ev_weak_obs",
                source="notes.obsidian",
                kind="note",
                title="Unrelated Passing Mention",
                text="Brief passing note mentioning KestrelEngine once and nothing else.",
                t_start=base + 10_000,
                episode_id="ep_weak_obs",
            ),
            write_l0=False,
            sync_md=False,
        )

        q = "KestrelEngine NimbusRouter CobaltCache MissingFourthTerm"
        top4 = store.list_raw(q=q, agent=True, limit=4)
        top4_ids = [r["id"] for r in top4]
        assert "ev_weak_obs" not in top4_ids
        assert all(rid.startswith("ev_strong_chat_") for rid in top4_ids)
    finally:
        store.close()


def test_w3c4_blob_backed_salience_scores_full_body_without_chunk_hint(tmp_path: Path) -> None:
    store = HubStore(tmp_path / "hub_w3c4_blob_sal")
    try:
        base = now_ms() - 300_000
        filler = "Generic neutral filler text without any target terms at all. " * 90

        # Doc A: matches only 1 term right inside the first 512-char head
        doc_a = "Only CobaltBeam appears in this opening header.\n\n" + filler
        # Doc B: 512-char head has ZERO query terms, but deep body past char 3000 has 3 query terms!
        doc_b = (
            "Completely neutral opening preamble without keywords.\n\n"
            + filler
            + "\nDeep conclusion: CobaltBeam integrates VelvetIndex and AmberLedger together.\n"
        )
        assert len(doc_a) > INLINE_BODY_LIMIT and len(doc_b) > INLINE_BODY_LIMIT

        id_a = store.ingest_event(
            _make_ev(
                "ev_blob_a",
                source="notes.obsidian",
                kind="note",
                title="Note A",
                text=doc_a,
                t_start=base + 5000,
                episode_id="ep_ba",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        id_b = store.ingest_event(
            _make_ev(
                "ev_blob_b",
                source="notes.obsidian",
                kind="note",
                title="Note B",
                text=doc_b,
                t_start=base + 1000,
                episode_id="ep_bb",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        # Compact so both rows only keep 512-char inline `body_text` + full blob,
        # then wipe `raw_chunks_fts` so neither row has a `best_chunk_by_raw` hint!
        store.compact_l1_index(dry_run=False, vacuum=False)
        with store._tx(True) as conn:
            conn.execute("DELETE FROM raw_chunks_fts")
            conn.execute("DELETE FROM raw_fts_rowids WHERE tbl='raw_chunks_fts'")

        assert len(store.get_raw(id_b, agent=False)["body_text"]) == 512
        assert "VelvetIndex" not in store.get_raw(id_b, agent=False)["body_text"]

        # Stage 2 OR query: Doc B (3 deep terms in blob) MUST outrank Doc A (1 head term)!
        hits = store.list_raw(
            q="CobaltBeam VelvetIndex AmberLedger UnmatchedTermQ",
            agent=True,
            limit=5,
        )
        ids = [h["id"] for h in hits]
        assert ids[:2] == [id_b, id_a], f"Expected deep-blob Doc B ahead of head-only Doc A, got {ids}"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# W3C-4D: Broadened `voice_recall.py` recall intent triggers + false-positive guards
# ---------------------------------------------------------------------------


def test_w3c4_voice_recall_broadened_triggers_and_false_positive_guards(tmp_path: Path) -> None:
    # 1. Broadened positive triggers (CN >3-char gap, 口述/语音备忘录/回顾, EN audio recording/transcript)
    positives = [
        "之前录音里提到的量子引擎和星河计划",
        "我上周在车上录的那段关于定价策略的语音说了什么",
        "之前口述过关于开源许可和商业化的想法",
        "那段语音备忘录里提到过什么核心结论",
        "回顾一下上周会议录音关于部署架构的讨论",
        "In my voice notes, when did we discuss cobalt and topaz?",
        "What did I mention in my earlier audio recording about pricing and latency?",
        "Check our recent voice transcript for the deployment timeline",
        "In that recorded meeting from Tuesday, what did we decide about caching?",
    ]
    for q in positives:
        assert is_voice_recall_query(q) is True, f"Expected voice recall trigger for: {q!r}"

    # 2. Strict false-positive guards (how-to / software / non-voice queries)
    negatives = [
        "How to record cobalt and topaz audio?",
        "How to transcribe audio with Whisper in Python",
        "best recording software for macOS noise reduction",
        "帮我找一个好用的录音软件做降噪",
        "怎么提升语音识别准确率",
        "Obsidian 笔记里关于 Agent 架构的调研",
        "ffmpeg audio codec settings for voice",
    ]
    for q in negatives:
        assert is_voice_recall_query(q) is False, f"Unexpected false-positive trigger for: {q!r}"

    # 3. End-to-end voice window retrieval using broadened triggers (still enforcing privacy/visibility!)
    store = HubStore(tmp_path / "hub_w3c4_voice")
    try:
        now = now_ms()
        ev_share = store.ingest_event(
            _make_ev(
                "ev_v_share",
                source="voice",
                kind="transcript_segment",
                actor="self",
                project="proj-v",
                title="Voice Memo",
                text="关于开源许可和商业化的核心想法：核心引擎保持 Apache 2.0，企业合规插件单独收费。",
                t_start=now - 120_000,
                privacy="shareable",
                context={"session_id": "vs1"},
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        ev_en = store.ingest_event(
            _make_ev(
                "ev_v_en",
                source="voice",
                kind="transcript_segment",
                actor="self",
                project="proj-v",
                title="Audio Recording",
                text="Our pricing tiers should keep latency under fifty milliseconds on local SQLite.",
                t_start=now - 60_000,
                privacy="shareable",
                context={"session_id": "vs2"},
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        ev_priv = store.ingest_event(
            _make_ev(
                "ev_v_priv",
                source="voice",
                kind="transcript_segment",
                actor="self",
                project="proj-v",
                title="Private Voice",
                text="开源许可和商业化私人备注 pricing latency secret.",
                t_start=now - 30_000,
                privacy="local_only",
                context={"session_id": "vs3"},
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        with store._tx(False) as conn:
            cn_hits = rank_voice_windows(
                conn,
                "我上周在车上录的那段关于开源许可和商业化的语音说了什么",
                project="proj-v",
                blobs=store.blobs,
            )
            en_hits = rank_voice_windows(
                conn,
                "What did I mention in my earlier audio recording about pricing and latency?",
                project="proj-v",
                blobs=store.blobs,
            )
            neg_hits = rank_voice_windows(
                conn,
                "帮我找一个好用的录音软件处理开源许可和商业化",
                project="proj-v",
                blobs=store.blobs,
            )
        assert ev_share in cn_hits
        assert ev_priv not in cn_hits
        assert ev_en in en_hits
        assert ev_priv not in en_hits
        assert neg_hits == []
    finally:
        store.close()
