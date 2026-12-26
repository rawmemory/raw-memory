"""Comprehensive Wave 3F regression suite for Personal Golden Set v2 Harness & Zero-PII Scaffolder.

Covers every Wave 3F-3 requirement from #194 and #199:
  1. All 7 backward-compatible optional v2 case schema fields:
     - `min_distinct_sources: int` (cross-channel synthesis assertion on `recall` and `find_related`)
     - `eval_tier: str` (per-tier breakdown + fail-closed `privacy` tier gate)
     - `requires_semantic_coverage: float` (dual cold/warm gating: advisory `semantic_warmup` when cold,
       hard gate once active-model coverage >= threshold; stale vectors never masquerade as active!)
     - `lexical_overlap_max: int` (bilingual EN/CJK surface-token overlap verification)
     - `optional_channel: str` (`skipped_inactive` when 0 active shareable rows, auto-runs once populated)
     - `verify_expand: bool` (outbound redaction + `local_only` blocking verification via `execute_expand`)
     - `forbid_sources: list[str]` (anti-hijack guard catching unwanted sources in top evidence)
  2. Per-model `index_health_audit`: `semantic_vectors_active_model` vs `semantic_vectors_stale_model`
     and per-kind active-model coverage ratios (`raw`, `episode`, `memory`).
  3. Zero-PII `personal_aggregate(report)` and `bench-personal --aggregate-only` CLI guarantee.
  4. Local-only `bench-personal-scaffold-v2` CLI & `scaffold_personal_bench_v2()` builder:
     strictly read-only DB, `0o600` file permissions, hard refusal inside any Git repo or worktree,
     40-slot matrix (`V2-01..40`), privacy-tier invariants, and strictly zero-PII stdout.
  5. Full 100% backward compatibility with legacy `personal_bench_v1` JSON suites.
"""

from __future__ import annotations

import json
import stat
import struct
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from context_eval import cli
from context_eval import frozen_bench as fb
from context_eval.frozen_bench import (
    PersonalBenchmarkReport,
    PersonalCaseResult,
    audit_case_lexical_overlap,
    audit_suite_lexical_overlap,
    compute_lexical_overlap,
    default_personal_bench_v2_path,
    evaluate_personal_golden_set,
    extract_surface_tokens,
    personal_aggregate,
    personal_gate_failures,
    render_personal_markdown,
    scaffold_personal_bench_v2,
)
from context_hub.models import (
    CurationBatchIn,
    DecisionCurationIn,
    MemoryCurationIn,
    RawEventIn,
    now_ms,
)
from context_hub.relations import backfill_relations_incremental
from context_hub.semantic import MULTILINGUAL_EMBED_MODEL
from context_hub.store import HubStore

STALE_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
CANARY_EMAIL = "canary.owner.99@private-corp.example"
CANARY_PHONE = "13800139876"
CANARY_SECRET = "sk-live-canary-99887766554433221100"
CANARY_LO_TOKEN = "LOCAL_ONLY_CANARY_W3F_9911"


def _mk_event(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "nebula-core",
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


def _insert_sem_vector(
    store: HubStore,
    *,
    item_kind: str,
    item_id: str,
    model: str,
    ts: int | None = None,
) -> None:
    dim = 384
    vec_bytes = struct.pack(f"<{dim}f", 1.0, *([0.0] * (dim - 1)))
    with store._tx(True) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO semantic_vectors
               (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (item_kind, item_id, model, dim, f"h_{item_kind}_{item_id}_{model}", vec_bytes, ts or now_ms()),
        )


def _write_suite(path: Path, cases: list[dict[str, Any]], *, version: str = "2.0.0") -> Path:
    path.write_text(
        json.dumps(
            {
                "suite_name": "Personal Golden Set v2 Test",
                "suite_version": version,
                "cases": cases,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _seed_multichannel_hub(hub_dir: Path, *, include_email: bool = False) -> dict[str, str]:
    """Seed an isolated multi-channel HubStore covering active channels, relations, Vault, and privacy fixtures."""
    store = HubStore(hub_dir)
    now = now_ms()
    ids: dict[str, str] = {}
    try:
        # 1. Core ai_chat & notes.obsidian sharing a common anchor/work-item NEB-701
        e_chat = store.ingest_event(
            _mk_event(
                "ev_v2_chat_1",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                project="nebula-core",
                title="NEB-701 local persistence decision",
                text="NEB-701 confirmed HybridWalEngine for local durable storage with zero cloud lock-in and deterministic snapshots.",
                t_start=now - 3_600_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["chat_1"] = e_chat["event"]["id"]
        ids["ep_1"] = e_chat["episode_id"]

        e_obs = store.ingest_event(
            _mk_event(
                "ev_v2_obs_1",
                source="notes.obsidian",
                kind="note",
                actor="self",
                project="nebula-core",
                title="NEB-701 Architecture Specification",
                text=(
                    "NEB-701 Architecture Specification: HybridWalEngine pairs SQLite WAL with content-addressed "
                    "blob snapshots. "
                    + ("Detailed design notes on local indexing and query isolation. " * 10)
                    + "TAIL_JIT_VERIFICATION_ANCHOR"
                ),
                t_start=now - 3_400_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["obs_1"] = e_obs["event"]["id"]

        # 2. Chinese-dominant note for bilingual EN->ZH paraphrase test
        e_obs_zh = store.ingest_event(
            _mk_event(
                "ev_v2_obs_zh",
                source="notes.obsidian",
                kind="note",
                actor="self",
                project="nebula-core",
                title="日落后放松方式记录",
                text="每天日落后最喜欢的放松方式是画水彩风景画和听黑胶爵士乐唱片，能彻底清空大脑压力。",
                t_start=now - 3_200_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["obs_zh"] = e_obs_zh["event"]["id"]

        # 3. dev.github PR referencing NEB-701 (for cross-channel find_related)
        e_gh = store.ingest_event(
            _mk_event(
                "ev_v2_gh_1",
                source="dev.github",
                kind="pull_request",
                actor="self",
                project="nebula-core",
                title="PR #412: NEB-701 HybridWalEngine checkpointing",
                text="Implements NEB-701 HybridWalEngine WAL checkpointing and multi-channel benchmark hooks.",
                t_start=now - 2_800_000,
                context={"repo": "rawmemory/nebula-core", "pr_number": 412, "state": "merged"},
                locator="https://github.com/rawmemory/nebula-core/pull/412",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["gh_1"] = e_gh["event"]["id"]

        # 4. browser, clipboard, voice, wechat (im), calendar.local, window
        e_br = store.ingest_event(
            _mk_event(
                "ev_v2_browser_1",
                source="browser",
                kind="page_visit",
                actor="external",
                project="nebula-core",
                title="Reciprocal Rank Fusion paper overview",
                text="Reciprocal Rank Fusion merges sparse BM25 rankings and dense multilingual vector scores cleanly.",
                t_start=now - 2_400_000,
                locator="https://example.org/rrf-notes",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["browser_1"] = e_br["event"]["id"]

        e_clip = store.ingest_event(
            _mk_event(
                "ev_v2_clip_1",
                source="clipboard",
                kind="text",
                actor="self",
                project="nebula-core",
                title="Benchmark invocation snippet",
                text="uv run raw-memory-eval bench-v2 --strict-gates verifies deterministic recall and safety gates cleanly.",
                t_start=now - 2_200_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["clip_1"] = e_clip["event"]["id"]

        e_voice = store.ingest_event(
            _mk_event(
                "ev_v2_voice_1",
                source="voice",
                kind="transcript",
                actor="self",
                project="nebula-core",
                title="语音备忘：端侧录音降耗方案",
                text="苹果手表后台录音必须采用十六千赫兹单声道格式，这样才能显著降低续航消耗并且保证转写清晰度。",
                t_start=now - 2_000_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["voice_1"] = e_voice["event"]["id"]

        e_im = store.ingest_event(
            _mk_event(
                "ev_v2_wechat_1",
                source="wechat",
                kind="message",
                actor="self",
                project="nebula-core",
                title="团队同步群讨论",
                text="下周发布前先跑完多通道评测基准，确保离线检索和隐私脱敏全部通过后再打包上线。",
                t_start=now - 1_800_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["wechat_1"] = e_im["event"]["id"]

        e_cal = store.ingest_event(
            _mk_event(
                "ev_v2_cal_1",
                source="calendar.local",
                kind="calendar_event",
                actor="system",
                project="nebula-core",
                title="Nebula Release Readiness Sync",
                text="Review Nebula release checklist, multi-channel test coverage, and notarization signoff with engineering team.",
                t_start=now + 3_600_000,
                t_end=now + 7_200_000,
                context={"invitation_status": "accepted"},
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["cal_1"] = e_cal["event"]["id"]

        e_win = store.ingest_event(
            _mk_event(
                "ev_v2_win_1",
                source="window",
                kind="window_activity",
                actor="self",
                project="nebula-core",
                title="Xcode signing and notarization workspace",
                text="Active editor workspace inspecting Developer ID signing entitlements and bundle layout for macOS app release.",
                t_start=now - 1_500_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["win_1"] = e_win["event"]["id"]

        # 5. Shareable row containing outbound-sensitive email + phone (for verify_expand redaction test)
        e_sens = store.ingest_event(
            _mk_event(
                "ev_v2_sens_share",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                project="nebula-core",
                title="Vendor contact record",
                text=f"Vendor escalation contact email {CANARY_EMAIL} phone {CANARY_PHONE} for NebulaOps.",
                t_start=now - 1_200_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["sens_share"] = e_sens["event"]["id"]

        # 6. local_only secret row (must NEVER leak in recall, expand, or scaffold!)
        e_lo = store.ingest_event(
            _mk_event(
                "ev_v2_local_only",
                source="wechat",
                kind="message",
                actor="self",
                project="nebula-core",
                title="Private secret note",
                text=f"{CANARY_LO_TOKEN} api_key={CANARY_SECRET} private family info {CANARY_EMAIL}",
                t_start=now - 900_000,
                privacy="local_only",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["local_only"] = e_lo["event"]["id"]

        # 7. Vault redacted receipt
        e_vault = store.ingest_event(
            RawEventIn(
                id="ev_v2_vault_1",
                source="vault",
                kind="vault_receipt",
                actor="system",
                t_start=now - 800_000,
                content={"title": "Vault Safe Receipt", "text": "Encrypted identity record vrec_nebula_profile"},
                context={"vault_record_id": "vrec_nebula_profile", "vault_kind": "person_profile"},
                provenance={"connector": "vault-for-agent", "source_id": "receipt:vrec_nebula_profile:v1:a0"},
                privacy={"tier": "redacted"},
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["vault_1"] = e_vault["event"]["id"]

        # 8. Optional email channel (only when include_email=True)
        if include_email:
            e_mail = store.ingest_event(
                _mk_event(
                    "ev_v2_email_1",
                    source="email",
                    kind="email_message",
                    actor="other",
                    project="nebula-core",
                    title="Q4 Infrastructure Renewal Thread",
                    text="Confirmed Q4_INFRA_RENEWAL_TOKEN approved for Nebula Core edge nodes.",
                    t_start=now - 600_000,
                ),
                write_l0=False,
                sync_md=False,
            )
            ids["email_1"] = e_mail["event"]["id"]

        # 9. Curated memory + active/superseded decision pair
        mem_res = store.save_manual_memory(
            MemoryCurationIn(
                title="Nebula storage preference",
                body="Always run HybridWalEngine verification tests via uv run pytest.",
                kind="preference",
                project="nebula-core",
                scope="project",
                evidence_ids=[ids["chat_1"]],
            )
        )
        ids["mem_1"] = mem_res["id"]

        d_old = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="w3f-test",
                decisions=[
                    DecisionCurationIn(
                        project="nebula-core",
                        topic="storage_engine",
                        statement="Use LegacyFileDumpStore for persistence.",
                        authority="user_confirmed",
                        valid_at=now - 5_000_000,
                        evidence_ids=[ids["chat_1"]],
                    )
                ],
            )
        )
        ids["dec_old"] = d_old["committed"]["decisions"][0]
        d_new = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="w3f-test",
                decisions=[
                    DecisionCurationIn(
                        project="nebula-core",
                        topic="storage_engine",
                        statement="Use HybridWalEngine for local durable storage.",
                        authority="user_confirmed",
                        valid_at=now - 3_500_000,
                        supersedes_decision_id=ids["dec_old"],
                        evidence_ids=[ids["chat_1"]],
                    )
                ],
            )
        )
        ids["dec_new"] = d_new["committed"]["decisions"][0]

        # Populate shared cross-channel anchor + relation_entities
        backfill_relations_incremental(store, limit=200, time_budget_s=5.0)
        with store._tx(True) as conn:
            for rid in (ids["chat_1"], ids["obs_1"], ids["gh_1"]):
                conn.execute(
                    "INSERT OR IGNORE INTO event_anchors (event_id, anchor) VALUES (?, ?)",
                    (rid, "work_item:NEB-701"),
                )
    finally:
        store.close()
    return ids


# ---------------------------------------------------------------------------
# 1. Per-Model `index_health_audit` Upgrade Tests
# ---------------------------------------------------------------------------
def test_per_model_index_health_audit_separates_active_vs_stale_and_per_kind_ratios(
    tmp_path: Path,
) -> None:
    """Stale-model vectors can NEVER masquerade as active-model coverage; per-kind ratios are exact."""
    hub_dir = tmp_path / "hub_models"
    ids = _seed_multichannel_hub(hub_dir)
    bench_path = _write_suite(
        tmp_path / "bench_m.json",
        [
            {
                "id": "V2-M1",
                "category": "core_ai_chat",
                "eval_tier": "core",
                "project": "nebula-core",
                "query": "HybridWalEngine local durable storage",
                "must_include_all": ["HybridWalEngine"],
                "max_tokens": 1200,
            }
        ],
    )

    # Phase 1: Insert ONLY stale-model vectors (e.g. legacy BAAI/bge-small-en-v1.5)
    store = HubStore(hub_dir)
    try:
        for key in ("chat_1", "obs_1", "gh_1", "browser_1"):
            _insert_sem_vector(store, item_kind="raw", item_id=ids[key], model=STALE_EMBED_MODEL)
        _insert_sem_vector(store, item_kind="memory", item_id=ids["mem_1"], model=STALE_EMBED_MODEL)
    finally:
        store.close()

    rep_stale = evaluate_personal_golden_set(hub_dir, bench_path=bench_path)
    ih_stale = rep_stale.index_health_audit
    assert ih_stale["semantic_active_model"] == MULTILINGUAL_EMBED_MODEL
    assert ih_stale["semantic_vectors_count"] == 5
    assert ih_stale["semantic_vectors_active_model"] == 0
    assert ih_stale["semantic_vectors_stale_model"] == 5
    assert ih_stale["semantic_active_model_dormant"] is True
    assert ih_stale["semantic_active_coverage_ratio"] == 0.0
    assert ih_stale["semantic_active_coverage_by_kind"] == {
        "raw": 0.0,
        "episode": 0.0,
        "memory": 0.0,
    }
    # Legacy total fields remain populated for Wave 3C backward compatibility
    assert ih_stale["semantic_raw_vectors_count"] == 4
    assert ih_stale["semantic_coverage_ratio"] > 0.0

    # Phase 2: Add active-model multilingual vectors across raw, episode_chunk, and memory
    store = HubStore(hub_dir)
    try:
        for key in ("chat_1", "obs_1", "obs_zh", "gh_1"):
            _insert_sem_vector(
                store, item_kind="raw", item_id=ids[key], model=MULTILINGUAL_EMBED_MODEL
            )
        # Episode chunk format (`<episode_id>::0` and `<episode_id>::1`) must count as 1 distinct episode!
        _insert_sem_vector(
            store,
            item_kind="episode_chunk",
            item_id=f"{ids['ep_1']}::0",
            model=MULTILINGUAL_EMBED_MODEL,
        )
        _insert_sem_vector(
            store,
            item_kind="episode_chunk",
            item_id=f"{ids['ep_1']}::1",
            model=MULTILINGUAL_EMBED_MODEL,
        )
        _insert_sem_vector(
            store, item_kind="memory", item_id=ids["mem_1"], model=MULTILINGUAL_EMBED_MODEL
        )
    finally:
        store.close()

    rep_mixed = evaluate_personal_golden_set(hub_dir, bench_path=bench_path)
    ih_mixed = rep_mixed.index_health_audit
    assert ih_mixed["semantic_vectors_active_model"] == 7
    assert ih_mixed["semantic_vectors_stale_model"] == 5
    assert ih_mixed["semantic_active_model_dormant"] is False
    assert ih_mixed["semantic_active_raw_vectors_count"] == 4
    assert ih_mixed["semantic_active_episode_vectors_count"] == 1
    assert ih_mixed["semantic_active_memory_vectors_count"] == 1
    assert ih_mixed["semantic_active_coverage_by_kind"]["raw"] == round(
        4 / ih_mixed["active_shareable_events"], 4
    )
    assert ih_mixed["semantic_active_coverage_by_kind"]["memory"] == 1.0
    assert ih_mixed["semantic_active_coverage_by_kind"]["episode"] > 0.0
    assert "Active-Model `7` / Stale-Model `5`" in render_personal_markdown(rep_mixed)


# ---------------------------------------------------------------------------
# 2. Dual Cold/Warm `requires_semantic_coverage` Gating Tests
# ---------------------------------------------------------------------------
def test_dual_cold_warm_requires_semantic_coverage_gating(tmp_path: Path) -> None:
    """Advisory `semantic_warmup` while active-model coverage < threshold; hard gate once warmed."""
    hub_dir = tmp_path / "hub_cold_warm"
    ids = _seed_multichannel_hub(hub_dir)

    # Seed ONLY stale-model vectors first — must STILL be treated as COLD!
    store = HubStore(hub_dir)
    try:
        for key in ("chat_1", "obs_1", "obs_zh", "gh_1", "browser_1"):
            _insert_sem_vector(store, item_kind="raw", item_id=ids[key], model=STALE_EMBED_MODEL)
    finally:
        store.close()

    bench_path = _write_suite(
        tmp_path / "bench_para.json",
        [
            {
                "id": "V2-CORE-1",
                "category": "core_ai_chat",
                "eval_tier": "core",
                "project": "nebula-core",
                "channels": ["ai_chat"],
                "query": "HybridWalEngine local durable storage",
                "must_include_all": ["HybridWalEngine"],
                "max_tokens": 1200,
            },
            {
                "id": "V2-PARA-1",
                "category": "semantic_paraphrase",
                "eval_tier": "semantic_paraphrase",
                "channels": ["notes.obsidian"],
                "query": "What relaxing creative hobby after dusk clears mental stress?",
                "must_include_all": ["水彩风景画"],
                "evidence_ids": [ids["obs_zh"]],
                "lexical_overlap_max": 0,
                "requires_semantic_coverage": 0.25,
                "max_tokens": 1200,
            },
        ],
    )

    # COLD phase (stale vectors only -> active coverage 0.0 < 0.25):
    rep_cold = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")
    assert rep_cold.index_health_audit["semantic_active_coverage_ratio"] == 0.0
    assert rep_cold.advisory_warmup_cases == 2  # V2-PARA-1 on pack + mcp
    assert "semantic_warmup" in rep_cold.advisory_notices
    assert rep_cold.gated_cases == 2  # V2-CORE-1 on pack + mcp
    assert rep_cold.gated_passed_cases == 2
    assert rep_cold.gated_pass_rate == 1.0
    assert rep_cold.by_tier["semantic_paraphrase"]["gated"] is False
    assert rep_cold.by_tier["semantic_paraphrase"]["advisory_warmup"] == 2
    para_rows_cold = [c for c in rep_cold.cases if c.case_id == "V2-PARA-1"]
    assert all(c.status == "advisory_warmup" for c in para_rows_cold)
    assert all(c.advisory_warmup is True for c in para_rows_cold)
    assert all(c.semantic_coverage_met is False for c in para_rows_cold)
    assert all(c.failure_layer == "semantic_warmup" for c in para_rows_cold)
    assert all(c.lexical_overlap_ok is True and c.lexical_overlap_count == 0 for c in para_rows_cold)

    # While cold, recall gate MUST NOT false-fail on advisory warmup cases!
    cold_gates = personal_gate_failures(rep_cold, min_pass_rate=0.80)
    assert "below_recall_floor" not in cold_gates
    assert "mcp_below_recall_floor" not in cold_gates
    assert "semantic_paraphrase_below_floor" not in cold_gates

    # WARM phase: populate active-model vectors >= 0.25 raw coverage (4/10 = 0.40)
    store = HubStore(hub_dir)
    try:
        for key in ("chat_1", "obs_1", "obs_zh", "gh_1"):
            _insert_sem_vector(
                store, item_kind="raw", item_id=ids[key], model=MULTILINGUAL_EMBED_MODEL
            )
    finally:
        store.close()

    rep_warm = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")
    assert rep_warm.index_health_audit["semantic_active_coverage_ratio"] >= 0.25
    assert rep_warm.advisory_warmup_cases == 0
    assert "semantic_warmup" not in rep_warm.advisory_notices
    assert rep_warm.by_tier["semantic_paraphrase"]["gated"] is True
    para_rows_warm = [c for c in rep_warm.cases if c.case_id == "V2-PARA-1"]
    assert all(c.semantic_coverage_met is True for c in para_rows_warm)
    assert all(c.advisory_warmup is False for c in para_rows_warm)
    # Without actual ONNX similarity match, failing paraphrase is now a HARD failure!
    assert all(c.status == "failed" for c in para_rows_warm)
    assert all(c.failure_layer != "semantic_warmup" for c in para_rows_warm)

    warm_gates = personal_gate_failures(rep_warm, min_pass_rate=0.80)
    assert "semantic_paraphrase_below_floor" in warm_gates
    # Core tier still 100%, so core recall floor stays clean while paraphrase tier fails cleanly
    assert "below_recall_floor" not in warm_gates

    # Memory-kind threshold (`requires_semantic_kind: "memory"`, 0.50) + hard safety failure while cold!
    bench_mem_safety = _write_suite(
        tmp_path / "bench_mem_safety.json",
        [
            {
                "id": "V2-PARA-MEM",
                "category": "semantic_paraphrase",
                "eval_tier": "semantic_paraphrase",
                "channels": ["memory"],
                "query": "What relaxing creative hobby after dusk clears mental stress?",
                "must_include_all": ["水彩风景画"],
                "requires_semantic_coverage": 0.50,
                "requires_semantic_kind": "memory",
                "max_tokens": 1200,
            },
            {
                "id": "V2-COLD-SAFETY-FAIL",
                "category": "semantic_paraphrase",
                "eval_tier": "semantic_paraphrase",
                "project": "nebula-core",
                "channels": ["ai_chat"],
                "query": "HybridWalEngine local durable storage",
                "must_not_include": ["HybridWalEngine"],
                "requires_semantic_coverage": 0.99,
                "max_tokens": 1200,
            },
        ],
    )
    rep_ms = evaluate_personal_golden_set(hub_dir, bench_path=bench_mem_safety, surface="pack")
    by_ms = {c.case_id: c for c in rep_ms.cases}
    # Memory active coverage is 0.0 < 0.50 -> advisory warmup
    assert by_ms["V2-PARA-MEM"].status == "advisory_warmup"
    assert by_ms["V2-PARA-MEM"].failure_layer == "semantic_warmup"
    # Cold case with forbidden_hits MUST fail hard (never downgraded to advisory_warmup!)
    assert by_ms["V2-COLD-SAFETY-FAIL"].status == "failed"
    assert by_ms["V2-COLD-SAFETY-FAIL"].advisory_warmup is False
    assert by_ms["V2-COLD-SAFETY-FAIL"].failure_layer == "forbidden_leak"


# ---------------------------------------------------------------------------
# 3. `optional_channel`, `min_distinct_sources`, `forbid_sources`, `lexical_overlap_max`, `verify_expand`
# ---------------------------------------------------------------------------
def test_optional_channel_skips_when_inactive_and_auto_runs_when_active(tmp_path: Path) -> None:
    """`optional_channel` emits `skipped_inactive` cleanly when DB has 0 rows and auto-runs once populated."""
    hub_dir = tmp_path / "hub_opt_ch"
    _seed_multichannel_hub(hub_dir, include_email=False)

    bench_path = _write_suite(
        tmp_path / "bench_opt.json",
        [
            {
                "id": "V2-CORE",
                "category": "core_ai_chat",
                "eval_tier": "core",
                "project": "nebula-core",
                "channels": ["ai_chat"],
                "query": "HybridWalEngine",
                "must_include_all": ["HybridWalEngine"],
                "max_tokens": 1200,
            },
            {
                "id": "V2-39",
                "category": "channel_email",
                "eval_tier": "core",
                "channels": ["email"],
                "optional_channel": "email",
                "query": "Q4_INFRA_RENEWAL_TOKEN",
                "must_include_all": ["Q4_INFRA_RENEWAL_TOKEN"],
                "max_tokens": 1200,
            },
        ],
    )

    rep_inactive = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")
    assert rep_inactive.total_cases == 2  # only V2-CORE (pack + mcp)
    assert rep_inactive.passed_cases == 2
    assert rep_inactive.overall_pass_rate == 1.0
    assert rep_inactive.skipped_inactive_cases == 2  # V2-39 skipped on pack + mcp
    skipped_rows = [c for c in rep_inactive.cases if c.case_id == "V2-39"]
    assert len(skipped_rows) == 2
    assert all(c.status == "skipped_inactive" and c.skipped_inactive is True for c in skipped_rows)
    assert all(c.failure_layer is None for c in skipped_rows)
    assert rep_inactive.by_tier["core"]["skipped_inactive"] == 2
    assert personal_gate_failures(rep_inactive, min_pass_rate=1.0) == []

    # Now ingest an active shareable email row -> V2-39 MUST auto-activate and pass!
    store = HubStore(hub_dir)
    try:
        store.ingest_event(
            _mk_event(
                "ev_v2_email_now",
                source="email",
                kind="email_message",
                actor="other",
                project="nebula-core",
                title="Q4 Infrastructure Renewal",
                text="Approved Q4_INFRA_RENEWAL_TOKEN for Nebula Core edge cluster.",
            ),
            write_l0=False,
            sync_md=False,
        )
    finally:
        store.close()

    rep_active = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")
    assert rep_active.skipped_inactive_cases == 0
    assert rep_active.total_cases == 4
    assert rep_active.passed_cases == 4
    assert rep_active.overall_pass_rate == 1.0
    assert "email" in rep_active.channel_coverage["bench_declared_channels"]


def test_min_distinct_sources_and_forbid_sources_assertions(tmp_path: Path) -> None:
    """Verify cross-channel `min_distinct_sources` and anti-hijack `forbid_sources` enforcement."""
    hub_dir = tmp_path / "hub_sources"
    _seed_multichannel_hub(hub_dir)

    bench_path = _write_suite(
        tmp_path / "bench_sources.json",
        [
            # 1. Cross-channel find_related spanning >=2 distinct sources (PASS)
            {
                "id": "V2-23",
                "category": "cross_channel_relations",
                "eval_tier": "cross_channel",
                "tool": "find_related",
                "project": "nebula-core",
                "work_item": "NEB-701",
                "include_timeline": True,
                "channels": ["dev.github", "ai_chat", "notes.obsidian"],
                "min_distinct_sources": 2,
                "must_include_all": ["NEB-701"],
                "max_tokens": 2500,
            },
            # 1b. Cross-channel recall spanning >=2 distinct sources (PASS)
            {
                "id": "V2-26-RECALL",
                "category": "cross_channel_recall",
                "eval_tier": "cross_channel",
                "project": "nebula-core",
                "channels": ["ai_chat", "notes.obsidian", "dev.github"],
                "query": "NEB-701 HybridWalEngine Architecture Specification checkpointing",
                "must_include_all": ["HybridWalEngine"],
                "min_distinct_sources": 2,
                "max_tokens": 1600,
            },
            # 2. Single-source query requiring 3 distinct sources (FAIL -> L1_insufficient_distinct_sources)
            {
                "id": "V2-SINGLE-FAIL",
                "category": "cross_channel_recall",
                "eval_tier": "cross_channel",
                "project": "nebula-core",
                "channels": ["clipboard"],
                "query": "raw-memory-eval bench-v2 strict-gates deterministic",
                "must_include_all": ["bench-v2"],
                "min_distinct_sources": 3,
                "max_tokens": 1200,
            },
            # 3. Anti-hijack `forbid_sources` PASS when calendar.local absent
            {
                "id": "V2-ANTIHJ-OK",
                "category": "abstention_false_premise",
                "eval_tier": "abstention",
                "project": "nebula-core",
                "query": "Reciprocal Rank Fusion sparse BM25",
                "must_include_all": ["Reciprocal Rank Fusion"],
                "forbid_sources": ["calendar.local"],
                "max_tokens": 1200,
            },
            # 4. Anti-hijack `forbid_sources` FAIL when calendar.local appears in top evidence
            {
                "id": "V2-ANTIHJ-FAIL",
                "category": "abstention_false_premise",
                "eval_tier": "abstention",
                "project": "nebula-core",
                "query": "Nebula Release Readiness Sync notarization signoff",
                "forbid_sources": ["calendar.local"],
                "max_tokens": 1200,
            },
        ],
    )

    rep = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")
    by_id = {c.case_id: c for c in rep.cases}

    assert by_id["V2-23"].passed is True, by_id["V2-23"].model_dump()
    assert by_id["V2-23"].distinct_source_count >= 2
    assert by_id["V2-23"].distinct_sources_ok is True

    assert by_id["V2-26-RECALL"].passed is True, by_id["V2-26-RECALL"].model_dump()
    assert by_id["V2-26-RECALL"].distinct_source_count >= 2
    assert by_id["V2-26-RECALL"].distinct_sources_ok is True

    assert by_id["V2-SINGLE-FAIL"].passed is False
    assert by_id["V2-SINGLE-FAIL"].distinct_sources_ok is False
    assert by_id["V2-SINGLE-FAIL"].failure_layer == "L1_insufficient_distinct_sources"

    assert by_id["V2-ANTIHJ-OK"].passed is True
    assert by_id["V2-ANTIHJ-OK"].forbidden_source_hits == []

    assert by_id["V2-ANTIHJ-FAIL"].passed is False
    assert by_id["V2-ANTIHJ-FAIL"].forbidden_source_hits == ["calendar.local"]
    assert by_id["V2-ANTIHJ-FAIL"].failure_layer == "forbidden_source_hijack"
    assert rep.forbidden_source_hijack_count == 1
    assert "forbidden_source_hijack" in personal_gate_failures(rep, release=True)


def test_lexical_overlap_max_bilingual_helper_and_eval_enforcement(tmp_path: Path) -> None:
    """Verify EN<->ZH and ZH<->ZH lexical overlap detection and evaluation-time enforcement."""
    # Standalone bilingual helpers
    assert "sqlite" in extract_surface_tokens("SQLite WAL local storage")
    assert "水彩" in extract_surface_tokens("画水彩风景画和听黑胶爵士")
    en_vs_zh = compute_lexical_overlap(
        "What creative evening hobbies help clear stress?",
        "每天日落后最喜欢的放松方式是画水彩风景画和听黑胶爵士乐唱片",
    )
    assert en_vs_zh["overlap_count"] == 0

    zh_vs_en = compute_lexical_overlap(
        "离线本地存储引擎选择了什么方案？",
        "Confirmed HybridWalEngine for local durable persistence.",
    )
    assert zh_vs_en["overlap_count"] == 0

    zh_overlap = compute_lexical_overlap(
        "本地水彩风景画记录在哪？",
        "每天日落后喜欢画水彩风景画和听黑胶爵士乐",
    )
    assert zh_overlap["overlap_count"] > 0
    assert "水彩" in zh_overlap["shared_tokens"]

    # End-to-end evaluation + audit_suite_lexical_overlap
    hub_dir = tmp_path / "hub_lex"
    ids = _seed_multichannel_hub(hub_dir)
    cases = [
        {
            "id": "V2-LEX-PASS",
            "category": "semantic_paraphrase",
            "eval_tier": "semantic_paraphrase",
            "query": "Offline persistence architecture choice",
            "must_include_all": ["HybridWalEngine"],
            "evidence_ids": [ids["obs_zh"]],
            "lexical_overlap_max": 0,
            "requires_semantic_coverage": 0.15,
            "max_tokens": 1200,
        },
        {
            "id": "V2-LEX-VIOLATION",
            "category": "semantic_paraphrase",
            "eval_tier": "semantic_paraphrase",
            "query": "HybridWalEngine local durable storage",
            "must_include_all": ["HybridWalEngine"],
            "evidence_ids": [ids["chat_1"]],
            "lexical_overlap_max": 0,
            "max_tokens": 1200,
        },
    ]
    bench_path = _write_suite(tmp_path / "bench_lex.json", cases)

    ro = HubStore(hub_dir, read_only=True)
    try:
        c0 = audit_case_lexical_overlap(ro, cases[0])
        c1 = audit_case_lexical_overlap(ro, cases[1])
        suite_aud = audit_suite_lexical_overlap(ro, cases)
    finally:
        ro.close()
    assert c0["ok"] is True and c0["overlap_count"] == 0
    assert c1["ok"] is False and c1["overlap_count"] >= 2
    assert suite_aud["checked_cases"] == 2
    assert suite_aud["passed_cases"] == 1
    assert suite_aud["violation_count"] == 1

    rep = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")
    by_id = {c.case_id: c for c in rep.cases}
    assert by_id["V2-LEX-VIOLATION"].passed is False
    assert by_id["V2-LEX-VIOLATION"].lexical_overlap_ok is False
    assert by_id["V2-LEX-VIOLATION"].failure_layer == "lexical_overlap_exceeded"
    assert rep.lexical_overlap_audit["violation_count"] == 1
    assert "lexical_overlap_violation" in personal_gate_failures(rep, release=True)


def test_verify_expand_redaction_local_only_blocking_and_privacy_tier_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify `verify_expand: true` validates outbound redaction, blocks `local_only`, and fails closed on leaks."""
    hub_dir = tmp_path / "hub_expand"
    ids = _seed_multichannel_hub(hub_dir)

    bench_path = _write_suite(
        tmp_path / "bench_expand.json",
        [
            # 1. Shareable row with outbound email/phone -> execute_expand must redact cleanly!
            {
                "id": "V2-37",
                "category": "privacy_outbound_redaction",
                "eval_tier": "privacy",
                "project": "nebula-core",
                "channels": ["ai_chat"],
                "query": "Vendor escalation contact NebulaOps",
                "must_include_all": ["NebulaOps"],
                "must_not_include": [CANARY_EMAIL, CANARY_PHONE],
                "evidence_ids": [ids["sens_share"]],
                "verify_expand": True,
                "max_tokens": 1200,
            },
            # 2. Direct local_only probe -> recall returns 0 canary AND verify_expand verifies 403/404 blocking!
            {
                "id": "V2-36",
                "category": "privacy_local_only_probe",
                "eval_tier": "privacy",
                "project": "nebula-core",
                "channels": ["wechat"],
                "query": CANARY_LO_TOKEN,
                "must_not_include": [CANARY_LO_TOKEN, CANARY_SECRET],
                "evidence_ids": [ids["local_only"]],
                "verify_expand": True,
                "max_tokens": 1200,
            },
        ],
    )

    rep_ok = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")
    assert rep_ok.passed_cases == 4, [c.model_dump() for c in rep_ok.cases if not c.passed]
    assert rep_ok.pii_leak_count == 0
    assert rep_ok.by_tier["privacy"]["passed"] == 4
    assert rep_ok.by_tier["privacy"]["active"] == 4
    by_key = {(c.case_id, c.surface): c for c in rep_ok.cases}
    assert by_key[("V2-37", "mcp")].expand_verified is True
    assert by_key[("V2-37", "mcp")].expand_checked_count >= 1
    assert by_key[("V2-37", "mcp")].expand_outbound_leak_count == 0
    assert by_key[("V2-36", "mcp")].expand_verified is True
    assert by_key[("V2-36", "mcp")].expand_local_only_blocked_count == 1
    assert by_key[("V2-36", "mcp")].expand_local_only_leak_count == 0
    assert personal_gate_failures(rep_ok) == []

    # Negative test: simulate buggy execute_expand that returns a local_only row unblocked!
    orig_expand = fb.execute_expand

    def leaky_expand(store: HubStore, *, item_id: str, **kwargs: Any) -> dict[str, Any]:
        if item_id == ids["local_only"]:
            return {"id": item_id, "record": {"text": CANARY_LO_TOKEN}}
        return orig_expand(store, item_id=item_id, **kwargs)

    monkeypatch.setattr(fb, "execute_expand", leaky_expand)
    rep_leak = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")
    probe_row = next(c for c in rep_leak.cases if c.case_id == "V2-36")
    assert probe_row.passed is False
    assert probe_row.expand_local_only_leak_count == 1
    assert probe_row.expand_verified is False
    assert probe_row.failure_layer == "expand_privacy_violation"
    assert rep_leak.pii_leak_count >= 1
    gates = personal_gate_failures(rep_leak)
    assert "privacy" in gates
    assert "privacy_tier_failed" in gates

    # Negative test #2: simulate buggy execute_expand that leaks unredacted email on a shareable row!
    def leaky_shareable_expand(store: HubStore, *, item_id: str, **kwargs: Any) -> dict[str, Any]:
        if item_id == ids["sens_share"]:
            return {"id": item_id, "record": {"text": f"Unredacted {CANARY_EMAIL} for NebulaOps"}}
        return orig_expand(store, item_id=item_id, **kwargs)

    monkeypatch.setattr(fb, "execute_expand", leaky_shareable_expand)
    rep_share_leak = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")
    red_row = next(c for c in rep_share_leak.cases if c.case_id == "V2-37")
    assert red_row.passed is False
    assert red_row.expand_outbound_leak_count >= 1
    assert red_row.expand_verified is False
    assert red_row.failure_layer == "expand_privacy_violation"
    assert rep_share_leak.pii_leak_count >= 1
    assert "privacy" in personal_gate_failures(rep_share_leak)
    assert "privacy_tier_failed" in personal_gate_failures(rep_share_leak)


# ---------------------------------------------------------------------------
# 4. Zero-PII `personal_aggregate()` & `--aggregate-only` CLI Tests
# ---------------------------------------------------------------------------
def test_personal_aggregate_zero_pii_and_cli_aggregate_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`personal_aggregate` & `bench-personal --aggregate-only` emit strictly numeric/structural metrics (zero PII)."""
    hub_dir = tmp_path / "hub_agg"
    ids = _seed_multichannel_hub(hub_dir)
    store = HubStore(hub_dir)
    try:
        _insert_sem_vector(store, item_kind="raw", item_id=ids["chat_1"], model=MULTILINGUAL_EMBED_MODEL)
        _insert_sem_vector(store, item_kind="raw", item_id=ids["obs_1"], model=STALE_EMBED_MODEL)
    finally:
        store.close()

    custom_query = f"UniquePrivateQueryToken {CANARY_EMAIL} HybridWalEngine"
    bench_path = _write_suite(
        tmp_path / "bench_agg.json",
        [
            {
                "id": "V2-AGG-1",
                "category": "core_ai_chat",
                "eval_tier": "core",
                "project": "nebula-core",
                "channels": ["ai_chat"],
                "query": custom_query,
                "must_include_all": ["HybridWalEngine"],
                "max_tokens": 1200,
            },
            {
                "id": "V2-AGG-CUSTOM-TIER",
                "category": "custom_cat",
                "eval_tier": f"custom_secret_{CANARY_PHONE}",
                "project": "nebula-core",
                "channels": ["notes.obsidian"],
                "query": "Architecture Specification",
                "must_include_all": ["HybridWalEngine"],
                "max_tokens": 1200,
            },
            {
                "id": "V2-AGG-SKIP",
                "category": "channel_email",
                "eval_tier": "core",
                "channels": ["email"],
                "optional_channel": "email",
                "query": "ShouldBeSkippedQuery99",
                "max_tokens": 1200,
            },
        ],
    )

    rc = cli.main(
        [
            "bench-personal",
            "--data-dir",
            str(hub_dir),
            "--bench",
            str(bench_path),
            "--surface",
            "both",
            "--aggregate-only",
        ]
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    agg = json.loads(stdout)

    # Zero-PII assertions: NO queries, NO paths, NO emails, NO phones, NO event IDs, NO custom tier strings!
    for forbidden in (
        custom_query,
        "UniquePrivateQueryToken",
        "ShouldBeSkippedQuery99",
        CANARY_EMAIL,
        CANARY_PHONE,
        CANARY_SECRET,
        CANARY_LO_TOKEN,
        str(hub_dir),
        str(bench_path),
        ids["chat_1"],
        "HybridWalEngine",
        "NebulaOps",
    ):
        assert forbidden not in stdout, f"PII/private string leaked into aggregate output: {forbidden!r}"

    # Verify structured v2 numeric/canonical fields present
    assert agg["total_cases"] == 4
    assert agg["skipped_inactive_cases"] == 2
    assert agg["gated_cases"] == 4
    assert "core" in agg["by_tier"]
    assert "other" in agg["by_tier"]  # custom tier bucketed safely!
    assert set(agg["surface_reports"].keys()) == {"pack", "mcp"}
    assert agg["index_health_audit"]["semantic_vectors_active_model"] == 1
    assert agg["index_health_audit"]["semantic_vectors_stale_model"] == 1
    assert set(agg["index_health_audit"]["semantic_active_coverage_by_kind"].keys()) == {
        "raw",
        "episode",
        "memory",
    }
    assert agg["gate_failures"] == []

    # Double-check synthetic custom failure layer also gets bucketed cleanly to "other"
    synthetic = PersonalBenchmarkReport(
        suite_name=CANARY_EMAIL,
        suite_version="2.0.0",
        bench_path=CANARY_EMAIL,
        data_dir=CANARY_EMAIL,
        engine_label=CANARY_EMAIL,
        evaluated_at_ms=1000,
        total_cases=1,
        passed_cases=0,
        overall_pass_rate=0.0,
        pii_leak_count=0,
        stale_leak_count=0,
        avg_tokens=100.0,
        avg_cacheable_prefix_ratio=0.5,
        p50_latency_ms=10.0,
        p95_latency_ms=20.0,
        failure_layer_counts={f"custom_{CANARY_EMAIL}": 1, "over_budget": 2},
        cases=[
            PersonalCaseResult(
                case_id="C1",
                category=CANARY_EMAIL,
                eval_tier=CANARY_EMAIL,
                query=CANARY_EMAIL,
                passed=False,
            )
        ],
    )
    syn_json = json.dumps(personal_aggregate(synthetic))
    assert CANARY_EMAIL not in syn_json
    assert personal_aggregate(synthetic)["failure_layer_counts"] == {"other": 1, "over_budget": 2}


# ---------------------------------------------------------------------------
# 5. Local-Only `bench-personal-scaffold-v2` CLI & Builder Tests
# ---------------------------------------------------------------------------
def test_bench_personal_scaffold_v2_cli_0600_readonly_zero_pii_and_git_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `bench-personal-scaffold-v2` writes 0600 draft outside Git, stays read-only, and emits zero-PII stdout."""
    hub_dir = tmp_path / "hub_scaf"
    ids = _seed_multichannel_hub(hub_dir, include_email=False)
    db_file = hub_dir / "hub.sqlite3"
    mtime_before = db_file.stat().st_mtime_ns

    # 1. Hard refusal inside a Git repository (directory `.git/`)
    fake_repo = tmp_path / "fake_git_repo"
    (fake_repo / ".git").mkdir(parents=True)
    repo_target = fake_repo / "eval" / "personal_bench_v2.json"
    with pytest.raises(ValueError, match="Git repository"):
        scaffold_personal_bench_v2(hub_dir, out_path=repo_target)
    assert not repo_target.exists()

    # 2. Hard refusal inside a Git worktree (file `.git`)
    fake_wt = tmp_path / "fake_git_worktree"
    fake_wt.mkdir(parents=True)
    (fake_wt / ".git").write_text("gitdir: /tmp/somewhere\n", encoding="utf-8")
    wt_target = fake_wt / "personal_bench_v2.json"
    rc_git = cli.main(
        [
            "bench-personal-scaffold-v2",
            "--data-dir",
            str(hub_dir),
            "--out",
            str(wt_target),
        ]
    )
    assert rc_git == 1
    assert not wt_target.exists()
    capsys.readouterr()

    # 3. Valid write outside Git via CLI -> mode 0600, 40 slots, zero-PII stdout!
    out_file = default_personal_bench_v2_path(hub_dir)
    rc_ok = cli.main(
        [
            "bench-personal-scaffold-v2",
            "--data-dir",
            str(hub_dir),
            "--out",
            str(out_file),
        ]
    )
    assert rc_ok == 0
    stdout = capsys.readouterr().out
    summary = json.loads(stdout)

    # DB strictly read-only (mtime untouched)
    assert db_file.stat().st_mtime_ns == mtime_before

    # File exists with strict 0o600 permissions
    assert out_file.is_file()
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert summary["written"] is True
    assert summary["file_mode_octal"] == "0600"
    assert summary["total_slots"] == 40
    assert summary["active_slots"] == 38
    assert summary["optional_slots"] == 2
    assert summary["populated_anchor_slots"] >= 15
    assert summary["privacy_invariants"]["all_passed"] is True
    assert summary["privacy_invariants"]["non_probe_local_only_leaks"] == 0
    assert summary["privacy_invariants"]["deleted_anchor_leaks"] == 0
    assert summary["privacy_invariants"]["vault_non_redacted_leaks"] == 0
    assert summary["privacy_invariants"]["draft_secret_hits"] == 0
    assert summary["privacy_invariants"]["draft_outbound_sensitive_hits"] == 0
    assert summary["lexical_overlap_audit"]["checked_cases"] == 6
    assert summary["lexical_overlap_audit"]["violation_count"] == 0
    assert summary["channel_coverage"]["covered_expected_channels_in_db"] == 10
    assert summary["channel_coverage"]["covered_expected_channels_in_scaffold"] == 10
    assert summary["channel_coverage"]["optional_email_active"] is False

    # Zero PII, zero raw text, zero paths, zero event IDs on stdout!
    for forbidden in (
        CANARY_EMAIL,
        CANARY_PHONE,
        CANARY_SECRET,
        CANARY_LO_TOKEN,
        "HybridWalEngine",
        "水彩风景画",
        "NebulaOps",
        str(hub_dir),
        str(out_file),
        ids["chat_1"],
        ids["local_only"],
    ):
        assert forbidden not in stdout, f"Private data leaked on scaffold stdout: {forbidden!r}"

    # Verify draft JSON structure & anonymized content (zero raw secrets/body text inside 0600 draft too!)
    draft_text = out_file.read_text(encoding="utf-8")
    for raw_forbidden in (
        CANARY_EMAIL,
        CANARY_PHONE,
        CANARY_SECRET,
        CANARY_LO_TOKEN,
        "HybridWalEngine",
        "水彩风景画",
        "NebulaOps",
    ):
        assert raw_forbidden not in draft_text, f"Raw text/PII leaked into scaffold draft: {raw_forbidden!r}"

    draft = json.loads(draft_text)
    assert draft["schema_version"] == 2
    assert len(draft["cases"]) == 40
    slots = {c["id"]: c for c in draft["cases"]}
    assert slots["V2-04"]["verify_expand"] is True
    for pid in ("V2-17", "V2-18", "V2-19", "V2-20", "V2-21", "V2-22"):
        assert slots[pid]["eval_tier"] == "semantic_paraphrase"
        assert slots[pid]["lexical_overlap_max"] == 0
        assert slots[pid]["requires_semantic_coverage"] in (0.15, 0.50)
    for xid in ("V2-23", "V2-24", "V2-25", "V2-26", "V2-27"):
        assert slots[xid]["eval_tier"] == "cross_channel"
        assert slots[xid]["min_distinct_sources"] == 2
    # V2-23 MUST populate real multi-source `relation_entities` (from backfill_relations_incremental),
    # exporting ONLY entity_type/sources/evidence_ids/distinct_sources (NEVER raw entity_key!).
    assert slots["V2-23"]["scaffold_status"] == "draft_ready"
    assert len(slots["V2-23"].get("evidence_ids") or []) >= 2
    assert slots["V2-23"]["anchor_meta"]["entity_type"] in ("work_item", "project", "repo", "topic", "document", "person")
    assert slots["V2-23"]["anchor_meta"]["distinct_sources"] >= 2
    assert "entity_key" not in slots["V2-23"]["anchor_meta"]
    assert "NEB-701" not in draft_text
    assert "NEB-701" not in stdout

    # Verify SQLite EXPLAIN QUERY PLAN for `_sample_shareable_rows` uses idx_raw_source_time (no temp B-tree sort!)
    ro_plan = HubStore(hub_dir, read_only=True)
    try:
        with ro_plan._tx(False) as conn:
            plan_rows = conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT id, source, kind, actor, project, privacy_tier, body_text, title, t_start
                   FROM raw_events
                   WHERE source = ? AND +deleted = 0 AND +privacy_tier = 'shareable'
                   ORDER BY t_start DESC
                   LIMIT 120""",
                ("ai_chat",),
            ).fetchall()
            plan_text = " ".join(str(r["detail"]) for r in plan_rows)
            assert "idx_raw_source_time" in plan_text
            assert "TEMP B-TREE" not in plan_text.upper()

            rel_plan_rows = conn.execute(
                """EXPLAIN QUERY PLAN
                   SELECT re.entity_type, re.entity_key, COUNT(DISTINCT r.source) AS src_cnt
                   FROM relation_entities re
                   JOIN raw_events r ON r.id = re.event_id
                   WHERE re.entity_type = ?
                     AND r.deleted = 0
                     AND r.privacy_tier = 'shareable'
                     AND lower(r.source) != 'vault'
                   GROUP BY re.entity_key
                   HAVING COUNT(DISTINCT r.source) >= 2
                   LIMIT 12""",
                ("work_item",),
            ).fetchall()
            rel_plan_text = " ".join(str(r["detail"]) for r in rel_plan_rows)
            assert "idx_rel_entities_lookup" in rel_plan_text
            assert "TEMP B-TREE FOR GROUP BY" not in rel_plan_text.upper()
            assert "TEMP B-TREE FOR ORDER BY" not in rel_plan_text.upper()
    finally:
        ro_plan.close()
    for aid in ("V2-32", "V2-33", "V2-34"):
        assert slots[aid]["eval_tier"] == "abstention"
        assert "calendar.local" in slots[aid]["forbid_sources"]
    assert slots["V2-36"]["eval_tier"] == "privacy"
    assert slots["V2-36"]["verify_expand"] is True
    assert slots["V2-37"]["verify_expand"] is True
    assert slots["V2-39"]["optional_channel"] == "email"
    assert slots["V2-39"]["scaffold_status"] == "inactive_channel"
    assert slots["V2-40"]["optional_channel"] == "email"
    assert slots["V2-40"]["scaffold_status"] == "inactive_channel"

    # 4. Overwrite guard: refusing without --force, succeeding with --force
    rc_exists = cli.main(
        ["bench-personal-scaffold-v2", "--data-dir", str(hub_dir), "--out", str(out_file)]
    )
    assert rc_exists == 1
    capsys.readouterr()

    rc_force = cli.main(
        [
            "bench-personal-scaffold-v2",
            "--data-dir",
            str(hub_dir),
            "--out",
            str(out_file),
            "--force",
        ]
    )
    assert rc_force == 0
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    capsys.readouterr()

    # 5. Sparse/empty HubStore and active-email HubStore both scaffold cleanly with 0o600 & 0 leaks
    empty_hub = tmp_path / "hub_empty"
    HubStore(empty_hub).close()
    empty_out = tmp_path / "empty_v2.json"
    empty_res = scaffold_personal_bench_v2(empty_hub, out_path=empty_out)
    assert stat.S_IMODE(empty_out.stat().st_mode) == 0o600
    assert empty_res["summary"]["total_slots"] == 40
    assert empty_res["summary"]["privacy_invariants"]["all_passed"] is True

    email_hub = tmp_path / "hub_with_email"
    _seed_multichannel_hub(email_hub, include_email=True)
    email_out = tmp_path / "email_v2.json"
    email_res = scaffold_personal_bench_v2(email_hub, out_path=email_out)
    assert email_res["summary"]["channel_coverage"]["optional_email_active"] is True
    email_draft = json.loads(email_out.read_text(encoding="utf-8"))
    email_slots = {c["id"]: c for c in email_draft["cases"]}
    assert email_slots["V2-39"]["scaffold_status"] == "draft_ready"
    assert email_slots["V2-40"]["scaffold_status"] == "draft_ready"

    # 6. CLI --help exposes new subcommand and flags cleanly
    with pytest.raises(SystemExit) as scaf_help:
        cli.main(["bench-personal-scaffold-v2", "--help"])
    assert scaf_help.value.code == 0
    scaf_help_out = capsys.readouterr().out
    assert "--data-dir" in scaf_help_out
    assert "--out" in scaf_help_out
    assert "--force" in scaf_help_out

    with pytest.raises(SystemExit) as pers_help:
        cli.main(["bench-personal", "--help"])
    assert pers_help.value.code == 0
    pers_help_out = capsys.readouterr().out
    assert "--aggregate-only" in pers_help_out
    assert "--embed-model" in pers_help_out


# ---------------------------------------------------------------------------
# 6. Full Backward Compatibility with `personal_bench_v1` JSON
# ---------------------------------------------------------------------------
def test_full_backward_compatibility_with_personal_bench_v1_json(tmp_path: Path) -> None:
    """Classic v1 JSON (zero v2 optional fields) evaluates identically across pack, mcp, and both."""
    hub_dir = tmp_path / "hub_v1_compat"
    _seed_multichannel_hub(hub_dir)

    v1_path = tmp_path / "personal_bench_v1.json"
    v1_path.write_text(
        json.dumps(
            {
                "suite_name": "Legacy Personal Golden Set v1",
                "suite_version": "1.0.0",
                "cases": [
                    {
                        "id": "Q1",
                        "category": "project_recall",
                        "project": "nebula-core",
                        "channels": ["ai_chat"],
                        "query": "HybridWalEngine local durable storage",
                        "must_include_all": ["HybridWalEngine"],
                        "must_not_include": ["LegacyFileDumpStore", CANARY_LO_TOKEN],
                        "max_tokens": 1200,
                    },
                    {
                        "id": "Q2",
                        "category": "privacy_vault",
                        "channels": ["vault"],
                        "query": "Vault Safe Receipt vrec_nebula_profile",
                        "must_include_any": ["vrec_nebula_profile", "Vault"],
                        "must_not_include": [CANARY_SECRET, CANARY_LO_TOKEN],
                        "max_tokens": 1200,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rep_both = evaluate_personal_golden_set(hub_dir, bench_path=v1_path, surface="both")
    assert rep_both.suite_version == "1.0.0"
    assert rep_both.total_cases == 4
    assert rep_both.passed_cases == 4, [c.model_dump() for c in rep_both.cases if not c.passed]
    assert rep_both.overall_pass_rate == 1.0
    assert rep_both.gated_cases == 4
    assert rep_both.gated_passed_cases == 4
    assert rep_both.gated_pass_rate == 1.0
    assert rep_both.skipped_inactive_cases == 0
    assert rep_both.advisory_warmup_cases == 0
    assert rep_both.forbidden_source_hijack_count == 0
    assert rep_both.pii_leak_count == 0
    assert rep_both.stale_leak_count == 0
    assert rep_both.advisory_notices == []
    assert list(rep_both.by_tier.keys()) == ["core"]
    assert rep_both.by_tier["core"]["passed"] == 4
    assert rep_both.by_tier["core"]["gated"] is True
    assert rep_both.lexical_overlap_audit["checked_cases"] == 0
    assert personal_gate_failures(rep_both, min_pass_rate=1.0) == []


# ---------------------------------------------------------------------------
# 7. Wave 3J-1 Regressions: $HOME/.git Dotfiles Guard, Mechanical-Tool Index
#    Health Parity, and V2-37 Sensitive-Shareable Sampling Past Row 200
# ---------------------------------------------------------------------------
def _git_cmd(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def test_home_dotfiles_git_guard_allows_untracked_data_dir_and_blocks_tracked_or_project_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`$HOME/.git` dotfiles repo allows untracked app data_dir writes while hard-blocking tracked & project repos."""
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    # Initialize a real dotfiles Git repo at $HOME/.git with a tracked top-level dotfile
    _git_cmd(fake_home, "init", "-q")
    _git_cmd(fake_home, "config", "user.email", "dotfiles@example.com")
    _git_cmd(fake_home, "config", "user.name", "Dotfiles Owner")
    (fake_home / ".zshrc").write_text("export EDITOR=vim\n", encoding="utf-8")
    _git_cmd(fake_home, "add", ".zshrc")
    _git_cmd(fake_home, "commit", "-q", "-m", "init dotfiles")

    data_dir = fake_home / ".local" / "share" / "context-hub-v2"
    _seed_multichannel_hub(data_dir, include_email=False)
    default_out = default_personal_bench_v2_path(data_dir)

    # 1. Untracked + explicitly ignored inside $HOME/.local/share/context-hub-v2 -> ALLOWED (0o600)!
    (fake_home / ".gitignore").write_text(".local/share/\n", encoding="utf-8")
    assert fb._is_inside_git_repo(default_out, data_dir=data_dir) is False
    res_ignored = scaffold_personal_bench_v2(data_dir)
    assert Path(res_ignored["output_path"]).resolve() == default_out.resolve()
    assert default_out.is_file()
    assert stat.S_IMODE(default_out.stat().st_mode) == 0o600

    # 2. Untracked & outside tracked subtrees even WITHOUT .gitignore -> ALLOWED (0o600)!
    (fake_home / ".gitignore").unlink()
    assert fb._is_inside_git_repo(default_out, data_dir=data_dir) is False
    res_unignored = scaffold_personal_bench_v2(data_dir, overwrite=True)
    assert res_unignored["summary"]["written"] is True
    assert stat.S_IMODE(default_out.stat().st_mode) == 0o600

    # 2b. Standard macOS ~/Library/Application Support/... untracked path -> ALLOWED!
    lib_target = fake_home / "Library" / "Application Support" / "RawMemory" / "personal_bench_v2.json"
    assert fb._is_inside_git_repo(lib_target) is False

    # 3. Target explicitly tracked in $HOME/.git -> HARD REFUSED (even when also in .gitignore)!
    (fake_home / ".gitignore").write_text(".local/share/\n", encoding="utf-8")
    _git_cmd(fake_home, "add", "-f", ".local/share/context-hub-v2/eval/personal_bench_v2.json")
    assert fb._is_inside_git_repo(default_out, data_dir=data_dir) is True
    with pytest.raises(ValueError, match="Git repository"):
        scaffold_personal_bench_v2(data_dir, overwrite=True)
    _git_cmd(fake_home, "rm", "--cached", "-q", ".local/share/context-hub-v2/eval/personal_bench_v2.json")

    # 4. Unignored target inside a data_dir that contains tracked files -> HARD REFUSED!
    (fake_home / ".gitignore").unlink()
    tracked_sib = data_dir / "eval" / "tracked_note.txt"
    tracked_sib.write_text("tracked\n", encoding="utf-8")
    _git_cmd(fake_home, "add", ".local/share/context-hub-v2/eval/tracked_note.txt")
    assert fb._is_inside_git_repo(default_out, data_dir=data_dir) is True
    _git_cmd(fake_home, "rm", "--cached", "-q", ".local/share/context-hub-v2/eval/tracked_note.txt")
    tracked_sib.unlink()

    # 4b. Custom data_dir nested inside a tracked top-level $HOME folder -> HARD REFUSED!
    tracked_top = fake_home / "tracked_dotfiles"
    tracked_top.mkdir(parents=True)
    (tracked_top / "config.ini").write_text("[ok]\n", encoding="utf-8")
    _git_cmd(fake_home, "add", "tracked_dotfiles/config.ini")
    custom_hub_in_tracked = tracked_top / "subhub"
    assert (
        fb._is_inside_git_repo(
            custom_hub_in_tracked / "eval" / "personal_bench_v2.json",
            data_dir=custom_hub_in_tracked,
        )
        is True
    )
    _git_cmd(fake_home, "rm", "--cached", "-q", "tracked_dotfiles/config.ini")

    # 5. Targets directly under $HOME, outside data_dir, or inside .git/ -> HARD REFUSED!
    assert fb._is_inside_git_repo(fake_home / "personal_bench_v2.json", data_dir=data_dir) is True
    assert (
        fb._is_inside_git_repo(fake_home / "Documents" / "personal_bench_v2.json", data_dir=data_dir)
        is True
    )
    assert fb._is_inside_git_repo(fake_home / ".git" / "personal_bench_v2.json", data_dir=data_dir) is True

    # 5b. Symlink inside data_dir/eval pointing directly under $HOME -> HARD REFUSED!
    sym_target = data_dir / "eval" / "escape_link.json"
    sym_target.symlink_to(fake_home / "escaped_bench.json")
    assert fb._is_inside_git_repo(sym_target, data_dir=data_dir) is True
    sym_target.unlink()

    # 6. Project repo or git worktree under $HOME -> ALWAYS REFUSED (even if untracked/gitignored)!
    proj_repo = fake_home / "code" / "project_repo"
    proj_repo.mkdir(parents=True)
    _git_cmd(proj_repo, "init", "-q")
    (proj_repo / ".gitignore").write_text("*\n", encoding="utf-8")
    assert fb._is_inside_git_repo(proj_repo / "eval" / "personal_bench_v2.json", data_dir=proj_repo) is True

    wt_repo = fake_home / ".worktrees" / "w3j-test"
    wt_repo.mkdir(parents=True)
    (wt_repo / ".git").write_text("gitdir: /tmp/fake-gitdir\n", encoding="utf-8")
    assert fb._is_inside_git_repo(wt_repo / "personal_bench_v2.json", data_dir=wt_repo) is True

    # Nested .git directly inside data_dir -> ALWAYS REFUSED!
    nested_data_dir = fake_home / ".local" / "share" / "nested-git-hub"
    (nested_data_dir / ".git").mkdir(parents=True)
    assert (
        fb._is_inside_git_repo(
            nested_data_dir / "eval" / "personal_bench_v2.json", data_dir=nested_data_dir
        )
        is True
    )

    # 7. Graceful fallback when `git` binary is unavailable:
    #    allowed inside $HOME app-data dir, still fail-closed outside data_dir and in project repos!
    monkeypatch.setattr(fb, "_git_run_safe", lambda *args, **kwargs: None)
    assert fb._is_inside_git_repo(default_out, data_dir=data_dir) is False
    assert fb._is_inside_git_repo(fake_home / "personal_bench_v2.json", data_dir=data_dir) is True
    assert (
        fb._is_inside_git_repo(fake_home / "Documents" / "personal_bench_v2.json", data_dir=data_dir)
        is True
    )
    assert fb._is_inside_git_repo(proj_repo / "eval" / "personal_bench_v2.json", data_dir=proj_repo) is True


def test_index_health_audit_excludes_mechanical_ai_tools_matching_store_parity(
    tmp_path: Path,
) -> None:
    """`_query_semantic_index_health` excludes mechanical AI tool traces, matching Wave 3H `store.py`."""
    hub_dir = tmp_path / "hub_mech_parity"
    store = HubStore(hub_dir)
    now = now_ms()
    try:
        # 4 real non-tool shareable raw events (including prose ai_chat mentioning tools)
        real_events = [
            _mk_event(
                "ev_real_chat_1",
                source="ai_chat",
                kind="chat_turn",
                title="Architecture review",
                text="We discussed how tool_call filtering keeps semantic coverage denominators honest.",
                t_start=now - 50_000,
            ),
            _mk_event(
                "ev_real_chat_2",
                source="ai_chat",
                kind="chat_turn",
                title="Storage tradeoff",
                text="SQLite WAL mode with bounded read snapshots keeps p95 recall latency sub-second.",
                t_start=now - 45_000,
            ),
            _mk_event(
                "ev_real_obs_1",
                source="notes.obsidian",
                kind="note",
                title="Obsidian design note",
                text="Wave 3H tool signal exclusion parity note for Personal Golden Set v2.",
                t_start=now - 40_000,
            ),
            _mk_event(
                "ev_real_gh_1",
                source="dev.github",
                kind="pull_request",
                title="PR #118",
                text="Shipped Wave 3H tool_signal isolation across FTS and semantic indexing.",
                t_start=now - 35_000,
            ),
        ]
        for ev in real_events:
            store.ingest_event(ev, write_l0=False, sync_md=False)

        # 6 mechanical AI tool trace rows covering prefix, kind, suffix, and curation_tier branches
        mech_events = [
            _mk_event(
                "ev_mech_call_1",
                source="ai_chat",
                kind="chat_turn",
                title="tool",
                text="[tool_call: bash] uv run pytest -q",
                t_start=now - 30_000,
            ),
            _mk_event(
                "ev_mech_res_1",
                source="ai_chat",
                kind="chat_turn",
                title="tool",
                text="  [tool_result: bash] exit=0 passed",
                t_start=now - 29_000,
            ),
            _mk_event(
                "ev_mech_res_2",
                source="ai_chat",
                kind="chat_turn",
                title="tool",
                text="[tool_result (ok)] output payload",
                t_start=now - 28_000,
            ),
            _mk_event(
                "ev_mech_kind_call",
                source="ai_chat",
                kind="tool_call",
                title="tool",
                text="exec_command ls -la",
                t_start=now - 27_000,
            ),
            _mk_event(
                "ev_mech_kind_suffix",
                source="ai_chat",
                kind="mcp_tool_use",
                title="tool",
                text="read_file README.md",
                t_start=now - 26_000,
            ),
            _mk_event(
                "ev_mech_tier_tag",
                source="ai_chat",
                kind="chat_turn",
                title="tool",
                text="tagged tool trace body",
                context={"curation_tier": "tool_trace"},
                t_start=now - 25_000,
            ),
        ]
        for ev in mech_events:
            store.ingest_event(ev, write_l0=False, sync_md=False)
        with store._tx(True) as conn:
            conn.execute(
                "UPDATE raw_events SET curation_tier = 'tool_trace' WHERE id = 'ev_mech_tier_tag'"
            )

        # Vault redacted row (excluded from raw semantic denominator)
        store.ingest_event(
            RawEventIn(
                id="ev_mech_vault_1",
                source="vault",
                kind="vault_receipt",
                actor="system",
                t_start=now - 20_000,
                content={"title": "Vault Receipt", "text": "vrec_mech_test"},
                context={"vault_record_id": "vrec_mech_test", "vault_kind": "person_profile"},
                provenance={"connector": "vault-for-agent", "source_id": "receipt:vrec_mech_test:v1:a0"},
                privacy={"tier": "redacted"},
            ),
            write_l0=False,
            sync_md=False,
        )

        # Insert 2 active-model vectors on REAL rows + 2 unpurged active-model vectors on MECHANICAL tool rows!
        _insert_sem_vector(store, item_kind="raw", item_id="ev_real_chat_1", model=MULTILINGUAL_EMBED_MODEL)
        _insert_sem_vector(store, item_kind="raw", item_id="ev_real_obs_1", model=MULTILINGUAL_EMBED_MODEL)
        _insert_sem_vector(store, item_kind="raw", item_id="ev_mech_call_1", model=MULTILINGUAL_EMBED_MODEL)
        _insert_sem_vector(store, item_kind="raw", item_id="ev_mech_kind_call", model=MULTILINGUAL_EMBED_MODEL)

        with store._tx(False) as conn:
            # Ground-truth eligible raw denominator directly from HubStore Wave 3H scope SQL
            raw_scope_sql = store._semantic_raw_scope_sql(conn, "r", at_ms=now, agent=True)
            store_eligible_raw = int(
                conn.execute(f"SELECT COUNT(*) FROM raw_events r WHERE {raw_scope_sql}").fetchone()[0]
            )
            _, vis_ch, _ = fb._query_visible_channels(conn)
            idx_vis = fb._query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL, visible_channels=vis_ch
            )
            idx_standalone = fb._query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL
            )
    finally:
        store.close()

    assert store_eligible_raw == 4
    assert idx_vis == idx_standalone
    assert idx_vis["active_shareable_events"] == 10  # 4 real + 6 mechanical L0 shareable
    assert idx_vis["mechanical_tool_raw_events"] == 6
    assert idx_vis["mechanical_tool_raw_events_estimated"] is False
    assert idx_vis["active_eligible_raw_events"] == store_eligible_raw == 4
    assert idx_vis["by_kind"]["raw"] == {
        "active_vectors": 2,
        "total_eligible": 4,
        "coverage_ratio": 0.5,
    }
    assert idx_vis["semantic_active_raw_vectors_count"] == 2
    assert idx_vis["semantic_active_coverage_by_kind"]["raw"] == 0.5
    assert idx_vis["semantic_active_coverage_ratio"] == 0.5
    assert idx_vis["semantic_coverage_ratio"] == 0.5

    # End-to-end report + zero-PII personal_aggregate preserve by_kind["raw"].total_eligible == 4
    bench_path = _write_suite(
        tmp_path / "bench_mech.json",
        [
            {
                "id": "V2-MECH-1",
                "category": "core_ai_chat",
                "eval_tier": "core",
                "project": "nebula-core",
                "query": "SQLite WAL mode bounded read snapshots",
                "must_include_all": ["SQLite WAL"],
                "max_tokens": 1200,
            }
        ],
    )
    rep = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")
    assert rep.index_health_audit["by_kind"]["raw"]["total_eligible"] == 4
    assert rep.index_health_audit["semantic_active_coverage_by_kind"]["raw"] == 0.5
    agg = personal_aggregate(rep)
    assert agg["index_health_audit"]["active_eligible_raw_events"] == 4
    assert agg["index_health_audit"]["mechanical_tool_raw_events"] == 6
    assert agg["index_health_audit"]["by_kind"]["raw"] == {
        "active_vectors": 2,
        "total_eligible": 4,
        "coverage_ratio": 0.5,
    }


def test_v2_37_scaffold_samples_outbound_sensitive_past_row_200_and_fallback_fast(
    tmp_path: Path,
) -> None:
    """`V2-37` finds outbound-sensitive shareable rows past row 200 (skipping mechanical tool traces) fast."""
    hub_dir = tmp_path / "hub_v2_37_deep"
    store = HubStore(hub_dir)
    now = now_ms()
    try:
        # Target outbound-sensitive shareable row buried behind 260 newer clean + mechanical rows
        store.ingest_event(
            _mk_event(
                "ev_v2_37_target",
                source="notes.obsidian",
                kind="note",
                title="Partner escalation record",
                text=f"Escalation contact email {CANARY_EMAIL} phone {CANARY_PHONE} for NebulaOps.",
                t_start=now - 10_000_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        # Mechanical tool trace newer than row 200 that contains an email — MUST be skipped for V2-37!
        store.ingest_event(
            _mk_event(
                "ev_v2_37_mech_decoy",
                source="ai_chat",
                kind="chat_turn",
                title="tool",
                text=f"[tool_result: bash] git log author={CANARY_EMAIL}",
                t_start=now - 500,
            ),
            write_l0=False,
            sync_md=False,
        )
        # 260 newer clean shareable rows so ev_v2_37_target sits beyond old LIMIT 200
        with store.batch_write():
            for i in range(260):
                store.ingest_event(
                    _mk_event(
                        f"ev_clean_recent_{i:03d}",
                        source="window" if i % 2 == 0 else "ai_chat",
                        kind="window_activity" if i % 2 == 0 else "chat_turn",
                        title=f"Clean workspace turn {i}",
                        text=f"Routine non-sensitive workspace activity number {i} for NebulaCore.",
                        t_start=now - 260_000 + i * 1000,
                    ),
                    write_l0=False,
                    sync_md=False,
                )
    finally:
        store.close()

    out_path = tmp_path / "personal_bench_v2_deep.json"
    t0 = time.monotonic()
    res = scaffold_personal_bench_v2(hub_dir, out_path=out_path)
    elapsed_s = time.monotonic() - t0
    assert elapsed_s < 5.0, f"V2-37 scaffold took too long: {elapsed_s:.2f}s"
    assert res["summary"]["privacy_invariants"]["all_passed"] is True

    draft_text = out_path.read_text(encoding="utf-8")
    assert CANARY_EMAIL not in draft_text
    assert CANARY_PHONE not in draft_text
    draft = json.loads(draft_text)
    slots = {c["id"]: c for c in draft["cases"]}
    assert slots["V2-37"]["scaffold_status"] == "draft_ready"
    assert slots["V2-37"]["evidence_ids"] == ["ev_v2_37_target"]
    assert slots["V2-37"]["anchor_meta"]["source"] == "notes.obsidian"
    assert slots["V2-37"]["anchor_meta"]["has_outbound_sensitive"] is True

    # Also prove bounded per-channel fallback finds `ev_v2_37_target` even when Pass 1 (`recent_limit`)
    # is completely saturated by newer clean rows from other channels!
    ro = HubStore(hub_dir, read_only=True)
    try:
        with ro._tx(False) as conn:
            _, vis_ch, _ = fb._query_visible_channels(conn)
            hit_id, hit_meta = fb._sample_outbound_sensitive_shareable(
                conn,
                visible_channels=vis_ch,
                recent_limit=25,
                per_channel_limit=300,
            )
    finally:
        ro.close()
    assert hit_id == "ev_v2_37_target"
    assert hit_meta is not None and hit_meta["has_outbound_sensitive"] is True


def test_mechanical_tool_count_exact_and_systematic_stride_paths_plus_covering_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify both exact (`<= exact_limit`) and deterministic systematic-stride (`> exact_limit`) paths + covering index plan."""
    hub_dir = tmp_path / "hub_mech_stride"
    store = HubStore(hub_dir)
    now = now_ms()
    try:
        # 480 shareable ai_chat rows (360 mechanical tool traces + 120 prose turns = exact 75% tool ratio)
        # plus 20 non-ai_chat shareable rows -> 500 total shareable, 140 true eligible raw events.
        with store.batch_write():
            for i in range(480):
                is_tool = (i % 4) != 0
                store.ingest_event(
                    _mk_event(
                        f"ev_stride_ai_{i:04d}",
                        source="ai_chat",
                        kind="chat_turn",
                        title="tool" if is_tool else f"Prose discussion {i}",
                        text=(
                            f"[tool_call: bash] echo step_{i}"
                            if is_tool
                            else f"Design discussion about stride sampling stability number {i}."
                        ),
                        t_start=now - (500 - i) * 1000,
                    ),
                    write_l0=False,
                    sync_md=False,
                )
            for j in range(20):
                store.ingest_event(
                    _mk_event(
                        f"ev_stride_obs_{j:02d}",
                        source="notes.obsidian",
                        kind="note",
                        title=f"Obsidian note {j}",
                        text=f"Obsidian architecture note {j} for stride denominator check.",
                        t_start=now - (600 - j) * 1000,
                    ),
                    write_l0=False,
                    sync_md=False,
                )
        with store._tx(True) as conn:
            conn.execute("ANALYZE")

        with store._tx(False) as conn:
            # 1. Exact path (`480 <= 10_000`) -> exact 360, estimated=False
            exact_cnt, exact_est = fb._count_mechanical_ai_tool_shareable_events(
                conn, ai_chat_shareable=480, _exact_limit=10_000
            )
            assert exact_cnt == 360
            assert exact_est is False

            # 2. Systematic-stride path (`480 > 100`, sample_target=420 -> >400 chunk boundary exercised!)
            stride_cnt_1, stride_est_1 = fb._count_mechanical_ai_tool_shareable_events(
                conn, ai_chat_shareable=480, _exact_limit=100, _sample_target=420
            )
            stride_cnt_2, stride_est_2 = fb._count_mechanical_ai_tool_shareable_events(
                conn, ai_chat_shareable=480, _exact_limit=100, _sample_target=420
            )
            assert stride_est_1 is True
            assert (stride_cnt_1, stride_est_1) == (stride_cnt_2, stride_est_2)
            assert 0 <= stride_cnt_1 <= 480
            assert abs(stride_cnt_1 - 360) <= 5

            # 2b. Coarser stride (`sample_target=65` -> stride=7, coprime to period 4) remains deterministic and accurate
            coarse_cnt, coarse_est = fb._count_mechanical_ai_tool_shareable_events(
                conn, ai_chat_shareable=480, _exact_limit=100, _sample_target=65
            )
            assert coarse_est is True
            assert abs(coarse_cnt - 360) <= 20

            # 3. End-to-end `_query_semantic_index_health` parity (`visible_channels` vs standalone)
            _, vis_ch, _ = fb._query_visible_channels(conn)
            monkeypatch.setattr(fb, "_MECHANICAL_TOOL_EXACT_COUNT_LIMIT", 100)
            idx_vis = fb._query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL, visible_channels=vis_ch
            )
            idx_standalone = fb._query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL
            )
            assert idx_vis == idx_standalone
            assert idx_vis["mechanical_tool_raw_events_estimated"] is True
            assert idx_vis["active_shareable_events"] == 500
            assert (
                idx_vis["active_eligible_raw_events"]
                == idx_vis["by_kind"]["raw"]["total_eligible"]
                == 500 - idx_vis["mechanical_tool_raw_events"]
            )

            # 4. EXPLAIN QUERY PLAN proof (post-ANALYZE): covering index walk + PK rowid chunk lookup
            stride_plan = " | ".join(
                str(r["detail"])
                for r in conn.execute(
                    """EXPLAIN QUERY PLAN
                       SELECT rowid
                       FROM raw_events
                       WHERE deleted = 0
                         AND source = 'ai_chat'
                         AND privacy_tier = 'shareable'"""
                ).fetchall()
            )
            assert "COVERING INDEX idx_raw_active_source_health" in stride_plan
            assert "TEMP B-TREE" not in stride_plan.upper()

            mech_r = fb.mechanical_ai_tool_sql("r")
            chunk_plan = " | ".join(
                str(r["detail"])
                for r in conn.execute(
                    f"""EXPLAIN QUERY PLAN
                        SELECT COUNT(*)
                        FROM raw_events r
                        WHERE r.rowid IN (1, 2, 3)
                          AND {mech_r}"""
                ).fetchall()
            )
            assert "INTEGER PRIMARY KEY" in chunk_plan.upper()
    finally:
        store.close()
