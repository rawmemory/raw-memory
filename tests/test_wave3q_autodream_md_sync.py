"""Wave 3Q-1 regression suite: AutoDream & Markdown Memory Integrity (P1-2, P1-3, P1-4, P2-1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from context_hub import dream_runner
from context_hub.curation_safety import StaleCurationError
from context_hub.md_memory import (
    ARCHIVE_DIR,
    MEMORY_TOC_MAX_LINES,
    MarkdownMemoryStore,
    migrate_sqlite_to_markdown_memory,
)
from context_hub.md_memory_bridge import (
    remember_to_markdown,
    sync_sqlite_to_markdown_memory,
)
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    DynamicFocusItem,
    MemoryCurationIn,
    Privacy,
    ProjectProfileIn,
    Provenance,
    RawEventIn,
    StatusPointerIn,
    UserProfileIn,
    now_ms,
)
from context_hub.store import HubStore


def _ingest_note(
    store: HubStore,
    idx: int,
    *,
    text: str,
    project: str | None = "alpha-app",
    private: bool = False,
    t_offset_ms: int = 0,
    source: str = "ai_chat",
) -> str:
    ts = now_ms() - 120_000 + t_offset_ms
    res = store.ingest_event(
        RawEventIn(
            source=source,
            kind="chat_turn" if source == "ai_chat" else "note",
            t_start=ts,
            t_end=ts,
            actor="self",
            project=project,
            content={"title": f"Fixture note {idx}", "text": text},
            context={"role": "user", "session_id": f"sess_w3q_{idx}"} if source == "ai_chat" else {},
            provenance=Provenance(connector="test", source_id=f"w3q-ev-{idx}"),
            privacy=Privacy(tier="local_only" if private else "shareable"),
        )
    )
    return str(res["event"]["id"])


def test_p1_2a_dynamic_focus_text_expiry_and_project_preserved(tmp_path: Path) -> None:
    """[P1-2a] sync_sqlite_to_markdown_memory reads DynamicFocusItem['text'], filters expired items,
    preserves project context, and unifies user/profile.md ID as 'user_profile'."""
    hub_dir = tmp_path / "hub_p1_2a"
    store = HubStore(hub_dir)
    try:
        ms = MarkdownMemoryStore(hub_dir / "memory")
        now = now_ms()
        ev_id = _ingest_note(store, 1, text="Ship deterministic release checks for alpha-app.")

        store.upsert_user_profile(
            UserProfileIn(
                profile_key="self",
                static_traits=["Prefer concise zero-fluff engineering specs."],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="Stabilize nightly AutoDream sync before beta cut.",
                        project="alpha-app",
                        expires_at=now + 14 * 86_400_000,
                        updated_at=now,
                    ),
                    DynamicFocusItem(
                        text="Expired Q1 cleanup item that must never render.",
                        project="alpha-app",
                        expires_at=now - 60_000,
                        updated_at=now - 86_400_000,
                    ),
                ],
                evidence_ids=[ev_id],
                updated_by="autodream:test",
            )
        )
        # Also inject a legacy dict using 'topic' key alongside 'text' in SQLite to verify fallback.
        with store._tx(True) as conn:
            row = conn.execute("SELECT dynamic_focus_json FROM user_profiles WHERE profile_key='self'").fetchone()
            items = json.loads(row[0])
            items.append({"topic": "Legacy topic fallback focus item", "expires_at": now + 7 * 86_400_000})
            conn.execute(
                "UPDATE user_profiles SET dynamic_focus_json=? WHERE profile_key='self'",
                (json.dumps(items),),
            )

        # Reproduce an existing SQL profile at the time of its first import.
        ms.reindex_toc()
        written = sync_sqlite_to_markdown_memory(store)
        assert "user/profile.md" in written

        prof = ms.get_card("user/profile.md")
        assert prof is not None
        assert prof.id == "user_profile"
        assert "## Core Traits & Principles" in prof.body
        assert "## Current Focus" in prof.body
        assert "(alpha-app) Stabilize nightly AutoDream sync before beta cut." in prof.body
        assert "Legacy topic fallback focus item" in prof.body
        assert "Expired Q1 cleanup item" not in prof.body
        assert ms.lint(l0_db_path=store.db_path)["ok"] is True

        # Idempotent re-sync must not churn user/profile.md.
        assert sync_sqlite_to_markdown_memory(store) == ["MEMORY.md"]
    finally:
        store.close()


def test_p1_2b_migrated_profiles_unlock_lossless_readme_and_preserve_user_edits(tmp_path: Path) -> None:
    """[P1-2b] Unmodified legacy-migrated profiles accept AutoDream updates losslessly (zero stripped
    README sections), while external hand edits and Workbench/owner edits are strictly preserved."""
    hub_dir = tmp_path / "hub_p1_2b"
    store = HubStore(hub_dir)
    try:
        now = now_ms()
        ev1 = _ingest_note(store, 1, text="Alpha app uses local WAL SQLite and deterministic wheel checks.")
        ev2 = _ingest_note(store, 2, text="Alpha app enforces single-worktree isolation per session.")
        ev3 = _ingest_note(store, 3, text="Parent umbrella workspace context.", project="umbrella-org")
        ev_ext = _ingest_note(store, 4, text="External workspace overview.", project="external-only")

        store.upsert_user_profile(
            UserProfileIn(
                profile_key="self",
                static_traits=["Prioritize verifiable evidence over speculation."],
                dynamic_focus=[],
                evidence_ids=[ev1],
                updated_by="autodream:test",
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="umbrella-org",
                display_name="Umbrella Org",
                summary="Parent organization workspace.",
                evidence_ids=[ev3],
                updated_by="autodream:test",
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="alpha-app",
                display_name="Alpha App",
                parent_project="umbrella-org",
                summary="Core local-first memory runtime.",
                repos=["org/alpha-app", "org/alpha-cli"],
                domains=["alpha.example.test"],
                status_pointers=[
                    StatusPointerIn(label="CI Gate", how_to_check="Run make check-all in worktree"),
                ],
                tech_notes=["Initial WAL checkpoint tuning note."],
                evidence_ids=[ev1],
                updated_by="autodream:test",
            )
        )
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:test",
                decisions=[
                    DecisionCurationIn(
                        project="alpha-app",
                        topic="Storage Engine",
                        statement="Use plan-d-shallow Markdown as primary durable memory.",
                        evidence_ids=[ev1],
                    )
                ],
                memories=[
                    MemoryCurationIn(
                        kind="workflow",
                        title="Worktree Discipline",
                        body="Always create a dedicated worktree before editing.",
                        project="alpha-app",
                        scope="project",
                        evidence_ids=[ev2],
                    )
                ],
            ),
            sync_md=False,
        )

        # Migrate and then strip post-fix manifest metadata to simulate a pre-fix Dec-23 live manifest.
        mig = migrate_sqlite_to_markdown_memory(store)
        assert mig["ok"] is True
        ms = MarkdownMemoryStore(hub_dir / "memory")
        raw_manifest = json.loads(ms.manifest_path.read_text(encoding="utf-8"))
        raw_manifest.pop("migrated_at_ms", None)
        raw_manifest.pop("migrated_deduped_ids", None)
        for ent in raw_manifest["entries"].values():
            for key in (
                "sqlite_mirror",
                "sqlite_revision",
                "sqlite_mirror_sha256",
                "manual_edited",
                "folded_memory_ids",
                "folded_decision_ids",
            ):
                ent.pop(key, None)
        ms.manifest_path.write_text(json.dumps(raw_manifest, indent=2), encoding="utf-8")

        # Once migrated, profile updates go directly to Markdown and even an
        # explicit legacy sync below must not replay stale SQL data over them.
        store.upsert_user_profile(
            UserProfileIn(
                profile_key="self",
                static_traits=["Prioritize verifiable evidence over speculation."],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="Verify Wave 3Q AutoDream sync integrity.",
                        project="alpha-app",
                        expires_at=now + 10 * 86_400_000,
                        updated_at=now,
                    )
                ],
                evidence_ids=[ev1],
                updated_by="autodream:test",
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="alpha-app",
                display_name="Alpha App",
                parent_project="umbrella-org",
                summary="Core local-first memory runtime (Wave 3Q hardened).",
                repos=["org/alpha-app", "org/alpha-cli"],
                domains=["alpha.example.test"],
                status_pointers=[
                    StatusPointerIn(label="CI Gate", how_to_check="Run make check-all in worktree"),
                ],
                tech_notes=[
                    "Initial WAL checkpoint tuning note.",
                    "Added lossless README mirror sync.",
                ],
                evidence_ids=[ev1],
                updated_by="autodream:test",
            )
        )

        # Also plant a plain external hand-written project README without frontmatter.
        ext_readme = ms.root / "projects" / "external-only" / "README.md"
        ext_readme.parent.mkdir(parents=True, exist_ok=True)
        ext_readme.write_text("# External Only\n\nOwner plain Markdown file.\n", encoding="utf-8")
        ms.reindex_toc()
        store.upsert_project_profile(
            ProjectProfileIn(
                project="external-only",
                display_name="External Only",
                summary="SQLite summary must NOT clobber hand-written file.",
                evidence_ids=[ev_ext],
                updated_by="autodream:test",
            )
        )

        sync_sqlite_to_markdown_memory(store)

        # 1. Legacy-migrated user/profile.md updated with active dynamic_focus & unified ID.
        up_card = ms.get_card("user/profile.md")
        assert up_card is not None and up_card.id == "user_profile"
        assert "## Current Focus" in up_card.body
        assert "Verify Wave 3Q AutoDream sync integrity." in up_card.body

        # 2. Legacy-migrated projects/alpha-app/README.md updated WITHOUT stripping ANY section!
        readme_card = ms.get_card("projects/alpha-app/README.md")
        assert readme_card is not None
        assert "Wave 3Q hardened" in readme_card.body
        assert "Added lossless README mirror sync." in readme_card.body
        assert "## Metadata" in readme_card.body
        assert "**Parent Project**: `umbrella-org`" in readme_card.body
        assert "`org/alpha-app`" in readme_card.body
        assert "`alpha.example.test`" in readme_card.body
        assert "## Active Decisions" in readme_card.body
        assert "Storage Engine" in readme_card.body
        assert "## Standing Rules & Workflows" in readme_card.body
        assert "Worktree Discipline" in readme_card.body
        assert "## Technical Notes" in readme_card.body
        assert "## Live Verification Pointers" in readme_card.body
        assert "CI Gate" in readme_card.body

        # 3. Hand-written external file untouched!
        assert "Owner plain Markdown file." in ext_readme.read_text(encoding="utf-8")
        assert "SQLite summary must NOT clobber" not in ext_readme.read_text(encoding="utf-8")

        # 4. External disk hand-edit on user/profile.md survives BOTH reindex_toc() and future SQLite sync!
        up_file = ms.root / "user" / "profile.md"
        up_file.write_text(
            up_file.read_text(encoding="utf-8") + "\n- Hand-edited personal invariant.\n",
            encoding="utf-8",
        )
        ms.reindex_toc()
        store.upsert_user_profile(
            UserProfileIn(
                profile_key="self",
                static_traits=["Should NOT overwrite hand-edited profile."],
                dynamic_focus=[],
                evidence_ids=[ev1],
                updated_by="autodream:test",
            )
        )
        sync_sqlite_to_markdown_memory(store)
        assert "Hand-edited personal invariant." in up_file.read_text(encoding="utf-8")
        assert "Should NOT overwrite hand-edited profile." not in up_file.read_text(encoding="utf-8")

        # 5. Workbench/owner edit via upsert_project_readme survives future SQLite sync!
        ms.upsert_project_readme(
            project="alpha-app",
            display_name="Alpha App",
            summary="Owner Workbench curated summary.",
            author="owner",
            evidence_ids=[ev1],
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="alpha-app",
                display_name="Alpha App",
                summary="Automated overwrite attempt must be skipped.",
                evidence_ids=[ev1],
                updated_by="autodream:test",
            )
        )
        sync_sqlite_to_markdown_memory(store)
        final_readme = ms.get_card("projects/alpha-app/README.md")
        assert final_readme is not None
        assert "Owner Workbench curated summary." in final_readme.body
        assert "Automated overwrite attempt" not in final_readme.body
    finally:
        store.close()


@pytest.mark.parametrize("simulate_legacy_manifest", [False, True])
def test_p1_2c_no_folded_duplicate_flood_while_mirroring_new_post_migration_items(
    tmp_path: Path,
    simulate_legacy_manifest: bool,
) -> None:
    """[P1-2c] Pre-migration folded project memories & decisions (both active and retracted hubs)
    must NOT be re-materialized as duplicate standalone files, while genuinely new post-migration
    SQLite memories & decisions ARE mirrored cleanly."""
    hub_dir = tmp_path / f"hub_p1_2c_{simulate_legacy_manifest}"
    store = HubStore(hub_dir)
    try:
        ev_act_1 = _ingest_note(store, 1, text="Active project folded rule evidence.", project="active-proj")
        ev_act_2 = _ingest_note(store, 2, text="Active project folded decision evidence.", project="active-proj")
        ev_ret_keep = _ingest_note(store, 3, text="Retracted project surviving evidence.", project="retracted-proj")
        ev_ret_drop = _ingest_note(store, 4, text="Retracted project soon-withdrawn evidence.", project="retracted-proj")

        pre_commit = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:pre",
                memories=[
                    MemoryCurationIn(
                        kind="workflow",
                        title="Pre-Migration Active Rule",
                        body="Folded into active-proj README during migration.",
                        project="active-proj",
                        scope="project",
                        evidence_ids=[ev_act_1],
                    ),
                    MemoryCurationIn(
                        kind="fact",
                        title="Pre-Migration Retracted-Hub Fact",
                        body="Folded into retracted-proj README before L0 withdrawal.",
                        project="retracted-proj",
                        scope="project",
                        evidence_ids=[ev_ret_keep],
                    ),
                    MemoryCurationIn(
                        kind="fact",
                        title="Pre-Migration Withdrawn Fact",
                        body="Cites evidence that will be withdrawn.",
                        project="retracted-proj",
                        scope="project",
                        evidence_ids=[ev_ret_drop],
                    ),
                ],
                decisions=[
                    DecisionCurationIn(
                        project="active-proj",
                        topic="Active Folded Decision",
                        statement="Active project architecture stays local-first.",
                        evidence_ids=[ev_act_2],
                    ),
                    DecisionCurationIn(
                        project="retracted-proj",
                        topic="Retracted-Hub Folded Decision",
                        statement="Retracted project pre-migration baseline choice.",
                        evidence_ids=[ev_ret_keep],
                    ),
                ],
            ),
            sync_md=False,
        )["committed"]
        pre_mem_ids = set(pre_commit["memories"])
        pre_dec_ids = set(pre_commit["decisions"])

        # Backdate pre-migration SQLite rows clearly before migration timestamp.
        early_ms = now_ms() - 86_400_000
        with store._tx(True) as conn:
            conn.execute("UPDATE memories SET created_at=?, updated_at=?", (early_ms, early_ms))
            conn.execute("UPDATE decisions SET created_at=?, updated_at=?, valid_at=?", (early_ms, early_ms, early_ms))

        mig = migrate_sqlite_to_markdown_memory(store)
        assert mig["ok"] is True
        ms = MarkdownMemoryStore(hub_dir / "memory")

        if simulate_legacy_manifest:
            raw_m = json.loads(ms.manifest_path.read_text(encoding="utf-8"))
            raw_m.pop("migrated_at_ms", None)
            raw_m.pop("migrated_deduped_ids", None)
            for ent in raw_m["entries"].values():
                for k in (
                    "sqlite_mirror",
                    "sqlite_revision",
                    "sqlite_mirror_sha256",
                    "manual_edited",
                    "folded_memory_ids",
                    "folded_decision_ids",
                ):
                    ent.pop(k, None)
            ms.manifest_path.write_text(json.dumps(raw_m, indent=2), encoding="utf-8")

        # Withdraw ev_ret_drop -> retracts proj_retracted-proj into archive/, while ev_ret_keep remains visible.
        ms.withdraw_evidence([ev_ret_drop])
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET deleted=1 WHERE id=?", (ev_ret_drop,))

        # Now commit genuinely NEW post-migration memories & decisions (without auto sync_md so we test batch sync).
        ev_post = _ingest_note(store, 5, text="Brand new post-migration insight.", project="active-proj")
        post_commit = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:post",
                memories=[
                    MemoryCurationIn(
                        kind="preference",
                        title="Post-Migration Same-Evidence New Rule",
                        body="Brand new rule that happens to cite the same pre-migration evidence ID.",
                        project="active-proj",
                        scope="project",
                        evidence_ids=[ev_act_1],
                    ),
                    MemoryCurationIn(
                        kind="fact",
                        title="Post-Migration Global Fact",
                        body="Brand new cross-project insight.",
                        project=None,
                        scope="global",
                        evidence_ids=[ev_post],
                    ),
                ],
                decisions=[
                    DecisionCurationIn(
                        project="active-proj",
                        topic="Post-Migration Release Policy",
                        statement="Run read-only live dry-run before every beta release.",
                        evidence_ids=[ev_post],
                    ),
                ],
            ),
            sync_md=False,
        )["committed"]
        post_ts = now_ms() + 60_000
        with store._tx(True) as conn:
            for mid in post_commit["memories"]:
                conn.execute("UPDATE memories SET created_at=?, updated_at=? WHERE id=?", (post_ts, post_ts, mid))
            for did in post_commit["decisions"]:
                conn.execute(
                    "UPDATE decisions SET created_at=?, updated_at=?, valid_at=? WHERE id=?",
                    (post_ts, post_ts, post_ts, did),
                )

        sync_sqlite_to_markdown_memory(store)

        active_cards = ms.list_cards(status="active", include_archived=False)
        active_ids = {c.id for c in active_cards}

        # Zero pre-migration folded project items were re-materialized as duplicate standalone files!
        assert not (pre_mem_ids & active_ids), f"Folded pre-migration memories duplicated: {pre_mem_ids & active_ids}"
        assert not (pre_dec_ids & active_ids), f"Folded pre-migration decisions duplicated: {pre_dec_ids & active_ids}"

        # All genuinely new post-migration items WERE mirrored cleanly!
        for mid in post_commit["memories"]:
            assert mid in active_ids
        for did in post_commit["decisions"]:
            assert did in active_ids

        # Lint passes & re-sync is strictly idempotent!
        assert ms.lint(l0_db_path=store.db_path)["ok"] is True
        assert sync_sqlite_to_markdown_memory(store) == ["MEMORY.md"]
    finally:
        store.close()


def test_p1_3_needs_review_cards_track_deletion_expiry_decay_local_only_and_approval(tmp_path: Path) -> None:
    """[P1-3] needs_review Markdown cards propagate SQLite deletions, TTL expiries, decays,
    local_only downgrades, L0 evidence restrictions, and approvals without touching valid pending cards."""
    hub_dir = tmp_path / "hub_p1_3"
    store = HubStore(hub_dir)
    try:
        ev_shared = _ingest_note(store, 1, text="Shared evidence for needs_review lifecycle.")
        ev_to_priv = _ingest_note(store, 2, text="Evidence that will be downgraded to local_only.")

        committed = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:test",
                memories=[
                    MemoryCurationIn(kind="fact", title="NR Delete Me", body="Pending delete body.", tags=["tentative"], evidence_ids=[ev_shared]),
                    MemoryCurationIn(kind="fact", title="NR Local Only", body="SECRET_PENDING_PLAINTEXT_901", tags=["tentative"], evidence_ids=[ev_shared]),
                    MemoryCurationIn(kind="fact", title="NR Ev Private", body="SECRET_EV_PENDING_PLAINTEXT_902", tags=["tentative"], evidence_ids=[ev_to_priv]),
                    MemoryCurationIn(kind="fact", title="NR TTL Expired", body="Pending TTL expired body.", tags=["tentative"], evidence_ids=[ev_shared]),
                    MemoryCurationIn(kind="fact", title="NR Decayed", body="Pending decayed body.", tags=["tentative"], evidence_ids=[ev_shared]),
                    MemoryCurationIn(kind="fact", title="NR Keep Pending", body="Valid pending review body.", tags=["tentative"], evidence_ids=[ev_shared]),
                    MemoryCurationIn(kind="fact", title="NR Approve Me", body="Pending card soon approved.", tags=["tentative"], evidence_ids=[ev_shared]),
                ],
            ),
            sync_md=False,
        )["committed"]
        m_del, m_local, m_ev_priv, m_ttl, m_decay, m_keep, m_approve = committed["memories"]
        with store._tx(True) as conn:
            for mid in committed["memories"]:
                conn.execute("UPDATE memories SET needs_review=1 WHERE id=?", (mid,))

        mig = migrate_sqlite_to_markdown_memory(store)
        assert mig["ok"] is True
        ms = MarkdownMemoryStore(hub_dir / "memory")
        assert len(ms.list_cards(status="needs_review")) == 7

        past_ms = now_ms() - 60_000
        with store._tx(True) as conn:
            conn.execute("UPDATE memories SET deleted=1, revision=revision+1 WHERE id=?", (m_del,))
            conn.execute("UPDATE memories SET privacy_tier='local_only', revision=revision+1 WHERE id=?", (m_local,))
            conn.execute("UPDATE raw_events SET privacy_tier='local_only' WHERE id=?", (ev_to_priv,))
            conn.execute(
                "UPDATE memories SET expires_at=?, decay_reason='ttl_expired', revision=revision+1 WHERE id=?",
                (past_ms, m_ttl),
            )
            conn.execute("UPDATE memories SET decayed=1, revision=revision+1 WHERE id=?", (m_decay,))
            conn.execute("UPDATE memories SET needs_review=0, revision=revision+1 WHERE id=?", (m_approve,))

        sync_sqlite_to_markdown_memory(store)

        c_del = ms.get_card(m_del)
        assert c_del is not None and c_del.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_del.status == "archived"

        c_local = ms.get_card(m_local)
        assert c_local is not None and c_local.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_local.status == "retracted"
        assert "SECRET_PENDING_PLAINTEXT_901" not in (ms.root / c_local.rel_path).read_text(encoding="utf-8")

        c_ev_priv = ms.get_card(m_ev_priv)
        assert c_ev_priv is not None and c_ev_priv.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_ev_priv.status == "retracted"
        assert "SECRET_EV_PENDING_PLAINTEXT_902" not in (ms.root / c_ev_priv.rel_path).read_text(encoding="utf-8")

        c_ttl = ms.get_card(m_ttl)
        assert c_ttl is not None and c_ttl.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_ttl.status == "archived"
        assert "TTL expired" in c_ttl.body

        c_decay = ms.get_card(m_decay)
        assert c_decay is not None and c_decay.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_decay.status == "archived"

        c_keep = ms.get_card(m_keep)
        assert c_keep is not None and not c_keep.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_keep.status == "needs_review"

        c_app = ms.get_card(m_approve)
        assert c_app is not None and not c_app.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_app.status == "active"
        assert "NR Approve Me" in ms.toc_path.read_text(encoding="utf-8")
    finally:
        store.close()


def test_p1_4_autodream_prunes_markdown_only_cards_and_exposes_folded_project_inventory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P1-4] AutoDream brief exposes folded project decisions/rules/tech_notes (not truncated at
    180 chars of summary) AND _commit_daily_dream archives Markdown-only remember() cards via
    MarkdownMemoryStore.archive_card() with optimistic concurrency & rollback atomicity."""
    hub_dir = tmp_path / "hub_p1_4"
    store = HubStore(hub_dir)
    try:
        ms = MarkdownMemoryStore(hub_dir / "memory")
        ms.reindex_toc()
        ev_base = _ingest_note(store, 1, text="Baseline evidence for alpha-app cards.")
        ev_new = _ingest_note(store, 2, text="We replaced the old beta release checklist with v2 automated gates.")

        # 1. Seed a rich folded project README with summary + Active Decisions + Standing Rules + Tech Notes
        ms.upsert_project_readme(
            project="alpha-app",
            display_name="Alpha App",
            summary="A" * 200,
            decisions=["**Folded Alpha Choice** (2026-12-20): FOLDED_DECISION_SENTINEL_881 always use lockstep versioning."],
            rules=["**Folded Alpha Workflow** (workflow): FOLDED_RULE_SENTINEL_882 verify temp-copy dry-run before deploy."],
            tech_notes=["FOLDED_TECH_NOTE_SENTINEL_883 sqlite WAL busy timeout stays 5s."],
            evidence_ids=[ev_base],
            author="migrated",
        )
        ms.upsert_card(
            card_id="user_profile",
            rel_path="user/profile.md",
            title="User Profile",
            body=(
                "# User Profile\n\n## Core Traits & Principles\n\n"
                f"- {'T' * 220}\n\n## Current Focus\n\n- (alpha-app) FOCUS_SENTINEL_884 ship Wave 3Q."
            ),
            kind="user_profile",
            evidence_ids=[ev_base],
            author="autodream",
        )

        # 2. Seed Markdown-only remember() cards (author='agent') + owner-protected card (author='owner')
        rem_mem = remember_to_markdown(
            store,
            title="Obsolete Agent Memory",
            body="Old beta checklist superseded by automated gates.",
            kind="preference",
            project="alpha-app",
            evidence_ids=[ev_base],
            author="agent",
        )["memory"]["id"]
        rem_dec = remember_to_markdown(
            store,
            title="Obsolete Agent Decision",
            body="Old manual release decision to retract.",
            kind="decision",
            project="alpha-app",
            evidence_ids=[ev_base],
            author="agent",
        )["memory"]["id"]
        rem_sup_dec = remember_to_markdown(
            store,
            title="Old Gate Policy",
            body="Legacy release policy to supersede via AutoDream.",
            kind="decision",
            project="alpha-app",
            evidence_ids=[ev_base],
            author="agent",
        )["memory"]["id"]
        owner_card = ms.upsert_card(
            title="Owner Pinned Rule",
            body="Manually authored rule that AutoDream must never prune.",
            kind="preference",
            project="alpha-app",
            evidence_ids=[ev_base],
            author="owner",
        )

        brief = dream_runner.prepare_daily_dream_brief(
            store, allow_local_only=False, expand_on_empty=False, dry_run=True
        )
        prompt = brief["prompt_text"]

        # Folded project inventory & user profile Current Focus are visible to AutoDream dedup!
        assert "FOLDED_DECISION_SENTINEL_881" in prompt
        assert "FOLDED_RULE_SENTINEL_882" in prompt
        assert "FOLDED_TECH_NOTE_SENTINEL_883" in prompt
        assert "FOCUS_SENTINEL_884" in prompt

        # Agent-created Markdown-only cards are eligible for AutoDream prune; owner card stays protected.
        assert rem_mem in brief["inventory_memory_ids"]
        assert rem_dec in brief["inventory_decision_ids"]
        assert rem_sup_dec in brief["inventory_decision_ids"]
        assert rem_mem in brief["md_memory_shas"]
        assert rem_dec in brief["md_decision_shas"]
        assert owner_card.id not in brief["inventory_memory_ids"]

        # Rollback atomicity check: if SQLite fails mid-commit, Markdown-only cards must NOT be archived.
        orig_record = store.record_dream_diff_batch

        def _boom(*args, **kwargs):
            raise RuntimeError("injected_sql_failure")

        monkeypatch.setattr(store, "record_dream_diff_batch", _boom)
        with pytest.raises(RuntimeError, match="injected_sql_failure"):
            dream_runner._apply_structured_dream_payload(
                store,
                brief=brief,
                parsed={
                    "summary": "Should roll back cleanly",
                    "episodes": [],
                    "decisions": [
                        {
                            "project": "alpha-app",
                            "topic": "Automated Release Gate",
                            "statement": "Use v2 automated gates for every beta release.",
                            "supersedes_decision_id": rem_sup_dec,
                            "evidence_ids": [ev_new],
                        }
                    ],
                    "memories": [],
                    "delete_memory_ids": [rem_mem],
                    "retract_decision_ids": [rem_dec],
                },
                curator_agent="autodream:test",
                allow_local_only=False,
            )
        monkeypatch.setattr(store, "record_dream_diff_batch", orig_record)
        assert ms.get_card(rem_mem) is not None and ms.get_card(rem_mem).status == "active"
        assert ms.get_card(rem_dec) is not None and ms.get_card(rem_dec).status == "active"
        assert ms.get_card(rem_sup_dec) is not None and ms.get_card(rem_sup_dec).status == "active"

        # Now apply cleanly -> archives Markdown-only memory, retracts Markdown-only decision,
        # supersedes Markdown-only decision without SQLite 404, and protects owner_card!
        ep_new_id = store.get_raw(ev_new)["episode_id"]
        dream_runner._apply_structured_dream_payload(
            store,
            brief=brief,
            parsed={
                "summary": "Adopted automated v2 release gates and pruned stale cards",
                "episodes": [
                    {
                        "episode_id": ep_new_id,
                        "title": "Release gate upgrade",
                        "summary": "Upgraded to v2 automated gates.",
                        "evidence_ids": [ev_new],
                    }
                ],
                "decisions": [
                    {
                        "project": "alpha-app",
                        "topic": "Automated Release Gate",
                        "statement": "Use v2 automated gates for every beta release.",
                        "supersedes_decision_id": rem_sup_dec,
                        "evidence_ids": [ev_new],
                    }
                ],
                "memories": [],
                "delete_memory_ids": [rem_mem, owner_card.id],
                "retract_decision_ids": [rem_dec],
            },
            curator_agent="autodream:test",
            allow_local_only=False,
        )

        c_mem = ms.get_card(rem_mem)
        assert c_mem is not None and c_mem.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_mem.status == "archived"
        c_dec = ms.get_card(rem_dec)
        assert c_dec is not None and c_dec.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_dec.status == "retracted"
        c_sup = ms.get_card(rem_sup_dec)
        assert c_sup is not None and c_sup.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_sup.status == "superseded"
        assert c_sup.superseded_by is not None and c_sup.superseded_by.startswith("dec_")
        c_owner = ms.get_card(owner_card.id)
        assert c_owner is not None and not c_owner.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_owner.status == "active"

        toc_after = ms.toc_path.read_text(encoding="utf-8")
        assert "Obsolete Agent Memory" not in toc_after
        assert "Obsolete Agent Decision" not in toc_after
        assert "Old Gate Policy" not in toc_after
        assert "Owner Pinned Rule" in toc_after
        assert ms.lint(l0_db_path=store.db_path)["ok"] is True

        # Optimistic concurrency guard: hand-editing a Markdown-only card during inference raises StaleCurationError.
        rem_stale = remember_to_markdown(
            store,
            title="Stale Guard Card",
            body="Initial agent text.",
            kind="preference",
            project="alpha-app",
            evidence_ids=[ev_base],
            author="agent",
        )["memory"]["id"]
        _ingest_note(store, 3, text="Another fresh turn for stale check.")
        brief2 = dream_runner.prepare_daily_dream_brief(
            store, allow_local_only=False, expand_on_empty=False, dry_run=True
        )
        assert rem_stale in brief2["md_memory_shas"]
        stale_card = ms.get_card(rem_stale)
        assert stale_card is not None
        stale_file = ms.root / stale_card.rel_path
        stale_file.write_text(
            stale_file.read_text(encoding="utf-8") + "\nOwner edited during inference.\n",
            encoding="utf-8",
        )
        with pytest.raises(StaleCurationError, match="inventory changed"):
            dream_runner._apply_structured_dream_payload(
                store,
                brief=brief2,
                parsed={"summary": "Stale prune attempt", "delete_memory_ids": [rem_stale]},
                curator_agent="autodream:test",
                allow_local_only=False,
            )
        assert ms.get_card(rem_stale).status == "active"
    finally:
        store.close()


def test_p2_1_archive_locked_sanitizes_reason_and_auto_scrubs_dirty_card_without_aborting_batch(
    tmp_path: Path,
) -> None:
    """[P2-1] A single externally-edited card containing a secret/raw ev_... ID or an unsanitized
    archive reason must auto-scrub cleanly instead of raising ValueError and aborting batch sync."""
    hub_dir = tmp_path / "hub_p2_1"
    store = HubStore(hub_dir)
    try:
        ms = MarkdownMemoryStore(hub_dir / "memory")
        # This fixture exercises a legacy import. Initialize Markdown only after
        # creating the SQL source records. Fresh Markdown batches never mirror back.
        ev1 = _ingest_note(store, 1, text="Clean evidence for batch archive resilience.")

        committed = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="autodream:test",
                memories=[
                    MemoryCurationIn(kind="fact", title="Dirty Card", body="Clean initially.", evidence_ids=[ev1]),
                    MemoryCurationIn(kind="fact", title="Clean Card", body="Sibling card in same batch.", evidence_ids=[ev1]),
                    MemoryCurationIn(kind="fact", title="TTL Card", body="Expiring sibling card.", evidence_ids=[ev1]),
                ],
            ),
            sync_md=True,
        )["committed"]
        m_dirty, m_clean, m_ttl = committed["memories"]
        ms.reindex_toc()
        sync_sqlite_to_markdown_memory(store)
        assert len(ms.list_cards()) == 3

        # Externally inject synthetic secret token + raw ev_... ID (assembled at runtime) into m_dirty.
        syn_secret = "sk-" + "proj-" + "1234567890abcdefghijklmnop"
        syn_ev = "ev_" + "01JAAAAAAAAAAAAAAAAAAAAAAA"
        dirty_card = ms.get_card(m_dirty)
        assert dirty_card is not None
        dirty_path = ms.root / dirty_card.rel_path
        dirty_path.write_text(
            dirty_path.read_text(encoding="utf-8") + f"\nAccidental paste {syn_secret} and {syn_ev}.\n",
            encoding="utf-8",
        )

        # Delete m_dirty & m_clean and TTL-expire m_ttl in SQLite, then run batch sync!
        past_ms = now_ms() - 60_000
        with store._tx(True) as conn:
            conn.execute("UPDATE memories SET deleted=1, revision=revision+1 WHERE id IN (?, ?)", (m_dirty, m_clean))
            conn.execute(
                "UPDATE memories SET expires_at=?, decay_reason='ttl_expired', revision=revision+1 WHERE id=?",
                (past_ms, m_ttl),
            )

        written = sync_sqlite_to_markdown_memory(store)
        assert "MEMORY.md" in written

        # ALL THREE cards were archived cleanly without aborting the batch!
        c_dirty = ms.get_card(m_dirty)
        c_clean = ms.get_card(m_clean)
        c_ttl = ms.get_card(m_ttl)
        assert c_dirty is not None and c_dirty.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_dirty.status == "archived"
        assert c_clean is not None and c_clean.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_clean.status == "archived"
        assert c_ttl is not None and c_ttl.rel_path.startswith(f"{ARCHIVE_DIR}/") and c_ttl.status == "archived"

        dirty_archived_raw = (ms.root / c_dirty.rel_path).read_text(encoding="utf-8")
        assert syn_secret not in dirty_archived_raw
        assert syn_ev not in dirty_archived_raw

        # MEMORY.md was reindexed and none of the archived cards remain linked!
        toc = ms.toc_path.read_text(encoding="utf-8")
        assert "Dirty Card" not in toc
        assert "Clean Card" not in toc
        assert "TTL Card" not in toc
        assert len(toc.splitlines()) <= MEMORY_TOC_MAX_LINES
        assert ms.lint(l0_db_path=store.db_path)["ok"] is True

        # Direct _move_to_archive_locked sanitizes an unsanitized secret/ev_ID reason cleanly,
        # while public ms.archive_card still enforces the outbound secret firewall on caller reason.
        extra = ms.upsert_card(title="Reason Test", body="Clean body.", evidence_ids=[ev1])
        with pytest.raises(ValueError, match="Blocked outbound"):
            ms.archive_card(extra.id, reason=f"Leak {syn_secret}")
        with ms._writer_lock():
            man = ms.load_manifest()
            moved = ms._move_to_archive_locked(
                man,
                extra,
                new_status="retracted",
                reason=f"Internal reason mentioning {syn_secret} and {syn_ev}",
                scrub_body=True,
            )
            ms._save_manifest(man)
            ms._reindex_toc_locked(man)
        moved_raw = (ms.root / moved.rel_path).read_text(encoding="utf-8")
        assert syn_secret not in moved_raw
        assert syn_ev not in moved_raw
        assert ms.lint(l0_db_path=store.db_path)["ok"] is True
    finally:
        store.close()
