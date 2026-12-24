"""Unit tests for platform-neutral work_lifecycle, live_state transitions, anchors, and reserved registry slots."""

from __future__ import annotations

from pathlib import Path

from context_collectors.registry import (
    BUILTIN_OFFICIAL_MODULE_SOURCES,
    get_channel_spec_by_source,
    list_channel_specs,
)
from context_hub.anchors import extract_anchors
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore
from context_hub.work_lifecycle import (
    is_terminal_work_lifecycle,
    normalize_work_lifecycle,
    summarize_work_lifecycle,
)

DAY = 86_400_000


def test_reserved_dev_canonical_slots_preserve_builtin_official_set() -> None:
    assert set(BUILTIN_OFFICIAL_MODULE_SOURCES) == {"calendar.local", "notes.obsidian", "dev.github"}
    specs = {s["source"]: s for s in list_channel_specs()}
    for src in ("dev.git", "dev.issues", "dev.linear", "dev.releases"):
        sp = specs[src]
        assert sp["tier"] == "reserved"
        assert sp["category"] == "reserved"
        assert sp["consumption_mode"] == "hybrid"
        assert sp["toggleable"] is False
        assert sp["default_enabled"] is False
        assert get_channel_spec_by_source(src) is not None


def test_work_lifecycle_normalization_and_distinction_between_merged_and_released() -> None:
    assert normalize_work_lifecycle(state="backlog", kind="issue") == "requested"
    assert normalize_work_lifecycle(state="open", kind="issue") == "ticketed"
    assert normalize_work_lifecycle(state="open", kind="pull_request", is_draft=True) == "in_progress"
    assert normalize_work_lifecycle(kind="workflow_run", conclusion="success") == "tested"
    assert normalize_work_lifecycle(kind="workflow_run", conclusion="failure") == "blocked"
    assert normalize_work_lifecycle(state="merged", kind="pull_request") == "merged"
    assert normalize_work_lifecycle(state="ready", kind="deployment", environment="production") == "deployed"
    assert normalize_work_lifecycle(state="active", kind="deployment", environment="production") == "deployed"
    assert normalize_work_lifecycle(state="ready", kind="deployment", environment="preview") == "deployed_preview"
    assert normalize_work_lifecycle(stage="deployed", kind="deployment", environment="staging") == "deployed_preview"
    assert normalize_work_lifecycle(stage="released", kind="release_tag", pushed_to_origin=False) == "merged"
    # Non-deployment tasks/issues with generic "active"/"ready" MUST NOT become deployed/shipped!
    assert normalize_work_lifecycle(state="active", kind="task") is None
    assert normalize_work_lifecycle(state="ready", kind="issue") is None
    assert normalize_work_lifecycle(state="blocked", kind="issue") == "blocked"
    assert normalize_work_lifecycle(state="on hold", kind="issue") == "blocked"
    assert normalize_work_lifecycle(state="waiting_for_review", kind="release") == "submitted_review"
    assert normalize_work_lifecycle(kind="release", is_prerelease=True) == "submitted_review"
    assert normalize_work_lifecycle(state="ready_for_sale", kind="release") == "released"

    assert is_terminal_work_lifecycle("released") is True
    assert is_terminal_work_lifecycle("deployed") is True
    assert is_terminal_work_lifecycle("deployed_preview") is True
    assert is_terminal_work_lifecycle("merged") is True
    assert is_terminal_work_lifecycle("tested") is True
    assert is_terminal_work_lifecycle("submitted_review") is False
    assert is_terminal_work_lifecycle("blocked") is False
    assert is_terminal_work_lifecycle("in_progress") is False

    now = now_ms()
    # 30-day-old commits MUST NOT pollute active_items or in_progress active counts
    old_commits_and_open_pr = [
        {
            "id": f"ev_commit_{i}",
            "source": "dev.github",
            "kind": "commit",
            "title": f"Old commit {i}",
            "t_start": now - (30 + i) * DAY,
            "context": {"work_lifecycle": "in_progress"},
        }
        for i in range(12)
    ] + [
        {
            "id": "ev_open_pr",
            "source": "dev.github",
            "kind": "pull_request",
            "title": "PR #88: real unfinished work",
            "t_start": now - 1000,
            "valid_until": now + 7 * DAY,
            "context": {"state": "open", "work_lifecycle": "in_progress"},
        }
    ]
    commit_summary = summarize_work_lifecycle(old_commits_and_open_pr, now_ms=now)
    assert commit_summary["active_work_count"] == 1
    assert [it["id"] for it in commit_summary["active_items"]] == ["ev_open_pr"]
    assert commit_summary["stage_counts"].get("in_progress", 0) == 1
    assert commit_summary["has_unshipped_active_work"] is True

    # Preview/staging deployments and unpushed local Git tags MUST NOT set is_shipped=True
    preview_and_local_tag = summarize_work_lifecycle(
        [
            {
                "id": "ev_preview",
                "source": "dev.releases",
                "kind": "deployment",
                "title": "Vercel preview deploy",
                "t_start": now - 2000,
                "context": {"environment": "preview", "state": "deployed_preview", "work_lifecycle": "deployed_preview", "is_production": False},
            },
            {
                "id": "ev_staging",
                "source": "dev.releases",
                "kind": "deployment",
                "title": "Staging deploy",
                "t_start": now - 1500,
                "context": {"environment": "staging", "state": "deployed", "work_lifecycle": "deployed"},
            },
            {
                "id": "ev_local_tag",
                "source": "dev.git",
                "kind": "release_tag",
                "title": "Git Tag v1.2.0",
                "t_start": now - 1000,
                "context": {"state": "released", "work_lifecycle": "released", "pushed_to_origin": False, "local_tag_only": True},
            },
        ],
        now_ms=now,
    )
    assert preview_and_local_tag["is_shipped"] is False
    assert preview_and_local_tag["has_recent_production_shipment"] is False
    assert preview_and_local_tag["highest_stage"] == "deployed_preview"
    assert preview_and_local_tag["recent_shipments"] == []

    # Production shipment + open active work distinguishes both truthfully
    prod_plus_active = summarize_work_lifecycle(
        [
            {
                "id": "ev_prod_old",
                "source": "dev.releases",
                "kind": "release",
                "title": "v1.0.0 prod",
                "t_start": now - 45 * DAY,
                "context": {"environment": "production", "state": "released", "work_lifecycle": "released", "is_production": True},
            },
            {
                "id": "ev_pr_new",
                "source": "dev.github",
                "kind": "pull_request",
                "title": "PR #99: next feature",
                "t_start": now - 1000,
                "valid_until": now + 7 * DAY,
                "context": {"state": "open", "work_lifecycle": "in_progress"},
            },
        ],
        now_ms=now,
    )
    assert prod_plus_active["is_shipped"] is True
    assert prod_plus_active["has_recent_production_shipment"] is False
    assert prod_plus_active["has_unshipped_active_work"] is True
    # Non-deployment active task does NOT falsely report is_shipped=True
    generic_task = summarize_work_lifecycle(
        [
            {
                "id": "ev_task",
                "source": "tasks.demo",
                "kind": "task",
                "title": "Draft launch notes",
                "t_start": now - 1000,
                "context": {"state": "active"},
            }
        ],
        now_ms=now,
    )
    assert generic_task["is_shipped"] is False
    assert generic_task["highest_stage"] is None

    # Merged code alone MUST NOT report is_shipped=True
    merged_only = summarize_work_lifecycle(
        [
            {
                "id": "ev_1",
                "source": "dev.github",
                "kind": "pull_request",
                "title": "PR #12: implement checkout",
                "t_start": now - 1000,
                "context": {"state": "merged", "work_lifecycle": "merged"},
            }
        ],
        now_ms=now,
    )
    assert merged_only["highest_stage"] == "merged"
    assert merged_only["is_shipped"] is False

    # Released / deployed evidence sets is_shipped=True
    shipped = summarize_work_lifecycle(
        [
            {
                "id": "ev_1",
                "source": "dev.github",
                "kind": "github_pull_request",
                "title": "PR #13: in progress",
                "t_start": now - 2000,
                "context": {"state": "open", "work_lifecycle": "in_progress"},
            },
            {
                "id": "ev_2",
                "source": "dev.releases",
                "kind": "release",
                "title": "v1.4.0",
                "t_start": now - 1000,
                "context": {"state": "released", "work_lifecycle": "released"},
            },
        ],
        now_ms=now,
    )
    assert shipped["highest_stage"] == "released"
    assert shipped["is_shipped"] is True
    assert shipped["has_unmerged_work"] is True
    assert len(shipped["recent_shipments"]) == 1


def test_structured_cross_source_anchors_extraction_and_false_positive_guard() -> None:
    anchors = extract_anchors(
        {
            "source": "dev.git",
            "kind": "worktree",
            "project": "demo-app",
            "content": {"title": "Active branch", "text": "Working on rollout"},
            "context": {
                "repo": "Example-Org/Demo-App.git",
                "branch": "feat/syn-204-release-pipeline",
                "head_sha": "a1b2c3d4e5f67890",
                "release_tag": "v2.1.0-beta.1",
                "issue_key": "P-42",
            },
        }
    )
    assert "repo:example-org/demo-app" in anchors
    assert "branch:example-org/demo-app@feat/syn-204-release-pipeline" in anchors
    assert "issue:SYN-204" in anchors
    assert "issue:P-42" in anchors
    assert "commit:a1b2c3d4e5f6" in anchors
    assert "release:example-org/demo-app@v2.1.0-beta.1" in anchors
    assert "project:demo-app" in anchors

    # Common technical tokens in branch names MUST NOT create bogus issue anchors
    for noisy_branch in ("feat/utf-8-encoding", "chore/node-22-upgrade", "release/rc-1", "feat/phase-1"):
        noisy_anchors = extract_anchors(
            {
                "source": "dev.git",
                "kind": "worktree",
                "content": {"title": "Branch", "text": "Tech chore"},
                "context": {"repo": "example-org/demo-app", "branch": noisy_branch},
            }
        )
        assert not any(a.startswith("issue:") for a in noisy_anchors), f"False issue anchor for {noisy_branch}: {noisy_anchors}"


def test_worktree_clean_to_dirty_release_tag_replay_redaction_and_commit_related(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()

        # 1. Clean main worktree -> Dirty main worktree with identical HEAD t_start MUST update (not dropped as stale!)
        wt_clean = store.ingest_event(
            RawEventIn(
                source="dev.git",
                kind="worktree",
                t_start=now - 10_000,
                t_observed=now - 5_000,
                valid_until=now - 10_000,
                project="alpha-app",
                content={"title": "Git [alpha-app]: main (merged)", "text": "clean"},
                context={"repo": "example-org/alpha-app", "branch": "main", "state": "merged", "work_lifecycle": "merged", "has_uncommitted": False},
                provenance=Provenance(connector="fixture-git", source_id="git:worktree:alpha:main", content_hash="a" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        assert wt_clean["status"] == "created"
        wt_dirty = store.ingest_event(
            RawEventIn(
                source="dev.git",
                kind="worktree",
                t_start=now - 10_000,  # Same HEAD commit time!
                t_observed=now - 1_000,
                valid_until=now + 7 * DAY,
                project="alpha-app",
                content={"title": "Git [alpha-app]: main (in_progress)", "text": "dirty=2"},
                context={"repo": "example-org/alpha-app", "branch": "main", "state": "in_progress", "work_lifecycle": "in_progress", "has_uncommitted": True},
                provenance=Provenance(connector="fixture-git", source_id="git:worktree:alpha:main", content_hash="b" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        assert wt_dirty["status"] == "updated"
        assert wt_dirty["event"]["context"]["work_lifecycle"] == "in_progress"
        assert any(x["title"] == "Git [alpha-app]: main (in_progress)" for x in store.get_live_working_context(now_ms=now, project="alpha-app"))

        # 2. release_tag stale replay CANNOT revert released -> submitted_review
        tag_ev = store.ingest_event(
            RawEventIn(
                source="dev.git",
                kind="release_tag",
                t_start=now - 2_000,
                t_observed=now - 2_000,
                valid_until=now - 2_000,
                project="alpha-app",
                content={"title": "Git Tag v1.0.0", "text": "released"},
                context={"repo": "example-org/alpha-app", "release_tag": "v1.0.0", "commit_sha": "deadbeef1234", "state": "released", "work_lifecycle": "released"},
                provenance=Provenance(connector="fixture-git", source_id="git:tag:alpha:v1.0.0", content_hash="c" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        stale_tag = store.ingest_event(
            RawEventIn(
                source="dev.git",
                kind="release_tag",
                t_start=now - 8_000,
                t_observed=now - 500,
                valid_until=now + 7 * DAY,
                project="alpha-app",
                content={"title": "Git Tag v1.0.0", "text": "prerelease"},
                context={"repo": "example-org/alpha-app", "release_tag": "v1.0.0", "state": "prerelease", "work_lifecycle": "submitted_review"},
                provenance=Provenance(connector="fixture-git", source_id="git:tag:alpha:v1.0.0", content_hash="d" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        assert stale_tag["status"] == "existing"
        assert stale_tag["event"]["context"]["work_lifecycle"] == "released"

        # 3. Cross-source commit anchor joins dev.git tag & dev.releases deployment via related()
        dep = store.ingest_event(
            RawEventIn(
                source="dev.releases",
                kind="deployment",
                t_start=now - 1_500,
                valid_until=now - 1_500,
                project="alpha-app",
                content={"title": "Deploy v1.0.0 prod", "text": "live"},
                context={"repo": "example-org/alpha-app", "commit_sha": "deadbeef1234", "state": "released", "work_lifecycle": "released"},
                provenance=Provenance(connector="fixture-rel", source_id="rel:alpha:prod:1", content_hash="e" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        rel = store.related(item_id=dep["event"]["id"], agent=True)
        assert any(it["id"] == tag_ev["event"]["id"] for it in rel["items"])

        # 4. Redacted work event title MUST be redacted in get_project_state(agent=True)
        store.ingest_event(
            RawEventIn(
                source="dev.issues",
                kind="issue",
                t_start=now - 1_000,
                valid_until=now + 7 * DAY,
                project="alpha-app",
                content={"title": "Contact ops@example.com for deploy", "text": "body"},
                context={"state": "in_progress", "work_lifecycle": "in_progress"},
                provenance=Provenance(connector="fixture-iss", source_id="iss:redacted:1", content_hash="f" * 16),
                privacy=Privacy(tier="redacted"),
            ),
            write_l0=False,
        )
        state = store.get_project_state("alpha-app", agent=True)
        assert "ops@example.com" not in str(state["work_lifecycle"])
        # Also dev.* default consumption_mode in get_context_health is hybrid even without plugin metadata
        health = store.get_context_health(now_ms=now)
        assert health["by_source"]["dev.issues"]["consumption_mode"] == "hybrid"
        assert health["by_source"]["dev.releases"]["consumption_mode"] == "hybrid"
    finally:
        store.close()


def test_live_state_tracks_ci_failure_release_review_and_project_lifecycle_respects_privacy(
    tmp_path: Path,
) -> None:
    store = HubStore(tmp_path)
    try:
        now = now_ms()
        # 1. Active failing CI run stays in live_context; passing CI run does not
        store.ingest_event(
            RawEventIn(
                source="dev.github",
                kind="workflow_run",
                t_start=now - 5000,
                valid_until=now + DAY,
                project="alpha-app",
                content={"title": "CI #99 failed", "text": "Build workflow failed on main"},
                context={
                    "repo": "example-org/alpha-app",
                    "state": "failed",
                    "conclusion": "failure",
                    "work_lifecycle": "blocked",
                },
                provenance=Provenance(connector="fixture-gh", source_id="gh:run:99", content_hash="1" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        store.ingest_event(
            RawEventIn(
                source="dev.github",
                kind="workflow_run",
                t_start=now - 6000,
                valid_until=now - 1000,
                project="alpha-app",
                content={"title": "CI #98 passed", "text": "All tests green"},
                context={
                    "repo": "example-org/alpha-app",
                    "state": "passed",
                    "conclusion": "success",
                    "work_lifecycle": "tested",
                },
                provenance=Provenance(connector="fixture-gh", source_id="gh:run:98", content_hash="2" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        # Terminal state without explicit work_lifecycle (e.g. published / ready_for_sale) also leaves live_context
        store.ingest_event(
            RawEventIn(
                source="dev.releases",
                kind="release",
                t_start=now - 5500,
                valid_until=now + DAY,
                project="alpha-app",
                content={"title": "Store v0.9 live", "text": "Ready for sale"},
                context={"state": "ready_for_sale"},
                provenance=Provenance(connector="fixture-rel", source_id="rel:alpha:0.9", content_hash="9" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )

        # 2. Release transitions submitted_review -> released via same source_id
        store.ingest_event(
            RawEventIn(
                source="dev.releases",
                kind="release",
                t_start=now - 4000,
                t_observed=now - 4000,
                valid_until=now + 7 * DAY,
                project="alpha-app",
                content={"title": "Release v1.0.0", "text": "Waiting for review"},
                context={"state": "waiting_for_review", "work_lifecycle": "submitted_review"},
                provenance=Provenance(connector="fixture-rel", source_id="rel:alpha:1.0.0", content_hash="3" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        # Private local_only work item MUST NOT leak into agent=True project state
        store.ingest_event(
            RawEventIn(
                source="dev.issues",
                kind="issue",
                t_start=now - 3000,
                valid_until=now + 7 * DAY,
                project="alpha-app",
                content={"title": "SECRET_PRIVATE_TICKET", "text": "Confidential plan"},
                context={"state": "in_progress", "work_lifecycle": "in_progress"},
                provenance=Provenance(connector="fixture-iss", source_id="iss:secret:1", content_hash="4" * 16),
                privacy=Privacy(tier="local_only"),
            ),
            write_l0=False,
        )

        live_before = store.get_live_working_context(now_ms=now, project="alpha-app", agent=True)
        titles_before = {item["title"]: item["work_lifecycle"] for item in live_before}
        assert titles_before == {
            "CI #99 failed": "blocked",
            "Release v1.0.0": "submitted_review",
        }

        state_before = store.get_project_state("alpha-app", agent=True)
        assert "SECRET_PRIVATE_TICKET" not in str(state_before)
        wl_before = state_before["work_lifecycle"]
        assert wl_before["has_failing_checks"] is True

        # 3. Release becomes live (`released`) -> leaves live_context, updates in place, and older replay cannot revert it
        upd = store.ingest_event(
            RawEventIn(
                source="dev.releases",
                kind="release",
                t_start=now - 1000,
                t_observed=now - 1000,
                valid_until=now - 1000,
                project="alpha-app",
                content={"title": "Release v1.0.0", "text": "Published and live"},
                context={"state": "released", "work_lifecycle": "released"},
                provenance=Provenance(connector="fixture-rel", source_id="rel:alpha:1.0.0", content_hash="5" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        assert upd["status"] == "updated"

        stale_replay = store.ingest_event(
            RawEventIn(
                source="dev.releases",
                kind="release",
                t_start=now - 4000,
                t_observed=now - 500,
                valid_until=now + 7 * DAY,
                project="alpha-app",
                content={"title": "Release v1.0.0", "text": "Waiting for review"},
                context={"state": "waiting_for_review", "work_lifecycle": "submitted_review"},
                provenance=Provenance(connector="fixture-rel", source_id="rel:alpha:1.0.0", content_hash="3" * 16),
                privacy=Privacy(tier="shareable"),
            ),
            write_l0=False,
        )
        assert stale_replay["status"] == "existing"
        assert stale_replay["event"]["context"]["work_lifecycle"] == "released"

        live_after = store.get_live_working_context(now_ms=now, project="alpha-app", agent=True)
        assert [item["title"] for item in live_after] == ["CI #99 failed"]
        state_after = store.get_project_state("alpha-app", agent=True)
        assert state_after["work_lifecycle"]["is_shipped"] is True
        assert state_after["work_lifecycle"]["highest_stage"] == "released"
    finally:
        store.close()


def test_unverified_targets_or_released_labels_cannot_claim_shipment() -> None:
    for kind, fields in [
        ("task", {}), ("commit", {}), ("release", {"is_draft": True}),
        ("release", {"is_prerelease": True}), ("release", {"environment": "unknown"}),
        ("deployment", {"environment": "custom", "is_production": True}),
        ("deployment", {}), ("release", {"provider": "release_manifest"}),
    ]:
        event = {"id": "event", "kind": kind, "t_start": 100,
                 "context": {"work_lifecycle": "released", "state": "released", **fields}}
        result = summarize_work_lifecycle([event], now_ms=200)
        assert not result["is_shipped"] and not result["recent_shipments"], (kind, fields)
