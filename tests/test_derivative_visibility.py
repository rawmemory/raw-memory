"""Legacy curation that has one shareable citation must not bypass the other citations."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import create_workbench_app
from context_hub.evidence_visibility import episode_scope_sql, evidence_sql
from context_hub.mcp_server import execute_expand, execute_recall
from context_hub.models import now_ms
from context_hub.store import HubStore, HubStoreError

HIDDEN = "PineconeAuditChoice"
VISIBLE = "OrchidPolicyDraft"


@pytest.fixture
def stale(tmp_path):
    store = HubStore(tmp_path / "data")
    refs = []
    for i in range(2):
        ev = store.ingest_event(dict(
            source="voice", actor="self", kind="transcript_segment", t_start=now_ms() - 2000 + i,
            project="demo", content={"text": f"Keep a record of the customer review number {i}."},
            privacy={"tier": "shareable"}, provenance={"source_id": str(i), "connector": "fixture"},
        ), write_l0=False, sync_md=False)
        refs.append(ev["event"]["id"])
    items = [(VISIBLE, refs[:1]), (HIDDEN, refs)]
    result = store.commit_curation_batch(
        dict(
            curator_agent="test",
            memories=[dict(title=word, body=f"Choice {word}", project="demo", evidence_ids=ids)
                      for word, ids in items],
            decisions=[dict(topic=word, statement=f"Choice {word}", project="demo", evidence_ids=ids)
                       for word, ids in items],
        ), sync_md=False,
    )["committed"]
    with store._tx(True) as conn:
        # Ensure the bad record would occupy the only slot without a pre-limit check.
        conn.execute("UPDATE memories SET updated_at=updated_at+1000 WHERE id=?", (result["memories"][1],))
    try:
        yield store, refs[1], result["memories"][1], result["decisions"][1]
    finally:
        store.close()


def disrupt(store, ref, mode):
    # Change only the evidence. This models old DBs and expiry without an ingest callback.
    clause = {
        "private": "privacy_tier='local_only'",
        "deleted": "deleted=1",
        "expired": "valid_until=1",
        "receipt": "source='vault',kind='vault_receipt',connector='vault-for-agent',privacy_tier='redacted'",
        "vault_field": "source='vault.fields'",
        "invalid_voice": "event_json='{}',body_text=''",
        "malformed": "event_json='[]'",
        "unattributed": """event_json='{"context":{"capture_mode":"scheduled"}}'""",
    }[mode]
    with store._tx(True) as conn:
        conn.execute(f"UPDATE raw_events SET {clause} WHERE id=?", (ref,))


def test_citation_lookup_uses_active_metadata_and_supports_legacy_readers(stale):
    store, ref, mem, dec = stale
    with store._tx(False) as conn:
        ep = conn.execute("SELECT episode_id FROM raw_events WHERE id=?", (ref,)).fetchone()[0]
    queries = [
        (f"SELECT id FROM episodes WHERE id=? AND {episode_scope_sql()}", ep),
        (f"SELECT id FROM memories WHERE id=? AND {evidence_sql('memory')}", mem),
        (f"SELECT id FROM decisions WHERE id=? AND {evidence_sql('decision')}", dec),
    ]
    with store._tx(False) as conn:
        for sql, key in queries:
            plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, (key,))]
            assert any("SEARCH premise" in line and "idx_raw_citation_state" in line for line in plan)
            assert conn.execute(sql, (key,)).fetchone()[0] == key

    # A tombstone falls out of the partial index, but its link still blocks
    # the entire derivative. Opening an old read-only copy must behave identically.
    disrupt(store, ref, "deleted")
    with store._tx(True) as conn:
        for sql, key in queries:
            assert conn.execute(sql, (key,)).fetchone() is None
        conn.execute("DROP INDEX idx_raw_citation_state")
    legacy = HubStore(store.data_dir, read_only=True)
    try:
        with legacy._tx(False) as conn:
            assert all(conn.execute(sql, (key,)).fetchone() is None for sql, key in queries)
    finally:
        legacy.close()
    upgraded = HubStore(store.data_dir)
    try:
        with upgraded._tx(False) as conn:
            assert "idx_raw_citation_state" in {r[1] for r in conn.execute("PRAGMA index_list(raw_events)")}
            assert all(conn.execute(sql, (key,)).fetchone() is None for sql, key in queries)
    finally:
        upgraded.close()


@pytest.mark.parametrize("mode", [
    "private", "deleted", "expired", "receipt", "vault_field", "invalid_voice", "malformed", "unattributed",
])
def test_all_consumers_check_each_link_even_if_the_parent_looks_shareable(stale, mode, tmp_path):
    store, ref, mem, dec = stale
    assert HIDDEN in str(execute_recall(store, query="Choice"))
    disrupt(store, ref, mode)
    assert HIDDEN in str(store.list_memories()) and HIDDEN in str(store.list_decisions())
    assert [m["title"] for m in store.list_memories(agent=True, limit=1)] == [VISIBLE]
    assert [d["topic"] for d in store.list_decisions(agent=True)] == [VISIBLE]
    assert HIDDEN not in str(store.list_memories(agent=True, q=HIDDEN))
    assert HIDDEN not in str(store.find_similar_memories(HIDDEN, HIDDEN))
    assert HIDDEN not in str(store.search_context("Choice", agent=True, use_semantic=False))
    assert HIDDEN not in str(execute_recall(store, query="Choice", project="demo"))
    assert HIDDEN not in str(store.get_project_state("demo", agent=True))
    assert HIDDEN not in store.render_hot_memory_index(agent=True)
    for item, kind in [(mem, "memory"), (dec, "decision")]:
        with pytest.raises(HubStoreError):
            execute_expand(store, item_id=item, kind=kind, level="overview")
    assert VISIBLE in str(execute_recall(store, query="Choice"))
    store.sync_markdown_for_project("demo")
    store.sync_markdown_memory_layer()
    export_dir = tmp_path / "bundle"
    store.export_static_memory_bundle(export_dir)
    for root in (store.data_dir / "markdown", export_dir):
        output = "\n".join(f.read_text() for f in root.rglob("*.md"))
        assert HIDDEN not in output and VISIBLE in output


def test_health_flags_partially_restricted_records_without_exposing_titles(stale):
    store, ref, _, _ = stale
    assert store.get_context_health()["dimensions"]["privacy_integrity"]["metrics"]["total_leaks"] == 0
    disrupt(store, ref, "private")
    report = store.get_context_health()
    metrics = report["dimensions"]["privacy_integrity"]["metrics"]
    assert metrics["dangling_memory_leaks"] == 1
    assert metrics["dangling_decision_leaks"] == 1
    assert metrics["total_leaks"] == 2
    assert report["by_source"]["voice"]["memories_count"] == 1
    assert report["by_source"]["voice"]["decisions_count"] == 1
    assert HIDDEN not in str(report)


@pytest.mark.parametrize("mode", ["private", "deleted", "expired", "receipt", "unattributed"])
def test_atlas_agent_mode_does_not_return_titles_ids_or_evidence_paths(stale, mode):
    store, ref, mem, dec = stale
    disrupt(store, ref, mode)
    with TestClient(create_workbench_app(store.data_dir, enable_plugin_scheduler=False)) as client:
        for url in ("/api/memory/atlas", "/api/memory/graph"):
            assert HIDDEN in client.get(url).text
            for params in ({"privacy": "agent"}, {"redact_preview": True}):
                res = client.get(url, params=params)
                assert res.status_code == 200
                assert VISIBLE in res.text
                assert all(value not in res.text for value in (HIDDEN, mem, dec))
        for key, kind in ((mem, "memory"), (dec, "decision")):
            res = client.get(f"/api/memory/provenance/{key}", params={"kind": kind, "privacy": "agent"})
            assert res.status_code == 404 and HIDDEN not in res.text


@pytest.mark.parametrize("mode", ["receipt", "vault_field"])
def test_catalog_is_never_general_purpose_evidence(stale, mode):
    store, ref, _, _ = stale
    disrupt(store, ref, mode)
    with pytest.raises(HubStoreError, match="catalog"):
        store.commit_curation_batch(
            dict(
                curator_agent="test",
                memories=[dict(title="Catalog entry", body="Test", project="demo", evidence_ids=[ref])],
            ),
            sync_md=False,
        )


@pytest.mark.parametrize(("mode", "dimension", "metric"), [
    ("expired", "freshness", "expired_evidence_records"),
    ("receipt", "privacy_integrity", "catalog_only_records"),
    ("unattributed", "privacy_integrity", "restricted_voice_records"),
])
def test_health_separates_withheld_records_from_confirmed_privacy_errors(stale, mode, dimension, metric):
    store, ref, _, _ = stale
    disrupt(store, ref, mode)
    report = store.get_context_health()
    assert report["dimensions"]["retrieval_efficiency"]["metrics"]["active_memories"] == 1
    assert report["dimensions"]["privacy_integrity"]["metrics"]["total_leaks"] == 0
    assert report["dimensions"][dimension]["metrics"][metric] == 2
    assert report["by_source"]["voice"]["memories_count"] == 1
    assert report["by_source"]["voice"]["decisions_count"] == 1


def test_health_does_not_follow_redirected_markdown(stale, tmp_path):
    store, _, mem, _ = stale
    with store._tx(True) as conn:
        conn.execute("UPDATE memories SET privacy_tier='local_only' WHERE id=?", (mem,))
    index = store.markdown.root / "MEMORY.md"
    elsewhere = tmp_path / "outside.md"
    elsewhere.write_text(f"private key reference: {mem}")
    index.unlink(missing_ok=True)
    index.symlink_to(elsewhere)
    dimensions = store.get_context_health()["dimensions"]
    assert dimensions["privacy_integrity"]["metrics"]["markdown_private_leaks"] == 0
    assert dimensions["retrieval_efficiency"]["metrics"]["memory_index_lines"] == 0
    index.unlink()
    index.write_text(f"Unexpected: {mem}")
    dimensions = store.get_context_health()["dimensions"]
    assert dimensions["privacy_integrity"]["metrics"]["markdown_private_leaks"] == 1


@pytest.mark.parametrize("mode", ["private", "expired", "receipt", "unattributed"])
def test_agent_consolidation_cannot_resurrect_or_prune_blocked_derivatives(stale, mode):
    store, ref, mem, dec = stale
    with store._tx(True) as db:
        db.execute("UPDATE memories SET body=?, expires_at=? WHERE id=?",
                   (f"Yesterday I chose {HIDDEN}", now_ms() + 800000, mem))
    diff = store.record_dream_diff_batch(
        dream_run_key="demo", changes=[dict(target_kind="memory", target_id=mem, title=HIDDEN)],
    )[0]
    store.annotate_dream_diff(diff["id"], "Private feedback " + HIDDEN)
    assert HIDDEN in str(store.get_dream_status())
    disrupt(store, ref, mode)
    assert HIDDEN in str(store.get_dream_status(agent=False))
    assert HIDDEN not in str(store.get_dream_status())
    assert HIDDEN not in str(store.get_memory_lifecycle_summary(agent=True))
    assert store.list_projects(agent=True)[0]["active_decisions"] == 1
    result = store.prune_and_reindex(delete_memory_ids=[mem], retract_decision_ids=[dec])
    assert HIDDEN not in str(result)
    assert result["deleted_memories"] == result["retracted_decisions"] == []
    assert len(result["skipped"]) == 2
    assert HIDDEN in str(store.list_memories()) and HIDDEN in str(store.list_decisions())


@pytest.mark.parametrize("action", ["remember", "curate", "rewrite", "supersede", "promote"])
def test_otherwise_valid_source_is_not_a_write_grant_to_a_hidden_parent(stale, action):
    store, ref, mem, dec = stale
    fresh = store.list_memories(agent=True)[1]["evidence_ids"]
    with store._tx(True) as db:
        db.execute("UPDATE memories SET kind='preference' WHERE id=?", (mem,))
    disrupt(store, ref, "expired")
    initial = store.stats()["raw_total"]
    with pytest.raises(HubStoreError):
        if action == "remember":
            store.remember_from_agent(
                title="Updated decision", body="Temporary", source_quote="Temporary", replace_memory_id=mem
            )
        elif action == "curate":
            store.commit_curation_batch(dict(
                curator_agent="test",
                memories=[dict(id=mem, title="New", body="New fact", project="demo", evidence_ids=fresh)],
            ))
        elif action == "rewrite":
            store.correct_decision(dec, statement="Only this", evidence_ids=fresh, allow_local_only=False)
        elif action == "supersede":
            store.commit_curation_batch(dict(
                curator_agent="test",
                decisions=[dict(topic="New", statement="New", project="demo",
                                supersedes_decision_id=dec, evidence_ids=fresh)],
            ))
        else:
            store.promote_procedural_memory(mem, min_evidence_count=1, min_distinct_days=1)
    assert store.stats()["raw_total"] == initial
    assert HIDDEN in str(store.list_memories()) and HIDDEN in str(store.list_decisions())
    assert len(store.list_memories()) == len(store.list_decisions()) == 2


def test_failures_in_same_replacement_do_not_publish_a_partial_change(stale, monkeypatch):
    store, _, mem, _ = stale
    refs = store.list_memories(agent=True)[1]["evidence_ids"]
    store.sync_markdown_memory_layer()
    index = store.markdown.root / "MEMORY.md"
    before = index.read_bytes()

    def fail_delete(*args, **kwargs):
        raise HubStoreError("synthetic rollback", 409)

    monkeypatch.setattr(store, "delete_memory", fail_delete)
    with pytest.raises(HubStoreError, match="synthetic rollback"):
        store.remember_from_agent(
            title="New proposal", body="Rollback this", evidence_ids=refs, replace_memory_id=mem
        )
    assert len(store.list_memories()) == 2
    assert index.read_bytes() == before


@pytest.mark.parametrize("fail_log", [True, False])
def test_quote_log_and_dependent_views_stay_unchanged_during_failed_replacement(stale, monkeypatch, fail_log):
    store, _, mem, _ = stale
    store.sync_markdown_memory_layer()
    before = {p: p.read_bytes() for p in store.markdown.root.rglob("*.md")}
    raw_total = store.stats()["raw_total"]

    def fail(*args, **kwargs):
        raise OSError("simulate full disk")

    if fail_log:
        monkeypatch.setattr(store.raw_log, "append", fail)
    else:
        monkeypatch.setattr(store, "delete_memory", fail)
    with pytest.raises(OSError, match="full disk"):
        store.remember_from_agent(
            title="TemporaryReplacement", body="Retry later",
            source_quote="Remember the new process.", replace_memory_id=mem,
        )
    assert store.stats()["raw_total"] == raw_total
    assert not list(store.raw_log.iter_events())
    assert before == {p: p.read_bytes() for p in store.markdown.root.rglob("*.md")}
    assert HIDDEN in str(store.search_context("Choice", agent=True, use_semantic=False))
    hits = store.search_context("TemporaryReplacement", agent=True, use_semantic=False)
    assert not hits["memories"] and not hits["raw_matches"]


def test_caller_can_catch_one_replacement_error_without_committing_partial_work(stale, monkeypatch):
    store, _, mem, _ = stale
    before = store.stats()["raw_total"]

    def fail(*args, **kwargs):
        raise HubStoreError("abort within batch", 409)

    monkeypatch.setattr(store, "delete_memory", fail)
    with store.batch_write():
        with pytest.raises(HubStoreError, match="abort within batch"):
            store.remember_from_agent(
                title="Ignore this", body="Atomicity test", source_quote="Failed", replace_memory_id=mem
            )
        store.remember_from_agent(title="Published", body="Independent", source_quote="Committed")
        assert not list(store.raw_log.iter_events())
    assert len(store.list_memories()) == 3
    assert store.stats()["raw_total"] == before + 1
    assert [item["content"]["text"] for item in store.raw_log.iter_events()] == ["Committed"]
    assert "Ignore this" not in (store.markdown.root / "MEMORY.md").read_text()


def test_pending_feedback_skips_restricted_notes_before_limit_and_checks_long_snapshots(stale):
    from context_hub.curation_safety import eligible_annotations

    store, ref, mem, _ = stale
    visible, private = sorted(store.list_memories(), key=lambda m: m["id"] == mem)
    refs = visible["evidence_ids"]
    for i in range(3):
        target = visible if i < 2 else private
        evidence = refs * 8 + [ref] if i == 1 else target["evidence_ids"]
        diff = store.record_dream_diff_batch(
            dream_run_key=f"day-{i}",
            changes=[dict(target_kind="memory", target_id=target["id"], title=f"change {i}", evidence_ids=evidence)],
        )[0]
        store.annotate_dream_diff(diff["id"], f"Annotation {i}")
        with store._tx(True) as conn:
            conn.execute("UPDATE dream_diffs SET annotated_at=? WHERE id=?", (i + 10, diff["id"]))
    disrupt(store, ref, "private")
    assert [item["title"] for item in eligible_annotations(store, 1)] == ["change 0"]
    assert [item["title"] for item in eligible_annotations(store, 10)] == ["change 0"]
    assert len(store.list_pending_diff_annotations()) == 3


def test_memory_graph_reindex_drops_legacy_derivatives_with_expired_citations(stale):
    store, ref, mem, _ = stale

    def indexed():
        with store._tx(False) as conn:
            return {r[0] for r in conn.execute("SELECT item_id FROM entity_edges WHERE item_kind='memory'")}

    store.index_entity_graph(kinds=("memory",), agent=True)
    assert mem in indexed()
    disrupt(store, ref, "expired")
    for incremental in (True, False):
        store.index_entity_graph(kinds=("memory",), agent=True, incremental=incremental)
        assert mem not in indexed()
        assert len(indexed()) == 1


def test_semantic_index_rechecks_sources_after_slow_embedding(stale, monkeypatch):
    from context_hub import semantic

    store, ref, mem, _ = stale
    inputs = []

    class Vectors:
        ndim = 2
        shape = (2, 1)

        def __getitem__(self, idx):
            return memoryview(bytes(4))

    def embed(texts, **kwargs):
        inputs.extend(texts)
        disrupt(store, ref, "private")
        return Vectors()

    monkeypatch.setattr(semantic, "semantic_available", lambda: True)
    monkeypatch.setattr(semantic, "embed_texts_direct", embed)
    stats = store.index_semantic(kinds=("memory",), agent=True)
    assert HIDDEN in str(inputs)
    assert stats["indexed"]["memory"] == 1
    with store._tx(False) as conn:
        assert not conn.execute("SELECT 1 FROM semantic_vectors WHERE item_id=?", (mem,)).fetchone()
    inputs.clear()
    assert store.index_semantic(kinds=("memory",), agent=True)["indexed"]["memory"] == 0
    assert not inputs


@pytest.mark.parametrize("outgoing", [True, False])
@pytest.mark.parametrize("restriction", ["expired", "private"])
def test_agent_episode_and_queue_drop_ineligible_link_endpoints(tmp_path, outgoing, restriction):
    from contextlib import closing

    from context_hub.api import create_app

    at = now_ms()
    with closing(HubStore(tmp_path)) as hub:
        def add(key, *targets):
            hub.ingest_event({
                "id": f"ev_{key}", "episode_id": f"ep_{key}", "project": key,
                "kind": "note", "source": "notes.unit", "actor": "self", "t_start": at - 9000,
                "privacy": {"tier": "local_only" if key == "old" and restriction == "private" else "shareable"},
                "valid_until": at - 1000 if key == "old" and restriction == "expired" else None,
                "content": {"text": f"Example {key}"},
                "provenance": {"connector": "fixture", "source_id": key},
                "links": [{"target_id": f"ev_{target}", "relation": "references",
                           "evidence": HIDDEN if "old" in (key, target) else VISIBLE} for target in targets],
            })

        add("keep")
        if outgoing:
            add("old")
            add("live", "keep", "old")
        else:
            add("live", "keep")
            add("old", "live")

    app = create_app(tmp_path, allow_loopback_owner=False)
    headers = {"Authorization": f"Bearer {app.state.agent_token}"}
    with TestClient(app) as client:
        assert client.get("/api/v2/episodes/ep_old", headers=headers).status_code == 404
        for resource in ("episodes/ep_live", "curation/queue?project=live", "events/ev_live"):
            response = client.get("/api/v2/" + resource, headers=headers)
            assert response.status_code == 200
            assert VISIBLE in response.text and "ev_keep" in response.text
            assert HIDDEN not in response.text and "ev_old" not in response.text
        owner = {"Authorization": f"Bearer {app.state.owner_token}"}
        episode = client.get("/api/v2/episodes/ep_live", headers=owner).json()
        assert HIDDEN in str(episode["links"])
        if outgoing:
            assert HIDDEN in str(episode["events"][0]["links"])
