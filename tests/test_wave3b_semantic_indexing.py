"""Wave 3B (C6) tests: bounded incremental semantic indexing, shift-left vector purges, and AutoDream post-hook."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from context_hub import dream_runner, semantic
from context_hub.atomic_io import atomic_write_json
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    RawEventIn,
    now_ms,
)
from context_hub.store import HubStore


def _make_vectors(count: int, dim: int = 4, val: float = 0.5) -> Any:
    np = pytest.importorskip("numpy")
    arr = np.full((count, dim), val, dtype=np.float32)
    if count > 0 and dim > 0:
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        arr = arr / norms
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
    valid_until: int | None = None,
    context: dict[str, Any] | None = None,
    episode_id: str | None = None,
    project: str = "proj-sem",
    connector: str = "test-sem",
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
        "provenance": {"connector": connector, "source_id": sid},
        "privacy": {"tier": privacy},
    }
    if valid_until is not None:
        payload["valid_until"] = valid_until
    if episode_id is not None:
        payload["episode_id"] = episode_id
    return store.ingest_event(RawEventIn.model_validate(payload), write_l0=False, sync_md=False)


def _approve_voice_assessment(
    store: HubStore,
    raw_id: str,
    verdict: str,
    *,
    verify_transcript: bool = False,
) -> None:
    if verify_transcript:
        store.verify_voice_transcript(raw_id, verified=True)
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET event_json=json_set(event_json,'$.context.speaker_assessment',?) WHERE id=?",
            (verdict, raw_id),
        )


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


def test_incremental_indexing_backlog_progress_and_idempotent_second_pass(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        base = now_ms() - 600_000
        raw_ids: list[str] = []
        for i in range(9):
            res = _seed_raw(
                store,
                f"backlog-{i}",
                title=f"Architecture note {i}",
                text=f"Detailed design note #{i} covering incremental SQLite WAL vector indexing.",
                t_start=base + i * 5000,
                episode_id=f"ep_b_{i // 3}",
            )
            raw_ids.append(str(res["event"]["id"]))

        mem_ids: list[str] = []
        for i in range(2):
            m = store.save_manual_memory(
                MemoryCurationIn(
                    title=f"Core preference {i}",
                    body=f"Always bound background semantic indexing pass #{i}.",
                    kind="preference",
                    project="proj-sem",
                    evidence_ids=[raw_ids[i]],
                ),
                sync_md=False,
            )
            mem_ids.append(str(m["id"]))

        embed_batches: list[list[str]] = []

        def _fake_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 32):
            embed_batches.append(list(texts))
            return _make_vectors(len(texts))

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_fake_embed),
        ):
            # Pass 1: total limit = 5 -> drains 2 memories first, then interleaves 1 episode (45%) + 2 raw (55%)
            r1 = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=5,
                time_budget_s=10.0,
                batch_size=2,
            )
            assert r1["status"] == "ok"
            assert r1["total_indexed"] == 5
            assert r1["indexed"] == {"memory": 2, "episode": 1, "raw": 2}
            assert r1["has_more"] is True
            assert r1["budget_exhausted"] is False
            assert all(len(b) <= 2 for b in embed_batches)

            # Pass 2: interleaves remaining 2 episodes + next 3 raw events
            embed_batches.clear()
            r2 = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=5,
                time_budget_s=10.0,
                batch_size=3,
            )
            assert r2["status"] == "ok"
            assert r2["total_indexed"] == 5
            assert r2["indexed"] == {"memory": 0, "episode": 2, "raw": 3}
            assert r2["has_more"] is True
            assert sum(len(b) for b in embed_batches) == 5

            # Pass 3: finishes remaining 4 raw events (proving zero starvation of older backlog)
            embed_batches.clear()
            r3 = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"),
                limit=10,
                time_budget_s=10.0,
                batch_size=3,
            )
            assert r3["status"] == "ok"
            assert r3["total_indexed"] == 4
            assert r3["indexed"] == {"memory": 0, "episode": 0, "raw": 4}
            assert r3["has_more"] is False

            # Pass 4: fully idempotent -> 0 embeddings computed AND 0 SQLite write transactions!
            embed_batches.clear()
            write_tx_count = 0
            orig_tx = store._tx

            def _counting_tx(write: bool = False, *, batch: bool = False):
                nonlocal write_tx_count
                if write:
                    write_tx_count += 1
                return orig_tx(write, batch=batch)

            with patch.object(store, "_tx", side_effect=_counting_tx):
                r4 = store.index_semantic_incremental(
                    kinds=("memory", "episode", "raw"),
                    limit=10,
                    time_budget_s=10.0,
                )
            assert r4["status"] == "ok"
            assert r4["total_indexed"] == 0
            assert r4["indexed"] == {"memory": 0, "episode": 0, "raw": 0}
            assert r4["has_more"] is False
            assert embed_batches == []
            assert write_tx_count == 0

            # Also verify `index_semantic(limit_per_kind=...)` makes forward progress instead of starving
            with store._tx(True) as conn:
                conn.execute("DELETE FROM semantic_vectors WHERE item_kind='raw'")
            p1 = store.index_semantic(kinds=("raw",), limit_per_kind=4, agent=True)
            p2 = store.index_semantic(kinds=("raw",), limit_per_kind=4, agent=True)
            p3 = store.index_semantic(kinds=("raw",), limit_per_kind=4, agent=True)
            p4 = store.index_semantic(kinds=("raw",), limit_per_kind=4, agent=True)
            assert p1["indexed"]["raw"] == 4 and p1["has_more"] is True
            assert p2["indexed"]["raw"] == 4 and p2["has_more"] is True
            assert p3["indexed"]["raw"] == 1 and p3["has_more"] is False
            assert p4["indexed"]["raw"] == 0 and p4["has_more"] is False
            assert len(_vector_ids(store, "raw")) == 9
    finally:
        store.close()


def test_incremental_time_budget_stops_and_resumes_without_reembedding(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        base = now_ms() - 300_000
        for i in range(8):
            _seed_raw(
                store,
                f"budget-{i}",
                title=f"Budget item {i}",
                text=f"Bounded time-budget payload number {i} for semantic indexing.",
                t_start=base + i * 2000,
                episode_id=f"ep_bud_{i}",
            )

        clock = [100.0]
        embedded_texts: list[str] = []

        def _fake_monotonic() -> float:
            return clock[0]

        def _slow_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 2):
            embedded_texts.extend(texts)
            clock[0] += 0.06
            return _make_vectors(len(texts))

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_slow_embed),
            patch("context_hub.store.time.monotonic", side_effect=_fake_monotonic),
        ):
            # Zero budget with pending items -> immediate stop without embedding
            r0 = store.index_semantic_incremental(
                kinds=("raw",), limit=20, time_budget_s=0.0, batch_size=2
            )
            assert r0["total_indexed"] == 0
            assert r0["budget_exhausted"] is True
            assert r0["has_more"] is True
            assert embedded_texts == []

            # 0.10s budget with 0.06s per 2-item batch -> runs 2 chunks (4 items), stops cleanly
            r1 = store.index_semantic_incremental(
                kinds=("raw",), limit=20, time_budget_s=0.10, batch_size=2
            )
            assert r1["status"] == "ok"
            assert r1["total_indexed"] == 4
            assert r1["budget_exhausted"] is True
            assert r1["has_more"] is True
            assert len(embedded_texts) == 4

            # Second run with generous budget finishes remaining 4 items with ZERO duplicates
            r2 = store.index_semantic_incremental(
                kinds=("raw",), limit=20, time_budget_s=5.0, batch_size=2
            )
            assert r2["status"] == "ok"
            assert r2["total_indexed"] == 4
            assert r2["budget_exhausted"] is False
            assert r2["has_more"] is False
            assert len(embedded_texts) == 8
            assert len(set(embedded_texts)) == 8

            # Zero budget when already caught up -> NOT exhausted, no work remaining
            r3 = store.index_semantic_incremental(
                kinds=("raw",), limit=20, time_budget_s=0.0, batch_size=2
            )
            assert r3["total_indexed"] == 0
            assert r3["budget_exhausted"] is False
            assert r3["has_more"] is False
    finally:
        store.close()


def test_strict_eligibility_excludes_private_redacted_deleted_expired_vault_and_unapproved_voice(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()
        # 1. Eligible shareable text event + memory
        r_ok = _seed_raw(
            store,
            "ok-text",
            title="Shareable architecture",
            text="ALLOWED_SHAREABLE_SIGNAL about SQLite vector indexing.",
            t_start=now - 120_000,
            episode_id="ep_ok",
        )
        rid_ok = str(r_ok["event"]["id"])
        mem_ok = store.save_manual_memory(
            MemoryCurationIn(
                title="Shareable memory",
                body="ALLOWED_MEMORY_SIGNAL confirmed from shareable note.",
                kind="fact",
                project="proj-sem",
                evidence_ids=[rid_ok],
            ),
            sync_md=False,
        )

        # 2. Eligible human-verified personal_note voice event (approved on Hub after ingest)
        r_voice_ok = _seed_raw(
            store,
            "ok-voice",
            source="voice",
            kind="transcript_segment",
            title="Voice memo",
            text="Note to self: ALLOWED_VOICE_SIGNAL I prefer running local quantized embeddings after Dream.",
            t_start=now - 110_000,
            context={"capture_mode": "always_on"},
            episode_id="ep_voice_ok",
        )
        rid_voice_ok = str(r_voice_ok["event"]["id"])
        _approve_voice_assessment(store, rid_voice_ok, "personal_note", verify_transcript=True)

        # 3. INELIGIBLE: local_only raw + episode
        r_local = _seed_raw(
            store,
            "bad-local",
            title="Local secret",
            text="FORBIDDEN_LOCAL_ONLY_MARKER private diary.",
            privacy="local_only",
            t_start=now - 105_000,
            episode_id="ep_local",
        )
        rid_local = str(r_local["event"]["id"])

        # 4. INELIGIBLE: redacted raw + episode + memory citing redacted evidence
        r_redacted = _seed_raw(
            store,
            "bad-redacted",
            title="Redacted notice",
            text="FORBIDDEN_REDACTED_MARKER masked banking summary.",
            privacy="redacted",
            t_start=now - 104_000,
            episode_id="ep_redacted",
        )
        rid_redacted = str(r_redacted["event"]["id"])
        mem_redacted = store.save_manual_memory(
            MemoryCurationIn(
                title="Redacted-backed memory",
                body="FORBIDDEN_REDACTED_MEMORY derived from redacted source.",
                kind="fact",
                project="proj-sem",
                evidence_ids=[rid_redacted],
            ),
            allow_local_only=True,
            sync_md=False,
        )

        # 5. INELIGIBLE: soft-deleted raw event
        r_deleted = _seed_raw(
            store,
            "bad-deleted",
            title="Deleted note",
            text="FORBIDDEN_DELETED_MARKER removed by user.",
            t_start=now - 103_000,
            episode_id="ep_deleted",
        )
        rid_deleted = str(r_deleted["event"]["id"])
        store.delete_raw(rid_deleted)

        # 6. INELIGIBLE: expired valid_until shareable raw event
        r_expired = _seed_raw(
            store,
            "bad-expired",
            title="Expired calendar slot",
            text="FORBIDDEN_EXPIRED_MARKER past validity window.",
            t_start=now - 102_000,
            valid_until=now - 5_000,
            episode_id="ep_expired",
        )
        rid_expired = str(r_expired["event"]["id"])

        # 7. INELIGIBLE: vault namespace
        r_vault = _seed_raw(
            store,
            "bad-vault",
            source="vault.fields",
            kind="field",
            title="Vault secret",
            text="FORBIDDEN_VAULT_MARKER secret field.",
            privacy="shareable",
            t_start=now - 101_000,
            episode_id="ep_vault",
        )
        rid_vault = str(r_vault["event"]["id"])

        # 8. INELIGIBLE: unapproved always-on voice (unreviewed / ambient_media / uncertain)
        r_voice_unrev = _seed_raw(
            store,
            "bad-voice-unrev",
            source="voice",
            kind="transcript_segment",
            title="Unreviewed voice",
            text="FORBIDDEN_VOICE_UNREVIEWED_MARKER raw ambient clip.",
            t_start=now - 100_000,
            context={"capture_mode": "always_on"},
            episode_id="ep_voice_unrev",
        )
        r_voice_amb = _seed_raw(
            store,
            "bad-voice-amb",
            source="voice",
            kind="transcript_segment",
            title="Ambient TV",
            text="FORBIDDEN_VOICE_AMBIENT_MARKER background broadcast.",
            t_start=now - 99_000,
            context={"capture_mode": "always_on"},
            episode_id="ep_voice_amb",
        )
        _approve_voice_assessment(store, str(r_voice_amb["event"]["id"]), "ambient_media")
        r_voice_unc = _seed_raw(
            store,
            "bad-voice-unc",
            source="voice",
            kind="transcript_segment",
            title="Uncertain voice",
            text="FORBIDDEN_VOICE_UNCERTAIN_MARKER unclear speaker.",
            t_start=now - 98_000,
            context={"capture_mode": "always_on"},
            episode_id="ep_voice_unc",
        )
        _approve_voice_assessment(store, str(r_voice_unc["event"]["id"]), "uncertain")

        # 8b. INELIGIBLE: mixed episode containing a shareable turn + a redacted turn
        _seed_raw(
            store,
            "mixed-share",
            title="Mixed episode",
            text="Mixed episode shareable turn.",
            t_start=now - 97_000,
            episode_id="ep_mixed_redacted",
        )
        _seed_raw(
            store,
            "mixed-redacted",
            title="Mixed episode",
            text="FORBIDDEN_MIXED_REDACTED_MARKER redacted turn inside mixed episode.",
            privacy="redacted",
            t_start=now - 96_000,
            episode_id="ep_mixed_redacted",
        )

        # 9. INELIGIBLE: low-signal triaged episode
        r_noise = _seed_raw(
            store,
            "noise-win",
            source="window",
            kind="window_focus",
            title="Finder",
            text="Finder",
            t_start=now - 3_600_000,
            episode_id="ep_noise",
        )
        store.triage_low_signal_episodes(min_age_minutes=15)

        seen_texts: list[str] = []

        def _guard_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 32):
            seen_texts.extend(texts)
            joined = "\n".join(texts)
            assert "FORBIDDEN_" not in joined, f"Ineligible text leaked to embedder: {joined}"
            return _make_vectors(len(texts))

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_guard_embed),
        ):
            res = store.index_semantic(
                kinds=("memory", "episode", "episode_chunk", "raw"),
                agent=True,
            )
            assert res["status"] == "ok"

            raw_vecs = {iid for _, iid in _vector_ids(store, "raw")}
            ep_vecs = {iid for _, iid in _vector_ids(store, "episode")}
            mem_vecs = {iid for _, iid in _vector_ids(store, "memory")}

            assert rid_ok in raw_vecs
            assert rid_voice_ok in raw_vecs
            for forbidden_rid in (
                rid_local,
                rid_redacted,
                rid_deleted,
                rid_expired,
                rid_vault,
                str(r_voice_unrev["event"]["id"]),
                str(r_voice_amb["event"]["id"]),
                str(r_voice_unc["event"]["id"]),
            ):
                assert forbidden_rid not in raw_vecs

            assert "ep_ok" in ep_vecs
            assert "ep_voice_ok" in ep_vecs
            for forbidden_ep in (
                "ep_local",
                "ep_redacted",
                "ep_deleted",
                "ep_expired",
                "ep_vault",
                "ep_voice_unrev",
                "ep_voice_amb",
                "ep_voice_unc",
                "ep_mixed_redacted",
                "ep_noise",
            ):
                assert forbidden_ep not in ep_vecs
            assert r_noise["episode_id"] not in ep_vecs

            assert mem_ok["id"] in mem_vecs
            assert mem_redacted["id"] not in mem_vecs

            # Inject stale/forbidden vectors directly and confirm incremental purge removes them all
            blob = _make_vectors(1)[0].tobytes()
            with store._tx(True) as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO semantic_vectors VALUES (?,?,?,?,?,?,?)",
                    [
                        ("raw", rid_expired, semantic.DEFAULT_EMBED_MODEL, 4, "h1", blob, now),
                        ("raw", rid_redacted, semantic.DEFAULT_EMBED_MODEL, 4, "h2", blob, now),
                        (
                            "raw",
                            str(r_voice_unrev["event"]["id"]),
                            semantic.DEFAULT_EMBED_MODEL,
                            4,
                            "h3",
                            blob,
                            now,
                        ),
                        ("memory", mem_redacted["id"], semantic.DEFAULT_EMBED_MODEL, 4, "h4", blob, now),
                    ],
                )
            r_clean = store.index_semantic_incremental(
                kinds=("memory", "episode", "raw"), limit=10, time_budget_s=5.0
            )
            assert r_clean["purged"] == 4
            assert r_clean["total_indexed"] == 0
            assert rid_expired not in {iid for _, iid in _vector_ids(store, "raw")}
            assert rid_redacted not in {iid for _, iid in _vector_ids(store, "raw")}
            assert mem_redacted["id"] not in {iid for _, iid in _vector_ids(store, "memory")}
    finally:
        store.close()


def test_shift_left_immediate_vector_purge_on_privacy_downgrade_redact_delete_and_voice_revoke(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    reader = HubStore(tmp_path)
    try:
        now = now_ms()
        # Episode with SQL wildcard `_` + sibling to prove wildcard-safe prefix range purge
        r_a = _seed_raw(
            store,
            "purge-a",
            title="Alpha note",
            text="Alpha architecture rationale for local_only downgrade test.",
            t_start=now - 100_000,
            episode_id="ep_a_1",
        )
        rid_a = str(r_a["event"]["id"])
        _seed_raw(
            store,
            "purge-sibling",
            title="Sibling note",
            text="Sibling episode must survive wildcard purge.",
            t_start=now - 99_000,
            episode_id="ep_ax1",
        )
        r_b = _seed_raw(
            store,
            "purge-b",
            title="Beta note",
            text="Beta billing workflow for redacted downgrade test.",
            t_start=now - 98_000,
            episode_id="ep_beta",
        )
        rid_b = str(r_b["event"]["id"])
        r_c = _seed_raw(
            store,
            "purge-c",
            title="Gamma note",
            text="Gamma draft for soft-delete purge test.",
            t_start=now - 97_000,
            episode_id="ep_gamma",
        )
        rid_c = str(r_c["event"]["id"])
        r_voice = _seed_raw(
            store,
            "purge-voice",
            source="voice",
            kind="transcript_segment",
            title="Verified voice note",
            text="Note to self: I decided to enforce strict local vector purges on voice revocation.",
            t_start=now - 96_000,
            context={"capture_mode": "always_on"},
            episode_id="ep_voice_rev",
        )
        rid_voice = str(r_voice["event"]["id"])
        _approve_voice_assessment(store, rid_voice, "personal_note", verify_transcript=True)

        cur = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="owner",
                memories=[
                    MemoryCurationIn(
                        title="Mem A",
                        body="Derived from Alpha note.",
                        kind="fact",
                        project="proj-sem",
                        evidence_ids=[rid_a],
                    ),
                    MemoryCurationIn(
                        title="Mem B",
                        body="Derived from Beta note.",
                        kind="fact",
                        project="proj-sem",
                        evidence_ids=[rid_b],
                    ),
                    MemoryCurationIn(
                        title="Mem C",
                        body="Derived from Gamma note.",
                        kind="fact",
                        project="proj-sem",
                        evidence_ids=[rid_c],
                    ),
                ],
                decisions=[
                    DecisionCurationIn(
                        project="proj-sem",
                        topic="Alpha topic",
                        statement="Use Alpha.",
                        evidence_ids=[rid_a],
                    ),
                    DecisionCurationIn(
                        project="proj-sem",
                        topic="Beta topic",
                        statement="Use Beta.",
                        evidence_ids=[rid_b],
                    ),
                ],
            ),
            sync_md=False,
        )
        mem_a, mem_b, mem_c = cur["committed"]["memories"]
        dec_a, dec_b = cur["committed"]["decisions"]

        def _fake_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 32):
            return _make_vectors(len(texts))

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_fake_embed),
        ):
            store.index_semantic(
                kinds=("raw", "episode", "episode_chunk", "memory"),
                agent=True,
            )

        # Also seed decision vectors to verify decision privacy/supersede purges
        blob = _make_vectors(1)[0].tobytes()
        with store._tx(True) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO semantic_vectors VALUES (?,?,?,?,?,?,?)",
                [
                    ("decision", dec_a, semantic.DEFAULT_EMBED_MODEL, 4, "da", blob, now),
                    ("decision", dec_b, semantic.DEFAULT_EMBED_MODEL, 4, "db", blob, now),
                ],
            )

        # Warm reader store's in-memory matrix cache before mutations
        with reader._tx(False) as conn:
            warm_ids, _ = reader._load_semantic_matrix(conn, "raw", semantic.DEFAULT_EMBED_MODEL)
        assert rid_a in warm_ids and rid_b in warm_ids and rid_c in warm_ids and rid_voice in warm_ids

        # 1. Downgrade rid_a -> local_only: purges raw, episode, episode_chunk, memory, decision; keeps sibling!
        store.update_raw_privacy(rid_a, "local_only")
        vecs = _vector_ids(store)
        assert ("raw", rid_a) not in vecs
        assert ("episode", "ep_a_1") not in vecs
        assert not any(k == "episode_chunk" and i.startswith("ep_a_1::") for k, i in vecs)
        assert ("memory", mem_a) not in vecs
        assert ("decision", dec_a) not in vecs
        assert ("episode", "ep_ax1") in vecs
        assert any(k == "episode_chunk" and i.startswith("ep_ax1::") for k, i in vecs)

        # 2. Downgrade rid_b -> redacted: IMMEDIATELY purges raw, episode, episode_chunk, memory, decision!
        store.update_raw_privacy(rid_b, "redacted")
        vecs = _vector_ids(store)
        assert ("raw", rid_b) not in vecs
        assert ("episode", "ep_beta") not in vecs
        assert not any(k == "episode_chunk" and i.startswith("ep_beta::") for k, i in vecs)
        assert ("memory", mem_b) not in vecs
        assert ("decision", dec_b) not in vecs

        # 3. Soft-delete rid_c: IMMEDIATELY purges raw, episode, episode_chunk, memory!
        store.delete_raw(rid_c)
        vecs = _vector_ids(store)
        assert ("raw", rid_c) not in vecs
        assert ("episode", "ep_gamma") not in vecs
        assert not any(k == "episode_chunk" and i.startswith("ep_gamma::") for k, i in vecs)
        assert ("memory", mem_c) not in vecs

        # 4. Revoke voice verification (verified=False, NO text edit): IMMEDIATELY purges raw & episode vectors!
        store.verify_voice_transcript(rid_voice, verified=False)
        vecs = _vector_ids(store)
        assert ("raw", rid_voice) not in vecs
        assert ("episode", "ep_voice_rev") not in vecs
        assert not any(k == "episode_chunk" and i.startswith("ep_voice_rev::") for k, i in vecs)

        # 5. Cross-instance/cross-process matrix cache immediately reflects all purges!
        with reader._tx(False) as conn:
            fresh_ids, _ = reader._load_semantic_matrix(conn, "raw", semantic.DEFAULT_EMBED_MODEL)
        assert rid_a not in fresh_ids
        assert rid_b not in fresh_ids
        assert rid_c not in fresh_ids
        assert rid_voice not in fresh_ids

        # 6. Superseding a decision immediately purges the superseded decision's vector
        r_d = _seed_raw(
            store,
            "dec-sup",
            title="Decision evidence",
            text="Decision superseding verification note.",
            t_start=now - 50_000,
            episode_id="ep_dec_sup",
        )
        rid_d = str(r_d["event"]["id"])
        cur_d = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="owner",
                decisions=[
                    DecisionCurationIn(
                        project="proj-sem",
                        topic="Cache engine",
                        statement="Use v1 cache.",
                        evidence_ids=[rid_d],
                    )
                ],
            ),
            sync_md=False,
        )
        old_dec_id = cur_d["committed"]["decisions"][0]
        with store._tx(True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO semantic_vectors VALUES (?,?,?,?,?,?,?)",
                ("decision", old_dec_id, semantic.DEFAULT_EMBED_MODEL, 4, "olddec", blob, now),
            )
        store.correct_decision(
            old_dec_id,
            statement="Use v2 cache.",
            evidence_ids=[rid_d],
        )
        assert ("decision", old_dec_id) not in _vector_ids(store, "decision")
    finally:
        reader.close()
        store.close()


def test_concurrent_write_and_privacy_downgrade_during_embedding_no_lock_no_leak(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()
        rid_keep = str(
            _seed_raw(
                store,
                "conc-keep",
                title="Keep me",
                text="Stable shareable note kept throughout embedding.",
                t_start=now - 30_000,
                episode_id="ep_conc_keep",
            )["event"]["id"]
        )
        rid_redact = str(
            _seed_raw(
                store,
                "conc-redact",
                title="Redact mid-flight",
                text="Note downgraded to redacted during ONNX embedding.",
                t_start=now - 29_000,
                episode_id="ep_conc_redact",
            )["event"]["id"]
        )
        rid_del = str(
            _seed_raw(
                store,
                "conc-del",
                title="Delete mid-flight",
                text="Note deleted during ONNX embedding.",
                t_start=now - 28_000,
                episode_id="ep_conc_del",
            )["event"]["id"]
        )

        concurrent_ingested: list[str] = []

        def _embed_with_concurrent_mutations(
            texts: list[str], *, model_name: str = "fake", batch_size: int = 32
        ):
            # Must NOT deadlock or hit SQLite busy/locked because embedding runs outside write tx!
            if not concurrent_ingested:
                new_ev = _seed_raw(
                    store,
                    "conc-new-writer",
                    title="Concurrent collector write",
                    text="Ingested while embedding was running outside SQLite write lock.",
                    t_start=now - 10_000,
                    episode_id="ep_conc_new",
                )
                concurrent_ingested.append(str(new_ev["event"]["id"]))
                store.update_raw_privacy(rid_redact, "redacted")
                store.delete_raw(rid_del)
            return _make_vectors(len(texts))

        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_embed_with_concurrent_mutations),
        ):
            res = store.index_semantic_incremental(
                kinds=("raw",), limit=10, time_budget_s=10.0, batch_size=10
            )
            assert res["status"] == "ok"
            assert res["indexed"]["raw"] == 1
            assert len(concurrent_ingested) == 1
            raw_vecs = {iid for _, iid in _vector_ids(store, "raw")}
            assert raw_vecs == {rid_keep}
    finally:
        store.close()


def test_graceful_noop_when_embedder_unavailable_or_fails_at_runtime(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        rid = str(
            _seed_raw(
                store,
                "unavail-1",
                title="Offline test",
                text="QuantumFallbackToken searchable via BM25 even without ONNX embedder.",
                episode_id="ep_unavail",
            )["event"]["id"]
        )

        # 1. Optional deps absent (`semantic_available() == False`)
        with patch("context_hub.semantic.semantic_available", return_value=False):
            r_full = store.index_semantic(kinds=("memory", "episode", "raw"))
            r_inc = store.index_semantic_incremental(limit=10, time_budget_s=5.0)
            assert r_full["status"] == "unavailable"
            assert r_inc["status"] == "unavailable"
            assert r_inc["total_indexed"] == 0
            assert not _vector_ids(store)

        # 2. Deps installed, but ONNX model fails at runtime (e.g. offline download failure)
        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch(
                "context_hub.semantic.embed_texts_direct",
                side_effect=RuntimeError("offline: cannot download ONNX model"),
            ),
        ):
            r_err = store.index_semantic_incremental(limit=10, time_budget_s=5.0)
            assert r_err["status"] == "unavailable"
            assert r_err["reason"] == "embedder_error"
            assert r_err["total_indexed"] == 0

            # Seed a pre-existing vector row and prove search_context still fails open to BM25!
            blob = _make_vectors(1)[0].tobytes()
            with store._tx(True) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO semantic_vectors VALUES (?,?,?,?,?,?,?)",
                    ("raw", rid, semantic.DEFAULT_EMBED_MODEL, 4, "h", blob, now_ms()),
                )
            search_res = store.search_context("QuantumFallbackToken", use_semantic=True, agent=True)
            assert any(r["id"] == rid for r in search_res["raw_matches"])

        # 3. Read-only store returns skipped_read_only cleanly
        ro = HubStore(tmp_path, read_only=True)
        try:
            with patch("context_hub.semantic.semantic_available", return_value=True):
                r_ro = ro.index_semantic_incremental(limit=10, time_budget_s=5.0)
            assert r_ro["status"] == "skipped_read_only"
            assert r_ro["total_indexed"] == 0
        finally:
            ro.close()
    finally:
        store.close()


def test_autodream_post_hook_populates_vectors_and_fails_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()
        # Seed shareable, local_only, and redacted events in isolated episodes
        ev_share = _seed_raw(
            store,
            "dream-share",
            title="AutoDream semantic indexing",
            text="Decided to trigger bounded incremental semantic indexing right after AutoDream finishes.",
            t_start=now - 1_800_000,
            project="raw-memory",
            episode_id="ep_dream_share",
        )
        ev_priv = _seed_raw(
            store,
            "dream-priv",
            title="Private note",
            text="DREAM_LOCAL_ONLY_SECRET must never enter semantic_vectors.",
            privacy="local_only",
            t_start=now - 1_700_000,
            project="raw-memory",
            episode_id="ep_dream_priv",
        )
        ev_red = _seed_raw(
            store,
            "dream-red",
            title="Redacted note",
            text="DREAM_REDACTED_SECRET must never enter semantic_vectors.",
            privacy="redacted",
            t_start=now - 1_600_000,
            project="raw-memory",
            episode_id="ep_dream_red",
        )
        ev_id = str(ev_share["event"]["id"])
        ep_id = str(ev_share["episode_id"])

        dream_runner.save_dream_config(
            tmp_path,
            {
                "enabled": True,
                "runner_mode": "openai_compat",
                "openai_compat": {
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "local-test-model",
                    "api_key_env": "",
                },
            },
        )

        fake_payload = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "Adopted post-Dream bounded semantic indexing.",
                                "episodes": [
                                    {
                                        "episode_id": ep_id,
                                        "title": "Post-Dream semantic indexing",
                                        "summary": "Wired bounded incremental semantic indexing into AutoDream.",
                                        "overview": "Ensures semantic_vectors stays populated safely in production.",
                                        "project": "raw-memory",
                                    }
                                ],
                                "decisions": [],
                                "memories": [
                                    {
                                        "kind": "workflow",
                                        "title": "Run bounded semantic indexing after AutoDream",
                                        "body": "Always run incremental shareable-only semantic indexing after AutoDream commits.",
                                        "project": "raw-memory",
                                        "scope": "project",
                                        "evidence_ids": [ev_id],
                                    }
                                ],
                            },
                            ensure_ascii=False,
                        )
                    }
                }
            ]
        }

        class _FakeResp:
            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(fake_payload, ensure_ascii=False).encode("utf-8")

        monkeypatch.setattr(
            "context_hub.dream_runner._open_model_request",
            lambda req, timeout=None: _FakeResp(),
        )

        def _guard_embed(texts: list[str], *, model_name: str = "fake", batch_size: int = 32):
            joined = "\n".join(texts)
            assert "DREAM_LOCAL_ONLY_SECRET" not in joined
            assert "DREAM_REDACTED_SECRET" not in joined
            return _make_vectors(len(texts))

        # 1. dry_run MUST NOT populate semantic_vectors
        with (
            patch("context_hub.semantic.semantic_available", return_value=True),
            patch("context_hub.semantic.embed_texts_direct", side_effect=_guard_embed),
        ):
            dry = dream_runner.run_daily_dream(store, trigger="manual", dry_run=True)
            assert dry["status"] == "dry_run"
            assert not _vector_ids(store)

            # 2. Real AutoDream run populates memory + episode + raw vectors automatically!
            res = dream_runner.run_daily_dream(store, trigger="manual", force=True)
            assert res["ok"] is True
            assert res["status"] == "succeeded"
            sem_info = res["semantic_index"]
            assert sem_info["status"] == "ok"
            assert sem_info["indexed"]["memory"] >= 1
            assert sem_info["indexed"]["episode"] >= 1
            assert sem_info["indexed"]["raw"] >= 1
            raw_vecs = {iid for _, iid in _vector_ids(store, "raw")}
            assert ev_id in raw_vecs
            assert str(ev_priv["event"]["id"]) not in raw_vecs
            assert str(ev_red["event"]["id"]) not in raw_vecs

            # 3. Quiet skipped_empty run still indexes unindexed historical shareable items
            with store._tx(True) as conn:
                conn.execute("UPDATE episodes SET status='curated' WHERE id='ep_dream_red'")
            ev_hist = _seed_raw(
                store,
                "dream-hist-old",
                title="Historical note",
                text="Older shareable note from 10 days ago awaiting incremental semantic indexing.",
                t_start=now - 10 * 86_400_000,
                project="raw-memory",
                episode_id="ep_dream_hist",
            )
            res_empty = dream_runner.run_daily_dream(store, trigger="manual", force=False)
            assert res_empty["ok"] is True
            assert res_empty["status"] == "skipped_empty"
            assert res_empty["semantic_index"]["status"] == "ok"
            assert str(ev_hist["event"]["id"]) in {iid for _, iid in _vector_ids(store, "raw")}

        # 4. Post-Dream hook is strictly fail-open if embedder raises an unexpected exception
        _seed_raw(
            store,
            "dream-failopen",
            title="Fail-open check",
            text="Verify AutoDream succeeds even when semantic indexing raises.",
            t_start=now - 900_000,
            project="raw-memory",
            episode_id="ep_failopen",
        )
        fake_payload_2 = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "summary": "Curated fail-open episode.",
                                "episodes": [
                                    {
                                        "episode_id": "ep_failopen",
                                        "title": "Fail-open episode",
                                        "summary": "Curated despite embedder error.",
                                    }
                                ],
                                "decisions": [],
                                "memories": [],
                            }
                        )
                    }
                }
            ]
        }

        class _FakeResp2:
            def __enter__(self) -> _FakeResp2:
                return self

            def __exit__(self, *_a: Any) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(fake_payload_2).encode("utf-8")

        monkeypatch.setattr(
            "context_hub.dream_runner._open_model_request",
            lambda req, timeout=None: _FakeResp2(),
        )
        with patch.object(
            store,
            "index_semantic_incremental",
            side_effect=RuntimeError("simulated embedder crash"),
        ):
            res_failopen = dream_runner.run_daily_dream(store, trigger="manual", force=True)
            assert res_failopen["ok"] is True
            assert res_failopen["status"] == "succeeded"
            assert res_failopen["run"]["status"] == "succeeded"
            assert res_failopen["semantic_index"]["status"] == "error"

        # 5. Privacy pause skips post-Dream semantic indexing cleanly
        atomic_write_json(tmp_path / "privacy_pause.json", {"paused": True})
        paused_sem = dream_runner._run_post_dream_semantic_index(store)
        assert paused_sem["status"] == "skipped_paused"
        assert paused_sem["total_indexed"] == 0
    finally:
        store.close()


@pytest.mark.skipif(not semantic.semantic_available(), reason="fastembed semantic extra not installed")
def test_real_local_onnx_incremental_index_semantic_recall_and_immediate_purge(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    try:
        r_hobby = _seed_raw(
            store,
            "onnx-hobby",
            title="Evening unwind routine",
            text="I love watercolor painting and listening to vinyl jazz records after sunset.",
            episode_id="ep_onnx_hobby",
        )
        _seed_raw(
            store,
            "onnx-docker",
            title="Docker networking",
            text="Expose port 5432 inside the docker compose bridge network for Postgres.",
            episode_id="ep_onnx_docker",
        )
        rid_hobby = str(r_hobby["event"]["id"])

        # Pure BM25 misses zero-overlap semantic query
        bm25 = store.search_context(
            "What relaxing creative hobbies should I do tonight?",
            use_semantic=False,
            agent=True,
        )
        assert not bm25["raw_matches"]

        # Bounded incremental indexing populates real local ONNX embeddings (0 cloud API keys)
        res = store.index_semantic_incremental(
            kinds=("memory", "episode", "raw"),
            limit=16,
            time_budget_s=15.0,
        )
        assert res["status"] == "ok"
        assert res["indexed"]["raw"] == 2
        assert res["indexed"]["episode"] == 2

        # Second incremental call is a zero-work idempotent no-op
        res2 = store.index_semantic_incremental(
            kinds=("memory", "episode", "raw"),
            limit=16,
            time_budget_s=15.0,
        )
        assert res2["total_indexed"] == 0

        # Real semantic RRF lifts zero-keyword-overlap query to #1
        hybrid = store.search_context(
            "What relaxing creative hobbies should I do tonight?",
            use_semantic=True,
            agent=True,
        )
        assert hybrid["raw_matches"]
        assert hybrid["raw_matches"][0]["id"] == rid_hobby

        # Downgrading to redacted IMMEDIATELY purges raw + episode vectors and removes semantic hit
        store.update_raw_privacy(rid_hobby, "redacted")
        vecs = _vector_ids(store)
        assert ("raw", rid_hobby) not in vecs
        assert ("episode", "ep_onnx_hobby") not in vecs
        after = store.search_context(
            "What relaxing creative hobbies should I do tonight?",
            use_semantic=True,
            agent=True,
        )
        assert all(r["id"] != rid_hobby for r in after["raw_matches"])
    finally:
        store.close()

