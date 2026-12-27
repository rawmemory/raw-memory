"""Force may replace an explicit export, never the owner's post-cutover decisions."""

from __future__ import annotations

import json
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from context_hub import cli, memory_layout
from context_hub.md_memory import (
    LOCK_FILENAME,
    MarkdownMemoryStore,
)
from context_hub.md_memory import (
    migrate_sqlite_to_markdown_memory as migrate,
)
from context_hub.store import HubStore, HubStoreError

TITLE = "RavenGate"
BODY = "CopperLantern"
RECEIPT = ".raw-memory-markdown-v1"
REFUSED = (ValueError, RuntimeError, FileExistsError)


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    root = tmp_path / "owner"
    for key in ("HOME", "USERPROFILE", "CFFIXED_USER_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", str(root))
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with closing(HubStore(root)) as store:
        store.remember_from_agent(
            title=TITLE,
            body=f"Check the archive against {BODY}.",
            source_quote=f"{TITLE} needs an archive check.",
        )
    assert not memory_layout.is_markdown_memory_active(root)
    return root


def _files(path):
    return {
        p.relative_to(path): p.read_bytes()
        for p in path.rglob("*")
        if not p.is_symlink() and p.is_file() and p.name != LOCK_FILENAME
    }


def _receipt(root):
    path = root / RECEIPT
    meta = path.lstat()
    assert stat.S_ISREG(meta.st_mode) and meta.st_size and not meta.st_mode & 0o077
    return meta.st_ino, meta.st_mtime_ns, path.read_bytes()


def _cutover(root):
    with closing(HubStore(root, read_only=True)) as store:
        assert migrate(store, preserve_card_ids=True)["ok"]
    ms = MarkdownMemoryStore(root / "memory")
    (card,) = ms.list_cards()
    assert BODY in card.body
    return ms, card


def _command(root, capsys, *args):
    capsys.readouterr()
    rc = cli.main(["--data-dir", str(root), *args])
    return rc, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("action", ["archived", "retracted", "deleted"])
def test_force_cli_cannot_revive_an_owner_removed_card(legacy, action, capsys):
    ms, card = _cutover(legacy)
    if action == "deleted":
        assert ms.delete_card(card.id, expected_sha256=card.sha256)
    else:
        ms.archive_card(card.id, status=action, expected_sha256=card.sha256)

    def absent():
        rc, result = _command(legacy, capsys, "recall", TITLE, "--json")
        assert rc == 0 and BODY not in str(result)

    absent()
    before = _files(ms.root), _receipt(legacy)
    rc, result = _command(legacy, capsys, "migrate-markdown-first", "--force", "--aggregate-only")
    absent()
    assert rc and result["ok"] is False
    assert (_files(ms.root), _receipt(legacy)) == before


@pytest.mark.parametrize("destination", ["default", "alias", "descendant", "aliased_descendant"])
def test_export_destination_cannot_overlap_an_edited_library(legacy, destination):
    ms, card = _cutover(legacy)
    path = ms.root / card.rel_path
    path.write_text(path.read_text().replace(BODY, "OwnerEditedByHand"))
    alias = legacy.parent / "alternate"
    alias.symlink_to(legacy, target_is_directory=True)
    target = {
        "default": None,
        "alias": alias / "memory",
        "descendant": ms.root / "projects",
        "aliased_descendant": alias / "memory" / "user" / "export",
    }[destination]
    before = _files(ms.root), _receipt(legacy)
    with closing(HubStore(legacy, read_only=True)) as store, pytest.raises(REFUSED):
        migrate(store, output_dir=target, force=True)
    assert (_files(ms.root), _receipt(legacy)) == before


def test_first_cli_migration_cannot_be_forced_over_a_later_editor_change(legacy, capsys):
    rc, result = _command(legacy, capsys, "migrate-markdown-first", "--aggregate-only")
    assert rc == 0 and result["ok"]
    ms = MarkdownMemoryStore(legacy / "memory")
    (card,) = ms.list_cards()
    path = ms.root / card.rel_path
    edited = path.read_text().replace(BODY, "NewOwnerDecision")
    assert "NewOwnerDecision" in edited
    path.write_text(edited)
    receipt = _receipt(legacy)
    with closing(HubStore(legacy, read_only=True)) as store, pytest.raises(REFUSED):
        migrate(store, force=True)
    assert path.read_text() == edited and _receipt(legacy) == receipt


def test_independent_export_backup_and_first_live_migration_stay_available(legacy):
    export = legacy.parent / "export"
    with closing(HubStore(legacy, read_only=True)) as store:
        assert migrate(store, dry_run=True)["dry_run"]
        assert not (legacy / "memory").exists()
        assert migrate(store, output_dir=export)["ok"]
        (export / "owner-note.md").write_text("Earlier export")
        previous = _files(export)
        result = migrate(store, output_dir=export, force=True)
        assert result["ok"] and _files(Path(result["backup_dir"])) == previous
        assert not (legacy / RECEIPT).exists() and not store.markdown_authority
        assert migrate(store)["ok"]
    receipt = _receipt(legacy)
    with closing(HubStore(legacy, initialize_memory=True)) as restarted:
        assert restarted.markdown_authority
    assert _receipt(legacy) == receipt


@pytest.mark.parametrize("dry_run", [True, False])
def test_even_separate_exports_cannot_read_retired_sql_after_cutover(legacy, monkeypatch, dry_run):
    _cutover(legacy)
    export = legacy.parent / "late-export"
    reads = []

    def record(action, table, *args):
        if action == sqlite3.SQLITE_READ and table in {
            "memories",
            "decisions",
            "project_profiles",
            "user_profiles",
        }:
            reads.append(table)
        return sqlite3.SQLITE_OK

    with closing(HubStore(legacy, read_only=True)) as store:
        current = store.read_snapshot

        @contextmanager
        def guarded():
            with current() as connection:
                connection.set_authorizer(record)
                try:
                    yield connection
                finally:
                    connection.set_authorizer(None)

        monkeypatch.setattr(store, "read_snapshot", guarded)
        with pytest.raises(REFUSED):
            migrate(store, output_dir=export, dry_run=dry_run)
    assert not reads and not export.exists()


@pytest.mark.parametrize("child", ["", "projects"])
def test_force_never_replaces_the_first_destination_or_its_subdirectories(legacy, child):
    target = legacy / "memory" / child
    target.mkdir(parents=True)
    original = target / "owner.txt"
    original.write_text("Unmanaged owner note")
    assert not memory_layout.is_markdown_memory_active(legacy)
    with closing(HubStore(legacy, read_only=True)) as store, pytest.raises(REFUSED):
        migrate(store, output_dir=target, force=True)
    assert original.read_text() == "Unmanaged owner note"
    assert not (legacy / RECEIPT).exists()


def test_force_cannot_send_the_previous_export_through_a_backup_symlink(legacy):
    export = legacy.parent / "selected"
    with closing(HubStore(legacy, read_only=True)) as store:
        assert migrate(store, output_dir=export)["ok"]
    original = export / "document.md"
    original.write_text("Selected archive")
    elsewhere = legacy.parent / "unselected"
    elsewhere.mkdir()
    (legacy / "backups").symlink_to(elsewhere, target_is_directory=True)
    with closing(HubStore(legacy, read_only=True)) as store, pytest.raises(REFUSED):
        migrate(store, output_dir=export, force=True)
    assert not list(elsewhere.iterdir())
    assert original.read_text() == "Selected archive"
    assert not (legacy / RECEIPT).exists()


@pytest.mark.parametrize("kind", ["memory", RECEIPT])
def test_symlinked_destination_or_receipt_cannot_publish(legacy, kind):
    other = legacy.parent / "outside"
    other.mkdir()
    (legacy / kind).symlink_to(other, target_is_directory=True)
    with closing(HubStore(legacy, read_only=True)) as store, pytest.raises(REFUSED):
        migrate(store, force=True)
    assert (legacy / kind).is_symlink() and not list(other.iterdir())
    if kind == RECEIPT:
        assert not (legacy / "memory").exists()
    else:
        assert not (legacy / RECEIPT).exists()


@pytest.mark.parametrize("concurrent_owner", [False, True])
def test_failed_publication_rolls_back_only_its_own_receipt(legacy, concurrent_owner):
    receipt = legacy / RECEIPT
    replacement = legacy.parent / "other-receipt"
    replacement.write_bytes(b"independent owner")
    with (
        pytest.raises(OSError, match="interrupted"),
        memory_layout.publishing_markdown_owner(legacy),
    ):
        _receipt(legacy)
        if concurrent_owner:
            replacement.replace(receipt)
        raise OSError("interrupted")
    if concurrent_owner:
        assert receipt.read_bytes() == b"independent owner"
    else:
        assert not receipt.exists()
        assert not memory_layout.is_markdown_memory_active(legacy)
        _cutover(legacy)


def test_late_owner_publication_wins_over_in_flight_force(legacy, monkeypatch):
    # A second process completes its approved migration while the first is
    # still checking its staging area. Do not displace the newly live library.
    prepared = legacy.parent / "ready"
    selected = legacy.parent / "old-export"
    with closing(HubStore(legacy, read_only=True)) as store:
        assert migrate(store, output_dir=selected)["ok"]
        (selected / "owner.txt").write_text("Existing export")
        assert migrate(store, output_dir=prepared, preserve_card_ids=True)["ok"]
        (prepared / "new-note.md").write_text("Only the later owner can see this")
        original = MarkdownMemoryStore.lint

        def competing_cutover(ms, **kwargs):
            report = original(ms, **kwargs)
            if prepared.exists():
                with memory_layout.publishing_markdown_owner(legacy):
                    prepared.rename(legacy / "memory")
            return report

        monkeypatch.setattr(MarkdownMemoryStore, "lint", competing_cutover)
        with pytest.raises(REFUSED):
            migrate(store, output_dir=selected, force=True)
    assert (selected / "owner.txt").read_text() == "Existing export"
    assert (legacy / "memory/new-note.md").is_file()
    assert memory_layout.is_markdown_memory_active(legacy)


@pytest.mark.parametrize("renamed", [False, True])
def test_crash_before_or_after_publication_never_reopens_retired_sql(legacy, renamed):
    # os._exit is deliberate: no exception handler or temporary directory cleanup.
    program = """
import os, sys
from pathlib import Path
from context_hub.memory_layout import publishing_markdown_owner
from context_hub.md_memory import migrate_sqlite_to_markdown_memory
from context_hub.store import HubStore
root = Path(sys.argv[1])
stage = root / '.memory-upgrade-crash' / 'memory'
store = HubStore(root, read_only=True)
migrate_sqlite_to_markdown_memory(store, output_dir=stage, preserve_card_ids=True)
with publishing_markdown_owner(root, stage=stage):
    if sys.argv[2] == 'published':
        stage.rename(root / 'memory')
    os._exit(13)
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(legacy), "published" if renamed else "preparing"],
        cwd=legacy, timeout=20,
    )
    assert result.returncode == 13
    assert memory_layout.is_markdown_memory_active(legacy)
    if renamed:
        # The volume may go offline immediately after the publisher crashes.
        (legacy / "memory").rename(legacy / "disconnected")
    with closing(HubStore(legacy, initialize_memory=True)) as store:
        assert store.markdown_authority == renamed
        assert memory_layout.markdown_memory_unavailable(legacy) == renamed
        assert not (legacy / "memory").exists()
    if renamed:
        with closing(HubStore(legacy, read_only=True)) as store, pytest.raises(REFUSED):
            migrate(store)
        (legacy / "disconnected").rename(legacy / "memory")
        assert not memory_layout.markdown_memory_unavailable(legacy)
    else:
        _cutover(legacy)
    assert len(MarkdownMemoryStore(legacy / "memory").list_cards()) == 1


def test_adopt_older_generated_index_when_manifest_is_temporarily_missing(legacy):
    _cutover(legacy)
    (legacy / RECEIPT).unlink()
    manifest = legacy / "memory" / memory_layout.MANIFEST_FILENAME
    manifest.rename(legacy / "missing")
    with closing(HubStore(legacy, initialize_memory=True)) as store:
        assert store.markdown_authority and memory_layout.markdown_memory_unavailable(legacy)
        assert not MarkdownMemoryStore(legacy / "memory").list_cards()
        (legacy / "missing").rename(manifest)
        assert len(MarkdownMemoryStore(legacy / "memory").list_cards()) == 1
        (legacy / "memory").rename(legacy / "disconnected")
        assert store.markdown_authority and memory_layout.markdown_memory_unavailable(legacy)


def test_force_does_not_move_unrelated_notes_or_another_hub(legacy):
    notes = legacy.parent / "notes"
    notes.mkdir()
    (notes / "sample.md").write_text("Manual document")
    other = legacy.parent / "other"
    with closing(HubStore(other)) as store:
        store.remember_from_agent(title=TITLE, body=BODY, source_quote="A separate library")
    _cutover(other)
    with closing(HubStore(legacy, read_only=True)) as store:
        for target in (notes, other / "memory"):
            before = _files(target)
            with pytest.raises(REFUSED):
                migrate(store, output_dir=target, force=True)
            assert _files(target) == before
    assert not (legacy / "backups").exists()


def test_pre_receipt_symlink_does_not_reactivate_the_old_ledger(legacy):
    from context_hub.md_memory_bridge import render_markdown_hook_context

    _cutover(legacy)
    (legacy / RECEIPT).unlink()
    target = legacy.parent / "notes"
    (legacy / "memory").rename(target)
    (legacy / "memory").symlink_to(target, target_is_directory=True)
    before = _files(target)
    with closing(HubStore(legacy, initialize_memory=True)) as store:
        assert memory_layout.is_markdown_memory_active(legacy)
        assert memory_layout.markdown_memory_unavailable(legacy)
        with pytest.raises(HubStoreError, match="Unsafe Markdown directory"):
            _ = store.markdown_authority
        assert not render_markdown_hook_context(legacy)
        with pytest.raises(REFUSED):
            migrate(store, output_dir=target, force=True)
    assert _files(target) == before


def test_alias_of_hub_ancestor_cannot_turn_a_protected_path_into_an_export(legacy):
    alias = legacy.with_name(legacy.name.upper())
    if not alias.exists():
        alias.symlink_to(legacy, target_is_directory=True)
    assert alias.samefile(legacy)
    with closing(HubStore(legacy, read_only=True)) as store:
        for folder in ("raw", "vault", "memory", "blobs"):
            target = alias / folder / "copy"
            with pytest.raises(REFUSED):
                migrate(store, output_dir=target)
            assert not target.exists()


@pytest.mark.parametrize("refs", [[{"id": "bad"}], ["valid", 4], "", None, [""], "absent"])
def test_damaged_citation_is_never_interpreted_as_an_uncited_card(legacy, refs):
    from context_hub.md_memory_bridge import (
        load_active_markdown_cards,
        render_markdown_hook_context,
    )

    ms, card = _cutover(legacy)
    assert TITLE in render_markdown_hook_context(legacy)
    manifest = ms.load_manifest()
    entry = manifest["entries"][card.rel_path]
    if refs == "absent":
        entry.pop("evidence_ids")
    else:
        entry["evidence_ids"] = refs
    ms.manifest_path.write_text(json.dumps(manifest))
    before = _files(ms.root)
    assert not load_active_markdown_cards(legacy)
    assert TITLE not in render_markdown_hook_context(legacy)
    with pytest.raises(ValueError, match="evidence binding"):
        ms.reindex_toc()
    assert _files(ms.root) == before
