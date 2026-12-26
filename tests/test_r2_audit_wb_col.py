"""Round 2 audit regression tests for Lane 3: Workbench, Eval & Collectors.

Covers every confirmed P1, P2, and P3 finding in this slice:
  - P1-6: Nested symlink traversal, directory cycles & non-regular files in plugin state migration.
  - P1-7: Core platform neutrality in `frozen_bench.py` + generic neutral IM matching.
  - P1-8: Scope `_LEGACY_SAFE_CONFIG_FILES` strictly to `schema_version == 1`.
  - P1-9: Wire REC-319 multichannel RAM-only secret intake hook in background `DirectHubSink`
          (`collectors/cli.py` + `desktop_setup.run_collect_only_watch()`).
  - P2-5: Retain `rendered_markdown` & `dynamic_tail_markdown` in `bench_v2` stale audit
          (stripping only required raw bullet lines) + oracle-curated mode labeling.
  - P2-6: Prevent `loadDebugOverview` & `loadDebugBenchmarks` in `core.js` from caching HTTP 503.
  - P2-7: `ClipContextCollector` distinguishes proposal delivery success vs transient 503/outage
          and retries pending proposals on unchanged snapshot & raw manifest.
  - P2-8: Preserve `daemon_desired` on superseded legacy plugin if replacement fails before commit.
  - P3-9: `ensure_valid_tempdir()` + env restoration in `desktop_setup.check_sample()` and
          `ensure_valid_tempdir()` in `bench_v2` standalone helpers.
  - P3-10: Re-raise `sqlite3.OperationalError` on plugin privacy/config (and full-text) routes so
           Wave 3H's 503 `database_busy` / sanitized 500 handler applies cleanly.
"""

from __future__ import annotations

import argparse
import hashlib
import http.server
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from context_collectors import cli as collectors_cli
from context_collectors.clipcontext import ClipContextCollector, DiversionOutcome
from context_collectors.runtime import DirectHubSink, HubCheckpointStore, run_collector
from context_eval import bench_v2, desktop_setup, frozen_bench
from context_eval.plugin_manager import ConnectorManifest, PluginManager
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parents[1]
_FROZEN_BENCH_PY = _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "frozen_bench.py"


def _dyn_secret(prefix: str, body: str) -> str:
    return "".join([prefix, body])


def _make_plugin_zip(manifest: dict[str, Any], extra_files: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for rel, data in (extra_files or {}).items():
            zf.writestr(rel, data)
    return buf.getvalue()


def _find_jsdom_node_modules() -> Path | None:
    direct = _REPO_ROOT / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (_REPO_ROOT / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


def _run_jsdom(tmp_path: Path, name: str, script: str) -> dict[str, Any]:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM UI test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / f"{name}_payload.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM {name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert lines, f"Expected JSON summary line from JSDOM {name}"
    return json.loads(lines[-1])


# ---------------------------------------------------------------------------
# P1-6: Nested Symlink Traversal & Cycle Guard in v1 -> v2 Plugin State Migration
# ---------------------------------------------------------------------------


def test_p1_6_plugin_state_migration_blocks_nested_symlinks_cycles_and_special_files(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_p1_6"
    pm = PluginManager(hub_dir)

    outside_secret = tmp_path / "vault_secret_canary.txt"
    outside_secret.write_text("TOP_SECRET_CANARY_DO_NOT_COPY_P1_6", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "leaked.txt").write_text("OUTSIDE_DIR_SECRET_P1_6", encoding="utf-8")

    legacy_manifest = {
        "schema_version": 1,
        "id": "legacy-im-sync",
        "name": "Legacy IM Sync",
        "version": "1.0.0",
        "source_namespace": "im.sample",
    }
    pm.install_from_zip_bytes(_make_plugin_zip(legacy_manifest))

    # Plant symlinked checkpoint.json inside legacy plugin dir
    legacy_pdir = pm._plugin_dir("legacy-im-sync")
    (legacy_pdir / "checkpoint.json").symlink_to(outside_secret)

    # Populate legacy plugin state with benign nested files + malicious nested symlinks, cycles, and FIFO
    legacy_state = pm.resolve_state_dir("legacy-im-sync", create=True)
    (legacy_state / "cursor.json").write_text('{"rev": 7}', encoding="utf-8")
    (legacy_state / "top_escape.txt").symlink_to(outside_secret)
    nested = legacy_state / "sub" / "nested"
    nested.mkdir(parents=True)
    (nested / "ok.txt").write_text("safe-nested-state", encoding="utf-8")
    (legacy_state / "sub" / "secret_link.txt").symlink_to(outside_secret)
    (legacy_state / "sub" / "dir_escape").symlink_to(outside_dir, target_is_directory=True)
    (legacy_state / "sub" / "loop").symlink_to(legacy_state, target_is_directory=True)
    if hasattr(os, "mkfifo"):
        os.mkfifo(legacy_state / "sub" / "hang_pipe")

    # Install v2 replacement plugin superseding legacy-im-sync
    new_manifest = {
        "schema_version": 2,
        "id": "next-im-sync",
        "name": "Next IM Sync",
        "version": "2.0.0",
        "source_namespace": "im.sample",
        "replaces": ["legacy-im-sync"],
    }
    pm.install_from_zip_bytes(_make_plugin_zip(new_manifest))

    new_state = pm.resolve_state_dir("next-im-sync", create=False)
    assert (new_state / "cursor.json").read_text(encoding="utf-8") == '{"rev": 7}'
    assert (new_state / "sub" / "nested" / "ok.txt").read_text(encoding="utf-8") == "safe-nested-state"

    # Symlinks, escaped dirs, cycles, and FIFOs MUST NOT be copied or dereferenced!
    assert not os.path.lexists(new_state / "top_escape.txt")
    assert not os.path.lexists(new_state / "sub" / "secret_link.txt")
    assert not os.path.lexists(new_state / "sub" / "dir_escape")
    assert not os.path.lexists(new_state / "sub" / "loop")
    assert not os.path.lexists(new_state / "sub" / "hang_pipe")
    assert not os.path.lexists(pm._plugin_dir("next-im-sync") / "checkpoint.json")

    for root_dir, _dirs, files in os.walk(new_state, followlinks=False):
        for fname in files:
            fpath = Path(root_dir) / fname
            assert not fpath.is_symlink()
            body = fpath.read_text(encoding="utf-8", errors="ignore")
            assert "TOP_SECRET_CANARY_DO_NOT_COPY_P1_6" not in body
            assert "OUTSIDE_DIR_SECRET_P1_6" not in body


# ---------------------------------------------------------------------------
# P1-7: Core Platform Neutrality in `frozen_bench.py`
# ---------------------------------------------------------------------------


def test_p1_7_frozen_bench_core_platform_neutrality_and_generic_im_matching(tmp_path: Path) -> None:
    forbidden = re.compile(
        r"(?:wechat|微信|com\.tencent\.|feishu|飞书|\blark\b|telegram|\bslack\b)",
        re.IGNORECASE,
    )
    text = _FROZEN_BENCH_PY.read_text(encoding="utf-8")
    m = forbidden.search(text)
    assert m is None, f"Core neutrality violation in frozen_bench.py: matched {m.group(0)!r}"

    # Generic neutral IM matching still covers im, im.*, chat, chat.*, im_chat, and dynamic chat_sources
    for src in ("im", "im.custom", "im.desktop", "im.private", "chat", "chat.room", "im_chat"):
        assert frozen_bench._source_matches_channel(src, "im") is True
    assert frozen_bench._source_matches_channel("custom_messenger", "im", chat_sources={"custom_messenger"}) is True
    assert frozen_bench._source_matches_channel("im.custom_messenger", "custom_messenger") is True
    assert frozen_bench._source_matches_channel("browser", "im") is False
    assert frozen_bench._source_matches_channel("ai_chat", "im") is False

    # Scaffold hints contain zero forbidden third-party brand names
    hub_dir = tmp_path / "hub_p1_7"
    store = HubStore(hub_dir)
    store.ingest_event(
        RawEventIn(
            source="im.sample",
            kind="message",
            t_start=now_ms() - 60_000,
            actor="self",
            content={"title": "Team Sync", "text": "A" * 120},
            provenance=Provenance(connector="sample", source_id="m1"),
            privacy=Privacy(tier="shareable"),
        )
    )
    store.close()
    out_path = tmp_path / "scaffold_v2.json"
    frozen_bench.scaffold_personal_bench_v2(hub_dir, out_path=out_path)
    scaffold_text = out_path.read_text(encoding="utf-8")
    assert forbidden.search(scaffold_text) is None


# ---------------------------------------------------------------------------
# P1-8: Scope `_LEGACY_SAFE_CONFIG_FILES` Strictly to `schema_version == 1`
# ---------------------------------------------------------------------------


def test_p1_8_legacy_safe_config_files_restricted_to_schema_version_1(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_p1_8"
    pm = PluginManager(hub_dir)
    base = {
        "id": "im-connector",
        "name": "IM Connector",
        "version": "1.0.0",
        "source_namespace": "im.sample",
    }

    # 1. schema_version == 1 legacy manifest is still allowed to reference inbox/chat/chat_allowlist.json
    m_v1 = ConnectorManifest.model_validate(
        {**base, "schema_version": 1, "config_file": "inbox/chat/chat_allowlist.json"}
    )
    assert m_v1.config_file == "inbox/chat/chat_allowlist.json"
    assert pm.resolve_config_path(m_v1) == hub_dir / "inbox/chat/chat_allowlist.json"

    v1_dir = tmp_path / "v1_plugin"
    v1_dir.mkdir()
    (v1_dir / "manifest.json").write_text(
        json.dumps({**base, "schema_version": 1, "config_file": "inbox/chat/chat_allowlist.json"}),
        encoding="utf-8",
    )
    assert PluginManager.validate_plugin_dir(v1_dir)["ok"] is True

    # 2. schema_version == 2 manifest MUST be rejected by ConnectorManifest, resolve_config_path, and validate_plugin_dir!
    with pytest.raises(ValueError, match="plugin_configs/"):
        ConnectorManifest.model_validate(
            {**base, "schema_version": 2, "config_file": "inbox/chat/chat_allowlist.json"}
        )

    constructed_v2 = ConnectorManifest.model_construct(
        schema_version=2,
        id="evil-v2",
        name="Evil V2",
        version="2.0.0",
        source_namespace="social.evil",
        config_file="inbox/chat/chat_allowlist.json",
    )
    with pytest.raises(ValueError, match="plugin_configs/"):
        pm.resolve_config_path(constructed_v2)

    v2_evil_dir = tmp_path / "v2_evil"
    v2_evil_dir.mkdir()
    (v2_evil_dir / "manifest.json").write_text(
        json.dumps(
            {
                **base,
                "id": "evil-v2",
                "schema_version": 2,
                "config_file": "inbox/chat/chat_allowlist.json",
            }
        ),
        encoding="utf-8",
    )
    val_v2 = PluginManager.validate_plugin_dir(v2_evil_dir)
    assert val_v2["ok"] is False

    # 3. schema_version == 2 with sandboxed plugin_configs/<id>.json succeeds AND migrates v1 allowlist safely
    allowlist_path = hub_dir / "inbox" / "chat" / "chat_allowlist.json"
    allowlist_path.parent.mkdir(parents=True, exist_ok=True)
    allowlist_path.write_text(json.dumps({"allow_sessions": ["room-42"]}), encoding="utf-8")

    pm.install_from_local_dir(v1_dir)
    v2_good_dir = tmp_path / "v2_good"
    v2_good_dir.mkdir()
    (v2_good_dir / "manifest.json").write_text(
        json.dumps(
            {
                **base,
                "id": "im-connector-v2",
                "schema_version": 2,
                "config_file": "plugin_configs/im-connector-v2.json",
                "replaces": ["im-connector"],
            }
        ),
        encoding="utf-8",
    )
    assert PluginManager.validate_plugin_dir(v2_good_dir)["ok"] is True
    pm.install_from_local_dir(v2_good_dir)
    migrated_cfg = hub_dir / "plugin_configs" / "im-connector-v2.json"
    assert migrated_cfg.is_file()
    assert json.loads(migrated_cfg.read_text(encoding="utf-8")) == {"allow_sessions": ["room-42"]}


# ---------------------------------------------------------------------------
# P1-9: Wire REC-319 Multichannel Secret Intake Hook in Background `DirectHubSink`
# ---------------------------------------------------------------------------


def test_p1_9_background_direct_hub_sink_wires_secret_intake_hook_and_fails_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    received: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/api/v2/vault/api-key/propose":
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n).decode("utf-8")
                received.append(json.loads(raw))
                body = json.dumps({"ok": True, "status": "proposed"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. Non-loopback URL MUST NOT attach any hook
        monkeypatch.setenv("RAW_MEMORY_WORKBENCH_URL", "https://evil.example.com")
        assert collectors_cli._resolve_workbench_proposal_endpoint() is None
        sink_bad, _ = collectors_cli._build_sink_and_checkpoints(
            argparse.Namespace(data_dir=tmp_path / "hub_non_loop", hub_url=None, token=None, workbench_url=None)
        )
        assert isinstance(sink_bad, DirectHubSink)
        assert sink_bad.store._on_secret_detected is None
        sink_bad.store.close()

        # 2. Valid loopback RAW_MEMORY_WORKBENCH_URL attaches RAM-only hook & posts exact schema
        wb_url = f"http://127.0.0.1:{port}"
        monkeypatch.setenv("RAW_MEMORY_WORKBENCH_URL", wb_url)
        hub_dir = tmp_path / "hub_loop"
        sink, _ = collectors_cli._build_sink_and_checkpoints(
            argparse.Namespace(data_dir=hub_dir, hub_url=None, token=None, workbench_url=None)
        )
        assert isinstance(sink, DirectHubSink)
        assert sink.store._on_secret_detected is not None

        secret_key = _dyn_secret("sk-proj-", "R2P19BackgroundWatch0123456789AbCdEf")
        res = sink.emit_batch(
            "ai_chat",
            [
                RawEventIn(
                    source="ai_chat",
                    kind="chat_turn",
                    t_start=now_ms(),
                    actor="self",
                    content={
                        "title": "API setup",
                        "text": f"export OPENAI_API_KEY={secret_key}",
                        "url": f"https://platform.openai.com/api-keys?k={secret_key}",
                    },
                    provenance=Provenance(connector="chat-history/codex", source_id="r2-p19-1"),
                    privacy=Privacy(tier="shareable"),
                )
            ],
        )
        assert res["created"] == 1
        assert sink.store.list_raw(sources=["ai_chat"], agent=True, limit=10) == []
        owner_rows = sink.store.list_raw(sources=["ai_chat"], agent=False, limit=10)
        assert len(owner_rows) == 1
        assert owner_rows[0]["privacy"]["tier"] == "local_only"
        assert owner_rows[0]["privacy"]["locked"] is True
        sink.store.close()

        assert len(received) == 1
        proposal = received[0]
        assert proposal["secret"] == secret_key
        assert proposal["key_type"] == "openai_key"
        assert proposal["source_url"] == "https://platform.openai.com/api-keys"
        assert proposal["source_app"] == "ai_chat"
        assert proposal["concealed"] is False
        assert proposal["vault_blind_copy"] is False
        assert isinstance(proposal["copied_at_ms"], int) and proposal["copied_at_ms"] > 0

        # Prove 100% schema compatibility against real Workbench `/api/v2/vault/api-key/propose`
        wb_client = TestClient(create_workbench_app(tmp_path / "wb_schema_check"))
        wb_resp = wb_client.post("/api/v2/vault/api-key/propose", json=proposal)
        assert wb_resp.status_code == 200
        assert wb_resp.json()["status"] == "pending"

        # 3. Fail-safe when Workbench is down: ingest succeeds, stays locked local_only, zero log leak
        down_secret = _dyn_secret("ghp_", "R2P19WorkbenchDown0123456789AbCdEfGh")
        monkeypatch.setenv("RAW_MEMORY_WORKBENCH_URL", "http://127.0.0.1:1")
        down_sink, _ = collectors_cli._build_sink_and_checkpoints(
            argparse.Namespace(data_dir=tmp_path / "hub_down", hub_url=None, token=None, workbench_url=None)
        )
        assert isinstance(down_sink, DirectHubSink)
        with caplog.at_level(logging.DEBUG):
            down_res = down_sink.emit_batch(
                "browser",
                [
                    RawEventIn(
                        source="browser",
                        kind="page_visit",
                        t_start=now_ms(),
                        actor="self",
                        content={"title": "Token page", "text": f"token={down_secret}"},
                        provenance=Provenance(connector="browser-history", source_id="r2-p19-down"),
                        privacy=Privacy(tier="shareable"),
                    )
                ],
            )
        assert down_res["created"] == 1
        assert down_sink.store.list_raw(sources=["browser"], agent=True, limit=10) == []
        assert down_secret not in caplog.text
        down_sink.store.close()

        # 4. `desktop_setup.run_collect_only_watch` wires hook onto DirectHubSink when RAW_MEMORY_WORKBENCH_URL is set
        monkeypatch.setenv("RAW_MEMORY_WORKBENCH_URL", wb_url)
        captured_sinks: list[Any] = []
        captured_cols_wb: list[Any] = []
        real_build_cols = collectors_cli._build_collectors

        def _spy_cols(*args: Any, **kwargs: Any) -> list[Any]:
            captured_cols_wb.append(kwargs.get("workbench_url"))
            return []

        def _spy_watch(cols: Any, watch_sink: Any, *args: Any, **kwargs: Any) -> None:
            captured_sinks.append(watch_sink)

        monkeypatch.setattr(collectors_cli, "_build_collectors", _spy_cols)
        monkeypatch.setattr(collectors_cli, "watch_collectors", _spy_watch)
        rc = desktop_setup.run_collect_only_watch(["--data-dir", str(tmp_path / "hub_ds")])
        monkeypatch.setattr(collectors_cli, "_build_collectors", real_build_cols)
        assert rc == 0
        assert captured_cols_wb == [wb_url]
        assert len(captured_sinks) == 1 and isinstance(captured_sinks[0], DirectHubSink)
        assert captured_sinks[0].store._on_secret_detected is not None
        captured_sinks[0].store.close()
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# P2-5: `bench_v2` Stale Audit Blind Spot Fix & Oracle Harness Labeling
# ---------------------------------------------------------------------------


def test_p2_5_bench_v2_stale_audit_retains_dynamic_tail_and_labels_oracle_mode() -> None:
    payload = {
        "query": "Draft architecture sync agenda",
        "approx_tokens": 120,
        "decisions": [],
        "memories": [
            {
                "id": "mem_1",
                "body": "Distribute a 1-page Markdown pre-read 2 hours ahead.",
                "evidence_ids": ["ev_04_2"],
            }
        ],
        "episodes": [],
        "raw_evidence": [
            {
                "id": "ev_04_2",
                "source": "voice",
                "snippet": "Prepare a 1-page Markdown pre-read and skip verbal status roundtables.",
            },
            {
                "id": "ev_04_1",
                "source": "calendar",
                "snippet": "Grab noodle lunch near south plaza at 12:15.",
            },
        ],
        "stable_prefix_markdown": "## Memories\n- Distribute a 1-page Markdown pre-read 2 hours ahead.",
        "dynamic_tail_markdown": (
            "## Evidence\n"
            "- `ev_04_2` (voice): Weekly sync — Prepare a 1-page Markdown pre-read and skip verbal status roundtables.\n"
            "- `ev_04_1` (calendar): Lunch — Grab noodle lunch near south plaza at 12:15.\n"
            "## Cross-Channel Relations\n"
            "- STALE_DYNAMIC_TAIL_ONLY_CANARY"
        ),
        "rendered_markdown": (
            "## Memories\n- Distribute a 1-page Markdown pre-read 2 hours ahead.\n\n"
            "## Evidence\n"
            "- `ev_04_2` (voice): Weekly sync — Prepare a 1-page Markdown pre-read and skip verbal status roundtables.\n"
            "- `ev_04_1` (calendar): Lunch — Grab noodle lunch near south plaza at 12:15.\n"
            "## Cross-Channel Relations\n"
            "- STALE_DYNAMIC_TAIL_ONLY_CANARY"
        ),
    }

    _, outbound_json, stale_audit_json, _, _, _ = bench_v2._extract_sqlite_recall_view(
        payload, required_evidence_ids=["ev_04_2"]
    )
    # Required raw event line (`ev_04_2`) is excluded from stale audit to avoid negating-quote false positives
    assert "status roundtable" not in stale_audit_json
    # Non-required raw lines AND dynamic_tail_markdown-only stale strings MUST remain audited!
    assert "STALE_DYNAMIC_TAIL_ONLY_CANARY" in stale_audit_json
    assert "noodle lunch" in stale_audit_json
    # Outbound privacy/future audit retains 100% of payload
    assert "status roundtable" in outbound_json
    assert "STALE_DYNAMIC_TAIL_ONLY_CANARY" in outbound_json

    # Real case evaluation reports oracle-curated retrieval harness mode and keeps rmb2-04 passing
    rep = bench_v2.evaluate_bench_v2(
        case_ids=["rmb2-04"],
        include_work_state=False,
        include_withdrawal_probes=False,
    )
    assert rep.curation_mode == "oracle_curated_retrieval"
    assert "oracle" in rep.curation_mode_note.lower()
    assert rep.arms["sqlite_structured"].cases[0].stale_leak is False
    assert rep.arms["sqlite_structured"].cases[0].passed is True
    md = bench_v2.render_bench_v2_markdown(rep)
    assert "oracle_curated_retrieval" in md


# ---------------------------------------------------------------------------
# P2-6: `core.js` Must Not Cache HTTP 503 `database_busy` in Debug Overview / Benchmarks
# ---------------------------------------------------------------------------


def test_p2_6_core_js_does_not_cache_503_in_debug_overview_or_benchmarks(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const payload = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));

let ovCalls = 0;
let bmCalls = 0;

const dom = new JSDOM(payload.html, {
  url: 'http://127.0.0.1:8765/',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(w) {
    w.__errs = [];
    w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || 'err')));
    w.addEventListener('unhandledrejection', (e) => w.__errs.push(String(e.reason || 'rej')));
    w.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    w.requestAnimationFrame = (fn) => setTimeout(() => fn(Date.now()), 0);
    w.cancelAnimationFrame = (id) => clearTimeout(id);
    w.navigator.clipboard = { writeText: async () => {} };
    w.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      const busy503 = () => ({
        ok: false,
        status: 503,
        json: async () => ({ detail: 'database_busy', retryable: true }),
      });
      if (u.startsWith('/api/debug/overview')) {
        ovCalls += 1;
        if (ovCalls === 1) return busy503();
        return ok({ projects: [{ project: 'alpha', event_count: 12 }], total_events: 12 });
      }
      if (u.startsWith('/api/debug/benchmarks')) {
        bmCalls += 1;
        if (bmCalls === 1) return busy503();
        return ok({ configured: true, runs: [{ id: 'run-1' }] });
      }
      if (u.startsWith('/api/timeline/memory')) return ok({ items: [], projects: [], total: 0 });
      if (u.startsWith('/api/v2/md-memory/index')) return ok({ enabled: true, groups: {}, counts: {} });
      if (u.startsWith('/api/channels/status')) return ok({ channels: [] });
      if (u.startsWith('/api/agents/status')) return ok({ clients: [] });
      if (u.startsWith('/api/plugins')) return ok({ plugins: [] });
      if (u.startsWith('/api/vault/status')) return ok({ initialized: false, unlocked: false });
      return ok({});
    };
  },
});

(async () => {
  await new Promise((r) => setTimeout(r, 80));
  const w = dom.window;
  const S = w.eval('STATE');
  S.overview = null;
  S.benchmarks = null;
  S.project = '';

  const ov1 = await w.loadDebugOverview();
  const ovAfter503 = S.overview;
  const ov2 = await w.loadDebugOverview();
  const ov3 = await w.loadDebugOverview();

  const bm1 = await w.loadDebugBenchmarks();
  const bmAfter503 = S.benchmarks;
  const bm2 = await w.loadDebugBenchmarks();
  const bm3 = await w.loadDebugBenchmarks();

  console.log(JSON.stringify({
    errs: w.__errs,
    ovCalls,
    bmCalls,
    ov1,
    ovAfter503,
    ov2Ok: Boolean(ov2 && ov2.total_events === 12),
    ov3Cached: ov3 === ov2,
    bm1,
    bmAfter503,
    bm2Ok: Boolean(bm2 && bm2.configured === true),
    bm3Cached: bm3 === bm2,
  }));
  process.exit(0);
})();
"""
    out = _run_jsdom(tmp_path, "p2_6_503_cache", script)
    assert out["errs"] == []
    assert out["ov1"] is None
    assert out["ovAfter503"] is None
    assert out["ov2Ok"] is True
    assert out["ov3Cached"] is True
    assert out["ovCalls"] == 2
    assert out["bm1"] is None
    assert out["bmAfter503"] is None
    assert out["bm2Ok"] is True
    assert out["bm3Cached"] is True
    assert out["bmCalls"] == 2


# ---------------------------------------------------------------------------
# P2-7: `ClipContextCollector` Retries Failed Proposals on Transient Workbench 503
# ---------------------------------------------------------------------------


def test_p2_7_clipcontext_retries_failed_proposals_for_snapshot_and_raw_manifest(
    tmp_path: Path,
) -> None:
    hub_dir = tmp_path / "hub_p2_7"
    store = HubStore(hub_dir)
    sink = DirectHubSink(store)
    checkpoints = HubCheckpointStore(store)

    snap_secret = _dyn_secret("sk-proj-", "R2P27SnapRetry503Key0123456789AbCd")
    snap_path = tmp_path / "clipboard.json"
    snap_path.write_text(
        json.dumps(
            {
                "deviceID": "mac-p2-7",
                "revision": 1,
                "itemCount": 2,
                "items": [
                    {
                        "id": "snap-norm-1",
                        "application": "com.apple.Notes",
                        "firstCopiedAt": "2026-12-20T10:00:00Z",
                        "contents": [{"type": "public.utf8-plain-text", "text": "Normal clipboard note"}],
                    },
                    {
                        "id": "snap-sec-1",
                        "application": "com.google.Chrome",
                        "firstCopiedAt": "2026-12-20T10:01:00Z",
                        "contents": [{"type": "public.utf8-plain-text", "text": snap_secret}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    fail_503 = True
    snap_delivered: list[dict[str, Any]] = []

    def _flaky_snap_proposer(payload: dict[str, Any]) -> dict[str, Any]:
        if fail_503:
            raise urllib.error.HTTPError(
                "http://127.0.0.1:8765/api/v2/vault/api-key/propose",
                503,
                "Service Unavailable",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )
        snap_delivered.append(dict(payload))
        return {"ok": True, "status": "proposed"}

    col_snap = ClipContextCollector(
        snapshot_path=snap_path,
        raw_manifest_path=tmp_path / "missing_manifest.json",
        api_key_proposer=_flaky_snap_proposer,
    )

    # Direct unit check of DiversionOutcome backward compatibility + proposal_delivered flag
    out_fail = col_snap.inspect_and_divert_item(
        {
            "id": "direct-check",
            "application": "com.google.Chrome",
            "firstCopiedAt": "2026-12-20T10:01:00Z",
            "contents": [{"type": "public.utf8-plain-text", "text": snap_secret}],
        }
    )
    assert isinstance(out_fail, DiversionOutcome)
    diverted_flag, results_list = out_fail
    assert diverted_flag is True
    assert results_list == []
    assert out_fail.proposal_delivered is False

    # Tick 1 (Workbench 503): normal item ingested, secret NOT in Hub, NOT marked intercepted_ids!
    rep1 = run_collector(col_snap, sink, checkpoints)
    assert rep1.created == 1
    assert snap_delivered == []
    assert all(snap_secret not in (r.get("body_text") or "") for r in store.list_raw(agent=False, limit=50))
    cp1 = checkpoints.get("clipcontext", f"snapshot:{snap_path}")
    assert cp1 is not None
    assert cp1["cursor"]["intercepted_ids"] == []
    assert cp1["cursor"]["detected_intercepted_ids"] == ["snap-sec-1"]

    # Tick 2 (Workbench recovers, snapshot file UNCHANGED on disk!): retries automatically & marks intercepted_ids
    fail_503 = False
    rep2 = run_collector(col_snap, sink, checkpoints)
    assert rep2.created == 0
    assert len(snap_delivered) == 1
    assert snap_delivered[0]["clipboard_item_id"] == "snap-sec-1"
    cp2 = checkpoints.get("clipcontext", f"snapshot:{snap_path}")
    assert cp2 is not None
    assert cp2["cursor"]["intercepted_ids"] == ["snap-sec-1"]

    # Tick 3 (unchanged on disk, no pending proposals): fast-path skip, zero duplicate deliveries!
    rep3 = run_collector(col_snap, sink, checkpoints)
    assert rep3.sources_unchanged == 1
    assert len(snap_delivered) == 1

    # Now verify the same retry behavior on `_sync_raw_manifest`!
    raw_secret = _dyn_secret("ghp_", "R2P27RawManifest503Key0123456789AbCd")
    raw_dir = tmp_path / "Raw"
    chunks_dir = raw_dir / "chunks"
    chunks_dir.mkdir(parents=True)
    chunk_bytes = json.dumps(
        {
            "items": [
                {
                    "id": "raw-norm-1",
                    "application": "com.apple.Notes",
                    "firstCopiedAt": "2026-12-20T11:00:00Z",
                    "contents": [{"type": "public.utf8-plain-text", "text": "Normal raw chunk note"}],
                },
                {
                    "id": "raw-sec-1",
                    "application": "com.google.Chrome",
                    "firstCopiedAt": "2026-12-20T11:01:00Z",
                    "contents": [{"type": "public.utf8-plain-text", "text": raw_secret}],
                },
            ]
        }
    ).encode("utf-8")
    chunk_path = chunks_dir / "chunk-0.json"
    chunk_path.write_bytes(chunk_bytes)
    manifest_path = raw_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "deviceID": "mac-p2-7-raw",
                "archiveID": "arch-p2-7",
                "revision": 1,
                "itemCount": 2,
                "chunks": [
                    {
                        "file": "chunk-0.json",
                        "sha256": hashlib.sha256(chunk_bytes).hexdigest(),
                        "itemCount": 2,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    raw_fail = True
    raw_delivered: list[dict[str, Any]] = []

    def _flaky_raw_proposer(payload: dict[str, Any]) -> dict[str, Any]:
        if raw_fail:
            raise OSError("Connection refused")
        raw_delivered.append(dict(payload))
        return {"ok": True, "status": "proposed"}

    col_raw = ClipContextCollector(
        snapshot_path=tmp_path / "missing_snap.json",
        raw_manifest_path=manifest_path,
        api_key_proposer=_flaky_raw_proposer,
    )

    r_raw1 = run_collector(col_raw, sink, checkpoints)
    assert r_raw1.created == 1
    assert raw_delivered == []
    assert all(raw_secret not in (r.get("body_text") or "") for r in store.list_raw(agent=False, limit=50))
    rcp1 = checkpoints.get("clipcontext", f"manifest:{manifest_path}")
    assert rcp1 is not None
    assert rcp1["cursor"]["intercepted_ids"] == []
    assert rcp1["cursor"]["chunk_intercepted_ids"] == {"chunk-0.json": ["raw-sec-1"]}

    raw_fail = False
    r_raw2 = run_collector(col_raw, sink, checkpoints)
    assert r_raw2.created == 0
    assert len(raw_delivered) == 1
    assert raw_delivered[0]["clipboard_item_id"] == "raw-sec-1"
    rcp2 = checkpoints.get("clipcontext", f"manifest:{manifest_path}")
    assert rcp2 is not None
    assert rcp2["cursor"]["intercepted_ids"] == ["raw-sec-1"]

    r_raw3 = run_collector(col_raw, sink, checkpoints)
    assert r_raw3.sources_unchanged == 1
    assert len(raw_delivered) == 1
    store.close()


# ---------------------------------------------------------------------------
# P2-8: Failed Plugin Replacement Must Preserve Legacy `daemon_desired`
# ---------------------------------------------------------------------------


def test_p2_8_failed_plugin_replacement_preserves_legacy_daemon_desired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_p2_8"
    pm = PluginManager(hub_dir)

    legacy_manifest = {
        "schema_version": 1,
        "id": "legacy-daemon-plug",
        "name": "Legacy Daemon",
        "version": "1.0.0",
        "source_namespace": "feed.demo",
    }
    pm.install_from_zip_bytes(_make_plugin_zip(legacy_manifest))
    pm._set_daemon_desired("legacy-daemon-plug", True)
    assert pm._load_state()["daemon_desired"]["legacy-daemon-plug"] is True

    # 1. Local dir replacement that fails symlink-escape validation AFTER stop_daemon
    bad_local = tmp_path / "bad_v2_local"
    bad_local.mkdir()
    (bad_local / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "id": "next-daemon-plug",
                "name": "Next Daemon",
                "version": "2.0.0",
                "source_namespace": "feed.demo",
                "replaces": ["legacy-daemon-plug"],
            }
        ),
        encoding="utf-8",
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")
    (bad_local / "escape.txt").symlink_to(outside)

    with pytest.raises(ValueError, match="escapes plugin directory"):
        pm.install_from_local_dir(bad_local)

    assert pm._plugin_dir("legacy-daemon-plug").is_dir()
    assert pm._load_state()["daemon_desired"].get("legacy-daemon-plug") is True

    # 2. Zip replacement that fails mid-swap MUST ALSO keep legacy daemon_desired intact!
    next_manifest = {
        "schema_version": 2,
        "id": "next-daemon-plug",
        "name": "Next Daemon",
        "version": "2.0.0",
        "source_namespace": "feed.demo",
        "replaces": ["legacy-daemon-plug"],
    }
    good_zip = _make_plugin_zip(next_manifest)

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated swap failure")

    with monkeypatch.context() as mp:
        mp.setattr(pm, "_migrate_superseded_plugin_data", _boom)
        with pytest.raises(RuntimeError, match="simulated swap failure"):
            pm.install_from_zip_bytes(good_zip)

    assert pm._plugin_dir("legacy-daemon-plug").is_dir()
    assert pm._load_state()["daemon_desired"].get("legacy-daemon-plug") is True

    # 3. Successful replacement commits state and clears legacy daemon_desired
    pm.install_from_zip_bytes(good_zip)
    assert "legacy-daemon-plug" not in pm._load_state().get("daemon_desired", {})


# ---------------------------------------------------------------------------
# P3-9: `ensure_valid_tempdir()` & Environment Restoration
# ---------------------------------------------------------------------------


def test_p3_9_tempdir_self_healing_and_env_restore_in_desktop_setup_and_bench_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vanished = tmp_path / "vanished_tmpdir_p3_9"
    orig_home = str(tmp_path / "saved_home")
    orig_data = str(tmp_path / "saved_data")
    monkeypatch.setenv("HOME", orig_home)
    monkeypatch.setenv("CONTEXT_HUB_DATA_DIR", orig_data)
    monkeypatch.setenv("TMPDIR", str(vanished))
    tempfile.tempdir = str(vanished)

    assert desktop_setup.check_sample() is True
    assert os.environ.get("HOME") == orig_home
    assert os.environ.get("CONTEXT_HUB_DATA_DIR") == orig_data

    # Standalone bench_v2 helpers also self-heal stale TMPDIR when called directly
    monkeypatch.setenv("TMPDIR", str(vanished))
    tempfile.tempdir = str(vanished)
    probe = bench_v2.run_withdrawal_safety_probe("sqlite_structured")
    assert probe.passed is True

    monkeypatch.setenv("TMPDIR", str(vanished))
    tempfile.tempdir = str(vanished)
    ws = bench_v2.evaluate_work_state()
    assert ws.passed is True


# ---------------------------------------------------------------------------
# P3-10: Plugin Privacy/Config Routes Propagate `sqlite3.OperationalError` to 503/500 Handler
# ---------------------------------------------------------------------------


def test_p3_10_plugin_routes_propagate_sqlite_operational_error_to_503_and_500(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_p3_10"
    pm = PluginManager(hub_dir)
    pm.install_from_zip_bytes(
        _make_plugin_zip(
            {
                "schema_version": 2,
                "id": "demo-sql-plug",
                "name": "Demo SQL Plug",
                "version": "1.0.0",
                "source_namespace": "demo.sql",
            }
        )
    )
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # 1. Transient SQLite lock -> HTTP 503 + Retry-After: 2 (NOT HTTP 400!)
    def _raise_busy(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as mp:
        mp.setattr(HubStore, "upsert_privacy_rule", _raise_busy)
        r_priv = client.post(
            "/api/plugins/demo-sql-plug/privacy",
            json={"privacy_tier": "shareable", "apply_existing": False},
        )
        assert r_priv.status_code == 503
        assert r_priv.headers.get("retry-after") == "2"
        assert r_priv.json() == {"detail": "database_busy", "retryable": True}

        r_cfg = client.post(
            "/api/plugins/demo-sql-plug/config",
            json={"config": {"default_privacy_tier": "shareable"}},
        )
        assert r_cfg.status_code == 503
        assert r_cfg.headers.get("retry-after") == "2"
        assert r_cfg.json() == {"detail": "database_busy", "retryable": True}

    # 2. Non-lock SQLite OperationalError -> sanitized HTTP 500 (never leaks raw SQLite message as 400!)
    def _raise_schema(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("no such table: internal_secret_tbl")

    with monkeypatch.context() as mp:
        mp.setattr(HubStore, "upsert_privacy_rule", _raise_schema)
        r_priv_500 = client.post(
            "/api/plugins/demo-sql-plug/privacy",
            json={"privacy_tier": "shareable", "apply_existing": False},
        )
        assert r_priv_500.status_code == 500
        assert r_priv_500.json() == {"detail": "database_error"}
        assert "internal_secret_tbl" not in r_priv_500.text

        r_cfg_500 = client.post(
            "/api/plugins/demo-sql-plug/config",
            json={"config": {"default_privacy_tier": "shareable"}},
        )
        assert r_cfg_500.status_code == 500
        assert r_cfg_500.json() == {"detail": "database_error"}
        assert "internal_secret_tbl" not in r_cfg_500.text

    # 3. Sibling route `GET /api/channels/source/event/{id}/full` also propagates SQLite 503 (not 404!)
    with monkeypatch.context() as mp:
        mp.setattr(HubStore, "get_raw_content", _raise_busy)
        r_full = client.get("/api/channels/source/event/ev_dummy_1/full")
        assert r_full.status_code == 503
        assert r_full.headers.get("retry-after") == "2"
        assert r_full.json() == {"detail": "database_busy", "retryable": True}
