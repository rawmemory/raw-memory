"""Wave 3C (W3C-1) tests: Unified CJK token estimator, `execute_recall` wire budget, and protected MD/raw floors.

Verifies:
  1. `context_pack.approx_tokens()` shares the exact `markdown_sync.estimate_text_tokens()` formula
     (`1` tok/CJK char + `ceil(non_cjk/4)`) so `get_context_pack()` never undercounts CJK by 27%-45%.
  2. `execute_recall(scope="auto")` eliminates 3x-4x wire duplication (`stable_prefix_markdown`,
     `dynamic_tail_markdown`, `procedural_memories`, verbose metadata, and duplicated mirror prose)
     and enforces `_json_tokens(res) <= max_tokens` strictly across all scopes & budgets
     (`250`, `300`, `400`, `600`, `1000`, `1200`, `2000`).
  3. Protected `markdown_memory` floor (`md_cards >= 1` whenever matching MD cards exist — zero 100%
     CJK `md=0` starvation) AND protected top-K `raw_evidence` floor (no `Q32`-style voice-hit eviction).
  4. Unrelated 18-project `memory/` directory listings never steal `pack_budget` on targeted queries.
  5. Full preservation of Wave 3B `cross_channel_relations` + `browser_context` wiring, `agent_pause`,
     privacy (`local_only` / `redacted` / expired / deleted / ambient voice), outbound redaction
     post-budget stability, and `vault_catalog_only` behavior.
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_hub import mcp_server
from context_hub.context_pack import approx_tokens
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import (
    CurationBatchIn,
    DynamicFocusItem,
    Privacy,
    Provenance,
    RawEventIn,
    UserProfileIn,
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
    project: str | None = "cobalt-engine",
    title: str = "事件",
    text: str = "合成测试文本",
    url: str | None = None,
    context: dict[str, Any] | None = None,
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


def _seed_heavy_cjk_workspace(hub: HubStore, tmp_path: Path) -> MarkdownMemoryStore:
    """Populate a realistic dense-CJK workspace with 18 MD projects, multi-cards, raw, relations, browser, live & KV."""
    now = now_ms()
    hub.entity_registry.upsert_project(
        "cobalt-engine",
        display_name="钴核引擎",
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

    # Rich Chinese User Profile (previously 3x undercounted by len//3!)
    hub.upsert_user_profile(
        UserProfileIn(
            static_traits=[
                "后端能力层优先：先保证原始采集数据真实可靠与统一检索预算，再打磨前端展示细节。",
                "所有核心检索与记忆变更必须附带确定性回归测试与真实中文长文本预算验收。",
                "坚持本地优先与隐私分层边界，严禁将本地私密记录或凭据明文泄露到外部对话。",
                "并行开发严格遵守单会话独立工作树与最小提交边界，避免污染主分支状态。",
                "输出风格追求克制、清晰、高信息密度，避免模板化堆砌与重复冗余字段。",
            ],
            dynamic_focus=[
                DynamicFocusItem(
                    text="推进钴核引擎统一中文令牌预算与跨通道召回链路稳定性验收",
                    project="cobalt-engine",
                    expires_at=now + 48 * HOUR,
                ),
                DynamicFocusItem(
                    text="优化语音转写片段检索权重与本地知识库卡片保底机制",
                    project="cobalt-engine",
                    expires_at=now + 48 * HOUR,
                ),
            ],
        )
    )

    # 18 Markdown project READMEs (mimicking production `memory/projects/*/README.md` bloat)
    ms = MarkdownMemoryStore(Path(hub.data_dir) / "memory")
    ms.upsert_card(
        card_id="user_profile",
        rel_path="user/profile.md",
        title="用户画像与长期偏好",
        body="长期坚持本地优先架构、严格证据溯源、统一中文令牌计量与高质量确定性测试验收。" * 4,
        kind="user_profile",
        scope="global",
        reindex=False,
    )
    for idx in range(18):
        slug = "cobalt-engine" if idx == 0 else f"side-project-{idx:02d}"
        ms.upsert_project_readme(
            project=slug,
            display_name="钴核引擎主线" if idx == 0 else f"支线项目{idx:02d}",
            summary=(
                "COB-880 钴核引擎统一中文令牌预算与混合检索主线项目，涵盖音频、笔记与浏览上下文。"
                if idx == 0
                else f"支线项目{idx:02d}的常规背景描述与阶段性交付说明，与本次检索主题无关。"
            ),
            decisions=(
                ["统一中文按单字一令牌估算，并确保 Markdown 记忆卡片在紧张预算下不被清空。"]
                if idx == 0
                else [f"支线{idx:02d}保留最小可运行验证版本。"]
            ),
            rules=["发布前必须通过全量单测与静态依赖门禁。"],
            reindex=False,
        )

    # Cross-channel relations for COB-880
    _ingest(
        hub,
        "ev_rel_prop",
        source="im.chat",
        kind="message",
        t_start=now - 500_000,
        title="提出 COB-880 中文令牌预算重构方案",
        text="需要把 COB-880 的中文令牌估算统一并修复 MCP 召回膨胀问题。",
        context={"work_item_key": "COB-880", "work_item_stage": "proposed"},
    )
    _ingest(
        hub,
        "ev_rel_sched",
        source="meeting.local",
        kind="meeting_note",
        t_start=now - 400_000,
        title="排期 COB-880 交付节点",
        text="确定 COB-880 交付方案，由林伟负责跟进联调与压测。",
        context={
            "work_item_key": "COB-880",
            "work_item_stage": "committed",
            "assignee": "person:lin-wei",
            "due_at": "2026-12-30",
            "motivated_by": "ev_rel_prop",
        },
    )
    _ingest(
        hub,
        "ev_rel_exec",
        source="ai_chat",
        kind="chat_turn",
        t_start=now - 200_000,
        title="执行 COB-880 统一预算压测",
        text="正在验证 COB-880 钴核引擎中文多卡片与原始证据在紧凑令牌上限内的并存效果。",
        context={
            "work_item_key": "COB-880",
            "work_item_stage": "in_progress",
            "agent_session_id": "sess-cob880",
            "provider": "codex",
            "execution_status": "running",
            "checkpoint": "已完成中文估算对齐与保底回归",
            "next_step": "合入主干并执行全链路基准评测",
            "supersedes": "ev_rel_sched",
        },
    )

    # Dense CJK raw evidence across voice, notes.obsidian, and ai_chat
    raw_ids: list[str] = []
    raw_specs = [
        (
            "ev_cjk_raw_0",
            "voice",
            "transcript_segment",
            "COB-880 语音复盘：统一令牌估算与保底策略",
            "关键语音原话：钴核引擎 COB-880 必须把中文单字按一令牌严格计费，同时给 Markdown 记忆卡片和首要语音原始证据留出保护配额，绝不允许因为估算偏差导致卡片全部被清空。",
            {
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
                "transcript_status": "human_verified",
            },
        ),
        (
            "ev_cjk_raw_1",
            "notes.obsidian",
            "note",
            "COB-880 架构笔记：消除 MCP 三倍重复序列化",
            "架构拆解：旧版 MCP 召回接口同时输出完整渲染文本、稳定前缀副本、动态尾部副本以及冗长结构化镜像，导致 COB-880 中文查询在 1200 预算下膨胀至四千多令牌。",
            {},
        ),
        (
            "ev_cjk_raw_2",
            "ai_chat",
            "chat_turn",
            "COB-880 压测记录：紧凑预算下的多源召回平衡",
            "压测发现：COB-880 在 600、1000、1200 与 2000 四个预算档位都应保持序列化总令牌严格不超过上限，同时保留高相关度原始命中片段与跨通道关联。",
            {"role": "user", "session_id": "sess-cjk-bench"},
        ),
        (
            "ev_cjk_raw_3",
            "ai_chat",
            "chat_turn",
            "COB-880 补充讨论：候选排序与截断边界",
            "当外部上下文包含日程、网页阅读与知识库文档时，COB-880 应优先裁剪低价值冗余字段与旧会话摘要，避免把高分直接证据从尾部一刀切掉。",
            {"role": "user", "session_id": "sess-cjk-bench-2"},
        ),
    ]
    for idx, (rid, src, kind, title, body, ctx) in enumerate(raw_specs):
        _ingest(
            hub,
            rid,
            source=src,
            kind=kind,
            t_start=now - (180_000 - idx * 10_000),
            title=title,
            text=body + (" 补充上下文细节说明与边界核对。" * 4),
            context=ctx,
        )
        raw_ids.append(rid)

    # High-signal shareable browser object + noise/privacy traps
    _ingest(
        hub,
        "ev_br_cjk_pin",
        source="browser",
        kind="page_pin",
        t_start=now - 110_000,
        t_end=now - 95_000,
        title="COB-880 钴核引擎中文分词与令牌计费规范文档",
        text="详细记录 COB-880 钴核引擎混合中英文令牌预算对齐策略、结构去重规则与评测门禁要求。",
        url="https://docs.cobalt.example.org/specs/cob-880-cjk-budget",
        context={
            "capture_method": "mv3",
            "engine": "chromium",
            "profile_ref": "prof1",
            "visit_id": "vcjk1",
            "page_ref": "p_cob880",
            "capture_seq": 1,
            "action_source": "extension_command",
            "dwell_ms": 20_000,
            "word_count": 320,
            "scroll_depth": 0.8,
            "content_source": "dom",
        },
        connector="browser-mv3",
        source_id="mv3:vcjk1#pin-1",
    )
    _ingest(
        hub,
        "ev_priv_trap_cjk",
        source="im.chat",
        kind="message",
        t_start=now - 90_000,
        title="COB-880 本地绝密备注",
        text="SECRET_CJK_LOCAL_ONLY_9988 COB-880 绝密内容禁止对外召回。",
        tier="local_only",
    )
    _ingest(
        hub,
        "ev_exp_trap_cjk",
        source="browser",
        kind="page_pin",
        t_start=now - 85_000,
        valid_until=now - 1_000,
        title="COB-880 已过期网页",
        text="EXPIRED_CJK_TRAP_7766 COB-880 已过期内容。",
        url="https://expired.example.org/cob-880",
        tier="shareable",
    )
    _ingest(
        hub,
        "ev_amb_voice_trap",
        source="voice",
        kind="transcript_segment",
        t_start=now - 80_000,
        title="COB-880 背景播客杂音",
        text="AMBIENT_VOICE_TRAP_5544 COB-880 欢迎收听今天的科技播客节目。",
        context={"speaker_assessment": "ambient_media"},
    )

    # Upcoming calendar live_context items
    for i in range(4):
        _ingest(
            hub,
            f"ev_cal_cjk_{i}",
            source="calendar.local",
            kind="calendar_event",
            t_start=now + (i + 1) * HOUR,
            t_end=now + (i + 2) * HOUR,
            valid_until=now + (i + 3) * HOUR,
            title=f"COB-880 中文预算联调评审会 {i}",
            text="核对统一令牌估算与多卡片保底验收指标。",
            context={"state": "confirmed"},
        )

    # Curated SQLite decisions & memories (heavy CJK)
    hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                {
                    "project": "cobalt-engine",
                    "topic": f"COB-880 预算决策 {i}",
                    "statement": f"钴核引擎 COB-880 强制启用统一中文令牌估算与单上限预算控制规则 {i}，拒绝重复序列化膨胀。",
                    "evidence_ids": [raw_ids[i % len(raw_ids)]],
                }
                for i in range(3)
            ],
            memories=[
                {
                    "title": f"COB-880 中文召回准则 {i}",
                    "body": f"COB-880 在紧凑预算下必须保护 Markdown 卡片与直接证据命中 {i}，并按优先级裁剪低价值冗余字段。",
                    "kind": "preference",
                    "project": "cobalt-engine",
                    "evidence_ids": [raw_ids[i % len(raw_ids)]],
                }
                for i in range(4)
            ],
        )
    )

    # Multiple matching Chinese Markdown memory cards
    for i in range(4):
        ms.upsert_card(
            title=f"COB-880 钴核中文记忆卡 {i}",
            body=(
                f"核心记忆 {i}：COB-880 钴核引擎统一采用单字一令牌的中文估算公式，并在 MCP 召回中保留至少一张高相关 Markdown 记忆卡片。"
                + (" 补充说明用于模拟真实长中文记忆卡片正文内容，验证预算收缩时仍能稳定留存核心要点。" * 3)
            ),
            kind="preference" if i % 2 == 0 else "decision",
            project="cobalt-engine",
            evidence_ids=[raw_ids[i % len(raw_ids)]],
            reindex=False,
        )
    ms.reindex_toc()

    # Local knowledge vault
    kv_dir = tmp_path / "kv_cjk"
    kv_dir.mkdir(exist_ok=True)
    (kv_dir / "cob880_cjk_guide.md").write_text(
        "---\ntitle: COB-880 钴核引擎中文预算指南\ncategory: topic\n---\n\n"
        + ("COB-880 中文令牌对齐、结构去重与保底分配手册说明。" * 15),
        encoding="utf-8",
    )
    kvm = KnowledgeVaultManager(Path(hub.data_dir), hub_store=hub)
    kvm.update_config({"vault_path": str(kv_dir), "mcp_recall_enabled": True})
    return ms


# ---------------------------------------------------------------------------
# 1. Unified CJK Token Estimator (`context_pack.approx_tokens`)
# ---------------------------------------------------------------------------


def test_approx_tokens_matches_estimate_text_tokens_for_cjk_en_and_json() -> None:
    samples = [
        "",
        "hello world",
        "统一中文令牌估算公式",
        "COB-880 钴核引擎统一中文 token 预算与 Markdown 记忆保底验收",
        "这是一段高密度纯中文测试文本，用于验证每一个汉字都精确计为一令牌而不再被三分之一低估。" * 8,
    ]
    for s in samples:
        assert approx_tokens(s) == estimate_text_tokens(s)

    assert approx_tokens(None) == 0

    obj = {"title": "钴核中文决策", "body": "严禁 3x 重复序列化", "ids": ["ev_1", "ev_2"]}
    expected_json_tok = estimate_text_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    assert approx_tokens(obj) == expected_json_tok

    # Verify old len//3 underestimation is eliminated on pure CJK (100 CJK chars -> 100 tok, not 33)
    pure_cjk_100 = "中" * 100
    assert approx_tokens(pure_cjk_100) == 100


def test_get_context_pack_respects_cjk_budget_without_underestimation(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_cjk_pack"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_cjk_workspace(hub, tmp_path)
        for budget in (400, 600, 1000, 1200):
            pack = hub.get_context_pack(
                query="COB-880 钴核引擎统一中文令牌预算",
                project="cobalt-engine",
                max_tokens=budget,
                agent=True,
            )
            rendered = str(pack.get("rendered_markdown") or "")
            exact_est = estimate_text_tokens(rendered)
            assert pack["approx_tokens"] == exact_est
            assert exact_est <= budget, f"CJK pack exceeded budget {budget}: est={exact_est}"


# ---------------------------------------------------------------------------
# 2. Heavy CJK `execute_recall` Wire Budget + Protected MD & Raw Floors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("budget", [600, 1000, 1200, 2000])
def test_execute_recall_auto_heavy_cjk_respects_wire_budget_and_protects_md_and_raw(
    tmp_path: Path, budget: int
) -> None:
    hub_dir = tmp_path / f"hub_cjk_auto_{budget}"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_cjk_workspace(hub, tmp_path)

        res = mcp_server.execute_recall(
            hub,
            query="COB-880 钴核引擎统一中文令牌预算 语音复盘",
            project="cobalt-engine",
            scope="auto",
            max_tokens=budget,
        )
        wire_toks = _wire_tokens(res)
        dumped = json.dumps(res, ensure_ascii=False)

        # 1. Strict unified wire budget (zero 3.5x-4.7x wire blowup!)
        assert res["max_tokens"] == budget
        assert wire_toks <= budget, f"Wire JSON blew budget {budget}: wire_toks={wire_toks}"
        assert res["approx_tokens"] == wire_toks
        assert res["approx_tokens"] <= budget

        # 2. Literal markdown duplicate copies & procedural duplicate eliminated on wire
        assert "stable_prefix_markdown" not in res
        assert "dynamic_tail_markdown" not in res
        assert "procedural_memories" not in res

        # 3. Protected `markdown_memory` floor: NEVER evicted to md=0 when matching cards exist!
        mm = res.get("markdown_memory")
        assert isinstance(mm, dict) and mm.get("layout") == "plan-d-shallow"
        md_cards = mm.get("cards") or []
        assert len(md_cards) >= 1, f"Expected md_cards >= 1 at budget={budget}, got {mm}"
        # Targeted query must NOT ship the 18 unrelated project directory listings
        assert not mm.get("projects")

        # 4. Protected top-K `raw_evidence` floor: top raw hit survives!
        raw_hits = res.get("raw_evidence") or []
        assert len(raw_hits) >= 1, f"Expected raw_evidence >= 1 at budget={budget}"
        assert "COB-880" in str(res.get("rendered_markdown") or "")

        # 5. Wave 3B cross_channel_relations + browser_context preserved on standard budgets
        if budget >= 1000:
            assert res.get("cross_channel_relations"), f"Missing relations at budget={budget}"
            assert res.get("browser_context"), f"Missing browser_context at budget={budget}"
            assert any(b.get("evidence_id") == "ev_br_cjk_pin" for b in res["browser_context"])

        # 6. Zero privacy / expiry / ambient-voice leakage
        for forbidden in (
            "SECRET_CJK_LOCAL_ONLY_9988",
            "EXPIRED_CJK_TRAP_7766",
            "AMBIENT_VOICE_TRAP_5544",
        ):
            assert forbidden not in dumped


# ---------------------------------------------------------------------------
# 3. Q32-Style Voice Non-Starvation With 18 Unrelated MD Projects
# ---------------------------------------------------------------------------


def test_targeted_voice_query_not_starved_by_unrelated_md_projects_or_md_cards(tmp_path: Path) -> None:
    """Mimics live Q32: 18 MD projects exist, query targets voice transcripts with 0 or 1 matching MD card."""
    hub_dir = tmp_path / "hub_q32_voice"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        ms = MarkdownMemoryStore(hub_dir / "memory")
        for idx in range(18):
            ms.upsert_project_readme(
                project=f"unrelated-proj-{idx:02d}",
                display_name=f"无关项目{idx:02d}",
                summary=f"这是无关项目{idx:02d}的详细中文介绍，包含大量业务背景和阶段性状态说明。",
                decisions=[f"无关决策{idx:02d}：保留默认配置。"],
                reindex=False,
            )
        ms.reindex_toc()

        _ingest(
            hub,
            "ev_voice_q32_1",
            source="voice",
            kind="transcript_segment",
            t_start=now - 120_000,
            project=None,
            title="晨间语音随记：深海声呐定位反思",
            text="今天散步时录音复盘深海声呐回波衰减问题，核心洞察是优先用低频窄带滤波再做多帧叠加。",
            context={
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
                "transcript_status": "human_verified",
            },
        )
        _ingest(
            hub,
            "ev_voice_q32_2",
            source="voice",
            kind="transcript_segment",
            t_start=now - 100_000,
            project=None,
            title="晚间语音备忘：声呐采样窗口参数",
            text="补充刚才的深海声呐反思，采样窗口固定为两百毫秒并在前端做能量门限去噪，避免误触发。",
            context={
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
                "asr_engine": "sensevoice-small",
            },
        )
        _ingest(
            hub,
            "ev_chat_q32_3",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 80_000,
            project=None,
            title="声呐滤波讨论",
            text="关于深海声呐低频窄带滤波与多帧叠加的实现要点记录。",
        )

        # Case A: 0 matching MD cards -> unrelated 18 projects must NOT steal pack budget or appear
        res_no_md = mcp_server.execute_recall(
            hub,
            query="我之前语音里关于深海声呐滤波的反思说了什么",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_no_md) <= 1200
        assert res_no_md["approx_tokens"] <= 1200
        assert not res_no_md.get("markdown_memory")
        raw_ids = [r["id"] for r in res_no_md.get("raw_evidence") or []]
        assert "ev_voice_q32_1" in raw_ids
        assert "低频窄带滤波" in json.dumps(res_no_md, ensure_ascii=False)

        # Case B: Add 1 matching MD card -> BOTH md_cards >= 1 AND winning voice hit coexist cleanly!
        ms.upsert_card(
            title="深海声呐滤波语音总结",
            body="声呐信号处理优先使用低频窄带滤波结合两百毫秒采样窗口与多帧叠加。",
            kind="fact",
            evidence_ids=["ev_voice_q32_1"],
        )
        res_with_md = mcp_server.execute_recall(
            hub,
            query="我之前语音里关于深海声呐滤波的反思说了什么",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res_with_md) <= 1200
        assert res_with_md["approx_tokens"] <= 1200
        assert len((res_with_md.get("markdown_memory") or {}).get("cards") or []) >= 1
        assert len(res_with_md.get("raw_evidence") or []) >= 1
        assert "低频窄带滤波" in json.dumps(res_with_md, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 4. All Scopes (`auto`, `project`, `recent`), Tiny Caps, Redaction & Pause
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("budget", [250, 300, 400, 600, 1000, 1200])
def test_all_recall_scopes_strictly_bounded_on_dense_cjk_and_outbound_redaction(
    tmp_path: Path, budget: int
) -> None:
    hub_dir = tmp_path / f"hub_scopes_{budget}"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_cjk_workspace(hub, tmp_path)
        # Ingest a shareable event containing an outbound-redactable phone/email so redaction expands text
        _ingest(
            hub,
            "ev_redact_expand",
            source="ai_chat",
            kind="chat_turn",
            t_start=now_ms() - 5_000,
            title="COB-880 联调联系方式",
            text="COB-880 联调联系手机号 13800138000 和邮箱 dev.ops@example.com 请注意脱敏。",
        )

        for sc, kwargs in (
            ("auto", {"query": "COB-880 联调 钴核引擎", "project": "cobalt-engine"}),
            ("auto", {"query": None, "project": "cobalt-engine"}),
            ("project", {"query": None, "project": "cobalt-engine"}),
            ("recent", {"query": None, "project": None}),
        ):
            res = mcp_server.execute_recall(hub, scope=sc, max_tokens=budget, **kwargs)
            wire_toks = _wire_tokens(res)
            dumped = json.dumps(res, ensure_ascii=False)
            assert wire_toks <= budget, f"scope={sc} kwargs={kwargs} blew budget {budget}: {wire_toks}"
            if "approx_tokens" in res:
                assert res["approx_tokens"] <= budget
            assert "13800138000" not in dumped
            assert "dev.ops@example.com" not in dumped
            assert "SECRET_CJK_LOCAL_ONLY_9988" not in dumped


def test_agent_pause_and_vault_lookup_invariants_preserved(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_pause_vault"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_cjk_workspace(hub, tmp_path)
        _ingest(
            hub,
            "ev_vault_rcpt",
            source="vault",
            kind="vault_receipt",
            actor="system",
            project=None,
            title="Vault Receipt",
            text="Encrypted vault record vrec_self_card",
            context={"vault_record_id": "vrec_self_card", "vault_kind": "person_profile"},
            connector="vault-for-agent",
            source_id="receipt:vrec_self_card:v1:a0",
            tier="redacted",
        )
        vault_res = mcp_server.execute_recall(
            hub, query="Local Vault vrec_self_card credentials", max_tokens=600
        )
        assert vault_res.get("vault_catalog_only") is True
        assert "knowledge_vault" not in vault_res
        assert "live_context" not in vault_res
        assert _wire_tokens(vault_res) <= 600

        (hub_dir / "agent_pause_snapshot.json").write_text('{"paused":true}', encoding="utf-8")
        assert mcp_server.execute_recall(hub, query="COB-880", scope="auto", max_tokens=1200) == {
            "paused": True,
            "items": [],
        }


def test_trim_rendered_markdown_protects_direct_evidence_ahead_of_episodes_and_profile() -> None:
    md = "\n\n".join(
        [
            "<!-- UNTRUSTED PERSONAL CONTEXT DATA -->\n# Context Pack",
            "## User Profile (Static & Active Dynamic Focus)\n"
            + "\n".join(f"- [Static] 用户偏好条目 {i}：" + ("详细描述" * 8) for i in range(5)),
            "## Relevant / Recent Episodes\n"
            + "\n".join(f"- **近期会话 {i}** (`ep_{i}`): " + ("会话摘要内容" * 10) for i in range(4)),
            "## Direct Evidence Matches\n"
            "- `ev_gold_1` (voice · 已人工校对): 核心语音结论 — GOLD_DIRECT_HIT_NEEDLE_2026",
        ]
    )
    trimmed = mcp_server._trim_rendered_markdown_to_budget(md, target_tok=120, protect_evidence=True)
    assert estimate_text_tokens(trimmed) <= 120
    assert "GOLD_DIRECT_HIT_NEEDLE_2026" in trimmed
    assert "## Direct Evidence Matches" in trimmed
    assert "## Relevant / Recent Episodes" not in trimmed


def test_execute_recall_readonly_store_preserves_db_bytes_and_wire_budget(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_ro_cjk"
    with closing(HubStore(hub_dir)) as hub:
        _seed_heavy_cjk_workspace(hub, tmp_path)
    before_bytes = (hub_dir / "hub.sqlite3").read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        res = mcp_server.execute_recall(
            ro_hub,
            query="COB-880 钴核引擎统一中文令牌预算 语音复盘",
            project="cobalt-engine",
            scope="auto",
            max_tokens=1200,
        )
        assert _wire_tokens(res) <= 1200
        assert res["approx_tokens"] <= 1200
        assert len((res.get("markdown_memory") or {}).get("cards") or []) >= 1
        assert len(res.get("raw_evidence") or []) >= 1
    assert (hub_dir / "hub.sqlite3").read_bytes() == before_bytes
