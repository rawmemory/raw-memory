"""Wave 3F-1 regression suite: Zero-overfit recall deduplication, boilerplate diet,
submodular query-unit coverage (MMR), long-doc dual-passage extraction, concise
adjacent-turn continuity, and strict `md_strong` upfront budget reservation.

Covers all 4 general root-cause fixes:
  1. Pre-diversity content/blob/title/snippet deduplication (`store.py`)
  2. Compact targeted-query boilerplate diet (`context_pack.py`, `store.py`)
  3. Submodular query-unit coverage (MMR) + long-doc dual-passage + ±1 short reply (`store.py`)
  4. Stricter `md_strong` upfront budget reservation + honest MCP raw floor (`mcp_server.py`)
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

from context_hub import mcp_server
from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.context_pack import fit_profiles, query_targets_user_profile
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import (
    CurationBatchIn,
    DynamicFocusItem,
    MemoryCurationIn,
    RawEventIn,
    UserProfileIn,
    now_ms,
)
from context_hub.store import HubStore


def _wire_tokens(obj: Any) -> int:
    return estimate_text_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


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
        context=context or {},
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or f"test://{source}/{ev_id}",
        },
        privacy={"tier": privacy},
    )


# ---------------------------------------------------------------------------
# Fix 1: Pre-Diversity Content / Blob / Title / Snippet Deduplication
# ---------------------------------------------------------------------------


def test_w3f_dedup_exact_blob_twins_keeps_freshest_highest_scored_representative(
    tmp_path: Path,
) -> None:
    """Byte-identical long Obsidian copies (`body_blob_sha256`) collapse to 1 representative
    before diversity & `pack_candidates`, freeing slots for distinct matching documents."""
    with closing(HubStore(tmp_path / "hub_w3f_blob_dedup")) as store:
        base = now_ms() - 300_000
        long_twin = (
            "# Heliodor Storage Engine Notes\n"
            + ("Background engineering prose covering storage tiers and indexing metrics.\n\n" * 180)
            + "\n## Core Decision\nHeliodorShard uses deterministic RaftSnap verification.\n"
        )
        assert len(long_twin) > INLINE_BODY_LIMIT

        # Ingest 3 byte-identical Obsidian copies (different paths/titles, staggered timestamps)
        for idx, title in enumerate(
            ("Heliodor Notes Backup A", "Heliodor Notes Mirror B", "Heliodor Notes Primary C")
        ):
            store.ingest_event(
                _make_ev(
                    f"ev_obs_twin_{idx}",
                    source="notes.obsidian",
                    kind="note",
                    actor="owner",
                    title=title,
                    text=long_twin,
                    t_start=base + idx * 10_000,
                    episode_id=f"ep_obs_twin_{idx}",
                    locator=f"vault/copy-{idx}.md",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Distinct second document matching the same query
        store.ingest_event(
            _make_ev(
                "ev_obs_distinct",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="HeliodorShard Compaction Checklist",
                text="HeliodorShard RaftSnap compaction checklist: validate CRC32C checksums before cutover.",
                t_start=base + 5_000,
                episode_id="ep_obs_distinct",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.compact_l1_index(dry_run=False, vacuum=False)

        # Paginated `list_raw` stays uncollapsed; `search_context` & `get_context_pack` collapse exact blob twins!
        raw_page = store.list_raw(q="HeliodorShard RaftSnap", agent=True, limit=10)
        assert len([h["id"] for h in raw_page if h["id"].startswith("ev_obs_twin_")]) == 3

        searched = store.search_context("HeliodorShard RaftSnap", agent=True, limit=10)
        twin_hits = [h["id"] for h in searched["raw_matches"] if h["id"].startswith("ev_obs_twin_")]
        assert len(twin_hits) == 1, f"Expected 3 byte twins to collapse to 1, got {twin_hits}"
        assert twin_hits[0] == "ev_obs_twin_2", f"Expected freshest twin representative, got {twin_hits}"
        assert "ev_obs_distinct" in [h["id"] for h in searched["raw_matches"]]

        pack = store.get_context_pack(query="HeliodorShard RaftSnap", max_tokens=1200, agent=True)
        pack_twins = [r["id"] for r in pack["raw_evidence"] if r["id"].startswith("ev_obs_twin_")]
        assert len(pack_twins) == 1
        assert any(r["id"] == "ev_obs_distinct" for r in pack["raw_evidence"])


def test_w3f_dedup_shared_title_docs_and_snippet_prefix_preserves_distinct_chat_turns(
    tmp_path: Path,
) -> None:
    """Shared-title Obsidian revisions & identical snippet prefixes collapse cleanly, while
    distinct `ai_chat` and `wechat` messages sharing a thread/group title are NEVER collapsed."""
    with closing(HubStore(tmp_path / "hub_w3f_title_dedup")) as store:
        base = now_ms() - 400_000
        # 1. Two slightly edited Obsidian copies with DIFFERENT blobs but SAME normalized title
        obs_v1 = (
            "QuartzIndex 架构文档第一版：详细记录端侧分片索引策略与冷热压缩阈值。"
            + ("常规背景补充说明段落。\n" * 420)
        )
        obs_v2 = obs_v1 + "\n补充修订：新增 SHA-256 校验摘要。"
        assert len(obs_v1) > INLINE_BODY_LIMIT and obs_v1 != obs_v2
        store.ingest_event(
            _make_ev(
                "ev_obs_title_old",
                source="notes.obsidian",
                kind="note",
                title="QuartzIndex 端侧架构设计",
                text=obs_v1,
                t_start=base,
                episode_id="ep_obs_t1",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_obs_title_new",
                source="notes.obsidian",
                kind="note",
                title="  quartzindex 端侧架构设计  ",
                text=obs_v2,
                t_start=base + 20_000,
                episode_id="ep_obs_t2",
            ),
            write_l0=False,
            sync_md=False,
        )

        # 2. Distinct WeChat messages sharing the SAME group chat title MUST NOT be collapsed
        for idx, msg in enumerate(
            (
                "QuartzIndex 群里讨论一：压测延迟从九百毫秒降到了二百毫秒以内。",
                "QuartzIndex 群里讨论二：明天上午统一合入冷热分层补丁并跑全量回归。",
            )
        ):
            store.ingest_event(
                _make_ev(
                    f"ev_wc_group_{idx}",
                    source="wechat",
                    kind="chat_message",
                    actor=f"peer_{idx}",
                    title="后端架构核心群",
                    text=msg,
                    t_start=base + 30_000 + idx * 1000,
                    episode_id="ep_wc_group",
                ),
                write_l0=False,
                sync_md=False,
            )

        # 3. Direct unit check on `_deduplicate_raw_candidates`: soft dupes demoted behind unique hits!
        prefix_120 = (
            "QuartzIndex shared query-centered excerpt prefix exceeding forty characters so "
            "duplicate copies across mirrors demote behind unique hits before diversity ranking."
        )
        cands = [
            {"id": "c1", "source": "ai_chat", "title": "Session Alpha", "snippet": prefix_120 + " A"},
            {"id": "c2", "source": "clipboard", "title": "Clip Copy", "snippet": prefix_120 + " B"},
            {"id": "c3", "source": "ai_chat", "title": "Session Alpha", "snippet": "QuartzIndex completely different turn body discussing rollback."},
            {"id": "c4", "source": "notes.obsidian", "title": "Note", "snippet": "QuartzIndex generic placeholder title doc one."},
            {"id": "c5", "source": "notes.obsidian", "title": "Note", "snippet": "QuartzIndex generic placeholder title doc two."},
        ]
        deduped = HubStore._deduplicate_raw_candidates(cands, use_snippet_prefix=True)
        assert [c["id"] for c in deduped] == ["c1", "c3", "c4", "c5", "c2"]

        # End-to-end check: shared-title Obsidian revision is demoted behind unique WeChat messages,
        # while both distinct WeChat messages sharing a group title stay in front!
        searched = store.search_context("QuartzIndex", agent=True, limit=10)
        ordered_ids = [h["id"] for h in searched["raw_matches"]]
        assert "ev_wc_group_0" in ordered_ids[:3] and "ev_wc_group_1" in ordered_ids[:3], (
            f"Distinct WeChat messages sharing group title were demoted/dropped: {ordered_ids}"
        )
        obs_positions = [i for i, h in enumerate(searched["raw_matches"]) if h["source"] == "notes.obsidian"]
        assert len(obs_positions) >= 1
        if len(obs_positions) == 2:
            # Second copy demoted behind BOTH unique WeChat hits!
            assert obs_positions[1] > max(ordered_ids.index("ev_wc_group_0"), ordered_ids.index("ev_wc_group_1"))


def test_w3f_dedup_and_single_diversity_swap_protect_rank2_chat_winner(tmp_path: Path) -> None:
    """Two duplicate Obsidian notes + a lower-ranked secondary source must NEVER jointly
    hijack slots `#2` & `#3` and evict the primary source's rank `#2` winner."""
    row_by_id = {
        "c0": {"source": "ai_chat"},
        "c1": {"source": "ai_chat"},
        "c2": {"source": "ai_chat"},
        "o0": {"source": "notes.obsidian"},
        "o1": {"source": "notes.obsidian"},
        "cl0": {"source": "clipboard"},
    }
    scored = [
        (0, -6.0, -10.0, -100, "c0"),
        (0, -5.5, -9.5, -95, "c1"),
        (0, -5.0, -9.0, -90, "c2"),
        (0, -4.5, -8.0, -80, "o0"),
        (0, -4.4, -7.8, -78, "o1"),
        (0, -4.2, -7.5, -75, "cl0"),
    ]
    out = HubStore._diversify_scored_or(scored, row_by_id, window=4, max_per_source=2)
    top4 = [x[4] for x in out[:4]]
    assert top4 == ["c0", "c1", "o0", "c2"], f"Rank #2 primary winner evicted from top-4: {top4}"


# ---------------------------------------------------------------------------
# Fix 2: Compact Targeted-Query Boilerplate Diet
# ---------------------------------------------------------------------------


def test_w3f_query_targets_user_profile_bilingual_precision_and_recall() -> None:
    """Profile intent detector keeps User Profile on genuine identity/preference queries while
    avoiding false triggers on technical/product queries."""
    for positive in (
        "What are my coding preferences and communication style?",
        "Who am I and what is my current focus?",
        "我的偏好和审美红线是什么？",
        "按我习惯整理这份周报",
        "用户画像里的长期工作重点是什么",
    ):
        assert query_targets_user_profile(positive) is True, f"Missed profile intent: {positive!r}"

    for negative in (
        "",
        None,
        "对比几个开源 Agent 产品的定位和架构方案",
        "SQLite WAL lock timeout root cause",
        "评测基准设计中怎么避免过拟合",
        "如何把录音转写与多轮对话关联起来",
    ):
        assert query_targets_user_profile(negative) is False, f"False positive profile intent: {negative!r}"


def test_w3f_boilerplate_diet_omits_profile_on_compact_targeted_unfiltered_and_keeps_elsewhere(
    tmp_path: Path,
) -> None:
    """On compact (`<=1400` tok) targeted unfiltered non-profile queries with raw hits, static
    `User Profile` is omitted so rank `#2` raw hits survive; `User Profile` stays intact on
    profile queries, `not has_q`, `budget > 1400`, and project-scoped queries."""
    with closing(HubStore(tmp_path / "hub_w3f_diet")) as store:
        now = now_ms()
        # Seed a realistic ~250-token Chinese User Profile
        store.upsert_user_profile(
            UserProfileIn(
                static_traits=[
                    "端侧优先架构师：所有个人数据默认落盘本机，先保障采集与检索准确性再优化展示层体验。",
                    "工程交付坚持最小隔离工作树、完整自动化回归验收与零虚报数据红线。",
                    "审美与传播坚持高信息密度克制表达，排斥模板化公关腔和冗余套话。",
                    "跨端上下文消费坚持两阶段渐进披露，先返回紧凑摘要再按需展开原文证据。",
                ],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="持续推进端侧混合召回排序质量与中文预算治理",
                        project="raw-memory",
                        expires_at=now + 86_400_000,
                    )
                ],
            )
        )

        # Seed global memories so budget competition mirrors live DB
        seed_id = store.ingest_event(
            _make_ev("ev_diet_seed", source="notes.manual", kind="note", title="基线记录", text="初始化记忆基线。", t_start=now - 500_000),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test-curator",
                memories=[
                    MemoryCurationIn(
                        title=f"全局规范记忆 {i}",
                        body=f"全局工作流规则第{i}条：代码提交前须运行完整校验并确保边界清晰可验证。",
                        kind="preference",
                        scope="global",
                        evidence_ids=[seed_id],
                    )
                    for i in range(4)
                ],
            ),
            sync_md=False,
        )

        # Seed 4 targeted ai_chat hits where all 4 match the query strongly and rank #2 holds a distinct answer needle
        for idx, detail in enumerate(
            (
                "第一轮背景讨论：北极星同步协议的冲突检测和最终拍板方案需要先核对断点续传队列状态。",
                "第二轮补充背景：北极星同步协议的冲突检测和最终拍板方案需考虑弱网重传退避策略与队列上限。",
                "第三轮最终拍板：北极星同步协议的冲突检测和最终拍板方案采用增量矢量时钟与 NEEDLE_RANK2_VECTOR_CLOCK 校验锚点。",
                "第四轮测试计划：北极星同步协议的冲突检测和最终拍板方案补充断网重连与幂等重放回归测试。",
            )
        ):
            store.ingest_event(
                _make_ev(
                    f"ev_diet_hit_{idx}",
                    source="ai_chat",
                    kind="chat_turn",
                    project="polaris",
                    title=f"北极星同步协议设计讨论 {idx}",
                    text=detail + (" 北极星同步协议背景说明与日志核对细节。" * 3),
                    t_start=now - 100_000 + (3 - idx) * 5_000,
                    episode_id=f"ep_diet_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # 1. Compact targeted unfiltered non-profile query -> User Profile omitted, >=3 raw hits fit!
        p_compact = store.get_context_pack(
            query="北极星同步协议的冲突检测和最终拍板方案是什么",
            max_tokens=1200,
            agent=True,
        )
        assert p_compact["approx_tokens"] == estimate_text_tokens(p_compact["rendered_markdown"]) <= 1200
        assert p_compact["user_profile"] is None
        assert "## User Profile" not in p_compact["rendered_markdown"]
        assert len(p_compact["raw_evidence"]) >= 3
        assert "NEEDLE_RANK2_VECTOR_CLOCK" in p_compact["rendered_markdown"]

        # 2. Profile/preference query at budget=1200 -> User Profile KEPT!
        p_prof = store.get_context_pack(
            query="我的偏好和北极星同步协议原则是什么",
            max_tokens=1200,
            agent=True,
        )
        assert p_prof["approx_tokens"] <= 1200
        assert p_prof["user_profile"] is not None
        assert "## User Profile" in p_prof["rendered_markdown"]

        # 3. Large budget (>1400) -> User Profile KEPT!
        p_large = store.get_context_pack(
            query="北极星同步协议的冲突检测和最终拍板方案是什么",
            max_tokens=2000,
            agent=True,
        )
        assert p_large["user_profile"] is not None
        assert "## User Profile" in p_large["rendered_markdown"]

        # 4. Unfiltered query=None (`not has_q`) -> User Profile KEPT!
        p_noq = store.get_context_pack(query=None, max_tokens=1200, agent=True)
        assert p_noq["user_profile"] is not None
        assert "## User Profile" in p_noq["rendered_markdown"]

        # 5. Project-scoped query -> User Profile KEPT!
        p_proj = store.get_context_pack(
            query="北极星同步协议的冲突检测和最终拍板方案是什么",
            project="polaris",
            max_tokens=1200,
            agent=True,
        )
        assert p_proj["user_profile"] is not None
        assert "## User Profile" in p_proj["rendered_markdown"]

        # Direct `fit_profiles(..., omit_user_profile=True)` unit check
        up_out, pp_out, lines_out = fit_profiles(
            {"static_traits": ["Trait A"], "dynamic_focus": []},
            [],
            None,
            store.project_resolver,
            1200,
            omit_user_profile=True,
        )
        assert up_out is None and pp_out == [] and lines_out == []


# ---------------------------------------------------------------------------
# Fix 3: Submodular Query-Unit Coverage (MMR), Dual-Passage & ±1 Reply
# ---------------------------------------------------------------------------


def test_w3f_mmr_unit_coverage_breaks_clause_a_monopoly_without_displacing_rank_0_1(
    tmp_path: Path,
) -> None:
    """For a multi-clause query (`>=3` units), 6 turns repeating only clause A cannot crowd out
    docs covering clauses B and C, while Rank `#0` & `#1` exact/top winners stay protected."""
    # 1. Direct unit check on `_apply_mmr_unit_coverage_or`: Rank #0/#1 strictly protected!
    scored_or = [
        (0, -5.0, -10.0, -600, "a0"),
        (0, -4.9, -9.8, -500, "a1"),
        (0, -4.8, -9.6, -400, "a2"),
        (0, -4.7, -9.4, -300, "a3"),
        (0, -4.6, -9.2, -200, "a4"),
        (0, -4.5, -9.0, -100, "a5"),
        (0, -3.5, -8.0, -50, "b_gold"),
        (0, -3.6, -7.8, -40, "c_gold"),
    ]
    unit_w = {
        "a0": {0: 1.0, 1: 1.0, 2: 1.0},
        "a1": {0: 1.0, 1: 1.0, 2: 1.0},
        "a2": {0: 1.0, 1: 1.0, 2: 1.0},
        "a3": {0: 1.0, 1: 1.0, 2: 1.0},
        "a4": {0: 1.0, 1: 1.0, 2: 1.0},
        "a5": {0: 1.0, 1: 1.0, 2: 1.0},
        "b_gold": {0: 1.0, 3: 1.0},
        "c_gold": {0: 1.0, 4: 1.0, 5: 1.0},
    }
    mmr_out, promoted = HubStore._apply_mmr_unit_coverage_or(
        scored_or, unit_w, window=6, protected_prefix=2
    )
    assert [x[4] for x in mmr_out[:4]] == ["a0", "a1", "c_gold", "b_gold"]
    assert promoted == {"c_gold", "b_gold"}

    # 2. End-to-end check on `get_context_pack` and `execute_recall`
    with closing(HubStore(tmp_path / "hub_w3f_mmr")) as store:
        base = now_ms() - 500_000
        # 6 ai_chat turns matching Clause A + shared terms (`AlphaGraph` + `对比` + `本地存储` + `架构路线` + `评测`)
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"ev_mmr_a_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"对比 AlphaGraph 本地存储 架构路线 评测 {i}",
                    text=(
                        f"对比 AlphaGraph 本地存储 架构路线 评测第{i}轮：重点分析 AlphaGraph 的本地存储延迟与并发吞吐，"
                        "同时评估 AlphaGraph 在多端同步场景下的架构路线评测表现。"
                    ),
                    t_start=base + i * 5_000,
                    episode_id="ep_mmr_a_sess",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Clause B hit (`BetaLedger` + subset of shared terms -> strictly lower raw salience than Clause A)
        store.ingest_event(
            _make_ev(
                "ev_mmr_b_gold",
                source="ai_chat",
                kind="chat_turn",
                title="BetaLedger 本地存储 架构路线",
                text="BetaLedger 本地存储 架构路线结论：BetaLedger 擅长审计账本回放，适合合规归档场景。",
                t_start=base + 1_000,
                episode_id="ep_mmr_b",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Clause C hit (`GammaPulse` in Obsidian note)
        store.ingest_event(
            _make_ev(
                "ev_mmr_c_gold",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="GammaPulse 本地存储 架构路线笔记",
                text="GammaPulse 本地存储 架构路线调研：GammaPulse 主打轻量实时流式采集与低功耗驻留。",
                t_start=base + 2_000,
                episode_id="ep_mmr_c",
            ),
            write_l0=False,
            sync_md=False,
        )

        q = "对比 AlphaGraph BetaLedger GammaPulse 本地存储 架构路线 评测"
        pack = store.get_context_pack(query=q, max_tokens=1200, agent=True)
        mcp = mcp_server.execute_recall(store, query=q, scope="auto", max_tokens=1200)

        assert pack["approx_tokens"] <= 1200
        assert _wire_tokens(mcp) <= 1200
        assert mcp["approx_tokens"] == _wire_tokens(mcp) <= 1200

        # Rank #0 and #1 stay top Clause-A winners (never displaced!)
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        assert pack_ids[0].startswith("ev_mmr_a_")
        assert pack_ids[1].startswith("ev_mmr_a_")
        # Clauses B & C BOTH promoted into top-4 on BOTH surfaces!
        assert "ev_mmr_b_gold" in pack_ids
        assert "ev_mmr_c_gold" in pack_ids

        for surface_dump in (pack["rendered_markdown"], json.dumps(mcp, ensure_ascii=False)):
            assert "AlphaGraph" in surface_dump
            assert "BetaLedger" in surface_dump
            assert "GammaPulse" in surface_dump


def test_w3f_dual_passage_long_doc_emits_two_distant_passages_within_budget(
    tmp_path: Path,
) -> None:
    """When a top-ranked `>8k`-char doc matches distinct query terms `>=400` chars apart,
    dual-passage extraction emits `p1 … p2` within `max_chars` without losing the second term."""
    filler_a = "常规背景叙述段落：描述日常工程环境配置、构建脚本与基础日志格式说明。\n\n" * 60
    clause_1 = (
        "核心实验章节一：采用 ZephyrBench 黄金评测集开展严格控制变量测试，"
        "重点核对多通道召回精度与延迟基线。\n\n"
    )
    filler_b = "中间技术细节段落：介绍历史版本依赖清单、静态打包检查项与部署流程。\n\n" * 220
    clause_2 = (
        "核心实验章节二：关于 PrismBlindGate 盲测门禁与独立复核机制，"
        "要求在零泄露隔离环境下产出可复现的分层得分报告。\n\n"
    )
    filler_c = "末尾附录参考段落：整理后续迭代排期与非阻塞优化观察记录。\n\n" * 40
    long_doc = "# 评测方法论全景文档\n\n" + filler_a + clause_1 + filler_b + clause_2 + filler_c
    assert len(long_doc) > 10_000
    assert long_doc.index("PrismBlindGate") - long_doc.index("ZephyrBench") > 4000

    q = "ZephyrBench 控制变量测试 和 PrismBlindGate 盲测门禁 怎么结合"
    snip, off, is_dual = HubStore._extract_dual_passage_snippet(long_doc, q, max_chars=320)
    assert is_dual is True
    assert " … " in snip
    assert len(snip) <= 320
    assert off > 0
    assert "ZephyrBench" in snip
    assert "PrismBlindGate" in snip

    # Short docs (<=8000 chars) and single-cluster long docs stay single-passage (`is_dual=False`)
    short_snip, _, short_dual = HubStore._extract_dual_passage_snippet(clause_1 + clause_2, q, max_chars=320)
    assert short_dual is False and " … " not in short_snip

    single_cluster_long = filler_a + clause_1 + clause_2 + filler_b + filler_c
    _, _, single_dual = HubStore._extract_dual_passage_snippet(single_cluster_long, q, max_chars=320)
    assert single_dual is False

    # End-to-end pack & MCP verification on >10k Obsidian doc
    with closing(HubStore(tmp_path / "hub_w3f_dual")) as store:
        store.ingest_event(
            _make_ev(
                "ev_dual_obs",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="评测方法论全景文档",
                text=long_doc,
                t_start=now_ms() - 10_000,
                episode_id="ep_dual_obs",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.compact_l1_index(dry_run=False, vacuum=False)

        pack = store.get_context_pack(query=q, max_tokens=1200, agent=True)
        mcp = mcp_server.execute_recall(store, query=q, scope="auto", max_tokens=1200)
        assert pack["approx_tokens"] <= 1200
        assert _wire_tokens(mcp) <= 1200
        assert " … " in pack["raw_evidence"][0]["snippet"]
        assert "ZephyrBench" in pack["rendered_markdown"]
        assert "PrismBlindGate" in pack["rendered_markdown"]
        mcp_dump = json.dumps(mcp, ensure_ascii=False)
        assert "ZephyrBench" in mcp_dump
        assert "PrismBlindGate" in mcp_dump


def test_w3f_adjacent_short_episode_followup_continuity_and_privacy_guard(tmp_path: Path) -> None:
    """An immediate concise opposite-role `+1` turn in the same `episode_id` matching a query
    unit attaches cleanly as ` → <reply>`, while `local_only` or unrelated next turns never leak."""
    with closing(HubStore(tmp_path / "hub_w3f_followup")) as store:
        base = now_ms() - 120_000
        # Episode 1: shareable assistant proposal + concise shareable self correction
        store.ingest_event(
            _make_ev(
                "ev_fup_asst",
                source="ai_chat",
                kind="chat_turn",
                actor="codex",
                title="星澜同步队列锁超时方案",
                text=(
                    "针对星澜同步队列锁超时问题，初步方案建议在客户端引入重试退避并把超时设为三秒，"
                    "同时记录 PROPOSE_ANCHOR_X1 诊断指标用于排查冲突。"
                ),
                t_start=base,
                episode_id="ep_fup_pub",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_fup_user",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                title="用户确认回复",
                text="星澜同步队列别设三秒，直接改用 USER_FINAL_DECISION_500MS 并在写事务外做校验。",
                t_start=base + 60_000,
                episode_id="ep_fup_pub",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Episode 2: shareable turn followed by a `local_only` next turn -> MUST NEVER leak!
        store.ingest_event(
            _make_ev(
                "ev_fup_priv_parent",
                source="ai_chat",
                kind="chat_turn",
                actor="codex",
                title="隐私边界测试父轮次",
                text="讨论银狐密钥轮换架构流程，等待下一步本地确认。",
                t_start=base + 10_000,
                episode_id="ep_fup_priv",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_fup_priv_next",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                title="私密回复",
                text="银狐密钥轮换绝密口令 LOCAL_ONLY_FOLLOWUP_SECRET_99 严禁外泄。",
                t_start=base + 20_000,
                privacy="local_only",
                episode_id="ep_fup_priv",
            ),
            write_l0=False,
            sync_md=False,
        )

        pack_pub = store.get_context_pack(
            query="星澜同步队列锁超时最终怎么改的",
            max_tokens=1200,
            agent=True,
        )
        assert pack_pub["approx_tokens"] <= 1200
        assert "PROPOSE_ANCHOR_X1" in pack_pub["rendered_markdown"]
        assert "USER_FINAL_DECISION_500MS" in pack_pub["rendered_markdown"]

        pack_priv = store.get_context_pack(
            query="银狐密钥轮换架构流程",
            max_tokens=1200,
            agent=True,
        )
        assert "LOCAL_ONLY_FOLLOWUP_SECRET_99" not in pack_priv["rendered_markdown"]
        assert "LOCAL_ONLY_FOLLOWUP_SECRET_99" not in json.dumps(pack_priv, ensure_ascii=False)


def test_w3f_adjacent_chat_followup_sql_uses_idx_raw_episode_time_without_source_scan(
    tmp_path: Path,
) -> None:
    """EXPLAIN QUERY PLAN regression guard: follow-up lookup MUST use `idx_raw_episode_time`
    with zero `idx_raw_source_time` full-channel scan and zero `TEMP B-TREE`."""
    with closing(HubStore(tmp_path / "hub_w3f_eqp")) as store:
        now = now_ms()
        for i in range(40):
            store.ingest_event(
                _make_ev(
                    f"ev_eqp_{i:02d}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="codex" if i % 2 == 0 else "self",
                    title=f"Turn {i}",
                    text=f"Sample turn content {i}",
                    t_start=now - 500_000 + i * 1_000,
                    episode_id=f"ep_eqp_{i // 4}",
                ),
                write_l0=False,
                sync_md=False,
            )
        sql = HubStore._adjacent_chat_followup_sql(at_ms=now)
        with store._tx(False) as conn:
            plan_rows = conn.execute(
                f"EXPLAIN QUERY PLAN {sql}",
                ("ep_eqp_0", now - 500_000, now - 500_000 + 900_000),
            ).fetchall()
        plan_text = " | ".join(str(r[-1]) for r in plan_rows)
        assert "idx_raw_episode_time" in plan_text, f"Expected idx_raw_episode_time, got: {plan_text}"
        assert "idx_raw_source_time" not in plan_text, f"Must not scan idx_raw_source_time: {plan_text}"
        assert "TEMP B-TREE" not in plan_text.upper(), f"Unexpected TEMP B-TREE in plan: {plan_text}"


# ---------------------------------------------------------------------------
# Fix 4: Stricter `md_strong` Upfront Budget Reservation (`mcp_server.py`)
# ---------------------------------------------------------------------------


def test_w3f_strict_md_strong_reservation_prevents_tangential_raw_starvation_and_keeps_strong_cards(
    tmp_path: Path,
) -> None:
    """Tangential single-term/low-coverage MD cards (`relevance_score < 0.50` on broad queries)
    must NOT reserve upfront `pack_budget` tokens and collapse MCP `raw_evidence`, while genuinely
    strong MD cards (`relevance_score >= 0.50`) still receive protection within `<= 1200` tok."""
    broad_q = "对比 AlphaGraph BetaLedger GammaPulse 三个工具在本地知识库和记忆架构上的定位"
    # 1. Direct unit checks on `_is_md_card_reserve_worthy`
    assert (
        mcp_server._is_md_card_reserve_worthy(
            {
                "kind": "fact",
                "strong_match": True,
                "relevance_score": 0.375,
                "title": "某个泛泛工具笔记",
                "body": "只提到了 AlphaGraph 一个词。",
            },
            query=broad_q,
            project=None,
        )
        is False
    )
    assert (
        mcp_server._is_md_card_reserve_worthy(
            {
                "kind": "decision",
                "strong_match": True,
                "relevance_score": 0.68,
                "title": "AlphaGraph 与 BetaLedger 架构选型",
                "body": "全面对比 AlphaGraph BetaLedger GammaPulse 本地记忆架构定位。",
            },
            query=broad_q,
            project=None,
        )
        is True
    )
    assert (
        mcp_server._is_md_card_reserve_worthy(
            {
                "kind": "project",
                "project": "cobalt-engine",
                "strong_match": True,
                "relevance_score": 0.45,
                "title": "Cobalt Engine",
                "body": "Cobalt Engine architecture decision.",
            },
            query="Cobalt Engine storage architecture details and roadmap",
            project="cobalt-engine",
        )
        is True
    )
    assert (
        mcp_server._is_md_card_reserve_worthy(
            {
                "kind": "fact",
                "strong_match": True,
                "relevance_score": 0.42,
                "title": "SYBIL 商标",
                "body": "SYBIL 第 9 类冲突。",
            },
            query="SYBIL 商标",
            project=None,
        )
        is True
    )

    # 2. End-to-end `execute_recall` verification
    hub_dir = tmp_path / "hub_w3f_md_reserve"
    with closing(HubStore(hub_dir)) as store:
        now = now_ms()
        ms = MarkdownMemoryStore(hub_dir / "memory")
        # Tangential long fact card mentioning ONLY `AlphaGraph` once in a broad 3-tool query
        ms.upsert_card(
            title="AlphaGraph 泛泛背景摘要卡片",
            body=(
                "这是一张只顺带提了一次 AlphaGraph 的长背景事实卡片，和 BetaLedger、GammaPulse "
                "或三者深度路线对比几乎没有直接关系，占用约两百个中文令牌。" * 3
            ),
            kind="fact",
            scope="global",
            reindex=False,
        )
        # Genuinely strong card for a dedicated query (`SYBIL 商标冲突检索结论`)
        ms.upsert_card(
            title="SYBIL 商标全球冲突检索结论",
            body="检索 USPTO、EUIPO 与 TMview 确认精确同名商标 SYBIL 在第 9 类存在冲突风险，建议切换备选品牌名。",
            kind="decision",
            scope="global",
            reindex=False,
        )
        ms.reindex_toc()

        for idx, (src, title, text) in enumerate(
            (
                ("ai_chat", "对比 AlphaGraph 端侧架构路线和定位", "对比 AlphaGraph 端侧架构路线和定位：核心采用增量图索引与端侧低延迟检索管线。"),
                ("ai_chat", "对比 BetaLedger 端侧架构路线和定位", "对比 BetaLedger 端侧架构路线和定位：聚焦不可变审计日志与多端状态机校验。"),
                ("notes.obsidian", "对比 GammaPulse 端侧架构路线和定位", "对比 GammaPulse 端侧架构路线和定位：专注低功耗端侧事件流采集与离线缓存。"),
                ("notes.obsidian", "对比 AlphaGraph 端侧存储路线和定位补充", "对比 AlphaGraph 端侧架构路线和定位补充说明：验证冷热分层压缩与同步可靠性。"),
            )
        ):
            store.ingest_event(
                _make_ev(
                    f"ev_md_raw_{idx}",
                    source=src,
                    kind="note" if src == "notes.obsidian" else "chat_turn",
                    title=title,
                    text=text,
                    t_start=now - 50_000 + idx * 2_000,
                    episode_id=f"ep_md_raw_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Broad 3-tool query: tangential card must NOT collapse raw_evidence!
        res_broad = mcp_server.execute_recall(
            store,
            query="对比 AlphaGraph BetaLedger GammaPulse 的端侧架构路线和定位",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_broad) <= 1200
        assert res_broad["approx_tokens"] == _wire_tokens(res_broad) <= 1200
        assert len(res_broad.get("raw_evidence") or []) >= 3
        broad_dump = json.dumps(res_broad, ensure_ascii=False)
        assert "AlphaGraph" in broad_dump and "BetaLedger" in broad_dump and "GammaPulse" in broad_dump

        # Focused query matching strong MD card: card survives cleanly within 1200 tokens!
        res_strong = mcp_server.execute_recall(
            store,
            query="SYBIL 商标全球冲突检索结论是什么",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_strong) <= 1200
        assert res_strong["approx_tokens"] == _wire_tokens(res_strong) <= 1200
        md_cards = (res_strong.get("markdown_memory") or {}).get("cards") or []
        assert len(md_cards) >= 1
        assert "SYBIL" in md_cards[0]["title"]


def test_w3f_density_weighted_raw_allocation_preserves_cjk_sibling_beside_english_hits(
    tmp_path: Path,
) -> None:
    """In mixed EN/CJK packs at 1200 tokens, density-proportional allocation keeps a dense CJK
    slot readable alongside lower-density English hits without blowing `max_tokens`."""
    with closing(HubStore(tmp_path / "hub_w3f_density")) as store:
        now = now_ms()
        for i in range(3):
            store.ingest_event(
                _make_ev(
                    f"ev_en_sib_{i}",
                    source="notes.obsidian" if i == 2 else "ai_chat",
                    kind="note" if i == 2 else "chat_turn",
                    title=f"AuroraMesh latency benchmark report {i}",
                    text=(
                        f"AuroraMesh protocol latency report {i}: detailed English profiling metrics "
                        "comparing WAL checkpoint intervals, batch sizes, and memory allocations. " * 4
                    ),
                    t_start=now - 50_000 + i * 3_000,
                    episode_id=f"ep_en_sib_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )
        store.ingest_event(
            _make_ev(
                "ev_zh_dense_sib",
                source="ai_chat",
                kind="chat_turn",
                title="AuroraMesh 中文最终结论",
                text=(
                    "关于 AuroraMesh 协议中文深度复盘记录：经过三轮多端弱网压测与内存占用分析，"
                    "确认瓶颈不在序列化而在重复副本占用预算，最终拍板采用 CJK_DENSE_SIBLING_NEEDLE 策略，"
                    "确保高密度中文摘录在混合语言上下文包中依然保有足够的可读字数与完整结论。"
                ),
                t_start=now - 60_000,
                episode_id="ep_zh_sib",
            ),
            write_l0=False,
            sync_md=False,
        )

        pack = store.get_context_pack(
            query="AuroraMesh latency benchmark 中文最终结论",
            max_tokens=1200,
            agent=True,
        )
        assert pack["approx_tokens"] == estimate_text_tokens(pack["rendered_markdown"]) <= 1200
        assert len(pack["raw_evidence"]) >= 3
        assert "CJK_DENSE_SIBLING_NEEDLE" in pack["rendered_markdown"]
