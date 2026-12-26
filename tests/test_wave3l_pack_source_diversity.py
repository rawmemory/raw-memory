"""Wave 3L-2 regression suite: Post-FTS same-source crowding & cross-channel diversity
in `_search_context_impl()`, `_diversify_pack_raw_by_source()`, and `get_context_pack()`.

Covers:
  1. Exact `#354` `V2-14` crowding reproduction: 12 `wechat` hits (including near-duplicate
     chat echoes and dominant episode) + 1 high-relevance `clipboard` hit + 1 `browser` hit ->
     rank `#0/#1` stay undisturbed, primary rank `#2` stays in top-4, and `clipboard` +
     `browser` survive into top-5 `raw_evidence` instead of being crowded out to `#12`.
  2. Symmetric `episode -> raw` RRF decay preventing a single dominant episode's tail turns
     from leapfrogging higher-FTS-ranked hits from other channels (`V2-14`) or other threads
     in the same channel (`V2-05`/`V2-06` `ai_chat`, `V2-09` `wechat`).
  3. Safety invariant: single-source focused query (`notes.obsidian` thread + weak single-term
     `clipboard` OR noise + low-signal feed + mechanical tool trace) NEVER promotes weak noise.
  4. Safety invariant: explicit `sources=["wechat"]` filter is completely unaffected, and
     `search_context(..., limit=N)` strictly honors `len(raw_matches) <= N`.
  5. Direct unit invariants on `_diversify_pack_raw_by_source`,
     `_rebalance_crowded_pack_candidates`, and `_snippet_near_dup_shingles`.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

from context_hub.markdown_sync import estimate_text_tokens
from context_hub.models import CurationBatchIn, EpisodeCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore, extract_query_centered_snippet


def _make_ev(
    ev_id: str,
    *,
    source: str = "wechat",
    kind: str = "chat_message",
    actor: str = "self",
    project: str | None = None,
    title: str = "Chat",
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
# 1. Exact #354 V2-14 Crowding Reproduction (12 wechat + 1 clipboard + 1 browser)
# ---------------------------------------------------------------------------


def test_w3l_crowding_12_wechat_plus_clipboard_and_browser_preserves_rank01_and_surfaces_clipboard_in_top5(
    tmp_path: Path,
) -> None:
    """12 `wechat` hits (including near-duplicate messages in a dominant curated episode) +
    1 high-relevance `clipboard` hit + 1 `browser` hit:
      - Rank `#0/#1` stay undisturbed (`wechat` top-2 winners).
      - Primary rank `#2` stays inside top-4 (Wave 3F invariant).
      - `clipboard` AND `browser` survive into top-5 `raw_evidence` & top-5 `pack_candidates`
        (both on Stage-1 AND crowding and Stage-2 OR + cross-channel paste-clone crowding!).
    """
    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_w3l_crowd")) as store:
        # --- Scenario A: Stage-1 AND crowding (all 14 events match ALL query terms!) ---
        # 12 short wechat messages (8 distinct + 4 near-duplicate echoes) in one dominant episode.
        # Shorter bodies give wechat better raw BM25 than the slightly richer clipboard/browser hits.
        echo_core = (
            "关于青岚星图冷热分层同步协议的灰度发布窗口，已经确认本周五晚上十点统一切流并保留全量回滚快照。"
        )
        wechat_msgs = [
            f"青岚星图 灰度发布 切流方案第一轮确认：{echo_core}",
            "青岚星图 灰度发布 切流方案第二轮核对：客户端本地索引保持只读快照，禁止在高峰期触发压缩。",
            f"转发确认：青岚星图 灰度发布 切流方案第一轮确认：{echo_core}",  # near-dup of #0
            "青岚星图 灰度发布 切流方案压测指标：单机延迟 p95 稳定在 180ms，内存峰值下降四成。",
            f"Bob回复收到：青岚星图 灰度发布 切流方案第一轮确认：{echo_core}",  # near-dup of #0
            "青岚星图 灰度发布 切流方案监控告警：新增 WAL 体积阈值检查，超过 64MB 自动降频写入。",
            f"群内再次同步：青岚星图 灰度发布 切流方案第一轮确认：{echo_core}",  # near-dup of #0
            "青岚星图 灰度发布 切流方案客户端兼容：旧版桌面端跳过增量回放，等待升级后重建视图。",
            f"已阅归档：青岚星图 灰度发布 切流方案第一轮确认：{echo_core}",  # near-dup of #0
            "青岚星图 灰度发布 切流方案值班排期：周末两天安排双人轮值盯紧错误日志和崩溃率。",
            "青岚星图 灰度发布 切流方案回滚演练：实测从冷快照恢复耗时不足十五秒且数据零丢失。",
            "青岚星图 灰度发布 切流方案最终清单：上线前核对版本号、签名证书以及端侧灰度白名单。",
        ]
        for i, body in enumerate(wechat_msgs):
            store.ingest_event(
                _make_ev(
                    f"ev_wc_{i:02d}",
                    source="wechat",
                    kind="chat_message",
                    actor=f"member_{i % 4}",
                    title="星图核心发布群",
                    text=body,
                    t_start=base + i * 2_000,
                    episode_id="ep_wc_crowd",
                ),
                write_l0=False,
                sync_md=False,
            )
        _curate_episode(
            store,
            episode_id="ep_wc_crowd",
            title="青岚星图 灰度发布 切流方案群聊",
            summary="核心发布群围绕青岚星图灰度发布与切流方案展开十二轮详细讨论并敲定上线清单。",
            evidence_ids=[f"ev_wc_{i:02d}" for i in range(12)],
        )

        # 1 high-relevance clipboard copy (longer neutral context so raw BM25 ranks it behind wechat)
        pad_clip = "日常临时剪贴板记录归档备注，包含会议编号、负责人列表与常规发布流程说明段落。" * 3
        store.ingest_event(
            _make_ev(
                "ev_clip_gold",
                source="clipboard",
                kind="copy",
                actor="self",
                title="剪贴板复制：青岚星图切流命令",
                text=(
                    f"{pad_clip} 复制保存的青岚星图 灰度发布 切流方案核对命令："
                    "CLIP_NEEDLE_CUTOVER_CMD --verify-checksum --drain-wal。"
                ),
                t_start=base - 5_000,
                episode_id="ep_clip_single",
            ),
            write_l0=False,
            sync_md=False,
        )

        # 1 high-relevance full-body browser page_read (also longer so raw BM25 ranks behind wechat)
        pad_br = "技术文档页面导航目录与通用部署架构说明，列举常规配置参数与版本变更历史。" * 3
        store.ingest_event(
            _make_ev(
                "ev_browser_gold",
                source="browser",
                kind="page_read",
                actor="self",
                title="青岚星图灰度发布切流方案文档",
                text=(
                    f"{pad_br} 官方指南：青岚星图 灰度发布 切流方案最佳实践包含分阶段放量与自动回滚门禁 "
                    "BROWSER_NEEDLE_RUNBOOK。"
                ),
                t_start=base - 10_000,
                episode_id="ep_browser_single",
                locator="https://docs.example.test/qinglan/cutover",
                context={
                    "capture_method": "mv3",
                    "content_source": "dom",
                    "dwell_ms": 18_000,
                    "url": "https://docs.example.test/qinglan/cutover",
                },
            ),
            write_l0=False,
            sync_md=False,
        )

        q_and = "青岚星图 灰度发布 切流方案"
        searched, meta = store._search_context_impl(q_and, agent=True, limit=15)
        cand_ids = [c["id"] for c in meta["pack_candidates"]]
        top10_srcs = [c["source"] for c in meta["pack_candidates"][:10]]
        # Rank #0 and #1 stay undisturbed on winning wechat turns
        assert meta["pack_candidates"][0]["source"] == "wechat"
        assert meta["pack_candidates"][1]["source"] == "wechat"
        # Clipboard & browser are NOT buried at #12+ or crowded out by 9-10 wechat rows!
        assert "ev_clip_gold" in cand_ids[:5], f"clipboard crowded out of top-5 cands: {cand_ids}"
        assert "ev_browser_gold" in cand_ids[:5], f"browser crowded out of top-5 cands: {cand_ids}"
        assert top10_srcs.count("wechat") <= 8, f"wechat still monopolized top10: {top10_srcs}"

        # End-to-end get_context_pack: rank #0/#1 stay wechat, clipboard & browser survive in top-5!
        pack = store.get_context_pack(query=q_and, max_tokens=2000, agent=True)
        assert pack["approx_tokens"] == estimate_text_tokens(pack["rendered_markdown"]) <= 2000
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        pack_srcs = [r["source"] for r in pack["raw_evidence"]]
        assert pack_srcs[:2] == ["wechat", "wechat"], f"Rank #0/#1 displaced: {pack_srcs}"
        assert "ev_clip_gold" in pack_ids[:5], f"clipboard missing from top-5 raw_evidence: {pack_ids}"
        assert "ev_browser_gold" in pack_ids[:5], f"browser missing from top-5 raw_evidence: {pack_ids}"
        assert pack_srcs[:5].count("wechat") <= 3, f"wechat took >=4/5 of raw_evidence: {pack_srcs}"

        # Also verify compact 1400-token pack surfaces clipboard cleanly
        pack_compact = store.get_context_pack(query=q_and, max_tokens=1400, agent=True)
        assert (
            pack_compact["approx_tokens"]
            == estimate_text_tokens(pack_compact["rendered_markdown"])
            <= 1400
        )
        assert "ev_clip_gold" in [r["id"] for r in pack_compact["raw_evidence"][:5]]

        # --- Scenario B: Stage-2 OR crowding + cross-channel paste clone (same snip120!) ---
        # All 10 wechat turns match ALL 3 present query terms (`CobaltBridge`, `MeridianSync`,
        # `checklist`) and rank ahead of clipboard/browser in FTS (shorter bodies + newer timestamps),
        # while `ev_paste_clip` shares the exact same 120-char snippet prefix as `ev_paste_wc_00`!
        shared_paste = (
            "CobaltBridge MeridianSync checklist: verify SHA-256 ledger checksum, "
            "drain WAL checkpoint before switchover, and confirm zero data loss across nodes."
        )
        for i in range(10):
            body = (
                shared_paste
                if i == 0
                else (
                    f"CobaltBridge MeridianSync checklist update {i}: "
                    f"staging node {i} passed latency threshold and probe {i * 13}."
                )
            )
            store.ingest_event(
                _make_ev(
                    f"ev_paste_wc_{i:02d}",
                    source="wechat",
                    kind="chat_message",
                    actor=f"peer_{i % 3}",
                    title=f"CobaltBridge MeridianSync checklist {i}",
                    text=body,
                    t_start=base + 110_000 + i * 1_000,
                    episode_id="ep_paste_wc",
                ),
                write_l0=False,
                sync_md=False,
            )
        _curate_episode(
            store,
            episode_id="ep_paste_wc",
            title="CobaltBridge MeridianSync checklist ops",
            summary="WeChat discussion around CobaltBridge MeridianSync checklist.",
            evidence_ids=[f"ev_paste_wc_{i:02d}" for i in range(10)],
        )
        store.ingest_event(
            _make_ev(
                "ev_paste_clip",
                source="clipboard",
                kind="copy",
                actor="self",
                title="Copied note",
                text=shared_paste + (" Routine operational footer detail and metadata line." * 4),
                t_start=base + 99_000,
                episode_id="ep_paste_clip",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_paste_browser",
                source="browser",
                kind="page_read",
                actor="self",
                title="Runbook Page",
                text=(
                    "Official documentation for CobaltBridge MeridianSync checklist "
                    "covering WAL checkpointing and rollback safeguards. "
                    + ("Routine reference appendix covering general cluster settings." * 4)
                ),
                t_start=base + 98_000,
                episode_id="ep_paste_browser",
                locator="https://docs.example.test/cobaltbridge/runbook",
                context={
                    "capture_method": "mv3",
                    "content_source": "dom",
                    "dwell_ms": 15_000,
                    "url": "https://docs.example.test/cobaltbridge/runbook",
                },
            ),
            write_l0=False,
            sync_md=False,
        )

        # Absent fourth term forces Stage-2 OR-backfill (0 AND hits)
        q_or_paste = "CobaltBridge MeridianSync checklist UnmatchedFourthAnchor"
        pack_or = store.get_context_pack(query=q_or_paste, max_tokens=2000, agent=True)
        assert pack_or["approx_tokens"] <= 2000
        or_ids = [r["id"] for r in pack_or["raw_evidence"]]
        or_srcs = [r["source"] for r in pack_or["raw_evidence"]]
        assert or_srcs[:2] == ["wechat", "wechat"], f"Rank #0/#1 displaced in OR paste: {or_srcs}"
        assert "ev_paste_clip" in or_ids[:5], (
            f"Cross-channel clipboard paste clone evicted from top-5 raw_evidence: {or_ids}"
        )
        assert "ev_paste_browser" in or_ids[:5], (
            f"Browser hit evicted from top-5 raw_evidence: {or_ids}"
        )


# ---------------------------------------------------------------------------
# 2. Symmetric `episode -> raw` RRF Decay (V2-14 & V2-05/06/09 Root Cause)
# ---------------------------------------------------------------------------


def test_w3l_episode_to_raw_rrf_decay_stops_dominant_episode_leapfrogging_other_channels_and_threads(
    tmp_path: Path,
) -> None:
    """Trailing turns `#3..#10` from a top-ranked curated episode MUST NOT receive an
    undecayed `+0.45/(20+ep_rank+1)` boost that leapfrogs higher-FTS-ranked hits from
    other channels (`clipboard`) or other threads (`ai_chat`)."""
    base = now_ms() - 800_000
    with closing(HubStore(tmp_path / "hub_w3l_rrf_decay")) as store:
        # --- Part A: Cross-channel (clipboard at FTS #4, 7 trailing wechat turns in top episode) ---
        # 3 ultra-short high-BM25 wechat turns + 1 concise clipboard hit + 6 longer wechat turns
        # all inside `ep_wc_top` (which ranks #0 in episodes_out!).
        for i in range(3):
            store.ingest_event(
                _make_ev(
                    f"wc_lead_{i}",
                    source="wechat",
                    kind="chat_message",
                    title="AuroraLedger 群",
                    text=f"AuroraLedger OnyxShard 拍板要点 {i}",
                    t_start=base + 50_000 + i * 1_000,
                    episode_id="ep_wc_top",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _make_ev(
                "clip_mid_rank",
                source="clipboard",
                kind="copy",
                title="剪贴板要点",
                text="AuroraLedger OnyxShard 离线校验配置参数清单，包含本地签名与导出路径。",
                t_start=base + 40_000,
                episode_id="ep_clip_unindexed",
            ),
            write_l0=False,
            sync_md=False,
        )
        long_pad = "附加背景说明文本，记录日常工程同步与常规排期进展信息。" * 4
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"wc_tail_{i}",
                    source="wechat",
                    kind="chat_message",
                    title="AuroraLedger 群",
                    text=f"AuroraLedger OnyxShard 第{i}条补充讨论记录：{long_pad} 尾注编号 {i}。",
                    t_start=base + i * 1_000,
                    episode_id="ep_wc_top",
                ),
                write_l0=False,
                sync_md=False,
            )
        _curate_episode(
            store,
            episode_id="ep_wc_top",
            title="AuroraLedger OnyxShard 专项讨论",
            summary="全面讨论 AuroraLedger 与 OnyxShard 离线校验方案。",
            evidence_ids=["wc_lead_0", "wc_lead_1", "wc_lead_2", *[f"wc_tail_{i}" for i in range(6)]],
        )

        # Verify clipboard genuinely outranks `wc_tail_*` in raw FTS!
        with store._tx(False) as conn:
            fts_hits, _, _ = store._query_raw_fts_with_chunks(
                conn, q="AuroraLedger OnyxShard", agent=True, limit=15
            )
        fts_ids = [h["id"] for h in fts_hits]
        assert fts_ids.index("clip_mid_rank") < min(
            fts_ids.index(f"wc_tail_{i}") for i in range(6)
        ), f"Fixture must place clip_mid_rank ahead of wc_tail_* in FTS: {fts_ids}"

        # In `_search_context_impl`, trailing `wc_tail_*` turns from `ep_wc_top` MUST NOT
        # leapfrog `clip_mid_rank`!
        _, meta_a = store._search_context_impl(
            "AuroraLedger OnyxShard", agent=True, limit=15, use_semantic=False
        )
        cand_ids_a = [c["id"] for c in meta_a["pack_candidates"]]
        assert cand_ids_a.index("clip_mid_rank") <= 3, (
            f"Trailing dominant-episode turns leapfrogged clipboard: {cand_ids_a}"
        )

        # --- Part B: Same-channel multi-thread (V2-05/06 ai_chat, V2-09 wechat) ---
        for i in range(2):
            store.ingest_event(
                _make_ev(
                    f"chat_dom_head_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"QuartzLattice head {i}",
                    text=f"QuartzLattice FluxGate 架构定稿 {i}",
                    t_start=base + 250_000 + i * 1_000,
                    episode_id="ep_chat_dom",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _make_ev(
                "chat_other_thread_gold",
                source="ai_chat",
                kind="chat_turn",
                title="独立线程：QuartzLattice 压测",
                text="QuartzLattice FluxGate 独立线程实测结论：并发读延迟低于 8ms。",
                t_start=base + 240_000,
                episode_id="ep_chat_other",
            ),
            write_l0=False,
            sync_md=False,
        )
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"chat_dom_tail_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"QuartzLattice tail {i}",
                    text=f"QuartzLattice FluxGate 冗余上下文背景讨论 {i}：" + ("常规开发记录与非核心细节。" * 5),
                    t_start=base + 200_000 + i * 1_000,
                    episode_id="ep_chat_dom",
                ),
                write_l0=False,
                sync_md=False,
            )
        _curate_episode(
            store,
            episode_id="ep_chat_dom",
            title="QuartzLattice FluxGate 主会话",
            summary="主会话完整讨论 QuartzLattice 与 FluxGate 的架构细节。",
            evidence_ids=["chat_dom_head_0", "chat_dom_head_1", *[f"chat_dom_tail_{i}" for i in range(6)]],
        )

        _, meta_b = store._search_context_impl(
            "QuartzLattice FluxGate", agent=True, limit=15, use_semantic=False
        )
        cand_ids_b = [c["id"] for c in meta_b["pack_candidates"]]
        assert cand_ids_b.index("chat_other_thread_gold") <= 3, (
            f"6 tail turns of dominant ai_chat episode evicted distinct thread hit: {cand_ids_b}"
        )


def test_w3l_q34_third_turn_of_top_episode_not_evicted_by_two_secondary_sources(
    tmp_path: Path,
) -> None:
    """Regression guard for live Q34 (#365):
    When raw FTS interleaves the `#1` episode's first 3 `ai_chat` turns with 2 `notes.obsidian`
    hits (`(0, ai, ep_A), (1, obs, ep_B), (2, ai, ep_A), (3, obs, ep_C), (4, ai[GOLD], ep_A), ...`),
    the 3rd turn of `ep_A` (`ep_cnt == 2`, `src_cnt == 2`) MUST keep its Step 5 episode boost so
    the 2 `notes.obsidian` docs cannot jointly push `ai[GOLD]` out of top-4 `raw_evidence`,
    while trailing turns `#4..#8` of `ep_A` (`ep_cnt >= 3`) still receive `0.0` boost."""
    base = now_ms() - 700_000
    with closing(HubStore(tmp_path / "hub_w3l_q34_guard")) as store:
        # Construct exact interleaved BM25 ranks via controlled document lengths:
        # idx 0: ai_0 (shortest) -> ep_q34_a
        # idx 1: obs_b (short)   -> ep_q34_b
        # idx 2: ai_1 (medium-short) -> ep_q34_a
        # idx 3: obs_c (medium)  -> ep_q34_c
        # idx 4: ai_gold (3rd turn of ep_q34_a!) -> ep_q34_a
        # idx 5..8: ai_tail_0..3 (longer tail turns of ep_q34_a) -> ep_q34_a
        store.ingest_event(
            _make_ev(
                "q34_ai_0",
                source="ai_chat",
                kind="chat_turn",
                title="ZephyrMesh NimbusGate",
                text="ZephyrMesh NimbusGate 讨论一。",
                t_start=base + 50_000,
                episode_id="ep_q34_a",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "q34_obs_b",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="ZephyrMesh NimbusGate 笔记 B",
                text="ZephyrMesh NimbusGate 笔记摘录 B，记录初步模块拆分。",
                t_start=base + 48_000,
                episode_id="ep_q34_b",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "q34_ai_1",
                source="ai_chat",
                kind="chat_turn",
                title="ZephyrMesh NimbusGate 追问",
                text="ZephyrMesh NimbusGate 第二轮补充说明：核对接口兼容性、限流策略以及错误重试细节。",
                t_start=base + 46_000,
                episode_id="ep_q34_a",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "q34_obs_c",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="ZephyrMesh NimbusGate 笔记 C",
                text=(
                    "ZephyrMesh NimbusGate 架构备忘录 C：补充说明常规监控面板、依赖版本清单、"
                    "发布排期以及运维值班手册等背景参考内容。"
                ),
                t_start=base + 44_000,
                episode_id="ep_q34_c",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "q34_ai_gold",
                source="ai_chat",
                kind="chat_turn",
                title="ZephyrMesh NimbusGate 最终结论",
                text=(
                    "ZephyrMesh NimbusGate 第三轮最终拍板结论：启用 Q34_GOLD_NEEDLE 双缓冲提交并关闭"
                    "冗余全表扫描，同时补充常规灰度回滚步骤、日志采样比例、端侧兼容验收标准以及"
                    "多端同步冲突仲裁基线与离线容错测试步骤说明。"
                ),
                t_start=base + 42_000,
                episode_id="ep_q34_a",
            ),
            write_l0=False,
            sync_md=False,
        )
        tail_pad = "补充历史背景记录与常规运维检查项说明，不包含新增核心拍板结论。" * 3
        for i in range(4):
            store.ingest_event(
                _make_ev(
                    f"q34_ai_tail_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"ZephyrMesh 尾轮 {i}",
                    text=f"ZephyrMesh NimbusGate 第{i}条尾部补充记录：{tail_pad} 编号 {i}。",
                    t_start=base + i * 1_000,
                    episode_id="ep_q34_a",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Curate ep_q34_a as the #1 episode (AND curate ep_q34_b/c too so even curated secondary
        # episodes in top_ep_rank cannot jointly evict the 3rd turn of ep_q34_a!)
        _curate_episode(
            store,
            episode_id="ep_q34_a",
            title="ZephyrMesh NimbusGate 核心架构拍板",
            summary="ZephyrMesh NimbusGate 三轮深度讨论并最终敲定双缓冲提交方案。",
            evidence_ids=["q34_ai_0", "q34_ai_1", "q34_ai_gold", *[f"q34_ai_tail_{i}" for i in range(4)]],
        )
        _curate_episode(
            store,
            episode_id="ep_q34_b",
            title="ZephyrMesh 参考笔记 B",
            summary="记录模块拆分背景。",
            evidence_ids=["q34_obs_b"],
        )
        _curate_episode(
            store,
            episode_id="ep_q34_c",
            title="ZephyrMesh 参考笔记 C",
            summary="记录运维值班背景。",
            evidence_ids=["q34_obs_c"],
        )

        q = "ZephyrMesh NimbusGate"
        with store._tx(False) as conn:
            fts_hits, _, _ = store._query_raw_fts_with_chunks(conn, q=q, agent=True, limit=10)
        fts_ids = [h["id"] for h in fts_hits]
        # Prove q34_obs_b & q34_obs_c genuinely precede q34_ai_gold in raw FTS!
        assert fts_ids.index("q34_obs_b") < fts_ids.index("q34_ai_gold"), fts_ids
        assert fts_ids.index("q34_obs_c") < fts_ids.index("q34_ai_gold"), fts_ids

        # Step 5 must preserve q34_ai_gold in top-4 of pack_candidates AND pack raw_evidence!
        _, meta = store._search_context_impl(q, agent=True, limit=10, use_semantic=False)
        cand_top4 = [c["id"] for c in meta["pack_candidates"][:4]]
        assert "q34_ai_gold" in cand_top4, (
            f"3rd turn of #1 episode evicted from top-4 pack_candidates by 2 obsidian docs: {cand_top4}"
        )

        pack = store.get_context_pack(query=q, max_tokens=1400, agent=True)
        pack_top4 = [r["id"] for r in pack["raw_evidence"][:4]]
        assert "q34_ai_gold" in pack_top4, (
            f"3rd turn of #1 episode evicted from top-4 raw_evidence: {pack_top4}"
        )
        assert "Q34_GOLD_NEEDLE" in pack["rendered_markdown"]


# ---------------------------------------------------------------------------
# 3. Safety Invariant: Single-Source Focused Query Never Promotes Weak Noise
# ---------------------------------------------------------------------------


def test_w3l_single_source_focused_query_never_promotes_weak_noise(tmp_path: Path) -> None:
    """When a query genuinely only has strong hits in `notes.obsidian` (6 focused notes),
    weak single-term `clipboard` OR noise, low-signal `browser` feed, and mechanical tool
    rows MUST NOT dilute or enter top slots of `search_context` or `get_context_pack`."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3l_single_src")) as store:
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"ev_obs_strong_{i}",
                    source="notes.obsidian",
                    kind="note",
                    actor="owner",
                    title=f"VelvetCore RaftSnap Compaction Spec {i}",
                    text=(
                        f"VelvetCore RaftSnap Compaction architecture note {i}: "
                        f"deterministic CRC32C segment verification and zero-copy WAL flush step {i}."
                    ),
                    t_start=base + i * 5_000,
                    episode_id=f"ep_obs_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Weak unrelated clipboard hit matching ONLY 1 term ("Compaction")
        store.ingest_event(
            _make_ev(
                "ev_clip_weak_noise",
                source="clipboard",
                kind="copy",
                actor="self",
                title="Random clipboard snippet",
                text="Reminder to read about soil compaction in weekend gardening notes.",
                t_start=base + 90_000,
                episode_id="ep_clip_noise",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Low-signal browser feed homepage matching all terms
        store.ingest_event(
            _make_ev(
                "ev_browser_low_feed",
                source="browser",
                kind="page_visit",
                actor="self",
                title="VelvetCore RaftSnap Compaction Trending Feed",
                text="VelvetCore RaftSnap Compaction hot feed stream",
                t_start=base + 95_000,
                episode_id="ep_br_low",
                locator="https://x.com/home",
                context={"curation_tier": "low_signal", "url": "https://x.com/home"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Mechanical AI tool call matching all terms
        store.ingest_event(
            _make_ev(
                "ev_tool_noise",
                source="ai_chat",
                kind="chat_turn",
                actor="codex",
                title="[codex] cmd",
                text="[tool_call: exec] grep -rn 'VelvetCore RaftSnap Compaction' .",
                t_start=base + 96_000,
                episode_id="ep_tool_noise",
                context={"role": "assistant", "origin": "tool"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Multi-term OR query (4th term absent so OR-backfill runs)
        q = "VelvetCore RaftSnap Compaction UnmatchedFourthTerm"
        res = store.search_context(q, agent=True, limit=6, use_semantic=False)
        top6_ids = [r["id"] for r in res["raw_matches"][:6]]
        assert all(rid.startswith("ev_obs_strong_") for rid in top6_ids), (
            f"Weak noise polluted single-source search_context: {top6_ids}"
        )
        assert "ev_clip_weak_noise" not in top6_ids
        assert "ev_browser_low_feed" not in top6_ids
        assert "ev_tool_noise" not in top6_ids

        pack = store.get_context_pack(query=q, max_tokens=1800, agent=True)
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        assert len(pack_ids) >= 3
        assert all(rid.startswith("ev_obs_strong_") for rid in pack_ids), (
            f"Weak noise diluted single-source get_context_pack: {pack_ids}"
        )


# ---------------------------------------------------------------------------
# 4. Safety Invariant: Explicit `sources=[...]` Filter & `limit=N` Cap
# ---------------------------------------------------------------------------


def test_w3l_explicit_sources_filter_and_limit_cap_unaffected(tmp_path: Path) -> None:
    """Explicit `sources=["wechat"]` MUST stay strictly scoped to `wechat` without cross-source
    rebalancing, and `search_context(..., limit=N)` MUST NEVER exceed `N` raw_matches."""
    base = now_ms() - 400_000
    with closing(HubStore(tmp_path / "hub_w3l_explicit_src")) as store:
        for i in range(12):
            store.ingest_event(
                _make_ev(
                    f"ev_exp_wc_{i:02d}",
                    source="wechat",
                    kind="chat_message",
                    title="ObsidianBridge Group",
                    text=f"HeliosRelay DriftSync checkpoint note {i} with unique detail {i * 17}.",
                    t_start=base + i * 2_000,
                    episode_id=f"ep_exp_wc_{i // 3}",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _make_ev(
                "ev_exp_clip",
                source="clipboard",
                kind="copy",
                title="Copied HeliosRelay",
                text="HeliosRelay DriftSync copied deployment manifest and verification hash.",
                t_start=base + 50_000,
                episode_id="ep_exp_clip",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_exp_br",
                source="browser",
                kind="page_read",
                title="HeliosRelay DriftSync Docs",
                text="HeliosRelay DriftSync architecture guide and operational playbooks.",
                t_start=base + 51_000,
                episode_id="ep_exp_br",
                locator="https://docs.example.test/heliosrelay",
                context={"capture_method": "mv3", "content_source": "dom", "dwell_ms": 12_000},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Explicit sources=["wechat"] -> 100% wechat, never touches clipboard/browser
        res_wc = store.search_context(
            "HeliosRelay DriftSync",
            sources=["wechat"],
            limit=8,
            agent=True,
            use_semantic=False,
        )
        assert len(res_wc["raw_matches"]) == 8
        assert all(r["source"] == "wechat" for r in res_wc["raw_matches"])

        # Explicit sources=["clipboard"] -> only clipboard
        res_clip = store.search_context(
            "HeliosRelay DriftSync",
            sources=["clipboard"],
            limit=8,
            agent=True,
            use_semantic=False,
        )
        assert [r["id"] for r in res_clip["raw_matches"]] == ["ev_exp_clip"]

        # Unfiltered search_context(limit=5) strictly honors limit=5 even with widened internal fetch
        res_lim5 = store.search_context(
            "HeliosRelay DriftSync",
            limit=5,
            agent=True,
            use_semantic=False,
        )
        assert len(res_lim5["raw_matches"]) <= 5


# ---------------------------------------------------------------------------
# 5. Direct Unit Invariants on Diversity, Rebalancing, and Near-Dup Shingles
# ---------------------------------------------------------------------------


def test_w3l_unit_diversify_pack_max_promotions_2_protects_top3_primary_and_admits_3rd_source() -> None:
    """With `window=6, max_total_promotions=2` and >=3 distinct sources:
      - Rank `#0` and `#1` are NEVER displaced.
      - Primary rank `#2` (`w2`) is NEVER evicted out of top-4 (Wave 3F invariant!).
      - Promotion #1 places `br` at slot `#2`, `w2` keeps slot `#3`, and promotion #2 unlocks
        at slot `#4` (once `wechat` already holds 3 slots) to admit `clip` into top-5!
      - Weak noise (`< 0.65x` / `< 2.0`) is STILL rejected even at slot `#4`!
    """
    def _rec(rid: str, src: str) -> dict[str, Any]:
        return {"id": rid, "source": src, "title": rid, "snippet": rid}

    rows = [
        _rec("w0", "wechat"),
        _rec("w1", "wechat"),
        _rec("w2", "wechat"),
        _rec("w3", "wechat"),
        _rec("w4", "wechat"),
        _rec("br", "browser"),
        _rec("clip_strong", "clipboard"),
        _rec("notes_weak", "notes.obsidian"),
    ]
    score_by_id = {
        "w0": (rows[0], 4.0, 1.0, 0.0, True),
        "w1": (rows[1], 4.0, 1.0, 0.0, True),
        "w2": (rows[2], 4.0, 1.0, 0.0, True),
        "w3": (rows[3], 4.0, 1.0, 0.0, True),
        "w4": (rows[4], 4.0, 1.0, 0.0, True),
        "br": (rows[5], 3.5, 0.875, 0.0, True),
        # 0.75x of w3 (3.0/4.0), unseen 3rd source: rejected at slot #2 (<0.80x), admitted at slot #4!
        "clip_strong": (rows[6], 3.0, 0.75, 0.0, False),
        # 0.25x single-term weak noise: NEVER admitted even when wechat is saturated!
        "notes_weak": (rows[7], 1.0, 0.25, 0.0, False),
    }
    res = HubStore._diversify_pack_raw_by_source(
        rows,
        score_by_id=score_by_id,
        voice_window_ids=set(),
        low_signal_raw_ids=set(),
        window=6,
        max_per_source=2,
        max_total_promotions=2,
    )
    ids = [r["id"] for r in res]
    assert ids[:5] == ["w0", "w1", "br", "w2", "clip_strong"], ids
    assert "notes_weak" not in ids[:6]

    # When ONLY weak single-term secondary source exists alongside 5 wechat hits -> ZERO promotions!
    rows_weak_only = [rows[0], rows[1], rows[2], rows[3], rows[4], rows[7]]
    res_weak = HubStore._diversify_pack_raw_by_source(
        rows_weak_only,
        score_by_id=score_by_id,
        voice_window_ids=set(),
        low_signal_raw_ids=set(),
        window=6,
        max_per_source=2,
        max_total_promotions=2,
    )
    assert [r["id"] for r in res_weak[:5]] == ["w0", "w1", "w2", "w3", "w4"]


def test_w3l_unit_near_dup_shingles_precision_and_recall() -> None:
    """Near-dup 4-gram Jaccard (>= 0.78) catches prefixed/forwarded echoes while preserving
    distinct messages sharing only a common topic preamble."""
    base_zh = (
        "关于星河引擎冷热分层同步协议的最终定稿方案，确认本周五晚十点上线并保留三十天热索引与冷快照。"
    )
    fwd_zh = f"转发确认：{base_zh}"
    distinct_zh = (
        "关于星河引擎冷热分层同步协议的压测数据已经汇总，单机并发读取延迟稳定在二百毫秒以内且内存减半。"
    )
    s_base = HubStore._snippet_near_dup_shingles(base_zh)
    s_fwd = HubStore._snippet_near_dup_shingles(fwd_zh)
    s_dist = HubStore._snippet_near_dup_shingles(distinct_zh)
    assert HubStore._is_near_dup_shingles(s_base, s_fwd) is True
    assert HubStore._is_near_dup_shingles(s_base, s_dist) is False

    base_en = "Alice: Final rollout plan for AuroraSync v2 uses SQLite WAL passive checkpoint every 60s."
    re_en = "Bob: Re: Final rollout plan for AuroraSync v2 uses SQLite WAL passive checkpoint every 60s."
    dist_en = "Charlie: AuroraSync v2 benchmark on M3 Pro measured p95 latency at 12ms under concurrent reads."
    assert HubStore._is_near_dup_shingles(
        HubStore._snippet_near_dup_shingles(base_en),
        HubStore._snippet_near_dup_shingles(re_en),
    ) is True
    assert HubStore._is_near_dup_shingles(
        HubStore._snippet_near_dup_shingles(base_en),
        HubStore._snippet_near_dup_shingles(dist_en),
    ) is False


def test_w3l_short_followup_trim_preserves_opening_answer_and_keeps_deep_centering() -> None:
    """A short (`<= 160`-char) follow-up reply with an opening answer at offset `7` must NOT
    have chars `0..9` chopped when `extract_query_centered_snippet` picks a small offset (`<= 24`)
    at `max_fup_body=78`, while deep matches (`offset > 24`) still center normally."""
    # 1. Opening answer at offset=7 ("VERDICT_OK"), query match shifted into the middle of a
    #    146-char reply so raw query-centering at max_chars=78 snaps to a small offset (0 < off <= 24)
    #    and chops off the opening verdict!
    fup_opening = (
        "好的，直接确认VERDICT_OK，先把这个结论正式定下来再推进后续事项。"
        "后面关于青岚星图同步架构的端侧缓存淘汰与冷热分层回滚策略已经验证完毕，"
        "继续按最小基线观察读写延迟和内存曲线即可，不需要额外改动旧模块。"
    )
    assert len(fup_opening) <= 160
    assert fup_opening.index("VERDICT_OK") == 7
    q_open = "青岚星图 同步架构 端侧缓存 淘汰 冷热分层 回滚策略"
    raw_snip, raw_off = extract_query_centered_snippet(fup_opening, q_open, max_chars=78)
    assert 0 < raw_off <= 24, f"Fixture must trigger small centering shift (0 < off <= 24), got {raw_off}"
    assert "VERDICT_OK" not in raw_snip, f"Raw centered snippet unexpectedly kept verdict: {raw_snip!r}"

    kept = HubStore._trim_short_followup_snippet(fup_opening, q_open, max_chars=78)
    assert len(kept) <= 78
    assert "VERDICT_OK" in kept, f"Opening answer chopped from short follow-up: {kept!r}"
    assert kept.startswith("好的，直接确认VERDICT_OK")

    # 2. Deep match (> 24 chars into the reply): still centers on the deep matched clause!
    fup_deep = (
        "常规开场背景说明，这里先交代一下上周例会纪要和无关键信息的前置铺垫内容与常规工程排期，"
        "同时回顾了日常测试环境搭建、文档格式调整与无关版本记录，真正的核心决定在最后："
        "启用 DEEP_QUARTZ_ANCHOR 校验并关闭冗余重试。"
    )
    assert len(fup_deep) <= 160
    q_deep = "DEEP_QUARTZ_ANCHOR 校验 冗余重试"
    _, deep_off = extract_query_centered_snippet(fup_deep, q_deep, max_chars=78)
    assert deep_off > 24, f"Expected deep offset > 24, got {deep_off}"
    centered = HubStore._trim_short_followup_snippet(fup_deep, q_deep, max_chars=78)
    assert len(centered) <= 78
    assert "DEEP_QUARTZ_ANCHOR" in centered
