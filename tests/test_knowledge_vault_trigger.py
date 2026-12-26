"""Tests for User-Owned Karpathy Wiki Vault Manager, 0-Token Linter, Context Staging & Agent Trigger."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.knowledge_cards import KnowledgeCardStore
from context_hub.knowledge_vault import KnowledgeVaultManager
from context_hub.models import Privacy, Provenance, RawEventIn, now_ms
from context_hub.store import HubStore

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _find_jsdom_node_modules() -> Path | None:
    candidates: list[Path] = [_REPO_ROOT / "extensions" / "browser" / "node_modules"]
    try:
        common = subprocess.check_output(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=str(_REPO_ROOT),
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if common:
            common_path = Path(common)
            if not common_path.is_absolute():
                common_path = (_REPO_ROOT / common_path).resolve()
            candidates.append(common_path.parent / "extensions" / "browser" / "node_modules")
    except Exception:
        pass
    for cand in candidates:
        if (cand / "jsdom").is_dir():
            return cand
    return None


def _ev_voice(source_id: str, t_start: int, text: str) -> RawEventIn:
    return RawEventIn(
        source="voice",
        kind="transcript",
        t_start=t_start,
        t_end=t_start + 45_000,
        actor="self",
        content={"title": "语音随想", "text": text},
        context={},
        provenance=Provenance(connector="watch_audio", source_id=source_id),
        privacy=Privacy(tier="shareable"),
    )


def test_vault_init_overview_fast_lint_pending_and_path_confinement(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    vault_dir = tmp_path / "my_wiki_vault"
    kstore = KnowledgeCardStore(hub_dir)
    vm = KnowledgeVaultManager(hub_dir, kstore=kstore)

    init_res = vm.init_vault_skeleton(str(vault_dir))
    assert init_res["ok"] is True
    assert (vault_dir / "AGENTS.md").is_file()
    assert (vault_dir / "wiki" / "_index.md").is_file()
    assert (vault_dir / "wiki" / "log.md").is_file()

    # Seed concepts: 1 healthy (with backticked `[[wiki-link]]` prose that must NOT false-alarm),
    # 1 with a real broken link, and 1 orphan not referenced in _index.md
    (vault_dir / "wiki" / "concepts" / "agent-memory.md").write_text(
        "# Agent 记忆系统（Agent Memory）\n\n"
        "> 跨会话保持状态与按需加载的机制。\n\n"
        "## 核心要点\n"
        "- 文件系统 + 索引比纯向量检索更易审计\n"
        "- 语法说明里提到的 `[[wiki-link]]` 不应被误判为断链\n\n"
        "## 在知识库中的出现\n"
        "| 来源 | 上下文 |\n|---|---|\n| [[raw/articles/mem]] | 对比研究 |\n\n"
        "## 关联概念\n"
        "- [[concepts/context-engineering]]\n\n"
        "---\n*由 LLM 从 raw/ 数据编译，请勿手动编辑*\n",
        encoding="utf-8",
    )
    (vault_dir / "wiki" / "concepts" / "context-engineering.md").write_text(
        "# 上下文工程\n\n"
        "> 决定每轮给模型加载什么信息。\n\n"
        "## 关联概念\n"
        "- [[concepts/missing-target]]\n\n"
        "---\n*由 LLM 从 raw/ 数据编译，请勿手动编辑*\n",
        encoding="utf-8",
    )
    (vault_dir / "wiki" / "concepts" / "orphan-note.md").write_text(
        "# 孤儿概念\n\n> 没有放进总索引的概念。\n",
        encoding="utf-8",
    )
    (vault_dir / "raw" / "articles" / "mem.md").write_text("# 记忆文章\n\n正文内容" * 30, encoding="utf-8")
    (vault_dir / "wiki" / "_index.md").write_text(
        "# 知识库索引\n\n> 最后更新：2026-12-01\n\n"
        "- [[concepts/agent-memory]]\n"
        "- [[concepts/context-engineering]]\n",
        encoding="utf-8",
    )

    # Clippings: 1 real un-indexed article matching `agent-memory` + 1 archived pointer stub (must skip!)
    (vault_dir / "Clippings").mkdir(exist_ok=True)
    (vault_dir / "Clippings" / "new-memory-essay.md").write_text(
        "# Agent Memory 新架构观察\n\n讨论 agent-memory 的分层索引和按需加载策略，非常适合补充进现有概念页。" * 5,
        encoding="utf-8",
    )
    (vault_dir / "Clippings" / "archived-stub.md").write_text(
        "# 已归档（Clippings 指针）\n\n本文已归档至 `raw/articles/mem.md`。" * 5,
        encoding="utf-8",
    )

    ov = vm.get_overview()
    assert ov["configured"] is True
    assert ov["counts"]["concepts"] == 3
    assert ov["last_updated_date"] == "2026-12-01"
    assert ov["pending_vault_total"] == 1
    assert ov["pending_vault_files"][0]["rel_path"] == "Clippings/new-memory-essay.md"
    assert any(m["slug"] == "agent-memory" for m in ov["pending_vault_files"][0]["matched_concepts"])

    # 0-token lint catches ONLY real broken link (`missing-target`), ignores `` `[[wiki-link]]` ``, catches orphan
    lint = ov["lint"]
    assert lint["broken_links_count"] == 1
    assert lint["orphan_pages_count"] == 1
    assert lint["status"] == "needs_attention"
    assert any("missing-target" in iss["detail"] for iss in lint["issues"])
    assert not any("[[wiki-link]]" in iss["detail"] for iss in lint["issues"])

    # Security: path traversal MUST be rejected
    with pytest.raises(ValueError):
        vm.get_page_summary("../../etc/passwd")
    with pytest.raises(ValueError):
        vm.open_vault_file(rel_path="../outside.md", mode="default")


def test_stage_context_to_vault_and_trigger_agent_with_budget_cap(tmp_path: Path, monkeypatch, connect_test_agents) -> None:
    import context_hub.knowledge_vault as kv_mod

    hub_dir = tmp_path / "hub"
    vault_dir = tmp_path / "vault"
    store = HubStore(hub_dir)
    connect_test_agents(store.data_dir, "antigravity")
    base = now_ms() - 90 * 60_000
    v1 = store.ingest_event(
        _ev_voice(
            "vt_v1",
            base,
            "关于个人知识库触发器的想法：平时很难主动打开 Obsidian 整理剪藏，需要 Raw Memory 监控新增文件并按定时或手动触发 Agent 增量编译。" * 3,
        )
    )

    kstore = KnowledgeCardStore(hub_dir, hub_store=store)
    vm = KnowledgeVaultManager(hub_dir, kstore=kstore)
    vm.init_vault_skeleton(str(vault_dir))
    vm.update_config({"daily_llm_budget": 1, "runner_mode": "agy"})

    # 1. Stage voice cluster into Vault raw/rawmemory/ (and verify idempotent reuse)
    st1 = vm.stage_context_to_vault(voice_cluster_id=v1["event"]["id"])
    assert st1["ok"] is True and st1["reused"] is False
    assert st1["rel_path"].startswith("raw/rawmemory/")
    staged_file = vault_dir / st1["rel_path"]
    assert staged_file.is_file()
    staged_txt = staged_file.read_text(encoding="utf-8")
    assert v1["event"]["id"] in staged_txt

    st2 = vm.stage_context_to_vault(voice_cluster_id=v1["event"]["id"])
    assert st2["ok"] is True and st2["reused"] is True
    assert st2["rel_path"] == st1["rel_path"]

    # 2. Trigger mocked Agent CLI `ingest` -> verifies file diff audit, 0 raw tampering, budget accounting
    cli_calls: list[list[str]] = []
    monkeypatch.setattr(
        kv_mod,
        "detect_dream_runners",
        lambda _root, config=None: {
            "runners": [{"kind": "agy", "tier": "cli", "ready": True, "executable": "/usr/local/bin/agy"}],
        },
    )

    def _fake_cli(argv, *, stdin_text, cwd, env, timeout_seconds):
        cli_calls.append(argv)
        # Verify active_run is visible while CLI is executing & concurrent triggers are rejected cleanly
        ar = vm.get_active_run()
        assert ar is not None
        assert ar["action"] == "ingest"
        assert ar["runner"] == "agy"
        assert ar["phase"] == "running"
        assert ar["elapsed_seconds"] >= 0
        busy_res = vm.trigger_vault_agent(action="compile", trigger_source="manual")
        assert busy_res["ok"] is False
        assert busy_res["busy"] is True
        assert busy_res["error"] == "trigger_already_running"
        # Simulate Agent creating a wiki concept page & appending log.md without touching raw/
        (Path(cwd) / "wiki" / "concepts" / "agent-trigger.md").write_text(
            "# Agent 触发器\n\n> 按手动或定时调度增量编译知识库。\n\n---\n*由 LLM 从 raw/ 数据编译，请勿手动编辑*\n",
            encoding="utf-8",
        )
        log_p = Path(cwd) / "wiki" / "log.md"
        log_p.write_text(
            log_p.read_text(encoding="utf-8") + "\n## [2026-12-08] ingest | 触发器设计\n- Finding: 新增概念页\n",
            encoding="utf-8",
        )
        return 0, json.dumps({"ok": True, "summary": "已增量新增 agent-trigger 概念页", "touched_pages": ["wiki/concepts/agent-trigger.md"]}), "", False

    monkeypatch.setattr(kv_mod, "_run_subprocess_with_pgkill", _fake_cli)
    monkeypatch.setattr(kv_mod, "_unwrap_cli_response_text", lambda _kind, out: out)

    assert vm.get_active_run() is None
    res = vm.trigger_vault_agent(action="ingest", target_paths=[st1["rel_path"]], trigger_source="manual")
    assert vm.get_active_run() is None
    assert res["ok"] is True
    assert len(cli_calls) == 1
    assert "wiki/concepts/agent-trigger.md" in res["files_added"]
    assert "wiki/log.md" in res["files_modified"]
    assert res["raw_tampered"] == []
    assert res["budget"]["used_today"] == 1
    assert res["budget"]["remaining"] == 0

    # 3. Scheduled trigger respects daily_llm_budget=1 and skips cleanly with 0 extra CLI calls
    res_cap = vm.trigger_vault_agent(action="compile", trigger_source="scheduled")
    assert res_cap["skipped"] is True
    assert res_cap["reason"] == "daily_budget_reached"
    assert len(cli_calls) == 1


def test_vault_api_routes_and_lightweight_overview_jsdom(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_api"
    vault_dir = tmp_path / "vault_api"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # Unconfigured overview returns configured=False cleanly
    r0 = client.get("/api/v1/knowledge/vault/overview")
    assert r0.status_code == 200
    assert r0.json()["configured"] is False

    # Init skeleton via API
    r_init = client.post("/api/v1/knowledge/vault/init", json={"target_dir": str(vault_dir)})
    assert r_init.status_code == 200
    assert r_init.json()["ok"] is True

    # Config update for timer trigger, full-vault MCP recall, and open_mode
    r_cfg = client.post(
        "/api/v1/knowledge/vault/config",
        json={
            "trigger_mode": "daily",
            "schedule_hour": 22,
            "schedule_minute": 15,
            "daily_llm_budget": 5,
            "mcp_recall_enabled": True,
            "open_mode": "default",
        },
    )
    assert r_cfg.status_code == 200
    assert r_cfg.json()["config"]["trigger_mode"] == "daily"
    assert r_cfg.json()["config"]["daily_llm_budget"] == 5
    assert r_cfg.json()["config"]["mcp_recall_enabled"] is True
    assert r_cfg.json()["config"]["open_mode"] == "default"

    # Seed two interlinked wiki pages and verify graph.edges + full-vault MCP recall toggle
    (vault_dir / "wiki" / "concepts" / "agent-memory.md").write_text(
        "# Agent 记忆系统\n\n> 跨会话保持状态与按需加载，关联 [[concepts/harness-engineering]]。\n\n## 核心要点\n- 文件系统载体\n",
        encoding="utf-8",
    )
    (vault_dir / "wiki" / "concepts" / "harness-engineering.md").write_text(
        "# Harness Engineering\n\n> 塑造 Agent 运行环境使其可靠工作的工程实践。\n",
        encoding="utf-8",
    )
    r_ov = client.get("/api/v1/knowledge/vault/overview")
    assert r_ov.status_code == 200
    ov_json = r_ov.json()
    assert ov_json["configured"] is True
    assert ov_json["active_run"] is None
    assert len(ov_json["graph"]["edges"]) == 1

    mgr = KnowledgeVaultManager(hub_dir)
    mcp_hit = mgr.recall_for_mcp("Agent 记忆系统")
    assert mcp_hit is not None
    assert mcp_hit["vault_name"] == vault_dir.name
    assert len(mcp_hit["hits"]) >= 1
    assert mcp_hit["hits"][0]["rel_path"] == "wiki/concepts/agent-memory.md"
    assert Path(mcp_hit["hits"][0]["abs_path"]).is_file()

    # Toggling full-vault MCP recall off stops exposing vault notes immediately
    mgr.update_config({"mcp_recall_enabled": False})
    assert mgr.recall_for_mcp("Agent 记忆系统") is None
    mgr.update_config({"mcp_recall_enabled": True})

    # Verify real MCP server `recall_memory` attaches `knowledge_vault` when enabled
    import asyncio

    from context_hub.mcp_server import build_mcp_server

    mcp_srv = build_mcp_server(HubStore(hub_dir), profile="compact")
    _, tool_res = asyncio.run(mcp_srv.call_tool("recall_memory", {"query": "Agent 记忆系统"}))
    assert isinstance(tool_res, dict)
    assert "knowledge_vault" in tool_res
    assert tool_res["knowledge_vault"]["hits"][0]["rel_path"] == "wiki/concepts/agent-memory.md"

    # Path traversal blocked at API boundary (HTTP 400)
    r_bad = client.get("/api/v1/knowledge/vault/page?path=../../etc/passwd")
    assert r_bad.status_code == 400

    # Verify JSDOM renders the Editorial Monochrome Atlas UI cleanly with strict XSS escaping
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin and jsdom_dir is not None

    payload_path = tmp_path / "vault_ui_payload.json"
    payload_path.write_text(json.dumps({"html": _render_workbench_html()}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));
const xss = '<img src=x onerror="window.__xss=1">';

const dom = new JSDOM(data.html, { url: 'http://127.0.0.1:8765/', runScripts: 'dangerously', pretendToBeVisual: true });
const w = dom.window;
w.__errs = [];
w.__xss = 0;
w.__posts = [];
w.addEventListener('error', (e) => w.__errs.push(String(e.message || e.error || e)));
w.matchMedia = () => ({ matches: true, addEventListener: () => {} });
w.requestAnimationFrame = () => 0;

const overviewPayload = {
  configured: true,
  config: { vault_path: '/tmp/my-vault', trigger_mode: 'daily', schedule_hour: 23, schedule_minute: 30, runner_mode: 'agy', daily_llm_budget: 3, mcp_recall_enabled: true, open_mode: 'default' },
  context_config: { include_voice_clusters: true, include_browser_reads: true, include_ai_chat: false, browser_min_chars: 500, local_only_channels_enabled: false, local_only_title_allowlist: [] },
  budget: { day: '2026-12-08', used_today: 0, daily_limit: 3, remaining: 3 },
  storage: { name: 'BENZEMA', path: '/tmp/my-vault', storage_type: 'github', storage_label: 'GitHub 仓库', git_branch: 'main', git_dirty: 2, has_obsidian: true, kb_skills: ['kb-ingest', 'kb-compile', 'kb-lint'] },
  counts: { concepts: 2, maps: 1, connections: 0, total: 3 },
  last_updated_date: '2026-11-04',
  days_since_update: 34,
  pages: [
    { rel_path: 'wiki/concepts/agent-memory.md', slug: 'agent-memory', category: 'concept', category_label: '概念', title: 'Agent 记忆系统 ' + xss, summary: '跨会话保持状态与按需加载。' + xss, bullets: ['要点一', '要点二', '要点三'], links: ['concepts/harness-engineering'], link_count: 1, degree: 1, source_count: 4, updated_date: '2026-11-04' },
    { rel_path: 'wiki/concepts/harness-engineering.md', slug: 'harness-engineering', category: 'concept', category_label: '概念', title: 'Harness Engineering', summary: '可靠 Agent 工程外壳', bullets: ['前馈与反馈'], links: ['concepts/agent-memory'], link_count: 1, degree: 1, source_count: 6, updated_date: '2026-11-04' }
  ],
  graph: { edges: [[0, 1]] },
  logs: [{ date: '2026-11-04', action: 'query', title: '上下文采集研究', finding: '整理了多渠道方案' }],
  pending_vault_total: 1,
  pending_vault_files: [{ rel_path: 'Clippings/test.md', folder: 'Clippings', title: '新剪藏文章 ' + xss, excerpt: '文章摘要', char_len: 1200, date: '2026-12-08', matched_concepts: [{ slug: 'agent-memory', title: 'Agent 记忆系统' }] }],
  raw_candidates: [{ source_key: 'voice:ev_1', voice_cluster_id: 'ev_1', source_label: '语音录音', title: '手表随想', event_count: 3, idle_ready: true, idle_minutes_ago: 40, matched_concepts: [] }],
  lint: { status: 'healthy', broken_links_count: 0, orphan_pages_count: 0, pending_inbox_count: 1, issues: [] },
  active_run: null,
  trigger_runs: []
};

let resolveTriggerFetch = null;
w.fetch = async (url, opts) => {
  const u = String(url);
  const method = (opts && opts.method) || 'GET';
  const body = opts && opts.body ? JSON.parse(opts.body) : null;
  if (method !== 'GET') w.__posts.push({ url: u, body });
  const okJson = (obj) => ({ ok: true, status: 200, json: async () => obj });
  if (u.startsWith('/api/v1/knowledge/vault/overview')) return okJson(overviewPayload);
  if (u.startsWith('/api/v1/knowledge/vault/open')) return okJson({ ok: true, mode: body.mode, path: '/tmp/my-vault/' + body.rel_path });
  if (u.startsWith('/api/v1/knowledge/vault/stage')) return okJson({ ok: true, staged: { rel_path: 'raw/rawmemory/staged-1.md' } });
  if (u.startsWith('/api/v1/knowledge/vault/trigger')) {
    return new Promise((resolve) => {
      resolveTriggerFetch = () => resolve(okJson({
        ok: true,
        runner: 'agy',
        files_added: ['wiki/concepts/new-note.md'],
        files_modified: ['wiki/log.md'],
      }));
    });
  }
  if (u.startsWith('/api/v1/knowledge/status')) return okJson({ draft_count: 0, archived_count: 0, config: overviewPayload.context_config, vault: { configured: true } });
  return okJson({ ok: true, items: [], total: 0 });
};

async function run() {
  await new Promise((r) => setTimeout(r, 120));
  w.switchTab('knowledge');
  await new Promise((r) => setTimeout(r, 150));

  const tab = w.document.getElementById('tab-knowledge');
  const hasAtlasCanvas = Boolean(tab.querySelector('#knAtlasCanvas'));
  const hasNoSearchInput = !tab.querySelector('input[type="search"]');
  const hasGraphListToggle = Boolean(
    tab.querySelector('[data-kn-action="vault-mode"][data-view-mode="graph"]') &&
    tab.querySelector('[data-kn-action="vault-mode"][data-view-mode="list"]')
  );

  // Open Pending Inbox popover -> verify ONE unified list with BOTH directory sections and ZERO tab switcher
  tab.querySelector('[data-kn-action="vault-toggle-inbox"]')?.click();
  const hasNoInboxTabs = !tab.querySelector('.kn-inbox-pop .md-seg');
  const hasBothInboxSections = Boolean(
    tab.querySelector('[data-kn-inbox-sec="vault"]') &&
    tab.querySelector('[data-kn-inbox-sec="raw"]')
  );
  const hasBothPendingItemsInOneList = Boolean(
    tab.textContent.includes('新剪藏文章') &&
    tab.textContent.includes('手表随想')
  );
  const organizeBtnBefore = tab.querySelector('[data-kn-action="vault-organize-inbox"]');
  const hasOrganizeBtn = Boolean(organizeBtnBefore);

  // Check 1 Vault item + 1 Raw item across BOTH directories
  const vaultChk = tab.querySelector('[data-kn-vault-target="Clippings/test.md"]');
  vaultChk.checked = true;
  vaultChk.dispatchEvent(new w.Event('change', { bubbles: true }));
  const rawChk = tab.querySelector('[data-kn-raw-target="voice:ev_1"]');
  rawChk.checked = true;
  rawChk.dispatchEvent(new w.Event('change', { bubbles: true }));
  const organizeBtnSelectedText = tab.querySelector('[data-kn-action="vault-organize-inbox"]')?.textContent || '';

  // Click organize -> verify live organizing state mid-flight
  tab.querySelector('[data-kn-action="vault-organize-inbox"]')?.click();
  await new Promise((r) => setTimeout(r, 40));

  const liveBtnActive = Boolean(tab.querySelector('.kn-btn-organizing'));
  const liveHudActive = Boolean(tab.querySelector('.kn-atlas-meta-live'));
  const liveBannerActive = Boolean(tab.querySelector('.kn-org-banner') && tab.querySelector('.kn-live-bar'));
  const liveItemsCount = tab.querySelectorAll('.kn-stage-item.is-organizing').length;
  const liveBtnDisabled = Boolean(tab.querySelector('[data-kn-action="vault-organize-inbox"]')?.disabled);

  // Finish trigger fetch -> verify completion banner and batched targets
  if (resolveTriggerFetch) resolveTriggerFetch();
  await new Promise((r) => setTimeout(r, 80));

  const stagePost = w.__posts.find((p) => p.url.includes('/api/v1/knowledge/vault/stage'));
  const triggerPost = w.__posts.find((p) => p.url.includes('/api/v1/knowledge/vault/trigger'));
  const liveClearedAfter = !tab.querySelector('.kn-btn-organizing') && !tab.querySelector('.kn-org-banner');
  const resultBannerText = tab.querySelector('.kn-org-result.is-ok')?.textContent || '';

  // Also verify backend active_run hydration renders live organizing state on reload
  overviewPayload.active_run = {
    action: 'ingest',
    runner: 'claude',
    started_at: Date.now() - 4000,
    target_paths: ['Clippings/test.md'],
    phase: 'running',
  };
  await w.loadKnowledgeVaultOverview();
  const serverActiveHydrated = Boolean(tab.querySelector('.kn-btn-organizing') && tab.querySelector('.kn-org-banner'));
  overviewPayload.active_run = null;
  await w.loadKnowledgeVaultOverview();

  // Open Settings popover -> verify full-vault MCP toggle & open_mode selector
  tab.querySelector('[data-kn-action="toggle-settings"]')?.click();
  const hasMcpToggle = Boolean(tab.querySelector('#knVaultCfgMcp'));
  const hasOpenModeSelect = Boolean(tab.querySelector('#knVaultCfgOpenMode'));
  tab.querySelector('[data-kn-action="toggle-settings"]')?.click();

  // Switch to List view -> click row -> open clean editorial inspector (no per-note permission box) -> click 打开原文件
  tab.querySelector('[data-kn-action="vault-mode"][data-view-mode="list"]')?.click();
  tab.querySelector('.kn-atlas-list-row')?.click();
  const inspectorEl = tab.querySelector('.kn-atlas-inspector');
  const inspectorHasThirdBullet = Boolean(inspectorEl && inspectorEl.textContent.includes('要点三'));
  const inspectorNoPerNotePerm = Boolean(inspectorEl && !inspectorEl.textContent.includes('不给 AI 看'));

  inspectorEl?.querySelector('[data-kn-action="vault-open"]')?.click();
  await new Promise((r) => setTimeout(r, 60));
  const openPost = w.__posts.find((p) => p.url.includes('/api/v1/knowledge/vault/open'));

  // Switch to Logs tab inside list view
  tab.querySelector('[data-kn-action="vault-cat"][data-cat="logs"]')?.click();
  const hasLogEntry = tab.textContent.includes('上下文采集研究');

  console.log(JSON.stringify({
    errs: w.__errs,
    xss: w.__xss,
    hasAtlasCanvas,
    hasNoSearchInput,
    hasGraphListToggle,
    hasNoInboxTabs,
    hasBothInboxSections,
    hasBothPendingItemsInOneList,
    hasOrganizeBtn,
    organizeBtnSelectedText,
    liveBtnActive,
    liveHudActive,
    liveBannerActive,
    liveItemsCount,
    liveBtnDisabled,
    stagePostOk: Boolean(stagePost && stagePost.body.trigger_ingest === false && stagePost.body.voice_cluster_id === 'ev_1'),
    triggerPostTargets: triggerPost ? triggerPost.body.target_paths : [],
    liveClearedAfter,
    resultBannerText,
    serverActiveHydrated,
    hasMcpToggle,
    hasOpenModeSelect,
    inspectorHasThirdBullet,
    inspectorNoPerNotePerm,
    openPostOk: Boolean(openPost && openPost.body.rel_path === 'wiki/concepts/agent-memory.md' && openPost.body.mode === 'auto'),
    hasLogEntry,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run([node_bin, "-e", script, str(payload_path)], capture_output=True, text=True, env=env, timeout=30.0)
    assert proc.returncode == 0, f"JSDOM failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads([ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1])
    assert out["errs"] == []
    assert out["xss"] == 0
    assert out["hasAtlasCanvas"] is True
    assert out["hasNoSearchInput"] is True
    assert out["hasGraphListToggle"] is True
    assert out["hasNoInboxTabs"] is True
    assert out["hasBothInboxSections"] is True
    assert out["hasBothPendingItemsInOneList"] is True
    assert out["hasOrganizeBtn"] is True
    assert "整理已选 (2)" in out["organizeBtnSelectedText"]
    assert out["liveBtnActive"] is True
    assert out["liveHudActive"] is True
    assert out["liveBannerActive"] is True
    assert out["liveItemsCount"] == 2
    assert out["liveBtnDisabled"] is True
    assert out["stagePostOk"] is True
    assert out["triggerPostTargets"] == ["Clippings/test.md", "raw/rawmemory/staged-1.md"]
    assert out["liveClearedAfter"] is True
    assert "+1 / ~1 文件" in out["resultBannerText"]
    assert out["serverActiveHydrated"] is True
    assert out["hasMcpToggle"] is True
    assert out["hasOpenModeSelect"] is True
    assert out["inspectorHasThirdBullet"] is True
    assert out["inspectorNoPerNotePerm"] is True
    assert out["openPostOk"] is True
    assert out["hasLogEntry"] is True


def test_legacy_daemon_disabled_by_default_and_status_expanduser_counts(tmp_path: Path, monkeypatch) -> None:
    from context_eval.workbench_knowledge import KnowledgeBackgroundScheduler

    fake_home = tmp_path / "home"
    vault_dir = fake_home / "MyVault"
    hub_dir = tmp_path / "hub_sched"
    HubStore(hub_dir)
    kstore = KnowledgeCardStore(hub_dir)
    vm = KnowledgeVaultManager(hub_dir, kstore=kstore)
    vm.init_vault_skeleton(str(vault_dir))
    (vault_dir / "wiki" / "concepts" / "focus.md").write_text("# 专注力\n\n> 深度工作原则。\n", encoding="utf-8")
    (vault_dir / "Clippings").mkdir(exist_ok=True)
    (vault_dir / "Clippings" / "article.md").write_text("# 新剪藏\n\n" + ("长文内容摘要。" * 30), encoding="utf-8")

    # 1. Default scheduler MUST NOT silently invoke legacy kstore.scan_closed_contexts()
    scan_calls: list[dict[str, object]] = []
    monkeypatch.setattr(kstore, "scan_closed_contexts", lambda **kw: scan_calls.append(kw) or {"created": []})
    sched_default = KnowledgeBackgroundScheduler(kstore, vault_manager=vm)
    assert sched_default.enable_legacy_cards_daemon is False
    sched_default._tick_legacy_cards()
    assert scan_calls == []

    # Opt-in legacy daemon flag still works when explicitly enabled
    sched_opt_in = KnowledgeBackgroundScheduler(kstore, vault_manager=vm, enable_legacy_cards_daemon=True)
    sched_opt_in._tick_legacy_cards()
    assert len(scan_calls) == 1

    # 2. `/api/v1/knowledge/status` resolves `~/` paths via expanduser() and exposes lightweight Vault counts
    monkeypatch.setenv("HOME", str(fake_home))
    (hub_dir / "knowledge_vault_config.json").write_text(
        json.dumps({"vault_path": "~/MyVault", "trigger_mode": "manual"}),
        encoding="utf-8",
    )
    client = TestClient(create_workbench_app(hub_dir))
    r_st = client.get("/api/v1/knowledge/status")
    assert r_st.status_code == 200
    v_st = r_st.json()["vault"]
    assert v_st["configured"] is True
    assert v_st["page_count"] == 1
    assert v_st["pending_vault_total"] == 1


def test_staged_raw_candidates_excluded_from_inbox_without_duplication(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_dedupe"
    vault_dir = tmp_path / "vault_dedupe"
    store = HubStore(hub_dir)
    base = now_ms() - 90 * 60_000
    v1 = store.ingest_event(
        _ev_voice(
            "vt_dedupe_1",
            base,
            "关于双分区待整理队列去重的设计：当素材从 Raw Memory 写入 raw/rawmemory 后，必须从新采集候选列表消失，避免重复展示与重复触发。" * 3,
        )
    )
    kstore = KnowledgeCardStore(hub_dir, hub_store=store)
    vm = KnowledgeVaultManager(hub_dir, kstore=kstore)
    vm.init_vault_skeleton(str(vault_dir))

    ov_before = vm.get_overview()
    assert ov_before["pending_vault_total"] == 0
    before_keys = [c["source_key"] for c in ov_before["raw_candidates"]]
    assert len(before_keys) >= 1
    target_key = before_keys[0]

    # Stage candidate into raw/rawmemory/
    staged = vm.stage_context_to_vault(voice_cluster_id=v1["event"]["id"])
    assert staged["ok"] is True
    assert staged["source_key"] == target_key

    # After staging: present in `pending_vault_files`, completely excluded from `raw_candidates`
    ov_after = vm.get_overview()
    assert ov_after["pending_vault_total"] == 1
    assert ov_after["pending_vault_files"][0]["rel_path"] == staged["rel_path"]
    assert target_key not in [c["source_key"] for c in ov_after["raw_candidates"]]

    # Even without vault_staged_sources.json (e.g. pre-existing staged files), frontmatter scan excludes it
    vm.staged_sources_path.unlink(missing_ok=True)
    ov_fm = vm.get_overview()
    assert target_key not in [c["source_key"] for c in ov_fm["raw_candidates"]]

    # Re-staging reuses the existing file and restores persisted manifest; removing the raw file after compilation keeps it excluded
    reused = vm.stage_context_to_vault(voice_cluster_id=v1["event"]["id"])
    assert reused["reused"] is True
    (vault_dir / staged["rel_path"]).unlink()
    ov_compiled = vm.get_overview()
    assert ov_compiled["pending_vault_total"] == 0
    assert target_key not in [c["source_key"] for c in ov_compiled["raw_candidates"]]


def test_standard_obsidian_vault_indexing_and_mcp_recall_cache_and_tiebreak(tmp_path: Path, monkeypatch) -> None:
    import asyncio

    import context_hub.knowledge_vault as kv_mod
    from context_hub.mcp_server import build_mcp_server

    hub_dir = tmp_path / "hub_obs"
    obs_dir = tmp_path / "obsidian_vault"
    store = HubStore(hub_dir)

    # Standard Obsidian vault (NO wiki/ directory!) with ignored meta/system dirs & nested notes
    (obs_dir / ".obsidian").mkdir(parents=True)
    (obs_dir / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    (obs_dir / ".git").mkdir()
    (obs_dir / ".git" / "ignored.md").write_text("# Should ignore\n", encoding="utf-8")
    (obs_dir / "templates").mkdir()
    (obs_dir / "templates" / "daily.md").write_text("# Template\n", encoding="utf-8")
    (obs_dir / "raw").mkdir()
    (obs_dir / "raw" / "clip.md").write_text("# Raw clip\n", encoding="utf-8")
    (obs_dir / "AGENTS.md").write_text("# AGENTS\n", encoding="utf-8")
    (obs_dir / "index.md").write_text("# Index\n", encoding="utf-8")
    (obs_dir / "log.md").write_text("# Log\n", encoding="utf-8")
    (obs_dir / "README.md").write_text("# Readme\n", encoding="utf-8")

    (obs_dir / "Notes").mkdir()
    (obs_dir / "Projects").mkdir()
    note_arch = obs_dir / "Notes" / "Agent-Architecture.md"
    note_mem = obs_dir / "Projects" / "Memory-Core.md"
    note_old = obs_dir / "Notes" / "alpha-cache-old.md"
    note_new = obs_dir / "Notes" / "alpha-cache-new.md"

    note_arch.write_text(
        "# Agent Architecture\n\n> Modular local agent orchestration linked to [[Projects/Memory-Core]].\n",
        encoding="utf-8",
    )
    note_mem.write_text(
        "# Memory Core\n\n> Local-first personal memory paired with [[Agent-Architecture]].\n",
        encoding="utf-8",
    )
    note_old.write_text(
        "# Alpha Cache Guide\n\n> Alpha Cache deterministic tie-break check.\n",
        encoding="utf-8",
    )
    note_new.write_text(
        "# Alpha Cache Guide\n\n> Alpha Cache deterministic tie-break check.\n",
        encoding="utf-8",
    )
    # Set explicit mtimes so alpha-cache-old is older (2025-05-01) and alpha-cache-new is newer (2026-12-08)
    os.utime(note_old, (1746057600, 1746057600))
    os.utime(note_new, (1796688000, 1796688000))

    vm = KnowledgeVaultManager(hub_dir, hub_store=store)
    vm.update_config({"vault_path": str(obs_dir), "mcp_recall_enabled": True})

    ov = vm.get_overview()
    assert ov["configured"] is True
    assert ov["counts"]["total"] == 4
    indexed_paths = {p["rel_path"] for p in ov["pages"]}
    assert indexed_paths == {
        "Notes/Agent-Architecture.md",
        "Projects/Memory-Core.md",
        "Notes/alpha-cache-old.md",
        "Notes/alpha-cache-new.md",
    }
    assert len(ov["graph"]["edges"]) == 1
    assert ov["lint"]["broken_links_count"] == 0

    # Newest-date-first tie-breaking when scores are equal
    tie_res = vm.recall_for_mcp("Alpha Cache")
    assert tie_res is not None
    assert tie_res["hits"][0]["rel_path"] == "Notes/alpha-cache-new.md"
    assert tie_res["hits"][1]["rel_path"] == "Notes/alpha-cache-old.md"

    # Mtime-based index cache: repeated recall hits cache with 0 re-parses; editing 1 file parses ONLY 1 file
    parse_calls: list[str] = []
    orig_parse = kv_mod._parse_markdown_overview

    def _spy_parse(path: Path, vault_root: Path, category: str):
        parse_calls.append(path.name)
        return orig_parse(path, vault_root, category)

    monkeypatch.setattr(kv_mod, "_parse_markdown_overview", _spy_parse)
    vm2 = KnowledgeVaultManager(hub_dir, hub_store=store)
    hit_cached = vm2.recall_for_mcp("Agent Architecture")
    assert hit_cached is not None
    assert parse_calls == []

    note_arch.write_text(
        "# Agent Architecture v2\n\n> Updated modular local agent orchestration linked to [[Projects/Memory-Core]].\n",
        encoding="utf-8",
    )
    os.utime(note_arch, (1796774400, 1796774400))
    hit_after_edit = vm2.recall_for_mcp("Agent Architecture")
    assert hit_after_edit is not None
    assert parse_calls == ["Agent-Architecture.md"]

    # Compact MCP `recall_memory`: docstring mentions Knowledge Vault & includes hits across auto / project / recent
    mcp_srv = build_mcp_server(store, profile="compact")
    tools = asyncio.run(mcp_srv.list_tools())
    recall_tool = next(t for t in tools if t.name == "recall_memory")
    assert "Knowledge Vault" in (recall_tool.description or "")

    for sc, extra in (
        ("auto", {"query": "Agent Architecture"}),
        ("project", {"project": "demo-proj", "query": "Agent Architecture"}),
        ("recent", {"query": "Agent Architecture"}),
    ):
        _, res = asyncio.run(mcp_srv.call_tool("recall_memory", {"scope": sc, **extra}))
        assert isinstance(res, dict)
        assert "knowledge_vault" in res, f"Missing knowledge_vault for scope={sc}"
        assert res["knowledge_vault"]["hits"][0]["rel_path"] == "Notes/Agent-Architecture.md"


def test_vault_oserror_400_and_obsidian_fallback_mode(tmp_path: Path, monkeypatch) -> None:
    import context_hub.knowledge_vault as kv_mod

    hub_dir = tmp_path / "hub_err"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # 1. `/vault/init` targeting an existing regular file MUST return HTTP 400 (not 500)
    blocker_file = tmp_path / "not_a_dir.txt"
    blocker_file.write_text("file", encoding="utf-8")
    r_file = client.post("/api/v1/knowledge/vault/init", json={"target_dir": str(blocker_file)})
    assert r_file.status_code == 400

    # 2. Simulated OSError in `/vault/init` and `/vault/stage` returns HTTP 400 (not 500)
    monkeypatch.setattr(
        KnowledgeVaultManager,
        "init_vault_skeleton",
        lambda self, target_dir: (_ for _ in ()).throw(PermissionError("read-only filesystem")),
    )
    r_init_perm = client.post("/api/v1/knowledge/vault/init", json={"target_dir": str(tmp_path / "ro")})
    assert r_init_perm.status_code == 400

    monkeypatch.setattr(
        KnowledgeVaultManager,
        "stage_context_to_vault",
        lambda self, **kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    r_stage_err = client.post("/api/v1/knowledge/vault/stage", json={"episode_id": "ep_1"})
    assert r_stage_err.status_code == 400

    # 3. `open_vault_file(mode="obsidian")` returns truthful `"mode": "default"` when Obsidian.app is absent
    vault_dir = tmp_path / "vault_open"
    vault_dir.mkdir()
    note_p = vault_dir / "sample.md"
    note_p.write_text("# Sample\n", encoding="utf-8")
    vm = KnowledgeVaultManager(hub_dir)
    vm.update_config({"vault_path": str(vault_dir), "open_mode": "obsidian"})

    popen_cmds: list[list[str]] = []
    monkeypatch.setattr(kv_mod.sys, "platform", "darwin")
    monkeypatch.setattr(kv_mod.subprocess, "Popen", lambda cmd, **kw: popen_cmds.append(list(cmd)))
    orig_exists = Path.exists

    def _no_obsidian_exists(self: Path) -> bool:
        if self.name == "Obsidian.app":
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", _no_obsidian_exists)
    opened = vm.open_vault_file(rel_path="sample.md", mode="obsidian")
    assert opened["ok"] is True
    assert opened["mode"] == "default"
    assert popen_cmds and popen_cmds[0][0] == "open" and not popen_cmds[0][1].startswith("obsidian://")


def test_vault_ui_hardening_settings_unbind_lint_nocli_session_empty_raf_today_jsdom(tmp_path: Path) -> None:
    # Verify U4: `.kn-*` CSS uses `--md-sys-typescale-font-mono`, zero undefined `var(--mono)`
    css_src = (
        _REPO_ROOT / "packages" / "eval" / "src" / "context_eval" / "workbench_assets" / "workbench.css"
    ).read_text(encoding="utf-8")
    kn_idx = css_src.find("Three-Pillar Unified Memory Navigation & Knowledge Visual Workbench")
    assert kn_idx != -1
    kn_css = css_src[kn_idx:]
    assert "var(--mono)" not in kn_css
    assert "var(--md-sys-typescale-font-mono)" in kn_css

    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin and jsdom_dir is not None

    payload_path = tmp_path / "vault_hardening_payload.json"
    payload_path.write_text(json.dumps({"html": _render_workbench_html()}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

let statusPayload = {
  draft_count: 5,
  archived_count: 0,
  config: { include_voice_clusters: true, include_browser_reads: true, include_ai_chat: false, local_only_channels_enabled: false, local_only_title_allowlist: [] },
  vault: { configured: true, vault_path: '/tmp/my-vault', trigger_mode: 'daily', page_count: 8, pending_vault_total: 2 },
};

let overviewPayload = {
  configured: true,
  config: {
    vault_path: '/tmp/my-vault',
    trigger_mode: 'daily',
    schedule_hour: 0,
    schedule_minute: 0,
    schedule_weekday: 2,
    idle_min_items: 6,
    runner_mode: 'auto',
    daily_llm_budget: 9,
    mcp_recall_enabled: true,
    open_mode: 'default',
  },
  context_config: {
    include_voice_clusters: true,
    include_browser_reads: true,
    include_ai_chat: false,
    browser_min_chars: 500,
    local_only_channels_enabled: false,
    local_only_title_allowlist: [],
  },
  budget: { day: '2026-12-08', used_today: 0, daily_limit: 9, remaining: 9 },
  runners: { has_automated_runner: false, active_runner: null },
  storage: { name: 'MyVault', path: '/tmp/my-vault', storage_type: 'local', storage_label: '本地目录' },
  counts: { concepts: 0, maps: 0, connections: 0, total: 0 },
  last_updated_date: '2026-12-08',
  days_since_update: 0,
  pages: [],
  graph: { edges: [] },
  logs: [],
  pending_vault_total: 2,
  pending_vault_files: [{ rel_path: 'Clippings/inbox1.md', folder: 'Clippings', title: '待整理文章', char_len: 900, date: '2026-12-08', matched_concepts: [] }],
  raw_candidates: [],
  lint: {
    status: 'needs_attention',
    broken_links_count: 1,
    orphan_pages_count: 0,
    pending_inbox_count: 2,
    issues: [{ severity: 'warn', kind: 'broken_link', page: 'Notes/a.md', detail: '断链 [[missing-page]]' }],
  },
  active_run: null,
  trigger_runs: [],
};

let nextRafId = 1;
const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#today',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__posts = [];
    win.__copied = [];
    win.__rafCalls = 0;
    win.__rafQueue = [];
    win.localStorage.setItem('rawmemory_quickstart_dismissed_v1', '1');
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener: () => {}, removeEventListener: () => {} });
    win.requestAnimationFrame = (cb) => {
      win.__rafCalls += 1;
      const id = nextRafId++;
      win.__rafQueue.push({ id, cb });
      return id;
    };
    win.cancelAnimationFrame = (id) => {
      win.__rafQueue = win.__rafQueue.filter((item) => item.id !== id);
    };
    win.navigator.clipboard = {
      writeText: async (txt) => { win.__copied.push(String(txt)); },
    };
    win.HTMLCanvasElement.prototype.getContext = function () {
      return {
        setTransform() {},
        fillRect() {},
        beginPath() {},
        moveTo() {},
        lineTo() {},
        stroke() {},
        arc() {},
        fill() {},
        strokeText() {},
        fillText() {},
        measureText(t) { return { width: String(t || '').length * 8 }; },
        globalAlpha: 1,
        fillStyle: '',
        strokeStyle: '',
        lineWidth: 1,
        lineCap: 'round',
        lineJoin: 'round',
        font: '',
        textAlign: 'left',
        textBaseline: 'middle',
      };
    };
    win.HTMLCanvasElement.prototype.getBoundingClientRect = function () {
      return { left: 0, top: 0, width: 960, height: 600, right: 960, bottom: 600 };
    };
    win.fetch = async (url, opts) => {
      const u = String(url);
      const method = (opts && opts.method) || 'GET';
      const body = opts && opts.body ? JSON.parse(opts.body) : null;
      if (method !== 'GET') win.__posts.push({ url: u, body });
      const okJson = (obj) => ({ ok: true, status: 200, json: async () => obj });

      if (u.startsWith('/api/v1/knowledge/status')) return okJson(statusPayload);
      if (u.startsWith('/api/v1/knowledge/vault/overview')) return okJson(overviewPayload);
      if (u.startsWith('/api/v1/knowledge/vault/config')) return okJson({ ok: true, config: { ...overviewPayload.config, ...(body || {}) } });
      if (u.startsWith('/api/v1/knowledge/config')) return okJson({ ok: true, config: { ...overviewPayload.context_config, ...(body || {}) } });
      if (u.startsWith('/api/v1/knowledge/vault/stage')) {
        return okJson({ ok: true, staged: { ok: true, reused: false, rel_path: 'raw/rawmemory/2026-12-08-ai-session.md', title: 'AI 会话' } });
      }
      if (u.startsWith('/api/v1/knowledge/vault/trigger')) {
        if (body && body.action === 'lint' && body.dry_run === true) {
          return okJson({ ok: true, dry_run: true, action: 'lint', lint: overviewPayload.lint });
        }
        return okJson({ ok: false, error: 'no_cli_runner_available', lint: overviewPayload.lint });
      }
      if (u.startsWith('/api/v1/today/pulse')) return okJson({ recall: {}, rhythm: { days: [] }, echoes: [] });
      if (u.startsWith('/api/v1/feed/memory-diffs')) return okJson({ batches: [] });
      if (u.startsWith('/api/v1/dream/')) return okJson({ config: {}, runs: [], summary: {} });
      if (u.startsWith('/api/memory/atlas')) return okJson({ memories: [], decisions: [], summary: {}, user_profile: {}, project_profiles: {} });
      return okJson({ ok: true, items: [], total: 0 });
    };
  },
});
const w = dom.window;

async function run() {
  await new Promise((r) => setTimeout(r, 150));

  // 1. P1 #3 / U3: `#today` right rail immediately reflects Vault pending count (NOT ghost legacy draft_count=5)
  const todayRail = w.document.getElementById('hb-rail-host');
  const todayPillarTextConfigured = todayRail ? todayRail.textContent : '';

  // Also test unconfigured Vault suppresses ghost legacy draft_count=5 on `#today`
  statusPayload = { ...statusPayload, vault: { configured: false, vault_path: '', trigger_mode: 'manual' } };
  overviewPayload = { ...overviewPayload, configured: false };
  w.eval('KN_STATE.vaultOverview = null');
  await w.loadKnowledgeStatusBadge();
  const todayPillarTextUnconfigured = todayRail ? todayRail.textContent : '';

  // Restore configured empty Vault (0 pages, days_since_update: 0)
  statusPayload = { ...statusPayload, vault: { configured: true, vault_path: '/tmp/my-vault', trigger_mode: 'daily', page_count: 0, pending_vault_total: 1 } };
  overviewPayload = { ...overviewPayload, configured: true, pages: [], counts: { concepts: 0, maps: 0, connections: 0, total: 0 }, days_since_update: 0 };

  // 2. U1 + P2 #10: Configured 0-page Vault renders empty-state CTA (single Filled CTA only), HUD says "刚初始化", and 0 RAF frames scheduled
  w.__rafCalls = 0;
  w.__rafQueue = [];
  w.switchTab('knowledge');
  await new Promise((r) => setTimeout(r, 140));
  const tab = w.document.getElementById('tab-knowledge');
  const hasEmptyAtlasCta = Boolean(tab.querySelector('.kn-atlas-empty-card'));
  const emptyVaultFilledCount = tab.querySelectorAll('.md-btn--filled').length;
  const hudTextZeroPages = tab.querySelector('.kn-atlas-meta')?.textContent || '';
  const rafCallsZeroPages = w.__rafCalls;

  // 3. P2 #10 + U1: Non-empty Vault with days_since_update=0 -> "今日已整理", unified pending badges (vault + raw), List header + #knVaultSearchInput
  overviewPayload = {
    ...overviewPayload,
    counts: { concepts: 2, maps: 0, connections: 0, total: 2 },
    pages: [
      { rel_path: 'Notes/a.md', slug: 'a', category: 'concept', category_label: '概念', title: 'Alpha', summary: 'A', bullets: [], links: ['b'], link_count: 1, degree: 1, updated_date: '2026-12-08' },
      { rel_path: 'Notes/b.md', slug: 'b', category: 'concept', category_label: '概念', title: 'Beta', summary: 'B', bullets: [], links: ['a'], link_count: 1, degree: 1, updated_date: '2026-12-08' },
    ],
    graph: { edges: [[0, 1]] },
    raw_candidates: [{ source_key: 'ep_raw_1', episode_id: 'ep_raw_1', source_label: 'AI 对话', title: 'Raw candidate 1', event_count: 3 }],
  };
  w.__rafCalls = 0;
  w.__rafQueue = [];
  await w.loadKnowledgeVaultOverview();
  const hudTextTodayUpdated = tab.querySelector('.kn-atlas-meta')?.textContent || '';
  const rafCallsAfterSettledMount = w.__rafCalls;
  const pillarBadgeText = tab.querySelector('.rm-pillar-dot')?.textContent?.trim() || '';
  const inboxBtnText = tab.querySelector('[data-kn-action="vault-toggle-inbox"]')?.textContent?.trim() || '';

  // Switch to List view -> verify Vault title, freshness HUD, and #knVaultSearchInput are visible
  tab.querySelector('[data-kn-action="vault-mode"][data-view-mode="list"]')?.click();
  const listHasTitleHud = Boolean(tab.querySelector('.kn-atlas-list-head .kn-atlas-name')?.textContent?.includes('MyVault'));
  const listHasSearchInput = Boolean(tab.querySelector('#knVaultSearchInput'));
  // Switch back to Graph view for wheel RAF test
  tab.querySelector('[data-kn-action="vault-mode"][data-view-mode="graph"]')?.click();

  // Trigger wheel zoom -> wakes RAF, then draining frames converges and stops cleanly (< 80 frames)
  const canvas = tab.querySelector('#knAtlasCanvas');
  canvas.dispatchEvent(new w.WheelEvent('wheel', { deltaY: -120, cancelable: true }));
  let wheelSteps = 0;
  while (w.__rafQueue.length && wheelSteps < 120) {
    const next = w.__rafQueue.shift();
    next.cb(Date.now());
    wheelSteps += 1;
  }
  const rafStoppedAfterWheel = w.__rafQueue.length === 0 && wheelSteps > 0 && wheelSteps < 120;

  // 4. P2 #7: Settings popover preserves hidden fields & unsaved edits across mode/private toggles, and supports unbind
  tab.querySelector('[data-kn-action="toggle-settings"]')?.click();
  const pathInp = tab.querySelector('#knVaultCfgPath');
  pathInp.value = '/tmp/my-vault-edited';
  pathInp.dispatchEvent(new w.Event('input', { bubbles: true }));

  const modeSel = tab.querySelector('#knVaultCfgMode');
  modeSel.value = 'weekly';
  modeSel.dispatchEvent(new w.Event('change', { bubbles: true }));

  // REC-319: legacy secondary-release local_only checkbox is removed from Knowledge settings
  const privChk = tab.querySelector('#knCfgPrivateEnabled');
  if (privChk) throw new Error('Legacy #knCfgPrivateEnabled toggle should be removed');

  const pathPreservedAfterToggles = tab.querySelector('#knVaultCfgPath')?.value || '';
  const hourPreservedAfterToggles = tab.querySelector('#knVaultCfgHour')?.value || '';

  // Save in weekly mode (where budget & idle_min inputs are hidden) -> must preserve budget=9, idle_min=6, hour=0, min=0
  w.__posts = [];
  tab.querySelector('[data-kn-action="vault-save-settings"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const saveVaultPost = w.__posts.find((p) => p.url === '/api/v1/knowledge/vault/config');

  // Clear path input and save -> must send vault_path: ""
  tab.querySelector('[data-kn-action="toggle-settings"]')?.click();
  const pathInp2 = tab.querySelector('#knVaultCfgPath');
  pathInp2.value = '';
  pathInp2.dispatchEvent(new w.Event('input', { bubbles: true }));
  w.__posts = [];
  tab.querySelector('[data-kn-action="vault-save-settings"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const unbindViaEmptyPost = w.__posts.find((p) => p.url === '/api/v1/knowledge/vault/config');

  // 5. P2 #8: 0-token "检查断链" works without CLI + toggles via vault-toggle-lint; explicit "解除绑定" button works
  tab.querySelector('[data-kn-action="toggle-settings"]')?.click();
  w.__posts = [];
  tab.querySelector('[data-kn-action="vault-fast-lint"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const fastLintPost = w.__posts.find((p) => p.url === '/api/v1/knowledge/vault/trigger');
  const lintBoxVisible = Boolean(tab.querySelector('.kn-lint-box') && tab.querySelector('.kn-lint-box').textContent.includes('missing-page'));
  tab.querySelector('[data-kn-action="vault-toggle-lint"]')?.click();
  const lintBoxCollapsed = !tab.querySelector('.kn-lint-box');

  // 2-step destructive confirmation on "解除绑定": 1st click arms without posting; 2nd click unbinds & clears badge synchronously
  w.__posts = [];
  tab.querySelector('[data-kn-action="vault-unbind"]')?.click();
  const unbindFirstClickPosts = w.__posts.length;
  const unbindArmedLabel = tab.querySelector('[data-kn-action="vault-unbind"]')?.textContent?.trim() || '';
  tab.querySelector('[data-kn-action="vault-unbind"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const unbindBtnPost = w.__posts.find((p) => p.url === '/api/v1/knowledge/vault/config');

  // Verify knowledge_diagram.js renders method-only cards cleanly without blank middle void
  const methodOnlyInf = w.RawKnowledgeDiagram.renderInfographic({
    id: 'kc_method_only',
    title: 'Method-only card',
    conclusion: 'Practical method steps',
    date: '2026-12-08',
    status: 'archived',
    items: [
      { id: 'ki_m1', branch_id: 'method', role: '做法', title: 'Run syntax and guard tests before commit', state: 'accepted', source_label: 'AI 对话' },
    ],
  }, { mode: 'final' });
  const methodOnlyHasColumn = Boolean(methodOnlyInf && methodOnlyInf.svg.includes('方法原则与延伸') && methodOnlyInf.svg.includes('Run syntax'));

  // P2 #8: Organizing on CLI-less Mac maps no_cli_runner_available -> Chinese message + copy prompt button
  tab.querySelector('[data-kn-action="vault-toggle-inbox"]')?.click();
  w.__posts = [];
  tab.querySelector('[data-kn-action="vault-organize-inbox"]')?.click();
  await new Promise((r) => setTimeout(r, 80));
  const noCliBanner = tab.querySelector('.kn-org-result.is-err')?.textContent || '';
  const hasCopyPromptBtn = Boolean(tab.querySelector('[data-kn-action="vault-copy-organize-prompt"]'));
  tab.querySelector('[data-kn-action="vault-copy-organize-prompt"]')?.click();
  await new Promise((r) => setTimeout(r, 40));
  const copiedPromptHasVaultPath = w.__copied.some((c) => c.includes('/tmp/my-vault'));

  // 6. P1 #5: openKnowledgeForSession stages to Vault instead of calling legacy /generate
  w.__posts = [];
  await w.openKnowledgeForSession('sess_ai_99');
  await new Promise((r) => setTimeout(r, 80));
  const sessionStagePost = w.__posts.find((p) => p.url === '/api/v1/knowledge/vault/stage');
  const legacyGenerateCalled = w.__posts.some((p) => p.url === '/api/v1/knowledge/generate');
  const inboxOpenedAfterSession = Boolean(tab.querySelector('.kn-inbox-pop'));

  console.log(JSON.stringify({
    errs: w.__errs,
    todayPillarTextConfigured,
    todayPillarTextUnconfigured,
    hasEmptyAtlasCta,
    emptyVaultFilledCount,
    hudTextZeroPages,
    rafCallsZeroPages,
    hudTextTodayUpdated,
    rafCallsAfterSettledMount,
    pillarBadgeText,
    inboxBtnText,
    listHasTitleHud,
    listHasSearchInput,
    rafStoppedAfterWheel,
    wheelSteps,
    pathPreservedAfterToggles,
    hourPreservedAfterToggles,
    saveVaultBody: saveVaultPost ? saveVaultPost.body : null,
    unbindViaEmptyBody: unbindViaEmptyPost ? unbindViaEmptyPost.body : null,
    fastLintBody: fastLintPost ? fastLintPost.body : null,
    lintBoxVisible,
    lintBoxCollapsed,
    unbindFirstClickPosts,
    unbindArmedLabel,
    unbindBtnBody: unbindBtnPost ? unbindBtnPost.body : null,
    methodOnlyHasColumn,
    noCliBanner,
    hasCopyPromptBtn,
    copiedPromptHasVaultPath,
    sessionStageBody: sessionStagePost ? sessionStagePost.body : null,
    legacyGenerateCalled,
    inboxOpenedAfterSession,
  }));
  process.exit(0);
}
run().catch((e) => { console.error(e); process.exit(1); });
"""
    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run([node_bin, "-e", script, str(payload_path)], capture_output=True, text=True, env=env, timeout=30.0)
    assert proc.returncode == 0, f"JSDOM hardening test failed:\n{proc.stdout}\n{proc.stderr}"
    out = json.loads([ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1])

    assert out["errs"] == []
    # P1 #3 / U3
    assert "2 篇新素材待收录知识库" in out["todayPillarTextConfigured"]
    assert "5 待收口" not in out["todayPillarTextConfigured"]
    assert "绑定本地知识库" in out["todayPillarTextUnconfigured"]
    assert "5 待收口" not in out["todayPillarTextUnconfigured"]
    # U1 + P2 #10 + Track B audit fixes
    assert out["hasEmptyAtlasCta"] is True
    assert out["emptyVaultFilledCount"] == 1
    assert "刚初始化" in out["hudTextZeroPages"]
    assert "0 天未整理" not in out["hudTextZeroPages"]
    assert out["rafCallsZeroPages"] == 0
    assert "今日已整理" in out["hudTextTodayUpdated"]
    assert "0 天未整理" not in out["hudTextTodayUpdated"]
    assert out["rafCallsAfterSettledMount"] == 0
    assert out["pillarBadgeText"] == ""
    assert out["inboxBtnText"] == "待整理 3"
    assert out["listHasTitleHud"] is True
    assert out["listHasSearchInput"] is True
    assert out["rafStoppedAfterWheel"] is True
    # P2 #7
    assert out["pathPreservedAfterToggles"] == "/tmp/my-vault-edited"
    assert out["hourPreservedAfterToggles"] == "0"
    assert out["saveVaultBody"]["trigger_mode"] == "weekly"
    assert out["saveVaultBody"]["daily_llm_budget"] == 9
    assert out["saveVaultBody"]["idle_min_items"] == 6
    assert out["saveVaultBody"]["schedule_hour"] == 0
    assert out["saveVaultBody"]["schedule_minute"] == 0
    assert out["saveVaultBody"]["schedule_weekday"] == 2
    assert out["saveVaultBody"]["vault_path"] == "/tmp/my-vault-edited"
    assert out["unbindViaEmptyBody"]["vault_path"] == ""
    assert out["unbindFirstClickPosts"] == 0
    assert out["unbindArmedLabel"] == "确认解除绑定"
    assert out["unbindBtnBody"] == {"vault_path": ""}
    assert out["methodOnlyHasColumn"] is True
    # P2 #8
    assert out["fastLintBody"]["action"] == "lint"
    assert out["fastLintBody"]["dry_run"] is True
    assert out["lintBoxVisible"] is True
    assert out["lintBoxCollapsed"] is True
    assert "no_cli_runner_available" not in out["noCliBanner"]
    assert "未检测到可用的本机 Agent CLI" in out["noCliBanner"]
    assert out["hasCopyPromptBtn"] is True
    assert out["copiedPromptHasVaultPath"] is True
    # P1 #5
    assert out["sessionStageBody"] == {"session_id": "sess_ai_99", "trigger_ingest": False}
    assert out["legacyGenerateCalled"] is False
    assert out["inboxOpenedAfterSession"] is True
