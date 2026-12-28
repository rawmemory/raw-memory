"""Comprehensive regression tests for the MacBook Air new-user QA core fix batch."""

from __future__ import annotations

import json
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from context_collectors.chat import ChatInboxCollector
from context_collectors.service import build_readiness_report
from context_eval.agent_connect import DEFAULT_AGENT_CLIENTS, preview_agent_context_pack
from context_eval.app_update import _summarize_release_notes
from context_eval.plugin_manager import DEFAULT_OFFICIAL_REGISTRY_URL, PluginManager
from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_eval.workbench_channels_vault import TimelineCreateIn
from context_eval.workbench_dream import _try_sync_launchagent
from context_hub.cli import main as hub_cli_main
from context_hub.diagnostics_log import scrub_diagnostic_text, scrub_diagnostic_value
from context_hub.dream_runner import (
    _extended_search_path,
    is_capture_privacy_paused,
    prepare_daily_dream_brief,
    run_daily_dream,
)
from context_hub.models import RawEventIn, now_ms
from context_hub.project_resolver import is_noise_project_slug, normalize_project_slug
from context_hub.store import HubStore
from context_vault.cli import main as vault_cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]


def _find_jsdom_node_modules() -> Path | None:
    direct = REPO_ROOT / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (REPO_ROOT / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


def _run_jsdom(tmp_path: Path, script: str) -> dict[str, Any]:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required"
    assert jsdom_dir is not None, "jsdom required under extensions/browser/node_modules"
    payload_path = tmp_path / "jsdom_payload.json"
    payload_path.write_text(json.dumps({"html": _render_workbench_html()}), encoding="utf-8")
    env = {**os.environ, "NODE_PATH": str(jsdom_dir)}
    res = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        timeout=25.0,
        env=env,
    )
    assert res.returncode == 0, f"JSDOM failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return json.loads(res.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------
# Fix 1: raw-memory hook-context non-blocking stdin + --version + raw-vault status
# ---------------------------------------------------------------------------
def test_hook_context_does_not_hang_on_open_non_tty_stdin(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    store.close()
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [
                str(REPO_ROOT / "packages/hub/src"),
                str(REPO_ROOT / "packages/collectors/src"),
                str(REPO_ROOT / "packages/eval/src"),
                str(REPO_ROOT / "packages/vault/src"),
            ]
        ),
    }
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [sys.executable, "-m", "context_hub.cli", "--data-dir", str(tmp_path), "hook-context"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        # Leave stdin intentionally open (simulating SSH / non-TTY runner without </dev/null)
        rc = proc.wait(timeout=3.0)
    finally:
        if proc.stdin:
            proc.stdin.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)
    elapsed = time.monotonic() - t0
    assert rc == 0
    assert elapsed < 2.5


def test_hook_context_does_not_load_server_or_dream_stack(tmp_path: Path) -> None:
    # A fresh interpreter catches eager imports even when another test has
    # already started a workbench or imported the curation engine.
    HubStore(tmp_path).close()
    script = """
import sys
from context_hub.cli import main
assert main(["--data-dir", sys.argv[1], "hook-context"]) == 0
heavy = {"uvicorn", "fastapi", "context_hub.api", "context_hub.dream_runner", "context_hub.knowledge_vault"}
assert not heavy.intersection(sys.modules), heavy.intersection(sys.modules)
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        stdin=subprocess.DEVNULL,
        check=True,
        timeout=15,
    )


def test_raw_memory_version_and_raw_vault_status(tmp_path: Path, capsys: Any) -> None:
    try:
        hub_cli_main(["--version"])
        raise AssertionError("Expected SystemExit(0) for --version")
    except SystemExit as exc:
        assert exc.code == 0
    assert "raw-memory" in capsys.readouterr().out

    rc = vault_cli_main(["--vault-dir", str(tmp_path / "vault"), "status"])
    assert rc == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["initialized"] is False
    assert status_out["record_count"] == 0


# ---------------------------------------------------------------------------
# Fix 2: privacy_pause.json schema compatibility (paused_until_ms + paused/until_ms)
# ---------------------------------------------------------------------------
def test_privacy_pause_supports_app_paused_until_ms_and_legacy_schema(tmp_path: Path) -> None:
    pause_file = tmp_path / "privacy_pause.json"
    now = now_ms()

    # Raw Memory.app Menu Bar schema
    pause_file.write_text(json.dumps({"paused_until_ms": now + 60_000, "updated_at_ms": now}), encoding="utf-8")
    assert is_capture_privacy_paused(tmp_path) is True

    pause_file.write_text(json.dumps({"paused_until_ms": now - 60_000, "updated_at_ms": now}), encoding="utf-8")
    assert is_capture_privacy_paused(tmp_path) is False

    # Explicit paused: False takes precedence
    pause_file.write_text(json.dumps({"paused": False, "paused_until_ms": now + 60_000}), encoding="utf-8")
    assert is_capture_privacy_paused(tmp_path) is False

    # Legacy schema still works
    pause_file.write_text(json.dumps({"paused": True, "until_ms": now + 60_000}), encoding="utf-8")
    assert is_capture_privacy_paused(tmp_path) is True
    pause_file.write_text(json.dumps({"paused": True, "until_ms": now - 10_000}), encoding="utf-8")
    assert is_capture_privacy_paused(tmp_path) is False


# ---------------------------------------------------------------------------
# Fix 3: CLI runner PATH discovery (nvm/volta/fnm/pnpm/bun/Antigravity)
# ---------------------------------------------------------------------------
def test_extended_search_path_and_swift_engine_include_node_managers_and_antigravity(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fake_home = tmp_path / "home"
    nvm_old = fake_home / ".nvm" / "versions" / "node" / "v18.19.0" / "bin"
    nvm_new = fake_home / ".nvm" / "versions" / "node" / "v22.5.0" / "bin"
    nvm_old.mkdir(parents=True)
    nvm_new.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    path_parts = _extended_search_path().split(os.pathsep)
    assert str(nvm_new) in path_parts
    assert str(nvm_old) in path_parts
    assert path_parts.index(str(nvm_new)) < path_parts.index(str(nvm_old))
    assert str(fake_home / ".volta" / "bin") in path_parts
    assert str(fake_home / ".fnm" / "current" / "bin") in path_parts
    assert str(fake_home / "Library" / "pnpm") in path_parts
    assert str(fake_home / ".bun" / "bin") in path_parts
    assert "/Applications/Antigravity.app/Contents/Resources/app/bin" in path_parts

    eng_swift = (REPO_ROOT / "native/RawMemoryApp/Sources/RawMemoryApp/EngineManager.swift").read_text(
        encoding="utf-8"
    )
    for marker in (".nvm/versions/node", ".volta/bin", ".fnm/current/bin", "Library/pnpm", ".bun/bin", "Antigravity.app"):
        assert marker in eng_swift


# ---------------------------------------------------------------------------
# Fix 4 & 5: _TOKEN_RE preserves skipped_errors; diagnostics.sh scrubs bundle_id & widens JSONL
# ---------------------------------------------------------------------------
def test_token_redaction_preserves_skipped_errors_and_redacts_real_keys(tmp_path: Path) -> None:
    sample = (
        "AI chat sync (codex:12); skipped_errors=138 "
        "openai=sk-proj-AAAABBBBCCCCDDDDEEEE1111 "
        "stripe=pk_live_1234567890abcdef12 "
        "gh=ghp_1234567890abcdefghij"
    )
    scrubbed = scrub_diagnostic_text(sample)
    assert "skipped_errors=138" in scrubbed
    assert "sk-proj-" not in scrubbed
    assert "pk_live_" not in scrubbed
    assert "ghp_12345" not in scrubbed
    assert scrubbed.count("<REDACTED_TOKEN>") == 3

    meta = scrub_diagnostic_value({"skipped_errors": 138, "secret_val": "sk_live_abcdef1234567890"})
    assert "skipped_errors" in meta
    assert meta["skipped_errors"] == 138
    assert meta["secret_val"] == "<REDACTED_TOKEN>"

    # Also verify /api/feedback/diagnostics preserves skipped_errors in collectors.err.log
    store = HubStore(tmp_path)
    store.close()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "collectors.err.log").write_text(
        "AI chat sync (codex:4); skipped_errors=138 key=sk-ant-1234567890abcdef\n",
        encoding="utf-8",
    )
    client = TestClient(create_workbench_app(tmp_path))
    resp = client.get("/api/feedback/diagnostics", headers={"Origin": "http://127.0.0.1:8765"})
    assert resp.status_code == 200
    txt = resp.json()["text"]
    assert "skipped_errors=138" in txt
    assert "sk-ant-1234567890abcdef" not in txt


def test_diagnostics_sh_scrubs_bundle_id_and_preserves_long_jsonl(tmp_path: Path) -> None:
    fake_home = tmp_path / "fakehome" / "aliceuser"
    fake_apps = fake_home / "Applications" / "Clip for Agent.app" / "Contents"
    fake_apps.mkdir(parents=True)
    with (fake_apps / "Info.plist").open("wb") as fh:
        plistlib.dump(
            {
                "CFBundleIdentifier": "com.aliceuser.ClipContext",
                "CFBundleShortVersionString": "0.1.5",
                "CFBundleVersion": "7",
            },
            fh,
        )

    data_dir = fake_home / ".local" / "share" / "context-hub-v2"
    logs_dir = data_dir / "logs"
    logs_dir.mkdir(parents=True)
    long_detail = "x" * 260 + "TAIL_MARKER_VISIBLE"
    jsonl_rec = json.dumps(
        {
            "ts": "2026-12-08T16:00:00Z",
            "sev": "warn",
            "event": "collector_sync",
            "skipped_errors": 138,
            "path": "/api/v2/health",
            "detail": long_detail,
        },
        ensure_ascii=False,
    )
    (logs_dir / "ai_diagnostics.jsonl").write_text(jsonl_rec + "\n", encoding="utf-8")
    out_file = tmp_path / "diag_out.txt"

    env = {**os.environ, "HOME": str(fake_home)}
    res = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts" / "diagnostics.sh"),
            "--data-dir",
            str(data_dir),
            "--port",
            "1",
            "--out",
            str(out_file),
            "--no-copy",
        ],
        capture_output=True,
        text=True,
        timeout=20.0,
        env=env,
    )
    assert res.returncode == 0, res.stderr
    text = out_file.read_text(encoding="utf-8")
    assert "aliceuser" not in text
    assert "com.<USER>.ClipContext" in text
    assert "skipped_errors" in text
    assert "TAIL_MARKER_VISIBLE" in text


# ---------------------------------------------------------------------------
# Fix 6: Non-blocking cold-start /api/v1/app/update & Markdown fence stripping
# ---------------------------------------------------------------------------
def test_app_update_cold_start_non_blocking_and_strips_markdown_fences(
    tmp_path: Path, monkeypatch: Any
) -> None:
    gh_body = (
        "## What's New\n"
        "One-line macOS Apple Silicon install / upgrade:\n"
        "```bash\n"
        "curl -fsSL https://rawmemory.app/install | bash\n"
        "```\n"
        "- Faster startup and cleaner memory recall\n"
    )
    summary = _summarize_release_notes(gh_body)
    assert "```" not in summary
    assert "curl -fsSL" not in summary
    assert "Faster startup" in summary

    class _SlowHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            time.sleep(1.5)
            body = json.dumps({"release_tag": "v9.9.9", "release_notes": "Slow server"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _SlowHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        store = HubStore(tmp_path)
        store.close()
        monkeypatch.setenv("RAWMEMORY_UPDATE_MANIFEST_URL", f"http://127.0.0.1:{port}/manifest.json")
        monkeypatch.delenv("RAWMEMORY_UPDATE_CHECK_DISABLED", raising=False)
        client = TestClient(create_workbench_app(tmp_path))
        t0 = time.monotonic()
        r = client.get("/api/v1/app/update")
        elapsed = time.monotonic() - t0
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert elapsed < 0.8, f"Expected non-blocking cold-start update check (<0.8s), took {elapsed:.2f}s"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# Fix 7: AutoDream expands lookback window on first run / force when 72h is empty
# ---------------------------------------------------------------------------
def test_autodream_first_run_expands_lookback_for_historical_pending_episodes(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    ten_days_ago = now_ms() - 10 * 86_400_000
    store.ingest_event(
        RawEventIn(
            source="ai_chat",
            kind="conversation_turn",
            t_start=ten_days_ago,
            actor="self",
            project="demo-app",
            content={"title": "Architecture Decision", "text": "Let us standardize on SQLite WAL mode for local storage."},
            provenance={"connector": "codex", "source_id": "hist-turn-1"},
            privacy={"tier": "shareable"},
        )
    )

    brief = prepare_daily_dream_brief(store, lookback_hours=72, auto_triage_noise=False)
    assert brief["lookback_expanded"] is True
    assert brief["has_work"] is True
    assert brief["episodes_count"] >= 1
    assert len(brief["valid_evidence_ids"]) >= 1

    dry = run_daily_dream(store, dry_run=True, force=False)
    assert dry["ok"] is True
    assert dry["brief"]["episodes_count"] >= 1
    assert dry["brief"]["has_work"] is True
    store.close()


# ---------------------------------------------------------------------------
# Fix 8: _try_sync_launchagent does not bail out when no legacy plist exists
# ---------------------------------------------------------------------------
def test_try_sync_launchagent_installs_without_legacy_plists(tmp_path: Path, monkeypatch: Any) -> None:
    import context_collectors.service as svc_mod
    import context_eval.workbench_dream as dream_mod

    fake_home = tmp_path / "home"
    fake_data = fake_home / ".local" / "share" / "context-hub-v2"
    fake_data.mkdir(parents=True)
    called: list[dict[str, Any]] = []

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(dream_mod, "default_data_dir", lambda: fake_data)
    monkeypatch.setattr(dream_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        svc_mod,
        "sync_dream_launchagent",
        lambda **kwargs: called.append(kwargs) or {"label": "app.rawmemory.dream", "loaded": True},
    )

    res = _try_sync_launchagent(fake_data, {"enabled": True, "schedule_hour": 23, "schedule_minute": 30})
    assert res is not None and res["loaded"] is True
    assert len(called) == 1
    assert called[0]["data_dir"] == fake_data


# ---------------------------------------------------------------------------
# Fix 9: Vault locked screen masks T1 fields by default (JSDOM)
# ---------------------------------------------------------------------------
def test_vault_locked_screen_masks_t1_fields_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));
const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#vault',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/vault/status')) {
        return ok({
          initialized: true,
          unlocked: false,
          records: [],
          subjects: [],
          pending_requests: [],
          agent_readable: {
            by_record: [{
              record_id: 'vrec_1',
              fields: { full_name: 'Alex Demo', emails: [{ label: '工作', email: 'alex@example.com' }] },
            }],
          },
        });
      }
      return ok({});
    };
  },
});
async function run() {
  await new Promise((r) => setTimeout(r, 150));
  const w = dom.window;
  w.renderVault();
  const txt = w.document.getElementById('tab-vault')?.textContent || '';
  console.log(JSON.stringify({ errs: w.__errs, txt }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, script)
    assert out["errs"] == []
    assert "Alex Demo" not in out["txt"]
    assert "alex@example.com" not in out["txt"]
    assert "Al***o" in out["txt"]
    assert "al***@example.com" in out["txt"]


# ---------------------------------------------------------------------------
# Fix 10: /api/debug/query & /api/agents/test do NOT inflate usage_count
# ---------------------------------------------------------------------------
def test_debug_query_and_agent_test_do_not_inflate_usage_count(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    saved = store.remember_from_agent(
        title="Coffee Preference",
        body="Prefer pour-over Ethiopian dark roast coffee at 9am",
        kind="preference",
        source_quote="I prefer pour-over Ethiopian dark roast coffee at 9am.",
    )
    mem_id = saved["memory"]["id"]

    # Internal debug query & agent preview MUST keep usage_count == 0
    client = TestClient(create_workbench_app(tmp_path))
    r_dbg = client.post("/api/debug/query", json={"query": "Ethiopian coffee", "max_tokens": 1000})
    assert r_dbg.status_code == 200
    preview = preview_agent_context_pack(store, query="Ethiopian coffee")
    assert preview["ok"] is True

    mems_after_internal = {m["id"]: m for m in store.list_memories(limit=20, agent=True)}
    assert int(mems_after_internal[mem_id].get("usage_count") or 0) == 0

    # Real Agent recall DOES increment usage_count
    pack = store.get_context_pack(query="Ethiopian coffee", agent=True)
    assert any(m["id"] == mem_id for m in pack["memories"])
    mems_after_real = {m["id"]: m for m in store.list_memories(limit=20, agent=True)}
    assert int(mems_after_real[mem_id].get("usage_count") or 0) == 1
    store.close()


# ---------------------------------------------------------------------------
# Fix 11: AGENT_INSTALL.md Path 7B curl payload validates cleanly (no HTTP 422)
# ---------------------------------------------------------------------------
def test_agent_install_path_7b_payload_validates_and_diagnostics_path_safe(tmp_path: Path) -> None:
    runbook = (REPO_ROOT / "docs" / "AGENT_INSTALL.md").read_text(encoding="utf-8")
    path_b = runbook.split("### Path 7B", 1)[1].split("\n###", 1)[0]
    sample = re.search(r"\x60raw-memory (remember [^\x60]+)\x60", path_b)
    assert sample is not None, "Missing Path 7B evidence-backed CLI example in docs/AGENT_INSTALL.md"
    assert "/api/timeline/memory/create" not in path_b
    args = shlex.split(sample.group(1))
    assert args == ["remember", "<title>", "--body", "<fact>", "--quote", "<user words>"]
    values = {"<title>": "Test rule", "<fact>": "Use green.", "<user words>": "I prefer green."}
    assert hub_cli_main(["--data-dir", str(tmp_path), *(values.get(arg, arg) for arg in args)]) == 0
    index = (tmp_path / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    assert "[Test rule]" in index and "Use green." in index
    assert "$HOME/.local/bin/rawmemory-diagnostics" in runbook


def test_workbench_timeline_create_payload_validates(tmp_path: Path) -> None:
    payload = {"target_type": "fact", "title": "Sample fact", "body": "Green is a colour."}
    validated = TimelineCreateIn.model_validate(payload)
    assert validated.target_type == "fact"
    assert validated.privacy_tier == "shareable"

    store = HubStore(tmp_path)
    store.close()
    client = TestClient(create_workbench_app(tmp_path))
    r = client.post("/api/timeline/memory/create", json=payload)
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Fix 12: Community Registry timeout (5s) + Chinese error + suggested official URL
# ---------------------------------------------------------------------------
def test_community_registry_timeout_chinese_error_and_suggested_url(tmp_path: Path, monkeypatch: Any) -> None:
    pm = PluginManager(tmp_path)
    import urllib.request

    def _boom_timeout(*_args: Any, **kwargs: Any) -> Any:
        assert kwargs.get("timeout") == 5.0
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", _boom_timeout)
    try:
        pm.fetch_registry_catalog("https://example.invalid/registry.json", force_refresh=True)
        raise AssertionError("Expected ValueError on timeout")
    except ValueError as exc:
        assert "超时" in str(exc)

    store = HubStore(tmp_path)
    store.close()
    client = TestClient(create_workbench_app(tmp_path))
    r = client.get("/api/plugins/registries")
    assert r.status_code == 200
    body = r.json()
    assert any(sr["url"] == DEFAULT_OFFICIAL_REGISTRY_URL for sr in body.get("suggested_registries") or [])


# ---------------------------------------------------------------------------
# Fix 13: Quick-remember curated episode, no 3x triplication, pulse bucket, Today & Atlas labels
# ---------------------------------------------------------------------------
def test_manual_remember_no_pending_episode_no_triplication_and_pulse_bucket(tmp_path: Path) -> None:
    store = HubStore(tmp_path)
    client = TestClient(create_workbench_app(tmp_path))

    r_create = client.post(
        "/api/timeline/memory/create",
        json={
            "target_type": "fact",
            "title": "Prefer concise commit messages",
            "body": "Prefer concise commit messages with regression test summary",
            "scope": "global",
            "privacy_tier": "shareable",
        },
    )
    assert r_create.status_code == 200
    created = r_create.json()
    assert created["ok"] is True

    # Supporting notes.manual episode MUST be curated (0 pending_curation!)
    assert store.stats()["episodes_pending_curation"] == 0
    eps = store.list_episodes(source="notes.manual", agent=True)
    assert len(eps) == 1
    assert eps[0]["status"] == "curated"

    # Context Pack MUST NOT triplicate manual memory into episodes + raw_evidence
    pack = store.get_context_pack(query="concise commit messages", agent=True, record_usage=False)
    assert len(pack["memories"]) >= 1
    assert not any(ep.get("primary_source") == "notes.manual" for ep in pack["episodes"])
    assert not any(rw.get("source") == "notes.manual" for rw in pack["raw_evidence"])

    # /api/menubar/pulse MUST NOT bucket notes.manual under plugins
    pulse_res = client.get("/api/menubar/pulse?recent_limit=0&mode=lite")
    assert pulse_res.status_code == 200
    assert pulse_res.json()["plugins"]["today"] == 0
    assert pulse_res.json()["plugins"]["total"] == 0

    # /api/v1/today/pulse marks manual-only memory with is_manual_only=True
    today_res = client.get("/api/v1/today/pulse")
    assert today_res.status_code == 200
    today_data = today_res.json()
    assert today_data["recent_memories"][0]["is_manual_only"] is True
    assert today_data["echoes"][0]["is_manual_only"] is True
    store.close()


# ---------------------------------------------------------------------------
# Fix 14: Graph fit left-clipping, episode evidence_count, noisy project slugs,
#         chat neutrality, 7-tool copy, manifest version_name, channels & install-beta --tag
# ---------------------------------------------------------------------------
def test_provenance_graph_never_clips_left_column_at_1180_width() -> None:
    node_bin = shutil.which("node")
    assert node_bin
    graph_js = str(REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/memory_graph.js")
    script = r"""
const MG = require(process.argv[1]);
const ego3 = {
  mode: 'ego',
  focus_id: 'mem_1',
  nodes: [
    { id: 'ep_1', node_kind: 'episode', column: 0, label: 'QA Demo Episode', degree: 1 },
    { id: 'ev_1', node_kind: 'raw', column: 1, label: 'QA Demo Raw', degree: 2 },
    { id: 'mem_1', node_kind: 'memory', column: 2, label: 'QA Demo Memory', is_focus: true, degree: 1 },
  ],
  edges: [
    { id: 'e1', src: 'ev_1', dst: 'ep_1', edge_kind: 'in_episode' },
    { id: 'e2', src: 'mem_1', dst: 'ev_1', edge_kind: 'grounded_by' },
  ],
};
const layout = MG.computeLayout(ego3);
for (const vw of [440, 460, 475, 520, 740]) {
  const fit = MG.computeFitTransform(layout, vw, 540, { selectedId: 'mem_1' });
  const col0Left = fit.x + layout.columns[0].x * fit.k;
  if (fit.k < 0.80) throw new Error(`k below floor at vw=${vw}: ${fit.k}`);
  if (col0Left < 6) throw new Error(`Left column clipped at vw=${vw}: col0Left=${col0Left} (x=${fit.x}, k=${fit.k})`);
}
console.log('OK');
"""
    res = subprocess.run([node_bin, "-e", script, graph_js], capture_output=True, text=True, timeout=15.0)
    assert res.returncode == 0, res.stderr


def test_context_pack_episode_evidence_count_and_noise_project_filtering(tmp_path: Path) -> None:
    # Noise slugs rejected at normalization time
    for noisy in (
        "agent",
        "launchagents",
        "sessions",
        "macbook-air",
        "new-chat",
        "hi",
        "cl",
        "trash",
        "sleepimage",
        "gateway.err",
        "_t5ty7xj3195dhhp5l4w7s_c0000gn",
        "cb198f73874ddc51709ad9",
    ):
        assert is_noise_project_slug(noisy) is True, f"Expected noise slug: {noisy}"
        assert normalize_project_slug(noisy) is None

    assert normalize_project_slug("raw-memory") == "raw-memory"

    store = HubStore(tmp_path)
    now = now_ms()
    for idx in range(3):
        store.ingest_event(
            RawEventIn(
                source="ai_chat",
                kind="conversation_turn",
                t_start=now - (3 - idx) * 1000,
                actor="self",
                project="real-project",
                content={"title": "Rust Compiler Cache", "text": f"Enable sccache step {idx} for fast builds."},
                provenance={"connector": "codex", "source_id": f"ev-real-{idx}"},
                privacy={"tier": "shareable"},
            )
        )
    # Simulate legacy already-ingested noise project rows in SQLite
    with store._tx(True) as conn:
        conn.execute(
            """INSERT INTO raw_events
               (id, source, connector, source_id, kind, t_start, t_end, t_observed,
                actor, project, privacy_tier, title, body_text, event_json, deleted, revision, created_at, updated_at)
               VALUES ('ev_legacy_noise', 'ai_chat', 'codex', 'legacy-noise', 'turn', ?, ?, ?,
                       'self', 'launchagents', 'shareable', 'hi', 'hello', '{}', 0, 1, ?, ?)""",
            (now, now, now, now, now),
        )
    proj_names = [p["project"] for p in store.list_projects(agent=True)]
    assert "real-project" in proj_names
    assert "launchagents" not in proj_names

    pack = store.get_context_pack(query="sccache", project="real-project", agent=True, record_usage=False)
    assert pack["episodes"], "Expected episode match in context pack"
    assert pack["episodes"][0]["evidence_count"] == 3
    store.close()


def test_neutrality_copy_manifest_debug_chips_and_installer_tag_derivation(tmp_path: Path) -> None:
    # ChatInboxCollector doctor & readiness report use neutral 'chat' source
    doc = ChatInboxCollector(data_dir=tmp_path).doctor()
    assert doc["source"] == "chat"
    rep = build_readiness_report(data_dir=tmp_path)
    assert rep["channels"]["chat"]["source"] == "chat"

    # Agent connect descriptions reflect 7 tools (not stale 5)
    for spec in DEFAULT_AGENT_CLIENTS:
        assert "5 工具" not in spec.desc

    # Browser MV3 manifest version_name no longer stale beta.1
    manifest = json.loads((REPO_ROOT / "extensions/browser/manifest.json").read_text(encoding="utf-8"))
    assert manifest["version_name"] != "0.5.0-beta.1"

    # Debug sample chips are generic (zero author-specific questions)
    debug_js = (REPO_ROOT / "packages/eval/src/context_eval/workbench_assets/debug.js").read_text(encoding="utf-8")
    assert "手表录音界面怎么改" not in debug_js
    assert "App Store 状态去哪查" not in debug_js

    # install-beta.sh --tag derives matching wheel & DMG filenames
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/install-beta.sh"), "--tag", "v0.5.0-beta.6", "--dry-run"],
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert res.returncode == 0, res.stderr
    assert "context_instrumentality-0.5.0b6-py3-none-any.whl" in res.stdout
    assert "RawMemory-v0.5.0-beta.6-darwin-arm64.dmg" in res.stdout


def test_unconfigured_voice_and_clipboard_channels_show_pending_setup_zh_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));
const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#channels/voice',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/channels/status')) {
        return ok({
          channels: [
            { source: 'voice', product_name: 'Record for Agent', default_privacy: 'shareable', collector_name: 'audio', description: 'Apple Watch / iPhone audio library', counts: { total: 0 } },
            { source: 'clipboard', product_name: 'Clip for Agent', default_privacy: 'shareable', collector_name: 'clipcontext', description: 'macOS clipboard collector', counts: { total: 0 } },
          ],
          doctors: {
            audio: { available: false, library: { available: false }, inbox: { file_count: 0 }, asr: { sherpa_onnx_installed: false, sensevoice_ready: false } },
            clipcontext: { available: false, snapshot: { available: false }, raw_manifest: { available: false } },
          },
        });
      }
      if (u.startsWith('/api/channels/raw/stream')) {
        return ok({ items: [], total: 0, local_only: 0, shareable: 0, by_kind: {}, by_sub: {} });
      }
      return ok({});
    };
  },
});
async function run() {
  await new Promise((r) => setTimeout(r, 180));
  const w = dom.window;
  const voiceTxt = w.document.getElementById('tab-channels')?.textContent || '';
  w.selectChannel('clipboard');
  await new Promise((r) => setTimeout(r, 120));
  const clipTxt = w.document.getElementById('tab-channels')?.textContent || '';
  console.log(JSON.stringify({ errs: w.__errs, voiceTxt, clipTxt }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, script)
    assert out["errs"] == []
    assert "语音记录 待配置" in out["voiceTxt"]
    assert "语音记录 已就绪" not in out["voiceTxt"]
    assert "Apple Watch / iPhone audio library" not in out["voiceTxt"]
    assert "剪贴板 待配置" in out["clipTxt"]
    assert "剪贴板 已就绪" not in out["clipTxt"]
    assert "macOS clipboard collector" not in out["clipTxt"]


def test_today_manual_memory_stays_visible_with_manual_label_and_honest_dream_copy_jsdom(tmp_path: Path) -> None:
    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));
const nowTs = Date.now();
const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.fetch = async (url) => {
      const u = String(url);
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/v1/today/pulse')) {
        return ok({
          recall: { total_recalls: 0, used_this_week: 0, active_memories: 1, memories_count: 1, decisions_count: 0, top_memory: null },
          rhythm: { streak_days: 1, days: [], links_total: 0, active_sources_count: 1 },
          echoes: [{ id: 'mem_man_1', title: 'QA Demo Manual', body: 'QA Demo Manual Body', kind: 'fact', usage_count: 0, created_at: nowTs, evidence_count: 1, is_manual_only: true }],
          recent_memories: [{ id: 'mem_man_1', title: 'QA Demo Manual', body: 'QA Demo Manual Body', kind: 'fact', usage_count: 0, created_at: nowTs, evidence_count: 1, is_manual_only: true }],
        });
      }
      if (u.startsWith('/api/v1/feed/memory-diffs')) {
        return ok({ batches: [], acknowledged_through_ms: 0, acknowledged_ids: [] });
      }
      if (u.startsWith('/api/v1/dream/config')) {
        return ok({
          config: { enabled: true, runner_mode: 'auto', schedule_hour: 23, schedule_minute: 30, auto_triage_noise: true },
          scheduler: { schedule_label: '23:30', launchagent_installed: false, engine_host_mode: 'app-owned' },
          runners: { active_runner: 'codex', recommended_runner: 'codex', has_automated_runner: true, runners: [] },
        });
      }
      if (u.startsWith('/api/v1/dream/runs')) return ok({ runs: [] });
      return ok({});
    };
  },
});
async function run() {
  await new Promise((r) => setTimeout(r, 180));
  const w = dom.window;
  const tab = w.document.getElementById('tab-today');
  tab.querySelector('.hb-sched-pill').click();
  await new Promise((r) => setTimeout(r, 60));
  w.switchTab('memory-review');
  const feedTxt = w.document.querySelector('#hb-feed-host')?.textContent || '';
  const schedTxt = w.document.querySelector('#tab-organize .dc-sched-note')?.textContent || '';
  console.log(JSON.stringify({ errs: w.__errs, feedTxt, schedTxt }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    out = _run_jsdom(tmp_path, script)
    assert out["errs"] == []
    assert "QA Demo Manual" in out["feedTxt"]
    assert "近期新记忆都看过啦" not in out["feedTxt"]
    assert "手动记录" in out["feedTxt"]
    assert "1 条对话" not in out["feedTxt"]
    assert "安装桌面客户端后自动启用" not in out["schedTxt"]
    assert "保存设置" in out["schedTxt"]

