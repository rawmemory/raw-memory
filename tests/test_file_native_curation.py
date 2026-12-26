"""The Markdown folder is the only durable Memory store after activation."""

import sqlite3
from pathlib import Path

import pytest

from context_hub import md_curation
from context_hub.md_memory import MarkdownConflictError, MarkdownMemoryStore
from context_hub.md_memory_bridge import load_active_markdown_cards, sync_sqlite_to_markdown_memory
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError


def evidence(store, seq=1, private=False):
    ts = now_ms() - 60000
    receipt = store.ingest_event(RawEventIn(
        source="ai_chat", kind="chat_turn", t_start=ts, t_end=ts, actor="self",
        project="raven", content={"title": "Priority", "text": f"Choose the morning flight {seq}."},
        context={"role": "user", "session_id": f"pilot-{seq}"},
        provenance=Provenance(connector="test", source_id=f"boarding-{seq}"),
        privacy=Privacy(tier="local_only" if private else "shareable"),
    ))
    return receipt["event"]["id"]


@pytest.fixture
def hub(tmp_path):
    store = HubStore(tmp_path)
    ms = MarkdownMemoryStore(tmp_path / "memory")
    ms.reindex_toc()
    try:
        yield store, ms, evidence(store)
    finally:
        store.close()
        assert not list(tmp_path.glob(".curation-*"))


def batch(ref):
    return {
        "curator_agent": "autodream:file-test",
        "memories": [{"kind": "preference", "title": "Flight", "body": "Pick sunrise flights", "evidence_ids": [ref]}],
        "decisions": [{"project": "raven", "topic": "Airport", "statement": "Use the east gate", "evidence_ids": [ref]}],
        "notes": "Generated text must remain out of SQL.",
    }


def snapshot(ms):
    return {p.relative_to(ms.root): p.read_bytes() for p in ms.root.rglob("*") if p.is_file()}


L3 = {"memories", "decisions", "memory_evidence", "decision_evidence", "user_profiles", "project_profiles"}


def test_durable_writes_without_legacy_tables_and_live_read(hub):
    store, ms, ref = hub
    payload = batch(ref)
    denied = []

    def guard(action, name, col, db, trigger):
        if name in L3:
            denied.append((name, col))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    with store.batch_write():
        with store._tx(False) as conn:
            conn.set_authorizer(guard)
        result = store.commit_curation_batch(payload, sync_md=False)
        saved = result["committed"]
        store.upsert_user_profile({
            "static_traits": ["Uses a small carry-on."],
            "dynamic_focus": [{"project": "raven", "text": "Visit the harbor", "expires_at": now_ms() + 30_000}],
            "updated_by": "autodream:test", "evidence_ids": [ref],
        })
        store.upsert_project_profile({
            "project": "raven", "summary": "Collect flight times.", "repos": ["test/raven"],
            "status_pointers": [{"label": "Schedule", "how_to_check": "Check the board."}],
            "updated_by": "autodream:test", "evidence_ids": [ref],
        })
        store.prune_and_reindex()
        assert not ms.list_cards()
    assert not denied
    assert len(ms.list_cards()) == 4
    card = ms.get_card(saved["memories"][0])
    assert card.body == "Pick sunrise flights"
    assert ms.get_card(saved["decisions"][0]).body == "Use the east gate"
    profile = store.get_user_profile(agent=True)
    assert profile["dynamic_focus"][0]["text"] == "Visit the harbor"
    assert profile["dynamic_focus"][0]["expires_at"] > now_ms()
    project = store.get_project_profile("raven", agent=True)
    assert project["repos"] == ["test/raven"]
    assert project["status_pointers"][0]["label"] == "Schedule"
    assert all(ref not in p.read_text() for p in ms.root.rglob("*.md"))
    assert ms.lint(l0_db_path=store.db_path)["ok"]
    assert len(ms.toc_path.read_text().splitlines()) <= 200
    with store._tx(False) as conn:
        for table in L3:
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT notes FROM curation_runs").fetchone()[0] == ""
        assert not any("sunrise" in str(tuple(row)) for row in conn.execute("SELECT * FROM dream_diffs"))
    path = ms.root / card.rel_path
    path.write_text(path.read_text().replace("sunrise", "evening"))
    sync_sqlite_to_markdown_memory(store)
    assert "evening" in ms.get_card(card.id).body
    payload["memories"][0]["id"] = card.id
    with pytest.raises(HubStoreError, match="protected"):
        store.commit_curation_batch(payload)


def test_expiry_schedule_replay_and_proposals(hub):
    store, ms, ref = hub
    payload = batch(ref)
    payload["memories"][0]["expires_at"] = now_ms() - 1000
    payload["decisions"][0]["valid_at"] = now_ms() + 60_000
    first = store.commit_curation_batch(payload)["committed"]
    second = store.commit_curation_batch(payload)["committed"]
    assert first["decisions"] and first["memories"]
    assert not second["decisions"] and not second["memories"]
    assert not load_active_markdown_cards(store.data_dir)
    assert "sunrise" not in ms.toc_path.read_text()
    assert "Airport" not in ms.toc_path.read_text()
    ref2 = evidence(store, 2)
    tentative = batch(ref2)
    tentative.pop("decisions")
    tentative["memories"][0].update(tags=["tentative"], title="Unconfirmed travel rule")
    tentative["memories"][0].pop("expires_at", None)
    pending = store.commit_curation_batch(tentative)["committed"]
    assert pending["pending_review"] == pending["memories"]
    assert ms.get_card(pending["memories"][0]).status == "needs_review"
    assert "Unconfirmed travel rule" not in ms.toc_path.read_text()
    ms.archive_card(pending["memories"][0])
    tentative["memories"][0].update(tags=[], body="Rephrasing a dismissed proposal")
    assert not store.commit_curation_batch(tentative)["committed"]["memories"]
    assert not load_active_markdown_cards(store.data_dir)


def test_restricted_data_and_invalid_markdown_never_publish(hub):
    store, ms, ref = hub
    before = snapshot(ms)
    private = evidence(store, 2, private=True)
    with pytest.raises(HubStoreError) as err:
        store.commit_curation_batch(batch(private), allow_local_only=True)
    assert err.value.status == 403
    payload = batch(ref)
    payload["memories"][0]["body"] = f"Raw reference {ref}"
    with pytest.raises(HubStoreError):
        store.commit_curation_batch(payload)
    assert before == snapshot(ms)
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM curation_runs").fetchall()


def test_reject_stale_and_rollback_earlier_writes(hub):
    store, ms, ref = hub
    owner = ms.upsert_card(title="Packing", body="Pack light.")
    path = ms.root / owner.rel_path
    original = path.read_bytes()
    with pytest.raises(MarkdownConflictError), store.batch_write():
        store.commit_curation_batch(batch(ref))
        path.write_bytes(original + b"\nOwner changed this externally.\n")
    assert path.read_bytes().endswith(b"externally.\n")
    assert [c.id for c in ms.list_cards()] == [owner.id]
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM curation_runs").fetchall()


def test_publish_failure_reverses_files_and_database(hub, monkeypatch):
    store, ms, ref = hub
    before = snapshot(ms)
    replace = md_curation._replace

    def fail(ms, key, old, new):
        if key == ms.manifest_path.name:
            raise OSError("simulated unavailable volume")
        replace(ms, key, old, new)

    monkeypatch.setattr(md_curation, "_replace", fail)
    with pytest.raises(OSError, match="volume"):
        store.commit_curation_batch(batch(ref))
    assert snapshot(ms) == before
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM curation_runs").fetchall()


def test_commit_failure_after_file_publication_rolls_back_both(hub):
    store, ms, ref = hub
    before = snapshot(ms)
    with pytest.raises(sqlite3.IntegrityError), store.batch_write():
        store.commit_curation_batch(batch(ref))
        with store._tx(True) as conn:
            conn.execute("CREATE TABLE guard (v REFERENCES raw_events(id) DEFERRABLE INITIALLY DEFERRED)")
            conn.execute("INSERT INTO guard VALUES ('absent')")
    assert before == snapshot(ms)
    with store._tx(False) as conn:
        assert conn.execute("SELECT count(*) FROM curation_runs").fetchone()[0] == 0


def test_new_target_symlink_cannot_escape(hub, tmp_path: Path):
    store, ms, ref = hub
    outside = tmp_path / "untouched.md"
    outside.write_text("Unmanaged note")
    with pytest.raises(ValueError), store.batch_write():
        result = store.commit_curation_batch(batch(ref))
        rel = result["markdown_updated"][0]
        path = ms.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(outside)
    assert outside.read_text() == "Unmanaged note"
    assert not ms.list_cards()
