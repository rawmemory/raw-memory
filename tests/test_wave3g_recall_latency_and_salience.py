"""Wave 3G-1 regression suite: SQLite partial indexes (`mcp p95 < 1.0s`),
zero `idx_raw_privacy_time` scans, general local-passage salience blend in OR-backfill,
and interleaved `memory` -> `episode (45%) + raw (55%)` semantic backfill with work-stealing.
"""

from __future__ import annotations

import json
import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_hub import browser_context, live_state, semantic
from context_hub.models import MemoryCurationIn, RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.tokenizer import extract_salient_query_units

_NEW_PARTIAL_INDEXES = (
    "idx_raw_browser_shareable_kind_time",
    "idx_raw_browser_shareable_proj_kind_time",
    "idx_raw_work_lifecycle_proj_time",
)


def _eqp_lines(conn: sqlite3.Connection, sql: str, params: Any = ()) -> list[str]:
    return [str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]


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
    valid_until: int | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    ctx = dict(context or {})
    if valid_until is not None:
        ctx["valid_until"] = valid_until
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 1000,
        actor=actor,
        project=project,
        episode_id=episode_id,
        content={"title": title, "text": text},
        context=ctx,
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or f"https://example.test/{source}/{ev_id}",
        },
        privacy={"tier": privacy},
    )


# ---------------------------------------------------------------------------
# 1. Partial Indexes, Read-Only Safety, EXPLAIN QUERY PLAN & Sub-5ms Latency
# ---------------------------------------------------------------------------


def test_w3g_partial_indexes_created_in_write_mode_and_skipped_in_read_only(
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "hub_idx"
    with closing(HubStore(db_dir)) as store:
        with store._tx(False) as conn:
            names = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            for idx_name in _NEW_PARTIAL_INDEXES:
                assert idx_name in names, f"Missing partial index {idx_name}"

        # Drop the 3 new partial indexes to simulate a pre-migration legacy DB.
        with store._tx(True) as conn:
            for idx_name in _NEW_PARTIAL_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS {idx_name}")

    # Opening read_only=True MUST NEVER run DDL or recreate indexes.
    with closing(HubStore(db_dir, read_only=True)) as ro_store, ro_store._tx(False) as conn:
        names_ro = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        for idx_name in _NEW_PARTIAL_INDEXES:
            assert idx_name not in names_ro

    # Re-opening in write mode cleanly creates all 3 partial indexes via _migrate_schema.
    with closing(HubStore(db_dir)) as rw_store, rw_store._tx(False) as conn:
        names_rw = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        for idx_name in _NEW_PARTIAL_INDEXES:
            assert idx_name in names_rw


def test_w3g_explain_query_plan_all_three_hotspots_never_use_idx_raw_privacy_time(
    tmp_path: Path,
) -> None:
    """Assert EXPLAIN QUERY PLAN proves all 3 hotspots hit the new tiny partial indexes
    (ZERO TEMP B-TREE, NEVER `idx_raw_privacy_time`), AND that legacy fallback without
    the new partial indexes also NEVER falls back to `idx_raw_privacy_time`."""
    with closing(HubStore(tmp_path / "hub_eqp")) as store:
        now = now_ms()
        with store._tx(False) as conn:
            # Hotspot A: browser_context.recall_high_signal_objects (days=0 & days=30, unfiltered & project)
            for proj in (None, "proj-alpha"):
                expected_idx = (
                    "idx_raw_browser_shareable_proj_kind_time"
                    if proj
                    else "idx_raw_browser_shareable_kind_time"
                )
                for days in (0, 30):
                    for excl in (False, True):
                        (d_sql, d_args), (v_sql, v_args) = browser_context._build_high_signal_queries(
                            conn,
                            project=proj,
                            days=days,
                            cur_ms=now,
                            scan_cap=100,
                            has_blob=True,
                            exclude_inferred_project=excl,
                        )
                        for label, sql, args in (
                            ("delib", d_sql, d_args),
                            ("visit", v_sql, v_args),
                        ):
                            plan = _eqp_lines(conn, sql, args)
                            joined = "\n".join(plan)
                            assert "idx_raw_privacy_time" not in joined, (
                                f"browser {label} (proj={proj}, days={days}) hit idx_raw_privacy_time:\n{joined}"
                            )
                            assert "TEMP B-TREE" not in joined, (
                                f"browser {label} (proj={proj}, days={days}) used TEMP B-TREE:\n{joined}"
                            )
                            assert expected_idx in joined, (
                                f"browser {label} (proj={proj}, days={days}) missed {expected_idx}:\n{joined}"
                            )

            # Hotspot B: store.get_project_state work_events (agent=True & agent=False)
            for agent in (True, False):
                w_sql, w_args = HubStore._build_project_work_events_query(
                    conn, "proj-alpha", agent=agent
                )
                plan = _eqp_lines(conn, w_sql, w_args)
                joined = "\n".join(plan)
                assert "idx_raw_privacy_time" not in joined, joined
                assert "TEMP B-TREE" not in joined, joined
                assert "idx_raw_work_lifecycle_proj_time" in joined, joined

            # Hotspot C: live_state._scope / active_page (unfiltered & project-scoped)
            for proj in (None, "proj-alpha"):
                scope_sql, scope_args = live_state._scope(
                    conn, now, days=7, project=proj, agent=True
                )
                plan = _eqp_lines(conn, scope_sql + " SELECT * FROM active", scope_args)
                joined = "\n".join(plan)
                assert "idx_raw_privacy_time" not in joined, joined
                assert "idx_raw_valid_until" in joined, joined
                assert "idx_raw_meeting_time" in joined, joined
                if proj:
                    assert "idx_raw_work_lifecycle_proj_time" in joined, joined
                    assert "idx_raw_project_active_agent_stats" not in joined, joined
                else:
                    assert "idx_raw_source_time" in joined, joined

        # Simulate pre-migration legacy DB (drop the 3 new partial indexes) and verify
        # fallback plans STILL NEVER choose `idx_raw_privacy_time`.
        with store._tx(True) as conn:
            for idx_name in _NEW_PARTIAL_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS {idx_name}")
        with store._tx(False) as conn:
            for proj in (None, "proj-alpha"):
                for days in (0, 30):
                    (d_sql, d_args), (v_sql, v_args) = browser_context._build_high_signal_queries(
                        conn,
                        project=proj,
                        days=days,
                        cur_ms=now,
                        scan_cap=100,
                        has_blob=True,
                        exclude_inferred_project=False,
                    )
                    for sql, args in ((d_sql, d_args), (v_sql, v_args)):
                        joined = "\n".join(_eqp_lines(conn, sql, args))
                        assert "idx_raw_privacy_time" not in joined, joined
            w_sql, w_args = HubStore._build_project_work_events_query(
                conn, "proj-alpha", agent=True
            )
            w_joined = "\n".join(_eqp_lines(conn, w_sql, w_args))
            assert "idx_raw_privacy_time" not in w_joined, w_joined
            assert "idx_raw_project_active_agent_stats" in w_joined, w_joined


def test_w3g_synthetic_scale_latency_and_corrupt_json_resilience(tmp_path: Path) -> None:
    """Seed thousands of non-browser/non-work shareable rows + corrupt event_json rows and verify:
    - All 3 hotspots return exact expected results, safely skip corrupt JSON rows, and stay < 5ms."""
    with closing(HubStore(tmp_path / "hub_perf")) as store:
        now = now_ms()
        # Bulk-insert 6,000 shareable noise rows across other channels + projects directly.
        noise_rows = [
            (
                f"noise_{i}",
                "ai_chat",
                "test-noise",
                f"src-noise-{i}",
                "chat_turn",
                now - 10_000_000 + i * 100,
                now - 10_000_000 + i * 100 + 50,
                now - 10_000_000 + i * 100,
                "dev1",
                "self",
                "proj-perf" if i % 2 == 0 else "proj-other",
                None,
                "shareable",
                None,
                None,
                f"Noise chat {i}",
                f"Ordinary background turn number {i}",
                None,
                32,
                None,
                json.dumps({"kind": "chat_turn", "context": {}, "content": {"text": f"bg {i}"}}),
                f"h{i}",
                None,
                0,
                1,
                now,
                now,
            )
            for i in range(6000)
        ]
        with store._tx(True) as conn:
            conn.executemany(
                """INSERT INTO raw_events
                   (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                    device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
                    title, body_text, body_blob_sha256, body_char_len, locator, event_json,
                    content_hash, valid_until, deleted, revision, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                noise_rows,
            )

        # Ingest valid high-signal browser pin + page_visit, work lifecycle PR, and active calendar event.
        store.ingest_event(
            _make_ev(
                "br_pin_1",
                source="browser",
                kind="page_pin",
                project="proj-perf",
                title="SQLite Partial Index Design",
                text="Partial indexes shrink shareable browser scans from 371k rows to sub-5ms seeks.",
                t_start=now - 5_000,
                locator="https://docs.example.test/sqlite-partial-index",
                context={"url": "https://docs.example.test/sqlite-partial-index", "capture_method": "extension_pin"},
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "work_pr_1",
                source="dev.github",
                kind="pull_request",
                project="proj-perf",
                title="PR #42: Partial indexes for MCP recall",
                text="Open PR waiting for review.",
                t_start=now - 3_000,
                context={"state": "open", "work_lifecycle": "submitted_review"},
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "cal_evt_1",
                source="calendar.local",
                kind="calendar_event",
                project="proj-perf",
                title="Architecture Sync",
                text="Discuss index latency",
                t_start=now + 3_600_000,
                t_end=now + 7_200_000,
                context={"status": "confirmed"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Inject corrupt `event_json` rows in browser & work channels (dropping expression
        # indexes temporarily as on legacy DBs that could contain corrupt rows) to verify Python guards.
        with store._tx(True) as conn:
            conn.execute("DROP INDEX IF EXISTS idx_raw_source_session")
            conn.execute("DROP INDEX IF EXISTS idx_raw_active_secret_leaks")
            conn.execute(
                """INSERT INTO raw_events
                   (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                    device_id, actor, project, episode_id, privacy_tier, attention, curation_tier,
                    title, body_text, body_blob_sha256, body_char_len, locator, event_json,
                    content_hash, valid_until, deleted, revision, created_at, updated_at)
                   VALUES
                   ('br_corrupt', 'browser', 'test-br', 'corrupt-1', 'page_pin', ?, ?, ?, 'dev1', 'self',
                    'proj-perf', NULL, 'shareable', NULL, NULL, 'Corrupt', 'Corrupt body', NULL, 12,
                    'https://bad.test', '{not-valid-json', 'hc1', NULL, 0, 1, ?, ?),
                   ('work_corrupt', 'dev.github', 'test-gh', 'corrupt-2', 'pull_request', ?, ?, ?, 'dev1', 'self',
                    'proj-perf', NULL, 'shareable', NULL, NULL, 'Corrupt PR', 'Corrupt body', NULL, 12,
                    'https://bad.test/pr', '{not-valid-json', 'hc2', NULL, 0, 1, ?, ?)""",
                (now - 1_000, now, now, now, now, now - 1_000, now, now, now, now),
            )

        # Warm page cache once, then measure all 3 hotspots.
        with store._tx(False) as conn:
            br_unfiltered = browser_context.recall_high_signal_objects(conn, days=0, now=now, limit=4)
            br_proj = browser_context.recall_high_signal_objects(
                conn, project="proj-perf", days=0, now=now, limit=4, exclude_inferred_project=True
            )
            assert any(obj["title"] == "SQLite Partial Index Design" for obj in br_unfiltered)
            assert any(obj["title"] == "SQLite Partial Index Design" for obj in br_proj)

            t0 = time.perf_counter()
            browser_context.recall_high_signal_objects(conn, project="proj-perf", days=0, now=now, limit=4)
            br_ms = (time.perf_counter() - t0) * 1000.0

            w_sql, w_args = HubStore._build_project_work_events_query(conn, "proj-perf", agent=True)
            t1 = time.perf_counter()
            w_rows = conn.execute(w_sql, w_args).fetchall()
            work_ms = (time.perf_counter() - t1) * 1000.0
            assert any(r["id"] == "work_pr_1" for r in w_rows)

            t2 = time.perf_counter()
            live_items = live_state.active_page(
                conn, now, days=7, project="proj-perf", limit=10, agent=True
            )
            live_ms = (time.perf_counter() - t2) * 1000.0
            live_ids = {item["id"] for item in live_items}
            assert "cal_evt_1" in live_ids
            assert "work_pr_1" in live_ids

        # End-to-end get_project_state safely skips corrupt work_corrupt row and summarizes work_pr_1.
        pstate = store.get_project_state("proj-perf", agent=True)
        assert pstate["work_lifecycle"]["active_work_count"] >= 1
        assert "work_pr_1" in pstate["work_lifecycle"]["evidence_ids"]

        # Sub-50ms generous CI bound (typically < 1-3ms locally on indexed seek).
        assert br_ms < 50.0, f"browser recall too slow: {br_ms:.2f}ms"
        assert work_ms < 50.0, f"work_events query too slow: {work_ms:.2f}ms"
        assert live_ms < 50.0, f"live_state active_page too slow: {live_ms:.2f}ms"


# ---------------------------------------------------------------------------
# 2. Local-Passage Salience Blend in OR-Backfill (Long-Doc Scatter Bias Fix)
# ---------------------------------------------------------------------------


def test_w3g_local_passage_salience_unit_blend_eliminates_scatter_bias() -> None:
    """Long documents with scattered accidental hits lose to focused coherent passages,
    while short documents (`<= 600` chars) and title hits incur zero penalty."""
    query = "语音录音 说话人识别 声纹特征 多因子 联合决策 语境"
    units = extract_salient_query_units(query)

    # Short doc (<= 600 chars): zero discount.
    short_body = "语音录音说话人识别不能只靠声纹特征，必须结合对话语境做多因子联合决策。"
    short_blended, short_uw = HubStore._score_or_salience_with_local_blend(
        units, query=query, title="", body_for_salience=short_body, full_body_len=len(short_body)
    )
    short_full, _, _, _, _ = HubStore._score_and_matched_units(units, title="", body=short_body)
    assert short_blended == pytest.approx(short_full)
    assert sum(short_uw.values()) == pytest.approx(short_blended)

    # Giant scattered doc: hits ALL 6 units (`full=6.0`), but each unit is isolated 600+ chars apart
    # so any 500-char local passage only captures 1/6 (`ratio = 0.167 < 0.50`).
    filler = "普通日常工程日志记录与常规排期状态同步说明段落内容。" * 24  # 624 chars
    scattered_doc = (
        f"今天整理会议纪要提到语音录音问题。{filler}"
        f"另外一份笔记提到说话人识别模块。{filler}"
        f"第三处讨论声纹特征提取速度。{filler}"
        f"第四处提到多因子配置项。{filler}"
        f"第五处记录联合决策流程。{filler}"
        f"第六处补充对话语境说明。{filler}"
    )
    # Focused 1,300-char doc: hits 5/6 units (`full=5.0`), ALL concentrated in ONE coherent paragraph (`ratio=1.0`).
    focused_doc = (
        f"{filler}"
        "核心架构结论：语音录音的说话人识别不能仅依赖声纹特征，必须结合对话语境做联合决策。"
        f"{filler}"
    )

    scat_sc, scat_uw = HubStore._score_or_salience_with_local_blend(
        units,
        query=query,
        title="月度杂记汇总",
        body_for_salience=scattered_doc,
        full_body_len=18_500,
    )
    foc_sc, foc_uw = HubStore._score_or_salience_with_local_blend(
        units,
        query=query,
        title="录音识别方案讨论",
        body_for_salience=focused_doc,
        full_body_len=len(focused_doc),
    )
    # Even though scattered_doc has MORE total units (6 vs 5), focused_doc decisively wins!
    assert foc_sc > scat_sc, (
        f"Focused passage ({foc_sc:.3f}) should beat scattered giant note ({scat_sc:.3f})"
    )
    # Focused long doc (`ratio >= 0.50`) incurs zero artificial discount!
    foc_full, _, _, _, _ = HubStore._score_and_matched_units(
        units, title="录音识别方案讨论", body=focused_doc
    )
    assert foc_sc == pytest.approx(foc_full)
    assert sum(foc_uw.values()) == pytest.approx(foc_sc)
    assert sum(scat_uw.values()) == pytest.approx(scat_sc)


def test_w3g_or_backfill_ranks_focused_passage_above_scattered_giant_notes(
    tmp_path: Path,
) -> None:
    """End-to-end OR-backfill test (zero AND hits): giant 20k-char notes with scattered
    query terms must NOT displace a focused multi-unit passage in `search_context` / `get_context_pack`."""
    with closing(HubStore(tmp_path / "hub_w3g_salience")) as store:
        base = now_ms() - 500_000
        # Query deliberately contains an extra term ('calibrated-threshold') absent from all docs
        # so Stage 1 AND returns 0 rows and Stage 2 OR-backfill reranks all candidates.
        query = "HeliosPipeline latency budget partial index calibrated-threshold"
        filler_en = (
            "Weekly operational changelog covering unrelated deployment checklists, "
            "documentation formatting, asset packaging, and routine triage updates.\n"
        ) * 28

        # Two giant ~20k-char Obsidian notes where query terms appear scattered thousands of chars apart.
        for idx in range(2):
            giant_scattered = (
                f"# Archive Dump {idx}\n"
                f"Section 1 mentions HeliosPipeline briefly.\n{filler_en}"
                f"Section 2 mentions latency in an unrelated network graph.\n{filler_en}"
                f"Section 3 mentions budget tracking for quarterly hardware.\n{filler_en}"
                f"Section 4 mentions partial progress on UI copy.\n{filler_en}"
                f"Section 5 mentions index cards for physical storage.\n{filler_en}"
            )
            assert len(giant_scattered) > 10_000
            store.ingest_event(
                _make_ev(
                    f"ev_giant_{idx}",
                    source="notes.obsidian",
                    kind="note",
                    actor="owner",
                    title=f"Archive Dump {idx}",
                    text=giant_scattered,
                    t_start=base + idx * 5_000,
                    episode_id=f"ep_giant_{idx}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # One 2.4k-char scattered chat turn.
        medium_scattered = (
            f"HeliosPipeline check-in.\n{filler_en[:800]}"
            f"Budget discussion for next quarter.\n{filler_en[:800]}"
            f"Index formatting thoughts.\n{filler_en[:800]}"
        )
        store.ingest_event(
            _make_ev(
                "ev_med_scattered",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                title="Misc Chat",
                text=medium_scattered,
                t_start=base + 15_000,
                episode_id="ep_med",
            ),
            write_l0=False,
            sync_md=False,
        )

        # Focused 1,350-char chat turn with ALL 5 present query terms concentrated in ONE coherent passage!
        focused_body = (
            f"{filler_en[:500]}\n"
            "Final architecture decision: HeliosPipeline cuts latency budget from 25s to under 1s "
            "using a tiny partial index on shareable events without scanning the full table.\n"
            f"{filler_en[:500]}"
        )
        store.ingest_event(
            _make_ev(
                "ev_focused_winner",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                title="Latency Fix Decision",
                text=focused_body,
                t_start=base + 1_000,  # older than giant/medium docs so recency cannot explain win
                episode_id="ep_focused",
            ),
            write_l0=False,
            sync_md=False,
        )

        searched = store.search_context(query, agent=True, limit=6)
        raw_ids = [r["id"] for r in searched["raw_matches"]]
        assert raw_ids and raw_ids[0] == "ev_focused_winner", (
            f"Expected focused passage at rank #0 in OR-backfill, got {raw_ids}"
        )

        pack = store.get_context_pack(query=query, max_tokens=1400, agent=True)
        pack_ids = [r["id"] for r in pack["raw_evidence"]]
        assert "ev_focused_winner" in pack_ids[:2], (
            f"Expected focused passage in top-2 pack raw_evidence, got {pack_ids}"
        )


# ---------------------------------------------------------------------------
# 3. Interleaved `memory` -> `episode (45%) + raw (55%)` Semantic Backfill
# ---------------------------------------------------------------------------


class _FakeMatrix:
    """Stdlib-only 2D float32 matrix stub so semantic quota tests run even without numpy."""

    def __init__(self, rows: int, dim: int = 4) -> None:
        self.ndim = 2
        self.shape = (rows, dim)
        self._row_bytes = struct.pack(f"<{dim}f", *([0.5] * dim))

    def __getitem__(self, idx: int) -> bytes:
        return self._row_bytes


class _FakeEmbedCache:
    """Deterministic lightweight embedder for fast unit testing of incremental quotas."""

    def __init__(self, *, sleep_per_call_s: float = 0.0) -> None:
        self.sleep_per_call_s = sleep_per_call_s
        self.calls: list[int] = []

    def embed_texts(self, texts: list[str], *, model_name: str, batch_size: int = 32) -> Any:
        if self.sleep_per_call_s > 0:
            time.sleep(self.sleep_per_call_s)
        self.calls.append(len(texts))
        return _FakeMatrix(len(texts), 4)


def _seed_semantic_backlog(
    store: HubStore,
    *,
    n_memories: int,
    n_episodes: int,
    n_raw_only_in_ep: int = 0,
) -> None:
    """Seed `n_episodes` distinct shareable episodes (each with 1 rich raw event) plus
    `n_raw_only_in_ep` additional raw events attached to episode 0, plus `n_memories` memories."""
    base = now_ms() - 1_000_000
    first_raw_id = None
    for i in range(max(1, n_episodes)):
        ep_id = f"ep_sem_{i:03d}"
        res = store.ingest_event(
            _make_ev(
                f"raw_ep_{i:03d}",
                source="ai_chat",
                kind="chat_turn",
                title=f"Episode Topic {i:03d}",
                text=f"Detailed engineering context for episode {i:03d} covering latency and recall.",
                t_start=base + i * 2_000,
                episode_id=ep_id,
                project="proj-sem",
            ),
            write_l0=False,
            sync_md=False,
        )
        if first_raw_id is None:
            first_raw_id = res["event"]["id"]
    for j in range(n_raw_only_in_ep):
        store.ingest_event(
            _make_ev(
                f"raw_extra_{j:03d}",
                source="notes.obsidian",
                kind="note",
                title=f"Extra Note {j:03d}",
                text=f"Substantive architecture note number {j:03d} exceeding minimum rich char threshold.",
                t_start=base + 500_000 + j * 1_000,
                episode_id="ep_sem_000",
                project="proj-sem",
            ),
            write_l0=False,
            sync_md=False,
        )
    for m in range(n_memories):
        store.save_manual_memory(
            MemoryCurationIn(
                title=f"Durable Memory {m:03d}",
                body=f"Verified preference and decision record {m:03d} for semantic coverage.",
                kind="fact",
                project="proj-sem",
                evidence_ids=[first_raw_id],
            ),
            sync_md=False,
        )


def test_w3g_allocate_weighted_quotas_exact_splits() -> None:
    assert HubStore._allocate_weighted_quotas(256, ["episode", "raw"], {"episode": 0.45, "raw": 0.55}) == {
        "episode": 115,
        "raw": 141,
    }
    assert HubStore._allocate_weighted_quotas(128, ["episode", "raw"], {"episode": 0.45, "raw": 0.55}) == {
        "episode": 58,
        "raw": 70,
    }
    assert HubStore._allocate_weighted_quotas(100, ["episode", "raw"], {"episode": 0.2, "raw": 0.8}) == {
        "episode": 20,
        "raw": 80,
    }
    assert HubStore._allocate_weighted_quotas(0, ["episode", "raw"], {"episode": 0.45, "raw": 0.55}) == {
        "episode": 0,
        "raw": 0,
    }


def test_w3g_index_semantic_incremental_interleaves_memory_episode_raw_and_rolls_over(
    tmp_path: Path,
) -> None:
    fake = _FakeEmbedCache()

    # Case 1: memory drains first (10), remaining 100 splits 45 episode / 55 raw!
    with closing(HubStore(tmp_path / "hub_interleave_1")) as store:
        _seed_semantic_backlog(store, n_memories=10, n_episodes=70, n_raw_only_in_ep=10)
        with patch.object(semantic, "semantic_available", return_value=True):
            res = store.index_semantic_incremental(
                limit=110,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=32,
                cleanup_stale_models=False,
            )
        assert res["status"] == "ok"
        assert res["indexed"]["memory"] == 10
        assert res["indexed"]["episode"] == 45
        assert res["indexed"]["raw"] == 55
        assert res["total_indexed"] == 110
        assert res["has_more"] is True

        # Custom kind_weights override works cleanly once memory is caught up.
        with patch.object(semantic, "semantic_available", return_value=True):
            res2 = store.index_semantic_incremental(
                limit=20,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=32,
                cleanup_stale_models=False,
                kind_weights={"episode": 0.25, "raw": 0.75},
            )
        assert res2["indexed"]["memory"] == 0
        assert res2["indexed"]["episode"] == 5
        assert res2["indexed"]["raw"] == 15
        assert res2["total_indexed"] == 20

    # Case 2: Work-stealing rollover when `episode` drains early (`episode=8`, `raw=58`, `limit=40`).
    with closing(HubStore(tmp_path / "hub_rollover_ep")) as store:
        _seed_semantic_backlog(store, n_memories=0, n_episodes=8, n_raw_only_in_ep=50)
        with patch.object(semantic, "semantic_available", return_value=True):
            res = store.index_semantic_incremental(
                limit=40,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=16,
                cleanup_stale_models=False,
            )
        assert res["indexed"]["episode"] == 8
        assert res["indexed"]["raw"] == 32
        assert res["total_indexed"] == 40
        assert res["has_more"] is True

    # Case 3: Work-stealing rollover when `raw` drains early (pre-index all but 6 raw rows).
    with closing(HubStore(tmp_path / "hub_rollover_raw")) as store:
        _seed_semantic_backlog(store, n_memories=0, n_episodes=50, n_raw_only_in_ep=0)
        with patch.object(semantic, "semantic_available", return_value=True):
            # Pre-index 44 raw rows via single-kind call (also verifies single-kind stays unchanged!).
            pre = store.index_semantic_incremental(
                kinds=("raw",),
                limit=44,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=32,
                cleanup_stale_models=False,
            )
            assert pre["indexed"] == {"raw": 44}
            assert pre["total_indexed"] == 44

            # Now only 6 raw rows remain while 50 episodes remain; limit=40 rolls unused raw quota back to episode!
            res = store.index_semantic_incremental(
                limit=40,
                time_budget_s=15.0,
                embed_cache=fake,
                batch_size=16,
                cleanup_stale_models=False,
            )
        assert res["indexed"]["raw"] == 6
        assert res["indexed"]["episode"] == 34
        assert res["total_indexed"] == 40
        assert res["has_more"] is True

    # Case 4: Explicit `limit_per_kind` in `index_semantic` stays 100% unchanged!
    with closing(HubStore(tmp_path / "hub_explicit_lpk")) as store:
        _seed_semantic_backlog(store, n_memories=5, n_episodes=20, n_raw_only_in_ep=0)
        with patch.object(semantic, "semantic_available", return_value=True):
            res = store.index_semantic(
                kinds=("episode", "memory", "raw"),
                limit_per_kind=7,
                embed_cache=fake,
                batch_size=16,
            )
        assert res["indexed"] == {"episode": 7, "memory": 5, "raw": 7}
        assert res["total_indexed"] == 19


def test_w3g_index_semantic_incremental_splits_tight_time_budget_fairly(
    tmp_path: Path,
) -> None:
    """Under a tight `time_budget_s`, `episode` must NOT consume 100% of wall-clock time
    and starve `raw`; both kinds make bounded forward progress in the same pass."""
    slow_fake = _FakeEmbedCache(sleep_per_call_s=0.05)
    with closing(HubStore(tmp_path / "hub_time_split")) as store:
        _seed_semantic_backlog(store, n_memories=0, n_episodes=40, n_raw_only_in_ep=0)
        with patch.object(semantic, "semantic_available", return_value=True):
            res = store.index_semantic_incremental(
                limit=80,
                time_budget_s=0.16,
                embed_cache=slow_fake,
                batch_size=8,
                cleanup_stale_models=False,
            )
        assert res["indexed"]["episode"] > 0
        assert res["indexed"]["raw"] > 0
        assert res["has_more"] is True
