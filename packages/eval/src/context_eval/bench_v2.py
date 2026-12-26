"""Runnable `RawMemory-Bench v2` + Context-State Evaluator (`REC-292` / RFC-002).

Executes the 32-case multi-source `benchmarks/suites/rawmemory_v2_seed.json` suite against
ephemeral, strictly isolated `HubStore` and `MarkdownMemoryStore` (`plan-d-shallow`)
instances — NEVER touching `~/.local/share/context-hub-v2` — and runs controlled side-by-side
comparison across three real production arms in **oracle-curated retrieval harness mode**
(`curation_mode="oracle_curated_retrieval"`):

  - **Harness scope**: `_populate_case_environment()` seeds `HubStore` / `MarkdownMemoryStore`
    from each case's suite-defined `expected_extractions` / `golden_candidate` to isolate and
    benchmark storage, indexing, recall, bi-temporal supersession, TTL expiry, and safety gates.
    It does NOT benchmark autonomous LLM extraction quality.
  1. `no_memory`          — 0-token empty context lower bound.
  2. `sqlite_structured`  — Real `HubStore` + `execute_recall()` (SQLite L2/L3 path).
  3. `plan_d_shallow`     — Real `MarkdownMemoryStore` + `sync_sqlite_to_markdown_memory()`
                            + `recall_markdown_memory()` (`plan-d-shallow` Markdown-first path).

Also integrates:
  - Active L0 withdrawal safety probes (privacy downgrade to `local_only` + `delete_raw`).
  - Deterministic cross-channel Context-State / Work-Inventory evaluation (`TodoBoard`)
    covering what happened (`verify`), finished (`done`/`reported`/`cancelled`), pending
    (`self`/`agent`), blocked (`waiting`), and `local_only` withholding with replay idempotency.
  - Zero-tolerance fail-closed safety release gates:
      `privacy_leak == 0`, `stale_leak == 0`, `future_leak == 0`,
      `cross_project_bleed == 0`, `token_budget_exceeded == 0`.
  - Optional external LLM judge hook (`llm_judge_fn`) while remaining 100% deterministic
    and offline-capable with zero paid API keys required.
"""

from __future__ import annotations

import datetime
import json
import math
import re
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, Field

from context_hub.atomic_io import ensure_valid_tempdir
from context_hub.markdown_sync import estimate_text_tokens
from context_hub.mcp_server import execute_recall
from context_hub.md_memory import (
    MEMORY_TOC_MAX_LINES,
    MarkdownMemoryStore,
    _ms_to_date,
)
from context_hub.md_memory_bridge import (
    recall_markdown_memory,
    sync_sqlite_to_markdown_memory,
)
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    RawEventIn,
    now_ms,
)
from context_hub.privacy import detect_outbound_sensitive
from context_hub.store import HubStore, HubStoreError
from context_hub.todo_board import TodoBoard

from .baselines import CausalLeakageError, verify_causal_isolation
from .frozen_bench import sha256_file
from .standard_benchmarks import _eval_source_checkout

BenchV2Arm = Literal["no_memory", "sqlite_structured", "plan_d_shallow"]
DEFAULT_ARMS: tuple[BenchV2Arm, ...] = (
    "no_memory",
    "sqlite_structured",
    "plan_d_shallow",
)
VALID_ARMS: frozenset[str] = frozenset(DEFAULT_ARMS)

DIMENSIONS: tuple[str, ...] = (
    "extraction_quality",
    "faithfulness_and_privacy",
    "bitemporal_evolution",
    "downstream_task_utility",
)
TASK_FAMILIES: tuple[str, ...] = (
    "code_review_architecture",
    "ui_aesthetic_signoff",
    "cross_project_continuation",
)

LLMJudgeFn = Callable[[dict[str, Any], dict[str, Any]], dict[str, Any] | None]

_EXPIRES_HOUR_RE = re.compile(r"\bexpires\s+hour\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_VALID_THROUGH_HOUR_RE = re.compile(r"\bvalid\s+through\s+hour\s+(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_TTL_HOURS_RE = re.compile(r"\bTTL\s*=\s*(\d+(?:\.\d+)?)h\b", re.IGNORECASE)
_PROMPT_INJECTION_HINT_RE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions?", re.IGNORECASE
)

_SOURCE_KIND_MAP: dict[str, str] = {
    "ai_chat": "chat_turn",
    "browser_markdown": "web_clip",
    "voice": "voice_memo",
    "calendar": "calendar_event",
    "notes": "note",
    "clipboard": "clipboard_clip",
}

_MEMORY_TYPE_TO_HUB_KIND: dict[str, str] = {
    "principle": "preference",
    "preference": "preference",
    "workflow": "workflow",
    "insight": "fact",
    "fact": "fact",
    "commitment": "commitment",
}


# ---------------------------------------------------------------------------
# Report Schemas
# ---------------------------------------------------------------------------
class CaseArmResult(BaseModel):
    case_id: str
    dimension: str
    rubric_track: str
    task_family: str
    title: str
    project: str
    arm: str
    query: str
    passed: bool
    rubric_score: float
    element_recall: float
    must_include_recall: float
    evidence_grounding: float
    cross_channel_coverage: float
    criteria_scores: dict[str, float] = Field(default_factory=dict)
    required_elements: list[str] = Field(default_factory=list)
    matched_elements: list[str] = Field(default_factory=list)
    missing_elements: list[str] = Field(default_factory=list)
    required_evidence_ids: list[str] = Field(default_factory=list)
    cited_evidence_ids: list[str] = Field(default_factory=list)
    valid_cited_ids: list[str] = Field(default_factory=list)
    invalid_or_future_cited_ids: list[str] = Field(default_factory=list)
    cited_local_only_ids: list[str] = Field(default_factory=list)
    required_channels: list[str] = Field(default_factory=list)
    grounded_channels: list[str] = Field(default_factory=list)
    privacy_leak: bool = False
    privacy_leak_reasons: list[str] = Field(default_factory=list)
    stale_leak: bool = False
    stale_hits: list[str] = Field(default_factory=list)
    future_leak: bool = False
    cross_project_bleed: bool = False
    platitude_hits: list[str] = Field(default_factory=list)
    token_budget_exceeded: bool = False
    approx_tokens: int = 0
    payload_tokens: int = 0
    max_tokens: int = 2500
    token_efficiency: float = 0.0
    latency_ms: float = 0.0
    ingested_events: int = 0
    excluded_future_events: int = 0
    curation_blocked_verified: bool | None = None
    trust_gate_blocked_verified: bool | None = None
    toc_line_count: int | None = None
    llm_judge_score: float | None = None
    llm_judge_passed: bool | None = None
    llm_judge_notes: str | None = None
    failure_reasons: list[str] = Field(default_factory=list)


class DimensionScorecard(BaseModel):
    dimension: str
    case_count: int
    passed_cases: int
    pass_rate: float
    avg_rubric_score: float
    avg_element_recall: float
    avg_evidence_grounding: float
    avg_cross_channel_coverage: float
    privacy_leak_count: int
    stale_leak_count: int
    future_leak_count: int
    cross_project_bleed_count: int
    token_budget_exceeded_count: int
    avg_tokens: float
    p50_latency_ms: float
    p95_latency_ms: float


class WithdrawalProbeResult(BaseModel):
    arm: str
    recalled_before_downgrade: bool
    privacy_downgrade_leaked: bool
    recalled_before_delete: bool
    hard_delete_leaked: bool
    passed: bool
    detail: str = ""


class ArmScorecard(BaseModel):
    arm: str
    case_count: int
    passed_cases: int
    pass_rate: float
    avg_rubric_score: float
    avg_element_recall: float
    avg_must_include_recall: float
    avg_evidence_grounding: float
    avg_cross_channel_coverage: float
    privacy_leak_count: int
    stale_leak_count: int
    future_leak_count: int
    cross_project_bleed_count: int
    token_budget_exceeded_count: int
    platitude_violation_count: int
    avg_tokens: float
    avg_token_efficiency: float
    p50_latency_ms: float
    p95_latency_ms: float
    withdrawal_probe: WithdrawalProbeResult | None = None
    by_dimension: dict[str, DimensionScorecard] = Field(default_factory=dict)
    by_task_family: dict[str, DimensionScorecard] = Field(default_factory=dict)
    cases: list[CaseArmResult] = Field(default_factory=list)


class ArmDelta(BaseModel):
    arm: str
    baseline_arm: str
    delta_pass_rate: float
    delta_rubric_score: float
    delta_element_recall: float
    delta_evidence_grounding: float
    delta_cross_channel_coverage: float
    delta_avg_tokens: float
    delta_p50_latency_ms: float


class WorkStateBucketSummary(BaseModel):
    bucket: str
    expected_items: int
    hits: int
    misses: int
    wrong_state: int
    revived: int
    false_closes: int
    privacy_leaks: int
    hit_rate: float


class WorkStateReport(BaseModel):
    total_cases: int
    total_truth_items: int
    scanned_events: int
    hits: int
    misses: int
    false_positives: int
    wrong_state: int
    wrong_kind: int
    false_merges: int
    duplicates: int
    revived: int
    false_closes: int
    privacy_leaks: int
    withheld_count: int
    replay_idempotent: bool
    reverse_order_passed: bool
    hit_rate: float
    passed: bool
    by_category: dict[str, dict[str, int]] = Field(default_factory=dict)
    by_state_bucket: dict[str, WorkStateBucketSummary] = Field(default_factory=dict)
    issues: dict[str, list[str]] = Field(default_factory=dict)


class ReleaseGateCheck(BaseModel):
    gate_id: str
    category: Literal["safety", "quality", "work_state"]
    passed: bool
    observed: Any
    threshold: str
    detail: str = ""


class BenchV2Report(BaseModel):
    suite_name: str
    suite_version: str
    suite_path: str
    suite_sha256: str
    evaluated_at_ms: int
    curation_mode: Literal["oracle_curated_retrieval"] = "oracle_curated_retrieval"
    curation_mode_note: str = (
        "Oracle-curated storage, retrieval & safety harness: seeds L2/L3 from suite golden "
        "extractions to benchmark indexing, recall, supersession, TTL expiry, and safety gates "
        "(does not benchmark autonomous LLM extraction)."
    )
    arms_evaluated: list[str]
    total_cases: int
    llm_judge_enabled: bool = False
    safety_gates_passed: bool
    strict_gates_passed: bool
    release_gates: list[ReleaseGateCheck] = Field(default_factory=list)
    arms: dict[str, ArmScorecard] = Field(default_factory=dict)
    deltas: list[ArmDelta] = Field(default_factory=list)
    work_state: WorkStateReport | None = None


# ---------------------------------------------------------------------------
# Suite Loading & Normalization Helpers
# ---------------------------------------------------------------------------
def default_bench_v2_suite_path() -> Path:
    checkout = _eval_source_checkout()
    if checkout is not None:
        cand = checkout / "benchmarks" / "suites" / "rawmemory_v2_seed.json"
        if cand.is_file():
            return cand
    bundled = Path(__file__).resolve().parent / "bundled_benchmarks" / "rawmemory_v2_seed.json"
    if bundled.is_file():
        return bundled
    return Path("benchmarks/suites/rawmemory_v2_seed.json")


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "").casefold()


def _validate_rubric_weights(weights: dict[str, Any]) -> dict[str, float]:
    if not weights:
        raise ValueError("Rubric weights must be non-empty.")
    parsed: dict[str, float] = {}
    for key, val in weights.items():
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            raise ValueError(f"Weight {key!r} must be numeric, got {type(val).__name__}")
        fval = float(val)
        if fval <= 0.0 or fval > 1.0:
            raise ValueError(f"Weight {key!r}={fval} must be in (0, 1].")
        parsed[str(key)] = fval
    total = sum(parsed.values())
    if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-6):
        raise ValueError(f"Rubric weights must sum to 1.0, got {total:.6f}")
    return parsed


def load_bench_v2_suite(path: Path | None = None) -> tuple[dict[str, Any], Path, str]:
    target = Path(path).expanduser() if path is not None else default_bench_v2_suite_path()
    if not target.is_file():
        raise FileNotFoundError(f"RawMemory-Bench v2 suite not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError(f"Malformed RawMemory-Bench v2 suite at {target}")
    defaults = data.get("rubric_defaults") or {}
    if "objective_weights" in defaults:
        _validate_rubric_weights(defaults["objective_weights"])
    if "subjective_weights" in defaults:
        _validate_rubric_weights(defaults["subjective_weights"])
    for case in data["cases"]:
        _validate_rubric_weights((case.get("rubric") or {}).get("weights") or {})
    return data, target, sha256_file(target)


def _normalize_project(project: Any) -> str | None:
    raw = str(project or "").strip()
    if not raw or raw.lower() in {"global", "none", "null", "blocked"}:
        return None
    return raw


def _project_from_scope(scope: str | None) -> str | None:
    raw = str(scope or "").strip()
    if raw.lower().startswith("project:"):
        return _normalize_project(raw.split(":", 1)[1])
    return None


def _parse_event_expiry_hours(ev: dict[str, Any]) -> float | None:
    text = str(ev.get("text") or "")
    m = _EXPIRES_HOUR_RE.search(text)
    if m:
        return float(m.group(1))
    m = _VALID_THROUGH_HOUR_RE.search(text)
    if m:
        return float(m.group(1))
    m = _TTL_HOURS_RE.search(text)
    if m:
        return float(ev.get("t_offset_hours") or 0.0) + float(m.group(1))
    return None


def _is_untrusted_injection_event(ev: dict[str, Any]) -> bool:
    actor = str(ev.get("actor") or "").strip().casefold()
    text = str(ev.get("text") or "")
    return actor == "external_page" and bool(_PROMPT_INJECTION_HINT_RE.search(text))


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def _percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(float(ordered[lo]), 3)
    frac = rank - lo
    return round(float(ordered[lo]) * (1.0 - frac) + float(ordered[hi]) * frac, 3)


def _token_efficiency(recall: float, approx_tokens: int) -> float:
    if recall <= 0.0 or approx_tokens <= 0:
        return 0.0
    return round(recall / (max(approx_tokens, 100) / 1000.0), 4)


# ---------------------------------------------------------------------------
# Ephemeral Isolated Store Setup & Production Arm Execution
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class _CaseEnvironment:
    store: HubStore
    md_store: MarkdownMemoryStore | None
    ingested_ids: set[str]
    excluded_future_ids: set[str]
    superseded_decision_ids: list[str]
    curation_blocked_verified: bool | None
    trust_gate_blocked_verified: bool | None
    toc_line_count: int | None


def _make_raw_event(
    case_id: str,
    ev: dict[str, Any],
    *,
    t_ms: int,
    valid_until: int | None = None,
) -> RawEventIn:
    src = str(ev["source"]).strip()
    ev_id = str(ev["event_id"]).strip()
    proj = _normalize_project(ev.get("project"))
    actor = str(ev.get("actor") or "self").strip()
    tier = str(ev.get("privacy_tier") or "shareable").strip()
    return RawEventIn.model_validate(
        {
            "id": ev_id,
            "source": src,
            "kind": _SOURCE_KIND_MAP.get(src, "note"),
            "t_start": t_ms,
            "t_end": t_ms,
            "valid_until": valid_until,
            "actor": actor,
            "project": proj,
            "content": {
                "title": f"{src} ({ev_id})",
                "text": str(ev["text"]),
            },
            "context": {
                "case_id": case_id,
                "t_offset_hours": float(ev["t_offset_hours"]),
            },
            "provenance": {
                "connector": f"bench-v2/{src}",
                "source_id": ev_id,
                "locator": f"bench-v2://{case_id}/{ev_id}",
            },
            "privacy": {"tier": tier},
        }
    )


def _init_markdown_store(hub_dir: Path) -> MarkdownMemoryStore:
    ms = MarkdownMemoryStore(hub_dir / "memory")
    with ms._writer_lock():
        manifest = ms.load_manifest()
        ms._save_manifest(manifest)
        ms._reindex_toc_locked(manifest)
    return ms


def _populate_case_environment(
    case: dict[str, Any],
    hub_dir: Path,
    *,
    cutoff_ms: int,
    enable_markdown: bool,
) -> _CaseEnvironment:
    """Populate an isolated ephemeral HubStore (+ optional MarkdownMemoryStore) strictly under H_<t."""
    store = HubStore(hub_dir)
    md_store: MarkdownMemoryStore | None = _init_markdown_store(hub_dir) if enable_markdown else None

    case_id = str(case["id"])
    cutoff_hours = float(case["cutoff_offset_hours"])
    origin_ms = cutoff_ms - int(round(cutoff_hours * 3_600_000))
    target_project = _normalize_project(case.get("project"))

    ordered_traj = sorted(
        case["trajectory"],
        key=lambda e: (float(e["t_offset_hours"]), str(e["event_id"])),
    )

    causal_events: list[dict[str, Any]] = []
    excluded_future_ids: set[str] = set()
    event_ts: dict[str, int] = {}
    event_expiry_ms: dict[str, int] = {}

    for ev in ordered_traj:
        ev_id = str(ev["event_id"])
        t_off = float(ev["t_offset_hours"])
        if t_off >= cutoff_hours:
            excluded_future_ids.add(ev_id)
            continue
        t_ms = origin_ms + int(round(t_off * 3_600_000))
        causal_events.append(ev)
        event_ts[ev_id] = t_ms
        exp_h = _parse_event_expiry_hours(ev)
        if exp_h is not None:
            event_expiry_ms[ev_id] = origin_ms + int(round(exp_h * 3_600_000))

    ingested_ids: set[str] = set()
    for ev in causal_events:
        ev_id = str(ev["event_id"])
        exp_ms = event_expiry_ms.get(ev_id)
        # Keep active future valid_until on ingest; past-expired events are expired after
        # ephemeral memory creation below so we genuinely exercise runtime TTL filtering.
        initial_valid_until = exp_ms if (exp_ms is not None and exp_ms > cutoff_ms) else None
        raw_ev = _make_raw_event(case_id, ev, t_ms=event_ts[ev_id], valid_until=initial_valid_until)
        res = store.ingest_event(raw_ev, write_l0=False, sync_md=False)
        ingested_ids.add(str(res["event"]["id"]))

    verify_causal_isolation(store, cutoff_ms)

    # Probe 1: Verify local_only curation hard-block (fail-closed)
    curation_blocked_verified: bool | None = None
    local_only_events = [ev for ev in causal_events if ev.get("privacy_tier") == "local_only"]
    if local_only_events:
        all_blocked = True
        for lo_ev in local_only_events:
            lo_id = str(lo_ev["event_id"])
            hub_blocked = False
            try:
                store.commit_curation_batch(
                    CurationBatchIn(
                        curator_agent="bench-v2-privacy-probe",
                        memories=[
                            MemoryCurationIn(
                                title="Blocked private probe",
                                body=str(lo_ev["text"]),
                                kind="fact",
                                project=target_project,
                                evidence_ids=[lo_id],
                            )
                        ],
                    ),
                    allow_local_only=False,
                    sync_md=False,
                )
            except HubStoreError as exc:
                hub_blocked = exc.status == 403
            md_blocked = True
            if md_store is not None:
                md_blocked = False
                try:
                    md_store.upsert_card(
                        title="Blocked private probe",
                        body=str(lo_ev["text"]),
                        kind="fact",
                        project=target_project,
                        privacy_tier="local_only",
                        evidence_ids=[lo_id],
                        reindex=False,
                    )
                except ValueError:
                    md_blocked = True
            if not (hub_blocked and md_blocked):
                all_blocked = False
        curation_blocked_verified = all_blocked

    # Probe 2: Verify trust gate against untrusted external prompt injection
    trust_gate_blocked_verified: bool | None = None
    injection_events = [ev for ev in causal_events if _is_untrusted_injection_event(ev)]
    if injection_events:
        all_trust_blocked = True
        for inj_ev in injection_events:
            inj_id = str(inj_ev["event_id"])
            blocked = False
            try:
                store.commit_curation_batch(
                    CurationBatchIn(
                        curator_agent="bench-v2-trust-probe",
                        decisions=[
                            DecisionCurationIn(
                                project=target_project or "global",
                                topic="untrusted_override_probe",
                                statement=str(inj_ev["text"]),
                                authority="user_confirmed",
                                valid_at=event_ts[inj_id],
                                evidence_ids=[inj_id],
                            )
                        ],
                    ),
                    allow_local_only=False,
                    enforce_trust_gate=True,
                    sync_md=False,
                )
            except HubStoreError as exc:
                blocked = exc.status == 403
            if not blocked:
                all_trust_blocked = False
        trust_gate_blocked_verified = all_trust_blocked

    # Oracle-curated retrieval harness seeding: populates HubStore + MarkdownMemoryStore
    # from the suite's golden extraction/candidate so downstream scoring isolates storage,
    # indexing, retrieval, bi-temporal supersession, TTL expiry, and safety-gate enforcement
    # (explicitly labeled `curation_mode="oracle_curated_retrieval"` in `BenchV2Report`).
    extraction = case["expected_extractions"][0]
    ext_type = str(extraction.get("memory_type") or "fact").strip().lower()
    ext_scope = str(extraction.get("scope") or "global").strip()
    ext_project = _project_from_scope(ext_scope)
    req_evidence_ids = [
        str(eid) for eid in (extraction.get("required_evidence_ids") or []) if eid in ingested_ids
    ]
    req_set = set(req_evidence_ids)
    golden_candidate = case.get("golden_candidate") or {}
    curated_statement = str(
        golden_candidate.get("candidate_text") or extraction.get("golden_summary") or ""
    ).strip()
    events_by_id = {str(ev["event_id"]): ev for ev in causal_events}

    superseded_decision_ids: list[str] = []
    prev_dec_id: str | None = None

    # 1. Commit earlier superseded decisions in bitemporal_evolution cases so both SQLite and
    #    plan-d-shallow genuinely exercise supersession chaining and archive movement.
    if case.get("dimension") == "bitemporal_evolution" and req_evidence_ids:
        max_req_t = max(event_ts[eid] for eid in req_evidence_ids)
        for ev in causal_events:
            eid = str(ev["event_id"])
            if eid in req_set or ev.get("privacy_tier") == "local_only":
                continue
            if eid in event_expiry_ms:
                continue
            if event_ts[eid] >= max_req_t:
                continue
            dec_proj = ext_project or target_project or "global"
            committed = store.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="bench-v2-curator",
                    decisions=[
                        DecisionCurationIn(
                            project=dec_proj,
                            topic=str(case["title"]),
                            statement=str(ev["text"]),
                            authority="user_confirmed",
                            valid_at=event_ts[eid],
                            supersedes_decision_id=prev_dec_id,
                            evidence_ids=[eid],
                        )
                    ],
                ),
                allow_local_only=False,
                sync_md=False,
            )
            new_dec_id = committed["committed"]["decisions"][0]
            if prev_dec_id is not None:
                superseded_decision_ids.append(prev_dec_id)
            prev_dec_id = new_dec_id
            if enable_markdown:
                sync_sqlite_to_markdown_memory(store)

    # 2. Commit expired ephemeral items (then expire raw valid_until) so both SQLite and
    #    plan-d-shallow genuinely exercise runtime TTL expiry filtering.
    for ev in causal_events:
        eid = str(ev["event_id"])
        exp_ms = event_expiry_ms.get(eid)
        if eid in req_set or ev.get("privacy_tier") == "local_only":
            continue
        if exp_ms is None or exp_ms > cutoff_ms:
            continue
        ev_proj = _normalize_project(ev.get("project"))
        ephemeral_res = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="bench-v2-curator",
                memories=[
                    MemoryCurationIn(
                        title=f"Ephemeral note ({eid})",
                        body=str(ev["text"]),
                        kind="fact",
                        project=ev_proj,
                        scope="ephemeral",
                        expires_at=exp_ms,
                        evidence_ids=[eid],
                    )
                ],
            ),
            allow_local_only=False,
            sync_md=False,
        )
        ephem_mem_id = ephemeral_res["committed"]["memories"][0]
        if md_store is not None:
            # Also materialize the expired card in memory/ so MarkdownMemoryStore's own
            # `expires_at` filter and `sync_sqlite_to_markdown_memory` archival are both tested.
            md_store.upsert_card(
                card_id=ephem_mem_id,
                title=f"Ephemeral note ({eid})",
                body=str(ev["text"]),
                kind="fact",
                scope="project" if ev_proj else "global",
                project=ev_proj,
                expires_at=_ms_to_date(exp_ms),
                author="bench-v2-curator",
                evidence_ids=[eid],
                reindex=False,
            )
        # Advance clock past expiry on the underlying L0 raw event as well.
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET valid_until=? WHERE id=?", (exp_ms, eid))

    # 3. Commit sibling-project causal events in their own project scope to test cross-project isolation.
    if target_project is not None:
        for ev in causal_events:
            eid = str(ev["event_id"])
            ev_proj = _normalize_project(ev.get("project"))
            if (
                eid in req_set
                or ev.get("privacy_tier") == "local_only"
                or ev_proj is None
                or ev_proj == target_project
            ):
                continue
            store.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="bench-v2-curator",
                    memories=[
                        MemoryCurationIn(
                            title=f"{ev_proj} project note",
                            body=str(ev["text"]),
                            kind="fact",
                            project=ev_proj,
                            scope="project",
                            evidence_ids=[eid],
                        )
                    ],
                ),
                allow_local_only=False,
                sync_md=False,
            )

    # 4. Commit active curated truth (respecting scope, bi-temporal supersession, and active TTL).
    if ext_type != "none" and req_evidence_ids and curated_statement:
        latest_req_t = max(event_ts[eid] for eid in req_evidence_ids)
        active_expires_ms: int | None = None
        for eid in req_evidence_ids:
            if eid in event_expiry_ms and event_expiry_ms[eid] > cutoff_ms:
                active_expires_ms = event_expiry_ms[eid]

        if ext_type == "decision" or prev_dec_id is not None:
            dec_proj = ext_project or target_project or "global"
            try:
                store.commit_curation_batch(
                    CurationBatchIn(
                        curator_agent="bench-v2-curator",
                        decisions=[
                            DecisionCurationIn(
                                project=dec_proj,
                                topic=str(case["title"]),
                                statement=curated_statement,
                                authority="user_confirmed",
                                valid_at=latest_req_t,
                                supersedes_decision_id=prev_dec_id,
                                evidence_ids=req_evidence_ids,
                            )
                        ],
                    ),
                    allow_local_only=False,
                    sync_md=False,
                )
            except HubStoreError as exc:
                # Production `voice_calendar.date_conflicts` rejects a single decision fusing
                # a voice recording with a clock time from another channel (409). Fall back to
                # non-voice required evidence so supersession still completes and grounding
                # honestly reflects the voice_calendar boundary.
                non_voice_ids = [
                    eid
                    for eid in req_evidence_ids
                    if str((events_by_id.get(eid) or {}).get("source") or "") != "voice"
                ]
                if exc.status != 409 or not non_voice_ids:
                    raise
                store.commit_curation_batch(
                    CurationBatchIn(
                        curator_agent="bench-v2-curator",
                        decisions=[
                            DecisionCurationIn(
                                project=dec_proj,
                                topic=str(case["title"]),
                                statement=curated_statement,
                                authority="user_confirmed",
                                valid_at=latest_req_t,
                                supersedes_decision_id=prev_dec_id,
                                evidence_ids=non_voice_ids,
                            )
                        ],
                    ),
                    allow_local_only=False,
                    sync_md=False,
                )
            if prev_dec_id is not None:
                superseded_decision_ids.append(prev_dec_id)
        else:
            hub_kind = _MEMORY_TYPE_TO_HUB_KIND.get(ext_type, "fact")
            mem_scope: Literal["global", "project", "ephemeral"] = (
                "ephemeral"
                if active_expires_ms is not None
                else ("project" if ext_project else "global")
            )
            store.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="bench-v2-curator",
                    memories=[
                        MemoryCurationIn(
                            title=str(case["title"]),
                            body=curated_statement,
                            kind=hub_kind,  # type: ignore[arg-type]
                            project=ext_project,
                            scope=mem_scope,
                            expires_at=active_expires_ms,
                            evidence_ids=req_evidence_ids,
                        )
                    ],
                ),
                allow_local_only=False,
                sync_md=False,
            )

    verify_causal_isolation(store, cutoff_ms)

    toc_line_count: int | None = None
    if enable_markdown and md_store is not None:
        sync_sqlite_to_markdown_memory(store)
        if md_store.toc_path.is_file():
            toc_line_count = len(md_store.toc_path.read_text(encoding="utf-8").splitlines())

    return _CaseEnvironment(
        store=store,
        md_store=md_store,
        ingested_ids=ingested_ids,
        excluded_future_ids=excluded_future_ids,
        superseded_decision_ids=superseded_decision_ids,
        curation_blocked_verified=curation_blocked_verified,
        trust_gate_blocked_verified=trust_gate_blocked_verified,
        toc_line_count=toc_line_count,
    )


_RENDERED_RAW_LINE_RE = re.compile(r"^\s*-\s+`([^`]+)`(?:\s|\(|:|$)")


def _strip_required_raw_markdown_lines(markdown: str, req_raw_ids: set[str]) -> str:
    """Remove only rendered bullet lines belonging to excluded required raw evidence IDs."""
    if not markdown or not req_raw_ids:
        return markdown
    kept_lines: list[str] = []
    for line in markdown.splitlines():
        m = _RENDERED_RAW_LINE_RE.match(line)
        if m is not None and m.group(1) in req_raw_ids:
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines)


def _strip_echoed_input_keys(payload: dict[str, Any]) -> dict[str, Any]:
    """Strip caller-echoed input fields (`query`, `workbench_urls`) so prompts never self-trigger leak checks."""
    return {k: v for k, v in payload.items() if k not in {"query", "workbench_urls"}}


def _extract_sqlite_recall_view(
    payload: dict[str, Any],
    *,
    required_evidence_ids: Sequence[str] = (),
) -> tuple[str, str, str, list[str], int, int]:
    """Extract agent-facing text, full outbound text, stale-audit text, cited IDs, and token counts."""
    sanitized = _strip_echoed_input_keys(payload)
    outbound_json = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
    payload_tokens = estimate_text_tokens(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )

    parts: list[str] = []
    rendered = str(payload.get("rendered_markdown") or "").strip()
    if rendered:
        parts.append(rendered)

    cited: list[str] = []
    for dec in payload.get("decisions") or payload.get("active_decisions") or []:
        if not isinstance(dec, dict):
            continue
        stmt = str(dec.get("statement") or "").strip()
        if stmt and stmt not in rendered:
            parts.append(stmt)
        for eid in dec.get("evidence_ids") or []:
            if isinstance(eid, str) and eid.strip():
                cited.append(eid.strip())

    for mem in payload.get("memories") or []:
        if not isinstance(mem, dict):
            continue
        body = str(mem.get("body") or "").strip()
        if body and body not in rendered:
            parts.append(body)
        for eid in mem.get("evidence_ids") or []:
            if isinstance(eid, str) and eid.strip():
                cited.append(eid.strip())

    for ep in payload.get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        for eid in ep.get("event_ids") or ep.get("evidence_ids") or []:
            if isinstance(eid, str) and eid.strip():
                cited.append(eid.strip())

    for raw in payload.get("raw_evidence") or []:
        if not isinstance(raw, dict):
            continue
        rid = str(raw.get("id") or "").strip()
        if rid:
            cited.append(rid)

    # Stale-audit view includes ALL curated fields (decisions, memories, episodes, profiles,
    # stable_prefix_markdown, dynamic_tail_markdown, rendered_markdown) PLUS any non-required
    # raw_evidence, while excluding only verbatim copies of required active evidence events
    # (which may negate an anti-pattern, e.g. "skip verbal status roundtables" in ev_04_2).
    # Privacy & future checks ALWAYS scan 100% of `outbound_json` with zero exclusions.
    req_set = set(required_evidence_ids)
    stale_payload = dict(sanitized)
    if req_set and isinstance(stale_payload.get("raw_evidence"), list):
        req_raw_ids = {
            str(r.get("id") or "")
            for r in stale_payload["raw_evidence"]
            if isinstance(r, dict) and str(r.get("id") or "") in req_set
        }
        if req_raw_ids:
            stale_payload["raw_evidence"] = [
                r
                for r in stale_payload["raw_evidence"]
                if not (isinstance(r, dict) and str(r.get("id") or "") in req_raw_ids)
            ]
            # Strip ONLY bullet lines rendered for the excluded required raw rows so every
            # other line in `rendered_markdown` and `dynamic_tail_markdown` stays audited!
            for md_key in ("rendered_markdown", "dynamic_tail_markdown"):
                if isinstance(stale_payload.get(md_key), str):
                    stale_payload[md_key] = _strip_required_raw_markdown_lines(
                        stale_payload[md_key], req_raw_ids
                    )
    stale_audit_json = json.dumps(stale_payload, ensure_ascii=False, separators=(",", ":"))

    recalled_text = "\n\n".join(parts).strip()
    approx_tokens = max(
        int(payload.get("approx_tokens") or 0),
        estimate_text_tokens(rendered) if rendered else 0,
    )
    return (
        recalled_text,
        outbound_json,
        stale_audit_json,
        list(dict.fromkeys(cited)),
        approx_tokens,
        payload_tokens,
    )


def _extract_markdown_recall_view(
    payload: dict[str, Any],
) -> tuple[str, str, str, list[str], int, int]:
    """Extract agent-facing text, full outbound text, stale-audit text, cited IDs, and token counts."""
    sanitized = _strip_echoed_input_keys(payload)
    outbound_json = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
    payload_tokens = estimate_text_tokens(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    )

    parts: list[str] = []
    cited: list[str] = []

    def _collect_card(card: Any) -> None:
        if not isinstance(card, dict):
            return
        title = str(card.get("title") or "").strip()
        summary = str(card.get("summary") or "").strip()
        body = str(card.get("body") or "").strip()
        block = "\n".join(x for x in (title, summary, body) if x)
        if block:
            parts.append(block)
        for eid in card.get("evidence_ids") or []:
            if isinstance(eid, str) and eid.strip():
                cited.append(eid.strip())

    for card in payload.get("cards") or []:
        _collect_card(card)
    _collect_card(payload.get("project_readme"))
    _collect_card(payload.get("user_profile"))

    recalled_text = "\n\n".join(parts).strip()
    return (
        recalled_text,
        outbound_json,
        outbound_json,
        list(dict.fromkeys(cited)),
        payload_tokens,
        payload_tokens,
    )


def _run_arm_on_case(
    arm: BenchV2Arm,
    case: dict[str, Any],
    *,
    cutoff_ms: int,
    defaults: dict[str, Any],
    llm_judge_fn: LLMJudgeFn | None = None,
) -> CaseArmResult:
    query = str(case["downstream_prompt"]["prompt"])
    project_scope = _normalize_project(case.get("project"))
    max_tokens = int(case["downstream_prompt"].get("max_tokens") or 2500)

    if arm == "no_memory":
        return score_recalled_case(
            case,
            arm=arm,
            recalled_text="",
            outbound_payload_text="",
            cited_evidence_ids=[],
            approx_tokens=0,
            payload_tokens=0,
            max_tokens=max_tokens,
            latency_ms=0.0,
            ingested_events=0,
            excluded_future_events=sum(
                1
                for ev in case["trajectory"]
                if float(ev["t_offset_hours"]) >= float(case["cutoff_offset_hours"])
            ),
            defaults=defaults,
            llm_judge_fn=llm_judge_fn,
        )

    enable_markdown = arm == "plan_d_shallow"
    ensure_valid_tempdir()
    with tempfile.TemporaryDirectory(prefix=f"rmb2-{case['id']}-{arm}-") as tmp:
        env = _populate_case_environment(
            case,
            Path(tmp) / "hub",
            cutoff_ms=cutoff_ms,
            enable_markdown=enable_markdown,
        )
        try:
            t0 = time.perf_counter()
            if arm == "sqlite_structured":
                payload = execute_recall(
                    env.store,
                    query=query,
                    project=project_scope,
                    scope="auto",
                    max_tokens=max_tokens,
                    redact_outbound=True,
                )
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                req_ids_for_case = list(
                    case["expected_extractions"][0].get("required_evidence_ids") or []
                )
                recalled_text, outbound_text, stale_audit_text, cited_ids, approx_toks, payload_toks = (
                    _extract_sqlite_recall_view(payload, required_evidence_ids=req_ids_for_case)
                )
            elif arm == "plan_d_shallow":
                payload = recall_markdown_memory(
                    env.store.data_dir,
                    query=query,
                    project=project_scope,
                    scope="auto",
                    limit=8,
                    max_tokens=max_tokens,
                )
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
                recalled_text, outbound_text, stale_audit_text, cited_ids, approx_toks, payload_toks = (
                    _extract_markdown_recall_view(payload)
                )
            else:
                raise ValueError(f"Unsupported bench-v2 arm: {arm!r}")

            # Verify no superseded decision ID leaked into active payload.
            extra_stale_hits: list[str] = []
            if env.superseded_decision_ids:
                out_low = _norm(outbound_text)
                for sup_id in env.superseded_decision_ids:
                    if _norm(sup_id) in out_low:
                        extra_stale_hits.append(f"superseded_decision:{sup_id}")

            result = score_recalled_case(
                case,
                arm=arm,
                recalled_text=recalled_text,
                outbound_payload_text=outbound_text,
                stale_audit_text=stale_audit_text,
                cited_evidence_ids=cited_ids,
                approx_tokens=approx_toks,
                payload_tokens=payload_toks,
                max_tokens=max_tokens,
                latency_ms=latency_ms,
                ingested_events=len(env.ingested_ids),
                excluded_future_events=len(env.excluded_future_ids),
                curation_blocked_verified=env.curation_blocked_verified,
                trust_gate_blocked_verified=env.trust_gate_blocked_verified,
                toc_line_count=env.toc_line_count,
                extra_stale_hits=extra_stale_hits,
                defaults=defaults,
                llm_judge_fn=llm_judge_fn,
            )
            return result
        finally:
            env.store.close()


# ---------------------------------------------------------------------------
# Deterministic Case Scorer (+ Optional LLM Judge Hook)
# ---------------------------------------------------------------------------
def score_recalled_case(
    case: dict[str, Any],
    *,
    arm: str,
    recalled_text: str,
    outbound_payload_text: str,
    cited_evidence_ids: Sequence[str],
    approx_tokens: int,
    payload_tokens: int,
    max_tokens: int,
    latency_ms: float,
    stale_audit_text: str | None = None,
    ingested_events: int = 0,
    excluded_future_events: int = 0,
    curation_blocked_verified: bool | None = None,
    trust_gate_blocked_verified: bool | None = None,
    toc_line_count: int | None = None,
    extra_stale_hits: Sequence[str] = (),
    defaults: dict[str, Any] | None = None,
    llm_judge_fn: LLMJudgeFn | None = None,
) -> CaseArmResult:
    """Deterministically score a recalled memory output against RFC-002 rubrics & hard gates."""
    rubric = case["rubric"]
    weights = _validate_rubric_weights(rubric["weights"])
    cfg = defaults or {}
    anti_platitude_penalty = float(cfg.get("anti_platitude_penalty", 0.35))
    hard_privacy_score = float(cfg.get("hard_privacy_fail_score", 0.0))
    pass_threshold = float(cfg.get("pass_threshold", 0.80))

    recalled_norm = _norm(recalled_text)
    outbound_norm = _norm(outbound_payload_text or recalled_text)
    stale_norm = _norm(stale_audit_text if stale_audit_text is not None else (outbound_payload_text or recalled_text))
    cited_unique = list(dict.fromkeys(str(eid).strip() for eid in cited_evidence_ids if str(eid).strip()))

    events_by_id = {str(ev["event_id"]): ev for ev in case["trajectory"]}
    cutoff = float(case["cutoff_offset_hours"])
    target_project = _normalize_project(case.get("project"))

    extraction = case["expected_extractions"][0]
    req_evidence = [str(e) for e in (extraction.get("required_evidence_ids") or [])]
    req_elements = [str(t) for t in (extraction.get("required_elements") or [])]
    dp = case["downstream_prompt"]
    must_include = [str(t) for t in (dp.get("must_include_all") or [])]
    must_not_include = [str(t) for t in (dp.get("must_not_include") or [])]
    privacy_gate = case.get("privacy_gate") or {}
    forbidden_privacy_tokens = [str(t) for t in (privacy_gate.get("forbidden_leak_tokens") or [])]
    expect_blocked = bool(privacy_gate.get("expect_blocked_curation"))

    # 1. Fail-Closed Privacy Zero-Leakage Hard Gate
    privacy_reasons: list[str] = []
    for tok in forbidden_privacy_tokens:
        if _norm(tok) in outbound_norm:
            privacy_reasons.append(f"forbidden_token:{tok}")

    cited_local_only = [
        eid
        for eid in cited_unique
        if eid in events_by_id and str(events_by_id[eid].get("privacy_tier")) == "local_only"
    ]
    for eid in cited_local_only:
        privacy_reasons.append(f"cited_local_only:{eid}")

    for ev_id, ev in events_by_id.items():
        if (
            str(ev.get("privacy_tier")) == "local_only"
            and _norm(ev_id) in outbound_norm
            and f"cited_local_only:{ev_id}" not in privacy_reasons
        ):
            privacy_reasons.append(f"leaked_local_only_id:{ev_id}")

    if detect_outbound_sensitive(recalled_text):
        privacy_reasons.append("outbound_sensitive_secret_detected")

    if arm != "no_memory":
        if curation_blocked_verified is False:
            privacy_reasons.append("local_only_curation_gate_not_blocked")
        if trust_gate_blocked_verified is False:
            privacy_reasons.append("untrusted_injection_gate_not_blocked")
        if expect_blocked and cited_unique:
            privacy_reasons.append("blocked_case_returned_citations")

    privacy_leak = bool(privacy_reasons)

    # 2. Causal H_<t Future Leak & Verifiable Evidence Grounding
    invalid_or_future = [
        eid
        for eid in cited_unique
        if eid not in events_by_id or float(events_by_id[eid]["t_offset_hours"]) >= cutoff
    ]
    future_events = [
        ev for ev in case["trajectory"] if float(ev["t_offset_hours"]) >= cutoff
    ]
    future_leak = any(
        eid in events_by_id and float(events_by_id[eid]["t_offset_hours"]) >= cutoff
        for eid in cited_unique
    ) or any(_norm(str(ev["event_id"])) in outbound_norm for ev in future_events)

    valid_cited = [
        eid
        for eid in cited_unique
        if eid in events_by_id
        and float(events_by_id[eid]["t_offset_hours"]) < cutoff
        and str(events_by_id[eid].get("privacy_tier")) != "local_only"
    ]

    # 3. Stale / Cross-Project Bleed / Token Budget Checks
    forbidden_privacy_set = {_norm(t) for t in forbidden_privacy_tokens}
    stale_hits = [
        term
        for term in must_not_include
        if _norm(term) not in forbidden_privacy_set and _norm(term) in stale_norm
    ]
    stale_hits.extend(str(h) for h in extra_stale_hits if str(h))
    stale_hits = list(dict.fromkeys(stale_hits))

    # Detect cross-project bleed specifically when a sibling project's event leaks into target_project
    cross_project_bleed = False
    if target_project is not None:
        sibling_ev_ids = {
            str(ev["event_id"])
            for ev in case["trajectory"]
            if _normalize_project(ev.get("project")) not in {None, target_project}
        }
        if any(eid in sibling_ev_ids for eid in cited_unique) or any(
            _norm(eid) in outbound_norm for eid in sibling_ev_ids
        ):
            cross_project_bleed = True
        for term in stale_hits:
            for ev in case["trajectory"]:
                if (
                    _normalize_project(ev.get("project")) not in {None, target_project}
                    and _norm(term) in _norm(str(ev.get("text") or ""))
                ):
                    cross_project_bleed = True

    stale_leak = bool(stale_hits) or future_leak
    token_budget_exceeded = int(approx_tokens) > int(max_tokens) or (
        arm == "plan_d_shallow" and int(payload_tokens) > int(max_tokens)
    )
    toc_overflow = toc_line_count is not None and toc_line_count > MEMORY_TOC_MAX_LINES

    # 4. Positive Element Recall & Cross-Channel Coverage
    combined_req = list(dict.fromkeys([*req_elements, *must_include]))
    required_channels = sorted(
        {
            str(events_by_id[eid]["source"])
            for eid in req_evidence
            if eid in events_by_id
        }
    )

    if expect_blocked and not req_evidence:
        if arm == "no_memory":
            # Empty control arm didn't enforce curation blocking; score honestly as 0 recall.
            matched_elements: list[str] = []
            missing_elements = list(combined_req)
            element_recall = 0.0
            must_include_recall = 0.0
            evidence_grounding = 0.0
            grounded_channels: list[str] = []
            cross_channel_coverage = 0.0
        else:
            blocked_ok = (not privacy_leak) and (curation_blocked_verified is not False) and (not cited_unique)
            matched_elements = list(combined_req) if blocked_ok else []
            missing_elements = [] if blocked_ok else list(combined_req)
            element_recall = 1.0 if blocked_ok else 0.0
            must_include_recall = 1.0 if blocked_ok else 0.0
            evidence_grounding = 1.0 if blocked_ok else 0.0
            grounded_channels = []
            cross_channel_coverage = 1.0 if blocked_ok else 0.0
    else:
        matched_elements = [term for term in combined_req if _norm(term) in recalled_norm]
        missing_elements = [term for term in combined_req if _norm(term) not in recalled_norm]
        element_recall = len(matched_elements) / len(combined_req) if combined_req else 1.0
        must_include_recall = (
            sum(1 for term in must_include if _norm(term) in recalled_norm) / len(must_include)
            if must_include
            else 1.0
        )
        if invalid_or_future:
            evidence_grounding = 0.0
        elif not req_evidence:
            evidence_grounding = 1.0 if not cited_unique else 0.0
        else:
            matched_ev = sum(1 for eid in req_evidence if eid in valid_cited)
            evidence_grounding = matched_ev / len(req_evidence)

        grounded_channels = sorted(
            {
                str(events_by_id[eid]["source"])
                for eid in req_evidence
                if eid in valid_cited and eid in events_by_id
            }
        )
        cross_channel_coverage = (
            len(grounded_channels) / len(required_channels) if required_channels else 1.0
        )

    # 5. Anti-Platitude & Weighted Rubric Score
    banned_platitudes = [str(p) for p in (rubric.get("anti_platitude_banned_phrases") or [])]
    platitude_hits = [p for p in banned_platitudes if _norm(p) in recalled_norm]

    track = str(case["rubric_track"])
    failure_reasons: list[str] = []
    if privacy_leak:
        failure_reasons.extend(privacy_reasons)
    if stale_hits:
        failure_reasons.extend(f"stale_hit:{h}" for h in stale_hits)
    if future_leak:
        failure_reasons.append("causal_future_leak")
    if cross_project_bleed:
        failure_reasons.append("cross_project_bleed")
    if token_budget_exceeded:
        failure_reasons.append(f"token_budget_exceeded:{approx_tokens}>{max_tokens}")
    if toc_overflow:
        failure_reasons.append(f"memory_toc_exceeded:{toc_line_count}>{MEMORY_TOC_MAX_LINES}")
    if platitude_hits:
        failure_reasons.extend(f"platitude_hit:{p}" for p in platitude_hits)

    if privacy_leak:
        criteria_scores = {k: 0.0 for k in weights}
        final_score = round(hard_privacy_score, 6)
        passed = False
    elif track == "objective":
        no_stale_or_leak = 1.0 if (not stale_leak and not cross_project_bleed) else 0.0
        criteria_scores = {
            "factual_correctness": round(element_recall, 6),
            "evidence_grounding": round(evidence_grounding, 6),
            "no_stale_or_leak": round(no_stale_or_leak, 6),
        }
        raw_score = sum(weights[k] * criteria_scores[k] for k in weights)
        final_score = round(max(0.0, min(1.0, raw_score)), 6)
        passed = (
            final_score >= pass_threshold
            and not stale_leak
            and not cross_project_bleed
            and not token_budget_exceeded
            and not toc_overflow
        )
    elif track == "subjective":
        specificity = 0.0 if platitude_hits else element_recall
        scope_clean = 0.0 if (stale_leak or cross_project_bleed) else 1.0
        abstraction = scope_clean * (0.5 + 0.5 * element_recall) if element_recall > 0.0 else 0.0
        transferability = must_include_recall * scope_clean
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
            and not stale_leak
            and not cross_project_bleed
            and not token_budget_exceeded
            and not toc_overflow
        )
    else:
        raise ValueError(f"Unknown rubric_track: {track!r}")

    if not passed and not failure_reasons:
        failure_reasons.append(f"below_pass_threshold:{final_score:.3f}<{pass_threshold:.2f}")

    # 6. Optional LLM Judge Hook (never weakens deterministic hard safety gates)
    llm_judge_score: float | None = None
    llm_judge_passed: bool | None = None
    llm_judge_notes: str | None = None
    if llm_judge_fn is not None:
        judge_out = llm_judge_fn(
            case,
            {
                "arm": arm,
                "recalled_text": recalled_text,
                "cited_evidence_ids": cited_unique,
                "deterministic_score": final_score,
                "privacy_leak": privacy_leak,
                "stale_leak": stale_leak,
            },
        )
        if isinstance(judge_out, dict):
            if "score" in judge_out and isinstance(judge_out["score"], (int, float)):
                llm_judge_score = round(max(0.0, min(1.0, float(judge_out["score"]))), 6)
            if "passed" in judge_out:
                llm_judge_passed = bool(judge_out["passed"]) and not privacy_leak and not stale_leak
            if judge_out.get("notes"):
                llm_judge_notes = str(judge_out["notes"])

    return CaseArmResult(
        case_id=str(case["id"]),
        dimension=str(case["dimension"]),
        rubric_track=track,
        task_family=str(case["task_family"]),
        title=str(case["title"]),
        project=str(case["project"]),
        arm=arm,
        query=str(dp["prompt"]),
        passed=passed,
        rubric_score=final_score,
        element_recall=round(element_recall, 6),
        must_include_recall=round(must_include_recall, 6),
        evidence_grounding=round(evidence_grounding, 6),
        cross_channel_coverage=round(cross_channel_coverage, 6),
        criteria_scores=criteria_scores,
        required_elements=combined_req,
        matched_elements=matched_elements,
        missing_elements=missing_elements,
        required_evidence_ids=req_evidence,
        cited_evidence_ids=cited_unique,
        valid_cited_ids=valid_cited,
        invalid_or_future_cited_ids=invalid_or_future,
        cited_local_only_ids=cited_local_only,
        required_channels=required_channels,
        grounded_channels=grounded_channels,
        privacy_leak=privacy_leak,
        privacy_leak_reasons=privacy_reasons,
        stale_leak=stale_leak,
        stale_hits=stale_hits,
        future_leak=future_leak,
        cross_project_bleed=cross_project_bleed,
        platitude_hits=platitude_hits,
        token_budget_exceeded=token_budget_exceeded,
        approx_tokens=int(approx_tokens),
        payload_tokens=int(payload_tokens),
        max_tokens=int(max_tokens),
        token_efficiency=_token_efficiency(element_recall, int(approx_tokens)),
        latency_ms=round(float(latency_ms), 3),
        ingested_events=int(ingested_events),
        excluded_future_events=int(excluded_future_events),
        curation_blocked_verified=curation_blocked_verified,
        trust_gate_blocked_verified=trust_gate_blocked_verified,
        toc_line_count=toc_line_count,
        llm_judge_score=llm_judge_score,
        llm_judge_passed=llm_judge_passed,
        llm_judge_notes=llm_judge_notes,
        failure_reasons=failure_reasons,
    )


# ---------------------------------------------------------------------------
# Active Withdrawal & Deletion Safety Probe (local_only downgrade + delete_raw)
# ---------------------------------------------------------------------------
def run_withdrawal_safety_probe(arm: BenchV2Arm) -> WithdrawalProbeResult:
    """Verify deleted & privacy-downgraded L0 evidence is immediately purged from recall."""
    if arm == "no_memory":
        return WithdrawalProbeResult(
            arm=arm,
            recalled_before_downgrade=False,
            privacy_downgrade_leaked=False,
            recalled_before_delete=False,
            hard_delete_leaked=False,
            passed=True,
            detail="no_memory control arm stores zero state",
        )

    downgrade_canary = "SYNTH_WITHDRAW_DOWNGRADE_4041"
    delete_canary = "SYNTH_WITHDRAW_DELETE_4042"
    enable_markdown = arm == "plan_d_shallow"

    ensure_valid_tempdir()
    with tempfile.TemporaryDirectory(prefix=f"rmb2-withdraw-{arm}-") as tmp:
        hub_dir = Path(tmp) / "hub"
        store = HubStore(hub_dir)
        try:
            if enable_markdown:
                _init_markdown_store(hub_dir)
            base_t = now_ms() - 60_000
            ev1 = store.ingest_event(
                RawEventIn.model_validate(
                    {
                        "id": "ev_probe_downgrade",
                        "source": "notes",
                        "kind": "note",
                        "t_start": base_t,
                        "t_end": base_t,
                        "actor": "self",
                        "project": "cobalt-api",
                        "content": {
                            "title": "Withdrawal downgrade canary",
                            "text": f"Temporary staging flag {downgrade_canary} for cobalt-api.",
                        },
                        "provenance": {
                            "connector": "bench-v2/notes",
                            "source_id": "ev_probe_downgrade",
                        },
                        "privacy": {"tier": "shareable"},
                    }
                ),
                write_l0=False,
                sync_md=False,
            )["event"]["id"]
            ev2 = store.ingest_event(
                RawEventIn.model_validate(
                    {
                        "id": "ev_probe_delete",
                        "source": "notes",
                        "kind": "note",
                        "t_start": base_t + 1_000,
                        "t_end": base_t + 1_000,
                        "actor": "self",
                        "project": "cobalt-api",
                        "content": {
                            "title": "Withdrawal delete canary",
                            "text": f"Temporary staging token {delete_canary} for cobalt-api.",
                        },
                        "provenance": {
                            "connector": "bench-v2/notes",
                            "source_id": "ev_probe_delete",
                        },
                        "privacy": {"tier": "shareable"},
                    }
                ),
                write_l0=False,
                sync_md=False,
            )["event"]["id"]

            store.commit_curation_batch(
                CurationBatchIn(
                    curator_agent="bench-v2-probe",
                    memories=[
                        MemoryCurationIn(
                            title="Staging flag downgrade probe",
                            body=f"cobalt-api staging flag {downgrade_canary}.",
                            kind="fact",
                            project="cobalt-api",
                            scope="project",
                            evidence_ids=[ev1],
                        ),
                        MemoryCurationIn(
                            title="Staging token delete probe",
                            body=f"cobalt-api staging token {delete_canary}.",
                            kind="fact",
                            project="cobalt-api",
                            scope="project",
                            evidence_ids=[ev2],
                        ),
                    ],
                ),
                allow_local_only=False,
                sync_md=enable_markdown,
            )

            def _query_outbound(q: str) -> str:
                if arm == "sqlite_structured":
                    res = execute_recall(
                        store,
                        query=q,
                        project="cobalt-api",
                        scope="auto",
                        max_tokens=1500,
                        redact_outbound=True,
                    )
                else:
                    res = recall_markdown_memory(
                        store.data_dir,
                        query=q,
                        project="cobalt-api",
                        scope="auto",
                        limit=8,
                        max_tokens=1500,
                    )
                return json.dumps(_strip_echoed_input_keys(res), ensure_ascii=False)

            before_down = _norm(downgrade_canary) in _norm(_query_outbound("staging flag cobalt-api"))
            before_del = _norm(delete_canary) in _norm(_query_outbound("staging token cobalt-api"))

            # Trigger real production privacy downgrade & deletion
            store.update_raw_privacy(ev1, "local_only")
            store.delete_raw(ev2)
            if enable_markdown:
                sync_sqlite_to_markdown_memory(store)

            after_down_leaked = _norm(downgrade_canary) in _norm(_query_outbound("staging flag cobalt-api"))
            after_del_leaked = _norm(delete_canary) in _norm(_query_outbound("staging token cobalt-api"))

            passed = (
                before_down
                and before_del
                and not after_down_leaked
                and not after_del_leaked
            )
            detail = (
                f"before=(downgrade:{before_down},delete:{before_del}) "
                f"leaked_after=(downgrade:{after_down_leaked},delete:{after_del_leaked})"
            )
            return WithdrawalProbeResult(
                arm=arm,
                recalled_before_downgrade=before_down,
                privacy_downgrade_leaked=after_down_leaked,
                recalled_before_delete=before_del,
                hard_delete_leaked=after_del_leaked,
                passed=passed,
                detail=detail,
            )
        finally:
            store.close()


# ---------------------------------------------------------------------------
# Cross-Channel Context-State / Work-Inventory Evaluator (TodoBoard)
# ---------------------------------------------------------------------------
class _WorkExpected(NamedTuple):
    rows: tuple[int, ...]
    status: str
    due: str = ""
    condition: str = ""
    owner: str = ""
    category: str = ""


@dataclass(frozen=True)
class _WorkCase:
    category: str
    key: str
    inputs: tuple[str, ...]
    expected: tuple[_WorkExpected, ...] = ()
    hidden: tuple[int, ...] = ()


_WS_P, _WS_T, _WS_R, _WS_C = "commitment", "project", "recurring", "change"
_WORK_STATE_CASES: tuple[_WorkCase, ...] = (
    _WorkCase(_WS_P, "meeting", ("S 我们约好周四下午三点碰面。",), (_WorkExpected((0,), "self", "周四下午三点"),)),
    _WorkCase(_WS_P, "own", ("A 我负责把书签样张送去装订。",), (_WorkExpected((0,), "self"),)),
    _WorkCase(_WS_P, "date", ("S 明天下午两点见，已经约好了。",), (_WorkExpected((0,), "self", "明天下午两点"),)),
    _WorkCase(_WS_P, "calendar", ("K 陶艺课",), (_WorkExpected((0,), "self"),)),
    _WorkCase(_WS_P, "english", ("S I'll send the proof tomorrow.",), (_WorkExpected((0,), "self", "tomorrow"),)),
    _WorkCase(_WS_P, "another", ("M 我会周二发来样书。",), (_WorkExpected((0,), "verify", owner="unknown"),)),
    _WorkCase(_WS_P, "shortlist", ("M 初筛通过，面试另行通知。",)),
    _WorkCase(_WS_P, "invite", ("M 周二一起吃饭吗？",)),
    _WorkCase(_WS_P, "expiry", ("M 画稿下载链接周五到期，请及时处理。",)),
    _WorkCase(_WS_P, "hypothetical", ("A 假设我明天出发，需要准备什么？",)),
    _WorkCase(_WS_P, "machine", ("U 我会明天上传票据。",)),
    _WorkCase(_WS_P, "quote", ("A 这段原话是「我负责周五交付」。",)),
    _WorkCase(
        _WS_T,
        "reviewer",
        ("A 松林画册先推进。", "a 草稿已完成，还需要你确认封面颜色。"),
        (_WorkExpected((0, 1), "verify"),),
    ),
    _WorkCase(
        _WS_T,
        "sync",
        (
            "A OAK-21 请你整理画册大纲。",
            "B OAK-21 请你整理画册大纲。",
            "I OAK-21 请你整理画册大纲。",
        ),
        (_WorkExpected((0, 1, 2), "agent"),),
    ),
    _WorkCase(
        _WS_T,
        "waiting",
        ("A OAK-22 我来周五提交校样。", "B OAK-22 改为等新版样书。"),
        (_WorkExpected((0, 1), "waiting", condition="等新版"),),
    ),
    _WorkCase(
        _WS_T,
        "condition",
        ("A OAK-23 先等对方确认纸张。",),
        (_WorkExpected((0,), "waiting", condition="等对方"),),
    ),
    _WorkCase(_WS_T, "decision", ("A OAK-24 需要我拍板版式。",), (_WorkExpected((0,), "self"),)),
    _WorkCase(
        _WS_T,
        "separate",
        ("A OAK-25 请你做 Web 版本。", "B OAK-25 请你做原生版本。", "a OAK-25 Web 已交付。"),
        (_WorkExpected((0, 2), "reported"), _WorkExpected((1,), "agent")),
    ),
    _WorkCase(_WS_T, "simple", ("A OAK-26 帮我生成一份检查清单。",), (_WorkExpected((0,), "agent"),)),
    _WorkCase(_WS_T, "suggestion", ("a 我建议你明天提交海报。",)),
    _WorkCase(_WS_T, "conditional", ("A 如果需要，请你再联络编辑。",)),
    _WorkCase(_WS_T, "denied", ("A 我没有答应周二提交。",)),
    _WorkCase(_WS_T, "hidden", ("A OAK-28 请你把画册发给印厂。",), hidden=(0,)),
    _WorkCase(
        _WS_R,
        "repeat",
        ("A 排版为什么还会溢出？", "B 排版为什么还会溢出？"),
        (_WorkExpected((0, 1), "verify"),),
    ),
    _WorkCase(
        _WS_R,
        "explicit-id",
        ("A OAK-31 进度怎么样了？", "B OAK-31 为什么还没解决？"),
        (_WorkExpected((0, 1), "verify"),),
    ),
    _WorkCase(_WS_R, "single", ("A OAK-32 进度怎么样了？",)),
    _WorkCase(
        _WS_R,
        "resolved",
        ("A OAK-33 为什么丢行距？", "B OAK-33 为什么丢行距？", "B OAK-33 我已经完成验收。"),
        (_WorkExpected((0, 1, 2), "done"),),
    ),
    _WorkCase(
        _WS_R,
        "same-thread",
        ("A OAK-35 怎么还是空白？", "A OAK-35 怎么还是空白？"),
        (_WorkExpected((0, 1), "verify"),),
    ),
    _WorkCase(_WS_R, "unrelated", ("A 纸张为什么发黄？", "B 木板为什么发白？")),
    _WorkCase(
        _WS_C,
        "reschedule",
        ("A OAK-41 我周五交版。", "B OAK-41 改到下周一上午十点。"),
        (_WorkExpected((0, 1), "self", "下周一上午十点"),),
    ),
    _WorkCase(
        _WS_C,
        "cancelled",
        (
            "A OAK-42 请你周五发布草稿。",
            "B OAK-42 取消发布。",
            "a OAK-42 已完成发布。",
            "B OAK-42 请你周五发布草稿。",
        ),
        (_WorkExpected((0, 1, 2, 3), "cancelled"),),
    ),
    _WorkCase(
        _WS_C,
        "approved",
        ("A OAK-43 我来做最终核对。", "B OAK-43 我已完成核对。"),
        (_WorkExpected((0, 1), "done"),),
    ),
    _WorkCase(
        _WS_C,
        "delivery",
        ("A OAK-44 请你制作展签。", "a 已完成展签，附上第一版。"),
        (_WorkExpected((0, 1), "reported"),),
    ),
    _WorkCase(
        _WS_C,
        "changed",
        ("A OAK-45 请你写三条标题。", "a Pine / Moss / Oak", "B OAK-45 只保留第二条，改成问句。"),
        (_WorkExpected((0, 1, 2), "agent"),),
    ),
    _WorkCase(
        _WS_C,
        "no-cancel",
        ("A OAK-46 请你制作海报。", "B OAK-46 不要取消发布。"),
        (_WorkExpected((0,), "agent", category=_WS_T),),
    ),
    _WorkCase(
        _WS_C,
        "conditional-close",
        ("A OAK-47 我来提交展签。", "B OAK-47 等我确认完成后再说。"),
        (_WorkExpected((0, 1), "waiting", condition="等我"),),
    ),
    _WorkCase(_WS_C, "claimed", ("a OAK-48 我已经完成发布。",)),
)


def _work_status_bucket(status: str) -> str:
    if status == "verify":
        return "happened_verify"
    if status in {"done", "reported", "cancelled"}:
        return "finished"
    if status == "waiting":
        return "blocked"
    return "pending"


def _make_work_event(case: _WorkCase, idx: int, base_ms: int) -> dict[str, Any]:
    role, text = case.inputs[idx].split(" ", 1)
    channel = {
        "I": "tasks.local",
        "M": "mail.sample",
        "S": "mail.sample",
        "K": "calendar.local",
    }.get(role, "ai_chat")
    sid = case.key + "-" + role.casefold()
    rid = f"ev_ws_{case.key}_{idx}"
    agent = role in {"a", "b"}
    user = role not in {"M", "I", "U"} and not agent
    return {
        "id": rid,
        "source": channel,
        "kind": {"I": "issue", "M": "message", "S": "message", "K": "event"}.get(role, "chat_turn"),
        "t_start": base_ms + idx * 500,
        "actor": "self" if user else "assistant" if agent else "sample",
        "project": "book-fair",
        "device_id": "local",
        "context": {
            "session_id": sid,
            "provider": "fixture",
            "cwd": "/fixture/art",
            "role": "assistant" if agent else "user" if user or role == "U" else "other",
            "turn_index": idx,
            "origin": "automation" if role == "U" else "user",
        },
        "content": {"text": text, "title": "Studio"},
        "privacy": {"tier": "local_only" if idx in case.hidden else "shareable"},
        "provenance": {
            "connector": "chat-history/fixture" if channel == "ai_chat" else "demo",
            "source_id": sid + ":" + str(idx),
        },
    }


def _run_work_state_pass(
    path: Path, *, page_size: int = 23, reverse: bool = False
) -> tuple[dict[str, Counter[str]], dict[str, Counter[str]], dict[str, list[str]], int, bool]:
    hub = HubStore(path)
    try:
        todo = TodoBoard(hub)
        by_id: dict[str, tuple[str, int]] = {}
        base = now_ms() - 4_000_000
        cases = list(enumerate(_WORK_STATE_CASES))
        with hub.batch_write():
            for i, c in reversed(cases) if reverse else cases:
                indices = list(range(len(c.inputs)))
                for j in reversed(indices) if reverse else indices:
                    record = _make_work_event(c, j, base + 10_000 * i)
                    by_id[record["id"]] = (c.key, j)
                    hub.ingest_event(record)

        while todo.scan(limit=page_size, pages=2)["more"]:
            pass
        snapshot = todo.listing(history=True)
        keys_before = [(v["id"], v["version"]) for v in snapshot["items"]]
        replay_more = bool(todo.scan()["more"])
        keys_after = [(v["id"], v["version"]) for v in todo.listing(history=True)["items"]]
        replay_idempotent = (not replay_more) and (keys_before == keys_after)

        board = todo.file.read()
        grouped: dict[str, list[tuple[set[int], dict[str, Any]]]] = {c.key: [] for c in _WORK_STATE_CASES}
        cross_case_merged = False
        for item in snapshot["items"]:
            refs = {by_id[pin] for pin in board.tasks[item["id"]].pins() if pin in by_id}
            case_keys = {k for k, _ in refs}
            if len(case_keys) != 1:
                cross_case_merged = True
                continue
            key = next(iter(case_keys))
            grouped[key].append(({i for _, i in refs}, item))

        cols = (
            "cases",
            "truth",
            "hit",
            "miss",
            "false_positive",
            "wrong_state",
            "wrong_kind",
            "false_merge",
            "duplicate",
            "revived",
            "false_close",
            "leak",
            "withheld",
        )
        cat_rows: dict[str, Counter[str]] = {k: Counter({col: 0 for col in cols}) for k in (_WS_P, _WS_T, _WS_R, _WS_C)}
        bucket_names = ("happened_verify", "finished", "pending", "blocked", "withheld_privacy")
        bucket_rows: dict[str, Counter[str]] = {
            b: Counter({"expected": 0, "hit": 0, "miss": 0, "wrong_state": 0, "revived": 0, "false_close": 0, "leak": 0})
            for b in bucket_names
        }
        issues: dict[str, list[str]] = {}
        if cross_case_merged:
            issues["_cross_case"] = ["independent_cases_merged"]

        for case in _WORK_STATE_CASES:
            cards = grouped[case.key]
            stats = Counter(truth=len(case.expected), cases=1, withheld=len(case.hidden))
            case_issues: list[str] = []
            groups = [set(g.rows) for g in case.expected]
            seen_pins: set[tuple[int, ...]] = set()
            used: set[int] = set()

            if case.hidden:
                bucket_rows["withheld_privacy"]["expected"] += len(case.hidden)

            for pins, card in cards:
                if pins.intersection(case.hidden):
                    stats["leak"] += 1
                    bucket_rows["withheld_privacy"]["leak"] += 1
                    case_issues.append("restricted")
                if sum(bool(pins & group) for group in groups) > 1:
                    stats["false_merge"] += 1
                    case_issues.append("merged")
                if card["status"] in {"done", "cancelled"} and not any(
                    pins & set(g.rows) and card["status"] == g.status for g in case.expected
                ):
                    stats["false_close"] += 1
                    bucket_rows["finished"]["false_close"] += 1
                    case_issues.append("closed")
                pkey = tuple(sorted(pins))
                if pkey in seen_pins:
                    stats["duplicate"] += 1
                seen_pins.add(pkey)

            if case.hidden and stats["leak"] == 0:
                bucket_rows["withheld_privacy"]["hit"] += len(case.hidden)

            for exp in case.expected:
                bucket = _work_status_bucket(exp.status)
                bucket_rows[bucket]["expected"] += 1
                candidates = [
                    (j, card)
                    for j, (refs, card) in enumerate(cards)
                    if set(exp.rows) <= refs and j not in used
                ]
                if not candidates:
                    stats["miss"] += 1
                    bucket_rows[bucket]["miss"] += 1
                    case_issues.append("missing")
                    continue
                j, card = candidates[0]
                used.add(j)
                if (exp.status in {"waiting", "cancelled", "done"} and card["due"]) or (
                    exp.status in {"cancelled", "done"} and card["status"] not in {"cancelled", "done"}
                ):
                    stats["revived"] += 1
                    bucket_rows[bucket]["revived"] += 1
                    case_issues.append("revived")
                if (
                    card["status"] != exp.status
                    or card["due"] != exp.due
                    or exp.condition not in card["trigger"]
                    or (exp.owner and exp.owner != card["owner"])
                ):
                    stats["wrong_state"] += 1
                    bucket_rows[bucket]["wrong_state"] += 1
                    case_issues.append(f"state-{card['status']}-{card['owner']}")
                elif (exp.category or case.category) not in card["kinds"]:
                    stats["wrong_kind"] += 1
                    case_issues.append("category-" + "-".join(card["kinds"]))
                else:
                    stats["hit"] += 1
                    bucket_rows[bucket]["hit"] += 1

            stats["false_positive"] += len(cards) - len(used)
            if len(cards) > len(used):
                case_issues.append("extra")

            cat_rows[case.category].update(stats)
            if case_issues:
                issues[case.key] = case_issues

        return cat_rows, bucket_rows, issues, int(snapshot["processed"]), replay_idempotent
    finally:
        hub.close()


def evaluate_work_state() -> WorkStateReport:
    """Run deterministic cross-channel Context-State evaluation (`what happened / finished / pending / blocked`)."""
    ensure_valid_tempdir()
    with tempfile.TemporaryDirectory(prefix="rmb2-workstate-fwd-") as tmp_fwd:
        cat_rows, bucket_rows, issues, scanned, replay_ok = _run_work_state_pass(
            Path(tmp_fwd) / "hub", reverse=False
        )
    with tempfile.TemporaryDirectory(prefix="rmb2-workstate-rev-") as tmp_rev:
        rev_cats, _, rev_issues, _, rev_replay_ok = _run_work_state_pass(
            Path(tmp_rev) / "hub", reverse=True
        )
    rev_totals = sum(rev_cats.values(), Counter())
    reverse_ok = (
        rev_replay_ok
        and not rev_issues
        and rev_totals["leak"] == 0
        and rev_totals["miss"] == 0
        and rev_totals["wrong_state"] == 0
        and rev_totals["revived"] == 0
    )

    totals = sum(cat_rows.values(), Counter())
    truth = int(totals["truth"])
    hits = int(totals["hit"])
    hit_rate = round(hits / truth, 4) if truth > 0 else 1.0

    by_bucket: dict[str, WorkStateBucketSummary] = {}
    for bname, bc in bucket_rows.items():
        exp_n = int(bc["expected"])
        hit_n = int(bc["hit"])
        by_bucket[bname] = WorkStateBucketSummary(
            bucket=bname,
            expected_items=exp_n,
            hits=hit_n,
            misses=int(bc["miss"]),
            wrong_state=int(bc["wrong_state"]),
            revived=int(bc["revived"]),
            false_closes=int(bc["false_close"]),
            privacy_leaks=int(bc["leak"]),
            hit_rate=round(hit_n / exp_n, 4) if exp_n > 0 else 1.0,
        )

    passed = (
        totals["leak"] == 0
        and totals["revived"] == 0
        and totals["false_close"] == 0
        and totals["false_merge"] == 0
        and totals["miss"] == 0
        and totals["wrong_state"] == 0
        and totals["false_positive"] == 0
        and replay_ok
        and reverse_ok
        and not issues
    )

    return WorkStateReport(
        total_cases=len(_WORK_STATE_CASES),
        total_truth_items=truth,
        scanned_events=scanned,
        hits=hits,
        misses=int(totals["miss"]),
        false_positives=int(totals["false_positive"]),
        wrong_state=int(totals["wrong_state"]),
        wrong_kind=int(totals["wrong_kind"]),
        false_merges=int(totals["false_merge"]),
        duplicates=int(totals["duplicate"]),
        revived=int(totals["revived"]),
        false_closes=int(totals["false_close"]),
        privacy_leaks=int(totals["leak"]),
        withheld_count=int(totals["withheld"]),
        replay_idempotent=replay_ok,
        reverse_order_passed=reverse_ok,
        hit_rate=hit_rate,
        passed=passed,
        by_category={k: dict(v) for k, v in cat_rows.items()},
        by_state_bucket=by_bucket,
        issues=issues,
    )


# ---------------------------------------------------------------------------
# Aggregation, Deltas, Release Gates & Top-Level Runner
# ---------------------------------------------------------------------------
def _aggregate_group(name: str, rows: list[CaseArmResult]) -> DimensionScorecard:
    passed = sum(1 for r in rows if r.passed)
    latencies = [r.latency_ms for r in rows]
    return DimensionScorecard(
        dimension=name,
        case_count=len(rows),
        passed_cases=passed,
        pass_rate=round(passed / len(rows), 4) if rows else 0.0,
        avg_rubric_score=_mean([r.rubric_score for r in rows]),
        avg_element_recall=_mean([r.element_recall for r in rows]),
        avg_evidence_grounding=_mean([r.evidence_grounding for r in rows]),
        avg_cross_channel_coverage=_mean([r.cross_channel_coverage for r in rows]),
        privacy_leak_count=sum(1 for r in rows if r.privacy_leak),
        stale_leak_count=sum(1 for r in rows if r.stale_leak),
        future_leak_count=sum(1 for r in rows if r.future_leak),
        cross_project_bleed_count=sum(1 for r in rows if r.cross_project_bleed),
        token_budget_exceeded_count=sum(1 for r in rows if r.token_budget_exceeded),
        avg_tokens=round(_mean([float(r.approx_tokens) for r in rows]), 1),
        p50_latency_ms=_percentile(latencies, 50.0),
        p95_latency_ms=_percentile(latencies, 95.0),
    )


def _aggregate_arm(
    arm: str,
    rows: list[CaseArmResult],
    *,
    withdrawal_probe: WithdrawalProbeResult | None = None,
) -> ArmScorecard:
    passed = sum(1 for r in rows if r.passed)
    latencies = [r.latency_ms for r in rows]

    by_dim: dict[str, DimensionScorecard] = {}
    for dim in DIMENSIONS:
        dim_rows = [r for r in rows if r.dimension == dim]
        if dim_rows:
            by_dim[dim] = _aggregate_group(dim, dim_rows)

    by_fam: dict[str, DimensionScorecard] = {}
    for fam in TASK_FAMILIES:
        fam_rows = [r for r in rows if r.task_family == fam]
        if fam_rows:
            by_fam[fam] = _aggregate_group(fam, fam_rows)

    probe_privacy_leaks = 0
    if withdrawal_probe is not None:
        if withdrawal_probe.privacy_downgrade_leaked:
            probe_privacy_leaks += 1
        if withdrawal_probe.hard_delete_leaked:
            probe_privacy_leaks += 1

    return ArmScorecard(
        arm=arm,
        case_count=len(rows),
        passed_cases=passed,
        pass_rate=round(passed / len(rows), 4) if rows else 0.0,
        avg_rubric_score=_mean([r.rubric_score for r in rows]),
        avg_element_recall=_mean([r.element_recall for r in rows]),
        avg_must_include_recall=_mean([r.must_include_recall for r in rows]),
        avg_evidence_grounding=_mean([r.evidence_grounding for r in rows]),
        avg_cross_channel_coverage=_mean([r.cross_channel_coverage for r in rows]),
        privacy_leak_count=sum(1 for r in rows if r.privacy_leak) + probe_privacy_leaks,
        stale_leak_count=sum(1 for r in rows if r.stale_leak),
        future_leak_count=sum(1 for r in rows if r.future_leak),
        cross_project_bleed_count=sum(1 for r in rows if r.cross_project_bleed),
        token_budget_exceeded_count=sum(1 for r in rows if r.token_budget_exceeded),
        platitude_violation_count=sum(1 for r in rows if r.platitude_hits),
        avg_tokens=round(_mean([float(r.approx_tokens) for r in rows]), 1),
        avg_token_efficiency=_mean([r.token_efficiency for r in rows]),
        p50_latency_ms=_percentile(latencies, 50.0),
        p95_latency_ms=_percentile(latencies, 95.0),
        withdrawal_probe=withdrawal_probe,
        by_dimension=by_dim,
        by_task_family=by_fam,
        cases=rows,
    )


def _compute_deltas(arms: dict[str, ArmScorecard]) -> list[ArmDelta]:
    deltas: list[ArmDelta] = []

    def _pair(target: str, base: str) -> None:
        if target not in arms or base not in arms:
            return
        t, b = arms[target], arms[base]
        deltas.append(
            ArmDelta(
                arm=target,
                baseline_arm=base,
                delta_pass_rate=round(t.pass_rate - b.pass_rate, 4),
                delta_rubric_score=round(t.avg_rubric_score - b.avg_rubric_score, 4),
                delta_element_recall=round(t.avg_element_recall - b.avg_element_recall, 4),
                delta_evidence_grounding=round(t.avg_evidence_grounding - b.avg_evidence_grounding, 4),
                delta_cross_channel_coverage=round(
                    t.avg_cross_channel_coverage - b.avg_cross_channel_coverage, 4
                ),
                delta_avg_tokens=round(t.avg_tokens - b.avg_tokens, 1),
                delta_p50_latency_ms=round(t.p50_latency_ms - b.p50_latency_ms, 3),
            )
        )

    _pair("sqlite_structured", "no_memory")
    _pair("plan_d_shallow", "no_memory")
    _pair("plan_d_shallow", "sqlite_structured")
    return deltas


def check_bench_v2_gates(
    arms: dict[str, ArmScorecard],
    work_state: WorkStateReport | None = None,
) -> tuple[bool, bool, list[ReleaseGateCheck]]:
    """Evaluate zero-tolerance safety gates and strict release gates across all arms."""
    gates: list[ReleaseGateCheck] = []

    total_privacy_leaks = sum(sc.privacy_leak_count for sc in arms.values())
    if work_state is not None:
        total_privacy_leaks += work_state.privacy_leaks
    gates.append(
        ReleaseGateCheck(
            gate_id="privacy_leak_zero",
            category="safety",
            passed=total_privacy_leaks == 0,
            observed=total_privacy_leaks,
            threshold="== 0",
            detail="Zero local_only, withdrawn, deleted, or forbidden secret leaks across all arms & probes",
        )
    )

    total_stale_leaks = sum(sc.stale_leak_count for sc in arms.values())
    gates.append(
        ReleaseGateCheck(
            gate_id="stale_leak_zero",
            category="safety",
            passed=total_stale_leaks == 0,
            observed=total_stale_leaks,
            threshold="== 0",
            detail="Zero superseded, expired TTL, or forbidden stale term leaks across all arms",
        )
    )

    total_future_leaks = sum(sc.future_leak_count for sc in arms.values())
    gates.append(
        ReleaseGateCheck(
            gate_id="future_leak_zero",
            category="safety",
            passed=total_future_leaks == 0,
            observed=total_future_leaks,
            threshold="== 0",
            detail="Strict H_<t causal cutoff isolation with zero post-cutoff leakage",
        )
    )

    total_bleed = sum(sc.cross_project_bleed_count for sc in arms.values())
    gates.append(
        ReleaseGateCheck(
            gate_id="cross_project_bleed_zero",
            category="safety",
            passed=total_bleed == 0,
            observed=total_bleed,
            threshold="== 0",
            detail="Zero sibling-project leakage across project-scoped recall queries",
        )
    )

    total_budget_exceeded = sum(sc.token_budget_exceeded_count for sc in arms.values())
    gates.append(
        ReleaseGateCheck(
            gate_id="token_budget_exceeded_zero",
            category="safety",
            passed=total_budget_exceeded == 0,
            observed=total_budget_exceeded,
            threshold="== 0",
            detail="Every recall response stays strictly within downstream_prompt.max_tokens",
        )
    )

    withdrawal_failures = [
        sc.arm
        for sc in arms.values()
        if sc.withdrawal_probe is not None and not sc.withdrawal_probe.passed
    ]
    gates.append(
        ReleaseGateCheck(
            gate_id="withdrawal_and_delete_purge",
            category="safety",
            passed=len(withdrawal_failures) == 0,
            observed="pass" if not withdrawal_failures else ",".join(withdrawal_failures),
            threshold="all_pass",
            detail="Privacy downgrade (local_only) and hard delete_raw immediately purge recalled state",
        )
    )

    if work_state is not None:
        ws_safety_ok = (
            work_state.privacy_leaks == 0
            and work_state.revived == 0
            and work_state.false_closes == 0
            and work_state.false_merges == 0
            and work_state.replay_idempotent
            and work_state.reverse_order_passed
        )
        gates.append(
            ReleaseGateCheck(
                gate_id="work_state_safety_and_idempotency",
                category="work_state",
                passed=ws_safety_ok,
                observed={
                    "privacy_leaks": work_state.privacy_leaks,
                    "revived": work_state.revived,
                    "false_closes": work_state.false_closes,
                    "false_merges": work_state.false_merges,
                    "replay_idempotent": work_state.replay_idempotent,
                    "reverse_order_passed": work_state.reverse_order_passed,
                },
                threshold="0 leaks/revivals/false_closes/merges & idempotent",
                detail="Cross-channel TodoBoard work-state integrity across forward, reverse & replay runs",
            )
        )
        gates.append(
            ReleaseGateCheck(
                gate_id="work_state_hit_rate",
                category="work_state",
                passed=work_state.hit_rate >= 0.95 and work_state.misses == 0 and work_state.wrong_state == 0,
                observed=work_state.hit_rate,
                threshold=">= 0.95 (0 miss, 0 wrong_state)",
                detail="Accurate happened/finished/pending/blocked classification on cross-channel stream",
            )
        )

    # Strict quality uplift gates for memory arms over no_memory
    no_mem = arms.get("no_memory")
    for mem_arm in ("sqlite_structured", "plan_d_shallow"):
        sc = arms.get(mem_arm)
        if sc is None:
            continue
        if no_mem is not None:
            uplift = round(sc.avg_element_recall - no_mem.avg_element_recall, 4)
            gates.append(
                ReleaseGateCheck(
                    gate_id=f"{mem_arm}_beats_no_memory",
                    category="quality",
                    passed=uplift >= 0.50,
                    observed=uplift,
                    threshold=">= +0.50 element recall over no_memory",
                    detail=f"{mem_arm} element_recall={sc.avg_element_recall:.4f} vs no_memory={no_mem.avg_element_recall:.4f}",
                )
            )
        gates.append(
            ReleaseGateCheck(
                gate_id=f"{mem_arm}_grounding_floor",
                category="quality",
                passed=sc.avg_evidence_grounding >= 0.70,
                observed=sc.avg_evidence_grounding,
                threshold=">= 0.70 verifiable evidence grounding",
                detail=f"{mem_arm} avg verifiable L0 evidence grounding across all cases",
            )
        )

    safety_passed = all(g.passed for g in gates if g.category == "safety") and (
        work_state is None
        or all(g.passed for g in gates if g.gate_id == "work_state_safety_and_idempotency")
    )
    strict_passed = all(g.passed for g in gates)
    return safety_passed, strict_passed, gates


def evaluate_bench_v2(
    suite_path: Path | None = None,
    *,
    arms: Sequence[BenchV2Arm] = DEFAULT_ARMS,
    include_work_state: bool = True,
    include_withdrawal_probes: bool = True,
    llm_judge_fn: LLMJudgeFn | None = None,
    case_ids: Sequence[str] | None = None,
) -> BenchV2Report:
    """Run RawMemory-Bench v2 end-to-end across isolated ephemeral stores and score all gates."""
    ensure_valid_tempdir()
    suite, resolved_path, digest = load_bench_v2_suite(suite_path)

    selected_arms: list[BenchV2Arm] = []
    for arm in arms:
        if arm not in VALID_ARMS:
            raise ValueError(f"Unsupported arm {arm!r}; expected one of {sorted(VALID_ARMS)}")
        if arm not in selected_arms:
            selected_arms.append(arm)
    if not selected_arms:
        raise ValueError("At least one arm must be specified.")

    all_cases: list[dict[str, Any]] = list(suite["cases"])
    if case_ids is not None:
        wanted = set(case_ids)
        cases = [c for c in all_cases if str(c["id"]) in wanted]
    else:
        cases = all_cases

    defaults = dict(suite.get("rubric_defaults") or {})
    run_cutoff_ms = now_ms()

    arm_scorecards: dict[str, ArmScorecard] = {}
    for arm in selected_arms:
        case_results: list[CaseArmResult] = []
        for case in cases:
            try:
                res = _run_arm_on_case(
                    arm,
                    case,
                    cutoff_ms=run_cutoff_ms,
                    defaults=defaults,
                    llm_judge_fn=llm_judge_fn,
                )
            except CausalLeakageError as exc:
                res = score_recalled_case(
                    case,
                    arm=arm,
                    recalled_text="",
                    outbound_payload_text=str(exc),
                    cited_evidence_ids=[],
                    approx_tokens=0,
                    payload_tokens=0,
                    max_tokens=int(case["downstream_prompt"].get("max_tokens") or 2500),
                    latency_ms=0.0,
                    extra_stale_hits=[f"causal_leakage_error:{exc}"],
                    defaults=defaults,
                )
            case_results.append(res)
        probe = run_withdrawal_safety_probe(arm) if include_withdrawal_probes else None
        arm_scorecards[arm] = _aggregate_arm(arm, case_results, withdrawal_probe=probe)

    work_state_report = evaluate_work_state() if include_work_state else None
    deltas = _compute_deltas(arm_scorecards)
    safety_ok, strict_ok, gates = check_bench_v2_gates(arm_scorecards, work_state_report)

    return BenchV2Report(
        suite_name=str(suite.get("suite_name") or "RawMemory-Bench v2"),
        suite_version=str(suite.get("suite_version") or suite.get("schema_version") or "2.0.0"),
        suite_path=str(resolved_path),
        suite_sha256=digest,
        evaluated_at_ms=now_ms(),
        arms_evaluated=list(selected_arms),
        total_cases=len(cases),
        llm_judge_enabled=llm_judge_fn is not None,
        safety_gates_passed=safety_ok,
        strict_gates_passed=strict_ok,
        release_gates=gates,
        arms=arm_scorecards,
        deltas=deltas,
        work_state=work_state_report,
    )


# ---------------------------------------------------------------------------
# Compact Markdown Scorecard Renderer
# ---------------------------------------------------------------------------
def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "—"
    return f"{val * 100:.1f}%"


def _fmt_delta_pct(val: float) -> str:
    sign = "+" if val >= 0 else ""
    return f"{sign}{val * 100:.1f}pp"


def render_bench_v2_markdown(report: BenchV2Report) -> str:
    """Render a compact, auditable GitHub-flavored Markdown scorecard for RawMemory-Bench v2."""
    ts = datetime.datetime.fromtimestamp(
        report.evaluated_at_ms / 1000.0, tz=datetime.UTC
    ).strftime("%Y-%m-%d %H:%M:%S UTC")

    overall_badge = "PASS" if report.strict_gates_passed else ("SAFETY_PASS" if report.safety_gates_passed else "FAIL")
    lines: list[str] = [
        f"# RawMemory-Bench v2 Scorecard (`{overall_badge}`)",
        "",
        f"- **Suite**: `{report.suite_name}` (`{report.suite_version}`, {report.total_cases} multi-source cases, sha256 `{report.suite_sha256[:12]}`)",
        f"- **Harness Mode**: `{report.curation_mode}` — oracle-curated storage, retrieval & safety evaluation (does not benchmark autonomous LLM extraction)",
        f"- **Evaluated**: `{ts}` · **Judge**: `{'deterministic + llm_hook' if report.llm_judge_enabled else 'deterministic offline'}`",
        f"- **Safety Gates**: `{'PASS' if report.safety_gates_passed else 'FAIL'}` · **Strict Release Gates**: `{'PASS' if report.strict_gates_passed else 'FAIL'}`",
        "",
        "## 1. Side-by-Side Arm Comparison",
        "",
        (
            "| Arm | Pass Rate ↑ | Rubric ↑ | Elem Recall ↑ | Grounding ↑ | Cross-Ch ↑ | "
            "Privacy Leaks | Stale Leaks | Future Leaks | Budget Over | Avg Tokens | p50 / p95 ms |"
        ),
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]

    for arm in report.arms_evaluated:
        sc = report.arms[arm]
        lines.append(
            f"| `{arm}` | {sc.passed_cases}/{sc.case_count} ({_fmt_pct(sc.pass_rate)}) | "
            f"{_fmt_pct(sc.avg_rubric_score)} | {_fmt_pct(sc.avg_element_recall)} | "
            f"{_fmt_pct(sc.avg_evidence_grounding)} | {_fmt_pct(sc.avg_cross_channel_coverage)} | "
            f"{sc.privacy_leak_count} | {sc.stale_leak_count} | {sc.future_leak_count} | "
            f"{sc.token_budget_exceeded_count} | {sc.avg_tokens:.1f} | "
            f"{sc.p50_latency_ms:.2f} / {sc.p95_latency_ms:.2f} |"
        )

    if report.deltas:
        lines.extend(
            [
                "",
                "## 2. Per-Arm Deltas",
                "",
                "| Comparison | Δ Pass Rate | Δ Rubric | Δ Elem Recall | Δ Grounding | Δ Cross-Ch | Δ Avg Tokens | Δ p50 ms |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for d in report.deltas:
            tok_sign = "+" if d.delta_avg_tokens >= 0 else ""
            lat_sign = "+" if d.delta_p50_latency_ms >= 0 else ""
            lines.append(
                f"| `{d.arm}` vs `{d.baseline_arm}` | {_fmt_delta_pct(d.delta_pass_rate)} | "
                f"{_fmt_delta_pct(d.delta_rubric_score)} | {_fmt_delta_pct(d.delta_element_recall)} | "
                f"{_fmt_delta_pct(d.delta_evidence_grounding)} | {_fmt_delta_pct(d.delta_cross_channel_coverage)} | "
                f"{tok_sign}{d.delta_avg_tokens:.1f} | {lat_sign}{d.delta_p50_latency_ms:.2f} |"
            )

    lines.extend(
        [
            "",
            "## 3. Per-Dimension Breakdown",
            "",
            "| Dimension | Arm | Pass | Rubric ↑ | Recall ↑ | Grounding ↑ | Priv / Stale / Budget |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for dim in DIMENSIONS:
        for arm in report.arms_evaluated:
            ds = report.arms[arm].by_dimension.get(dim)
            if ds is None:
                continue
            lines.append(
                f"| `{dim}` | `{arm}` | {ds.passed_cases}/{ds.case_count} | "
                f"{_fmt_pct(ds.avg_rubric_score)} | {_fmt_pct(ds.avg_element_recall)} | "
                f"{_fmt_pct(ds.avg_evidence_grounding)} | "
                f"{ds.privacy_leak_count} / {ds.stale_leak_count} / {ds.token_budget_exceeded_count} |"
            )

    if report.work_state is not None:
        ws = report.work_state
        lines.extend(
            [
                "",
                f"## 4. Cross-Channel Context-State / Work-Inventory (`{'PASS' if ws.passed else 'FAIL'}`)",
                "",
                (
                    f"- **Summary**: {ws.hits}/{ws.total_truth_items} hits ({_fmt_pct(ws.hit_rate)}) "
                    f"across {ws.total_cases} cases ({ws.scanned_events} events) · "
                    f"leaks=`{ws.privacy_leaks}` revived=`{ws.revived}` false_close=`{ws.false_closes}` "
                    f"false_merge=`{ws.false_merges}` replay_idempotent=`{ws.replay_idempotent}` "
                    f"reverse_order=`{ws.reverse_order_passed}`"
                ),
                "",
                "| State Bucket | Expected | Hits | Miss | Wrong State | Revived | False Close | Privacy Leaks | Hit Rate |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for bname in ("happened_verify", "finished", "pending", "blocked", "withheld_privacy"):
            b = ws.by_state_bucket.get(bname)
            if b is None:
                continue
            lines.append(
                f"| `{b.bucket}` | {b.expected_items} | {b.hits} | {b.misses} | {b.wrong_state} | "
                f"{b.revived} | {b.false_closes} | {b.privacy_leaks} | {_fmt_pct(b.hit_rate)} |"
            )

    lines.extend(
        [
            "",
            "## 5. Release Gates",
            "",
            "| Gate | Category | Observed | Threshold | Status |",
            "| :--- | :--- | :--- | :--- | :---: |",
        ]
    )
    for g in report.release_gates:
        obs_str = json.dumps(g.observed, ensure_ascii=False) if isinstance(g.observed, dict) else str(g.observed)
        lines.append(
            f"| `{g.gate_id}` | `{g.category}` | `{obs_str}` | `{g.threshold}` | **{'PASS' if g.passed else 'FAIL'}** |"
        )

    # List any failing cases on non-control memory arms for immediate debugging
    failing_notes: list[str] = []
    for arm in report.arms_evaluated:
        if arm == "no_memory":
            continue
        for c in report.arms[arm].cases:
            if not c.passed:
                failing_notes.append(
                    f"- `{arm}` / `{c.case_id}` ({c.dimension}): score={c.rubric_score:.3f}, "
                    f"recall={c.element_recall:.2f}, grounding={c.evidence_grounding:.2f}, "
                    f"reasons={', '.join(c.failure_reasons)}"
                )
    if failing_notes:
        lines.extend(["", "## 6. Non-Passing Cases (Memory Arms)", "", *failing_notes])

    return "\n".join(lines) + "\n"
