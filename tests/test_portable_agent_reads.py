"""A copied index by itself cannot authorize an agent to read a cited card."""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing

import pytest

from context_hub.cli import _render_hook_context_output
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.md_memory_bridge import (
    expand_markdown_card,
    load_active_markdown_cards,
    recall_markdown_memory,
    render_markdown_hook_context,
)
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


@pytest.fixture
def cards(tmp_path):
    home = tmp_path / "original"
    with closing(HubStore(home)) as store:
        eid = store.ingest_event(
            RawEventIn(source="notes.manual", kind="note", actor="self", t_start=now_ms(),
                       content={"title": "Field guide", "text": "Select the violet marker."},
                       provenance={"connector": "fixture", "source_id": "poster"},
                       privacy={"tier": "shareable"})
        )["event"]["id"]
        ms = MarkdownMemoryStore(home / "memory")
        cited = ms.upsert_card(
            title="VioletParcel", body="Use VioletParcel for the synthetic draft.",
            evidence_ids=[eid], preload_in_toc=True,
        )
        ms.upsert_project_readme(
            project="orchid-table", display_name="VioletParcel display",
            summary="Only the source can verify its parcel.", evidence_ids=[eid], preload_in_toc=True,
        )
        manual = ms.upsert_card(title="PlainPebble", body="Uncited manual note.", preload_in_toc=True)
        ms.reindex_toc()
        assert "VioletParcel" in render_markdown_hook_context(home)
        assert "VioletParcel" in render_markdown_hook_context(home, project="orchid-table")
        assert "VioletParcel" in str(recall_markdown_memory(home, query="VioletParcel"))
    dest = tmp_path / "restored"
    shutil.copytree(home / "memory", dest / "memory")
    return home, dest, cited.id, manual.id, eid


def test_missing_raw_library_cannot_authorize_a_cited_file(cards):
    _, dest, cited, manual, _ = cards
    assert "VioletParcel" not in str(recall_markdown_memory(dest, query="VioletParcel", project="orchid-table"))
    assert {c.id for c in load_active_markdown_cards(dest)} == {manual}
    with pytest.raises(HubStoreError) as denied:
        expand_markdown_card(None, cited, data_dir=dest)
    assert denied.value.status == 403
    assert "PlainPebble" in str(expand_markdown_card(None, manual, data_dir=dest))
    assert not (dest / "hub.sqlite3").exists()


@pytest.mark.parametrize("state", ["absent", "new", "reindexed", "no_index", "damaged", "hidden"])
def test_hook_uses_current_evidence_even_with_a_fresh_index(cards, state):
    home, dest, _, _, eid = cards
    if state == "hidden":
        dest = home
        # Simulate a change to access with no changes to the cached Markdown files.
        with closing(sqlite3.connect(home / "hub.sqlite3")) as db:
            db.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (eid,))
            db.commit()
    if state in ("new", "reindexed", "no_index"):
        with closing(HubStore(dest)):
            pass
    if state == "reindexed":
        MarkdownMemoryStore(dest / "memory").reindex_toc()
    if state == "damaged":
        (dest / "hub.sqlite3").write_bytes(b"broken")
    toc = dest / "memory/MEMORY.md"
    if state == "no_index":
        toc.unlink()
    before = toc.read_bytes() if toc.exists() else None
    for fmt in ("plain", "claude", "antigravity"):
        for context in ({}, {"project": "orchid-table"}, {"cwd": dest / "orchid-table"}):
            reply = _render_hook_context_output(dest, fmt=fmt, **context)
            assert "VioletParcel" not in reply and "orchid-table" not in reply
            assert "PlainPebble" in reply
            if fmt != "plain":
                assert isinstance(json.loads(reply), dict)
    assert before == (toc.read_bytes() if toc.exists() else None)
    if state == "absent":
        assert not (dest / "hub.sqlite3").exists()


def test_uncited_notes_never_open_a_database(tmp_path, monkeypatch):
    ms = MarkdownMemoryStore(tmp_path / "memory")
    ms.upsert_card(title="PlainPebble", body="No evidence needed.")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("uncited notes require no database"))
    assert "PlainPebble" in render_markdown_hook_context(tmp_path)
    assert "PlainPebble" in render_markdown_hook_context(tmp_path, project="demo")


def test_cited_session_index_validates_linked_sources_without_rescanning_the_library(cards, monkeypatch):
    home, _, _, _, _ = cards
    monkeypatch.setattr(MarkdownMemoryStore, "_scan_all_cards", lambda *a, **kw: pytest.fail("full rescan"))
    assert "VioletParcel" in render_markdown_hook_context(home)


def test_copied_card_at_a_local_notes_path_does_not_inherit_its_grant(cards, tmp_path):
    home, _, cited, _, _ = cards
    target = tmp_path / "new"
    source = MarkdownMemoryStore(home / "memory").get_card(cited)
    ms = MarkdownMemoryStore(target / "memory")
    ms.upsert_card(title="Local note", rel_path=source.rel_path, body="New local content.")
    shutil.copy2(home / "memory" / source.rel_path, ms.root / source.rel_path)
    # Copying a second file later can make the foreign index newer than the local manifest.
    shutil.copyfile(home / "memory/MEMORY.md", ms.toc_path)
    assert "VioletParcel" not in render_markdown_hook_context(target)
    assert "VioletParcel" not in str(recall_markdown_memory(target, query="VioletParcel"))
    assert not (target / "hub.sqlite3").exists()


def test_foreign_toc_alone_cannot_substitute_another_summary_at_the_same_path(tmp_path):
    old = MarkdownMemoryStore(tmp_path / "old" / "memory")
    new = MarkdownMemoryStore(tmp_path / "new" / "memory")
    rel = "user/summary.md"
    old.upsert_card(title="FormerMarigold", rel_path=rel, body="Old title", evidence_ids=["old-source"])
    new.upsert_card(title="LiveHyacinth", rel_path=rel, body="Current title")
    shutil.copyfile(old.toc_path, new.toc_path)
    cached = new.toc_path.read_bytes()
    assert b"FormerMarigold" in cached
    actual = render_markdown_hook_context(tmp_path / "new")
    assert "FormerMarigold" not in actual and "LiveHyacinth" in actual
    assert new.toc_path.read_bytes() == cached
