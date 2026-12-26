"""Round 2 Audit regression tests for Hub Core (`packages/hub/src/context_hub/**`).

Covers every confirmed Round 2 Hub finding:
  - P1-1: `recall_compact_relations()` / `query_cross_channel_relations()` field-level
          boundary enforcement BEFORE aggregation under `shareable_only`, `exclude_inferred_project`,
          `needs_review`, and L0.5 blob verification (including non-`raw` causal endpoints).
  - P1-2: Local `build_brief()` outbound PII scrubbing across `browser_context` (`domain`, `url`),
          `cross_channel_relations` (`assignees`, `sessions`, `work_items`, `handed_off_to`),
          and local callers (`mcp_server`, `brief_mcp`, `context_commands` CLI) without corrupting
          64-hex `stamp`s or `opaque.<64-hex>` IDs.
  - P1-3: `backfill_relations_incremental()` write-transaction TOCTOU re-verification preventing
          resurrection of concurrently deleted, downgraded (`local_only`), expired, or edited rows.
  - P1-4: Core platform-neutrality in `store.py` (`_SEMANTIC_SOURCE_PRIORITY`, docstring, neutral IM order).
  - P1-5: `get_context_pack()` adjacent `ai_chat` follow-up stitching project scope, `session_id`
          matching, `project_reply()` with `event_json` (`reflexive_filtered`), mechanical tool-trace
          exclusion, and `idx_raw_episode_time` EXPLAIN QUERY PLAN guard.
  - P2-1: `brief_mcp.py` `browser_context` pin registration & text-pin expansion, `brief_text()`
          rendering of `browser_context` / `cross_channel_relations`, and `remote_mcp.py`
          `_cloud_brief()` 64-hex `browser_context[].stamp` preservation.
  - P2-2: `store.related()` cross-channel `extra_tl_rows` fallback preserving compound filter
          intersections, `needs_document_scope()` guard, mechanical tool-trace exclusion, and
          real `effective_status` from temporal `relation_edges`.
  - P2-3: `prune_mechanical_tool_derived_bloat()` protecting `curated` / `manual` / `pinned` rows
          across `dry_run`, Phase-1 derived/FTS prune, and Phase-2 untracked FTS sweep.
  - P3-1: `docs/subsystems/README.md` `MEMORY.md` cap synced to `<= 200` lines.
  - P3-2: `_merge_needs_review_evidence()` only increments `merged_cards` on real DB writes.
"""

from __future__ import annotations

import asyncio
import json
import re
import struct
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp.exceptions import ToolError

from context_hub import (
    context_brief,
    context_stream,
    mcp_server,
    remote_mcp,
)
from context_hub.cli import main as cli_main
from context_hub.context_changes import digest
from context_hub.dream_backfill import _merge_needs_review_evidence
from context_hub.models import CurationBatchIn, Privacy, Provenance, RawEventIn, now_ms
from context_hub.privacy import redact_sensitive_text
from context_hub.relations import backfill_relations_incremental, recall_compact_relations
from context_hub.store import HubStore

HOUR = 3_600_000
_REPO_ROOT = Path(__file__).resolve().parents[1]
# Synthetic 64-hex digest containing a 1[3-9]\d{9} digit run that triggers cn_mobile redaction.
VERSION_WITH_PHONE_RUN = digest("fixture", 218)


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
    context: dict[str, Any] | None = None,
    anchors: list[str] | None = None,
    links: list[dict[str, Any]] | None = None,
    tier: str = "shareable",
    valid_until: int | None = None,
    episode_id: str | None = None,
    connector: str | None = None,
    source_id: str | None = None,
) -> dict[str, Any]:
    content: dict[str, Any] = {"title": title, "text": text}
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
        episode_id=episode_id,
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
# P1-1: recall_compact_relations() Cloud shareable_only Field-Level Boundary
# ---------------------------------------------------------------------------


def test_p1_1_cloud_relations_no_field_level_leakage_from_restricted_rows(tmp_path: Path) -> None:
    """Restricted rows (redacted, needs_review, project_inferred, corrupt blob) sharing a
    work_item, session, person, or causal graph MUST NEVER leak aggregated fields into cloud briefs."""
    with closing(HubStore(tmp_path / "hub_p1_1")) as hub:
        now = now_ms()
        hub.entity_registry.upsert_project("cobalt-engine", display_name="Cobalt Engine")
        hub.entity_registry.upsert_person(
            "person:alice",
            display_name="Alice Public",
            emails=["alice.public@example.com"],
            confirmed=True,
        )
        hub.project_resolver.reload_aliases()

        # 1. Clean shareable baseline row on COB-501 / sess-501 / person:alice
        _ingest(
            hub,
            "ev_p11_pub",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 50_000,
            project="cobalt-engine",
            title="COB-501 public progress",
            text="Shareable progress update on COB-501.",
            context={
                "work_item_key": "COB-501",
                "work_item_stage": "in_progress",
                "agent_session_id": "sess-501",
                "provider": "codex",
                "execution_status": "in_progress",
                "checkpoint": "PUBLIC_CHECKPOINT_OK",
                "next_step": "PUBLIC_NEXT_OK",
                "actor_email": "alice.public@example.com",
            },
        )

        # 2. Redacted row sharing COB-501, sess-501, and person:alice — injects restricted metadata
        _ingest(
            hub,
            "ev_p11_red",
            source="dev.issues",
            kind="issue",
            t_start=now - 40_000,
            project="cobalt-engine",
            tier="redacted",
            title="COB-501 redacted cancellation",
            text="Redacted row tries to mutate work_item, execution, and person.",
            context={
                "work_item_key": "COB-501",
                "work_item_stage": "blocked",
                "due_at": "2027-09-09",
                "assignee": "person:secret-redacted-assignee",
                "agent_session_id": "sess-501",
                "provider": "codex",
                "execution_status": "blocked",
                "checkpoint": "REDACTED_CHECKPOINT_LEAK",
                "next_step": "REDACTED_NEXT_STEP_LEAK",
                "artifacts": ["artifact:redacted-secret-doc"],
                "handed_off_to": "session:codex:sess-redacted-handoff",
                "cancels_work_item": "work_item:COB-501",
            },
        )
        # Ensure redacted row creates an earlier person bucket with restricted display_name & role
        # plus direct temporal/handoff edges on COB-501 and sess-501.
        with hub._tx(True) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO relation_entities
                   (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                   VALUES (?, 'person', 'person:alice', 'secret_redacted_role', 1.0, 'resolved', ?)""",
                ("ev_p11_red", json.dumps({"display_name": "REDACTED_DISPLAY_NAME_LEAK", "confirmed": True})),
            )
            conn.execute(
                """INSERT OR REPLACE INTO relation_entities
                   (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                   VALUES (?, 'session', 'session:codex:sess-redacted-only', 'execution', 1.0, 'resolved', '{}')""",
                ("ev_p11_red",),
            )
            conn.execute(
                """INSERT OR REPLACE INTO relation_edges
                   (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                    evidence_raw_id, project, t_event, confidence, metadata_json)
                   VALUES ('ed_p11_cancel', 'temporal', 'raw', 'ev_p11_red', 'cancels',
                           'work_item', 'work_item:COB-501', 'ev_p11_red', 'cobalt-engine', ?, 1.0, '{}')""",
                (now - 39_000,),
            )
            conn.execute(
                """INSERT OR REPLACE INTO relation_edges
                   (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                    evidence_raw_id, project, t_event, confidence, metadata_json)
                   VALUES ('ed_p11_handoff', 'execution', 'session', 'session:codex:sess-501', 'handed_off_to',
                           'session', 'session:codex:sess-redacted-handoff', 'ev_p11_red', 'cobalt-engine', ?, 1.0, '{}')""",
                (now - 38_000,),
            )

        # 3. needs_review=True shareable row sharing COB-501 / sess-501
        _ingest(
            hub,
            "ev_p11_nr",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 35_000,
            project="cobalt-engine",
            title="COB-501 needs review",
            text="Needs review mutation",
            context={
                "needs_review": True,
                "work_item_key": "COB-501",
                "due_at": "2027-08-08",
                "agent_session_id": "sess-501",
                "provider": "codex",
                "checkpoint": "NEEDS_REVIEW_CHECKPOINT_LEAK",
                "next_step": "NEEDS_REVIEW_NEXT_LEAK",
            },
        )

        # 4. project_inferred=True shareable row in cobalt-engine sharing COB-501
        _ingest(
            hub,
            "ev_p11_inf",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 30_000,
            project="cobalt-engine",
            title="COB-501 inferred project",
            text="Inferred project mutation",
            context={
                "project_inferred": True,
                "work_item_key": "COB-501",
                "due_at": "2027-07-07",
                "agent_session_id": "sess-501",
                "provider": "codex",
                "checkpoint": "INFERRED_PROJ_CHECKPOINT_LEAK",
            },
        )

        # 5. Corrupt/missing L0.5 blob shareable row sharing COB-501
        _ingest(
            hub,
            "ev_p11_corrupt",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 25_000,
            project="cobalt-engine",
            title="COB-501 corrupt blob",
            text="Corrupt blob mutation",
            context={
                "work_item_key": "COB-501",
                "due_at": "2027-06-06",
                "agent_session_id": "sess-501",
                "provider": "codex",
                "checkpoint": "CORRUPT_BLOB_CHECKPOINT_LEAK",
            },
        )
        with hub._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET body_blob_sha256 = ? WHERE id = 'ev_p11_corrupt'",
                ("f" * 64,),
            )

        # 6. Causal edges from shareable ev_p11_pub to non-raw redacted/mixed vs clean shareable endpoints
        dec_ids = hub.commit_curation_batch(
            CurationBatchIn(
                curator_agent="owner",
                decisions=[
                    {
                        "project": "cobalt-engine",
                        "topic": "pub-dec",
                        "statement": "Shareable decision",
                        "authority": "user_confirmed",
                        "evidence_ids": ["ev_p11_pub"],
                    },
                    {
                        "project": "cobalt-engine",
                        "topic": "red-dec",
                        "statement": "Redacted decision",
                        "authority": "user_confirmed",
                        "evidence_ids": ["ev_p11_red"],
                    },
                    {
                        "project": "cobalt-engine",
                        "topic": "mixed-dec",
                        "statement": "Mixed shareable+redacted decision",
                        "authority": "user_confirmed",
                        "evidence_ids": ["ev_p11_pub", "ev_p11_red"],
                    },
                ],
                memories=[
                    {
                        "title": "Redacted memory",
                        "body": "Backed by redacted raw",
                        "kind": "fact",
                        "project": "cobalt-engine",
                        "evidence_ids": ["ev_p11_red"],
                    }
                ],
            )
        )
        dec_pub, dec_red, dec_mixed = dec_ids["committed"]["decisions"]
        mem_red = dec_ids["committed"]["memories"][0]
        # Force dec_mixed privacy_tier='shareable' while its decision_evidence still includes redacted ev_p11_red,
        # and create a redacted episode backed by ev_p11_red.
        with hub._tx(True) as conn:
            conn.execute("UPDATE decisions SET privacy_tier = 'shareable' WHERE id = ?", (dec_mixed,))
            conn.execute(
                """INSERT INTO episodes
                   (id, project, primary_source, t_start, t_end, status, privacy_tier,
                    title, summary, revision, created_at, updated_at)
                   VALUES ('ep_p11_red', 'cobalt-engine', 'dev.issues', ?, ?, 'closed', 'redacted',
                           'Redacted ep', 'Redacted summary', 1, ?, ?)""",
                (now - 45_000, now - 35_000, now, now),
            )
            conn.execute(
                "INSERT INTO episode_events (episode_id, raw_id) VALUES ('ep_p11_red', 'ev_p11_red')"
            )
            for idx, (dst_k, dst_id) in enumerate(
                [
                    ("decision", dec_pub),
                    ("decision", dec_red),
                    ("decision", dec_mixed),
                    ("memory", mem_red),
                    ("episode", "ep_p11_red"),
                ]
            ):
                conn.execute(
                    """INSERT OR REPLACE INTO relation_edges
                       (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                        evidence_raw_id, project, t_event, confidence, metadata_json)
                       VALUES (?, 'causal', 'raw', 'ev_p11_pub', 'caused_by', ?, ?,
                               'ev_p11_pub', 'cobalt-engine', ?, 1.0, '{}')""",
                    (f"ed_p11_causal_{idx}", dst_k, dst_id, now - 20_000 + idx),
                )

        # Query both recall_compact_relations(shareable_only=True) and build_brief(cloud=True)
        rel_cloud = recall_compact_relations(
            hub,
            project="cobalt-engine",
            shareable_only=True,
            exclude_inferred_project=True,
            match_projected_only=True,
        )
        brief_cloud = context_brief.build_brief(
            hub, project="cobalt-engine", cloud=True, max_tokens=2500
        )

        for payload in (rel_cloud, brief_cloud.get("cross_channel_relations") or {}):
            dumped = json.dumps(payload, ensure_ascii=False)
            for leak in (
                "REDACTED_CHECKPOINT_LEAK",
                "REDACTED_NEXT_STEP_LEAK",
                "REDACTED_DISPLAY_NAME_LEAK",
                "secret_redacted_role",
                "secret-redacted-assignee",
                "sess-redacted-only",
                "sess-redacted-handoff",
                "artifact:redacted-secret-doc",
                "NEEDS_REVIEW_CHECKPOINT_LEAK",
                "NEEDS_REVIEW_NEXT_LEAK",
                "INFERRED_PROJ_CHECKPOINT_LEAK",
                "CORRUPT_BLOB_CHECKPOINT_LEAK",
                "2027-09-09",
                "2027-08-08",
                "2027-07-07",
                "2027-06-06",
                dec_red,
                dec_mixed,
                mem_red,
                "ep_p11_red",
            ):
                assert leak not in dumped, f"Restricted leak {leak!r} escaped into cloud brief: {dumped}"

            wks = {w["work_item_key"]: w for w in payload.get("work_items") or []}
            assert "work_item:COB-501" in wks
            assert wks["work_item:COB-501"]["effective_status"] == "active"
            assert wks["work_item:COB-501"].get("due_at") is None
            assert wks["work_item:COB-501"]["evidence_ids"] == ["ev_p11_pub"]

            execs = {ex["session_key"]: ex for ex in payload.get("executions") or []}
            assert "session:codex:sess-501" in execs
            assert execs["session:codex:sess-501"]["latest_status"] == "in_progress"
            assert execs["session:codex:sess-501"]["stopped_at"] == "PUBLIC_CHECKPOINT_OK"
            assert execs["session:codex:sess-501"]["next_step"] == "PUBLIC_NEXT_OK"
            assert "handed_off_to" not in execs["session:codex:sess-501"]

            people = {p["person_key"]: p for p in payload.get("active_people") or []}
            assert "person:alice" in people
            assert people["person:alice"]["display_name"] == "Alice Public"
            assert "secret_redacted_role" not in people["person:alice"]["roles"]

            causal_dsts = {(c["dst_kind"], c["dst_id"]) for c in payload.get("causal_links") or []}
            assert ("decision", dec_pub) in causal_dsts
            assert ("decision", dec_red) not in causal_dsts
            assert ("decision", dec_mixed) not in causal_dsts
            assert ("memory", mem_red) not in causal_dsts
            assert ("episode", "ep_p11_red") not in causal_dsts

        # Global brief with exclude_inferred_project=True MUST NOT expose an inferred project slug
        _ingest(
            hub,
            "ev_p11_global_inf",
            source="ai_chat",
            kind="chat_turn",
            t_start=now - 10_000,
            project="inferred-secret-project",
            title="COB-599 global inferred",
            text="Work item with inferred project",
            context={"project_inferred": True, "work_item_key": "COB-599"},
        )
        rel_global = recall_compact_relations(
            hub,
            query="COB-599",
            project=None,
            shareable_only=True,
            exclude_inferred_project=True,
            match_projected_only=True,
        )
        assert "inferred-secret-project" not in json.dumps(rel_global, ensure_ascii=False)


# ---------------------------------------------------------------------------
# P1-2: Unredacted Emails / Private IPs / PII in Local build_brief()
# ---------------------------------------------------------------------------


def test_p1_2_local_build_brief_and_browser_relations_scrub_pii_preserve_stamps_and_opaque_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """All local build_brief callers scrub private IPs, raw emails, cn_mobile, secrets, and home
    paths across items/browser_context/cross_channel_relations without corrupting stamps or opaque IDs."""
    hub_dir = tmp_path / "hub_p1_2"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        clean_ver, ver_tags = redact_sensitive_text(VERSION_WITH_PHONE_RUN)
        assert ver_tags == ["cn_mobile"] and clean_ver != VERSION_WITH_PHONE_RUN

        orig_stamp = context_stream.event_stamp
        orig_ref = context_stream.event_ref

        def _stamp_with_phone(row: Any) -> str:
            if row["id"] in {"ev_p12_cal", "event:p12:opaque"}:
                return VERSION_WITH_PHONE_RUN
            return orig_stamp(row)

        monkeypatch.setattr(context_stream, "event_stamp", _stamp_with_phone)
        monkeypatch.setattr(context_brief, "event_stamp", _stamp_with_phone)
        monkeypatch.setattr(
            context_stream,
            "event_ref",
            lambda key: VERSION_WITH_PHONE_RUN if key == "event:p12:opaque" else orig_ref(key),
        )

        # 1. Calendar items with tricky stamp + opaque ID
        _ingest(
            hub,
            "ev_p12_cal",
            source="calendar.local",
            kind="calendar_event",
            t_start=now + HOUR,
            t_end=now + 2 * HOUR,
            valid_until=now + 8 * HOUR,
            project="cobalt-engine",
            title="Sync with alice@secret.example on 192.168.10.42",
            text="Agenda",
            context={"state": "confirmed"},
        )
        _ingest(
            hub,
            "event:p12:opaque",
            source="calendar.local",
            kind="calendar_event",
            t_start=now + HOUR + 60_000,
            t_end=now + 2 * HOUR,
            valid_until=now + 8 * HOUR,
            project="cobalt-engine",
            title="Opaque handle meeting",
            text="Agenda",
            context={"state": "confirmed"},
        )

        # 2. Browser page_pin containing private IP, email, cn_mobile, and sensitive query param
        _ingest(
            hub,
            "ev_p12_br_pii",
            source="browser",
            kind="page_pin",
            t_start=now - 30_000,
            project="cobalt-engine",
            title="Internal Ops Console",
            text="Pinned internal monitoring dashboard for COB-502.",
            url="http://192.168.10.42:8080/users/ops.lead@acme.example/13800138000?token=topsecret999",
        )
        # 3. Normal public browser page_pin — normal host/path recall MUST stay intact
        _ingest(
            hub,
            "ev_p12_br_ok",
            source="browser",
            kind="page_pin",
            t_start=now - 25_000,
            project="cobalt-engine",
            title="Cobalt Engine Spec",
            text="Public architecture specification for COB-502.",
            url="https://docs.example.org/specs/cob-502",
        )

        # 4. Work item with unregistered email assignee -> person_ref:email:<raw_email> + PII in session/handoff
        _ingest(
            hub,
            "ev_p12_rel",
            source="dev.issues",
            kind="issue",
            t_start=now - 20_000,
            project="cobalt-engine",
            title="COB-502 deploy audit",
            text="Assigned to raw.assignee@corp.example at /Users/secretuser/repo/app.py",
            context={
                "work_item_key": "COB-502",
                "work_item_stage": "in_progress",
                "assignee": "raw.assignee@corp.example",
                "agent_session_id": "sess-10.20.30.40-13912345678",
                "provider": "codex",
                "execution_status": "in_progress",
                "checkpoint": "Contact handoff@corp.example on 10.20.30.40",
                "handed_off_to": "person_ref:email:handoff@corp.example",
            },
        )
        with hub._tx(True) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO relation_edges
                   (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                    evidence_raw_id, project, t_event, confidence, metadata_json)
                   VALUES ('ed_p12_ho', 'execution', 'session', 'session:codex:sess-10.20.30.40-13912345678',
                           'handed_off_to', 'person', 'person_ref:email:handoff@corp.example',
                           'ev_p12_rel', 'cobalt-engine', ?, 1.0, '{}')""",
                (now - 19_000,),
            )

        forbidden_pii = (
            "192.168.10.42",
            "10.20.30.40",
            "alice@secret.example",
            "ops.lead@acme.example",
            "raw.assignee@corp.example",
            "handoff@corp.example",
            "13800138000",
            "13912345678",
            "topsecret999",
            "/Users/secretuser",
        )

        # Caller 1: direct build_brief
        brief_local = context_brief.build_brief(hub, project="cobalt-engine", max_tokens=3000)
        # Caller 2: mcp_server.execute_recall(scope="brief")
        brief_exec = mcp_server.execute_recall(hub, project="cobalt-engine", scope="brief", max_tokens=3000)
        # Caller 3: brief_mcp server get_brief
        brief_srv = mcp_server.build_mcp_server(hub, profile="brief")

        async def _call_brief_mcp():
            return await brief_srv.call_tool("get_brief", {"project": "cobalt-engine", "budget": 3000})

        brief_mcp_reply = asyncio.run(_call_brief_mcp())
        # Caller 4: CLI context_commands.py (`raw-memory brief`)
        assert cli_main(["--data-dir", str(hub_dir), "brief", "--project", "cobalt-engine", "--budget", "3000"]) == 0
        brief_cli = json.loads(capsys.readouterr().out)

        for label, payload in (
            ("build_brief", brief_local),
            ("execute_recall", brief_exec),
            ("brief_mcp", brief_mcp_reply.structuredContent),
            ("cli", brief_cli),
        ):
            dumped = json.dumps(payload, ensure_ascii=False)
            for secret in forbidden_pii:
                assert secret not in dumped, f"{label} leaked raw PII {secret!r}: {dumped}"

            # 64-hex stamps and opaque.<64-hex> IDs MUST NOT be mangled by cn_mobile redaction!
            items_by_id = {it["id"]: it for it in payload["items"]}
            assert items_by_id["ev_p12_cal"]["stamp"] == VERSION_WITH_PHONE_RUN
            opaque_id = "opaque." + VERSION_WITH_PHONE_RUN
            assert opaque_id in items_by_id
            assert items_by_id[opaque_id]["stamp"] == VERSION_WITH_PHONE_RUN
            assert items_by_id["ev_p12_cal"]["overlaps"] == [opaque_id]

            # Normal public browser URL & domain remain intact
            br_by_id = {b["evidence_id"]: b for b in payload.get("browser_context") or []}
            assert br_by_id["ev_p12_br_ok"]["domain"] == "docs.example.org"
            assert br_by_id["ev_p12_br_ok"]["url"] == "https://docs.example.org/specs/cob-502"
            assert "[REDACTED:private_ip]" in br_by_id["ev_p12_br_pii"]["domain"]
            assert "[REDACTED:private_ip]" in br_by_id["ev_p12_br_pii"]["url"]

            # Work item assignee scrubbed
            wks = (payload.get("cross_channel_relations") or {}).get("work_items") or []
            cob502 = next(w for w in wks if w["work_item_key"] == "work_item:COB-502")
            assert any("[REDACTED:email]" in a for a in cob502.get("assignees") or [])

        # Also verify brief_text has zero raw PII
        for secret in forbidden_pii:
            assert secret not in brief_mcp_reply.content[0].text
            assert secret not in context_brief.brief_text(brief_local)


# ---------------------------------------------------------------------------
# P1-3: TOCTOU Resurrection in backfill_relations_incremental()
# ---------------------------------------------------------------------------


def test_p1_3_backfill_relations_incremental_write_txn_prevents_toctou_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent delete, downgrade to local_only, expiration, or modification between read snapshot
    and chunk write txn MUST NOT resurrect rows in relation_entities or relation_edges."""
    with closing(HubStore(tmp_path / "hub_p1_3")) as hub:
        now = now_ms()
        for idx in range(1, 6):
            _ingest(
                hub,
                f"ev_p13_{idx}",
                source="dev.issues",
                kind="issue",
                t_start=now - (10 - idx) * 10_000,
                project="cobalt-engine",
                title=f"COB-60{idx} backfill race",
                text=f"Implements COB-60{idx}",
                context={"work_item_key": f"COB-60{idx}", "work_item_stage": "in_progress"},
            )
        # Wipe derived relations & watermark to simulate unindexed history
        with hub._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
            conn.execute("DELETE FROM relation_edges")
            conn.execute("DELETE FROM relation_backfill_state")

        orig_tx = hub._tx
        write_tx_calls = 0
        injected_race = False

        @contextmanager
        def _racing_tx(write: bool = False, *, batch: bool = False):
            nonlocal write_tx_calls, injected_race
            if write:
                write_tx_calls += 1
                # Call 1 is schema/state setup; Call 2 is the first chunk write txn AFTER read snapshot!
                if write_tx_calls == 2 and not injected_race:
                    injected_race = True
                    with orig_tx(True) as rconn:
                        # 1. Concurrent delete
                        rconn.execute("UPDATE raw_events SET deleted = 1 WHERE id = 'ev_p13_1'")
                        # 2. Concurrent downgrade to local_only
                        rconn.execute(
                            "UPDATE raw_events SET privacy_tier = 'local_only' WHERE id = 'ev_p13_2'"
                        )
                        # 3. Concurrent expiration
                        rconn.execute(
                            "UPDATE raw_events SET valid_until = ? WHERE id = 'ev_p13_3'",
                            (now - 5_000,),
                        )
                        # 4. Concurrent edit (revision/updated_at bump)
                        rconn.execute(
                            "UPDATE raw_events SET revision = revision + 1, updated_at = updated_at + 1000 "
                            "WHERE id = 'ev_p13_4'"
                        )
            with orig_tx(write, batch=batch) as conn:
                yield conn

        monkeypatch.setattr(hub, "_tx", _racing_tx)
        res = backfill_relations_incremental(hub, limit=20, time_budget_s=5.0)
        assert injected_race is True
        assert res["ok"] is True
        assert res["processed"] == 1
        assert res["skipped_ineligible"] == 4

        with orig_tx(False) as conn:
            ent_ids = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT event_id FROM relation_entities").fetchall()
            }
            edge_ids = {
                str(r[0]) for r in conn.execute("SELECT DISTINCT evidence_raw_id FROM relation_edges").fetchall()
            }
        assert ent_ids == {"ev_p13_5"}
        assert "ev_p13_1" not in edge_ids
        assert "ev_p13_2" not in edge_ids
        assert "ev_p13_3" not in edge_ids
        assert "ev_p13_4" not in edge_ids


# ---------------------------------------------------------------------------
# P1-4: Core Platform-Neutrality in store.py
# ---------------------------------------------------------------------------


def test_p1_4_store_py_platform_neutrality_and_neutral_im_priority(tmp_path: Path) -> None:
    """Core Hub files contain zero hardcoded third-party IM brands, and semantic source priority
    ranks neutral `im` / `im.*` / `chat` sources consistently."""
    forbidden = re.compile(r"(?:wechat|微信|com\.tencent\.|feishu|飞书|\blark\b|telegram)", re.IGNORECASE)
    for rel_path in (
        "packages/hub/src/context_hub/store.py",
        "packages/hub/src/context_hub/relations.py",
        "packages/hub/src/context_hub/browser_context.py",
        "packages/hub/src/context_hub/context_brief.py",
        "packages/hub/src/context_hub/brief_mcp.py",
        "packages/hub/src/context_hub/remote_mcp.py",
        "packages/hub/src/context_hub/mcp_server.py",
        "packages/hub/src/context_hub/dream_backfill.py",
    ):
        text = (_REPO_ROOT / rel_path).read_text(encoding="utf-8")
        m = forbidden.search(text)
        assert m is None, f"Core neutrality violation in {rel_path}: matched {m.group(0)!r}"

    assert "im" in HubStore._SEMANTIC_SOURCE_PRIORITY
    assert "chat" in HubStore._SEMANTIC_SOURCE_PRIORITY

    with closing(HubStore(tmp_path / "hub_p1_4")) as hub:
        now = now_ms()
        for idx, src in enumerate(
            ["window", "zzz.custom", "im.group", "im", "chat", "notes.obsidian", "calendar.local"]
        ):
            _ingest(
                hub,
                f"ev_p14_{idx}",
                source=src,
                kind="note",
                t_start=now - idx * 1000,
                title=f"Src {src}",
                text=f"Body for {src}",
            )
        with hub._tx(False) as conn:
            primary, low, _ = hub._ordered_semantic_sources(conn, table="raw_events", col="source", agent=True)
        assert low == ["window"]
        assert primary.index("notes.obsidian") < primary.index("calendar.local")
        assert primary.index("calendar.local") < primary.index("im")
        assert primary.index("im") < primary.index("im.group")
        assert primary.index("im.group") < primary.index("chat")
        assert primary.index("chat") < primary.index("zzz.custom")


# ---------------------------------------------------------------------------
# P1-5: get_context_pack() Adjacent ai_chat Follow-Up Stitching
# ---------------------------------------------------------------------------


def test_p1_5_get_context_pack_adjacent_ai_chat_project_session_reply_and_tool_guards(
    tmp_path: Path,
) -> None:
    """Adjacent ai_chat follow-up stitching MUST enforce project scope, match session_id,
    pass event_json to project_reply() for reflexive_filtered Q&A, and exclude mechanical tools."""
    with closing(HubStore(tmp_path / "hub_p1_5")) as hub:
        base = now_ms() - 300_000

        # A. Cross-project bleed guard: same episode_id & session_id, different project
        _ingest(
            hub,
            "ev_p15_proj_a",
            source="ai_chat",
            kind="chat_turn",
            actor="codex",
            project="proj-alpha",
            episode_id="ep_p15_proj",
            t_start=base,
            title="CobaltAlpha cache timeout",
            text="Proposing CobaltAlpha cache timeout of 5 seconds for write queue.",
            context={"session_id": "sess-proj", "role": "assistant"},
        )
        _ingest(
            hub,
            "ev_p15_proj_b",
            source="ai_chat",
            kind="chat_turn",
            actor="self",
            project="proj-beta",
            episode_id="ep_p15_proj",
            t_start=base + 5_000,
            title="Other project reply",
            text="CobaltAlpha CROSS_PROJECT_LEAK_TOKEN_777 should never appear in proj-alpha.",
            context={"session_id": "sess-proj", "role": "user"},
        )

        pack_proj = hub.get_context_pack(
            query="CobaltAlpha cache timeout",
            project="proj-alpha",
            max_tokens=1200,
            agent=True,
        )
        assert "CROSS_PROJECT_LEAK_TOKEN_777" not in pack_proj["rendered_markdown"]

        # B. Cross-session bleed guard: same episode_id & project, interleaved sess-B turn between sess-A turns
        _ingest(
            hub,
            "ev_p15_sa_1",
            source="ai_chat",
            kind="chat_turn",
            actor="codex",
            project="proj-sess",
            episode_id="ep_p15_sess",
            t_start=base + 20_000,
            title="Nimbus shard lock proposal",
            text="Suggesting Nimbus shard lock interval of 4 seconds.",
            context={"session_id": "sess-A", "role": "assistant"},
        )
        _ingest(
            hub,
            "ev_p15_sb_1",
            source="ai_chat",
            kind="chat_turn",
            actor="self",
            project="proj-sess",
            episode_id="ep_p15_sess",
            t_start=base + 22_000,
            title="Concurrent session B turn",
            text="Change lock OTHER_SESSION_BLEED_888 for unrelated background task.",
            context={"session_id": "sess-B", "role": "user"},
        )
        _ingest(
            hub,
            "ev_p15_sa_2",
            source="ai_chat",
            kind="chat_turn",
            actor="self",
            project="proj-sess",
            episode_id="ep_p15_sess",
            t_start=base + 25_000,
            title="Same session A reply",
            text="Change lock SAME_SESSION_ANSWER_111 confirmed at 500ms.",
            context={"session_id": "sess-A", "role": "user"},
        )

        pack_sess = hub.get_context_pack(
            query="Nimbus shard lock",
            project="proj-sess",
            max_tokens=1200,
            agent=True,
        )
        sa1_lines = [
            ln for ln in pack_sess["rendered_markdown"].splitlines() if "ev_p15_sa_1" in ln
        ]
        assert sa1_lines, f"ev_p15_sa_1 missing from pack: {pack_sess['rendered_markdown']}"
        assert "OTHER_SESSION_BLEED_888" not in sa1_lines[0]
        assert "SAME_SESSION_ANSWER_111" in sa1_lines[0]

        # C. project_reply() with reflexive_filtered=True strips Q:/A: wrapper on stitched follow-up
        #    (keep qa_2 outside top_raw_ids by matching only one salient token `synchronous` while qa_1 hits all 4)
        _ingest(
            hub,
            "ev_p15_qa_1",
            source="ai_chat",
            kind="chat_turn",
            actor="codex",
            project="proj-qa",
            episode_id="ep_p15_qa",
            t_start=base + 40_000,
            title="Quartz WAL synchronous checkpoint question",
            text="Should Quartz WAL synchronous checkpoint use NORMAL or FULL mode?",
            context={"session_id": "sess-qa", "role": "assistant"},
        )
        _ingest(
            hub,
            "ev_p15_qa_2",
            source="ai_chat",
            kind="chat_turn",
            actor="self",
            project="proj-qa",
            episode_id="ep_p15_qa",
            t_start=base + 45_000,
            title="User reply",
            text="Q: MACHINE_QUESTION_WRAPPER_999\nA: Choose synchronous AUTHORED_NORMAL_MODE_333 immediately.",
            context={"session_id": "sess-qa", "role": "user", "reflexive_filtered": True},
        )
        # Seed 6 higher-scoring sibling notes in proj-qa so qa_2 is NOT in top_raw_ids_f (only qa_1 is!)
        for k in range(6):
            _ingest(
                hub,
                f"ev_p15_qa_pad_{k}",
                source="notes.obsidian",
                kind="note",
                project="proj-qa",
                t_start=base + 10_000 + k * 1000,
                title=f"Quartz WAL synchronous checkpoint note {k}",
                text=f"Background note {k} on Quartz WAL synchronous checkpoint latency.",
            )

        pack_qa = hub.get_context_pack(
            query="Quartz WAL synchronous checkpoint",
            project="proj-qa",
            max_tokens=1500,
            agent=True,
        )
        qa1_lines = [
            ln for ln in pack_qa["rendered_markdown"].splitlines() if "ev_p15_qa_1" in ln
        ]
        assert qa1_lines, f"ev_p15_qa_1 missing from pack: {pack_qa['rendered_markdown']}"
        assert " → Choose synchronous AUTHORED_NORMAL_MODE_333 immediately." in qa1_lines[0]
        assert "MACHINE_QUESTION_WRAPPER_999" not in qa1_lines[0]
        assert "Q: " not in qa1_lines[0]

        # D. Mechanical tool-trace turn MUST NOT be stitched onto user prompt
        _ingest(
            hub,
            "ev_p15_tool_u",
            source="ai_chat",
            kind="chat_turn",
            actor="self",
            project="proj-tool",
            episode_id="ep_p15_tool",
            t_start=base + 60_000,
            title="Check Zephyr deploy",
            text="Please verify Zephyr release artifact checksum before tagging.",
            context={"session_id": "sess-tool", "role": "user"},
        )
        _ingest(
            hub,
            "ev_p15_tool_call",
            source="ai_chat",
            kind="chat_turn",
            actor="codex",
            project="proj-tool",
            episode_id="ep_p15_tool",
            t_start=base + 61_000,
            title="[codex] tool call",
            text="[tool_call: exec] shasum -a 256 Zephyr_MECH_TOOL_LEAK_444.tar.gz",
            context={"session_id": "sess-tool", "role": "assistant"},
        )
        _ingest(
            hub,
            "ev_p15_tool_role",
            source="ai_chat",
            kind="chat_turn",
            actor="codex",
            project="proj-tool",
            episode_id="ep_p15_tool",
            t_start=base + 62_000,
            title="tool role output",
            text="Zephyr TOOL_ROLE_CONTEXT_LEAK_555 raw tool output text here",
            context={"session_id": "sess-tool", "role": "tool", "origin": "tool"},
        )

        pack_tool = hub.get_context_pack(
            query="Zephyr release artifact checksum",
            project="proj-tool",
            max_tokens=1200,
            agent=True,
        )
        assert "Zephyr_MECH_TOOL_LEAK_444" not in pack_tool["rendered_markdown"]
        assert "TOOL_ROLE_CONTEXT_LEAK_555" not in pack_tool["rendered_markdown"]

        # E. EXPLAIN QUERY PLAN guard for both has_project=False and has_project=True
        with hub._tx(False) as conn:
            for has_proj, params in (
                (False, ("ep_p15_proj", base, base + 900_000)),
                (True, ("ep_p15_proj", base, base + 900_000, "proj-alpha")),
            ):
                sql = HubStore._adjacent_chat_followup_sql(at_ms=now_ms(), has_project=has_proj)
                plan_text = " | ".join(
                    str(r[-1]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                )
                assert "idx_raw_episode_time" in plan_text, plan_text
                assert "idx_raw_source_time" not in plan_text, plan_text
                assert "TEMP B-TREE" not in plan_text.upper(), plan_text


# ---------------------------------------------------------------------------
# P2-1: brief_mcp browser_context pins, brief_text(), & remote_mcp stamp
# ---------------------------------------------------------------------------


def test_p2_1_brief_mcp_browser_pins_brief_text_and_cloud_stamp_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """brief_mcp registers browser_context pins for expand_evidence, brief_text() renders compact
    browser_context & cross_channel_relations lines, and remote_mcp _cloud_brief preserves 64-hex stamps."""
    hub_dir = tmp_path / "hub_p2_1"
    with closing(HubStore(hub_dir)) as hub:
        now = now_ms()
        orig_stamp = context_stream.event_stamp

        def _patch_browser_stamp(row: Any) -> str:
            if row["id"] == "ev_p21_br":
                return VERSION_WITH_PHONE_RUN
            return orig_stamp(row)

        monkeypatch.setattr(context_stream, "event_stamp", _patch_browser_stamp)
        monkeypatch.setattr(context_brief, "event_stamp", _patch_browser_stamp)

        _ingest(
            hub,
            "ev_p21_br",
            source="browser",
            kind="page_pin",
            t_start=now - 20_000,
            project="cobalt-engine",
            title="Atomic Spec " + VERSION_WITH_PHONE_RUN,
            text="VERBATIM_BROWSER_EXPAND_BODY_9012 for COB-801",
            url="https://specs.example.org/cob-801",
        )
        _ingest(
            hub,
            "ev_p21_wk",
            source="dev.issues",
            kind="issue",
            t_start=now - 15_000,
            project="cobalt-engine",
            title="COB-801 brief text visibility",
            text="Track COB-801 across channels",
            context={"work_item_key": "COB-801", "work_item_stage": "in_progress"},
        )

        # 1. Local brief_mcp server: pins + text_pins work for browser_context!
        server = mcp_server.build_mcp_server(hub, profile="brief")

        async def _verify_brief_mcp() -> None:
            reply = await server.call_tool("get_brief", {"project": "cobalt-engine", "budget": 2000})
            text = reply.content[0].text
            sc = reply.structuredContent
            (b_item,) = sc["browser_context"]
            assert b_item["evidence_id"] == "ev_p21_br"
            assert b_item["stamp"] == VERSION_WITH_PHONE_RUN
            # Text output surfaces browser_context & cross_channel_relations WITHOUT raw stamp
            assert "browser:page_pin" in text
            assert "specs.example.org" in text
            assert "relation work_item work_item:COB-801" in text
            assert VERSION_WITH_PHONE_RUN not in text

            # Direct raw pin expansion succeeds (no 409 Refresh the brief!)
            _, expanded_raw = await server.call_tool(
                "expand_evidence", {"id": b_item["evidence_id"], "stamp": b_item["stamp"]}
            )
            assert "VERBATIM_BROWSER_EXPAND_BODY_9012" in expanded_raw["text"]

            # Text-only alias pin expansion also succeeds!
            br_line = next(line for line in text.splitlines() if "browser:page_pin" in line)
            m = re.match(r"id=(\S+) stamp=(\S+) ", br_line)
            assert m is not None, f"Missing text pin on browser line: {br_line!r}"
            _, expanded_alias = await server.call_tool(
                "expand_evidence", {"id": m[1], "stamp": m[2]}
            )
            assert "VERBATIM_BROWSER_EXPAND_BODY_9012" in expanded_alias["text"]

            # Live revocation invalidates expansion
            hub.update_raw_privacy("ev_p21_br", "local_only")
            with pytest.raises(ToolError, match="changed"):
                await server.call_tool(
                    "expand_evidence", {"id": b_item["evidence_id"], "stamp": b_item["stamp"]}
                )
            hub.update_raw_privacy("ev_p21_br", "shareable")

        asyncio.run(_verify_brief_mcp())

        # 2. Cloud remote_mcp: _cloud_brief preserves browser_context[].stamp without cn_mobile mangling!
        app = remote_mcp.create_remote_mcp_app(
            hub_dir, public_base_url_getter=lambda: "https://cloud.example.test"
        )
        token, _ = remote_mcp.RemoteMCPGrantStore(hub_dir).create_static_grant(
            label="TestCloud", client_preset="custom", scopes=["memories:read"]
        )
        with TestClient(app) as client:
            def _rpc(tool: str, args: dict[str, Any]) -> dict[str, Any]:
                resp = client.post(
                    "/mcp",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
                )
                assert resp.status_code == 200
                return resp.json()["result"]

            cloud_res = _rpc("recall_memory", {"scope": "brief", "project": "cobalt-engine", "max_tokens": 2000})
            assert not cloud_res.get("isError")
            cloud_b = cloud_res["structuredContent"]["browser_context"][0]
            assert cloud_b["stamp"] == VERSION_WITH_PHONE_RUN
            assert "[REDACTED:cn_mobile]" not in cloud_b["stamp"]
            # Same phone-like bytes inside title ARE still redacted!
            assert VERSION_WITH_PHONE_RUN not in cloud_b["title"]
            assert VERSION_WITH_PHONE_RUN not in cloud_res["content"][0]["text"]
            assert "browser:page_pin" in cloud_res["content"][0]["text"]
            # Expanding the cloud browser citation succeeds end-to-end
            exp_res = _rpc("expand_evidence", {"id": cloud_b["evidence_id"], "stamp": cloud_b["stamp"]})
            assert not exp_res.get("isError")
            assert exp_res["structuredContent"]["stamp"] == VERSION_WITH_PHONE_RUN
            assert "VERBATIM_BROWSER_EXPAND_BODY_9012" in exp_res["structuredContent"]["text"]

        # Generic cloud sanitizer still does NOT exempt arbitrary user-supplied "stamp" fields
        assert remote_mcp._sanitize_cloud_value({"stamp": VERSION_WITH_PHONE_RUN})["stamp"] != VERSION_WITH_PHONE_RUN


# ---------------------------------------------------------------------------
# P2-2: store.related() Cross-Channel extra_tl_rows Fallback
# ---------------------------------------------------------------------------


def test_p2_2_related_cross_channel_fallback_compound_filters_doc_scope_tools_and_status(
    tmp_path: Path,
) -> None:
    """related() extra_tl_rows fallback preserves compound filter intersections, guards unscoped
    doc:/path: anchors, excludes mechanical AI tools, and computes real temporal effective_status."""
    with closing(HubStore(tmp_path / "hub_p2_2")) as hub:
        now = now_ms()
        # Older cross-channel rows
        # 1. Matches anchor AND work_item COB-901, AND superseded by newer event -> effective_status="superseded"
        _ingest(
            hub,
            "ev_p22_obs_both",
            source="notes.obsidian",
            kind="note",
            t_start=now - 500_000,
            project="proj-x",
            title="Obsidian note matching BOTH repo and COB-901",
            text="Both repo:acme/x and COB-901",
            anchors=["repo:acme/x"],
            context={"work_item_key": "COB-901"},
        )
        # 2. Matches anchor ONLY (different work_item COB-902) -> MUST NOT appear in compound anchor+COB-901!
        _ingest(
            hub,
            "ev_p22_obs_anchor_only",
            source="notes.obsidian",
            kind="note",
            t_start=now - 490_000,
            project="proj-x",
            title="Obsidian note matching ONLY repo anchor",
            text="Only repo:acme/x with COB-902",
            anchors=["repo:acme/x"],
            context={"work_item_key": "COB-902"},
        )
        # 3. Mechanical AI tool turn sharing project & repo anchor -> MUST NOT appear!
        _ingest(
            hub,
            "ev_p22_mech",
            source="ai_chat",
            kind="chat_turn",
            actor="codex",
            t_start=now - 480_000,
            project="proj-x",
            title="[codex] tool call",
            text="[tool_call: exec] git status acme/x COB-901",
            anchors=["repo:acme/x"],
            context={"work_item_key": "COB-901"},
        )
        # 4. Flood 45 newer ai_chat rows (> rel_fetch_limit=36) matching BOTH repo:acme/x AND COB-901
        #    so query_relations() returns a single-source (`ai_chat`) timeline window and exercises extra_tl_rows!
        for i in range(45):
            _ingest(
                hub,
                f"ev_p22_chat_{i:02d}",
                source="ai_chat",
                kind="chat_turn",
                t_start=now - (400_000 - i * 2_000),
                project="proj-x",
                title=f"Chat turn {i:02d}",
                text=f"Discussing COB-901 in acme/x turn {i:02d}",
                anchors=["repo:acme/x"],
                context={
                    "work_item_key": "COB-901",
                    **({"supersedes": "ev_p22_obs_both"} if i == 44 else {}),
                },
            )
        # Ensure temporal supersession edge exists from newest chat turn to ev_p22_obs_both
        with hub._tx(True) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO relation_edges
                   (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                    evidence_raw_id, project, t_event, confidence, metadata_json)
                   VALUES ('ed_p22_sup', 'temporal', 'raw', 'ev_p22_chat_44', 'supersedes',
                           'raw', 'ev_p22_obs_both', 'ev_p22_chat_44', 'proj-x', ?, 1.0, '{}')""",
                (now - 300_000,),
            )

        # A. Compound filter: anchor + work_item (MUST NOT drop work_item!)
        rel_compound = hub.related(
            anchor="repo:acme/x",
            work_item="COB-901",
            project="proj-x",
            include_relations=True,
            limit=12,
            agent=True,
        )
        tl = (rel_compound.get("relations") or {}).get("timeline") or []
        tl_by_id = {t["id"]: t for t in tl}
        assert "ev_p22_obs_both" in tl_by_id
        assert "ev_p22_obs_anchor_only" not in tl_by_id
        assert "ev_p22_mech" not in tl_by_id
        # Real effective_status from temporal relation_edges, NOT hardcoded "active"!
        assert tl_by_id["ev_p22_obs_both"]["effective_status"] == "superseded"

        # B. Compound filter: item_id + anchor (unconnected anchor row MUST NOT leak into timeline!)
        _ingest(
            hub,
            "ev_p22_unconnected_gh",
            source="dev.github",
            kind="issue",
            t_start=now - 470_000,
            project="proj-x",
            title="Unconnected GitHub issue on same anchor",
            text="No work item or edge connecting to ev_p22_chat_44",
            anchors=["repo:acme/x"],
        )
        rel_item_anc = hub.related(
            item_id="ev_p22_chat_44",
            anchor="repo:acme/x",
            project="proj-x",
            include_relations=True,
            limit=12,
            agent=True,
        )
        tl_item_ids = {t["id"] for t in (rel_item_anc.get("relations") or {}).get("timeline") or []}
        assert "ev_p22_unconnected_gh" not in tl_item_ids

        # C. Unscoped relative path:/doc: anchor without project MUST NOT cross-project pull fallback rows!
        _ingest(
            hub,
            "ev_p22_doc_other",
            source="notes.obsidian",
            kind="note",
            t_start=now - 500_000,
            project="proj-other",
            title="Other project README",
            text="Other project readme note",
            anchors=["path:README.md"],
        )
        for i in range(45):
            _ingest(
                hub,
                f"ev_p22_doc_chat_{i:02d}",
                source="ai_chat",
                kind="chat_turn",
                t_start=now - (200_000 - i * 1_000),
                project="proj-main",
                title=f"Main README chat {i:02d}",
                text="Editing README.md",
                anchors=["path:README.md"],
            )
        rel_unscoped_doc = hub.related(
            anchor="path:README.md",
            include_relations=True,
            limit=12,
            agent=True,
        )
        unscoped_tl_ids = {t["id"] for t in (rel_unscoped_doc.get("relations") or {}).get("timeline") or []}
        assert "ev_p22_doc_other" not in unscoped_tl_ids


# ---------------------------------------------------------------------------
# P2-3: prune_mechanical_tool_derived_bloat() Protected Row Safety
# ---------------------------------------------------------------------------


def test_p2_3_prune_mechanical_tool_derived_bloat_preserves_curated_manual_pinned(
    tmp_path: Path,
) -> None:
    """curated / manual / pinned rows matching mechanical_ai_tool_sql MUST keep their curation_tier,
    relation_entities, relation_edges, semantic_vectors, and tracked/untracked FTS rows."""
    with closing(HubStore(tmp_path / "hub_p2_3")) as hub:
        now = now_ms()
        tiers = {
            "ev_p23_raw": None,
            "ev_p23_curated": "curated",
            "ev_p23_manual": "manual",
            "ev_p23_pinned": "pinned",
        }
        for idx, (eid, _tier_val) in enumerate(tiers.items()):
            _ingest(
                hub,
                eid,
                source="ai_chat",
                kind="chat_turn",
                actor="codex",
                t_start=now - (50 - idx) * 1_000,
                project="proj-prune",
                title=f"Tool turn {eid}",
                text=f"[tool_call: exec] pytest -k unique_marker_{eid}",
                context={"session_id": f"sess-{eid}", "role": "assistant"},
            )
        # Set curation_tier & plant derived relation_entities, relation_edges, semantic_vectors,
        # tracked raw_fts, and an untracked legacy raw_fts row on ALL 4 events!
        vec_bytes = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)
        with hub._tx(True) as conn:
            for eid, tier_val in tiers.items():
                conn.execute("UPDATE raw_events SET curation_tier = ? WHERE id = ?", (tier_val, eid))
                conn.execute(
                    """INSERT OR REPLACE INTO relation_entities
                       (event_id, entity_type, entity_key, role, confidence, resolution_state, metadata_json)
                       VALUES (?, 'work_item', ?, 'mentioned', 1.0, 'resolved', '{}')""",
                    (eid, f"work_item:PRN-{eid}"),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO relation_edges
                       (id, dimension, src_kind, src_id, relation, dst_kind, dst_id,
                        evidence_raw_id, project, t_event, confidence, metadata_json)
                       VALUES (?, 'work_item', 'raw', ?, 'mentions', 'work_item', ?, ?, 'proj-prune', ?, 1.0, '{}')""",
                    (f"ed_{eid}", eid, f"work_item:PRN-{eid}", eid, now),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO semantic_vectors
                       (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                       VALUES ('raw', ?, 'test-model', 4, 'h1', ?, ?)""",
                    (eid, vec_bytes, now),
                )
                # Insert an untracked legacy FTS row for Phase-2 verification alongside tracked rows
                cur = conn.execute(
                    "INSERT INTO raw_fts (raw_id, tokens) VALUES (?, ?)",
                    (eid, f"legacy {eid} legacy_untracked_{eid}"),
                )
                assert cur.lastrowid is not None

        # dry_run MUST report ONLY the unprotected raw row's derived items, NEVER curated/manual/pinned!
        dry_before = hub.prune_mechanical_tool_derived_bloat(prune_fts=True, dry_run=True)
        assert dry_before["tagged_events"] == 1
        assert dry_before["deleted_relation_entities"] == 1
        assert dry_before["deleted_relation_edges"] == 1
        assert dry_before["deleted_semantic_vectors"] == 1
        assert dry_before["deleted_fts_rows"] >= 1

        # Execute prune
        res = hub.prune_mechanical_tool_derived_bloat(prune_fts=True, dry_run=False)
        assert res["tagged_events"] == 1
        assert res["deleted_relation_entities"] == 1
        assert res["deleted_relation_edges"] == 1
        assert res["deleted_semantic_vectors"] == 1

        with hub._tx(False) as conn:
            # Unprotected row was tagged & pruned completely
            assert conn.execute("SELECT curation_tier FROM raw_events WHERE id='ev_p23_raw'").fetchone()[0] == "tool_trace"
            assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id='ev_p23_raw'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id='ev_p23_raw'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM semantic_vectors WHERE item_id='ev_p23_raw'").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id='ev_p23_raw'").fetchone()[0] == 0

            # ALL THREE protected tiers kept curation_tier + relation_entities + relation_edges + semantic_vectors + FTS!
            for eid in ("ev_p23_curated", "ev_p23_manual", "ev_p23_pinned"):
                expected_tier = tiers[eid]
                assert conn.execute("SELECT curation_tier FROM raw_events WHERE id=?", (eid,)).fetchone()[0] == expected_tier
                assert conn.execute("SELECT COUNT(*) FROM relation_entities WHERE event_id=?", (eid,)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM relation_edges WHERE evidence_raw_id=?", (eid,)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM semantic_vectors WHERE item_id=?", (eid,)).fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM raw_fts WHERE raw_id=?", (eid,)).fetchone()[0] >= 1

        # Subsequent dry_run MUST report completely clean (done=True, 0 pending)!
        dry_after = hub.prune_mechanical_tool_derived_bloat(prune_fts=True, dry_run=True)
        assert dry_after["done"] is True
        assert dry_after["has_more"] is False
        assert dry_after["tagged_events"] == 0
        assert dry_after["deleted_relation_entities"] == 0
        assert dry_after["deleted_relation_edges"] == 0
        assert dry_after["deleted_semantic_vectors"] == 0
        assert dry_after["deleted_fts_rows"] == 0


# ---------------------------------------------------------------------------
# P3-1 & P3-2: Subsystems README cap & _merge_needs_review_evidence counting
# ---------------------------------------------------------------------------


def test_p3_1_subsystems_readme_memory_md_cap_is_200() -> None:
    """docs/subsystems/README.md MUST document the synced <= 200 lines MEMORY.md cap (not <= 50)."""
    text = (_REPO_ROOT / "docs/subsystems/README.md").read_text(encoding="utf-8")
    assert "`memory/MEMORY.md` (hot TOC hard-capped `<= 200` lines" in text
    assert "`<= 50` lines" not in text


def test_p3_2_merge_needs_review_evidence_counts_only_actual_writes(tmp_path: Path) -> None:
    """_merge_needs_review_evidence() MUST NOT increment merged_cards when unique_evs is empty
    or when zero new memory_evidence links were actually inserted."""
    with closing(HubStore(tmp_path / "hub_p3_2")) as hub:
        now = now_ms()
        _ingest(hub, "ev_p32_1", source="notes.obsidian", kind="note", title="Note 1", text="One")
        _ingest(hub, "ev_p32_2", source="notes.obsidian", kind="note", title="Note 2", text="Two")
        _ingest(
            hub,
            "ev_p32_priv",
            source="notes.obsidian",
            kind="note",
            title="Private",
            text="Local only",
            tier="local_only",
        )
        committed = hub.commit_curation_batch(
            CurationBatchIn(
                curator_agent="test",
                memories=[
                    {
                        "title": "Tentative rule",
                        "body": "Body",
                        "kind": "fact",
                        "tags": ["tentative"],
                        "evidence_ids": ["ev_p32_1"],
                    }
                ],
            )
        )
        mem_id = committed["committed"]["memories"][0]
        with hub._tx(True) as conn:
            conn.execute("UPDATE memories SET needs_review = 1, privacy_tier = 'shareable' WHERE id = ?", (mem_id,))
            rev0 = int(conn.execute("SELECT revision FROM memories WHERE id = ?", (mem_id,)).fetchone()[0])

            # 1. Empty list (zero-write skipped duplicate) -> 0 merged, revision untouched
            assert _merge_needs_review_evidence(conn, [(mem_id, [])], now_t=now + 1) == 0
            assert int(conn.execute("SELECT revision FROM memories WHERE id = ?", (mem_id,)).fetchone()[0]) == rev0

            # 2. Already-linked evidence -> 0 merged, revision untouched
            assert _merge_needs_review_evidence(conn, [(mem_id, ["ev_p32_1"])], now_t=now + 2) == 0
            assert int(conn.execute("SELECT revision FROM memories WHERE id = ?", (mem_id,)).fetchone()[0]) == rev0

            # 3. Privacy-incompatible local_only evidence on shareable card -> 0 merged, revision untouched
            assert _merge_needs_review_evidence(conn, [(mem_id, ["ev_p32_priv"])], now_t=now + 3) == 0
            assert int(conn.execute("SELECT revision FROM memories WHERE id = ?", (mem_id,)).fetchone()[0]) == rev0

            # 4. Genuinely new privacy-compatible evidence -> 1 merged, revision incremented!
            assert _merge_needs_review_evidence(conn, [(mem_id, ["ev_p32_2"])], now_t=now + 4) == 1
            assert int(conn.execute("SELECT revision FROM memories WHERE id = ?", (mem_id,)).fetchone()[0]) == rev0 + 1
