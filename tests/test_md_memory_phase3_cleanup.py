"""Tests for Phase 3 (REC-307): legacy dual-write cutover & safe disk cleanup."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from context_hub import cli, wiki_projection
from context_hub.md_memory import MANIFEST_FILENAME, MarkdownMemoryStore, cleanup_legacy_artifacts
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


def _make_empty_kc_db(kc_db: Path, *, wal: bool = False, with_links: bool = True) -> None:
    con = sqlite3.connect(kc_db)
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE knowledge_cards (id TEXT PRIMARY KEY)")
    con.execute("CREATE TABLE knowledge_items (id TEXT PRIMARY KEY)")
    if with_links:
        con.execute("CREATE TABLE knowledge_links (id TEXT PRIMARY KEY)")
    con.commit()
    con.close()


def test_hub_store_stops_legacy_markdown_dual_write_when_md_memory_active(tmp_path: Path):
    hub_dir = tmp_path / "hub"
    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Authoritative Rule", body="Pure Markdown rule.", kind="preference")

    store = HubStore(hub_dir)
    try:
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="alpha-app",
                content={"title": "Note", "text": "Some shareable context."},
                provenance={"connector": "test", "source_id": "p3-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]

        # Calling legacy sync_markdown_* methods MUST NOT create legacy markdown/ directory!
        assert store.sync_markdown_for_project("alpha-app") is None
        assert store.sync_markdown_for_day("2026-12-23") is None
        assert store.sync_markdown_for_episode("ep_fake") is None
        written = store.sync_markdown_memory_layer(refresh_projects=True)
        assert written == ["MEMORY.md"]
        assert not (hub_dir / "markdown").exists()

        # L0 withdrawal queues ONLY md_memory / tombstone, never recreating legacy markdown/.
        ms.upsert_card(title="Linked Card", body="Linked to ev.", evidence_ids=[ev_id])
        store.delete_raw(ev_id)
        assert not (hub_dir / "markdown").exists()
        assert ms.lint(l0_db_path=store.db_path)["ok"]
    finally:
        store.close()


def test_coexisting_legacy_markdown_and_wiki_are_scrubbed_on_l0_withdrawal(tmp_path: Path):
    """Before cleanup-legacy runs, withdrawing L0 evidence MUST scrub BOTH memory/ AND surviving markdown/ + wiki."""
    hub_dir = tmp_path / "hub_coexist"
    store = HubStore(hub_dir)
    try:
        secret_phrase = "CONFIDENTIAL_COEXIST_PHRASE_8842"
        ev_id = store.ingest_event(
            RawEventIn(
                source="notes.manual",
                kind="note",
                t_start=now_ms(),
                actor="self",
                project="coexist-proj",
                content={"title": "Coexist Note", "text": f"Remember {secret_phrase}."},
                provenance={"connector": "test", "source_id": "coex-1"},
                privacy={"tier": "shareable"},
            )
        )["event"]["id"]
        # Seed legacy SQLite memory + legacy markdown/ projection BEFORE initializing memory/
        store.save_manual_memory(
            {
                "title": "Legacy Mem",
                "body": f"Derived from {secret_phrase}",
                "kind": "fact",
                "project": "coexist-proj",
                "evidence_ids": [ev_id],
                "privacy_tier": "shareable",
            },
            sync_md=False,
        )
        store.sync_markdown_memory_layer(refresh_projects=True)
        legacy_mem_file = hub_dir / "markdown" / "memories" / "manual.md"
        assert legacy_mem_file.is_file()
        assert secret_phrase in legacy_mem_file.read_text(encoding="utf-8")

        # Also seed a generated wiki projection under markdown/wiki/
        wiki_root = hub_dir / "markdown" / "wiki"
        wiki_root.mkdir(parents=True, exist_ok=True)
        (wiki_root / "MEMORY.md").write_text(
            f"---\ntype: memory_index\ngenerated_by: {wiki_projection.GENERATOR}\n---\n\n# Index\n",
            encoding="utf-8",
        )
        wiki_file = wiki_root / "project_coexist.md"
        wiki_file.write_text(
            f"---\ntype: project\ngenerated_by: {wiki_projection.GENERATOR}\nsources: [{ev_id}]\n---\n\nWiki summary mentioning {secret_phrase}.\n",
            encoding="utf-8",
        )
        wiki_projection.record_projection(wiki_root, {"project_coexist.md": [ev_id]})
        assert wiki_file.is_file()
        assert secret_phrase in wiki_file.read_text(encoding="utf-8")

        # Now activate Markdown-First memory/ alongside surviving legacy markdown/
        ms = MarkdownMemoryStore(hub_dir / "memory")
        ms.upsert_card(
            title="MD Card",
            body=f"Markdown card mentioning {secret_phrase}.",
            kind="fact",
            project="coexist-proj",
            evidence_ids=[ev_id],
        )

        # Downgrade L0 evidence to local_only -> MUST scrub memory/, markdown/, AND markdown/wiki/!
        store.update_raw_privacy(ev_id, "local_only")

        assert secret_phrase not in legacy_mem_file.read_text(encoding="utf-8")
        assert not wiki_file.exists() or secret_phrase not in wiki_file.read_text(encoding="utf-8")
        assert ms.lint(l0_db_path=store.db_path)["ok"]
        for md_f in (hub_dir / "memory").rglob("*.md"):
            assert secret_phrase not in md_f.read_text(encoding="utf-8")
    finally:
        store.close()


def test_cleanup_legacy_artifacts_fail_closed_backup_idempotent_and_cli(tmp_path: Path, capsys):
    hub_dir = tmp_path / "hub_cleanup"
    store = HubStore(hub_dir)
    store.close()

    # 1. Fail-closed when memory/ is not initialized.
    with pytest.raises(ValueError, match="not initialized"):
        cleanup_legacy_artifacts(hub_dir, dry_run=True)

    # 2. Initialize memory/ + seed legacy markdown/ + empty knowledge_cards.sqlite3.
    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Clean Card", body="Clean Markdown body.", kind="fact")

    legacy_md = hub_dir / "markdown"
    (legacy_md / "projects").mkdir(parents=True)
    (legacy_md / "MEMORY.md").write_text("# Old Projection\n", encoding="utf-8")
    (legacy_md / "projects" / "old.md").write_text("# Old Project\n", encoding="utf-8")

    kc_db = hub_dir / "knowledge_cards.sqlite3"
    _make_empty_kc_db(kc_db, wal=False, with_links=True)

    # 3. Fail-closed when memory/ fails lint (e.g., broken link in MEMORY.md).
    orig_toc = ms.toc_path.read_text(encoding="utf-8")
    ms.toc_path.write_text(orig_toc + "\n- [Broken](user/missing.md)\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="failed lint"):
        cleanup_legacy_artifacts(hub_dir, dry_run=False)
    ms.toc_path.write_text(orig_toc, encoding="utf-8")

    # 4. Dry-run CLI reports candidates without modifying disk!
    rc_dry = cli.main(["--data-dir", str(hub_dir), "cleanup-legacy"])
    assert rc_dry == 0
    dry_res = json.loads(capsys.readouterr().out)
    assert dry_res["ok"] and dry_res["dry_run"] is True
    assert len(dry_res["candidates"]) == 2
    assert legacy_md.is_dir() and kc_db.is_file()

    # 5. Non-empty knowledge_links (even when cards & items are 0) is SKIPPED safely!
    con = sqlite3.connect(kc_db)
    con.execute("INSERT INTO knowledge_links (id) VALUES ('kl_real_1')")
    con.commit()
    con.close()
    res_nonempty_links = cleanup_legacy_artifacts(hub_dir, dry_run=True)
    assert any(s["reason"] == "non_empty_or_unreadable" for s in res_nonempty_links["skipped"])
    assert all(c["kind"] != "empty_knowledge_cards_db" for c in res_nonempty_links["candidates"])

    # Empty links, insert a card -> also skipped!
    con = sqlite3.connect(kc_db)
    con.execute("DELETE FROM knowledge_links")
    con.execute("INSERT INTO knowledge_cards (id) VALUES ('kc_real_1')")
    con.commit()
    con.close()
    res_nonempty = cleanup_legacy_artifacts(hub_dir, dry_run=True)
    assert any(s["reason"] == "non_empty_or_unreadable" for s in res_nonempty["skipped"])

    # Empty it again and run real `--yes` cleanup via CLI -> moved to backups/!
    con = sqlite3.connect(kc_db)
    con.execute("DELETE FROM knowledge_cards")
    con.commit()
    con.close()

    rc_yes = cli.main(["--data-dir", str(hub_dir), "cleanup-legacy", "--yes"])
    assert rc_yes == 0
    yes_res = json.loads(capsys.readouterr().out)
    assert yes_res["ok"] and yes_res["dry_run"] is False
    assert not legacy_md.exists()
    assert not kc_db.exists()
    backup_dir = Path(yes_res["backup_dir"])
    assert (backup_dir / "markdown" / "MEMORY.md").is_file()
    assert (backup_dir / "knowledge_cards.sqlite3").is_file()
    assert (hub_dir / "hub.sqlite3").is_file()
    assert (hub_dir / "memory" / "MEMORY.md").is_file()

    # 6. Idempotent second `--yes` cleanup returns consistent empty schema and creates no backup dir!
    rc_yes2 = cli.main(["--data-dir", str(hub_dir), "cleanup-legacy", "--yes"])
    assert rc_yes2 == 0
    yes_res2 = json.loads(capsys.readouterr().out)
    assert yes_res2["ok"] and yes_res2["dry_run"] is False
    assert yes_res2["backup_dir"] is None
    assert yes_res2["moved"] == []
    assert yes_res2["reclaimed_files"] == 0
    assert yes_res2["reclaimed_bytes"] == 0


def test_cleanup_legacy_missing_l0_db_fails_closed_unless_no_l0(tmp_path: Path, capsys):
    hub_dir = tmp_path / "hub_missing_l0"
    hub_dir.mkdir()
    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Card", body="Body text.", kind="fact")
    (hub_dir / "markdown").mkdir()
    (hub_dir / "markdown" / "MEMORY.md").write_text("# Old\n", encoding="utf-8")

    # Missing hub.sqlite3 MUST fail closed when check_l0=True!
    with pytest.raises(RuntimeError, match="Missing L0 database"):
        cleanup_legacy_artifacts(hub_dir, dry_run=True, check_l0=True)

    rc_fail = cli.main(["--data-dir", str(hub_dir), "cleanup-legacy"])
    assert rc_fail == 1
    out_fail = json.loads(capsys.readouterr().out)
    assert out_fail["ok"] is False

    # Passing --no-l0 explicitly allows cleanup without hub.sqlite3.
    rc_ok = cli.main(["--data-dir", str(hub_dir), "cleanup-legacy", "--no-l0", "--yes"])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True
    assert not (hub_dir / "markdown").exists()


def test_cleanup_legacy_refuses_symlinks_across_all_paths(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do-not-move", encoding="utf-8")

    hub_dir = tmp_path / "hub_sym"
    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Card", body="Clean body.", kind="fact")
    store = HubStore(hub_dir)
    store.close()

    # 1. Symlinked markdown/ and symlinked knowledge_cards.sqlite3-wal are skipped safely.
    (hub_dir / "markdown").symlink_to(outside)
    kc_db = hub_dir / "knowledge_cards.sqlite3"
    _make_empty_kc_db(kc_db)
    (hub_dir / "knowledge_cards.sqlite3-wal").symlink_to(outside / "secret.txt")

    res = cleanup_legacy_artifacts(hub_dir, dry_run=True)
    reasons = {(Path(s["path"]).name, s["reason"]) for s in res["skipped"]}
    assert ("markdown", "symlink_refused") in reasons
    assert ("knowledge_cards.sqlite3", "symlink_refused") in reasons
    assert res["candidates"] == []

    # 2. Symlinked backups/ raises ValueError fail-closed on real cleanup!
    (hub_dir / "markdown").unlink()
    (hub_dir / "knowledge_cards.sqlite3-wal").unlink()
    (hub_dir / "backups").symlink_to(outside)
    with pytest.raises(ValueError, match="Symlinked backups"):
        cleanup_legacy_artifacts(hub_dir, dry_run=False)
    assert kc_db.is_file()

    # 3. Symlinked hub.sqlite3 raises ValueError fail-closed when check_l0=True!
    (hub_dir / "backups").unlink()
    real_db = tmp_path / "real_hub.sqlite3"
    (hub_dir / "hub.sqlite3").rename(real_db)
    (hub_dir / "hub.sqlite3").symlink_to(real_db)
    with pytest.raises(ValueError, match="Symlinked L0 database"):
        cleanup_legacy_artifacts(hub_dir, dry_run=True, check_l0=True)


def test_cleanup_legacy_skips_live_wal_writer_without_losing_rows(tmp_path: Path):
    hub_dir = tmp_path / "hub_wal"
    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Card", body="Clean body.", kind="fact")
    store = HubStore(hub_dir)
    store.close()

    kc_db = hub_dir / "knowledge_cards.sqlite3"
    _make_empty_kc_db(kc_db, wal=True)
    assert not (hub_dir / "knowledge_cards.sqlite3-wal").exists()
    assert not (hub_dir / "knowledge_cards.sqlite3-shm").exists()

    # Repeated dry-runs on a clean WAL-mode DB MUST stay strictly read-only
    # (never creating -wal/-shm sidecars or poisoning subsequent dry-runs).
    for _ in range(2):
        dry_clean = cleanup_legacy_artifacts(hub_dir, dry_run=True)
        assert any(c["kind"] == "empty_knowledge_cards_db" for c in dry_clean["candidates"])
        assert not (hub_dir / "knowledge_cards.sqlite3-wal").exists()
        assert not (hub_dir / "knowledge_cards.sqlite3-shm").exists()

    # Open a concurrent WAL writer with an active uncommitted transaction!
    writer = sqlite3.connect(kc_db, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO knowledge_cards (id) VALUES ('kc_live_1')")

        # Dry-run MUST see active WAL and skip fail-closed!
        dry = cleanup_legacy_artifacts(hub_dir, dry_run=True)
        assert any(s["reason"] == "active_wal_or_journal" for s in dry["skipped"])
        assert all(c["kind"] != "empty_knowledge_cards_db" for c in dry["candidates"])

        # Real run MUST hit busy checkpoint / EXCLUSIVE lock and skip fail-closed!
        real = cleanup_legacy_artifacts(hub_dir, dry_run=False)
        assert any(s["reason"] == "db_busy_or_active_wal" for s in real["skipped"])
        assert real["moved"] == []
        assert real["backup_dir"] is None
        assert kc_db.is_file()

        writer.execute("COMMIT")
    finally:
        writer.close()

    # After writer commits, the inserted row MUST still be intact and DB skipped as non-empty!
    check = sqlite3.connect(kc_db)
    try:
        assert check.execute("SELECT COUNT(*) FROM knowledge_cards").fetchone()[0] == 1
    finally:
        check.close()
    after = cleanup_legacy_artifacts(hub_dir, dry_run=False)
    assert any(s["reason"] == "non_empty_or_unreadable" for s in after["skipped"])


def test_sync_markdown_memory_layer_handles_read_only_in_memory_and_corrupt_manifest(tmp_path: Path):
    # 1. In-memory store is a safe no-op.
    mem_store = HubStore(tmp_path / "inmem", in_memory=True)
    try:
        assert mem_store.sync_markdown_memory_layer() == []
        assert mem_store.sync_markdown_for_project("p") is None
        assert mem_store.sync_markdown_for_day("2026-12-23") is None
        assert mem_store.sync_markdown_for_episode("ep_1") is None
    finally:
        mem_store.close()

    # 2. Read-only store never writes to memory/.
    hub_dir = tmp_path / "hub_corrupt"
    rw_store = HubStore(hub_dir)
    rw_store.close()
    ms = MarkdownMemoryStore(hub_dir / "memory")
    ms.upsert_card(title="Card", body="Clean body.", kind="fact")
    toc_before = ms.toc_path.read_text(encoding="utf-8")

    ro_store = HubStore(hub_dir, read_only=True)
    try:
        assert ro_store.sync_markdown_memory_layer() == []
        assert ms.toc_path.read_text(encoding="utf-8") == toc_before
    finally:
        ro_store.close()

    # 3. Corrupt manifest: sync_markdown_memory_layer degrades gracefully without crashing
    #    post-commit hooks or clobbering the corrupt manifest, while cleanup_legacy_artifacts
    #    still fails closed!
    manifest_path = hub_dir / "memory" / MANIFEST_FILENAME
    manifest_path.write_text("{corrupt-json", encoding="utf-8")

    rw_store2 = HubStore(hub_dir)
    try:
        assert rw_store2.sync_markdown_memory_layer() == []
        assert manifest_path.read_text(encoding="utf-8") == "{corrupt-json"
    finally:
        rw_store2.close()

    with pytest.raises(RuntimeError, match="failed lint"):
        cleanup_legacy_artifacts(hub_dir, dry_run=True)
