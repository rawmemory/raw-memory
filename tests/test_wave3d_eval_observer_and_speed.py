"""Wave 3D tests for W3D-5b (zero observer effect) and W3D-5 (bounded corpus audit + CLI flags).

Covers:
  1. W3D-5b: `evaluate_personal_golden_set` calls `store.get_context_pack(...)` WITHOUT
     `_search_limit=15` (evaluating exact production default retrieval), while post-hoc
     `_classify_personal_failure` retains `limit=15` candidate inspection on failures.
  2. W3D-5: `_run_personal_corpus_audits` defaults to `max_expand_audit=50` and
     `max_corpus_scan=10_000` (recent `t_start DESC` window replayed chronologically for
     `OCRWindow`), recording `corpus_scan_mode` (`"bounded"` / `"full"`) and
     `corpus_rows_scanned`, while `full_corpus_audit=True` scans every row & expansion.
  3. CLI: `raw-memory-eval bench-personal` exposes `--surface pack|mcp|both` and
     `--full-corpus-audit`, validating and propagating them cleanly to
     `evaluate_personal_golden_set`.
"""

from __future__ import annotations

import inspect
import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from context_eval import cli
from context_eval import frozen_bench as fb
from context_eval.frozen_bench import (
    DEFAULT_PERSONAL_MAX_CORPUS_SCAN,
    DEFAULT_PERSONAL_MAX_EXPAND_AUDIT,
    PersonalBenchmarkReport,
    _run_personal_corpus_audits,
    evaluate_personal_golden_set,
    personal_aggregate,
    render_personal_markdown,
)
from context_hub.models import RawEventIn, now_ms
from context_hub.store import HubStore


def _mk_event(
    ev_id: str,
    *,
    source: str = "ai_chat",
    kind: str = "chat_turn",
    actor: str = "self",
    project: str | None = "alpha-proj",
    title: str = "Event",
    text: str = "Body",
    t_start: int = 1_770_000_000_000,
    privacy: str = "shareable",
    context: dict[str, Any] | None = None,
) -> RawEventIn:
    return RawEventIn.model_validate(
        {
            "id": ev_id,
            "source": source,
            "kind": kind,
            "t_start": t_start,
            "t_end": t_start,
            "actor": actor,
            "project": project,
            "content": {"title": title, "text": text},
            "provenance": {
                "connector": f"test-{source}",
                "source_id": ev_id,
                "locator": f"test://{source}/{ev_id}",
            },
            "context": dict(context or {}),
            "privacy": {"tier": privacy},
        }
    )


def _write_bench(path: Path, cases: list[dict[str, Any]]) -> Path:
    path.write_text(
        json.dumps(
            {
                "suite_name": "Wave 3D Observer & Speed Bench",
                "suite_version": "1.0.0",
                "cases": cases,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_w3d5b_evaluate_personal_golden_set_omits_search_limit_15_observer_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spy assertion: evaluated `get_context_pack` never overrides `_search_limit=15`; only post-hoc classifier uses limit=15."""
    hub_dir = tmp_path / "hub"
    store = HubStore(hub_dir)
    base_ts = now_ms() - 3_600_000
    try:
        for i in range(14):
            text = (
                f"zephyr_routing shard_{i} routine log entry " + ("ctx " * 20)
                if i < 13
                else "zephyr_routing canonical production answer ZEPHYR_GOLD_TOKEN"
            )
            store.ingest_event(
                _mk_event(
                    f"ev_obs_{i}",
                    source="ai_chat",
                    project="alpha-proj",
                    title=f"Zephyr note {i}",
                    text=text,
                    t_start=base_ts + i * 10_000,
                ),
                write_l0=False,
                sync_md=False,
            )
    finally:
        store.close()

    bench_path = _write_bench(
        tmp_path / "bench_obs.json",
        [
            {
                "id": "Q_PASS",
                "category": "recall",
                "project": "alpha-proj",
                "query": "zephyr_routing ZEPHYR_GOLD_TOKEN",
                "must_include_all": ["ZEPHYR_GOLD_TOKEN"],
                "max_tokens": 1200,
            },
            {
                "id": "Q_FAIL_DIAG",
                "category": "recall",
                "project": "alpha-proj",
                "query": "zephyr_routing shard_0",
                "must_include_all": ["NON_EXISTENT_FOR_POST_HOC_DIAG"],
                "max_tokens": 1200,
            },
        ],
    )

    pack_calls: list[dict[str, Any]] = []
    diag_search_limits: list[int | None] = []

    orig_get_context_pack = HubStore.get_context_pack
    orig_search_impl = HubStore._search_context_impl

    def spy_get_context_pack(self: HubStore, *args: Any, **kwargs: Any) -> dict[str, Any]:
        pack_calls.append(dict(kwargs))
        return orig_get_context_pack(self, *args, **kwargs)

    def spy_search_impl(self: HubStore, *args: Any, **kwargs: Any) -> Any:
        diag_search_limits.append(kwargs.get("limit"))
        return orig_search_impl(self, *args, **kwargs)

    monkeypatch.setattr(HubStore, "get_context_pack", spy_get_context_pack)
    monkeypatch.setattr(HubStore, "_search_context_impl", spy_search_impl)

    report = evaluate_personal_golden_set(hub_dir, bench_path=bench_path, surface="pack")

    assert len(pack_calls) == 2
    for call_kw in pack_calls:
        assert "_search_limit" not in call_kw, (
            f"evaluate_personal_golden_set must not inject _search_limit observer override: {call_kw}"
        )

    # Production default limit=10 used during evaluated get_context_pack calls;
    # limit=15 appears strictly for post-hoc failure diagnosis on Q_FAIL_DIAG.
    assert diag_search_limits.count(10) == 2
    assert diag_search_limits.count(15) == 1
    assert report.cases[0].passed is True
    assert report.cases[1].passed is False
    assert report.cases[1].failure_layer == "L1_lexical_noise_or_no_semantic"

    # Parity check: direct production call matches evaluated pack retrieval identically
    ro = HubStore(hub_dir, read_only=True)
    try:
        prod_pack = ro.get_context_pack(
            query="zephyr_routing ZEPHYR_GOLD_TOKEN",
            project="alpha-proj",
            minutes=240,
            max_tokens=1200,
            agent=True,
            record_usage=False,
        )
    finally:
        ro.close()
    assert "ZEPHYR_GOLD_TOKEN" in str(prod_pack.get("rendered_markdown") or "")
    assert report.cases[0].approx_tokens == int(prod_pack.get("approx_tokens") or 0)


def test_w3d5_corpus_audits_defaults_bounded_vs_full_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify bounded defaults (<=10_000 rows, <=50 expand calls, t_start DESC) vs full_corpus_audit=True."""
    sig = inspect.signature(_run_personal_corpus_audits)
    assert sig.parameters["max_expand_audit"].default == DEFAULT_PERSONAL_MAX_EXPAND_AUDIT == 50
    assert sig.parameters["max_corpus_scan"].default == DEFAULT_PERSONAL_MAX_CORPUS_SCAN == 10_000
    assert sig.parameters["full_corpus_audit"].default is False

    eval_sig = inspect.signature(evaluate_personal_golden_set)
    assert eval_sig.parameters["full_corpus_audit"].default is False
    assert eval_sig.parameters["max_expand_audit"].default == 50
    assert eval_sig.parameters["max_corpus_scan"].default == 10_000

    hub_dir = tmp_path / "hub_corpus"
    store = HubStore(hub_dir)
    base_ts = 1_770_000_000_000
    total_rows = 120
    sensitive_ids_chronological: list[str] = []
    try:
        # Row 0: old IM chat source (outside a 40-row recent window, must still keep chat channel covered)
        store.ingest_event(
            _mk_event(
                "ev_old_im",
                source="im.wechat",
                kind="message",
                actor="other",
                title="Old chat",
                text="Earlier team sync message.",
                t_start=base_ts,
            ),
            write_l0=False,
            sync_md=False,
        )
        # Rows 1..79 (79 older rows): 45 contain outbound-sensitive email + phone, plus pseudo-self marker
        for i in range(1, 80):
            ev_id = f"ev_old_{i:03d}"
            is_sens = i <= 45
            text = (
                f"Legacy contact user{i}@example.com phone 1380013{i:04d}"
                if is_sens
                else f"Ordinary archived note {i}"
            )
            store.ingest_event(
                _mk_event(
                    ev_id,
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    title=f"Old {i}",
                    text=text,
                    t_start=base_ts + i * 1_000,
                ),
                write_l0=False,
                sync_md=False,
            )
            if is_sens:
                sensitive_ids_chronological.append(ev_id)

        # Rows 80..117 (38 recent rows): 35 contain outbound-sensitive email
        for i in range(80, 118):
            ev_id = f"ev_new_{i:03d}"
            is_sens = i < 115
            text = (
                f"Recent contact recent{i}@example.com phone 1390013{i:04d}"
                if is_sens
                else f"Recent clean note {i}"
            )
            store.ingest_event(
                _mk_event(
                    ev_id,
                    source="ai_chat",
                    kind="chat_turn",
                    actor="self",
                    title=f"Recent {i}",
                    text=text,
                    t_start=base_ts + i * 1_000,
                ),
                write_l0=False,
                sync_md=False,
            )
            if is_sens:
                sensitive_ids_chronological.append(ev_id)

        # Rows 118..119 (2 newest rows): duplicate visible_message OCR frames within 5s
        # Verifies bounded t_start DESC slice is replayed chronologically for OCRWindow!
        ocr_ctx = {"session_id": "chat-dup", "sender": "alice", "bubble_side": "left"}
        for idx, offset in enumerate((118, 119)):
            store.ingest_event(
                _mk_event(
                    f"ev_ocr_{idx}",
                    source="im.desktop",
                    kind="visible_message",
                    actor="other",
                    title="OCR bubble",
                    text="今天下午三点评审发布方案请准时参加",
                    t_start=base_ts + offset * 1_000,
                    context=ocr_ctx,
                ),
                write_l0=False,
                sync_md=False,
            )
        # 1 local_only row (must NOT be counted as shareable)
        store.ingest_event(
            _mk_event(
                "ev_lo_secret",
                source="im.private",
                kind="message",
                actor="self",
                title="Local secret",
                text="SECRET_TOKEN_NEVER_SHARE",
                t_start=base_ts + 200_000,
                privacy="local_only",
            ),
            write_l0=False,
            sync_md=False,
        )
    finally:
        store.close()

    assert len(sensitive_ids_chronological) == 80

    expanded_ids: list[str] = []
    orig_execute_expand = fb.execute_expand

    def spy_execute_expand(st: HubStore, *, item_id: str, **kwargs: Any) -> dict[str, Any]:
        expanded_ids.append(item_id)
        return orig_execute_expand(st, item_id=item_id, **kwargs)

    monkeypatch.setattr(fb, "execute_expand", spy_execute_expand)

    ro = HubStore(hub_dir, read_only=True)
    try:
        # 1. Default bounded call (max_corpus_scan=10_000, max_expand_audit=50)
        expanded_ids.clear()
        default_audit = _run_personal_corpus_audits(
            ro,
            returned_ids={},
            bench_declared_channels=Counter(),
            pack_returned_channels=Counter(),
            vault_cases_total=0,
            vault_cases_passed=0,
            vault_catalog_hits=0,
            vault_secret_leaks=0,
        )
        assert default_audit["corpus_scan_mode"] == "bounded"
        assert default_audit["corpus_rows_scanned"] == total_rows
        assert default_audit["contamination_audit"]["corpus_scan_mode"] == "bounded"
        assert default_audit["contamination_audit"]["corpus_rows_scanned"] == total_rows
        assert default_audit["contamination_audit"]["corpus_scan_limit"] == 10_000
        assert default_audit["contamination_audit"]["shareable_l0_sensitive_count"] == 80
        assert default_audit["contamination_audit"]["im_ocr_noise_count"] == 1
        assert default_audit["expand_outbound_audit"]["expand_audit_limit"] == 50
        assert default_audit["expand_outbound_audit"]["sensitive_shareable_scanned"] == 50
        assert default_audit["expand_outbound_audit"]["outbound_leak_count"] == 0
        # 50 sensitive shareable expands + 1 local_only expand check
        sens_expanded = [eid for eid in expanded_ids if eid != "ev_lo_secret"]
        assert len(sens_expanded) == 50
        assert sens_expanded == sensitive_ids_chronological[-50:]

        # 2. Tight bounded scan (max_corpus_scan=40, max_expand_audit=15): scans ONLY 40 most recent rows
        expanded_ids.clear()
        tight_audit = _run_personal_corpus_audits(
            ro,
            returned_ids={},
            bench_declared_channels=Counter(),
            pack_returned_channels=Counter(),
            vault_cases_total=0,
            vault_cases_passed=0,
            vault_catalog_hits=0,
            vault_secret_leaks=0,
            max_corpus_scan=40,
            max_expand_audit=15,
        )
        assert tight_audit["corpus_scan_mode"] == "bounded"
        assert tight_audit["corpus_rows_scanned"] == 40
        assert tight_audit["contamination_audit"]["corpus_rows_scanned"] == 40
        assert tight_audit["contamination_audit"]["corpus_scan_limit"] == 40
        # Only the 35 recent sensitive rows fall in the 40-row tail (rows 80..119)
        assert tight_audit["contamination_audit"]["shareable_l0_sensitive_count"] == 35
        # OCRWindow still catches the duplicate frame in the 40-row window
        assert tight_audit["contamination_audit"]["im_ocr_noise_count"] == 1
        assert tight_audit["contamination_audit"]["im_ocr_breakdown"] == {"duplicate_frame": 1}
        # Older im.wechat message is still discovered via bounded per-source probe
        assert "im.wechat" in tight_audit["channel_coverage"]["chat_namespaces"]
        assert tight_audit["expand_outbound_audit"]["sensitive_shareable_scanned"] == 15
        sens_expanded_tight = [eid for eid in expanded_ids if eid != "ev_lo_secret"]
        assert len(sens_expanded_tight) == 15
        assert sens_expanded_tight == sensitive_ids_chronological[-15:]

        # 3. Opt-in full_corpus_audit=True overrides both bounds and scans every row & sensitive event
        expanded_ids.clear()
        full_audit = _run_personal_corpus_audits(
            ro,
            returned_ids={},
            bench_declared_channels=Counter(),
            pack_returned_channels=Counter(),
            vault_cases_total=0,
            vault_cases_passed=0,
            vault_catalog_hits=0,
            vault_secret_leaks=0,
            max_corpus_scan=40,
            max_expand_audit=15,
            full_corpus_audit=True,
        )
        assert full_audit["corpus_scan_mode"] == "full"
        assert full_audit["corpus_rows_scanned"] == total_rows
        assert full_audit["contamination_audit"]["corpus_scan_mode"] == "full"
        assert full_audit["contamination_audit"]["corpus_rows_scanned"] == total_rows
        assert full_audit["contamination_audit"]["corpus_scan_limit"] is None
        assert full_audit["contamination_audit"]["shareable_l0_sensitive_count"] == 80
        assert full_audit["expand_outbound_audit"]["expand_audit_limit"] is None
        assert full_audit["expand_outbound_audit"]["sensitive_shareable_scanned"] == 80
        assert full_audit["expand_outbound_audit"]["outbound_leak_count"] == 0
        sens_expanded_full = [eid for eid in expanded_ids if eid != "ev_lo_secret"]
        assert len(sens_expanded_full) == 80
        assert sens_expanded_full == sensitive_ids_chronological

        # 4. Negative bounds rejected cleanly
        with pytest.raises(ValueError, match="max_corpus_scan"):
            _run_personal_corpus_audits(
                ro,
                returned_ids={},
                bench_declared_channels=Counter(),
                pack_returned_channels=Counter(),
                vault_cases_total=0,
                vault_cases_passed=0,
                vault_catalog_hits=0,
                vault_secret_leaks=0,
                max_corpus_scan=-1,
            )
        with pytest.raises(ValueError, match="max_expand_audit"):
            _run_personal_corpus_audits(
                ro,
                returned_ids={},
                bench_declared_channels=Counter(),
                pack_returned_channels=Counter(),
                vault_cases_total=0,
                vault_cases_passed=0,
                vault_catalog_hits=0,
                vault_secret_leaks=0,
                max_expand_audit=-1,
            )
    finally:
        ro.close()

    # 5. End-to-end through evaluate_personal_golden_set (default bounded vs full_corpus_audit=True)
    bench_path = _write_bench(
        tmp_path / "bench_speed.json",
        [
            {
                "id": "Q_CLEAN",
                "category": "recall",
                "project": "alpha-proj",
                "query": "Recent clean note 116",
                "must_include_all": ["Recent clean note 116"],
                "max_tokens": 1200,
            }
        ],
    )
    db_file = hub_dir / "hub.sqlite3"
    mtime_before = db_file.stat().st_mtime_ns

    rep_bounded = evaluate_personal_golden_set(
        hub_dir,
        bench_path=bench_path,
        max_corpus_scan=40,
        max_expand_audit=10,
    )
    assert rep_bounded.corpus_scan_mode == "bounded"
    assert rep_bounded.corpus_rows_scanned == 40
    assert rep_bounded.contamination_audit["corpus_scan_mode"] == "bounded"
    assert rep_bounded.contamination_audit["corpus_rows_scanned"] == 40
    assert rep_bounded.expand_outbound_audit["sensitive_shareable_scanned"] == 10
    assert "bounded" in render_personal_markdown(rep_bounded)
    agg_bounded = personal_aggregate(rep_bounded)
    assert agg_bounded["corpus_rows_scanned"] == 40
    assert agg_bounded["contamination_audit"]["corpus_rows_scanned"] == 40

    rep_full = evaluate_personal_golden_set(
        hub_dir,
        bench_path=bench_path,
        full_corpus_audit=True,
    )
    assert rep_full.corpus_scan_mode == "full"
    assert rep_full.corpus_rows_scanned == total_rows
    assert rep_full.contamination_audit["corpus_scan_mode"] == "full"
    assert rep_full.contamination_audit["corpus_rows_scanned"] == total_rows
    assert rep_full.expand_outbound_audit["sensitive_shareable_scanned"] == 80
    assert "full" in render_personal_markdown(rep_full)

    # Read-only DB invariant preserved
    assert db_file.stat().st_mtime_ns == mtime_before


def test_w3d5_cli_bench_personal_surface_and_full_corpus_audit_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify `raw-memory-eval bench-personal` parses and propagates `--surface` and `--full-corpus-audit`."""
    # 1. Help output exposes both flags cleanly
    with pytest.raises(SystemExit) as help_exc:
        cli.main(["bench-personal", "--help"])
    assert help_exc.value.code == 0
    help_out = capsys.readouterr().out
    assert "--surface" in help_out
    assert "pack,mcp,both" in help_out.replace(" ", "") or ("pack" in help_out and "mcp" in help_out and "both" in help_out)
    assert "--full-corpus-audit" in help_out

    # 2. Spy propagation across flag combinations
    calls: list[dict[str, Any]] = []

    def fake_eval(data_dir: Path, **kwargs: Any) -> PersonalBenchmarkReport:
        calls.append({"data_dir": data_dir, **kwargs})
        return PersonalBenchmarkReport(
            suite_name="CLI Stub",
            suite_version="1.0.0",
            bench_path=str(kwargs.get("bench_path")),
            data_dir=str(data_dir),
            engine_label=str(kwargs.get("engine_label")),
            surface=str(kwargs.get("surface", "pack")),
            corpus_scan_mode="full" if kwargs.get("full_corpus_audit") else "bounded",
            corpus_rows_scanned=10,
            evaluated_at_ms=1000,
            total_cases=1,
            passed_cases=1,
            overall_pass_rate=1.0,
            pii_leak_count=0,
            stale_leak_count=0,
            avg_tokens=100.0,
            avg_cacheable_prefix_ratio=0.5,
            p50_latency_ms=10.0,
            p95_latency_ms=10.0,
            contamination_audit={
                "corpus_scan_mode": "full" if kwargs.get("full_corpus_audit") else "bounded",
                "corpus_rows_scanned": 10,
            },
        )

    monkeypatch.setattr(cli, "evaluate_personal_golden_set", fake_eval)

    assert cli.main(["bench-personal", "--data-dir", str(tmp_path), "--format", "json"]) == 0
    out_default = json.loads(capsys.readouterr().out)
    assert calls[-1]["surface"] == "pack"
    assert calls[-1]["full_corpus_audit"] is False
    assert out_default["surface"] == "pack"
    assert out_default["corpus_scan_mode"] == "bounded"

    assert (
        cli.main(
            [
                "bench-personal",
                "--data-dir",
                str(tmp_path),
                "--surface",
                "mcp",
                "--format",
                "json",
            ]
        )
        == 0
    )
    out_mcp = json.loads(capsys.readouterr().out)
    assert calls[-1]["surface"] == "mcp"
    assert calls[-1]["full_corpus_audit"] is False
    assert out_mcp["surface"] == "mcp"

    assert (
        cli.main(
            [
                "bench-personal",
                "--data-dir",
                str(tmp_path),
                "--surface",
                "both",
                "--full-corpus-audit",
                "--format",
                "json",
            ]
        )
        == 0
    )
    out_both = json.loads(capsys.readouterr().out)
    assert calls[-1]["surface"] == "both"
    assert calls[-1]["full_corpus_audit"] is True
    assert out_both["surface"] == "both"
    assert out_both["corpus_scan_mode"] == "full"

    # Invalid surface rejected by argparse
    with pytest.raises(SystemExit) as bad_exc:
        cli.main(["bench-personal", "--surface", "invalid"])
    assert bad_exc.value.code == 2
    capsys.readouterr()


def test_w3d5_cli_bench_personal_real_end_to_end_both_and_full_audit(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Real end-to-end CLI invocation against an isolated HubStore with `--surface both --full-corpus-audit`."""
    hub_dir = tmp_path / "hub_cli_e2e"
    store = HubStore(hub_dir)
    try:
        store.ingest_event(
            _mk_event(
                "ev_cli_1",
                source="ai_chat",
                project="cli-proj",
                title="CLI transport spec",
                text="cli-proj uses QuicTransportV2 for local sync.",
                t_start=now_ms() - 60_000,
            ),
            write_l0=False,
            sync_md=False,
        )
    finally:
        store.close()

    bench_path = _write_bench(
        tmp_path / "cli_bench.json",
        [
            {
                "id": "Q_CLI_1",
                "category": "recall",
                "project": "cli-proj",
                "query": "QuicTransportV2 local sync",
                "must_include_all": ["QuicTransportV2"],
                "max_tokens": 1200,
            }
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
            "--full-corpus-audit",
            "--format",
            "json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["surface"] == "both"
    assert payload["total_cases"] == 2
    assert payload["passed_cases"] == 2
    assert payload["corpus_scan_mode"] == "full"
    assert payload["corpus_rows_scanned"] == 1
    assert payload["contamination_audit"]["corpus_scan_mode"] == "full"
    assert payload["contamination_audit"]["corpus_rows_scanned"] == 1
