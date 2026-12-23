"""Tests for Phase 4 (REC-308): 100% file-authoritative L0 privacy ledger & slim L1 index."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_hub import cli
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def _make_event(
    source_id: str,
    text: str,
    *,
    title: str = "Note",
    project: str = "alpha",
    tier: str = "shareable",
) -> RawEventIn:
    return RawEventIn(
        source="notes.manual",
        kind="note",
        t_start=now_ms(),
        actor="self",
        project=project,
        content={"title": title, "text": text},
        provenance={"connector": "test", "source_id": source_id},
        privacy={"tier": tier},
    )


def test_l0_privacy_override_survives_full_sqlite_wipe_and_rebuild(tmp_path: Path):
    """Downgrading/changing privacy tier persists in raw/_privacy_overrides.jsonl and replays on wipe+rebuild."""
    hub_dir = tmp_path / "hub_l0"
    store = HubStore(hub_dir)
    try:
        ev_private = store.ingest_event(
            _make_event("p4-priv", "Sensitive diary note TOP_SECRET_PHRASE_401.", title="Diary")
        )["event"]["id"]
        ev_redacted = store.ingest_event(
            _make_event("p4-red", "Partially redacted technical note.", title="Redacted")
        )["event"]["id"]
        ev_share = store.ingest_event(
            _make_event("p4-share", "Public engineering note.", title="Public")
        )["event"]["id"]

        # Downgrade ev_private -> local_only (locked), ev_redacted -> redacted
        store.update_raw_privacy(ev_private, "local_only", lock=True)
        store.update_raw_privacy(ev_redacted, "redacted")

        overrides_path = hub_dir / "raw" / "_privacy_overrides.jsonl"
        assert overrides_path.is_file()
        assert (overrides_path.stat().st_mode & 0o777) == 0o600
        parsed_overrides = store.raw_log.privacy_overrides()
        assert parsed_overrides[ev_private]["tier"] == "local_only"
        assert parsed_overrides[ev_private]["lock"] is True
        assert parsed_overrides[ev_redacted]["tier"] == "redacted"
    finally:
        store.close()

    # Completely delete disposable L1 SQLite database and sidecars!
    for suffix in ("", "-wal", "-shm"):
        p = hub_dir / f"hub.sqlite3{suffix}"
        if p.exists():
            p.unlink()

    rebuilt = HubStore(hub_dir)
    try:
        res = rebuilt.rebuild_from_l0()
        assert res["restored_raw_events"] == 3
        assert res["replayed_privacy_overrides"] == 2

        # Owner sees exact tiers & lock restored
        priv_rec = rebuilt.get_raw(ev_private, agent=False)
        assert priv_rec["privacy"]["tier"] == "local_only"
        assert priv_rec["privacy"].get("locked") is True
        assert rebuilt.get_raw(ev_redacted, agent=False)["privacy"]["tier"] == "redacted"
        assert rebuilt.get_raw(ev_share, agent=False)["privacy"]["tier"] == "shareable"

        # Agent mode sees ZERO trace of downgraded local_only record!
        with pytest.raises(HubStoreError):
            rebuilt.get_raw(ev_private, agent=True)
        agent_hits = rebuilt.list_raw(q="TOP_SECRET_PHRASE_401", agent=True)
        assert agent_hits == []
        assert len(rebuilt.list_raw(agent=True)) == 2
    finally:
        rebuilt.close()


def test_batch_write_rollback_never_appends_privacy_override(tmp_path: Path):
    hub_dir = tmp_path / "hub_rb"
    store = HubStore(hub_dir)
    try:
        ev_id = store.ingest_event(
            _make_event("p4-rb", "Rollback test content.", title="Rollback")
        )["event"]["id"]

        with pytest.raises(RuntimeError, match="boom"), store.batch_write():
            store.update_raw_privacy(ev_id, "local_only", lock=True)
            raise RuntimeError("boom")

        assert store.get_raw(ev_id, agent=False)["privacy"]["tier"] == "shareable"
        overrides_path = hub_dir / "raw" / "_privacy_overrides.jsonl"
        assert not overrides_path.exists()
        assert store.raw_log.privacy_overrides() == {}
    finally:
        store.close()


def test_corrupt_and_symlinked_privacy_overrides_fail_closed(tmp_path: Path):
    hub_dir = tmp_path / "hub_fail"
    store = HubStore(hub_dir)
    try:
        store.ingest_event(_make_event("p4-corrupt", "Valid event.", title="Valid"))
        ov_path = hub_dir / "raw" / "_privacy_overrides.jsonl"

        # 1. Corrupt JSON fails closed on privacy_overrides() & rebuild_from_l0()
        ov_path.write_text("{not-valid-json\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid JSON"):
            store.raw_log.privacy_overrides()
        with pytest.raises(ValueError, match="Invalid JSON"):
            store.rebuild_from_l0()

        # 2. Invalid tier fails closed
        ov_path.write_text('{"id":"ev_1","tier":"public","updated_at":123}\n', encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid privacy tier"):
            store.raw_log.privacy_overrides()

        # 3. Symlinked _privacy_overrides.jsonl fails closed on read and write
        outside = tmp_path / "outside.jsonl"
        outside.write_text("", encoding="utf-8")
        ov_path.unlink()
        ov_path.symlink_to(outside)
        with pytest.raises(ValueError, match="Symlinked"):
            store.raw_log.privacy_overrides()
        with pytest.raises(ValueError, match="Symlinked"):
            store.raw_log.record_privacy_override("ev_1", "local_only", now_ms())
    finally:
        store.close()


def test_compact_l1_index_shrinks_db_preserves_blobs_deep_search_privacy_and_cli(
    tmp_path: Path, capsys
):
    hub_dir = tmp_path / "hub_slim"
    store = HubStore(hub_dir)
    try:
        # Ingest multiple medium-large (2,500 chars: between 1024 and 4096 INLINE_BODY_LIMIT)
        # shareable events plus a local_only large event to verify tiering, deep FTS search,
        # privacy isolation, raw entity_edges slimming, and disk reclamation.
        deep_needle = "UNIQUE_DEEP_OFFSET_NEEDLE_7791"
        private_needle = "PRIVATE_LOCAL_ONLY_NEEDLE_9923"
        long_bodies: dict[str, str] = {}
        for i in range(12):
            prefix = f"Intro section {i} " + ("alpha beta gamma " * 90)
            body = (f"{prefix} {deep_needle}_{i} " + ("delta epsilon zeta " * 70)).strip()
            res = store.ingest_event(
                _make_event(f"p4-long-{i}", body, title=f"Long Doc {i}", project="slim-proj")
            )
            ev_id = res["event"]["id"]
            long_bodies[ev_id] = body

        priv_body = (("private journal " * 120) + f" {private_needle} " + ("tail " * 80)).strip()
        priv_id = store.ingest_event(
            _make_event("p4-priv-long", priv_body, title="Private Long", tier="local_only")
        )["event"]["id"]

        # Seed a non-raw entity_edge (memory) to verify only item_kind='raw' edges are dropped.
        store.save_manual_memory(
            {
                "title": "Keep Memory Edge",
                "body": "Always preserve memory entity edges for slim-proj architecture.",
                "kind": "fact",
                "project": "slim-proj",
                "evidence_ids": [next(iter(long_bodies))],
                "privacy_tier": "shareable",
            },
            sync_md=False,
        )

        # Verify inline before compaction: 2500-char rows had NO blob yet and raw edges exist.
        first_id = next(iter(long_bodies))
        pre_row = store.get_raw(first_id, agent=False)
        assert pre_row["body_blob_sha256"] is None
        pre_rev = pre_row["revision"]
        with store._tx(False) as conn:
            pre_raw_edges = conn.execute(
                "SELECT COUNT(*) FROM entity_edges WHERE item_kind='raw'"
            ).fetchone()[0]
            pre_mem_edges = conn.execute(
                "SELECT COUNT(*) FROM entity_edges WHERE item_kind='memory'"
            ).fetchone()[0]
            assert pre_raw_edges > 0
            assert pre_mem_edges > 0

        # 1. Dry-run via CLI MUST be read-only and leave DB untouched!
        rc_dry = cli.main(["--data-dir", str(hub_dir), "slim-index"])
        assert rc_dry == 0
        dry_out = json.loads(capsys.readouterr().out)
        assert dry_out["ok"] is True and dry_out["dry_run"] is True
        assert dry_out["would_tier_events"] == 13
        assert dry_out["raw_edges_to_delete"] == pre_raw_edges
        assert store.get_raw(first_id, agent=False)["body_blob_sha256"] is None
    finally:
        store.close()

    # 2. Real compaction via CLI (`--yes`)!
    rc_yes = cli.main(["--data-dir", str(hub_dir), "slim-index", "--yes"])
    assert rc_yes == 0
    yes_out = json.loads(capsys.readouterr().out)
    assert yes_out["ok"] is True and yes_out["dry_run"] is False
    assert yes_out["tiered_events"] == 13
    assert yes_out["deleted_raw_edges"] == pre_raw_edges
    assert yes_out["non_raw_edges_preserved"] == pre_mem_edges
    assert yes_out["vacuumed"] is True
    assert yes_out["quick_check"] == "ok"
    assert yes_out["after_bytes"] < yes_out["before_bytes"]
    assert yes_out["invariants"]["local_only_chunk_leaks"] == 0

    # 3. Verify byte-identical full-text recovery, revision preservation, deep chunk FTS, and privacy!
    verify_store = HubStore(hub_dir)
    try:
        for ev_id, expected_body in long_bodies.items():
            rec = verify_store.get_raw(ev_id, agent=True)
            assert rec["body_blob_sha256"] is not None
            assert len(rec["body_text"]) == 512
            assert rec["body_char_len"] == len(expected_body)
            exp = verify_store.expand(ev_id, level="raw", limit=20000, agent=True)
            assert exp["record"]["full_content"]["text"] == expected_body

        # Revision was NOT bumped by pure storage tiering!
        assert verify_store.get_raw(first_id, agent=False)["revision"] == pre_rev

        # Deep-offset needle beyond 512-char preview is STILL searchable via raw_chunks_fts!
        hits = verify_store.list_raw(q=f"{deep_needle}_0", agent=True)
        assert any(h["id"] == first_id for h in hits)

        # local_only record: owner gets verbatim blob, agent gets ZERO search/chunk leaks!
        owner_priv = verify_store.expand(priv_id, level="raw", limit=20000, agent=False)
        assert owner_priv["record"]["full_content"]["text"] == priv_body
        assert verify_store.list_raw(q=private_needle, agent=True) == []
        with verify_store._tx(False) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM entity_edges WHERE item_kind='raw'"
            ).fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM entity_edges WHERE item_kind='memory'"
            ).fetchone()[0] == pre_mem_edges
            assert conn.execute(
                "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id=?", (priv_id,)
            ).fetchone()[0] == 0

        # 4. Fail-closed on missing blob: deleting a blob file prevents trimming that row!
        missing_ev_id = first_id
        missing_sha = verify_store.get_raw(missing_ev_id, agent=False)["body_blob_sha256"]
        blob_file = verify_store.blobs._path_for(missing_sha)
        blob_file.unlink()
        # Inflate inline body manually to simulate an untrimmed row with a missing blob
        with verify_store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET body_text=? WHERE id=?", ("X" * 900, missing_ev_id)
            )
        re_compact = verify_store.compact_l1_index(dry_run=False, vacuum=False)
        assert re_compact["skipped_missing_blob"] == 1
        assert verify_store.get_raw(missing_ev_id, agent=False)["body_text"] == "X" * 900

        # 5. Corrupted (0-byte) existing blob also fails closed (never overwrites body_text with "")!
        blob_file.write_bytes(b"")
        re_compact_zero = verify_store.compact_l1_index(dry_run=False, vacuum=False)
        assert re_compact_zero["skipped_missing_blob"] == 1
        assert verify_store.get_raw(missing_ev_id, agent=False)["body_text"] == "X" * 900

        # 6. BlobStore.put_text repairs a corrupted/0-byte pre-existing file cleanly!
        repaired_sha, _ = verify_store.blobs.put_text(long_bodies[missing_ev_id])
        assert repaired_sha == missing_sha
        assert verify_store.blobs.verify_blob_text(missing_sha) == long_bodies[missing_ev_id]
    finally:
        verify_store.close()


def test_reingest_downgrade_after_shareable_override_stays_local_only_on_rebuild(tmp_path: Path):
    """local_only -> update_raw_privacy(shareable) -> re-ingest local_only -> wipe+rebuild MUST stay local_only!"""
    hub_dir = tmp_path / "hub_reingest_priv"
    store = HubStore(hub_dir)
    try:
        t0 = now_ms()
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=t0,
                t_observed=t0,
                actor="self",
                project="alpha",
                content={"title": "Doc", "text": "Initial private note."},
                provenance={"connector": "test", "source_id": "reingest-1"},
                privacy={"tier": "local_only"},
            )
        )["event"]["id"]

        # Owner promotes to shareable
        store.update_raw_privacy(ev_id, "shareable")
        assert store.get_raw(ev_id, agent=False)["privacy"]["tier"] == "shareable"

        # Later re-ingest brings modified text with locked local_only privacy
        t_later = now_ms() + 5000
        store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=t0,
                t_observed=t_later,
                actor="self",
                project="alpha",
                content={"title": "Doc", "text": "Updated private secret note PRIVATE_REINGEST_551."},
                provenance={"connector": "test", "source_id": "reingest-1"},
                privacy={"tier": "local_only", "locked": True},
            )
        )
        assert store.get_raw(ev_id, agent=False)["privacy"]["tier"] == "local_only"
    finally:
        store.close()

    # Wipe SQLite and rebuild from L0
    for suffix in ("", "-wal", "-shm"):
        p = hub_dir / f"hub.sqlite3{suffix}"
        if p.exists():
            p.unlink()

    rebuilt = HubStore(hub_dir)
    try:
        rebuilt.rebuild_from_l0()
        rec = rebuilt.get_raw(ev_id, agent=False)
        assert rec["privacy"]["tier"] == "local_only"
        assert rec["privacy"].get("locked") is True
        with pytest.raises(HubStoreError):
            rebuilt.get_raw(ev_id, agent=True)
        assert rebuilt.list_raw(q="PRIVATE_REINGEST_551", agent=True) == []
    finally:
        rebuilt.close()


def test_voice_transcript_lock_override_persists_and_rebuild_does_not_write_l0(tmp_path: Path):
    """verify_voice_transcript setting locked=True on already-local_only row persists across rebuild."""
    hub_dir = tmp_path / "hub_voice_lock"
    store = HubStore(hub_dir)
    try:
        t0 = now_ms()
        ev_id = store.ingest_event(
            RawEventIn(
                source="voice",
                kind="audio_transcript",
                t_start=t0,
                t_end=t0 + 5000,
                actor="self",
                content={"title": "Voice Note", "text": "Plain local voice memo."},
                provenance={"connector": "local-asr", "source_id": "voice-lock-1"},
                privacy={"tier": "local_only"},
            )
        )["event"]["id"]
        assert not store.get_raw(ev_id, agent=False)["privacy"].get("locked")

        # Editing transcript to include a credential triggers locked=True even though tier was already local_only!
        synthetic_token = "sk-" + "proj-" + ("A" * 36)
        store.verify_voice_transcript(
            ev_id,
            verified_text=f"My synthetic token is {synthetic_token}",
            verified=True,
        )
        assert store.get_raw(ev_id, agent=False)["privacy"].get("locked") is True
        ov_path = hub_dir / "raw" / "_privacy_overrides.jsonl"
        assert ov_path.is_file()
        ov_before = ov_path.read_text(encoding="utf-8")
    finally:
        store.close()

    # Wipe SQLite and rebuild -> locked=True restored AND rebuild never mutates _privacy_overrides.jsonl!
    for suffix in ("", "-wal", "-shm"):
        p = hub_dir / f"hub.sqlite3{suffix}"
        if p.exists():
            p.unlink()

    rebuilt = HubStore(hub_dir)
    try:
        rebuilt.rebuild_from_l0()
        rec = rebuilt.get_raw(ev_id, agent=False)
        assert rec["privacy"]["tier"] == "local_only"
        assert rec["privacy"].get("locked") is True
        assert ov_path.read_text(encoding="utf-8") == ov_before
    finally:
        rebuilt.close()


def test_compact_l1_index_concurrency_guard_distinct_summary_stale_chunks_and_batch_reject(
    tmp_path: Path,
):
    hub_dir = tmp_path / "hub_edge"
    store = HubStore(hub_dir)
    try:
        # 1. Distinct content.summary must NOT be truncated when it differs from content.text!
        long_text = ("body paragraph " * 110).strip()
        distinct_summary = ("EXECUTIVE_SUMMARY_DISTINCT " * 30).strip()
        assert len(distinct_summary) > 512
        ev_sum = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="edge-proj",
                content={"title": "Summary Doc", "text": long_text, "summary": distinct_summary},
                provenance={"connector": "test", "source_id": "edge-sum-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        # 2. Seed a stale raw_chunks_fts row for a local_only event -> compact_l1_index MUST purge it!
        priv_id = store.ingest_event(
            _make_event("edge-priv", "Short local secret.", title="Local", tier="local_only")
        )["event"]["id"]
        with store._tx(True) as conn:
            conn.execute(
                "INSERT INTO raw_chunks_fts(raw_id, chunk_offset, chunk_len, tokens) VALUES (?, '0', '10', 'stale_leak')",
                (priv_id,),
            )

        # 3. Calling compact_l1_index(dry_run=False) inside batch_write() MUST fail fast (409), never deadlock!
        with pytest.raises(HubStoreError) as exc_info, store.batch_write():
            store.compact_l1_index(dry_run=False, vacuum=False)
        assert exc_info.value.status == 409

        # 4. Concurrent revision bump during compaction skips the row without clobbering!
        ev_race = store.ingest_event(
            _make_event("edge-race", ("concurrent body " * 110).strip(), title="Race Doc")
        )["event"]["id"]
        orig_put = store.blobs.put_text
        raced = {"done": False}

        def _racy_put(text: str) -> tuple[str, int]:
            res = orig_put(text)
            if not raced["done"] and "concurrent body" in text:
                raced["done"] = True
                # Simulate a concurrent privacy downgrade between read batch and write batch!
                store.update_raw_privacy(ev_race, "local_only", lock=True)
            return res

        store.blobs.put_text = _racy_put  # type: ignore[method-assign]
        try:
            comp = store.compact_l1_index(dry_run=False, vacuum=False)
        finally:
            store.blobs.put_text = orig_put  # type: ignore[method-assign]

        assert comp["ok"] is True
        assert comp["skipped_concurrent_edits"] == 1
        assert comp["purged_stale_chunk_events"] >= 1
        assert comp["invariants"]["local_only_chunk_leaks"] == 0

        # The concurrently downgraded event MUST remain local_only + locked with ZERO chunk leaks!
        race_rec = store.get_raw(ev_race, agent=False)
        assert race_rec["privacy"]["tier"] == "local_only"
        assert race_rec["privacy"].get("locked") is True
        with store._tx(False) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM raw_chunks_fts WHERE raw_id IN (?, ?)", (ev_race, priv_id)
            ).fetchone()[0] == 0

        # Distinct summary stayed 100% intact!
        sum_rec = store.get_raw(ev_sum, agent=False)
        assert sum_rec["content"]["summary"] == distinct_summary
        assert sum_rec["body_blob_sha256"] is not None
    finally:
        store.close()
