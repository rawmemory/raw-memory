"""File-native owner actions, version conflicts, source gates and undo, using synthetic data."""

import sqlite3
from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from context_eval.workbench_channels_vault import build_channels_and_vault_router
from context_eval.workbench_dream import build_dream_router, compute_today_pulse
from context_eval.workbench_feed_diffs import build_feed_diffs_router
from context_hub import md_curation
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore, HubStoreError

TIMELINE = "/api/timeline/memory"
SOURCE = "/api/channels/source/event/promote"
CHAT = "/api/channels/chat/distill"
PULSE = "/api/v1/today/pulse"
FEED = "/api/v1/feed/memory-diffs"
NOTE = {"title": "Travelling light", "body": "Take a cabin bag."}
LEGACY = {
    "memories", "decisions", "memory_evidence", "decision_evidence", "memories_fts", "decisions_fts",
}


def raw(store, key, *, tier="shareable"):
    return store.ingest_event(RawEventIn(
        source="ai_chat", kind="chat_turn", t_start=now_ms() - 5000, actor="self",
        content={"title": "Travel", "text": f"Take a cabin bag for trip {key}."},
        context={"role": "user", "session_id": f"trip-{key}"}, project="polar",
        provenance=Provenance(connector="sample", source_id=f"pilot-{key}"),
        privacy=Privacy(tier=tier),
    ))["event"]["id"]


def link_episode(store, *refs):
    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO episodes(id, title, primary_source, t_start, t_end, status, privacy_tier,
                                     created_at, updated_at, project)
               VALUES('ep_synthetic','Travel','ai_chat',1,1,'pending_curation','shareable',1,1,'polar')"""
        )
        conn.executemany(
            "INSERT INTO episode_events(episode_id,raw_id) VALUES('ep_synthetic',?)",
            [(ref,) for ref in refs],
        )
    return "ep_synthetic"


def snapshot(ms):
    return {p.relative_to(ms.root): p.read_bytes() for p in ms.root.rglob("*") if p.is_file()}


@pytest.fixture
def wb(tmp_path):
    store = HubStore(tmp_path)
    ms = MarkdownMemoryStore(tmp_path / "memory")
    ms.reindex_toc()
    app = FastAPI()
    app.include_router(build_channels_and_vault_router(tmp_path, store, allow_collector_probes=False))
    app.include_router(build_dream_router(store))
    app.include_router(build_feed_diffs_router(store))
    try:
        with TestClient(app) as client:
            yield client, store, ms, raw(store, "A")
    finally:
        store.close()
        assert not list(tmp_path.glob(".curation-*"))


def post(client, endpoint, **fields):
    response = client.post(endpoint, json=fields)
    assert response.status_code == 200, response.text
    return response.json()


def change(client, action, card, **changes):
    return post(
        client, TIMELINE + "/" + action, artifact_type=card["artifact_type"],
        target_id=card["id"], expected_sha256=card["sha256"], **changes,
    )


def test_no_sql_artifacts_full_lifecycle_and_active_revision(wb, monkeypatch):
    client, store, ms, ref = wb
    seen = []
    original = store._transaction

    def guard(op, table, column, db, trigger):
        # SQLite probes both child foreign keys when inserting a new raw event.
        if op == sqlite3.SQLITE_READ and table in {"decision_evidence", "memory_evidence"} and column == "raw_id":
            return sqlite3.SQLITE_OK
        if table in LEGACY:
            seen.append((op, table))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    @contextmanager
    def restricted(*args, **kwargs):
        with original(*args, **kwargs) as conn:
            conn.set_authorizer(guard)
            conn.set_trace_callback(lambda sql: seen.append(sql) if any(
                f"FROM {table}" in sql for table in ("memory_evidence", "decision_evidence")
            ) else None)
            yield conn

    monkeypatch.setattr(store, "_transaction", restricted)
    monkeypatch.setattr(store, "sync_markdown_memory_layer", lambda: pytest.fail("legacy mirror"))
    item = post(client, TIMELINE + "/create", **NOTE, target_type="procedure", scope="ephemeral")
    assert item["id"] == item["md_card_id"]
    card = ms.get_card(item["id"])
    assert card.kind == "workflow" and card.author == "owner" and card.expires_at_ms > now_ms()
    assert card.evidence_ids == item["evidence_ids"] and card.sha256 == item["sha256"]
    assert len(ms.list_cards()) == 1
    edited = change(client, "annotate", item, note="Add a coat", append_note=True, tags=["#winter"])
    assert edited["revision"] == 2 and edited["id"] == item["id"]
    assert ms.get_card(item["id"]).body.endswith("[批注] Add a coat")
    assert ms.get_card(item["id"]).expires_at_ms == card.expires_at_ms
    assert ms.get_card(item["id"]).tags == ["winter"]
    rev = client.get(TIMELINE, params={"range": "all", "kind": "memory"}).json()["items"][0]
    assert rev["revision"] == 2 and rev["sha256"] == edited["sha256"]
    with store._tx(False) as conn:
        pulse = compute_today_pulse(conn, data_dir=store.data_dir)
        assert pulse["recall"]["total_recalls"] is None
        for key in ("recent_feed", "recent_memories", "echoes"):
            assert pulse[key][0]["revision"] == 2 and pulse[key][0]["sha256"] == rev["sha256"]
    with pytest.raises(HubStoreError):
        store.save_manual_memory(
            {**NOTE, "id": item["id"], "evidence_ids": [ref]}, author="agent", allow_local_only=False,
        )
    held = change(client, "feedback", edited, verdict="over_extrapolated")
    assert held["action_applied"] == "quarantined_needs_review"
    assert not ms.list_cards()
    verified = change(client, "feedback", held, verdict="accurate")
    assert verified["action_applied"] == "verified"
    removed = change(client, "feedback", verified, verdict="noise")
    assert removed["action_applied"] == "deleted"
    assert ms.get_card(item["id"]).status == "archived" and not ms.list_cards()
    revived = change(client, "restore", removed)
    active = ms.get_card(item["id"])
    assert active.status == "active" and revived["sha256"] == active.sha256
    assert active.preload_in_toc and "Add a coat" in active.body
    assert not seen


def test_decision_correction_keeps_history_and_cannot_resurrect_it(wb):
    client, store, ms, ref = wb
    old = post(client, SOURCE, **NOTE, event_id=ref, target_type="decision", scope="project")
    new = change(client, "annotate", old, body="Use the train.")
    before, after = ms.get_card(old["id"]), ms.get_card(new["id"])
    assert before.status == "superseded" and before.superseded_by == after.id
    assert after.supersedes == before.id == new["superseded_from"]
    assert after.author == "owner" and after.project == "polar"
    assert after.evidence_ids == before.evidence_ids == [ref]
    rejected = client.post(TIMELINE + "/restore", json={
        "artifact_type": "decision", "target_id": before.id, "expected_sha256": before.sha256,
    })
    assert rejected.status_code == 409
    gone = change(client, "feedback", new, verdict="stale")
    assert gone["action_applied"] == "retracted" and not ms.list_cards()
    change(client, "restore", gone)
    assert ms.list_cards()[0].body == "Use the train."
    with store._tx(False) as conn:
        assert all(not conn.execute(f"SELECT 1 FROM {table}").fetchone() for table in LEGACY)


def test_sha_required_even_if_revision_matches_and_no_touch_on_external_edit(wb):
    client, store, ms, ref = wb
    c = post(client, SOURCE, **NOTE, event_id=ref)
    path = ms.root / c["md_rel_path"]
    path.write_text(path.read_text() + "\nOwner edited elsewhere.\n")
    latest = ms.get_card(c["id"])
    assert latest.sha256 != c["sha256"]
    initial = snapshot(ms)
    base = {"artifact_type": "memory", "target_id": c["id"]}
    for versions in ({}, {"expected_revision": 1}, {"expected_sha256": c["sha256"]},
                     {"expected_sha256": latest.sha256, "expected_revision": 9}):
        r = client.post(TIMELINE + "/annotate", json={**base, **versions, "body": "Do not overwrite."})
        assert r.status_code == 409
    for versions in ({}, {"expected_sha256": c["sha256"]}):
        r = client.post(TIMELINE + "/feedback", json={**base, **versions, "verdict": "noise"})
        assert r.status_code == 409
    assert snapshot(ms) == initial
    post(client, TIMELINE + "/annotate", **base, expected_sha256=latest.sha256, tags=["updated"])
    assert "Owner edited elsewhere." in ms.get_card(c["id"]).body


def test_mixed_chat_sources_no_partial_writes_upgrades_or_missing_evidence(wb):
    client, store, ms, ref = wb
    other = raw(store, "B", tier="local_only")
    ep = link_episode(store, ref, other)
    before = snapshot(ms)
    for missing in (other, "unknown", ""):
        rejected = client.post(CHAT, json={"items": [
            {**NOTE, "evidence_ids": [ref]},
            {**NOTE, "target_type": "decision", "evidence_ids": [ref, missing], "promote_evidence": True},
        ]})
        assert rejected.status_code == 403
    assert client.post(SOURCE, json={**NOTE, "event_id": other, "promote_evidence": True}).status_code == 403
    assert client.post(TIMELINE + "/create", json={**NOTE, "source_episode_id": ep}).status_code == 403
    assert client.post(TIMELINE + "/create", json={**NOTE, "source_episode_id": "unknown"}).status_code == 404
    assert client.post(TIMELINE + "/create", json={**NOTE, "privacy_tier": "local_only"}).status_code == 403
    assert snapshot(ms) == before
    assert not (store.data_dir / "eval" / "human_adjudications.jsonl").exists()
    with store._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 2
        assert conn.execute("SELECT privacy_tier FROM raw_events WHERE id=?", (other,)).fetchone()[0] == "local_only"
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep,)).fetchone()[0] == "pending_curation"


def record_diff(store, ref, *, update=False, decision=False):
    payload = {"curator_agent": "autodream:sample", "memories": [{**NOTE, "kind": "fact", "evidence_ids": [ref]}]}
    if decision:
        payload = {"curator_agent": "autodream:sample", "decisions": [{
            "topic": NOTE["title"], "project": "polar", "statement": NOTE["body"], "evidence_ids": [ref],
        }]}
    with store.batch_write():
        saved = store.commit_curation_batch(payload)["committed"]
        store.prune_and_reindex()
    target = saved["decisions" if decision else "memories"][0]
    if update:
        payload["memories"][0].update(id=target, body="Bring the larger suitcase.")
        with store.batch_write():
            store.commit_curation_batch(payload)
            store.prune_and_reindex()
    diff = store.list_dream_diffs()["batches"][0]["items"][0]
    return diff["id"], target


@pytest.mark.parametrize("scenario", ["added", "updated", "decision"])
def test_feed_revert_and_owner_undo_are_versioned_and_keep_text_out_of_sql(wb, scenario):
    client, store, ms, ref = wb
    key, target = record_diff(store, ref, update=scenario == "updated", decision=scenario == "decision")
    original = ms.get_card(target)
    response = post(client, FEED + f"/{key}/revert")
    changed = ms.get_card(target)
    assert response["sha256"] == changed.sha256 != original.sha256
    if scenario == "updated":
        assert changed.body == NOTE["body"] and changed.status == "active"
    else:
        assert changed.status == ("retracted" if scenario == "decision" else "archived")
    undo = {
        "expected_sha256": changed.sha256, "diff_id": key, "target_id": target,
        "artifact_type": "decision" if scenario == "decision" else "memory",
    }
    for override in ({"diff_id": "wrong"}, {"target_id": "wrong"}, {"expected_sha256": original.sha256}):
        assert client.post(TIMELINE + "/restore", json={**undo, **override}).status_code == 409
        assert ms.get_card(target).sha256 == changed.sha256
    restored = post(client, TIMELINE + "/restore", **undo)
    assert restored["diff"]["status"] == "pending"
    after = ms.get_card(target)
    assert after.author == "owner" and after.status == "active"
    assert after.body == original.body and after.evidence_ids == [ref]
    assert restored["sha256"] == after.sha256
    assert client.post(TIMELINE + "/restore", json=undo).status_code == 409
    assert store.list_dream_diffs()["batches"][0]["items"][0]["body"] == original.body
    with store._tx(False) as conn:
        receipts = str([tuple(row) for row in conn.execute("SELECT * FROM dream_diffs")])
    assert NOTE["body"] not in receipts and "larger suitcase" not in receipts


def test_feed_undo_refuses_withdrawal_and_tampered_version(wb):
    client, store, ms, ref = wb
    key, target = record_diff(store, ref, update=True)
    response = post(client, FEED + f"/{key}/revert")
    undo = {"target_id": target, "artifact_type": "memory", "diff_id": key, "expected_sha256": response["sha256"]}
    newer = next(c for c in ms.list_cards(include_archived=True) if c.body == "Bring the larger suitcase.")
    path = ms.root / newer.rel_path
    original = path.read_text()
    path.write_text(original + "\nA different person edited this.\n")
    assert client.post(TIMELINE + "/restore", json=undo).status_code == 409
    path.write_text(original)
    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (ref,))
    assert client.post(TIMELINE + "/restore", json=undo).status_code == 403
    assert ms.get_card(target).body == NOTE["body"]


def test_unchanged_pulse_cache_expires_with_source_and_card(wb, monkeypatch):
    from context_eval import workbench_dream
    from context_hub import evidence_visibility, md_memory

    client, store, ms, ref = wb
    clock = now_ms()
    real_datetime = workbench_dream.datetime.datetime

    class Clock(real_datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock / 1000, tz)

    with store._tx(True) as conn:
        conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (clock + 60_000, ref))
    ms.upsert_card(**NOTE, evidence_ids=[ref])
    ms.upsert_card(title="Expired by file", body="Pick a seat.", expires_at_ms=clock + 120_000)
    ms.upsert_card(title="Scheduled", body="Get a ticket.", valid_at_ms=clock + 180_000)
    monkeypatch.setattr(workbench_dream.datetime, "datetime", Clock)
    monkeypatch.setattr(evidence_visibility, "now_ms", lambda: clock)
    monkeypatch.setattr(md_memory, "now_ms", lambda: clock)
    assert len(client.get(PULSE).json()["recent_feed"]) == 2
    clock += 61_000
    assert [x["title"] for x in client.get(PULSE).json()["recent_feed"]] == ["Expired by file"]
    clock += 60_000
    assert client.get(PULSE).json()["recent_feed"] == []
    clock += 60_000
    assert [x["title"] for x in client.get(PULSE).json()["recent_feed"]] == ["Scheduled"]


def test_cited_raw_is_never_tombstoned_even_after_archive(wb):
    client, store, ms, ref = wb
    with store._tx(True) as conn:
        conn.execute(
            "UPDATE raw_events SET source='im.demo', kind='notification_message', body_text='One suitcase' WHERE id=?",
            (ref,),
        )
    other = raw(store, "B")
    with store._tx(True) as conn:
        conn.execute(
            """UPDATE raw_events SET source='im.demo', kind='message', body_text='One suitcase',
               event_json=json_set(event_json, '$.context.session_id','trip-A') WHERE id=?""", (other,)
        )
    promoted = post(client, SOURCE, **NOTE, event_id=ref)
    change(client, "feedback", promoted, verdict="noise")
    post(client, "/api/channels/chat/dedupe", source="im.demo", dry_run=False)
    with store._tx(False) as conn:
        assert conn.execute("SELECT deleted FROM raw_events WHERE id=?", (ref,)).fetchone()[0] == 0


@pytest.mark.parametrize("restriction", ["expired", "deleted", "locked", "private", "malformed"])
def test_recheck_evidence_at_create_edit_and_restore(wb, restriction):
    client, store, ms, ref = wb
    item = post(client, SOURCE, **NOTE, event_id=ref)
    extra = post(client, SOURCE, title="Second", body="Take socks.", event_id=ref)
    archived = change(client, "feedback", extra, verdict="stale")
    sql = {
        "expired": "valid_until=1", "deleted": "deleted=1",
        "locked": "event_json=json_set(event_json, '$.privacy.locked', 1)",
        "private": "privacy_tier='local_only'", "malformed": "event_json='[]'",
    }[restriction]
    with store._tx(True) as conn:
        conn.execute(f"UPDATE raw_events SET {sql} WHERE id=?", (ref,))
    before = snapshot(ms)
    for path, body in [
        (SOURCE, {**NOTE, "event_id": ref, "promote_evidence": True}),
        (TIMELINE + "/annotate", {"target_id": item["id"], "expected_sha256": item["sha256"],
                                  "artifact_type": "memory", "body": "Changed"}),
        (TIMELINE + "/restore", {"target_id": archived["id"], "expected_sha256": archived["sha256"],
                                 "artifact_type": "memory"}),
    ]:
        assert client.post(path, json=body).status_code == 403
    assert snapshot(ms) == before
    if restriction in {"expired", "deleted", "private"}:
        assert not client.get(PULSE).json()["recent_feed"]
        assert not client.get(TIMELINE, params={"range": "all", "kind": "memory"}).json()["items"]


def test_explicit_redaction_scope_episode_and_no_upgrade(wb):
    client, store, ms, ref = wb
    another = raw(store, "B", tier="redacted")
    ep = link_episode(store, ref, another)
    created = post(client, TIMELINE + "/create", **NOTE, source_episode_id=ep, scope="project")
    assert set(created["evidence_ids"]) == {ref, another}
    assert created["privacy_tier"] == "redacted"
    assert ms.get_card(created["id"]).project == "polar"
    promoted = post(client, SOURCE, **NOTE, event_id=ref, privacy_tier="redacted")
    assert promoted["privacy_tier"] == "redacted"
    result = post(client, CHAT, items=[{**NOTE, "evidence_ids": [another], "promote_evidence": True}])
    assert result["created"][0]["privacy_tier"] == "redacted"
    assert client.get(PULSE).json()["recent_feed"][0]["privacy"] == "redacted"
    with store._tx(False) as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep,)).fetchone()[0] == "curated"
        assert conn.execute("SELECT COUNT(*) FROM raw_events").fetchone()[0] == 2
        assert conn.execute("SELECT privacy_tier FROM raw_events WHERE id=?", (another,)).fetchone()[0] == "redacted"


def test_publication_failure_rolls_back_batch_and_receipts(wb, monkeypatch):
    client, store, ms, ref = wb
    ep = link_episode(store, ref)
    before = snapshot(ms)
    original = md_curation._replace

    def fail_manifest(target, key, old, new):
        if key == ".raw-memory-manifest.json":
            raise OSError("synthetic disk error")
        original(target, key, old, new)

    monkeypatch.setattr(md_curation, "_replace", fail_manifest)
    r = client.post(CHAT, json={"items": [
        {**NOTE, "evidence_ids": [ref]},
        {**NOTE, "target_type": "decision", "evidence_ids": [ref]},
    ]})
    assert r.status_code == 503 and "synthetic" not in r.text
    raw_before = list(store.raw_log.iter_events())
    manual = client.post(TIMELINE + "/create", json=NOTE)
    assert manual.status_code == 503
    assert list(store.raw_log.iter_events()) == raw_before
    assert snapshot(ms) == before
    assert not (store.data_dir / "eval" / "human_adjudications.jsonl").exists()
    with store._tx(False) as conn:
        assert conn.execute("SELECT status FROM episodes WHERE id=?", (ep,)).fetchone()[0] == "pending_curation"


def test_legacy_libraries_preserve_private_notes_and_require_separate_source_grant(tmp_path):
    store = HubStore(tmp_path)
    try:
        ref = raw(store, "local", tier="local_only")
        store.save_manual_memory({**NOTE, "evidence_ids": [ref]})
        assert not store.markdown_authority
        app = FastAPI()
        app.include_router(build_channels_and_vault_router(tmp_path, store, allow_collector_probes=False))
        with TestClient(app) as client:
            for endpoint, body in (
                (SOURCE, {**NOTE, "event_id": ref, "promote_evidence": True}),
                (CHAT, {"items": [{**NOTE, "evidence_ids": [ref], "promote_evidence": True}]}),
            ):
                assert client.post(endpoint, json=body).status_code == 403
            with store._tx(False) as conn:
                assert conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0] == 1
                assert conn.execute("SELECT privacy_tier FROM raw_events WHERE id=?", (ref,)).fetchone()[0] == "local_only"
            local = post(client, SOURCE, **NOTE, event_id=ref, privacy_tier="local_only")
            assert local["privacy_tier"] == "local_only" and not store.list_memories(agent=True)
            assert not store.markdown_authority
    finally:
        store.close()


def test_pending_agent_proposal_and_stricter_redaction_cannot_be_bypassed(wb):
    client, _, ms, ref = wb
    pending = ms.upsert_card(**NOTE, evidence_ids=[ref], author="agent", status="needs_review", tags=["tentative"])
    base = {"artifact_type": "memory", "target_id": pending.id, "expected_sha256": pending.sha256}
    assert client.post(TIMELINE + "/annotate", json={**base, "needs_review": False}).status_code == 409
    assert client.post(TIMELINE + "/feedback", json={**base, "verdict": "accurate"}).status_code == 409
    assert ms.get_card(pending.id).status == "needs_review"
    redacted = post(client, SOURCE, **NOTE, event_id=ref, privacy_tier="redacted")
    response = client.post(TIMELINE + "/annotate", json={
        "artifact_type": "memory", "target_id": redacted["id"],
        "expected_sha256": redacted["sha256"], "privacy_tier": "shareable",
    })
    assert response.status_code == 403
    assert ms.get_card(redacted["id"]).privacy_tier == "redacted"


def test_manual_append_failure_removes_staged_file_and_sqlite_event(wb, monkeypatch):
    client, store, ms, ref = wb
    before = snapshot(ms)

    def failed_log_write(event):
        assert event["kind"] == "manual_memory_note"
        raise OSError("private failure details")

    monkeypatch.setattr(store.raw_log, "append", failed_log_write)
    response = client.post(TIMELINE + "/create", json=NOTE)
    assert response.status_code == 503 and "private" not in response.text
    assert snapshot(ms) == before
    assert not (store.data_dir / "eval" / "human_adjudications.jsonl").exists()
    with store._tx(False) as conn:
        assert [r[0] for r in conn.execute("SELECT id FROM raw_events")] == [ref]


def test_tagged_decision_correction_checks_predecessor_and_keeps_exact_expiry(wb):
    client, store, ms, ref = wb
    first = post(client, TIMELINE + "/create", **NOTE, target_type="decision", scope="project",
                 project="polar", expires_in_days=3, tags=["travel"], privacy_tier="redacted")
    card = ms.get_card(first["id"])
    wrong_project = client.post(TIMELINE + "/annotate", json={
        "artifact_type": "decision", "target_id": card.id, "expected_sha256": card.sha256,
        "project": "another", "body": "Bring a scarf.",
    })
    assert wrong_project.status_code == 409
    assert ms.get_card(card.id).sha256 == card.sha256
    saved = change(client, "annotate", first, body="Bring a scarf.")
    updated = ms.get_card(saved["id"])
    assert updated.tags == ["travel"] and updated.privacy_tier == "redacted"
    assert updated.expires_at_ms == card.expires_at_ms
    assert updated.supersedes == card.id and ms.get_card(card.id).superseded_by == updated.id
