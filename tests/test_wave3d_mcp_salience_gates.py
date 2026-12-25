"""Wave 3D (W3D-1) tests: Supplemental recall salience gates & conditional protection floors.

Verifies root-cause fixes for live `personal_bench_v1` regressions (`#155` & `#156`):
  1. `browser_context.recall_high_signal_objects` rejects weak stopword/substring/1-bigram/
     generic-word noise when `query` is provided, preserves genuinely relevant hits with
     normalized `relevance_score` & `strong_match`, and ranks title hits ahead of snippet-only hits.
  2. `relations.recall_compact_relations` rejects weak single-token/stage-substring/prefix/
     generic-bigram noise when `query` is provided while preserving exact tracker keys, PR refs,
     anchors, emails, person IDs, person names, and multi-term matches with clean salience signals.
  3. `md_memory_bridge.recall_markdown_memory` stops 1-bigram / generic-word / platform-only
     overlap across 51 Markdown cards from attaching unrelated cards to factual/voice/research
     queries while keeping genuinely relevant Markdown cards firing reliably.
  4. `mcp_server._enforce_unified_recall_budget` & `execute_recall` make `min_br`, `min_wk`,
     and `protect_md_floor` strictly conditional on strong query relevance so weak supplemental
     blocks NEVER starve `episodes`, `memories`, `active_decisions`, `raw_evidence`, or
     `rendered_markdown` (reproducing Q10/Q30/Q27/Q32-style 1200-token scenarios while
     preserving high-salience coexistence, strict `<= max_tokens`, read-only DB byte-identity,
     `agent_pause`, and `vault_catalog_only`).
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import browser_context, mcp_server, md_memory_bridge, relations
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import (
    CurationBatchIn,
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore

HOUR = 3_600_000


def _wire_tokens(obj: Any) -> int:
    return estimate_text_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    t_start: int | None = None,
    t_end: int | None = None,
    actor: str | None = "self",
    project: str | None = None,
    title: str = "事件",
    text: str = "合成测试文本",
    url: str | None = None,
    context: dict[str, Any] | None = None,
    anchors: list[str] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    connector: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"title": title, "text": text}
    if url:
        content["url"] = url
        content["url_norm"] = url
    return store.ingest_event(
        RawEventIn(
            id=ev_id,
            source=source,
            kind=kind,
            t_start=t_start if t_start is not None else now_ms() - 10_000,
            t_end=t_end,
            actor=actor,
            project=project,
            valid_until=valid_until,
            content=content,
            context=context or {},
            anchors=anchors or [],
            provenance=Provenance(
                connector=connector or f"test/{source}",
                source_id=source_id or f"src:{ev_id}",
                locator=url,
            ),
            privacy=Privacy(tier=tier),
        ),
        write_l0=False,
        sync_md=False,
    )


def _seed_51_cjk_markdown_cards(ms: MarkdownMemoryStore) -> None:
    """Seed 51 realistic Chinese/bilingual Markdown cards mimicking live `memory/` scale."""
    ms.upsert_card(
        card_id="user_profile",
        rel_path="user/profile.md",
        title="用户画像与长期工程偏好",
        body="后端能力层优先：先保证原始数据可靠，再用确定性评测验收记忆质量，最后打磨展示层。",
        kind="user_profile",
        scope="global",
        reindex=False,
    )
    specific_cards = [
        (
            "产品设计原则与日常反思",
            "定期复盘产品设计与日常工作反思，坚持高标准视觉与克制交互方案。",
            "workflow",
            None,
        ),
        (
            "录音说话人识别方案",
            "语音说话人识别不能仅依赖声纹特征，必须引入语言模型结合对话语境做多因子联合决策。",
            "decision",
            "record-for-agent",
        ),
        (
            "知识库与笔记整理规范",
            "日常笔记和 Obsidian 文档整理流程，把常用笔记归档到统一目录并定期审查。",
            "workflow",
            None,
        ),
        (
            "工程规范与代码审查阈值",
            "测试覆盖率阈值与静态检查标准，所有代码合入前需要完成审查并达到质量阈值。",
            "preference",
            None,
        ),
        (
            "通用产品设计方案原则",
            "产品设计方案与评审流程：涉及布局变更须先看可视化对照稿，保持全站统一视觉基准。",
            "preference",
            None,
        ),
        (
            "产品需求文档编写材料清单",
            "整理产品需求文档与评审材料的通用清单，覆盖背景、非目标与验收指标。",
            "workflow",
            None,
        ),
        (
            "Fudo 开篇问卷采用临床量表",
            "Fudo 移动端弃用普通自编开篇问卷，全面采用同行评审的权威 PPCS-6 临床六维量表。",
            "decision",
            "fudo",
        ),
        (
            "SYBIL 商标全球冲突检索结论",
            "检索 USPTO、EUIPO 与 TMview 确认精确同名商标 SYBIL 在第 9 类存在冲突风险。",
            "fact",
            None,
        ),
        (
            "iOS 客户端提审节奏与隐私政策",
            "等待版本更新完成后以更完备的 iOS 版本提交审核，并统一官网与 App 隐私政策。",
            "decision",
            "heyso",
        ),
        (
            "AI Claims Radar 策展数据集规范",
            "AI Claims Radar 将核验完成的结构化评测数据集发布至零私密版权原文泄露的纯净仓库。",
            "decision",
            "ai-claims-radar",
        ),
    ]
    for title, body, kind, proj in specific_cards:
        ms.upsert_card(title=title, body=body, kind=kind, project=proj, reindex=False)

    # Fill up to 51 active cards with realistic noisy engineering/product/workflow cards
    for idx in range(40):
        ms.upsert_card(
            title=f"通用工程与产品工作流卡片 {idx:02d}",
            body=(
                f"工作流卡片 {idx:02d}：覆盖产品设计方案、系统架构、开发测试流程、语音与笔记整理、"
                "Obsidian 知识库同步、iOS 与 macOS 工具链维护以及日常复盘反思规则。"
            ),
            kind="preference" if idx % 2 == 0 else "workflow",
            project=f"side-proj-{idx % 12:02d}" if idx % 3 == 0 else None,
            reindex=False,
        )
    ms.reindex_toc()


# ---------------------------------------------------------------------------
# 1. `browser_context.recall_high_signal_objects` Salience & Coverage Gates
# ---------------------------------------------------------------------------


def test_browser_context_salience_gates_reject_noise_and_score_strong_hits(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_br_salience"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        # Unrelated browser pins that previously matched stopwords ("in"/"ai"), generic CJK ("方案"/"反思"),
        # 1-bigram overlap ("阈值"/"声呐"), or platform-only tokens ("obsidian"/"github").
        noisy_pages = [
            (
                "ev_br_noise_mail",
                "Daily Mail Inbox & Main Dashboard",
                "Check main detail container in index and linkedin updates for daily workflow.",
                "https://mail.example.org/main/index",
                now - 50_000,
            ),
            (
                "ev_br_noise_reflect",
                "产品设计方案与日常反思总结",
                "关于语音产品设计与团队日常反思复盘的通用方案文章，涵盖阈值设置与流程规范。",
                "https://blog.example.org/product-reflection",
                now - 45_000,
            ),
            (
                "ev_br_noise_obsidian",
                "Obsidian 插件安装与同步指南",
                "介绍 Obsidian 常用插件、笔记目录配置以及移动端同步技巧。",
                "https://notes.example.org/obsidian-plugins",
                now - 40_000,
            ),
            (
                "ev_br_noise_single_bg",
                "声呐设备入门百科简介",
                "介绍民用渔业声呐硬件的基础原理与常见型号参数。",
                "https://wiki.example.org/sonar-basics",
                now - 35_000,
            ),
        ]
        for rid, title, text, url, ts in noisy_pages:
            _ingest(
                hub,
                rid,
                source="browser",
                kind="page_pin",
                t_start=ts,
                t_end=ts + 5_000,
                title=title,
                text=text,
                url=url,
                context={
                    "capture_method": "mv3",
                    "engine": "chromium",
                    "profile_ref": "prof1",
                    "visit_id": f"v_{rid}",
                    "page_ref": f"p_{rid}",
                    "action_source": "extension_command",
                    "word_count": 200,
                },
                connector="browser-mv3",
                source_id=f"mv3:v_{rid}#pin-1",
            )

        # Two genuinely relevant browser pins: one title hit (older) vs one snippet-only hit (newer)
        _ingest(
            hub,
            "ev_br_cob_title",
            source="browser",
            kind="page_pin",
            t_start=now - 200_000,
            t_end=now - 190_000,
            project="cobalt-engine",
            title="COB-512 分布式共识与锁超时设计规范",
            text="详细说明 COB-512 分布式共识状态机与原子锁超时参数。",
            url="https://docs.cobalt.example.org/specs/cob-512",
            context={
                "capture_method": "mv3",
                "engine": "chromium",
                "profile_ref": "prof1",
                "visit_id": "v_cob_t",
                "page_ref": "p_cob_t",
                "action_source": "extension_command",
                "word_count": 300,
            },
            connector="browser-mv3",
            source_id="mv3:v_cob_t#pin-1",
        )
        _ingest(
            hub,
            "ev_br_cob_snippet",
            source="browser",
            kind="page_pin",
            t_start=now - 20_000,
            t_end=now - 15_000,
            project="cobalt-engine",
            title="Weekly Engineering Scratchpad",
            text="Follow-up note referencing COB-512 timeout budget verification.",
            url="https://scratch.example.org/weekly",
            context={
                "capture_method": "mv3",
                "engine": "chromium",
                "profile_ref": "prof1",
                "visit_id": "v_cob_s",
                "page_ref": "p_cob_s",
                "action_source": "extension_command",
                "word_count": 150,
            },
            connector="browser-mv3",
            source_id="mv3:v_cob_s#pin-1",
        )

        with hub.read_snapshot() as conn:
            # 1. Stopword / substring trap ("AI" must NOT match "main"/"detail"/"mail"; "in" must NOT match "inbox")
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="AI latency benchmark in Rust", days=0
                )
                == []
            )
            # 2. Generic CJK + 1-bigram overlap ("深海声呐滤波" vs "声呐" only 1/5 bigrams, "语音"/"反思" generic)
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="我之前语音里关于深海声呐滤波的反思说了什么", days=0
                )
                == []
            )
            # 3. 1-bigram overlap ("阈值" out of "量子纠错码表面码阈值")
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="之前聊过的量子纠错码表面码阈值怎么算", days=0
                )
                == []
            )
            # 4. Platform-only overlap ("Obsidian" alone must NOT match unrelated Obsidian plugin page)
            assert (
                browser_context.recall_high_signal_objects(
                    conn, query="之前在 Obsidian 笔记里记的冷门天体物理公式是什么", days=0
                )
                == []
            )
            # 5. Genuine tracker-key query hits BOTH COB-512 pages, ranks title hit #1 with strong_match=True
            cob_hits = browser_context.recall_high_signal_objects(conn, query="COB-512", days=0)
            assert [h["evidence_id"] for h in cob_hits] == ["ev_br_cob_title", "ev_br_cob_snippet"]
            assert cob_hits[0]["strong_match"] is True
            assert 0.85 < cob_hits[0]["relevance_score"] <= 1.0
            assert cob_hits[0]["relevance_score"] > cob_hits[1]["relevance_score"]

            # 6. Genuine Chinese multi-concept topic match fires with strong_match=True
            zh_hits = browser_context.recall_high_signal_objects(
                conn, query="分布式共识 锁超时设计规范", days=0
            )
            assert len(zh_hits) == 1
            assert zh_hits[0]["evidence_id"] == "ev_br_cob_title"
            assert zh_hits[0]["strong_match"] is True
            assert zh_hits[0]["relevance_score"] >= 0.7

            # 7. Exact domain match fires cleanly
            dom_hits = browser_context.recall_high_signal_objects(
                conn, query="docs.cobalt.example.org", days=0
            )
            assert len(dom_hits) == 1
            assert dom_hits[0]["evidence_id"] == "ev_br_cob_title"
            assert dom_hits[0]["strong_match"] is True


# ---------------------------------------------------------------------------
# 2. `relations.recall_compact_relations` Salience & Coverage Gates
# ---------------------------------------------------------------------------


def test_relations_salience_gates_reject_weak_matches_and_preserve_structured_and_multi_term(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_rel_salience"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        hub.entity_registry.upsert_project(
            "cobalt-engine",
            display_name="Cobalt Engine",
            repos=["acme/cobalt-engine"],
            issue_prefixes=["COB-"],
        )
        hub.entity_registry.upsert_person(
            "person:lin-wei",
            display_name="林伟",
            emails=["linwei@example.com"],
            confirmed=True,
        )
        hub.project_resolver.reload_aliases()

        # Unrelated work item with generic CJK words & stage="in_progress"
        _ingest(
            hub,
            "ev_rel_unrelated",
            source="dev.issues",
            kind="issue",
            t_start=now - 100_000,
            project="other-app",
            title="更新产品配置方案与测试阈值流程",
            text="正在推进日常工作方案更新与状态检查。",
            context={
                "work_item_key": "OTH-101",
                "work_item_stage": "in_progress",
                "agent_session_id": "sess-oth101",
                "provider": "codex",
                "execution_status": "running",
                "checkpoint": "检查配置文件状态",
            },
        )
        # Genuine work item with tracker key, PR ref, anchor, assignee, and CJK/EN topic
        _ingest(
            hub,
            "ev_rel_real",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 80_000,
            project="cobalt-engine",
            title="实现 COB-618 分布式令牌锁超时机制",
            text="林伟正在实现 acme/cobalt-engine#618 的分布式令牌锁超时与原子续租逻辑。",
            anchors=["commit:deadbeef1234"],
            context={
                "work_item_key": "COB-618",
                "work_item_stage": "in_progress",
                "assignee": "person:lin-wei",
                "agent_session_id": "sess-cob618",
                "provider": "codex",
                "execution_status": "running",
                "checkpoint": "令牌锁单测通过",
                "next_step": "合入 PR #618",
            },
        )

        # 1. Weak stopword ("in" must NOT match "in_progress"), prefix ("work"/"session"), generic CJK ("方案"/"阈值")
        for weak_q in (
            "Check progress in Rust compiler",
            "How does my work session run on macOS",
            "我之前语音里关于深海声呐滤波的反思方案说了什么",
            "之前聊过的量子纠错码表面码阈值怎么算",
            "上次聊的关于香港银行开户的流程和材料是什么",
        ):
            res_weak = relations.recall_compact_relations(hub, query=weak_q, agent=True)
            assert res_weak == {}, f"Weak query {weak_q!r} should return empty relations, got {res_weak}"

        # 2. Exact tracker key -> strong_match=True, relevance_score=1.0
        res_tk = relations.recall_compact_relations(hub, query="COB-618 状态怎么样", agent=True)
        assert res_tk.get("strong_match") is True
        assert res_tk.get("relevance_score") == 1.0
        assert any(w["work_item_key"] == "work_item:COB-618" for w in res_tk.get("work_items") or [])

        # 3. Exact anchor -> strong_match=True
        res_anc = relations.recall_compact_relations(hub, query="commit:deadbeef1234", agent=True)
        assert res_anc.get("strong_match") is True
        assert res_anc.get("work_items")

        # 4. Exact email / person_id -> strong_match=True
        res_email = relations.recall_compact_relations(hub, query="linwei@example.com 负责什么", agent=True)
        assert res_email.get("strong_match") is True
        assert any(w["work_item_key"] == "work_item:COB-618" for w in res_email.get("work_items") or [])

        # 5. Multi-term CJK free-text match -> admitted + strong_match=True
        res_multi = relations.recall_compact_relations(hub, query="分布式令牌锁 超时机制", agent=True)
        assert res_multi.get("strong_match") is True
        assert res_multi.get("relevance_score", 0.0) >= 0.7
        assert any(w["work_item_key"] == "work_item:COB-618" for w in res_multi.get("work_items") or [])

        # 6. Chinese person display name -> admitted + strong_match=True
        res_person = relations.recall_compact_relations(hub, query="林伟 最近负责什么任务", agent=True)
        assert res_person.get("strong_match") is True
        assert any(w["work_item_key"] == "work_item:COB-618" for w in res_person.get("work_items") or [])


# ---------------------------------------------------------------------------
# 3. `md_memory_bridge.recall_markdown_memory` 51-Card Precision & Recall
# ---------------------------------------------------------------------------


def test_markdown_memory_rejects_1_bigram_and_generic_noise_across_51_cards_while_keeping_real_hits(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_51_cards"
    hub_dir.mkdir(parents=True)
    ms = MarkdownMemoryStore(hub_dir / "memory")
    _seed_51_cjk_markdown_cards(ms)
    assert len(ms.list_cards()) >= 51

    # Unrelated factual/voice/research queries MUST return 0 cards (NOT 14/15 weak partial-bigram cards!)
    unrelated_queries = [
        "我之前语音里关于深海声呐滤波的反思说了什么",
        "之前聊过的量子纠错码表面码阈值怎么算",
        "之前在 Obsidian 笔记里记的冷门天体物理公式是什么",
        "上次聊的关于香港银行开户的流程和材料是什么",
        "iOS 上关于夜间模式动画帧率优化的讨论",
    ]
    for q in unrelated_queries:
        res = md_memory_bridge.recall_markdown_memory(hub_dir, query=q, limit=8, max_tokens=1000)
        assert res.get("cards") == [], f"Expected 0 unrelated MD cards for {q!r}, got {res.get('cards')}"
        assert res.get("strong_match") is False

    # Genuinely relevant entity/project/topic queries MUST fire cleanly with strong_match=True!
    relevant_cases = [
        ("SYBIL 商标冲突结论是什么", "SYBIL"),
        ("Fudo 开篇问卷采用什么量表", "Fudo"),
        ("AI Claims Radar 策展数据集规范", "AI Claims Radar"),
        ("录音说话人识别方案怎么决策", "录音说话人识别"),
    ]
    for q, needle in relevant_cases:
        res = md_memory_bridge.recall_markdown_memory(hub_dir, query=q, limit=8, max_tokens=1000)
        cards = res.get("cards") or []
        assert len(cards) >= 1, f"Expected matching MD card for {q!r}"
        assert res.get("strong_match") is True
        assert cards[0].get("strong_match") is True
        assert cards[0].get("relevance_score", 0.0) >= 0.65
        assert needle in cards[0]["title"] or needle in cards[0]["body"]


# ---------------------------------------------------------------------------
# 4. Direct `_enforce_unified_recall_budget` Conditional Floor Order
# ---------------------------------------------------------------------------


def test_enforce_unified_recall_budget_evicts_unprotected_supplemental_before_core_evidence() -> None:
    def _make_payload() -> dict[str, Any]:
        return {
            "max_tokens": 1200,
            "approx_tokens": 1200,
            "episodes": [
                {
                    "id": "ep_gold_q30",
                    "title": "关键产品策略对话复盘",
                    "primary_source": "ai_chat",
                    "summary": "EPISODE_GOLD_NEEDLE_Q30：决定优先落地本地离线检索并保留完整证据片段。",
                }
            ],
            "active_decisions": [
                {
                    "id": "dec_gold_1",
                    "project": "cobalt-engine",
                    "topic": "核心检索决策",
                    "statement": "DECISION_GOLD_NEEDLE：弱相关补充块绝不允许挤出核心证据。",
                    "evidence_ids": ["ev_gold_1"],
                }
            ],
            "memories": [
                {
                    "id": "mem_gold_1",
                    "kind": "preference",
                    "title": "核心记忆偏好",
                    "body": "MEMORY_GOLD_NEEDLE：优先保护直接命中的原始证据和会话摘要。",
                    "evidence_ids": ["ev_gold_1"],
                }
            ],
            "raw_evidence": [
                {
                    "id": "ev_gold_1",
                    "source": "voice",
                    "title": "语音核心复盘",
                    "snippet": "RAW_GOLD_NEEDLE_1：深海声呐回波衰减使用低频窄带滤波与多帧叠加。",
                },
                {
                    "id": "ev_gold_2",
                    "source": "notes.obsidian",
                    "title": "Obsidian 架构笔记",
                    "snippet": "RAW_GOLD_NEEDLE_2：完整保留两百毫秒采样窗口参数与能量门限。",
                },
            ],
            "rendered_markdown": (
                "<!-- UNTRUSTED PERSONAL CONTEXT DATA -->\n# Context Pack\n\n"
                "## Relevant / Recent Episodes\n"
                "- **关键产品策略对话复盘** (`ep_gold_q30`): EPISODE_GOLD_NEEDLE_Q30：决定优先落地本地离线检索并保留完整证据片段。\n\n"
                "## Active Decisions\n"
                "- **核心检索决策**: DECISION_GOLD_NEEDLE：弱相关补充块绝不允许挤出核心证据。\n\n"
                "## Durable Memories\n"
                "- **核心记忆偏好**: MEMORY_GOLD_NEEDLE：优先保护直接命中的原始证据和会话摘要。\n\n"
                "## Direct Evidence Matches\n"
                "- `ev_gold_1` (voice): RAW_GOLD_NEEDLE_1：深海声呐回波衰减使用低频窄带滤波与多帧叠加。"
                + (" 核心上下文背景详情与参数记录。" * 28)
                + "\n- `ev_gold_2` (notes.obsidian): RAW_GOLD_NEEDLE_2：完整保留两百毫秒采样窗口参数与能量门限。"
                + (" 详细实验对比数据与结论验证。" * 28)
            ),
            "browser_context": [
                {
                    "object_id": "br_noise_1",
                    "title": "无关网页：日常工作反思与产品设计模板文章",
                    "url": "https://noise.example.org/unrelated-article",
                    "domain": "noise.example.org",
                    "snippet": "这是一段占用大量令牌的无关网页浏览摘要内容，与当前查询毫无关系。" * 4,
                    "evidence_id": "ev_br_noise",
                }
            ],
            "cross_channel_relations": {
                "work_items": [
                    {
                        "work_item_key": "work_item:NOISE-999",
                        "latest_stage": "in_progress",
                        "latest_title": "无关任务：整理每周会议与通用设计方案",
                        "evidence_ids": ["ev_rel_noise"],
                    }
                ]
            },
            "markdown_memory": {
                "layout": "plan-d-shallow",
                "cards": [
                    {
                        "id": "mem_weak_card",
                        "rel_path": "user/weak.md",
                        "title": "弱相关卡片：日常通用反思",
                        "body": "这是一张仅因单个常见词重叠被召回的弱相关卡片正文内容。" * 4,
                    }
                ],
            },
        }

    # Case A: Unprotected weak supplemental blocks -> MUST be evicted FIRST while core survives!
    weak_payload = _make_payload()
    assert _wire_tokens(weak_payload) > 1200
    mcp_server._enforce_unified_recall_budget(
        weak_payload,
        1200,
        protect_md_floor=False,
        protect_raw_floor=2,
        protect_evidence_md=True,
        protect_browser_floor=False,
        protect_relations_floor=False,
    )
    assert _wire_tokens(weak_payload) <= 1200
    assert weak_payload["approx_tokens"] <= 1200
    assert "browser_context" not in weak_payload
    assert "cross_channel_relations" not in weak_payload
    assert "markdown_memory" not in weak_payload
    assert len(weak_payload["episodes"]) == 1
    assert len(weak_payload["active_decisions"]) == 1
    assert len(weak_payload["memories"]) == 1
    assert len(weak_payload["raw_evidence"]) == 2
    assert "EPISODE_GOLD_NEEDLE_Q30" in weak_payload["rendered_markdown"]
    assert "RAW_GOLD_NEEDLE_1" in weak_payload["rendered_markdown"]
    assert "RAW_GOLD_NEEDLE_2" in weak_payload["rendered_markdown"]

    # Case B: Protected strong supplemental blocks -> top-1 strong items survive within budget!
    strong_payload = _make_payload()
    mcp_server._enforce_unified_recall_budget(
        strong_payload,
        1200,
        protect_md_floor=True,
        protect_raw_floor=2,
        protect_evidence_md=True,
        protect_browser_floor=True,
        protect_relations_floor=True,
    )
    assert _wire_tokens(strong_payload) <= 1200
    assert strong_payload["approx_tokens"] <= 1200
    assert len(strong_payload.get("browser_context") or []) == 1
    assert len((strong_payload.get("cross_channel_relations") or {}).get("work_items") or []) == 1
    assert len((strong_payload.get("markdown_memory") or {}).get("cards") or []) == 1
    assert "RAW_GOLD_NEEDLE_1" in strong_payload["rendered_markdown"]


# ---------------------------------------------------------------------------
# 5. End-to-End Q10 / Q30 / Q27 / Q32 Reproduction + Coexistence & Safety
# ---------------------------------------------------------------------------


def test_execute_recall_q10_q30_q27_q32_scenarios_protect_core_evidence_and_preserve_high_salience(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_w3d_e2e"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        ms = MarkdownMemoryStore(hub_dir / "memory")
        _seed_51_cjk_markdown_cards(ms)

        # Populate unrelated high-signal browser pins & unrelated work items (the exact live traps!)
        for idx in range(4):
            _ingest(
                hub,
                f"ev_bg_br_{idx}",
                source="browser",
                kind="page_pin",
                t_start=now - (50_000 + idx * 1_000),
                t_end=now - (45_000 + idx * 1_000),
                title=f"日常产品设计方案与 Obsidian 反思文章 {idx}",
                text="这是一篇关于日常工作方案、产品反思、语音产品和 Obsidian 笔记流程的长文摘要。" * 3,
                url=f"https://noise.example.org/article-{idx}",
                context={
                    "capture_method": "mv3",
                    "engine": "chromium",
                    "profile_ref": "prof1",
                    "visit_id": f"v_bg_{idx}",
                    "page_ref": f"p_bg_{idx}",
                    "action_source": "extension_command",
                    "word_count": 350,
                },
                connector="browser-mv3",
                source_id=f"mv3:v_bg_{idx}#pin-1",
            )
            _ingest(
                hub,
                f"ev_bg_rel_{idx}",
                source="dev.issues",
                kind="issue",
                t_start=now - (60_000 + idx * 1_000),
                project=f"side-proj-{idx:02d}",
                title=f"日常方案优化与产品测试任务 {idx}",
                text="跟进通用方案评审、文档材料整理和状态更新。",
                context={
                    "work_item_key": f"BG-{100 + idx}",
                    "work_item_stage": "in_progress",
                    "agent_session_id": f"sess-bg-{idx}",
                    "provider": "codex",
                    "execution_status": "running",
                    "checkpoint": "整理常规设计方案与状态",
                },
            )

        # Q10/Q30 winning episodes & ai_chat raw evidence (exact live pattern: episode + 2 ai_chat hits)
        ing_q30_1 = _ingest(
            hub,
            "ev_q30_chat_1",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 180_000,
            title="极地破冰船船体钢材焊接方案讨论",
            text="针对极地破冰船低温脆断问题，决定采用 EH40 低温韧性钢并在焊缝处执行双道预热焊工艺。",
            context={"role": "user", "session_id": "sess-q30"},
        )
        ev_q30_1 = ing_q30_1["event"]["id"]
        ep_q30_id = ing_q30_1.get("episode_id")
        ev_q30_2 = _ingest(
            hub,
            "ev_q30_chat_2",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 170_000,
            title="极地破冰船低温冲击验收参数",
            text="极地破冰船 EH40 焊缝需在零下四十摄氏度夏比冲击试验中达到六十五焦耳吸收功。",
            context={"role": "assistant", "session_id": "sess-q30"},
        )["event"]["id"]
        if ep_q30_id:
            hub.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="test",
                    episodes=[
                        {
                            "episode_id": ep_q30_id,
                            "title": "极地破冰船低温钢材与焊接工艺复盘",
                            "summary": "EP_GOLD_Q30：确定采用 EH40 低温韧性钢、双道预热焊以及零下四十度六十五焦耳冲击验收指标。",
                            "evidence_ids": [ev_q30_1, ev_q30_2],
                        }
                    ],
                )
            )

        # Q27 winning Obsidian notes (two gold notes competing with unrelated Obsidian MD/browser noise)
        _ingest(
            hub,
            "ev_q27_obs_1",
            source="notes.obsidian",
            kind="note",
            t_start=now - 160_000,
            title="白矮星简并压与钱德拉塞卡极限公式笔记",
            text="Obsidian 物理笔记：白矮星电子简并压平衡引力的钱德拉塞卡极限约为一点四四倍太阳质量。",
        )
        _ingest(
            hub,
            "ev_q27_obs_2",
            source="notes.obsidian",
            kind="note",
            t_start=now - 155_000,
            title="天体物理简并态状态方程推导",
            text="超相对论电子气体满足压强正比于密度三分之四次方，对应钱德拉塞卡临界质量推导。",
        )

        # Q32 winning voice transcript (competing with 51 MD cards + unrelated voice/reflection browser/rel noise)
        _ingest(
            hub,
            "ev_q32_voice_gold",
            source="voice",
            kind="transcript_segment",
            t_start=now - 140_000,
            title="晨间语音复盘：深海声呐回波衰减反思",
            text="语音原话：深海声呐回波衰减必须先做低频窄带滤波再结合两百毫秒窗口多帧叠加，才能压住海面混响。",
            context={
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
                "transcript_status": "human_verified",
            },
        )

        # High-salience 4-way topic ("SYBIL 商标冲突") with matching MD + relation + browser + raw
        _ingest(
            hub,
            "ev_sybil_raw",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 120_000,
            project="brand-ops",
            title="SYBIL 商标冲突复核与替代命名",
            text="SYBIL 商标全球冲突检索结论确认第 9 类不可用，需启用备选英文品牌名。",
            context={
                "work_item_key": "BRD-77",
                "work_item_stage": "in_progress",
                "agent_session_id": "sess-sybil",
                "provider": "codex",
                "execution_status": "running",
                "checkpoint": "完成 SYBIL 商标冲突 USPTO 检索",
            },
        )
        _ingest(
            hub,
            "ev_sybil_br",
            source="browser",
            kind="page_pin",
            t_start=now - 115_000,
            t_end=now - 110_000,
            project="brand-ops",
            title="USPTO SYBIL 商标冲突检索结果页",
            text="SYBIL 第 9 类软件与移动应用商标注册冲突记录详情。",
            url="https://tmsearch.uspto.example.org/sybil-class9",
            context={
                "capture_method": "mv3",
                "engine": "chromium",
                "profile_ref": "prof1",
                "visit_id": "v_sybil",
                "page_ref": "p_sybil",
                "action_source": "extension_command",
                "word_count": 210,
            },
            connector="browser-mv3",
            source_id="mv3:v_sybil#pin-1",
        )

        # 1. Q30-style query: unrelated supplemental blocks drop to 0 tok; winning episode & ai_chat survive!
        res_q30 = mcp_server.execute_recall(
            hub,
            query="之前讨论的极地破冰船低温钢材焊接方案和验收参数是什么",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_q30) <= 1200
        assert res_q30["approx_tokens"] == _wire_tokens(res_q30) <= 1200
        assert not res_q30.get("browser_context")
        assert not res_q30.get("cross_channel_relations")
        assert not res_q30.get("markdown_memory")
        q30_dump = json.dumps(res_q30, ensure_ascii=False)
        assert "EH40" in q30_dump
        assert "双道预热焊" in q30_dump
        assert "六十五焦耳" in q30_dump

        # 2. Q27-style Obsidian query: unrelated Obsidian browser/MD noise dropped; gold Obsidian docs survive!
        res_q27 = mcp_server.execute_recall(
            hub,
            query="之前在 Obsidian 笔记里记的白矮星简并压和钱德拉塞卡极限公式是什么",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_q27) <= 1200
        assert res_q27["approx_tokens"] <= 1200
        assert not res_q27.get("browser_context")
        assert not res_q27.get("cross_channel_relations")
        assert not res_q27.get("markdown_memory")
        q27_ids = [r["id"] for r in res_q27.get("raw_evidence") or []]
        assert "ev_q27_obs_1" in q27_ids
        assert "一点四四倍太阳质量" in json.dumps(res_q27, ensure_ascii=False)

        # 3. Q32-style voice query: 0 unrelated supplemental tokens; winning voice turn survives intact!
        res_q32 = mcp_server.execute_recall(
            hub,
            query="我之前语音里关于深海声呐滤波的反思说了什么",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_q32) <= 1200
        assert res_q32["approx_tokens"] <= 1200
        assert not res_q32.get("browser_context")
        assert not res_q32.get("cross_channel_relations")
        assert not res_q32.get("markdown_memory")
        q32_ids = [r["id"] for r in res_q32.get("raw_evidence") or []]
        assert "ev_q32_voice_gold" in q32_ids
        assert "低频窄带滤波" in json.dumps(res_q32, ensure_ascii=False)
        assert "海面混响" in json.dumps(res_q32, ensure_ascii=False)

        # 4. High-salience 4-way match ("SYBIL 商标冲突"): ALL 4 layers coexist strictly within 1200 tokens!
        res_sybil = mcp_server.execute_recall(
            hub,
            query="SYBIL 商标冲突 BRD-77 检索结论",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_sybil) <= 1200
        assert res_sybil["approx_tokens"] <= 1200
        assert len((res_sybil.get("markdown_memory") or {}).get("cards") or []) >= 1
        assert res_sybil.get("cross_channel_relations")
        assert any(
            w["work_item_key"] == "work_item:BRD-77"
            for w in (res_sybil["cross_channel_relations"].get("work_items") or [])
        )
        assert any(b["evidence_id"] == "ev_sybil_br" for b in (res_sybil.get("browser_context") or []))
        assert any(r["id"] == "ev_sybil_raw" for r in (res_sybil.get("raw_evidence") or []))

        # 5. Vault lookup & agent_pause invariants remain airtight
        _ingest(
            hub,
            "ev_vault_w3d",
            source="vault",
            kind="vault_receipt",
            actor="system",
            title="Vault Receipt",
            text="Encrypted vault record vrec_w3d_key",
            context={"vault_record_id": "vrec_w3d_key", "vault_kind": "api_key"},
            connector="vault-for-agent",
            source_id="receipt:vrec_w3d_key:v1:a0",
            tier="redacted",
        )
        res_vault = mcp_server.execute_recall(hub, query="Local Vault vrec_w3d_key", max_tokens=600)
        assert res_vault.get("vault_catalog_only") is True
        assert _wire_tokens(res_vault) <= 600

        # Also commit a curated decision to make sure DB stays untouched in read-only mode
        hub.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "brand-ops",
                        "topic": "SYBIL 命名结论",
                        "statement": "放弃 SYBIL 商标，启用备选英文品牌。",
                        "evidence_ids": ["ev_sybil_raw"],
                    }
                ],
            )
        )

    # 6. Strict read-only DB byte-identity check across both weak-supplemental and strong-salience queries
    before_bytes = (hub_dir / "hub.sqlite3").read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        for q in (
            "我之前语音里关于深海声呐滤波的反思说了什么",
            "SYBIL 商标冲突 BRD-77 检索结论",
        ):
            r = mcp_server.execute_recall(ro_hub, query=q, scope="auto", max_tokens=1200)
            assert _wire_tokens(r) <= 1200
            assert r["approx_tokens"] <= 1200
    assert (hub_dir / "hub.sqlite3").read_bytes() == before_bytes

    # 7. Clean-Room Pause short-circuits immediately
    (hub_dir / "agent_pause_snapshot.json").write_text('{"paused":true}', encoding="utf-8")
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        assert mcp_server.execute_recall(ro_hub, query="SYBIL 商标冲突", max_tokens=1200) == {
            "paused": True,
            "items": [],
        }


@pytest.mark.parametrize("budget", [250, 300, 400, 800, 1200])
def test_enforce_unified_recall_budget_strict_cap_across_all_budget_tiers(budget: int) -> None:
    payload: dict[str, Any] = {
        "max_tokens": budget,
        "approx_tokens": budget,
        "episodes": [{"id": f"ep_{i}", "title": f"会话 {i}", "summary": "中文摘要内容" * 12} for i in range(4)],
        "raw_evidence": [
            {"id": f"ev_{i}", "source": "voice", "title": f"语音 {i}", "snippet": "深海声呐滤波参数" * 10}
            for i in range(4)
        ],
        "rendered_markdown": "# Context Pack\n\n## Direct Evidence Matches\n" + ("- `ev_0`: 核心中文内容说明。\n" * 20),
        "browser_context": [
            {"object_id": "b1", "title": "高相关网页标题", "snippet": "网页摘要详情" * 8, "evidence_id": "ev_b1"}
        ],
        "cross_channel_relations": {
            "work_items": [{"work_item_key": "work_item:COB-1", "latest_title": "任务标题", "evidence_ids": ["ev_r1"]}]
        },
        "markdown_memory": {
            "layout": "plan-d-shallow",
            "cards": [{"id": "c1", "rel_path": "user/c1.md", "title": "记忆卡", "body": "中文记忆正文" * 20}],
        },
    }
    mcp_server._enforce_unified_recall_budget(
        payload,
        budget,
        protect_md_floor=True,
        protect_raw_floor=2 if budget >= 1000 else 1,
        protect_evidence_md=True,
        protect_browser_floor=True,
        protect_relations_floor=True,
    )
    assert _wire_tokens(payload) <= budget
    assert payload["approx_tokens"] == _wire_tokens(payload) <= budget
