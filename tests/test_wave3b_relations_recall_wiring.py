"""Wave 3B tests: C12 false-released fix, incremental relation backfill, and recall/brief wiring.

Covers:
  1. C12 false `"released"` rejection across non-deployment/release event kinds and stale-stage live recheck
  2. Idempotent, bounded, watermark-tracked `backfill_relations_incremental` with strict privacy/voice/expiry/read-only guards
  3. Cross-channel relations & read-only shareable-only high-signal `browser_context` wired into
     `execute_recall(scope="auto" | "project" | "recent")` and `context_brief.build_brief`
  4. Strict unified `max_tokens` cap (zero token double-spending across all sections)
  5. Zero leakage of `local_only`, `redacted` (cloud/browser), MV3 observations, placeholders,
     deleted, expired, `vault`, unapproved ambient voice, `project_inferred`, or paused reads
"""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from context_hub import browser_context, context_brief, mcp_server, relations
from context_hub.context_stream import RawContext
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.md_memory import MarkdownMemoryStore
from context_hub.models import (
    CurationBatchIn,
    Privacy,
    Provenance,
    RawEventIn,
    now_ms,
)
from context_hub.relations import backfill_relations_incremental, infer_work_item_stage
from context_hub.store import HubStore, HubStoreError

HOUR = 3_600_000


def _json_tokens(obj: object) -> int:
    if not obj:
        return 0
    return estimate_text_tokens(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _ingest(
    store: HubStore,
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    t_start: int | None = None,
    t_end: int | None = None,
    actor: str | None = "self",
    project: str | None = "cobalt-engine",
    title: str = "Event",
    text: str = "Synthetic content",
    url: str | None = None,
    context: dict | None = None,
    anchors: list[str] | None = None,
    links: list[dict] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    connector: str | None = None,
    source_id: str | None = None,
) -> dict:
    content: dict[str, object] = {"title": title, "text": text}
    if url:
        content["url"] = url
        content["url_norm"] = url
    payload = RawEventIn(
        id=ev_id,
        source=source,
        kind=kind,
        t_start=t_start if t_start is not None else now_ms() - 10_000,
        t_end=t_end,
        actor=actor,
        project=project,
        valid_until=valid_until,
        content=content,
        context=context or {},
        anchors=anchors or [],
        links=links or [],
        provenance=Provenance(
            connector=connector or f"test/{source}",
            source_id=source_id or f"src:{ev_id}",
            locator=url,
        ),
        privacy=Privacy(tier=tier),
    )
    return store.ingest_event(payload, write_l0=False, sync_md=False)


# ---------------------------------------------------------------------------
# 1. C12 False "released" Fallback Rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "ctx", "expected"),
    [
        # Missing is_production & environment -> NEVER "released"
        ("issue", {"deployed": True}, "in_progress"),
        ("chat_turn", {"deployed": True}, "in_progress"),
        ("email", {"deployed": True}, "in_progress"),
        ("pull_request", {"deployed": True}, "in_progress"),
        ("task", {"deployed": True}, "in_progress"),
        # Preview / staging / non-prod environments -> NEVER "released"
        ("issue", {"deployed": True, "environment": "preview"}, "in_progress"),
        ("issue", {"deployed": True, "environment": "staging"}, "in_progress"),
        ("issue", {"deployed": True, "environment": "dev"}, "in_progress"),
        ("issue", {"deployed": True, "is_production": False}, "in_progress"),
        ("issue", {"deployed": True, "is_production": "true"}, "in_progress"),
        # Contradictory production flags / draft / prerelease / failure / cancel
        ("issue", {"deployed": True, "is_production": True, "environment": "staging"}, "in_progress"),
        ("issue", {"deployed": True, "is_production": False, "environment": "production"}, "in_progress"),
        ("issue", {"deployed": True, "is_production": True, "is_draft": True}, "in_progress"),
        ("issue", {"deployed": True, "is_production": True, "is_prerelease": True}, "in_progress"),
        ("issue", {"deployed": True, "is_production": True, "local_tag_only": True}, "in_progress"),
        ("issue", {"deployed": True, "is_production": True, "state": "failed"}, "blocked"),
        ("issue", {"deployed": True, "is_production": True, "status": "canceled"}, "cancelled"),
        # Unverified release_tag / stage / status claims on non-release events
        ("issue", {"release_tag": "v1.2.3-rc.1"}, "in_progress"),
        ("pull_request", {"release_tag": "v1.2.3", "merged": True}, "closed"),
        ("email", {"work_item_stage": "released"}, "in_progress"),
        ("chat_turn", {"work_lifecycle": "deployed"}, "in_progress"),
        ("issue", {"status": "deployed"}, "in_progress"),
        ("issue", {"state": "shipped", "environment": "preview"}, "in_progress"),
        # Explicit verified production evidence -> legitimately "released"
        ("issue", {"deployed": True, "is_production": True}, "released"),
        ("issue", {"deployed": True, "environment": "production"}, "released"),
        ("issue", {"deployed": True, "environment": "prod"}, "released"),
        ("issue", {"deployed": True, "environment": "live"}, "released"),
        ("email", {"work_item_stage": "released", "environment": "production"}, "released"),
        ("chat_turn", {"status": "deployed", "is_production": True}, "released"),
        ("issue", {"release_tag": "v2.0.0", "is_production": True}, "released"),
    ],
)
def test_c12_false_released_requires_explicit_production_evidence(
    kind: str, ctx: dict, expected: str
) -> None:
    assert infer_work_item_stage({"kind": kind, "context": ctx}) == expected


def test_c12_live_query_recomputes_stale_false_released_on_non_deployment_events(tmp_path: Path) -> None:
    with closing(HubStore(tmp_path / "hub")) as hub:
        _ingest(
            hub,
            "ev_c12_unverified",
            source="dev.issues",
            kind="issue",
            title="REL-101 deployed to preview",
            text="Unverified deploy claim",
            context={"work_item_key": "REL-101", "deployed": True},
        )
        res = hub.query_relations(work_item="REL-101", agent=True)
        (wk,) = res["latest_effective_state"]["work_items"]
        assert wk["latest_stage"] == "in_progress"
        assert res["timeline"][0]["stage"] == "in_progress"

        # Simulate legacy pre-fix indexed relation_entities claiming "released"
        with hub._tx(True) as conn:
            conn.execute(
                """UPDATE relation_entities SET metadata_json='{"stage":"released"}'
                   WHERE entity_type='work_item' AND event_id='ev_c12_unverified'"""
            )
        rechecked = hub.query_relations(work_item="REL-101", agent=True)
        assert rechecked["latest_effective_state"]["work_items"][0]["latest_stage"] == "in_progress"
        assert rechecked["timeline"][0]["stage"] == "in_progress"


# ---------------------------------------------------------------------------
# 2. Idempotent Incremental Historical Relation Backfill
# ---------------------------------------------------------------------------


def test_backfill_relations_incremental_watermark_idempotent_privacy_and_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub_dir = tmp_path / "hub_backfill"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        # 5 eligible shareable events with work items
        for i in range(5):
            _ingest(
                hub,
                f"ev_hist_{i}",
                source="dev.issues",
                kind="issue",
                t_start=now - (10 - i) * 60_000,
                title=f"COB-{200 + i} historical task",
                text=f"Implements COB-{200 + i}",
                context={"work_item_key": f"COB-{200 + i}", "work_item_stage": "in_progress"},
            )
        # 1 eligible approved voice note
        _ingest(
            hub,
            "ev_voice_ok",
            source="voice",
            kind="transcript_segment",
            t_start=now - 30_000,
            title="Approved voice note on COB-205",
            text="I personally decided to prioritize COB-205 for this week.",
            context={
                "work_item_key": "COB-205",
                "work_item_stage": "committed",
                "speaker_assessment": "personal_note",
                "assessment_source": "manual",
            },
        )
        # Ineligible traps: local_only, deleted, vault, expired, ambient voice
        _ingest(
            hub,
            "ev_priv_trap",
            source="im.chat",
            kind="message",
            t_start=now - 25_000,
            title="Private COB-901",
            text="Secret private message",
            context={"work_item_key": "COB-901"},
            tier="local_only",
        )
        _ingest(
            hub,
            "ev_del_trap",
            source="im.chat",
            kind="message",
            t_start=now - 24_000,
            title="Deleted COB-902",
            text="Will be deleted",
            context={"work_item_key": "COB-902"},
        )
        hub.delete_raw("ev_del_trap")
        _ingest(
            hub,
            "ev_exp_trap",
            source="dev.issues",
            kind="issue",
            t_start=now - 23_000,
            valid_until=now - 5_000,
            title="Expired COB-903",
            text="Expired item",
            context={"work_item_key": "COB-903"},
        )
        _ingest(
            hub,
            "ev_vault_trap",
            source="vault.audit",
            kind="receipt",
            t_start=now - 22_000,
            title="Vault COB-904",
            text="Vault item",
            context={"work_item_key": "COB-904"},
        )
        _ingest(
            hub,
            "ev_voice_ambient",
            source="voice",
            kind="transcript_segment",
            t_start=now - 21_000,
            title="Ambient TV COB-905",
            text="Welcome back to the podcast episode today.",
            context={
                "work_item_key": "COB-905",
                "speaker_assessment": "ambient_media",
            },
        )

        # Wipe relation tables & watermark to simulate a historical DB
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("DELETE FROM relation_backfill_state")

        # Pass 1: bounded to 2 recent rows
        p1 = backfill_relations_incremental(hub, limit=2, time_budget_s=5.0)
        assert p1["ok"] is True
        assert p1["processed"] == 2
        assert p1["completed"] is False
        assert p1["cursor_rowid"] is not None and p1["cursor_rowid"] > 0

        # Pass 2: next 2 rows
        p2 = backfill_relations_incremental(hub, limit=2, time_budget_s=5.0)
        assert p2["ok"] is True
        assert p2["processed"] == 2
        assert p2["completed"] is False
        assert p2["cursor_rowid"] < p1["cursor_rowid"]

        # Pass 3: remaining eligible rows -> completes cleanly
        p3 = backfill_relations_incremental(hub, limit=10, time_budget_s=5.0)
        assert p3["ok"] is True
        assert p3["processed"] == 2  # 5 shareable + 1 approved voice = 6 total -> 2 left
        assert p3["completed"] is True
        assert p3["cursor_rowid"] == 0

        # Pass 4: Idempotent no-op! Zero work, zero new writes
        p4 = backfill_relations_incremental(hub, limit=10, time_budget_s=5.0)
        assert p4["ok"] is True
        assert p4["processed"] == 0
        assert p4["entities_created"] == 0
        assert p4["edges_created"] == 0
        assert p4["completed"] is True

        # Verify ONLY eligible events entered relation tables; ZERO traps leaked!
        with hub._tx(False) as conn:
            indexed_ids = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
        expected_ok = {f"ev_hist_{i}" for i in range(5)} | {"ev_voice_ok"}
        assert indexed_ids == expected_ok
        for forbidden in ("ev_priv_trap", "ev_del_trap", "ev_exp_trap", "ev_vault_trap", "ev_voice_ambient"):
            assert forbidden not in indexed_ids

        # Forward catch-up: simulate a new unindexed row inserted after completed=1
        _ingest(
            hub,
            "ev_late_1",
            source="dev.issues",
            kind="issue",
            t_start=now - 1_000,
            title="COB-299 late historical import",
            text="Late import",
            context={"work_item_key": "COB-299", "work_item_stage": "proposed"},
        )
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities WHERE event_id='ev_late_1'")
            conn.execute("DELETE FROM relation_edges WHERE evidence_raw_id='ev_late_1'")
        p_fwd = backfill_relations_incremental(hub, limit=10, time_budget_s=5.0)
        assert p_fwd["ok"] is True
        assert p_fwd["processed"] == 1
        assert p_fwd["completed"] is True
        assert hub.query_relations(work_item="COB-299", agent=True)["timeline"][0]["id"] == "ev_late_1"

        # Time-budget exhaustion guard (zero budget + mid-batch expiry without skipping rows)
        p_zero = backfill_relations_incremental(hub, limit=10, time_budget_s=0.0, reset=True)
        assert p_zero["ok"] is True
        assert p_zero["budget_exhausted"] is True
        assert p_zero["processed"] == 0

        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("DELETE FROM relation_backfill_state")

        clock = [100.0]

        def _fake_monotonic() -> float:
            val = clock[0]
            clock[0] += 0.35
            return val

        with monkeypatch.context() as mp:
            mp.setattr(relations, "_monotonic", _fake_monotonic)
            p_partial = backfill_relations_incremental(hub, limit=10, time_budget_s=1.0)
        assert p_partial["ok"] is True
        assert p_partial["budget_exhausted"] is True
        assert 0 < p_partial["processed"] < 7
        assert p_partial["completed"] is False

        # Resuming after time-budget pause finishes all remaining rows cleanly without skipping any
        p_resume = backfill_relations_incremental(hub, limit=20, time_budget_s=5.0)
        assert p_resume["ok"] is True
        assert p_resume["completed"] is True
        assert p_partial["processed"] + p_resume["processed"] == 7

    # Read-only store guard: MUST refuse writes and preserve hub.sqlite3 byte-for-byte
    before_bytes = (hub_dir / "hub.sqlite3").read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        res_ro = backfill_relations_incremental(ro_hub, limit=10, time_budget_s=2.0)
        assert res_ro["ok"] is False
        assert res_ro["skipped"] == "read_only"
        assert res_ro["processed"] == 0
    assert (hub_dir / "hub.sqlite3").read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# 3. Recall Wiring: Cross-Channel Relations + High-Signal browser_context
# ---------------------------------------------------------------------------


def _seed_rich_workspace(hub: HubStore, now: int) -> None:
    hub.entity_registry.upsert_project(
        "cobalt-engine",
        display_name="Cobalt Engine",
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

    # Cross-channel work item COB-420 lifecycle + temporal supersession + causal + execution
    _ingest(
        hub,
        "ev_cob_prop",
        source="im.chat",
        kind="message",
        t_start=now - 500_000,
        actor="self",
        title="Propose COB-420 token lock",
        text="We need COB-420 atomic token lock.",
        context={"work_item_key": "COB-420", "work_item_stage": "proposed"},
    )
    _ingest(
        hub,
        "ev_cob_sched",
        source="meeting.local",
        kind="meeting_note",
        t_start=now - 400_000,
        actor="self",
        title="Commit COB-420 deadline",
        text="Committed COB-420 for Friday.",
        context={
            "work_item_key": "COB-420",
            "work_item_stage": "committed",
            "assignee": "person:alice-chen",
            "due_at": "2026-12-28",
            "motivated_by": "ev_cob_prop",
        },
    )
    _ingest(
        hub,
        "ev_cob_resched",
        source="mail.local",
        kind="email",
        t_start=now - 300_000,
        actor="Alice Chen",
        title="Reschedule COB-420 to Jan 2",
        text="Moving COB-420 deadline to 2027-01-02.",
        context={
            "sender_email": "alice@example.com",
            "work_item_key": "COB-420",
            "work_item_stage": "changed",
            "supersedes": "ev_cob_sched",
            "reschedules": "ev_cob_sched",
            "due_at": "2027-01-02",
        },
    )
    _ingest(
        hub,
        "ev_cob_exec",
        source="ai_chat",
        kind="chat_turn",
        t_start=now - 200_000,
        actor="self",
        title="Codex implementing COB-420",
        text="Fixes COB-420 with atomic lock.",
        context={
            "work_item_key": "COB-420",
            "work_item_stage": "in_progress",
            "agent_session_id": "sess-cob420",
            "provider": "codex",
            "execution_status": "paused",
            "checkpoint": "Token lock tests green; awaiting final review",
            "next_step": "Merge PR #420",
            "outputs": [{"kind": "commit", "id": "commit:aa11bb22cc33"}],
        },
    )

    # High-signal shareable browser objects
    _ingest(
        hub,
        "ev_br_pin",
        source="browser",
        kind="page_pin",
        t_start=now - 150_000,
        t_end=now - 140_000,
        project="cobalt-engine",
        title="COB-420 Atomic Lock Design Spec",
        text="Design specification for atomic refresh token locking in Cobalt Engine.",
        url="https://docs.cobalt.example.org/specs/cob-420-lock",
        context={
            "capture_method": "mv3",
            "engine": "chromium",
            "profile_ref": "prof1",
            "visit_id": "vpin1",
            "page_ref": "p_cob420",
            "capture_seq": 1,
            "action_source": "extension_command",
            "dwell_ms": 10_000,
            "word_count": 120,
            "scroll_depth": 0.6,
            "content_source": "dom",
        },
        connector="browser-mv3",
        source_id="mv3:vpin1#pin-1",
    )
    _ingest(
        hub,
        "ev_br_read",
        source="browser",
        kind="page_read",
        t_start=now - 120_000,
        t_end=now - 90_000,
        project="cobalt-engine",
        title="SQLite WAL Concurrency Deep Dive",
        text="Substantive technical notes on WAL checkpointing and reader snapshots for Cobalt Engine.",
        url="https://sqlite.example.org/wal-guide",
        context={
            "capture_method": "mv3",
            "engine": "chromium",
            "profile_ref": "prof1",
            "visit_id": "vread1",
            "page_ref": "p_wal",
            "capture_seq": 1,
            "dwell_ms": 30_000,
            "word_count": 450,
            "scroll_depth": 0.85,
            "content_source": "dom",
        },
        connector="browser-mv3",
        source_id="mv3:vread1",
    )

    # Low-signal browser noise (MUST be ignored!)
    _ingest(
        hub,
        "ev_br_loading",
        source="browser",
        kind="page_visit",
        t_start=now - 60_000,
        project="cobalt-engine",
        title="请稍候…",
        text="请稍候…\nhttps://loading.example.org/cob-420",
        url="https://loading.example.org/cob-420",
        context={"capture_method": "history", "content_source": "metadata_only", "page_ref": "p_load"},
    )
    _ingest(
        hub,
        "ev_br_stub",
        source="browser",
        kind="page_visit",
        t_start=now - 55_000,
        project="cobalt-engine",
        title="COB-420 bare history stub",
        text="COB-420 bare history stub\nhttps://stub.example.org/cob-420",
        url="https://stub.example.org/cob-420",
        context={"capture_method": "history", "content_source": "metadata_only", "page_ref": "p_stub"},
    )

    # Privacy / withdrawal / expiry / cross-project traps (MUST NEVER LEAK!)
    _ingest(
        hub,
        "ev_trap_priv_rel",
        source="im.chat",
        kind="message",
        t_start=now - 50_000,
        project="cobalt-engine",
        title="SECRET_REL_COB420_LOCAL",
        text="Local-only work item detail for COB-420 and COB-999",
        context={"work_item_key": "COB-999", "work_item_stage": "blocked"},
        tier="local_only",
    )
    _ingest(
        hub,
        "ev_trap_redacted_rel",
        source="dev.issues",
        kind="issue",
        t_start=now - 48_000,
        project="cobalt-engine",
        title="REDACTED_REL_COB777",
        text="Redacted tier work item COB-777",
        context={"work_item_key": "COB-777", "work_item_stage": "in_progress"},
        tier="redacted",
    )
    _ingest(
        hub,
        "ev_trap_priv_br",
        source="browser",
        kind="page_pin",
        t_start=now - 45_000,
        project="cobalt-engine",
        title="SECRET_BROWSER_PIN_LOCAL",
        text="COB-420 secret banking pin",
        url="https://private.example.org/cob-420",
        tier="local_only",
    )
    _ingest(
        hub,
        "ev_trap_redacted_br",
        source="browser",
        kind="page_pin",
        t_start=now - 44_000,
        project="cobalt-engine",
        title="REDACTED_BROWSER_PIN_ONLY",
        text="COB-420 redacted browser pin must stay excluded",
        url="https://redacted.example.org/cob-420",
        tier="redacted",
    )
    _ingest(
        hub,
        "ev_trap_exp_br",
        source="browser",
        kind="page_pin",
        t_start=now - 43_000,
        valid_until=now - 1_000,
        project="cobalt-engine",
        title="EXPIRED_BROWSER_PIN_COB420",
        text="COB-420 expired browser pin",
        url="https://expired.example.org/cob-420",
        tier="shareable",
    )
    _ingest(
        hub,
        "ev_trap_del_br",
        source="browser",
        kind="page_pin",
        t_start=now - 42_000,
        project="cobalt-engine",
        title="DELETED_BROWSER_PIN_COB420",
        text="COB-420 deleted browser pin",
        url="https://deleted.example.org/cob-420",
        tier="shareable",
    )
    hub.delete_raw("ev_trap_del_br")
    _ingest(
        hub,
        "ev_trap_inferred_br",
        source="browser",
        kind="page_pin",
        t_start=now - 41_000,
        project="cobalt-engine",
        title="INFERRED_PROJ_BROWSER_PIN",
        text="COB-420 inferred project browser pin",
        url="https://inferred.example.org/cob-420",
        context={"project_inferred": True},
        tier="shareable",
    )
    _ingest(
        hub,
        "ev_trap_other_proj",
        source="browser",
        kind="page_pin",
        t_start=now - 40_000,
        project="other-studio",
        title="OTHER_STUDIO_BROWSER_PIN",
        text="Other project browser object",
        url="https://other.example.org/spec",
        tier="shareable",
    )
    _ingest(
        hub,
        "ev_trap_other_rel",
        source="dev.issues",
        kind="issue",
        t_start=now - 39_000,
        project="other-studio",
        title="OTHER_STUDIO_WORK_ITEM",
        text="Other project work item",
        context={"work_item_key": "OTH-11", "work_item_stage": "in_progress"},
    )
    # MV3 observation_only event (permanently local_only)
    _ingest(
        hub,
        "ev_trap_mv3_obs",
        source="browser",
        kind="object_view",
        t_start=now - 38_000,
        t_end=now - 37_000,
        project=None,
        title="MV3_LOCAL_OBSERVATION_COB420",
        text="COB-420 feed card observation",
        url="https://feed.example.org/list",
        context={
            "capture_method": "mv3",
            "engine": "chromium",
            "profile_ref": "prof1",
            "visit_id": "vobs1",
            "parent_source_id": "mv3:vobs1",
            "page_ref": "list",
            "capture_seq": 1,
            "curation_tier": "raw",
            "duration_source": "foreground",
            "dwell_ms": 2000,
            "scroll_depth": 0.0,
            "word_count": 4,
            "content_source": "dom",
            "item_ref": "ab" * 8,
            "item_type": "post",
            "object_source": "local",
            "item_visible_ms": 1000,
            "han_chars": 0,
            "latin_words": 4,
            "content_observed_at_ms": now - 38_000,
            "truncated": False,
        },
        connector="browser-mv3",
        source_id="mv3:vobs1#object-1",
    )


def test_execute_recall_auto_surfaces_relations_and_browser_context_with_privacy_and_historical_backfill(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_recall_wiring"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        _seed_rich_workspace(hub, now)

        # Simulate historical DB with empty relation_* tables -> execute_recall auto-backfills safely!
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("DELETE FROM relation_backfill_state")

        rec = mcp_server.execute_recall(hub, query="COB-420", scope="auto", max_tokens=1200)
        dumped = json.dumps(rec, ensure_ascii=False)

        # Cross-channel relations hit COB-420 with verifiable L0 evidence IDs
        ccr = rec.get("cross_channel_relations") or {}
        wks = {w["work_item_key"]: w for w in ccr.get("work_items") or []}
        assert "work_item:COB-420" in wks
        assert wks["work_item:COB-420"]["due_at"] == "2027-01-02"
        assert "ev_cob_exec" in wks["work_item:COB-420"]["evidence_ids"]
        assert any(ts["older_id"] == "ev_cob_sched" for ts in ccr.get("temporal_supersessions") or [])
        assert any(ex["session_key"] == "session:codex:sess-cob420" for ex in ccr.get("executions") or [])

        # High-signal shareable browser_context hits COB-420 pin and ignores noise/redacted/private traps
        br_items = rec.get("browser_context") or []
        br_dumped = json.dumps(br_items, ensure_ascii=False)
        assert any(b["evidence_id"] == "ev_br_pin" for b in br_items)
        assert not any(b["evidence_id"] in {"ev_br_loading", "ev_br_stub"} for b in br_items)
        assert "REDACTED_BROWSER_PIN_ONLY" not in br_dumped

        # Zero leakage of private/expired/deleted/mv3-obs traps anywhere in recall output
        for secret in (
            "SECRET_REL_COB420_LOCAL",
            "COB-999",
            "SECRET_BROWSER_PIN_LOCAL",
            "EXPIRED_BROWSER_PIN_COB420",
            "DELETED_BROWSER_PIN_COB420",
            "MV3_LOCAL_OBSERVATION_COB420",
        ):
            assert secret not in dumped

        # Project-scoped recall never leaks other-studio
        rec_proj = mcp_server.execute_recall(hub, project="cobalt-engine", scope="auto", max_tokens=1200)
        dumped_proj = json.dumps(rec_proj, ensure_ascii=False)
        assert "OTHER_STUDIO_BROWSER_PIN" not in dumped_proj
        assert "OTH-11" not in dumped_proj
        assert any(b["evidence_id"] == "ev_br_pin" for b in rec_proj.get("browser_context") or [])

        # Live withdrawal: downgrading ev_br_pin to local_only removes it immediately
        hub.update_raw_privacy("ev_br_pin", "local_only")
        rec_after = mcp_server.execute_recall(hub, query="COB-420", scope="auto", max_tokens=1200)
        assert not any(b["evidence_id"] == "ev_br_pin" for b in rec_after.get("browser_context") or [])
        assert "Atomic Lock Design Spec" not in json.dumps(rec_after, ensure_ascii=False)

        # Agent pause fail-closed
        (hub_dir / "agent_pause_snapshot.json").write_text('{"paused":true}', encoding="utf-8")
        paused_res = mcp_server.execute_recall(hub, query="COB-420", scope="auto", max_tokens=1200)
        assert paused_res == {"paused": True, "items": []}


# ---------------------------------------------------------------------------
# 4. context_brief Wiring: Local, Cloud, Read-Only, Citation Verification & Budget
# ---------------------------------------------------------------------------


def test_context_brief_surfaces_relations_and_browser_context_readonly_cloud_and_budget(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_brief_wiring"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        _seed_rich_workspace(hub, now)
        # Add an upcoming meeting so core brief items + supplemental relations/browser coexist cleanly
        _ingest(
            hub,
            "ev_cal_sync",
            source="calendar.local",
            kind="calendar_event",
            t_start=now + HOUR,
            t_end=now + 2 * HOUR,
            valid_until=now + 8 * HOUR,
            project="cobalt-engine",
            title="Cobalt weekly review",
            text="Review COB-420 rollout",
            context={"state": "confirmed"},
        )

        # Local brief surfaces core meeting + COB-420 relations + shareable browser pin/read
        brief = context_brief.build_brief(hub, project="cobalt-engine", max_tokens=2000)
        assert any(it["id"] == "ev_cal_sync" for it in brief["items"])
        ccr = brief.get("cross_channel_relations") or {}
        assert any(w["work_item_key"] == "work_item:COB-420" for w in ccr.get("work_items") or [])
        br_items = brief.get("browser_context") or []
        br_ids = {b["evidence_id"] for b in br_items}
        assert "ev_br_pin" in br_ids
        assert "ev_br_read" in br_ids
        # Inferred-project, local_only, redacted, expired, deleted, other-project MUST NOT appear!
        for forbidden in (
            "INFERRED_PROJ_BROWSER_PIN",
            "SECRET_BROWSER_PIN_LOCAL",
            "REDACTED_BROWSER_PIN_ONLY",
            "EXPIRED_BROWSER_PIN_COB420",
            "DELETED_BROWSER_PIN_COB420",
            "OTHER_STUDIO_BROWSER_PIN",
            "COB-999",
            "OTH-11",
        ):
            assert forbidden not in json.dumps(brief, ensure_ascii=False)

        # Browser citations carry verifiable stamp and work with read_citation + RawContext.expand
        pin_item = next(b for b in br_items if b["evidence_id"] == "ev_br_pin")
        assert pin_item["stamp"]
        expanded = context_brief.read_citation(
            hub, pin_item["evidence_id"], pin_item["stamp"], project="cobalt-engine"
        )
        assert "atomic refresh token locking" in expanded["text"]
        assert RawContext(hub).expand(pin_item["evidence_id"], stamp=pin_item["stamp"])["id"] == "ev_br_pin"

        # Cloud brief (cloud=True -> shareable_only) MUST exclude redacted relation COB-777
        cloud_brief = context_brief.build_brief(hub, project="cobalt-engine", cloud=True, max_tokens=2000)
        assert "COB-777" not in json.dumps(cloud_brief, ensure_ascii=False)
        assert "REDACTED_REL_COB777" not in json.dumps(cloud_brief, ensure_ascii=False)
        assert any(
            w["work_item_key"] == "work_item:COB-420"
            for w in (cloud_brief.get("cross_channel_relations") or {}).get("work_items") or []
        )

        # Strict wire & token budget across tiny and large caps in both transports
        for transport in (False, True):
            for cap in (200, 350, 600, 1000, 2000):
                b_cap = context_brief.build_brief(
                    hub, project="cobalt-engine", max_tokens=cap, transport=transport
                )
                assert context_brief._fits(b_cap, cap, transport)
                # Core calendar item is never displaced by supplemental relations/browser objects
                assert any(it["id"] == "ev_cal_sync" for it in b_cap["items"])

        # Downgrading browser pin immediately invalidates read_citation (409)
        hub.update_raw_privacy("ev_br_pin", "local_only")
        with pytest.raises(HubStoreError, match="Brief changed"):
            context_brief.read_citation(
                hub, pin_item["evidence_id"], pin_item["stamp"], project="cobalt-engine"
            )

    # Read-only DB guarantee: build_brief + browser_context.recall_high_signal_objects NEVER write to SQLite!
    before_bytes = (hub_dir / "hub.sqlite3").read_bytes()
    with closing(HubStore(hub_dir, read_only=True)) as ro_hub:
        ro_brief = context_brief.build_brief(ro_hub, project="cobalt-engine", max_tokens=2000)
        assert any(b["evidence_id"] == "ev_br_read" for b in ro_brief.get("browser_context") or [])
        with ro_hub.read_snapshot() as conn:
            ro_objs = browser_context.recall_high_signal_objects(conn, project="cobalt-engine")
            assert any(o["evidence_id"] == "ev_br_read" for o in ro_objs)
    assert (hub_dir / "hub.sqlite3").read_bytes() == before_bytes


# ---------------------------------------------------------------------------
# 5. Strict Unified max_tokens Budget Enforcement (Zero Double-Spending)
# ---------------------------------------------------------------------------


def test_execute_recall_unified_budget_never_double_spends_with_relations_and_browser(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_unified_budget"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        ms = MarkdownMemoryStore(hub_dir / "memory")
        ms.reindex_toc()

        _seed_rich_workspace(hub, now)

        # Add abundant SQLite events, calendar live items, decisions, memories, markdown cards & knowledge vault
        ev_ids: list[str] = []
        for i in range(8):
            ev_id = _ingest(
                hub,
                f"ev_arch_{i}",
                source="ai_chat",
                kind="chat_turn",
                t_start=now - (20 - i) * 60_000,
                project="cobalt-engine",
                title=f"COB-420 architecture note {i}",
                text=f"COB-420 Cobalt Engine token lock architecture details {i} " + ("analysis " * 30),
                context={"role": "user", "session_id": f"s_u_{i}"},
            )["event"]["id"]
            ev_ids.append(ev_id)

        for i in range(5):
            _ingest(
                hub,
                f"ev_cal_u_{i}",
                source="calendar.local",
                kind="calendar_event",
                t_start=now + (i + 1) * HOUR,
                t_end=now + (i + 2) * HOUR,
                valid_until=now + (i + 3) * HOUR,
                project="cobalt-engine",
                title=f"COB-420 milestone sync {i} " + ("agenda " * 10),
                text="Meeting",
                context={"state": "confirmed"},
            )

        hub.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                decisions=[
                    {
                        "project": "cobalt-engine",
                        "topic": f"COB-420 decision {i}",
                        "statement": f"COB-420 Cobalt Engine lock decision {i} " + ("rationale " * 20),
                        "evidence_ids": [ev_ids[i]],
                    }
                    for i in range(4)
                ],
                memories=[
                    {
                        "title": f"COB-420 preference {i}",
                        "body": f"COB-420 Cobalt Engine engineering workflow {i} " + ("guidance " * 20),
                        "kind": "preference",
                        "project": "cobalt-engine",
                        "evidence_ids": [ev_ids[i]],
                    }
                    for i in range(5)
                ],
            )
        )
        ms.upsert_card(
            title="Cobalt Engine Lock Standard",
            body="COB-420 requires atomic lock verification before release.",
            kind="preference",
            project="cobalt-engine",
            evidence_ids=[ev_ids[0]],
        )

        kv_dir = tmp_path / "kv_vault"
        kv_dir.mkdir()
        (kv_dir / "cob420_guide.md").write_text(
            "---\ntitle: COB-420 Lock Guide\ncategory: topic\n---\n\n"
            + ("COB-420 atomic lock guide and rollout checklist. " * 25),
            encoding="utf-8",
        )
        kvm = KnowledgeVaultManager(hub_dir, hub_store=hub)
        kvm.update_config({"vault_path": str(kv_dir), "mcp_recall_enabled": True})

        for budget in (250, 400, 700, 1000, 1400):
            for q in ("COB-420", None):
                res = mcp_server.execute_recall(
                    hub, query=q, project="cobalt-engine", scope="auto", max_tokens=budget
                )
                assert res["max_tokens"] == budget
                assert res["approx_tokens"] <= budget
                rendered_toks = estimate_text_tokens(str(res.get("rendered_markdown") or ""))
                md_toks = _json_tokens(res.get("markdown_memory"))
                live_toks = _json_tokens(res.get("live_context"))
                rel_toks = _json_tokens(res.get("cross_channel_relations"))
                br_toks = _json_tokens(res.get("browser_context"))
                kv_toks = _json_tokens(res.get("knowledge_vault"))
                total_used = rendered_toks + md_toks + live_toks + rel_toks + br_toks + kv_toks
                assert total_used <= budget, (
                    f"Budget {budget} (q={q!r}) double-spent: rendered={rendered_toks} + md={md_toks} "
                    f"+ live={live_toks} + rel={rel_toks} + br={br_toks} + kv={kv_toks} = {total_used}"
                )
                if budget >= 1000 and q == "COB-420":
                    assert res.get("cross_channel_relations"), "budget>=1000 query should surface relations"
                    assert res.get("browser_context"), "budget>=1000 query should surface browser_context"
                    assert res.get("markdown_memory"), "budget>=1000 query should retain markdown_memory"

            res_proj = mcp_server.execute_recall(
                hub, project="cobalt-engine", scope="project", max_tokens=budget
            )
            assert _json_tokens(res_proj) <= budget
            res_recent = mcp_server.execute_recall(hub, scope="recent", max_tokens=budget)
            assert _json_tokens(res_recent) <= budget
