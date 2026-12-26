"""Wave 3Q-4 regressions: Mobile Sync P0 crash-loop, 320 MB/day iCloud thrash, profile drop & packaging/Makefile hygiene."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest

from context_collectors import cli as collectors_cli
from context_hub import (
    cloud_files,
    md_memory,
    mobile_export,
    mobile_feedback,
    mobile_publish,
    mobile_sync,
)
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import is_markdown_memory_active, memory_root_dir
from context_hub.mobile_export import export_mobile_snapshot
from context_hub.mobile_feedback import process_mobile_feedback_queues
from context_hub.mobile_grounding import commitment_versions, item_stamps
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _ingest_raw(
    store: HubStore,
    source_id: str,
    text: str,
    *,
    project: str | None = None,
    privacy_tier: str = "shareable",
    t_start: int | None = None,
) -> str:
    ts = now_ms() - 60_000 if t_start is None else t_start
    res = store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            t_start=ts,
            t_end=ts + 1_000,
            actor="self",
            project=project,
            content={"title": f"Note {source_id}", "text": text},
            context={"role": "user", "session_id": f"sess_{source_id}"},
            provenance=Provenance(connector="ai_chat", source_id=source_id),
            privacy=Privacy(tier=privacy_tier),
        )
    )
    return str(res["event"]["id"])


def _init_md(data_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(memory_root_dir(data_dir))
    ms.reindex_toc()
    assert is_markdown_memory_active(data_dir) is True
    return ms


def _enqueue(root: Path, folder: str, key: str, payload: dict[str, Any]) -> Path:
    path = root / folder / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _export_commitments(store: HubStore, out_dir: Path) -> dict[str, dict[str, Any]]:
    res = export_mobile_snapshot(store, out_dir)
    assert res["ok"] is True
    mv2 = json.loads((out_dir / "memory_v2.json").read_text(encoding="utf-8"))
    return {c["id"]: c for c in mv2["commitments"]}


# ---------------------------------------------------------------------------
# P0-1: Markdown commitment ack round-trip, privacy guard, secret-wall
# quarantine, and multi-layer crash isolation
# ---------------------------------------------------------------------------


def test_p0_1_markdown_commitment_ack_roundtrip_preserves_fields_and_revision_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Markdown commitment ack must use upsert_card, preserve metadata, and store post-update revision."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "mobile_out"
    bridge = tmp_path / "bridge"
    store = HubStore(hub_dir)
    try:
        ev_pub = _ingest_raw(store, "ev-commit-1", "Ship beta build on Friday.", project="raw-memory")
        # Legacy SQL rows can only precede Markdown activation.
        sql_mem = store.remember_from_agent(
            title="Mirrored commitment",
            body="Exists in SQLite and Markdown.",
            kind="commitment",
            project="raw-memory",
            evidence_ids=[ev_pub],
        )["memory"]
        ms = _init_md(hub_dir)

        clock = iter(
            [
                "2026-12-26T10:00:00+08:00",
                "2026-12-26T10:00:05+08:00",
                "2026-12-26T10:00:10+08:00",
                "2026-12-26T10:00:15+08:00",
                "2026-12-26T10:00:20+08:00",
                "2026-12-26T10:00:25+08:00",
            ]
        )
        monkeypatch.setattr(md_memory, "_now_iso", lambda: next(clock, "2026-12-26T10:05:00+08:00"))

        created = ms.upsert_card(
            title="Ship Friday beta",
            body="Finalize mobile sync fixes and cut beta build.",
            kind="commitment",
            scope="project",
            project="raw-memory",
            as_of="2026-12-20",
            expires_at="2027-01-31",
            summary="Cut beta build Friday",
            tags=["release", "p0"],
            author="owner",
            evidence_ids=[ev_pub],
            preload_in_toc=True,
            reindex=True,
        )
        orig_updated_at = created.updated_at

        # 1. Initial export issues target_version
        c0 = _export_commitments(store, out_dir)[created.id]
        base_ver = c0["target_version"]
        assert len(base_ver) == 64
        assert c0["completed"] is False
        assert c0["applied_at_ms"] == 0
        assert c0["applied_ack_id"] == ""

        # 2. Mobile checks off commitment -> succeeds without AttributeError, preserves all card fields
        t1 = now_ms() - 5_000
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-1",
            {
                "ack_id": "ack-1",
                "memory_id": created.id,
                "completed": True,
                "created_at_ms": t1,
                "target_version": base_ver,
            },
        )
        rep1 = process_mobile_feedback_queues(store, bridge)
        assert rep1["ok"] is True
        assert rep1["commitments_acked"] == 1
        assert rep1["commitments_ignored"] == 0
        assert rep1["errors"] == []

        after1 = ms.get_card(created.id)
        assert after1 is not None
        assert after1.rel_path == created.rel_path
        assert after1.title == created.title
        assert after1.body == created.body
        assert after1.summary == created.summary
        assert after1.project == "raw-memory"
        assert after1.as_of == "2026-12-20"
        assert after1.expires_at == "2027-01-31"
        assert after1.author == "owner"
        assert after1.evidence_ids == [ev_pub]
        assert after1.preload_in_toc is True
        assert after1.tags == ["release", "p0", "completed"]
        assert after1.updated_at != orig_updated_at

        # 3. Next export MUST keep same target_version and preserve applied_at_ms / applied_ack_id!
        c1 = _export_commitments(store, out_dir)[created.id]
        assert c1["completed"] is True
        assert c1["target_version"] == base_ver
        assert c1["applied_at_ms"] == t1
        assert c1["applied_ack_id"] == "ack-1"

        # 4. Subsequent uncheck + older out-of-order check: newer wins, older ignored
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-2",
            {
                "ack_id": "ack-2",
                "memory_id": created.id,
                "completed": False,
                "created_at_ms": t1 + 2_000,
                "target_version": base_ver,
            },
        )
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-3",
            {
                "ack_id": "ack-3",
                "memory_id": created.id,
                "completed": True,
                "created_at_ms": t1 + 1_000,
                "target_version": base_ver,
            },
        )
        rep2 = process_mobile_feedback_queues(store, bridge)
        assert rep2["ok"] is True
        assert rep2["commitments_acked"] == 1
        assert rep2["commitments_ignored"] == 1

        c2 = _export_commitments(store, out_dir)[created.id]
        assert c2["completed"] is False
        assert c2["target_version"] == base_ver
        assert c2["applied_at_ms"] == t1 + 2_000
        assert c2["applied_ack_id"] == "ack-2"

        # 5. Owner edits body -> invalidates prior target_version and rejects stale mobile ack
        ms.upsert_card(
            title=created.title,
            body="Updated scope: cut beta build Monday instead.",
            kind="commitment",
            scope="project",
            project="raw-memory",
            tags=["release", "p0"],
            evidence_ids=[ev_pub],
            card_id=created.id,
            rel_path=created.rel_path,
            reindex=True,
        )
        c3 = _export_commitments(store, out_dir)[created.id]
        assert c3["target_version"] != base_ver
        assert c3["applied_at_ms"] == 0

        _enqueue(
            bridge,
            "commitment_acks",
            "ack-stale",
            {
                "ack_id": "ack-stale",
                "memory_id": created.id,
                "completed": True,
                "created_at_ms": t1 + 3_000,
                "target_version": base_ver,
            },
        )
        rep3 = process_mobile_feedback_queues(store, bridge)
        assert rep3["ok"] is True
        assert rep3["commitments_acked"] == 0
        assert rep3["commitments_ignored"] == 1

        # 6. Mirrored commitment (exists in BOTH SQLite memories and Markdown) also stores post-update
        #    revision in mobile_commitment_heads.last_revision so next export preserves applied state!
        mirrored = ms.upsert_card(
            title=sql_mem["title"],
            body=sql_mem["body"],
            kind="commitment",
            project="raw-memory",
            evidence_ids=[ev_pub],
            card_id=sql_mem["id"],
            reindex=True,
        )
        mc0 = _export_commitments(store, out_dir)[mirrored.id]
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-mirrored",
            {
                "ack_id": "ack-mirrored",
                "memory_id": mirrored.id,
                "completed": True,
                "created_at_ms": t1 + 4_000,
                "target_version": mc0["target_version"],
            },
        )
        rep_m = process_mobile_feedback_queues(store, bridge)
        assert rep_m["ok"] is True and rep_m["commitments_acked"] == 1
        reloaded_m = ms.get_card(mirrored.id)
        assert reloaded_m is not None
        expected_rev = mobile_feedback._markdown_card_revision(reloaded_m)
        with store._tx(False) as conn:
            head_row = conn.execute(
                "SELECT last_revision FROM mobile_commitment_heads WHERE memory_id=?",
                (mirrored.id,),
            ).fetchone()
            assert head_row is not None and head_row["last_revision"] == expected_rev
        mc1 = _export_commitments(store, out_dir)[mirrored.id]
        assert mc1["completed"] is True
        assert mc1["target_version"] == mc0["target_version"]
        assert mc1["applied_at_ms"] == t1 + 4_000
        assert mc1["applied_ack_id"] == "ack-mirrored"
    finally:
        store.close()


def test_p0_1_markdown_commitment_ack_rejects_private_and_missing_evidence_fail_closed(
    tmp_path: Path,
) -> None:
    """Mobile acks must NEVER mutate Markdown cards with local_only or missing L0 evidence."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "mobile_out"
    bridge = tmp_path / "bridge"
    store = HubStore(hub_dir)
    try:
        ev_pub = _ingest_raw(store, "ev-pub-c", "Shareable task premise.")
        ev_priv = _ingest_raw(
            store, "ev-priv-c", "Private local-only task premise.", privacy_tier="local_only"
        )
        ms = _init_md(hub_dir)

        card_revoked = ms.upsert_card(
            title="Initially shareable task",
            body="Will be downgraded before ack arrives.",
            kind="commitment",
            evidence_ids=[ev_pub],
            reindex=False,
        )
        card_priv = ms.upsert_card(
            title="Private evidence task",
            body="Backed by local_only event.",
            kind="commitment",
            evidence_ids=[ev_priv],
            reindex=False,
        )
        card_missing = ms.upsert_card(
            title="Missing evidence task",
            body="Backed by deleted/missing raw_events ID.",
            kind="commitment",
            evidence_ids=["ev_missing_000000000000000000"],
            reindex=True,
        )

        # Export while card_revoked is still shareable so phone holds a real target_version
        exported = _export_commitments(store, out_dir)
        assert card_revoked.id in exported
        assert card_priv.id not in exported
        assert card_missing.id not in exported
        real_ver = exported[card_revoked.id]["target_version"]

        # Downgrade card_revoked's L0 evidence directly in SQLite (simulating private evidence
        # while the Markdown card file is still active on disk before any archive cascade).
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (ev_pub,))

        sha_before = {
            c.id: (ms.root / c.rel_path).read_bytes()
            for c in (card_revoked, card_priv, card_missing)
        }
        t = now_ms()
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-revoked",
            {
                "ack_id": "ack-revoked",
                "memory_id": card_revoked.id,
                "completed": True,
                "created_at_ms": t,
                "target_version": real_ver,
            },
        )
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-priv",
            {
                "ack_id": "ack-priv",
                "memory_id": card_priv.id,
                "completed": True,
                "created_at_ms": t,
                "target_version": "a" * 64,
            },
        )
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-missing",
            {
                "ack_id": "ack-missing",
                "memory_id": card_missing.id,
                "completed": True,
                "created_at_ms": t,
                "target_version": "b" * 64,
            },
        )

        rep = process_mobile_feedback_queues(store, bridge)
        assert rep["ok"] is True
        assert rep["commitments_acked"] == 0
        assert rep["commitments_ignored"] == 3
        assert rep["errors"] == []

        for c in (card_revoked, card_priv, card_missing):
            assert (ms.root / c.rel_path).read_bytes() == sha_before[c.id]
            reloaded = ms.get_card(c.id)
            assert reloaded is not None and "completed" not in reloaded.tags
    finally:
        store.close()


def test_p0_1_permanent_400_403_secret_wall_quarantined_without_wedging_queue(
    tmp_path: Path,
) -> None:
    """Permanent 400/403 HubStoreError (secret wall) must quarantine to failed/ without wedging queue."""
    hub_dir = tmp_path / "hub"
    bridge = tmp_path / "bridge"
    store = HubStore(hub_dir)
    try:
        ms = _init_md(hub_dir)

        # Synthetic test secrets constructed at runtime (no raw secret literals in source)
        fake_gh_token = "ghp_" + ("A1b2C3d4E5" * 4)
        fake_api_key = "sk_" + "live_" + ("Z9y8X7w6" * 4)

        _enqueue(
            bridge,
            "remember_queue",
            "req-secret-quote",
            {
                "request_id": "req-secret-quote",
                "title": "Token reminder",
                "body": "Remember to rotate deploy credential.",
                "source_quote": f"Use token {fake_gh_token} for staging deploys.",
            },
        )
        _enqueue(
            bridge,
            "remember_queue",
            "req-secret-body",
            {
                "request_id": "req-secret-body",
                "title": "Billing config",
                "body": f"Billing key is {fake_api_key} for prod.",
                "source_quote": "Remember billing configuration.",
            },
        )
        _enqueue(
            bridge,
            "remember_queue",
            "req-clean",
            {
                "request_id": "req-clean",
                "title": "Prefer crisp changelogs",
                "body": "Keep release changelogs short and evidence-backed.",
                "source_quote": "Always keep release changelogs short and evidence-backed.",
            },
        )

        rep = process_mobile_feedback_queues(store, bridge)
        assert rep["ok"] is True
        assert rep["quarantined_malformed"] == 2
        assert rep["remembered"] == 1
        assert rep["errors"] == []

        # Rejected items moved to failed/ and received NO receipts
        assert (bridge / "remember_queue" / "failed" / "req-secret-quote.json").is_file()
        assert (bridge / "remember_queue" / "failed" / "req-secret-body.json").is_file()
        assert not (bridge / "remember_receipts" / "req-secret-quote.json").exists()
        assert not (bridge / "remember_receipts" / "req-secret-body.json").exists()

        # Clean item processed and acknowledged
        assert (bridge / "remember_queue" / "processed" / "req-clean.json").is_file()
        assert (bridge / "remember_receipts" / "req-clean.json").is_file()
        cards = ms.list_cards()
        assert any(c.title == "Prefer crisp changelogs" for c in cards)
        for c in cards:
            assert fake_gh_token not in c.body and fake_api_key not in c.body

        # Read-only HubStore 403 must NOT quarantine valid queued requests!
        ro_bridge = tmp_path / "ro_bridge"
        ro_req = _enqueue(
            ro_bridge,
            "remember_queue",
            "req-ro-wait",
            {
                "request_id": "req-ro-wait",
                "title": "Wait for writable hub",
                "body": "Should stay queued while hub is read-only.",
                "source_quote": "Keep this note queued while hub is read-only.",
            },
        )
        ro_store = HubStore(hub_dir, read_only=True)
        try:
            ro_rep = process_mobile_feedback_queues(ro_store, ro_bridge)
            assert ro_rep["ok"] is False
            assert ro_rep["quarantined_malformed"] == 0
            assert ro_req.is_file()
            assert not (ro_bridge / "remember_queue" / "failed" / "req-ro-wait.json").exists()
        finally:
            ro_store.close()
    finally:
        store.close()


def test_p0_1_feedback_sync_and_watch_isolate_unexpected_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Unexpected exceptions in mobile feedback/sync must NEVER crash-loop raw-collectors watch."""
    hub_dir = tmp_path / "hub"
    out_dir = tmp_path / "out"
    bridge = tmp_path / "bridge"
    store = HubStore(hub_dir)
    try:
        # Layer 1: per-item unexpected exception in process_mobile_feedback_queues is isolated
        _enqueue(
            bridge,
            "commitment_acks",
            "ack-boom",
            {
                "ack_id": "ack-boom",
                "memory_id": "mem_x",
                "completed": True,
                "created_at_ms": now_ms(),
                "target_version": "c" * 64,
            },
        )
        _enqueue(
            bridge,
            "remember_queue",
            "req-after-boom",
            {
                "request_id": "req-after-boom",
                "title": "Still processed",
                "body": "Remember queue keeps draining even if ack handler throws.",
                "source_quote": "Keep draining remember queue.",
            },
        )
        with monkeypatch.context() as mp:
            mp.setattr(
                mobile_feedback,
                "_ack",
                lambda *_a, **_kw: (_ for _ in ()).throw(AttributeError("simulated missing attr")),
            )
            rep = process_mobile_feedback_queues(store, bridge)
        assert rep["ok"] is False
        assert "commitment_acks:AttributeError" in rep["errors"]
        assert rep["remembered"] == 1

        # Layer 2: sync_if_enabled catches unexpected AttributeError and returns sanitized envelope
        mobile_sync.configure_mobile_sync(store, out_dir, bridge=bridge)
        with monkeypatch.context() as mp:
            mp.setattr(
                mobile_sync,
                "process_mobile_feedback_queues",
                lambda *_a, **_kw: (_ for _ in ()).throw(
                    AttributeError("broken /Users/alice/private/path")
                ),
            )
            sync_rep = mobile_sync.sync_if_enabled(store, force_export=True)
        assert sync_rep == {"ok": False, "error": "AttributeError"}
        assert "/Users/alice" not in json.dumps(sync_rep)
    finally:
        store.close()

    # Layer 3: collectors watch _on_tick survives unexpected exception from sync_if_enabled
    watch_hub = tmp_path / "hub_watch_iso"
    HubStore(watch_hub).close()
    monkeypatch.setattr(collectors_cli, "_build_collectors", lambda *a, **kw: [])
    calls = 0

    def _boom_then_ok(_store: HubStore) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AttributeError("unexpected mobile sync crash")
        return {"ok": True, "files_exported": 3}

    monkeypatch.setattr(mobile_sync, "sync_if_enabled", _boom_then_ok)

    def _fake_watch(_cols: Any, _sink: Any, _cp: Any, *, on_tick: Any, **_kw: Any) -> None:
        on_tick([])
        on_tick([])

    monkeypatch.setattr(collectors_cli, "watch_collectors", _fake_watch)
    rc = collectors_cli.main(
        ["--data-dir", str(watch_hub), "watch", "--collector", "window", "--max-ticks", "2"]
    )
    assert rc == 0
    assert calls == 2
    err = capsys.readouterr().err
    assert "Mobile sync incomplete (error=AttributeError)" in err
    assert "Mobile sync recovered after 1 failed tick(s)" in err


# ---------------------------------------------------------------------------
# P1-1: Deterministic Markdown timestamps (no 320 MB/day iCloud thrash)
# ---------------------------------------------------------------------------


def test_p1_1_markdown_export_deterministic_timestamps_zero_thrash_and_fts_recency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Markdown mobile export must parse card.updated_at (never wall-clock now) for byte-stable outputs."""
    hub_dir = tmp_path / "hub"
    out_a = tmp_path / "export_a"
    out_b = tmp_path / "export_b"
    store = HubStore(hub_dir)
    try:
        ev1 = _ingest_raw(store, "ev-ts-1", "Alpha project architecture note.", project="alpha")
        ms = _init_md(hub_dir)

        def _write_card(ts_iso: str, **kwargs: Any) -> Any:
            with monkeypatch.context() as mp:
                mp.setattr(md_memory, "_now_iso", lambda: ts_iso)
                return ms.upsert_card(**kwargs)

        older = _write_card(
            "2026-12-20T08:00:00+00:00",
            title="Older Architecture Fact",
            body="Common search token cobalt in older fact.",
            kind="fact",
            project="alpha",
            evidence_ids=[ev1],
            reindex=False,
        )
        newer = _write_card(
            "2026-12-25T15:30:00+00:00",
            title="Newer Architecture Fact",
            body="Common search token cobalt in newer fact.",
            kind="fact",
            project="alpha",
            evidence_ids=[ev1],
            reindex=False,
        )
        _write_card(
            "2026-12-22T12:00:00+00:00",
            title="Dana Chen",
            body="Systems engineer focused on sync reliability.",
            kind="person",
            evidence_ids=[ev1],
            reindex=False,
        )
        _write_card(
            "2026-12-23T09:00:00+00:00",
            title="Use SQLite WAL mode",
            body="Keep WAL mode for single-writer multi-reader concurrency.",
            kind="decision",
            project="alpha",
            evidence_ids=[ev1],
            reindex=False,
        )
        _write_card(
            "2026-12-24T11:00:00+00:00",
            title="Alpha Project",
            body="Core sync project README.",
            kind="project",
            project="alpha",
            evidence_ids=[ev1],
            reindex=True,
        )

        # Plain external Markdown file without frontmatter -> falls back to file mtime, never wall-clock now
        ext_file = ms.root / "user" / "external_plain.md"
        ext_file.write_text("# External Plain Note\n\nNo frontmatter present here.\n", encoding="utf-8")
        fixed_mtime = 1_760_000_000
        os.utime(ext_file, (fixed_mtime, fixed_mtime))

        t_export_1 = 1_800_000_000_000
        t_export_2 = 1_800_000_600_000  # +10 minutes later

        monkeypatch.setattr(mobile_export, "now_ms", lambda: t_export_1)
        res_a = export_mobile_snapshot(store, out_a)
        assert res_a["ok"] is True

        monkeypatch.setattr(mobile_export, "now_ms", lambda: t_export_2)
        res_b = export_mobile_snapshot(store, out_b)
        assert res_b["ok"] is True

        # 1. mobile_fts.sqlite, people/*.md, and MEMORY.md are 100% BYTE-IDENTICAL across exports
        for rel in ("mobile_fts.sqlite", "people/dana-chen.md", "MEMORY.md"):
            bytes_a = (out_a / rel).read_bytes()
            bytes_b = (out_b / rel).read_bytes()
            assert hashlib.sha256(bytes_a).hexdigest() == hashlib.sha256(bytes_b).hexdigest(), (
                f"{rel} mutated across unchanged exports!"
            )

        # 2. All items inside memory_v2.json have deterministic updated_at != exported_at_ms
        mv2_a = json.loads((out_a / "memory_v2.json").read_text(encoding="utf-8"))
        mv2_b = json.loads((out_b / "memory_v2.json").read_text(encoding="utf-8"))
        assert mv2_a["exported_at_ms"] == t_export_1
        assert mv2_b["exported_at_ms"] == t_export_2
        mv2_a_body = {k: v for k, v in mv2_a.items() if k != "exported_at_ms"}
        mv2_b_body = {k: v for k, v in mv2_b.items() if k != "exported_at_ms"}
        assert mv2_a_body == mv2_b_body

        for section in ("active_projects", "decisions", "people", "commitments", "memories"):
            for item in mv2_a[section]:
                assert item["updated_at"] != t_export_1
                assert item["updated_at"] > 0

        ext_item = next(m for m in mv2_a["memories"] if m["title"] == "External Plain Note")
        assert ext_item["updated_at"] == fixed_mtime * 1000

        # 3. FTS5 recency tie-breaking: newer card (2026-12-25) gets lower rowid than older card (2026-12-20)
        db = sqlite3.connect((out_a / "mobile_fts.sqlite").as_uri() + "?mode=ro", uri=True)
        try:
            hits = db.execute(
                """SELECT f.rowid, d.id, d.updated_at FROM docs_fts f
                   JOIN docs d ON d.id = f.id
                   WHERE docs_fts MATCH 'cobalt'
                   ORDER BY f.rowid ASC"""
            ).fetchall()
            ids_ordered = [r[1] for r in hits]
            assert ids_ordered == [newer.id, older.id]
            assert hits[0][2] > hits[1][2]
        finally:
            db.close()

        # 4. In-place re-export onto simulated SF_DATALESS iCloud Drive skips hydrating unchanged FTS & people!
        fake_icloud = tmp_path / "Mobile Documents"
        cloud_out = fake_icloud / "iCloud~test~app" / "Documents" / "RawMemory"
        cloud_out.mkdir(parents=True)
        monkeypatch.setattr(mobile_publish, "_icloud_drive_root", lambda: fake_icloud.resolve())
        monkeypatch.setattr(mobile_export, "now_ms", lambda: t_export_1)
        assert export_mobile_snapshot(store, cloud_out)["ok"] is True

        dataless = {
            cloud_out / "mobile_fts.sqlite",
            cloud_out / "people" / "dana-chen.md",
            cloud_out / "MEMORY.md",
        }
        sf_dataless = getattr(stat, "SF_DATALESS", 0x40000000)
        real_stat = Path.stat

        class _DatalessStat:
            def __init__(self, inner: os.stat_result) -> None:
                self._inner = inner
                self.st_flags = getattr(inner, "st_flags", 0) | sf_dataless

            def __getattr__(self, name: str) -> Any:
                return getattr(self._inner, name)

        monkeypatch.setattr(
            Path,
            "stat",
            lambda self, *, follow_symlinks=True: (
                _DatalessStat(real_stat(self, follow_symlinks=follow_symlinks))
                if self in dataless
                else real_stat(self, follow_symlinks=follow_symlinks)
            ),
        )
        hydrated: list[str] = []

        def _fake_materialize(path: Path, **_kw: Any) -> Any:
            hydrated.append(path.name)
            dataless.discard(path)
            return cloud_files.local_file_stat(path)

        monkeypatch.setattr(mobile_publish, "_materialize_owned_cloud_file", _fake_materialize)
        monkeypatch.setattr(mobile_export, "now_ms", lambda: t_export_2)
        res_cloud = export_mobile_snapshot(store, cloud_out)
        assert res_cloud["ok"] is True
        assert hydrated == []
        assert (cloud_out / "mobile_fts.sqlite") in dataless
        assert (cloud_out / "people" / "dana-chen.md") in dataless
        assert (cloud_out / "MEMORY.md") in dataless
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-2: user/profile.md and project_profiles with empty evidence_ids=[]
# ---------------------------------------------------------------------------


def test_p1_2_profiles_with_empty_evidence_exported_and_private_evidence_still_blocked(
    tmp_path: Path,
) -> None:
    """Markdown user/profile.md and project READMEs with evidence_ids=[] must export; private evidence still fails closed."""
    hub_md = tmp_path / "hub_md"
    out_md = tmp_path / "out_md"
    store = HubStore(hub_md)
    try:
        ev_priv = _ingest_raw(
            store, "ev-prof-priv", "Secret private detail.", project="tainted", privacy_tier="local_only"
        )
        _ingest_raw(
            store,
            "ev-secret-only-proj",
            "Private-only project event.",
            project="secret-only",
            privacy_tier="local_only",
        )
        ms = _init_md(hub_md)

        # Owner user/profile.md with evidence_ids=[]
        ms.upsert_card(
            title="User Profile",
            body=(
                "## Standing Traits\n\n"
                "- Backend capability layer first before UI polish.\n"
                "- Prefers concise technical summaries.\n"
            ),
            kind="user_profile",
            evidence_ids=[],
            reindex=False,
        )
        # Shareable project README with evidence_ids=[]
        ms.upsert_card(
            title="Alpha Engine",
            body="Local-first memory engine workspace.",
            kind="project",
            project="alpha",
            evidence_ids=[],
            reindex=False,
        )
        # Project README citing local_only evidence -> MUST be excluded
        ms.upsert_card(
            title="Tainted Project",
            body="TAINTED_PROJECT_MUST_NOT_LEAK",
            kind="project",
            project="tainted",
            evidence_ids=[ev_priv],
            reindex=False,
        )
        # Project README citing missing raw_event -> MUST be excluded
        ms.upsert_card(
            title="Missing Ev Project",
            body="MISSING_EV_PROJECT_MUST_NOT_LEAK",
            kind="project",
            project="missing-ev",
            evidence_ids=["ev_nonexistent_12345678901234"],
            reindex=False,
        )
        # Project README with empty evidence_ids=[] for a private-only project -> MUST still be withheld!
        ms.upsert_card(
            title="Secret Only Project",
            body="SECRET_ONLY_PROJECT_MUST_NOT_LEAK",
            kind="project",
            project="secret-only",
            evidence_ids=[],
            reindex=True,
        )

        res = export_mobile_snapshot(store, out_md)
        assert res["ok"] is True

        mv2 = json.loads((out_md / "memory_v2.json").read_text(encoding="utf-8"))
        md_text = (out_md / "MEMORY.md").read_text(encoding="utf-8")

        trait_summaries = [t["summary"] for t in mv2["about_me"]["traits"]]
        assert len(trait_summaries) == 2
        assert any("Backend capability layer first" in s for s in trait_summaries)
        assert "## User Profile" in md_text

        exported_projects = {p["project"] for p in mv2["active_projects"]}
        assert exported_projects == {"alpha"}
        assert "`alpha`" in md_text

        mv2_raw = json.dumps(mv2, ensure_ascii=False)
        for leak in (
            "TAINTED_PROJECT_MUST_NOT_LEAK",
            "MISSING_EV_PROJECT_MUST_NOT_LEAK",
            "SECRET_ONLY_PROJECT_MUST_NOT_LEAK",
        ):
            assert leak not in mv2_raw
            assert leak not in md_text

        # Now taint user/profile.md with a local_only evidence_id -> MUST fail closed and disappear!
        ms.upsert_card(
            title="User Profile",
            body="- TAINTED_USER_TRAIT_MUST_NOT_LEAK\n",
            kind="user_profile",
            evidence_ids=[ev_priv],
            reindex=True,
        )
        res2 = export_mobile_snapshot(store, out_md)
        assert res2["ok"] is True
        mv2_after = json.loads((out_md / "memory_v2.json").read_text(encoding="utf-8"))
        md_after = (out_md / "MEMORY.md").read_text(encoding="utf-8")
        assert mv2_after["about_me"]["traits"] == []
        assert "TAINTED_USER_TRAIT_MUST_NOT_LEAK" not in md_after
        assert "## User Profile" not in md_after
    finally:
        store.close()

    # SQLite mode: owner profile with evidence_ids=[] exports cleanly, agent profile with [] stays blocked
    hub_sql = tmp_path / "hub_sql"
    out_sql = tmp_path / "out_sql"
    store_sql = HubStore(hub_sql)
    try:
        assert is_markdown_memory_active(hub_sql) is False
        _ingest_raw(store_sql, "ev-owner-proj", "Shareable activity in owner-proj.", project="owner-proj")
        _ingest_raw(
            store_sql, "ev-agent-proj", "Shareable activity in agent-uncited-proj.", project="agent-uncited-proj"
        )
        store_sql.upsert_user_profile(
            {
                "profile_key": "self",
                "static_traits": ["Owner manual trait without citation"],
                "dynamic_focus": [],
                "evidence_ids": [],
                "updated_by": "owner",
            }
        )
        store_sql.upsert_project_profile(
            {
                "project": "owner-proj",
                "display_name": "Owner Project",
                "summary": "Manual owner project summary.",
                "evidence_ids": [],
                "updated_by": "owner",
            }
        )
        store_sql.upsert_project_profile(
            {
                "project": "agent-uncited-proj",
                "display_name": "Agent Uncited",
                "summary": "AGENT_UNCITED_MUST_STAY_BLOCKED",
                "evidence_ids": [],
                "updated_by": "autodream",
            }
        )
        res_sql = export_mobile_snapshot(store_sql, out_sql)
        assert res_sql["ok"] is True
        mv2_sql = json.loads((out_sql / "memory_v2.json").read_text(encoding="utf-8"))
        assert [t["summary"] for t in mv2_sql["about_me"]["traits"]] == [
            "Owner manual trait without citation"
        ]
        assert {p["project"] for p in mv2_sql["active_projects"]} == {"owner-proj"}
        assert "AGENT_UNCITED_MUST_STAY_BLOCKED" not in json.dumps(mv2_sql)
    finally:
        store_sql.close()


# ---------------------------------------------------------------------------
# P2-2: Guarded visible.get(eid) / raw.get(eid) in mobile_grounding.py
# ---------------------------------------------------------------------------


def test_p2_2_mobile_grounding_guards_missing_eid_fail_closed_without_keyerror(
    tmp_path: Path,
) -> None:
    """item_stamps and commitment_versions must fail closed on missing raw_events IDs instead of raising KeyError."""
    store = HubStore(tmp_path / "hub_ground")
    try:
        ev_valid = _ingest_raw(store, "ev-ground-1", "Valid grounding premise.")
        with store._tx(False) as conn:
            fake_row: Any = {"id": "mem_1", "revision": 3}

            # item_stamps: valid ID produces stamp; missing or partially missing ID fails closed with {}
            ok_stamps = item_stamps(conn, fake_row, [ev_valid])
            assert set(ok_stamps) == {ev_valid}
            assert len(ok_stamps[ev_valid]) == 64

            assert item_stamps(conn, fake_row, ["ev_missing_only"]) == {}
            assert item_stamps(conn, fake_row, [ev_valid, "ev_missing_mix"]) == {}

            # commitment_versions: skips missing/empty evidence commitments without KeyError
            versions = commitment_versions(
                conn,
                [
                    {
                        "id": "mem_ok",
                        "kind": "commitment",
                        "title": "Valid task",
                        "body": "Backed by existing event.",
                        "project": None,
                        "tags": [],
                        "evidence_ids": [ev_valid],
                        "revision": 1,
                    },
                    {
                        "id": "mem_missing",
                        "kind": "commitment",
                        "title": "Missing premise task",
                        "body": "References deleted raw_event.",
                        "project": None,
                        "tags": [],
                        "evidence_ids": [ev_valid, "ev_missing_999"],
                        "revision": 1,
                    },
                    {
                        "id": "mem_empty",
                        "kind": "commitment",
                        "title": "Empty premise task",
                        "body": "No evidence IDs.",
                        "project": None,
                        "tags": [],
                        "evidence_ids": [],
                        "revision": 1,
                    },
                ],
            )
            assert set(versions) == {"mem_ok"}
            assert len(versions["mem_ok"].target_version) == 64
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-6: Wheel packaging hygiene (exclude **/static/**)
# ---------------------------------------------------------------------------


def test_p1_6_pyproject_excludes_static_and_built_wheel_drops_stale_static_bundle(
    tmp_path: Path,
) -> None:
    """pyproject.toml must exclude **/static/** so stale deleted React bundles never ship in release wheels."""
    pyproject_path = _REPO_ROOT / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    wheel_cfg = (
        (((data.get("tool") or {}).get("hatch") or {}).get("build") or {})
        .get("targets", {})
        .get("wheel", {})
    )
    excludes = wheel_cfg.get("exclude") or []
    assert "**/static/**" in excludes

    # Build a real wheel from an isolated staging copy containing a planted legacy static/ directory
    work = tmp_path / "stage_repo"
    for rel in ("pyproject.toml", "README.md", "LICENSE"):
        src = _REPO_ROOT / rel
        if src.is_file():
            dst = work / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    for rel in (
        "packages/hub/src/context_hub",
        "packages/collectors/src/context_collectors",
        "packages/vault/src/context_vault",
        "packages/eval/src/context_eval",
        "plugins/context-hub/skills/context-recall/SKILL.md",
        "benchmarks/suites/rawmemory_bench_v1.json",
        "benchmarks/manifest.json",
    ):
        src = _REPO_ROOT / rel
        dst = work / rel
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    stale_static = work / "packages/hub/src/context_hub/static"
    (stale_static / "assets").mkdir(parents=True, exist_ok=True)
    (stale_static / "index.html").write_text("<html>stale react bundle</html>", encoding="utf-8")
    (stale_static / "assets" / "app.js").write_text("console.log('stale');", encoding="utf-8")

    dist_dir = tmp_path / "dist"
    uv_bin = shutil.which("uv")
    if uv_bin:
        cmd = [uv_bin, "build", "--wheel", "--out-dir", str(dist_dir)]
    else:
        cmd = [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist_dir)]
    subprocess.run(cmd, cwd=work, check=True, capture_output=True, text=True, timeout=60)

    wheels = list(dist_dir.glob("*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        entries = zf.namelist()
    assert any(e.startswith("context_hub/") for e in entries)
    static_entries = [e for e in entries if "/static/" in e or e.startswith("static/")]
    assert static_entries == [], f"Stale static files leaked into wheel: {static_entries}"


# ---------------------------------------------------------------------------
# P2-1: Makefile app-install bounded 3-attempt retry for LaunchServices -600
# ---------------------------------------------------------------------------


def test_p2_1_makefile_app_install_bounded_launchservices_retry(tmp_path: Path) -> None:
    """Makefile app-install must retry `open -a` up to 3 times with 0.5s delay on LaunchServices races."""
    makefile_text = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")

    # Extract app-install target block
    lines = makefile_text.splitlines()
    start_idx = next(i for i, ln in enumerate(lines) if ln.startswith("app-install:"))
    block: list[str] = []
    for ln in lines[start_idx + 1 :]:
        if ln and not ln.startswith("\t"):
            break
        block.append(ln)
    recipe = "\n".join(block)

    assert 'open -a "/Applications/Raw Memory.app"' in recipe
    assert "sleep 0.5" in recipe
    assert '"$$i" -lt 3' in recipe

    # Extract the retry loop command from the recipe (unescaping Make's $$ -> $) and validate with /bin/sh
    retry_lines: list[str] = []
    in_retry = False
    for ln in block:
        stripped = ln.lstrip("\t")
        if stripped.startswith("@i=0; while"):
            in_retry = True
            stripped = stripped[1:]
        if in_retry:
            retry_lines.append(stripped)
            if not stripped.endswith("\\"):
                break
    assert retry_lines, "Expected bounded retry loop in Makefile app-install target"
    shell_cmd = "\n".join(retry_lines).replace("$$", "$")

    # Syntax check with /bin/sh -n
    subprocess.run(["/bin/sh", "-n", "-c", shell_cmd], check=True)

    # Behavioral check 1: fails twice (-600 race), succeeds on 3rd attempt
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    counter_file = tmp_path / "attempts.txt"
    sleep_log = tmp_path / "sleeps.txt"

    (stub_bin / "open").write_text(
        "#!/bin/sh\n"
        f'n=$(cat "{counter_file}" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        f'echo "$n" > "{counter_file}"\n'
        'if [ "$n" -lt 3 ]; then echo "LSOpenURLsWithRole() failed with error -600" >&2; exit 1; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    (stub_bin / "open").chmod(0o755)
    (stub_bin / "sleep").write_text(
        f'#!/bin/sh\necho "$1" >> "{sleep_log}"\nexit 0\n',
        encoding="utf-8",
    )
    (stub_bin / "sleep").chmod(0o755)

    env = {**os.environ, "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}"}
    ok_proc = subprocess.run(["/bin/sh", "-c", shell_cmd], env=env, capture_output=True, text=True)
    assert ok_proc.returncode == 0
    assert counter_file.read_text(encoding="utf-8").strip() == "3"
    assert sleep_log.read_text(encoding="utf-8").splitlines() == ["0.5", "0.5"]

    # Behavioral check 2: fails all 3 attempts -> exits non-zero cleanly (bounded, never loops forever)
    counter_file.unlink()
    sleep_log.unlink()
    (stub_bin / "open").write_text(
        "#!/bin/sh\n"
        f'n=$(cat "{counter_file}" 2>/dev/null || echo 0)\n'
        "n=$((n + 1))\n"
        f'echo "$n" > "{counter_file}"\n'
        "exit 1\n",
        encoding="utf-8",
    )
    (stub_bin / "open").chmod(0o755)
    fail_proc = subprocess.run(["/bin/sh", "-c", shell_cmd], env=env, capture_output=True, text=True)
    assert fail_proc.returncode == 1
    assert counter_file.read_text(encoding="utf-8").strip() == "3"
    assert sleep_log.read_text(encoding="utf-8").splitlines() == ["0.5", "0.5"]
