"""A historical rebuild must not destroy a better existing summary or change private sources."""

import pytest

from context_hub.dream_backfill import run_historical_dream_backfill
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path):
    st = HubStore(tmp_path / "shadow")
    try:
        yield st
    finally:
        st.close()


def add(hub, key, episode, source="ai_chat", private=False):
    return hub.ingest_event(
        dict(
            source=source,
            kind="transcript_segment" if source == "voice" else "message",
            t_start=1777000000000 + 1000 * key,
            actor="self",
            episode_id=episode,
            context={"session_id": "s"},
            content={
                "title": "Early discussion",
                "text": f"Version {key} of the amber product release.",
            },
            privacy={"tier": "local_only" if private else "shareable", "locked": True},
            provenance={"connector": "test", "source_id": str(key)},
        )
    )["event"]["id"]


def snapshot(hub, table, key):
    assert table in {"episodes", "raw_events"}
    with hub._tx(False) as c:
        return dict(c.execute(f"SELECT * FROM {table} WHERE id=?", (key,)).fetchone())


@pytest.mark.parametrize("manual", [False, True])
def test_repair_does_not_promote_projects_on_private_rows_or_split_manual_groups(hub, manual):
    ep = "ep_mixed"
    private = add(hub, 0, ep, private=True)
    add(hub, 1, ep)
    with hub._tx(True) as c:
        c.execute(
            "UPDATE episodes SET project='citrus',status=? WHERE id=?",
            ("manual" if manual else "pending_curation", ep),
        )
    original = snapshot(hub, "raw_events", private)
    before = snapshot(hub, "episodes", ep)
    assert original["project"] is None
    stats = hub.split_privacy_tainted_episodes()
    assert original == snapshot(hub, "raw_events", private)
    if manual:
        assert before == snapshot(hub, "episodes", ep)
        assert stats["created_episodes"] == 0
    else:
        assert stats["created_episodes"] == 1


def test_repair_never_reparents_a_private_voice_or_a_secondary_reference(hub):
    ep = "ep_mixed"
    add(hub, 0, ep, private=True)
    voice = add(hub, 1, ep, source="voice", private=True)
    other = add(hub, 2, "ep_canonical")
    with hub._tx(True) as c:
        c.execute("INSERT INTO episode_events(episode_id,raw_id) VALUES (?,?)", (ep, other))
    state = [snapshot(hub, "raw_events", x) for x in (voice, other)]
    assert hub.split_privacy_tainted_episodes()["created_episodes"] == 0
    assert state == [snapshot(hub, "raw_events", x) for x in (voice, other)]


@pytest.mark.parametrize("bad", ["absent", "wrong_ref", "empty_summary"])
def test_omitted_or_invalid_map_summary_leaves_reviewed_and_pending_episodes_intact(hub, bad):
    first, last = "ep_reviewed", "ep_pending"
    ev = add(hub, 1, first)
    late = add(hub, 2, first)
    add(hub, 3, last)
    hub.commit_curation_batch(
        dict(
            curator_agent="confirmed",
            episodes=[
                dict(
                    episode_id=first,
                    title="Later choice",
                    summary="The release is now blue.",
                    overview="Old choice reversed.",
                    evidence_ids=[late],
                )
            ],
        )
    )
    state = [snapshot(hub, "episodes", x) for x in (first, last)]

    def caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            proposal = dict(
                episode_id=first, title="Bad replacement", summary="", evidence_ids=[ev]
            )
            if bad == "wrong_ref":
                proposal.update(summary="Unrelated text", evidence_ids=["ev_missing"])
            return dict(episodes=[] if bad == "absent" else [proposal]), {}
        return dict(
            memories=[
                dict(kind="fact", title="Amber product", body="Initial plan", evidence_ids=[ev])
            ]
        ), {}

    res = run_historical_dream_backfill(
        hub,
        mode="rebuild",
        llm_caller=caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=False,
    )
    assert [snapshot(hub, "episodes", x) for x in (first, last)] == state
    assert res["committed"]["episodes"] == 0
    assert res["committed"]["episodes_unchanged"] == 2
    with hub._tx(False) as db:
        assert (
            db.execute(
                "select count(*) from episodes_fts where episode_id=? and episodes_fts match 'blue'",
                (first,),
            ).fetchone()[0]
            == 1
        )


def test_shadow_staleness_includes_a_metadata_only_revision(hub, tmp_path):
    from context_hub.dream_checkpoints import _evidence_digest

    k = add(hub, 1, "ep_policy")
    with hub._tx(True) as c:
        original = _evidence_digest(c, 100)
        c.execute(
            "UPDATE raw_events SET revision=revision+1, event_json=json_set(event_json,'$.context.ambient_media',1) WHERE id=?",
            (k,),
        )
        assert _evidence_digest(c, 100) != original


def test_one_unknown_citation_rejects_the_whole_intermediate_claim():
    from context_hub.dream_backfill import _validate_cluster_shard_output

    proposal = dict(
        evidence_ids=["ok", "foreign"],
        title="Wrong source",
        summary="Unverified",
        text="No",
        body="Do not promote",
        steps="Step",
        pitfall="Problem",
        topic="Decision",
        statement="No",
    )
    fields = (
        "standing_rules",
        "global_spillover",
        "verified_workflows",
        "candidate_decisions",
        "pitfalls_and_fixes",
        "superseded_history",
        "user_focus_hints",
    )
    result = _validate_cluster_shard_output(
        {**{name: [proposal] for name in fields}, "project_signal": proposal},
        cluster_slug="proj",
        valid_ep_ids={"episode"},
        valid_ev_ids={"ok"},
        ep_ev_map={"episode": ["ok"]},
        ep_meta={"episode": {}},
    )
    assert not any(result.get(name) for name in fields)
    assert not result["project_signal"]
    assert result["episodes"][0]["preview_only"]


def test_partial_or_incremental_backfill_skips_exact_duplicate_retained_memories(hub):
    """Retained active memories must not be duplicated when backfill inserts new memories."""
    ev_keep = add(hub, 1, "ep_keep")
    ev_new = add(hub, 2, "ep_new")
    hub.commit_curation_batch(
        dict(
            curator_agent="autodream:local",
            memories=[
                dict(
                    kind="preference",
                    title="Local Research Vault Wiki",
                    body="Original detailed preference body.",
                    project="core-engine",
                    scope="project",
                    evidence_ids=[ev_keep],
                )
            ],
        ),
        sync_md=False,
    )

    def caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            return dict(
                episodes=[
                    dict(
                        episode_id="ep_new",
                        title="New historical work",
                        summary="Captured new workflow rule.",
                        evidence_ids=[ev_new],
                    )
                ]
            ), {}
        return dict(
            memories=[
                dict(
                    kind="preference",
                    title="Local Research Vault Wiki",
                    body="Duplicate carried forward under different project.",
                    project="notes-vault",
                    scope="project",
                    evidence_ids=[ev_keep],
                ),
                dict(
                    kind="workflow",
                    title="Brand New Historical Workflow",
                    body="Freshly recovered historical rule.",
                    scope="global",
                    evidence_ids=[ev_new],
                ),
                dict(
                    kind="workflow",
                    title="Brand New Historical Workflow",
                    body="Accidental intra-batch duplicate.",
                    scope="global",
                    evidence_ids=[ev_new],
                ),
            ]
        ), {}

    res = run_historical_dream_backfill(
        hub,
        mode="incremental",
        llm_caller=caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=False,
    )
    assert res["ok"]
    assert res["committed"]["memories"] == 1
    assert res["committed"]["skipped_duplicate_memories"] == 2
    titles = [m["title"] for m in hub.list_memories()]
    assert titles.count("Local Research Vault Wiki") == 1
    assert titles.count("Brand New Historical Workflow") == 1


def test_rebuild_preserves_richer_curated_episode_summary_and_overview(hub):
    """Map shard 1-line stubs must not downgrade richer curated summaries, entities, or L10 re-curated rows."""
    ev1 = add(hub, 1, "ep_rich_curated")
    ev2 = add(hub, 2, "ep_withdrawn_then_recurated")
    ev2_del = add(hub, 3, "ep_withdrawn_then_recurated")
    ev3 = add(hub, 4, "ep_appended")
    ev4 = add(hub, 5, "ep_fresh")

    rich_summary = (
        "Mobile shortcut workflow specification: invoke the signed-in native app directly without "
        "manual API keys and remove the runtime picker menu by pinning separate shortcuts."
    )
    rich_overview = "Full rationale: owner rejected modal model selection and direct API key entry."

    # Real delete_raw() leaves boundary_reason='evidence_withdrawn', then daily curation re-curates it (Lesson L10).
    hub.delete_raw(ev2_del)

    hub.commit_curation_batch(
        dict(
            curator_agent="daily-curator",
            episodes=[
                dict(
                    episode_id="ep_rich_curated",
                    title="Shortcut workflow: direct app invocation without API key or menu",
                    summary=rich_summary,
                    overview=rich_overview,
                    entities=["ShortcutKit", "DirectInvoke"],
                    evidence_ids=[ev1],
                ),
                dict(
                    episode_id="ep_withdrawn_then_recurated",
                    title="Re-curated post-withdrawal episode with rich details",
                    summary=rich_summary,
                    overview=rich_overview,
                    entities=["CleanAnchor"],
                    evidence_ids=[ev2],
                ),
                dict(
                    episode_id="ep_appended",
                    title="Old pre-append title",
                    summary=rich_summary,
                    overview=rich_overview,
                    evidence_ids=[ev3],
                ),
            ],
        ),
        sync_md=False,
    )
    # Appending a new turn reopens ep_appended to pending_curation; backfill must summarize it freshly.
    ev3_new = add(hub, 6, "ep_appended")
    assert snapshot(hub, "episodes", "ep_appended")["status"] == "pending_curation"

    before_cur = snapshot(hub, "episodes", "ep_rich_curated")
    before_l10 = snapshot(hub, "episodes", "ep_withdrawn_then_recurated")
    assert before_l10["boundary_reason"] == "evidence_withdrawn"
    assert before_l10["status"] == "curated"

    def caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            return dict(
                episodes=[
                    dict(episode_id="ep_rich_curated", title="Make shortcut", summary="Build quick action", evidence_ids=[ev1]),
                    dict(episode_id="ep_withdrawn_then_recurated", title="Short stub", summary="Tiny stub", evidence_ids=[ev2]),
                    dict(episode_id="ep_appended", title="Updated after append", summary="Covers newly appended turn", evidence_ids=[ev3, ev3_new]),
                    dict(episode_id="ep_fresh", title="Fresh historical episode", summary="First summary of history", evidence_ids=[ev4]),
                ]
            ), {}
        return dict(
            memories=[
                dict(kind="fact", title="Fresh historical finding", body="Recovered fact.", evidence_ids=[ev4])
            ]
        ), {}

    res = run_historical_dream_backfill(
        hub,
        mode="rebuild",
        llm_caller=caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=False,
    )
    assert res["ok"]
    assert res["committed"]["episodes_preserved_richer"] == 2

    # Preserved curated episodes keep exact title, summary, overview, entities_json, curated_by, revision, and FTS.
    assert snapshot(hub, "episodes", "ep_rich_curated") == before_cur
    assert snapshot(hub, "episodes", "ep_withdrawn_then_recurated") == before_l10
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM episodes_fts WHERE episode_id='ep_rich_curated' AND episodes_fts MATCH 'DirectInvoke'"
            ).fetchone()[0]
            == 1
        )

    # Reopened pending_curation episode is freshly summarized rather than stamped with pre-append text.
    ep_app = snapshot(hub, "episodes", "ep_appended")
    assert ep_app["status"] == "curated"
    assert ep_app["title"] == "Updated after append"
    assert ep_app["summary"] == "Covers newly appended turn"

    ep_fr = snapshot(hub, "episodes", "ep_fresh")
    assert ep_fr["status"] == "curated"
    assert ep_fr["title"] == "Fresh historical episode"


def test_stage0_privacy_split_does_not_republish_stale_summary(hub):
    """After Stage 0 splits a private event out of a curated episode, rebuild must re-summarize cleanly."""
    ev_priv = add(hub, 1, "ep_split_mix", private=True)
    ev_pub = add(hub, 2, "ep_split_mix", private=False)
    hub.commit_curation_batch(
        dict(
            curator_agent="daily-curator",
            episodes=[
                dict(
                    episode_id="ep_split_mix",
                    title="Mixed summary mentioning private note",
                    summary="Detailed pre-split summary referencing private details that must not survive split.",
                    overview="Pre-split overview with private context.",
                    evidence_ids=[ev_priv, ev_pub],
                )
            ],
        ),
        allow_local_only=True,
        sync_md=False,
    )

    def caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            with hub._tx(False) as conn:
                pub_ep = conn.execute("SELECT episode_id FROM raw_events WHERE id=?", (ev_pub,)).fetchone()[0]
            return dict(
                episodes=[
                    dict(episode_id=pub_ep, title="Clean shareable summary", summary="Shareable only", evidence_ids=[ev_pub])
                ]
            ), {}
        return dict(
            memories=[dict(kind="fact", title="Clean shareable fact", body="Public only.", evidence_ids=[ev_pub])]
        ), {}

    res = run_historical_dream_backfill(
        hub,
        mode="rebuild",
        llm_caller=caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=True,
    )
    assert res["ok"]
    with hub._tx(False) as conn:
        pub_ep_id = conn.execute("SELECT episode_id FROM raw_events WHERE id=?", (ev_pub,)).fetchone()[0]
    pub_ep = snapshot(hub, "episodes", pub_ep_id)
    assert pub_ep["title"] == "Clean shareable summary"
    assert "private" not in (pub_ep["summary"] or "").lower()
    assert "private" not in (pub_ep["overview"] or "").lower()


def test_full_replacement_dedup_guards_deletion_and_allows_rewrites(hub):
    """Full rebuild allows rewriting non-kept titles and never wipes old rows if dedup leaves zero replacements."""
    ev_manual = add(hub, 1, "ep_1")
    ev_old = add(hub, 2, "ep_1")
    hub.save_manual_memory(
        dict(
            kind="preference",
            title="Manual Anchor",
            body="Owner written rule.",
            scope="global",
            evidence_ids=[ev_manual],
        ),
        sync_md=False,
    )
    hub.commit_curation_batch(
        dict(
            curator_agent="prior",
            memories=[
                dict(
                    kind="fact",
                    title="Old Curated Fact",
                    body="Original outdated body.",
                    scope="global",
                    evidence_ids=[ev_old],
                )
            ],
        ),
        sync_md=False,
    )

    # Case 1: Model echoes ONLY the retained manual memory -> dedup yields 0 new memories -> old curated row MUST survive.
    def echo_only_caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            return dict(episodes=[]), {}
        return dict(
            memories=[
                dict(
                    kind="preference",
                    title="Manual Anchor",
                    body="Owner written rule.",
                    scope="global",
                    evidence_ids=[ev_manual],
                )
            ]
        ), {}

    res1 = run_historical_dream_backfill(
        hub,
        mode="rebuild",
        preserve_manual=True,
        llm_caller=echo_only_caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=False,
    )
    assert res1["ok"]
    assert res1["replaced"]["memories"] == 0
    assert res1["committed"]["skipped_duplicate_memories"] == 1
    assert {m["title"] for m in hub.list_memories()} == {"Manual Anchor", "Old Curated Fact"}

    # Case 2: Model rewrites the non-kept memory with the same title -> old row is replaced cleanly.
    def rewrite_caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            return dict(episodes=[]), {}
        return dict(
            memories=[
                dict(
                    kind="fact",
                    title="Old Curated Fact",
                    body="Refreshed replacement body.",
                    scope="global",
                    evidence_ids=[ev_old],
                )
            ]
        ), {}

    res2 = run_historical_dream_backfill(
        hub,
        mode="rebuild",
        preserve_manual=True,
        llm_caller=rewrite_caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=False,
    )
    assert res2["ok"]
    assert res2["replaced"]["memories"] == 1
    assert res2["committed"]["memories"] == 1
    by_title = {m["title"]: m for m in hub.list_memories()}
    assert by_title["Old Curated Fact"]["body"] == "Refreshed replacement body."


def test_memory_dedup_edge_cases_states_visibility_projects_and_ordering(hub):
    """Verify expired/decayed/unreviewed/local_only non-blocking, project scoping, Unicode normalization, and tentative ordering."""
    from context_hub.models import now_ms

    now_t = now_ms()
    ev_live = add(hub, 1, "ep_edge")
    ev_other = add(hub, 2, "ep_edge")
    ev_pending_src = add(hub, 3, "ep_edge")
    ev_tentative_src = add(hub, 4, "ep_edge")
    ev_expired_src = add(hub, 5, "ep_edge")
    ev_local = add(hub, 6, "ep_local_only", private=True)

    # Seed non-blocking retained states: expired, decayed, needs_review, and expired-evidence.
    hub.commit_curation_batch(
        dict(
            curator_agent="prior",
            memories=[
                dict(kind="fact", title="Expired Memory", body="Old", expires_at=now_t - 60_000, evidence_ids=[ev_live]),
                dict(kind="fact", title="Decayed Memory", body="Old", evidence_ids=[ev_live]),
                dict(kind="fact", title="Pending Proposal", body="Old", tags=["tentative"], evidence_ids=[ev_pending_src]),
                dict(kind="fact", title="Evidence Expired", body="Old", evidence_ids=[ev_expired_src]),
                dict(kind="workflow", title="Release workflow", body="Mobile release steps", project="mobile-app", scope="project", evidence_ids=[ev_live]),
                dict(kind="fact", title="C++ style", body="Use RAII", scope="global", evidence_ids=[ev_live]),
                dict(kind="fact", title="リリース手順", body="手順 A", scope="global", evidence_ids=[ev_live]),
            ],
        ),
        sync_md=False,
    )
    # Also seed a local_only memory with the same title as an incoming shareable memory.
    hub.commit_curation_batch(
        dict(
            curator_agent="prior",
            memories=[
                dict(kind="fact", title="Shared Topic", body="Private note", scope="global", evidence_ids=[ev_local]),
            ],
        ),
        allow_local_only=True,
        sync_md=False,
    )
    with hub._tx(True) as conn:
        conn.execute("UPDATE memories SET decayed=1 WHERE title='Decayed Memory'")
        conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (now_t - 1_000, ev_expired_src))

    def caller(system, user, tokens):
        if "<untrusted_cluster_shard>" in user:
            return dict(
                episodes=[
                    dict(episode_id="ep_edge", title="Edge cases", summary="Fresh evidence", evidence_ids=[ev_live, ev_other])
                ]
            ), {}
        return dict(
            memories=[
                # Must NOT be blocked by expired/decayed/needs_review/expired-evidence/local_only rows:
                dict(kind="fact", title="Expired Memory", body="Fresh", evidence_ids=[ev_live]),
                dict(kind="fact", title="Decayed Memory", body="Fresh", evidence_ids=[ev_live]),
                dict(kind="fact", title="Pending Proposal", body="Fresh confirmed", evidence_ids=[ev_other]),
                dict(kind="fact", title="Evidence Expired", body="Fresh", evidence_ids=[ev_live]),
                dict(kind="fact", title="Shared Topic", body="Public shareable summary", evidence_ids=[ev_other]),
                # Distinct project with disjoint evidence & body must NOT collide:
                dict(kind="workflow", title="Release workflow", body="Web API deployment pipeline", project="web-api", scope="project", evidence_ids=[ev_other]),
                # Symbol & script distinctness (C# != C++ != C, exact Japanese duplicate IS deduped):
                dict(kind="fact", title="C# style", body="Use nullable refs", scope="global", evidence_ids=[ev_other]),
                dict(kind="fact", title="リリース手順", body="重複手順", scope="global", evidence_ids=[ev_other]),
                # Intra-batch ordering: tentative BEFORE confirmed on same title must NOT drop confirmed!
                dict(kind="fact", title="Ordered Rule", body="Tentative draft", confidence="tentative", evidence_ids=[ev_tentative_src]),
                dict(kind="fact", title="Ordered Rule", body="Confirmed final rule", confidence="confirmed", evidence_ids=[ev_live]),
                # Tentative update on an existing active title still enters owner review instead of being dropped:
                dict(kind="fact", title="C++ style", body="Tentative style revision", confidence="tentative", evidence_ids=[ev_tentative_src]),
            ]
        ), {}

    res = run_historical_dream_backfill(
        hub,
        mode="incremental",
        allow_local_only=True,
        llm_caller=caller,
        runner_override="test",
        auto_triage_noise=False,
        reconcile_projects=False,
        repair_tainted_episodes=False,
    )
    assert res["ok"]
    assert res["committed"]["skipped_duplicate_memories"] == 1  # only the exact Japanese duplicate

    active_shareable = hub.list_memories(agent=True)
    titles = [m["title"] for m in active_shareable]
    for expected in (
        "Expired Memory",
        "Decayed Memory",
        "Pending Proposal",
        "Evidence Expired",
        "Shared Topic",
        "C++ style",
        "C# style",
        "Ordered Rule",
    ):
        assert expected in titles, f"Expected active shareable memory missing: {expected}"
    assert titles.count("Release workflow") == 2
    assert titles.count("リリース手順") == 1

