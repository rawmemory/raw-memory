"""TDD contract tests for Phase 1 (REC-305): plan-d-shallow Pure Markdown Memory Engine."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from context_hub import cli
from context_hub.md_memory import (
    MEMORY_TOC_MAX_LINES,
    MarkdownConflictError,
    MarkdownMemoryStore,
    migrate_sqlite_to_markdown_memory,
)
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    DynamicFocusItem,
    MemoryCurationIn,
    ProjectProfileIn,
    StatusPointerIn,
    UserProfileIn,
    now_ms,
)
from context_hub.store import HubStore


def _ingest_event(
    store: HubStore,
    idx: int,
    *,
    text: str = "Confirmed workflow preference.",
    project: str | None = "demo-app",
    private: bool = False,
) -> str:
    return store.ingest_event(
        {
            "source": "ai_chat",
            "kind": "chat_turn",
            "actor": "self",
            "project": project,
            "t_start": 1760000000000 + idx * 1000,
            "content": {"title": f"Turn {idx}", "text": text},
            "privacy": {"tier": "local_only" if private else "shareable", "locked": True},
            "context": {"session_id": f"sess-{idx}"},
            "provenance": {"connector": "test", "source_id": f"src-{idx}"},
        },
        write_l0=False,
        sync_md=False,
    )["event"]["id"]


def test_pure_file_crud_manifest_and_toc_cap(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)

    card = ms.upsert_card(
        title="Backend First Verification",
        body="Always verify real data and automated tests before polishing UI.",
        kind="preference",
        scope="global",
        summary="Verify data and tests before UI polish",
        evidence_ids=["ev_01TEST00000000000000000001"],
        author="owner",
    )
    assert card.rel_path.startswith("user/")
    assert card.status == "active"
    assert not list(tmp_path.rglob("*.sqlite*"))

    # Evidence IDs stay exclusively in external manifest, never bloating card body or MEMORY.md.
    raw_md = (mem_dir / card.rel_path).read_text(encoding="utf-8")
    assert "ev_01TEST00000000000000000001" not in raw_md
    toc_text = (mem_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert "ev_01TEST00000000000000000001" not in toc_text
    assert card.rel_path in toc_text

    manifest = json.loads((mem_dir / ".raw-memory-manifest.json").read_text(encoding="utf-8"))
    assert manifest["layout"] == "plan-d-shallow"
    assert manifest["entries"][card.rel_path]["evidence_ids"] == ["ev_01TEST00000000000000000001"]

    # Round-trip fetch by ID and relative path.
    assert ms.get_card(card.id).title == "Backend First Verification"
    assert ms.get_card(card.rel_path).id == card.id

    # Scale check: 70 cards across user/projects/decisions must still keep MEMORY.md <= 50 lines!
    for i in range(30):
        ms.upsert_card(
            title=f"Global Rule {i:02d}",
            body=f"Detailed operational rule number {i}.",
            kind="workflow",
            scope="global",
            summary=f"Operational rule {i}",
        )
    for i in range(25):
        ms.upsert_project_readme(
            project=f"proj-{i:02d}",
            display_name=f"Project {i:02d}",
            summary=f"Summary for project {i:02d}.",
            decisions=[f"Use pure markdown storage for project {i:02d}"],
            rules=[f"Keep tests green in project {i:02d}"],
        )
    for i in range(15):
        ms.upsert_card(
            title=f"Cross-Project Decision {i:02d}",
            body=f"Decision statement {i}.",
            kind="decision",
            scope="global",
            summary=f"Decision summary {i}",
        )

    toc_lines = (mem_dir / "MEMORY.md").read_text(encoding="utf-8").splitlines()
    assert len(toc_lines) <= MEMORY_TOC_MAX_LINES
    lint = ms.lint()
    assert lint["ok"], f"Unexpected lint errors: {lint}"


def test_bitemporal_supersession_retraction_and_expiry_prevent_stale_leaks(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)

    old_dec = ms.upsert_card(
        title="Storage Engine Choice",
        body="Use legacy SQLite tables for L3 memory storage.",
        kind="decision",
        scope="global",
        summary="Legacy SQLite L3 storage",
        as_of="2026-11-01",
        evidence_ids=["ev_old"],
    )
    new_dec = ms.upsert_card(
        title="Storage Engine Choice v2",
        body="Use plan-d-shallow pure Markdown directory as single source of truth for memory.",
        kind="decision",
        scope="global",
        summary="Pure Markdown single source of truth",
        as_of="2026-12-23",
        supersedes=old_dec.id,
        evidence_ids=["ev_new"],
    )

    # Old file physically moved into archive/; active directory has ONLY the new decision.
    assert not (mem_dir / old_dec.rel_path).exists()
    archived = ms.get_card(old_dec.id)
    assert archived is not None
    assert archived.rel_path.startswith("archive/")
    assert archived.status == "superseded"
    assert archived.superseded_by == new_dec.id

    # Default list_cards, search, and MEMORY.md must have ZERO stale leaks.
    active_ids = {c.id for c in ms.list_cards()}
    assert new_dec.id in active_ids
    assert old_dec.id not in active_ids
    hits = ms.search("SQLite storage engine")
    assert all(h.card.id != old_dec.id for h in hits)
    assert old_dec.rel_path not in (mem_dir / "MEMORY.md").read_text(encoding="utf-8")

    # Retraction moves card to archive/ with status=retracted.
    retracted = ms.retract_card(new_dec.id, reason="Superseded by test check")
    assert retracted.status == "retracted"
    assert retracted.rel_path.startswith("archive/")
    assert new_dec.id not in {c.id for c in ms.list_cards()}

    # Expired and needs_review items are excluded from active recall and MEMORY.md.
    exp = ms.upsert_card(
        title="Past Sprint Focus",
        body="Temporary sprint note.",
        kind="commitment",
        scope="global",
        expires_at="2020-01-01",
    )
    draft = ms.upsert_card(
        title="Unverified Voice Note",
        body="Tentative unconfirmed memory.",
        kind="fact",
        scope="global",
        status="needs_review",
    )
    assert exp.id not in {c.id for c in ms.list_cards()}
    assert draft.id not in {c.id for c in ms.list_cards()}
    assert exp.id in {c.id for c in ms.list_cards(include_expired=True)}
    assert draft.id in {c.id for c in ms.list_cards(status="needs_review")}
    toc = (mem_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert "Past Sprint Focus" not in toc
    assert "Unverified Voice Note" not in toc
    assert ms.lint()["ok"]


def test_external_human_or_agent_edits_and_conflict_guard(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)

    # 1. Plain Markdown file dropped directly by Codex / Claude Code / Obsidian (zero frontmatter).
    ext_path = mem_dir / "user" / "external_agent_note.md"
    ext_path.parent.mkdir(parents=True, exist_ok=True)
    ext_content = "# Keep Diffs Small\n\nAlways scope pull requests to a single cohesive goal.\n"
    ext_path.write_text(ext_content, encoding="utf-8")

    cards = ms.list_cards()
    ext_card = next(c for c in cards if c.rel_path == "user/external_agent_note.md")
    assert ext_card.title == "Keep Diffs Small"
    assert ext_card.status == "active"
    assert ms.search("cohesive pull requests")[0].card.rel_path == "user/external_agent_note.md"

    # Reindexing TOC picks up the external note WITHOUT modifying its bytes.
    ms.reindex_toc()
    assert ext_path.read_text(encoding="utf-8") == ext_content
    assert "user/external_agent_note.md" in (mem_dir / "MEMORY.md").read_text(encoding="utf-8")

    # 2. Optimistic concurrency conflict guard (expected_sha256) blocks silent clobber.
    managed = ms.upsert_card(
        title="Release Checklist",
        body="Run unit tests before tagging.",
        kind="workflow",
        scope="global",
    )
    old_sha = managed.sha256
    # Human edits the file directly in Obsidian / editor.
    disk_file = mem_dir / managed.rel_path
    disk_file.write_text(
        disk_file.read_text(encoding="utf-8") + "\nAlso verify signed installer hash.\n",
        encoding="utf-8",
    )
    with pytest.raises(MarkdownConflictError):
        ms.upsert_card(
            card_id=managed.id,
            title="Release Checklist",
            body="Stale programmatic overwrite.",
            kind="workflow",
            scope="global",
            expected_sha256=old_sha,
        )
    # Human edit remains intact!
    assert "verify signed installer hash" in disk_file.read_text(encoding="utf-8")


def test_security_privacy_firewalls_corrupt_manifest_and_withdrawal(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)

    # 1. Secret firewall blocks unredacted API keys.
    with pytest.raises(ValueError, match="secret|sensitive"):
        ms.upsert_card(
            title="Leaked Secret",
            body="Use token sk-ant-api03-1234567890abcdefghijklmnop for auth.",
            kind="fact",
            scope="global",
        )

    # 2. local_only privacy tier is hard-blocked from shared memory/.
    with pytest.raises(ValueError, match="local_only"):
        ms.upsert_card(
            title="Private Diary",
            body="Private local note.",
            kind="fact",
            scope="global",
            privacy_tier="local_only",
        )

    # 3. Path traversal and symlinks rejected.
    with pytest.raises(ValueError):
        ms.get_card("../escape.md")
    with pytest.raises(ValueError):
        ms.upsert_project_readme(project="../escape", display_name="Bad", summary="Bad")

    outside = tmp_path / "outside.md"
    outside.write_text("# Outside\n", encoding="utf-8")
    (mem_dir / "user").mkdir(parents=True, exist_ok=True)
    link = mem_dir / "user" / "evil_link.md"
    link.symlink_to(outside)
    lint_sym = ms.lint()
    assert not lint_sym["ok"]
    assert any("symlink" in err.lower() for err in lint_sym["errors"])
    link.unlink()

    # 4. Corrupt manifest fails closed with .corrupt-* backup instead of silent wipe.
    c1 = ms.upsert_card(
        title="Grounded Rule",
        body="Rule backed by L0 evidence.",
        kind="preference",
        scope="global",
        evidence_ids=["ev_keep_1", "ev_withdraw_me"],
    )
    manifest_path = mem_dir / ".raw-memory-manifest.json"
    manifest_backup = manifest_path.read_bytes()
    original_card = (mem_dir / c1.rel_path).read_bytes()
    manifest_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="(?i)corrupt"):
        ms.load_manifest()
    assert list(mem_dir.glob(".raw-memory-manifest.json.corrupt-*"))

    # A caller resubmitting IDs cannot prove the list is complete. Reindexing
    # must not certify an incomplete set and make a later withdrawal ineffective.
    manifest_path.unlink()
    for refs in ([], ["ev_keep_1"], ["ev_keep_1", "ev_withdraw_me"]):
        with pytest.raises(MarkdownConflictError):
            ms.upsert_card(
                card_id=c1.id,
                title="Grounded Rule",
                body="Rule backed by L0 evidence.",
                kind="preference",
                scope="global",
                evidence_ids=refs,
            )
        assert (mem_dir / c1.rel_path).read_bytes() == original_card
        assert not manifest_path.exists()
    manifest_path.write_bytes(manifest_backup)
    ms.reindex_toc()
    assert (mem_dir / c1.rel_path).read_bytes() == original_card
    assert ms.get_card(c1.id).evidence_ids == ["ev_keep_1", "ev_withdraw_me"]
    w_res = ms.withdraw_evidence({"ev_withdraw_me"})
    assert c1.id in w_res["archived_ids"]
    after_w = ms.get_card(c1.id)
    assert after_w.rel_path.startswith("archive/")
    assert after_w.status == "retracted"
    assert "ev_withdraw_me" not in after_w.evidence_ids
    assert c1.rel_path not in (mem_dir / "MEMORY.md").read_text(encoding="utf-8")


def test_cjk_and_english_search_ranking(tmp_path: Path):
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)
    c_zh = ms.upsert_card(
        title="桌面客户端视觉规范：极简建筑排版",
        body="坚持单层扁平卡片与高对比度字体，拒绝多层套娃装饰。",
        kind="preference",
        scope="global",
        summary="单层扁平排版，拒绝多层套娃",
    )
    c_en = ms.upsert_project_readme(
        project="context-engine",
        display_name="Context Engine",
        summary="Local-first personal context capture and retrieval engine.",
        decisions=["Use pure Markdown directory as single source of truth for memory"],
        rules=["Keep MEMORY.md strictly under 50 lines"],
    )
    hits_zh = ms.search("极简建筑 扁平卡片")
    assert hits_zh and hits_zh[0].card.id == c_zh.id

    hits_en = ms.search("single source of truth markdown", project="context-engine")
    assert hits_en and hits_en[0].card.id == c_en.id


def test_lossless_sqlite_migration_dry_run_privacy_dedup_and_cli(tmp_path: Path, capsys):
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    try:
        ev_pub1 = _ingest_event(store, 1, text="Always run tests before merging.", project="alpha-app")
        ev_pub2 = _ingest_event(store, 2, text="Use pure Markdown for shared memory.", project="alpha-app")
        ev_pub3 = _ingest_event(store, 3, text="Global communication prefers concise summaries.", project=None)
        ev_priv = _ingest_event(store, 4, text="Secret local diary entry.", project="alpha-app", private=True)
        ev_old = _ingest_event(store, 5, text="Old architecture using legacy database.", project="alpha-app")
        ev_tent = _ingest_event(store, 6, text="Tentative observation awaiting review.", project=None)

        store.upsert_user_profile(
            UserProfileIn(
                profile_key="self",
                static_traits=["Prefer concise, evidence-backed engineering replies."],
                dynamic_focus=[
                    DynamicFocusItem(
                        text="Ship Markdown-First Memory Phase 1",
                        project="alpha-app",
                        expires_at=now_ms() + 14 * 86_400_000,
                        updated_at=now_ms(),
                    ),
                    DynamicFocusItem(
                        text="Expired focus item from last year",
                        project="alpha-app",
                        expires_at=now_ms() - 86_400_000,
                        updated_at=now_ms(),
                    ),
                ],
                evidence_ids=[ev_pub3],
                updated_by="owner",
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="alpha-app",
                display_name="Alpha App",
                summary="Primary desktop application for local context capture.",
                repos=["org/alpha-app"],
                domains=["alpha.example.com"],
                status_pointers=[StatusPointerIn(label="CI status", how_to_check="Run pytest")],
                tech_notes=["Keep local-first privacy defaults."],
                evidence_ids=[ev_pub1],
                updated_by="owner",
            )
        )
        store.save_manual_memory(
            MemoryCurationIn(
                kind="preference",
                title="Manual Standing Preference",
                body="Never commit unverified code without running lint and tests.",
                scope="global",
                evidence_ids=[ev_pub3],
            ),
            sync_md=False,
        )
        old_dec_res = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    DecisionCurationIn(
                        project="alpha-app",
                        topic="storage_choice",
                        statement="Use legacy L3 database tables.",
                        evidence_ids=[ev_old],
                    )
                ],
            ),
            sync_md=False,
        )
        old_dec_id = old_dec_res["committed"]["decisions"][0]
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    DecisionCurationIn(
                        project="alpha-app",
                        topic="storage_choice",
                        statement="Use plan-d-shallow pure Markdown directory for memory.",
                        supersedes_decision_id=old_dec_id,
                        evidence_ids=[ev_pub2],
                    ),
                    # Cross-project duplicate statement under global to test dedup:
                    DecisionCurationIn(
                        project="global",
                        topic="storage_choice",
                        statement="Use plan-d-shallow pure Markdown directory for memory.",
                        evidence_ids=[ev_pub2],
                    ),
                    DecisionCurationIn(
                        project="global",
                        topic="global_naming_rule",
                        statement="Use consistent naming across all desktop tools.",
                        evidence_ids=[ev_pub3],
                    ),
                ],
                memories=[
                    MemoryCurationIn(
                        kind="workflow",
                        title="Alpha App Verification Loop",
                        body="Run automated checks before every merge.",
                        project="alpha-app",
                        scope="project",
                        evidence_ids=[ev_pub1],
                    ),
                    MemoryCurationIn(
                        kind="fact",
                        title="Tentative Draft Observation",
                        body="Unconfirmed tentative note awaiting review.",
                        scope="global",
                        tags=["tentative"],
                        evidence_ids=[ev_tent],
                    ),
                ],
            ),
            sync_md=False,
        )
        # Seed a local_only memory that MUST NEVER leak into memory/.
        store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                memories=[
                    MemoryCurationIn(
                        kind="fact",
                        title="Private Local Diary Memory",
                        body="Strictly private local-only entry.",
                        scope="global",
                        evidence_ids=[ev_priv],
                    )
                ],
            ),
            allow_local_only=True,
            sync_md=False,
        )

        # 1. Dry-run creates zero files.
        out_dir = hub_dir / "independent-export"
        dry = migrate_sqlite_to_markdown_memory(store, output_dir=out_dir, dry_run=True)
        assert dry["ok"] and dry["dry_run"]
        assert not out_dir.exists()
        assert dry["counts"]["excluded_local_only"] >= 1
        assert dry["counts"]["deduped_decisions"] >= 1

        # 2. Real CLI migration creates clean plan-d-shallow tree passing strict lint against L0 DB.
        rc = cli.main(
            [
                "migrate-markdown-first",
                "--data-dir",
                str(hub_dir),
                "--output-dir",
                str(out_dir),
                "--aggregate-only",
            ]
        )
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"]
        assert payload["lint"]["ok"]

        ms = MarkdownMemoryStore(out_dir)
        assert (out_dir / "MEMORY.md").is_file()
        assert (out_dir / "user" / "profile.md").is_file()
        assert (out_dir / "projects" / "alpha-app" / "README.md").is_file()
        assert len((out_dir / "MEMORY.md").read_text(encoding="utf-8").splitlines()) <= MEMORY_TOC_MAX_LINES

        # Zero local_only leaks anywhere in memory/ or manifest!
        all_text = "\n".join(p.read_text(encoding="utf-8") for p in out_dir.rglob("*") if p.is_file())
        assert "Private Local Diary" not in all_text
        assert ev_priv not in all_text
        assert "Expired focus item" not in all_text

        # Superseded decision isolated in archive/, active decision in project README!
        proj_md = (out_dir / "projects" / "alpha-app" / "README.md").read_text(encoding="utf-8")
        assert "plan-d-shallow pure Markdown" in proj_md
        assert "Alpha App Verification Loop" in proj_md
        assert any(c.status == "superseded" and c.rel_path.startswith("archive/") for c in ms.list_cards(include_archived=True))
        assert any(c.status == "superseded" and c.rel_path.startswith("archive/") for c in ms.list_cards(status="superseded"))
        assert all(c.status == "active" for c in ms.list_cards())

        # Pending review item preserved with status=needs_review, excluded from MEMORY.md.
        assert "Tentative Draft Observation" not in (out_dir / "MEMORY.md").read_text(encoding="utf-8")
        assert any(c.title == "Tentative Draft Observation" for c in ms.list_cards(status="needs_review"))

        # Standalone exports can still be explicitly backed up and replaced before cutover.
        with pytest.raises(FileExistsError):
            migrate_sqlite_to_markdown_memory(store, output_dir=out_dir, force=False)
        previous_index = (out_dir / "MEMORY.md").read_bytes()
        res_force = migrate_sqlite_to_markdown_memory(store, output_dir=out_dir, force=True)
        assert res_force["ok"]
        assert res_force["backup_dir"] is not None
        assert Path(res_force["backup_dir"]).is_dir()
        assert not (hub_dir / "memory").exists()
        assert (Path(res_force["backup_dir"]) / "MEMORY.md").read_bytes() == previous_index
    finally:
        store.close()


def test_review_hardening_invariants_privacy_conflicts_search_and_yaml(tmp_path: Path, capsys):
    """Regression coverage for C2, C3, H1-H5, M3-M5 & LOW findings."""
    import stat

    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)

    # H1: Generic/short project slugs ("app", "docs") MUST filter strictly (never drop filter).
    ms.upsert_project_readme(project="app", display_name="App Workspace", summary="Core app hub.")
    ms.upsert_project_readme(project="other-proj", display_name="Other", summary="Unrelated project.")
    ms.upsert_card(title="Global Rule", body="Applies everywhere.", kind="preference", scope="global")
    app_cards = ms.list_cards(project="app")
    assert [c.project for c in app_cards] == ["app"]
    app_hits = ms.search("workspace", project="app")
    assert app_hits and all(h.card.project == "app" for h in app_hits)

    # H2: Markdown links & brackets in title/summary must NOT break MEMORY.md lint.
    c_link = ms.upsert_card(
        title="[REC-305](Phase 1) Engine",
        body="Follow [style guide](docs/style.md) strictly on every edit.",
        kind="workflow",
        scope="global",
    )
    assert ms.lint()["ok"]

    # H3: Secret firewall on tags/author/reason, raw ev_... blocked, root/hidden/arbitrary paths blocked, 0o600 mode.
    with pytest.raises(ValueError, match="Blocked outbound"):
        ms.upsert_card(title="Clean", body="Clean body.", tags=["sk-ant-api03-1234567890abcdefghijklmnop"])
    with pytest.raises(ValueError, match="Blocked outbound"):
        ms.archive_card(c_link.id, reason="Leaked token sk-proj-1234567890abcdefghijklmnop")
    with pytest.raises(ValueError, match="Raw L0 evidence IDs"):
        ms.upsert_card(title="Bad Ev", body="Citing ev_01JAAAAAAAAAAAAAAAAAAAAAAA directly.")
    for bad_rel in ("MEMORY.md", "other/card.md", "user/.hidden.md", "../outside.md"):
        with pytest.raises(ValueError):
            ms.upsert_card(title="Bad Path", body="Body", rel_path=bad_rel)
    card_mode = stat.S_IMODE((mem_dir / c_link.rel_path).stat().st_mode)
    assert card_mode == 0o600

    # H4: External README.md updated via upsert_project_readme with expected_sha256 preserves manifest evidence;
    # mismatched (card_id, rel_path) raises 409 MarkdownConflictError instead of clobbering another card.
    ext_proj = mem_dir / "projects" / "extproj" / "README.md"
    ext_proj.parent.mkdir(parents=True, exist_ok=True)
    ext_proj.write_text("# ExtProj\n\nHand-written overview.\n", encoding="utf-8")
    ms.reindex_toc()
    ext_card = ms.get_card("projects/extproj/README.md")
    assert ext_card is not None
    updated_proj = ms.upsert_project_readme(
        project="extproj",
        display_name="ExtProj Updated",
        summary="Updated via API.",
        expected_sha256=ext_card.sha256,
    )
    assert updated_proj.id == "proj_extproj"
    c_one = ms.upsert_card(title="Card One", body="First body.", evidence_ids=["ev_1"])
    c_two = ms.upsert_card(title="Card Two", body="Second body.", evidence_ids=["ev_2"])
    with pytest.raises(MarkdownConflictError):
        ms.upsert_card(
            card_id=c_one.id,
            rel_path=c_two.rel_path,
            title="Clobber Attempt",
            body="Should fail.",
        )

    # M4: Field preservation vs explicit clear (evidence_ids=[] vs None; tags=[] vs None; expires_at).
    c_pres = ms.upsert_card(
        title="Preserve Test",
        body="Initial body.",
        tags=["alpha"],
        expires_at="2099-01-01",
        evidence_ids=["ev_keep"],
    )
    c_pres2 = ms.upsert_card(card_id=c_pres.id, title="Preserve Test", body="Updated body.")
    assert c_pres2.tags == ["alpha"]
    assert c_pres2.expires_at == "2099-01-01"
    assert c_pres2.evidence_ids == ["ev_keep"]
    c_cleared = ms.upsert_card(
        card_id=c_pres.id,
        title="Preserve Test",
        body="Cleared body.",
        tags=[],
        expires_at=None,
        evidence_ids=[],
    )
    assert c_cleared.tags == []
    assert c_cleared.expires_at is None
    assert c_cleared.evidence_ids == []

    # Delete & archive 409 guards.
    with pytest.raises(MarkdownConflictError):
        ms.archive_card(c_one.id, expected_sha256="0" * 64)
    with pytest.raises(MarkdownConflictError):
        ms.delete_card(c_one.id, expected_sha256="0" * 64)
    assert ms.delete_card(c_one.id, expected_sha256=c_one.sha256) is True
    assert ms.get_card(c_one.id) is None

    # H5: Stopword-heavy EN & ZH queries rank true domain card #1 over stopword-stuffed decoys.
    ms.upsert_card(
        title="What is the plan for the release",
        body="What is the checklist for the next milestone in the queue.",
        kind="fact",
    )
    c_oauth = ms.upsert_card(
        title="OAuth PKCE",
        body="Use PKCE S256 for public OAuth clients.",
        kind="decision",
    )
    en_hits = ms.search("what is the policy for oauth")
    assert en_hits and en_hits[0].card.id == c_oauth.id

    # M4 YAML edge cases: horizontal rule not misparsed as frontmatter, null tags filtered, int project parsed,
    # lowercase readme.md classified under Projects, max_lines=20 stays exact.
    hr_file = mem_dir / "user" / "hr_note.md"
    hr_file.write_text("---\n\nNote: plain paragraph\n\n---\n\nBody text.\n", encoding="utf-8")
    yaml_edge = mem_dir / "user" / "yaml_edge.md"
    yaml_edge.write_text(
        "---\ntitle: \"Edge: Colon\"\nproject: 2026\ntags:\n  - null\n  - valid_tag\nas_of: 2026-12-20\n---\n\nEdge body.\n",
        encoding="utf-8",
    )
    lower_readme = mem_dir / "projects" / "lowerproj" / "readme.md"
    lower_readme.parent.mkdir(parents=True, exist_ok=True)
    lower_readme.write_text("# LowerProj\n\nLowercase readme summary.\n", encoding="utf-8")
    ms.reindex_toc()
    hr_card = ms.get_card("user/hr_note.md")
    assert hr_card is not None and hr_card.has_frontmatter is False
    edge_card = ms.get_card("user/yaml_edge.md")
    assert edge_card is not None and edge_card.project == "2026" and edge_card.tags == ["valid_tag"]
    toc_20 = ms.render_memory_toc(max_lines=20)
    assert len(toc_20.splitlines()) <= 20
    toc_full = (mem_dir / "MEMORY.md").read_text(encoding="utf-8")
    assert "## Projects" in toc_full and "projects/lowerproj/readme.md" in toc_full

    # M3 & CLI exit codes: missing L0 DB fails closed; memory-lint CLI returns 0/1 accurately.
    lint_missing_db = ms.lint(l0_db_path=tmp_path / "does-not-exist.sqlite3")
    assert not lint_missing_db["ok"]
    rc_ok = cli.main(["memory-lint", "--memory-dir", str(mem_dir), "--no-l0"])
    assert rc_ok == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    rc_bad = cli.main(["memory-lint", "--data-dir", str(tmp_path / "missing_hub"), "--memory-dir", str(mem_dir)])
    assert rc_bad == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_review_hardening_migration_c1_c2_c3_c4_h6(tmp_path: Path):
    """Regression coverage for C1 (topic dedup data loss), C2 (archived withdrawal), C3 (private parent/vault lint),
    C4 (empty summary/slash slugs/unsanitized topics), M1 (superseded_by & project needs_review), and H6 (pre-migration RO DB)."""
    import sqlite3

    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    try:
        ev_pub = _ingest_event(store, 1, text="Public architecture decision evidence.", project="alpha-app")
        ev_pub2 = _ingest_event(store, 2, text="Public global testing decision evidence.", project=None)
        ev_old = _ingest_event(store, 3, text="Superseded historical choice.", project="alpha-app")
        ev_tent = _ingest_event(store, 5, text="Tentative alpha note evidence.", project="alpha-app")
        _ingest_event(store, 4, text="Secret private project details.", project="secret-parent", private=True)
        ev_vault = store.ingest_event(
            {
                "source": "vault",
                "kind": "vault_receipt",
                "actor": "system",
                "t_start": now_ms(),
                "t_end": now_ms(),
                "content": {"title": "Vault receipt", "text": "Redacted vault receipt."},
                "privacy": {"tier": "redacted"},
                "provenance": {"connector": "vault-for-agent", "source_id": "v_receipt_1"},
            }
        )["event"]["id"]

        # C3: Shareable project pointing to a private-only parent_project; C4: empty summary & 0 decisions/memories.
        store.upsert_project_profile(
            ProjectProfileIn(
                project="alpha-app",
                display_name="Alpha App",
                parent_project="secret-parent",
                summary="Primary app.",
                evidence_ids=[ev_pub],
                updated_by="owner",
            )
        )
        store.upsert_project_profile(
            ProjectProfileIn(
                project="empty-proj",
                display_name="Empty Proj",
                summary="",
                evidence_ids=[ev_pub],
                updated_by="owner",
            )
        )

        # C1: Same generic topic ("architecture") with DIFFERENT statements across project & global MUST both survive!
        d_old_id = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    DecisionCurationIn(
                        project="alpha-app",
                        topic="architecture",
                        statement="Old legacy approach.",
                        evidence_ids=[ev_old],
                    )
                ],
            ),
            sync_md=False,
        )["committed"]["decisions"][0]
        d_new_id = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    DecisionCurationIn(
                        project="alpha-app",
                        topic="architecture",
                        statement="Use SwiftUI for desktop UI.",
                        supersedes_decision_id=d_old_id,
                        evidence_ids=[ev_pub],
                    ),
                    DecisionCurationIn(
                        project="global",
                        topic="architecture",
                        statement="Always require automated tests before merge.",
                        evidence_ids=[ev_pub2],
                    ),
                    # C4: Unsanitized secret/email in topic & legacy slash project slug!
                    DecisionCurationIn(
                        project="org/legacy-repo",
                        topic="contact admin@example.com policy",
                        statement="Keep legacy repo mirrored cleanly.",
                        evidence_ids=[ev_pub2],
                    ),
                ],
                memories=[
                    # M1: Project-scoped needs_review memory must preserve project & scope.
                    MemoryCurationIn(
                        kind="fact",
                        title="Pending Alpha Note",
                        body="Line one\nLine two detail.",
                        project="alpha-app",
                        scope="project",
                        tags=["tentative", "contact user@example.com"],
                        evidence_ids=[ev_tent],
                    )
                ],
            ),
            sync_md=False,
        )["committed"]["decisions"][0]

        # Inject a raw legacy slash project slug directly into SQLite (pre-resolver legacy row).
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE decisions SET project = 'org/legacy-repo' WHERE topic LIKE '%policy%'"
            )

        out_dir = hub_dir / "memory"
        res = migrate_sqlite_to_markdown_memory(store, output_dir=out_dir)
        assert res["ok"] and res["lint"]["ok"]
        assert res["counts"]["global_decisions"] == 1
        assert res["counts"]["deduped_decisions"] == 0

        ms = MarkdownMemoryStore(out_dir)
        # C3: Private parent_project scrubbed!
        alpha_readme = (out_dir / "projects" / "alpha-app" / "README.md").read_text(encoding="utf-8")
        assert "secret-parent" not in alpha_readme
        # C4: Empty-summary project and slash-slug project migrated cleanly!
        assert (out_dir / "projects" / "empty-proj" / "README.md").is_file()
        assert (out_dir / "projects" / "org-legacy-repo" / "README.md").is_file()
        # M1: Superseded decision preserved superseded_by; project needs_review kept project="alpha-app".
        arch_card = ms.get_card(d_old_id)
        assert arch_card is not None and arch_card.superseded_by == d_new_id
        pending = ms.list_cards(status="needs_review")
        assert any(c.title == "Pending Alpha Note" and c.project == "alpha-app" and c.scope == "project" for c in pending)

        # C2: Downgrading ev_old to local_only directly in L0 DB causes L0 lint to fail until
        # withdraw_evidence() scrubs even already-archived cards & passes L0 lint!
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET privacy_tier = 'local_only' WHERE id = ?", (ev_old,))
        assert not ms.lint(l0_db_path=store.db_path)["ok"]
        w = ms.withdraw_evidence({ev_old})
        assert d_old_id in w["scrubbed_archived_ids"]
        scrubbed_card = ms.get_card(d_old_id)
        assert scrubbed_card is not None
        assert "Old legacy approach" not in scrubbed_card.body
        assert ev_old not in scrubbed_card.evidence_ids
        assert ms.lint(l0_db_path=store.db_path)["ok"]

        # C3: L0 lint rejects vault raw event cited in manifest.
        ms.upsert_card(title="Vault Ref Test", body="Should fail L0 lint.", evidence_ids=[ev_vault])
        lint_vault = ms.lint(l0_db_path=store.db_path)
        assert not lint_vault["ok"]
        assert any("vault" in e.lower() for e in lint_vault["errors"])

        # H6: Pre-migration read-only SQLite schema (missing decayed/manual_edited/scope/expires_at/parent_project) migrates!
        legacy_dir = tmp_path / "legacy_hub"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(store.db_path, legacy_dir / "hub.sqlite3")
        con = sqlite3.connect(legacy_dir / "hub.sqlite3")
        try:
            for col in ("decayed", "manual_edited", "scope", "expires_at"):
                con.execute(f"ALTER TABLE memories DROP COLUMN {col}")
            con.execute("ALTER TABLE project_profiles DROP COLUMN parent_project")
            con.commit()
        finally:
            con.close()
        ro_legacy = HubStore(legacy_dir, read_only=True)
        try:
            leg_res = migrate_sqlite_to_markdown_memory(ro_legacy, output_dir=legacy_dir / "memory")
            assert leg_res["ok"] and leg_res["lint"]["ok"]
        finally:
            ro_legacy.close()
    finally:
        store.close()
