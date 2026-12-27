"""Exercise capture, daily synthesis, current-project recall and concurrent updates."""

from __future__ import annotations

import json

import pytest

from context_hub import dream_runner as dream
from context_hub.mcp_server import execute_recall
from context_hub.models import now_ms
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path, connect_test_agents):
    store = HubStore(tmp_path / "hub")
    connect_test_agents(store.data_dir, "claude_code", "antigravity")
    try:
        yield store
    finally:
        store.close()


def event(store, key, project="amber-lab", *, source="ai_chat", tier="shareable"):
    return store.ingest_event(
        {
            "source": source,
            "kind": "chat_turn" if source == "ai_chat" else "focus",
            "actor": "self",
            "t_start": now_ms() - 1_800_000,
            "project": project,
            "content": {"title": key, "text": f"Record the release plan for {key}."},
            "privacy": {"tier": tier},
            "context": {"session_id": project},
            "provenance": {"connector": "fixture", "source_id": key},
        }
    )


def reply(*rows):
    return {
        "summary": "Unscoped summary",
        "episodes": [
            {
                "episode_id": r["episode_id"],
                "title": r["event"]["content"]["title"],
                "summary": "Release plan",
                "evidence_ids": [r["event"]["id"]],
            }
            for r in rows
        ],
        "memories": [
            {
                "title": r["event"]["content"]["title"],
                "body": "Use the agreed release plan",
                "project": r["event"]["project"],
                "evidence_ids": [r["event"]["id"]],
            }
            for r in rows
        ],
    }


def run_cli(store, monkeypatch, generate, *, force: bool = False):
    monkeypatch.setattr(dream, "_which_cli", lambda name: "/fake/agy" if name == "agy" else None)
    monkeypatch.setattr(dream, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None))

    def invoke(*args, **kwargs):
        return 0, json.dumps(generate()), "", False, "fixture", {}

    monkeypatch.setattr(dream, "_run_cli_with_model_fallback", invoke)
    return dream.run_daily_dream(
        store,
        trigger="scheduled",
        if_due=not force,
        force=force,
        config_override={"runner_mode": "agy", "model_tier": "standard"},
    )


def test_concurrent_append_is_deferred_without_losing_stable_work(hub, monkeypatch):
    active = event(hub, "changing")
    stable = event(hub, "settled", "cobalt-lab")

    def generate():
        later = event(hub, "new-direction")
        assert later["episode_id"] == active["episode_id"] != stable["episode_id"]
        payload = reply(active, stable)
        payload["memories"].append(
            {
                "title": "Mixed",
                "body": "Combined",
                "evidence_ids": [
                    active["event"]["id"],
                    stable["event"]["id"],
                ],
            }
        )
        payload["decisions"] = [
            {"topic": "Old", "statement": "Outdated", "evidence_ids": [active["event"]["id"]]},
        ]
        return payload

    result = run_cli(hub, monkeypatch, generate)
    assert result["status"] == "succeeded"
    assert result["episodes_deferred"] == 1
    assert result["run"]["episodes_curated"] == result["run"]["memories_added"] == 1
    assert "Unscoped" not in result["run"]["summary"]
    assert hub.get_episode(active["episode_id"])["status"] == "pending_curation"
    assert hub.get_episode(stable["episode_id"])["status"] == "curated"
    assert [m["title"] for m in hub.list_memories()] == ["settled"]
    assert not hub.list_decisions()
    assert dream.prepare_daily_dream_brief(hub)["episode_ids"] == [active["episode_id"]]


@pytest.mark.parametrize("cause", ["append_all", "withdraw", "edit_episode", "privacy"])
def test_conflicts_finish_run_without_committing_or_replaying_stale_input(hub, monkeypatch, cause):
    active = event(hub, "original")
    stable = None if cause == "append_all" else event(hub, "independent", "cobalt-lab")
    calls = []

    def generate():
        calls.append(1)
        event(hub, "later")
        if cause == "withdraw":
            hub.delete_raw(active["event"]["id"])
        elif cause == "privacy":
            hub.update_raw_privacy(active["event"]["id"], "local_only")
        elif cause == "edit_episode":
            with hub._tx(True) as db:
                db.execute(
                    "UPDATE episodes SET title='edited',revision=revision+1 WHERE id=?",
                    (active["episode_id"],),
                )
        return reply(active, stable) if stable else reply(active)

    result = run_cli(hub, monkeypatch, generate)
    assert not result["ok"] and result["status"] == "failed"
    assert result["run"]["error_code"] == "stale_inventory"
    assert result["run"]["finished_at"] and len(calls) == 1
    assert not hub.list_memories() and not hub.has_successful_dream_run(result["run_key"])
    assert not (hub.data_dir / "dream.lock").exists()


def test_preview_preserves_pending_items_and_real_run_artifacts(hub):
    noise = event(hub, "background", source="window")
    folder = hub.data_dir / "dream_runs" / ("daily-" + dream.local_calendar_day_bounds_ms()[0])
    folder.mkdir(parents=True)
    original = {folder / "manifest.json": b"{}", folder / "brief.md": b"prior"}
    for path, content in original.items():
        path.write_bytes(content)
    preview = dream.run_daily_dream(hub, dry_run=True, runner_override="manual")
    assert preview["brief"]["triaged_noise_count"] == 1
    assert preview["brief"]["episodes_count"] == 0
    assert hub.get_episode(noise["episode_id"])["status"] == "pending_curation"
    assert all(p.read_bytes() == content for p, content in original.items())


@pytest.mark.parametrize("failure", ["unknown model", "connection closed"])
def test_withdrawal_stops_flag_retry_and_provider_fallback(hub, monkeypatch, failure):
    row = event(hub, "changed-consent")
    attempts = []
    monkeypatch.setattr(
        dream, "_which_cli", lambda name: f"/fake/{name}" if name in {"claude", "agy"} else None
    )
    monkeypatch.setattr(dream, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None))

    def invoke(argv, **kwargs):
        attempts.append(argv[0])
        if len(attempts) == 1:
            hub.update_raw_privacy(row["event"]["id"], "local_only")
        return 1, "", failure, False

    monkeypatch.setattr(dream, "_run_subprocess_with_pgkill", invoke)
    result = dream.run_daily_dream(
        hub,
        force=True,
        config_override={"runner_mode": "auto", "model_tier": "standard"},
    )
    assert len(attempts) == 1
    assert result["run"]["error_code"] == "stale_inventory" and result["run"]["finished_at"]


@pytest.mark.parametrize("fault", ["syntax", "shape", "enabled", "promote", "runner"])
def test_unreadable_daily_policy_cannot_enable_an_automatic_run(hub, monkeypatch, fault):
    path = hub.data_dir / "dream_config.json"
    assert dream.load_dream_config(hub.data_dir)["enabled"] is True
    content = {
        "syntax": "{",
        "shape": "[]",
        "enabled": '{"enabled":"false"}',
        "promote": '{"auto_promote_procedural":"false"}',
        "runner": '{"runner_mode":"unknown"}',
    }[fault]
    path.write_text(content)
    monkeypatch.setattr(
        dream, "detect_dream_runners", lambda *a, **kw: pytest.fail("unexpected runner lookup")
    )
    res = dream.run_daily_dream(hub, trigger="scheduled", if_due=True)
    assert res["status"] == "skipped_disabled" and hub.get_latest_dream_run() is None
    policy = dream.load_dream_config(hub.data_dir)
    assert not policy["auto_promote_procedural"] and not policy["allow_local_only"]
    assert policy["runner_mode"] == "manual"
    assert path.read_text() == content
    assert any(p.read_text() == content for p in hub.data_dir.glob("dream_config.json.corrupt-*"))
    assert not dream.save_dream_config(hub.data_dir, {"schedule_hour": 22})["enabled"]
    assert dream.save_dream_config(hub.data_dir, {"enabled": True})["enabled"]


@pytest.mark.parametrize("change", ["pause", "disable", "malformed", "runner"])
@pytest.mark.parametrize("first_ok", [False, True])
def test_scheduled_dispatch_and_commit_recheck_live_policy(hub, monkeypatch, change, first_ok):
    row = event(hub, "late-privacy-change")
    dream.save_dream_config(hub.data_dir, {"runner_mode": "auto", "model_tier": "standard"})
    monkeypatch.setattr(
        dream, "_which_cli", lambda name: f"/fake/{name}" if name in {"claude", "agy"} else None
    )
    monkeypatch.setattr(dream, "resolve_cli_model_for_stage", lambda *a, **kw: ("fixture", None))
    attempts = []

    def invoke(argv, **kwargs):
        attempts.append(argv[0])
        if change == "pause":
            (hub.data_dir / "privacy_pause.json").write_text('{"paused":true}')
        elif change == "disable":
            dream.save_dream_config(hub.data_dir, {"enabled": False})
        elif change == "malformed":
            (hub.data_dir / "dream_config.json").write_text("{")
        else:
            dream.save_dream_config(hub.data_dir, {"runner_mode": "manual"})
        if first_ok:
            return 0, json.dumps(reply(row)), "", False
        return 1, "", "unknown model", False

    monkeypatch.setattr(dream, "_run_subprocess_with_pgkill", invoke)
    result = dream.run_daily_dream(hub, trigger="scheduled", if_due=True)
    assert len(attempts) == 1 and not result["ok"]
    assert result["run"]["error_code"] == "stale_inventory" and result["run"]["finished_at"]
    assert not hub.list_memories()
    assert hub.get_episode(row["episode_id"])["status"] == "pending_curation"


def test_unsampled_withdrawal_cannot_be_masked_by_later_append(hub, monkeypatch):
    rows = [event(hub, f"earlier-{n}") for n in range(14)]
    stable = event(hub, "independent", "cobalt-lab")

    def generate():
        run = hub.get_latest_dream_run()
        manifest = hub.data_dir / "dream_runs" / run["run_key"] / "manifest.json"
        sampled = set(json.loads(manifest.read_text())["valid_evidence_ids"])
        missing = next(r["event"]["id"] for r in rows if r["event"]["id"] not in sampled)
        later = event(hub, "later")
        assert later["episode_id"] == rows[0]["episode_id"]
        hub.delete_raw(missing)
        return reply(stable)

    result = run_cli(hub, monkeypatch, generate)
    assert result["run"]["error_code"] == "stale_inventory"
    assert (
        not hub.list_memories()
        and hub.get_episode(stable["episode_id"])["status"] == "pending_curation"
    )


def test_deferred_batch_cannot_erase_or_acknowledge_an_existing_rule(hub, monkeypatch):
    cited = event(hub, "seed", "source-lab")
    refs = [cited["event"]["id"]]
    saved = hub.commit_curation_batch(
        {
            "curator_agent": "fixture",
            "episodes": [
                {
                    "episode_id": cited["episode_id"],
                    "title": "Seed",
                    "summary": "Done",
                    "evidence_ids": refs,
                }
            ],
            "memories": [
                {"title": "Keep", "body": "Retain original", "kind": "fact", "evidence_ids": refs}
            ],
            "decisions": [
                {
                    "topic": "Original",
                    "project": "source-lab",
                    "statement": "Keep original",
                    "evidence_ids": refs,
                }
            ],
        }
    )["committed"]
    memory, decision = saved["memories"][0], saved["decisions"][0]
    diff = hub.record_dream_diff_batch(
        dream_run_key="example",
        changes=[{"target_kind": "memory", "target_id": memory, "title": "Keep"}],
    )[0]
    hub.annotate_dream_diff(diff["id"], "Keep unchanged")
    active = event(hub, "changing")
    stable = event(hub, "settled", "cobalt-lab")

    def generate():
        event(hub, "later")
        return {
            **reply(active, stable),
            "delete_memory_ids": [memory],
            "retract_decision_ids": [decision],
            "applied_annotation_ids": [diff["id"]],
            "user_profile": {
                "static_traits": ["unscoped change"],
                "evidence_ids": [stable["event"]["id"]],
            },
            "decisions": [
                {
                    "topic": "Replace",
                    "statement": "Change",
                    "supersedes_decision_id": decision,
                    "evidence_ids": [stable["event"]["id"]],
                }
            ],
        }

    result = run_cli(hub, monkeypatch, generate)
    assert result["status"] == "succeeded" and result["episodes_deferred"] == 1
    assert memory in {m["id"] for m in hub.list_memories()}
    assert [d["id"] for d in hub.list_decisions(status="active")] == [decision]
    assert not hub.get_user_profile()
    assert result["run"]["annotations_consumed"] == 0
    assert diff["id"] in {item["id"] for item in dream.eligible_annotations(hub, 10)}


def test_late_ledger_cleanup_only_under_real_lock(hub, monkeypatch):
    abandoned = hub.start_dream_run(run_key="daily-2024-01-01")
    other = hub.start_dream_run(run_key="backfill-example")
    owner = dream.DreamRunLock(hub.data_dir, run_key="active", max_stale_seconds=60)
    assert owner.acquire()
    with monkeypatch.context() as patch:
        patch.setattr(dream, "now_ms", lambda: now_ms() + 7200_000)
        assert not dream.DreamRunLock(hub.data_dir, run_key="other", max_stale_seconds=60).acquire()
    try:
        assert dream.run_daily_dream(hub, runner_override="manual")["status"] == "locked"
        assert all(r["status"] == "running" for r in hub.list_dream_runs())
    finally:
        owner.release()
    dream.run_daily_dream(hub, dry_run=True, runner_override="manual")
    assert all(r["status"] == "running" for r in hub.list_dream_runs())
    dream.run_daily_dream(hub, runner_override="manual")
    runs = {r["id"]: r for r in hub.list_dream_runs()}
    recovered = runs[abandoned["id"]]
    assert recovered["status"] == "failed" and recovered["error_code"] == "interrupted"
    assert recovered["finished_at"]
    assert runs[other["id"]]["status"] == "running"


@pytest.mark.parametrize("error", [RuntimeError, AssertionError])
def test_unexpected_failure_does_not_leave_running_ledger_or_private_diagnostic(
    hub, monkeypatch, error
):
    event(hub, "test-source")

    def generate():
        raise error("private fixture text")

    if error is RuntimeError:
        result = run_cli(hub, monkeypatch, generate)
        assert not result["ok"] and "private fixture" not in json.dumps(result)
    else:
        with pytest.raises(error, match="private fixture text"):
            run_cli(hub, monkeypatch, generate)
    row = hub.get_latest_dream_run()
    assert row["status"] == "failed" and row["finished_at"]
    assert row["error_code"] == ("failed" if error is RuntimeError else "internal_error")
    assert "private fixture" not in json.dumps(row)
    assert not (hub.data_dir / "dream.lock").exists()


def test_unrelated_manual_write_does_not_inflate_run_counts(hub, monkeypatch):
    stable = event(hub, "main-task")

    def generate():
        hub.remember_from_agent(
            title="Outside", body="Outside the run", source_quote="Outside the run"
        )
        return reply(stable)

    result = run_cli(hub, monkeypatch, generate)
    assert result["run"]["memories_added"] == result["run"]["episodes_curated"] == 1
    assert len(hub.list_memories()) == 2


def test_triage_cannot_hide_new_turn_after_read(hub, monkeypatch):
    from contextlib import contextmanager

    noise = event(hub, "background", source="window")
    original = hub._tx
    appended = []

    @contextmanager
    def interleave(write=False, **kwargs):
        if write and not appended:
            appended.append(True)
            new = event(hub, "urgent")
            assert new["episode_id"] == noise["episode_id"]
        with original(write, **kwargs) as db:
            yield db

    monkeypatch.setattr(hub, "_tx", interleave)
    assert hub.triage_low_signal_episodes()["triaged_count"] == 0
    assert appended and hub.get_episode(noise["episode_id"])["status"] == "pending_curation"


def test_daily_replay_preserves_citations_across_append_recall_and_withdrawal(hub, monkeypatch):
    """The model transport is stubbed. Both writers, the durable archive and retrieval are real."""
    from context_collectors.runtime import DirectHubSink
    from context_hub.models import RawEventIn

    start = now_ms() - 2_000_000

    def turn(session, seq):
        return RawEventIn(
            source="ai_chat",
            kind="chat_turn",
            actor="self",
            project=f"lab-{session}",
            episode_id=f"ep_sample_{session}",
            t_start=start + 1000 * seq,
            context={"session_id": f"s{session}"},
            content={"text": f"Keep release receipt for bundle {session} revision {seq}."},
            privacy={"tier": "shareable"},
            provenance={"connector": "fixture", "source_id": f"s{session}_{seq}"},
        )

    events = [turn(n, i) for n in range(25) for i in range(5 if n == 0 else 6)]
    sink = DirectHubSink(hub)
    assert sink.emit_batch("ai_chat", events)["created"] == 149
    assert sink.emit_batch("ai_chat", events)["existing"] == 149
    stable_refs = []

    def generate():
        run = hub.get_latest_dream_run()
        path = hub.data_dir / "dream_runs" / run["run_key"] / "manifest.json"
        inventory = json.loads(path.read_text())
        assert len(inventory["valid_evidence_ids"]) == 149
        # Keep the persisted episode counts for readers of the daily manifest.
        # The stronger in-flight guards belong only to the current process.
        assert "_append_guards" not in inventory
        snapshots = inventory["episode_snapshots"]
        assert set(snapshots) == set(inventory["episode_ids"])
        assert sum(s["active_event_count"] for s in snapshots.values()) == 149
        assert sum(s["shareable_event_count"] for s in snapshots.values()) == 149
        refs = inventory["episode_evidence_map"]
        stable_refs.append(refs["ep_sample_5"][0])
        writer = HubStore(hub.data_dir)
        try:
            assert (
                DirectHubSink(writer).emit_batch("ai_chat", [turn(i, 10) for i in range(3)])[
                    "created"
                ]
                == 3
            )
        finally:
            writer.close()
        return {
            "episodes": [
                {
                    "episode_id": ep,
                    "title": "Release checks",
                    "summary": "Reviewed",
                    "evidence_ids": [ids[0]],
                }
                for ep, ids in refs.items()
            ],
            "memories": [
                {
                    "title": f"QuasarReceipt{n}",
                    "body": f"Retain receipt for package {n}.",
                    "project": f"lab-{n}",
                    "evidence_ids": [refs[f"ep_sample_{n}"][0]],
                }
                for n in [1, 5]
            ],
        }

    result = run_cli(hub, monkeypatch, generate)
    assert result["status"] == "succeeded"
    assert result["run"]["episodes_scanned"] == 25
    assert result["run"]["episodes_curated"] == 22
    assert result["episodes_deferred"] == 3
    assert result["run"]["memories_added"] == 1
    assert set(dream.prepare_daily_dream_brief(hub, dry_run=True)["episode_ids"]) == {
        "ep_sample_0",
        "ep_sample_1",
        "ep_sample_2",
    }
    assert "QuasarReceipt1" not in json.dumps(
        execute_recall(hub, project="lab-1", query="QuasarReceipt")
    )
    pack = execute_recall(hub, project="lab-5", query="QuasarReceipt5")
    assert pack["memories"][0]["evidence_ids"] == stable_refs
    assert "QuasarReceipt5" in pack["rendered_markdown"]
    hub.update_raw_privacy(stable_refs[0], "local_only")
    after = execute_recall(hub, project="lab-5", query="QuasarReceipt")
    assert "QuasarReceipt5" not in json.dumps(after)
    assert stable_refs[0] not in json.dumps(after)
    assert (hub.markdown.root / "MEMORY.md").is_file()
    assert "QuasarReceipt5" not in (hub.markdown.root / "MEMORY.md").read_text()


def _seed_prior_withdrawn_episode(hub: HubStore, *, count: int = 2) -> list[dict]:
    """Create a pending episode whose boundary_reason is already 'evidence_withdrawn' before Dream starts."""
    rows = [event(hub, f"prior-{idx}") for idx in range(count)]
    # In-place update on an existing event triggers correct_evidence -> reset_episode(boundary_reason='evidence_withdrawn')
    hub.ingest_event(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "actor": "self",
            "t_start": now_ms() - 1_800_000,
            "project": "amber-lab",
            "content": {"title": "prior-0", "text": "Updated release plan wording before curation starts."},
            "privacy": {"tier": "shareable"},
            "context": {"session_id": "amber-lab"},
            "provenance": {"connector": "fixture", "source_id": "prior-0"},
        }
    )
    ep = hub.get_episode(rows[0]["episode_id"])
    assert ep["status"] == "pending_curation"
    assert ep["boundary_reason"] == "evidence_withdrawn"
    return rows


def test_prior_evidence_withdrawn_episode_defers_cleanly_on_safe_live_append(hub, monkeypatch):
    rows = _seed_prior_withdrawn_episode(hub, count=2)
    active = rows[0]
    stable = event(hub, "settled", "cobalt-lab")

    def generate():
        later1 = event(hub, "live-append-after-start-1")
        later2 = event(hub, "live-append-after-start-2")
        assert later1["episode_id"] == later2["episode_id"] == active["episode_id"] != stable["episode_id"]
        return reply(active, stable)

    result = run_cli(hub, monkeypatch, generate)
    assert result["status"] == "succeeded"
    assert result["episodes_deferred"] == 1
    assert result["run"]["episodes_curated"] == result["run"]["memories_added"] == 1
    assert hub.get_episode(active["episode_id"])["status"] == "pending_curation"
    assert hub.get_episode(stable["episode_id"])["status"] == "curated"
    assert [m["title"] for m in hub.list_memories()] == ["settled"]
    assert dream.prepare_daily_dream_brief(hub, dry_run=True)["episode_ids"] == [active["episode_id"]]


@pytest.mark.parametrize("prior_withdrawn", [False, True])
def test_rec184_session_project_inheritance_append_defers_cleanly(hub, monkeypatch, prior_withdrawn):
    """REC-184 session-matched project=None appends inherit episode project (raw revision=2) and must still defer."""
    if prior_withdrawn:
        active = _seed_prior_withdrawn_episode(hub, count=2)[0]
    else:
        active = event(hub, "seed-with-project", project="amber-lab")
    stable = event(hub, "settled", "cobalt-lab")

    def generate():
        inherited = hub.ingest_event(
            {
                "source": "ai_chat",
                "kind": "chat_turn",
                "actor": "self",
                "t_start": now_ms() - 1_700_000,
                "project": None,
                "content": {"title": "followup-no-project", "text": "Follow-up turn from generic directory."},
                "privacy": {"tier": "shareable"},
                "context": {"session_id": "amber-lab"},
                "provenance": {"connector": "fixture", "source_id": "followup-no-project"},
            }
        )
        assert inherited["episode_id"] == active["episode_id"]
        assert inherited["event"]["project"] == "amber-lab"
        return reply(active, stable)

    result = run_cli(hub, monkeypatch, generate)
    assert result["status"] == "succeeded"
    assert result["episodes_deferred"] == 1
    assert result["run"]["episodes_curated"] == result["run"]["memories_added"] == 1
    assert hub.get_episode(active["episode_id"])["status"] == "pending_curation"
    assert hub.get_episode(stable["episode_id"])["status"] == "curated"
    assert [m["title"] for m in hub.list_memories()] == ["settled"]


def test_mixed_tier_prior_evidence_withdrawn_episode_append_vs_mutations(hub, monkeypatch):
    """On a mixed local_only + shareable episode with prior evidence_withdrawn, safe shareable append defers while private append or unsampled downgrade fails closed."""
    rows = _seed_prior_withdrawn_episode(hub, count=14)
    active_ep = rows[0]["episode_id"]
    # Seed a pre-snapshot local_only turn inside the same episode so episodes.privacy_tier is ALREADY 'local_only'
    pre_priv = hub.ingest_event(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "actor": "self",
            "t_start": now_ms() - 1_795_000,
            "project": "amber-lab",
            "episode_id": active_ep,
            "content": {"title": "pre-private", "text": "Pre-existing local_only note."},
            "privacy": {"tier": "local_only"},
            "context": {"session_id": "amber-lab"},
            "provenance": {"connector": "fixture", "source_id": "pre-private"},
        }
    )
    assert pre_priv["episode_id"] == active_ep
    assert hub.get_episode(active_ep)["privacy_tier"] == "local_only"
    assert hub.get_episode(active_ep)["boundary_reason"] == "evidence_withdrawn"
    stable = event(hub, "settled", "cobalt-lab")

    # 1. Safe shareable append onto the already-local_only prior-withdrawn episode defers cleanly
    def generate_safe():
        appended = hub.ingest_event(
            {
                "source": "ai_chat",
                "kind": "chat_turn",
                "actor": "self",
                "t_start": now_ms() - 1_700_000,
                "project": "amber-lab",
                "episode_id": active_ep,
                "content": {"title": "safe-on-mixed", "text": "Safe shareable turn on mixed episode."},
                "privacy": {"tier": "shareable"},
                "context": {"session_id": "amber-lab"},
                "provenance": {"connector": "fixture", "source_id": "safe-on-mixed"},
            }
        )
        assert appended["episode_id"] == active_ep
        return reply(rows[0], stable)

    ok_res = run_cli(hub, monkeypatch, generate_safe)
    assert ok_res["status"] == "succeeded"
    assert ok_res["episodes_deferred"] == 1
    assert hub.get_episode(active_ep)["status"] == "pending_curation"
    assert hub.get_episode(stable["episode_id"])["status"] == "curated"

    # 2. Concurrent local_only append onto already-local_only episode fails closed directly via safe/tainted predicates
    stable2 = event(hub, "settled-2", "cobalt-lab-2")
    called_priv = []

    def generate_priv():
        called_priv.append(True)
        priv = hub.ingest_event(
            {
                "source": "ai_chat",
                "kind": "chat_turn",
                "actor": "self",
                "t_start": now_ms() - 1_650_000,
                "project": "amber-lab",
                "episode_id": active_ep,
                "content": {"title": "mid-run-private", "text": "Private turn appended mid-run."},
                "privacy": {"tier": "local_only"},
                "context": {"session_id": "amber-lab"},
                "provenance": {"connector": "fixture", "source_id": "mid-run-private"},
            }
        )
        assert priv["episode_id"] == active_ep
        return reply(stable2)

    priv_res = run_cli(hub, monkeypatch, generate_priv, force=True)
    assert called_priv and not priv_res["ok"] and priv_res["run"]["error_code"] == "stale_inventory"
    assert hub.get_episode(stable2["episode_id"])["status"] == "pending_curation"

    # 3. Unsampled shareable -> local_only downgrade + masking shareable append fails closed
    called_down = []

    def generate_downgrade():
        called_down.append(True)
        run = hub.get_latest_dream_run()
        manifest = hub.data_dir / "dream_runs" / run["run_key"] / "manifest.json"
        sampled = set(json.loads(manifest.read_text())["valid_evidence_ids"])
        unsampled = next(r["event"]["id"] for r in rows if r["event"]["id"] not in sampled)
        hub.update_raw_privacy(unsampled, "local_only")
        hub.ingest_event(
            {
                "source": "ai_chat",
                "kind": "chat_turn",
                "actor": "self",
                "t_start": now_ms() - 1_600_000,
                "project": "amber-lab",
                "episode_id": active_ep,
                "content": {"title": "mask-after-downgrade", "text": "Shareable append after downgrade."},
                "privacy": {"tier": "shareable"},
                "context": {"session_id": "amber-lab"},
                "provenance": {"connector": "fixture", "source_id": "mask-after-downgrade"},
            }
        )
        return reply(stable2)

    down_res = run_cli(hub, monkeypatch, generate_downgrade, force=True)
    assert called_down and not down_res["ok"] and down_res["run"]["error_code"] == "stale_inventory"
    assert hub.get_episode(stable2["episode_id"])["status"] == "pending_curation"


def test_prior_tail_deletion_evidence_withdrawn_defers_cleanly_on_safe_live_append(hub, monkeypatch):
    """Pre-snapshot tail deletion leaves raw_events.MAX(rowid) > episode_events.MAX(rowid); safe live append must still defer."""
    kept = event(hub, "kept-first")
    tail = event(hub, "deleted-tail")
    assert tail["episode_id"] == kept["episode_id"]
    hub.delete_raw(tail["event"]["id"])
    ep = hub.get_episode(kept["episode_id"])
    assert ep["status"] == "pending_curation" and ep["boundary_reason"] == "evidence_withdrawn"
    stable = event(hub, "settled", "cobalt-lab")

    def generate():
        later = event(hub, "live-append-after-tail-delete")
        assert later["episode_id"] == kept["episode_id"] != stable["episode_id"]
        return reply(kept, stable)

    result = run_cli(hub, monkeypatch, generate)
    assert result["status"] == "succeeded"
    assert result["episodes_deferred"] == 1
    assert result["run"]["episodes_curated"] == result["run"]["memories_added"] == 1
    assert hub.get_episode(kept["episode_id"])["status"] == "pending_curation"
    assert hub.get_episode(stable["episode_id"])["status"] == "curated"
    assert [m["title"] for m in hub.list_memories()] == ["settled"]


@pytest.mark.parametrize(
    "mutation",
    [
        "unsampled_pre_withdraw",
        "pre_edit",
        "post_append_then_delete",
        "post_append_then_edit",
        "post_append_expired",
        "post_append_cross_ref",
        "post_append_cross_ref_then_delete",
        "hidden_revision_bump",
    ],
)
def test_prior_evidence_withdrawn_episode_still_fails_closed_on_concurrent_mutation(
    hub, monkeypatch, mutation
):
    rows = _seed_prior_withdrawn_episode(hub, count=14)
    active_ep = rows[0]["episode_id"]
    stable = event(hub, "independent", "cobalt-lab")

    def generate():
        run = hub.get_latest_dream_run()
        manifest = hub.data_dir / "dream_runs" / run["run_key"] / "manifest.json"
        sampled = set(json.loads(manifest.read_text())["valid_evidence_ids"])
        unsampled = next(r["event"]["id"] for r in rows if r["event"]["id"] not in sampled)
        if mutation == "unsampled_pre_withdraw":
            hub.delete_raw(unsampled)
            event(hub, "masking-append")
        elif mutation == "pre_edit":
            target = next(r for r in rows if r["event"]["id"] == unsampled)
            hub.ingest_event(
                {
                    "source": "ai_chat",
                    "kind": "chat_turn",
                    "actor": "self",
                    "t_start": now_ms() - 1_800_000,
                    "project": "amber-lab",
                    "content": {"title": target["event"]["content"]["title"], "text": "Changed mid-run."},
                    "privacy": {"tier": "shareable"},
                    "context": {"session_id": "amber-lab"},
                    "provenance": {
                        "connector": "fixture",
                        "source_id": target["event"]["provenance"]["source_id"],
                    },
                }
            )
            event(hub, "masking-append")
        elif mutation == "post_append_then_delete":
            transient = event(hub, "transient-post")
            assert transient["episode_id"] == active_ep
            hub.delete_raw(transient["event"]["id"])
            event(hub, "later-post")
        elif mutation == "post_append_then_edit":
            transient = event(hub, "transient-edit")
            assert transient["episode_id"] == active_ep
            hub.ingest_event(
                {
                    "source": "ai_chat",
                    "kind": "chat_turn",
                    "actor": "self",
                    "t_start": now_ms() - 1_790_000,
                    "project": "amber-lab",
                    "content": {"title": "transient-edit", "text": "Edited post-snapshot turn."},
                    "privacy": {"tier": "shareable"},
                    "context": {"session_id": "amber-lab"},
                    "provenance": {"connector": "fixture", "source_id": "transient-edit"},
                }
            )
        elif mutation == "post_append_expired":
            exp = hub.ingest_event(
                {
                    "source": "ai_chat",
                    "kind": "chat_turn",
                    "actor": "self",
                    "t_start": now_ms() - 1_780_000,
                    "project": "amber-lab",
                    "episode_id": active_ep,
                    "content": {"title": "expired-post", "text": "Already expired turn."},
                    "privacy": {"tier": "shareable"},
                    "context": {"session_id": "amber-lab"},
                    "provenance": {"connector": "fixture", "source_id": "expired-post"},
                }
            )
            assert exp["episode_id"] == active_ep
            with hub._tx(True) as db:
                db.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (now_ms() - 1_000, exp["event"]["id"]))
        elif mutation == "post_append_cross_ref":
            foreign = event(hub, "foreign-post", project="other-lab")
            assert foreign["episode_id"] != active_ep
            with hub._tx(True) as db:
                db.execute(
                    "INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                    (active_ep, foreign["event"]["id"]),
                )
                db.execute("UPDATE episodes SET revision=revision+1 WHERE id=?", (active_ep,))
        elif mutation == "post_append_cross_ref_then_delete":
            foreign = event(hub, "foreign-deleted", project="other-lab")
            assert foreign["episode_id"] != active_ep
            with hub._tx(True) as db:
                db.execute(
                    "INSERT INTO episode_events(episode_id, raw_id) VALUES (?, ?)",
                    (active_ep, foreign["event"]["id"]),
                )
            hub.delete_raw(foreign["event"]["id"])
            event(hub, "mask-after-cross-ref-delete")
        elif mutation == "hidden_revision_bump":
            event(hub, "safe-post")
            with hub._tx(True) as db:
                db.execute("UPDATE episodes SET revision=revision+1 WHERE id=?", (active_ep,))
        return reply(stable)

    result = run_cli(hub, monkeypatch, generate)
    assert not result["ok"] and result["status"] == "failed"
    assert result["run"]["error_code"] == "stale_inventory"
    assert not hub.list_memories()
    assert hub.get_episode(stable["episode_id"])["status"] == "pending_curation"

