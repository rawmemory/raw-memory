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


def test_failed_markdown_publish_does_not_append_manual_evidence(hub, monkeypatch):
    from context_hub.md_memory_bridge import remember_to_markdown

    store, ms, _ = hub
    written = []
    before = snapshot(ms)
    monkeypatch.setattr(store.raw_log, "append", written.append)

    def fail(*args):
        raise OSError("simulated unavailable volume")

    monkeypatch.setattr(md_curation, "_replace", fail)
    with pytest.raises(OSError, match="volume"):
        remember_to_markdown(store, title="Preference", body="Morning", source_quote="Prefer morning departures")
    assert snapshot(ms) == before and not written
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM raw_events WHERE kind='agent_memory_quote'").fetchall()


@pytest.mark.parametrize("authority", ["observed", "assistant_suggested"])
def test_unconfirmed_decisions_require_explicit_owner_review(hub, authority):
    from context_hub import context_brief
    from context_hub.md_memory_bridge import expand_markdown_card

    store, ms, ref = hub
    proposal = {**batch(ref)["decisions"][0], "authority": authority}
    data = store.commit_curation_batch({"curator_agent": "owner", "decisions": [proposal]})
    [did] = data["committed"]["decisions"]
    assert ms.get_card(did).status == "needs_review"
    assert did in data["committed"]["pending_review"]
    assert proposal["statement"] not in (ms.root / "MEMORY.md").read_text()
    assert not store.list_decisions(agent=True)
    assert not any(item["type"] == "decision" for item in context_brief.build_brief(store)["items"])
    with pytest.raises(HubStoreError):
        expand_markdown_card(store, did)


@pytest.mark.parametrize("state", ["archived", "retracted"])
def test_forgotten_card_cannot_be_reopened_by_id_in_agent_mode(hub, state):
    from context_hub.md_memory_bridge import expand_markdown_card

    store, ms, ref = hub
    entry = ms.upsert_card(title="Reminder", body="Private draft", kind="fact", evidence_ids=[ref])
    assert expand_markdown_card(store, entry.id)["record"]["body"] == "Private draft"
    removed = ms.archive_card(entry.id, status=state)
    assert ms.get_card(entry.id).rel_path == removed.rel_path
    for key in [entry.id, removed.rel_path]:
        with pytest.raises(HubStoreError):
            expand_markdown_card(store, key)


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


def test_review_is_live_and_never_falls_back_to_stale_feed_text(hub):
    from context_hub.curation_safety import eligible_annotations

    store, ms, ref = hub
    with store.batch_write():
        saved = store.commit_curation_batch(batch(ref))["committed"]
        store.prune_and_reindex()
    data = store.list_dream_diffs()
    assert data["total_items"] == 2
    item = next(x for x in data["batches"][0]["items"] if x["target_kind"] == "memory")
    assert item["body"] == "Pick sunrise flights"
    assert item["after_snapshot"] == ""
    store.annotate_dream_diff(item["id"], "Please verify the location.")
    assert eligible_annotations(store, 20)[0]["title"] == "Flight"
    path = ms.root / ms.get_card(saved["memories"][0]).rel_path
    path.write_text(path.read_text().replace("sunrise", "evening"))
    assert not eligible_annotations(store, 20)
    assert "sunrise" not in str(store.list_dream_diffs())
    with pytest.raises(HubStoreError) as err:
        store.revert_dream_diff(item["id"])
    assert err.value.status == 409
    assert "evening" in path.read_text()


def test_revert_recovers_markdown_version_without_snapshot_in_sql(hub):
    store, ms, ref = hub
    payload = batch(ref)
    del payload["decisions"]
    with store.batch_write():
        mid = store.commit_curation_batch(payload)["committed"]["memories"][0]
        store.prune_and_reindex()
    payload["memories"][0].update(id=mid, body="Choose the boat.")
    with store.batch_write():
        store.commit_curation_batch(payload)
        store.prune_and_reindex()
    data = store.list_dream_diffs()
    assert data["total_items"] == 1
    item = data["batches"][0]["items"][0]
    assert item["body"] == "Choose the boat."
    assert ms.get_card(mid).body == "Choose the boat."
    result = store.revert_dream_diff(item["id"])
    assert result["action_taken"] == "restored_previous_memory_body"
    assert ms.get_card(mid).body == "Pick sunrise flights"
    with store._tx(False) as conn:
        rows = [tuple(row) for row in conn.execute("SELECT * FROM dream_diffs")]
    assert "sunrise" not in str(rows) and "Choose the boat" not in str(rows)
    assert store.revert_dream_diff(item["id"])["action_taken"] == "already_reverted"


def test_product_initialization_fresh_and_legacy_boundaries(tmp_path):
    from contextlib import closing

    new = tmp_path / "fresh"
    legacy = tmp_path / "existing"
    with closing(HubStore(new, initialize_memory=True)) as store:
        assert store.markdown_authority
        assert (new / "memory" / "MEMORY.md").is_file()
        assert not (new / "markdown").exists()
        ref = evidence(store)
        store.commit_curation_batch(batch(ref))
        assert store.list_decisions(agent=True)[0]["statement"] == "Use the east gate"
        assert store.list_memories(agent=True)[0]["body"] == "Pick sunrise flights"
    with closing(HubStore(legacy)) as store:
        store.commit_curation_batch(batch(evidence(store)))
    with closing(HubStore(legacy, initialize_memory=True)) as store:
        assert not store.markdown_authority
        assert store.list_memories(agent=True)[0]["body"] == "Pick sunrise flights"
        assert not (legacy / "memory").exists()
    with closing(HubStore(legacy, initialize_memory=True, read_only=True)) as store:
        assert not store.markdown_authority


def test_owner_actions_cannot_reach_retired_sql_and_preserve_history(hub):
    store, ms, ref = hub
    payload = batch(ref)
    mem = store.save_manual_memory(payload["memories"][0])
    edited = store.save_manual_memory({
        **payload["memories"][0], "id": mem["id"], "body": "Morning departures", "expected_revision": 1,
    })
    assert edited["revision"] == 2
    with pytest.raises(HubStoreError, match="revision"):
        store.save_manual_memory({**payload["memories"][0], "id": mem["id"], "expected_revision": 1})
    store.delete_memory(mem["id"])
    assert ms.get_card(mem["id"]).status == "archived"
    did = store.commit_curation_batch({**payload, "memories": []})["committed"]["decisions"][0]
    new = store.correct_decision(did, statement="Use the west gate", evidence_ids=[ref])
    assert ms.get_card(did).superseded_by == new["id"]
    assert ms.get_card(did).status == "superseded"
    assert new["statement"] == "Use the west gate"
    with pytest.raises(HubStoreError):
        store.correct_decision(new["id"], statement="Try a guess", evidence_ids=[ref], author="agent")
    store.retract_decision(new["id"])
    assert ms.get_card(new["id"]).status == "retracted"
    assert not store.list_memories(agent=True) and not store.list_decisions(agent=True)
    with store._tx(False) as conn:
        assert all(not conn.execute(f"SELECT 1 FROM {table}").fetchall() for table in L3)


def test_review_guard_survives_archive_hard_delete_and_reindex(hub):
    store, ms, ref = hub
    pending = ms.upsert_card(title="Proposed", body="Verify this", author="agent",
                             kind="decision", status="needs_review", evidence_ids=[ref])
    archived = ms.archive_card(pending.id)
    with store._tx(False) as conn:
        assert store.review_sources(conn, {ref}) == {ref}
    ms.delete_card(archived.id)
    ms.reindex_toc()
    with store._tx(False) as conn:
        assert store.review_sources(conn, {ref}) == {ref}
    with pytest.raises(HubStoreError):
        store.commit_curation_batch(batch(ref))


def test_file_search_ignores_retired_tables_and_dormant_memory_vectors(hub, monkeypatch):
    from context_hub import semantic

    store, ms, ref = hub
    saved = store.commit_curation_batch(batch(ref), sync_md=False)["committed"]
    another = evidence(store, 2)
    denied = []

    def guard(action, name, col, db, trigger):
        if name in L3 | {"memories_fts", "decisions_fts"}:
            denied.append((name, col))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def unexpected_model_probe():
        pytest.fail("A retired memory vector triggered model loading")

    monkeypatch.setattr(semantic, "semantic_available", unexpected_model_probe)
    with store.batch_write():
        with store._tx(True) as conn:
            conn.execute(
                """INSERT INTO semantic_vectors
                   (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                   VALUES ('memory','obsolete',?,1,'obsolete',?,?)""",
                (semantic.DEFAULT_EMBED_MODEL, bytes(4), now_ms()),
            )
            conn.set_authorizer(guard)
        decision = store.search_context("east gate", project="raven", agent=True)
        assert [d["id"] for d in decision["decisions"]] == saved["decisions"]
        found = store.search_context("sunrise flights", agent=True)
        assert [m["id"] for m in found["memories"]] == saved["memories"]
        memory = store.expand(saved["memories"][0], kind="memory", agent=True, level="raw")
        assert memory["record"]["evidence"][0]["id"] == ref
        expanded = store.expand(saved["decisions"][0], kind="decision", agent=True)
        assert expanded["record"]["statement"] == "Use the east gate"
        direct = store.get_context_pack(query="sunrise flights", agent=True)
        assert [m["id"] for m in direct["memories"]] == saved["memories"]
        raw = store.get_context_pack(query="morning flight", project="raven", agent=True)
        assert another in {item["id"] for item in raw["raw_evidence"]}
    assert not denied
    assert ms.get_card(saved["memories"][0]).status == "active"
