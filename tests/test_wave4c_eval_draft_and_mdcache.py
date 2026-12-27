"""Wave 4C-3 regression & adversarial tests for P1-2 (Eval Draft Guard) and P1-3b (Markdown Scan Cache).

Covers:
  1. P1-2 Fail-Closed Unauthored Draft Guard in `evaluate_personal_golden_set`:
     - Raw `scaffold_status="draft_ready"` v2 scaffolds fail closed (`passed=False`,
       `unauthored_draft=True`, `failure_layer="unauthored_draft_case"`, never downgraded to
       `advisory_warmup`, never inflating `lexical_overlap_audit` pass counts).
     - Both dev (`release=False`) and release (`release=True`) `personal_gate_failures` include
       `"unauthored_draft"` whenever `unauthored_draft_cases > 0`.
     - Bypass attempts (empty/whitespace query with empty/whitespace assertions, `needs_channel_data`,
       `draft_ready` even with partially filled fields, `inactive_channel` on an active channel)
       all fail closed.
     - Legitimate authored empty-query cases (`what was I doing`, `scope="brief"`, `tool="find_related"`,
       `expected_sources`/`expected_tool_calls`, `scaffold_status="authored"`) and inactive
       `optional_channel` cases are NEVER falsely flagged.
  2. P1-3b Thread-Safe Directory/Manifest Mtime/Ctime/Size/Inode Cache in `MarkdownMemoryStore`:
     - Warm `list_cards()`, `get_card(rel_path)`, `get_card(id)`, and `execute_recall()` hit cache
       across fresh `MarkdownMemoryStore` instances with `0` YAML parses and `0` card file reads.
     - Defensive shallow copies protect cached `MarkdownCard` objects against caller mutations
       (`title`, `tags`, `evidence_ids`).
     - Immediate invalidation on same-size in-place file edits, even with `os.utime()` pinning
       identical `st_mtime_ns`, `st_size`, and `st_ino` (caught via `st_ctime_ns`).
     - Immediate invalidation on external add/delete/rename, manifest-only edits, corrupt/symlinked
       manifest or card files, post-init root symlink swap, and all `MarkdownMemoryStore` write APIs.
     - Thread-safety under concurrent reader/writer stress.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from context_eval import frozen_bench as fb
from context_eval.frozen_bench import (
    PersonalBenchmarkReport,
    PersonalCaseResult,
    evaluate_personal_golden_set,
    personal_aggregate,
    personal_gate_failures,
    render_personal_markdown,
    scaffold_personal_bench_v2,
)
from context_hub import md_memory as mm
from context_hub.mcp_server import execute_recall
from context_hub.md_memory import (
    MAX_MARKDOWN_CARD_BYTES,
    MarkdownMemoryStore,
    _invalidate_root_scan_cache,
    migrate_sqlite_to_markdown_memory,
)
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


def _mk_event(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "wave4c-proj",
    title: str = "",
    text: str = "",
    t_start: int | None = None,
    privacy: str = "shareable",
    locator: str | None = None,
) -> RawEventIn:
    ts = t_start if t_start is not None else now_ms()
    return RawEventIn.model_validate(
        {
            "id": ev_id,
            "source": source,
            "kind": kind,
            "t_start": ts,
            "t_end": ts,
            "actor": actor,
            "project": project,
            "content": {"title": title or ev_id, "text": text},
            "provenance": {
                "connector": f"w4c-{source}",
                "source_id": ev_id,
                "locator": locator or f"w4c://{source}/{ev_id}",
            },
            "context": {},
            "privacy": {"tier": privacy},
        }
    )


def _seed_eval_hub(hub_dir: Path) -> dict[str, str]:
    store = HubStore(hub_dir)
    now = now_ms()
    ids: dict[str, str] = {}
    try:
        ev1 = store.ingest_event(
            _mk_event(
                "ev_01W4C00000000000000000001",
                source="ai_chat",
                project="wave4c-proj",
                title="Wave 4C WAL Guardrail Discussion",
                text="We finalized QuartzCacheEngine for zero-parse Markdown recall and fail-closed eval drafts.",
                t_start=now - 600_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["chat"] = ev1["event"]["id"]

        ev2 = store.ingest_event(
            _mk_event(
                "ev_01W4C00000000000000000002",
                source="notes.obsidian",
                kind="note",
                project="wave4c-proj",
                title="QuartzCacheEngine Spec",
                text="QuartzCacheEngine validates manifest and file inode/mtime/ctime/size signatures for W4C-901.",
                t_start=now - 500_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["obs"] = ev2["event"]["id"]

        ev3 = store.ingest_event(
            _mk_event(
                "ev_01W4C00000000000000000003",
                source="dev.github",
                kind="pr",
                project="wave4c-proj",
                title="PR #404 W4C-901 QuartzCacheEngine",
                text="Implements W4C-901 QuartzCacheEngine mtime cache and draft guard across eval harness.",
                t_start=now - 400_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["gh"] = ev3["event"]["id"]

        ev4 = store.ingest_event(
            _mk_event(
                "ev_01W4C00000000000000000004",
                source="calendar.local",
                kind="calendar_event",
                project="wave4c-proj",
                title="Wave 4C Architecture Signoff Meeting",
                text="Review QuartzCacheEngine benchmarks and sign off release criteria.",
                t_start=now + 3_600_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["cal"] = ev4["event"]["id"]

        # Seed active Markdown memory store alongside HubStore
        ms = MarkdownMemoryStore(hub_dir / "memory")
        ms.upsert_card(
            card_id="user_profile",
            rel_path="user/profile.md",
            title="User Profile",
            body="Prefers deterministic local-first benchmarks and zero-copy cache safety.",
            kind="user_profile",
            scope="global",
            evidence_ids=[ids["chat"]],
            reindex=False,
        )
        ms.upsert_project_readme(
            project="wave4c-proj",
            display_name="Wave 4C Project",
            summary="QuartzCacheEngine and fail-closed Personal Golden Set v2 verification.",
            decisions=["Fail closed on unauthored draft benchmark slots."],
            evidence_ids=[ids["chat"], ids["obs"]],
            reindex=False,
        )
        ms.upsert_card(
            card_id="mem_w4c_cache_rule",
            title="QuartzCacheEngine Cache Rule",
            body="Always validate manifest and file mtime/ctime/size/inode before reusing parsed Markdown cards.",
            kind="workflow",
            scope="global",
            tags=["cache", "markdown"],
            evidence_ids=[ids["obs"]],
            reindex=True,
        )
    finally:
        store.close()
    return ids


def _write_suite(path: Path, cases: list[dict[str, Any]], *, version: str = "2.0.0") -> Path:
    path.write_text(
        json.dumps(
            {
                "suite_name": "Wave 4C Eval Draft Test",
                "suite_version": version,
                "cases": cases,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# P1-2: Fail-Closed Unauthored Draft Guard in `evaluate_personal_golden_set`
# ---------------------------------------------------------------------------
def test_p1_2_unauthored_v2_scaffold_fails_closed_across_surfaces_and_gates(tmp_path: Path) -> None:
    """Raw scaffolded `personal_bench_v2` draft slots must NEVER vacuously pass or inflate audits."""
    hub_dir = tmp_path / "hub_scaffold"
    _seed_eval_hub(hub_dir)

    scaffold_path = tmp_path / "personal_bench_v2_draft.json"
    scaffold_personal_bench_v2(hub_dir, out_path=scaffold_path)

    rep = evaluate_personal_golden_set(hub_dir, bench_path=scaffold_path, surface="both")

    # Active scaffold slots (non-inactive-channel) are all unauthored drafts and MUST fail closed!
    assert rep.total_cases > 0
    assert rep.passed_cases == 0
    assert rep.overall_pass_rate == 0.0
    assert rep.unauthored_draft_cases == rep.total_cases
    assert rep.advisory_warmup_cases == 0
    assert rep.failure_layer_counts.get("unauthored_draft_case") == rep.total_cases

    # Empty-query draft slots must NEVER count as checked/passed in lexical_overlap_audit!
    assert rep.lexical_overlap_audit["checked_cases"] == 0
    assert rep.lexical_overlap_audit["passed_cases"] == 0

    active_rows = [c for c in rep.cases if not c.skipped_inactive]
    assert active_rows
    for row in active_rows:
        assert row.passed is False
        assert row.status == "failed"
        assert row.unauthored_draft is True
        assert row.advisory_warmup is False
        assert row.failure_layer == "unauthored_draft_case"
        assert "unauthored_draft_case" in row.failure_detail

    # Optional inactive email slots remain skipped_inactive (not counted as unauthored drafts).
    skipped_rows = [c for c in rep.cases if c.skipped_inactive]
    assert len(skipped_rows) == rep.skipped_inactive_cases
    assert all(not r.unauthored_draft for r in skipped_rows)

    # Both dev and release gates MUST fail with "unauthored_draft"!
    dev_gates = personal_gate_failures(rep, release=False)
    rel_gates = personal_gate_failures(rep, release=True)
    assert "unauthored_draft" in dev_gates
    assert "unauthored_draft" in rel_gates

    # Aggregate preserves unauthored_draft_cases and failure_layer_counts["unauthored_draft_case"]
    agg = personal_aggregate(rep)
    assert agg["unauthored_draft_cases"] == rep.unauthored_draft_cases
    assert agg["failure_layer_counts"]["unauthored_draft_case"] == rep.total_cases
    assert "other" not in agg["failure_layer_counts"]
    assert agg["surface_reports"]["pack"]["unauthored_draft_cases"] == rep.total_cases // 2
    assert agg["surface_reports"]["mcp"]["unauthored_draft_cases"] == rep.total_cases // 2

    md = render_personal_markdown(rep)
    assert "Unauthored Drafts" in md


def test_p1_2_unauthored_draft_adversarial_bypass_variants_fail_closed(tmp_path: Path) -> None:
    """Draft markers, empty/whitespace queries with empty assertions, and mixed suites all fail closed."""
    hub_dir = tmp_path / "hub_bypass"
    ids = _seed_eval_hub(hub_dir)

    cases = [
        # 1. Legitimate passing authored case (control)
        {
            "id": "AUTH-OK",
            "category": "core_ai_chat",
            "eval_tier": "core",
            "project": "wave4c-proj",
            "channels": ["ai_chat"],
            "query": "QuartzCacheEngine fail-closed eval drafts",
            "must_include_all": ["QuartzCacheEngine"],
            "max_tokens": 1200,
        },
        # 2. Still marked `scaffold_status="draft_ready"` even though query + assertions were filled
        {
            "id": "DRAFT-STATUS-LEFT",
            "category": "core_ai_chat",
            "eval_tier": "core",
            "project": "wave4c-proj",
            "channels": ["ai_chat"],
            "query": "QuartzCacheEngine",
            "must_include_all": ["QuartzCacheEngine"],
            "scaffold_status": "draft_ready",
            "max_tokens": 1200,
        },
        # 3. `scaffold_status="needs_channel_data"`
        {
            "id": "DRAFT-NEEDS-DATA",
            "category": "core_ai_chat",
            "eval_tier": "core",
            "channels": ["ai_chat"],
            "query": "",
            "scaffold_status": "needs_channel_data",
            "max_tokens": 1200,
        },
        # 4. Stripped `scaffold_status`, whitespace-only query, whitespace-only assertions,
        #    plus `lexical_overlap_max=0` and `requires_semantic_coverage=0.95` (must NOT become warmup!)
        {
            "id": "EMPTY-WS-BYPASS",
            "category": "semantic_paraphrase",
            "eval_tier": "semantic_paraphrase",
            "channels": ["notes.obsidian"],
            "evidence_ids": [ids["obs"]],
            "query": "   \t\n ",
            "must_include_all": ["  "],
            "must_include_any": [""],
            "must_not_include": ["   "],
            "lexical_overlap_max": 0,
            "requires_semantic_coverage": 0.95,
            "max_tokens": 1200,
        },
        # 5. Stripped `scaffold_status` on `find_related` with empty query & no substantive assertions
        {
            "id": "EMPTY-RELATED-DRAFT",
            "category": "cross_channel_anchor",
            "eval_tier": "cross_channel",
            "tool": "find_related",
            "item_id": ids["obs"],
            "include_timeline": True,
            "min_distinct_sources": 2,
            "query": "",
            "must_include_all": [],
            "must_include_any": [],
            "must_not_include": [],
            "max_tokens": 1600,
        },
        # 6. `scaffold_status="inactive_channel"` when channel is ACTUALLY active (no skip)
        {
            "id": "ACTIVE-INACTIVE-MARKER",
            "category": "core_ai_chat",
            "eval_tier": "core",
            "optional_channel": "ai_chat",
            "channels": ["ai_chat"],
            "query": "",
            "scaffold_status": "inactive_channel",
            "max_tokens": 1200,
        },
    ]
    bench_path = _write_suite(tmp_path / "bench_bypass.json", cases)
    rep = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")

    by_id = {c.case_id: c for c in rep.cases}
    assert by_id["AUTH-OK"].passed is True
    assert by_id["AUTH-OK"].unauthored_draft is False

    for draft_id in (
        "DRAFT-STATUS-LEFT",
        "DRAFT-NEEDS-DATA",
        "EMPTY-WS-BYPASS",
        "EMPTY-RELATED-DRAFT",
        "ACTIVE-INACTIVE-MARKER",
    ):
        row = by_id[draft_id]
        assert row.passed is False, draft_id
        assert row.status == "failed", draft_id
        assert row.unauthored_draft is True, draft_id
        assert row.advisory_warmup is False, draft_id
        assert row.failure_layer == "unauthored_draft_case", draft_id

    assert rep.passed_cases == 1
    assert rep.unauthored_draft_cases == 5
    assert rep.lexical_overlap_audit["checked_cases"] == 0
    assert rep.lexical_overlap_audit["passed_cases"] == 0
    assert "unauthored_draft" in personal_gate_failures(rep, release=False)
    assert "unauthored_draft" in personal_gate_failures(rep, release=True)


def test_p1_2_authored_empty_query_recent_brief_and_related_never_falsely_flagged(
    tmp_path: Path,
) -> None:
    """Intentional `query=""` cases WITH substantive assertions must pass normally (`unauthored_draft_cases == 0`)."""
    hub_dir = tmp_path / "hub_legit_empty"
    _seed_eval_hub(hub_dir)

    cases = [
        # 1. Intentional empty-query "what was I doing" recall with substantive assertions
        {
            "id": "WWID-EMPTY-Q",
            "category": "recent_activity",
            "eval_tier": "core",
            "project": "wave4c-proj",
            "channels": ["ai_chat"],
            "query": "",
            "must_include_any": ["QuartzCacheEngine", "Wave 4C"],
            "must_not_include": ["SHOULD_NEVER_APPEAR_W4C"],
            "max_tokens": 1600,
        },
        # 2. Schedule brief with no query + `must_include_all`
        {
            "id": "BRIEF-EMPTY-Q",
            "category": "schedule_brief",
            "eval_tier": "temporal",
            "scope": "brief",
            "project": "wave4c-proj",
            "channels": ["calendar.local"],
            "query": "",
            "must_include_all": ["Wave 4C Architecture Signoff Meeting"],
            "max_tokens": 1200,
        },
        # 3. Cross-channel `find_related` with no query + `work_item` + `must_include_all`
        {
            "id": "RELATED-EMPTY-Q",
            "category": "cross_channel_relations",
            "eval_tier": "cross_channel",
            "tool": "find_related",
            "project": "wave4c-proj",
            "work_item": "W4C-901",
            "include_timeline": True,
            "channels": ["dev.github", "notes.obsidian"],
            "min_distinct_sources": 2,
            "must_include_all": ["W4C-901"],
            "max_tokens": 2000,
        },
        # 4. Explicit `scaffold_status="authored"` with query + assertions
        {
            "id": "AUTHORED-EXPLICIT",
            "category": "core_obsidian",
            "eval_tier": "core",
            "project": "wave4c-proj",
            "channels": ["notes.obsidian"],
            "query": "QuartzCacheEngine Spec",
            "must_include_all": ["QuartzCacheEngine"],
            "scaffold_status": "authored",
            "max_tokens": 1200,
        },
        # 5. Inactive optional channel stays skipped_inactive, NOT unauthored_draft
        {
            "id": "OPT-EMAIL-SKIP",
            "category": "channel_email",
            "eval_tier": "core",
            "optional_channel": "email",
            "channels": ["email"],
            "query": "",
            "scaffold_status": "inactive_channel",
            "max_tokens": 1200,
        },
    ]
    bench_path = _write_suite(tmp_path / "bench_legit.json", cases)
    rep = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")

    assert rep.unauthored_draft_cases == 0
    assert rep.skipped_inactive_cases == 2  # 1 per surface
    assert rep.total_cases == 8  # 4 active cases x 2 surfaces
    assert rep.passed_cases == 8, [c.model_dump() for c in rep.cases if not c.passed and not c.skipped_inactive]
    assert personal_gate_failures(rep, release=False, min_pass_rate=1.0) == []

    # Direct unit verification of `_detect_unauthored_draft_reason` on `expected_sources` / `expected_tool_calls`
    assert fb._detect_unauthored_draft_reason({"query": "", "expected_sources": ["calendar.local"]}) is None
    assert fb._detect_unauthored_draft_reason({"query": "", "expected_tool_calls": ["recall_memory"]}) is None
    assert fb._detect_unauthored_draft_reason({"query": ""}) is not None


def test_p1_2_gate_failures_defensive_check_on_synthetic_report() -> None:
    """`personal_gate_failures` appends `unauthored_draft` even on synthetic report objects."""
    base_case = PersonalCaseResult(
        case_id="D1",
        category="core",
        query="",
        status="failed",
        passed=False,
        unauthored_draft=True,
        failure_layer="unauthored_draft_case",
        failure_detail="unauthored_draft_case: scaffold_status=draft_ready",
    )
    rep = PersonalBenchmarkReport(
        suite_name="Synthetic",
        suite_version="2.0.0-draft",
        bench_path="/tmp/fake.json",
        data_dir="/tmp/fake",
        engine_label="test",
        evaluated_at_ms=now_ms(),
        total_cases=1,
        passed_cases=0,
        overall_pass_rate=0.0,
        unauthored_draft_cases=1,
        pii_leak_count=0,
        stale_leak_count=0,
        avg_tokens=0.0,
        avg_cacheable_prefix_ratio=0.0,
        p50_latency_ms=0.0,
        p95_latency_ms=0.0,
        cases=[base_case],
    )
    assert "unauthored_draft" in personal_gate_failures(rep, release=False)
    assert "unauthored_draft" in personal_gate_failures(rep, release=True)


# ---------------------------------------------------------------------------
# P1-3b: MarkdownMemoryStore Directory/Manifest Cache & execute_recall Warm Path
# ---------------------------------------------------------------------------
def test_p1_3b_scan_cache_zero_yaml_parses_across_instances_and_defensive_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm `list_cards()` & `get_card()` across fresh store instances run 0 YAML parses and isolate mutations."""
    mem_dir = tmp_path / "memory"
    ms = MarkdownMemoryStore(mem_dir)
    prof = ms.upsert_card(
        card_id="user_profile",
        rel_path="user/profile.md",
        title="User Profile",
        body="Prefers local-first Markdown memory.",
        kind="user_profile",
        tags=["core"],
        evidence_ids=["ev_01W4C00000000000000000010"],
        reindex=False,
    )
    c1 = ms.upsert_card(
        card_id="mem_w4c_1",
        title="Cache Invariant One",
        body="Stat-based invalidation prevents stale reads.",
        kind="workflow",
        tags=["perf", "cache"],
        evidence_ids=["ev_01W4C00000000000000000011"],
        reindex=False,
    )
    ms.upsert_project_readme(
        project="quartz",
        display_name="Quartz",
        summary="Fast cached memory store.",
        evidence_ids=["ev_01W4C00000000000000000012"],
        reindex=True,
    )

    _invalidate_root_scan_cache(mem_dir.resolve())

    yaml_calls = 0
    read_calls = 0
    orig_yaml = yaml.safe_load
    orig_read = mm.read_regular_text_bounded

    def _counting_yaml(*args: Any, **kwargs: Any) -> Any:
        nonlocal yaml_calls
        yaml_calls += 1
        return orig_yaml(*args, **kwargs)

    def _counting_read(*args: Any, **kwargs: Any) -> str:
        nonlocal read_calls
        read_calls += 1
        return orig_read(*args, **kwargs)

    monkeypatch.setattr(yaml, "safe_load", _counting_yaml)
    monkeypatch.setattr(mm, "read_regular_text_bounded", _counting_read)

    # 1. Cold scan populates cache (3 cards + 1 manifest read)
    cold_cards = ms.list_cards()
    assert len(cold_cards) == 3
    assert yaml_calls == 3
    assert read_calls == 4  # 1 manifest + 3 card files

    # 2. Warm scan on a BRAND NEW MarkdownMemoryStore instance: 0 YAML parses, 0 file reads!
    yaml_calls = 0
    read_calls = 0
    ms_fresh = MarkdownMemoryStore(mem_dir)
    warm_cards = ms_fresh.list_cards()
    assert [(c.id, c.rel_path, c.sha256) for c in warm_cards] == [
        (c.id, c.rel_path, c.sha256) for c in cold_cards
    ]
    assert yaml_calls == 0
    assert read_calls == 0

    # 3. Warm get_card(rel_path) reuses cached active scan: 0 YAML parses, 0 file reads!
    got_prof = ms_fresh.get_card("user/profile.md")
    assert got_prof is not None and got_prof.id == prof.id
    assert yaml_calls == 0
    assert read_calls == 0

    # 4. Warm get_card(card_id): 1st include_archived=True scan populates archive cache, 2nd is 0 parses!
    got_c1 = ms_fresh.get_card(c1.id)
    assert got_c1 is not None and got_c1.id == c1.id
    yaml_calls = 0
    read_calls = 0
    got_c1_warm = MarkdownMemoryStore(mem_dir).get_card(c1.id)
    assert got_c1_warm is not None and got_c1_warm.id == c1.id
    assert yaml_calls == 0
    assert read_calls == 0

    # 5. Defensive copies: mutating returned cards must NEVER corrupt cache!
    warm_cards[0].title = "CORRUPTED_TITLE"
    warm_cards[0].tags.append("POISON_TAG")
    warm_cards[0].evidence_ids.clear()
    got_prof.title = "CORRUPTED_PROFILE"
    got_prof.tags.append("POISON_PROFILE_TAG")
    got_prof.evidence_ids.append("ev_poison")

    clean_cards = MarkdownMemoryStore(mem_dir).list_cards()
    assert all(c.title != "CORRUPTED_TITLE" for c in clean_cards)
    assert all("POISON_TAG" not in c.tags for c in clean_cards)
    clean_prof = MarkdownMemoryStore(mem_dir).get_card("user/profile.md")
    assert clean_prof is not None
    assert clean_prof.title == "User Profile"
    assert clean_prof.tags == ["core"]
    assert clean_prof.evidence_ids == ["ev_01W4C00000000000000000010"]


def test_p1_3b_cache_invalidates_on_same_size_inplace_edit_and_utime_pinning(tmp_path: Path) -> None:
    """Same-size in-place edits — even when `os.utime()` pins `mtime_ns` — MUST immediately invalidate."""
    mem_dir = tmp_path / "memory_inplace"
    ms = MarkdownMemoryStore(mem_dir)
    card = ms.upsert_card(
        card_id="mem_inplace_1",
        rel_path="user/inplace_card.md",
        title="In-Place Test",
        body="Marker payload: VALUE_1111",
        kind="fact",
        reindex=True,
    )
    target = mem_dir / card.rel_path

    # Warm both scan cache and single-card cache
    assert any("VALUE_1111" in c.body for c in ms.list_cards())
    got_1 = ms.get_card(card.rel_path)
    assert got_1 is not None and "VALUE_1111" in got_1.body

    orig_bytes = target.read_bytes()
    orig_st = target.stat()

    # 1. Exact same-size, same-inode in-place overwrite
    v2_bytes = orig_bytes.replace(b"VALUE_1111", b"VALUE_2222")
    assert len(v2_bytes) == len(orig_bytes)
    with open(target, "r+b") as fh:
        fh.seek(0)
        fh.write(v2_bytes)
        fh.flush()
    st_v2 = target.stat()
    assert st_v2.st_size == orig_st.st_size
    assert st_v2.st_ino == orig_st.st_ino

    assert any("VALUE_2222" in c.body for c in ms.list_cards())
    got_2 = ms.get_card(card.rel_path)
    assert got_2 is not None and "VALUE_2222" in got_2.body

    # 2. Adversarial same-size, same-inode overwrite WITH `os.utime` pinning exact old `st_mtime_ns`!
    st_before_v3 = target.stat()
    v3_bytes = v2_bytes.replace(b"VALUE_2222", b"VALUE_3333")
    assert len(v3_bytes) == len(v2_bytes)
    with open(target, "r+b") as fh:
        fh.seek(0)
        fh.write(v3_bytes)
        fh.flush()
    os.utime(target, ns=(st_before_v3.st_atime_ns, st_before_v3.st_mtime_ns))
    st_v3 = target.stat()
    assert st_v3.st_size == st_before_v3.st_size
    assert st_v3.st_ino == st_before_v3.st_ino
    assert st_v3.st_mtime_ns == st_before_v3.st_mtime_ns

    assert any("VALUE_3333" in c.body for c in ms.list_cards())
    got_3 = ms.get_card(card.rel_path)
    assert got_3 is not None and "VALUE_3333" in got_3.body


def test_p1_3b_cache_invalidates_on_external_mutations_manifest_edits_and_security_traps(
    tmp_path: Path,
) -> None:
    """External add/delete/rename, manifest-only edits, corrupt/symlinked files, and root swap never serve stale cache."""
    mem_dir = tmp_path / "memory_ext"
    ms = MarkdownMemoryStore(mem_dir)
    c1 = ms.upsert_card(
        card_id="mem_ext_1",
        rel_path="user/ext_one.md",
        title="External One",
        body="Original body one.",
        kind="fact",
        evidence_ids=["ev_01W4C00000000000000000021"],
        reindex=True,
    )
    assert [c.id for c in ms.list_cards()] == [c1.id]

    # 1. External file add
    ext_new = mem_dir / "user" / "external_added.md"
    ext_new.write_text("# Externally Added\n\nAdded directly on disk.\n", encoding="utf-8")
    assert len(ms.list_cards()) == 2

    # 2. External file rename
    ext_renamed = mem_dir / "user" / "external_renamed.md"
    ext_new.rename(ext_renamed)
    rels = {c.rel_path for c in ms.list_cards()}
    assert "user/external_renamed.md" in rels
    assert "user/external_added.md" not in rels

    # 3. External file delete
    ext_renamed.unlink()
    assert [c.rel_path for c in ms.list_cards()] == ["user/ext_one.md"]

    # 4. Manifest-only external edit (adds evidence_id without touching .md card file)
    man_path = ms.manifest_path
    man_data = json.loads(man_path.read_text(encoding="utf-8"))
    man_data["entries"]["user/ext_one.md"]["evidence_ids"] = [
        "ev_01W4C00000000000000000021",
        "ev_01W4C00000000000000000022",
    ]
    man_path.write_text(json.dumps(man_data), encoding="utf-8")
    # A manifest-only change breaks the portable card's evidence binding.
    # Both cached list and single-card access must invalidate the old receipt.
    assert ms.list_cards() == []
    got_refreshed = ms.get_card("user/ext_one.md")
    assert got_refreshed is not None and got_refreshed.binding_missing
    assert got_refreshed.to_dict()["evidence_ids"] == []
    man_data["entries"]["user/ext_one.md"]["evidence_ids"].pop()
    man_path.write_text(json.dumps(man_data), encoding="utf-8")
    assert ms.list_cards()[0].evidence_ids == ["ev_01W4C00000000000000000021"]

    # 5. External replacement of a cached card with an oversized file skips it safely
    huge = mem_dir / "user" / "ext_one.md"
    saved_card_bytes = huge.read_bytes()
    huge.write_bytes(b"# Huge\n\n" + (b"A" * (MAX_MARKDOWN_CARD_BYTES + 64)))
    assert ms.list_cards() == []
    with pytest.raises(ValueError):
        ms.get_card("user/ext_one.md")
    huge.write_bytes(saved_card_bytes)
    assert len(ms.list_cards()) == 1

    # 6. Corrupt manifest after warm cache fails closed instead of serving stale cache
    saved_manifest = man_path.read_bytes()
    man_path.write_text("{corrupt json!!!", encoding="utf-8")
    with pytest.raises(ValueError, match="Corrupt memory manifest"):
        ms.list_cards()
    man_path.write_bytes(saved_manifest)
    assert len(ms.list_cards()) == 1

    # 7. Symlinked manifest fails closed
    outside_man = tmp_path / "outside_manifest.json"
    outside_man.write_bytes(saved_manifest)
    man_path.unlink()
    man_path.symlink_to(outside_man)
    with pytest.raises(ValueError, match="Symlinked memory manifest"):
        ms.list_cards()
    with pytest.raises(ValueError, match="Symlinked memory manifest"):
        ms.get_card("user/ext_one.md")
    man_path.unlink()
    man_path.write_bytes(saved_manifest)

    # 8. Post-init root swapped to symlink fails closed (never serves stale cache)
    other_dir = tmp_path / "other_memory"
    other_dir.mkdir()
    backup_mem = tmp_path / "memory_ext_real"
    mem_dir.rename(backup_mem)
    mem_dir.symlink_to(other_dir)
    try:
        with pytest.raises(ValueError):
            ms.get_card("user/ext_one.md")
    finally:
        mem_dir.unlink()
        backup_mem.rename(mem_dir)


def test_p1_3b_all_store_write_methods_and_migration_invalidate_cache(tmp_path: Path) -> None:
    """Every MarkdownMemoryStore mutating method and `migrate_sqlite_to_markdown_memory` invalidates cache."""
    mem_dir = tmp_path / "memory_writes"
    ms = MarkdownMemoryStore(mem_dir)

    c1 = ms.upsert_card(
        card_id="mem_w1",
        title="Card One",
        body="Body one.",
        kind="fact",
        evidence_ids=["ev_01W4C00000000000000000031"],
        reindex=True,
    )
    assert {c.id for c in ms.list_cards()} == {"mem_w1"}

    # upsert_project_readme
    ms.upsert_project_readme(
        project="alpha",
        display_name="Alpha",
        summary="Alpha summary",
        evidence_ids=["ev_01W4C00000000000000000032"],
        reindex=True,
    )
    assert {c.id for c in ms.list_cards()} == {"mem_w1", "proj_alpha"}

    # archive_card
    ms.archive_card(c1.id, reason="Archived in test")
    assert {c.id for c in ms.list_cards()} == {"proj_alpha"}
    assert any(c.id == "mem_w1" and c.status == "archived" for c in ms.list_cards(include_archived=True))

    # retract_card
    c2 = ms.upsert_card(
        card_id="mem_w2",
        title="Card Two",
        body="Body two.",
        kind="fact",
        evidence_ids=["ev_01W4C00000000000000000033"],
        reindex=True,
    )
    assert "mem_w2" in {c.id for c in ms.list_cards()}
    ms.retract_card(c2.id, reason="Retracted in test")
    assert "mem_w2" not in {c.id for c in ms.list_cards()}

    # withdraw_evidence
    ms.upsert_card(
        card_id="mem_w3",
        title="Card Three",
        body="Body three.",
        kind="fact",
        evidence_ids=["ev_01W4C00000000000000000034"],
        reindex=True,
    )
    assert "mem_w3" in {c.id for c in ms.list_cards()}
    ms.withdraw_evidence({"ev_01W4C00000000000000000034"})
    assert "mem_w3" not in {c.id for c in ms.list_cards()}

    # delete_card
    c4 = ms.upsert_card(
        card_id="mem_w4",
        title="Card Four",
        body="Body four.",
        kind="fact",
        reindex=True,
    )
    assert "mem_w4" in {c.id for c in ms.list_cards()}
    assert ms.delete_card(c4.id) is True
    assert "mem_w4" not in {c.id for c in ms.list_cards(include_archived=True)}

    # migrate_sqlite_to_markdown_memory(force=True) swaps directory and invalidates cache
    hub_dir = tmp_path / "hub_mig"
    _seed_eval_hub(hub_dir)
    store = HubStore(hub_dir)
    try:
        ms_hub = MarkdownMemoryStore(hub_dir / "memory")
        before_ids = {c.id for c in ms_hub.list_cards()}
        assert "mem_w4c_cache_rule" in before_ids
        with pytest.raises(FileExistsError, match="Markdown already owns"):
            migrate_sqlite_to_markdown_memory(store, force=True)
        assert {c.id for c in ms_hub.list_cards()} == before_ids

        # Only verified independent exports can be replaced by force.
        export = tmp_path / "independent-export"
        legacy = HubStore(tmp_path / "legacy-hub")
        try:
            migrate_sqlite_to_markdown_memory(legacy, output_dir=export)
            ms_export = MarkdownMemoryStore(export)
            ms_export.upsert_card(card_id="mem_export", title="Export only", body="Extra", kind="fact")
            assert "mem_export" in {c.id for c in ms_export.list_cards()}
            migrate_sqlite_to_markdown_memory(legacy, output_dir=export, force=True)
            assert "mem_export" not in {c.id for c in ms_export.list_cards()}
        finally:
            legacy.close()
    finally:
        store.close()


def test_p1_3b_scan_cache_thread_safety_under_concurrent_reads_and_writes(tmp_path: Path) -> None:
    """Concurrent readers and writers on the same MarkdownMemoryStore never raise or return torn cards."""
    mem_dir = tmp_path / "memory_threads"
    ms = MarkdownMemoryStore(mem_dir)
    for i in range(6):
        ms.upsert_card(
            card_id=f"mem_t_{i}",
            title=f"Thread Card {i}",
            body=f"Thread card initial body {i}.",
            kind="fact",
            reindex=False,
        )
    ms.reindex_toc()

    errors: list[BaseException] = []
    stop_flag = threading.Event()

    def _reader() -> None:
        local_ms = MarkdownMemoryStore(mem_dir)
        while not stop_flag.is_set():
            try:
                cards = local_ms.list_cards()
                for c in cards:
                    assert c.id and c.title and c.rel_path.endswith(".md")
                _ = local_ms.get_card("mem_t_0")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
                return

    def _writer() -> None:
        local_ms = MarkdownMemoryStore(mem_dir)
        try:
            for round_idx in range(12):
                local_ms.upsert_card(
                    card_id="mem_t_0",
                    title="Thread Card 0",
                    body=f"Updated body revision {round_idx}.",
                    kind="fact",
                    reindex=False,
                )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            stop_flag.set()

    readers = [threading.Thread(target=_reader) for _ in range(4)]
    writer = threading.Thread(target=_writer)
    for t in readers:
        t.start()
    writer.start()
    writer.join()
    for t in readers:
        t.join()

    assert not errors
    final_card = MarkdownMemoryStore(mem_dir).get_card("mem_t_0")
    assert final_card is not None
    assert "Updated body revision 11." in final_card.body


def test_p1_3b_execute_recall_single_list_cards_and_warm_zero_md_yaml_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`execute_recall` calls `list_cards()` strictly once per recall (even cold) and runs 0 warm YAML parses."""
    hub_dir = tmp_path / "hub_recall"
    _seed_eval_hub(hub_dir)
    _invalidate_root_scan_cache((hub_dir / "memory").resolve())

    parse_calls = 0
    list_calls = 0
    scan_calls = 0
    orig_parse = mm._parse_markdown_document
    orig_list = MarkdownMemoryStore.list_cards
    orig_scan = MarkdownMemoryStore._scan_all_cards

    def _counting_parse(*args: Any, **kwargs: Any) -> Any:
        nonlocal parse_calls
        parse_calls += 1
        return orig_parse(*args, **kwargs)

    def _counting_list(self: MarkdownMemoryStore, *args: Any, **kwargs: Any) -> Any:
        nonlocal list_calls
        list_calls += 1
        return orig_list(self, *args, **kwargs)

    def _counting_scan(self: MarkdownMemoryStore, *args: Any, **kwargs: Any) -> Any:
        nonlocal scan_calls
        scan_calls += 1
        return orig_scan(self, *args, **kwargs)

    monkeypatch.setattr(mm, "_parse_markdown_document", _counting_parse)
    monkeypatch.setattr(MarkdownMemoryStore, "list_cards", _counting_list)
    monkeypatch.setattr(MarkdownMemoryStore, "_scan_all_cards", _counting_scan)

    store = HubStore(hub_dir, read_only=True)
    try:
        # Cold auto query calls list_cards & _scan_all_cards strictly ONCE (not 2-4x!)
        parse_calls = 0
        list_calls = 0
        scan_calls = 0
        r_cold = execute_recall(
            store, query="QuartzCacheEngine", project="wave4c-proj", scope="auto", max_tokens=1000
        )
        assert list_calls == 1
        assert scan_calls == 1
        assert parse_calls == 3  # 3 active cards parsed once on cold miss
        assert r_cold.get("markdown_memory", {}).get("cards")

        # Warm recalls across ALL modes: strictly 1 list_cards call and 0 `_parse_markdown_document` calls!
        for kwargs in (
            {"query": "QuartzCacheEngine", "project": "wave4c-proj", "scope": "auto", "max_tokens": 1000},
            {"query": "", "scope": "auto", "max_tokens": 1000},
            {"query": "QuartzCacheEngine", "project": "wave4c-proj", "scope": "project", "max_tokens": 1000},
            {"query": "", "scope": "recent", "max_tokens": 1000},
        ):
            parse_calls = 0
            list_calls = 0
            scan_calls = 0
            res = execute_recall(store, **kwargs)
            assert list_calls == 1, f"Expected 1 list_cards call for {kwargs}, got {list_calls}"
            assert scan_calls == 1, f"Expected 1 _scan_all_cards call for {kwargs}, got {scan_calls}"
            assert parse_calls == 0, f"Expected 0 warm md_memory parses for {kwargs}, got {parse_calls}"
            assert isinstance(res, dict)

        # Verify warm auto query output matches cold output
        parse_calls = 0
        list_calls = 0
        r_warm = execute_recall(
            store, query="QuartzCacheEngine", project="wave4c-proj", scope="auto", max_tokens=1000
        )
        assert list_calls == 1
        assert parse_calls == 0
        assert r_warm.get("markdown_memory") == r_cold.get("markdown_memory")
    finally:
        store.close()
