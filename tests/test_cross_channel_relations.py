"""Comprehensive tests for Cross-Channel Relations Governance (6 dimensions).

100% synthetic data only (zero personal names, private projects, or real chat text).
Covers:
  1. Fail-closed `entity_registry.json` + backward-compatible `project_aliases.json`
  2. Multi-signal Project Mapping & strict `resolve_scope()` filter integrity
  3. Conservative Person Identity resolution, anti-overmerge, human confirm & split
  4. Work-Item full lifecycle, Temporal supersession/rescheduling/cancellation,
     Causal provenance chain to L0 `evidence_ids`, and Execution session linkage
  5. Strict `local_only` / delete / expiry / vault / unattributed-voice cascades
     (both write-time purge and live read-time `evidence_visibility` gates)
  6. L0 rebuild reconstructs all derived relations while preserving privacy overrides
  7. MCP (`compact` 7-tool & `full` 18-tool) and CLI `raw-memory relations` surfaces
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from context_hub import cli as hub_cli
from context_hub.entity_registry import EntityRegistry
from context_hub.mcp_server import build_mcp_server, execute_recall
from context_hub.models import (
    CuratedLinkIn,
    CurationBatchIn,
    DecisionCurationIn,
    RawEventIn,
    now_ms,
)
from context_hub.project_resolver import ProjectResolver
from context_hub.store import HubStore


@pytest.fixture
def hub(tmp_path: Path):
    store = HubStore(tmp_path / "hub")
    try:
        yield store
    finally:
        store.close()


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    t_start: int | None = None,
    actor: str | None = "self",
    project: str | None = None,
    title: str = "Event",
    text: str = "Synthetic content",
    url: str | None = None,
    context: dict | None = None,
    anchors: list[str] | None = None,
    links: list[dict] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    write_l0: bool = False,
    device: str | None = None,
) -> dict:
    content = {"title": title, "text": text}
    if url:
        content["url"] = url
    payload = RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=t_start if t_start is not None else now_ms() - 10_000,
        actor=actor,
        device_id=device,
        project=project,
        valid_until=valid_until,
        content=content,
        context=context or {},
        anchors=anchors or [],
        links=links or [],
        provenance={"connector": f"test/{source}", "source_id": f"src:{ev_id}"},
        privacy={"tier": tier},
    )
    return store.ingest_event(payload, write_l0=write_l0, sync_md=False)


# ---------------------------------------------------------------------------
# 1. Fail-closed Entity Registry + Legacy project_aliases.json Compatibility
# ---------------------------------------------------------------------------
def test_entity_registry_fail_closed_corrupt_symlink_and_legacy_compat(tmp_path: Path) -> None:
    data_dir = tmp_path / "reg_hub"
    data_dir.mkdir()

    # Legacy project_aliases.json works seamlessly
    legacy_path = data_dir / "project_aliases.json"
    legacy_path.write_text(
        json.dumps(
            {
                "aliases": {"legacy-codename": "amber-studio"},
                "patterns": [{"match": r"^amb-wt-.+$", "target": "amber-studio"}],
                "hierarchy": {"amber-mobile": "amber-studio"},
            }
        ),
        encoding="utf-8",
    )

    reg = EntityRegistry(data_dir)
    assert reg.corrupt_files == []
    assert reg.resolve_project_alias("legacy-codename") == "amber-studio"
    assert reg.resolve_project_alias("amb-wt-42") == "amber-studio"
    assert reg.parent_of("amber-mobile") == "amber-studio"

    # Upsert structured project -> atomic 0o600 write without overwriting legacy file
    reg.upsert_project(
        "cobalt-engine",
        display_name="Cobalt Engine",
        parent_project="amber-studio",
        aliases=["Cobalt Cloud", "codename-cobalt"],
        repos=["acme/cobalt-engine"],
        domains=["cobalt.example.com"],
        issue_prefixes=["COB-"],
        paths=[str(tmp_path / "notes" / "Cobalt")],
        patterns=[r"^cob-\d+-.+$"],
    )
    assert (data_dir / "entity_registry.json").is_file()
    assert not list(data_dir.glob("*.tmp"))
    assert legacy_path.is_file()

    reloaded = EntityRegistry(data_dir)
    assert reloaded.resolve_project_alias("Cobalt Cloud") == "cobalt-engine"
    assert reloaded.resolve_project_alias("legacy-codename") == "amber-studio"
    assert reloaded.parent_of("cobalt-engine") == "amber-studio"
    assert "cobalt-engine" in reloaded.children_of("amber-studio")

    # Malformed entity_registry.json & project_aliases.json fail closed and create .corrupt-* backups
    (data_dir / "entity_registry.json").write_text("{corrupt-json!!!", encoding="utf-8")
    legacy_path.write_text("not-valid-json", encoding="utf-8")
    broken = EntityRegistry(data_dir)
    assert len(broken.corrupt_files) == 2
    assert list(data_dir.glob("entity_registry.json.corrupt-*"))
    assert list(data_dir.glob("project_aliases.json.corrupt-*"))
    assert broken.resolve_project_alias("Cobalt Cloud") is None

    # Symlinked registry file is refused fail-closed on read and write
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"projects": {"hijack": {"aliases": ["x"]}}}), encoding="utf-8")
    sym_dir = tmp_path / "sym_hub"
    sym_dir.mkdir()
    (sym_dir / "entity_registry.json").symlink_to(outside)
    sym_reg = EntityRegistry(sym_dir)
    assert sym_reg.corrupt_files == [str(sym_dir / "entity_registry.json")]
    assert sym_reg.resolve_project_alias("x") is None
    with pytest.raises(ValueError, match="symlinked"):
        sym_reg.upsert_project("cobalt-engine")


# ---------------------------------------------------------------------------
# 2. Project Mapping Upgrade & Explicit Scope Filter Integrity
# ---------------------------------------------------------------------------
def test_project_mapping_multi_signal_resolution_and_scope_integrity(hub: HubStore, tmp_path: Path) -> None:
    vault_dir = tmp_path / "knowledge" / "CobaltDocs"
    hub.entity_registry.upsert_project(
        "cobalt-engine",
        display_name="Cobalt Engine",
        aliases=["Cobalt Cloud", "星蓝引擎"],
        repos=["acme/cobalt-engine"],
        domains=["cobalt.example.com"],
        issue_prefixes=["COB-"],
        paths=[str(vault_dir)],
        patterns=[r"^cobalt-wt-.+$"],
    )
    # Register a second project sharing a bare repo name and an ambiguous prefix to verify non-guessing
    hub.entity_registry.upsert_project(
        "amber-core",
        repos=["otherorg/shared-lib"],
        issue_prefixes=["SHR-"],
    )
    hub.entity_registry.upsert_project(
        "quartz-core",
        repos=["thirdorg/shared-lib"],
        issue_prefixes=["SHR-"],
    )
    hub.project_resolver.reload_aliases()

    resolver: ProjectResolver = hub.project_resolver
    # Multi-signal resolution -> canonical project_id
    assert resolver.resolve({"project": "Cobalt Cloud"}) == "cobalt-engine"
    assert resolver.resolve({"project": "星蓝引擎"}) == "cobalt-engine"
    assert resolver.resolve({"context": {"cwd": str(vault_dir / "specs" / "auth.md")}}) == "cobalt-engine"
    assert resolver.resolve({"content": {"url": "https://app.cobalt.example.com/settings"}}) == "cobalt-engine"
    assert resolver.resolve({"content": {"url": "https://github.com/acme/cobalt-engine/pull/12"}}) == "cobalt-engine"
    assert resolver.resolve({"context": {"issue_key": "COB-42"}}) == "cobalt-engine"
    assert resolver.resolve({}, anchors=["issue:COB-99"]) == "cobalt-engine"
    assert resolver.resolve({}, anchors=["pr:acme/cobalt-engine#108"]) == "cobalt-engine"
    assert resolver.resolve({"project": "cobalt-wt-feature"}) == "cobalt-engine"

    # Ambiguous bare repo or shared issue prefix MUST NOT guess; exact owner/repo resolves cleanly
    assert resolver.registry.resolve_project_by_issue("SHR-10") is None
    assert resolver.registry.resolve_project_by_repo("shared-lib") is None
    assert resolver.registry.resolve_project_by_repo("otherorg/shared-lib") == "amber-core"
    assert resolver.registry.resolve_project_by_repo("thirdorg/shared-lib") == "quartz-core"

    # Scope integrity: registered aliases map cleanly; generic/unknown filters stay preserved (never None/global)
    assert resolver.resolve_scope("Cobalt Cloud") == "cobalt-engine"
    assert resolver.resolve_scope("COB-42") == "cobalt-engine"
    assert resolver.resolve_scope("acme/cobalt-engine") == "cobalt-engine"
    assert resolver.resolve_scope("docs") == "docs"
    assert resolver.resolve_scope("empty-lab") == "empty-lab"

    # Ingest events via varied signals and verify unified project attribution + strict miss isolation
    _ingest(hub, "ev_proj_brand", project="Cobalt Cloud", text="Brand mention")
    _ingest(hub, "ev_proj_issue", context={"issue_key": "COB-77"}, text="Issue reference")
    _ingest(hub, "ev_proj_domain", source="browser", kind="page_visit", url="https://docs.cobalt.example.com/api", text="API docs")
    _ingest(hub, "ev_proj_path", source="notes.obsidian", kind="note", context={"file_path": str(vault_dir / "design.md")}, text="Spec")

    q_cobalt = hub.query_relations(project="Cobalt Cloud", agent=True)
    assert q_cobalt["scope"]["project"] == "cobalt-engine"
    assert {it["id"] for it in q_cobalt["timeline"]} == {
        "ev_proj_brand",
        "ev_proj_issue",
        "ev_proj_domain",
        "ev_proj_path",
    }

    # Explicit project miss MUST return empty, NEVER falling back to cobalt-engine!
    for miss in ("empty-lab", "docs"):
        q_miss = hub.query_relations(project=miss, agent=True)
        assert q_miss["timeline"] == []
        assert "ev_proj_brand" not in json.dumps(q_miss)


# ---------------------------------------------------------------------------
# 3. Conservative Person Identity, Anti-Overmerge, Confirm & Split
# ---------------------------------------------------------------------------
def test_person_identity_conservative_resolution_anti_overmerge_confirm_and_split(hub: HubStore) -> None:
    hub.entity_registry.upsert_person(
        "person:alice-chen",
        display_name="Alice Chen",
        role="tech_lead",
        emails=["alice@example.com"],
        handles={"github": ["alice-c"], "im.chat": ["u_alice_01"]},
        aliases=["Alice", "A. Chen"],
        confirmed=True,
    )
    hub.entity_registry.upsert_person(
        "person:alice-wu",
        display_name="Alice Wu",
        role="designer",
        emails=["alice.wu@example.com"],
        handles={"im.chat": ["u_alice_02"]},
        aliases=["Alice"],
        do_not_merge=["person:alice-chen"],
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()

    t0 = now_ms() - 600_000
    # 4 channels pointing unambiguously to Alice Chen
    _ingest(
        hub,
        "ev_p_im",
        source="im.chat",
        kind="message",
        t_start=t0,
        actor="Alice",
        project="cobalt-engine",
        context={"platform": "im.chat", "actor_handle": "u_alice_01"},
        text="Can we lock the refresh token API today?",
    )
    _ingest(
        hub,
        "ev_p_mail",
        source="mail.local",
        kind="email",
        t_start=t0 + 10_000,
        actor="Alice Chen",
        project="cobalt-engine",
        context={"sender_email": "alice@example.com"},
        text="Sent updated token refresh spec.",
    )
    _ingest(
        hub,
        "ev_p_gh",
        source="code.github",
        kind="pull_request",
        t_start=t0 + 20_000,
        actor="@alice-c",
        project="cobalt-engine",
        context={"platform": "github", "actor_handle": "alice-c"},
        text="Opened PR for refresh token.",
    )
    _ingest(
        hub,
        "ev_p_voice",
        source="voice",
        kind="transcript_segment",
        t_start=t0 + 30_000,
        actor="self",
        project="cobalt-engine",
        context={"participants": ["Alice Chen"]},
        text="Synced with Alice Chen on rollout timeline.",
    )

    # Ambiguous bare "Alice" (shared by Alice Chen & Alice Wu) MUST NOT merge into either!
    _ingest(
        hub,
        "ev_p_ambig",
        source="im.chat",
        kind="message",
        t_start=t0 + 40_000,
        actor="Alice",
        project="cobalt-engine",
        text="Quick question about color palette.",
    )

    # Conflicting signals (Alice Chen email + Alice Wu display name) MUST fail closed to ambiguous!
    conflict = hub.entity_registry.resolve_person(
        email="alice@example.com",
        display_name="Alice Wu",
        source="mail.local",
    )
    assert conflict.status == "ambiguous"
    assert conflict.person_id is None
    assert set(conflict.candidates) == {"person:alice-chen", "person:alice-wu"}

    # Unregistered bare name "Sam" across two different channels MUST NOT auto-merge!
    _ingest(hub, "ev_sam_im", source="im.chat", kind="message", t_start=t0 + 50_000, actor="Sam", text="IM note")
    _ingest(hub, "ev_sam_voice", source="voice", kind="transcript_segment", t_start=t0 + 60_000, actor="self", context={"participants": ["Sam"]}, text="Voice note")
    with hub._tx(False) as conn:
        sam_keys = {
            r[0]
            for r in conn.execute(
                "SELECT entity_key FROM relation_entities WHERE event_id IN ('ev_sam_im','ev_sam_voice') AND entity_type='person' AND entity_key LIKE '%sam%'"
            ).fetchall()
        }
    assert sam_keys == {"person_ref:mention:im.chat:sam", "person_ref:mention:voice:sam"}

    # Querying Alice Chen by email or GitHub handle returns all 4 unambiguous events and NEVER ev_p_ambig!
    q_email = hub.query_relations(person="alice@example.com", agent=True)
    q_gh = hub.query_relations(person="github:alice-c", agent=True)
    assert {it["id"] for it in q_email["timeline"]} == {"ev_p_im", "ev_p_mail", "ev_p_gh", "ev_p_voice"}
    assert {it["id"] for it in q_gh["timeline"]} == {"ev_p_im", "ev_p_mail", "ev_p_gh", "ev_p_voice"}
    assert "ev_p_ambig" not in {it["id"] for it in q_email["timeline"]}

    # Querying ambiguous bare alias "Alice" fails closed with candidates and empty timeline
    q_ambig = hub.query_relations(person="Alice", agent=True)
    assert q_ambig["status"] == "ambiguous_person"
    assert q_ambig["timeline"] == []
    assert set(q_ambig["scope"]["person_resolution"]["candidates"]) == {
        "person:alice-chen",
        "person:alice-wu",
    }

    # Confirm refuses binding an email already owned by a do_not_merge person
    with pytest.raises(ValueError, match="do_not_merge"):
        hub.entity_registry.confirm_person_alias("person:alice-chen", email="alice.wu@example.com")

    # Confirm a new platform handle for Alice Chen, then split a mistakenly attached handle cleanly
    hub.entity_registry.confirm_person_alias(
        "person:alice-chen", platform="linear", handle="alice-lin", alias="AC-Ops"
    )
    res_confirm = hub.entity_registry.resolve_person(platform="linear", handle="alice-lin")
    assert res_confirm.person_id == "person:alice-chen"

    hub.entity_registry.split_person_alias(
        "person:alice-chen",
        new_person_id="person:ac-ops-bot",
        display_name="AC Ops",
        aliases=["AC-Ops"],
        handles={"linear": ["alice-lin"]},
        mark_do_not_merge=True,
    )
    assert hub.entity_registry.are_do_not_merge("person:alice-chen", "person:ac-ops-bot")
    assert hub.entity_registry.resolve_person(platform="linear", handle="alice-lin").person_id == "person:ac-ops-bot"
    assert hub.entity_registry.resolve_person(display_name="AC-Ops").person_id == "person:ac-ops-bot"


# ---------------------------------------------------------------------------
# 4. Work-Item Lifecycle, Temporal Supersession, Causal Provenance & Execution
# ---------------------------------------------------------------------------
def test_work_item_full_lifecycle_temporal_supersession_causal_and_execution(hub: HubStore) -> None:
    hub.entity_registry.upsert_project(
        "cobalt-engine",
        repos=["acme/cobalt-engine"],
        issue_prefixes=["COB-"],
    )
    hub.entity_registry.upsert_person(
        "person:alice-chen",
        display_name="Alice Chen",
        emails=["alice@example.com"],
        handles={"github": ["alice-c"]},
        confirmed=True,
    )
    hub.entity_registry.upsert_person(
        "person:bob-lin",
        display_name="Bob Lin",
        emails=["bob@example.com"],
        handles={"github": ["bob-l"]},
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()

    t0 = now_ms() - 900_000
    # Stage 1: proposed (IM thread)
    _ingest(
        hub,
        "ev_w1_propose",
        source="im.chat",
        kind="message",
        t_start=t0,
        actor="self",
        title="Propose COB-42 token lock",
        text="We need COB-42 to make token refresh atomic.",
        context={
            "thread_id": "eng-room-1",
            "work_item_key": "COB-42",
            "work_item_stage": "proposed",
            "participants": ["alice@example.com"],
        },
    )
    # Stage 2: committed (meeting)
    _ingest(
        hub,
        "ev_w2_commit",
        source="meeting.local",
        kind="meeting_note",
        t_start=t0 + 60_000,
        actor="self",
        title="Weekly sync commitment on COB-42",
        text="Committed COB-42 for Friday shipping.",
        context={
            "meeting_id": "weekly-sync-52",
            "work_item_key": "COB-42",
            "work_item_stage": "committed",
            "assignee": "person:alice-chen",
            "due_at": "2026-12-26",
            "motivated_by": "ev_w1_propose",
        },
    )
    # Stage 3: changed / rescheduled (email supersedes ev_w2_commit)
    _ingest(
        hub,
        "ev_w3_change",
        source="mail.local",
        kind="email",
        t_start=t0 + 120_000,
        actor="Alice Chen",
        title="Reschedule COB-42 deadline",
        text="Moving COB-42 target date to 2026-12-30 after adding concurrency tests.",
        context={
            "sender_email": "alice@example.com",
            "work_item_key": "COB-42",
            "work_item_stage": "changed",
            "supersedes": "ev_w2_commit",
            "reschedules": "ev_w2_commit",
            "due_at": "2026-12-30",
        },
    )
    # Stage 4: in_progress (Agent execution session with checkpoint & commit artifact)
    _ingest(
        hub,
        "ev_w4_exec",
        source="ai_chat",
        kind="chat_turn",
        t_start=t0 + 180_000,
        actor="self",
        title="Codex session working on COB-42",
        text="Implements COB-42 with atomic file lock.",
        context={
            "work_item_key": "COB-42",
            "work_item_stage": "in_progress",
            "agent_session_id": "sess-cob42",
            "provider": "codex",
            "branch": "feat/cob-42-lock",
            "execution_status": "paused",
            "checkpoint": "Unit tests green; awaiting PR review",
            "next_step": "Merge PR #108 after Bob approves",
            "commit_sha": "a1b2c3d4e5f67890",
            "outputs": [{"kind": "commit", "id": "commit:a1b2c3d4e5f6"}],
            "handed_off_to": "person:bob-lin",
        },
    )
    # Stage 5: PR (GitHub) linking causal provenance
    _ingest(
        hub,
        "ev_w5_pr",
        source="code.github",
        kind="pull_request",
        t_start=t0 + 240_000,
        actor="@alice-c",
        title="PR #108: Atomic token refresh",
        text="Fixes COB-42 with atomic lock and retry safety.",
        url="https://github.com/acme/cobalt-engine/pull/108",
        context={
            "platform": "github",
            "actor_handle": "alice-c",
            "repo": "acme/cobalt-engine",
            "work_item_key": "COB-42",
            "work_item_stage": "in_progress",
            "reviewer": "bob@example.com",
            "caused_by": "ev_w3_change",
        },
    )
    # Stage 6: released & verified
    _ingest(
        hub,
        "ev_w6_release",
        source="release.ci",
        kind="release",
        t_start=t0 + 300_000,
        actor="self",
        title="Release v1.4.0",
        text="Deployed COB-42 in v1.4.0.",
        url="https://github.com/acme/cobalt-engine/releases/tag/v1.4.0",
        context={
            "work_item_key": "COB-42",
            "release_tag": "acme/cobalt-engine@v1.4.0",
            "work_item_stage": "released",
            "derived_from": "ev_w5_pr",
        },
    )
    _ingest(
        hub,
        "ev_w7_verify",
        source="im.chat",
        kind="verification",
        t_start=t0 + 360_000,
        actor="Bob Lin",
        title="Verified COB-42 in prod",
        text="COB-42 verified healthy after v1.4.0 rollout.",
        context={
            "actor_email": "bob@example.com",
            "work_item_key": "COB-42",
            "verified": True,
        },
    )

    # Also commit bi-temporal decisions & curated causal link
    cur = hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test-curator",
            decisions=[
                DecisionCurationIn(
                    project="cobalt-engine",
                    topic="cob42_deadline",
                    statement="Ship COB-42 by 2026-12-26",
                    evidence_ids=["ev_w2_commit"],
                )
            ],
            links=[
                CuratedLinkIn(
                    src_id="ev_w7_verify",
                    dst_id="ev_w6_release",
                    relation="derived_from",
                    evidence="Verification confirmed release v1.4.0",
                )
            ],
        ),
        sync_md=False,
    )
    old_dec = cur["committed"]["decisions"][0]
    hub.correct_decision(
        old_dec,
        statement="Ship COB-42 by 2026-12-30 with concurrency test suite",
        evidence_ids=["ev_w3_change"],
    )

    # Query unified work-item view
    res = hub.query_relations(work_item="COB-42", agent=True)
    assert res["status"] == "ok"
    tl_by_id = {it["id"]: it for it in res["timeline"]}
    assert len(tl_by_id) == 7

    # Temporal supersession: ev_w2_commit marked superseded by ev_w3_change
    assert tl_by_id["ev_w2_commit"]["effective_status"] == "superseded"
    assert tl_by_id["ev_w2_commit"]["superseded_by"] == "ev_w3_change"
    assert tl_by_id["ev_w2_commit"]["latest_successor"] == "ev_w3_change"
    assert tl_by_id["ev_w3_change"]["effective_status"] == "active"

    # include_superseded=False keeps only currently active reality
    active_only = hub.query_relations(work_item="COB-42", include_superseded=False, agent=True)
    assert "ev_w2_commit" not in {it["id"] for it in active_only["timeline"]}
    assert "ev_w3_change" in {it["id"] for it in active_only["timeline"]}

    # Work-item full lifecycle trace
    wk_items = {w["work_item_key"]: w for w in res["latest_effective_state"]["work_items"]}
    cob42 = wk_items["work_item:COB-42"]
    assert cob42["project"] == "cobalt-engine"
    assert cob42["latest_stage"] == "verified"
    assert cob42["due_at"] == "2026-12-30"
    stages = [h["stage"] for h in cob42["stage_history"]]
    assert stages == ["proposed", "committed", "changed", "in_progress", "in_progress", "released", "verified"]
    assert "person:alice-chen" in cob42["assignees"]
    assert "session:codex:sess-cob42" in cob42["sessions"]
    assert "commit:a1b2c3d4e5f6" in cob42["artifacts"]

    # Bi-temporal decisions reflect latest active reality
    active_decs = res["latest_effective_state"]["active_decisions"]
    assert len(active_decs) == 1
    assert "2026-12-30" in active_decs[0]["statement"]

    # Execution linkage shows session, checkpoint, artifacts, and handoff
    execs = {e["session_key"]: e for e in res["latest_effective_state"]["executions"]}
    sess = execs["session:codex:sess-cob42"]
    assert sess["provider"] == "codex"
    assert sess["latest_status"] == "paused"
    assert sess["stopped_at"] == "Unit tests green; awaiting PR review"
    assert sess["next_step"] == "Merge PR #108 after Bob approves"
    assert "commit:a1b2c3d4e5f6" in sess["produced_artifacts"]
    assert "person:bob-lin" in sess["handed_off_to"]

    # Causal provenance traces back to L0 evidence_ids
    causal = res["causal_provenance"]
    assert causal["edges"]
    assert {"ev_w1_propose", "ev_w2_commit", "ev_w3_change", "ev_w5_pr", "ev_w6_release", "ev_w7_verify"} <= set(
        causal["evidence_ids"]
    )

    # Anchor & session queries hit exact cross-channel records
    assert "ev_w5_pr" in {it["id"] for it in hub.query_relations(anchor="pr:acme/cobalt-engine#108")["timeline"]}
    assert "ev_w2_commit" in {it["id"] for it in hub.query_relations(anchor="meeting:weekly-sync-52")["timeline"]}
    assert "ev_w1_propose" in {it["id"] for it in hub.query_relations(anchor="thread:im.chat:eng-room-1")["timeline"]}
    assert "ev_w4_exec" in {it["id"] for it in hub.query_relations(session="session:codex:sess-cob42")["timeline"]}


# ---------------------------------------------------------------------------
# 5. Strict local_only / Delete / Expiry / Vault / Direct-SQL Privacy Cascades
# ---------------------------------------------------------------------------
def test_local_only_withdrawal_delete_expiry_and_direct_disruption_cascades(hub: HubStore) -> None:
    hub.entity_registry.upsert_person(
        "person:alice-chen",
        display_name="Alice Chen",
        emails=["alice@example.com"],
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()

    t0 = now_ms() - 120_000
    _ingest(
        hub,
        "ev_pub_1",
        source="im.chat",
        kind="message",
        t_start=t0,
        actor="Alice Chen",
        project="cobalt-engine",
        title="Public COB-88 kickoff",
        text="Public kickoff for COB-88.",
        context={"actor_email": "alice@example.com", "work_item_key": "COB-88", "work_item_stage": "committed"},
        tier="shareable",
    )
    # Ingest a local_only event referencing the same person, project, work_item, and superseding ev_pub_1
    _ingest(
        hub,
        "ev_priv_secret",
        source="im.chat",
        kind="message",
        t_start=t0 + 5_000,
        actor="Alice Chen",
        project="cobalt-engine",
        title="ConfidentialSalaryTitle",
        text="ConfidentialSalaryPhrase supersedes public plan.",
        context={
            "actor_email": "alice@example.com",
            "work_item_key": "COB-88",
            "supersedes": "ev_pub_1",
            "caused_by": "ev_pub_1",
            "agent_session_id": "sess-priv",
            "checkpoint": "ConfidentialCheckpoint",
        },
        tier="local_only",
    )

    # Zero derived rows exist in SQLite for local_only events!
    with hub._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_priv_secret'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_priv_secret'").fetchone()[0] == 0

    for view in (
        hub.query_relations(project="cobalt-engine", agent=True),
        hub.query_relations(person="alice@example.com", agent=True),
        hub.query_relations(work_item="COB-88", agent=True),
        hub.query_relations(item_id="ev_pub_1", agent=True),
        hub.related(item_id="ev_pub_1", include_relations=True, agent=True),
    ):
        dump = json.dumps(view, ensure_ascii=False)
        assert "ev_priv_secret" not in dump
        assert "ConfidentialSalary" not in dump
        assert "ConfidentialCheckpoint" not in dump
    assert hub.query_relations(work_item="COB-88", agent=True)["timeline"][0]["superseded_by"] is None

    # Shareable successor -> visible -> downgrade to local_only -> IMMEDIATELY purged -> restore -> visible again!
    _ingest(
        hub,
        "ev_pub_2",
        source="mail.local",
        kind="email",
        t_start=t0 + 10_000,
        actor="Alice Chen",
        project="cobalt-engine",
        title="Public COB-88 update",
        text="Revised COB-88 plan.",
        context={
            "sender_email": "alice@example.com",
            "work_item_key": "COB-88",
            "work_item_stage": "changed",
            "supersedes": "ev_pub_1",
        },
        tier="shareable",
    )
    q_before = hub.query_relations(work_item="COB-88", agent=True)
    assert {it["id"] for it in q_before["timeline"]} == {"ev_pub_1", "ev_pub_2"}
    assert q_before["timeline"][0]["superseded_by"] == "ev_pub_2"

    # Downgrade ev_pub_2 -> local_only
    hub.update_raw_privacy("ev_pub_2", "local_only")
    with hub._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_pub_2'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_pub_2'").fetchone()[0] == 0
    q_after_down = hub.query_relations(work_item="COB-88", agent=True)
    assert "ev_pub_2" not in json.dumps(q_after_down)
    assert q_after_down["timeline"][0]["superseded_by"] is None

    # Restore ev_pub_2 -> shareable
    hub.update_raw_privacy("ev_pub_2", "shareable")
    q_restored = hub.query_relations(work_item="COB-88", agent=True)
    assert {it["id"] for it in q_restored["timeline"]} == {"ev_pub_1", "ev_pub_2"}

    # Live read-time defense-in-depth: direct SQL disruption (expired / vault / private) without callbacks!
    for clause in (
        "valid_until = 1",
        "privacy_tier = 'local_only'",
        "source = 'vault.fields'",
    ):
        with hub._tx(True) as conn:
            conn.execute(f"UPDATE raw_events SET {clause} WHERE id='ev_pub_2'")
        q_dis = hub.query_relations(work_item="COB-88", agent=True)
        assert "ev_pub_2" not in json.dumps(q_dis)
        assert q_dis["timeline"][0]["superseded_by"] is None
        with hub._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET valid_until=NULL, privacy_tier='shareable', source='mail.local' WHERE id='ev_pub_2'"
            )

    # Hard delete cascade removes derived relation rows & hides ev_pub_2 permanently
    hub.delete_raw("ev_pub_2")
    with hub._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_pub_2'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_pub_2'").fetchone()[0] == 0
    assert "ev_pub_2" not in json.dumps(hub.query_relations(work_item="COB-88", agent=True))

    # Partially restricted decision/episode MUST NOT leak any seed events in agent mode
    _ingest(hub, "ev_mix_a", project="cobalt-engine", text="Mixed A", tier="shareable")
    _ingest(hub, "ev_mix_b", project="cobalt-engine", text="Mixed B", tier="shareable")
    dec_res = hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="cobalt-engine",
                    topic="mixed_dec",
                    statement="Mixed claim",
                    evidence_ids=["ev_mix_a", "ev_mix_b"],
                )
            ],
        ),
        sync_md=False,
    )
    mix_dec_id = dec_res["committed"]["decisions"][0]
    with hub._tx(True) as conn:
        conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id='ev_mix_b'")
    q_mix = hub.query_relations(item_id=mix_dec_id, agent=True)
    assert q_mix["timeline"] == []
    assert q_mix["latest_effective_state"]["active_decisions"] == []


# ---------------------------------------------------------------------------
# 6. L0 Rebuild Reconstructs Derived Relations & Preserves Privacy Overrides
# ---------------------------------------------------------------------------
def test_l0_rebuild_reconstructs_relations_and_preserves_privacy_overrides(hub: HubStore) -> None:
    hub.entity_registry.upsert_project("cobalt-engine", issue_prefixes=["COB-"])
    hub.entity_registry.upsert_person(
        "person:alice-chen",
        display_name="Alice Chen",
        emails=["alice@example.com"],
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()

    t0 = now_ms() - 100_000
    _ingest(
        hub,
        "ev_l0_1",
        source="mail.local",
        kind="email",
        t_start=t0,
        actor="Alice Chen",
        title="L0 kickoff COB-55",
        text="Start COB-55.",
        context={"sender_email": "alice@example.com", "work_item_key": "COB-55", "work_item_stage": "committed"},
        write_l0=True,
    )
    _ingest(
        hub,
        "ev_l0_2",
        source="mail.local",
        kind="email",
        t_start=t0 + 5_000,
        actor="Alice Chen",
        title="L0 private note COB-55",
        text="Later downgraded to local_only.",
        context={
            "sender_email": "alice@example.com",
            "work_item_key": "COB-55",
            "supersedes": "ev_l0_1",
        },
        write_l0=True,
    )
    hub.update_raw_privacy("ev_l0_2", "local_only")

    # Wipe derived relation tables completely and rebuild from immutable L0
    with hub._tx(True) as conn:
        conn.execute("DELETE FROM relation_entities")
        conn.execute("DELETE FROM relation_edges")
    stats = hub.rebuild_from_l0()
    assert stats["replayed_raw_events"] == 2

    q = hub.query_relations(work_item="COB-55", agent=True)
    assert [it["id"] for it in q["timeline"]] == ["ev_l0_1"]
    assert q["timeline"][0]["superseded_by"] is None
    assert "person:alice-chen" in {p["person_key"] for p in q["people_summary"]}
    with hub._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_l0_2'").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 7. MCP (Compact 7-tool & Full 18-tool) + CLI `raw-memory relations`
# ---------------------------------------------------------------------------
def test_mcp_and_cli_cross_channel_relations_surfaces(hub: HubStore, capsys) -> None:
    # CLI project-upsert & person-upsert + person-confirm + registry
    assert (
        hub_cli.main(
            [
                "relations",
                "project-upsert",
                "cobalt-engine",
                "--data-dir",
                str(hub.data_dir),
                "--display-name",
                "Cobalt Engine",
                "--alias",
                "Cobalt Cloud",
                "--repo",
                "acme/cobalt-engine",
                "--issue-prefix",
                "COB-",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["project_id"] == "cobalt-engine"

    assert (
        hub_cli.main(
            [
                "relations",
                "person-upsert",
                "person:alice-chen",
                "--data-dir",
                str(hub.data_dir),
                "--display-name",
                "Alice Chen",
                "--email",
                "alice@example.com",
                "--handle",
                "github:alice-c",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["person_id"] == "person:alice-chen"

    hub.project_resolver.reload_aliases()
    t0 = now_ms() - 50_000
    _ingest(
        hub,
        "ev_mcp_1",
        source="code.github",
        kind="pull_request",
        t_start=t0,
        actor="@alice-c",
        title="PR #201: Cobalt caching",
        text="Fixes COB-201.",
        url="https://github.com/acme/cobalt-engine/pull/201",
        context={
            "platform": "github",
            "actor_handle": "alice-c",
            "repo": "acme/cobalt-engine",
            "work_item_key": "COB-201",
            "work_item_stage": "in_progress",
            "agent_session_id": "sess-mcp-1",
            "provider": "codex",
            "execution_status": "in_progress",
            "checkpoint": "Benchmarks running",
        },
    )
    _ingest(
        hub,
        "ev_mcp_priv",
        source="im.chat",
        kind="message",
        t_start=t0 + 1000,
        actor="Alice Chen",
        project="cobalt-engine",
        title="SecretLocalOnly",
        text="Never expose this local_only note.",
        context={"actor_email": "alice@example.com", "work_item_key": "COB-201"},
        tier="local_only",
    )

    # CLI query & rebuild
    assert hub_cli.main(["relations", "rebuild", "--data-dir", str(hub.data_dir)]) == 0
    rb_out = json.loads(capsys.readouterr().out)
    assert rb_out["events_indexed"] == 1

    assert (
        hub_cli.main(
            ["relations", "query", "--data-dir", str(hub.data_dir), "--work-item", "COB-201"]
        )
        == 0
    )
    cli_q = json.loads(capsys.readouterr().out)
    assert [it["id"] for it in cli_q["timeline"]] == ["ev_mcp_1"]
    assert "SecretLocalOnly" not in json.dumps(cli_q)

    # MCP compact profile keeps exact 7 tools & exposes cross-channel find_related + recall_memory
    mcp_compact = build_mcp_server(hub, profile="compact")

    async def _run_mcp():
        tools = await mcp_compact.list_tools()
        assert len(tools) == 7
        _, rel_res = await mcp_compact.call_tool(
            "find_related", {"work_item": "COB-201"}
        )
        assert [it["id"] for it in rel_res["items"]] == ["ev_mcp_1"]
        assert rel_res["relations"]["latest_effective_state"]["work_items"][0]["work_item_key"] == "work_item:COB-201"
        assert "SecretLocalOnly" not in json.dumps(rel_res)

        _, rel_anchor = await mcp_compact.call_tool(
            "find_related", {"anchor": "pr:acme/cobalt-engine#201"}
        )
        assert [it["id"] for it in rel_anchor["items"]] == ["ev_mcp_1"]

        _, rel_person = await mcp_compact.call_tool(
            "find_related", {"person": "alice@example.com"}
        )
        assert [it["id"] for it in rel_person["items"]] == ["ev_mcp_1"]
        assert "SecretLocalOnly" not in json.dumps(rel_person)

    asyncio.run(_run_mcp())

    # recall_memory(scope="project") resolves brand alias & attaches cross_channel_relations
    rec_proj = execute_recall(hub, project="Cobalt Cloud", scope="project")
    assert rec_proj["project"] == "cobalt-engine"
    assert rec_proj["cross_channel_relations"]["work_items"][0]["work_item_key"] == "work_item:COB-201"
    assert "SecretLocalOnly" not in json.dumps(rec_proj)

    rec_miss = execute_recall(hub, project="empty-lab", scope="project")
    assert rec_miss["cross_channel_relations"]["work_items"] == []
    assert "ev_mcp_1" not in json.dumps(rec_miss)


# ---------------------------------------------------------------------------
# 8. Hardening Regressions (Review Findings #1-#11)
# ---------------------------------------------------------------------------
def test_hardening_private_decision_memory_endpoints_voice_and_filter_guards(
    hub: HubStore, tmp_path: Path
) -> None:
    from context_hub.models import MemoryCurationIn

    t0 = now_ms() - 200_000
    hub.entity_registry.upsert_project("cobalt-engine", issue_prefixes=["COB-"])
    hub.entity_registry.upsert_person(
        "person:alice-chen",
        display_name="Alice Chen",
        emails=["alice@example.com"],
        handles={"github": ["alice-c"]},
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()

    # 1. Corrupt entity_registry.json MUST refuse subsequent mutation rather than clobbering
    corrupt_dir = tmp_path / "corrupt_mut"
    corrupt_dir.mkdir()
    (corrupt_dir / "entity_registry.json").write_text("{bad-json", encoding="utf-8")
    corrupt_reg = EntityRegistry(corrupt_dir)
    with pytest.raises(ValueError, match="corrupt or symlinked"):
        corrupt_reg.upsert_project("new-proj")

    # 2. Anti-overmerge: unregistered email, handle, or person_id MUST NOT resolve via alias
    res_unreg_email = hub.entity_registry.resolve_person(
        email="alice.chen@other-corp.example",
        display_name="Alice Chen",
        source="mail.local",
    )
    assert res_unreg_email.person_id is None
    assert res_unreg_email.status == "scoped"
    assert res_unreg_email.scoped_key == "person_ref:email:alice.chen@other-corp.example"

    res_unreg_handle = hub.entity_registry.resolve_person(
        platform="github",
        handle="alice-different",
        display_name="Alice Chen",
        source="code.github",
    )
    assert res_unreg_handle.person_id is None
    assert res_unreg_handle.status == "scoped"
    assert res_unreg_handle.scoped_key == "person_ref:handle:github:alice-different"

    res_unreg_pid = hub.entity_registry.resolve_person(
        person_id="person:unknown-alice",
        display_name="Alice Chen",
        source="im.chat",
    )
    assert res_unreg_pid.person_id is None
    assert res_unreg_pid.status == "ambiguous"

    # 3. Relative doc_path MUST NOT clobber explicit project during reconcile_projects()
    _ingest(
        hub,
        "ev_doc_rel",
        source="notes.obsidian",
        kind="doc_edit",
        t_start=t0,
        project="cobalt-engine",
        context={"doc_path": "specs/auth-v2.md"},
        text="Spec draft",
    )
    hub.reconcile_projects()
    assert hub.get_raw("ev_doc_rel")["project"] == "cobalt-engine"

    # 4. local_only decision & unreviewed/local_only memory MUST NOT leak via item_id OR edge endpoints!
    _ingest(
        hub,
        "ev_share_base",
        source="im.chat",
        kind="message",
        t_start=t0 + 1000,
        project="cobalt-engine",
        context={"work_item_key": "COB-300", "work_item_stage": "committed"},
        text="Public base event for COB-300",
    )
    cur = hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            decisions=[
                DecisionCurationIn(
                    project="cobalt-engine",
                    topic="private_dec",
                    statement="Owner-only decision",
                    evidence_ids=["ev_share_base"],
                )
            ],
            memories=[
                MemoryCurationIn(
                    title="Private Mem",
                    body="Owner-only memory",
                    project="cobalt-engine",
                    evidence_ids=["ev_share_base"],
                )
            ],
        ),
        sync_md=False,
    )
    priv_dec_id = cur["committed"]["decisions"][0]
    priv_mem_id = cur["committed"]["memories"][0]
    with hub._tx(True) as conn:
        conn.execute("UPDATE decisions SET privacy_tier='local_only' WHERE id=?", (priv_dec_id,))
        conn.execute("UPDATE memories SET needs_review=1 WHERE id=?", (priv_mem_id,))

    # Shareable event linking directly to those withheld decision & memory IDs
    _ingest(
        hub,
        "ev_links_withheld",
        source="mail.local",
        kind="email",
        t_start=t0 + 2000,
        project="cobalt-engine",
        context={
            "work_item_key": "COB-300",
            "supersedes": priv_dec_id,
            "motivated_by": priv_mem_id,
        },
        text="Follow-up on COB-300",
    )
    assert hub.query_relations(item_id=priv_dec_id, agent=True)["timeline"] == []
    assert hub.query_relations(item_id=priv_mem_id, agent=True)["timeline"] == []
    q_cob300 = hub.query_relations(work_item="COB-300", agent=True)
    dump_300 = json.dumps(q_cob300)
    assert priv_dec_id not in dump_300
    assert priv_mem_id not in dump_300

    # 5. Unattributed scheduled voice clip sharing anchor MUST NOT leak through store.related()
    _ingest(
        hub,
        "ev_voice_unattr",
        source="voice",
        kind="transcript_segment",
        t_start=t0 + 3000,
        actor="self",
        project="cobalt-engine",
        title="UnattributedAmbientTitle",
        text="Unattributed ambient voice mentioning COB-300.",
        context={"capture_mode": "scheduled", "work_item_key": "COB-300"},
        tier="shareable",
    )
    rel_out = hub.related(item_id="ev_share_base", agent=True)
    assert "ev_voice_unattr" not in json.dumps(rel_out)
    assert "UnattributedAmbientTitle" not in json.dumps(rel_out)

    # 6. Explicit unresolved filters (person='bot' / 'person:ghost' / text+empty-lab) NEVER fall back to global!
    for kwargs in (
        {"person": "bot"},
        {"person": "person:ghost-does-not-exist"},
        {"work_item": "work_item:"},
        {"session": "session:"},
    ):
        assert hub.query_relations(agent=True, **kwargs)["timeline"] == []

    rel_miss_text = hub.related(text="COB-300", project="empty-lab", agent=True)
    assert rel_miss_text["items"] == []
    assert "ev_share_base" not in json.dumps(rel_miss_text)

    # 7. verify_voice_transcript secret downgrade purges derived relations; curated link & target restore preserve edges!
    _ingest(
        hub,
        "ev_voice_edit",
        source="voice",
        kind="transcript_segment",
        t_start=t0 + 4000,
        actor="self",
        project="cobalt-engine",
        title="Voice note",
        text="Clean voice note on COB-301.",
        context={"work_item_key": "COB-301"},
        tier="shareable",
    )
    with hub._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_voice_edit'").fetchone()[0] > 0
    hub.verify_voice_transcript(
        "ev_voice_edit",
        verified_text="Leaked token ghp_" + "x" * 36 + " on COB-301",
        verified=True,
    )
    with hub._tx(False) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_voice_edit'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_voice_edit'").fetchone()[0] == 0

    # Target downgrade -> restore preserves incoming supersedes/curated edges cleanly
    _ingest(hub, "ev_t_old", project="cobalt-engine", t_start=t0 + 5000, context={"work_item_key": "COB-302"}, text="Old")
    _ingest(
        hub,
        "ev_t_new",
        project="cobalt-engine",
        t_start=t0 + 6000,
        context={"work_item_key": "COB-302", "supersedes": "ev_t_old"},
        text="New supersedes old",
    )
    hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            links=[CuratedLinkIn(src_id="ev_t_new", dst_id="ev_t_old", relation="derived_from", evidence="curated")],
        ),
        sync_md=False,
    )
    # Re-syncing ev_t_new via privacy tier toggle keeps curated link intact
    hub.update_raw_privacy("ev_t_new", "redacted")
    q_cur = hub.query_relations(work_item="COB-302", agent=True)
    assert any(e["relation"] == "derived_from" for e in q_cur["causal_provenance"]["edges"])

    # Downgrade target ev_t_old -> local_only purges edges -> restore shareable brings incoming edges back!
    hub.update_raw_privacy("ev_t_old", "local_only")
    assert "ev_t_old" not in json.dumps(hub.query_relations(work_item="COB-302", agent=True))
    hub.update_raw_privacy("ev_t_old", "shareable")
    q_back = hub.query_relations(work_item="COB-302", agent=True)
    tl_back = {it["id"]: it for it in q_back["timeline"]}
    assert tl_back["ev_t_old"]["superseded_by"] == "ev_t_new"
    assert any(e["relation"] == "derived_from" for e in q_back["causal_provenance"]["edges"])

    # 8. Blob-backed long body keeps text-extracted causal edge after rebuild_all_relations()
    long_body = ("padding text " * 120) + "\nFixes COB-404 with full blob hydration."
    _ingest(
        hub,
        "ev_blob_fix",
        source="code.github",
        kind="pull_request",
        t_start=t0 + 7000,
        project="cobalt-engine",
        text=long_body,
    )
    hub.reconcile_relations()
    q_blob = hub.query_relations(work_item="COB-404", agent=True)
    assert any(
        e["relation"] == "fixes" and e["dst_id"] == "work_item:COB-404"
        for e in q_blob["causal_provenance"]["edges"]
    )


# ---------------------------------------------------------------------------
# 9. Acceptance Caveat Fixes: Store Sync Ordering, Blob Promotion, Hygiene & 03-08 Bridge
# ---------------------------------------------------------------------------
def test_ingest_changed_claim_clears_stale_curated_edges_and_inplace_privacy_sync(
    hub: HubStore,
) -> None:
    t0 = now_ms() - 120_000
    # 1. changed_claim=True update MUST NOT leave stale curated link in relation_edges!
    _ingest(
        hub,
        "ev_cc_target",
        source="email.local",
        kind="email",
        t_start=t0,
        project="cobalt-engine",
        text="Target requirement",
    )
    _ingest(
        hub,
        "ev_cc_src",
        source="email.local",
        kind="email",
        t_start=t0 + 1000,
        project="cobalt-engine",
        text="Initial claim linking to target",
    )
    hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            links=[
                CuratedLinkIn(
                    src_id="ev_cc_src",
                    dst_id="ev_cc_target",
                    relation="caused_by",
                    evidence="Curated link before claim edit",
                )
            ],
        ),
        sync_md=False,
    )
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges WHERE src_id='ev_cc_src' AND dst_id='ev_cc_target'"
            ).fetchone()[0]
            == 1
        )

    # Re-ingest same (source, connector, source_id) with edited body -> changed_claim=True
    hub.ingest_event(
        RawEventIn(
            source="email.local",
            kind="email",
            t_start=t0 + 1000,
            actor="self",
            project="cobalt-engine",
            content={"title": "Edited", "text": "Completely rewritten unrelated text"},
            provenance={"connector": "test/email.local", "source_id": "src:ev_cc_src"},
            privacy={"tier": "shareable"},
        ),
        write_l0=False,
        sync_md=False,
    )
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM links WHERE src_id='ev_cc_src' OR dst_id='ev_cc_src'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges WHERE src_id='ev_cc_src' AND dst_id='ev_cc_target'"
            ).fetchone()[0]
            == 0
        )

    # 1b. Editing the TARGET endpoint `dst_id` (`changed_claim=True`) MUST also purge curated
    #     incoming edges while preserving non-curated explicit incoming edges (e.g. `supersedes`).
    _ingest(
        hub,
        "ev_dst_target",
        source="email.local",
        kind="email",
        t_start=t0 + 1200,
        project="cobalt-engine",
        context={"work_item_key": "COB-500"},
        text="Target v1",
    )
    _ingest(
        hub,
        "ev_dst_src",
        source="email.local",
        kind="email",
        t_start=t0 + 1300,
        project="cobalt-engine",
        context={"work_item_key": "COB-500", "supersedes": "ev_dst_target"},
        text="Explicit successor",
    )
    hub.commit_curation_batch(
        CurationBatchIn(
            curator_agent="test",
            links=[
                CuratedLinkIn(
                    src_id="ev_dst_src",
                    dst_id="ev_dst_target",
                    relation="caused_by",
                    evidence="Curated edge pointing to target",
                )
            ],
        ),
        sync_md=False,
    )
    # Edit target `ev_dst_target` (changed_claim=True)
    hub.ingest_event(
        RawEventIn(
            source="email.local",
            kind="email",
            t_start=t0 + 1200,
            actor="self",
            project="cobalt-engine",
            content={"title": "Target v2", "text": "Edited target content"},
            context={"work_item_key": "COB-500"},
            provenance={"connector": "test/email.local", "source_id": "src:ev_dst_target"},
            privacy={"tier": "shareable"},
        ),
        write_l0=False,
        sync_md=False,
    )
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM links "
                "WHERE (src_id='ev_dst_target' OR dst_id='ev_dst_target') AND method LIKE 'curator:%'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges "
                "WHERE dst_kind='raw' AND dst_id='ev_dst_target' "
                "AND json_extract(metadata_json, '$.curated') = 1"
            ).fetchone()[0]
            == 0
        )
        # Non-curated explicit `supersedes` edge from ev_dst_src -> ev_dst_target stays intact
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges "
                "WHERE src_id='ev_dst_src' AND dst_id='ev_dst_target' AND relation='supersedes'"
            ).fetchone()[0]
            == 1
        )

    # 2. In-place downgrade to local_only via ingest_event purges incoming dead edges;
    #    in-place restore to shareable re-syncs incoming edges cleanly!
    _ingest(
        hub,
        "ev_ip_old",
        source="email.local",
        kind="email",
        t_start=t0 + 2000,
        project="cobalt-engine",
        context={"work_item_key": "COB-501"},
        text="Original plan",
    )
    _ingest(
        hub,
        "ev_ip_new",
        source="email.local",
        kind="email",
        t_start=t0 + 3000,
        project="cobalt-engine",
        context={"work_item_key": "COB-501", "supersedes": "ev_ip_old"},
        text="Updated plan superseding old",
    )
    # Downgrade ev_ip_old in-place via ingest_event update branch (changed text + local_only) ->
    # incoming edge from ev_ip_new MUST be purged!
    hub.ingest_event(
        RawEventIn(
            source="email.local",
            kind="email",
            t_start=t0 + 2000,
            actor="self",
            project="cobalt-engine",
            content={"title": "Event", "text": "Original plan edited with private detail"},
            context={"work_item_key": "COB-501"},
            provenance={"connector": "test/email.local", "source_id": "src:ev_ip_old"},
            privacy={"tier": "local_only"},
        ),
        write_l0=False,
        sync_md=False,
    )
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges WHERE dst_kind='raw' AND dst_id='ev_ip_old'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_ip_old'"
            ).fetchone()[0]
            == 0
        )

    # Upgrade ev_ip_old back to shareable via ingest_event update branch ->
    # incoming supersedes edge from ev_ip_new MUST be restored!
    hub.ingest_event(
        RawEventIn(
            source="email.local",
            kind="email",
            t_start=t0 + 2000,
            actor="self",
            project="cobalt-engine",
            content={"title": "Event", "text": "Original plan sanitized for sharing"},
            context={"work_item_key": "COB-501"},
            provenance={"connector": "test/email.local", "source_id": "src:ev_ip_old"},
            privacy={"tier": "shareable"},
        ),
        write_l0=False,
        sync_md=False,
    )
    q_restored = hub.query_relations(work_item="COB-501", agent=True)
    tl_map = {it["id"]: it for it in q_restored["timeline"]}
    assert tl_map["ev_ip_old"]["superseded_by"] == "ev_ip_new"

    # 3. repair_raw_hygiene cleans orphan relation_entities & relation_edges from deleted/local_only rows
    with hub._tx(True) as conn:
        conn.execute("UPDATE raw_events SET deleted=1 WHERE id='ev_ip_old'")
    dry = hub.repair_raw_hygiene(dry_run=True)
    assert dry["relation_entity_orphans_found"] >= 1
    assert dry["relation_edge_orphans_found"] >= 1
    assert dry["relation_entity_orphans_purged"] == 0
    fixed = hub.repair_raw_hygiene(dry_run=False)
    assert fixed["relation_entity_orphans_purged"] >= 1
    assert fixed["relation_edge_orphans_purged"] >= 1
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_ip_old'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_ip_old' OR dst_id='ev_ip_old'"
            ).fetchone()[0]
            == 0
        )


def test_promote_episode_project_preserves_blob_tail_causal_edges_after_slim_index(
    hub: HubStore,
) -> None:
    t0 = now_ms() - 60_000
    # Event with NULL project and causal reference located after the 512-char slim preview boundary
    tail_body = ("context padding " * 60) + "\nFixes COB-707 after slim index compaction."
    res = _ingest(
        hub,
        "ev_promo_blob",
        source="ai_chat",
        kind="chat_turn",
        t_start=t0,
        project=None,
        text=tail_body,
        context={"session_id": "promo-sess-1"},
    )
    ep_id = res["episode_id"]
    assert hub.get_raw("ev_promo_blob")["project"] is None

    # Compact L1 index so body_text & event_json are trimmed to 512 chars while blob keeps full text
    hub.compact_l1_index(
        dry_run=False, slim_graph=False, blob_threshold=512, preview_chars=512, vacuum=False
    )

    with hub._tx(True) as conn:
        hub._promote_episode_project(conn, ep_id, "cobalt-engine", now_ms())

    assert hub.get_raw("ev_promo_blob")["project"] == "cobalt-engine"
    q = hub.query_relations(work_item="COB-707", agent=True)
    assert any(
        e["relation"] == "fixes"
        and e["dst_id"] == "work_item:COB-707"
        and e["project"] == "cobalt-engine"
        for e in q["causal_provenance"]["edges"]
    )


def test_cross_module_contract_bridge_03_04_05_06_07_08(hub: HubStore) -> None:
    hub.entity_registry.upsert_project(
        "cobalt-engine",
        repos=["acme/cobalt-engine"],
        issue_prefixes=["COB-"],
    )
    hub.entity_registry.upsert_person(
        "person:alice-chen",
        display_name="Alice Chen",
        emails=["alice@example.com"],
        handles={"github": ["alice-c"]},
        confirmed=True,
    )
    hub.project_resolver.reload_aliases()
    t0 = now_ms() - 300_000

    # 03: Merged GitHub PR (`state="merged"`, `linked_issue`, `head_sha`) MUST NOT be classified as in_progress!
    pr_res = _ingest(
        hub,
        "ev_br_pr",
        source="dev.github",
        kind="pull_request",
        t_start=t0,
        actor="@alice-c",
        title="Merged PR #310",
        text="Merged PR for token cache.",
        url="https://github.com/acme/cobalt-engine/pull/310",
        context={
            "platform": "github",
            "actor_handle": "alice-c",
            "repo": "acme/cobalt-engine",
            "linked_issue": "COB-810",
            "state": "merged",
            "head_sha": "deadbeef12345678",
        },
    )
    assert "commit:deadbeef1234" in pr_res["event"]["anchors"]
    assert "issue:COB-810" in pr_res["event"]["anchors"]
    assert pr_res["event"]["project"] == "cobalt-engine"

    # 03: Linear issue (`identifier`, `work_lifecycle="ticketed"`) + release unified `release:{repo}@{tag}`
    lin_res = _ingest(
        hub,
        "ev_br_lin",
        source="dev.linear",
        kind="issue",
        t_start=t0 - 10_000,
        title="COB-810 Token cache",
        text="Ticket created in Linear.",
        context={"identifier": "COB-810", "work_lifecycle": "ticketed"},
    )
    assert lin_res["event"]["project"] == "cobalt-engine"
    assert "issue:COB-810" in lin_res["event"]["anchors"]

    rel_res = _ingest(
        hub,
        "ev_br_rel",
        source="dev.releases",
        kind="release",
        t_start=t0 + 10_000,
        title="Release v2.1.0",
        text="Shipped v2.1.0",
        url="https://github.com/acme/cobalt-engine/releases/tag/v2.1.0",
        context={
            "repo": "acme/cobalt-engine",
            "release_tag": "v2.1.0",
            "linked_issue": "COB-810",
            "work_lifecycle": "deployed",
            "sha": "cafebabe98765432",
        },
    )
    # Unified release format: ONLY release:acme/cobalt-engine@v2.1.0 (no conflicting bare release:v2.1.0!)
    rel_anchors = [a for a in rel_res["event"]["anchors"] if a.startswith("release:")]
    assert rel_anchors == ["release:acme/cobalt-engine@v2.1.0"]
    assert "commit:cafebabe9876" in rel_res["event"]["anchors"]

    # 04: Email with RFC-2822 `from`, `commitment_stage="promise"`, `deadline_hints`
    _ingest(
        hub,
        "ev_br_mail_promise",
        source="email.local",
        kind="email",
        t_start=t0 + 20_000,
        actor=None,
        title="Promise on COB-811",
        text="We promise to deliver COB-811 by end of month.",
        context={
            "from": "Alice Chen <alice@example.com>",
            "work_item_key": "COB-811",
            "commitment_stage": "promise",
            "deadline_hints": ["2026-12-31"],
        },
    )
    # 04: `commitment_stage="reschedule_or_cancel"` with deadline_hints -> changed; without -> cancelled
    _ingest(
        hub,
        "ev_br_mail_resched",
        source="email.local",
        kind="email",
        t_start=t0 + 30_000,
        actor=None,
        title="Reschedule COB-811",
        text="Pushing COB-811 to 2027-01-05.",
        context={
            "from": "alice@example.com",
            "work_item_key": "COB-811",
            "commitment_stage": "reschedule_or_cancel",
            "deadline_hints": [{"date": "2027-01-05"}],
        },
    )
    _ingest(
        hub,
        "ev_br_mail_cancel",
        source="email.local",
        kind="email",
        t_start=t0 + 40_000,
        actor=None,
        title="Cancel COB-812",
        text="Dropping COB-812.",
        context={
            "from": "Alice Chen <alice@example.com>",
            "work_item_key": "COB-812",
            "commitment_stage": "reschedule_or_cancel",
        },
    )

    # 05/06: `calendar_event:` high-specificity anchor joins calendar & voice events
    cal_a = _ingest(
        hub,
        "ev_br_cal",
        source="calendar.local",
        kind="calendar_event",
        t_start=t0 + 50_000,
        title="Design review",
        text="Calendar invite",
        context={"calendar_event_id": "cal-sync-99"},
    )
    cal_b = _ingest(
        hub,
        "ev_br_voice_cal",
        source="voice",
        kind="transcript_segment",
        t_start=t0 + 51_000,
        title="Design review voice",
        text="Voice transcript from calendar sync",
        context={"calendar_event_id": "cal-sync-99"},
    )
    assert "calendar_event:cal-sync-99" in cal_a["event"]["anchors"]
    assert "calendar_event:cal-sync-99" in cal_b["event"]["anchors"]
    rel_cal = hub.related(item_id="ev_br_cal", agent=True)
    assert "ev_br_voice_cal" in {it["id"] for it in rel_cal["items"]}
    q_cal = hub.query_relations(anchor="calendar_event:cal-sync-99", agent=True)
    assert {it["id"] for it in q_cal["timeline"]} == {"ev_br_cal", "ev_br_voice_cal"}

    # 07/08: `file_path`, `document_name`, `source_document` anchors + `copied_from_window` / `switched_to_window`
    win_ev = _ingest(
        hub,
        "ev_br_win",
        source="window",
        kind="window_focus",
        t_start=t0 + 60_000,
        project="cobalt-engine",
        title="Editor focus",
        text="Editing architecture spec",
        device="test-device",
        context={
            "app_bundle": "org.example.editor",
            "file_path": "/work/cobalt-engine/docs/arch.md",
            "document_name": "arch.md",
        },
    )
    clip_ev = _ingest(
        hub,
        "ev_br_clip",
        source="clipboard",
        kind="copy",
        t_start=t0 + 61_000,
        project="cobalt-engine",
        title="Copied snippet",
        text="Copied spec paragraph",
        device="test-device",
        context={"app_bundle": "org.example.editor"},
    )
    assert "path:/work/cobalt-engine/docs/arch.md" in win_ev["event"]["anchors"]
    assert "doc:arch.md" in win_ev["event"]["anchors"]
    # The window projection is revocable. It never enters the copy's L0 payload.
    assert "doc:arch.md" not in clip_ev["event"]["anchors"]
    assert "doc:arch.md" in hub.get_raw("ev_br_clip", agent=True)["anchors"]
    with hub._tx(False) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM relation_edges WHERE dimension='execution' AND relation='copied_from_window' AND src_id='ev_br_clip' AND dst_id='ev_br_win'"
            ).fetchone()[0]
            == 1
        )

    # Verify stages & email resolution end-to-end
    q_810 = hub.query_relations(work_item="COB-810", agent=True)
    stages_810 = {it["id"]: it["stage"] for it in q_810["timeline"]}
    assert stages_810["ev_br_lin"] == "proposed"
    assert stages_810["ev_br_pr"] == "closed"  # merged PR -> closed, NOT in_progress!
    assert stages_810["ev_br_rel"] == "released"

    q_811 = hub.query_relations(work_item="COB-811", agent=True)
    stages_811 = {it["id"]: it["stage"] for it in q_811["timeline"]}
    assert stages_811["ev_br_mail_promise"] == "committed"
    assert stages_811["ev_br_mail_resched"] == "changed"
    assert q_811["latest_effective_state"]["work_items"][0]["due_at"] == "2027-01-05"
    assert "person:alice-chen" in {p["person_key"] for p in q_811["people_summary"]}

    q_812 = hub.query_relations(work_item="COB-812", agent=True)
    assert q_812["timeline"][0]["stage"] == "cancelled"

    # 03: Non-production preview deployment (`deployed_preview` / `is_production=False`) MUST map to `in_progress`, NOT `released`!
    _ingest(
        hub,
        "ev_br_preview_1",
        source="dev.releases",
        kind="deployment",
        t_start=t0 + 70_000,
        project="cobalt-engine",
        title="Preview deployment",
        text="Deployed preview build for COB-813",
        context={
            "work_item_key": "COB-813",
            "environment": "preview",
            "state": "deployed_preview",
            "work_lifecycle": "deployed_preview",
            "is_production": False,
        },
    )
    _ingest(
        hub,
        "ev_br_preview_2",
        source="dev.releases",
        kind="deployment",
        t_start=t0 + 71_000,
        project="cobalt-engine",
        title="Staging deployment fallback",
        text="Non-prod deployment fallback for COB-813",
        context={
            "work_item_key": "COB-813",
            "environment": "staging",
            "is_production": False,
        },
    )
    q_813 = hub.query_relations(work_item="COB-813", agent=True)
    stages_813 = {it["id"]: it["stage"] for it in q_813["timeline"]}
    assert stages_813["ev_br_preview_1"] == "in_progress"
    assert stages_813["ev_br_preview_2"] == "in_progress"


def test_document_anchor_requires_a_common_project(hub: HubStore) -> None:
    for id_, project in (("alpha", "alpha"), ("beta", "beta"), ("other", None), ("same", "alpha")):
        _ingest(hub, "doc-" + id_, source="files.test", kind="document",
                project=project, context={"file_path": "README.md"}, write_l0=True)
    for _ in range(2):
        related = hub.related(item_id="doc-alpha", agent=True)["items"]
        assert {r["id"] for r in related} - {"doc-alpha"} == {"doc-same"}
        with hub.read_snapshot() as db:
            assert db.execute("SELECT COUNT(*) FROM links WHERE relation='same_anchor'").fetchone()[0] == 1
            assert db.execute("""SELECT COUNT(DISTINCT entity_key) FROM relation_entities
                WHERE entity_type='doc'""").fetchone()[0] == 2
        hub.rebuild_from_l0()


@pytest.mark.parametrize("withdraw", ["delete", "restrict"])
def test_revocable_window_projection_order_and_replay(hub: HubStore, withdraw: str) -> None:
    at = now_ms() - 100_000

    def window(id_, offset, bundle, device="notebook", *, tier="shareable"):
        return _ingest(
            hub, id_, source="window", kind="window_focus", device=device, tier=tier,
            t_start=at + offset, context={
                "app_name": bundle, "app_bundle": bundle, "window_title": id_,
                "document_name": id_ + ".md", "document_path": "/project/" + id_ + ".md",
            }, write_l0=True,
        )

    def read():
        return hub.get_raw("copy1", agent=True)["context"]

    window("remote", -10, "editor", "other-device")
    window("private", -2, "editor", tier="local_only")
    _ingest(hub, "copy1", source="clipboard", kind="copy", t_start=at, device="notebook",
            context={"app_bundle": "editor"}, write_l0=True,
            links=[{"target_id": "remote", "relation": "copied_from_window", "confidence": 1.0}])
    window("future", 12_000, "editor")
    assert "source_document" not in read()
    window("sourceMarker", -1000, "editor")
    window("laterSwitch", 25_000, "viewer")
    window("targetMarker", 5000, "viewer")
    for _ in range(2):
        assert read()["source_document"] == "sourceMarker.md"
        assert read()["target_document"] == "targetMarker.md"
        assert read()["target_switch_delay_ms"] == 5000
        with hub.read_snapshot() as db:
            assert "Marker" not in db.execute("SELECT event_json FROM raw_events WHERE id='copy1'").fetchone()[0]
            rows = db.execute("""SELECT dst_id FROM relation_edges WHERE dimension='execution'
                AND src_id='copy1' AND relation IN ('switched_to_window','copied_from_window')""")
            assert sorted(r[0] for r in rows) == ["sourceMarker", "targetMarker"]
        hub.rebuild_from_l0()
    for key in ("sourceMarker", "targetMarker"):
        if withdraw == "delete":
            hub.delete_raw(key)
        else:
            hub.update_raw_privacy(key, "local_only", lock=True)
    for _ in range(2):
        assert "Marker" not in json.dumps(read())
        assert "Marker" not in json.dumps(hub.list_raw(sources=["clipboard"], agent=True))
        assert not hub.list_raw(q="sourceMarker", agent=True)
        assert not hub.list_raw(q="targetMarker", agent=True)
        hub.rebuild_from_l0()


def test_long_and_short_observations_match_only_the_same_device(hub: HubStore) -> None:
    at = now_ms() - 8_000_000
    hub.ingest_event(RawEventIn(
        id="long-read", source="browser", kind="page_read", t_start=at, t_end=at + 7_200_000,
        device_id="notebook", content={"text": "Test reference"},
        provenance={"source_id": "long-read", "connector": "test-reader"},
        privacy={"tier": "shareable"},
    ))
    for device in ("notebook", "elsewhere"):
        _ingest(hub, device, device=device, t_start=at + 5_000_000)
    with hub.read_snapshot() as db:
        rows = db.execute("SELECT src_id FROM links WHERE relation='during' AND dst_id='long-read'")
        assert [row[0] for row in rows] == ["notebook"]
