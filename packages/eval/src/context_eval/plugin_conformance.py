"""Automated Conformance, Security & Sandboxed Idempotency Harness for Raw Memory Connector Plugins.

Used by:
  - CLI: `raw-memory-eval plugin verify <plugin_dir>`
  - Workbench API: `POST /api/plugins/verify`
  - CI workflows in community connector repositories

Enforces 5 objective gates:
  1. Manifest schema & namespace safety (cannot hijack active core channels)
  2. Static security & hygiene scan (no hardcoded secrets, personal home paths, or path traversal)
  3. Script syntax verification (`py_compile` for `.py`, `bash -n` for `.sh`)
  4. Live sandboxed ingestion against an ephemeral local HubStore (`RawEventIn` v2 validation,
     namespace isolation, and fail-closed `default_privacy` compliance)
  5. 2-pass idempotency verification (`created == 0` on immediate re-sync)
"""

from __future__ import annotations

import json
import py_compile
import re
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from context_hub.atomic_io import ensure_valid_tempdir
from context_hub.models import RawEventIn
from context_hub.store import HubStore

from .plugin_manager import (
    ACTIVE_CORE_NAMESPACES,
    ConnectorManifest,
    PluginManager,
    build_sanitized_plugin_env,
)

_ACTIVE_CORE_NAMESPACES = ACTIVE_CORE_NAMESPACES
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-[A-Za-z0-9_-]{24,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
)
_PERSONAL_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|C:\\\\Users\\\\[A-Za-z0-9._-]+\\\\)")
_SCAN_SKIP_DIRS = frozenset({".git", ".build", "__pycache__", "dist", ".pytest_cache", "node_modules"})
_TEXT_SUFFIXES = frozenset({".py", ".sh", ".json", ".md", ".txt", ".yml", ".yaml", ".js", ".ts", ".swift", ".toml"})


class _SandboxIngestServer:
    """Ephemeral localhost HTTP server backed by an isolated temporary HubStore."""

    def __init__(self, hub_dir: Path) -> None:
        self.store = HubStore(hub_dir)
        self.ingested_events: list[dict[str, Any]] = []
        self.batch_results: list[dict[str, Any]] = []
        self.validation_errors: list[str] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/api/v2/health"):
                    self._send_json(200, {
                        "status": "ok", "service": "conformance-sandbox", "device_bound_supported": True,
                    })
                elif self.path.startswith("/api/channels/chat/sessions/known"):
                    self._send_json(200, {"sessions": [], "count": 0})
                else:
                    self._send_json(404, {"detail": "Not found in sandbox"})

            def do_POST(self) -> None:  # noqa: N802
                if not self.path.startswith("/api/v2/events/batch"):
                    self._send_json(404, {"detail": "Unsupported sandbox endpoint"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(min(length, 16 * 1024 * 1024))
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    events_raw = payload.get("events")
                    if not isinstance(events_raw, list):
                        raise ValueError("Payload must contain 'events' list")
                    models = [RawEventIn.model_validate(item) for item in events_raw]
                except Exception as exc:
                    with parent._lock:
                        parent.validation_errors.append(str(exc))
                    self._send_json(422, {"detail": str(exc)})
                    return

                res = parent.store.ingest_batch(models)
                with parent._lock:
                    parent.ingested_events.extend(events_raw)
                    parent.batch_results.append(res)
                self._send_json(201, res)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.store.close()


def _resolve_action_cmd(
    src: Path,
    command: list[str],
    args: list[str],
    *,
    workbench_url: str,
    data_dir: Path,
    config_path: Path,
    state_dir: Path | None = None,
    source_namespace: str = "",
) -> list[str]:
    repl = {
        "{plugin_dir}": str(src),
        "{data_dir}": str(data_dir),
        "{config_path}": str(config_path),
        "{workbench_url}": workbench_url,
        "{state_dir}": str(state_dir) if state_dir is not None else str(data_dir),
        "{source_namespace}": source_namespace,
    }
    full: list[str] = []
    for tok in [*command, *args]:
        t = tok
        for k, v in repl.items():
            t = t.replace(k, v)
        full.append(t)
    if full and not Path(full[0]).is_absolute() and (src / full[0]).exists():
        full[0] = str((src / full[0]).resolve())
    return full


def verify_plugin_conformance(
    source_dir: Path,
    *,
    run_fixture_sync: bool = True,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Run static validation, security/syntax checks, and live sandboxed 2-pass idempotency conformance."""
    src = Path(source_dir).expanduser().resolve()
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    warnings: list[str] = []
    metrics: dict[str, Any] = {}

    def _record(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            errors.append(f"[{name}] {detail}")

    # 1. Manifest & Schema validation
    base_val = PluginManager.validate_plugin_dir(src)
    warnings.extend(base_val.get("warnings") or [])
    if not base_val["ok"] or not base_val.get("manifest"):
        for err in base_val.get("errors") or ["Invalid manifest.json"]:
            _record("manifest_schema", False, err)
        return {"ok": False, "checks": checks, "errors": errors, "warnings": warnings, "metrics": metrics}

    manifest = ConnectorManifest.model_validate(base_val["manifest"])
    if manifest.source_namespace in _ACTIVE_CORE_NAMESPACES:
        _record(
            "namespace_policy",
            False,
            f"source_namespace '{manifest.source_namespace}' conflicts with a built-in active core channel",
        )
    else:
        _record("manifest_schema", True, f"{manifest.id} v{manifest.version} ({manifest.source_namespace})")

    # 1b. Protocol v2 Contract Validation (`consumption_mode`, TTL, body cap, rate cap)
    metrics["schema_version"] = manifest.schema_version
    metrics["consumption_mode"] = manifest.consumption_mode
    metrics["default_ttl_hours"] = manifest.default_ttl_hours
    metrics["max_body_chars"] = manifest.max_body_chars
    metrics["rate_cap_per_sync"] = manifest.rate_cap_per_sync
    if manifest.consumption_mode == "live_state" and manifest.default_ttl_hours is None:
        warnings.append(
            "consumption_mode='live_state' 建议在 manifest.json 设置 default_ttl_hours 或在事件上显式写入 valid_until"
        )
    _record(
        "protocol_v2_contract",
        True,
        f"mode={manifest.consumption_mode} max_body_chars={manifest.max_body_chars} rate_cap={manifest.rate_cap_per_sync}",
    )

    # 2. Static security, path-traversal, and syntax checks
    sec_issues: list[str] = []
    py_checked = 0
    sh_checked = 0
    for act in manifest.actions:
        for tok in [*act.command, *act.args]:
            if ".." in Path(tok).parts:
                sec_issues.append(f"action '{act.id}' contains path traversal token: {tok}")
    if manifest.daemon is not None:
        for tok in [*manifest.daemon.command, *manifest.daemon.args]:
            if ".." in Path(tok).parts:
                sec_issues.append(f"daemon contains path traversal token: {tok}")

    for item in sorted(src.rglob("*")):
        rel = item.relative_to(src)
        if any(part in _SCAN_SKIP_DIRS for part in rel.parts) or not item.is_file():
            continue
        if item.suffix.lower() in _TEXT_SUFFIXES and item.stat().st_size <= 2 * 1024 * 1024:
            text = item.read_text(encoding="utf-8", errors="ignore")
            for label, pat in _SECRET_PATTERNS:
                if pat.search(text):
                    sec_issues.append(f"{rel}: potential hardcoded secret ({label})")
            if _PERSONAL_PATH_RE.search(text):
                sec_issues.append(f"{rel}: hardcoded personal home path detected")
        if item.suffix == ".py":
            try:
                py_compile.compile(str(item), doraise=True)
                py_checked += 1
            except py_compile.PyCompileError as exc:
                sec_issues.append(f"{rel}: Python syntax error: {exc.msg}")
        elif item.suffix == ".sh" and shutil.which("bash"):
            proc = subprocess.run(["bash", "-n", str(item)], capture_output=True, text=True, check=False)
            sh_checked += 1
            if proc.returncode != 0:
                sec_issues.append(f"{rel}: shell syntax error: {(proc.stderr or proc.stdout).strip()[:200]}")

    metrics["py_files_checked"] = py_checked
    metrics["sh_files_checked"] = sh_checked
    if sec_issues:
        _record("security_and_syntax", False, "; ".join(sec_issues))
    else:
        _record("security_and_syntax", True, f"0 leaks/traversal issues ({py_checked} .py, {sh_checked} .sh checked)")

    # 3. Ephemeral local Hub 2-pass sync conformance & idempotency check
    #    Fail-fast: NEVER execute dynamic scripts if static security/syntax/namespace gates failed!
    sync_action = next(
        (a for a in manifest.actions if a.id in {"sync", "sync_now", "sync_once"}),
        None,
    )
    fixture_dir = src / "fixtures"
    if run_fixture_sync and errors:
        checks.append(
            {
                "name": "sandbox_sync",
                "ok": False,
                "skipped": True,
                "detail": "已阻止动态执行：请先修复静态安全/语法/命名空间错误",
            }
        )
    elif run_fixture_sync and sync_action is not None:
        ensure_valid_tempdir()
        with tempfile.TemporaryDirectory(prefix="rm_plugin_conformance_") as tmp_str:
            tmp_hub = Path(tmp_str)
            sandbox = _SandboxIngestServer(tmp_hub)
            sandbox.start()
            try:
                cfg_path = tmp_hub / "plugin_configs" / f"{manifest.id}.json"
                cfg_path.parent.mkdir(parents=True, exist_ok=True)
                state_dir = tmp_hub / "plugin_state" / manifest.id
                state_dir.mkdir(parents=True, exist_ok=True)
                cmd = _resolve_action_cmd(
                    src,
                    sync_action.command,
                    sync_action.args,
                    workbench_url=sandbox.base_url,
                    data_dir=tmp_hub,
                    config_path=cfg_path,
                    state_dir=state_dir,
                    source_namespace=manifest.source_namespace,
                )
                extra_env = {"RAW_MEMORY_CONFORMANCE_FIXTURE": "1"}
                if fixture_dir.is_dir():
                    extra_env["RAW_MEMORY_FIXTURE_DIR"] = str(fixture_dir)
                env = build_sanitized_plugin_env(
                    data_dir=tmp_hub,
                    workbench_url=sandbox.base_url,
                    plugin_dir=src,
                    config_path=cfg_path,
                    state_dir=state_dir,
                    plugin_privacy=manifest.default_privacy,
                    plugin_device_bound=manifest.default_device_bound,
                    passthrough_keys=manifest.env_passthrough,
                    extra=extra_env,
                )

                # Pass 1: Initial sync
                p1 = subprocess.run(
                    cmd,
                    cwd=str(src),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                if p1.returncode != 0:
                    _record(
                        "sandbox_sync_pass1",
                        False,
                        f"exit={p1.returncode} stderr={(p1.stderr or p1.stdout).strip()[:280]}",
                    )
                else:
                    created_p1 = sum(int(r.get("created") or 0) for r in sandbox.batch_results)
                    metrics["pass1_events_received"] = len(sandbox.ingested_events)
                    metrics["pass1_created"] = created_p1
                    if sandbox.validation_errors:
                        _record("sandbox_schema", False, "; ".join(sandbox.validation_errors[:3]))
                    elif fixture_dir.is_dir() and created_p1 == 0:
                        _record("sandbox_sync_pass1", False, "Fixture sync succeeded but ingested 0 events")
                    else:
                        _record(
                            "sandbox_sync_pass1",
                            True,
                            f"ingested {created_p1} events via /api/v2/events/batch",
                        )

                    # Verify namespace isolation & fail-closed privacy compliance
                    ns_bad = [
                        e.get("source")
                        for e in sandbox.ingested_events
                        if str(e.get("source") or "") != manifest.source_namespace
                    ]
                    if ns_bad:
                        _record(
                            "namespace_isolation",
                            False,
                            f"Events emitted outside declared source_namespace '{manifest.source_namespace}': {sorted(set(map(str, ns_bad)))}",
                        )
                    elif sandbox.ingested_events:
                        _record("namespace_isolation", True, f"All events use '{manifest.source_namespace}'")

                    # If manifest declares local_only default, fixture sync MUST NOT emit shareable events!
                    if manifest.default_privacy == "local_only" and sandbox.ingested_events:
                        leaked = [
                            (e.get("provenance") or {}).get("source_id")
                            for e in sandbox.ingested_events
                            if str((e.get("privacy") or {}).get("tier") or "shareable") != "local_only"
                        ]
                        if leaked:
                            _record(
                                "privacy_default",
                                False,
                                f"Plugin declares default_privacy=local_only but emitted non-local_only events: {leaked[:3]}",
                            )
                        else:
                            _record("privacy_default", True, "All events obey default_privacy=local_only")

                    if manifest.default_device_bound and sandbox.ingested_events:
                        missing = sum(
                            (event.get("privacy") or {}).get("device_bound") is not True
                            for event in sandbox.ingested_events
                        )
                        _record(
                            "device_bound", not missing,
                            f"{missing} events missing the declared device boundary",
                        )

                    # Verify non-empty signal hygiene & rate/body bounds
                    if sandbox.ingested_events:
                        empty_signal_ids: list[str] = []
                        oversized_ids: list[str] = []
                        for ev_raw in sandbox.ingested_events:
                            c_obj = ev_raw.get("content") if isinstance(ev_raw.get("content"), dict) else {}
                            ex_txt = " ".join(
                                str(x.get("text") or "").strip()
                                for x in (c_obj.get("excerpts") or [])
                                if isinstance(x, dict)
                            ).strip()
                            title_s = str(c_obj.get("title") or "").strip()
                            body_s = str(
                                c_obj.get("text")
                                or c_obj.get("transcript")
                                or c_obj.get("summary")
                                or ex_txt
                                or ""
                            ).strip()
                            sid_lbl = str((ev_raw.get("provenance") or {}).get("source_id") or "?")
                            if not title_s and not body_s:
                                empty_signal_ids.append(sid_lbl)
                            if len(body_s) > manifest.max_body_chars:
                                oversized_ids.append(sid_lbl)
                        if empty_signal_ids:
                            _record(
                                "signal_hygiene",
                                False,
                                f"Emitted empty-signal events with blank title & body: {empty_signal_ids[:3]}",
                            )
                        elif len(sandbox.ingested_events) > manifest.rate_cap_per_sync:
                            _record(
                                "signal_hygiene",
                                False,
                                f"Emitted {len(sandbox.ingested_events)} events in one sync (exceeds rate_cap_per_sync={manifest.rate_cap_per_sync})",
                            )
                        else:
                            if oversized_ids:
                                warnings.append(
                                    f"有 {len(oversized_ids)} 条事件正文超过 max_body_chars={manifest.max_body_chars}，建议截断或分块"
                                )
                            _record(
                                "signal_hygiene",
                                True,
                                f"All {len(sandbox.ingested_events)} events carry non-empty signal within rate_cap={manifest.rate_cap_per_sync}",
                            )

                    # Pass 2: Immediate re-sync MUST be 100% idempotent (created == 0 and updated == 0)
                    prev_batches = len(sandbox.batch_results)
                    p2 = subprocess.run(
                        cmd,
                        cwd=str(src),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=timeout_s,
                        check=False,
                    )
                    created_p2 = sum(int(r.get("created") or 0) for r in sandbox.batch_results[prev_batches:])
                    updated_p2 = sum(int(r.get("updated") or 0) for r in sandbox.batch_results[prev_batches:])
                    metrics["pass2_created"] = created_p2
                    metrics["pass2_updated"] = updated_p2
                    if p2.returncode != 0:
                        _record("idempotency_pass2", False, f"Pass 2 failed with exit={p2.returncode}")
                    elif created_p2 != 0 or updated_p2 != 0:
                        _record(
                            "idempotency_pass2",
                            False,
                            f"Non-idempotent sync: Pass 2 created={created_p2}, updated={updated_p2} (expected 0/0)",
                        )
                    else:
                        _record("idempotency_pass2", True, "2nd sync created 0 duplicates and 0 spurious updates")

                    # Pass 3: Verify content_hash update contract when an existing event's content changes
                    if sandbox.ingested_events:
                        sample_ev = json.loads(json.dumps(sandbox.ingested_events[0]))
                        # This edit is a third observation. Reusing the first poll's
                        # timestamp would correctly be rejected as an out-of-order replay.
                        sample_ev["t_observed"] = time.time_ns() // 1_000_000
                        c_mut = sample_ev.setdefault("content", {})
                        orig_text = str(c_mut.get("text") or c_mut.get("summary") or c_mut.get("title") or "")
                        c_mut["text"] = f"{orig_text}\n[conformance-v2-content-hash-update]".strip()
                        prov_mut = sample_ev.setdefault("provenance", {})
                        prov_mut.pop("content_hash", None)
                        prov_mut.pop("source_hash", None)
                        upd_res = sandbox.store.ingest_event(RawEventIn.model_validate(sample_ev))
                        metrics["content_hash_update_status"] = upd_res.get("status")
                        if upd_res.get("status") == "updated":
                            _record(
                                "content_hash_upsert",
                                True,
                                "Modified event content triggers in-place content_hash update (status=updated)",
                            )
                        else:
                            _record(
                                "content_hash_upsert",
                                False,
                                f"Expected status='updated' on modified content, got {upd_res.get('status')!r}",
                            )
            finally:
                sandbox.stop()
    elif run_fixture_sync:
        warnings.append("插件未声明可测试的 sync action，跳过沙箱同步幂等校验")

    return {
        "ok": len(errors) == 0,
        "plugin_id": manifest.id,
        "version": manifest.version,
        "source_namespace": manifest.source_namespace,
        "checks": checks,
        "errors": errors,
        "warnings": warnings,
        "metrics": metrics,
    }
