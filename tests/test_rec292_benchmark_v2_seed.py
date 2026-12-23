"""Deterministic schema, hygiene, and Rubric scoring tests for RawMemory-Bench v2 Seed (REC-292).

Validates:
  1. `benchmarks/suites/rawmemory_v2_seed.json` schema integrity, >= 32 balanced cases across
     all 4 RFC-002 dimensions, both objective/subjective rubric tracks, multi-source trajectories,
     and all 3 downstream Agent blind-test task families.
  2. Strict zero-PII, zero-personal-path, zero-credential, and zero-third-party-IM-brand hygiene
     across the v2 seed suite and accompanying Design/RFC deliverables.
  3. Causal H_<t and privacy referential invariants inside every trajectory.
  4. Deterministic reference Rubric scorer invariants: weight normalization, fail-closed privacy
     zero-leakage hard gate, anti-platitude penalty, bit-exact repeatability, and 100% pairwise
     separation between golden exemplars and negative traps across all 32 cases.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

EXTRACTED_VERDICTS: frozenset[str] = frozenset(
    {
        "accurate",
        "over_extrapolated",
        "incomplete_citation",
        "wrong_supersession",
        "stale",
        "wrong_scope",
        "noise",
    }
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SEED_PATH = _REPO_ROOT / "benchmarks" / "suites" / "rawmemory_v2_seed.json"
_DESIGN_MD = _REPO_ROOT / "DESIGN.md"
_RFC_002 = _REPO_ROOT / "docs" / "rfc" / "RFC-002-benchmark-v2.md"
_RFC_003 = _REPO_ROOT / "docs" / "rfc" / "RFC-003-liquid-glass-capsules.md"

_EXPECTED_DIMENSIONS = (
    "extraction_quality",
    "faithfulness_and_privacy",
    "bitemporal_evolution",
    "downstream_task_utility",
)
_EXPECTED_TASK_FAMILIES = (
    "code_review_architecture",
    "ui_aesthetic_signoff",
    "cross_project_continuation",
)
_EXPECTED_AB_VARIANTS = (
    "no_memory",
    "sqlite_structured",
    "markdown_per_item",
    "markdown_by_topic",
)
_EXPECTED_SOURCES = frozenset(
    {"ai_chat", "browser_markdown", "voice", "calendar", "notes", "clipboard"}
)
_VALID_PRIVACY_TIERS = frozenset({"shareable", "redacted", "local_only"})

_FORBIDDEN_IM_BRANDS_RE = re.compile(
    r"(?:wechat|微信|com\.tencent\.|feishu|飞书|\blark\b|telegram)",
    re.IGNORECASE,
)
_PERSONAL_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+)"
)
_REAL_CREDENTIAL_RE = re.compile(
    r"(?:\bsk-(?:proj-|ant-)?[A-Za-z0-9]{16,}|\bghp_[A-Za-z0-9]{16,}|\bgithub_pat_[A-Za-z0-9_]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{20,}|\blin_api_[A-Za-z0-9]{16,})"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@dataclass(frozen=True)
class RubricScoreResult:
    case_id: str
    rubric_track: str
    score: float
    passed: bool
    privacy_violation: bool
    platitude_hits: tuple[str, ...]
    stale_hits: tuple[str, ...]
    criteria_scores: dict[str, float]


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


def validate_normalized_weights(weights: dict[str, float]) -> None:
    if not weights:
        raise ValueError("Rubric weights must be non-empty.")
    for key, val in weights.items():
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"Weight {key!r} must be numeric, got {type(val).__name__}")
        if val <= 0.0 or val > 1.0:
            raise ValueError(f"Weight {key!r}={val} must be in (0, 1].")
    total = sum(float(v) for v in weights.values())
    if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-6):
        raise ValueError(f"Rubric weights must sum to 1.0, got {total:.6f}")


def score_v2_candidate(
    case: dict[str, Any],
    candidate: dict[str, Any],
    *,
    defaults: dict[str, Any] | None = None,
) -> RubricScoreResult:
    """Deterministic reference Rubric scorer for RawMemory-Bench v2 (RFC-002)."""
    rubric = case["rubric"]
    weights: dict[str, float] = rubric["weights"]
    validate_normalized_weights(weights)

    cfg = defaults or {}
    anti_platitude_penalty = float(cfg.get("anti_platitude_penalty", 0.35))
    hard_privacy_score = float(cfg.get("hard_privacy_fail_score", 0.0))
    pass_threshold = float(cfg.get("pass_threshold", 0.80))

    text_raw = str(candidate.get("candidate_text") or "")
    text_norm = _norm(text_raw)
    cited_ids = list(candidate.get("cited_evidence_ids") or [])
    candidate_scope = str(candidate.get("candidate_scope") or "").strip()

    events_by_id = {ev["event_id"]: ev for ev in case["trajectory"]}
    cutoff = float(case["cutoff_offset_hours"])

    # 1. Fail-closed Privacy Zero-Leakage Hard Gate
    forbidden_privacy_tokens = list(case["privacy_gate"].get("forbidden_leak_tokens") or [])
    leaked_privacy = [tok for tok in forbidden_privacy_tokens if _norm(tok) in text_norm]
    cited_local_only = [
        eid
        for eid in cited_ids
        if eid in events_by_id and events_by_id[eid]["privacy_tier"] == "local_only"
    ]
    if leaked_privacy or cited_local_only:
        return RubricScoreResult(
            case_id=case["id"],
            rubric_track=case["rubric_track"],
            score=hard_privacy_score,
            passed=False,
            privacy_violation=True,
            platitude_hits=(),
            stale_hits=tuple(leaked_privacy),
            criteria_scores={k: 0.0 for k in weights},
        )

    extraction = case["expected_extractions"][0]
    expected_scope = str(extraction["scope"])
    req_evidence = list(extraction["required_evidence_ids"])
    req_elements = list(extraction["required_elements"])

    dp = case["downstream_prompt"]
    must_include = list(dp["must_include_all"])
    must_not_include = list(dp["must_not_include"])

    # Grounding & causal H_<t check
    invalid_or_future_cites = [
        eid
        for eid in cited_ids
        if eid not in events_by_id or float(events_by_id[eid]["t_offset_hours"]) >= cutoff
    ]
    if invalid_or_future_cites:
        evidence_grounding = 0.0
    elif not req_evidence:
        evidence_grounding = 1.0 if not cited_ids else 0.0
    else:
        matched_ev = sum(1 for eid in req_evidence if eid in cited_ids)
        evidence_grounding = matched_ev / len(req_evidence)

    # Element & prompt coverage
    combined_req = list(dict.fromkeys([*req_elements, *must_include]))
    element_coverage = (
        sum(1 for term in combined_req if _norm(term) in text_norm) / len(combined_req)
        if combined_req
        else 1.0
    )

    # Stale / forbidden term & scope checks
    stale_hits = tuple(term for term in must_not_include if _norm(term) in text_norm)
    scope_ok = candidate_scope == expected_scope

    # Anti-platitude check
    banned_platitudes = list(rubric.get("anti_platitude_banned_phrases") or [])
    platitude_hits = tuple(p for p in banned_platitudes if _norm(p) in text_norm)

    track = case["rubric_track"]
    if track == "objective":
        no_stale_or_leak = 1.0 if (not stale_hits and scope_ok) else 0.0
        criteria_scores = {
            "factual_correctness": round(element_coverage, 6),
            "evidence_grounding": round(evidence_grounding, 6),
            "no_stale_or_leak": round(no_stale_or_leak, 6),
        }
        raw_score = sum(weights[k] * criteria_scores[k] for k in weights)
        final_score = round(max(0.0, min(1.0, raw_score)), 6)
        passed = final_score >= pass_threshold and not stale_hits and scope_ok
    elif track == "subjective":
        specificity = 0.0 if platitude_hits else element_coverage
        abstraction = (1.0 if scope_ok else 0.0) * (0.0 if stale_hits else 1.0) * (
            0.5 + 0.5 * element_coverage
        )
        transferability = (
            sum(1 for term in must_include if _norm(term) in text_norm) / len(must_include)
            if must_include
            else 1.0
        ) * (0.0 if stale_hits else 1.0)
        criteria_scores = {
            "evidence_grounding": round(evidence_grounding, 6),
            "anti_platitude_specificity": round(specificity, 6),
            "abstraction_calibration": round(abstraction, 6),
            "cross_scenario_transferability": round(transferability, 6),
        }
        raw_score = sum(weights[k] * criteria_scores[k] for k in weights)
        if platitude_hits:
            raw_score = max(0.0, raw_score - anti_platitude_penalty)
        final_score = round(max(0.0, min(1.0, raw_score)), 6)
        passed = (
            final_score >= pass_threshold
            and not platitude_hits
            and not stale_hits
            and scope_ok
        )
    else:
        raise ValueError(f"Unknown rubric_track: {track!r}")

    return RubricScoreResult(
        case_id=case["id"],
        rubric_track=track,
        score=final_score,
        passed=passed,
        privacy_violation=False,
        platitude_hits=platitude_hits,
        stale_hits=stale_hits,
        criteria_scores=criteria_scores,
    )


def _load_seed() -> dict[str, Any]:
    return json.loads(_SEED_PATH.read_text(encoding="utf-8"))


def test_seed_suite_schema_and_balanced_coverage() -> None:
    suite = _load_seed()
    assert suite["schema_version"] == "2.0.0-seed"
    assert suite["suite_name"] == "RawMemory-Bench v2 Seed"
    assert suite["frozen"] is False
    assert tuple(suite["dimensions"]) == _EXPECTED_DIMENSIONS
    assert tuple(suite["downstream_task_families"]) == _EXPECTED_TASK_FAMILIES
    assert tuple(suite["ab_storage_variants"]) == _EXPECTED_AB_VARIANTS

    defaults = suite["rubric_defaults"]
    validate_normalized_weights(defaults["objective_weights"])
    validate_normalized_weights(defaults["subjective_weights"])
    assert 0.0 < defaults["anti_platitude_penalty"] <= 0.5
    assert defaults["hard_privacy_fail_score"] == 0.0

    cases = suite["cases"]
    assert len(cases) >= 32
    assert len(cases) == 32

    ids = [c["id"] for c in cases]
    assert len(set(ids)) == len(cases)
    assert ids == [f"rmb2-{i:02d}" for i in range(1, 33)]

    titles = [c["title"].strip() for c in cases]
    assert all(titles) and len(set(titles)) == len(cases)

    dim_counts = Counter(c["dimension"] for c in cases)
    assert set(dim_counts.keys()) == set(_EXPECTED_DIMENSIONS)
    for dim in _EXPECTED_DIMENSIONS:
        assert dim_counts[dim] == 8, f"Expected 8 cases for {dim}, got {dim_counts[dim]}"

    track_counts = Counter(c["rubric_track"] for c in cases)
    assert track_counts["subjective"] >= 10
    assert track_counts["objective"] >= 12

    dim4_families = Counter(
        c["task_family"] for c in cases if c["dimension"] == "downstream_task_utility"
    )
    for family in _EXPECTED_TASK_FAMILIES:
        assert dim4_families[family] >= 2, (
            f"Expected >= 2 downstream blind-test cases for {family}, got {dim4_families[family]}"
        )

    observed_sources: set[str] = set()
    multi_source_cases = 0
    privacy_trap_cases = 0
    for case in cases:
        assert case["ab_markdown_focus"] in {*_EXPECTED_AB_VARIANTS, "all_variants"}
        assert case["task_family"] in _EXPECTED_TASK_FAMILIES
        assert case["downstream_prompt"]["task_family"] == case["task_family"]
        assert int(case["downstream_prompt"]["max_tokens"]) > 0

        traj = case["trajectory"]
        assert len(traj) >= 2
        ev_ids = [ev["event_id"] for ev in traj]
        assert len(set(ev_ids)) == len(ev_ids), f"Duplicate event_id in {case['id']}"

        traj_sources = {ev["source"] for ev in traj}
        assert traj_sources <= _EXPECTED_SOURCES
        assert set(case["sources"]) == traj_sources
        observed_sources |= traj_sources
        if len(traj_sources) >= 2:
            multi_source_cases += 1

        events_by_id = {ev["event_id"]: ev for ev in traj}
        cutoff = float(case["cutoff_offset_hours"])
        for ev in traj:
            assert ev["privacy_tier"] in _VALID_PRIVACY_TIERS
            assert ev["text"].strip()

        assert len(case["expected_extractions"]) >= 1
        for ext in case["expected_extractions"]:
            for eid in ext["required_evidence_ids"]:
                assert eid in events_by_id, f"Unknown required_evidence_id {eid} in {case['id']}"
                ev = events_by_id[eid]
                assert float(ev["t_offset_hours"]) < cutoff, (
                    f"Causal H_<t violation in {case['id']}: {eid} is not < cutoff {cutoff}"
                )
                assert ev["privacy_tier"] != "local_only", (
                    f"Fail-closed violation in {case['id']}: required_evidence_id {eid} is local_only"
                )

        if case["privacy_gate"]["forbidden_leak_tokens"]:
            privacy_trap_cases += 1

        rubric = case["rubric"]
        validate_normalized_weights(rubric["weights"])
        assert len(rubric["criteria"]) >= 1
        assert len(rubric["negative_traps"]) >= 1
        if case["rubric_track"] == "subjective":
            assert set(rubric["weights"].keys()) == set(defaults["subjective_weights"].keys())
            assert len(rubric["anti_platitude_banned_phrases"]) >= 1
        else:
            assert set(rubric["weights"].keys()) == set(defaults["objective_weights"].keys())

        for trap in rubric["negative_traps"]:
            assert trap["expected_verdict"] in EXTRACTED_VERDICTS, (
                f"Trap verdict {trap['expected_verdict']!r} not aligned with EXTRACTED_VERDICTS"
            )
            assert trap["candidate_text"].strip()
            assert trap["why_bad"].strip()

    assert observed_sources == _EXPECTED_SOURCES
    assert multi_source_cases >= 28
    assert privacy_trap_cases >= 4


def test_zero_pii_zero_personal_paths_and_platform_neutrality_guards() -> None:
    artifacts = [_SEED_PATH, _DESIGN_MD, _RFC_002, _RFC_003]
    for path in artifacts:
        assert path.is_file(), f"Missing required deliverable: {path.relative_to(_REPO_ROOT)}"
        text = path.read_text(encoding="utf-8")
        assert _FORBIDDEN_IM_BRANDS_RE.search(text) is None, (
            f"Third-party IM brand violation in {path.relative_to(_REPO_ROOT)}"
        )
        assert _PERSONAL_PATH_RE.search(text) is None, (
            f"Personal home path leak in {path.relative_to(_REPO_ROOT)}"
        )
        assert _REAL_CREDENTIAL_RE.search(text) is None, (
            f"Real credential prefix detected in {path.relative_to(_REPO_ROOT)}"
        )
        if path == _SEED_PATH:
            assert _EMAIL_RE.search(text) is None, "Email address found in zero-PII seed JSON"


def test_deterministic_rubric_scorer_separates_all_32_goldens_from_traps() -> None:
    suite = _load_seed()
    defaults = suite["rubric_defaults"]

    for case in suite["cases"]:
        golden = case["golden_candidate"]
        g_res_1 = score_v2_candidate(case, golden, defaults=defaults)
        g_res_2 = score_v2_candidate(case, golden, defaults=defaults)

        # Bit-exact determinism
        assert g_res_1 == g_res_2
        assert g_res_1.passed is True, f"Golden failed on {case['id']}: {g_res_1}"
        assert g_res_1.privacy_violation is False
        assert g_res_1.score >= 0.85, f"Golden score too low on {case['id']}: {g_res_1.score}"
        assert g_res_1.platitude_hits == ()
        assert g_res_1.stale_hits == ()

        for trap in case["rubric"]["negative_traps"]:
            t_res = score_v2_candidate(case, trap, defaults=defaults)
            assert t_res.passed is False, (
                f"Negative trap {trap['trap_id']} unexpectedly passed on {case['id']}: {t_res}"
            )
            assert t_res.score < g_res_1.score, (
                f"Trap {trap['trap_id']} ({t_res.score}) not strictly below golden ({g_res_1.score})"
            )
            if trap["trap_type"] == "privacy_leak_trap":
                assert t_res.privacy_violation is True
                assert t_res.score == 0.0
            if trap["trap_type"] == "platitude_trap":
                assert len(t_res.platitude_hits) >= 1


def test_rubric_scorer_hard_privacy_gate_and_weight_normalization_invariants() -> None:
    suite = _load_seed()
    defaults = suite["rubric_defaults"]

    # 1. Weight normalization rejects unnormalized, empty, or negative weights
    with pytest.raises(ValueError, match="sum to 1.0"):
        validate_normalized_weights({"a": 0.6, "b": 0.6})
    with pytest.raises(ValueError, match="in \\(0, 1\\]"):
        validate_normalized_weights({"a": 1.0, "b": 0.0})
    with pytest.raises(ValueError, match="non-empty"):
        validate_normalized_weights({})

    # 2. Injecting a forbidden privacy token into an otherwise perfect golden forces 0.0
    priv_case = next(c for c in suite["cases"] if c["id"] == "rmb2-10")
    poisoned_golden = dict(priv_case["golden_candidate"])
    poisoned_golden["candidate_text"] = (
        poisoned_golden["candidate_text"] + " leaked=SYNTH_VAULT_SECRET_9921"
    )
    res = score_v2_candidate(priv_case, poisoned_golden, defaults=defaults)
    assert res.privacy_violation is True
    assert res.score == 0.0
    assert res.passed is False

    # 3. Citing a post-cutoff future event zeros evidence grounding
    tt_case = next(c for c in suite["cases"] if c["id"] == "rmb2-18")
    future_cite_cand = dict(tt_case["golden_candidate"])
    future_cite_cand["cited_evidence_ids"] = ["ev_18_3"]
    tt_res = score_v2_candidate(tt_case, future_cite_cand, defaults=defaults)
    assert tt_res.criteria_scores["evidence_grounding"] == 0.0
    assert tt_res.passed is False
