"""Wave 3D Recall Snippet Floor, Source Diversity & Legacy `raw_fts` Dedup Tests.

Covers:
  - W3D-2: Readable CJK snippet floor (`>= 200-240` chars for top-2 dense CJK hits in
           `get_context_pack`, preferring 2-3 readable query-centered excerpts over 4
           over-clipped ~100-char stubs), 373-char CJK voice turn surviving untruncated
           in `get_context_pack(max_tokens=1200)`, and strict honest 1x CJK token budget
           (`approx_tokens == estimate_text_tokens(rendered_markdown) <= max_tokens`).
  - W3D-3: Conservative `_diversify_scored_or` & `_diversify_pack_raw_by_source` (never
           displacing rank `#0` or `#1` with a strictly lower-salience secondary source,
           strict `>= 0.80x` threshold for slots `#2+`, and coherent local-window salience
           for long documents so scattered Obsidian docs don't regress `Q28`/`Q29` while
           focused `Q27` Obsidian hits stay strong).
  - Legacy Multi-Row `raw_fts` Dedup: Bounded, lock-safe, idempotent
    `HubStore.dedup_legacy_raw_fts_incremental(limit=200, time_budget_s=5.0)` collapsing
    pre-W3C duplicate `raw_fts` rows to 1 canonical row + syncing `raw_fts_rowids` while
    leaving `raw_chunks_fts` and privacy invariants intact, and becoming a 0-write no-op
    once `multi_row_raw_ids == 0`.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest

from context_hub.blob_store import INLINE_BODY_LIMIT
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.models import (
    CurationBatchIn,
    DynamicFocusItem,
    MemoryCurationIn,
    RawEventIn,
    UserProfileIn,
    now_ms,
)
from context_hub.store import HubStore, HubStoreError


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
# W3D-2: Readable CJK Snippet Floor & 373-char CJK Voice Turn Survival
# ---------------------------------------------------------------------------


def test_w3d2_cjk_snippet_floor_prefers_2_to_3_readable_excerpts_over_4_clipped_stubs(
    tmp_path: Path,
) -> None:
    """Under honest 1x CJK token counting at max_tokens=1200, emit 2-3 readable >=200-char
    excerpts rather than squeezing 4 raw hits down to 96-140 char stubs."""
    with closing(HubStore(tmp_path / "hub_w3d2_floor")) as store:
        now = now_ms()
        store.upsert_user_profile(
            UserProfileIn(
                static_traits=[
                    "端侧个人记忆基础设施架构师，关注真实评测与低延迟检索",
                    "偏好中文结构化技术复盘，拒绝空泛套话",
                ],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="推进 Wave 3D 中文召回片段保底宽度与排序稳定修复",
                        project="raw-memory",
                        expires_at=now + 86_400_000,
                    )
                ],
            )
        )

        # Seed 6 unmatched global memories to mirror a realistic populated user DB
        seed_id = store.ingest_event(
            _make_ev(
                "ev_seed_global",
                source="notes.manual",
                kind="note",
                title="全局偏好初始化",
                text="日常工程规范与个人沟通偏好基线记录。",
                t_start=now - 900_000,
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test-curator",
                memories=[
                    MemoryCurationIn(
                        title=f"全局开发规范偏好{i:02d}",
                        body=(
                            f"第{i:02d}条个人工作流规则：所有代码改动必须在独立工作树中完成，"
                            "禁止直接覆盖主分支并且提交前运行完整自动化验收套件。"
                        ),
                        kind="preference",
                        scope="global",
                        evidence_ids=[seed_id],
                    )
                    for i in range(6)
                ],
            ),
            sync_md=False,
        )

        # Seed 4 dense CJK chat turns (~520 chars each) where the answer clause sits ~110 chars
        # after the matched query phrase — a 100-char stub would sever the answer clause!
        answers = [
            "核心落地方案采用双阶段冷热索引分离与每槽位最小二百二十字可读保底",
            "端侧缓存淘汰策略改为按语义簇权重与最近访问时间联合打分",
            "跨端同步冲突仲裁默认保留最新用户手工确认版本并记录不可变审计日志",
            "低信噪比浏览器首页流在召回阶段直接降权避免挤占有效对话片段",
        ]
        for idx, ans in enumerate(answers):
            body = (
                "前置背景讨论：本周我们回顾了多端个人上下文采集链路在中文长对话与语音转写下的整体表现，"
                "重点梳理了高密度中文文本在严格一比一令牌计数下的预算分配问题与边界条件。"
                f"关于星穹检索架构的中文片段截断与预算治理第{idx}轮深入分析："
                "如果我们把剩余预算机械平分给四个候选槽位，每条片段会被压扁到不足一百二十个汉字，"
                "导致真正包含技术决策与关键参数的下半句被提前腰斩。"
                f"因此本轮确定的最终结论是：{ans}。"
                "补充说明：后续所有端到端回归测试都必须校验实际渲染出的中文令牌数严格不超过上限，"
                "并且确认答案从句完整保留在上下文包的正文摘录里，不得依赖再次展开原文才能读懂核心结论。"
            )
            store.ingest_event(
                _make_ev(
                    f"ev_cjk_dense_{idx}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="assistant" if idx == 0 else "self",
                    title=f"星穹检索架构中文片段预算治理讨论 {idx}",
                    text=body,
                    t_start=now - 120_000 + idx * 5_000,
                    episode_id=f"ep_cjk_dense_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        q = "星穹检索架构的中文片段截断与预算治理最终结论是什么"
        pack = store.get_context_pack(query=q, max_tokens=1200, agent=True)

        rendered = str(pack["rendered_markdown"])
        exact_tok = estimate_text_tokens(rendered)
        assert pack["approx_tokens"] == exact_tok
        assert exact_tok <= 1200

        raw_ev = pack["raw_evidence"]
        assert 2 <= len(raw_ev) <= 3, (
            f"Expected 2-3 readable CJK excerpts instead of 4 clipped stubs, got {len(raw_ev)}"
        )
        for rank in range(2):
            snip = str(raw_ev[rank]["snippet"])
            assert len(snip) >= 200, (
                f"Top-{rank} dense CJK snippet over-clipped to {len(snip)} chars (< 200): {snip!r}"
            )
        # At least one top answer clause must survive intact in rendered_markdown
        assert any(ans in rendered for ans in answers[:2]), (
            f"Answer clauses truncated out of rendered_markdown: {[r['snippet'] for r in raw_ev]}"
        )


def test_w3d2_373_char_cjk_voice_turn_survives_untruncated_in_1200_pack(tmp_path: Path) -> None:
    """Reproduces live Q32: a 373-char CJK voice turn must survive UNTRUNCATED in
    `get_context_pack(max_tokens=1200)` with its tail answer clause intact, both when
    ranked #0 (explicit voice recall) and when ranked #1 behind another CJK hit."""
    voice_head = (
        "今天下午在车上顺便复盘一下青岚硬件原型机和语音转写管线的后续安排，"
        "前面主要讨论了麦克风阵列在地铁环境里的风噪抑制和唤醒误触率，"
        "目前本地端侧模型在离线状态下首字延迟已经压到三百毫秒以内，"
        "但长句断句偶尔还是会把专有名词切散，所以还需要补一轮标点恢复和领域热词词典调优，"
        "另外同步机制要确保熄屏后不会丢帧，电池温升也必须控制在舒适区间内，"
        "关于最终定价和首批发售节奏，我们刚才拍板的核心结论是："
    )
    tail_answer = "首版硬件定价九百九十九元并附赠一年离线语音转录权益，优先面向核心极客内测三百台，确认零隐私上传后再开放全量预售。"
    voice_text = voice_head + tail_answer
    # Adjust pad so exact length is 373 chars (matching live Q32 empirical length!)
    pad_needed = 373 - len(voice_text)
    if pad_needed > 0:
        voice_text = voice_head + ("补充细节记录" * 40)[:pad_needed] + tail_answer
    elif pad_needed < 0:
        voice_text = voice_head[: pad_needed] + tail_answer
    assert len(voice_text) == 373
    assert tail_answer in voice_text
    assert voice_text.index(tail_answer) > 300

    with closing(HubStore(tmp_path / "hub_w3d2_voice373")) as store:
        now = now_ms()
        store.upsert_user_profile(
            UserProfileIn(
                static_traits=["硬件与端侧语音工具创始人，注重隐私与真实录音复盘"],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="推进青岚硬件原型机内测与定价决策",
                        expires_at=now + 86_400_000,
                    )
                ],
            )
        )

        # Competing CJK chat turns matching the topic so 4 raw candidates exist
        for i in range(3):
            chat_body = (
                f"青岚硬件原型机第{i}轮书面讨论：我们在会上核对了麦克风阵列选型、蓝牙功耗曲线、"
                "外壳阳极氧化工艺以及离线语音转写延迟指标，大家一致同意先把端侧稳定性打磨扎实，"
                "至于具体定价数字和首批内测台数以当天下午车上口述录音里的最终拍板版本为准。"
                "这里再记录一些供应链排期与模具试产周期的常规跟进事项，包含包装盒尺寸与说明书印刷规范。"
            )
            store.ingest_event(
                _make_ev(
                    f"ev_q32_chat_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    title=f"青岚硬件原型机讨论记录 {i}",
                    text=chat_body,
                    t_start=now - 200_000 + i * 5_000,
                    episode_id=f"ep_q32_chat_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        voice_id = store.ingest_event(
            _make_ev(
                "ev_q32_voice_373",
                source="voice",
                kind="transcript_segment",
                actor="self",
                title="车上录音：青岚硬件原型机定价与内测拍板",
                text=voice_text,
                t_start=now - 60_000,
                episode_id="ep_q32_voice",
                context={"session_id": "voice-q32-sess"},
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        # 1. Explicit voice recall query -> voice turn ranked #0 via voice_window_ids
        q_voice = "我之前在车上录音里关于青岚硬件原型机定价和首批发售节奏拍板了什么？"
        pack_v = store.get_context_pack(query=q_voice, max_tokens=1200, agent=True)
        rendered_v = str(pack_v["rendered_markdown"])
        assert pack_v["approx_tokens"] == estimate_text_tokens(rendered_v)
        assert pack_v["approx_tokens"] <= 1200

        v_hits = [r for r in pack_v["raw_evidence"] if r["id"] == voice_id]
        assert v_hits, f"373-char voice turn missing from pack: {[r['id'] for r in pack_v['raw_evidence']]}"
        assert v_hits[0]["snippet"] == voice_text, (
            f"373-char voice turn was truncated to {len(v_hits[0]['snippet'])} chars!"
        )
        assert v_hits[0]["offset"] == 0
        assert "九百九十九元" in rendered_v
        assert "三百台" in rendered_v

        # 2. General (non-voice-trigger) query where a longer CJK chat turn matches strongly at #0
        #    and the 373-char voice turn is ranked #1 (cand#1): BOTH survive, and voice is untruncated!
        store.ingest_event(
            _make_ev(
                "ev_q32_chat_lead",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                title="青岚硬件原型机 离线语音转录 最终定价 内测方案详述",
                text=(
                    "关于青岚硬件原型机的离线语音转录延迟、最终定价策略与首批内测方案的完整技术背景记录："
                    "青岚硬件原型机在离线语音转录模式下采用本地量化模型处理唤醒与标点恢复，"
                    "同时结合麦克风阵列波束成形与风噪抑制算法，确保在地铁和车内等复杂噪声环境下保持低误触率。"
                    "最终定价和首批内测节奏需要综合核算物料成本、模具摊销、软件维护周期和渠道毛利，"
                    "确保首批发售既能让早期极客用户愿意尝鲜，又能覆盖基础研发和本地隐私安全审计成本。"
                    "后续还会补充电池温升实测数据和熄屏连续录制稳定性压测报告作为量产前门禁指标。"
                ),
                t_start=now - 10_000,
                episode_id="ep_q32_lead",
            ),
            write_l0=False,
            sync_md=False,
        )
        q_general = "青岚硬件原型机 离线语音转录 最终定价 首批内测"
        pack_g = store.get_context_pack(query=q_general, max_tokens=1200, agent=True)
        rendered_g = str(pack_g["rendered_markdown"])
        assert pack_g["approx_tokens"] == estimate_text_tokens(rendered_g)
        assert pack_g["approx_tokens"] <= 1200

        g_hits = [r for r in pack_g["raw_evidence"] if r["id"] == voice_id]
        assert g_hits, f"373-char voice turn missing from general pack: {[r['id'] for r in pack_g['raw_evidence']]}"
        assert g_hits[0]["snippet"] == voice_text, (
            f"373-char voice turn truncated at rank {pack_g['raw_evidence'].index(g_hits[0])}: "
            f"len={len(g_hits[0]['snippet'])}"
        )
        assert "九百九十九元" in rendered_g


def test_w3d2_query_centered_refit_and_strict_cjk_budget_across_scales(tmp_path: Path) -> None:
    """Long CJK records re-fitted under tight budgets must center on the highest-scoring
    matched clause (never truncating right before the match) and obey `<= max_tokens`."""
    with closing(HubStore(tmp_path / "hub_w3d2_center")) as store:
        now = now_ms()
        preamble = "背景记录：日常工程同步与例行会议纪要，稍微提了一下同步流程。\n\n" * 45
        clause = (
            "核心架构拍板：玄武引擎冷热分层采用本地内容寻址压缩块加单行主索引，"
            "检索保底宽度锁定在二百四十汉字以内，彻底解决中文长对话答案被截断的问题。"
        )
        tail = "\n\n后续附录：常规依赖版本清单与编译参数说明。\n" * 20
        long_cjk = preamble + clause + tail
        assert long_cjk.index(clause) > 1000

        ev_id = store.ingest_event(
            _make_ev(
                "ev_long_cjk_clause",
                source="ai_chat",
                kind="chat_turn",
                actor="assistant",
                project="xuanwu",
                title="玄武引擎冷热分层与检索保底方案",
                text=long_cjk,
                t_start=now - 50_000,
                episode_id="ep_xw_01",
            ),
            write_l0=False,
            sync_md=False,
        )["event"]["id"]

        # Add 3 competing dense CJK hits in the same project
        for i in range(3):
            store.ingest_event(
                _make_ev(
                    f"ev_xw_comp_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    project="xuanwu",
                    title=f"玄武引擎冷热分层讨论 {i}",
                    text=("玄武引擎冷热分层一般性问题咨询与现状记录，希望尽快给出完整落地方案。" * 6),
                    t_start=now - 40_000 + i * 1_000,
                    episode_id=f"ep_xw_comp_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        q = "你之前建议玄武引擎冷热分层和单行主索引怎么解决中文截断？"
        for budget in (500, 800, 1200):
            pack = store.get_context_pack(
                query=q,
                project="xuanwu",
                max_tokens=budget,
                agent=True,
            )
            rendered = str(pack["rendered_markdown"])
            exact_tok = estimate_text_tokens(rendered)
            assert pack["approx_tokens"] == exact_tok
            assert exact_tok <= budget, f"Pack exceeded budget={budget}: {exact_tok}"
            gold = [r for r in pack["raw_evidence"] if r["id"] == ev_id]
            assert gold, f"Gold assistant hit missing at budget={budget}"
            assert gold[0]["offset"] > 500, f"Snippet failed to skip preamble at budget={budget}"
            assert "单行主索引" in gold[0]["snippet"]
            if budget == 1200:
                assert len(gold[0]["snippet"]) >= 200
                assert "二百四十汉字" in rendered


# ---------------------------------------------------------------------------
# W3D-3: `_diversify_scored_or` & `_diversify_pack_raw_by_source` Guardrails
# ---------------------------------------------------------------------------


def test_w3d3_diversify_scored_or_never_displaces_rank_0_1_and_requires_080_ratio() -> None:
    row_by_id = {
        "c0": {"source": "ai_chat"},
        "c1": {"source": "ai_chat"},
        "c2": {"source": "ai_chat"},
        "c3": {"source": "ai_chat"},
        "o_hi": {"source": "notes.obsidian"},
        "o_exact80": {"source": "notes.obsidian"},
        "o_below80": {"source": "notes.obsidian"},
        "b_low": {"source": "browser"},
    }

    # 1. Even with max_per_source=1, strictly higher-salience rank #0 and #1 are NEVER displaced!
    scored_strict = [
        (0, -5.0, -10.0, -100, "c0"),
        (0, -4.8, -9.0, -90, "c1"),
        (0, -4.0, -8.0, -80, "c2"),
        (0, -4.5, -7.0, -70, "o_hi"),
    ]
    out_strict = HubStore._diversify_scored_or(
        scored_strict, row_by_id, window=4, max_per_source=1
    )
    assert [x[4] for x in out_strict[:3]] == ["c0", "c1", "o_hi"]

    # 2. Slot #2 rejects secondary source at 0.75x (3.0 / 4.0 < 0.80), which old 0.65x allowed!
    scored_reject = [
        (0, -5.0, -10.0, -100, "c0"),
        (0, -4.5, -9.0, -90, "c1"),
        (0, -4.0, -8.0, -80, "c2"),
        (0, -3.9, -7.5, -75, "c3"),
        (0, -3.0, -7.0, -70, "o_below80"),  # 3.0 / 4.0 = 0.75 < 0.80 (and 3.0 / 3.9 = 0.769 < 0.80)
    ]
    out_reject = HubStore._diversify_scored_or(
        scored_reject, row_by_id, window=4, max_per_source=2
    )
    assert [x[4] for x in out_reject[:4]] == ["c0", "c1", "c2", "c3"]

    # 3. Slot #2 promotes secondary source at exact 0.80x (3.2 / 4.0 == 0.80)
    scored_promote = [
        (0, -5.0, -10.0, -100, "c0"),
        (0, -4.5, -9.0, -90, "c1"),
        (0, -4.0, -8.0, -80, "c2"),
        (1, -4.0, -7.9, -79, "b_low"),  # low_sig=1 must never be promoted
        (0, -3.2, -7.0, -70, "o_exact80"),  # 3.2 / 4.0 == 0.80 -> promoted to slot #2!
    ]
    out_promote = HubStore._diversify_scored_or(
        scored_promote, row_by_id, window=4, max_per_source=2
    )
    assert [x[4] for x in out_promote[:4]] == ["c0", "c1", "o_exact80", "c2"]


def test_w3d3_diversify_pack_raw_by_source_protects_rank_0_1_and_requires_080_ratio() -> None:
    def _rec(rid: str, src: str) -> dict:
        return {"id": rid, "source": src, "title": rid, "snippet": rid}

    rows = [
        _rec("c0", "ai_chat"),
        _rec("c1", "ai_chat"),
        _rec("c2", "ai_chat"),
        _rec("o_weak", "notes.obsidian"),
        _rec("o_strong", "notes.obsidian"),
    ]

    # 1. Rank #0 and #1 protected even with max_per_source=1; slot #2 rejects 0.75x (3.0/4.0)
    #    even if cand_in_and=True alongside head_in_and=True, and promotes 0.80x (3.2/4.0)!
    score_by_id = {
        "c0": (rows[0], 5.0, 0.90, 0.0, True),
        "c1": (rows[1], 4.6, 0.85, 0.0, True),
        "c2": (rows[2], 4.0, 0.75, 0.0, True),
        "o_weak": (rows[3], 3.0, 0.56, 0.0, True),  # 0.75x -> rejected!
        "o_strong": (rows[4], 3.2, 0.60, 0.0, True),  # 0.80x -> promoted to slot #2!
    }
    res = HubStore._diversify_pack_raw_by_source(
        rows,
        score_by_id=score_by_id,
        voice_window_ids=set(),
        low_signal_raw_ids=set(),
        window=4,
        max_per_source=1,
    )
    assert [r["id"] for r in res[:4]] == ["c0", "c1", "o_strong", "c2"]

    # 2. When only a 0.75x secondary source exists, slot #2 keeps c2 untouched
    rows_only_weak = [rows[0], rows[1], rows[2], rows[3]]
    res_weak = HubStore._diversify_pack_raw_by_source(
        rows_only_weak,
        score_by_id=score_by_id,
        voice_window_ids=set(),
        low_signal_raw_ids=set(),
        window=4,
        max_per_source=2,
    )
    assert [r["id"] for r in res_weak] == ["c0", "c1", "c2", "o_weak"]


def test_w3d3_q28_q29_non_regression_vs_q27_strong_obsidian_recall(tmp_path: Path) -> None:
    """End-to-end verification:
    - Scattered / lower-salience (`< 0.80x`) Obsidian docs never displace winning `ai_chat`
      turns in rank `#0/#1` or `#2` (fixes Q28 & Q29 regressions).
    - Coherent competitive (`>= 0.80x`) Obsidian docs still surface in slot `#2` under heavy
      `ai_chat` volume (preserves Q27 Obsidian recall)."""
    with closing(HubStore(tmp_path / "hub_w3d3_e2e")) as store:
        base = now_ms() - 600_000

        # Part A (Q28/Q29 scenario): 3 focused ai_chat turns match 3 terms; 2 huge 25KB Obsidian
        # docs scatter single terms 12,000+ chars apart (coherent local section only matches 1-2).
        for i in range(3):
            store.ingest_event(
                _make_ev(
                    f"ev_q28_chat_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"OrionMesh CanaryGate TelemetryBus {i}",
                    text=(
                        f"OrionMesh 联合 CanaryGate 与 TelemetryBus 完成灰度发布校验记录 {i}。"
                    ),
                    t_start=base + i * 2_000,
                    episode_id=f"ep_q28_c_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        filler_block = "常规日常项目进展汇总与无关历史笔记背景，无任何目标架构词条。\n\n" * 320
        for idx in range(2):
            scattered_obs = (
                f"# 综合杂记汇总 {idx}\n开头提到 OrionMesh 一次作为旧系统参考。\n\n"
                + filler_block
                + "\n## 中段无关章节\n这里单独提到 CanaryGate 一次用于另一条产品线。\n\n"
                + filler_block
                + "\n## 尾部无关附录\n最后顺带记录了 TelemetryBus 的常规端口。\n"
            )
            assert len(scattered_obs.encode("utf-8")) > 20_000
            store.ingest_event(
                _make_ev(
                    f"ev_q28_obs_scattered_{idx}",
                    source="notes.obsidian",
                    kind="note",
                    title=f"综合杂记汇总 {idx}",
                    text=scattered_obs,
                    t_start=base + 10_000 + idx * 1_000,
                    episode_id=f"ep_q28_o_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Part B (Q27 scenario): 12 ai_chat hits matching 3 terms + 1 coherent 25KB Obsidian doc
        # whose deep section matches all 3 terms together (>= 0.80x salience!).
        for i in range(12):
            store.ingest_event(
                _make_ev(
                    f"ev_q27_chat_{i:02d}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"VegaVault DriftGuard PulseIndex {i:02d}",
                    text=f"VegaVault DriftGuard PulseIndex quick chat mention {i:02d}.",
                    t_start=base + 20_000 + i * 1_000,
                    episode_id=f"ep_q27_c_{i:02d}",
                ),
                write_l0=False,
                sync_md=False,
            )
        obs_q27_body = (
            "# 长篇存储设计规范\n常规开头目录与背景说明。\n\n"
            + ("通用架构背景与测试环境说明段落，不含检索词。\n\n" * 600)
            + "\n## 关键架构选型\nVegaVault 配合 DriftGuard 与 PulseIndex 构成完整端侧索引方案。\n"
        )
        assert len(obs_q27_body.encode("utf-8")) > 25_000
        store.ingest_event(
            _make_ev(
                "ev_q27_obs_gold",
                source="notes.obsidian",
                kind="note",
                title="长篇存储设计规范",
                text=obs_q27_body,
                t_start=base + 15_000,
                episode_id="ep_q27_o",
            ),
            write_l0=False,
            sync_md=False,
        )

        store.compact_l1_index(dry_run=False, vacuum=False)

        # Verify Part A (Q28/Q29): focused ai_chat turns hold top-3, NOT displaced by scattered Obsidian!
        q28 = "OrionMesh CanaryGate TelemetryBus UnmatchedFourthAnchor"
        hits_q28 = store.list_raw(q=q28, agent=True, limit=5)
        top3_q28 = [h["id"] for h in hits_q28[:3]]
        assert all(rid.startswith("ev_q28_chat_") for rid in top3_q28), (
            f"Scattered Obsidian displaced focused ai_chat hits in Q28-style query: {top3_q28}"
        )
        pack_q28 = store.get_context_pack(query=q28, max_tokens=1200, agent=True)
        pack_q28_srcs = [r["source"] for r in pack_q28["raw_evidence"][:2]]
        assert pack_q28_srcs == ["ai_chat", "ai_chat"], f"Expected ai_chat top-2, got {pack_q28_srcs}"

        # Verify Part B (Q27): ai_chat holds #0/#1 AND coherent Obsidian doc surfaces in slot #2!
        q27 = "VegaVault DriftGuard PulseIndex UnmatchedFifthAnchor"
        hits_q27 = store.list_raw(q=q27, agent=True, limit=6)
        top4_q27 = [h["id"] for h in hits_q27[:4]]
        assert "ev_q27_obs_gold" in top4_q27, f"Expected gold Obsidian hit in top-4, got {top4_q27}"
        pack_q27 = store.get_context_pack(query=q27, max_tokens=1200, agent=True)
        assert any(r["id"] == "ev_q27_obs_gold" for r in pack_q27["raw_evidence"])


# ---------------------------------------------------------------------------
# Deliverable 3: Bounded Incremental Legacy Multi-Row `raw_fts` Dedup
# ---------------------------------------------------------------------------


def test_w3d_dedup_legacy_raw_fts_incremental_collapse_idempotency_and_privacy(
    tmp_path: Path,
) -> None:
    """Simulates a pre-W3C DB with 10-30x duplicate `raw_fts` rows per long doc (shareable,
    local_only, untracked, and orphan/deleted), verifies bounded micro-batch collapse,
    `raw_chunks_fts` preservation, privacy preservation, and 0-write no-op idempotency."""
    hub_dir = tmp_path / "hub_w3d_dedup"
    with closing(HubStore(hub_dir)) as store:
        now = now_ms()
        filler = "常规长文档背景段落：记录多端本地索引、增量同步与日常系统指标。\n\n" * 620

        pub_ids: list[str] = []
        for idx in range(3):
            body = (
                f"# 公开长文 {idx}\n头部关键代号 LegacyHeadToken{idx}。\n\n"
                + filler
                + f"\n## 尾部深层结论\n深层结论代号 LegacyDeepTail{idx} 验证跨段检索。\n"
            )
            assert len(body) > INLINE_BODY_LIMIT
            eid = store.ingest_event(
                _make_ev(
                    f"ev_leg_pub_{idx}",
                    source="notes.obsidian",
                    kind="note",
                    project="legacy-proj",
                    title=f"公开长文 {idx}",
                    text=body,
                    t_start=now - 100_000 + idx * 1_000,
                    privacy="shareable",
                )
            )["event"]["id"]
            pub_ids.append(eid)

        priv_body = (
            "私有文档开头摘要。\n\n"
            + filler
            + "\n绝密尾段标记 PrivateDedupSecretX77 严禁对外暴露。\n"
        )
        priv_id = store.ingest_event(
            _make_ev(
                "ev_leg_priv",
                source="notes.obsidian",
                kind="note",
                project="legacy-proj",
                title="私密长文",
                text=priv_body,
                t_start=now - 50_000,
                privacy="local_only",
            )
        )["event"]["id"]

        # Compact L1 index so long docs are blob-backed (512-char inline preview + full blob)
        store.compact_l1_index(dry_run=False, vacuum=False)
        for pid in pub_ids:
            assert len(store.get_raw(pid, agent=False)["body_text"]) == 512

        # Snapshot exact `raw_chunks_fts` rows before dedup — must remain 100% untouched!
        with store._tx(False) as conn:
            chunks_before = conn.execute(
                "SELECT raw_id, chunk_offset, chunk_len, tokens FROM raw_chunks_fts ORDER BY raw_id, CAST(chunk_offset AS INTEGER)"
            ).fetchall()
            chunks_before_tuples = [tuple(r) for r in chunks_before]
            assert len(chunks_before_tuples) >= 45
            assert all(r[0] != priv_id for r in chunks_before_tuples)

        # Simulate pre-W3C multi-row `raw_fts` bloat (including untracked legacy rows + orphan deleted id)
        with store._tx(True) as conn:
            for idx, pid in enumerate(pub_ids):
                dup_n = 12 + idx * 8  # 12, 20, 28 extra duplicate rows!
                for k in range(dup_n):
                    conn.execute(
                        "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                        (pid, f"legacyheadtoken{idx} dupchunk{k}"),
                    )
            # Drop `raw_fts_rowids` on pub_ids[0] to simulate pre-rowid-tracking DB
            conn.execute("DELETE FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'", (pub_ids[0],))
            for k in range(10):
                conn.execute(
                    "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                    (priv_id, f"privatededupsecretx77 duppriv{k}"),
                )
            for k in range(5):
                conn.execute(
                    "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                    ("ev_orphan_ghost_99", f"orphantoken dup{k}"),
                )

        # 1. Bounded incremental step 1: limit=2
        r1 = store.dedup_legacy_raw_fts_incremental(limit=2, time_budget_s=5.0, batch_size=2)
        assert r1["status"] == "partial"
        assert r1["multi_row_raw_ids_before"] == 5
        assert r1["collapsed_events"] == 2
        assert r1["multi_row_raw_ids_after"] == 3
        assert r1["has_more"] is True
        assert r1["rows_removed"] >= 35
        assert r1["writes_performed"] >= 1

        # 2. Bounded incremental step 2: limit=2
        r2 = store.dedup_legacy_raw_fts_incremental(limit=2, time_budget_s=5.0, batch_size=2)
        assert r2["status"] == "partial"
        assert r2["multi_row_raw_ids_before"] == 3
        assert r2["collapsed_events"] == 2
        assert r2["multi_row_raw_ids_after"] == 1
        assert r2["has_more"] is True

        # 3. Final incremental step: cleans remaining orphan multi-row raw_id
        r3 = store.dedup_legacy_raw_fts_incremental(limit=20, time_budget_s=5.0)
        assert r3["status"] == "ok"
        assert r3["multi_row_raw_ids_before"] == 1
        assert r3["orphan_events_cleaned"] == 1
        assert r3["multi_row_raw_ids_after"] == 0
        assert r3["multi_row_raw_ids"] == 0
        assert r3["has_more"] is False

        # 4. Verify canonical single-row invariants, exact rowid tracking, and untouched `raw_chunks_fts`
        with store._tx(False) as conn:
            multi_left = conn.execute(
                "SELECT raw_id FROM raw_fts GROUP BY raw_id HAVING COUNT(*) > 1"
            ).fetchall()
            assert multi_left == []

            for eid in (*pub_ids, priv_id):
                fts_rows = conn.execute(
                    "SELECT rowid FROM raw_fts WHERE raw_id=?", (eid,)
                ).fetchall()
                tracked_rows = conn.execute(
                    "SELECT fts_rowid FROM raw_fts_rowids WHERE raw_id=? AND tbl='raw_fts'",
                    (eid,),
                ).fetchall()
                assert len(fts_rows) == 1, f"Expected 1 canonical raw_fts row for {eid}"
                assert [int(r[0]) for r in tracked_rows] == [int(fts_rows[0][0])]

            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM raw_fts WHERE raw_id='ev_orphan_ghost_99'"
                ).fetchone()[0]
                == 0
            )
            chunks_after = [
                tuple(r)
                for r in conn.execute(
                    "SELECT raw_id, chunk_offset, chunk_len, tokens FROM raw_chunks_fts ORDER BY raw_id, CAST(chunk_offset AS INTEGER)"
                ).fetchall()
            ]
            assert chunks_after == chunks_before_tuples, "raw_chunks_fts was unexpectedly modified!"

        # 5. Verify full-document AND recall & strict privacy preservation post-dedup
        for idx, pid in enumerate(pub_ids):
            hits = store.list_raw(
                q=f"LegacyHeadToken{idx} LegacyDeepTail{idx}",
                agent=True,
            )
            assert [h["id"] for h in hits] == [pid]

        assert store.list_raw(q="PrivateDedupSecretX77", agent=True) == []
        assert [h["id"] for h in store.list_raw(q="PrivateDedupSecretX77", agent=False)] == [
            priv_id
        ]

        # 6. Idempotent 0-write no-op once multi_row_raw_ids == 0 (verify ZERO write txns!)
        write_tx_calls = 0
        orig_tx = store._tx

        def _spy_tx(write: bool = False, *, batch: bool = False):
            nonlocal write_tx_calls
            if write:
                write_tx_calls += 1
            return orig_tx(write, batch=batch)

        store._tx = _spy_tx  # type: ignore[method-assign]
        try:
            r_noop = store.dedup_legacy_raw_fts_incremental(limit=200, time_budget_s=5.0)
        finally:
            store._tx = orig_tx  # type: ignore[method-assign]

        assert r_noop["status"] == "noop"
        assert r_noop["multi_row_raw_ids"] == 0
        assert r_noop["collapsed_events"] == 0
        assert r_noop["rows_removed"] == 0
        assert r_noop["writes_performed"] == 0
        assert r_noop["has_more"] is False
        assert write_tx_calls == 0

    # Also verify a read-only HubStore executes the 0-write no-op cleanly without error!
    with closing(HubStore(hub_dir, read_only=True)) as ro_store:
        ro_noop = ro_store.dedup_legacy_raw_fts_incremental(limit=200, time_budget_s=5.0)
        assert ro_noop["status"] == "noop"
        assert ro_noop["writes_performed"] == 0


def test_w3d_dedup_legacy_raw_fts_incremental_time_budget_and_read_only_guard(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_w3d_dedup_bounds"
    with closing(HubStore(hub_dir)) as store:
        now = now_ms()
        for idx in range(3):
            eid = store.ingest_event(
                _make_ev(
                    f"ev_tb_{idx}",
                    source="notes.obsidian",
                    kind="note",
                    title=f"Doc {idx}",
                    text=f"TimeBudgetToken{idx} body content.",
                    t_start=now - 10_000 + idx * 1000,
                ),
                write_l0=False,
                sync_md=False,
            )["event"]["id"]
            with store._tx(True) as conn:
                for k in range(4):
                    conn.execute(
                        "INSERT INTO raw_fts(raw_id, tokens) VALUES (?, ?)",
                        (eid, f"timebudgettoken{idx} dup{k}"),
                    )

        # Exhausted time budget (0.0s) stops immediately with 0 writes
        r_tb = store.dedup_legacy_raw_fts_incremental(limit=200, time_budget_s=0.0)
        assert r_tb["budget_exhausted"] is True
        assert r_tb["collapsed_events"] == 0
        assert r_tb["writes_performed"] == 0
        assert r_tb["multi_row_raw_ids"] == 3
        assert r_tb["has_more"] is True

    # Read-only HubStore refuses mutation when multi-row bloat is present
    with closing(HubStore(hub_dir, read_only=True)) as ro_store:
        with pytest.raises(HubStoreError) as exc_info:
            ro_store.dedup_legacy_raw_fts_incremental(limit=200, time_budget_s=5.0)
        assert exc_info.value.status == 403
