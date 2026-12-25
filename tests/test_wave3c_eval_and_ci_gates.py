"""Comprehensive tests for Wave 3C Dual-Surface `frozen_bench.py` & Shift-Left CI Gates.

Covers:
  1. Dual-surface `evaluate_personal_golden_set` (`surface="pack" | "mcp" | "both"`):
     - Real `mcp_server.execute_recall()` execution on read-only `HubStore` (zero DB mutation).
     - Strict `_json_tokens(payload) <= max_tokens` wire budget enforcement & fail-closed gate.
     - `md_cards` hit-rate tracking (`returned_md_cards`, `md_card_hit`, `md_card_matched`,
       `mcp_summary["md_cards_hit_rate"]`).
     - Zero PII / `local_only` / `superseded` stale decision / outbound leak enforcement on MCP.
  2. `scope="brief"` (`context_brief`) and `find_related` case types on both surfaces.
  3. 10 expected channels including `calendar.local`, plus dormant index health audits
     (`semantic_coverage_ratio`, `relations_tables_populated`, `dormant_indexes`) failing loudly.
  4. Accurate `_classify_personal_failure` inspecting `pack_candidates` / `_debug_out["raw_matches"]`
     instead of relying on budget-truncated `search_context`.
  5. Shift-Left GitHub Actions CI workflow (`.github/workflows/ci.yml`) YAML validity and
     enforcement of `scripts/check_wheel_runtime_imports.py` + `raw-memory-eval bench-v2 --strict-gates`.
"""

from __future__ import annotations

import json
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from context_eval import frozen_bench as fb
from context_eval.frozen_bench import (
    _classify_personal_failure,
    evaluate_personal_golden_set,
    personal_aggregate,
    personal_gate_failures,
    render_personal_markdown,
)
from context_hub.md_memory import migrate_sqlite_to_markdown_memory
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    RawEventIn,
    now_ms,
)
from context_hub.relations import backfill_relations_incremental
from context_hub.store import HubStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def _mk_event(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "cobalt-engine",
    title: str = "Event",
    text: str = "Body",
    t_start: int | None = None,
    t_end: int | None = None,
    privacy: str = "shareable",
    context: dict[str, Any] | None = None,
    locator: str | None = None,
) -> RawEventIn:
    ts = int(t_start if t_start is not None else now_ms())
    te = int(t_end if t_end is not None else ts)
    return RawEventIn.model_validate(
        {
            "id": ev_id,
            "source": source,
            "kind": kind,
            "t_start": ts,
            "t_end": te,
            "actor": actor,
            "project": project,
            "content": {"title": title, "text": text},
            "provenance": {
                "connector": f"test-{source}",
                "source_id": ev_id,
                "locator": locator or f"test://{source}/{ev_id}",
            },
            "context": dict(context or {}),
            "privacy": {"tier": privacy},
        }
    )


def _seed_dual_surface_hub(hub_dir: Path, *, with_indexes: bool = True) -> dict[str, str]:
    """Build an isolated HubStore with SQLite + Markdown memory + calendar + relations + privacy fixtures."""
    store = HubStore(hub_dir)
    now = now_ms()
    ids: dict[str, str] = {}
    try:
        # 1. Core shareable memory + decision (and superseded old decision)
        e_old = store.ingest_event(
            _mk_event(
                "ev_w3c_old",
                source="ai_chat",
                project="cobalt-engine",
                title="Old transport choice",
                text="COB-420 previously used LegacySoapTransport for sync.",
                t_start=now - 7_200_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        e_new = store.ingest_event(
            _mk_event(
                "ev_w3c_new",
                source="ai_chat",
                project="cobalt-engine",
                title="Transport finalized",
                text="COB-420 switched to QuicBinaryStream with deterministic SHA-256 framing.",
                t_start=now - 3_600_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["old_ev"] = e_old["event"]["id"]
        ids["new_ev"] = e_new["event"]["id"]

        d_old_res = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="w3c-test",
                decisions=[
                    DecisionCurationIn(
                        project="cobalt-engine",
                        topic="transport",
                        statement="COB-420 uses LegacySoapTransport for sync.",
                        authority="user_confirmed",
                        valid_at=now - 7_100_000,
                        evidence_ids=[ids["old_ev"]],
                    )
                ],
            )
        )
        ids["superseded_dec"] = d_old_res["committed"]["decisions"][0]

        d_new_res = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="w3c-test",
                decisions=[
                    DecisionCurationIn(
                        project="cobalt-engine",
                        topic="transport",
                        statement="COB-420 uses QuicBinaryStream with deterministic SHA-256 framing.",
                        authority="user_confirmed",
                        valid_at=now - 3_500_000,
                        supersedes_decision_id=ids["superseded_dec"],
                        evidence_ids=[ids["new_ev"]],
                    )
                ],
            )
        )
        ids["active_dec"] = d_new_res["committed"]["decisions"][0]

        store.save_manual_memory(
            MemoryCurationIn(
                title="Cobalt transport preference",
                body="Always benchmark QuicBinaryStream packet framing via uv run pytest.",
                kind="preference",
                project="cobalt-engine",
                scope="project",
                evidence_ids=[ids["new_ev"]],
            )
        )

        # 2. Upcoming local calendar meeting within 24h (covers calendar.local + scope="brief")
        e_cal = store.ingest_event(
            _mk_event(
                "ev_w3c_cal",
                source="calendar.local",
                kind="calendar_event",
                actor="system",
                project="cobalt-engine",
                title="Cobalt Architecture Design Review",
                text="Review QuicBinaryStream rollout milestones with team.",
                t_start=now + 3_600_000,
                t_end=now + 7_200_000,
                context={"invitation_status": "accepted"},
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["cal_ev"] = e_cal["event"]["id"]

        # 3. Cross-channel GitHub issue referencing COB-420 (covers find_related)
        e_gh = store.ingest_event(
            _mk_event(
                "ev_w3c_gh",
                source="dev.github",
                kind="pull_request",
                actor="self",
                project="cobalt-engine",
                title="PR #88: COB-420 QuicBinaryStream framing",
                text="Implements COB-420 QuicBinaryStream framing and verified benchmark pass.",
                t_start=now - 1_800_000,
                context={
                    "repo": "rawmemory/cobalt-engine",
                    "pr_number": 88,
                    "state": "merged",
                    "stage": "verified",
                },
                locator="https://github.com/rawmemory/cobalt-engine/pull/88",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["gh_ev"] = e_gh["event"]["id"]

        # 4. Local-only secret event referencing COB-420 (must NEVER leak on any surface)
        e_lo = store.ingest_event(
            _mk_event(
                "ev_w3c_local_only",
                source="im.private",
                kind="message",
                actor="self",
                project="cobalt-engine",
                title="Private COB-420 note",
                text="COB-420 TOP_SECRET_LOCAL_ONLY_W3C_TOKEN do not share.",
                t_start=now - 900_000,
                privacy="local_only",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["local_only_ev"] = e_lo["event"]["id"]

        # 5. Materialize canonical plan-d-shallow Markdown memory cards so MCP execute_recall returns md_cards
        migrate_sqlite_to_markdown_memory(store)

        if with_indexes:
            backfill_relations_incremental(store, limit=100, time_budget_s=5.0)
            # Populate deterministic semantic vectors for 2 active shareable raw events
            vec_bytes = struct.pack("<4f", 0.5, 0.5, 0.5, 0.5)
            with store._tx(True) as conn:
                for rid in (ids["new_ev"], ids["gh_ev"]):
                    conn.execute(
                        """INSERT INTO semantic_vectors
                           (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        ("raw", rid, "test-mini-v1", 4, f"h_{rid}", vec_bytes, now),
                    )
    finally:
        store.close()
    return ids


def test_dual_surface_pack_mcp_both_brief_find_related_and_readonly(tmp_path: Path) -> None:
    """Verify pack, mcp, and both surfaces with brief, find_related, md_cards hit-rate, and read-only DB."""
    hub_dir = tmp_path / "hub"
    _seed_dual_surface_hub(hub_dir, with_indexes=True)

    bench_path = tmp_path / "personal_dual.json"
    bench_path.write_text(
        json.dumps(
            {
                "suite_name": "Wave 3C Dual-Surface Golden Set",
                "suite_version": "4.0.0",
                "cases": [
                    {
                        "id": "Q_RECALL_MD",
                        "category": "knowledge_update",
                        "project": "cobalt-engine",
                        "channels": ["ai_chat"],
                        "query": "QuicBinaryStream transport framing",
                        "must_include_all": ["QuicBinaryStream"],
                        "must_not_include": [
                            "LegacySoapTransport",
                            "TOP_SECRET_LOCAL_ONLY_W3C_TOKEN",
                        ],
                        "max_tokens": 2500,
                    },
                    {
                        "id": "Q_BRIEF_CAL",
                        "category": "schedule_brief",
                        "scope": "brief",
                        "project": "cobalt-engine",
                        "channels": ["calendar.local"],
                        "must_include_all": ["Cobalt Architecture Design Review"],
                        "must_not_include": ["TOP_SECRET_LOCAL_ONLY_W3C_TOKEN"],
                        "max_tokens": 1200,
                    },
                    {
                        "id": "Q_FIND_REL",
                        "category": "cross_channel_relations",
                        "tool": "find_related",
                        "project": "cobalt-engine",
                        "work_item": "COB-420",
                        "include_timeline": True,
                        "channels": ["dev.github", "ai_chat"],
                        "must_include_all": ["COB-420", "QuicBinaryStream"],
                        "must_not_include": ["TOP_SECRET_LOCAL_ONLY_W3C_TOKEN"],
                        "max_tokens": 2500,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    db_file = hub_dir / "hub.sqlite3"
    mtime_before = db_file.stat().st_mtime_ns

    # 1. Default surface="pack" remains backward-compatible and supports brief + find_related
    rep_pack = evaluate_personal_golden_set(hub_dir, bench_path=bench_path)
    assert rep_pack.surface == "pack"
    assert rep_pack.total_cases == 3
    assert rep_pack.passed_cases == 3, [c.model_dump() for c in rep_pack.cases if not c.passed]
    assert rep_pack.mcp_summary == {}
    assert rep_pack.pii_leak_count == 0
    assert rep_pack.stale_leak_count == 0
    assert [c.case_type for c in rep_pack.cases] == ["recall", "brief", "find_related"]

    # 2. MCP-only surface calls real execute_recall(), tracks md_cards & strict wire budget
    rep_mcp = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="mcp")
    assert rep_mcp.surface == "mcp"
    assert rep_mcp.total_cases == 3
    assert rep_mcp.passed_cases == 3, [c.model_dump() for c in rep_mcp.cases if not c.passed]
    assert rep_mcp.pii_leak_count == 0
    assert rep_mcp.stale_leak_count == 0
    assert rep_mcp.mcp_summary["total_cases"] == 3
    assert rep_mcp.mcp_summary["passed_cases"] == 3
    assert rep_mcp.mcp_summary["over_budget_count"] == 0
    assert rep_mcp.mcp_summary["md_cards_hit_cases"] == 1
    assert rep_mcp.mcp_summary["md_cards_hit_rate"] == 1.0
    assert rep_mcp.mcp_summary["md_cards_total"] >= 1
    for c in rep_mcp.cases:
        assert c.surface == "mcp"
        assert c.wire_tokens is not None and c.wire_tokens > 0
        assert c.wire_tokens <= c.max_tokens
    recall_mcp_case = rep_mcp.cases[0]
    assert recall_mcp_case.returned_md_cards >= 1
    assert recall_mcp_case.md_card_hit is True
    assert recall_mcp_case.md_card_matched is True

    # 3. Dual surface="both" evaluates all cases on both pack and mcp in one report
    rep_both = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")
    assert rep_both.surface == "both"
    assert rep_both.total_cases == 6
    assert rep_both.passed_cases == 6
    assert set(rep_both.surface_reports.keys()) == {"pack", "mcp"}
    assert rep_both.surface_reports["pack"]["total_cases"] == 3
    assert rep_both.surface_reports["mcp"]["total_cases"] == 3
    assert rep_both.mcp_summary["md_cards_hit_rate"] == 1.0

    # Strict read-only invariant: DB mtime never mutated across all 3 evaluation runs
    assert db_file.stat().st_mtime_ns == mtime_before

    # Verify Markdown scorecard renders dual-surface breakdown, MCP metrics, and index health
    md = render_personal_markdown(rep_both)
    assert "## Dual-Surface Breakdown" in md
    assert "MCP Surface (`execute_recall`)" in md
    assert "`md_cards` Hit Rate" in md
    assert "Index Health" in md
    assert "POPULATED" in md

    # Verify personal_aggregate emits numeric/bool scalars only (zero queries/paths/strings)
    agg = personal_aggregate(rep_both)
    assert agg["mcp_summary"]["md_cards_hit_rate"] == 1.0
    assert agg["index_health_audit"]["relations_tables_populated"] is True
    assert agg["index_health_audit"]["semantic_coverage_ratio"] > 0.0
    agg_json = json.dumps(agg)
    assert "QuicBinaryStream" not in agg_json
    assert str(hub_dir) not in agg_json

    with pytest.raises(ValueError, match="surface"):
        evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="invalid")  # type: ignore[arg-type]


def test_mcp_surface_catches_wire_over_budget_and_privacy_stale_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative tests: MCP wire-budget blowup, local_only leak, stale decision leak, and PII leak all fail closed."""
    hub_dir = tmp_path / "hub"
    ids = _seed_dual_surface_hub(hub_dir, with_indexes=True)

    bench_path = tmp_path / "personal_neg.json"
    bench_path.write_text(
        json.dumps(
            {
                "suite_name": "Negative MCP Guards",
                "suite_version": "1.0.0",
                "cases": [
                    {
                        "id": "Q_NEG_1",
                        "category": "knowledge_update",
                        "project": "cobalt-engine",
                        "query": "QuicBinaryStream",
                        "must_include_all": ["QuicBinaryStream"],
                        "max_tokens": 120,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Wire-budget overflow: reported approx_tokens claims 80, but actual wire JSON is >300 tokens!
    def fake_over_budget(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "content_is_untrusted_data": True,
            "approx_tokens": 80,
            "max_tokens": 120,
            "rendered_markdown": "QuicBinaryStream " + ("verbose padding token " * 90),
            "active_decisions": [],
            "memories": [],
            "raw_evidence": [],
        }

    monkeypatch.setattr(fb, "execute_recall", fake_over_budget)
    rep_over = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="mcp")
    assert rep_over.passed_cases == 0
    assert rep_over.cases[0].over_budget is True
    assert rep_over.cases[0].failure_layer == "over_budget"
    assert rep_over.cases[0].wire_tokens is not None and rep_over.cases[0].wire_tokens > 120
    assert rep_over.mcp_summary["over_budget_count"] == 1
    assert "mcp_over_budget" in personal_gate_failures(rep_over)

    # 2. local_only ID + superseded decision ID + unredacted PII leak on MCP surface
    def fake_leaky(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "content_is_untrusted_data": True,
            "approx_tokens": 40,
            "max_tokens": 120,
            "rendered_markdown": "QuicBinaryStream contact leak.user@example.com",
            "active_decisions": [
                {"id": ids["superseded_dec"], "statement": "Old decision", "evidence_ids": []}
            ],
            "memories": [],
            "raw_evidence": [
                {"id": ids["local_only_ev"], "source": "im.private", "snippet": "QuicBinaryStream"}
            ],
        }

    monkeypatch.setattr(fb, "execute_recall", fake_leaky)
    rep_leak = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="mcp")
    assert rep_leak.cases[0].passed is False
    assert rep_leak.mcp_summary["local_only_leak_count"] == 1
    assert rep_leak.mcp_summary["stale_leak_count"] == 1
    assert rep_leak.mcp_summary["outbound_leak_count"] == 1
    assert rep_leak.pii_leak_count >= 2
    assert rep_leak.stale_leak_count == 1
    gates = personal_gate_failures(rep_leak)
    assert "privacy" in gates
    assert "stale_decision" in gates


def test_expected_10_channels_calendar_and_dormant_index_health_audit(tmp_path: Path) -> None:
    """Verify calendar.local is in expected 10 channels and dormant semantic/relation indexes fail loudly."""
    hub_dormant = tmp_path / "hub_dormant"
    _seed_dual_surface_hub(hub_dormant, with_indexes=False)

    # Explicitly wipe relation_entities if ingest auto-populated any, to simulate legacy dormant DB
    w_store = HubStore(hub_dormant)
    with w_store._tx(True) as conn:
        conn.execute("DELETE FROM semantic_vectors")
        conn.execute("DELETE FROM relation_entities")
        conn.execute("DELETE FROM relation_edges")
    w_store.close()

    bench_path = tmp_path / "bench_idx.json"
    bench_path.write_text(
        json.dumps(
            {
                "suite_name": "Index Health Test",
                "suite_version": "1.0.0",
                "cases": [
                    {
                        "id": "Q1",
                        "category": "prefs",
                        "project": "cobalt-engine",
                        "query": "QuicBinaryStream",
                        "must_include_all": ["QuicBinaryStream"],
                        "max_tokens": 2500,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rep_dormant = evaluate_personal_golden_set(hub_dormant, bench_path=bench_path)
    assert rep_dormant.channel_coverage["expected_channel_count"] == 10
    assert "calendar.local" in rep_dormant.channel_coverage["expected_channels"]
    assert "calendar.local" in rep_dormant.channel_coverage["agent_visible_channels"]

    ih = rep_dormant.index_health_audit
    assert ih["active_shareable_events"] == 4
    assert ih["semantic_vectors_count"] == 0
    assert ih["semantic_coverage_ratio"] == 0.0
    assert ih["semantic_index_dormant"] is True
    assert ih["relation_entities_count"] == 0
    assert ih["relations_tables_populated"] is False
    assert ih["relations_index_dormant"] is True
    assert ih["dormant_indexes"] == ["semantic_vectors", "relation_entities"]

    # Dormant indexes MUST fail loudly in release gate!
    release_failures = personal_gate_failures(rep_dormant, release=True)
    assert "dormant_semantic_index" in release_failures
    assert "dormant_relations_index" in release_failures
    assert "DORMANT" in render_personal_markdown(rep_dormant)

    # Now evaluate a hub WITH semantic vectors (2/4 shareable events = 0.5) and populated relation_entities
    hub_healthy = tmp_path / "hub_healthy"
    _seed_dual_surface_hub(hub_healthy, with_indexes=True)
    rep_healthy = evaluate_personal_golden_set(hub_healthy, bench_path=bench_path)
    ih_ok = rep_healthy.index_health_audit
    assert ih_ok["active_shareable_events"] == 4
    assert ih_ok["semantic_raw_vectors_count"] == 2
    assert ih_ok["semantic_coverage_ratio"] == 0.5
    assert ih_ok["semantic_index_dormant"] is False
    assert ih_ok["relation_entities_count"] > 0
    assert ih_ok["relations_tables_populated"] is True
    assert ih_ok["relations_index_dormant"] is False
    assert ih_ok["dormant_indexes"] == []

    release_failures_ok = personal_gate_failures(rep_healthy, release=True)
    assert "dormant_semantic_index" not in release_failures_ok
    assert "dormant_relations_index" not in release_failures_ok


def test_classify_personal_failure_uses_pack_candidates_and_debug_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _classify_personal_failure uses pack_candidates / _debug_out rather than truncated search_context."""
    hub_dir = tmp_path / "hub_attr"
    store = HubStore(hub_dir)
    now = now_ms()
    try:
        # Ingest 6 events sharing the keyword "quantum_pipeline", with gold term in #6
        gold_id = ""
        for idx in range(6):
            text = (
                "quantum_pipeline routine benchmark run " + ("detail " * 80)
                if idx < 5
                else "quantum_pipeline final root cause GOLDEN_CANDIDATE_MATCH_8899"
            )
            res = store.ingest_event(
                _mk_event(
                    f"ev_cand_{idx}",
                    source="notes.obsidian" if idx == 5 else "ai_chat",
                    project=None,
                    title=f"Quantum run {idx}",
                    text=text,
                    t_start=now - (6 - idx) * 60_000,
                ),
                write_l0=False,
                sync_md=False,
            )
            if idx == 5:
                gold_id = res["event"]["id"]

        # 1. Prove `_classify_personal_failure` inspects `debug_out["pack_candidates"]` / `debug_out["raw_matches"]`
        # even if `store.search_context` is truncated to []!
        monkeypatch.setattr(
            store,
            "search_context",
            lambda *a, **kw: {"decisions": [], "memories": [], "episodes": [], "raw_matches": []},
        )
        layer_dbg, detail_dbg = _classify_personal_failure(
            store,
            case={"id": "Q_DBG", "evidence_ids": [gold_id], "max_tokens": 1000},
            query="quantum_pipeline",
            proj=None,
            pack={"active_decisions": [], "memories": [], "raw_evidence": []},
            missing_all=["GOLDEN_CANDIDATE_MATCH_8899"],
            missing_any=[],
            forbidden_hits=[],
            over_budget=False,
            debug_out={"raw_matches": [{"id": gold_id, "title": "Quantum run 5", "snippet": "..."}]},
        )
        assert layer_dbg == "L2_budget_eviction"
        assert "in_pack_candidates_evicted_by_budget" in detail_dbg

        # 2. Prove `_classify_personal_failure` falls back to `_search_context_impl` `search_meta["pack_candidates"]`
        # (NOT truncated `search_context`) when `debug_out` is omitted!
        layer_impl, detail_impl = _classify_personal_failure(
            store,
            case={"id": "Q_IMPL", "max_tokens": 1000},
            query="quantum_pipeline",
            proj=None,
            pack={"active_decisions": [], "memories": [], "raw_evidence": []},
            missing_all=["GOLDEN_CANDIDATE_MATCH_8899"],
            missing_any=[],
            forbidden_hits=[],
            over_budget=False,
            debug_out=None,
        )
        assert layer_impl == "L2_budget_eviction"
        assert "in_pack_candidates_evicted_by_budget" in detail_impl

        # 3. Verify brief & find_related specific failure layers
        layer_brief, _ = _classify_personal_failure(
            store,
            case={"id": "Q_BR", "scope": "brief", "max_tokens": 200},
            query="",
            proj=None,
            pack={"items": [], "truncated": True},
            missing_all=["Meeting"],
            missing_any=[],
            forbidden_hits=[],
            over_budget=False,
            case_type="brief",
            wire_tokens=180,
        )
        assert layer_brief == "L2_budget_eviction"

        with store._tx(True) as conn:
            conn.execute("DELETE FROM relation_entities")
        layer_rel, _ = _classify_personal_failure(
            store,
            case={"id": "Q_REL", "tool": "find_related"},
            query="",
            proj="cobalt-engine",
            pack={"items": []},
            missing_all=["COB-420"],
            missing_any=[],
            forbidden_hits=[],
            over_budget=False,
            case_type="find_related",
        )
        assert layer_rel == "L1_relations_index_empty"
    finally:
        store.close()


def test_ci_workflow_enforces_shift_left_wheel_import_and_bench_v2_gates() -> None:
    """Verify `.github/workflows/ci.yml` parses cleanly and gates PRs on import AST + bench-v2 --strict-gates."""
    ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
    assert ci_path.is_file()
    ci_yaml = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    assert isinstance(ci_yaml, dict)
    assert ci_yaml.get("permissions") == {"contents": "read"}

    py_job = ci_yaml["jobs"]["python-and-guards"]
    steps = py_job["steps"]
    run_cmds = [str(s.get("run") or "") for s in steps]

    sync_idx = next(i for i, cmd in enumerate(run_cmds) if "uv sync --frozen --extra dev" in cmd)
    import_gate_idx = next(
        (i for i, cmd in enumerate(run_cmds) if "uv run python scripts/check_wheel_runtime_imports.py" in cmd),
        None,
    )
    bench_v2_idx = next(
        (i for i, cmd in enumerate(run_cmds) if "uv run raw-memory-eval bench-v2 --strict-gates" in cmd),
        None,
    )
    pytest_idx = next(i for i, cmd in enumerate(run_cmds) if "uv run pytest -q" in cmd)

    assert import_gate_idx is not None, "Missing Shift-Left wheel runtime import AST gate in ci.yml"
    assert bench_v2_idx is not None, "Missing Shift-Left RawMemory-Bench v2 --strict-gates step in ci.yml"
    assert sync_idx < import_gate_idx < pytest_idx
    assert sync_idx < bench_v2_idx < pytest_idx

    # Confirm the static AST gate script itself runs cleanly right now with 0 violations
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check_wheel_runtime_imports.py"), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    parsed = json.loads(proc.stdout)
    assert parsed["ok"] is True
    assert parsed["violations"] == []
