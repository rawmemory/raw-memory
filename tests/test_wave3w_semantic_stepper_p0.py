"""Wave 3W-1 regression suite (`#657` P0-1):
1. `evidence_visibility.py:418`: `CROSS JOIN raw_events premise` eliminates correlated
   full-voice scans via `idx_raw_warehouse_stats` in `episode_scope_sql` & ep purge.
2. `store.py`: `_semantic_episode_scope_sql` / `_semantic_memory_scope_sql` covering
   `LEFT JOIN` on `idx_raw_citation_state` + unary `+e.privacy_tier`/`+e.status` +
   `ORDER BY e.t_end DESC, e.id ASC` drives `_fetch_ep_bucket` and `_fetch_epc_bucket`
   via `idx_episodes_time` with zero `TEMP B-TREE` and zero `raw_events` heap probes;
   `_fetch_episode_turns` uses `idx_raw_episode_time` with cross-linked fallback.
3. `store.py` & `collectors/cli.py`: Chunk-0 starvation guard (positive `time_budget_s`
   never stalls at 0 vectors when setup/collect crosses deadline, while `time_budget_s=0.0`
   still short-circuits cleanly), periodic purge cadence (`purge_ineligible`), default
   `4.5s` stepper budget, and alternating `episode` <-> `raw` round-robin fair-share.
"""

from __future__ import annotations

import json
import sqlite3
import struct
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_collectors import cli as collectors_cli
from context_hub import semantic
from context_hub import store as store_mod
from context_hub.evidence_visibility import episode_scope_sql
from context_hub.models import MemoryCurationIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore


def _fake_embed_vectors(texts: list[str], **_kwargs: Any) -> Any:
    """Deterministic lightweight vector batch avoiding ONNX inference or network I/O."""
    dim = 4
    rows = []
    for idx, t in enumerate(texts):
        h = float((abs(hash(t)) % 97) + 1 + idx)
        rows.append(struct.pack(f"<{dim}f", h, 1.0, 0.5, 0.25))

    class _Batch:
        ndim = 2
        shape = (len(rows), dim)

        def __getitem__(self, i: int) -> bytes:
            return rows[i]

    return _Batch()


def _make_ev(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "proj-w3w",
    title: str = "Engineering note",
    text: str = "Substantive engineering discussion about SQLite query plan stability and semantic backfill.",
    t_start: int | None = None,
    t_end: int | None = None,
    valid_until: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    spans: list[dict[str, Any]] | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    content: dict[str, Any] = {"title": title, "text": text}
    if spans is not None:
        content["spans"] = spans
    return RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=ts,
        t_end=t_end if t_end is not None else ts + 1000,
        valid_until=valid_until,
        device_id="mac-w3w",
        actor=actor,
        project=project,
        episode_id=episode_id,
        content=content,
        context=dict(context or {}),
        provenance=Provenance(
            connector=f"test-{source}",
            source_id=f"src-{ev_id}",
            locator=f"test://{source}/{ev_id}",
        ),
        privacy=Privacy(tier=privacy),
    )


def _ingest_always_on_voice(
    store: HubStore,
    ev_id: str,
    *,
    episode_id: str,
    t_start: int,
    text: str,
    title: str | None = None,
    spans: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
) -> str:
    resolved_spans = spans or [{"text": text, "start": 1.0, "end": 8.0, "speaker_slot": 1}]
    ev = store.ingest_event(
        _make_ev(
            ev_id,
            source="voice",
            kind="transcript_segment",
            actor="unknown",
            title=title if title is not None else text[:48],
            text=text,
            t_start=t_start,
            t_end=t_start + 40_000,
            valid_until=valid_until,
            privacy=tier,
            episode_id=episode_id,
            context={
                "session_id": f"sess-{episode_id}",
                "capture_mode": "always_on",
                "duration_seconds": 40.0,
                "speech_ratio": 0.65,
                "time_zone": "UTC",
            },
            spans=resolved_spans,
        ),
        write_l0=False,
        sync_md=False,
    )
    return str(ev["event"]["id"])


def _mark_verified_dialogue(store: HubStore, ev_id: str) -> None:
    with store._tx(True) as conn:
        raw_j = json.loads(
            conn.execute("SELECT event_json FROM raw_events WHERE id=?", (ev_id,)).fetchone()[0]
        )
        raw_j.setdefault("context", {}).update(
            {
                "speaker_assessment": "dialogue",
                "quote_turn": 1,
                "reply_turn": 2,
                "speaker_review_basis": "test",
            }
        )
        conn.execute("UPDATE raw_events SET event_json=? WHERE id=?", (json.dumps(raw_j), ev_id))


def _vector_ids(store: HubStore, item_kind: str | None = None) -> set[tuple[str, str]]:
    with store._tx(False) as conn:
        if item_kind is None:
            rows = conn.execute("SELECT item_kind, item_id FROM semantic_vectors").fetchall()
        else:
            rows = conn.execute(
                "SELECT item_kind, item_id FROM semantic_vectors WHERE item_kind=?",
                (item_kind,),
            ).fetchall()
    return {(str(r["item_kind"]), str(r["item_id"])) for r in rows}


# ===========================================================================
# 1. EQP Proof: CROSS JOIN voice_ep_exists, Covering idx_raw_citation_state,
#    idx_episodes_time Outer Driver (Zero TEMP B-TREE), Fast Episode Turns
# ===========================================================================


def test_w3w_eqp_episode_purge_fetch_and_memory_scope_plans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify live production SQL plans eliminate `idx_raw_warehouse_stats` voice scans,
    `idx_episodes_status` + `TEMP B-TREE` episode scans, and `raw_events` heap probes."""
    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", _fake_embed_vectors)

    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_eqp")) as store:
        # Seed diverse sources (ai_chat, voice, browser, memory) so SQLite has real rows + ANALYZE stats
        for i in range(12):
            ev = store.ingest_event(
                _make_ev(
                    f"ev_ai_{i}",
                    source="ai_chat",
                    title=f"Architecture review {i}",
                    text=f"Detailed design discussion #{i} covering covering indexes and query planning.",
                    t_start=base + i * 3000,
                    episode_id=f"ep_ai_{i // 2}",
                ),
                write_l0=False,
                sync_md=False,
            )
            if i == 0:
                store.save_manual_memory(
                    MemoryCurationIn(
                        title="Query plan rule",
                        body="Keep semantic episode fetches aligned with idx_episodes_time.",
                        kind="workflow",
                        project="proj-w3w",
                        evidence_ids=[str(ev["event"]["id"])],
                    ),
                    sync_md=False,
                )
        for i in range(6):
            vid = _ingest_always_on_voice(
                store,
                f"ev_voice_{i}",
                episode_id=f"ep_voice_{i}",
                t_start=base + 100_000 + i * 5000,
                text="We should fix the semantic backfill query plan. Agreed, let us test it now.",
                spans=[
                    {"text": "We should fix the semantic backfill query plan.", "start": 1.0, "end": 5.0, "speaker_slot": 1},
                    {"text": "Agreed, let us test it now.", "start": 5.5, "end": 9.0, "speaker_slot": 2},
                ],
            )
            _mark_verified_dialogue(store, vid)

        # Seed initial semantic vectors for purge check, then add 1 unindexed episode so fetch runs too
        store.index_semantic_incremental(kinds=("memory", "episode", "raw"), limit=6, time_budget_s=5.0)

        # Capture exact production SQL statements executed during incremental semantic indexing
        captured_sql: list[str] = []
        orig_tx = store._tx

        @contextmanager
        def _tracing_tx(write: bool = False):
            with orig_tx(write) as conn:
                if not write:
                    conn.set_trace_callback(captured_sql.append)
                try:
                    yield conn
                finally:
                    if not write:
                        conn.set_trace_callback(None)

        monkeypatch.setattr(store, "_tx", _tracing_tx)
        res = store.index_semantic_incremental(
            kinds=("memory", "episode", "raw"),
            limit=4,
            time_budget_s=5.0,
            purge_ineligible=True,
        )
        assert res["total_indexed"] > 0

        # Also capture episode_chunk bucket SQL
        store.index_semantic_incremental(
            kinds=("episode_chunk",),
            limit=2,
            time_budget_s=5.0,
            purge_ineligible=False,
        )
        monkeypatch.setattr(store, "_tx", orig_tx)

        # 1. Verify episode_scope_sql uses CROSS JOIN raw_events premise (never bare JOIN)
        ep_sql = episode_scope_sql("e", at_ms=now_ms())
        assert "CROSS JOIN raw_events premise ON premise.id=citation.raw_id AND premise.deleted=0" in ep_sql
        assert "citation JOIN raw_events premise" not in ep_sql

        ep_purge_sqls = [
            s for s in captured_sql if "sv.item_kind IN ('episode','episode_chunk')" in s and "NOT EXISTS" in s
        ]
        ep_fetch_sqls = [
            s for s in captured_sql if "FROM episodes e" in s and "sv.item_id IS NULL" in s and "ORDER BY e.t_end DESC" in s
        ]
        epc_fetch_sqls = [
            s for s in captured_sql if "FROM episodes e" in s and "sv.item_kind='episode_chunk'" in s and "ORDER BY e.t_end DESC" in s
        ]
        mem_purge_sqls = [
            s for s in captured_sql if "sv.item_kind='memory'" in s and "FROM memories m" in s and "NOT EXISTS" in s
        ]
        ep_turn_sqls = [
            s for s in captured_sql if "WHERE r.episode_id=" in s and "ORDER BY r.t_start ASC LIMIT" in s
        ]
        raw_tool_sqls = [
            s for s in captured_sql if "FROM semantic_vectors sv" in s and "CROSS JOIN raw_events r ON r.id=sv.item_id" in s
        ]

        assert ep_purge_sqls, "Expected episode purge SQL to execute"
        assert ep_fetch_sqls, "Expected _fetch_ep_bucket unindexed SQL to execute"
        assert epc_fetch_sqls, "Expected _fetch_epc_bucket SQL to execute"
        assert mem_purge_sqls, "Expected memory purge SQL to execute"
        assert ep_turn_sqls, "Expected fast _fetch_episode_turns SQL to execute"
        assert raw_tool_sqls, "Expected CROSS JOIN raw_tool SQL to execute"

        # Check plans both BEFORE and AFTER ANALYZE
        with store._tx(True) as conn:
            conn.execute("ANALYZE")
        with store._tx(False) as conn:
            # 1a. Episode purge plan: no idx_raw_warehouse_stats, covering idx_raw_citation_state for r_sv
            purge_plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + ep_purge_sqls[0]).fetchall()]
            purge_joined = "\n".join(purge_plan)
            assert "idx_raw_warehouse_stats" not in purge_joined, purge_plan
            assert "SEARCH r_sv USING COVERING INDEX idx_raw_citation_state" in purge_joined, purge_plan

            # 1b. _fetch_ep_bucket unindexed plan: idx_episodes_time outer, zero TEMP B-TREE,
            #     no idx_raw_warehouse_stats, covering idx_raw_citation_state for r_sv
            assert "ORDER BY e.t_end DESC, e.id ASC" in ep_fetch_sqls[0]
            fetch_plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + ep_fetch_sqls[0]).fetchall()]
            fetch_joined = "\n".join(fetch_plan)
            assert fetch_plan[0].startswith("SCAN e USING INDEX idx_episodes_time"), fetch_plan
            assert "idx_episodes_status" not in fetch_joined, fetch_plan
            assert "TEMP B-TREE" not in fetch_joined, fetch_plan
            assert "idx_raw_warehouse_stats" not in fetch_joined, fetch_plan
            assert "SEARCH r_sv USING COVERING INDEX idx_raw_citation_state" in fetch_joined, fetch_plan

            # 1c. _fetch_epc_bucket plan: idx_episodes_time outer, zero TEMP B-TREE
            assert "ORDER BY e.t_end DESC, e.id ASC" in epc_fetch_sqls[0]
            epc_plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + epc_fetch_sqls[0]).fetchall()]
            epc_joined = "\n".join(epc_plan)
            assert epc_plan[0].startswith("SCAN e USING INDEX idx_episodes_time"), epc_plan
            assert "TEMP B-TREE" not in epc_joined, epc_plan
            assert "idx_raw_warehouse_stats" not in epc_joined, epc_plan

            # 1d. Memory purge plan: covering idx_raw_citation_state for r_sv
            mem_plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + mem_purge_sqls[0]).fetchall()]
            mem_joined = "\n".join(mem_plan)
            assert "SEARCH r_sv USING COVERING INDEX idx_raw_citation_state" in mem_joined, mem_plan

            # 1e. Fast episode turns plan: idx_raw_episode_time, zero TEMP B-TREE
            turn_plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + ep_turn_sqls[0]).fetchall()]
            turn_joined = "\n".join(turn_plan)
            assert "SEARCH r USING INDEX idx_raw_episode_time" in turn_plan[0], turn_plan
            assert "TEMP B-TREE" not in turn_joined, turn_plan


# ===========================================================================
# 2. Exact Semantic Eligibility Parity Across Every Episode/Memory State
# ===========================================================================


def test_w3w_covering_left_join_preserves_exact_eligibility_across_all_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covering LEFT JOIN on `idx_raw_citation_state` + `CROSS JOIN` voice_ep_exists must
    preserve exact allow/block semantics for valid, voice-mixed, deleted, local_only,
    redacted, expired, vault, skipped_low_signal, dangling-orphan, and cross-linked episodes."""
    embedded_texts: list[str] = []

    def _spy_embed(texts: list[str], **kwargs: Any) -> Any:
        embedded_texts.extend(texts)
        return _fake_embed_vectors(texts, **kwargs)

    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", _spy_embed)

    now = now_ms()
    t0 = now - 300_000
    with closing(HubStore(tmp_path / "hub_states")) as store:
        # 1. Valid shareable episode + valid memory
        ev_valid = store.ingest_event(
            _make_ev(
                "ev_valid",
                title="Valid episode",
                text="VALID_EPISODE_CANARY substantive architecture notes for indexing.",
                t_start=t0,
                episode_id="ep_valid",
            ),
            write_l0=False,
            sync_md=False,
        )
        mem_valid = store.save_manual_memory(
            MemoryCurationIn(
                title="Valid memory",
                body="VALID_MEMORY_CANARY backed by shareable raw event.",
                kind="fact",
                project="proj-w3w",
                evidence_ids=[str(ev_valid["event"]["id"])],
            ),
            sync_md=False,
        )

        # 2. Summary-free mixed voice episode: 1 verified dialogue + 1 suppressed ambient -> ALLOWED
        _ingest_always_on_voice(
            store,
            "ev_vm_amb",
            episode_id="ep_voice_mixed_ok",
            t_start=t0 + 10_000,
            text="SUPPRESSED_AMBIENT_DO_NOT_EMBED broadcast weather report.",
        )
        vid_dlg = _ingest_always_on_voice(
            store,
            "ev_vm_dlg",
            episode_id="ep_voice_mixed_ok",
            t_start=t0 + 20_000,
            text="ALLOWED_VOICE_DIALOGUE_CANARY Let us align the index order. Sounds good.",
            spans=[
                {"text": "ALLOWED_VOICE_DIALOGUE_CANARY Let us align the index order.", "start": 1.0, "end": 5.0, "speaker_slot": 1},
                {"text": "Sounds good.", "start": 5.5, "end": 8.0, "speaker_slot": 2},
            ],
        )
        _mark_verified_dialogue(store, vid_dlg)
        with store._tx(True) as conn:
            conn.execute("UPDATE episodes SET summary='', overview='' WHERE id='ep_voice_mixed_ok'")

        # 3. Summary-free pure ambient voice episode -> BLOCKED
        _ingest_always_on_voice(
            store,
            "ev_v_pure_amb",
            episode_id="ep_voice_pure_amb",
            t_start=t0 + 30_000,
            text="FORBIDDEN_PURE_AMBIENT_CANARY radio advertisement.",
        )

        # 4a. Soft-deleted raw child still referenced in episode_events -> BLOCKED by covering LEFT JOIN
        store.ingest_event(
            _make_ev("ev_del_ok", text="SHAREABLE_SIBLING_IN_DELETED_EP", t_start=t0 + 40_000, episode_id="ep_deleted_child"),
            write_l0=False,
            sync_md=False,
        )
        ev_del = store.ingest_event(
            _make_ev("ev_del_gone", text="FORBIDDEN_DELETED_CHILD", t_start=t0 + 41_000, episode_id="ep_deleted_child"),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted=1 WHERE id=?", (str(ev_del["event"]["id"]),))

        # 4b. Episode whose sole raw event was deleted via store.delete_raw -> BLOCKED
        ev_del_sole = store.ingest_event(
            _make_ev("ev_del_sole", text="FORBIDDEN_DELETED_SOLE", t_start=t0 + 42_000, episode_id="ep_deleted_sole"),
            write_l0=False,
            sync_md=False,
        )
        store.delete_raw(str(ev_del_sole["event"]["id"]))

        # 5. local_only raw child -> BLOCKED
        store.ingest_event(
            _make_ev("ev_loc_ok", text="SHAREABLE_SIBLING_IN_LOCAL_EP", t_start=t0 + 50_000, episode_id="ep_local_child"),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _make_ev(
                "ev_loc_priv",
                text="FORBIDDEN_LOCAL_CHILD",
                privacy="local_only",
                t_start=t0 + 51_000,
                episode_id="ep_local_child",
            ),
            write_l0=False,
            sync_md=False,
        )

        # 6. redacted raw child -> BLOCKED (episode + memory citing it)
        ev_red = store.ingest_event(
            _make_ev(
                "ev_red_priv",
                text="FORBIDDEN_REDACTED_CHILD",
                privacy="redacted",
                t_start=t0 + 60_000,
                episode_id="ep_redacted_child",
            ),
            write_l0=False,
            sync_md=False,
        )
        mem_red = store.save_manual_memory(
            MemoryCurationIn(
                title="Redacted memory",
                body="FORBIDDEN_REDACTED_MEMORY backed by redacted event.",
                kind="fact",
                project="proj-w3w",
                evidence_ids=[str(ev_red["event"]["id"])],
            ),
            allow_local_only=True,
            sync_md=False,
        )

        # 7. Expired valid_until child -> BLOCKED
        store.ingest_event(
            _make_ev(
                "ev_exp_old",
                text="FORBIDDEN_EXPIRED_CHILD",
                valid_until=now - 5_000,
                t_start=t0 + 70_000,
                episode_id="ep_expired_child",
            ),
            write_l0=False,
            sync_md=False,
        )

        # 8. Vault child -> BLOCKED
        store.ingest_event(
            _make_ev(
                "ev_vault_bad",
                source="vault.fields",
                kind="field",
                text="FORBIDDEN_VAULT_CHILD",
                t_start=t0 + 80_000,
                episode_id="ep_vault_child",
            ),
            write_l0=False,
            sync_md=False,
        )

        # 9. skipped_low_signal episode -> BLOCKED
        store.ingest_event(
            _make_ev(
                "ev_low_sig",
                text="SHAREABLE_RAW_IN_LOW_SIGNAL_EP",
                t_start=t0 + 90_000,
                episode_id="ep_skipped_low",
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE episodes SET status='skipped_low_signal' WHERE id='ep_skipped_low'")

        # 10. Episode with dangling/missing raw_id in episode_events -> BLOCKED (fail closed)
        store.ingest_event(
            _make_ev(
                "ev_orphan_ok",
                text="SHAREABLE_SIBLING_IN_ORPHAN_EP",
                t_start=t0 + 100_000,
                episode_id="ep_dangling_orphan",
            ),
            write_l0=False,
            sync_md=False,
        )
        # SQLite ignores `PRAGMA foreign_keys=OFF` inside an open transaction; seed the legacy
        # dangling citation via an autocommit connection so the test truly covers orphan rows.
        raw_conn = sqlite3.connect(store.db_path)
        try:
            raw_conn.execute("PRAGMA foreign_keys=OFF")
            raw_conn.execute(
                "INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                ("ep_dangling_orphan", "missing_raw_id_999"),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        # 11. Cross-linked legacy episode whose raw_events.episode_id is empty -> hydrates via fallback!
        ev_cross = store.ingest_event(
            _make_ev(
                "ev_cross_child",
                title="Short",
                text="CROSS_LINKED_FALLBACK_CANARY substantive turn linked via episode_events only.",
                t_start=t0 + 110_000,
                episode_id="ep_cross_legacy",
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE episodes SET title='Short', summary='', overview='' WHERE id='ep_cross_legacy'")
            conn.execute("UPDATE raw_events SET episode_id=NULL WHERE id=?", (str(ev_cross["event"]["id"]),))

        res = store.index_semantic_incremental(
            kinds=("memory", "episode", "raw"),
            limit=100,
            time_budget_s=10.0,
        )
        assert res["status"] == "ok"

        ep_vecs = {iid for _, iid in _vector_ids(store, "episode")}
        mem_vecs = {iid for _, iid in _vector_ids(store, "memory")}

        assert ep_vecs == {"ep_valid", "ep_voice_mixed_ok", "ep_cross_legacy"}
        assert mem_vecs == {str(mem_valid["id"])}
        assert str(mem_red["id"]) not in mem_vecs

        joined = "\n".join(embedded_texts)
        assert "VALID_EPISODE_CANARY" in joined
        assert "ALLOWED_VOICE_DIALOGUE_CANARY" in joined
        assert "CROSS_LINKED_FALLBACK_CANARY" in joined
        assert "SUPPRESSED_AMBIENT_DO_NOT_EMBED" not in joined
        assert "FORBIDDEN_" not in joined


# ===========================================================================
# 3. Chunk-0 Starvation Guard (`store.py`)
# ===========================================================================


def test_w3w_chunk0_starvation_guard_embeds_one_batch_when_positive_budget_crossed(
    tmp_path: Path,
) -> None:
    """When `time_budget_s > 0.0` is crossed during purge or collection before chunk 0,
    `_index_semantic_core` MUST still embed chunk 0 (capped to `batch_size`) and then stop
    cleanly — while `time_budget_s == 0.0` still short-circuits with 0 embeddings."""
    base = now_ms() - 400_000
    with closing(HubStore(tmp_path / "hub_chunk0")) as store:
        for i in range(10):
            store.ingest_event(
                _make_ev(
                    f"ev_c0_{i}",
                    title=f"Chunk zero item {i}",
                    text=f"Detailed content #{i} verifying chunk zero starvation guard under tight budget.",
                    t_start=base + i * 2000,
                    episode_id=f"ep_c0_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        # Case A: Explicit `time_budget_s == 0.0` -> MUST stop immediately with 0 embeddings!
        embed_calls: list[int] = []

        def _spy_embed(texts: list[str], **kwargs: Any) -> Any:
            embed_calls.append(len(texts))
            return _fake_embed_vectors(texts, **kwargs)

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_spy_embed),
        ):
            r_zero = store.index_semantic_incremental(
                kinds=("episode", "raw"),
                limit=20,
                time_budget_s=0.0,
                batch_size=3,
            )
        assert r_zero["total_indexed"] == 0
        assert r_zero["budget_exhausted"] is True
        assert r_zero["has_more"] is True
        assert embed_calls == []

        # Case B: `time_budget_s > 0.0` crossed DURING `_purge_ineligible_semantic_vectors`!
        # Without chunk-0 guard, this returned 0 embeddings forever.
        clock = {"t": 500.0}
        orig_purge = store._purge_ineligible_semantic_vectors

        def _slow_purge(*args: Any, **kwargs: Any) -> int:
            out = orig_purge(*args, **kwargs)
            clock["t"] += 5.0  # Exceeds time_budget_s=2.0 BEFORE _run_kind_slice even starts!
            return out

        embed_calls.clear()
        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_spy_embed),
            patch("context_hub.store.time.monotonic", side_effect=lambda: clock["t"]),
            patch.object(store, "_purge_ineligible_semantic_vectors", side_effect=_slow_purge),
        ):
            r_after_purge = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=20,
                time_budget_s=2.0,
                batch_size=3,
            )
        # Made bounded chunk-0 progress (<= batch_size=3), did NOT run away into additional kinds!
        assert 1 <= r_after_purge["total_indexed"] <= 3
        assert len(embed_calls) == 1
        assert embed_calls[0] <= 3
        assert r_after_purge["budget_exhausted"] is True
        assert r_after_purge["has_more"] is True

        # Case C: `time_budget_s > 0.0` crossed DURING SQL collection (just before `start == 0`)!
        clock["t"] = 600.0
        orig_ordered = store._ordered_semantic_sources

        def _slow_ordered(*args: Any, **kwargs: Any):
            out = orig_ordered(*args, **kwargs)
            clock["t"] += 5.0  # Crosses time_budget_s=2.0 right inside _collect_for_kind!
            return out

        embed_calls.clear()
        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_spy_embed),
            patch("context_hub.store.time.monotonic", side_effect=lambda: clock["t"]),
            patch.object(store, "_ordered_semantic_sources", side_effect=_slow_ordered),
        ):
            r_after_collect = store.index_semantic_incremental(
                kinds=("raw",),
                limit=10,
                time_budget_s=2.0,
                batch_size=2,
                purge_ineligible=False,
            )
        # Must embed chunk 0 (exactly 2 items) and break BEFORE chunk 1 (`start > 0`)!
        assert r_after_collect["indexed"]["raw"] == 2
        assert r_after_collect["total_indexed"] == 2
        assert embed_calls == [2]
        assert r_after_collect["budget_exhausted"] is True
        assert r_after_collect["has_more"] is True


# ===========================================================================
# 4. Stepper Budget, Periodic Purge Cadence & Round-Robin Fair-Share (`cli.py`)
# ===========================================================================


def test_w3w_stepper_alternates_kinds_throttles_purge_and_prevents_raw_starvation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`_SemanticBackfillStepper` uses a 4.5s default budget, alternates `episode`/`raw`
    across ticks so neither can starve under contention, throttles full purge to a 900s
    cadence (without losing shift-left synchronous purge), and preserves state on SQLite lock."""
    assert 4.0 <= collectors_cli._SEMANTIC_BACKFILL_DEFAULT_BUDGET_S <= 5.0
    assert collectors_cli._SEMANTIC_BACKFILL_PURGE_INTERVAL_SECONDS == 900.0

    clock = {"t": 1000.0}
    calls: list[dict[str, Any]] = []
    fail_next = {"locked": False}

    def _spy_index(**kwargs: Any) -> dict[str, Any]:
        if fail_next["locked"]:
            fail_next["locked"] = False
            raise sqlite3.OperationalError("database is locked")
        calls.append(kwargs)
        return {"status": "ok", "total_indexed": 4, "has_more": True}

    with closing(HubStore(tmp_path / "hub_stepper_meta")) as store:
        stepper = collectors_cli._SemanticBackfillStepper(
            store,
            ready_check=lambda: True,
            index_fn=_spy_index,
            pause_check=lambda: False,
            monotonic_fn=lambda: clock["t"],
        )

        # Tick 0 (t=1000): episode-first, purge_ineligible=True, cleanup_stale_models=True, budget=4.5
        r0 = stepper.maybe_step()
        assert r0["status"] == "ok"
        assert calls[0]["kinds"] == ("memory", "episode", "raw")
        assert calls[0]["purge_ineligible"] is True
        assert calls[0]["cleanup_stale_models"] is True
        assert calls[0]["time_budget_s"] == collectors_cli._SEMANTIC_BACKFILL_DEFAULT_BUDGET_S
        assert calls[0]["offline_only"] is True

        # Tick 1 (t=1150, locked): returns locked, does NOT consume tick parity or purge slot
        clock["t"] += 150.0
        fail_next["locked"] = True
        assert stepper.maybe_step()["skipped"] == "locked"
        assert len(calls) == 1

        # Tick 1 retry (t=1300): raw-first (`_tick_count == 1`), purge throttled (`1300 < 1900`)
        clock["t"] += 150.0
        assert stepper.maybe_step()["status"] == "ok"
        assert calls[1]["kinds"] == ("memory", "raw", "episode")
        assert calls[1]["purge_ineligible"] is False
        assert calls[1]["cleanup_stale_models"] is False

        # Tick 2 (t=1450): alternates back to episode-first, purge still throttled
        clock["t"] += 150.0
        assert stepper.maybe_step()["status"] == "ok"
        assert calls[2]["kinds"] == ("memory", "episode", "raw")
        assert calls[2]["purge_ineligible"] is False
        assert calls[2]["cleanup_stale_models"] is False

        # Tick 3 (t=1950 >= 1000+900): raw-first AND purge re-enabled!
        clock["t"] = 1950.0
        assert stepper.maybe_step()["status"] == "ok"
        assert calls[3]["kinds"] == ("memory", "raw", "episode")
        assert calls[3]["purge_ineligible"] is True
        assert calls[3]["cleanup_stale_models"] is True

    # End-to-end anti-starvation proof against real HubStore with slow embedder:
    # Even when a single embedding batch exceeds the entire per-tick time_budget_s,
    # Tick 0 indexes `episode` (chunk 0) and Tick 1 indexes `raw` (chunk 0)!
    base = now_ms() - 500_000
    sim_clock = {"t": 2000.0}

    def _slow_cold_embed(texts: list[str], **kwargs: Any) -> Any:
        sim_clock["t"] += 6.0  # Exceeds 4.5s budget on the very first chunk!
        return _fake_embed_vectors(texts, **kwargs)

    with closing(HubStore(tmp_path / "hub_stepper_e2e")) as store:
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"ev_fair_{i}",
                    title=f"Fair share note {i}",
                    text=f"Detailed design note #{i} ensuring episode and raw both advance under slow ONNX.",
                    t_start=base + i * 3000,
                    episode_id=f"ep_fair_{i}",
                ),
                write_l0=False,
                sync_md=False,
            )

        monkeypatch.setattr(semantic, "semantic_available", lambda: True)
        monkeypatch.setattr(semantic, "embed_texts_direct", _slow_cold_embed)
        monkeypatch.setattr(store_mod, "is_local_semantic_model_ready", lambda *_a, **_kw: True)
        monkeypatch.setattr(store_mod.time, "monotonic", lambda: sim_clock["t"])

        stepper_e2e = collectors_cli._SemanticBackfillStepper(
            store,
            limit=32,
            time_budget_s=4.5,
            interval_seconds=150.0,
            purge_interval_seconds=900.0,
            ready_check=lambda: True,
            pause_check=lambda: False,
            monotonic_fn=lambda: sim_clock["t"],
        )

        # Tick 0: episode runs first and completes chunk 0 despite crossing 4.5s budget
        res_t0 = stepper_e2e.maybe_step()
        assert res_t0["status"] == "ok"
        assert res_t0["indexed"]["episode"] > 0
        assert res_t0["indexed"]["raw"] == 0

        # Tick 1 (+150s): alternates to raw-first -> raw makes immediate forward progress!
        sim_clock["t"] += 150.0
        res_t1 = stepper_e2e.maybe_step()
        assert res_t1["status"] == "ok"
        assert res_t1["indexed"]["raw"] > 0

        # Verify synchronous shift-left purge STILL deletes vectors immediately even while
        # intermediate ticks run with `purge_ineligible=False`, and periodic purge catches stale rows.
        raw_vecs_before = {iid for _, iid in _vector_ids(store, "raw")}
        victim_id = next(iter(raw_vecs_before))
        store.update_raw_privacy(victim_id, "local_only")
        assert victim_id not in {iid for _, iid in _vector_ids(store, "raw")}

        # Inject a raw vector directly (bypassing hooks) to verify purge_ineligible=False skips it
        # and the next purge_ineligible=True tick removes it cleanly.
        blob = _fake_embed_vectors(["stale"])[0]
        with store._tx(True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO semantic_vectors VALUES (?,?,?,?,?,?,?)",
                ("raw", victim_id, semantic.DEFAULT_EMBED_MODEL, 4, "stale_h", blob, now_ms()),
            )
        sim_clock["t"] += 150.0  # Still before 900s purge cadence
        res_t2 = stepper_e2e.maybe_step()
        assert res_t2["purged"] == 0
        assert victim_id in {iid for _, iid in _vector_ids(store, "raw")}

        sim_clock["t"] += 900.0  # Crosses 900s purge cadence -> full purge cleans stale vector!
        res_t3 = stepper_e2e.maybe_step()
        assert res_t3["purged"] >= 1
        assert victim_id not in {iid for _, iid in _vector_ids(store, "raw")}


# ===========================================================================
# 5. Real Local ONNX Offline Stepper Progress Verification
# ===========================================================================


@pytest.mark.skipif(
    not store_mod.is_local_semantic_model_ready(),
    reason="local offline ONNX semantic model cache not ready",
)
def test_w3w_real_offline_onnx_stepper_produces_vectors_within_budget(tmp_path: Path) -> None:
    """Real offline ONNX stepper tick embeds memory + episode + raw cleanly within 4.5s budget."""
    base = now_ms() - 300_000
    with closing(HubStore(tmp_path / "hub_real_onnx")) as store:
        ev1 = store.ingest_event(
            _make_ev(
                "ev_onnx_1",
                title="Local ONNX backfill",
                text="Substantive note about offline ONNX semantic backfill completing inside budget.",
                t_start=base,
                episode_id="ep_onnx_1",
            ),
            write_l0=False,
            sync_md=False,
        )
        store.save_manual_memory(
            MemoryCurationIn(
                title="Offline stepper rule",
                body="Background semantic backfill must stay strictly offline and bounded.",
                kind="workflow",
                project="proj-w3w",
                evidence_ids=[str(ev1["event"]["id"])],
            ),
            sync_md=False,
        )
        stepper = collectors_cli._SemanticBackfillStepper(
            store,
            limit=32,
            time_budget_s=4.5,
            interval_seconds=0.0,
            pause_check=lambda: False,
        )
        res = stepper.maybe_step()
        assert res["status"] == "ok"
        assert res["indexed"]["memory"] == 1
        assert res["indexed"]["episode"] == 1
        assert res["indexed"]["raw"] == 1
        assert res["total_indexed"] == 3
        assert res["elapsed_ms"] < 4500


@pytest.mark.parametrize("kind", ["episode", "episode_chunk"])
@pytest.mark.parametrize("full", [False, True])
def test_w3w_mixed_episode_hydrates_all_linked_turns_in_order(
    tmp_path: Path, kind: str, full: bool
) -> None:
    """A direct row is not proof that every linked turn still has this primary episode."""
    base = now_ms() - 400_000
    with closing(HubStore(tmp_path / "mixed")) as store:
        ids = []
        markers = ["EARLY_LINK", "DIRECT_ROW", "LATE_LINK"]
        if full:
            # Fill the entire direct prefix. Older links must displace the final two direct rows.
            cap = 40 if kind == "episode" else 60
            markers.extend(f"TAIL_{j}" for j in range(3, cap + 2))
        for i, marker in enumerate(markers):
            ev = store.ingest_event(
                _make_ev(
                    f"ev_mixed_{i}",
                    title="Short",
                    text=f"{marker} linked evidence.",
                    t_start=base + i * 2000,
                    episode_id="ep_mixed",
                ),
                write_l0=False,
                sync_md=False,
            )
            ids.append(str(ev["event"]["id"]))
        with store._tx(True) as conn:
            conn.execute("UPDATE episodes SET title='Short', summary='', overview='' WHERE id='ep_mixed'")
            conn.execute("UPDATE raw_events SET episode_id=NULL WHERE id=?", (ids[0],))
            conn.execute("UPDATE raw_events SET episode_id='ep_other' WHERE id=?", (ids[2],))

        texts: list[str] = []

        def _spy(batch: list[str], **kwargs: Any) -> Any:
            texts.extend(batch)
            return _fake_embed_vectors(batch, **kwargs)

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_spy),
        ):
            result = store.index_semantic_incremental(kinds=(kind,), limit=64)
            expected = 20 if full and kind == "episode_chunk" else 1
            assert result["total_indexed"] == len(texts) == expected
            text = "\n".join(texts)
            if full:
                assert f"TAIL_{cap - 1} " in text
                assert f"TAIL_{cap} " not in text
            assert text.index("EARLY_LINK") < text.index("DIRECT_ROW") < text.index("LATE_LINK")
            assert text.count("DIRECT_ROW") == 1

            # Restrict a cross-link: the entire dependent vector must disappear.
            with store._tx(True) as conn:
                conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (ids[0],))
            again = store.index_semantic_incremental(kinds=(kind,), limit=5)
            assert again["total_indexed"] == 0
            assert not _vector_ids(store, kind)
            assert len(texts) == expected


@pytest.mark.parametrize("scenario", ["revoked", "collect", "refresh", "error"])
def test_w3w_first_batch_allowance_is_shared_across_kinds(tmp_path: Path, scenario: str) -> None:
    """After a real attempt, expiry prevents launching another kind even on a dropped write."""
    with closing(HubStore(tmp_path / "deadline")) as store:
        store.ingest_event(
            _make_ev("ev_budget", episode_id="ep_budget"),
            write_l0=False,
            sync_md=False,
        )
        if scenario == "refresh":
            with (
                patch("context_hub.semantic.semantic_available", return_value=True),
                patch("context_hub.semantic.embed_texts_direct", side_effect=_fake_embed_vectors),
            ):
                assert store.index_semantic_incremental(kinds=("episode",))["total_indexed"] == 1
            with store._tx(True) as conn:
                conn.execute("UPDATE semantic_vectors SET updated_at=0 WHERE item_kind='episode'")
        clock = {"t": 500.0}
        ordered = store._ordered_semantic_sources

        def _collect(*args: Any, **kwargs: Any) -> Any:
            result = ordered(*args, **kwargs)
            if scenario == "refresh" or (scenario == "collect" and kwargs["table"] == "raw_events"):
                clock["t"] += 5.0
            return result

        def _embed(texts: list[str], **kwargs: Any) -> Any:
            if scenario != "collect":
                clock["t"] += 5.0
            if scenario == "revoked":
                with store._tx(True) as conn:
                    conn.execute("UPDATE episodes SET privacy_tier='local_only' WHERE id='ep_budget'")
            if scenario == "error":
                raise RuntimeError("synthetic failure")
            return _fake_embed_vectors(texts, **kwargs)

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_embed) as embed,
            patch("context_hub.store.time.monotonic", side_effect=lambda: clock["t"]),
            patch.object(store, "_ordered_semantic_sources", side_effect=_collect),
        ):
            result = store.index_semantic_incremental(
                kinds=("episode", "raw"), limit=10, batch_size=2, time_budget_s=2.0
            )
        assert embed.call_count == (0 if scenario == "refresh" else 1), result
        assert result["total_indexed"] == (1 if scenario == "collect" else 0)
        if scenario == "refresh":
            assert result["skipped"]["episode"] == 1
        assert not _vector_ids(store, "raw")
        assert result["has_more"] is True
        if scenario == "error":
            assert result["reason"] == "embedder_error"
        else:
            assert result["budget_exhausted"] is True
