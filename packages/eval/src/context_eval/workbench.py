"""Interactive Human-in-the-Loop Memory Testing & Debugging Workbench (`raw-memory-eval workbench`).

Starts a localhost-only FastAPI debug studio allowing the user to directly inspect, test,
and adjudicate Raw Memory:
  1. Project Profiles: static entity registry (official product name, repos, domains,
     live status pointers, repo-local tech notes) cleanly separated from personal memories.
  2. Compression Fidelity, Exchange-Pair Provenance & Human Adjudication: inspect compressed
     Decisions/Memories side-by-side with full Q&A Exchange Context Windows (`±1` turns),
     unsupported-claim highlights, and Anti-Noise flags.
  3. Omitted High-Signal Turn Review: inspect user turns dropped during compression (with Q&A
     context) and mark `must_capture` vs `safe_to_skip`.
  4. Live Retrieval & Context Pack Debugger: run arbitrary natural-language queries against
     the real `HubStore`, inspect exactly what an Agent sees (Project Profiles, Active Decisions,
     Memories, Episodes, Direct Raw Matches, Suppressed Superseded items, token cost, latency),
     and save rated queries into a personal regression test suite (`human_queries.jsonl`).
  5. Public Benchmark Scorecard & Failure Case Explorer: browse LoCoMo / LongMemEval results
     and inspect failure samples.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Any, Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from context_hub import remote_mcp as _remote_mcp_mod
from context_hub.atomic_io import atomic_write_json
from context_hub.diagnostics_log import normalize_api_path, scrub_diagnostic_text
from context_hub.models import now_ms
from context_hub.store import HubStore
from context_hub.tokenizer import fts_match_query

from .fidelity import inspect_compression_fidelity
from .frozen_bench import (
    compute_benchmark_diff,
    default_frozen_suite_path,
    default_personal_bench_path,
    evaluate_personal_golden_set,
    evaluate_rawmemory_bench,
)
from .plugin_manager import PluginManager
from .security import LocalhostSecurityMiddleware
from .telemetry import build_telemetry_router
from .ui_nudges import build_ui_nudges_router
from .workbench_channels_vault import build_channels_and_vault_router
from .workbench_diagnostics import WorkbenchDiagnosticsMiddleware, build_diagnostics_router
from .workbench_dream import build_dream_router
from .workbench_feed_diffs import build_feed_diffs_router
from .workbench_knowledge import build_knowledge_router
from .workbench_md_memory import build_md_memory_router
from .workbench_memory_atlas import register_memory_atlas_routes
from .workbench_skills_onboarding import build_skills_and_onboarding_router
from .workbench_todos import build_todo_router
from .workbench_todos import service as todo_service

try:
    from .workbench_connect import build_connect_router
except ImportError:
    build_connect_router = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

VerdictType = Literal[
    "accurate",
    "over_extrapolated",
    "incomplete_citation",
    "wrong_supersession",
    "stale",
    "wrong_scope",
    "noise",
    "must_capture",
    "safe_to_skip",
    "annotated",
]
QueryRating = Literal["good", "missed_info", "stale_leak", "noisy"]


_MAX_EVAL_JSONL_BYTES = 4 * 1024 * 1024
_MAX_EVAL_JSONL_RECORDS = 10_000


class AdjudicationIn(BaseModel):
    target_kind: Literal["decision", "memory", "episode", "omitted_turn"]
    target_id: str = Field(..., min_length=1, max_length=256)
    verdict: VerdictType
    note: str = Field(default="", max_length=4000)
    project: str | None = Field(default=None, max_length=128)
    snapshot_summary: str = Field(default="", max_length=1000)


class DebugQueryIn(BaseModel):
    query: str = Field(..., max_length=4000)
    project: str | None = Field(default=None, max_length=128)
    max_tokens: int = Field(default=2500, ge=400, le=12000)
    limit: int = Field(default=10, ge=1, le=30)


class QueryFeedbackIn(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    project: str | None = Field(default=None, max_length=128)
    rating: QueryRating
    expected_note: str = Field(default="", max_length=4000)
    returned_decision_ids: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list, max_length=100
    )
    returned_memory_ids: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list, max_length=100
    )
    returned_raw_ids: list[Annotated[str, Field(max_length=128)]] = Field(
        default_factory=list, max_length=100
    )
    latency_ms: float = Field(default=0.0, ge=0.0, le=600_000.0)
    approx_tokens: int = Field(default=0, ge=0, le=1_000_000)


def _eval_dir(data_dir: Path) -> Path:
    d = Path(data_dir).expanduser() / "eval"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _read_jsonl_bounded(
    path: Path,
    *,
    max_bytes: int = _MAX_EVAL_JSONL_BYTES,
    max_records: int = _MAX_EVAL_JSONL_RECORDS,
) -> list[dict[str, Any]]:
    """Read tail-bounded JSONL records safely (`O_NOFOLLOW`, regular file only, bounded RAM)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return []
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            truncated = False
            if st.st_size > max_bytes:
                fh.seek(st.st_size - max_bytes)
                truncated = True
            raw = fh.read(max_bytes)
    finally:
        if fd >= 0:
            os.close(fd)

    if truncated:
        nl = raw.find(b"\n")
        raw = raw[nl + 1 :] if nl != -1 else b""

    rows: deque[dict[str, Any]] = deque(maxlen=max_records)
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return list(rows)


def _append_jsonl_locked(path: Path, record: dict[str, Any]) -> None:
    """Append one JSONL record under `flock` with `O_NOFOLLOW` and `0o600` permissions."""
    if path.is_symlink():
        raise OSError("Refusing to append to symlinked evaluation log")
    encoded = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("Evaluation log target is not a regular file")
        if hasattr(os, "fchmod"):
            with suppress(OSError):
                os.fchmod(fd, 0o600)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            view = memoryview(encoded)
            written = 0
            while written < len(encoded):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("Short write appending evaluation log")
                written += n
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def load_adjudications(data_dir: Path) -> dict[str, dict[str, Any]]:
    """Load latest human adjudication per `(target_kind, target_id)` from JSONL."""
    path = _eval_dir(data_dir) / "human_adjudications.jsonl"
    latest: dict[str, dict[str, Any]] = {}
    for obj in _read_jsonl_bounded(path):
        key = f"{obj.get('target_kind')}:{obj.get('target_id')}"
        latest[key] = obj
    return latest


def append_adjudication(data_dir: Path, payload: AdjudicationIn) -> dict[str, Any]:
    path = _eval_dir(data_dir) / "human_adjudications.jsonl"
    record = {
        **payload.model_dump(),
        "recorded_at_ms": now_ms(),
    }
    _append_jsonl_locked(path, record)
    return record


def load_query_feedback(data_dir: Path) -> list[dict[str, Any]]:
    path = _eval_dir(data_dir) / "human_queries.jsonl"
    rows = _read_jsonl_bounded(path)
    return list(reversed(rows))


def append_query_feedback(data_dir: Path, payload: QueryFeedbackIn) -> dict[str, Any]:
    path = _eval_dir(data_dir) / "human_queries.jsonl"
    record = {
        **payload.model_dump(),
        "recorded_at_ms": now_ms(),
    }
    _append_jsonl_locked(path, record)
    return record


def summarize_adjudications(data_dir: Path) -> dict[str, Any]:
    latest = load_adjudications(data_dir)
    counts: dict[str, int] = {}
    open_fixes: list[dict[str, Any]] = []
    for rec in latest.values():
        v = str(rec.get("verdict") or "unknown")
        counts[v] = counts.get(v, 0) + 1
        if v in {
            "over_extrapolated",
            "incomplete_citation",
            "wrong_supersession",
            "stale",
            "wrong_scope",
            "noise",
            "must_capture",
        }:
            open_fixes.append(rec)
    queries = load_query_feedback(data_dir)
    q_counts: dict[str, int] = {}
    for q in queries:
        r = str(q.get("rating") or "unknown")
        q_counts[r] = q_counts.get(r, 0) + 1
    return {
        "total_adjudicated": len(latest),
        "verdict_counts": counts,
        "open_fix_count": len(open_fixes),
        "open_fixes": open_fixes,
        "latest_by_key": latest,
        "query_feedback_count": len(queries),
        "query_rating_counts": q_counts,
        "recent_queries": queries[:30],
    }


def _discover_benchmark_results(results_dir: Path | None) -> list[dict[str, Any]]:
    candidates: list[Path] = []
    if results_dir and results_dir.is_dir():
        candidates.append(results_dir)
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / "benchmarks" / "results"
        if cand.is_dir() and cand not in candidates:
            candidates.append(cand)
            break

    reports: list[dict[str, Any]] = []
    seen_files: set[str] = set()
    for folder in candidates:
        for jp in sorted(folder.glob("*.json")):
            if jp.name in seen_files:
                continue
            seen_files.add(jp.name)
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
                data["_filename"] = jp.name
                reports.append(data)
            except Exception:
                continue
    return reports


def create_workbench_app(
    data_dir: Path,
    *,
    results_dir: Path | None = None,
    vault_clipboard_backend: Any = None,
    vault_http_transport: Any = None,
    vault_allow_insecure_http_for_test: bool = False,
    vault_allow_private_network_for_test: bool = False,
    enable_plugin_scheduler: bool | None = None,
    allow_collector_probes: bool = True,
    plugin_scheduler_workbench_url: str | None = None,
    allow_ui_nudges_in_test: bool = False,
    ui_nudges_home_dir: Path | None = None,
) -> FastAPI:
    """Create the localhost-only Raw Memory Human-in-the-Loop Debug Workbench FastAPI app."""
    root = Path(data_dir).expanduser()
    store = HubStore(root, initialize_memory=True)
    plugin_mgr = PluginManager(root)
    knowledge_router, knowledge_store, knowledge_scheduler = build_knowledge_router(
        store=store, root=root
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        should_start = (
            enable_plugin_scheduler
            if enable_plugin_scheduler is not None
            else (not bool(os.environ.get("PYTEST_CURRENT_TEST")))
        )
        if should_start:
            wb_url = (
                (plugin_scheduler_workbench_url or "").strip()
                or (os.environ.get("RAW_MEMORY_WORKBENCH_URL") or "").strip()
                or "http://127.0.0.1:8765"
            )
            plugin_mgr.start_background_scheduler(workbench_url=wb_url)
            knowledge_scheduler.start()
            cv_router = getattr(_app.state, "ch_vault_router", None)
            if cv_router is not None and hasattr(cv_router, "schedule_warehouse_warmup"):
                cv_router.schedule_warehouse_warmup()
        try:
            yield
        finally:
            def _stop_remote_mcp_bounded() -> None:
                with suppress(Exception):
                    _remote_mcp_mod._shutdown_all_controllers()

            try:
                import threading as _threading

                t = _threading.Thread(
                    target=_stop_remote_mcp_bounded,
                    name="rm-remote-mcp-shutdown",
                    daemon=True,
                )
                t.start()
                t.join(timeout=1.2)
            except Exception:
                _stop_remote_mcp_bounded()

            cv_router = getattr(_app.state, "ch_vault_router", None)
            if cv_router is not None and hasattr(cv_router, "shutdown_background_tasks"):
                with suppress(Exception):
                    cv_router.shutdown_background_tasks()
            with suppress(Exception):
                knowledge_scheduler.stop()
            with suppress(Exception):
                plugin_mgr.stop_background_scheduler()

    app = FastAPI(title="Raw Memory — Human-in-the-Loop Debug Workbench", lifespan=_lifespan)

    @app.exception_handler(RequestValidationError)
    async def _sanitized_validation_exception_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # Strip `input` and `ctx` so malformed Vault payloads never echo raw secrets/passphrases in 422 responses.
        safe_errors = [
            {
                "type": str(err.get("type") or "value_error"),
                "loc": list(err.get("loc") or ()),
                "msg": str(err.get("msg") or "Invalid input"),
            }
            for err in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": safe_errors})

    @app.exception_handler(sqlite3.OperationalError)
    async def _sqlite_operational_error_handler(
        request: Request, exc: sqlite3.OperationalError
    ) -> JSONResponse:
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            return JSONResponse(
                status_code=503,
                content={"detail": "database_busy", "retryable": True},
                headers={"Retry-After": "2"},
            )
        logger.error(
            "Unhandled sqlite3.OperationalError on %s %s: %s",
            request.method,
            normalize_api_path(request.url.path),
            scrub_diagnostic_text(str(exc), max_len=240),
        )
        return JSONResponse(status_code=500, content={"detail": "database_error"})

    app.state.plugin_mgr = plugin_mgr
    app.state.knowledge_store = knowledge_store
    app.add_middleware(WorkbenchDiagnosticsMiddleware, data_dir=root)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://127.0.0.1:8765",
            "http://localhost:8765",
            "http://127.0.0.1:8741",
            "http://localhost:8741",
        ],
        allow_origin_regex=r"^(chrome-extension://[a-z]{32}|moz-extension://[a-f0-9-]+)$",
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Register LocalhostSecurityMiddleware LAST so it runs OUTERMOST and rejects
    # unauthorized Host/Origin preflights (OPTIONS) before CORSMiddleware responds.
    app.add_middleware(LocalhostSecurityMiddleware)
    ch_vault_router = build_channels_and_vault_router(
        root,
        store,
        plugin_mgr=plugin_mgr,
        allow_collector_probes=allow_collector_probes,
        vault_clipboard_backend=vault_clipboard_backend,
        vault_http_transport=vault_http_transport,
        vault_allow_insecure_http_for_test=vault_allow_insecure_http_for_test,
        vault_allow_private_network_for_test=vault_allow_private_network_for_test,
    )
    app.state.ch_vault_router = ch_vault_router
    app.state.vault_store = getattr(ch_vault_router, "vault_store", None)
    app.state.vault_broker = getattr(ch_vault_router, "vault_broker", None)
    app.include_router(ch_vault_router)
    app.include_router(build_feed_diffs_router(store))
    app.state.todo_handoffs = todo_service(store)
    app.include_router(build_todo_router(app.state.todo_handoffs, source_checks=True, plugins=plugin_mgr))
    app.include_router(build_diagnostics_router(root))
    app.include_router(build_dream_router(store))
    app.include_router(knowledge_router)
    app.include_router(
        build_skills_and_onboarding_router(
            root=root,
            store=store,
            knowledge_store=knowledge_store,
        )
    )
    app.include_router(build_telemetry_router(root=root, store=store))
    app.include_router(
        build_ui_nudges_router(
            root=root,
            store=store,
            allow_in_pytest=allow_ui_nudges_in_test,
            home_dir=ui_nudges_home_dir,
        )
    )
    if build_connect_router is not None:
        app.include_router(build_connect_router(root))
    app.include_router(build_md_memory_router(store=store, root=root))
    register_memory_atlas_routes(app, store=store, root=root)

    @app.get("/", response_class=HTMLResponse)
    def index(modular: bool = False) -> HTMLResponse:
        return HTMLResponse(
            _render_workbench_html(modular=modular),
            headers={"Cache-Control": "no-store, no-cache, must-revalidate",
                     "Content-Security-Policy": "frame-ancestors 'none'"},
        )

    @app.get("/assets/{filename}")
    def workbench_asset(filename: str) -> Response:
        safe = Path(filename).name
        if safe != filename or safe not in {
            "workbench.css",
            *_WORKBENCH_JS_MODULES,
        }:
            raise HTTPException(status_code=404, detail="Asset not found")
        target = _ASSETS_DIR / safe
        if not target.is_file():
            raise HTTPException(status_code=404, detail="Asset not found")
        media = "text/css; charset=utf-8" if safe.endswith(".css") else "application/javascript; charset=utf-8"
        return Response(
            content=target.read_text(encoding="utf-8"),
            media_type=media,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    @app.get("/api/memory/project-profiles")
    def project_profiles(project: str | None = None) -> dict[str, Any]:
        # The owner view only needs its project files, never the full fidelity audit.
        profiles = store.list_project_profiles()
        if project:
            profiles = [p for p in profiles if p["project"] == project]
        return {"project_profiles": profiles}

    @app.get("/api/debug/overview")
    def debug_overview(project: str | None = None) -> dict[str, Any]:
        fidelity = inspect_compression_fidelity(root, include_quotes=True, project=project)
        adjudications = summarize_adjudications(root)
        projects = store.list_projects(agent=True)
        profiles = store.list_project_profiles()
        if project:
            profiles = [p for p in profiles if p["project"] == project]
        return {
            "data_dir": str(root),
            "projects": projects,
            "project_profiles": profiles,
            "fidelity": fidelity.model_dump(),
            "adjudications": adjudications,
        }

    @app.post("/api/debug/adjudicate")
    def post_adjudicate(body: AdjudicationIn) -> dict[str, Any]:
        try:
            saved = append_adjudication(root, body)
        except OSError:
            raise HTTPException(status_code=400, detail="Unable to persist adjudication record") from None
        return {"saved": saved, "summary": summarize_adjudications(root)}

    @app.get("/api/debug/adjudications")
    def get_adjudications() -> dict[str, Any]:
        return summarize_adjudications(root)

    @app.post("/api/debug/query")
    def post_debug_query(body: DebugQueryIn) -> dict[str, Any]:
        q = body.query.strip()
        t0 = time.perf_counter()
        debug_search: dict[str, Any] = {}
        pack = store.get_context_pack(
            query=q,
            project=body.project or None,
            max_tokens=body.max_tokens,
            agent=True,
            record_usage=False,
            _debug_out=debug_search,
            _search_limit=body.limit,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        superseded = [
            d for d in (debug_search.get("decisions") or []) if d.get("status") != "active"
        ]
        return {
            "query": q,
            "project": body.project or None,
            "fts_expression": fts_match_query(q),
            "latency_ms": latency_ms,
            "pack": pack,
            "superseded_filtered_out": superseded,
            "raw_search_hits": debug_search.get("raw_matches") or [],
        }

    @app.post("/api/debug/query-feedback")
    def post_query_feedback(body: QueryFeedbackIn) -> dict[str, Any]:
        try:
            saved = append_query_feedback(root, body)
        except OSError:
            raise HTTPException(status_code=400, detail="Unable to persist query feedback record") from None
        return {"saved": saved, "summary": summarize_adjudications(root)}

    @app.get("/api/debug/benchmarks")
    def get_benchmarks() -> dict[str, Any]:
        all_reports = _discover_benchmark_results(results_dir)
        frozen_saved = next(
            (r for r in all_reports if r.get("_filename") == "rawmemory_bench_v1.json"),
            None,
        )
        public_reports = [
            r for r in all_reports if r.get("_filename") != "rawmemory_bench_v1.json"
        ]
        p_bench = default_personal_bench_path(root)
        p_res_path = _eval_dir(root) / "personal_bench_v1_result.json"
        personal_latest = None
        if p_res_path.is_file():
            try:
                personal_latest = json.loads(p_res_path.read_text(encoding="utf-8"))
            except Exception:
                personal_latest = None
        return {
            "reports": public_reports,
            "frozen": frozen_saved,
            "personal": {
                "configured": p_bench.is_file(),
                "bench_path": str(p_bench),
                "latest": personal_latest,
            },
        }

    @app.post("/api/debug/benchmarks/run-frozen")
    def post_run_frozen_benchmark() -> dict[str, Any]:
        all_reports = _discover_benchmark_results(results_dir)
        baseline = next(
            (r for r in all_reports if r.get("_filename") == "rawmemory_bench_v1.json"),
            None,
        )
        suite_path = default_frozen_suite_path()
        if not suite_path.is_file():
            return {
                "error": f"固定回归基准文件未找到：{suite_path.name}",
                "configured": False,
            }
        try:
            report = evaluate_rawmemory_bench(
                suite_path=suite_path,
                engine_label="raw-memory-v0.5.0-live",
            )
        except json.JSONDecodeError:
            return {
                "error": f"固定回归基准文件格式损坏：{suite_path.name}",
                "configured": False,
            }
        data = report.model_dump()
        diff = compute_benchmark_diff(data, baseline)
        return {"report": data, "diff": diff}

    @app.post("/api/debug/benchmarks/run-personal")
    def post_run_personal_benchmark() -> Any:
        p_bench = default_personal_bench_path(root)
        if not p_bench.is_file():
            return {
                "error": f"Personal golden set not found ({p_bench.name})",
                "configured": False,
            }
        p_res_path = _eval_dir(root) / "personal_bench_v1_result.json"
        prev = None
        if p_res_path.is_file():
            try:
                prev = json.loads(p_res_path.read_text(encoding="utf-8"))
            except Exception:
                prev = None
        try:
            report = evaluate_personal_golden_set(root, bench_path=p_bench)
        except (KeyError, ValueError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            logger.warning(
                "Personal benchmark evaluation failed: %s",
                scrub_diagnostic_text(str(exc), max_len=240),
            )
            return JSONResponse(
                status_code=400,
                content={"ok": False, "error": "个人评测集格式有误：请检查 JSON 结构与必填字段。"},
            )
        data = report.model_dump()
        atomic_write_json(p_res_path, data)
        diff = compute_benchmark_diff(data, prev)
        return {"report": data, "diff": diff}

    return app


_ASSETS_DIR = Path(__file__).resolve().parent / "workbench_assets"
_WORKBENCH_JS_MODULES: tuple[str, ...] = (
    "core.js",
    "knowledge_diagram.js",
    "knowledge.js",
    "today.js",
    "todos.js",
    "memory_graph.js",
    "memory_atlas.js",
    "skills_center.js",
    "agents_plugins.js",
    "onboarding.js",
    "capture_health.js",
    "capture_alerts.js",
    "channels.js",
    "vault.js",
    "debug.js",
    "star_nudge.js",
)


def _render_workbench_html(*, modular: bool = False) -> str:
    """Assemble the Workbench HTML shell from modular static assets under `workbench_assets/`."""
    shell = (_ASSETS_DIR / "index.html").read_text(encoding="utf-8")
    if modular:
        style_block = '<link rel="stylesheet" href="/assets/workbench.css" />'
        script_block = "\n".join(
            f'<script src="/assets/{name}"></script>' for name in _WORKBENCH_JS_MODULES
        )
    else:
        css = (_ASSETS_DIR / "workbench.css").read_text(encoding="utf-8")
        style_block = f"<style>\n{css}</style>"
        chunks = [
            f"// --- workbench_assets/{name} ---\n{(_ASSETS_DIR / name).read_text(encoding='utf-8')}"
            for name in _WORKBENCH_JS_MODULES
        ]
        script_block = "<script>\n" + "\n".join(chunks) + "\n</script>"
    return (
        shell.replace("<!--__WORKBENCH_STYLES__-->", style_block, 1)
        .replace("<!--__WORKBENCH_SCRIPTS__-->", script_block, 1)
    )


# Backward-compatible assembled HTML snapshot for legacy test imports
_WORKBENCH_HTML = _render_workbench_html()
