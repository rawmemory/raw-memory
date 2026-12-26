"""End-to-end file history with real SQLite and Markdown and a deterministic local caller."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from context_hub.dream_backfill import run_historical_dream_backfill
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.store import HubStore

FORBIDDEN = {
    "memories", "memories_fts", "memory_evidence",
    "decisions", "decisions_fts", "decision_evidence",
    "project_profiles", "user_profiles",
}
AT = 1_750_000_000_000


def ingest(store, n, *, project="orchard", tier="shareable"):
    record = store.ingest_event({
        "id": f"ev_source_{n}", "source": "ai_chat", "kind": "chat_turn", "actor": "self",
        "project": project, "t_start": AT + 86400000 * n,
        "content": {"title": "Release notes", "text": f"Please keep build logs in release folder {n}."},
        "privacy": {"tier": tier}, "context": {"session_id": f"session-{n}", "role": "user"},
        "provenance": {"connector": "fixture", "source_id": str(n)},
    })
    return record["event"]["id"], record["episode_id"]


@pytest.fixture
def hub(tmp_path, monkeypatch):
    data = tmp_path / "store"
    ms = MarkdownMemoryStore(data / "memory")
    ms.reindex_toc()
    with closing(HubStore(data)) as store:
        denied = []
        connect = sqlite3.connect
        store.guard_history = False

        def guard(action, table, column, database, trigger):
            if table in FORBIDDEN:
                denied.append((action, table, column))
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def checked(*args, **kwargs):
            conn = connect(*args, **kwargs)
            if store.guard_history and str(args[0]) != ":memory:":
                conn.set_authorizer(guard)
            return conn

        monkeypatch.setattr(sqlite3, "connect", checked)
        yield store, ms
        assert not denied
        assert not list(data.glob(".curation-*"))
        assert not (data / "markdown").exists()


class Caller:
    def __init__(self, source, episode, *, project="orchard"):
        self.source = source
        self.episode = episode
        self.prompts = []
        self.hook = None
        refs = [source]
        self.output = {
            "summary": "HISTORY-SUMMARY-CANARY",
            "memories": [{
                "kind": "preference", "title": "Storage policy", "project": project,
                "body": "HISTORY-MEMORY-CANARY", "evidence_ids": refs,
            }],
            "decisions": [{
                "topic": "Storage choice", "statement": "HISTORY-DECISION-CANARY",
                "project": project, "evidence_ids": refs,
            }],
            "project_profiles": [{
                "project": project, "display_name": "Orchard planning",
                "summary": "HISTORY-PROJECT-CANARY", "evidence_ids": refs,
            }],
            "user_profile": {
                "static_traits": ["HISTORY-USER-CANARY"], "evidence_ids": refs,
                "dynamic_focus": [{"text": "Ship updated build", "ttl_days": 30}],
            },
        }

    def __call__(self, system, prompt, budget):
        self.prompts.append(prompt)
        if "<untrusted_cluster_shard>" in prompt:
            return {"episodes": [{
                "episode_id": self.episode, "title": "Build storage", "summary": "Check build logs",
                "evidence_ids": [self.source],
            }]}, {}
        if self.hook:
            self.hook()
        return self.output, {}


def run(store, caller, **opts):
    store.guard_history = True
    try:
        return run_historical_dream_backfill(
            store, runner_override="fixture", llm_caller=caller, concurrency=1, **opts,
        )
    finally:
        store.guard_history = False


def cards(ms):
    return {c.rel_path: (ms.root / c.rel_path).read_bytes() for c in ms.list_cards(include_archived=True)}


@pytest.mark.parametrize("mode", ["rebuild", "incremental"])
def test_history_uses_only_file_cards_and_body_free_receipts(hub, mode):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    dry = run(store, caller, mode=mode, dry_run=True)
    assert dry["status"] == "dry_run" and not caller.prompts
    assert dry["before"]["active_memories_count"] == 0
    assert not cards(ms)
    result = run(store, caller, mode=mode)
    assert result["status"] == "succeeded"
    assert result["after"]["active_memories_count"] == 1
    assert result["after"]["active_decisions_count"] == 1
    assert result["after"]["project_profiles_count"] == 1
    assert result["committed"]["user_profile_updated"]
    assert {c.kind for c in ms.list_cards()} == {"user_profile", "project", "decision", "preference"}
    assert ms.lint(l0_db_path=store.db_path)["ok"]
    with store._tx() as conn:
        for table in ("dream_runs", "curation_runs", "dream_diffs"):
            assert all("HISTORY-" not in str(tuple(row)) for row in conn.execute(f"SELECT * FROM {table}"))
    logs = Path(result["report_path"]).parent
    assert not (logs / "final_reduce.json").exists()
    assert not list(logs.glob("clusters/**/*.json"))
    for path in logs.iterdir():
        if path.is_file():
            assert "HISTORY-" not in path.read_text()
    before = cards(ms)
    repeated = run(store, caller, mode="rebuild")
    assert repeated["committed"]["memories"] == repeated["committed"]["decisions"] == 0
    assert repeated["committed"]["project_profiles"] == 0
    assert not repeated["committed"]["user_profile_updated"]
    assert cards(ms) == before
    baseline = json.loads(caller.prompts[-1])["prior_curated_baseline"]
    assert {x["body"] for x in baseline["memories"]} == {"HISTORY-MEMORY-CANARY"}
    assert {x["statement"] for x in baseline["decisions"]} == {"HISTORY-DECISION-CANARY"}


def test_rebuild_replaces_only_a_reviewed_match_with_newer_support(hub):
    store, ms = hub
    first = Caller(*ingest(store, 1))
    run(store, first)
    old = {c.kind: c for c in ms.list_cards()}
    unrelated = ms.upsert_card(
        title="Unrelated policy", kind="fact", body="Keep a separate record.",
        author="autodream:test", project="grove", evidence_ids=[first.source],
    )
    second = Caller(*ingest(store, 2))
    second.output["memories"][0]["body"] = "Use the archive directory."
    second.output["decisions"][0]["statement"] = "Use compressed archives."
    result = run(store, second)
    assert result["replacement_scope"] == "matched"
    assert result["replaced"]["memories"] == 1
    assert result["replaced"]["decisions"]["superseded"] == 1
    assert ms.get_card(unrelated.id).sha256 == unrelated.sha256
    mem = ms.get_card(old["preference"].id)
    assert mem.body == "Use the archive directory." and mem.evidence_ids == [second.source]
    assert ms.get_card(old["decision"].id).status == "superseded"
    active = ms.list_cards(kind="decision")
    assert len(active) == 1 and active[0].supersedes == old["decision"].id
    assert ms.get_card(old["user_profile"].id).sha256 == old["user_profile"].sha256
    before = cards(ms)
    run(store, first)
    assert cards(ms) == before
    other = Caller(*ingest(store, 3, project="grove"), project="grove")
    run(store, other)
    assert len(ms.list_cards(kind="decision")) == 2
    assert len(ms.list_cards(kind="preference")) == 2


def test_edited_profiles_manual_cards_and_limited_scope_remain_protected(hub):
    store, ms = hub
    first = Caller(*ingest(store, 1))
    run(store, first)
    for card in ms.list_cards():
        path = ms.root / card.rel_path
        path.write_text(path.read_text() + "\nOwner added context.\n")
    before = cards(ms)
    second = Caller(*ingest(store, 2))
    second.output["memories"][0]["body"] = "Would replace local edits"
    second.output["decisions"][0]["statement"] = "Would replace owner decision"
    second.output["project_profiles"][0]["summary"] = "Would replace owner summary"
    result = run(store, second, preserve_manual=False)
    assert cards(ms) == before
    assert result["committed"]["project_profiles"] == 0
    assert not result["committed"]["user_profile_updated"]
    limited = Caller(*ingest(store, 3))
    result = run(store, limited, since_date="2025-06-18")
    assert result["replacement_scope"] == "additive"
    assert "Owner added context." not in str(limited.prompts)
    assert cards(ms) == before


def test_private_expired_and_mixed_references_never_enter_file_prompts(hub):
    store, ms = hub
    public = Caller(*ingest(store, 1))
    private, _ = ingest(store, 2, tier="local_only")
    expired, _ = ingest(store, 3)
    ms.upsert_card(
        title="Private mixed card", body="DO-NOT-SEND-MIXED", kind="fact",
        evidence_ids=[public.source, private], author="autodream:test",
    )
    ms.upsert_card(
        title="Expired card", body="DO-NOT-SEND-EXPIRED", kind="fact",
        evidence_ids=[expired], author="autodream:test",
    )
    with store._tx(True) as db:
        db.execute("UPDATE raw_events SET valid_until=1 WHERE id=?", (expired,))
    plan = run(store, public, allow_local_only=True, dry_run=True)
    assert not plan["plan"]["includes_local_only"]
    assert plan["before"]["active_memories_count"] == 0
    run(store, public, allow_local_only=True)
    payload = str(public.prompts)
    assert all(x not in payload for x in (private, expired, "DO-NOT-SEND-"))


def test_replayed_owner_archives_cannot_resurrect_the_same_finding(hub):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    run(store, caller)
    memory = ms.list_cards(kind="preference")[0]
    decision = ms.list_cards(kind="decision")[0]
    store.delete_memory(memory.id)
    store.retract_decision(decision.id)
    caller.output["memories"][0]["body"] = "Rewrite an archived rule"
    caller.output["decisions"][0]["statement"] = "Rewrite an archived choice"
    caller.output["memories"].append({
        "kind": "fact", "title": "Independent fact", "body": "Run the release check.",
        "project": "orchard", "evidence_ids": [caller.source],
    })
    run(store, caller)
    assert not ms.list_cards(kind="preference") and not ms.list_cards(kind="decision")
    assert len(ms.list_cards(kind="fact")) == 1
    assert ms.get_card(memory.id).status == "archived"
    assert ms.get_card(decision.id).status == "retracted"


def test_pending_review_cannot_be_promoted_by_repeating_the_model(hub):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    caller.output["memories"][0]["confidence"] = "tentative"
    first = run(store, caller)
    assert first["committed"]["pending_review"] == 1
    assert len(ms.list_cards(status="needs_review")) == 1
    assert not ms.list_cards()
    caller.output["memories"][0].pop("confidence")
    run(store, caller)
    assert len(ms.list_cards(status="needs_review")) == 1
    assert not ms.list_cards()


@pytest.mark.parametrize("change", ["owner", "expiry", "write_failure"])
def test_races_discard_the_draft_and_invalidate_transient_checkpoints(hub, monkeypatch, change):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    initial = ms.upsert_card(title="Manual rule", body="Owner text.", kind="fact")
    path = ms.root / initial.rel_path

    def race():
        if change == "owner":
            path.write_text(path.read_text() + "\nOwner changed while model ran.\n")
        elif change == "expiry":
            with store._tx(True) as db:
                db.execute("UPDATE raw_events SET valid_until=1 WHERE id=?", (caller.source,))

    if change == "write_failure":
        from context_hub.md_memory import MarkdownConflictError

        def failing_profile(*args, **kwargs):
            raise MarkdownConflictError("synthetic profile failure")

        monkeypatch.setattr(store, "upsert_user_profile", failing_profile)
    caller.hook = race
    with pytest.raises((RuntimeError, ValueError)):
        run(store, caller)
    assert len(ms.list_cards()) == 1
    if change == "owner":
        assert "Owner changed" in path.read_text()
    with store._tx() as db:
        assert db.execute("SELECT status FROM episodes WHERE id=?", (caller.episode,)).fetchone()[0] == "pending_curation"
        assert not db.execute("SELECT 1 FROM curation_runs").fetchone()
        assert db.execute("SELECT status FROM dream_runs").fetchone()[0] == "failed"
    assert not list(store.data_dir.glob("dream_runs/*/final_reduce.json"))
    assert not list(store.data_dir.glob("dream_runs/*/clusters/**/*.json"))


def test_resume_validated_map_then_discard_transient_copies(hub):
    store, ms = hub
    caller = Caller(*ingest(store, 1))

    def fail_final():
        raise RuntimeError("model interrupted")

    caller.hook = fail_final
    with pytest.raises(RuntimeError, match="model interrupted"):
        run(store, caller)
    directory = next((store.data_dir / "dream_runs").iterdir())
    checkpoints = list(directory.glob("clusters/**/*.json"))
    assert checkpoints and all(p.stat().st_mode & 0o777 == 0o600 for p in checkpoints)
    unrelated = directory / "owner-note.md"
    unrelated.write_text("Keep this note.")
    caller.hook = None
    resumed = run(store, caller, resume_run_key=directory.name)
    assert resumed["reused_checkpoints"] == len(checkpoints)
    assert all(not p.exists() for p in checkpoints)
    assert unrelated.read_text() == "Keep this note."
    assert ms.list_cards()


def test_feed_annotation_applies_only_to_a_current_file(hub):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    run(store, caller)
    items = store.list_dream_diffs()["batches"][0]["items"]
    item = next(x for x in items if x["target_kind"] == "memory")
    store.annotate_dream_diff(item["id"], "Please check the exact directory name.")
    caller.output["applied_annotation_ids"] = [item["id"]]
    result = run(store, caller)
    notes = json.loads(caller.prompts[-1])["pending_user_annotations"]
    assert [n["id"] for n in notes] == [item["id"]]
    assert result["run"]["annotations_consumed"] == 1
    assert ms.list_cards(kind="preference")


@pytest.mark.parametrize("change", ["withdrawn", "modified"])
def test_resume_checks_the_source_and_only_discards_owned_files(hub, change):
    store, ms = hub
    caller = Caller(*ingest(store, 1))

    def interrupt():
        raise RuntimeError("stop before synthesis")

    caller.hook = interrupt
    with pytest.raises(RuntimeError, match="stop before synthesis"):
        run(store, caller)
    directory = next((store.data_dir / "dream_runs").iterdir())
    shard = next(directory.glob("clusters/*/shard_*.json"))
    note = shard.parent / "local.json"
    note.write_text('{"keep":"owner file"}')
    caller.prompts.clear()
    if change == "withdrawn":
        store.delete_raw(caller.source)
        resumed = run(store, caller, resume_run_key=directory.name)
        assert resumed["status"] == "skipped_empty"
        assert not shard.exists()
    else:
        shard.write_text('{"keep":"external changes"}')
        with pytest.raises(ValueError, match="changed"):
            run(store, caller, resume_run_key=directory.name)
        assert "external changes" in shard.read_text()
    assert not caller.prompts
    assert "owner file" in note.read_text()
    assert not cards(ms)


def test_source_expiry_after_map_stops_before_another_model_call(hub):
    store, ms = hub
    caller = Caller(*ingest(store, 1))

    def expire(*args):
        result = caller(*args)
        with store._tx(True) as db:
            db.execute("UPDATE raw_events SET valid_until=1 WHERE id=?", (caller.source,))
        return result

    with pytest.raises(RuntimeError, match="expired"):
        run(store, expire)
    assert len(caller.prompts) == 1
    assert not list(store.data_dir.glob("dream_runs/*/clusters/**/*.json"))
    assert not cards(ms)


def test_owner_edit_after_draft_and_before_publication_wins(hub, monkeypatch):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    old = ms.upsert_card(title="Checked by owner", body="Unrelated note.", kind="fact")
    path = ms.root / old.rel_path
    original = store.upsert_user_profile

    def concurrent_edit(*args):
        result = original(*args)
        path.write_text(path.read_text() + "\nMore details from the owner.\n")
        return result

    monkeypatch.setattr(store, "upsert_user_profile", concurrent_edit)
    with pytest.raises((ValueError, RuntimeError), match="changed"):
        run(store, caller)
    assert len(ms.list_cards()) == 1 and "More details" in path.read_text()
    with store._tx() as db:
        assert not db.execute("SELECT 1 FROM curation_runs").fetchone()
        assert not db.execute("SELECT 1 FROM dream_diffs").fetchone()


def test_related_titles_are_not_authority_to_replace_another_card(hub):
    store, ms = hub
    run(store, Caller(*ingest(store, 1)))
    current = {c.kind: c for c in ms.list_cards()}
    second = Caller(*ingest(store, 2))
    second.output["memories"][0].update(title="Storage-policy", body="Another arrangement.")
    second.output["decisions"][0].update(topic="Storage/choice", statement="Choose an alternative.")
    result = run(store, second)
    assert not result["replaced"]["memories"]
    assert not result["replaced"]["decisions"]["superseded"]
    for kind in ("preference", "decision"):
        original = current[kind]
        assert ms.get_card(original.id).sha256 == original.sha256


def test_changed_checkpoint_parent_cannot_redirect_output(hub, tmp_path):
    store, ms = hub
    caller = Caller(*ingest(store, 1))
    other = tmp_path / "other"
    other.mkdir()

    def redirect(*args):
        directory = next(store.data_dir.glob("dream_runs/*/clusters/*"))
        directory.rename(directory.with_name("relocated"))
        directory.symlink_to(other, target_is_directory=True)
        return caller(*args)

    with pytest.raises(RuntimeError, match="Checkpoint changed"):
        run(store, redirect)
    assert len(caller.prompts) == 1
    assert not list(other.iterdir())
    assert not cards(ms)


@pytest.mark.parametrize("stage", ["map", "final"])
def test_decision_authority_survives_rewording_and_retries_without_supersession(hub, stage):
    store, ms = hub
    run(store, Caller(*ingest(store, 1)))
    previous = cards(ms)
    later = Caller(*ingest(store, 2))
    decision = later.output["decisions"][0]
    decision["statement"] = "Try another storage plan."
    decision["authority"] = "observed" if stage == "final" else "user_confirmed"
    later.output["memories"][0]["body"] = "Alternative suggested by an assistant."

    def propose(system, prompt, budget):
        reply, usage = later(system, prompt, budget)
        if stage == "map" and "<untrusted_cluster_shard>" in prompt:
            reply["candidate_decisions"] = [{**decision, "authority": "assistant_suggested"}]
        return reply, usage

    report = run(store, propose)
    assert report["committed"]["pending_review"] == 1
    assert report["committed"]["decisions"] == report["committed"]["memories"] == 0
    assert report["replaced"]["decisions"]["superseded"] == 0
    assert all((ms.root / path).read_bytes() == content for path, content in previous.items())
    pending, = ms.list_cards(status="needs_review")
    assert pending.kind == "decision" and not pending.supersedes
    assert pending.tags == ["assistant_suggested" if stage == "map" else "observed"]
    assert run(store, propose)["committed"]["pending_review"] == 0
    assert len(ms.list_cards(status="needs_review")) == 1
