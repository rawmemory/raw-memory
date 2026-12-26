"""Wave 3E-P0 tests: Coverage-Gated Calibrated Semantic RRF, Multilingual Default,
Source-Balanced Incremental Indexing + Bounded Stale-Model Cleanup, and Late-Match Snippet Centering.
"""

from __future__ import annotations

import importlib
import os
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_hub import semantic
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.models import MemoryCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore


def _unit_vec(vals: list[float]) -> Any:
    np = pytest.importorskip("numpy")
    arr = np.asarray(vals, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if norm > 0:
        arr = arr / norm
    return arr


def _seed_raw(
    store: HubStore,
    sid: str,
    *,
    text: str,
    title: str = "Note",
    source: str = "ai_chat",
    kind: str = "chat_turn",
    privacy: str = "shareable",
    t_start: int | None = None,
    episode_id: str | None = None,
    project: str | None = "proj-w3e",
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ts = t_start if t_start is not None else now_ms() - 60_000
    payload: dict[str, Any] = {
        "source": source,
        "kind": kind,
        "t_start": ts,
        "t_end": ts + 1000,
        "actor": "self",
        "project": project,
        "content": {"title": title, "text": text},
        "context": dict(context or {}),
        "provenance": {"connector": f"test-{source}", "source_id": sid},
        "privacy": {"tier": privacy},
    }
    if episode_id is not None:
        payload["episode_id"] = episode_id
    return store.ingest_event(RawEventIn.model_validate(payload), write_l0=False, sync_md=False)


def _approve_voice(store: HubStore, raw_id: str) -> None:
    store.verify_voice_transcript(raw_id, verified=True)
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET event_json=json_set(event_json,'$.context.speaker_assessment',?) WHERE id=?",
            ("personal_note", raw_id),
        )


def _insert_vec(
    store: HubStore,
    *,
    item_kind: str,
    item_id: str,
    vec: Any,
    model: str | None = None,
    updated_at: int | None = None,
) -> None:
    mdl = model or semantic.DEFAULT_EMBED_MODEL
    ts = updated_at if updated_at is not None else now_ms()
    with store._tx(True) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO semantic_vectors
               (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (item_kind, item_id, mdl, int(vec.shape[0]), f"h-{item_id}", vec.tobytes(), ts),
        )
    store._invalidate_semantic_cache()


# ---------------------------------------------------------------------------
# 1. Coverage Policy Matrix & Partial-Index Hijack Guard (raw, episode, memory)
# ---------------------------------------------------------------------------


def test_semantic_kind_policy_matrix_thresholds_and_calibrated_weights() -> None:
    # Live production failure shapes: MUST be gated OFF
    assert HubStore._semantic_kind_policy(2, 371_030, kind="raw")[0] is False
    assert HubStore._semantic_kind_policy(462, 6_053, kind="episode")[0] is False
    assert HubStore._semantic_kind_policy(0, 45, kind="memory")[0] is False

    # Small corpus (<= 200): require >= 50% coverage
    assert HubStore._semantic_kind_policy(2, 52, kind="raw")[0] is False
    assert HubStore._semantic_kind_policy(25, 52, kind="raw")[0] is False
    en_s, cov_s, w_s = HubStore._semantic_kind_policy(26, 52, kind="raw")
    assert en_s is True and cov_s == pytest.approx(0.5) and 0.55 <= w_s <= 0.85

    en_tiny, cov_tiny, w_tiny = HubStore._semantic_kind_policy(2, 2, kind="raw")
    assert en_tiny is True and cov_tiny == 1.0 and w_tiny == pytest.approx(0.85)

    # Large corpus (> 200): require >= 200 (or >=50% for 201..400) AND >= 15%
    assert HubStore._semantic_kind_policy(50, 500, kind="episode")[0] is False
    assert HubStore._semantic_kind_policy(199, 1000, kind="raw")[0] is False
    assert HubStore._semantic_kind_policy(149, 1000, kind="raw")[0] is False
    en_l, cov_l, w_l = HubStore._semantic_kind_policy(200, 1000, kind="raw")
    assert en_l is True and cov_l == pytest.approx(0.20) and w_l < 1.0 and w_l <= 0.85

    en_huge, cov_huge, w_huge = HubStore._semantic_kind_policy(60_000, 371_030, kind="raw")
    assert en_huge is True and cov_huge >= 0.15 and w_huge <= 0.85

    # Memory kind: active once >= 50% coverage, weight strictly <= 0.85 (< FTS 1.0)
    assert HubStore._semantic_kind_policy(1, 6, kind="memory")[0] is False
    en_m, cov_m, w_m = HubStore._semantic_kind_policy(44, 45, kind="memory")
    assert en_m is True and cov_m > 0.95 and w_m <= 0.85


def test_partial_semantic_index_never_hijacks_fts_top_ranks_raw_episode_and_memory(
    tmp_path: Path,
) -> None:
    """Reproduces #179/#180: sparse partial vectors (2 calendar raw stubs, 5 WeChat episodes,
    1 unrelated memory) with 1.0 cosine MUST NOT displace FTS Rank #0/#1 across any kind."""
    np = pytest.importorskip("numpy")
    with closing(HubStore(tmp_path / "hub_partial_guard")) as store:
        now = now_ms()
        # 1. Seed 2 unrelated 14-char calendar.local stubs + 50 matching unindexed ai_chat/obsidian docs
        cal_ids: list[str] = []
        for i in range(2):
            r = _seed_raw(
                store,
                f"cal-stub-{i}",
                source="calendar.local",
                kind="calendar_event",
                title="牙医复诊",
                text="10:00 牙医复诊提醒",
                t_start=now + 86_400_000 * (i + 1),
                episode_id=f"ep_cal_{i}",
                project=None,
            )
            cal_ids.append(str(r["event"]["id"]))

        # 5 unrelated WeChat episodes
        wc_ep_ids: list[str] = []
        for i in range(5):
            eid = f"ep_wc_noise_{i}"
            _seed_raw(
                store,
                f"wc-noise-{i}",
                source="wechat",
                kind="chat_message",
                title=f"微信闲聊 {i}",
                text=f"今天中午楼下咖啡买一送一要不要拼单 {i}",
                t_start=now - 10_000 - i * 1000,
                episode_id=eid,
                project=None,
            )
            wc_ep_ids.append(eid)

        # 50 matching unindexed ai_chat & notes.obsidian docs + episodes
        gold_raw_ids: set[str] = set()
        gold_ep_ids: set[str] = set()
        for i in range(50):
            src = "notes.obsidian" if i % 2 == 0 else "ai_chat"
            eid = f"ep_gold_{i:02d}"
            r = _seed_raw(
                store,
                f"gold-doc-{i:02d}",
                source=src,
                kind="note" if src == "notes.obsidian" else "chat_turn",
                title=f"星云架构评测方法论设计 {i:02d}",
                text=(
                    f"星云架构评测方法论第{i:02d}篇：明确使用固定黄金集控制变量与多维门禁对比，"
                    "避免局部语义向量污染全文检索前排排序。"
                ),
                t_start=now - 600_000 + i * 2000,
                episode_id=eid,
                project="proj-w3e",
            )
            gold_raw_ids.add(str(r["event"]["id"]))
            gold_ep_ids.add(eid)

        # 6 memories: 1 unrelated memory indexed, 5 matching memories unindexed
        ev_any = next(iter(gold_raw_ids))
        noise_mem = store.save_manual_memory(
            MemoryCurationIn(
                title="周末采购清单",
                body="周六去超市买燕麦奶、蓝莓和全麦吐司。",
                kind="fact",
                project="proj-w3e",
                evidence_ids=[ev_any],
            ),
            sync_md=False,
        )
        gold_mem_ids: set[str] = set()
        for i in range(5):
            m = store.save_manual_memory(
                MemoryCurationIn(
                    title=f"星云架构评测规范 {i}",
                    body=f"星云架构评测方法论准则 {i}：严格执行覆盖率门禁与双通道对照验证。",
                    kind="workflow",
                    project="proj-w3e",
                    evidence_ids=[ev_any],
                ),
                sync_md=False,
            )
            gold_mem_ids.add(str(m["id"]))

        # Seed sparse partial vectors with PERFECT 1.0 cosine to query vector!
        q_vec = _unit_vec([1.0, 0.0, 0.0, 0.0])
        for cid in cal_ids:
            _insert_vec(store, item_kind="raw", item_id=cid, vec=q_vec)
        for weid in wc_ep_ids:
            _insert_vec(store, item_kind="episode", item_id=weid, vec=q_vec)
        _insert_vec(store, item_kind="memory", item_id=str(noise_mem["id"]), vec=q_vec)

        embed_called = 0

        def _spy_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 64):
            nonlocal embed_called
            embed_called += 1
            return np.stack([q_vec for _ in texts])

        query = "星云架构评测方法论 固定黄金集 控制变量"
        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_spy_embed),
        ):
            res = store.search_context(query, use_semantic=True, agent=True, limit=10)
            pack = store.get_context_pack(query=query, max_tokens=1200, agent=True)

        # Short-circuit: none of the 3 kinds met coverage threshold -> ONNX embedder not even invoked!
        assert embed_called == 0

        # Raw Rank #0 and #1 are FTS gold winners; ZERO calendar stubs!
        assert len(res["raw_matches"]) >= 2
        assert res["raw_matches"][0]["id"] in gold_raw_ids
        assert res["raw_matches"][1]["id"] in gold_raw_ids
        assert all(r["id"] not in cal_ids for r in res["raw_matches"])
        assert all(r["source"] != "calendar.local" for r in pack["raw_evidence"])

        # Episodes Rank #0 and #1 are FTS gold winners; ZERO WeChat noise episodes!
        assert len(res["episodes"]) >= 2
        assert res["episodes"][0]["id"] in gold_ep_ids
        assert res["episodes"][1]["id"] in gold_ep_ids
        assert all(e["id"] not in wc_ep_ids for e in res["episodes"])

        # Memories Rank #0 is FTS gold winner; unrelated sparse memory did NOT displace it!
        assert res["memories"]
        assert res["memories"][0]["id"] in gold_mem_ids
        assert res["memories"][0]["id"] != noise_mem["id"]


# ---------------------------------------------------------------------------
# 2. Full-Coverage Semantic Still Finds Zero-Lexical-Overlap & Respects min_score + FTS Rank #0
# ---------------------------------------------------------------------------


def test_full_coverage_semantic_paraphrase_recall_min_score_and_fts_rank0_protection(
    tmp_path: Path,
) -> None:
    np = pytest.importorskip("numpy")
    with closing(HubStore(tmp_path / "hub_full_cov")) as store:
        now = now_ms()
        r_para = _seed_raw(
            store,
            "para-target",
            title="Acoustic vinyl ritual",
            text="Unwinding after sunset with analog jazz records and warm watercolor sketches.",
            t_start=now - 10_000,
            episode_id="ep_para",
        )
        r_fts = _seed_raw(
            store,
            "fts-exact",
            title="TitaniumGraph storage notes",
            text="TitaniumGraph storage notes describing deterministic write-ahead compaction.",
            t_start=now - 9_000,
            episode_id="ep_fts",
        )
        r_low = _seed_raw(
            store,
            "low-cosine",
            title="Quarterly invoice archive",
            text="Archived utility invoices from January through March.",
            t_start=now - 8_000,
            episode_id="ep_low",
        )
        rid_para = str(r_para["event"]["id"])
        rid_fts = str(r_fts["event"]["id"])
        rid_low = str(r_low["event"]["id"])

        mem_para = store.save_manual_memory(
            MemoryCurationIn(
                title="Evening decompression preference",
                body="Prefers quiet analog music and painting after work.",
                kind="preference",
                project="proj-w3e",
                evidence_ids=[rid_para],
            ),
            sync_md=False,
        )
        mem_fts = store.save_manual_memory(
            MemoryCurationIn(
                title="TitaniumGraph rule",
                body="Always benchmark TitaniumGraph compaction before merging.",
                kind="workflow",
                project="proj-w3e",
                evidence_ids=[rid_fts],
            ),
            sync_md=False,
        )

        # Orthogonal unit vectors; low_vec has cosine 0.35 (< 0.45 min_score!) against q_vec
        v_para = _unit_vec([1.0, 0.0, 0.0, 0.0])
        v_fts = _unit_vec([0.0, 1.0, 0.0, 0.0])
        v_low = _unit_vec([0.35, 0.0, 0.9367, 0.0])  # dot(v_para, v_low) ~= 0.35 < 0.45

        # 100% coverage across raw, episode_chunk (tests distinct episode counting!), and memory
        _insert_vec(store, item_kind="raw", item_id=rid_para, vec=v_para)
        _insert_vec(store, item_kind="raw", item_id=rid_fts, vec=v_fts)
        _insert_vec(store, item_kind="raw", item_id=rid_low, vec=v_low)

        _insert_vec(store, item_kind="episode_chunk", item_id="ep_para::u0", vec=v_para)
        _insert_vec(store, item_kind="episode_chunk", item_id="ep_para::u1", vec=v_low)
        _insert_vec(store, item_kind="episode_chunk", item_id="ep_fts::u0", vec=v_fts)
        _insert_vec(store, item_kind="episode_chunk", item_id="ep_low::u0", vec=v_low)

        _insert_vec(store, item_kind="memory", item_id=str(mem_para["id"]), vec=v_para)
        _insert_vec(store, item_kind="memory", item_id=str(mem_fts["id"]), vec=v_fts)

        def _query_as_v_para(texts: list[str], *, model_name: str = "fake", batch_size: int = 64):
            return np.stack([v_para for _ in texts])

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_query_as_v_para),
        ):
            # A. Zero-lexical-overlap query -> semantic retrieves para hit at #0 across raw, ep, mem,
            #    AND filters out v_low (cosine 0.35 < 0.45)!
            zero_q = "relaxing creative hobbies tonight"
            res_zero = store.search_context(zero_q, use_semantic=True, agent=True, limit=10)
            assert [r["id"] for r in res_zero["raw_matches"]] == [rid_para]
            assert [e["id"] for e in res_zero["episodes"]] == ["ep_para"]
            assert [m["id"] for m in res_zero["memories"]] == [mem_para["id"]]

            # B. Strong FTS query matching `TitaniumGraph` -> even if semantic returns `v_para` at
            #    Sem Rank #0 (cosine 1.0!), calibrated weight <= 0.85 < FTS 1.0 keeps FTS Rank #0 on top!
            fts_q = "TitaniumGraph compaction"
            res_fts = store.search_context(fts_q, use_semantic=True, agent=True, limit=10)
            assert res_fts["raw_matches"][0]["id"] == rid_fts
            assert res_fts["episodes"][0]["id"] == "ep_fts"
            assert res_fts["memories"][0]["id"] == mem_fts["id"]


# ---------------------------------------------------------------------------
# 3. Multilingual Default Model, Active-Model Filtering & Bounded Stale-Model Cleanup
# ---------------------------------------------------------------------------


def test_multilingual_default_model_env_override_active_filter_and_bounded_stale_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    np = pytest.importorskip("numpy")
    assert semantic.MULTILINGUAL_EMBED_MODEL == "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    if "RAW_MEMORY_EMBED_MODEL" not in os.environ:
        assert semantic.DEFAULT_EMBED_MODEL == semantic.MULTILINGUAL_EMBED_MODEL

    # Verify RAW_MEMORY_EMBED_MODEL env override is preserved
    monkeypatch.setenv("RAW_MEMORY_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
    try:
        reloaded = importlib.reload(semantic)
        assert reloaded.DEFAULT_EMBED_MODEL == "BAAI/bge-small-en-v1.5"
    finally:
        monkeypatch.delenv("RAW_MEMORY_EMBED_MODEL", raising=False)
        importlib.reload(semantic)
    assert semantic.DEFAULT_EMBED_MODEL == semantic.MULTILINGUAL_EMBED_MODEL

    with closing(HubStore(tmp_path / "hub_stale_cleanup")) as store:
        now = now_ms()
        r1 = _seed_raw(
            store,
            "active-doc",
            title="Multilingual indexing note",
            text="Upgrading local embedding vectors to multilingual MiniLM cleanly.",
            t_start=now - 5000,
            episode_id="ep_active",
        )
        rid1 = str(r1["event"]["id"])
        vec = _unit_vec([1.0, 0.0, 0.0, 0.0])

        # Seed 300 stale rows under old English-only model (299 synthetic + rid1)
        old_model = "BAAI/bge-small-en-v1.5"
        with store._tx(True) as conn:
            conn.executemany(
                """INSERT OR REPLACE INTO semantic_vectors
                   (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    ("raw", rid1 if i == 0 else f"ev_old_{i:04d}", old_model, 4, f"old-{i}", vec.tobytes(), now)
                    for i in range(300)
                ],
            )
        store._invalidate_semantic_cache()

        # Active model has 0 vectors -> search_context MUST NOT mix or load old_model rows!
        embed_calls = 0

        def _fake_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 32):
            nonlocal embed_calls
            embed_calls += 1
            return np.stack([vec for _ in texts])

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_fake_embed),
        ):
            res_before = store.search_context("zero overlap unrelated query", use_semantic=True, agent=True)
            assert res_before["raw_matches"] == []
            assert embed_calls == 0

            # Pass 1: limit=10 -> stale_cap=256 (bounded!) purges 256 stale rows, leaves 44, sets has_more=True
            inc1 = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=10,
                time_budget_s=10.0,
                agent=False,  # isolate stale-model cleanup from ineligible-row purge
            )
            assert inc1["status"] == "ok"
            assert inc1["model"] == semantic.MULTILINGUAL_EMBED_MODEL
            assert inc1["stale_model_purged"] == 256
            assert inc1["has_more"] is True
            assert inc1["indexed"]["raw"] == 1
            assert inc1["indexed"]["episode"] == 1

            with store._tx(False) as conn:
                rem_old = conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE model=?", (old_model,)
                ).fetchone()[0]
                cur_new = conn.execute(
                    "SELECT COUNT(*) FROM semantic_vectors WHERE model=?",
                    (semantic.MULTILINGUAL_EMBED_MODEL,),
                ).fetchone()[0]
            assert rem_old == 44
            assert cur_new == 2

            # Pass 2: finishes remaining 44 stale rows cleanly
            inc2 = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=10,
                time_budget_s=10.0,
                agent=False,
            )
            assert inc2["stale_model_purged"] == 44
            assert inc2["total_indexed"] == 0
            assert inc2["has_more"] is False

            # Pass 3: idempotent zero-write no-op once caught up and clean!
            write_tx_count = 0
            orig_tx = store._tx

            def _counting_tx(write: bool = False, *, batch: bool = False):
                nonlocal write_tx_count
                if write:
                    write_tx_count += 1
                return orig_tx(write, batch=batch)

            with patch.object(store, "_tx", side_effect=_counting_tx):
                inc3 = store.index_semantic_incremental(
                    kinds=("memory", "episode", "raw"),
                    limit=10,
                    time_budget_s=10.0,
                    agent=False,
                )
            assert inc3["stale_model_purged"] == 0
            assert inc3["total_indexed"] == 0
            assert inc3["has_more"] is False
            assert write_tx_count == 0


# ---------------------------------------------------------------------------
# 4. Source-Balanced Stratification (Episodes & Raw) + Stub Deprioritization
# ---------------------------------------------------------------------------


def test_source_balanced_stratification_for_episodes_and_raw_and_stub_skipping(
    tmp_path: Path,
) -> None:
    """Skewed production-like DB (40 recent WeChat + 20 future 14-char calendar stubs +
    rich Obsidian/ai_chat/voice/github/clipboard + window) MUST index high-signal sources
    round-robin and skip <24-char stubs & low-priority window while richer content exists."""
    np = pytest.importorskip("numpy")
    with closing(HubStore(tmp_path / "hub_stratified")) as store:
        now = now_ms()
        # 20 future 14-char calendar.local raw stubs (t_start > now — previously took 100% of raw!)
        cal_stub_ids: set[str] = set()
        for i in range(20):
            r = _seed_raw(
                store,
                f"cal-future-{i:02d}",
                source="calendar.local",
                kind="calendar_event",
                title="复诊",
                text=f"10:00 牙医复诊{i:02d}",  # < 24 chars total!
                t_start=now + (i + 1) * 86_400_000,
                episode_id=f"ep_cal_f_{i:02d}",
            )
            cal_stub_ids.add(str(r["event"]["id"]))

        # 30 very recent WeChat messages & episodes (previously took 89% of episodes!)
        for i in range(30):
            _seed_raw(
                store,
                f"wc-recent-{i:02d}",
                source="wechat",
                kind="chat_message",
                title=f"微信群消息 {i:02d}",
                text=f"这是一条长度超过二十四个字符的最近微信聊天内容记录编号 {i:02d}。",
                t_start=now - 1_000 - i * 100,
                episode_id=f"ep_wc_r_{i:02d}",
            )

        # 6 older rich items per high-signal source + 6 window items
        high_sources = ("notes.obsidian", "ai_chat", "voice", "dev.github", "clipboard")
        for s_idx, src in enumerate(high_sources):
            for i in range(6):
                r = _seed_raw(
                    store,
                    f"{src}-rich-{i:02d}",
                    source=src,
                    kind="transcript_segment" if src == "voice" else "note",
                    title=f"{src} architecture note {i:02d}",
                    text=(
                        f"Note to self: I reviewed high-signal {src} technical record #{i:02d} "
                        "covering retrieval quality and latency benchmarks."
                        if src == "voice"
                        else f"Detailed high-signal {src} technical record #{i:02d} covering retrieval quality."
                    ),
                    t_start=now - 500_000 - s_idx * 10_000 - i * 1_000,
                    episode_id=f"ep_{src.replace('.', '_')}_{i:02d}",
                    context={"capture_mode": "always_on"} if src == "voice" else None,
                )
                if src == "voice":
                    _approve_voice(store, str(r["event"]["id"]))

        win_raw_ids: set[str] = set()
        for i in range(6):
            r = _seed_raw(
                store,
                f"win-rich-{i:02d}",
                source="window",
                kind="window_focus",
                title=f"Terminal window title {i:02d}",
                text=f"Long enough window focus telemetry payload number {i:02d} for tiering test.",
                t_start=now - 500 - i * 100,
                episode_id=f"ep_win_{i:02d}",
            )
            win_raw_ids.add(str(r["event"]["id"]))

        def _fake_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 32):
            v = _unit_vec([1.0, 0.0, 0.0, 0.0])
            return np.stack([v for _ in texts])

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_fake_embed),
        ):
            # 1. Incremental episode backfill (limit=21): balanced across ALL 7 primary sources!
            ep_res = store.index_semantic_incremental(
                kinds=("episode",), limit=21, time_budget_s=10.0
            )
            assert ep_res["indexed"]["episode"] == 21
            assert ep_res["has_more"] is True
            with store._tx(False) as conn:
                ep_src_counts = dict(
                    conn.execute(
                        """SELECT e.primary_source, COUNT(*)
                           FROM semantic_vectors sv
                           JOIN episodes e ON e.id = sv.item_id
                           WHERE sv.item_kind='episode'
                           GROUP BY e.primary_source"""
                    ).fetchall()
                )
            for src in high_sources:
                assert ep_src_counts.get(src, 0) >= 2, f"Missing/starved {src}: {ep_src_counts}"
            assert ep_src_counts.get("wechat", 0) <= 4, f"WeChat dominated episodes: {ep_src_counts}"
            assert ep_src_counts.get("window", 0) == 0, f"Low-priority window jumped ahead: {ep_src_counts}"

            # 2. Incremental raw backfill (limit=18): balanced across rich high-signal sources,
            #    0 future 14-char calendar stubs, 0 window!
            raw_res = store.index_semantic_incremental(
                kinds=("raw",), limit=18, time_budget_s=10.0
            )
            assert raw_res["indexed"]["raw"] == 18
            assert raw_res["has_more"] is True
            with store._tx(False) as conn:
                raw_indexed_rows = conn.execute(
                    """SELECT r.id, r.source
                       FROM semantic_vectors sv
                       JOIN raw_events r ON r.id = sv.item_id
                       WHERE sv.item_kind='raw'"""
                ).fetchall()
            raw_ids_indexed = {str(r["id"]) for r in raw_indexed_rows}
            raw_src_counts: dict[str, int] = {}
            for r in raw_indexed_rows:
                s = str(r["source"])
                raw_src_counts[s] = raw_src_counts.get(s, 0) + 1

            for src in high_sources:
                assert raw_src_counts.get(src, 0) >= 3, f"Missing/starved raw {src}: {raw_src_counts}"
            assert not (raw_ids_indexed & cal_stub_ids), (
                f"14-char future calendar stubs polluted rich raw batch: {raw_src_counts}"
            )
            assert not (raw_ids_indexed & win_raw_ids), (
                f"Low-priority window polluted rich raw batch: {raw_src_counts}"
            )

            # 3. Draining the remaining raw backlog eventually covers window + short stubs cleanly
            for _ in range(10):
                step = store.index_semantic_incremental(
                    kinds=("raw",), limit=32, time_budget_s=10.0
                )
                if not step["has_more"]:
                    break
            assert step["has_more"] is False
            with store._tx(False) as conn:
                all_raw_vecs = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT item_id FROM semantic_vectors WHERE item_kind='raw'"
                    ).fetchall()
                }
            assert cal_stub_ids.issubset(all_raw_vecs)
            assert win_raw_ids.issubset(all_raw_vecs)


# ---------------------------------------------------------------------------
# 5. General Late-Match Snippet Window Centering (Long CJK & EN Docs)
# ---------------------------------------------------------------------------


def test_late_match_snippet_centering_on_long_cjk_and_english_docs(tmp_path: Path) -> None:
    """Long docs where query terms appear well past the first 240 chars MUST center on the
    matched passage (never head-truncating before the hit), including fallback paths."""
    with closing(HubStore(tmp_path / "hub_late_snippet")) as store:
        now = now_ms()
        cjk_head = "前言与日常排期背景：记录了若干常规周会同步和常规构建指标，不涉及目标评测方法论。\n\n" * 28
        cjk_late = (
            "核心评测结论：横评多条技术路线必须固定同一宿主并施加高难度刁难指令，"
            "严格控制单一变量撞天花板才能看清真实架构上限。"
        )
        cjk_tail = "\n\n附录：普通测试日志与常规环境参数记录。\n" * 10
        long_cjk = cjk_head + cjk_late + cjk_tail
        assert long_cjk.index(cjk_late) > 900

        en_head = "General weekly engineering status log with routine infrastructure updates. " * 25
        en_late = (
            "Crucial finding: OrionBench isolates latency variance by locking the host harness "
            "and injecting adversarial edge prompts until saturation."
        )
        long_en = en_head + en_late + (" Trailing notes. " * 15)
        assert long_en.index(en_late) > 1200

        r_cjk = _seed_raw(
            store,
            "late-cjk",
            source="notes.obsidian",
            kind="note",
            title="长篇评测复盘笔记",
            text=long_cjk,
            t_start=now - 20_000,
            episode_id="ep_late_cjk",
        )
        r_en = _seed_raw(
            store,
            "late-en",
            source="ai_chat",
            kind="chat_turn",
            title="Long harness discussion",
            text=long_en,
            t_start=now - 10_000,
            episode_id="ep_late_en",
        )
        rid_cjk = str(r_cjk["event"]["id"])
        rid_en = str(r_en["event"]["id"])

        # CJK late-match check (search_context + get_context_pack)
        q_cjk = "多条技术路线横评怎么固定宿主和刁难指令控制变量撞天花板？"
        sc_cjk = store.search_context(q_cjk, use_semantic=False, agent=True)
        hit_cjk = next(r for r in sc_cjk["raw_matches"] if r["id"] == rid_cjk)
        assert hit_cjk["offset"] > 400
        assert "固定同一宿主" in hit_cjk["snippet"]
        assert "撞天花板" in hit_cjk["snippet"]

        pack_cjk = store.get_context_pack(query=q_cjk, max_tokens=1200, agent=True)
        assert pack_cjk["approx_tokens"] == estimate_text_tokens(pack_cjk["rendered_markdown"])
        assert pack_cjk["approx_tokens"] <= 1200
        p_cjk = next(r for r in pack_cjk["raw_evidence"] if r["id"] == rid_cjk)
        assert p_cjk["offset"] > 400
        assert len(p_cjk["snippet"]) >= 200
        assert "撞天花板" in p_cjk["snippet"]

        # English late-match check
        q_en = "How does OrionBench isolate latency variance with adversarial edge prompts?"
        pack_en = store.get_context_pack(query=q_en, max_tokens=1200, agent=True)
        assert pack_en["approx_tokens"] <= 1200
        p_en = next(r for r in pack_en["raw_evidence"] if r["id"] == rid_en)
        assert p_en["offset"] > 800
        assert "OrionBench" in p_en["snippet"]
        assert "adversarial edge prompts" in p_en["snippet"]

        # Fallback path check: when `snippet` is empty and only `body_text` > 320 is present
        # (and full_text_by_id is empty), get_context_pack MUST still center around the late match!
        orig_impl = store._search_context_impl

        def _strip_precomputed_snippet(*args: Any, **kwargs: Any):
            res_s, meta_s = orig_impl(*args, **kwargs)
            stripped_cands = []
            for cand in meta_s.get("pack_candidates") or []:
                c2 = dict(cand)
                if c2["id"] == rid_cjk:
                    c2["snippet"] = ""
                    c2["offset"] = 0
                    c2["body_text"] = long_cjk
                stripped_cands.append(c2)
            meta_s["pack_candidates"] = stripped_cands
            meta_s["full_text_by_id"] = {}
            return res_s, meta_s

        with patch.object(store, "_search_context_impl", side_effect=_strip_precomputed_snippet):
            pack_fb = store.get_context_pack(query=q_cjk, max_tokens=600, agent=True)
        assert pack_fb["approx_tokens"] <= 600
        p_fb = next(r for r in pack_fb["raw_evidence"] if r["id"] == rid_cjk)
        assert p_fb["offset"] > 400
        assert "固定同一宿主" in p_fb["snippet"]


# ---------------------------------------------------------------------------
# 6. Real Local ONNX Multilingual Margin & Cross-Lingual Recall Sanity Check
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not semantic.semantic_available(), reason="fastembed semantic extra not installed")
def test_real_multilingual_onnx_cjk_crosslingual_margins_and_calendar_stub_rejection(
    tmp_path: Path,
) -> None:
    np = pytest.importorskip("numpy")
    pairs = {
        "EN-same": (
            "How do I configure SQLite WAL mode for concurrent reads?",
            "Setting up SQLite write-ahead logging to allow parallel readers",
        ),
        "EN-diff": (
            "How do I configure SQLite WAL mode for concurrent reads?",
            "Tomorrow morning flight to Tokyo departs at 8:30 AM",
        ),
        "ZH-same": (
            "如何配置本地向量索引避免中文语义召回退化？",
            "本地语义检索在中文查询下的排序与向量覆盖率优化方案",
        ),
        "ZH-diff": (
            "如何配置本地向量索引避免中文语义召回退化？",
            "明天下午三点去牙科诊所洗牙记得带医保卡",
        ),
        "ZH-EN-same": (
            "如何用本地模型评测多路召回准确率？",
            "Evaluating hybrid retrieval accuracy with local models",
        ),
        "ZH-EN-diff": (
            "如何用本地模型评测多路召回准确率？",
            "Weekly grocery list: apples, oat milk, and sourdough bread",
        ),
        "ZH-cal-stub": (
            "最近在做什么开源项目与评测基准？",
            "10:00 牙医复诊",
        ),
    }
    keys = list(pairs.keys())
    flat = [txt for k in keys for txt in pairs[k]]
    vecs = semantic.embed_texts_direct(flat, model_name=semantic.MULTILINGUAL_EMBED_MODEL)
    scores = {k: float(np.dot(vecs[2 * i], vecs[2 * i + 1])) for i, k in enumerate(keys)}

    assert scores["EN-same"] - scores["EN-diff"] >= 0.40, scores
    assert scores["ZH-same"] - scores["ZH-diff"] >= 0.40, scores
    assert scores["ZH-EN-same"] - scores["ZH-EN-diff"] >= 0.40, scores
    assert scores["ZH-cal-stub"] < semantic.DEFAULT_SEMANTIC_MIN_SCORE, scores

    # Real end-to-end ZH <-> EN zero-lexical-overlap semantic recall under full coverage
    with closing(HubStore(tmp_path / "hub_multilingual_e2e")) as store:
        r_en = _seed_raw(
            store,
            "ml-en-doc",
            title="Hybrid retrieval benchmark",
            text="Evaluating hybrid retrieval accuracy with local quantized embedding models.",
            episode_id="ep_ml_en",
        )
        _seed_raw(
            store,
            "ml-cal-doc",
            source="calendar.local",
            kind="calendar_event",
            title="牙医复诊",
            text="明天下午三点去牙科诊所洗牙记得带医保卡",
            episode_id="ep_ml_cal",
        )
        idx = store.index_semantic_incremental(
            kinds=("memory", "episode", "raw"), limit=16, time_budget_s=15.0
        )
        assert idx["status"] == "ok"
        assert idx["model"] == semantic.MULTILINGUAL_EMBED_MODEL
        assert idx["indexed"]["raw"] == 2

        q_zh = "如何用本地模型评测多路召回准确率？"
        bm25 = store.search_context(q_zh, use_semantic=False, agent=True)
        assert not bm25["raw_matches"]

        hybrid = store.search_context(q_zh, use_semantic=True, agent=True)
        assert hybrid["raw_matches"]
        assert hybrid["raw_matches"][0]["id"] == r_en["event"]["id"]
