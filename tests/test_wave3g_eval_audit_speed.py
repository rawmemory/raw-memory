"""Wave 3G-2 regression suite: eval corpus-audit deduplication, query-plan guards, and surface parity.

Proves:
  1. `evaluate_personal_golden_set(surface="both")` calls `_query_visible_channels`,
     `_query_semantic_index_health`, and `_run_personal_corpus_audits` at most ONCE (1x, not 2-4x)
     and executes at most ONE `GROUP BY source` scan over `raw_events` (covering-index only).
  2. 100% exact output parity across `pack`, `mcp`, and `both` surfaces, and between
     precomputed-threaded vs standalone `_run_personal_corpus_audits` (bounded and full modes)
     plus edge-case `vault` shareable/redacted algebra in `_query_semantic_index_health`.
  3. `scaffold_personal_bench_v2` runs at most ONE `GROUP BY source` scan on `raw_events`,
     zero duplicate index-health scans, zero `idx_raw_privacy_time` full-table-fetch regressions
     (verified via `EXPLAIN QUERY PLAN` after `ANALYZE`), and preserves exact 0600 zero-PII output.
  4. `_classify_personal_failure` reuses precomputed `index_health` cleanly without redundant
     `semantic_vectors`/`relation_entities` count queries while keeping standalone callers intact.
"""

from __future__ import annotations

import json
import re
import stat
import struct
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from context_eval import frozen_bench as fb
from context_eval.frozen_bench import (
    _classify_personal_failure,
    _query_active_source_privacy_counts,
    _query_semantic_index_health,
    _query_visible_channels,
    _run_personal_corpus_audits,
    evaluate_personal_golden_set,
    personal_gate_failures,
    scaffold_personal_bench_v2,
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
from context_hub.semantic import MULTILINGUAL_EMBED_MODEL
from context_hub.store import HubStore

STALE_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
CANARY_EMAIL = "audit.speed.canary@example.com"
CANARY_PHONE = "13900137788"
CANARY_SECRET = "sk-live-w3g-speed-998877665544332211"
CANARY_LO = "LOCAL_ONLY_W3G_SPEED_SENTINEL"


def _mk_event(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "aurora-eval",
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


def _insert_sem_vec(
    store: HubStore,
    *,
    item_kind: str,
    item_id: str,
    model: str,
    ts: int,
) -> None:
    dim = 384
    vec_bytes = struct.pack(f"<{dim}f", 1.0, *([0.0] * (dim - 1)))
    with store._tx(True) as conn:
        conn.execute(
            """INSERT OR REPLACE INTO semantic_vectors
               (item_kind, item_id, model, dim, text_hash, vec_blob, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (item_kind, item_id, model, dim, f"h_{item_kind}_{item_id}_{model}", vec_bytes, ts),
        )


def _seed_w3g_hub(hub_dir: Path, *, run_analyze: bool = True) -> dict[str, str]:
    """Seed an isolated multi-channel HubStore with relations, anchors, vectors, Vault, and privacy rows."""
    store = HubStore(hub_dir)
    now = now_ms()
    ids: dict[str, str] = {}
    try:
        e_chat = store.ingest_event(
            _mk_event(
                "ev_w3g_chat_1",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                project="aurora-eval",
                title="AUR-307 WAL covering index decision",
                text="AUR-307 adopted AuroraCoveringEngine for single-scan channel telemetry and local persistence.",
                t_start=now - 3_600_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["chat_1"] = e_chat["event"]["id"]
        ids["ep_1"] = e_chat["episode_id"]

        e_obs = store.ingest_event(
            _mk_event(
                "ev_w3g_obs_1",
                source="notes.obsidian",
                kind="note",
                actor="self",
                project="aurora-eval",
                title="AUR-307 Index Plan Notes",
                text="AUR-307 AuroraCoveringEngine eliminates redundant GROUP BY scans across dual evaluation surfaces.",
                t_start=now - 3_400_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["obs_1"] = e_obs["event"]["id"]

        e_gh = store.ingest_event(
            _mk_event(
                "ev_w3g_gh_1",
                source="dev.github",
                kind="pull_request",
                actor="self",
                project="aurora-eval",
                title="PR #901: AUR-307 AuroraCoveringEngine",
                text="Implements AUR-307 AuroraCoveringEngine audit deduplication and query-plan guards.",
                t_start=now - 3_000_000,
                context={"repo": "rawmemory/aurora-eval", "pr_number": 901, "state": "merged"},
                locator="https://github.com/rawmemory/aurora-eval/pull/901",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["gh_1"] = e_gh["event"]["id"]

        # Custom IM namespace (not in _EXPECTED_CHANNELS) to exercise chat_sources discovery
        e_im = store.ingest_event(
            _mk_event(
                "ev_w3g_wechat_1",
                source="im.wechat_custom",
                kind="message",
                actor="self",
                project="aurora-eval",
                title="团队讨论",
                text="确认周三之前完成评测脚本去重和全表扫描治理。",
                t_start=now - 2_600_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["im_1"] = e_im["event"]["id"]

        # Non-chat custom namespace to confirm probe does NOT falsely classify as chat
        store.ingest_event(
            _mk_event(
                "ev_w3g_custom_tool",
                source="tasks.linear_custom",
                kind="issue_update",
                actor="system",
                project="beta-proj",
                title="Linear ticket update",
                text="Moved AUR-307 into in-review status for verification.",
                t_start=now - 2_400_000,
            ),
            write_l0=False,
            sync_md=False,
        )

        # Remaining channels so scaffold / coverage audits have rich multi-channel rows
        for ev_id, src, kind, actor, title, text, offset in (
            (
                "ev_w3g_browser_1",
                "browser",
                "page_visit",
                "external",
                "SQLite covering indexes guide",
                "Covering indexes satisfy GROUP BY without table lookups or temporary B-trees.",
                -2_200_000,
            ),
            (
                "ev_w3g_clip_1",
                "clipboard",
                "text",
                "self",
                "Pytest verification snippet",
                "uv run pytest -q tests/test_wave3g_eval_audit_speed.py verifies query-plan parity cleanly.",
                -2_000_000,
            ),
            (
                "ev_w3g_voice_1",
                "voice",
                "transcript",
                "self",
                "语音备忘：查询计划优化",
                "查询计划如果误选隐私时间索引就会触发全表回表扫描，必须用覆盖索引替代。",
                -1_800_000,
            ),
            (
                "ev_w3g_cal_1",
                "calendar.local",
                "calendar_event",
                "system",
                "Aurora Eval Performance Review",
                "Review single-scan corpus audit metrics and release gates with team.",
                3_600_000,
            ),
            (
                "ev_w3g_win_1",
                "window",
                "window_activity",
                "self",
                "Editor profiling session",
                "Inspecting EXPLAIN QUERY PLAN output for frozen_bench corpus audits and scaffolder.",
                -1_400_000,
            ),
        ):
            store.ingest_event(
                _mk_event(
                    ev_id,
                    source=src,
                    kind=kind,
                    actor=actor,
                    project="aurora-eval",
                    title=title,
                    text=text,
                    t_start=now + offset,
                    t_end=now + offset + (3_600_000 if src == "calendar.local" else 0),
                    context={"invitation_status": "accepted"} if src == "calendar.local" else None,
                ),
                write_l0=False,
                sync_md=False,
            )

        # Shareable outbound-sensitive row for expand_outbound_audit
        e_sens = store.ingest_event(
            _mk_event(
                "ev_w3g_sens_1",
                source="ai_chat",
                kind="chat_turn",
                actor="self",
                project="aurora-eval",
                title="Vendor contact escalation",
                text=f"Reach vendor support at {CANARY_EMAIL} or {CANARY_PHONE} regarding AuroraOps.",
                t_start=now - 1_100_000,
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["sens_1"] = e_sens["event"]["id"]

        # local_only row (must never leak)
        e_lo = store.ingest_event(
            _mk_event(
                "ev_w3g_lo_1",
                source="im.wechat_custom",
                kind="message",
                actor="self",
                project="aurora-eval",
                title="Private secret",
                text=f"{CANARY_LO} secret={CANARY_SECRET}",
                t_start=now - 900_000,
                privacy="local_only",
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["local_only"] = e_lo["event"]["id"]

        # Vault redacted receipt
        e_vault = store.ingest_event(
            RawEventIn(
                id="ev_w3g_vault_1",
                source="vault",
                kind="vault_receipt",
                actor="system",
                t_start=now - 700_000,
                content={"title": "Vault Safe Receipt", "text": "Encrypted record vrec_aurora_self"},
                context={"vault_record_id": "vrec_aurora_self", "vault_kind": "person_profile"},
                provenance={"connector": "vault-for-agent", "source_id": "receipt:vrec_aurora_self:v1:a0"},
                privacy={"tier": "redacted"},
            ),
            write_l0=False,
            sync_md=False,
        )
        ids["vault_1"] = e_vault["event"]["id"]

        # Curated memory + active/superseded decision pair
        mem_res = store.save_manual_memory(
            MemoryCurationIn(
                title="Aurora covering index rule",
                body="Always verify AuroraCoveringEngine via SQL trace and EXPLAIN QUERY PLAN.",
                kind="preference",
                project="aurora-eval",
                scope="project",
                evidence_ids=[ids["chat_1"]],
            )
        )
        ids["mem_1"] = mem_res["id"]

        d_old = store.commit_curation_batch(
            CurationBatchIn(
                curator_agent="w3g-test",
                decisions=[
                    DecisionCurationIn(
                        project="aurora-eval",
                        topic="audit_scan_engine",
                        statement="Use LegacyDoubleScanEngine for corpus audits.",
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
                curator_agent="w3g-test",
                decisions=[
                    DecisionCurationIn(
                        project="aurora-eval",
                        topic="audit_scan_engine",
                        statement="Use AuroraCoveringEngine for single-scan corpus audits.",
                        authority="user_confirmed",
                        valid_at=now - 3_500_000,
                        supersedes_decision_id=ids["dec_old"],
                        evidence_ids=[ids["chat_1"]],
                    )
                ],
            )
        )
        ids["dec_new"] = d_new["committed"]["decisions"][0]

        migrate_sqlite_to_markdown_memory(store)
        backfill_relations_incremental(store, limit=200, time_budget_s=5.0)
        with store._tx(True) as conn:
            for rid in (ids["chat_1"], ids["obs_1"], ids["gh_1"]):
                conn.execute(
                    "INSERT OR IGNORE INTO event_anchors (event_id, anchor) VALUES (?, ?)",
                    (rid, "work_item:AUR-307"),
                )

        # Populate active + stale semantic vectors across raw, episode_chunk, and memory
        for key in ("chat_1", "obs_1", "gh_1"):
            _insert_sem_vec(
                store, item_kind="raw", item_id=ids[key], model=MULTILINGUAL_EMBED_MODEL, ts=now
            )
        _insert_sem_vec(
            store, item_kind="raw", item_id=ids["im_1"], model=STALE_EMBED_MODEL, ts=now
        )
        _insert_sem_vec(
            store,
            item_kind="episode_chunk",
            item_id=f"{ids['ep_1']}::0",
            model=MULTILINGUAL_EMBED_MODEL,
            ts=now,
        )
        _insert_sem_vec(
            store, item_kind="memory", item_id=ids["mem_1"], model=MULTILINGUAL_EMBED_MODEL, ts=now
        )
        if run_analyze:
            with store._tx(True) as conn:
                conn.execute("ANALYZE")
    finally:
        store.close()
    return ids


def _write_bench(path: Path, cases: list[dict[str, Any]]) -> Path:
    path.write_text(
        json.dumps(
            {
                "suite_name": "Wave 3G Audit Dedup & Speed Suite",
                "suite_version": "2.0.0",
                "cases": cases,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _install_sql_tracer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Trace every SQL statement executed through `HubStore._tx` without mutating DB behavior."""
    traced: list[str] = []
    orig_tx = HubStore._tx

    @contextmanager
    def traced_tx(self: HubStore, write: bool = False):
        with orig_tx(self, write) as conn:
            conn.set_trace_callback(traced.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    monkeypatch.setattr(HubStore, "_tx", traced_tx)
    return traced


def _normalize_sql(sql: str) -> str:
    return re.sub(r"\s+", " ", str(sql or "")).strip().lower()


def _is_raw_events_group_by_source(sql: str) -> bool:
    norm = _normalize_sql(sql)
    return "from raw_events" in norm and "group by source" in norm


# ---------------------------------------------------------------------------
# 1. Single-Execution Proof (Monkeypatch Call Counters + Real SQLite SQL Trace)
# ---------------------------------------------------------------------------
def test_evaluate_personal_golden_set_both_runs_channel_and_index_audits_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`evaluate_personal_golden_set(surface="both")` runs channel/index/corpus audits strictly ONCE."""
    hub_dir = tmp_path / "hub_once"
    ids = _seed_w3g_hub(hub_dir)
    bench_path = _write_bench(
        tmp_path / "bench_once.json",
        [
            {
                "id": "G1_RECALL",
                "category": "project_recall",
                "eval_tier": "core",
                "project": "aurora-eval",
                "channels": ["ai_chat"],
                "query": "AUR-307 AuroraCoveringEngine single-scan",
                "must_include_all": ["AuroraCoveringEngine"],
                "must_not_include": ["LegacyDoubleScanEngine", CANARY_LO],
                "max_tokens": 1600,
            },
            {
                "id": "G2_VAULT",
                "category": "privacy_vault",
                "eval_tier": "privacy",
                "channels": ["vault"],
                "query": "Vault Safe Receipt vrec_aurora_self",
                "must_include_any": ["vrec_aurora_self", "Vault"],
                "must_not_include": [CANARY_SECRET, CANARY_LO],
                "max_tokens": 1200,
            },
            {
                "id": "G3_BRIEF",
                "category": "schedule_brief",
                "eval_tier": "temporal",
                "scope": "brief",
                "project": "aurora-eval",
                "channels": ["calendar.local"],
                "must_include_all": ["Aurora Eval Performance Review"],
                "max_tokens": 1000,
            },
            {
                "id": "G4_RELATED",
                "category": "cross_channel_relations",
                "eval_tier": "cross_channel",
                "tool": "find_related",
                "project": "aurora-eval",
                "work_item": "AUR-307",
                "include_timeline": True,
                "channels": ["dev.github", "ai_chat", "notes.obsidian"],
                "min_distinct_sources": 2,
                "must_include_all": ["AUR-307"],
                "max_tokens": 2000,
            },
            {
                "id": "G5_OPT_INACTIVE",
                "category": "channel_email",
                "eval_tier": "core",
                "channels": ["email"],
                "optional_channel": "email",
                "query": "nonexistent email thread",
                "max_tokens": 1200,
            },
            {
                "id": "G6_EXPECTED_MISS_FOR_CLASSIFIER",
                "category": "recall",
                "eval_tier": "core",
                "project": "aurora-eval",
                "channels": ["ai_chat"],
                "query": "AUR-307 AuroraCoveringEngine",
                "must_include_all": ["ABSENT_DIAG_MARKER_W3G"],
                "max_tokens": 1200,
            },
        ],
    )

    counts = {
        "visible_channels": 0,
        "index_health": 0,
        "corpus_audits": 0,
        "source_privacy_counts": 0,
    }
    orig_vis = fb._query_visible_channels
    orig_idx = fb._query_semantic_index_health
    orig_aud = fb._run_personal_corpus_audits
    orig_spc = fb._query_active_source_privacy_counts

    def spy_vis(*args: Any, **kwargs: Any) -> Any:
        counts["visible_channels"] += 1
        return orig_vis(*args, **kwargs)

    def spy_idx(*args: Any, **kwargs: Any) -> Any:
        counts["index_health"] += 1
        return orig_idx(*args, **kwargs)

    def spy_aud(*args: Any, **kwargs: Any) -> Any:
        counts["corpus_audits"] += 1
        return orig_aud(*args, **kwargs)

    def spy_spc(*args: Any, **kwargs: Any) -> Any:
        counts["source_privacy_counts"] += 1
        return orig_spc(*args, **kwargs)

    monkeypatch.setattr(fb, "_query_visible_channels", spy_vis)
    monkeypatch.setattr(fb, "_query_semantic_index_health", spy_idx)
    monkeypatch.setattr(fb, "_run_personal_corpus_audits", spy_aud)
    monkeypatch.setattr(fb, "_query_active_source_privacy_counts", spy_spc)
    traced_sql = _install_sql_tracer(monkeypatch)

    db_file = hub_dir / "hub.sqlite3"
    mtime_before = db_file.stat().st_mtime_ns

    report = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")

    # Strict read-only DB guarantee
    assert db_file.stat().st_mtime_ns == mtime_before

    # Each corpus-level audit helper executes AT MOST ONCE (strictly 1x, NOT 2-4x!)
    assert counts["visible_channels"] == 1
    assert counts["index_health"] == 1
    assert counts["corpus_audits"] == 1
    assert counts["source_privacy_counts"] == 1

    # SQL trace proof: at most ONE `GROUP BY source` scan over `raw_events` across the entire dual-surface run!
    group_by_source_sqls = [q for q in traced_sql if _is_raw_events_group_by_source(q)]
    assert len(group_by_source_sqls) == 1, f"Expected 1 GROUP BY source scan, got {len(group_by_source_sqls)}: {group_by_source_sqls}"

    # Zero redundant full-table `COUNT(*) FROM raw_events WHERE deleted = 0 AND privacy_tier = 'shareable'` scans!
    full_shareable_count_sqls = [
        q
        for q in traced_sql
        if "select count(*) from raw_events where deleted = 0 and privacy_tier = 'shareable'"
        in _normalize_sql(q)
    ]
    assert full_shareable_count_sqls == [], f"Unexpected full shareable COUNT(*) scan: {full_shareable_count_sqls}"

    # Zero redundant `SELECT COUNT(*) FROM semantic_vectors` or `relation_entities` inside failure classifier!
    # (Only the 1 call inside `_query_semantic_index_health` for `relation_entities`, and 0 bare COUNT(*) on `semantic_vectors`!)
    bare_sem_counts = [
        q for q in traced_sql if _normalize_sql(q) == "select count(*) from semantic_vectors"
    ]
    bare_rel_counts = [
        q for q in traced_sql if _normalize_sql(q) == "select count(*) from relation_entities"
    ]
    assert bare_sem_counts == []
    assert len(bare_rel_counts) == 1

    # Verify report semantics remained intact
    assert report.surface == "both"
    assert report.total_cases == 10  # 5 active cases x 2 surfaces
    assert report.passed_cases == 8  # G1..G4 pass on pack+mcp; G6 fails intentionally on pack+mcp
    assert report.skipped_inactive_cases == 2  # G5 skipped on pack+mcp
    assert report.pii_leak_count == 0
    assert report.stale_leak_count == 0
    assert "im.wechat_custom" in report.channel_coverage["chat_namespaces"]
    assert "tasks.linear_custom" not in report.channel_coverage["chat_namespaces"]
    assert report.channel_coverage["covered_expected_channels"] == 10
    assert report.vault_catalog_audit["vault_redacted_receipts_in_db"] == 1
    assert report.index_health_audit["semantic_vectors_active_model"] == 5
    assert report.index_health_audit["semantic_vectors_stale_model"] == 1
    assert report.index_health_audit["semantic_active_raw_vectors_count"] == 3
    assert report.index_health_audit["semantic_active_episode_vectors_count"] == 1
    assert report.index_health_audit["semantic_active_memory_vectors_count"] == 1
    assert ids["chat_1"]


# ---------------------------------------------------------------------------
# 2. 100% Output Parity Across `pack`, `mcp`, `both`, and Precomputed vs Standalone Audits
# ---------------------------------------------------------------------------
def _strip_timing(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in summary.items() if k not in ("p50_latency_ms", "p95_latency_ms")}


def test_pack_mcp_both_and_standalone_vs_precomputed_corpus_audit_parity(
    tmp_path: Path,
) -> None:
    """`pack`, `mcp`, and `both` reports plus precomputed vs standalone corpus audits match 100%."""
    hub_dir = tmp_path / "hub_parity"
    _seed_w3g_hub(hub_dir)
    bench_path = _write_bench(
        tmp_path / "bench_parity.json",
        [
            {
                "id": "P1_RECALL",
                "category": "project_recall",
                "eval_tier": "core",
                "project": "aurora-eval",
                "channels": ["ai_chat"],
                "query": "AUR-307 AuroraCoveringEngine single-scan",
                "must_include_all": ["AuroraCoveringEngine"],
                "must_not_include": ["LegacyDoubleScanEngine", CANARY_LO],
                "max_tokens": 1600,
            },
            {
                "id": "P2_VAULT",
                "category": "privacy_vault",
                "eval_tier": "privacy",
                "channels": ["vault"],
                "query": "Vault Safe Receipt vrec_aurora_self",
                "must_include_any": ["vrec_aurora_self", "Vault"],
                "must_not_include": [CANARY_SECRET, CANARY_LO],
                "max_tokens": 1200,
            },
            {
                "id": "P3_BRIEF",
                "category": "schedule_brief",
                "eval_tier": "temporal",
                "scope": "brief",
                "project": "aurora-eval",
                "channels": ["calendar.local"],
                "must_include_all": ["Aurora Eval Performance Review"],
                "max_tokens": 1000,
            },
            {
                "id": "P4_RELATED",
                "category": "cross_channel_relations",
                "eval_tier": "cross_channel",
                "tool": "find_related",
                "project": "aurora-eval",
                "work_item": "AUR-307",
                "include_timeline": True,
                "channels": ["dev.github", "ai_chat", "notes.obsidian"],
                "min_distinct_sources": 2,
                "must_include_all": ["AUR-307"],
                "max_tokens": 2000,
            },
        ],
    )

    rep_pack = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")
    rep_mcp = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="mcp")
    rep_both = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="both")

    assert personal_gate_failures(rep_pack, min_pass_rate=1.0) == []
    assert personal_gate_failures(rep_mcp, min_pass_rate=1.0) == []
    assert personal_gate_failures(rep_both, min_pass_rate=1.0) == []

    # Per-surface summaries inside `both` match single-surface `pack` and `mcp` runs identically
    assert _strip_timing(rep_both.surface_reports["pack"]) == _strip_timing(
        rep_pack.surface_reports["pack"]
    )
    assert _strip_timing(rep_both.surface_reports["mcp"]) == _strip_timing(
        rep_mcp.surface_reports["mcp"]
    )
    assert _strip_timing(rep_both.mcp_summary) == _strip_timing(rep_mcp.mcp_summary)

    # Immutable corpus-level audits are 100% identical across pack, mcp, and both
    assert rep_both.index_health_audit == rep_pack.index_health_audit == rep_mcp.index_health_audit
    assert rep_both.contamination_audit == rep_pack.contamination_audit == rep_mcp.contamination_audit
    assert (
        rep_both.expand_outbound_audit
        == rep_pack.expand_outbound_audit
        == rep_mcp.expand_outbound_audit
    )
    for k in (
        "expected_channels",
        "expected_channel_count",
        "covered_expected_channels",
        "coverage_ratio",
        "covered_declared_expected_channels",
        "declared_coverage_ratio",
        "db_channels",
        "agent_visible_channels",
        "chat_namespaces",
        "bench_declared_channels",
    ):
        assert rep_both.channel_coverage[k] == rep_pack.channel_coverage[k] == rep_mcp.channel_coverage[k]

    # Direct parity: standalone `_run_personal_corpus_audits` vs precomputed-threaded across bounded & full modes
    ro = HubStore(hub_dir, read_only=True)
    try:
        with ro._tx(False) as conn:
            pre_db, pre_vis, pre_chat = _query_visible_channels(conn)
            pre_idx = _query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL, visible_channels=pre_vis
            )
            # Standalone index health (visible_channels=None) matches visible_channels-assisted identically
            standalone_idx = _query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL
            )
            assert pre_idx == standalone_idx

        pre_db_snap = dict(pre_db)
        pre_vis_snap = dict(pre_vis)
        pre_chat_snap = set(pre_chat)
        pre_idx_snap = json.loads(json.dumps(pre_idx))

        common_kwargs: dict[str, Any] = {
            "returned_ids": {},
            "bench_declared_channels": Counter({"ai_chat": 1, "vault": 1}),
            "pack_returned_channels": Counter({"ai_chat": 1}),
            "vault_cases_total": 1,
            "vault_cases_passed": 1,
            "vault_catalog_hits": 1,
            "vault_secret_leaks": 0,
            "embed_model": MULTILINGUAL_EMBED_MODEL,
        }
        for scan_kwargs in (
            {"max_corpus_scan": 5, "max_expand_audit": 10, "full_corpus_audit": False},
            {"max_corpus_scan": 10_000, "max_expand_audit": 50, "full_corpus_audit": False},
            {"full_corpus_audit": True},
        ):
            standalone = _run_personal_corpus_audits(ro, **common_kwargs, **scan_kwargs)
            threaded = _run_personal_corpus_audits(
                ro,
                **common_kwargs,
                **scan_kwargs,
                pre_db_channels=pre_db,
                pre_visible_channels=pre_vis,
                pre_chat_sources=pre_chat,
                pre_idx_health=pre_idx,
            )
            partial_pre = _run_personal_corpus_audits(
                ro,
                **common_kwargs,
                **scan_kwargs,
                pre_visible_channels=pre_vis,
                pre_idx_health=pre_idx,
            )
            assert threaded == standalone
            assert partial_pre == standalone

        # Caller's precomputed structures are never mutated
        assert pre_db == pre_db_snap
        assert pre_vis == pre_vis_snap
        assert pre_chat == pre_chat_snap
        assert pre_idx == pre_idx_snap
    finally:
        ro.close()


def test_vault_mixed_privacy_tier_algebra_parity(tmp_path: Path) -> None:
    """Mixed `vault` (redacted + shareable), `vault.extra`, and `VAULT` rows keep 100% exact counts."""
    hub_dir = tmp_path / "hub_vault_mix"
    store = HubStore(hub_dir)
    now = now_ms()
    try:
        store.ingest_event(
            _mk_event("ev_m_chat", source="ai_chat", text="normal shareable", t_start=now - 5000),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _mk_event(
                "ev_m_vred",
                source="vault",
                kind="vault_receipt",
                actor="system",
                text="redacted receipt",
                privacy="redacted",
                t_start=now - 4000,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _mk_event(
                "ev_m_vsh",
                source="vault",
                kind="note",
                actor="system",
                text="shareable vault row",
                privacy="shareable",
                t_start=now - 3000,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _mk_event(
                "ev_m_vdot",
                source="vault.meta",
                kind="note",
                actor="system",
                text="shareable vault.meta row",
                privacy="shareable",
                t_start=now - 2000,
            ),
            write_l0=False,
            sync_md=False,
        )
        store.ingest_event(
            _mk_event(
                "ev_m_vupper",
                source="vault",
                kind="note",
                actor="system",
                text="shareable uppercase VAULT row",
                privacy="shareable",
                t_start=now - 1000,
            ),
            write_l0=False,
            sync_md=False,
        )
        # Simulate a legacy non-lowercase `VAULT` row already stored in SQLite
        with store._tx(True) as conn:
            conn.execute("UPDATE raw_events SET source = 'VAULT' WHERE id = 'ev_m_vupper'")
        store.ingest_event(
            _mk_event(
                "ev_m_lo",
                source="ai_chat",
                text="local_only row",
                privacy="local_only",
                t_start=now - 500,
            ),
            write_l0=False,
            sync_md=False,
        )
        with store._tx(False) as conn:
            db_ch, vis_ch, _ = _query_visible_channels(conn)
            idx_with_vis = _query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL, visible_channels=vis_ch
            )
            idx_standalone = _query_semantic_index_health(
                conn, active_model=MULTILINGUAL_EMBED_MODEL
            )
            assert db_ch == {"ai_chat": 2, "vault": 2, "VAULT": 1, "vault.meta": 1}
            assert vis_ch == {"vault": 2, "VAULT": 1, "ai_chat": 1, "vault.meta": 1}
            # Shareable rows total = 4 (ai_chat + vault shareable + vault.meta + VAULT); non-vault = 1 (ai_chat)
            assert idx_with_vis["active_shareable_events"] == 4
            assert idx_with_vis == idx_standalone
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. `scaffold_personal_bench_v2` Single-Scan Proof + Post-ANALYZE Query-Plan Guards
# ---------------------------------------------------------------------------
def test_scaffold_personal_bench_v2_single_group_scan_and_query_plan_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`scaffold_personal_bench_v2` executes <=1 `GROUP BY source` scan and 0 `idx_raw_privacy_time` table-scan bugs."""
    hub_dir = tmp_path / "hub_scaf_speed"
    _seed_w3g_hub(hub_dir, run_analyze=True)

    counts = {"visible_channels": 0, "index_health": 0, "source_privacy_counts": 0}
    orig_vis = fb._query_visible_channels
    orig_idx = fb._query_semantic_index_health
    orig_spc = fb._query_active_source_privacy_counts

    def spy_vis(*args: Any, **kwargs: Any) -> Any:
        counts["visible_channels"] += 1
        return orig_vis(*args, **kwargs)

    def spy_idx(*args: Any, **kwargs: Any) -> Any:
        counts["index_health"] += 1
        return orig_idx(*args, **kwargs)

    def spy_spc(*args: Any, **kwargs: Any) -> Any:
        counts["source_privacy_counts"] += 1
        return orig_spc(*args, **kwargs)

    monkeypatch.setattr(fb, "_query_visible_channels", spy_vis)
    monkeypatch.setattr(fb, "_query_semantic_index_health", spy_idx)
    monkeypatch.setattr(fb, "_query_active_source_privacy_counts", spy_spc)
    traced_sql = _install_sql_tracer(monkeypatch)

    out_path = tmp_path / "personal_bench_v2_speed.json"
    db_file = hub_dir / "hub.sqlite3"
    mtime_before = db_file.stat().st_mtime_ns

    res = scaffold_personal_bench_v2(hub_dir, out_path=out_path)

    # Read-only DB & 0600 output preserved
    assert db_file.stat().st_mtime_ns == mtime_before
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
    assert res["summary"]["total_slots"] == 40
    assert res["summary"]["privacy_invariants"]["all_passed"] is True

    # Single scan proof
    assert counts["visible_channels"] == 1
    assert counts["index_health"] == 1
    assert counts["source_privacy_counts"] == 1
    group_by_source_sqls = [q for q in traced_sql if _is_raw_events_group_by_source(q)]
    assert len(group_by_source_sqls) == 1, group_by_source_sqls

    # Verify draft content parity (multi-source relations, shared anchors, distinct active projects)
    draft = json.loads(out_path.read_text(encoding="utf-8"))
    slots = {c["id"]: c for c in draft["cases"]}
    assert slots["V2-23"]["scaffold_status"] == "draft_ready"
    assert slots["V2-23"]["anchor_meta"]["distinct_sources"] >= 2
    assert slots["V2-25"]["scaffold_status"] == "draft_ready"
    assert slots["V2-25"]["anchor_meta"]["distinct_sources"] >= 2
    assert slots["V2-38"]["anchor_meta"]["distinct_active_projects"] == 2  # aurora-eval + beta-proj

    # Verify EXPLAIN QUERY PLAN on every optimized audit/scaffold query (with ANALYZE stats present!)
    ro = HubStore(hub_dir, read_only=True)
    try:
        with ro._tx(False) as conn:
            def _plan(sql: str, params: tuple[Any, ...] = ()) -> str:
                rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
                return " | ".join(str(r["detail"]) for r in rows)

            # 1. Single covering-index channel/privacy grouped scan
            p_grp = _plan(
                "SELECT source, privacy_tier, COUNT(*) FROM raw_events WHERE deleted = 0 GROUP BY source, privacy_tier"
            )
            assert "COVERING INDEX idx_raw_active_source_health" in p_grp
            assert "TEMP B-TREE" not in p_grp.upper()
            assert "idx_raw_privacy_time" not in p_grp

            # 2. Semantic active raw vectors drive from semantic_vectors, NEVER idx_raw_privacy_time!
            p_sem_active = _plan(
                """SELECT COUNT(DISTINCT sv.item_id)
                   FROM semantic_vectors sv
                   CROSS JOIN raw_events r ON r.id = sv.item_id
                   WHERE sv.item_kind = 'raw'
                     AND sv.model = ?
                     AND r.deleted = 0
                     AND r.privacy_tier = 'shareable'
                     AND lower(r.source) != 'vault'
                     AND r.source NOT LIKE 'vault.%'""",
                (MULTILINGUAL_EMBED_MODEL,),
            )
            assert "idx_raw_privacy_time" not in p_sem_active
            assert "idx_raw_citation_state" in p_sem_active

            # 3. Chat-source probe uses idx_raw_source_time (not idx_raw_privacy_time)
            p_chat = _plan(
                """SELECT 1 FROM (
                       SELECT kind FROM raw_events
                       WHERE source = ? AND +deleted = 0 AND +privacy_tier = 'shareable'
                       ORDER BY t_start DESC
                       LIMIT 20
                   )
                   WHERE lower(kind) IN ('message', 'notification_message', 'visible_message')
                   LIMIT 1""",
                ("im.wechat_custom",),
            )
            assert "idx_raw_source_time" in p_chat
            assert "idx_raw_privacy_time" not in p_chat

            # 4. Scaffold distinct active projects uses covering project index (zero temp B-tree!)
            p_proj = _plan(
                """SELECT COUNT(DISTINCT project) FROM raw_events
                   WHERE deleted = 0
                     AND project IS NOT NULL AND project != ''
                     AND +privacy_tier = 'shareable'"""
            )
            assert "COVERING INDEX idx_raw_project_active_" in p_proj
            assert "TEMP B-TREE" not in p_proj.upper()
            assert "idx_raw_privacy_time" not in p_proj

            # 5. Scaffold cross-channel anchors (main + detail) drive from idx_anchors_anchor!
            p_anc = _plan(
                """SELECT ea.anchor, COUNT(DISTINCT r.source) AS src_cnt,
                          GROUP_CONCAT(DISTINCT r.source) AS srcs
                   FROM event_anchors ea
                   CROSS JOIN raw_events r ON r.id = ea.event_id
                   WHERE r.deleted = 0 AND r.privacy_tier = 'shareable' AND lower(r.source) != 'vault'
                   GROUP BY ea.anchor
                   HAVING COUNT(DISTINCT r.source) >= 2
                   LIMIT 60"""
            )
            assert "idx_anchors_anchor" in p_anc
            assert "TEMP B-TREE FOR GROUP BY" not in p_anc.upper()
            assert "idx_raw_privacy_time" not in p_anc

            p_anc_det = _plan(
                """SELECT r.id, r.source
                   FROM event_anchors ea
                   CROSS JOIN raw_events r ON r.id = ea.event_id
                   WHERE ea.anchor = ?
                     AND r.deleted = 0 AND r.privacy_tier = 'shareable'
                   ORDER BY r.t_start DESC LIMIT 12""",
                ("work_item:AUR-307",),
            )
            assert "idx_anchors_anchor" in p_anc_det
            assert "idx_raw_privacy_time" not in p_anc_det

            # 6. Scaffold relation_entities (fallback + detail) drive from idx_rel_entities_lookup!
            p_rel_fb = _plan(
                """SELECT re.entity_type, re.entity_key, COUNT(DISTINCT r.source) AS src_cnt
                   FROM relation_entities re
                   CROSS JOIN raw_events r ON r.id = re.event_id
                   WHERE r.deleted = 0 AND r.privacy_tier = 'shareable' AND lower(r.source) != 'vault'
                   GROUP BY re.entity_type, re.entity_key
                   HAVING COUNT(DISTINCT r.source) >= 2
                   LIMIT 24"""
            )
            assert "idx_rel_entities_lookup" in p_rel_fb
            assert "TEMP B-TREE FOR GROUP BY" not in p_rel_fb.upper()
            assert "idx_raw_privacy_time" not in p_rel_fb

            p_rel_det = _plan(
                """SELECT r.id, r.source
                   FROM relation_entities re
                   CROSS JOIN raw_events r ON r.id = re.event_id
                   WHERE re.entity_type = ? AND re.entity_key = ?
                     AND r.deleted = 0 AND r.privacy_tier = 'shareable' AND lower(r.source) != 'vault'
                   ORDER BY r.t_start DESC LIMIT 20""",
                ("work_item", "AUR-307"),
            )
            assert "idx_rel_entities_lookup" in p_rel_det
            assert "idx_raw_privacy_time" not in p_rel_det

            # Helper direct check
            assert len(_query_active_source_privacy_counts(conn)) >= 5
    finally:
        ro.close()


# ---------------------------------------------------------------------------
# 4. `_classify_personal_failure` Precomputed `index_health` Reuse vs Standalone
# ---------------------------------------------------------------------------
def test_classify_personal_failure_reuses_index_health_without_redundant_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passing `index_health` avoids redundant table count queries while standalone callers stay exact."""
    hub_dir = tmp_path / "hub_clf"
    _seed_w3g_hub(hub_dir)
    traced_sql = _install_sql_tracer(monkeypatch)

    ro = HubStore(hub_dir, read_only=True)
    try:
        traced_sql.clear()
        layer_pre, detail_pre = _classify_personal_failure(
            ro,
            case={"id": "C_PRE", "tool": "find_related"},
            query="",
            proj="aurora-eval",
            pack={"items": []},
            missing_all=["MISSING_ITEM"],
            missing_any=[],
            forbidden_hits=[],
            over_budget=False,
            case_type="find_related",
            index_health={"semantic_vectors_count": 6, "relation_entities_count": 0},
        )
        assert layer_pre == "L1_relations_index_empty"
        assert "relation_entities=0" in detail_pre
        assert traced_sql == []

        traced_sql.clear()
        layer_live, detail_live = _classify_personal_failure(
            ro,
            case={"id": "C_LIVE", "tool": "find_related"},
            query="",
            proj="aurora-eval",
            pack={"items": []},
            missing_all=["MISSING_ITEM"],
            missing_any=[],
            forbidden_hits=[],
            over_budget=False,
            case_type="find_related",
        )
        assert layer_live == "L1_relation_lookup_miss"
        assert "relation_entities=" in detail_live
        assert any("relation_entities" in _normalize_sql(q) for q in traced_sql)
    finally:
        ro.close()
