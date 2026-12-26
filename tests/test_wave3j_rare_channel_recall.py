"""Wave 3J-3 regression suite: Root-cause fixes for rare-channel retrieval starvation
(`voice`, `calendar.local`, `clipboard`, `browser`).

Covers all 4 zero-hardcoding fixes:
  1. `_supplement_non_tool_rows()` bailout raised to `fetch_cap` (plus tool-dominance
     trigger & bounded ranked prefix CTE so mechanical tool floods never drop rare
     channels ranked `#260+` or trigger full-table OR latency spikes).
  2. Deterministic 2-pass round-robin per-source stratification in OR-backfill
     (`_stratify_or_tail_candidates`) replacing greedy `per_src_extra < 8` so matching
     rare channels always reach salience scoring past 200+ high-volume hits.
  3. Match-tier-scoped `title_only` browser demotion (`_match_quality_tier` &
     `_demote_title_only_within_tier`) in both `_query_raw_fts_with_chunks()` and
     `_search_context_impl()` so exact `AND` and strong multi-term `OR` browser title
     hits beat weaker single-term non-browser `OR` noise while full-body `page_read`
     and substantive same-tier docs stay ahead of `title_only`.
  4. Sparse-channel guaranteed floor in `index_semantic_incremental()` /
     `_interleave_source_buckets()` so low-volume active channels (`calendar.local`,
     `voice`, `dev.github`, `notes.manual`, etc.) rapidly reach full semantic coverage
     without breaking Wave 3B/3E/3G interleaved rollover or `<24`-char stub guards.
"""

from __future__ import annotations

import struct
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_hub import semantic
from context_hub.models import MemoryCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.tokenizer import fts_match_query_or
from context_hub.tool_signal import is_mechanical_ai_tool_record


class _FakeMatrix:
    """Stdlib-only 2D float32 matrix stub for fast deterministic semantic indexing tests."""

    def __init__(self, rows: int, dim: int = 4) -> None:
        self.ndim = 2
        self.shape = (rows, dim)
        self._row_bytes = struct.pack(f"<{dim}f", *([0.5] * dim))

    def __getitem__(self, idx: int) -> bytes:
        return self._row_bytes


class _FakeEmbedCache:
    """Deterministic embedder counting embedded batches without touching network/ONNX."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def embed_texts(
        self, texts: list[str], *, model_name: str, batch_size: int = 32
    ) -> _FakeMatrix:
        self.texts.extend(texts)
        return _FakeMatrix(len(texts), 4)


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
    t_end: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    locator: str | None = None,
    url: str | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    content: dict[str, Any] = {"title": title, "text": text}
    if url is not None:
        content["url"] = url
        content["url_norm"] = url
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 1000,
        actor=actor,
        project=project,
        episode_id=episode_id,
        content=content,
        context=dict(context or {}),
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or url or f"test://{source}/{ev_id}",
        },
        privacy={"tier": privacy},
    )


def _make_browser_visit(
    ev_id: str,
    title: str,
    *,
    url: str,
    body: str | None = None,
    kind: str = "page_visit",
    t_start: int,
    episode_id: str,
    extra_ctx: dict[str, Any] | None = None,
) -> RawEventIn:
    ctx: dict[str, Any] = {
        "capture_method": "history" if body is None else "mv3",
        "engine": "chromium",
        "profile_ref": "synthetic",
        "page_ref": ev_id,
        "visit_id": ev_id,
        "dwell_ms": 5000,
        "duration_source": "visit_duration" if body is None else "foreground",
        "content_source": "metadata_only" if body is None else "dom",
    }
    if extra_ctx:
        ctx.update(extra_ctx)
    return _make_ev(
        ev_id,
        source="browser",
        kind=kind,
        actor="self",
        title=title,
        text=f"{title}\n{url}" if body is None else body,
        t_start=t_start,
        episode_id=episode_id,
        context=ctx,
        locator=url,
        url=url,
    )


def _approve_voice(store: HubStore, raw_id: str) -> None:
    store.verify_voice_transcript(raw_id, verified=True)
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET event_json=json_set(event_json,'$.context.speaker_assessment',?) WHERE id=?",
            ("personal_note", raw_id),
        )
    with store._tx(False) as conn:
        allowed = conn.execute(
            "SELECT rm_voice_allowed(event_json, body_text, privacy_tier) FROM raw_events WHERE id=?",
            (raw_id,),
        ).fetchone()[0]
    assert allowed >= 1, f"Approved voice fixture {raw_id} failed rm_voice_allowed ({allowed})"


# ---------------------------------------------------------------------------
# Fix 1: `_supplement_non_tool_rows` Bailout & Bounded CTE Under Tool Floods
# ---------------------------------------------------------------------------


def test_w3j_fix1_non_tool_supplement_rescues_rare_channels_past_340_tool_and_20_prose_rows(
    tmp_path: Path,
) -> None:
    """Reproduces #302 §1.1 adversarially:
    - 340 short mechanical tool rows + 20 short `ai_chat` prose rows occupy the ENTIRE
      top-360 raw BM25 prefix (`non_tool_cnt = 20 >= old limit + offset = 10` AND
      exceeds `sub_cap = 320`!).
    - Matching `voice`, `calendar.local`, and `clipboard` hits genuinely sit at raw BM25
      rank `#360+` (verified directly against `raw_fts`!), yet `_supplement_non_tool_rows()`
      rescues all 3 into the top results of `list_raw`, `search_context`, and `get_context_pack`."""
    base = now_ms() - 900_000
    terms = ("solstice", "offsite", "agenda")
    with closing(HubStore(tmp_path / "hub_w3j_fix1")) as store:
        with store.batch_write():
            # 340 short mechanical tool rows cycling across all 3 query terms -> short docs
            # with balanced IDF dominate raw BM25 ranks #0..#339!
            for i in range(340):
                tok = terms[i % 3]
                body = (
                    f"[tool_call: exec] {tok} {tok} {tok}"
                    if i % 2 == 0
                    else f"[tool_result: exec]\n{tok} {tok} {tok}"
                )
                store.ingest_event(
                    _make_ev(
                        f"tool_{i:03d}",
                        source="ai_chat",
                        kind="chat_turn",
                        actor="codex",
                        title=f"[codex] cmd {i}",
                        text=body,
                        t_start=base + i * 500,
                        episode_id="ep_tool_flood",
                        context={"role": "tool" if i % 2 else "assistant", "origin": "tool"},
                    ),
                    write_l0=False,
                    sync_md=False,
                )

            # 20 short `ai_chat` prose rows matching 1 term (`non_tool_cnt = 20 >= old limit+offset = 10`,
            # `< fetch_cap = 64`). Placed right inside the top-320 prefix alongside tool rows!
            for i in range(20):
                tok = terms[i % 3]
                store.ingest_event(
                    _make_ev(
                        f"prose_{i:02d}",
                        source="ai_chat",
                        kind="chat_turn",
                        actor="self",
                        title=f"Quick chat {i}",
                        text=f"{tok} {tok} {tok} ok",
                        t_start=base + 250_000 + i * 500,
                        episode_id=f"ep_prose_{i:02d}",
                    ),
                    write_l0=False,
                    sync_md=False,
                )

            # 3 longer rare-channel gold hits matching ALL 3 terms (`solstice`, `offsite`, `agenda`)
            # coherently in one passage, padded with enough neutral context that raw BM25 ranks
            # them strictly past #340!
            pad_a = "Background archive section covering routine hardware telemetry and build metrics. " * 28
            pad_b = "Quarterly maintenance appendix listing standard service checks and room rosters. " * 28
            pad_c = "Supplemental logistics reference detailing regional flight schedules and catering. " * 28
            r_voice = store.ingest_event(
                _make_ev(
                    "gold_voice",
                    source="voice",
                    kind="transcript_segment",
                    actor="self",
                    title="Commute voice memo",
                    text=(
                        f"{pad_a} Note to self: I need to finalize the solstice offsite agenda "
                        "and confirm the keynote speaker order before Friday."
                    ),
                    t_start=base + 10_000,
                    episode_id="ep_gold_voice",
                    context={"capture_mode": "always_on", "session_id": "vs-solstice"},
                ),
                write_l0=False,
                sync_md=False,
            )
            store.ingest_event(
                _make_ev(
                    "gold_calendar",
                    source="calendar.local",
                    kind="calendar_event",
                    actor="self",
                    title="Quarterly Sync",
                    text=(
                        f"{pad_b} Calendar invite: solstice offsite agenda review with "
                        "design and engineering leads at 10am."
                    ),
                    t_start=base + 11_000,
                    episode_id="ep_gold_cal",
                ),
                write_l0=False,
                sync_md=False,
            )
            store.ingest_event(
                _make_ev(
                    "gold_clip",
                    source="clipboard",
                    kind="copy",
                    actor="self",
                    title="Copied draft",
                    text=(
                        f"{pad_c} Copied checklist for the solstice offsite agenda including "
                        "venue map and catering budget."
                    ),
                    t_start=base + 12_000,
                    episode_id="ep_gold_clip",
                ),
                write_l0=False,
                sync_md=False,
            )
        _approve_voice(store, str(r_voice["event"]["id"]))

        q = "solstice offsite agenda unmatched_anchor"
        fts_or = fts_match_query_or(q)
        assert fts_or
        # Adversarially prove all 3 rare channels sit past BM25 rank #320 (past sub_cap)!
        with store._tx(False) as conn:
            bm_order = [
                str(r[0])
                for r in conn.execute(
                    "SELECT raw_id FROM raw_fts WHERE raw_fts MATCH ? ORDER BY bm25(raw_fts)",
                    (fts_or,),
                ).fetchall()
            ]
        for gold_id in ("gold_voice", "gold_calendar", "gold_clip"):
            assert bm_order.index(gold_id) >= 320, (
                f"Fixture must push {gold_id} past sub_cap=320 in raw BM25, got rank {bm_order.index(gold_id)}"
            )

        # 1. `list_raw` & `search_context`: ALL 3 rare channels surface at top-3!
        raw_hits = store.list_raw(q=q, agent=True, limit=10)
        assert {r["id"] for r in raw_hits[:3]} == {"gold_voice", "gold_calendar", "gold_clip"}, [
            r["id"] for r in raw_hits
        ]

        t0 = time.perf_counter()
        res = store.search_context(q, agent=True, limit=10, use_semantic=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert {r["id"] for r in res["raw_matches"][:3]} == {
            "gold_voice",
            "gold_calendar",
            "gold_clip",
        }, [r["id"] for r in res["raw_matches"]]
        assert not any(r["id"].startswith("tool_") for r in res["raw_matches"][:3])
        assert elapsed_ms < 500.0, f"Supplemented OR query too slow: {elapsed_ms:.1f}ms"

        # 2. `get_context_pack`: retains all 3 rare channels with 0 mechanical tool leakage
        pack = store.get_context_pack(query=q, max_tokens=1800, agent=True)
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        assert {"gold_voice", "gold_calendar", "gold_clip"}.issubset(set(pack_ids)), pack_ids
        assert not any(pid.startswith("tool_") for pid in pack_ids)

        # 3. Tool-intent escape hatch still recalls mechanical tool rows cleanly
        tool_res = store.search_context(
            "what shell command ran solstice?", agent=True, limit=10, use_semantic=False
        )
        assert any(r["id"].startswith("tool_") for r in tool_res["raw_matches"])

        # 4. Verify chunked FTS (`raw_chunks_fts`) supplementation path executes cleanly too
        from context_hub.blob_store import INLINE_BODY_LIMIT

        long_chunk_body = (
            ("Unrelated architectural preamble covering routine logging tasks. " * 220)
            + "\nFinal decision: solstice offsite agenda confirmed with chunked blob verification.\n"
        )
        assert len(long_chunk_body) > INLINE_BODY_LIMIT
        store.ingest_event(
            _make_ev(
                "gold_chunked_note",
                source="notes.manual",
                kind="note",
                title="Long Offsite Spec",
                text=long_chunk_body,
                t_start=base + 15_000,
                episode_id="ep_gold_chunk",
            ),
            write_l0=False,
            sync_md=False,
        )
        chunk_hits = store.list_raw(q=q, agent=True, limit=10)
        assert "gold_chunked_note" in {r["id"] for r in chunk_hits[:4]}, [
            r["id"] for r in chunk_hits
        ]


def test_w3j_fix1_skips_redundant_supplement_when_non_tool_coverage_already_abundant(
    tmp_path: Path,
) -> None:
    """Guard against #321 live-scale latency regression: when the unfiltered prefix already
    contains abundant non-tool rows (`>= fetch_cap + 64` = 128) alongside `<50%` mechanical
    tool rows, `_supplement_non_tool_rows()` MUST NOT fire a second FTS+table scan."""
    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_w3j_fix1_bailout")) as store:
        with store.batch_write():
            # 180 non-tool prose rows + 60 mechanical tool rows (25% tool, 180 >= 128 non-tool!)
            for i in range(180):
                store.ingest_event(
                    _make_ev(
                        f"abundant_prose_{i:03d}",
                        source="ai_chat",
                        kind="chat_turn",
                        actor="self",
                        title=f"Abundant note {i}",
                        text=f"quartzline topic note {i} with regular prose.",
                        t_start=base + i * 500,
                        episode_id=f"ep_ab_p_{i:03d}",
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            for i in range(60):
                store.ingest_event(
                    _make_ev(
                        f"abundant_tool_{i:03d}",
                        source="ai_chat",
                        kind="chat_turn",
                        actor="codex",
                        title=f"[codex] cmd {i}",
                        text=f"[tool_call: exec] echo quartzline_{i}",
                        t_start=base + 200_000 + i * 500,
                        episode_id="ep_ab_tool",
                        context={"role": "assistant", "origin": "tool"},
                    ),
                    write_l0=False,
                    sync_md=False,
                )

        executed_sql: list[str] = []
        with store._tx(False) as conn:
            conn.set_trace_callback(executed_sql.append)
            try:
                hits, _, _ = store._query_raw_fts_with_chunks(
                    conn,
                    q="quartzline missing_second_term",
                    agent=True,
                    limit=10,
                    filter_voice=True,
                )
            finally:
                conn.set_trace_callback(None)
        assert len(hits) == 10
        assert not any(h["id"].startswith("abundant_tool_") for h in hits)
        supp_queries = [
            sql
            for sql in executed_sql
            if "WITH ranked AS" in sql and "NOT (" in sql
        ]
        assert supp_queries == [], (
            f"Unexpected redundant supplement CTE executed when 180 non-tool rows already present: {supp_queries}"
        )


# ---------------------------------------------------------------------------
# Fix 2: 2-Pass Round-Robin Per-Source Stratification in OR-Backfill
# ---------------------------------------------------------------------------


def test_w3j_fix2_stratify_or_tail_candidates_admits_all_underrepresented_sources_deterministically() -> None:
    """Direct unit test for `_stratify_or_tail_candidates`: 4 high-volume sources in head+tail
    MUST NOT consume all 32 extra slots before rare channels get their Pass-1 turns."""
    row_by_id: dict[str, dict[str, Any]] = {}
    head: list[tuple[str, float]] = []
    tail: list[tuple[str, float]] = []

    heavy_sources = ("ai_chat", "notes.obsidian", "wechat", "window")
    rare_sources = ("voice", "calendar.local", "clipboard", "browser")

    # 64 head items: 16 from each of the 4 heavy sources (0 from rare sources)
    for idx in range(64):
        src = heavy_sources[idx % 4]
        rid = f"head_{src}_{idx:02d}"
        row_by_id[rid] = {"id": rid, "source": src, "kind": "note", "body_text": "prose"}
        head.append((rid, -10.0 + idx * 0.01))

    # 160 heavy tail items ahead of 12 rare tail items + 10 mechanical tool tail items
    for idx in range(160):
        src = heavy_sources[idx % 4]
        rid = f"tail_{src}_{idx:03d}"
        row_by_id[rid] = {"id": rid, "source": src, "kind": "note", "body_text": "prose"}
        tail.append((rid, -8.0 + idx * 0.01))
    for idx in range(10):
        rid = f"tail_tool_{idx:02d}"
        row_by_id[rid] = {
            "id": rid,
            "source": "ai_chat",
            "kind": "chat_turn",
            "body_text": "[tool_call: exec] ls",
        }
        tail.append((rid, -7.0 + idx * 0.01))
    for s_idx, src in enumerate(rare_sources):
        for k in range(3):
            rid = f"tail_{src}_{k}"
            row_by_id[rid] = {"id": rid, "source": src, "kind": "note", "body_text": "rare prose"}
            tail.append((rid, -5.0 + s_idx * 0.1 + k * 0.01))

    out1 = HubStore._stratify_or_tail_candidates(
        head,
        tail,
        row_by_id,
        extra_budget=32,
        underrep_threshold=2,
        pass1_per_source=2,
        max_per_source=8,
        skip_predicate=is_mechanical_ai_tool_record,
    )
    out2 = HubStore._stratify_or_tail_candidates(
        head,
        tail,
        row_by_id,
        extra_budget=32,
        underrep_threshold=2,
        pass1_per_source=2,
        max_per_source=8,
        skip_predicate=is_mechanical_ai_tool_record,
    )
    assert out1 == out2, "Stratification must be strictly deterministic"
    assert len(out1) == 64 + 32

    admitted_tail_ids = [rid for rid, _ in out1[64:]]
    assert not any(rid.startswith("tail_tool_") for rid in admitted_tail_ids)
    # Pass 1 admitted at least 2 docs from EVERY rare channel (previously 0 for all 4!)
    for src in rare_sources:
        cnt = sum(1 for rid in admitted_tail_ids if row_by_id[rid]["source"] == src)
        assert cnt >= 2, f"Rare source {src} starved in tail stratification: {cnt}"
    # Pass 2 still respects max_per_source=8 cap for every heavy source
    for src in heavy_sources:
        cnt = sum(1 for rid in admitted_tail_ids if row_by_id[rid]["source"] == src)
        assert 1 <= cnt <= 8, f"Heavy source {src} count out of bounds: {cnt}"


def test_w3j_fix2_rare_channels_survive_220_four_high_volume_sources_e2e(
    tmp_path: Path,
) -> None:
    """End-to-end adversarial proof: rare `voice`, `calendar.local`, and `clipboard` gold
    hits genuinely ranked `#220+` in raw BM25 behind 220 `ai_chat` + `notes.obsidian` +
    `wechat` + `window` distractors survive into top-3 of `list_raw`, `search_context`,
    and `get_context_pack`."""
    base = now_ms() - 1_200_000
    terms = ("zephyr", "budget", "cutover")
    with closing(HubStore(tmp_path / "hub_w3j_fix2_e2e")) as store:
        heavy_sources = (
            ("ai_chat", "chat_turn"),
            ("notes.obsidian", "note"),
            ("wechat", "chat_message"),
            ("window", "window_focus"),
        )
        with store.batch_write():
            # 220 short high-volume distractors (55 per source) cycling across the 3 terms
            # so ALL 220 dominate raw BM25 ranks #0..#219!
            for s_idx, (src, kind) in enumerate(heavy_sources):
                for i in range(55):
                    tok = terms[(s_idx * 55 + i) % 3]
                    store.ingest_event(
                        _make_ev(
                            f"heavy_{s_idx}_{i:02d}",
                            source=src,
                            kind=kind,
                            title=f"Daily status {s_idx}-{i}",
                            text=f"{tok} {tok} {tok} ping {i}",
                            t_start=base + s_idx * 100_000 + i * 500,
                            episode_id=f"ep_h_{s_idx}_{i:02d}",
                        ),
                        write_l0=False,
                        sync_md=False,
                    )

            # 3 longer rare-channel gold hits (pushed to raw BM25 rank #220+ past old
            # salience_cap=64 AND old sub_cap=192!) matching ALL 3 query terms coherently.
            pad_v = "Weekly hardware engineering status update covering routine lab calibration. " * 28
            pad_c = "Department administrative notice detailing building access and room booking. " * 28
            pad_p = "General operations reference manual with standard onboarding guidelines. " * 28
            r_voice = store.ingest_event(
                _make_ev(
                    "rare_voice_gold",
                    source="voice",
                    kind="transcript_segment",
                    title="Commute voice memo",
                    text=(
                        f"{pad_v} Note to self: I approved the zephyr budget cutover "
                        "schedule and fallback rollback threshold."
                    ),
                    t_start=base + 1_000,
                    episode_id="ep_rare_voice",
                    context={"capture_mode": "always_on", "session_id": "vs-zephyr"},
                ),
                write_l0=False,
                sync_md=False,
            )
            store.ingest_event(
                _make_ev(
                    "rare_cal_gold",
                    source="calendar.local",
                    kind="calendar_event",
                    title="Finance Review",
                    text=(
                        f"{pad_c} Meeting invite: zephyr budget cutover sign-off "
                        "with ops team on Thursday morning."
                    ),
                    t_start=base + 2_000,
                    episode_id="ep_rare_cal",
                ),
                write_l0=False,
                sync_md=False,
            )
            store.ingest_event(
                _make_ev(
                    "rare_clip_gold",
                    source="clipboard",
                    kind="copy",
                    title="Clipboard snippet",
                    text=(
                        f"{pad_p} Pasted runbook: zephyr budget cutover verification "
                        "command list and owner contacts."
                    ),
                    t_start=base + 3_000,
                    episode_id="ep_rare_clip",
                ),
                write_l0=False,
                sync_md=False,
            )
        _approve_voice(store, str(r_voice["event"]["id"]))

        q = "zephyr budget cutover absent_fourth_term"
        fts_or = fts_match_query_or(q)
        assert fts_or
        # Adversarially prove all 3 rare channels truly sit past BM25 rank #220!
        with store._tx(False) as conn:
            bm_order = [
                str(r[0])
                for r in conn.execute(
                    "SELECT raw_id FROM raw_fts WHERE raw_fts MATCH ? ORDER BY bm25(raw_fts)",
                    (fts_or,),
                ).fetchall()
            ]
        for gold_id in ("rare_voice_gold", "rare_cal_gold", "rare_clip_gold"):
            assert bm_order.index(gold_id) >= 220, (
                f"Fixture must push {gold_id} past rank #220 in raw BM25, got {bm_order.index(gold_id)}"
            )

        raw_hits = store.list_raw(q=q, agent=True, limit=10)
        assert {r["id"] for r in raw_hits[:3]} == {
            "rare_voice_gold",
            "rare_cal_gold",
            "rare_clip_gold",
        }, [r["id"] for r in raw_hits]

        res = store.search_context(q, agent=True, limit=10, use_semantic=False)
        assert {r["id"] for r in res["raw_matches"][:3]} == {
            "rare_voice_gold",
            "rare_cal_gold",
            "rare_clip_gold",
        }, [r["id"] for r in res["raw_matches"]]

        pack = store.get_context_pack(query=q, max_tokens=1800, agent=True)
        pack_ids = {r["id"] for r in pack["raw_evidence"]}
        assert {"rare_voice_gold", "rare_cal_gold", "rare_clip_gold"}.issubset(pack_ids), pack_ids

        # Guard against false-positive inflation: a weak 1-term rare hit must NOT displace
        # stronger 3-term high-volume hits!
        store.ingest_event(
            _make_ev(
                "weak_rare_clip",
                source="clipboard",
                kind="copy",
                title="Stray clip",
                text="Passing mention of cobalt_guard_only_one_term without other concepts.",
                t_start=base + 900_000,
                episode_id="ep_weak_clip",
            ),
            write_l0=False,
            sync_md=False,
        )
        for i in range(4):
            store.ingest_event(
                _make_ev(
                    f"strong_chat_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"Strong multi-term chat {i}",
                    text=(
                        f"Detailed review {i}: cobalt_guard_only_one_term paired with "
                        "amber_ledger and quartz_shard routing."
                    ),
                    t_start=base + 800_000 + i * 1000,
                    episode_id=f"ep_strong_chat_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )
        q_guard = "cobalt_guard_only_one_term amber_ledger quartz_shard missing_fourth"
        guard_top4 = [r["id"] for r in store.list_raw(q=q_guard, agent=True, limit=4)]
        assert "weak_rare_clip" not in guard_top4
        assert all(rid.startswith("strong_chat_") for rid in guard_top4)


# ---------------------------------------------------------------------------
# Fix 3: Match-Tier-Scoped `title_only` Browser Demotion
# ---------------------------------------------------------------------------


def test_w3j_fix3_demote_title_only_within_tier_unit_invariants() -> None:
    """Direct unit tests on `_match_quality_tier` and `_demote_title_only_within_tier`."""
    t_and = HubStore._match_quality_tier(in_and=True, is_low_sig=False)
    t_or3 = HubStore._match_quality_tier(
        in_and=False, is_low_sig=False, matched_score=3.0, matched_units=3, coverage=0.75
    )
    t_or2 = HubStore._match_quality_tier(
        in_and=False, is_low_sig=False, matched_score=2.0, matched_units=2, coverage=0.40
    )
    t_or1 = HubStore._match_quality_tier(
        in_and=False, is_low_sig=False, matched_score=1.0, matched_units=1, coverage=0.25
    )
    t_low = HubStore._match_quality_tier(in_and=True, is_low_sig=True)
    t_tool = HubStore._match_quality_tier(in_and=True, is_low_sig=False, is_mech_tool=True)
    assert t_and < t_or3 < t_or2 < t_or1 < t_low < t_tool

    # 1. Exact AND title_only beats weaker OR noise AND is not pulled down by trailing tool AND row!
    items_1 = [
        ("br_and_title", True, t_and),
        ("chat_or1", False, t_or1),
        ("note_or2", False, t_or2),
        ("tool_and", False, t_tool),
    ]
    out_1 = HubStore._demote_title_only_within_tier(
        items_1, is_title_only=lambda x: x[1], tier_of=lambda x: x[2]
    )
    assert [x[0] for x in out_1] == ["br_and_title", "chat_or1", "note_or2", "tool_and"]

    # 2. Same-tier real body (`page_read` or `ai_chat`) beats `title_only`, while weaker noise stays behind!
    items_2 = [
        ("br_and_title", True, t_and),
        ("br_and_read", False, t_and),
        ("chat_or1", False, t_or1),
    ]
    out_2 = HubStore._demote_title_only_within_tier(
        items_2, is_title_only=lambda x: x[1], tier_of=lambda x: x[2]
    )
    assert [x[0] for x in out_2] == ["br_and_read", "br_and_title", "chat_or1"]

    # 3. Non-title_only relative order is 100% preserved (never scrambles semantic/CE order!)
    items_3 = [
        ("sem_paraphrase", False, t_or1),
        ("lex_two_term", False, t_or2),
        ("br_weak_title", True, t_or1),
    ]
    out_3 = HubStore._demote_title_only_within_tier(
        items_3, is_title_only=lambda x: x[1], tier_of=lambda x: x[2]
    )
    assert [x[0] for x in out_3] == ["sem_paraphrase", "lex_two_term", "br_weak_title"]


def test_w3j_fix3_browser_title_only_beats_single_term_or_noise_and_yields_to_same_tier_page_read(
    tmp_path: Path,
) -> None:
    """End-to-end proof across `list_raw` AND `search_context`:
    - Exact multi-term `AND` `title_only` browser hit beats 12 single-term non-browser OR hits.
    - Strong multi-term `OR` `title_only` browser hit beats 12 single-term non-browser OR hits.
    - Full-body `page_read` in the SAME match tier still ranks ahead of `title_only`.
    - Low-signal feed homepages remain demoted behind normal hits."""
    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_w3j_fix3")) as store:
        # 12 single-term non-browser OR noise hits matching ONLY "caching"
        for i in range(12):
            store.ingest_event(
                _make_ev(
                    f"noise_chat_{i:02d}",
                    source="ai_chat" if i % 2 == 0 else "notes.obsidian",
                    kind="chat_turn" if i % 2 == 0 else "note",
                    title=f"Caching note {i:02d}",
                    text=f"Brief unrelated mention of caching tweak {i:02d} in local scripts.",
                    t_start=base + 100_000 + i * 1000,
                    episode_id=f"ep_noise_{i:02d}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Title-only browser page_visit (`page_signal == 1`) matching ALL query terms!
        store.ingest_event(
            _make_browser_visit(
                "br_title_exact",
                "HeliosEdge Worker Caching Playbook",
                url="https://docs.heliosedge.example/guides/worker-caching-playbook",
                body=None,  # metadata_only -> title_only (page_signal == 1)
                t_start=base + 10_000,
                episode_id="ep_br_title",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Low-signal browser feed homepage (`curation_tier="low_signal"`)
        store.ingest_event(
            _make_browser_visit(
                "br_low_feed",
                "HeliosEdge Worker Caching Feed",
                url="https://x.com/home",
                body=None,
                t_start=base + 20_000,
                episode_id="ep_br_feed",
                extra_ctx={"curation_tier": "low_signal"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # A. Exact multi-term AND query: `br_title_exact` MUST rank #0 ahead of all 12 OR noise hits!
        q_and = "HeliosEdge Worker Caching"
        raw_and = store.list_raw(q=q_and, agent=True, limit=5)
        assert raw_and and raw_and[0]["id"] == "br_title_exact", [r["id"] for r in raw_and]

        sc_and = store.search_context(q_and, agent=True, limit=5, use_semantic=False)
        assert sc_and["raw_matches"], "Expected raw_matches for AND query"
        assert sc_and["raw_matches"][0]["id"] == "br_title_exact", [
            r["id"] for r in sc_and["raw_matches"]
        ]
        assert sc_and["raw_matches"][0]["content_quality"] == "title_only"
        assert sc_and["raw_matches"][0]["snippet"] == ""

        # B. Natural-language multi-term OR query (0 AND hits!): 3-term `br_title_exact`
        #    MUST STILL beat all 12 single-term non-browser OR noise hits!
        q_or = "HeliosEdge Worker Caching Playbook UnmatchedAnchor"
        sc_or = store.search_context(q_or, agent=True, limit=5, use_semantic=False)
        assert sc_or["raw_matches"] and sc_or["raw_matches"][0]["id"] == "br_title_exact", [
            r["id"] for r in sc_or["raw_matches"]
        ]
        pack_and = store.get_context_pack(query=q_and, max_tokens=1600, agent=True)
        assert pack_and["raw_evidence"] and pack_and["raw_evidence"][0]["id"] == "br_title_exact", [
            r["id"] for r in pack_and["raw_evidence"]
        ]

        # C. Now add a DISTINCT full-body `page_read` (`page_signal == 2`) in the SAME match tier!
        #    `page_read` MUST beat `title_only`, AND BOTH MUST beat single-term non-browser OR noise!
        store.ingest_event(
            _make_browser_visit(
                "br_page_read",
                "HeliosEdge Worker Caching Playbook Deep Dive",
                url="https://docs.heliosedge.example/guides/worker-caching-deep-dive",
                body=(
                    "Comprehensive production guide for HeliosEdge Worker Caching Playbook: "
                    "configure stale-while-revalidate headers, edge TTL keys, and cache purge hooks. "
                    + ("Additional architectural commentary and benchmark notes. " * 8)
                ),
                kind="page_read",
                t_start=base + 5_000,
                episode_id="ep_br_read",
            ),
            write_l0=False,
            sync_md=False,
        )

        for q_check in (q_and, q_or):
            raw_check = store.list_raw(q=q_check, agent=True, limit=6)
            assert [r["id"] for r in raw_check[:2]] == ["br_page_read", "br_title_exact"], (
                f"Expected [page_read, title_only] ahead of OR noise for {q_check!r}, "
                f"got {[r['id'] for r in raw_check]}"
            )
            sc_check = store.search_context(q_check, agent=True, limit=6, use_semantic=False)
            assert [r["id"] for r in sc_check["raw_matches"][:2]] == [
                "br_page_read",
                "br_title_exact",
            ], (
                f"search_context misordered for {q_check!r}: "
                f"{[r['id'] for r in sc_check['raw_matches']]}"
            )
            ids_check = [r["id"] for r in sc_check["raw_matches"]]
            if "br_low_feed" in ids_check:
                assert ids_check.index("br_low_feed") > ids_check.index("br_title_exact")


# ---------------------------------------------------------------------------
# Fix 4: Sparse-Channel Semantic Indexing Floor (Batch 1 Coverage + Index EQP)
# ---------------------------------------------------------------------------


def test_w3j_fix4_sparse_channel_semantic_floor_covers_calendar_and_voice_in_batch_1(
    tmp_path: Path,
) -> None:
    """In a skewed corpus (4 dense channels × 40 items vs tiny `calendar.local`, `voice`,
    `dev.github`, `notes.manual`), Batch 1 reserves a guaranteed sparse-channel floor
    so low-volume active channels reach semantic coverage immediately, while preserving
    Wave 3G interleaved episode/raw quotas, `<24`-char stub exclusion, and covering-index EQP."""
    base = now_ms() - 2_000_000
    fake = _FakeEmbedCache()

    with closing(HubStore(tmp_path / "hub_w3j_fix4")) as store:
        dense_specs = (
            ("ai_chat", "chat_turn"),
            ("wechat", "chat_message"),
            ("notes.obsidian", "note"),
            ("browser", "page_read"),
        )
        sparse_specs = (
            ("calendar.local", "calendar_event", 6),
            ("voice", "transcript_segment", 8),
            ("dev.github", "pull_request", 5),
            ("notes.manual", "note", 4),
        )
        first_raw_id = None
        voice_ids: list[str] = []
        cal_stub_ids: set[str] = set()
        win_ids: set[str] = set()

        with store.batch_write():
            # 4 dense channels × 40 rich items/episodes = 160 dense items
            for s_idx, (src, kind) in enumerate(dense_specs):
                for i in range(40):
                    ev = (
                        _make_browser_visit(
                            f"dense_{src}_{i:02d}",
                            f"Dense {src} article {i:02d}",
                            url=f"https://docs.example.test/{src}/{i:02d}",
                            body=f"Substantive dense {src} engineering article #{i:02d} covering retrieval pipelines.",
                            kind="page_read",
                            t_start=base + 500_000 + s_idx * 100_000 + i * 500,
                            episode_id=f"ep_d_{src.replace('.', '_')}_{i:02d}",
                        )
                        if src == "browser"
                        else _make_ev(
                            f"dense_{src}_{i:02d}",
                            source=src,
                            kind=kind,
                            title=f"Dense {src} record {i:02d}",
                            text=f"Substantive dense {src} engineering record #{i:02d} covering retrieval pipelines.",
                            t_start=base + 500_000 + s_idx * 100_000 + i * 500,
                            episode_id=f"ep_d_{src.replace('.', '_')}_{i:02d}",
                        )
                    )
                    res = store.ingest_event(ev, write_l0=False, sync_md=False)
                    if first_raw_id is None:
                        first_raw_id = str(res["event"]["id"])

            # 4 sparse high-signal channels with older timestamps
            for s_idx, (src, kind, count) in enumerate(sparse_specs):
                for i in range(count):
                    res = store.ingest_event(
                        _make_ev(
                            f"sparse_{src}_{i:02d}",
                            source=src,
                            kind=kind,
                            title=f"Sparse {src} item {i:02d}",
                            text=(
                                f"Note to self: I reviewed substantive {src} personal memo #{i:02d} "
                                "covering quarterly architecture planning and launch milestones."
                            ),
                            t_start=base + s_idx * 10_000 + i * 500,
                            episode_id=f"ep_s_{src.replace('.', '_')}_{i:02d}",
                            context={"capture_mode": "always_on"} if src == "voice" else None,
                        ),
                        write_l0=False,
                        sync_md=False,
                    )
                    if src == "voice":
                        voice_ids.append(str(res["event"]["id"]))

            # 6 <24-char calendar stubs + 6 low-priority window records
            for i in range(6):
                r_stub = store.ingest_event(
                    _make_ev(
                        f"cal_stub_{i:02d}",
                        source="calendar.local",
                        kind="calendar_event",
                        title="复诊",
                        text=f"10:00 牙医复诊{i:02d}",
                        t_start=base + 1_500_000 + i * 500,
                        episode_id=f"ep_cal_stub_{i:02d}",
                    ),
                    write_l0=False,
                    sync_md=False,
                )
                cal_stub_ids.add(str(r_stub["event"]["id"]))
                r_win = store.ingest_event(
                    _make_ev(
                        f"win_low_{i:02d}",
                        source="window",
                        kind="window_focus",
                        title=f"Terminal focus {i:02d}",
                        text=f"Long enough window telemetry event payload number {i:02d}.",
                        t_start=base + 1_600_000 + i * 500,
                        episode_id=f"ep_win_low_{i:02d}",
                    ),
                    write_l0=False,
                    sync_md=False,
                )
                win_ids.add(str(r_win["event"]["id"]))

        for vid in voice_ids:
            _approve_voice(store, vid)

        # Seed 4 memories to verify Wave 3G memory-first -> interleaved episode/raw rollover stays exact!
        for m in range(4):
            store.save_manual_memory(
                MemoryCurationIn(
                    title=f"Durable memory {m}",
                    body=f"Verified architectural principle #{m} for sparse channel indexing.",
                    kind="fact",
                    project="proj-w3j",
                    evidence_ids=[first_raw_id],
                ),
                sync_md=False,
            )

        # Verify EXPLAIN QUERY PLAN for raw_events volume probe hits a covering index (zero table scan!)
        with store._tx(False) as conn:
            plan = " | ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM (SELECT 1 FROM raw_events WHERE source = ? LIMIT ?)",
                    ("ai_chat", HubStore._SEMANTIC_RAW_VOLUME_PROBE_CAP),
                ).fetchall()
            )
            assert "USING COVERING INDEX" in plan, f"Volume probe missed covering index: {plan}"
            assert "SCAN raw_events" not in plan, f"Volume probe scanned raw_events: {plan}"

        # Batch 1: tight combined batch `limit=24` -> drains 4 memories, splits remaining 20 as 9 ep + 11 raw!
        with patch.object(semantic, "semantic_available", return_value=True):
            b1 = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=24,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=16,
                cleanup_stale_models=False,
            )
        assert b1["status"] == "ok"
        assert b1["indexed"] == {"memory": 4, "episode": 9, "raw": 11}
        assert b1["has_more"] is True

        with store._tx(False) as conn:
            ep_counts_b1 = dict(
                conn.execute(
                    """SELECT e.primary_source, COUNT(*)
                       FROM semantic_vectors sv
                       JOIN episodes e ON e.id = sv.item_id
                       WHERE sv.item_kind='episode'
                       GROUP BY e.primary_source"""
                ).fetchall()
            )
            raw_rows_b1 = conn.execute(
                """SELECT r.id, r.source
                   FROM semantic_vectors sv
                   JOIN raw_events r ON r.id = sv.item_id
                   WHERE sv.item_kind='raw'"""
            ).fetchall()
        raw_ids_b1 = {str(r["id"]) for r in raw_rows_b1}
        raw_counts_b1: dict[str, int] = {}
        for r in raw_rows_b1:
            s = str(r["source"])
            raw_counts_b1[s] = raw_counts_b1.get(s, 0) + 1

        # EVERY sparse channel reached in Batch 1 for BOTH episodes AND raw (even at small limit=9/11!)
        for src, _, _ in sparse_specs:
            assert ep_counts_b1.get(src, 0) >= 1, (
                f"Sparse channel {src} missed Batch 1 episodes: {ep_counts_b1}"
            )
            assert raw_counts_b1.get(src, 0) >= 1, (
                f"Sparse channel {src} missed Batch 1 raw: {raw_counts_b1}"
            )
        # Dense channels ALSO made forward progress in Batch 1 (not starved to 0!)
        assert sum(ep_counts_b1.get(s, 0) for s, _ in dense_specs) >= 4, ep_counts_b1
        assert sum(raw_counts_b1.get(s, 0) for s, _ in dense_specs) >= 4, raw_counts_b1
        # <24-char calendar stubs and low-priority window remain strictly excluded while rich items exist
        assert not (raw_ids_b1 & cal_stub_ids), f"Short stubs entered rich Batch 1: {raw_counts_b1}"
        assert not (raw_ids_b1 & win_ids), f"Low-priority window entered rich Batch 1: {raw_counts_b1}"

        # Batch 2 (`limit=40`, episodes only): sparse channels rapidly hit 100% coverage!
        with patch.object(semantic, "semantic_available", return_value=True):
            b2 = store.index_semantic_incremental(
                kinds=("episode",),
                limit=40,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=16,
                cleanup_stale_models=False,
            )
        assert b2["indexed"]["episode"] == 40
        with store._tx(False) as conn:
            ep_counts_b2 = dict(
                conn.execute(
                    """SELECT e.primary_source, COUNT(*)
                       FROM semantic_vectors sv
                       JOIN episodes e ON e.id = sv.item_id
                       WHERE sv.item_kind='episode'
                       GROUP BY e.primary_source"""
                ).fetchall()
            )
        # Tiny channels (`notes.manual` 4/4, `dev.github` 5/5, `voice` 8/8) reach 100% by Batch 2!
        assert ep_counts_b2.get("notes.manual", 0) == 4, ep_counts_b2
        assert ep_counts_b2.get("dev.github", 0) == 5, ep_counts_b2
        assert ep_counts_b2.get("voice", 0) == 8, ep_counts_b2
        assert ep_counts_b2.get("calendar.local", 0) >= 8, ep_counts_b2


@pytest.mark.skipif(not semantic.semantic_available(), reason="fastembed semantic extra not installed")
def test_w3j_fix4_real_onnx_sparse_channel_batch1_semantic_recall(tmp_path: Path) -> None:
    """Real local ONNX verification: sparse `calendar.local` & `voice` channels get indexed
    in Batch 1 alongside dense channels and recall cleanly via semantic search."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_w3j_onnx")) as store:
        with store.batch_write():
            for i in range(12):
                store.ingest_event(
                    _make_ev(
                        f"onnx_dense_{i:02d}",
                        source="ai_chat",
                        kind="chat_turn",
                        title=f"Docker container note {i:02d}",
                        text=f"Configure Docker compose bridge networking and port forwarding rule #{i:02d}.",
                        t_start=base + 100_000 + i * 1000,
                        episode_id=f"ep_onnx_d_{i:02d}",
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            r_cal = store.ingest_event(
                _make_ev(
                    "onnx_cal_target",
                    source="calendar.local",
                    kind="calendar_event",
                    title="Annual health checkup",
                    text="Morning dental cleaning and physical examination appointment at downtown clinic.",
                    t_start=base + 1_000,
                    episode_id="ep_onnx_cal",
                ),
                write_l0=False,
                sync_md=False,
            )
            r_voice = store.ingest_event(
                _make_ev(
                    "onnx_voice_target",
                    source="voice",
                    kind="transcript_segment",
                    title="Evening reflection",
                    text=(
                        "Note to self: I want to unwind tonight with watercolor landscape "
                        "painting and vinyl jazz records after sunset."
                    ),
                    t_start=base + 2_000,
                    episode_id="ep_onnx_voice",
                    context={"capture_mode": "always_on"},
                ),
                write_l0=False,
                sync_md=False,
            )
        _approve_voice(store, str(r_voice["event"]["id"]))

        # Batch 1 (`limit=16`, combined episode+raw -> 7 ep + 9 raw) hits >=50% corpus coverage
        # AND covers BOTH sparse channels (`calendar.local` and `voice`) right away!
        res = store.index_semantic_incremental(
            kinds=("episode", "raw"),
            limit=16,
            time_budget_s=20.0,
            batch_size=8,
        )
        assert res["status"] == "ok"
        assert res["indexed"] == {"episode": 7, "raw": 9}
        with store._tx(False) as conn:
            raw_vecs = {
                str(r[0])
                for r in conn.execute(
                    "SELECT item_id FROM semantic_vectors WHERE item_kind='raw'"
                ).fetchall()
            }
        assert str(r_cal["event"]["id"]) in raw_vecs
        assert str(r_voice["event"]["id"]) in raw_vecs

        # Real ONNX zero-lexical-overlap query retrieves the sparse voice record at #0!
        found = store.search_context(
            "relaxing creative art hobbies after sunset",
            use_semantic=True,
            agent=True,
            limit=5,
        )
        assert found["raw_matches"]
        assert found["raw_matches"][0]["id"] == str(r_voice["event"]["id"])
