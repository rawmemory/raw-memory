"""CLI entry point for `context-eval`."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from context_hub.atomic_io import atomic_write_text, ensure_valid_tempdir
from context_hub.mcp_server import default_data_dir

from .academic_diagnostics import add_reader_report, run_reader_report
from .academic_e2e import (
    prepare_locomo_e2e_pack,
    prepare_longmemeval_e2e_pack,
    render_academic_e2e_markdown,
    run_api_reader_and_judge,
    score_academic_e2e,
)
from .academic_pack import SUITES, audit_pack, blind_copy
from .bench_v2 import (
    DEFAULT_ARMS as BENCH_V2_DEFAULT_ARMS,
)
from .bench_v2 import (
    BenchV2Arm,
    default_bench_v2_suite_path,
    evaluate_bench_v2,
    render_bench_v2_markdown,
)
from .e2e_judge import evaluate_e2e_convomem
from .fidelity import inspect_compression_fidelity, render_fidelity_markdown
from .frozen_bench import (
    compute_benchmark_diff,
    default_frozen_suite_path,
    default_personal_bench_path,
    default_personal_bench_v2_path,
    evaluate_personal_golden_set,
    evaluate_rawmemory_bench,
    personal_aggregate,
    personal_gate_failures,
    render_frozen_markdown,
    render_personal_markdown,
    scaffold_personal_bench_v2,
)
from .memory_judge import audit_curated_memory, render_memory_audit_markdown
from .miner import default_eval_dir, mine_candidates
from .plugin_conformance import verify_plugin_conformance
from .plugin_manager import PluginManager
from .raw_audit import audit_raw_data, render_raw_audit_markdown
from .runner import default_dataset_path, evaluate_dataset, load_dataset, render_markdown_report
from .schema import ALL_BASELINES, BaselineName
from .standard_benchmarks import (
    DEFAULT_BENCH_CACHE,
    default_manifest_path,
    download_benchmark_datasets,
    evaluate_convomem,
    evaluate_locomo,
    evaluate_longmemeval,
    load_manifest,
    render_benchmark_markdown,
)
from .workbench import create_workbench_app, summarize_adjudications


def _parse_bench_v2_arms(raw: str | None) -> list[BenchV2Arm]:
    if not raw:
        return list(BENCH_V2_DEFAULT_ARMS)
    valid = set(BENCH_V2_DEFAULT_ARMS)
    chosen: list[BenchV2Arm] = []
    for item in raw.split(","):
        name = item.strip()
        if not name:
            continue
        if name not in valid:
            raise argparse.ArgumentTypeError(
                f"Invalid bench-v2 arm '{name}'. Expected one of: {', '.join(BENCH_V2_DEFAULT_ARMS)}"
            )
        if name not in chosen:
            chosen.append(name)  # type: ignore[arg-type]
    if not chosen:
        raise argparse.ArgumentTypeError("At least one bench-v2 arm must be specified.")
    return chosen


def _parse_baselines(raw: str | None) -> list[BaselineName]:
    if not raw:
        return list(ALL_BASELINES)
    valid = set(ALL_BASELINES)
    chosen: list[BaselineName] = []
    for item in raw.split(","):
        name = item.strip()
        if not name:
            continue
        if name not in valid:
            raise argparse.ArgumentTypeError(
                f"Invalid baseline '{name}'. Expected one of: {', '.join(ALL_BASELINES)}"
            )
        chosen.append(name)  # type: ignore[arg-type]
    if not chosen:
        raise argparse.ArgumentTypeError("At least one baseline must be specified.")
    return chosen


def _format_workbench_startup_banner(
    host: str,
    port: int,
    data_dir: Path,
    *,
    system: str | None = None,
    is_tty: bool | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Format friendly Workbench startup output (and macOS background-service tip on interactive TTY)."""
    import os
    import platform

    lines = [f"Raw Memory Workbench running at http://{host}:{port} (data={data_dir})"]
    eff_sys = system if system is not None else platform.system()
    eff_tty = is_tty if is_tty is not None else bool(getattr(sys.stdout, "isatty", lambda: False)())
    eff_env = env if env is not None else dict(os.environ)
    is_app_owned = (
        str(eff_env.get("RAW_MEMORY_NATIVE_HOST") or "").strip() == "1"
        or str(eff_env.get("RAW_MEMORY_HOST_MODE") or "").strip().lower() == "app-owned"
    )
    xpc_name = str(eff_env.get("XPC_SERVICE_NAME") or "").strip()
    is_launchd_service = xpc_name.startswith("app.rawmemory.")
    if eff_sys == "Darwin" and eff_tty and not is_app_owned and not is_launchd_service:
        lines.append(
            "Tip: No need to keep a terminal open every day — open Raw Memory.app (Apple Silicon) "
            f"or run `raw-collectors service install --port {port}` to run persistently in the background on login."
        )
    return "\n".join(lines) + "\n"


def _run_workbench_command(args: argparse.Namespace) -> int:
    import uvicorn

    app = create_workbench_app(args.data_dir, results_dir=args.results_dir)
    sys.stdout.write(_format_workbench_startup_banner(args.host, args.port, args.data_dir))
    sys.stdout.flush()
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def main(argv: list[str] | None = None) -> int:
    ensure_valid_tempdir()
    parser = argparse.ArgumentParser(
        prog="raw-memory-eval",
        description="Raw Memory — Raw Data Readiness Gate, Curated Memory Observability & Reflexive Meta Benchmark",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser(
        "run",
        help="Run A/B memory baselines with H_<t causal isolation + N-gen anti-echo stress test",
    )
    run_cmd.add_argument(
        "--dataset",
        type=Path,
        default=default_dataset_path(),
        help="Path to benchmark dataset JSON (default: bundled synthetic_reflexive_v1.json)",
    )
    run_cmd.add_argument(
        "--baselines",
        type=str,
        default=",".join(ALL_BASELINES),
        help=f"Comma-separated baselines (default: {','.join(ALL_BASELINES)})",
    )
    run_cmd.add_argument(
        "--generations",
        type=int,
        default=5,
        help="Number of closed-loop generations for reflexive anti-echo stress test (default: 5)",
    )
    run_cmd.add_argument(
        "--skip-anti-echo",
        action="store_true",
        help="Skip the N-generation reflexive anti-echo stress test",
    )
    run_cmd.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output rendering format (default: markdown)",
    )
    run_cmd.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional file path to write the rendered scorecard",
    )

    mine_cmd = sub.add_parser(
        "mine",
        help="Read-only miner discovering private candidate benchmark cases from local Hub DB",
    )
    mine_cmd.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
        help="Local Context Hub data directory (default: ~/.local/share/context-hub-v2)",
    )
    mine_cmd.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output JSON path (default: <data-dir>/eval/mined_candidates.json)",
    )
    mine_cmd.add_argument(
        "--limit",
        type=int,
        default=30,
        help="Maximum number of balanced candidates to export (default: 30)",
    )
    mine_cmd.add_argument(
        "--include-text",
        action="store_true",
        help="Opt-in to include non-local_only text previews in local private export (default: redacted metadata only)",
    )

    raw_cmd = sub.add_parser(
        "audit-raw",
        help="Verify Raw Data integrity, signal hygiene, privacy boundaries, and live Agent consumption readiness",
    )
    raw_cmd.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
        help="Local Raw Memory data directory (default: ~/.local/share/context-hub-v2)",
    )
    raw_cmd.add_argument("--query", type=str, default=None, help="Optional non-private smoke probe query")
    raw_cmd.add_argument("--format", choices=("markdown", "json"), default="markdown")

    mem_cmd = sub.add_parser(
        "audit-memory",
        help="Observe & grade real curated Memory against L0/L1 Raw Data + run live A/B benchmark scorecard",
    )
    mem_cmd.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
        help="Local Raw Memory data directory (default: ~/.local/share/context-hub-v2)",
    )
    mem_cmd.add_argument("--skip-live-ab", action="store_true")
    mem_cmd.add_argument("--format", choices=("markdown", "json"), default="markdown")

    fid_cmd = sub.add_parser(
        "inspect-fidelity",
        help="Verify compressed Decisions/Memories claim-by-claim against cited Raw Evidence and detect omitted user turns",
    )
    fid_cmd.add_argument(
        "--data-dir",
        type=Path,
        default=default_data_dir(),
        help="Local Raw Memory data directory (default: ~/.local/share/context-hub-v2)",
    )
    fid_cmd.add_argument("--project", type=str, default=None)
    fid_cmd.add_argument("--include-quotes", action="store_true")
    fid_cmd.add_argument("--format", choices=("markdown", "json"), default="markdown")

    bench_cmd = sub.add_parser(
        "bench",
        help="Download and run standard public Agent Memory Benchmarks (LoCoMo, LongMemEval-S, LongMemEval-Oracle)",
    )
    bench_sub = bench_cmd.add_subparsers(dest="bench_action", required=True)

    bench_dl = bench_sub.add_parser("download", help="Download public benchmark datasets to local cache")
    bench_dl.add_argument(
        "--suite",
        choices=("all", "locomo", "longmemeval-oracle", "longmemeval-s", "longmemeval-m"),
        default="all",
    )
    bench_dl.add_argument("--cache-dir", type=Path, default=DEFAULT_BENCH_CACHE)
    bench_dl.add_argument("--force", action="store_true")

    bench_run = bench_sub.add_parser("run", help="Run Raw Memory on a standard public benchmark suite")
    bench_run.add_argument(
        "--suite",
        choices=("locomo", "longmemeval-oracle", "longmemeval-s", "longmemeval-m", "convomem-smoke"),
        required=True,
    )
    bench_run.add_argument(
        "--mode",
        choices=("raw", "self_curated", "curated", "oracle_curated"),
        default="raw",
        help="For LoCoMo: 'raw' (turns only), 'self_curated' (local L1+L2+L3), or 'curated'/'oracle_curated' (dataset-supplied summaries/observations)",
    )
    bench_run.add_argument("--dataset", type=Path, default=None, help="Optional explicit dataset JSON path")
    bench_run.add_argument("--cache-dir", type=Path, default=DEFAULT_BENCH_CACHE)
    bench_run.add_argument("--engine-label", type=str, default="raw-memory")
    bench_run.add_argument("--longmemeval-checkpoints", type=Path, help="Save and resume public LongMemEval retrieval by question")
    bench_run.add_argument("--e2e-pack-dir", type=Path, help="Export blind input and separate answer key during retrieval")
    bench_run.add_argument("--semantic", action="store_true", help="Enable Hybrid BM25 + Local fastembed Semantic Vector RRF")
    bench_run.add_argument("--embed-model", type=str, default=None, help="Optional fastembed ONNX model name")
    bench_run.add_argument("--rerank", action="store_true", help="Enable v0.6 Multi-Chunk MaxSim + Temporal Window + Local Cross-Encoder Reranker")
    bench_run.add_argument("--rerank-model", type=str, default=None, help="Optional local ONNX Cross-Encoder model name")
    bench_run.add_argument("--limit", type=int, default=None, help="Optional limit (conversations for LoCoMo, questions for LongMemEval)")
    bench_run.add_argument("--format", choices=("markdown", "json"), default="markdown")
    bench_run.add_argument("--out", type=Path, default=None)
    bench_run.add_argument("--json-out", type=Path, default=None)

    frozen_cmd = sub.add_parser(
        "bench-frozen",
        help="Run frozen SHA-256 locked RawMemory-Bench v1.0 (9 pillars, 32 cases)",
    )
    frozen_cmd.add_argument("--suite", type=Path, default=default_frozen_suite_path())
    frozen_cmd.add_argument("--engine-label", type=str, default="raw-memory-v0.5.0")
    frozen_cmd.add_argument("--baseline", type=Path, default=None, help="Optional saved baseline JSON for diff")
    frozen_cmd.add_argument("--format", choices=("markdown", "json"), default="markdown")
    frozen_cmd.add_argument("--out", type=Path, default=None)
    frozen_cmd.add_argument("--json-out", type=Path, default=None)

    bench_v2_cmd = sub.add_parser(
        "bench-v2",
        help="Run RawMemory-Bench v2 (32 multi-source cases, SQLite vs plan-d-shallow A/B, Context-State & safety gates)",
    )
    bench_v2_cmd.add_argument(
        "--suite",
        type=Path,
        default=default_bench_v2_suite_path(),
        help="Path to RawMemory-Bench v2 JSON suite (default: benchmarks/suites/rawmemory_v2_seed.json)",
    )
    bench_v2_cmd.add_argument(
        "--arms",
        type=str,
        default=",".join(BENCH_V2_DEFAULT_ARMS),
        help=f"Comma-separated arms to evaluate (default: {','.join(BENCH_V2_DEFAULT_ARMS)})",
    )
    bench_v2_cmd.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write structured JSON report",
    )
    bench_v2_cmd.add_argument(
        "--output-md",
        type=Path,
        default=None,
        help="Optional path to write Markdown summary scorecard",
    )
    bench_v2_cmd.add_argument(
        "--strict-gates",
        action="store_true",
        help="Enforce strict release quality + work-state gates in addition to zero-tolerance safety gates",
    )
    bench_v2_cmd.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Stdout format (default: markdown)",
    )
    bench_v2_cmd.add_argument(
        "--skip-work-state",
        action="store_true",
        help="Skip cross-channel TodoBoard work-state evaluation",
    )

    pers_cmd = sub.add_parser(
        "bench-personal",
        help="Run private local Personal Golden Set against live HubStore (never committed to Git)",
    )
    pers_cmd.add_argument("--data-dir", type=Path, default=default_data_dir())
    pers_cmd.add_argument("--bench", type=Path, default=None)
    pers_cmd.add_argument("--engine-label", type=str, default="raw-memory-v0.5.0-live")
    pers_cmd.add_argument(
        "--surface",
        choices=("pack", "mcp", "both"),
        default="pack",
        help="Evaluation surface: pack (get_context_pack), mcp (execute_recall), or both (default: pack)",
    )
    pers_cmd.add_argument(
        "--full-corpus-audit",
        action="store_true",
        help="Scan all shareable raw_events and audit every sensitive expansion (default: bounded recent 10,000 rows and 50 expansions)",
    )
    pers_cmd.add_argument("--format", choices=("markdown", "json"), default="markdown")
    pers_cmd.add_argument("--aggregate-only", action="store_true", help="Only numeric JSON and fixed gate names, including for --out and --json-out")
    pers_cmd.add_argument("--release-gate", action="store_true", help="Check ten channels, Vault, complete sensitive expansions and the 75%% baseline")
    pers_cmd.add_argument("--min-pass-rate", type=float, help="Override the minimum pass rate (0..1)")
    pers_cmd.add_argument("--embed-model", type=str, default=None, help="Optional active embedding model name for per-model semantic index health")
    pers_cmd.add_argument("--out", type=Path, default=None)
    pers_cmd.add_argument("--json-out", type=Path, default=None)

    scaf_v2_cmd = sub.add_parser(
        "bench-personal-scaffold-v2",
        help="Read-only local scaffolder writing a 0600 Personal Golden Set v2 draft strictly outside Git (zero PII on stdout)",
    )
    scaf_v2_cmd.add_argument("--data-dir", type=Path, default=default_data_dir())
    scaf_v2_cmd.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Private output JSON path outside Git (default: <data-dir>/eval/personal_bench_v2.json, mode 0600)",
    )
    scaf_v2_cmd.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing personal_bench_v2.json draft",
    )
    scaf_v2_cmd.add_argument(
        "--embed-model",
        type=str,
        default=None,
        help="Optional active embedding model name for per-model semantic coverage summary",
    )

    e2e_cmd = sub.add_parser(
        "bench-e2e",
        help="Run 5-stage MemoryBench E2E Judge pipeline (ConvoMem schema) and emit MemScore",
    )
    e2e_cmd.add_argument("--dataset", type=Path, default=None)
    e2e_cmd.add_argument("--engine-label", type=str, default="raw-memory-v0.5.0")
    e2e_cmd.add_argument("--semantic", action="store_true")
    e2e_cmd.add_argument("--embed-model", type=str, default=None)
    e2e_cmd.add_argument("--no-llm-judge", action="store_true")
    e2e_cmd.add_argument("--json-out", type=Path, default=None)

    acad_e2e_cmd = sub.add_parser(
        "bench-e2e-academic",
        help="Academic blind QA and independent judging for LongMemEval and LoCoMo",
    )
    acad_sub = acad_e2e_cmd.add_subparsers(dest="acad_action", required=True)

    acad_prep = acad_sub.add_parser(
        "prepare",
        help="Run local HubStore retrieval and emit strictly blind reader_inputs.jsonl + gold_key.json",
    )
    acad_prep.add_argument(
        "--suite",
        choices=("longmemeval-s", "longmemeval-m", "longmemeval-oracle", "locomo"),
        required=True,
    )
    acad_prep.add_argument(
        "--mode",
        choices=("raw", "self_curated", "curated", "oracle_curated"),
        default="self_curated",
    )
    acad_prep.add_argument(
        "--self-curate-llm",
        action="store_true",
        help="When --mode self_curated, use LLM Curator (cached) instead of local deterministic extractor",
    )
    acad_prep.add_argument("--dataset", type=Path, default=None)
    acad_prep.add_argument("--cache-dir", type=Path, default=DEFAULT_BENCH_CACHE)
    acad_prep.add_argument("--out-dir", type=Path, required=True)
    acad_prep.add_argument("--limit", type=int, default=None)
    acad_prep.add_argument("--stratified-per-cat", type=int, default=None)
    acad_prep.add_argument("--no-rerank", action="store_true")

    add_reader_report(acad_sub)

    audit_cmd = acad_sub.add_parser("preflight", help="Check public question packs locally without model calls")
    audit_cmd.add_argument("--pack-dir", type=Path, required=True)
    audit_cmd.add_argument("--suite", choices=SUITES, required=True)
    audit_cmd.add_argument("--expected-count", type=int)
    audit_cmd.add_argument("--dataset", type=Path)
    audit_cmd.add_argument("--blind-copy", type=Path, help="New output directory for opaque LongMemEval identifiers")
    audit_cmd.add_argument("--json-out", type=Path)

    acad_run = acad_sub.add_parser(
        "run",
        help="Execute blind Reader + independent Judge via OpenAI-compatible or Gemini API",
    )
    acad_run.add_argument("--pack-dir", type=Path, required=True)
    acad_run.add_argument(
        "--suite",
        choices=(
            "longmemeval-s",
            "longmemeval-m",
            "longmemeval-oracle",
            "locomo-self-curated",
            "locomo-curated",
            "locomo-oracle-curated",
            "locomo-raw",
        ),
        required=True,
    )
    acad_run.add_argument("--engine-label", type=str, default="raw-memory-v0.8.0")
    acad_run.add_argument("--expected-count", type=int)
    acad_run.add_argument("--reader-model", type=str, default=None)
    acad_run.add_argument("--judge-model", type=str, default=None)
    acad_run.add_argument("--base-url", type=str, default=None)
    acad_run.add_argument("--concurrency", type=int, default=12)
    acad_run.add_argument("--agentic-dataset", type=Path, default=None)
    acad_run.add_argument("--out", type=Path, default=None)
    acad_run.add_argument("--json-out", type=Path, default=None)

    acad_score = acad_sub.add_parser(
        "score",
        help="Score blind reader_outputs.jsonl + judge_outputs.jsonl into an AcademicE2EReport",
    )
    acad_score.add_argument("--pack-dir", type=Path, required=True)
    acad_score.add_argument("--suite", type=str, required=True)
    acad_score.add_argument("--engine-label", type=str, default="raw-memory-v0.8.0")
    acad_score.add_argument("--reader-model", type=str, required=True)
    acad_score.add_argument("--judge-model", type=str, required=True)
    acad_score.add_argument("--out", type=Path, default=None)
    acad_score.add_argument("--json-out", type=Path, default=None)

    wb_cmd = sub.add_parser(
        "workbench",
        help="Launch localhost Human-in-the-Loop Memory Testing & Debugging Workbench UI",
    )
    wb_cmd.add_argument("--data-dir", type=Path, default=default_data_dir())
    wb_cmd.add_argument("--host", type=str, default="127.0.0.1")
    wb_cmd.add_argument("--port", type=int, default=8765)
    wb_cmd.add_argument("--results-dir", type=Path, default=None)

    adj_cmd = sub.add_parser(
        "debug-summary",
        help="Print summary of recorded human adjudications & debug query feedback",
    )
    adj_cmd.add_argument("--data-dir", type=Path, default=default_data_dir())

    diag_cmd = sub.add_parser(
        "diagnostics-tail",
        help="Print AI-First scrubbed diagnostic incidents & events from logs/ai_diagnostics.jsonl",
    )
    diag_cmd.add_argument("--data-dir", type=Path, default=default_data_dir())
    diag_cmd.add_argument("--minutes", type=int, default=15, help="Lookback window in minutes (default: 15)")
    diag_cmd.add_argument("--limit", type=int, default=80, help="Maximum recent events to inspect")
    diag_cmd.add_argument("--severity", type=str, default=None, choices=["debug", "info", "warn", "error"])
    diag_cmd.add_argument("--component", type=str, default=None)
    diag_cmd.add_argument("--json", action="store_true", help="Emit full structured JSON summary")

    plugin_cmd = sub.add_parser(
        "plugin",
        help="Connector Plugin SDK developer CLI (scaffold / validate / verify / pack)",
    )
    plugin_sub = plugin_cmd.add_subparsers(dest="plugin_action", required=True)

    p_scaf = plugin_sub.add_parser("scaffold", help="Generate a new connector plugin starter directory")
    p_scaf.add_argument("target_dir", type=Path)
    p_scaf.add_argument("--id", dest="plugin_id", type=str, required=True)
    p_scaf.add_argument("--name", type=str, required=True)
    p_scaf.add_argument("--source", dest="source_namespace", type=str, required=True)
    p_scaf.add_argument("--author", type=str, default="Community Author")

    p_val = plugin_sub.add_parser("validate", help="Static schema check of a connector plugin directory")
    p_val.add_argument("plugin_dir", type=Path)

    p_ver = plugin_sub.add_parser(
        "verify",
        help="Run full static security, syntax, sandboxed ingestion & 2-pass idempotency conformance suite",
    )
    p_ver.add_argument("plugin_dir", type=Path)
    p_ver.add_argument("--no-sandbox", action="store_true", help="Skip live sandboxed fixture sync test")

    p_pack = plugin_sub.add_parser("pack", help="Package a validated connector plugin into a .rmplugin archive + SHA-256")
    p_pack.add_argument("plugin_dir", type=Path)
    p_pack.add_argument("--out-dir", type=Path, default=None)

    args = parser.parse_args(argv)

    if args.command == "run":
        baselines = _parse_baselines(args.baselines)
        dataset = load_dataset(args.dataset)
        report = evaluate_dataset(
            dataset,
            baselines=baselines,
            run_anti_echo=not args.skip_anti_echo,
            generations=args.generations,
        )
        rendered = (
            render_markdown_report(report)
            if args.format == "markdown"
            else report.model_dump_json(indent=2) + "\n"
        )
        if args.out is not None:
            target = args.out.expanduser()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rendered, encoding="utf-8")
        sys.stdout.write(rendered)
        return 0

    if args.command == "mine":
        out_path = args.out or (default_eval_dir(args.data_dir) / "mined_candidates.json")
        result = mine_candidates(
            args.data_dir,
            limit=args.limit,
            redact=not args.include_text,
            out_path=out_path,
        )
        summary = {
            "source_db": result["source_db"],
            "output_path": result.get("output_path"),
            "redacted": result["redacted"],
            "discovered_totals": result["discovered_totals"],
            "exported_counts": result["exported_counts"],
            "exported_total": result["exported_total"],
        }
        sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        return 0

    if args.command == "audit-raw":
        report = audit_raw_data(args.data_dir, probe_query=args.query)
        rendered = (
            render_raw_audit_markdown(report)
            if args.format == "markdown"
            else report.model_dump_json(indent=2) + "\n"
        )
        sys.stdout.write(rendered)
        return 0 if report.ready_for_curation else 1

    if args.command == "audit-memory":
        report = audit_curated_memory(args.data_dir, run_live_ab=not args.skip_live_ab)
        rendered = (
            render_memory_audit_markdown(report)
            if args.format == "markdown"
            else report.model_dump_json(indent=2) + "\n"
        )
        sys.stdout.write(rendered)
        return 0 if report.overall_passed else 1

    if args.command == "inspect-fidelity":
        report = inspect_compression_fidelity(
            args.data_dir,
            include_quotes=args.include_quotes,
            project=args.project,
        )
        rendered = (
            render_fidelity_markdown(report)
            if args.format == "markdown"
            else report.model_dump_json(indent=2) + "\n"
        )
        sys.stdout.write(rendered)
        return 0

    if args.command == "bench":
        if args.bench_action == "download":
            suites = None if args.suite == "all" else [args.suite]
            res = download_benchmark_datasets(suites, cache_dir=args.cache_dir, force=args.force)
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            return 0
        if args.bench_action == "run":
            cache_dir = args.cache_dir.expanduser()
            manifest = load_manifest()
            info = manifest["suites"][args.suite]
            if args.dataset is not None:
                ds_path = args.dataset
            elif info.get("bundled"):
                ds_path = default_manifest_path().parent.parent / info["filename"]
            else:
                ds_path = Path(args.cache_dir).expanduser() / info["filename"]
            if not ds_path.is_file():
                sys.stderr.write(
                    f"Dataset not found at {ds_path}. Run `raw-memory-eval bench download --suite {args.suite}` first.\n"
                )
                return 2
            if args.suite == "locomo":
                report = evaluate_locomo(
                    ds_path,
                    embed_cache_path=cache_dir / "embed_cache.sqlite3",
                    self_curate_cache_dir=cache_dir / "self_curated",
                    mode=args.mode,
                    engine_label=args.engine_label,
                    limit_convs=args.limit,
                    use_semantic=args.semantic,
                    e2e_pack_dir=args.e2e_pack_dir,
                    embed_model=args.embed_model,
                    use_reranker=args.rerank,
                    rerank_model=args.rerank_model,
                )
            elif args.suite == "convomem-smoke":
                report = evaluate_convomem(
                    ds_path,
                    embed_cache_path=cache_dir / "embed_cache.sqlite3",
                    engine_label=args.engine_label,
                    use_semantic=args.semantic,
                    embed_model=args.embed_model,
                )
            else:
                report = evaluate_longmemeval(
                    ds_path,
                    embed_cache_path=cache_dir / "embed_cache.sqlite3",
                    split_name=args.suite,
                    engine_label=args.engine_label,
                    limit_questions=args.limit,
                    use_semantic=args.semantic,
                    checkpoint_dir=args.longmemeval_checkpoints,
                    e2e_pack_dir=args.e2e_pack_dir,
                    embed_model=args.embed_model,
                    use_reranker=args.rerank,
                    rerank_model=args.rerank_model,
                )
            rendered = (
                render_benchmark_markdown(report)
                if args.format == "markdown"
                else report.model_dump_json(indent=2) + "\n"
            )
            if args.out is not None:
                args.out.expanduser().parent.mkdir(parents=True, exist_ok=True)
                args.out.expanduser().write_text(rendered, encoding="utf-8")
            if args.json_out is not None:
                args.json_out.expanduser().parent.mkdir(parents=True, exist_ok=True)
                args.json_out.expanduser().write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
            sys.stdout.write(rendered)
            return 0

    if args.command == "bench-frozen":
        report = evaluate_rawmemory_bench(args.suite, engine_label=args.engine_label)
        rendered = (
            render_frozen_markdown(report)
            if args.format == "markdown"
            else report.model_dump_json(indent=2) + "\n"
        )
        if args.out is not None:
            args.out.expanduser().parent.mkdir(parents=True, exist_ok=True)
            args.out.expanduser().write_text(rendered, encoding="utf-8")
        if args.json_out is not None:
            args.json_out.expanduser().parent.mkdir(parents=True, exist_ok=True)
            args.json_out.expanduser().write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
        if args.baseline is not None and args.baseline.expanduser().is_file():
            base = json.loads(args.baseline.expanduser().read_text(encoding="utf-8"))
            diff = compute_benchmark_diff(report.model_dump(), base)
            sys.stderr.write(f"Baseline diff: {json.dumps(diff)}\n")
        sys.stdout.write(rendered)
        return 0 if report.overall_pass_rate >= 1.0 and report.integrity_verified else 1

    if args.command == "bench-v2":
        try:
            arms = _parse_bench_v2_arms(args.arms)
        except argparse.ArgumentTypeError as exc:
            parser.error(str(exc))
        v2_report = evaluate_bench_v2(
            args.suite,
            arms=arms,
            include_work_state=not args.skip_work_state,
        )
        md_text = render_bench_v2_markdown(v2_report)
        json_text = v2_report.model_dump_json(indent=2) + "\n"
        if args.output_json is not None:
            atomic_write_text(args.output_json.expanduser(), json_text)
        if args.output_md is not None:
            atomic_write_text(args.output_md.expanduser(), md_text)
        sys.stdout.write(md_text if args.format == "markdown" else json_text)
        if not v2_report.safety_gates_passed:
            failed_safety = [
                g.gate_id for g in v2_report.release_gates if g.category == "safety" and not g.passed
            ]
            sys.stderr.write(
                f"bench-v2 FAILED hard safety gate(s): {', '.join(failed_safety) or 'work_state_safety'}\n"
            )
            return 1
        if args.strict_gates and not v2_report.strict_gates_passed:
            failed_strict = [g.gate_id for g in v2_report.release_gates if not g.passed]
            sys.stderr.write(
                f"bench-v2 FAILED strict release gate(s): {', '.join(failed_strict)}\n"
            )
            return 1
        return 0

    if args.command == "bench-personal":
        if args.min_pass_rate is not None and not 0 <= args.min_pass_rate <= 1:
            parser.error("--min-pass-rate must be between 0 and 1")
        bpath = args.bench or default_personal_bench_path(args.data_dir)
        eval_kwargs: dict[str, object] = {
            "bench_path": bpath,
            "engine_label": args.engine_label,
            "surface": args.surface,
            "full_corpus_audit": args.full_corpus_audit,
        }
        if args.embed_model is not None:
            eval_kwargs["embed_model"] = args.embed_model
        report = evaluate_personal_golden_set(args.data_dir, **eval_kwargs)  # type: ignore[arg-type]
        failures = personal_gate_failures(
            report, release=args.release_gate, min_pass_rate=args.min_pass_rate
        )
        if args.aggregate_only:
            public = personal_aggregate(report)
            public["gate_failures"] = failures
            rendered = json_out = json.dumps(public, indent=2) + "\n"
        else:
            json_out = report.model_dump_json(indent=2) + "\n"
            rendered = render_personal_markdown(report) if args.format == "markdown" else json_out
        if args.out is not None:
            args.out.expanduser().parent.mkdir(parents=True, exist_ok=True)
            args.out.expanduser().write_text(rendered, encoding="utf-8")
        if args.json_out is not None:
            args.json_out.expanduser().parent.mkdir(parents=True, exist_ok=True)
            args.json_out.expanduser().write_text(json_out, encoding="utf-8")
        sys.stdout.write(rendered)
        if failures:
            sys.stderr.write("Personal benchmark failed " + ", ".join(failures) + "\n")
        return 1 if failures else 0

    if args.command == "bench-personal-scaffold-v2":
        target = args.out or default_personal_bench_v2_path(args.data_dir)
        try:
            result = scaffold_personal_bench_v2(
                args.data_dir,
                out_path=target,
                overwrite=bool(args.force),
                embed_model=args.embed_model,
            )
        except (ValueError, FileExistsError, FileNotFoundError, RuntimeError) as exc:
            sys.stderr.write(f"bench-personal-scaffold-v2 failed: {exc}\n")
            return 1
        sys.stdout.write(json.dumps(result["summary"], indent=2) + "\n")
        return 0

    if args.command == "bench-e2e":
        ds_path = args.dataset or (
            default_manifest_path().parent / "fixtures" / "convomem_smoke.json"
        )
        e2e_report = evaluate_e2e_convomem(
            ds_path,
            engine_label=args.engine_label,
            use_semantic=args.semantic,
            embed_model=args.embed_model,
            allow_llm_judge=not args.no_llm_judge,
        )
        payload = e2e_report.model_dump_json(indent=2) + "\n"
        if args.json_out is not None:
            args.json_out.expanduser().parent.mkdir(parents=True, exist_ok=True)
            args.json_out.expanduser().write_text(payload, encoding="utf-8")
        sys.stdout.write(payload)
        return 0

    if args.command == "bench-e2e-academic":
        if args.acad_action == "reader-report":
            return run_reader_report(args)
        if args.acad_action == "preflight":
            pack = args.pack_dir
            if args.blind_copy is not None:
                blind_copy(pack, args.blind_copy, suite=args.suite)
                pack = args.blind_copy
            result = audit_pack(
                pack, suite=args.suite, expected_count=args.expected_count, dataset=args.dataset
            )
            rendered = json.dumps(result, indent=2) + "\n"
            if args.json_out is not None:
                atomic_write_text(args.json_out.expanduser(), rendered, mode=0o600)
            sys.stdout.write(rendered)
            return int(bool(result["labeled_item_ids"] or result["labeled_session_ids"]))
        if args.acad_action == "prepare":
            cache_dir = args.cache_dir.expanduser()
            manifest = load_manifest()
            info = manifest["suites"][args.suite]
            ds_path = args.dataset or (Path(args.cache_dir).expanduser() / info["filename"])
            if args.suite == "locomo":
                meta = prepare_locomo_e2e_pack(
                    ds_path,
                    args.out_dir,
                    embed_cache_path=cache_dir / "embed_cache.sqlite3",
                    self_curate_cache_dir=cache_dir / "self_curated",
                    mode=args.mode,
                    limit_convs=args.limit,
                    stratified_per_cat=args.stratified_per_cat,
                    use_semantic=True,
                    use_reranker=not args.no_rerank,
                    self_curate_llm=bool(args.self_curate_llm),
                )
            else:
                meta = prepare_longmemeval_e2e_pack(
                    ds_path,
                    args.out_dir,
                    embed_cache_path=cache_dir / "embed_cache.sqlite3",
                    split_name=args.suite,
                    limit_questions=args.limit,
                    stratified_per_cat=args.stratified_per_cat,
                    use_semantic=True,
                    use_reranker=not args.no_rerank,
                )
            from context_hub.atomic_io import atomic_write_json

            atomic_write_json(args.out_dir / "pack_meta.json", {
                k:v for k,v in meta.items() if k not in ("reader_inputs","gold_key")
            })
            sys.stdout.write(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
            return 0
        if args.acad_action == "run":
            if args.expected_count is not None:
                audit_pack(args.pack_dir, suite=args.suite, expected_count=args.expected_count)
            r_out, j_out, r_mod, j_mod = run_api_reader_and_judge(
                args.pack_dir,
                suite=args.suite,
                reader_model=args.reader_model,
                judge_model=args.judge_model,
                base_url=args.base_url,
                concurrency=args.concurrency,
                agentic_dataset_path=args.agentic_dataset,
            )
            rep = score_academic_e2e(
                args.pack_dir,
                suite=args.suite,
                engine_label=args.engine_label,
                reader_model=r_mod,
                judge_model=j_mod,
                reader_outputs_path=r_out,
                judge_outputs_path=j_out,
            )
            md = render_academic_e2e_markdown(rep)
            if args.out is not None:
                args.out.expanduser().parent.mkdir(parents=True, exist_ok=True)
                args.out.expanduser().write_text(md, encoding="utf-8")
            if args.json_out is not None:
                args.json_out.expanduser().parent.mkdir(parents=True, exist_ok=True)
                args.json_out.expanduser().write_text(rep.model_dump_json(indent=2) + "\n", encoding="utf-8")
            sys.stdout.write(md)
            return 0
        if args.acad_action == "score":
            rep = score_academic_e2e(
                args.pack_dir,
                suite=args.suite,
                engine_label=args.engine_label,
                reader_model=args.reader_model,
                judge_model=args.judge_model,
            )
            md = render_academic_e2e_markdown(rep)
            if args.out is not None:
                args.out.expanduser().parent.mkdir(parents=True, exist_ok=True)
                args.out.expanduser().write_text(md, encoding="utf-8")
            if args.json_out is not None:
                args.json_out.expanduser().parent.mkdir(parents=True, exist_ok=True)
                args.json_out.expanduser().write_text(rep.model_dump_json(indent=2) + "\n", encoding="utf-8")
            sys.stdout.write(md)
            return 0

    if args.command == "workbench":
        return _run_workbench_command(args)

    if args.command == "debug-summary":
        summary = summarize_adjudications(args.data_dir)
        sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        return 0

    if args.command == "diagnostics-tail":
        from context_hub.diagnostics_log import summarize_recent_incidents

        report = summarize_recent_incidents(
            args.data_dir,
            since_minutes=args.minutes,
            limit_events=args.limit,
            severity=args.severity,
            component=args.component,
        )
        if args.json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        else:
            sc = report["severity_counts"]
            sys.stdout.write(
                f"[ai-diagnostics] window={report['window_minutes']}m events={report['total_events']} "
                f"incidents={report['incident_count']} err={sc.get('error', 0)} warn={sc.get('warn', 0)}\n"
            )
            for inc in report["incidents"]:
                dur = f" max={inc['max_dur_ms']}ms" if inc.get("max_dur_ms") is not None else ""
                path = f" {inc['path']}" if inc.get("path") else ""
                sys.stdout.write(
                    f"  - [{inc['sev']}] x{inc['count']} {inc['comp']}/{inc['ev']}{path}{dur} | {inc['latest_detail']}\n"
                )
        return 0

    if args.command == "plugin":
        if args.plugin_action == "scaffold":
            res = PluginManager.scaffold_plugin(
                args.target_dir,
                plugin_id=args.plugin_id,
                name=args.name,
                source_namespace=args.source_namespace,
                author=args.author,
            )
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            return 0
        if args.plugin_action == "validate":
            res = PluginManager.validate_plugin_dir(args.plugin_dir)
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            return 0 if res.get("ok") else 1
        if args.plugin_action == "verify":
            res = verify_plugin_conformance(args.plugin_dir, run_fixture_sync=not args.no_sandbox)
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            return 0 if res.get("ok") else 1
        if args.plugin_action == "pack":
            res = PluginManager.pack_plugin_dir(args.plugin_dir, args.out_dir)
            sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
