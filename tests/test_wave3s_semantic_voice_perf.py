"""Wave 3S-5 regression suite:
1. P0-1: Inverted semantic `updated` joins (`semantic_vectors CROSS JOIN raw_events/episodes`)
   verified via production SQL capture + `EXPLAIN QUERY PLAN`.
2. P1-3: Summary-free voice episode visibility & semantic indexing recovery (`curated` `always_on`
   dialogue + unpoisoned mixed-noise episodes) with zero privacy/deleted/local_only/vault/expired
   regression and zero suppressed `va=0` clip/title leakage across all outbound episode readers.
3. P1-5: Bounded/interleaved `soft_and` (episode/kind/`ai_chat` title diversity) + fast
   `_raw_dedup_keys` / `_LazyExactBodyDedup` exact equivalence without redundant full-body NFKC.
4. P2-6: `scaffold_personal_bench_v2` prefers non-expiring (`valid_until IS NULL`) and long-TTL
   (`>30d`) anchors while falling back cleanly when only short-TTL rows exist.
5. P2-7: `voice_fast_path` guards `OSError`/`HubStoreError` in `save_audio_moments` and
   `sync_if_enabled` (and commit I/O errors) so `_save_voice_fast_path_state` is never skipped.
"""

from __future__ import annotations

import json
import struct
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from context_eval.frozen_bench import scaffold_personal_bench_v2
from context_hub import semantic, voice_fast_path
from context_hub.evidence_visibility import episode_scope_sql
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError
from context_hub.voice_fast_path import (
    VOICE_FAST_PATH_STATE_FILENAME,
    load_voice_fast_path_state,
    run_voice_fast_path,
)


def _fake_embed_vectors(texts: list[str], **_kwargs: Any) -> Any:
    """Deterministic lightweight vector batch avoiding ONNX model download in unit tests."""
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
    source: str = "browser",
    kind: str = "page_read",
    actor: str = "self",
    project: str | None = None,
    title: str = "Document",
    text: str = "Substantive body content for retrieval testing.",
    t_start: int | None = None,
    t_end: int | None = None,
    valid_until: int | None = None,
    privacy: str = "shareable",
    episode_id: str | None = None,
    context: dict[str, Any] | None = None,
    locator: str | None = None,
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
        actor=actor,
        project=project,
        episode_id=episode_id,
        content=content,
        context=dict(context or {}),
        provenance={
            "connector": f"test-{source}",
            "source_id": f"src-{ev_id}",
            "locator": locator or f"test://{source}/{ev_id}",
        },
        privacy={"tier": privacy},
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
    assessment: str | None = None,
    quote_turn: int | None = None,
    reply_turn: int | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    duration_seconds: float = 40.0,
) -> dict[str, Any]:
    ctx: dict[str, Any] = {
        "session_id": f"sess-{episode_id}",
        "capture_mode": "always_on",
        "source_device": "iphone",
        "duration_seconds": duration_seconds,
        "speech_ratio": 0.65,
        "time_zone": "UTC",
    }
    if assessment:
        ctx["speaker_assessment"] = assessment
    if quote_turn is not None:
        ctx["quote_turn"] = quote_turn
    if reply_turn is not None:
        ctx["reply_turn"] = reply_turn
    resolved_spans = spans or [{"text": text, "start": 1.0, "end": 8.0, "speaker_slot": 1}]
    return store.ingest_event(
        _make_ev(
            ev_id,
            source="voice",
            kind="transcript_segment",
            actor="unknown",
            title=title if title is not None else text[:60],
            text=text,
            t_start=t_start,
            t_end=t_start + int(duration_seconds * 1000),
            valid_until=valid_until,
            privacy=tier,
            episode_id=episode_id,
            context=ctx,
            spans=resolved_spans,
        ),
        write_l0=False,
        sync_md=False,
    )


# ---------------------------------------------------------------------------
# P0-1: Inverted Semantic Updated-Join (`semantic_vectors` Strict Outer Driver)
# ---------------------------------------------------------------------------


def test_p0_1_semantic_updated_queries_drive_from_semantic_vectors_outer_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both `_fetch_raw_bucket` and `_fetch_ep_bucket` updated-row queries MUST drive from
    `semantic_vectors sv` via `idx_semvec_kind_model` (`CROSS JOIN raw_events/episodes`),
    never scanning `raw_events` or `episodes` as the outer table."""
    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", _fake_embed_vectors)

    base = now_ms() - 600_000
    with closing(HubStore(tmp_path / "hub_p0_1")) as store:
        for i in range(6):
            store.ingest_event(
                _make_ev(
                    f"ev_chat_{i}",
                    source="ai_chat",
                    kind="chat_turn",
                    title=f"Architecture note {i}",
                    text=f"Detailed engineering notes about WAL checkpoint index behavior iteration {i}.",
                    t_start=base + i * 2000,
                    episode_id=f"ep_chat_{i // 2}",
                ),
                write_l0=False,
                sync_md=False,
            )
        # Initial incremental index populates semantic_vectors
        r1 = store.index_semantic_incremental(
            kinds=("episode", "raw"),
            limit=30,
            agent=True,
        )
        assert r1["indexed"]["episode"] == 3
        assert r1["indexed"]["raw"] == 6

        # Mutate 1 raw row and 1 episode row with bumped updated_at so updated queries fire and return rows
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET body_text=?, updated_at=updated_at+5000 WHERE id=?",
                ("Updated detailed engineering notes about inverted semantic join driver.", "ev_chat_0"),
            )
            conn.execute(
                "UPDATE episodes SET summary=?, updated_at=updated_at+5000 WHERE id=?",
                (
                    "Updated episode summary describing semantic vector outer join execution and performance.",
                    "ep_chat_0",
                ),
            )

        captured_updated_sql: list[str] = []
        orig_tx = store._tx

        from contextlib import contextmanager

        @contextmanager
        def _tracing_tx(write: bool = False):
            with orig_tx(write) as conn:
                if not write:
                    def _cb(sql: str) -> None:
                        if "updated_at > sv.updated_at" in sql:
                            captured_updated_sql.append(sql)

                    conn.set_trace_callback(_cb)
                try:
                    yield conn
                finally:
                    if not write:
                        conn.set_trace_callback(None)

        monkeypatch.setattr(store, "_tx", _tracing_tx)
        r2 = store.index_semantic_incremental(
            kinds=("episode", "raw"),
            limit=30,
            agent=True,
        )
        assert r2["indexed"]["episode"] == 1
        assert r2["indexed"]["raw"] == 1

        raw_updated_sql = [s for s in captured_updated_sql if "sv.item_kind='raw'" in s]
        ep_updated_sql = [s for s in captured_updated_sql if "sv.item_kind='episode'" in s]
        assert raw_updated_sql, f"Expected raw updated SQL to run: {captured_updated_sql}"
        assert ep_updated_sql, f"Expected episode updated SQL to run: {captured_updated_sql}"

        monkeypatch.setattr(store, "_tx", orig_tx)
        with store._tx(False) as conn:
            for label, sql in (("raw", raw_updated_sql[0]), ("episode", ep_updated_sql[0])):
                assert "FROM semantic_vectors sv" in sql, sql
                assert "CROSS JOIN" in sql, sql
                plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()]
                assert plan, f"Empty EXPLAIN plan for {label}"
                assert "SEARCH sv USING INDEX idx_semvec_kind_model" in plan[0], (
                    f"{label} updated query must drive from semantic_vectors first, got: {plan}"
                )
                target_alias = "r" if label == "raw" else "e"
                assert any(f"SEARCH {target_alias} USING INDEX" in step for step in plan[1:]), (
                    f"{label} updated query should probe {target_alias} by PK index, got: {plan}"
                )


# ---------------------------------------------------------------------------
# P1-3: Voice Episode Visibility, Semantic Indexing & Zero Suppressed Leak
# ---------------------------------------------------------------------------


def test_p1_3_curated_and_mixed_voice_episodes_visible_and_indexed_with_zero_suppressed_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Summary-free `primary_source='voice'` episodes with >=1 verified dialogue (`va=1`) or
    allowed (`va=2`) clip recover visibility & semantic indexing even alongside suppressed
    `ambient_media`/`uncertain`/short (`va=0`) siblings — while suppressed clip text and titles
    NEVER leak through any agent episode reader, and ALL privacy/isolation guards hold."""
    embedded_inputs: list[str] = []

    def _spy_embed(texts: list[str], **kwargs: Any) -> Any:
        embedded_inputs.extend(texts)
        return _fake_embed_vectors(texts, **kwargs)

    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", _spy_embed)

    t0 = now_ms() - 40 * 60_000
    ambient_canary = "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901 播报今天的天气和广告内容。"
    uncertain_canary = "SUPPRESSED_UNCERTAIN_MUMBLE_CANARY_903 听不太清楚的背景片段。"
    turn1 = "DIALOGUE_ALLOWED_CANARY_902 我们把检索索引的增量同步改成低占用的后台步进。"
    turn2 = "好的，这样可以避免主线程卡顿，同时保持向量覆盖率稳定增长。"

    with closing(HubStore(tmp_path / "hub_p1_3")) as store:
        # 1. Curated pure-voice episode whose FIRST clip is ambient_media (`va=0`, becomes raw episodes.title!)
        #    and whose SECOND clip is verified `dialogue` (`va=1`).
        ep_curated = "ep_voice_curated_dlg"
        amb = _ingest_always_on_voice(
            store,
            "ev_v_amb_first",
            episode_id=ep_curated,
            t_start=t0,
            text=ambient_canary,
            title=ambient_canary[:48],
        )
        dlg = _ingest_always_on_voice(
            store,
            "ev_v_dlg_second",
            episode_id=ep_curated,
            t_start=t0 + 60_000,
            text=f"{turn1} {turn2}",
            title=turn1[:48],
            spans=[
                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        )
        # Apply real voice fast-path verdicts (ingest strips spoofed speaker_assessment by design)
        vf = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "media",
                        "audience": "broadcast",
                        "verdict": "ambient_media",
                        "evidence_id": amb["event"]["id"],
                    },
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": dlg["event"]["id"],
                        "quote_turn": 1,
                        "reply_turn": 2,
                    },
                ]
            },
        )
        assert vf["ok"] is True
        with store._tx(True) as conn:
            assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep_curated,)).fetchone()[0] == "curated"
            # Force raw episodes.title to contain the suppressed first clip's text (mirrors live 26/119 rows!)
            conn.execute(
                "UPDATE episodes SET title=?, summary='', overview='' WHERE id=?",
                (ambient_canary[:48], ep_curated),
            )

        # Helper to persist a verified dialogue verdict on already-ingested test clips
        def _mark_verified_dialogue(ev_id: str) -> None:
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

        # 2. Pending voice episode with 1 intentional (`va=2`) + 1 uncertain (`va=0`) sibling
        ep_pending_ok = "ep_voice_pending_mixed"
        _ingest_always_on_voice(
            store,
            "ev_v_unc_1",
            episode_id=ep_pending_ok,
            t_start=t0 + 120_000,
            text=uncertain_canary,
            title=uncertain_canary[:48],
            assessment="uncertain",
        )
        store.ingest_event(
            _make_ev(
                "ev_v_manual_ok",
                source="voice",
                kind="transcript_segment",
                actor="self",
                title="MANUAL_VOICE_CANARY_904 架构复盘备忘",
                text="MANUAL_VOICE_CANARY_904 记录一下本周存储层压缩和索引优化的完整结论。",
                t_start=t0 + 180_000,
                episode_id=ep_pending_ok,
                context={"session_id": f"sess-{ep_pending_ok}"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # 3. Negative guards that MUST remain 100% blocked from agent visibility & semantic indexing:
        # 3a. Pure ambient_media episode (0 eligible clips)
        ep_pure_ambient = "ep_voice_pure_ambient"
        _ingest_always_on_voice(
            store,
            "ev_v_pure_amb",
            episode_id=ep_pure_ambient,
            t_start=t0 + 200_000,
            text="PURE_AMBIENT_BLOCKED_CANARY 电视播报和播客背景声音。",
            assessment="ambient_media",
        )

        # 3b. Voice episode with 1 dialogue + 1 local_only clip -> MUST stay blocked!
        ep_local_leak = "ep_voice_local_leak"
        _ingest_always_on_voice(
            store,
            "ev_v_ll_dlg",
            episode_id=ep_local_leak,
            t_start=t0 + 250_000,
            text=f"{turn1} {turn2}",
            spans=[
                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        )
        _mark_verified_dialogue("ev_v_ll_dlg")
        _ingest_always_on_voice(
            store,
            "ev_v_ll_priv",
            episode_id=ep_local_leak,
            t_start=t0 + 260_000,
            text="LOCAL_ONLY_SECRET_VOICE_CLIP",
            tier="local_only",
        )

        # 3c. Voice episode with 1 dialogue + 1 deleted clip -> MUST stay blocked!
        ep_deleted_child = "ep_voice_deleted_child"
        _ingest_always_on_voice(
            store,
            "ev_v_del_dlg",
            episode_id=ep_deleted_child,
            t_start=t0 + 300_000,
            text=f"{turn1} {turn2}",
            spans=[
                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        )
        _mark_verified_dialogue("ev_v_del_dlg")
        _ingest_always_on_voice(
            store,
            "ev_v_del_gone",
            episode_id=ep_deleted_child,
            t_start=t0 + 310_000,
            text="DELETED_VOICE_CLIP_CANARY",
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted=1 WHERE id=?", ("ev_v_del_gone",))

        # 3d. Voice episode with 1 dialogue + 1 expired clip -> MUST stay blocked!
        ep_expired_child = "ep_voice_expired_child"
        _ingest_always_on_voice(
            store,
            "ev_v_exp_dlg",
            episode_id=ep_expired_child,
            t_start=t0 + 350_000,
            text=f"{turn1} {turn2}",
            spans=[
                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        )
        _mark_verified_dialogue("ev_v_exp_dlg")
        _ingest_always_on_voice(
            store,
            "ev_v_exp_old",
            episode_id=ep_expired_child,
            t_start=t0 + 360_000,
            text="EXPIRED_VOICE_CLIP_CANARY",
            valid_until=1,
        )

        # 3d2. Voice episode with 1 dialogue + 1 vault/vault.fields child -> MUST stay blocked!
        ep_vault_child = "ep_voice_vault_child"
        _ingest_always_on_voice(
            store,
            "ev_v_vault_dlg",
            episode_id=ep_vault_child,
            t_start=t0 + 370_000,
            text=f"{turn1} {turn2}",
            spans=[
                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        )
        _mark_verified_dialogue("ev_v_vault_dlg")
        _ingest_always_on_voice(
            store,
            "ev_v_vault_leak",
            episode_id=ep_vault_child,
            t_start=t0 + 380_000,
            text="VAULT_CHILD_CANARY",
        )
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET source='vault.fields' WHERE id=?", ("ev_v_vault_leak",))

        # 3e. Non-voice (`browser`) episode with 1 unreviewed `always_on` voice clip -> MUST stay blocked!
        ep_browser_poisoned = "ep_browser_poisoned"
        store.ingest_event(
            _make_ev(
                "ev_br_clean",
                source="browser",
                kind="page_read",
                title="Browser doc",
                text="Substantive browser article about SQLite indexes and compaction.",
                t_start=t0 + 400_000,
                episode_id=ep_browser_poisoned,
            ),
            write_l0=False,
            sync_md=False,
        )
        _ingest_always_on_voice(
            store,
            "ev_br_voice_unrev",
            episode_id=ep_browser_poisoned,
            t_start=t0 + 410_000,
            text="UNREVIEWED_VOICE_IN_BROWSER_EP",
        )

        # 3f. Voice episode with non-empty curated summary AND a suppressed clip -> MUST stay blocked!
        ep_summary_tainted = "ep_voice_summary_tainted"
        _ingest_always_on_voice(
            store,
            "ev_v_st_amb",
            episode_id=ep_summary_tainted,
            t_start=t0 + 450_000,
            text="SUMMARY_TAINT_AMBIENT_CLIP",
        )
        _ingest_always_on_voice(
            store,
            "ev_v_st_dlg",
            episode_id=ep_summary_tainted,
            t_start=t0 + 460_000,
            text=f"{turn1} {turn2}",
            spans=[
                {"text": turn1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": turn2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        )
        _mark_verified_dialogue("ev_v_st_dlg")
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE episodes SET summary='Freeform summary that could quote ambient clip' WHERE id=?",
                (ep_summary_tainted,),
            )

        # --- Assertions: list_episodes(agent=True) ---
        visible_eps = {e["id"]: e for e in store.list_episodes(agent=True, limit=50)}
        assert ep_curated in visible_eps
        assert ep_pending_ok in visible_eps
        for blocked in (
            ep_pure_ambient,
            ep_local_leak,
            ep_deleted_child,
            ep_expired_child,
            ep_vault_child,
            ep_browser_poisoned,
            ep_summary_tainted,
        ):
            assert blocked not in visible_eps, f"Blocked episode leaked into agent list_episodes: {blocked}"
            with pytest.raises(HubStoreError):
                store.get_episode(blocked, agent=True)

        # --- Assertions: ZERO suppressed clip or title leakage on visible voice episodes ---
        cur_meta = visible_eps[ep_curated]
        assert "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901" not in cur_meta["title"]
        assert "DIALOGUE_ALLOWED_CANARY_902" in cur_meta["title"]
        assert cur_meta["event_ids"] == [dlg["event"]["id"]]
        assert amb["event"]["id"] not in cur_meta["event_ids"]

        cur_full = store.get_episode(ep_curated, agent=True)
        assert "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901" not in json.dumps(cur_full, ensure_ascii=False)
        assert [ev["id"] for ev in cur_full["events"]] == [dlg["event"]["id"]]

        exp = store.expand(ep_curated, kind="episode", level="overview", agent=True)
        assert "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901" not in json.dumps(exp, ensure_ascii=False)
        assert "DIALOGUE_ALLOWED_CANARY_902" in json.dumps(exp, ensure_ascii=False)

        ctx_win = store.get_evidence_context_window(dlg["event"]["id"], before=3, after=3, agent=True)
        assert "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901" not in json.dumps(ctx_win, ensure_ascii=False)
        assert [t["raw_id"] for t in ctx_win["turns"]] == [dlg["event"]["id"]]

        queue_agent = store.get_curation_queue(include_local_only=False, source="voice")
        assert "SUPPRESSED_UNCERTAIN_MUMBLE_CANARY_903" not in json.dumps(queue_agent, ensure_ascii=False)
        assert "MANUAL_VOICE_CANARY_904" in json.dumps(queue_agent, ensure_ascii=False)

        with store._tx(False) as conn:
            rerank_txt = store._extract_episode_chunk_text(conn, cur_meta, None, agent=True)
        assert "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901" not in rerank_txt
        assert "DIALOGUE_ALLOWED_CANARY_902" in rerank_txt

        # --- Assertions: Semantic indexing indexes curated & pending voice episodes cleanly ---
        sem_res = store.index_semantic(kinds=("episode", "episode_chunk"), agent=True)
        assert sem_res["indexed"]["episode"] == 2
        with store._tx(False) as conn:
            indexed_ep_ids = {
                r[0]
                for r in conn.execute(
                    "SELECT item_id FROM semantic_vectors WHERE item_kind='episode'"
                ).fetchall()
            }
            # Verify EXPLAIN QUERY PLAN for episode_scope_sql STILL uses idx_raw_citation_state
            plan = [
                r[3]
                for r in conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT id FROM episodes WHERE id=? AND {episode_scope_sql()}",
                    (ep_curated,),
                ).fetchall()
            ]
        assert indexed_ep_ids == {ep_curated, ep_pending_ok}
        assert any("SEARCH premise" in step and "idx_raw_citation_state" in step for step in plan), plan
        joined_emb = "\n".join(embedded_inputs)
        assert "SUPPRESSED_AMBIENT_TV_NEWS_CANARY_901" not in joined_emb
        assert "SUPPRESSED_UNCERTAIN_MUMBLE_CANARY_903" not in joined_emb
        assert "DIALOGUE_ALLOWED_CANARY_902" in joined_emb
        assert "MANUAL_VOICE_CANARY_904" in joined_emb


# ---------------------------------------------------------------------------
# P1-5: Interleaved `soft_and` & Fast `_raw_dedup_keys` / `_LazyExactBodyDedup`
# ---------------------------------------------------------------------------


def test_p1_5_soft_and_interleaves_episodes_and_browser_kinds_without_consecutive_clone_dump(
    tmp_path: Path,
) -> None:
    """When `soft_and` holds a flood of same-episode `browser/search_query` rows alongside
    `browser/page_visit`, `browser/page_read`, and other episodes, `ordered_ids` MUST interleave
    by episode & kind (placing substantive kinds ahead of `search_query` clones) instead of
    dumping 5 consecutive same-episode `search_query` rows into `#8..#12`."""
    base = now_ms() - 500_000
    with closing(HubStore(tmp_path / "hub_p1_5_soft_and")) as store:
        # 8 high-BM25 short search_query hits all inside ONE episode (`ep_sq_flood`) across 2 URLs
        for i in range(8):
            url = f"https://search.example.test/search?q=QuasarMesh+WalSync+Probe&p={i % 2}&ved={i}"
            store.ingest_event(
                _make_ev(
                    f"ev_sq_a_{i}",
                    source="browser",
                    kind="search_query",
                    title=f"QuasarMesh WalSync Probe search {i % 2}",
                    text=f"QuasarMesh WalSync Probe search {i}",
                    t_start=base + i * 1000,
                    episode_id="ep_sq_flood",
                    locator=url,
                    context={"url": url},
                ),
                write_l0=False,
                sync_md=False,
            )
        # 2 search_query hits in a DIFFERENT episode (`ep_sq_other`) with same URL (lands in soft_and!)
        for i in range(2):
            url = f"https://search.example.test/search?q=QuasarMesh+WalSync+Probe&p=0&ved=other_{i}"
            store.ingest_event(
                _make_ev(
                    f"ev_sq_b_{i}",
                    source="browser",
                    kind="search_query",
                    title="QuasarMesh WalSync Probe search 0",
                    text=f"QuasarMesh WalSync Probe repeat search other ep {i}",
                    t_start=base - 2000 - i * 1000,
                    episode_id="ep_sq_other",
                    locator=url,
                    context={"url": url},
                ),
                write_l0=False,
                sync_md=False,
            )
        # Earlier substantive `page_read` fills `ep_sq_flood`'s 2nd unique slot alongside its 1 capped
        # `search_query` so `ev_pv_same_ep` below overflows into `soft_and` (NOT a search_query!).
        store.ingest_event(
            _make_ev(
                "ev_pr_same_ep",
                source="browser",
                kind="page_read",
                title="QuasarMesh WalSync Probe Guide",
                text="QuasarMesh WalSync Probe primary guide PR_SAME_EP.",
                t_start=base - 4000,
                episode_id="ep_sq_flood",
                locator="https://docs.example.test/quasarmesh/walsync-guide",
                context={
                    "capture_method": "mv3",
                    "content_source": "dom",
                    "dwell_ms": 20_000,
                    "url": "https://docs.example.test/quasarmesh/walsync-guide",
                },
            ),
            write_l0=False,
            sync_md=False,
        )
        # Substantive `page_visit` inside `ep_sq_flood` (episode-capped into `soft_and`, NOT a search_query!)
        pad = "Additional architecture documentation about local WAL checkpointing and indexing pipelines. " * 4
        store.ingest_event(
            _make_ev(
                "ev_pv_same_ep",
                source="browser",
                kind="page_visit",
                title="QuasarMesh WalSync Probe Reference",
                text=f"{pad} QuasarMesh WalSync Probe page visit reference PV_SAME_EP.",
                t_start=base - 5000,
                episode_id="ep_sq_flood",
                locator="https://docs.example.test/quasarmesh/walsync-ref",
                context={
                    "capture_method": "mv3",
                    "content_source": "dom",
                    "dwell_ms": 15_000,
                    "url": "https://docs.example.test/quasarmesh/walsync-ref",
                },
            ),
            write_l0=False,
            sync_md=False,
        )
        # Stage-2 OR hit (matches 2 of 3 terms)
        store.ingest_event(
            _make_ev(
                "ev_or_note",
                source="notes.obsidian",
                kind="note",
                actor="owner",
                title="QuasarMesh WalSync Design",
                text="Personal engineering note covering QuasarMesh WalSync durability guarantees.",
                t_start=base - 8000,
                episode_id="ep_or_note",
            ),
            write_l0=False,
            sync_md=False,
        )

        q = "QuasarMesh WalSync Probe"
        with store._tx(False) as conn:
            rows, and_ids, _ = store._query_raw_fts_with_chunks(
                conn, q=q, agent=True, limit=15, filter_voice=True, dedup_candidates=True
            )
            # Explicit episode_id filter remains un-interleaved and returns all rows of that episode
            scoped_rows, _, _ = store._query_raw_fts_with_chunks(
                conn,
                q=q,
                episode_id="ep_sq_flood",
                agent=True,
                limit=15,
                filter_voice=True,
                dedup_candidates=True,
            )
        ids = [r["id"] for r in rows]
        assert len(scoped_rows) == 10
        # unique_and (2 sq) -> unique_or (1 obsidian note) -> soft_and_primary (pv_same_ep FIRST, then 1 per sq ep!)
        assert ids.index("ev_or_note") < ids.index("ev_pv_same_ep")
        # Substantive `page_visit` from `soft_and` surfaces immediately BEFORE redundant search_query clones!
        soft_tail = rows[ids.index("ev_or_note") + 1 :]
        assert soft_tail[0]["id"] == "ev_pv_same_ep", f"Expected page_visit first in soft_and: {[r['id'] for r in soft_tail]}"
        # Check max consecutive run of same-episode `browser/search_query` in soft_and_primary window
        sq_ep_runs = [
            (r["episode_id"], r["kind"]) for r in soft_tail[1:4]
        ]
        # Distinct episodes (`ep_sq_flood`, `ep_sq_other`) interleave rather than dumping 5 from `ep_sq_flood`
        assert len({ep for ep, _ in sq_ep_runs[:2]}) == 2, f"Expected episode interleaving: {sq_ep_runs}"


def test_p1_5_fast_raw_dedup_keys_skips_redundant_normalize_and_matches_naive_exact_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_raw_dedup_keys` + `_LazyExactBodyDedup` MUST:
    - Skip `normalize_text` completely when `blob_sha` is set (`use_snippet_prefix=False`).
    - Avoid full-body `normalize_text` on non-colliding long bodies while preserving 100% exact
      dedup equivalence (ASCII case-folding, CJK, fullwidth NFKC, shared-prefix non-dupes, short text).
    """
    import context_hub.store as store_mod

    norm_calls: list[int] = []
    real_norm = store_mod.normalize_text

    def _counting_norm(text: str) -> str:
        norm_calls.append(len(text))
        return real_norm(text)

    monkeypatch.setattr(store_mod, "normalize_text", _counting_norm)

    # 1. blob_sha set + use_snippet_prefix=False -> ZERO normalize_text calls on huge body!
    big_cjk = "中文长正文用于验证冗余归一化跳过行为。" * 300
    hkeys, skeys = HubStore._raw_dedup_keys(
        source="ai_chat",
        title="普通对话标题",
        blob_sha="sha256_deadbeef",
        text=big_cjk,
        use_snippet_prefix=False,
    )
    assert hkeys == [("blob", "sha256_deadbeef")]
    assert skeys == []
    assert norm_calls == [], f"Expected 0 normalize_text calls when blob_sha set, got lens={norm_calls}"

    # 2. use_snippet_prefix=True on 10KB CJK body -> normalizes only <=512 char prefix!
    norm_calls.clear()
    _, snip_skeys = HubStore._raw_dedup_keys(
        source="ai_chat",
        title="对话",
        blob_sha=None,
        text=big_cjk,
        use_snippet_prefix=True,
    )
    assert any(k[0] == "snip120" and len(k[1]) == 120 for k in snip_skeys)
    assert norm_calls and max(norm_calls) <= 512, f"Normalized full body for snippet prefix: {norm_calls}"

    # 3. _LazyExactBodyDedup across 40 distinct 4KB CJK bodies -> ZERO full-body normalizations!
    norm_calls.clear()
    cands: list[dict[str, Any]] = []
    for i in range(40):
        cands.append(
            {
                "id": f"uniq_{i}",
                "source": "wechat",
                "title": f"群聊 {i}",
                "body_text": f"前缀编号{i:03d}：关于本地存储引擎与增量索引架构的详细技术讨论记录。" + ("补充内容段落。" * 400),
            }
        )
    # Add exact NFKC/casefold duplicates + shared-prefix distinct body + short (<20 char) twins
    cands.extend(
        [
            {
                "id": "nfkc_orig",
                "source": "wechat",
                "title": "群聊 NFKC",
                "body_text": "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ 测试正文完全一致的重复消息",
            },
            {
                "id": "nfkc_dup",
                "source": "wechat",
                "title": "群聊 NFKC 2",
                "body_text": "abcdefghijklmnopqrstuvwxyz 测试正文完全一致的重复消息",
            },
            {
                "id": "ascii_orig",
                "source": "ai_chat",
                "title": "Thread A",
                "body_text": "Deterministic WAL Snapshot Protocol With Checksum Verification Alpha",
            },
            {
                "id": "ascii_case_dup",
                "source": "ai_chat",
                "title": "Thread B",
                "body_text": "deterministic wal snapshot protocol with checksum verification alpha",
            },
            {
                "id": "ascii_same_prefix_diff_tail",
                "source": "ai_chat",
                "title": "Thread C",
                "body_text": "Deterministic WAL Snapshot Protocol With Checksum Verification Beta",
            },
            {
                "id": "short_1",
                "source": "wechat",
                "title": "Short",
                "body_text": "收到好的没问题",
            },
            {
                "id": "short_2",
                "source": "wechat",
                "title": "Short",
                "body_text": "收到好的没问题",
            },
        ]
    )

    deduped = HubStore._deduplicate_raw_candidates(
        cands,
        use_snippet_prefix=False,
        demote_soft_dupes=True,
    )
    # Only the 40 unique CJK docs should NEVER have triggered full-length (~2800 char) normalize_text!
    assert all(n <= 100 for n in norm_calls), f"Unexpected full-body normalize_text call: {max(norm_calls)}"

    # Reference naive exact dedup check: order of unique + soft_dupes MUST be 100% identical!
    seen_soft_ref: set[tuple[Any, ...]] = set()
    ref_unique: list[str] = []
    ref_soft: list[str] = []
    for c in cands:
        nt = real_norm(c["body_text"].strip()).strip()
        sk = ("body_exact", c["source"].casefold(), nt) if len(nt) >= 20 else None
        if sk is not None and sk in seen_soft_ref:
            ref_soft.append(c["id"])
        else:
            if sk is not None:
                seen_soft_ref.add(sk)
            ref_unique.append(c["id"])
    assert [c["id"] for c in deduped] == ref_unique + ref_soft
    # Verify specifically that NFKC dup & ASCII case dup were demoted, while same-prefix diff-tail & shorts stayed unique!
    assert deduped[-2]["id"] in {"nfkc_dup", "ascii_case_dup"}
    assert deduped[-1]["id"] in {"nfkc_dup", "ascii_case_dup"}
    assert "ascii_same_prefix_diff_tail" in [c["id"] for c in deduped[:-2]]
    assert "short_1" in [c["id"] for c in deduped[:-2]] and "short_2" in [c["id"] for c in deduped[:-2]]


# ---------------------------------------------------------------------------
# P2-6: `scaffold_personal_bench_v2` Non-Expiring / >30d TTL Anchor Preference
# ---------------------------------------------------------------------------


def test_p2_6_scaffold_personal_bench_v2_prefers_non_expiring_and_long_ttl_anchors(
    tmp_path: Path,
) -> None:
    """`scaffold_personal_bench_v2` MUST prefer non-expiring (`valid_until IS NULL`) and long-TTL
    (`valid_until > now + 30d`) rows over newer short-TTL rows (e.g. 4h ephemeral CI runs), while
    falling back gracefully when a channel has only short-TTL active records."""
    now = now_ms()
    four_hours_ms = 4 * 3_600_000
    forty_five_days_ms = 45 * 86_400_000
    hub_dir = tmp_path / "hub_p2_6"
    out_path = tmp_path / "outside_git" / "personal_bench_v2.json"

    with closing(HubStore(hub_dir)) as store:
        # 150 very recent short-TTL `dev.github` workflow_run rows (more than per_src_lim=120!)
        for i in range(150):
            store.ingest_event(
                _make_ev(
                    f"ev_gh_ephem_{i:03d}",
                    source="dev.github",
                    kind="workflow_run",
                    title=f"CI workflow run {i}",
                    text=f"Ephemeral CI workflow build run #{i} verifying build matrix green status.",
                    t_start=now - (i + 1) * 1000,
                    valid_until=now + four_hours_ms,
                ),
                write_l0=False,
                sync_md=False,
            )
        # 1 older non-expiring `dev.github` commit (`valid_until=None`)
        store.ingest_event(
            _make_ev(
                "ev_gh_commit_durable",
                source="dev.github",
                kind="commit",
                title="feat(storage): durable WAL compaction commit",
                text="Commit implementing deterministic WAL checkpointing and schema migration guards.",
                t_start=now - 5 * 86_400_000,
                valid_until=None,
            ),
            write_l0=False,
            sync_md=False,
        )
        # 1 older long-TTL (>30d) `dev.github` issue
        store.ingest_event(
            _make_ev(
                "ev_gh_issue_long_ttl",
                source="dev.github",
                kind="issue",
                title="Long-lived tracking issue for retrieval stability",
                text="Tracking issue documenting retrieval latency budgets and index stability across releases.",
                t_start=now - 6 * 86_400_000,
                valid_until=now + forty_five_days_ms,
            ),
            write_l0=False,
            sync_md=False,
        )
        # 1 already-expired `dev.github` row (MUST never be selected)
        store.ingest_event(
            _make_ev(
                "ev_gh_expired",
                source="dev.github",
                kind="workflow_run",
                title="Expired CI run",
                text="Already expired workflow run that must be excluded completely.",
                t_start=now - 500,
                valid_until=now - 60_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        # Channel with ONLY a short-TTL active row (`calendar.local`) -> fallback still scaffolds!
        store.ingest_event(
            _make_ev(
                "ev_cal_short_only",
                source="calendar.local",
                kind="calendar_event",
                title="Architecture review meeting",
                text="Weekly architecture review sync covering local indexing throughput and test budgets.",
                t_start=now - 3600_000,
                valid_until=now + four_hours_ms,
            ),
            write_l0=False,
            sync_md=False,
        )

    res = scaffold_personal_bench_v2(hub_dir, out_path=out_path, overwrite=True)
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(payload["cases"]) >= 38
    assert res["summary"]["total_slots"] >= 38
    by_id = {c["id"]: c for c in payload["cases"]}
    gh_ev_ids = by_id["V2-13"].get("evidence_ids") or []
    assert gh_ev_ids == ["ev_gh_commit_durable"], f"Expected durable commit anchor, got: {gh_ev_ids}"
    # Fallback channel with only short-TTL active record still populates cleanly
    cal_cases = [c for c in payload["cases"] if "calendar.local" in (c.get("channels") or [])]
    assert any("ev_cal_short_only" in (c.get("evidence_ids") or []) for c in cal_cases)


# ---------------------------------------------------------------------------
# P2-7: `voice_fast_path` Error-Path Guard Preserves State Persistence
# ---------------------------------------------------------------------------


def _seed_pending_fast_path_dialogue(store: HubStore, *, sid: str, age_minutes: int = 25) -> str:
    end_ms = now_ms() - age_minutes * 60_000
    t1 = "我们把语音快轨的状态落盘逻辑加固一下，避免磁盘抖动导致状态丢失。"
    t2 = "好的，加完异常隔离之后把单测补全。"
    ev = store.ingest_event(
        _make_ev(
            f"ev_{sid}",
            source="voice",
            kind="transcript_segment",
            actor="unknown",
            title=t1[:48],
            text=f"{t1} {t2}",
            t_start=end_ms - 40_000,
            t_end=end_ms,
            context={
                "session_id": sid,
                "capture_mode": "always_on",
                "duration_seconds": 40.0,
                "speech_ratio": 0.65,
                "time_zone": "UTC",
            },
            spans=[
                {"text": t1, "start": 1.0, "end": 6.0, "speaker_slot": 1},
                {"text": t2, "start": 6.5, "end": 12.0, "speaker_slot": 2},
            ],
        ),
        write_l0=False,
        sync_md=False,
    )
    return str(ev["event"]["id"])


@pytest.mark.parametrize("failing_hook", ["save_audio_moments", "sync_if_enabled"])
def test_p2_7_voice_fast_path_post_commit_oserror_still_persists_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_hook: str
) -> None:
    """An `OSError` in `save_audio_moments` or `sync_if_enabled` MUST NOT escape uncaught or
    skip `_save_voice_fast_path_state` after SQLite speaker reviews have already committed."""
    with closing(HubStore(tmp_path / f"hub_p2_7_{failing_hook}")) as store:
        ev_id = _seed_pending_fast_path_dialogue(store, sid=f"sid-{failing_hook}")
        sync_called = {"count": 0}

        if failing_hook == "save_audio_moments":
            def _boom_moments(*_a: Any, **_kw: Any) -> int:
                raise OSError("ENOSPC writing audio moments")

            def _ok_sync(*_a: Any, **_kw: Any) -> dict[str, Any]:
                sync_called["count"] += 1
                return {"ok": True}

            monkeypatch.setattr(voice_fast_path, "save_audio_moments", _boom_moments)
            monkeypatch.setattr(voice_fast_path, "sync_if_enabled", _ok_sync)
        else:
            def _boom_sync(*_a: Any, **_kw: Any) -> dict[str, Any]:
                sync_called["count"] += 1
                raise OSError("iCloud export directory unavailable")

            monkeypatch.setattr(voice_fast_path, "sync_if_enabled", _boom_sync)

        res = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": ev_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
                "audio_moments": [
                    {
                        "evidence_id": ev_id,
                        "headline": "语音快轨异常隔离加固",
                        "summary": "讨论加固语音快轨状态落盘逻辑。",
                        "verbatim_quote": "我们把语音快轨的状态落盘逻辑加固一下，避免磁盘抖动导致状态丢失。",
                    }
                ],
            },
        )
        assert res["ok"] is True
        assert res["status"] == "succeeded"
        assert res["clips_reviewed"] == 1
        assert sync_called["count"] == 1
        assert any(failing_hook in w for w in res.get("post_commit_warnings") or []), res
        if failing_hook == "sync_if_enabled":
            assert res["mobile_sync"]["ok"] is False

        state_path = store.data_dir / VOICE_FAST_PATH_STATE_FILENAME
        assert state_path.is_file(), "voice_fast_path_state.json MUST be persisted despite post-commit OSError"
        st = load_voice_fast_path_state(store.data_dir)
        assert st["last_status"] == "succeeded"
        assert st["last_clips_reviewed"] == 1
        assert st["consecutive_failures"] == 0


def test_p2_7_voice_fast_path_commit_oserror_records_io_error_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `OSError` escaping `_commit_voice_fast_path` before state save is caught cleanly and
    records `io_error` failure state instead of crashing with stale state."""
    with closing(HubStore(tmp_path / "hub_p2_7_commit_io")) as store:
        ev_id = _seed_pending_fast_path_dialogue(store, sid="sid-commit-io")

        def _boom_commit(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise OSError("disk full during commit")

        monkeypatch.setattr(voice_fast_path, "_commit_voice_fast_path", _boom_commit)
        res = run_voice_fast_path(
            store,
            force=True,
            runner_fn=lambda _b, _p: {
                "audio_attributions": [
                    {
                        "scene": "exchange",
                        "audience": "participants",
                        "verdict": "dialogue",
                        "evidence_id": ev_id,
                        "quote_turn": 1,
                        "reply_turn": 2,
                    }
                ],
            },
        )
        assert res["ok"] is False
        assert res["status"] == "io_error"
        st = load_voice_fast_path_state(store.data_dir)
        assert st["last_status"] == "io_error"
        assert st["consecutive_failures"] == 1
