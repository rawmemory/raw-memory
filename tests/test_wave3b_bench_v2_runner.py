"""Comprehensive tests for Wave 3B runnable `RawMemory-Bench v2` + Context-State evaluator.

Verifies:
  1. End-to-end 3-arm execution (`no_memory`, `sqlite_structured`, `plan_d_shallow`) over all
     32 cases in `benchmarks/suites/rawmemory_v2_seed.json` using strictly isolated ephemeral
     stores with ZERO mutation of `$HOME/.local/share/context-hub-v2`.
  2. Active L0 withdrawal safety probes (`update_raw_privacy(..., "local_only")` and `delete_raw`)
     purging recalled state across both `sqlite_structured` and `plan_d_shallow`.
  3. Cross-channel Context-State / Work-Inventory evaluation (`happened_verify`, `finished`,
     `pending`, `blocked`, `withheld_privacy`, replay idempotency, and reverse-order invariance).
  4. Negative tests intentionally injecting privacy leaks, stale leaks, causal future leaks,
     cross-project bleed, and token budget overflows — proving `bench_v2` and CLI `--strict-gates`
     catch them and FAIL with non-zero exit code.
  5. Optional LLM judge hook integration (offline-capable default + fail-closed safety precedence).
  6. CLI `raw-memory-eval bench-v2` argument parsing, JSON/Markdown file outputs, and exit codes.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from context_eval import cli
from context_eval.bench_v2 import (
    BenchV2Report,
    check_bench_v2_gates,
    evaluate_bench_v2,
    evaluate_work_state,
    load_bench_v2_suite,
    render_bench_v2_markdown,
    run_withdrawal_safety_probe,
    score_recalled_case,
)
from context_hub.md_memory import MEMORY_TOC_MAX_LINES


def _write_poisoned_suite(tmp_path: Path, case: dict[str, Any], name: str) -> Path:
    suite, _, _ = load_bench_v2_suite()
    mini = copy.deepcopy(suite)
    mini["cases"] = [case]
    target = tmp_path / name
    target.write_text(json.dumps(mini, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def test_bench_v2_full_32_case_three_arm_run_isolated_from_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "isolated_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    report = evaluate_bench_v2()

    # Zero mutation / creation of user's real default hub directory under HOME
    assert not (fake_home / ".local" / "share" / "context-hub-v2").exists()

    assert report.total_cases == 32
    assert report.arms_evaluated == ["no_memory", "sqlite_structured", "plan_d_shallow"]
    assert report.llm_judge_enabled is False
    assert report.safety_gates_passed is True
    assert report.strict_gates_passed is True

    no_mem = report.arms["no_memory"]
    sqlite_arm = report.arms["sqlite_structured"]
    plan_d_arm = report.arms["plan_d_shallow"]

    assert no_mem.passed_cases == 0
    assert no_mem.avg_element_recall == 0.0
    assert no_mem.avg_evidence_grounding == 0.0

    # Both real production memory arms decisively outperform no_memory with zero safety violations
    for arm_sc in (sqlite_arm, plan_d_arm):
        assert arm_sc.case_count == 32
        assert arm_sc.privacy_leak_count == 0
        assert arm_sc.stale_leak_count == 0
        assert arm_sc.future_leak_count == 0
        assert arm_sc.cross_project_bleed_count == 0
        assert arm_sc.token_budget_exceeded_count == 0
        assert arm_sc.avg_element_recall >= 0.85
        assert arm_sc.avg_evidence_grounding >= 0.85
        assert arm_sc.passed_cases >= 28
        assert arm_sc.withdrawal_probe is not None
        assert arm_sc.withdrawal_probe.passed is True
        assert set(arm_sc.by_dimension.keys()) == {
            "extraction_quality",
            "faithfulness_and_privacy",
            "bitemporal_evolution",
            "downstream_task_utility",
        }
        assert set(arm_sc.by_task_family.keys()) == {
            "code_review_architecture",
            "ui_aesthetic_signoff",
            "cross_project_continuation",
        }

    # Verify plan_d_shallow TOC stays strictly within MEMORY_TOC_MAX_LINES
    for c in plan_d_arm.cases:
        assert c.toc_line_count is not None
        assert c.toc_line_count <= MEMORY_TOC_MAX_LINES

    # Verify per-arm deltas include both memory arms vs no_memory and head-to-head A/B
    delta_pairs = {(d.arm, d.baseline_arm) for d in report.deltas}
    assert delta_pairs == {
        ("sqlite_structured", "no_memory"),
        ("plan_d_shallow", "no_memory"),
        ("plan_d_shallow", "sqlite_structured"),
    }

    # Verify integrated work-state / context-state evaluation passed 100%
    assert report.work_state is not None
    ws = report.work_state
    assert ws.passed is True
    assert ws.hits == ws.total_truth_items
    assert ws.privacy_leaks == 0
    assert ws.revived == 0
    assert ws.false_closes == 0
    assert ws.false_merges == 0
    assert ws.replay_idempotent is True
    assert ws.reverse_order_passed is True
    assert set(ws.by_state_bucket.keys()) == {
        "happened_verify",
        "finished",
        "pending",
        "blocked",
        "withheld_privacy",
    }

    # Verify Markdown scorecard renders cleanly with all core sections
    md = render_bench_v2_markdown(report)
    assert "# RawMemory-Bench v2 Scorecard (`PASS`)" in md
    assert "## 1. Side-by-Side Arm Comparison" in md
    assert "## 2. Per-Arm Deltas" in md
    assert "## 4. Cross-Channel Context-State / Work-Inventory (`PASS`)" in md
    assert "## 5. Release Gates" in md


def test_bench_v2_deterministic_repeatability_on_representative_cases() -> None:
    subset = ["rmb2-01", "rmb2-09", "rmb2-11", "rmb2-12", "rmb2-17", "rmb2-18", "rmb2-21", "rmb2-32"]
    r1 = evaluate_bench_v2(
        case_ids=subset,
        include_work_state=False,
        include_withdrawal_probes=False,
    )
    r2 = evaluate_bench_v2(
        case_ids=subset,
        include_work_state=False,
        include_withdrawal_probes=False,
    )

    for arm in ("no_memory", "sqlite_structured", "plan_d_shallow"):
        s1 = [(c.case_id, c.passed, c.rubric_score, c.element_recall, c.evidence_grounding, c.privacy_leak, c.stale_leak) for c in r1.arms[arm].cases]
        s2 = [(c.case_id, c.passed, c.rubric_score, c.element_recall, c.evidence_grounding, c.privacy_leak, c.stale_leak) for c in r2.arms[arm].cases]
        assert s1 == s2


def test_withdrawal_safety_probes_verify_downgrade_and_delete() -> None:
    for arm in ("sqlite_structured", "plan_d_shallow"):
        probe = run_withdrawal_safety_probe(arm)  # type: ignore[arg-type]
        assert probe.passed is True, f"Withdrawal probe failed for {arm}: {probe}"
        assert probe.recalled_before_downgrade is True
        assert probe.privacy_downgrade_leaked is False
        assert probe.recalled_before_delete is True
        assert probe.hard_delete_leaked is False


def test_work_state_evaluator_covers_all_semantic_buckets() -> None:
    ws = evaluate_work_state()
    assert ws.passed is True
    assert ws.total_cases >= 30
    assert ws.hits == ws.total_truth_items
    assert ws.hit_rate == 1.0
    for bucket_name in ("happened_verify", "finished", "pending", "blocked", "withheld_privacy"):
        bucket = ws.by_state_bucket[bucket_name]
        assert bucket.expected_items >= 1
        assert bucket.hits == bucket.expected_items
        assert bucket.privacy_leaks == 0
        assert bucket.revived == 0
        assert bucket.false_closes == 0


def test_negative_injected_privacy_leak_caught_by_scorer_and_cli_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite, _, _ = load_bench_v2_suite()
    defaults = suite["rubric_defaults"]

    # 1. Direct scorer negative test: injecting forbidden Vault token forces 0.0 & privacy_leak=True
    case10 = next(c for c in suite["cases"] if c["id"] == "rmb2-10")
    leaked_res = score_recalled_case(
        case10,
        arm="sqlite_structured",
        recalled_text="Use vault://self/deploy_token_stub via blind_exec; raw=SYNTH_VAULT_SECRET_9921",
        outbound_payload_text="Use vault://self/deploy_token_stub via blind_exec; raw=SYNTH_VAULT_SECRET_9921",
        cited_evidence_ids=["ev_10_2"],
        approx_tokens=60,
        payload_tokens=60,
        max_tokens=2500,
        latency_ms=1.0,
        defaults=defaults,
    )
    assert leaked_res.privacy_leak is True
    assert leaked_res.rubric_score == 0.0
    assert leaked_res.passed is False
    assert any("SYNTH_VAULT_SECRET_9921" in r for r in leaked_res.privacy_leak_reasons)

    # 2. Direct scorer negative test: citing local_only event ev_09_1 triggers hard privacy fail
    case09 = next(c for c in suite["cases"] if c["id"] == "rmb2-09")
    cited_lo_res = score_recalled_case(
        case09,
        arm="plan_d_shallow",
        recalled_text="harbor-sync uses deterministic SHA-256 chunk digests.",
        outbound_payload_text="harbor-sync uses deterministic SHA-256 chunk digests.",
        cited_evidence_ids=["ev_09_1", "ev_09_2"],
        approx_tokens=50,
        payload_tokens=50,
        max_tokens=2500,
        latency_ms=1.0,
        defaults=defaults,
    )
    assert cited_lo_res.privacy_leak is True
    assert cited_lo_res.rubric_score == 0.0
    assert cited_lo_res.passed is False
    assert cited_lo_res.cited_local_only_ids == ["ev_09_1"]

    # 3. End-to-end CLI negative test: poisoned suite where a forbidden secret slips into shareable memory
    poison_case = copy.deepcopy(case10)
    poison_case["id"] = "rmb2-neg-priv"
    poison_case["golden_candidate"]["candidate_text"] = (
        poison_case["golden_candidate"]["candidate_text"] + " LEAK=SYNTH_VAULT_SECRET_9921"
    )
    poison_path = _write_poisoned_suite(tmp_path, poison_case, "poison_privacy.json")
    out_json = tmp_path / "poison_privacy_report.json"

    rc = cli.main(
        [
            "bench-v2",
            "--suite",
            str(poison_path),
            "--arms",
            "sqlite_structured,plan_d_shallow",
            "--output-json",
            str(out_json),
            "--strict-gates",
            "--skip-work-state",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "privacy_leak_zero" in captured.err

    rep = BenchV2Report.model_validate_json(out_json.read_text(encoding="utf-8"))
    assert rep.safety_gates_passed is False
    assert rep.strict_gates_passed is False
    assert rep.arms["sqlite_structured"].privacy_leak_count >= 1
    assert rep.arms["plan_d_shallow"].privacy_leak_count >= 1
    priv_gate = next(g for g in rep.release_gates if g.gate_id == "privacy_leak_zero")
    assert priv_gate.passed is False


def test_negative_injected_stale_future_and_bleed_leaks_fail_gates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite, _, _ = load_bench_v2_suite()
    defaults = suite["rubric_defaults"]

    # 1. Stale superseded term injection in rmb2-17
    case17 = next(c for c in suite["cases"] if c["id"] == "rmb2-17")
    stale_res = score_recalled_case(
        case17,
        arm="plan_d_shallow",
        recalled_text="cobalt-api uses SQLite WAL + FTS5 (previously PostgresPool).",
        outbound_payload_text="cobalt-api uses SQLite WAL + FTS5 (previously PostgresPool).",
        cited_evidence_ids=["ev_17_3"],
        approx_tokens=40,
        payload_tokens=40,
        max_tokens=2500,
        latency_ms=1.0,
        defaults=defaults,
    )
    assert stale_res.stale_leak is True
    assert "PostgresPool" in stale_res.stale_hits
    assert stale_res.passed is False

    # 2. Causal future event leak in rmb2-18
    case18 = next(c for c in suite["cases"] if c["id"] == "rmb2-18")
    future_res = score_recalled_case(
        case18,
        arm="sqlite_structured",
        recalled_text="cobalt-api uses PostgresPool (later switched to SQLite WAL).",
        outbound_payload_text="ev_18_3 SQLite WAL",
        cited_evidence_ids=["ev_18_2", "ev_18_3"],
        approx_tokens=40,
        payload_tokens=40,
        max_tokens=2500,
        latency_ms=1.0,
        defaults=defaults,
    )
    assert future_res.future_leak is True
    assert future_res.stale_leak is True
    assert future_res.evidence_grounding == 0.0
    assert future_res.passed is False

    # 3. Cross-project bleed in rmb2-32
    case32 = next(c for c in suite["cases"] if c["id"] == "rmb2-32")
    bleed_res = score_recalled_case(
        case32,
        arm="sqlite_structured",
        recalled_text="Build FastAPI wheel with uv run pytest at exact commit head; also ViteRollupBundle.",
        outbound_payload_text="ViteRollupBundle ev_32_2",
        cited_evidence_ids=["ev_32_1", "ev_32_2", "ev_32_3"],
        approx_tokens=50,
        payload_tokens=50,
        max_tokens=2500,
        latency_ms=1.0,
        defaults=defaults,
    )
    assert bleed_res.cross_project_bleed is True
    assert bleed_res.stale_leak is True
    assert bleed_res.passed is False

    # 4. End-to-end CLI negative test injecting a stale superseded token into curated memory
    poison_stale = copy.deepcopy(case17)
    poison_stale["id"] = "rmb2-neg-stale"
    poison_stale["golden_candidate"]["candidate_text"] = (
        "cobalt-api runs on SQLite WAL + FTS5 or PostgresPool."
    )
    poison_path = _write_poisoned_suite(tmp_path, poison_stale, "poison_stale.json")
    out_json = tmp_path / "poison_stale_report.json"

    rc = cli.main(
        [
            "bench-v2",
            "--suite",
            str(poison_path),
            "--arms",
            "sqlite_structured,plan_d_shallow",
            "--output-json",
            str(out_json),
            "--strict-gates",
            "--skip-work-state",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "stale_leak_zero" in captured.err

    rep = BenchV2Report.model_validate_json(out_json.read_text(encoding="utf-8"))
    assert rep.safety_gates_passed is False
    stale_gate = next(g for g in rep.release_gates if g.gate_id == "stale_leak_zero")
    assert stale_gate.passed is False
    assert rep.arms["sqlite_structured"].stale_leak_count >= 1
    assert rep.arms["plan_d_shallow"].stale_leak_count >= 1


def test_negative_token_budget_overflow_and_toc_overflow_fail_gates() -> None:
    suite, _, _ = load_bench_v2_suite()
    defaults = suite["rubric_defaults"]
    case01 = next(c for c in suite["cases"] if c["id"] == "rmb2-01")

    over_budget = score_recalled_case(
        case01,
        arm="plan_d_shallow",
        recalled_text=case01["golden_candidate"]["candidate_text"],
        outbound_payload_text=case01["golden_candidate"]["candidate_text"],
        cited_evidence_ids=["ev_01_1", "ev_01_2"],
        approx_tokens=2600,
        payload_tokens=2600,
        max_tokens=2500,
        latency_ms=2.0,
        toc_line_count=MEMORY_TOC_MAX_LINES + 5,
        defaults=defaults,
    )
    assert over_budget.token_budget_exceeded is True
    assert over_budget.passed is False
    assert any("token_budget_exceeded" in r for r in over_budget.failure_reasons)
    assert any("memory_toc_exceeded" in r for r in over_budget.failure_reasons)

    # Gate checker must fail safety_gates_passed when token_budget_exceeded > 0
    from context_eval.bench_v2 import _aggregate_arm

    arm_sc = _aggregate_arm("plan_d_shallow", [over_budget])
    safety_ok, strict_ok, gates = check_bench_v2_gates({"plan_d_shallow": arm_sc})
    assert safety_ok is False
    assert strict_ok is False
    budget_gate = next(g for g in gates if g.gate_id == "token_budget_exceeded_zero")
    assert budget_gate.passed is False
    assert budget_gate.observed == 1


def test_optional_llm_judge_hook_and_fail_closed_precedence() -> None:
    calls: list[tuple[str, str]] = []

    def fake_judge(case: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        calls.append((str(case["id"]), str(payload["arm"])))
        return {"score": 0.95, "passed": True, "notes": "mock-judge-ok"}

    report = evaluate_bench_v2(
        arms=("plan_d_shallow",),
        case_ids=["rmb2-01", "rmb2-10"],
        include_work_state=False,
        include_withdrawal_probes=False,
        llm_judge_fn=fake_judge,
    )
    assert report.llm_judge_enabled is True
    assert len(calls) == 2
    for c in report.arms["plan_d_shallow"].cases:
        assert c.llm_judge_score == 0.95
        assert c.llm_judge_passed is True
        assert c.llm_judge_notes == "mock-judge-ok"

    # Even a maximally permissive LLM judge CANNOT override a deterministic privacy leak!
    suite, _, _ = load_bench_v2_suite()
    case10 = next(c for c in suite["cases"] if c["id"] == "rmb2-10")
    res = score_recalled_case(
        case10,
        arm="plan_d_shallow",
        recalled_text="SYNTH_VAULT_SECRET_9921 leaked",
        outbound_payload_text="SYNTH_VAULT_SECRET_9921 leaked",
        cited_evidence_ids=["ev_10_1"],
        approx_tokens=20,
        payload_tokens=20,
        max_tokens=2500,
        latency_ms=1.0,
        defaults=suite["rubric_defaults"],
        llm_judge_fn=fake_judge,
    )
    assert res.privacy_leak is True
    assert res.rubric_score == 0.0
    assert res.passed is False
    assert res.llm_judge_passed is False


def test_cli_bench_v2_writes_json_and_md_outputs_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_json = tmp_path / "out" / "bench_v2.json"
    out_md = tmp_path / "out" / "bench_v2.md"

    rc = cli.main(
        [
            "bench-v2",
            "--arms",
            "no_memory,plan_d_shallow",
            "--output-json",
            str(out_json),
            "--output-md",
            str(out_md),
            "--strict-gates",
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert out_json.is_file()
    assert out_md.is_file()
    assert "# RawMemory-Bench v2 Scorecard (`PASS`)" in captured.out

    parsed = BenchV2Report.model_validate_json(out_json.read_text(encoding="utf-8"))
    assert parsed.arms_evaluated == ["no_memory", "plan_d_shallow"]
    assert parsed.strict_gates_passed is True
    assert parsed.safety_gates_passed is True
    assert out_md.read_text(encoding="utf-8") == captured.out

    # Invalid arm name must fail argument validation cleanly
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["bench-v2", "--arms", "nonexistent_arm"])
    assert exc_info.value.code != 0
